"""Check local Kernel-File event templates. Does not start an ETW session."""

import json
import os
import subprocess
import sys
from pathlib import Path

from .etw_preflight import PROVIDER


# ListProvider reads the installed manifest only. No event log records are queried.
_SCRIPT = """
$ErrorActionPreference = 'Stop'
$provider = Get-WinEvent -ListProvider Microsoft-Windows-Kernel-File
$events = foreach ($event in $provider.Events) {
    if ($event.Id -notin 10,11,12,14,16,24,30) { continue }
    $fields = @{}
    foreach ($field in ([xml]$event.Template).template.data) {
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


def analyze(manifest):
    if manifest["provider"].lower() != str(PROVIDER):
        raise ValueError("Unexpected provider")
    events = manifest["events"]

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
