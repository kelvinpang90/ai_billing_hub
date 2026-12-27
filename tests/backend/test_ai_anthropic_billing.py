"""From a standard-interface call to the ledger (设计闸门 #911 v7 §7, AIH-TASK-284).

§7 里计费的各行，在 MySQL 上一路跑到账本：标准接口（与旧接口）调用、outbox 投递到摄取、
计价、入账都走真实代码，只有 Anthropic 是模拟（`ai_billing_hub`，定义在 ai_mysql_world.py）。

- **长提示边界** — 合计 100 000 按普通价，100 001 与全部来自缓存读取的 100 001 按长提示价；
- **别名请求的长提示** — 用别名、用带日期的名字请求，合计 100 001，都按长提示价；
  目录里没建长提示代码时事件停在 `MODEL_UNKNOWN`，钱包不动（§5.1）；
- **停用与恢复** — `PREPAID` 余额归零 → 403 `AI_SERVICE_BLOCKED`、没有请求发往供应商 →
  充值 → 同一把密钥 200，照常扣款；
- **旧接口并存** — 同一项目先后用两个接口，恰好两条用量、两笔扣款，`request_id` 各自对应；
- **新项目接入** — 两个项目各用自己的密钥与 `feature` 同时调用，用量各归各的；停用其中一个
  （直接改 `integration_status`，应用没有这个入口）后另一个不受影响；
- **租户越权** — 甲的密钥配乙的客户端编号 401；甲的密钥、头里夹带乙的标识，用量仍归甲。

金额都按手算核对（`charge` 只是把下表写成代码）：USD 价 × 4.5 × 2（全局 MARKUP）。没有
`BILLING_TEST_DATABASE_URL` 时整个文件 skip —— **skip 不算通过**，CI 设了它。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx2
import pytest
from ai_mysql_world import (
    FEATURE,
    FX_RATE,
    HAIKU,
    HAIKU_ALIAS,
    HAIKU_DATED,
    HAIKU_RATES,
    LEGACY_FEATURE,
    LONG_PROMPT,
    LONG_PROMPT_RATES,
    MARKUP,
    BillingHub,
    Caller,
)
from sqlalchemy import update

from app.models.tenancy import BillingMode, BillingStatus, IntegrationStatus, Project
from app.models.usage import UsageEventStatus
from app.services.usage_billing import Outcome

OPENING = Decimal("1000")
_FIELDS = {
    "LLM_INPUT_TOKEN": "input_tokens",
    "LLM_OUTPUT_TOKEN": "output_tokens",
    "LLM_CACHE_WRITE_TOKEN": "cache_creation_input_tokens",
    "LLM_CACHE_READ_TOKEN": "cache_read_input_tokens",
}


def usage(
    *, input_tokens: int = 0, cache_write: int = 0, cache_read: int = 0, output_tokens: int = 40
) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_write,
        "cache_read_input_tokens": cache_read,
    }


def charge(rates: Mapping[str, str], tokens: Mapping[str, int]) -> Decimal:
    source = sum(
        (Decimal(tokens[field]) * Decimal(rates[code]) / 1000 for code, field in _FIELDS.items()),
        Decimal(0),
    )
    return source * FX_RATE * MARKUP


# 合计 100 000：60 × 0.0625 + 40 × 0.0125 + 0.04 × 0.25 = 4.26 USD → 38.34
AT_THRESHOLD = usage(input_tokens=60_000, cache_read=40_000)
# 合计 100 001，按长提示价：60.001 × 0.3125 + 40 × 0.0625 + 0.04 × 1.25 = 21.3003125 USD
OVER_THRESHOLD = usage(input_tokens=60_001, cache_read=40_000)
# 合计 100 001，全部来自缓存读取：100.001 × 0.0625 + 0.04 × 1.25 = 6.3000625 USD
ALL_CACHE_READ = usage(cache_read=100_001)
# 普通的一次调用：1 × 0.0625 + 2 × 0.25 + 0.5 × 0.125 + 3 × 0.0125 = 0.6625 USD → 5.9625
PLAIN = usage(input_tokens=1000, output_tokens=2000, cache_write=500, cache_read=3000)
PLAIN_AMOUNT = Decimal("5.9625")
OVER_THRESHOLD_AMOUNT = Decimal("191.7028125")


def call_and_bill(hub: BillingHub, caller: Caller, **post: object):
    """One standard call, delivered once into ingestion and billed."""
    response = hub.post(caller, **post)  # type: ignore[arg-type]
    assert response.status_code == 200, response.text
    assert hub.deliver() == [(202, "accepted")]
    hub.bill()
    return response


def assert_billed_once(
    hub: BillingHub, caller: Caller, *, reported: str, model: str, amount: Decimal
) -> None:
    [event] = hub.events(caller)
    assert (event.status, event.model_code_raw) == (UsageEventStatus.PROCESSED, reported)
    assert event.model_id == hub.model_row_id(model)
    assert event.billable_cost == amount
    [ledger] = hub.ledger(caller)
    assert (ledger.id, ledger.amount, ledger.reference_id) == (
        event.wallet_transaction_id,
        -amount,
        event.event_id,
    )
    assert hub.balance(caller) == OPENING - amount


def assert_refused(response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert response.headers["x-should-retry"] == "false"


# --- 长提示边界、别名请求的长提示 ---


@pytest.mark.parametrize(
    ("tokens", "reported", "model", "rates", "amount"),
    [
        (AT_THRESHOLD, HAIKU_DATED, HAIKU, HAIKU_RATES, Decimal("38.34")),
        (OVER_THRESHOLD, LONG_PROMPT, LONG_PROMPT, LONG_PROMPT_RATES, OVER_THRESHOLD_AMOUNT),
        (ALL_CACHE_READ, LONG_PROMPT, LONG_PROMPT, LONG_PROMPT_RATES, Decimal("56.7005625")),
    ],
    ids=["total-100000", "total-100001", "cache-read-100001"],
)
def test_the_long_prompt_boundary_is_billed_at_the_matching_price(
    ai_billing_hub: BillingHub,
    tokens: dict[str, int],
    reported: str,
    model: str,
    rates: Mapping[str, str],
    amount: Decimal,
) -> None:
    hub = ai_billing_hub
    hub.add_long_prompt_model()
    caller = hub.caller("boundary")
    hub.usage = tokens
    assert charge(rates, tokens) == amount

    call_and_bill(hub, caller)

    assert hub.forwarded_models() == [HAIKU]
    assert_billed_once(hub, caller, reported=reported, model=model, amount=amount)


@pytest.mark.parametrize("requested", [HAIKU_ALIAS, HAIKU_DATED], ids=["alias", "dated"])
def test_an_alias_or_a_dated_name_with_a_long_prompt_is_billed_at_the_long_price(
    ai_billing_hub: BillingHub, requested: str
) -> None:
    hub = ai_billing_hub
    hub.add_long_prompt_model()
    caller = hub.caller("alias")
    hub.usage = OVER_THRESHOLD

    call_and_bill(hub, caller, model=requested)

    assert hub.forwarded_models() == [HAIKU]
    assert_billed_once(
        hub, caller, reported=LONG_PROMPT, model=LONG_PROMPT, amount=OVER_THRESHOLD_AMOUNT
    )


def test_without_the_long_prompt_model_the_event_stops_at_model_unknown(
    ai_billing_hub: BillingHub,
) -> None:
    """§5.1「长提示的模型或价格没建」: the caller is served, nothing is charged."""
    hub = ai_billing_hub
    caller = hub.caller("unknown")
    hub.usage = OVER_THRESHOLD

    response = hub.post(caller)
    assert response.status_code == 200, response.text
    assert hub.deliver() == [(202, "accepted")]
    result = hub.bill()

    assert result.outcomes == {Outcome.MODEL_UNKNOWN: 1}
    [event] = hub.events(caller)
    assert (event.status, event.model_code_raw, event.model_id) == (
        UsageEventStatus.MODEL_UNKNOWN,
        LONG_PROMPT,
        None,
    )
    assert (event.billable_cost, event.wallet_transaction_id) == (None, None)
    assert hub.ledger(caller) == []
    assert hub.balance(caller) == OPENING


# --- 停用与恢复 ---


def test_a_prepaid_tenant_at_zero_is_blocked_and_served_again_after_a_top_up(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    caller = hub.caller("prepaid", opening=PLAIN_AMOUNT)
    hub.usage = PLAIN
    assert charge(HAIKU_RATES, PLAIN) == PLAIN_AMOUNT
    assert hub.tenant(caller).billing_mode is BillingMode.PREPAID

    call_and_bill(hub, caller)
    assert hub.balance(caller) == 0
    assert hub.tenant(caller).billing_status is BillingStatus.SUSPENDED

    calls, rows = hub.provider_calls, len(hub.outbox())
    assert_refused(hub.post(caller), 403, "AI_SERVICE_BLOCKED")
    assert (hub.provider_calls, len(hub.outbox())) == (calls, rows)
    assert hub.deliver() == []

    hub.top_up(caller, "100")
    assert hub.tenant(caller).billing_status is BillingStatus.ACTIVE
    call_and_bill(hub, caller)

    assert hub.provider_calls == calls + 1
    events = hub.events(caller)
    assert [event.status for event in events] == [UsageEventStatus.PROCESSED] * 2
    assert [(row.id, row.amount) for row in hub.ledger(caller)] == [
        (event.wallet_transaction_id, -PLAIN_AMOUNT) for event in events
    ]
    assert hub.balance(caller) == Decimal("100") - PLAIN_AMOUNT


# --- 旧接口并存 ---


def test_the_old_and_the_new_interface_on_one_project_bill_once_each(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    caller = hub.caller("both")
    hub.usage = PLAIN

    legacy = hub.post_legacy(caller)
    assert legacy.status_code == 200, legacy.text
    standard = hub.post(caller)
    assert standard.status_code == 200, standard.text
    assert hub.provider_calls == 2
    assert hub.deliver() == [(202, "accepted")] * 2
    hub.bill()
    # 再跑一遍投递与计费，不会多出用量或扣款。
    assert hub.deliver() == []
    hub.bill()

    legacy_id = legacy.json()["request_id"]
    standard_id = standard.headers["X-Acuven-Request-Id"]
    assert legacy_id != standard_id
    events = hub.events(caller)
    assert [(event.request_id, event.feature, event.status) for event in events] == [
        (legacy_id, LEGACY_FEATURE, UsageEventStatus.PROCESSED),
        (standard_id, FEATURE, UsageEventStatus.PROCESSED),
    ]
    assert {event.project_id for event in events} == {caller.project_id}
    assert [(row.id, row.amount, row.reference_id) for row in hub.ledger(caller)] == [
        (event.wallet_transaction_id, -PLAIN_AMOUNT, event.event_id) for event in events
    ]
    assert hub.balance(caller) == OPENING - 2 * PLAIN_AMOUNT


# --- 新项目接入 ---


def test_two_projects_at_once_bill_apart_and_disabling_one_leaves_the_other(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    first, second = hub.caller("first"), hub.caller("second")
    features = {first: "booking.reply", second: FEATURE}
    hub.usage = PLAIN
    # 两个请求都到了供应商才一起应答：确实是同时在途。
    together = threading.Barrier(2, timeout=10)

    def meet(request: httpx2.Request) -> httpx2.Response:
        together.wait()
        return hub.reply(request)

    hub.respond = meet
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(lambda caller: hub.post(caller, feature=features[caller]), [first, second])
        )
    hub.respond = hub.reply
    assert [response.status_code for response in responses] == [200, 200]
    assert hub.deliver() == [(202, "accepted")] * 2
    hub.bill()

    for caller in (first, second):
        [event] = hub.events(caller)
        assert (event.project_id, event.feature, event.status) == (
            caller.project_id,
            features[caller],
            UsageEventStatus.PROCESSED,
        )
        assert event.integration_credential_id == caller.tenancy.credential_id
        assert [row.amount for row in hub.ledger(caller)] == [-PLAIN_AMOUNT]
        assert hub.balance(caller) == OPENING - PLAIN_AMOUNT

    with hub.billing.factory.begin() as session:
        session.execute(
            update(Project)
            .where(Project.id == first.project_id)
            .values(integration_status=IntegrationStatus.DISABLED)
        )
    calls = hub.provider_calls
    assert_refused(hub.post(first, feature=features[first]), 403, "AI_SERVICE_BLOCKED")
    assert hub.provider_calls == calls
    served = hub.post(second, feature=features[second])
    assert served.status_code == 200, served.text
    assert hub.provider_calls == calls + 1
    assert hub.deliver() == [(202, "accepted")]
    hub.bill()

    assert len(hub.events(first)) == 1
    assert hub.balance(first) == OPENING - PLAIN_AMOUNT
    assert [event.status for event in hub.events(second)] == [UsageEventStatus.PROCESSED] * 2
    assert [row.amount for row in hub.ledger(second)] == [-PLAIN_AMOUNT] * 2
    assert hub.balance(second) == OPENING - 2 * PLAIN_AMOUNT


# --- 租户越权 ---


def test_a_key_with_another_tenants_client_id_is_401(ai_billing_hub: BillingHub) -> None:
    hub = ai_billing_hub
    first, second = hub.caller("first"), hub.caller("second")

    response = hub.post(first, headers={"X-Acuven-Client-Id": second.key[0]})

    assert_refused(response, 401, "AI_AUTH_FAILED")
    assert hub.provider_calls == 0
    assert hub.outbox() == []
    assert hub.deliver() == []
    for caller in (first, second):
        assert hub.events(caller) == []
        assert hub.balance(caller) == OPENING


def test_another_tenants_identifiers_in_the_headers_leave_the_usage_with_the_key(
    ai_billing_hub: BillingHub,
) -> None:
    hub = ai_billing_hub
    first, second = hub.caller("first"), hub.caller("second")
    hub.usage = PLAIN

    call_and_bill(
        hub,
        first,
        headers={
            "X-Acuven-Tenant-Id": second.tenant_public_id,
            "X-Acuven-Project-Id": second.project_public_id,
        },
    )

    [event] = hub.events(first)
    assert (event.tenant_id, event.project_id, event.status) == (
        first.tenant_id,
        first.project_id,
        UsageEventStatus.PROCESSED,
    )
    assert event.integration_credential_id == first.tenancy.credential_id
    assert [row.amount for row in hub.ledger(first)] == [-PLAIN_AMOUNT]
    assert hub.events(second) == []
    assert hub.ledger(second) == []
    assert hub.balance(second) == OPENING
