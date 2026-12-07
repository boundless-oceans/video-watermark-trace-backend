import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from vwt_api import accounts, recordings
from vwt_api.app import create_app
from vwt_api.exports import export_path
from vwt_api.jobs import claim_job, finish_export
from vwt_api.playback import set_playback_access
from vwt_api.playback_jobs import claim_playback_job
from vwt_api.storage import open_database


class RecordingsApiTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        folder = TemporaryDirectory(dir=scratch)
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.root = base / "originals"
        self.root.mkdir()
        self.data = base / "data"
        self.config = base / "config.json"
        self.env = dict(os.environ, VWT_CONFIG=str(self.config), VWT_DATA_DIR=str(self.data))
        for key in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN"):
            self.env.pop(key, None)
        self.client = self.make_client(str(self.root))
        self.owner, self.owner_headers = self.account("甲", "exporter")
        _, self.other_headers = self.account("乙", "exporter")
        self.investigator, self.investigator_headers = self.account("调查员", "investigator")
        source = self.root / "example.mp4"
        source.write_bytes(b"source fixture")
        start = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.entry = recordings.register_recording(self.data, self.root, source.name, "CAM-01",
                                                   start, start + timedelta(seconds=3))
        recordings.set_recording_access(self.data, self.entry.recording_id, self.owner, allowed=True)
        self.path = f"/api/v1/recordings/{self.entry.recording_id}/assets"

    def test_playback_http_creates_and_reads_account_bound_session(self):
        create = f"/api/v1/recordings/{self.entry.recording_id}/playback-sessions"
        self.assertEqual(self.client.post(create).status_code, 401)
        self.assertEqual(self.client.post(create, headers=self.owner_headers).status_code, 404)
        dev = self.make_client(str(self.root), mode="dev")
        self.assertEqual(dev.post(create, headers={"Authorization": "Bearer test-dev"}).status_code, 403)
        set_playback_access(self.data, self.entry.recording_id, self.investigator, allowed=True, actor="test")
        created = self.client.post(create, headers=self.investigator_headers)
        self.assertEqual(created.status_code, 202, created.text)
        payload = created.json()
        self.assertEqual(set(payload), {"session_id", "recording_id", "expires_at", "status", "error_code"})
        self.assertEqual((payload["recording_id"], payload["status"], payload["error_code"]),
                         (self.entry.recording_id, "queued", None))
        status = "/api/v1/playback-sessions/" + payload["session_id"]
        self.assertEqual(self.client.get(status, headers=self.owner_headers).status_code, 404)
        polled = self.client.get(status, headers=self.investigator_headers)
        self.assertEqual(polled.json(), payload)
        self.assertEqual(polled.headers["cache-control"], "no-store")
        self.assertEqual(claim_playback_job(self.data).session_id, payload["session_id"])
        self.assertEqual(self.client.get(status, headers=self.investigator_headers).json()["status"], "running")
        set_playback_access(self.data, self.entry.recording_id, self.investigator, allowed=False, actor="test")
        self.assertEqual(self.client.get(status, headers=self.investigator_headers).status_code, 404)
        set_playback_access(self.data, self.entry.recording_id, self.investigator, allowed=True, actor="test")
        fresh = self.client.post(create, headers=self.investigator_headers).json()["session_id"]
        with open_database(self.data) as db, db:
            db.execute("UPDATE playback_sessions SET expires_at = ? WHERE session_id = ?",
                       ("2000-01-01T00:00:00+00:00", fresh))
        expired = self.client.get("/api/v1/playback-sessions/" + fresh, headers=self.investigator_headers)
        self.assertEqual((expired.status_code, expired.json()["error"]["code"]), (404, "playback_not_found"))
        contract = json.loads((Path(__file__).resolve().parents[1] / "docs" / "openapi.json").read_text("utf-8"))
        operation = contract["paths"]["/api/v1/recordings/{recording_id}/playback-sessions"]["post"]
        self.assertNotIn("requestBody", operation)
        self.assertEqual(set(operation["responses"]), {"202", "401", "403", "404", "503"})

    def test_playback_enqueue_failure_rolls_back_session(self):
        create = f"/api/v1/recordings/{self.entry.recording_id}/playback-sessions"
        set_playback_access(self.data, self.entry.recording_id, self.owner, allowed=True, actor="test")
        with open_database(self.data) as db, db:
            db.execute("""
                CREATE TRIGGER reject_playback_queue BEFORE INSERT ON playback_jobs
                BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
            """)
        self.assertEqual(self.client.post(create, headers=self.owner_headers).status_code, 503)
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM playback_sessions").fetchone()[0], 0)

    def test_playback_catalog_only_lists_granted_recordings_in_order(self):
        path = "/api/v1/playback-recordings"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=self.owner_headers).json(), {"recordings": []})
        self.assertEqual(self.client.get(path, headers=self.investigator_headers).json(), {"recordings": []})
        start = self.entry.starts_at
        same_time = recordings.register_recording(self.data, self.root, "example.mp4", "CAM-02",
                                                   start, start + timedelta(seconds=3))
        later = recordings.register_recording(self.data, self.root, "example.mp4", "CAM-03",
                                               start + timedelta(hours=1), start + timedelta(hours=2))
        for entry in (self.entry, same_time, later):
            set_playback_access(self.data, entry.recording_id, self.investigator, allowed=True, actor="test")
        listed = self.client.get(path, headers=self.investigator_headers)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.headers["cache-control"], "no-store")
        rows = listed.json()["recordings"]
        self.assertEqual([row["recording_id"] for row in rows],
                         [later.recording_id, *sorted([self.entry.recording_id, same_time.recording_id])])
        self.assertEqual(set(rows[0]), {"recording_id", "camera_id", "starts_at", "ends_at"})
        self.assertEqual(self.client.get("/api/v1/recordings", headers=self.investigator_headers).status_code, 403)
        set_playback_access(self.data, later.recording_id, self.investigator, allowed=False, actor="test")
        remaining = self.client.get(path, headers=self.investigator_headers).json()["recordings"]
        self.assertEqual(len(remaining), 2)
        dev = self.make_client(str(self.root), mode="dev")
        denied = dev.get(path, headers={"Authorization": "Bearer test-dev"})
        self.assertEqual((denied.status_code, denied.json()["error"]["code"]), (403, "local_account_required"))
        disabled = self.make_client(None)
        self.assertEqual(disabled.get(path, headers=self.investigator_headers).status_code, 503)

    def test_playback_catalog_static_contract(self):
        contract = json.loads((Path(__file__).resolve().parents[1] / "docs" / "openapi.json").read_text("utf-8"))
        operation = contract["paths"]["/api/v1/playback-recordings"]["get"]
        responses = operation["responses"]
        self.assertEqual(set(responses), {"200", "401", "403", "503"})
        self.assertEqual(responses["200"]["content"]["application/json"]["schema"],
                         {"$ref": "#/components/schemas/RecordingCatalog"})

    def make_client(self, root, *, mode="local"):
        self.config.write_text(json.dumps({"auth_mode": mode, "recordings_root": root}), encoding="utf-8")
        env = self.env if mode == "local" else {**self.env, "VWT_DEV_EXPORT_TOKEN": "test-dev"}
        with patch.dict(os.environ, env, clear=True):
            return TestClient(create_app())

    def account(self, name, role):
        account = accounts.create_account(self.data, name, (role,), actor="test")
        token = accounts.issue_token(self.data, account.account_id, ttl_hours=1, actor="test")
        return account.account_id, {"Authorization": "Bearer " + token.token}

    def test_catalog_is_private_and_staging_enforces_grants(self):
        path = "/api/v1/recordings"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=self.investigator_headers).status_code, 403)
        self.assertEqual(self.client.get(path, headers=self.other_headers).json(), {"recordings": []})
        listed = self.client.get(path, headers=self.owner_headers).json()["recordings"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(set(listed[0]), {"recording_id", "camera_id", "starts_at", "ends_at"})
        self.assertEqual(listed[0]["recording_id"], self.entry.recording_id)
        denied = self.client.post(self.path, headers=self.other_headers)
        self.assertEqual((denied.status_code, denied.json()["error"]["code"]), (404, "recording_not_found"))
        dev = self.make_client(str(self.root), mode="dev")
        dev_response = dev.get(path, headers={"Authorization": "Bearer test-dev"})
        self.assertEqual((dev_response.status_code, dev_response.json()["error"]["code"]),
                         (403, "local_account_required"))
        disabled = self.make_client(None)
        self.assertEqual(disabled.get(path, headers=self.owner_headers).status_code, 503)

    @patch("vwt_api.assets.probe_video", return_value=("mp4", "h264"))
    def test_submission_reuses_asset_and_trace_adds_only_public_source(self, probe):
        staged = self.client.post(self.path, headers=self.owner_headers)
        self.assertEqual(staged.status_code, 201, staged.text)
        self.assertEqual(staged.json()["purpose"], "source")
        asset_id = staged.json()["asset_id"]
        started = self.client.post("/api/v1/jobs", json={"type": "embed", "asset_id": asset_id},
                                   headers={**self.owner_headers, "Idempotency-Key": "first"})
        self.assertEqual(started.status_code, 202, started.text)
        job = claim_job(self.data)
        output = export_path(self.data, job.job_id)
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"verified output fixture")
        finish_export(self.data, job, 24)
        trace = self.client.get(f"/api/v1/traces/{job.trace_id}", headers=self.investigator_headers)
        self.assertEqual(trace.status_code, 200)
        source = trace.json()["recording_source"]
        self.assertEqual(set(source), {"recording_id", "camera_id", "starts_at", "ends_at"})
        self.assertEqual(source["recording_id"], self.entry.recording_id)
        recordings.set_recording_access(self.data, self.entry.recording_id, self.owner, allowed=False)
        self.assertEqual(self.client.post(self.path, headers=self.owner_headers).status_code, 404)

    def test_contract_has_no_staging_body_and_trace_source_is_optional(self):
        path = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
        contract = json.loads(path.read_text(encoding="utf-8"))
        staging = contract["paths"]["/api/v1/recordings/{recording_id}/assets"]["post"]
        self.assertNotIn("requestBody", staging)
        self.assertEqual(set(staging["responses"]), {"201", "401", "403", "404", "413", "415", "422", "503"})
        trace = contract["components"]["schemas"]["TraceRecord"]
        self.assertIn("recording_source", trace["properties"])
        self.assertNotIn("recording_source", trace["required"])

    def test_invalid_root_reports_catalog_unavailable_on_both_routes(self):
        invalid_root = self.data / "originals"
        invalid_root.mkdir()
        invalid = self.make_client(str(invalid_root))
        for response in (invalid.get("/api/v1/recordings", headers=self.owner_headers),
                         invalid.post(self.path, headers=self.owner_headers)):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"]["code"], "service_unavailable")
            self.assertNotIn(str(invalid_root), response.text)
