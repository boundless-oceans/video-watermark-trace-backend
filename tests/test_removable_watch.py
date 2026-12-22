import argparse
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from vwt_api import removable_watch as monitor


class RemovableWatchTests(unittest.TestCase):
    def test_remote_mode_no_database_and_retry_same_payload(self):
        token = "vwt_terminal_" + "1" * 32 + "." + "a" * 43
        events = []
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "scope"
            folder.mkdir()
            (folder / "private.bin").write_bytes(b"synthetic")
            (folder / "empty").touch()

            def watch(directory, report, *, recursive, should_stop, matcher):
                self.assertTrue(recursive)
                with patch("vwt_api.file_watch.time.monotonic") as clock:
                    for i, name in enumerate(("empty", "private.bin", "private.bin")):
                        clock.return_value = i
                        matcher.notify({"name_id": str(bool(i)), "event": "modified"}, name)
                        clock.return_value = i + 0.6
                        matcher.poll(report)

            response = Mock(status=204)
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            with (patch.dict(os.environ, VWT_TERMINAL_TOKEN=token),
                  patch.object(monitor, "load_settings", side_effect=AssertionError),
                  patch.object(monitor, "mounted_volume", side_effect=[tmp + os.sep, KeyboardInterrupt]),
                  patch.object(monitor, "watch", watch), patch.object(monitor.time, "sleep"),
                  patch.object(monitor, "_request", side_effect=[TimeoutError(), response]) as request,
                  self.assertRaises(KeyboardInterrupt)):
                monitor.follow("F:", lambda **e: events.append(e), match_exports="scope",
                               report_to="https://example.test/")
            first, retry = request.call_args_list
            self.assertEqual(first, retry)
            self.assertEqual(first.args[:3], ("https://example.test", "/api/v1/terminal-observations", token))
            body = json.loads(first.args[3])
            self.assertEqual(set(body), {"report_id", "observed_at", "fingerprint_prefix", "size_bytes", "sha256"})
            self.assertEqual(body["sha256"], hashlib.sha256(b"synthetic").hexdigest())
            accepted, = [e for e in events if e["event"] == "observation_accepted"]
            self.assertEqual(accepted["report_id"], body["report_id"])
            for secret in (token, "private.bin", body["sha256"], "export_match", "observation_saved"):
                self.assertNotIn(secret, str(events))

    def test_remote_invalid_credentials_and_server(self):
        with patch.dict(os.environ, VWT_TERMINAL_TOKEN=""), patch.object(monitor, "mounted_volume") as mount:
            self.assertEqual(monitor.follow("F:", Mock(), match_exports="scope", report_to="https://host"), 1)
            with self.assertRaises(ValueError):
                monitor.follow("F:", Mock(), match_exports="scope", report_to="http://host")
            mount.assert_not_called()

    def test_remote_permanent_errors_and_retry_exhaustion(self):
        body = Mock()
        body.model_dump_json.return_value = "{}"
        for code in (401, 403, 409, 422, 503):
            with (patch.object(monitor.time, "sleep"),
                  patch.object(monitor, "_request", side_effect=HTTPError("", code, "private", {}, None)) as req,
                  self.assertRaises(monitor.ApiError) as failure):
                monitor._submit("https://host", "token", body)
            self.assertEqual(req.call_count, 2 if code == 503 else 1)
            self.assertEqual(failure.exception.status, code)

    def test_scope_is_one_folder(self):
        self.assertEqual(monitor._folder("录像测试 (1)"), "录像测试 (1)")
        for name in ("", ".", "..", "F:", "test.", "NUL", "sub/file", r"..\test", "file:stream"):
            with self.subTest(name=name), self.assertRaises(argparse.ArgumentTypeError):
                monitor._folder(name)

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor, "load_settings")
    def test_export_scope_reconnect_and_refuse_replacement(self, settings, sleep):
        from vwt_api.jobs import initialize_jobs
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings.return_value.data_dir = root
            initialize_jobs(root)
            folder = root / "VWT-Test"
            folder.mkdir()
            volume = tmp + os.sep
            events = []
            sessions = []

            def watch(directory, report, *, recursive, should_stop, matcher):
                self.assertEqual(directory, folder)
                self.assertEqual(matcher.directory, folder)
                self.assertTrue(recursive)
                self.assertFalse(matcher.pending)
                matcher.notify({"event": "created", "name_id": "id"}, "private.mp4")
                sessions.append(matcher)
                report(event="watching")

            states = [None, volume, None, volume, "other-volume"]
            with patch.object(monitor, "mounted_volume", side_effect=states), patch.object(monitor, "watch", watch):
                result = monitor.follow("F:", lambda **item: events.append(item), match_exports="VWT-Test")
            self.assertEqual(result, 1)
            self.assertEqual(len(sessions), 2)
            self.assertEqual(events[-1]["event"], "volume_changed")
            self.assertNotIn(tmp, str(events))
            self.assertNotIn("private.mp4", str(events))

    @patch.object(monitor, "load_settings")
    def test_missing_index_does_not_fall_back_to_root(self, settings):
        with TemporaryDirectory() as tmp:
            settings.return_value.data_dir = Path(tmp)
            (Path(tmp) / "VWT-Test").mkdir()
            report = Mock()
            with patch.object(monitor, "mounted_volume", return_value=tmp + os.sep), \
                    patch.object(monitor, "watch") as watch:
                self.assertEqual(monitor.follow("F:", report, match_exports="VWT-Test"), 1)
            watch.assert_not_called()
            self.assertEqual(report.call_args.kwargs["event"], "export_index_unavailable")

    @patch.object(monitor, "removable_drives", return_value=["G:"])
    @patch.object(monitor, "_volume_info")
    def test_only_selected_removable_drive(self, info, drives):
        self.assertIsNone(monitor.mounted_volume("F:"))
        info.assert_not_called()
        drives.return_value = ["F:"]
        info.return_value = (3, "fixed")
        with self.assertRaises(monitor.DestinationError):
            monitor.mounted_volume("F:")

    @patch.object(monitor.time, "sleep")
    @patch.object(monitor.time, "monotonic", side_effect=[0, 1, 3, 4, 5, 7])
    def test_mount_replacement_and_removal(self, clock, sleep):
        events = []
        roots = []

        def watch(root, report, *, recursive, should_stop):
            roots.append(root)
            self.assertTrue(recursive)
            report(event="watching")
            self.assertFalse(should_stop())
            self.assertTrue(should_stop())

        states = [None, "volume-one", "volume-two", "volume-two", None, None, KeyboardInterrupt]
        with patch.object(monitor, "mounted_volume", side_effect=states), patch.object(monitor, "watch", watch):
            with self.assertRaises(KeyboardInterrupt):
                monitor.follow("F:", lambda **item: events.append(item))
        self.assertEqual(roots, ["volume-one", "volume-two"])
        self.assertEqual([item["event"] for item in events],
                         ["attached", "watching", "watch_stopped", "replaced", "watching", "watch_stopped", "removed"])
        self.assertNotIn("volume-one", str(events))
        self.assertNotEqual(events[1]["fingerprint_prefix"], events[4]["fingerprint_prefix"])

    @patch.object(monitor.time, "sleep")
    def test_error_retries_without_false_removal(self, sleep):
        report = Mock()
        states = ["volume", OSError(), "volume", KeyboardInterrupt]
        with patch.object(monitor, "mounted_volume", side_effect=states), \
                patch.object(monitor, "watch", side_effect=OSError()) as watch:
            with self.assertRaises(KeyboardInterrupt):
                monitor.follow("F:", report)
        self.assertEqual(watch.call_count, 2)
        self.assertEqual([call.kwargs["event"] for call in report.call_args_list],
                         ["attached", "watch_failed", "scan_failed", "scan_recovered", "watch_failed"])

    @unittest.skipUnless(sys.platform == "win32", "Win32 notifications")
    def test_nested_file_and_idle_stop(self):
        script = """
from pathlib import Path
import sys
from vwt_api.file_watch import watch
root = Path(sys.argv[1])
nested = root / 'sub'
nested.mkdir()
seen = []
def report(**item):
    seen.append(item)
    if item['event'] == 'watching':
        (nested / 'synthetic.mp4').write_bytes(b'test')
watch(root, report, recursive=True, should_stop=lambda: len(seen) > 1)
assert any(e['event'] == 'created' and e['mp4'] for e in seen)
assert 'synthetic' not in str(seen)
"""
        with TemporaryDirectory() as folder:
            subprocess.run([sys.executable, "-c", script, folder], timeout=10, check=True)
