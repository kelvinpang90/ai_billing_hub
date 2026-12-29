"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6, §7)."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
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

SENTINEL = "SENTINEL-9b41-Do-Not-Leak"
KEY = f"sk-proj-{SENTINEL}"
MODEL = "gpt-transcribe"
AUDIO = b"OggS" + SENTINEL.encode() + b"\x00\xff" * 64
PROMPT = f"顾客说中文、马来文和英文 😀 {SENTINEL}"
TRANSCRIPT = f"你好 {SENTINEL}"
# httpx2 adds these on every request; anything else on the wire is a business header.
TRANSPORT_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent"}


def run(coroutine):
    return asyncio.run(coroutine)


def audio_request(**changes) -> AudioRequest:
    values = {
        "audio": AUDIO,
        "format": "ogg",
        "seconds": Decimal("14.65"),
        "model": "caller-model-name",
        "languages": ("zh", "ms", "en"),
        "prompt": PROMPT,
    }
    return AudioRequest(**(values | changes))


REQUEST = audio_request()


def reply_document(**usage) -> dict:
    return {"text": TRANSCRIPT, "usage": usage or {"type": "duration", "seconds": 15}}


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


def ok(_request) -> httpx2.Response:
    return httpx2.Response(200, json=reply_document())


def call(respond=ok, *, request: AudioRequest = REQUEST, key: str | None = KEY, remaining=5):
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    return run(transcribe(request, MODEL, key, remaining, transport=transport)), recorder


def fail(respond, error: type[OpenAICallError], *, key: str | None = KEY, remaining=5) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    with pytest.raises(error) as caught:
        run(transcribe(REQUEST, MODEL, key, remaining, transport=transport))
    return caught.value, recorder


def error_json(error_type: str | None = "invalid_request_error", code=None) -> dict:
    return {"error": {"message": SENTINEL, "type": error_type, "param": None, "code": code}}


def sent_parts(request: httpx2.Request) -> list[tuple[list[bytes], bytes]]:
    """Split the sent form into (header lines, data), checking every delimiter on the way."""
    content_type = request.headers["content-type"]
    prefix = "multipart/form-data; boundary="
    assert content_type.startswith(prefix)
    delimiter = b"--" + content_type.removeprefix(prefix).encode()
    segments = request.content.split(delimiter)
    assert segments[0] == b""
    assert segments[-1] == b"--\r\n"
    parts = []
    for segment in segments[1:-1]:
        assert segment.startswith(b"\r\n") and segment.endswith(b"\r\n")
        head, data = segment[2:-2].split(b"\r\n\r\n", 1)
        parts.append((head.split(b"\r\n"), data))
    return parts


def disposition(name: str) -> bytes:
    return f'Content-Disposition: form-data; name="{name}"'.encode()


# --- 请求 ------------------------------------------------------------------------------


def test_sends_to_the_fixed_url_with_only_the_two_business_headers() -> None:
    _, recorder = call()
    [request] = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/audio/transcriptions"
    business = {name.lower() for name in request.headers} - TRANSPORT_HEADERS - {"content-length"}
    assert business == {"authorization", "content-type"}
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-length"] == str(len(request.content))


def test_the_form_is_rebuilt_field_by_field_in_order() -> None:
    _, recorder = call()
    [request] = recorder.requests
    assert sent_parts(request) == [
        ([disposition("model")], b"gpt-transcribe"),
        ([disposition("languages[]")], b"zh"),
        ([disposition("languages[]")], b"ms"),
        ([disposition("languages[]")], b"en"),
        ([disposition("prompt")], PROMPT.encode()),
        ([disposition("response_format")], b"json"),
        (
            [
                b'Content-Disposition: form-data; name="file"; filename="audio.ogg"',
                b"Content-Type: application/octet-stream",
            ],
            AUDIO,
        ),
    ]


def test_the_catalog_model_code_is_sent_not_the_callers_name() -> None:
    _, recorder = call()
    assert b"caller-model-name" not in recorder.requests[0].content


def test_languages_and_prompt_are_only_sent_when_given() -> None:
    _, recorder = call(request=audio_request(languages=(), prompt=None))
    assert sent_parts(recorder.requests[0]) == [
        ([disposition("model")], b"gpt-transcribe"),
        ([disposition("response_format")], b"json"),
        (
            [
                b'Content-Disposition: form-data; name="file"; filename="audio.ogg"',
                b"Content-Type: application/octet-stream",
            ],
            AUDIO,
        ),
    ]


def test_an_empty_prompt_is_still_sent() -> None:
    _, recorder = call(request=audio_request(prompt=""))
    assert ([disposition("prompt")], b"") in sent_parts(recorder.requests[0])


@pytest.mark.parametrize(
    ("audio_format", "filename"),
    [
        ("ogg", b"audio.ogg"),
        ("m4a", b"audio.m4a"),
        ("mp3", b"audio.mp3"),
        ("wav", b"audio.wav"),
        ("flac", b"audio.flac"),
    ],
)
def test_the_file_name_is_audio_with_the_formats_extension(
    audio_format: str, filename: bytes
) -> None:
    _, recorder = call(request=audio_request(format=audio_format))
    headers, _ = sent_parts(recorder.requests[0])[-1]
    assert headers == [
        b'Content-Disposition: form-data; name="file"; filename="' + filename + b'"',
        b"Content-Type: application/octet-stream",
    ]


@pytest.mark.parametrize(
    ("audio", "declared", "expected"),
    [
        (samples.ogg_opus(2.0), "audio/ogg", b"audio.ogg"),
        (samples.m4a(7.3), "audio/mp4", b"audio.m4a"),
        (samples.m4a(7.3, brand=b"isom"), "video/mp4", b"audio.m4a"),
    ],
)
def test_the_callers_file_name_and_type_never_reach_openai(
    audio: bytes, declared: str, expected: bytes
) -> None:
    odd_name = f"../{SENTINEL} +60123456789 李小明.mp3"
    boundary = "----callerBoundary0123456789"
    body = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="file"; filename="{odd_name}"\r\n'.encode(),
            f"Content-Type: {declared}\r\n\r\n".encode(),
            audio,
            f"\r\n--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="model"\r\n\r\n',
            b"caller-model-name",
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    parsed = parse_audio_request(body, f"multipart/form-data; boundary={boundary}", 300)

    _, recorder = call(request=parsed)
    [request] = recorder.requests
    assert odd_name.encode() not in request.content
    assert SENTINEL.encode() not in request.content
    assert "李小明".encode() not in request.content
    assert boundary.encode() not in request.content
    headers, data = sent_parts(request)[-1]
    assert headers == [
        b'Content-Disposition: form-data; name="file"; filename="' + expected + b'"',
        b"Content-Type: application/octet-stream",
    ]
    assert data == audio


def test_the_boundary_is_never_inside_the_content() -> None:
    _, recorder = call()
    content_type = recorder.requests[0].headers["content-type"]
    boundary = content_type.removeprefix("multipart/form-data; boundary=").encode()
    assert boundary not in AUDIO and boundary not in PROMPT.encode()


def test_the_form_is_built_without_temporary_files(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("a temporary file was created")

    for name in ("TemporaryFile", "NamedTemporaryFile", "SpooledTemporaryFile", "mkstemp"):
        monkeypatch.setattr(tempfile, name, refuse)
    reply, _ = call(request=audio_request(audio=b"OggS" + b"\x00" * (16 * 1024 * 1024)))
    assert reply.seconds == Decimal(15)


def test_missing_key_is_not_configured_and_sends_nothing() -> None:
    for key in ("", None):
        error, recorder = fail(ok, OpenAINotConfigured, key=key)
        assert not isinstance(error, OpenAIQuotaExhausted)
        assert recorder.requests == []


def test_no_remaining_time_is_a_timeout_and_sends_nothing() -> None:
    _, recorder = fail(ok, OpenAITimeout, remaining=0)
    assert recorder.requests == []


# --- 成功与秒数 ------------------------------------------------------------------------


def test_success_returns_response_bytes_unchanged_with_the_seconds() -> None:
    raw = (
        b'{"zeta": [1, {"x": null}],  "text":"\\u4f60\\u597d",'
        b' "usage": {"type": "duration", "seconds": 15, "future_field": 1}}'
    )
    reply, recorder = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds == Decimal(15)
    assert type(reply.seconds) is Decimal
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    ("raw_seconds", "expected"),
    [
        (b"15", Decimal("15")),
        (b"295", Decimal("295")),
        (b"14.649999999999999", Decimal("14.649999999999999")),
        (b"1e1", Decimal("1E+1")),
        (b"0.000000001", Decimal("0.000000001")),
        (b"0", Decimal("0")),
        (b"-3", Decimal("-3")),
        (b"86401", Decimal("86401")),
    ],
)
def test_json_number_seconds_are_read_as_decimal_without_a_float(
    raw_seconds: bytes, expected: Decimal
) -> None:
    raw = b'{"text": "", "usage": {"type": "duration", "seconds": ' + raw_seconds + b"}}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert type(reply.seconds) is Decimal
    assert str(reply.seconds) == str(expected)


@pytest.mark.parametrize(
    "usage",
    [
        b'{"type": "duration", "seconds": true}',
        b'{"type": "duration", "seconds": false}',
        b'{"type": "duration", "seconds": "15"}',
        b'{"type": "duration", "seconds": NaN}',
        b'{"type": "duration", "seconds": Infinity}',
        b'{"type": "duration", "seconds": -Infinity}',
        b'{"type": "duration", "seconds": null}',
        b'{"type": "duration", "seconds": [15]}',
        b'{"type": "duration"}',
        b'{"seconds": 15}',
        b'{"type": "tokens", "input_tokens": 20, "output_tokens": 5, "total_tokens": 25}',
        b'{"type": "tokens", "seconds": 15}',
        b'"duration"',
        b"15",
        b"null",
    ],
)
def test_unusable_seconds_give_none_and_are_not_a_failure(usage: bytes) -> None:
    raw = b'{"text": "hello", "usage": ' + usage + b"}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds is None


def test_missing_usage_gives_none() -> None:
    reply, _ = call(lambda _request: httpx2.Response(200, json={"text": "hello"}))
    assert reply.seconds is None


def test_empty_text_is_a_success() -> None:
    reply, _ = call(
        lambda _request: httpx2.Response(
            200, json={"text": "", "usage": {"type": "duration", "seconds": 3}}
        )
    )
    assert reply.seconds == Decimal(3)


@pytest.mark.parametrize(
    "content",
    [
        f"not json {SENTINEL}".encode(),
        b"",
        b"[]",
        b"null",
        b'"text"',
        json.dumps({"usage": {"type": "duration", "seconds": 15}}).encode(),
        json.dumps({"text": None, "usage": {"type": "duration", "seconds": 15}}).encode(),
        json.dumps({"text": 7}).encode(),
        json.dumps({"text": ["a"]}).encode(),
        b"[" * 100_000,
    ],
)
def test_2xx_without_a_json_object_with_string_text_is_result_unknown(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(200, content=content), OpenAIResultUnknown)


# --- 错误分类 --------------------------------------------------------------------------


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
def test_connection_never_made_is_unavailable(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, OpenAIUnavailable)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_openai_error_shape_5xx_is_unavailable(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, json=error_json("server_error")),
        OpenAIUnavailable,
    )
    assert len(recorder.requests) == 1


def test_5xx_with_an_error_object_but_no_type_is_still_unavailable() -> None:
    fail(lambda _request: httpx2.Response(500, json={"error": {}}), OpenAIUnavailable)


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Bad Gateway</html>",
        b"",
        b"[]",
        json.dumps({"error": SENTINEL}).encode(),
        json.dumps({"error": None}).encode(),
        json.dumps({"error": ["server_error"]}).encode(),
        json.dumps({"type": "error", "message": SENTINEL}).encode(),
    ],
)
@pytest.mark.parametrize("status", [500, 502, 503, 529])
def test_5xx_without_the_openai_error_shape_is_result_unknown(content: bytes, status: int) -> None:
    fail(lambda _request: httpx2.Response(status, content=content), OpenAIResultUnknown)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_result_unknown_and_not_followed(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, headers={"location": "https://example.com/"}),
        OpenAIResultUnknown,
    )
    assert len(recorder.requests) == 1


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
def test_ordinary_429_is_rate_limited_with_bounded_retry_after(
    header: str | None, expected
) -> None:
    headers = {} if header is None else {"retry-after": header}
    error, recorder = fail(
        lambda _request: httpx2.Response(
            429, headers=headers, json=error_json("requests", "rate_limit_exceeded")
        ),
        OpenAIRateLimited,
    )
    assert error.retry_after == expected
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"<html>Too Many Requests</html>",
        json.dumps(error_json("tokens", "rate_limit_exceeded")).encode(),
        json.dumps(error_json(None, "insufficient_quota")).encode(),
        json.dumps(error_json("Insufficient_Quota")).encode(),
        json.dumps({"error": "insufficient_quota"}).encode(),
        json.dumps({"type": "insufficient_quota"}).encode(),
    ],
)
def test_429_not_typed_insufficient_quota_is_an_ordinary_rate_limit(content: bytes) -> None:
    error, _ = fail(lambda _request: httpx2.Response(429, content=content), OpenAIRateLimited)
    assert not isinstance(error, OpenAINotConfigured)


def test_exhausted_balance_429_is_not_configured_and_told_apart_from_a_bad_key() -> None:
    # The body measured on 2026-12-27: the type says quota, the code says credit balance.
    measured = {
        "error": {
            "message": f"You exceeded your current quota. {SENTINEL}",
            "type": "insufficient_quota",
            "param": None,
            "code": "credit_balance_exhausted",
        }
    }
    error, recorder = fail(
        lambda _request: httpx2.Response(429, headers={"retry-after": "30"}, json=measured),
        OpenAIQuotaExhausted,
    )
    assert isinstance(error, OpenAINotConfigured)
    assert not isinstance(error, OpenAIRateLimited)
    assert not hasattr(error, "retry_after")
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_not_configured_but_not_an_exhausted_balance(status: int) -> None:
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


# --- 超时与断线 ------------------------------------------------------------------------


@pytest.mark.parametrize("error", [httpx2.ReadTimeout, httpx2.WriteTimeout])
def test_read_and_write_timeouts_are_timeouts(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    fail(respond, OpenAITimeout)


def test_total_deadline_is_a_timeout() -> None:
    async def slow(_request):
        await asyncio.sleep(1)
        return ok(_request)

    fail(slow, OpenAITimeout, remaining=0.05)


def test_total_deadline_cuts_off_a_body_trickling_in_chunks() -> None:
    class Trickle(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(40):
                await asyncio.sleep(0.05)
                yield b" "
            yield json.dumps(reply_document()).encode()

    fail(lambda _request: httpx2.Response(200, stream=Trickle()), OpenAITimeout, remaining=0.3)


@pytest.mark.parametrize("error", [httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError])
def test_disconnects_after_sending_are_result_unknown(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    _, recorder = fail(respond, OpenAIResultUnknown)
    assert len(recorder.requests) == 1


# --- 不泄漏 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx2.Response(400, json=error_json()),
        lambda _request: httpx2.Response(401, json=error_json()),
        lambda _request: httpx2.Response(429, json=error_json("requests")),
        lambda _request: httpx2.Response(429, json=error_json("insufficient_quota")),
        lambda _request: httpx2.Response(500, json=error_json("server_error")),
        lambda _request: httpx2.Response(502, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(302, headers={"location": f"https://x/{SENTINEL}"}),
        lambda _request: httpx2.Response(200, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(200, json={"text": None, "detail": SENTINEL}),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadTimeout(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadError(SENTINEL, request=request)),
    ],
)
def test_failures_carry_no_key_audio_text_prompt_or_provider_message(respond, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    error, _ = fail(respond, OpenAICallError)
    assert SENTINEL not in str(error)
    assert SENTINEL not in repr(error)
    assert all(SENTINEL not in repr(value) for value in vars(error).values())
    assert error.__cause__ is None and error.__context__ is None
    assert SENTINEL not in caplog.text


def test_success_logs_nothing_with_content(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    reply, _ = call()
    assert SENTINEL.encode() in reply.body
    assert SENTINEL not in caplog.text
    assert SENTINEL not in repr(reply.seconds)
