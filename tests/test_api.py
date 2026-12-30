import io
import json
import logging
import os
import unittest
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from vwt_api.app import create_app, request_logger
from vwt_api.cleanup import clean_expired_media
from vwt_api.exports import export_path
from vwt_api.storage import open_database
from vwt_api.config import Settings
from vwt_api.jobs import EmbedInput, JobError, claim_job, finish_export, finish_job, submit_job, update_export_progress
from vwt_api.worker import run_worker

ARTIFACT_ID = "0123456789abcdef0123456789abcdef"
TRACE_ID = "3b83de6b"
EXPORT_TOKEN = "test-exporter-token"
INVESTIGATE_TOKEN = "test-investigator-token"


def media_probe_result(command, container, codec="h264", brand=""):
    output = json.dumps({"streams": [{"codec_name": codec}],
                         "format": {"format_name": container, "tags": {"major_brand": brand}}})
    return CompletedProcess(command, 0, output.encode(), b"")


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def submit_sample(self, key, **options):
        path = self.data_dir / "assets" / "sample.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        with open_database(self.data_dir) as db, db:
            db.execute("""INSERT OR IGNORE INTO assets VALUES
                          ('sample','sample','dev-investigator','sample.mp4',7,'h264','2099-01-01T00:00:00Z')""")
        return await self.client.post("/api/v1/jobs", headers={**self.investigator, "Idempotency-Key": key},
                                      json={"type": "extract", "asset_id": "sample", **options})

    def process_sample(self, engine):
        engine.profile_id = "videoseal-repeat32-v1"
        engine.embedding_device = "cpu"
        with (patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
              patch("vwt_api.worker.shutil.which", side_effect=lambda path: path),
              patch("vwt_api.worker.log_event")):
            run_worker(Settings(data_dir=self.data_dir, videoseal_model=Path("unused"),
                                probe_timeout_seconds=17), once=True)

    async def test_review_is_strict_opt_in_and_part_of_retry_identity(self):
        for invalid in (None, 1, "true"):
            self.assertEqual((await self.submit_sample("invalid", experimental_review=invalid)).status_code, 422)
        headers = {**self.exporter, "Idempotency-Key": "invalid"}
        for kind, status in (("embed", 422), ("extract", 403)):
            response = await self.client.post("/api/v1/jobs", headers=headers,
                                              json={"type": kind, "asset_id": "sample", "experimental_review": True})
            self.assertEqual(response.status_code, status)
        plain = await self.submit_sample("plain")
        self.assertEqual(plain.status_code, 202, plain.text)
        self.assertEqual((await self.submit_sample("plain", experimental_review=False)).json(), plain.json())
        conflict = await self.submit_sample("plain", experimental_review=True)
        self.assertEqual(conflict.status_code, 409)
        engine = Mock()
        engine.extract.return_value = {"decode_status": "not_detected", "matches": []}
        self.process_sample(engine)
        response = await self.client.get(plain.headers["Location"], headers=self.investigator)
        self.assertEqual(response.json()["result"], engine.extract.return_value)
        engine.extract_multi_window.assert_not_called()

    async def test_review_survives_restart_and_keeps_short_candidates_separate(self):
        accepted = await self.submit_sample("review", experimental_review=True)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        url = accepted.headers["Location"]
        self.assertTrue(claim_job(self.data_dir).experimental_review)
        self.assertEqual((await self.client.get(url, headers=self.exporter)).status_code, 404)
        original = {"decode_status": "inconclusive", "matches": []}
        review = {"research_only": True, "additional_trace_ids": [TRACE_ID], "review_intervals": [
            {"trace_id": TRACE_ID, "first_sample_ms": 80, "last_sample_ms": 320, "regular_hits": 0, "short_hits": 1}]}
        engine = Mock()
        engine.extract_multi_window.return_value = {**review, "original_result": original, "window_hits": []}
        self.process_sample(engine)
        engine.extract.assert_not_called()
        options = engine.extract_multi_window.call_args.kwargs
        self.assertTrue(options["window_times"])
        self.assertEqual(options["probe_timeout_seconds"], 17)
        response = await self.client.get(url, headers=self.investigator)
        self.assertEqual(response.json()["result"], {**original, "review": review})
        retry = await self.submit_sample("review", experimental_review=True)
        self.assertEqual(retry.headers["Location"], url)
        self.assertEqual(retry.json()["status"], "succeeded")

    async def test_review_distinguishes_empty_from_missing_timing(self):
        for index, intervals in enumerate(([], None)):
            accepted = await self.submit_sample(str(index), experimental_review=True)
            engine = Mock()
            report = {"research_only": True, "additional_trace_ids": [],
                      "original_result": {"decode_status": "not_detected", "matches": []}}
            if intervals is not None:
                report["review_intervals"] = intervals
            engine.extract_multi_window.return_value = report
            self.process_sample(engine)
            response = await self.client.get(accepted.headers["Location"], headers=self.investigator)
            job = response.json()
            if intervals is None:
                self.assertEqual(job["status"], "failed")
                self.assertIsNone(job["result"])
                self.assertEqual(job["error"]["code"], "processing_failed")
            else:
                self.assertEqual(job["result"]["review"], {"research_only": True, "additional_trace_ids": [],
                                                           "review_intervals": []})

    async def test_cache_policy_switch_freezes_new_jobs_and_preserves_retries(self):
        for asset_id, purpose, owner in [('source', 'source', 'dev-exporter'),
                                          ('sample', 'sample', 'dev-investigator')]:
            path = self.data_dir / 'assets' / (asset_id + '.mp4')
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'fixture')
            with open_database(self.data_dir) as db, db:
                db.execute("INSERT INTO assets VALUES (?, ?, ?, ?, 7, 'h264', '2099-01-01T00:00:00Z')",
                           (asset_id, purpose, owner, path.name))

        async def submit(enabled, key, *, extract=False, visible=False):
            Path(os.environ['VWT_CONFIG']).write_text(
                'videoseal_device: cpu\nvideoseal_experimental_cpu_cache: ' + str(enabled).lower() + '\n',
                encoding='utf-8')
            app = create_app()
            self.assertEqual(app.openapi(), self.app.openapi())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                headers = {**(self.investigator if extract else self.exporter), 'Idempotency-Key': key}
                body = {'type': 'extract', 'asset_id': 'sample'} if extract else {
                    'type': 'embed', 'asset_id': 'source', 'visible_watermark': visible}
                return await client.post('/api/v1/jobs', headers=headers, json=body)

        old = await submit(False, 'old')
        self.assertEqual(old.status_code, 202, old.text)
        retry_old = await submit(True, 'old')
        self.assertEqual(retry_old.status_code, 202, retry_old.text)
        self.assertEqual(retry_old.json(), old.json())
        cached = await submit(True, 'cached')
        self.assertEqual(cached.status_code, 202, cached.text)
        retry_cached = await submit(False, 'cached')
        self.assertEqual(retry_cached.status_code, 202, retry_cached.text)
        self.assertEqual(retry_cached.json(), cached.json())
        newer = await submit(False, 'new-old')
        self.assertEqual(newer.status_code, 202, newer.text)
        investigation = await submit(True, 'investigation', extract=True)
        self.assertEqual(investigation.status_code, 202, investigation.text)
        conflict = await submit(True, 'cached', visible=True)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['error']['code'], 'idempotency_conflict')
        with open_database(self.data_dir) as db:
            profiles = {row['job_id']: row['watermark_profile'] for row in db.execute('SELECT * FROM jobs')}
            self.assertEqual(db.execute('SELECT count(*) FROM trace_reservations').fetchone()[0], 3)
        self.assertEqual(profiles, {
            old.json()['job_id']: 'videoseal-repeat32-v1',
            cached.json()['job_id']: 'videoseal-repeat32-cpu-cache-experimental-v1',
            newer.json()['job_id']: 'videoseal-repeat32-v1',
            investigation.json()['job_id']: 'videoseal-repeat32-v1',
        })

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
            db.execute("""INSERT INTO export_records (job_id, artifact_id, trace_id, asset_id, account_id,
                          permissions_json, issued_at, artifact_ready_at, artifact_expires_at) VALUES (
                'fixture-job', ?, ?, 'source', 'dev-exporter', '["watermark:embed"]',
                '2020-01-01T00:00:00Z', '2020-01-01T00:00:01Z', '2099-01-01T00:00:00Z')""",
                (ARTIFACT_ID, TRACE_ID))

    def export_url(self, owner="dev-exporter"):
        path = self.data_dir / "assets" / "source.mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        with open_database(self.data_dir) as db, db:
            db.execute("INSERT INTO assets VALUES ('source','source',?,'source.mp4',7,'h264','2099-01-01T00:00:00Z')",
                       (owner,))
        job = submit_job(self.data_dir, owner, "export", EmbedInput(type="embed", asset_id="source"))
        return f"/api/v1/jobs/{job.job_id}"

    async def test_cancel_queued_export_permissions_and_retry(self):
        url = self.export_url() + "/cancel"
        self.assertEqual((await self.client.post(url)).status_code, 401)
        self.assertEqual((await self.client.post(url, headers=self.investigator)).status_code, 403)
        for _ in range(2):
            response = await self.client.post(url, headers=self.exporter)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], "failed")
            self.assertEqual(response.json()["error"]["code"], "cancelled")
        self.assertIsNone(claim_job(self.data_dir))

    async def test_cancel_hides_other_account_and_extract(self):
        url = self.export_url("another-exporter")
        sample = await self.submit_sample("extract")
        for endpoint in (url, sample.headers["location"], "/api/v1/jobs/missing"):
            response = await self.client.post(endpoint + "/cancel", headers=self.exporter)
            self.assertEqual(response.status_code, 404)
        self.assertIsNotNone(claim_job(self.data_dir))
        self.assertIsNotNone(claim_job(self.data_dir))

    async def test_cancel_running_export_and_poll(self):
        url = self.export_url()
        job = claim_job(self.data_dir)
        update_export_progress(self.data_dir, job.job_id, 47, 12)
        state = (await self.client.get(url, headers=self.exporter)).json()
        self.assertEqual(state["embed_remaining_seconds"], 12)
        self.assertFalse(state["cancel_requested"])
        for _ in range(2):
            response = await self.client.post(url + "/cancel", headers=self.exporter)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["cancel_requested"])
            self.assertIsNone(response.json()["embed_remaining_seconds"])
            self.assertEqual(response.json()["progress"], 47)
        finish_job(self.data_dir, job, JobError(code="processing_failed", message="fixture"))
        self.assertEqual((await self.client.get(url, headers=self.exporter)).json()["error"]["code"], "cancelled")

    async def test_late_cancel_preserves_download_and_trace(self):
        url = self.export_url()
        job = claim_job(self.data_dir)
        export_path(self.data_dir, job.job_id).write_bytes(b"published")
        self.assertEqual(finish_export(self.data_dir, job, 24), "succeeded")
        self.assertEqual((await self.client.post(url + "/cancel", headers=self.exporter)).status_code, 409)
        state = (await self.client.get(url, headers=self.exporter)).json()
        self.assertEqual(state["progress"], 100)
        artifact = "/api/v1/artifacts/" + state["result"]["artifact_id"]
        self.assertEqual((await self.client.get(artifact, headers=self.exporter)).content, b"published")
        trace = await self.client.get("/api/v1/traces/" + job.trace_id, headers=self.investigator)
        self.assertEqual(trace.json()["trace_id"], job.trace_id)

    async def test_cannot_cancel_finished_export(self):
        url = self.export_url()
        finish_job(self.data_dir, claim_job(self.data_dir), JobError(code="processing_failed", message="fixture"))
        response = await self.client.post(url + "/cancel", headers=self.exporter)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "job_finished")

    async def test_remote_report_disabled_in_dev_mode(self):
        report = {"report_id": "1"*32, "observed_at": "2026-01-01T00:00:00Z",
                  "fingerprint_prefix": "a"*12, "size_bytes": 42, "sha256": "a"*64}
        response = await self.client.post("/api/v1/terminal-observations", json=report, headers=self.investigator)
        self.assertEqual(response.status_code, 401)

    async def test_observations_require_local_investigator(self):
        response = await self.client.get(self.trace_url + "/export-observations", headers=self.investigator)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "local_account_required")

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
        self.assertNotIn("recording_source", response.json())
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

    async def test_upload_stores_normalized_mp4_for_h264_mpeg_ps(self):
        original = b"an MPEG-PS upload"
        normalized = b"the normalized MP4"

        def media_tool(command, **kwargs):
            path = Path(command[-1])
            if "-show_entries" in command:
                if path.read_bytes() == original:
                    return media_probe_result(command, "mpeg")
                self.assertEqual(path.read_bytes(), normalized)
                return media_probe_result(command, "mov,mp4", brand="isom")
            self.assertEqual(command[command.index("-c:v") + 1], "copy")
            self.assertEqual(Path(command[command.index("-i") + 1]).read_bytes(), original)
            path.write_bytes(normalized)
            return CompletedProcess(command, 0)

        with patch("vwt_api.assets.subprocess.run", side_effect=media_tool):
            denied = await self.client.post("/api/v1/assets", headers=self.investigator,
                                            data={"purpose": "source"}, files={"file": ("export.mp4", original)})
            response = await self.client.post("/api/v1/assets", headers=self.exporter,
                                              data={"purpose": "source"}, files={"file": ("export.mp4", original)})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(response.status_code, 201, response.text)
        filename = response.json()["asset_id"] + ".mp4"
        self.assertEqual((self.data_dir / "assets" / filename).read_bytes(), normalized)
        with open_database(self.data_dir) as db:
            row = db.execute("SELECT filename, size_bytes, codec FROM assets").fetchone()
        self.assertEqual(tuple(row), (filename, len(normalized), "h264"))

    async def test_upload_preserves_standard_mp4_bytes(self):
        contents = b"an already standard MP4"

        def media_tool(command, **kwargs):
            self.assertIn("-show_entries", command)
            return media_probe_result(command, "mov,mp4", brand="isom")

        with patch("vwt_api.assets.subprocess.run", side_effect=media_tool):
            response = await self.client.post("/api/v1/assets", headers=self.exporter,
                                              data={"purpose": "source"}, files={"file": ("input.mp4", contents)})
        self.assertEqual(response.status_code, 201, response.text)
        path = self.data_dir / "assets" / (response.json()["asset_id"] + ".mp4")
        self.assertEqual(path.read_bytes(), contents)

    async def test_upload_leaves_no_asset_if_mpeg_ps_normalization_fails(self):
        for result, status, code in [
            ("unsupported_codec", 415, "unsupported_media"),
            ("damaged_stream", 422, "media_probe_failed"),
            ("missing_ffmpeg", 503, "service_unavailable"),
            ("timeout", 503, "service_unavailable"),
        ]:
            with self.subTest(result=result):
                def media_tool(command, **kwargs):
                    if "-show_entries" in command:
                        codec = "mpeg2video" if result == "unsupported_codec" else "h264"
                        return media_probe_result(command, "mpeg", codec)
                    Path(command[-1]).write_bytes(b"partial MP4")
                    if result == "missing_ffmpeg":
                        raise FileNotFoundError
                    if result == "timeout":
                        raise TimeoutExpired(command, 1)
                    return CompletedProcess(command, 1)

                with patch("vwt_api.assets.subprocess.run", side_effect=media_tool):
                    response = await self.client.post(
                        "/api/v1/assets", headers=self.exporter, data={"purpose": "source"},
                        files={"file": ("export.mp4", b"not a playable MP4")},
                    )
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()["error"]["code"], code)
                self.assertEqual(list((self.data_dir / "assets").iterdir()), [])
                with open_database(self.data_dir) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 0)
