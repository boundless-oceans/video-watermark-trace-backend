import struct
import unittest
from unittest.mock import patch

from vwt_api import etw_preflight as etw


class EtwPreflightTests(unittest.TestCase):
    def test_field_offsets_and_utf16_termination(self):
        label = "KERNEL_FILE_KEYWORD_WRITE"
        data = struct.pack("<IIIIQ", 1, 0, 24, 0, 512) + (label + "\0").encode("utf-16-le")
        self.assertEqual(etw._keywords(data), {label: 512})
        for damaged in (data[:7], data[:22], data[:-2], struct.pack("<IIIIQ", 1, 0, 2, 0, 1)):
            with self.assertRaises(ValueError):
                etw._keywords(damaged)

    @patch.object(etw.sys, "platform", "win32")
    @patch.object(etw, "_read")
    def test_metadata_is_not_capture(self, read):
        read.return_value = {"KERNEL_FILE_KEYWORD_" + key: 1 << i for i, key in enumerate(etw.KEYWORDS)}
        self.assertEqual(etw.snapshot()["status"], "metadata_found")
        self.assertFalse(etw.snapshot()["capture_verified"])
        read.return_value = {}
        self.assertEqual(etw.snapshot()["status"], "metadata_incomplete")
        read.side_effect = OSError(5, "denied")
        self.assertEqual(etw.snapshot()["status"], "access_denied")
        read.side_effect = OSError(1168, "missing")
        self.assertEqual(etw.snapshot()["status"], "metadata_unavailable")

    @patch.object(etw.sys, "platform", "linux")
    def test_non_windows(self):
        self.assertEqual(etw.snapshot()["status"], "unsupported_platform")
