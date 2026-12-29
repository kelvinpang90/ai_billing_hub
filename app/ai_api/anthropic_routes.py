"""The standard interface: `POST /anthropic/v1/messages` (设计闸门 #911 v7 §2.1–§2.6).

处理顺序与各供应商共用的规则在 `standard_route`；这里只有 Anthropic 不同的部分：
密钥在 `X-Api-Key`，查询参数与请求头、正文的校验与输出字节，调 Anthropic，
应答核对与按 token 的用量，以及 §2.3 的错误正文形状。

成功时正文是供应商应答的原始字节。日志、数据库、错误正文都不含请求或应答内容。
其他接口的错误信封不受影响。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.datastructures import Headers

from app.ai_api import standard_route
from app.ai_api.access import authenticate, resolve_model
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
    RequestHeaders,
    parse_request,
    serialize_request,
    validate_query,
    validate_request_headers,
)
from app.ai_api.billing_model import reported_model
from app.ai_api.client_rules import usage_payload
from app.ai_api.outbox import persist_usage
from app.ai_api.routes import AiRuntime
from app.ai_api.standard_route import RESULT_UNKNOWN_LOG, Route, error_response, serve
from app.ai_api.standard_route import Context as _Context
from app.ai_api.standard_route import Failure as _Failure
from app.ai_api.standard_route import invalid as _invalid

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ai"])

PATH: Final = "/anthropic/v1/messages"
# 边缘 nginx 自己产生的错误与这里的头、文案一致，边缘用例按这些名字核对。
REQUEST_ID_HEADER: Final = standard_route.REQUEST_ID_HEADER
_ERRORS: Final = standard_route.ERRORS
BUSY_LOG: Final = standard_route.BUSY_LOG
CANCELLED: Final = standard_route.CANCELLED
RETRY_AFTER_HEADER: Final = "retry-after"
SDK_RETRY_COUNT_HEADER: Final = "x-stainless-retry-count"
# 剩余给供应商的时间不足它时不发请求，返回 AI_BUSY（登记时定）。模块常量，测试可替换。
MIN_PROVIDER_SECONDS = 5.0

RESPONSE_AUDIT_LOG: Final = "AI provider response audit failed"
PROVIDER_RATE_LIMITED_LOG: Final = "AI provider rate limited"
SDK_RETRY_LOG: Final = "AI standard request retried by SDK"

_RETRY_COUNT_PATTERN: Final = re.compile(r"[0-9]{1,6}")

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


def _error_type(failure: _Failure) -> str:
    if failure.code == "AI_BUSY":
        return "overloaded_error"
    return _ERROR_TYPES.get(failure.status, "api_error")


def _error_response(request_id: str, failure: _Failure) -> JSONResponse:
    return error_response(
        request_id,
        failure,
        {
            "type": "error",
            "error": {
                "type": _error_type(failure),
                "code": failure.code,
                "message": failure.message,
            },
            "request_id": request_id,
        },
    )


@router.post(PATH, response_model=None)
async def anthropic_messages(request: Request) -> Response:
    return await serve(request, _route())


def _route() -> Route:
    # 每次请求现取本模块的名字，替换它们的用例照常生效。
    return Route(
        logger=logger,
        in_flight=_in_flight,
        key_header="x-api-key",
        max_request_bytes=_max_request_bytes,
        min_provider_seconds=MIN_PROVIDER_SECONDS,
        error_response=_error_response,
        authenticate=authenticate,
        check_request=_check_request,
        parse=_parse,
        resolve_model=resolve_model,
        key=_hub_key,
        serialize=serialize_request,
        send=_send,
        usage=_usage,
        persist_usage=persist_usage,
    )


def _max_request_bytes(settings: Any) -> int:
    return settings.ai_standard_max_request_bytes


def _hub_key(runtime: AiRuntime) -> str | None:
    return runtime.key()


def _log_sdk_retry(headers: Headers, context: _Context) -> None:
    value = headers.get(SDK_RETRY_COUNT_HEADER)
    if value is not None and _RETRY_COUNT_PATTERN.fullmatch(value) is not None:
        logger.info(SDK_RETRY_LOG, extra={**context.fields(), "retry_count": int(value)})


def _check_request(request: Request, context: _Context) -> RequestHeaders:
    _log_sdk_retry(request.headers, context)
    try:
        validate_query(request.query_params.multi_items())
        return validate_request_headers(request.headers.items())
    except AnthropicRequestError as error:
        raise _invalid(error.path) from None


async def _parse(body: bytes, settings: Any) -> Any:
    try:
        return await asyncio.to_thread(parse_request, body, settings.ai_standard_max_output_tokens)
    except AnthropicRequestError as error:
        raise _invalid(error.path) from None


def _critical(message: str, context: _Context, code: str) -> None:
    logger.critical(message, extra=context.fields(code))


async def _send(payload: bytes, key: str, seconds: float, context: _Context) -> AnthropicReply:
    try:
        return await send_message(payload, key, seconds)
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


def _usage(
    reply: AnthropicReply, headers: RequestHeaders, model_code: str, context: _Context
) -> dict[str, Any]:
    for anomaly in reply.anomalies:
        _critical(RESPONSE_AUDIT_LOG, context, anomaly)
    principal = context.principal
    usage = {
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
        "cache_creation_input_tokens": reply.cache_creation_input_tokens,
        "cache_read_input_tokens": reply.cache_read_input_tokens,
    }
    return usage_payload(
        tenant_id=principal.tenant_id,
        project_id=principal.project_id,
        feature=headers.feature,
        request_id=context.request_id,
        model=reported_model(model_code, reply.model, **usage),
        conversation_id=headers.conversation_id,
        **usage,
    )
