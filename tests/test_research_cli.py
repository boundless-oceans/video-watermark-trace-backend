import io
import json
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vwt_watermark import cli
from vwt_watermark.result import review_intervals


def fixture():
    return dict(schema_version=1,research_only=True,recovery_method='research-method',recovery_agreement_percent=80,
        original_result={'decode_status':'inconclusive','matches':[]},
        recovered_matches=[{'trace_id':v,'window_index':i,'flipped_positions':[i],
                            'recovery_method':'research-method'} for i,v in enumerate(('01020304','05060708'))],
        windows=[],total_windows=33,searched_windows=32,recovery_attempts=22304,
        max_search_windows=32,max_attempts_per_window=697,budget_exhausted=True)


class ResearchCliTests(unittest.TestCase):
    def call(self, args, engine, entry=None):
        out,err=io.StringIO(),io.StringIO()
        with patch.object(cli,'command_engine',return_value=engine), \
             patch.object(cli,'media_tools',return_value=('ffmpeg','ffprobe')), \
             patch.object(sys,'argv',['vwt-extract','input.mp4','--model','model.jit',*args]), \
             redirect_stdout(out),redirect_stderr(err):
            code=(entry or cli.extract_main)()
        return code,out.getvalue(),err.getvalue()

    def test_opt_in_json_preserves_full_research_result_and_uses_only_research(self):
        engine=SimpleNamespace(extract=Mock(),extract_research=Mock(return_value=fixture()))
        code,out,err=self.call(['--experimental-soft-recovery','--json'],engine)
        self.assertEqual(code,0)
        self.assertEqual(json.loads(out),fixture())
        self.assertIn('experimental',err.lower())
        engine.extract.assert_not_called()
        engine.extract_research.assert_called_once()

    def test_text_distinguishes_sources_all_candidates_and_budget(self):
        data=fixture();data['original_result']={'decode_status':'candidate_found','matches':[{'trace_id':'11111111','start_ms':None,'end_ms':None}]}
        code,out,_=self.call(['--experimental-soft-recovery'],SimpleNamespace(extract_research=Mock(return_value=data)))
        self.assertEqual(code,0)
        for expected in ('research_only','original: 11111111','recovered: 01020304','recovered: 05060708','budget_exhausted=True'):
            self.assertIn(expected,out)

    def test_default_output_and_successful_empty_research(self):
        original={'decode_status':'not_detected','matches':[]}
        engine=SimpleNamespace(extract=Mock(return_value=original),extract_research=Mock())
        code,out,err=self.call(['--json'],engine)
        self.assertEqual((code,json.loads(out),err),(0,original,''))
        engine.extract_research.assert_not_called()
        data=fixture();data['recovered_matches']=[];data['original_result']=original
        self.assertEqual(self.call(['--experimental-soft-recovery','--json'],SimpleNamespace(extract_research=Mock(return_value=data)))[0],0)

    def test_conflicts_and_embed_rejection_happen_before_media_or_model(self):
        for entry,args in ((cli.extract_main,['--experimental-soft-recovery','--experimental-payload64']),
                           (cli.main,['--experimental-soft-recovery','--output','out.mp4','--trace-id','01020304'])):
            with self.subTest(entry=entry.__name__), patch.object(cli,'media_tools') as media, \
                 patch.object(cli,'command_engine') as load:
                with patch.object(sys,'argv',['command','input.mp4','--model','model.jit',*args]),redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:entry()
                self.assertEqual(error.exception.code,2)
                media.assert_not_called();load.assert_not_called()

    def test_multi_window_separates_candidates_and_rejects_other_experiments(self):
        data = dict(research_only=True, original_result=fixture()['original_result'],
                    additional_trace_ids=['01020304'])
        engine = SimpleNamespace(extract_multi_window=Mock(return_value=data), extract=Mock())
        option = '--experimental-multi-window'
        code, out, err = self.call([option, '--json'], engine)
        self.assertEqual((code, json.loads(out)), (0, data))
        self.assertIn('manual review', err)
        self.assertIn('additional (short window): 01020304', self.call([option], engine)[1])
        engine.extract.assert_not_called()
        for other in ('--experimental-soft-recovery', '--experimental-payload64'):
            with self.assertRaises(SystemExit) as error:
                self.call([option, other], engine)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(engine.extract_multi_window.call_count, 2)

    def test_review_intervals_keep_gaps_and_overlapping_ids_separate(self):
        def hit(identifier, first, last, window='short'):
            return dict(trace_id=identifier, first_sample_ms=first, last_sample_ms=last, window=window)

        hits = [hit('a', 0, 1000, 'regular'), hit('b', 200, 600), hit('a', 300, 500),
                hit('a', 900, 1500), hit('a', 1500, 1900), hit('a', 1901, 1901)]
        original = [h.copy() for h in hits]
        self.assertEqual(review_intervals(hits), [
            dict(trace_id='a', first_sample_ms=0, last_sample_ms=1900, regular_hits=1, short_hits=3),
            dict(trace_id='b', first_sample_ms=200, last_sample_ms=600, regular_hits=0, short_hits=1),
            dict(trace_id='a', first_sample_ms=1901, last_sample_ms=1901, regular_hits=0, short_hits=1),
        ])
        self.assertEqual(hits, original)
        self.assertEqual(review_intervals([]), [])

    def test_window_times_require_multi_window_and_label_samples(self):
        hit = dict(trace_id='01020304', window='short', first_sample_ms=160, last_sample_ms=1280)
        data = dict(research_only=True, original_result=fixture()['original_result'],
                    additional_trace_ids=['01020304'], window_hits=[hit], review_intervals=review_intervals([hit]))
        engine = SimpleNamespace(extract_multi_window=Mock(return_value=data))
        option = '--experimental-window-times'
        with self.assertRaises(SystemExit):
            self.call([option], engine)
        engine.extract_multi_window.assert_not_called()
        args = ['--experimental-multi-window', option]
        text = self.call(args, engine)[1]
        self.assertIn('short 01020304 samples: 160..1280 ms', text)
        self.assertIn('review 01020304: 160..1280 ms (regular=0, short=1)', text)
        self.assertTrue(engine.extract_multi_window.call_args.kwargs['window_times'])
        self.assertEqual(json.loads(self.call([*args, '--json'], engine)[1]), data)

    def test_research_error_has_no_partial_stdout(self):
        engine=SimpleNamespace(extract_research=Mock(side_effect=RuntimeError('failed research')))
        code,out,err=self.call(['--experimental-soft-recovery','--json'],engine)
        self.assertEqual((code,out),(1,''))
        self.assertIn('failed research',err)

    def test_short_recovery_requires_soft_recovery_and_default_gate(self):
        engine = SimpleNamespace(extract_research=Mock(return_value=fixture()))
        short = '--experimental-short-recovery'
        soft = '--experimental-soft-recovery'
        for args in ([short], [short, soft, '--experimental-recovery-agreement', '75'],
                     [short, soft, '--experimental-multi-window'], [short, soft, '--experimental-payload64']):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.call(args, engine)
            self.assertEqual(error.exception.code, 2)
        engine.extract_research.assert_not_called()
        code, _, _ = self.call([short, soft, '--json'], engine)
        self.assertEqual(code, 0)
        self.assertTrue(engine.extract_research.call_args.kwargs['short_recovery'])

    def test_experimental_agreement_option_requires_soft_recovery_and_passes_75(self):
        engine = SimpleNamespace(extract_research=Mock(return_value=fixture()))
        option = ['--experimental-recovery-agreement', '75']
        code, _, _ = self.call(['--experimental-soft-recovery', *option, '--json'], engine)
        self.assertEqual(code, 0)
        self.assertEqual(engine.extract_research.call_args.kwargs['recovery_agreement_percent'], 75)
        for args in (option, ['--experimental-soft-recovery', '--experimental-recovery-agreement', '74']):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.call(args, engine)
            self.assertEqual(error.exception.code, 2)
