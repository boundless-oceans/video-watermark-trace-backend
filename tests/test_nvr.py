import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, nvr, recordings
from vwt_api.storage import open_database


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

    def test_parallel_repeat_keeps_one_file_and_registration(self):
        def ingest():
            try:
                return nvr.import_segment(self.device, self.query, self.data, self.root, origin="https://a/"), False
            except recordings.AlreadyImported as previous:
                return previous.recording, True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: ingest(), range(2)))
        self.assertEqual(results[0][0], results[1][0])
        self.assertCountEqual([reused for _, reused in results], [True, False])
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_legacy_slashless_device_key_reuses_original(self):
        entry = nvr.import_segment(self.device, self.query, self.data, self.root, origin="https://a")
        fields = ["https://a", self.query.channel, entry.camera_id, entry.starts_at.isoformat(),
                  entry.ends_at.isoformat(), hashlib.sha256(b"fixture").hexdigest()]
        legacy = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        with open_database(self.data) as db, db:
            db.execute("UPDATE nvr_imports SET import_key=? WHERE recording_id=?", (legacy, entry.recording_id))
        with self.assertRaises(recordings.AlreadyImported) as duplicate:
            nvr.import_segment(self.device, self.query, self.data, self.root, origin="https://a/")
        self.assertEqual(duplicate.exception.recording, entry)
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_source_time_camera_and_content_are_independent(self):
        def ingest(origin="https://a/", query=self.query, camera="LAB"):
            self.device.files[query] = "one.mp4"
            return nvr.import_segment(self.device, query, self.data, self.root, origin=origin, camera_id=camera)

        first = ingest()
        utc = nvr._segment(self.query.channel, "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")
        with self.assertRaises(recordings.AlreadyImported) as repeat:
            ingest(query=utc)
        self.assertEqual(repeat.exception.recording, first)
        entries = [first, ingest(origin="https://b/"), ingest(camera="OTHER"),
                   ingest(query=replace(self.query, channel="02")),
                   ingest(query=replace(self.query, end=self.query.end.replace(minute=2)))]
        (self.manifest.parent / "one.mp4").write_bytes(b"changed")
        entries.append(ingest())
        self.assertEqual(len({entry.recording_id for entry in entries}), 6)
        self.assertEqual(len(list(self.root.iterdir())), 6)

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

