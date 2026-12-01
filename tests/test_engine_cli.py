"""Keep command output and failure semantics when selecting the shared engine."""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from vwt_watermark import cli


class EngineCliTests(unittest.TestCase):
    def setUp(self):
        def legacy_call(*args, **kwargs):
            raise RuntimeError("legacy command path bypassed engine")

        # Keep the pre-refactor path runnable without a heavyweight Torch install.
        modules = patch.dict(sys.modules, {
            "vwt_watermark.embed": SimpleNamespace(embed_video=legacy_call),
            "vwt_watermark.extract": SimpleNamespace(extract_video=legacy_call),
        })
        modules.start()
        self.addCleanup(modules.stop)

    def test_commands_share_engine_and_keep_file_and_json_results(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            output = Path(directory) / "export.mp4"
            source.write_bytes(b"source fixture")
            loads = []

            class FixtureEngine:
                def embed(self, src, dst, identifier, *, ffmpeg, ffprobe, visible_text, font_file):
                    if src.read_bytes() != b"source fixture" or visible_text != "authorized":
                        raise ValueError("Incorrect input or overlay")
                    dst.write_bytes(identifier)

                def extract(self, src, *, ffmpeg, ffprobe):
                    return {"decode_status": "candidate_found", "matches": [
                        {"trace_id": src.read_bytes().hex(), "start_ms": None, "end_ms": None},
                    ]}

            def load(checkpoint):
                loads.append(checkpoint)
                return FixtureEngine()

            stdout = io.StringIO()
            with (
                patch.object(cli, "load_videoseal_engine", load, create=True),
                patch.object(cli, "media_tools", return_value=("ffmpeg", "ffprobe")),
                redirect_stdout(stdout),
                patch.object(sys, "argv", ["vwt-embed", str(source), "--output", str(output),
                                           "--model", "model.jit", "--trace-id", "31F4E1BF",
                                           "--visible-text", "authorized", "--json"]),
            ):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(output.read_bytes(), bytes.fromhex("31f4e1bf"))
            self.assertEqual(json.loads(stdout.getvalue()), {"output": str(output), "trace_id": "31f4e1bf"})

            stdout = io.StringIO()
            with (
                patch.object(cli, "load_videoseal_engine", load, create=True),
                patch.object(cli, "media_tools", return_value=("ffmpeg", "ffprobe")),
                redirect_stdout(stdout),
                patch.object(sys, "argv", ["vwt-extract", str(output), "--model", "model.jit", "--json"]),
            ):
                self.assertEqual(cli.extract_main(), 0)
            self.assertEqual(json.loads(stdout.getvalue()), {
                "decode_status": "candidate_found", "matches": [
                    {"trace_id": "31f4e1bf", "start_ms": None, "end_ms": None},
                ],
            })
            self.assertEqual(loads, [Path("model.jit"), Path("model.jit")])

    def test_engine_load_failure_is_stderr_and_exit_one_for_both_commands(self):
        commands = [(cli.main, ["--output", "output.mp4", "--trace-id", "31f4e1bf"]),
                    (cli.extract_main, [])]
        for command, extra in commands:
            with self.subTest(command=command.__name__):
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch.object(cli, "load_videoseal_engine", side_effect=RuntimeError("engine unavailable"), create=True),
                    patch.object(cli, "media_tools", return_value=("ffmpeg", "ffprobe")),
                    patch.object(sys, "argv", ["command", "input.mp4", "--model", "model.jit", "--json", *extra]),
                    redirect_stdout(stdout), redirect_stderr(stderr),
                ):
                    self.assertEqual(command(), 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("engine unavailable", stderr.getvalue())
