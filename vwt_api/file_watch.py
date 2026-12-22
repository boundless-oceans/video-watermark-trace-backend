"""Observe file notifications in one explicitly selected Windows directory."""

import argparse
import ctypes as c
import hashlib
import os
import secrets
import sqlite3
import stat
import struct
import sys
import time
from contextlib import closing
from pathlib import Path, PureWindowsPath

from .config import load_settings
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


def decode(data, key, *, matcher=None):
    """Discard incomplete batches and never print the original names."""
    records = []
    names = []
    offset = 0
    while len(data) - offset >= 12:
        step, action, size = struct.unpack_from("<III", data, offset)
        end = offset + 12 + size
        if not size or size % 2 or end > len(data) or action not in ACTIONS:
            break
        raw = data[offset + 12:end]
        name = raw.decode("utf-16-le", errors="surrogatepass")
        if matcher is not None:
            names.append(name)
        records.append({
            "event": ACTIONS[action],
            "name_id": name_id(raw, key),
            "mp4": PureWindowsPath(name).suffix.lower() == ".mp4",
        })
        if step == 0:
            if matcher is not None:
                for item, relative in zip(records, names):
                    matcher.notify(item, relative)
            return records
        if step < 12 + size or step % 4:
            break
        offset += step
    return [{"event": "notification_gap"}]


def _digest(path, size):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size != size or not stat.S_ISREG(before.st_mode):
            return None
        remaining = size
        while remaining:
            block = stream.read(min(remaining, 128 * 1024))
            if not block:
                return None
            digest.update(block)
            remaining -= len(block)
        after = path.stat()
        if (not os.path.samestat(before, after) or after.st_size != size
                or before.st_mtime_ns != after.st_mtime_ns):
            return None
    return digest.digest()


class _FileMatcher:
    """Coalesce notifications and restrict reads to regular files in the selected tree."""

    def __init__(self, directory):
        self.resolved = directory.resolve(strict=True)
        # Resolving a Windows volume GUID can turn it back into a reusable drive letter.
        self.directory = directory
        self.pending = {}
        self.recent_exports = {}
        self.overflow = False

    def notify(self, item, name):
        key = item["name_id"]
        self.pending.pop(key, None)
        if item["event"] != "modified":
            self.recent_exports.pop(key, None)
        if item["event"] in ("created", "modified", "renamed_to"):
            if len(self.pending) >= 128:
                self.overflow = True
                return
            self.pending[key] = (name, time.monotonic() + 0.5, 0)

    def _check(self, name):
        relative = PureWindowsPath(name)
        if relative.anchor or ".." in relative.parts or ":" in name or "\0" in name:
            return "ignored"
        path = self.directory
        if getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return "ignored"
        for part in relative.parts:
            path /= part
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return "ignored"
        if not path.is_file():
            return "ignored"
        if not path.resolve(strict=True).is_relative_to(self.resolved):
            return "ignored"
        return self._match(path, path.stat().st_size)

    def _match(self, path, size):
        raise NotImplementedError

    def _emit_match(self, report, key, result):
        report(event="export_match", name_id=key, trace_ids=list(result))

    def _paused(self, report):
        return False

    def poll(self, report):
        if self.overflow:
            self.overflow = False
            report(event="match_queue_full")
        if self._paused(report):
            return
        for key, (name, due, attempts) in list(self.pending.items()):
            if time.monotonic() < due:
                continue
            del self.pending[key]
            try:
                status = self._check(name)
            except FileNotFoundError:
                self.recent_exports.pop(key, None)
                continue
            except (OSError, RuntimeError, sqlite3.Error):
                status = "retry"
            if status == "ignored":
                self.recent_exports.pop(key, None)
            if isinstance(status, tuple):
                # A trailing modification can arrive after the first hash completes.
                # Keep the window anchored to the last emitted hit.
                now = time.monotonic()
                previous = self.recent_exports.get(key)
                if previous and previous[0] == status and now < previous[1]:
                    break
                self.recent_exports.pop(key, None)
                if len(self.recent_exports) >= 128:
                    del self.recent_exports[next(iter(self.recent_exports))]
                self.recent_exports[key] = (status, now + 2.0)
                self._emit_match(report, key, status)
            elif status == "retry" and attempts < 3:
                self.pending[key] = (name, time.monotonic() + 0.5, attempts + 1)
            elif status != "ignored":
                report(event="match_unavailable" if status == "retry" else status, name_id=key)
            break


class SampleMatcher(_FileMatcher):
    def __init__(self, directory, sample):
        super().__init__(directory)
        self.size = sample.stat().st_size
        if not sample.is_file() or not 0 < self.size <= 16 * 1024 * 1024:
            raise ValueError("Expected a nonempty reference file of at most 16 MiB")
        self.digest = _digest(sample, self.size)
        if self.digest is None:
            raise ValueError("Reference changed during read")

    def _match(self, path, size):
        if size != self.size:
            return "ignored"
        digest = _digest(path, size)
        if digest is None:
            return "retry"
        return "sample_match" if digest == self.digest else "ignored"


class ExportMatcher(_FileMatcher):
    """Read current registrations without creating a database or opening stored media."""

    def __init__(self, directory, data_dir):
        super().__init__(directory)
        self.uri = (data_dir.resolve() / "assets.sqlite3").as_uri() + "?mode=ro"
        with self._connect() as db:
            db.execute("SELECT artifact_size_bytes, artifact_sha256, trace_id FROM export_records LIMIT 0")

    def _connect(self):
        return closing(sqlite3.connect(self.uri, uri=True, timeout=1))

    def _match(self, path, size):
        if size <= 0:
            return "ignored"
        with self._connect() as db:
            found = db.execute("""SELECT 1 FROM export_records WHERE artifact_size_bytes = ?
                                  AND artifact_sha256 IS NOT NULL LIMIT 1""", (size,)).fetchone()
        if not found:
            return "ignored"
        # Do not hold a SQLite reader lock while hashing a large file.
        digest = _digest(path, size)
        if digest is None:
            return "retry"
        with self._connect() as db:
            rows = db.execute("""SELECT trace_id FROM export_records
                                 WHERE artifact_size_bytes = ? AND artifact_sha256 = ?
                                 ORDER BY trace_id""", (size, digest.hex()))
            return tuple(row[0] for row in rows) or "ignored"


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


def watch(directory, report=emit, *, recursive=False, should_stop=None, session_key=None, matcher=None):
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
                    if matcher is not None and result in (0, 258):
                        matcher.poll(report)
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
            for item in decode(c.string_at(buffer, count.value), key, matcher=matcher):
                report(**item)
    finally:
        if signal:
            kernel.CloseHandle(signal)
        kernel.CloseHandle(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--match-sample", type=Path, metavar="MP4",
                      help="Recursively compare changed files with a synthetic sample (max 16 MiB).")
    mode.add_argument("--match-exports", action="store_true",
                      help="Recursively compare changed files with registered export digests.")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("Windows required")
    try:
        directory = args.directory.resolve(strict=True)
        if (not directory.is_dir() or directory == directory.parent
                or _kernel().GetDriveTypeW(directory.anchor) not in (2, 3)):
            parser.error("Select a local subdirectory, not a drive root or network share")
        matcher = SampleMatcher(directory, args.match_sample) if args.match_sample else None
        if args.match_exports:
            matcher = ExportMatcher(directory, load_settings().data_dir)
        watch(directory, recursive=matcher is not None, matcher=matcher)
    except sqlite3.Error:
        emit(event="export_index_unavailable")
        return 1
    except ValueError as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        code = getattr(error, "winerror", None)
        emit(event="notification_gap" if code == ERROR_NOTIFY_ENUM_DIR else "watch_failed", code=code)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
