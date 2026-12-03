"""Exercise account management against actual temporary config and databases."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import account_cli, accounts
from vwt_api.storage import open_database


class AccountCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        (self.root / "test-media").mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=self.root / "test-media")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.data = self.path / "store"
        self.config = self.path / "config.yml"
        self.config.write_text("data_dir: unused\nauth_token_ttl_hours: 3\n", encoding="utf-8")
        self.environment = patch.dict(os.environ, {"VWT_CONFIG": str(self.config), "VWT_DATA_DIR": str(self.data)})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = account_cli.main(list(args))
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def success(self, *args):
        code, stdout, stderr = self.run_cli(*args)
        self.assertEqual(code, 0, stderr)
        return json.loads(stdout), stdout, stderr

    def create(self):
        return self.success("create", "--name", "演示导出员", "--roles", "exporter")[0]

    def test_all_management_commands_follow_a_personal_credential_lifecycle(self):
        person = self.create()
        issued, raw, warning = self.success("issue-token", person["account_id"])
        self.assertEqual(raw.count(issued["token"]), 1)
        self.assertNotIn(issued["token"], warning)
        self.assertIn("一次", warning)
        self.assertEqual(accounts.authenticate_token(self.data, issued["token"]).account_id, person["account_id"])
        created = datetime.fromisoformat(issued["created_at"].replace("Z", "+00:00"))
        expires = datetime.fromisoformat(issued["expires_at"].replace("Z", "+00:00"))
        self.assertEqual((expires-created).total_seconds(), 3*3600)
        listed, raw, _ = self.success("list")
        self.assertEqual(listed["accounts"][0]["account_id"], person["account_id"])
        self.assertNotIn(issued["token"], raw)
        self.success("disable", person["account_id"])
        self.assertIsNone(accounts.authenticate_token(self.data, issued["token"]))
        tokens, raw, _ = self.success("list-tokens", person["account_id"])
        self.assertEqual(tokens["credentials"][0]["status"], "account_disabled")
        self.assertNotIn("token_digest", raw)
        self.assertNotIn(issued["token"], raw)
        self.success("enable", person["account_id"])
        self.success("set-roles", person["account_id"], "--roles", "investigator")
        self.assertEqual(accounts.authenticate_token(self.data, issued["token"]).permissions,
                         ("watermark:extract", "trace:read"))
        self.success("revoke-token", issued["credential_id"])
        tokens, _, _ = self.success("list-tokens", person["account_id"])
        self.assertEqual(tokens["credentials"][0]["status"], "revoked")
        self.assertIsNone(accounts.authenticate_token(self.data, issued["token"]))

    def test_help_and_invalid_arguments_do_not_touch_data_or_echo_credentials(self):
        self.config.write_text("invalid: [", encoding="utf-8")
        secret = "vwt_" + "1" * 32 + "." + "A" * 43
        code, stdout, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        self.assertIn("issue-token", stdout)
        for args in ((), (secret,), ("issue-token",), ("list", secret),
                     ("create", "--name", "甲", "--roles", "admin")):
            with self.subTest(argument_count=len(args)):
                code, stdout, stderr = self.run_cli(*args)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertNotIn(secret, stderr)
        self.assertFalse(self.data.exists())

    def test_invalid_configuration_is_sanitized_and_leaves_no_data(self):
        self.config.write_text("auth_token_ttl_hours: false\n", encoding="utf-8")
        code, stdout, stderr = self.run_cli("create", "--name", "甲", "--roles", "exporter")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.data.exists())

    def test_failed_creation_does_not_leave_an_account(self):
        for name, roles in ((" ", ("exporter",)), ("甲", ("exporter", "exporter"))):
            code, stdout, _ = self.run_cli("create", "--name", name, "--roles", *roles)
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
        self.assertEqual(accounts.list_accounts(self.data), ())

    def test_unknown_targets_and_disabled_issuance_leave_no_credentials(self):
        person = self.create()
        self.success("disable", person["account_id"])
        for command, target in (("issue-token", person["account_id"]), ("issue-token", "0" * 32),
                                ("list-tokens", "0" * 32), ("revoke-token", "0" * 32)):
            code, stdout, stderr = self.run_cli(command, target)
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertNotIn("Traceback", stderr)
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM account_credentials").fetchone()[0], 0)

    def test_audit_failure_does_not_disclose_a_token_or_commit_issuance(self):
        person = self.create()
        with open_database(self.data) as db, db:
            db.execute("""CREATE TRIGGER deny_issuance_event BEFORE INSERT ON account_management_events
                          BEGIN SELECT RAISE(ABORT, 'sensitive internal diagnostic'); END""")
        code, stdout, stderr = self.run_cli("issue-token", person["account_id"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertNotIn("sensitive internal diagnostic", stderr)
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM account_credentials").fetchone()[0], 0)

    def test_missing_store_is_not_created_by_listing(self):
        code, stdout, _ = self.run_cli("list")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertFalse(self.data.exists())

    def test_output_failure_reports_error_but_keeps_committed_credential_discoverable(self):
        person = self.create()

        class BrokenOutput(io.StringIO):
            def write(self, value):
                raise BrokenPipeError("closed output")

        stderr = io.StringIO()
        with redirect_stdout(BrokenOutput()), redirect_stderr(stderr):
            code = account_cli.main(["issue-token", person["account_id"]])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", stderr.getvalue())
        listed, raw, _ = self.success("list-tokens", person["account_id"])
        self.assertEqual(len(listed["credentials"]), 1)
        self.assertEqual(listed["credentials"][0]["status"], "active")
        self.assertNotIn('"token"', raw)
        self.success("revoke-token", listed["credentials"][0]["credential_id"])

    def test_local_operator_is_recorded_from_the_os(self):
        with patch("vwt_api.account_cli.getpass.getuser", return_value="test-os-user"):
            self.create()
        with open_database(self.data) as db:
            row = db.execute("SELECT source, actor FROM account_management_events").fetchone()
        self.assertEqual(tuple(row), ("local_cli", "test-os-user"))

    def test_python_module_entry_point_produces_json(self):
        process = subprocess.run([sys.executable, "-m", "vwt_api.account_cli", "create", "--name", "子进程账号",
                                  "--roles", "investigator"], cwd=self.root, capture_output=True,
                                 encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["permissions"], ["watermark:extract", "trace:read"])


if __name__ == "__main__":
    unittest.main()
