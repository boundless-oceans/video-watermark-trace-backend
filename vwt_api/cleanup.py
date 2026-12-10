"""Preview or remove expired files registered in the backend's media store."""

import argparse
import json
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Literal

from .config import load_settings
from .package_issuance import PACKAGE_FILENAME

MediaKind = Literal["assets", "artifacts", "playback", "packages"]


def expired_files(db: sqlite3.Connection, now: datetime) -> Iterator[tuple[MediaKind, str]]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "assets" in tables:
        sql = "SELECT filename, expires_at FROM assets"
        if "jobs" in tables:
            sql += " WHERE asset_id NOT IN (SELECT asset_id FROM jobs WHERE status IN ('queued', 'running'))"
        for filename, expires_at in db.execute(sql):
            if datetime.fromisoformat(expires_at.replace("Z", "+00:00")) <= now:
                yield "assets", filename

    if "export_records" in tables:
        for job_id, expires_at in db.execute("SELECT job_id, artifact_expires_at FROM export_records"):
            if datetime.fromisoformat(expires_at.replace("Z", "+00:00")) <= now:
                yield "artifacts", f"{job_id}.mp4"

    if {"playback_jobs", "playback_sessions"} <= tables:
        # Include files renamed by an interrupted worker before its registration committed.
        for job_id, expires_at in db.execute(
            """SELECT j.job_id, s.expires_at FROM playback_jobs AS j
               JOIN playback_sessions AS s ON s.session_id = j.session_id
               ORDER BY j.job_id"""
        ):
            if datetime.fromisoformat(expires_at) <= now:
                yield "playback", f"{job_id}.mp4"

    if "package_issues" in tables:
        columns = {row[1] for row in db.execute("PRAGMA table_info(package_issues)")}
        if {"ready_at", "filename"} <= columns:
            for filename, expires_at in db.execute(
                """SELECT filename, expires_at FROM package_issues
                   WHERE ready_at IS NOT NULL AND filename IS NOT NULL ORDER BY filename"""
            ):
                if datetime.fromisoformat(expires_at) <= now:
                    yield "packages", filename


def clean_expired_media(data_dir: Path, *, apply: bool) -> dict[str, str | list[str]]:
    data_dir = data_dir.resolve()
    database = data_dir / "assets.sqlite3"
    files: dict[MediaKind, list[str]] = {"assets": [], "artifacts": [], "playback": [], "packages": []}
    failed: list[str] = []
    if database.is_file():
        # Open the existing database without creating or migrating it during maintenance.
        uri = f"{database.as_uri()}?mode={'rw' if apply else 'ro'}"
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            # Use the same write lock as job submission and claiming while checking and removing files.
            db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            candidates = list(expired_files(db, datetime.now(timezone.utc)))
            for kind, filename in candidates:
                directory = data_dir / kind
                if PureWindowsPath(filename).name != filename or filename in {"", ".", ".."} or ":" in filename:
                    failed.append(f"{kind}/<invalid path>")
                    continue
                if kind == "packages" and not PACKAGE_FILENAME.fullmatch(filename):
                    failed.append("packages/<invalid path>")
                    continue
                path = directory / filename
                try:
                    if directory.resolve() != directory:
                        failed.append(f"{kind}/{filename}")
                        continue
                    info = path.lstat()
                    is_package_reparse_point = kind == "packages" and (
                        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    )
                    if not stat.S_ISREG(info.st_mode) or is_package_reparse_point:
                        failed.append(f"{kind}/{filename}")
                        continue
                    if apply:
                        path.unlink()
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError):
                    failed.append(f"{kind}/{filename}")
                    continue
                files[kind].append(filename)
    return {"mode": "apply" if apply else "preview", **files, "failed": failed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="remove expired files instead of previewing them")
    args = parser.parse_args()
    try:
        result = clean_expired_media(load_settings().data_dir, apply=args.apply)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"vwt-cleanup: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return int(bool(result["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
