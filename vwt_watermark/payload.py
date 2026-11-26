"""Define the current experimental, repeat-coded VideoSeal payload."""

import hashlib

TRACE_BYTES = 4
CHECKSUM_BYTES = 4
COPIES = 4
WORD_BITS = (TRACE_BYTES + CHECKSUM_BYTES) * 8


def checked_word(identifier: bytes) -> bytes:
    if len(identifier) != TRACE_BYTES:
        raise ValueError("The experimental trace identifier must be 4 bytes.")
    # The checksum detects accidental decode errors. It does not authenticate an export.
    return identifier + hashlib.blake2s(identifier, digest_size=CHECKSUM_BYTES).digest()


def decode_checked_word(word: bytes) -> bytes | None:
    if len(word) != TRACE_BYTES + CHECKSUM_BYTES:
        return None
    identifier = word[:TRACE_BYTES]
    return identifier if checked_word(identifier) == word else None
