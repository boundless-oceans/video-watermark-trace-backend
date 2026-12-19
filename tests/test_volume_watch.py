import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, terminal_audit, volume_watch as watch
from vwt_api.terminal_audit import initialize_terminal_audit, set_volume_allowed


class VolumeWatchTests(unittest.TestCase):
    def test_changes(self):
        first = {"F:": ("a" * 64, "registered")}
        second = {"F:": ("b" * 64, "registered")}
        revoked = {"F:": ("a" * 64, "revoked")}
        for before, after, expected in [
            ({}, first, "inserted"), (first, {}, "removed"), (first, second, "replaced"),
            (first, revoked, "registration_changed"),
            (first, {"F:": (None, "unavailable")}, "identity_changed"),
        ]:
            event, = watch.changes(before, after)
            self.assertEqual(event["event"], expected)
            self.assertNotIn("a" * 64, str(event))
        self.assertEqual(list(watch.changes(first, first)), [])

    @patch.object(watch, "removable_drives", return_value=["F:"])
    @patch.object(watch, "_volume_info", return_value=(2, "volume"))
    def test_read_only_lookup(self, info, drives):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            db = root / "assets.sqlite3"
            terminal = "1" * 32

            def status():
                return watch.scan(db, terminal)["F:"][1]

            self.assertEqual(watch.scan()["F:"][1], "not_checked")
            self.assertEqual(status(), "unknown")
            self.assertFalse(db.exists())
            initialize_terminal_audit(root)
            accounts.initialize_accounts(root)
            owner = accounts.create_account(root, "test", ["exporter"], actor="test")
            terminal = terminal_audit.register_terminal(root, owner.account_id, "terminal")
            self.assertEqual(status(), "unregistered")
            for allowed, expected in [(True, "registered"), (False, "revoked")]:
                set_volume_allowed(root, terminal, watch._fingerprint("volume"), allowed=allowed)
                self.assertEqual(status(), expected)
            terminal_audit.disable_terminal(root, terminal)
            self.assertEqual(status(), "unknown")
            info.side_effect = watch.DestinationError()
            self.assertEqual(status(), "unavailable")

    @patch.object(watch.sys, "platform", "win32")
    @patch.object(watch.time, "sleep")
    @patch.object(watch, "emit")
    def test_scan_failure_does_not_report_removal(self, emit, sleep):
        volume = {"F:": ("a" * 64, "registered")}
        with patch.object(watch, "scan", side_effect=[volume, None, None, volume, {}, KeyboardInterrupt]):
            self.assertEqual(watch.main([]), 0)
        self.assertEqual([call.kwargs["event"] for call in emit.call_args_list],
                         ["snapshot", "scan_failed", "scan_recovered", "removed"])
