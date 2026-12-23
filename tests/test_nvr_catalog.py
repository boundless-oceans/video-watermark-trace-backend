import os
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, nvr_catalog as catalog
from vwt_api.config import Settings
from vwt_api.nvr import _segment


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        accounts.initialize_accounts(self.data)
        self.user = accounts.create_account(self.data, "operator", ("exporter",), actor="test").account_id
        self.track = dict(track="101", camera_id="LAB", search_accounts=[self.user])
        self.device = dict(device_id="LAB_A", origin="https://nvr.test",
                           tracks=[self.track, dict(track="201", camera_id="OTHER")])
        self.settings = Settings(auth_mode="local", data_dir=self.data, nvr_devices=[self.device])
        self.query = _segment("101", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")

    def test_config_rejects_ambiguous_or_sensitive_entries(self):
        self.assertEqual(Settings().nvr_devices, ())
        for changes in (dict(adapter="unknown"), dict(origin="http://nvr.test"), dict(origin="https://a:b@nvr.test"),
                        dict(origin="https://nvr.test:abc"), dict(password="private"), dict(device_id="../A"),
                        dict(tracks=[self.track, self.track]), dict(tracks=[self.track | dict(track="01")]),
                        dict(tracks=[self.track | dict(search_accounts=["*"])])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Settings(nvr_devices=[self.device | changes])
        with self.assertRaises(ValueError):
            Settings(nvr_devices=[self.device, self.device])

    @patch("vwt_api.nvr_adapters.adapter_for")
    def test_search_selects_adapter_only_after_authorization(self, select):
        with self.assertRaises(PermissionError):
            catalog.search(self.settings, self.user, "LAB_A", replace(self.query, channel="201"))
        select.assert_not_called()
        result = catalog.search(self.settings, self.user, "LAB_A", self.query)
        select.assert_called_once_with(self.settings, self.settings.nvr_devices[0])
        select.return_value.search.assert_called_once_with(self.query)
        select.return_value.import_segment.assert_not_called()
        self.assertIs(result, select.return_value.search.return_value)

    @patch("vwt_api.hikvision_isapi.run")
    def test_catalog_and_search_are_account_scoped(self, run):
        track, = catalog.list_tracks(self.settings, self.user)
        self.assertEqual(asdict(track), dict(device_id="LAB_A", track="101", camera_id="LAB", can_import=False))
        other = accounts.create_account(self.data, "other", ("exporter",), actor="test").account_id
        for settings, user, device, channel in (
            (self.settings, other, "LAB_A", "101"),
            (self.settings, self.user, "LAB_B", "101"),
            (self.settings, self.user, "LAB_A", "201"),
            (self.settings.model_copy(update={"auth_mode": "dev"}), self.user, "LAB_A", "101"),
        ):
            with self.assertRaises(PermissionError):
                catalog.search(settings, user, device, replace(self.query, channel=channel))
        accounts.set_account_enabled(self.data, self.user, False, actor="test")
        with self.assertRaises(PermissionError):
            catalog.search(self.settings, self.user, "LAB_A", self.query)
        accounts.set_account_enabled(self.data, self.user, True, actor="test")
        accounts.set_account_roles(self.data, self.user, ("investigator",), actor="test")
        self.assertEqual(catalog.list_tracks(self.settings, self.user), ())
        run.assert_not_called()

    @patch("vwt_api.hikvision_isapi.run")
    def test_search_uses_fixed_device_and_runtime_credentials(self, run):
        with patch.dict(os.environ, {"VWT_NVR_LAB_A_USERNAME": "reader", "VWT_NVR_LAB_A_PASSWORD": ""}):
            self.assertEqual(catalog.search(self.settings, self.user, "LAB_A", self.query)["status"],
                             "credentials_unavailable")
            run.assert_not_called()
            os.environ["VWT_NVR_LAB_A_PASSWORD"] = "test-only"
            run.return_value = {"status": "search_complete", "items": []}
            self.assertEqual(catalog.search(self.settings, self.user, "LAB_A", self.query), run.return_value)
            run.assert_called_once_with("https://nvr.test/", "reader", "test-only", None, 30, self.query)
