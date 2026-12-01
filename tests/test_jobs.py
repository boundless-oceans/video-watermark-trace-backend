import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from vwt_api.cleanup import clean_expired_media
from vwt_api.jobs import EmbedInput, ExtractInput, claim_job, finish_job, finish_export, get_job, initialize_jobs, submit_job, requeue_interrupted_jobs
from vwt_api.config import Settings
from vwt_api.exports import export_path
from vwt_api.worker import run_worker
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

    def test_profile_survives_retry_restart_and_verified_export_registration(self):
        self.add_asset("source", "source")
        request = EmbedInput(type="embed", asset_id="source")
        accepted = submit_job(self.data_dir, "owner", "profile-key", request)
        with patch("vwt_api.jobs.CURRENT_PROFILE_ID", "future-format", create=True):
            retried = submit_job(self.data_dir, "owner", "profile-key", request)
            newer = submit_job(self.data_dir, "owner", "new-profile-key", request)
        self.assertEqual(retried.job_id, accepted.job_id)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT watermark_profile FROM jobs WHERE job_id = ?",
                                        (newer.job_id,)).fetchone()[0], "future-format")
        first = claim_job(self.data_dir)
        self.assertEqual(getattr(first, "watermark_profile", None), "videoseal-repeat32-v1")
        self.assertEqual(requeue_interrupted_jobs(self.data_dir), 1)
        initialize_jobs(self.data_dir)
        resumed = claim_job(self.data_dir)
        self.assertEqual(resumed.watermark_profile, first.watermark_profile)
        output = export_path(self.data_dir, resumed.job_id)
        output.parent.mkdir()
        output.write_bytes(b"verified export fixture")
        self.assertEqual(finish_export(self.data_dir, resumed, 24), "succeeded")
        with open_database(self.data_dir) as db:
            row = db.execute("SELECT watermark_profile FROM export_records WHERE job_id = ?",
                             (resumed.job_id,)).fetchone()
        self.assertEqual(row[0], "videoseal-repeat32-v1")

    def test_legacy_job_and_export_profiles_are_backfilled_without_overwriting_new_values(self):
        legacy = self.data_dir / "legacy-profile"
        with open_database(legacy) as db, db:
            db.executescript("""
                CREATE TABLE jobs (job_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    type TEXT NOT NULL, asset_id TEXT NOT NULL, visible_watermark INTEGER NOT NULL,
                    status TEXT NOT NULL, submitted_at TEXT NOT NULL, UNIQUE(account_id,idempotency_key));
                INSERT INTO jobs VALUES ('old', 'owner', 'key', 'embed', 'asset', 0, 'succeeded', '2020');
                CREATE TABLE export_records (job_id TEXT PRIMARY KEY, artifact_id TEXT, trace_id TEXT,
                    asset_id TEXT, account_id TEXT, permissions_json TEXT, issued_at TEXT,
                    artifact_ready_at TEXT, artifact_expires_at TEXT);
                INSERT INTO export_records VALUES ('old','artifact','12345678','asset','owner','[]','2020','2020','2099');
            """)
        initialize_jobs(legacy)
        with open_database(legacy) as db, db:
            self.assertEqual(db.execute("SELECT watermark_profile FROM jobs").fetchone()[0], "videoseal-repeat32-v1")
            self.assertEqual(db.execute("SELECT watermark_profile FROM export_records").fetchone()[0], "videoseal-repeat32-v1")
            db.execute("UPDATE jobs SET watermark_profile = 'future-format'")
            db.execute("UPDATE export_records SET watermark_profile = 'future-format'")
        initialize_jobs(legacy)
        with open_database(legacy) as db:
            self.assertEqual(db.execute("SELECT watermark_profile FROM jobs").fetchone()[0], "future-format")
            self.assertEqual(db.execute("SELECT watermark_profile FROM export_records").fetchone()[0], "future-format")

    def test_worker_rejects_an_unavailable_profile_before_touching_media(self):
        self.add_asset("source", "source")
        accepted = submit_job(self.data_dir, "owner", "unsupported", EmbedInput(type="embed", asset_id="source"))
        with open_database(self.data_dir) as db, db:
            db.execute("UPDATE jobs SET watermark_profile = 'future-format'")
        engine = SimpleNamespace(profile_id="videoseal-repeat32-v1", embedding_device="cpu")
        with (patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
              patch("vwt_api.worker.shutil.which", side_effect=lambda p: p),
              patch("vwt_api.worker.log_event")):
            run_worker(Settings(data_dir=self.data_dir, videoseal_model=Path("unused")), once=True)
        result = get_job(self.data_dir, "owner", accepted.job_id)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error.code, "watermark_profile_unavailable")
        self.assertFalse(export_path(self.data_dir, accepted.job_id).exists())
