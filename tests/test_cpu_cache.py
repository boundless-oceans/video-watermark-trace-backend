"""Opt-in routing and per-export cache lifetime without model dependencies."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from vwt_watermark import cli
from vwt_watermark.engine import VideoSealEngine, load_videoseal_engine


class CpuCacheTests(unittest.TestCase):
    def test_cpu_variant_shares_weights_preserves_options_and_isolates_gpu(self):
        for payload64 in (False, True):
            with self.subTest(payload64=payload64):
                cpu, gpu = object(), object()
                original = VideoSealEngine(cpu, gpu, experimental_payload64=payload64,
                                           ffmpeg_threads=4, ffmpeg_filter_threads=1)
                variant = original.cpu_cache_variant()
                self.assertEqual(original.embedding_device, 'cuda')
                self.assertEqual(variant.embedding_device, 'cpu')
                expected_profile = ('videoseal-repeat64-cpu-cache-experimental-v1' if payload64
                                    else 'videoseal-repeat32-cpu-cache-experimental-v1')
                self.assertEqual(variant.profile_id, expected_profile)
                caches, calls = [], []
                test = self

                class Cache:
                    def __init__(self, model):
                        test.assertIs(model, cpu)
                        caches.append(self)

                def embed(src, dst, identifier, model, **options):
                    self.assertIs(model, caches[-1])
                    self.assertFalse(options['use_cuda'])
                    calls.append((options['experimental_payload64'], options['ffmpeg_threads'],
                                  options['ffmpeg_filter_threads']))

                result = {'decode_status': 'not_detected', 'matches': []}

                def extract(src, model, **options):
                    self.assertIs(model, cpu)
                    self.assertEqual(options['experimental_payload64'], payload64)
                    self.assertEqual((options['ffmpeg_threads'], options['ffmpeg_filter_threads']), (4, 1))
                    return result

                with patch.dict(sys.modules, {
                    'vwt_watermark.cached_repeat': SimpleNamespace(CachedRepeatEmbedder=Cache),
                    'vwt_watermark.embed': SimpleNamespace(embed_video_with_model=embed),
                    'vwt_watermark.extract': SimpleNamespace(extract_video_with_model=extract),
                    'vwt_watermark.videoseal': SimpleNamespace(CudaEmbeddingError=RuntimeError),
                }):
                    for _ in range(2):
                        variant.embed(Path('source'), Path('output'), b'12345678' if payload64 else b'1234',
                                      ffmpeg='ffmpeg', ffprobe='ffprobe')
                    self.assertEqual(variant.extract(Path('sample'), ffmpeg='ffmpeg', ffprobe='ffprobe'), result)
                self.assertEqual(calls, [(payload64, 4, 1)] * 2)
                self.assertEqual(len(caches), 2)
                self.assertIsNot(caches[0], caches[1])
                self.assertEqual(original.embedding_device, 'cuda')

    def test_cli_cache_composes_with_payload_overlay_and_thread_options(self):
        for payload64 in (False, True):
            with self.subTest(payload64=payload64), TemporaryDirectory() as directory:
                output = Path(directory)/'marked.mp4'
                identifier = '0123456789abcdef' if payload64 else '31f4e1bf'
                def load(path, **options):
                    if not options.get('experimental_cpu_cache'):
                        raise RuntimeError('Cache option lost')
                    if options.get('experimental_payload64',False) != payload64:
                        raise RuntimeError('Payload option lost')
                    if (options.get('ffmpeg_threads'),options.get('ffmpeg_filter_threads')) != (4,1):
                        raise RuntimeError('Thread options lost')
                    def embed(src,dst,value,**kw):
                        dst.write_bytes(value+kw['visible_text'].encode())
                    return SimpleNamespace(embed=embed)
                args = ['vwt-embed','input.mp4','--output',str(output),'--model','weights',
                        '--trace-id',identifier,'--experimental-cpu-cache','--visible-text','authorized',
                        '--ffmpeg-threads','4','--ffmpeg-filter-threads','1','--json']
                if payload64: args.append('--experimental-payload64')
                with (patch.object(cli,'load_videoseal_engine',load),
                      patch.object(cli,'media_tools',return_value=('ffmpeg','ffprobe')),
                      patch.object(sys,'argv',args),redirect_stdout(io.StringIO()) as out):
                    self.assertEqual(cli.main(),0)
                self.assertEqual(output.read_bytes(),bytes.fromhex(identifier)+b'authorized')
                self.assertEqual(json.loads(out.getvalue()),{'output':str(output),'trace_id':identifier})

    def test_extraction_rejects_embedding_cache_flag_before_loading(self):
        with (patch.object(cli,'load_videoseal_engine',side_effect=AssertionError('must not load')),
              patch.object(sys,'argv',['vwt-extract','input','--model','weights','--experimental-cpu-cache']),
              redirect_stderr(io.StringIO())):
            with self.assertRaises(SystemExit) as error:
                cli.extract_main()
        self.assertEqual(error.exception.code,2)

    def test_factory_rejects_auto_cache_before_loading_dependencies(self):
        with patch.dict(sys.modules,{'torch':None}):
            with self.assertRaisesRegex(ValueError,'cpu'):
                load_videoseal_engine(Path('weights'),device='auto',experimental_cpu_cache=True)

    def test_direct_engine_rejects_cuda_cache(self):
        with self.assertRaisesRegex(ValueError,'CPU|cpu'):
            VideoSealEngine(object(),object(),experimental_cpu_cache=True)

    def test_each_export_and_retry_gets_fresh_cache_and_extraction_keeps_base(self):
        base=SimpleNamespace(step_size=4)
        class OneVideoCache:
            def __init__(self,model):
                if model is not base: raise ValueError('Wrong weights')
                self.used=False
            def start(self):
                if self.used: raise RuntimeError('Leaked previous video state')
                self.used=True
        def embed(src,dst,identifier,model,**kw):
            if kw['use_cuda']: raise RuntimeError('Unexpected GPU')
            model.start()
            if src.name=='fail': raise RuntimeError('Processing interrupted')
            dst.write_bytes(identifier)
        def extract(src,model,**kw):
            if model is not base or model.step_size!=4: raise RuntimeError('Extraction model changed')
            return {'decode_status':'not_detected','matches':[]}
        modules={
            'vwt_watermark.cached_repeat':SimpleNamespace(CachedRepeatEmbedder=OneVideoCache),
            'vwt_watermark.embed':SimpleNamespace(embed_video_with_model=embed),
            'vwt_watermark.extract':SimpleNamespace(extract_video_with_model=extract),
            'vwt_watermark.videoseal':SimpleNamespace(CudaEmbeddingError=type('CudaFailure',(RuntimeError,),{})),
        }
        engine=VideoSealEngine(base,experimental_cpu_cache=True)
        self.assertEqual(engine.profile_id,'videoseal-repeat32-cpu-cache-experimental-v1')
        self.assertEqual(VideoSealEngine(base,experimental_cpu_cache=True,experimental_payload64=True).profile_id,
                         'videoseal-repeat64-cpu-cache-experimental-v1')
        with TemporaryDirectory() as directory,patch.dict(sys.modules,modules):
            root=Path(directory)
            for i,identifier in enumerate((b'1234',b'5678',b'1234')):
                output=root/f'{i}.mp4'
                engine.embed(Path('source'),output,identifier,ffmpeg='ffmpeg',ffprobe='ffprobe')
                self.assertEqual(output.read_bytes(),identifier)
            with self.assertRaisesRegex(RuntimeError,'interrupted'):
                engine.embed(Path('fail'),root/'failed',b'1234',ffmpeg='ffmpeg',ffprobe='ffprobe')
            engine.embed(Path('source'),root/'retry',b'5678',ffmpeg='ffmpeg',ffprobe='ffprobe')
            self.assertEqual((root/'retry').read_bytes(),b'5678')
            self.assertEqual(engine.extract(Path('sample'),ffmpeg='ffmpeg',ffprobe='ffprobe')['matches'],[])
        self.assertEqual(base.step_size,4)
