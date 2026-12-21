"""Inspect Kernel-File ETW metadata without starting or consuming a trace."""

import ctypes as c
import json
import struct
import sys
from uuid import UUID


PROVIDER = UUID("edd08927-9cc4-4e65-b970-c2560fb5c289")
KEYWORDS = ("FILENAME", "CREATE", "WRITE", "OP_END", "FILEIO")
PROVIDER_FIELD_KEYWORD = 0
ERROR_INSUFFICIENT_BUFFER = 122


def _keywords(data: bytes):
    # PROVIDER_FIELD_INFOARRAY header followed by fixed-size PROVIDER_FIELD_INFO records.
    if len(data) < 8:
        raise ValueError
    count, kind = struct.unpack_from("<II", data)
    strings = 8 + count * 16
    if kind != PROVIDER_FIELD_KEYWORD or strings > len(data):
        raise ValueError
    result = {}
    for offset in range(8, strings, 16):
        name, _, mask = struct.unpack_from("<IIQ", data, offset)
        if name < strings or name >= len(data) or name % 2:
            raise ValueError
        end = name
        while end + 1 < len(data) and data[end:end + 2] != b"\0\0":
            end += 2
        if end + 1 >= len(data):
            raise ValueError
        label = data[name:end].decode("utf-16-le")
        result[label] = mask
    return result


def _read():
    query = c.WinDLL("tdh", use_last_error=True).TdhEnumerateProviderFieldInformation
    query.argtypes = [c.c_void_p, c.c_int, c.c_void_p, c.POINTER(c.c_uint32)]
    query.restype = c.c_uint32
    guid = c.create_string_buffer(PROVIDER.bytes_le, 16)
    size = c.c_uint32()
    code = query(guid, PROVIDER_FIELD_KEYWORD, None, c.byref(size))
    if code not in (0, ERROR_INSUFFICIENT_BUFFER):
        raise OSError(code, "TDH metadata query failed")
    if not 8 <= size.value <= 1024 * 1024:
        raise ValueError
    buffer = c.create_string_buffer(size.value)
    code = query(guid, PROVIDER_FIELD_KEYWORD, buffer, c.byref(size))
    if code:
        raise OSError(code, "TDH metadata read failed")
    return _keywords(buffer.raw[:size.value])


def snapshot():
    result = {"provider": "Microsoft-Windows-Kernel-File", "capture_verified": False}
    if sys.platform != "win32":
        return dict(result, status="unsupported_platform")
    try:
        values = _read()
    except OSError as error:
        code = getattr(error, "winerror", None) or error.errno
        return dict(result, status="access_denied" if code == 5 else "metadata_unavailable", winerror=code)
    except (AttributeError, ValueError):
        return dict(result, status="metadata_unavailable")
    masks = {key: values.get("KERNEL_FILE_KEYWORD_" + key) for key in KEYWORDS}
    return dict(result, status="metadata_found" if all(masks.values()) else "metadata_incomplete",
                keywords={key: hex(mask) if mask else None for key, mask in masks.items()})


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
