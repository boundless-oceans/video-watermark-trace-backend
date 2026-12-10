"""Associate an eligible watermarked export with one external distribution."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .errors import ApiError
from .exports import require_available_export
from .storage import open_database


@dataclass(frozen=True)
class PackageIssue:
    package_id: str
    artifact_id: str
    trace_id: str
    account_id: str
    recipient: str
    purpose: str
    registered_at: str
    expires_at: str


def initialize_package_issues(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS package_issues (
                package_id TEXT PRIMARY KEY NOT NULL,
                artifact_id TEXT NOT NULL UNIQUE REFERENCES export_records(artifact_id),
                trace_id TEXT NOT NULL UNIQUE,
                account_id TEXT NOT NULL,
                recipient TEXT NOT NULL,
                purpose TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)


def register_package_issue(
    data_dir: Path, *, owner: str, artifact_id: str, recipient: str, purpose: str,
    expires_at: datetime, now: datetime | None = None,
) -> PackageIssue:
    """Reserve an export for this recipient. The caller supplies the authenticated owner."""
    recipient, purpose = recipient.strip(), purpose.strip()
    if not recipient or not purpose:
        raise ValueError("Recipient and purpose are required.")
    if expires_at.utcoffset() is None or (now is not None and now.utcoffset() is None):
        raise ValueError("Package times must include a time zone.")
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        expires_at = expires_at.astimezone(timezone.utc)
        if expires_at <= current:
            raise ValueError("Package expiry must be in the future.")
        artifact = require_available_export(db, data_dir, owner, artifact_id, now=current)
        expiry = expires_at.isoformat()
        previous = db.execute("SELECT * FROM package_issues WHERE artifact_id = ?", (artifact_id,)).fetchone()
        if previous is not None:
            existing = PackageIssue(**dict(previous))
            if (existing.recipient, existing.purpose, existing.expires_at) == (recipient, purpose, expiry):
                return existing
            raise ApiError(409, "artifact_already_assigned", "成品已绑定外发记录，请重新生成水印成品。")
        issue = PackageIssue(uuid4().hex, artifact_id, artifact["trace_id"], owner, recipient,
                             purpose, current.isoformat(), expiry)
        db.execute(
            """INSERT INTO package_issues
               (package_id, artifact_id, trace_id, account_id, recipient, purpose, registered_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (issue.package_id, issue.artifact_id, issue.trace_id, issue.account_id, issue.recipient,
             issue.purpose, issue.registered_at, issue.expires_at),
        )
    return issue


def find_package_issue(data_dir: Path, trace_id: str) -> PackageIssue | None:
    """Look up retained distribution metadata for an authorized investigator."""
    with open_database(data_dir) as db:
        row = db.execute("SELECT * FROM package_issues WHERE trace_id = ?", (trace_id,)).fetchone()
    return PackageIssue(**dict(row)) if row is not None else None
