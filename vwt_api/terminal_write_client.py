"""Copy an authorized export to a selected Windows removable drive."""

import argparse
import ctypes
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile
from typing import BinaryIO
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from pydantic import TypeAdapter

from .terminal_audit import TOKEN as TERMINAL_TOKEN_PATTERN
from .terminal_audit import ArtifactId, DeviceLabel, FailureCode, TerminalEventInput

CHUNK_SIZE = 1024 * 1024
TIMEOUT_SECONDS = 30


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DestinationError(ValueError):
    """An actionable destination message that does not include local paths."""


def server_url(address: str) -> str:
    url = urlsplit(address)
    if (not url.hostname or url.username is not None or url.path not in ("", "/")
            or any(char in address for char in "?#\\") or any(character.isspace() for character in address)
            or url.scheme not in ("http", "https")
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Use HTTPS or an HTTP loopback server, without a path or credentials.")
    if url.port == 0:
        raise ValueError("Invalid server port.")
    return f"{url.scheme}://{url.netloc}"


VOLUME_HEADER = "X-VWT-Volume-Fingerprint"


def _request(base: str, path: str, token: str, data: bytes | None = None, *,
             terminal_token: str | None = None, fingerprint: str | None = None):
    headers = {"Authorization": f"Bearer {token}"}
    if terminal_token is not None:
        headers["X-VWT-Terminal-Token"] = terminal_token
        if fingerprint is not None:
            headers[VOLUME_HEADER] = fingerprint
    elif data is not None:
        headers["Content-Type"] = "application/json"
    return build_opener(ProxyHandler({}), _NoRedirect()).open(
        Request(base + path, data=data, headers=headers), timeout=TIMEOUT_SECONDS,
    )


def _check_write(base: str, artifact_id: str, personal: str, terminal: str, fingerprint: str) -> None:
    try:
        with _request(base, f"/api/v1/artifacts/{artifact_id}/write-check", personal,
                      b"", terminal_token=terminal, fingerprint=fingerprint) as response:
            if response.status != 204 or response.headers.get(VOLUME_HEADER) != fingerprint:
                raise DestinationError("服务端未确认写盘资格，已停止写入。")
    except HTTPError as error:
        error.close()
        raise DestinationError(f"写盘资格检查失败（HTTP {error.code}），已停止写入。") from None
    except (OSError, HTTPException):
        raise DestinationError("无法连接写盘资格检查服务，已停止写入。") from None


def _download(base: str, artifact_id: str, token: str, output: BinaryIO) -> None:
    with _request(base, f"/api/v1/artifacts/{artifact_id}", token) as response:
        size = response.headers.get("Content-Length")
        if response.status != 200 or response.headers.get_content_type() != "video/mp4" or not size or not size.isdecimal():
            raise ValueError("Expected a complete MP4 download.")
        total = 0
        while chunk := response.read(CHUNK_SIZE):
            total += output.write(chunk)
        if total == 0 or total != int(size):
            raise ValueError("The artifact download is empty or incomplete.")
    output.seek(0)


def _save_receipt(journal: Path, base: str, event: TerminalEventInput | None, *, initial: bool) -> None:
    payload = {"server": base, "event": event.model_dump(mode="json", exclude_none=True) if event else None}
    if initial:
        with journal.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        return
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=journal.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(journal)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_receipt(journal: Path, base: str) -> TerminalEventInput:
    with journal.open("r", encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload, dict) or payload.get("server") != base or payload.get("event") is None:
        raise ValueError("Receipt is incomplete or was created for a different server.")
    return TerminalEventInput.model_validate(payload["event"])


def file_digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.digest()


def _write_and_check(source: BinaryIO, destination: Path) -> dict:
    try:
        stream = destination.open("xb")
    except FileExistsError:
        return {"outcome": "failed", "failure_code": "target_exists", "readback": "not_checked"}
    except OSError:
        code = "create_failed" if destination.parent.is_dir() else "device_unavailable"
        return {"outcome": "failed", "failure_code": code, "readback": "not_checked"}

    digest = hashlib.sha256()
    failure: FailureCode = "write_failed"
    try:
        with stream:
            while chunk := source.read(CHUNK_SIZE):
                if stream.write(chunk) != len(chunk):
                    raise OSError("Incomplete write.")
                digest.update(chunk)
            failure = "flush_failed"
            stream.flush()
            os.fsync(stream.fileno())
            failure = "close_failed"
    except OSError:
        return {"outcome": "failed", "failure_code": failure, "readback": "not_checked"}
    try:
        readback = "matched" if file_digest(destination) == digest.digest() else "mismatched"
    except OSError:
        readback = "read_failed"
    return {"outcome": "succeeded", "readback": readback}


def write_with_receipt(
    source: BinaryIO, destination: Path, journal: Path, artifact_id: str, base: str, device_label: str | None,
) -> TerminalEventInput:
    artifact_id = TypeAdapter(ArtifactId).validate_python(artifact_id)
    metadata = {}
    if device_label is not None:
        metadata["device_label"] = TypeAdapter(DeviceLabel).validate_python(device_label)
    event_id = uuid4()
    _save_receipt(journal, base, None, initial=True)
    result = _write_and_check(source, destination)
    event = TerminalEventInput(event_id=event_id, artifact_id=artifact_id,
                               occurred_at=datetime.now(timezone.utc), **metadata, **result)
    _save_receipt(journal, base, event, initial=False)
    return event


def submit_event(base: str, token: str, event: TerminalEventInput) -> int:
    body = event.model_dump_json(exclude_none=True).encode("utf-8")
    with _request(base, "/api/v1/terminal-events", token, body) as response:
        if response.status not in (200, 201):
            raise ValueError("Unexpected audit response.")
        return response.status


def _volume_info(directory: Path) -> tuple[int, str]:
    """Resolve the hosting volume, including directories below volume mount points."""
    kernel = ctypes.windll.kernel32
    root = ctypes.create_unicode_buffer(32768)
    name = ctypes.create_unicode_buffer(64)
    for function, path, buffer in (
        (kernel.GetVolumePathNameW, str(directory), root),
        (kernel.GetVolumeNameForVolumeMountPointW, root, name),
    ):
        function.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        function.restype = ctypes.c_int
        if not function(path, buffer, len(buffer)):
            raise DestinationError("无法确认存储卷，请检查本地回执目录和目标 U 盘。")
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = [ctypes.c_wchar_p]
    drive_type.restype = ctypes.c_uint
    return drive_type(root.value), name.value.casefold()


def _destination(path: Path, journal: Path) -> tuple[Path, str, str]:
    if os.name != "nt":
        raise DestinationError("写盘命令需要在 Windows 上运行。")
    if (not path.is_absolute() or path.suffix.lower() != ".mp4"
            or path.is_reserved() or any(char in path.name for char in '<>:"/\\|?*')):
        raise DestinationError("请使用带盘符的 MP4 绝对路径作为写入目标。")
    try:
        parent = path.parent.resolve(strict=True)
    except OSError:
        raise DestinationError("目标目录不可访问，请确认 U 盘已挂载且目录存在。") from None
    if not parent.is_dir() or parent.anchor.casefold() != path.anchor.casefold():
        raise DestinationError("请选择位于目标盘符上的现有目录。")
    target_type, target_id = _volume_info(parent)
    if target_type != 2:  # DRIVE_REMOVABLE
        raise DestinationError("Windows 未将目标盘符识别为可移动驱动器，请选择 U 盘盘符。")
    if journal.anchor.casefold() == parent.anchor.casefold():
        raise DestinationError("请把审计回执保存到与写入目标不同的盘符。")
    if not journal.parent.is_dir():
        raise DestinationError("请先创建本地审计回执目录。")
    journal_type, journal_id = _volume_info(journal.parent)
    if journal_type != 3 or journal_id == target_id:  # DRIVE_FIXED
        raise DestinationError("审计回执和下载临时文件必须保存在本地固定磁盘。")
    return parent / path.name, target_id, journal_id


def _token(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value):
        raise ValueError("Missing or invalid credential environment variable.")
    return value


def _fingerprint(volume_id: str) -> str:
    return hashlib.sha256(volume_id.casefold().encode("utf-8")).hexdigest()


def _arguments(argv: list[str] | None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", help="API server origin")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("volume-id").add_argument("directory", type=Path)
    write = commands.add_parser("write")
    write.add_argument("artifact_id")
    write.add_argument("--destination", required=True, type=Path)
    write.add_argument("--device-label")
    resend = commands.add_parser("retry")
    for command in (write, resend):
        command.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command != "volume-id" and not args.server:
        parser.error("--server is required for write and retry")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        if args.command == "volume-id":
            if os.name != "nt" or not args.directory.is_absolute() or not args.directory.is_dir():
                raise DestinationError("请选择 Windows 可移动盘上的现有绝对目录。")
            kind, volume = _volume_info(args.directory.resolve(strict=True))
            if kind != 2:
                raise DestinationError("请选择 Windows 识别为可移动驱动器的目录。")
            print(json.dumps({"fingerprint": _fingerprint(volume)}))
            return 0
        base = server_url(args.server)
        token = _token("VWT_TERMINAL_TOKEN")
        if not TERMINAL_TOKEN_PATTERN.fullmatch(token):
            raise ValueError("VWT_TERMINAL_TOKEN must be a terminal credential.")
        journal = args.receipt.resolve()
        if args.command == "write":
            artifact_id = TypeAdapter(ArtifactId).validate_python(args.artifact_id)
            destination, target_id, journal_id = _destination(args.destination, journal)
            if journal.exists():
                raise FileExistsError
            personal = _token("VWT_EXPORT_TOKEN")
            fingerprint = _fingerprint(target_id)
            label = f"{args.device_label or 'USB'} [{fingerprint[:12]}]"
            if len(label) > 64:
                raise DestinationError("设备标签最多 49 个字符，请为卷摘要预留空间。")
            _check_write(base, artifact_id, personal, token, fingerprint)
            with TemporaryFile(dir=journal.parent) as download:
                _download(base, artifact_id, personal, download)
                _check_write(base, artifact_id, personal, token, fingerprint)
                if _destination(args.destination, journal) != (destination, target_id, journal_id):
                    raise DestinationError("下载期间存储卷或目标目录发生变化，请重新选择后再写入。")
                event = write_with_receipt(download, destination, journal, artifact_id, base, label)
        else:
            event = load_receipt(journal, base)
    except DestinationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except HTTPError as error:
        error.close()
        print(f"下载成品失败（HTTP {error.code}）。", file=sys.stderr)
        return 1
    except (OSError, ValueError, HTTPException) as error:
        print(f"写盘准备或回执处理失败（{type(error).__name__}）。如目标已创建，请先核对文件。", file=sys.stderr)
        return 1

    status = None
    try:
        status = submit_event(base, token, event)
    except HTTPError as error:
        status = error.code
        error.close()
    except (OSError, ValueError, HTTPException):
        pass
    reported = status in (200, 201)
    print(json.dumps({
        "event_id": str(event.event_id), "outcome": event.outcome, "readback": event.readback,
        "failure_code": event.failure_code, "reported": reported, "http_status": status,
    }))
    if not reported:
        return 3
    return 0 if event.outcome == "succeeded" and event.readback == "matched" else 2


if __name__ == "__main__":
    raise SystemExit(main())
