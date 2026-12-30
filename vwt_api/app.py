"""Local HTTP prototype for frontend integration."""

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest
from time import perf_counter
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Body, Depends, FastAPI, Header, Query, Request, Response
from fastapi import Path as PathParameter
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import FileResponse, JSONResponse

from .accounts import authenticate_token, initialize_accounts
from .assets import Asset, invalid_request, parse_upload, register_asset, stage_recording
from .audit import AccessEvent, initialize_audit, record_access
from . import nvr_catalog, nvr_jobs
from .config import load_settings
from .nvr import Segment
from .errors import ApiError
from .exports import Permission, PlaybackTraceRecord, TraceRecord, get_artifact, get_trace
from .jobs import AcceptedJob, Job, JobInput, cancel_export, get_job, initialize_jobs, submit_job
from .package_issuance import check_online_package_view, initialize_package_issues
from .playback import PlaybackUnavailable
from .playback_jobs import PlaybackState, get_playback_state, open_playback_media, start_playback
from .playback_media import package_playback_response, playback_media_response
from .recordings import (
    Recording, RecordingUnavailable, initialize_recordings, list_playback_recordings, list_recordings,
    validate_recordings_root,
)
from .terminal_audit import (ArtifactId, ObservationBindingCheck, ObservationPage, ObservationReport,
                             TerminalEvent, TerminalEventInput, check_observation_binding,
                             TerminalEventPage, accept_observation, check_terminal_write, initialize_terminal_audit,
                             list_events, list_observations, record_event)


terminal_bearer = HTTPBearer(auto_error=False, scheme_name="TerminalBearer")


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class Account(BaseModel):
    account_id: str
    permissions: list[Permission]


class NvrTracks(BaseModel):
    tracks: tuple[nvr_catalog.SearchableTrack, ...]


NvrTime = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.000)?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$")]


class NvrSearch(BaseModel, extra="forbid"):
    device_id: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    track: str = Field(pattern=r"^[1-9][0-9]{0,9}$")
    start: NvrTime
    end: NvrTime

    def segment(self) -> Segment:
        def utc(text):
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)

        try:
            return Segment(self.track, utc(self.start), utc(self.end))
        except (ValueError, OverflowError):
            raise ApiError(422, "invalid_request", "请检查开始时间、结束时间和时区。") from None


class NvrAccepted(BaseModel):
    job_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class NvrImportState(NvrAccepted):
    status: Literal["queued", "running", "succeeded", "failed"]
    received_bytes: int
    total_bytes: int | None
    recording_id: str | None
    reused: bool | None
    error_code: str | None


class NvrInterval(BaseModel):
    start: str
    end: str


class NvrSearchResult(BaseModel):
    device_id: str
    track: str
    items: list[NvrInterval]


class RecordingCatalog(BaseModel):
    recordings: tuple[Recording, ...]


class PackageViewStatus(BaseModel):
    expires_at: datetime


class PackagePlaybackPassword(BaseModel):
    password: Annotated[SecretStr, Field(min_length=1)]


PackageId = Annotated[str, PathParameter(pattern=r"^[0-9a-f]{32}$")]


class UnauthorizedDetail(BaseModel):
    code: Literal["unauthorized"] = "unauthorized"
    message: str = "请提供有效的联调凭证。"


class UnauthorizedError(BaseModel):
    error: UnauthorizedDetail


class ServiceUnavailableDetail(BaseModel):
    code: Literal["service_unavailable"] = "service_unavailable"
    message: str = "身份校验服务暂不可用，请稍后重试。"


class ServiceUnavailableError(BaseModel):
    error: ServiceUnavailableDetail


class Unauthorized(Exception):
    """The bearer credential is missing or invalid."""


bearer = HTTPBearer(auto_error=False, scheme_name="LocalBearer", description=(
    "通过 Authorization: Bearer <token> 传递不透明凭证。服务端启动配置选择 dev 联调凭证或 local 个人凭证，"
    "两种来源不互相回退；个人凭证由本机管理命令签发。"
))
request_logger = logging.getLogger("vwt.http")
request_logger.setLevel(logging.INFO)
request_logger.propagate = False
request_logger.addHandler(logging.StreamHandler())

AUDITED_OPERATIONS: dict[tuple[str, str], tuple[AccessEvent, str]] = {
    ("POST", "checkTerminalWrite"): ("terminal_write_checked", "artifact_id"),
    ("GET", "downloadArtifact"): ("artifact_download_requested", "artifact_id"),
    ("GET", "getTrace"): ("trace_lookup", "trace_id"),
    ("POST", "startPlayback"): ("playback_requested", "recording_id"),
    ("GET", "getPlaybackMedia"): ("playback_media_requested", "session_id"),
}
AUTH_FAILURE_RESPONSES = {
    503: {"model": ServiceUnavailableError, "description": "媒体探测或身份校验服务暂不可用"},
}
PACKAGE_VIEW_RESPONSES = {
    401: {"model": UnauthorizedError, "description": "unauthorized"},
    403: {"description": "local_account_required"},
    404: {"description": "package_not_found"},
    422: {"description": "invalid_request"},
    503: {"description": "service_unavailable"},
}


def local_accounts() -> dict[bytes, Account]:
    accounts: dict[bytes, Account] = {}
    definitions = (
        ("VWT_DEV_EXPORT_TOKEN", Account(account_id="dev-exporter", permissions=["watermark:embed"])),
        (
            "VWT_DEV_INVESTIGATOR_TOKEN",
            Account(account_id="dev-investigator", permissions=["watermark:extract", "trace:read"]),
        ),
    )
    for variable, account in definitions:
        token = os.environ.get(variable)
        if token is None:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError(f"Invalid Bearer credential configured in {variable}")
        encoded = token.encode("ascii")
        if encoded in accounts:
            raise ValueError("Export and investigation credentials must be distinct")
        accounts[encoded] = account
    return accounts


def create_app() -> FastAPI:
    settings = load_settings()
    if settings.auth_mode == "local":
        if any(name in os.environ for name in ("VWT_DEV_EXPORT_TOKEN", "VWT_DEV_INVESTIGATOR_TOKEN")):
            raise ValueError("Remove VWT_DEV_EXPORT_TOKEN and VWT_DEV_INVESTIGATOR_TOKEN for local authentication.")
        if settings.recordings_root is None:
            initialize_accounts(settings.data_dir)
        else:
            initialize_recordings(settings.data_dir)
        dev_accounts = {}
    else:
        dev_accounts = local_accounts()
    initialize_jobs(settings.data_dir)
    if settings.auth_mode == "local":
        initialize_package_issues(settings.data_dir)
        nvr_jobs.initialize(settings.data_dir)
        initialize_terminal_audit(settings.data_dir)
    initialize_audit(settings.data_dir)
    app = FastAPI(title="Video Watermark Trace API", version="1.0.0")

    async def authenticated_account(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Account:
        if credentials is not None:
            account = None
            if settings.auth_mode == "local":
                try:
                    person = await run_in_threadpool(authenticate_token, settings.data_dir, credentials.credentials)
                except (OSError, ValueError, sqlite3.Error):
                    # Unavailable/corrupt storage is not an invalid credential, and
                    # must never cause a fallback to the development accounts.
                    raise ApiError(503, "service_unavailable", "身份校验服务暂不可用，请稍后重试。") from None
                if person is not None:
                    account = Account(account_id=person.account_id, permissions=list(person.permissions))
            else:
                supplied = credentials.credentials.encode("utf-8")
                for token, candidate in dev_accounts.items():
                    if compare_digest(supplied, token):
                        account = candidate
            if account is not None:
                request.state.account_id = account.account_id
                return account
        raise Unauthorized

    @app.exception_handler(Unauthorized)
    async def handle_unauthorized(request: Request, error: Unauthorized) -> JSONResponse:
        request.state.error_code = "unauthorized"
        return JSONResponse(
            UnauthorizedError(error=UnauthorizedDetail()).model_dump(),
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, error: ApiError) -> JSONResponse:
        request.state.error_code = error.code
        return JSONResponse(
            {"error": {"code": error.code, "message": str(error)}},
            status_code=error.status,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        return await handle_api_error(request, ApiError(422, "invalid_request", "请检查请求字段和参数。"))

    @app.middleware("http")
    async def log_request(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = perf_counter()
        request_id = uuid4().hex
        request.state.request_id = request_id
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            route = request.scope.get("route")
            if getattr(route, "operation_id", None) in {
                "getPackageViewStatus", "readPackageMedia", "listNvrTracks", "searchNvrRecordings",
                "submitNvrImport", "getNvrImport",
            }:
                response.headers["Cache-Control"] = "private, no-store"
            return response
        finally:
            route = request.scope.get("route")
            audit_failed = False
            error_code = getattr(request.state, "error_code", None)
            audited = AUDITED_OPERATIONS.get((request.method, getattr(route, "operation_id", "")))
            if audited is not None:
                event_type, parameter = audited
                try:
                    await run_in_threadpool(
                        record_access, settings.data_dir, event_type=event_type, request_id=request_id,
                        account_id=getattr(request.state, "account_id", None),
                        resource_id=request.path_params[parameter], status_code=status_code, error_code=error_code,
                        playback_session_id=getattr(request.state, "playback_session_id", None),
                    )
                except (OSError, sqlite3.Error):
                    audit_failed = True

            level = logging.ERROR if status_code >= 500 or audit_failed else logging.INFO
            log_entry = {
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "level": logging.getLevelName(level),
                "component": "http",
                "request_id": request_id,
                "job_id": getattr(request.state, "job_id", None),
                "method": request.method,
                "route": getattr(route, "path", None),
                "status_code": status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
                "error_code": error_code,
            }
            if audit_failed:
                log_entry["audit_write_failed"] = True
            request_logger.log(level, "%s", json.dumps(log_entry))

    @app.get("/api/v1/health", operation_id="getHealth")
    async def get_health() -> Health:
        return Health()

    @app.get(
        "/api/v1/me",
        operation_id="getCurrentAccount",
        responses={
            **AUTH_FAILURE_RESPONSES,
            401: {
                "model": UnauthorizedError,
                "description": "缺少凭证，或凭证无效",
                "headers": {"WWW-Authenticate": {"schema": {"type": "string"}, "example": "Bearer"}},
            },
        },
    )
    async def get_me(account: Annotated[Account, Depends(authenticated_account)]) -> Account:
        return account

    def require_local_account() -> None:
        if settings.auth_mode != "local":
            raise ApiError(403, "local_account_required", "此入口需要个人账号。")

    @app.get("/api/v1/export-packages/{package_id}/view-status", operation_id="getPackageViewStatus",
             responses=PACKAGE_VIEW_RESPONSES)
    async def package_view_status(
        package_id: PackageId, account: Annotated[Account, Depends(authenticated_account)],
    ) -> PackageViewStatus:
        require_local_account()
        try:
            expires_at = await run_in_threadpool(check_online_package_view, settings.data_dir,
                                                 viewer=account.account_id, package_id=package_id)
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "外发包查看服务暂不可用。") from None
        return PackageViewStatus(expires_at=datetime.fromisoformat(expires_at))

    @app.post(
        "/api/v1/export-packages/{package_id}/media", operation_id="readPackageMedia", response_class=Response,
        responses={
            **PACKAGE_VIEW_RESPONSES,
            200: {"content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}},
            206: {"content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}},
            416: {"description": "所请求的字节范围无效或不可满足"},
            422: {"description": "invalid_request 或 package_decryption_failed"},
            503: {"description": "service_unavailable 或 package_server_key_unavailable"},
        },
    )
    async def read_package_media(
        package_id: PackageId, body: PackagePlaybackPassword, account: Annotated[Account, Depends(authenticated_account)],
        requested_range: Annotated[str | None, Header(alias="Range")] = None,
    ) -> Response:
        require_local_account()
        try:
            from cryptography.exceptions import UnsupportedAlgorithm
            from .export_package import PackageError

            return await run_in_threadpool(package_playback_response, settings.data_dir, requested_range,
                                           viewer=account.account_id, package_id=package_id,
                                           password=body.password.get_secret_value().encode("utf-8"))
        except ImportError:
            raise ApiError(503, "service_unavailable", "外发包查看服务暂不可用。") from None
        except PackageError:
            raise ApiError(422, "package_decryption_failed", "外发包密码错误或内容无法通过校验。") from None
        except (OSError, sqlite3.Error, ValueError, UnsupportedAlgorithm):
            raise ApiError(503, "service_unavailable", "外发包查看服务暂不可用。") from None

    async def configured_recording_root() -> Path:
        root = settings.recordings_root
        if root is not None:
            try:
                return await run_in_threadpool(validate_recordings_root, settings.data_dir, root)
            except (OSError, ValueError, RuntimeError):
                pass
        raise ApiError(503, "service_unavailable", "录像目录暂不可用。")

    def require_exporter(account: Account) -> None:
        require_local_account()
        if "watermark:embed" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有录像导出权限。")

    async def recording_root(account: Account) -> Path:
        require_exporter(account)
        return await configured_recording_root()

    nvr_responses = {
        401: {"model": UnauthorizedError, "description": "unauthorized"},
        403: {"description": "local_account_required / forbidden"},
        503: {"description": "service_unavailable"},
    }

    @app.get("/api/v1/nvr/tracks", operation_id="listNvrTracks", responses=nvr_responses)
    async def nvr_tracks(account: Annotated[Account, Depends(authenticated_account)]) -> NvrTracks:
        require_exporter(account)
        try:
            tracks = await run_in_threadpool(nvr_catalog.list_tracks, settings, account.account_id)
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "轨道列表暂不可用。") from None
        return NvrTracks(tracks=tracks)

    @app.post("/api/v1/nvr/search", operation_id="searchNvrRecordings", responses={
        **nvr_responses,
        404: {"description": "nvr_track_not_found"},
        422: {"description": "invalid_request / nvr_search_limit"},
        503: {"description": "service_unavailable / nvr_unavailable"},
    })
    async def nvr_search(body: NvrSearch, account: Annotated[Account, Depends(authenticated_account)]) -> NvrSearchResult:
        require_exporter(account)
        query = body.segment()
        try:
            result = await run_in_threadpool(nvr_catalog.search, settings, account.account_id, body.device_id, query)
        except PermissionError:
            raise ApiError(404, "nvr_track_not_found", "找不到可查询的轨道。") from None
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "轨道授权暂不可用。") from None
        if result["status"] == "search_limit":
            raise ApiError(422, "nvr_search_limit", "查询结果过多，请缩短时段。")
        if result["status"] != "search_complete":
            raise ApiError(503, "nvr_unavailable", "录像机查询暂不可用，请联系管理员核对设备连接和权限。")
        return NvrSearchResult(device_id=body.device_id, track=body.track, items=result["items"])

    @app.post("/api/v1/nvr/imports", operation_id="submitNvrImport", status_code=202, responses={
        **nvr_responses, 404: {"description": "nvr_track_not_found"}, 422: {"description": "invalid_request"},
    })
    async def submit_nvr_import(body: NvrSearch, account: Annotated[Account, Depends(authenticated_account)]) -> NvrAccepted:
        require_exporter(account)
        query = body.segment()
        try:
            job_id = await run_in_threadpool(nvr_jobs.submit, settings, account.account_id, body.device_id, query)
        except PermissionError:
            raise ApiError(404, "nvr_track_not_found", "找不到可导入的轨道。") from None
        except (OSError, ValueError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像导入服务暂不可用。") from None
        return NvrAccepted(job_id=job_id)

    @app.get("/api/v1/nvr/imports/{job_id}", operation_id="getNvrImport", responses={
        **nvr_responses, 404: {"description": "nvr_import_not_found"}, 422: {"description": "invalid_request"},
    })
    async def get_nvr_import(
        job_id: Annotated[str, PathParameter(pattern=r"^[0-9a-f]{32}$")],
        account: Annotated[Account, Depends(authenticated_account)],
    ) -> NvrImportState:
        require_exporter(account)
        try:
            state = await run_in_threadpool(nvr_jobs.get, settings.data_dir, account.account_id, job_id)
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像导入任务暂不可查。") from None
        if state is None:
            raise ApiError(404, "nvr_import_not_found", "找不到该导入任务。")
        if state["error_code"] not in {
            None, "import_forbidden", "source_changed", "exact_segment_required", "ambiguous_recording",
            "insufficient_disk_space", "storage_unavailable", "previous_import_unavailable", "cancelled",
            "invalid_download_size", "incomplete_download", "unsupported_container", "media_probe_failed",
        }:
            state["error_code"] = "nvr_unavailable"
        return NvrImportState(**state)

    @app.get("/api/v1/playback-recordings", operation_id="listPlaybackRecordings",
             responses=AUTH_FAILURE_RESPONSES)
    async def read_playback_catalog(
        response: Response, account: Annotated[Account, Depends(authenticated_account)],
    ) -> RecordingCatalog:
        require_local_account()
        await configured_recording_root()
        try:
            rows = await run_in_threadpool(list_playback_recordings, settings.data_dir, account.account_id)
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像目录暂不可用。") from None
        response.headers["Cache-Control"] = "no-store"
        return RecordingCatalog(recordings=rows)

    @app.post("/api/v1/recordings/{recording_id}/playback-sessions", operation_id="startPlayback",
              status_code=202, responses=AUTH_FAILURE_RESPONSES)
    async def create_playback(
        recording_id: str, request: Request, response: Response, account: Annotated[Account, Depends(authenticated_account)],
    ) -> PlaybackState:
        require_local_account()
        await configured_recording_root()
        response.headers["Cache-Control"] = "no-store"
        try:
            playback = await run_in_threadpool(start_playback, settings.data_dir, recording_id, account.account_id,
                                               ttl=timedelta(minutes=settings.playback_session_ttl_minutes))
            request.state.playback_session_id = playback.session_id
            return playback
        except PlaybackUnavailable:
            raise ApiError(404, "recording_not_found", "找不到可调阅的录像。") from None
        except (OSError, sqlite3.Error, RuntimeError):
            raise ApiError(503, "service_unavailable", "录像调阅服务暂不可用。") from None

    @app.get("/api/v1/playback-sessions/{session_id}", operation_id="getPlaybackState",
             responses=AUTH_FAILURE_RESPONSES)
    async def read_playback(
        session_id: str, response: Response, account: Annotated[Account, Depends(authenticated_account)],
    ) -> PlaybackState:
        require_local_account()
        await configured_recording_root()
        response.headers["Cache-Control"] = "no-store"
        try:
            return await run_in_threadpool(get_playback_state, settings.data_dir, session_id, account.account_id)
        except PlaybackUnavailable:
            raise ApiError(404, "playback_not_found", "找不到可访问的调阅会话。") from None
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像调阅服务暂不可用。") from None

    @app.get(
        "/api/v1/playback-sessions/{session_id}/media", operation_id="getPlaybackMedia", response_class=Response,
        responses={
            **AUTH_FAILURE_RESPONSES,
            200: {"content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}},
            206: {"content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}},
            416: {"description": "所请求的字节范围无效或不可满足"},
        },
    )
    async def read_playback_media(
        session_id: str, account: Annotated[Account, Depends(authenticated_account)],
        requested_range: Annotated[str | None, Header(alias="Range")] = None,
    ) -> Response:
        require_local_account()
        await configured_recording_root()
        try:
            stream, size = await run_in_threadpool(open_playback_media, settings.data_dir, session_id,
                                                   account.account_id)
        except PlaybackUnavailable:
            raise ApiError(404, "playback_not_found", "找不到可播放的调阅副本。") from None
        except (OSError, RuntimeError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像调阅服务暂不可用。") from None
        return playback_media_response(stream, size, requested_range)

    @app.get("/api/v1/recordings", operation_id="listRecordings", responses=AUTH_FAILURE_RESPONSES)
    async def read_recording_catalog(account: Annotated[Account, Depends(authenticated_account)]) -> RecordingCatalog:
        await recording_root(account)
        try:
            rows = await run_in_threadpool(list_recordings, settings.data_dir, account.account_id)
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像目录暂不可用。") from None
        return RecordingCatalog(recordings=rows)

    @app.post("/api/v1/recordings/{recording_id}/assets", operation_id="stageRecordingAsset", status_code=201,
              responses=AUTH_FAILURE_RESPONSES)
    async def stage_recording_asset(
        recording_id: str, account: Annotated[Account, Depends(authenticated_account)],
    ) -> Asset:
        root = await recording_root(account)
        try:
            return await run_in_threadpool(stage_recording, root, recording_id, account.account_id, settings)
        except RecordingUnavailable:
            raise ApiError(404, "recording_not_found", "找不到可用的录像，请重新选择。") from None
        except (OSError, sqlite3.Error):
            raise ApiError(503, "service_unavailable", "录像暂存服务暂不可用。") from None

    @app.post(
        "/api/v1/assets",
        operation_id="uploadAsset",
        status_code=201,
        responses=AUTH_FAILURE_RESPONSES,
        openapi_extra={
            "requestBody": {"required": True, "content": {"multipart/form-data": {
                "schema": {"type": "object", "required": ["file", "purpose"], "properties": {
                    "file": {"type": "string", "format": "binary"},
                    "purpose": {"type": "string", "enum": ["source", "sample"]},
                }},
            }}},
        },
    )
    async def upload_asset(
        request: Request, account: Annotated[Account, Depends(authenticated_account)],
    ) -> Asset:
        form = await parse_upload(request)
        try:
            purpose = form.get("purpose")
            file = form.get("file")
            if len(form.multi_items()) != 2 or purpose not in ("source", "sample") or not isinstance(file, UploadFile):
                raise invalid_request()
            permission = "watermark:embed" if purpose == "source" else "watermark:extract"
            if permission not in account.permissions:
                raise ApiError(403, "forbidden", "当前账号没有上传该类素材的权限。")
            return await run_in_threadpool(register_asset, file, purpose, account.account_id, settings)
        finally:
            await form.close()

    @app.post(
        "/api/v1/jobs", operation_id="createJob", status_code=202,
        responses={**AUTH_FAILURE_RESPONSES, 202: {"headers": {"Location": {"schema": {"type": "string"}}}}},
    )
    async def create_job(
        request: Request,
        response: Response,
        account: Annotated[Account, Depends(authenticated_account)],
        payload: Annotated[JobInput, Body(discriminator="type")],
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1)],
    ) -> AcceptedJob:
        permission = "watermark:embed" if payload.type == "embed" else "watermark:extract"
        if permission not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有此操作权限。")
        job = await run_in_threadpool(submit_job, settings.data_dir, account.account_id, key, payload,
                                      permissions=account.permissions, embed_profile_id=settings.embed_watermark_profile)
        request.state.job_id = job.job_id
        response.headers["Location"] = f"/api/v1/jobs/{job.job_id}"
        return job

    @app.post("/api/v1/jobs/{job_id}/cancel", operation_id="cancelExportJob",
              responses={**AUTH_FAILURE_RESPONSES, 401: {"description": "unauthorized"},
                         403: {"description": "forbidden"}, 404: {"description": "job_not_found"},
                         409: {"description": "job_finished"}})
    async def cancel_export_job(
        job_id: str, request: Request, account: Annotated[Account, Depends(authenticated_account)],
    ) -> Job:
        if "watermark:embed" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有取消导出的权限。")
        await run_in_threadpool(cancel_export, settings.data_dir, job_id, owner=account.account_id)
        request.state.job_id = job_id
        return await run_in_threadpool(get_job, settings.data_dir, account.account_id, job_id)

    @app.get("/api/v1/jobs/{job_id}", operation_id="getJob", responses=AUTH_FAILURE_RESPONSES)
    async def read_job(
        job_id: str, request: Request, account: Annotated[Account, Depends(authenticated_account)],
    ) -> Job:
        job = await run_in_threadpool(get_job, settings.data_dir, account.account_id, job_id)
        permission = "watermark:embed" if job.type == "embed" else "watermark:extract"
        if permission not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有此操作权限。")
        request.state.job_id = job.job_id
        return job

    @app.get(
        "/api/v1/artifacts/{artifact_id}", operation_id="downloadArtifact", response_class=FileResponse,
        responses={**AUTH_FAILURE_RESPONSES, 200: {
            "content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
        }},
    )
    async def download_artifact(
        artifact_id: str, account: Annotated[Account, Depends(authenticated_account)],
    ) -> FileResponse:
        if "watermark:embed" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有下载成品的权限。")
        path = await run_in_threadpool(get_artifact, settings.data_dir, account.account_id, artifact_id)
        return FileResponse(path, media_type="video/mp4", filename="watermarked-video.mp4",
                            headers={"Cache-Control": "private, no-store"})

    @app.post("/api/v1/artifacts/{artifact_id}/write-check", operation_id="checkTerminalWrite",
              status_code=204, response_class=Response, responses={
                  204: {"headers": {"X-VWT-Volume-Fingerprint": {
                      "required": True, "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                  }}},
                  **AUTH_FAILURE_RESPONSES, 401: {"model": UnauthorizedError},
                  403: {"description": "forbidden or local_account_required"},
                  404: {"description": "artifact_not_found"}, 422: {"description": "invalid_request"},
              })
    async def check_write(
        request: Request,
        artifact_id: ArtifactId, account: Annotated[Account, Depends(authenticated_account)],
        fingerprint: Annotated[str, Header(alias="X-VWT-Volume-Fingerprint", pattern=r"^[0-9a-f]{64}$")],
        terminal_token: Annotated[str | None, Header(alias="X-VWT-Terminal-Token")] = None,
    ) -> Response:
        require_local_account()
        if "watermark:embed" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有导出权限。")
        if not terminal_token:
            raise Unauthorized
        try:
            await run_in_threadpool(check_terminal_write, settings.data_dir, terminal_token,
                                    account.account_id, artifact_id, fingerprint, request.state.request_id)
        except ApiError as error:
            if error.status == 401:
                raise Unauthorized from None
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "写盘资格暂时无法核对。") from None
        return Response(status_code=204, headers={"Cache-Control": "no-store", "X-VWT-Volume-Fingerprint": fingerprint})

    @app.get("/api/v1/traces/{trace_id}", operation_id="getTrace", responses=AUTH_FAILURE_RESPONSES,
             response_model_exclude_none=True)
    async def read_trace_record(
        trace_id: str, account: Annotated[Account, Depends(authenticated_account)],
    ) -> TraceRecord | PlaybackTraceRecord:
        if "trace:read" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有水印查档权限。")
        return await run_in_threadpool(get_trace, settings.data_dir, trace_id)

    @app.post("/api/v1/terminal-observations/check-binding", operation_id="checkObservationBinding",
              status_code=204, response_class=Response, responses={
                  401: {"model": UnauthorizedError, "description": "unauthorized"},
                  403: {"description": "forbidden"},
                  422: {"description": "invalid_request"},
                  503: {"model": ServiceUnavailableError, "description": "service_unavailable"},
              })
    async def verify_observation_binding(
        check: ObservationBindingCheck,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(terminal_bearer)],
    ) -> Response:
        if credentials is None or settings.auth_mode != "local":
            raise Unauthorized
        try:
            await run_in_threadpool(check_observation_binding, settings.data_dir, credentials.credentials, check)
        except ApiError as error:
            if error.status == 401:
                raise Unauthorized from None
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "终端凭证核对暂不可用。") from None
        return Response(status_code=204)

    @app.post("/api/v1/terminal-observations", operation_id="reportTerminalObservation",
              status_code=204, response_class=Response, responses={
                  401: {"model": UnauthorizedError, "description": "unauthorized"},
                  403: {"description": "forbidden"},
                  409: {"description": "observation_conflict"},
                  422: {"description": "invalid_request"},
                  503: {"model": ServiceUnavailableError, "description": "service_unavailable"},
              })
    async def report_terminal_observation(
        report: ObservationReport,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(terminal_bearer)],
    ) -> Response:
        if credentials is None or settings.auth_mode != "local":
            raise Unauthorized
        try:
            await run_in_threadpool(accept_observation, settings.data_dir, credentials.credentials, report)
        except ApiError as error:
            if error.status == 401:
                raise Unauthorized from None
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "终端上报暂不可用。") from None
        # Acknowledgement must not reveal whether the content was registered.
        return Response(status_code=204)

    @app.post("/api/v1/terminal-events", operation_id="recordTerminalEvent", status_code=201,
              response_model_exclude_unset=True, responses={
                  **AUTH_FAILURE_RESPONSES, 200: {"model": TerminalEvent},
                  401: {"model": UnauthorizedError, "description": "unauthorized"},
                  403: {"description": "forbidden"},
                  404: {"description": "artifact_not_found"},
                  409: {"description": "terminal_event_conflict or trace_artifact_mismatch"},
                  422: {"description": "invalid_request"}, 503: {"description": "service_unavailable"},
              })
    async def report_terminal_event(
        event: TerminalEventInput, response: Response,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(terminal_bearer)],
    ) -> TerminalEvent:
        if credentials is None or settings.auth_mode != "local":
            raise Unauthorized
        try:
            saved, created = await run_in_threadpool(record_event, settings.data_dir, credentials.credentials, event)
        except ApiError as error:
            if error.status == 401:
                raise Unauthorized from None
            raise
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "终端审计暂不可用。") from None
        if not created:
            response.status_code = 200
        return saved

    audit_responses = {
        **AUTH_FAILURE_RESPONSES, 404: {"description": "trace_not_found"},
        401: {"model": UnauthorizedError, "description": "unauthorized"},
        403: {"description": "forbidden or local_account_required"},
        422: {"description": "invalid_request"}, 503: {"description": "service_unavailable"},
    }

    def require_investigator(account: Annotated[Account, Depends(authenticated_account)]) -> None:
        require_local_account()
        if "trace:read" not in account.permissions:
            raise ApiError(403, "forbidden", "当前账号没有水印查档权限。")

    @app.get("/api/v1/traces/{trace_id}/export-observations", operation_id="listTraceExportObservations",
             dependencies=[Depends(require_investigator)], responses=audit_responses)
    async def read_export_observations(
        trace_id: Annotated[str, PathParameter(pattern=r"^[0-9a-f]{8}$")],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    ) -> ObservationPage:
        try:
            return await run_in_threadpool(list_observations, settings.data_dir, trace_id, limit, cursor)
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "成品命中记录暂不可用。") from None

    @app.get("/api/v1/traces/{trace_id}/terminal-events", operation_id="listTraceTerminalEvents",
             dependencies=[Depends(require_investigator)], response_model_exclude_unset=True, responses=audit_responses)
    async def read_terminal_events(
        trace_id: Annotated[str, PathParameter(pattern=r"^[0-9a-f]{8}$")],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    ) -> TerminalEventPage:
        try:
            return await run_in_threadpool(list_events, settings.data_dir, trace_id, limit, cursor)
        except (OSError, sqlite3.Error, ValueError):
            raise ApiError(503, "service_unavailable", "终端审计暂不可用。") from None

    return app
