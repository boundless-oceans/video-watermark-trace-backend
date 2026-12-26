"""Server-selected device operations. Call only after authorizing the track."""

import os
from dataclasses import dataclass
from typing import Callable, Protocol

from . import hikvision_isapi
from .config import NvrDevice, Settings
from .nvr import Segment


Progress = Callable[[int, int | None, float], None]


class DeviceAdapter(Protocol):
    @property
    def source_id(self) -> str:
        """Stable recording source identity, independent of account credentials."""
        ...

    def search(self, query: Segment) -> dict: ...

    def import_segment(self, query: Segment, *, camera: str, progress: Progress) -> dict: ...


@dataclass(frozen=True, repr=False)
class HikvisionIsapi:
    settings: Settings
    device: NvrDevice

    @property
    def source_id(self) -> str:
        # Keep existing queue keys and recording identities valid across upgrades.
        playback = self.device.rtsp_playback
        if playback:
            return f"{self.device.origin}#rtsp:{playback.port}:{playback.clock}"
        return self.device.origin

    def search(self, query: Segment) -> dict:
        return self._request(query)

    def import_segment(self, query: Segment, *, camera: str, progress: Progress) -> dict:
        options = dict(import_settings=self.settings, camera=camera, progress=progress)
        if self.device.rtsp_playback:
            options["playback"] = self.device.rtsp_playback
        return self._request(query, **options)

    def _request(self, query: Segment, **options) -> dict:
        prefix = f"VWT_NVR_{self.device.device_id}_"
        username = os.environ.get(prefix + "USERNAME", "").strip()
        password = os.environ.get(prefix + "PASSWORD", "")
        if not username or not password:
            return {"status": "credentials_unavailable", "stage": "device"}
        return hikvision_isapi.run(self.device.origin, username, password, self.device.ca,
                                   self.settings.probe_timeout_seconds, query, **options)


def adapter_for(settings: Settings, device: NvrDevice) -> DeviceAdapter:
    if device.adapter == "hikvision_isapi":
        return HikvisionIsapi(settings, device)
    raise ValueError("Unsupported NVR adapter")
