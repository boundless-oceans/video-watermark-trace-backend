"""Opt-in single-process Kernel-File probes. No ETL output."""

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
import uuid
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from . import audit_reader, etw_match, etw_schema, etw_session, process_identity
from .etw_consumer import Consumer
from .etw_preflight import PROVIDER, snapshot
from .etw_session import U32, U64


PID_FILTER = 0x80000004
WRITE_KEYWORD = 0x200
CREATE_KEYWORD = 0x80
CREATE_NEW_FILE_KEYWORD = 0x1000
FILENAME_KEYWORD = 0x10
FILEIO_KEYWORD = 0x20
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


def _enable(handle, *, paths=False, worker_pid=None, new_file=False):
    enable = c.WinDLL("advapi32").EnableTraceEx2
    enable.argtypes = [U64, c.c_void_p, U32, c.c_ubyte, U64, U64, U32, c.POINTER(_Parameters)]
    enable.restype = U32
    pid = U32(os.getpid() if worker_pid is None else worker_pid)
    descriptor = _Filter(c.addressof(pid), c.sizeof(pid), PID_FILTER)
    params = _Parameters(Version=2, EnableFilterDesc=c.pointer(descriptor), FilterDescCount=1)
    guid = c.create_string_buffer(PROVIDER.bytes_le, 16)
    mask = WRITE_KEYWORD | CREATE_KEYWORD if paths else WRITE_KEYWORD
    if new_file:
        # Close (14) retires FileObject. Limit the broader FILEIO stream to shell probes.
        mask |= CREATE_NEW_FILE_KEYWORD | FILENAME_KEYWORD | FILEIO_KEYWORD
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


def _filtered_timing(events, rows):
    """Diagnose discarded shell writes within one session, never reassign a path."""
    filtered = {row.sequence for row in rows if row.path != "target"}
    totals = dict(before_first_binding=0, after_retirement=0, other_overlap=0, no_overlap=0)
    bindings = {"Create": "FileObject", "CreateNewFile": "FileObject", "NameCreate": "FileKey"}
    retirements = {"Close": "FileObject", "NameDelete": "FileKey"}
    # Keep the two identifier namespaces distinct even when their numeric values coincide.
    states = {}
    for event in events:
        field = bindings.get(event.task)
        if field and event.fields.get("FileName") == "target" and event.fields.get(field):
            states[field, event.fields[field]] = "before_first_binding"

    for event in events:
        field = bindings.get(event.task) or retirements.get(event.task)
        if field:
            key = field, event.fields.get(field)
            if key not in states:
                continue
            if event.task in bindings:
                if event.fields.get("FileName") == "target" or states[key] != "before_first_binding":
                    states[key] = "other_overlap"
            elif states[key] != "before_first_binding":
                states[key] = "after_retirement"
        elif event.task == "Write" and event.sequence in filtered:
            phases = {states[f, event.fields[f]] for f in ("FileObject", "FileKey")
                      if (f, event.fields.get(f)) in states}
            # Mixed evidence counts once and cannot establish a single timing category.
            category = phases.pop() if len(phases) == 1 else ("other_overlap" if phases else "no_overlap")
            totals[category] += 1
    return totals


def _capture_paths(decode, paths, write, *, worker_pid=None, target_only=False):
    # Keep handles open through session stop to prevent file object reuse.
    device = audit_reader._mapping(paths["target"].drive)
    aliases = {}
    for label, path in paths.items():
        aliases[str(path).lower()] = label
        if device:
            aliases[(device + str(path)[len(path.drive):]).lower()] = label
    events = []
    counts = {"Create": 0, "CreateNewFile": 0, "Close": 0, "Write": 0, "NameCreate": 0, "NameDelete": 0}

    def receive(*args, **kwargs):
        event = decode(*args, **kwargs)
        counts[event.task] += 1
        if event.task in ("Create", "CreateNewFile", "NameCreate"):
            key = "FileKey" if event.task == "NameCreate" else "FileObject"
            label = aliases.get(event.fields["FileName"].lower())
            event = replace(event, fields={key: event.fields[key], "FileName": label or "other"})
        elif event.task == "NameDelete":
            event = replace(event, fields={"FileKey": event.fields["FileKey"]})
        elif event.task == "Close":
            event = replace(event, fields={"FileObject": event.fields["FileObject"]})
        elif target_only:
            fields = {k: event.fields[k] for k in ("FileObject", "ByteOffset", "IOSize")}
            fields["FileKey"] = event.fields.get("FileKey")
            event = replace(event, fields=fields)
        if len(events) >= (16384 if target_only else 512):
            raise ValueError("Probe record limit reached")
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
        result = etw_session.probe(consumer, enable=lambda h: _enable(h, paths=True, worker_pid=worker_pid,
                                                                     new_file=target_only),
                                   action=issue)
    if "provider_error" in result:
        result.update(write_probe="enable_failed", winerror=result.pop("provider_error"))
    result.update(elapsed_ms=round((time.monotonic() - start) * 1000),
                  process_cpu_ms=round((time.process_time() - cpu) * 1000))
    if not result.get("thread_exited"):
        events = []
    # Correlate before filtering so a conflicting binding cannot disappear.
    events = etw_match._ordered(events)
    rows = etw_match._correlate_ordered(events)
    if target_only:
        result.update(filtered_identifier_timing=_filtered_timing(events, rows),
                      shell_other_writes=sum(r.path == "other" for r in rows),
                      shell_unknown_writes=sum(r.path_state == "unknown" for r in rows),
                      shell_ambiguous_writes=sum(r.path_state == "ambiguous" for r in rows))
        rows = [r for r in rows if r.path == "target"]
        events = [e for e in events if e.fields.get("FileName") == "target"]
    result.update(create_records=sum(e.task == "Create" for e in events),
                  write_records=len(rows), unresolved_writes=sum(r.path is None for r in rows))
    if target_only:
        result.update(shell_events=dict(counts),
                      target_new_files=sum(e.task == "CreateNewFile" and e.fields["FileName"] == "target"
                                           for e in events),
                      target_name_bindings=sum(e.task == "NameCreate" for e in events),
                      filtered_writes=counts["Write"] - len(rows))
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


def _snapshot_user(pid):
    try:
        return process_identity._read(pid)
    except OSError:
        return None


def _compare_user(before):
    """Compare primary tokens only when the original process is still identifiable."""
    if before is None:
        return "unavailable", None
    status = process_identity.recheck(before)
    if status != "consistent":
        return status, None
    observer = _snapshot_user(os.getpid())
    return status, observer.sid == before.sid if observer else None


def _child_capture(decode, source, target, size):
    script = Path(__file__).with_name("etw_copy_child.py")
    identity = {"worker_identity": "not_checked", "same_account": None, "attribution_verified": False}
    with subprocess.Popen([sys.executable, "-I", "-S", str(script), "--wait-for-check"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        ready = threading.Event()

        def receive():
            if child.stdout.read(1) == b"1":
                ready.set()

        reader = threading.Thread(target=receive, daemon=True)

        def issue(_streams):
            request = json.dumps([str(source), str(target), size]).encode("ascii") + b"\n"
            before = _snapshot_user(child.pid)
            reader.start()
            try:
                child.stdin.write(request)
                child.stdin.flush()
                reader.join(timeout=10)
                if reader.is_alive():
                    return {"write_probe": "child_timeout"}
                if not ready.is_set():
                    return {"write_probe": "child_failed"}
                identity["worker_identity"], identity["same_account"] = _compare_user(before)
                child.stdin.close()
                child.wait(timeout=5)
            except BrokenPipeError:
                return {"write_probe": "child_failed"}
            except subprocess.TimeoutExpired:
                return {"write_probe": "child_timeout"}
            return {"write_probe": "issued" if child.returncode == 0 else "child_failed"}

        try:
            result, rows = _capture_paths(decode, {"target": target}, issue, worker_pid=child.pid)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
            if reader.is_alive():
                reader.join()
        result.update(identity)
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

    return _verify_copy(result, rows, target, size, digest.digest())


def _verify_copy(result, rows, target, size, expected):
    readback = hashlib.sha256()
    with target.open("rb") as copied:
        if os.fstat(copied.fileno()).st_size != size:
            return dict(result, sha256_matched=False, capture_verified=False)
        while block := copied.read(COPY_BLOCK):
            readback.update(block)
    writes = [r for r in rows if r.path == "target" and r.requested]
    covered = etw_match._coverage(writes)
    # A hole and an equally large overshoot must not cancel each other out.
    exact = covered == size and all(r.offset + r.requested <= size for r in writes)
    matched = expected == readback.digest()
    result.update(source_bytes=size, target_requests=len(writes),
                  requested_bytes=sum(r.requested for r in writes), unique_requested_bytes=covered,
                  coverage_exact=exact, sha256_matched=matched,
                  capture_verified=result["capture_clean"] and exact and matched)
    return result


def _shell_pid():
    user = c.WinDLL("user32")
    window = user.GetShellWindow
    window.argtypes, window.restype = [], c.c_void_p
    lookup = user.GetWindowThreadProcessId
    lookup.argtypes, lookup.restype = [c.c_void_p, c.POINTER(U32)], U32
    hwnd, pid = window(), U32()
    if hwnd and lookup(hwnd, c.pointer(pid)):
        return pid.value
    return None


def _volume(path):
    from .terminal_write_client import DestinationError, _volume_info
    try:
        return _volume_info(path)
    except (DestinationError, OSError):
        return None


def _usb_root(letter):
    letter = letter.strip().rstrip(":").upper()
    if len(letter) != 1 or letter not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        return None
    return Path(letter + ":/")


def _explorer_probe(decode, source, *, usb=False):
    pid = _shell_pid()
    if not pid:
        return {"status": "shell_unavailable", "capture_verified": False}
    if source.suffix.lower() != ".mp4" or not source.is_file():
        return {"status": "invalid_mp4_input", "capture_verified": False}
    with source.open("rb") as stream:
        data = stream.read(MAX_COPY + 1)
    if not 0 < len(data) <= MAX_COPY:
        return {"status": "invalid_mp4_input", "capture_verified": False}
    if usb:
        local = _volume(source.resolve().parent)
        drive = _usb_root(input("输入 U 盘盘符字母，例如 F，直接回车取消："))
        if drive is None:
            return {"status": "no_drive_selected", "capture_verified": False}
        selected = _volume(drive)
        if not selected or selected[0] != 2 or not local or local[0] != 3 or local[1] == selected[1]:
            return {"status": "expected_fixed_source_and_removable_target", "capture_verified": False}
        confirm = input(f"将在 {drive} 新建空测试目录，手动复制后保留副本。输入 Y 确认：")
        if confirm.strip().lower() != "y":
            return {"status": "cancelled", "capture_verified": False}
        if _volume(drive) != selected:
            return {"status": "volume_changed", "capture_verified": False}
    # Leave the user-facing directories intact. Other files might have been pasted there.
    # mkdtemp uses mode 0700. An elevated owner can exclude the desktop shell.
    # Use normal directory inheritance only for this interactive synthetic sample.
    root = source.resolve().parent / ("vwt-explorer-" + uuid.uuid4().hex[:12])
    root.mkdir()
    origin, dest = root / "1-source", root / "2-target"
    origin.mkdir()
    if usb:
        dest = drive / (root.name + "-2-target")
        if _volume(drive) != selected:
            return {"status": "volume_changed", "capture_verified": False}
    dest.mkdir()
    if usb:
        print("U 盘目标目录", dest)
    target = dest / "sample.mp4"
    sample = origin / target.name
    with sample.open("xb") as stream:
        stream.write(data)
    before = sample.stat()
    print("本轮目录", root, "，测试后保留。监测桌面外壳的文件事件，复查进程账号，不输出账号名或 SID。")
    for folder in (origin, dest):
        try:
            os.startfile(str(folder))
        except OSError as error:
            print("请手动打开", folder, "，打开窗口失败", getattr(error, "winerror", None))
    input("请先按回车开始，再复制或拖动 1-source 中的 sample.mp4。")
    if usb and _volume(dest) != selected:
        return {"status": "volume_changed", "capture_verified": False}
    if target.exists() or _shell_pid() != pid:
        return {"status": "target_exists_or_shell_changed", "capture_verified": False}

    def wait_for_copy(_streams):
        print("请在 30 秒内复制或拖动到 2-target。按住 Ctrl 拖动可复制。", flush=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if usb and _volume(dest) != selected:
                return {"write_probe": "volume_changed"}
            try:
                if target.is_file() and target.stat().st_size == len(data):
                    return {"write_probe": "issued"}
            except OSError:
                pass
            time.sleep(0.2)
        return {"write_probe": "copy_timeout"}

    shell_before = _snapshot_user(pid)
    result, rows = _capture_paths(decode, {"target": target}, wait_for_copy,
                                  worker_pid=pid, target_only=True)
    result.update(shell_pid=pid, observer_pid=os.getpid(), cross_volume=usb,
                  shell_identity="not_checked", same_account=None, attribution_verified=False)
    if result.get("write_probe") != "issued":
        return result
    if usb and _volume(dest) != selected:
        return dict(result, capture_verified=False, write_probe="volume_changed")
    if _shell_pid() != pid:
        return dict(result, capture_verified=False, write_probe="shell_or_target_changed",
                    shell_identity="shell_changed")
    if target.resolve() != target:
        return dict(result, capture_verified=False, write_probe="shell_or_target_changed")
    result["shell_identity"], result["same_account"] = _compare_user(shell_before)
    after = target.stat()
    same_id = None if usb else bool(before.st_ino and os.path.samestat(before, after))
    try:
        original = sample.stat()
    except FileNotFoundError:
        original = None
    result = _verify_copy(result, rows, target, len(data), hashlib.sha256(data).digest())
    if usb and _volume(dest) != selected:
        return dict(result, capture_verified=False, copy_verified=False, write_probe="volume_changed")
    result.update(source_present=original is not None, same_file_id=same_id)
    observation = "inconclusive"
    if result["sha256_matched"] and before.st_ino and (after.st_ino or usb):
        if original is None and same_id:
            observation = "move_candidate"
        elif original and os.path.samestat(before, original) and not same_id:
            observation = "copy_candidate"
    # Independent file evidence: verify that the original still has the expected
    # contents. A matching file ID alone does not exclude an in-place edit.
    copy_verified = False
    if observation == "copy_candidate":
        with sample.open("rb") as current:
            copy_verified = (os.path.samestat(before, os.fstat(current.fileno()))
                             and current.read(len(data) + 1) == data
                             and os.path.samestat(after, target.stat()))
        if not copy_verified:
            observation = "inconclusive"
    result.update(file_observation=observation, copy_verified=copy_verified)
    # A matching file ID does not attribute a move to the observed process.
    result["capture_verified"] = (result["capture_verified"] and copy_verified
                                  and result["shell_identity"] != "instance_changed")
    if not result["capture_clean"]:
        result["write_evidence"] = "incomplete_trace"
    elif not result.get("target_requests"):
        result["write_evidence"] = "no_target_writes"
    elif result["coverage_exact"]:
        result["write_evidence"] = "exact_coverage"
    else:
        result["write_evidence"] = "range_mismatch"
    return result


def run(*, paths=False, copy=None, child=False, explorer=None, usb=False):
    if sys.platform != "win32" or c.sizeof(c.c_void_p) != 8:
        return {"status": "unsupported_platform", "capture_verified": False}
    metadata = snapshot()
    if metadata.get("keywords", {}).get("WRITE") != hex(WRITE_KEYWORD):
        return {"status": "write_keyword_unavailable", "capture_verified": False}
    if (paths or copy or explorer) and metadata["keywords"].get("CREATE") != hex(CREATE_KEYWORD):
        return {"status": "create_keyword_unavailable", "capture_verified": False}
    try:
        decode = etw_schema.payload_decoder(etw_schema._read_manifest(), 8)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {"status": "schema_unavailable", "capture_verified": False}
    if explorer is not None and metadata["keywords"].get("FILEIO") != hex(FILEIO_KEYWORD):
        return {"status": "fileio_keyword_unavailable", "capture_verified": False}
    elevated = _elevated()
    if explorer is not None:
        if elevated is False:
            return {"status": "elevation_required", "process_elevated": False, "capture_verified": False}
        result = _explorer_probe(decode, explorer, usb=usb)
    elif paths or copy is not None:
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
    mode.add_argument("--explorer-test", type=Path, metavar="MP4",
                      help="Open two local folders for a manual shell copy of a synthetic MP4. Both folders remain.")
    mode.add_argument("--usb-test", type=Path, metavar="MP4",
                      help="Select a removable drive and manually copy a synthetic MP4 in Explorer.")
    args = parser.parse_args(argv)
    try:
        result = run(paths=args.path_test, copy=args.copy_test or args.child_copy_test,
                     child=args.child_copy_test is not None, explorer=args.explorer_test or args.usb_test,
                     usb=args.usb_test is not None)
    except (EOFError, KeyboardInterrupt):
        result = {"status": "cancelled", "capture_verified": False}
    except OSError as error:
        result = {"status": "probe_error", "capture_verified": False,
                  "winerror": getattr(error, "winerror", None) or error.errno,
                  "session": etw_session.SESSION}
    print(json.dumps(result, indent=2))
    return 0 if result["capture_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
