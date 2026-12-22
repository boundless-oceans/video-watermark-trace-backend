import json
import os
import socket
import sqlite3
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import uvicorn
from fastapi.testclient import TestClient

from vwt_api import accounts, removable_watch, terminal_audit, terminal_cli
from vwt_api.app import create_app
from vwt_api.errors import ApiError
from vwt_api.exports import export_path
from vwt_api.observation_outbox import ObservationOutbox, pending_status
from vwt_api.terminal_write_client import _request
from vwt_api.storage import open_database


class TerminalAuditTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "data"
        config = Path(directory.name) / "local.yml"
        config.write_text("auth_mode: local\n", encoding="utf-8")
        env = patch.dict(os.environ, {"VWT_CONFIG": str(config), "VWT_DATA_DIR": str(self.data)})
        env.start()
        self.addCleanup(env.stop)
        for name in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN", "VWT_RECORDINGS_ROOT"):
            os.environ.pop(name, None)
        self.client = TestClient(create_app())
        self.addCleanup(self.client.close)
        self.exporter = self.person("exporter")
        self.investigator = self.person("investigator")
        self.other = self.person("exporter")
        self.artifact, self.trace = self.export(self.exporter.account_id, "1")
        self.terminal_id = terminal_audit.register_terminal(self.data, self.exporter.account_id, "terminal")
        self.issued = terminal_audit.issue_credential(self.data, self.terminal_id, 1)
        self.event = {"event_id": str(uuid4()), "artifact_id": self.artifact,
                      "occurred_at": "2026-12-12T12:30:00+08:00", "outcome": "succeeded", "readback": "matched"}

    def person(self, role):
        return accounts.create_account(self.data, role, [role], actor="test")

    def export(self, account_id, digit):
        artifact, trace = digit * 32, digit * 8
        with open_database(self.data) as db, db:
            db.execute("""INSERT INTO export_records(job_id, artifact_id, trace_id, asset_id, account_id,
                       permissions_json, issued_at, artifact_ready_at, artifact_expires_at)
                       VALUES (?, ?, ?, ?, ?, '["watermark:embed"]', ?, ?, ?)""",
                       (uuid4().hex, artifact, trace, uuid4().hex, account_id, "2026-12-12T04:00:00Z",
                        "2026-12-12T04:00:00Z", "2026-12-12T05:00:00Z"))
        return artifact, trace

    def post(self, body=None, token=None):
        return self.client.post("/api/v1/terminal-events", json=self.event if body is None else body,
                                headers={"Authorization": "Bearer " + (token or self.issued["token"])})

    def query(self, person=None, trace=None, **params):
        token = accounts.issue_token(self.data, (person or self.investigator).account_id, ttl_hours=1, actor="test").token
        return self.client.get(f"/api/v1/traces/{trace or self.trace}/terminal-events", params=params,
                               headers={"Authorization": "Bearer " + token})

    def test_binding_check_requires_active_credential_for_same_terminal(self):
        path = "/api/v1/terminal-observations/check-binding"
        previous = self.issued["credential_id"]
        replacement = terminal_audit.issue_credential(self.data, self.terminal_id, 1)
        other = terminal_audit.register_terminal(self.data, self.exporter.account_id, "terminal")
        foreign = terminal_audit.issue_credential(self.data, other, 1)

        def check(issued, old=previous):
            return self.client.post(path, json={"previous_credential_id": old},
                                    headers={"Authorization": "Bearer " + issued["token"]})

        with open_database(self.data) as db, db:
            db.execute("UPDATE terminal_credentials SET expires_at=issued_at WHERE credential_id=?", (previous,))
        self.assertEqual(check(replacement).status_code, 204)
        self.assertEqual(check(self.issued).status_code, 401)
        self.assertEqual(check(foreign).status_code, 403)
        self.assertEqual(check(replacement, "0"*32).status_code, 403)
        self.assertEqual(check(replacement, "invalid").status_code, 422)
        with patch("vwt_api.app.check_observation_binding", side_effect=sqlite3.OperationalError("private")):
            response = check(replacement)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private", response.text)
        terminal_audit.disable_terminal(self.data, self.terminal_id)
        self.assertEqual(check(replacement).status_code, 403)

    def test_http_outbox_recovers_after_outage_lost_ack_and_rotation(self):
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET artifact_size_bytes=5, artifact_sha256=?", ("a"*64,))
        folder = self.data / "outbox"
        folder.mkdir()
        # Reserve the same endpoint for the outage and recovery without touching network settings.
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        deferred = threading.Event()
        drained = threading.Event()
        accepted = []

        def report(event, **fields):
            if event == "observation_deferred":
                deferred.set()
            elif event == "observation_accepted":
                accepted.append(fields["report_id"])
                if len(accepted) == 2:
                    drained.set()

        def queue(credential):
            token = credential["token"]
            return ObservationOutbox(
                folder, base, credential["credential_id"],
                lambda item: removable_watch._submit(base, token, item), report,
                verify_previous=lambda old: removable_watch._verify_previous(base, token, old),
            )

        ids = [uuid4().hex, uuid4().hex]
        with queue(self.issued) as offline:
            for index, identifier in enumerate(ids):
                offline.enqueue(terminal_audit.ObservationReport(
                    report_id=identifier, observed_at=f"2026-01-01T00:0{index}:00Z",
                    size_bytes=5, sha256="a"*64, fingerprint_prefix="b"*12,
                ))
            self.assertTrue(deferred.wait(12))
        self.assertEqual(pending_status(folder)["pending_count"], 2)

        # A gateway loses both successful responses during the client's short retry cycle.
        app = self.client.app
        lost = []

        @app.middleware("http")
        async def lose_ack(request, call_next):
            response = await call_next(request)
            if (request.url.path == "/api/v1/terminal-observations"
                    and response.status_code == 204 and len(lost) < 2):
                lost.append(response.status_code)
                response.status_code = 503
            return response

        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(server.started)
            deferred.clear()
            with queue(self.issued):
                self.assertTrue(deferred.wait(10))
            self.assertEqual(lost, [204, 204])
            self.assertEqual(pending_status(folder)["pending_count"], 2)
            token = accounts.issue_token(self.data, self.investigator.account_id, ttl_hours=1, actor="test").token

            def lookup():
                with _request(base, f"/api/v1/traces/{self.trace}/export-observations", token) as response:
                    return json.load(response)["items"]

            first, = lookup()
            terminal_audit.revoke_credential(self.data, self.issued["credential_id"])
            other = terminal_audit.register_terminal(self.data, self.exporter.account_id, "terminal")
            with self.assertRaises(ApiError) as error:
                queue(terminal_audit.issue_credential(self.data, other, 1))
            self.assertEqual(error.exception.code, "outbox_binding_denied")
            replacement = terminal_audit.issue_credential(self.data, self.terminal_id, 1)
            with queue(replacement):
                self.assertTrue(drained.wait(10))
            self.assertEqual(accepted, ids)
            self.assertEqual(pending_status(folder)["pending_count"], 0)
            records = lookup()
            self.assertEqual(len(records), 2)
            self.assertIn(first, records)
            self.assertEqual(len({row["observed_at"] for row in records}), 2)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

    def test_outbox_replays_after_server_commit_without_ack(self):
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET artifact_size_bytes=5, artifact_sha256=?", ("a"*64,))
        item = terminal_audit.ObservationReport(report_id=uuid4().hex, observed_at="2026-01-01T00:00:00Z",
                                               size_bytes=5, sha256="a"*64, fingerprint_prefix="b"*12)
        terminal = {"Authorization": "Bearer " + self.issued["token"]}
        responses = []

        def send(report):
            response = self.client.post("/api/v1/terminal-observations",
                                        json=report.model_dump(mode="json"), headers=terminal)
            responses.append(response.status_code)
            if len(responses) == 1:
                raise TimeoutError("lost acknowledgement")

        with TemporaryDirectory() as tmp:
            args = (Path(tmp).resolve(), "https://example.test", self.issued["credential_id"], send, lambda **e: None)
            first = ObservationOutbox(*args)
            first.enqueue(item)
            with self.assertRaises(TimeoutError):
                first._deliver_one()
            terminal_audit.revoke_credential(self.data, self.issued["credential_id"])
            replacement = terminal_audit.issue_credential(self.data, self.terminal_id, 1)
            terminal = {"Authorization": "Bearer " + replacement["token"]}
            def verify(old):
                response = self.client.post("/api/v1/terminal-observations/check-binding",
                                            json={"previous_credential_id": old}, headers=terminal)
                return response.status_code == 204
            restarted = ObservationOutbox(args[0], args[1], replacement["credential_id"], send, args[4],
                                          verify_previous=verify)
            self.assertTrue(restarted._deliver_one())
            self.assertFalse(restarted._deliver_one())
        self.assertEqual(responses, [204, 204])
        token = accounts.issue_token(self.data, self.investigator.account_id, ttl_hours=1, actor="test").token
        page = self.client.get(f"/api/v1/traces/{self.trace}/export-observations",
                               headers={"Authorization": "Bearer " + token})
        self.assertEqual(len(page.json()["items"]), 1)

    def test_remote_observation_keeps_matching_private_and_retries_safe(self):
        spec = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
        path = "/api/v1/terminal-observations"
        body = json.loads(spec.read_text(encoding="utf-8"))["paths"][path]["post"]["requestBody"][
            "content"]["application/json"]["example"]
        headers = {"Authorization": "Bearer " + self.issued["token"]}
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET artifact_size_bytes=?, artifact_sha256=?",
                       (body["size_bytes"], body["sha256"]))
        miss = body | {"report_id": uuid4().hex, "size_bytes": 10}
        for payload in (miss, body, body, miss):
            response = self.client.post(path, json=payload, headers=headers)
            self.assertEqual((response.status_code, response.content), (204, b""))
        token = accounts.issue_token(self.data, self.investigator.account_id, ttl_hours=1, actor="test").token
        personal = {"Authorization": "Bearer " + token}
        page = self.client.get(f"/api/v1/traces/{self.trace}/export-observations", headers=personal)
        item, = page.json()["items"]
        self.assertEqual(item["terminal_id"], self.terminal_id)
        self.assertEqual(item["fingerprint_prefix"], body["fingerprint_prefix"])
        self.assertNotIn(body["sha256"], page.text)
        self.assertEqual(self.query().json()["items"], [])
        sim = terminal_audit.register_terminal(self.data, self.exporter.account_id, "simulation")
        simulated = terminal_audit.issue_credential(self.data, sim, 1)["token"]
        for auth, payload, status, code in (
            ({}, body, 401, "unauthorized"),
            (personal, body, 401, "unauthorized"),
            ({"Authorization": "Bearer " + simulated}, body, 403, "forbidden"),
            (headers, body | {"size_bytes": 10}, 409, "observation_conflict"),
            (headers, body | {"trace_id": self.trace}, 422, "invalid_request"),
            (headers, body | {"observed_at": "2026-01-01T00:00:00"}, 422, "invalid_request"),
        ):
            response = self.client.post(path, json=payload, headers=auth)
            self.assertEqual((response.status_code, response.json()["error"]["code"]), (status, code))
            self.assertNotIn(body["sha256"], response.text)
        with patch("vwt_api.app.accept_observation", side_effect=sqlite3.OperationalError("private")):
            response = self.client.post(path, json=body, headers=headers)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private", response.text)
        terminal_audit.revoke_credential(self.data, self.issued["credential_id"])
        self.assertEqual(self.client.post(path, json=body, headers=headers).status_code, 401)

    def test_observation_access_and_pagination(self):
        route = f"/api/v1/traces/{self.trace}/export-observations"
        def headers(person):
            token = accounts.issue_token(self.data, person.account_id, ttl_hours=1, actor="test").token
            return {"Authorization": "Bearer " + token}

        auth = headers(self.investigator)
        self.assertEqual(self.client.get(route).status_code, 401)
        terminal = {"Authorization": "Bearer " + self.issued["token"]}
        self.assertEqual(self.client.get(route, headers=terminal).status_code, 401)
        self.assertEqual(self.client.get(route, headers=headers(self.exporter)).status_code, 403)
        self.assertEqual(self.client.get(route.replace(self.trace, "ffffffff"), headers=auth).status_code, 404)
        self.assertEqual(self.client.get(route.replace(self.trace, "bad"), headers=auth).status_code, 422)
        for params in ({"limit": 101}, {"cursor": "wrong"}):
            self.assertEqual(self.client.get(route, headers=auth, params=params).status_code, 422)
        self.assertEqual(self.client.get(route, headers=auth).json(), {"items": [], "next_cursor": None})
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET artifact_size_bytes=5, artifact_sha256=?", ("a" * 64,))
        ids = [terminal_audit.record_observation(self.data, self.issued["token"], "a" * 12, [self.trace])
               for _ in range(2)]
        page = self.client.get(route, headers=auth, params={"limit": 1}).json()
        tail = self.client.get(route, headers=auth, params={"cursor": page["next_cursor"]}).json()
        self.assertIsNone(tail["next_cursor"])
        self.assertCountEqual([item["event_id"] for item in page["items"] + tail["items"]], ids)
        self.assertEqual(self.query().json()["items"], [])
        with patch("vwt_api.app.list_observations", side_effect=sqlite3.OperationalError("private")):
            failure = self.client.get(route, headers=auth)
            self.assertEqual(failure.status_code, 503)
            self.assertNotIn("private", failure.text)

    def test_write_check_requires_live_credentials_same_owner_and_available_artifact(self):
        route = f"/api/v1/artifacts/{self.artifact}/write-check"
        def personal(person):
            return "Bearer " + accounts.issue_token(self.data, person.account_id, ttl_hours=1, actor="test").token

        auth = {"Authorization": personal(self.exporter)}
        terminal = {"X-VWT-Terminal-Token": self.issued["token"]}
        fingerprint = "a" * 64
        volume = {"X-VWT-Volume-Fingerprint": fingerprint}
        headers = auth | terminal | volume
        for invalid in ({}, {"X-VWT-Volume-Fingerprint": "USB-01"}):
            self.assertEqual(self.client.post(route, headers=auth | terminal | invalid).status_code, 422)
        for incomplete in (auth, terminal):
            self.assertEqual(self.client.post(route, headers=incomplete | volume).status_code, 401)
        self.assertEqual(self.client.post(route, headers=headers).status_code, 403)
        other = terminal_audit.register_terminal(self.data, self.exporter.account_id, "terminal")
        terminal_audit.set_volume_allowed(self.data, other, fingerprint, allowed=True)
        self.assertEqual(self.client.post(route, headers=headers).status_code, 403)
        terminal_audit.set_volume_allowed(self.data, self.terminal_id, fingerprint, allowed=True)
        for person in (self.other, self.investigator):
            self.assertEqual(self.client.post(route, headers=terminal | volume | {
                "Authorization": personal(person)}).status_code, 403)
        simulated = terminal_audit.register_terminal(self.data, self.exporter.account_id, "simulation")
        fake = terminal_audit.issue_credential(self.data, simulated, 1)
        self.assertEqual(self.client.post(route, headers=auth | volume | {
            "X-VWT-Terminal-Token": fake["token"]}).status_code, 403)
        self.assertEqual(self.client.post(route, headers=headers).status_code, 404)
        with open_database(self.data) as db, db:
            job = db.execute("SELECT job_id FROM export_records WHERE artifact_id=?", (self.artifact,)).fetchone()
            db.execute("UPDATE export_records SET artifact_expires_at='2099-01-01T00:00:00Z'")
        self.assertEqual(self.client.post(route, headers=headers).status_code, 404)
        path = export_path(self.data, job["job_id"])
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"test")
        response = self.client.post(route, headers=headers)
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(response.content, b"")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["X-VWT-Volume-Fingerprint"], fingerprint)
        self.assertEqual(self.query().json()["items"], [])
        terminal_audit.set_volume_allowed(self.data, self.terminal_id, fingerprint, allowed=False)
        self.assertEqual(self.client.post(route, headers=headers).status_code, 403)
        terminal_audit.set_volume_allowed(self.data, self.terminal_id, fingerprint, allowed=True)
        blocked, = self.query().json()["items"]
        self.assertEqual(blocked["failure_code"], "policy_denied")
        self.assertIn("已撤销", blocked["device_label"])
        with open_database(self.data) as db, db:
            db.execute("UPDATE export_records SET artifact_expires_at='2000-01-01T00:00:00Z'")
        self.assertEqual(self.client.post(route, headers=headers).status_code, 404)
        self.assertEqual(self.post().status_code, 201)  # A delayed receipt can still be reported.
        terminal_audit.revoke_credential(self.data, self.issued["credential_id"])
        self.assertEqual(self.client.post(route, headers=headers).status_code, 401)

    def test_unknown_volume_denial_is_traceable_only_for_an_available_owned_export(self):
        route = f"/api/v1/artifacts/{self.artifact}/write-check"
        personal = accounts.issue_token(self.data, self.exporter.account_id, ttl_hours=1, actor="test").token
        fingerprint = "abcd" * 16
        headers = {"Authorization": "Bearer " + personal, "X-VWT-Terminal-Token": self.issued["token"],
                   "X-VWT-Volume-Fingerprint": fingerprint}
        with open_database(self.data) as db, db:
            job = db.execute("SELECT job_id FROM export_records WHERE artifact_id=?", (self.artifact,)).fetchone()
            db.execute("UPDATE export_records SET artifact_expires_at='2099-01-01T00:00:00Z'")
        path = export_path(self.data, job["job_id"])
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"test")
        foreign, foreign_trace = self.export(self.other.account_id, "2")
        self.assertEqual(self.client.post(route.replace(self.artifact, foreign), headers=headers).status_code, 403)
        self.assertEqual(self.query(trace=foreign_trace).json()["items"], [])
        self.assertEqual(self.client.post(route, headers=headers).status_code, 403)
        event, = self.query().json()["items"]
        self.assertEqual((event["outcome"], event["failure_code"], event["readback"]),
                         ("blocked", "policy_denied", "not_checked"))
        self.assertEqual(event["occurred_at"], event["received_at"])
        self.assertEqual(event["actor_account_id"], self.exporter.account_id)
        self.assertEqual(event["terminal_id"], self.terminal_id)
        self.assertEqual(event["artifact_id"], self.artifact)
        self.assertEqual(event["trace_id"], self.trace)
        self.assertIn("未登记", event["device_label"])
        self.assertIn(fingerprint[:12], event["device_label"])
        with open_database(self.data) as db:
            audit = db.execute("SELECT * FROM audit_events WHERE request_id=?",
                               (UUID(event["event_id"]).hex,)).fetchone()
        self.assertEqual((audit["event_type"], audit["resource_id"], audit["outcome"], audit["status_code"]),
                         ("terminal_write_checked", self.artifact, "denied", 403))
        for secret in (fingerprint, personal, self.issued["token"]):
            self.assertNotIn(secret, json.dumps([event, dict(audit)]))

        append = terminal_audit._append_event

        def fail_after_insert(db, item):
            append(db, item)
            raise sqlite3.OperationalError("test rollback")

        with patch.object(terminal_audit, "_append_event", side_effect=fail_after_insert):
            response = self.client.post(route, headers=headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "service_unavailable")
        self.assertEqual(self.query().json()["items"], [event])

    def test_report_duplicate_query_and_cursor(self):
        self.assertEqual(self.query().json(), {"items": [], "next_cursor": None})
        response = self.post()
        self.assertEqual(response.status_code, 201, response.text)
        saved = response.json()
        self.assertEqual(saved["source"], "terminal")
        self.assertEqual(saved["actor_account_id"], self.exporter.account_id)
        self.assertEqual(saved["trace_id"], self.trace)
        replay = self.post(self.event | {"trace_id": self.trace, "occurred_at": "2026-12-12T04:30:00Z"})
        self.assertEqual((replay.status_code, replay.json()), (200, saved))
        self.assertEqual(self.post(self.event | {"readback": "mismatched"}).status_code, 409)
        second = self.post(self.event | {"event_id": str(uuid4()), "outcome": "blocked",
                                         "readback": "not_checked", "failure_code": "policy_denied"}).json()
        page = self.query(limit=1).json()
        self.assertEqual(page["items"], [second])
        self.assertEqual(self.query(limit=1, cursor=page["next_cursor"]).json(), {"items": [saved], "next_cursor": None})
        _, other_trace = self.export(self.investigator.account_id, "2")
        self.assertEqual(self.query(trace=other_trace, cursor=page["next_cursor"]).status_code, 422)

    def test_rejects_wrong_owner_credentials_and_invalid_reports(self):
        foreign, _ = self.export(self.other.account_id, "2")
        self.assertEqual(self.post(self.event | {"artifact_id": foreign}).status_code, 404)
        self.assertEqual(self.post(self.event | {"trace_id": "2" * 8}).status_code, 409)
        self.assertEqual(self.post(self.event | {"source": "simulation"}).status_code, 422)
        self.assertEqual(self.post(self.event | {"failure_code": "write_failed"}).status_code, 422)
        self.assertEqual(self.post(self.event | {"device_label": "D:\\folder"}).status_code, 422)
        self.assertEqual(self.post(self.event | {"occurred_at": "2026-12-12T04:30:00"}).status_code, 422)
        self.assertEqual(self.query(person=self.exporter).status_code, 403)
        self.assertEqual(self.query(trace="3" * 8).status_code, 404)
        personal = accounts.issue_token(self.data, self.exporter.account_id, ttl_hours=1, actor="test")
        self.assertEqual(self.post(token=personal.token).status_code, 401)
        expired = terminal_audit.issue_credential(self.data, self.terminal_id, 1)
        with open_database(self.data) as db, db:
            db.execute("UPDATE terminal_credentials SET expires_at = issued_at WHERE credential_id = ?",
                       (expired["credential_id"],))
        self.assertEqual(self.post(token=expired["token"]).status_code, 401)
        terminal_audit.revoke_credential(self.data, self.issued["credential_id"])
        self.assertEqual(self.post().status_code, 401)

    def test_simulation_and_terminal_disable(self):
        terminal = terminal_audit.register_terminal(self.data, self.exporter.account_id, "simulation")
        credential = terminal_audit.issue_credential(self.data, terminal, 1)
        response = self.post(token=credential["token"])
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["source"], "simulation")
        terminal_audit.disable_terminal(self.data, terminal)
        self.assertEqual(self.post(token=credential["token"]).status_code, 403)

    def test_admin_cli_credentials_and_openapi_contract(self):
        def cli(*arguments):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(terminal_cli.main(list(arguments)), 0)
            return json.loads(output.getvalue())

        terminal = cli("register", self.exporter.account_id)["terminal_id"]
        self.assertTrue(cli("allow-volume", terminal, "a" * 64)["allowed"])
        self.assertIsNone(cli("list-volumes", terminal)["items"][0]["revoked_at"])
        self.assertFalse(cli("revoke-volume", terminal, "a" * 64)["allowed"])
        self.assertIsNotNone(cli("list-volumes", terminal)["items"][0]["revoked_at"])
        issued = cli("issue-token", terminal)
        self.assertEqual(self.post(token=issued["token"]).status_code, 201)
        self.assertTrue(cli("revoke-token", issued["credential_id"])["revoked"])
        self.assertEqual(self.post(token=issued["token"]).status_code, 401)
        self.assertTrue(cli("disable", terminal)["disabled"])

        spec = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
        declared = json.loads(spec.read_text(encoding="utf-8"))["paths"]
        runtime = self.client.app.openapi()["paths"]
        for paths in (declared, runtime):
            operation = paths["/api/v1/artifacts/{artifact_id}/write-check"]["post"]
            header = "X-VWT-Volume-Fingerprint"
            request = next(p for p in operation["parameters"] if p["name"] == header)
            self.assertTrue(request["required"])
            self.assertEqual(request["in"], "header")
            response = operation["responses"]["204"]["headers"][header]
            self.assertTrue(response["required"])
            self.assertEqual(response["schema"]["pattern"], request["schema"]["pattern"])
        for route, method in (("/api/v1/terminal-events", "post"),
                              ("/api/v1/terminal-observations", "post"),
                              ("/api/v1/terminal-observations/check-binding", "post"),
                              ("/api/v1/traces/{trace_id}/export-observations", "get"),
                              ("/api/v1/traces/{trace_id}/terminal-events", "get")):
            for key in ("operationId", "security"):
                self.assertEqual(runtime[route][method][key], declared[route][method][key])
            self.assertEqual(set(runtime[route][method]["responses"]), set(declared[route][method]["responses"]))
