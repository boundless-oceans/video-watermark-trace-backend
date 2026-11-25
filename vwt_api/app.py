"""Local HTTP prototype for frontend integration."""

import json
import logging
import os
import re
from datetime import datetime, timezone
from secrets import compare_digest
from time import perf_counter
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import JSONResponse


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class Account(BaseModel):
    account_id: str
    permissions: list[Literal["watermark:embed", "watermark:extract", "trace:read"]]


class UnauthorizedDetail(BaseModel):
    code: Literal["unauthorized"] = "unauthorized"
    message: str = "请提供有效的联调凭证。"


class UnauthorizedError(BaseModel):
    error: UnauthorizedDetail


class Unauthorized(Exception):
    """The bearer credential is missing or invalid."""


bearer = HTTPBearer(auto_error=False, scheme_name="LocalBearer")
request_logger = logging.getLogger("vwt.http")
request_logger.setLevel(logging.INFO)
request_logger.propagate = False
request_logger.addHandler(logging.StreamHandler())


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
    accounts = local_accounts()
    app = FastAPI(title="Video Watermark Trace API", version="1.0.0")

    async def authenticated_account(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Account:
        if credentials is not None:
            supplied = credentials.credentials.encode("utf-8")
            account = None
            for token, candidate in accounts.items():
                if compare_digest(supplied, token):
                    account = candidate
            if account is not None:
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

    @app.middleware("http")
    async def log_request(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = perf_counter()
        request_id = uuid4().hex
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            level = logging.ERROR if status_code >= 500 else logging.INFO
            request_logger.log(level, "%s", json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "level": logging.getLevelName(level),
                "component": "http",
                "request_id": request_id,
                "method": request.method,
                "route": getattr(route, "path", None),
                "status_code": status_code,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
                "error_code": getattr(request.state, "error_code", None),
            }))

    @app.get("/api/v1/health", operation_id="getHealth")
    async def get_health() -> Health:
        return Health()

    @app.get(
        "/api/v1/me",
        operation_id="getCurrentAccount",
        responses={
            401: {
                "model": UnauthorizedError,
                "description": "缺少凭证，或凭证无效",
                "headers": {"WWW-Authenticate": {"schema": {"type": "string"}, "example": "Bearer"}},
            },
        },
    )
    async def get_me(account: Annotated[Account, Depends(authenticated_account)]) -> Account:
        return account

    return app
