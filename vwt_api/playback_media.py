"""Serve an authorized playback file with single-range HTTP reads."""

import re
from collections.abc import Iterator
from typing import BinaryIO

from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send


class _MediaStream(StreamingResponse):
    def __init__(self, stream: BinaryIO, start: int, length: int, *, status_code: int, headers: dict[str, str]):
        self.stream = stream
        super().__init__(self._chunks(start, length), status_code=status_code, headers=headers, media_type="video/mp4")

    def _chunks(self, start: int, remaining: int) -> Iterator[bytes]:
        self.stream.seek(start)
        while remaining:
            chunk = self.stream.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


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


def playback_media_response(stream: BinaryIO, size: int, requested_range: str | None) -> Response:
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
    if requested_range is None:
        headers["Content-Length"] = str(size)
        return _MediaStream(stream, 0, size, status_code=200, headers=headers)
    bounds = _byte_range(requested_range, size)
    if bounds is None:
        stream.close()
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status_code=416, headers=headers)
    start, end = bounds
    length = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    return _MediaStream(stream, start, length, status_code=206, headers=headers)
