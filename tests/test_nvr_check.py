import io
import ssl
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from scripts import mock_nvr, nvr_check
from vwt_api.config import Settings


class FieldCheckTests(unittest.TestCase):
    def test_connection_diagnostics_stop_without_disclosing_details(self):
        for cause, status, hint in (
            (ssl.SSLError("private"), "tls_handshake_failed", "TLS 握手失败"),
            (ssl.SSLCertVerificationError("private"), "tls_failed", "证书信任"),
            (ConnectionRefusedError("private"), "connect_failed", "测试网络"),
        ):
            error = httpx.ConnectError("private")
            error.__cause__ = OSError("private")
            error.__cause__.__cause__ = cause
            with self.subTest(status=status), patch("httpx.Client.send", side_effect=error) as send:
                code, text = self.invoke(["1", "https://example.test", "", "operator"])
                self.assertEqual(code, 1)
                self.assertIn(status, text)
                self.assertIn(hint, text)
                self.assertNotIn("private", text)
                send.assert_called_once()

    def invoke(self, answers, password="test-password"):
        with (patch("sys.stdin.isatty", return_value=True),
              patch("builtins.input", side_effect=answers),
              patch("getpass.getpass", return_value=password),
              patch.object(nvr_check, "load_settings", return_value=Settings()),
              patch("sys.stdout", new_callable=io.StringIO) as output):
            code = nvr_check.main()
        return code, output.getvalue()

    def test_real_loopback_read_and_search_without_download(self):
        with TemporaryDirectory() as tmp, mock_nvr.serve(Path(tmp), b"unused") as (origin, ca):
            with patch.object(nvr_check.api.IsapiRecorder, "download") as download:
                code, text = self.invoke(["1", origin, str(ca), mock_nvr.USER, "101", "2026-01-01 08:00:00"],
                                         mock_nvr.PASSWORD)
                self.assertEqual(code, 0, text)
                self.assertIn("VWT-SIM", text)
                self.assertIn("相交录像片段数 1", text)
                download.assert_not_called()
                for private in (origin, str(ca), mock_nvr.PASSWORD, mock_nvr.START, mock_nvr.URI):
                    self.assertNotIn(private, text)

    @patch("scripts.nvr_check.api.run")
    def test_search_only_converts_beijing_time(self, run):
        run.return_value = {"status": "search_complete", "items": []}
        code, text = self.invoke(["2", "https://example.test", "", "101", "2026-01-01 07:59:45", "operator"])
        self.assertEqual(code, 0)
        self.assertIn("相交录像片段数 0", text)
        run.assert_called_once()
        query = run.call_args.args[-1]
        self.assertEqual(nvr_check.api._utc(query.start), "2025-12-31T23:59:45Z")
        self.assertEqual(nvr_check.api._utc(query.end), "2026-01-01T00:00:45Z")
        self.assertFalse(run.call_args.kwargs)

    def test_clock_offset_crosses_midnight_in_both_directions(self):
        for phone, recorder, event, expected in (
            ("2026-01-01 23:30:00", "2026-01-02 00:37:00", "2026-01-01 23:00:00", "2026-01-01T16:07:00Z"),
            ("2026-01-02 00:00:10", "2026-01-01 23:59:55", "2026-01-02 00:00:00", "2026-01-01T15:59:45Z"),
        ):
            with self.subTest(event=event), patch("scripts.nvr_check.api.run") as run:
                run.return_value = {"status": "search_complete", "items": []}
                code, text = self.invoke(["2", "https://example.test", "", "101", "T",
                                          phone, recorder, event, "y", "operator"])
                self.assertEqual(code, 0, text)
                run.assert_called_once()
                query = run.call_args.args[-1]
                self.assertEqual(nvr_check.api._utc(query.start), expected)
                self.assertEqual((query.end - query.start).total_seconds(), 60)

    @patch("scripts.nvr_check.api.run")
    def test_cancel_estimate_before_login(self, run):
        code, text = self.invoke(["2", "https://example.test", "", "101", "T",
                                  "2026-01-01 09:00:00", "2026-01-01 10:07:00",
                                  "2026-01-01 08:00:00", ""])
        self.assertEqual(code, 0)
        self.assertIn("2026-01-01 09:07:00", text)
        run.assert_not_called()

    @patch("scripts.nvr_check.api.run")
    def test_denied_stops_without_retry(self, run):
        run.return_value = dict(status="channels_unavailable", reason="http_403", stage="channels",
                                model="SIM", firmware="1.0")
        code, text = self.invoke(["1", "https://private.test", "", "operator"])
        self.assertEqual(code, 1)
        self.assertIn("http_403", text)
        for private in ("private.test", "operator", "test-password"):
            self.assertNotIn(private, text)
        run.assert_called_once()

    @patch("scripts.nvr_check.api.run")
    def test_cancel_or_invalid_input_never_connects(self, run):
        for answers in [[""], ["1", "http://example.test"], ["2", "https://example.test", "", ""],
                        ["2", "https://example.test", "", "101", "bad-time"]]:
            self.invoke(answers)
        run.assert_not_called()
