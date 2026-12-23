"""Offline Dahua findNextFile response normalization. No device transport."""

import re
from datetime import datetime, timezone
from typing import Iterable

from .nvr import Segment, search_result


MAX_PAGE_BYTES = 1024 * 1024
PAGE_SIZE = 100
MAX_RESULTS = 1000
MAX_PAGES = 25
_ITEM = re.compile(rb"items\[(0|[1-9][0-9]?)\]\.(.+)")
_FIELDS = {b"Channel", b"StartTime", b"EndTime", b"Type", b"VideoStream"}


class CatalogError(ValueError):
    """Only fixed diagnostic codes may be surfaced outside the parser."""


def _timestamp(value: bytes, zone: timezone) -> datetime:
    if not re.fullmatch(rb"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2} [0-9]{1,2}:[0-9]{2}:[0-9]{2}", value):
        raise CatalogError("invalid_time_span")
    return datetime.strptime(value.decode("ascii"), "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=zone
    ).astimezone(timezone.utc)


def parse_page(data: bytes, track: str, zone: timezone) -> list[Segment]:
    """Decode a single main-stream DAV page using an explicit fixed device offset."""
    if not isinstance(zone, timezone) or not re.fullmatch(r"[1-9][0-9]{0,9}", track):
        raise CatalogError("invalid_device_settings")
    if len(data) > MAX_PAGE_BYTES or b"\0" in data:
        raise CatalogError("invalid_page")
    count = None
    rows = {}
    for line in data.splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(b"=")
        if not separator:
            raise CatalogError("invalid_page")
        if key == b"found":
            if count is not None or not re.fullmatch(rb"[0-9]{1,3}", value):
                raise CatalogError("invalid_match_count")
            count = int(value)
            continue
        match = _ITEM.fullmatch(key)
        if not match:
            raise CatalogError("invalid_page")
        index, field = match.groups()
        row = rows.setdefault(int(index), {})
        # Never interpret device paths as local paths or expose them in results.
        if field in _FIELDS:
            if field in row:
                raise CatalogError("duplicate_field")
            row[field] = value
    if count is None or count > PAGE_SIZE or set(rows) != set(range(count)):
        raise CatalogError("invalid_match_count")

    segments = []
    for index in range(count):
        row = rows[index]
        if row.keys() != _FIELDS:
            raise CatalogError("missing_field")
        # Dahua HTTP API, table 4-181: response Channel is zero-based.
        if row[b"Channel"] != str(int(track) - 1).encode("ascii"):
            raise CatalogError("track_mismatch")
        if row[b"Type"].lower() != b"dav" or row[b"VideoStream"] != b"Main":
            raise CatalogError("unexpected_media")
        try:
            segments.append(Segment(track, _timestamp(row[b"StartTime"], zone),
                                    _timestamp(row[b"EndTime"], zone)))
        except (ValueError, OverflowError):
            raise CatalogError("invalid_time_span") from None
    return segments


def search_pages(pages: Iterable[bytes], query: Segment, zone: timezone) -> dict:
    """Replay a complete sequence including the final found=0 response."""
    matches = set()
    finished = False
    for number, data in enumerate(pages, 1):
        if finished:
            raise CatalogError("unexpected_page")
        if number > MAX_PAGES:
            raise CatalogError("search_limit")
        page = parse_page(data, query.channel, zone)
        if not page:
            finished = True
            continue
        if matches.issuperset(page):
            raise CatalogError("search_stalled")
        matches.update(page)
        if len(matches) > MAX_RESULTS:
            raise CatalogError("search_limit")
    if not finished:
        raise CatalogError("incomplete_search")
    return search_result(query, matches)
