"""Persist the backend's access decisions for artifacts and trace records."""

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from vwt_watermark.payload import TRACE_BYTES

from .storage import open_database

AccessEvent = Literal["artifact_download_requested", "trace_lookup", "playback_media_requested"]


def initialize_audit(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS audit_events (
                audit_id INTEGER PRIMARY KEY,
                occurred_at TEXT NOT NULL,
                source TEXT NOT NULL,
                event_type TEXT NOT NULL,
                request_id TEXT NOT NULL,
                account_id TEXT,
                resource_id TEXT,
                outcome TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                error_code TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS audit_resource ON audit_events(event_type, resource_id, audit_id)")


def record_access(
    data_dir: Path, *, event_type: AccessEvent, request_id: str, account_id: str | None,
    resource_id: str, status_code: int, error_code: str | None,
) -> None:
    occurred_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if 200 <= status_code < 300:
        outcome = "allowed"
    elif status_code in (401, 403):
        outcome = "denied"
    elif status_code == 404:
        outcome = "not_found"
    else:
        outcome = "failed"

    # Keep generated identifiers for correlation. Ignore arbitrary strings from the request path.
    length = 2 * TRACE_BYTES if event_type == "trace_lookup" else 32
    safe_id = resource_id if re.fullmatch(rf"[0-9a-f]{{{length}}}", resource_id) else None

    with open_database(data_dir) as db, db:
        db.execute(
            """INSERT INTO audit_events (occurred_at, source, event_type, request_id, account_id, resource_id,
                                           outcome, status_code, error_code)
               VALUES (?, 'backend_http', ?, ?, ?, ?, ?, ?, ?)""",
            (occurred_at, event_type, request_id, account_id, safe_id, outcome, status_code, error_code),
        )
