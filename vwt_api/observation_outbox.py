"""Durable, single-destination queue for the optional remote USB watcher."""

import sqlite3
import threading
from contextlib import closing

from .errors import ApiError
from .terminal_audit import ObservationReport


class ObservationOutbox:
    def __init__(self, directory, base, credential_id, send, report):
        self.path = directory / "observations.sqlite3"
        self.send = send
        self.report = report
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.failure = None
        self.worker = threading.Thread(target=self._run, daemon=True)
        if self.path.is_symlink() or self.path.resolve().parent != directory:
            raise ValueError("Invalid outbox path")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS destination (base TEXT, credential_id TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                sequence INTEGER PRIMARY KEY, report_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)""")
            binding = db.execute("SELECT base, credential_id FROM destination").fetchone()
            if binding != (base, credential_id):
                if db.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                    raise ApiError(409, "outbox_destination_changed", "待发报告与当前服务器或凭证不匹配。")
                db.execute("DELETE FROM destination")
                db.execute("INSERT INTO destination VALUES (?, ?)", (base, credential_id))
        self.binding = (base, credential_id)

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
                db.execute("INSERT INTO pending(report_id, payload) VALUES (?, ?)",
                           (observation.report_id, observation.model_dump_json()))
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
        observation = ObservationReport.model_validate_json(row[1])
        if observation.report_id != row[0]:
            raise ValueError("Inconsistent queued report")
        # Network I/O must never hold a SQLite transaction or block new observations.
        self.send(observation)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check(db)
            db.execute("DELETE FROM pending WHERE report_id=?", (observation.report_id,))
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
