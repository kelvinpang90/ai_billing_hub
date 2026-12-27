"""The standard interface: `POST /anthropic/v1/messages` (设计闸门 #911 v7 §2.1–§2.6).

处理顺序固定：收到请求头即开始计总时限并生成 request_id → 鉴权与状态 →
查询参数与请求头 → `Content-Length`（缺 411、超上限 413）→ 大请求名额 →
读正文 → 线程里校验 → 解析模型 → Hub 的密钥 → 线程里输出字节 → 调供应商 →
释放名额 → 落库 → 返回。鉴权失败、411、413、名额已满时都没有读过请求体。

错误正文是 §2.3 的形状，每个错误都显式带 `x-should-retry`；成功时正文是
供应商应答的原始字节。日志、数据库、错误正文都不含请求或应答内容。
其他接口的错误信封不受影响。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

from app.ai_api.access import (
    AuthenticationFailed,
    ModelNotAllowed,
    Principal,
    ServiceBlocked,
    authenticate,
    resolve_model,
)
from app.ai_api.anthropic_provider import (
    AnthropicNotConfigured,
    AnthropicRateLimited,
    AnthropicRejected,
    AnthropicReply,
    AnthropicResultUnknown,
    AnthropicTimeout,
    AnthropicUnavailable,
    send_message,
)
from app.ai_api.anthropic_request import (
    AnthropicRequestError,
    parse_request,
    serialize_request,
    validate_query,
    validate_request_headers,
)
from app.ai_api.billing_model import reported_model
from app.ai_api.client_rules import new_ulid, usage_payload
from app.ai_api.held import HeldUsage
from app.ai_api.large_requests import LargeRequestsBusy, LargeRequestSlots
from app.ai_api.outbox import persist_usage
from app.ai_api.routes import AiRuntime, _read_limits

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ai"])

PATH: Final = "/anthropic/v1/messages"
REQUEST_ID_HEADER: Final = "X-Acuven-Request-Id"
RETRY_HEADER: Final = "x-should-retry"
RETRY_AFTER_HEADER: Final = "retry-after"
SDK_RETRY_COUNT_HEADER: Final = "x-stainless-retry-count"
# 剩余给供应商的时间不足它时不发请求，返回 AI_BUSY（登记时定）。模块常量，测试可替换。
MIN_PROVIDER_SECONDS = 5.0

RESULT_UNKNOWN_LOG: Final = "AI provider result unknown"
RESPONSE_AUDIT_LOG: Final = "AI provider response audit failed"
BUSY_LOG: Final = "AI standard interface busy"
PROVIDER_RATE_LIMITED_LOG: Final = "AI provider rate limited"
SDK_RETRY_LOG: Final = "AI standard request retried by SDK"
UNEXPECTED_LOG: Final = "AI standard request failed unexpectedly"
# 取消发生在供应商调用途中时「结果不明」日志里的代号。
CANCELLED: Final = "CANCELLED"

_CONTENT_LENGTH_PATTERN: Final = re.compile(r"[0-9]{1,12}")
_RETRY_COUNT_PATTERN: Final = re.compile(r"[0-9]{1,6}")
_PERSISTED: Final = frozenset({"written", "written_after_error"})

# code → (状态, 是否重试, 固定文案)，与 §2.3 的表一致。
_ERRORS: Final[dict[str, tuple[int, bool, str]]] = {
    "AI_AUTH_FAILED": (401, False, "AI authentication failed."),
    "AI_SERVICE_BLOCKED": (403, False, "AI service is blocked."),
    "MODEL_NOT_ALLOWED": (400, False, "Model is not allowed."),
    "VALIDATION_ERROR": (400, False, "Invalid request."),
    "LENGTH_REQUIRED": (411, False, "Content-Length is required."),
    "PAYLOAD_TOO_LARGE": (413, False, "Request body is too large."),
    "AI_BUSY": (503, True, "AI service is busy."),
    "AI_PROVIDER_RATE_LIMITED": (429, True, "AI provider rate limited the request."),
    "AI_PROVIDER_UNAVAILABLE": (502, True, "AI provider is unavailable."),
    "AI_PROVIDER_RESULT_UNKNOWN": (502, False, "AI provider result is unknown."),
    "AI_PROVIDER_TIMEOUT": (504, False, "AI provider did not answer in time."),
    "PROVIDER_REJECTED_REQUEST": (400, False, "Provider rejected request."),
    "AI_PROVIDER_NOT_CONFIGURED": (503, False, "AI provider is not configured."),
    "AI_STORE_UNAVAILABLE": (503, True, "AI storage is unavailable."),
    "AI_USAGE_NOT_PERSISTED": (503, False, "AI usage was not persisted."),
    "INTERNAL_ERROR": (500, False, "An internal error occurred."),
}
_ERROR_TYPES: Final = {
    400: "invalid_request_error",
    411: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    413: "request_too_large",
    429: "rate_limit_error",
    504: "timeout_error",
}

# 调用方断开只取消外层；这里持有在途任务，供应商调用与落库照常做完。
_in_flight: set[asyncio.Task[Response]] = set()


class _Failure(Exception):
    """A §2.3 error; the message is fixed text plus, at most, a field path or error type."""

    def __init__(
        self, code: str, message: str | None = None, headers: dict[str, str] | None = None
    ) -> None:
        status, retry, default = _ERRORS[code]
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry = retry
        self.message = message or default
        self.headers = headers or {}

    @property
    def error_type(self) -> str:
        if self.code == "AI_BUSY":
            return "overloaded_error"
        return _ERROR_TYPES.get(self.status, "api_error")


def _invalid(path: str) -> _Failure:
    return _Failure("VALIDATION_ERROR", f"Invalid request field: {path}.")


@dataclass
class _Context:
    """What the CRITICAL and WARNING logs carry: identifiers only, never content."""

    request_id: str
    principal: Principal
    feature: str | None = None
    model: str | None = None

    def fields(self, code: str | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "ai_request_id": self.request_id,
            "tenant_public_id": self.principal.tenant_id,
            "project_public_id": self.principal.project_id,
            "feature": self.feature,
            "model": self.model,
        }
        if code is not None:
            fields["code"] = code
        return fields


def _error_response(request_id: str, failure: _Failure) -> JSONResponse:
    headers = {
        **failure.headers,
        RETRY_HEADER: "true" if failure.retry else "false",
        REQUEST_ID_HEADER: request_id,
    }
    return JSONResponse(
        status_code=failure.status,
        content={
            "type": "error",
            "error": {
                "type": failure.error_type,
                "code": failure.code,
                "message": failure.message,
            },
            "request_id": request_id,
        },
        headers=headers,
    )


@router.post(PATH, response_model=None)
async def anthropic_messages(request: Request) -> Response:
    started = time.monotonic()
    request_id = new_ulid()
    task = asyncio.create_task(_respond(request, request_id, started))
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)
    # 调用方断开时外层被取消，shield 让在途的供应商调用做完并照常计量（§2.0、§4）。
    # 进程停机时任务本身被取消，取消照常抛出。
    return await asyncio.shield(task)


async def _respond(request: Request, request_id: str, started: float) -> Response:
    try:
        body = await _handle(request, request_id, started)
    except _Failure as failure:
        return _error_response(request_id, failure)
    except Exception as error:
        # 只记类型：异常消息与栈帧里的局部变量可能带内容。
        logger.error(
            UNEXPECTED_LOG,
            extra={"ai_request_id": request_id, "error_type": type(error).__name__},
        )
        return _error_response(request_id, _Failure("INTERNAL_ERROR"))
    return Response(
        content=body,
        status_code=200,
        media_type="application/json",
        headers={REQUEST_ID_HEADER: request_id},
    )


def _runtime(request: Request) -> AiRuntime:
    runtime = getattr(request.app.state, "ai_runtime", None)
    if runtime is None:
        raise _Failure("AI_STORE_UNAVAILABLE")
    return runtime


def _large_requests(runtime: AiRuntime, settings: Any) -> LargeRequestSlots:
    # 正常由 app/main.py 随 AiRuntime 一起建；没建的运行时在这里补一份，之后一直用它。
    if runtime.large_requests is None:
        runtime.large_requests = LargeRequestSlots(
            threshold_bytes=settings.ai_standard_large_request_bytes,
            slots=settings.ai_standard_large_request_slots,
            wait_seconds=settings.ai_standard_large_request_wait_seconds,
        )
    return runtime.large_requests


async def _authenticate(runtime: AiRuntime, headers: Headers, limit: float) -> Principal:
    keys = headers.getlist("x-api-key")
    clients = headers.getlist("x-acuven-client-id")
    # 归属只由一把密钥决定：重复的头不挑其中一个。
    if len(keys) != 1 or len(clients) != 1:
        raise _Failure("AI_AUTH_FAILED")
    try:
        async with asyncio.timeout(limit):
            return await runtime.executor.run(
                authenticate, runtime.session_factory, client_id=clients[0], token=keys[0]
            )
    except AuthenticationFailed:
        raise _Failure("AI_AUTH_FAILED") from None
    except ServiceBlocked:
        raise _Failure("AI_SERVICE_BLOCKED") from None
    except Exception:
        raise _Failure("AI_STORE_UNAVAILABLE") from None


async def _resolve(runtime: AiRuntime, model: str, limit: float) -> str:
    try:
        async with asyncio.timeout(limit):
            return await runtime.executor.run(resolve_model, runtime.session_factory, model)
    except ModelNotAllowed:
        raise _Failure("MODEL_NOT_ALLOWED") from None
    except Exception:
        raise _Failure("AI_STORE_UNAVAILABLE") from None


def _log_sdk_retry(headers: Headers, context: _Context) -> None:
    value = headers.get(SDK_RETRY_COUNT_HEADER)
    if value is not None and _RETRY_COUNT_PATTERN.fullmatch(value) is not None:
        logger.info(SDK_RETRY_LOG, extra={**context.fields(), "retry_count": int(value)})


def _content_length(headers: Headers, maximum: int) -> int:
    values = headers.getlist("content-length")
    if not values:
        raise _Failure("LENGTH_REQUIRED")
    if len(set(values)) != 1 or _CONTENT_LENGTH_PATTERN.fullmatch(values[0]) is None:
        raise _invalid("content-length")
    length = int(values[0])
    if length > maximum:
        raise _Failure("PAYLOAD_TOO_LARGE")
    return length


def _busy(context: _Context) -> _Failure:
    logger.warning(BUSY_LOG, extra=context.fields("AI_BUSY"))
    return _Failure("AI_BUSY")


async def _read_body(request: Request, length: int, seconds: float, context: _Context) -> bytes:
    """Exactly the declared bytes within ``seconds``; reaching the limit has cost nothing yet."""
    if seconds <= 0:
        raise _busy(context)
    chunks: list[bytes] = []
    received = 0
    try:
        async with asyncio.timeout(seconds):
            async for chunk in request.stream():
                received += len(chunk)
                if received > length:
                    raise _invalid("body")
                chunks.append(chunk)
    except TimeoutError:
        raise _busy(context) from None
    except ClientDisconnect:
        raise _invalid("body") from None
    if received != length:
        raise _invalid("body")
    return b"".join(chunks)


async def _parse(body: bytes, max_tokens: int) -> Any:
    try:
        return await asyncio.to_thread(parse_request, body, max_tokens)
    except AnthropicRequestError as error:
        raise _invalid(error.path) from None


def _critical(message: str, context: _Context, code: str) -> None:
    logger.critical(message, extra=context.fields(code))


async def _send(payload: bytes, key: str, seconds: float, context: _Context) -> AnthropicReply:
    try:
        return await send_message(payload, key, seconds)
    except asyncio.CancelledError:
        # 停机等原因取消在途调用：对方可能已计费，拿不到用量。
        _critical(RESULT_UNKNOWN_LOG, context, CANCELLED)
        raise
    except AnthropicRateLimited as error:
        logger.warning(PROVIDER_RATE_LIMITED_LOG, extra=context.fields("AI_PROVIDER_RATE_LIMITED"))
        headers = {} if error.retry_after is None else {RETRY_AFTER_HEADER: str(error.retry_after)}
        raise _Failure("AI_PROVIDER_RATE_LIMITED", headers=headers) from None
    except AnthropicUnavailable:
        raise _Failure("AI_PROVIDER_UNAVAILABLE") from None
    except AnthropicResultUnknown:
        _critical(RESULT_UNKNOWN_LOG, context, "AI_PROVIDER_RESULT_UNKNOWN")
        raise _Failure("AI_PROVIDER_RESULT_UNKNOWN") from None
    except AnthropicTimeout:
        _critical(RESULT_UNKNOWN_LOG, context, "AI_PROVIDER_TIMEOUT")
        raise _Failure("AI_PROVIDER_TIMEOUT") from None
    except AnthropicRejected as error:
        raise _Failure(
            "PROVIDER_REJECTED_REQUEST", f"Provider rejected request: {error.error_type}."
        ) from None
    except AnthropicNotConfigured:
        raise _Failure("AI_PROVIDER_NOT_CONFIGURED") from None


async def _handle(request: Request, request_id: str, started: float) -> bytes:
    settings = request.app.state.settings
    runtime = _runtime(request)
    auth_limit, write_limit = _read_limits(settings)
    # 供应商必须在这一刻之前答完，后面固定留给写库（§2.6）。
    provider_until = started + settings.ai_request_deadline_seconds - write_limit

    principal = await _authenticate(runtime, request.headers, auth_limit)
    context = _Context(request_id, principal)
    _log_sdk_retry(request.headers, context)
    try:
        validate_query(request.query_params.multi_items())
        headers = validate_request_headers(request.headers.items())
    except AnthropicRequestError as error:
        raise _invalid(error.path) from None
    context.feature = headers.feature
    length = _content_length(request.headers, settings.ai_standard_max_request_bytes)

    try:
        async with _large_requests(runtime, settings).hold(length):
            body = await _read_body(
                request,
                length,
                provider_until - MIN_PROVIDER_SECONDS - time.monotonic(),
                context,
            )
            parsed = await _parse(body, settings.ai_standard_max_output_tokens)
            del body
            model_code = await _resolve(runtime, parsed.model, auth_limit)
            context.model = model_code
            key = runtime.key()
            if key is None:
                raise _Failure("AI_PROVIDER_NOT_CONFIGURED")
            payload = await asyncio.to_thread(serialize_request, parsed, model_code)
            del parsed
            remaining = min(settings.ai_provider_timeout_seconds, provider_until - time.monotonic())
            if remaining < MIN_PROVIDER_SECONDS:
                raise _busy(context)
            reply = await _send(payload, key, remaining, context)
            del payload
    except LargeRequestsBusy:
        raise _busy(context) from None

    for anomaly in reply.anomalies:
        _critical(RESPONSE_AUDIT_LOG, context, anomaly)
    usage = {
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
        "cache_creation_input_tokens": reply.cache_creation_input_tokens,
        "cache_read_input_tokens": reply.cache_read_input_tokens,
    }
    usage_event = usage_payload(
        tenant_id=principal.tenant_id,
        project_id=principal.project_id,
        feature=headers.feature,
        request_id=request_id,
        model=reported_model(model_code, reply.model, **usage),
        conversation_id=headers.conversation_id,
        **usage,
    )
    held = HeldUsage(
        usage_event,
        principal.internal_tenant_id,
        principal.internal_project_id,
        request_id,
        "unknown",
    )
    # 落库期间的取消由 persist_usage 记录并继续抛出。
    outcome = await persist_usage(
        runtime.executor,
        runtime.session_factory,
        runtime.held_buffer,
        held,
        timeout_seconds=write_limit,
    )
    if outcome not in _PERSISTED:
        raise _Failure("AI_USAGE_NOT_PERSISTED")
    return reply.body
