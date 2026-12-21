import json
import struct
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api.audit_match import WatchSession
from vwt_api.file_audit import parse_event
from vwt_api.file_watch import decode


class AuditMatchTests(unittest.TestCase):
    def setUp(self):
        fixture = Path(__file__).parent / "fixtures" / "synthetic-4663.xml"
        self.record = parse_event(fixture.read_text(encoding="utf-8"))
        self.time = self.record.occurred_at
        self.start = self.time - timedelta(seconds=5)
        self.end = self.time + timedelta(seconds=5)
        self.session = WatchSession("F:", self.start)
        raw = r"demo\sample.MP4".encode("utf-16-le")
        self.batch = struct.pack("<III", 0, 1, len(raw)) + raw
        self.notice, = decode(self.batch, self.session.key)

    def match(self, *records):
        return self.session.match(self.notice, self.time, records, ended_at=self.end)

    def test_decoded_notification_and_xml_replay(self):
        result = self.match(self.record, self.record)
        self.assertEqual(result.summary(), {"status": "candidate", "record_ids": [77]})
        self.assertEqual(result.candidates[0].process_id, 4660)
        public = json.dumps(result.summary()) + repr(result) + repr(self.session)
        for secret in ("synthetic-user", "sample.MP4", "explorer.exe", repr(self.session.key)):
            self.assertNotIn(secret, public)

    def test_multiple_processes_remain_ambiguous(self):
        other = replace(self.record, process_id=42, user_sid=None, record_id=78,
                        occurred_at=self.time + timedelta(milliseconds=80))
        self.notice["event"] = "modified"
        self.assertEqual(self.match(self.record, other).summary(),
                         {"status": "ambiguous", "record_ids": [77, 78]})

    def test_other_targets_or_mounts_do_not_match(self):
        for target in (r"G:\demo\sample.MP4", r"F:\other\sample.MP4", r"F:demo\sample.MP4",
                       r"F:\..\demo\sample.MP4", r"\\server\share\sample.MP4", r"F:\demo\sample.MP4:stream"):
            self.assertEqual(self.match(replace(self.record, object_name=target)).status, "unmatched")
        self.session = WatchSession("F:", self.start)
        self.assertEqual(self.match(self.record).status, "unmatched")

    def test_scoped_watch_separates_concurrent_same_names(self):
        self.session = WatchSession("F:", self.start, folder="VWT-Test")
        self.notice, = decode(self.batch, self.session.key)
        target = replace(self.record, object_name=r"F:\VWT-Test\demo\sample.MP4")
        other = replace(target, record_id=78, user_sid="S-1-5-21-111-222-333-1002",
                        process_id=101, object_name=r"F:\VWT-Test2\demo\sample.MP4")
        result = self.match(self.record, other, target)
        self.assertEqual(result.candidates, (target,))
        self.assertEqual(result.evidence(), {"sid": "single", "pid": "single", "attribution_verified": False})
        for folder in ("..", ".", "F:", "a/b", "a\\b", "x:stream"):
            with self.assertRaises(ValueError):
                WatchSession("F:", self.start, folder=folder)

    def test_different_accounts_and_processes_are_independent(self):
        second = replace(self.record, record_id=78)
        for sid, pid, expected_sid, expected_pid in (
            (self.record.user_sid, 42, "single", "multiple"),
            ("S-1-5-21-111-222-333-1002", 4660, "multiple", "single"),
            (None, 42, "unknown", "multiple"),
            ("invalid", None, "unknown", "unknown"),
            ("S-1-0-0", 0, "unknown", "unknown"),
        ):
            review = self.match(self.record, replace(second, user_sid=sid, process_id=pid))
            self.assertEqual(review.status, "ambiguous")
            self.assertEqual(review.evidence(), {"sid": expected_sid, "pid": expected_pid,
                                                 "attribution_verified": False})
        self.assertEqual(self.match().evidence(), {"sid": "unknown", "pid": "unknown",
                                                   "attribution_verified": False})

    def test_window_and_mount_boundaries(self):
        for sign in (-1, 1):
            edge = self.time + sign * timedelta(seconds=2)
            self.assertEqual(self.match(replace(self.record, occurred_at=edge)).status, "candidate")
            outside = edge + sign * timedelta(microseconds=1)
            self.assertEqual(self.match(replace(self.record, occurred_at=outside)).status, "unmatched")
        self.end = self.time + timedelta(milliseconds=100)
        self.assertEqual(self.match(replace(self.record, occurred_at=self.end)).status, "unmatched")
        self.assertEqual(self.session.match(self.notice, self.time, [replace(self.record, occurred_at=self.start)],
                                            ended_at=self.end, window=timedelta(seconds=6)).status, "candidate")
        with self.assertRaises(ValueError):
            self.session.match(self.notice, self.end, [], ended_at=self.end)
        with self.assertRaises(ValueError):
            self.session.match(self.notice, self.time.replace(tzinfo=None), [], ended_at=self.end)

    def test_no_write_inferred_from_nonwrite_notifications(self):
        for action in ("renamed_from", "renamed_to", "deleted", "notification_gap"):
            self.notice["event"] = action
            self.assertEqual(self.match(self.record).status, "ignored")

    @unittest.skipUnless(sys.platform == "win32", "Win32 notifications")
    def test_windows_notification_with_synthetic_audit(self):
        # Two real child writers, synthetic Security records, no physical removable drive.
        script = """
import subprocess
from dataclasses import replace
import sys
from pathlib import Path
from datetime import timedelta
from vwt_api.audit_match import WatchSession
from vwt_api.file_watch import watch
from vwt_api.file_audit import parse_event
root = Path(sys.argv[1])
(root / 'demo').mkdir()
(root / 'other').mkdir()
record = parse_event(Path('tests/fixtures/synthetic-4663.xml').read_text(encoding='utf-8'))
now = record.occurred_at
session = WatchSession('F:', now - timedelta(seconds=1), folder='scope')
seen = set()
records = []
def report(**item):
    if item['event'] == 'watching':
        workers = []
        for i, folder in enumerate(('demo', 'other')):
            target = root / folder / 'sample.MP4'
            worker = subprocess.Popen([sys.executable, '-c',
                "import sys; sys.stdin.read(1); open(sys.argv[1], 'wb').write(b'test')", str(target)],
                stdin=subprocess.PIPE)
            workers.append(worker)
            records.append(replace(record, record_id=77+i, process_id=worker.pid,
                                   user_sid='S-1-5-21-111-222-333-' + str(1001+i),
                                   object_name=str(Path('F:/scope') / target.relative_to(root))))
        for worker in workers:
            worker.stdin.close()
        for worker in workers:
            code = worker.wait(timeout=4)
            assert code == 0
    elif item['event'] == 'created':
        review = session.match(item, now, records, ended_at=now + timedelta(seconds=1))
        assert review.status == 'candidate'
        seen.add(review.candidates[0].process_id)
watch(root, report, recursive=True, session_key=session.key, should_stop=lambda: len(seen) == 2)
assert seen == {record.process_id for record in records}
print('matched')
"""
        with TemporaryDirectory() as folder:
            proc = subprocess.run([sys.executable, "-c", script, folder], timeout=10,
                                  capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout.strip(), "matched")
