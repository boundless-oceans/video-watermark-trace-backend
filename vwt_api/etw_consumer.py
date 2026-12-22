"""Real-time ETW consumer for the local probe. Does not enable providers."""

import ctypes as c
import threading

from .etw_preflight import PROVIDER
from .etw_session import SESSION, U32, U64


U16 = c.c_uint16
PTR = c.c_void_p
INVALID_HANDLE = PTR(-1).value
CLOSE_PENDING = 7007
MODE = 0x100 | 0x10000000 | 0x1000  # real time, EVENT_RECORD, raw timestamp


class _Record(c.Structure):
    # EVENT_HEADER with EVENT_DESCRIPTOR, followed by the EVENT_RECORD tail.
    _fields_ = [
        ("Size", U16), ("HeaderType", U16), ("Flags", U16), ("EventProperty", U16),
        ("ThreadId", U32), ("ProcessId", U32), ("TimeStamp", U64),
        ("ProviderId", c.c_ubyte * 16), ("Id", U16), ("Version", c.c_ubyte),
        ("Channel", c.c_ubyte), ("Level", c.c_ubyte), ("Opcode", c.c_ubyte),
        ("Task", U16), ("Keyword", U64), ("ProcessorTime", U64),
        ("ActivityId", c.c_ubyte * 16), ("BufferContext", U32),
        ("ExtendedDataCount", U16), ("UserDataLength", U16),
        ("ExtendedData", PTR), ("UserData", PTR), ("UserContext", PTR),
    ]


_Callback = getattr(c, "WINFUNCTYPE", c.CFUNCTYPE)(None, c.POINTER(_Record))


class _Logfile(c.Structure):
    # Windows x64 EVENT_TRACE_LOGFILEW. The two output-only SDK structs are opaque.
    _fields_ = [
        ("LogFileName", c.c_wchar_p), ("LoggerName", c.c_wchar_p),
        ("CurrentTime", U64), ("BuffersRead", U32), ("ProcessTraceMode", U32),
        ("CurrentEvent", U64 * 11), ("LogfileHeader", U64 * 35),
        ("BufferCallback", PTR), ("BufferSize", U32), ("Filled", U32),
        ("EventsLost", U32), ("EventRecordCallback", _Callback),
        ("IsKernelTrace", U32), ("Context", PTR),
    ]


def _api():
    dll = c.WinDLL("advapi32", use_last_error=True)
    op, process, close = dll.OpenTraceW, dll.ProcessTrace, dll.CloseTrace
    op.argtypes, op.restype = [c.POINTER(_Logfile)], U64
    process.argtypes, process.restype = [c.POINTER(U64), U32, PTR, PTR], U32
    close.argtypes, close.restype = [U64], U32
    return op, process, close


class Consumer:
    """One session, one callback thread. Only the file provider reaches the sink."""

    def __init__(self, sink, *, write_pid=None, include_create=False):
        self.sink = sink
        self.write_pid = write_pid
        self.event_ids = (10, 11, 12, 14, 16, 30) if include_create else (16,)
        self.received = 0
        self.failed = False
        self.handle = None
        self.process_code = None
        self.thread = threading.Thread(target=self._run, name="vwt-etw", daemon=True)
        self.log = _Logfile(LoggerName=SESSION, ProcessTraceMode=MODE,
                            EventRecordCallback=_Callback(self._receive))

    def _receive(self, pointer):
        # ETW owns the buffer only until this callback returns. Never retain its pointers.
        try:
            if self.failed:
                return
            record = pointer.contents
            if bytes(record.ProviderId) != PROVIDER.bytes_le:
                return
            if self.write_pid is not None and (record.ProcessId != self.write_pid or record.Id not in self.event_ids):
                return
            if record.UserDataLength and not record.UserData:
                raise ValueError("Missing ETW payload")
            data = c.string_at(record.UserData, record.UserDataLength) if record.UserDataLength else b""
            self.sink(record.Id, record.Version, data, ticks=record.TimeStamp,
                      sequence=self.received, process_id=record.ProcessId)
            self.received += 1
        except BaseException:
            # Exceptions must not cross the native callback boundary. Reject the rest of this run.
            self.failed = True

    def start(self):
        if c.sizeof(PTR) != 8 or c.sizeof(_Logfile) != 448 or c.sizeof(_Record) != 112:
            raise OSError(50, "Unsupported ETW consumer layout")
        op, self.process, self.close = _api()
        value = op(c.pointer(self.log))
        if value == INVALID_HANDLE:
            raise OSError(c.get_last_error(), "OpenTraceW failed")
        self.handle = U64(value)
        self.thread.start()

    def _run(self):
        self.process_code = self.process(c.pointer(self.handle), 1, None, None)

    def finish(self):
        """Called after the controller stops. Allow buffered events to drain first."""
        if self.handle is None:
            return {}
        if self.thread.ident is not None:
            self.thread.join(5)
        forced = self.thread.is_alive()
        code = self.close(self.handle.value)
        if forced:
            self.thread.join(2)
        exited = not self.thread.is_alive()
        ok = (not forced and exited and not self.failed and self.process_code == 0
              and code in (0, CLOSE_PENDING))
        return {"consumer_ok": ok, "thread_exited": exited, "forced_close": forced,
                "process_code": self.process_code, "close_code": code,
                "callback_failed": self.failed, "file_records": self.received}
