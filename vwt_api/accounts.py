"""Local accounts and revocable random credentials; not yet wired into HTTP."""

import hashlib
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .storage import open_database

if TYPE_CHECKING:
    from .exports import Permission

Role = Literal["exporter", "investigator"]
ROLE_PERMISSIONS: dict[str, tuple["Permission", ...]] = {
    "exporter": ("watermark:embed",),
    "investigator": ("watermark:extract", "trace:read"),
}
TOKEN_PATTERN = re.compile(r"vwt_([0-9a-f]{32})\.[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class LocalAccount:
    account_id: str
    display_name: str
    roles: tuple[Role, ...]
    enabled: bool

    @property
    def permissions(self) -> tuple["Permission", ...]:
        return tuple(dict.fromkeys(p for role in self.roles for p in ROLE_PERMISSIONS[role]))


@dataclass(frozen=True)
class IssuedToken:
    credential_id: str
    account_id: str
    created_at: datetime
    expires_at: datetime
    token: str = field(repr=False)


CredentialStatus = Literal["active", "expired", "revoked", "account_disabled", "not_yet_valid"]


@dataclass(frozen=True)
class CredentialInfo:
    """A list-safe projection with no secret or stored digest."""

    credential_id: str
    account_id: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    status: CredentialStatus


def _utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("An aware datetime is required.")
    return now.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _text(value: str, *, maximum: int) -> str:
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid account name or local actor.")
    result = value.strip()
    if not 1 <= len(result) <= maximum:
        raise ValueError("Invalid account name or local actor.")
    return result


def _roles(values: Sequence[str]) -> tuple[Role, ...]:
    if (not isinstance(values, (list, tuple)) or not values
            or any(not isinstance(role, str) or role not in ROLE_PERMISSIONS for role in values)
            or len(set(values)) != len(values)):
        raise ValueError("Select distinct supported account roles.")
    return tuple(sorted(values))


def _identifier(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError("Invalid account or credential identifier.")


@contextmanager
def _database(data_dir: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    with open_database(data_dir) as db:
        db.execute("PRAGMA foreign_keys = ON")
        # Explicit transactions give authentication a consistent credential/role snapshot,
        # and ensure a failed audit insertion rolls back the accompanying mutation.
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db


def initialize_accounts(data_dir: Path) -> None:
    """Add account tables without altering existing assets, owners or trace records."""
    with _database(data_dir, write=True) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS local_accounts (
                account_id TEXT PRIMARY KEY NOT NULL,
                display_name TEXT NOT NULL,
                enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS account_roles (
                account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
                role TEXT NOT NULL CHECK(role IN ('exporter', 'investigator')),
                PRIMARY KEY (account_id, role)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS account_credentials (
                credential_id TEXT PRIMARY KEY NOT NULL,
                account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
                token_digest TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS credentials_account ON account_credentials(account_id)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS account_management_events (
                event_id INTEGER PRIMARY KEY,
                occurred_at TEXT NOT NULL,
                source TEXT NOT NULL,
                actor TEXT NOT NULL,
                operation TEXT NOT NULL,
                account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
                credential_id TEXT REFERENCES account_credentials(credential_id),
                outcome TEXT NOT NULL
            )
        """)


def _account(db: sqlite3.Connection, account_id: str) -> LocalAccount:
    row = db.execute("SELECT account_id, display_name, enabled FROM local_accounts WHERE account_id = ?",
                     (account_id,)).fetchone()
    if row is None:
        raise ValueError("Account not found.")
    roles = _roles([r[0] for r in db.execute("SELECT role FROM account_roles WHERE account_id = ?",
                                          (account_id,))])
    return LocalAccount(row["account_id"], row["display_name"], roles, bool(row["enabled"]))


def _record(db: sqlite3.Connection, *, operation: str, account_id: str, actor: str,
            now: datetime, credential_id: str | None = None) -> None:
    db.execute("""INSERT INTO account_management_events
                  (occurred_at, source, actor, operation, account_id, credential_id, outcome)
                  VALUES (?, 'local_cli', ?, ?, ?, ?, 'succeeded')""",
               (_timestamp(now), actor, operation, account_id, credential_id))


def create_account(data_dir: Path, display_name: str, roles: Sequence[str], *, actor: str,
                   now: datetime | None = None) -> LocalAccount:
    name, selected, operator = _text(display_name, maximum=80), _roles(roles), _text(actor, maximum=128)
    instant = _utc(now)
    account_id = uuid4().hex
    with _database(data_dir, write=True) as db:
        db.execute("INSERT INTO local_accounts VALUES (?, ?, 1, ?)", (account_id, name, _timestamp(instant)))
        db.executemany("INSERT INTO account_roles VALUES (?, ?)", ((account_id, role) for role in selected))
        _record(db, operation="account_created", account_id=account_id, actor=operator, now=instant)
        result = _account(db, account_id)
    return result


def issue_token(data_dir: Path, account_id: str, *, ttl_hours: int, actor: str,
                now: datetime | None = None) -> IssuedToken:
    _identifier(account_id)
    operator, instant = _text(actor, maximum=128), _utc(now)
    if type(ttl_hours) is not int or ttl_hours <= 0:
        raise ValueError("Credential lifetime must be a positive integer number of hours.")
    try:
        expires = instant + timedelta(hours=ttl_hours)
    except OverflowError as error:
        raise ValueError("Credential lifetime is out of range.") from error
    credential_id = uuid4().hex
    token = f"vwt_{credential_id}.{token_urlsafe(32)}"
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with _database(data_dir, write=True) as db:
        if not _account(db, account_id).enabled:
            raise ValueError("Account is disabled.")
        db.execute("""INSERT INTO account_credentials
                      (credential_id, account_id, token_digest, created_at, expires_at)
                      VALUES (?, ?, ?, ?, ?)""",
                   (credential_id, account_id, digest, _timestamp(instant), _timestamp(expires)))
        _record(db, operation="token_issued", account_id=account_id, actor=operator, now=instant,
                credential_id=credential_id)
    # Nothing containing the secret escapes until both credential and event commit.
    return IssuedToken(credential_id, account_id, instant, expires, token)


def authenticate_token(data_dir: Path, token: str, *, now: datetime | None = None) -> LocalAccount | None:
    if not isinstance(token, str) or len(token) != 80:
        return None
    match = TOKEN_PATTERN.fullmatch(token)
    if match is None:
        return None
    instant = _utc(now)
    with _database(data_dir) as db:
        row = db.execute("SELECT * FROM account_credentials WHERE credential_id = ?", (match[1],)).fetchone()
        if row is None:
            return None
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        if not compare_digest(digest, row["token_digest"]) or row["revoked_at"] is not None:
            return None
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        if not created <= instant < expires:
            return None
        person = _account(db, row["account_id"])
        return person if person.enabled else None


def set_account_roles(data_dir: Path, account_id: str, roles: Sequence[str], *, actor: str,
                      now: datetime | None = None) -> LocalAccount:
    _identifier(account_id)
    selected, operator, instant = _roles(roles), _text(actor, maximum=128), _utc(now)
    with _database(data_dir, write=True) as db:
        person = _account(db, account_id)
        if person.roles != selected:
            db.execute("DELETE FROM account_roles WHERE account_id = ?", (account_id,))
            db.executemany("INSERT INTO account_roles VALUES (?, ?)", ((account_id, role) for role in selected))
            _record(db, operation="roles_changed", account_id=account_id, actor=operator, now=instant)
        result = _account(db, account_id)
    return result


def set_account_enabled(data_dir: Path, account_id: str, enabled: bool, *, actor: str,
                        now: datetime | None = None) -> LocalAccount:
    _identifier(account_id)
    if type(enabled) is not bool:
        raise ValueError("Account enabled state must be boolean.")
    operator, instant = _text(actor, maximum=128), _utc(now)
    with _database(data_dir, write=True) as db:
        person = _account(db, account_id)
        if person.enabled != enabled:
            db.execute("UPDATE local_accounts SET enabled = ? WHERE account_id = ?", (int(enabled), account_id))
            _record(db, operation="account_enabled" if enabled else "account_disabled",
                    account_id=account_id, actor=operator, now=instant)
        result = _account(db, account_id)
    return result


def revoke_token(data_dir: Path, credential_id: str, *, actor: str, now: datetime | None = None) -> None:
    _identifier(credential_id)
    operator, instant = _text(actor, maximum=128), _utc(now)
    with _database(data_dir, write=True) as db:
        row = db.execute("SELECT account_id, revoked_at FROM account_credentials WHERE credential_id = ?",
                         (credential_id,)).fetchone()
        if row is None:
            raise ValueError("Credential not found.")
        if row["revoked_at"] is None:
            db.execute("UPDATE account_credentials SET revoked_at = ? WHERE credential_id = ?",
                       (_timestamp(instant), credential_id))
            _record(db, operation="token_revoked", account_id=row["account_id"], actor=operator,
                    now=instant, credential_id=credential_id)


def list_accounts(data_dir: Path) -> tuple[LocalAccount, ...]:
    with _database(data_dir) as db:
        identifiers = [row[0] for row in db.execute("SELECT account_id FROM local_accounts ORDER BY account_id")]
        return tuple(_account(db, identifier) for identifier in identifiers)


def list_tokens(data_dir: Path, account_id: str, *, now: datetime | None = None) -> tuple[CredentialInfo, ...]:
    _identifier(account_id)
    instant = _utc(now)
    with _database(data_dir) as db:
        person = _account(db, account_id)
        rows = db.execute("""SELECT credential_id, account_id, created_at, expires_at, revoked_at
                             FROM account_credentials WHERE account_id = ? ORDER BY created_at, credential_id""",
                          (account_id,))
        result = []
        for row in rows:
            created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
            revoked = (datetime.fromisoformat(row["revoked_at"].replace("Z", "+00:00"))
                       if row["revoked_at"] is not None else None)
            if revoked is not None:
                status: CredentialStatus = "revoked"
            elif instant >= expires:
                status = "expired"
            elif instant < created:
                status = "not_yet_valid"
            elif not person.enabled:
                status = "account_disabled"
            else:
                status = "active"
            result.append(CredentialInfo(row["credential_id"], row["account_id"], created, expires, revoked, status))
        return tuple(result)
