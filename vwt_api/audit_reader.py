"""Bounded Windows Security query for one synthetic MP4 during a local experiment."""

import argparse
import ctypes as c
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def target_path(target: str, device: str | None = None) -> str:
    test_path(target)
    if device is not None:
        if not re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", device):
            raise ValueError("Invalid device mapping")
        return device + target[2:]
    return target


def _query(target: str, start: datetime, end: datetime, device=None):
    target = target_path(target, device)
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
    candidates, truncated, _ = _read(target, start, end)
    return candidates, truncated


def _read(target, start, end, device=None):
    xpath = _query(target, start, end, device)
    expected = target_path(target, device)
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
                    return candidates, False, index
                raise c.WinError(error)
            try:
                if index == LIMIT:
                    return candidates, True, index
                if not api.EvtRender(None, handle, EVT_RENDER_EVENT_XML, c.sizeof(buffer),
                                     buffer, c.byref(used), c.byref(count)):
                    raise c.WinError(c.get_last_error())
                event = parse_event(buffer.value)
                if event and event.object_name == expected and start <= event.occurred_at < end:
                    candidates.append(event)
            finally:
                api.EvtClose(handle)
    finally:
        api.EvtClose(query)


def _mapping(drive):
    query = c.WinDLL("kernel32", use_last_error=True).QueryDosDeviceW
    query.argtypes = [c.c_wchar_p, c.c_wchar_p, c.c_uint32]
    query.restype = c.c_uint32
    buffer = c.create_unicode_buffer(32768)
    if query(drive, buffer, len(buffer)) and re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", buffer.value):
        return buffer.value
    return None


def diagnose(target, created):
    test_path(target)
    start = created - timedelta(seconds=30)
    end = created + timedelta(seconds=30)
    result = {"start_utc": _utc(start), "end_utc": _utc(end)}
    for kind, device in (("drive", None), ("current_device", _mapping(target[:2]))):
        if kind == "current_device" and not device:
            result[kind] = {"status": "mapping_unavailable"}
            continue
        items, truncated, count = _read(target, start, end, device)
        result[kind] = {"events_4663": count, "write_candidates": len(items), "truncated": truncated}
    return result


def _created_at(value):
    stamp = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
    if stamp.utcoffset() is None:
        raise argparse.ArgumentTypeError("Include the UTC offset, e.g. +08:00")
    return stamp.astimezone(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Recheck a test file without changing audit policy.")
    parser.add_argument("--diagnose", required=True, type=test_path)
    parser.add_argument("--created-at", type=_created_at, help="Original creation time with UTC offset, even if deleted")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("Windows required")
    try:
        created = args.created_at
        if created is None:
            info = Path(args.diagnose).stat()
            created = datetime.fromtimestamp(getattr(info, "st_birthtime", info.st_ctime), timezone.utc)
        print(json.dumps(diagnose(args.diagnose, created), indent=2))
    except FileNotFoundError:
        print(json.dumps({"status": "target_missing", "hint": "Supply --created-at with the original UTC offset"}))
        return 1
    except (OSError, ValueError, OverflowError) as error:
        print(json.dumps({"status": "diagnosis_failed", "winerror": getattr(error, "winerror", None)}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
