"""Immutable identifiers for formats already used by exported videos."""

from dataclasses import dataclass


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
