"""Transcription request form, audio format and rough length (design gate #927 v3 §2.2, §2.3).

Validation only: no routing, no database, no network. Synchronous: parsing an untrusted
audio file takes CPU, so the caller runs it in a thread.

The form is parsed straight from the in-memory body with python-multipart's low-level
parser; the FastAPI and Starlette form parsers spool large files to temporary files (INV-9).
Errors carry a code and at most one name from the field allowlist, never audio, prompt,
file names or the names of unknown fields; nothing here is logged.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from email.message import Message
from typing import Final, Literal

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser
from tinytag import TinyTag

from app.ai_api.client_rules import MODEL_PATTERN

VALIDATION_ERROR: Final = "VALIDATION_ERROR"
AUDIO_NOT_READABLE: Final = "AUDIO_NOT_READABLE"
AUDIO_TOO_LONG: Final = "AUDIO_TOO_LONG"

FILE_FIELD: Final = "file"
MODEL_FIELD: Final = "model"
LANGUAGES_FIELD: Final = "languages[]"
PROMPT_FIELD: Final = "prompt"
RESPONSE_FORMAT_FIELD: Final = "response_format"
_TEXT_FIELDS: Final = frozenset({MODEL_FIELD, LANGUAGES_FIELD, PROMPT_FIELD, RESPONSE_FORMAT_FIELD})
_FIELDS: Final = _TEXT_FIELDS | {FILE_FIELD}
# `languages[]` is the one array field; any other field given twice is rejected so the
# validated value is the forwarded value.
_SCALAR_FIELDS: Final = frozenset({MODEL_FIELD, PROMPT_FIELD, RESPONSE_FORMAT_FIELD})

MAX_PARTS: Final = 16
MAX_TEXT_BYTES: Final = 8 * 1024
MAX_PART_HEADER_BYTES: Final = 8 * 1024
MAX_LANGUAGES: Final = 5
MAX_PROMPT_CHARS: Final = 1000
RESPONSE_FORMAT: Final = "json"

_MODEL: Final = re.compile(MODEL_PATTERN)
# Two or three lowercase letters, then at most one region or variant such as `cn` or `419`.
_LANGUAGE: Final = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,4})?")
# RFC 2046 §5.1.1: 1 to 70 bchars, the last one not a space.
_BOUNDARY: Final = re.compile(r"[0-9A-Za-z'()+_,./:=? -]{0,69}[0-9A-Za-z'()+_,./:=?-]")

AudioFormat = Literal["ogg", "wav", "flac", "m4a", "mp3"]


class AudioRequestError(ValueError):
    """Rejected request: one of the three codes, and an allowlisted field name or None."""

    def __init__(self, code: str, param: str | None) -> None:
        super().__init__(f"{code}: {param}")
        self.code = code
        self.param = param


@dataclass(frozen=True)
class AudioRequest:
    audio: bytes = field(repr=False)
    format: AudioFormat
    # Rough length, only for the limit; billing uses the provider's seconds (§2.4).
    seconds: Decimal
    model: str
    languages: tuple[str, ...]
    prompt: str | None = field(repr=False)


class _Rejected(Exception):
    """Raised inside parser callbacks; re-raised as AudioRequestError outside the parser."""

    def __init__(self, param: str | None) -> None:
        super().__init__()
        self.param = param


class _Form:
    """Parser callbacks that collect the parts and apply the per-part rules as they arrive."""

    def __init__(self) -> None:
        self.parts = 0
        self.ended = False
        self.file: bytes | None = None
        self.texts: dict[str, list[str]] = {}
        self._file_seen = False
        self._reset_part()

    def _reset_part(self) -> None:
        self._headers: list[tuple[str, bytes]] = []
        self._header_field = bytearray()
        self._header_value = bytearray()
        self._header_bytes = 0
        self._name: str | None = None
        self._is_file = False
        self._chunks: list[bytes] = []
        self._size = 0

    def callbacks(self) -> dict:
        return {
            "on_part_begin": self._part_begin,
            "on_header_field": self._header_field_data,
            "on_header_value": self._header_value_data,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._part_data,
            "on_part_end": self._part_end,
            "on_end": self._end,
        }

    def _part_begin(self) -> None:
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise _Rejected(None)
        self._reset_part()

    def _count_header(self, size: int) -> None:
        self._header_bytes += size
        if self._header_bytes > MAX_PART_HEADER_BYTES:
            raise _Rejected(None)

    def _header_field_data(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_field += data[start:end]

    def _header_value_data(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._header_value += data[start:end]

    def _header_end(self) -> None:
        name = self._header_field.decode("latin-1").lower()
        self._headers.append((name, bytes(self._header_value)))
        self._header_field = bytearray()
        self._header_value = bytearray()

    def _headers_finished(self) -> None:
        dispositions = [value for name, value in self._headers if name == "content-disposition"]
        if len(dispositions) != 1:
            raise _Rejected(None)
        message = Message()
        message["content-disposition"] = dispositions[0].decode("latin-1")
        if message.get_content_disposition() != "form-data":
            raise _Rejected(None)
        name = message.get_param("name", header="content-disposition")
        if not isinstance(name, str) or name not in _FIELDS:
            raise _Rejected(None)
        if any(header == "content-transfer-encoding" for header, _ in self._headers):
            raise _Rejected(name)
        filename = message.get_filename()
        if name == FILE_FIELD:
            if self._file_seen or not filename:
                raise _Rejected(FILE_FIELD)
            self._file_seen = True
            self._is_file = True
        elif filename is not None or (name in _SCALAR_FIELDS and name in self.texts):
            raise _Rejected(name)
        else:
            # Registered now so a repeat is caught at its headers, before its data.
            self.texts.setdefault(name, [])
        self._name = name

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._is_file:
            self._size += end - start
            if self._size > MAX_TEXT_BYTES:
                raise _Rejected(self._name)
        self._chunks.append(data[start:end])

    def _part_end(self) -> None:
        data = b"".join(self._chunks)
        self._chunks = []
        if self._is_file:
            self.file = data
            return
        text = _utf8(data)
        if text is None:
            raise _Rejected(self._name)
        self.texts[self._name].append(text)

    def _end(self) -> None:
        self.ended = True


def _utf8(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _boundary(content_type: str | None) -> bytes | None:
    if content_type is None:
        return None
    message = Message()
    message["content-type"] = content_type
    if message.get_content_type() != "multipart/form-data":
        return None
    boundary = message.get_param("boundary")
    if not isinstance(boundary, str) or _BOUNDARY.fullmatch(boundary) is None:
        return None
    return boundary.encode("ascii")


def _parse_form(body: bytes, content_type: str | None) -> _Form:
    boundary = _boundary(content_type)
    if boundary is None:
        raise AudioRequestError(VALIDATION_ERROR, None)
    # The parser skips any preamble, including a whole part not preceded by CRLF; none is allowed.
    if not body.startswith(b"--" + boundary + b"\r\n"):
        raise AudioRequestError(VALIDATION_ERROR, None)
    form = _Form()
    rejected = False
    param: str | None = None
    try:
        parser = MultipartParser(boundary, form.callbacks())
        parser.write(body)
        parser.finalize()
    except _Rejected as exc:
        rejected, param = True, exc.param
    except MultipartParseError:
        # Its message can quote body bytes, so it is dropped rather than chained.
        rejected = True
    # The parser accepts any epilogue after the closing delimiter; only a final CRLF is allowed.
    closing = b"--" + boundary + b"--"
    complete = form.ended and (body.endswith(closing) or body.endswith(closing + b"\r\n"))
    # Raised outside the except blocks so nothing holding body bytes is chained.
    if rejected or not complete:
        raise AudioRequestError(VALIDATION_ERROR, param if rejected else None)
    return form


def _is_mp3(audio: bytes) -> bool:
    offset = 0
    if audio.startswith(b"ID3") and len(audio) >= 10:
        size = audio[6:10]
        if any(byte & 0x80 for byte in size):
            return False
        offset = 10 + (size[0] << 21 | size[1] << 14 | size[2] << 7 | size[3])
        if audio[5] & 0x10:
            offset += 10  # ID3v2.4 footer
    header = audio[offset : offset + 4]
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return False
    version = header[1] >> 3 & 0b11
    layer = header[1] >> 1 & 0b11
    bitrate = header[2] >> 4
    sample_rate = header[2] >> 2 & 0b11
    # Layer bits 00 after the sync word is an AAC ADTS header (raw AAC): tinytag measures
    # it wrongly (§2.3), so it is not MP3. Free-format and reserved values are not frames.
    return version != 0b01 and layer == 0b01 and bitrate not in (0, 15) and sample_rate != 0b11


def _audio_format(audio: bytes) -> AudioFormat | None:
    """Format from the leading bytes only; file name and declared type are not consulted."""
    if audio.startswith(b"OggS"):
        return "ogg"
    if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
        return "wav"
    if audio.startswith(b"fLaC"):
        return "flac"
    if audio[4:8] == b"ftyp" and len(audio) >= 12:
        # Major brand 3g*: 3GP, usually AMR inside.
        return None if audio[8:10] == b"3g" else "m4a"
    if _is_mp3(audio):
        return "mp3"
    return None


def _seconds(audio: bytes, audio_format: AudioFormat) -> Decimal | None:
    try:
        # The name only picks tinytag's parser for the format already recognized; with a
        # file object given, tinytag reads that object and opens nothing.
        duration = TinyTag.get(
            filename=f"audio.{audio_format}", file_obj=io.BytesIO(audio)
        ).duration
    except Exception:
        return None
    if (
        isinstance(duration, bool)
        or not isinstance(duration, int | float)
        or not math.isfinite(duration)
        or duration <= 0
    ):
        return None
    # Through str so the value is the short decimal tinytag meant, not the binary float.
    return Decimal(str(duration))


def parse_audio_request(
    body: bytes, content_type: str | None, max_seconds: int | Decimal
) -> AudioRequest:
    """Validate a transcription form and measure its audio; raise AudioRequestError."""
    form = _parse_form(body, content_type)
    if form.file is None:
        raise AudioRequestError(VALIDATION_ERROR, FILE_FIELD)
    models = form.texts.get(MODEL_FIELD)
    if not models or _MODEL.fullmatch(models[0]) is None:
        raise AudioRequestError(VALIDATION_ERROR, MODEL_FIELD)
    languages = tuple(form.texts.get(LANGUAGES_FIELD, ()))
    if len(languages) > MAX_LANGUAGES or any(
        _LANGUAGE.fullmatch(language) is None for language in languages
    ):
        raise AudioRequestError(VALIDATION_ERROR, LANGUAGES_FIELD)
    prompts = form.texts.get(PROMPT_FIELD)
    prompt = prompts[0] if prompts else None
    if prompt is not None and len(prompt) > MAX_PROMPT_CHARS:
        raise AudioRequestError(VALIDATION_ERROR, PROMPT_FIELD)
    response_formats = form.texts.get(RESPONSE_FORMAT_FIELD)
    if response_formats and response_formats[0] != RESPONSE_FORMAT:
        raise AudioRequestError(VALIDATION_ERROR, RESPONSE_FORMAT_FIELD)

    audio = form.file
    audio_format = _audio_format(audio)
    seconds = None if audio_format is None else _seconds(audio, audio_format)
    if audio_format is None or seconds is None:
        raise AudioRequestError(AUDIO_NOT_READABLE, FILE_FIELD)
    if seconds > Decimal(max_seconds):
        raise AudioRequestError(AUDIO_TOO_LONG, FILE_FIELD)
    return AudioRequest(
        audio=audio,
        format=audio_format,
        seconds=seconds,
        model=models[0],
        languages=languages,
        prompt=prompt,
    )
