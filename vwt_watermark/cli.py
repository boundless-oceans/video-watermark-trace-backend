"""Command-line entry points for standalone watermark tools."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def command_parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("input", type=Path)
    parser.add_argument("--model", type=Path, default=os.environ.get("VWT_VIDEOSEAL_MODEL"),
                        help="path to y_256b_img.jit (defaults to VWT_VIDEOSEAL_MODEL)")
    parser.add_argument("--json", action="store_true", help="write one JSON result to standard output")
    return parser


def parse_args(parser: argparse.ArgumentParser) -> argparse.Namespace:
    args = parser.parse_args()
    if args.model is None:
        parser.error("provide --model or set VWT_VIDEOSEAL_MODEL")
    return args


def media_tools() -> tuple[str, str]:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        raise RuntimeError("ffmpeg and ffprobe must be available on PATH.")
    try:
        import torch
    except ImportError:
        raise RuntimeError('Install the watermark dependencies with pip install -e ".[watermark]".') from None
    torch.set_num_threads(min(4, torch.get_num_threads()))
    return str(Path(ffmpeg).resolve()), str(Path(ffprobe).resolve())


def main() -> int:
    parser = command_parser("vwt-embed", "Export a video with a watermark.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace-id", required=True, help="eight hex digits for a test identifier")
    parser.add_argument("--visible-text", help="optional text to draw before embedding")
    parser.add_argument("--font-file", type=Path, help="font for visible text")
    args = parse_args(parser)
    if not re.fullmatch(r"[0-9a-fA-F]{8}", args.trace_id):
        parser.error("--trace-id must contain exactly eight hex digits")
    if args.visible_text is not None and (not args.visible_text.strip() or "\x00" in args.visible_text):
        parser.error("--visible-text must contain printable text")
    if args.font_file is not None and args.visible_text is None:
        parser.error("--font-file requires --visible-text")
    try:
        ffmpeg, ffprobe = media_tools()

        from .embed import embed_video

        embed_video(args.input, args.output, bytes.fromhex(args.trace_id), args.model,
                    ffmpeg=ffmpeg, ffprobe=ffprobe, visible_text=args.visible_text, font_file=args.font_file)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"vwt-embed: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"output": str(args.output), "trace_id": args.trace_id.lower()}))
    else:
        print(f"Exported: {args.output} (trace_id={args.trace_id.lower()})")
    return 0


def extract_main() -> int:
    parser = command_parser("vwt-extract", "Extract candidate trace identifiers from a video.")
    args = parse_args(parser)
    try:
        ffmpeg, ffprobe = media_tools()

        from .extract import extract_video

        result = extract_video(args.input, args.model, ffmpeg=ffmpeg, ffprobe=ffprobe)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"vwt-extract: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result))
    else:
        print(result["decode_status"])
        for match in result["matches"]:
            print(match["trace_id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
