import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from vwt_api import accounts, nvr_jobs
from vwt_api.app import create_app
from vwt_api.config import Settings


TRACKS = "/api/v1/nvr/tracks"
SEARCH = "/api/v1/nvr/search"
IMPORTS = "/api/v1/nvr/imports"
QUERY = dict(device_id="LAB_A", track="101", start="2026-01-01T08:00:00.000+08:00", end="2026-01-01T00:01:00Z")


class NvrApiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        accounts.initialize_accounts(self.data)
        self.user, self.headers = self.account("alice", "exporter")
        other_id, self.other = self.account("bob", "exporter")
        _, self.viewer = self.account("viewer", "investigator")
        device = dict(device_id="LAB_A", origin="https://private.test",
                      tracks=[dict(track="101", camera_id="CAM", search_accounts=[self.user, other_id],
                                   import_accounts=[self.user])])
        library = self.data.parent / "library"
        library.mkdir()
        self.settings = Settings(data_dir=self.data, auth_mode="local", nvr_devices=[device], recordings_root=library)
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
        for response in (client.get(TRACKS, headers=headers), client.post(SEARCH, headers=headers, json=QUERY),
                         client.post(IMPORTS, headers=headers, json=QUERY),
                         client.get(IMPORTS + "/" + "0"*32, headers=headers)):
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (403, "local_account_required"))

    @patch("vwt_api.hikvision_isapi.run")
    def test_access_and_validation_before_device_query(self, run):
        for headers, status in [({}, 401), (self.viewer, 403)]:
            self.assertEqual(self.client.get(TRACKS, headers=headers).status_code, status)
            self.assertEqual(self.client.post(SEARCH, headers=headers, json=QUERY).status_code, status)
        self.assertFalse(self.client.get(TRACKS, headers=self.other).json()["tracks"][0]["can_import"])
        for headers, query in [(self.other, QUERY | dict(device_id="OTHER")), (self.headers, QUERY | dict(track="201"))]:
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
        self.assertEqual(catalog.json(), {"tracks": [dict(device_id="LAB_A", track="101", camera_id="CAM", can_import=True)]})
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

    @patch("vwt_api.hikvision_isapi.run")
    def test_submit_poll_and_finish(self, run):
        accepted = self.client.post(IMPORTS, headers=self.headers, json=QUERY)
        self.assertEqual(accepted.status_code, 202)
        self.assertIn("no-store", accepted.headers["cache-control"])
        self.assertEqual(self.client.post(IMPORTS, headers=self.headers, json=QUERY).json(), accepted.json())
        path = IMPORTS + "/" + accepted.json()["job_id"]
        queued = self.client.get(path, headers=self.headers)
        self.assertIn("no-store", queued.headers["cache-control"])
        self.assertEqual(queued.json(), accepted.json() | dict(status="queued", received_bytes=0, total_bytes=None,
                                                              recording_id=None, reused=None, error_code=None))
        for headers, code in [({}, 401), (self.viewer, 403), (self.other, 404)]:
            self.assertEqual(self.client.get(path, headers=headers).status_code, code)
            self.assertEqual(self.client.post(IMPORTS, headers=headers, json=QUERY).status_code, code)
        run.assert_not_called()

        def download(*args, progress, **kwargs):
            progress(500, 500, 1)
            state = self.client.get(path, headers=self.headers).json()
            self.assertEqual((state["status"], state["received_bytes"], state["total_bytes"]), ("running", 500, 500))
            self.assertIsNone(state["recording_id"])
            return dict(status="import_complete", recording_id="a"*32, reused=False)

        run.side_effect = download
        self.assertTrue(nvr_jobs.process_next(self.settings))
        state = self.client.get(path, headers=self.headers).json()
        self.assertEqual((state["status"], state["recording_id"], state["reused"]), ("succeeded", "a"*32, False))
        with TestClient(self.client.app) as refreshed:
            self.assertEqual(refreshed.get(path, headers=self.headers).json(), state)
        self.assertFalse(nvr_jobs.process_next(self.settings))

    def test_import_validation_and_errors(self):
        for change in [dict(end=QUERY["start"]), dict(account_id=self.user), dict(camera_id="OTHER")]:
            self.assertEqual(self.client.post(IMPORTS, headers=self.headers, json=QUERY | change).status_code, 422)
        self.assertEqual(self.client.get(IMPORTS + "/invalid", headers=self.headers).status_code, 422)
        for reason, expected in [("http_401", "nvr_unavailable"), ("insufficient_disk_space", "insufficient_disk_space")]:
            job = self.client.post(IMPORTS, headers=self.headers, json=QUERY).json()["job_id"]
            with patch("vwt_api.hikvision_isapi.run", return_value={"status": reason}):
                nvr_jobs.process_next(self.settings)
            response = self.client.get(IMPORTS + "/" + job, headers=self.headers)
            self.assertEqual((response.status_code, response.json()["status"], response.json()["error_code"]),
                             (200, "failed", expected))

    def test_contract(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / "docs/openapi.json").read_text("utf-8"))
        for path, method in [(TRACKS, "get"), (SEARCH, "post"), (IMPORTS, "post"), (IMPORTS+"/{job_id}", "get")]:
            documented = contract["paths"][path][method]
            runtime = self.client.app.openapi()["paths"][path][method]
            self.assertEqual(documented["operationId"], runtime["operationId"])
            self.assertEqual(set(documented["responses"]), set(runtime["responses"]))
