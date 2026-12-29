"""CPU propagation for one native group or an opt-in eight-frame cache per video."""

import torch
from torch.nn.functional import interpolate


class CachedRepeatEmbedder:
    # Media ingestion is bounded independently of the eight-frame prediction group.
    chunk_size = 4
    step_size = 4
    _group_size = 8

    @classmethod
    def for_native_group(cls, model: torch.jit.ScriptModule) -> "CachedRepeatEmbedder":
        """Use a fresh predictor for a single native batch, including its tail."""
        group = cls(model)
        group._group_size = model.step_size
        return group

    def __init__(self, model: torch.jit.ScriptModule) -> None:
        if (model.video_mode != "repeat" or model.img_size != 256
                or not model.lowres_attenuation or not model.embedder.yuv or not model.clamp):
            raise ValueError("CPU cache requires the validated YUV/256/repeat/lowres/clamp model configuration.")
        self._model = model
        self._position = 0
        self._prediction = None
        self._geometry = None
        self._message = None

    @property
    def blender(self):
        return self._model.blender

    def _blend(self, frames: torch.Tensor, prediction: torch.Tensor) -> torch.Tensor:
        blender = self.blender
        if getattr(blender, "_vwt_linear_blend", False) is True and blender.scaling_i == 1.0:
            # Avoid allocating a full RGB batch for frames * 1.0.
            return (frames + prediction * blender.scaling_w).clamp_(0, 1)
        # A custom blender may return a view of the input.
        return blender(frames, prediction).clamp(0, 1)

    @staticmethod
    def _resize(values: torch.Tensor, size: tuple[int, int]) -> torch.Tensor:
        if tuple(values.shape[-2:]) == size:
            return values
        return interpolate(values, size=size, mode="bilinear", align_corners=False, antialias=True)

    def embed(self, frames: torch.Tensor, message: torch.Tensor, is_video: bool) -> torch.Tensor:
        if (not is_video or frames.ndim != 4 or not 1 <= len(frames) <= self.chunk_size
                or frames.shape[1] != 3 or min(frames.shape[-2:]) < 1
                or frames.device.type != "cpu" or frames.dtype != torch.float32
                or message.shape != (1, 256) or message.device.type != "cpu"
                or message.dtype != torch.float32 or not bool(torch.isfinite(message).all())):
            raise ValueError("CPU cache requires 1-4 RGB float32 CPU video frames and one finite 256-bit message.")
        geometry = tuple(frames.shape[-2:])
        if self._geometry is not None and (geometry != self._geometry or not torch.equal(message, self._message)):
            raise ValueError("Create a new CPU cache for each video or message.")
        if self._geometry is None:
            self._geometry, self._message = geometry, message.clone()

        # Only a batch spanning two prediction groups needs an assembly buffer.
        output = torch.empty_like(frames) if self._position + len(frames) > self._group_size else None
        offset = 0
        while offset < len(frames):
            count = min(self._group_size - self._position, len(frames) - offset)
            part = frames[offset:offset + count]
            low = self._resize(part, (256, 256))
            if self._position == 0:
                anchor = low[:1]
                # Preserve the reference [::8] view's stride through RGB2YUV.
                # With N=1 this changes metadata only, without reading extra frames.
                anchor = torch.as_strided(anchor, anchor.size(),
                                          (anchor.stride(0) * self._group_size, *anchor.stride()[1:]))
                self._prediction = self._model.embedder(self._model.rgb2yuv(anchor)[:, :1], message)
            prediction = self._prediction.repeat(count, 1, 1, 1)
            prediction = self._model.attenuation.heatmaps(low, 0.3) * prediction
            marked = self._blend(part, self._resize(prediction, geometry))
            if output is not None:
                output[offset:offset + count] = marked
            offset += count
            self._position = (self._position + count) % self._group_size
            if self._position == 0:
                self._prediction = None
        return marked if output is None else output
