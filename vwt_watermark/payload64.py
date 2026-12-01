"""Experimental 64-bit codec; not selected by the default business pipeline."""

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass

from .payload import COPIES, WORD_BITS, decode_checked_word
from .profile import LEGACY_PROFILE, EXPERIMENTAL64_PROFILE

PAYLOAD64_VERSION = EXPERIMENTAL64_PROFILE.payload_version
_DOMAIN = b"VWT64/v1\x00"


@dataclass(frozen=True)
class DecodedPayload:
    payload_version: str
    identifier: bytes


def encode_payload64(identifier: bytes) -> bytes:
    """Encode 64 identity bits and 64 checksum bits twice, totalling 256 bits."""
    if len(identifier) != 8:
        raise ValueError("The experimental 64-bit identifier must be 8 bytes.")
    # Domain separation avoids reusing the legacy check rule; this is not authentication.
    checksum = hashlib.blake2s(_DOMAIN + identifier, digest_size=8).digest()
    return (identifier + checksum) * 2


def _vote_word(scores: Sequence[float], copies: int, word_bits: int) -> bytes:
    bits = [sum(scores[copy * word_bits + bit] / copies for copy in range(copies)) > 0
            for bit in range(word_bits)]
    word = 0
    for bit in bits:
        word = (word << 1) | bit
    return word.to_bytes(word_bits // 8, "big")


def decode_payload_candidates(scores: Sequence[float]) -> tuple[DecodedPayload, ...]:
    """Check both formats against one 256-score message; preserve every valid candidate.

    Callers aggregate frames before this boundary. Zero/tied scores vote zero.
    No expected identifier, database lookup or source video influences decoding.
    """
    if len(scores) != 256 or not all(math.isfinite(score) for score in scores):
        raise ValueError("Expected exactly 256 finite message scores.")
    matches = []
    legacy = decode_checked_word(_vote_word(scores, COPIES, WORD_BITS))
    if legacy is not None:
        matches.append(DecodedPayload(LEGACY_PROFILE.payload_version, legacy))

    word = _vote_word(scores, 2, 128)
    identifier = word[:8]
    if word == encode_payload64(identifier)[:16]:
        matches.append(DecodedPayload(PAYLOAD64_VERSION, identifier))
    return tuple(matches)
