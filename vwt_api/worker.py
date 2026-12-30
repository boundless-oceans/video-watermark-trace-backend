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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, process_time, sleep

from vwt_watermark.result import ExtractResult
from vwt_watermark.progress import observer, report_batch
from vwt_watermark.engine import CpuRetryRequired, WatermarkEngine, load_videoseal_engine
from vwt_watermark.payload import TRACE_BYTES
from vwt_watermark.profile import LEGACY_PROFILE, EXPERIMENTAL_CPU_CACHE_PROFILE

from . import nvr_jobs
from .assets import prepare_media
from .config import Settings, load_settings
from .errors import ApiError
from .exports import export_path
from .jobs import (
    ClaimedJob,
    ExportCancelled,
    cancelled_error,
    update_export_progress,
    JobError,
    JobExtractResult,
    claim_job,
    finish_export,
    finish_job,
    initialize_jobs,
    requeue_interrupted_jobs,
)
from .playback import PlaybackUnavailable, get_playback_session
from .playback_jobs import (
    ClaimedPlaybackJob, claim_playback_job, fail_playback_job, finish_playback_job, playback_path,
    requeue_playback_jobs,
)
from .recordings import RecordingUnavailable, initialize_recordings, open_playback_recording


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


def _stage_times(started: float, cpu_started: float) -> dict[str, int]:
    return {"duration_ms": round((perf_counter() - started) * 1000),
            "process_cpu_ms": round((process_time() - cpu_started) * 1000)}


def visible_stamp(prefix: str, trace_id: str, reserved_at: str, action: str) -> str:
    """Use the same instant as issued_at, even after queue delays or retries."""
    issued = datetime.fromisoformat(reserved_at.replace("Z", "+00:00"))
    if issued.tzinfo is None:
        raise ValueError("Missing time zone on trace reservation.")
    beijing = issued.astimezone(timezone(timedelta(hours=8)))
    return f"{prefix} | {trace_id}\n{action}签发 {beijing:%Y-%m-%d %H:%M:%S} 北京时间"


def tracked_export(job, settings, engine, **tools):
    started = monotonic()
    last = started
    checking = False

    def update(done: int, total: int | None) -> None:
        nonlocal last, checking
        now = monotonic()
        if now - last < 1 and (done or checking):
            return
        last = now
        checking = done == 0
        progress, eta = None, None
        if checking:
            progress = 95
        elif total:
            progress = min(94, done * 95 // total)
            eta = max(0, round((now - started) * (total - done) / done))
        update_export_progress(settings.data_dir, job.job_id, progress, eta)

    token = observer.set(update)
    try:
        return prepare_export(job, settings, engine, **tools)
    finally:
        observer.reset(token)


def prepare_export(
    job: ClaimedJob, settings: Settings, engine: WatermarkEngine, *, ffmpeg: str, ffprobe: str,
) -> JobError | None:
    if job.source is None:
        raise FileNotFoundError
    if job.trace_id is None or (job.visible_watermark and not job.reserved_at):
        return JobError(code="trace_unavailable", message="导出任务缺少预留水印编号，请重新提交。")

    output = export_path(settings.data_dir, job.job_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    # A running job may have a file left behind before its export record was committed.
    output.unlink(missing_ok=True)
    visible = (visible_stamp(settings.visible_watermark_text, job.trace_id, job.reserved_at, "导出")
               if job.visible_watermark and job.reserved_at else None)
    verified = False
    try:
        log_event("embedding_started", job_id=job.job_id, watermark_profile=job.watermark_profile,
                  embedding_device=engine.embedding_device)
        started, cpu_started = perf_counter(), process_time()
        engine.embed(
            job.source, output, bytes.fromhex(job.trace_id),
            ffmpeg=ffmpeg, ffprobe=ffprobe, visible_text=visible,
            font_file=settings.visible_watermark_font if visible else None,
            probe_timeout_seconds=settings.probe_timeout_seconds,
            preserve_timestamps=job.historical_recording,
        )
        log_event("embedding_finished", job_id=job.job_id, watermark_profile=job.watermark_profile,
                  embedding_device=engine.embedding_device, **_stage_times(started, cpu_started))
        started, cpu_started = perf_counter(), process_time()
        report_batch(0, None)
        verified, method = verify_export_watermark(output, engine, job.trace_id, settings,
                                                   ffmpeg=ffmpeg, ffprobe=ffprobe)
        log_event("export_watermark_readback", job_id=job.job_id, method=method,
                  outcome="verified" if verified else "rejected",
                  **_stage_times(started, cpu_started))
        if not verified:
            return JobError(code="watermark_verification_failed", message="成品水印回读校验失败，请重新导出。")
        return None
    finally:
        if not verified:
            output.unlink(missing_ok=True)


@contextmanager
def prepare_playback_copy(
    session_id: str, account_id: str, trace_id: str, settings: Settings, engine: WatermarkEngine,
    *, reserved_at: str, ffmpeg: str, ffprobe: str,
) -> Iterator[Path]:
    """Yield a verified private MP4 for use within a playback worker step."""
    payload = bytes.fromhex(trace_id)
    if len(payload) != TRACE_BYTES or payload.hex() != trace_id:
        raise ValueError("Invalid playback trace ID.")
    root = settings.recordings_root
    if root is None:
        raise PlaybackUnavailable("Recording directory unavailable.")
    working = settings.data_dir / "playback"
    working.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=working) as directory:
        staging = Path(directory)
        source = open_playback_recording(settings.data_dir, root, session_id, account_id)
        media = prepare_media(source, staging, settings)
        output = staging / "marked.mp4"
        started, cpu_started = perf_counter(), process_time()
        engine.embed(media.path, output, payload, ffmpeg=ffmpeg, ffprobe=ffprobe,
                     font_file=settings.visible_watermark_font,
                     visible_text=visible_stamp(settings.visible_watermark_text, trace_id, reserved_at, "调阅"),
                     probe_timeout_seconds=settings.probe_timeout_seconds, preserve_timestamps=True)
        log_event("playback_embedding_finished", session_id=session_id,
                  **_stage_times(started, cpu_started))
        started, cpu_started = perf_counter(), process_time()
        verified, method = verify_export_watermark(output, engine, trace_id, settings, ffmpeg=ffmpeg, ffprobe=ffprobe)
        log_event("playback_watermark_readback", session_id=session_id, method=method,
                  outcome="verified" if verified else "rejected",
                  **_stage_times(started, cpu_started))
        if not verified:
            raise RuntimeError("Playback watermark verification failed.")
        get_playback_session(settings.data_dir, session_id, account_id)
        yield output


def verify_export_watermark(
    output: Path, engine: WatermarkEngine, trace_id: str, settings: Settings,
    *, ffmpeg: str, ffprobe: str,
) -> tuple[bool, str]:
    from vwt_watermark.media import probe_video, sample_positions

    def matches_only_expected(result: ExtractResult) -> bool:
        # Investigation can report multiple IDs, but a published copy must identify one source.
        return {match["trace_id"] for match in result["matches"]} == {trace_id}

    window_seconds = engine.window_seconds
    timeout = settings.probe_timeout_seconds
    minimum = settings.export_sample_min_seconds
    video = probe_video(output, ffprobe, timeout_seconds=timeout) if minimum else None
    duration = video.duration_seconds if video else None
    method = "full"
    if duration is not None and duration >= max(minimum, 3 * window_seconds):
        method = "full_fallback"
        expanded = False
        wider = 2 * window_seconds
        # Keep the three regions disjoint even if all three need a retry.
        retry_offsets = (sample_positions(duration, wider)
                         if settings.export_expand_inconclusive and duration >= 3 * wider else [])
        try:
            for index, offset in enumerate(sample_positions(duration, window_seconds)):
                sample = engine.extract(output, ffmpeg=ffmpeg, ffprobe=ffprobe, video=video,
                                        time_span=(offset, window_seconds))
                if retry_offsets and not sample["matches"] and sample["decode_status"] == "inconclusive":
                    expanded = True
                    sample = engine.extract(output, ffmpeg=ffmpeg, ffprobe=ffprobe, video=video,
                                            time_span=(retry_offsets[index], wider))
                if not sample["matches"]:
                    break
                if not matches_only_expected(sample):
                    # Full-scan windows can miss an ID already decoded by a targeted seek.
                    return False, "sample_conflict"
            else:
                return True, "sampled_expanded" if expanded else "sampled"
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass

    full = engine.extract(output, ffmpeg=ffmpeg, ffprobe=ffprobe,
                          probe_timeout_seconds=timeout, video=video)
    return matches_only_expected(full), method


def process_playback_job(
    job: ClaimedPlaybackJob, settings: Settings, engine: WatermarkEngine, *, ffmpeg: str, ffprobe: str,
) -> None:
    data_dir = settings.data_dir
    start = perf_counter()
    log_event("job_started", job_id=job.job_id, session_id=job.session_id, type="playback",
              status="running", watermark_profile=engine.profile_id)
    error_code = None
    published = False
    try:
        playback_path(data_dir, job.job_id).unlink(missing_ok=True)
        for attempt in range(2):
            try:
                with prepare_playback_copy(job.session_id, job.account_id, job.trace_id, settings, engine,
                                           reserved_at=job.reserved_at,
                                           ffmpeg=ffmpeg, ffprobe=ffprobe) as verified:
                    finish_playback_job(data_dir, job, verified)
                    published = True
                break
            except CpuRetryRequired as error:
                if attempt:
                    raise
                log_event("cuda_fallback", level="WARNING", job_id=job.job_id, session_id=job.session_id,
                          reason="embedding_failed",
                          error_type=type(error.__cause__ or error).__name__)
    except (PlaybackUnavailable, RecordingUnavailable):
        error_code = "playback_unavailable"
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, ApiError):
        if published:
            log_event("playback_cleanup_failed", level="WARNING", job_id=job.job_id, session_id=job.session_id)
        else:
            error_code = "processing_failed"
    if error_code is not None:
        fail_playback_job(data_dir, job, error_code)
    log_event("job_finished", level="ERROR" if error_code else "INFO", job_id=job.job_id,
              session_id=job.session_id, type="playback", status="failed" if error_code else "succeeded",
              error_code=error_code,
              watermark_profile=engine.profile_id, duration_ms=round((perf_counter() - start) * 1000))


def run_worker(settings: Settings, *, once: bool) -> None:
    if settings.videoseal_model is None:
        raise ValueError("Set videoseal_model in config.yml or set VWT_VIDEOSEAL_MODEL.")
    ffmpeg, ffprobe = shutil.which(settings.ffmpeg), shutil.which(settings.ffprobe)
    if ffmpeg is None or ffprobe is None:
        raise ValueError("Check the ffmpeg and ffprobe paths in config.yml.")
    ffmpeg, ffprobe = str(Path(ffmpeg).resolve()), str(Path(ffprobe).resolve())
    with worker_lock(settings.data_dir):
        default_engine = load_videoseal_engine(settings.videoseal_model, device=settings.videoseal_device,
                                              on_event=log_event, ffmpeg_threads=settings.ffmpeg_threads,
                                              ffmpeg_filter_threads=settings.ffmpeg_filter_threads)
        engines: dict[str, WatermarkEngine] = {default_engine.profile_id: default_engine}
        initialize_jobs(settings.data_dir)
        initialize_recordings(settings.data_dir)
        nvr_jobs.initialize(settings.data_dir)
        recovered_imports = nvr_jobs.recover(settings.data_dir)
        recovered = requeue_interrupted_jobs(settings.data_dir)
        recovered_playback = requeue_playback_jobs(settings.data_dir)
        log_event("ready", recovered_jobs=recovered, videoseal_device=settings.videoseal_device,
                  recovered_playback_jobs=recovered_playback,
                  recovered_nvr_jobs=recovered_imports,
                  configured_embed_profile=settings.embed_watermark_profile,
                  embedding_device=default_engine.embedding_device,
                  torch_threads=getattr(sys.modules.get("torch"), "get_num_threads", lambda: None)(),
                  supported_watermark_profiles=",".join((LEGACY_PROFILE.profile_id,
                                                        EXPERIMENTAL_CPU_CACHE_PROFILE.profile_id)),
                  ffmpeg_threads=settings.ffmpeg_threads,
                  ffmpeg_filter_threads=settings.ffmpeg_filter_threads)
        prefer_playback = False
        prefer_import = False
        while True:
            if prefer_import and nvr_jobs.process_next(settings):
                prefer_import = False
                continue
            playback = claim_playback_job(settings.data_dir) if prefer_playback else None
            job = claim_job(settings.data_dir) if playback is None else None
            if job is None and playback is None and not prefer_playback:
                playback = claim_playback_job(settings.data_dir)
            if playback is not None:
                prefer_import = True
                process_playback_job(playback, settings, default_engine, ffmpeg=ffmpeg, ffprobe=ffprobe)
                if once:
                    return
                prefer_playback = False
                continue
            if job is None:
                if not prefer_import and nvr_jobs.process_next(settings):
                    if once:
                        return
                    continue
                prefer_import = False
                if once:
                    return
                sleep(0.5)
                continue

            prefer_playback = True
            prefer_import = True
            start = perf_counter()
            log_event("job_started", job_id=job.job_id, type=job.type, status="running",
                      watermark_profile=job.watermark_profile)
            outcome: ExtractResult | JobError | None
            try:
                engine = engines.get(job.watermark_profile)
                if engine is None and job.watermark_profile == EXPERIMENTAL_CPU_CACHE_PROFILE.profile_id:
                    # Share weights only; VideoSealEngine creates a new cache for every embed call.
                    engine = default_engine.cpu_cache_variant()
                    engines[job.watermark_profile] = engine
                if engine is None:
                    outcome = JobError(code="watermark_profile_unavailable",
                                       message="当前执行器不支持任务记录的水印版本，请核对部署版本。")
                elif job.type == "embed":
                    try:
                        outcome = tracked_export(job, settings, engine, ffmpeg=ffmpeg, ffprobe=ffprobe)
                    except CpuRetryRequired as error:
                        if job.watermark_profile != LEGACY_PROFILE.profile_id:
                            raise
                        log_event("cuda_fallback", level="WARNING", job_id=job.job_id, reason="embedding_failed",
                                  error_type=type(error.__cause__ or error).__name__)
                        outcome = tracked_export(job, settings, engine, ffmpeg=ffmpeg, ffprobe=ffprobe)
                elif job.source is None:
                    raise FileNotFoundError
                elif job.experimental_review:
                    if engine is not default_engine:
                        raise ValueError("Unsupported review profile.")
                    report = default_engine.extract_multi_window(
                        job.source, ffmpeg=ffmpeg, ffprobe=ffprobe, window_times=True,
                        probe_timeout_seconds=settings.probe_timeout_seconds,
                    )
                    original = report["original_result"]
                    intervals = report.get("review_intervals")
                    expected = {match["trace_id"] for match in original["matches"]}
                    expected.update(report["additional_trace_ids"])
                    if intervals is None or {span["trace_id"] for span in intervals} != expected:
                        raise ValueError("Incomplete review timestamps.")
                    outcome = JobExtractResult(
                        decode_status=original["decode_status"], matches=original["matches"],
                        review={"research_only": True, "additional_trace_ids": report["additional_trace_ids"],
                                "review_intervals": intervals},
                    )
                else:
                    outcome = engine.extract(
                        job.source, ffmpeg=ffmpeg, ffprobe=ffprobe,
                        probe_timeout_seconds=settings.probe_timeout_seconds,
                    )
            except ExportCancelled:
                outcome = cancelled_error()
            except FileNotFoundError:
                outcome = JobError(code="asset_not_found", message="任务素材不可用，请重新上传。")
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                outcome = JobError(code="processing_failed", message="无法处理任务视频，请核对视频文件后重试。")

            if outcome is None:
                try:
                    status = finish_export(settings.data_dir, job, settings.artifact_retention_hours)
                    if status == "failed":
                        outcome = cancelled_error()
                except OSError:
                    outcome = JobError(code="processing_failed", message="导出成品校验失败，请重新导出。")
                    status = finish_job(settings.data_dir, job, outcome)
                    try:
                        export_path(settings.data_dir, job.job_id).unlink(missing_ok=True)
                    except OSError:
                        log_event("export_cleanup_failed", level="WARNING", job_id=job.job_id)
            else:
                status = finish_job(settings.data_dir, job, outcome)
            error_code = outcome.code if isinstance(outcome, JobError) else None
            log_event("job_finished", level="ERROR" if error_code else "INFO", job_id=job.job_id,
                      type=job.type, status=status, error_code=error_code,
                      watermark_profile=job.watermark_profile,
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
