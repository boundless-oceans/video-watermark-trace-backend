"""Associate an eligible watermarked export with one external distribution."""

import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO
from uuid import uuid4

from .errors import ApiError
from .exports import export_path, require_available_export
from .storage import open_database

PACKAGE_FILENAME = re.compile(r"[0-9a-f]{32}[.]vwtpkg")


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
    ready_at: str | None = None
    filename: str | None = None
    revoked_at: str | None = None
    viewer_account_id: str | None = None
    package_format: str | None = None


def initialize_package_issues(data_dir: Path) -> None:
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS package_issues (
                package_id TEXT PRIMARY KEY NOT NULL,
                artifact_id TEXT NOT NULL UNIQUE REFERENCES export_records(artifact_id),
                trace_id TEXT NOT NULL UNIQUE,
                account_id TEXT NOT NULL,
                recipient TEXT NOT NULL,
                purpose TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                ready_at TEXT,
                filename TEXT,
                revoked_at TEXT,
                viewer_account_id TEXT REFERENCES local_accounts(account_id),
                package_format TEXT
            )
        """)
        columns = {column["name"] for column in db.execute("PRAGMA table_info(package_issues)")}
        for name in ("ready_at", "filename", "revoked_at"):
            if name not in columns:
                db.execute(f"ALTER TABLE package_issues ADD COLUMN {name} TEXT")
        if "viewer_account_id" not in columns:
            db.execute("ALTER TABLE package_issues ADD COLUMN viewer_account_id TEXT REFERENCES local_accounts(account_id)")
        if "package_format" not in columns:
            db.execute("ALTER TABLE package_issues ADD COLUMN package_format TEXT")
            db.execute("UPDATE package_issues SET package_format = 'password-v1' WHERE ready_at IS NOT NULL")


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


def _require_owned_issue(db: sqlite3.Connection, owner: str, package_id: str) -> PackageIssue:
    row = db.execute("SELECT * FROM package_issues WHERE package_id = ? AND account_id = ?",
                     (package_id, owner)).fetchone()
    if row is None:
        raise ApiError(404, "package_not_found", "找不到对应的外发登记。")
    return PackageIssue(**dict(row))


def revoke_package(
    data_dir: Path, *, owner: str, package_id: str, now: datetime | None = None,
) -> PackageIssue:
    """Revoke further server-side operations while retaining the distribution record."""
    if now is not None and now.utcoffset() is None:
        raise ValueError("Package times must include a time zone.")
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        issue = _require_owned_issue(db, owner, package_id)
        if issue.revoked_at is not None:
            return issue
        current = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        revoked_at = current.isoformat()
        db.execute("UPDATE package_issues SET revoked_at = ? WHERE package_id = ?", (revoked_at, package_id))
        return replace(issue, revoked_at=revoked_at)


def _require_live_issue(db: sqlite3.Connection, owner: str, package_id: str, now: datetime) -> PackageIssue:
    issue = _require_owned_issue(db, owner, package_id)
    if issue.revoked_at is not None:
        raise ApiError(409, "package_revoked", "外发登记已撤销。")
    if datetime.fromisoformat(issue.expires_at) <= now:
        raise ApiError(409, "package_expired", "外发登记已到期。")
    return issue


def bind_package_viewer(
    data_dir: Path, *, owner: str, package_id: str, viewer: str, now: datetime | None = None,
) -> PackageIssue:
    """Assign one enabled personal account to the distribution."""
    if now is not None and now.utcoffset() is None:
        raise ValueError("Package times must include a time zone.")
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = datetime.now(timezone.utc) if now is None else now
        issue = _require_live_issue(db, owner, package_id, current)
        account = db.execute("SELECT 1 FROM local_accounts WHERE account_id = ? AND enabled = 1", (viewer,)).fetchone()
        if account is None:
            raise ApiError(404, "viewer_not_found", "找不到可绑定的个人账号。")
        if issue.viewer_account_id == viewer:
            return issue
        if issue.viewer_account_id is not None:
            raise ApiError(409, "viewer_already_bound", "外发包已绑定接收账号。")
        db.execute("UPDATE package_issues SET viewer_account_id = ? WHERE package_id = ?", (viewer, package_id))
        return replace(issue, viewer_account_id=viewer)


def check_package_view(
    data_dir: Path, *, viewer: str, package_id: str, now: datetime | None = None,
) -> str:
    """Return the package deadline for its eligible viewer. Authentication is a caller responsibility."""
    return _require_viewable_package(data_dir, viewer, package_id, now)["expires_at"]


def check_online_package_view(
    data_dir: Path, *, viewer: str, package_id: str, now: datetime | None = None,
) -> str:
    """Return the deadline if the authenticated receiver can still access this online package."""
    return _require_viewable_package(data_dir, viewer, package_id, now, online_only=True)["expires_at"]


def _require_viewable_package(
    data_dir: Path, viewer: str, package_id: str, now: datetime | None, *, online_only: bool = False,
) -> sqlite3.Row:
    if now is not None and now.utcoffset() is None:
        raise ValueError("Package times must include a time zone.")
    with open_database(data_dir) as db:
        row = db.execute(
            """SELECT p.filename, p.expires_at, p.package_format FROM package_issues AS p
               JOIN local_accounts AS a ON a.account_id = p.viewer_account_id AND a.enabled = 1
               WHERE p.package_id = ? AND a.account_id = ? AND p.ready_at IS NOT NULL
                 AND p.revoked_at IS NULL""",
            (package_id, viewer),
        ).fetchone()
    current = datetime.now(timezone.utc) if now is None else now
    if (row is None or datetime.fromisoformat(row["expires_at"]) <= current
            or (online_only and row["package_format"] != "server-v2")):
        raise ApiError(404, "package_not_found", "找不到可查看的外发包。")
    return row


def _require_pending_issue(db: sqlite3.Connection, owner: str, package_id: str, now: datetime) -> PackageIssue:
    issue = _require_live_issue(db, owner, package_id, now)
    if issue.ready_at is not None:
        raise ApiError(409, "package_already_ready", "外发包已就绪，不能重新封装。")
    return issue


def seal_package(
    data_dir: Path, *, owner: str, package_id: str, password: bytes, now: datetime | None = None,
    server_key: bytes | None = None,
) -> PackageIssue:
    """Encrypt a registered export and publish it once. Owner comes from the authenticated caller."""
    from .export_package import pack, publish_new_file

    if now is not None and now.utcoffset() is None:
        raise ValueError("Package times must include a time zone.")
    data_dir = data_dir.resolve()
    with open_database(data_dir) as db, db:
        current = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
        issue = _require_pending_issue(db, owner, package_id, current)
        if server_key is not None and issue.viewer_account_id is None:
            raise ApiError(409, "package_viewer_required", "请先绑定接收账号。")
        artifact = require_available_export(db, data_dir, owner, issue.artifact_id, now=current)
    source = export_path(data_dir, artifact["job_id"])
    if source.resolve(strict=True) != source:
        raise ValueError("The export file must use a direct path.")
    directory = data_dir / "packages"
    directory.mkdir(exist_ok=True)
    if directory.resolve(strict=True) != directory:
        raise ValueError("The package directory must use a direct path.")

    # Encrypt outside the database writer lock. Only the final publisher updates the record.
    with TemporaryDirectory(prefix=".sealing-", dir=directory) as staging:
        staged = Path(staging) / "sealed.vwtpkg"
        pack(source, staged, password, server_key=server_key)
        with open_database(data_dir) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
            issue = _require_pending_issue(db, owner, package_id, current)
            filename = f"{uuid4().hex}.vwtpkg"
            ready_at = current.isoformat()
            package_format = "password-v1" if server_key is None else "server-v2"
            db.execute("UPDATE package_issues SET ready_at = ?, filename = ?, package_format = ? WHERE package_id = ?",
                       (ready_at, filename, package_format, package_id))
            publish_new_file(staged, directory / filename)
        return replace(issue, ready_at=ready_at, filename=filename, package_format=package_format)


def open_package(
    data_dir: Path, *, owner: str, package_id: str, now: datetime | None = None,
) -> tuple[BinaryIO, int]:
    """Open the encrypted package for its authenticated issuing account. Caller closes the stream."""
    if now is not None and now.utcoffset() is None:
        raise ValueError("Package times must include a time zone.")
    data_dir = data_dir.resolve()
    with open_database(data_dir) as db:
        row = db.execute(
            """SELECT filename, expires_at FROM package_issues
               WHERE package_id = ? AND account_id = ? AND ready_at IS NOT NULL AND revoked_at IS NULL""",
            (package_id, owner),
        ).fetchone()
    current = datetime.now(timezone.utc) if now is None else now
    unavailable = ApiError(404, "package_not_found", "找不到可读取的外发包。")
    if row is None or datetime.fromisoformat(row["expires_at"]) <= current:
        raise unavailable
    return _open_package_file(data_dir, row["filename"], unavailable)


def _open_package_file(data_dir: Path, filename: str | None, unavailable: ApiError) -> tuple[BinaryIO, int]:
    if not filename or not PACKAGE_FILENAME.fullmatch(filename):
        raise unavailable
    path = data_dir / "packages" / filename
    try:
        if path.resolve(strict=True) != path:
            raise unavailable
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise unavailable
        stream = path.open("rb")
    except (FileNotFoundError, NotADirectoryError):
        raise unavailable from None
    try:
        info = os.fstat(stream.fileno())
        if not os.path.samestat(before, info) or not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise unavailable
    except BaseException:
        stream.close()
        raise
    return stream, info.st_size


@contextmanager
def open_package_for_view(
    data_dir: Path, *, viewer: str, package_id: str, password: bytes, server_key: bytes,
    now: datetime | None = None,
) -> Iterator[tuple[BinaryIO, int]]:
    """Yield the verified video and its length for an authenticated receiver until context exit."""
    data_dir = data_dir.resolve()
    row = _require_viewable_package(data_dir, viewer, package_id, now, online_only=True)
    unavailable = ApiError(404, "package_not_found", "找不到可查看的外发包。")

    from .export_package import PackageError, decrypt_package_stream

    if server_key is None:
        raise PackageError("The server key is required for online viewing.")

    with TemporaryFile(dir=data_dir) as video:
        package, _ = _open_package_file(data_dir, row["filename"], unavailable)
        with package:
            decrypt_package_stream(package, password, video, server_key=server_key)
        size = video.tell()
        video.seek(0)
        check_online_package_view(data_dir, viewer=viewer, package_id=package_id, now=now)
        yield video, size


@contextmanager
def stream_package_for_view(
    data_dir: Path, *, viewer: str, package_id: str, password: bytes, server_key: bytes,
    now: datetime | None = None,
) -> Iterator[tuple[Iterator[bytes], int]]:
    """Provide bounded chunks and recheck the authenticated receiver before each delivery."""
    data_dir = data_dir.resolve()

    def authorized_chunks(video: BinaryIO) -> Iterator[bytes]:
        for chunk in iter(lambda: video.read(64 * 1024), b""):
            check_online_package_view(data_dir, viewer=viewer, package_id=package_id, now=now)
            yield chunk

    with open_package_for_view(data_dir, viewer=viewer, package_id=package_id, password=password,
                               server_key=server_key, now=now) as (video, size):
        with closing(authorized_chunks(video)) as chunks:
            yield chunks, size
