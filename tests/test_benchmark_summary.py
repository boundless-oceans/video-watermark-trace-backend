import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.summarize_cache_matrix import summarize


def fixture():
    tasks = []
    for mode, seconds, hashes in [('default', (10., 14.), ('a', 'a')),
                                  ('cache', (6., 12.), ('b', 'b'))]:
        for index, value in enumerate(seconds):
            tasks.append({'name': f'scene-{index}-{mode}', 'kind': 'embed', 'status': 'completed',
                          'spec': {'source': 'source.mp4', 'mode': mode, 'expected_frames': 50},
                          'result': {'export_seconds': value, 'strict_frames': 50, 'frames': 50,
                                     'output_sha256': hashes[index], 'peak_tree_rss_mib': 100 if mode=='default' else 80,
                                     'checks': [{'status': 'correct'}]}})
    tasks.append({'name': 'negative', 'kind': 'negative', 'status': 'completed',
                  'spec': {'source': 'source.mp4'}, 'result': {'checks': [{'status': 'no_candidate'}]}})
    return {'samples': [{'name': 'scene', 'normalized': 'source.mp4'}], 'tasks': tasks, 'wall_seconds': 60.}


class SummaryTests(unittest.TestCase):
    def test_cpu_time_spread_and_uncertain_reads_are_separate_by_mode(self):
        report = fixture()
        for task, seconds in zip(report['tasks'], (24., 26.)):
            task['result']['export_process_cpu_seconds'] = seconds
        report['tasks'][2]['result']['checks'] = [{'status': 'inconclusive'}]
        summary = summarize(report)
        modes = summary['samples']['scene']['modes']
        self.assertEqual(modes['default']['means']['export_process_cpu_seconds'], 25.)
        self.assertIsNone(modes['cache']['means']['export_process_cpu_seconds'])
        self.assertEqual(modes['default']['export_range_seconds'], 4.)
        self.assertEqual(modes['default']['checks'], {'correct': 2})
        self.assertEqual(modes['cache']['checks'], {'correct': 1, 'inconclusive': 1})
        self.assertFalse(summary['all_recorded_checks_passed'])

    def test_inconclusive_new_and_legacy_reports_do_not_pass_or_mutate(self):
        for kind, old_status in (('positive','not_detected'), ('negative','no_candidate')):
            for status in ('inconclusive', old_status):
                report = fixture()
                report['tasks'].append({'kind':kind, 'status':'completed', 'spec':{},
                    'result':{'checks':[{'status':status, 'reading':{'decode_status':'inconclusive','matches':[]}}]}})
                before = copy.deepcopy(report)
                result = summarize(report)
                self.assertEqual(result['checks'][kind]['inconclusive'], 1)
                self.assertFalse(result['all_recorded_checks_passed'])
                self.assertEqual(report, before)

    def test_known_measurements_preserve_runs_and_compute_per_sample_means(self):
        result = summarize(fixture())
        scene = result['samples']['scene']
        self.assertEqual(scene['modes']['default']['export_seconds'], [10., 14.])
        self.assertEqual(scene['modes']['default']['means']['export_seconds'], 12.)
        self.assertEqual(scene['modes']['cache']['means']['export_seconds'], 9.)
        self.assertEqual(scene['time_reduction_percent'], 25.)
        self.assertIsNone(scene['modes']['cache']['means']['load_seconds'])
        self.assertTrue(scene['modes']['default']['output_hashes_equal'])
        self.assertTrue(result['all_recorded_checks_passed'])
        self.assertEqual(result['checks']['negative'], {'no_candidate': 1})

    def test_source_path_grouping_does_not_mix_overlapping_names(self):
        report = fixture()
        report['samples'].append({'name': 'scene-extra', 'normalized': 'different.mp4'})
        task = copy.deepcopy(report['tasks'][0])
        task['name'] = 'scene-extra-1-default'
        task['spec']['source'] = 'different.mp4'
        task['result']['export_seconds'] = 100.
        report['tasks'].append(task)
        result = summarize(report)
        self.assertEqual(result['samples']['scene']['modes']['default']['means']['export_seconds'], 12.)
        self.assertEqual(result['samples']['scene-extra']['modes']['default']['means']['export_seconds'], 100.)
        self.assertIsNone(result['samples']['scene-extra']['time_reduction_percent'])

    def test_failed_missing_and_invalid_measurements_are_excluded(self):
        for invalid in (None, True, float('nan'), float('inf'), -1., 0.):
            with self.subTest(value=invalid):
                report = fixture()
                report['tasks'][2]['result']['export_seconds'] = invalid
                report['tasks'][0]['status'] = 'timeout'
                report['tasks'][1]['result']['strict_frames'] = 49
                result = summarize(report)
                scene = result['samples']['scene']
                self.assertEqual(scene['modes']['default']['included_runs'], 0)
                self.assertEqual(scene['modes']['cache']['included_runs'], 1)
                self.assertIsNone(scene['time_reduction_percent'])
                self.assertFalse(result['all_tasks_completed'])
                self.assertFalse(result['all_recorded_checks_passed'])
                self.assertEqual(len(scene['excluded_runs']), 3)

    def test_bad_or_missing_readback_evidence_cannot_pass(self):
        for checks in ([], [{'status': 'not_detected'}], [{'status': 'unexpected_candidate'}]):
            report = fixture()
            report['tasks'][-1]['result']['checks'] = checks
            self.assertFalse(summarize(report)['all_recorded_checks_passed'])
        report = fixture()
        report['tasks'][0]['result']['output_sha256'] = None
        self.assertIsNone(summarize(report)['samples']['scene']['modes']['default']['output_hashes_equal'])

    def test_invalid_structure_and_duplicate_samples_are_rejected(self):
        bad_kind, bad_source = fixture(), fixture()
        bad_kind['tasks'][0]['kind'] = []
        bad_source['tasks'][0]['spec']['source'] = []
        for report in ({}, {'samples': [], 'tasks': 'invalid'}, bad_kind, bad_source,
                       {'samples': [{'name': 'a','normalized': 'x'}, {'name':'a','normalized':'y'}], 'tasks': []}):
            with self.subTest(report=report), self.assertRaises(ValueError):
                summarize(report)

    def test_cli_emits_json_without_dependencies_and_never_overwrites(self):
        script = Path(__file__).resolve().parents[1]/'scripts'/'summarize_cache_matrix.py'
        with TemporaryDirectory() as directory:
            source, output = Path(directory)/'report.json', Path(directory)/'summary.json'
            source.write_text(json.dumps(fixture()), encoding='utf-8')
            original = source.read_bytes()
            # -S excludes third-party dependencies, including Torch.
            command = [sys.executable, '-S', str(script), str(source)]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['samples']['scene']['time_reduction_percent'], 25.)
            result = subprocess.run([*command, '--output', str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            for target in (source, output):
                before = target.read_bytes()
                result = subprocess.run([*command, '--output', str(target)], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(target.read_bytes(), before)
            self.assertEqual(source.read_bytes(), original)
