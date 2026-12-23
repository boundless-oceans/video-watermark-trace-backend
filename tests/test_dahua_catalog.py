import unittest
from datetime import timedelta, timezone
from unittest.mock import patch

from vwt_api import dahua_catalog as catalog
from vwt_api.nvr import _segment


ZONE = timezone(timedelta(hours=8))
QUERY = _segment("1", "2026-01-01T08:00:00+08:00", "2026-01-01T08:00:08+08:00")
PAGE = b"""found=1
items[0].Channel=0
items[0].StartTime=2026-1-1 07:59:59
items[0].EndTime=2026-1-1 08:00:05
items[0].Type=dav
items[0].VideoStream=Main
items[0].FilePath=/private/clip=001.dav
items[0].Events[0]=VideoMotion
"""


SECOND = PAGE.replace(b"08:00:05", b"08:00:10").replace(b"07:59:59", b"08:00:05")
END = b"found=0"


class DahuaSearchTests(unittest.TestCase):
    def test_overlap_keeps_whole_segments_and_hides_metadata(self):
        combined = SECOND.replace(b"found=1", b"found=2") + PAGE.split(b"\n", 1)[1].replace(b"items[0]", b"items[1]")
        outside = PAGE.replace(b"08:00:05", b"08:00:00")
        result = catalog.search_pages([SECOND, combined, outside, END], QUERY, ZONE)
        self.assertEqual(result, {"status": "search_complete", "track": "1", "items": [
            {"start": "2025-12-31T23:59:59Z", "end": "2026-01-01T00:00:05Z"},
            {"start": "2026-01-01T00:00:05Z", "end": "2026-01-01T00:00:10Z"},
        ]})
        self.assertEqual(catalog.search_pages([END], QUERY, ZONE)["items"], [])

    def test_partial_or_wrong_channel_never_returns_first_page(self):
        for pages, status in (([], "incomplete_search"), ([PAGE], "incomplete_search"),
                              ([PAGE, PAGE, END], "search_stalled"), ([END, PAGE], "unexpected_page"),
                              ([PAGE, SECOND.replace(b"Channel=0", b"Channel=1"), END], "track_mismatch")):
            with self.subTest(status=status), self.assertRaisesRegex(catalog.CatalogError, status):
                catalog.search_pages(pages, QUERY, ZONE)

    def test_limits(self):
        for limit in ("MAX_PAGES", "MAX_RESULTS"):
            with patch.object(catalog, limit, 1), self.assertRaisesRegex(catalog.CatalogError, "search_limit"):
                catalog.search_pages([PAGE, SECOND, END], QUERY, ZONE)


class DahuaPageTests(unittest.TestCase):
    def test_device_time_and_internal_channel(self):
        segment, = catalog.parse_page(PAGE.replace(b"\n", b"\r\n"), "1", ZONE)
        self.assertEqual(segment.channel, "1")
        self.assertEqual(segment.start.isoformat(), "2025-12-31T23:59:59+00:00")
        self.assertEqual(segment.end.isoformat(), "2026-01-01T00:00:05+00:00")
        self.assertNotIn("private", repr(segment))
        self.assertEqual(catalog.parse_page(b"found=0", "1", ZONE), [])

    def test_missing_or_conflicting_data(self):
        for page in (b"", b"found=101", PAGE + b"found=1", PAGE + b"items[0].Channel=0",
                     PAGE.replace(b"found=1", b"found=0"), PAGE.replace(b"[0].Type", b"[1].Type"),
                     PAGE.replace(b".EndTime", b".Unknown"), PAGE.replace(b"07:59:59", b"08:00:06"),
                     PAGE.replace(b"2026-1-1", b"2026-2-30"), PAGE.replace(b"dav", b"jpg"),
                     PAGE.replace(b"Main", b"Extra1"), PAGE + b"\0", b"x" * (catalog.MAX_PAGE_BYTES + 1)):
            with self.subTest(size=len(page)), self.assertRaises(catalog.CatalogError) as error:
                catalog.parse_page(page, "1", ZONE)
            self.assertNotIn("private", str(error.exception))

    def test_no_guessing_channel_or_timezone(self):
        for track, zone in (("2", ZONE), ("0", ZONE), ("01", ZONE), ("1", None)):
            with self.subTest(track=track, zone=zone), self.assertRaises(catalog.CatalogError):
                catalog.parse_page(PAGE, track, zone)
