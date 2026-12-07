"""Recording playback grants and account-bound viewing sessions."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .storage import open_database


class PlaybackUnavailable(LookupError):
    """The recording or playback session is unavailable to this account."""


@dataclass(frozen=True)
class PlaybackSession:
    session_id: str
    recording_id: str
    account_id: str
    created_at: datetime
    expires_at: datetime


def initialize_playback(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS playback_access (
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
            grant_id TEXT NOT NULL UNIQUE,
            PRIMARY KEY (recording_id, account_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS playback_sessions (
            session_id TEXT PRIMARY KEY NOT NULL,
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
            grant_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS playback_access_events (
            event_id INTEGER PRIMARY KEY,
            occurred_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            operation TEXT NOT NULL CHECK (operation IN ('grant', 'revoke')),
            recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
            account_id TEXT NOT NULL REFERENCES local_accounts(account_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS playback_jobs (
            job_id TEXT PRIMARY KEY NOT NULL,
            session_id TEXT NOT NULL UNIQUE REFERENCES playback_sessions(session_id),
            status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
            submitted_at TEXT NOT NULL,
            error_code TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS playback_jobs_by_status ON playback_jobs(status, submitted_at, job_id)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS playback_records (
            job_id TEXT PRIMARY KEY NOT NULL REFERENCES playback_jobs(job_id),
            session_id TEXT NOT NULL UNIQUE REFERENCES playback_sessions(session_id),
            trace_id TEXT NOT NULL UNIQUE,
            account_id TEXT NOT NULL,
            recording_id TEXT NOT NULL,
            camera_id TEXT NOT NULL,
            starts_at TEXT NOT NULL,
            ends_at TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            ready_at TEXT NOT NULL
        )
    """)


def set_playback_access(
    data_dir: Path, recording_id: str, account_id: str, *, allowed: bool, actor: str,
) -> None:
    if type(allowed) is not bool:
        raise ValueError("Playback access must be boolean.")
    if not actor.strip() or any(ord(char) < 32 or ord(char) == 127 for char in actor):
        raise ValueError("Invalid playback operator.")
    with open_database(data_dir) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone() is None:
            raise ValueError("Recording not found.")
        if db.execute("SELECT 1 FROM local_accounts WHERE account_id = ?", (account_id,)).fetchone() is None:
            raise ValueError("Personal account not found.")
        if allowed:
            changed = db.execute(
                """INSERT INTO playback_access (recording_id, account_id, grant_id) VALUES (?, ?, ?)
                   ON CONFLICT (recording_id, account_id) DO NOTHING""",
                (recording_id, account_id, uuid4().hex),
            )
        else:
            changed = db.execute("DELETE FROM playback_access WHERE recording_id = ? AND account_id = ?",
                                 (recording_id, account_id))
        if changed.rowcount:
            db.execute(
                """INSERT INTO playback_access_events (occurred_at, actor, operation, recording_id, account_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (datetime.now(timezone.utc).isoformat(), actor, "grant" if allowed else "revoke",
                 recording_id, account_id),
            )


def _utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Playback times must include a time zone.")
    return now.astimezone(timezone.utc)


def create_playback_session(
    data_dir: Path, recording_id: str, account_id: str, *, ttl: timedelta, now: datetime | None = None,
) -> PlaybackSession:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return insert_playback_session(db, recording_id, account_id, ttl=ttl, now=now)


def insert_playback_session(
    db: sqlite3.Connection, recording_id: str, account_id: str, *, ttl: timedelta, now: datetime | None = None,
) -> PlaybackSession:
    """Insert a session inside the caller's write transaction."""
    if ttl <= timedelta(0):
        raise ValueError("Playback lifetime must be positive.")
    start = _utc(now)
    session = PlaybackSession(uuid4().hex, recording_id, account_id, start, start + ttl)
    inserted = db.execute(
        """INSERT INTO playback_sessions (session_id, recording_id, account_id, grant_id, created_at, expires_at)
           SELECT ?, p.recording_id, p.account_id, p.grant_id, ?, ?
           FROM playback_access AS p JOIN local_accounts AS a ON a.account_id = p.account_id
           WHERE p.recording_id = ? AND p.account_id = ? AND a.enabled = 1""",
        (session.session_id, start.isoformat(), session.expires_at.isoformat(), recording_id, account_id),
    )
    if inserted.rowcount != 1:
        raise PlaybackUnavailable("Recording unavailable for playback.")
    return session


def get_playback_session(
    data_dir: Path, session_id: str, account_id: str, *, now: datetime | None = None,
) -> PlaybackSession:
    with open_database(data_dir) as db:
        return require_playback_session(db, session_id, account_id, now=now)


def require_playback_session(
    db: sqlite3.Connection, session_id: str, account_id: str, *, now: datetime | None = None,
) -> PlaybackSession:
    row = db.execute(
        """SELECT s.* FROM playback_sessions AS s
           JOIN playback_access AS p ON p.recording_id = s.recording_id
                AND p.account_id = s.account_id AND p.grant_id = s.grant_id
           JOIN local_accounts AS a ON a.account_id = s.account_id
           WHERE s.session_id = ? AND s.account_id = ? AND a.enabled = 1""",
        (session_id, account_id),
    ).fetchone()
    # A grant restored after revocation has a different ID, so old sessions stay closed.
    if row is not None:
        created = datetime.fromisoformat(row["created_at"])
        expires = datetime.fromisoformat(row["expires_at"])
        if created <= _utc(now) < expires:
            return PlaybackSession(session_id, row["recording_id"], account_id, created, expires)
    raise PlaybackUnavailable("Playback session unavailable.")
