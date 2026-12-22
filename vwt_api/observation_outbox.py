"""Durable, single-destination queue for the optional remote USB watcher."""

import argparse
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from .config import DEFAULT_OUTBOX_MAX_REPORTS
from .errors import ApiError
from .terminal_audit import ObservationReport


def pending_status(directory: Path) -> dict:
    """Read one consistent snapshot without starting a sender or changing the binding."""
    root = directory.resolve(strict=True)
    path = root / "observations.sqlite3"
    if path.is_symlink() or path.resolve(strict=True).parent != root or not path.is_file():
        raise ValueError("Invalid outbox path")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db, db:
        db.execute("BEGIN")
        count = db.execute("SELECT count(*) FROM pending").fetchone()[0]
        first = db.execute("SELECT report_id, payload FROM pending ORDER BY sequence LIMIT 1").fetchone()
    observed = None
    if first:
        observed = _decode_pending(first).observed_at.isoformat()
    return {"status": "pending" if count else "empty", "pending_count": count,
            "first_observed_at": observed}


def _decode_pending(row):
    observation = ObservationReport.model_validate_json(row[1])
    if observation.report_id != row[0]:
        raise ValueError("Inconsistent queued report")
    return observation


class ObservationOutbox:
    def __init__(self, directory, base, credential_id, send, report, *, max_reports=DEFAULT_OUTBOX_MAX_REPORTS,
                 verify_previous=None):
        if type(max_reports) is not int or max_reports <= 0:
            raise ValueError("Expected a positive report limit")
        self.max_reports = max_reports
        self._full = threading.Event()
        self.path = directory / "observations.sqlite3"
        self.send = send
        self.report = report
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.failure = None
        self.worker = threading.Thread(target=self._run, daemon=True)
        if self.path.is_symlink() or self.path.resolve().parent != directory:
            raise ValueError("Invalid outbox path")
        self.binding = (base, credential_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS destination (base TEXT, credential_id TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                sequence INTEGER PRIMARY KEY, report_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)""")
            binding = db.execute("SELECT base, credential_id FROM destination").fetchone()
            if binding != self.binding:
                if db.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                    if not binding or binding[0] != base or verify_previous is None:
                        raise ApiError(409, "outbox_destination_changed", "待发报告与当前服务器或凭证不匹配。")
                    # Release SQLite while waiting for the server, then recheck before switching.
                    db.commit()
                    if verify_previous(binding[1]) is not True:
                        raise ApiError(403, "outbox_binding_denied", "无法确认原终端身份。")
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT base, credential_id FROM destination").fetchone() != binding:
                        raise ApiError(409, "outbox_destination_changed", "核对期间队列绑定已变化。")
                db.execute("DELETE FROM destination")
                db.execute("INSERT INTO destination VALUES (?, ?)", (base, credential_id))
            if self._count(db) >= self.max_reports:
                self._full.set()

    @staticmethod
    def _count(db):
        return db.execute("SELECT count(*) FROM pending").fetchone()[0]

    @property
    def full(self):
        return self._full.is_set()

    def _connect(self):
        return closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True))

    def _check(self, db):
        if db.execute("SELECT base, credential_id FROM destination").fetchone() != self.binding:
            raise ApiError(409, "outbox_destination_changed", "队列绑定已变化。")

    def enqueue(self, observation):
        try:
            with self._connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._check(db)
                # Capacity check and insertion share the write lock, including after restart.
                count = self._count(db)
                if count >= self.max_reports:
                    raise ApiError(503, "outbox_full", "待发队列已满。")
                db.execute("INSERT INTO pending(report_id, payload) VALUES (?, ?)",
                           (observation.report_id, observation.model_dump_json()))
                if count + 1 >= self.max_reports:
                    self._full.set()
        except sqlite3.Error:
            raise ApiError(503, "outbox_write_failed", "无法保存待发报告。") from None
        self.wake.set()

    def _deliver_one(self):
        with self._connect() as db, db:
            db.execute("BEGIN")
            self._check(db)
            row = db.execute("SELECT report_id, payload FROM pending ORDER BY sequence LIMIT 1").fetchone()
        if not row:
            return False
        observation = _decode_pending(row)
        # Network I/O must never hold a SQLite transaction or block new observations.
        self.send(observation)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(db)
            db.execute("DELETE FROM pending WHERE report_id=?", (observation.report_id,))
            if self.full and self._count(db) < self.max_reports:
                self._full.clear()
        self.report(event="observation_accepted", report_id=observation.report_id)
        return True

    def _run(self):
        delay = 2
        try:
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    if not self._deliver_one():
                        self.wake.wait()
                    delay = 2
                except ApiError as error:
                    if error.code != "delivery_unconfirmed":
                        raise
                    self.report(event="observation_deferred", retry_seconds=delay)
                    self.stop.wait(delay)
                    delay = min(60, delay * 2)
        except ApiError as error:
            self.failure = error.code
        except (OSError, sqlite3.Error, ValueError):
            self.failure = "outbox_unavailable"

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.wake.set()
        self.worker.join(timeout=1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inspect a local USB audit outbox without sending reports.")
    parser.add_argument("--status", required=True, type=Path, metavar="DIRECTORY")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(pending_status(args.status)))
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        print(json.dumps({"status": "outbox_unavailable"}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
