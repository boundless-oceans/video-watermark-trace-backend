"""Shared watermark operations; heavy dependencies load only when needed."""

from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .result import ExtractResult

if TYPE_CHECKING:
    import torch


class WatermarkEngine(Protocol):
    def embed(
        self, source: Path, output: Path, identifier: bytes, *, ffmpeg: str, ffprobe: str,
        visible_text: str | None = None, font_file: Path | None = None,
    ) -> None: ...

    def extract(self, source: Path, *, ffmpeg: str, ffprobe: str) -> ExtractResult: ...


class VideoSealEngine:
    """Reuse a loaded CPU model across embedding and extraction operations."""

    def __init__(self, model: "torch.jit.ScriptModule") -> None:
        self._model = model

    def embed(
        self, source: Path, output: Path, identifier: bytes, *, ffmpeg: str, ffprobe: str,
        visible_text: str | None = None, font_file: Path | None = None,
    ) -> None:
        from .embed import embed_video_with_model

        embed_video_with_model(source, output, identifier, self._model, ffmpeg=ffmpeg,
                               ffprobe=ffprobe, visible_text=visible_text, font_file=font_file)

    def extract(self, source: Path, *, ffmpeg: str, ffprobe: str) -> ExtractResult:
        from .extract import extract_video_with_model

        return extract_video_with_model(source, self._model, ffmpeg=ffmpeg, ffprobe=ffprobe)


def load_videoseal_engine(checkpoint: Path) -> VideoSealEngine:
    try:
        import torch
    except ImportError:
        raise RuntimeError('Install the watermark dependencies with pip install -e ".[watermark]".') from None

    from .videoseal import load_model

    torch.set_num_threads(min(4, torch.get_num_threads()))
    return VideoSealEngine(load_model(checkpoint))
