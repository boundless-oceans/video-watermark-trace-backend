"""Exercise real Linux service restarts using only disposable data and a loopback NVR."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import httpx

from scripts import mock_nvr as sim
from vwt_api import accounts
from vwt_api.config import Settings, load_settings


def stop(process):
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def wait_state(client, path, process, expected="succeeded", timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("service exited")
        state = client.get(path).raise_for_status().json()
        if state["status"] == expected:
            return state
        if state["status"] not in ("queued", "running"):
            raise RuntimeError(f"expected {expected}, got {state['status']}")
        time.sleep(0.1)
    raise TimeoutError(f"waiting for {expected}")


def exercise(root, settings, origin, ca):
    private = Settings(data_dir=root / "data", recordings_root=root / "library")
    private.recordings_root.mkdir()
    accounts.initialize_accounts(private.data_dir)
    user = accounts.create_account(private.data_dir, "simulation", ("exporter",), actor="self-test").account_id
    token = accounts.issue_token(private.data_dir, user, ttl_hours=1, actor="self-test")
    track = dict(track="101", camera_id="SIM-01", search_accounts=[user], import_accounts=[user])
    device = dict(device_id="SIM", origin=origin, ca=str(ca), tracks=[track])
    config = root / "config.json"
    config.write_text(json.dumps(dict(auth_mode="local", recordings_root=str(private.recordings_root),
        data_dir=str(private.data_dir), nvr_devices=[device], ffmpeg=settings.ffmpeg, ffprobe=settings.ffprobe,
        ffmpeg_threads=2, ffmpeg_filter_threads=1, videoseal_device="cpu",
        videoseal_model=str(settings.videoseal_model),
        visible_watermark_font=str(settings.visible_watermark_font))), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("VWT_")}
    env.update(VWT_CONFIG=str(config), VWT_NVR_SIM_USERNAME=sim.USER, VWT_NVR_SIM_PASSWORD=sim.PASSWORD)
    for role in ("api", "worker"):
        subprocess.run([sys.executable, "-m", "scripts.linux_preflight", role], env=env, check=True, timeout=60)
    sock = root / "api.sock"
    with ExitStack() as stack:
        def launch(module, *args):
            proc = subprocess.Popen([sys.executable, "-m", module, *args], env=env,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
            stack.callback(stop, proc)
            return proc

        transport = httpx.HTTPTransport(uds=str(sock))
        client = stack.enter_context(httpx.Client(base_url="http://localhost", transport=transport,
            timeout=15))
        client.headers.update({"Authorization": "Bearer " + token.token, "Connection": "close"})

        def start_api():
            sock.unlink(missing_ok=True)
            proc = launch("uvicorn", "vwt_api.app:create_app", "--factory", "--uds", str(sock), "--no-access-log")
            for _ in range(300):
                if proc.poll() is not None:
                    raise RuntimeError("API exited")
                try:
                    client.get("/api/v1/health").raise_for_status()
                    return proc
                except httpx.ConnectError:
                    time.sleep(0.1)
            raise TimeoutError("API startup")

        api = start_api()
        base = "/api/v1/nvr/imports"
        query = dict(device_id="SIM", track="101", start=sim.START, end=sim.END)
        job = client.post(base, json=query).raise_for_status().json()["job_id"]
        path = base + "/" + job
        stop(api)
        api = start_api()
        wait_state(client, path, api, "queued", 5)
        if client.post(base, json=query).raise_for_status().json()["job_id"] != job:
            raise RuntimeError("queued import was duplicated")
        worker = launch("vwt_api.worker")
        state = wait_state(client, path, worker)
        recording = state["recording_id"]
        if state["reused"] is not False or client.post(f"/api/v1/recordings/{recording}/assets").status_code != 404:
            raise RuntimeError("expected a new recording without export access")
        print("queued_import_recovered", flush=True)

        def wait_job(kind, location):
            nonlocal worker, api
            if kind == "embed":
                wait_state(client, location, worker, "running")
                stop(worker)
                wait_state(client, location, api, "running", 3)
                worker = launch("vwt_api.worker")
            wait_state(client, location, worker)
            if kind == "embed":
                stop(api)
                api = start_api()
                wait_state(client, location, api, timeout=5)
                print("interrupted_export_recovered", flush=True)
                retry = client.post(base, json=query).raise_for_status().json()["job_id"]
                result = wait_state(client, base + "/" + retry, worker)
                if retry == job or result["reused"] is not True or result["recording_id"] != recording:
                    raise RuntimeError("completed import was not reused")
                rows = client.get("/api/v1/recordings").raise_for_status().json()["recordings"]
                if [row["recording_id"] for row in rows] != [recording]:
                    raise RuntimeError("recording grant was not retained")
                print("recording_and_grant_reused", flush=True)

        error = sim.verify_export(client, private, user, recording, visible=True, wait_job=wait_job)
        if error:
            raise RuntimeError(error)


def main():
    if sys.platform != "linux":
        raise SystemExit("请在 Linux 环境中运行")
    settings = load_settings()
    for file in (settings.videoseal_model, settings.visible_watermark_font):
        if not file or not file.is_file():
            raise SystemExit("请配置模型文件和中文字体路径")
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        clip = root / "sample.mp4"
        subprocess.run([settings.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        "testsrc2=size=640x384:rate=25:duration=6", "-c:v", "libx264", "-threads", "2",
                        "-preset", "veryfast", "-crf", "15", str(clip)], check=True, timeout=30)
        with sim.serve(root, clip.read_bytes(), chunked=True) as (origin, ca):
            exercise(root, settings, origin, ca)


if __name__ == "__main__":
    main()
