import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from vwt_api import audit


class AuditCliTests(TestCase):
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
