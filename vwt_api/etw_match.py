"""Offline correlation of decoded Kernel-File events from one trace session."""

from dataclasses import dataclass, field, replace
from typing import Iterable

from .audit_reader import target_path


@dataclass(frozen=True)
class Event:
    ticks: int
    sequence: int  # Stable source record number, including when replayed.
    task: str
    fields: dict = field(default_factory=dict, repr=False)
    process_id: int | None = None
    version: int = 0


@dataclass(frozen=True)
class Write:
    ticks: int
    sequence: int
    process_id: int | None
    thread_id: int | None
    offset: int
    requested: int
    path: str | None = field(repr=False)
    path_state: str
    completion: str = "missing"
    status: int | None = None
    segment: int = 0


def _ordered(events):
    unique = {}
    for event in events:
        if event.sequence in unique and unique[event.sequence] != event:
            raise ValueError("Conflicting ETW records at one sequence number")
        unique[event.sequence] = event
    return sorted(unique.values(), key=lambda event: (event.ticks, event.sequence))


def _bind(table, identifier, name):
    if identifier:
        # A new name without retirement makes the lifetime uncertain.
        if not isinstance(name, str) or not name or table.get(identifier, name) != name:
            table[identifier] = None
        else:
            table[identifier] = name


def _write(event, keys, objects):
    data = event.fields
    paths = {table[data[key]] for table, key in ((keys, "FileKey"), (objects, "FileObject"))
             if data.get(key) in table}
    if not paths:
        state, path = "unknown", None
    elif None in paths or len(paths) > 1:
        state, path = "ambiguous", None
    else:
        state, path = "candidate", paths.pop()
    thread = {0: "ThreadId", 1: "IssuingThreadId"}.get(event.version)
    if thread is None:
        raise ValueError("Unsupported Write version")
    offset, size = data.get("ByteOffset"), data.get("IOSize")
    if not _uint(offset, 64) or not _uint(size, 32):
        raise ValueError("Invalid write range")
    return Write(event.ticks, event.sequence, event.process_id, data.get(thread), offset, size, path, state)


def _uint(value, bits):
    return type(value) is int and 0 <= value < 1 << bits


def correlate(events: Iterable[Event]) -> list[Write]:
    """Return one row per Write. Gap denotes lost events or a discontinuity."""
    return _correlate_ordered(_ordered(events))


def _correlate_ordered(events):
    segment = 0
    keys, objects = {}, {}
    pending = {}  # IRP -> (outstanding count, unambiguous write index or None)
    writes = []
    for event in events:
        data = event.fields
        task = event.task
        if task == "Gap":
            segment += 1
            keys.clear()
            objects.clear()
            pending.clear()
            continue
        irp = data.get("Irp")
        if task == "OperationEnd":
            count, index = pending.pop(irp, (0, None))
            if count > 1:
                pending[irp] = (count - 1, None)
            if index is not None:
                status = data.get("Status")
                if not _uint(status, 32):
                    raise ValueError("Invalid operation status")
                writes[index] = replace(writes[index], completion="observed", status=status)
            continue

        # An intervening request with the same IRP invalidates the old pairing.
        count, index = pending.get(irp, (0, None))
        if irp:
            if index is not None:
                writes[index] = replace(writes[index], completion="ambiguous")
            pending[irp] = (count + 1, None)

        if task == "NameCreate":
            _bind(keys, data.get("FileKey"), data.get("FileName"))
        elif task == "NameDelete":
            keys.pop(data.get("FileKey"), None)
        elif task in ("Create", "CreateNewFile"):
            _bind(objects, data.get("FileObject"), data.get("FileName"))
        elif task == "Close":
            objects.pop(data.get("FileObject"), None)
        elif task == "Write":
            write = _write(event, keys, objects)
            if count:
                write = replace(write, completion="ambiguous")
            elif irp:
                pending[irp] = (1, len(writes))
            writes.append(replace(write, segment=segment) if segment else write)
    return writes


def _coverage(rows):
    """Union of half-open requested ranges. Never allocate a buffer per byte."""
    covered = right = 0
    for start, end in sorted((r.offset, r.offset + r.requested) for r in rows):
        covered += max(0, end - max(start, right))
        right = max(right, end)
    return covered


def summarize_target(events: Iterable[Event], target: str, *, device: str | None = None) -> dict:
    """Summarize requests for one synthetic path, not bytes persisted or a completed copy.

    Supply only a device mapping verified for the capture window. A PID is a
    grouping key within a segment, not proof of process or user identity.
    """
    paths = {target_path(target).lower(), target_path(target, device).lower()}
    ordered = _ordered(events)
    groups = {}
    for row in _correlate_ordered(ordered):
        if row.path_state == "candidate" and row.path.lower() in paths:
            groups.setdefault((row.segment, row.process_id), []).append(row)

    summaries = []
    for (segment, pid), rows in groups.items():
        # Exclude sentinel offsets and ranges outside signed 64-bit file positions.
        located = [r for r in rows if r.offset < 1 << 63 and r.offset + r.requested <= 1 << 63]
        summaries.append({
            "segment": segment,
            "process_id": pid,
            "requests": len(rows),
            "requested_bytes": sum(r.requested for r in rows),
            "unlocated_requests": len(rows) - len(located),
            "unique_requested_bytes": _coverage(located),
            "zero_status_unique_requested_bytes": _coverage(r for r in located if r.status == 0),
            "zero_status": sum(r.status == 0 for r in rows),
            "nonzero_status": sum(r.status not in (None, 0) for r in rows),
            "missing": sum(r.completion == "missing" for r in rows),
            "ambiguous": sum(r.completion == "ambiguous" for r in rows),
        })
    return {"gaps": sum(event.task == "Gap" for event in ordered), "groups": summaries}
