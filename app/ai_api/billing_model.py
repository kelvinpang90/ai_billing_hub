"""The model name reported for billing (design gate #911 v7 §2.4).

Some provider prices change with the prompt length.  The billing platform keeps one set of
component prices per model, so such a request is reported under a separate, billing-only model
code that has its own price.  Both calling endpoints share this one rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class LongPromptRule:
    model_code: str
    threshold: int
    billing_code: str


# The prompt length counts input, cache writes and cache reads; it must exceed the threshold.
LONG_PROMPT_RULES: Final = (
    LongPromptRule("claude-haiku-5-5", 100_000, "claude-haiku-5-5:over-100k"),
)
_BILLING_ONLY: Final = frozenset(rule.billing_code for rule in LONG_PROMPT_RULES)


def reported_model(
    model_code: str,
    response_model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int,
    cache_read_input_tokens: int,
) -> str:
    """Pick the reported model from the catalog-resolved code and the provider's token counts."""
    prompt = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
    for rule in LONG_PROMPT_RULES:
        if rule.model_code == model_code and prompt > rule.threshold:
            return rule.billing_code
    return response_model


def is_billing_only(model_code: str) -> bool:
    """A billing-only code is never a model a caller may request."""
    return model_code in _BILLING_ONLY
