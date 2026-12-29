"""Deployment policy is strict and does not change decoder selection."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError
from vwt_api.config import Settings, load_settings


class SettingsTests(unittest.TestCase):
    def test_expanding_inconclusive_export_samples_requires_explicit_boolean(self):
        self.assertFalse(Settings().export_expand_inconclusive)
        for invalid in ("true", 1, 0, None):
            with self.assertRaises(ValidationError):
                Settings(export_expand_inconclusive=invalid)

    def test_nvr_download_limit_is_bounded(self):
        self.assertEqual(Settings().nvr_download_limit_mib, 512)
        for invalid in (True, 0, -1, 513, "32"):
            with self.assertRaises(ValueError):
                Settings(nvr_download_limit_mib=invalid)

    def test_nvr_reserve_is_nonnegative_mib(self):
        self.assertEqual(Settings().nvr_disk_reserve_mib, 512)
        self.assertEqual(Settings(nvr_disk_reserve_mib=0).nvr_disk_reserve_mib, 0)
        for invalid in (-1, True, 1.5, "512"):
            with self.assertRaises(ValidationError):
                Settings(nvr_disk_reserve_mib=invalid)

    def test_outbox_limit_is_a_positive_integer(self):
        self.assertEqual(Settings().outbox_max_reports, 10000)
        self.assertEqual(Settings(outbox_max_reports=1).outbox_max_reports, 1)
        for value in (0, -1, True, 1.2, "10"):
            with self.assertRaises(ValidationError):
                Settings(outbox_max_reports=value)

    def test_authentication_mode_is_explicit_and_defaults_to_dev(self):
        self.assertEqual(Settings().auth_mode, "dev")
        self.assertEqual(Settings(auth_mode="local").auth_mode, "local")
        for invalid in ("LOCAL", "auto", "", True, None, 0):
            with self.subTest(value=invalid), self.assertRaises(ValidationError):
                Settings(auth_mode=invalid)

    def test_credential_lifetime_is_a_strict_positive_config_value(self):
        self.assertEqual(Settings().auth_token_ttl_hours, 24)
        self.assertEqual(Settings(auth_token_ttl_hours=3).auth_token_ttl_hours, 3)
        for invalid in (0, -1, True, 1.5, "24", None):
            with self.subTest(value=invalid), self.assertRaises(ValidationError):
                Settings(auth_token_ttl_hours=invalid)

    def test_cache_defaults_and_cpu_only_policy(self):
        self.assertFalse(Settings().videoseal_experimental_cpu_cache)
        self.assertEqual(Settings().embed_watermark_profile, 'videoseal-repeat32-v1')
        self.assertEqual(Settings(videoseal_device='cpu', videoseal_experimental_cpu_cache=True)
                         .embed_watermark_profile, 'videoseal-repeat32-cpu-cache-experimental-v1')
        with self.assertRaises(ValidationError):
            Settings(videoseal_experimental_cpu_cache=True)
        for invalid in ('false', 'true', 0, 1, None, 0.5):
            with self.subTest(value=invalid), self.assertRaises(ValidationError):
                Settings(videoseal_device='cpu', videoseal_experimental_cpu_cache=invalid)

    def test_yaml_cache_setting_keeps_existing_environment_overrides(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.yml'
            config.write_text('videoseal_device: cpu\nvideoseal_experimental_cpu_cache: true\n', encoding='utf-8')
            with patch.dict(os.environ, {'VWT_CONFIG': str(config), 'VWT_DATA_DIR': str(root / 'override'),
                                         'VWT_FFMPEG': 'custom-ffmpeg', 'VWT_FFPROBE': 'custom-ffprobe',
                                         'VWT_VIDEOSEAL_MODEL': str(root / 'weights')}):
                settings = load_settings()
                self.assertEqual(settings.data_dir, (root / 'override').resolve())
                self.assertEqual(settings.ffmpeg, 'custom-ffmpeg')
                self.assertEqual(settings.ffprobe, 'custom-ffprobe')
                self.assertEqual(settings.videoseal_model, root / 'weights')
                self.assertEqual(settings.embed_watermark_profile, 'videoseal-repeat32-cpu-cache-experimental-v1')
