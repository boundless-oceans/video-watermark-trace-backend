import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, nvr, recordings


class NvrTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.data = base / "data"
        self.root = base / "library"
        self.root.mkdir()
        self.manifest = base / "device" / "catalog.json"
        self.manifest.parent.mkdir()
        (self.manifest.parent / "one.mp4").write_bytes(b"fixture")
        self.row = dict(channel="NVR-A/01", start="2026-01-01T08:00:00+08:00",
                        end="2026-01-01T08:01:00+08:00", file="one.mp4")
        self.device = self.catalog(self.row)
        self.query = nvr._segment("NVR-A/01", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")
        recordings.initialize_recordings(self.data)

    def catalog(self, *rows):
        self.manifest.write_text(json.dumps(rows), encoding="utf-8")
        return nvr.FixtureRecorder(self.data, self.manifest)

    def ingest(self, device):
        return nvr.import_segment(device, self.query, self.data, self.root)

    def test_search_half_open_by_channel_and_refuse_partial_import(self):
        second = self.row | dict(start=self.row["end"], end="2026-01-01T08:02:00+08:00")
        device = self.catalog(second, self.row, self.row | dict(channel="NVR-A/02"))
        self.assertEqual(device.search(self.query), [self.query])
        partial = nvr._segment("NVR-A/01", "2026-01-01T00:00:30Z", "2026-01-01T00:01:10Z")
        self.assertEqual([s.start.minute for s in device.search(partial)], [0, 1])
        with self.assertRaises(ValueError):
            nvr.import_segment(device, partial, self.data, self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_import_requires_separate_authorization(self):
        entry = self.ingest(self.device)
        owner = accounts.create_account(self.data, "test", ("exporter",), actor="test").account_id
        self.assertEqual(recordings.list_recordings(self.data, owner), ())
        recordings.set_recording_access(self.data, entry.recording_id, owner, allowed=True)
        self.assertEqual(recordings.list_playback_recordings(self.data, owner), ())
        with recordings.open_recording(self.data, self.root, entry.recording_id, owner) as (record, stream):
            self.assertEqual(record.starts_at, self.query.start)
            self.assertEqual(stream.read(), b"fixture")

    def test_duplicate_naive_and_invalid_interval(self):
        with self.assertRaises(ValueError):
            self.catalog(self.row, self.row)
        for start in ("2026-01-01T08:00:00", self.row["end"]):
            with self.assertRaises(ValueError):
                self.catalog(self.row | dict(start=start))

    def test_escape_truncation_and_failed_registration_leave_no_copy(self):
        (self.manifest.parent.parent / "outside.mp4").write_bytes(b"outside")
        with self.assertRaises(ValueError):
            self.ingest(self.catalog(self.row | dict(file="../outside.mp4")))
        with patch.object(self.device, "download", return_value=7), self.assertRaises(ValueError):
            self.ingest(self.device)
        with patch.object(recordings, "register_recording", side_effect=OSError), self.assertRaises(OSError):
            self.ingest(self.device)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual((self.manifest.parent / "one.mp4").read_bytes(), b"fixture")

