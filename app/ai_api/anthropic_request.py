"""Allowlisted Anthropic Messages request for the standard interface (design gate #911 v7 §2.2).

Validation and re-serialization only: no routing, no database, no network.

Optional fields that must not be null keep a ``None`` default that pydantic never
validates: an absent field stays unset and is left out of the output, while an explicit
null fails the field's own type. Fields that accept null say so in their annotation.
"""

from __future__ import annotations

import codecs
import operator
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import reduce
from typing import Annotated, Any, Final, Literal

import pydantic_core
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, TypeAdapter, ValidationError

from app.ai_api.client_rules import CONVERSATION_ID_PATTERN
from app.ai_api.messages import FEATURE_PATTERN, MAX_FEATURE_LENGTH

ANTHROPIC_VERSION: Final = "2023-06-01"
ANTHROPIC_BETA: Final = "structured-outputs-2025-12-15"
MAX_MESSAGES: Final = 200
BODY_PATH: Final = "body"
QUERY_PATH: Final = "query"
VERSION_HEADER: Final = "anthropic-version"
BETA_HEADER: Final = "anthropic-beta"
FEATURE_HEADER: Final = "x-acuven-feature"
CONVERSATION_HEADER: Final = "x-acuven-conversation-id"
_HEADERS: Final = frozenset({VERSION_HEADER, BETA_HEADER, FEATURE_HEADER, CONVERSATION_HEADER})
_UTF8_CHUNK: Final = 1 << 20
# Union tags appear in pydantic error locations; the prefix keeps them apart from field
# names so the reported path can drop them.
_TAG_PREFIX: Final = "<tag>"
_TAG_ERRORS: Final = frozenset({"union_tag_invalid", "union_tag_not_found"})
_TAGS: set[str] = set()


class AnthropicRequestError(ValueError):
    """Rejected request. Carries only a path built from this module's own names."""

    def __init__(self, path: str) -> None:
        super().__init__(f"invalid request field: {path}")
        self.path = path


def _block_tag(value: Any) -> str | None:
    kind = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    return _TAG_PREFIX + kind if isinstance(kind, str) else None


def _tagged(*members: tuple[str, type[BaseModel]]) -> Any:
    _TAGS.update(_TAG_PREFIX + kind for kind, _ in members)
    choices = [Annotated[model, Tag(_TAG_PREFIX + kind)] for kind, model in members]
    return Annotated[reduce(operator.or_, choices), Discriminator(_block_tag)]


_STRING_TAG: Final = _TAG_PREFIX + "string"
_LIST_TAG: Final = _TAG_PREFIX + "list"
_TAGS.update((_STRING_TAG, _LIST_TAG))


def _string_or_list_tag(value: Any) -> str:
    return _STRING_TAG if isinstance(value, str) else _LIST_TAG


def _string_or_list(item: Any) -> Any:
    return Annotated[
        Annotated[str, Tag(_STRING_TAG)] | Annotated[list[item], Tag(_LIST_TAG)],
        Discriminator(_string_or_list_tag),
    ]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CacheControl(_Strict):
    type: Literal["ephemeral"]
    ttl: Literal["5m"] = None


class CharLocationCitation(_Strict):
    type: Literal["char_location"]
    cited_text: str
    document_index: int
    document_title: str | None = None
    file_id: str | None = None
    start_char_index: int
    end_char_index: int


class PageLocationCitation(_Strict):
    type: Literal["page_location"]
    cited_text: str
    document_index: int
    document_title: str | None = None
    file_id: str | None = None
    start_page_number: int
    end_page_number: int


class ContentBlockLocationCitation(_Strict):
    type: Literal["content_block_location"]
    cited_text: str
    document_index: int
    document_title: str | None = None
    file_id: str | None = None
    start_block_index: int
    end_block_index: int


_Citation = _tagged(
    ("char_location", CharLocationCitation),
    ("page_location", PageLocationCitation),
    ("content_block_location", ContentBlockLocationCitation),
)


class TextBlock(_Strict):
    type: Literal["text"]
    text: str
    cache_control: CacheControl | None = None
    citations: list[_Citation] | None = None


class ImageSource(_Strict):
    type: Literal["base64"]
    media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp"]
    data: str


class ImageBlock(_Strict):
    type: Literal["image"]
    source: ImageSource
    cache_control: CacheControl | None = None


class DocumentSource(_Strict):
    type: Literal["base64"]
    media_type: Literal["application/pdf"]
    data: str


class CitationsConfig(_Strict):
    enabled: bool = None


class DocumentBlock(_Strict):
    type: Literal["document"]
    source: DocumentSource
    cache_control: CacheControl | None = None
    title: str | None = None
    context: str | None = None
    citations: CitationsConfig | None = None


class DirectCaller(_Strict):
    type: Literal["direct"]


class ToolUseBlock(_Strict):
    type: Literal["tool_use"]
    id: str
    name: str
    input: dict[str, Any]
    cache_control: CacheControl | None = None
    caller: DirectCaller = None
    toolset_name: None = None


_ToolResultContent = _string_or_list(
    _tagged(("text", TextBlock), ("image", ImageBlock), ("document", DocumentBlock))
)


class ToolResultBlock(_Strict):
    type: Literal["tool_result"]
    tool_use_id: str
    content: _ToolResultContent = None
    is_error: bool = None
    cache_control: CacheControl | None = None
    toolset_name: None = None


class ThinkingBlock(_Strict):
    type: Literal["thinking"]
    thinking: str
    signature: str


class RedactedThinkingBlock(_Strict):
    type: Literal["redacted_thinking"]
    data: str


_MessageContent = _string_or_list(
    _tagged(
        ("text", TextBlock),
        ("image", ImageBlock),
        ("document", DocumentBlock),
        ("tool_use", ToolUseBlock),
        ("tool_result", ToolResultBlock),
        ("thinking", ThinkingBlock),
        ("redacted_thinking", RedactedThinkingBlock),
    )
)


_System = _string_or_list(TextBlock)


class Message(_Strict):
    role: Literal["user", "assistant"]
    content: _MessageContent


class Tool(_Strict):
    type: Literal["custom"] = None
    name: str
    description: str = None
    input_schema: dict[str, Any]
    cache_control: CacheControl | None = None
    strict: bool = None


class ToolChoiceAuto(_Strict):
    type: Literal["auto"]
    disable_parallel_tool_use: bool = None


class ToolChoiceAny(_Strict):
    type: Literal["any"]
    disable_parallel_tool_use: bool = None


class ToolChoiceTool(_Strict):
    type: Literal["tool"]
    name: str
    disable_parallel_tool_use: bool = None


class ToolChoiceNone(_Strict):
    type: Literal["none"]


_ToolChoice = _tagged(
    ("auto", ToolChoiceAuto),
    ("any", ToolChoiceAny),
    ("tool", ToolChoiceTool),
    ("none", ToolChoiceNone),
)


class ThinkingAdaptive(_Strict):
    type: Literal["adaptive"]
    display: Literal["summarized", "omitted"] | None = None


class ThinkingEnabled(_Strict):
    type: Literal["enabled"]
    budget_tokens: int
    display: Literal["summarized", "omitted"] | None = None


class ThinkingDisabled(_Strict):
    type: Literal["disabled"]


_ThinkingConfig = _tagged(
    ("adaptive", ThinkingAdaptive),
    ("enabled", ThinkingEnabled),
    ("disabled", ThinkingDisabled),
)


class OutputFormat(_Strict):
    type: Literal["json_schema"]
    schema_: dict[str, Any] = Field(alias="schema")


class OutputConfig(_Strict):
    effort: Literal["low", "medium", "high", "xhigh", "max"] = None
    format: OutputFormat = None


class AnthropicRequest(_Strict):
    model: str
    max_tokens: int = Field(ge=1)
    system: _System = None
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    tools: list[Tool] = None
    tool_choice: _ToolChoice = None
    thinking: _ThinkingConfig = None
    output_config: OutputConfig = None
    stop_sequences: list[str] = None
    stream: Literal[False] = None


_MODELS: Final = (
    CacheControl,
    CharLocationCitation,
    PageLocationCitation,
    ContentBlockLocationCitation,
    TextBlock,
    ImageSource,
    ImageBlock,
    DocumentSource,
    CitationsConfig,
    DocumentBlock,
    DirectCaller,
    ToolUseBlock,
    ToolResultBlock,
    ThinkingBlock,
    RedactedThinkingBlock,
    Message,
    Tool,
    ToolChoiceAuto,
    ToolChoiceAny,
    ToolChoiceTool,
    ToolChoiceNone,
    ThinkingAdaptive,
    ThinkingEnabled,
    ThinkingDisabled,
    OutputFormat,
    OutputConfig,
    AnthropicRequest,
)
_FIELD_NAMES: Final = frozenset(
    field.alias or name for model in _MODELS for name, field in model.model_fields.items()
)
_REQUEST_ADAPTER: Final = TypeAdapter(AnthropicRequest)


def _is_utf8(body: bytes) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for start in range(0, len(body), _UTF8_CHUNK):
            decoder.decode(body[start : start + _UTF8_CHUNK])
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _error_path(error: Any) -> str:
    """Path of one pydantic error: own field names and list indices only, never input."""
    loc = error["loc"]
    parts: list[str] = []
    for position, item in enumerate(loc):
        if isinstance(item, int):
            parts.append(str(item))
        elif error["type"] == "extra_forbidden" and position == len(loc) - 1:
            parts.append("*")
        elif item in _TAGS:
            continue
        else:
            parts.append(item if item in _FIELD_NAMES else "*")
    if error["type"] in _TAG_ERRORS and isinstance(error.get("input"), dict):
        parts.append("type")
    return ".".join(parts) or BODY_PATH


def _validate(body: bytes) -> tuple[AnthropicRequest | None, str | None]:
    if not _is_utf8(body):
        return None, BODY_PATH
    try:
        # Parsed once; duplicate keys resolve here, and the model below is what gets
        # re-serialized, so the validated value is the forwarded value.
        document = pydantic_core.from_json(body, allow_inf_nan=False)
    except ValueError:
        return None, BODY_PATH
    try:
        return AnthropicRequest.model_validate(document), None
    except ValidationError as exc:
        return None, _error_path(exc.errors(include_url=False, include_context=False)[0])


def parse_request(body: bytes, max_tokens_limit: int) -> AnthropicRequest:
    """Validate raw request bytes against the allowlist; raise AnthropicRequestError."""
    request, path = _validate(body)
    if request is not None and request.max_tokens > max_tokens_limit:
        path = "max_tokens"
    # Raised outside any except block so no pydantic error, which holds input, is chained.
    if path is not None:
        raise AnthropicRequestError(path)
    return request


def serialize_request(request: AnthropicRequest, model: str) -> bytes:
    """UTF-8 JSON of the validated request with the resolved model; only fields given."""
    return _REQUEST_ADAPTER.dump_json(
        request.model_copy(update={"model": model}), by_alias=True, exclude_unset=True
    )


@dataclass(frozen=True)
class RequestHeaders:
    feature: str
    conversation_id: str | None


def _beta_is_allowed(value: str | None) -> bool:
    if value is None or not value.strip():
        return True
    return all(item.strip() == ANTHROPIC_BETA for item in value.split(","))


def validate_request_headers(headers: Iterable[tuple[str, str]]) -> RequestHeaders:
    """Apply the §2.2 header rules to (name, value) pairs; a governed header given twice fails."""
    values: dict[str, str] = {}
    for name, value in headers:
        key = name.lower()
        if key not in _HEADERS:
            continue
        if key in values:
            raise AnthropicRequestError(key)
        values[key] = value
    if values.get(VERSION_HEADER) != ANTHROPIC_VERSION:
        raise AnthropicRequestError(VERSION_HEADER)
    if not _beta_is_allowed(values.get(BETA_HEADER)):
        raise AnthropicRequestError(BETA_HEADER)
    feature = values.get(FEATURE_HEADER)
    if (
        feature is None
        or len(feature) > MAX_FEATURE_LENGTH
        or re.fullmatch(FEATURE_PATTERN, feature) is None
    ):
        raise AnthropicRequestError(FEATURE_HEADER)
    conversation_id = values.get(CONVERSATION_HEADER)
    if (
        conversation_id is not None
        and re.fullmatch(CONVERSATION_ID_PATTERN, conversation_id) is None
    ):
        raise AnthropicRequestError(CONVERSATION_HEADER)
    return RequestHeaders(feature=feature, conversation_id=conversation_id)


def validate_query(params: Iterable[tuple[str, str]]) -> None:
    """Only no query parameters, or exactly one `beta=true`."""
    items = list(params)
    if items and items != [("beta", "true")]:
        raise AnthropicRequestError(QUERY_PATH)
