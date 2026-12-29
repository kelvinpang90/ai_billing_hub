"""From a transcription to the ledger (设计闸门 #927 v3 §7, AIH-TASK-299).

§7 里转写的计费各行，在 MySQL 上一路跑到账本：转写地址调用、outbox 投递到摄取、计价、
入账都走真实代码，只有 OpenAI 与 Anthropic 是模拟（`ai_billing_hub`，定义在 ai_mysql_world.py）。

- **载荷能过摄取** — OpenAI 应答里各种合格的秒数写法，生成的载荷经真实的摄取接口入库，
  数量逐位相等；把 `unit` 去掉、加一个 token 字段作对照，两条都被拒、行停在 `DEAD`；
- **计费** — 应答 15 秒与 7.3 秒，按全局倍数规则、按客户的固定单价规则入账；命中的固定单价
  规则缺 `AUDIO_SECOND` 时停在 `PRICING_ERROR`，没录供应商价时停在 `PRICING_ERROR`
  （`NO_PROVIDER_PRICE`），都不扣款；用量归到该密钥的租户与项目，`feature` 与对话编号照带；
- **停用与恢复** — `PREPAID` 余额归零 → 转写 403 `AI_SERVICE_BLOCKED`、没有请求发往 OpenAI →
  充值 → 同一把密钥 200，照常扣款；同一项目先转写再调文字接口，恰好两条用量、两笔扣款；
- **模型串用** — 两个地址各用对方的模型，以及 OpenAI 的文字模型，都是 `MODEL_NOT_ALLOWED`。

金额都按手算核对，写死成 Decimal：供应商价 0.000075 USD/秒 × 4.5 × 2（全局 MARKUP），
或客户的固定单价 0.0625 MYR/秒。没有 `BILLING_TEST_DATABASE_URL` 时整个文件 skip ——
**skip 不算通过**，CI 设了它。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import audio_samples as samples
import pytest
from ai_mysql_world import (
    FEATURE,
    GPT_TRANSCRIBE,
    HAIKU,
    HAIKU_ALIAS,
    OPENAI_TEXT_MODEL,
    TRANSCRIBE_FEATURE,
    BillingHub,
    Caller,
)
from sqlalchemy import update
from test_ai_anthropic_billing import OPENING, PLAIN, PLAIN_AMOUNT, assert_refused

from app.ai_api.client_rules import normalize_quantity
from app.ai_api.outbox import AiUsageOutbox, AiUsageOutboxStatus
from app.models.tenancy import BillingMode, BillingStatus
from app.models.usage import UsageEventStatus
from app.services.usage_billing import Outcome

# 客户的固定单价：每秒 0.0625 MYR。
AUDIO_FIXED_RATE = "0.0625"
# 命中但不含 AUDIO_SECOND 的固定单价规则：只按 token 定价（§2.4「定价规则」）。
TOKEN_ONLY_FIXED_RATES = {
    "LLM_INPUT_TOKEN": "0.125",
    "LLM_OUTPUT_TOKEN": "0.5",
    "LLM_CACHE_WRITE_TOKEN": "0.25",
    "LLM_CACHE_READ_TOKEN": "0.015625",
}
# 15 秒：15 × 0.000075 = 0.001125 USD → × 4.5 = 0.0050625 MYR → × 2 = 0.010125；
#        固定单价 15 × 0.0625 = 0.9375。
# 7.3 秒：7.3 × 0.000075 = 0.0005475 USD → × 4.5 = 0.00246375 MYR → × 2 = 0.0049275；
#        固定单价 7.3 × 0.0625 = 0.45625。
SOURCE_15 = Decimal("0.001125")
ESTIMATED_15 = Decimal("0.0050625")
MARKUP_15 = Decimal("0.010125")
FIXED_15 = Decimal("0.9375")
SOURCE_7_3 = Decimal("0.0005475")
ESTIMATED_7_3 = Decimal("0.00246375")
MARKUP_7_3 = Decimal("0.0049275")
FIXED_7_3 = Decimal("0.45625")
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def transcribe_and_bill(hub: BillingHub, caller: Caller, audio: bytes, **post: Any):
    """One transcription, delivered once into ingestion and billed."""
    response = hub.transcribe(caller, audio, **post)
    assert response.status_code == 200, response.text
    assert hub.deliver() == [(202, "accepted")]
    hub.bill()
    return response


def assert_unbilled(hub: BillingHub, caller: Caller, status: UsageEventStatus, code: str) -> None:
    [event] = hub.events(caller)
    assert (event.status, event.error_code) == (status, code)
    # 模型解析到了：目录引用照写，管理员看得到是哪一个。
    assert event.model_id == hub.model_row_id(GPT_TRANSCRIBE)
    assert (event.billable_cost, event.wallet_transaction_id) == (None, None)
    assert hub.ledger(caller) == []
    assert hub.balance(caller) == OPENING


# --- 载荷能过摄取 ---


@pytest.mark.parametrize(
    ("reported", "stored"),
    [
        ("15", "15"),
        ("7.3", "7.3"),
        ("1e1", "10"),
        ("14.649999999999999", "14.65"),
        ("0.123456789", "0.12345679"),
        ("0.000000001", "0.00000001"),
        ("86400", "86400"),
    ],
    ids=["integer", "fraction", "exponent", "binary-noise", "nine-places", "tiny", "maximum"],
)
def test_each_reported_number_passes_ingestion_digit_for_digit(
    ai_billing_hub: BillingHub, reported: str, stored: str
) -> None:
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("ingest")
    hub.audio_seconds = reported

    response = hub.transcribe(caller, samples.wav(2.0))
    assert response.status_code == 200, response.text
    [row] = hub.outbox()
    assert json.loads(row.payload_json)["quantity"] == stored
    assert hub.deliver() == [(202, "accepted")]

    [event] = hub.events(caller)
    assert event.quantity == Decimal(stored)
    assert normalize_quantity(event.quantity) == stored
    assert (event.unit, event.provider_code_raw, event.model_code_raw) == (
        "SECOND",
        "openai",
        GPT_TRANSCRIBE,
    )
    assert [getattr(event, name) for name in TOKEN_FIELDS] == [None] * 4


def _without_unit(payload: dict[str, Any]) -> None:
    payload.pop("unit")


def _with_a_token_field(payload: dict[str, Any]) -> None:
    payload["input_tokens"] = 0


@pytest.mark.parametrize(
    "change", [_without_unit, _with_a_token_field], ids=["without-unit", "with-a-token-field"]
)
def test_the_controls_are_rejected_by_ingestion_and_go_dead(
    ai_billing_hub: BillingHub, change: Callable[[dict[str, Any]], None]
) -> None:
    """The generated payload changed in the outbox before delivery: ingestion's 422 (§5)."""
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("control")
    response = hub.transcribe(caller, samples.wav(2.0))
    assert response.status_code == 200, response.text
    [row] = hub.outbox()
    payload = json.loads(row.payload_json)
    change(payload)
    with hub.ai_factory.begin() as session:
        session.execute(
            update(AiUsageOutbox)
            .where(AiUsageOutbox.id == row.id)
            .values(payload_json=json.dumps(payload))
        )

    assert [status for status, _ in hub.deliver()] == [422]

    assert [item.status for item in hub.outbox()] == [AiUsageOutboxStatus.DEAD]
    assert hub.events(caller) == []
    assert hub.balance(caller) == OPENING


# --- 计费 ---


@pytest.mark.parametrize(
    ("seconds", "fixed", "source", "estimated", "amount"),
    [
        ("15", False, SOURCE_15, ESTIMATED_15, MARKUP_15),
        ("7.3", False, SOURCE_7_3, ESTIMATED_7_3, MARKUP_7_3),
        ("15", True, SOURCE_15, ESTIMATED_15, FIXED_15),
        ("7.3", True, SOURCE_7_3, ESTIMATED_7_3, FIXED_7_3),
    ],
    ids=["markup-15", "markup-7.3", "fixed-15", "fixed-7.3"],
)
def test_a_transcription_is_billed_by_the_seconds_in_the_reply(
    ai_billing_hub: BillingHub,
    seconds: str,
    fixed: bool,
    source: Decimal,
    estimated: Decimal,
    amount: Decimal,
) -> None:
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("audio")
    if fixed:
        hub.customer_fixed_rule(caller, {"AUDIO_SECOND": AUDIO_FIXED_RATE})
    hub.audio_seconds = seconds

    response = transcribe_and_bill(
        hub, caller, samples.wav(float(seconds)), conversation_id="conv-voice"
    )

    assert hub.openai_calls == 1
    assert hub.provider_calls == 0
    [event] = hub.events(caller)
    assert event.status is UsageEventStatus.PROCESSED
    assert (event.provider_code_raw, event.model_code_raw, event.quantity, event.unit) == (
        "openai",
        GPT_TRANSCRIBE,
        Decimal(seconds),
        "SECOND",
    )
    assert event.model_id == hub.model_row_id(GPT_TRANSCRIBE)
    # 归属只由密钥决定（INV-8）。
    assert (event.tenant_id, event.project_id, event.integration_credential_id) == (
        caller.tenant_id,
        caller.project_id,
        caller.tenancy.credential_id,
    )
    assert (event.feature, event.conversation_id, event.request_id) == (
        TRANSCRIBE_FEATURE,
        "conv-voice",
        response.headers["X-Acuven-Request-Id"],
    )
    assert (event.provider_source_currency, event.provider_source_cost) == ("USD", source)
    assert event.estimated_provider_cost_myr == estimated
    assert event.billable_cost == amount
    [ledger] = hub.ledger(caller)
    assert (ledger.id, ledger.amount, ledger.reference_id) == (
        event.wallet_transaction_id,
        -amount,
        event.event_id,
    )
    assert hub.balance(caller) == OPENING - amount


def test_a_matching_fixed_rule_without_audio_second_stops_at_pricing_error(
    ai_billing_hub: BillingHub,
) -> None:
    """§2.4「定价规则」: 命中即停，the global MARKUP is not tried; nothing is charged."""
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("token-only")
    hub.customer_fixed_rule(caller, TOKEN_ONLY_FIXED_RATES, unit="1000")

    response = hub.transcribe(caller, samples.wav(15.0))
    assert response.status_code == 200, response.text
    assert hub.deliver() == [(202, "accepted")]
    result = hub.bill()

    assert result.outcomes == {Outcome.PRICING_ERROR: 1}
    assert_unbilled(hub, caller, UsageEventStatus.PRICING_ERROR, "MISSING_RULE_COMPONENT")


def test_without_a_provider_price_the_event_stops_at_pricing_error(
    ai_billing_hub: BillingHub,
) -> None:
    """§5「没录价格」: the caller is served, the event waits for the price, nothing is charged."""
    hub = ai_billing_hub
    hub.add_openai(priced=False)
    caller = hub.caller("unpriced")

    response = hub.transcribe(caller, samples.wav(15.0))
    assert response.status_code == 200, response.text
    assert hub.deliver() == [(202, "accepted")]
    result = hub.bill()

    assert result.outcomes == {Outcome.PRICING_ERROR: 1}
    assert_unbilled(hub, caller, UsageEventStatus.PRICING_ERROR, "NO_PROVIDER_PRICE")


# --- 停用与恢复 ---


def test_a_prepaid_tenant_at_zero_is_refused_before_openai_and_served_after_a_top_up(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("prepaid", opening=MARKUP_15)
    audio = samples.wav(15.0)
    assert hub.tenant(caller).billing_mode is BillingMode.PREPAID

    transcribe_and_bill(hub, caller, audio)
    assert hub.balance(caller) == 0
    assert hub.tenant(caller).billing_status is BillingStatus.SUSPENDED

    calls, rows = hub.openai_calls, len(hub.outbox())
    assert_refused(hub.transcribe(caller, audio), 403, "AI_SERVICE_BLOCKED")
    assert (hub.openai_calls, len(hub.outbox())) == (calls, rows)
    assert hub.deliver() == []

    hub.top_up(caller, "100")
    assert hub.tenant(caller).billing_status is BillingStatus.ACTIVE
    transcribe_and_bill(hub, caller, audio)

    assert hub.openai_calls == calls + 1
    events = hub.events(caller)
    assert [event.status for event in events] == [UsageEventStatus.PROCESSED] * 2
    assert [(row.id, row.amount) for row in hub.ledger(caller)] == [
        (event.wallet_transaction_id, -MARKUP_15) for event in events
    ]
    assert hub.balance(caller) == Decimal("100") - MARKUP_15


def test_a_transcription_then_a_text_call_on_one_project_bill_once_each(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("voice-then-text")
    hub.usage = PLAIN

    voice = hub.transcribe(caller, samples.wav(15.0), conversation_id="conv-both")
    assert voice.status_code == 200, voice.text
    text = hub.post(caller, headers={"X-Acuven-Conversation-Id": "conv-both"})
    assert text.status_code == 200, text.text
    assert (hub.openai_calls, hub.provider_calls) == (1, 1)
    assert hub.deliver() == [(202, "accepted")] * 2
    hub.bill()
    # 再跑一遍投递与计费，不会多出用量或扣款。
    assert hub.deliver() == []
    hub.bill()

    voice_id = voice.headers["X-Acuven-Request-Id"]
    text_id = text.headers["X-Acuven-Request-Id"]
    assert voice_id != text_id
    events = hub.events(caller)
    assert [
        (event.request_id, event.feature, event.provider_code_raw, event.status) for event in events
    ] == [
        (voice_id, TRANSCRIBE_FEATURE, "openai", UsageEventStatus.PROCESSED),
        (text_id, FEATURE, "anthropic", UsageEventStatus.PROCESSED),
    ]
    assert (events[0].quantity, events[0].unit) == (Decimal(15), "SECOND")
    assert events[1].quantity is None
    assert {(event.project_id, event.conversation_id) for event in events} == {
        (caller.project_id, "conv-both")
    }
    assert [(row.id, row.amount, row.reference_id) for row in hub.ledger(caller)] == [
        (events[0].wallet_transaction_id, -MARKUP_15, events[0].event_id),
        (events[1].wallet_transaction_id, -PLAIN_AMOUNT, events[1].event_id),
    ]
    assert hub.balance(caller) == OPENING - MARKUP_15 - PLAIN_AMOUNT


# --- 模型串用 ---


def test_each_address_refuses_the_other_providers_models(ai_billing_hub: BillingHub) -> None:
    hub = ai_billing_hub
    hub.add_openai()
    caller = hub.caller("crossed")
    audio = samples.wav(2.0)

    refused = [
        # 转写地址：Anthropic 的模型、它的别名、OpenAI 的文字模型。
        hub.transcribe(caller, audio, model=HAIKU),
        hub.transcribe(caller, audio, model=HAIKU_ALIAS),
        hub.transcribe(caller, audio, model=OPENAI_TEXT_MODEL),
        # Anthropic 地址：OpenAI 的转写模型与文字模型。
        hub.post(caller, model=GPT_TRANSCRIBE),
        hub.post(caller, model=OPENAI_TEXT_MODEL),
    ]

    for response in refused:
        assert_refused(response, 400, "MODEL_NOT_ALLOWED")
    assert (hub.openai_calls, hub.provider_calls) == (0, 0)
    assert hub.outbox() == []
    assert hub.deliver() == []
    assert hub.events(caller) == []
    assert hub.balance(caller) == OPENING
