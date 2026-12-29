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
from vwt_watermark.profile import verify_checkpoint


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
            subprocess.run([tools["ffmpeg"], "-v", "error", "-nostdin", "-f", "lavfi",
                            "-i", "color=s=320x240:d=0.1", "-vf", overlay, "-fps_mode", "passthrough",
                            "-frames:v", "1", "-c:v", "libx264", "-f", "null", "-"],
                           cwd=tmp, check=True, capture_output=True, timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("api", "worker"))
    role = parser.parse_args().role
    try:
        settings = load_settings()
    except ValueError:
        print("请检查 VWT_CONFIG 和配置文件内容", file=sys.stderr)
        return 1
    try:
        check(settings, role)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"{role} 预检失败", str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
              "请检查目录权限、依赖及 FFmpeg 功能", file=sys.stderr)
        return 1
    print(f"{role} 预检通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
