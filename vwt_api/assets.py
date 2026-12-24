"""Validate and register uploads and authorized recording copies."""

import hashlib
import json
import math
import subprocess
from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal
from uuid import uuid4

from pydantic import BaseModel
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from .config import Settings

from .errors import ApiError
from .recordings import Recording, RecordingUnavailable, can_access_recording, open_recording
from .storage import open_database

Purpose = Literal["source", "sample"]
MAX_FILE_BYTES = 512 * 1024 * 1024
MULTIPART_OVERHEAD = 64 * 1024


class Asset(BaseModel):
    asset_id: str
    purpose: Purpose
    expires_at: str


@dataclass(frozen=True)
class PreparedMedia:
    path: Path
    container: str
    codec: str
    size: int
    recording: Recording | None
    source_sha256: str | None


class UploadParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True


def invalid_request() -> ApiError:
    return ApiError(422, "invalid_request", "请选择一个非空文件并指定素材用途。")


def file_too_large() -> ApiError:
    return ApiError(413, "file_too_large", "单个视频文件最多 512 MiB。")


async def bounded_stream(request: Request) -> AsyncGenerator[bytes, None]:
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > MAX_FILE_BYTES + MULTIPART_OVERHEAD:
            # Older Starlette versions also close spooled files on this exception.
            raise MultiPartException("multipart_body_limit")
        yield chunk


async def parse_upload(request: Request) -> FormData:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise invalid_request()
    try:
        parser = UploadParser(
            request.headers, bounded_stream(request),
            max_files=1, max_fields=1, max_part_size=32,
        )
        form = await parser.parse()
        if not parser.complete:
            await form.close()
            raise invalid_request()
        return form
    except MultiPartException as error:
        if error.message == "multipart_body_limit":
            raise file_too_large() from error
        raise invalid_request() from error
    except MultipartParseError as error:
        raise invalid_request() from error


def probe_video(path: Path, ffprobe: str, timeout_seconds: int, *, allow_dhav: bool = False,
                expected_seconds: float | None = None) -> tuple[str, str]:
    formats_allowed = "mov,matroska,webm,avi,mpegts,mpeg,flv,asf,ogg,mp3,wav,flac"
    if allow_dhav:
        formats_allowed += ",dhav"
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", formats_allowed,
             "-select_streams", "V", "-show_entries",
             "stream=codec_name,duration:format=format_name,duration:format_tags=major_brand",
             "-of", "json", "-i", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ApiError(503, "service_unavailable", "视频探测服务暂不可用。") from error

    if result.returncode != 0 and b"not on whitelist" in result.stderr:
        raise ApiError(415, "unsupported_media", "请选择 MP4、MOV 或 MKV 容器的 H.264 或 H.265 视频。")
    if result.returncode != 0:
        raise ApiError(422, "media_probe_failed", "无法识别该文件或未找到视频轨。")
    try:
        metadata = json.loads(result.stdout)
    except (ValueError, UnicodeError) as error:
        raise ApiError(503, "service_unavailable", "视频探测服务暂不可用。") from error

    streams = metadata.get("streams", [])
    if not streams:
        raise ApiError(422, "media_probe_failed", "无法识别该文件或未找到视频轨。")
    codec = streams[0].get("codec_name")
    media_format = metadata.get("format", {})
    formats = media_format.get("format_name", "").split(",")
    brand = media_format.get("tags", {}).get("major_brand", "").strip().lower()
    container = None
    if "mov" in formats and not brand.startswith(("3g", "mjp", "mj2", "avif", "avis", "hei")):
        container = "mov" if brand in {"", "qt"} else "mp4"
    elif "matroska" in formats:
        with path.open("rb") as media:
            header = media.read(4096)
        # FFprobe reports a shared demuxer for Matroska and WebM.
        if b"\x42\x82\x88matroska" in header:
            container = "mkv"
    elif (formats == ["mpeg"] and codec == "h264") or (allow_dhav and formats == ["dhav"]):
        container = formats[0]
    if container is None or codec not in {"h264", "hevc"}:
        raise ApiError(415, "unsupported_media", "请选择 MP4、MOV 或 MKV 容器的 H.264 或 H.265 视频。")
    if expected_seconds is not None and container == "mp4":
        # Check the final MP4, including remuxed PS. Container duration can hide a short video track.
        tolerance = min(1.0, expected_seconds * 0.05)
        for info in (media_format, *streams):
            try:
                seconds = float(info["duration"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ApiError(422, "media_probe_failed", "无法确认录像时长。") from exc
            if not math.isfinite(seconds) or abs(seconds - expected_seconds) > tolerance + 1e-6:
                raise ApiError(422, "media_probe_failed", "录像时长与申请时段不符。")
    return container, codec


def remux_recording(source: Path, output: Path, settings: Settings, *, input_format: str) -> None:
    try:
        result = subprocess.run(
            [settings.ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-n", "-xerror",
             "-protocol_whitelist", "file", "-format_whitelist", input_format, "-i", str(source),
             "-map", "0:V:0", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac",
             "-movflags", "+faststart", "-f", "mp4", str(output)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=settings.import_remux_timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ApiError(503, "service_unavailable", "录像转封装服务暂不可用。") from error

    if result.returncode != 0:
        raise ApiError(422, "media_probe_failed", "无法将录像转成标准 MP4，请检查导出文件是否完整。")


def register_asset(
    file: UploadFile, purpose: Purpose, owner: str, settings: Settings,
) -> Asset:
    return _register_source(nullcontext((None, file.file)), purpose, owner, settings)


def stage_recording(root: Path, recording_id: str, owner: str, settings: Settings) -> Asset:
    source = open_recording(settings.data_dir, root, recording_id, owner)
    return _register_source(source, "source", owner, settings)


def prepare_media(
    source: AbstractContextManager[tuple[Recording | None, BinaryIO]],
    staging: Path, settings: Settings,
) -> PreparedMedia:
    staged = staging / "upload.bin"
    size = 0
    with source as (recording, stream), staged.open("wb") as output:
        digest = hashlib.sha256() if recording is not None else None
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise file_too_large()
            output.write(chunk)
            if digest is not None:
                digest.update(chunk)
    if size == 0:
        raise invalid_request()

    return prepare_staged_media(staged, settings, recording, digest.hexdigest() if digest is not None else None)


def prepare_staged_media(staged: Path, settings: Settings, recording: Recording | None = None,
                         source_sha256: str | None = None, *, expected_seconds: float | None = None) -> PreparedMedia:
    """Probe a complete, size-checked file in its private staging directory."""
    container, codec = probe_video(
        staged, settings.ffprobe, settings.probe_timeout_seconds, allow_dhav=recording is not None,
        expected_seconds=expected_seconds,
    )
    if container in {"mpeg", "dhav"}:
        normalized = staged.parent / "normalized.mp4"
        remux_recording(staged, normalized, settings, input_format=container)
        normalized_container, normalized_codec = probe_video(
            normalized, settings.ffprobe, settings.probe_timeout_seconds,
            expected_seconds=expected_seconds,
        )
        if (normalized_container, normalized_codec) != ("mp4", codec):
            raise ApiError(422, "media_probe_failed", "转封装结果无法作为保留原视频编码的 MP4 使用。")
        container = normalized_container
        staged = normalized
    return PreparedMedia(staged, container, codec, staged.stat().st_size, recording, source_sha256)


def _register_source(
    source: AbstractContextManager[tuple[Recording | None, BinaryIO]],
    purpose: Purpose, owner: str, settings: Settings,
) -> Asset:
    asset_id = uuid4().hex
    data_dir = settings.data_dir
    media_dir = data_dir / "assets"
    media_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=media_dir) as staging:
        media = prepare_media(source, Path(staging), settings)
        recording = media.recording
        filename = f"{asset_id}.{media.container}"
        final = media_dir / filename
        expiry = datetime.now(timezone.utc) + timedelta(hours=settings.asset_retention_hours)
        expires_at = expiry.isoformat().replace("+00:00", "Z")
        placed = False
        try:
            with open_database(data_dir) as db:
                with db:
                    if recording is not None:
                        # Serialize the final authorization check with grant changes.
                        db.execute("BEGIN IMMEDIATE")
                        if not can_access_recording(db, recording.recording_id, owner):
                            raise RecordingUnavailable("Recording unavailable.")
                    media.path.replace(final)
                    placed = True
                    db.execute(
                        "INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (asset_id, purpose, owner, filename, media.size, media.codec, expires_at),
                    )
                    if recording is not None and media.source_sha256 is not None:
                        db.execute(
                            """INSERT INTO recording_sources
                               (asset_id, recording_id, camera_id, starts_at, ends_at, source_sha256)
                               VALUES (?, ?, ?, ?, ?, ?)""",
                            (asset_id, recording.recording_id, recording.camera_id,
                             recording.starts_at.isoformat(), recording.ends_at.isoformat(), media.source_sha256),
                        )
        except BaseException:
            if placed:
                final.unlink(missing_ok=True)
            raise
    return Asset(asset_id=asset_id, purpose=purpose, expires_at=expires_at)
