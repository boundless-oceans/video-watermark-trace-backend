import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.video_quality import measure_quality


class QualityTests(unittest.TestCase):
    def test_finite_metrics_and_commands_align_without_scaling(self):
        commands = []
        def run(args, **options):
            commands.append(args)
            self.assertGreater(options['timeout'], 0)
            self.assertLessEqual(options['timeout'], 10)
            graph = args[args.index('-lavfi')+1]
            self.assertIn('setpts=N/TB', graph)
            self.assertIn('format=yuv420p', graph)
            self.assertNotIn('scale=', graph)
            self.assertIn('shortest=1:repeatlast=0', graph)
            return SimpleNamespace(stderr='average:35.125 min:30 max:40' if 'psnr=' in graph else 'All:0.98 (17.0)')
        with patch('scripts.video_quality.subprocess.run', side_effect=run):
            result = measure_quality('ffmpeg', Path('source'), Path('marked'), timeout_seconds=10)
        self.assertEqual(result['psnr_db'], 35.125)
        self.assertEqual(result['ssim'], .98)
        self.assertFalse(result['psnr_identical'])
        self.assertEqual(len(commands), 2)

    def test_identical_psnr_is_serializable_without_infinity(self):
        with patch('scripts.video_quality.subprocess.run', side_effect=[
                SimpleNamespace(stderr='average:inf min:inf max:inf'), SimpleNamespace(stderr='All:1.000000')]):
            result = measure_quality('ffmpeg', Path('source'), Path('same'))
        self.assertIsNone(result['psnr_db'])
        self.assertTrue(result['psnr_identical'])
        json.dumps(result, allow_nan=False)

    def test_invalid_or_absent_metrics_and_budget_are_rejected(self):
        for output in ('no metric', 'average:nan', 'average:-inf', 'average:-1'):
            with self.subTest(output=output), patch('scripts.video_quality.subprocess.run', return_value=SimpleNamespace(stderr=output)):
                with self.assertRaises(ValueError):
                    measure_quality('ffmpeg', Path('source'), Path('marked'))
        for value in ('nan', '1.5', '-1.5'):
            with patch('scripts.video_quality.subprocess.run', side_effect=[SimpleNamespace(stderr='average:30'), SimpleNamespace(stderr='All:'+value)]):
                with self.assertRaises(ValueError):
                    measure_quality('ffmpeg', Path('source'), Path('marked'))
        for budget in (0, -1, True, float('nan')):
            with self.assertRaises(ValueError):
                measure_quality('ffmpeg', Path('source'), Path('marked'), timeout_seconds=budget)

    def test_shared_budget_exhaustion_does_not_start_second_metric(self):
        calls = []
        with patch('scripts.video_quality.time.perf_counter', side_effect=[0., 0., 2.]), \
             patch('scripts.video_quality.subprocess.run', side_effect=lambda *a, **k: calls.append(a) or SimpleNamespace(stderr='average:30')):
            with self.assertRaises(TimeoutError):
                measure_quality('ffmpeg', Path('source'), Path('marked'), timeout_seconds=1)
        self.assertEqual(len(calls), 1)
