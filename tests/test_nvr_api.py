import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from vwt_api import accounts
from vwt_api.app import create_app
from vwt_api.config import Settings


TRACKS = "/api/v1/nvr/tracks"
SEARCH = "/api/v1/nvr/search"
QUERY = dict(device_id="LAB_A", track="101", start="2026-01-01T08:00:00.000+08:00", end="2026-01-01T00:01:00Z")


class NvrApiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        accounts.initialize_accounts(self.data)
        self.user, self.headers = self.account("alice", "exporter")
        _, self.other = self.account("bob", "exporter")
        _, self.viewer = self.account("viewer", "investigator")
        device = dict(device_id="LAB_A", origin="https://private.test",
                      tracks=[dict(track="101", camera_id="CAM", search_accounts=[self.user])])
        self.settings = Settings(data_dir=self.data, auth_mode="local", nvr_devices=[device])
        env = patch.dict(os.environ, {"VWT_NVR_LAB_A_USERNAME": "test", "VWT_NVR_LAB_A_PASSWORD": "fake"})
        env.start()
        self.addCleanup(env.stop)
        for key in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN"):
            os.environ.pop(key, None)
        with patch("vwt_api.app.load_settings", return_value=self.settings):
            self.client = TestClient(create_app())

    def account(self, name, role):
        user = accounts.create_account(self.data, name, (role,), actor="test").account_id
        token = accounts.issue_token(self.data, user, ttl_hours=1, actor="test")
        return user, {"Authorization": "Bearer " + token.token}

    def test_dev_account_cannot_query_devices(self):
        settings = self.settings.model_copy(update={"auth_mode": "dev"})
        with patch("vwt_api.app.load_settings", return_value=settings), \
                patch.dict(os.environ, {"VWT_DEV_EXPORT_TOKEN": "test-dev"}):
            client = TestClient(create_app())
        headers = {"Authorization": "Bearer test-dev"}
        for response in (client.get(TRACKS, headers=headers), client.post(SEARCH, headers=headers, json=QUERY)):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "local_account_required"))

    @patch("vwt_api.hikvision_isapi.run")
    def test_access_and_validation_before_device_query(self, run):
        for headers, status in [({}, 401), (self.viewer, 403)]:
            self.assertEqual(self.client.get(TRACKS, headers=headers).status_code, status)
            self.assertEqual(self.client.post(SEARCH, headers=headers, json=QUERY).status_code, status)
        self.assertEqual(self.client.get(TRACKS, headers=self.other).json(), {"tracks": []})
        for headers, query in [(self.other, QUERY), (self.headers, QUERY | dict(track="201"))]:
            response = self.client.post(SEARCH, headers=headers, json=query)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (404, "nvr_track_not_found"))
        for changes in [dict(start=123), dict(track=101), dict(start=QUERY["end"]), dict(start="2026-01-01T00:00:00"),
                        dict(start="2026-01-01T00:00:00.001Z"), dict(origin="https://elsewhere.test")]:
            response = self.client.post(SEARCH, headers=self.headers, json=QUERY | changes)
            self.assertEqual(response.status_code, 422)
        run.assert_not_called()

    @patch("vwt_api.hikvision_isapi.run")
    def test_read_only_and_filtered(self, run):
        catalog = self.client.get(TRACKS, headers=self.headers)
        self.assertEqual(catalog.json(), {"tracks": [dict(device_id="LAB_A", track="101", camera_id="CAM")]})
        self.assertIn("no-store", catalog.headers["cache-control"])
        for items in [[], [dict(start="2025-12-31T23:58:00Z", end=QUERY["end"])]]:
            run.return_value = dict(status="search_complete", track="101", items=items)
            response = self.client.post(SEARCH, headers=self.headers, json=QUERY)
            self.assertEqual(response.json(), dict(device_id="LAB_A", track="101", items=items))
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(run.call_args.args[-1].start.hour, 0)
            self.assertFalse(run.call_args.kwargs)

    @patch("vwt_api.hikvision_isapi.run")
    def test_device_failure_is_not_empty_or_login_failure(self, run):
        for reason in ["timeout", "http_401", "http_403", "search_limit"]:
            run.return_value = {"status": reason}
            response = self.client.post(SEARCH, headers=self.headers, json=QUERY)
            expected = (422, "nvr_search_limit") if reason == "search_limit" else (503, "nvr_unavailable")
            self.assertEqual((response.status_code, response.json()["error"]["code"]), expected)
            self.assertNotIn("private.test", response.text)

    def test_contract(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / "docs/openapi.json").read_text("utf-8"))
        for path, method in [(TRACKS, "get"), (SEARCH, "post")]:
            documented = contract["paths"][path][method]
            runtime = self.client.app.openapi()["paths"][path][method]
            self.assertEqual(documented["operationId"], runtime["operationId"])
            self.assertEqual(set(documented["responses"]), set(runtime["responses"]))
