import json
import subprocess
import sys
import unittest
from pathlib import Path

from vwt_api.file_audit import MAX_BYTES, parse_event


XML = (Path(__file__).parent / "fixtures" / "synthetic-4663.xml").read_text(encoding="utf-8")


class FileAuditTests(unittest.TestCase):
    def test_identity_and_process_are_from_event_data(self):
        event = parse_event(XML)
        self.assertEqual(event.record_id, 77)
        self.assertEqual(event.occurred_at.isoformat(), "2026-01-02T03:04:05.123456+00:00")
        self.assertEqual(event.process_id, 4660)
        self.assertEqual(event.process_name, r"C:\Windows\explorer.exe")
        self.assertEqual(event.object_name, r"F:\demo\sample.MP4")
        self.assertEqual((event.domain, event.user_name), ("TESTLAB", "synthetic-user"))
        self.assertEqual(event.user_sid, "S-1-5-21-111-222-333-1001")
        self.assertTrue(event.summary()["mp4"])

    def test_only_file_write_related_masks(self):
        for original, replacement in [
            ("4663", "4656"), ("0x6", "0x1"), ("0x6", "0x10000"), (">File<", ">Key<"),
            ("Security-Auditing", "Other"), (">Security<", ">Application<"),
        ]:
            self.assertIsNone(parse_event(XML.replace(original, replacement)))
        for mask, write, append in [("0x2", True, False), ("4", False, True), ("0x107", True, True)]:
            summary = parse_event(XML.replace("0x6", mask)).summary()
            self.assertEqual(summary["write_or_add_file"], write)
            self.assertEqual(summary["append_or_add_directory"], append)

    def test_missing_identity_is_not_inferred(self):
        event = parse_event(XML.replace("0x1234", "-").replace("synthetic-user", "-"))
        self.assertIsNone(event.process_id)
        self.assertIsNone(event.user_name)

    def test_invalid_record(self):
        for invalid in [XML[:-10], "<!DOCTYPE Event>" + XML, XML.replace("0x6", "-1"),
                        XML.replace("0x6", "0x100000000"), XML.replace("ProcessId", "AccessMask"),
                        XML.replace("2026-01", "2026-13"), " " * MAX_BYTES + XML]:
            with self.assertRaises(ValueError):
                parse_event(invalid)

    def test_cli_is_redacted(self):
        for raw, status, code in [(XML, "write_candidate", 0), (XML.replace("0x6", "1"), "ignored", 0),
                                  (XML[:-10], "invalid_event", 1)]:
            proc = subprocess.run([sys.executable, "-m", "vwt_api.file_audit"], input=raw.encode(),
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, code)
            self.assertEqual(json.loads(proc.stdout)["status"], status)
            for secret in ("synthetic-user", "TESTLAB", "S-1-", "sample.MP4", "explorer.exe"):
                self.assertNotIn(secret.encode(), proc.stdout + proc.stderr)
                self.assertNotIn(secret, repr(parse_event(XML)))
