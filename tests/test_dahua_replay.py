import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import dahua_replay


FIXTURES = Path(__file__).parent / "fixtures"
FIRST = str(FIXTURES / "dahua-synthetic.txt")
END = str(FIXTURES / "dahua-end.txt")


class ReplayTests(unittest.TestCase):
    def replay(self, *pages, offset="+08:00"):
        with redirect_stdout(io.StringIO()) as output, patch("socket.socket.connect") as connect:
            code = dahua_replay.main([*pages, "--device-offset=" + offset, "--track", "1",
                                      "--start", "2026-01-01T00:00:00Z", "--end", "2026-01-01T00:00:08Z"])
            connect.assert_not_called()
        self.assertNotIn("synthetic", output.getvalue())
        return code, json.loads(output.getvalue())

    def test_fixture_is_offline_and_has_no_device_paths(self):
        code, result = self.replay(FIRST, END)
        self.assertEqual(code, 0)
        self.assertEqual(result["source"], "dahua_offline")
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(result["items"][0]["start"], "2025-12-31T23:59:59Z")
        self.assertEqual(self.replay(FIRST, END, offset="-05:00")[1]["items"], [])

    def test_errors_disclose_no_partial_results(self):
        for pages, status in (((FIRST,), "incomplete_search"), ((FIRST, FIRST), "search_stalled"),
                              ((FIRST, FIRST + ".missing"), "page_unavailable")):
            self.assertEqual(self.replay(*pages), (1, {"source": "dahua_offline", "status": status}))
        for offset in ("", "+25:00", "+08:60", "-00:00"):
            self.assertEqual(self.replay(FIRST, END, offset=offset)[1]["status"], "invalid_query")
