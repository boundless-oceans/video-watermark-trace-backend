import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vwt_api.accounts import create_account, set_account_enabled
from vwt_api.cleanup import clean_expired_media
from vwt_api.config import Settings
from vwt_api.jobs import initialize_jobs, reserve_trace_id
from vwt_api.playback import (
    PlaybackUnavailable, create_playback_session, get_playback_session, set_playback_access,
)
from vwt_api.playback_jobs import (
    claim_playback_job, enqueue_playback_job, finish_playback_job, requeue_playback_jobs,
)
from vwt_api.recordings import (
    RecordingUnavailable, initialize_recordings, list_recordings, open_playback_recording,
    register_recording, set_recording_access,
)
from vwt_api.storage import open_database
from vwt_api.worker import prepare_playback_copy, run_worker
from vwt_watermark.profile import LEGACY_PROFILE


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # Windows runners may return a noncanonical spelling of the temporary path.
        root = Path(temp.name).resolve(strict=True)
        self.data = root / "data"
        originals = root / "originals"
        originals.mkdir()
        self.originals = originals
        self.source = originals / "clip.mp4"
        self.source.write_bytes(b"recording fixture")
        self.now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.ttl = timedelta(minutes=5)
        initialize_recordings(self.data)
        self.recording = register_recording(
            self.data, originals, "clip.mp4", "CAM-1", self.now, self.now + timedelta(seconds=3),
        ).recording_id
        self.owner = create_account(self.data, "owner", ("exporter",), actor="test").account_id
        self.other = create_account(self.data, "other", ("investigator",), actor="test").account_id

    def grant(self, allowed=True):
        set_playback_access(self.data, self.recording, self.owner, allowed=allowed, actor="test")

    def create(self):
        return create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl, now=self.now)

    def test_export_grant_does_not_allow_playback(self):
        set_recording_access(self.data, self.recording, self.owner, allowed=True)
        with self.assertRaises(PlaybackUnavailable):
            self.create()

    def test_session_checks_owner_and_expiration(self):
        self.grant()
        set_playback_access(self.data, self.recording, self.other, allowed=True, actor="test")
        session = self.create()
        self.assertEqual(session.recording_id, self.recording)
        self.assertEqual(session.account_id, self.owner)
        self.assertEqual(session.expires_at, self.now + self.ttl)
        self.assertEqual(get_playback_session(self.data, session.session_id, self.owner, now=self.now), session)
        with self.assertRaises(PlaybackUnavailable):
            get_playback_session(self.data, session.session_id, self.other, now=self.now)
        with self.assertRaises(PlaybackUnavailable):
            get_playback_session(self.data, session.session_id, self.owner, now=session.expires_at)

    def test_revoking_and_regranting_never_reopens_previous_session(self):
        self.grant()
        old = self.create()
        self.grant(False)
        with self.assertRaises(PlaybackUnavailable):
            self.create()
        with self.assertRaises(PlaybackUnavailable):
            get_playback_session(self.data, old.session_id, self.owner, now=self.now)
        self.grant()
        self.grant()
        with self.assertRaises(PlaybackUnavailable):
            get_playback_session(self.data, old.session_id, self.owner, now=self.now)
        new = self.create()
        self.grant()
        self.assertEqual(get_playback_session(self.data, new.session_id, self.owner, now=self.now), new)

    def test_disabled_owner_cannot_create_or_read_session(self):
        self.grant()
        session = self.create()
        set_account_enabled(self.data, self.owner, False, actor="test")
        with self.assertRaises(PlaybackUnavailable):
            self.create()
        with self.assertRaises(PlaybackUnavailable):
            get_playback_session(self.data, session.session_id, self.owner, now=self.now)

    def test_invalid_grant_inputs_and_lifetime_are_rejected(self):
        with self.assertRaises(ValueError):
            set_playback_access(self.data, self.recording, "missing", allowed=True, actor="test")
        with self.assertRaises(ValueError):
            set_playback_access(self.data, "missing", self.owner, allowed=True, actor="test")
        self.grant()
        with self.assertRaises(ValueError):
            create_playback_session(self.data, self.recording, self.owner, ttl=timedelta(0), now=self.now)

    def test_audit_failure_rolls_back_grant_and_revocation(self):
        self.grant()
        session = self.create()
        with open_database(self.data) as db, db:
            db.execute("""
                CREATE TRIGGER reject_playback_event BEFORE INSERT ON playback_access_events
                BEGIN SELECT RAISE(ABORT, 'audit write failed'); END
            """)
        with self.assertRaises(sqlite3.Error):
            self.grant(False)
        self.assertEqual(get_playback_session(self.data, session.session_id, self.owner, now=self.now), session)
        with self.assertRaises(sqlite3.Error):
            set_playback_access(self.data, self.recording, self.other, allowed=True, actor="test")
        with self.assertRaises(PlaybackUnavailable):
            create_playback_session(self.data, self.recording, self.other, ttl=self.ttl, now=self.now)

    def open_source(self, session, account=None):
        return open_playback_recording(self.data, self.originals, session.session_id, account or self.owner)

    def test_viewing_session_opens_registered_original_without_export_grant(self):
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        self.assertEqual(list_recordings(self.data, self.owner), ())
        with self.open_source(session) as (recording, stream):
            self.assertEqual(recording.recording_id, self.recording)
            self.assertEqual(stream.read(), b"recording fixture")
        self.assertTrue(stream.closed)
        with self.assertRaises(PlaybackUnavailable), self.open_source(session, self.other):
            self.fail("Foreign session must not open an original.")
        expired = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl,
                                          now=datetime.now(timezone.utc) - 2 * self.ttl)
        with self.assertRaises(PlaybackUnavailable), self.open_source(expired):
            self.fail("Expired session must not open an original.")

    def test_revocation_during_read_invalidates_preparation(self):
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        with self.assertRaises(PlaybackUnavailable), self.open_source(session) as (_, stream):
            self.assertEqual(stream.read(), b"recording fixture")
            self.grant(False)
            self.grant()
        self.assertTrue(stream.closed)

    def test_source_change_during_read_invalidates_preparation(self):
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        with self.assertRaises(RecordingUnavailable), self.open_source(session) as (_, stream):
            self.assertEqual(stream.read(), b"recording fixture")
            self.source.write_bytes(b"modified recording fixture")
        with self.assertRaises(RecordingUnavailable), self.open_source(session):
            self.fail("Changed source must not open again.")

    def prepare_copy(self, engine):
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        settings = Settings(data_dir=self.data, recordings_root=self.originals, export_sample_min_seconds=0)
        return prepare_playback_copy(session.session_id, self.owner, "31f4e1bf", settings, engine,
                                     reserved_at="2026-12-19T17:03:04+00:00",
                                     ffmpeg="ffmpeg", ffprobe="ffprobe")

    def test_prepares_verified_copy_with_session_identifier_and_cleans_up(self):
        def embed(source, output, payload, **kwargs):
            self.assertNotEqual(source, self.source)
            self.assertEqual(source.read_bytes(), b"recording fixture")
            self.assertEqual(payload.hex(), "31f4e1bf")
            self.assertEqual(kwargs["visible_text"], "授权调阅 | 31f4e1bf\n调阅签发 2026-12-20 01:03:04 北京时间")
            self.assertTrue(kwargs["preserve_timestamps"])
            output.write_bytes(b"marked")

        engine = SimpleNamespace(embed=embed, window_seconds=2,
                                 extract=Mock(return_value={"matches": [{"trace_id": "31f4e1bf"}]}))
        with patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
            with self.prepare_copy(engine) as output:
                self.assertEqual(output.read_bytes(), b"marked")
                self.assertEqual(self.source.read_bytes(), b"recording fixture")
        self.assertFalse(output.exists())
        self.assertFalse((self.data / "artifacts").exists())

    def test_failed_readback_or_revocation_does_not_yield_or_leave_media(self):
        for revoke, ids in ((False, ["12345678"]), (False, ["31f4e1bf", "12345678"]), (True, ["31f4e1bf"])):
            with self.subTest(revoke=revoke, ids=ids):
                def embed(source, output, payload, **kwargs):
                    output.write_bytes(b"marked")
                    if revoke:
                        self.grant(False)

                matches = [{"trace_id": identifier} for identifier in ids]
                engine = SimpleNamespace(embed=embed, window_seconds=2,
                                         extract=Mock(return_value={"matches": matches}))
                error = PlaybackUnavailable if revoke else RuntimeError
                with (patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
                      self.assertRaises(error), self.prepare_copy(engine)):
                    self.fail("Unverified or revoked media must never be handed to the caller.")
                self.assertEqual(tuple((self.data / "playback").iterdir()), ())

    def test_playback_queue_reuses_reservation_across_retries_and_recovery(self):
        initialize_jobs(self.data)
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        with self.assertRaises(PlaybackUnavailable):
            enqueue_playback_job(self.data, session.session_id, self.other)
        with open_database(self.data) as db, db:
            reserve_trace_id(db, "example-export")
        with ThreadPoolExecutor(max_workers=4) as pool:
            retries = [pool.submit(enqueue_playback_job, self.data, session.session_id, self.owner)
                       for _ in range(4)]
            queued, *duplicates = [retry.result() for retry in retries]
        self.assertEqual(queued.status, "queued")
        self.assertEqual(duplicates, [queued] * 3)
        claimed = claim_playback_job(self.data)
        self.assertEqual((claimed.job_id, claimed.session_id, claimed.account_id),
                         (queued.job_id, session.session_id, self.owner))
        self.assertIsNone(claim_playback_job(self.data))
        self.assertEqual(requeue_playback_jobs(self.data), 1)
        self.assertEqual(claim_playback_job(self.data), claimed)
        with open_database(self.data) as db:
            reserved = db.execute("SELECT trace_id FROM trace_reservations ORDER BY job_id").fetchall()
        self.assertEqual(len({row["trace_id"] for row in reserved}), 2)
        self.assertIn(claimed.trace_id, {row["trace_id"] for row in reserved})

    def test_playback_queue_skips_revoked_session(self):
        initialize_jobs(self.data)
        self.grant()
        stale = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        rejected = enqueue_playback_job(self.data, stale.session_id, self.owner)
        self.grant(False)
        self.grant()
        fresh = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        accepted = enqueue_playback_job(self.data, fresh.session_id, self.owner)
        self.assertEqual(claim_playback_job(self.data).job_id, accepted.job_id)
        self.assertIsNone(claim_playback_job(self.data))
        with open_database(self.data) as db:
            row = db.execute("SELECT status, error_code FROM playback_jobs WHERE job_id = ?",
                             (rejected.job_id,)).fetchone()
        self.assertEqual(tuple(row), ("failed", "playback_unavailable"))

    def test_worker_registers_only_successfully_verified_playback(self):
        initialize_jobs(self.data)
        self.grant()
        for revoke in (False, True):
            with self.subTest(revoke=revoke):
                self.grant()
                session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
                queued = enqueue_playback_job(self.data, session.session_id, self.owner)
                extracted_id = None

                def embed(source, output, payload, **kwargs):
                    nonlocal extracted_id
                    extracted_id = payload.hex()
                    output.write_bytes(b"verified playback")

                def extract(*args, **kwargs):
                    if revoke:
                        self.grant(False)
                    return {"matches": [{"trace_id": extracted_id}]}

                engine = SimpleNamespace(embed=embed, extract=extract, window_seconds=2, embedding_device="cpu",
                                         profile_id=LEGACY_PROFILE.profile_id)
                settings = Settings(data_dir=self.data, recordings_root=self.originals,
                                    videoseal_model=self.data / "model.jit", export_sample_min_seconds=0)
                with (
                    patch("vwt_api.worker.shutil.which", return_value="media-tool"),
                    patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
                    patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
                    patch("vwt_api.worker.log_event") as log,
                ):
                    run_worker(settings, once=True)
                lifecycle = [call for call in log.call_args_list if call.args[0] in ("job_started", "job_finished")]
                self.assertEqual([call.args[0] for call in lifecycle], ["job_started", "job_finished"])
                for call in lifecycle:
                    self.assertEqual(call.kwargs["job_id"], queued.job_id)
                    self.assertEqual(call.kwargs["session_id"], session.session_id)
                self.assertEqual(lifecycle[0].kwargs["status"], "running")
                self.assertEqual(lifecycle[1].kwargs["status"], "failed" if revoke else "succeeded")
                with open_database(self.data) as db:
                    status = db.execute("SELECT status, error_code FROM playback_jobs WHERE job_id = ?",
                                        (queued.job_id,)).fetchone()
                    record = db.execute("SELECT * FROM playback_records WHERE job_id = ?",
                                        (queued.job_id,)).fetchone()
                    self.assertEqual(db.execute("SELECT count(*) FROM export_records").fetchone()[0], 0)
                output = self.data / "playback" / f"{queued.job_id}.mp4"
                if revoke:
                    self.assertEqual(tuple(status), ("failed", "playback_unavailable"))
                    self.assertIsNone(record)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(tuple(status), ("succeeded", None))
                    self.assertEqual(record["trace_id"], extracted_id)
                    self.assertEqual(record["session_id"], session.session_id)
                    self.assertEqual(record["account_id"], self.owner)
                    self.assertEqual(record["recording_id"], self.recording)
                    self.assertEqual(record["camera_id"], "CAM-1")
                    self.assertEqual(output.read_bytes(), b"verified playback")

    def test_publish_rechecks_session_after_preparation(self):
        initialize_jobs(self.data)
        self.grant()
        session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        enqueue_playback_job(self.data, session.session_id, self.owner)
        job = claim_playback_job(self.data)
        working = self.data / "playback"
        working.mkdir()
        verified = working / "prepared.mp4"
        verified.write_bytes(b"verified playback")
        self.grant(False)
        with self.assertRaises(PlaybackUnavailable):
            finish_playback_job(self.data, job, verified)
        self.assertFalse((working / f"{job.job_id}.mp4").exists())
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM playback_records").fetchone()[0], 0)

    def test_cleanup_removes_expired_playback_files_and_keeps_trace(self):
        initialize_jobs(self.data)
        self.grant()
        working = self.data / "playback"
        working.mkdir()
        completed = []
        for _ in range(2):
            session = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
            enqueue_playback_job(self.data, session.session_id, self.owner)
            job = claim_playback_job(self.data)
            prepared = working / "prepared.mp4"
            prepared.write_bytes(b"verified playback")
            finish_playback_job(self.data, job, prepared)
            completed.append(job)
        expired, active = completed
        # A stopped worker can leave the renamed file before its transaction commits.
        interrupted = create_playback_session(self.data, self.recording, self.owner, ttl=self.ttl)
        enqueue_playback_job(self.data, interrupted.session_id, self.owner)
        orphan = claim_playback_job(self.data)
        (working / f"{orphan.job_id}.mp4").write_bytes(b"not registered")
        unrelated = working / "untouched.mp4"
        unrelated.write_bytes(b"not managed")
        with open_database(self.data) as db, db:
            db.executemany("UPDATE playback_sessions SET expires_at = ? WHERE session_id = ?",
                           [("2000-01-01T00:00:00+00:00", job.session_id) for job in (expired, orphan)])
        filenames = {f"{job.job_id}.mp4" for job in (expired, orphan)}
        self.assertEqual(set(clean_expired_media(self.data, apply=False)["playback"]), filenames)
        self.assertTrue(all((working / name).is_file() for name in filenames))
        self.assertEqual(set(clean_expired_media(self.data, apply=True)["playback"]), filenames)
        self.assertEqual(clean_expired_media(self.data, apply=True)["playback"], [])
        self.assertEqual(set(path.name for path in working.iterdir()), {f"{active.job_id}.mp4", unrelated.name})
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT trace_id FROM playback_records WHERE job_id = ?",
                                        (expired.job_id,)).fetchone()["trace_id"], expired.trace_id)
            self.assertEqual(db.execute("SELECT count(*) FROM trace_reservations").fetchone()[0], 3)
