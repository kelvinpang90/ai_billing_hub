"""Pure rules for AI usage-event delivery."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation
from typing import Final

INGEST_PATH: Final = "/api/v1/integration/usage-events"
MODEL_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$"
MAX_TOKENS: Final = 10**12
# Same rule as the ingest side's `conversation_id` (REQUEST_ID_PATTERN); a test keeps them equal.
CONVERSATION_ID_PATTERN: Final = r"^[A-Za-z0-9._:-]{1,128}$"
# Same rule as the ingest side's QUANTITY_PATTERN; a test keeps them equal.
QUANTITY_PATTERN: Final = r"^[0-9]{1,12}(?:\.[0-9]{1,8})?$"
# 设计闸门 #927 v3 §2.4、§2.5：按秒的转写用量。
AUDIO_PROVIDER: Final = "openai"
AUDIO_USAGE_TYPE: Final = "AUDIO_SECOND"
AUDIO_UNIT: Final = "SECOND"
MAX_AUDIO_SECONDS: Final = Decimal(86400)
# Warning codes of `audio_quantity`; None means nothing to report.
AUDIO_SECONDS_UNUSABLE: Final = "AUDIO_SECONDS_UNUSABLE"
AUDIO_SECONDS_MISMATCH: Final = "AUDIO_SECONDS_MISMATCH"
_MISMATCH_SECONDS: Final = Decimal(2)
_MISMATCH_RATIO: Final = Decimal("0.05")
_EIGHT_PLACES: Final = Decimal("0.00000001")
# Wide enough for every value the pattern can hold; anything larger traps and is rejected.
_QUANTITY_CONTEXT: Final = Context(prec=40, traps=[InvalidOperation])
_ALPHABET: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RECEIPT_STATUSES = {202: {"accepted"}, 200: {"already_received", "already_processed"}}


def canonical_request(method: str, path: str, timestamp: str, attempt_id: str, body: bytes) -> str:
    return "\n".join((method, path, timestamp, attempt_id, hashlib.sha256(body).hexdigest()))


def sign(secret: str, canonical: str) -> str:
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def receipt_acknowledges(status_code: int, document, event_id: str) -> bool:
    try:
        receipt = document["data"]
        return (
            receipt["event_id"] == event_id and receipt["status"] in _RECEIPT_STATUSES[status_code]
        )
    except (KeyError, TypeError):
        return False


def error_outcome(document) -> tuple[str, bool]:
    try:
        code = document.get("error", {}).get("code", "BILLING_ERROR")
        retryable = document.get("retryable")
    except (AttributeError, TypeError):
        return "INVALID_BILLING_RESPONSE", False
    if not isinstance(code, str):
        code = "BILLING_ERROR"
    return code[:64], retryable is True


def new_ulid() -> str:
    value = ((time.time_ns() // 1_000_000) << 80) | secrets.randbits(80)
    return "".join(_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def signed_headers(
    api_key: str,
    key_version: int,
    secret: str,
    body: bytes,
    *,
    timestamp: str,
    attempt_id: str,
    method: str = "POST",
    path: str = INGEST_PATH,
) -> dict[str, str]:
    signature = sign(secret, canonical_request(method, path, timestamp, attempt_id, body))
    return {
        "X-Acuven-Api-Key": api_key,
        "X-Acuven-Key-Version": str(key_version),
        "X-Acuven-Timestamp": timestamp,
        "X-Acuven-Request-Id": attempt_id,
        "X-Acuven-Signature": signature,
        "Content-Type": "application/json",
    }


def usage_payload(
    *,
    tenant_id: str,
    project_id: str,
    feature: str,
    request_id: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int,
    cache_read_input_tokens: int,
    occurred_at: datetime | None = None,
    event_id: str | None = None,
    conversation_id: str | None = None,
) -> dict:
    moment = occurred_at or datetime.now(UTC)
    payload = {
        "schema_version": "1.0",
        "event_id": event_id or new_ulid(),
        "request_id": request_id,
        "feature": feature,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "provider": "anthropic",
        "model": model,
        "usage_type": "LLM_TOKEN",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "occurred_at": moment.astimezone(UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
    }
    # Absent unless given, so payloads without a conversation stay byte-for-byte unchanged.
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    return payload


def quantity_is_valid(value: object) -> bool:
    """The ingest side's format rule for `quantity`."""
    return isinstance(value, str) and re.fullmatch(QUANTITY_PATTERN, value) is not None


def normalize_quantity(value: Decimal) -> str | None:
    """The one conversion of a Decimal into `quantity` (§2.5), or None when it does not fit.

    超过 8 位小数的向上取到第 8 位，不用指数写法，去掉末尾的零与多余的小数点。
    """
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    try:
        rounded = value.quantize(_EIGHT_PLACES, rounding=ROUND_CEILING, context=_QUANTITY_CONTEXT)
    except InvalidOperation:
        return None
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if quantity_is_valid(text) else None


def audio_quantity(
    response_seconds: Decimal | None, measured_seconds: Decimal
) -> tuple[str, str | None]:
    """The `quantity` to bill and a warning code (§2.4 计量与核对).

    按应答的秒数计；它不在“大于 0 且不超过 86,400”之内或规范化后不合格时，改用 Hub 量的
    长度向上取整到整秒。两者相差超过 2 秒且超过应答秒数的 5% 时告警，照常按应答的计。
    """
    if not isinstance(measured_seconds, Decimal) or not measured_seconds.is_finite():
        raise TypeError("measured_seconds must be a finite Decimal")
    if (
        isinstance(response_seconds, Decimal)
        and response_seconds.is_finite()
        and 0 < response_seconds <= MAX_AUDIO_SECONDS
    ):
        quantity = normalize_quantity(response_seconds)
        if quantity is not None:
            difference = abs(response_seconds - measured_seconds)
            mismatch = (
                difference > _MISMATCH_SECONDS and difference > response_seconds * _MISMATCH_RATIO
            )
            return quantity, AUDIO_SECONDS_MISMATCH if mismatch else None
    whole = measured_seconds.to_integral_value(rounding=ROUND_CEILING)
    quantity = normalize_quantity(whole)
    if quantity is None:
        raise ValueError("measured_seconds cannot be written as a quantity")
    return quantity, AUDIO_SECONDS_UNUSABLE


def audio_usage_payload(
    *,
    tenant_id: str,
    project_id: str,
    feature: str,
    request_id: str,
    model: str,
    quantity: str,
    occurred_at: datetime | None = None,
    event_id: str | None = None,
    conversation_id: str | None = None,
) -> dict:
    """An `AUDIO_SECOND` usage event (§2.5 按秒的载荷契约); no token field appears."""
    if not quantity_is_valid(quantity):
        raise ValueError("quantity does not match the ingest format")
    moment = occurred_at or datetime.now(UTC)
    payload = {
        "schema_version": "1.0",
        "event_id": event_id or new_ulid(),
        "request_id": request_id,
        "feature": feature,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "provider": AUDIO_PROVIDER,
        "model": model,
        "usage_type": AUDIO_USAGE_TYPE,
        "quantity": quantity,
        "unit": AUDIO_UNIT,
        "occurred_at": moment.astimezone(UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z"),
    }
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    return payload
