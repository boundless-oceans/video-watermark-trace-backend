"""Load the tested VideoSeal model and convert frame batches to tensors."""

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

import torch

from .media import VideoInfo
from .payload import COPIES, WORD_BITS
from .profile import LEGACY_PROFILE

MODEL_SHA256 = LEGACY_PROFILE.model_sha256


class CudaEmbeddingError(RuntimeError):
    """A CUDA frame batch failed before it could be written to FFmpeg."""


def load_model(path: Path) -> torch.jit.ScriptModule:
    with path.open("rb") as checkpoint:
        digest = hashlib.sha256()
        while block := checkpoint.read(1024 * 1024):
            digest.update(block)
        if digest.hexdigest() != MODEL_SHA256:
            raise ValueError("Expected the official VideoSeal y_256b_img.jit checkpoint.")
        checkpoint.seek(0)
        model = torch.jit.load(checkpoint, map_location="cpu").eval()
        # Only the pinned checkpoint is known to implement a plain weighted sum.
        model.blender._vwt_linear_blend = True
        model._vwt_detection_size = model.img_size
        return model


def detect_batch(model: torch.jit.ScriptModule, frames: torch.Tensor) -> torch.Tensor:
    # The pinned detect_img clones its input before replacing it with this
    # resize. Give it the same pixels but only a small tensor to clone.
    size = getattr(model, "_vwt_detection_size", None)
    if (isinstance(size, int) and frames.shape[-2] * frames.shape[-1] > size * size
            and len(frames) <= model.chunk_size):
        frames = torch.nn.functional.interpolate(
            frames, (size, size), mode="bilinear", align_corners=False, antialias=True,
        )
    return model.detect(frames, True)


def embed_on_cuda(model: torch.jit.ScriptModule, frames: torch.Tensor, message: torch.Tensor) -> torch.Tensor:
    try:
        return model.embed(frames.to("cuda"), message.to("cuda"), True).cpu()
    except (RuntimeError, torch.jit.Error) as error:
        raise CudaEmbeddingError("CUDA watermark embedding failed.") from error


def load_cuda_embedding_model(path: Path) -> torch.jit.ScriptModule:
    model = load_model(path).to("cuda")
    with torch.inference_mode():
        frames = torch.zeros((model.step_size, 3, 256, 256))
        message = torch.zeros((1, COPIES * WORD_BITS))
        embed_on_cuda(model, frames, message)
    return model


def frame_batches(
    stream: BinaryIO, video: VideoInfo, chunk_size: int, *, alignment: int = 1,
) -> Iterator[torch.Tensor]:
    # Keep the RGB buffer within 24 MiB when the minimum aligned batch fits.
    budget = min(chunk_size, 24 * 1024**2 // video.frame_bytes)
    batch_size = max(alignment, budget // alignment * alignment)
    while data := stream.read(video.frame_bytes * batch_size):
        if len(data) % video.frame_bytes:
            raise RuntimeError("FFmpeg returned an incomplete video frame.")
        pixels = torch.frombuffer(bytearray(data), dtype=torch.uint8)
        frames = pixels.reshape(-1, video.height, video.width, 3).permute(0, 3, 1, 2)
        yield frames.float().div_(255)
