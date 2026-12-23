import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch
from xml.etree import ElementTree as ET

import httpx

from vwt_api import hikvision_isapi as api


def match(start, end, track="101"):
    return (f"<searchMatchItem><trackID>{track}</trackID><timeSpan><startTime>{start}</startTime>"
            f"<endTime>{end}</endTime></timeSpan><mediaSegmentDescriptor>"
            "<playbackURI>rtsp://private/device</playbackURI></mediaSegmentDescriptor></searchMatchItem>")


A = match("2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")
B = match("2026-01-01T08:01:00+08:00", "2026-01-01T08:02:00+08:00")


class SearchTests(unittest.TestCase):
    def search(self, pages, *, id_format="{}"):
        self.requests = []

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, api.SEARCH)
            xml = ET.fromstring(request.content)
            self.assertEqual(xml.findtext("trackList/trackID"), "101")
            self.assertEqual(xml.findtext("timeSpanList/timeSpan/startTime"), "2026-01-01T00:00:15Z")
            self.assertEqual(xml.findtext("timeSpanList/timeSpan/endTime"), "2026-01-01T00:02:00Z")
            sid = xml.findtext("searchID")
            self.requests.append((sid, xml.findtext("searchResultPostion")))
            page = pages[len(self.requests) - 1]
            if isinstance(page, int):
                return httpx.Response(page)
            status, items = page
            return httpx.Response(200, text=(
                f'<CMSearchResult xmlns="urn:test"><searchID>{id_format.format(sid.upper())}</searchID>'
                f'<responseStatus>true</responseStatus><responseStatusStrg>{status}</responseStatusStrg>'
                f'<numOfMatches>{len(items)}</numOfMatches><matchList>{"".join(items)}</matchList>'
                '</CMSearchResult>'))

        query = api.Segment("101", api._time("2026-01-01T08:00:15+08:00"), api._time("2026-01-01T00:02:00Z"))
        with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(respond)) as client:
            return api.search_recordings(client, query)

    def test_pages_keep_id_and_original_boundaries_without_uri(self):
        outside = match("2026-01-01T00:02:00Z", "2026-01-01T00:03:00Z")
        result = self.search([("MORE", [B]), ("OK", [A, B, outside])])
        self.assertEqual(self.requests, [(self.requests[0][0], "0"), (self.requests[0][0], "1")])
        self.assertEqual(result, {"status": "search_complete", "track": "101", "items": [
            {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:01:00Z"},
            {"start": "2026-01-01T00:01:00Z", "end": "2026-01-01T00:02:00Z"},
        ]})

    def test_braced_response_id_still_requires_exact_request_id(self):
        result = self.search([("MORE", [A]), ("OK", [B])], id_format="{{{}}}")
        self.assertEqual(len(result["items"]), 2)
        for pattern in ("{{{}", "{}}}", "{{{{{}}}}}", "{{00000000-0000-0000-0000-000000000000}}"):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(api.ProbeError, "search_id_mismatch"):
                self.search([("OK", [A])], id_format=pattern)

    def test_missing_response_timezone_rejects_whole_page(self):
        with self.assertRaisesRegex(api.ProbeError, "missing_time_zone"):
            self.search([("OK", [B, A.replace("Z", "", 1)])])

    def test_no_matches_and_rejected_request(self):
        self.assertEqual(self.search([("NO MATCHES", [])])["items"], [])
        with self.assertRaisesRegex(api.ProbeError, "http_403"):
            self.search([("MORE", [A]), 403])
        with self.assertRaisesRegex(api.ProbeError, "search_rejected"):
            self.search([("ERROR", [])])

    def test_stalled_or_excessive_pages(self):
        for pages in [[("MORE", [])], [("MORE", [A]), ("MORE", [A])]]:
            with self.assertRaisesRegex(api.ProbeError, "search_stalled"):
                self.search(pages)
        with patch.object(api, "MAX_PAGES", 1), self.assertRaisesRegex(api.ProbeError, "search_limit"):
            self.search([("MORE", [A])])

    def test_reject_wrong_track_or_invalid_time(self):
        for bad in [A.replace("101", "102"), A.replace("Z", ""), A.replace("00:01:", "00:00:")]:
            with self.assertRaises(api.ProbeError):
                self.search([("OK", [bad])])

    def test_mismatched_response_id_and_count(self):
        root = ET.fromstring("<result><searchID>x</searchID><responseStatusStrg>OK</responseStatusStrg>"
                             "<numOfMatches>1</numOfMatches></result>")
        with self.assertRaisesRegex(api.ProbeError, "search_id_mismatch"):
            api._page(root, "y", "101")
        with self.assertRaisesRegex(api.ProbeError, "invalid_match_count"):
            api._page(root, "x", "101")

    def test_invalid_cli_query_never_prompts(self):
        with patch("builtins.input") as prompt, redirect_stderr(StringIO()):
            for args in (["--track", "101"], ["--track", "101", "--start", "2026-01-01T00:00:00",
                                             "--end", "2026-01-02T00:00:00Z"]):
                with self.assertRaises(SystemExit):
                    api.main(["https://example.test", *args])
            prompt.assert_not_called()

