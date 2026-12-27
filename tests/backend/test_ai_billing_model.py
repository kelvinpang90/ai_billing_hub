"""The reported billing model and the conversation id (design gate #911 v7 §2.4, §2.7, §7)."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from app.ai_api.billing_model import LONG_PROMPT_RULES, is_billing_only, reported_model
from app.ai_api.client_rules import usage_payload

HAIKU = "claude-haiku-5-5"
LONG = "claude-haiku-5-5:over-100k"


def _tokens(
    input_tokens: int = 0, cache_write: int = 0, cache_read: int = 0, output_tokens: int = 7
) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
    }


def test_the_table_has_exactly_the_one_designed_row() -> None:
    assert [(r.model_code, r.threshold, r.billing_code) for r in LONG_PROMPT_RULES] == [
        (HAIKU, 100_000, LONG)
    ]


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (_tokens(60_000, 30_000, 10_000), HAIKU),
        (_tokens(60_000, 30_000, 10_001), LONG),
        (_tokens(cache_read=100_001), LONG),
        (_tokens(100_000, output_tokens=10**6), HAIKU),
    ],
    ids=["total-100000", "total-100001", "all-cache-read-100001", "output-not-counted"],
)
def test_long_prompt_boundary(tokens: dict[str, int], expected: str) -> None:
    assert reported_model(HAIKU, HAIKU, **tokens) == expected


def test_another_model_over_the_threshold_keeps_the_response_name() -> None:
    assert reported_model("claude-sonnet-5", "claude-sonnet-5", **_tokens(200_000)) == (
        "claude-sonnet-5"
    )


def test_a_dated_response_name_is_judged_by_the_resolved_code() -> None:
    dated = "claude-haiku-5-5-20261201"
    assert reported_model(HAIKU, dated, **_tokens(100_001)) == LONG
    assert reported_model(HAIKU, dated, **_tokens(100_000)) == dated
    # The response name alone never selects the long-prompt code.
    assert reported_model("claude-other", HAIKU, **_tokens(100_001)) == HAIKU


def test_only_the_long_prompt_code_is_billing_only() -> None:
    assert is_billing_only(LONG)
    assert not is_billing_only(HAIKU)
    assert not is_billing_only("claude-haiku-5-5:OVER-100K")


def _payload(conversation_id: str | None = None) -> dict:
    return usage_payload(
        tenant_id="tenant-public-id",
        project_id="project-public-id",
        feature="crm.contact_summary",
        request_id="01J00000000000000000000000",
        model=HAIKU,
        input_tokens=1,
        output_tokens=2,
        cache_creation_input_tokens=3,
        cache_read_input_tokens=4,
        occurred_at=dt.datetime(2026, 12, 27, tzinfo=dt.UTC),
        event_id="01J00000000000000000000001",
        conversation_id=conversation_id,
    )


def test_usage_payload_without_conversation_id_is_unchanged() -> None:
    payload = _payload()
    assert "conversation_id" not in payload
    assert json.dumps(payload, separators=(",", ":")) == json.dumps(
        {
            "schema_version": "1.0",
            "event_id": "01J00000000000000000000001",
            "request_id": "01J00000000000000000000000",
            "feature": "crm.contact_summary",
            "tenant_id": "tenant-public-id",
            "project_id": "project-public-id",
            "provider": "anthropic",
            "model": HAIKU,
            "usage_type": "LLM_TOKEN",
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 4,
            "occurred_at": "2026-12-27T00:00:00.000000Z",
        },
        separators=(",", ":"),
    )
    assert _payload(conversation_id=None) == payload


def test_usage_payload_with_conversation_id_writes_it() -> None:
    payload = _payload(conversation_id="conv-42")
    assert payload["conversation_id"] == "conv-42"
    assert {key: value for key, value in payload.items() if key != "conversation_id"} == _payload()
