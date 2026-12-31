"""The subscription scan: renew, fall past due, end, publish the allowance (#952 v9, AIH-TASK-316).

设计 §7 在这里覆盖的行（MySQL 并发的几行由 AIH-TASK-317 交付）：

- **续期余额不足**：到收费时刻余额差 0.5，连续扫描 5 轮：不扣费，恰好一条「钱不够」事件；
- **不足后补足**：账期结束前充值，接着旧账期续，两个 shortfall 列清空；
- **转欠费**：余额一直不足到账期结束：`PAST_DUE`、通知一条、无额度、状态版本 +1；
- **停用时不收**、**非预付不收费**：账户停用、项目停用、内部计量各一例：不扣费，到期转 `PAST_DUE`；
- **欠费恢复**：充值后回到 `ACTIVE`，恰好收一次，起点为恢复时刻；
- **欠费 30 天**：差 1 秒不变；满 30 天且余额已足够时 `ENDED`、不扣费；
- **扫描停机跨期**：恢复时钱够直接续、没有欠费通知；钱不够 `PAST_DUE`；已整期过去从此刻起算、
  只收一期；
- **停用期间用完额度**：不扣费，扫描公布「无额度」、一条「额度已用完」；
- **取消与撤回**：收费前取消到期 `ENDED`；取消后撤回照常续；下一期已收费后取消，下一期结束才
  `ENDED`；
- **改条款**：从下一期、再下一期、恢复那一期生效；
- **提前用下一期**：本期用完、余额恰好等于月费：收费后余额 0、公布值不变、照常放行；
- **取消到期后拦截**：`ENDED`、额度为假、历史行与版本各 +1，项目被拦，一条「已结束」事件；
- **月费为 0、有欠款时续期与恢复**；**月费大于 0、有欠款**按余额不足处理；
- 以及 §4「扫描的步骤」：候选次序、读完候选之后别的扫描先续了、一份失败不影响其他（只记编号与
  异常类型），以及 MySQL 上 `SKIP LOCKED` 跳过别处锁着的那份。

通知只断言写出的 `tenant.subscription_changed` 事件（通知的派生归 S8）。SQLite 与真 MySQL 各一遍
（`allowance_world`）；没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip —— **skip 不是 pass**，
CI 设了它。时间一律由世界的冻结时钟注入，没有 sleep。金额都是二进制精确的小数
（见 test_usage_billing）。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from decimal import Decimal

import pytest
from sqlalchemy import select
from subscription_world import ALLOWANCE, DAY, FEE, AllowanceWorld
from test_usage_billing import T0

from app.models.auth import AuditAction
from app.models.notifications import NotificationType
from app.models.subscriptions import ProjectSubscription, SubscriptionStatus
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    BillingStatus,
    EffectiveStatus,
    IntegrationStatus,
    ReasonCode,
)
from app.repositories import subscriptions as subscription_repository
from app.services import subscription_sweep
from app.services.subscription_rules import ScanAction, add_months
from app.services.subscription_sweep import scan_subscription

SECOND = dt.timedelta(seconds=1)
MINUTE = dt.timedelta(minutes=1)
HOUR = dt.timedelta(hours=1)
ZERO = Decimal(0)
# 开通在 T0：吉隆坡时间 9 月 29 日 16:30。第 1 期到 10 月 29 日，
# 第 2 期到 11 月 29 日（UTC 08:30）。
ENDS = dt.datetime(2026, 10, 29, 8, 30, 0)
NEXT_CHARGE = ENDS - DAY
ENDS2 = dt.datetime(2026, 11, 29, 8, 30, 0)
ENDS3 = dt.datetime(2026, 12, 29, 8, 30, 0)

ACTIVE = SubscriptionStatus.ACTIVE
PAST_DUE = SubscriptionStatus.PAST_DUE
ENDED = SubscriptionStatus.ENDED
PAYMENT_DUE = NotificationType.SUBSCRIPTION_PAYMENT_DUE.value
PAST_DUE_NOTICE = NotificationType.SUBSCRIPTION_PAST_DUE.value
ENDED_NOTICE = NotificationType.SUBSCRIPTION_ENDED.value
EXHAUSTED = NotificationType.ALLOWANCE_EXHAUSTED.value
RESTORED = NotificationType.ALLOWANCE_RESTORED.value

type Notice = tuple[str | None, bool | None, int | None]


def _opened(world: AllowanceWorld, *funds: str, fee: str | Decimal = FEE, debt: str | None = None):
    """A tenant funded with `funds` (default 100), maybe in debt, with a subscription opened at T0.

    Returns the tenant and the subscription's public_id.
    """
    tenant = world.tenant()
    for amount in funds or ("100",):
        world.fund(tenant, amount)
    if debt is not None:
        world.debit(tenant, debt)
    world.clock.now = T0
    opened = world.open(tenant, fee=fee)
    return tenant, opened.subscription.subscription_id


def _subscription(world: AllowanceWorld, tenant) -> ProjectSubscription:
    [row] = world.subscriptions_of(tenant)
    return row


def _notices(world: AllowanceWorld, tenant) -> list[Notice]:
    """`(notice, allowance_available, status_version)` of every subscription event, oldest first."""
    return [
        (payload["notice"], payload["allowance_available"], payload["status_version"])
        for payload in world.subscription_events(tenant)
    ]


def _version(world: AllowanceWorld, tenant) -> int:
    return int(world.tenant_row(tenant).status_version)


def _last_audit(world: AllowanceWorld):
    return world.subscription_audits()[-1]


def _state(audit_state: str | None) -> dict[str, object]:
    return json.loads(audit_state or "{}")


# --- 续期 ------------------------------------------------------------------------------


def test_renews_at_the_charge_moment_and_only_once(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    version = _version(world, tenant)

    early = world.sweep(NEXT_CHARGE - SECOND)
    assert (early.candidates, early.actions, early.failed) == (1, {ScanAction.UNCHANGED: 1}, 0)
    assert len(world.periods_of(sid)) == 1

    result = world.sweep(NEXT_CHARGE)

    assert result.actions == {ScanAction.CHARGE: 1}
    first, second = world.periods_of(sid)
    assert (second.sequence, second.starts_at, second.ends_at, second.usable_from) == (
        2,
        ENDS,
        ENDS2,
        NEXT_CHARGE,
    )
    assert (second.fee, second.allowance_granted, second.allowance_used) == (FEE, ALLOWANCE, ZERO)
    row = _subscription(world, tenant)
    assert (row.status, row.anchor_at, row.anchor_index, row.last_sequence) == (ACTIVE, T0, 1, 2)
    assert (row.current_ends_at, row.next_charge_at) == (ENDS2, ENDS2 - DAY)
    assert (row.shortfall_sequence, row.shortfall_at, row.allowance_available) == (None, None, True)
    fees = world.fee_rows(tenant)
    assert [fee.amount for fee in fees] == [-FEE, -FEE]
    assert (fees[1].reference_id, fees[1].created_by) == (second.public_id, None)
    assert world.balance(tenant) == Decimal(40)
    # 公布值本来就是真：不推进版本、不写历史行，也没有新的事件。
    assert _version(world, tenant) == version
    assert len(world.allowance_changes(tenant)) == 1
    assert len(_notices(world, tenant)) == 1

    # 再扫一轮（另一个扫描、或 Redis 清空后重投）：没有第二次效果。
    again = world.sweep(NEXT_CHARGE + MINUTE)
    assert again.actions == {ScanAction.UNCHANGED: 1}
    assert len(world.periods_of(sid)) == 2
    assert len(world.fee_rows(tenant)) == 2
    assert world.verify(tenant) == []
    assert first.sequence == 1


def test_a_scan_that_read_its_candidates_before_another_renewed_sees_the_new_period(
    allowance_world,
) -> None:
    """§7「扫描与续期并发」的顺序版：A 读了候选，B 续期并提交、余额归零，A 再处理同一份。"""
    world = allowance_world
    tenant, sid = _opened(world, "60")
    with world.factory() as session:
        candidates = subscription_repository.sweep_candidates(session, NEXT_CHARGE)
        session.rollback()

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.CHARGE: 1}
    assert world.balance(tenant) == ZERO
    changes = world.allowance_changes(tenant)

    world.clock.now = NEXT_CHARGE
    [(subscription_id, public_id)] = candidates
    assert public_id == sid
    assert scan_subscription(world.factory, subscription_id, clock=world.clock) is (
        ScanAction.UNCHANGED
    )

    assert len(world.periods_of(sid)) == 2
    assert len(world.fee_rows(tenant)) == 2
    assert world.allowance_changes(tenant) == changes
    assert _subscription(world, tenant).allowance_available is True
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)


# --- 余额不足、补足、转欠费 -----------------------------------------------------------


def test_a_short_balance_writes_one_payment_due_over_five_rounds(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    version = _version(world, tenant)

    actions = [world.sweep(NEXT_CHARGE + MINUTE * i).actions for i in range(5)]

    assert actions == [{ScanAction.RECORD_SHORTFALL: 1}] + [{ScanAction.UNCHANGED: 1}] * 4
    assert len(world.periods_of(sid)) == 1
    assert len(world.fee_rows(tenant)) == 1
    assert world.balance(tenant) == Decimal("29.5")
    row = _subscription(world, tenant)
    assert (row.status, row.shortfall_sequence, row.shortfall_at) == (ACTIVE, 2, NEXT_CHARGE)
    assert row.allowance_available is True
    # 恰好一条，与 shortfall 两列同一事务；不改公布值，两个键为 None。
    assert _notices(world, tenant)[1:] == [(PAYMENT_DUE, None, None)]
    assert Decimal(world.subscription_events(tenant)[-1]["balance"]) == Decimal("29.5")
    assert _version(world, tenant) == version


def test_topping_up_before_the_period_ends_renews_from_the_old_period(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    world.sweep(NEXT_CHARGE)
    world.fund(tenant, "0.5")

    result = world.sweep(NEXT_CHARGE + HOUR)

    assert result.actions == {ScanAction.CHARGE: 1}
    _, second = world.periods_of(sid)
    assert (second.sequence, second.starts_at, second.ends_at, second.usable_from) == (
        2,
        ENDS,
        ENDS2,
        NEXT_CHARGE + HOUR,
    )
    row = _subscription(world, tenant)
    assert (row.status, row.shortfall_sequence, row.shortfall_at) == (ACTIVE, None, None)
    assert world.balance(tenant) == ZERO
    assert _notices(world, tenant)[1:] == [(PAYMENT_DUE, None, None)]
    # 余额 0，但这个项目有额度：照常放行。
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)


def test_a_balance_short_until_the_period_ends_falls_past_due(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    world.sweep(NEXT_CHARGE)
    version = _version(world, tenant)

    result = world.sweep(ENDS)

    assert result.actions == {ScanAction.PAST_DUE: 1}
    row = _subscription(world, tenant)
    assert (row.status, row.past_due_at, row.allowance_available) == (PAST_DUE, ENDS, False)
    # shortfall 两列保留，恢复时才清空；`next_charge_at` 不动。
    assert (row.shortfall_sequence, row.shortfall_at) == (2, NEXT_CHARGE)
    assert row.next_charge_at == NEXT_CHARGE
    assert len(world.periods_of(sid)) == 1
    assert len(world.fee_rows(tenant)) == 1
    assert _version(world, tenant) == version + 1
    assert world.allowance_changes(tenant)[-1] == (version + 1, False)
    # 欠费那一条就是公布值变化的那一行；没有「额度已用完」。
    assert _notices(world, tenant)[1:] == [
        (PAYMENT_DUE, None, None),
        (PAST_DUE_NOTICE, False, version + 1),
    ]
    audits = world.subscription_audits()
    status_audit = next(a for a in audits if a.action is AuditAction.SUBSCRIPTION_STATUS_CHANGED)
    assert (status_audit.entity_id, status_audit.actor_user_id) == (sid, None)
    assert (status_audit.actor_role, status_audit.reason) == ("SYSTEM", None)
    assert _state(status_audit.before_state) == {"status": "ACTIVE", "past_due_at": None}
    assert _state(status_audit.after_state) == {
        "status": "PAST_DUE",
        "past_due_at": ENDS.isoformat(),
    }
    assert audits[-1].action is AuditAction.SUBSCRIPTION_ALLOWANCE_CHANGED
    # 钱包仍为正：照常从钱包扣。
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)

    # 再扫一轮：钱仍不够，什么都不写。
    assert world.sweep(ENDS + MINUTE).actions == {ScanAction.UNCHANGED: 1}
    assert len(_notices(world, tenant)) == 3


# --- 停用、非预付 -----------------------------------------------------------------------


@pytest.mark.parametrize("what", ["account", "project", "internal_metering"])
def test_nothing_is_charged_while_not_enabled_and_it_falls_past_due(allowance_world, what) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    if what == "account":
        world.set_account_status(tenant, AccountStatus.DISABLED)
    elif what == "project":
        world.set_project_status(tenant, IntegrationStatus.DISABLED)
    else:
        # 直接写库造出内部计量客户的订阅（§7「非预付不收费」）。
        world.set_billing_mode(tenant, BillingMode.INTERNAL_METERED_ONLY)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.UNCHANGED: 1}
    row = _subscription(world, tenant)
    # 不收费，也不当作钱不够：不写 shortfall、没有「钱不够」。
    assert (row.status, row.shortfall_sequence, row.allowance_available) == (ACTIVE, None, True)
    assert len(_notices(world, tenant)) == 1

    assert world.sweep(ENDS).actions == {ScanAction.PAST_DUE: 1}
    row = _subscription(world, tenant)
    assert (row.status, row.past_due_at, row.allowance_available) == (PAST_DUE, ENDS, False)
    assert len(world.periods_of(sid)) == 1
    assert len(world.fee_rows(tenant)) == 1
    assert world.balance(tenant) == Decimal(70)
    assert [notice for notice, _, _ in _notices(world, tenant)[1:]] == [PAST_DUE_NOTICE]


def test_an_allowance_used_up_while_disabled_is_published_once(allowance_world) -> None:
    """§7「停用期间用完额度」：不扣费；扫描公布「无额度」、一条「额度已用完」。"""
    world = allowance_world
    tenant, sid = _opened(world)
    [first] = world.periods_of(sid)
    world.use_up(first.id, NEXT_CHARGE - HOUR)
    world.set_account_status(tenant, AccountStatus.DISABLED)
    version = _version(world, tenant)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.UNCHANGED: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.allowance_available, row.shortfall_sequence) == (ACTIVE, False, None)
    assert len(world.fee_rows(tenant)) == 1
    assert _version(world, tenant) == version + 1
    assert world.allowance_changes(tenant)[-1] == (version + 1, False)
    assert _notices(world, tenant)[1:] == [(EXHAUSTED, False, version + 1)]

    assert world.sweep(NEXT_CHARGE + MINUTE).actions == {ScanAction.UNCHANGED: 1}
    assert len(_notices(world, tenant)) == 2
    assert _version(world, tenant) == version + 1


# --- 欠费恢复与 30 天 --------------------------------------------------------------------


def test_topping_up_while_past_due_recovers_from_now_and_charges_once(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    world.sweep(NEXT_CHARGE)
    world.sweep(ENDS)
    world.fund(tenant, "0.5")
    recovered_at = ENDS + DAY

    result = world.sweep(recovered_at)

    assert result.actions == {ScanAction.RECOVER: 1}
    row = _subscription(world, tenant)
    assert (row.status, row.past_due_at, row.allowance_available) == (ACTIVE, None, True)
    assert (row.shortfall_sequence, row.shortfall_at) == (None, None)
    # 起点重置为恢复时刻。
    assert (row.anchor_at, row.anchor_index, row.last_sequence) == (recovered_at, 0, 2)
    _, second = world.periods_of(sid)
    renewed_ends = add_months(recovered_at, 1)
    assert (second.starts_at, second.ends_at, second.usable_from) == (
        recovered_at,
        renewed_ends,
        recovered_at,
    )
    assert (row.current_ends_at, row.next_charge_at) == (renewed_ends, renewed_ends - DAY)
    assert [fee.amount for fee in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert world.balance(tenant) == ZERO
    # 公布「有额度」时余额仍为正，AI 本来就在用：不发「已恢复」。
    assert _notices(world, tenant)[-1] == (None, True, world.allowance_changes(tenant)[-1][0])
    status_audit = [
        a
        for a in world.subscription_audits()
        if a.action is AuditAction.SUBSCRIPTION_STATUS_CHANGED
    ][-1]
    assert _state(status_audit.before_state) == {
        "status": "PAST_DUE",
        "past_due_at": ENDS.isoformat(),
    }
    assert _state(status_audit.after_state) == {"status": "ACTIVE", "past_due_at": None}
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)

    assert world.sweep(recovered_at + MINUTE).actions == {ScanAction.UNCHANGED: 1}
    assert len(world.fee_rows(tenant)) == 2
    assert world.verify(tenant) == []


def test_thirty_days_past_due_ends_without_charging(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    world.sweep(NEXT_CHARGE)
    world.sweep(ENDS)
    version = _version(world, tenant)
    notices = _notices(world, tenant)

    # 差 1 秒：不变。
    assert world.sweep(ENDS + DAY * 30 - SECOND).actions == {ScanAction.UNCHANGED: 1}
    assert _subscription(world, tenant).status is PAST_DUE

    # 满 30 天，此时余额已足够：也只结束，不扣费。
    world.fund(tenant, "0.5")
    assert world.sweep(ENDS + DAY * 30).actions == {ScanAction.END: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.ended_at, row.next_charge_at) == (ENDED, ENDS + DAY * 30, None)
    assert row.allowance_available is False
    assert len(world.periods_of(sid)) == 1
    assert len(world.fee_rows(tenant)) == 1
    # 欠费的订阅本来就没有额度：不推进版本，通知另写一行，两个公布值键为 None。
    assert _version(world, tenant) == version
    assert _notices(world, tenant) == [*notices, (ENDED_NOTICE, None, None)]
    status_audit = _last_audit(world)
    assert status_audit.action is AuditAction.SUBSCRIPTION_STATUS_CHANGED
    assert _state(status_audit.after_state) == {
        "status": "ENDED",
        "ended_at": (ENDS + DAY * 30).isoformat(),
        "next_charge_at": None,
    }

    # 已结束的不再是候选。
    assert world.sweep(ENDS + DAY * 31).candidates == 0


# --- 扫描停机跨期 -------------------------------------------------------------------------


def test_a_stopped_scan_that_resumes_with_money_renews_without_past_due(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    resumed = ENDS + HOUR
    world.clock.now = resumed
    # 停机期间公布值保持不变：在用的客户没有被误停。
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)

    assert world.sweep(resumed).actions == {ScanAction.CHARGE: 1}

    _, second = world.periods_of(sid)
    assert (second.starts_at, second.ends_at, second.usable_from) == (ENDS, ENDS2, ENDS)
    row = _subscription(world, tenant)
    assert (row.status, row.anchor_at, row.anchor_index, row.past_due_at) == (ACTIVE, T0, 1, None)
    assert len(world.fee_rows(tenant)) == 2
    # 不经过 PAST_DUE，没有欠费或「钱不够」通知。
    assert len(_notices(world, tenant)) == 1
    assert world.subscription_audits()[-1].action is not AuditAction.SUBSCRIPTION_STATUS_CHANGED


def test_a_stopped_scan_that_resumes_without_money_falls_past_due(allowance_world) -> None:
    world = allowance_world
    tenant, _ = _opened(world, "30")
    version = _version(world, tenant)
    resumed = ENDS + HOUR
    # 扫描停了、账期已过、钱包为 0：已公布的「有额度」照常放行。
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)

    assert world.sweep(resumed).actions == {ScanAction.PAST_DUE: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.past_due_at, row.shortfall_sequence) == (PAST_DUE, resumed, None)
    assert _notices(world, tenant)[1:] == [(PAST_DUE_NOTICE, False, version + 1)]
    assert world.effective(tenant) == (
        EffectiveStatus.BLOCK_AI,
        ReasonCode.BALANCE_NOT_POSITIVE,
    )


def test_a_stopped_scan_past_a_whole_period_charges_one_period_from_now(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    resumed = ENDS2 + HOUR

    assert world.sweep(resumed).actions == {ScanAction.CHARGE: 1}

    periods = world.periods_of(sid)
    assert [period.sequence for period in periods] == [1, 2]
    second = periods[1]
    assert (second.starts_at, second.ends_at, second.usable_from) == (
        resumed,
        add_months(resumed, 1),
        resumed,
    )
    row = _subscription(world, tenant)
    assert (row.anchor_at, row.anchor_index, row.last_sequence) == (resumed, 0, 2)
    assert len(world.fee_rows(tenant)) == 2
    assert len(_notices(world, tenant)) == 1


# --- 取消与撤回 ---------------------------------------------------------------------------


def test_a_cancelled_subscription_ends_at_period_end_without_charging(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    world.clock.now = T0 + DAY
    world.cancel(tenant)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.UNCHANGED: 1}
    assert len(world.fee_rows(tenant)) == 1
    version = _version(world, tenant)

    assert world.sweep(ENDS).actions == {ScanAction.END: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.ended_at, row.next_charge_at) == (ENDED, ENDS, None)
    assert (row.allowance_available, row.cancel_at_period_end) == (False, True)
    assert len(world.periods_of(sid)) == 1
    assert _version(world, tenant) == version + 1
    assert world.allowance_changes(tenant)[-1] == (version + 1, False)
    # 因取消失去额度：只有「已结束」，没有「额度已用完」。
    assert _notices(world, tenant)[1:] == [(ENDED_NOTICE, False, version + 1)]

    # 重复扫描：已结束的不再是候选，什么都不写。
    assert world.sweep(ENDS + MINUTE).candidates == 0
    assert len(_notices(world, tenant)) == 2


def test_a_withdrawn_cancel_renews_as_usual(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    world.clock.now = T0 + DAY
    world.cancel(tenant)
    world.withdraw(tenant)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.CHARGE: 1}
    assert len(world.periods_of(sid)) == 2
    assert world.sweep(ENDS).actions == {ScanAction.UNCHANGED: 1}
    assert _subscription(world, tenant).status is ACTIVE


def test_a_cancel_after_the_next_period_was_charged_ends_after_that_period(
    allowance_world,
) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    world.sweep(NEXT_CHARGE)
    world.clock.now = NEXT_CHARGE + HOUR
    world.cancel(tenant)

    assert world.sweep(ENDS).actions == {ScanAction.UNCHANGED: 1}
    row = _subscription(world, tenant)
    assert (row.status, row.allowance_available) == (ACTIVE, True)
    assert world.sweep(ENDS2 - DAY).actions == {ScanAction.UNCHANGED: 1}
    assert len(world.fee_rows(tenant)) == 2

    assert world.sweep(ENDS2).actions == {ScanAction.END: 1}
    row = _subscription(world, tenant)
    assert (row.status, row.ended_at) == (ENDED, ENDS2)
    assert len(world.periods_of(sid)) == 2


def test_a_cancelled_subscription_with_allowance_left_blocks_once_it_ends(allowance_world) -> None:
    """§7「取消到期后拦截」：有剩余额度、钱包 ≤ 0，取消的订阅到期。"""
    world = allowance_world
    tenant, _ = _opened(world, "30")
    world.clock.now = T0 + DAY
    world.cancel(tenant)
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    version = _version(world, tenant)
    changes = len(world.allowance_changes(tenant))

    assert world.sweep(ENDS).actions == {ScanAction.END: 1}

    assert _subscription(world, tenant).allowance_available is False
    assert _version(world, tenant) == version + 1
    assert len(world.allowance_changes(tenant)) == changes + 1
    assert world.effective(tenant) == (
        EffectiveStatus.BLOCK_AI,
        ReasonCode.BALANCE_NOT_POSITIVE,
    )
    [*_, ended] = world.subscription_events(tenant)
    assert (ended["notice"], Decimal(ended["balance"])) == (ENDED_NOTICE, ZERO)
    assert [notice for notice, _, _ in _notices(world, tenant)].count(ENDED_NOTICE) == 1


# --- 改条款 -------------------------------------------------------------------------------


def test_new_terms_apply_from_the_next_charge(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    world.clock.now = T0 + DAY
    world.terms(tenant, fee="20", allowance="5")

    world.sweep(NEXT_CHARGE)

    _, second = world.periods_of(sid)
    assert (second.fee, second.allowance_granted) == (Decimal(20), Decimal(5))
    assert [fee.amount for fee in world.fee_rows(tenant)] == [-FEE, Decimal(-20)]


def test_new_terms_after_the_next_period_was_charged_apply_one_period_later(
    allowance_world,
) -> None:
    world = allowance_world
    tenant, sid = _opened(world)
    world.sweep(NEXT_CHARGE)
    world.clock.now = NEXT_CHARGE + HOUR
    world.terms(tenant, fee="20")

    world.sweep(ENDS2 - DAY)

    _, second, third = world.periods_of(sid)
    assert (second.fee, third.fee) == (FEE, Decimal(20))
    assert (third.starts_at, third.ends_at) == (ENDS2, ENDS3)
    assert [fee.amount for fee in world.fee_rows(tenant)] == [-FEE, -FEE, Decimal(-20)]


def test_new_terms_while_past_due_apply_to_the_recovered_period(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "30", "29.5")
    world.sweep(NEXT_CHARGE)
    world.sweep(ENDS)
    world.clock.now = ENDS + HOUR
    # 余额 29.5 付不起 30，付得起 20。
    world.terms(tenant, fee="20")

    assert world.sweep(ENDS + DAY).actions == {ScanAction.RECOVER: 1}

    _, second = world.periods_of(sid)
    assert second.fee == Decimal(20)
    assert world.balance(tenant) == Decimal("9.5")


# --- 提前用下一期 -------------------------------------------------------------------------


def test_a_used_up_period_with_the_fee_exactly_in_the_wallet_keeps_ai_on(allowance_world) -> None:
    """§7「提前用下一期」：本期已用完、余额恰好等于月费，到收费时刻。"""
    world = allowance_world
    tenant, sid = _opened(world, "60")
    [first] = world.periods_of(sid)
    world.use_up(first.id, NEXT_CHARGE - MINUTE)
    changes = world.allowance_changes(tenant)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.CHARGE: 1}

    assert world.balance(tenant) == ZERO
    tenant_row = world.tenant_row(tenant)
    assert tenant_row.billing_status is BillingStatus.SUSPENDED
    # 下一期从收费时刻起可用，公布值一直为真：历史表没有新行，停机版本之前的最后一行是「有额度」。
    assert world.allowance_changes(tenant) == changes
    assert changes[-1][1] is True and changes[-1][0] < tenant_row.status_version
    assert len(_notices(world, tenant)) == 1
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)


# --- 月费为 0、有欠款 -----------------------------------------------------------------------


def test_a_zero_fee_with_a_debt_renews_and_keeps_other_projects_blocked(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "0.5", fee="0", debt="1")
    crm = world.project(tenant.public_id, "CRM")
    assert world.balance(tenant) == Decimal("-0.5")
    notices = _notices(world, tenant)

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.CHARGE: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.last_sequence, row.shortfall_sequence) == (ACTIVE, 2, None)
    second = world.periods_of(sid)[1]
    assert second.fee == ZERO
    assert world.fee_rows(tenant) == []
    assert world.balance(tenant) == Decimal("-0.5")
    assert _notices(world, tenant) == notices
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    assert world.effective(crm) == (EffectiveStatus.BLOCK_AI, ReasonCode.BALANCE_NOT_POSITIVE)


def test_a_zero_fee_with_a_debt_recovers_once_re_enabled(allowance_world) -> None:
    world = allowance_world
    tenant, sid = _opened(world, "0.5", fee="0", debt="1")
    world.set_project_status(tenant, IntegrationStatus.DISABLED)
    assert world.sweep(ENDS).actions == {ScanAction.PAST_DUE: 1}
    world.set_project_status(tenant, IntegrationStatus.ENABLED)
    assert world.effective(tenant) == (
        EffectiveStatus.BLOCK_AI,
        ReasonCode.BALANCE_NOT_POSITIVE,
    )

    assert world.sweep(ENDS + HOUR).actions == {ScanAction.RECOVER: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.allowance_available, row.past_due_at) == (ACTIVE, True, None)
    assert len(world.periods_of(sid)) == 2
    assert world.fee_rows(tenant) == []
    assert world.balance(tenant) == Decimal("-0.5")
    # 锁内 SUSPENDED：AI 刚从停用恢复。
    version = world.allowance_changes(tenant)[-1][0]
    assert _notices(world, tenant)[-1] == (RESTORED, True, version)
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)


def test_a_positive_fee_with_a_debt_is_a_short_balance(allowance_world) -> None:
    """§7「月费大于 0、有欠款」：钱包 −0.50、月费 0.01，不续、不扣费，按余额不足处理。"""
    world = allowance_world
    tenant, sid = _opened(world, "0.5", fee="0", debt="1")
    world.clock.now = T0 + DAY
    world.terms(tenant, fee="0.01")

    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.RECORD_SHORTFALL: 1}

    row = _subscription(world, tenant)
    assert (row.status, row.shortfall_sequence, row.shortfall_at) == (ACTIVE, 2, NEXT_CHARGE)
    assert len(world.periods_of(sid)) == 1
    assert world.fee_rows(tenant) == []
    assert _notices(world, tenant)[-1] == (PAYMENT_DUE, None, None)


# --- 扫描的步骤：次序、失败隔离、SKIP LOCKED ----------------------------------------------------


def test_candidates_put_due_subscriptions_first_then_the_rest_by_id(allowance_world) -> None:
    world = allowance_world
    later = world.tenant("later")
    world.fund(later, "100")
    world.clock.now = T0 + DAY * 5
    later_sid = world.open(later).subscription.subscription_id
    _, due_sid = _opened(world)

    def order(at: dt.datetime) -> list[str]:
        with world.factory() as session:
            found = subscription_repository.sweep_candidates(session, at)
            session.rollback()
        return [public_id for _, public_id in found]

    # 都没到时刻：按 id。
    assert order(T0 + DAY * 6) == [later_sid, due_sid]
    # 后开的那份先到收费时刻：排在前面。
    assert order(NEXT_CHARGE) == [due_sid, later_sid]


def test_one_failing_subscription_is_logged_and_does_not_stop_the_others(
    allowance_world, monkeypatch, caplog
) -> None:
    world = allowance_world
    broken, broken_sid = _opened(world)
    fine, fine_sid = _opened(world)
    original = subscription_sweep.charge_period

    def failing(session, *, subscription, **kwargs):
        if subscription.public_id == broken_sid:
            raise RuntimeError("fictional failure carrying 30.00000000")
        return original(session, subscription=subscription, **kwargs)

    monkeypatch.setattr(subscription_sweep, "charge_period", failing)
    caplog.set_level(logging.ERROR, logger=subscription_sweep.__name__)

    result = world.sweep(NEXT_CHARGE)

    assert (result.candidates, result.actions, result.failed) == (2, {ScanAction.CHARGE: 1}, 1)
    assert len(world.periods_of(fine_sid)) == 2
    # 失败的那份整个回滚：没有账期、没有扣款、订阅行不变。
    assert len(world.periods_of(broken_sid)) == 1
    assert len(world.fee_rows(broken)) == 1
    assert _subscription(world, broken).last_sequence == 1
    [record] = [r for r in caplog.records if r.name == subscription_sweep.__name__]
    assert record.levelno == logging.ERROR
    assert (record.subscription_id, record.error_type) == (broken_sid, "RuntimeError")
    # 只记编号与异常类型：没有金额，也没有异常文本。
    assert "30" not in record.getMessage()
    assert "fictional failure" not in json.dumps(record.__dict__, default=str)

    # 下一轮重试。
    monkeypatch.setattr(subscription_sweep, "charge_period", original)
    retried = world.sweep(NEXT_CHARGE + MINUTE)
    assert retried.actions == {ScanAction.CHARGE: 1, ScanAction.UNCHANGED: 1}
    assert len(world.periods_of(broken_sid)) == 2
    assert len(world.fee_rows(fine)) == 2


def test_a_subscription_locked_elsewhere_is_skipped_until_the_next_round(
    allowance_mysql_world,
) -> None:
    """`SKIP LOCKED`：别的事务持有订阅行时立即跳过，不等锁；下一轮照常处理。"""
    world = allowance_mysql_world
    tenant, sid = _opened(world)
    row = _subscription(world, tenant)

    with world.factory() as holder:
        holder.execute(
            select(ProjectSubscription.id).where(ProjectSubscription.id == row.id).with_for_update()
        ).one()
        result = world.sweep(NEXT_CHARGE)
        holder.rollback()

    assert (result.candidates, result.skipped, result.actions, result.failed) == (1, 1, {}, 0)
    assert len(world.periods_of(sid)) == 1
    assert world.sweep(NEXT_CHARGE + MINUTE).actions == {ScanAction.CHARGE: 1}
    assert len(world.periods_of(sid)) == 2
