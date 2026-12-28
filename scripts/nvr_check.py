"""Interactive read-only check of one administrator-provided ISAPI endpoint."""

import getpass
import re
import socket
import ssl
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from vwt_api import hikvision_isapi as api
from vwt_api.config import load_settings
from vwt_api.nvr import Segment
from vwt_api.nvr_tls import client_context


HINTS = {
    "already_time_only": "原地址已按相同起止时间请求，未重复下载。",
    "unsupported_playback_parameters": "回放地址含其他设备参数，未改写或下载。",
    "exact_segment_required": "请核对录像索引是否存在起止完全一致的单段。",
    "ambiguous_recording": "同一时段对应多个下载地址，无法唯一选择。",
    "invalid_playback_uri": "下载地址缺失或设备、轨道、地址格式不匹配。请勿发送原始地址。",
    "playback_time_mismatch": "下载地址中的时间与查询时段不符，已停止。",
    "invalid_download_size": "响应长度或传输方式异常，或已超过大小限制。请先核对短片范围。",
    "incomplete_download": "实际接收字节与声明长度不符，未登记。",
    "incomplete_response": "传输中断或分块响应不完整，未登记。",
    "insufficient_disk_space": "本地暂存目录或录像库可用空间不足。",
    "storage_unavailable": "请检查本地库目录、数据库和写入权限。",
    "media_probe_failed": "请核对视频格式、转封装结果及实际时长与申请时长。",
    "unsupported_container": "当前无法将返回的录像作为 MP4 入库。",
    "http_401": "请停止尝试，请管理员核对专用账号及 Digest 认证方式。",
    "http_403": "请停止尝试，请管理员核对该操作的授权。",
    "http_404": "请管理员确认此型号和固件是否提供该 ISAPI 接口。",
    "tls_failed": "请核对证书信任、访问主机名和本机时间，保留证书校验。",
    "tls_handshake_failed": "TLS 握手失败，请管理员核对 HTTPS 端口和设备支持的 TLS 版本。请勿降低安全设置。",
    "ca_unavailable": "请核对本机 PEM 文件路径、格式及读取权限。",
    "connect_failed": "请管理员确认测试网络可达该设备的 HTTPS 端口。",
    "timeout": "请求超时，请管理员核对设备负载和网络连接。",
    "unexpected_response": "返回内容与预期不符，请核对设备接口和固件。",
    "missing_time_zone": "录像机返回的片段时间缺少时区，请核对固件的时间格式。手机时间换算无法补全时区。",
    "cancelled": "已取消。",
}


def _beijing_time(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=8)))


def _estimate_playback_time():
    print("请使用同一时刻的两次读数，均为北京时间，包含日期和秒。")
    print("若录像期间发生过校时或偏差不稳定，请直接使用本地回放时间轴。")
    phone = _beijing_time(input("对照时刻的手机时间：").strip())
    recorder = _beijing_time(input("同一时刻的录像机系统时间：").strip())
    event = _beijing_time(input("要查的事件实际发生时间：").strip())
    offset = recorder - phone
    start = event + offset
    end = start + timedelta(minutes=1)
    print(f"录像机相对手机偏差 {int(offset.total_seconds()):+d} 秒。")
    print(f"预计回放查询范围（UTC+8）{start:%Y-%m-%d %H:%M:%S} 至 {end:%Y-%m-%d %H:%M:%S}")
    if input("核对日期和时段后输入 Y 继续，其他输入取消：").strip().upper() == "Y":
        return start
    return None


def read_window():
    track = input("管理员确认的录像轨道号（直接回车跳过查询）：").strip()
    if not track:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,9}", track):
        raise ValueError
    text = input("回放时间轴起点（UTC+8），例如 2026-01-01 08:00:00，或输入 T 按手机时间换算（查 1 分钟）：").strip()
    start = _estimate_playback_time() if text.upper() == "T" else _beijing_time(text)
    if start is None:
        return None
    return Segment(track, start, start + timedelta(minutes=1))


def index_coverage(query, items):
    """Count the union of indexed intervals clipped to the requested window."""
    spans = sorted((api._time(item["start"]), api._time(item["end"])) for item in items)
    cursor = query.start
    covered = timedelta()
    for start, end in spans:
        left, right = max(cursor, start), min(query.end, end)
        if left < right:
            covered += right - left
            cursor = right
    return covered


def report(result, query=None):
    status = result["status"]
    if status in ("read_complete", "channels_unavailable"):
        print("设备型号", result["model"], " 固件", result["firmware"])
    if status == "read_complete":
        print("设备信息读取成功，已配置输入通道数", len(result["input_ids"]))
        print("输入通道号与录像轨道号可能不同，请向管理员确认。")
        return True
    if status == "search_complete":
        count = len(result["items"])
        print("查询成功，相交录像片段数", count)
        if not count:
            print("请核对录像轨道号、设备时区和本地回放时段。")
        elif query is not None:
            covered = index_coverage(query, result["items"])
            duration = query.end - query.start
            seconds = str(covered.total_seconds()).removesuffix(".0")
            print(f"录像索引覆盖 {seconds} / {int(duration.total_seconds())} 秒。")
            if covered < duration:
                print("索引只覆盖部分时段，请对照录像机本地回放核实。")
            else:
                print("索引覆盖整个查询时段，尚未验证实际画面连续性。")
                if not any(api._time(i["start"]) == query.start and api._time(i["end"]) == query.end
                           for i in result["items"]):
                    print("没有起止完全一致的单段，当前导入会拒绝。请勿扩大申请范围。")
        return True
    code = result.get("reason", status)
    print("检查未完成，阶段", result["stage"], " 状态", status)
    if "device_status" in result or "device_reason" in result:
        print("设备状态码", result.get("device_status", "未知"), "原因", result.get("device_reason", "未识别"))
    if status == "invalid_download_size" and result.get("size_reason"):
        hints = {
            "conflicting_headers": "设备同时返回长度和传输编码，无法确定下载边界。",
            "unsupported_transfer": "设备使用了暂不支持的传输编码。",
            "close_delimited": "设备标记关闭连接，未提供长度或分块结束标记。",
            "missing_length": "设备未提供长度或分块传输标记。",
            "malformed_length": "设备返回的长度格式无效。",
            "empty": "设备声明录像长度为零。",
            "declared_over_limit": "设备声明的文件超过上限，已在读取正文前停止。",
            "stream_over_limit": "分块数据超过上限，已中止接收。",
        }
        reason = result["size_reason"]
        print(hints.get(reason, HINTS[status]), reason)
        if "declared_bytes" in result:
            print("声明字节数", result["declared_bytes"], "上限", result["limit_bytes"])
        print("未入库。请保留以上提示，暂不重复下载。")
        return False
    if code != status:
        print("原因", code)
    if code == "http_401" and "digest_sent" in result:
        if result["digest_sent"]:
            print("已发送 Digest 认证，设备仍返回 401。请核对设备端的登录日志和账号状态。")
        else:
            print("本次请求未发送 Digest 认证。请核对设备提供的认证方式。")
        print("已停止，请勿连续尝试。")
        return False
    print(HINTS.get(code, "请记录阶段和状态，交由管理员核对设备兼容性。"))
    return False


def main():
    if not sys.stdin.isatty():
        print("请在交互终端运行。")
        return 1
    print("仅检查一台已获授权的设备，不下载录像、不改配置。")
    try:
        mode = input("1 读取设备和通道信息，2 仅查询已知轨道，3 仅检查本机有线网络或 Wi-Fi，回车退出：").strip()
        if mode == "3":
            from scripts.nvr_network import check

            return check()
        if mode not in ("1", "2"):
            return 0
        address = input("管理员提供的 HTTPS 根地址（不含账号和密码）：").strip()
        if not address:
            return 0
        try:
            origin = api.endpoint(address)
            timeout = load_settings().probe_timeout_seconds
        except ValueError:
            print("请检查后端配置和 HTTPS 根地址。只支持 HTTP 时请先与管理员确认接入方式。")
            return 1
        pem = input("可信 PEM 文件路径，使用系统信任直接回车：").strip().strip('"')
        ca = Path(pem) if pem else None
        if ca is not None:
            try:
                if ca.drive.startswith("\\\\") or not ca.is_file():
                    raise ValueError
                context = client_context(origin, ca)
            except (OSError, ValueError):
                report({"stage": "certificate", "status": "ca_unavailable"})
                return 1
            if ca.name.lower().endswith(".pin.pem"):
                target = urlsplit(str(origin))
                try:
                    with socket.create_connection((target.hostname, target.port or 443), timeout) as sock:
                        with context.wrap_socket(sock, server_hostname=target.hostname):
                            print("证书指纹、有效期和设备 IP 校验通过。")
                except ssl.SSLCertVerificationError as exc:
                    print({9: "证书尚未生效，请核对证书生效时间和电脑时间。",
                           10: "证书已过期，请更新证书。"}.get(
                               getattr(exc, "verify_code", None), "设备证书校验失败，请核对证书和设备 IP。"))
                    return 1
                except OSError:
                    print("无法完成 HTTPS 握手，请核对网络和设备设置。")
                    return 1
        query = read_window() if mode == "2" else None
        if mode == "2" and query is None:
            return 0
        username = input("设备专用账号：").strip()
        if not username:
            return 0
        password = getpass.getpass("设备密码（输入时不显示）：")
        if not password:
            return 0
        args = (origin, username, password, ca, timeout)
        if not report(api.run(*args, query, diagnostics=True), query):
            return 1
        if mode == "1":
            print("仅在获准查询历史录像时继续。")
            query = read_window()
            if query and not report(api.run(*args, query, diagnostics=True), query):
                return 1
        return 0
    except (KeyboardInterrupt, EOFError):
        print("已取消。")
        return 1
    except (ValueError, OverflowError):
        print("请检查轨道号和北京时间格式。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
