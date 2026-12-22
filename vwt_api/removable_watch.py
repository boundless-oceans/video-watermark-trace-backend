"""Follow file notifications on a selected removable drive across mount changes."""

import argparse
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from urllib.error import HTTPError
from uuid import uuid4

from .config import load_settings
from .errors import ApiError
from .observation_outbox import ObservationOutbox
from .terminal_audit import TOKEN, ObservationBindingCheck, ObservationReport, prepare_observations, record_observation
from .file_watch import ERROR_NOTIFY_ENUM_DIR, ExportMatcher, _FileMatcher, _digest, watch
from .terminal_write_client import DestinationError, _fingerprint, _request, _volume_info, server_url
from .volume_watch import emit
from .windows_preflight import removable_drives


def _verify_previous(base, token, previous):
    check = ObservationBindingCheck(previous_credential_id=previous)
    try:
        with _request(base, "/api/v1/terminal-observations/check-binding", token,
                      check.model_dump_json().encode("utf-8")) as response:
            if response.status == 204:
                return True
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise ApiError(error.code, "outbox_binding_denied", "终端凭证核对未通过。") from None
    except (OSError, HTTPException):
        pass
    raise ApiError(503, "outbox_binding_unavailable", "暂时无法核对终端凭证。")


def _submit(base, token, observation):
    body = observation.model_dump_json().encode("utf-8")
    for attempt in range(2):
        try:
            with _request(base, "/api/v1/terminal-observations", token, body) as response:
                if response.status != 204:
                    raise ApiError(502, "unexpected_response", "服务器未确认接收。")
                return
        except HTTPError as error:
            error.close()
            if error.code != 503:
                raise ApiError(error.code, f"http_{error.code}", "上报请求被拒绝。") from None
        except (OSError, HTTPException):
            pass
        if attempt == 0:
            time.sleep(1)
    raise ApiError(503, "delivery_unconfirmed", "未能确认上报结果。")


class _RemoteMatcher(_FileMatcher):
    def __init__(self, directory, base, token, prefix, outbox=None):
        super().__init__(directory)
        self.outbox = outbox
        self.paused = False
        self.base, self.token, self.prefix = base, token, prefix

    def _paused(self, report):
        if self.outbox is None:
            return False
        full = self.outbox.full
        if full != self.paused:
            self.paused = full
            report(event="outbox_full" if full else "outbox_resumed", limit=self.outbox.max_reports)
        return full

    def _match(self, path, size):
        if size <= 0:
            return "ignored"
        digest = _digest(path, size)
        return "retry" if digest is None else (size, digest.hex())

    def _emit_match(self, report, key, result):
        size, digest = result
        observation = ObservationReport(report_id=uuid4().hex, observed_at=datetime.now(timezone.utc),
                                        fingerprint_prefix=self.prefix, size_bytes=size, sha256=digest)
        if self.outbox is not None:
            self.outbox.enqueue(observation)
            report(event="observation_queued", name_id=key, report_id=observation.report_id)
            return
        _submit(self.base, self.token, observation)
        report(event="observation_accepted", name_id=key, report_id=observation.report_id)


def mounted_volume(drive):
    drives = removable_drives()
    if drives is None:
        raise DestinationError("Drive enumeration failed")
    if drive not in drives:
        return None
    kind, volume = _volume_info(Path(drive + "\\"))
    if kind != 2:
        raise DestinationError("Drive changed during enumeration")
    return volume


def _folder(name):
    if (not re.fullmatch(r'[\w .()-]+', name) or name.endswith((" ", "."))
            or PureWindowsPath(name).is_reserved()):
        raise argparse.ArgumentTypeError("Select a single subdirectory name, e.g. VWT-Test")
    return name


def follow(drive, report=emit, *, match_exports=None, record_matches=False, report_to=None, outbox=None):
    folder = _folder(match_exports) if match_exports is not None else None
    if outbox is not None and report_to is None:
        raise ValueError("An outbox requires remote reporting.")
    base = token = data_dir = None
    if report_to is not None:
        if not folder or record_matches:
            raise ValueError("Remote reporting requires a folder and excludes local recording.")
        base = server_url(report_to)
        token = os.environ.get("VWT_TERMINAL_TOKEN", "")
        credential = TOKEN.fullmatch(token)
        if not credential:
            report(event="observation_failed", code="invalid_terminal_token")
            return 1
        if outbox is not None:
            try:
                max_reports = load_settings().outbox_max_reports
            except ValueError:
                report(event="observation_failed", code="invalid_config")
                return 1
            try:
                directory = outbox.resolve(strict=True)
                if not directory.is_dir() or _volume_info(directory)[0] != 3:
                    raise ValueError("Expected a fixed disk directory")
                queue = ObservationOutbox(
                    directory, base, credential[1], lambda item: _submit(base, token, item), report,
                    max_reports=max_reports, verify_previous=lambda old: _verify_previous(base, token, old),
                )
            except (ApiError, OSError, ValueError, sqlite3.Error, RuntimeError) as error:
                report(event="observation_failed", code=getattr(error, "code", "outbox_unavailable"))
                return 1
            with queue:
                return _monitor(drive, report, folder, False, base, token, None, queue)
    else:
        data_dir = load_settings().data_dir if folder else None
    if record_matches:
        if not folder:
            raise ValueError("Recording requires an export matching folder.")
        token = os.environ.get("VWT_TERMINAL_TOKEN", "")
        try:
            prepare_observations(data_dir, token)
        except (ApiError, sqlite3.Error, OSError) as error:
            report(event="observation_failed", code=getattr(error, "code", "storage_unavailable"))
            return 1
    return _monitor(drive, report, folder, record_matches, base, token, data_dir, None)


def _monitor(drive, report, folder, record_matches, base, token, data_dir, queue):
    bound = None
    previous = None
    failed = False
    while True:
        if queue is not None and queue.failure:
            report(event="observation_failed", code=queue.failure)
            return 1
        try:
            volume = mounted_volume(drive)
        except (DestinationError, OSError):
            if not failed:
                report(event="scan_failed", drive=drive)
            failed = True
            time.sleep(2)
            continue
        if failed:
            report(event="scan_recovered", drive=drive)
            failed = False
        if volume != previous:
            event = "removed" if not volume else ("replaced" if previous else "attached")
            report(event=event, drive=drive, fingerprint_prefix=_fingerprint(volume or previous)[:12])
            previous = volume
        if not volume:
            time.sleep(2)
            continue

        prefix = _fingerprint(volume)[:12]
        if folder:
            if bound is None:
                bound = volume
            elif volume != bound:
                report(event="volume_changed", drive=drive, fingerprint_prefix=prefix)
                return 1
        next_check = time.monotonic() + 2

        def forward(**item):
            report(drive=drive, fingerprint_prefix=prefix, **item)
            if record_matches and item["event"] == "export_match":
                try:
                    event_id = record_observation(data_dir, token, prefix, item["trace_ids"])
                except (sqlite3.Error, OSError, ValueError) as error:
                    raise ApiError(503, "storage_unavailable", "无法保存命中记录。") from error
                report(event="observation_saved", name_id=item["name_id"], event_id=event_id)

        def changed():
            nonlocal next_check
            if queue is not None and queue.failure:
                return True
            now = time.monotonic()
            if now < next_check:
                return False
            next_check = now + 2
            try:
                return mounted_volume(drive) != volume
            except (DestinationError, OSError):
                return True

        try:
            # Use the GUID root directly. Reusing the letter must not redirect this handle.
            if folder:
                # Path(volume) can drop the trailing slash on Python 3.10.
                directory = Path(volume + folder)
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    forward(event="invalid_directory")
                    return 1
                matcher = (_RemoteMatcher(directory, base, token, prefix, queue) if base is not None
                           else ExportMatcher(directory, data_dir))
                watch(directory, forward, recursive=True, should_stop=changed, matcher=matcher)
            else:
                watch(volume, forward, recursive=True, should_stop=changed)
        except ApiError as error:
            report(event="observation_failed", code=error.code)
            return 1
        except sqlite3.Error:
            forward(event="export_index_unavailable")
            return 1
        except OSError as error:
            code = getattr(error, "winerror", None)
            forward(event="notification_gap" if code == ERROR_NOTIFY_ENUM_DIR else "watch_failed", code=code)
            time.sleep(2)
        else:
            forward(event="watch_stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drive", help="Removable drive letter, e.g. F:")
    parser.add_argument("--match-exports", type=_folder, metavar="FOLDER",
                        help="Match exports only under this existing top-level folder on the first volume.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--record-matches", action="store_true",
                      help="Save matches in the local backend with VWT_TERMINAL_TOKEN.")
    mode.add_argument("--report-to", type=server_url, metavar="URL",
                      help="Send digests of all changed nonempty files in the selected folder to this server.")
    parser.add_argument("--outbox", type=Path, metavar="DIRECTORY",
                        help="Queue remote reports in an existing private directory on a fixed disk.")
    args = parser.parse_args(argv)
    if args.outbox is not None and not args.report_to:
        parser.error("--outbox requires --report-to")
    if (args.record_matches or args.report_to) and not args.match_exports:
        parser.error("Reporting requires --match-exports")
    if sys.platform != "win32" or not re.fullmatch("[A-Za-z]:", args.drive):
        parser.error("Select a Windows drive letter, e.g. F:")
    drive = args.drive.upper()
    emit(event="monitoring", drive=drive)
    try:
        return follow(drive, match_exports=args.match_exports, record_matches=args.record_matches,
                      report_to=args.report_to, outbox=args.outbox)
    except KeyboardInterrupt:
        emit(event="stopped", drive=drive)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
