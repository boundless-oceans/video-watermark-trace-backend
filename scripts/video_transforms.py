"""Small, bounded video transformations followed by blind watermark readback."""
import json
import math
from pathlib import Path
import subprocess
import time

from vwt_watermark.media import probe_video

CASES = ('clip1', 'crf30', 'scale720')


def planned_checks():
    return [{'case': name, 'status': 'not_executed'} for name in CASES]


def classify_reading(reading, trace_id, *, negative=False):
    """Evaluate candidates while retaining the extractor's uncertain outcome."""
    ids = [match['trace_id'] for match in reading['matches']]
    if ids:
        if negative:
            return 'unexpected_candidate'
        return 'correct' if ids == [trace_id] else 'wrong_or_extra'
    if reading['decode_status'] == 'inconclusive':
        return 'inconclusive'
    return 'no_candidate' if negative else 'not_detected'


def run_transforms(engine, ffmpeg, ffprobe, source, directory, *, deadline,
                   negative=False, trace_id='31f4e1bf'):
    """Keep every planned case, including failures and cases outside the budget."""
    directory = Path(directory)
    checks = planned_checks()

    def publish():
        temporary = directory/'transforms.tmp'
        temporary.write_text(json.dumps(checks, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
        temporary.replace(directory/'transforms.json')

    def remaining():
        value = deadline-time.perf_counter()
        if value <= 0:
            raise TimeoutError('Transformation budget exhausted.')
        return min(30., value)

    def command(args):
        return subprocess.run(args, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=remaining())

    publish()
    try:
        video = probe_video(source, ffprobe, timeout_seconds=remaining())
        duration = video.duration_seconds
        if duration is None or not math.isfinite(duration) or duration <= 0:
            raise ValueError('Transformation source needs a known positive duration.')
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        status = 'not_executed' if isinstance(error, TimeoutError) else 'processing_failed'
        for check in checks:
            check.update(status=status, error=str(error))
        publish()
        return checks

    ratio = min(1., 1280/video.width, 720/video.height)
    width = max(2, int(video.width*ratio)//2*2)
    height = max(2, int(video.height*ratio)//2*2)
    for check in checks:
        try:
            remaining()
        except TimeoutError:
            break
        start = time.perf_counter()
        try:
            length = min(1. if check['case']=='clip1' else 2., duration)
            offset = min(1.52, max(0., duration-length))
            output = directory/(check['case']+'.mp4')
            args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-n', '-xerror',
                    '-threads:v', '4', '-filter_threads', '1', '-protocol_whitelist', 'file',
                    '-ss', str(offset), '-i', str(source), '-map', '0:V:0', '-t', str(length), '-an']
            if check['case']=='scale720':
                args += ['-vf', f'scale={width}:{height}']
            args += ['-c:v', 'libx264', '-threads:v', '4', '-preset', 'veryfast', '-crf', '30',
                     '-pix_fmt', 'yuv420p', str(output)]
            check.update(command=args, output=str(output), offset_seconds=offset, duration_seconds=length)
            command(args)
            command([ffmpeg, '-v', 'error', '-nostdin', '-xerror', '-threads:v', '4',
                     '-protocol_whitelist', 'file', '-i', str(output), '-map', '0:V:0', '-an', '-f', 'null', '-'])
            count = command([ffprobe, '-v', 'error', '-protocol_whitelist', 'file', '-count_frames',
                             '-select_streams', 'v:0', '-show_entries', 'stream=nb_read_frames',
                             '-of', 'default=nw=1:nk=1', str(output)])
            frames = int(count.stdout.strip())
            if frames <= 0:
                raise ValueError('Transformed output has no decoded frames.')
            transformed = probe_video(output, ffprobe, timeout_seconds=remaining())
            read_duration = transformed.duration_seconds
            if read_duration is None or not math.isfinite(read_duration) or read_duration <= 0:
                raise ValueError('Transformed output needs a known positive duration.')
            check.update(frames=frames, width=transformed.width, height=transformed.height,
                         transform_seconds=time.perf_counter()-start)
            remaining()
            read_start = time.perf_counter()
            reading = engine.extract(output, ffmpeg=ffmpeg, ffprobe=ffprobe, time_span=(0., min(2., read_duration)))
            status = classify_reading(reading, trace_id, negative=negative)
            check.update(status=status, read_seconds=time.perf_counter()-read_start, reading=reading)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            check.update(status='processing_failed', error=str(error))
        publish()
    publish()
    return checks
