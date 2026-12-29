"""Numerical propagation checks; optional when Torch is not installed."""
import os
from pathlib import Path
import unittest
from types import SimpleNamespace
try:
    import torch
except ImportError:
    torch=None


@unittest.skipIf(torch is None,'Install watermark dependencies for tensor checks')
class CachedRepeatTests(unittest.TestCase):
    def setUp(self):
        from vwt_watermark.cached_repeat import CachedRepeatEmbedder
        self.Cache=CachedRepeatEmbedder
        # A deterministic numerical fixture with a known scalar result per frame.
        # Anchor Y + message*0.1, mask=0.5, strength=0.4.
        class Embedder:
            yuv=True
            def __call__(self,anchor,message):
                return (anchor[:,:,:1,:1]+message[:,0,None,None,None]*.1).expand(-1,1,256,256)
        self.model=SimpleNamespace(video_mode='repeat',step_size=4,img_size=256,lowres_attenuation=True,
            clamp=True,embedder=Embedder(),rgb2yuv=lambda x:x,
            attenuation=SimpleNamespace(heatmaps=lambda x,c:torch.full_like(x[:,:1],.5)),
            blender=lambda x,p:x+p*.4)
        self.message=torch.ones(1,256)

    @unittest.skipUnless(os.environ.get('VWT_TEST_CHECKPOINT'), 'optional real VideoSeal checkpoint')
    def test_native_group_matches_real_checkpoint(self):
        from vwt_watermark.embed import _cpu_batch_model
        from vwt_watermark.profile import LEGACY_PROFILE
        from vwt_watermark.videoseal import load_model

        model = load_model(Path(os.environ['VWT_TEST_CHECKPOINT']))
        model.blender.scaling_w = LEGACY_PROFILE.embedding_strength
        rng = torch.Generator().manual_seed(21)
        with torch.inference_mode():
            for count in (1, 2, 3, 4):
                frames = torch.rand(count, 720, 1280, 3, generator=rng).permute(0, 3, 1, 2)
                message = torch.randint(2, (1, 256), generator=rng).float()
                group = _cpu_batch_model(model, frames)
                self.assertIsInstance(group, self.Cache)
                self.assertTrue(torch.equal(model.embed(frames, message, True), group.embed(frames, message, True)))

    def test_single_group_uses_the_native_stride_and_never_shares_predictions(self):
        from vwt_watermark.embed import _cpu_batch_model

        self.model._vwt_native_repeat = True
        for count, value in ((4, .1), (4, .3), (1, .5)):
            frames = torch.full((count, 3, 720, 1280), value)
            model = _cpu_batch_model(self.model, frames)
            self.assertIsInstance(model, self.Cache)
            self.assertEqual(model._group_size, 4)
            actual = model.embed(frames, self.message, True)
            torch.testing.assert_close(actual, frames + (value + .1) * .2)
        self.assertEqual(self.Cache(self.model)._group_size, 8)

    def test_multi_anchor_small_and_unknown_models_use_original_path(self):
        from vwt_watermark.embed import _cpu_batch_model

        frames = torch.empty(1, 3, 720, 1280)
        self.assertIs(_cpu_batch_model(self.model, frames), self.model)
        self.model._vwt_native_repeat = True
        self.assertIs(_cpu_batch_model(self.model, frames.expand(8, -1, -1, -1)), self.model)
        self.assertIs(_cpu_batch_model(self.model, frames[:, :, :256, :256]), self.model)
        cache = self.Cache(self.model)
        self.assertIs(_cpu_batch_model(cache, frames), cache)

    def test_every_frame_uses_correct_group_anchor_across_chunks_and_odd_tail(self):
        frames=torch.arange(17,dtype=torch.float32).div(100)[:,None,None,None].expand(-1,3,256,256)
        for channels_last in (False,True):
            with self.subTest(channels_last=channels_last),torch.inference_mode():
                data=frames.contiguous(memory_format=torch.channels_last if channels_last else torch.contiguous_format)
                cache=self.Cache(self.model)
                outputs=[]; offset=0
                for size in (3,4,4,2,4):
                    outputs.append(cache.embed(data[offset:offset+size],self.message,True));offset+=size
                actual=torch.cat(outputs)
                expected=torch.tensor([.02,.03,.04,.05,.06,.07,.08,.09,
                                       .116,.126,.136,.146,.156,.166,.176,.186,.212])
                torch.testing.assert_close(actual,expected[:,None,None,None].expand_as(actual),rtol=0,atol=3e-8)
                self.assertEqual(self.model.step_size,4)

    def test_only_verified_unit_scale_skips_original_blender(self):
        from unittest.mock import Mock
        frames = torch.full((3, 3, 256, 256), .25)
        with torch.inference_mode():
            for verified, scale in ((False, 1.), (True, .75), (True, 1.)):
                with self.subTest(verified=verified, scale=scale):
                    blender = Mock(side_effect=lambda x, p: x * scale + p * .4)
                    blender.scaling_i, blender.scaling_w = scale, .4
                    if verified:
                        blender._vwt_linear_blend = True
                    self.model.blender = blender
                    actual = self.Cache(self.model).embed(frames, self.message, True)
                    expected = frames * scale + ((frames[:, :1] + .1) * .5) * .4
                    self.assertTrue(torch.equal(actual, expected))
                    self.assertEqual(blender.call_count, int(not verified or scale != 1.))

    def test_clamping_does_not_modify_input_when_blender_returns_a_view(self):
        self.model.blender = lambda x, p: x[:]
        cache = self.Cache(self.model)
        with torch.inference_mode():
            for size in (4, 3, 2):
                frames = torch.full((size, 3, 256, 256), 1.25)
                marked = cache.embed(frames, self.message, True)
                self.assertTrue(torch.equal(marked, torch.ones_like(frames)))
                self.assertTrue(torch.all(frames == 1.25))

    def test_pixel_conversion_reuses_only_cache_output_across_groups(self):
        from vwt_watermark.embed import _encode_pixels

        cache = self.Cache(self.model)
        with torch.inference_mode():
            for count in (4, 3, 2, 1):
                frames = torch.linspace(-.2, 1.2, count * 3 * 256 * 256).reshape(count, 3, 256, 256)
                original = frames.clone()
                marked = cache.embed(frames, self.message, True)
                expected = marked.clamp(0, 1).mul_(255).round_().to(torch.uint8)
                self.assertTrue(torch.equal(_encode_pixels(marked, cache), expected))
                self.assertTrue(torch.equal(marked, expected.float()))
                _encode_pixels(frames, self.model)
                self.assertTrue(torch.equal(frames, original))

    def test_input_changes_are_rejected_before_cache_is_used(self):
        with torch.inference_mode():
            cache=self.Cache(self.model)
            frame=torch.zeros(1,3,256,256)
            cache.embed(frame,self.message,True)
            for frames,msg in ((frame,torch.zeros(1,256)),(torch.zeros(1,3,258,256),self.message)):
                with self.subTest(shape=frames.shape),self.assertRaises(ValueError):
                    cache.embed(frames,msg,True)

    def test_invalid_input_and_unvalidated_model_modes_are_rejected(self):
        for field,value in (('video_mode','alternate'),('img_size',128),('lowres_attenuation',False)):
            with self.subTest(field=field):
                original=getattr(self.model,field);setattr(self.model,field,value)
                try:
                    with self.assertRaises(ValueError): self.Cache(self.model)
                finally: setattr(self.model,field,original)
        cache=self.Cache(self.model)
        for frames,msg,is_video in ((torch.zeros(0,3,256,256),self.message,True),
                (torch.zeros(5,3,256,256),self.message,True),
                (torch.zeros(1,3,256,256,dtype=torch.float64),self.message,True),
                (torch.zeros(1,3,256,256),torch.ones(1,255),True),
                (torch.zeros(1,3,256,256),self.message,False)):
            with self.subTest(shape=frames.shape,message=msg.shape,is_video=is_video),self.assertRaises(ValueError):
                cache.embed(frames,msg,is_video)
