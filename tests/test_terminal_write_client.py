import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import terminal_write_client as client


class TerminalWriteClientTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        self.target = Path(directory.name) / "test.mp4"
        self.journal = Path(directory.name) / "receipt.json"
        self.artifact = "1" * 32
        self.base = "http://127.0.0.1:8000"

    def write(self):
        return client.write_with_receipt(io.BytesIO(b"artifact"), self.target, self.journal,
                                         self.artifact, self.base, "USB-01")

    def test_write_and_read_back(self):
        event = self.write()
        self.assertEqual(self.target.read_bytes(), b"artifact")
        self.assertEqual((event.outcome, event.readback), ("succeeded", "matched"))
        self.assertEqual(client.load_receipt(self.journal, self.base), event)

    def test_existing_file_is_kept(self):
        self.target.write_bytes(b"existing")
        event = self.write()
        self.assertEqual((event.outcome, event.failure_code), ("failed", "target_exists"))
        self.assertEqual(self.target.read_bytes(), b"existing")

    def test_readback_mismatch_is_separate_from_write_success(self):
        with patch.object(client, "file_digest", return_value=b"different"):
            event = self.write()
        self.assertEqual((event.outcome, event.readback), ("succeeded", "mismatched"))

    def test_retry_reuses_event_and_does_not_write_again(self):
        event = self.write()
        arguments = ["--server", self.base, "retry", "--receipt", str(self.journal)]
        token = "vwt_terminal_" + "0" * 32 + "." + "A" * 43
        with (patch.object(client, "submit_event", side_effect=[OSError(), 200]) as submit,
              patch.dict(os.environ, {"VWT_TERMINAL_TOKEN": token}), redirect_stdout(io.StringIO())):
            self.assertEqual(client.main(arguments), 3)
            self.assertEqual(client.main(arguments), 0)
        submit.assert_called_with(self.base, token, event)
        self.assertEqual(submit.call_args_list[0], submit.call_args_list[1])
        self.assertEqual(self.target.read_bytes(), b"artifact")
        with self.assertRaises(FileExistsError):
            self.write()

    def test_receipt_is_bound_to_server_and_incomplete_receipt_stops_retry(self):
        self.journal.write_text(json.dumps({"server": self.base, "event": None}), encoding="utf-8")
        with self.assertRaises(ValueError):
            client.load_receipt(self.journal, self.base)
        self.journal.unlink()
        self.write()
        with self.assertRaises(ValueError):
            client.load_receipt(self.journal, "https://another.example")

    def test_invalid_destination_explains_failure_before_download(self):
        token = "vwt_terminal_" + "0" * 32 + "." + "A" * 43
        error = io.StringIO()
        with (patch.dict(os.environ, {"VWT_TERMINAL_TOKEN": token}),
              patch.object(client, "_destination", side_effect=client.DestinationError("请选择 U 盘。")),
              patch.object(client, "_download") as download, redirect_stderr(error)):
            code = client.main(["--server", self.base, "write", self.artifact,
                                "--destination", str(self.target), "--receipt", str(self.journal)])
        self.assertEqual(code, 1)
        self.assertIn("请选择 U 盘", error.getvalue())
        download.assert_not_called()
        self.assertFalse(self.journal.exists())

    def test_plain_http_is_limited_to_loopback(self):
        self.assertEqual(client.server_url(self.base + "/"), self.base)
        for address in ("http://example.org", "http://127.0.0.1@other.example",
                        "https://example.org/path", "https://example.org?token=x"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                client.server_url(address)
