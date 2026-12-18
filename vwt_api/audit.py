"""Record and query the backend's media and trace access decisions."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, get_args

from vwt_watermark.payload import TRACE_BYTES

from .storage import open_database

AccessEvent = Literal["artifact_download_requested", "trace_lookup", "playback_requested",
                      "playback_media_requested", "terminal_write_checked"]


def initialize_audit(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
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
                error_code TEXT,
                playback_session_id TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS audit_resource ON audit_events(event_type, resource_id, audit_id)")
        if "playback_session_id" not in audit_columns(db):
            db.execute("ALTER TABLE audit_events ADD COLUMN playback_session_id TEXT")
        db.execute("""CREATE INDEX IF NOT EXISTS audit_playback_session
                      ON audit_events(playback_session_id, audit_id)
                      WHERE playback_session_id IS NOT NULL""")


def audit_columns(db: sqlite3.Connection) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(audit_events)")}


def record_access(
    data_dir: Path, *, event_type: AccessEvent, request_id: str, account_id: str | None,
    resource_id: str, status_code: int, error_code: str | None,
    playback_session_id: str | None = None,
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
    session = (
        playback_session_id if event_type == "playback_requested" and status_code == 202
        and playback_session_id and re.fullmatch(r"[0-9a-f]{32}", playback_session_id) else None
    )

    with open_database(data_dir) as db, db:
        db.execute(
            """INSERT INTO audit_events (occurred_at, source, event_type, request_id, account_id, resource_id,
                                           outcome, status_code, error_code, playback_session_id)
               VALUES (?, 'backend_http', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (occurred_at, event_type, request_id, account_id, safe_id, outcome, status_code, error_code, session),
        )


def main(argv: list[str] | None = None) -> int:
    from .config import load_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource-id", help="recording, trace, artifact, or playback session identifier")
    parser.add_argument("--event-type", choices=get_args(AccessEvent))
    parser.add_argument("--playback-session-id", help="include the application and media requests for a playback session")
    parser.add_argument("--limit", type=int, default=20, help="maximum number of results (1–200)")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 200:
        parser.error("--limit must be between 1 and 200")
    if args.resource_id is not None and not re.fullmatch(
        rf"(?:[0-9a-f]{{{2 * TRACE_BYTES}}}|[0-9a-f]{{32}})", args.resource_id
    ):
        parser.error("--resource-id must be a lowercase hexadecimal identifier")
    if args.playback_session_id is not None and not re.fullmatch(r"[0-9a-f]{32}", args.playback_session_id):
        parser.error("--playback-session-id must be a 32-character lowercase hexadecimal identifier")
    try:
        database = load_settings().data_dir.resolve() / "assets.sqlite3"
        events = []
        if database.is_file():
            with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                columns = audit_columns(db)
                if columns:
                    has_session = "playback_session_id" in columns
                    session_column = "playback_session_id" if has_session else "NULL AS playback_session_id"
                    conditions, values = [], []
                    for column, value in (("event_type", args.event_type), ("resource_id", args.resource_id)):
                        if value is not None:
                            conditions.append(f"{column} = ?")
                            values.append(value)
                    if args.playback_session_id is not None:
                        media = "(event_type = 'playback_media_requested' AND resource_id = ?)"
                        values.append(args.playback_session_id)
                        if has_session:
                            media = f"({media} OR playback_session_id = ?)"
                            values.append(args.playback_session_id)
                        conditions.append(media)
                    where = "WHERE " + " AND ".join(conditions) if conditions else ""
                    events = [dict(row) for row in db.execute(
                        f"""SELECT audit_id, occurred_at, source, event_type, request_id, account_id,
                                   resource_id, outcome, status_code, error_code, {session_column}
                            FROM audit_events {where} ORDER BY audit_id DESC LIMIT ?""",
                        (*values, args.limit),
                    )]
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"vwt-audit: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"events": events}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
