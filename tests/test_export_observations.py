import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, jobs, removable_watch, terminal_audit as audit
from vwt_api.errors import ApiError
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
