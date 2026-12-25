import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from vwt_api import hikvision_probe as sdk


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.lib = Mock()
        self.lib.NET_DVR_GetSDKBuildVersion.return_value = 0x80000123
        self.lib.NET_DVR_GetLastError.return_value = 41

    def test_offline_only(self):
        self.assertEqual(sdk.inspect_sdk(self.lib), {
            "status": "sdk_ready", "sdk_build_raw": "0x80000123", "missing": [],
        })
        self.lib.NET_DVR_Cleanup.assert_called_once_with()
        self.lib.NET_DVR_Login_V40.assert_not_called()

    def test_init_and_cleanup_failure(self):
        self.lib.NET_DVR_Init.return_value = 0
        self.assertEqual(sdk.inspect_sdk(self.lib), {"status": "init_failed", "sdk_error": 41})
        self.lib.NET_DVR_Cleanup.assert_not_called()
        self.lib.NET_DVR_Init.return_value = 1
        self.lib.NET_DVR_Cleanup.return_value = 0
        self.assertEqual(sdk.inspect_sdk(self.lib)["status"], "cleanup_failed")

    def test_missing_export(self):
        del self.lib.NET_DVR_FindNextFile_V40
        result = sdk.inspect_sdk(self.lib)
        self.assertEqual(result["status"], "missing_device_exports")
        self.assertEqual(result["missing"], ["NET_DVR_FindNextFile_V40"])
        self.lib.NET_DVR_Cleanup.assert_called_once_with()
        del self.lib.NET_DVR_Cleanup
        self.assertEqual(sdk.inspect_sdk(self.lib)["status"], "missing_export")
        self.lib.NET_DVR_Init.assert_called_once_with()

    def test_cleanup_after_exception(self):
        self.lib.NET_DVR_GetSDKBuildVersion.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            sdk.inspect_sdk(self.lib)
        self.lib.NET_DVR_Cleanup.assert_called_once_with()

    @patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True)
    @patch.object(sdk.sys, "platform", "win32")
    @patch.object(sdk.sysconfig, "get_platform", return_value="win-amd64")
    @patch.object(sdk.subprocess, "run")
    def test_process_failures_and_config(self, run, _platform):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            self.assertEqual(sdk.probe(None, 1)["status"], "not_configured")
            self.assertEqual(sdk.probe(Path("relative"), 1)["status"], "invalid_directory")
            self.assertEqual(sdk.probe(folder, 1)["status"], "dll_not_found")
            run.assert_not_called()
            main = folder / "HCNetSDK.dll"
            core = folder / "HCCore.dll"
            main.touch()
            self.assertEqual(sdk.probe(folder, 1)["status"], "invalid_dll_header")
            prefix = b"MZ".ljust(60, b"\0") + (64).to_bytes(4, "little") + b"PE\0\0"
            main.write_bytes(prefix + b"\x64\x86")
            self.assertEqual(sdk.probe(folder, 1), {"status": "dll_not_found", "library": "HCCore.dll"})
            core.write_bytes(prefix + b"\x4c\x01")
            self.assertEqual(sdk.probe(folder, 1), {
                "status": "architecture_mismatch", "library": "HCCore.dll",
                "python_platform": "win-amd64", "dll_platform": "win32",
            })
            run.assert_not_called()
            core.write_bytes(main.read_bytes())
            run.side_effect = subprocess.TimeoutExpired("probe", 1)
            self.assertEqual(sdk.probe(folder, 1)["status"], "timeout")
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 1, b"private")
            self.assertEqual(sdk.probe(folder, 1)["status"], "probe_failed")
            run.return_value = subprocess.CompletedProcess([], 0, b'noise\nVWT_SDK_RESULT={"status":"sdk_ready"}')
            output = StringIO()
            config = folder / "test.yml"
            config.write_text("probe_timeout_seconds: 7", encoding="utf-8")
            with patch.dict(os.environ, VWT_CONFIG=str(config), VWT_HCNET_SDK_DIR=str(folder),
                            VWT_TERMINAL_TOKEN="secret"), redirect_stdout(output):
                self.assertEqual(sdk.main([]), 0)
            self.assertFalse(json.loads(output.getvalue())["device_verified"])
            self.assertEqual(run.call_args.kwargs["timeout"], 7)
            self.assertNotIn("VWT_TERMINAL_TOKEN", run.call_args.kwargs["env"])

