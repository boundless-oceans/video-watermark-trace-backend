import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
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

    def test_complete_segment_registered_without_grants(self):
        with patch("vwt_api.assets.probe_video", return_value=("mp4", "h264")):
            entry = self.ingest()
        self.assertEqual(entry.camera_id, "LAB-01")
        self.assertEqual(entry.starts_at, self.query.start)
        self.assertEqual(next(self.library.iterdir()).read_bytes(), b"video")
        self.assertEqual(recordings.list_recordings(self.settings.data_dir, "other"), ())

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

    def test_size_mismatch_or_http_error_discards_copy(self):
        for size in ("", "0", "4", "6", "9999999999"):
            with self.assertRaises(api.ProbeError):
                self.ingest(size=size)
        for code in (302, 403, 206):
            with self.assertRaisesRegex(api.ProbeError, f"http_{code}"):
                self.ingest(status=code)
        self.assert_empty()

    def test_invalid_media_never_registered(self):
        with patch("vwt_api.assets.probe_video", side_effect=ApiError(422, "media_probe_failed", "invalid")):
            with self.assertRaises(ApiError):
                self.ingest()
        self.assert_empty()
