import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api.cleanup import clean_expired_media
from vwt_api.jobs import EmbedInput, ExtractInput, claim_job, finish_job, get_job, initialize_jobs, submit_job
from vwt_api.storage import open_database


class JobTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name)
        initialize_jobs(self.data_dir)

    def add_asset(self, asset_id, purpose):
        path = self.data_dir / "assets" / f"{asset_id}.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"test fixture")
        with open_database(self.data_dir) as db, db:
            db.execute("INSERT INTO assets VALUES (?, ?, 'owner', ?, ?, 'h264', '2099-01-01T00:00:00Z')",
                       (asset_id, purpose, path.name, path.stat().st_size))
        return path

    def test_concurrent_retries_share_one_reservation(self):
        self.add_asset("source", "source")
        request = EmbedInput(type="embed", asset_id="source")

        def submit(_):
            return submit_job(self.data_dir, "owner", "same-key", request).job_id

        with ThreadPoolExecutor(max_workers=4) as workers:
            ids = set(workers.map(submit, range(8)))
        self.assertEqual(len(ids), 1)
        with open_database(self.data_dir) as db:
            rows = db.execute("SELECT job_id, trace_id FROM trace_reservations").fetchall()
        self.assertEqual([row["job_id"] for row in rows], list(ids))
        self.assertRegex(rows[0]["trace_id"], r"^[0-9a-f]{8}$")

    def test_cleanup_protects_an_input_until_the_job_finishes(self):
        path = self.add_asset("sample", "sample")
        request = ExtractInput(type="extract", asset_id="sample")
        job_id = submit_job(self.data_dir, "owner", "extract-test", request).job_id
        with open_database(self.data_dir) as db, db:
            db.execute("UPDATE assets SET expires_at = '2020-01-01T00:00:00Z'")

        self.assertEqual(clean_expired_media(self.data_dir, apply=True)["assets"], [])
        job = claim_job(self.data_dir)
        self.assertEqual(job.job_id, job_id)
        self.assertEqual(get_job(self.data_dir, "owner", job_id).status, "running")
        self.assertEqual(clean_expired_media(self.data_dir, apply=True)["assets"], [])

        result = {"decode_status": "not_detected", "matches": []}
        self.assertEqual(finish_job(self.data_dir, job, result), "succeeded")
        self.assertEqual(clean_expired_media(self.data_dir, apply=False)["assets"], [path.name])
        self.assertTrue(path.is_file())
        self.assertEqual(clean_expired_media(self.data_dir, apply=True)["assets"], [path.name])
        self.assertFalse(path.exists())
        self.assertEqual(get_job(self.data_dir, "owner", job_id).result, result)
        self.assertEqual(submit_job(self.data_dir, "owner", "extract-test", request).status, "succeeded")

    def test_old_queued_exports_are_migrated_and_reserved_once(self):
        legacy = self.data_dir / "legacy"
        with open_database(legacy) as db, db:
            db.executescript("""
                CREATE TABLE jobs (job_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    type TEXT NOT NULL, asset_id TEXT NOT NULL, visible_watermark INTEGER NOT NULL,
                    status TEXT NOT NULL, submitted_at TEXT NOT NULL, UNIQUE (account_id, idempotency_key));
                INSERT INTO jobs VALUES ('old-job', 'owner', 'old-key', 'embed', 'old-asset', 0, 'queued',
                                         '2020-01-01T00:00:00Z');
            """)

        initialize_jobs(legacy)
        with open_database(legacy) as db:
            first = db.execute("SELECT trace_id FROM trace_reservations WHERE job_id = 'old-job'").fetchone()[0]
        initialize_jobs(legacy)
        with open_database(legacy) as db:
            self.assertEqual(db.execute("SELECT trace_id FROM trace_reservations").fetchall()[0][0], first)
        self.assertEqual(get_job(legacy, "owner", "old-job").status, "queued")
