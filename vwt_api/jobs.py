"""Persist video processing jobs, their state transitions and results."""

import json
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from typing_extensions import NotRequired, TypedDict
from vwt_watermark.payload import TRACE_BYTES
from vwt_watermark.result import ExtractResult, ReviewInterval
from vwt_watermark.profile import CURRENT_PROFILE_ID, LEGACY_PROFILE, EXPERIMENTAL_CPU_CACHE_PROFILE

from .errors import ApiError
from .exports import CREATE_EXPORTS, EmbedResult, Permission, artifact_digest, export_path, register_export
from .recordings import can_access_recording, initialize_recording_sources
from .storage import open_database

JobType = Literal["embed", "extract"]
JobStatus = Literal["queued", "running", "succeeded", "failed"]


class EmbedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["embed"]
    asset_id: Annotated[str, Field(min_length=1)]
    visible_watermark: StrictBool = False


class ExtractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["extract"]
    asset_id: Annotated[str, Field(min_length=1)]
    experimental_review: StrictBool = False


JobInput = EmbedInput | ExtractInput


class AcceptedJob(BaseModel):
    job_id: str
    status: JobStatus


class JobState(AcceptedJob):
    type: JobType
    progress: int | None = None


class InProgressJob(JobState):
    status: Literal["queued", "running"]
    embed_remaining_seconds: int | None = None
    cancel_requested: bool = False
    result: None = None
    error: None = None


class JobError(BaseModel):
    code: str
    message: str


class FailedJob(JobState):
    status: Literal["failed"] = "failed"
    result: None = None
    error: JobError


class SucceededJob(JobState):
    status: Literal["succeeded"] = "succeeded"
    progress: Literal[100] = 100
    error: None = None


class InvestigationReview(TypedDict):
    research_only: Literal[True]
    additional_trace_ids: list[str]
    review_intervals: list[ReviewInterval]


class JobExtractResult(ExtractResult):
    review: NotRequired[InvestigationReview]


class SucceededExtractJob(SucceededJob):
    type: Literal["extract"] = "extract"
    result: JobExtractResult


class SucceededEmbedJob(SucceededJob):
    type: Literal["embed"] = "embed"
    result: EmbedResult


Job = InProgressJob | FailedJob | SucceededExtractJob | SucceededEmbedJob


@dataclass(frozen=True)
class ClaimedJob:
    job_id: str
    type: JobType
    source: Path | None
    trace_id: str | None
    visible_watermark: bool
    watermark_profile: str = LEGACY_PROFILE.profile_id
    historical_recording: bool = False
    experimental_review: bool = False
    reserved_at: str | None = None


CREATE_JOBS = """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        type TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        visible_watermark INTEGER NOT NULL,
        experimental_review INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        progress INTEGER,
        embed_remaining_seconds INTEGER,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        submitted_at TEXT NOT NULL,
        result_json TEXT,
        error_json TEXT,
        permissions_json TEXT,
        watermark_profile TEXT NOT NULL DEFAULT 'videoseal-repeat32-v1',
        UNIQUE (account_id, idempotency_key)
    )
"""


def initialize_jobs(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        # API and worker may open a pre-existing database at the same time.
        db.execute("BEGIN IMMEDIATE")
        db.execute(CREATE_JOBS)
        initialize_recording_sources(db)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for field in ("progress", "embed_remaining_seconds", "cancel_requested"):
            if field not in columns:
                constraint = " NOT NULL DEFAULT 0" if field == "cancel_requested" else ""
                db.execute(f"ALTER TABLE jobs ADD COLUMN {field} INTEGER{constraint}")
        if "experimental_review" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN experimental_review INTEGER NOT NULL DEFAULT 0")
        if "result_json" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN result_json TEXT")
        if "error_json" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN error_json TEXT")
        if "permissions_json" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN permissions_json TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status, submitted_at, job_id)")
        db.execute(CREATE_EXPORTS)
        # Old exports remain traceable even if their media have expired.
        export_columns = {row["name"] for row in db.execute("PRAGMA table_info(export_records)")}
        if "artifact_size_bytes" not in export_columns:
            db.execute("ALTER TABLE export_records ADD COLUMN artifact_size_bytes INTEGER")
        if "artifact_sha256" not in export_columns:
            db.execute("ALTER TABLE export_records ADD COLUMN artifact_sha256 TEXT")
        db.execute("""CREATE INDEX IF NOT EXISTS exports_by_content
                      ON export_records(artifact_size_bytes, artifact_sha256)""")
        # The literal legacy default must remain stable when the current format changes.
        for table in ("jobs", "export_records"):
            profile_columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            if "watermark_profile" not in profile_columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN watermark_profile TEXT NOT NULL "
                           "DEFAULT 'videoseal-repeat32-v1'")
        db.execute("""
            CREATE TABLE IF NOT EXISTS trace_reservations (
                job_id TEXT PRIMARY KEY NOT NULL,
                trace_id TEXT NOT NULL UNIQUE,
                reserved_at TEXT NOT NULL
            )
        """)
        unreserved = db.execute(
            """SELECT j.job_id FROM jobs AS j LEFT JOIN trace_reservations AS r ON r.job_id = j.job_id
               WHERE j.type = 'embed' AND j.status = 'queued' AND r.job_id IS NULL""",
        ).fetchall()
        for job in unreserved:
            reserve_trace_id(db, job["job_id"])


def reserve_trace_id(db: sqlite3.Connection, job_id: str) -> None:
    """Reserve an ID compatible with the current watermark payload in the caller's transaction."""
    reserved_at = datetime.now(timezone.utc).isoformat()
    for _ in range(8):
        inserted = db.execute(
            """INSERT INTO trace_reservations (job_id, trace_id, reserved_at) VALUES (?, ?, ?)
               ON CONFLICT(trace_id) DO NOTHING""",
            (job_id, token_hex(TRACE_BYTES), reserved_at),
        ).rowcount
        if inserted:
            return
    raise RuntimeError("Could not reserve a unique watermark identifier.")


def submit_job(
    data_dir: Path, owner: str, key: str, request: JobInput, *, permissions: Sequence[Permission] | None = None,
    embed_profile_id: str | None = None,
) -> AcceptedJob:
    visible = request.visible_watermark if isinstance(request, EmbedInput) else False
    review = isinstance(request, ExtractInput) and request.experimental_review
    with open_database(data_dir) as db, db:
        # Serialize the lookup and insert across concurrent requests and processes.
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            """SELECT job_id, type, asset_id, visible_watermark, experimental_review, status FROM jobs
               WHERE account_id = ? AND idempotency_key = ?""",
            (owner, key),
        ).fetchone()
        if existing is not None:
            if (existing["type"], existing["asset_id"], existing["visible_watermark"], existing["experimental_review"]) != (
                request.type, request.asset_id, visible, review,
            ):
                raise ApiError(409, "idempotency_conflict", "该重试标识已用于另一组参数。")
            return AcceptedJob(job_id=existing["job_id"], status=existing["status"])

        profile_id = LEGACY_PROFILE.profile_id
        if isinstance(request, EmbedInput):
            profile_id = CURRENT_PROFILE_ID if embed_profile_id is None else embed_profile_id
            if profile_id not in {LEGACY_PROFILE.profile_id, EXPERIMENTAL_CPU_CACHE_PROFILE.profile_id}:
                raise ValueError("Unsupported embedding watermark profile.")

        asset = db.execute(
            """SELECT a.purpose, a.expires_at, a.filename, s.recording_id FROM assets AS a
               LEFT JOIN recording_sources AS s ON a.asset_id = s.asset_id
               WHERE a.asset_id = ? AND a.account_id = ?""",
            (request.asset_id, owner),
        ).fetchone()
        now = datetime.now(timezone.utc)
        if (
            asset is None
            or datetime.fromisoformat(asset["expires_at"].replace("Z", "+00:00")) <= now
            or not (data_dir / "assets" / asset["filename"]).is_file()
            or (asset["recording_id"] is not None and not can_access_recording(db, asset["recording_id"], owner))
        ):
            raise ApiError(404, "asset_not_found", "该素材不可用，请重新选择文件。")
        expected_purpose = "source" if request.type == "embed" else "sample"
        if asset["purpose"] != expected_purpose:
            raise ApiError(422, "invalid_request", "素材用途与任务类型不符。")

        job_id = uuid4().hex
        db.execute(
            """INSERT INTO jobs (job_id, account_id, idempotency_key, type, asset_id,
                                 visible_watermark, experimental_review, status, submitted_at,
                                 permissions_json, watermark_profile)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
            (job_id, owner, key, request.type, request.asset_id, visible, review, now.isoformat(),
             json.dumps(list(permissions)) if permissions is not None else None, profile_id),
        )
        if isinstance(request, EmbedInput):
            reserve_trace_id(db, job_id)
        return AcceptedJob(job_id=job_id, status="queued")


def get_job(data_dir: Path, owner: str, job_id: str) -> Job:
    with open_database(data_dir) as db:
        row = db.execute(
            """SELECT type, status, progress, embed_remaining_seconds, cancel_requested, result_json, error_json
               FROM jobs WHERE job_id = ? AND account_id = ?""",
            (job_id, owner),
        ).fetchone()
    if row is None:
        raise ApiError(404, "job_not_found", "找不到可访问的任务。")
    if row["status"] == "succeeded":
        if row["type"] == "embed":
            return SucceededEmbedJob(job_id=job_id, result=EmbedResult.model_validate_json(row["result_json"]))
        return SucceededExtractJob(job_id=job_id, result=json.loads(row["result_json"]))
    if row["status"] == "failed":
        return FailedJob(job_id=job_id, type=row["type"], error=JobError.model_validate_json(row["error_json"]))
    return InProgressJob(job_id=job_id, type=row["type"], status=row["status"], progress=row["progress"],
                         embed_remaining_seconds=row["embed_remaining_seconds"],
                         cancel_requested=bool(row["cancel_requested"]))


class ExportCancelled(Exception):
    pass


def cancelled_error() -> JobError:
    return JobError(code="cancelled", message="导出已取消。")


def cancel_export(data_dir: Path, job_id: str, *, owner: str | None = None) -> str:
    """Only the local queue command may omit owner. Serialize with claiming and publication."""
    if not (data_dir / "assets.sqlite3").is_file():
        raise ValueError("找不到任务库。")
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT status, error_json FROM jobs WHERE job_id=? AND type='embed'
                            AND (? IS NULL OR account_id=?)""", (job_id, owner, owner)).fetchone()
        if owner is not None:
            if row is None:
                raise ApiError(404, "job_not_found", "找不到可访问的任务。")
            if row["status"] == "failed" and json.loads(row["error_json"] or "{}").get("code") == "cancelled":
                return "cancelled"
            if row["status"] not in ("queued", "running"):
                raise ApiError(409, "job_finished", "任务已结束，请重新查询结果。")
        if not row or row["status"] not in ("queued", "running"):
            raise ValueError("找不到可取消的导出任务。")
        if row["status"] == "queued":
            db.execute("UPDATE jobs SET status='failed', error_json=? WHERE job_id=?",
                       (cancelled_error().model_dump_json(), job_id))
            return "cancelled"
        db.execute("UPDATE jobs SET cancel_requested=1, embed_remaining_seconds=NULL WHERE job_id=?", (job_id,))
        return "cancel_requested"


def update_export_progress(data_dir: Path, job_id: str, progress: int | None, eta: int | None) -> None:
    with open_database(data_dir) as db, db:
        updated = db.execute("""UPDATE jobs SET progress=?, embed_remaining_seconds=?
                                WHERE job_id=? AND type='embed' AND status='running' AND cancel_requested=0""",
                             (progress, eta, job_id))
        if not updated.rowcount:
            raise ExportCancelled()


def requeue_interrupted_jobs(data_dir: Path) -> int:
    """Called while holding the exclusive worker lock."""
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT job_id FROM jobs WHERE status='running' AND cancel_requested=1"):
            export_path(data_dir, row["job_id"]).unlink(missing_ok=True)
        db.execute("UPDATE jobs SET status='failed', error_json=? WHERE status='running' AND cancel_requested=1",
                   (cancelled_error().model_dump_json(),))
        return db.execute("""UPDATE jobs SET status='queued', progress=NULL, embed_remaining_seconds=NULL
                             WHERE status='running'""").rowcount


def claim_job(data_dir: Path) -> ClaimedJob | None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute(
            """SELECT j.job_id, j.type, j.visible_watermark, j.experimental_review, j.watermark_profile,
                      a.filename, r.trace_id, r.reserved_at,
                      s.asset_id IS NOT NULL AS historical_recording
               FROM jobs AS j
               LEFT JOIN assets AS a ON j.asset_id = a.asset_id AND j.account_id = a.account_id
                   AND a.purpose = CASE j.type WHEN 'embed' THEN 'source' ELSE 'sample' END
               LEFT JOIN trace_reservations AS r ON r.job_id = j.job_id
               LEFT JOIN recording_sources AS s ON s.asset_id = a.asset_id
               WHERE j.status = 'queued'
               ORDER BY j.submitted_at, j.job_id LIMIT 1""",
        ).fetchone()
        if job is None:
            return None
        db.execute("UPDATE jobs SET status = 'running' WHERE job_id = ?", (job["job_id"],))
        source = data_dir / "assets" / job["filename"] if job["filename"] else None
        return ClaimedJob(
            job_id=job["job_id"], type=job["type"], source=source, trace_id=job["trace_id"],
            visible_watermark=bool(job["visible_watermark"]),
            reserved_at=job["reserved_at"],
            experimental_review=bool(job["experimental_review"]),
            watermark_profile=job["watermark_profile"],
            historical_recording=bool(job["historical_recording"]),
        )


def store_job_outcome(db: sqlite3.Connection, job: ClaimedJob, outcome: ExtractResult | EmbedResult | JobError) -> JobStatus:
    status: JobStatus
    if isinstance(outcome, JobError):
        status, result_json, error_json = "failed", None, outcome.model_dump_json()
    else:
        result_json = outcome.model_dump_json() if isinstance(outcome, EmbedResult) else json.dumps(outcome)
        status, error_json = "succeeded", None
    updated = db.execute(
        """UPDATE jobs SET status = ?, result_json = ?, error_json = ?
           WHERE job_id = ? AND type = ? AND status = 'running'""",
        (status, result_json, error_json, job.job_id, job.type),
    ).rowcount
    if updated != 1:
        raise RuntimeError("Job is no longer running.")
    return status


def finish_job(data_dir: Path, job: ClaimedJob, outcome: ExtractResult | JobError) -> JobStatus:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM jobs WHERE job_id=? AND cancel_requested=1", (job.job_id,)).fetchone():
            outcome = cancelled_error()
        return store_job_outcome(db, job, outcome)


def finish_export(data_dir: Path, job: ClaimedJob, retention_hours: int) -> JobStatus:
    path = export_path(data_dir, job.job_id)
    before, digest = artifact_digest(path)
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM jobs WHERE job_id=? AND status='running' AND cancel_requested=1",
                      (job.job_id,)).fetchone():
            path.unlink(missing_ok=True)
            return store_job_outcome(db, job, cancelled_error())
        after = path.stat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns):
            raise OSError("Export changed during registration")
        result = register_export(db, job.job_id, retention_hours, size_bytes=before.st_size, sha256=digest)
        return store_job_outcome(db, job, result)
