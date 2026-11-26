"""Compare export timing and full versus sampled verification on one local clip."""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp
from time import perf_counter
from unittest.mock import patch

import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vwt_watermark import embed, extract, media
from vwt_watermark.payload import TRACE_BYTES
from vwt_watermark.videoseal import frame_batches, load_model


class TimedEmbedder:
    def __init__(self, model):
        self.model = model
        self.seconds = 0.0

    def __getattr__(self, name):
        return getattr(self.model, name)

    def embed(self, *args, **kwargs):
        start = perf_counter()
        frames = self.model.embed(*args, **kwargs)
        self.seconds += perf_counter() - start
        return frames


def duration_seconds(ffprobe: str, video: Path) -> float:
    value = subprocess.check_output(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file", "-select_streams", "V:0",
         "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(video)],
        stdin=subprocess.DEVNULL, timeout=30, text=True,
    )
    duration = float(value.strip())
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("The benchmark needs a video stream with a known positive duration.")
    return duration


def transcode_reference(ffmpeg: str, source: Path, output: Path, video: media.VideoInfo) -> float:
    """Time the same RGB decode and encode pipeline without neural inference."""
    start = perf_counter()
    decoder = media.frame_decoder(ffmpeg, source, [f"fps=fps={video.fps}:start_time=0",
                                                   f"scale={video.width}:{video.height}"])
    encoder = media.video_encoder(ffmpeg, source, output, video)
    with media.ffmpeg_process(decoder, decode=True) as reader, media.ffmpeg_process(encoder, decode=False) as writer:
        assert reader.stdout is not None and writer.stdin is not None
        shutil.copyfileobj(reader.stdout, writer.stdin, length=4 * 1024**2)
        writer.stdin.close()
    return perf_counter() - start


def repeat_artifact(ffmpeg: str, source: Path, output: Path, repeats: int) -> None:
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
         "-stream_loop", str(repeats - 1), "-protocol_whitelist", "file", "-i", str(source),
         "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", str(output)],
        stdin=subprocess.DEVNULL, check=True, timeout=60,
    )


def candidate_ids(result: extract.ExtractResult) -> list[str]:
    return [match["trace_id"] for match in result["matches"]]


def sample_positions(duration: float, window: float) -> list[float]:
    tail = max(0.0, duration - window)
    return [0.0, tail / 2, tail] if tail else [0.0]


def readback_windows(
    artifact: Path, model: torch.jit.ScriptModule, trace_id: str, *,
    ffmpeg: str, ffprobe: str, duration: float, window: float,
) -> dict:
    """Prototype seeking into the encoded artifact while using the production detector."""
    start = perf_counter()
    checks = []
    for offset in sample_positions(duration, window):
        frames_sampled = 0

        def seek_decoder(tool: str, source: Path, filters: list[str]) -> list[str]:
            command = media.frame_decoder(tool, source, filters)
            input_index = command.index("-i")
            command[input_index:input_index] = ["-ss", f"{offset:.6f}"]
            command[-1:-1] = ["-t", f"{window:.6f}"]
            return command

        def count_batches(*args, **kwargs):
            nonlocal frames_sampled
            for batch in frame_batches(*args, **kwargs):
                frames_sampled += len(batch)
                yield batch

        with patch.object(extract, "frame_decoder", seek_decoder), patch.object(extract, "frame_batches", count_batches):
            result = extract.extract_video_with_model(artifact, model, ffmpeg=ffmpeg, ffprobe=ffprobe)
        checks.append({"offset_seconds": offset, "decode_status": result["decode_status"],
                       "frames_sampled": frames_sampled, "candidate_ids": candidate_ids(result)})
    return {"seconds": perf_counter() - start, "checks": checks,
            "verified": all(check["candidate_ids"] == [trace_id] for check in checks)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="short MP4 with a known video duration")
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--trace-id", required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--repeats", type=int, default=8)
    parser.add_argument("--window-seconds", type=float, default=2.0)
    parser.add_argument("--work-dir", type=Path, default=Path("test-media/export-performance"))
    args = parser.parse_args()
    if not re.fullmatch(rf"[0-9a-fA-F]{{{TRACE_BYTES * 2}}}", args.trace_id):
        parser.error("--trace-id must be a supported hexadecimal trace identifier")
    if args.repeats < 1 or not math.isfinite(args.window_seconds) or args.window_seconds <= 0:
        parser.error("--repeats and --window-seconds must be positive")

    ffmpeg, ffprobe = shutil.which(args.ffmpeg), shutil.which(args.ffprobe)
    if ffmpeg is None or ffprobe is None:
        parser.error("ffmpeg and ffprobe must be available")
    ffmpeg, ffprobe = str(Path(ffmpeg).resolve()), str(Path(ffprobe).resolve())
    source = args.source.resolve(strict=True)
    trace_id = args.trace_id.lower()
    args.work_dir.mkdir(parents=True, exist_ok=True)
    run = Path(mkdtemp(prefix="run-", dir=args.work_dir.resolve()))
    print(f"Report directory: {run}", flush=True)

    video = media.probe_video(source, ffprobe)
    source_seconds = duration_seconds(ffprobe, source)
    reference = run / "unmarked.mp4"
    reference_seconds = transcode_reference(ffmpeg, source, reference, video)
    print(f"FFmpeg-only reference: {reference_seconds:.2f}s", flush=True)

    torch.set_num_threads(min(4, torch.get_num_threads()))
    model = load_model(args.checkpoint)
    timed_embedder = TimedEmbedder(model)
    marked = run / "marked.mp4"
    start = perf_counter()
    embed.embed_video_with_model(source, marked, bytes.fromhex(trace_id), timed_embedder,
                                 ffmpeg=ffmpeg, ffprobe=ffprobe)
    export_seconds = perf_counter() - start
    print(f"Embed and encode: {export_seconds:.2f}s including {timed_embedder.seconds:.2f}s of model calls", flush=True)

    repeated = run / "marked-repeated.mp4"
    repeat_artifact(ffmpeg, marked, repeated, args.repeats)
    repeated_seconds = duration_seconds(ffprobe, repeated)
    print(f"Comparing readbacks on {repeated_seconds:.2f}s of stream-copied repetition", flush=True)
    start = perf_counter()
    full = extract.extract_video_with_model(repeated, model, ffmpeg=ffmpeg, ffprobe=ffprobe)
    full_seconds = perf_counter() - start
    sampled = readback_windows(repeated, model, trace_id, ffmpeg=ffmpeg, ffprobe=ffprobe,
                               duration=repeated_seconds, window=args.window_seconds)
    control = readback_windows(reference, model, trace_id, ffmpeg=ffmpeg, ffprobe=ffprobe,
                               duration=duration_seconds(ffprobe, reference), window=args.window_seconds)
    summary = {
        "source_video_seconds": source_seconds, "geometry": [video.width, video.height], "fps": str(video.fps),
        "trace_id": trace_id, "torch_threads": torch.get_num_threads(), "torch_version": torch.__version__,
        "ffmpeg_reference_seconds": reference_seconds, "embed_and_encode_seconds": export_seconds,
        "model_embed_calls_seconds": timed_embedder.seconds, "repeated_video_seconds": repeated_seconds,
        "window_seconds": args.window_seconds,
        "full_readback": {"seconds": full_seconds, "decode_status": full["decode_status"],
                          "candidate_ids": candidate_ids(full)},
        "sampled_readback": sampled, "unmarked_control": control,
    }
    (run / "results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Full readback: {full_seconds:.2f}s. Sampled readback: {sampled['seconds']:.2f}s.")
    print(f"Three-window verification: {sampled['verified']}. Unmarked control accepted: {control['verified']}.")
    return int(candidate_ids(full) != [trace_id] or not sampled["verified"] or control["verified"])


if __name__ == "__main__":
    raise SystemExit(main())
