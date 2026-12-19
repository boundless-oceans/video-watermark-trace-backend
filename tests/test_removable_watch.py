import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from vwt_api import removable_watch as monitor


class RemovableWatchTests(unittest.TestCase):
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
