import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api.accounts import create_account, set_account_enabled
from vwt_api.playback import (
    PlaybackUnavailable, create_playback_session, get_playback_session, set_playback_access,
)
from vwt_api.recordings import initialize_recordings, register_recording, set_recording_access
from vwt_api.storage import open_database


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        originals = root / "originals"
        originals.mkdir()
        (originals / "clip.mp4").write_bytes(b"recording fixture")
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
