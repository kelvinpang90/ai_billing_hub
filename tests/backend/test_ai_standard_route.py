"""The provider-independent parts of the standard interface (设计闸门 #927 v3 §2, §2.7).

经路由的行为由 test_ai_anthropic_api.py 覆盖；这里只测那些用例没有走到的纯函数。
"""

from __future__ import annotations

import json

import pytest
from starlette.datastructures import Headers

from app.ai_api.access import Principal
from app.ai_api.standard_route import (
    REQUEST_ID_HEADER,
    RETRY_HEADER,
    Context,
    Failure,
    content_length,
    error_response,
    invalid,
)

PRINCIPAL = Principal(1, 2, "tenant-public", "project-public")


def _headers(*values: str) -> Headers:
    return Headers(raw=[(b"content-length", value.encode()) for value in values])


def _code(headers: Headers, maximum: int = 100) -> str:
    with pytest.raises(Failure) as caught:
        content_length(headers, maximum)
    return caught.value.code


def test_content_length_accepts_up_to_the_maximum_and_repeats_of_one_value() -> None:
    assert content_length(_headers("100"), 100) == 100
    assert content_length(_headers("0"), 100) == 0
    assert content_length(_headers("7", "7"), 100) == 7


def test_missing_content_length_is_length_required() -> None:
    assert _code(_headers()) == "LENGTH_REQUIRED"


@pytest.mark.parametrize(
    "values", [("7", "8"), ("",), ("-1",), ("+1",), (" 1",), ("1.0",), ("1" * 13,)]
)
def test_unusable_content_length_is_invalid_without_echoing_it(values: tuple[str, ...]) -> None:
    with pytest.raises(Failure) as caught:
        content_length(_headers(*values), 10**13)

    assert caught.value.code == "VALIDATION_ERROR"
    assert caught.value.message == "Invalid request field: content-length."


def test_content_length_over_the_maximum_is_payload_too_large() -> None:
    assert _code(_headers("101")) == "PAYLOAD_TOO_LARGE"
    assert _code(_headers("9" * 12), 10**12 - 2) == "PAYLOAD_TOO_LARGE"


def test_failure_takes_status_retry_and_default_text_from_the_table() -> None:
    failure = Failure("AI_BUSY")

    assert (failure.status, failure.retry, failure.message, failure.headers) == (
        503,
        True,
        "AI service is busy.",
        {},
    )
    assert invalid("messages.0").message == "Invalid request field: messages.0."
    with pytest.raises(KeyError):
        Failure("NOT_A_CODE")


def test_error_response_always_sets_retry_and_request_id_last() -> None:
    failure = Failure(
        "AI_PROVIDER_RATE_LIMITED",
        headers={"retry-after": "3", RETRY_HEADER: "false", REQUEST_ID_HEADER: "spoofed"},
    )

    response = error_response("req-1", failure, {"any": "shape"})

    assert response.status_code == 429
    assert json.loads(response.body) == {"any": "shape"}
    assert response.headers["retry-after"] == "3"
    assert response.headers.getlist(RETRY_HEADER) == ["true"]
    assert response.headers.getlist(REQUEST_ID_HEADER) == ["req-1"]
    assert error_response("req-2", Failure("AI_AUTH_FAILED"), {}).headers[RETRY_HEADER] == "false"


def test_context_fields_are_identifiers_only() -> None:
    context = Context("req-1", PRINCIPAL)

    assert context.fields() == {
        "ai_request_id": "req-1",
        "tenant_public_id": "tenant-public",
        "project_public_id": "project-public",
        "feature": None,
        "model": None,
    }
    context.feature = "customer_service.reply"
    context.model = "claude-haiku-4-5"
    assert context.fields("AI_BUSY") == {
        "ai_request_id": "req-1",
        "tenant_public_id": "tenant-public",
        "project_public_id": "project-public",
        "feature": "customer_service.reply",
        "model": "claude-haiku-4-5",
        "code": "AI_BUSY",
    }
