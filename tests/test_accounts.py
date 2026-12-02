"""Personal credential lifecycle against a real, disposable SQLite database."""

import hashlib
import sqlite3
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from vwt_api import accounts
from vwt_api.storage import open_database


NOW = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)


class AccountTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        self.directory = TemporaryDirectory(dir=scratch)
        self.addCleanup(self.directory.cleanup)
        self.data_dir = Path(self.directory.name)
        accounts.initialize_accounts(self.data_dir)

    def create(self, name="张同学", roles=("exporter",)):
        return accounts.create_account(self.data_dir, name, roles, actor="test-admin", now=NOW)

    def issue(self, account_id, **kwargs):
        return accounts.issue_token(self.data_dir, account_id, actor="test-admin", now=NOW,
                                    ttl_hours=kwargs.get("ttl_hours", 24))

    def authenticate(self, token, now=NOW):
        return accounts.authenticate_token(self.data_dir, token, now=now)

    def test_personal_credentials_keep_distinct_owners_and_roles(self):
        first = self.create(" 同学甲 ")
        second = self.create("同学乙", ("investigator", "exporter"))
        a, b = self.issue(first.account_id), self.issue(second.account_id)
        self.assertRegex(first.account_id, r"^[0-9a-f]{32}$")
        self.assertNotEqual(first.account_id, second.account_id)
        self.assertEqual(first.display_name, "同学甲")
        self.assertEqual(self.authenticate(a.token).account_id, first.account_id)
        self.assertEqual(self.authenticate(a.token).permissions, ("watermark:embed",))
        self.assertEqual(self.authenticate(b.token).permissions,
                         ("watermark:embed", "watermark:extract", "trace:read"))
        self.assertEqual(second.roles, ("exporter", "investigator"))
        with self.assertRaises(FrozenInstanceError):
            first.account_id = second.account_id

    def test_token_is_random_and_only_its_digest_is_persisted(self):
        person = self.create()
        issued, other = self.issue(person.account_id), self.issue(person.account_id)
        self.assertRegex(issued.token, rf"^vwt_{issued.credential_id}\.[A-Za-z0-9_-]{{43}}$")
        self.assertNotEqual(issued.token, other.token)
        self.assertNotIn(issued.token, repr(issued))
        with open_database(self.data_dir) as db:
            dump = "\n".join(db.iterdump())
            stored = db.execute("SELECT token_digest FROM account_credentials WHERE credential_id = ?",
                                (issued.credential_id,)).fetchone()[0]
        self.assertEqual(stored, hashlib.sha256(issued.token.encode("ascii")).hexdigest())
        self.assertNotIn(issued.token, dump)
        self.assertNotIn(issued.token.split(".")[1], dump)
        self.assertNotIn(issued.token.encode(), (self.data_dir / "assets.sqlite3").read_bytes())

    def test_token_expiration_is_inclusive_and_timezone_aware(self):
        issued = self.issue(self.create().account_id, ttl_hours=1)
        self.assertEqual(issued.expires_at, NOW + timedelta(hours=1))
        self.assertIsNotNone(self.authenticate(issued.token, NOW + timedelta(minutes=59, seconds=59)))
        self.assertIsNone(self.authenticate(issued.token, NOW + timedelta(hours=1)))
        self.assertIsNone(self.authenticate(issued.token, NOW + timedelta(days=1)))
        self.assertIsNotNone(self.authenticate(issued.token, NOW.astimezone(timezone(timedelta(hours=8)))))
        self.assertIsNone(self.authenticate(issued.token, NOW - timedelta(seconds=1)))
        with self.assertRaises(ValueError):
            self.authenticate(issued.token, NOW.replace(tzinfo=None))

    def test_malformed_credentials_are_rejected_before_opening_storage(self):
        untouched = self.data_dir / "must-not-be-created"
        for token in (None, 17, "", "dev-token", "x" * 10000,
                      "vwt_" + "a" * 32 + "." + "b" * 42,
                      "vwt_" + "a" * 32 + "." + "b" * 43 + "\n", "令牌"):
            with self.subTest(token_type=type(token).__name__, length=len(str(token))):
                self.assertIsNone(accounts.authenticate_token(untouched, token, now=NOW))
        self.assertFalse(untouched.exists())

    def test_unknown_and_tampered_credentials_do_not_authenticate(self):
        issued = self.issue(self.create().account_id)
        replacement = "A" if issued.token[-1] != "A" else "B"
        self.assertIsNone(self.authenticate(issued.token[:-1] + replacement))
        self.assertIsNone(self.authenticate("vwt_" + "0" * 32 + "." + "A" * 43))

    def test_revoke_affects_only_selected_credential_and_is_idempotent(self):
        person = self.create()
        first, second = self.issue(person.account_id), self.issue(person.account_id)
        accounts.revoke_token(self.data_dir, first.credential_id, actor="test-admin", now=NOW)
        accounts.revoke_token(self.data_dir, first.credential_id, actor="test-admin", now=NOW)
        self.assertIsNone(self.authenticate(first.token))
        self.assertEqual(self.authenticate(second.token).account_id, person.account_id)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM account_management_events "
                                        "WHERE operation = 'token_revoked'").fetchone()[0], 1)

    def test_disabled_account_cannot_authenticate_or_receive_new_token(self):
        person = self.create()
        issued = self.issue(person.account_id)
        accounts.set_account_enabled(self.data_dir, person.account_id, False, actor="test-admin", now=NOW)
        self.assertIsNone(self.authenticate(issued.token))
        with self.assertRaises(ValueError):
            self.issue(person.account_id)
        accounts.set_account_enabled(self.data_dir, person.account_id, True, actor="test-admin", now=NOW)
        self.assertIsNotNone(self.authenticate(issued.token))
        accounts.revoke_token(self.data_dir, issued.credential_id, actor="test-admin", now=NOW)
        self.assertIsNone(self.authenticate(issued.token))

    def test_permission_changes_apply_to_next_authentication(self):
        person = self.create()
        issued = self.issue(person.account_id)
        before = self.authenticate(issued.token)
        accounts.set_account_roles(self.data_dir, person.account_id, ("investigator",),
                                   actor="test-admin", now=NOW)
        after = self.authenticate(issued.token)
        self.assertEqual(after.account_id, before.account_id)
        self.assertEqual(after.permissions, ("watermark:extract", "trace:read"))
        self.assertEqual(before.permissions, ("watermark:embed",))

    def test_invalid_names_roles_and_actor_leave_no_partial_account(self):
        for name, roles, actor in ((" ", ("exporter",), "admin"),
                                   ("x" * 81, ("exporter",), "admin"),
                                   ("a\nb", ("exporter",), "admin"),
                                   ("甲", (), "admin"), ("甲", ("admin",), "admin"),
                                   ("甲", ("exporter", "exporter"), "admin"),
                                   ("甲", "exporter", "admin"),
                                   ("甲", (True,), "admin"), ("甲", ("exporter",), "")):
            with self.subTest(name=repr(name), roles=roles, actor=actor):
                with self.assertRaises(ValueError):
                    accounts.create_account(self.data_dir, name, roles, actor=actor, now=NOW)
        with open_database(self.data_dir) as db:
            for table in ("local_accounts", "account_roles", "account_management_events"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_invalid_role_update_preserves_existing_permission(self):
        person = self.create()
        issued = self.issue(person.account_id)
        with self.assertRaises(ValueError):
            accounts.set_account_roles(self.data_dir, person.account_id, ("unknown",),
                                       actor="test-admin", now=NOW)
        self.assertEqual(self.authenticate(issued.token).permissions, ("watermark:embed",))

    def test_invalid_lifetime_or_unknown_account_does_not_issue(self):
        person = self.create()
        for ttl in (0, -1, True, 1.5, "24", 10**100):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.issue(person.account_id, ttl_hours=ttl)
        with self.assertRaises(ValueError):
            self.issue("0" * 32)
        with self.assertRaises(ValueError):
            accounts.set_account_enabled(self.data_dir, person.account_id, 1, actor="test-admin", now=NOW)
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM account_credentials").fetchone()[0], 0)

    def test_initialization_preserves_existing_business_rows_and_credentials(self):
        with open_database(self.data_dir) as db, db:
            db.execute("INSERT INTO assets VALUES ('old', 'source', 'dev-exporter', 'old.mp4', 1, 'h264', 'later')")
        issued = self.issue(self.create().account_id)
        accounts.initialize_accounts(self.data_dir)
        accounts.initialize_accounts(self.data_dir)
        self.assertIsNotNone(self.authenticate(issued.token))
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT account_id FROM assets WHERE asset_id='old'").fetchone()[0],
                             "dev-exporter")

    def refuse_events(self):
        with open_database(self.data_dir) as db, db:
            db.execute("""CREATE TRIGGER refuse_account_events BEFORE INSERT ON account_management_events
                          BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")

    def test_audit_failure_rolls_back_account_creation(self):
        self.refuse_events()
        with self.assertRaises(sqlite3.IntegrityError):
            self.create()
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM local_accounts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM account_roles").fetchone()[0], 0)

    def test_audit_failure_rolls_back_token_and_permission_lifecycle(self):
        person = self.create()
        issued = self.issue(person.account_id)
        self.refuse_events()
        operations = (
            lambda: self.issue(person.account_id),
            lambda: accounts.revoke_token(self.data_dir, issued.credential_id, actor="admin", now=NOW),
            lambda: accounts.set_account_enabled(self.data_dir, person.account_id, False, actor="admin", now=NOW),
            lambda: accounts.set_account_roles(self.data_dir, person.account_id, ("investigator",),
                                               actor="admin", now=NOW),
        )
        for index, operation in enumerate(operations):
            with self.subTest(operation=index), self.assertRaises(sqlite3.IntegrityError):
                operation()
            self.assertEqual(self.authenticate(issued.token).permissions, ("watermark:embed",))
        with open_database(self.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM account_credentials").fetchone()[0], 1)

    def test_management_events_are_correlated_without_credentials(self):
        person = self.create()
        issued = self.issue(person.account_id)
        accounts.revoke_token(self.data_dir, issued.credential_id, actor="test-admin", now=NOW)
        with open_database(self.data_dir) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM account_management_events ORDER BY event_id")]
        self.assertEqual([r["operation"] for r in rows], ["account_created", "token_issued", "token_revoked"])
        self.assertTrue(all(r["source"] == "local_cli" and r["actor"] == "test-admin"
                            and r["account_id"] == person.account_id for r in rows))
        self.assertEqual(rows[-1]["credential_id"], issued.credential_id)
        self.assertNotIn(issued.token, repr(rows))

    def test_account_listing_includes_disabled_accounts_without_token_material(self):
        first, second = self.create(), self.create("调查员", ("investigator",))
        issued = self.issue(first.account_id)
        accounts.set_account_enabled(self.data_dir, first.account_id, False, actor="admin", now=NOW)
        listed = {person.account_id: person for person in accounts.list_accounts(self.data_dir)}
        self.assertEqual(set(listed), {first.account_id, second.account_id})
        self.assertFalse(listed[first.account_id].enabled)
        self.assertEqual(listed[second.account_id].permissions, ("watermark:extract", "trace:read"))
        self.assertNotIn(issued.token, repr(listed))
        self.assertNotIn(hashlib.sha256(issued.token.encode()).hexdigest(), repr(listed))

    def test_credential_listing_is_scoped_and_retains_expiration_and_revocation(self):
        first, second = self.create(), self.create("乙")
        active = self.issue(first.account_id, ttl_hours=2)
        expired = self.issue(first.account_id, ttl_hours=1)
        revoked = self.issue(first.account_id)
        foreign = self.issue(second.account_id)
        accounts.revoke_token(self.data_dir, revoked.credential_id, actor="admin", now=NOW)
        future = NOW + timedelta(hours=1)
        listed = {item.credential_id: item for item in accounts.list_tokens(self.data_dir, first.account_id, now=future)}
        self.assertEqual(set(listed), {active.credential_id, expired.credential_id, revoked.credential_id})
        self.assertEqual(listed[active.credential_id].status, "active")
        self.assertEqual(listed[expired.credential_id].status, "expired")
        self.assertEqual(listed[revoked.credential_id].status, "revoked")
        self.assertIsNotNone(listed[revoked.credential_id].revoked_at)
        self.assertNotIn(foreign.credential_id, listed)
        self.assertNotIn(active.token, repr(listed))
        self.assertNotIn(hashlib.sha256(active.token.encode()).hexdigest(), repr(listed))
        accounts.set_account_enabled(self.data_dir, first.account_id, False, actor="admin", now=NOW)
        self.assertEqual({item.credential_id: item.status for item in
                          accounts.list_tokens(self.data_dir, first.account_id, now=future)}[active.credential_id],
                         "account_disabled")
        accounts.set_account_enabled(self.data_dir, first.account_id, True, actor="admin", now=NOW)
        before_creation = {item.credential_id: item.status for item in
                           accounts.list_tokens(self.data_dir, first.account_id, now=NOW-timedelta(seconds=1))}
        self.assertEqual(before_creation[active.credential_id], "not_yet_valid")
        with self.assertRaises(ValueError):
            accounts.list_tokens(self.data_dir, "0" * 32, now=NOW)


if __name__ == "__main__":
    unittest.main()
