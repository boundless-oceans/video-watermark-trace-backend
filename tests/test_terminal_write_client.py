import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PureWindowsPath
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

    @unittest.skipUnless(os.name == "nt", "Windows volume selection")
    def test_only_separate_fixed_volume_can_hold_download_and_receipt(self):
        # Fake only the volume lookup. No removable device is accessed.
        journal = PureWindowsPath("Z:/receipt.json" if self.target.drive.upper() != "Z:" else "Y:/receipt.json")
        with patch.object(PureWindowsPath, "is_dir", create=True, return_value=True):
            for volume in [(2, "usb2"), (4, "remote"), (0, "unknown"), (3, "usb")]:
                with self.subTest(volume=volume), patch.object(
                    client, "_volume_info", side_effect=[(2, "usb"), volume]
                ), self.assertRaises(client.DestinationError):
                    client._destination(self.target, journal)
            with patch.object(client, "_volume_info", side_effect=[(2, "usb"), (3, "local")]):
                self.assertEqual(client._destination(self.target, journal), (self.target, "usb", "local"))

    def test_denied_preflight_or_revocation_during_download_never_writes(self):
        token = "vwt_terminal_" + "0" * 32 + "." + "A" * 43
        denied = client.DestinationError("denied")
        for checks in ([denied], [None, denied]):
            with (self.subTest(stage=len(checks)), redirect_stderr(io.StringIO()),
                  patch.dict(os.environ, {"VWT_TERMINAL_TOKEN": token, "VWT_EXPORT_TOKEN": "test"}),
                  patch.object(client, "_destination", return_value=(self.target, "usb", "local")),
                  patch.object(client, "_check_write", side_effect=checks),
                  patch.object(client, "_download") as download, patch.object(client, "submit_event") as submit):
                code = client.main(["--server", self.base, "write", self.artifact,
                                    "--destination", str(self.target), "--receipt", str(self.journal)])
                self.assertEqual(code, 1)
                self.assertEqual(download.call_count, len(checks) - 1)
                submit.assert_not_called()
                self.assertFalse(self.journal.exists())
                self.assertFalse(self.target.exists())

    @unittest.skipUnless(os.name == "nt", "Windows volume selection")
    def test_volume_id_is_read_only_and_only_accepts_removable_storage(self):
        output = io.StringIO()
        with (patch.object(client, "_volume_info", return_value=(2, "Volume-A")),
              patch.object(client, "_request") as request, redirect_stdout(output)):
            self.assertEqual(client.main(["volume-id", str(self.target.parent)]), 0)
            request.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), {"fingerprint": client._fingerprint("volume-a")})
        with patch.object(client, "_volume_info", return_value=(3, "fixed")), redirect_stderr(io.StringIO()):
            self.assertEqual(client.main(["volume-id", str(self.target.parent)]), 1)
        self.assertFalse(list(self.target.parent.iterdir()))

    def test_write_check_requires_explicit_204_and_sends_both_credentials(self):
        fingerprint = "a" * 64
        with patch.object(client, "build_opener") as opener:
            request = opener.return_value.open
            request.return_value.__enter__.return_value.status = 200
            with self.assertRaises(client.DestinationError):
                client._check_write(self.base, self.artifact, "personal", "terminal", fingerprint)
            sent = request.call_args.args[0]
            self.assertEqual(sent.get_method(), "POST")
            self.assertEqual(sent.full_url, f"{self.base}/api/v1/artifacts/{self.artifact}/write-check")
            self.assertEqual(sent.get_header("Authorization"), "Bearer personal")
            self.assertEqual(sent.get_header("X-vwt-terminal-token"), "terminal")
            self.assertEqual(sent.get_header("X-vwt-volume-fingerprint"), fingerprint)
            response = request.return_value.__enter__.return_value
            response.status = 204
            for headers in ({}, {client.VOLUME_HEADER: "b" * 64}):
                response.headers = headers
                with self.assertRaises(client.DestinationError):
                    client._check_write(self.base, self.artifact, "personal", "terminal", fingerprint)
            response.headers = {client.VOLUME_HEADER: fingerprint}
            client._check_write(self.base, self.artifact, "personal", "terminal", fingerprint)
            request.side_effect = TimeoutError()
            with self.assertRaises(client.DestinationError):
                client._check_write(self.base, self.artifact, "personal", "terminal", fingerprint)

    def test_stable_destination_is_rechecked_before_write_and_report(self):
        token = "vwt_terminal_" + "0" * 32 + "." + "A" * 43

        def download(base, artifact, credential, output):
            output.write(b"test video")
            output.seek(0)

        with (patch.dict(os.environ, {"VWT_TERMINAL_TOKEN": token, "VWT_EXPORT_TOKEN": "test"}),
              patch.object(client, "_destination", return_value=(self.target, "usb", "local")) as select,
              patch.object(client, "_check_write") as check,
              patch.object(client, "_download", side_effect=download),
              patch.object(client, "submit_event", return_value=201) as submit, redirect_stdout(io.StringIO())):
            code = client.main(["--server", self.base, "write", self.artifact,
                                "--destination", str(self.target), "--receipt", str(self.journal)])
        self.assertEqual(code, 0)
        self.assertEqual(select.call_count, 2)
        self.assertEqual(check.call_count, 2)
        for call in check.call_args_list:
            self.assertEqual(call.args[-1], client._fingerprint("usb"))
        self.assertIn(client._fingerprint("usb")[:12], client.load_receipt(self.journal, self.base).device_label)
        self.assertEqual(self.target.read_bytes(), b"test video")
        event = client.load_receipt(self.journal, self.base)
        self.assertEqual(event.readback, "matched")
        submit.assert_called_once_with(self.base, token, event)

    def test_changed_volume_or_directory_during_download_prevents_write(self):
        token = "vwt_terminal_" + "0" * 32 + "." + "A" * 43
        before = (self.target, "usb", "local")
        for after in ((self.target, "replacement", "local"), (self.target, "usb", "changed"),
                      (self.target.with_name("other.mp4"), "usb", "local"), client.DestinationError("已拔出")):
            with (self.subTest(after=after), redirect_stderr(io.StringIO()),
                  patch.dict(os.environ, {"VWT_TERMINAL_TOKEN": token, "VWT_EXPORT_TOKEN": "test"}),
                  patch.object(client, "_destination", side_effect=[before, after]),
                  patch.object(client, "_check_write"),
                  patch.object(client, "_download") as download, patch.object(client, "submit_event") as submit):
                code = client.main(["--server", self.base, "write", self.artifact,
                                    "--destination", str(self.target), "--receipt", str(self.journal)])
                self.assertEqual(code, 1)
                download.assert_called_once()
                submit.assert_not_called()
                self.assertFalse(self.journal.exists())
                self.assertFalse(self.target.exists())

    def test_plain_http_is_limited_to_loopback(self):
        self.assertEqual(client.server_url(self.base + "/"), self.base)
        for address in ("http://example.org", "http://127.0.0.1@other.example",
                        "https://example.org/path", "https://example.org?token=x"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                client.server_url(address)
