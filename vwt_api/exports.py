"""Persist verified exports and look up downloads and watermark trace records."""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from .errors import ApiError
from .recordings import Recording, get_recording_source
from .storage import open_database

Permission = Literal["watermark:embed", "watermark:extract", "trace:read"]


class EmbedResult(BaseModel):
    artifact_id: str
    artifact_expires_at: str
    trace_id: str


class TraceRequester(BaseModel):
    account_id: str
    permissions_at_request: list[Permission]


class TraceRecord(BaseModel):
    trace_id: str
    asset_id: str
    issued_at: str
    artifact_ready_at: str
    requested_by: TraceRequester
    recording_source: Recording | None = None


class PlaybackTraceRecord(BaseModel):
    record_type: Literal["playback"] = "playback"
    trace_id: str
    session_id: str
    account_id: str
    session_created_at: datetime
    issued_at: datetime
    playback_ready_at: datetime
    recording_source: Recording


CREATE_EXPORTS = """
    CREATE TABLE IF NOT EXISTS export_records (
        job_id TEXT PRIMARY KEY NOT NULL,
        artifact_id TEXT NOT NULL UNIQUE,
        trace_id TEXT NOT NULL UNIQUE,
        asset_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        permissions_json TEXT NOT NULL,
        issued_at TEXT NOT NULL,
        artifact_ready_at TEXT NOT NULL,
        artifact_expires_at TEXT NOT NULL,
        watermark_profile TEXT NOT NULL DEFAULT 'videoseal-repeat32-v1',
        artifact_size_bytes INTEGER,
        artifact_sha256 TEXT
    )
"""


def export_path(data_dir: Path, job_id: str) -> Path:
    return data_dir / "artifacts" / f"{job_id}.mp4"


def artifact_digest(path: Path) -> tuple[os.stat_result, str]:
    """Hash the verified output before taking the SQLite writer lock."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        remaining = before.st_size
        if not remaining:
            raise OSError("Empty export")
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise OSError("Truncated export")
            digest.update(block)
            remaining -= len(block)
    return before, digest.hexdigest()


def register_export(db: sqlite3.Connection, job_id: str, retention_hours: int, *,
                    size_bytes: int, sha256: str) -> EmbedResult:
    job = db.execute(
        """SELECT j.asset_id, j.account_id, j.permissions_json, j.watermark_profile, r.trace_id, r.reserved_at
           FROM jobs AS j JOIN trace_reservations AS r ON r.job_id = j.job_id
           WHERE j.job_id = ? AND j.type = 'embed' AND j.status = 'running'""",
        (job_id,),
    ).fetchone()
    if job is None:
        raise RuntimeError("Export job or watermark reservation is unavailable.")

    now = datetime.now(timezone.utc)
    result = EmbedResult(
        artifact_id=uuid4().hex,
        artifact_expires_at=(now + timedelta(hours=retention_hours)).isoformat().replace("+00:00", "Z"),
        trace_id=job["trace_id"],
    )
    # Older accepted exports only had the required embed permission recorded by the API's authorization check.
    permissions_json = job["permissions_json"] or '["watermark:embed"]'
    db.execute(
        """INSERT INTO export_records (job_id, artifact_id, trace_id, asset_id, account_id, permissions_json,
                                       issued_at, artifact_ready_at, artifact_expires_at, watermark_profile,
                                       artifact_size_bytes, artifact_sha256)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (job_id, result.artifact_id, result.trace_id, job["asset_id"], job["account_id"], permissions_json,
         job["reserved_at"].replace("+00:00", "Z"), now.isoformat().replace("+00:00", "Z"),
         result.artifact_expires_at, job["watermark_profile"], size_bytes, sha256),
    )
    return result


def require_available_export(
    db: sqlite3.Connection, data_dir: Path, owner: str, artifact_id: str, *, now: datetime,
) -> sqlite3.Row:
    row = db.execute(
        """SELECT job_id, trace_id, artifact_expires_at FROM export_records
           WHERE artifact_id = ? AND account_id = ?""",
        (artifact_id, owner),
    ).fetchone()
    if row is not None:
        expires = datetime.fromisoformat(row["artifact_expires_at"].replace("Z", "+00:00"))
        path = export_path(data_dir, row["job_id"])
        if expires > now and path.is_file():
            return row
    raise ApiError(404, "artifact_not_found", "找不到可下载的成品。")


def get_artifact(data_dir: Path, owner: str, artifact_id: str) -> Path:
    with open_database(data_dir) as db:
        row = require_available_export(db, data_dir, owner, artifact_id, now=datetime.now(timezone.utc))
    return export_path(data_dir, row["job_id"])


def get_trace(data_dir: Path, trace_id: str) -> TraceRecord | PlaybackTraceRecord:
    with open_database(data_dir) as db:
        row = db.execute(
            """SELECT asset_id, account_id, permissions_json, issued_at, artifact_ready_at
               FROM export_records WHERE trace_id = ?""",
            (trace_id,),
        ).fetchone()
        if row is None:
            playback = _find_playback_trace(db, trace_id)
            if playback is not None:
                return playback
    if row is None:
        raise ApiError(404, "trace_not_found", "找不到对应的水印登记记录。")
    source = get_recording_source(data_dir, row["asset_id"])
    return TraceRecord(
        trace_id=trace_id, asset_id=row["asset_id"], issued_at=row["issued_at"],
        artifact_ready_at=row["artifact_ready_at"], requested_by=TraceRequester(
            account_id=row["account_id"], permissions_at_request=json.loads(row["permissions_json"]),
        ), recording_source=source.recording if source is not None else None,
    )


def _find_playback_trace(db: sqlite3.Connection, trace_id: str) -> PlaybackTraceRecord | None:
    # A store used only for exports might never have initialized playback tables.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'playback_records'").fetchone() is None:
        return None
    row = db.execute(
        """SELECT p.*, s.created_at AS session_created_at FROM playback_records AS p
           JOIN playback_sessions AS s ON s.session_id = p.session_id
           WHERE p.trace_id = ?""",
        (trace_id,),
    ).fetchone()
    if row is None:
        return None
    return PlaybackTraceRecord(
        trace_id=trace_id, session_id=row["session_id"], account_id=row["account_id"],
        session_created_at=row["session_created_at"], issued_at=row["issued_at"], playback_ready_at=row["ready_at"],
        recording_source=Recording(row["recording_id"], row["camera_id"], datetime.fromisoformat(row["starts_at"]),
                                   datetime.fromisoformat(row["ends_at"])),
    )
