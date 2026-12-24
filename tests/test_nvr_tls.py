import hashlib
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import mock_nvr as mock, nvr_check
from vwt_api import hikvision_isapi as api


def pin(ca):
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text())).hexdigest()
    path = ca.with_name(digest + ".pin.pem")
    path.write_bytes(ca.read_bytes())
    return path


class LegacyNvrTests(unittest.TestCase):
    def test_pinned_ip_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            other = pin(mock.tls_context(folder, legacy_ip=mock.HOST)[1])
            tls = mock.tls_context(folder, legacy_ip=mock.HOST)
            with patch.object(mock, "tls_context", return_value=tls), mock.serve(folder, b"") as (origin, ca):
                def read(path):
                    return api.run(origin, mock.USER, mock.PASSWORD, path, 3)["status"]

                self.assertEqual(read(ca), "tls_failed")
                pinned = pin(ca)
                self.assertEqual(read(pinned), "read_complete")
                self.assertEqual(read(other), "tls_failed")
                pinned.write_bytes(other.read_bytes())
                with self.assertRaises(ValueError):
                    api.client_context(origin, pinned)

    def test_incorrect_name_or_future_cert_stops_before_login(self):
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        for name, start in (("192.0.2.1", None), (mock.HOST, future), (None, None)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                tls = mock.tls_context(folder, legacy_ip=name, valid_from=start)
                with (patch.object(mock, "tls_context", return_value=tls),
                      mock.serve(folder, b"") as (origin, ca),
                      patch("sys.stdin.isatty", return_value=True),
                      patch("builtins.input", side_effect=["1", origin, str(pin(ca))]),
                      patch("builtins.print") as output):
                    self.assertEqual(nvr_check.main(), 1)
                    self.assertIn("尚未生效" if start else "证书校验失败", str(output.call_args))
