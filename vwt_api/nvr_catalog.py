"""Account-scoped ISAPI searches. Callers supply the authenticated account ID."""

import os
from dataclasses import dataclass

from . import hikvision_isapi
from .config import NvrDevice, Settings
from .nvr import Segment
from .storage import open_database


@dataclass(frozen=True)
class SearchableTrack:
    device_id: str
    track: str
    camera_id: str
    can_import: bool


def list_tracks(settings: Settings, account_id: str) -> tuple[SearchableTrack, ...]:
    if settings.auth_mode != "local" or not settings.nvr_devices:
        return ()
    with open_database(settings.data_dir) as db:
        allowed = db.execute("""
            SELECT 1 FROM local_accounts JOIN account_roles USING (account_id)
            WHERE account_id = ? AND enabled = 1 AND role = 'exporter'
        """, (account_id,)).fetchone()
    if not allowed:
        return ()
    return tuple(
        SearchableTrack(device.device_id, track.track, track.camera_id, account_id in track.import_accounts)
        for device in settings.nvr_devices for track in device.tracks
        if account_id in track.search_accounts
    )


def search(settings: Settings, account_id: str, device_id: str, query: Segment) -> dict:
    # Recheck access even if the caller previously loaded the catalog.
    if not any(t.device_id == device_id and t.track == query.channel for t in list_tracks(settings, account_id)):
        raise PermissionError("NVR track unavailable")
    if query.start.microsecond or query.end.microsecond:
        raise ValueError("Whole seconds required")
    device = next(d for d in settings.nvr_devices if d.device_id == device_id)
    return request_segment(settings, device, query)


def request_segment(settings: Settings, device: NvrDevice, query: Segment, *, camera=None, progress=None) -> dict:
    """Use the server credentials only after the caller has authorized the operation."""
    device_id = device.device_id
    prefix = f"VWT_NVR_{device.device_id}_"
    username = os.environ.get(prefix + "USERNAME", "").strip()
    password = os.environ.get(prefix + "PASSWORD", "")
    if not username or not password:
        return {"status": "credentials_unavailable", "stage": "device"}
    options = {} if camera is None else dict(import_settings=settings, camera=camera, progress=progress)
    return hikvision_isapi.run(device.origin, username, password, device.ca,
                               settings.probe_timeout_seconds, query, **options)
