"""Validate local-account Linux deployments without opening the production database."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from vwt_api.config import load_settings
from vwt_api.recordings import validate_recordings_root
from vwt_watermark.media import probe_video, video_encoder
from vwt_watermark.profile import verify_checkpoint
from vwt_watermark.timeline import VideoTimeline, probe_timeline


def check_timeline(directory, tools):
    """Exercise both clock encodings, including a nonzero start and short final frame."""
    source = directory / "source.mp4"
    video = probe_video(source, tools["ffprobe"], timeout_seconds=10)
    for name, clock in (("variable", VideoTimeline(1000, (0, 40, 120), 40)),
                        ("constant", VideoTimeline(30000, (9000, 10001, 11002), 17))):
        output = directory / f"{name}.mp4"
        command = video_encoder(tools["ffmpeg"], source, output, video,
                                threads=1, filter_threads=1, timeline=clock)
        subprocess.run(command, cwd=directory, input=bytes(video.frame_bytes * len(clock.timestamps)),
                       check=True, capture_output=True, timeout=15)
        if probe_timeline(output, tools["ffprobe"], timeout_seconds=10) != clock:
            raise ValueError(f"{name} 帧时间戳或末帧时长不一致")


def check(settings, role):
    if settings.auth_mode != "local" or any(
        key in os.environ for key in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN")
    ):
        raise ValueError("需要 local 认证，请移除开发令牌")
    if not settings.recordings_root or not settings.recordings_root.is_absolute():
        raise ValueError("请配置录像库绝对路径")
    root = validate_recordings_root(settings.data_dir, settings.recordings_root)
    for directory in (settings.data_dir, root):
        with TemporaryDirectory(dir=directory):
            pass
    tools = {}
    for name in ("ffprobe", "ffmpeg"):
        tool = shutil.which(getattr(settings, name))
        if not tool:
            raise ValueError(f"找不到 {name}")
        tools[name] = str(Path(tool).resolve())
        subprocess.run([tool, "-version"], check=True, capture_output=True, timeout=10)
    if role == "worker":
        for name in ("videoseal_model", "visible_watermark_font"):
            path = getattr(settings, name)
            if not path or not path.is_absolute() or not path.is_file() or not os.access(path, os.R_OK):
                raise ValueError(f"请核对 {name} 文件路径和读取权限")
        with settings.videoseal_model.open("rb") as checkpoint:
            try:
                verify_checkpoint(checkpoint)
            except ValueError as exc:
                raise ValueError("videoseal_model 校验失败，请检查 y_256b_img.jit 版本与文件完整性") from exc
        with TemporaryDirectory() as tmp:
            from vwt_watermark.embed import visible_filter
            overlay = visible_filter(Path(tmp), "导出签发", settings.visible_watermark_font)
            try:
                subprocess.run([tools["ffmpeg"], "-v", "error", "-nostdin", "-f", "lavfi",
                                "-i", "color=s=320x240:d=0.1", "-vf", overlay, "-fps_mode", "passthrough",
                                "-frames:v", "1", "-c:v", "libx264", "source.mp4"],
                               cwd=tmp, check=True, capture_output=True, timeout=15)
            except subprocess.SubprocessError as exc:
                raise ValueError("合成视频失败，请检查 drawtext、字体、fps_mode 和 libx264") from exc
            try:
                check_timeline(Path(tmp).resolve(), tools)
            except (ValueError, subprocess.SubprocessError) as exc:
                raise ValueError("录像时间戳测试失败，请核对 FFprobe、FFmpeg 滤镜脚本和 setts 支持") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("api", "worker", "all"), nargs="?", default="all",
                        help="默认依次检查 API 和 Worker")
    requested = parser.parse_args().role
    try:
        settings = load_settings()
    except ValueError:
        print("请检查 VWT_CONFIG 和配置文件内容", file=sys.stderr)
        return 1
    for role in (("api", "worker") if requested == "all" else (requested,)):
        try:
            check(settings, role)
        except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"{role} 预检失败", str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                  "请检查目录权限、依赖及 FFmpeg 功能", file=sys.stderr)
            return 1
        print(f"{role} 预检通过", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
