"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6).

Rebuilds the form from the validated request, returns the provider's response bytes
unchanged with the billed seconds when the response gives them, and splits failures by
whether the provider may already have charged. The form is built in memory; nothing is
written to disk. No exception raised here carries the key, audio, prompt, text or provider
error messages; each is raised outside any ``except`` block so no transport error is
chained onto it.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

import httpx2

from app.ai_api.audio_request import (
    FILE_FIELD,
    LANGUAGES_FIELD,
    MODEL_FIELD,
    PROMPT_FIELD,
    RESPONSE_FORMAT,
    RESPONSE_FORMAT_FIELD,
    AudioFormat,
    AudioRequest,
)
from app.ai_api.provider import _ERROR_TYPE_PATTERN

OPENAI_TRANSCRIPTIONS_URL: Final = "https://api.openai.com/v1/audio/transcriptions"
UNKNOWN_ERROR_TYPE: Final = "unknown"
# Balance used up (§2.6, measured 2026-12-27): `code` was `credit_balance_exhausted`, so
# the type is what is checked.
INSUFFICIENT_QUOTA: Final = "insufficient_quota"
_DURATION: Final = "duration"
# OpenAI picks the format by the extension; MP4 is always sent as m4a (§2.3).
_EXTENSIONS: Final[dict[AudioFormat, str]] = {
    "ogg": "ogg",
    "m4a": "m4a",
    "wav": "wav",
    "flac": "flac",
    "mp3": "mp3",
}
_FILE_CONTENT_TYPE: Final = b"application/octet-stream"
_RETRY_AFTER_PATTERN: Final = re.compile(r"[0-9]{1,4}")
_MIN_RETRY_AFTER: Final = 1
_MAX_RETRY_AFTER: Final = 3600


class OpenAICallError(Exception):
    """Base of the classified failures; the message is a fixed text per class."""

    message = "OpenAI call failed."

    def __init__(self) -> None:
        super().__init__(self.message)


class OpenAIUnavailable(OpenAICallError):
    """No charge: the connection was never made, or OpenAI said it is unavailable."""

    message = "OpenAI is unavailable."


class OpenAIRateLimited(OpenAICallError):
    message = "OpenAI rate limited the request."

    def __init__(self, retry_after: int | None) -> None:
        super().__init__()
        self.retry_after = retry_after


class OpenAINotConfigured(OpenAICallError):
    """The Hub's OpenAI key is missing or was refused."""

    message = "OpenAI key is not configured."


class OpenAIQuotaExhausted(OpenAINotConfigured):
    """The OpenAI balance is used up: not retryable, needs a top-up (§2.6)."""

    message = "OpenAI quota is exhausted."


class OpenAIRejected(OpenAICallError):
    message = "OpenAI rejected the request."

    def __init__(self, error_type: str) -> None:
        super().__init__()
        self.error_type = error_type


class OpenAITimeout(OpenAICallError):
    """May have been charged."""

    message = "OpenAI did not answer in time."


class OpenAIResultUnknown(OpenAICallError):
    """May have been charged: the request may have been processed, the result is unusable."""

    message = "OpenAI result is unknown."


@dataclass(frozen=True)
class OpenAIReply:
    # Holds the transcript: kept out of repr.
    body: bytes = field(repr=False)
    # `usage.seconds` as read from the JSON, or None when the response gives no usable
    # duration; the caller then meters the Hub's own length and alerts (§2.4).
    seconds: Decimal | None


def _part(name: str, value: bytes, filename: str | None = None) -> list[bytes]:
    disposition = f'Content-Disposition: form-data; name="{name}"'
    headers = [disposition.encode("ascii")]
    if filename is not None:
        headers[0] += f'; filename="{filename}"'.encode("ascii")
        headers.append(b"Content-Type: " + _FILE_CONTENT_TYPE)
    return [b"\r\n".join(headers), b"\r\n\r\n", value, b"\r\n"]


def _form(request: AudioRequest, model: str) -> tuple[bytes, str]:
    """The multipart body and its content type, rebuilt from the validated fields (§2.2)."""
    fields: list[tuple[str, bytes, str | None]] = [(MODEL_FIELD, model.encode("utf-8"), None)]
    fields.extend(
        (LANGUAGES_FIELD, language.encode("utf-8"), None) for language in request.languages
    )
    if request.prompt is not None:
        fields.append((PROMPT_FIELD, request.prompt.encode("utf-8"), None))
    fields.append((RESPONSE_FORMAT_FIELD, RESPONSE_FORMAT.encode("ascii"), None))
    fields.append((FILE_FIELD, request.audio, f"audio.{_EXTENSIONS[request.format]}"))
    boundary = secrets.token_hex(16).encode("ascii")
    while any(boundary in value for _, value, _ in fields):
        boundary = secrets.token_hex(16).encode("ascii")
    chunks: list[bytes] = []
    for name, value, filename in fields:
        chunks.extend([b"--", boundary, b"\r\n", *_part(name, value, filename)])
    chunks.extend([b"--", boundary, b"--\r\n"])
    return b"".join(chunks), f"multipart/form-data; boundary={boundary.decode('ascii')}"


def _load(content: bytes) -> Any:
    # Numbers become Decimal, never float (INV-10); NaN and Infinity stay floats and so are
    # never taken as seconds.
    try:
        return json.loads(content, parse_float=Decimal, parse_int=Decimal)
    except (ValueError, RecursionError):
        return None


def _error(content: bytes) -> dict[str, Any] | None:
    """The ``error`` object when the body has OpenAI's error shape, else None."""
    data = _load(content)
    error = data.get("error") if isinstance(data, dict) else None
    return error if isinstance(error, dict) else None


def _error_type(content: bytes) -> str | None:
    error = _error(content)
    value = error.get("type") if error is not None else None
    return value if isinstance(value, str) else None


def _rejection_type(content: bytes) -> str:
    value = _error_type(content)
    if value is None or _ERROR_TYPE_PATTERN.fullmatch(value) is None:
        return UNKNOWN_ERROR_TYPE
    return value


def _retry_after(value: str | None) -> int | None:
    if value is None or _RETRY_AFTER_PATTERN.fullmatch(value) is None:
        return None
    seconds = int(value)
    return seconds if _MIN_RETRY_AFTER <= seconds <= _MAX_RETRY_AFTER else None


def _seconds(data: dict[str, Any]) -> Decimal | None:
    # The range check belongs to the caller's quantity rule (§2.4, §2.5).
    usage = data.get("usage")
    if not isinstance(usage, dict) or usage.get("type") != _DURATION:
        return None
    seconds = usage.get("seconds")
    return seconds if isinstance(seconds, Decimal) else None


def _reply(content: bytes) -> OpenAIReply | None:
    data = _load(content)
    # An empty text is a success: OpenAI processed the whole audio (§2.4).
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        return None
    return OpenAIReply(content, _seconds(data))


def _classify(response: httpx2.Response) -> OpenAIReply | OpenAICallError:
    status = response.status_code
    if 200 <= status < 300:
        reply = _reply(response.content)
        return reply if reply is not None else OpenAIResultUnknown()
    if status == 429:
        if _error_type(response.content) == INSUFFICIENT_QUOTA:
            return OpenAIQuotaExhausted()
        return OpenAIRateLimited(_retry_after(response.headers.get("retry-after")))
    if status in {401, 403}:
        return OpenAINotConfigured()
    if 400 <= status < 500:
        return OpenAIRejected(_rejection_type(response.content))
    if 500 <= status < 600 and _error(response.content) is not None:
        return OpenAIUnavailable()
    # 1xx, 3xx, and 5xx that are not OpenAI's own error, e.g. from a proxy in between.
    return OpenAIResultUnknown()


async def transcribe(
    request: AudioRequest,
    model: str,
    api_key: str | None,
    remaining_seconds: float,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> OpenAIReply:
    """POST the rebuilt form; return the reply or raise an ``OpenAICallError``.

    ``model`` is the code the catalog resolved, not the name the caller sent. One attempt,
    no redirects, and the whole call ends within ``remaining_seconds``.
    """
    if not api_key:
        raise OpenAINotConfigured
    if remaining_seconds <= 0:
        raise OpenAITimeout
    body, content_type = _form(request, model)
    result: OpenAIReply | OpenAICallError
    try:
        async with asyncio.timeout(remaining_seconds):
            async with httpx2.AsyncClient(
                timeout=remaining_seconds, transport=transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    OPENAI_TRANSCRIPTIONS_URL,
                    headers={
                        "authorization": f"Bearer {api_key}",
                        "content-type": content_type,
                    },
                    content=body,
                )
    # Before the timeout base class: these never got a connection to send on.
    except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
        result = OpenAIUnavailable()
    except (httpx2.TimeoutException, TimeoutError):
        result = OpenAITimeout()
    except (httpx2.RequestError, OSError):
        # Possibly sent: treat as possibly charged.
        result = OpenAIResultUnknown()
    else:
        result = _classify(response)
    if isinstance(result, OpenAICallError):
        raise result
    return result
