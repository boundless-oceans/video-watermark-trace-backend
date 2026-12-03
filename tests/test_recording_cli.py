import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api import accounts, recordings


class RecordingCliTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(__file__).resolve().parents[1]
        scratch = self.repo / "test-media"
        scratch.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "录像原片"
        self.root.mkdir()
        self.path = self.root / "测试.mp4"
        self.path.write_bytes(b"original unchanged")
        self.data = base / "data"
        self.config = base / "config.yml"
        self.env = dict(os.environ, VWT_CONFIG=str(self.config), VWT_DATA_DIR=str(self.data),
                        PYTHONIOENCODING="utf-8")
        self.register = ("register", self.path.name, "--camera", "机位一",
                         "--start", "2026-12-03T10:00:00+08:00",
                         "--end", "2026-12-03T10:00:03+08:00")

    def configure(self, root):
        self.config.write_text(json.dumps({"recordings_root": root}), encoding="utf-8")

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, "-m", "vwt_api.recording_cli", *args],
                                cwd=self.repo, env=self.env, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if code == 0 else result

    def test_register_grant_and_revoke_using_same_data_directory(self):
        self.configure(str(self.root))
        entry = self.cli(*self.register)
        self.assertEqual(entry["camera_id"], "机位一")
        self.assertEqual(entry["starts_at"], "2026-12-03T02:00:00Z")
        self.assertNotIn("path", entry)
        person = accounts.create_account(self.data, "操作员", ("exporter",), actor="test")
        self.assertEqual(recordings.list_recordings(self.data, person.account_id), ())
        self.cli("grant", entry["recording_id"], person.account_id)
        self.assertEqual(recordings.list_recordings(self.data, person.account_id)[0].recording_id,
                         entry["recording_id"])
        self.cli("revoke", entry["recording_id"], person.account_id)
        self.assertEqual(recordings.list_recordings(self.data, person.account_id), ())
        self.assertEqual(self.path.read_bytes(), b"original unchanged")

    def test_missing_configuration_and_uninitialized_grants_fail(self):
        self.configure(None)
        self.cli(*self.register, code=1)
        self.assertFalse(self.data.exists())
        self.configure(str(self.root))
        self.cli("grant", "0" * 32, "1" * 32, code=1)
        self.assertFalse(self.data.exists())

    def test_invalid_times_and_paths_do_not_disclose_paths(self):
        self.configure(str(self.root))
        invalid_time = (*self.register[:-1], "2026-12-03T10:00:03")
        self.cli(*invalid_time, code=1)
        result = self.cli("register", str(self.path), *self.register[2:], code=1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(str(self.path), result.stderr)
