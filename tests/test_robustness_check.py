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
                temp_files.append(Path(cmd[-1]))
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

    def test_short_transform_does_not_count_as_no_candidate(self):
        settings = SimpleNamespace(ffmpeg='ffmpeg', ffprobe='ffprobe')
        engine = Mock()
        with patch.object(checks.subprocess, 'run'), patch.object(checks, 'probe_video',
                return_value=SimpleNamespace(duration_seconds=0.5)), self.assertRaises(ValueError):
            checks.check_clip(engine, settings, Path('src.mp4'), Path('out.mp4'), 0,
                              checks.CASES[0], 'abcdef01', True)
        engine.extract.assert_not_called()
