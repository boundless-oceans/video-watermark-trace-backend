import ctypes as c
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from vwt_api import audit_reader as reader


TARGET = r"F:\VWT-Test\sample.mp4"
XML = (Path(__file__).parent / "fixtures" / "synthetic-4663.xml").read_text(encoding="utf-8").replace(
    r"F:\demo\sample.MP4", TARGET)
START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
END = START + timedelta(seconds=60)


class AuditReaderTests(TestCase):
    @patch.object(reader.sys, "platform", "win32")
    @patch.object(reader, "_mapping", return_value=None)
    @patch.object(reader, "Path", side_effect=AssertionError("Must not access deleted file"))
    def test_deleted_target_uses_explicit_time(self, path, mapping):
        self.feed([])
        with redirect_stdout(StringIO()):
            code = reader.main(["--diagnose", TARGET, "--created-at", "2026-12-19T20:13:58+08:00"])
        self.assertEqual(code, 0)
        query = self.api.EvtQuery.call_args.args[2]
        self.assertIn(TARGET, query)
        self.assertIn("2026-12-19T12:13:28.000000Z", query)
        self.assertIn("2026-12-19T12:14:28.000000Z", query)

    def test_explicit_time_requires_timezone(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            reader.main(["--diagnose", TARGET, "--created-at", "2026-12-19T20:13:58"])
        self.api.EvtQuery.assert_not_called()

    def setUp(self):
        self.api = Mock()
        self.api.EvtQuery.return_value = 99
        for replacement in (patch.object(reader, "_api", return_value=self.api),
                            patch.object(c, "get_last_error", return_value=259, create=True),
                            patch.object(c, "WinError", side_effect=OSError, create=True)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def feed(self, rows):
        def advance(query, size, handle, timeout, flags, count):
            if not rows:
                return False
            handle._obj.value = 42
            count._obj.value = 1
            return True

        def render(context, handle, mode, size, buffer, used, count):
            buffer.value = rows.pop(0)
            return True

        self.api.EvtNext.side_effect = advance
        self.api.EvtRender.side_effect = render

    def test_filter_in_query_and_again_after_render(self):
        self.feed([XML, XML.replace(TARGET, "other"), XML.replace("03:04:05", "03:05:05"),
                   XML.replace("0x6", "0x1")])
        items, truncated = reader.read_candidates(TARGET, START, END)
        self.assertFalse(truncated)
        self.assertEqual([item.record_id for item in items], [77])
        _, channel, expression, _ = self.api.EvtQuery.call_args.args
        self.assertEqual(channel, "Security")
        for part in ("EventID=4663", TARGET, "03:04:05.000000Z", "03:05:05.000000Z"):
            self.assertIn(part, expression)
        self.assertEqual(self.api.EvtClose.call_count, 5)

    def test_no_broad_queries(self):
        for target in ("", TARGET + "'", TARGET.replace("sample", "*"), r"F:\other.mp4",
                       r"F:\VWT-Test\..\sample.mp4", r"\\host\VWT-Test\sample.mp4"):
            with self.assertRaises(ValueError):
                reader.read_candidates(target, START, END)
        for end in (START, END + timedelta(microseconds=1)):
            with self.assertRaises(ValueError):
                reader.read_candidates(TARGET, START, end)
        self.api.EvtQuery.assert_not_called()

    def test_recheck_counts_before_filtering_and_device_alias(self):
        device = r"\Device\HarddiskVolume42"
        rows = [[XML.replace("0x6", "0x1")], [XML.replace("F:", device)]]
        def query(*args):
            self.feed(rows.pop(0))
            return 99

        self.api.EvtQuery.side_effect = query
        with patch.object(reader, "_mapping", return_value=device):
            result = reader.diagnose(TARGET, START + timedelta(seconds=30))
        self.assertEqual(result["drive"], {"events_4663": 1, "write_candidates": 0, "truncated": False})
        self.assertEqual(result["current_device"]["write_candidates"], 1)
        self.assertIn(device + TARGET[2:], self.api.EvtQuery.call_args.args[2])
        self.assertNotIn("sample.mp4", str(result))
        self.assertNotIn("synthetic-user", str(result))

    def test_recheck_missing_or_invalid_mapping(self):
        self.feed([])
        with patch.object(reader, "_mapping", return_value=None):
            result = reader.diagnose(TARGET, START)
        self.assertEqual(result["drive"]["events_4663"], 0)
        self.assertEqual(result["current_device"]["status"], "mapping_unavailable")
        with self.assertRaises(ValueError):
            reader._read(TARGET, START, END, "bad' or *")
        self.api.EvtQuery.assert_called_once()

    def test_limit_and_cleanup(self):
        self.feed([XML] * (reader.LIMIT + 1))
        items, truncated = reader.read_candidates(TARGET, START, END)
        self.assertTrue(truncated)
        self.assertEqual(len(items), reader.LIMIT)
        self.assertEqual(self.api.EvtClose.call_count, reader.LIMIT + 2)

    def test_empty_results_and_errors(self):
        self.feed([])
        self.assertEqual(reader.read_candidates(TARGET, START, END), ([], False))
        with patch.object(c, "get_last_error", return_value=5), self.assertRaises(OSError):
            reader.read_candidates(TARGET, START, END)
        self.feed(["invalid"])
        with self.assertRaises(ValueError):
            reader.read_candidates(TARGET, START, END)
        self.assertEqual(self.api.EvtClose.call_count, 4)
