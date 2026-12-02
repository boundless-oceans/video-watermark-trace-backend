"""Real HTTP authorization using disposable personal accounts and SQLite state."""

import io
import json
import logging
import os
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from vwt_api import accounts
from vwt_api.app import create_app, request_logger
from vwt_api.exports import export_path
from vwt_api.storage import open_database


ARTIFACT_ID = "0123456789abcdef0123456789abcdef"
TRACE_ID = "3b83de6b"


class LocalAuthApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.config = self.data / "config.yml"
        self.config.write_text("auth_mode: local\n", encoding="utf-8")
        environment = patch.dict(os.environ, {"VWT_CONFIG": str(self.config), "VWT_DATA_DIR": str(self.data)})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN"):
            os.environ.pop(name, None)
        self.logs = io.StringIO()
        handlers = patch.object(request_logger, "handlers", [logging.StreamHandler(self.logs)])
        handlers.start()
        self.addCleanup(handlers.stop)
        self.app = create_app()
        self.client = self.client_for(self.app)
        self.first = accounts.create_account(self.data, "甲", ("exporter",), actor="admin")
        self.second = accounts.create_account(self.data, "乙", ("exporter",), actor="admin")
        self.investigator = accounts.create_account(self.data, "调查员", ("investigator",), actor="admin")
        self.tokens = {person.account_id: accounts.issue_token(self.data, person.account_id,
                       actor="admin", ttl_hours=24) for person in (self.first, self.second, self.investigator)}

    def client_for(self, app):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(client.aclose)
        return client

    def headers(self, person):
        return {"Authorization": "Bearer " + self.tokens[person.account_id].token}

    async def test_personal_me_response_preserves_contract_and_rejects_other_credentials(self):
        response = await self.client.get("/api/v1/me", headers=self.headers(self.first))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"account_id": self.first.account_id, "permissions": ["watermark:embed"]})
        for authorization in (None, "Basic abc", "Bearer dev-token", "Bearer vwt_" + "0"*32 + "." + "A"*43):
            headers = {} if authorization is None else {"Authorization": authorization}
            response = await self.client.get("/api/v1/me", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["www-authenticate"], "Bearer")
            self.assertEqual(response.json(), {"error": {"code": "unauthorized", "message": "请提供有效的联调凭证。"}})
        self.assertEqual((await self.client.get("/api/v1/health")).status_code, 200)

    async def test_revocation_disable_and_expiration_apply_without_restart(self):
        issued = self.tokens[self.first.account_id]
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 200)
        accounts.set_account_enabled(self.data, self.first.account_id, False, actor="admin")
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 401)
        accounts.set_account_enabled(self.data, self.first.account_id, True, actor="admin")
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 200)
        accounts.revoke_token(self.data, issued.credential_id, actor="admin")
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 401)
        expired = accounts.issue_token(self.data, self.second.account_id, actor="admin", ttl_hours=1,
                                      now=datetime.now(timezone.utc)-timedelta(hours=2))
        response = await self.client.get("/api/v1/me", headers={"Authorization": "Bearer " + expired.token})
        self.assertEqual(response.status_code, 401)
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.second))).status_code, 200)

    async def test_role_changes_affect_next_request(self):
        denied = await self.client.get(f"/api/v1/traces/{TRACE_ID}", headers=self.headers(self.first))
        self.assertEqual(denied.status_code, 403)
        accounts.set_account_roles(self.data, self.first.account_id, ("investigator",), actor="admin")
        me = await self.client.get("/api/v1/me", headers=self.headers(self.first))
        self.assertEqual(me.json()["permissions"], ["watermark:extract", "trace:read"])
        allowed_but_missing = await self.client.get(f"/api/v1/traces/{TRACE_ID}", headers=self.headers(self.first))
        self.assertEqual(allowed_but_missing.status_code, 404)
        forbidden = await self.client.get(f"/api/v1/artifacts/{ARTIFACT_ID}", headers=self.headers(self.first))
        self.assertEqual(forbidden.status_code, 403)

    async def test_dev_mode_does_not_accept_personal_tokens_or_change_a_running_mode(self):
        self.config.write_text("{}", encoding="utf-8")
        with patch.dict(os.environ, {"VWT_DEV_EXPORT_TOKEN": "dev-only-token"}):
            dev_app = create_app()
        dev_client = self.client_for(dev_app)
        response = await dev_client.get("/api/v1/me", headers={"Authorization": "Bearer dev-only-token"})
        self.assertEqual(response.json()["account_id"], "dev-exporter")
        self.assertEqual((await dev_client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 401)
        self.assertEqual((await self.client.get("/api/v1/me", headers=self.headers(self.first))).status_code, 200)
        self.assertEqual((await self.client.get("/api/v1/me",
                         headers={"Authorization": "Bearer dev-only-token"})).status_code, 401)
        self.assertEqual(self.app.openapi(), dev_app.openapi())

    async def test_local_startup_rejects_even_empty_dev_environment_before_creating_data(self):
        for variable in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN"):
            wrong_directory = self.data / variable
            with self.subTest(variable=variable), patch.dict(os.environ, {
                    variable: "", "VWT_DATA_DIR": str(wrong_directory)}):
                with self.assertRaises(ValueError):
                    create_app()
            self.assertFalse(wrong_directory.exists())

    async def test_restart_preserves_personal_accounts_and_revocation(self):
        accounts.revoke_token(self.data, self.tokens[self.first.account_id].credential_id, actor="admin")
        restarted = self.client_for(create_app())
        self.assertEqual((await restarted.get("/api/v1/me", headers=self.headers(self.first))).status_code, 401)
        response = await restarted.get("/api/v1/me", headers=self.headers(self.second))
        self.assertEqual(response.json()["account_id"], self.second.account_id)

    def seed_source(self, owner, asset_id):
        media = self.data / "assets" / (asset_id + ".mp4")
        media.parent.mkdir(exist_ok=True)
        media.write_bytes(b"fixture")
        with open_database(self.data) as db, db:
            db.execute("INSERT INTO assets VALUES (?, 'source', ?, ?, 7, 'h264', '2099-01-01T00:00:00Z')",
                       (asset_id, owner.account_id, media.name))

    async def submit(self, owner, asset_id, key="same-key"):
        return await self.client.post("/api/v1/jobs", headers={**self.headers(owner), "Idempotency-Key": key},
                                      json={"type": "embed", "asset_id": asset_id})

    async def test_assets_jobs_and_idempotency_remain_scoped_to_personal_account(self):
        self.seed_source(self.first, "first")
        self.seed_source(self.second, "second")
        denied = await self.submit(self.second, "first")
        self.assertEqual(denied.status_code, 404)
        first, second = await self.submit(self.first, "first"), await self.submit(self.second, "second")
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(second.status_code, 202, second.text)
        self.assertNotEqual(first.json()["job_id"], second.json()["job_id"])
        self.assertEqual((await self.submit(self.first, "first")).json(), first.json())
        path = first.headers["location"]
        self.assertEqual((await self.client.get(path, headers=self.headers(self.first))).status_code, 200)
        self.assertEqual((await self.client.get(path, headers=self.headers(self.second))).status_code, 404)
        accounts.set_account_roles(self.data, self.first.account_id, ("investigator",), actor="admin")
        self.assertEqual((await self.submit(self.first, "first")).status_code, 403)
        self.assertEqual((await self.client.get(path, headers=self.headers(self.first))).status_code, 403)
        with open_database(self.data) as db:
            row = db.execute("SELECT account_id, permissions_json, status FROM jobs WHERE job_id = ?",
                             (first.json()["job_id"],)).fetchone()
        self.assertEqual(tuple(row), (self.first.account_id, '["watermark:embed"]', "queued"))

    async def test_download_and_trace_keep_owner_and_permission_snapshot(self):
        media = export_path(self.data, "personal-fixture")
        media.parent.mkdir(exist_ok=True)
        media.write_bytes(b"download fixture")
        with open_database(self.data) as db, db:
            db.execute("""INSERT INTO export_records (job_id, artifact_id, trace_id, asset_id, account_id,
                          permissions_json, issued_at, artifact_ready_at, artifact_expires_at) VALUES
                          ('personal-fixture', ?, ?, 'source', ?, '["watermark:embed"]',
                           '2020-01-01T00:00:00Z', '2020-01-01T00:00:01Z', '2099-01-01T00:00:00Z')""",
                       (ARTIFACT_ID, TRACE_ID, self.first.account_id))
        download = f"/api/v1/artifacts/{ARTIFACT_ID}"
        self.assertEqual((await self.client.get(download, headers=self.headers(self.first))).content, b"download fixture")
        self.assertEqual((await self.client.get(download, headers=self.headers(self.second))).status_code, 404)
        self.assertEqual((await self.client.get(download, headers=self.headers(self.investigator))).status_code, 403)
        accounts.set_account_roles(self.data, self.first.account_id, ("investigator",), actor="admin")
        trace = await self.client.get(f"/api/v1/traces/{TRACE_ID}", headers=self.headers(self.investigator))
        self.assertEqual(trace.status_code, 200)
        self.assertEqual(trace.json()["requested_by"], {"account_id": self.first.account_id,
                                                       "permissions_at_request": ["watermark:embed"]})
        with open_database(self.data) as db:
            row = db.execute("SELECT account_id, status_code FROM audit_events WHERE event_type='trace_lookup'").fetchone()
        self.assertEqual(tuple(row), (self.investigator.account_id, 200))

    async def test_authentication_storage_failure_is_sanitized_503_and_health_stays_available(self):
        for error in (sqlite3.OperationalError("sensitive diagnostic"), OSError("secret-path"), ValueError("bad role")):
            with self.subTest(error_type=type(error).__name__), patch("vwt_api.app.authenticate_token", side_effect=error):
                response = await self.client.get("/api/v1/me", headers=self.headers(self.first))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["error"]["code"], "service_unavailable")
                self.assertNotIn(str(error), response.text)
                self.assertEqual((await self.client.get("/api/v1/health")).status_code, 200)
        self.assertNotIn(self.tokens[self.first.account_id].token, self.logs.getvalue())
        self.assertNotIn("sensitive diagnostic", self.logs.getvalue())

    async def test_contract_describes_503_for_each_protected_operation(self):
        contract = json.loads((Path(__file__).resolve().parents[1]/"docs"/"openapi.json").read_text(encoding="utf-8"))
        for path, methods in contract["paths"].items():
            if path == "/api/v1/health":
                continue
            for method in methods:
                if method in ("get", "post"):
                    with self.subTest(path=path, method=method):
                        self.assertIn("503", methods[method]["responses"])
                        self.assertIn("503", self.app.openapi()["paths"][path][method]["responses"])

    async def test_missing_credential_table_fails_closed_without_recreating_it(self):
        with open_database(self.data) as db, db:
            db.execute("DROP TABLE account_credentials")
        response = await self.client.get("/api/v1/me", headers=self.headers(self.first))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "service_unavailable")
        self.assertNotIn("account_credentials", response.text)
        self.assertEqual((await self.client.get("/api/v1/health")).status_code, 200)
        with open_database(self.data) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='account_credentials'").fetchone())


if __name__ == "__main__":
    unittest.main()
