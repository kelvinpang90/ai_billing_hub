"""Anthropic adapter for the standard interface (design gate #911 v7 §2.3, §2.4, §2.5).

Sends the already serialized request bytes, returns the provider's response bytes
unchanged, and splits failures by whether the provider may already have charged.
No exception raised here carries request or response content, provider error
messages, or the key; each is raised outside any ``except`` block so no transport
error is chained onto it.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Final

import httpx2

from app.ai_api.provider import _ERROR_TYPE_PATTERN, _MODEL_PATTERN, _usage

ANTHROPIC_MESSAGES_URL: Final = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION: Final = "2023-06-01"
UNKNOWN_ERROR_TYPE: Final = "unknown"
_OVERLOADED: Final = 529
_RETRY_AFTER_PATTERN: Final = re.compile(r"[0-9]{1,4}")
_MIN_RETRY_AFTER: Final = 1
_MAX_RETRY_AFTER: Final = 3600

# Response audit codes (§2.4): each means the allowlist let a billable feature through.
ONE_HOUR_CACHE: Final = "ONE_HOUR_CACHE"
SERVER_TOOL_USE: Final = "SERVER_TOOL_USE"
NON_STANDARD_SERVICE_TIER: Final = "NON_STANDARD_SERVICE_TIER"
NON_STANDARD_SPEED: Final = "NON_STANDARD_SPEED"
_STANDARD: Final = "standard"


class AnthropicCallError(Exception):
    """Base of the classified failures; the message is a fixed text per class."""

    message = "Anthropic call failed."

    def __init__(self) -> None:
        super().__init__(self.message)


class AnthropicUnavailable(AnthropicCallError):
    """No charge: the connection was never made, or Anthropic said it is unavailable."""

    message = "Anthropic is unavailable."


class AnthropicRateLimited(AnthropicCallError):
    message = "Anthropic rate limited the request."

    def __init__(self, retry_after: int | None) -> None:
        super().__init__()
        self.retry_after = retry_after


class AnthropicNotConfigured(AnthropicCallError):
    """The Hub's Anthropic key is missing or was refused."""

    message = "Anthropic key is not configured."


class AnthropicRejected(AnthropicCallError):
    message = "Anthropic rejected the request."

    def __init__(self, error_type: str) -> None:
        super().__init__()
        self.error_type = error_type


class AnthropicTimeout(AnthropicCallError):
    """May have been charged."""

    message = "Anthropic did not answer in time."


class AnthropicResultUnknown(AnthropicCallError):
    """May have been charged: the request may have been processed, the result is unusable."""

    message = "Anthropic result is unknown."


@dataclass(frozen=True)
class AnthropicReply:
    body: bytes
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    anomalies: tuple[str, ...]


def _load(content: bytes) -> Any:
    try:
        return json.loads(content)
    except (ValueError, RecursionError):
        return None


def _error_type(content: bytes) -> str | None:
    """``error.type`` when the body is an Anthropic error JSON, else None."""
    data = _load(content)
    if not isinstance(data, dict) or data.get("type") != "error":
        return None
    error = data.get("error")
    value = error.get("type") if isinstance(error, dict) else None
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


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _anomalies(usage: dict[str, Any]) -> tuple[str, ...]:
    """§2.4 response audit; a missing or null field is not an anomaly."""
    found: list[str] = []
    cache_creation = usage.get("cache_creation")
    if isinstance(cache_creation, dict) and _positive(
        cache_creation.get("ephemeral_1h_input_tokens")
    ):
        found.append(ONE_HOUR_CACHE)
    server_tool_use = usage.get("server_tool_use")
    if isinstance(server_tool_use, dict) and any(
        _positive(count) for count in server_tool_use.values()
    ):
        found.append(SERVER_TOOL_USE)
    service_tier = usage.get("service_tier")
    if service_tier is not None and service_tier != _STANDARD:
        found.append(NON_STANDARD_SERVICE_TIER)
    speed = usage.get("speed")
    if speed is not None and speed != _STANDARD:
        found.append(NON_STANDARD_SPEED)
    return tuple(found)


def _reply(content: bytes) -> AnthropicReply | None:
    data = _load(content)
    if not isinstance(data, dict):
        return None
    model = data.get("model")
    usage = _usage(data)
    if not isinstance(model, str) or _MODEL_PATTERN.fullmatch(model) is None or usage is None:
        return None
    return AnthropicReply(content, model, *usage, _anomalies(data["usage"]))


def _classify(response: httpx2.Response) -> AnthropicReply | AnthropicCallError:
    status = response.status_code
    if 200 <= status < 300:
        reply = _reply(response.content)
        return reply if reply is not None else AnthropicResultUnknown()
    if status == 429:
        return AnthropicRateLimited(_retry_after(response.headers.get("retry-after")))
    if status in {401, 403}:
        return AnthropicNotConfigured()
    if 400 <= status < 500:
        return AnthropicRejected(_rejection_type(response.content))
    if status == _OVERLOADED or (500 <= status < 600 and _error_type(response.content) is not None):
        return AnthropicUnavailable()
    # 1xx, 3xx, and 5xx that are not Anthropic's own error, e.g. from a proxy in between.
    return AnthropicResultUnknown()


async def send_message(
    body: bytes,
    api_key: str | None,
    remaining_seconds: float,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> AnthropicReply:
    """POST ``body`` as is; return the reply or raise an ``AnthropicCallError``.

    One attempt, no redirects, and the whole call ends within ``remaining_seconds``.
    """
    if not api_key:
        raise AnthropicNotConfigured
    if remaining_seconds <= 0:
        raise AnthropicTimeout
    result: AnthropicReply | AnthropicCallError
    try:
        async with asyncio.timeout(remaining_seconds):
            async with httpx2.AsyncClient(
                timeout=remaining_seconds, transport=transport, follow_redirects=False
            ) as client:
                response = await client.post(
                    ANTHROPIC_MESSAGES_URL,
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": ANTHROPIC_VERSION,
                        "content-type": "application/json",
                    },
                    content=body,
                )
    # Before the timeout base class: these never got a connection to send on.
    except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
        result = AnthropicUnavailable()
    except (httpx2.TimeoutException, TimeoutError):
        result = AnthropicTimeout()
    except (httpx2.RequestError, OSError):
        # Possibly sent: treat as possibly charged.
        result = AnthropicResultUnknown()
    else:
        result = _classify(response)
    if isinstance(result, AnthropicCallError):
        raise result
    return result
