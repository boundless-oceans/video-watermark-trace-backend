"""Private playback queue sharing the export queue's trace ID namespace."""

import os
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from pydantic import BaseModel

from .jobs import AcceptedJob, JobStatus, reserve_trace_id
from .playback import PlaybackUnavailable, insert_playback_session, require_playback_session
from .storage import open_database


@dataclass(frozen=True)
class ClaimedPlaybackJob:
    job_id: str
    session_id: str
    account_id: str
    trace_id: str
    reserved_at: str


class PlaybackState(BaseModel):
    session_id: str
    recording_id: str
    expires_at: datetime
    status: JobStatus
    error_code: str | None


def _insert_job(db: sqlite3.Connection, session_id: str, now: datetime) -> AcceptedJob:
    job_id = uuid4().hex
    db.execute(
        """INSERT INTO playback_jobs (job_id, session_id, status, submitted_at)
           VALUES (?, ?, 'queued', ?)""",
        (job_id, session_id, now.isoformat()),
    )
    reserve_trace_id(db, job_id)
    return AcceptedJob(job_id=job_id, status="queued")


def enqueue_playback_job(data_dir: Path, session_id: str, account_id: str) -> AcceptedJob:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        require_playback_session(db, session_id, account_id, now=now)
        existing = db.execute("SELECT job_id, status FROM playback_jobs WHERE session_id = ?",
                              (session_id,)).fetchone()
        if existing is not None:
            return AcceptedJob(job_id=existing["job_id"], status=existing["status"])
        return _insert_job(db, session_id, now)


def start_playback(data_dir: Path, recording_id: str, account_id: str, *, ttl: timedelta) -> PlaybackState:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        session = insert_playback_session(db, recording_id, account_id, ttl=ttl)
        queued = _insert_job(db, session.session_id, session.created_at)
        return PlaybackState(session_id=session.session_id, recording_id=recording_id,
                             expires_at=session.expires_at, status=queued.status, error_code=None)


def get_playback_state(data_dir: Path, session_id: str, account_id: str) -> PlaybackState:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN")
        session = require_playback_session(db, session_id, account_id)
        row = db.execute("SELECT status, error_code FROM playback_jobs WHERE session_id = ?",
                         (session_id,)).fetchone()
        if row is None:
            raise PlaybackUnavailable("Playback session unavailable.")
        return PlaybackState(session_id=session_id, recording_id=session.recording_id,
                             expires_at=session.expires_at, status=row["status"], error_code=row["error_code"])


def requeue_playback_jobs(data_dir: Path) -> int:
    """Recover interrupted claims while the caller holds the worker lock."""
    with open_database(data_dir) as db, db:
        return db.execute("UPDATE playback_jobs SET status = 'queued' WHERE status = 'running'").rowcount


def claim_playback_job(data_dir: Path) -> ClaimedPlaybackJob | None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        while True:
            row = db.execute(
                """SELECT j.job_id, j.session_id, s.account_id, r.trace_id, r.reserved_at
                   FROM playback_jobs AS j
                   JOIN playback_sessions AS s ON s.session_id = j.session_id
                   JOIN trace_reservations AS r ON r.job_id = j.job_id
                   WHERE j.status = 'queued'
                   ORDER BY j.submitted_at, j.job_id LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            try:
                require_playback_session(db, row["session_id"], row["account_id"])
            except PlaybackUnavailable:
                db.execute("""UPDATE playback_jobs SET status = 'failed', error_code = 'playback_unavailable'
                              WHERE job_id = ?""", (row["job_id"],))
                continue
            db.execute("UPDATE playback_jobs SET status = 'running' WHERE job_id = ?", (row["job_id"],))
            return ClaimedPlaybackJob(**dict(row))


def playback_path(data_dir: Path, job_id: str) -> Path:
    return data_dir / "playback" / f"{job_id}.mp4"


def open_playback_media(data_dir: Path, session_id: str, account_id: str) -> tuple[BinaryIO, int]:
    """Open the verified copy under the requesting account's live session."""
    with open_database(data_dir) as db, db:
        db.execute("BEGIN")
        require_playback_session(db, session_id, account_id)
        row = db.execute(
            """SELECT j.job_id FROM playback_jobs AS j
               JOIN playback_records AS r ON r.job_id = j.job_id AND r.session_id = j.session_id
               WHERE j.session_id = ? AND r.account_id = ? AND j.status = 'succeeded'""",
            (session_id, account_id),
        ).fetchone()
        if row is None:
            raise PlaybackUnavailable("Playback media unavailable.")
        path = playback_path(data_dir, row["job_id"])
        try:
            if path.parent != data_dir / "playback" or path.resolve() != path:
                raise PlaybackUnavailable("Playback media unavailable.")
            if not stat.S_ISREG(path.lstat().st_mode):
                raise PlaybackUnavailable("Playback media unavailable.")
            stream = path.open("rb")
        except FileNotFoundError:
            raise PlaybackUnavailable("Playback media unavailable.") from None
        try:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                raise PlaybackUnavailable("Playback media unavailable.")
        except BaseException:
            stream.close()
            raise
        return stream, info.st_size


def finish_playback_job(data_dir: Path, job: ClaimedPlaybackJob, verified: Path) -> None:
    """Publish a verified file and register its trace after a final authorization check."""
    final = playback_path(data_dir, job.job_id)
    placed = False
    try:
        with open_database(data_dir) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(timezone.utc)
            session = require_playback_session(db, job.session_id, job.account_id, now=now)
            recorded = db.execute(
                """INSERT INTO playback_records (job_id, session_id, trace_id, account_id,
                    recording_id, camera_id, starts_at, ends_at, issued_at, ready_at)
                   SELECT j.job_id, j.session_id, t.trace_id, ?, r.recording_id, r.camera_id,
                          r.starts_at, r.ends_at, t.reserved_at, ?
                   FROM playback_jobs AS j JOIN trace_reservations AS t ON t.job_id = j.job_id
                   JOIN recordings AS r ON r.recording_id = ?
                   WHERE j.job_id = ? AND j.session_id = ? AND j.status = 'running' AND t.trace_id = ?""",
                (job.account_id, now.isoformat(), session.recording_id, job.job_id, job.session_id, job.trace_id),
            )
            if recorded.rowcount != 1:
                raise RuntimeError("Playback job or trace reservation unavailable.")
            verified.replace(final)
            placed = True
            db.execute("UPDATE playback_jobs SET status = 'succeeded' WHERE job_id = ?", (job.job_id,))
    except BaseException:
        if placed:
            final.unlink(missing_ok=True)
        raise


def fail_playback_job(data_dir: Path, job: ClaimedPlaybackJob, error_code: str) -> None:
    with open_database(data_dir) as db, db:
        updated = db.execute(
            """UPDATE playback_jobs SET status = 'failed', error_code = ?
               WHERE job_id = ? AND session_id = ? AND status = 'running'""",
            (error_code, job.job_id, job.session_id),
        )
        if updated.rowcount != 1:
            raise RuntimeError("Playback job is no longer running.")
