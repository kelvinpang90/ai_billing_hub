from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import re
import time
from decimal import Decimal

import httpx2
import pytest
from pydantic import ValidationError

from app.ai_api.client_rules import (
    AUDIO_SECONDS_MISMATCH,
    AUDIO_SECONDS_UNUSABLE,
    MAX_TOKENS,
    MODEL_PATTERN,
    QUANTITY_PATTERN,
    audio_quantity,
    audio_usage_payload,
    canonical_request,
    error_outcome,
    normalize_quantity,
    receipt_acknowledges,
    sign,
    signed_headers,
    usage_payload,
)
from app.ai_api.messages import MessageRequest, request_body_is_within_limit
from app.ai_api.provider import (
    AnthropicProvider,
    ProviderRejectedRequest,
    ProviderUnavailable,
    read_anthropic_key,
)
from app.schemas.usage_ingest import MAX_TOKENS as INGEST_MAX_TOKENS
from app.schemas.usage_ingest import MODEL_PATTERN as INGEST_MODEL_PATTERN
from app.schemas.usage_ingest import QUANTITY_PATTERN as INGEST_QUANTITY_PATTERN
from app.services.integration_auth import verify_signature


def request(**overrides: object) -> MessageRequest:
    body: dict[str, object] = {
        "feature": "crm.contact_summary",
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 4000,
    }
    body.update(overrides)
    return MessageRequest.model_validate(body)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {
            "feature": "CRM.summary",
            "model": "m",
            "messages": [{"role": "user", "content": "x"}],
            "max_tokens": 1,
        },
        {"feature": "crm.summary", "model": "m", "messages": [], "max_tokens": 1},
        {
            "feature": "crm.summary",
            "model": "m",
            "messages": [{"role": "assistant", "content": "x"}],
            "max_tokens": 1,
        },
        {
            "feature": "crm.summary",
            "model": "m",
            "messages": [{"role": "user", "content": "x"}],
            "max_tokens": True,
        },
        {
            "feature": "crm.summary",
            "model": "m",
            "messages": [{"role": "user", "content": "x"}],
            "max_tokens": 1,
            "tools": [],
        },
    ],
)
def test_message_request_rejects_invalid_shapes(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MessageRequest.model_validate(body)


def test_max_tokens_and_raw_body_boundaries() -> None:
    request(max_tokens=4000).validate_max_tokens(4000)
    with pytest.raises(ValueError):
        request(max_tokens=4001).validate_max_tokens(4000)
    assert request_body_is_within_limit(b"x" * 65536, 65536)
    assert not request_body_is_within_limit(b"x" * 65537, 65536)


def test_billing_rules_and_cross_signature() -> None:
    body = b'{"event_id":"01J00000000000000000000000"}'
    canonical = canonical_request(
        "POST", "/api/v1/integration/usage-events", "1700000000", "attempt-1", body
    )
    assert canonical == "\n".join(
        (
            "POST",
            "/api/v1/integration/usage-events",
            "1700000000",
            "attempt-1",
            hashlib.sha256(body).hexdigest(),
        )
    )
    assert (
        sign("secret", canonical)
        == hmac.new(b"secret", canonical.encode(), hashlib.sha256).hexdigest()
    )
    headers = signed_headers(
        "ak_test", 1, "secret", body, timestamp="1700000000", attempt_id="attempt-1"
    )
    verify_signature(
        "secret",
        method="POST",
        path_and_query="/api/v1/integration/usage-events",
        timestamp=headers["X-Acuven-Timestamp"],
        request_id=headers["X-Acuven-Request-Id"],
        body=body,
        signature=headers["X-Acuven-Signature"],
        now=dt.datetime.fromtimestamp(1700000000, tz=dt.UTC),
    )


def test_receipts_errors_and_usage_payload() -> None:
    event_id = "01J00000000000000000000000"
    assert receipt_acknowledges(
        202, {"data": {"event_id": event_id, "status": "accepted"}}, event_id
    )
    assert not receipt_acknowledges(
        202, {"data": {"event_id": "other", "status": "accepted"}}, event_id
    )
    assert error_outcome({"error": {"code": "TEMP"}, "retryable": True}) == ("TEMP", True)
    assert error_outcome(None) == ("INVALID_BILLING_RESPONSE", False)
    payload = usage_payload(
        tenant_id="tenant-public",
        project_id="project-public",
        feature="crm.contact_summary",
        request_id=event_id,
        model="claude-sonnet-4-6",
        input_tokens=1,
        output_tokens=2,
        cache_creation_input_tokens=3,
        cache_read_input_tokens=4,
        event_id=event_id,
        occurred_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    assert payload["feature"] == "crm.contact_summary"
    assert payload["tenant_id"] == "tenant-public"
    assert payload["project_id"] == "project-public"


# Ported from docs/design/ai-module-reference/tests_test_billing_rules.py.txt
# (status_allows_ai excluded).
EVENT_ID = "01J00000000000000000000000"


def receipt(event_id: str = EVENT_ID, status: object = "accepted") -> dict[str, object]:
    return {"data": {"event_id": event_id, "status": status}}


def test_empty_body_hashes_the_empty_string() -> None:
    # The status query is a GET with an empty body; the hash still occupies the fifth line.
    line = canonical_request("GET", "/p", "1", "a", b"").split("\n")[4]
    assert line == hashlib.sha256(b"").hexdigest()


def test_signature_is_lowercase_hex_hmac_sha256_of_the_canonical_request() -> None:
    canonical = canonical_request("POST", "/p", "1", "a", b"{}")
    signature = sign("sk_test_only", canonical)
    assert signature == hmac.new(b"sk_test_only", canonical.encode(), hashlib.sha256).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", signature)


def test_a_retry_with_a_new_attempt_id_changes_the_signature() -> None:
    # Billing Hub treats a reused request id as a replay, so every attempt is signed afresh.
    first = sign("s", canonical_request("POST", "/p", "1", "attempt-1", b"{}"))
    second = sign("s", canonical_request("POST", "/p", "1", "attempt-2", b"{}"))
    assert first != second


def test_accepted_and_duplicate_receipts_for_this_event_acknowledge() -> None:
    assert receipt_acknowledges(202, receipt(), EVENT_ID)
    assert receipt_acknowledges(200, receipt(status="already_received"), EVENT_ID)
    assert receipt_acknowledges(200, receipt(status="already_processed"), EVENT_ID)


def test_a_receipt_for_another_event_does_not_acknowledge() -> None:
    # Otherwise a misrouted receipt would mark an undelivered event as billed.
    assert not receipt_acknowledges(202, receipt(event_id="01JOTHER"), EVENT_ID)


def test_status_must_match_the_http_code() -> None:
    assert not receipt_acknowledges(200, receipt(status="accepted"), EVENT_ID)
    assert not receipt_acknowledges(202, receipt(status="already_processed"), EVENT_ID)


@pytest.mark.parametrize(
    "document",
    [None, [], {}, {"data": None}, {"data": {"event_id": EVENT_ID}}, receipt(status=["accepted"])],
)
def test_malformed_receipts_do_not_acknowledge(document: object) -> None:
    assert not receipt_acknowledges(202, document, EVENT_ID)


def test_only_an_explicit_true_retryable_authorizes_a_retry() -> None:
    # docs/api.md: integrators decide from retryable alone, never from the HTTP status.
    assert error_outcome({"error": {"code": "SERVICE_UNAVAILABLE"}, "retryable": True}) == (
        "SERVICE_UNAVAILABLE",
        True,
    )
    assert error_outcome({"error": {"code": "IDEMPOTENCY_CONFLICT"}, "retryable": False}) == (
        "IDEMPOTENCY_CONFLICT",
        False,
    )
    for retryable in (None, "true", 1):
        assert not error_outcome({"error": {"code": "X"}, "retryable": retryable})[1]


def test_missing_retryable_goes_dead_rather_than_retrying_forever() -> None:
    assert error_outcome({"error": {"code": "X"}}) == ("X", False)


def test_unreadable_error_bodies_are_not_retried() -> None:
    assert error_outcome(None) == ("INVALID_BILLING_RESPONSE", False)
    assert error_outcome(["x"]) == ("INVALID_BILLING_RESPONSE", False)
    assert error_outcome({"error": "x"}) == ("INVALID_BILLING_RESPONSE", False)


def test_error_code_is_a_bounded_string() -> None:
    assert error_outcome({"error": {"code": 7}, "retryable": True}) == ("BILLING_ERROR", True)
    assert len(error_outcome({"error": {"code": "E" * 100}})[0]) == 64


def run(coroutine):
    return asyncio.run(coroutine)


def provider_with(response):
    return AnthropicProvider("test-key", transport=httpx2.MockTransport(response))


def test_provider_forwards_only_the_allowed_subset_and_joins_text() -> None:
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "text", "text": "one"},
                    {"type": "tool_use", "text": "skip"},
                    {"type": "text", "text": "two"},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 2},
            },
        )

    result = run(
        provider_with(respond).generate(
            request(system="caller system", output_config={"effort": "low"}),
            timeout=1,
            wall_clock_budget=1,
        )
    )
    assert result.text == "one\ntwo"
    assert seen == [
        {
            "model": "claude-sonnet-4-6",
            "max_tokens": 4000,
            "system": "caller system",
            "messages": [{"role": "user", "content": "hello"}],
            "output_config": {"effort": "low"},
        }
    ]


@pytest.mark.parametrize("status", [400, 404, 413, 422])
def test_provider_classifies_rejected_requests(status: int) -> None:
    def respond(_request):
        return httpx2.Response(
            status, json={"type": "error", "error": {"type": "invalid_request_error"}}
        )

    with pytest.raises(ProviderRejectedRequest, match="invalid_request_error"):
        run(provider_with(respond).generate(request(), timeout=1, wall_clock_budget=1))


@pytest.mark.parametrize(
    "response",
    [
        lambda _request: httpx2.Response(429),
        lambda _request: httpx2.Response(401),
        lambda _request: httpx2.Response(403),
        lambda _request: httpx2.Response(500),
        lambda _request: httpx2.Response(302),
        lambda _request: httpx2.Response(418),
        lambda _request: httpx2.Response(200, content=b"not json"),
        lambda _request: httpx2.Response(
            200, json={"usage": {"input_tokens": 1, "output_tokens": 1}}
        ),
        lambda _request: httpx2.Response(200, json={"model": "claude-sonnet-4-6", "content": []}),
    ],
)
def test_provider_classifies_unavailable_responses(response) -> None:
    with pytest.raises(ProviderUnavailable):
        run(provider_with(response).generate(request(), timeout=1, wall_clock_budget=1))


def test_provider_classifies_network_errors_as_unavailable() -> None:
    def fail(request):
        raise httpx2.ConnectError("unavailable", request=request)

    with pytest.raises(ProviderUnavailable):
        run(provider_with(fail).generate(request(), timeout=1, wall_clock_budget=1))


def test_provider_keeps_empty_text_and_stop_reasons() -> None:
    def respond(_request):
        return httpx2.Response(
            200,
            json={
                "model": "claude-sonnet-4-6",
                "content": "not-a-list",
                "stop_reason": "refusal",
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 2,
                    "cache_creation_input_tokens": None,
                },
            },
        )

    result = run(provider_with(respond).generate(request(), timeout=1, wall_clock_budget=1))
    assert result.text == ""
    assert result.stop_reason == "refusal"
    assert result.cache_creation_input_tokens == 0


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": MAX_TOKENS + 1, "output_tokens": 1},
        {"input_tokens": -1, "output_tokens": 1},
        {"input_tokens": True, "output_tokens": 1},
        {"input_tokens": 1.5, "output_tokens": 1},
        {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": "1"},
    ],
)
def test_provider_rejects_unreadable_usage(usage: dict[str, object]) -> None:
    def respond(_request):
        return httpx2.Response(
            200, json={"model": "claude-sonnet-4-6", "content": [], "usage": usage}
        )

    with pytest.raises(ProviderUnavailable):
        run(provider_with(respond).generate(request(), timeout=1, wall_clock_budget=1))


def test_provider_wall_clock_budget_cuts_off_slow_transport() -> None:
    async def slow(_request):
        await asyncio.sleep(0.05)
        return httpx2.Response(200, json={})

    with pytest.raises(ProviderUnavailable):
        run(provider_with(slow).generate(request(), timeout=1, wall_clock_budget=0.001))


def test_provider_wall_clock_budget_cuts_off_a_body_trickling_in_chunks() -> None:
    # Each chunk arrives well inside the per-read timeout; only the total budget can stop it.
    # The finished body is a valid response, so without the budget the call would succeed.
    class Trickle(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(40):
                await asyncio.sleep(0.05)
                yield b" "
            yield json.dumps(
                {
                    "model": "claude-sonnet-4-6",
                    "content": [],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
            ).encode()

    def respond(_request):
        return httpx2.Response(200, stream=Trickle())

    started = time.monotonic()
    with pytest.raises(ProviderUnavailable):
        run(provider_with(respond).generate(request(), timeout=1, wall_clock_budget=0.2))
    assert time.monotonic() - started < 1


def test_provider_constants_match_ingestion_contract() -> None:
    assert MAX_TOKENS == INGEST_MAX_TOKENS
    assert MODEL_PATTERN == INGEST_MODEL_PATTERN


def test_quantity_pattern_matches_the_ingest_side() -> None:
    assert QUANTITY_PATTERN == INGEST_QUANTITY_PATTERN


def test_token_usage_payload_bytes_are_unchanged() -> None:
    payload = usage_payload(
        tenant_id="tenant-public",
        project_id="project-public",
        feature="crm.contact_summary",
        request_id=EVENT_ID,
        model="claude-sonnet-4-6",
        input_tokens=1,
        output_tokens=2,
        cache_creation_input_tokens=3,
        cache_read_input_tokens=4,
        event_id=EVENT_ID,
        occurred_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    assert json.dumps(payload, separators=(",", ":")) == (
        '{"schema_version":"1.0","event_id":"01J00000000000000000000000",'
        '"request_id":"01J00000000000000000000000","feature":"crm.contact_summary",'
        '"tenant_id":"tenant-public","project_id":"project-public","provider":"anthropic",'
        '"model":"claude-sonnet-4-6","usage_type":"LLM_TOKEN","input_tokens":1,'
        '"output_tokens":2,"cache_creation_input_tokens":3,"cache_read_input_tokens":4,'
        '"occurred_at":"2026-01-01T00:00:00.000000Z"}'
    )


# 设计闸门 #927 v3 §2.5 的例子与 §7「数量的写法」的合格值：(应答的秒数, 应得的 quantity)。
VALID_SECONDS = [
    (Decimal("15"), "15"),
    (Decimal("295"), "295"),
    (Decimal("1e1"), "10"),
    (Decimal("14.649999999999999"), "14.65"),
    (Decimal("14.65"), "14.65"),
    (Decimal("15.50"), "15.5"),
    (Decimal("15.0"), "15"),
    (Decimal("1.123456781"), "1.12345679"),
    (Decimal("1.12345678"), "1.12345678"),
    (Decimal("0.000000001"), "0.00000001"),
    (Decimal("1E-20"), "0.00000001"),
    (Decimal("86400"), "86400"),
    (Decimal("86399.999999991"), "86400"),
]
UNUSABLE_SECONDS = [
    None,
    Decimal("0"),
    Decimal("-0"),
    Decimal("0E-10"),
    Decimal("-1"),
    Decimal("-0.000000001"),
    Decimal("86400.000000001"),
    Decimal("86401"),
    Decimal("1e10"),
    Decimal("NaN"),
    Decimal("sNaN"),
    Decimal("Infinity"),
    Decimal("-Infinity"),
    True,
    False,
    "15",
    15,
    15.0,
    {"seconds": 15},
]


@pytest.mark.parametrize(("seconds", "expected"), VALID_SECONDS)
def test_normalize_quantity_follows_the_design_examples(seconds: Decimal, expected: str) -> None:
    assert normalize_quantity(seconds) == expected
    assert re.fullmatch(INGEST_QUANTITY_PATTERN, expected)


@pytest.mark.parametrize(
    "value",
    [
        Decimal("-1"),
        Decimal("-0"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("1e12"),
        Decimal("1e60"),
        1.5,
        "1",
    ],
)
def test_normalize_quantity_refuses_what_the_ingest_side_would_reject(value: object) -> None:
    assert normalize_quantity(value) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(("seconds", "expected"), VALID_SECONDS)
def test_audio_quantity_uses_the_response_seconds(seconds: Decimal, expected: str) -> None:
    assert audio_quantity(seconds, seconds) == (expected, None)


@pytest.mark.parametrize("seconds", UNUSABLE_SECONDS, ids=repr)
def test_audio_quantity_falls_back_to_the_measured_whole_seconds(seconds: object) -> None:
    assert audio_quantity(seconds, Decimal("13.80")) == ("14", AUDIO_SECONDS_UNUSABLE)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("measured", "expected"),
    [(Decimal("14"), "14"), (Decimal("0.000001"), "1"), (Decimal("299.999"), "300")],
)
def test_the_fallback_rounds_the_measured_length_up(measured: Decimal, expected: str) -> None:
    assert audio_quantity(None, measured) == (expected, AUDIO_SECONDS_UNUSABLE)


@pytest.mark.parametrize(
    ("response", "measured", "warning"),
    [
        (Decimal("15"), Decimal("14.65"), None),
        (Decimal("295"), Decimal("294.24"), None),
        # Exactly 2 seconds apart is not more than 2.
        (Decimal("20"), Decimal("18"), None),
        # More than 2 seconds but within 5% of the response.
        (Decimal("100"), Decimal("97.9"), None),
        (Decimal("100"), Decimal("95"), None),
        (Decimal("100"), Decimal("94.9"), AUDIO_SECONDS_MISMATCH),
        (Decimal("20"), Decimal("17.9"), AUDIO_SECONDS_MISMATCH),
        # A forged header: the measured length is far below what OpenAI processed.
        (Decimal("600"), Decimal("1"), AUDIO_SECONDS_MISMATCH),
        (Decimal("1"), Decimal("300"), AUDIO_SECONDS_MISMATCH),
    ],
)
def test_audio_quantity_reports_a_large_difference_and_still_bills_the_response(
    response: Decimal, measured: Decimal, warning: str | None
) -> None:
    assert audio_quantity(response, measured) == (normalize_quantity(response), warning)


@pytest.mark.parametrize("measured", [13.8, 14, "14", None, Decimal("NaN")], ids=repr)
def test_audio_quantity_takes_only_a_finite_decimal_measurement(measured: object) -> None:
    with pytest.raises(TypeError):
        audio_quantity(Decimal("15"), measured)  # type: ignore[arg-type]


def test_audio_usage_payload_follows_the_contract_and_has_no_token_field() -> None:
    payload = audio_usage_payload(
        tenant_id="tenant-public",
        project_id="project-public",
        feature="industry_demo.transcribe",
        request_id=EVENT_ID,
        model="gpt-transcribe",
        quantity="14.65",
        event_id=EVENT_ID,
        occurred_at=dt.datetime(2026, 1, 1, 8, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    )
    assert json.dumps(payload, separators=(",", ":")) == (
        '{"schema_version":"1.0","event_id":"01J00000000000000000000000",'
        '"request_id":"01J00000000000000000000000","feature":"industry_demo.transcribe",'
        '"tenant_id":"tenant-public","project_id":"project-public","provider":"openai",'
        '"model":"gpt-transcribe","usage_type":"AUDIO_SECOND","quantity":"14.65",'
        '"unit":"SECOND","occurred_at":"2026-01-01T00:00:00.000000Z"}'
    )
    assert not any("token" in key for key in payload)
    with_conversation = audio_usage_payload(
        tenant_id="tenant-public",
        project_id="project-public",
        feature="industry_demo.transcribe",
        request_id=EVENT_ID,
        model="gpt-transcribe",
        quantity="15",
        conversation_id="conv-42",
    )
    assert with_conversation["conversation_id"] == "conv-42"
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", with_conversation["event_id"])


@pytest.mark.parametrize("quantity", ["1e1", "-1", "1.123456789", "", " 15", Decimal("15"), 15])
def test_audio_usage_payload_refuses_an_unnormalized_quantity(quantity: object) -> None:
    with pytest.raises(ValueError):
        audio_usage_payload(
            tenant_id="t",
            project_id="p",
            feature="industry_demo.transcribe",
            request_id=EVENT_ID,
            model="gpt-transcribe",
            quantity=quantity,  # type: ignore[arg-type]
        )


def test_anthropic_key_file_is_unconfigured_when_missing_or_blank(tmp_path) -> None:
    path = tmp_path / "anthropic-key"
    assert read_anthropic_key(path) is None
    path.write_text(" \n\t", encoding="utf-8")
    assert read_anthropic_key(path) is None
    path.write_text(" test-key\n", encoding="utf-8")
    assert read_anthropic_key(path) == "test-key"
