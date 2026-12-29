"""Shared watermark operations; heavy dependencies load only when needed."""

from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

from .result import ExtractResult, MultiWindowResult, ResearchExtractResult, review_intervals
from .media import VideoInfo, validate_thread_limit
from .recovery import DEFAULT_RECOVERY_AGREEMENT_PERCENT
from .profile import (LEGACY_PROFILE, EXPERIMENTAL64_PROFILE,
                      EXPERIMENTAL_CPU_CACHE_PROFILE, EXPERIMENTAL64_CPU_CACHE_PROFILE)

if TYPE_CHECKING:
    import torch


class CpuRetryRequired(RuntimeError):
    """The engine disabled its failed accelerator; retry from the source once."""


class WatermarkEngine(Protocol):
    @property
    def profile_id(self) -> str: ...

    @property
    def embedding_device(self) -> str: ...

    @property
    def window_seconds(self) -> float: ...

    def embed(
        self, source: Path, output: Path, identifier: bytes, *, ffmpeg: str, ffprobe: str,
        visible_text: str | None = None, font_file: Path | None = None,
        probe_timeout_seconds: int = 30, preserve_timestamps: bool = False,
    ) -> None: ...

    def extract(
        self, source: Path, *, ffmpeg: str, ffprobe: str, probe_timeout_seconds: int = 30,
        video: VideoInfo | None = None, time_span: tuple[float, float] | None = None,
    ) -> ExtractResult: ...


class VideoSealEngine:
    """Keep CPU extraction and optionally accelerate embedding with a second model."""

    def __init__(
        self, model: "torch.jit.ScriptModule", cuda_model: "torch.jit.ScriptModule | None" = None,
        *, experimental_payload64: bool = False, experimental_cpu_cache: bool = False,
        ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
    ) -> None:
        validate_thread_limit(ffmpeg_threads)
        validate_thread_limit(ffmpeg_filter_threads)
        if experimental_cpu_cache and cuda_model is not None:
            raise ValueError("Experimental CPU cache requires a CPU-only engine.")
        self._model = model
        self._cuda_model = cuda_model
        self._experimental_payload64 = experimental_payload64
        self._experimental_cpu_cache = experimental_cpu_cache
        self._ffmpeg_threads = ffmpeg_threads
        self._ffmpeg_filter_threads = ffmpeg_filter_threads

    def cpu_cache_variant(self) -> "VideoSealEngine":
        """Share CPU weights and options, with per-video caches and no GPU state."""
        return VideoSealEngine(
            self._model, experimental_payload64=self._experimental_payload64,
            experimental_cpu_cache=True, ffmpeg_threads=self._ffmpeg_threads,
            ffmpeg_filter_threads=self._ffmpeg_filter_threads,
        )

    @property
    def profile_id(self) -> str:
        if self._experimental_cpu_cache:
            return (EXPERIMENTAL64_CPU_CACHE_PROFILE if self._experimental_payload64
                    else EXPERIMENTAL_CPU_CACHE_PROFILE).profile_id
        return (EXPERIMENTAL64_PROFILE if self._experimental_payload64 else LEGACY_PROFILE).profile_id

    @property
    def embedding_device(self) -> str:
        return "cpu" if self._cuda_model is None else "cuda"

    @property
    def window_seconds(self) -> float:
        from .extract import WINDOW_SECONDS

        return WINDOW_SECONDS

    def embed(
        self, source: Path, output: Path, identifier: bytes, *, ffmpeg: str, ffprobe: str,
        visible_text: str | None = None, font_file: Path | None = None,
        probe_timeout_seconds: int = 30, preserve_timestamps: bool = False,
    ) -> None:
        from .embed import embed_video_with_model
        from .videoseal import CudaEmbeddingError

        model = self._model if self._cuda_model is None else self._cuda_model
        if self._experimental_cpu_cache:
            from .cached_repeat import CachedRepeatEmbedder

            # Never retain a video cache on the long-lived engine or base model.
            model = CachedRepeatEmbedder(self._model)
        try:
            embed_video_with_model(
                source, output, identifier, model,
                ffmpeg=ffmpeg, ffprobe=ffprobe, visible_text=visible_text, font_file=font_file,
                probe_timeout_seconds=probe_timeout_seconds, use_cuda=self._cuda_model is not None,
                experimental_payload64=self._experimental_payload64,
                ffmpeg_threads=self._ffmpeg_threads, ffmpeg_filter_threads=self._ffmpeg_filter_threads,
                preserve_timestamps=preserve_timestamps,
            )
        except CudaEmbeddingError as error:
            self._cuda_model = None
            raise CpuRetryRequired("Retry the export on CPU.") from (error.__cause__ or error)

    def extract(
        self, source: Path, *, ffmpeg: str, ffprobe: str, probe_timeout_seconds: int = 30,
        video: VideoInfo | None = None, time_span: tuple[float, float] | None = None,
    ) -> ExtractResult:
        from .extract import extract_video_with_model

        return extract_video_with_model(source, self._model, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                        probe_timeout_seconds=probe_timeout_seconds, video=video, time_span=time_span,
                                        experimental_payload64=self._experimental_payload64,
                                        ffmpeg_threads=self._ffmpeg_threads,
                                        ffmpeg_filter_threads=self._ffmpeg_filter_threads)


    def extract_multi_window(self, source: Path, *, ffmpeg: str, ffprobe: str,
                             window_times: bool = False, probe_timeout_seconds: int = 30,
                             time_span: tuple[float, float] | None = None) -> MultiWindowResult:
        if window_times and time_span is not None:
            raise ValueError("Absolute sample timestamps require a full scan.")
        if self._experimental_payload64:
            raise ValueError("Multi-window extraction requires legacy 32-bit identifiers.")
        from contextlib import nullcontext
        from tempfile import TemporaryDirectory
        from .extract import WindowClock, extract_video_with_model

        short_ids: dict[str, None] = {}
        with TemporaryDirectory() if window_times else nullcontext() as folder:
            clock = WindowClock(Path(folder) / "samples.txt") if folder else None
            original = extract_video_with_model(
                source, self._model, ffmpeg=ffmpeg, ffprobe=ffprobe, short_ids=short_ids, clock=clock,
                time_span=time_span,
                probe_timeout_seconds=probe_timeout_seconds,
                ffmpeg_threads=self._ffmpeg_threads, ffmpeg_filter_threads=self._ffmpeg_filter_threads,
            )
            known = {match["trace_id"] for match in original["matches"]}
            result = MultiWindowResult(research_only=True, original_result=original,
                                       additional_trace_ids=[key for key in short_ids if key not in known])
            if clock:
                try:
                    result["window_hits"] = clock.resolve()
                except FileNotFoundError as exc:
                    raise ValueError("Sample timestamps unavailable.") from exc
                result["review_intervals"] = review_intervals(result["window_hits"])
            return result

    def extract_research(
        self, source: Path, *, ffmpeg: str, ffprobe: str, probe_timeout_seconds: int = 30,
        video: VideoInfo | None = None, time_span: tuple[float, float] | None = None,
        recovery_agreement_percent: int = DEFAULT_RECOVERY_AGREEMENT_PERCENT,
        short_recovery: bool = False,
    ) -> ResearchExtractResult:
        if self._experimental_payload64:
            raise ValueError('Experimental recovery supports only the legacy 32-bit identifier format.')
        from .extract import extract_video_research_with_model
        return extract_video_research_with_model(
            source, self._model, ffmpeg=ffmpeg, ffprobe=ffprobe,
            probe_timeout_seconds=probe_timeout_seconds, video=video, time_span=time_span,
            ffmpeg_threads=self._ffmpeg_threads, ffmpeg_filter_threads=self._ffmpeg_filter_threads,
            recovery_agreement_percent=recovery_agreement_percent, short_recovery=short_recovery)


def load_videoseal_engine(
    checkpoint: Path, *, device: str = "cpu", on_event: Callable[..., None] | None = None,
    experimental_payload64: bool = False, experimental_cpu_cache: bool = False,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
) -> VideoSealEngine:
    validate_thread_limit(ffmpeg_threads)
    validate_thread_limit(ffmpeg_filter_threads)
    if device not in {"cpu", "auto"}:
        raise ValueError("VideoSeal device must be cpu or auto.")
    if experimental_cpu_cache and device != "cpu":
        raise ValueError("Experimental CPU cache requires device=cpu.")
    try:
        import torch
    except ImportError:
        raise RuntimeError('Install the watermark dependencies with pip install -e ".[watermark]".') from None

    from .videoseal import load_model, load_cuda_embedding_model

    torch.set_num_threads(min(4, torch.get_num_threads()))
    model = load_model(checkpoint)
    cuda_model = None
    if device == "auto":
        event, details = "cuda_unavailable", {"reason": "pytorch_without_cuda"}
        if torch.version.cuda is not None:
            try:
                if torch.cuda.is_available():
                    cuda_model = load_cuda_embedding_model(checkpoint)
                else:
                    details = {"reason": "cuda_not_visible"}
            except (OSError, ValueError, RuntimeError, torch.jit.Error) as error:
                event = "cuda_fallback"
                details = {"level": "WARNING", "reason": "initialization_failed", "error_type": type(error).__name__}
        if cuda_model is None and on_event is not None:
            on_event(event, **details)
    return VideoSealEngine(model, cuda_model, experimental_payload64=experimental_payload64,
                           experimental_cpu_cache=experimental_cpu_cache,
                           ffmpeg_threads=ffmpeg_threads, ffmpeg_filter_threads=ffmpeg_filter_threads)
