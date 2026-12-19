"""Opt-in Kernel-File Write probe restricted to this process. No path or ETL output."""

import argparse
import ctypes as c
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

from . import etw_schema, etw_session
from .etw_consumer import Consumer
from .etw_preflight import PROVIDER, snapshot
from .etw_session import U32, U64


PID_FILTER = 0x80000004
WRITE_KEYWORD = 0x200
PATTERN = ((0, 4093), (4093, 8191), (12284, 2039))


class _Filter(c.Structure):
    _fields_ = [("Ptr", U64), ("Size", U32), ("Type", U32)]


class _Parameters(c.Structure):
    _fields_ = [("Version", U32), ("EnableProperty", U32), ("ControlFlags", U32),
                ("SourceId", c.c_ubyte * 16), ("EnableFilterDesc", c.POINTER(_Filter)),
                ("FilterDescCount", U32)]


def _enable(handle):
    enable = c.WinDLL("advapi32").EnableTraceEx2
    enable.argtypes = [U64, c.c_void_p, U32, c.c_ubyte, U64, U64, U32, c.POINTER(_Parameters)]
    enable.restype = U32
    pid = U32(os.getpid())
    descriptor = _Filter(c.addressof(pid), c.sizeof(pid), PID_FILTER)
    params = _Parameters(Version=2, EnableFilterDesc=c.pointer(descriptor), FilterDescCount=1)
    guid = c.create_string_buffer(PROVIDER.bytes_le, 16)
    return enable(handle, guid, 1, 5, WRITE_KEYWORD, 0, 2000, c.pointer(params))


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


def _exercise(stream):
    for offset, size in PATTERN:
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


def run():
    if sys.platform != "win32" or c.sizeof(c.c_void_p) != 8:
        return {"status": "unsupported_platform", "capture_verified": False}
    metadata = snapshot()
    if metadata.get("keywords", {}).get("WRITE") != hex(WRITE_KEYWORD):
        return {"status": "write_keyword_unavailable", "capture_verified": False}
    try:
        decode = etw_schema.payload_decoder(etw_schema._read_manifest(), 8)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {"status": "schema_unavailable", "capture_verified": False}
    elevated = _elevated()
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
    parser.add_argument("--self-test", action="store_true", required=True,
                        help="Enable only this PID's writes for three synthetic requests.")
    parser.parse_args(argv)
    try:
        result = run()
    except OSError as error:
        result = {"status": "probe_error", "capture_verified": False,
                  "winerror": getattr(error, "winerror", None) or error.errno,
                  "session": etw_session.SESSION}
    print(json.dumps(result, indent=2))
    return 0 if result["capture_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
