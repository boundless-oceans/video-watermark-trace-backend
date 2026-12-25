"""Probe videos and stream raw RGB frames through FFmpeg."""

import json
import math
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryFile

from .timeline import VideoTimeline


@dataclass(frozen=True)
class VideoInfo:
    codec: str
    width: int
    height: int
    fps: Fraction
    sample_aspect_ratio: Fraction
    audio_codecs: tuple[str, ...]
    duration_seconds: float | None = None
    container_formats: tuple[str, ...] = ()

    @property
    def frame_bytes(self) -> int:
        return self.width * self.height * 3


def probe_video(path: Path, ffprobe: str, *, timeout_seconds: int = 30) -> VideoInfo:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file",
         "-format_whitelist", "mov,matroska,webm", "-show_entries",
         "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,sample_aspect_ratio,duration"
         ":stream_disposition=attached_pic:stream_side_data=rotation:format=format_name",
         "-of", "json", "-i", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_seconds,
    )
    if result.returncode:
        raise ValueError("Cannot probe the input video. Select an MP4, MOV, MKV or WebM file.")
    metadata = json.loads(result.stdout)
    streams = metadata["streams"]
    video = next((stream for stream in streams if stream.get("codec_type") == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("The input has no video stream.")

    width, height = video["width"], video["height"]
    if width <= 0 or height <= 0:
        raise ValueError("The input has invalid video dimensions.")
    sar_text = video.get("sample_aspect_ratio", "1:1")
    sar = Fraction(sar_text.replace(":", "/")) if sar_text not in {"N/A", "0:1"} else Fraction(1)
    rotation = next((side["rotation"] for side in video.get("side_data_list", ())
                     if "rotation" in side), 0)
    if rotation % 90:
        raise ValueError("Video rotation must be a multiple of 90 degrees.")
    if rotation % 180:
        width, height, sar = height, width, 1 / sar

    # CFR sources keep their exact fractional rate. VFR sources use their average when available.
    for field in ("avg_frame_rate", "r_frame_rate"):
        value = video.get(field, "0/0")
        if value != "0/0" and (fps := Fraction(value)) > 0:
            break
    else:
        raise ValueError("Could not determine the input video frame rate.")

    audio_codecs = tuple(stream["codec_name"] for stream in streams if stream["codec_type"] == "audio")
    try:
        duration = float(video.get("duration", "nan"))
    except (TypeError, ValueError):
        duration = math.nan
    return VideoInfo(video["codec_name"], width + width % 2, height + height % 2, fps, sar, audio_codecs,
                     duration if math.isfinite(duration) and duration > 0 else None,
                     tuple(metadata.get("format", {}).get("format_name", "").split(",")))


def sample_positions(duration: float, window: float) -> list[float]:
    tail = max(0.0, duration - window)
    return [0.0, tail / 2, tail] if tail else [0.0]


@contextmanager
def ffmpeg_process(
    command: list[str], directory: Path | None = None, *, decode: bool,
) -> Iterator[subprocess.Popen]:
    # Use a file for errors so an FFmpeg child cannot block on a full error pipe.
    with TemporaryFile() as errors, subprocess.Popen(
        command, cwd=directory, stderr=errors,
        stdin=subprocess.DEVNULL if decode else subprocess.PIPE,
        stdout=subprocess.PIPE if decode else subprocess.DEVNULL,
    ) as process:
        try:
            try:
                yield process
            except BrokenPipeError:
                if decode:
                    raise
                # The encoder closed stdin early. Read its error below.
                process.wait(timeout=10)
                if not process.returncode:
                    raise RuntimeError("FFmpeg closed the video output stream early.") from None
            if process.wait() != 0:
                errors.seek(max(0, errors.tell() - 4096))
                detail = errors.read().decode("utf-8", errors="replace").strip()
                raise RuntimeError(detail or "FFmpeg could not process the video.")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def validate_thread_limit(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("FFmpeg thread limits must be nonnegative integers (0 means automatic).")


def frame_decoder(
    ffmpeg: str, source: Path, filters: list[str], *, time_span: tuple[float, float] | None = None,
    threads: int = 0, filter_threads: int = 0,
) -> list[str]:
    validate_thread_limit(threads)
    validate_thread_limit(filter_threads)
    thread_options = (["-threads:v", str(threads)] if threads else [])
    thread_options += (["-filter_threads", str(filter_threads)] if filter_threads else [])
    seek, limit = [], []
    if time_span is not None:
        start, duration = time_span
        if not math.isfinite(start) or start < 0 or not math.isfinite(duration) or duration <= 0:
            raise ValueError("Invalid video readback time span.")
        seek = ["-ss", f"{start:.6f}"]
        limit = ["-t", f"{duration:.6f}"]
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
            *thread_options,
            "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm",
            *seek, "-i", str(source), "-map", "0:V:0", "-vf", ",".join(filters),
            "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", *limit, "-"]


def clock_filter_option(ffmpeg: str) -> str:
    """FFmpeg 6 reads the timeline from a file using the older option."""
    version = subprocess.run([ffmpeg, "-version"], capture_output=True, check=True,
                             timeout=10).stdout.split()
    if len(version) >= 3 and version[2].lstrip(b"n").startswith((b"5.", b"6.")):
        return "-filter_script:v"
    return "-/filter:v"


def video_encoder(
    ffmpeg: str, source: Path, output: Path, video: VideoInfo, *, threads: int = 0, filter_threads: int = 0,
    timeline: VideoTimeline | None = None,
) -> list[str]:
    validate_thread_limit(threads)
    validate_thread_limit(filter_threads)
    filter_options = ["-filter_threads", str(filter_threads)] if filter_threads else []
    codec_options = ["-threads:v", str(threads)] if threads else []
    audio_options = []
    for index, codec in enumerate(video.audio_codecs):
        if timeline is not None and "matroska" in video.container_formats and codec == "aac":
            # Decode Matroska's AAC skip/discard metadata before muxing MP4.
            # Silence up to the original audio start keeps the new AAC priming at zero.
            audio_options.extend((f"-c:a:{index}", "aac", f"-filter:a:{index}", "aresample=async=1:first_pts=0"))
        else:
            audio_options.extend((f"-c:a:{index}", "copy" if codec == "aac" else "aac"))
    filters = ["-vf", f"setsar={video.sample_aspect_ratio}"]
    input_options, timestamp_options = [], []
    if timeline is not None:
        clock = output.parent / "frame-clock.txt"
        timeline.write_filter(clock, video.sample_aspect_ratio)
        filters = [clock_filter_option(ffmpeg), clock.name]
        input_options = ["-copyts"]
        # Without B frames the final encoded packet is the last displayed frame.
        final_frame = len(timeline.timestamps) - 1
        timestamp_options = [
            "-fps_mode", "passthrough", "-enc_time_base", f"1/{timeline.timescale}",
            "-video_track_timescale", str(timeline.timescale), "-avoid_negative_ts", "disabled", "-bf", "0",
            "-bsf:v", f"setts=pts=PTS:dts=DTS:duration='if(eq(N,{final_frame}),{timeline.last_duration},DURATION)'",
        ]
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
            *filter_options, *input_options,
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-video_size", f"{video.width}x{video.height}", "-framerate", str(video.fps), "-i", "-",
            "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm", "-i", str(source),
            "-map", "0:v:0", "-map", "1:a?", *audio_options,
            *filters, "-c:v", "libx264", "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", *codec_options, *timestamp_options, str(output)]
