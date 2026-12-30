"""Read candidate trace identifiers from a video with a local VideoSeal model."""

from collections.abc import Iterator
from pathlib import Path
from typing import Literal, cast

import torch

from .media import VideoInfo, ffmpeg_process, frame_decoder, probe_video
from .payload import COPIES, WORD_BITS, decode_checked_word
from .payload64 import decode_payload_candidates
from .progress import report_batch
from .result import ExtractResult, ResearchExtractResult, ResearchWindow, TraceMatch, WindowHit
from .recovery import (
    DEFAULT_RECOVERY_AGREEMENT_PERCENT, RECOVERY_AGREEMENT_CHOICES, RECOVERY_METHOD, recover_legacy_scores,
)
from .videoseal import detect_batch, frame_batches, load_model

SAMPLE_FPS = 8
WINDOW_SECONDS = 2
REPEAT_AGREEMENT_FOR_REVIEW = DEFAULT_RECOVERY_AGREEMENT_PERCENT / 100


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


class WindowClock:
    """Match decoder output ordinals to PTS from the same FFmpeg invocation."""

    def __init__(self, path: Path):
        self.path = path
        self.count = 0
        self.hits: list[tuple[int, int, str, Literal["regular", "short"]]] = []

    def resolve(self) -> list[WindowHit]:
        times = []
        with self.path.open(encoding="ascii") as stream:
            for line in stream:
                index, pts = map(int, line.split())
                if index != len(times) or (times and pts <= times[-1]) or pts < 0:
                    raise ValueError("Invalid sample timestamps.")
                times.append(pts)
        if len(times) != self.count:
            raise ValueError("Sample timestamps do not match decoded frames.")
        return [WindowHit(trace_id=identifier, window=kind,
                          first_sample_ms=(times[first] + 500) // 1000,
                          last_sample_ms=(times[last] + 500) // 1000)
                for first, last, identifier, kind in sorted(self.hits)]


def _record_recovery(
    observation: ResearchExtractResult, window: torch.Tensor, trace_id: str | None,
    review_window: bool, first: int, size: int,
) -> None:
    agreement = observation['recovery_agreement_percent']
    index = observation['total_windows']
    entry: ResearchWindow = dict(window_index=index, sampled_frames=len(window), original_trace_id=trace_id,
                 original_review=review_window, recovery_status='not_needed', attempts=0, candidates=[])
    if observation['schema_version'] == 2:
        entry.update(window_size=size, first_sample_index=first)
    if trace_id is None:
        copies = window.mean(dim=0).reshape(COPIES, WORD_BITS)
        votes = copies.mean(dim=0)
        eligible = review_window or (
            agreement < DEFAULT_RECOVERY_AGREEMENT_PERCENT
            and repeat_agreement(copies, votes > 0) >= agreement / 100
        )
        if not eligible:
            entry['recovery_status'] = 'not_eligible'
        elif observation['searched_windows'] >= observation['max_search_windows']:
            entry['recovery_status'] = 'budget_skipped'
        else:
            reading = recover_legacy_scores(votes.tolist())
            entry.update(recovery_status='searched', attempts=reading['attempts'], candidates=reading['candidates'])
            observation['searched_windows'] += 1
            observation['recovery_attempts'] += reading['attempts']
            for candidate in reading['candidates']:
                observation['recovered_matches'].append(dict(candidate, window_index=index, recovery_method=RECOVERY_METHOD))
    observation['windows'].append(entry)
    observation['total_windows'] += 1
    observation['budget_exhausted'] = observation['searched_windows'] >= observation['max_search_windows']


def _observe_short_windows(batches: Iterator[torch.Tensor], ids: dict[str, None],
                           clock: WindowClock | None = None,
                           research: ResearchExtractResult | None = None) -> Iterator[torch.Tensor]:
    """Inspect full four-sample windows and the existing eight-sample scan in one pass."""
    def observe(window: torch.Tensor, first: int) -> None:
        identifier, flag = read_window(window)
        if research is not None:
            _record_recovery(research, window, identifier, flag, first, 4 if len(window) == 4 else 8)
        if identifier:
            ids[identifier] = None
            if clock is not None:
                clock.hits.append((first, first + len(window) - 1, identifier, "short"))

    pending = torch.empty((0, COPIES * WORD_BITS))
    start = 0
    next_four = 0
    for batch in batches:
        pending = torch.cat((pending, batch))
        while next_four + 4 <= start + len(pending):
            offset = next_four - start
            observe(pending[offset:offset + 4], next_four)
            next_four += 2
            if offset == 4:
                observe(pending[:8], start)
                start += 4
                pending = pending[4:]
        yield batch
    # Four samples after a full window are just overlap, not a new tail.
    if len(pending) > 4:
        observe(pending, start)


def repeat_agreement(copies: torch.Tensor, bits: torch.Tensor) -> float:
    return ((copies > 0) == bits).float().mean().item()


def read_window(scores: torch.Tensor) -> tuple[str | None, bool]:
    copies = scores.mean(dim=0).reshape(COPIES, WORD_BITS)
    bits = copies.mean(dim=0) > 0
    digits = "".join(str(bit) for bit in bits.to(torch.uint8).tolist())
    word = int(digits, 2).to_bytes(WORD_BITS // 8, "big")
    identifier = decode_checked_word(word)
    if identifier is not None:
        return identifier.hex(), False

    # This heuristic only marks a window for review. It never validates a candidate.
    return None, repeat_agreement(copies, bits) >= REPEAT_AGREEMENT_FOR_REVIEW


def extract_video(source: Path, checkpoint: Path, *, ffmpeg: str, ffprobe: str) -> ExtractResult:
    return extract_video_with_model(source, load_model(checkpoint), ffmpeg=ffmpeg, ffprobe=ffprobe)


def extract_video_with_model(
    source: Path, model: torch.jit.ScriptModule, *, ffmpeg: str, ffprobe: str,
    probe_timeout_seconds: int = 30, video: VideoInfo | None = None, time_span: tuple[float, float] | None = None,
    experimental_payload64: bool = False,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
    short_ids: dict[str, None] | None = None,
    clock: WindowClock | None = None,
) -> ExtractResult:
    return cast(ExtractResult, _extract_video_core(
        source, model, ffmpeg=ffmpeg, ffprobe=ffprobe, probe_timeout_seconds=probe_timeout_seconds,
        video=video, time_span=time_span, experimental_payload64=experimental_payload64, short_ids=short_ids, clock=clock,
        ffmpeg_threads=ffmpeg_threads, ffmpeg_filter_threads=ffmpeg_filter_threads))


def extract_video_research_with_model(
    source: Path, model: torch.jit.ScriptModule, *, ffmpeg: str, ffprobe: str,
    probe_timeout_seconds: int = 30, video: VideoInfo | None = None,
    time_span: tuple[float, float] | None = None,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
    recovery_agreement_percent: int = DEFAULT_RECOVERY_AGREEMENT_PERCENT,
    short_recovery: bool = False,
) -> ResearchExtractResult:
    if short_recovery and recovery_agreement_percent != 80:
        raise ValueError("Short recovery requires 80 percent agreement.")
    if type(recovery_agreement_percent) is not int or recovery_agreement_percent not in RECOVERY_AGREEMENT_CHOICES:
        raise ValueError("Experimental recovery agreement must be 75 or 80 percent.")
    return cast(ResearchExtractResult, _extract_video_core(
        source, model, ffmpeg=ffmpeg, ffprobe=ffprobe, probe_timeout_seconds=probe_timeout_seconds,
        video=video, time_span=time_span, ffmpeg_threads=ffmpeg_threads,
        ffmpeg_filter_threads=ffmpeg_filter_threads, research=True,
        recovery_agreement_percent=recovery_agreement_percent, short_recovery=short_recovery))


def _extract_video_core(
    source: Path, model: torch.jit.ScriptModule, *, ffmpeg: str, ffprobe: str,
    probe_timeout_seconds: int = 30, video: VideoInfo | None = None,
    time_span: tuple[float, float] | None = None, experimental_payload64: bool = False,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0, research: bool = False,
    short_ids: dict[str, None] | None = None,
    clock: WindowClock | None = None,
    recovery_agreement_percent: int = DEFAULT_RECOVERY_AGREEMENT_PERCENT,
    short_recovery: bool = False,
) -> ExtractResult | ResearchExtractResult:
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
    if clock is not None:
        decoder[-1:-1] = ["-enc_time_base", "1:1000000", "-stats_mux_pre", str(clock.path),
                          "-stats_mux_pre_fmt", "{n} {pts}"]
    window_size = max(1, round(min(video.fps, SAMPLE_FPS) * WINDOW_SECONDS))
    matches: dict[str, TraceMatch] = {}
    needs_review = False
    saw_frames = False
    observation: ResearchExtractResult | None = None
    if research:
        observation = dict(schema_version=2 if short_recovery else 1, research_only=True, recovery_method=RECOVERY_METHOD,
            recovery_agreement_percent=recovery_agreement_percent,
            original_result={'decode_status': 'not_detected', 'matches': []},
            recovered_matches=[], windows=[], total_windows=0, searched_windows=0,
            recovery_attempts=0, max_search_windows=32, max_attempts_per_window=697, budget_exhausted=False)
    with ffmpeg_process(decoder, decode=True) as reader, torch.inference_mode():
        assert reader.stdout is not None
        frames = frame_batches(reader.stdout, video, model.chunk_size)
        # This checkpoint returns 256 message scores and an unused mask channel.
        predictions = (detect_batch(model, batch).reshape(len(batch), 1 + COPIES * WORD_BITS, -1)
                       for batch in frames)
        scores = (pred[:, 1:].mean(dim=2) for pred in predictions)
        if short_recovery and window_size > 8:
            # Consume predictions in sample order so batch boundaries never decide who gets the budget.
            samples = (row for batch in scores for row in batch.split(1))
            scores = _observe_short_windows(samples, {}, research=observation)
        elif short_ids is not None and window_size > 8:
            scores = _observe_short_windows(scores, short_ids, clock)
        for ordinal, window in enumerate(detection_windows(scores, window_size)):
            report_batch(0, None)
            saw_frames = True
            trace_id, review_window = read_window(window)
            if clock is not None:
                first = ordinal * max(1, window_size // 2)
                clock.count = first + len(window)
                if trace_id:
                    clock.hits.append((first, clock.count - 1, trace_id, "regular"))
            identifiers = [trace_id] if trace_id is not None else []
            if experimental_payload64:
                identifiers.extend(candidate.identifier.hex()
                                   for candidate in decode_payload_candidates(window.mean(dim=0).tolist()))
            for identifier in identifiers:
                matches[identifier] = {"trace_id": identifier, "start_ms": None, "end_ms": None}
            needs_review |= review_window
            if observation is not None:
                _record_recovery(observation, window, trace_id, review_window,
                                 ordinal * max(1, window_size // 2), window_size)

    if not saw_frames:
        raise ValueError("The input produced no video frames.")
    original_result: ExtractResult = {'decode_status': 'candidate_found', 'matches': list(matches.values())} if matches else {
        'decode_status': 'inconclusive' if needs_review else 'not_detected', 'matches': []}
    if observation is not None:
        observation['original_result'] = original_result
        return observation
    return original_result
