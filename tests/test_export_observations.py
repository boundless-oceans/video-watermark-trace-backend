import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError

from vwt_api import accounts, jobs, removable_watch, terminal_audit as audit
from vwt_api.errors import ApiError
from vwt_api.observation_outbox import ObservationOutbox, pending_status
from vwt_api.storage import open_database


class ObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "scope").mkdir()
        accounts.initialize_accounts(self.root)
        jobs.initialize_jobs(self.root)
        audit.initialize_terminal_audit(self.root)
        self.owner = accounts.create_account(self.root, "test", ["exporter"], actor="test").account_id
        self.terminal = audit.register_terminal(self.root, self.owner, "terminal")
        self.credential = audit.issue_credential(self.root, self.terminal, 1)
        with open_database(self.root) as db, db:
            for trace in ("11111111", "22222222"):
                db.execute("""INSERT INTO export_records
                    (job_id,artifact_id,trace_id,asset_id,account_id,permissions_json,issued_at,
                     artifact_ready_at,artifact_expires_at,artifact_size_bytes,artifact_sha256)
                    VALUES (?,?,?,'asset','other','[]','2020','2020','2020',5,?)""",
                    (trace, trace, trace, "a" * 64))

    def report(self, **changes):
        return audit.ObservationReport(**(dict(
            report_id="1" * 32, observed_at="2026-12-01T08:00:00+08:00",
            fingerprint_prefix="b" * 12, size_bytes=5, sha256="a" * 64,
        ) | changes))

    def test_restart_after_lost_ack_and_rotation_preserves_receipt_and_order(self):
        folder = (self.root / "scope").resolve()
        base = "https://example.test"

        def lost_ack(item):
            self.assertTrue(audit.accept_observation(self.root, self.credential["token"], item))
            raise ApiError(503, "delivery_unconfirmed", "response lost")

        queue = ObservationOutbox(folder, base, self.credential["credential_id"], lost_ack, lambda **kw: None)
        queue.enqueue(self.report())
        queue.enqueue(self.report(report_id="2" * 32, observed_at="2026-12-01T00:01:00Z"))
        with self.assertRaises(ApiError):
            queue._deliver_one()
        self.assertEqual(pending_status(folder)["pending_count"], 2)
        first, = audit.list_observations(self.root, "11111111").items
        audit.revoke_credential(self.root, self.credential["credential_id"])
        new = audit.issue_credential(self.root, self.terminal, 1)

        def verify(previous):
            audit.check_observation_binding(self.root, new["token"],
                                            audit.ObservationBindingCheck(previous_credential_id=previous))
            return True

        accepted = []

        def send(item):
            accepted.append(audit.accept_observation(self.root, new["token"], item))

        resumed = ObservationOutbox(folder, base, new["credential_id"], send, lambda **kw: None,
                                    verify_previous=verify)
        self.assertTrue(resumed._deliver_one())
        self.assertEqual(pending_status(folder)["first_observed_at"], "2026-12-01T00:01:00+00:00")
        self.assertTrue(resumed._deliver_one())
        self.assertEqual(accepted, [False, True])
        self.assertEqual(pending_status(folder), {"status": "empty", "pending_count": 0, "first_observed_at": None})
        records = audit.list_observations(self.root, "11111111").items
        self.assertEqual(len(records), 2)
        self.assertIn(first.event_id, [item.event_id for item in records])

    def test_concurrent_reports_match_all_candidates_once(self):
        token = self.credential["token"]
        report = self.report()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: audit.accept_observation(self.root, token, report), range(2)))
        self.assertCountEqual(results, [True, False])
        first, = audit.list_observations(self.root, "11111111").items
        second, = audit.list_observations(self.root, "22222222").items
        self.assertEqual((first.event_id, first.candidate_count), (second.event_id, 2))
        self.assertEqual(first.observed_at.isoformat(), "2026-12-01T00:00:00+00:00")
        self.assertEqual(first.terminal_id, self.terminal)
        self.assertNotEqual(first.event_id, report.report_id)
        self.assertFalse(audit.accept_observation(self.root, token, self.report(observed_at="2026-12-01T00:00:00Z")))
        with self.assertRaises(ApiError) as error:
            audit.accept_observation(self.root, token, self.report(sha256="c" * 64))
        self.assertEqual(error.exception.status, 409)
        audit.revoke_credential(self.root, self.credential["credential_id"])
        with self.assertRaises(ApiError) as error:
            audit.accept_observation(self.root, token, report)
        self.assertEqual(error.exception.status, 401)

    def test_unmatched_reports_do_not_leak_candidates_or_rematch_on_retry(self):
        token = self.credential["token"]
        wrong_size = self.report(size_bytes=6)
        self.assertTrue(audit.accept_observation(self.root, token, wrong_size))
        self.assertTrue(audit.accept_observation(self.root, token, self.report(report_id="2"*32, sha256="b"*64)))
        with open_database(self.root) as db, db:
            db.execute("UPDATE export_records SET artifact_size_bytes=6")
        self.assertFalse(audit.accept_observation(self.root, token, wrong_size))
        self.assertFalse(audit.list_observations(self.root, "11111111").items)
        other = audit.register_terminal(self.root, self.owner, "terminal")
        other_token = audit.issue_credential(self.root, other, 1)["token"]
        self.assertTrue(audit.accept_observation(self.root, other_token, wrong_size))
        self.assertEqual(audit.list_observations(self.root, "11111111").items[0].terminal_id, other)

    def test_failed_receipt_rolls_back_matches_and_allows_retry(self):
        token = self.credential["token"]
        with open_database(self.root) as db, db:
            db.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON terminal_observation_receipts
                          BEGIN SELECT RAISE(ABORT, 'storage failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            audit.accept_observation(self.root, token, self.report())
        self.assertFalse(audit.list_observations(self.root, "11111111").items)
        with open_database(self.root) as db, db:
            db.execute("DROP TRIGGER fail_receipt")
        self.assertTrue(audit.accept_observation(self.root, token, self.report()))

    def test_report_rejects_invalid_or_client_assigned_fields(self):
        for change in ({"trace_id": "11111111"}, {"terminal_id": self.terminal}, {"path": "private"},
                       {"observed_at": 123}, {"observed_at": "2026-01-01T01:00:00"},
                       {"sha256": "X" * 64}, {"size_bytes": True}, {"size_bytes": 2**63},
                       {"fingerprint_prefix": "bad"}, {"report_id": "bad"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.report(**change)

    def test_empty_unknown_and_invalid_observation_queries(self):
        page = audit.list_observations(self.root, "11111111")
        self.assertEqual(page.model_dump(), {"items": [], "next_cursor": None})
        with self.assertRaises(ApiError) as error:
            audit.list_observations(self.root, "ffffffff")
        self.assertEqual(error.exception.status, 404)
        for params in ({"limit": 0}, {"limit": 101}, {"cursor": "invalid"},
                       {"cursor": "obs-11111111-" + "a" * 32}):
            with self.assertRaises(ApiError) as error:
                audit.list_observations(self.root, "11111111", **params)
            self.assertEqual(error.exception.status, 422)

    def test_tied_observations_page_by_trace_without_attribution(self):
        token = self.credential["token"]
        traces = ["11111111", "22222222"]
        ids = [audit.record_observation(self.root, token, "a" * 12, traces) for _ in range(3)]
        with open_database(self.root) as db, db:
            db.execute("UPDATE terminal_export_observations SET observed_at='2000-01-01T00:00:00+00:00'")
        page = audit.list_observations(self.root, traces[0], 2)
        self.assertTrue(page.next_cursor)
        with self.assertRaises(ApiError) as error:
            audit.list_observations(self.root, traces[1], 2, page.next_cursor)
        self.assertEqual(error.exception.status, 422)
        audit.record_observation(self.root, token, "a" * 12, traces)
        tail = audit.list_observations(self.root, traces[0], 2, page.next_cursor)
        self.assertIsNone(tail.next_cursor)
        self.assertEqual([i.event_id for i in page.items + tail.items], sorted(ids, reverse=True))
        self.assertEqual(page.items[0].candidate_count, 2)
        self.assertEqual(set(page.items[0].model_dump()), {
            "event_id", "trace_id", "terminal_id", "observed_at", "fingerprint_prefix", "candidate_count"})

    def test_grouped_observation_and_revocation_during_watch(self):
        events = []

        def watch(directory, report, **kwargs):
            report(event="modified", name_id="id")
            report(event="export_match", name_id="id", trace_ids=["11111111", "22222222"])
            audit.revoke_credential(self.root, self.credential["credential_id"])
            report(event="export_match", name_id="id", trace_ids=["11111111"])

        with patch.dict(os.environ, VWT_TERMINAL_TOKEN=self.credential["token"]), \
                patch.object(removable_watch, "load_settings") as config, \
                patch.object(removable_watch, "mounted_volume", return_value=str(self.root) + os.sep), \
                patch.object(removable_watch, "watch", watch):
            config.return_value.data_dir = self.root
            result = removable_watch.follow("F:", lambda **e: events.append(e),
                                            match_exports="scope", record_matches=True)
        self.assertEqual(result, 1)
        self.assertEqual(events[-1], {"event": "observation_failed", "code": "unauthorized"})
        saved, = [e for e in events if e["event"] == "observation_saved"]
        with open_database(self.root) as db:
            rows = db.execute("SELECT * FROM terminal_export_observations ORDER BY trace_id").fetchall()
            self.assertEqual([r["trace_id"] for r in rows], ["11111111", "22222222"])
            self.assertEqual({r["event_id"] for r in rows}, {saved["event_id"]})
            self.assertEqual({r["terminal_id"] for r in rows}, {self.terminal})
            self.assertEqual(db.execute("SELECT count(*) FROM terminal_write_events").fetchone()[0], 0)
        self.assertNotIn(self.credential["token"], str(events))

    def test_reject_simulation_and_rollback_partial_group(self):
        sim = audit.register_terminal(self.root, self.owner, "simulation")
        with self.assertRaises(ApiError):
            audit.prepare_observations(self.root, audit.issue_credential(self.root, sim, 1)["token"])
        token = self.credential["token"]
        audit.prepare_observations(self.root, token)
        with self.assertRaises(ApiError):
            audit.record_observation(self.root, token, "a" * 12, ["11111111", "ffffffff"])
        with open_database(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM terminal_export_observations").fetchone()[0], 0)
