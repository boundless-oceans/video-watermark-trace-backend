import unittest

from vwt_watermark.payload import checked_word, decode_checked_word


class PayloadTests(unittest.TestCase):
    def test_existing_format_round_trips(self):
        identifier = bytes.fromhex("31f4e1bf")
        word = bytes.fromhex("31f4e1bf77859539")
        self.assertEqual(checked_word(identifier), word)
        self.assertEqual(decode_checked_word(word), identifier)

    def test_corrupted_and_incomplete_words_are_rejected(self):
        word = checked_word(bytes.fromhex("3b83de6b"))
        bad_checksum = word[:-1] + bytes([word[-1] ^ 1])
        self.assertIsNone(decode_checked_word(bad_checksum))
        self.assertIsNone(decode_checked_word(word[:-1]))
