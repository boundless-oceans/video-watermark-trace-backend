"""Validate and register uploaded video assets."""

import json
import sqlite3
import subprocess
from collections.abc import AsyncGenerator
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

Purpose = Literal["source", "sample"]
MAX_FILE_BYTES = 512 * 1024 * 1024
MULTIPART_OVERHEAD = 64 * 1024


class Asset(BaseModel):
    asset_id: str
    purpose: Purpose
    expires_at: str


class AssetError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class UploadParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True


def invalid_request() -> AssetError:
    return AssetError(422, "invalid_request", "请选择一个非空文件并指定素材用途。")


def file_too_large() -> AssetError:
    return AssetError(413, "file_too_large", "单个视频文件最多 512 MiB。")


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


def probe_video(path: Path, ffprobe: str) -> tuple[str, str]:
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mov,matroska,webm,avi,mpegts,mpeg,flv,asf,ogg,mp3,wav,flac",
             "-select_streams", "V", "-show_entries",
             "stream=codec_name:format=format_name:format_tags=major_brand",
             "-of", "json", "-i", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AssetError(503, "service_unavailable", "视频探测服务暂不可用。") from error

    if result.returncode != 0 and b"not on whitelist" in result.stderr:
        raise AssetError(415, "unsupported_media", "请选择 MP4、MOV 或 MKV 容器的 H.264 或 H.265 视频。")
    if result.returncode != 0:
        raise AssetError(422, "media_probe_failed", "无法识别该文件或未找到视频轨。")
    try:
        metadata = json.loads(result.stdout)
    except (ValueError, UnicodeError) as error:
        raise AssetError(503, "service_unavailable", "视频探测服务暂不可用。") from error

    streams = metadata.get("streams", [])
    if not streams:
        raise AssetError(422, "media_probe_failed", "无法识别该文件或未找到视频轨。")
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
    if container is None or codec not in {"h264", "hevc"}:
        raise AssetError(415, "unsupported_media", "请选择 MP4、MOV 或 MKV 容器的 H.264 或 H.265 视频。")
    return container, codec


def register_asset(
    file: UploadFile, purpose: Purpose, owner: str, data_dir: Path, ffprobe: str,
) -> Asset:
    asset_id = uuid4().hex
    media_dir = data_dir / "assets"
    media_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=media_dir) as staging:
        staged = Path(staging) / "upload.bin"
        size = 0
        with staged.open("wb") as output:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise file_too_large()
                output.write(chunk)
        if size == 0:
            raise invalid_request()

        container, codec = probe_video(staged, ffprobe)
        filename = f"{asset_id}.{container}"
        final = media_dir / filename
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
        with closing(sqlite3.connect(data_dir / "assets.sqlite3")) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS assets (
                    asset_id TEXT PRIMARY KEY, purpose TEXT NOT NULL, account_id TEXT NOT NULL,
                    filename TEXT NOT NULL, size_bytes INTEGER NOT NULL, codec TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
            """)
            staged.replace(final)
            try:
                with db:
                    db.execute(
                        "INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (asset_id, purpose, owner, filename, size, codec, expires_at),
                    )
            except BaseException:
                final.unlink(missing_ok=True)
                raise
    return Asset(asset_id=asset_id, purpose=purpose, expires_at=expires_at)
