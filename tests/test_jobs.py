import hashlib
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from vwt_api.cleanup import clean_expired_media
from vwt_api.jobs import EmbedInput, ExtractInput, claim_job, finish_job, finish_export, get_job, initialize_jobs, submit_job, requeue_interrupted_jobs
from vwt_api.config import Settings
from vwt_api.exports import artifact_digest, export_path
from vwt_api.worker import run_worker
from vwt_api.jobs import cancel_export, update_export_progress
from vwt_api.queue_status import inspect_queue
from vwt_watermark.progress import observer, report_batch
from vwt_api.storage import open_database
from vwt_watermark.engine import VideoSealEngine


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

    def test_cancel_queued_and_refuse_terminal_and_extract(self):
        self.add_asset("source", "source")
        job = submit_job(self.data_dir, "owner", "a", EmbedInput(type="embed", asset_id="source"))
        self.assertEqual(cancel_export(self.data_dir, job.job_id), "cancelled")
        self.assertIsNone(claim_job(self.data_dir))
        self.assertEqual(get_job(self.data_dir, "owner", job.job_id).error.code, "cancelled")
        self.add_asset("sample", "sample")
        sample = submit_job(self.data_dir, "owner", "b", ExtractInput(type="extract", asset_id="sample"))
        for key in (job.job_id, sample.job_id, "unknown"):
            with self.assertRaises(ValueError):
                cancel_export(self.data_dir, key)

    def test_cancel_during_registration_and_restart(self):
        self.add_asset("source", "source")
        for restart in (False, True):
            submit_job(self.data_dir, "owner", str(restart), EmbedInput(type="embed", asset_id="source"))
            job = claim_job(self.data_dir)
            path = export_path(self.data_dir, job.job_id)
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"candidate")
            self.assertEqual(cancel_export(self.data_dir, job.job_id), "cancel_requested")
            if restart:
                self.assertEqual(requeue_interrupted_jobs(self.data_dir), 0)
            else:
                self.assertEqual(finish_export(self.data_dir, job, 24), "failed")
            self.assertFalse(path.exists())
            self.assertEqual(get_job(self.data_dir, "owner", job.job_id).error.code, "cancelled")
            with open_database(self.data_dir) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM export_records").fetchone()[0], 0)

    def test_batch_progress_and_readback_cancellation(self):
        self.add_asset("source", "source")
        key = submit_job(self.data_dir, "owner", "a", EmbedInput(type="embed", asset_id="source")).job_id

        def embed(src, dst, *args, **kwargs):
            report_batch(50, 100)
            self.assertEqual(get_job(self.data_dir, "owner", key).progress, 47)
            self.assertEqual(inspect_queue(self.data_dir, limit=1)["jobs"][0]["embed_remaining_seconds"], 10)
            dst.write_bytes(b"candidate")

        def extract(*args, **kwargs):
            self.assertIn("time_span", kwargs, "Cancellation must not trigger full readback")
            self.assertEqual(get_job(self.data_dir, "owner", key).progress, 95)
            cancel_export(self.data_dir, key)
            report_batch(0, None)
            self.fail("Cancellation must interrupt readback")

        engine = SimpleNamespace(profile_id="videoseal-repeat32-v1", embedding_device="cpu",
                                 window_seconds=2, embed=embed, extract=extract)
        with (patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
              patch("vwt_api.worker.shutil.which", side_effect=lambda p: p),
              patch("vwt_watermark.media.probe_video", return_value=SimpleNamespace(duration_seconds=50)),
              patch("vwt_api.worker.monotonic", side_effect=[0, 10, 11, 13])):
            run_worker(Settings(data_dir=self.data_dir, videoseal_model=Path("unused"),
                                export_sample_min_seconds=30), once=True)
        self.assertIsNone(observer.get())
        self.assertFalse(export_path(self.data_dir, key).exists())
        self.assertEqual(get_job(self.data_dir, "owner", key).error.code, "cancelled")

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
                INSERT INTO jobs VALUES ('old-sample', 'owner', 'sample-key', 'extract', 'sample', 0,
                                         'queued', '2020-01-01T00:00:00Z');
            """)

        initialize_jobs(legacy)
        with open_database(legacy) as db:
            first = db.execute("SELECT trace_id FROM trace_reservations WHERE job_id = 'old-job'").fetchone()[0]
        initialize_jobs(legacy)
        with open_database(legacy) as db:
            self.assertEqual(db.execute("SELECT trace_id FROM trace_reservations").fetchall()[0][0], first)
        self.assertEqual(get_job(legacy, "owner", "old-job").status, "queued")
        retry = submit_job(legacy, "owner", "sample-key", ExtractInput(type="extract", asset_id="sample"))
        self.assertEqual(retry.job_id, "old-sample")

    def test_profile_survives_retry_restart_and_verified_export_registration(self):
        self.add_asset("source", "source")
        request = EmbedInput(type="embed", asset_id="source")
        accepted = submit_job(self.data_dir, "owner", "profile-key", request)
        cached = "videoseal-repeat32-cpu-cache-experimental-v1"
        retried = submit_job(self.data_dir, "owner", "profile-key", request, embed_profile_id=cached)
        newer = submit_job(self.data_dir, "owner", "new-profile-key", request, embed_profile_id=cached)
        self.assertEqual(retried.job_id, accepted.job_id)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT watermark_profile FROM jobs WHERE job_id = ?",
                                        (newer.job_id,)).fetchone()[0], cached)
        first = claim_job(self.data_dir)
        self.assertEqual(getattr(first, "watermark_profile", None), "videoseal-repeat32-v1")
        update_export_progress(self.data_dir, first.job_id, 50, 7)
        self.assertEqual(requeue_interrupted_jobs(self.data_dir), 1)
        self.assertIsNone(get_job(self.data_dir, "owner", first.job_id).progress)
        initialize_jobs(self.data_dir)
        resumed = claim_job(self.data_dir)
        self.assertEqual(resumed.watermark_profile, first.watermark_profile)
        output = export_path(self.data_dir, resumed.job_id)
        output.parent.mkdir()
        content = bytes(1024 * 1024) + b"verified export fixture"
        output.write_bytes(content)
        self.assertEqual(finish_export(self.data_dir, resumed, 24), "succeeded")
        initialize_jobs(self.data_dir)
        with open_database(self.data_dir) as db:
            row = db.execute("SELECT * FROM export_records WHERE job_id = ?",
                             (resumed.job_id,)).fetchone()
        self.assertEqual(row["watermark_profile"], "videoseal-repeat32-v1")
        self.assertEqual(row["trace_id"], resumed.trace_id)
        self.assertEqual(row["artifact_size_bytes"], len(content))
        self.assertEqual(row["artifact_sha256"], hashlib.sha256(content).hexdigest())

    def test_changed_artifact_is_not_registered(self):
        self.add_asset("source", "source")
        submit_job(self.data_dir, "owner", "changed", EmbedInput(type="embed", asset_id="source"))
        job = claim_job(self.data_dir)
        path = export_path(self.data_dir, job.job_id)
        path.parent.mkdir()
        path.write_bytes(b"verified")
        previous = artifact_digest(path)
        path.write_bytes(b"changed content")
        with patch("vwt_api.jobs.artifact_digest", return_value=previous), self.assertRaises(OSError):
            finish_export(self.data_dir, job, 24)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM export_records").fetchone()[0], 0)

    def test_digest_failure_cleans_up_without_publishing(self):
        self.add_asset("source", "source")
        accepted = submit_job(self.data_dir, "owner", "unreadable", EmbedInput(type="embed", asset_id="source"))
        path = export_path(self.data_dir, accepted.job_id)
        path.parent.mkdir()
        path.write_bytes(b"verified")
        engine = SimpleNamespace(profile_id="videoseal-repeat32-v1", embedding_device="cpu")
        with (patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
              patch("vwt_api.worker.shutil.which", side_effect=lambda p: p),
              patch("vwt_api.worker.log_event"),
              patch("vwt_api.worker.prepare_export", return_value=None),
              patch("vwt_api.jobs.artifact_digest", side_effect=PermissionError)):
            run_worker(Settings(data_dir=self.data_dir, videoseal_model=Path("unused")), once=True)
        self.assertEqual(get_job(self.data_dir, "owner", accepted.job_id).status, "failed")
        self.assertFalse(path.exists())
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM export_records").fetchone()[0], 0)

    def test_new_embed_rejects_unknown_profile_without_overwriting_existing_retry(self):
        self.add_asset('source', 'source')
        request = EmbedInput(type='embed', asset_id='source')
        original = submit_job(self.data_dir, 'owner', 'existing', request)
        self.assertEqual(submit_job(self.data_dir, 'owner', 'existing', request,
                                    embed_profile_id='unknown').job_id, original.job_id)
        for profile in ('unknown', 'videoseal-repeat64-experimental-v1'):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                submit_job(self.data_dir, 'owner', profile, request, embed_profile_id=profile)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)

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
            row = db.execute("SELECT trace_id, artifact_size_bytes, artifact_sha256 FROM export_records").fetchone()
            self.assertEqual(tuple(row), ("12345678", None, None))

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

    def test_worker_routes_mixed_profiles_and_cleans_failed_cache_exports(self):
        self.add_asset('source', 'source')
        self.add_asset('sample', 'sample')
        legacy = 'videoseal-repeat32-v1'
        cached = 'videoseal-repeat32-cpu-cache-experimental-v1'
        cases = [('old-one', legacy), ('cache-interrupted', cached), ('cache-one', cached),
                 ('old-two', legacy), ('cache-unreadable', cached), ('cache-two', cached),
                 ('unknown', 'future-format'), ('payload64', 'videoseal-repeat64-experimental-v1')]
        jobs, profiles, identifiers = {}, {}, {}
        for index, (name, profile) in enumerate(cases):
            job_id = submit_job(self.data_dir, 'owner', name, EmbedInput(type='embed', asset_id='source')).job_id
            jobs[name], profiles[job_id] = job_id, profile
            # Fixture for persisted profiles accepted by a future submission policy.
            with open_database(self.data_dir) as db, db:
                db.execute('UPDATE jobs SET watermark_profile = ?, submitted_at = ? WHERE job_id = ?',
                           (profile, f'2026-12-01T00:00:{index:02d}+00:00', job_id))
                identifiers[name] = db.execute('SELECT trace_id FROM trace_reservations WHERE job_id = ?',
                                              (job_id,)).fetchone()[0]
        investigation = submit_job(self.data_dir, 'owner', 'investigate',
                                   ExtractInput(type='extract', asset_id='sample')).job_id
        profiles[investigation] = legacy
        cpu, gpu = object(), object()
        engine = VideoSealEngine(cpu, gpu, ffmpeg_threads=4, ffmpeg_filter_threads=1)
        caches, attempts = [], []
        test = self

        class Cache:
            def __init__(self, model):
                test.assertIs(model, cpu)
                self.used = False
                caches.append(self)

        def embed(source, output, identifier, model, *, use_cuda, **options):
            self.assertEqual((options['ffmpeg_threads'], options['ffmpeg_filter_threads']), (4, 1))
            self.assertFalse(output.exists())
            is_cached = isinstance(model, Cache)
            if is_cached:
                self.assertFalse(model.used, 'Previous video cache leaked into a new task')
                model.used = True
                self.assertFalse(use_cuda)
            else:
                self.assertIs(model, gpu)
                self.assertTrue(use_cuda)
            attempts.append((output.stem, cached if is_cached else legacy))
            output.write_bytes(identifier)
            if identifier.hex() == identifiers['cache-interrupted']:
                raise RuntimeError('Interrupted after writing a partial cached export')

        def extract(source, model, **options):
            self.assertIs(model, cpu)
            if source.stem == jobs['cache-unreadable'] or source.parent.name == 'assets':
                return {'decode_status': 'not_detected', 'matches': []}
            return {'decode_status': 'candidate_found', 'matches': [
                {'trace_id': source.read_bytes().hex(), 'start_ms': None, 'end_ms': None},
            ]}

        with (
            patch.dict(sys.modules, {
                'vwt_watermark.cached_repeat': SimpleNamespace(CachedRepeatEmbedder=Cache),
                'vwt_watermark.embed': SimpleNamespace(embed_video_with_model=embed),
                'vwt_watermark.extract': SimpleNamespace(extract_video_with_model=extract, WINDOW_SECONDS=2),
                'vwt_watermark.videoseal': SimpleNamespace(CudaEmbeddingError=type('CudaFailure', (RuntimeError,), {})),
            }),
            patch('vwt_api.worker.load_videoseal_engine', return_value=engine) as load,
            patch('vwt_api.worker.shutil.which', side_effect=lambda value: value),
            patch('vwt_api.worker.sleep', side_effect=KeyboardInterrupt),
            patch('vwt_api.worker.log_event') as events,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_worker(Settings(data_dir=self.data_dir, videoseal_model=Path('unused'),
                                    export_sample_min_seconds=0, ffmpeg_threads=4, ffmpeg_filter_threads=1), once=False)
        self.assertEqual(load.call_count, 1)
        self.assertEqual(attempts, [(jobs[name], profile) for name, profile in cases[:6]])
        self.assertEqual(len(caches), 4)
        for name in ('old-one', 'cache-one', 'old-two', 'cache-two'):
            self.assertEqual(get_job(self.data_dir, 'owner', jobs[name]).status, 'succeeded')
            self.assertEqual(export_path(self.data_dir, jobs[name]).read_bytes().hex(), identifiers[name])
        for name, code in [('cache-interrupted', 'processing_failed'),
                           ('cache-unreadable', 'watermark_verification_failed'),
                           ('unknown', 'watermark_profile_unavailable'), ('payload64', 'watermark_profile_unavailable')]:
            self.assertEqual(get_job(self.data_dir, 'owner', jobs[name]).error.code, code)
            self.assertFalse(export_path(self.data_dir, jobs[name]).exists())
        self.assertEqual(get_job(self.data_dir, 'owner', investigation).result['matches'], [])
        with open_database(self.data_dir) as db:
            records = {row['job_id']: row['watermark_profile']
                       for row in db.execute('SELECT job_id, watermark_profile FROM export_records')}
        self.assertEqual(records, {jobs[name]: profile for name, profile in cases
                                   if name in ('old-one', 'cache-one', 'old-two', 'cache-two')})
        for event in events.call_args_list:
            if event.args[0] in ('job_started', 'job_finished'):
                self.assertEqual(event.kwargs.get('watermark_profile'), profiles[event.kwargs['job_id']])
        embeddings = [event.kwargs for event in events.call_args_list if event.args[0] == 'embedding_started']
        self.assertEqual([(event['job_id'], event['embedding_device']) for event in embeddings],
                         [(jobs[name], 'cpu' if profile == cached else 'cuda') for name, profile in cases[:6]])
