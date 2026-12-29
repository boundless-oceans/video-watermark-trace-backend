import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts.linux_preflight import check
from vwt_api.config import Settings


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
