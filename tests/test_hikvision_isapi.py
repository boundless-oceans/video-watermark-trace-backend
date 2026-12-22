import unittest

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

