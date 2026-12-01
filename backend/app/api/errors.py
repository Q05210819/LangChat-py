import logging
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_context: ContextVar[str] = ContextVar("request_id", default="")
logger = logging.getLogger(__name__)


class PlatformDTO(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
        ser_json_temporal="milliseconds",
    )


class PlatformError(Exception):
    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        # Preserve upstream BizException status behavior unless explicitly overridden.
        self.http_status = http_status or (401 if code.startswith("AUTH_") else 400)


def _data(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, (list, tuple)):
        return [_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _data(item) for key, item in value.items()}
    return value


def ok(data: Any = None) -> dict[str, Any]:
    return {
        "code": "SUCCESS", "message": "success", "data": _data(data),
        "requestId": request_id_context.get(),
    }


def fail(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"code": code, "message": message, "data": None,
         "requestId": request_id_context.get()},
        status_code=status,
    )


def internal_error() -> JSONResponse:
    # Raw exception messages may contain credentials or SQL; never send them to clients.
    return fail("COMMON_500", "系统异常", 500)


# External OpenAI-compatible surface (``/v1/...``) never uses the platform envelope:
# clients of that surface only understand ``{"error": {...}}``.

_OPENAI_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "invalid_request_error",
    409: "invalid_request_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
}


def is_external_path(path: str) -> bool:
    return path.startswith("/v1/")


def openai_error(
    status: int, message: str, error_type: str | None = None, code: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"error": {
            "message": message,
            "type": error_type or _OPENAI_ERROR_TYPES.get(status, "api_error"),
            "param": None,
            "code": code,
        }},
        status_code=status,
    )


class RequestTraceMiddleware:
    """Pure ASGI middleware preserves context and streaming cancellation semantics."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming_id = Headers(scope=scope).get("X-Request-Id", "")
        request_id = incoming_id if incoming_id.strip() else uuid4().hex
        token = request_id_context.set(request_id)
        started = False

        async def traced_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-Id"] = request_id
                headers["X-Trace-Id"] = request_id
                started = True
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        except Exception as exc:
            logger.error("Unhandled request failure request_id=%r type=%s", request_id, type(exc).__name__)
            if started:
                raise
            if is_external_path(scope.get("path", "")):
                await openai_error(500, "系统异常")(scope, receive, traced_send)
            else:
                await internal_error()(scope, receive, traced_send)
        finally:
            request_id_context.reset(token)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(PlatformError)
    async def platform_error_handler(request: Request, exc: PlatformError):
        if is_external_path(request.url.path):
            return openai_error(exc.http_status, exc.message, code=exc.code)
        return fail(exc.code, exc.message, exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        message = errors[0]["msg"] if errors else "请求参数不合法"
        if is_external_path(request.url.path):
            return openai_error(400, message)
        return fail("COMMON_400", message, 400)

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException):
        if is_external_path(request.url.path):
            response = openai_error(exc.status_code, str(exc.detail))
        else:
            code = f"AUTH_{exc.status_code}" if exc.status_code in (401, 403) else f"COMMON_{exc.status_code}"
            response = fail(code, str(exc.detail), exc.status_code)
        if exc.headers:
            response.headers.update(exc.headers)
        return response
