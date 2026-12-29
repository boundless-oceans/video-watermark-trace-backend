import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vwt_api.config import Settings
from vwt_api.exports import export_path
from vwt_api.jobs import ClaimedJob
from vwt_api.worker import prepare_export
from vwt_watermark.media import frame_decoder


TRACE_ID = "31f4e1bf"
OTHER_ID = "12345678"


def readback(*ids):
    return {
        "decode_status": "candidate_found" if ids else "not_detected",
        "matches": [{"trace_id": trace_id, "start_ms": None, "end_ms": None} for trace_id in ids],
    }


class WorkerReadbackTests(unittest.TestCase):
    def prepare(self, seconds, readings, minimum=30, *, historical=False, visible=False, expand=False):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data_dir = Path(directory.name)
        source = data_dir / "source.mp4"
        source.write_bytes(b"source")
        job = ClaimedJob("sample-job", "embed", source, TRACE_ID, visible, historical_recording=historical,
                         reserved_at="2026-12-31T16:01:02.123456Z")
        output = export_path(data_dir, job.job_id)
        extract = Mock(side_effect=readings)

        def embed(input_path, output_path, *args, **kwargs):
            self.assertEqual(input_path, source)
            self.assertEqual(kwargs["preserve_timestamps"], historical)
            self.assertEqual(kwargs["font_file"], data_dir / "test.ttf" if visible else None)
            self.assertEqual(kwargs["visible_text"], "授权调阅 | 31f4e1bf\n导出签发 2027-01-01 00:01:02 北京时间"
                             if visible else None)
            output_path.write_bytes(b"encoded video")

        engine = SimpleNamespace(embed=embed, extract=extract, window_seconds=2, embedding_device="cpu")
        with (
            patch("vwt_watermark.media.probe_video", return_value=SimpleNamespace(duration_seconds=seconds)),
        ):
            outcome = prepare_export(
                job, Settings(data_dir=data_dir, export_sample_min_seconds=minimum,
                              export_expand_inconclusive=expand,
                              visible_watermark_font=data_dir / "test.ttf"), engine,
                ffmpeg="ffmpeg", ffprobe="ffprobe",
            )
        windows = [call.kwargs.get("time_span") for call in extract.call_args_list]
        return outcome, output.exists(), windows

    def test_visible_export_uses_reservation_time_in_beijing(self):
        outcome, kept, _ = self.prepare(6, [readback(TRACE_ID)], visible=True)
        self.assertIsNone(outcome)
        self.assertTrue(kept)

    def test_long_export_with_three_matching_samples_is_kept(self):
        outcome, kept, windows = self.prepare(50, [readback(TRACE_ID)] * 3)
        self.assertIsNone(outcome)
        self.assertTrue(kept)
        self.assertEqual(windows, [(0, 2), (24, 2), (48, 2)])

    def test_inconclusive_samples_can_expand_once_at_the_same_positions(self):
        uncertain = dict(readback(), decode_status="inconclusive")
        with patch("vwt_api.worker.log_event") as log:
            outcome, kept, windows = self.prepare(50, [uncertain, readback(TRACE_ID)] * 3, expand=True)
        self.assertIsNone(outcome)
        self.assertTrue(kept)
        self.assertEqual(windows, [(0, 2), (0, 4), (24, 2), (23, 4), (48, 2), (46, 4)])
        self.assertEqual(log.call_args.kwargs["method"], "sampled_expanded")

    def test_expansion_cannot_override_conflicts_or_skip_later_samples(self):
        uncertain = dict(readback(), decode_status="inconclusive")
        for readings in ([readback(OTHER_ID)], [uncertain, readback(TRACE_ID, OTHER_ID)],
                         [uncertain, readback(TRACE_ID), readback(OTHER_ID)]):
            with self.subTest(readings=readings):
                outcome, kept, windows = self.prepare(50, [*readings, readback(TRACE_ID)], expand=True)
                self.assertFalse(kept)
                self.assertEqual(outcome.code, "watermark_verification_failed")
                self.assertEqual(len(windows), len(readings))

    def test_expansion_preserves_full_fallback(self):
        uncertain = dict(readback(), decode_status="inconclusive")
        for seconds, enabled, samples in ((50, False, [uncertain]), (10, True, [uncertain]),
                                          (50, True, [readback()]), (50, True, [uncertain, uncertain]),
                                          (50, True, [uncertain, RuntimeError("seek failed")])):
            with self.subTest(seconds=seconds, enabled=enabled, samples=samples):
                outcome, kept, windows = self.prepare(seconds, [*samples, readback()], minimum=6, expand=enabled)
                self.assertFalse(kept)
                self.assertEqual(outcome.code, "watermark_verification_failed")
                self.assertEqual(windows, [(0, 2), (0, 4)][:len(samples)] + [None])

    def test_unreadable_sample_falls_back_to_full_scan(self):
        for failed_sample in (readback(), RuntimeError("seek failed")):
            with self.subTest(failed_sample=failed_sample):
                outcome, kept, windows = self.prepare(
                    50, [readback(TRACE_ID), failed_sample, readback(TRACE_ID)],
                )
                self.assertIsNone(outcome)
                self.assertTrue(kept)
                self.assertEqual(windows, [(0, 2), (24, 2), None])

    def test_conflicting_sample_cannot_be_overridden_by_clean_full_scan(self):
        positions = [(0, 2), (24, 2), (48, 2)]
        for index in range(3):
            for ids in ((OTHER_ID,), (TRACE_ID, OTHER_ID), (OTHER_ID, TRACE_ID)):
                with self.subTest(index=index, ids=ids):
                    readings = [readback(TRACE_ID)] * index + [readback(*ids), readback(TRACE_ID)]
                    with patch("vwt_api.worker.log_event") as log:
                        outcome, kept, windows = self.prepare(50, readings)
                    self.assertFalse(kept)
                    self.assertEqual(outcome.code, "watermark_verification_failed")
                    self.assertEqual(windows, positions[:index + 1])
                    self.assertEqual(log.call_args.kwargs["method"], "sample_conflict")

    def test_failed_full_scan_never_keeps_export(self):
        outcome, kept, windows = self.prepare(50, [readback(), readback(OTHER_ID)])
        self.assertEqual(outcome.code, "watermark_verification_failed")
        self.assertFalse(kept)
        self.assertEqual(windows, [(0, 2), None])

    def test_conflicting_full_scan_deletes_export_even_when_expected_id_is_present(self):
        for seconds, samples in ((8, []), (50, [readback()])):
            for ids in ((TRACE_ID, OTHER_ID), (OTHER_ID, TRACE_ID)):
                with self.subTest(seconds=seconds, ids=ids):
                    outcome, kept, windows = self.prepare(seconds, [*samples, readback(*ids)])
                    self.assertFalse(kept)
                    self.assertEqual(outcome.code, "watermark_verification_failed")
                    self.assertIsNone(windows[-1])

    def test_short_unknown_and_disabled_all_use_full_scan(self):
        for seconds, minimum in ((8, 30), (None, 30), (50, 0)):
            with self.subTest(seconds=seconds, minimum=minimum):
                outcome, kept, windows = self.prepare(seconds, [readback(TRACE_ID)], minimum, expand=True)
                self.assertIsNone(outcome)
                self.assertTrue(kept)
                self.assertEqual(windows, [None])

    def test_historical_export_requests_timestamp_preservation(self):
        outcome, kept, _ = self.prepare(8, [readback(TRACE_ID)], historical=True)
        self.assertIsNone(outcome)
        self.assertTrue(kept)

    def test_export_logs_embedding_and_readback_durations_separately(self):
        with (patch("vwt_api.worker.log_event") as log,
              patch("vwt_api.worker.process_time", side_effect=[2, 2.375, 3, 3.25]),
              patch("vwt_api.worker.perf_counter", side_effect=[1, 1.125, 2, 2.5])):
            outcome, kept, _ = self.prepare(8, [readback(TRACE_ID)])
        self.assertIsNone(outcome)
        self.assertTrue(kept)
        events = {call.args[0]: call.kwargs for call in log.call_args_list}
        self.assertEqual(events["embedding_finished"]["duration_ms"], 125)
        self.assertEqual(events["embedding_finished"]["process_cpu_ms"], 375)
        self.assertEqual(events["export_watermark_readback"]["process_cpu_ms"], 250)
        self.assertEqual(events["export_watermark_readback"]["duration_ms"], 500)
        self.assertEqual(events["export_watermark_readback"]["method"], "full")

    def test_window_decoder_seeks_before_input_and_limits_output(self):
        command = frame_decoder("ffmpeg", Path("video.mp4"), ["select=1"], time_span=(24, 2))
        input_index = command.index("-i")
        self.assertEqual(command[input_index - 2:input_index], ["-ss", "24.000000"])
        self.assertEqual(command[-3:], ["-t", "2.000000", "-"])
