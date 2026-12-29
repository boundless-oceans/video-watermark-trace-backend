import io
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    import torch
except ImportError:
    torch = None


@unittest.skipIf(torch is None, 'optional Torch dependency unavailable')
class ResearchExtractTests(unittest.TestCase):
    def test_pinned_detector_gets_the_same_antialiased_pixels(self):
        from vwt_watermark.videoseal import detect_batch

        frames = torch.arange(2 * 9 * 13 * 3).reshape(2, 9, 13, 3).permute(0, 3, 1, 2).float()
        model = SimpleNamespace(_vwt_detection_size=4, chunk_size=2, detect=lambda x, video: (x, video))
        pixels, video = detect_batch(model, frames)
        expected = torch.nn.functional.interpolate(
            frames, (4, 4), mode="bilinear", align_corners=False, antialias=True,
        )
        self.assertTrue(video)
        self.assertTrue(torch.equal(pixels, expected))
        self.assertIs(detect_batch(model, pixels)[0], pixels)
        model.chunk_size = 1
        self.assertIs(detect_batch(model, frames)[0], frames)
        del model._vwt_detection_size
        model.chunk_size = 2
        self.assertIs(detect_batch(model, frames)[0], frames)

    def window(self, error=False):
        from vwt_watermark.payload import checked_word
        values=[1. if byte&(1<<bit) else -1. for byte in checked_word(b'abcd')*4 for bit in range(7,-1,-1)]
        if error:
            for i in range(4):values[i*64+58]*=-.01
        return torch.tensor([values]*2)

    def execute(self, windows, research=True, fail=False, **options):
        from vwt_watermark import extract
        from vwt_watermark.media import VideoInfo
        from fractions import Fraction
        state={'closed':False,'calls':0}
        @contextmanager
        def process(*a,**k):
            try:yield SimpleNamespace(stdout=io.BytesIO())
            finally:state['closed']=True
        def detect(batch, video):
            state['calls']+=1
            return torch.zeros((len(batch),257,1))
        def window_stream(batches,size):
            list(batches)
            yield from windows
        with TemporaryDirectory() as directory:
            source=Path(directory)/'input.mp4';source.write_bytes(b'original')
            with patch.object(extract,'ffmpeg_process',process), \
                 patch.object(extract,'frame_batches',return_value=iter([torch.zeros((2,3,1,1))])), \
                 patch.object(extract,'detection_windows',side_effect=window_stream), \
                 patch.object(extract,'recover_legacy_scores',side_effect=RuntimeError('recovery failed')) if fail else nullcontext():
                fn=extract.extract_video_research_with_model if research else extract.extract_video_with_model
                try:
                    result=fn(source,SimpleNamespace(chunk_size=4,detect=detect),ffmpeg='ffmpeg',ffprobe='ffprobe',
                              video=VideoInfo('h264',2,2,Fraction(25),Fraction(1),(),2.), **options)
                finally:
                    self.assertEqual(source.read_bytes(),b'original')
                    self.assertTrue(state['closed'])
        self.assertEqual(state['calls'],1)
        return result

    def test_short_windows_match_offline_scan_across_batches_and_tail(self):
        from vwt_watermark import extract
        for length in range(1, 26):
            with self.subTest(length=length):
                scores = self.window().repeat(13, 1)[:length]
                chunks = scores.split(3)
                expected = [(i, i + 3) for i in range(0, length - 3, 2)]
                expected.extend((i, min(i + 7, length - 1)) for i in range(0, length - 4, 4))
                ids = {}
                clock = extract.WindowClock(Path("unused"))
                forwarded = list(extract._observe_short_windows(iter(chunks), ids, clock))
                self.assertTrue(torch.equal(torch.cat(forwarded), scores))
                self.assertCountEqual(clock.hits, [(i, j, b'abcd'.hex(), 'short') for i, j in expected])
                self.assertEqual(list(ids), [b'abcd'.hex()] if expected else [])

    def test_four_samples_find_insert_missed_by_eight_without_repeating_hits(self):
        from vwt_watermark import extract
        from vwt_watermark.payload import checked_word
        main = self.window().repeat(4, 1) * 3
        bits = [1. if byte & (1 << bit) else -1. for byte in checked_word(b'efgh') * 4
                for bit in range(7, -1, -1)]
        scores = torch.cat([main, torch.tensor([bits] * 4), main])
        for size in (8, 16):
            for window in extract.detection_windows(iter([scores]), size):
                self.assertEqual(extract.read_window(window)[0], b'abcd'.hex())
        for chunk in (1, 3, 8, 20):
            clock = extract.WindowClock(Path("unused"))
            ids = {}
            list(extract._observe_short_windows(iter(scores.split(chunk)), ids, clock))
            self.assertEqual(list(ids), [b'abcd'.hex(), b'efgh'.hex()])
            self.assertEqual([hit for hit in clock.hits if hit[2] == b'efgh'.hex()],
                             [(8, 11, b'efgh'.hex(), 'short')])

    def test_multi_window_uses_one_detection_pass_and_preserves_original(self):
        from vwt_watermark.engine import VideoSealEngine
        from vwt_watermark import extract
        from vwt_watermark.payload import checked_word
        a = self.window().repeat(4, 1) * 3
        bits = [1. if byte & (1 << bit) else -1. for byte in checked_word(b'efgh') * 4
                for bit in range(7, -1, -1)]
        scores = torch.cat([a, torch.tensor([bits] * 8), a])
        calls = []

        def detect(batch, video):
            calls.append(len(batch))
            return torch.cat([torch.zeros(len(batch), 1), batch], dim=1)

        engine = VideoSealEngine(SimpleNamespace(chunk_size=5, detect=detect))
        with (patch.object(extract, 'probe_video', return_value=SimpleNamespace(width=2,height=2,fps=25)),
              patch.object(extract, 'ffmpeg_process', return_value=nullcontext(SimpleNamespace(stdout=io.BytesIO()))),
              patch.object(extract, 'frame_batches', return_value=iter(scores.split(5)))):
            result = engine.extract_multi_window(Path(__file__), ffmpeg='ffmpeg', ffprobe='ffprobe')
        self.assertEqual(calls, [5, 5, 5, 5, 4])
        self.assertEqual([m['trace_id'] for m in result['original_result']['matches']], [b'abcd'.hex()])
        self.assertEqual(result['additional_trace_ids'], [b'efgh'.hex()])

    def test_window_clock_handles_irregular_samples_and_rejects_broken_timing(self):
        from vwt_watermark.extract import WindowClock
        with TemporaryDirectory() as folder:
            clock = WindowClock(Path(folder) / 'pts')
            clock.count = 3
            clock.hits = [(1, 2, 'abcd', 'short'), (0, 2, 'efgh', 'regular')]
            clock.path.write_text('0 0\n1 160000\n2 410600\n')
            self.assertEqual(clock.resolve(), [
                dict(trace_id='efgh', window='regular', first_sample_ms=0, last_sample_ms=411),
                dict(trace_id='abcd', window='short', first_sample_ms=160, last_sample_ms=411),
            ])
            for invalid in ('0 0\n1 100', '0 0\n2 100\n3 200', '0 0\n1 100\n2 100', '0 N/A'):
                clock.path.write_text(invalid)
                with self.assertRaises(ValueError):
                    clock.resolve()

    def test_original_and_recovered_evidence_stay_separate(self):
        windows=[self.window(),self.window(error=True)]
        baseline=self.execute(windows,research=False)
        result=self.execute(windows)
        self.assertEqual(result['original_result'],baseline)
        self.assertEqual(baseline,{'decode_status':'candidate_found','matches':[{'trace_id':b'abcd'.hex(),'start_ms':None,'end_ms':None}]})
        self.assertEqual(result['searched_windows'],1)
        self.assertEqual(result['recovery_attempts'],697)
        self.assertEqual([w['recovery_status'] for w in result['windows']],['not_needed','searched'])
        self.assertEqual(result['recovered_matches'][0]['trace_id'],b'abcd'.hex())
        self.assertEqual(result['recovered_matches'][0]['window_index'],1)

    def test_clear_negative_not_searched_and_default_never_recovers(self):
        from vwt_watermark import extract
        # Half positive, half negative copies give agreement .5, below review threshold.
        window=torch.tensor([[1.]*128+[-1.]*128])
        with patch.object(extract,'recover_legacy_scores',side_effect=AssertionError('must not search')):
            result=self.execute([window])
            baseline=self.execute([self.window(error=True)],research=False)
        self.assertEqual(result['original_result']['decode_status'],'not_detected')
        self.assertEqual(result['windows'][0]['recovery_status'],'not_eligible')
        self.assertEqual(result['recovery_attempts'],0)
        self.assertEqual(baseline['decode_status'],'inconclusive')

    def test_short_recovery_shares_budget_across_sizes_and_is_batch_independent(self):
        from vwt_watermark import extract
        from vwt_watermark.engine import VideoSealEngine
        scores = torch.cat([self.window(error=True).repeat(28, 1), self.window().repeat(8, 1)])

        def run(chunk):
            def detect(batch, video):
                return torch.cat([torch.zeros(len(batch), 1), batch], dim=1)

            engine = VideoSealEngine(SimpleNamespace(chunk_size=chunk, detect=detect))
            with (patch.object(extract, 'ffmpeg_process', return_value=nullcontext(SimpleNamespace(stdout=io.BytesIO()))),
                  patch.object(extract, 'frame_batches', return_value=iter(scores.split(chunk)))):
                return engine.extract_research(Path(__file__), ffmpeg='ffmpeg', ffprobe='ffprobe',
                                               video=SimpleNamespace(width=2, height=2, fps=25), short_recovery=True)

        result = run(5)
        self.assertEqual(result, run(64))
        self.assertEqual(result['schema_version'], 2)
        self.assertEqual(result['searched_windows'], 32)
        self.assertEqual(result['recovery_attempts'], 32 * 697)
        self.assertTrue(result['budget_exhausted'])
        windows = result['windows']
        self.assertEqual({w['window_size'] for w in windows if w['recovery_status'] == 'searched'}, {4, 8, 16})
        self.assertTrue(any(w['recovery_status'] == 'budget_skipped' for w in windows))
        self.assertEqual(windows[0]['first_sample_index'], 0)
        self.assertEqual(windows[0]['window_size'], 4)
        self.assertEqual(result['recovered_matches'][0]['window_index'], 0)
        self.assertEqual(result['original_result']['matches'][0]['trace_id'], b'abcd'.hex())

    def test_budget_preserves_original_decisions_and_skips_extra_windows(self):
        result=self.execute([self.window(error=True)]*33)
        self.assertEqual(result['total_windows'],33)
        self.assertEqual(result['searched_windows'],32)
        self.assertEqual(result['recovery_attempts'],32*697)
        self.assertTrue(result['budget_exhausted'])
        self.assertEqual(result['windows'][-1]['recovery_status'],'budget_skipped')
        self.assertEqual(result['original_result'],{'decode_status':'inconclusive','matches':[]})

    def test_relaxed_gate_recovers_at_75_without_changing_original_result(self):
        window = self.window(error=True)
        window[:, :32] *= -0.01
        window[:, 64:96] *= -0.01
        default = self.execute([window])
        relaxed = self.execute([window], recovery_agreement_percent=75)
        self.assertEqual(default['windows'][0]['recovery_status'], 'not_eligible')
        self.assertEqual(relaxed['original_result'], default['original_result'])
        self.assertFalse(relaxed['windows'][0]['original_review'])
        self.assertEqual(relaxed['recovery_agreement_percent'], 75)
        self.assertEqual(relaxed['recovery_attempts'], 697)
        self.assertEqual(relaxed['recovered_matches'][0]['trace_id'], b'abcd'.hex())

    def test_recovery_failure_closes_decoder_and_empty_input_is_error(self):
        with self.assertRaisesRegex(RuntimeError,'recovery failed'):self.execute([self.window(error=True)],fail=True)
        with self.assertRaisesRegex(ValueError,'no video frames'):self.execute([])

    def test_engine_rejects_payload64_before_media_access(self):
        from vwt_watermark.engine import VideoSealEngine
        with self.assertRaises(ValueError):
            VideoSealEngine(object(),experimental_payload64=True).extract_research(Path('missing'),ffmpeg='ffmpeg',ffprobe='ffprobe')

    def test_multiple_recovered_candidates_are_not_collapsed(self):
        from vwt_watermark import extract
        candidates=[{'trace_id':'01020304','flipped_positions':[0]},
                    {'trace_id':'05060708','flipped_positions':[1]}]
        with patch.object(extract,'recover_legacy_scores',return_value={'attempts':697,'candidates':candidates}):
            result=self.execute([self.window(error=True)])
        self.assertEqual(result['windows'][0]['candidates'],candidates)
        self.assertEqual([c['trace_id'] for c in result['recovered_matches']],['01020304','05060708'])
        self.assertEqual(result['original_result']['matches'],[])

    def test_engine_passes_options_and_uses_cpu_model(self):
        from vwt_watermark.engine import VideoSealEngine
        from vwt_watermark import extract
        cpu=object();engine=VideoSealEngine(cpu,object(),ffmpeg_threads=4,ffmpeg_filter_threads=1)
        with patch.object(extract,'extract_video_research_with_model',return_value={'fixture':True}) as call:
            self.assertEqual(engine.extract_research(Path('input'),ffmpeg='ffmpeg',ffprobe='ffprobe',time_span=(0.,2.)),{'fixture':True})
        self.assertIs(call.call_args.args[1],cpu)
        self.assertEqual(call.call_args.kwargs['ffmpeg_threads'],4)
        self.assertEqual(call.call_args.kwargs['ffmpeg_filter_threads'],1)
        self.assertEqual(call.call_args.kwargs['time_span'],(0.,2.))
