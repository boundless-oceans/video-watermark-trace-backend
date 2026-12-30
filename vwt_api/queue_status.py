"""Inspect pending and running backend jobs using the local database."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .config import load_settings

ACTIVE_QUERIES = {
    "jobs": """SELECT job_id, type, status, submitted_at, NULL AS session_id
               FROM jobs WHERE status IN ('queued', 'running')""",
    "playback_jobs": """SELECT job_id, 'playback' AS type, status, submitted_at, session_id
                        FROM playback_jobs WHERE status IN ('queued', 'running')""",
}


def inspect_queue(data_dir: Path, *, limit: int) -> dict:
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    result = {"counts": {}, "jobs": []}
    database = data_dir.resolve() / "assets.sqlite3"
    if not database.is_file():
        return result

    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        active_sql = " UNION ALL ".join(sql for table, sql in ACTIVE_QUERIES.items() if table in tables)
        if not active_sql:
            return result
        counts = result["counts"]
        for row in db.execute(f"""SELECT type, status, COUNT(*) AS total
                                 FROM ({active_sql}) GROUP BY type, status ORDER BY type"""):
            counts.setdefault(row["type"], {"queued": 0, "running": 0})[row["status"]] = row["total"]
        result["jobs"] = [dict(row) for row in db.execute(
            f"SELECT * FROM ({active_sql}) ORDER BY submitted_at, job_id LIMIT ?", (limit,)
        )]
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        if {"progress", "embed_remaining_seconds", "cancel_requested"} <= columns:
            for job in result["jobs"]:
                if job["type"] == "embed":
                    details = db.execute("SELECT progress, embed_remaining_seconds, cancel_requested "
                                         "FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()
                    job.update(details)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20, help="maximum number of jobs to list (1–200)")
    parser.add_argument("--cancel-export", metavar="JOB_ID", help="取消指定的排队或运行中导出任务")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 200:
        parser.error("--limit must be between 1 and 200")
    try:
        data_dir = load_settings().data_dir
        if args.cancel_export is not None:
            from .jobs import cancel_export
            snapshot = {"job_id": args.cancel_export, "status": cancel_export(data_dir, args.cancel_export)}
        else:
            snapshot = inspect_queue(data_dir, limit=args.limit)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"vwt-queue-status: {error}", file=sys.stderr)
        return 1
    print(json.dumps(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
