import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import robustness_check as checks


class RobustnessTests(unittest.TestCase):
    def test_paired_blind_checks_and_cleanup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export, original, report = [root / name for name in ('e.mp4', 'o.mp4', 'out.json')]
            export.touch()
            original.touch()
            settings = SimpleNamespace(ffmpeg='ffmpeg', ffprobe='ffprobe', videoseal_model=export)
            full = SimpleNamespace(width=1920, height=1080, duration_seconds=15)
            temp_files = []
            engine = Mock()
            def transform(cmd, **kwargs):
                temp_files.append(kwargs['cwd'] / cmd[-1])
                self.assertEqual(cmd[cmd.index('-ss')+1], '10.0')
                marked = cmd[cmd.index('-i')+1] == str(export.resolve())
                temp_files[-1].write_bytes(b'test')
                engine.extract.return_value = (
                    dict(decode_status='candidate_found', matches=[dict(trace_id='abcdef01')]) if marked
                    else dict(decode_status='not_detected', matches=[]))
            probes = [full, full]
            for case in checks.CASES:
                probes.extend([SimpleNamespace(width=1280, height=720, duration_seconds=case[1])] * 2)
            with patch('sys.argv', ['check', str(export), str(original), 'abcdef01', str(report), '--offset', '10']), \
                    patch.object(checks, 'load_settings', return_value=settings), \
                    patch.object(checks, 'probe_video', side_effect=probes), \
                    patch.object(checks, 'load_videoseal_engine', return_value=engine), \
                    patch.object(checks.subprocess, 'run', side_effect=transform):
                self.assertEqual(checks.main(), 0)
            rows = json.loads(report.read_text())['checks']
            self.assertEqual([r['status'] for r in rows], ['correct','no_candidate'] * len(checks.CASES))
            self.assertTrue(all(not p.exists() for p in temp_files))
            for call in engine.extract.call_args_list:
                self.assertEqual(set(call.kwargs), {'ffmpeg','ffprobe'})
                self.assertEqual(len(call.args), 1)

    def test_edit_suite_applies_filter_and_keeps_uncertain_result(self):
        engine = Mock()
        engine.extract.return_value = dict(decode_status='inconclusive', matches=[])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            font = root / 'font.ttc'
            font.write_bytes(b'font')
            settings = SimpleNamespace(ffmpeg='ffmpeg', ffprobe='ffprobe', visible_watermark_font=font)
            for case in checks.EDITS:
                with self.subTest(case=case[0]), TemporaryDirectory() as work:
                    dest = Path(work) / 'sample.mp4'
                    dest.write_bytes(b'mock')
                    clip = SimpleNamespace(duration_seconds=2, width=854, height=480)
                    with patch.object(checks.subprocess, 'run') as run, patch.object(checks, 'probe_video', return_value=clip):
                        row = checks.check_clip(engine, settings, root/'input.mp4', dest,
                                                10, case, 'abcdef01', False)
                    cmd = run.call_args.args[0]
                    self.assertEqual(cmd[cmd.index('-vf') + 1], case[3])
                    self.assertEqual(run.call_args.kwargs['cwd'], dest.parent)
                    self.assertEqual((dest.parent / 'subtitle-font').exists(), checks.SUBTITLE in case[3])
                    self.assertEqual(row['status'], 'inconclusive')

    def test_short_transform_does_not_count_as_no_candidate(self):
        settings = SimpleNamespace(ffmpeg='ffmpeg', ffprobe='ffprobe')
        engine = Mock()
        with patch.object(checks.subprocess, 'run'), patch.object(checks, 'probe_video',
                return_value=SimpleNamespace(duration_seconds=0.5)), self.assertRaises(ValueError):
            checks.check_clip(engine, settings, Path('src.mp4'), Path('out.mp4'), 0,
                              checks.CASES[0], 'abcdef01', True)
        engine.extract.assert_not_called()
