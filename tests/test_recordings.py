import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api import accounts, recordings


START = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)
END = START + timedelta(minutes=1)


class RecordingTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.data = self.base / "data"
        self.root = self.base / "recordings"
        self.root.mkdir()
        self.original = self.root / "原片.mp4"
        self.original.write_bytes(b"sealed fixture")
        recordings.initialize_recordings(self.data)
        self.first = self.create_account("甲")
        self.second = self.create_account("乙")

    def create_account(self, name, role="exporter"):
        return accounts.create_account(self.data, name, (role,), actor="admin").account_id

    def register(self, path="原片.mp4", camera="机位一", start=START, end=END):
        return recordings.register_recording(self.data, self.root, path, camera, start, end)

    def grant(self, entry, account_id):
        recordings.set_recording_access(self.data, entry.recording_id, account_id, allowed=True)

    def list_for(self, account_id):
        return recordings.list_recordings(self.data, account_id)

    def open_for(self, entry, account_id):
        return recordings.open_recording(self.data, self.root, entry.recording_id, account_id)

    def test_catalog_is_account_scoped_and_original_is_unchanged(self):
        before = self.original.stat()
        entry = self.register(start=START.astimezone(timezone(timedelta(hours=8))))
        self.assertEqual(entry.starts_at, START)
        self.assertEqual(self.list_for(self.first), ())
        self.grant(entry, self.first)
        self.grant(entry, self.first)
        recordings.initialize_recordings(self.data)
        self.assertEqual(self.list_for(self.first), (entry,))
        self.assertNotIn(self.original.name, repr(entry))
        self.assertEqual(self.list_for(self.second), ())
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(entry, self.second):
            self.fail("foreign account gained access")
        with self.open_for(entry, self.first) as (opened, stream):
            self.assertEqual(opened, entry)
            self.assertEqual(stream.read(), b"sealed fixture")
            self.assertFalse(stream.writable())
        self.assertEqual(self.original.read_bytes(), b"sealed fixture")
        self.assertEqual(self.original.stat().st_mtime_ns, before.st_mtime_ns)

    def test_account_state_and_acl_are_checked_on_each_read(self):
        entry = self.register()
        self.grant(entry, self.first)
        accounts.set_account_enabled(self.data, self.first, False, actor="admin")
        self.assertEqual(self.list_for(self.first), ())
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(entry, self.first):
            self.fail("disabled account gained access")
        accounts.set_account_enabled(self.data, self.first, True, actor="admin")
        accounts.set_account_roles(self.data, self.first, ("investigator",), actor="admin")
        self.assertEqual(self.list_for(self.first), ())
        accounts.set_account_roles(self.data, self.first, ("exporter",), actor="admin")
        recordings.set_recording_access(self.data, entry.recording_id, self.first, allowed=False)
        self.assertEqual(self.list_for(self.first), ())
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(entry, self.first):
            self.fail("revoked account gained access")

    def test_invalid_metadata_and_paths_do_not_register(self):
        (self.base / "outside.mp4").write_bytes(b"outside")
        for path in ("../outside.mp4", str(self.original), ".", "missing.mp4", "C:foo.mp4",
                     "sub/../原片.mp4", "原片.mp4:stream"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.register(path=path)
        for camera, start, end in (("", START, END), ("a\nb", START, END),
                                   ("ok", START, START), ("ok", END, START),
                                   ("ok", START.replace(tzinfo=None), END)):
            with self.subTest(camera=camera), self.assertRaises(ValueError):
                self.register(camera=camera, start=start, end=end)
        (self.root / "directory.mp4").mkdir()
        with self.assertRaises(ValueError):
            self.register(path="directory.mp4")
        with self.assertRaises(ValueError):
            recordings.register_recording(self.data, self.base, "recordings/原片.mp4", "C1", START, END)

    def test_replaced_or_modified_source_requires_new_registration(self):
        entry = self.register()
        self.grant(entry, self.first)
        replacement = self.root / "replacement.mp4"
        replacement.write_bytes(b"sealed fixture")
        os.replace(replacement, self.original)
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(entry, self.first):
            self.fail("replacement gained access")
        current = self.register()
        self.grant(current, self.first)
        self.original.write_bytes(b"modified fixture")
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(current, self.first):
            self.fail("modified source gained access")

    def test_source_modification_during_read_invalidates_snapshot(self):
        entry = self.register()
        self.grant(entry, self.first)
        with self.assertRaises(recordings.RecordingUnavailable):
            with self.open_for(entry, self.first) as (_, stream):
                self.assertEqual(stream.read(), b"sealed fixture")
                with self.original.open("ab") as writer:
                    writer.write(b" more")

    def test_symlink_within_root_is_rejected(self):
        alias = self.root / "alias.mp4"
        try:
            alias.symlink_to(self.original)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        with self.assertRaises(ValueError):
            self.register(path=alias.name)

    def test_unknown_account_cannot_receive_permission(self):
        with self.assertRaises(ValueError):
            self.grant(self.register(), "0" * 32)

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_junction_after_registration_cannot_redirect_reads(self):
        import _winapi

        subdir = self.root / "subdir"
        subdir.mkdir()
        (subdir / "fixture.mp4").write_bytes(b"junction fixture")
        entry = self.register(path="subdir/fixture.mp4")
        self.grant(entry, self.first)

        outside = self.base / "moved"
        subdir.rename(outside)
        _winapi.CreateJunction(str(outside), str(subdir))
        self.addCleanup(subdir.rmdir)
        with self.assertRaises(ValueError):
            self.register(path="subdir/fixture.mp4")
        with self.assertRaises(recordings.RecordingUnavailable), self.open_for(entry, self.first):
            self.fail("junction redirected a source read")

    def test_caller_storage_error_is_not_reported_as_missing_recording(self):
        entry = self.register()
        self.grant(entry, self.first)
        with self.assertRaisesRegex(OSError, "staging failed"), self.open_for(entry, self.first):
            raise OSError("staging failed")
