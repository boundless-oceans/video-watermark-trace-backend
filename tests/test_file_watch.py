import hashlib
import json
import sqlite3
import struct
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api.file_watch import ExportMatcher, SampleMatcher, decode
from vwt_api.jobs import initialize_jobs
from vwt_api.storage import open_database


def record(name, action, more=False):
    raw = name.encode("utf-16-le")
    step = (12 + len(raw) + 3) & ~3 if more else 0
    return (struct.pack("<III", step, action, len(raw)) + raw).ljust(step, b"\0")


class FileWatchTests(unittest.TestCase):
    def test_late_modify_suppresses_only_recent_identical_export(self):
        with TemporaryDirectory() as tmp, patch("vwt_api.file_watch.time.monotonic") as clock:
            root = Path(tmp)
            initialize_jobs(root)
            matcher = ExportMatcher(root, root)
            hits = []

            def change(at, action, result):
                clock.return_value = at
                decode(record("copy.mp4", action), b"key", matcher=matcher)
                clock.return_value = at + 0.51
                with patch.object(matcher, "_check", return_value=result):
                    matcher.poll(lambda **event: hits.append(event["trace_ids"]))

            first, second = ("11111111",), ("eeeeeeee",)
            change(0, 1, first)
            change(0.55, 3, first)
            self.assertEqual(hits, [list(first)])
            change(1.1, 3, second)
            change(1.7, 2, None)
            change(1.8, 1, second)
            change(2.4, 3, "ignored")
            change(3.0, 3, second)
            change(5.1, 3, second)
            self.assertEqual(hits, [list(first)] + [list(second)] * 4)

    def test_export_match_uses_live_index_without_reopening_expired_media(self):
        with TemporaryDirectory() as tmp, patch("vwt_api.file_watch.time.monotonic") as clock:
            root = Path(tmp)
            directory = root / "watch"
            directory.mkdir()
            initialize_jobs(root)
            matcher = ExportMatcher(directory, root)
            path = directory / "renamed.bin"
            path.write_bytes(b"video")
            with patch("vwt_api.file_watch._digest") as digest:
                self.assertEqual(matcher._check(path.name), "ignored")
                digest.assert_not_called()
            with open_database(root) as db, db:
                for trace in ("ffffffff", "12345678"):
                    db.execute("""INSERT INTO export_records
                        (job_id, artifact_id, trace_id, asset_id, account_id, permissions_json,
                         issued_at, artifact_ready_at, artifact_expires_at, artifact_size_bytes, artifact_sha256)
                        VALUES (?, ?, ?, 'source', 'owner', '[]', '2020', '2020', '2020', ?, ?)""",
                        (trace, trace, trace, 5, hashlib.sha256(b"video").hexdigest()))
            clock.return_value = 0
            item, = decode(record(path.name, 5), b"key", matcher=matcher)
            clock.return_value = 1
            output = []
            matcher.poll(lambda **event: output.append(event))
            self.assertEqual(output, [{"event": "export_match", "name_id": item["name_id"],
                                       "trace_ids": ["12345678", "ffffffff"]}])
            path.write_bytes(b"other")
            self.assertEqual(matcher._check(path.name), "ignored")
            path.write_bytes(b"longer")
            with patch("vwt_api.file_watch._digest") as digest:
                self.assertEqual(matcher._check(path.name), "ignored")
                digest.assert_not_called()

    def test_export_index_missing_or_outdated_is_not_created_or_migrated(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(sqlite3.Error):
                ExportMatcher(root, root)
            self.assertFalse((root / "assets.sqlite3").exists())
            with open_database(root) as db, db:
                db.execute("CREATE TABLE export_records (trace_id TEXT)")
            with self.assertRaises(sqlite3.Error):
                ExportMatcher(root, root)
            with open_database(root) as db:
                self.assertEqual(len(db.execute("PRAGMA table_info(export_records)").fetchall()), 1)

    def test_sample_match_after_rename_and_repeated_changes(self):
        with TemporaryDirectory() as tmp, patch("vwt_api.file_watch.time.monotonic") as clock:
            root = Path(tmp)
            sample = root / "reference.mp4"
            sample.write_bytes(b"video")
            folder = root / "sub"
            folder.mkdir()
            path = folder / "private.bin"
            path.write_bytes(sample.read_bytes())
            matcher = SampleMatcher(root, sample)
            output = []
            clock.return_value = 0
            name = "sub\\private.bin"
            events = decode(record(name, 5, True) + record(name, 3), b"k", matcher=matcher)
            matcher.poll(lambda **item: output.append(item))
            self.assertFalse(output)
            clock.return_value = 1
            matcher.poll(lambda **item: output.append(item))
            self.assertEqual(output, [{"event": "sample_match", "name_id": events[0]["name_id"]}])
            self.assertNotIn("private", str(output))
            path.write_bytes(b"other")
            self.assertEqual(matcher._check(name), "ignored")
            self.assertEqual(matcher._check("..\\reference.mp4"), "ignored")
            self.assertEqual(matcher._check("C:\\reference.mp4"), "ignored")

    def test_removed_or_truncated_notifications_never_match(self):
        with TemporaryDirectory() as tmp:
            sample = Path(tmp) / "ref"
            sample.write_bytes(b"video")
            matcher = SampleMatcher(Path(tmp), sample)
            decode(record("clip", 1, True), b"k", matcher=matcher)
            self.assertFalse(matcher.pending)
            decode(record("clip", 1, True) + record("clip", 4), b"k", matcher=matcher)
            self.assertFalse(matcher.pending)

    def test_rename_and_session_privacy(self):
        data = record("测试.tmp", 4, True) + record("画面.MP4", 5)
        old, new = decode(data, b"one")
        self.assertEqual([old["event"], new["event"]], ["renamed_from", "renamed_to"])
        self.assertFalse(old["mp4"])
        self.assertTrue(new["mp4"])
        self.assertNotIn("画面", str(new))
        self.assertNotEqual(new["name_id"], decode(data, b"two")[1]["name_id"])
        self.assertEqual(new["name_id"], decode(record("画面.MP4", 3), b"one")[0]["name_id"])

    def test_overflow_or_truncation(self):
        for data in (b"", b"short", record("a", 1, True), record("b", 2)[:-1], record("c", 6)):
            self.assertEqual(decode(data, b"key"), [{"event": "notification_gap"}])

    @unittest.skipUnless(sys.platform == "win32", "Win32 notifications")
    def test_interrupt_idle_request(self):
        script = """
import _thread, sys, threading
from pathlib import Path
from vwt_api.file_watch import watch
def interrupt(**item):
    threading.Timer(0.1, _thread.interrupt_main).start()
try:
    watch(Path(sys.argv[1]), interrupt)
except KeyboardInterrupt:
    pass
"""
        with TemporaryDirectory() as folder:
            subprocess.run([sys.executable, "-c", script, folder], timeout=10, check=True)

    @unittest.skipUnless(sys.platform == "win32", "Win32 notifications")
    def test_windows_copy_append_rename_delete(self):
        # A subprocess bounds the wait even if Windows delivers no notifications.
        script = """
from vwt_api.file_watch import watch
from pathlib import Path
import shutil, json, sys
folder = Path(sys.argv[1])
def report(**item):
    print(json.dumps(item), flush=True)
    if item['event'] == 'watching':
        target = folder / 'copy.tmp'
        shutil.copyfile(folder.parent / 'source', target)
        with target.open('ab') as output:
            output.write(b'more')
        target.rename(folder / 'clip.mp4')
        (folder / 'clip.mp4').unlink()
    if item['event'] == 'deleted':
        raise KeyboardInterrupt
try:
    watch(folder, report)
except KeyboardInterrupt:
    pass
"""
        with TemporaryDirectory() as temp:
            folder = Path(temp) / "watch"
            folder.mkdir()
            (folder.parent / "source").write_bytes(b"synthetic")
            proc = subprocess.run([sys.executable, "-c", script, str(folder)], timeout=15,
                                  capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(events[0]["event"], "watching")
        self.assertIn("modified", [item["event"] for item in events])
        self.assertEqual([item["event"] for item in events if item["event"] != "modified"],
                         ["watching", "created", "renamed_from", "renamed_to", "deleted"])
        self.assertEqual(events[-1]["name_id"], events[-2]["name_id"])
        self.assertTrue(events[-1]["mp4"])
        self.assertNotIn("clip", proc.stdout)
