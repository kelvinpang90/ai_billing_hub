"""Pure rules of project subscriptions (design gate #952 v9 §2.2, §4; AIH-TASK-311).

没有数据库、没有时钟：所有输入由调用方在拿到锁之后读出来传入，时刻一律不带时区的 UTC。

- **账期**（§2.2）：按马来西亚时间从起点推月，当月没有那一天就取最后一天；第 n 期一律从起点重新
  推算，不从上一期累加，否则 31 日经过 2 月会永远变成 28 日。账期左闭右开。
- **收费时刻**：`next_charge_at = ends_at − 24 小时`。收费时刻取整秒，同一秒内的用量算在收费之后，
  所以 `usable_from = min(收费时刻取整秒, starts_at)`。
- **额度拆分**（§2.3）：只用 `Decimal` 的 `min` 与减法，不再舍入，抵扣 + 扣款恒等于计价额。
- **可收费、付得起**（§4）：月费为 0 时完全不看余额，钱包为负也照发额度。
- **扫描判定**（§4）：先判是否该结束，再判能否收费，最后才判转 `PAST_DUE`。账期已结束时续出来的
  那一期若也已整期过去，就不补收，改从此刻起算并重置起点。
"""

from __future__ import annotations

import calendar
import datetime as dt
import enum
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from app.core.fx_source import KUALA_LUMPUR_OFFSET
from app.models.subscriptions import SubscriptionStatus

# 提前 24 小时续期：两期之间没有空档，钱不够也能在断档之前通知客户。
RENEW_AHEAD: Final = dt.timedelta(hours=24)
# `PAST_DUE` 从 `past_due_at` 起满 30 天就结束。
PAST_DUE_LIMIT: Final = dt.timedelta(days=30)

_ZERO: Final = Decimal("0")


def _naive(moment: dt.datetime) -> dt.datetime:
    if moment.tzinfo is not None:
        raise ValueError("expected a naive UTC datetime")
    return moment


def add_months(anchor_at: dt.datetime, months: int) -> dt.datetime:
    """`anchor_at` plus `months` calendar months in Malaysian time, the day clamped to month end."""
    if months < 0:
        raise ValueError("months must not be negative")
    local = _naive(anchor_at) + KUALA_LUMPUR_OFFSET
    year, month = divmod(local.year * 12 + local.month - 1 + months, 12)
    month += 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    return local.replace(year=year, month=month, day=day) - KUALA_LUMPUR_OFFSET


def period_bounds(anchor_at: dt.datetime, index: int) -> tuple[dt.datetime, dt.datetime]:
    """`[starts_at, ends_at)` of the period `index` months after the anchor (0 starts there)."""
    return add_months(anchor_at, index), add_months(anchor_at, index + 1)


def charge_at(ends_at: dt.datetime) -> dt.datetime:
    """The `next_charge_at` of a period ending at `ends_at`."""
    return _naive(ends_at) - RENEW_AHEAD


def whole_second(moment: dt.datetime) -> dt.datetime:
    """A charge moment truncated to the second."""
    return _naive(moment).replace(microsecond=0)


def usable_from(charged_at: dt.datetime, starts_at: dt.datetime) -> dt.datetime:
    """The earlier of the charge moment (whole second) and the period start."""
    return min(whole_second(charged_at), _naive(starts_at))


@dataclass(frozen=True)
class NewPeriod:
    """A period about to be charged, with the anchor the subscription row takes with it."""

    anchor_at: dt.datetime
    anchor_index: int
    sequence: int
    starts_at: dt.datetime
    ends_at: dt.datetime
    usable_from: dt.datetime
    fee: Decimal
    allowance_granted: Decimal

    @property
    def next_charge_at(self) -> dt.datetime:
        return charge_at(self.ends_at)


def _period(
    anchor_at: dt.datetime,
    anchor_index: int,
    sequence: int,
    fee: Decimal,
    allowance: Decimal,
    now: dt.datetime,
) -> NewPeriod:
    starts_at, ends_at = period_bounds(anchor_at, anchor_index)
    return NewPeriod(
        anchor_at=anchor_at,
        anchor_index=anchor_index,
        sequence=sequence,
        starts_at=starts_at,
        ends_at=ends_at,
        usable_from=usable_from(now, starts_at),
        fee=fee,
        allowance_granted=allowance,
    )


def fresh_period(now: dt.datetime, sequence: int, fee: Decimal, allowance: Decimal) -> NewPeriod:
    """A period starting at this moment, the anchor reset to it (whole second).

    用于开通（第 1 期）、`PAST_DUE` 恢复，以及续出来的一期已整期过去时。
    """
    return _period(whole_second(now), 0, sequence, fee, allowance, now)


def first_period(now: dt.datetime, fee: Decimal, allowance: Decimal) -> NewPeriod:
    """Period 1 of a subscription opened at `now`."""
    return fresh_period(now, 1, fee, allowance)


@dataclass(frozen=True)
class SubscriptionSnapshot:
    """The columns of `project_subscriptions` the scan decides on, read under the row lock."""

    status: SubscriptionStatus
    monthly_fee: Decimal
    allowance_amount: Decimal
    anchor_at: dt.datetime
    anchor_index: int
    last_sequence: int
    current_ends_at: dt.datetime
    next_charge_at: dt.datetime | None
    cancel_at_period_end: bool
    shortfall_sequence: int | None
    past_due_at: dt.datetime | None


def renewal_period(subscription: SubscriptionSnapshot, now: dt.datetime) -> NewPeriod:
    """The next period, from the anchor; reset to `now` if that period has already fully passed."""
    sequence = subscription.last_sequence + 1
    fee = subscription.monthly_fee
    allowance = subscription.allowance_amount
    index = subscription.anchor_index + 1
    _, ends_at = period_bounds(subscription.anchor_at, index)
    if ends_at <= now:
        return fresh_period(now, sequence, fee, allowance)
    return _period(subscription.anchor_at, index, sequence, fee, allowance, now)


@dataclass(frozen=True)
class AllowanceSplit:
    """`covered` comes out of the allowance, `billable` out of the wallet; they sum to the cost."""

    covered: Decimal
    billable: Decimal


def remaining_allowance(granted: Decimal, used: Decimal) -> Decimal:
    return granted - used


def split_cost(cost: Decimal, remaining: Decimal) -> AllowanceSplit:
    """`covered = min(C, remaining)`, `billable = C − covered`; only for a priced cost C > 0."""
    if cost <= _ZERO:
        raise ValueError("cost must be positive")
    if remaining < _ZERO:
        raise ValueError("remaining allowance must not be negative")
    covered = min(cost, remaining)
    return AllowanceSplit(covered=covered, billable=cost - covered)


@dataclass(frozen=True)
class AllowanceMarks:
    """`warned`：写 `warned_at`；`warning_notice`：发 80% 通知；`exhausted`：写 `exhausted_at`。

    `processed_at ≥ ends_at` 时只写 `warned_at`、不发通知，由调用方判断。
    """

    warned: bool
    warning_notice: bool
    exhausted: bool


def _at_warning(used: Decimal, granted: Decimal) -> bool:
    # 已用 ≥ 额度的 80%，用整数倍比较，不做除法。
    return used * 5 >= granted * 4


def allowance_marks(used: Decimal, covered: Decimal, granted: Decimal) -> AllowanceMarks:
    """What one usage covering `covered` does to a period that had used `used` of `granted`.

    一笔就从 80% 以下直接用完时，`warned_at` 照写、不发 80% 通知，只由「用完」通知。
    """
    after = used + covered
    if covered < _ZERO or after > granted:
        raise ValueError("covered must keep the used allowance within the granted amount")
    warned = not _at_warning(used, granted) and _at_warning(after, granted)
    exhausted = used < granted and after == granted
    return AllowanceMarks(
        warned=warned, warning_notice=warned and not exhausted, exhausted=exhausted
    )


def eligible(*, prepaid: bool, account_active: bool, project_active: bool) -> bool:
    """The three enabling conditions of §4: `PREPAID`, account active, project active."""
    return prepaid and account_active and project_active


def affordable(fee: Decimal, balance: Decimal) -> bool:
    """`fee = 0`, or `balance ≥ fee`. A zero fee never looks at the balance, negative or not."""
    return fee == _ZERO or balance >= fee


def chargeable(
    fee: Decimal,
    balance: Decimal,
    *,
    prepaid: bool,
    account_active: bool,
    project_active: bool,
) -> bool:
    """The one check shared by opening, renewal and `PAST_DUE` recovery."""
    enabled = eligible(
        prepaid=prepaid, account_active=account_active, project_active=project_active
    )
    return enabled and affordable(fee, balance)


@dataclass(frozen=True)
class PeriodSnapshot:
    """The columns of `subscription_periods` that decide whether the project has allowance."""

    usable_from: dt.datetime
    ends_at: dt.datetime
    allowance_granted: Decimal
    allowance_used: Decimal


def has_allowance(periods: Iterable[PeriodSnapshot], now: dt.datetime) -> bool:
    """A period with `usable_from ≤ now < ends_at` and used < granted exists (§2.4)."""
    return any(
        period.usable_from <= now < period.ends_at
        and period.allowance_used < period.allowance_granted
        for period in periods
    )


class ScanAction(enum.StrEnum):
    """One scan's transition, in the order §4 checks them."""

    END = "END"
    CHARGE = "CHARGE"
    RECOVER = "RECOVER"
    RECORD_SHORTFALL = "RECORD_SHORTFALL"
    PAST_DUE = "PAST_DUE"
    UNCHANGED = "UNCHANGED"


@dataclass(frozen=True)
class ScanDecision:
    """The transition one scan makes, with what it needs to carry it out.

    `period`：`CHARGE`、`RECOVER` 要建的账期；
    `shortfall_sequence`：`RECORD_SHORTFALL` 要写的期号。

    `allowance_available` 是这次跃迁之后由账期算出的值（含要建的那一期）；
    离开 `ACTIVE` 的一律为假。与已公布的值不同才公布。
    """

    action: ScanAction
    allowance_available: bool
    period: NewPeriod | None = None
    shortfall_sequence: int | None = None


def _as_snapshot(period: NewPeriod) -> PeriodSnapshot:
    return PeriodSnapshot(
        usable_from=period.usable_from,
        ends_at=period.ends_at,
        allowance_granted=period.allowance_granted,
        allowance_used=_ZERO,
    )


def _decide_past_due(
    subscription: SubscriptionSnapshot, *, can_charge: bool, now: dt.datetime
) -> ScanDecision:
    if subscription.past_due_at is None:
        raise ValueError("a PAST_DUE subscription must have past_due_at")
    if now >= subscription.past_due_at + PAST_DUE_LIMIT:
        return ScanDecision(ScanAction.END, allowance_available=False)
    if can_charge:
        period = fresh_period(
            now,
            subscription.last_sequence + 1,
            subscription.monthly_fee,
            subscription.allowance_amount,
        )
        return ScanDecision(ScanAction.RECOVER, allowance_available=True, period=period)
    return ScanDecision(ScanAction.UNCHANGED, allowance_available=False)


def _decide_active(
    subscription: SubscriptionSnapshot,
    periods: tuple[PeriodSnapshot, ...],
    *,
    enabled: bool,
    can_pay: bool,
    now: dt.datetime,
) -> ScanDecision:
    # `current_ends_at` 是最近一期的结束时刻：它已过去，就是「账期已结束且无下一期」。
    ended = subscription.current_ends_at <= now
    if subscription.cancel_at_period_end:
        if ended:
            return ScanDecision(ScanAction.END, allowance_available=False)
        return ScanDecision(ScanAction.UNCHANGED, has_allowance(periods, now))
    due = subscription.next_charge_at is not None and subscription.next_charge_at <= now
    if due and enabled and can_pay:
        period = renewal_period(subscription, now)
        available = has_allowance((*periods, _as_snapshot(period)), now)
        return ScanDecision(ScanAction.CHARGE, available, period=period)
    if ended:
        return ScanDecision(ScanAction.PAST_DUE, allowance_available=False)
    available = has_allowance(periods, now)
    sequence = subscription.last_sequence + 1
    if due and enabled and subscription.shortfall_sequence != sequence:
        return ScanDecision(ScanAction.RECORD_SHORTFALL, available, shortfall_sequence=sequence)
    return ScanDecision(ScanAction.UNCHANGED, available)


def decide_scan(
    subscription: SubscriptionSnapshot,
    periods: Iterable[PeriodSnapshot],
    *,
    balance: Decimal,
    prepaid: bool,
    account_active: bool,
    project_active: bool,
    now: dt.datetime,
) -> ScanDecision:
    """The one transition of §4 for this scan: end → charge → `PAST_DUE` → unchanged.

    `periods` 是这份订阅未到期的账期（扫描第 5 步加锁读出的）；`balance` 是钱包锁内的余额。
    """
    _naive(now)
    enabled = eligible(
        prepaid=prepaid, account_active=account_active, project_active=project_active
    )
    can_pay = affordable(subscription.monthly_fee, balance)
    if subscription.status is SubscriptionStatus.ENDED:
        return ScanDecision(ScanAction.UNCHANGED, allowance_available=False)
    if subscription.status is SubscriptionStatus.PAST_DUE:
        return _decide_past_due(subscription, can_charge=enabled and can_pay, now=now)
    return _decide_active(subscription, tuple(periods), enabled=enabled, can_pay=can_pay, now=now)


__all__ = [
    "PAST_DUE_LIMIT",
    "RENEW_AHEAD",
    "AllowanceMarks",
    "AllowanceSplit",
    "NewPeriod",
    "PeriodSnapshot",
    "ScanAction",
    "ScanDecision",
    "SubscriptionSnapshot",
    "add_months",
    "affordable",
    "allowance_marks",
    "charge_at",
    "chargeable",
    "decide_scan",
    "eligible",
    "first_period",
    "fresh_period",
    "has_allowance",
    "period_bounds",
    "remaining_allowance",
    "renewal_period",
    "split_cost",
    "usable_from",
    "whole_second",
]
