import json
import os
import subprocess
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from vwt_watermark.timeline import VideoTimeline, probe_timeline


class VideoTimelineTests(unittest.TestCase):
    def probe(self, packets, time_base="1/16000", **stream_fields):
        payload = {"streams": [{"time_base": time_base, **stream_fields}], "packets": packets}
        with patch("vwt_watermark.timeline.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload))) as run:
            result = probe_timeline(Path("source.mp4"), "ffprobe", timeout_seconds=12)
        self.assertIn("V:0", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 12)
        return result

    def test_orders_by_presentation_timestamp_and_uses_last_displayed_duration(self):
        packets = [
            {"pts": -100, "flags": "_D"},
            {"pts": 16000, "duration": 1000},
            {"pts": 19000, "duration": 16},
            {"pts": 17000, "duration": 2000},
        ]
        self.assertEqual(self.probe(packets), VideoTimeline(16000, (16000, 17000, 19000), 16))
        self.assertEqual(self.probe(packets, "2/16001"), VideoTimeline(16001, (32000, 34000, 38000), 32))

    def test_rejects_missing_or_inconsistent_timestamps(self):
        for packets in (
            [],
            [{"duration": 1}],
            [{"pts": 0}],
            [{"pts": 0, "duration": 0}],
            [{"pts": -1, "duration": 1}],
            [{"pts": 8, "duration": 1}, {"pts": 8, "duration": 1}],
        ):
            with self.subTest(packets=packets), self.assertRaises(ValueError):
                self.probe(packets)

    def test_last_frame_ends_at_visible_track_end_when_duration_is_known(self):
        packets = [{"pts": 512, "duration": 512}, {"pts": 73216, "duration": 1024}]
        self.assertEqual(
            self.probe(packets, "1/12288", start_pts=512, duration_ts=73216),
            VideoTimeline(12288, (512, 73216), 512),
        )

    def test_compact_clock_preserves_offset_fractional_rate_and_short_last_frame(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clock.txt"
            ticks = tuple(9000 + i * 1001 for i in range(90000))
            VideoTimeline(30000, ticks, 17).write_filter(path, Fraction(4, 3))
            self.assertEqual(path.read_text(encoding="ascii"),
                             "settb=1/30000,setpts='9000+N*1001',setsar=4/3")

    def test_even_one_late_tick_prevents_constant_step(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clock.txt"
            ticks = (*range(0, 10000, 10), 10001)
            VideoTimeline(1000, ticks, 10).write_filter(path, Fraction(1))
            self.assertIn(",9990,10001)", path.read_text(encoding="ascii"))

    def test_regular_sections_on_both_sides_of_a_gap_use_local_frame_numbers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clock.txt"
            ticks = (7, 17, 27, 37, 38, 58, 78, 98)
            VideoTimeline(1000, ticks, 11).write_filter(path, Fraction(1))
            self.assertEqual(path.read_text(encoding="ascii"),
                             "settb=1/1000,setpts='if(lt(N,4),7+N*10,38+(N-4)*20)',setsar=1")

    @unittest.skipUnless(os.environ.get("VWT_TEST_FFMPEG") == "1", "optional FFmpeg clock round trip")
    def test_compact_sections_preserve_one_tick_gaps_in_mp4(self):
        from vwt_watermark.media import probe_video, video_encoder

        # A new segment starts with two frames less than a millisecond apart.
        segment = (0, 1, *range(3600, 90000, 3600))
        ticks = tuple(offset + tick for offset in range(0, 450000, 90000) for tick in segment)
        clock = VideoTimeline(90000, ticks, 3600)
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source, output = root / "source.mp4", root / "output.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            "color=size=64x64:rate=25:duration=1", "-c:v", "libx264", str(source)],
                           check=True, timeout=15)
            video = probe_video(source, "ffprobe")
            command = video_encoder("ffmpeg", source, output, video, threads=1, filter_threads=1, timeline=clock)
            subprocess.run(command, cwd=root, input=bytes(video.frame_bytes * len(ticks)), check=True, timeout=15)
            self.assertEqual(probe_timeline(output, "ffprobe", timeout_seconds=10), clock)

    def test_keeps_integer_ticks_in_filter_in_frame_order(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clock.txt"
            VideoTimeline(16000, (16000, 17000, 19000), 16).write_filter(path, Fraction(1))
            self.assertEqual(
                path.read_text(encoding="ascii"),
                "settb=1/16000,setpts='if(lt(N,1),16000,if(lt(N,2),17000,19000))',setsar=1",
            )
