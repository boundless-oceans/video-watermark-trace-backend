import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import nvr_demo as demo


class DemoTests(unittest.TestCase):
    def test_progress_and_verified_trace(self):
        stages = []
        events = [dict(status="read_complete"), dict(status="api_check_complete", export_granted=False),
                  dict(status="succeeded", step="embed"), dict(status="succeeded", step="extract"),
                  dict(status="watermark_verified", visible_requested=True, trace_id="1234abcd")]
        result = demo.read_result(["warning", "null", *map(json.dumps, events)], stages.append)
        self.assertEqual(stages, [1, 2, 3, 4])
        self.assertEqual(result, (4, "1234abcd"))

    def test_import_or_unverified_output_cannot_enable_playback(self):
        with (TemporaryDirectory() as tmp, patch.object(demo, "OUTPUT", Path(tmp)),
              patch.object(demo.subprocess, "Popen") as popen):
            proc = popen.return_value.__enter__.return_value
            verified = dict(status="watermark_verified", trace_id="1234abcd", visible_requested=True)
            video = Path(tmp) / "demo-1234abcd.mp4"
            proc.wait.return_value = 0
            proc.stdout = [json.dumps(verified)]
            with self.assertRaises(RuntimeError):
                demo.run(lambda _: None)
            video.write_bytes(b"fixture")
            for event, code in [(verified, 1), (dict(status="api_check_complete"), 0),
                                (dict(verified, visible_requested=False), 0),
                                (dict(verified, trace_id="../1234abcd"), 0)]:
                proc.stdout = [json.dumps(event)]
                proc.wait.return_value = code
                with self.assertRaises(RuntimeError):
                    demo.run(lambda _: None)
