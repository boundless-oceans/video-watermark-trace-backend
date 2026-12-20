"""Opt-in Kernel-File probe for this process or its copy worker. No path or ETL output."""

import argparse
import ctypes as c
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from . import audit_reader, etw_match, etw_schema, etw_session
from .etw_consumer import Consumer
from .etw_preflight import PROVIDER, snapshot
from .etw_session import U32, U64


PID_FILTER = 0x80000004
WRITE_KEYWORD = 0x200
CREATE_KEYWORD = 0x80
PATTERN = ((0, 4093), (4093, 8191), (12284, 2039))
CONTROL = (PATTERN[0], (4093, 3079))
COPY_BLOCK = 128 * 1024
MAX_COPY = 16 * 1024 * 1024


class _Filter(c.Structure):
    _fields_ = [("Ptr", U64), ("Size", U32), ("Type", U32)]


class _Parameters(c.Structure):
    _fields_ = [("Version", U32), ("EnableProperty", U32), ("ControlFlags", U32),
                ("SourceId", c.c_ubyte * 16), ("EnableFilterDesc", c.POINTER(_Filter)),
                ("FilterDescCount", U32)]


def _enable(handle, *, paths=False, worker_pid=None):
    enable = c.WinDLL("advapi32").EnableTraceEx2
    enable.argtypes = [U64, c.c_void_p, U32, c.c_ubyte, U64, U64, U32, c.POINTER(_Parameters)]
    enable.restype = U32
    pid = U32(os.getpid() if worker_pid is None else worker_pid)
    descriptor = _Filter(c.addressof(pid), c.sizeof(pid), PID_FILTER)
    params = _Parameters(Version=2, EnableFilterDesc=c.pointer(descriptor), FilterDescCount=1)
    guid = c.create_string_buffer(PROVIDER.bytes_le, 16)
    mask = WRITE_KEYWORD | CREATE_KEYWORD if paths else WRITE_KEYWORD
    return enable(handle, guid, 1, 5, mask, 0, 2000, c.pointer(params))


def _elevated():
    """Read TokenElevation from the current process token without changing privileges."""
    query = c.WinDLL("advapi32").GetTokenInformation
    query.argtypes = [c.c_void_p, U32, c.POINTER(U32), U32, c.POINTER(U32)]
    query.restype = c.c_int
    value, size = U32(), U32()
    # GetCurrentProcessToken() is the Windows SDK pseudo-handle -4.
    if query(c.c_void_p(-4), 20, c.pointer(value), c.sizeof(value), c.pointer(size)):
        return bool(value.value)
    return None


def _exercise(stream, pattern=PATTERN):
    for offset, size in pattern:
        if stream.tell() != offset or stream.write(bytes(size)) != size:
            return {"write_probe": "short_write"}
    return {"write_probe": "issued"}


def _peak_bytes():
    # PROCESS_MEMORY_COUNTERS: two DWORDs followed by eight SIZE_T fields.
    class Counters(c.Structure):
        _fields_ = [("cb", U32), ("faults", U32), ("peak", c.c_size_t),
                    ("remaining", c.c_size_t * 7)]

    kernel = c.WinDLL("kernel32")
    query = kernel.K32GetProcessMemoryInfo
    query.argtypes = [c.c_void_p, c.POINTER(Counters), U32]
    query.restype = c.c_int
    counters = Counters(cb=c.sizeof(Counters))
    if query(c.c_void_p(-1), c.pointer(counters), counters.cb):
        return counters.peak
    return None


def _run(decode, stream):
    matched = set()
    delivered = threading.Event()

    def receive(*args, **kwargs):
        event = decode(*args, **kwargs)
        pair = event.fields["ByteOffset"], event.fields["IOSize"]
        if pair in PATTERN:
            matched.add(pair)
            if len(matched) == len(PATTERN):
                delivered.set()

    def exercise(_handle):
        state = _exercise(stream)
        if state["write_probe"] == "issued":
            # Allow two one-second flush intervals before draining on stop.
            delivered.wait(2)
        return state

    consumer = Consumer(receive, write_pid=os.getpid())
    start, cpu = time.monotonic(), time.process_time()
    result = etw_session.probe(consumer, enable=_enable, action=exercise)
    if "provider_error" in result:
        result.update(write_probe="enable_failed", winerror=result.pop("provider_error"))
    result.update(elapsed_ms=round((time.monotonic() - start) * 1000),
                  process_cpu_ms=round((time.process_time() - cpu) * 1000),
                  expected_ranges=len(PATTERN), matched_ranges=len(matched))
    result["capture_verified"] = (
        result["status"] == "session_stopped" and result.get("consumer_ok") is True
        and result.get("write_probe") == "issued" and not result.get("interrupted")
        and result["events_lost"] == result["buffers_lost"] == 0 and len(matched) == len(PATTERN)
    )
    return result


def _capture_paths(decode, paths, write, *, worker_pid=None):
    # Keep handles open through session stop to prevent file object reuse.
    device = audit_reader._mapping(paths["target"].drive)
    aliases = {}
    for label, path in paths.items():
        aliases[str(path).lower()] = label
        if device:
            aliases[(device + str(path)[2:]).lower()] = label
    events = []

    def receive(*args, **kwargs):
        if len(events) >= 512:
            raise ValueError("Probe record limit reached")
        event = decode(*args, **kwargs)
        if event.task == "Create":
            # Discard unrelated names while preserving conflicts on reused IDs.
            label = aliases.get(event.fields["FileName"].lower())
            event = replace(event, fields={"FileObject": event.fields["FileObject"], "FileName": label})
        events.append(event)

    def issue(_handle):
        streams = {}
        if worker_pid is None:
            streams = {key: stack.enter_context(path.open("xb", buffering=0)) for key, path in paths.items()}
        state = write(streams)
        if state["write_probe"] == "issued":
            time.sleep(2)
        return state

    consumer = Consumer(receive, write_pid=os.getpid() if worker_pid is None else worker_pid, include_create=True)
    start, cpu = time.monotonic(), time.process_time()
    with ExitStack() as stack:
        result = etw_session.probe(consumer, enable=lambda h: _enable(h, paths=True, worker_pid=worker_pid),
                                   action=issue)
    if "provider_error" in result:
        result.update(write_probe="enable_failed", winerror=result.pop("provider_error"))
    result.update(elapsed_ms=round((time.monotonic() - start) * 1000),
                  process_cpu_ms=round((time.process_time() - cpu) * 1000))
    rows = etw_match.correlate(events) if result.get("thread_exited") else []
    result.update(create_records=sum(e.task == "Create" for e in events),
                  write_records=len(rows), unresolved_writes=sum(r.path is None for r in rows))
    result["capture_clean"] = (
        result["status"] == "session_stopped" and result.get("consumer_ok") is True
        and result.get("write_probe") == "issued" and not result.get("interrupted")
        and result["events_lost"] == result["buffers_lost"] == 0
    )
    return result, rows


def _path_probe(decode, directory):
    paths = {label: directory / (label + ".bin") for label in ("target", "control")}

    def write(streams):
        state = _exercise(streams["control"], CONTROL)
        return _exercise(streams["target"]) if state["write_probe"] == "issued" else state

    result, rows = _capture_paths(decode, paths, write)
    ranges = {label: {(r.offset, r.requested) for r in rows if r.path == label} for label in paths}
    result.update(target_matches=len(ranges["target"].intersection(PATTERN)),
                  control_matches=len(ranges["control"].intersection(CONTROL)),
                  unexpected_ranges=sum(len(ranges[k].difference(pattern))
                                        for k, pattern in (("target", PATTERN), ("control", CONTROL))))
    result["capture_verified"] = (result["capture_clean"] and ranges["target"] == set(PATTERN)
                                  and ranges["control"] == set(CONTROL))
    return result


def _child_capture(decode, source, target, size):
    script = Path(__file__).with_name("etw_copy_child.py")
    with subprocess.Popen([sys.executable, "-I", "-S", str(script)], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        def issue(_streams):
            request = json.dumps([str(source), str(target), size]).encode("ascii") + b"\n"
            try:
                child.communicate(request, timeout=10)
            except subprocess.TimeoutExpired:
                return {"write_probe": "child_timeout"}
            return {"write_probe": "issued" if child.returncode == 0 else "child_failed"}

        try:
            result, rows = _capture_paths(decode, {"target": target}, issue, worker_pid=child.pid)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
        result.update(observer_pid=os.getpid(), worker_pid=child.pid, worker_exit=child.returncode)
        return result, [r for r in rows if r.process_id == child.pid]


def _copy_probe(decode, directory, source, *, child=False):
    if (source.suffix.lower() != ".mp4" or not source.is_file()
            or not 0 < source.stat().st_size <= MAX_COPY):
        return {"status": "invalid_mp4_input", "max_bytes": MAX_COPY, "capture_verified": False}
    target = directory / "copy.mp4"
    digest = hashlib.sha256()
    with source.open("rb") as original:
        size = os.fstat(original.fileno()).st_size
        if not 0 < size <= MAX_COPY:
            return {"status": "source_size_changed", "capture_verified": False}

        def write(streams):
            remaining = size
            while remaining:
                block = original.read(min(remaining, COPY_BLOCK))
                if not block or streams["target"].write(block) != len(block):
                    return {"write_probe": "short_copy"}
                digest.update(block)
                remaining -= len(block)
            if original.read(1):
                return {"write_probe": "source_grew"}
            os.fsync(streams["target"].fileno())
            return {"write_probe": "issued"}

        if child:
            remaining = size
            while remaining:
                block = original.read(min(remaining, COPY_BLOCK))
                if not block:
                    return {"status": "source_size_changed", "capture_verified": False}
                digest.update(block)
                remaining -= len(block)
            result, rows = _child_capture(decode, source, target, size)
        else:
            result, rows = _capture_paths(decode, {"target": target}, write)
    if result.get("write_probe") != "issued":
        return result

    readback = hashlib.sha256()
    with target.open("rb") as copied:
        while block := copied.read(COPY_BLOCK):
            readback.update(block)
    writes = [r for r in rows if r.path == "target" and r.requested]
    covered = etw_match._coverage(writes)
    # A hole and an equally large overshoot must not cancel each other out.
    exact = covered == size and all(r.offset + r.requested <= size for r in writes)
    matched = digest.digest() == readback.digest()
    result.update(source_bytes=size, target_requests=len(writes),
                  requested_bytes=sum(r.requested for r in writes), unique_requested_bytes=covered,
                  coverage_exact=exact, sha256_matched=matched,
                  capture_verified=result["capture_clean"] and exact and matched)
    return result


def run(*, paths=False, copy=None, child=False):
    if sys.platform != "win32" or c.sizeof(c.c_void_p) != 8:
        return {"status": "unsupported_platform", "capture_verified": False}
    metadata = snapshot()
    if metadata.get("keywords", {}).get("WRITE") != hex(WRITE_KEYWORD):
        return {"status": "write_keyword_unavailable", "capture_verified": False}
    if (paths or copy is not None) and metadata["keywords"].get("CREATE") != hex(CREATE_KEYWORD):
        return {"status": "create_keyword_unavailable", "capture_verified": False}
    try:
        decode = etw_schema.payload_decoder(etw_schema._read_manifest(), 8)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {"status": "schema_unavailable", "capture_verified": False}
    elevated = _elevated()
    if paths or copy is not None:
        with tempfile.TemporaryDirectory(prefix="vwt-etw-") as directory:
            root = Path(directory).resolve()
            result = _path_probe(decode, root) if copy is None else _copy_probe(decode, root, copy, child=child)
    else:
        with tempfile.TemporaryFile(buffering=0) as stream:
            result = _run(decode, stream)
    result["process_elevated"] = elevated
    if result.get("winerror") == 5:
        result["hint"] = {
            False: "Python is not elevated. Retry in an elevated PowerShell.",
            True: "Access denied despite elevation. Check ETW permissions and policy.",
            None: "Unable to determine Python token elevation.",
        }[elevated]
    result["process_peak_working_set_bytes"] = _peak_bytes()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--self-test", action="store_true", help="Check this PID's synthetic writes.")
    mode.add_argument("--path-test", action="store_true",
                      help="Correlate this PID's Create and Write events for two temporary files.")
    mode.add_argument("--copy-test", type=Path, metavar="MP4",
                      help="Copy a synthetic MP4 (up to 16 MiB) to temporary storage and check coverage and SHA-256.")
    mode.add_argument("--child-copy-test", type=Path, metavar="MP4",
                      help="Observe only a separate worker copying a synthetic MP4 (up to 16 MiB).")
    args = parser.parse_args(argv)
    try:
        result = run(paths=args.path_test, copy=args.copy_test or args.child_copy_test,
                     child=args.child_copy_test is not None)
    except OSError as error:
        result = {"status": "probe_error", "capture_verified": False,
                  "winerror": getattr(error, "winerror", None) or error.errno,
                  "session": etw_session.SESSION}
    print(json.dumps(result, indent=2))
    return 0 if result["capture_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
