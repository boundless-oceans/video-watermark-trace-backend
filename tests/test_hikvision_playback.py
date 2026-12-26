"""Local HTTPS index and interleaved H.264 playback with synthetic video only."""
import os
import re
import shutil
import socket
import struct
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import mock_nvr as sim
from vwt_api import accounts, hikvision_playback as rtsp, nvr_jobs, recordings
from vwt_api.config import NvrDevice, RtspPlayback, Settings
from vwt_api.nvr import _segment


QUERY = _segment("101", sim.START, sim.END)


def stream(listener, video):
    with listener.accept()[0] as conn, conn.makefile("rb") as fp:
        conn.settimeout(10)
        for i, method in enumerate(("DESCRIBE", "DESCRIBE", "SETUP", "PLAY"), 1):
            line, headers, _ = rtsp.message(fp)
            if line.split()[0] != method or (i > 1 and not headers["authorization"][0].startswith("Digest ")):
                raise ValueError("unexpected request")
            reply = f"RTSP/1.0 200 OK\r\nCSeq: {i}\r\n"
            if i == 1:
                reply = ('RTSP/1.0 401 Unauthorized\r\nCSeq: 1\r\n'
                         'WWW-Authenticate: Digest realm="demo", nonce="test", qop="auth"\r\n')
            if i == 2:
                body = "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:video\r\n"
                reply += f"Content-Length: {len(body)}\r\n\r\n{body}"
            if i == 3:
                reply += "Session: test\r\n"
            conn.sendall((reply if i == 2 else reply + "\r\n").encode())
        ticks = 0
        for seq, unit in enumerate(re.split(b"\x00\x00\x00?\x01", video)[1:], 1):
            frame = (unit[0] & 31) in (1, 5)
            packet = struct.pack("!BBHII", 128, 224 if frame else 96, seq, ticks, 123) + unit
            conn.sendall(struct.pack("!BBH", 36, 0, len(packet)) + packet)
            if frame:
                ticks += 3600
        conn.shutdown(socket.SHUT_WR)
        return rtsp.message(fp)[0]


class PlaybackTests(unittest.TestCase):
    def test_clock_and_host(self):
        for clock, hour in (("utc", "00"), ("utc_plus_8", "08")):
            url = rtsp.playback_url("127.0.0.1", QUERY, RtspPlayback(clock=clock))
            self.assertEqual(url, f"rtsp://127.0.0.1:554/Streaming/tracks/101?starttime=20260101T{hour}0000Z"
                                  f"&endtime=20260101T{hour}0006Z")
        for origin in ("https://nvr.test", "https://203.0.113.1"):
            with self.assertRaises(ValueError):
                NvrDevice(device_id="SIM", origin=origin, tracks=[], rtsp_playback={"clock": "utc"})
        with self.assertRaises(ValueError):
            RtspPlayback(port=554)

    def test_refuse_foreign_control_url(self):
        def describe(*args):
            return {}, b"m=video 0 RTP/AVP 96\r\na=control:rtsp://other/video\r\na=rtpmap:96 H264/90000\r\n"
        with self.assertRaises(rtsp.Stop):
            rtsp.describe(describe, sim.URI)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "media tools required")
    def test_queued_playback(self):
        video = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "color=s=320x240:r=25:d=6", "-c:v", "libx264", "-threads", "1", "-bf", "0", "-f", "h264", "-"],
            timeout=15)
        with (TemporaryDirectory() as tmp, socket.socket() as listener, ThreadPoolExecutor(1) as pool,
              patch.dict(os.environ, VWT_NVR_SIM_USERNAME="demo", VWT_NVR_SIM_PASSWORD="demo")):
            root = Path(tmp).resolve()
            data, library = root / "data", root / "library"
            library.mkdir()
            recordings.initialize_recordings(data)
            nvr_jobs.initialize(data)
            user = accounts.create_account(data, "demo", ("exporter",), actor="test").account_id
            listener.bind(("127.0.0.1", 0))
            listener.settimeout(8)
            listener.listen(1)
            with sim.serve(root, b"not an MP4") as (origin, ca):
                track = dict(camera_id="SIM", track="101", search_accounts=[user], import_accounts=[user])
                device = dict(device_id="SIM", origin=origin, ca=ca, tracks=[track])
                conf = Settings(data_dir=data, recordings_root=library, auth_mode="local", nvr_devices=[device])
                old = nvr_jobs.submit(conf, user, "SIM", QUERY)
                device["rtsp_playback"] = dict(clock="utc", port=listener.getsockname()[1])
                conf = Settings(data_dir=data, recordings_root=library, auth_mode="local", nvr_devices=[device])
                nvr_jobs.process_next(conf)
                self.assertEqual(nvr_jobs.get(data, user, old)["error_code"], "source_changed")
                job = nvr_jobs.submit(conf, user, "SIM", QUERY)
                playback = pool.submit(stream, listener, video)
                nvr_jobs.process_next(conf)
                result = nvr_jobs.get(data, user, job)
                self.assertTrue(playback.result().startswith("TEARDOWN "))
                self.assertEqual(result["status"], "succeeded", result)
                self.assertEqual(len(list(library.iterdir())), 1)
                self.assertFalse(recordings.list_recordings(data, user))
                self.assertGreater(result["received_bytes"], 0)
                self.assertEqual(result["received_bytes"], result["total_bytes"])
                before = list(library.iterdir())
                # A playable but truncated MP4 must not create a second library entry.
                short = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=s=320x240:r=25:d=2", "-c:v", "libx264", "-threads", "1", "-bf", "0",
                    "-f", "h264", "-"], timeout=15)
                job = nvr_jobs.submit(conf, user, "SIM", QUERY)
                playback = pool.submit(stream, listener, short)
                nvr_jobs.process_next(conf)
                playback.result()
                self.assertEqual(nvr_jobs.get(data, user, job)["error_code"], "media_probe_failed")
                self.assertEqual(list(library.iterdir()), before)
                self.assertFalse(any(path.is_dir() for path in data.iterdir()))
