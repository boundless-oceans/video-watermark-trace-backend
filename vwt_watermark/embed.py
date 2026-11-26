"""Embed an experimental VideoSeal watermark into an MP4 export."""

import hashlib
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import torch

from .media import ffmpeg_process, frame_decoder, probe_video, video_encoder

MODEL_SHA256 = "5c7a4581c36fc6090aafdcfb3999123bae5172a4847f22e2da4e7fd1a39d1e1b"


def load_model(path: Path) -> torch.jit.ScriptModule:
    with path.open("rb") as checkpoint:
        digest = hashlib.sha256()
        while block := checkpoint.read(1024 * 1024):
            digest.update(block)
        if digest.hexdigest() != MODEL_SHA256:
            raise ValueError("Expected the official VideoSeal y_256b_img.jit checkpoint.")
        checkpoint.seek(0)
        return torch.jit.load(checkpoint, map_location="cpu").eval()


def message_bits(identifier: bytes) -> torch.Tensor:
    if len(identifier) != 4:
        raise ValueError("The experimental trace identifier must be 4 bytes.")
    # The checksum detects accidental decode errors. It does not authenticate an export.
    checksum = hashlib.blake2s(identifier, digest_size=4).digest()
    payload = (identifier + checksum) * 4
    return torch.tensor([[int(bit) for byte in payload for bit in f"{byte:08b}"]], dtype=torch.float32)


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
    (directory / "overlay.txt").write_text(text, encoding="utf-8")
    return (f"drawtext={font}:textfile=overlay.txt:expansion=none:fontcolor=white:"
            "fontsize=h/28:box=1:boxcolor=black@0.6:boxborderw=5:x=12:y=h-th-12")


def embed_video(
    source: Path, output: Path, identifier: bytes, checkpoint: Path, *,
    ffmpeg: str, ffprobe: str, visible_text: str | None = None, font_file: Path | None = None,
) -> None:
    source, output = source.resolve(strict=True), output.absolute()
    if not source.is_file():
        raise ValueError("The input must be a video file.")
    if output.suffix.lower() != ".mp4":
        raise ValueError("The output filename must end in .mp4.")
    if os.path.lexists(output):
        raise FileExistsError(f"Output already exists: {output}")

    video = probe_video(source, ffprobe)
    model = load_model(checkpoint)
    model.blender.scaling_w = 0.4
    message = message_bits(identifier)
    # Reuse up to 16 frames in memory. Keep batch boundaries at multiples of the model's repeat step.
    step = model.step_size
    batch_frames = max(step, min(model.chunk_size, (24 * 1024**2 // video.frame_bytes // step) * step))
    with TemporaryDirectory(prefix=".vwt-", dir=output.parent) as staging:
        directory = Path(staging)
        staged_output = directory / "export.mp4"
        overlay = visible_filter(directory, visible_text, font_file)
        decoder = frame_decoder(ffmpeg, source, video, overlay)
        encoder = video_encoder(ffmpeg, source, staged_output, video)
        produced = False
        with (
            ffmpeg_process(decoder, directory, decode=True) as reader,
            ffmpeg_process(encoder, directory, decode=False) as writer,
            torch.inference_mode(),
        ):
            assert reader.stdout is not None and writer.stdin is not None
            while data := reader.stdout.read(video.frame_bytes * batch_frames):
                if len(data) % video.frame_bytes:
                    raise RuntimeError("FFmpeg returned an incomplete video frame.")
                pixels = torch.frombuffer(bytearray(data), dtype=torch.uint8)
                frames = pixels.reshape(-1, video.height, video.width, 3).permute(0, 3, 1, 2)
                marked = model.embed(frames.float().div_(255), message, True)
                encoded = marked.clamp(0, 1).mul_(255).round_().to(torch.uint8)
                writer.stdin.write(encoded.permute(0, 2, 3, 1).contiguous().numpy().tobytes())
                produced = True
            writer.stdin.close()
            if not produced:
                raise ValueError("The input produced no video frames.")

        # Publish without replacing an existing path, including a concurrent export.
        if os.name == "nt":
            staged_output.rename(output)
        else:
            os.link(staged_output, output)
