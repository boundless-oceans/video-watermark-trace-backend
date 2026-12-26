"""Opt-in Hikvision playback. FFmpeg sees only an ephemeral loopback video stream."""
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
from datetime import timedelta, timezone
from pathlib import Path
from threading import Timer
from urllib.request import HTTPDigestAuthHandler, Request, parse_http_list, parse_keqv_list

from .assets import MAX_FILE_BYTES
from .hikvision_isapi import IsapiRecorder, ProbeError, _check_download_space, _selected_body


class Stop(Exception):
    pass


def message(fp):
    lines = []
    for _ in range(64):
        line = fp.readline(4097)
        if not line or len(line) > 4096:
            raise Stop("控制连接关闭或响应过长")
        if line in (b"\r\n", b"\n"):
            break
        lines.append(line.decode("latin1").strip())
    else:
        raise Stop("响应头过长")
    if not lines:
        raise Stop("没有控制响应")
    headers = {}
    for line in lines[1:]:
        key, _, value = line.partition(":")
        headers.setdefault(key.lower(), []).append(value.strip())
    if len(headers.get("content-length", [])) > 1:
        raise Stop("duplicate length")
    size = int(headers.get("content-length", ["0"])[0])
    if not 0 <= size <= 65536:
        raise Stop("控制消息长度异常")
    data = fp.read(size)
    if len(data) != size:
        raise Stop("控制响应不完整")
    return lines[0], headers, data


def session(sock, fp, user, password):
    if any(not value.isprintable() for value in (user, password)):
        raise Stop("invalid credentials")
    auth = HTTPDigestAuthHandler()
    challenge = None
    seq = 0

    def send(method, target, extra=""):
        nonlocal seq, challenge
        seq += 1
        header = f"{method} {target} RTSP/1.0\r\nCSeq: {seq}\r\n{extra}"
        if challenge:
            req = Request(target, method=method)
            req.selector = target
            value = auth.get_authorization(req, challenge)
            if not value or "\r" in value or "\n" in value:
                raise Stop("无法进行 Digest 认证")
            header += "Authorization: Digest " + value + "\r\n"
        sock.sendall((header + "\r\n").encode("latin1"))
        if method == "TEARDOWN":
            return
        line, headers, body = message(fp)
        if not line.startswith("RTSP/1.0 ") or headers.get("cseq") != [str(seq)]:
            raise Stop("unexpected RTSP response")
        code = int(line.split()[1])
        if method == "DESCRIBE" and code == 401 and challenge is None:
            for item in headers.get("www-authenticate", []):
                if item.lower().startswith("digest "):
                    challenge = parse_keqv_list(parse_http_list(item[7:]))
                    auth.add_password(challenge["realm"], target, user, password)
                    return send(method, target, extra)
            raise Stop("设备未提供 Digest，已停止")
        if challenge is None:
            raise Stop("Digest required")
        if code != 200:
            raise Stop(f"{method} 返回 {code}")
        return headers, body
    return send


def describe(send, url):
    headers, data = send("DESCRIBE", url, "Accept: application/sdp\r\n")
    video = next((part for part in data.decode("latin1").split("m=") if part.startswith("video ")), "")
    lines = video.splitlines()
    control = next((s[10:] for s in lines if s.startswith("a=control:")), "")
    if not control or not control.isascii() or not control.isprintable():
        raise Stop("未找到视频轨道控制地址")
    base = headers.get("content-base", [url])[0]
    if control.startswith("rtsp://"):
        track = control
    else:
        track = base.rstrip("/") + "/" + control
    base_path = url.split("?")[0]
    if (not track.isascii() or not track.isprintable() or " " in track
            or not (track == base_path or track.startswith((base_path + "/", url + "/")))):
        raise Stop("控制地址与当前录像不匹配")
    payload = lines[0].split()[3]
    if not re.fullmatch(r"[0-9]{1,3}", payload):
        raise Stop("invalid payload")
    if not any(re.fullmatch(rf"a=rtpmap:{payload} (H264|H265)/90000", s, re.I) for s in lines):
        raise Stop("暂不支持该录像的封装或编码")
    attrs = [s for s in lines if s.startswith((f"a=rtpmap:{payload} ", f"a=fmtp:{payload} "))]
    if not all(s.isascii() and s.isprintable() for s in attrs):
        raise Stop("invalid SDP")
    return track, ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Playback\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                   "a=control:*\r\nm=video 0 RTP/AVP " + payload + "\r\n"
                   + "\r\n".join(attrs) + "\r\na=control:video\r\n").encode("ascii")


def bridge(local, fp, send, url, track, sdp, token, seconds, limit, progress):
    with local.makefile("rb") as control:
        for expected in ("OPTIONS", "DESCRIBE", "SETUP", "PLAY"):
            line, hdr, _ = message(control)
            method, path, _ = line.split()
            if method != expected or token not in path:
                raise Stop("本机播放器握手失败")
            reply = f"RTSP/1.0 200 OK\r\nCSeq: {int(hdr['cseq'][0])}\r\n"
            body = b""
            if method == "OPTIONS":
                reply += "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n"
            elif method == "DESCRIBE":
                reply += f"Content-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n"
                body = sdp
            elif method == "SETUP":
                transport = "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"
                headers, _ = send("SETUP", track, transport)
                sid = headers["session"][0].split(";")[0]
                if not re.fullmatch(r"[\w.-]{1,128}", sid):
                    raise Stop("回放会话无效")
                reply += transport + "Session: local\r\n"
            else:
                send("PLAY", url, f"Session: {sid}\r\nRange: npt=0.000-\r\n")
                reply += "Session: local\r\n"
            local.sendall((reply + "\r\n").encode() + body)
    started = last = time.monotonic()
    deadline = started + seconds + 8
    received = 0
    try:
        while time.monotonic() < deadline:
            try:
                data = fp.read1(min(65536, limit - received))
            except (TimeoutError, ConnectionResetError):
                break
            if not data:
                break
            received += len(data)
            if received >= limit:
                raise ProbeError("invalid_download_size")
            now = time.monotonic()
            if progress and now - last >= 0.5:
                progress(received, None, now - started)
                last = now
            try:
                local.sendall(data)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                break
        return received
    finally:
        try:
            send("TEARDOWN", url, f"Session: {sid}\r\n")
        except OSError:
            pass


def capture(send, fp, url, target, settings, seconds, limit, progress):
    track, sdp = describe(send, url)
    token = secrets.token_hex(16)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(6)
        address = f"rtsp://127.0.0.1:{listener.getsockname()[1]}/{token}"
        cmd = [settings.ffmpeg, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-analyzeduration", "1000000", "-i", address, "-t", str(seconds), "-map", "0:v:0",
               "-c:v", "copy", "-an", "-fs", str(limit), "-n", str(target)]
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("VWT_")}
        with subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                with listener.accept()[0] as local:
                    local.settimeout(5)
                    received = bridge(local, fp, send, url, track, sdp, token, seconds, limit, progress)
                if proc.wait(timeout=8):
                    raise Stop("回放视频未能封装成 MP4")
                return received
            finally:
                if proc.poll() is None:
                    proc.kill()


def playback_url(host, query, playback):
    # Certain legacy devices interpret digits as local time despite the Z suffix.
    zone = timezone(timedelta(hours=8)) if playback.clock == "utc_plus_8" else timezone.utc
    def stamp(t):
        return t.astimezone(zone).strftime("%Y%m%dT%H%M%SZ")
    return (f"rtsp://{host}:{playback.port}/Streaming/tracks/{query.channel}"
            f"?starttime={stamp(query.start)}&endtime={stamp(query.end)}")


def _expire(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class PlaybackRecorder(IsapiRecorder):
    def __init__(self, client, settings, progress, playback, username, password):
        super().__init__(client, settings, progress)
        self.playback = playback
        self.username = username
        self.password = password

    def download(self, segment, target):
        self.stage = "selection"
        host = self.client.base_url.host
        # Validate the HTTPS index, but never use a device-provided address for RTSP.
        _selected_body(self.matches, host, segment)
        duration = (segment.end - segment.start).total_seconds()
        if (not duration.is_integer() or not 1 <= duration <= 60 or segment.start.microsecond
                or not re.fullmatch(r"[1-9][0-9]{0,9}", segment.channel)):
            raise ProbeError("exact_segment_required")
        seconds = int(duration)
        limit = min(MAX_FILE_BYTES, self.settings.nvr_download_limit_mib * 1024**2)
        reserve = self.settings.nvr_disk_reserve_mib * 1024**2
        url = playback_url(host, segment, self.playback)
        self.stage = "storage"
        with tempfile.TemporaryDirectory(dir=self.settings.data_dir) as tmp:
            _check_download_space(Path(tmp), self.settings.recordings_root, limit, reserve)
            raw = Path(tmp) / "clip.mp4"
            self.stage = "download"
            started = time.monotonic()
            if self.progress:
                self.progress(0, None, 0.0)
            try:
                with socket.create_connection((host, self.playback.port), 6) as sock, sock.makefile("rb") as fp:
                    timer = Timer(seconds + 25, _expire, args=(sock,))
                    timer.start()
                    try:
                        send = session(sock, fp, self.username, self.password)
                        received = capture(send, fp, url, raw, self.settings, seconds, limit, self.progress)
                    finally:
                        timer.cancel()
            except (Stop, OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError,
                    NotImplementedError, TypeError) as exc:
                raise ProbeError("incomplete_download") from exc
            size = raw.stat().st_size
            if not received or not 0 < size <= limit:
                raise ProbeError("invalid_download_size")
            if self.progress:
                self.progress(received, received, time.monotonic() - started)
            return self._store_media(segment, raw, target, reserve)
