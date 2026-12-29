"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6, §2.8).

Rebuilds the form from the validated request, returns the provider's response bytes
unchanged with the seconds it reports, and splits failures by whether the provider may
already have charged. The form is built in memory; nothing is written to disk. No
exception raised here carries audio, prompt, transcript, provider error messages, or the
key; each is raised outside any ``except`` block so no transport error is chained onto it.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from dataclasses import dataclass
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
    AudioRequest,
)
from app.ai_api.provider import _ERROR_TYPE_PATTERN

OPENAI_TRANSCRIPTIONS_URL: Final = "https://api.openai.com/v1/audio/transcriptions"
UNKNOWN_ERROR_TYPE: Final = "unknown"
# 429 with this `error.type` is an exhausted balance, not a rate limit (§2.6). Its
# `code` was `credit_balance_exhausted` when measured, so the type is what is checked.
INSUFFICIENT_QUOTA: Final = "insufficient_quota"
# Every file part is sent as this, as in the real call made before review.
FILE_CONTENT_TYPE: Final = "application/octet-stream"
_DURATION: Final = "duration"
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
    """Not configured because the OpenAI balance is used up; the route alerts at the top level."""

    message = "OpenAI balance is exhausted."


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
    body: bytes
    # `usage.seconds` read as a Decimal, or None when the reply gives no usable seconds;
    # the range check and the fallback to the Hub's measurement are the caller's (§2.4).
    seconds: Decimal | None


def _load(content: bytes, **options: Any) -> Any:
    try:
        return json.loads(content, **options)
    except (ValueError, RecursionError):
        return None


def _error(content: bytes) -> dict[str, Any] | None:
    """The top-level ``error`` object when the body has OpenAI's error shape, else None."""
    data = _load(content)
    if not isinstance(data, dict):
        return None
    error = data.get("error")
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
    usage = data.get("usage")
    if not isinstance(usage, dict) or usage.get("type") != _DURATION:
        return None
    value = usage.get("seconds")
    # Only JSON numbers are Decimal here; booleans, strings, NaN and Infinity are not.
    return value if isinstance(value, Decimal) else None


def _reply(content: bytes) -> OpenAIReply | None:
    # Numbers straight to Decimal, never through a float (§2.4, INV-10).
    data = _load(content, parse_float=Decimal, parse_int=Decimal)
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


def _form(request: AudioRequest, model: str) -> tuple[bytes, str]:
    """The rebuilt form body and its content type; the caller's file name is never used."""
    fields: list[tuple[str, bytes]] = [(MODEL_FIELD, model.encode())]
    fields.extend((LANGUAGES_FIELD, language.encode()) for language in request.languages)
    if request.prompt is not None:
        fields.append((PROMPT_FIELD, request.prompt.encode()))
    fields.append((RESPONSE_FORMAT_FIELD, RESPONSE_FORMAT.encode()))
    while True:
        boundary = f"acuven-{secrets.token_hex(16)}"
        delimiter = f"--{boundary}".encode()
        if all(delimiter not in value for _, value in fields) and delimiter not in request.audio:
            break
    parts: list[bytes] = []
    for name, value in fields:
        parts += [
            delimiter,
            f'\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value,
            b"\r\n",
        ]
    parts += [
        delimiter,
        (
            f'\r\nContent-Disposition: form-data; name="{FILE_FIELD}";'
            f' filename="audio.{request.format}"\r\n'
            f"Content-Type: {FILE_CONTENT_TYPE}\r\n\r\n"
        ).encode(),
        request.audio,
        b"\r\n",
        delimiter,
        b"--\r\n",
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


async def transcribe(
    request: AudioRequest,
    model: str,
    api_key: str | None,
    remaining_seconds: float,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> OpenAIReply:
    """POST the rebuilt form for ``model``; return the reply or raise an ``OpenAICallError``.

    ``model`` is the code the catalog resolved, not the caller's name. One attempt, no
    redirects, and the whole call ends within ``remaining_seconds``.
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
