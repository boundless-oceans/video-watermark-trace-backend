"""Run the local SQLite-backed video extraction worker."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter, sleep

from vwt_watermark.result import ExtractResult

from .config import Settings, load_settings
from .jobs import (
    JobError,
    claim_extraction,
    finish_extraction,
    initialize_jobs,
    requeue_interrupted_extractions,
)


@contextmanager
def worker_lock(data_dir: Path) -> Iterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    # The handle stays open while the worker runs. The OS releases the lock on exit.
    with (data_dir / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("Unable to lock the data directory. Check for another running worker.") from error
        yield


def log_event(event: str, *, level: str = "INFO", **details: str | int | None) -> None:
    print(json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "level": level,
        "component": "worker",
        "event": event,
        **details,
    }), file=sys.stderr, flush=True)


def run_worker(settings: Settings, *, once: bool) -> None:
    if settings.videoseal_model is None:
        raise ValueError("Set videoseal_model in config.yml or set VWT_VIDEOSEAL_MODEL.")
    ffmpeg, ffprobe = shutil.which(settings.ffmpeg), shutil.which(settings.ffprobe)
    if ffmpeg is None or ffprobe is None:
        raise ValueError("Check the ffmpeg and ffprobe paths in config.yml.")
    try:
        import torch
    except ImportError:
        raise RuntimeError('Install the watermark dependencies with pip install -e ".[watermark]".') from None

    from vwt_watermark.extract import extract_video_with_model
    from vwt_watermark.videoseal import load_model

    with worker_lock(settings.data_dir):
        torch.set_num_threads(min(4, torch.get_num_threads()))
        model = load_model(settings.videoseal_model)
        initialize_jobs(settings.data_dir)
        recovered = requeue_interrupted_extractions(settings.data_dir)
        log_event("ready", recovered_jobs=recovered)
        while True:
            job = claim_extraction(settings.data_dir)
            if job is None:
                if once:
                    return
                sleep(0.5)
                continue

            start = perf_counter()
            log_event("job_started", job_id=job.job_id, type="extract", status="running")
            outcome: ExtractResult | JobError
            try:
                if job.source is None:
                    raise FileNotFoundError
                outcome = extract_video_with_model(
                    job.source, model, ffmpeg=ffmpeg, ffprobe=ffprobe,
                    probe_timeout_seconds=settings.probe_timeout_seconds,
                )
            except FileNotFoundError:
                outcome = JobError(code="asset_not_found", message="任务素材不可用，请重新上传。")
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                outcome = JobError(code="processing_failed", message="无法处理待查视频，请核对视频文件后重试。")

            status = finish_extraction(settings.data_dir, job.job_id, outcome)
            error_code = outcome.code if isinstance(outcome, JobError) else None
            log_event("job_finished", level="ERROR" if error_code else "INFO", job_id=job.job_id,
                      type="extract", status=status, error_code=error_code,
                      duration_ms=round((perf_counter() - start) * 1000))
            if once:
                return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="process at most one queued extraction and exit")
    args = parser.parse_args()
    try:
        run_worker(load_settings(), once=args.once)
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"vwt-worker: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
