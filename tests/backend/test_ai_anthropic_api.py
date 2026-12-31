"""The standard interface `POST /anthropic/v1/messages` (设计闸门 #911 v7 §2.1–§2.6, §7).

真实的鉴权、状态、模型目录与 outbox 写入；Anthropic 在 transport 层造假，不调用真实的
Anthropic。§2.3 应用一侧的每一行各有用例，断言状态、`code`、`x-should-retry` 与供应商
调用次数。MySQL 那一半在 `BILLING_TEST_DATABASE_URL` 未设置时 skip。

「没有读过请求体」「时限预算」「大请求名额」「断开与取消」几组直接调用路由函数，
请求体由一个记录读取次数、可以放慢的 `receive` 提供。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request
from starlette.responses import Response
from test_ai_messages_api import (
    HAIKU,
    LONG_PROMPT,
    MODEL,
    REVOKED,
    TENANT_A,
    TENANT_B,
    Blocker,
    Party,
    _add_model,
    _clean,
    _drain,
    _engine,
    _seed,
    integration_settings,
    key_headers,
)

from app.ai_api import anthropic_routes
from app.ai_api.access import resolve_model
from app.ai_api.anthropic_provider import (
    NON_STANDARD_SERVICE_TIER,
    NON_STANDARD_SPEED,
    ONE_HOUR_CACHE,
    SERVER_TOOL_USE,
    AnthropicReply,
    send_message,
)
from app.ai_api.database import AiDatabaseExecutor, create_ai_session_factory
from app.ai_api.held import HeldBuffer
from app.ai_api.large_requests import LargeRequestSlots
from app.ai_api.outbox import AiUsageOutbox, AiUsageOutboxStatus
from app.ai_api.routes import AiRuntime, _read_limits
from app.main import create_app
from app.models.tenancy import AccountStatus, Tenant

PATH = "/anthropic/v1/messages"
FEATURE = "customer_service.reply"
SENTINEL = "sentinel-aih-281"
# 测试里的大请求阈值：几 KB 的正文就算大请求。
LARGE = 1024
ERROR_TYPES = {
    "AI_AUTH_FAILED": "authentication_error",
    "AI_SERVICE_BLOCKED": "permission_error",
    "MODEL_NOT_ALLOWED": "invalid_request_error",
    "VALIDATION_ERROR": "invalid_request_error",
    "LENGTH_REQUIRED": "invalid_request_error",
    "PAYLOAD_TOO_LARGE": "request_too_large",
    "AI_BUSY": "overloaded_error",
    "AI_PROVIDER_RATE_LIMITED": "rate_limit_error",
    "AI_PROVIDER_UNAVAILABLE": "api_error",
    "AI_PROVIDER_RESULT_UNKNOWN": "api_error",
    "AI_PROVIDER_TIMEOUT": "timeout_error",
    "PROVIDER_REJECTED_REQUEST": "invalid_request_error",
    "AI_PROVIDER_NOT_CONFIGURED": "api_error",
    "AI_STORE_UNAVAILABLE": "api_error",
    "AI_USAGE_NOT_PERSISTED": "api_error",
    "INTERNAL_ERROR": "api_error",
}


def std_body(**overrides: object) -> dict[str, Any]:
    value: dict[str, Any] = {
        "model": MODEL,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "prompt-text"}],
    }
    value.update(overrides)
    return value


def std_headers(key: tuple[str, str] = TENANT_A) -> dict[str, str]:
    return {
        "X-Api-Key": key[1],
        "X-Acuven-Client-Id": key[0],
        "anthropic-version": "2023-06-01",
        "X-Acuven-Feature": FEATURE,
    }


def reply_document(**overrides: object) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": "answer"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 4,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }
    value.update(overrides)
    return value


def reply_bytes(**overrides: object) -> bytes:
    # 不寻常的分隔符：成功时的正文要逐字节等于供应商的应答。
    return json.dumps(reply_document(**overrides), separators=(" ,", " : ")).encode()


def ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=reply_bytes())


@dataclass
class StdWorld:
    app: FastAPI
    client: TestClient
    factory: sessionmaker[Session]
    runtime: AiRuntime
    a: Party
    b: Party
    # 每次调用 send_message 记下的时限；长度就是供应商调用次数。
    budgets: list[float] = field(default_factory=list)
    sent: list[httpx2.Request] = field(default_factory=list)
    respond: Callable[[httpx2.Request], Any] = field(default=ok)

    @property
    def calls(self) -> int:
        return len(self.budgets)

    def post(
        self,
        key: tuple[str, str] = TENANT_A,
        *,
        body: dict[str, Any] | None = None,
        raw: bytes | None = None,
        headers: dict[str, str | None] | None = None,
        extra: list[tuple[str, str]] | None = None,
        params: Any = None,
        path: str = PATH,
    ):
        merged: dict[str, str | None] = {**std_headers(key), **(headers or {})}
        items = [(name, value) for name, value in merged.items() if value is not None]
        content = raw if raw is not None else json.dumps(body or std_body()).encode()
        return self.client.post(
            path, headers=[*items, *(extra or [])], content=content, params=params
        )

    def rows(self) -> list[AiUsageOutbox]:
        with self.factory() as session:
            return list(session.scalars(select(AiUsageOutbox).order_by(AiUsageOutbox.id)))


def _slots(settings: Any) -> LargeRequestSlots:
    return LargeRequestSlots(
        threshold_bytes=settings.ai_standard_large_request_bytes,
        slots=settings.ai_standard_large_request_slots,
        wait_seconds=settings.ai_standard_large_request_wait_seconds,
    )


def _build_world(kind: str, tmp_path, monkeypatch, **overrides: object) -> Iterator[StdWorld]:
    """Deadline 8 s, read 2 s, write 5 s: the provider must answer within 3 s of the headers."""
    settings = integration_settings(
        tmp_path,
        ai_standard_large_request_bytes=LARGE,
        ai_standard_large_request_wait_seconds=0.3,
        **overrides,
    )
    engine = _engine(kind, monkeypatch)
    factory = create_ai_session_factory(engine)
    a, b = _seed(factory)
    application = create_app(settings)
    runtime = AiRuntime(
        engine=engine,
        session_factory=factory,
        executor=AiDatabaseExecutor(
            threads=settings.ai_db_threads, queue_max=settings.ai_db_queue_max
        ),
        held_buffer=HeldBuffer(10),
        key_file=settings.ai_anthropic_key_file,
        large_requests=_slots(settings),
    )
    application.state.engine = engine
    application.state.session_factory = factory
    application.state.ai_runtime = runtime
    client = TestClient(application, raise_server_exceptions=False)
    world = StdWorld(application, client, factory, runtime, a, b)

    async def transport(request: httpx2.Request) -> httpx2.Response:
        world.sent.append(request)
        result = world.respond(request)
        return await result if inspect.isawaitable(result) else result

    async def send(body: bytes, key: str | None, remaining: float, **kwargs: Any):
        world.budgets.append(remaining)
        return await send_message(body, key, remaining, transport=httpx2.MockTransport(transport))

    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", send)
    # 默认 5 秒放不进 3 秒的供应商预算；用例需要时再改。
    monkeypatch.setattr("app.ai_api.anthropic_routes.MIN_PROVIDER_SECONDS", 0.5)
    try:
        yield world
    finally:
        runtime.executor.shutdown()
        _clean(engine, [a, b])
        engine.dispose()


@pytest.fixture
def world(tmp_path, monkeypatch) -> Iterator[StdWorld]:
    yield from _build_world("sqlite", tmp_path, monkeypatch)


@pytest.fixture(params=["sqlite", "mysql"])
def any_world(request, tmp_path, monkeypatch) -> Iterator[StdWorld]:
    yield from _build_world(request.param, tmp_path, monkeypatch)


def assert_error(response, status: int, code: str, retry: bool) -> dict[str, Any]:
    assert response.status_code == status, response.text
    data = response.json()
    assert set(data) == {"type", "error", "request_id"}
    assert data["type"] == "error"
    assert set(data["error"]) == {"type", "code", "message"}
    assert data["error"]["code"] == code
    assert data["error"]["type"] == ERROR_TYPES[code]
    assert response.headers["x-should-retry"] == ("true" if retry else "false")
    request_id = response.headers["X-Acuven-Request-Id"]
    assert data["request_id"] == request_id
    # 本路由自己的编号，不是中间件的 X-Request-ID。
    assert request_id != response.headers.get("X-Request-ID")
    return data


def payloads(world: StdWorld) -> list[dict[str, Any]]:
    return [json.loads(row.payload_json) for row in world.rows()]


# --- 成功 ---


def test_success_returns_provider_bytes_and_writes_one_row(any_world: StdWorld) -> None:
    raw = reply_bytes()
    any_world.respond = lambda request: httpx2.Response(200, content=raw)

    response = any_world.post(
        body=std_body(model="claude-x"),
        headers={
            "X-Acuven-Conversation-Id": "conv-1",
            "anthropic-beta": "structured-outputs-2025-12-15",
            "X-Request-ID": "caller-request-id",
        },
    )

    assert response.status_code == 200
    assert response.content == raw
    assert response.headers["content-type"] == "application/json"
    request_id = response.headers["X-Acuven-Request-Id"]
    assert request_id != response.headers["X-Request-ID"]
    assert any_world.calls == 1
    [sent] = any_world.sent
    # 转发的是按目录解析后的模型；Hub 只写自己的三个业务头，beta 头与 X-Acuven-* 不转发。
    assert json.loads(sent.content) == std_body(model=MODEL)
    assert sent.headers["x-api-key"] == "provider-test-key"
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert "anthropic-beta" not in sent.headers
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
    assert (payload["feature"], payload["model"], payload["conversation_id"]) == (
        FEATURE,
        MODEL,
        "conv-1",
    )
    assert (payload["input_tokens"], payload["output_tokens"]) == (10, 4)


def test_without_conversation_header_the_payload_has_no_conversation(world: StdWorld) -> None:
    assert world.post().status_code == 200
    assert "conversation_id" not in payloads(world)[0]


def test_long_prompts_report_the_billing_code_through_the_shared_rule(world: StdWorld) -> None:
    _add_model(world, HAIKU, "claude-haiku-latest")  # type: ignore[arg-type]
    dated = "claude-haiku-5-5-20261201"
    usage = {"input_tokens": 60_000, "output_tokens": 4, "cache_read_input_tokens": 40_001}
    world.respond = lambda request: httpx2.Response(
        200, content=reply_bytes(model=dated, usage=usage)
    )

    response = world.post(body=std_body(model="claude-haiku-latest"))

    assert response.status_code == 200
    assert json.loads(world.sent[0].content)["model"] == HAIKU
    assert payloads(world)[0]["model"] == LONG_PROMPT


# --- 地址与查询参数（§2.1、§7） ---


@pytest.mark.parametrize(
    ("params", "status"),
    [({"beta": "true"}, 200), ({"beta": "false"}, 400), ({"foo": "1"}, 400)],
    ids=["beta_true", "beta_false", "other"],
)
def test_query_parameters(world: StdWorld, params: dict[str, str], status: int) -> None:
    response = world.post(params=params)

    if status == 200:
        assert response.status_code == 200
        assert world.calls == 1
    else:
        data = assert_error(response, 400, "VALIDATION_ERROR", False)
        assert data["error"]["message"] == "Invalid request field: query."
        assert world.calls == 0


@pytest.mark.parametrize("path", ["/anthropic/v1/complete", "/anthropic/v1/messages/batches"])
def test_other_paths_under_anthropic_are_404(world: StdWorld, path: str) -> None:
    assert world.post(path=path).status_code == 404
    assert world.calls == 0


# --- §2.3 应用一侧的每一行 ---


@pytest.mark.parametrize(
    ("headers", "extra"),
    [
        ({"X-Api-Key": None}, []),
        ({"X-Acuven-Client-Id": None}, []),
        ({"X-Api-Key": "token-wrong"}, []),
        ({"X-Api-Key": REVOKED[1], "X-Acuven-Client-Id": REVOKED[0]}, []),
        # 甲的密钥配乙的客户端编号。
        ({"X-Acuven-Client-Id": TENANT_B[0]}, []),
        ({"X-Api-Key": None, "Authorization": f"Bearer {TENANT_A[1]}"}, []),
        ({}, [("X-Acuven-Client-Id", TENANT_B[0])]),
        ({}, [("X-Api-Key", TENANT_B[1])]),
        # 先鉴权：请求头同样不合规时仍是 401。
        ({"X-Api-Key": "token-wrong", "anthropic-version": "2099-01-01"}, []),
    ],
    ids=[
        "no_key",
        "no_client_id",
        "wrong_key",
        "revoked",
        "a_key_b_client",
        "bearer_only",
        "second_client_id",
        "second_key",
        "auth_before_headers",
    ],
)
def test_auth_failed(world: StdWorld, headers: dict[str, str | None], extra) -> None:
    response = world.post(headers=headers, extra=extra)

    assert_error(response, 401, "AI_AUTH_FAILED", False)
    assert world.calls == 0
    assert world.rows() == []


def test_service_blocked(world: StdWorld) -> None:
    with world.factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == world.a.tenant_id)
            .values(account_status=AccountStatus.DISABLED)
        )

    assert_error(world.post(), 403, "AI_SERVICE_BLOCKED", False)
    assert world.calls == 0
    # 另一个项目不受影响。
    assert world.post(TENANT_B).status_code == 200


@pytest.mark.parametrize("model", ["claude-retired", "claude-unknown", "claude-old"])
def test_model_not_allowed(world: StdWorld, model: str) -> None:
    assert_error(world.post(body=std_body(model=model)), 400, "MODEL_NOT_ALLOWED", False)
    assert world.calls == 0
    assert world.rows() == []


@pytest.mark.parametrize(
    ("body", "headers", "path"),
    [
        (std_body(temperature=0.5), {}, "*"),
        (std_body(stream=True), {}, "stream"),
        (std_body(metadata={"user_id": SENTINEL}), {}, "*"),
        (std_body(max_tokens=16_001), {}, "max_tokens"),
        (std_body(), {"anthropic-version": "2099-01-01"}, "anthropic-version"),
        (std_body(), {"anthropic-beta": "files-api-2025-04-14"}, "anthropic-beta"),
        (std_body(), {"X-Acuven-Feature": None}, "x-acuven-feature"),
        (std_body(), {"X-Acuven-Conversation-Id": "has space"}, "x-acuven-conversation-id"),
    ],
    ids=[
        "temperature",
        "stream",
        "metadata",
        "max_tokens",
        "version",
        "beta",
        "no_feature",
        "bad_conversation",
    ],
)
def test_validation_error(
    world: StdWorld, body: dict[str, Any], headers: dict[str, str | None], path: str
) -> None:
    response = world.post(body=body, headers=headers)

    data = assert_error(response, 400, "VALIDATION_ERROR", False)
    assert data["error"]["message"] == f"Invalid request field: {path}."
    assert SENTINEL not in response.text
    assert world.calls == 0


def test_max_tokens_at_the_default_limit_is_forwarded(world: StdWorld) -> None:
    sent: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return ok(request)

    world.respond = respond

    assert world.post(body=std_body(max_tokens=16_000)).status_code == 200
    assert [body["max_tokens"] for body in sent] == [16_000]


def test_body_that_is_not_json_is_a_validation_error(world: StdWorld) -> None:
    assert_error(world.post(raw=b"not json"), 400, "VALIDATION_ERROR", False)
    assert world.calls == 0


def test_provider_rate_limited_returns_retry_after(
    world: StdWorld, caplog: pytest.LogCaptureFixture
) -> None:
    world.respond = lambda request: httpx2.Response(429, headers={"retry-after": "7"})

    response = world.post()

    assert_error(response, 429, "AI_PROVIDER_RATE_LIMITED", True)
    assert response.headers["retry-after"] == "7"
    assert world.calls == 1
    assert world.rows() == []
    [record] = [
        r for r in caplog.records if r.getMessage() == anthropic_routes.PROVIDER_RATE_LIMITED_LOG
    ]
    assert record.levelno == logging.WARNING
    assert record.project_public_id == world.a.project_public_id


def _error_json(error_type: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": error_type, "message": SENTINEL}}


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx2.Response(529, json=_error_json("overloaded_error")),
        lambda request: httpx2.Response(500, json=_error_json("api_error")),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError("refused", request=request)),
    ],
    ids=["529", "500", "connect"],
)
def test_provider_unavailable_is_retryable(world: StdWorld, respond) -> None:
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
        lambda request: httpx2.Response(200, json={"model": MODEL, "content": []}),
        lambda request: httpx2.Response(200, content=b"<html>" + SENTINEL.encode()),
        lambda request: httpx2.Response(502, content=b"bad gateway"),
    ],
    ids=["dropped_after_send", "no_usage", "not_json", "proxy_5xx"],
)
def test_result_unknown_is_not_retried_and_raises_a_critical(
    world: StdWorld, respond, caplog: pytest.LogCaptureFixture
) -> None:
    world.respond = respond

    response = world.post()

    assert_error(response, 502, "AI_PROVIDER_RESULT_UNKNOWN", False)
    assert SENTINEL not in response.text
    assert world.calls == 1
    assert world.rows() == []
    [record] = [r for r in caplog.records if r.getMessage() == anthropic_routes.RESULT_UNKNOWN_LOG]
    assert record.levelno == logging.CRITICAL
    assert (record.ai_request_id, record.code) == (
        response.headers["X-Acuven-Request-Id"],
        "AI_PROVIDER_RESULT_UNKNOWN",
    )
    assert (record.tenant_public_id, record.project_public_id) == (
        world.a.tenant_public_id,
        world.a.project_public_id,
    )
    assert (record.feature, record.model) == (FEATURE, MODEL)


async def _hang(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(30)
    return ok(request)


def test_provider_timeout_is_not_retried(world: StdWorld, caplog: pytest.LogCaptureFixture) -> None:
    world.app.state.settings.ai_provider_timeout_seconds = 0.6
    world.respond = _hang

    started = time.monotonic()
    response = world.post()

    assert time.monotonic() - started < 0.6 + 2.0
    assert_error(response, 504, "AI_PROVIDER_TIMEOUT", False)
    assert world.budgets == [0.6]
    assert world.rows() == []
    codes = [
        r.code for r in caplog.records if r.getMessage() == anthropic_routes.RESULT_UNKNOWN_LOG
    ]
    assert codes == ["AI_PROVIDER_TIMEOUT"]


def test_provider_rejected_request_carries_only_the_error_type(world: StdWorld) -> None:
    world.respond = lambda request: httpx2.Response(400, json=_error_json("invalid_request_error"))

    response = world.post()

    data = assert_error(response, 400, "PROVIDER_REJECTED_REQUEST", False)
    assert data["error"]["message"] == "Provider rejected request: invalid_request_error."
    assert SENTINEL not in response.text
    assert world.calls == 1


def test_missing_hub_key_is_not_configured_before_the_provider(world: StdWorld) -> None:
    world.runtime._key = None

    assert_error(world.post(), 503, "AI_PROVIDER_NOT_CONFIGURED", False)
    assert world.calls == 0


def test_refused_hub_key_is_not_configured(world: StdWorld) -> None:
    world.respond = lambda request: httpx2.Response(401, json=_error_json("authentication_error"))

    assert_error(world.post(), 503, "AI_PROVIDER_NOT_CONFIGURED", False)
    assert world.calls == 1


def _raise(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("database down")


@pytest.mark.parametrize("target", ["authenticate", "resolve_model"])
def test_store_unavailable_is_retryable(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    monkeypatch.setattr(f"app.ai_api.anthropic_routes.{target}", _raise)

    assert_error(world.post(), 503, "AI_STORE_UNAVAILABLE", True)
    assert world.calls == 0


def test_hung_model_lookup_uses_the_auth_limit(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = world.app.state.settings
    # 读时限 1.0 秒（鉴权与查模型共用），写时限 2.4 秒。
    settings.ai_db_pool_timeout_seconds = 0.3
    settings.ai_db_connect_timeout_seconds = 0.3
    settings.ai_db_rw_timeout_seconds = 0.4
    blocker = Blocker(resolve_model)
    monkeypatch.setattr("app.ai_api.anthropic_routes.resolve_model", blocker)
    try:
        started = time.monotonic()
        response = world.post()
        elapsed = time.monotonic() - started
    finally:
        blocker.release.set()

    assert_error(response, 503, "AI_STORE_UNAVAILABLE", True)
    assert 1.0 <= elapsed < 1.0 + 2.0
    assert world.calls == 0
    _drain(world)  # type: ignore[arg-type]


def test_missing_runtime_is_store_unavailable(world: StdWorld) -> None:
    world.app.state.ai_runtime = None

    assert_error(world.post(), 503, "AI_STORE_UNAVAILABLE", True)
    assert world.calls == 0


def test_usage_not_persisted_is_not_retried(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float] = []

    async def not_persisted(*args: Any, **kwargs: Any) -> str:
        limits.append(kwargs["timeout_seconds"])
        held = args[3]
        assert held.ai_request_id == held.payload["request_id"]
        assert held.payload["feature"] == FEATURE
        return "unknown"

    monkeypatch.setattr("app.ai_api.anthropic_routes.persist_usage", not_persisted)

    response = world.post()

    data = assert_error(response, 503, "AI_USAGE_NOT_PERSISTED", False)
    assert world.calls == 1
    _, write_limit = _read_limits(world.app.state.settings)
    assert limits == [write_limit]
    assert data["request_id"] == response.headers["X-Acuven-Request-Id"]


def test_unexpected_exception_is_500_without_retry(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(params: Any) -> None:
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr("app.ai_api.anthropic_routes.validate_query", broken)

    response = world.post()

    assert_error(response, 500, "INTERNAL_ERROR", False)
    assert SENTINEL not in response.text
    assert all(SENTINEL not in repr(vars(record)) for record in caplog.records)
    assert world.calls == 0


def test_other_endpoints_keep_their_error_envelope(world: StdWorld) -> None:
    response = world.client.post("/v1/messages", headers={}, json={})

    assert response.status_code == 422
    assert set(response.json()) >= {"success", "data", "error", "request_id"}
    assert "x-should-retry" not in response.headers


# --- 应答核对（§2.4、§7） ---


def test_response_audit_returns_and_meters_with_one_critical_per_finding(
    world: StdWorld, caplog: pytest.LogCaptureFixture
) -> None:
    usage = {
        "input_tokens": 10,
        "output_tokens": 4,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 3},
        "server_tool_use": {"web_search_requests": 1},
        "service_tier": "priority",
        "speed": "fast",
    }
    raw = reply_bytes(usage=usage)
    world.respond = lambda request: httpx2.Response(200, content=raw)

    response = world.post()

    assert response.status_code == 200
    assert response.content == raw
    assert len(world.rows()) == 1
    records = [r for r in caplog.records if r.getMessage() == anthropic_routes.RESPONSE_AUDIT_LOG]
    assert {r.levelno for r in records} == {logging.CRITICAL}
    assert sorted(r.code for r in records) == sorted(
        [ONE_HOUR_CACHE, SERVER_TOOL_USE, NON_STANDARD_SERVICE_TIER, NON_STANDARD_SPEED]
    )
    assert {r.ai_request_id for r in records} == {response.headers["X-Acuven-Request-Id"]}


# --- SDK 重试次数（§2.0） ---


@pytest.mark.parametrize(("value", "logged"), [("2", 2), ("0", 0), ("-1", None), ("x", None)])
def test_sdk_retry_count_is_logged_when_it_is_a_non_negative_integer(
    world: StdWorld, caplog: pytest.LogCaptureFixture, value: str, logged: int | None
) -> None:
    caplog.set_level(logging.INFO, logger="app.ai_api.anthropic_routes")

    assert world.post(headers={"x-stainless-retry-count": value}).status_code == 200

    records = [r for r in caplog.records if r.getMessage() == anthropic_routes.SDK_RETRY_LOG]
    if logged is None:
        assert records == []
    else:
        [record] = records
        assert record.levelno == logging.INFO
        assert (record.retry_count, record.project_public_id) == (
            logged,
            world.a.project_public_id,
        )


# --- 计价代码不可直接调用（§2.4、§7） ---


@pytest.mark.parametrize(
    ("code", "alias", "requested"),
    [
        (LONG_PROMPT, None, LONG_PROMPT),
        (LONG_PROMPT, "claude-long-alias", "claude-long-alias"),
        (HAIKU, LONG_PROMPT, LONG_PROMPT),
    ],
    ids=["code", "alias-to-code", "code-as-alias"],
)
def test_billing_only_codes_cannot_be_requested_on_either_interface(
    any_world: StdWorld, code: str, alias: str | None, requested: str
) -> None:
    _add_model(any_world, code, *([alias] if alias else []))  # type: ignore[arg-type]

    standard = any_world.post(body=std_body(model=requested))
    legacy = any_world.client.post(
        "/v1/messages",
        headers=key_headers(TENANT_A),
        json={
            "feature": FEATURE,
            "model": requested,
            "messages": [{"role": "user", "content": "x"}],
            "max_tokens": 10,
        },
    )

    assert_error(standard, 400, "MODEL_NOT_ALLOWED", False)
    assert legacy.json()["error"]["code"] == "MODEL_NOT_ALLOWED"
    assert any_world.calls == 0
    assert any_world.rows() == []


# --- 租户越权（INV-8、§7） ---


def test_identifiers_of_another_tenant_in_headers_do_not_move_the_usage(
    any_world: StdWorld,
) -> None:
    b = any_world.b
    response = any_world.post(
        headers={
            "X-Acuven-Tenant-Id": b.tenant_public_id,
            "X-Acuven-Project-Id": b.project_public_id,
            "X-Request-ID": b.project_public_id,
        }
    )

    assert response.status_code == 200
    [row] = any_world.rows()
    assert (row.tenant_id, row.project_id) == (any_world.a.tenant_id, any_world.a.project_id)
    payload = json.loads(row.payload_json)
    assert (payload["tenant_id"], payload["project_id"]) == (
        any_world.a.tenant_public_id,
        any_world.a.project_public_id,
    )
    assert b.tenant_public_id not in row.payload_json
    assert b.project_public_id not in row.payload_json


@pytest.mark.parametrize("field_name", ["tenant_id", "project_id", "metadata"])
def test_identifiers_of_another_tenant_in_the_body_are_400(
    world: StdWorld, field_name: str
) -> None:
    value: Any = world.b.tenant_public_id
    if field_name == "metadata":
        value = {"user_id": world.b.tenant_public_id}

    response = world.post(body=std_body(**{field_name: value}))

    assert_error(response, 400, "VALIDATION_ERROR", False)
    assert world.b.tenant_public_id not in response.text
    assert world.calls == 0
    assert world.rows() == []


def test_each_key_writes_only_its_own_rows(world: StdWorld) -> None:
    assert world.post(TENANT_A).status_code == 200
    assert world.post(TENANT_B, headers={"X-Acuven-Feature": "booking.reply"}).status_code == 200

    assert [(row.tenant_id, row.feature) for row in world.rows()] == [
        (world.a.tenant_id, FEATURE),
        (world.b.tenant_id, "booking.reply"),
    ]


# --- 内容泄漏（INV-9、§6、§7） ---


def test_content_never_lands(any_world: StdWorld, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    content = std_body(
        system=f"system-{SENTINEL}",
        messages=[{"role": "user", "content": f"prompt-{SENTINEL}"}],
    )
    responses = []
    output = reply_bytes(content=[{"type": "text", "text": f"output-{SENTINEL}"}])

    any_world.respond = lambda request: httpx2.Response(200, content=output)
    responses.append(any_world.post(body=content))
    responses.append(any_world.post(body={**content, SENTINEL: SENTINEL}))
    responses.append(any_world.post(body={**content, "tools": [{"type": SENTINEL}]}))
    any_world.respond = lambda request: httpx2.Response(500, text=f"upstream-{SENTINEL}")
    responses.append(any_world.post(body=content))
    any_world.respond = lambda request: httpx2.Response(
        400, json=_error_json("invalid_request_error")
    )
    responses.append(any_world.post(body=content))
    any_world.respond = lambda request: httpx2.Response(200, content=f"{SENTINEL}".encode())
    responses.append(any_world.post(body=content))

    assert [response.status_code for response in responses] == [200, 400, 400, 502, 400, 502]
    assert f"output-{SENTINEL}" in responses[0].text
    assert all(SENTINEL not in response.text for response in responses[1:])
    assert all(SENTINEL not in json.dumps(dict(response.headers)) for response in responses)
    [row] = any_world.rows()
    assert SENTINEL not in row.payload_json
    assert SENTINEL not in caplog.text
    assert all(SENTINEL not in repr(vars(record)) for record in caplog.records)


# --- 直接调用路由函数：读取次数、时限预算、名额、断开与取消 ---


class Body:
    """ASGI `receive` that counts reads and can deliver the body slowly."""

    def __init__(self, data: bytes, *, parts: int = 1, delay: float = 0.0) -> None:
        size = max(1, -(-len(data) // parts))
        self.parts = [data[i : i + size] for i in range(0, len(data), size)] or [b""]
        self.delay = delay
        self.reads = 0

    async def __call__(self) -> dict[str, Any]:
        self.reads += 1
        if self.reads > len(self.parts):
            await asyncio.Event().wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        return {
            "type": "http.request",
            "body": self.parts[self.reads - 1],
            "more_body": self.reads < len(self.parts),
        }


def encoded(**overrides: object) -> bytes:
    return json.dumps(std_body(**overrides)).encode()


def large_body() -> bytes:
    return encoded(system="x" * (2 * LARGE))


def raw_request(
    app: FastAPI,
    receive: Body,
    *,
    key: tuple[str, str] = TENANT_A,
    length: int | None = -1,
) -> Request:
    headers = dict(std_headers(key))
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
        "query_string": b"",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
        "app": app,
    }
    return Request(scope, receive)


async def call(world: StdWorld, receive: Body, **kwargs: Any) -> Response:
    return await anthropic_routes.anthropic_messages(raw_request(world.app, receive, **kwargs))


def error_of(response: Response) -> tuple[int, str, str]:
    data = json.loads(response.body)
    return response.status_code, data["error"]["code"], response.headers["x-should-retry"]


class Gate:
    """Replace send_message: count entries, hold every call until released."""

    def __init__(self) -> None:
        self.entered = 0
        self.release = asyncio.Event()
        self.arrived = asyncio.Event()

    async def __call__(self, body: bytes, key: str | None, remaining: float) -> AnthropicReply:
        self.entered += 1
        self.arrived.set()
        await self.release.wait()
        return AnthropicReply(reply_bytes(), MODEL, 10, 4, 0, 0, ())

    async def wait_for(self, count: int) -> None:
        while self.entered < count:
            self.arrived.clear()
            await asyncio.wait_for(self.arrived.wait(), 5)


@pytest.mark.parametrize(
    ("key", "length", "expected"),
    [
        ((TENANT_A[0], "token-wrong"), 20 * 1024 * 1024, (401, "AI_AUTH_FAILED", "false")),
        (TENANT_A, None, (411, "LENGTH_REQUIRED", "false")),
        (TENANT_A, 31_457_281, (413, "PAYLOAD_TOO_LARGE", "false")),
    ],
    ids=["auth_failed_20mb", "length_required", "too_large"],
)
def test_rejections_before_the_body_never_read_it(
    world: StdWorld, key: tuple[str, str], length: int | None, expected: tuple[int, str, str]
) -> None:
    receive = Body(encoded())

    response = asyncio.run(call(world, receive, key=key, length=length))

    assert error_of(response) == expected
    assert receive.reads == 0
    assert world.calls == 0


def test_three_large_requests_at_once_the_third_is_busy_and_slots_come_back(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> tuple[list[Response], Response, Body, Gate]:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", gate)
        first = [asyncio.create_task(call(world, Body(large_body()))) for _ in range(2)]
        await gate.wait_for(2)
        third_body = Body(large_body())
        third = await call(world, third_body)
        gate.release.set()
        return list(await asyncio.gather(*first)), third, third_body, gate

    first, third, third_body, gate = asyncio.run(scenario())

    assert [response.status_code for response in first] == [200, 200]
    assert error_of(third) == (503, "AI_BUSY", "true")
    assert third_body.reads == 0
    assert gate.entered == 2
    assert world.runtime.large_requests.available == 2
    assert len(world.rows()) == 2
    [record] = [r for r in caplog.records if r.getMessage() == anthropic_routes.BUSY_LOG]
    assert record.levelno == logging.WARNING
    assert record.project_public_id == world.a.project_public_id


def test_small_requests_do_not_wait_for_large_slots(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> Response:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", gate)
        large = [asyncio.create_task(call(world, Body(large_body()))) for _ in range(2)]
        await gate.wait_for(2)
        small = asyncio.create_task(call(world, Body(encoded())))
        await gate.wait_for(3)
        gate.release.set()
        await asyncio.gather(*large)
        return await small

    assert asyncio.run(scenario()).status_code == 200


def test_an_exception_in_the_provider_call_returns_the_slot(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", broken)

    response = asyncio.run(call(world, Body(large_body())))

    assert error_of(response) == (500, "INTERNAL_ERROR", "false")
    assert world.runtime.large_requests.available == 2


def test_budget_after_slow_body_and_slot_wait_is_the_remaining_time(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = world.app.state.settings
    settings.ai_provider_timeout_seconds = 10.0
    world.runtime.large_requests = LargeRequestSlots(
        threshold_bytes=LARGE, slots=1, wait_seconds=2.0
    )
    _, write_limit = _read_limits(settings)
    provider_window = settings.ai_request_deadline_seconds - write_limit
    sent_at: list[float] = []
    recorded_send = anthropic_routes.send_message

    async def timed(body: bytes, key: str | None, remaining: float, **kwargs: Any):
        sent_at.append(time.monotonic())
        return await recorded_send(body, key, remaining)

    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", timed)

    async def scenario() -> tuple[Response, float]:
        async def holder() -> None:
            async with world.runtime.large_requests.hold(LARGE + 1):
                await asyncio.sleep(0.6)

        holding = asyncio.create_task(holder())
        await asyncio.sleep(0)
        started = time.monotonic()
        response = await call(world, Body(large_body(), parts=3, delay=0.3))
        await holding
        return response, started

    response, started = asyncio.run(scenario())

    assert response.status_code == 200
    [budget] = world.budgets
    [sent] = sent_at
    elapsed = sent - started
    # 等名额 0.6 秒、读正文 0.9 秒都从总时限里扣。
    assert elapsed >= 0.6 + 0.9 - 0.05
    assert budget == pytest.approx(provider_window - elapsed, abs=0.1)
    assert budget < settings.ai_provider_timeout_seconds
    assert elapsed + budget + write_limit <= settings.ai_request_deadline_seconds + 0.1


def test_a_body_too_slow_for_the_deadline_is_busy_without_provider(world: StdWorld) -> None:
    settings = world.app.state.settings
    # 供应商要在收到请求头后 1 秒内答完；减去最少 0.5 秒，读正文只有 0.5 秒。
    _, write_limit = _read_limits(settings)
    settings.ai_request_deadline_seconds = write_limit + 1.0

    started = time.monotonic()
    response = asyncio.run(call(world, Body(encoded(), parts=2, delay=1.0)))
    elapsed = time.monotonic() - started

    assert error_of(response) == (503, "AI_BUSY", "true")
    assert 0.5 <= elapsed < 0.5 + 2.0
    assert world.calls == 0
    assert world.runtime.large_requests.available == 2


def test_too_little_time_left_is_busy_before_reading(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.ai_api.anthropic_routes.MIN_PROVIDER_SECONDS", 5.0)
    receive = Body(encoded())

    response = asyncio.run(call(world, receive))

    # 默认的 5 秒放不进这里 3 秒的供应商窗口。
    assert error_of(response) == (503, "AI_BUSY", "true")
    assert receive.reads == 0
    assert world.calls == 0


def test_a_caller_disconnect_does_not_cancel_the_provider_call(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> Response:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", gate)
        outer = asyncio.create_task(call(world, Body(large_body())))
        await gate.wait_for(1)
        [inner] = list(anthropic_routes._in_flight)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        gate.release.set()
        return await inner

    response = asyncio.run(scenario())

    assert response.status_code == 200
    assert [row.status for row in world.rows()] == [AiUsageOutboxStatus.PENDING]
    assert world.runtime.large_requests.available == 2
    assert anthropic_routes._in_flight == set()


def test_cancelling_the_task_during_the_provider_call_is_result_unknown(
    world: StdWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        gate = Gate()
        monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", gate)
        outer = asyncio.create_task(call(world, Body(large_body())))
        await gate.wait_for(1)
        # 停机时任务本身被取消，而不只是外层。
        for task in list(anthropic_routes._in_flight):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer

    asyncio.run(scenario())

    [record] = [r for r in caplog.records if r.getMessage() == anthropic_routes.RESULT_UNKNOWN_LOG]
    assert (record.levelno, record.code) == (logging.CRITICAL, anthropic_routes.CANCELLED)
    assert record.project_public_id == world.a.project_public_id
    assert world.rows() == []
    assert world.runtime.large_requests.available == 2
    assert anthropic_routes._in_flight == set()


def test_without_slots_on_the_runtime_they_are_built_once_from_settings(world: StdWorld) -> None:
    world.runtime.large_requests = None

    assert world.post().status_code == 200
    slots = world.runtime.large_requests
    assert isinstance(slots, LargeRequestSlots)
    assert world.post().status_code == 200
    assert world.runtime.large_requests is slots
