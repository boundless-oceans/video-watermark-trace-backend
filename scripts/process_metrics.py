"""Optional process-tree sampling for local benchmarks; no model dependency."""
import importlib
import math
import threading


def require_psutil():
    try:
        return importlib.import_module('psutil')
    except ImportError:
        raise ValueError('Resource sampling requires psutil; install the benchmark extra: pip install -e ".[benchmark]"') from None


class ProcessMetrics:
    interval_seconds = .2

    def __init__(self, enabled=False):
        self.enabled = enabled
        self._module = require_psutil() if enabled else None
        self._parent = self._module.Process() if enabled else None
        self._known = {}
        self._stop = threading.Event()
        self._thread = None
        self._rss = self._cpu = None
        self._errors = self._attempts = self._rss_samples = self._cpu_samples = 0

    def sample(self):
        if not self.enabled:
            return
        self._attempts += 1
        before = self._errors
        try:
            processes = [self._parent, *self._parent.children(recursive=True)]
        except self._module.Error:
            self._errors += 1
            processes = [self._parent]
        rss, cpu, initialized, seen = 0, 0., True, set()
        for process in processes:
            try:
                key = (process.pid, process.create_time())
                seen.add(key)
                known = key in self._known
                if not known:
                    self._known[key] = process
                    initialized = False
                cached = self._known[key]
                rss += cached.memory_info().rss
                value = cached.cpu_percent(interval=None)
                if not math.isfinite(value) or value < 0:
                    raise ValueError('Invalid CPU observation.')
                if known:
                    cpu += value
            except (self._module.Error, ValueError):
                self._errors += 1
                initialized = False
        self._known = {key: value for key, value in self._known.items() if key in seen}
        # Incomplete samples are diagnosed, never presented as complete tree totals.
        if self._errors == before:
            self._rss = max(self._rss or 0., rss / 1024**2)
            self._rss_samples += 1
            if initialized:
                self._cpu = max(self._cpu or 0., cpu)
                self._cpu_samples += 1

    def __enter__(self):
        if self.enabled:
            self.sample()
            def run():
                while not self._stop.wait(self.interval_seconds):
                    self.sample()
            self._thread = threading.Thread(target=run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *args):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def result(self):
        measured = self.enabled and self._errors == 0
        return {
            'resource_sampling_enabled': self.enabled,
            'resource_sampling_phase': 'embedding_and_encoding' if self.enabled else None,
            'sample_interval_seconds': self.interval_seconds if self.enabled else None,
            'psutil_version': self._module.__version__ if self.enabled else None,
            'sample_count': self._attempts,
            'rss_samples': self._rss_samples, 'cpu_samples': self._cpu_samples,
            'sampling_errors': self._errors if self.enabled else None,
            'peak_tree_rss_mib': self._rss if measured else None,
            'peak_cpu_one_core_100': self._cpu if measured else None,
            'observed_peak_tree_rss_mib': self._rss,
            'observed_peak_cpu_one_core_100': self._cpu,
        }
