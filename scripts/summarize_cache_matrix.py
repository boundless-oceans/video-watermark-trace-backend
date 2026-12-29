"""Summarize a local CPU-cache matrix JSON report without loading models or media."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path


METRICS = ('export_seconds', 'export_process_cpu_seconds', 'model_calls_seconds', 'load_seconds',
           'peak_tree_rss_mib', 'peak_cpu_one_core_100')


def finite_number(value, *, positive=False):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and (value > 0 if positive else value >= 0))


def summarize(report: dict) -> dict:
    """Aggregate recorded evidence, without inferring missing runs or measurements."""
    if (not isinstance(report, dict) or not isinstance(report.get('samples'), list)
            or not isinstance(report.get('tasks'), list)):
        raise ValueError('Report must contain samples and tasks arrays.')
    samples, tasks = report['samples'], report['tasks']
    names, sources = set(), set()
    for sample in samples:
        if (not isinstance(sample, dict) or not isinstance(sample.get('name'), str)
                or not sample['name'] or not isinstance(sample.get('normalized'), str)
                or not sample['normalized']):
            raise ValueError('Each sample needs a name and normalized source path.')
        if sample['name'] in names or sample['normalized'] in sources:
            raise ValueError('Sample names and normalized source paths must be unique.')
        names.add(sample['name'])
        sources.add(sample['normalized'])
    counts = {kind: Counter() for kind in ('embed', 'positive', 'negative')}
    mode_checks = {}
    passed = bool(tasks)
    for task in tasks:
        if (not isinstance(task, dict) or not isinstance(task.get('kind'), str) or task['kind'] not in counts
                or task.get('status') not in ('completed', 'processing_failed', 'timeout', 'not_executed')
                or not isinstance(task.get('spec'), dict)):
            raise ValueError('Task kind, status or spec is invalid.')
        result = task.get('result', {})
        if not isinstance(result, dict) or not isinstance(result.get('checks', []), list):
            raise ValueError('Task result and checks must be objects and arrays.')
        checks = result.get('checks', [])
        if task['status'] != 'completed' or not checks:
            passed = False
        for check in checks:
            if not isinstance(check, dict) or not isinstance(check.get('status'), str):
                raise ValueError('Each check needs a status string.')
            status = check['status']
            # Old runners collapsed uncertain empty reads into missing/clean reads.
            reading = check.get('reading')
            if (status in ('not_detected', 'no_candidate') and isinstance(reading, dict)
                    and reading.get('decode_status') == 'inconclusive' and reading.get('matches') == []):
                status = 'inconclusive'
            counts[task['kind']][status] += 1
            if task['kind'] == 'embed':
                spec = task['spec']
                key = (spec.get('source'), spec.get('mode'))
                if all(isinstance(part, str) for part in key):
                    mode_checks.setdefault(key, Counter())[status] += 1
            expected = 'no_candidate' if task['kind'] == 'negative' else 'correct'
            if status != expected:
                passed = False
        if task['kind'] == 'embed' and (not isinstance(task['spec'].get('source'), str)
                                      or task['spec']['source'] not in sources
                                      or task['spec'].get('mode') not in ('default', 'cache')):
            raise ValueError('Embedding tasks must reference a declared sample and supported mode.')
    summary = {
        'schema_version': 1,
        'wall_seconds': report.get('wall_seconds') if finite_number(report.get('wall_seconds')) else None,
        'task_states': dict(Counter(task['status'] for task in tasks)),
        'all_tasks_completed': bool(tasks) and all(task['status'] == 'completed' for task in tasks),
        'checks': {kind: dict(counter) for kind, counter in counts.items()},
        'samples': {},
    }
    for sample in samples:
        modes, excluded = {}, []
        for mode in ('default', 'cache'):
            runs = []
            for task in tasks:
                spec = task['spec']
                if (task['kind'] != 'embed' or spec.get('source') != sample['normalized']
                        or spec.get('mode') != mode):
                    continue
                result = task.get('result', {})
                expected = spec.get('expected_frames')
                reason = None
                if task['status'] != 'completed':
                    reason = task['status']
                elif (not isinstance(expected, int) or isinstance(expected, bool) or expected <= 0
                      or any(not isinstance(result.get(key), int) or isinstance(result.get(key), bool)
                             or result[key] != expected for key in ('frames', 'strict_frames'))):
                    reason = 'invalid_frame_evidence'
                elif not finite_number(result.get('export_seconds'), positive=True):
                    reason = 'invalid_export_time'
                if reason:
                    excluded.append({'name': task.get('name'), 'mode': mode, 'reason': reason})
                    passed = False
                else:
                    runs.append(result)
            means = {}
            for metric in METRICS:
                values = [run[metric] for run in runs if finite_number(run.get(metric))]
                means[metric] = sum(value/len(values) for value in values) if values else None
            hashes = [run.get('output_sha256') for run in runs]
            comparable = len(hashes) >= 2 and all(isinstance(value, str) and value for value in hashes)
            equal = len(set(hashes)) == 1 if comparable else None
            if equal is False:
                passed = False
            times = [run['export_seconds'] for run in runs]
            modes[mode] = {'included_runs': len(runs), 'export_seconds': times,
                           'checks': dict(mode_checks.get((sample['normalized'], mode), {})),
                           'export_range_seconds': max(times)-min(times) if len(times) >= 2 else None,
                           'means': means, 'output_hashes_equal': equal}
        reduction = None
        if all(modes[mode]['included_runs'] >= 2 for mode in modes):
            value = 100 * (1 - modes['cache']['means']['export_seconds']/modes['default']['means']['export_seconds'])
            reduction = value if math.isfinite(value) else None
        summary['samples'][sample['name']] = {'modes': modes, 'excluded_runs': excluded,
                                              'time_reduction_percent': reduction}
    summary['all_recorded_checks_passed'] = passed
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    parser.add_argument('--output', type=Path, help='create a new JSON summary; existing files are protected')
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding='utf-8-sig'))
        output = json.dumps(summarize(report), ensure_ascii=False, indent=2, allow_nan=False) + '\n'
        if args.output:
            with args.output.open('x', encoding='utf-8') as stream:
                stream.write(output)
        else:
            print(output, end='')
    except (OSError, UnicodeError, ValueError, OverflowError) as error:
        parser.error(str(error))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
