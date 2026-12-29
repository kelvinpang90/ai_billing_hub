"""Speech to text: `POST /openai/v1/audio/transcriptions` (设计闸门 #927 v3 §2.1–§2.7).

处理顺序、时限预算、大请求名额、落库、取消与断开都在 `standard_route`，与 Anthropic 地址
相同。这里只有转写不同的部分：密钥在 `Authorization: Bearer`，不许带查询参数，在内存里
拆表单并量秒数（`audio_request`），只许目录里 `openai` 名下解析为固定名单里的模型，
调 OpenAI（`openai_provider`），按秒的用量与核对告警，以及 §2.6 的错误正文形状。

成功时正文是 OpenAI 应答的原始字节。日志、数据库、错误正文都不含音频、文字、prompt
或文件名；错误的 `param` 只写表单允许清单里的字段名，否则为 null。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session, sessionmaker

from app.ai_api import standard_route
from app.ai_api.access import ModelNotAllowed, authenticate, resolve_model
from app.ai_api.audio_request import (
    FILE_FIELD,
    LANGUAGES_FIELD,
    MODEL_FIELD,
    PROMPT_FIELD,
    RESPONSE_FORMAT_FIELD,
    VALIDATION_ERROR,
    AudioRequest,
    AudioRequestError,
    parse_audio_request,
)
from app.ai_api.client_rules import (
    AUDIO_PROVIDER,
    AUDIO_SECONDS_MISMATCH,
    AUDIO_SECONDS_UNUSABLE,
    CONVERSATION_ID_PATTERN,
    audio_quantity,
    audio_usage_payload,
)
from app.ai_api.messages import FEATURE_PATTERN, MAX_FEATURE_LENGTH
from app.ai_api.openai_provider import (
    OpenAINotConfigured,
    OpenAIQuotaExhausted,
    OpenAIRateLimited,
    OpenAIRejected,
    OpenAIResultUnknown,
    OpenAITimeout,
    OpenAIUnavailable,
    transcribe,
)
from app.ai_api.outbox import persist_usage
from app.ai_api.routes import AiRuntime
from app.ai_api.standard_route import (
    RESULT_UNKNOWN_LOG,
    Context,
    Failure,
    Route,
    error_response,
    invalid,
    log_sdk_retry,
    serve,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ai"])

PATH: Final = "/openai/v1/audio/transcriptions"
REQUEST_ID_HEADER: Final = standard_route.REQUEST_ID_HEADER
BUSY_LOG: Final = standard_route.BUSY_LOG
CANCELLED: Final = standard_route.CANCELLED
SDK_RETRY_LOG: Final = standard_route.SDK_RETRY_LOG
RETRY_AFTER_HEADER: Final = "retry-after"
KEY_PREFIX: Final = "Bearer "
# 剩余给供应商的时间不足它时不发请求，返回 AI_BUSY。模块常量，测试可替换。
MIN_PROVIDER_SECONDS = 5.0
# 首版只接这一个模型（§1「三件要紧的事」）：目录里 `openai` 名下解析出别的代码一律拒绝，
# 包括 OpenAI 的文字模型。
TRANSCRIPTION_MODELS: Final = frozenset({"gpt-transcribe"})

PROVIDER_RATE_LIMITED_LOG: Final = "AI provider rate limited"
QUOTA_EXHAUSTED_LOG: Final = "AI provider quota exhausted"
KEY_UNUSABLE_LOG: Final = "AI provider key missing or refused"
SECONDS_UNUSABLE_LOG: Final = "AI transcription seconds unusable"
SECONDS_MISMATCH_LOG: Final = "AI transcription seconds mismatch"
# 告警代号 → 日志文案（§2.4）。
_SECONDS_LOGS: Final = {
    AUDIO_SECONDS_UNUSABLE: SECONDS_UNUSABLE_LOG,
    AUDIO_SECONDS_MISMATCH: SECONDS_MISMATCH_LOG,
}

FEATURE_HEADER: Final = "x-acuven-feature"
CONVERSATION_HEADER: Final = "x-acuven-conversation-id"
_HEADERS: Final = frozenset({FEATURE_HEADER, CONVERSATION_HEADER})
# 错误正文里 `param` 只许是这些名字（§2.2）。
PARAMS: Final = frozenset(
    {FILE_FIELD, MODEL_FIELD, LANGUAGES_FIELD, PROMPT_FIELD, RESPONSE_FORMAT_FIELD}
)

_ERROR_TYPES: Final = {
    400: "invalid_request_error",
    411: "invalid_request_error",
    413: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
}

# 调用方断开只取消外层；这里持有在途任务，供应商调用与落库照常做完。
_in_flight: set[asyncio.Task[Response]] = set()


@dataclass(frozen=True)
class TranscriptionHeaders:
    feature: str
    conversation_id: str | None
    # 恰好一个 Content-Type 时是它，否则 None（由拆表单拒绝）。
    content_type: str | None


@dataclass(frozen=True)
class _Transcribed:
    body: bytes = field(repr=False)
    # OpenAI 应答里的秒数（可能不可用）与 Hub 粗量的秒数（§2.4）。
    seconds: Decimal | None
    measured_seconds: Decimal


def _error_response(request_id: str, failure: Failure) -> JSONResponse:
    return error_response(
        request_id,
        failure,
        {
            "error": {
                "message": failure.message,
                "type": _ERROR_TYPES.get(failure.status, "server_error"),
                "param": failure.param if failure.param in PARAMS else None,
                "code": failure.code,
            }
        },
    )


@router.post(PATH, response_model=None)
async def openai_transcriptions(request: Request) -> Response:
    return await serve(request, _route())


def _route() -> Route:
    # 每次请求现取本模块的名字，替换它们的用例照常生效。
    return Route(
        logger=logger,
        in_flight=_in_flight,
        key_header="authorization",
        key_prefix=KEY_PREFIX,
        max_request_bytes=_max_request_bytes,
        min_provider_seconds=MIN_PROVIDER_SECONDS,
        error_response=_error_response,
        authenticate=authenticate,
        check_request=_check_request,
        parse=_parse,
        resolve_model=_resolve_model,
        key=_hub_key,
        key_missing_log=KEY_UNUSABLE_LOG,
        serialize=_serialize,
        send=_send,
        usage=_usage,
        persist_usage=persist_usage,
    )


def _max_request_bytes(settings: Any) -> int:
    return settings.ai_transcription_max_request_bytes


def _hub_key(runtime: AiRuntime) -> str | None:
    return runtime.openai_key()


def _resolve_model(factory: sessionmaker[Session], model: str) -> str:
    code = resolve_model(factory, model, AUDIO_PROVIDER)
    if code not in TRANSCRIPTION_MODELS:
        raise ModelNotAllowed
    return code


def _validate_headers(request: Request) -> TranscriptionHeaders:
    values: dict[str, str] = {}
    for name, value in request.headers.items():
        key = name.lower()
        if key not in _HEADERS:
            continue
        if key in values:
            raise invalid(key)
        values[key] = value
    feature = values.get(FEATURE_HEADER)
    if (
        feature is None
        or len(feature) > MAX_FEATURE_LENGTH
        or re.fullmatch(FEATURE_PATTERN, feature) is None
    ):
        raise invalid(FEATURE_HEADER)
    conversation_id = values.get(CONVERSATION_HEADER)
    if (
        conversation_id is not None
        and re.fullmatch(CONVERSATION_ID_PATTERN, conversation_id) is None
    ):
        raise invalid(CONVERSATION_HEADER)
    content_types = request.headers.getlist("content-type")
    return TranscriptionHeaders(
        feature=feature,
        conversation_id=conversation_id,
        content_type=content_types[0] if len(content_types) == 1 else None,
    )


def _check_request(request: Request, context: Context) -> TranscriptionHeaders:
    log_sdk_retry(logger, request.headers, context)
    # 任何查询参数都不许（§2.1），连 `?x` 这样没有值的也算。
    if request.scope.get("query_string"):
        raise invalid("query")
    return _validate_headers(request)


def _rejected(error: AudioRequestError) -> Failure:
    param = error.param if error.param in PARAMS else None
    if error.code == VALIDATION_ERROR:
        message = None if param is None else f"Invalid request field: {param}."
        return Failure(VALIDATION_ERROR, message, param=param)
    return Failure(error.code, param=param)


async def _parse(body: bytes, settings: Any, headers: TranscriptionHeaders) -> AudioRequest:
    try:
        return await asyncio.to_thread(
            parse_audio_request,
            body,
            headers.content_type,
            settings.ai_transcription_max_audio_seconds,
        )
    except AudioRequestError as error:
        raise _rejected(error) from None


def _serialize(request: AudioRequest, model_code: str) -> AudioRequest:
    # 表单由适配器按校验过的字段重拼；这里只换成目录解析出的模型。
    return dataclasses.replace(request, model=model_code)


def _critical(message: str, context: Context, code: str) -> None:
    logger.critical(message, extra=context.fields(code))


async def _send(request: AudioRequest, key: str, seconds: float, context: Context) -> _Transcribed:
    try:
        reply = await transcribe(request, request.model, key, seconds)
    except OpenAIRateLimited as error:
        logger.warning(PROVIDER_RATE_LIMITED_LOG, extra=context.fields("AI_PROVIDER_RATE_LIMITED"))
        headers = {} if error.retry_after is None else {RETRY_AFTER_HEADER: str(error.retry_after)}
        raise Failure("AI_PROVIDER_RATE_LIMITED", headers=headers) from None
    except OpenAIUnavailable:
        raise Failure("AI_PROVIDER_UNAVAILABLE") from None
    except OpenAIResultUnknown:
        _critical(RESULT_UNKNOWN_LOG, context, "AI_PROVIDER_RESULT_UNKNOWN")
        raise Failure("AI_PROVIDER_RESULT_UNKNOWN") from None
    except OpenAITimeout:
        _critical(RESULT_UNKNOWN_LOG, context, "AI_PROVIDER_TIMEOUT")
        raise Failure("AI_PROVIDER_TIMEOUT") from None
    except OpenAIRejected as error:
        raise Failure(
            "PROVIDER_REJECTED_REQUEST", f"Provider rejected request: {error.error_type}."
        ) from None
    # 余额用完是密钥不可用的一种，先判断它（§2.6）：重试没用，要去充值。
    except OpenAIQuotaExhausted:
        _critical(QUOTA_EXHAUSTED_LOG, context, "AI_PROVIDER_NOT_CONFIGURED")
        raise Failure("AI_PROVIDER_NOT_CONFIGURED") from None
    except OpenAINotConfigured:
        _critical(KEY_UNUSABLE_LOG, context, "AI_PROVIDER_NOT_CONFIGURED")
        raise Failure("AI_PROVIDER_NOT_CONFIGURED") from None
    return _Transcribed(reply.body, reply.seconds, request.seconds)


def _usage(
    reply: _Transcribed, headers: TranscriptionHeaders, model_code: str, context: Context
) -> dict[str, Any]:
    quantity, warning = audio_quantity(reply.seconds, reply.measured_seconds)
    if warning is not None:
        _critical(_SECONDS_LOGS[warning], context, warning)
    principal = context.principal
    return audio_usage_payload(
        tenant_id=principal.tenant_id,
        project_id=principal.project_id,
        feature=headers.feature,
        request_id=context.request_id,
        model=model_code,
        quantity=quantity,
        conversation_id=headers.conversation_id,
    )
