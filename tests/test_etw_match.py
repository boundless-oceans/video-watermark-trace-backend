import unittest
from dataclasses import replace

from vwt_api.etw_match import Event, correlate


PATH = r"F:\VWT-Test\synthetic.mp4"
NAME = Event(1, 1, "NameCreate", {"FileKey": 10, "FileName": PATH})
OPEN = Event(2, 2, "Create", {"FileObject": 20, "FileName": PATH})
WRITE = Event(3, 3, "Write", {"Irp": 99, "FileKey": 10, "FileObject": 20,
                             "ByteOffset": 0, "IOSize": 1024, "ThreadId": 41}, process_id=17)
END = Event(4, 4, "OperationEnd", {"Irp": 99, "Status": 0})


class EtwMatchTests(unittest.TestCase):
    def test_unordered_replay_and_header_pid(self):
        row, = correlate([END, WRITE, NAME, OPEN, WRITE])
        self.assertEqual((row.path, row.path_state), (PATH, "candidate"))
        self.assertEqual((row.process_id, row.thread_id), (17, 41))
        self.assertEqual((row.completion, row.status), ("observed", 0))
        self.assertNotIn("synthetic", repr(row))
        self.assertNotIn("synthetic", repr(NAME))

    def test_repeated_offset_and_reused_completed_request(self):
        second = replace(WRITE, ticks=5, sequence=5, version=1,
                         fields=WRITE.fields | {"IssuingThreadId": 42})
        failed = Event(6, 6, "OperationEnd", {"Irp": 99, "Status": 0xC0000001})
        first, last = correlate([OPEN, WRITE, END, second, failed])
        self.assertEqual((first.offset, last.offset, last.requested), (0, 0, 1024))
        self.assertEqual((last.thread_id, last.process_id), (42, 17))
        self.assertEqual((first.status, last.status), (0, 0xC0000001))

    def test_retire_and_rebind_preserves_earlier_path(self):
        close = Event(4, 5, "Close", {"FileObject": 20})
        delete = Event(4, 6, "NameDelete", {"FileKey": 10})
        new = Event(6, 8, "CreateNewFile", {"FileObject": 20, "FileName": "new.mp4"})
        rows = correlate([NAME, OPEN, WRITE, END, close, delete, replace(WRITE, ticks=5, sequence=7),
                          new, replace(WRITE, ticks=7, sequence=9, fields=WRITE.fields | {"Irp": 88})])
        self.assertEqual([row.path for row in rows], [PATH, None, "new.mp4"])

    def test_path_conflicts_are_not_resolved_by_guessing(self):
        for key, task, number in (("FileObject", "Create", 20), ("FileKey", "NameCreate", 10)):
            other = Event(2, 9, task, {key: number, "FileName": "other.mp4"})
            row, = correlate([NAME, other, WRITE])
            self.assertEqual((row.path, row.path_state), (None, "ambiguous"))

    def test_lost_events_clear_both_tables_and_pending_requests(self):
        gap = Event(3, 8, "Gap")
        first, second = correlate([NAME, OPEN, WRITE, gap, END, replace(WRITE, ticks=5, sequence=9)])
        self.assertEqual((first.completion, first.status), ("missing", None))
        self.assertEqual((second.path_state, second.completion), ("unknown", "missing"))

    def test_overlapping_irp_does_not_claim_completion(self):
        for task in ("Write", "Read"):
            rows = correlate([WRITE, replace(WRITE, sequence=8, task=task), END])
            self.assertTrue(all(row.completion == "ambiguous" and row.status is None for row in rows))

    def test_prior_read_and_late_end_do_not_complete_a_later_write(self):
        read = Event(1, 1, "Read", {"Irp": 99})
        later = replace(WRITE, ticks=5, sequence=5)
        rows = correlate([read, WRITE, END, later, replace(END, ticks=6, sequence=6)])
        self.assertEqual([row.completion for row in rows], ["ambiguous", "ambiguous"])

    def test_zero_identifiers_cannot_link(self):
        empty = replace(WRITE, fields=WRITE.fields | {"Irp": 0, "FileObject": 0, "FileKey": 0})
        row, = correlate([Event(1, 1, "NameCreate", {"FileKey": 0, "FileName": PATH}), empty,
                          Event(4, 4, "OperationEnd", {"Irp": 0, "Status": 0})])
        self.assertEqual((row.path_state, row.completion), ("unknown", "missing"))

    def test_malformed_input(self):
        for records in ([WRITE, replace(WRITE, process_id=88)], [replace(WRITE, version=9)],
                        [replace(WRITE, fields=WRITE.fields | {"IOSize": -1})]):
            with self.assertRaises(ValueError):
                correlate(records)
