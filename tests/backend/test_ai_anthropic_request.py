"""Standard-interface request allowlist (design gate #911 v7 §2.2, §7)."""

from __future__ import annotations

import copy
import json

import pytest

from app.ai_api import anthropic_request
from app.ai_api.anthropic_request import (
    AnthropicRequest,
    AnthropicRequestError,
    RequestHeaders,
    parse_request,
    serialize_request,
    validate_query,
    validate_request_headers,
)
from app.ai_api.client_rules import CONVERSATION_ID_PATTERN
from app.ai_api.messages import FEATURE_PATTERN
from app.schemas.usage_ingest import REQUEST_ID_PATTERN

LIMIT = 16_000
MODEL = "claude-haiku-5-5"
SENTINEL = "SENTINEL-7f3a91"
PNG = "iVBORw0KGgo="
PDF = "JVBERi0xLjQK"


def minimal(**overrides: object) -> dict:
    document: dict = {
        "model": MODEL,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hello"}],
    }
    document.update(overrides)
    return document


def tool_loop() -> dict:
    """Second round of an SDK tool loop, using every allowlisted field."""
    return {
        "model": MODEL,
        "max_tokens": 4096,
        "system": [
            {"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}
        ],
        "tools": [
            {
                "name": "lookup_order",
                "description": "Look up an order.",
                "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                "cache_control": {"type": "ephemeral", "ttl": "5m"},
                "strict": True,
            },
            {"type": "custom", "name": "noop", "input_schema": {"type": "object"}},
        ],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        "thinking": {"type": "enabled", "budget_tokens": 2048, "display": "summarized"},
        "output_config": {
            "effort": "xhigh",
            "format": {"type": "json_schema", "schema": {"type": "object"}},
        },
        "stop_sequences": ["END"],
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Where is my order?"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": PNG},
                        "cache_control": {"type": "ephemeral"},
                    },
                    {
                        "type": "document",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": PDF},
                        "title": "Terms",
                        "context": "Shop terms",
                        "citations": {"enabled": True},
                        "cache_control": None,
                    },
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Check the order.", "signature": "sig"},
                    {"type": "redacted_thinking", "data": "opaque"},
                    {
                        "type": "text",
                        "text": "Per the terms",
                        "citations": [
                            {
                                "type": "char_location",
                                "cited_text": "terms",
                                "document_index": 0,
                                "document_title": "Terms",
                                "file_id": None,
                                "start_char_index": 0,
                                "end_char_index": 5,
                            },
                            {
                                "type": "page_location",
                                "cited_text": "page",
                                "document_index": 0,
                                "document_title": None,
                                "start_page_number": 1,
                                "end_page_number": 2,
                            },
                            {
                                "type": "content_block_location",
                                "cited_text": "block",
                                "document_index": 0,
                                "start_block_index": 0,
                                "end_block_index": 1,
                            },
                        ],
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "lookup_order",
                        "input": {"id": "A-1"},
                        "caller": {"type": "direct"},
                        "toolset_name": None,
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "is_error": False,
                        "toolset_name": None,
                        "cache_control": {"type": "ephemeral"},
                        "content": [
                            {"type": "text", "text": "shipped"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/webp",
                                    "data": PNG,
                                },
                            },
                            {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "media_type": "application/pdf",
                                    "data": PDF,
                                },
                            },
                        ],
                    },
                    {"type": "tool_result", "tool_use_id": "toolu_2", "content": "plain"},
                ],
            },
        ],
    }


def encode(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


def parse(document: object, limit: int = LIMIT) -> AnthropicRequest:
    return parse_request(encode(document), limit)


def round_trip(document: object) -> dict:
    request = parse(document)
    return json.loads(serialize_request(request, request.model))


def rejected_path(body: bytes, limit: int = LIMIT) -> str:
    with pytest.raises(AnthropicRequestError) as caught:
        parse_request(body, limit)
    return caught.value.path


def headers(**overrides: str | None) -> list[tuple[str, str]]:
    values: dict[str, str | None] = {
        "anthropic-version": "2023-06-01",
        "X-Acuven-Feature": "customer_service.reply",
    }
    values.update(overrides)
    return [(name, value) for name, value in values.items() if value is not None]


def header_path(pairs: list[tuple[str, str]]) -> str:
    with pytest.raises(AnthropicRequestError) as caught:
        validate_request_headers(pairs)
    return caught.value.path


def test_full_tool_loop_round_trips_unchanged() -> None:
    document = tool_loop()
    assert round_trip(document) == document


def test_output_holds_only_given_fields() -> None:
    document = minimal()
    assert round_trip(document) == document


def test_serialize_replaces_model_and_keeps_the_request() -> None:
    request = parse(minimal())
    output = json.loads(serialize_request(request, "claude-haiku-5-5-20261201"))
    assert output["model"] == "claude-haiku-5-5-20261201"
    assert request.model == MODEL


def test_serialize_returns_bytes() -> None:
    assert isinstance(serialize_request(parse(minimal()), MODEL), bytes)


def _set(document: dict, path: tuple, value: object) -> dict:
    target = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return document


ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}

ALLOWLIST_REJECTIONS = [
    pytest.param(
        ("tools",),
        [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
        "tools.0.type",
        id="server-tool",
    ),
    pytest.param(
        ("tools",),
        [{"type": "bash_20250124", "name": "bash"}],
        "tools.0.type",
        id="client-builtin-tool",
    ),
    pytest.param(
        ("messages", 0, "content", 1, "source"),
        {"type": "url", "url": "https://example.com/a.png"},
        "messages.0.content.1.source.type",
        id="image-url-source",
    ),
    pytest.param(
        ("messages", 0, "content", 2, "source"),
        {"type": "url", "url": "https://example.com/a.pdf"},
        "messages.0.content.2.source.type",
        id="document-url-source",
    ),
    pytest.param(
        ("messages", 0, "content", 1, "source"),
        {"type": "file", "file_id": "file_011"},
        "messages.0.content.1.source.type",
        id="image-file-source",
    ),
    pytest.param(
        ("messages", 0, "content", 2, "source"),
        {"type": "file", "file_id": "file_011"},
        "messages.0.content.2.source.type",
        id="document-file-source",
    ),
    pytest.param(
        ("messages", 0, "content", 2, "source"),
        {"type": "text", "media_type": "text/plain", "data": "x"},
        "messages.0.content.2.source.type",
        id="document-text-source",
    ),
    pytest.param(
        ("messages", 0, "content", 1, "source", "media_type"),
        "image/bmp",
        "messages.0.content.1.source.media_type",
        id="image-media-type",
    ),
    pytest.param(
        ("tools", 0, "cache_control"),
        ONE_HOUR,
        "tools.0.cache_control.ttl",
        id="one-hour-cache-tool",
    ),
    pytest.param(
        ("system", 0, "cache_control"),
        ONE_HOUR,
        "system.0.cache_control.ttl",
        id="one-hour-cache-system",
    ),
    pytest.param(
        ("messages", 0, "content", 1, "cache_control"),
        ONE_HOUR,
        "messages.0.content.1.cache_control.ttl",
        id="one-hour-cache-content",
    ),
    pytest.param(
        ("messages", 2, "content", 0, "cache_control"),
        ONE_HOUR,
        "messages.2.content.0.cache_control.ttl",
        id="one-hour-cache-tool-result",
    ),
    pytest.param(
        ("system", 0, "cache_control"),
        {"type": "persistent"},
        "system.0.cache_control.type",
        id="cache-type",
    ),
    pytest.param(("stream",), True, "stream", id="stream-true"),
    pytest.param(("metadata",), {"user_id": "u"}, "*", id="unknown-top-level"),
    pytest.param(("temperature",), 0.2, "*", id="temperature"),
    pytest.param(("service_tier",), "auto", "*", id="service-tier"),
    pytest.param(("container",), "c", "*", id="container"),
    pytest.param(("mcp_servers",), [], "*", id="mcp-servers"),
    pytest.param(
        ("messages", 0, "content", 0, "extra"),
        1,
        "messages.0.content.0.*",
        id="unknown-block-field",
    ),
    pytest.param(
        ("messages", 0, "content", 0),
        {"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}},
        "messages.0.content.0.type",
        id="server-tool-use-block",
    ),
    pytest.param(
        ("messages", 0, "content", 0),
        {"text": "no type"},
        "messages.0.content.0.type",
        id="block-without-type",
    ),
    pytest.param(
        ("messages", 2, "content", 0, "content", 0),
        {"type": "search_result", "source": "s", "title": "t", "content": []},
        "messages.2.content.0.content.0.type",
        id="search-result-in-tool-result",
    ),
    pytest.param(
        ("messages", 2, "content", 0, "content", 0),
        {"type": "tool_use", "id": "t", "name": "n", "input": {}},
        "messages.2.content.0.content.0.type",
        id="tool-use-in-tool-result",
    ),
    pytest.param(
        ("messages", 1, "content", 2, "citations", 0),
        {
            "type": "web_search_result_location",
            "cited_text": "x",
            "url": "https://example.com",
            "title": "t",
            "encrypted_index": "e",
        },
        "messages.1.content.2.citations.0.type",
        id="web-search-citation",
    ),
    pytest.param(
        ("messages", 1, "content", 2, "citations", 0),
        {
            "type": "search_result_location",
            "cited_text": "x",
            "source": "s",
            "title": "t",
            "search_result_index": 0,
            "start_block_index": 0,
            "end_block_index": 1,
        },
        "messages.1.content.2.citations.0.type",
        id="search-result-citation",
    ),
    pytest.param(
        ("messages", 0, "content", 2, "citations", "extra"),
        True,
        "messages.0.content.2.citations.*",
        id="document-citations-extra",
    ),
    pytest.param(
        ("messages", 1, "content", 3, "caller"),
        {"type": "code_execution_20250825", "tool_id": "x"},
        "messages.1.content.3.caller.type",
        id="caller-not-direct",
    ),
    pytest.param(
        ("messages", 1, "content", 3, "toolset_name"),
        "toolset",
        "messages.1.content.3.toolset_name",
        id="tool-use-toolset-name",
    ),
    pytest.param(
        ("messages", 2, "content", 0, "toolset_name"),
        "toolset",
        "messages.2.content.0.toolset_name",
        id="tool-result-toolset-name",
    ),
    pytest.param(
        ("messages", 1, "content", 3, "input"),
        ["not", "an", "object"],
        "messages.1.content.3.input",
        id="tool-input-not-object",
    ),
    pytest.param(
        ("tools", 0, "input_schema"),
        "object",
        "tools.0.input_schema",
        id="input-schema-not-object",
    ),
    pytest.param(("messages", 0, "role"), "system", "messages.0.role", id="role-system"),
    pytest.param(("tool_choice",), {"type": "required"}, "tool_choice.type", id="tool-choice"),
    pytest.param(
        ("tool_choice",),
        {"type": "none", "disable_parallel_tool_use": True},
        "tool_choice.*",
        id="tool-choice-none-parallel",
    ),
    pytest.param(("thinking",), {"type": "always"}, "thinking.type", id="thinking-type"),
    pytest.param(
        ("thinking",),
        {"type": "disabled", "display": "omitted"},
        "thinking.*",
        id="thinking-disabled-display",
    ),
    pytest.param(("thinking", "display"), "full", "thinking.display", id="thinking-display-value"),
    pytest.param(("output_config", "effort"), "turbo", "output_config.effort", id="effort-value"),
    pytest.param(("output_config", "task_budget"), 1, "output_config.*", id="output-config"),
    pytest.param(
        ("output_config", "format", "type"),
        "json_object",
        "output_config.format.type",
        id="format-type",
    ),
    pytest.param(("tools", 0, "strict"), "true", "tools.0.strict", id="strict-not-bool"),
    pytest.param(("max_tokens",), "1024", "max_tokens", id="max-tokens-string"),
    pytest.param(("max_tokens",), True, "max_tokens", id="max-tokens-bool"),
    pytest.param(("max_tokens",), 0, "max_tokens", id="max-tokens-zero"),
    pytest.param(("messages",), [], "messages", id="no-messages"),
    pytest.param(("stop_sequences",), "END", "stop_sequences", id="stop-sequences-string"),
]


@pytest.mark.parametrize(("path", "value", "expected"), ALLOWLIST_REJECTIONS)
def test_allowlist_rejects(path: tuple, value: object, expected: str) -> None:
    document = _set(tool_loop(), path, value)
    assert rejected_path(encode(document)) == expected


NULL_REJECTIONS = [
    (("system",), "system"),
    (("tools",), "tools"),
    (("tool_choice",), "tool_choice"),
    (("thinking",), "thinking"),
    (("output_config",), "output_config"),
    (("output_config", "effort"), "output_config.effort"),
    (("stop_sequences",), "stop_sequences"),
    (("stream",), "stream"),
    (("model",), "model"),
    (("tools", 0, "description"), "tools.0.description"),
    (("tools", 0, "strict"), "tools.0.strict"),
    (("tool_choice", "disable_parallel_tool_use"), "tool_choice.disable_parallel_tool_use"),
    (("system", 0, "cache_control", "ttl"), "system.0.cache_control.ttl"),
    (("messages", 0, "content"), "messages.0.content"),
    (("messages", 0, "content", 0, "text"), "messages.0.content.0.text"),
    (("messages", 0, "content", 1, "source"), "messages.0.content.1.source"),
    (
        ("messages", 0, "content", 2, "citations", "enabled"),
        "messages.0.content.2.citations.enabled",
    ),
    (("messages", 1, "content", 3, "caller"), "messages.1.content.3.caller"),
    (("messages", 2, "content", 0, "content"), "messages.2.content.0.content"),
    (("messages", 2, "content", 0, "is_error"), "messages.2.content.0.is_error"),
    (("messages", 1, "content", 0, "signature"), "messages.1.content.0.signature"),
    (
        ("messages", 1, "content", 2, "citations", 0, "cited_text"),
        "messages.1.content.2.citations.0.cited_text",
    ),
]


@pytest.mark.parametrize(("path", "expected"), NULL_REJECTIONS)
def test_null_outside_listed_positions_is_rejected(path: tuple, expected: str) -> None:
    document = _set(tool_loop(), path, None)
    assert rejected_path(encode(document)) == expected


NULL_ACCEPTED = [
    ("tools", 0, "cache_control"),
    ("system", 0, "cache_control"),
    ("messages", 0, "content", 1, "cache_control"),
    ("messages", 2, "content", 0, "cache_control"),
    ("messages", 2, "content", 0, "content", 0, "cache_control"),
    ("messages", 1, "content", 3, "cache_control"),
    ("messages", 0, "content", 0, "citations"),
    ("messages", 0, "content", 2, "title"),
    ("messages", 0, "content", 2, "context"),
    ("messages", 0, "content", 2, "citations"),
    ("messages", 1, "content", 2, "citations", 0, "document_title"),
    ("messages", 1, "content", 2, "citations", 1, "file_id"),
    ("messages", 1, "content", 3, "toolset_name"),
    ("messages", 2, "content", 0, "toolset_name"),
    ("thinking", "display"),
]


@pytest.mark.parametrize("path", NULL_ACCEPTED)
def test_null_at_listed_positions_is_kept(path: tuple) -> None:
    document = _set(tool_loop(), path, None)
    assert round_trip(document) == document


def test_adaptive_thinking_display_null_is_kept() -> None:
    document = minimal(thinking={"type": "adaptive", "display": None})
    assert round_trip(document) == document


def test_explicit_null_and_absent_field_stay_distinct() -> None:
    with_null = minimal(
        messages=[{"role": "user", "content": [{"type": "text", "text": "x", "citations": None}]}]
    )
    absent = minimal(messages=[{"role": "user", "content": [{"type": "text", "text": "x"}]}])
    null_block = round_trip(with_null)["messages"][0]["content"][0]
    absent_block = round_trip(absent)["messages"][0]["content"][0]
    assert "citations" in null_block and null_block["citations"] is None
    assert "citations" not in absent_block


@pytest.mark.parametrize(
    "document",
    [
        minimal(tool_choice={"type": "any"}),
        minimal(tool_choice={"type": "any", "disable_parallel_tool_use": False}),
        minimal(tool_choice={"type": "tool", "name": "lookup_order"}),
        minimal(tool_choice={"type": "tool", "name": "n", "disable_parallel_tool_use": True}),
        minimal(tool_choice={"type": "none"}),
        minimal(thinking={"type": "adaptive"}),
        minimal(thinking={"type": "adaptive", "display": "omitted"}),
        minimal(thinking={"type": "disabled"}),
        minimal(output_config={"effort": "max"}),
        minimal(output_config={"effort": "low"}),
        minimal(system="plain system prompt"),
        minimal(stop_sequences=[]),
        minimal(messages=[{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]),
    ],
)
def test_allowlisted_variants_round_trip(document: dict) -> None:
    assert round_trip(document) == document


@pytest.mark.parametrize("media_type", ["image/jpeg", "image/png", "image/gif", "image/webp"])
def test_image_media_types(media_type: str) -> None:
    block = {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": PNG}}
    document = minimal(messages=[{"role": "user", "content": [block]}])
    assert round_trip(document) == document


def test_cache_control_key_inside_tool_input_and_schema_is_allowed() -> None:
    document = tool_loop()
    arbitrary = {"cache_control": ONE_HOUR, "type": "url", "nested": [{"cache_control": None}]}
    document["messages"][1]["content"][3]["input"] = copy.deepcopy(arbitrary)
    document["tools"][0]["input_schema"]["properties"]["cache_control"] = copy.deepcopy(arbitrary)
    document["output_config"]["format"]["schema"]["cache_control"] = copy.deepcopy(arbitrary)
    assert round_trip(document) == document


def _duplicate_body(first: str, second: str) -> bytes:
    return (
        b'{"model": "'
        + first.encode()
        + b'", "max_tokens": 10, "model": "'
        + second.encode()
        + b'", "max_tokens": 20, "messages": [{"role": "user", "content": '
        b'[{"type": "text", "text": "one", "text": "two"}]}]}'
    )


def test_duplicate_keys_validated_value_is_forwarded_value() -> None:
    request = parse_request(_duplicate_body("claude-haiku-5-5", "claude-opus-5-5"), LIMIT)
    output = serialize_request(request, request.model)
    forwarded = json.loads(output)
    assert forwarded["model"] == request.model
    assert forwarded["max_tokens"] == request.max_tokens
    assert forwarded["messages"][0]["content"][0]["text"] == request.messages[0].content[0].text
    assert output.count(b'"model"') == 1
    assert output.count(b'"max_tokens"') == 1
    assert output.count(b'"text":') == 1


def test_duplicate_keys_are_checked_on_the_value_that_is_kept() -> None:
    body = (
        b'{"model": "m", "max_tokens": 10, "stream": true, "stream": false,'
        b' "messages": [{"role": "user", "content": "x"}]}'
    )
    try:
        request = parse_request(body, LIMIT)
    except AnthropicRequestError as exc:
        assert exc.path == "stream"
    else:
        assert json.loads(serialize_request(request, "m"))["stream"] is request.stream


def test_two_hundred_messages_pass_and_two_hundred_one_fail() -> None:
    messages = [{"role": "user", "content": "x"}] * 200
    assert len(parse(minimal(messages=messages)).messages) == 200
    assert rejected_path(encode(minimal(messages=[*messages, messages[0]]))) == "messages"


def test_max_tokens_up_to_the_given_limit() -> None:
    assert parse(minimal(max_tokens=4096), limit=4096).max_tokens == 4096
    assert rejected_path(encode(minimal(max_tokens=4097)), limit=4096) == "max_tokens"


def test_emoji_body_round_trips() -> None:
    text = "你好 😀👩‍👩‍👧 café"
    document = minimal(
        system=text,
        messages=[
            {"role": "user", "content": [{"type": "text", "text": text}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t", "name": "n", "input": {"q": text}}],
            },
        ],
    )
    request = parse(document)
    output = serialize_request(request, MODEL)
    assert text.encode("utf-8") in output
    assert json.loads(output.decode("utf-8")) == document
    assert parse_request(output, LIMIT) == request


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"\xff\xfe",
        b'{"model": "\xc3\x28", "max_tokens": 1, "messages": []}',
        b"{",
        b"[]",
        b'"text"',
        b"null",
        b'{"model": "m", "max_tokens": NaN, "messages": [{"role": "user", "content": "x"}]}',
    ],
)
def test_not_utf8_or_not_json_object_is_body(body: bytes) -> None:
    assert rejected_path(body) == "body"


def _sentinel_cases() -> list[bytes]:
    unknown_key = minimal()
    unknown_key[SENTINEL] = SENTINEL
    bad_type = minimal(messages=[{"role": "user", "content": [{"type": SENTINEL, SENTINEL: 1}]}])
    bad_role = minimal(messages=[{"role": SENTINEL, "content": SENTINEL}])
    nested_key = minimal(
        messages=[{"role": "user", "content": [{"type": "text", "text": SENTINEL, SENTINEL: 1}]}]
    )
    bad_cache = minimal(
        system=[{"type": "text", "text": SENTINEL, "cache_control": {"type": SENTINEL}}]
    )
    return [
        encode(unknown_key),
        encode(bad_type),
        encode(bad_role),
        encode(nested_key),
        encode(bad_cache),
        encode(minimal(model=[SENTINEL])),
        b'{"' + SENTINEL.encode() + b'": ',
        SENTINEL.encode() + b"\xff",
    ]


@pytest.mark.parametrize("body", _sentinel_cases())
def test_error_text_holds_no_request_content(body: bytes) -> None:
    with pytest.raises(AnthropicRequestError) as caught:
        parse_request(body, LIMIT)
    exc = caught.value
    for text in (str(exc), repr(exc), exc.path, *map(str, exc.args)):
        assert SENTINEL not in text
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_header_error_text_holds_no_header_value() -> None:
    pairs = headers(**{"X-Acuven-Feature": SENTINEL, "anthropic-beta": None})
    with pytest.raises(AnthropicRequestError) as caught:
        validate_request_headers(pairs)
    assert SENTINEL not in str(caught.value)
    assert caught.value.path == "x-acuven-feature"


def test_headers_accept_the_standard_set() -> None:
    result = validate_request_headers(
        headers(**{"X-Acuven-Conversation-Id": "conv_01:a-b.c", "X-Api-Key": "k"})
    )
    assert result == RequestHeaders(
        feature="customer_service.reply", conversation_id="conv_01:a-b.c"
    )
    assert validate_request_headers(headers()).conversation_id is None


def test_header_names_are_case_insensitive() -> None:
    pairs = [("Anthropic-Version", "2023-06-01"), ("x-acuven-feature", "chatbot.reply")]
    assert validate_request_headers(pairs).feature == "chatbot.reply"


@pytest.mark.parametrize("version", [None, "", "2026-01-01", "2023-06-02", "2023-06-01,2026-01-01"])
def test_anthropic_version_other_than_2023_06_01_is_rejected(version: str | None) -> None:
    assert header_path(headers(**{"anthropic-version": version})) == "anthropic-version"


@pytest.mark.parametrize(
    "beta",
    [
        None,
        "",
        "  ",
        "structured-outputs-2025-12-15",
        " structured-outputs-2025-12-15 ",
        "structured-outputs-2025-12-15,structured-outputs-2025-12-15",
        "structured-outputs-2025-12-15 , structured-outputs-2025-12-15",
    ],
)
def test_structured_outputs_beta_is_accepted(beta: str | None) -> None:
    validate_request_headers(headers(**{"anthropic-beta": beta}))


@pytest.mark.parametrize(
    "beta",
    [
        "files-api-2025-04-14",
        "prompt-caching-2024-07-31",
        "extended-cache-ttl-2025-04-11",
        "structured-outputs-2025-11-13",
        "structured-outputs-2025-12-15,files-api-2025-04-14",
        "structured-outputs-2025-12-15,,structured-outputs-2025-12-15",
        "structured-outputs-2025-12-15,",
        ",structured-outputs-2025-12-15",
        "structured-outputs-2025-12-15, ,structured-outputs-2025-12-15",
    ],
)
def test_other_beta_values_are_rejected(beta: str) -> None:
    assert header_path(headers(**{"anthropic-beta": beta})) == "anthropic-beta"


@pytest.mark.parametrize(
    "feature", [None, "", "reply", "Customer.reply", "customer.reply\n", "a." + "b" * 70]
)
def test_feature_header_follows_the_feature_rule(feature: str | None) -> None:
    assert header_path(headers(**{"X-Acuven-Feature": feature})) == "x-acuven-feature"


@pytest.mark.parametrize("conversation_id", ["", "has space", "x" * 129, "id\n", "é"])
def test_conversation_id_header_follows_the_ingest_rule(conversation_id: str) -> None:
    pairs = headers(**{"X-Acuven-Conversation-Id": conversation_id})
    assert header_path(pairs) == "x-acuven-conversation-id"


def test_governed_header_given_twice_is_rejected() -> None:
    pairs = [*headers(), ("Anthropic-Version", "2023-06-01")]
    assert header_path(pairs) == "anthropic-version"


def test_conversation_id_pattern_matches_ingest() -> None:
    assert CONVERSATION_ID_PATTERN == REQUEST_ID_PATTERN


def test_feature_rule_is_the_existing_pattern() -> None:
    assert anthropic_request.FEATURE_PATTERN is FEATURE_PATTERN


@pytest.mark.parametrize("params", [[], [("beta", "true")]])
def test_query_accepts_none_or_beta_true(params: list[tuple[str, str]]) -> None:
    validate_query(params)


@pytest.mark.parametrize(
    "params",
    [
        [("beta", "false")],
        [("beta", "True")],
        [("beta", "true"), ("beta", "true")],
        [("beta", "true"), ("x", "1")],
        [("x", "1")],
        [("beta", "")],
    ],
)
def test_query_rejects_anything_else(params: list[tuple[str, str]]) -> None:
    with pytest.raises(AnthropicRequestError) as caught:
        validate_query(params)
    assert caught.value.path == "query"
