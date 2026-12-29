"""What every standard-interface route does the same way (设计闸门 #911 v7 §2.0–§2.6, #927 v3 §2).

处理顺序只写在这里：收到请求头即开始计总时限并生成 request_id → 鉴权与状态 →
路由自己的查询参数与请求头 → `Content-Length`（缺 411、超上限 413）→ 大请求名额 →
读正文 → 路由的校验 → 解析模型 → Hub 的密钥 → 线程里输出字节 → 调供应商 →
释放名额 → 落库 → 返回。鉴权失败、411、413、名额已满时都没有读过请求体。

供应商不同的部分由路由以 `Route` 传入（`anthropic_routes`、`openai_routes`）。
错误正文的形状由路由拼，每个错误都显式带 `x-should-retry`；成功与错误都带
`X-Acuven-Request-Id`。日志记在路由自己的 logger 上，只含标识，不含请求或应答内容。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

from app.ai_api.access import AuthenticationFailed, ModelNotAllowed, Principal, ServiceBlocked
from app.ai_api.client_rules import new_ulid
from app.ai_api.held import HeldUsage
from app.ai_api.large_requests import LargeRequestsBusy, LargeRequestSlots
from app.ai_api.routes import AiRuntime, _read_limits

REQUEST_ID_HEADER: Final = "X-Acuven-Request-Id"
RETRY_HEADER: Final = "x-should-retry"
SDK_RETRY_COUNT_HEADER: Final = "x-stainless-retry-count"

RESULT_UNKNOWN_LOG: Final = "AI provider result unknown"
BUSY_LOG: Final = "AI standard interface busy"
UNEXPECTED_LOG: Final = "AI standard request failed unexpectedly"
SDK_RETRY_LOG: Final = "AI standard request retried by SDK"
# 取消发生在供应商调用途中时「结果不明」日志里的代号。
CANCELLED: Final = "CANCELLED"

_CONTENT_LENGTH_PATTERN: Final = re.compile(r"[0-9]{1,12}")
_RETRY_COUNT_PATTERN: Final = re.compile(r"[0-9]{1,6}")
_PERSISTED: Final = frozenset({"written", "written_after_error"})

# code → (状态, 是否重试, 固定文案)，与 AI-STANDARD-INTERFACE.md §2.3 的表一致。
ERRORS: Final[dict[str, tuple[int, bool, str]]] = {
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
    # 设计闸门 #927 v3 §2.6 新增的两行，只有转写地址会用到。
    "AUDIO_NOT_READABLE": (400, False, "Audio is not readable."),
    "AUDIO_TOO_LONG": (400, False, "Audio is too long."),
}


class Failure(Exception):
    """A §2.3 error; the message is fixed text plus, at most, a field path or error type.

    ``param`` is a field name from the route's own allowlist or None; routes that have no
    such field in their error body ignore it.
    """

    def __init__(
        self,
        code: str,
        message: str | None = None,
        headers: dict[str, str] | None = None,
        *,
        param: str | None = None,
    ) -> None:
        status, retry, default = ERRORS[code]
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry = retry
        self.message = message or default
        self.headers = headers or {}
        self.param = param


def invalid(path: str) -> Failure:
    return Failure("VALIDATION_ERROR", f"Invalid request field: {path}.")


@dataclass
class Context:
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


@dataclass(frozen=True)
class Route:
    """What one route supplies. It builds this per request, so its module names are read then."""

    logger: logging.Logger
    # 调用方断开只取消外层；这里持有在途任务，供应商调用与落库照常做完。
    in_flight: set[asyncio.Task[Response]]
    # 项目 AI 密钥所在的请求头。
    key_header: str
    max_request_bytes: Callable[[Any], int]
    # 剩余给供应商的时间不足它时不发请求，返回 AI_BUSY。
    min_provider_seconds: float
    error_response: Callable[[str, Failure], Response]
    authenticate: Callable[..., Principal]
    # 查询参数与请求头；返回值带 `feature`，原样交给 `parse` 与 `usage`。
    check_request: Callable[[Request, Context], Any]
    # (正文, settings, `check_request` 的返回值) → 校验过的请求，带 `model`。
    parse: Callable[[bytes, Any, Any], Awaitable[Any]]
    resolve_model: Callable[..., str]
    key: Callable[[AiRuntime], str | None]
    # 在线程里执行；结果原样交给 `send`。
    serialize: Callable[[Any, str], Any]
    # 应答带 `body`，是返回给调用方的原始字节。
    send: Callable[[Any, str, float, Context], Awaitable[Any]]
    # (应答, `check_request` 的返回值, 模型代码, context) → 用量载荷。
    usage: Callable[[Any, Any, str, Context], dict[str, Any]]
    persist_usage: Callable[..., Awaitable[str]]
    # 密钥头的值必须以它开头，去掉它才是密钥（如 `Bearer `）。
    key_prefix: str = ""
    # Hub 自己的供应商密钥没配时记一条 CRITICAL；None 不记。
    key_missing_log: str | None = None


def error_response(request_id: str, failure: Failure, content: Any) -> JSONResponse:
    headers = {
        **failure.headers,
        RETRY_HEADER: "true" if failure.retry else "false",
        REQUEST_ID_HEADER: request_id,
    }
    return JSONResponse(status_code=failure.status, content=content, headers=headers)


async def serve(request: Request, route: Route) -> Response:
    started = time.monotonic()
    request_id = new_ulid()
    task = asyncio.create_task(_respond(request, route, request_id, started))
    route.in_flight.add(task)
    task.add_done_callback(route.in_flight.discard)
    # 调用方断开时外层被取消，shield 让在途的供应商调用做完并照常计量（§2.0、§4）。
    # 进程停机时任务本身被取消，取消照常抛出。
    return await asyncio.shield(task)


async def _respond(request: Request, route: Route, request_id: str, started: float) -> Response:
    try:
        body = await _handle(request, route, request_id, started)
    except Failure as failure:
        return route.error_response(request_id, failure)
    except Exception as error:
        # 只记类型：异常消息与栈帧里的局部变量可能带内容。
        route.logger.error(
            UNEXPECTED_LOG,
            extra={"ai_request_id": request_id, "error_type": type(error).__name__},
        )
        return route.error_response(request_id, Failure("INTERNAL_ERROR"))
    return Response(
        content=body,
        status_code=200,
        media_type="application/json",
        headers={REQUEST_ID_HEADER: request_id},
    )


def _runtime(request: Request) -> AiRuntime:
    runtime = getattr(request.app.state, "ai_runtime", None)
    if runtime is None:
        raise Failure("AI_STORE_UNAVAILABLE")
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


async def _authenticate(
    route: Route, runtime: AiRuntime, headers: Headers, limit: float
) -> Principal:
    keys = headers.getlist(route.key_header)
    clients = headers.getlist("x-acuven-client-id")
    # 归属只由一把密钥决定：重复的头不挑其中一个。
    if len(keys) != 1 or len(clients) != 1 or not keys[0].startswith(route.key_prefix):
        raise Failure("AI_AUTH_FAILED")
    token = keys[0].removeprefix(route.key_prefix)
    try:
        async with asyncio.timeout(limit):
            return await runtime.executor.run(
                route.authenticate, runtime.session_factory, client_id=clients[0], token=token
            )
    except AuthenticationFailed:
        raise Failure("AI_AUTH_FAILED") from None
    except ServiceBlocked:
        raise Failure("AI_SERVICE_BLOCKED") from None
    except Exception:
        raise Failure("AI_STORE_UNAVAILABLE") from None


async def _resolve(route: Route, runtime: AiRuntime, model: str, limit: float) -> str:
    try:
        async with asyncio.timeout(limit):
            return await runtime.executor.run(route.resolve_model, runtime.session_factory, model)
    except ModelNotAllowed:
        raise Failure("MODEL_NOT_ALLOWED") from None
    except Exception:
        raise Failure("AI_STORE_UNAVAILABLE") from None


def content_length(headers: Headers, maximum: int) -> int:
    values = headers.getlist("content-length")
    if not values:
        raise Failure("LENGTH_REQUIRED")
    if len(set(values)) != 1 or _CONTENT_LENGTH_PATTERN.fullmatch(values[0]) is None:
        raise invalid("content-length")
    length = int(values[0])
    if length > maximum:
        raise Failure("PAYLOAD_TOO_LARGE")
    return length


def log_sdk_retry(logger: logging.Logger, headers: Headers, context: Context) -> None:
    """The SDK's own retry count, when it is a non-negative integer (§2.0「等待与重试」)."""
    value = headers.get(SDK_RETRY_COUNT_HEADER)
    if value is not None and _RETRY_COUNT_PATTERN.fullmatch(value) is not None:
        logger.info(SDK_RETRY_LOG, extra={**context.fields(), "retry_count": int(value)})


def _busy(route: Route, context: Context) -> Failure:
    route.logger.warning(BUSY_LOG, extra=context.fields("AI_BUSY"))
    return Failure("AI_BUSY")


async def _read_body(
    request: Request, length: int, seconds: float, route: Route, context: Context
) -> bytes:
    """Exactly the declared bytes within ``seconds``; reaching the limit has cost nothing yet."""
    if seconds <= 0:
        raise _busy(route, context)
    chunks: list[bytes] = []
    received = 0
    try:
        async with asyncio.timeout(seconds):
            async for chunk in request.stream():
                received += len(chunk)
                if received > length:
                    raise invalid("body")
                chunks.append(chunk)
    except TimeoutError:
        raise _busy(route, context) from None
    except ClientDisconnect:
        raise invalid("body") from None
    if received != length:
        raise invalid("body")
    return b"".join(chunks)


async def _send(route: Route, payload: bytes, key: str, seconds: float, context: Context) -> Any:
    try:
        return await route.send(payload, key, seconds, context)
    except asyncio.CancelledError:
        # 停机等原因取消在途调用：对方可能已计费，拿不到用量。
        route.logger.critical(RESULT_UNKNOWN_LOG, extra=context.fields(CANCELLED))
        raise


async def _handle(request: Request, route: Route, request_id: str, started: float) -> bytes:
    settings = request.app.state.settings
    runtime = _runtime(request)
    auth_limit, write_limit = _read_limits(settings)
    # 供应商必须在这一刻之前答完，后面固定留给写库（§2.6）。
    provider_until = started + settings.ai_request_deadline_seconds - write_limit

    principal = await _authenticate(route, runtime, request.headers, auth_limit)
    context = Context(request_id, principal)
    headers = route.check_request(request, context)
    context.feature = headers.feature
    length = content_length(request.headers, route.max_request_bytes(settings))

    try:
        async with _large_requests(runtime, settings).hold(length):
            body = await _read_body(
                request,
                length,
                provider_until - route.min_provider_seconds - time.monotonic(),
                route,
                context,
            )
            parsed = await route.parse(body, settings, headers)
            del body
            model_code = await _resolve(route, runtime, parsed.model, auth_limit)
            context.model = model_code
            key = route.key(runtime)
            if key is None:
                if route.key_missing_log is not None:
                    route.logger.critical(
                        route.key_missing_log, extra=context.fields("AI_PROVIDER_NOT_CONFIGURED")
                    )
                raise Failure("AI_PROVIDER_NOT_CONFIGURED")
            payload = await asyncio.to_thread(route.serialize, parsed, model_code)
            del parsed
            remaining = min(settings.ai_provider_timeout_seconds, provider_until - time.monotonic())
            if remaining < route.min_provider_seconds:
                raise _busy(route, context)
            reply = await _send(route, payload, key, remaining, context)
            del payload
    except LargeRequestsBusy:
        raise _busy(route, context) from None

    held = HeldUsage(
        route.usage(reply, headers, model_code, context),
        principal.internal_tenant_id,
        principal.internal_project_id,
        request_id,
        "unknown",
    )
    # 落库期间的取消由 persist_usage 记录并继续抛出。
    outcome = await route.persist_usage(
        runtime.executor,
        runtime.session_factory,
        runtime.held_buffer,
        held,
        timeout_seconds=write_limit,
    )
    if outcome not in _PERSISTED:
        raise Failure("AI_USAGE_NOT_PERSISTED")
    return reply.body
