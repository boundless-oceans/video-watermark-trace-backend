"""Immutable identifiers for formats already used by exported videos."""

import hashlib
from dataclasses import dataclass, replace
from typing import BinaryIO


@dataclass(frozen=True)
class WatermarkProfile:
    profile_id: str
    algorithm: str
    payload_version: str
    model_sha256: str
    embedding_strength: float


# Never repoint this identifier to a different model, payload or embedding profile.
LEGACY_PROFILE = WatermarkProfile(
    profile_id="videoseal-repeat32-v1",
    algorithm="videoseal",
    payload_version="repeat32-check32-x4-v1",
    model_sha256="5c7a4581c36fc6090aafdcfb3999123bae5172a4847f22e2da4e7fd1a39d1e1b",
    embedding_strength=0.4,
)
CURRENT_PROFILE_ID = LEGACY_PROFILE.profile_id


def verify_checkpoint(checkpoint: BinaryIO) -> None:
    """Check the open file and rewind it for loading from the same handle."""
    digest = hashlib.sha256()
    while block := checkpoint.read(1024 * 1024):
        digest.update(block)
    if digest.hexdigest() != LEGACY_PROFILE.model_sha256:
        raise ValueError("Expected the official VideoSeal y_256b_img.jit checkpoint.")
    checkpoint.seek(0)


# CLI opt-in only. The API's current profile remains the legacy format.
EXPERIMENTAL64_PROFILE = WatermarkProfile(
    profile_id="videoseal-repeat64-experimental-v1",
    algorithm=LEGACY_PROFILE.algorithm,
    payload_version="repeat64-check64-x2-v1",
    model_sha256=LEGACY_PROFILE.model_sha256,
    embedding_strength=LEGACY_PROFILE.embedding_strength,
)

# Different propagation settings have different identities; payload decoding is shared.
EXPERIMENTAL_CPU_CACHE_PROFILE = replace(
    LEGACY_PROFILE, profile_id="videoseal-repeat32-cpu-cache-experimental-v1",
)
EXPERIMENTAL64_CPU_CACHE_PROFILE = replace(
    EXPERIMENTAL64_PROFILE, profile_id="videoseal-repeat64-cpu-cache-experimental-v1",
)
