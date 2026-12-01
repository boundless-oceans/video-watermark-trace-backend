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
    def test_experimental_commands_round_trip_all_64_bits(self):
        with TemporaryDirectory() as directory:
            source = Path(directory)/"source.mp4"
            output = Path(directory)/"marked.mp4"
            source.write_bytes(b"source fixture")
            class FixtureEngine:
                def embed(self, src, dst, identifier, **kwargs):
                    if len(identifier) != 8:
                        raise ValueError("64 bits required")
                    dst.write_bytes(identifier)
                def extract(self, src, **kwargs):
                    return {"decode_status": "candidate_found", "matches": [
                        {"trace_id": src.read_bytes().hex(), "start_ms": None, "end_ms": None}]}
            def load(checkpoint, *, experimental_payload64=False, ffmpeg_threads=0, ffmpeg_filter_threads=0):
                if not experimental_payload64:
                    raise RuntimeError("Experimental mode was not selected")
                if (ffmpeg_threads,ffmpeg_filter_threads)!=(4,1):
                    raise RuntimeError("Thread limits were not passed")
                return FixtureEngine()
            with (patch.object(cli, "load_videoseal_engine", load),
                  patch.object(cli, "media_tools", return_value=("ffmpeg", "ffprobe"))):
                out = io.StringIO()
                with (patch.object(sys, "argv", ["vwt-embed", str(source), "--output", str(output),
                      "--model", "weights", "--trace-id", "0123456789ABCDEF", "--experimental-payload64",
                      "--ffmpeg-threads", "4", "--ffmpeg-filter-threads", "1", "--json"]),
                      redirect_stdout(out)):
                    self.assertEqual(cli.main(), 0)
                self.assertEqual(output.read_bytes(), bytes.fromhex("0123456789abcdef"))
                self.assertEqual(json.loads(out.getvalue())["trace_id"], "0123456789abcdef")
                out = io.StringIO()
                with (patch.object(sys, "argv", ["vwt-extract", str(output), "--model", "weights",
                                                "--experimental-payload64", "--ffmpeg-threads", "4",
                                                "--ffmpeg-filter-threads", "1", "--json"]), redirect_stdout(out)):
                    self.assertEqual(cli.extract_main(), 0)
                self.assertEqual(json.loads(out.getvalue())["matches"][0]["trace_id"], "0123456789abcdef")

    def test_invalid_thread_limits_fail_before_loading(self):
        for flag in ('--ffmpeg-threads','--ffmpeg-filter-threads'):
            for value in ('-1','1.5','true'):
                with self.subTest(flag=flag,value=value):
                    with (patch.object(cli,'load_videoseal_engine',side_effect=AssertionError('must not load')),
                          patch.object(sys,'argv',['vwt-extract','input.mp4','--model','weights',flag,value]),
                          redirect_stderr(io.StringIO())):
                        with self.assertRaises(SystemExit) as error:
                            cli.extract_main()
                        self.assertEqual(error.exception.code,2)

    def test_identifier_length_must_match_explicit_format_before_loading(self):
        for identifier, flags in [("0123456789abcdef", []), ("31f4e1bf", ["--experimental-payload64"]),
                                  ("0123456789abcdeg", ["--experimental-payload64"])]:
            with self.subTest(identifier=identifier, flags=flags):
                with (patch.object(cli, "load_videoseal_engine", side_effect=AssertionError("must not load")),
                      patch.object(sys, "argv", ["vwt-embed", "source.mp4", "--output", "out.mp4", "--model", "weights",
                                                "--trace-id", identifier, *flags]), redirect_stderr(io.StringIO())):
                    with self.assertRaises(SystemExit) as error:
                        cli.main()
                    self.assertEqual(error.exception.code, 2)

    def test_experimental_load_failure_keeps_error_output_and_exit_one(self):
        with (patch.object(cli, "load_videoseal_engine", side_effect=RuntimeError("experimental unavailable")),
              patch.object(cli, "media_tools", return_value=("ffmpeg", "ffprobe")),
              patch.object(sys, "argv", ["vwt-extract", "sample.mp4", "--model", "weights", "--experimental-payload64"]),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            self.assertEqual(cli.extract_main(), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("experimental unavailable", err.getvalue())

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
