"""Offline correlation of decoded Kernel-File events from one trace session."""

from dataclasses import dataclass, field, replace
from typing import Iterable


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
    keys, objects = {}, {}
    pending = {}  # IRP -> (outstanding count, unambiguous write index or None)
    writes = []
    for event in _ordered(events):
        data = event.fields
        task = event.task
        if task == "Gap":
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
            writes.append(write)
    return writes
