import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from scripts import mock_nvr as sim
from vwt_api import accounts, hikvision_isapi, nvr_jobs
from vwt_api.app import create_app
from vwt_api.config import Settings


class MockNvrTests(unittest.TestCase):
    def test_trace_requires_both_recording_boundaries(self):
        source = dict(starts_at="2026-01-01T08:00:00+08:00", ends_at=sim.END)
        self.assertTrue(sim.matches_window(source, sim.START, sim.END))
        for change in (dict(starts_at=sim.END), dict(ends_at=sim.START),
                       dict(ends_at=None), dict(starts_at="2026-01-01T08:00:00")):
            with self.subTest(change=change):
                self.assertFalse(sim.matches_window(source | change, sim.START, sim.END))

    def test_incompatible_ffmpeg_stops_before_serving(self):
        settings = Settings(videoseal_model=Path(__file__).resolve())
        with (patch("sys.argv", ["mock_nvr", "--self-test", "--watermark"]),
              patch.object(sim, "load_settings", return_value=settings),
              patch.object(sim.subprocess, "run") as run, patch.object(sim, "serve") as serve,
              patch("sys.stdout", new_callable=io.StringIO) as output,
              patch.dict("sys.modules", {"torch": object()})):
            run.return_value.returncode = 1
            self.assertEqual(sim.main(), 1)
            self.assertIn("-fps_mode", output.getvalue())
            serve.assert_not_called()

    def test_missing_torch_stops_before_generating_video(self):
        settings = Settings(videoseal_model=Path(__file__).resolve())
        with (patch("sys.argv", ["mock_nvr", "--self-test", "--watermark", "--visible"]),
              patch.object(sim, "load_settings", return_value=settings),
              patch.object(sim.subprocess, "run") as run,
              patch("sys.stderr", new_callable=io.StringIO) as output,
              patch.dict("sys.modules", {"torch": None}),
              self.assertRaises(SystemExit) as error):
            sim.main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("PyTorch", output.getvalue())
        run.assert_not_called()

    def test_watermark_failure_is_not_reported_as_success(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            settings = Settings(data_dir=root / "untouched", videoseal_model=root / "fixture.jit")
            with (sim.serve(root, b"fixture") as (origin, ca),
                  patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
                  patch.object(sim, "verify_export", return_value="trace_mismatch") as verify,
                  patch("sys.stdout", new_callable=io.StringIO) as output):
                result = sim.self_test(root, origin, ca, settings, watermark=True, visible=True)
            self.assertTrue(verify.call_args.kwargs["visible"])
            self.assertEqual(result, 1)
            isolated = verify.call_args.args[1]
            self.assertEqual(isolated.data_dir, root / "data")
            self.assertEqual(isolated.videoseal_model, settings.videoseal_model)
            self.assertEqual(isolated.videoseal_device, "cpu")
            self.assertFalse(settings.data_dir.exists())
            self.assertIn("trace_mismatch", output.getvalue())
            self.assertNotIn("watermark_verified", output.getvalue())

    def test_self_test_isolated_from_existing_configuration(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real_data = root / "must-not-touch"
            env = {"VWT_DATA_DIR": str(real_data), "VWT_DEV_EXPORT_TOKEN": "sentinel",
                   "VWT_NVR_SIM_PASSWORD": "sentinel"}
            with (sim.serve(root, b"fixture") as (origin, ca), patch.dict(os.environ, env),
                  patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
                  patch("sys.stdout", new_callable=io.StringIO) as output):
                result = sim.self_test(root, origin, ca, Settings(data_dir=real_data))
                self.assertEqual(result, 0, output.getvalue())
                self.assertFalse(real_data.exists())
                self.assertEqual({k: os.environ[k] for k in env}, env)
                results = [json.loads(line) for line in output.getvalue().splitlines()]
                self.assertEqual(results[-1]["status"], "api_check_complete")
                self.assertFalse(results[-1]["export_granted"])
                self.assertEqual(len({row["recording_id"] for row in results[-3:]}), 1)
                self.assertEqual(len(list((root / "library").iterdir())), 1)

    def test_chunked_loopback_import(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, clear=False):
            root = Path(tmp).resolve()
            with sim.serve(root, b"fixture", chunked=True) as (origin, ca):
                self.check_import(root, origin, ca)

    def test_missing_final_chunk_does_not_register_partial_media(self):
        reply = sim.Handler.reply

        def truncated(handler, code, data=b"", mime="application/xml"):
            if mime != "video/mp4":
                return reply(handler, code, data, mime)
            handler.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                                b"10000\r\n" + b"x" * 65536 + b"\r\n")
            handler.close_connection = True

        with TemporaryDirectory() as tmp, patch.object(sim.Handler, "reply", truncated):
            root = Path(tmp).resolve()
            library = root / "library"
            library.mkdir()
            settings = Settings(data_dir=root / "data", recordings_root=library)
            query = hikvision_isapi.Segment("101", hikvision_isapi._time(sim.START), hikvision_isapi._time(sim.END))
            with sim.serve(root, b"fixture") as (origin, ca), patch("vwt_api.assets.probe_video") as probe:
                result = hikvision_isapi.run(origin, sim.USER, sim.PASSWORD, ca, 5, query,
                                             import_settings=settings, camera="SIM-01")
                self.assertEqual(result, {"stage": "download", "status": "incomplete_response"})
                probe.assert_not_called()
                self.assertEqual(list(library.iterdir()), [])
                self.assertFalse(any(item.is_dir() for item in settings.data_dir.iterdir()))

    def test_loopback_search_and_import(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, clear=False):
            root = Path(tmp).resolve()
            with sim.serve(root, b"fixture") as (origin, ca):
                self.assertTrue(origin.startswith("https://127.0.0.1:"))
                wrong = hikvision_isapi.run(origin, sim.USER, "wrong", ca, 5)
                self.assertEqual(wrong["status"], "http_401")
                self.assertEqual(hikvision_isapi.run(origin, sim.USER, sim.PASSWORD, ca, 5)["input_ids"], [1])
                self.check_import(root, origin, ca)

    def check_import(self, root, origin, ca):
        data = root / "data"
        library = root / "library"
        library.mkdir()
        accounts.initialize_accounts(data)
        user = accounts.create_account(data, "tester", ("exporter",), actor="test").account_id
        token = accounts.issue_token(data, user, ttl_hours=1, actor="test")
        track = dict(track="101", camera_id="SIM-01", search_accounts=[user], import_accounts=[user])
        device = dict(device_id="SIM", origin=origin, ca=ca, tracks=[track])
        settings = Settings(data_dir=data, recordings_root=library, auth_mode="local", nvr_devices=[device])
        os.environ.pop("VWT_DEV_EXPORT_TOKEN", None)
        os.environ.pop("VWT_DEV_INVESTIGATOR_TOKEN", None)
        os.environ.update(VWT_NVR_SIM_USERNAME=sim.USER, VWT_NVR_SIM_PASSWORD=sim.PASSWORD)
        with patch("vwt_api.app.load_settings", return_value=settings), TestClient(create_app()) as client:
            client.headers["Authorization"] = "Bearer " + token.token
            base = "/api/v1/nvr"
            self.assertTrue(client.get(base + "/tracks").json()["tracks"][0]["can_import"])
            query = dict(device_id="SIM", track="101", start=sim.END, end="2026-01-01T00:01:00Z")
            self.assertEqual(client.post(base + "/search", json=query).json()["items"], [])
            query["start"] = "2026-01-01T08:00:01+08:00"
            matches = client.post(base + "/search", json=query).json()["items"]
            self.assertEqual(matches, [dict(start=sim.START, end=sim.END)])
            submitted = client.post(base + "/imports", json=query | matches[0])
            self.assertEqual(submitted.status_code, 202)
            path = base + "/imports/" + submitted.json()["job_id"]
            self.assertEqual(client.get(path).json()["status"], "queued")
            with patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
                self.assertTrue(nvr_jobs.process_next(settings))
            state = client.get(path).json()
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(state["received_bytes"], len(b"fixture"))
            self.assertEqual(state["total_bytes"], len(b"fixture"))
            self.assertEqual(client.get("/api/v1/recordings").json(), {"recordings": []})
            self.assertEqual(next(library.iterdir()).read_bytes(), b"fixture")
