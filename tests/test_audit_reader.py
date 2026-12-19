import ctypes as c
from datetime import datetime, timedelta, timezone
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
