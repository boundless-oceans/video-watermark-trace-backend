"""Run a bounded CPU default/cache ABBA comparison on one prepared short video."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.summarize_cache_matrix import summarize
from scripts.process_metrics import ProcessMetrics, require_psutil
from scripts.video_quality import measure_quality
from scripts.video_transforms import CASES, classify_reading, planned_checks, run_transforms
from vwt_watermark.media import probe_video, sample_positions

TRACE = '31f4e1bf'


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def remaining(deadline):
    value = deadline-time.perf_counter()
    if value <= 0:
        raise TimeoutError('Comparison budget exhausted.')
    return value


def command(args, timeout):
    return subprocess.run(args, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)


def count_frames(ffprobe, path, timeout):
    result = command([ffprobe, '-v', 'error', '-count_frames', '-select_streams', 'v:0',
                      '-show_entries', 'stream=nb_read_frames', '-of', 'default=nw=1:nk=1', str(path)], timeout)
    return int(result.stdout.strip())


def file_hash(path, deadline):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024**2), b''):
            remaining(deadline)
            value.update(block)
    return value.hexdigest()


def terminate_tree(process):
    if process.poll() is not None:
        return
    try:
        if os.name == 'nt':
            # Only the PID of the child created here is supplied; no shell interpolation.
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                           capture_output=True, timeout=5)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def partial_transforms(directory):
    """Recover only this worker's complete, atomically published case list."""
    try:
        checks = json.loads((directory/'transforms.json').read_text(encoding='utf-8'))
        statuses = {'not_executed', 'processing_failed', 'correct', 'wrong_or_extra',
                    'not_detected', 'inconclusive', 'unexpected_candidate', 'no_candidate'}
        if (isinstance(checks, list) and len(checks)==len(CASES)
                and all(isinstance(check, dict) and check.get('case')==case
                        and isinstance(check.get('status'), str) and check['status'] in statuses
                        for case, check in zip(CASES, checks))):
            return {'result': {'checks': checks}}
    except (OSError, ValueError):
        pass
    return {}


def run_task(command, directory, timeout):
    with (directory/'stdout.log').open('w', encoding='utf-8') as out, \
         (directory/'stderr.log').open('w', encoding='utf-8') as err:
        process = subprocess.Popen(command, stdout=out, stderr=err, start_new_session=os.name != 'nt')
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate_tree(process)
            return {'status': 'timeout', **partial_transforms(directory)}
        except BaseException:
            terminate_tree(process)
            raise
    result = {'status': 'processing_failed', 'exit_code': code}
    path = directory/'results.json'
    if code == 0 and path.is_file():
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(value, dict) and isinstance(value.get('checks'), list) and value['checks']:
                result.update(status='completed', result=value)
        except (OSError, ValueError):
            pass
    if result['status'] != 'completed':
        result.update(partial_transforms(directory))
    return result


def compare(source, checkpoint, work_dir, ffmpeg, ffprobe, *, budget_seconds=600, task_timeout=180,
            sample_resources=False, measure_quality=False, test_transforms=False, short_windows=False):
    if not isinstance(short_windows, bool):
        raise ValueError('short_windows must be a boolean.')
    for value in (budget_seconds, task_timeout):
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise ValueError('Budgets must be finite positive seconds.')
    if not isinstance(sample_resources, bool):
        raise ValueError('sample_resources must be a boolean.')
    if not isinstance(measure_quality, bool):
        raise ValueError('measure_quality must be a boolean.')
    if not isinstance(test_transforms, bool):
        raise ValueError('test_transforms must be a boolean.')
    if sample_resources:
        require_psutil()
    source, checkpoint = Path(source).resolve(strict=True), Path(checkpoint).resolve(strict=True)
    if not source.is_file() or not checkpoint.is_file():
        raise ValueError('Source and checkpoint must be files.')
    start = time.perf_counter()
    deadline = start+budget_seconds
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix='run-', dir=work_dir.resolve()))
    print(f'Report directory: {root}', flush=True)
    report = {'schema_version': 1, 'scope': 'single short clip, CPU ABBA and one unmarked control',
              'samples': [{'name': 'sample', 'normalized': str(source)}], 'tasks': [],
              'trace_id': TRACE, 'budget_seconds': budget_seconds}
    for index, mode in enumerate(('default', 'cache', 'cache', 'default', 'default')):
        kind = 'embed' if index < 4 else 'negative'
        spec = dict(source=str(source), model=str(checkpoint), ffmpeg=ffmpeg, ffprobe=ffprobe,
                    mode=mode, kind=kind, expected_frames=None, duration_seconds=None,
                    sample_resources=sample_resources, measure_quality=measure_quality, short_windows=short_windows)
        report['tasks'].append(dict(name=f'{index+1}-{kind}-{mode}', kind=kind,
                                    status='not_executed', spec=spec))
    if test_transforms:
        report['scope'] += '; clip/CRF30/scale readback with matched unmarked controls'
        for index, mode in enumerate(('default', 'cache', 'default')):
            kind = 'positive' if index < 2 else 'negative'
            dependency = report['tasks'][index]['name'] if index < 2 else None
            spec = dict(report['tasks'][index]['spec'], kind=kind, mode=mode, transforms_only=True)
            if dependency:
                spec['source'] = str(root/dependency/'marked.mp4')
            report['tasks'].append(dict(name=f'{index+6}-transforms-{kind}-{mode}', kind=kind,
                                        status='not_executed', depends_on=dependency, spec=spec,
                                        result={'checks': planned_checks()}))
    def publish():
        report['wall_seconds'] = time.perf_counter()-start
        save(root/'results.json', report)
        save(root/'summary.json', summarize(report))
    publish()
    try:
        video = probe_video(source, ffprobe, timeout_seconds=min(30, remaining(deadline)))
        duration = video.duration_seconds
        if duration is None or not math.isfinite(duration) or not 0 < duration <= 30:
            raise ValueError('Use a prepared video with a known duration of at most 30 seconds.')
        count = count_frames(ffprobe, source, min(30, remaining(deadline)))
        if count <= 0:
            raise ValueError('Source frame count must be positive.')
        report['samples'][0].update(width=video.width, height=video.height, fps=str(video.fps),
                                    frames=count, duration_seconds=duration, source_sha256=file_hash(source, deadline))
        for task in report['tasks']:
            task['spec'].update(expected_frames=count, duration_seconds=duration)
        publish()
    except KeyboardInterrupt:
        report['interrupted'] = True
        publish()
        return root
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        report['preflight_error'] = str(error)
        publish()
        return root
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        report['preflight_error'] = str(error)
        publish()
        if isinstance(error, subprocess.CalledProcessError):
            raise ValueError('Cannot decode/count the source video; see preflight_error in the report.') from error
        raise
    for task in report['tasks']:
        if deadline <= time.perf_counter():
            break
        dependency = task.get('depends_on')
        if dependency:
            parent = next(item for item in report['tasks'] if item['name']==dependency)
            if parent['status'] != 'completed' or not Path(task['spec']['source']).is_file():
                task['error'] = 'Verified embedding artifact unavailable; dependency did not complete.'
                publish()
                continue
        directory = root/task['name']
        directory.mkdir()
        task['spec']['directory'] = str(directory)
        try:
            timeout = min(task_timeout, remaining(deadline))
            task['spec']['timeout_seconds'] = timeout
            save(directory/'task.json', task['spec'])
            task.update(run_task([sys.executable, str(Path(__file__).resolve()), '--worker', str(directory/'task.json')],
                                 directory, min(timeout, remaining(deadline))))
        except KeyboardInterrupt:
            task.update(status='processing_failed', error='interrupted')
            task.update(partial_transforms(directory))
            report['interrupted'] = True
            publish()
            break
        except TimeoutError as error:
            task.update(status='not_executed', error=str(error))
            break
        except OSError as error:
            task.update(status='processing_failed', error=str(error))
        publish()
        print(f"{task['name']}: {task['status']}", flush=True)
    publish()
    return root


def worker(spec):
    # Heavy dependencies are imported only in the isolated processing child.
    from vwt_watermark.engine import load_videoseal_engine
    metrics = ProcessMetrics(enabled=spec.get('sample_resources', False) and spec['kind']=='embed')
    deadline = time.perf_counter()+spec['timeout_seconds']
    start = time.perf_counter()
    engine = load_videoseal_engine(Path(spec['model']), device='cpu', experimental_cpu_cache=spec['mode']=='cache',
                                  ffmpeg_threads=4, ffmpeg_filter_threads=1)
    result = {'load_seconds': time.perf_counter()-start, 'profile': engine.profile_id, 'checks': [],
              'model_calls_seconds': None, 'peak_tree_rss_mib': None, 'peak_cpu_one_core_100': None}
    directory, source = Path(spec['directory']), Path(spec['source'])
    if spec.get('transforms_only', False):
        result['checks'] = run_transforms(engine, spec['ffmpeg'], spec['ffprobe'], source, directory,
                                          deadline=deadline, negative=spec['kind']=='negative', trace_id=TRACE)
        save(directory/'results.json', result)
        return
    if spec['kind'] == 'embed':
        output = directory/'marked.mp4'
        with metrics:
            start = time.perf_counter()
            cpu_start = time.process_time()
            engine.embed(source, output, bytes.fromhex(TRACE), ffmpeg=spec['ffmpeg'], ffprobe=spec['ffprobe'])
            result['export_process_cpu_seconds'] = time.process_time()-cpu_start
            result['export_seconds'] = time.perf_counter()-start
        result.update(output=str(output),
                      output_sha256=file_hash(output, deadline))
        command([spec['ffmpeg'], '-v', 'error', '-xerror', '-threads:v', '4', '-i', str(output), '-f', 'null', '-'], 30)
        result['strict_frames'] = count_frames(spec['ffprobe'], output, 30)
        # Count both the fully decoded output and original input, rather than infer success from duration.
        result['frames'] = count_frames(spec['ffprobe'], source, 30)
        if result['strict_frames'] != spec['expected_frames'] or result['frames'] != spec['expected_frames']:
            raise ValueError('Output/input frame count changed.')
    else:
        output = source
    result.update(metrics.result())
    result['quality'] = {'status': 'not_requested' if spec['kind']=='embed' else 'not_applicable'}
    if spec['kind']=='embed' and spec.get('measure_quality', False):
        start = time.perf_counter()
        try:
            result['quality'] = measure_quality(spec['ffmpeg'], source, output,
                                                timeout_seconds=min(30, remaining(deadline)))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            result['quality'] = {'status': 'failed', 'error': str(error)}
            result['checks'].append({'status': 'processing_failed', 'phase': 'quality', 'error': str(error)})
        result['quality']['seconds'] = time.perf_counter()-start
        save(directory/'results.json', result)
    window = min(2., spec['duration_seconds'])
    short = spec.get('short_windows', False)
    positions = sample_positions(spec['duration_seconds'], window) if short or spec['kind']=='embed' else [0.]
    for offset in positions:
        options = dict(ffmpeg=spec['ffmpeg'], ffprobe=spec['ffprobe'], time_span=(offset, window))
        start = time.perf_counter()
        cpu_start = time.process_time()
        if short:
            observation = engine.extract_multi_window(output, **options)
            reading = observation['original_result']
        else:
            reading = engine.extract(output, **options)
        cpu_seconds = time.process_time()-cpu_start
        elapsed = time.perf_counter()-start
        status = classify_reading(reading, TRACE, negative=spec['kind']=='negative')
        extra = {}
        if short:
            ids = observation['additional_trace_ids']
            extra = dict(regular_status=status, additional_trace_ids=ids)
            # A short-only hit cannot rescue a failed regular read. Conflicts veto success.
            if ids and spec['kind']=='negative':
                status = 'unexpected_candidate'
            elif any(identifier != TRACE for identifier in ids):
                status = 'wrong_or_extra'
        result['checks'].append(dict(status=status, offset_seconds=offset, window_seconds=window,
                                     read_seconds=elapsed, read_process_cpu_seconds=cpu_seconds, reading=reading, **extra))
        save(directory/'results.json', result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--checkpoint', type=Path)
    parser.add_argument('--work-dir', type=Path, default=Path('test-media/cpu-cache-comparison'))
    parser.add_argument('--ffmpeg', default='ffmpeg')
    parser.add_argument('--ffprobe', default='ffprobe')
    parser.add_argument('--budget-seconds', type=float, default=600)
    parser.add_argument('--task-timeout', type=float, default=180)
    parser.add_argument('--sample-resources', action='store_true', help='sample embedding process-tree RSS/CPU; requires benchmark extra')
    parser.add_argument('--measure-quality', action='store_true', help='compute PSNR/SSIM after export; shares task budget')
    parser.add_argument('--test-transforms', action='store_true', help='read clipped/compressed/scaled exports and unmarked controls')
    parser.add_argument('--short-windows', action='store_true', help='observe short windows and matched controls')
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.worker:
            worker(json.loads(args.worker.read_text(encoding='utf-8')))
            return 0
        if args.source is None or args.checkpoint is None:
            parser.error('--source and --checkpoint are required.')
        ffmpeg, ffprobe = shutil.which(args.ffmpeg), shutil.which(args.ffprobe)
        if not ffmpeg or not ffprobe:
            parser.error('ffmpeg and ffprobe must be available.')
        root = compare(args.source, args.checkpoint, args.work_dir, ffmpeg, ffprobe,
                       budget_seconds=args.budget_seconds, task_timeout=args.task_timeout,
                       sample_resources=args.sample_resources, measure_quality=args.measure_quality,
                       test_transforms=args.test_transforms, short_windows=args.short_windows)
        print(f'Report directory: {root}', flush=True)
        report = json.loads((root/'results.json').read_text(encoding='utf-8'))
        if report.get('interrupted'):
            return 130
        summary = summarize(report)
        return int(not (summary['all_tasks_completed'] and summary['all_recorded_checks_passed']))
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    raise SystemExit(main())
