import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from io import StringIO
from unittest.mock import call, patch

from scripts.linux_preflight import check, check_timeline, main
from vwt_api.config import Settings
from vwt_watermark.timeline import VideoTimeline


@patch.dict(os.environ, {}, clear=True)
class PreflightTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.data = self.root / "data"
        self.library = self.root / "library"
        self.data.mkdir()
        self.library.mkdir()
        self.settings = Settings(data_dir=self.data, recordings_root=self.library, auth_mode="local")

    @patch("scripts.linux_preflight.check")
    @patch("scripts.linux_preflight.load_settings")
    def test_default_checks_both_but_service_can_select_one(self, load, run):
        load.return_value = self.settings
        for args, roles in (([], ["api", "worker"]), (["api"], ["api"]), (["worker"], ["worker"])):
            with self.subTest(args=args), patch("sys.argv", ["preflight", *args]):
                run.reset_mock()
                self.assertEqual(main(), 0)
                self.assertEqual(run.call_args_list, [call(self.settings, role) for role in roles])

    @patch("sys.argv", ["preflight"])
    @patch("scripts.linux_preflight.load_settings")
    @patch("scripts.linux_preflight.check", side_effect=[None, ValueError("setts")])
    def test_worker_failure_fails_combined_check(self, run, load):
        with patch("sys.stderr", new_callable=StringIO) as errors:
            self.assertEqual(main(), 1)
            self.assertIn("worker 预检失败 setts", errors.getvalue())

    @patch("scripts.linux_preflight.probe_timeline")
    @patch("scripts.linux_preflight.subprocess.run")
    @patch("scripts.linux_preflight.video_encoder")
    @patch("scripts.linux_preflight.probe_video")
    def test_timeline_checks_spacing_and_final_duration(self, probe, encoder, run, timeline):
        probe.return_value.frame_bytes = 12
        tools = {"ffprobe": "ffprobe", "ffmpeg": "ffmpeg"}
        variable = VideoTimeline(1000, (0, 40, 120), 40)
        constant = VideoTimeline(30000, (9000, 10001, 11002), 17)
        timeline.side_effect = [variable, constant]
        check_timeline(self.root, tools)
        self.assertEqual(run.call_args.kwargs["input"], bytes(36))
        self.assertEqual([c.kwargs["timeline"] for c in encoder.call_args_list], [variable, constant])
        timeline.side_effect = [variable, VideoTimeline(30000, constant.timestamps, 1001)]
        with self.assertRaisesRegex(ValueError, "constant"):
            check_timeline(self.root, tools)
        timeline.side_effect = None
        for result in (VideoTimeline(1000, (0, 40, 80), 40), VideoTimeline(1000, (0, 40, 120), 80)):
            timeline.return_value = result
            with self.assertRaisesRegex(ValueError, "帧时间戳"):
                check_timeline(self.root, tools)

    def test_dev_credentials_are_refused(self):
        with self.assertRaisesRegex(ValueError, "local"):
            check(self.settings.model_copy(update={"auth_mode": "dev"}), "api")
        with patch.dict(os.environ, VWT_DEV_EXPORT_TOKEN="test"), self.assertRaisesRegex(ValueError, "local"):
            check(self.settings, "api")

    def test_library_cannot_overlap_data(self):
        with self.assertRaises(ValueError):
            check(self.settings.model_copy(update={"recordings_root": self.data}), "worker")

    @patch("scripts.linux_preflight.shutil.which", return_value="tool")
    @patch("scripts.linux_preflight.subprocess.run")
    def test_worker_rejects_damaged_checkpoint_before_encoding(self, run, which):
        model = self.root / "model.jit"
        model.write_bytes(b"truncated")
        font = self.root / "font.ttf"
        font.touch()
        settings = self.settings.model_copy(update={"videoseal_model": model, "visible_watermark_font": font})
        with self.assertRaisesRegex(ValueError, "videoseal_model.*y_256b_img"):
            check(settings, "worker")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(model.read_bytes(), b"truncated")

    @patch("scripts.linux_preflight.shutil.which", return_value=None)
    def test_missing_tool(self, which):
        with self.assertRaisesRegex(ValueError, "ffprobe"):
            check(self.settings, "api")

    @patch("scripts.linux_preflight.shutil.which", return_value="tool")
    @patch("scripts.linux_preflight.subprocess.run")
    def test_api_does_not_load_worker_model(self, run, which):
        check(self.settings, "api")
        self.assertEqual(run.call_count, 2)
        with self.assertRaisesRegex(ValueError, "videoseal_model"):
            check(self.settings, "worker")
        self.assertEqual(list(self.data.iterdir()), [])
        self.assertEqual(list(self.library.iterdir()), [])
