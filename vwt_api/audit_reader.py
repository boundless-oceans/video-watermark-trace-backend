"""Bounded Windows Security query for one synthetic MP4 during a local experiment."""

import ctypes as c
import re
from datetime import datetime, timedelta, timezone

from .file_audit import MAX_BYTES, parse_event


LIMIT = 64
ERROR_NO_MORE_ITEMS = 259
EVT_RENDER_EVENT_XML = 1
EVT_QUERY_CHANNEL_PATH = 1


def test_path(value: str) -> str:
    if not re.fullmatch(r"[A-Z]:\\VWT-Test\\[A-Za-z0-9_-]{1,64}\.mp4", value):
        raise ValueError("Expected a test MP4 under the VWT-Test folder.")
    return value


def _utc(value):
    if value.utcoffset() is None:
        raise ValueError("Timezone required")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _query(target: str, start: datetime, end: datetime):
    test_path(target)
    if not timedelta(0) < end - start <= timedelta(seconds=60):
        raise ValueError("Invalid audit window")
    return ("*[System[Provider[@Name='Microsoft-Windows-Security-Auditing'] and EventID=4663 "
            f"and TimeCreated[@SystemTime >= '{_utc(start)}' and @SystemTime < '{_utc(end)}']] "
            f"and EventData[Data[@Name='ObjectName']='{target}']]")


def _api():
    api = c.WinDLL("wevtapi", use_last_error=True)
    ptr, word = c.c_void_p, c.c_uint32
    for name, result, args in [
        ("EvtQuery", ptr, [ptr, c.c_wchar_p, c.c_wchar_p, word]),
        ("EvtNext", c.c_int, [ptr, word, c.POINTER(ptr), word, word, c.POINTER(word)]),
        ("EvtRender", c.c_int, [ptr, ptr, word, word, ptr, c.POINTER(word), c.POINTER(word)]),
        ("EvtClose", c.c_int, [ptr]),
    ]:
        function = getattr(api, name)
        function.restype, function.argtypes = result, args
    return api


def read_candidates(target: str, start: datetime, end: datetime):
    xpath = _query(target, start, end)
    api = _api()
    query = api.EvtQuery(None, "Security", xpath, EVT_QUERY_CHANNEL_PATH)
    if not query:
        raise c.WinError(c.get_last_error())
    try:
        buffer = c.create_unicode_buffer(MAX_BYTES + 1)
        used, count, returned = c.c_uint32(), c.c_uint32(), c.c_uint32()
        candidates = []
        for index in range(LIMIT + 1):
            handle = c.c_void_p()
            if not api.EvtNext(query, 1, c.byref(handle), 1000, 0, c.byref(returned)):
                error = c.get_last_error()
                if error == ERROR_NO_MORE_ITEMS:
                    return candidates, False
                raise c.WinError(error)
            try:
                if index == LIMIT:
                    return candidates, True
                if not api.EvtRender(None, handle, EVT_RENDER_EVENT_XML, c.sizeof(buffer),
                                     buffer, c.byref(used), c.byref(count)):
                    raise c.WinError(c.get_last_error())
                event = parse_event(buffer.value)
                if event and event.object_name == target and start <= event.occurred_at < end:
                    candidates.append(event)
            finally:
                api.EvtClose(handle)
    finally:
        api.EvtClose(query)
