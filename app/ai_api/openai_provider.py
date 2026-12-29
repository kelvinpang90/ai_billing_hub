"""OpenAI transcription adapter (design gate #927 v3 §2.2, §2.4, §2.6).

Rebuilds the form from the validated request, returns the provider's response bytes
unchanged with the seconds it reported, and splits failures by whether the provider may
already have charged. The form is built in memory, never in a temporary file (INV-9).
No exception raised here carries audio, prompt, transcript, provider error messages, or
the key; each is raised outside any ``except`` block so no transport error is chained
onto it.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

import httpx2

from app.ai_api.anthropic_provider import UNKNOWN_ERROR_TYPE, _retry_after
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
# The file part is sent as the pre-review real call sent it; OpenAI reads the extension.
FILE_CONTENT_TYPE: Final = "application/octet-stream"
INSUFFICIENT_QUOTA: Final = "insufficient_quota"
_DURATION: Final = "duration"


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
    """429 with ``insufficient_quota``: the account is out of credit (§2.6, top alert)."""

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
    body: bytes = field(repr=False)
    # ``usage.seconds`` as read from the JSON, or None when the reply gives no usable
    # number; the range check and the fallback belong to the caller (§2.4).
    seconds: Decimal | None


# Stands in for NaN and Infinity so they are neither a number nor a string.
_NOT_A_NUMBER: Final = object()


def _load(content: bytes) -> Any:
    try:
        return json.loads(
            content,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=lambda _name: _NOT_A_NUMBER,
        )
    except (ValueError, RecursionError):
        return None


def _error_type(content: bytes) -> str | None:
    """None unless the top-level ``error`` is an object; then ``error.type``.

    ``""`` when ``error.type`` is not a string.
    """
    data = _load(content)
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return None
    value = error.get("type")
    return value if isinstance(value, str) else ""


def _rejection_type(content: bytes) -> str:
    value = _error_type(content)
    if value is None or _ERROR_TYPE_PATTERN.fullmatch(value) is None:
        return UNKNOWN_ERROR_TYPE
    return value


def _seconds(data: dict[str, Any]) -> Decimal | None:
    usage = data.get("usage")
    if not isinstance(usage, dict) or usage.get("type") != _DURATION:
        return None
    seconds = usage.get("seconds")
    return seconds if isinstance(seconds, Decimal) else None


def _reply(content: bytes) -> OpenAIReply | None:
    data = _load(content)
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
    if 500 <= status < 600 and _error_type(response.content) is not None:
        return OpenAIUnavailable()
    # 1xx, 3xx, and 5xx that are not OpenAI's own error, e.g. from a proxy in between.
    return OpenAIResultUnknown()


def _form(request: AudioRequest, model: str) -> tuple[bytes, str]:
    """The multipart body and its content type, rebuilt from the validated fields only."""
    texts: list[tuple[str, bytes]] = [(MODEL_FIELD, model.encode())]
    texts += [(LANGUAGES_FIELD, language.encode()) for language in request.languages]
    if request.prompt is not None:
        texts.append((PROMPT_FIELD, request.prompt.encode()))
    texts.append((RESPONSE_FORMAT_FIELD, RESPONSE_FORMAT.encode()))
    values = [value for _, value in texts] + [request.audio]
    while True:
        boundary = f"acuven-{secrets.token_hex(16)}"
        if not any(boundary.encode() in value for value in values):
            break
    delimiter = f"--{boundary}\r\n".encode()
    parts: list[bytes] = []
    for name, value in texts:
        parts += [
            delimiter,
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            value,
            b"\r\n",
        ]
    parts += [
        delimiter,
        (
            f'Content-Disposition: form-data; name="{FILE_FIELD}"; '
            f'filename="audio.{request.format}"\r\n'
            f"Content-Type: {FILE_CONTENT_TYPE}\r\n\r\n"
        ).encode(),
        request.audio,
        f"\r\n--{boundary}--\r\n".encode(),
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
    """POST the rebuilt form for catalog ``model``; return the reply or raise ``OpenAICallError``.

    One attempt, no redirects, and the whole call ends within ``remaining_seconds``.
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
