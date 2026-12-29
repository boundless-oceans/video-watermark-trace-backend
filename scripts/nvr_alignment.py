"""Compare the relative start of two short, overlapping local NVR clips."""
import argparse
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import re
import subprocess


@dataclass(frozen=True)
class Frames:
    pts: tuple[Fraction, ...]
    hashes: tuple[str, ...]


def parse_frames(output: str) -> Frames:
    scale = None
    times, hashes = [], []
    for line in output.splitlines():
        if line.startswith("#tb 0:"):
            scale = Fraction(line.split(":", 1)[1].strip())
        if not line or line.startswith("#"):
            continue
        fields = [part.strip() for part in line.split(",")]
        if (not scale or scale < 0 or len(fields) != 6 or fields[0] != "0"
                or not re.fullmatch("[0-9a-f]{64}", fields[-1])):
            raise ValueError("无法解析视频帧或时间基准。")
        pts = int(fields[2]) * scale
        if times and pts <= times[-1]:
            raise ValueError("视频帧时间戳没有严格递增。")
        times.append(pts)
        hashes.append(fields[-1])
    if not times or len(times) > 3000:
        raise ValueError("请使用含 1 到 3000 帧的短片。")
    return Frames(tuple(times), tuple(hashes))


def read_clip(path: Path, ffmpeg: str) -> Frames:
    if not path.is_file() or path.suffix.lower() != ".mp4":
        raise ValueError("请选择本地 MP4 文件。")
    result = subprocess.run([
        ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
        "-f", "mov", "-i", str(path.resolve()), "-map", "0:v:0", "-frames:v", "3001",
        "-fps_mode", "passthrough", "-enc_time_base", "1:1000000",
        "-f", "framehash", "-hash", "sha256", "-",
    ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=90)
    return parse_frames(result.stdout.decode("ascii"))


def alignment(first: Frames, second: Frames) -> tuple[int, int, Fraction]:
    """Require unique anchors and exact agreement throughout the overlap."""
    a, b = first.hashes, second.hashes
    counts = Counter(a)
    anchors = {h: i for i, h in enumerate(a) if counts[h] == 1}
    other = Counter(b)
    offsets = [anchors[h] - j for j, h in enumerate(b) if other[h] == 1 and h in anchors]
    if len(offsets) < 3 or len(set(offsets)) != 1:
        raise ValueError("缺少足够的唯一匹配帧，或匹配位置不一致，无法判断。")
    shift = offsets[0]
    i, j = max(shift, 0), max(-shift, 0)
    length = min(len(a) - i, len(b) - j)
    if length < 10 or a[i:i + length] != b[j:j + length]:
        raise ValueError("重叠不足 10 帧或重叠区画面不完全一致，无法判断。")
    delta = first.pts[i] - first.pts[0] - (second.pts[j] - second.pts[0])
    return shift, length, delta


def compare(first: Path, second: Path, ffmpeg: str) -> str:
    shift, length, delta = alignment(read_clip(first, ffmpeg), read_clip(second, ffmpeg))
    return f"第二段相对第一段起点 {shift:+d} 帧（{float(delta):+.3f} 秒），连续匹配 {length} 帧。"


def main():
    parser = argparse.ArgumentParser(description="离线比较同一机位两段原片的相对起点，正值表示第二段较晚。")
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    args = parser.parse_args()
    from vwt_api.config import load_settings
    try:
        print(compare(args.first, args.second, load_settings().ffmpeg))
        print("仅反映画面相对位置，不能确定摄像头绝对时间或回放偏差的原因。")
    except (OSError, subprocess.SubprocessError, ValueError, ZeroDivisionError):
        parser.exit(1, "未能可靠对齐，请检查 FFmpeg、文件格式与两段原片的重叠范围。\n")


if __name__ == "__main__":
    main()
