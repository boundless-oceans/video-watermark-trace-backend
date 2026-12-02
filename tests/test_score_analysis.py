import copy
import json
import math
import unittest

from scripts.score_analysis import analyze_window_scores


class ScoreAnalysisTests(unittest.TestCase):
    def test_expected_packet_uses_most_significant_bit_first(self):
        packet=(b'\x80\x01'+bytes(6))*4
        row=[-1.]*256
        for i in range(4):
            row[i*64]=1.
            row[i*64+15]=1.
        self.assertEqual(analyze_window_scores([row],packet)['errors']['raw_bit_errors'],0)
        for i in range(4):row[i*64+15]=-1.
        errors=analyze_window_scores([row],packet)['errors']
        self.assertEqual(errors['raw_error_positions'],[15,79,143,207])
        self.assertEqual(errors['voted_error_positions'],[15])

    def test_zero_errors_and_no_expected_packet(self):
        scores = [[-1.]*256, [-3.]*256]
        before = copy.deepcopy(scores)
        result = analyze_window_scores(scores, bytes(32))
        self.assertEqual(result['sample_count'], 2)
        self.assertEqual(result['averaged_scores'], [-2.]*256)
        self.assertEqual(result['repeat_agreement'], 1.)
        self.assertEqual(result['errors']['raw_bit_errors'], 0)
        self.assertEqual(result['errors']['voted_bit_errors'], 0)
        self.assertEqual(result['errors']['raw_error_bursts'], [])
        self.assertIsNone(analyze_window_scores(scores)['errors'])
        self.assertEqual(scores, before)
        json.dumps(result, allow_nan=False)
        self.assertNotIn('trace_id', result)

    def test_repetition_cancels_one_copy_error_but_not_all_copy_errors(self):
        scores = [[-1.]*256]
        scores[0][0] = 1.
        result = analyze_window_scores(scores, bytes(32))
        self.assertEqual(result['errors']['raw_bit_errors'], 1)
        self.assertEqual(result['errors']['per_copy_bit_errors'], [1,0,0,0])
        self.assertEqual(result['errors']['voted_bit_errors'], 0)
        self.assertEqual(result['repeat_agreement'], 255/256)
        for copy_index in range(4):
            for bit in (0,1,32): scores[0][copy_index*64+bit] = 1.
        errors = analyze_window_scores(scores, bytes(32))['errors']
        self.assertEqual(errors['voted_error_positions'], [0,1,32])
        self.assertEqual(errors['identifier_bit_errors'], 2)
        self.assertEqual(errors['checksum_bit_errors'], 1)
        self.assertEqual(errors['raw_error_byte_positions'], [0,4,8,12,16,20,24,28])
        self.assertEqual(errors['voted_error_bursts'], [{'start':0,'length':2},{'start':32,'length':1}])

    def test_ties_are_zero_and_expected_packet_does_not_change_statistics(self):
        scores = [[1.]*256, [-1.]*256]
        zeros = analyze_window_scores(scores, bytes(32))
        ones = analyze_window_scores(scores, b'\xff'*32)
        self.assertEqual(zeros['voted_scores'], [0.]*64)
        self.assertEqual(zeros['errors']['voted_bit_errors'], 0)
        self.assertEqual(ones['errors']['voted_bit_errors'], 64)
        self.assertEqual(zeros['averaged_scores'], ones['averaged_scores'])
        self.assertEqual(zeros['repeat_agreement'], ones['repeat_agreement'])
        checksum_only = [[-1.]*256]
        for i in range(4):checksum_only[0][i*64+63]=1.
        errors=analyze_window_scores(checksum_only,bytes(32))['errors']
        self.assertEqual((errors['identifier_bit_errors'],errors['checksum_bit_errors']),(0,1))

    def test_invalid_inputs_and_large_finite_values(self):
        for scores in ([], [0.]*256, [[0.]*255], [[True]*256], [['1']*256],
                       [[float('nan')]*256], [[float('inf')]*256]):
            with self.subTest(scores=str(scores)[:35]), self.assertRaises(ValueError):
                analyze_window_scores(scores)
        for expected in (b'', b'0'*31, '0'*32, bytes(range(32))):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                analyze_window_scores([[0.]*256],expected)
        result=analyze_window_scores([[1e308]*256]*2)
        self.assertTrue(all(math.isfinite(v) for v in result['averaged_scores']))
        json.dumps(result,allow_nan=False)
