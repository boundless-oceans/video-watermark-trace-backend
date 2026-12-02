from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.video_transforms import run_transforms


class TransformTests(unittest.TestCase):
    def run_cases(self, *, negative=False, ids=None, fail=False, expired=False, inconclusive=False):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            commands, reads = [], []
            def command(args, **options):
                commands.append(args)
                self.assertGreater(options['timeout'], 0)
                if '-c:v' in args:
                    self.assertIn('-n', args)
                    self.assertEqual(args[args.index('-ss')+1], '0.0')
                    if fail and Path(args[-1]).stem=='clip1':
                        raise subprocess.CalledProcessError(1, args)
                    Path(args[-1]).write_bytes(b'encoded')
                return SimpleNamespace(stdout=b'12\n')
            def read(path, **kwargs):
                self.assertEqual(Path(path).parent, root)
                self.assertNotIn('trace_id', kwargs)
                reads.append(path)
                return {'decode_status': 'inconclusive' if inconclusive else 'candidate_found' if ids else 'not_detected',
                        'matches': [{'trace_id': v} for v in (ids or [])]}
            with patch('scripts.video_transforms.time.perf_counter', return_value=0.), \
                 patch('scripts.video_transforms.probe_video', return_value=SimpleNamespace(width=320,height=192,duration_seconds=.5)), \
                 patch('scripts.video_transforms.subprocess.run', side_effect=command):
                checks = run_transforms(SimpleNamespace(extract=read), 'ffmpeg', 'ffprobe', Path('source'), root,
                                        deadline=-1 if expired else 10, negative=negative)
            return checks, commands, reads

    def test_commands_short_source_and_correct_readback(self):
        checks, commands, reads = self.run_cases(ids=['31f4e1bf'])
        self.assertEqual([c['status'] for c in checks], ['correct']*3)
        self.assertEqual(len(reads), 3)
        self.assertTrue(all(c['frames']==12 for c in checks))
        conversions = [c for c in commands if '-c:v' in c]
        self.assertTrue(all(c[c.index('-t')+1]=='0.5' for c in conversions))
        self.assertEqual(conversions[2][conversions[2].index('-vf')+1], 'scale=320:192')

    def test_inconclusive_is_preserved_in_positive_and_negative_controls(self):
        for negative in (False, True):
            checks, _, _ = self.run_cases(negative=negative, inconclusive=True)
            self.assertEqual([c['status'] for c in checks], ['inconclusive']*3)

    def test_failure_preserves_following_cases_and_budget_preserves_all_names(self):
        checks, _, _ = self.run_cases(ids=['31f4e1bf'], fail=True)
        self.assertEqual([c['status'] for c in checks], ['processing_failed','correct','correct'])
        checks, commands, reads = self.run_cases(expired=True)
        self.assertEqual([c['case'] for c in checks], ['clip1','crf30','scale720'])
        self.assertEqual([c['status'] for c in checks], ['not_executed']*3)
        self.assertFalse(commands or reads)

    def test_negative_any_candidate_is_an_error_and_positive_missing_is_distinct(self):
        for ids, status in (([], 'no_candidate'), (['other'], 'unexpected_candidate')):
            checks, _, _ = self.run_cases(ids=ids, negative=True)
            self.assertEqual([c['status'] for c in checks], [status]*3)
        checks, _, _ = self.run_cases()
        self.assertEqual([c['status'] for c in checks], ['not_detected']*3)
