"""Embed an experimental VideoSeal watermark into an MP4 export."""

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from .cached_repeat import CachedRepeatEmbedder
from .media import ffmpeg_process, frame_decoder, probe_video, video_encoder
from .payload import COPIES, checked_word
from .profile import LEGACY_PROFILE
from .progress import report_batch
from .payload64 import encode_payload64
from .timeline import probe_timeline
from .videoseal import embed_on_cuda, frame_batches, load_model


def visible_filter(directory: Path, text: str | None, font_file: Path | None) -> str:
    if text is None:
        return ""
    if font_file is None and os.name == "nt":
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        font_file = next((fonts / name for name in ("msyh.ttc", "arial.ttf")
                          if (fonts / name).is_file()), None)
    font = "font=Sans"
    if font_file is not None:
        shutil.copyfile(font_file, directory / "overlay-font")
        font = "fontfile=overlay-font"
    # FFmpeg counts CR and LF separately on Windows.
    (directory / "overlay.txt").write_text(text, encoding="utf-8", newline="\n")
    return (f"drawtext={font}:textfile=overlay.txt:expansion=none:fontcolor=white:"
            "fontsize=h/28:box=1:boxcolor=black@0.6:boxborderw=5:x=12:y=h-th-12")


def _cpu_batch_model(model, frames: torch.Tensor):
    # Preserve the native predictor batch shape. Splitting multiple anchors
    # changes floating-point rounding, even with the same propagation stride.
    if (getattr(model, "_vwt_native_repeat", False) is True and model.step_size == 4
            and len(frames) <= 4 and frames.shape[-2] * frames.shape[-1] >= 720 * 1280):
        return CachedRepeatEmbedder.for_native_group(model)
    return model


def _encode_pixels(marked: torch.Tensor, model: object) -> torch.Tensor:
    # Only the cache guarantees fresh, clamped storage even with a custom blender.
    if type(model) is not CachedRepeatEmbedder:
        marked = marked.clamp(0, 1)
    return marked.mul_(255).round_().to(torch.uint8)


def _rgb_buffer(encoded: torch.Tensor) -> memoryview:
    """Keep the contiguous RGB storage alive through the blocking pipe write."""
    rgb = encoded.permute(0, 2, 3, 1).contiguous().numpy()
    return memoryview(rgb).cast("B")


def embed_video(
    source: Path, output: Path, identifier: bytes, checkpoint: Path, *,
    ffmpeg: str, ffprobe: str, visible_text: str | None = None, font_file: Path | None = None,
) -> None:
    embed_video_with_model(source, output, identifier, load_model(checkpoint), ffmpeg=ffmpeg,
                           ffprobe=ffprobe, visible_text=visible_text, font_file=font_file)


def embed_video_with_model(
    source: Path, output: Path, identifier: bytes, model: torch.jit.ScriptModule, *,
    ffmpeg: str, ffprobe: str, visible_text: str | None = None, font_file: Path | None = None,
    probe_timeout_seconds: int = 30, use_cuda: bool = False,
    experimental_payload64: bool = False,
    ffmpeg_threads: int = 0, ffmpeg_filter_threads: int = 0,
    preserve_timestamps: bool = False,
) -> None:
    source, output = source.resolve(strict=True), output.absolute()
    if not source.is_file():
        raise ValueError("The input must be a video file.")
    if output.suffix.lower() != ".mp4":
        raise ValueError("The output filename must end in .mp4.")
    if os.path.lexists(output):
        raise FileExistsError(f"Output already exists: {output}")

    video = probe_video(source, ffprobe, timeout_seconds=probe_timeout_seconds)
    if video.codec not in {"h264", "hevc"}:
        raise ValueError("The primary video stream must use H.264 or H.265.")
    timeline = probe_timeline(source, ffprobe, timeout_seconds=probe_timeout_seconds) if preserve_timestamps else None
    expected_frames = len(timeline.timestamps) if timeline is not None else None
    model.blender.scaling_w = LEGACY_PROFILE.embedding_strength
    payload = encode_payload64(identifier) if experimental_payload64 else checked_word(identifier) * COPIES
    message = torch.tensor([[int(bit) for byte in payload for bit in f"{byte:08b}"]], dtype=torch.float32)
    with TemporaryDirectory(prefix=".vwt-", dir=output.parent) as staging:
        directory = Path(staging)
        staged_output = directory / "export.mp4"
        overlay = visible_filter(directory, visible_text, font_file)
        filters = [] if timeline is not None else [f"fps=fps={video.fps}:start_time=0"]
        filters.append(f"scale={video.width}:{video.height}")
        if overlay:
            filters.append(overlay)
        decoder = frame_decoder(ffmpeg, source, filters, threads=ffmpeg_threads, filter_threads=ffmpeg_filter_threads)
        encoder = video_encoder(ffmpeg, source, staged_output, video,
                                threads=ffmpeg_threads, filter_threads=ffmpeg_filter_threads, timeline=timeline)
        produced = 0
        with (
            ffmpeg_process(decoder, directory, decode=True) as reader,
            ffmpeg_process(encoder, directory, decode=False) as writer,
            torch.inference_mode(),
        ):
            assert reader.stdout is not None and writer.stdin is not None
            for frames in frame_batches(reader.stdout, video, model.chunk_size, alignment=model.step_size):
                produced += len(frames)
                if expected_frames is not None and produced > expected_frames:
                    raise ValueError("Decoded video has more frames than its timestamp table.")
                batch_model = model if use_cuda else _cpu_batch_model(model, frames)
                if use_cuda:
                    marked = embed_on_cuda(model, frames, message)
                else:
                    marked = batch_model.embed(frames, message, True)
                # Release large batches before converting pixels or reading the next batch.
                del frames
                encoded = _encode_pixels(marked, batch_model)
                del marked
                writer.stdin.write(_rgb_buffer(encoded))
                del encoded
                report_batch(produced, expected_frames or (
                    max(1, round(video.duration_seconds * video.fps)) if video.duration_seconds else None))
            writer.stdin.close()
            if not produced:
                raise ValueError("The input produced no video frames.")
            if expected_frames is not None and produced != expected_frames:
                raise ValueError("Decoded video has fewer frames than its timestamp table.")

        if timeline is not None:
            encoded_timeline = probe_timeline(staged_output, ffprobe, timeout_seconds=probe_timeout_seconds)
            if encoded_timeline != timeline:
                raise ValueError("The encoded video did not preserve the recording's timestamps.")
        # Publish without replacing an existing path, including a concurrent export.
        if os.name == "nt":
            staged_output.rename(output)
        else:
            os.link(staged_output, output)
