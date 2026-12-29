"""Transcription form, audio format and rough length (design gate #927 v3 §2.2, §2.3, §7)."""

from __future__ import annotations

import dataclasses
import io
import math
from decimal import Decimal

import audio_samples as samples
import pytest

from app.ai_api import audio_request
from app.ai_api.audio_request import (
    AUDIO_NOT_READABLE,
    AUDIO_TOO_LONG,
    VALIDATION_ERROR,
    AudioRequest,
    AudioRequestError,
    parse_audio_request,
)

BOUNDARY = "----acuvenFormBoundary7MA4YWxkTrZu0gW"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
LIMIT = 300
MODEL = "gpt-transcribe"
SENTINEL = "SENTINEL-5c21e8"

Part = tuple[list[bytes], bytes]


def text(name: str, value: str | bytes, *headers: bytes) -> Part:
    data = value.encode("utf-8") if isinstance(value, str) else value
    disposition = f'Content-Disposition: form-data; name="{name}"'.encode()
    return [disposition, *headers], data


def upload(
    data: bytes,
    filename: str | None = "voice.ogg",
    content_type: str = "audio/ogg",
    *headers: bytes,
    name: str = "file",
) -> Part:
    disposition = f'Content-Disposition: form-data; name="{name}"'
    if filename is not None:
        disposition += f'; filename="{filename}"'
    return [disposition.encode(), f"Content-Type: {content_type}".encode(), *headers], data


def form(*parts: Part, boundary: str = BOUNDARY) -> bytes:
    delimiter = b"--" + boundary.encode()
    body = b"".join(
        delimiter + b"\r\n" + b"\r\n".join(headers) + b"\r\n\r\n" + data + b"\r\n"
        for headers, data in parts
    )
    return body + delimiter + b"--\r\n"


def request_body(audio: bytes, *extra: Part, **upload_options) -> bytes:
    return form(upload(audio, **upload_options), text("model", MODEL), *extra)


def parse(body: bytes, content_type: str | None = CONTENT_TYPE, limit=LIMIT) -> AudioRequest:
    return parse_audio_request(body, content_type, limit)


def rejected(body: bytes, content_type: str | None = CONTENT_TYPE, limit=LIMIT):
    with pytest.raises(AudioRequestError) as caught:
        parse(body, content_type, limit)
    error = caught.value
    # Nothing that held body bytes is chained onto the error.
    assert error.__cause__ is None and error.__context__ is None
    return error.code, error.param


OPUS = samples.ogg_opus(2.0)
WAV = samples.wav(1.5)


# --- 量秒数 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("audio", "audio_format", "expected"),
    [
        pytest.param(samples.ogg_opus(2.0), "ogg", 2.0, id="ogg-opus"),
        pytest.param(
            b"".join(samples.whatsapp_like_opus_pages()),
            "ogg",
            samples.WHATSAPP_LIKE_SECONDS,
            id="ogg-opus-many-pages",
        ),
        pytest.param(samples.wav(1.5), "wav", 1.5, id="wav"),
        pytest.param(samples.flac(1.5), "flac", 1.5, id="flac"),
        pytest.param(samples.m4a(7.3), "m4a", 7.3, id="m4a"),
        pytest.param(samples.m4a(7.3, brand=b"isom"), "m4a", 7.3, id="mp4-isom"),
        pytest.param(samples.mp3(125), "mp3", 125 * samples.MP3_FRAME_SECONDS, id="mp3"),
        pytest.param(
            samples.mp3(125, tag=samples.id3_tag()),
            "mp3",
            125 * samples.MP3_FRAME_SECONDS,
            id="mp3-id3",
        ),
    ],
)
def test_measures_each_format_within_a_second(
    audio: bytes, audio_format: str, expected: float
) -> None:
    result = parse(request_body(audio))
    assert result.format == audio_format
    assert isinstance(result.seconds, Decimal)
    assert abs(result.seconds - Decimal(str(expected))) <= 1
    assert result.audio == audio


def test_format_comes_from_the_content_not_the_name_or_declared_type() -> None:
    result = parse(request_body(WAV, filename="voice.mp3", content_type="audio/mpeg"))
    assert result.format == "wav"
    result = parse(request_body(OPUS, filename="voice", content_type="application/pdf"))
    assert result.format == "ogg"


def test_seconds_go_through_str_not_the_binary_float() -> None:
    # 4,800,016 bytes at 16,000 bytes per second: tinytag gives the float 300.001.
    result = parse(request_body(samples.wav_claiming(4_800_016)), limit=400)
    assert result.seconds == Decimal("300.001")
    assert result.seconds != Decimal(300.001)


def test_tinytag_reads_an_in_memory_object(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    class Recording:
        @staticmethod
        def get(**kwargs):
            seen.update(kwargs)
            return type("Tag", (), {"duration": 1.5})()

    monkeypatch.setattr(audio_request, "TinyTag", Recording)
    parse(request_body(WAV))
    assert isinstance(seen["file_obj"], io.BytesIO)
    assert seen["file_obj"].getvalue() == WAV
    assert seen["filename"] == "audio.wav"


# --- 读不出的音频 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "audio",
    [
        pytest.param(samples.adts_aac(200), id="raw-aac"),
        pytest.param(samples.id3_tag() + samples.adts_aac(200), id="id3-then-raw-aac"),
        pytest.param(samples.webm(), id="webm"),
        pytest.param(samples.amr(), id="amr"),
        pytest.param(samples.m4a(7.3, brand=b"3gp4"), id="3gp"),
        pytest.param(samples.m4a(7.3, brand=b"3g2a"), id="3g2"),
        pytest.param(b"", id="empty"),
        pytest.param(b"not audio at all " * 64, id="unknown"),
        pytest.param(samples.id3_tag(), id="id3-without-frames"),
        pytest.param(samples.id3_tag() + b"garbage" * 100, id="id3-then-garbage"),
        pytest.param(samples.wav_header_only(), id="wav-header-only"),
        pytest.param(samples.mp4_ftyp(), id="mp4-header-only"),
        pytest.param(samples.wav(1.5)[:12], id="wav-truncated-to-riff"),
        pytest.param(samples.flac(1.5)[:10], id="flac-truncated"),
        pytest.param(samples.whatsapp_like_opus_pages()[0], id="ogg-only-opushead"),
    ],
)
def test_unreadable_audio_is_rejected(audio: bytes) -> None:
    assert rejected(request_body(audio)) == (AUDIO_NOT_READABLE, "file")


@pytest.mark.parametrize(
    "duration",
    [None, math.nan, math.inf, -math.inf, 0, 0.0, -1.5, "5", True, Decimal("5")],
)
def test_unusable_tinytag_results_are_not_readable(
    monkeypatch: pytest.MonkeyPatch, duration: object
) -> None:
    class Fake:
        @staticmethod
        def get(**kwargs):
            return type("Tag", (), {"duration": duration})()

    monkeypatch.setattr(audio_request, "TinyTag", Fake)
    assert rejected(request_body(WAV)) == (AUDIO_NOT_READABLE, "file")


@pytest.mark.parametrize(
    "exception", [RuntimeError(SENTINEL), MemoryError(), IndexError(), ZeroDivisionError()]
)
def test_any_tinytag_exception_is_not_readable(
    monkeypatch: pytest.MonkeyPatch, exception: Exception
) -> None:
    class Failing:
        @staticmethod
        def get(**kwargs):
            raise exception

    monkeypatch.setattr(audio_request, "TinyTag", Failing)
    with pytest.raises(AudioRequestError) as caught:
        parse(request_body(WAV))
    assert (caught.value.code, caught.value.param) == (AUDIO_NOT_READABLE, "file")
    assert caught.value.__context__ is None
    assert SENTINEL not in str(caught.value)


# --- 看不出问题的音频 ------------------------------------------------------------------


def test_forged_wav_length_passes_with_the_length_read() -> None:
    # Declares 200 s of data, carries one second.
    audio = samples.wav_claiming(200 * 16_000, actual=bytes(16_000))
    assert parse(request_body(audio)).seconds == Decimal("200.0")


def test_forged_mp4_length_passes_with_the_length_read() -> None:
    assert parse(request_body(samples.m4a(250))).seconds == Decimal("250.0")


def test_truncated_mp3_that_still_has_a_length_passes() -> None:
    audio = samples.mp3(125, tag=samples.id3_tag())
    result = parse(request_body(audio[: len(audio) // 2 + 100]))
    assert result.format == "mp3"
    assert result.seconds > 0


def test_truncated_ogg_that_still_has_a_length_passes() -> None:
    pages = samples.whatsapp_like_opus_pages()
    result = parse(request_body(b"".join(pages[: len(pages) // 2])))
    assert result.format == "ogg"
    assert 0 < result.seconds < Decimal(str(samples.WHATSAPP_LIKE_SECONDS))


# --- 时长边界 --------------------------------------------------------------------------


def test_length_exactly_at_the_limit_is_accepted() -> None:
    # 300 s at 16,000 bytes per second.
    assert parse(request_body(samples.wav_claiming(4_800_000))).seconds == 300


def test_one_millisecond_over_the_limit_is_too_long() -> None:
    assert rejected(request_body(samples.wav_claiming(4_800_016))) == (AUDIO_TOO_LONG, "file")


def test_limit_boundary_with_a_real_one_second_file() -> None:
    assert parse(request_body(samples.wav(1.0)), limit=1).seconds == 1
    assert parse(request_body(samples.wav(1.0)), limit=Decimal("1.000")).seconds == 1
    assert rejected(request_body(samples.wav(1.001)), limit=1) == (AUDIO_TOO_LONG, "file")


# --- 表单 ------------------------------------------------------------------------------


def test_minimal_form_parses() -> None:
    result = parse(request_body(OPUS))
    assert result.model == MODEL
    assert result.languages == ()
    assert result.prompt is None
    assert result.format == "ogg"


def test_full_form_parses() -> None:
    body = request_body(
        OPUS,
        text("languages[]", "zh"),
        text("languages[]", "ms"),
        text("languages[]", "en"),
        text("prompt", "马来西亚的客服对话"),
        text("response_format", "json"),
    )
    result = parse(body)
    assert result.languages == ("zh", "ms", "en")
    assert result.prompt == "马来西亚的客服对话"


def test_fields_may_come_in_any_order() -> None:
    body = form(text("prompt", "hi"), text("model", MODEL), upload(OPUS))
    assert parse(body).prompt == "hi"


def test_model_is_only_checked_for_shape() -> None:
    # Whether a model is allowed is the route's decision.
    assert parse(form(upload(OPUS), text("model", "whisper-1"))).model == "whisper-1"
    for model in ("", "bad model", "-leading", "x" * 129, "gpt\n"):
        assert rejected(form(upload(OPUS), text("model", model))) == (VALIDATION_ERROR, "model")


def test_result_is_immutable() -> None:
    result = parse(request_body(OPUS))
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.model = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "",
        "application/json",
        "application/x-www-form-urlencoded",
        f"multipart/mixed; boundary={BOUNDARY}",
        "multipart/form-data",
        "multipart/form-data; boundary=",
        'multipart/form-data; boundary="has-trailing-space "',
        "multipart/form-data; boundary=bad{boundary}",
        "multipart/form-data; boundary=" + "b" * 71,
    ],
)
def test_bad_content_type_or_boundary_is_rejected(content_type: str | None) -> None:
    assert rejected(request_body(OPUS), content_type) == (VALIDATION_ERROR, None)


def test_content_type_is_case_insensitive_and_boundary_may_be_quoted() -> None:
    assert parse(request_body(OPUS), f'Multipart/Form-Data; boundary="{BOUNDARY}"').model == MODEL


def test_body_with_another_boundary_is_rejected() -> None:
    body = form(upload(OPUS), text("model", MODEL), boundary="other-boundary")
    assert rejected(body) == (VALIDATION_ERROR, None)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(request_body(OPUS)[: -len(b"--\r\n")], id="no-closing-delimiter"),
        pytest.param(request_body(OPUS)[:-200], id="cut-inside-a-part"),
        pytest.param(request_body(OPUS) + b"epilogue", id="data-after-closing"),
        pytest.param(b"", id="empty-body"),
        pytest.param(b"garbage" + request_body(OPUS), id="preamble"),
        pytest.param(b"\r\n" + request_body(OPUS), id="leading-crlf"),
        pytest.param(b"garbage\r\n" + request_body(OPUS), id="preamble-line"),
    ],
)
def test_incomplete_or_malformed_body_is_rejected(body: bytes) -> None:
    assert rejected(body) == (VALIDATION_ERROR, None)


@pytest.mark.parametrize(
    "name", ["stream", "temperature", "languages", "timestamp_granularities[]", SENTINEL]
)
def test_unknown_field_is_rejected_without_its_name(name: str) -> None:
    code, param = rejected(request_body(OPUS, text(name, "true")))
    assert (code, param) == (VALIDATION_ERROR, None)


def test_part_without_a_name_is_rejected() -> None:
    part = ([b"Content-Disposition: form-data"], b"x")
    assert rejected(request_body(OPUS, part)) == (VALIDATION_ERROR, None)


def test_part_that_is_not_form_data_is_rejected() -> None:
    part = ([b'Content-Disposition: attachment; name="prompt"'], b"x")
    assert rejected(request_body(OPUS, part)) == (VALIDATION_ERROR, None)


@pytest.mark.parametrize(
    ("name", "value"), [("model", MODEL), ("prompt", "hi"), ("response_format", "json")]
)
def test_repeated_scalar_field_is_rejected(name: str, value: str) -> None:
    # Same value twice still fails: a repeat is refused, not resolved.
    parts = [upload(OPUS), text(name, value), text(name, value)]
    if name != "model":
        parts.append(text("model", MODEL))
    assert rejected(form(*parts)) == (VALIDATION_ERROR, name)


def test_two_files_are_rejected() -> None:
    body = form(upload(OPUS), upload(OPUS), text("model", MODEL))
    assert rejected(body) == (VALIDATION_ERROR, "file")


def test_missing_file_is_rejected() -> None:
    assert rejected(form(text("model", MODEL))) == (VALIDATION_ERROR, "file")


@pytest.mark.parametrize("filename", [None, "", " "])
def test_file_without_a_file_name_is_rejected(filename: str | None) -> None:
    assert rejected(request_body(OPUS, filename=filename)) == (VALIDATION_ERROR, "file")


def test_missing_model_is_rejected() -> None:
    assert rejected(form(upload(OPUS))) == (VALIDATION_ERROR, "model")


def test_text_field_sent_as_a_file_is_rejected() -> None:
    body = form(upload(OPUS), upload(MODEL.encode(), filename="m.txt", name="model"))
    assert rejected(body) == (VALIDATION_ERROR, "model")


@pytest.mark.parametrize("response_format", ["verbose_json", "text", "srt", "vtt", "JSON", ""])
def test_only_json_response_format_is_accepted(response_format: str) -> None:
    body = request_body(OPUS, text("response_format", response_format))
    assert rejected(body) == (VALIDATION_ERROR, "response_format")


def test_non_utf8_text_is_rejected() -> None:
    body = request_body(OPUS, text("prompt", "café".encode("latin-1")))
    assert rejected(body) == (VALIDATION_ERROR, "prompt")


@pytest.mark.parametrize("name", ["model", "prompt", "file"])
def test_content_transfer_encoding_is_rejected(name: str) -> None:
    encoding = b"Content-Transfer-Encoding: base64"
    if name == "file":
        body = form(upload(OPUS, "voice.ogg", "audio/ogg", encoding), text("model", MODEL))
    elif name == "model":
        body = form(upload(OPUS), text("model", MODEL, encoding))
    else:
        body = request_body(OPUS, text("prompt", "hi", encoding))
    assert rejected(body) == (VALIDATION_ERROR, name)


def test_at_most_sixteen_parts() -> None:
    # Too many parts is reported before the languages[] count, without a field name.
    many = [text("languages[]", "en")] * 15
    assert rejected(request_body(OPUS, *many)) == (VALIDATION_ERROR, None)


def test_text_field_over_eight_kilobytes_is_rejected() -> None:
    body = request_body(OPUS, text("prompt", "a" * (8 * 1024 + 1)))
    assert rejected(body) == (VALIDATION_ERROR, "prompt")
    body = form(upload(OPUS), text("model", "m" * (8 * 1024 + 1)))
    assert rejected(body) == (VALIDATION_ERROR, "model")


def test_part_headers_are_bounded() -> None:
    part = text("prompt", "hi", b"X-Filler: " + b"a" * (8 * 1024))
    assert rejected(request_body(OPUS, part)) == (VALIDATION_ERROR, None)


def test_file_name_may_be_utf8_or_rfc2231() -> None:
    part = (
        [b"Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''%E8%AF%AD%E9%9F%B3.ogg"],
        OPUS,
    )
    assert parse(form(part, text("model", MODEL))).format == "ogg"


# --- 表单上限 --------------------------------------------------------------------------


def test_languages_zero_to_five_are_accepted() -> None:
    assert parse(request_body(OPUS)).languages == ()
    five = ["zh", "zh-cn", "es-419", "yue", "en-us"]
    result = parse(request_body(OPUS, *(text("languages[]", code) for code in five)))
    assert result.languages == tuple(five)


def test_six_languages_are_rejected() -> None:
    six = [text("languages[]", code) for code in ("zh", "ms", "en", "ta", "ja", "ko")]
    assert rejected(request_body(OPUS, *six)) == (VALIDATION_ERROR, "languages[]")


@pytest.mark.parametrize(
    "code",
    [
        "",
        "z",
        "ZH",
        "zh-CN",
        "zh_cn",
        "zhcn",
        "en-",
        "en-a",
        "en-abcde",
        "zh-hans-cn",
        "en-us ",
        " en",
        "e1",
        "中文",
        "en\n",
    ],
)
def test_invalid_language_code_is_rejected(code: str) -> None:
    body = request_body(OPUS, text("languages[]", "en"), text("languages[]", code))
    assert rejected(body) == (VALIDATION_ERROR, "languages[]")


def test_prompt_of_a_thousand_characters_is_accepted() -> None:
    prompt = "语" * 1000
    assert parse(request_body(OPUS, text("prompt", prompt))).prompt == prompt


def test_prompt_over_a_thousand_characters_is_rejected() -> None:
    body = request_body(OPUS, text("prompt", "a" * 1001))
    assert rejected(body) == (VALIDATION_ERROR, "prompt")


# --- 内容不外泄 ------------------------------------------------------------------------


def test_errors_and_repr_carry_no_content() -> None:
    audio = samples.mp3(10, tag=samples.id3_tag(SENTINEL.encode()))
    filename = f"{SENTINEL}.mp3"
    prompt = text("prompt", SENTINEL)

    result = parse(request_body(audio, prompt, filename=filename))
    assert SENTINEL not in repr(result)
    assert SENTINEL in result.prompt

    failures = [
        request_body(audio, prompt, text(SENTINEL, SENTINEL), filename=filename),
        request_body(audio, prompt, text("prompt", SENTINEL), filename=filename),
        request_body(audio, text("prompt", SENTINEL * 200), filename=filename),
        request_body(samples.adts_aac(10) + SENTINEL.encode(), prompt, filename=filename),
        request_body(
            samples.wav_claiming(10**8, actual=SENTINEL.encode()), prompt, filename=filename
        ),
        request_body(audio, prompt, text("prompt", SENTINEL.encode("utf-16"))),
        form(upload(audio, filename=filename), boundary="x" + SENTINEL),
    ]
    for body in failures:
        with pytest.raises(AudioRequestError) as caught:
            parse(body)
        for rendered in (str(caught.value), repr(caught.value), repr(caught.value.args)):
            assert SENTINEL not in rendered
        assert caught.value.param in {
            None,
            "file",
            "model",
            "languages[]",
            "prompt",
            "response_format",
        }
