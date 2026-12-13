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


class MultiWindowResult(TypedDict):
    research_only: Literal[True]
    original_result: ExtractResult
    additional_trace_ids: list[str]
    window_hits: NotRequired[list[WindowHit]]


class RecoveryCandidate(TypedDict):
    trace_id: str
    flipped_positions: list[int]


class RecoveredMatch(RecoveryCandidate):
    window_index: int
    recovery_method: str


class ResearchWindow(TypedDict):
    window_index: int
    sampled_frames: int
    original_trace_id: str | None
    original_review: bool
    recovery_status: Literal['not_needed', 'not_eligible', 'searched', 'budget_skipped']
    attempts: int
    candidates: list[RecoveryCandidate]


class ResearchExtractResult(TypedDict):
    schema_version: Literal[1]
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
