"""Compute frame-index-aligned 8-bit YUV420P PSNR/SSIM with local FFmpeg."""
import math
import re
import subprocess
import time


def measure_quality(ffmpeg, source, output, *, timeout_seconds=30):
    if (isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0):
        raise ValueError('Quality budget must be finite positive seconds.')
    deadline = time.perf_counter()+timeout_seconds
    values = {}
    for metric, label in (('psnr', 'average'), ('ssim', 'All')):
        timeout = deadline-time.perf_counter()
        if timeout <= 0:
            raise TimeoutError('Quality budget exhausted.')
        # Compare frame N to frame N; do not stretch geometry or retain last frames.
        graph = (f'[0:v:0]settb=AVTB,setpts=N/TB,format=yuv420p[reference];'
                 f'[1:v:0]settb=AVTB,setpts=N/TB,format=yuv420p[marked];'
                 f'[reference][marked]{metric}=shortest=1:repeatlast=0')
        args = [str(ffmpeg), '-hide_banner', '-nostdin', '-xerror', '-filter_complex_threads', '1',
                '-threads:v', '4', '-protocol_whitelist', 'file', '-i', str(source),
                '-threads:v', '4', '-protocol_whitelist', 'file', '-i', str(output),
                '-lavfi', graph, '-an', '-fps_mode', 'passthrough', '-f', 'null', '-']
        result = subprocess.run(args, check=True, capture_output=True, text=True, encoding='utf-8',
                                errors='replace', stdin=subprocess.DEVNULL, timeout=timeout)
        matches = re.findall(rf'\b{label}:([^\s]+)', result.stderr)
        if not matches:
            raise ValueError(f'FFmpeg did not report {metric}.')
        token = matches[-1]
        value = float(token)
        if metric == 'psnr' and token.lower() in ('inf', '+inf'):
            values.update(psnr_db=None, psnr_identical=True)
        elif not math.isfinite(value) or (metric == 'psnr' and value < 0) or (metric == 'ssim' and not -1 <= value <= 1):
            raise ValueError(f'FFmpeg reported invalid {metric}.')
        elif metric == 'psnr':
            values.update(psnr_db=value, psnr_identical=False)
        else:
            values['ssim'] = value
    return dict(status='measured', pixel_format='yuv420p', alignment='frame_index', **values)
