"""Command-line entry points for standalone watermark tools."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .engine import load_videoseal_engine
from .recovery import DEFAULT_RECOVERY_AGREEMENT_PERCENT, RECOVERY_AGREEMENT_CHOICES


def thread_limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("thread limit must be an integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError("thread limit must be nonnegative (0 means automatic)")
    return number


def command_parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("input", type=Path)
    parser.add_argument("--model", type=Path, default=os.environ.get("VWT_VIDEOSEAL_MODEL"),
                        help="path to y_256b_img.jit (defaults to VWT_VIDEOSEAL_MODEL)")
    parser.add_argument("--json", action="store_true", help="write one JSON result to standard output")
    parser.add_argument("--experimental-payload64", action="store_true",
                        help="opt in to experimental 64-bit embedding or legacy/64-bit extraction")
    parser.add_argument("--ffmpeg-threads", type=thread_limit, default=0, help="video codec threads (0: automatic)")
    parser.add_argument("--ffmpeg-filter-threads", type=thread_limit, default=0, help="filter threads (0: automatic)")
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
    return str(Path(ffmpeg).resolve()), str(Path(ffprobe).resolve())


def command_engine(args: argparse.Namespace):
    options = {}
    if args.experimental_payload64:
        options["experimental_payload64"] = True
    if getattr(args, "experimental_cpu_cache", False):
        options["experimental_cpu_cache"] = True
    if args.ffmpeg_threads:
        options["ffmpeg_threads"] = args.ffmpeg_threads
    if args.ffmpeg_filter_threads:
        options["ffmpeg_filter_threads"] = args.ffmpeg_filter_threads
    return load_videoseal_engine(args.model, **options)


def main() -> int:
    parser = command_parser("vwt-embed", "Export a video with a watermark.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--trace-id", required=True, help="8 hex digits, or 16 with --experimental-payload64")
    parser.add_argument("--visible-text", help="optional text to draw before embedding")
    parser.add_argument("--font-file", type=Path, help="font for visible text")
    parser.add_argument("--experimental-cpu-cache", action="store_true",
                        help="opt in to CPU-only eight-frame propagation with four-frame batches")
    args = parse_args(parser)
    digits = 16 if args.experimental_payload64 else 8
    if not re.fullmatch(rf"[0-9a-fA-F]{{{digits}}}", args.trace_id):
        parser.error(f"--trace-id must contain exactly {digits} hex digits")
    if args.visible_text is not None and (not args.visible_text.strip() or "\x00" in args.visible_text):
        parser.error("--visible-text must contain printable text")
    if args.font_file is not None and args.visible_text is None:
        parser.error("--font-file requires --visible-text")
    try:
        ffmpeg, ffprobe = media_tools()

        engine = command_engine(args)
        engine.embed(args.input, args.output, bytes.fromhex(args.trace_id),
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
    parser.add_argument('--experimental-window-times', action='store_true',
                        help='include first and last sample timestamps for each matching window')
    parser.add_argument('--experimental-multi-window', action='store_true',
                        help='report additional legacy IDs from eight- and four-sample windows for manual review')
    parser.add_argument('--experimental-short-recovery', action='store_true',
                        help='include short windows in the shared soft recovery budget (80 percent only)')
    parser.add_argument('--experimental-soft-recovery', action='store_true',
                        help='legacy-only research recovery; keep original and recovered evidence separate')
    parser.add_argument('--experimental-recovery-agreement', type=int, choices=RECOVERY_AGREEMENT_CHOICES,
                        help='agreement percent for experimental soft recovery (default: 80)')
    args = parse_args(parser)
    if args.experimental_short_recovery and (
        not args.experimental_soft_recovery or args.experimental_recovery_agreement not in (None, 80)
    ):
        parser.error('--experimental-short-recovery requires --experimental-soft-recovery at 80 percent')
    if args.experimental_recovery_agreement is not None and not args.experimental_soft_recovery:
        parser.error('--experimental-recovery-agreement requires --experimental-soft-recovery')
    if args.experimental_window_times and not args.experimental_multi_window:
        parser.error('--experimental-window-times requires --experimental-multi-window')
    if args.experimental_soft_recovery and args.experimental_payload64:
        parser.error('--experimental-soft-recovery cannot be combined with --experimental-payload64')
    if args.experimental_multi_window:
        if args.experimental_payload64 or args.experimental_soft_recovery:
            parser.error('--experimental-multi-window requires legacy extraction without soft recovery')
        print('vwt-extract: experimental short-window candidates require manual review.', file=sys.stderr)
    if args.experimental_soft_recovery:
        print('vwt-extract: experimental recovery; checksum validation does not authenticate an identity.', file=sys.stderr)
    try:
        ffmpeg, ffprobe = media_tools()

        engine = command_engine(args)
        if args.experimental_multi_window:
            result = engine.extract_multi_window(args.input, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                                 window_times=args.experimental_window_times)
        elif args.experimental_soft_recovery:
            result = engine.extract_research(
                args.input, ffmpeg=ffmpeg, ffprobe=ffprobe,
                recovery_agreement_percent=args.experimental_recovery_agreement or DEFAULT_RECOVERY_AGREEMENT_PERCENT,
                short_recovery=args.experimental_short_recovery,
            )
        else:
            result = engine.extract(args.input, ffmpeg=ffmpeg, ffprobe=ffprobe)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"vwt-extract: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result))
    elif args.experimental_multi_window:
        print(f"research_only=True original_result: {result['original_result']['decode_status']}")
        for match in result['original_result']['matches']:
            print(f"original: {match['trace_id']}")
        for identifier in result['additional_trace_ids']:
            print(f"additional (short window): {identifier}")
        for span in result.get('review_intervals', []):
            print(f"review {span['trace_id']}: {span['first_sample_ms']}..{span['last_sample_ms']} ms "
                  f"(regular={span['regular_hits']}, short={span['short_hits']})")
        for hit in result.get('window_hits', []):
            print(f"{hit['window']} {hit['trace_id']} samples: "
                  f"{hit['first_sample_ms']}..{hit['last_sample_ms']} ms")
    elif args.experimental_soft_recovery:
        print(f"research_only=True method={result['recovery_method']}")
        print(f"recovery_agreement_percent={result['recovery_agreement_percent']}")
        print(f"original_result: {result['original_result']['decode_status']}")
        for match in result['original_result']['matches']:
            print(f"original: {match['trace_id']}")
        if args.experimental_short_recovery:
            for window in result['windows']:
                if window['original_trace_id']:
                    print(f"direct: {window['original_trace_id']} window={window['window_index']} "
                          f"size={window['window_size']} first={window['first_sample_index']}")
        for match in result['recovered_matches']:
            detail = ''
            if args.experimental_short_recovery:
                window = result['windows'][match['window_index']]
                detail = f" size={window['window_size']} first={window['first_sample_index']}"
            print(f"recovered: {match['trace_id']} window={match['window_index']}{detail} flips={match['flipped_positions']}")
        print(f"searched_windows={result['searched_windows']} recovery_attempts={result['recovery_attempts']} "
              f"budget_exhausted={result['budget_exhausted']}")
    else:
        print(result["decode_status"])
        for match in result["matches"]:
            print(match["trace_id"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
