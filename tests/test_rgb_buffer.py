"""The FFmpeg pipe accepts a flat contiguous byte view without an extra batch copy."""
import io
import unittest

try:
    import torch
except ImportError:
    torch = None


@unittest.skipIf(torch is None, "Install the watermark dependencies for RGB tests")
class RGBBufferTests(unittest.TestCase):
    def test_pipe_bytes_for_contiguous_channels_last_and_tail_batches(self):
        from vwt_watermark.embed import _rgb_buffer

        for count in (1, 4, 8):
            for layout in (torch.contiguous_format, torch.channels_last):
                with self.subTest(count=count, layout=layout):
                    data = torch.arange(count * 3 * 5 * 7, dtype=torch.uint8).reshape(count, 3, 5, 7)
                    data = data.contiguous(memory_format=layout)
                    expected = data.permute(0, 2, 3, 1).contiguous().numpy().tobytes()
                    view = _rgb_buffer(data)
                    del data
                    self.assertIsInstance(view, memoryview)
                    self.assertEqual(view.ndim, 1)
                    pipe = io.BytesIO()
                    self.assertEqual(pipe.write(view), len(expected))
                    self.assertEqual(pipe.getvalue(), expected)

    def test_already_interleaved_storage_is_shared(self):
        from vwt_watermark.embed import _rgb_buffer

        data = torch.zeros(2, 3, 5, 7, dtype=torch.uint8).contiguous(memory_format=torch.channels_last)
        view = _rgb_buffer(data)
        data[0, 2, 0, 0] = 99
        self.assertEqual(view[2], 99)
