import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import audit_experiment as lab


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.journal = Path(temp.name) / "audit.json"
        self.before = {"status": "queried", "success": False, "failure": True}
        self.policy = self.before.copy()
        self.writes = []
        for mocked in (
            patch.object(lab, "snapshot", side_effect=self.snapshot),
            patch.object(lab, "_set_success", side_effect=self.apply),
            patch.object(lab.time, "sleep"),
            patch.object(lab.subprocess, "run", side_effect=AssertionError("No real system calls")),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def snapshot(self):
        return {"removable_storage": self.policy.copy(), "security_query": {"status": "opened"}}

    def apply(self, enabled):
        self.assertTrue(self.journal.exists())
        self.writes.append(enabled)
        self.policy["success"] = enabled

    def test_normal_timeout_preserves_failure_auditing(self):
        with redirect_stdout(StringIO()):
            lab.run(self.journal)
        lab.time.sleep.assert_called_once_with(60)
        self.assertEqual(self.writes, [True, False])
        self.assertEqual(self.policy, self.before)
        self.assertFalse(self.journal.exists())

    @patch.object(lab, "read_candidates")
    def test_query_only_after_verified_restore(self, read):
        def check(target, start, end):
            self.assertEqual(self.policy, self.before)
            self.assertFalse(self.journal.exists())
            self.assertEqual((end - start).total_seconds(), 60)
            return [], False

        read.side_effect = check
        with redirect_stdout(StringIO()):
            lab.run(self.journal)
            read.assert_not_called()
            lab.run(self.journal, r"F:\VWT-Test\demo.mp4")
        read.assert_called_once()

    @patch.object(lab, "read_candidates")
    def test_no_query_after_interrupt_or_conflict(self, read):
        for action, error in [(KeyboardInterrupt, KeyboardInterrupt),
                              (lambda _: self.policy.update(failure=False), lab.ExperimentError)]:
            lab.time.sleep.side_effect = action
            with redirect_stdout(StringIO()), self.assertRaises(error):
                lab.run(self.journal, r"F:\VWT-Test\demo.mp4")
        read.assert_not_called()

    def test_interrupt_restores(self):
        lab.time.sleep.side_effect = KeyboardInterrupt
        with redirect_stdout(StringIO()), self.assertRaises(KeyboardInterrupt):
            lab.run(self.journal)
        self.assertEqual(self.writes, [True, False])
        self.assertFalse(self.journal.exists())

    def test_existing_audit_and_denied_preflight_never_write(self):
        self.policy["success"] = True
        with redirect_stdout(StringIO()):
            lab.run(self.journal)
        self.policy = {"status": "access_denied"}
        with self.assertRaises(lab.ExperimentError):
            lab.run(self.journal)
        self.assertEqual(self.writes, [])
        self.assertFalse(self.journal.exists())

    def test_foreign_change_retains_journal_and_blocks_new_run(self):
        lab.time.sleep.side_effect = lambda _: self.policy.update(failure=False)
        with redirect_stdout(StringIO()), self.assertRaises(lab.ExperimentError):
            lab.run(self.journal)
        with self.assertRaises(lab.ExperimentError):
            lab.run(self.journal)
        self.assertEqual(self.writes, [True])
        self.assertTrue(self.journal.exists())

    def test_restore_verification_and_retry(self):
        lab._set_success.side_effect = lambda enabled: self.apply(True) if enabled else None
        with redirect_stdout(StringIO()), self.assertRaises(lab.ExperimentError):
            lab.run(self.journal)
        self.assertTrue(self.journal.exists())
        lab._set_success.side_effect = self.apply
        with redirect_stdout(StringIO()):
            lab.restore(self.journal)
        self.assertEqual(self.policy, self.before)
        self.assertFalse(self.journal.exists())

    def test_wrong_machine_rejected(self):
        lab._save(self.journal, self.before)
        data = json.loads(self.journal.read_text(encoding="utf-8"))
        self.journal.write_text(json.dumps(dict(data, host="")), encoding="utf-8")
        with self.assertRaises(lab.ExperimentError):
            lab.restore(self.journal)
        self.assertEqual(self.writes, [])

    @patch.object(lab.sys, "platform", "win32")
    def test_changes_require_explicit_flag(self):
        for action in ("run", "restore"):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                lab.main([action])
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.writes, [])
