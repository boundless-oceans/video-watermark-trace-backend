"""Serve an authorized playback file with single-range HTTP reads."""

import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from .config import require_package_server_key
from .package_issuance import check_online_package_view, open_package_for_view


class _MediaStream(StreamingResponse):
    def __init__(
        self, stream: BinaryIO, start: int, length: int, *, status_code: int, headers: dict[str, str],
        close: Callable[[], None], check_access: Callable[[], None] | None,
    ):
        self.stream = stream
        self.close_media = close
        self.check_access = check_access
        super().__init__(self._chunks(start, length), status_code=status_code, headers=headers, media_type="video/mp4")

    def _chunks(self, start: int, remaining: int) -> Iterator[bytes]:
        self.stream.seek(start)
        while remaining:
            chunk = self.stream.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)
            if self.check_access is not None:
                self.check_access()
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.close_media()


def _byte_range(value: str, size: int) -> tuple[int, int] | None:
    match = re.fullmatch(r"bytes=([0-9]{0,19})-([0-9]{0,19})", value.strip(), re.IGNORECASE)
    if match is None:
        return None
    first, last = match.groups()
    if not first:
        suffix = int(last) if last else 0
        return (max(0, size - suffix), size - 1) if suffix else None
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


def playback_media_response(
    stream: BinaryIO, size: int, requested_range: str | None, *,
    close: Callable[[], None] | None = None, check_access: Callable[[], None] | None = None,
) -> Response:
    close_media = stream.close if close is None else close
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
    if requested_range is None:
        headers["Content-Length"] = str(size)
        return _MediaStream(stream, 0, size, status_code=200, headers=headers, close=close_media, check_access=check_access)
    bounds = _byte_range(requested_range, size)
    if bounds is None:
        close_media()
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status_code=416, headers=headers)
    start, end = bounds
    length = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    return _MediaStream(stream, start, length, status_code=206, headers=headers,
                        close=close_media, check_access=check_access)


def package_playback_response(
    data_dir: Path, requested_range: str | None, *, viewer: str, package_id: str, password: bytes,
    server_key: bytes | None = None, now: datetime | None = None,
) -> Response:
    """Build a media response for an authenticated receiver and own its staging lifetime."""
    data_dir = data_dir.resolve()

    def check_access() -> None:
        check_online_package_view(data_dir, viewer=viewer, package_id=package_id, now=now)

    if server_key is None:
        check_access()
        server_key = require_package_server_key()

    with ExitStack() as staging:
        stream, size = staging.enter_context(open_package_for_view(
            data_dir, viewer=viewer, package_id=package_id, password=password, server_key=server_key, now=now,
        ))
        owned = staging.pop_all()
        try:
            return playback_media_response(stream, size, requested_range, close=owned.close, check_access=check_access)
        except BaseException:
            owned.close()
            raise
