"""Command-line entry point for exporting a video with a watermark."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(prog="vwt-embed", description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace-id", required=True, help="eight hex digits for a test identifier")
    parser.add_argument("--visible-text", help="optional text to draw before embedding")
    parser.add_argument("--font-file", type=Path, help="font for visible text")
    parser.add_argument("--model", type=Path, default=os.environ.get("VWT_VIDEOSEAL_MODEL"),
                        help="path to y_256b_img.jit (defaults to VWT_VIDEOSEAL_MODEL)")
    parser.add_argument("--json", action="store_true", help="write one JSON result to standard output")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-fA-F]{8}", args.trace_id):
        parser.error("--trace-id must contain exactly eight hex digits")
    if args.visible_text is not None and (not args.visible_text.strip() or "\x00" in args.visible_text):
        parser.error("--visible-text must contain printable text")
    if args.font_file is not None and args.visible_text is None:
        parser.error("--font-file requires --visible-text")
    if args.model is None:
        parser.error("provide --model or set VWT_VIDEOSEAL_MODEL")

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        print("vwt-embed: ffmpeg and ffprobe must be available on PATH.", file=sys.stderr)
        return 1
    try:
        import torch

        from .embed import embed_video
    except ImportError:
        print('vwt-embed: install the watermark dependencies with pip install -e ".[watermark]".',
              file=sys.stderr)
        return 1

    try:
        torch.set_num_threads(min(4, torch.get_num_threads()))
        embed_video(args.input, args.output, bytes.fromhex(args.trace_id), args.model,
                    ffmpeg=str(Path(ffmpeg).resolve()), ffprobe=str(Path(ffprobe).resolve()),
                    visible_text=args.visible_text, font_file=args.font_file)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"vwt-embed: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"output": str(args.output), "trace_id": args.trace_id.lower()}))
    else:
        print(f"Exported: {args.output} (trace_id={args.trace_id.lower()})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
