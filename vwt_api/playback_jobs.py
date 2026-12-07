"""Private playback queue sharing the export queue's trace ID namespace."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .jobs import AcceptedJob, reserve_trace_id
from .playback import PlaybackUnavailable, require_playback_session
from .storage import open_database


@dataclass(frozen=True)
class ClaimedPlaybackJob:
    job_id: str
    session_id: str
    account_id: str
    trace_id: str


def enqueue_playback_job(data_dir: Path, session_id: str, account_id: str) -> AcceptedJob:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        require_playback_session(db, session_id, account_id, now=now)
        existing = db.execute("SELECT job_id, status FROM playback_jobs WHERE session_id = ?",
                              (session_id,)).fetchone()
        if existing is not None:
            return AcceptedJob(job_id=existing["job_id"], status=existing["status"])
        job_id = uuid4().hex
        db.execute(
            """INSERT INTO playback_jobs (job_id, session_id, status, submitted_at)
               VALUES (?, ?, 'queued', ?)""",
            (job_id, session_id, now.isoformat()),
        )
        reserve_trace_id(db, job_id)
        return AcceptedJob(job_id=job_id, status="queued")


def requeue_playback_jobs(data_dir: Path) -> int:
    """Recover interrupted claims while the caller holds the worker lock."""
    with open_database(data_dir) as db, db:
        return db.execute("UPDATE playback_jobs SET status = 'queued' WHERE status = 'running'").rowcount


def claim_playback_job(data_dir: Path) -> ClaimedPlaybackJob | None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        while True:
            row = db.execute(
                """SELECT j.job_id, j.session_id, s.account_id, r.trace_id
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
