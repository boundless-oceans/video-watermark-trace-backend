import json
import io
from contextlib import nullcontext, redirect_stderr
from itertools import chain, repeat
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.compare_cpu_cache import compare, run_task, main, worker


class CompareTests(unittest.TestCase):
    def test_short_windows_use_matched_controls_and_never_upgrade_uncertain_reads(self):
        from unittest.mock import Mock

        for kind, regular, ids, expected in (
            ('negative', 'not_detected', [], 'no_candidate'),
            ('negative', 'not_detected', ['31f4e1bf'], 'unexpected_candidate'),
            ('embed', 'inconclusive', ['31f4e1bf'], 'inconclusive'),
            ('embed', 'candidate_found', ['12345678'], 'wrong_or_extra'),
        ):
            with self.subTest(kind=kind, ids=ids), TemporaryDirectory() as directory:
                root = Path(directory)
                matches = [{'trace_id': '31f4e1bf'}] if regular == 'candidate_found' else []
                read = Mock(return_value={'original_result': {'decode_status': regular, 'matches': matches},
                                          'additional_trace_ids': ids})
                engine = SimpleNamespace(profile_id='test', extract_multi_window=read,
                                         embed=lambda src, out, *a, **kw: out.write_bytes(b'video'))
                spec = dict(directory=directory, source='source', model='model', kind=kind, mode='default',
                            ffmpeg='ffmpeg', ffprobe='ffprobe', duration_seconds=3., timeout_seconds=10,
                            expected_frames=75, short_windows=True)
                with patch.dict(sys.modules, {'vwt_watermark.engine': SimpleNamespace(
                        load_videoseal_engine=lambda *a, **kw: engine)}), \
                     patch('scripts.compare_cpu_cache.command'), \
                     patch('scripts.compare_cpu_cache.count_frames', return_value=75):
                    worker(spec)
                checks = json.loads((root/'results.json').read_text())['checks']
                self.assertEqual([c.kwargs['time_span'] for c in read.call_args_list], [(0., 2.), (.5, 2.), (1., 2.)])
                self.assertEqual([c['status'] for c in checks], [expected]*3)
                self.assertEqual(checks[0]['additional_trace_ids'], ids)
                self.assertEqual(checks[0]['reading']['matches'], matches)

    def test_worker_and_timeout_recovery_preserve_inconclusive(self):
        engine = SimpleNamespace(profile_id='test', extract=lambda *a,**k: {'decode_status':'inconclusive','matches':[]})
        with TemporaryDirectory() as directory:
            root = Path(directory)
            spec = dict(directory=str(root),source='source',model='model',kind='negative',mode='default',
                        ffmpeg='ffmpeg',ffprobe='ffprobe',duration_seconds=2.,timeout_seconds=10)
            with patch.dict(sys.modules, {'vwt_watermark.engine':SimpleNamespace(load_videoseal_engine=lambda *a,**k:engine)}):
                worker(spec)
            result = json.loads((root/'results.json').read_text())
            self.assertEqual(result['checks'][0]['status'], 'inconclusive')
            from scripts.compare_cpu_cache import partial_transforms
            checks = [{'case':name,'status':'inconclusive'} for name in ('clip1','crf30','scale720')]
            (root/'transforms.json').write_text(json.dumps(checks))
            self.assertEqual(partial_transforms(root)['result']['checks'], checks)

    def test_failed_or_timed_child_preserves_incremental_transform_checks(self):
        checks = [{'case':'clip1','status':'correct'}, {'case':'crf30','status':'not_executed'},
                  {'case':'scale720','status':'not_executed'}]
        for timed in (False, True):
            with self.subTest(timed=timed), TemporaryDirectory() as directory:
                root = Path(directory)
                script = "from pathlib import Path; import time; Path('transforms.json').write_text("+repr(json.dumps(checks))+"); "
                script += 'time.sleep(10)' if timed else 'raise SystemExit(1)'
                # Let the child write evidence before waiting/returning the requested outcome.
                original_popen = subprocess.Popen
                def spawn(*args, **kwargs):
                    kwargs['cwd'] = root
                    process = original_popen(*args, **kwargs)
                    import time
                    deadline = time.monotonic()+5
                    while not (root/'transforms.json').is_file() and process.poll() is None and time.monotonic()<deadline:
                        time.sleep(.01)
                    return process
                with patch('scripts.compare_cpu_cache.subprocess.Popen', side_effect=spawn):
                    result = run_task([sys.executable, '-c', script], root, .1 if timed else 5)
                self.assertEqual(result['status'], 'timeout' if timed else 'processing_failed')
                self.assertEqual(result['result']['checks'], checks)

    def test_transform_tasks_depend_on_successful_artifacts(self):
        for fail in (False, True):
            with self.subTest(fail=fail), TemporaryDirectory() as directory:
                root = Path(directory)
                source, checkpoint = root/'source', root/'weights'
                source.write_bytes(b'source')
                checkpoint.write_bytes(b'weights')
                calls = []
                def execute(command, target, timeout):
                    spec = json.loads((target/'task.json').read_text())
                    calls.append(spec['kind'])
                    if fail and len(calls)==1:
                        (target/'marked.mp4').write_bytes(b'unverified leftover')
                        return {'status': 'processing_failed'}
                    if spec['kind']=='embed':
                        (target/'marked.mp4').write_bytes(b'encoded')
                    return {'status': 'completed', 'result': {'checks':[{'status':'no_candidate' if spec['kind']=='negative' else 'correct'}]}}
                with patch('scripts.compare_cpu_cache.probe_video', return_value=SimpleNamespace(duration_seconds=2.,width=320,height=192,fps=25)), \
                     patch('scripts.compare_cpu_cache.count_frames', return_value=50), \
                     patch('scripts.compare_cpu_cache.run_task', side_effect=execute):
                    output = compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe', test_transforms=True)
                report = json.loads((output/'results.json').read_text())
                self.assertEqual(len(report['tasks']), 8)
                self.assertEqual(report['tasks'][5]['status'], 'not_executed' if fail else 'completed')
                if fail:
                    self.assertEqual([c['status'] for c in report['tasks'][5]['result']['checks']], ['not_executed']*3)
                self.assertEqual(report['tasks'][6]['status'], 'completed')
                self.assertEqual(report['tasks'][7]['kind'], 'negative')
                self.assertEqual(len(calls), 7 if fail else 8)

    def test_abba_failures_and_budget_keep_all_planned_tasks(self):
        for budget, fail in ((20, False), (20, True), (0.000001, False)):
            with self.subTest(budget=budget, fail=fail), TemporaryDirectory() as directory:
                root = Path(directory)
                source, checkpoint = root/'source.mp4', root/'weights'
                source.write_bytes(b'source')
                checkpoint.write_bytes(b'weights')
                calls = []
                def worker(command, target, timeout):
                    spec = json.loads((target/'task.json').read_text())
                    self.assertTrue(spec['sample_resources'])
                    self.assertTrue(spec['measure_quality'])
                    calls.append(spec['mode'])
                    if fail and len(calls)==1:
                        return {'status': 'processing_failed', 'exit_code': 1}
                    result = {'checks': [{'status': 'no_candidate' if spec['kind']=='negative' else 'correct'}]}
                    if spec['kind']=='embed':
                        result.update(export_seconds=1., frames=50, strict_frames=50, output_sha256=spec['mode'])
                    return {'status': 'completed', 'result': result}
                video = SimpleNamespace(width=320, height=192, duration_seconds=2., fps=25)
                clock = (patch('scripts.compare_cpu_cache.time.perf_counter', side_effect=chain([0.], repeat(1.)))
                         if budget < 1 else nullcontext())
                coarse_clock = patch('scripts.compare_cpu_cache.time.monotonic', return_value=0.) if budget < 1 else nullcontext()
                with patch('scripts.compare_cpu_cache.probe_video', return_value=video), \
                     patch('scripts.compare_cpu_cache.count_frames', return_value=50), \
                     patch('scripts.compare_cpu_cache.run_task', side_effect=worker), \
                     patch('scripts.compare_cpu_cache.require_psutil'), clock, coarse_clock:
                    output = compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe', budget_seconds=budget,
                                     sample_resources=True, measure_quality=True)
                report = json.loads((output/'results.json').read_text())
                self.assertEqual(len(report['tasks']), 5)
                self.assertEqual(source.read_bytes(), b'source')
                if budget < 1:
                    self.assertEqual(calls, [])
                    self.assertTrue(all(t['status']=='not_executed' for t in report['tasks']))
                else:
                    self.assertEqual(calls, ['default','cache','cache','default','default'])
                    self.assertEqual(report['tasks'][0]['status'], 'processing_failed' if fail else 'completed')
                    summary = json.loads((output/'summary.json').read_text())
                    self.assertEqual(summary['all_recorded_checks_passed'], not fail)
                self.assertTrue((output/'summary.json').is_file())

    def test_child_missing_result_is_failure_and_timeout_stops_process(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            missing = run_task([sys.executable, '-c', 'pass'], root, 5)
            self.assertEqual(missing['status'], 'processing_failed')
            timed = run_task([sys.executable, '-c', 'import time;time.sleep(10)'], root, .1)
            self.assertEqual(timed['status'], 'timeout')

    def test_rejects_long_source_and_invalid_budget_before_running_worker(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, checkpoint = root/'source', root/'weights'
            source.write_bytes(b'source')
            checkpoint.write_bytes(b'weights')
            with patch('scripts.compare_cpu_cache.probe_video', return_value=SimpleNamespace(duration_seconds=31)), \
                 patch('scripts.compare_cpu_cache.run_task', side_effect=AssertionError('must not run')):
                with self.assertRaises(ValueError):
                    compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe')
                for invalid in (0, -1, float('nan'), True):
                    with self.assertRaises(ValueError):
                        compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe', budget_seconds=invalid)

    def test_help_runs_without_site_packages(self):
        script = Path(__file__).resolve().parents[1]/'scripts'/'compare_cpu_cache.py'
        result = subprocess.run([sys.executable, '-S', str(script), '--help'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--budget-seconds', result.stdout)

    def test_preflight_interrupt_is_recorded_and_keeps_unexecuted_tasks(self):
        for operation in ('probe_video', 'count_frames', 'file_hash'):
            with self.subTest(operation=operation), TemporaryDirectory() as directory:
                root = Path(directory)
                source, checkpoint = root/'source', root/'weights'
                source.write_bytes(b'source')
                checkpoint.write_bytes(b'weights')
                with patch('scripts.compare_cpu_cache.probe_video', return_value=SimpleNamespace(duration_seconds=2., width=320, height=192, fps=25)), \
                     patch('scripts.compare_cpu_cache.count_frames', return_value=50), \
                     patch('scripts.compare_cpu_cache.'+operation, side_effect=KeyboardInterrupt):
                    output = compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe')
                report = json.loads((output/'results.json').read_text())
                self.assertTrue(report['interrupted'])
                self.assertEqual(len(report['tasks']), 5)
                self.assertTrue(all(t['status']=='not_executed' for t in report['tasks']))
                with patch.object(sys, 'argv', ['compare', '--source', str(source), '--checkpoint', str(checkpoint)]), \
                     patch('scripts.compare_cpu_cache.shutil.which', side_effect=lambda value: value), \
                     patch('scripts.compare_cpu_cache.compare', return_value=output):
                    self.assertEqual(main(), 130)

    def test_count_failure_is_diagnosed_as_input_error(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, checkpoint = root/'source', root/'weights'
            source.write_bytes(b'source')
            checkpoint.write_bytes(b'weights')
            with patch('scripts.compare_cpu_cache.probe_video', return_value=SimpleNamespace(duration_seconds=2.)), \
                 patch('scripts.compare_cpu_cache.count_frames', side_effect=subprocess.CalledProcessError(1, ['ffprobe'])):
                with self.assertRaises(ValueError):
                    compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe')
            output = next((root/'runs').glob('run-*'))
            report = json.loads((output/'results.json').read_text())
            self.assertIn('ffprobe', report['preflight_error'])
            self.assertTrue(all(t['status']=='not_executed' for t in report['tasks']))
            with patch.object(sys, 'argv', ['compare', '--source', str(source), '--checkpoint', str(checkpoint)]), \
                 patch('scripts.compare_cpu_cache.shutil.which', side_effect=lambda value: value), \
                 patch('scripts.compare_cpu_cache.compare', side_effect=ValueError('count failed')), \
                 redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as failure:
                    main()
                self.assertEqual(failure.exception.code, 2)

    def test_worker_samples_only_embedding_and_stops_on_failure(self):
        state = {'active': False}
        test = self
        class Tracker:
            def __init__(self, enabled): test.assertTrue(enabled)
            def __enter__(self): state['active'] = True
            def __exit__(self, *args): state['active'] = False
            def result(self):
                return {'peak_tree_rss_mib': 30., 'peak_cpu_one_core_100': 80., 'sampling_errors': 0}
        def load(*args, **kwargs):
            self.assertFalse(state['active'], 'Model loading must not be sampled')
            return engine
        def embed(source, output, *args, **kwargs):
            self.assertTrue(state['active'])
            if state.get('fail'): raise RuntimeError('embedding failed')
            output.write_bytes(b'encoded')
        def extract(*args, **kwargs):
            self.assertFalse(state['active'], 'Readback must not be sampled')
            return {'decode_status': 'candidate_found', 'matches': [{'trace_id': '31f4e1bf'}]}
        def quality(*args, **kwargs):
            self.assertFalse(state['active'], 'Quality computation must not be sampled')
            if state.get('quality_fail'): raise ValueError('quality unavailable')
            return {'status': 'measured', 'psnr_db': 35., 'ssim': .98, 'psnr_identical': False}
        engine = SimpleNamespace(profile_id='videoseal-repeat32-v1', embed=embed, extract=extract)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            spec = dict(directory=str(root), source=str(root/'source'), model='weights', kind='embed', mode='default',
                        ffmpeg='ffmpeg', ffprobe='ffprobe', expected_frames=50, duration_seconds=2.,
                        timeout_seconds=10, sample_resources=True, measure_quality=True)
            with patch.dict(sys.modules, {'vwt_watermark.engine': SimpleNamespace(load_videoseal_engine=load)}), \
                 patch('scripts.compare_cpu_cache.ProcessMetrics', Tracker), \
                 patch('scripts.compare_cpu_cache.count_frames', return_value=50), \
                 patch('scripts.compare_cpu_cache.measure_quality', side_effect=quality), \
                 patch('scripts.compare_cpu_cache.command'):
                worker(spec)
                result = json.loads((root/'results.json').read_text())
                self.assertEqual(result['peak_tree_rss_mib'], 30.)
                self.assertGreaterEqual(result['export_process_cpu_seconds'], 0.)
                self.assertTrue(all(c['read_process_cpu_seconds'] >= 0 for c in result['checks']))
                self.assertEqual(result['quality']['psnr_db'], 35.)
                state['quality_fail'] = True
                worker(spec)
                result = json.loads((root/'results.json').read_text())
                self.assertEqual(result['quality']['status'], 'failed')
                self.assertTrue(any(c['status']=='processing_failed' and c['phase']=='quality' for c in result['checks']))
                self.assertTrue(any(c['status']=='correct' for c in result['checks']))
                state['fail'] = True
                with self.assertRaisesRegex(RuntimeError, 'embedding failed'):
                    worker(spec)
                self.assertFalse(state['active'])

    def test_requested_sampling_without_dependency_fails_before_media(self):
        with patch.dict(sys.modules, {'psutil': None}), \
             patch('scripts.compare_cpu_cache.probe_video', side_effect=AssertionError('must not probe')):
            with self.assertRaisesRegex(ValueError, 'benchmark'):
                compare(Path('source'), Path('weights'), Path('runs'), 'ffmpeg', 'ffprobe', sample_resources=True)
