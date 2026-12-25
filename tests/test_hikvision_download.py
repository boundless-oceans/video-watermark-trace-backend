import errno
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from xml.etree import ElementTree as ET

import httpx

from vwt_api import hikvision_isapi as api, recordings
from vwt_api.config import Settings
from vwt_api.errors import ApiError
from vwt_api.storage import open_database


URI = "rtsp://nvr.test/Streaming/tracks/101/?starttime=20260101T000000Z&endtime=20260101T000006Z"


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.library = root / "library"
        self.library.mkdir()
        self.settings = Settings(data_dir=root / "data", recordings_root=self.library)
        recordings.initialize_recordings(self.settings.data_dir)
        self.query = api.Segment("101", api._time("2026-01-01T08:00:00+08:00"), api._time("2026-01-01T08:00:06+08:00"))
        self.downloads = 0

    def ingest(self, uris=(URI,), size="5", end="2026-01-01T00:00:06Z", status=200):
        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.host, "nvr.test")
            xml = ET.fromstring(request.content)
            if request.url.path == api.SEARCH:
                entries = "".join(
                    f"<searchMatchItem><trackID>101</trackID><timeSpan><startTime>2026-01-01T00:00:00Z</startTime>"
                    f"<endTime>{end}</endTime></timeSpan><mediaSegmentDescriptor>"
                    f"<playbackURI>{uri.replace('&', '&amp;')}</playbackURI></mediaSegmentDescriptor></searchMatchItem>"
                    for uri in uris)
                return httpx.Response(200, text=(
                    f"<CMSearchResult><searchID>{xml.findtext('searchID')}</searchID>"
                    f"<responseStatus>true</responseStatus><responseStatusStrg>OK</responseStatusStrg>"
                    f"<numOfMatches>{len(uris)}</numOfMatches><matchList>{entries}</matchList></CMSearchResult>"))
            self.downloads += 1
            self.assertEqual(request.url.path, api.DOWNLOAD)
            self.assertEqual(xml.findtext("{*}playbackURI"), uris[0])
            return httpx.Response(status, headers={"Content-Length": size}, stream=httpx.ByteStream(b"video"))

        with httpx.Client(base_url="https://nvr.test", transport=httpx.MockTransport(respond)) as client:
            return api.import_segment(api.IsapiRecorder(client, self.settings), self.query,
                                      self.settings.data_dir, self.library, camera_id="LAB-01")

    def assert_empty(self):
        self.assertFalse(list(self.library.iterdir()))
        with open_database(self.settings.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recordings").fetchone()[0], 0)

    def run_import(self, handler, progress=None, diagnostics=False, time_only=False):
        client = httpx.Client(base_url="https://nvr.test", transport=httpx.MockTransport(handler))
        with patch.object(httpx, "Client", return_value=client):
            return api.run("https://nvr.test", "test", "secret", None, 5, self.query,
                           import_settings=self.settings, camera="LAB-01", progress=progress,
                           diagnostics=diagnostics, time_only=time_only)

    def test_time_only_keeps_verified_bounds_and_size_limit(self):
        file_uri = URI + "&name=sample&size=1064678060"
        self.settings = self.settings.model_copy(update={"nvr_download_limit_mib": 32})
        sent = []

        def download(request):
            sent.append((request.method, ET.fromstring(request.content).findtext("{*}playbackURI")))
            return httpx.Response(200, headers={"Content-Length": "1064678060"}, stream=httpx.ByteStream(b""))

        with patch.object(api, "_search", return_value={self.query: {file_uri}}):
            for mode in (False, True):
                result = self.run_import(download, diagnostics=True, time_only=mode)
                self.assertEqual(result["size_reason"], "declared_over_limit")
                self.assertEqual(result["limit_bytes"], 33554432)
                self.assert_empty()
        self.assertEqual(sent, [("POST", file_uri), ("GET", URI)])

    def test_capabilities_are_read_only_and_missing_is_unknown(self):
        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, api.DOWNLOAD + "/capabilities")
            return httpx.Response(200, text=xml)

        with httpx.Client(base_url="https://nvr.test", transport=httpx.MockTransport(respond)) as client:
            for fields, expected in [
                ("", (None, None)),
                ("<isSupportDownloadbyTime>false</isSupportDownloadbyTime>"
                 "<isSupportDownloadbyFileName>true</isSupportDownloadbyFileName>", (False, True)),
                ("<isSupportDownloadByTime>1</isSupportDownloadByTime>", (True, None)),
            ]:
                xml = f'<DownloadAbility xmlns="urn:test">{fields}</DownloadAbility>'
                self.assertEqual(api.download_capabilities(client), expected)

    def test_time_only_rejection_is_bounded_and_redacted(self):
        for body, details in [
            (b'<ResponseStatus xmlns="urn:test"><statusCode>6</statusCode>'
             b'<subStatusCode>badXmlContent</subStatusCode><statusString>secret</statusString>'
             b'</ResponseStatus>', {"device_status": 6, "device_reason": "badXmlContent"}),
            (b"<ResponseStatus><subStatusCode>secret</subStatusCode></ResponseStatus>", {}),
            (b"<ResponseStatus><statusCode>6</statusCode>" + b" " * 8192 + b"</ResponseStatus>", {}),
            (b"not XML", {}),
        ]:
            with patch.object(api, "_search", return_value={self.query: {URI + "&size=123"}}):
                result = self.run_import(lambda _: httpx.Response(400, stream=httpx.ByteStream(body)),
                                         diagnostics=True, time_only=True)
                self.assertEqual(result, {"status": "http_400", "stage": "download"} | details)
                self.assert_empty()

    def test_time_only_never_relaxes_selection_or_repeats_identical_request(self):
        for candidates, reason in [
            ({URI}, "already_time_only"),
            ({URI + "&token=private"}, "unsupported_playback_parameters"),
            ({URI + "&name=x", URI + "&name=y"}, "ambiguous_recording"),
            ({URI.replace("000006Z", "000007Z") + "&size=9"}, "playback_time_mismatch"),
            ({URI.replace("101/", "102/") + "&name=x"}, "invalid_playback_uri"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(api.ProbeError, reason):
                api._selected_body({self.query: candidates}, "nvr.test", self.query, time_only=True)

    def test_time_only_uses_exact_index_times_when_file_uri_omits_them(self):
        uri = URI.split("?")[0] + "?name=sample&size=1234"
        body = api._selected_body({self.query: {uri}}, "nvr.test", self.query, time_only=True)
        self.assertEqual(ET.fromstring(body).findtext("{*}playbackURI"), URI)

    def test_diagnostics_reject_bad_headers_without_reading_or_echoing_them(self):
        def unread():
            self.fail("unexpected body read")
            yield b""

        for headers, reason in [
            ({}, "missing_length"),
            ({"Connection": "Close"}, "close_delimited"),
            ({"Content-Length": "secret"}, "malformed_length"),
            ({"Content-Length": "0"}, "empty"),
            ({"Content-Length": "999999999999"}, "declared_over_limit"),
            ({"Transfer-Encoding": "secret"}, "unsupported_transfer"),
            ({"Transfer-Encoding": "chunked", "Content-Length": "1"}, "conflicting_headers"),
        ]:
            with self.subTest(reason=reason), patch.object(api, "_search", return_value={self.query: {URI}}):
                result = self.run_import(lambda _: httpx.Response(
                    200, headers=headers, stream=httpx.ByteStream(unread())), diagnostics=True)
                self.assertEqual(result["size_reason"], reason)
                self.assertNotIn("secret", str(result))
                self.assert_empty()

    def test_progress_counts_bytes_and_limits_refresh(self):
        size = 3 * 65536

        def download(request):
            return httpx.Response(200, headers={"Content-Length": str(size)}, stream=httpx.ByteStream(b"x" * size))

        updates = []
        with patch.object(api, "_search", return_value={self.query: {URI}}), \
                patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")), \
                patch.object(api, "monotonic", side_effect=[10, 10.1, 10.5, 11]):
            result = self.run_import(download, lambda *args: updates.append(args))
        self.assertEqual(result["status"], "import_complete")
        self.assertEqual(updates, [(0, size, 0), (131072, size, 0.5), (size, size, 1)])

    def test_short_clip_limit_rejects_large_header_before_reading(self):
        self.settings = self.settings.model_copy(update={"nvr_download_limit_mib": 1})

        def unexpected_body():
            self.fail("Oversized response body must not be consumed")
            yield b""

        with patch.object(api, "_search", return_value={self.query: {URI}}):
            result = self.run_import(lambda _: httpx.Response(
                200, headers={"Content-Length": "1048577"}, content=unexpected_body()))
        self.assertEqual(result, {"stage": "download", "status": "invalid_download_size"})
        self.assert_empty()

    def test_chunked_download_limit_stops_at_first_excess_and_cleans_up(self):
        self.settings = self.settings.model_copy(update={"nvr_download_limit_mib": 1})

        def chunks():
            yield b"x" * (1024 * 1024)
            yield b"x" * 65536
            self.fail("Read past first excess chunk")

        with patch.object(api, "_search", return_value={self.query: {URI}}):
            result = self.run_import(lambda _: httpx.Response(200, content=chunks()))
        self.assertEqual(result, {"stage": "download", "status": "invalid_download_size"})
        self.assert_empty()
        self.assertFalse(any(p.is_dir() for p in self.settings.data_dir.iterdir()))

    def test_chunked_progress_only_sets_total_after_completion(self):
        def download(request):
            return httpx.Response(200, headers={"Transfer-Encoding": "Chunked"}, stream=httpx.ByteStream(b"video"))

        updates = []
        with (patch.object(api, "_search", return_value={self.query: {URI}}),
              patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")),
              patch("vwt_api.assets.MAX_FILE_BYTES", 5),
              patch.object(api, "_check_download_space") as check,
              patch.object(api, "monotonic", side_effect=[10, 10.5, 11])):
            result = self.run_import(download, lambda *args: updates.append(args))
        self.assertEqual(result["status"], "import_complete")
        self.assertEqual(check.call_args.args[2], 5)
        self.assertEqual(updates, [(0, None, 0), (5, None, 0.5), (5, 5, 1)])
        with patch("sys.stderr", new_callable=io.StringIO) as output:
            api._show_progress(5, None, 0.5)
            self.assertNotIn("%", output.getvalue())

    def test_reject_unframed_conflicting_empty_or_oversize_download(self):
        chunked = {"Transfer-Encoding": "chunked"}
        before = set(self.settings.data_dir.iterdir())
        for headers, data, status in (
            ({}, b"video", "invalid_download_size"),
            (chunked | {"Content-Length": "5"}, b"video", "invalid_download_size"),
            (chunked, b"", "incomplete_download"),
            (chunked, b"video!", "invalid_download_size"),
        ):
            def download(request):
                return httpx.Response(200, headers=headers, stream=httpx.ByteStream(data))

            with (self.subTest(headers=headers, size=len(data)),
                  patch.object(api, "_search", return_value={self.query: {URI}}),
                  patch("vwt_api.assets.MAX_FILE_BYTES", 5)):
                self.assertEqual(self.run_import(download), {"stage": "download", "status": status})
                self.assert_empty()
                self.assertEqual(set(self.settings.data_dir.iterdir()), before)

    def test_disk_budget_shared_and_separate_volumes(self):
        staging, library = Mock(), Mock()
        staging.stat.return_value.st_dev = 1
        library.stat.return_value.st_dev = 1
        with patch.object(api.shutil, "disk_usage", return_value=Mock(free=350)) as usage:
            api._check_download_space(staging, library, 100, 50)
            usage.assert_called_once_with(staging)
        library.stat.return_value.st_dev = 2
        with patch.object(api.shutil, "disk_usage", side_effect=[Mock(free=250), Mock(free=150)]) as usage:
            api._check_download_space(staging, library, 100, 50)
            self.assertEqual(usage.call_args_list, [call(staging), call(library)])
        for location, free in [("staging", [249]), ("library", [250, 149])]:
            with patch.object(api.shutil, "disk_usage", side_effect=[Mock(free=n) for n in free]), \
                    self.assertRaises(api.InsufficientSpace) as error:
                api._check_download_space(staging, library, 100, 50)
            self.assertEqual(error.exception.details["location"], location)

    def test_low_space_aborts_before_stream_read(self):
        class Unreadable(httpx.SyncByteStream):
            def __iter__(self):
                raise AssertionError("Unexpected body read")

        def download(request):
            return httpx.Response(200, headers={"Content-Length": "100"}, stream=Unreadable())

        reserve = 512 * 1024**2
        with patch.object(api, "_search", return_value={self.query: {URI}}), \
                patch.object(api.shutil, "disk_usage", return_value=Mock(free=reserve + 299)):
            result = self.run_import(download)
        self.assertEqual(result, {"status": "insufficient_disk_space", "stage": "storage",
                                  "location": "shared", "required_bytes": reserve + 300, "free_bytes": reserve + 299})
        self.assert_empty()

    def test_space_lost_after_download_discards_copy(self):
        def download(request):
            return httpx.Response(200, headers={"Content-Length": "5"}, stream=httpx.ByteStream(b"video"))

        before = set(self.settings.data_dir.iterdir())
        for remaining in (0, 1024**3):
            with patch.object(api, "_search", return_value={self.query: {URI}}), \
                    patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")), \
                    patch.object(api.shutil, "disk_usage", side_effect=[Mock(free=1024**3), Mock(free=remaining)]), \
                    patch.object(api.shutil, "copyfileobj", side_effect=OSError(errno.ENOSPC, "full")) as copy:
                result = self.run_import(download)
            self.assertEqual(result["status"], "insufficient_disk_space")
            self.assertEqual(result["stage"], "storage")
            self.assertEqual(copy.called, bool(remaining))
            self.assert_empty()
            self.assertEqual(set(self.settings.data_dir.iterdir()), before)

    def test_cli_progress_keeps_stdout_machine_readable(self):
        args = ["https://nvr.test", "--track", "101", "--start", self.query.start.isoformat(),
                "--end", self.query.end.isoformat(), "--import-as", "LAB"]

        def run(*args, progress, **kwargs):
            if progress:
                progress(1048576, 2097152, 2)
                progress(2097152, 2097152, 3)
            return {"status": "import_complete"}

        for tty, extra in [(True, []), (False, []), (True, ["--no-progress"])]:
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(api, "load_settings", return_value=self.settings), \
                    patch.object(api, "run", side_effect=run), patch("sys.stdin.isatty", return_value=True), \
                    patch("builtins.input", return_value="test"), patch("getpass.getpass", return_value="secret"), \
                    patch("sys.stdout", stdout), patch("sys.stderr", stderr), patch.object(stderr, "isatty", return_value=tty):
                self.assertEqual(api.main(args + extra), 0)
            self.assertEqual(json.loads(stdout.getvalue()), {"status": "import_complete"})
            self.assertNotIn("secret", stderr.getvalue())
            if tty and not extra:
                self.assertIn("50%  1.00 / 2.00 MiB  平均 0.50 MiB/s", stderr.getvalue())
                self.assertIn("100%", stderr.getvalue())
            else:
                self.assertNotIn("MiB", stderr.getvalue())

    def test_permission_failure_identifies_request(self):
        def denied(request):
            return httpx.Response(403, text="private device response")

        self.assertEqual(self.run_import(denied), {"stage": "search", "status": "http_403"})
        with patch.object(api, "_search", return_value={self.query: {URI}}):
            self.assertEqual(self.run_import(denied), {"stage": "download", "status": "http_403"})
        self.assert_empty()

    def test_repeat_import_rechecks_original_and_reports_reuse(self):
        def download(request):
            return httpx.Response(200, headers={"Content-Length": "5"}, stream=httpx.ByteStream(b"video"))

        with patch.object(api, "_search", return_value={self.query: {URI}}), \
                patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
            first = self.run_import(download)
            self.assertFalse(first["reused"])
            original, = self.library.iterdir()
            self.assertEqual(self.run_import(download), first | {"reused": True})
            self.assertEqual(list(self.library.iterdir()), [original])
            original.unlink()
            self.assertEqual(self.run_import(download), {"status": "previous_import_unavailable", "stage": "storage"})
            self.assertFalse(list(self.library.iterdir()))
        with open_database(self.settings.data_dir) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recordings").fetchone()[0], 1)

    def test_interrupted_stream_removes_partial_files(self):
        before = set(self.settings.data_dir.iterdir())
        for error, status in [(httpx.ReadTimeout, "timeout"), (httpx.ReadError, "read_failed"),
                              (lambda msg: OSError(errno.ENOSPC, msg), "insufficient_disk_space"),
                              (httpx.RemoteProtocolError, "incomplete_response"), (KeyboardInterrupt, "cancelled")]:
            class BrokenStream(httpx.SyncByteStream):
                def __iter__(self):
                    yield b"x" * 65536
                    raise error("private details")

            def interrupted(request):
                return httpx.Response(200, headers={"Content-Length": "70000"}, stream=BrokenStream())

            with self.subTest(status=status), patch.object(api, "_search", return_value={self.query: {URI}}):
                updates = []
                result = self.run_import(interrupted, lambda *args: updates.append(args))
                self.assertEqual(result, {"stage": "download", "status": status})
                self.assertTrue(updates)
                self.assertTrue(all(received < total for received, total, _ in updates))
                self.assert_empty()
                self.assertEqual(set(self.settings.data_dir.iterdir()), before)

    def test_missing_ca_fails_before_connecting(self):
        with patch.object(httpx, "Client") as client:
            result = api.run("https://nvr.test", "test", "secret", self.library / "missing.pem", 5)
            client.assert_not_called()
        self.assertEqual(result, {"stage": "certificate", "status": "ca_unavailable"})

    def test_complete_segment_registered_without_grants(self):
        with patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
            entry = self.ingest()
        self.assertEqual(entry.camera_id, "LAB-01")
        self.assertEqual(entry.starts_at, self.query.start)
        self.assertEqual(next(self.library.iterdir()).read_bytes(), b"video")
        self.assertEqual(recordings.list_recordings(self.settings.data_dir, "other"), ())

    def test_legacy_isapi_path_preserves_original_uri_and_selection(self):
        legacy = URI.replace("/Streaming/", ":554/ISAPI/Streaming/").replace("101/?", "101?")
        for bad in (legacy.replace("101?", "201?"), legacy.replace("nvr.test", "other.test"),
                    legacy.replace("000006Z", "000007Z"), legacy.replace("/ISAPI/", "/other/ISAPI/")):
            with self.subTest(uri=bad), self.assertRaises(api.ProbeError):
                self.ingest((bad,))
        self.assertEqual(self.downloads, 0)
        self.assert_empty()
        with patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
            entry = self.ingest((legacy,))
        self.assertEqual(self.downloads, 1)
        self.assertEqual(entry.starts_at, self.query.start)

    def test_non_exact_or_ambiguous_never_downloaded(self):
        with self.assertRaisesRegex(api.ProbeError, "exact_segment_required"):
            self.ingest(end="2026-01-01T00:01:00Z")
        with self.assertRaisesRegex(api.ProbeError, "ambiguous_recording"):
            self.ingest((URI, URI + "&name=2"))
        for uri in ("", URI.replace("101/", "201/"), URI.replace("nvr.test", "other.test"),
                    URI.replace("000006Z", "000007Z"), URI.replace("nvr.test", "a:b@nvr.test")):
            with self.assertRaises(api.ProbeError):
                self.ingest((uri,))
        self.assertEqual(self.downloads, 0)
        self.assert_empty()

    def test_selection_only_never_downloads_or_exposes_uri(self):
        for candidates, expected in (
            (None, "exact_segment_required"),
            ({URI, URI + "&name=other"}, "ambiguous_recording"),
            ({""}, "invalid_playback_uri"),
            ({URI.replace("101/", "102/")}, "invalid_playback_uri"),
            ({URI.replace("000006Z", "000008Z")}, "playback_time_mismatch"),
            ({URI}, "ready"),
        ):
            matches = {} if candidates is None else {self.query: candidates}
            with (self.subTest(expected=expected), patch.object(api, "_search", return_value=matches),
                  patch.object(httpx.Client, "send", side_effect=AssertionError("unexpected download"))):
                result = api.run("https://nvr.test", "test", "secret", None, 5, self.query, selection_only=True)
                self.assertEqual(result["selection"], expected)
                self.assertNotIn("rtsp", json.dumps(result))
                self.assertNotIn("secret", json.dumps(result))
        self.assert_empty()

    def test_size_mismatch_or_http_error_discards_copy(self):
        for size in ("", "0", "4", "6", "9999999999"):
            with self.assertRaises(api.ProbeError):
                self.ingest(size=size)
        for code in (302, 403, 206):
            with self.assertRaisesRegex(api.ProbeError, f"http_{code}"):
                self.ingest(status=code)
        self.assert_empty()

    @staticmethod
    def probe_result(video, container, fmt="mov,mp4"):
        stream = {"codec_name": "h264"}
        if video is not None:
            stream["duration"] = video
        return Mock(returncode=0, stdout=json.dumps({
            "streams": [stream],
            "format": {"format_name": fmt, "duration": container, "tags": {"major_brand": "isom"}},
        }))

    def test_wrong_or_unknown_duration_discards_download(self):
        for video, container in (("4200", "4200"), ("3", "6"), ("6", "8"), (None, "6"),
                                 ("NaN", "6"), ("6", "N/A"), ("6.301", "6.301")):
            with (self.subTest(video=video, container=container),
                  patch("vwt_api.assets.subprocess.run", return_value=self.probe_result(video, container)),
                  self.assertRaises(ApiError) as error):
                self.ingest()
            self.assertEqual(error.exception.code, "media_probe_failed")
            self.assert_empty()

    def test_duration_tolerance_uses_existing_probe(self):
        with patch("vwt_api.assets.subprocess.run", return_value=self.probe_result("5.7", "6.3")) as probe:
            self.ingest()
        probe.assert_called_once()

    def test_remux_checks_final_duration(self):
        with (patch("vwt_api.assets.subprocess.run", side_effect=[
                  self.probe_result(None, None, "mpeg"), self.probe_result("4200", "4200")]),
              patch("vwt_api.assets.remux_recording") as remux, self.assertRaises(ApiError)):
            self.ingest()
        remux.assert_called_once()
        self.assert_empty()

    def test_invalid_media_never_registered(self):
        with patch("vwt_api.assets.probe_video", side_effect=ApiError(422, "media_probe_failed", "invalid")):
            with self.assertRaises(ApiError):
                self.ingest()
        self.assert_empty()
