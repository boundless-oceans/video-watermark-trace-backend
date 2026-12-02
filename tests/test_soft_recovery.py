import json
import unittest
from unittest.mock import patch

from vwt_watermark.recovery import recover_legacy_scores
from vwt_watermark.payload import checked_word


def scores_for(identifier=b'\x01\x02\x03\x04'):
    return [10. if byte & (1<<bit) else -10. for byte in checked_word(identifier) for bit in range(7,-1,-1)]


class SoftRecoveryTests(unittest.TestCase):
    def test_source_script_keeps_the_same_function(self):
        from scripts.soft_recovery import recover_legacy_scores as compatibility
        self.assertIs(compatibility,recover_legacy_scores)

    def test_valid_original_does_not_expand_search(self):
        scores=scores_for();before=scores[:]
        result=recover_legacy_scores(scores)
        self.assertEqual(result['attempts'],1)
        self.assertEqual(result['mode'],'original')
        self.assertEqual(result['candidates'],[{'trace_id':'01020304','flipped_positions':[]}])
        self.assertEqual(scores,before)
        json.dumps(result,allow_nan=False)

    def test_one_and_three_weak_errors_recover_with_fixed_budget(self):
        for positions in ((58,),(3,12,60)):
            scores=scores_for()
            for i in positions:scores[i]=-.01 if scores[i]>0 else .01
            before=scores[:];result=recover_legacy_scores(scores)
            self.assertEqual(result['attempts'],697)
            self.assertEqual(result['mode'],'bounded_search')
            self.assertEqual(result['candidates'],[{'trace_id':'01020304','flipped_positions':list(positions)}])
            self.assertEqual(scores,before)

    def test_outside_budget_is_not_corrected(self):
        for positions in ((0,1,2,3),(63,)):
            scores=scores_for()
            for i in positions:scores[i]=-.01 if scores[i]>0 else .01
            if positions==(63,):
                scores[63]=-20. if scores[63]<0 else 20.
                for i in range(16):scores[i]=.1 if scores[i]>0 else -.1
            result=recover_legacy_scores(scores)
            self.assertEqual(result['attempts'],697)
            self.assertFalse(result['candidates'])

    def test_all_valid_hypotheses_are_retained_and_ties_are_stable(self):
        calls=[]
        def validate(word):
            calls.append(word)
            return b'abcd' if len(calls)==2 else b'efgh' if len(calls)==3 else None
        with patch('vwt_watermark.recovery.decode_checked_word',side_effect=validate):
            result=recover_legacy_scores([0.]*64)
        self.assertEqual(len(calls),697)
        self.assertEqual(len(set(calls)),697)
        self.assertEqual(calls[0],bytes(8))
        self.assertEqual(result['weak_positions'],list(range(16)))
        self.assertEqual(result['candidates'],[
            {'trace_id':b'abcd'.hex(),'flipped_positions':[0]},
            {'trace_id':b'efgh'.hex(),'flipped_positions':[1]}])

    def test_invalid_inputs_rejected_before_checksum(self):
        for scores in ([],[0.]*63,[0.]*65,[True]*64,['1']*64,[float('nan')]*64,[float('inf')]*64):
            with self.subTest(value=str(scores)[:25]), patch('vwt_watermark.recovery.decode_checked_word') as check:
                with self.assertRaises(ValueError):recover_legacy_scores(scores)
                check.assert_not_called()
