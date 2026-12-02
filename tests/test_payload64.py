"""Experimental 64-bit payloads must retain the legacy decoder as a candidate."""

import unittest

from vwt_watermark.payload64 import encode_payload64, decode_payload_candidates


def scores(payload):
    return [1.0 if byte & (1 << bit) else -1.0 for byte in payload for bit in range(7, -1, -1)]


class Payload64Tests(unittest.TestCase):
    def test_legacy_vector_and_a_damaged_copy_keep_the_original_identifier(self):
        payload = bytes.fromhex("31f4e1bf77859539") * 4
        for value in (payload, bytes(byte ^ 255 for byte in payload[:8]) + payload[8:]):
            with self.subTest(value=value.hex()):
                decoded = decode_payload_candidates(scores(value))
                self.assertEqual([(item.payload_version, item.identifier.hex()) for item in decoded],
                                 [("repeat32-check32-x4-v1", "31f4e1bf")])

    def test_new_encoding_matches_fixed_vector_and_reads_all_64_identifier_bits(self):
        identifier = bytes.fromhex("0123456789abcdef")
        encoded = encode_payload64(identifier)
        self.assertEqual(encoded.hex(), "0123456789abcdef3d426d8ff158899d" * 2)
        self.assertEqual(len(encoded), 32)
        decoded = decode_payload_candidates(scores(encoded))
        self.assertEqual([(item.payload_version, item.identifier.hex()) for item in decoded],
                         [("repeat64-check64-x2-v1", "0123456789abcdef")])

    def test_corrupted_repeated_checksum_and_unmarked_zero_scores_do_not_match(self):
        payload = bytearray(encode_payload64(bytes.fromhex("0123456789abcdef")))
        payload[15] ^= 1
        payload[31] ^= 1
        self.assertEqual(decode_payload_candidates(scores(payload)), ())
        self.assertEqual(decode_payload_candidates([0.0] * 256), ())

    def test_malformed_lengths_and_nonfinite_scores_are_rejected(self):
        for size in (0, 4, 7, 9, 16):
            with self.subTest(identifier_bytes=size), self.assertRaises(ValueError):
                encode_payload64(bytes(size))
        for value in ([0.0] * 255, [0.0] * 257, [float('nan')] * 256,
                      [float('inf')] * 256, [float('-inf')] * 256):
            with self.subTest(scores=len(value)), self.assertRaises(ValueError):
                decode_payload_candidates(value)
