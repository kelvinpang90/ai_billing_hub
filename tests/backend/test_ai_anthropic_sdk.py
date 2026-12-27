"""The official Anthropic Python SDK against the standard interface (设计闸门 #911 v7 §7).

真实的 SDK 经真实的 HTTP 打到 uvicorn 起的应用（`ai_sdk_server`），
Anthropic 在 transport 层造假，不调用真实的 Anthropic。
覆盖 §7 的「SDK 兼容」「工具循环回传」「重试」「产品提前放弃」
「现有项目的用法」各行；请求形状照 §2.10 各项目。
SDK 没装时用例失败，不 skip。

「模型调用次数」是模拟的 Anthropic 收到的请求数；
「Hub 收到几次」是应用收到的请求数，即 SDK 首次加重试共发了几次。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from ai_sdk_server import Responder, SdkServer
from sqlalchemy import update
from test_ai_anthropic_api import FEATURE, reply_document
from test_ai_messages_api import MODEL, _add_model

from app.ai_api import anthropic_routes
from app.ai_api.anthropic_request import ANTHROPIC_BETA
from app.models.tenancy import AccountStatus, Tenant

PDF = base64.b64encode(b"%PDF-1.4\n1 0 obj << >> endobj\n%%EOF\n").decode()
# 1x1 的 PNG。
PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
DATED = "claude-haiku-4-5-20251001"
DATED_CODE = "claude-haiku-4-5"
ALIAS = "claude-x"
SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
    "additionalProperties": False,
}
# 这些头只属于调用方与 SDK，Hub 一律不转发给 Anthropic。
CALLER_ONLY = ("x-stainless", "x-acuven", "anthropic-beta")
# 产品提前放弃：模拟的 Anthropic 要 3 秒才答，SDK 的读超时 1 秒。
SLOW_SECONDS = 3.0
READ_TIMEOUT = 1.0


def message(content: list[dict[str, Any]], *, stop_reason: str = "end_turn", model: str = MODEL):
    document = reply_document(content=content, stop_reason=stop_reason, model=model)
    return lambda request: httpx2.Response(200, json=document)


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value, "citations": None}


def pdf_block() -> dict[str, Any]:
    return {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": PDF},
        "title": "Guest guide",
        "citations": {"enabled": True},
        "cache_control": {"type": "ephemeral"},
    }


def page_citation() -> dict[str, Any]:
    return {
        "type": "page_location",
        "cited_text": "Check-in from 15:00",
        "document_index": 0,
        "document_title": "Guest guide",
        "file_id": None,
        "start_page_number": 2,
        "end_page_number": 3,
    }


def ask(value: str = "Hello") -> list[dict[str, Any]]:
    return [{"role": "user", "content": value}]


def assert_only_hub_headers(server: SdkServer) -> None:
    for request in server.provider.requests:
        assert request.headers["x-api-key"] == "provider-test-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert not [name for name in request.headers if name.lower().startswith(CALLER_ONLY)]


def assert_usage(server: SdkServer, *expected: tuple[str, str | None]) -> None:
    """Exactly one row per successful call, in order, with its feature and conversation."""
    payloads = server.payloads()
    assert [(item["feature"], item.get("conversation_id")) for item in payloads] == list(expected)
    for item in payloads:
        assert (item["tenant_id"], item["project_id"]) == (
            server.a.tenant_public_id,
            server.a.project_public_id,
        )
    assert len({item["request_id"] for item in payloads}) == len(payloads)


def retry_counts(caplog: pytest.LogCaptureFixture) -> list[int]:
    return [
        record.retry_count
        for record in caplog.records
        if record.getMessage() == anthropic_routes.SDK_RETRY_LOG
    ]


# --- SDK 兼容（§7） ---


def test_plain_calls_parse_and_each_writes_one_row(ai_sdk_server: SdkServer) -> None:
    server = ai_sdk_server
    client = server.client(feature=FEATURE, conversation_id="conv-plain")

    first = client.messages.create(model=MODEL, max_tokens=64, system="Be brief.", messages=ask())
    raw = client.messages.with_raw_response.create(
        model=MODEL,
        max_tokens=64,
        messages=ask("Again"),
        extra_headers={"X-Acuven-Conversation-Id": "conv-other"},
    )
    third = server.client(feature="booking.reply").messages.create(
        model=MODEL, max_tokens=64, messages=ask()
    )

    assert isinstance(first, server.sdk.types.Message)
    assert [(block.type, block.text) for block in first.content] == [("text", "answer")]
    assert (first.usage.input_tokens, first.usage.output_tokens) == (10, 4)
    assert raw.parse().stop_reason == "end_turn"
    assert third.content[0].text == "answer"
    assert server.provider.calls == 3
    assert server.provider.bodies()[0] == {
        "model": MODEL,
        "max_tokens": 64,
        "system": "Be brief.",
        "messages": ask(),
    }
    assert [item.query for item in server.hub_requests()] == ["", "", ""]
    assert_only_hub_headers(server)
    assert_usage(server, (FEATURE, "conv-plain"), (FEATURE, "conv-other"), ("booking.reply", None))
    assert server.payloads()[1]["request_id"] == raw.headers["x-acuven-request-id"]


def test_sdk_tool_runner_runs_two_rounds_and_echoes_what_it_received(
    ai_sdk_server: SdkServer,
) -> None:
    server = ai_sdk_server
    executed: list[str] = []

    @server.sdk.beta_tool
    def booking_slots(date: str) -> str:
        """List the free booking slots on a date given as YYYY-MM-DD."""
        executed.append(date)
        return "10:00, 14:00"

    first_round = [
        {"type": "thinking", "thinking": "Need the free slots.", "signature": "sig-round-1"},
        {"type": "text", "text": "Check-in is at 3 pm. ", "citations": [page_citation()]},
        text("Let me look up the slots."),
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "booking_slots",
            "input": {"date": "2026-12-30"},
            "caller": {"type": "direct"},
        },
    ]
    server.provider.then(
        message(first_round, stop_reason="tool_use"), message([text("Booked for 10:00.")])
    )
    client = server.client(feature=FEATURE, conversation_id="conv-tools")

    runner = client.beta.messages.tool_runner(
        model=MODEL,
        max_tokens=2048,
        thinking={"type": "enabled", "budget_tokens": 1024},
        tools=[booking_slots],
        messages=[
            {"role": "user", "content": [pdf_block(), {"type": "text", "text": "When can I book?"}]}
        ],
    )
    final = runner.until_done()

    # 第二轮照常 200：SDK 拿到了最后一轮的应答，工具只执行一次。
    assert final.content[-1].text == "Booked for 10:00."
    assert executed == ["2026-12-30"]
    hub = server.hub_requests()
    assert [item.query for item in hub] == ["beta=true", "beta=true"]
    # SDK 自动带的 beta 头只能是放行的那一个，而且没有转发。
    assert {
        value.strip()
        for item in hub
        for header in item.header("anthropic-beta")
        for value in header.split(",")
    } <= {ANTHROPIC_BETA}
    assert server.provider.calls == 2
    assert_only_hub_headers(server)
    first, second = server.provider.bodies()
    assert first["messages"][0]["content"][0] == pdf_block()
    _, assistant, results = second["messages"]
    assert assistant["role"] == "assistant"
    assert [block["type"] for block in assistant["content"]] == [
        "thinking",
        "text",
        "text",
        "tool_use",
    ]
    assert assistant["content"][0]["signature"] == "sig-round-1"
    [citation] = assistant["content"][1]["citations"]
    assert "file_id" in citation and citation["file_id"] is None
    assert (assistant["content"][3]["id"], assistant["content"][3]["input"]) == (
        "toolu_1",
        {"date": "2026-12-30"},
    )
    assert results["role"] == "user"
    [result] = results["content"]
    assert (result["type"], result["tool_use_id"]) == ("tool_result", "toolu_1")
    assert_usage(server, (FEATURE, "conv-tools"), (FEATURE, "conv-tools"))


def test_pdf_with_citations_parses_the_page_numbers(ai_sdk_server: SdkServer) -> None:
    server = ai_sdk_server
    cited = {"type": "text", "text": "Check-in is at 3 pm.", "citations": [page_citation()]}
    server.provider.then(message([cited]))
    client = server.client(feature=FEATURE, conversation_id="conv-pdf")
    content = [pdf_block(), {"type": "text", "text": "When is check-in?"}]

    result = client.messages.create(
        model=MODEL, max_tokens=1024, messages=[{"role": "user", "content": content}]
    )

    [citation] = result.content[0].citations
    assert (citation.type, citation.start_page_number, citation.end_page_number) == (
        "page_location",
        2,
        3,
    )
    assert server.provider.bodies()[0]["messages"] == [{"role": "user", "content": content}]
    assert_usage(server, (FEATURE, "conv-pdf"))


def test_thinking_disabled_with_a_cached_system_prompt(ai_sdk_server: SdkServer) -> None:
    server = ai_sdk_server
    client = server.client(feature="conversation.classify", conversation_id="conv-classify")
    system = [{"type": "text", "text": "Classify.", "cache_control": {"type": "ephemeral"}}]

    result = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=system,
        thinking={"type": "disabled"},
        messages=ask("Is this a booking?"),
    )

    assert result.content[0].text == "answer"
    [sent] = server.provider.bodies()
    assert (sent["thinking"], sent["system"], sent["max_tokens"]) == (
        {"type": "disabled"},
        system,
        4096,
    )
    assert_usage(server, ("conversation.classify", "conv-classify"))


def test_structured_output_with_effort(ai_sdk_server: SdkServer) -> None:
    """The CRM shape (§2.10): plain text, a JSON schema and `effort`."""
    server = ai_sdk_server
    server.provider.then(message([text(json.dumps({"title": "Follow up"}))]))
    client = server.client(feature="crm.contact_summary")
    output_config = {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}

    result = client.messages.create(
        model=MODEL, max_tokens=512, output_config=output_config, messages=ask("Summarize.")
    )

    assert json.loads(result.content[0].text) == {"title": "Follow up"}
    assert server.provider.bodies()[0]["output_config"] == output_config
    assert_usage(server, ("crm.contact_summary", None))


def test_dated_model_names_and_aliases_resolve_through_the_catalog(
    ai_sdk_server: SdkServer,
) -> None:
    server = ai_sdk_server
    _add_model(server, DATED_CODE, DATED)  # type: ignore[arg-type]
    # Anthropic 应答里写的是带日期的名字；计费认它（§8 第 3 步）。
    server.provider.then(message([text("a")], model=DATED), message([text("b")], model=MODEL))
    client = server.client(feature=FEATURE)

    dated = client.messages.create(model=DATED, max_tokens=64, messages=ask())
    aliased = client.messages.create(model=ALIAS, max_tokens=64, messages=ask())

    assert (dated.model, aliased.model) == (DATED, MODEL)
    assert [body["model"] for body in server.provider.bodies()] == [DATED_CODE, MODEL]
    assert [payload["model"] for payload in server.payloads()] == [DATED, MODEL]
    assert_usage(server, (FEATURE, None), (FEATURE, None))


# --- 现有项目的用法（§2.10、§7） ---


def test_own_tool_loop(ai_sdk_server: SdkServer) -> None:
    """The ai_search_os shape: its own loop over `messages.create`, echoing `response.content`."""
    server = ai_sdk_server
    tools = [
        {
            "name": "search_documents",
            "description": "Search the knowledge base.",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }
    ]
    tool_use = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": "search_documents",
        "input": {"query": "refund policy"},
    }
    server.provider.then(
        message([text("Searching."), tool_use], stop_reason="tool_use"),
        message([text("Refunds take 7 days.")]),
    )
    client = server.client(feature="search.answer", conversation_id="conv-search")
    messages: list[dict[str, Any]] = ask("How long do refunds take?")
    executed: list[str] = []

    response = None
    for _ in range(4):
        response = client.messages.create(
            model=MODEL, max_tokens=1024, tools=tools, messages=messages
        )
        if response.stop_reason != "tool_use":
            break
        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type == "tool_use":
                executed.append(block.input["query"])
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": "7"})
        messages.append({"role": "user", "content": results})

    assert response is not None and response.content[0].text == "Refunds take 7 days."
    assert executed == ["refund policy"]
    assert [item.query for item in server.hub_requests()] == ["", ""]
    assert server.provider.calls == 2
    second = server.provider.bodies()[1]
    assert second["tools"] == tools
    echoed = second["messages"][1]["content"][1]
    assert {name: echoed[name] for name in tool_use} == tool_use
    assert second["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "7"}
    ]
    assert_usage(server, ("search.answer", "conv-search"), ("search.answer", "conv-search"))


def _post_with_stdlib(server: SdkServer, body: dict[str, Any], feature: str) -> dict[str, Any]:
    request = urllib.request.Request(
        server.messages_url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Api-Key": server.key_a[1],
            "X-Acuven-Client-Id": server.key_a[0],
            "X-Acuven-Feature": feature,
            "anthropic-version": "2023-06-01",
        },
    )
    # 不经代理：环境里的代理设置不许把回环地址的请求带走。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=30) as response:
        assert response.status == 200
        return json.loads(response.read())


def test_standard_library_http_plain_text_and_structured_output(ai_sdk_server: SdkServer) -> None:
    """The acuven-shop shape: no SDK, only the standard library (§2.10)."""
    server = ai_sdk_server
    feature = "shop.product_copy"
    server.provider.then(
        message([text("A warm wool scarf.")]),
        message([text(json.dumps({"title": "Wool scarf"}))]),
    )
    plain_body = {"model": MODEL, "max_tokens": 256, "messages": ask("Describe the scarf.")}
    output_config = {"format": {"type": "json_schema", "schema": SCHEMA}}

    plain = _post_with_stdlib(server, plain_body, feature)
    structured = _post_with_stdlib(server, {**plain_body, "output_config": output_config}, feature)

    assert plain["content"][0]["text"] == "A warm wool scarf."
    assert json.loads(structured["content"][0]["text"]) == {"title": "Wool scarf"}
    assert server.provider.bodies() == [plain_body, {**plain_body, "output_config": output_config}]
    assert_only_hub_headers(server)
    assert_usage(server, (feature, None), (feature, None))


def test_receipt_image_without_temperature(ai_sdk_server: SdkServer) -> None:
    """The erp_os receipt shape (§2.10): retries off, `temperature` removed."""
    server = ai_sdk_server
    server.provider.then(message([text(json.dumps({"total": "12.50"}))]))
    client = server.client(feature="erp.receipt_extract", max_retries=0, timeout=30.0)
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}},
        {"type": "text", "text": "Extract the total as JSON."},
    ]
    messages = [{"role": "user", "content": content}]

    result = client.messages.create(model=MODEL, max_tokens=512, messages=messages)
    # 迁移前的写法带 temperature：标准接口不接受，没有请求发往 Anthropic。
    # SDK 本身不再收 temperature 这个参数，经 extra_body 照原样发出。
    with pytest.raises(server.sdk.BadRequestError) as caught:
        client.messages.create(
            model=MODEL, max_tokens=512, messages=messages, extra_body={"temperature": 0}
        )

    assert json.loads(result.content[0].text) == {"total": "12.50"}
    assert server.provider.bodies() == [{"model": MODEL, "max_tokens": 512, "messages": messages}]
    assert caught.value.response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert_usage(server, ("erp.receipt_extract", None))


# --- 重试（§2.3、§7） ---


def _error_json(error_type: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": error_type, "message": "upstream detail"}}


async def _hang(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(30)
    return httpx2.Response(200, json=reply_document())


def _raise(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("database down")


async def _not_persisted(*args: Any, **kwargs: Any) -> str:
    return "unknown"


Arrange = Callable[[SdkServer, pytest.MonkeyPatch], dict[str, Any]]


def _wrong_key(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return {"key": (server.key_a[0], "token-wrong")}


def _blocked(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    with server.factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == server.a.tenant_id)
            .values(account_status=AccountStatus.DISABLED)
        )
    return {}


def _body(**overrides: Any) -> Arrange:
    return lambda server, monkeypatch: dict(overrides)


def _too_large(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.app.state.settings.ai_standard_max_request_bytes = 64
    return {}


def _busy(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.anthropic_routes.MIN_PROVIDER_SECONDS", 100.0)
    return {}


def _provider(responder: Responder) -> Arrange:
    def arrange(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        server.provider.default = responder
        return {}

    return arrange


def _provider_timeout(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.app.state.settings.ai_provider_timeout_seconds = 0.6
    server.provider.default = _hang
    return {}


def _no_hub_key(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    server.runtime._key = None
    return {}


def _store_down(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.anthropic_routes.authenticate", _raise)
    return {}


def _usage_lost(server: SdkServer, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("app.ai_api.anthropic_routes.persist_usage", _not_persisted)
    return {}


@dataclass(frozen=True)
class RetryCase:
    code: str
    status: int
    retried: bool
    reaches_provider: bool
    arrange: Arrange


# §2.3 应用一侧的每一行。411 除外：SDK 总会带 Content-Length，
# 那一行由 test_ai_anthropic_api.py 覆盖。
RETRY_CASES = [
    RetryCase("AI_AUTH_FAILED", 401, False, False, _wrong_key),
    RetryCase("AI_SERVICE_BLOCKED", 403, False, False, _blocked),
    RetryCase("MODEL_NOT_ALLOWED", 400, False, False, _body(model="claude-unknown")),
    # SDK 不收 temperature 参数：经 extra_body 发出，才打得到 Hub。
    RetryCase("VALIDATION_ERROR", 400, False, False, _body(extra_body={"temperature": 0.5})),
    RetryCase("PAYLOAD_TOO_LARGE", 413, False, False, _too_large),
    RetryCase("AI_BUSY", 503, True, False, _busy),
    RetryCase(
        "AI_PROVIDER_RATE_LIMITED",
        429,
        True,
        True,
        # retry-after 为 1：SDK 照它等，用例不必等默认的退避。
        _provider(
            lambda request: httpx2.Response(
                429, headers={"retry-after": "1"}, json=_error_json("rate_limit_error")
            )
        ),
    ),
    RetryCase(
        "AI_PROVIDER_UNAVAILABLE",
        502,
        True,
        True,
        _provider(lambda request: httpx2.Response(529, json=_error_json("overloaded_error"))),
    ),
    RetryCase(
        "AI_PROVIDER_RESULT_UNKNOWN",
        502,
        False,
        True,
        _provider(lambda request: httpx2.Response(200, json={"model": MODEL, "content": []})),
    ),
    RetryCase("AI_PROVIDER_TIMEOUT", 504, False, True, _provider_timeout),
    RetryCase(
        "PROVIDER_REJECTED_REQUEST",
        400,
        False,
        True,
        _provider(lambda request: httpx2.Response(400, json=_error_json("invalid_request_error"))),
    ),
    RetryCase("AI_PROVIDER_NOT_CONFIGURED", 503, False, False, _no_hub_key),
    RetryCase("AI_STORE_UNAVAILABLE", 503, True, False, _store_down),
    RetryCase("AI_USAGE_NOT_PERSISTED", 503, False, True, _usage_lost),
]

# SDK 1.x 的 `_make_status_error` 按状态选的异常类型：4xx 各有专门的类，
# 529 以外的 5xx 一律是 InternalServerError（502、503、504 都没有专门的类）。
_SDK_ERRORS = {
    400: "BadRequestError",
    401: "AuthenticationError",
    403: "PermissionDeniedError",
    413: "RequestTooLargeError",
    429: "RateLimitError",
    502: "InternalServerError",
    503: "InternalServerError",
    504: "InternalServerError",
}


@pytest.mark.parametrize("case", RETRY_CASES, ids=lambda case: case.code)
def test_each_application_error_with_the_default_sdk_retries(
    ai_sdk_server: SdkServer, monkeypatch: pytest.MonkeyPatch, case: RetryCase
) -> None:
    server = ai_sdk_server
    overrides = case.arrange(server, monkeypatch)
    client = server.client(overrides.pop("key", None), feature=FEATURE)
    request = {"model": MODEL, "max_tokens": 64, "messages": ask(), **overrides}

    with pytest.raises(server.sdk.APIStatusError) as caught:
        client.messages.create(**request)

    error = caught.value
    assert isinstance(error, getattr(server.sdk, _SDK_ERRORS[case.status]))
    assert error.status_code == case.status
    data = error.response.json()
    assert (data["type"], data["error"]["code"]) == ("error", case.code)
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


# --- 产品提前放弃（§2.0、§5.1、§7） ---


async def _slow(request: httpx2.Request) -> httpx2.Response:
    await asyncio.sleep(SLOW_SECONDS)
    return httpx2.Response(200, json=reply_document())


def test_giving_up_early_without_retries_calls_the_model_once(
    ai_sdk_server: SdkServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="app.ai_api.anthropic_routes")
    server = ai_sdk_server
    server.provider.default = _slow
    client = server.client(
        feature=FEATURE, conversation_id="conv-abandon", max_retries=0, timeout=READ_TIMEOUT
    )

    started = time.monotonic()
    with pytest.raises(server.sdk.APITimeoutError):
        client.messages.create(model=MODEL, max_tokens=64, messages=ask())
    gave_up_after = time.monotonic() - started
    # Hub 照样把这一次做完并计量（§5.1「产品提前放弃等待」）。
    server.wait_until(lambda: len(server.rows()) == 1 and server.idle())

    assert gave_up_after < SLOW_SECONDS
    assert server.provider.calls == 1
    assert len(server.hub_requests()) == 1
    assert_usage(server, (FEATURE, "conv-abandon"))
    assert retry_counts(caplog) == [0]


def test_giving_up_early_with_default_retries_shows_the_retries_in_the_log(
    ai_sdk_server: SdkServer, caplog: pytest.LogCaptureFixture
) -> None:
    """The control group: the rule of §2.0 broken; every attempt is done and metered."""
    caplog.set_level(logging.INFO, logger="app.ai_api.anthropic_routes")
    server = ai_sdk_server
    server.provider.default = _slow
    # 2 即 SDK 默认的重试次数；写明，这样用例时长不随 SDK 的默认值变。
    client = server.client(
        feature=FEATURE, conversation_id="conv-control", timeout=READ_TIMEOUT, max_retries=2
    )

    with pytest.raises(server.sdk.APITimeoutError):
        client.messages.create(model=MODEL, max_tokens=64, messages=ask())
    server.wait_until(lambda: len(server.rows()) == 3 and server.idle())

    assert server.provider.calls == 3
    assert len(server.hub_requests()) == 3
    assert sorted(retry_counts(caplog)) == [0, 1, 2]
    assert_usage(server, *[(FEATURE, "conv-control")] * 3)
