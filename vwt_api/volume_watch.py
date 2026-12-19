"""Observe removable volumes on a Windows host without granting write access."""

import argparse
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .config import load_settings
from .terminal_write_client import DestinationError, _fingerprint, _volume_info
from .windows_preflight import removable_drives


def registrations(database: Path, terminal_id: str):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("""
            SELECT v.fingerprint, v.revoked_at
            FROM audit_terminals t LEFT JOIN terminal_volumes v USING (terminal_id)
            WHERE t.terminal_id=? AND t.source='terminal' AND t.disabled_at IS NULL
        """, (terminal_id,)).fetchall()
    if not rows:
        return None
    return {fp: "registered" if revoked is None else "revoked" for fp, revoked in rows if fp}


def scan(database=None, terminal_id=None):
    drives = removable_drives()
    if drives is None:
        return None
    states = None
    if terminal_id:
        try:
            states = registrations(database, terminal_id)
        except sqlite3.Error:
            pass  # Unknown is distinct from a successful lookup with no registrations.
    volumes = {}
    for drive in drives:
        try:
            kind, volume = _volume_info(Path(drive + "\\"))
            if kind != 2:
                return None  # Mount changed during enumeration.
        except (DestinationError, OSError):
            volumes[drive] = (None, "unavailable")
            continue
        fingerprint = _fingerprint(volume)
        status = "unknown" if terminal_id else "not_checked"
        if states is not None:
            status = states.get(fingerprint, "unregistered")
        volumes[drive] = (fingerprint, status)
    return volumes


def changes(previous, current):
    for drive in sorted(previous.keys() | current.keys()):
        if previous.get(drive) == current.get(drive):
            continue
        if drive not in current:
            event = "removed"
            fingerprint, status = previous[drive]
        else:
            fingerprint, status = current[drive]
            old = previous.get(drive)
            if old is None:
                event = "inserted"
            elif not old[0] or not fingerprint:
                event = "identity_changed"
            elif old[0] != fingerprint:
                event = "replaced"
            else:
                event = "registration_changed"
        yield {"event": event, "drive": drive, "fingerprint_prefix": fingerprint and fingerprint[:12],
               "registration": status}


def emit(**data):
    print(json.dumps({"observed_at": datetime.now(timezone.utc).isoformat(), **data}), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--terminal-id", help="Check registrations on this backend host only")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("Windows required")
    database = None
    if args.terminal_id is not None:
        if not re.fullmatch("[0-9a-f]{32}", args.terminal_id):
            parser.error("Invalid terminal ID")
        try:
            settings = load_settings()
        except (ValueError, OSError):
            parser.error("Cannot read backend configuration")
        if settings.auth_mode != "local":
            parser.error("Registration lookup requires local account mode")
        database = settings.data_dir / "assets.sqlite3"
    previous = None
    failed = False
    try:
        while True:
            current = scan(database, args.terminal_id)
            if current is None:
                if not failed:
                    emit(event="scan_failed")
                failed = True
                if args.once:
                    return 1
            else:
                if failed:
                    emit(event="scan_recovered")
                failed = False
                if previous is None:
                    emit(event="snapshot", volumes=[
                        {"drive": drive, "fingerprint_prefix": fp and fp[:12], "registration": status}
                        for drive, (fp, status) in current.items()])
                else:
                    for item in changes(previous, current):
                        emit(**item)
                previous = current
                if args.once:
                    return 0
            time.sleep(2)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
