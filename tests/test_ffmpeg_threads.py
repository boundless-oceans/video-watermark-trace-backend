"""Thread limits must reach the intended FFmpeg codec and filter scopes."""
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace
import sys

from pydantic import ValidationError
from vwt_api.config import Settings
from vwt_api.worker import run_worker
from vwt_watermark.engine import VideoSealEngine
from vwt_watermark.media import VideoInfo, clock_filter_option, frame_decoder, video_encoder
from vwt_watermark.timeline import VideoTimeline


class ThreadTests(unittest.TestCase):
    def test_worker_passes_settings_to_its_engine(self):
        received = []
        def load(path,**options):
            received.append((options['ffmpeg_threads'],options['ffmpeg_filter_threads']))
            return VideoSealEngine(object())
        with TemporaryDirectory() as directory:
            with (patch('vwt_api.worker.load_videoseal_engine',load),
                  patch('vwt_api.worker.shutil.which',side_effect=lambda p:p),
                  patch('vwt_api.worker.log_event')):
                run_worker(Settings(data_dir=Path(directory),videoseal_model=Path('unused'),
                                    ffmpeg_threads=4,ffmpeg_filter_threads=1),once=True)
        self.assertEqual(received,[(4,1)])

    def test_default_auto_adds_no_options_and_explicit_limits_target_correct_scopes(self):
        source, output = Path('input.mp4'), Path('output.mp4')
        video = VideoInfo('h264',1920,1080,Fraction(25),Fraction(1),(),8.)
        decoder = frame_decoder('ffmpeg',source,['select=1'],threads=4,filter_threads=1)
        self.assertLess(decoder.index('-threads:v'),decoder.index('-i'))
        self.assertEqual(decoder[decoder.index('-threads:v')+1],'4')
        self.assertEqual(decoder[decoder.index('-filter_threads')+1],'1')
        encoder = video_encoder('ffmpeg',source,output,video,threads=4,filter_threads=1)
        self.assertGreater(encoder.index('-threads:v'),max(i for i,v in enumerate(encoder) if v=='-i'))
        self.assertEqual(encoder[encoder.index('-threads:v')+1],'4')
        for cmd in (frame_decoder('ffmpeg',source,[]),video_encoder('ffmpeg',source,output,video)):
            self.assertNotIn('-threads:v',cmd)
            self.assertNotIn('-filter_threads',cmd)

    def test_settings_accept_zero_and_reject_negative_bool_and_fraction(self):
        for key in ('ffmpeg_threads','ffmpeg_filter_threads'):
            self.assertEqual(getattr(Settings(),key),0)
            self.assertEqual(getattr(Settings(**{key:4}),key),4)
            for value in (-1,True,1.5,'4'):
                with self.subTest(key=key,value=value),self.assertRaises(ValidationError):
                    Settings(**{key:value})

    def test_clock_option_matches_ffmpeg_release(self):
        for version, expected in [(b"6.0-static", "-filter_script:v"), (b"n6.1", "-filter_script:v"),
                                  (b"7.0.2", "-/filter:v"), (b"8.0", "-/filter:v")]:
            with self.subTest(version=version), patch("vwt_watermark.media.subprocess.run") as run:
                run.return_value.stdout = b"ffmpeg version " + version
                self.assertEqual(clock_filter_option("ffmpeg"), expected)

    @patch("vwt_watermark.media.clock_filter_option", return_value="-/filter:v")
    def test_historical_matroska_aac_is_decoded_before_reencoding(self, _option):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "output.mp4"
            timeline = VideoTimeline(1000, (0, 42), 42)
            for formats, preserve, expected in (
                (("matroska", "webm"), True, "aac"),
                (("matroska", "webm"), False, "copy"),
                (("mov", "mp4"), True, "copy"),
            ):
                with self.subTest(formats=formats, preserve=preserve):
                    video = VideoInfo("h264", 480, 288, Fraction(24), Fraction(1), ("aac", "opus"),
                                      container_formats=formats)
                    command = video_encoder("ffmpeg", Path("source"), output, video,
                                            timeline=timeline if preserve else None)
                    self.assertEqual(command[command.index("-c:a:0") + 1], expected)
                    self.assertEqual("-filter:a:0" in command, expected == "aac")
                    self.assertNotIn("-filter:a:1", command)

    def test_engine_uses_the_same_limits_for_embed_and_extract(self):
        calls = []
        def embed(*args,**kw):
            calls.append(('embed',kw['ffmpeg_threads'],kw['ffmpeg_filter_threads']))
        def extract(*args,**kw):
            calls.append(('extract',kw['ffmpeg_threads'],kw['ffmpeg_filter_threads']))
            return {'decode_status':'not_detected','matches':[]}
        engine = VideoSealEngine(None,ffmpeg_threads=4,ffmpeg_filter_threads=1)
        with patch.dict(sys.modules,{
            'vwt_watermark.embed':SimpleNamespace(embed_video_with_model=embed),
            'vwt_watermark.extract':SimpleNamespace(extract_video_with_model=extract),
            'vwt_watermark.videoseal':SimpleNamespace(CudaEmbeddingError=RuntimeError),
        }):
            engine.embed(Path('input'),Path('output'),bytes.fromhex('31f4e1bf'),ffmpeg='ffmpeg',ffprobe='ffprobe')
            result = engine.extract(Path('output'),ffmpeg='ffmpeg',ffprobe='ffprobe')
        self.assertEqual(calls,[('embed',4,1),('extract',4,1)])
        self.assertEqual(result['decode_status'],'not_detected')
