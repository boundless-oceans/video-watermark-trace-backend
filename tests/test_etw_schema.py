import struct
import subprocess
import unittest
from unittest.mock import patch

from vwt_api import etw_schema as schema
from vwt_api.etw_match import correlate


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

    def test_decode_and_correlate_both_pointer_widths(self):
        pointer, number = "win:Pointer", "win:UInt32"
        self.events[0].update(id=10, version=0)
        self.events[2].update(id=24, version=0, fields={
            "Irp": pointer, "ExtraInformation": pointer, "Status": number})
        self.events.pop(1)
        self.events[2]["fields"] = dict(ByteOffset="win:UInt64", Irp=pointer, ThreadId=pointer,
                                        FileObject=pointer, FileKey=pointer, IOSize=number, IOFlags=number)
        self.events[3]["fields"] = dict(ByteOffset="win:UInt64", Irp=pointer, FileObject=pointer,
                                        FileKey=pointer, IssuingThreadId=number, IOSize=number,
                                        IOFlags=number, ExtraFlags=number)
        path = "测试录像.mp4"
        for width, fmt in ((4, "I"), (8, "Q")):
            decode = schema.payload_decoder(self.manifest, width)
            key = (1 << (width * 8)) - 3
            name = struct.pack("<"+fmt, key) + (path+"\0").encode("utf-16-le")
            end = struct.pack("<"+fmt*2+"I", 99, 0, 0)
            for version, write in enumerate((
                struct.pack("<Q"+fmt*4+"II", 2**35, 99, 41, 20, key, 1024, 0),
                struct.pack("<Q"+fmt*3+"IIII", 2**35, 99, 20, key, 41, 1024, 0, 0),
            )):
                records = [(10, 0, name), (16, version, write), (24, 0, end)]
                row, = correlate(decode(*record, ticks=i, sequence=i, process_id=17)
                                 for i, record in enumerate(records))
                self.assertEqual((row.path, row.process_id, row.thread_id), (path, 17, 41))
                self.assertEqual((row.offset, row.requested, row.status), (2**35, 1024, 0))

    def test_decode_rejects_invalid_layout_and_payload(self):
        self.events[0].update(id=10, version=0)
        del self.events[1:]
        with self.assertRaises(ValueError):
            schema.payload_decoder(self.manifest, 2)
        decode = schema.payload_decoder(self.manifest, 8)
        for version, payload in [(1, bytes(10)), (0, bytes(7)), (0, bytes(11)),
                                 (0, bytes(12)), (0, bytes(8)+b"Aa")]:
            with self.assertRaises(ValueError):
                decode(10, version, payload, ticks=1, sequence=1, process_id=2)
        self.events[0]["fields"]["FileKey"] = "win:Binary"
        with self.assertRaises(ValueError):
            schema.payload_decoder(self.manifest, 8)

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
