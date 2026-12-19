"""Probe the Windows ETW controller without enabling any event provider."""

import argparse
import ctypes as c
import json
import sys
import time


SESSION = "VWT-FileAudit"
REAL_TIME_MODE = 0x100
TRACED_GUID = 0x20000
CONTROL_STOP = 1
U32 = c.c_uint32
U64 = c.c_uint64


class _Wnode(c.Structure):
    _fields_ = [
        ("BufferSize", U32), ("ProviderId", U32), ("HistoricalContext", U64),
        ("TimeStamp", c.c_int64), ("Guid", c.c_ubyte * 16),
        ("ClientContext", U32), ("Flags", U32),
    ]


class _Properties(c.Structure):
    # EVENT_TRACE_PROPERTIES, followed by space for the returned UTF-16 names.
    _fields_ = [
        ("Wnode", _Wnode), ("BufferSize", U32), ("MinimumBuffers", U32),
        ("MaximumBuffers", U32), ("MaximumFileSize", U32), ("LogFileMode", U32),
        ("FlushTimer", U32), ("EnableFlags", U32), ("AgeLimit", c.c_int32),
        ("NumberOfBuffers", U32), ("FreeBuffers", U32), ("EventsLost", U32),
        ("BuffersWritten", U32), ("LogBuffersLost", U32), ("RealTimeBuffersLost", U32),
        ("LoggerThreadId", c.c_void_p), ("LogFileNameOffset", U32), ("LoggerNameOffset", U32),
        ("logger", c.c_uint16 * 1025), ("filename", c.c_uint16 * 1025),
    ]


def _properties():
    props = _Properties()
    props.Wnode.BufferSize = c.sizeof(props)
    props.Wnode.Flags = TRACED_GUID
    props.Wnode.ClientContext = 1  # Performance counter clock
    props.LoggerNameOffset = _Properties.logger.offset
    props.LogFileMode = REAL_TIME_MODE
    props.BufferSize = 64  # KiB per buffer
    props.FlushTimer = 1
    return props


def _api():
    dll = c.WinDLL("advapi32")
    start, control = dll.StartTraceW, dll.ControlTraceW
    start.argtypes = [c.POINTER(U64), c.c_wchar_p, c.POINTER(_Properties)]
    control.argtypes = [U64, c.c_wchar_p, c.POINTER(_Properties), U32]
    start.restype = control.restype = U32
    return start, control


def probe(consumer=None, *, enable=None, action=None):
    result = {"session": SESSION, "capture_verified": False, "stop_requested": False}
    if sys.platform != "win32":
        return dict(result, status="unsupported_platform")
    try:
        start, control = _api()
    except (AttributeError, OSError):
        return dict(result, status="api_unavailable")

    handle = U64()
    props = _properties()
    stopped = _properties()
    stopped.LogFileNameOffset = _Properties.filename.offset
    code = start(c.pointer(handle), SESSION, c.pointer(props))
    if code:
        reason = {5: "access_denied", 183: "session_exists"}.get(code, "start_failed")
        return dict(result, status=reason, winerror=code)
    try:
        # Do not race ProcessTrace against immediate teardown on an enable failure.
        error_code = enable(handle.value) if enable is not None else 0
        if error_code:
            result.update(provider_error=error_code)
        else:
            try:
                if consumer is not None:
                    consumer.start()
            except (OSError, AttributeError, RuntimeError) as error:
                result.update(consumer_ok=False, consumer_error=getattr(error, "errno", None))
            else:
                if action is None:
                    time.sleep(1)
                else:
                    result.update(action(handle.value))
    except KeyboardInterrupt:
        result["interrupted"] = True
    finally:
        # Never look up by name: a different owner may have started a replacement.
        result["stop_requested"] = True
        try:
            code = control(handle.value, None, c.pointer(stopped), CONTROL_STOP)
        finally:
            if consumer is not None:
                result.update(consumer.finish())
        if code:
            raise OSError(code, "ETW stop not confirmed")
    return dict(result, status="session_stopped", events_lost=stopped.EventsLost,
                buffers_lost=stopped.RealTimeBuffersLost)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--probe", action="store_true", help="Run an empty one-second session.")
    mode.add_argument("--probe-consumer", action="store_true",
                      help="Attach a real-time consumer to an empty one-second session.")
    args = parser.parse_args(argv)
    consumer = None
    if args.probe_consumer:
        from .etw_consumer import Consumer
        consumer = Consumer(lambda *args, **kwargs: None)
    try:
        result = probe(consumer)
    except OSError as error:
        result = {"session": SESSION, "capture_verified": False, "status": "stop_unconfirmed",
                  "winerror": error.errno}
    print(json.dumps(result, indent=2))
    ok = result["status"] == "session_stopped" and result.get("consumer_ok", True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
