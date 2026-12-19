"""Parse one Windows Security 4663 XML record offline. No event log access."""

import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PureWindowsPath
from xml.etree import ElementTree as ET


MAX_BYTES = 65536
NS = "{http://schemas.microsoft.com/win/2004/08/events/event}"


@dataclass(frozen=True)
class WriteCandidate:
    record_id: int
    occurred_at: datetime
    access_mask: int
    process_id: int | None
    process_name: str | None = field(repr=False)
    object_name: str = field(repr=False)
    user_sid: str | None = field(repr=False)
    user_name: str | None = field(repr=False)
    domain: str | None = field(repr=False)

    def summary(self):
        return {
            "status": "write_candidate",
            "record_id": self.record_id,
            "occurred_at": self.occurred_at.isoformat(),
            "write_or_add_file": bool(self.access_mask & 2),
            "append_or_add_directory": bool(self.access_mask & 4),
            "mp4": PureWindowsPath(self.object_name).suffix.lower() == ".mp4",
            "has_user_sid": bool(self.user_sid),
            "has_user_name": bool(self.user_name),
            "has_process_name": bool(self.process_name),
            "process_id": self.process_id,
        }


def _number(value, bits):
    if not re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)", value):
        raise ValueError("Invalid event number")
    number = int(value, 16 if value.lower().startswith("0x") else 10)
    if number >= 1 << bits:
        raise ValueError("Event number out of range")
    return number


def _timestamp(value):
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z", value)
    if not match:
        raise ValueError("Expected Windows UTC timestamp")
    # Windows may supply more fractional digits than Python's microsecond precision.
    micros = int((match[2] or "").ljust(6, "0")[:6])
    return datetime.fromisoformat(match[1]).replace(microsecond=micros, tzinfo=timezone.utc)


def parse_event(xml: str) -> WriteCandidate | None:
    """Return None for out-of-scope events. Reject malformed input separately."""
    if len(xml.encode("utf-8")) > MAX_BYTES or "<!DOCTYPE" in xml or "\0" in xml:
        raise ValueError("Invalid event input")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise ValueError("Invalid event XML") from None
    systems = root.findall(NS + "System")
    if root.tag != NS + "Event" or len(systems) != 1:
        raise ValueError("Expected one Windows event")
    system = systems[0]
    provider = system.find(NS + "Provider")
    if (provider is None or provider.get("Name") != "Microsoft-Windows-Security-Auditing"
            or system.findtext(NS + "Channel") != "Security" or system.findtext(NS + "EventID") != "4663"):
        return None

    sections = root.findall(NS + "EventData")
    if len(sections) != 1:
        raise ValueError("Expected one EventData section")
    data = {}
    for item in sections[0].findall(NS + "Data"):
        name = item.get("Name")
        if not name or name in data:
            raise ValueError("Missing or duplicate event field")
        data[name] = item.text if item.text not in ("", "-") else None
    if data.get("ObjectType") != "File":
        return None
    mask = _number(data.get("AccessMask") or "", 32)
    if not mask & 0x6:
        return None
    created = system.find(NS + "TimeCreated")
    if created is None or not data.get("ObjectName"):
        raise ValueError("Missing time or target")
    # System/Execution identifies the event publisher, not the file operation.
    pid = data.get("ProcessId")
    return WriteCandidate(
        record_id=_number(system.findtext(NS + "EventRecordID") or "", 64),
        occurred_at=_timestamp(created.get("SystemTime", "")),
        access_mask=mask, process_id=_number(pid, 32) if pid else None,
        process_name=data.get("ProcessName"), object_name=data["ObjectName"],
        user_sid=data.get("SubjectUserSid"), user_name=data.get("SubjectUserName"),
        domain=data.get("SubjectDomainName"),
    )


def main():
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        if len(raw) > MAX_BYTES:
            raise ValueError
        event = parse_event(raw.decode("utf-8-sig"))
    except ValueError:
        print(json.dumps({"status": "invalid_event"}))
        return 1
    print(json.dumps(event.summary() if event else {"status": "ignored"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
