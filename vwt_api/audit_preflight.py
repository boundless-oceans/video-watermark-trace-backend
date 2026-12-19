"""Probe Windows audit prerequisites without retrieving any event records."""

import ctypes as c
import json
import sys
from uuid import UUID


SUBCATEGORIES = {
    "removable_storage": UUID("0cce9245-69ae-11d9-bed3-505054503030"),
    "file_system": UUID("0cce921d-69ae-11d9-bed3-505054503030"),
}
GUID = c.c_uint32 * 4


class _Policy(c.Structure):
    _fields_ = [("subcategory", GUID), ("flags", c.c_uint32), ("category", GUID)]


def _failure(code):
    return {"status": "access_denied" if code in (5, 1314) else "unknown", "winerror": code}


def _policy(api, subcategory):
    query = api.AuditQuerySystemPolicy
    query.argtypes = [c.POINTER(GUID), c.c_uint32, c.POINTER(c.POINTER(_Policy))]
    query.restype = c.c_ubyte
    api.AuditFree.argtypes = [c.c_void_p]
    api.AuditFree.restype = None
    guid = GUID.from_buffer_copy(subcategory.bytes_le)
    result = c.POINTER(_Policy)()
    if not query(c.byref(guid), 1, c.byref(result)):
        return _failure(c.get_last_error())
    try:
        flags = result.contents.flags
        if bytes(result.contents.subcategory) != subcategory.bytes_le or flags not in (0, 1, 2, 3, 4):
            return {"status": "unknown"}
        return {"status": "queried", "success": bool(flags & 1), "failure": bool(flags & 2)}
    finally:
        api.AuditFree(result)


def _security_query(api):
    api.EvtQuery.argtypes = [c.c_void_p, c.c_wchar_p, c.c_wchar_p, c.c_uint32]
    api.EvtQuery.restype = c.c_void_p
    api.EvtClose.argtypes = [c.c_void_p]
    api.EvtClose.restype = c.c_int
    # EvtQueryChannelPath. Never call EvtNext or render a record during preflight.
    handle = api.EvtQuery(None, "Security", "*[System[EventID=4663]]", 1)
    if not handle:
        return _failure(c.get_last_error())
    api.EvtClose(handle)
    return {"status": "opened"}


def snapshot():
    if sys.platform != "win32":
        return {"status": "unsupported_platform"}
    result = {"event_id": 4663, "attribution_verified": False}
    try:
        policy_api = c.WinDLL("advapi32", use_last_error=True)
        for name, guid in SUBCATEGORIES.items():
            result[name] = _policy(policy_api, guid)
    except (AttributeError, OSError):
        for name in SUBCATEGORIES:
            result.setdefault(name, {"status": "unknown"})
    try:
        result["security_query"] = _security_query(c.WinDLL("wevtapi", use_last_error=True))
    except (AttributeError, OSError):
        result["security_query"] = {"status": "unknown"}
    return result


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
