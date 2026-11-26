"""Machine-readable output shared by local extraction and the HTTP API."""

from typing import Literal

from typing_extensions import TypedDict


class TraceMatch(TypedDict):
    trace_id: str
    start_ms: int | None
    end_ms: int | None


class ExtractResult(TypedDict):
    decode_status: Literal["candidate_found", "not_detected", "inconclusive"]
    matches: list[TraceMatch]
