"""Offline correlation for one continuous drive-root watch on a single host."""

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

from .file_audit import WriteCandidate
from .file_watch import name_id


@dataclass(frozen=True)
class Review:
    status: str
    candidates: tuple[WriteCandidate, ...] = field(default=(), repr=False)

    def summary(self):
        return {"status": self.status, "record_ids": [item.record_id for item in self.candidates]}


@dataclass(frozen=True)
class WatchSession:
    """Use a fresh instance after a mount change, notification gap or restart."""

    drive: str
    started_at: datetime
    key: bytes = field(default_factory=lambda: secrets.token_bytes(16), init=False, repr=False)

    def __post_init__(self):
        if not re.fullmatch("[A-Za-z]:", self.drive) or self.started_at.utcoffset() is None:
            raise ValueError("Expected a drive letter and timezone-aware start time")

    def _target_id(self, path):
        # Only accept absolute DOS paths. Do not resolve paths against a later mount.
        if path[:2].upper() != self.drive.upper() or path[2:3] != "\\":
            return None
        relative = path[3:]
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
