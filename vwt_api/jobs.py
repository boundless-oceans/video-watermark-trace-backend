"""Persist accepted video processing jobs and serve their queued status."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .errors import ApiError
from .storage import open_database

JobType = Literal["embed", "extract"]


class EmbedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["embed"]
    asset_id: Annotated[str, Field(min_length=1)]
    visible_watermark: StrictBool = False


class ExtractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["extract"]
    asset_id: Annotated[str, Field(min_length=1)]


JobInput = EmbedInput | ExtractInput


class AcceptedJob(BaseModel):
    job_id: str
    status: Literal["queued"]


class QueuedJob(AcceptedJob):
    type: JobType
    progress: None = None
    result: None = None
    error: None = None


CREATE_JOBS = """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        type TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        visible_watermark INTEGER NOT NULL,
        status TEXT NOT NULL,
        submitted_at TEXT NOT NULL,
        UNIQUE (account_id, idempotency_key)
    )
"""


def submit_job(data_dir: Path, owner: str, key: str, request: EmbedInput | ExtractInput) -> AcceptedJob:
    visible = request.visible_watermark if isinstance(request, EmbedInput) else False
    with open_database(data_dir) as db, db:
        db.execute(CREATE_JOBS)
        # Serialize the lookup and insert across concurrent requests and processes.
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            """SELECT job_id, type, asset_id, visible_watermark, status FROM jobs
               WHERE account_id = ? AND idempotency_key = ?""",
            (owner, key),
        ).fetchone()
        if existing is not None:
            if (existing["type"], existing["asset_id"], existing["visible_watermark"]) != (
                request.type, request.asset_id, visible,
            ):
                raise ApiError(409, "idempotency_conflict", "该重试标识已用于另一组参数。")
            return AcceptedJob(job_id=existing["job_id"], status=existing["status"])

        asset = db.execute(
            "SELECT purpose, expires_at, filename FROM assets WHERE asset_id = ? AND account_id = ?",
            (request.asset_id, owner),
        ).fetchone()
        now = datetime.now(timezone.utc)
        if (
            asset is None
            or datetime.fromisoformat(asset["expires_at"].replace("Z", "+00:00")) <= now
            or not (data_dir / "assets" / asset["filename"]).is_file()
        ):
            raise ApiError(404, "asset_not_found", "该素材不可用，请重新选择文件。")
        expected_purpose = "source" if request.type == "embed" else "sample"
        if asset["purpose"] != expected_purpose:
            raise ApiError(422, "invalid_request", "素材用途与任务类型不符。")

        job_id = uuid4().hex
        db.execute(
            """INSERT INTO jobs (job_id, account_id, idempotency_key, type, asset_id,
                                 visible_watermark, status, submitted_at)
               VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)""",
            (job_id, owner, key, request.type, request.asset_id, visible, now.isoformat()),
        )
        return AcceptedJob(job_id=job_id, status="queued")


def get_job(data_dir: Path, owner: str, job_id: str) -> QueuedJob:
    with open_database(data_dir) as db:
        db.execute(CREATE_JOBS)
        row = db.execute(
            "SELECT job_id, type, status FROM jobs WHERE job_id = ? AND account_id = ?",
            (job_id, owner),
        ).fetchone()
    if row is None:
        raise ApiError(404, "job_not_found", "找不到可访问的任务。")
    return QueuedJob(job_id=row["job_id"], type=row["type"], status=row["status"])
