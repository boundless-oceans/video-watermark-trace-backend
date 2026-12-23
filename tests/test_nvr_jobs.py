import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from vwt_api import accounts, hikvision_isapi as api, nvr_jobs, recordings, worker
from vwt_api.config import Settings
from vwt_api.nvr import _segment
from vwt_api.storage import open_database


class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.data = root / "data"
        self.library = root / "library"
        self.library.mkdir()
        recordings.initialize_recordings(self.data)
        nvr_jobs.initialize(self.data)
        self.user = accounts.create_account(self.data, "test", ("exporter",), actor="test").account_id
        self.track = dict(track="101", camera_id="LAB", search_accounts=[self.user], import_accounts=[self.user])
        self.query = _segment("101", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")
        self.settings = self.config()

    def config(self, origin="https://nvr.test", **changes):
        device = dict(device_id="A", origin=origin, tracks=[self.track | changes])
        return Settings(data_dir=self.data, auth_mode="local", recordings_root=self.library,
                        nvr_devices=[device], videoseal_model=Path("unused"))

    def submit(self):
        return nvr_jobs.submit(self.settings, self.user, "A", self.query)

    def get(self, job):
        return nvr_jobs.get(self.data, self.user, job)

    def test_import_requires_explicit_grant_and_rechecks_owner(self):
        with self.assertRaises(ValueError):
            self.config(search_accounts=[])
        with self.assertRaises(PermissionError):
            nvr_jobs.submit(self.config(import_accounts=[]), self.user, "A", self.query)
        job = self.submit()
        self.assertEqual(job, self.submit())
        self.assertIsNone(nvr_jobs.get(self.data, "other", job))
        accounts.set_account_enabled(self.data, self.user, False, actor="test")
        with patch.object(api, "run") as run:
            self.assertTrue(nvr_jobs.process_next(self.settings))
            run.assert_not_called()
        self.assertEqual(self.get(job)["error_code"], "import_forbidden")

    def test_existing_queue_preserved_with_explicit_adapter(self):
        job = self.submit()
        device = self.settings.nvr_devices[0]
        self.assertEqual(device.adapter, "hikvision_isapi")
        explicit = Settings(data_dir=self.data, auth_mode="local", recordings_root=self.library,
                            nvr_devices=[device.model_dump() | {"adapter": "hikvision_isapi"}])
        self.assertEqual(nvr_jobs.submit(explicit, self.user, "A", self.query), job)
        with patch("vwt_api.nvr_adapters.adapter_for") as select:
            adapter = select.return_value
            adapter.source_id = device.origin
            adapter.import_segment.return_value = {"status": "credentials_unavailable"}
            nvr_jobs.process_next(explicit)
            adapter.import_segment.assert_called_once()
            self.assertEqual(adapter.import_segment.call_args.kwargs["camera"], "LAB")
            self.assertEqual(self.get(job)["error_code"], "credentials_unavailable")

    def test_adapter_source_change_blocks_queued_download(self):
        job = self.submit()
        with patch("vwt_api.nvr_adapters.adapter_for") as select:
            select.return_value.source_id = "different-source"
            nvr_jobs.process_next(self.settings)
            select.return_value.import_segment.assert_not_called()
        self.assertEqual(self.get(job)["error_code"], "source_changed")

    def test_changed_configuration_does_not_redirect_download(self):
        for settings in (self.config(origin="https://other.test"), self.config(camera_id="OTHER")):
            job = self.submit()
            with patch.object(api, "run") as run:
                nvr_jobs.process_next(settings)
                run.assert_not_called()
            self.assertEqual(self.get(job)["error_code"], "source_changed")

    def test_interrupted_transfer_restarts_from_zero(self):
        job = self.submit()
        with open_database(self.data) as db, db:
            db.execute("UPDATE nvr_jobs SET status='running', received_bytes=5, total_bytes=10")
        self.assertEqual(nvr_jobs.recover(self.data), 1)
        state = self.get(job)
        self.assertEqual((state["status"], state["received_bytes"], state["total_bytes"]), ("queued", 0, None))
        with patch.dict(os.environ, {"VWT_NVR_A_PASSWORD": ""}):
            nvr_jobs.process_next(self.settings)
        self.assertEqual(self.get(job)["error_code"], "credentials_unavailable")
        self.assertEqual(nvr_jobs.recover(self.data), 0)

    def test_worker_import_and_repeat_use_existing_library_without_grant(self):
        def respond(request):
            self.assertEqual(request.url.path, api.DOWNLOAD)
            self.assertEqual(self.get(job)["status"], "running")
            return httpx.Response(200, headers={"Content-Length": "5"}, stream=httpx.ByteStream(b"video"))

        def probe(*args, **kwargs):
            state = self.get(job)
            self.assertEqual((state["status"], state["received_bytes"], state["total_bytes"]), ("running", 5, 5))
            return "mp4", "h264"

        ids = []
        for reused in (False, True):
            job = self.submit()
            client = httpx.Client(base_url="https://nvr.test", transport=httpx.MockTransport(respond))
            with (patch.dict(os.environ, {"VWT_NVR_A_USERNAME": "reader", "VWT_NVR_A_PASSWORD": "fake"}),
                  patch.object(httpx, "Client", return_value=client),
                  patch.object(api, "_search", return_value={self.query: {"rtsp://nvr.test/Streaming/tracks/101"}}),
                  patch("vwt_api.assets.probe_video", side_effect=probe),
                  patch.object(worker, "load_videoseal_engine"), patch.object(worker, "log_event"),
                  patch.object(worker.shutil, "which", side_effect=lambda name: name)):
                worker.run_worker(self.settings, once=True)
            state = self.get(job)
            self.assertEqual((state["status"], state["reused"]), ("succeeded", reused))
            ids.append(state["recording_id"])
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(list(self.library.iterdir())), 1)
        self.assertEqual(recordings.list_recordings(self.data, self.user), ())
        self.assertEqual(recordings.list_playback_recordings(self.data, self.user), ())
