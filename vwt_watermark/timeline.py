"""Keep the historical recording's video clock across the raw frame pipe."""

import json
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TextIO


@dataclass(frozen=True)
class VideoTimeline:
    timescale: int
    timestamps: tuple[int, ...]
    last_duration: int

    def write_filter(self, path: Path, sample_aspect_ratio: Fraction) -> None:
        with path.open("w", encoding="ascii") as stream:
            stream.write(f"settb=1/{self.timescale},setpts='")
            self._write_lookup(stream, 0, len(self.timestamps))
            stream.write(f"',setsar={sample_aspect_ratio}")

    def _write_lookup(self, stream: TextIO, start: int, end: int) -> None:
        # The raw pipe carries frames in display order. A balanced lookup avoids
        # scanning a list of timestamp commands for each frame.
        if end - start == 1:
            stream.write(str(self.timestamps[start]))
            return
        # A few irregular packets should not force a per-frame table for the
        # whole recording. N is global, so rebase it at each regular section.
        ticks = self.timestamps
        if end - start >= 4 or end - start == len(ticks):
            first = ticks[start]
            step = ticks[start + 1] - first
            if step > 0 and all(ticks[i] == first + (i - start) * step for i in range(start + 2, end)):
                index = f"(N-{start})" if start else "N"
                stream.write(f"{first}+{index}*{step}")
                return
        middle = (start + end) // 2
        stream.write(f"if(lt(N,{middle}),")
        self._write_lookup(stream, start, middle)
        stream.write(",")
        self._write_lookup(stream, middle, end)
        stream.write(")")


def probe_timeline(path: Path, ffprobe: str, *, timeout_seconds: int) -> VideoTimeline:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm",
         "-select_streams", "V:0", "-show_packets", "-show_entries",
         "stream=time_base,start_pts,duration_ts:packet=pts,duration,flags",
         "-of", "json", "-i", str(path)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_seconds,
    )
    if result.returncode:
        raise ValueError("Cannot probe the recording's video timestamps.")
    try:
        data = json.loads(result.stdout)
        video = data["streams"][0]
        base = Fraction(video["time_base"])
        # Skip packets marked for discard, such as video preroll in an MP4 edit list.
        packets = sorted(
            (packet for packet in data["packets"] if "D" not in packet.get("flags", "")),
            key=lambda packet: int(packet["pts"]),
        )
        ticks = tuple(int(packet["pts"]) * base.numerator for packet in packets)
        # MP4 reports the end of the visible track, which can differ from the
        # duration ffprobe assigns to the last packet in presentation order.
        start, duration = video.get("start_pts"), video.get("duration_ts")
        if start not in (None, "N/A") and duration not in (None, "N/A"):
            last_duration = (int(start) + int(duration)) * base.numerator - ticks[-1]
        else:
            last_duration = int(packets[-1]["duration"]) * base.numerator
    except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as error:
        raise ValueError("The recording is missing usable video timestamps or a final frame duration.") from error
    if (base <= 0 or base.denominator > 2**31 - 1 or ticks[0] < 0
            or ticks[-1] + last_duration >= 2**53 or last_duration <= 0
            or any(left >= right for left, right in zip(ticks, ticks[1:]))):
        raise ValueError("The recording contains unsupported video timestamps.")
    return VideoTimeline(base.denominator, ticks, last_duration)
