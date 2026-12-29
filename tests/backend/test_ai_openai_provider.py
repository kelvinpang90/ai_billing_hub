"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import wave
from decimal import Decimal

import httpx2
import pytest

from app.ai_api.audio_request import AudioFormat, AudioRequest, parse_audio_request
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

SENTINEL = "SENTINEL-4b1d-Do-Not-Leak"
KEY = f"sk-proj-{SENTINEL}"
CATALOG_MODEL = "gpt-transcribe"
AUDIO = b"OggS" + SENTINEL.encode() + bytes(range(256))
PROMPT = f"提示 {SENTINEL}"
REQUEST = AudioRequest(
    audio=AUDIO,
    format="ogg",
    seconds=Decimal("14.65"),
    model="caller-alias",
    languages=("zh-cn", "ms", "en"),
    prompt=PROMPT,
)
# httpx2 adds these on every request; anything else on the wire is a business header.
TRANSPORT_HEADERS = {"host", "accept", "accept-encoding", "connection", "user-agent"}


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
    return run(transcribe(request, CATALOG_MODEL, key, 5, transport=transport)), recorder


def fail(respond, error: type[OpenAICallError], *, key: str | None = KEY) -> tuple:
    recorder = Recorder(respond)
    transport = httpx2.MockTransport(recorder)
    with pytest.raises(error) as caught:
        run(transcribe(REQUEST, CATALOG_MODEL, key, 5, transport=transport))
    return caught.value, recorder


def error_json(error_type: str = "server_error", code: str | None = None) -> dict:
    return {"error": {"message": SENTINEL, "type": error_type, "param": None, "code": code}}


def ok(_request) -> httpx2.Response:
    return httpx2.Response(200, json=reply_document())


def form_parts(request: httpx2.Request) -> list[tuple[list[str], bytes]]:
    """Split the sent multipart body into (header lines, value) per part, in order."""
    content_type = request.headers["content-type"]
    prefix = "multipart/form-data; boundary="
    assert content_type.startswith(prefix)
    boundary = content_type.removeprefix(prefix)
    start = f"--{boundary}\r\n".encode()
    end = f"\r\n--{boundary}--\r\n".encode()
    body = request.content
    assert body.startswith(start)
    assert body.endswith(end)
    parts = []
    for chunk in body[len(start) : -len(end)].split(f"\r\n--{boundary}\r\n".encode()):
        head, separator, value = chunk.partition(b"\r\n\r\n")
        assert separator
        parts.append((head.decode().split("\r\n"), value))
    return parts


def text_part(name: str, value: str) -> tuple[list[str], bytes]:
    return [f'Content-Disposition: form-data; name="{name}"'], value.encode()


def file_part(extension: str, audio: bytes) -> tuple[list[str], bytes]:
    return [
        f'Content-Disposition: form-data; name="file"; filename="audio.{extension}"',
        "Content-Type: application/octet-stream",
    ], audio


def test_sends_the_rebuilt_form_field_by_field() -> None:
    _, recorder = call(ok)
    [request] = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/audio/transcriptions"
    assert form_parts(request) == [
        text_part("model", CATALOG_MODEL),
        text_part("languages[]", "zh-cn"),
        text_part("languages[]", "ms"),
        text_part("languages[]", "en"),
        text_part("prompt", PROMPT),
        text_part("response_format", "json"),
        file_part("ogg", AUDIO),
    ]
    # The catalog code is sent, never the caller's model name.
    assert b"caller-alias" not in request.content


def test_sends_only_the_business_headers() -> None:
    _, recorder = call(ok)
    [request] = recorder.requests
    business = {name.lower() for name in request.headers} - TRANSPORT_HEADERS - {"content-length"}
    assert business == {"authorization", "content-type"}
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-length"] == str(len(request.content))


def test_languages_and_prompt_are_left_out_when_absent() -> None:
    bare = AudioRequest(
        audio=AUDIO, format="ogg", seconds=Decimal(1), model="m", languages=(), prompt=None
    )
    _, recorder = call(ok, request=bare)
    [request] = recorder.requests
    assert form_parts(request) == [
        text_part("model", CATALOG_MODEL),
        text_part("response_format", "json"),
        file_part("ogg", AUDIO),
    ]


@pytest.mark.parametrize(
    ("audio_format", "extension"),
    [("ogg", "ogg"), ("m4a", "m4a"), ("mp3", "mp3"), ("wav", "wav"), ("flac", "flac")],
)
def test_file_name_is_audio_with_the_format_extension(
    audio_format: AudioFormat, extension: str
) -> None:
    request = AudioRequest(
        audio=AUDIO, format=audio_format, seconds=Decimal(1), model="m", languages=(), prompt=None
    )
    _, recorder = call(ok, request=request)
    assert form_parts(recorder.requests[0])[-1] == file_part(extension, AUDIO)


def test_the_boundary_never_occurs_in_any_part() -> None:
    _, recorder = call(ok)
    [request] = recorder.requests
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    assert request.content.count(boundary) == len(form_parts(request)) + 1


def _wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(b"\x00\x00" * 8000)
    return buffer.getvalue()


def test_the_caller_file_name_is_not_forwarded() -> None:
    audio = _wav()
    boundary = "caller-boundary"
    odd_name = f'../{SENTINEL} 张三 "13800138000".OPUS'
    incoming = b"".join(
        [
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="model"\r\n\r\ngpt-transcribe\r\n',
            f"--{boundary}\r\n".encode(),
            b"Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''"
            + "".join(f"%{byte:02X}" for byte in odd_name.encode()).encode()
            + b"\r\nContent-Type: audio/ogg; codecs=opus\r\n\r\n",
            audio,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
    )
    parsed = parse_audio_request(incoming, f"multipart/form-data; boundary={boundary}", 300)

    _, recorder = call(ok, request=parsed)
    [request] = recorder.requests
    assert SENTINEL.encode() not in request.content
    assert b"OPUS" not in request.content and b"audio/ogg" not in request.content
    assert boundary.encode() not in request.content
    assert form_parts(request) == [
        text_part("model", CATALOG_MODEL),
        text_part("response_format", "json"),
        file_part("wav", audio),
    ]
    # The rebuilt form is itself a form the Hub accepts.
    again = parse_audio_request(request.content, request.headers["content-type"], 300)
    assert (again.audio, again.format, again.model) == (audio, "wav", CATALOG_MODEL)


def test_success_returns_response_bytes_unchanged_with_seconds() -> None:
    raw = (
        b'{"zeta": [1, {"x": null}],  "text":"\\u4f60\\u597d",'
        b' "usage": {"type": "duration", "seconds": 15, "future": 1}}'
    )
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds == Decimal(15)
    assert type(reply.seconds) is Decimal


def test_empty_text_is_a_success() -> None:
    reply, _ = call(lambda _request: httpx2.Response(200, json=reply_document(text="")))
    assert reply.seconds == Decimal(15)


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (b"15", "15"),
        (b"14.65", "14.65"),
        (b"14.649999999999999", "14.649999999999999"),
        (b"1e1", "1E+1"),
        (b"0.000000001", "1E-9"),
        (b"0", "0"),
        (b"-3", "-3"),
        (b"86401", "86401"),
    ],
)
def test_duration_seconds_are_read_as_decimal_without_float(seconds: bytes, expected: str) -> None:
    # Out-of-range values are returned as read; the range check is the caller's (§2.4).
    raw = b'{"text": "x", "usage": {"type": "duration", "seconds": ' + seconds + b"}}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert type(reply.seconds) is Decimal
    assert str(reply.seconds) == expected


@pytest.mark.parametrize(
    "usage",
    [
        b'{"type": "duration", "seconds": true}',
        b'{"type": "duration", "seconds": false}',
        b'{"type": "duration", "seconds": "15"}',
        b'{"type": "duration", "seconds": null}',
        b'{"type": "duration", "seconds": [15]}',
        b'{"type": "duration", "seconds": NaN}',
        b'{"type": "duration", "seconds": Infinity}',
        b'{"type": "duration", "seconds": -Infinity}',
        b'{"type": "duration"}',
        b'{"seconds": 15}',
        b'{"type": "Duration", "seconds": 15}',
        b'{"type": "tokens", "input_tokens": 10, "output_tokens": 3, "total_tokens": 13}',
        b'{"type": "tokens", "seconds": 15}',
        b"null",
        b"15",
        b"[]",
    ],
)
def test_unusable_seconds_give_none_but_still_succeed(usage: bytes) -> None:
    raw = b'{"text": "x", "usage": ' + usage + b"}"
    reply, _ = call(lambda _request: httpx2.Response(200, content=raw))
    assert reply.body == raw
    assert reply.seconds is None


def test_missing_usage_gives_none_but_still_succeeds() -> None:
    reply, _ = call(lambda _request: httpx2.Response(200, json={"text": "x"}))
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
        json.dumps({"text": None}).encode(),
        json.dumps({"text": 7}).encode(),
        json.dumps({"text": ["x"]}).encode(),
        b'{"text": NaN}',
        b"[" * 100_000,
    ],
)
def test_2xx_without_an_object_with_string_text_is_result_unknown(content: bytes) -> None:
    fail(lambda _request: httpx2.Response(200, content=content), OpenAIResultUnknown)


@pytest.mark.parametrize("key", ["", None])
def test_missing_key_is_not_configured_and_sends_nothing(key: str | None) -> None:
    error, recorder = fail(ok, OpenAINotConfigured, key=key)
    assert not isinstance(error, OpenAIQuotaExhausted)
    assert recorder.requests == []


def test_quota_exhausted_429_is_not_configured_and_distinct() -> None:
    # The body measured on 2026-12-27: `type` is insufficient_quota, `code` is not.
    document = error_json("insufficient_quota", "credit_balance_exhausted")
    error, recorder = fail(
        lambda _request: httpx2.Response(429, headers={"retry-after": "30"}, json=document),
        OpenAIQuotaExhausted,
    )
    assert isinstance(error, OpenAINotConfigured)
    assert not isinstance(error, OpenAIRateLimited)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        json.dumps(error_json("rate_limit_exceeded", "rate_limit_exceeded")).encode(),
        json.dumps(error_json("requests", "insufficient_quota")).encode(),
        json.dumps({"type": "insufficient_quota"}).encode(),
        json.dumps({"error": "insufficient_quota"}).encode(),
        b"insufficient_quota",
        b"",
    ],
)
def test_other_429_is_rate_limited(content: bytes) -> None:
    error, recorder = fail(
        lambda _request: httpx2.Response(429, headers={"retry-after": "30"}, content=content),
        OpenAIRateLimited,
    )
    assert not isinstance(error, OpenAINotConfigured)
    assert error.retry_after == 30
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    ("header", "expected"),
    [("1", 1), ("3600", 3600), ("0", None), ("3601", None), ("1.5", None), (None, None)],
)
def test_429_retry_after_is_bounded(header: str | None, expected) -> None:
    headers = {} if header is None else {"retry-after": header}
    error, _ = fail(
        lambda _request: httpx2.Response(429, headers=headers, json=error_json("requests")),
        OpenAIRateLimited,
    )
    assert error.retry_after == expected


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_not_configured_not_quota(status: int) -> None:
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
        json.dumps({"error": {"type": 7, "message": SENTINEL}}).encode(),
        json.dumps({"error": {"message": SENTINEL}}).encode(),
        json.dumps({"error": SENTINEL}).encode(),
        json.dumps({"type": "invalid_request_error"}).encode(),
    ],
)
def test_rejected_error_type_falls_back_to_unknown(content: bytes) -> None:
    error, _ = fail(lambda _request: httpx2.Response(400, content=content), OpenAIRejected)
    assert error.error_type == "unknown"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 529])
@pytest.mark.parametrize(
    "document",
    [error_json(), {"error": {"message": SENTINEL}}, {"error": {}}],
)
def test_openai_error_shape_5xx_is_unavailable(status: int, document: dict) -> None:
    _, recorder = fail(lambda _request: httpx2.Response(status, json=document), OpenAIUnavailable)
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 529])
@pytest.mark.parametrize(
    "content",
    [
        b"<html>Bad Gateway</html>",
        b"",
        b"[]",
        json.dumps({"error": SENTINEL}).encode(),
        json.dumps({"error": None}).encode(),
        json.dumps({"type": "error", "message": SENTINEL}).encode(),
    ],
)
def test_5xx_without_openai_error_shape_is_result_unknown(status: int, content: bytes) -> None:
    fail(lambda _request: httpx2.Response(status, content=content), OpenAIResultUnknown)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_result_unknown_and_not_followed(status: int) -> None:
    _, recorder = fail(
        lambda _request: httpx2.Response(status, headers={"location": "https://example.com/"}),
        OpenAIResultUnknown,
    )
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("error", [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout])
def test_connection_never_made_is_unavailable(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    _, recorder = fail(respond, OpenAIUnavailable)
    assert len(recorder.requests) == 1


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
        run(transcribe(REQUEST, CATALOG_MODEL, KEY, 0.05, transport=httpx2.MockTransport(recorder)))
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
        run(transcribe(REQUEST, CATALOG_MODEL, KEY, 0.3, transport=httpx2.MockTransport(respond)))


def test_no_remaining_time_is_a_timeout_and_sends_nothing() -> None:
    recorder = Recorder(ok)
    with pytest.raises(OpenAITimeout):
        run(transcribe(REQUEST, CATALOG_MODEL, KEY, 0, transport=httpx2.MockTransport(recorder)))
    assert recorder.requests == []


@pytest.mark.parametrize("error", [httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError])
def test_disconnects_after_sending_are_result_unknown(error: type[Exception]) -> None:
    def respond(request):
        raise error(SENTINEL, request=request)

    _, recorder = fail(respond, OpenAIResultUnknown)
    assert len(recorder.requests) == 1


def test_the_reply_repr_carries_no_transcript() -> None:
    reply, _ = call(ok)
    assert SENTINEL not in repr(reply)


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx2.Response(400, json=error_json()),
        lambda _request: httpx2.Response(401, json=error_json()),
        lambda _request: httpx2.Response(429, json=error_json("insufficient_quota")),
        lambda _request: httpx2.Response(429, json=error_json()),
        lambda _request: httpx2.Response(500, json=error_json()),
        lambda _request: httpx2.Response(502, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(200, content=SENTINEL.encode()),
        lambda _request: httpx2.Response(200, json={"text": None, "detail": SENTINEL}),
        lambda request: (_ for _ in ()).throw(httpx2.ConnectError(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadTimeout(SENTINEL, request=request)),
        lambda request: (_ for _ in ()).throw(httpx2.ReadError(SENTINEL, request=request)),
    ],
)
def test_failures_carry_no_audio_prompt_text_provider_message_or_key(respond, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    error, _ = fail(respond, OpenAICallError)
    assert SENTINEL not in str(error)
    assert SENTINEL not in repr(error)
    assert all(SENTINEL not in repr(value) for value in vars(error).values())
    assert error.__cause__ is None and error.__context__ is None
    assert SENTINEL not in caplog.text


def test_success_logs_nothing_sensitive(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    call(ok)
    assert SENTINEL not in caplog.text
