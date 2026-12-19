import subprocess
import unittest
from unittest.mock import patch

from vwt_api import etw_schema as schema


class EtwSchemaTests(unittest.TestCase):
    def setUp(self):
        self.events = [
            {"task": "NameCreate", "fields": {"FileKey": "win:Pointer", "FileName": "win:UnicodeString"}},
            {"task": "NameDelete", "fields": {"FileKey": "win:Pointer"}},
            {"task": "OperationEnd", "fields": {"Irp": "win:Pointer", "Status": "win:UInt32"}},
        ]
        for version, thread in enumerate(("ThreadId", "IssuingThreadId")):
            self.events.append({"id": 16, "version": version, "task": "Write", "fields": {
                "FileKey": "win:Pointer", "Irp": "win:Pointer", "ByteOffset": "win:UInt64",
                "IOSize": "win:UInt32", thread: "win:UInt32" if version else "win:Pointer"}})
        self.manifest = {"provider": str(schema.PROVIDER), "events": self.events}

    def test_versions_and_types_are_separate(self):
        result = schema.analyze(self.manifest)
        self.assertEqual(result["status"], "schema_found")
        self.assertFalse(result["capture_verified"])
        old, new = result["write_versions"]
        self.assertEqual(old["thread_fields"], {"ThreadId": "win:Pointer"})
        self.assertEqual(new["thread_fields"], {"IssuingThreadId": "win:UInt32"})
        self.assertEqual(new["path_keys"], ["FileKey"])

    def test_partial_write_version_cannot_borrow_other_fields(self):
        self.events[-1]["fields"]["IOSize"] = "win:Pointer"
        self.assertEqual(schema.analyze(self.manifest)["status"], "schema_incomplete")
        self.events.clear()
        self.assertEqual(schema.analyze(self.manifest)["status"], "schema_incomplete")

    def test_lifecycle_and_completion(self):
        del self.events[1:3]
        result = schema.analyze(self.manifest)
        self.assertEqual(result["status"], "schema_incomplete")
        self.assertEqual(result["write_versions"][0]["path_keys"], [])
        self.assertFalse(result["write_versions"][0]["completion_by_irp"])

    def test_file_object_fallback(self):
        self.events.pop(1)
        self.events.extend([
            {"task": "Create", "fields": {"FileObject": "win:Pointer", "FileName": "win:UnicodeString"}},
            {"task": "Close", "fields": {"FileObject": "win:Pointer"}},
        ])
        for event in self.events:
            if event["task"] == "Write":
                event["fields"]["FileObject"] = "win:Pointer"
        self.assertEqual(schema.analyze(self.manifest)["write_versions"][0]["path_keys"], ["FileObject"])

    @patch.object(schema.sys, "platform", "win32")
    @patch.object(schema, "_read_manifest")
    def test_wrong_provider_or_timeout(self, read):
        read.return_value = dict(self.manifest, provider="other")
        self.assertEqual(schema.snapshot()["status"], "schema_unavailable")
        read.side_effect = subprocess.TimeoutExpired("powershell", 15)
        self.assertEqual(schema.snapshot()["status"], "schema_unavailable")
