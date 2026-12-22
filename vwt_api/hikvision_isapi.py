"""Read the model, firmware and configured input IDs of one authorized recorder."""

import argparse
import getpass
import json
import ssl
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from .config import load_settings

INFO = "/ISAPI/System/deviceInfo"
CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
MAX_XML = 1024 * 1024


class ProbeError(Exception):
    pass


def endpoint(value):
    url = httpx.URL(value)
    if (url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/"
            or url.fragment or url.port == 0 or "\\" in value):
        raise ValueError("Expected an HTTPS origin")
    return url


def _read(client, path, expected):
    with client.stream("GET", path, headers={"Accept": "application/xml", "Accept-Encoding": "identity"}) as response:
        if response.status_code != 200:
            raise ProbeError(f"http_{response.status_code}")
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > MAX_XML:
                raise ProbeError("response_too_large")
            data.extend(chunk)
    try:
        text = data.decode("utf-8-sig")
        if "<!DOCTYPE" in text or "\x00" in text:
            raise ProbeError("invalid_xml")
        root = ET.fromstring(text)
    except (UnicodeError, ET.ParseError, ValueError):
        raise ProbeError("invalid_xml") from None
    if root.tag.split("}")[-1] != expected:
        raise ProbeError("unexpected_response")
    return root


def _field(root, name):
    fields = root.findall("{*}" + name)
    if len(fields) != 1:
        raise ProbeError("invalid_fields")
    value = (fields[0].text or "").strip()
    if not value or len(value) > 128 or not value.isprintable():
        raise ProbeError("invalid_fields")
    return value


def inspect_device(client):
    info = _read(client, INFO, "DeviceInfo")
    result = {"model": _field(info, "model"), "firmware": _field(info, "firmwareVersion")}
    try:
        channels = _read(client, CHANNELS, "InputProxyChannelList")
        ids = set()
        for channel in channels:
            if channel.tag.split("}")[-1] != "InputProxyChannel":
                raise ProbeError("unexpected_response")
            value = _field(channel, "id")
            if not value.isascii() or not value.isdecimal() or int(value) <= 0 or int(value) in ids:
                raise ProbeError("invalid_channel_id")
            ids.add(int(value))
    except ProbeError as exc:
        return {**result, "status": "channels_unavailable", "reason": str(exc)}
    return {**result, "status": "read_complete", "input_ids": sorted(ids)}


def run(origin, username, password, ca, timeout):
    try:
        context = ssl.create_default_context(cafile=ca)
        with httpx.Client(base_url=origin, auth=httpx.DigestAuth(username, password), verify=context,
                          timeout=timeout, trust_env=False, follow_redirects=False) as client:
            return inspect_device(client)
    except ProbeError as exc:
        return {"status": str(exc)}
    except httpx.TimeoutException:
        return {"status": "timeout"}
    except httpx.ConnectError as exc:
        return {"status": "tls_failed" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else "connect_failed"}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, NotImplementedError, OSError):
        return {"status": "request_failed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="读取单台获授权 NVR 的型号、固件和数字输入通道编号。")
    parser.add_argument("origin", help="仅 HTTPS 根地址，例如 https://nvr.example.test")
    parser.add_argument("--ca", type=Path, help="管理员提供的可信 PEM 证书")
    args = parser.parse_args(argv)
    try:
        origin = endpoint(args.origin)
        timeout = load_settings().probe_timeout_seconds
    except (ValueError, httpx.InvalidURL):
        parser.error("请检查配置和 HTTPS 根地址，不要在地址中填写账号密码。")
    if not sys.stdin.isatty():
        parser.error("请在交互终端运行。")
    try:
        username = input("设备测试账号：").strip()
        password = getpass.getpass("设备密码：")
    except (KeyboardInterrupt, EOFError):
        return 1
    if not username or not password:
        parser.error("账号和密码不能为空。")
    result = run(origin, username, password, args.ca, timeout)
    print(json.dumps(result))
    return 0 if result["status"] == "read_complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
