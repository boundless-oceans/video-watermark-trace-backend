"""Machine-readable output shared by local extraction and the HTTP API."""

from typing import Literal

from typing_extensions import NotRequired, TypedDict


class TraceMatch(TypedDict):
    trace_id: str
    start_ms: int | None
    end_ms: int | None


class ExtractResult(TypedDict):
    decode_status: Literal["candidate_found", "not_detected", "inconclusive"]
    matches: list[TraceMatch]


class WindowHit(TypedDict):
    trace_id: str
    window: Literal["regular", "short"]
    first_sample_ms: int
    last_sample_ms: int


class ReviewInterval(TypedDict):
    trace_id: str
    first_sample_ms: int
    last_sample_ms: int
    regular_hits: int
    short_hits: int


def review_intervals(hits: list[WindowHit]) -> list[ReviewInterval]:
    """Merge time-ordered sample spans per ID without bridging gaps or changing hits."""
    intervals: list[ReviewInterval] = []
    latest: dict[str, ReviewInterval] = {}
    for hit in hits:
        key = hit["trace_id"]
        first, last = hit["first_sample_ms"], hit["last_sample_ms"]
        current = latest.get(key)
        if current is None or first > current["last_sample_ms"]:
            current = ReviewInterval(trace_id=key, first_sample_ms=first, last_sample_ms=last,
                                     regular_hits=0, short_hits=0)
            intervals.append(current)
            latest[key] = current
        else:
            current["last_sample_ms"] = max(current["last_sample_ms"], last)
        if hit["window"] == "regular":
            current["regular_hits"] += 1
        else:
            current["short_hits"] += 1
    return intervals


class MultiWindowResult(TypedDict):
    research_only: Literal[True]
    original_result: ExtractResult
    additional_trace_ids: list[str]
    window_hits: NotRequired[list[WindowHit]]
    review_intervals: NotRequired[list[ReviewInterval]]


class RecoveryCandidate(TypedDict):
    trace_id: str
    flipped_positions: list[int]


class RecoveredMatch(RecoveryCandidate):
    window_index: int
    recovery_method: str


class ResearchWindow(TypedDict):
    window_size: NotRequired[int]
    first_sample_index: NotRequired[int]
    window_index: int
    sampled_frames: int
    original_trace_id: str | None
    original_review: bool
    recovery_status: Literal['not_needed', 'not_eligible', 'searched', 'budget_skipped']
    attempts: int
    candidates: list[RecoveryCandidate]


class ResearchExtractResult(TypedDict):
    schema_version: Literal[1, 2]
    research_only: Literal[True]
    recovery_method: str
    recovery_agreement_percent: int
    original_result: ExtractResult
    recovered_matches: list[RecoveredMatch]
    windows: list[ResearchWindow]
    total_windows: int
    searched_windows: int
    recovery_attempts: int
    max_search_windows: Literal[32]
    max_attempts_per_window: Literal[697]
    budget_exhausted: bool
