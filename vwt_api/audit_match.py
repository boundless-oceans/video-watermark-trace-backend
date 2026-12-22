"""Offline correlation for one continuous root or subdirectory watch on a single host."""

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import PureWindowsPath
from typing import Iterable

from .file_audit import WriteCandidate
from .file_watch import name_id


def _distinct(values):
    known = set(values)
    if len(known - {None}) > 1:
        return "multiple"
    return "unknown" if not known or None in known else "single"


def _sid(value):
    # Only compare canonical decimal SID strings. A null SID carries no identity.
    if not value or value == "S-1-0-0" or not re.fullmatch(
            r"S-1-(?:0|[1-9][0-9]{0,14})(?:-(?:0|[1-9][0-9]{0,9})){1,15}", value):
        return None
    authority, *parts = value.split("-")[2:]
    if int(authority) >= 2**48 or any(int(part) >= 2**32 for part in parts):
        return None
    return value


@dataclass(frozen=True)
class Review:
    status: str
    candidates: tuple[WriteCandidate, ...] = field(default=(), repr=False)

    def summary(self):
        return {"status": self.status, "record_ids": [item.record_id for item in self.candidates]}

    def evidence(self):
        """Describe agreement between records without exposing or asserting an identity."""
        return {
            "sid": _distinct(_sid(item.user_sid) for item in self.candidates),
            "pid": _distinct(item.process_id or None for item in self.candidates),
            "attribution_verified": False,
        }


@dataclass(frozen=True)
class WatchSession:
    """Use a fresh instance after a mount change, notification gap or restart."""

    drive: str
    started_at: datetime
    folder: str | None = field(default=None, repr=False)
    key: bytes = field(default_factory=lambda: secrets.token_bytes(16), init=False, repr=False)

    def __post_init__(self):
        if not re.fullmatch("[A-Za-z]:", self.drive) or self.started_at.utcoffset() is None:
            raise ValueError("Expected a drive letter and timezone-aware start time")
        if self.folder is not None and (
            not re.fullmatch(r"[\w .()-]+", self.folder) or self.folder.endswith((" ", "."))
            or PureWindowsPath(self.folder).is_reserved()
        ):
            raise ValueError("Expected a top-level watch folder")

    def _target_id(self, path):
        # Only accept absolute DOS paths. Do not resolve paths against a later mount.
        if path[:2].upper() != self.drive.upper() or path[2:3] != "\\":
            return None
        relative = path[3:]
        if self.folder is not None:
            folder, _, relative = relative.partition("\\")
            if folder != self.folder:
                return None
        if ":" in relative or "/" in relative or any(p in ("", ".", "..") for p in relative.split("\\")):
            return None
        return name_id(relative.encode("utf-16-le", errors="surrogatepass"), self.key)

    def match(self, notification: dict, observed_at: datetime, records: Iterable[WriteCandidate],
              *, ended_at: datetime, window: timedelta = timedelta(seconds=2)) -> Review:
        """Match one observation against records from the same machine's Security log."""
        if observed_at.utcoffset() is None or ended_at.utcoffset() is None or window < timedelta(0):
            raise ValueError("Expected timezone-aware timestamps and a nonnegative window")
        if not self.started_at <= observed_at < ended_at:
            raise ValueError("Observation outside session")
        if notification.get("event") not in ("created", "modified"):
            return Review("ignored")
        if notification.get("drive", self.drive).upper() != self.drive.upper():
            return Review("unmatched")
        target = notification.get("name_id")
        if not target:
            raise ValueError("Missing notification name ID")

        matches = {}
        for item in records:
            if not self.started_at <= item.occurred_at < ended_at:
                continue
            if abs(item.occurred_at - observed_at) > window or self._target_id(item.object_name) != target:
                continue
            matches[item] = None  # Deduplicate identical replays, not distinct writers.
        candidates = tuple(matches)
        if not candidates:
            return Review("unmatched")
        return Review("candidate" if len(candidates) == 1 else "ambiguous", candidates)
