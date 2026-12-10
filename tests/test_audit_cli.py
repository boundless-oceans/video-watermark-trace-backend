import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from vwt_api import audit
from vwt_api.storage import open_database


class AuditCliTests(TestCase):
    def test_session_filter_connects_new_application_to_existing_media_after_migration(self):
        session_id = "a" * 32
        with TemporaryDirectory() as temp:
            data_dir = Path(temp)
            with open_database(data_dir) as db, db:
                db.execute("""CREATE TABLE audit_events (
                    audit_id INTEGER PRIMARY KEY, occurred_at TEXT NOT NULL, source TEXT NOT NULL,
                    event_type TEXT NOT NULL, request_id TEXT NOT NULL, account_id TEXT, resource_id TEXT,
                    outcome TEXT NOT NULL, status_code INTEGER NOT NULL, error_code TEXT
                )""")
                db.execute("""INSERT INTO audit_events VALUES
                              (1, '2026-12-10T00:00:00Z', 'backend_http',
                               'playback_media_requested', 'old-media', 'viewer', ?, 'allowed', 200, NULL)""",
                           (session_id,))
            audit.initialize_audit(data_dir)
            audit.initialize_audit(data_dir)
            audit.record_access(data_dir, event_type="playback_requested", request_id="new-application",
                                account_id="viewer", resource_id="b" * 32, status_code=202,
                                error_code=None, playback_session_id=session_id)
            output = io.StringIO()
            with patch("vwt_api.config.load_settings", return_value=SimpleNamespace(data_dir=data_dir)), redirect_stdout(output):
                self.assertEqual(audit.main(["--playback-session-id", session_id]), 0)
            events = json.loads(output.getvalue())["events"]
            self.assertEqual([event["request_id"] for event in events], ["new-application", "old-media"])

    def test_filter_and_limit_return_latest_matching_access(self):
        with TemporaryDirectory() as temp:
            data_dir = Path(temp)
            audit.initialize_audit(data_dir)
            for index, (event, resource) in enumerate((
                ("playback_media_requested", "a" * 32),
                ("playback_media_requested", "a" * 32),
                ("artifact_download_requested", "a" * 32),
                ("playback_media_requested", "b" * 32),
            )):
                audit.record_access(
                    data_dir, event_type=event, request_id=f"request-{index}", account_id="viewer",
                    resource_id=resource, status_code=403, error_code="forbidden",
                )
            output = io.StringIO()
            with patch("vwt_api.config.load_settings", return_value=SimpleNamespace(data_dir=data_dir)), redirect_stdout(output):
                self.assertEqual(audit.main(["--resource-id", "a" * 32, "--event-type", "playback_media_requested",
                                             "--limit", "1"]), 0)
            events = json.loads(output.getvalue())["events"]
            self.assertEqual([(event["request_id"], event["outcome"]) for event in events], [("request-1", "denied")])

    def test_empty_configuration_does_not_create_database(self):
        with TemporaryDirectory() as temp:
            data_dir = Path(temp) / "missing"
            output = io.StringIO()
            with patch("vwt_api.config.load_settings", return_value=SimpleNamespace(data_dir=data_dir)), redirect_stdout(output):
                self.assertEqual(audit.main([]), 0)
            self.assertEqual(json.loads(output.getvalue()), {"events": []})
            self.assertFalse(data_dir.exists())
