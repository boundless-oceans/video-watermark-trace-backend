"""Catalog of sealed server recordings and explicit personal account grants."""

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import BinaryIO
from uuid import uuid4

from .accounts import initialize_accounts
from .playback import get_playback_session, initialize_playback
from .storage import open_database


class RecordingUnavailable(LookupError):
    """The account cannot use this recording or its registered file version."""


@dataclass(frozen=True)
class Recording:
    recording_id: str
    camera_id: str
    starts_at: datetime
    ends_at: datetime


class AlreadyImported(Exception):
    """The verified original should be kept and the incoming copy discarded."""

    def __init__(self, recording: Recording):
        self.recording = recording
        super().__init__(recording.recording_id)


@dataclass(frozen=True)
class RecordingSource:
    recording: Recording
    source_sha256: str


AUTHORIZED = """
    FROM recordings AS r
    JOIN recording_access AS g ON g.recording_id = r.recording_id
    JOIN local_accounts AS a ON a.account_id = g.account_id
    JOIN account_roles AS p ON p.account_id = a.account_id AND p.role = 'exporter'
    WHERE g.account_id = ? AND a.enabled = 1
"""


def initialize_recordings(data_dir: Path) -> None:
    initialize_accounts(data_dir)
    with open_database(data_dir) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS recordings (
                recording_id TEXT PRIMARY KEY NOT NULL,
                camera_id TEXT NOT NULL,
                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                file_version TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS recording_access (
                account_id TEXT NOT NULL REFERENCES local_accounts(account_id),
                recording_id TEXT NOT NULL REFERENCES recordings(recording_id),
                PRIMARY KEY (account_id, recording_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS nvr_imports (
                import_key TEXT PRIMARY KEY NOT NULL,
                recording_id TEXT NOT NULL UNIQUE REFERENCES recordings(recording_id)
            )
        """)
        initialize_recording_sources(db)
        initialize_playback(db)


def initialize_recording_sources(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS recording_sources (
            asset_id TEXT PRIMARY KEY NOT NULL REFERENCES assets(asset_id),
            recording_id TEXT NOT NULL,
            camera_id TEXT NOT NULL,
            starts_at TEXT NOT NULL,
            ends_at TEXT NOT NULL,
            source_sha256 TEXT NOT NULL
        )
    """)


def get_recording_source(data_dir: Path, asset_id: str) -> RecordingSource | None:
    """Read a retained snapshot independently of the current catalog and media files."""
    with open_database(data_dir) as db:
        row = db.execute("SELECT * FROM recording_sources WHERE asset_id = ?", (asset_id,)).fetchone()
    return RecordingSource(_entry(row), row["source_sha256"]) if row is not None else None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Recording times must include a time zone.")
    return value.astimezone(timezone.utc)


def _plain(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Recording paths must not contain links or reparse points.")
    return info


def validate_recordings_root(data_dir: Path, root: Path) -> Path:
    root = root.absolute()
    data = data_dir.resolve()
    if root != root.resolve(strict=True) or data.is_relative_to(root) or root.is_relative_to(data):
        raise ValueError("The recording directory must be separate from backend data and use a direct path.")
    if not stat.S_ISDIR(_plain(root).st_mode):
        raise ValueError("The recording root must be a directory.")
    return root


def _source_path(data_dir: Path, root: Path, relative: str) -> Path:
    root = validate_recordings_root(data_dir, root)
    subpath = PureWindowsPath(relative)
    if (subpath.anchor or not subpath.parts or any(
        part == ".." or ":" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
        for part in subpath.parts
    )):
        raise ValueError("Use a relative recording path inside the configured directory.")
    path = root
    for index, part in enumerate(subpath.parts):
        path /= part
        mode = _plain(path).st_mode
        if index < len(subpath.parts) - 1 and not stat.S_ISDIR(mode):
            raise ValueError("Recording path contains a non-directory component.")
    if not stat.S_ISREG(mode):
        raise ValueError("Recording source must be a regular file.")
    return path


def _version(info: os.stat_result) -> str:
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise ValueError("The recording file identity is unavailable.")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


@contextmanager
def _checked_source(
    data_dir: Path, root: Path, relative: str, expected: str | None = None,
) -> Iterator[tuple[BinaryIO, str]]:
    # The source directory is managed by the operator. Compare the opened file
    # against its name and registration, including after the caller copies it.
    path = _source_path(data_dir, root, relative)
    named_version = _version(_plain(path))
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with open(path, "rb", opener=lambda name, _: os.open(name, flags)) as stream:
        version = _version(os.fstat(stream.fileno()))
        if version != named_version or (expected is not None and version != expected):
            raise ValueError("Recording file changed.")
        if _version(_plain(_source_path(data_dir, root, relative))) != version:
            raise ValueError("Recording file changed.")
        yield stream, version
        if (_version(os.fstat(stream.fileno())) != version
                or _version(_plain(_source_path(data_dir, root, relative))) != version):
            raise ValueError("Recording file changed during reading.")


def _content_digest(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def register_recording(data_dir: Path, root: Path, relative_path: str, camera_id: str,
                       starts_at: datetime, ends_at: datetime, *,
                       nvr_source: tuple[str, str] | None = None) -> Recording:
    camera = camera_id.strip()
    if not 1 <= len(camera) <= 80 or any(ord(char) < 32 or ord(char) == 127 for char in camera_id):
        raise ValueError("Invalid camera identifier.")
    start, end = _utc(starts_at), _utc(ends_at)
    if start >= end:
        raise ValueError("Recording end must be later than start.")
    try:
        with _checked_source(data_dir, root, relative_path) as (stream, version):
            if nvr_source is not None:
                digest = _content_digest(stream)
                # Older CLI imports could omit the trailing slash on the same HTTPS origin.
                origin, channel = nvr_source
                base = origin.rstrip("/")
                fields = [channel, camera, start.isoformat(), end.isoformat(), digest]
                key, legacy = (hashlib.sha256(json.dumps([url, *fields]).encode()).hexdigest()
                               for url in (base + "/", base))
    except (OSError, RuntimeError):
        raise ValueError("Recording source is unavailable.") from None
    recording_id = uuid4().hex
    existing = None
    with open_database(data_dir) as db, db:
        if nvr_source is not None:
            # Serialize competing registrations, keeping large file reads outside the lock.
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("""
                SELECT r.* FROM nvr_imports AS i JOIN recordings AS r USING (recording_id)
                WHERE i.import_key IN (?, ?)
                ORDER BY (i.import_key = ?) DESC LIMIT 1
            """, (key, legacy, key)).fetchone()
        if existing is None:
            db.execute("INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?)",
                       (recording_id, camera, start.isoformat(timespec="microseconds"),
                        end.isoformat(timespec="microseconds"), relative_path, version))
            if nvr_source is not None:
                db.execute("INSERT INTO nvr_imports VALUES (?, ?)", (key, recording_id))
    if existing is not None:
        try:
            with _checked_source(data_dir, root, existing["relative_path"], existing["file_version"]) as (old, _):
                if _content_digest(old) != digest:
                    raise ValueError("Content changed.")
        except (OSError, ValueError, RuntimeError):
            raise RecordingUnavailable("Previous import is unavailable.") from None
        raise AlreadyImported(_entry(existing))
    return Recording(recording_id, camera, start, end)


def set_recording_access(data_dir: Path, recording_id: str, account_id: str, *, allowed: bool) -> None:
    if type(allowed) is not bool:
        raise ValueError("Recording access must be boolean.")
    with open_database(data_dir) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone() is None:
            raise ValueError("Recording not found.")
        if db.execute("SELECT 1 FROM local_accounts WHERE account_id = ?", (account_id,)).fetchone() is None:
            raise ValueError("Personal account not found.")
        if allowed:
            db.execute("INSERT OR IGNORE INTO recording_access (account_id, recording_id) VALUES (?, ?)",
                       (account_id, recording_id))
        else:
            db.execute("DELETE FROM recording_access WHERE account_id = ? AND recording_id = ?",
                       (account_id, recording_id))


def _entry(row: sqlite3.Row) -> Recording:
    return Recording(row["recording_id"], row["camera_id"], datetime.fromisoformat(row["starts_at"]),
                     datetime.fromisoformat(row["ends_at"]))


def list_recordings(data_dir: Path, account_id: str) -> tuple[Recording, ...]:
    with open_database(data_dir) as db:
        return tuple(_entry(row) for row in db.execute(
            "SELECT r.recording_id, r.camera_id, r.starts_at, r.ends_at" + AUTHORIZED
            + " ORDER BY r.starts_at DESC, r.recording_id", (account_id,)))


def list_playback_recordings(data_dir: Path, account_id: str) -> tuple[Recording, ...]:
    with open_database(data_dir) as db:
        return tuple(_entry(row) for row in db.execute(
            """SELECT r.recording_id, r.camera_id, r.starts_at, r.ends_at
               FROM playback_access AS p
               JOIN recordings AS r ON r.recording_id = p.recording_id
               JOIN local_accounts AS a ON a.account_id = p.account_id
               WHERE p.account_id = ? AND a.enabled = 1
               ORDER BY r.starts_at DESC, r.recording_id""",
            (account_id,),
        ))


def can_access_recording(db: sqlite3.Connection, recording_id: str, account_id: str) -> bool:
    return db.execute("SELECT 1" + AUTHORIZED + " AND r.recording_id = ?",
                      (account_id, recording_id)).fetchone() is not None


@contextmanager
def open_recording(
    data_dir: Path, root: Path, recording_id: str, account_id: str,
) -> Iterator[tuple[Recording, BinaryIO]]:
    with open_database(data_dir) as db:
        row = db.execute("SELECT r.*" + AUTHORIZED + " AND r.recording_id = ?",
                         (account_id, recording_id)).fetchone()
    if row is None:
        raise RecordingUnavailable("Recording unavailable.")
    with _open_registered_source(data_dir, root, row) as source:
        yield source


@contextmanager
def open_playback_recording(
    data_dir: Path, root: Path, session_id: str, account_id: str,
) -> Iterator[tuple[Recording, BinaryIO]]:
    """Read a registered source within a server-side preparation step."""
    session = get_playback_session(data_dir, session_id, account_id)
    with open_database(data_dir) as db:
        row = db.execute("SELECT * FROM recordings WHERE recording_id = ?", (session.recording_id,)).fetchone()
    if row is None:
        raise RecordingUnavailable("Recording unavailable.")
    with _open_registered_source(data_dir, root, row) as source:
        yield source
    get_playback_session(data_dir, session_id, account_id)


@contextmanager
def _open_registered_source(
    data_dir: Path, root: Path, row: sqlite3.Row,
) -> Iterator[tuple[Recording, BinaryIO]]:
    entry = _entry(row)
    reading = False
    try:
        with _checked_source(data_dir, root, row["relative_path"], row["file_version"]) as (stream, _):
            # Keep errors from the caller distinguishable from source failures.
            reading = True
            yield entry, stream
            reading = False
    except (OSError, ValueError, RuntimeError):
        if reading:
            raise
        raise RecordingUnavailable("Recording unavailable.") from None
