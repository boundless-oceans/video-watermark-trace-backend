"""Persistent imports for the single, lock-protected backend worker."""

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import nvr_catalog
from .config import Settings
from .nvr import Segment
from .storage import open_database


def initialize(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS nvr_jobs (
                job_id TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL,
                device_id TEXT NOT NULL, track TEXT NOT NULL, source_key TEXT NOT NULL,
                starts_at TEXT NOT NULL, ends_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                received_bytes INTEGER NOT NULL DEFAULT 0, total_bytes INTEGER,
                recording_id TEXT, reused INTEGER, error_code TEXT
            )
        """)
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS active_nvr_import
            ON nvr_jobs(owner, device_id, track, source_key, starts_at, ends_at)
            WHERE status IN ('queued', 'running')
        """)


def _authorize(settings: Settings, owner: str, device_id: str, query: Segment):
    if not any(t.device_id == device_id and t.track == query.channel
               for t in nvr_catalog.list_tracks(settings, owner)):
        raise PermissionError("NVR import unavailable")
    device = next(d for d in settings.nvr_devices if d.device_id == device_id)
    track = next(t for t in device.tracks if t.track == query.channel)
    if owner not in track.import_accounts:
        raise PermissionError("NVR import unavailable")
    if settings.recordings_root is None:
        raise ValueError("Missing recording library")
    # A renamed camera or reassigned device must not redirect a queued download.
    source = (device.origin, track.camera_id, str(settings.recordings_root.absolute()))
    key = hashlib.sha256("\0".join(source).encode()).hexdigest()
    return device, track.camera_id, key


def submit(settings: Settings, owner: str, device_id: str, query: Segment) -> str:
    _, _, key = _authorize(settings, owner, device_id, query)
    if query.start.microsecond or query.end.microsecond:
        raise ValueError("Whole seconds required")
    identity = (owner, device_id, query.channel, key, query.start.astimezone(timezone.utc).isoformat(),
                query.end.astimezone(timezone.utc).isoformat())
    with open_database(settings.data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("""
            SELECT job_id FROM nvr_jobs WHERE owner=? AND device_id=? AND track=? AND source_key=?
            AND starts_at=? AND ends_at=? AND status IN ('queued','running')
        """, identity).fetchone()
        if existing:
            return existing["job_id"]
        job_id = uuid4().hex
        db.execute("""
            INSERT INTO nvr_jobs(job_id, owner, device_id, track, source_key, starts_at, ends_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (job_id, *identity))
        return job_id


def get(data_dir: Path, owner: str, job_id: str) -> dict | None:
    with open_database(data_dir) as db:
        row = db.execute("""
            SELECT job_id, status, received_bytes, total_bytes, recording_id, reused, error_code
            FROM nvr_jobs WHERE job_id=? AND owner=?
        """, (job_id, owner)).fetchone()
    if row is None:
        return None
    result = dict(row)
    if result["reused"] is not None:
        result["reused"] = bool(result["reused"])
    return result


def recover(data_dir: Path) -> int:
    """Only call while holding the worker lock."""
    with open_database(data_dir) as db, db:
        return db.execute("""
            UPDATE nvr_jobs SET status='queued', received_bytes=0, total_bytes=NULL WHERE status='running'
        """).rowcount


def process_next(settings: Settings) -> bool:
    with open_database(settings.data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM nvr_jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
        if job is None:
            return False
        job_id = job["job_id"]
        db.execute("UPDATE nvr_jobs SET status='running' WHERE job_id=?", (job_id,))

    def progress(received, total, elapsed):
        with open_database(settings.data_dir) as db, db:
            db.execute("UPDATE nvr_jobs SET received_bytes=?, total_bytes=? WHERE job_id=?",
                       (received, total, job_id))

    try:
        query = Segment(job["track"], datetime.fromisoformat(job["starts_at"]), datetime.fromisoformat(job["ends_at"]))
        device, camera, key = _authorize(settings, job["owner"], job["device_id"], query)
        if key != job["source_key"]:
            result = {"status": "source_changed"}
        else:
            result = nvr_catalog.request_segment(settings, device, query, camera=camera, progress=progress)
    except PermissionError:
        result = {"status": "import_forbidden"}
    except (OSError, sqlite3.Error, ValueError):
        result = {"status": "storage_unavailable"}
    success = result["status"] == "import_complete"
    with open_database(settings.data_dir) as db, db:
        db.execute("""
            UPDATE nvr_jobs SET status=?, recording_id=?, reused=?, error_code=? WHERE job_id=?
        """, ("succeeded" if success else "failed", result.get("recording_id"), result.get("reused"),
              None if success else result["status"], job_id))
    if result["status"] == "cancelled":
        raise KeyboardInterrupt
    return True
