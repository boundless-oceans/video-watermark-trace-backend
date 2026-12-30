"""Exercise device selection and worker retries without a GPU or model weights."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from vwt_api.config import Settings
from vwt_api.jobs import ClaimedJob
from vwt_api.worker import run_worker
from vwt_api.exports import export_path
from vwt_watermark.engine import VideoSealEngine, load_videoseal_engine


class DeviceTests(unittest.TestCase):
    def test_device_selection_keeps_cpu_model_and_reports_unavailable_or_failed_cuda(self):
        for mode, cuda_version, available, failure, want, event in [
            ("cpu", "12", True, False, "cpu", None),
            ("auto", None, False, False, "cpu", "cuda_unavailable"),
            ("auto", "12", False, False, "cpu", "cuda_unavailable"),
            ("auto", "12", True, True, "cpu", "cuda_fallback"),
            ("auto", "12", True, False, "cuda", None),
        ]:
            with self.subTest(mode=mode, version=cuda_version, available=available, failure=failure):
                threads = []
                torch = SimpleNamespace(version=SimpleNamespace(cuda=cuda_version),
                                        cuda=SimpleNamespace(is_available=lambda: available),
                                        jit=SimpleNamespace(Error=RuntimeError),
                                        get_num_threads=lambda: 16, set_num_threads=threads.append)
                cpu, gpu = object(), object()
                def load_cuda(path):
                    if failure:
                        raise RuntimeError("CUDA preflight failed")
                    return gpu
                events = []
                with patch.dict(sys.modules, {
                    "torch": torch,
                    "vwt_watermark.videoseal": SimpleNamespace(load_model=lambda p: cpu,
                                                               load_cuda_embedding_model=load_cuda),
                }):
                    engine = load_videoseal_engine(Path("weights"), device=mode,
                                                  on_event=lambda name, **kw: events.append(name))
                self.assertEqual(engine.embedding_device, want)
                self.assertEqual(events, [] if event is None else [event])
                self.assertEqual(threads, [4])

    def exercise_worker(self, cpu_fails=False):
        class CudaFailure(RuntimeError):
            pass

        cpu, gpu = object(), object()
        attempts, reads, finished, errors = [], [], [], []
        engine = VideoSealEngine(cpu, gpu)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mp4"
            source.write_bytes(b"source")
            jobs = [ClaimedJob("one", "embed", source, "31f4e1bf", False),
                    ClaimedJob("two", "embed", source, "31f4e1bf", False),
                    ClaimedJob("three", "extract", source, None, False)]

            def embed(src, dst, identifier, model, *, use_cuda, **options):
                self.assertEqual(src.read_bytes(), b"source")
                self.assertFalse(dst.exists(), "Worker must remove a failed attempt before retrying")
                self.assertIs(model, gpu if use_cuda else cpu)
                attempts.append(use_cuda)
                dst.write_bytes(b"partial" if use_cuda or cpu_fails else b"complete")
                if use_cuda:
                    raise CudaFailure("GPU failed")
                if cpu_fails:
                    raise RuntimeError("CPU also failed")

            def extract(src, model, **options):
                self.assertIs(model, cpu)
                if src != source:
                    self.assertEqual(src.read_bytes(), b"complete")
                reads.append(src.name)
                return {"decode_status": "candidate_found", "matches": [
                    {"trace_id": "31f4e1bf", "start_ms": None, "end_ms": None},
                ]}

            with (
                patch.dict(sys.modules, {
                    "vwt_watermark.embed": SimpleNamespace(embed_video_with_model=embed),
                    "vwt_watermark.extract": SimpleNamespace(extract_video_with_model=extract, WINDOW_SECONDS=2),
                    "vwt_watermark.videoseal": SimpleNamespace(CudaEmbeddingError=CudaFailure),
                }),
                patch("vwt_api.worker.load_videoseal_engine", return_value=engine),
                patch("vwt_api.worker.shutil.which", side_effect=lambda p: p),
                patch("vwt_api.worker.claim_job", side_effect=[*jobs, KeyboardInterrupt()]),
                patch("vwt_api.worker.update_export_progress"),
                patch("vwt_api.worker.finish_export", side_effect=lambda d, j, h: finished.append(j.job_id) or "succeeded"),
                patch("vwt_api.worker.finish_job", side_effect=lambda d, j, r: errors.append(r) or "done"),
                patch("vwt_api.worker.log_event"),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    run_worker(Settings(data_dir=root, videoseal_model=Path("weights"),
                                        export_sample_min_seconds=0), once=False)
            self.assertEqual(attempts, [True, False, False])
            self.assertEqual(engine.embedding_device, "cpu")
            if cpu_fails:
                self.assertEqual(finished, [])
                self.assertEqual([e.code for e in errors[:2]], ["processing_failed", "processing_failed"])
                self.assertFalse(export_path(root, "one").exists())
                self.assertFalse(export_path(root, "two").exists())
            else:
                self.assertEqual(finished, ["one", "two"])
                self.assertEqual(len(reads), 3)

    def test_gpu_failure_retries_once_and_later_jobs_and_extraction_use_cpu(self):
        self.exercise_worker()

    def test_cpu_retry_failure_does_not_publish_or_leave_a_partial_export(self):
        self.exercise_worker(cpu_fails=True)
