import io
import json
import logging
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from vwt_api.app import create_app, request_logger
from vwt_api.cleanup import clean_expired_media
from vwt_api.exports import export_path
from vwt_api.storage import open_database

ARTIFACT_ID = "0123456789abcdef0123456789abcdef"
TRACE_ID = "3b83de6b"
EXPORT_TOKEN = "test-exporter-token"
INVESTIGATE_TOKEN = "test-investigator-token"


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name)
        config = self.data_dir / "test-config.yml"
        config.write_text("{}", encoding="utf-8")
        environment = patch.dict(os.environ, {
            "VWT_CONFIG": str(config), "VWT_DATA_DIR": str(self.data_dir),
            "VWT_DEV_EXPORT_TOKEN": EXPORT_TOKEN, "VWT_DEV_INVESTIGATOR_TOKEN": INVESTIGATE_TOKEN,
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.logs = io.StringIO()
        handlers = patch.object(request_logger, "handlers", [logging.StreamHandler(self.logs)])
        handlers.start()
        self.addCleanup(handlers.stop)

        self.app = create_app()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.exporter = {"Authorization": f"Bearer {EXPORT_TOKEN}"}
        self.investigator = {"Authorization": f"Bearer {INVESTIGATE_TOKEN}"}
        self.artifact_url = f"/api/v1/artifacts/{ARTIFACT_ID}"
        self.trace_url = f"/api/v1/traces/{TRACE_ID}"
        self.file = export_path(self.data_dir, "fixture-job")
        self.file.parent.mkdir()
        self.file.write_bytes(b"synthetic file for the download test")
        with open_database(self.data_dir) as db, db:
            db.execute("""INSERT INTO export_records VALUES (
                'fixture-job', ?, ?, 'source', 'dev-exporter', '["watermark:embed"]',
                '2020-01-01T00:00:00Z', '2020-01-01T00:00:01Z', '2099-01-01T00:00:00Z')""",
                (ARTIFACT_ID, TRACE_ID))

    async def test_download_and_trace_access_are_audited(self):
        self.assertEqual((await self.client.get(self.artifact_url)).status_code, 401)
        response = await self.client.get(self.artifact_url, headers=self.investigator)
        self.assertEqual(response.status_code, 403)
        response = await self.client.get(self.artifact_url, headers=self.exporter)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.file.read_bytes())
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertIn("attachment", response.headers["content-disposition"])

        self.assertEqual((await self.client.get(self.trace_url, headers=self.exporter)).status_code, 403)
        response = await self.client.get(self.trace_url, headers=self.investigator)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["requested_by"]["account_id"], "dev-exporter")
        response = await self.client.get("/api/v1/traces/bad-input", headers=self.investigator)
        self.assertEqual(response.status_code, 404)

        with open_database(self.data_dir) as db:
            rows = db.execute("""SELECT event_type, account_id, resource_id, status_code, request_id
                                 FROM audit_events ORDER BY audit_id""").fetchall()
        self.assertEqual([tuple(row)[:4] for row in rows], [
            ("artifact_download_requested", None, ARTIFACT_ID, 401),
            ("artifact_download_requested", "dev-investigator", ARTIFACT_ID, 403),
            ("artifact_download_requested", "dev-exporter", ARTIFACT_ID, 200),
            ("trace_lookup", "dev-exporter", TRACE_ID, 403),
            ("trace_lookup", "dev-investigator", TRACE_ID, 200),
            ("trace_lookup", "dev-investigator", None, 404),
        ])
        logs = {entry["request_id"]: entry for entry in map(json.loads, self.logs.getvalue().splitlines())}
        for row in rows:
            self.assertEqual(logs[row["request_id"]]["status_code"], row["status_code"])
        self.assertNotIn(EXPORT_TOKEN, self.logs.getvalue())
        self.assertNotIn(INVESTIGATE_TOKEN, self.logs.getvalue())

    async def test_cleanup_removes_an_expired_download_but_preserves_its_trace(self):
        with open_database(self.data_dir) as db, db:
            db.execute("UPDATE export_records SET artifact_expires_at = '2020-01-02T00:00:00Z'")
        response = await self.client.get(self.artifact_url, headers=self.exporter)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(clean_expired_media(self.data_dir, apply=True)["artifacts"], [self.file.name])
        self.assertFalse(self.file.is_file())
        response = await self.client.get(self.trace_url, headers=self.investigator)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["trace_id"], TRACE_ID)

    async def test_all_contract_operations_are_registered(self):
        contract_file = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
        contract = json.loads(contract_file.read_text(encoding="utf-8"))
        runtime = self.app.openapi()["paths"]
        for path, definition in contract["paths"].items():
            for method, operation in definition.items():
                if method in {"get", "post"}:
                    with self.subTest(path=path, method=method):
                        self.assertEqual(runtime[path][method]["operationId"], operation["operationId"])
