"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6, §7)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from decimal import Decimal

import audio_samples as samples
import httpx2
import pytest

from app.ai_api.audio_request import AudioRequest, parse_audio_request
from app.ai_api.openai_provider import (
    OpenAICallError,
    OpenAINotConfigured,
    OpenAIQuotaExhausted,
    OpenAIRateLimited,
    OpenAIRejected,
    OpenAIResultUnknown,
    OpenAITimeout,
    OpenAIUnavailable,
    transcribe,
)

SENTINEL = "SENTINEL-9b41d2-Do-Not-Leak"
KEY = f"sk-proj-{SENTINEL}"
# The catalog code; deliberately not the name the caller sent.
MODEL_CODE = "gpt-transcribe"
AUDIO = b"OggS" + SENTINEL.encode() + b"\x00\xff" * 8
REQUEST = AudioRequest(
    audio=AUDIO,
    format="ogg",
    seconds=Decimal("2"),
    model="caller-alias",
    languages=("zh-cn", "en", "ms"),
    prompt=f"顾客说中文夹英文 {SENTINEL}",
)
# httpx2 adds these on every request; anything else on the wire is a business header.
TRANSPORT_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent"}
_BOUNDARY = re.compile(r"multipart/form-data; boundary=([0-9a-f]{32})")


def run(coroutine):
    return asyncio.run(coroutine)


def reply_document(**extra) -> dict:
    return {"text": SENTINEL, "usage": {"type": "duration", "seconds": 15}, **extra}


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


def call(respond, *, request: AudioRequest = REQUEST, key: str | None = KEY) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    return run(transcribe(request, MODEL_CODE, key, 5, transport=transport)), recorder


def fail(respond, error: type[OpenAICallError], *, key: str | None = KEY) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    with pytest.raises(error) as caught:
        run(transcribe(REQUEST, MODEL_CODE, key, 5, transport=transport))
    return caught.value, recorder


def ok(_request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=reply_document())


def error_json(error_type: str | None = "invalid_request_error", code: str | None = None) -> dict:
    return {"error": {"message": SENTINEL, "type": error_type, "param": None, "code": code}}


def boundary_of(request: httpx2.Request) -> bytes:
    match = _BOUNDARY.fullmatch(request.headers["content-type"])
    assert match is not None
    return match.group(1).encode()


def expected_form(boundary: bytes, parts: list[tuple[bytes, bytes]]) -> bytes:
    delimiter = b"--" + boundary
    body = b"".join(
        delimiter + b"\r\n" + headers + b"\r\n\r\n" + data + b"\r\n" for headers, data in parts
    )
    return body + delimiter + b"--\r\n"


def text_part(name: str, value: str) -> tuple[bytes, bytes]:
    return f'Content-Disposition: form-data; name="{name}"'.encode(), value.encode("utf-8")


def file_part(extension: str, audio: bytes) -> tuple[bytes, bytes]:
    headers = (
        f'Content-Disposition: form-data; name="file"; filename="audio.{extension}"\r\n'
        "Content-Type: application/octet-stream"
    )
    return headers.encode(), audio


# --- 重拼的表单 --------------------------------------------------------------------------


def test_sends_the_rebuilt_form_field_by_field_with_only_two_business_headers() -> None:
    _, recorder = call(ok)
    [request] = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/audio/transcriptions"
    business = {name.lower() for name in request.headers} - TRANSPORT_HEADERS - {"content-length"}
    assert business == {"authorization", "content-type"}
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-length"] == str(len(request.content))
    assert request.content == expected_form(
        boundary_of(request),
        [
            text_part("model", MODEL_CODE),
            text_part("languages[]", "zh-cn"),
            text_part("languages[]", "en"),
            text_part("languages[]", "ms"),
            text_part("prompt", REQUEST.prompt),
            text_part("response_format", "json"),
            file_part("ogg", AUDIO),
        ],
    )
    assert b"caller-alias" not in request.content


def test_languages_and_prompt_are_sent_only_when_given() -> None:
    bare = AudioRequest(
        audio=AUDIO, format="ogg", seconds=Decimal(2), model="x", languages=(), prompt=None
    )
    _, recorder = call(ok, request=bare)
    [request] = recorder.requests
    assert request.content == expected_form(
        boundary_of(request),
        [
            text_part("model", MODEL_CODE),
            text_part("response_format", "json"),
            file_part("ogg", AUDIO),
        ],
    )


@pytest.mark.parametrize("audio_format", ["ogg", "m4a", "wav", "flac", "mp3"])
def test_the_file_name_is_audio_plus_the_format_extension(audio_format: str) -> None:
    request = AudioRequest(
        audio=AUDIO, format=audio_format, seconds=Decimal(2), model="x", languages=(), prompt=None
    )
    _, recorder = call(ok, request=request)
    [sent] = recorder.requests
    assert f'filename="audio.{audio_format}"'.encode() in sent.content
    assert sent.content.count(b"filename=") == 1


@pytest.mark.parametrize(
    ("audio", "extension"),
    [
        pytest.param(samples.ogg_opus(2.0), "ogg", id="ogg"),
        pytest.param(samples.m4a(2.0, brand=b"isom"), "m4a", id="mp4"),
    ],
)
def test_the_callers_file_name_and_type_never_reach_openai(audio: bytes, extension: str) -> None:
    odd_name = f"../顾客 {SENTINEL} +60123456789.mp3"
    boundary = "----callerBoundary"
    parts = [
        (
            f'Content-Disposition: form-data; name="file"; filename="{odd_name}"\r\n'
            f"Content-Type: audio/{SENTINEL}",
            audio,
        ),
        ('Content-Disposition: form-data; name="model"', b"gpt-transcribe"),
    ]
    body = expected_form(boundary.encode(), [(h.encode(), d) for h, d in parts])
    parsed = parse_audio_request(body, f"multipart/form-data; boundary={boundary}", 300)

    _, recorder = call(ok, request=parsed)
    [request] = recorder.requests
    assert SENTINEL.encode() not in request.content
    assert "顾客".encode() not in request.content
    assert boundary.encode() not in request.content
    assert request.content == expected_form(
        boundary_of(request),
        [
            text_part("model", MODEL_CODE),
            text_part("response_format", "json"),
            file_part(extension, audio),
        ],
    )


def test_the_boundary_is_fresh_and_never_inside_a_part() -> None:
    _, first = call(ok)
    _, second = call(ok)
    assert boundary_of(first.requests[0]) != boundary_of(second.requests[0])
    sent = first.requests[0]
    boundary = boundary_of(sent)
    # Seven delimiters and the closing one, and nowhere else.
    assert sent.content.count(boundary) == 8


# --- 成功与秒数 --------------------------------------------------------------------------


def test_success_returns_response_bytes_unchanged() -> None:
    raw = (
        b'{"zeta": [1, {"x": null}],  "text":"\\u4f60\\u597d",'
        b' "usage": {"type": "duration", "seconds": 15, "future": 1}}'
    )
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds == Decimal(15)
    assert SENTINEL not in repr(reply)


def test_an_empty_text_is_a_success() -> None:
    reply, _ = call(lambda _request: httpx2.Response(200, json=reply_document(text="")))
    assert reply.seconds == Decimal(15)


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (b"15", "15"),
        (b"295", "295"),
        (b"14.65", "14.65"),
        (b"14.649999999999999", "14.649999999999999"),
        (b"0.000000001", "0.000000001"),
        (b"1e1", "1E+1"),
        # The range check is the caller's (§2.4, §2.5).
        (b"0", "0"),
        (b"-3", "-3"),
    ],
)
def test_duration_seconds_are_read_as_decimal_without_float(seconds: bytes, expected: str) -> None:
    raw = b'{"text": "hi", "usage": {"type": "duration", "seconds": ' + seconds + b"}}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert isinstance(reply.seconds, Decimal)
    assert str(reply.seconds) == expected


@pytest.mark.parametrize(
    "usage",
    [
        pytest.param(b'{"type": "duration", "seconds": true}', id="bool"),
        pytest.param(b'{"type": "duration", "seconds": false}', id="false"),
        pytest.param(b'{"type": "duration", "seconds": "15"}', id="string"),
        pytest.param(b'{"type": "duration", "seconds": null}', id="null"),
        pytest.param(b'{"type": "duration", "seconds": NaN}', id="nan"),
        pytest.param(b'{"type": "duration", "seconds": Infinity}', id="infinity"),
        pytest.param(b'{"type": "duration", "seconds": -Infinity}', id="minus-infinity"),
        pytest.param(b'{"type": "duration", "seconds": [15]}', id="array"),
        pytest.param(b'{"type": "duration"}', id="no-seconds"),
        pytest.param(b'{"seconds": 15}', id="no-type"),
        pytest.param(
            b'{"type": "tokens", "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,'
            b' "seconds": 15}',
            id="tokens",
        ),
        pytest.param(b"null", id="usage-null"),
        pytest.param(b"15", id="usage-number"),
    ],
)
def test_unusable_seconds_give_no_seconds_and_still_succeed(usage: bytes) -> None:
    raw = b'{"text": "hi", "usage": ' + usage + b"}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds is None


def test_missing_usage_gives_no_seconds_and_still_succeeds() -> None:
    reply, _ = call(lambda _request: httpx2.Response(200, json={"text": "hi"}))
    assert reply.seconds is None


@pytest.mark.parametrize(
    "content",
    [
        f"not json {SENTINEL}".encode(),
        b"",
        b"[]",
        b"null",
        b'"text"',
        json.dumps({"usage": {"type": "duration", "seconds": 15}}).encode(),
        json.dumps(reply_document(text=None)).encode(),
        json.dumps(reply_document(text=7)).encode(),
        json.dumps(reply_document(text=[SENTINEL])).encode(),
        b"\xff\xfe",
        b"[" * 100_000,
    ],
)
def test_2xx_without_a_json_object_and_text_is_result_unknown(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(200, content=content), OpenAIResultUnknown)


# --- 错误分类 ----------------------------------------------------------------------------


def test_missing_key_is_not_configured_and_sends_nothing() -> None:
    for key in ("", None):
        error, recorder = fail(ok, OpenAINotConfigured, key=key)
        assert not isinstance(error, OpenAIQuotaExhausted)
        assert recorder.requests == []


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
def test_connection_never_made_is_unavailable(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, OpenAIUnavailable)


@pytest.mark.parametrize("status", [500, 502, 503, 504, 529])
def test_openai_error_shaped_5xx_is_unavailable(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, json=error_json("server_error")), OpenAIUnavailable
    )
    assert len(recorder.requests) == 1


def test_openai_error_shape_needs_only_an_error_object() -> None:
    fail(lambda _request: httpx2.Response(500, json={"error": {}}), OpenAIUnavailable)


@pytest.mark.parametrize("status", [500, 502, 503, 529])
@pytest.mark.parametrize(
    "content",
    [
        b"<html>Bad Gateway</html>",
        b"",
        b"[]",
        json.dumps({"error": "server_error"}).encode(),
        json.dumps({"error": None}).encode(),
        json.dumps({"type": "error", "message": SENTINEL}).encode(),
    ],
)
def test_5xx_without_openai_error_shape_is_result_unknown(status: int, content: bytes) -> None:
    fail(lambda _request: httpx2.Response(status, content=content), OpenAIResultUnknown)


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
        lambda _request: httpx2.Response(
            429, headers=headers, json=error_json("requests", "rate_limit_exceeded")
        ),
        OpenAIRateLimited,
    )
    assert error.retry_after == expected
    assert len(recorder.requests) == 1


def test_429_with_exhausted_balance_is_quota_exhausted_not_rate_limited() -> None:
    # The body measured on 2026-12-27 (§2.6).
    error, recorder = fail(
        lambda _request: httpx2.Response(
            429,
            headers={"retry-after": "30"},
            json=error_json("insufficient_quota", "credit_balance_exhausted"),
        ),
        OpenAIQuotaExhausted,
    )
    assert isinstance(error, OpenAINotConfigured)
    assert not isinstance(error, OpenAIRateLimited)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        # The code alone does not count: the type is what is checked.
        json.dumps(error_json("requests", "insufficient_quota")).encode(),
        json.dumps(error_json(None, "credit_balance_exhausted")).encode(),
        json.dumps({"type": "insufficient_quota"}).encode(),
        json.dumps({"error": "insufficient_quota"}).encode(),
        json.dumps(error_json("Insufficient_Quota")).encode(),
        b"insufficient_quota",
    ],
)
def test_other_429_bodies_are_plain_rate_limits(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(429, content=content), OpenAIRateLimited)


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_not_configured_and_distinct_from_quota(status: int) -> None:
    error, _ = fail(
        lambda _request: httpx2.Response(status, json=error_json("invalid_request_error")),
        OpenAINotConfigured,
    )
    assert not isinstance(error, OpenAIQuotaExhausted)


@pytest.mark.parametrize("status", [400, 404, 413, 415, 422, 418])
def test_other_4xx_is_rejected_with_only_the_error_type(status: int) -> None:
    error, _ = fail(
        lambda _request: httpx2.Response(status, json=error_json("invalid_request_error")),
        OpenAIRejected,
    )
    assert error.error_type == "invalid_request_error"


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        json.dumps(error_json(SENTINEL)).encode(),
        json.dumps(error_json(None)).encode(),
        json.dumps({"error": {"type": 7}}).encode(),
        json.dumps({"error": SENTINEL}).encode(),
        json.dumps({"type": "invalid_request_error"}).encode(),
    ],
)
def test_rejected_error_type_falls_back_to_unknown(content: bytes) -> None:
    error, _ = fail(lambda _request: httpx2.Response(400, content=content), OpenAIRejected)
    assert error.error_type == "unknown"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_result_unknown_and_not_followed(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, headers={"location": "https://example.com/"}),
        OpenAIResultUnknown,
    )
    assert len(recorder.requests) == 1


# --- 超时与断线 --------------------------------------------------------------------------


@pytest.mark.parametrize("error", [httpx2.ReadTimeout, httpx2.WriteTimeout])
def test_read_and_write_timeouts_are_timeouts(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, OpenAITimeout)


def test_total_deadline_is_a_timeout() -> None:
    async def slow(_request):
        await asyncio.sleep(1)
        return httpx2.Response(200, json=reply_document())

    recorder = Recorder(slow)
    with pytest.raises(OpenAITimeout):
        run(transcribe(REQUEST, MODEL_CODE, KEY, 0.05, transport=httpx2.MockTransport(recorder)))
    assert len(recorder.requests) == 1


def test_total_deadline_cuts_off_a_body_trickling_in_chunks() -> None:
    class Trickle(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(40):
                await asyncio.sleep(0.05)
                yield b" "
            yield json.dumps(reply_document()).encode()

    def respond(_request):
        return httpx2.Response(200, stream=Trickle())

    with pytest.raises(OpenAITimeout):
        run(transcribe(REQUEST, MODEL_CODE, KEY, 0.3, transport=httpx2.MockTransport(respond)))


def test_no_remaining_time_is_a_timeout_and_sends_nothing() -> None:
    recorder = Recorder(ok)
    with pytest.raises(OpenAITimeout):
        run(transcribe(REQUEST, MODEL_CODE, KEY, 0, transport=httpx2.MockTransport(recorder)))
    assert recorder.requests == []


@pytest.mark.parametrize("error", [httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError])
def test_transport_errors_after_sending_are_result_unknown(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    _, recorder = fail(respond, OpenAIResultUnknown)
    assert len(recorder.requests) == 1


# --- 不泄漏 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx2.Response(400, json=error_json(SENTINEL)),
        lambda _request: httpx2.Response(401, json=error_json()),
        lambda _request: httpx2.Response(429, json=error_json("requests")),
        lambda _request: httpx2.Response(429, json=error_json("insufficient_quota")),
        lambda _request: httpx2.Response(500, json=error_json("server_error")),
        lambda _request: httpx2.Response(502, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(302, headers={"location": f"https://{SENTINEL}/"}),
        lambda _request: httpx2.Response(200, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(200, json={"text": [SENTINEL]}),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadTimeout(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadError(SENTINEL, request=request)),
    ],
)
def test_failures_carry_no_key_audio_prompt_text_or_provider_message(respond, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    error, _ = fail(respond, OpenAICallError)
    assert SENTINEL not in str(error)
    assert SENTINEL not in repr(error)
    assert all(SENTINEL not in repr(value) for value in vars(error).values())
    assert error.__cause__ is None and error.__context__ is None
    assert SENTINEL not in caplog.text


def test_a_success_logs_nothing_of_the_content(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    reply, _ = call(ok)
    assert SENTINEL not in repr(reply)
    assert SENTINEL not in caplog.text
