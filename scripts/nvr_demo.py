"""Chinese desktop entry for the local synthetic NVR rehearsal."""

import json
import os
import queue
import re
import subprocess
import sys
import threading
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "test-media" / "nvr-demo"
STEPS = ("准备本机演示环境", "查询并导入 6 秒录像", "授权导出，添加显性和隐形水印",
         "切换调查账号，提取隐形编号", "核对导出人、机位与录像时间")
HINTS = ("请检查本机模型、PyTorch 和视频工具。", "请检查本机模拟服务和磁盘空间。",
         "请检查水印模型和字体。", "未能从成品提取编号，请重新演练。",
         "未能完成查档，请检查核验结果和保存目录。")


def read_result(lines, notify):
    stage, trace = 0, None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        status = event.get("status")
        if status == "read_complete":
            stage = 1
        elif status == "api_check_complete" and event.get("export_granted") is False:
            stage = 2
        elif status == "succeeded" and event.get("step") == "embed":
            stage = 3
        elif status == "succeeded" and event.get("step") == "extract":
            stage = 4
        elif status == "watermark_verified" and event.get("visible_requested") is True:
            candidate = event.get("trace_id")
            if isinstance(candidate, str) and re.fullmatch("[0-9a-f]{8}", candidate):
                trace = candidate
            continue
        else:
            continue
        notify(stage)
    return stage, trace


def run(notify):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-X", "utf8", "-u", "-m", "scripts.mock_nvr",
               "--self-test", "--chunked", "--watermark", "--visible", "--demo-dir", str(OUTPUT)]
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        timeout = threading.Timer(300, proc.kill)
        timeout.start()
        try:
            stage, trace = read_result(proc.stdout, notify)
            if proc.wait() == 0 and trace and (OUTPUT / f"demo-{trace}.mp4").is_file():
                return trace
        finally:
            timeout.cancel()
    raise RuntimeError(HINTS[stage])


def main():
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("监控视频水印与溯源  ·  离线演示")
    root.configure(bg="#f4f7fa")
    root.resizable(False, False)
    events = queue.Queue()
    labels = []
    running = False

    def label(text, size=11, color="#41546b", **options):
        item = tk.Label(root, text=text, font=("Microsoft YaHei UI", size),
                        bg="#f4f7fa", fg=color, anchor="w", **options)
        item.pack(fill="x", padx=30, pady=6)
        return item

    label("录像导出与泄漏溯源", 19, "#122d47", pady=8)
    label("本机模拟录像机   /   6 秒合成画面   /   无需连接学校设备")
    for _ in STEPS:
        labels.append(label("", 12))
    bar = ttk.Progressbar(root, mode="indeterminate", length=530)
    bar.pack(fill="x", padx=30, pady=12)
    result = label("点击「开始演示」，完成后可播放带水印的视频。", wraplength=530)
    controls = tk.Frame(root, bg="#f4f7fa")
    controls.pack(fill="x", padx=30, pady=(8, 24))

    def show(stage):
        for i, item in enumerate(labels):
            state, color = ("已完成", "#08765b") if i < stage else (
                ("进行中", "#1255bb") if i == stage else ("待开始", "#657689"))
            item.config(text=f"{state}     {i+1}   {STEPS[i]}", fg=color)

    def work():
        try:
            events.put(("done", run(lambda stage: events.put(("step", stage)))))
        except RuntimeError as exc:
            events.put(("error", str(exc)))
        except (OSError, ValueError, subprocess.SubprocessError):
            events.put(("error", "请检查演示目录写入权限和本机运行环境。"))

    def open_path(path):
        try:
            os.startfile(path)
        except OSError:
            messagebox.showerror("打开失败", "请检查成品是否存在，以及本机是否有 MP4 播放器。")

    def poll():
        nonlocal running
        while not events.empty():
            kind, value = events.get_nowait()
            if kind == "step":
                show(value)
                continue
            running = False
            bar.stop()
            start.config(state="normal", text="再次演示")
            if kind == "done":
                show(len(STEPS))
                result.config(text=f"核验通过    隐形编号 {value} 与导出记录一致。", fg="#08765b")
                play.config(state="normal", command=lambda: open_path(OUTPUT / f"demo-{value}.mp4"))
                folder.config(state="normal")
            else:
                for item in labels:
                    if item.cget("text").startswith("进行中"):
                        item.config(text=item.cget("text").replace("进行中", "未通过"), fg="#ab3030")
                result.config(text=value, fg="#ab3030")
        if running:
            root.after(150, poll)

    def begin():
        nonlocal running
        running = True
        for button in (start, play, folder):
            button.config(state="disabled")
        show(0)
        result.config(text="正在处理，请稍候。演示成品会保留在本机。", fg="#1255bb")
        bar.start()
        threading.Thread(target=work, daemon=True).start()
        root.after(150, poll)

    def close():
        if running:
            result.config(text="请等待本轮处理完成后关闭窗口。")
        else:
            root.destroy()

    start = tk.Button(controls, text="开始演示", command=begin, bg="#1554ae", fg="white")
    play = tk.Button(controls, text="播放成品", state="disabled")
    folder = tk.Button(controls, text="打开成品目录", command=lambda: open_path(OUTPUT), state="disabled")
    for button in (start, play, folder):
        button.config(font=("Microsoft YaHei UI", 11), relief="flat", padx=16, pady=7)
        button.pack(side="left", padx=(0, 12))
    show(-1)
    root.protocol("WM_DELETE_WINDOW", close)
    root.mainloop()


if __name__ == "__main__":
    main()
