import io
import ssl
import unittest
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from scripts import mock_nvr, nvr_check, nvr_network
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

    def test_local_network_diagnosis(self):
        target = IPv4Address("192.0.2.50")
        for status, addresses, expected in (
            ("Down", [], "有线链路未就绪"),
            ("Up", [], "没有就绪"),
            ("Up", ["169.254.1.2/255.255.0.0"], "仅有链路本地"),
            ("Up", ["192.0.2.50/24"], "地址相同"),
            ("Up", ["192.0.2.130/25"], "不在同一网段"),
            ("Up", ["169.254.1.2/16", "192.0.2.130/255.255.255.0"], "尚未验证"),
        ):
            with self.subTest(addresses=addresses, status=status):
                row = {"status": status, "addresses": addresses}
                self.assertIn(expected, nvr_network.diagnose(row, target))

    def test_wifi_lease_and_gateway_do_not_imply_connectivity(self):
        row = dict(name="WLAN", wifi=True, leased=True, gateway=True,
                   status="Up", speed=866000000, addresses=["192.0.2.3/24"])
        with patch("sys.platform", "win32"), patch.object(nvr_network, "adapters", return_value=[row]):
            code, text = self.invoke(["3", "1", "192.0.2.50", ""])
            self.assertEqual(code, 0)
            for part in ("Wi-Fi", "DHCP 来源的 IPv4 地址 有", "IPv4 默认网关 有", "尚未验证"):
                self.assertIn(part, text)
            self.assertNotIn("192.0.2.", text)
            row.update(status="Down", addresses=[])
            self.assertIn("无线链路未就绪", self.invoke(["3", "1", ""])[1])

    def test_overlapping_networks_and_invalid_target(self):
        rows = [dict(name=name, status="Up", speed=100000000, addresses=[address])
                for name, address in (("wired", "192.0.2.4/24"), ("other", "192.0.2.55/25"))]
        with patch("sys.platform", "win32"), patch.object(nvr_network, "adapters", return_value=rows):
            self.assertIn("多张网卡", self.invoke(["3", "1", "192.0.2.50", ""])[1])
            self.assertIn("尚未验证", self.invoke(["3", "1", "192.0.2.160", ""])[1])
            for invalid in ("127.0.0.1", "0.0.0.0", "https://example.test", "224.0.0.5"):
                self.assertEqual(self.invoke(["3", "1", invalid])[0], 1)

    @patch("scripts.nvr_check.api.run")
    def test_network_only_checks_selected_adapter_without_login(self, run):
        rows = [
            dict(name="virtual", status="Up", speed=1000000000, addresses=["192.0.2.10/24"]),
            dict(name="以太网", status="Up", speed=100000000, addresses=["169.254.1.2/16"]),
        ]
        with (patch("sys.platform", "win32"), patch.object(nvr_network, "adapters", return_value=rows),
              patch("getpass.getpass") as password):
            code, text = self.invoke(["3", "2", "192.0.2.50", ""])
            self.assertEqual(code, 0)
            self.assertIn("100 Mbps", text)
            self.assertIn("仅有链路本地", text)
            self.assertNotIn("192.0.2.50", text)
            password.assert_not_called()
            run.assert_not_called()

    def test_real_loopback_read_and_search_without_download(self):
        with TemporaryDirectory() as tmp, mock_nvr.serve(Path(tmp), b"unused") as (origin, ca):
            with patch.object(nvr_check.api.IsapiRecorder, "download") as download:
                code, text = self.invoke(["1", origin, str(ca), mock_nvr.USER, "101", "2026-01-01 08:00:00"],
                                         mock_nvr.PASSWORD)
                self.assertEqual(code, 0, text)
                self.assertIn("VWT-SIM", text)
                self.assertIn("相交录像片段数 1", text)
                self.assertIn("录像索引覆盖 6 / 60 秒", text)
                self.assertIn("只覆盖部分时段", text)
                download.assert_not_called()
                for private in (origin, str(ca), mock_nvr.PASSWORD, mock_nvr.START, mock_nvr.URI):
                    self.assertNotIn(private, text)

    def test_refresh_reloads_adapters_without_contacting_device(self):
        down = dict(name="wired", status="Down", speed=0, addresses=[])
        up = dict(name="wired", status="Up", speed=100000000, addresses=["192.0.2.7/24"], leased=True)
        with (patch("sys.platform", "win32"), patch("scripts.nvr_check.api.run") as run,
              patch.object(nvr_network, "adapters", side_effect=[[down], [down], [down, up]]) as read):
            code, text = self.invoke(["3", "r", "1", "R", "2", "192.0.2.50", ""])
            self.assertEqual(code, 0)
            self.assertEqual(read.call_count, 3)
            self.assertIn("有线链路未就绪", text)
            self.assertIn("尚未验证", text)
            run.assert_not_called()

    def test_invalid_ca_stops_before_credentials(self):
        with TemporaryDirectory() as tmp, patch("scripts.nvr_check.api.run") as run:
            bad = Path(tmp) / "untrusted.pem"
            for exists in (False, True):
                if exists:
                    bad.write_bytes(b"not a certificate")
                code, text = self.invoke(["1", "https://example.test", str(bad)])
                self.assertEqual(code, 1)
                self.assertIn("ca_unavailable", text)
                self.assertNotIn(str(bad), text)
            run.assert_not_called()

    def test_loopback_certificate_and_login_errors_do_not_continue(self):
        with TemporaryDirectory() as tmp, mock_nvr.serve(Path(tmp), b"unused") as (origin, ca):
            for pem, expected in (("", "tls_failed"), (str(ca), "http_401")):
                with self.subTest(expected=expected):
                    code, text = self.invoke(["1", origin, pem, mock_nvr.USER], "wrong-password")
                    self.assertEqual(code, 1)
                    self.assertIn(expected, text)
                    if expected == "http_401":
                        self.assertIn("已发送 Digest 认证", text)
                        self.assertNotIn(mock_nvr.REALM, text)
                    for private in (origin, str(ca), "wrong-password"):
                        self.assertNotIn(private, text)

    def test_final_401_without_digest_stops_before_followup(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="private"'},
                                  text="sensitive response")

        client = httpx.Client
        for mode, steps, endpoint in (("1", [], nvr_check.api.INFO),
                                      ("2", ["101", "2026-01-01 08:00:00"], nvr_check.api.SEARCH)):
            calls.clear()
            with self.subTest(mode=mode), patch("httpx.Client", side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(respond), **kw)):
                code, text = self.invoke([mode, "https://example.test", "", *steps, "operator"])
                self.assertEqual(code, 1)
                self.assertEqual(calls, [endpoint])
                self.assertIn("未发送 Digest 认证", text)
                for value in ("private", "sensitive", "operator", "test-password"):
                    self.assertNotIn(value, text)

    @patch("scripts.nvr_check.api.run")
    def test_coverage_clips_merges_and_preserves_gaps(self, run):
        first = dict(start="2025-12-31T23:59:00Z", end="2026-01-01T00:00:15Z")
        middle = dict(start="2026-01-01T00:00:10Z", end="2026-01-01T00:00:30Z")
        last = dict(start="2026-01-01T00:00:40Z", end="2026-01-01T00:02:00Z")
        for finish, expected in ((last, "50 / 60"), (dict(last, start=middle["end"]), "60 / 60")):
            run.return_value = {"status": "search_complete", "items": [finish, middle, first, first]}
            code, text = self.invoke(["2", "https://example.test", "", "101", "2026-01-01 08:00:00", "operator"])
            self.assertEqual(code, 0)
            self.assertIn(expected, text)
            self.assertEqual("覆盖整个查询时段" in text, finish != last)
            self.assertEqual("没有起止完全一致的单段" in text, finish != last)
            self.assertNotIn("2026-01-01", text)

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
        self.assertEqual(run.call_args.kwargs, {"diagnostics": True})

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
