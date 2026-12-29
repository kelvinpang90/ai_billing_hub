"""Speech to text `POST /openai/v1/audio/transcriptions` (设计闸门 #927 v3 §2.1–§2.7, §7).

真实的鉴权、状态、模型目录、表单校验、量秒数与 outbox 写入；OpenAI 在 transport 层造假，
不调用真实的 OpenAI，Anthropic 地址的供应商调用也是替身。每个错误都断言状态、`code`、
`x-should-retry`、OpenAI 调用次数与用量条数。MySQL 那一半在 `BILLING_TEST_DATABASE_URL`
未设置时 skip。

「没有读过请求体」「大请求名额」「断开与取消」几组直接调用路由函数，请求体由
test_ai_anthropic_api.py 的 `Body` 提供。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import logging
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import audio_samples as samples
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import Response
from test_ai_anthropic_api import Body, std_body, std_headers
from test_ai_anthropic_api import reply_bytes as anthropic_reply_bytes
from test_ai_messages_api import (
    MODEL,
    REVOKED,
    TENANT_A,
    TENANT_B,
    Party,
    _clean,
    _engine,
    _now,
    _seed,
    integration_settings,
)

from app.ai_api import openai_routes
from app.ai_api.anthropic_provider import AnthropicReply
from app.ai_api.client_rules import AUDIO_SECONDS_MISMATCH, AUDIO_SECONDS_UNUSABLE
from app.ai_api.database import AiDatabaseExecutor, create_ai_session_factory
from app.ai_api.held import HeldBuffer, drain_held_once
from app.ai_api.large_requests import LargeRequestSlots
from app.ai_api.openai_provider import OpenAIReply, transcribe
from app.ai_api.ops import held_import
from app.ai_api.outbox import AiUsageOutbox, AiUsageOutboxStatus
from app.ai_api.routes import AiRuntime
from app.core.logging import JsonFormatter
from app.main import create_app
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider, CatalogStatus
from app.models.tenancy import AccountStatus, Tenant

PATH = "/openai/v1/audio/transcriptions"
ANTHROPIC_PATH = "/anthropic/v1/messages"
FEATURE = "customer_service.transcribe"
SENTINEL = "sentinel-aih-298"
OPENAI_KEY = "openai-test-key"
GPT_TRANSCRIBE = "gpt-transcribe"
ALIAS = "gpt-transcribe-latest"
TEXT_MODEL = "gpt-5.5"
BOUNDARY = "acuven-test-boundary-298"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
CALLER_FILENAME = "voice-note-from-whatsapp.ogg"
# 测试里的大请求阈值：几 KB 的正文就算大请求。
LARGE = 1024
# 2.0 秒的 WAV；OpenAI 替身默认回 2 秒，两边一致、不告警。
AUDIO = samples.wav(2.0)
TOKEN_FIELDS = {
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
}
ERROR_TYPES = {
    400: "invalid_request_error",
    411: "invalid_request_error",
    413: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
}

Part = tuple[list[str], bytes]


# --- 表单 ---


def text_part(name: str, value: str) -> Part:
    return [f'Content-Disposition: form-data; name="{name}"'], value.encode()


def file_part(audio: bytes, filename: str = CALLER_FILENAME) -> Part:
    return [
        f'Content-Disposition: form-data; name="file"; filename="{filename}"',
        "Content-Type: audio/ogg",
    ], audio


def form(*parts: Part) -> bytes:
    delimiter = f"--{BOUNDARY}".encode()
    body = b"".join(
        delimiter + b"\r\n" + "\r\n".join(headers).encode() + b"\r\n\r\n" + data + b"\r\n"
        for headers, data in parts
    )
    return body + delimiter + b"--\r\n"


def audio_form(audio: bytes = AUDIO, *extra: Part, model: str = ALIAS, **options: Any) -> bytes:
    return form(file_part(audio, **options), text_part("model", model), *extra)


def audio_headers(key: tuple[str, str] = TENANT_A) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key[1]}",
        "X-Acuven-Client-Id": key[0],
        "X-Acuven-Feature": FEATURE,
        "Content-Type": CONTENT_TYPE,
    }


def reply_document(**overrides: object) -> dict[str, Any]:
    value: dict[str, Any] = {"text": "transcript", "usage": {"type": "duration", "seconds": 2}}
    value.update(overrides)
    return value


def reply_bytes(**overrides: object) -> bytes:
    # 不寻常的分隔符：成功时的正文要逐字节等于 OpenAI 的应答。
    return json.dumps(reply_document(**overrides), separators=(" ,", " : ")).encode()


def ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=reply_bytes())


def openai_error(error_type: str, code: str | None = None) -> dict[str, Any]:
    return {"error": {"message": SENTINEL, "type": error_type, "param": None, "code": code}}


# --- 世界 ---


@dataclass
class AudioWorld:
    app: FastAPI
    client: TestClient
    factory: sessionmaker[Session]
    runtime: AiRuntime
    a: Party
    b: Party
    # 每次调用 transcribe 记下的时限；长度就是 OpenAI 调用次数。
    budgets: list[float] = field(default_factory=list)
    sent: list[httpx2.Request] = field(default_factory=list)
    respond: Callable[[httpx2.Request], Any] = field(default=ok)
    anthropic_calls: int = 0

    @property
    def calls(self) -> int:
        return len(self.budgets)

    def post(
        self,
        key: tuple[str, str] = TENANT_A,
        *,
        content: bytes | None = None,
        headers: dict[str, str | None] | None = None,
        extra: list[tuple[str, str]] | None = None,
        params: Any = None,
        path: str = PATH,
    ):
        merged: dict[str, str | None] = {**audio_headers(key), **(headers or {})}
        items = [(name, value) for name, value in merged.items() if value is not None]
        return self.client.post(
            path,
            headers=[*items, *(extra or [])],
            content=audio_form() if content is None else content,
            params=params,
        )

    def post_text(self, key: tuple[str, str] = TENANT_A, **overrides: object):
        return self.client.post(
            ANTHROPIC_PATH, headers=std_headers(key), json=std_body(**overrides)
        )

    def rows(self) -> list[AiUsageOutbox]:
        with self.factory() as session:
            return list(session.scalars(select(AiUsageOutbox).order_by(AiUsageOutbox.id)))


def _seed_openai(factory: sessionmaker[Session]) -> None:
    now = _now()
    with factory.begin() as session:
        provider = AiProvider(
            public_id=str(uuid.uuid4()),
            code="openai",
            display_name="OpenAI",
            status=CatalogStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        session.add(provider)
        session.flush()
        models = {}
        for code, status in (
            (GPT_TRANSCRIBE, CatalogStatus.ACTIVE),
            (TEXT_MODEL, CatalogStatus.ACTIVE),
            ("whisper-1", CatalogStatus.RETIRED),
        ):
            model = AiModel(
                public_id=str(uuid.uuid4()),
                provider_id=provider.id,
                code=code,
                display_name=code,
                status=status,
                created_at=now,
                updated_at=now,
            )
            session.add(model)
            session.flush()
            models[code] = model
        session.add(
            AiModelAlias(
                public_id=str(uuid.uuid4()),
                provider_id=provider.id,
                model_id=models[GPT_TRANSCRIBE].id,
                alias=ALIAS,
                effective_from=None,
                effective_to=None,
                created_at=now - dt.timedelta(days=1),
                closed_at=None,
            )
        )


def _build_world(kind: str, tmp_path, monkeypatch, **overrides: object) -> Iterator[AudioWorld]:
    """Deadline 8 s, read 2 s, write 5 s: OpenAI must answer within 3 s of the headers."""
    openai_key_file = tmp_path / "openai.key"
    openai_key_file.write_text(f"{OPENAI_KEY}\n", encoding="utf-8")
    options: dict[str, Any] = {
        "ai_openai_key_file": str(openai_key_file),
        "ai_standard_large_request_bytes": LARGE,
        "ai_standard_large_request_wait_seconds": 0.3,
    }
    options.update(overrides)
    settings = integration_settings(tmp_path, **options)
    engine = _engine(kind, monkeypatch)
    factory = create_ai_session_factory(engine)
    a, b = _seed(factory)
    _seed_openai(factory)
    application = create_app(settings)
    runtime = AiRuntime(
        engine=engine,
        session_factory=factory,
        executor=AiDatabaseExecutor(
            threads=settings.ai_db_threads, queue_max=settings.ai_db_queue_max
        ),
        held_buffer=HeldBuffer(10),
        key_file=settings.ai_anthropic_key_file,
        large_requests=LargeRequestSlots(
            threshold_bytes=settings.ai_standard_large_request_bytes,
            slots=settings.ai_standard_large_request_slots,
            wait_seconds=settings.ai_standard_large_request_wait_seconds,
        ),
        openai_key_file=settings.ai_openai_key_file,
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.ai_runtime = runtime
    client = TestClient(application, raise_server_exceptions=False)
    world = AudioWorld(application, client, factory, runtime, a, b)

    async def transport(request: httpx2.Request) -> httpx2.Response:
        world.sent.append(request)
        result = world.respond(request)
        return await result if inspect.isawaitable(result) else result

    async def send(request: Any, model: str, key: str | None, remaining: float, **kwargs: Any):
        world.budgets.append(remaining)
        return await transcribe(
            request, model, key, remaining, transport=httpx2.MockTransport(transport)
        )

    async def anthropic_send(body: bytes, key: str | None, remaining: float, **kwargs: Any):
        world.anthropic_calls += 1
        return AnthropicReply(anthropic_reply_bytes(), MODEL, 10, 4, 0, 0, ())

    monkeypatch.setattr("app.ai_api.openai_routes.transcribe", send)
    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", anthropic_send)
    # 默认 5 秒放不进 3 秒的供应商预算；用例需要时再改。
    monkeypatch.setattr("app.ai_api.openai_routes.MIN_PROVIDER_SECONDS", 0.5)
    monkeypatch.setattr("app.ai_api.anthropic_routes.MIN_PROVIDER_SECONDS", 0.5)
    try:
        yield world
    finally:
        runtime.executor.shutdown()
        _clean(engine, [a, b])
        engine.dispose()


@pytest.fixture
def world(tmp_path, monkeypatch) -> Iterator[AudioWorld]:
    yield from _build_world("sqlite", tmp_path, monkeypatch)


@pytest.fixture(params=["sqlite", "mysql"])
def any_world(request, tmp_path, monkeypatch) -> Iterator[AudioWorld]:
    yield from _build_world(request.param, tmp_path, monkeypatch)


def assert_error(
    response, status: int, code: str, retry: bool, param: str | None = None
) -> dict[str, Any]:
    assert response.status_code == status, response.text
    data = response.json()
    # §2.6：只有 error 一层。
    assert set(data) == {"error"}
    error = data["error"]
    assert set(error) == {"message", "type", "param", "code"}
    assert error["code"] == code
    assert error["type"] == ERROR_TYPES.get(status, "server_error")
    assert error["param"] == param
    assert response.headers["x-should-retry"] == ("true" if retry else "false")
    # 本路由自己的编号，不是中间件的 X-Request-ID。
    assert response.headers["X-Acuven-Request-Id"] != response.headers.get("X-Request-ID")
    return error


def payloads(world: AudioWorld) -> list[dict[str, Any]]:
    return [json.loads(row.payload_json) for row in world.rows()]


def critical_codes(caplog: pytest.LogCaptureFixture, message: str) -> list[str]:
    records = [r for r in caplog.records if r.getMessage() == message]
    assert {r.levelno for r in records} <= {logging.CRITICAL}
    return [r.code for r in records]


# --- 成功（§2.4、§2.6） ---


def test_success_returns_openai_bytes_and_writes_one_audio_second_row(
    any_world: AudioWorld,
) -> None:
    raw = reply_bytes()
    any_world.respond = lambda request: httpx2.Response(200, content=raw)

    response = any_world.post(
        headers={"X-Acuven-Conversation-Id": "conv-1", "X-Request-ID": "caller-request-id"}
    )

    assert response.status_code == 200
    assert response.content == raw
    assert response.headers["content-type"] == "application/json"
    request_id = response.headers["X-Acuven-Request-Id"]
    assert request_id != response.headers["X-Request-ID"]
    assert any_world.calls == 1
    [sent] = any_world.sent
    # 转发的是目录解析出的代码与固定文件名；调用方的文件名与 X-Acuven-* 都不转发。
    assert sent.headers["authorization"] == f"Bearer {OPENAI_KEY}"
    assert b'name="model"\r\n\r\n' + GPT_TRANSCRIBE.encode() + b"\r\n" in sent.content
    assert b'filename="audio.wav"' in sent.content
    assert CALLER_FILENAME.encode() not in sent.content
    assert ALIAS.encode() not in sent.content
    assert not [name for name in sent.headers if name.lower().startswith("x-acuven")]
    rows = any_world.rows()
    assert [(row.status, row.tenant_id, row.project_id, row.feature) for row in rows] == [
        (AiUsageOutboxStatus.PENDING, any_world.a.tenant_id, any_world.a.project_id, FEATURE)
    ]
    payload = json.loads(rows[0].payload_json)
    assert payload["request_id"] == rows[0].request_id == request_id
    assert (payload["tenant_id"], payload["project_id"]) == (
        any_world.a.tenant_public_id,
        any_world.a.project_public_id,
    )
    assert {
        key: payload[key] for key in ("provider", "model", "usage_type", "quantity", "unit")
    } == {
        "provider": "openai",
        "model": GPT_TRANSCRIBE,
        "usage_type": "AUDIO_SECOND",
        "quantity": "2",
        "unit": "SECOND",
    }
    assert (payload["feature"], payload["conversation_id"]) == (FEATURE, "conv-1")
    assert not TOKEN_FIELDS & set(payload)


def test_without_conversation_header_the_payload_has_no_conversation(world: AudioWorld) -> None:
    assert world.post().status_code == 200
    assert "conversation_id" not in payloads(world)[0]


def test_empty_text_is_metered(world: AudioWorld) -> None:
    raw = reply_bytes(text="")
    world.respond = lambda request: httpx2.Response(200, content=raw)

    response = world.post()

    assert response.status_code == 200
    assert response.content == raw
    assert [payload["quantity"] for payload in payloads(world)] == ["2"]


def test_form_within_its_limits_is_forwarded(world: AudioWorld) -> None:
    languages = [text_part("languages[]", code) for code in ("zh-cn", "ms", "en", "ta", "id")]
    body = audio_form(
        AUDIO, *languages, text_part("prompt", "x" * 1000), text_part("response_format", "json")
    )

    assert world.post(content=body).status_code == 200
    assert world.calls == 1
    assert world.sent[0].content.count(b'name="languages[]"') == 5


# --- 地址、密钥头与查询参数（§2.1） ---


@pytest.mark.parametrize(
    "path",
    [
        "/openai/v1/audio/translations",
        "/openai/v1/chat/completions",
        "/openai/v1/audio/transcriptions/extra",
        "/openai/v1/models",
    ],
)
def test_other_paths_under_openai_are_the_application_404(world: AudioWorld, path: str) -> None:
    response = world.post(path=path)

    assert response.status_code == 404
    assert "x-should-retry" not in response.headers
    assert world.calls == 0


@pytest.mark.parametrize(
    ("params", "path"),
    [({"model": "x"}, PATH), (None, f"{PATH}?x"), ({"beta": "true"}, PATH)],
    ids=["param", "bare", "beta"],
)
def test_query_parameters_are_400(world: AudioWorld, params: Any, path: str) -> None:
    response = world.post(params=params, path=path)

    error = assert_error(response, 400, "VALIDATION_ERROR", False)
    assert error["message"] == "Invalid request field: query."
    assert world.calls == 0
    assert world.rows() == []


def test_query_is_checked_after_auth_and_before_the_length(world: AudioWorld) -> None:
    after_auth = world.post(params={"x": "1"}, headers={"Authorization": "Bearer token-wrong"})
    before_length = asyncio.run(call(world, Body(audio_form()), length=10**9, query=b"x=1"))

    assert_error(after_auth, 401, "AI_AUTH_FAILED", False)
    assert error_of(before_length) == (400, "VALIDATION_ERROR", "false")
    assert world.calls == 0


@pytest.mark.parametrize(
    ("headers", "extra"),
    [
        ({"Authorization": None}, []),
        ({"X-Acuven-Client-Id": None}, []),
        ({"Authorization": "Bearer token-wrong"}, []),
        ({"Authorization": TENANT_A[1]}, []),
        ({"Authorization": "Bearer "}, []),
        ({"Authorization": f"Bearer {REVOKED[1]}", "X-Acuven-Client-Id": REVOKED[0]}, []),
        # 甲的密钥配乙的客户端编号。
        ({"X-Acuven-Client-Id": TENANT_B[0]}, []),
        # X-Api-Key 不认（§2.1）。
        ({"Authorization": None, "X-Api-Key": TENANT_A[1]}, []),
        # 两个都带时只看 Authorization。
        ({"Authorization": "Bearer token-wrong", "X-Api-Key": TENANT_A[1]}, []),
        ({}, [("X-Acuven-Client-Id", TENANT_B[0])]),
        ({}, [("Authorization", f"Bearer {TENANT_B[1]}")]),
        # 先鉴权：请求头同样不合规时仍是 401。
        ({"Authorization": "Bearer token-wrong", "X-Acuven-Feature": None}, []),
    ],
    ids=[
        "no_key",
        "no_client_id",
        "wrong_key",
        "no_bearer_prefix",
        "empty_bearer",
        "revoked",
        "a_key_b_client",
        "x_api_key_only",
        "x_api_key_ignored",
        "second_client_id",
        "second_key",
        "auth_before_headers",
    ],
)
def test_auth_failed(world: AudioWorld, headers: dict[str, str | None], extra) -> None:
    response = world.post(headers=headers, extra=extra)

    assert_error(response, 401, "AI_AUTH_FAILED", False)
    assert world.calls == 0
    assert world.rows() == []


def test_with_both_key_headers_only_authorization_counts(world: AudioWorld) -> None:
    response = world.post(headers={"X-Api-Key": "token-wrong"})

    assert response.status_code == 200
    assert world.calls == 1


def test_service_blocked(world: AudioWorld) -> None:
    with world.factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == world.a.tenant_id)
            .values(account_status=AccountStatus.DISABLED)
        )

    assert_error(world.post(), 403, "AI_SERVICE_BLOCKED", False)
    assert world.calls == 0
    assert world.rows() == []
    # 另一个项目不受影响。
    assert world.post(TENANT_B).status_code == 200


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({"X-Acuven-Feature": None}, "Invalid request field: x-acuven-feature."),
        ({"X-Acuven-Feature": "Has Space"}, "Invalid request field: x-acuven-feature."),
        (
            {"X-Acuven-Conversation-Id": "has space"},
            "Invalid request field: x-acuven-conversation-id.",
        ),
    ],
    ids=["no_feature", "bad_feature", "bad_conversation"],
)
def test_header_validation(world: AudioWorld, headers: dict[str, str | None], message: str) -> None:
    error = assert_error(world.post(headers=headers), 400, "VALIDATION_ERROR", False)

    assert error["message"] == message
    assert world.calls == 0


# --- 模型串用（§2.5、§7） ---


@pytest.mark.parametrize(
    "model",
    ["gpt-unknown", MODEL, "claude-x", TEXT_MODEL, "whisper-1"],
    ids=["unknown", "anthropic_model", "anthropic_alias", "openai_text_model", "retired"],
)
def test_model_not_allowed(world: AudioWorld, model: str) -> None:
    response = world.post(content=audio_form(model=model))

    assert_error(response, 400, "MODEL_NOT_ALLOWED", False)
    assert world.calls == 0
    assert world.rows() == []


@pytest.mark.parametrize("model", [GPT_TRANSCRIBE, ALIAS, TEXT_MODEL])
def test_the_anthropic_address_cannot_call_openai_models(world: AudioWorld, model: str) -> None:
    response = world.post_text(model=model)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "MODEL_NOT_ALLOWED"
    assert world.anthropic_calls == 0
    assert world.calls == 0
    assert world.rows() == []


def test_the_direct_code_is_allowed_too(world: AudioWorld) -> None:
    assert world.post(content=audio_form(model=GPT_TRANSCRIBE)).status_code == 200
    assert payloads(world)[0]["model"] == GPT_TRANSCRIBE


# --- 表单（§2.2、§7） ---


@pytest.mark.parametrize(
    ("content", "content_type", "param"),
    [
        (audio_form(AUDIO, text_part("temperature", "0")), CONTENT_TYPE, None),
        (audio_form(AUDIO, text_part(SENTINEL, "x")), CONTENT_TYPE, None),
        (audio_form(AUDIO, text_part("stream", "true")), CONTENT_TYPE, None),
        (audio_form(AUDIO, text_part("model", ALIAS)), CONTENT_TYPE, "model"),
        (form(file_part(AUDIO), file_part(AUDIO), text_part("model", ALIAS)), CONTENT_TYPE, "file"),
        (form(text_part("model", ALIAS)), CONTENT_TYPE, "file"),
        (form(file_part(AUDIO)), CONTENT_TYPE, "model"),
        (
            audio_form(AUDIO, text_part("response_format", "verbose_json")),
            CONTENT_TYPE,
            "response_format",
        ),
        (
            audio_form(AUDIO, *[text_part("languages[]", "en")] * 6),
            CONTENT_TYPE,
            "languages[]",
        ),
        (audio_form(AUDIO, text_part("languages[]", "EN")), CONTENT_TYPE, "languages[]"),
        (audio_form(AUDIO, text_part("prompt", "x" * 1001)), CONTENT_TYPE, "prompt"),
        (audio_form(), "multipart/form-data; boundary=another-boundary", None),
        (audio_form(), "multipart/form-data", None),
        (audio_form(), "application/json", None),
        (audio_form()[:-30], CONTENT_TYPE, None),
    ],
    ids=[
        "unknown_field",
        "unknown_field_not_echoed",
        "stream",
        "repeated_model",
        "two_files",
        "no_file",
        "no_model",
        "verbose_json",
        "six_languages",
        "bad_language",
        "long_prompt",
        "other_boundary",
        "no_boundary",
        "not_multipart",
        "truncated",
    ],
)
def test_form_errors_are_400_before_openai(
    world: AudioWorld, content: bytes, content_type: str, param: str | None
) -> None:
    response = world.post(content=content, headers={"Content-Type": content_type})

    error = assert_error(response, 400, "VALIDATION_ERROR", False, param)
    assert error["message"] == (
        "Invalid request." if param is None else f"Invalid request field: {param}."
    )
    assert SENTINEL not in response.text
    assert world.calls == 0
    assert world.rows() == []


# --- 认格式与时长边界（§2.3、§7） ---


@pytest.mark.parametrize(
    "audio",
    [samples.webm(), samples.adts_aac(50), samples.amr(), b"", samples.wav_header_only()],
    ids=["webm", "raw_aac", "amr", "empty", "header_only"],
)
def test_unreadable_audio_is_400_before_openai(world: AudioWorld, audio: bytes) -> None:
    response = world.post(content=audio_form(audio))

    assert_error(response, 400, "AUDIO_NOT_READABLE", False, "file")
    assert world.calls == 0
    assert world.rows() == []


def test_audio_exactly_at_the_limit_is_accepted(world: AudioWorld) -> None:
    # 300 秒，每秒 16,000 字节（§2.3 默认 5 分钟）。
    raw = reply_bytes(usage={"type": "duration", "seconds": 300})
    world.respond = lambda request: httpx2.Response(200, content=raw)

    response = world.post(content=audio_form(samples.wav_claiming(4_800_000)))

    assert response.status_code == 200
    assert world.calls == 1
    assert [payload["quantity"] for payload in payloads(world)] == ["300"]


def test_audio_one_millisecond_over_the_limit_is_too_long(world: AudioWorld) -> None:
    response = world.post(content=audio_form(samples.wav_claiming(4_800_016)))

    assert_error(response, 400, "AUDIO_TOO_LONG", False, "file")
    assert world.calls == 0
    assert world.rows() == []


def test_the_limit_comes_from_settings(world: AudioWorld) -> None:
    world.app.state.settings.ai_transcription_max_audio_seconds = 1

    assert_error(world.post(), 400, "AUDIO_TOO_LONG", False, "file")
    assert world.calls == 0


# --- 应答形状（§2.4、§7） ---


@pytest.mark.parametrize(
    ("document", "quantity", "warning"),
    [
        (reply_document(usage={"type": "duration", "seconds": 3}), "3", None),
        (reply_document(usage={"type": "duration", "seconds": 1.55}), "1.55", None),
        (
            reply_document(
                usage={"type": "tokens", "input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
            ),
            "2",
            AUDIO_SECONDS_UNUSABLE,
        ),
        ({"text": "transcript"}, "2", AUDIO_SECONDS_UNUSABLE),
        (reply_document(usage={"type": "duration", "seconds": 0}), "2", AUDIO_SECONDS_UNUSABLE),
        (reply_document(usage={"type": "duration", "seconds": 60}), "60", AUDIO_SECONDS_MISMATCH),
    ],
    ids=["integer", "fraction", "tokens", "no_usage", "zero", "mismatch"],
)
def test_reply_shapes_meter_and_alert(
    world: AudioWorld,
    caplog: pytest.LogCaptureFixture,
    document: dict[str, Any],
    quantity: str,
    warning: str | None,
) -> None:
    # Hub 量的是 1.5 秒：拿不到可用秒数时按它向上取整，记 2 秒。
    raw = json.dumps(document).encode()
    world.respond = lambda request: httpx2.Response(200, content=raw)

    response = world.post(content=audio_form(samples.wav(1.5)))

    assert response.status_code == 200
    assert response.content == raw
    assert [payload["quantity"] for payload in payloads(world)] == [quantity]
    unusable = critical_codes(caplog, openai_routes.SECONDS_UNUSABLE_LOG)
    mismatch = critical_codes(caplog, openai_routes.SECONDS_MISMATCH_LOG)
    assert unusable == ([AUDIO_SECONDS_UNUSABLE] if warning == AUDIO_SECONDS_UNUSABLE else [])
    assert mismatch == ([AUDIO_SECONDS_MISMATCH] if warning == AUDIO_SECONDS_MISMATCH else [])
    for record in caplog.records:
        if record.getMessage() in {
            openai_routes.SECONDS_UNUSABLE_LOG,
            openai_routes.SECONDS_MISMATCH_LOG,
        }:
            assert record.ai_request_id == response.headers["X-Acuven-Request-Id"]
            assert (record.model, record.feature) == (GPT_TRANSCRIBE, FEATURE)


# --- OpenAI 的错误（§2.6、§5） ---


def test_balance_exhausted_is_503_without_retry_and_a_critical(
    world: AudioWorld, caplog: pytest.LogCaptureFixture
) -> None:
    # 2026-12-27 实测：余额用完时 type 是 insufficient_quota，code 是 credit_balance_exhausted。
    world.respond = lambda request: httpx2.Response(
        429, json=openai_error("insufficient_quota", "credit_balance_exhausted")
    )

    response = world.post()

    assert_error(response, 503, "AI_PROVIDER_NOT_CONFIGURED", False)
    assert "retry-after" not in response.headers
    assert SENTINEL not in response.text
    assert world.calls == 1
    assert world.rows() == []
    assert critical_codes(caplog, openai_routes.QUOTA_EXHAUSTED_LOG) == [
        "AI_PROVIDER_NOT_CONFIGURED"
    ]


def test_ordinary_rate_limit_is_429_and_retryable(
    world: AudioWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world.respond = lambda request: httpx2.Response(
        429,
        headers={"retry-after": "7"},
        json=openai_error("requests", "rate_limit_exceeded"),
    )

    response = world.post()

    assert_error(response, 429, "AI_PROVIDER_RATE_LIMITED", True)
    assert response.headers["retry-after"] == "7"
    assert world.calls == 1
    assert world.rows() == []
    assert critical_codes(caplog, openai_routes.QUOTA_EXHAUSTED_LOG) == []
    [record] = [
        r for r in caplog.records if r.getMessage() == openai_routes.PROVIDER_RATE_LIMITED_LOG
    ]
    assert record.levelno == logging.WARNING
    assert record.project_public_id == world.a.project_public_id


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx2.Response(500, json=openai_error("server_error")),
        lambda request: httpx2.Response(503, json=openai_error("server_error")),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError("refused", request=request)),
    ],
    ids=["500", "503", "connect"],
)
def test_openai_unavailable_is_retryable(world: AudioWorld, respond) -> None:
    world.respond = respond

    response = world.post()

    assert_error(response, 502, "AI_PROVIDER_UNAVAILABLE", True)
    assert SENTINEL not in response.text
    assert world.calls == 1
    assert world.rows() == []


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: (_ for _ in ()).throw(httpx2.ReadError("reset", request=request)),
        lambda request: httpx2.Response(200, json={"usage": {"type": "duration", "seconds": 2}}),
        lambda request: httpx2.Response(200, content=b"<html>" + SENTINEL.encode()),
        lambda request: httpx2.Response(502, content=b"bad gateway"),
    ],
    ids=["dropped_after_send", "no_text", "not_json", "proxy_5xx"],
)
def test_result_unknown_is_not_retried_and_not_metered(
    world: AudioWorld, respond, caplog: pytest.LogCaptureFixture
) -> None:
    world.respond = respond

    response = world.post()

    assert_error(response, 502, "AI_PROVIDER_RESULT_UNKNOWN", False)
    assert SENTINEL not in response.text
    assert world.calls == 1
    assert world.rows() == []
    [record] = [r for r in caplog.records if r.getMessage() == openai_routes.RESULT_UNKNOWN_LOG]
    assert record.levelno == logging.CRITICAL
    assert (record.ai_request_id, record.code) == (
        response.headers["X-Acuven-Request-Id"],
        "AI_PROVIDER_RESULT_UNKNOWN",
    )
    assert (record.tenant_public_id, record.project_public_id) == (
        world.a.tenant_public_id,
        world.a.project_public_id,
    )
    assert (record.feature, record.model) == (FEATURE, GPT_TRANSCRIBE)


async def _hang(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(30)
    return ok(request)


def test_openai_timeout_is_not_retried(world: AudioWorld, caplog: pytest.LogCaptureFixture) -> None:
    world.app.state.settings.ai_provider_timeout_seconds = 0.6
    world.respond = _hang

    started = time.monotonic()
    response = world.post()

    assert time.monotonic() - started < 0.6 + 2.0
    assert_error(response, 504, "AI_PROVIDER_TIMEOUT", False)
    assert world.budgets == [0.6]
    assert world.rows() == []
    assert critical_codes(caplog, openai_routes.RESULT_UNKNOWN_LOG) == ["AI_PROVIDER_TIMEOUT"]


def test_openai_rejection_carries_only_the_error_type(world: AudioWorld) -> None:
    world.respond = lambda request: httpx2.Response(400, json=openai_error("invalid_request_error"))

    response = world.post()

    error = assert_error(response, 400, "PROVIDER_REJECTED_REQUEST", False)
    assert error["message"] == "Provider rejected request: invalid_request_error."
    assert SENTINEL not in response.text
    assert world.calls == 1
    assert world.rows() == []


def test_missing_openai_key_is_not_configured_before_openai(
    world: AudioWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world.runtime._openai_key = None

    assert_error(world.post(), 503, "AI_PROVIDER_NOT_CONFIGURED", False)
    assert world.calls == 0
    assert world.rows() == []
    assert critical_codes(caplog, openai_routes.KEY_UNUSABLE_LOG) == ["AI_PROVIDER_NOT_CONFIGURED"]


@pytest.mark.parametrize("status", [401, 403])
def test_refused_openai_key_is_not_configured(
    world: AudioWorld, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    world.respond = lambda request: httpx2.Response(
        status, json=openai_error("invalid_request_error", "invalid_api_key")
    )

    assert_error(world.post(), 503, "AI_PROVIDER_NOT_CONFIGURED", False)
    assert world.calls == 1
    assert world.rows() == []
    assert critical_codes(caplog, openai_routes.KEY_UNUSABLE_LOG) == ["AI_PROVIDER_NOT_CONFIGURED"]


def test_without_an_openai_key_file_text_calls_are_unaffected(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with contextmanager(_build_world)(
        "sqlite", tmp_path, monkeypatch, ai_openai_key_file=""
    ) as world:
        transcription = world.post()
        text = world.post_text()

        assert_error(transcription, 503, "AI_PROVIDER_NOT_CONFIGURED", False)
        assert world.calls == 0
        assert text.status_code == 200
        assert world.anthropic_calls == 1
        assert [payload["usage_type"] for payload in payloads(world)] == ["LLM_TOKEN"]


def _raise(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("database down")


@pytest.mark.parametrize("target", ["authenticate", "resolve_model"])
def test_store_unavailable_is_retryable(
    world: AudioWorld, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(f"app.ai_api.openai_routes.{target}", _raise)

    assert_error(world.post(), 503, "AI_STORE_UNAVAILABLE", True)
    assert world.calls == 0


def test_missing_runtime_is_store_unavailable(world: AudioWorld) -> None:
    world.app.state.ai_runtime = None

    assert_error(world.post(), 503, "AI_STORE_UNAVAILABLE", True)
    assert world.calls == 0


# --- 按秒用量的暂存（§2.5、§5、§7） ---


def _rendered_not_persisted(caplog: pytest.LogCaptureFixture) -> str:
    [record] = [r for r in caplog.records if r.getMessage() == "AI usage not persisted"]
    assert record.levelno == logging.CRITICAL
    return JsonFormatter().format(record)


@pytest.mark.parametrize("outcome", ["absent", "unknown"], ids=["commit_failed", "unknown"])
def test_unpersisted_audio_usage_is_held_and_drains_as_held(
    world: AudioWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr("app.ai_api.outbox.write_pending", lambda *args, **kwargs: outcome)
        response = world.post()

    assert_error(response, 503, "AI_USAGE_NOT_PERSISTED", False)
    assert world.calls == 1
    assert world.rows() == []
    rendered = json.loads(_rendered_not_persisted(caplog))
    assert (rendered["usage_type"], rendered["usage_quantity"], rendered["commit_outcome"]) == (
        "AUDIO_SECOND",
        "2",
        outcome,
    )
    assert rendered["ai_request_id"] == response.headers["X-Acuven-Request-Id"]
    assert len(world.runtime.held_buffer) == 1

    asyncio.run(
        drain_held_once(
            world.runtime.held_buffer, world.runtime.executor, world.factory, timeout_seconds=5
        )
    )

    [row] = world.rows()
    assert row.status is AiUsageOutboxStatus.HELD
    payload = json.loads(row.payload_json)
    assert (payload["usage_type"], payload["quantity"]) == ("AUDIO_SECOND", "2")
    assert len(world.runtime.held_buffer) == 0


def test_the_unpersisted_audio_log_line_imports_as_held(
    world: AudioWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr("app.ai_api.outbox.write_pending", lambda *args, **kwargs: "unknown")
        world.post()
    line = _rendered_not_persisted(caplog)

    [result] = held_import(world.factory, [line], reason="restore from logs")

    assert result.operation == "created"
    [row] = world.rows()
    assert row.status is AiUsageOutboxStatus.HELD
    payload = json.loads(row.payload_json)
    assert (payload["provider"], payload["usage_type"], payload["quantity"]) == (
        "openai",
        "AUDIO_SECOND",
        "2",
    )


def test_cancelled_during_the_write_the_audio_usage_is_held(
    world: AudioWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    entered, release = threading.Event(), threading.Event()

    def blocked(*args: Any, **kwargs: Any) -> str:
        entered.set()
        release.wait(5)
        return "absent"

    monkeypatch.setattr("app.ai_api.outbox.write_pending", blocked)

    async def scenario() -> None:
        outer = asyncio.create_task(call(world, Body(audio_form())))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        for task in list(openai_routes._in_flight):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

    try:
        asyncio.run(scenario())
    finally:
        release.set()

    rendered = json.loads(_rendered_not_persisted(caplog))
    assert (rendered["usage_quantity"], rendered["commit_outcome"]) == ("2", "unknown")
    assert len(world.runtime.held_buffer) == 1
    asyncio.run(
        drain_held_once(
            world.runtime.held_buffer, world.runtime.executor, world.factory, timeout_seconds=5
        )
    )
    assert [row.status for row in world.rows()] == [AiUsageOutboxStatus.HELD]


# --- 租户越权（INV-8） ---


def test_identifiers_of_another_tenant_do_not_move_the_usage(any_world: AudioWorld) -> None:
    b = any_world.b
    body = audio_form(AUDIO, text_part("prompt", b.tenant_public_id))
    response = any_world.post(
        content=body,
        headers={
            "X-Acuven-Tenant-Id": b.tenant_public_id,
            "X-Acuven-Project-Id": b.project_public_id,
            "X-Request-ID": b.project_public_id,
        },
    )

    assert response.status_code == 200
    [row] = any_world.rows()
    assert (row.tenant_id, row.project_id) == (any_world.a.tenant_id, any_world.a.project_id)
    assert b.tenant_public_id not in row.payload_json
    assert b.project_public_id not in row.payload_json


def test_identifiers_of_another_tenant_as_form_fields_are_400(world: AudioWorld) -> None:
    body = audio_form(AUDIO, text_part("tenant_id", world.b.tenant_public_id))

    response = world.post(content=body)

    assert_error(response, 400, "VALIDATION_ERROR", False)
    assert world.b.tenant_public_id not in response.text
    assert world.calls == 0
    assert world.rows() == []


def test_each_key_writes_only_its_own_rows(world: AudioWorld) -> None:
    assert world.post(TENANT_A).status_code == 200
    assert (
        world.post(TENANT_B, headers={"X-Acuven-Feature": "booking.transcribe"}).status_code == 200
    )

    assert [(row.tenant_id, row.feature) for row in world.rows()] == [
        (world.a.tenant_id, FEATURE),
        (world.b.tenant_id, "booking.transcribe"),
    ]


# --- 内容泄漏（INV-9、§6） ---


def test_content_never_lands(any_world: AudioWorld, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    # 音频本身、提示语、文件名与转写结果各带一个哨兵。
    audio = samples.wav_claiming(32_000, actual=f"audio-{SENTINEL}".encode().ljust(32_000, b"\0"))
    content = audio_form(
        audio, text_part("prompt", f"prompt-{SENTINEL}"), filename=f"name-{SENTINEL}.ogg"
    )
    output = reply_bytes(text=f"output-{SENTINEL}")
    responses = []

    any_world.respond = lambda request: httpx2.Response(200, content=output)
    responses.append(any_world.post(content=content))
    responses.append(any_world.post(content=audio_form(audio, text_part(SENTINEL, SENTINEL))))
    any_world.respond = lambda request: httpx2.Response(500, text=f"upstream-{SENTINEL}")
    responses.append(any_world.post(content=content))
    any_world.respond = lambda request: httpx2.Response(
        400, json=openai_error("invalid_request_error")
    )
    responses.append(any_world.post(content=content))
    any_world.respond = lambda request: httpx2.Response(200, content=SENTINEL.encode())
    responses.append(any_world.post(content=content))

    assert [response.status_code for response in responses] == [200, 400, 502, 400, 502]
    assert f"output-{SENTINEL}" in responses[0].text
    assert all(SENTINEL not in response.text for response in responses[1:])
    assert all(SENTINEL not in json.dumps(dict(response.headers)) for response in responses)
    # 转发时文件名固定为 audio.wav，不用调用方给的名字。
    assert all(f"name-{SENTINEL}".encode() not in sent.content for sent in any_world.sent)
    [row] = any_world.rows()
    assert SENTINEL not in row.payload_json
    assert SENTINEL not in caplog.text
    assert all(SENTINEL not in repr(vars(record)) for record in caplog.records)


# --- 不落盘（§2.2、§6、§7） ---

_TEMPFILE_FACTORIES = (
    "TemporaryFile",
    "NamedTemporaryFile",
    "SpooledTemporaryFile",
    "TemporaryDirectory",
    "mkstemp",
    "mkdtemp",
)


def _record_tempfiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    created: list[str] = []
    for name in _TEMPFILE_FACTORIES:
        original = getattr(tempfile, name)

        def recording(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any):
            created.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(tempfile, name, recording)
    return created


async def _starlette_form(body: bytes) -> None:
    """The parser the design rules out: it spools files over 1 MB through tempfile."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": PATH,
        "query_string": b"",
        "headers": [
            (b"content-type", CONTENT_TYPE.encode()),
            (b"content-length", str(len(body)).encode()),
        ],
    }
    parsed = await Request(scope, Body(body, parts=16)).form()
    await parsed.close()


def test_sixteen_megabytes_of_audio_never_touch_a_temporary_file(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 160 秒、每秒 100,000 字节：16,000,044 字节的 WAV，在 5 分钟与 17 MB 之内。
    audio = samples.wav(160, rate=50_000)
    assert len(audio) >= 16_000_000
    body = audio_form(audio)
    with contextmanager(_build_world)(
        "sqlite",
        tmp_path,
        monkeypatch,
        ai_request_deadline_seconds=40.0,
        ai_provider_timeout_seconds=10.0,
    ) as world:
        raw = reply_bytes(usage={"type": "duration", "seconds": 160})
        world.respond = lambda request: httpx2.Response(200, content=raw)
        created = _record_tempfiles(monkeypatch)

        response = world.post(content=body)

        assert response.status_code == 200, response.text
        assert world.calls == 1
        assert created == []
        assert [payload["quantity"] for payload in payloads(world)] == ["160"]

        # 对照：同一份正文交给 Starlette 自带的表单解析，拦截记下了临时文件。
        asyncio.run(_starlette_form(body))
        assert created


# --- 直接调用路由函数：读取次数、名额、断开与取消 ---


def raw_request(
    app: FastAPI,
    receive: Body,
    *,
    key: tuple[str, str] = TENANT_A,
    length: int | None = -1,
    query: bytes = b"",
) -> Request:
    headers = dict(audio_headers(key))
    if length == -1:
        headers["content-length"] = str(sum(len(part) for part in receive.parts))
    elif length is not None:
        headers["content-length"] = str(length)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": PATH,
        "raw_path": PATH.encode(),
        "root_path": "",
        "query_string": query,
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "app": app,
    }
    return Request(scope, receive)


async def call(world: AudioWorld, receive: Body, **kwargs: Any) -> Response:
    return await openai_routes.openai_transcriptions(raw_request(world.app, receive, **kwargs))


def error_of(response: Response) -> tuple[int, str, str]:
    data = json.loads(response.body)
    return response.status_code, data["error"]["code"], response.headers["x-should-retry"]


class Gate:
    """Replace transcribe: count entries, hold every call until released."""

    def __init__(self) -> None:
        self.entered = 0
        self.release = asyncio.Event()
        self.arrived = asyncio.Event()

    async def __call__(
        self, request: Any, model: str, key: str | None, remaining: float, **kwargs: Any
    ) -> OpenAIReply:
        self.entered += 1
        self.arrived.set()
        await self.release.wait()
        return OpenAIReply(reply_bytes(), Decimal(2))

    async def wait_for(self, count: int) -> None:
        while self.entered < count:
            self.arrived.clear()
            await asyncio.wait_for(self.arrived.wait(), 5)


@pytest.mark.parametrize(
    ("key", "length", "expected"),
    [
        ((TENANT_A[0], "token-wrong"), 17 * 1024 * 1024, (401, "AI_AUTH_FAILED", "false")),
        (TENANT_A, None, (411, "LENGTH_REQUIRED", "false")),
        (TENANT_A, 17_825_793, (413, "PAYLOAD_TOO_LARGE", "false")),
    ],
    ids=["auth_failed_17mb", "length_required", "too_large"],
)
def test_rejections_before_the_body_never_read_it(
    world: AudioWorld, key: tuple[str, str], length: int | None, expected: tuple[int, str, str]
) -> None:
    receive = Body(audio_form())

    response = asyncio.run(call(world, receive, key=key, length=length))

    assert error_of(response) == expected
    data = json.loads(response.body)
    assert data["error"]["type"] == ERROR_TYPES[expected[0]]
    assert receive.reads == 0
    assert world.calls == 0


def test_the_request_limit_is_the_transcription_one(world: AudioWorld) -> None:
    world.app.state.settings.ai_transcription_max_request_bytes = 4096
    receive = Body(audio_form())

    response = asyncio.run(call(world, receive))

    # 30 MB 的 Anthropic 上限放得下这份正文，转写的上限放不下。
    assert error_of(response) == (413, "PAYLOAD_TOO_LARGE", "false")
    assert receive.reads == 0


def test_large_request_slots_are_shared_with_the_anthropic_address(world: AudioWorld) -> None:
    async def scenario() -> tuple[Response, Body]:
        release = asyncio.Event()
        held = asyncio.Event()
        count = 0

        async def holder() -> None:
            nonlocal count
            async with world.runtime.large_requests.hold(LARGE + 1):
                count += 1
                if count == 2:
                    held.set()
                await release.wait()

        holders = [asyncio.create_task(holder()) for _ in range(2)]
        await asyncio.wait_for(held.wait(), 5)
        receive = Body(audio_form())
        response = await call(world, receive)
        release.set()
        await asyncio.gather(*holders)
        return response, receive

    response, receive = asyncio.run(scenario())

    assert error_of(response) == (503, "AI_BUSY", "true")
    assert receive.reads == 0
    assert world.calls == 0
    assert world.runtime.large_requests.available == 2


def test_a_caller_disconnect_does_not_cancel_the_openai_call(
    world: AudioWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> Response:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.openai_routes.transcribe", gate)
        outer = asyncio.create_task(call(world, Body(audio_form())))
        await gate.wait_for(1)
        [inner] = list(openai_routes._in_flight)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        gate.release.set()
        return await inner

    response = asyncio.run(scenario())

    assert response.status_code == 200
    assert [row.status for row in world.rows()] == [AiUsageOutboxStatus.PENDING]
    assert world.runtime.large_requests.available == 2
    assert openai_routes._in_flight == set()


def test_cancelling_the_task_during_the_openai_call_is_result_unknown(
    world: AudioWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.openai_routes.transcribe", gate)
        outer = asyncio.create_task(call(world, Body(audio_form())))
        await gate.wait_for(1)
        # 停机时任务本身被取消，而不只是外层。
        for task in list(openai_routes._in_flight):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

    asyncio.run(scenario())

    assert critical_codes(caplog, openai_routes.RESULT_UNKNOWN_LOG) == [openai_routes.CANCELLED]
    assert world.rows() == []
    assert world.runtime.large_requests.available == 2
    assert openai_routes._in_flight == set()
