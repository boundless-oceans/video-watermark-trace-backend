"""Observe file notifications in one explicitly selected Windows directory."""

import argparse
import ctypes as c
import hashlib
import secrets
import struct
import sys
from pathlib import Path, PureWindowsPath

from .volume_watch import emit


ACTIONS = {1: "created", 2: "deleted", 3: "modified", 4: "renamed_from", 5: "renamed_to"}
ERROR_NOTIFY_ENUM_DIR = 1022
FILE_LIST_DIRECTORY = 1
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
# FILE_NOTIFY_CHANGE_FILE_NAME | SIZE | LAST_WRITE
FILTER = 0x01 | 0x08 | 0x10


def name_id(raw: bytes, key: bytes) -> str:
    return hashlib.blake2s(raw, key=key, digest_size=8).hexdigest()


def decode(data, key):
    """Discard incomplete batches and never print the original names."""
    records = []
    offset = 0
    while len(data) - offset >= 12:
        step, action, size = struct.unpack_from("<III", data, offset)
        end = offset + 12 + size
        if not size or size % 2 or end > len(data) or action not in ACTIONS:
            break
        raw = data[offset + 12:end]
        name = raw.decode("utf-16-le", errors="surrogatepass")
        records.append({
            "event": ACTIONS[action],
            "name_id": name_id(raw, key),
            "mp4": PureWindowsPath(name).suffix.lower() == ".mp4",
        })
        if step == 0:
            return records
        if step < 12 + size or step % 4:
            break
        offset += step
    return [{"event": "notification_gap"}]


class _Overlapped(c.Structure):
    _fields_ = [("internal", c.c_size_t), ("high", c.c_size_t),
                ("offset", c.c_uint32), ("offset_high", c.c_uint32), ("event", c.c_void_p)]


def _kernel():
    kernel = c.WinDLL("kernel32", use_last_error=True)
    ptr, word, flag = c.c_void_p, c.c_uint32, c.c_int
    for name, result, args in [
        ("CreateFileW", ptr, [c.c_wchar_p, word, word, ptr, word, word, ptr]),
        ("GetDriveTypeW", word, [c.c_wchar_p]),
        ("CreateEventW", ptr, [ptr, flag, flag, c.c_wchar_p]),
        ("ReadDirectoryChangesW", flag, [ptr, ptr, word, flag, word, ptr, ptr, ptr]),
        ("WaitForSingleObject", word, [ptr, word]),
        ("GetOverlappedResult", flag, [ptr, ptr, ptr, flag]),
        ("CancelIoEx", flag, [ptr, ptr]),
        ("CloseHandle", flag, [ptr]),
    ]:
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args
    return kernel


def watch(directory, report=emit, *, recursive=False, should_stop=None, session_key=None):
    kernel = _kernel()
    key = secrets.token_bytes(16) if session_key is None else session_key
    if not isinstance(key, bytes) or len(key) != 16:
        raise ValueError("Expected a 16-byte session key")
    buffer = (c.c_uint32 * 8192)()
    count = c.c_uint32()
    # Share read, write and delete. OPEN_EXISTING never creates the directory.
    handle = kernel.CreateFileW(str(directory), FILE_LIST_DIRECTORY, 7, None, 3,
                                FILE_FLAG_OVERLAPPED | FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    signal = None
    try:
        signal = kernel.CreateEventW(None, True, False, None)
        if not signal:
            raise c.WinError(c.get_last_error())
        first = True
        while True:
            operation = _Overlapped(event=signal)
            request = c.byref(operation)
            try:
                if not kernel.ReadDirectoryChangesW(handle, buffer, c.sizeof(buffer), recursive,
                                                    FILTER, None, request, None):
                    raise c.WinError(c.get_last_error())
                if first:
                    report(event="watching")
                    first = False
                while True:
                    result = kernel.WaitForSingleObject(signal, 250)
                    if should_stop is not None and should_stop():
                        kernel.CancelIoEx(handle, request)
                        kernel.GetOverlappedResult(handle, request, c.byref(count), True)
                        return
                    if result == 0:
                        break
                    if result != 258:  # WAIT_TIMEOUT lets Python process Ctrl+C.
                        raise c.WinError(c.get_last_error())
                if not kernel.GetOverlappedResult(handle, request, c.byref(count), False):
                    raise c.WinError(c.get_last_error())
            except BaseException:
                # Ctrl+C may arrive while the kernel still owns the buffer.
                kernel.CancelIoEx(handle, request)
                kernel.GetOverlappedResult(handle, request, c.byref(count), True)
                raise
            for item in decode(c.string_at(buffer, count.value), key):
                report(**item)
    finally:
        if signal:
            kernel.CloseHandle(signal)
        kernel.CloseHandle(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("Windows required")
    try:
        directory = args.directory.resolve(strict=True)
        if (not directory.is_dir() or directory == directory.parent
                or _kernel().GetDriveTypeW(directory.anchor) not in (2, 3)):
            parser.error("Select a local subdirectory, not a drive root or network share")
        watch(directory)
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        code = getattr(error, "winerror", None)
        emit(event="notification_gap" if code == ERROR_NOTIFY_ENUM_DIR else "watch_failed", code=code)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
