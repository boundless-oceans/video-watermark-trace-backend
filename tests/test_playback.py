import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vwt_api.accounts import create_account, set_account_enabled
from vwt_api.config import Settings
from vwt_api.playback import (
    PlaybackUnavailable, create_playback_session, get_playback_session, set_playback_access,
)
from vwt_api.recordings import (
    RecordingUnavailable, initialize_recordings, list_recordings, open_playback_recording,
    register_recording, set_recording_access,
)
from vwt_api.storage import open_database
from vwt_api.worker import prepare_playback_copy


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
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
                                     ffmpeg="ffmpeg", ffprobe="ffprobe")

    def test_prepares_verified_copy_with_session_identifier_and_cleans_up(self):
        def embed(source, output, payload, **kwargs):
            self.assertNotEqual(source, self.source)
            self.assertEqual(source.read_bytes(), b"recording fixture")
            self.assertEqual(payload.hex(), "31f4e1bf")
            self.assertIn("31f4e1bf", kwargs["visible_text"])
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
        for revoke in (False, True):
            with self.subTest(revoke=revoke):
                def embed(source, output, payload, **kwargs):
                    output.write_bytes(b"marked")
                    if revoke:
                        self.grant(False)

                matches = [{"trace_id": "31f4e1bf" if revoke else "12345678"}]
                engine = SimpleNamespace(embed=embed, window_seconds=2,
                                         extract=Mock(return_value={"matches": matches}))
                error = PlaybackUnavailable if revoke else RuntimeError
                with (patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
                      self.assertRaises(error), self.prepare_copy(engine)):
                    self.fail("Unverified or revoked media must never be handed to the caller.")
                self.assertEqual(tuple((self.data / "playback").iterdir()), ())
