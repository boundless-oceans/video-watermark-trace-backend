import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import process_identity as identity


class ProcessIdentityTests(unittest.TestCase):
    def test_reused_pid_and_inaccessible_process_are_unknown(self):
        first = identity.Snapshot(42, 100, b"private")
        with patch.object(identity, "_read", return_value=identity.Snapshot(42, 101, b"private")):
            self.assertEqual(identity.recheck(first), "instance_changed")
        with patch.object(identity, "_read", side_effect=PermissionError()):
            self.assertEqual(identity.recheck(first), "unavailable")
        with patch.object(identity, "_read", return_value=identity.Snapshot(42, 100, b"other")):
            self.assertEqual(identity.recheck(first), "account_changed")
        self.assertNotIn("private", repr(first))

    @unittest.skipUnless(sys.platform == "win32", "Windows process token")
    def test_registered_child_copies_then_exits(self):
        with TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "source.bin", Path(tmp) / "copy.bin"
            source.write_bytes(b"synthetic" * 4096)
            with subprocess.Popen([sys.executable, "-m", "vwt_api.etw_copy_child"],
                                  stdin=subprocess.PIPE) as child:
                before = identity._read(child.pid)
                self.assertEqual(identity.recheck(before), "consistent")
                request = [str(source), str(target), source.stat().st_size]
                child.communicate(json.dumps(request).encode() + b"\n", timeout=10)
                self.assertEqual(child.returncode, 0)
                self.assertEqual(target.read_bytes(), source.read_bytes())
                self.assertEqual(identity.recheck(before), "unavailable")

    @unittest.skipUnless(sys.platform == "win32", "Windows process token")
    def test_self_test_only_emits_status(self):
        result = subprocess.run([sys.executable, "-m", "vwt_api.process_identity", "--self-test"],
                                capture_output=True, text=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout), {
            "same_account": True, "live_check": "consistent",
            "after_exit": "unavailable", "attribution_verified": False,
        })
