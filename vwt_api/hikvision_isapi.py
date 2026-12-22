"""Read device details or search historical recordings on one authorized recorder."""

import argparse
import getpass
import json
import ssl
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from .config import load_settings
from .nvr import Segment

INFO = "/ISAPI/System/deviceInfo"
CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
SEARCH = "/ISAPI/ContentMgmt/search"
PAGE_SIZE = 40
MAX_PAGES = 25
MAX_XML = 1024 * 1024


class ProbeError(Exception):
    pass


def endpoint(value):
    url = httpx.URL(value)
    if (url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/"
            or url.fragment or url.port == 0 or "\\" in value):
        raise ValueError("Expected an HTTPS origin")
    return url


def _read(client, path, expected, body=None):
    headers = {"Accept": "application/xml", "Accept-Encoding": "identity"}
    if body is not None:
        headers["Content-Type"] = "application/xml; charset=utf-8"
    with client.stream("GET" if body is None else "POST", path, headers=headers, content=body) as response:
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


def _time(value):
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.utcoffset() is None:
        raise ValueError("Missing time zone")
    return parsed.astimezone(timezone.utc)


def _utc(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _search_body(query, search_id, offset):
    root = ET.Element("CMSearchDescription")
    ET.SubElement(root, "searchID").text = search_id
    ET.SubElement(ET.SubElement(root, "trackList"), "trackID").text = query.channel
    span = ET.SubElement(ET.SubElement(root, "timeSpanList"), "timeSpan")
    ET.SubElement(span, "startTime").text = _utc(query.start)
    ET.SubElement(span, "endTime").text = _utc(query.end)
    ET.SubElement(root, "maxResults").text = str(PAGE_SIZE)
    # The spelling is part of the NVR wire format.
    ET.SubElement(root, "searchResultPostion").text = str(offset)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _page(root, search_id, track):
    if _field(root, "searchID").lower() != search_id:
        raise ProbeError("search_id_mismatch")
    status = _field(root, "responseStatusStrg").upper()
    count = _field(root, "numOfMatches")
    entries = root.findall("{*}matchList/{*}searchMatchItem")
    if not count.isascii() or not count.isdecimal() or int(count) != len(entries) or len(entries) > PAGE_SIZE:
        raise ProbeError("invalid_match_count")
    if status in ("NO MATCHES", "NO MATCH") and not entries:
        return [], False
    if _field(root, "responseStatus").lower() != "true" or status not in ("OK", "MORE"):
        raise ProbeError("search_rejected")
    segments = []
    for item in entries:
        if _field(item, "trackID") != track:
            raise ProbeError("track_mismatch")
        spans = item.findall("{*}timeSpan")
        if len(spans) != 1:
            raise ProbeError("invalid_time_span")
        try:
            segments.append(Segment(track, _time(_field(spans[0], "startTime")),
                                    _time(_field(spans[0], "endTime"))))
        except (ValueError, OverflowError):
            raise ProbeError("invalid_time_span") from None
    return segments, status == "MORE"


def search_recordings(client, query):
    search_id = str(uuid4())
    offset = 0
    seen = set()
    for _ in range(MAX_PAGES):
        body = _search_body(query, search_id, offset)
        root = _read(client, SEARCH, "CMSearchResult", body)
        segments, more = _page(root, search_id, query.channel)
        if more and seen.issuperset(segments):
            raise ProbeError("search_stalled")
        seen.update(segments)
        offset += len(segments)
        if not more:
            items = [{"start": _utc(s.start), "end": _utc(s.end)}
                     for s in sorted(seen, key=lambda s: (s.start, s.end))
                     if s.start < query.end and s.end > query.start]
            return {"status": "search_complete", "track": query.channel, "items": items}
    raise ProbeError("search_limit")


def run(origin, username, password, ca, timeout, query=None):
    try:
        context = ssl.create_default_context(cafile=ca)
        with httpx.Client(base_url=origin, auth=httpx.DigestAuth(username, password), verify=context,
                          timeout=timeout, trust_env=False, follow_redirects=False) as client:
            return inspect_device(client) if query is None else search_recordings(client, query)
    except ProbeError as exc:
        return {"status": str(exc)}
    except httpx.TimeoutException:
        return {"status": "timeout"}
    except httpx.ConnectError as exc:
        return {"status": "tls_failed" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else "connect_failed"}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, NotImplementedError, OSError):
        return {"status": "request_failed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="读取获授权 NVR 的设备信息，或按指定轨道和时段查询历史录像。")
    parser.add_argument("origin", help="仅 HTTPS 根地址，例如 https://nvr.example.test")
    parser.add_argument("--ca", type=Path, help="管理员提供的可信 PEM 证书")
    parser.add_argument("--track", help="录像轨道编号，须与 --start、--end 同时指定")
    parser.add_argument("--start", help="开始时间，含时区，精确到秒")
    parser.add_argument("--end", help="结束时间，含时区，精确到秒")
    args = parser.parse_args(argv)
    try:
        origin = endpoint(args.origin)
        timeout = load_settings().probe_timeout_seconds
    except (ValueError, httpx.InvalidURL):
        parser.error("请检查配置和 HTTPS 根地址，不要在地址中填写账号密码。")
    query = None
    if any(value is not None for value in (args.track, args.start, args.end)):
        if not (args.track and args.start and args.end and args.track.isascii()
                and args.track.isdecimal() and 0 < len(args.track) <= 10 and int(args.track) > 0):
            parser.error("查询需同时提供正整数轨道号 --track 和 --start、--end。")
        try:
            query = Segment(str(int(args.track)), _time(args.start), _time(args.end))
            if query.start.microsecond or query.end.microsecond:
                raise ValueError
        except (ValueError, OverflowError):
            parser.error("请按时间先后输入带时区的 ISO 8601 整秒时间。")
    if not sys.stdin.isatty():
        parser.error("请在交互终端运行。")
    try:
        username = input("设备测试账号：").strip()
        password = getpass.getpass("设备密码：")
    except (KeyboardInterrupt, EOFError):
        return 1
    if not username or not password:
        parser.error("账号和密码不能为空。")
    result = run(origin, username, password, args.ca, timeout, query)
    print(json.dumps(result))
    return 0 if result["status"] in ("read_complete", "search_complete") else 1


if __name__ == "__main__":
    raise SystemExit(main())
