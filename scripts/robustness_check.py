"""Blind paired readback of short edits of an export and its unmarked source."""
import argparse
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile

from scripts.video_transforms import classify_reading
from vwt_api.config import load_settings
from vwt_watermark.engine import load_videoseal_engine
from vwt_watermark.media import probe_video

# Case, length in seconds, H.264 CRF, optional filter.
CASES = (
    ("reference", 2, 18, None),
    ("short", 1, 18, None),
    ("compress", 2, 30, None),
    ("scale720", 2, 30, "scale=1280:720"),
    ("crop80", 2, 18, "crop=trunc(iw*0.4)*2:trunc(ih*0.4)*2"),
    ("combined", 2, 30, "crop=trunc(iw*0.4)*2:trunc(ih*0.4)*2,scale=1280:720"),
)


def check_clip(engine, settings, src, dest, offset, case, expected, negative):
    name, seconds, crf, vf = case
    cmd = [settings.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n", "-threads", "3",
           "-filter_threads", "1", "-protocol_whitelist", "file", "-ss", str(offset),
           "-i", str(src.resolve()), "-map", "0:V:0", "-an", "-t", str(seconds)]
    if vf:
        cmd.extend(["-vf", vf])
    cmd.extend(["-c:v", "libx264", "-threads", "3", "-preset", "veryfast",
                "-crf", str(crf), "-pix_fmt", "yuv420p", str(dest)])
    subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    clip = probe_video(dest, settings.ffprobe, timeout_seconds=30)
    if not clip.duration_seconds or abs(clip.duration_seconds - seconds) > 0.1:
        raise ValueError("Edited duration out of range.")
    result = engine.extract(dest, ffmpeg=settings.ffmpeg, ffprobe=settings.ffprobe)
    return dict(case=name, negative=negative, seconds=clip.duration_seconds, crf=crf, filter=vf,
                width=clip.width, height=clip.height, size=dest.stat().st_size,
                status=classify_reading(result, expected, negative=negative), reading=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("original", type=Path)
    parser.add_argument("trace_id")
    parser.add_argument("report", type=Path)
    parser.add_argument("--offset", type=float, default=0.)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{8}", args.trace_id) or not math.isfinite(args.offset) or args.offset < 0:
        parser.error("Expected lowercase eight-digit hex ID and nonnegative start time.")
    settings = load_settings()
    sources = (args.export, args.original)
    if not all(p.is_file() and p.suffix.lower() == ".mp4" for p in sources) or sources[0].samefile(sources[1]):
        parser.error("Choose two distinct local MP4 files.")
    for src in sources:
        video = probe_video(src, settings.ffprobe, timeout_seconds=30)
        if not video.duration_seconds or args.offset + max(c[1] for c in CASES) > video.duration_seconds:
            parser.error("Both inputs must cover the requested interval.")
        if video.width * 9 != video.height * 16 or video.height < 720:
            parser.error("This comparison requires 16:9 inputs of at least 720p.")
    if not settings.videoseal_model or not settings.videoseal_model.is_file():
        parser.error("Set VWT_VIDEOSEAL_MODEL to a local VideoSeal checkpoint.")
    if args.report.exists():
        parser.error("Choose a new report path.")
    engine = load_videoseal_engine(settings.videoseal_model, ffmpeg_threads=3, ffmpeg_filter_threads=1)
    rows = []
    with args.report.open("x", encoding="utf-8") as output:
        for case in CASES:
            for negative, src in zip((False, True), sources):
                try:
                    with tempfile.TemporaryDirectory() as folder:
                        row = check_clip(engine, settings, src, Path(folder)/"sample.mp4",
                                         args.offset, case, args.trace_id, negative)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    row = dict(case=case[0], negative=negative, status="processing_failed", error=type(exc).__name__)
                rows.append(row)
                print(row["case"], "control" if negative else "export", row["status"], flush=True)
                output.seek(0)
                json.dump(dict(offset=args.offset, expected=args.trace_id, checks=rows), output, indent=2)
                output.truncate()
                output.flush()
    return int(any(r["status"] == "processing_failed" for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
