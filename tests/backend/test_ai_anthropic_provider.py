"""Standard-interface Anthropic adapter (design gate #911 v7 §2.3, §2.4, §2.5)."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx2
import pytest

from app.ai_api.anthropic_provider import (
    NON_STANDARD_SERVICE_TIER,
    NON_STANDARD_SPEED,
    ONE_HOUR_CACHE,
    SERVER_TOOL_USE,
    AnthropicCallError,
    AnthropicNotConfigured,
    AnthropicRateLimited,
    AnthropicRejected,
    AnthropicResultUnknown,
    AnthropicTimeout,
    AnthropicUnavailable,
    send_message,
)

SENTINEL = "SENTINEL-7f3c-Do-Not-Leak"
KEY = f"sk-ant-{SENTINEL}"
BODY = json.dumps(
    {
        "model": "claude-haiku-5-5",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": f"你好 😀 {SENTINEL}"}],
    },
    ensure_ascii=False,
).encode()
# httpx2 adds these on every request; anything else on the wire is a business header.
TRANSPORT_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent"}


def run(coroutine):
    return asyncio.run(coroutine)


def reply_document(**usage_extra) -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5-20261201",
        "content": [{"type": "text", "text": SENTINEL}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 11,
            "output_tokens": 22,
            "cache_creation_input_tokens": 33,
            "cache_read_input_tokens": 44,
            **usage_extra,
        },
    }


class Recorder:
    def __init__(self, respond) -> None:
        self.respond = respond
        self.requests: list[httpx2.Request] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        result = self.respond(request)
        if asyncio.iscoroutine(result):
            result = await result
        return result


def call(respond, *, key: str | None = KEY, remaining: float = 5) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    return run(send_message(BODY, key, remaining, transport=transport)), recorder


def fail(respond, error: type[AnthropicCallError], **kwargs) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    with pytest.raises(error) as caught:
        run(send_message(BODY, kwargs.get("key", KEY), 5, transport=transport))
    return caught.value, recorder


def error_json(error_type: str = "api_error") -> dict:
    return {
        "type": "error",
        "error": {"type": error_type, "message": SENTINEL},
        "request_id": "req_1",
    }


def test_sends_the_given_bytes_with_only_the_three_business_headers() -> None:
    raw = json.dumps(reply_document()).encode()
    _, recorder = call(lambda _request: httpx2.Response(200, content=raw))
    [request] = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.content == BODY
    business = {name.lower() for name in request.headers} - TRANSPORT_HEADERS - {"content-length"}
    assert business == {"x-api-key", "anthropic-version", "content-type"}
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["content-length"] == str(len(BODY))


def test_success_returns_response_bytes_unchanged_with_model_and_usage() -> None:
    # Odd spacing, key order and an unknown field must all survive byte for byte.
    raw = (
        b'{"zeta": [1, {"x": null}],  "model":"claude-haiku-5-5-20261201",'
        b' "content": [{"type":"text","text":"\\u4f60\\u597d"}],'
        b' "usage": {"input_tokens": 11, "output_tokens": 22,'
        b' "cache_creation_input_tokens": 33, "cache_read_input_tokens": 44,'
        b' "future_field": 1}}'
    )
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.model == "claude-haiku-5-5-20261201"
    assert (
        reply.input_tokens,
        reply.output_tokens,
        reply.cache_creation_input_tokens,
        reply.cache_read_input_tokens,
    ) == (11, 22, 33, 44)
    assert reply.anomalies == ()


def test_all_standard_usage_details_give_no_anomalies() -> None:
    document = reply_document(
        cache_creation={"ephemeral_5m_input_tokens": 33, "ephemeral_1h_input_tokens": 0},
        server_tool_use={"web_search_requests": 0, "web_fetch_requests": 0},
        service_tier="standard",
        speed="standard",
    )
    reply, _ = call(lambda _request: httpx2.Response(200, json=document))
    assert reply.anomalies == ()


def test_null_usage_details_give_no_anomalies() -> None:
    document = reply_document(
        cache_creation={"ephemeral_1h_input_tokens": None},
        server_tool_use=None,
        service_tier=None,
        speed=None,
    )
    reply, _ = call(lambda _request: httpx2.Response(200, json=document))
    assert reply.anomalies == ()


@pytest.mark.parametrize(
    ("usage_extra", "code"),
    [
        ({"cache_creation": {"ephemeral_1h_input_tokens": 5}}, ONE_HOUR_CACHE),
        ({"server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 2}}, SERVER_TOOL_USE),
        ({"service_tier": "priority"}, NON_STANDARD_SERVICE_TIER),
        ({"speed": "fast"}, NON_STANDARD_SPEED),
    ],
)
def test_response_audit_lists_each_anomaly(usage_extra: dict, code: str) -> None:
    document = reply_document(**usage_extra)
    raw = json.dumps(document).encode()
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.anomalies == (code,)
    assert reply.body == raw
    assert SENTINEL not in "".join(reply.anomalies)


def test_missing_key_is_not_configured_and_sends_nothing() -> None:
    _, recorder = fail(lambda _request: httpx2.Response(200), AnthropicNotConfigured, key="")
    assert recorder.requests == []


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
def test_connection_never_made_is_unavailable(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, AnthropicUnavailable)


def test_overloaded_is_unavailable_whatever_the_body_and_is_not_retried() -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(529, content=b"<html>"), AnthropicUnavailable
    )
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_anthropic_error_json_5xx_is_unavailable(status: int) -> None:
    fail(lambda _request: httpx2.Response(status, json=error_json()), AnthropicUnavailable)


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Bad Gateway</html>",
        b"",
        json.dumps({"type": "error"}).encode(),
        json.dumps({"type": "error", "error": {"message": SENTINEL}}).encode(),
        json.dumps({"error": {"type": "api_error"}}).encode(),
    ],
)
def test_5xx_without_anthropic_error_json_is_result_unknown(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(502, content=content), AnthropicResultUnknown)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("30", 30),
        ("1", 1),
        ("3600", 3600),
        ("0", None),
        ("3601", None),
        ("1.5", None),
        ("-1", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        (None, None),
    ],
)
def test_429_is_rate_limited_with_bounded_retry_after(header: str | None, expected) -> None:
    headers = {} if header is None else {"retry-after": header}
    error, recorder = fail(
        lambda _request: httpx2.Response(429, headers=headers, json=error_json("rate_limit_error")),
        AnthropicRateLimited,
    )
    assert error.retry_after == expected
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_not_configured(status: int) -> None:
    fail(
        lambda _request: httpx2.Response(status, json=error_json("authentication_error")),
        AnthropicNotConfigured,
    )


@pytest.mark.parametrize("status", [400, 404, 413, 422, 418])
def test_other_4xx_is_rejected_with_only_the_error_type(status: int) -> None:
    error, _ = fail(
        lambda _request: httpx2.Response(status, json=error_json("invalid_request_error")),
        AnthropicRejected,
    )
    assert error.error_type == "invalid_request_error"


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        json.dumps(error_json(SENTINEL)).encode(),
        json.dumps({"type": "error", "error": {"type": 7}}).encode(),
    ],
)
def test_rejected_error_type_falls_back_to_unknown(content: bytes) -> None:
    error, _ = fail(lambda _request: httpx2.Response(400, content=content), AnthropicRejected)
    assert error.error_type == "unknown"


@pytest.mark.parametrize("error", [httpx2.ReadTimeout, httpx2.WriteTimeout])
def test_read_and_write_timeouts_are_timeouts(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, AnthropicTimeout)


def test_total_deadline_is_a_timeout() -> None:
    async def slow(_request):
        await asyncio.sleep(1)
        return httpx2.Response(200, json=reply_document())

    recorder = Recorder(slow)
    with pytest.raises(AnthropicTimeout):
        run(send_message(BODY, KEY, 0.05, transport=httpx2.MockTransport(recorder)))


def test_total_deadline_cuts_off_a_body_trickling_in_chunks() -> None:
    class Trickle(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(40):
                await asyncio.sleep(0.05)
                yield b" "
            yield json.dumps(reply_document()).encode()

    def respond(_request):
        return httpx2.Response(200, stream=Trickle())

    with pytest.raises(AnthropicTimeout):
        run(send_message(BODY, KEY, 0.3, transport=httpx2.MockTransport(respond)))


def test_no_remaining_time_is_a_timeout_and_sends_nothing() -> None:
    recorder = Recorder(lambda _request: httpx2.Response(200, json=reply_document()))
    with pytest.raises(AnthropicTimeout):
        run(send_message(BODY, KEY, 0, transport=httpx2.MockTransport(recorder)))
    assert recorder.requests == []


@pytest.mark.parametrize("error", [httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError])
def test_transport_errors_after_sending_are_result_unknown(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, AnthropicResultUnknown)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_result_unknown_and_not_followed(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, headers={"location": "https://example.com/"}),
        AnthropicResultUnknown,
    )
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        f"not json {SENTINEL}".encode(),
        b"[]",
        b"null",
        json.dumps({k: v for k, v in reply_document().items() if k != "model"}).encode(),
        json.dumps(reply_document() | {"model": f"bad model {SENTINEL}"}).encode(),
        json.dumps({k: v for k, v in reply_document().items() if k != "usage"}).encode(),
        json.dumps(reply_document() | {"usage": {"input_tokens": 1}}).encode(),
        json.dumps(reply_document(input_tokens=-1)).encode(),
        b"[" * 100_000,
    ],
)
def test_2xx_without_usable_object_model_or_usage_is_result_unknown(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(200, content=content), AnthropicResultUnknown)


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx2.Response(400, json=error_json()),
        lambda _request: httpx2.Response(401, json=error_json()),
        lambda _request: httpx2.Response(429, json=error_json()),
        lambda _request: httpx2.Response(500, json=error_json()),
        lambda _request: httpx2.Response(502, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(529, json=error_json()),
        lambda _request: httpx2.Response(200, content=SENTINEL.encode()),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadTimeout(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadError(SENTINEL, request=request)),
    ],
)
def test_failures_carry_no_body_provider_message_or_key(respond, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    error, _ = fail(respond, AnthropicCallError)
    assert SENTINEL not in str(error)
    assert SENTINEL not in repr(error)
    assert all(SENTINEL not in repr(value) for value in vars(error).values())
    assert error.__cause__ is None and error.__context__ is None
    assert SENTINEL not in caplog.text
