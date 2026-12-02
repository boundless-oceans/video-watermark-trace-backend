"""Read candidate trace identifiers from a video with a local VideoSeal model."""

from collections.abc import Iterator
from pathlib import Path

import torch

from .media import VideoInfo, ffmpeg_process, frame_decoder, probe_video
from .payload import COPIES, WORD_BITS, decode_checked_word
from .payload64 import decode_payload_candidates
from .result import ExtractResult, TraceMatch
from .videoseal import frame_batches, load_model

SAMPLE_FPS = 8
WINDOW_SECONDS = 2
REPEAT_AGREEMENT_FOR_REVIEW = 0.8


def detection_windows(batches: Iterator[torch.Tensor], window_size: int) -> Iterator[torch.Tensor]:
    """Produce half-overlapping windows, including a short sample or a final partial window."""
    hop = max(1, window_size // 2)
    buffer = torch.empty((0, COPIES * WORD_BITS))
    unseen_scores = False
    for batch in batches:
        buffer = torch.cat((buffer, batch))
        unseen_scores = True
        while len(buffer) >= window_size:
            yield buffer[:window_size]
            unseen_scores = len(buffer) > window_size
            buffer = buffer[hop:]
    if unseen_scores:
        yield buffer


def read_window(scores: torch.Tensor) -> tuple[str | None, bool]:
    copies = scores.mean(dim=0).reshape(COPIES, WORD_BITS)
    bits = copies.mean(dim=0) > 0
    digits = "".join(str(bit) for bit in bits.to(torch.uint8).tolist())
    word = int(digits, 2).to_bytes(WORD_BITS // 8, "big")
    identifier = decode_checked_word(word)
    if identifier is not None:
        return identifier.hex(), False

    # This heuristic only marks a window for review. It never validates a candidate.
    agreement = ((copies > 0) == bits).float().mean().item()
    return None, agreement >= REPEAT_AGREEMENT_FOR_REVIEW


def extract_video(source: Path, checkpoint: Path, *, ffmpeg: str, ffprobe: str) -> ExtractResult:
    return extract_video_with_model(source, load_model(checkpoint), ffmpeg=ffmpeg, ffprobe=ffprobe)


def extract_video_with_model(
    source: Path, model: torch.jit.ScriptModule, *, ffmpeg: str, ffprobe: str,
    probe_timeout_seconds: int = 30, video: VideoInfo | None = None, time_span: tuple[float, float] | None = None,
    experimental_payload64: bool = False,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
) -> ExtractResult:
    source = source.resolve(strict=True)
    if not source.is_file():
        raise ValueError("The input must be a video file.")
    if video is None:
        video = probe_video(source, ffprobe, timeout_seconds=probe_timeout_seconds)

    # Select actual frames by timestamp without duplicating frames at lower or variable rates.
    sample_interval = 1 / SAMPLE_FPS
    selection = rf"select=isnan(prev_selected_t)+gte(t-prev_selected_t+0.000001\,{sample_interval})"
    filters = [selection, f"scale={video.width}:{video.height}"]
    if time_span is None:
        decoder = frame_decoder(ffmpeg, source, filters, threads=ffmpeg_threads, filter_threads=ffmpeg_filter_threads)
    else:
        decoder = frame_decoder(ffmpeg, source, filters, time_span=time_span,
                                threads=ffmpeg_threads, filter_threads=ffmpeg_filter_threads)
    window_size = max(1, round(min(video.fps, SAMPLE_FPS) * WINDOW_SECONDS))
    matches: dict[str, TraceMatch] = {}
    needs_review = False
    saw_frames = False
    with ffmpeg_process(decoder, decode=True) as reader, torch.inference_mode():
        assert reader.stdout is not None
        frames = frame_batches(reader.stdout, video, model.chunk_size)
        # This checkpoint returns 256 message scores and an unused mask channel.
        predictions = (model.detect(batch, True).reshape(len(batch), 1 + COPIES * WORD_BITS, -1)
                       for batch in frames)
        scores = (pred[:, 1:].mean(dim=2) for pred in predictions)
        for window in detection_windows(scores, window_size):
            saw_frames = True
            trace_id, review_window = read_window(window)
            identifiers = [trace_id] if trace_id is not None else []
            if experimental_payload64:
                identifiers.extend(candidate.identifier.hex()
                                   for candidate in decode_payload_candidates(window.mean(dim=0).tolist()))
            for identifier in identifiers:
                matches[identifier] = {"trace_id": identifier, "start_ms": None, "end_ms": None}
            needs_review |= review_window

    if not saw_frames:
        raise ValueError("The input produced no video frames.")
    if matches:
        return {"decode_status": "candidate_found", "matches": list(matches.values())}
    return {"decode_status": "inconclusive" if needs_review else "not_detected", "matches": []}
