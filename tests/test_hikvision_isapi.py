import unittest
from unittest.mock import patch

import httpx

from vwt_api import hikvision_isapi as api


INFO = """<DeviceInfo xmlns="urn:test"><model>NVR-test</model><firmwareVersion>V1</firmwareVersion>
<serialNumber>private</serialNumber></DeviceInfo>"""
CHANNELS = """<InputProxyChannelList xmlns="urn:test">
<InputProxyChannel><id>10</id><name>private</name></InputProxyChannel>
<InputProxyChannel><id>2</id></InputProxyChannel></InputProxyChannelList>"""


class IsapiTests(unittest.TestCase):
    def inspect(self, second, first=INFO):
        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertIn(request.url.path, (api.INFO, api.CHANNELS))
            value = first if request.url.path == api.INFO else second
            if isinstance(value, int):
                return httpx.Response(value)
            return httpx.Response(200, text=value)

        with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handle)) as client:
            return api.inspect_device(client)

    def test_only_returns_model_firmware_and_configured_ids(self):
        self.assertEqual(self.inspect(CHANNELS), {"status": "read_complete", "model": "NVR-test",
                                                 "firmware": "V1", "input_ids": [2, 10]})
        self.assertEqual(self.inspect("<InputProxyChannelList/>")["input_ids"], [])

    def test_channel_denied_is_not_empty(self):
        result = self.inspect(403)
        self.assertEqual(result["status"], "channels_unavailable")
        self.assertEqual(result["reason"], "http_403")
        self.assertNotIn("input_ids", result)
        with self.assertRaisesRegex(api.ProbeError, "http_401"):
            self.inspect(CHANNELS, 401)

    def test_final_401_diagnostics_are_opt_in_and_never_retry_authentication(self):
        client = httpx.Client
        for path in (api.INFO, api.CHANNELS, api.SEARCH):
            for diagnostics in (False, True):
                attempts = []

                def respond(request):
                    if request.url.path == api.INFO and path == api.CHANNELS:
                        return httpx.Response(200, text=INFO)
                    self.assertEqual(request.url.path, path)
                    attempts.append("Authorization" in request.headers)
                    return httpx.Response(401, headers={
                        "WWW-Authenticate": 'Digest realm="private", nonce="private", qop="auth"'
                    }, text="private")

                query = None
                if path == api.SEARCH:
                    query = api.Segment("101", api._time("2026-01-01T00:00:00Z"),
                                        api._time("2026-01-01T00:00:10Z"))
                with self.subTest(path=path, diagnostics=diagnostics), patch.object(
                        httpx, "Client", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
                    result = api.run("https://example.test", "private", "private", None, 5, query,
                                     diagnostics=diagnostics)
                    self.assertEqual(attempts, [False, True])
                    self.assertEqual(result.get("reason", result["status"]), "http_401")
                    self.assertEqual(result["stage"], {api.INFO: "device", api.CHANNELS: "channels",
                                                       api.SEARCH: "search"}[path])
                    self.assertNotIn("private", str(result))
                    self.assertIs(result.get("digest_sent"), True if diagnostics else None)

    def test_reject_invalid_responses(self):
        for data in ("<html/>", "<bad", "<!DOCTYPE x><InputProxyChannelList/>",
                     CHANNELS.replace(">10<", ">2<"), CHANNELS.replace(">10<", ">x<"),
                     "x" * (api.MAX_XML + 1)):
            with self.subTest(size=len(data)):
                self.assertEqual(self.inspect(data)["status"], "channels_unavailable")

    def test_origin_has_no_credentials_or_subpath(self):
        self.assertEqual(api.endpoint("https://example.test:8443").port, 8443)
        for url in ("http://example.test", "https://a:b@example.test", "https://example.test/path",
                    "https://example.test/?key=1", "https://example.test/#x"):
            with self.assertRaises(ValueError):
                api.endpoint(url)

