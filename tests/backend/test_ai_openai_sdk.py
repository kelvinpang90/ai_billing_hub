"""The official OpenAI Python SDK against the transcription endpoint (设计闸门 #927 v3 §7).

真实的 SDK 经真实的 HTTP 打到 uvicorn 起的应用（`ai_openai_sdk_server`，定义在
ai_sdk_server.py），OpenAI 在 transport 层造假，不调用真实的 OpenAI。覆盖 §7 的
「SDK 兼容」一行：`base_url` 加项目密钥调 `audio.transcriptions.create`，应答能解析；
应用产生的每种错误用 SDK 默认的重试次数调一次，OpenAI 被调的次数与 §2.6 的表一致。
SDK 没装时用例失败，不 skip。

「OpenAI 调用次数」是模拟的 OpenAI 收到的请求数；
「Hub 收到几次」是应用收到的请求数，即 SDK 首次加重试共发了几次。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import audio_samples as samples
import httpx2
import pytest
from ai_sdk_server import OPENAI_KEY, FormPart, OpenAISdkServer
from sqlalchemy import update
from test_ai_messages_api import MODEL
from test_ai_openai_api import (
    ALIAS,
    AUDIO,
    FEATURE,
    GPT_TRANSCRIBE,
    TEXT_MODEL,
    TOKEN_FIELDS,
    openai_error,
    reply_document,
)

from app.models.tenancy import AccountStatus, Tenant

# 这些头只属于调用方与 SDK，Hub 一律不转发给 OpenAI。
CALLER_ONLY = ("x-stainless", "x-acuven", "openai-")
LANGUAGES = ["zh-cn", "ms", "en"]
PROMPT = "WhatsApp voice note from a customer; product names may be English."
OGG = samples.ogg_opus(2.0)
# §7：单个用例不超过 15 秒（可重试的三次加两次退避）。
CASE_SECONDS = 15.0


def fields(form: list[FormPart]) -> list[tuple[str, str | None, bytes]]:
    return [(part.name, part.filename, part.value) for part in form]


def assert_only_hub_headers(server: OpenAISdkServer) -> None:
    for request in server.provider.requests:
        assert request.headers["authorization"] == f"Bearer {OPENAI_KEY}"
        assert not [name for name in request.headers if name.lower().startswith(CALLER_ONLY)]


def assert_usage(server: OpenAISdkServer, *expected: tuple[str, str | None, str]) -> None:
    """Exactly one AUDIO_SECOND row per successful call: feature, conversation, quantity."""
    payloads = server.payloads()
    assert [
        (item["feature"], item.get("conversation_id"), item["quantity"]) for item in payloads
    ] == list(expected)
    for item in payloads:
        assert (item["tenant_id"], item["project_id"]) == (
            server.a.tenant_public_id,
            server.a.project_public_id,
        )
        assert (item["provider"], item["model"], item["usage_type"], item["unit"]) == (
            "openai",
            GPT_TRANSCRIBE,
            "AUDIO_SECOND",
            "SECOND",
        )
        assert not TOKEN_FIELDS & set(item)
    assert len({item["request_id"] for item in payloads}) == len(payloads)


def replying(document: dict[str, Any]) -> Callable[[httpx2.Request], httpx2.Response]:
    return lambda request: httpx2.Response(200, json=document)


# --- SDK 兼容（§7） ---


def test_bytes_with_languages_and_prompt_parse_and_write_one_row(
    ai_openai_sdk_server: OpenAISdkServer,
) -> None:
    server = ai_openai_sdk_server
    client = server.client(feature=FEATURE, conversation_id="conv-voice")

    result = client.audio.transcriptions.create(
        model=ALIAS, file=AUDIO, languages=LANGUAGES, prompt=PROMPT
    )

    assert isinstance(result, server.sdk.types.audio.Transcription)
    assert result.text == "transcript"
    assert (result.usage.type, result.usage.seconds) == ("duration", 2)
    assert server.provider.calls == 1
    [form] = server.provider.forms()
    # Hub 重拼的表单：目录解析出的代码、校验过的字段、固定的文件名（§2.2）。
    assert sorted(fields(form)) == sorted(
        [
            ("model", None, GPT_TRANSCRIBE.encode()),
            *[("languages[]", None, code.encode()) for code in LANGUAGES],
            ("prompt", None, PROMPT.encode()),
            ("response_format", None, b"json"),
            ("file", "audio.wav", AUDIO),
        ]
    )
    # 语言的先后照调用方给的。
    assert [part.value.decode() for part in form if part.name == "languages[]"] == LANGUAGES
    [hub] = server.hub_requests()
    assert hub.query == ""
    assert hub.header("authorization") == [f"Bearer {server.key_a[1]}"]
    assert_only_hub_headers(server)
    assert_usage(server, (FEATURE, "conv-voice", "2"))


def test_a_named_tuple_and_the_raw_response_carry_the_request_id(
    ai_openai_sdk_server: OpenAISdkServer,
) -> None:
    server = ai_openai_sdk_server
    server.provider.then(
        replying(reply_document(text="halo, boleh tempah?")),
        replying(reply_document(usage={"type": "duration", "seconds": 1.5})),
    )
    client = server.client(feature="industry_demo.transcribe")

    named = client.audio.transcriptions.create(
        model=GPT_TRANSCRIBE, file=("voice-note-0142.ogg", OGG, "audio/ogg")
    )
    raw = client.audio.transcriptions.with_raw_response.create(
        model=ALIAS,
        file=("voice-note-0143.ogg", OGG),
        prompt=PROMPT,
        extra_headers={"X-Acuven-Conversation-Id": "conv-raw"},
    )
    parsed = raw.parse()

    assert named.text == "halo, boleh tempah?"
    assert (named.usage.type, named.usage.seconds) == ("duration", 2)
    assert parsed.text == "transcript"
    assert (parsed.usage.type, parsed.usage.seconds) == ("duration", 1.5)
    first, second = server.provider.forms()
    # 调用方的文件名不转发；扩展名按内容认出的格式（§2.2、§2.3）。
    assert [(part.filename, part.value) for part in first if part.name == "file"] == [
        ("audio.ogg", OGG)
    ]
    assert {part.name for part in first} == {"model", "response_format", "file"}
    assert {part.name for part in second} == {"model", "prompt", "response_format", "file"}
    assert all(b"voice-note" not in request.content for request in server.provider.requests)
    assert_only_hub_headers(server)
    assert_usage(
        server,
        ("industry_demo.transcribe", None, "2"),
        ("industry_demo.transcribe", "conv-raw", "1.5"),
    )
    assert server.payloads()[1]["request_id"] == raw.headers["x-acuven-request-id"]


# --- 每种错误的调用次数（§2.6、§7） ---


async def _hang(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(30)
    return httpx2.Response(200, json=reply_document())


def _raise(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("database down")


async def _not_persisted(*args: Any, **kwargs: Any) -> str:
    return "unknown"


Arrange = Callable[[OpenAISdkServer, pytest.MonkeyPatch], dict[str, Any]]


def _wrong_key(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return {"key": (server.key_a[0], "token-wrong")}


def _blocked(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    with server.factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == server.a.tenant_id)
            .values(account_status=AccountStatus.DISABLED)
        )
    return {}


def _request(**overrides: Any) -> Arrange:
    return lambda server, monkeypatch: dict(overrides)


def _too_large(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.app.state.settings.ai_transcription_max_request_bytes = 64
    return {}


def _too_long(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.app.state.settings.ai_transcription_max_audio_seconds = 1
    return {}


def _busy(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.openai_routes.MIN_PROVIDER_SECONDS", 100.0)
    return {}


def _provider(status: int, document: Any, headers: dict[str, str] | None = None) -> Arrange:
    def arrange(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        server.provider.default = lambda request: httpx2.Response(
            status, headers=headers, json=document
        )
        return {}

    return arrange


def _provider_timeout(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.app.state.settings.ai_provider_timeout_seconds = 0.6
    server.provider.default = _hang
    return {}


def _no_hub_key(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.runtime._openai_key = None
    return {}


def _store_down(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.openai_routes.authenticate", _raise)
    return {}


def _usage_lost(server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.openai_routes.persist_usage", _not_persisted)
    return {}


@dataclass(frozen=True)
class RetryCase:
    name: str
    code: str
    status: int
    retried: bool
    reaches_provider: bool
    arrange: Arrange
    param: str | None = None


# 应用一侧的每一行（AI-STANDARD-INTERFACE.md §2.3 加 §2.6 新增的）。411 除外：SDK 总会带
# Content-Length，那一行由 test_ai_openai_api.py 覆盖（AIH-TASK-298）。
RETRY_CASES = [
    RetryCase("auth", "AI_AUTH_FAILED", 401, False, False, _wrong_key),
    RetryCase("blocked", "AI_SERVICE_BLOCKED", 403, False, False, _blocked),
    RetryCase("unknown_model", "MODEL_NOT_ALLOWED", 400, False, False, _request(model="gpt-x")),
    # 模型串用（§2.5）：Anthropic 的模型与 OpenAI 的文字模型都不许在本地址用。
    RetryCase("anthropic_model", "MODEL_NOT_ALLOWED", 400, False, False, _request(model=MODEL)),
    RetryCase("text_model", "MODEL_NOT_ALLOWED", 400, False, False, _request(model=TEXT_MODEL)),
    # 不在允许清单里的字段（§2.2）：经 extra_body 进表单，`param` 为 null。
    RetryCase(
        "unknown_field",
        "VALIDATION_ERROR",
        400,
        False,
        False,
        _request(extra_body={"temperature": "0"}),
    ),
    RetryCase(
        "verbose_json",
        "VALIDATION_ERROR",
        400,
        False,
        False,
        _request(response_format="verbose_json"),
        "response_format",
    ),
    RetryCase("too_large", "PAYLOAD_TOO_LARGE", 413, False, False, _too_large),
    RetryCase(
        "not_readable",
        "AUDIO_NOT_READABLE",
        400,
        False,
        False,
        _request(file=("voice.webm", samples.webm())),
        "file",
    ),
    RetryCase("too_long", "AUDIO_TOO_LONG", 400, False, False, _too_long, "file"),
    RetryCase("busy", "AI_BUSY", 503, True, False, _busy),
    RetryCase(
        "rate_limited",
        "AI_PROVIDER_RATE_LIMITED",
        429,
        True,
        True,
        # retry-after 为 1：SDK 照它等，用例不必等默认的退避。
        _provider(429, openai_error("requests", "rate_limit_exceeded"), {"retry-after": "1"}),
    ),
    RetryCase(
        "quota_exhausted",
        "AI_PROVIDER_NOT_CONFIGURED",
        503,
        False,
        True,
        # 2026-12-27 实测的余额用完：看 type，不看 code（§2.6）。
        _provider(429, openai_error("insufficient_quota", "credit_balance_exhausted")),
    ),
    RetryCase(
        "unavailable",
        "AI_PROVIDER_UNAVAILABLE",
        502,
        True,
        True,
        _provider(500, openai_error("server_error")),
    ),
    RetryCase(
        "no_text",
        "AI_PROVIDER_RESULT_UNKNOWN",
        502,
        False,
        True,
        _provider(200, {"usage": {"type": "duration", "seconds": 2}}),
    ),
    RetryCase("timeout", "AI_PROVIDER_TIMEOUT", 504, False, True, _provider_timeout),
    RetryCase(
        "rejected",
        "PROVIDER_REJECTED_REQUEST",
        400,
        False,
        True,
        _provider(400, openai_error("invalid_request_error")),
    ),
    RetryCase("no_hub_key", "AI_PROVIDER_NOT_CONFIGURED", 503, False, False, _no_hub_key),
    RetryCase("store_down", "AI_STORE_UNAVAILABLE", 503, True, False, _store_down),
    RetryCase("usage_lost", "AI_USAGE_NOT_PERSISTED", 503, False, True, _usage_lost),
]

# OpenAI SDK 的 `_make_status_error` 按状态选的异常类型：413 没有专门的类，就是
# APIStatusError 本身；5xx 一律是 InternalServerError。
_SDK_ERRORS = {
    400: "BadRequestError",
    401: "AuthenticationError",
    403: "PermissionDeniedError",
    413: "APIStatusError",
    429: "RateLimitError",
    502: "InternalServerError",
    503: "InternalServerError",
    504: "InternalServerError",
}
# §2.6 的错误正文：`type` 按状态。
_ERROR_TYPES = {
    400: "invalid_request_error",
    413: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
}


@pytest.mark.parametrize("case", RETRY_CASES, ids=lambda case: case.name)
def test_each_application_error_with_the_default_sdk_retries(
    ai_openai_sdk_server: OpenAISdkServer, monkeypatch: pytest.MonkeyPatch, case: RetryCase
) -> None:
    server = ai_openai_sdk_server
    overrides = case.arrange(server, monkeypatch)
    client = server.client(overrides.pop("key", None), feature=FEATURE)
    request = {"model": ALIAS, "file": AUDIO, **overrides}

    started = time.monotonic()
    with pytest.raises(server.sdk.APIStatusError) as caught:
        client.audio.transcriptions.create(**request)
    elapsed = time.monotonic() - started

    error = caught.value
    assert type(error) is getattr(server.sdk, _SDK_ERRORS[case.status])
    assert error.status_code == case.status
    # SDK 从正文的 error 对象里取出我们的 code、type 与 param。
    assert (error.code, error.type, error.param) == (
        case.code,
        _ERROR_TYPES.get(case.status, "server_error"),
        case.param,
    )
    assert set(error.response.json()) == {"error"}
    assert error.response.headers["x-should-retry"] == ("true" if case.retried else "false")
    if case.code == "AI_PROVIDER_RATE_LIMITED":
        assert error.response.headers["retry-after"] == "1"
    # 默认重试两次：可重试的 Hub 收到三次，不可重试的只有一次。
    attempts = 3 if case.retried else 1
    hub = server.hub_requests()
    assert [item.header("x-stainless-retry-count") for item in hub] == [
        [str(count)] for count in range(attempts)
    ]
    assert server.provider.calls == (attempts if case.reaches_provider else 0)
    assert server.rows() == []
    assert elapsed < CASE_SECONDS
