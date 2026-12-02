import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.process_metrics import ProcessMetrics


class MetricsTests(unittest.TestCase):
    def module(self, denied=False):
        class ProcessError(Exception): pass
        class Process:
            def __init__(self, pid, rss, cpu):
                self.pid, self.rss, self.cpu = pid, rss, cpu
            def create_time(self): return 100.
            def children(self, recursive): return [child] if self.pid==1 else []
            def memory_info(self):
                if denied and self.pid==2: raise ProcessError('access denied')
                return SimpleNamespace(rss=self.rss*1024**2)
            def cpu_percent(self, interval): return self.cpu
        parent, child = Process(1,10,60), Process(2,20,20)
        return SimpleNamespace(Process=lambda:parent, Error=ProcessError, __version__='fixture')

    def test_disabled_needs_no_dependency_and_missing_enabled_dependency_is_clear(self):
        with patch.dict(sys.modules, {'psutil': None}):
            with ProcessMetrics() as monitor:
                self.assertIsNone(monitor.result()['peak_tree_rss_mib'])
            self.assertIsNone(monitor.result()['sampling_errors'])
            with self.assertRaisesRegex(ValueError, 'benchmark|psutil'):
                ProcessMetrics(enabled=True)

    def test_tree_sums_first_cpu_is_unknown_and_later_cpu_is_valid(self):
        with patch.dict(sys.modules, {'psutil': self.module()}):
            monitor = ProcessMetrics(enabled=True)
            monitor.sample()
            self.assertEqual(monitor.result()['peak_tree_rss_mib'], 30.)
            self.assertIsNone(monitor.result()['peak_cpu_one_core_100'])
            monitor.sample()
            result = monitor.result()
            self.assertEqual(result['peak_cpu_one_core_100'], 80.)
            self.assertEqual(result['rss_samples'], 2)
            self.assertEqual(result['cpu_samples'], 1)
            self.assertEqual(result['sampling_errors'], 0)

    def test_sampling_error_does_not_publish_partial_tree_as_complete_metric(self):
        with patch.dict(sys.modules, {'psutil': self.module(denied=True)}):
            monitor = ProcessMetrics(enabled=True)
            monitor.sample()
            monitor.sample()
            result = monitor.result()
            self.assertGreater(result['sampling_errors'], 0)
            self.assertIsNone(result['peak_tree_rss_mib'])
            self.assertIsNone(result['peak_cpu_one_core_100'])

    def test_exception_exit_stops_real_sampler_thread(self):
        with patch.dict(sys.modules, {'psutil': self.module()}):
            monitor = ProcessMetrics(enabled=True)
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                with monitor:
                    thread = monitor._thread
                    raise RuntimeError('interrupted')
            self.assertFalse(thread.is_alive())
