"""Run the local SQLite-backed watermark job worker."""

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
from typing import TYPE_CHECKING

from vwt_watermark.result import ExtractResult

from .config import Settings, load_settings
from .exports import export_path
from .jobs import (
    ClaimedJob,
    JobError,
    claim_job,
    finish_export,
    finish_job,
    initialize_jobs,
    requeue_interrupted_jobs,
)

if TYPE_CHECKING:
    import torch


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


def prepare_export(
    job: ClaimedJob, settings: Settings, model: "torch.jit.ScriptModule", *, ffmpeg: str, ffprobe: str,
    cuda_model: "torch.jit.ScriptModule | None" = None,
) -> JobError | None:
    from vwt_watermark.embed import embed_video_with_model

    if job.source is None:
        raise FileNotFoundError
    if job.trace_id is None:
        return JobError(code="trace_unavailable", message="导出任务缺少预留水印编号，请重新提交。")

    output = export_path(settings.data_dir, job.job_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    # A running job may have a file left behind before its export record was committed.
    output.unlink(missing_ok=True)
    visible = f"{settings.visible_watermark_text} | {job.trace_id}" if job.visible_watermark else None
    verified = False
    try:
        embed_video_with_model(
            job.source, output, bytes.fromhex(job.trace_id), model if cuda_model is None else cuda_model,
            ffmpeg=ffmpeg, ffprobe=ffprobe, visible_text=visible,
            probe_timeout_seconds=settings.probe_timeout_seconds, use_cuda=cuda_model is not None,
        )
        verified, method = verify_export_watermark(output, model, job.trace_id, settings,
                                                  ffmpeg=ffmpeg, ffprobe=ffprobe)
        log_event("export_watermark_readback", job_id=job.job_id, method=method,
                  outcome="verified" if verified else "rejected")
        if not verified:
            return JobError(code="watermark_verification_failed", message="成品水印回读校验失败，请重新导出。")
        return None
    finally:
        if not verified:
            output.unlink(missing_ok=True)


def verify_export_watermark(
    output: Path, model: "torch.jit.ScriptModule", trace_id: str, settings: Settings,
    *, ffmpeg: str, ffprobe: str,
) -> tuple[bool, str]:
    from vwt_watermark.extract import WINDOW_SECONDS, extract_video_with_model
    from vwt_watermark.media import probe_video, sample_positions

    timeout = settings.probe_timeout_seconds
    minimum = settings.export_sample_min_seconds
    video = probe_video(output, ffprobe, timeout_seconds=timeout) if minimum else None
    duration = video.duration_seconds if video else None
    method = "full"
    if duration is not None and duration >= max(minimum, 3 * WINDOW_SECONDS):
        method = "full_fallback"
        try:
            for offset in sample_positions(duration, WINDOW_SECONDS):
                sample = extract_video_with_model(output, model, ffmpeg=ffmpeg, ffprobe=ffprobe, video=video,
                                                  time_span=(offset, WINDOW_SECONDS))
                if [match["trace_id"] for match in sample["matches"]] != [trace_id]:
                    break
            else:
                return True, "sampled"
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass

    full = extract_video_with_model(output, model, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                   probe_timeout_seconds=timeout, video=video)
    return any(match["trace_id"] == trace_id for match in full["matches"]), method


def select_cuda_model(settings: Settings, checkpoint: Path) -> "torch.jit.ScriptModule | None":
    if settings.videoseal_device == "cpu":
        return None

    import torch

    from vwt_watermark.videoseal import load_cuda_embedding_model

    if torch.version.cuda is None:
        log_event("cuda_unavailable", reason="pytorch_without_cuda")
        return None
    try:
        if torch.cuda.is_available():
            return load_cuda_embedding_model(checkpoint)
    except (OSError, ValueError, RuntimeError, torch.jit.Error) as error:
        log_event("cuda_fallback", level="WARNING", reason="initialization_failed",
                  error_type=type(error).__name__)
        return None
    log_event("cuda_unavailable", reason="cuda_not_visible")
    return None


def run_worker(settings: Settings, *, once: bool) -> None:
    if settings.videoseal_model is None:
        raise ValueError("Set videoseal_model in config.yml or set VWT_VIDEOSEAL_MODEL.")
    ffmpeg, ffprobe = shutil.which(settings.ffmpeg), shutil.which(settings.ffprobe)
    if ffmpeg is None or ffprobe is None:
        raise ValueError("Check the ffmpeg and ffprobe paths in config.yml.")
    ffmpeg, ffprobe = str(Path(ffmpeg).resolve()), str(Path(ffprobe).resolve())
    try:
        import torch
    except ImportError:
        raise RuntimeError('Install the watermark dependencies with pip install -e ".[watermark]".') from None

    from vwt_watermark.extract import extract_video_with_model
    from vwt_watermark.videoseal import CudaEmbeddingError, load_model

    with worker_lock(settings.data_dir):
        torch.set_num_threads(min(4, torch.get_num_threads()))
        model = load_model(settings.videoseal_model)
        cuda_model = select_cuda_model(settings, settings.videoseal_model)
        initialize_jobs(settings.data_dir)
        recovered = requeue_interrupted_jobs(settings.data_dir)
        log_event("ready", recovered_jobs=recovered, videoseal_device=settings.videoseal_device,
                  embedding_device="cpu" if cuda_model is None else "cuda")
        while True:
            job = claim_job(settings.data_dir)
            if job is None:
                if once:
                    return
                sleep(0.5)
                continue

            start = perf_counter()
            log_event("job_started", job_id=job.job_id, type=job.type, status="running")
            outcome: ExtractResult | JobError | None
            try:
                if job.type == "embed":
                    try:
                        outcome = prepare_export(job, settings, model, ffmpeg=ffmpeg, ffprobe=ffprobe,
                                                 cuda_model=cuda_model)
                    except CudaEmbeddingError as error:
                        cuda_model = None
                        log_event("cuda_fallback", level="WARNING", job_id=job.job_id, reason="embedding_failed",
                                  error_type=type(error.__cause__ or error).__name__)
                        outcome = prepare_export(job, settings, model, ffmpeg=ffmpeg, ffprobe=ffprobe)
                elif job.source is None:
                    raise FileNotFoundError
                else:
                    outcome = extract_video_with_model(
                        job.source, model, ffmpeg=ffmpeg, ffprobe=ffprobe,
                        probe_timeout_seconds=settings.probe_timeout_seconds,
                    )
            except FileNotFoundError:
                outcome = JobError(code="asset_not_found", message="任务素材不可用，请重新上传。")
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                outcome = JobError(code="processing_failed", message="无法处理任务视频，请核对视频文件后重试。")

            if outcome is None:
                status = finish_export(settings.data_dir, job, settings.artifact_retention_hours)
            else:
                status = finish_job(settings.data_dir, job, outcome)
            error_code = outcome.code if isinstance(outcome, JobError) else None
            log_event("job_finished", level="ERROR" if error_code else "INFO", job_id=job.job_id,
                      type=job.type, status=status, error_code=error_code,
                      duration_ms=round((perf_counter() - start) * 1000))
            if once:
                return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="process at most one queued job and exit")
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
