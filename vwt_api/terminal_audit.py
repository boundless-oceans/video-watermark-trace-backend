"""Store terminal credentials and append-only write audit events."""

import base64
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import ApiError
from .exports import get_trace, require_available_export
from .storage import open_database

TraceId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")]
ArtifactId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Outcome = Literal["succeeded", "failed", "blocked"]
Readback = Literal["not_checked", "matched", "mismatched", "read_failed"]
FailureCode = Literal["device_unavailable", "target_exists", "create_failed", "write_failed",
                      "flush_failed", "close_failed", "io_error", "policy_denied"]
Source = Literal["terminal", "simulation"]
DeviceLabel = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^:/\\\x00-\x1f\x7f]+$")]
TOKEN = re.compile(r"vwt_terminal_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}")


def _require_timestamp(value):
    if not isinstance(value, datetime) and (
        not isinstance(value, str)
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})", value)
    ):
        raise ValueError("Use a date-time string with a timezone.")
    return value


class ObservationBindingCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    previous_credential_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class ObservationReport(BaseModel):
    """A terminal supplies file evidence, never a trace or actor assignment."""
    model_config = ConfigDict(extra="forbid")

    report_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    observed_at: AwareDatetime
    fingerprint_prefix: Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
    size_bytes: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @field_validator("observed_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        return _require_timestamp(value)

    @field_validator("observed_at")
    @classmethod
    def utc(cls, value):
        return value.astimezone(timezone.utc)


class TerminalEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    artifact_id: ArtifactId
    trace_id: TraceId | None = None
    occurred_at: AwareDatetime
    outcome: Outcome
    readback: Readback
    device_label: DeviceLabel | None = None
    failure_code: FailureCode | None = None

    @field_validator("occurred_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        return _require_timestamp(value)

    @model_validator(mode="after")
    def validate_result(self):
        if any(getattr(self, name) is None for name in self.model_fields_set
               & {"trace_id", "device_label", "failure_code"}):
            raise ValueError("Optional event fields must be omitted when unavailable.")
        if self.outcome == "succeeded":
            if self.failure_code is not None:
                raise ValueError("Successful writes cannot include a failure code.")
        elif (self.readback != "not_checked" or self.failure_code is None
              or (self.outcome == "blocked") != (self.failure_code == "policy_denied")):
            raise ValueError("Invalid failure, policy or readback combination.")
        self.occurred_at = self.occurred_at.astimezone(timezone.utc)
        return self


class TerminalEvent(TerminalEventInput):
    trace_id: TraceId
    received_at: AwareDatetime
    source: Source
    terminal_id: ArtifactId
    actor_account_id: ArtifactId


class TerminalEventPage(BaseModel):
    items: list[TerminalEvent]
    next_cursor: str | None


class ExportObservation(BaseModel):
    event_id: ArtifactId
    trace_id: TraceId
    terminal_id: ArtifactId
    observed_at: AwareDatetime
    fingerprint_prefix: Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
    candidate_count: Annotated[int, Field(ge=1)]


class ObservationPage(BaseModel):
    items: list[ExportObservation]
    next_cursor: str | None


def initialize_terminal_audit(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS audit_terminals (
            terminal_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL,
            source TEXT NOT NULL, created_at TEXT NOT NULL, disabled_at TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS terminal_credentials (
            credential_id TEXT PRIMARY KEY NOT NULL, terminal_id TEXT NOT NULL,
            digest TEXT NOT NULL, issued_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS terminal_volumes (
            terminal_id TEXT NOT NULL, fingerprint TEXT NOT NULL, allowed_at TEXT NOT NULL,
            revoked_at TEXT, PRIMARY KEY(terminal_id, fingerprint)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS terminal_write_events (
            sequence INTEGER PRIMARY KEY, terminal_id TEXT NOT NULL, event_id TEXT NOT NULL,
            trace_id TEXT NOT NULL, event_json TEXT NOT NULL, UNIQUE(terminal_id, event_id)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS terminal_events_trace ON terminal_write_events(trace_id, sequence)")
        _initialize_observations(db)


def register_terminal(data_dir: Path, account_id: str, source: Source) -> str:
    terminal_id = uuid4().hex
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if source not in ("terminal", "simulation") or not _exporter_enabled(db, account_id):
            raise ValueError("An enabled exporter and a valid source are required.")
        db.execute("INSERT INTO audit_terminals VALUES (?, ?, ?, ?, NULL)",
                   (terminal_id, account_id, source, datetime.now(timezone.utc).isoformat()))
    return terminal_id


def _exporter_enabled(db, account_id: str) -> bool:
    return db.execute("""SELECT 1 FROM local_accounts a JOIN account_roles r USING(account_id)
                         WHERE a.account_id = ? AND a.enabled = 1 AND r.role = 'exporter'""",
                      (account_id,)).fetchone() is not None


def set_volume_allowed(data_dir: Path, terminal_id: str, fingerprint: str, *, allowed: bool) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("Invalid volume fingerprint.")
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc).isoformat()
        if not allowed:
            result = db.execute("""UPDATE terminal_volumes SET revoked_at = COALESCE(revoked_at, ?)
                                   WHERE terminal_id = ? AND fingerprint = ?""", (now, terminal_id, fingerprint))
            if not result.rowcount:
                raise ValueError("Unknown volume.")
            return
        row = db.execute("""SELECT account_id FROM audit_terminals
                            WHERE terminal_id = ? AND source = 'terminal' AND disabled_at IS NULL""",
                         (terminal_id,)).fetchone()
        if row is None or not _exporter_enabled(db, row["account_id"]):
            raise ValueError("An enabled physical terminal and exporter are required.")
        db.execute("""INSERT INTO terminal_volumes (terminal_id, fingerprint, allowed_at) VALUES (?, ?, ?)
                      ON CONFLICT(terminal_id, fingerprint) DO UPDATE SET allowed_at=excluded.allowed_at,
                      revoked_at=NULL WHERE terminal_volumes.revoked_at IS NOT NULL""",
                   (terminal_id, fingerprint, now))


def list_volumes(data_dir: Path, terminal_id: str) -> list[dict]:
    with open_database(data_dir) as db:
        return [dict(row) for row in db.execute(
            """SELECT fingerprint, allowed_at, revoked_at FROM terminal_volumes
               WHERE terminal_id = ? ORDER BY fingerprint""", (terminal_id,))]


def issue_credential(data_dir: Path, terminal_id: str, ttl_hours: int) -> dict[str, str]:
    credential_id = uuid4().hex
    token = f"vwt_terminal_{credential_id}.{token_urlsafe(32)}"
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=ttl_hours)
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT account_id FROM audit_terminals WHERE terminal_id = ? AND disabled_at IS NULL",
                         (terminal_id,)).fetchone()
        if ttl_hours <= 0 or row is None or not _exporter_enabled(db, row["account_id"]):
            raise ValueError("Terminal or bound account is unavailable.")
        db.execute("INSERT INTO terminal_credentials VALUES (?, ?, ?, ?, ?, NULL)",
                   (credential_id, terminal_id, _digest(token), now.isoformat(), expires.isoformat()))
    return {"credential_id": credential_id, "terminal_id": terminal_id,
            "expires_at": expires.isoformat(), "token": token}


def revoke_credential(data_dir: Path, credential_id: str) -> None:
    with open_database(data_dir) as db, db:
        changed = db.execute("""UPDATE terminal_credentials SET revoked_at = COALESCE(revoked_at, ?)
                                WHERE credential_id = ?""", (datetime.now(timezone.utc).isoformat(), credential_id))
        if not changed.rowcount:
            raise ValueError("Unknown terminal credential.")


def disable_terminal(data_dir: Path, terminal_id: str) -> None:
    with open_database(data_dir) as db, db:
        changed = db.execute("""UPDATE audit_terminals SET disabled_at = COALESCE(disabled_at, ?)
                                WHERE terminal_id = ?""", (datetime.now(timezone.utc).isoformat(), terminal_id))
        if not changed.rowcount:
            raise ValueError("Unknown terminal.")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _require_terminal(db: sqlite3.Connection, token: str, now: datetime) -> sqlite3.Row:
    match = TOKEN.fullmatch(token)
    if not match:
        raise ApiError(401, "unauthorized", "需要有效的终端凭证。")
    credential = db.execute("""SELECT c.*, t.account_id, t.source, t.disabled_at FROM terminal_credentials c
                               JOIN audit_terminals t USING(terminal_id) WHERE credential_id = ?""",
                            (match[1],)).fetchone()
    if (credential is None or not compare_digest(credential["digest"], _digest(token))
            or credential["revoked_at"] is not None
            or not datetime.fromisoformat(credential["issued_at"]) <= now
            < datetime.fromisoformat(credential["expires_at"])):
        raise ApiError(401, "unauthorized", "需要有效的终端凭证。")
    if credential["disabled_at"] is not None or not _exporter_enabled(db, credential["account_id"]):
        raise ApiError(403, "forbidden", "终端或绑定的产品账号不可用。")
    return credential


def _observer(db, token):
    credential = _require_terminal(db, token, datetime.now(timezone.utc))
    if credential["source"] != "terminal":
        raise ApiError(403, "forbidden", "需要真实终端凭证。")
    return credential["terminal_id"]


def check_observation_binding(data_dir: Path, token: str, check: ObservationBindingCheck) -> None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN")
        terminal_id = _observer(db, token)
        # Historical ownership only. Never authenticate with the previous credential.
        row = db.execute("""SELECT 1 FROM terminal_credentials
                            WHERE credential_id=? AND terminal_id=?""",
                         (check.previous_credential_id, terminal_id)).fetchone()
        if row is None:
            raise ApiError(403, "forbidden", "无法确认凭证属于同一终端。")


def prepare_observations(data_dir: Path, token: str) -> None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _observer(db, token)
        _initialize_observations(db)


def _initialize_observations(db):
    db.execute("""CREATE TABLE IF NOT EXISTS terminal_observation_receipts (
        terminal_id TEXT NOT NULL, report_id TEXT NOT NULL, payload_digest TEXT NOT NULL,
        received_at TEXT NOT NULL, event_id TEXT, PRIMARY KEY(terminal_id, report_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS terminal_export_observations (
        event_id TEXT NOT NULL, trace_id TEXT NOT NULL, terminal_id TEXT NOT NULL,
        observed_at TEXT NOT NULL, fingerprint_prefix TEXT NOT NULL,
        PRIMARY KEY(event_id, trace_id)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS observations_by_trace
                  ON terminal_export_observations(trace_id, observed_at)""")


def accept_observation(data_dir: Path, token: str, report: ObservationReport) -> bool:
    """Return whether this receipt is new, without disclosing the result of matching."""
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        terminal_id = _observer(db, token)
        payload = json.dumps(report.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        previous = db.execute("""SELECT payload_digest FROM terminal_observation_receipts
                                 WHERE terminal_id=? AND report_id=?""",
                              (terminal_id, report.report_id)).fetchone()
        if previous is not None:
            if not compare_digest(previous["payload_digest"], digest):
                raise ApiError(409, "observation_conflict", "同一报告编号已使用不同内容。")
            return False

        event_id = uuid4().hex
        matches = db.execute("""INSERT INTO terminal_export_observations
            (event_id, trace_id, terminal_id, observed_at, fingerprint_prefix)
            SELECT ?, trace_id, ?, ?, ? FROM export_records
            WHERE artifact_size_bytes=? AND artifact_sha256=?""",
            (event_id, terminal_id, report.observed_at.isoformat(), report.fingerprint_prefix,
             report.size_bytes, report.sha256))
        # Keep a receipt even for a miss. A retry must not query a later export index.
        db.execute("""INSERT INTO terminal_observation_receipts
            (terminal_id, report_id, payload_digest, received_at, event_id) VALUES (?, ?, ?, ?, ?)""",
            (terminal_id, report.report_id, digest, datetime.now(timezone.utc).isoformat(),
             event_id if matches.rowcount else None))
        return True


def list_observations(data_dir: Path, trace_id: str, limit: int = 20,
                      cursor: str | None = None) -> ObservationPage:
    get_trace(data_dir, trace_id)
    if not 1 <= limit <= 100:
        raise ApiError(422, "invalid_request", "每页应为 1 到 100 条。")
    with open_database(data_dir) as db:
        params = [trace_id]
        boundary = ""
        if cursor is not None:
            # Resolve the sort key from the stored observation, scoped to this trace.
            match = re.fullmatch(r"obs-([0-9a-f]{8})-([0-9a-f]{32})", cursor)
            row = None
            if match and match[1] == trace_id:
                row = db.execute("""SELECT observed_at FROM terminal_export_observations
                                    WHERE trace_id=? AND event_id=?""", (trace_id, match[2])).fetchone()
            if row is None:
                raise ApiError(422, "invalid_request", "无效的命中记录分页游标。")
            boundary = "AND (o.observed_at, o.event_id) < (?, ?)"
            params.extend([row["observed_at"], match[2]])
        rows = db.execute(f"""SELECT o.*,
            (SELECT count(*) FROM terminal_export_observations c
             WHERE c.event_id=o.event_id) AS candidate_count
            FROM terminal_export_observations o WHERE o.trace_id=? {boundary}
            ORDER BY o.observed_at DESC, o.event_id DESC LIMIT ?""", (*params, limit + 1)).fetchall()
    items = [ExportObservation(**dict(row)) for row in rows[:limit]]
    next_cursor = f"obs-{trace_id}-{items[-1].event_id}" if len(rows) > limit else None
    return ObservationPage(items=items, next_cursor=next_cursor)


def record_observation(data_dir: Path, token: str, prefix: str, trace_ids: list[str]) -> str:
    """Group all candidates for one content match without attributing a write."""
    if not re.fullmatch("[0-9a-f]{12}", prefix) or not trace_ids:
        raise ValueError("Invalid observation")
    event_id = uuid4().hex
    observed_at = datetime.now(timezone.utc).isoformat()
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        terminal_id = _observer(db, token)
        for trace in trace_ids:
            result = db.execute("""INSERT INTO terminal_export_observations
                (event_id, trace_id, terminal_id, observed_at, fingerprint_prefix)
                SELECT ?, trace_id, ?, ?, ? FROM export_records
                WHERE trace_id=? AND artifact_size_bytes>0 AND artifact_sha256 IS NOT NULL""",
                (event_id, terminal_id, observed_at, prefix, trace))
            if result.rowcount != 1:
                raise ApiError(409, "export_index_changed", "成品登记已变化。")
    return event_id


def _append_event(db: sqlite3.Connection, event: TerminalEvent) -> None:
    db.execute("""INSERT INTO terminal_write_events(terminal_id, event_id, trace_id, event_json)
                  VALUES (?, ?, ?, ?)""", (event.terminal_id, str(event.event_id), event.trace_id,
                                           event.model_dump_json(exclude_none=True)))


def check_terminal_write(data_dir: Path, token: str, account_id: str, artifact_id: str,
                         fingerprint: str, request_id: str) -> None:
    """Record a verified volume denial without claiming that any bytes were written."""
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        credential = _require_terminal(db, token, now)
        if credential["source"] != "terminal" or credential["account_id"] != account_id:
            raise ApiError(403, "forbidden", "当前终端不能为该账号写盘。")
        volume = db.execute("SELECT revoked_at FROM terminal_volumes WHERE terminal_id=? AND fingerprint=?",
                            (credential["terminal_id"], fingerprint)).fetchone()
        allowed = volume is not None and volume["revoked_at"] is None
        try:
            export = require_available_export(db, data_dir, account_id, artifact_id, now=now)
        except ApiError as error:
            # Keep the same 403 for unapproved volumes regardless of artifact ownership.
            if allowed or error.status != 404:
                raise
        else:
            if allowed:
                return
            reason = "未登记" if volume is None else "已撤销"
            _append_event(db, TerminalEvent(
                event_id=UUID(request_id), artifact_id=artifact_id, trace_id=export["trace_id"],
                occurred_at=now, received_at=now, actor_account_id=account_id,
                terminal_id=credential["terminal_id"], source="terminal",
                device_label=f"写盘预检·卷{reason} [{fingerprint[:12]}]",
                outcome="blocked", failure_code="policy_denied", readback="not_checked",
            ))
    # Raising inside the transaction would roll back the denial record.
    raise ApiError(403, "forbidden", "目标存储卷未获当前终端授权。")


def record_event(data_dir: Path, token: str, incoming: TerminalEventInput) -> tuple[TerminalEvent, bool]:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        credential = _require_terminal(db, token, now)
        terminal_id, account_id = credential["terminal_id"], credential["account_id"]
        export = db.execute("SELECT trace_id FROM export_records WHERE artifact_id = ? AND account_id = ?",
                            (incoming.artifact_id, account_id)).fetchone()
        if export is None:
            raise ApiError(404, "artifact_not_found", "找不到可上报的导出成品。")
        trace_id = export["trace_id"]
        if incoming.trace_id is not None and incoming.trace_id != trace_id:
            raise ApiError(409, "trace_artifact_mismatch", "水印编号与导出成品不匹配。")
        candidate = TerminalEvent(**(incoming.model_dump(exclude_none=True) | {"trace_id": trace_id}),
                                  received_at=now, source=credential["source"], terminal_id=terminal_id,
                                  actor_account_id=account_id)
        row = db.execute("SELECT event_json FROM terminal_write_events WHERE terminal_id = ? AND event_id = ?",
                         (terminal_id, str(incoming.event_id))).fetchone()
        if row is not None:
            existing = TerminalEvent.model_validate_json(row["event_json"])
            if existing != candidate.model_copy(update={"received_at": existing.received_at}):
                raise ApiError(409, "terminal_event_conflict", "同一事件编号已有不同内容。")
            return existing, False
        _append_event(db, candidate)
        return candidate, True


def list_events(data_dir: Path, trace_id: str, limit: int, cursor: str | None) -> TerminalEventPage:
    get_trace(data_dir, trace_id)
    before = 2**63 - 1
    if cursor is not None:
        try:
            tag, before = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
            if tag != trace_id or type(before) is not int or not 0 < before < 2**63:
                raise ValueError
        except (ValueError, TypeError, UnicodeError):
            raise ApiError(422, "invalid_request", "无效的终端事件分页游标。") from None
    with open_database(data_dir) as db:
        rows = db.execute("""SELECT sequence, event_json FROM terminal_write_events
                             WHERE trace_id = ? AND sequence < ? ORDER BY sequence DESC LIMIT ?""",
                          (trace_id, before, limit + 1)).fetchall()
    items = [TerminalEvent.model_validate_json(row["event_json"]) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        position = json.dumps([trace_id, rows[limit - 1]["sequence"]]).encode("ascii")
        next_cursor = base64.urlsafe_b64encode(position).decode("ascii")
    return TerminalEventPage(items=items, next_cursor=next_cursor)
