"""Check local Kernel-File event templates. Does not start an ETW session."""

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

from .etw_preflight import PROVIDER
from .etw_match import Event


# ListProvider reads the installed manifest only. No event log records are queried.
_SCRIPT = """
$ErrorActionPreference = 'Stop'
$provider = Get-WinEvent -ListProvider Microsoft-Windows-Kernel-File
$events = foreach ($event in $provider.Events) {
    if ($event.Id -notin 10,11,12,14,16,24,30) { continue }
    $fields = [ordered]@{}
    foreach ($field in ([xml]$event.Template).template.data) {
        if ($field.HasAttribute('count') -or $field.HasAttribute('length')) {
            throw 'Unsupported variable layout'
        }
        $fields[$field.name] = $field.inType
    }
    @{id=$event.Id; version=$event.Version; task=$event.Task.Name; fields=$fields}
}
@{provider=$provider.Id.ToString(); events=@($events)} | ConvertTo-Json -Depth 5 -Compress
"""


def _read_manifest():
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
                            timeout=15, capture_output=True, check=True)
    return json.loads(result.stdout)


def _events(manifest):
    if manifest["provider"].lower() != str(PROVIDER):
        raise ValueError("Unexpected provider")
    return manifest["events"]


def payload_decoder(manifest, pointer_bytes):
    """Compile ordered local templates once per trace. Caller checks the record provider."""
    if pointer_bytes not in (4, 8):
        raise ValueError("Unknown ETW pointer width")
    types = {"win:Pointer": "Q" if pointer_bytes == 8 else "I", "win:UInt32": "I", "win:UInt64": "Q"}
    tasks = {10: "NameCreate", 11: "NameDelete", 12: "Create", 14: "Close",
             16: "Write", 24: "OperationEnd", 30: "CreateNewFile"}
    layouts = {}
    for template in _events(manifest):
        key = template["id"], template["version"]
        task = template["task"]
        if key in layouts or task != tasks.get(key[0]):
            raise ValueError("Unexpected ETW template")
        fields = list(template["fields"].items())
        named = task in ("NameCreate", "NameDelete", "Create", "CreateNewFile")
        if named and (not fields or fields.pop() != ("FileName", "win:UnicodeString")):
            raise ValueError("Expected trailing file name")
        if not fields or any(kind not in types for _, kind in fields):
            raise ValueError("Unsupported ETW field")
        layout = struct.Struct("<" + "".join(types[kind] for _, kind in fields))
        layouts[key] = task, tuple(name for name, _ in fields), layout, named

    def decode(event_id, version, payload, *, ticks, sequence, process_id):
        """On a decode error stop or insert a Gap before correlating further records."""
        if (event_id, version) not in layouts:
            raise ValueError("Unknown ETW event version")
        task, keys, layout, named = layouts[event_id, version]
        if len(payload) < layout.size or (not named and len(payload) != layout.size):
            raise ValueError("Invalid ETW payload size")
        data = dict(zip(keys, layout.unpack_from(payload)))
        if named:
            raw = payload[layout.size:]
            if len(raw) % 2 or not raw.endswith(b"\x00\x00"):
                raise ValueError("Invalid ETW name length")
            name = raw[:-2].decode("utf-16-le")
            if "\x00" in name:
                raise ValueError("Unexpected ETW name terminator")
            data["FileName"] = name
        return Event(ticks, sequence, task, data, process_id, version)

    return decode


def analyze(manifest):
    events = _events(manifest)

    def supports(task, fields):
        return any(e["task"] == task and fields.items() <= e["fields"].items() for e in events)

    # Require both creation and retirement markers before planning a reusable ID cache.
    routes = {}
    for key, start, stop in (("FileKey", "NameCreate", "NameDelete"), ("FileObject", "Create", "Close")):
        identity = {key: "win:Pointer"}
        routes[key] = (supports(start, identity | {"FileName": "win:UnicodeString"})
                       and supports(stop, identity))
    completion = supports("OperationEnd", {"Irp": "win:Pointer", "Status": "win:UInt32"})
    writes = []
    for event in events:
        if event["task"] != "Write":
            continue
        fields = event["fields"]
        paths = [key for key, valid in routes.items() if valid and fields.get(key) == "win:Pointer"]
        writes.append({
            "id": event["id"], "version": event["version"], "path_keys": paths,
            "thread_fields": {k: fields[k] for k in ("ThreadId", "IssuingThreadId") if k in fields},
            "request_size": fields.get("IOSize") == "win:UInt32",
            "byte_offset": fields.get("ByteOffset") == "win:UInt64",
            "completion_by_irp": completion and fields.get("Irp") == "win:Pointer",
        })
    complete = writes and all(w["path_keys"] and w["request_size"] and w["byte_offset"]
                              and w["completion_by_irp"] for w in writes)
    return {"status": "schema_found" if complete else "schema_incomplete",
            "capture_verified": False, "write_versions": writes}


def snapshot():
    if sys.platform != "win32":
        return {"status": "unsupported_platform", "capture_verified": False}
    try:
        return analyze(_read_manifest())
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError, TypeError):
        return {"status": "schema_unavailable", "capture_verified": False}


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))
