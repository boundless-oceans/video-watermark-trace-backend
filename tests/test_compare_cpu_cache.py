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

from scripts.compare_cpu_cache import compare, run_task, main


class CompareTests(unittest.TestCase):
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
                     patch('scripts.compare_cpu_cache.run_task', side_effect=worker), clock, coarse_clock:
                    output = compare(source, checkpoint, root/'runs', 'ffmpeg', 'ffprobe', budget_seconds=budget)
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
