import hashlib
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vwt_api import accounts, recordings
from vwt_api.assets import stage_recording
from vwt_api.cleanup import clean_expired_media
from vwt_api.config import Settings
from vwt_api.errors import ApiError
from vwt_api.exports import export_path, get_trace
from vwt_api.jobs import EmbedInput, claim_job, finish_export, initialize_jobs, submit_job
from vwt_api.storage import open_database


class RecordingStagingTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / "test-media"
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.data = base / "data"
        self.root = base / "originals"
        self.root.mkdir()
        self.original = self.root / "original.mp4"
        self.content = b"fixture with a stable source digest"
        self.original.write_bytes(self.content)
        self.settings = Settings(data_dir=self.data)
        initialize_jobs(self.data)
        recordings.initialize_recordings(self.data)
        self.owner = accounts.create_account(self.data, "甲", ("exporter",), actor="test").account_id
        self.other = accounts.create_account(self.data, "乙", ("exporter",), actor="test").account_id
        began = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.recording = recordings.register_recording(
            self.data, self.root, self.original.name, "cam-1", began, began + timedelta(seconds=3),
        )
        self.allow(True)

    def allow(self, allowed):
        recordings.set_recording_access(self.data, self.recording.recording_id, self.owner, allowed=allowed)

    def stage(self, owner=None):
        return stage_recording(self.root, self.recording.recording_id, owner or self.owner, self.settings)

    def submit(self, asset, key):
        return submit_job(self.data, self.owner, key, EmbedInput(type="embed", asset_id=asset.asset_id),
                          permissions=["watermark:embed"])

    @patch("vwt_api.assets.probe_video", return_value=("mp4", "h264"))
    def test_revocation_blocks_new_export_but_keeps_accepted_job_and_trace_source(self, probe):
        asset = self.stage()
        self.assertEqual(asset.purpose, "source")
        accepted = self.submit(asset, "first")
        self.allow(False)
        self.assertEqual(self.submit(asset, "first").job_id, accepted.job_id)
        with self.assertRaises(ApiError) as caught:
            self.submit(asset, "different")
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "asset_not_found"))
        with self.assertRaises(recordings.RecordingUnavailable):
            self.stage()

        job = claim_job(self.data)
        self.assertEqual(job.job_id, accepted.job_id)
        self.assertEqual(job.source.read_bytes(), self.content)
        output = export_path(self.data, job.job_id)
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"verified-output fixture")
        self.assertEqual(finish_export(self.data, job, 24), "succeeded")
        with open_database(self.data) as db, db:
            db.execute("UPDATE assets SET expires_at = '2000-01-01T00:00:00Z'")
        clean_expired_media(self.data, apply=True)
        self.assertFalse(job.source.exists())
        trace = get_trace(self.data, job.trace_id)
        source = recordings.get_recording_source(self.data, trace.asset_id)
        self.assertEqual(source.recording, self.recording)
        self.assertEqual(source.source_sha256, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(trace.requested_by.account_id, self.owner)
        self.assertEqual(self.original.read_bytes(), self.content)

    def assert_no_staged_asset(self):
        with open_database(self.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM assets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM recording_sources").fetchone()[0], 0)
        media = self.data / "assets"
        self.assertFalse(media.exists() and list(media.iterdir()))

    @patch("vwt_api.assets.probe_video")
    def test_other_account_cannot_stage_or_probe_original(self, probe):
        with self.assertRaises(recordings.RecordingUnavailable):
            self.stage(self.other)
        probe.assert_not_called()
        self.assert_no_staged_asset()

    def test_permission_revoked_while_preparing_prevents_registration(self):
        def probe(*args, **kwargs):
            self.allow(False)
            return "mp4", "h264"

        with patch("vwt_api.assets.probe_video", side_effect=probe):
            with self.assertRaises(recordings.RecordingUnavailable):
                self.stage()
        self.assert_no_staged_asset()

    @patch("vwt_api.assets.probe_video", return_value=("mp4", "h264"))
    def test_snapshot_insert_failure_rolls_back_asset_and_file(self, probe):
        with open_database(self.data) as db, db:
            db.execute("""CREATE TRIGGER reject_snapshot BEFORE INSERT ON recording_sources
                       BEGIN SELECT RAISE(ABORT, 'reject snapshot'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.stage()
        self.assert_no_staged_asset()

    @patch("vwt_api.assets.probe_video")
    def test_recording_respects_upload_size_limit(self, probe):
        with patch("vwt_api.assets.MAX_FILE_BYTES", len(self.content) - 1):
            with self.assertRaises(ApiError) as caught:
                self.stage()
        self.assertEqual((caught.exception.status, caught.exception.code), (413, "file_too_large"))
        probe.assert_not_called()
        self.assert_no_staged_asset()

    def test_remux_keeps_digest_of_original_copy(self):
        normalized = b"remuxed output"

        for container, codec in (("mpeg", "h264"), ("dhav", "h264"), ("dhav", "hevc")):
            with self.subTest(container=container, codec=codec):
                def media_tool(command, **kwargs):
                    source = Path(command[command.index("-i") + 1])
                    allowed = command[command.index("-format_whitelist") + 1]
                    if "-show_entries" in command:
                        if source.read_bytes() == self.content:
                            self.assertIn(container, allowed.split(","))
                            format_name, brand = container, ""
                        else:
                            self.assertEqual(source.read_bytes(), normalized)
                            format_name, brand = "mov,mp4", "isom"
                        metadata = {"streams": [{"codec_name": codec}],
                                    "format": {"format_name": format_name, "tags": {"major_brand": brand}}}
                        return CompletedProcess(command, 0, stdout=json.dumps(metadata).encode())
                    self.assertEqual(allowed, container)
                    self.assertEqual(source.read_bytes(), self.content)
                    Path(command[-1]).write_bytes(normalized)
                    return CompletedProcess(command, 0)

                with patch("vwt_api.assets.subprocess.run", side_effect=media_tool) as run:
                    asset = self.stage()
                self.assertEqual(run.call_count, 3)
                source = recordings.get_recording_source(self.data, asset.asset_id)
                self.assertEqual(source.recording, self.recording)
                self.assertEqual(source.source_sha256, hashlib.sha256(self.content).hexdigest())
                self.assertEqual((self.data / "assets" / f"{asset.asset_id}.mp4").read_bytes(), normalized)
                with open_database(self.data) as db:
                    stored = db.execute("SELECT codec FROM assets WHERE asset_id = ?", (asset.asset_id,)).fetchone()
                self.assertEqual(stored[0], codec)
                self.assertEqual(self.original.read_bytes(), self.content)

    def test_remux_rejects_output_with_a_different_video_codec(self):
        with (patch("vwt_api.assets.probe_video", side_effect=[("dhav", "hevc"), ("mp4", "h264")]),
              patch("vwt_api.assets.remux_recording")):
            with self.assertRaises(ApiError) as caught:
                self.stage()
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "media_probe_failed"))
        self.assert_no_staged_asset()

    def test_existing_asset_without_catalog_has_no_recording_source(self):
        with open_database(self.data) as db, db:
            db.execute("INSERT INTO assets VALUES ('legacy', 'source', ?, 'old.mp4', 3, 'h264', 'later')",
                       (self.owner,))
        self.assertIsNone(recordings.get_recording_source(self.data, "legacy"))
