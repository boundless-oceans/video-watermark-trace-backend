"""Inspect an authorized recorder, search recordings or import a selected segment."""

import argparse
import errno
import getpass
import json
import shutil
import sqlite3
import ssl
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

from .config import load_settings, nvr_endpoint as endpoint
from .nvr import Segment, import_segment, search_result
from . import recordings
from .errors import ApiError
from .nvr_tls import client_context

INFO = "/ISAPI/System/deviceInfo"
CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
SEARCH = "/ISAPI/ContentMgmt/search"
DOWNLOAD = "/ISAPI/ContentMgmt/download"
PAGE_SIZE = 40
MAX_PAGES = 25
MAX_XML = 1024 * 1024


class ProbeError(Exception):
    pass


class AuthenticationRejected(ProbeError):
    """Only the final response after HTTPX's normal challenge exchange reaches _read."""

    def __init__(self, response):
        super().__init__("http_401")
        # Retain no challenge, request, response body, or credential material.
        self.digest_sent = response.request.headers.get("Authorization", "").startswith("Digest ")


class DownloadRejected(ProbeError):
    def __init__(self, response):
        super().__init__(f"http_{response.status_code}")
        self.details = {}
        if response.status_code != 400:
            return
        try:
            # Bound error reads and never log arbitrary device text or playback URLs.
            data = bytearray()
            for chunk in response.iter_raw():
                if len(data) + len(chunk) > 8192:
                    return
                data.extend(chunk)
            text = data.decode("utf-8-sig")
            if "<!DOCTYPE" in text or "\x00" in text:
                return
            root = ET.fromstring(text)
            if root.tag.split("}")[-1] != "ResponseStatus":
                return
            code = (root.findtext("{*}statusCode") or "").strip()
            if code.isascii() and code.isdecimal() and len(code) <= 3:
                self.details["device_status"] = int(code)
            sub = (root.findtext("{*}subStatusCode") or "").strip()
            if sub in {"notSupport", "badXmlContent", "badXmlFormat", "invalidOperation",
                       "badParameters", "invalidParam", "invalidXMLContent", "invalidXMLFormat",
                       "methodNotAllowed", "noRecord", "notFound", "deviceBusy", "badRequest"}:
                self.details["device_reason"] = sub
        except (httpx.HTTPError, httpx.StreamError, UnicodeError, ET.ParseError, ValueError):
            return


class DownloadSizeError(ProbeError):
    def __init__(self, reason, limit, declared=None):
        super().__init__("invalid_download_size")
        self.details = {"size_reason": reason, "limit_bytes": limit}
        if declared is not None:
            self.details["declared_bytes"] = declared


class InsufficientSpace(ProbeError):
    def __init__(self, location, required, free):
        super().__init__("insufficient_disk_space")
        self.details = {"location": location, "required_bytes": required, "free_bytes": free}


def _require_space(directory: Path, location: str, required: int) -> None:
    free = shutil.disk_usage(directory).free
    if free < required:
        raise InsufficientSpace(location, required, free)


def _check_download_space(staging: Path, library: Path, size: int, reserve: int) -> None:
    # The original, a possible remux and the library copy can coexist.
    if staging.stat().st_dev == library.stat().st_dev:
        _require_space(staging, "shared", 3 * size + reserve)
    else:
        _require_space(staging, "staging", 2 * size + reserve)
        _require_space(library, "library", size + reserve)


def _read(client, path, expected, body=None):
    headers = {"Accept": "application/xml", "Accept-Encoding": "identity"}
    if body is not None:
        headers["Content-Type"] = "application/xml; charset=utf-8"
    with client.stream("GET" if body is None else "POST", path, headers=headers, content=body) as response:
        if response.status_code == 401:
            raise AuthenticationRejected(response)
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


def download_capabilities(client):
    root = _read(client, DOWNLOAD + "/capabilities", "DownloadAbility")

    def supported(key):
        values = [(node.text or "").strip().lower() for node in root
                  if node.tag.split("}")[-1].lower() == key.lower()]
        if len(values) != 1:
            return None
        return {"true": True, "false": False, "1": True, "0": False}.get(values[0])

    return supported("isSupportDownloadbyTime"), supported("isSupportDownloadbyFileName")


def inspect_device(client, *, on_channels=None, diagnostics=False):
    info = _read(client, INFO, "DeviceInfo")
    result = {"model": _field(info, "model"), "firmware": _field(info, "firmwareVersion")}
    if on_channels:
        on_channels()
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
        if diagnostics and isinstance(exc, AuthenticationRejected):
            result["digest_sent"] = exc.digest_sent
        return {**result, "status": "channels_unavailable", "reason": str(exc), "stage": "channels"}
    return {**result, "status": "read_complete", "input_ids": sorted(ids)}


class MissingTimeZone(ValueError):
    pass


def _time(value):
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.utcoffset() is None:
        raise MissingTimeZone("Missing time zone")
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
    # Older RaCM examples wrap the UUID in one pair of braces.
    if _field(root, "searchID").lower() not in (search_id, "{" + search_id + "}"):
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
        except MissingTimeZone:
            raise ProbeError("missing_time_zone") from None
        except (ValueError, OverflowError):
            raise ProbeError("invalid_time_span") from None
    return segments, status == "MORE"


def _search(client, query):
    search_id = str(uuid4())
    offset = 0
    seen = {}
    for _ in range(MAX_PAGES):
        body = _search_body(query, search_id, offset)
        root = _read(client, SEARCH, "CMSearchResult", body)
        segments, more = _page(root, search_id, query.channel)
        if more and all(segment in seen for segment in segments):
            raise ProbeError("search_stalled")
        for segment, item in zip(segments, root.findall("{*}matchList/{*}searchMatchItem"), strict=True):
            if segment == query:
                uris = item.findall("{*}mediaSegmentDescriptor/{*}playbackURI")
                value = (uris[0].text or "").strip() if len(uris) == 1 else ""
                seen.setdefault(segment, set()).add(value)
            else:
                seen.setdefault(segment, set())
        offset += len(segments)
        if not more:
            return seen
    raise ProbeError("search_limit")


def search_recordings(client, query):
    return search_result(query, _search(client, query))


def _selected_body(matches, host, segment, *, time_only=False):
    if segment not in matches:
        raise ProbeError("exact_segment_required")
    candidates = matches[segment]
    if len(candidates) != 1:
        raise ProbeError("ambiguous_recording")
    uri, = candidates
    return _download_body(uri, host, segment, time_only=time_only)


def check_selection(client, query):
    """Inspect the index only. Never return playback URLs or send a download request."""
    matches = _search(client, query)
    result = search_result(query, matches)
    try:
        _selected_body(matches, client.base_url.host, query)
    except ProbeError as exc:
        result["selection"] = str(exc)
    except ValueError:
        result["selection"] = "invalid_playback_uri"
    else:
        result["selection"] = "ready"
    return result


def _download_body(uri, host, segment, *, time_only=False):
    if not uri or len(uri) > 4096 or not uri.isprintable():
        raise ProbeError("invalid_playback_uri")
    parsed = urlsplit(uri)
    track_path = f"/streaming/tracks/{segment.channel}"
    if (parsed.scheme != "rtsp" or parsed.hostname != host or parsed.username is not None
            or parsed.fragment or parsed.path.rstrip("/").lower() not in (track_path, "/isapi" + track_path)):
        raise ProbeError("invalid_playback_uri")
    params = parse_qs(parsed.query, keep_blank_values=True)
    bounds = []
    for key, instant in (("starttime", segment.start), ("endtime", segment.end)):
        compact = instant.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        if key in params and params[key] not in ([_utc(instant)], [compact]):
            raise ProbeError("playback_time_mismatch")
        if time_only:
            if instant.microsecond:
                raise ProbeError("playback_time_mismatch")
            bounds.append(f"{key}={compact}")
    if time_only:
        # Some file-oriented indexes include the entire backing file in the URI.
        # Never discard unknown vendor parameters or silently retry a download.
        if params.keys() - {"starttime", "endtime", "name", "size"}:
            raise ProbeError("unsupported_playback_parameters")
        timed_uri = parsed._replace(query="&".join(bounds)).geturl()
        if timed_uri == uri:
            raise ProbeError("already_time_only")
        uri = timed_uri
    root = ET.Element("downloadRequest", version="1.0", xmlns="http://www.isapi.org/ver20/XMLSchema")
    ET.SubElement(root, "playbackURI").text = uri
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _download_length(headers, limit: int) -> int | None:
    length = headers.get("content-length")
    transfer = headers.get("transfer-encoding")
    if transfer is not None:
        # httpx verifies the terminating chunk. A bare disconnect cannot prove completion.
        if transfer.strip().lower() == "chunked" and length is None:
            return None
        raise DownloadSizeError("conflicting_headers" if length is not None else "unsupported_transfer", limit)
    if length is None:
        close = "close" in [v.strip().lower() for v in headers.get("connection", "").split(",")]
        raise DownloadSizeError("close_delimited" if close else "missing_length", limit)
    if not length or not length.isascii() or not length.isdecimal() or len(length) > 20:
        raise DownloadSizeError("malformed_length", limit)
    size = int(length)
    if not 0 < size <= limit:
        raise DownloadSizeError("empty" if size == 0 else "declared_over_limit", limit, size)
    return size


def _show_progress(received: int, total: int | None, elapsed: float) -> None:
    mib = 1024 * 1024
    speed = f"{received / mib / elapsed:.2f}" if elapsed > 0 else "--"
    if total is None:
        line = f"下载 {received / mib:.2f} MiB  总大小未知  平均 {speed} MiB/s"
    else:
        percent = received * 100 // total
        line = f"下载 {percent:3d}%  {received / mib:.2f} / {total / mib:.2f} MiB  平均 {speed} MiB/s"
    print(f"\r{line:<62}", file=sys.stderr, end="", flush=True)
    if received == total:
        print("\n下载完成，正在校验并登记录像…", file=sys.stderr, flush=True)


class IsapiRecorder:
    def __init__(self, client, settings, progress=None, *, time_only=False):
        self.client = client
        self.time_only = time_only
        self.settings = settings
        self.progress = progress
        self.matches = {}
        self.stage = "storage"

    def search(self, query):
        self.stage = "search"
        self.matches = _search(self.client, query)
        if query not in self.matches:
            raise ProbeError("exact_segment_required")
        self.stage = "storage"
        return list(self.matches)

    def download(self, segment, target):
        from .assets import MAX_FILE_BYTES

        limit = min(MAX_FILE_BYTES, self.settings.nvr_download_limit_mib * 1024**2)

        self.stage = "selection"
        body = _selected_body(self.matches, self.client.base_url.host, segment, time_only=self.time_only)
        headers = {"Content-Type": "application/xml", "Accept-Encoding": "identity"}
        self.stage = "storage"
        with TemporaryDirectory(dir=self.settings.data_dir) as tmp:
            staging = Path(tmp)
            raw = staging / "download.bin"
            self.stage = "download"
            method = "GET" if self.time_only else "POST"
            with self.client.stream(method, DOWNLOAD, content=body, headers=headers) as response:
                if response.status_code != 200:
                    if self.time_only:
                        raise DownloadRejected(response)
                    raise ProbeError(f"http_{response.status_code}")
                expected = _download_length(response.headers, limit)
                self.stage = "storage"
                reserve = self.settings.nvr_disk_reserve_mib * 1024**2
                library = self.settings.recordings_root
                _check_download_space(staging, library, expected or limit, reserve)
                self.stage = "download"
                with raw.open("xb") as out:
                    if self.progress:
                        started = last = monotonic()
                        self.progress(0, expected, 0.0)
                    for chunk in response.iter_raw(chunk_size=65536):
                        if expected is None and out.tell() + len(chunk) > limit:
                            raise DownloadSizeError("stream_over_limit", limit)
                        if expected is not None and out.tell() + len(chunk) > expected:
                            raise ProbeError("incomplete_download")
                        out.write(chunk)
                        if self.progress and (expected is None or out.tell() < expected):
                            now = monotonic()
                            if now - last >= 0.5:
                                self.progress(out.tell(), expected, now - started)
                                last = now
                    received = out.tell()
                    if not received or (expected is not None and received != expected):
                        raise ProbeError("incomplete_download")
            if self.progress:
                self.progress(received, received, monotonic() - started)
            return self._store_media(segment, raw, target, reserve)

    def _store_media(self, segment, raw, target, reserve):
        from .assets import MAX_FILE_BYTES, prepare_staged_media

        library = self.settings.recordings_root
        self.stage = "media"
        media = prepare_staged_media(raw, self.settings,
                                     expected_seconds=(segment.end - segment.start).total_seconds())
        if media.container != "mp4":
            raise ProbeError("unsupported_container")
        if media.size > MAX_FILE_BYTES:
            raise ProbeError("invalid_download_size")
        self.stage = "storage"
        _require_space(library, "library", media.size + reserve)
        with media.path.open("rb") as source:
            shutil.copyfileobj(source, target)
        return media.size


def _connection_status(exc: httpx.ConnectError) -> str:
    # httpx wraps the original SSL error via httpcore.
    cause = exc.__cause__
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "tls_failed"
        if isinstance(cause, ssl.SSLError):
            return "tls_handshake_failed"
        cause = cause.__cause__
    return "tls_failed" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else "connect_failed"


def run(origin, username, password, ca, timeout, query=None, *, import_settings=None, camera=None, progress=None,
        selection_only=False, diagnostics=False, time_only=False, playback=None):
    recorder = None
    stage = "certificate"

    def failure(status):
        return {"status": status, "stage": recorder.stage if recorder else stage}

    def reading_channels():
        nonlocal stage
        stage = "channels"

    try:
        context = client_context(origin, ca)
        stage = "device" if query is None else "search"
        with httpx.Client(base_url=origin, auth=httpx.DigestAuth(username, password), verify=context,
                          timeout=timeout, trust_env=False, follow_redirects=False) as client:
            if selection_only:
                if query is None or import_settings is not None:
                    return failure("invalid_request")
                return check_selection(client, query)
            if import_settings is None:
                if query is None:
                    return inspect_device(client, on_channels=reading_channels, diagnostics=diagnostics)
                return search_recordings(client, query)
            if playback:
                from .hikvision_playback import PlaybackRecorder
                recorder = PlaybackRecorder(client, import_settings, progress, playback, username, password)
            else:
                recorder = IsapiRecorder(client, import_settings, progress, time_only=time_only)
            recordings.initialize_recordings(import_settings.data_dir)
            try:
                entry = import_segment(recorder, query, import_settings.data_dir,
                                       import_settings.recordings_root, camera_id=camera,
                                       origin=str(client.base_url))
                reused = False
            except recordings.AlreadyImported as previous:
                entry = previous.recording
                reused = True
            except recordings.RecordingUnavailable:
                return failure("previous_import_unavailable")
            return {"status": "import_complete", "reused": reused, "recording_id": entry.recording_id,
                    "camera_id": entry.camera_id, "track": query.channel,
                    "start": _utc(entry.starts_at), "end": _utc(entry.ends_at)}
    except KeyboardInterrupt:
        return failure("cancelled")
    except ApiError as exc:
        return failure(exc.code)
    except sqlite3.Error:
        return failure("storage_unavailable")
    except httpx.RemoteProtocolError:
        return failure("incomplete_response")
    except InsufficientSpace as exc:
        return failure(str(exc)) | exc.details
    except (DownloadSizeError, DownloadRejected) as exc:
        return failure(str(exc)) | (exc.details if diagnostics else {})
    except AuthenticationRejected as exc:
        return failure(str(exc)) | ({"digest_sent": exc.digest_sent} if diagnostics else {})
    except ProbeError as exc:
        return failure(str(exc))
    except httpx.TimeoutException:
        return failure("timeout")
    except httpx.ConnectError as exc:
        return failure(_connection_status(exc))
    except httpx.ReadError:
        return failure("read_failed")
    except OSError as exc:
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
            return failure("insufficient_disk_space")
        return failure("ca_unavailable" if stage == "certificate" else "storage_unavailable")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, NotImplementedError, OverflowError):
        return failure("request_failed")


def main(argv=None):
    parser = argparse.ArgumentParser(description="读取获授权 NVR 的设备信息，或按指定轨道和时段查询历史录像。")
    parser.add_argument("origin", help="仅 HTTPS 根地址，例如 https://nvr.example.test")
    parser.add_argument("--ca", type=Path, help="管理员提供的可信 PEM 证书")
    parser.add_argument("--track", help="录像轨道编号，须与 --start、--end 同时指定")
    parser.add_argument("--start", help="开始时间，含时区，精确到秒")
    parser.add_argument("--end", help="结束时间，含时区，精确到秒")
    parser.add_argument("--import-as", metavar="CAMERA", help="下载完整匹配的单段录像，按指定机位代号登记")
    parser.add_argument("--no-progress", action="store_true", help="关闭交互终端的下载进度")
    args = parser.parse_args(argv)
    try:
        origin = endpoint(args.origin)
        settings = load_settings()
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
    if args.import_as is not None:
        if not query or not settings.recordings_root:
            parser.error("导入需要指定查询条件并配置 recordings_root。")
        if not args.import_as.strip() or len(args.import_as) > 80 or not args.import_as.isprintable():
            parser.error("请填写有效的机位代号。")
    if not sys.stdin.isatty():
        parser.error("请在交互终端运行。")
    try:
        print("设备测试账号：", file=sys.stderr, end="", flush=True)
        username = input().strip()
        password = getpass.getpass("设备密码：")
    except (KeyboardInterrupt, EOFError):
        return 1
    if not username or not password:
        parser.error("账号和密码不能为空。")
    progress = _show_progress if args.import_as and not args.no_progress and sys.stderr.isatty() else None
    result = run(origin, username, password, args.ca, settings.probe_timeout_seconds, query,
                 import_settings=settings if args.import_as else None, camera=args.import_as, progress=progress)
    if progress and result.get("stage") == "download":
        print(file=sys.stderr)
    print(json.dumps(result))
    return 0 if result["status"] in ("read_complete", "search_complete", "import_complete") else 1


if __name__ == "__main__":
    raise SystemExit(main())
