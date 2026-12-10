from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from vwt_api.queue_status import inspect_queue
from vwt_api.storage import open_database


class QueueStatusTests(TestCase):
    def test_empty_store_is_not_created(self):
        with TemporaryDirectory() as directory:
            data = Path(directory) / "missing"
            self.assertEqual(inspect_queue(data, limit=20), {"counts": {}, "jobs": []})
            self.assertFalse(data.exists())

    def test_snapshot_counts_all_active_jobs_and_lists_oldest_across_queues(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            with open_database(data) as db, db:
                db.execute("CREATE TABLE jobs (job_id TEXT, type TEXT, status TEXT, submitted_at TEXT)")
                db.execute("CREATE TABLE playback_jobs (job_id TEXT, session_id TEXT, status TEXT, submitted_at TEXT)")
                db.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?)", (
                    ("embed-id", "embed", "queued", "2026-12-10T10:00:02+00:00"),
                    ("extract-id", "extract", "running", "2026-12-10T10:00:03+00:00"),
                    ("completed-id", "extract", "succeeded", "2026-12-10T10:00:00+00:00"),
                ))
                db.execute("INSERT INTO playback_jobs VALUES ('playback-id', 'session-id', 'queued', ?)",
                           ("2026-12-10T10:00:01+00:00",))
            snapshot = inspect_queue(data, limit=2)
            self.assertEqual(snapshot["counts"], {
                "embed": {"queued": 1, "running": 0},
                "extract": {"queued": 0, "running": 1},
                "playback": {"queued": 1, "running": 0},
            })
            self.assertEqual([job["job_id"] for job in snapshot["jobs"]], ["playback-id", "embed-id"])
            self.assertEqual(snapshot["jobs"][0]["session_id"], "session-id")
            self.assertIsNone(snapshot["jobs"][1]["session_id"])
