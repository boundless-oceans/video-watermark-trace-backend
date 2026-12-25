"""Loopback-only ISAPI fixture. Serves one generated clip, never local recordings."""

import argparse
import hashlib
import hmac
import importlib
import ipaddress
import json
import os
import secrets
import ssl
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import parse_http_list, parse_keqv_list
from xml.etree import ElementTree as ET

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from vwt_api import hikvision_isapi as api
from vwt_api.config import Settings, load_settings


HOST = "127.0.0.1"
START = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:00:06Z"
URI = f"rtsp://{HOST}/Streaming/tracks/101/?starttime={START}&endtime={END}"
USER, PASSWORD = "demo", "demo"
REALM = "VWT-SIM"


def tls_context(folder, *, legacy_ip=None, valid_from=None):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, legacy_ip or REALM)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(valid_from or now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1)))
    if not legacy_ip:
        cert = cert.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), False)
    cert = cert.sign(key, hashes.SHA256())
    ca = folder / "mock.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = folder / "mock.key"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(ca, private)
    private.unlink()
    return context, ca


def digest_matches(header, nonce, method, path):
    """Exercise HTTPX's Digest challenge against fixed, public test credentials."""
    if not header.startswith("Digest "):
        return False
    fields = parse_keqv_list(parse_http_list(header[7:]))
    required = dict(username=USER, realm=REALM, nonce=nonce, uri=path, qop="auth", algorithm="SHA-256")
    if any(fields.get(k) != v for k, v in required.items()):
        return False

    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    a1 = digest(f"{USER}:{REALM}:{PASSWORD}")
    a2 = digest(f"{method}:{path}")
    expected = digest(f"{a1}:{nonce}:{fields['nc']}:{fields['cnonce']}:auth:{a2}")
    return hmac.compare_digest(fields.get("response", ""), expected)


def search(body):
    if body.tag != "CMSearchDescription":
        raise ValueError
    span = body.find("timeSpanList/timeSpan")
    if span is None:
        raise ValueError
    start, end = (api._time(api._field(span, key)) for key in ("startTime", "endTime"))
    if start >= end:
        raise ValueError
    match = (body.findtext("trackList/trackID") == "101" and body.findtext("searchResultPostion") == "0"
             and start < api._time(END) and end > api._time(START))
    result = ET.Element("CMSearchResult")
    ET.SubElement(result, "searchID").text = api._field(body, "searchID")
    ET.SubElement(result, "responseStatus").text = "true"
    ET.SubElement(result, "responseStatusStrg").text = "OK" if match else "NO MATCHES"
    ET.SubElement(result, "numOfMatches").text = str(int(match))
    items = ET.SubElement(result, "matchList")
    if match:
        item = ET.SubElement(items, "searchMatchItem")
        ET.SubElement(item, "trackID").text = "101"
        interval = ET.SubElement(item, "timeSpan")
        ET.SubElement(interval, "startTime").text = START
        ET.SubElement(interval, "endTime").text = END
        ET.SubElement(ET.SubElement(item, "mediaSegmentDescriptor"), "playbackURI").text = URI
    return ET.tostring(result)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, code, data=b"", mime="application/xml"):
        chunked = self.server.chunked and mime == "video/mp4"
        if chunked:
            self.protocol_version = "HTTP/1.1"
        self.send_response(code)
        if code == 401:
            self.send_header("WWW-Authenticate", f'Digest realm="{REALM}", nonce="{self.server.nonce}", '
                                                  'algorithm=SHA-256, qop="auth"')
        self.send_header("Content-Type", mime)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            for offset in range(0, len(data), 16384):
                part = data[offset:offset + 16384]
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        try:
            if self.command == "POST":
                # Consume the first Digest request before closing the HTTP/1.0 connection.
                # Otherwise Windows may reset the socket while the client sends its XML.
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    return self.reply(400)
                payload = self.rfile.read(size)
            if not digest_matches(self.headers.get("Authorization", ""), self.server.nonce, self.command, self.path):
                return self.reply(401)
            if self.command == "GET":
                if self.path == api.INFO:
                    return self.reply(200, b"<DeviceInfo><model>VWT-SIM</model><firmwareVersion>1.0</firmwareVersion></DeviceInfo>")
                if self.path == api.CHANNELS:
                    return self.reply(200, b"<InputProxyChannelList><InputProxyChannel><id>1</id></InputProxyChannel></InputProxyChannelList>")
            else:
                text = payload.decode("utf-8")
                if "<!DOCTYPE" in text:
                    return self.reply(400)
                body = ET.fromstring(text)
                if self.path == api.SEARCH:
                    return self.reply(200, search(body))
                if self.path == api.DOWNLOAD and body.findtext("{*}playbackURI") == URI:
                    return self.reply(200, self.server.clip, "video/mp4")
            self.reply(404)
        except (KeyError, ValueError, OverflowError, ET.ParseError, api.ProbeError):
            self.reply(400)

    do_GET = do_POST = handle_request


@contextmanager
def serve(folder, clip, port=0, *, chunked=False):
    context, ca = tls_context(folder)
    with ThreadingHTTPServer((HOST, port), Handler) as server:
        server.clip = clip
        server.chunked = chunked
        server.nonce = secrets.token_hex(16)
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://{HOST}:{server.server_port}", ca
        finally:
            server.shutdown()
            thread.join()


def matches_window(source, start, end):
    try:
        return (api._time(source["starts_at"]) == api._time(start)
                and api._time(source["ends_at"]) == api._time(end))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def verify_export(client, settings, user, recording_id, *, visible=False, demo_dir=None, wait_job=None):
    """Grant only the temporary export account, then investigate the downloaded bytes."""
    from vwt_api import accounts, recordings
    from vwt_api.worker import run_worker

    def post(path, **kwargs):
        headers = {"Idempotency-Key": secrets.token_hex(16)}
        return client.post("/api/v1" + path, headers=headers, **kwargs).raise_for_status()

    def process(kind, asset_id):
        start = time.monotonic()
        payload = {"type": kind, "asset_id": asset_id}
        if kind == "embed":
            payload["visible_watermark"] = visible
        accepted = post("/jobs", json=payload)
        if wait_job is None:
            run_worker(settings, once=True)
        else:
            wait_job(kind, accepted.headers["location"])
        state = client.get(accepted.headers["location"]).raise_for_status().json()
        print(json.dumps({"step": kind, "status": state["status"],
                          "seconds": round(time.monotonic() - start, 2)}), flush=True)
        if state["status"] != "succeeded":
            raise WatermarkFailure((state.get("error") or {}).get("code", kind + "_failed"))
        return state["result"]

    recordings.set_recording_access(settings.data_dir, recording_id, user, allowed=True)
    asset = post(f"/recordings/{recording_id}/assets").json()
    exported = process("embed", asset["asset_id"])
    video = client.get("/api/v1/artifacts/" + exported["artifact_id"]).raise_for_status().content
    investigator = accounts.create_account(settings.data_dir, "review", ("investigator",), actor="self-test")
    token = accounts.issue_token(settings.data_dir, investigator.account_id, ttl_hours=1, actor="self-test")
    client.headers["Authorization"] = "Bearer " + token.token
    sample = post("/assets", data={"purpose": "sample"}, files={"file": ("sample.mp4", video, "video/mp4")})
    found = process("extract", sample.json()["asset_id"])
    if [m["trace_id"] for m in found["matches"]] != [exported["trace_id"]]:
        return "trace_mismatch"
    trace_id = found["matches"][0]["trace_id"]
    trace = client.get("/api/v1/traces/" + trace_id).raise_for_status().json()
    source = trace.get("recording_source") or {}
    if (trace["requested_by"]["account_id"] != user or source.get("recording_id") != recording_id
            or source.get("camera_id") != "SIM-01"):
        return "source_mismatch"
    if not matches_window(source, START, END):
        return "recording_time_mismatch"
    if demo_dir is not None:
        try:
            with (demo_dir / f"demo-{trace_id}.mp4").open("xb") as output:
                output.write(video)
        except OSError:
            return "demo_save_failed"
    print(json.dumps({"status": "watermark_verified", "trace_id": trace_id, "recording_id": recording_id,
                      "visible_requested": visible, "start": START, "end": END}))
    return None


class WatermarkFailure(Exception):
    pass


def check_api(folder, origin, ca, settings, expected_id, *, watermark=False, visible=False, demo_dir=None):
    """Run the HTTP routes and the worker's import handler against a private database."""
    from fastapi.testclient import TestClient
    from vwt_api import accounts, nvr_jobs
    from vwt_api.app import create_app

    user = accounts.create_account(settings.data_dir, "simulation", ("exporter",), actor="self-test").account_id
    token = accounts.issue_token(settings.data_dir, user, ttl_hours=1, actor="self-test")
    track = dict(track="101", camera_id="SIM-01", search_accounts=[user], import_accounts=[user])
    device = dict(device_id="SIM", origin=origin, ca=str(ca), tracks=[track])
    config = folder / "simulation.json"
    config.write_text(json.dumps(dict(auth_mode="local", recordings_root=str(settings.recordings_root),
                                      nvr_devices=[device], ffprobe=settings.ffprobe, ffmpeg=settings.ffmpeg,
                                      ffmpeg_threads=2, ffmpeg_filter_threads=1, videoseal_device="cpu")), encoding="utf-8")
    env = dict(VWT_CONFIG=str(config), VWT_DATA_DIR=str(settings.data_dir),
               VWT_NVR_SIM_USERNAME=USER, VWT_NVR_SIM_PASSWORD=PASSWORD)
    with patch.dict(os.environ, env):
        if watermark:
            os.environ["VWT_VIDEOSEAL_MODEL"] = str(settings.videoseal_model)
            if settings.visible_watermark_font:
                os.environ["VWT_VISIBLE_WATERMARK_FONT"] = str(settings.visible_watermark_font)
        for name in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN"):
            os.environ.pop(name, None)
        with TestClient(create_app()) as client:
            client.headers["Authorization"] = "Bearer " + token.token
            base = "/api/v1/nvr"
            tracks = client.get(base + "/tracks").raise_for_status().json()["tracks"]
            if tracks != [dict(device_id="SIM", track="101", camera_id="SIM-01", can_import=True)]:
                return "tracks"
            query = dict(device_id="SIM", track="101", start="2026-01-01T08:00:01+08:00", end=END)
            items = client.post(base + "/search", json=query).raise_for_status().json()["items"]
            if items != [dict(start=START, end=END)]:
                return "search"
            path = base + "/imports"
            job = client.post(path, json=query | items[0]).raise_for_status().json()["job_id"]
            status = path + "/" + job
            if client.get(status).raise_for_status().json()["status"] != "queued":
                return "queue"
            if not nvr_jobs.process_next(load_settings()):
                return "worker"
            state = client.get(status).raise_for_status().json()
            if state["status"] != "succeeded":
                return state["error_code"] or "import"
            if state["recording_id"] != expected_id or state["reused"] is not True:
                return "deduplication"
            if not state["total_bytes"] or state["received_bytes"] != state["total_bytes"]:
                return "progress"
            if client.get("/api/v1/recordings").raise_for_status().json()["recordings"]:
                return "unexpected_grant"
            print(json.dumps({"status": "api_check_complete", "recording_id": expected_id,
                              "export_granted": False}), flush=True)
            if watermark:
                return verify_export(client, load_settings(), user, expected_id, visible=visible, demo_dir=demo_dir)
    return None


def self_test(folder, origin, ca, settings, *, watermark=False, visible=False, demo_dir=None):
    library = folder / "library"
    library.mkdir()
    isolated = Settings(data_dir=folder / "data", recordings_root=library, ffprobe=settings.ffprobe,
                        ffmpeg=settings.ffmpeg, videoseal_model=settings.videoseal_model,
                        visible_watermark_font=settings.visible_watermark_font)
    args = (origin, USER, PASSWORD, ca, 10)
    query = api.Segment("101", api._time(START), api._time(END))
    for params, status in [(args, "read_complete"), ((*args, query), "search_complete")]:
        result = api.run(*params)
        print(json.dumps(result))
        if result["status"] != status or (status == "search_complete" and not result["items"]):
            return 1
    recording_id = None
    for repeat in (False, True):
        result = api.run(*args, query, import_settings=isolated, camera="SIM-01")
        print(json.dumps(result))
        if result.get("reused") is not repeat or (repeat and result["recording_id"] != recording_id):
            return 1
        recording_id = result["recording_id"]
    try:
        error = check_api(folder, origin, ca, isolated, recording_id, watermark=watermark,
                          visible=visible, demo_dir=demo_dir)
    except httpx.HTTPStatusError as exc:
        error = f"{exc.request.url.path}_http_{exc.response.status_code}"
    except WatermarkFailure as exc:
        error = str(exc)
    except (ImportError, RuntimeError) as exc:
        if not watermark:
            raise
        print("请检查水印依赖和本地模型文件。", type(exc).__name__)
        return 1
    if error:
        print(json.dumps({"status": "api_check_failed", "reason": error}))
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--chunked", action="store_true", help="模拟未提供总长度的分块录像下载")
    parser.add_argument("--watermark", action="store_true", help="自检后用本地 VideoSeal 模型验证导出和溯源")
    parser.add_argument("--visible", action="store_true", help="在水印自检的导出任务中同时开启显性水印")
    parser.add_argument("--demo-dir", type=Path, help="将通过溯源验证的合成成品保留到已有目录")
    parser.add_argument("--port", type=int, default=9443)
    args = parser.parse_args()
    if args.demo_dir is not None and (not args.watermark or not args.demo_dir.is_dir()):
        parser.error("--demo-dir 需要水印自检和已存在的输出目录")
    settings = load_settings()
    if args.visible and not args.watermark:
        parser.error("--visible 需要配合 --self-test --watermark 使用")
    if args.watermark and not args.self_test:
        parser.error("--watermark 需要配合 --self-test 使用")
    if args.watermark and not (settings.videoseal_model and settings.videoseal_model.is_file()):
        parser.error("请先配置本地 VWT_VIDEOSEAL_MODEL 模型文件")
    if args.visible and settings.visible_watermark_font and not settings.visible_watermark_font.is_file():
        parser.error("显性水印字体文件不存在，请检查 visible_watermark_font")
    if args.watermark:
        try:
            importlib.import_module("torch")
        except (ImportError, OSError) as exc:
            parser.error(f"当前 Python 无法加载 PyTorch（{type(exc).__name__}），请检查水印环境和依赖")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            if args.watermark:
                # Check the actual binary. Some static builds omit drawtext.
                filters = []
                if args.visible:
                    from vwt_watermark.embed import visible_filter
                    filters = ["-vf", visible_filter(folder, "签发 VWT", settings.visible_watermark_font)]
                check = subprocess.run([settings.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi",
                                        "-i", "color=s=320x240:d=0.1", *filters, "-fps_mode", "passthrough",
                                        "-frames:v", "1", "-f", "null", "-"], cwd=folder, capture_output=True, timeout=10)
                if check.returncode:
                    print("FFmpeg 水印预检失败，请检查 -fps_mode 支持" +
                          ("和 drawtext 字体滤镜" if args.visible else ""))
                    return 1
            sample = folder / "sample.mp4"
            subprocess.run([settings.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            "testsrc2=size=640x384:rate=25:duration=6", "-c:v", "libx264", "-threads", "2",
                            "-preset", "veryfast", "-crf", "15", str(sample)], check=True, timeout=30)
            with serve(folder, sample.read_bytes(), 0 if args.self_test else args.port,
                       chunked=args.chunked) as (origin, ca):
                if args.self_test:
                    return self_test(folder, origin, ca, settings, watermark=args.watermark,
                                     visible=args.visible, demo_dir=args.demo_dir)
                print(f"模拟设备 {origin}  测试账号 demo  密码 demo  轨道 101  {START} ~ {END}")
                print(f'python -m vwt_api.hikvision_isapi {origin} --ca "{ca}"')
                print("按 Ctrl+C 停止。仅限合成样本，请勿输入真实设备凭证。", flush=True)
                stop = threading.Event()
                while not stop.wait(1):
                    pass
    except KeyboardInterrupt:
        return 0
    except (OSError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"模拟服务启动失败，请检查 FFmpeg、端口及临时目录。{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
