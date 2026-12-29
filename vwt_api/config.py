"""Load backend runtime settings once, at application startup."""

import os
import re
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from vwt_watermark.profile import LEGACY_PROFILE, EXPERIMENTAL_CPU_CACHE_PROFILE

from .errors import ApiError

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config.yml"
DEFAULT_OUTBOX_MAX_REPORTS = 10_000


def nvr_endpoint(value: str):
    import httpx

    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid NVR address") from None
    if (url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/"
            or url.fragment or url.port == 0 or "\\" in value or "@" in value):
        raise ValueError("Expected an HTTPS origin")
    return url


class NvrTrack(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    track: str = Field(pattern=r"^[1-9][0-9]{0,9}$")
    camera_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    search_accounts: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")], ...] = ()
    import_accounts: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")], ...] = ()

    @model_validator(mode="after")
    def require_search_access(self) -> "NvrTrack":
        if not set(self.import_accounts).issubset(self.search_accounts):
            raise ValueError("NVR import accounts must also have search access")
        return self

    @field_validator("camera_id")
    @classmethod
    def printable_camera(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Invalid camera identifier")
        return value


class RtspPlayback(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    clock: Literal["utc", "utc_plus_8"]
    port: Annotated[int, Field(strict=True, ge=1, le=65535)] = 554


class NvrDevice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    device_id: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    adapter: Literal["hikvision_isapi"] = "hikvision_isapi"
    origin: str = Field(repr=False)
    ca: Path | None = Field(default=None, repr=False)
    tracks: tuple[NvrTrack, ...]
    rtsp_playback: RtspPlayback | None = None

    @model_validator(mode="after")
    def check_playback_host(self):
        if self.rtsp_playback:
            from ipaddress import IPv4Address
            address = IPv4Address(nvr_endpoint(self.origin).host)
            if not address.is_loopback and not (
                address.packed[0] == 10 or address.packed[:2] == bytes([192, 168])
                or address.packed[0] == 172 and 16 <= address.packed[1] <= 31
            ):
                raise ValueError("RTSP playback requires a private IPv4 recorder")
        return self

    @field_validator("origin")
    @classmethod
    def validate_origin(cls, value: str) -> str:
        return str(nvr_endpoint(value).copy_with(path="/"))

    @field_validator("tracks")
    @classmethod
    def unique_tracks(cls, tracks):
        if len({t.track for t in tracks}) != len(tracks):
            raise ValueError("Duplicate NVR track")
        return tracks


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, validate_default=True, hide_input_in_errors=True,
    )

    data_dir: Path = Path("data")
    recordings_root: Path | None = None
    hcnet_sdk_dir: Path | None = None
    playback_session_ttl_minutes: Annotated[int, Field(strict=True, ge=1, le=1440)] = 30
    ffmpeg: Annotated[str, Field(strict=True, min_length=1)] = "ffmpeg"
    ffprobe: Annotated[str, Field(strict=True, min_length=1)] = "ffprobe"
    ffmpeg_threads: Annotated[int, Field(strict=True, ge=0)] = 0
    ffmpeg_filter_threads: Annotated[int, Field(strict=True, ge=0)] = 0
    probe_timeout_seconds: Annotated[int, Field(strict=True, gt=0)] = 30
    import_remux_timeout_seconds: Annotated[int, Field(strict=True, gt=0)] = 60
    nvr_disk_reserve_mib: Annotated[int, Field(strict=True, ge=0)] = 512
    nvr_download_limit_mib: Annotated[int, Field(strict=True, ge=1, le=512)] = 512
    nvr_devices: tuple[NvrDevice, ...] = ()
    export_sample_min_seconds: Annotated[int, Field(strict=True, ge=0)] = 30
    export_expand_inconclusive: Annotated[bool, Field(strict=True)] = False
    asset_retention_hours: Annotated[int, Field(strict=True, gt=0)] = 24
    artifact_retention_hours: Annotated[int, Field(strict=True, gt=0)] = 24
    auth_mode: Literal["dev", "local"] = "dev"
    auth_token_ttl_hours: Annotated[int, Field(strict=True, gt=0)] = 24
    outbox_max_reports: Annotated[int, Field(strict=True, gt=0)] = DEFAULT_OUTBOX_MAX_REPORTS
    videoseal_model: Path | None = None
    videoseal_device: Literal["auto", "cpu"] = "auto"
    videoseal_experimental_cpu_cache: Annotated[bool, Field(strict=True)] = False
    visible_watermark_font: Path | None = None
    visible_watermark_text: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)] = "授权调阅"

    @field_validator("nvr_devices")
    @classmethod
    def unique_devices(cls, devices):
        if len({device.device_id for device in devices}) != len(devices):
            raise ValueError("Duplicate NVR device identifier")
        return devices

    @model_validator(mode="after")
    def validate_cache_device(self) -> "Settings":
        if self.videoseal_experimental_cpu_cache and self.videoseal_device != "cpu":
            raise ValueError("videoseal_experimental_cpu_cache requires videoseal_device: cpu")
        return self

    @property
    def embed_watermark_profile(self) -> str:
        return (EXPERIMENTAL_CPU_CACHE_PROFILE if self.videoseal_experimental_cpu_cache
                else LEGACY_PROFILE).profile_id

    @field_validator("data_dir")
    @classmethod
    def resolve_data_dir(cls, value: Path) -> Path:
        return value.resolve()


def load_settings() -> Settings:
    path = Path(os.environ.get("VWT_CONFIG", DEFAULT_CONFIG))
    try:
        values = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot read configuration {path}: {error}") from error

    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError(f"Configuration {path} must be a YAML mapping")

    for key, variable in (
        ("data_dir", "VWT_DATA_DIR"), ("ffmpeg", "VWT_FFMPEG"), ("ffprobe", "VWT_FFPROBE"),
        ("videoseal_model", "VWT_VIDEOSEAL_MODEL"),
        ("visible_watermark_font", "VWT_VISIBLE_WATERMARK_FONT"),
        ("hcnet_sdk_dir", "VWT_HCNET_SDK_DIR"),
    ):
        if variable in os.environ:
            values[key] = os.environ[variable]

    try:
        return Settings.model_validate(values)
    except ValidationError as error:
        raise ValueError(f"Invalid configuration {path}: {error}") from error


def require_package_server_key() -> bytes:
    """Read the online package secret only when an operation requires it."""
    configured = os.environ.get("VWT_PACKAGE_SERVER_KEY", "")
    if re.fullmatch(r"[0-9a-fA-F]{64}", configured) is None:
        raise ApiError(503, "package_server_key_unavailable", "请配置 32 字节十六进制服务端密钥。")
    return bytes.fromhex(configured)
