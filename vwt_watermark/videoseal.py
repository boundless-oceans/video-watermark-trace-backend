"""Load the tested VideoSeal model and convert frame batches to tensors."""

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

import torch

from .media import VideoInfo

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
