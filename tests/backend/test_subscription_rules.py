from __future__ import annotations

import dataclasses
import datetime as dt
from decimal import Decimal

import pytest

from app.core.fx_source import KUALA_LUMPUR_OFFSET
from app.models.subscriptions import SubscriptionStatus
from app.services.subscription_rules import (
    PAST_DUE_LIMIT,
    PeriodSnapshot,
    ScanAction,
    ScanDecision,
    SubscriptionSnapshot,
    add_months,
    affordable,
    allowance_marks,
    charge_at,
    chargeable,
    decide_scan,
    first_period,
    has_allowance,
    period_bounds,
    remaining_allowance,
    renewal_period,
    split_cost,
    usable_from,
)

SECOND = dt.timedelta(seconds=1)


def myt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> dt.datetime:
    """A Malaysian wall-clock time as the naive UTC datetime the rules take."""
    return dt.datetime(year, month, day, hour, minute) - KUALA_LUMPUR_OFFSET


FEE = Decimal("300.00000000")
ALLOWANCE = Decimal("100.00000000")
ANCHOR = myt(2027, 1, 15, 10)
FIRST_ENDS = myt(2027, 2, 15, 10)
SECOND_ENDS = myt(2027, 3, 15, 10)
CHARGE_AT = myt(2027, 2, 14, 10)

ACTIVE = SubscriptionSnapshot(
    status=SubscriptionStatus.ACTIVE,
    monthly_fee=FEE,
    allowance_amount=ALLOWANCE,
    anchor_at=ANCHOR,
    anchor_index=0,
    last_sequence=1,
    current_ends_at=FIRST_ENDS,
    next_charge_at=CHARGE_AT,
    cancel_at_period_end=False,
    shortfall_sequence=None,
    past_due_at=None,
)
CURRENT = PeriodSnapshot(
    usable_from=ANCHOR,
    ends_at=FIRST_ENDS,
    allowance_granted=ALLOWANCE,
    allowance_used=Decimal("40.00000000"),
)
USED_UP = dataclasses.replace(CURRENT, allowance_used=ALLOWANCE)
PAST_DUE_AT = FIRST_ENDS + dt.timedelta(minutes=1)
PAST_DUE = dataclasses.replace(
    ACTIVE,
    status=SubscriptionStatus.PAST_DUE,
    shortfall_sequence=2,
    past_due_at=PAST_DUE_AT,
)
RICH = Decimal("500.00000000")
POOR = FEE - Decimal("0.00000001")


def scan(
    subscription: SubscriptionSnapshot = ACTIVE,
    periods: tuple[PeriodSnapshot, ...] = (CURRENT,),
    *,
    now: dt.datetime,
    balance: Decimal = RICH,
    prepaid: bool = True,
    account_active: bool = True,
    project_active: bool = True,
) -> ScanDecision:
    return decide_scan(
        subscription,
        periods,
        balance=balance,
        prepaid=prepaid,
        account_active=account_active,
        project_active=project_active,
        now=now,
    )


# 账期（§2.2、§7「月末日期」）


def test_month_end_from_the_31st() -> None:
    anchor = myt(2027, 1, 31, 9, 30)
    ends = [period_bounds(anchor, index)[1] for index in range(4)]
    assert ends == [
        myt(2027, 2, 28, 9, 30),
        myt(2027, 3, 31, 9, 30),
        myt(2027, 4, 30, 9, 30),
        myt(2027, 5, 31, 9, 30),
    ]


def test_every_period_is_recomputed_from_the_anchor() -> None:
    anchor = myt(2027, 1, 31, 9, 30)
    assert period_bounds(anchor, 0)[0] == anchor
    for index in range(36):
        _, ends_at = period_bounds(anchor, index)
        assert ends_at == period_bounds(anchor, index + 1)[0]
        assert ends_at == add_months(anchor, index + 1)
    # 经过 2 月之后回到 31 日，不会一直停在 28 日。
    assert add_months(anchor, 12) == myt(2028, 1, 31, 9, 30)


def test_february_in_a_leap_year() -> None:
    assert add_months(myt(2028, 1, 31), 1) == myt(2028, 2, 29)
    assert add_months(myt(2027, 1, 29), 1) == myt(2027, 2, 28)
    leap_day = myt(2028, 2, 29, 12)
    assert add_months(leap_day, 12) == myt(2029, 2, 28, 12)
    assert add_months(leap_day, 48) == myt(2032, 2, 29, 12)


def test_across_the_year_end() -> None:
    anchor = myt(2026, 12, 31, 23, 59)
    assert period_bounds(anchor, 0) == (anchor, myt(2027, 1, 31, 23, 59))
    assert period_bounds(anchor, 1) == (myt(2027, 1, 31, 23, 59), myt(2027, 2, 28, 23, 59))
    assert add_months(myt(2027, 11, 30), 3) == myt(2028, 2, 29)


def test_months_are_counted_in_malaysian_time() -> None:
    # 马来西亚 1 月 31 日 00:30 是 UTC 1 月 30 日 16:30：按 UTC 推会落到 3 月 1 日（马来西亚）。
    anchor = myt(2027, 1, 31, 0, 30)
    assert anchor == dt.datetime(2027, 1, 30, 16, 30)
    assert add_months(anchor, 1) == dt.datetime(2027, 2, 27, 16, 30)
    assert add_months(anchor, 2) == dt.datetime(2027, 3, 30, 16, 30)


def test_bad_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        add_months(ANCHOR, -1)
    with pytest.raises(ValueError):
        add_months(ANCHOR.replace(tzinfo=dt.UTC), 1)


def test_charge_moment_is_a_day_before_the_end() -> None:
    assert charge_at(FIRST_ENDS) == CHARGE_AT


def test_usable_from_is_the_earlier_of_charge_and_start() -> None:
    charged = dt.datetime(2027, 2, 14, 2, 0, 0, 700000)
    # 提前收费：收费时刻取整秒，同一秒内的用量算在收费之后。
    assert usable_from(charged, FIRST_ENDS) == dt.datetime(2027, 2, 14, 2, 0, 0)
    # 扫描停过、收费晚于开始：从开始算。
    assert usable_from(FIRST_ENDS + dt.timedelta(hours=3), FIRST_ENDS) == FIRST_ENDS


def test_first_period_starts_now() -> None:
    now = dt.datetime(2027, 1, 15, 2, 0, 0, 123456)
    period = first_period(now, FEE, ALLOWANCE)
    assert period.anchor_at == dt.datetime(2027, 1, 15, 2, 0, 0)
    assert period.anchor_index == 0
    assert period.sequence == 1
    assert period.starts_at == period.usable_from == period.anchor_at
    assert period.ends_at == dt.datetime(2027, 2, 15, 2, 0, 0)
    assert period.next_charge_at == dt.datetime(2027, 2, 14, 2, 0, 0)
    assert (period.fee, period.allowance_granted) == (FEE, ALLOWANCE)


def test_renewal_follows_the_previous_period() -> None:
    period = renewal_period(ACTIVE, CHARGE_AT)
    assert (period.anchor_at, period.anchor_index, period.sequence) == (ANCHOR, 1, 2)
    assert (period.starts_at, period.ends_at) == (FIRST_ENDS, SECOND_ENDS)
    assert period.usable_from == CHARGE_AT


def test_renewal_resets_the_anchor_when_the_period_has_fully_passed() -> None:
    now = SECOND_ENDS
    period = renewal_period(ACTIVE, now)
    assert (period.anchor_at, period.anchor_index, period.sequence) == (now, 0, 2)
    assert (period.starts_at, period.ends_at) == (now, myt(2027, 4, 15, 10))
    # 差一秒没有整期过去：照旧接着上一期。
    assert renewal_period(ACTIVE, now - SECOND).starts_at == FIRST_ENDS


# 额度拆分（§2.3、§7「边界值」）


def test_remaining_exactly_covers_the_cost() -> None:
    split = split_cost(Decimal("0.50000000"), Decimal("0.50000000"))
    assert (split.covered, split.billable) == (Decimal("0.50000000"), Decimal("0E-8"))
    assert split.billable == 0


def test_remaining_short_by_the_smallest_unit() -> None:
    cost = Decimal("0.50000000")
    split = split_cost(cost, cost - Decimal("0.00000001"))
    assert split.covered == Decimal("0.49999999")
    assert split.billable == Decimal("0.00000001")


def test_split_across_the_allowance_and_the_wallet() -> None:
    remaining = remaining_allowance(ALLOWANCE, Decimal("99.80000000"))
    split = split_cost(Decimal("0.50000000"), remaining)
    assert (split.covered, split.billable) == (Decimal("0.20000000"), Decimal("0.30000000"))
    split = split_cost(Decimal("0.50000000"), Decimal("0E-8"))
    assert (split.covered, split.billable) == (Decimal("0E-8"), Decimal("0.50000000"))


def test_split_always_adds_up_to_the_cost() -> None:
    amounts = [
        Decimal(text)
        for text in (
            "0.00000001",
            "0.20000000",
            "0.49999999",
            "0.50000000",
            "999999999999.99999999",
        )
    ]
    for cost in amounts:
        for remaining in [Decimal("0E-8"), *amounts]:
            split = split_cost(cost, remaining)
            assert split.covered + split.billable == cost
            assert split.covered >= 0 and split.billable >= 0
            assert split.covered <= remaining


def test_split_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError):
        split_cost(Decimal("0"), ALLOWANCE)
    with pytest.raises(ValueError):
        split_cost(Decimal("0.5"), Decimal("-0.00000001"))


@pytest.mark.parametrize(
    ("used", "covered", "warned", "notice", "exhausted"),
    [
        ("10", "5", False, False, False),
        ("79", "1", True, True, False),
        ("79.99999999", "0.00000001", True, True, False),
        ("80", "1", False, False, False),
        ("79", "21", True, False, True),
        ("99", "1", False, False, True),
        ("100", "0", False, False, False),
    ],
)
def test_allowance_marks(
    used: str, covered: str, warned: bool, notice: bool, exhausted: bool
) -> None:
    marks = allowance_marks(Decimal(used), Decimal(covered), ALLOWANCE)
    assert (marks.warned, marks.warning_notice, marks.exhausted) == (warned, notice, exhausted)


def test_allowance_marks_reject_overuse() -> None:
    with pytest.raises(ValueError):
        allowance_marks(Decimal("99.99999999"), Decimal("0.00000002"), ALLOWANCE)


# 可收费与付得起（§4）


@pytest.mark.parametrize(
    ("fee", "balance", "expected"),
    [
        ("0", "-0.50", True),
        ("0", "0", True),
        ("300", "300", True),
        ("300", "299.99999999", False),
        ("0.01", "-0.50", False),
        ("0.01", "0", False),
    ],
)
def test_affordable(fee: str, balance: str, expected: bool) -> None:
    assert affordable(Decimal(fee), Decimal(balance)) is expected


FLAG_SETS = [
    (True, True, True),
    (False, True, True),
    (True, False, True),
    (True, True, False),
]


@pytest.mark.parametrize(("prepaid", "account_active", "project_active"), FLAG_SETS)
def test_chargeable_needs_all_three_conditions(
    prepaid: bool, account_active: bool, project_active: bool
) -> None:
    enabled = prepaid and account_active and project_active
    for fee, balance, payable in (
        (FEE, FEE, True),
        (FEE, POOR, False),
        (Decimal("0"), Decimal("-0.50"), True),
    ):
        result = chargeable(
            fee,
            balance,
            prepaid=prepaid,
            account_active=account_active,
            project_active=project_active,
        )
        assert result is (enabled and payable)


# 有没有额度（§2.4）


def test_has_allowance() -> None:
    assert has_allowance([CURRENT], ANCHOR)
    assert not has_allowance([CURRENT], ANCHOR - SECOND)
    assert has_allowance([CURRENT], FIRST_ENDS - SECOND)
    assert not has_allowance([CURRENT], FIRST_ENDS)
    assert not has_allowance([USED_UP], ANCHOR)
    assert not has_allowance([], ANCHOR)
    following = PeriodSnapshot(CHARGE_AT, SECOND_ENDS, ALLOWANCE, Decimal("0"))
    # 本期用完、下一期已收费：从收费时刻起就有额度。
    assert has_allowance([USED_UP, following], CHARGE_AT)
    assert not has_allowance([USED_UP, following], CHARGE_AT - SECOND)


# 扫描：§4 状态表逐行


def test_active_charge_due_and_affordable_renews() -> None:
    decision = scan(now=CHARGE_AT)
    assert decision.action is ScanAction.CHARGE
    assert decision.allowance_available
    period = decision.period
    assert period is not None
    assert (period.sequence, period.anchor_at, period.anchor_index) == (2, ANCHOR, 1)
    assert (period.starts_at, period.ends_at, period.usable_from) == (
        FIRST_ENDS,
        SECOND_ENDS,
        CHARGE_AT,
    )
    assert (period.fee, period.allowance_granted) == (FEE, ALLOWANCE)
    assert period.next_charge_at == myt(2027, 3, 14, 10)


def test_active_before_the_charge_moment_is_unchanged() -> None:
    decision = scan(now=CHARGE_AT - SECOND)
    assert decision == ScanDecision(ScanAction.UNCHANGED, allowance_available=True)


def test_renewal_uses_the_terms_on_the_subscription_row() -> None:
    changed = dataclasses.replace(
        ACTIVE, monthly_fee=Decimal("350"), allowance_amount=Decimal("120")
    )
    period = scan(changed, now=CHARGE_AT).period
    assert period is not None
    assert (period.fee, period.allowance_granted) == (Decimal("350"), Decimal("120"))


def test_renewal_with_the_balance_exactly_equal_to_the_fee() -> None:
    decision = scan(ACTIVE, (USED_UP,), now=CHARGE_AT, balance=FEE)
    assert decision.action is ScanAction.CHARGE
    # 本期已用完，下一期付了钱就能用。
    assert decision.allowance_available


def test_active_charge_due_unaffordable_records_the_shortfall_once() -> None:
    decision = scan(now=CHARGE_AT, balance=POOR)
    assert decision.action is ScanAction.RECORD_SHORTFALL
    assert decision.shortfall_sequence == 2
    assert decision.period is None
    assert decision.allowance_available
    recorded = dataclasses.replace(ACTIVE, shortfall_sequence=2)
    for now in (CHARGE_AT, CHARGE_AT + dt.timedelta(hours=1), FIRST_ENDS - SECOND):
        assert scan(recorded, now=now, balance=POOR) == ScanDecision(
            ScanAction.UNCHANGED, allowance_available=True
        )
    # 上一期的 shortfall 不算这一期。
    earlier = dataclasses.replace(ACTIVE, shortfall_sequence=1)
    assert scan(earlier, now=CHARGE_AT, balance=POOR).action is ScanAction.RECORD_SHORTFALL


def test_shortfall_is_cleared_by_a_later_renewal() -> None:
    recorded = dataclasses.replace(ACTIVE, shortfall_sequence=2)
    decision = scan(recorded, now=FIRST_ENDS - SECOND, balance=FEE)
    assert decision.action is ScanAction.CHARGE
    assert decision.period is not None and decision.period.starts_at == FIRST_ENDS


@pytest.mark.parametrize(("prepaid", "account_active", "project_active"), FLAG_SETS[1:])
def test_active_charge_due_but_disabled_is_unchanged(
    prepaid: bool, account_active: bool, project_active: bool
) -> None:
    def disabled(periods: tuple[PeriodSnapshot, ...], now: dt.datetime) -> ScanDecision:
        return scan(
            periods=periods,
            now=now,
            prepaid=prepaid,
            account_active=account_active,
            project_active=project_active,
        )

    assert disabled((CURRENT,), CHARGE_AT) == ScanDecision(
        ScanAction.UNCHANGED, allowance_available=True
    )
    # 停用期间额度用完，照样公布「无额度」。
    assert disabled((USED_UP,), CHARGE_AT) == ScanDecision(
        ScanAction.UNCHANGED, allowance_available=False
    )
    # 账期结束时转 PAST_DUE，钱再多也不收。
    assert disabled((CURRENT,), FIRST_ENDS) == ScanDecision(
        ScanAction.PAST_DUE, allowance_available=False
    )


def test_active_ended_unaffordable_becomes_past_due() -> None:
    recorded = dataclasses.replace(ACTIVE, shortfall_sequence=2)
    assert scan(recorded, now=FIRST_ENDS - SECOND, balance=POOR).action is ScanAction.UNCHANGED
    decision = scan(recorded, now=FIRST_ENDS, balance=POOR)
    assert decision == ScanDecision(ScanAction.PAST_DUE, allowance_available=False)


def test_active_cancelled_ends_at_the_period_end() -> None:
    cancelled = dataclasses.replace(ACTIVE, cancel_at_period_end=True)
    # 已取消：到收费时刻也不收、不记 shortfall。
    assert scan(cancelled, now=CHARGE_AT) == ScanDecision(
        ScanAction.UNCHANGED, allowance_available=True
    )
    assert scan(cancelled, now=CHARGE_AT, balance=POOR).action is ScanAction.UNCHANGED
    assert scan(cancelled, now=FIRST_ENDS - SECOND).action is ScanAction.UNCHANGED
    # 先判结束：钱够也不续。
    for balance in (RICH, POOR):
        decision = scan(cancelled, now=FIRST_ENDS, balance=balance)
        assert decision == ScanDecision(ScanAction.END, allowance_available=False)
    decision = scan(cancelled, now=FIRST_ENDS, project_active=False)
    assert decision.action is ScanAction.END


def test_cancelled_after_the_next_period_was_charged_ends_with_it() -> None:
    renewed = dataclasses.replace(
        ACTIVE,
        anchor_index=1,
        last_sequence=2,
        current_ends_at=SECOND_ENDS,
        next_charge_at=charge_at(SECOND_ENDS),
        cancel_at_period_end=True,
    )
    following = PeriodSnapshot(CHARGE_AT, SECOND_ENDS, ALLOWANCE, Decimal("0"))
    periods = (CURRENT, following)
    assert scan(renewed, periods, now=FIRST_ENDS).action is ScanAction.UNCHANGED
    assert scan(renewed, periods, now=SECOND_ENDS - SECOND).action is ScanAction.UNCHANGED
    assert scan(renewed, (following,), now=SECOND_ENDS).action is ScanAction.END


def test_past_due_recovers_from_now() -> None:
    now = PAST_DUE_AT + dt.timedelta(days=3, microseconds=500000)
    decision = scan(PAST_DUE, (), now=now)
    assert decision.action is ScanAction.RECOVER
    assert decision.allowance_available
    period = decision.period
    assert period is not None
    start = now.replace(microsecond=0)
    assert (period.anchor_at, period.anchor_index, period.sequence) == (start, 0, 2)
    assert (period.starts_at, period.usable_from) == (start, start)
    assert period.ends_at == add_months(start, 1)


@pytest.mark.parametrize(
    ("balance", "prepaid", "account_active", "project_active"),
    [(POOR, True, True, True), *((RICH, *flags) for flags in FLAG_SETS[1:])],
)
def test_past_due_not_chargeable_is_unchanged(
    balance: Decimal, prepaid: bool, account_active: bool, project_active: bool
) -> None:
    decision = scan(
        PAST_DUE,
        (),
        now=PAST_DUE_AT + dt.timedelta(days=1),
        balance=balance,
        prepaid=prepaid,
        account_active=account_active,
        project_active=project_active,
    )
    assert decision == ScanDecision(ScanAction.UNCHANGED, allowance_available=False)


def test_past_due_thirty_days_are_counted_from_past_due_at() -> None:
    limit = PAST_DUE_AT + PAST_DUE_LIMIT
    assert PAST_DUE_LIMIT == dt.timedelta(days=30)
    # 差一秒：不变（钱不够）或恢复（钱够）。
    assert scan(PAST_DUE, (), now=limit - SECOND, balance=POOR) == ScanDecision(
        ScanAction.UNCHANGED, allowance_available=False
    )
    assert scan(PAST_DUE, (), now=limit - SECOND).action is ScanAction.RECOVER
    # 满 30 天：结束，此时钱够也不收。
    for balance in (RICH, POOR):
        decision = scan(PAST_DUE, (), now=limit, balance=balance)
        assert decision == ScanDecision(ScanAction.END, allowance_available=False)


def test_past_due_without_past_due_at_is_rejected() -> None:
    broken = dataclasses.replace(PAST_DUE, past_due_at=None)
    with pytest.raises(ValueError):
        scan(broken, (), now=FIRST_ENDS)


def test_ended_is_left_alone() -> None:
    ended = dataclasses.replace(ACTIVE, status=SubscriptionStatus.ENDED, next_charge_at=None)
    decision = scan(ended, now=SECOND_ENDS)
    assert decision == ScanDecision(ScanAction.UNCHANGED, allowance_available=False)


def test_active_with_the_allowance_used_up_publishes_none() -> None:
    decision = scan(periods=(USED_UP,), now=CHARGE_AT - SECOND)
    assert decision == ScanDecision(ScanAction.UNCHANGED, allowance_available=False)


# 扫描停机跨期（§4、§7）


def test_scan_stopped_across_the_end_with_enough_money_renews_directly() -> None:
    now = FIRST_ENDS + dt.timedelta(hours=2)
    decision = scan(periods=(), now=now)
    assert decision.action is ScanAction.CHARGE
    period = decision.period
    assert period is not None
    assert (period.anchor_at, period.anchor_index, period.sequence) == (ANCHOR, 1, 2)
    assert (period.starts_at, period.ends_at) == (FIRST_ENDS, SECOND_ENDS)
    # 收费晚于开始：停机期间的用量本来就属于这一期。
    assert period.usable_from == FIRST_ENDS
    assert decision.allowance_available


def test_scan_stopped_across_the_end_without_money_becomes_past_due() -> None:
    now = FIRST_ENDS + dt.timedelta(hours=2)
    decision = scan(periods=(), now=now, balance=POOR)
    assert decision == ScanDecision(ScanAction.PAST_DUE, allowance_available=False)


def test_scan_stopped_for_a_whole_period_charges_once_from_now() -> None:
    now = myt(2027, 3, 20, 10)
    decision = scan(periods=(), now=now)
    assert decision.action is ScanAction.CHARGE
    period = decision.period
    assert period is not None
    assert (period.anchor_at, period.anchor_index, period.sequence) == (now, 0, 2)
    assert (period.starts_at, period.ends_at) == (now, myt(2027, 4, 20, 10))
    assert period.next_charge_at == myt(2027, 4, 19, 10)


# 月费为 0（§4「付得起」）


def test_zero_fee_with_a_negative_balance() -> None:
    free = dataclasses.replace(ACTIVE, monthly_fee=Decimal("0E-8"))
    negative = Decimal("-0.50000000")
    assert scan(free, now=CHARGE_AT, balance=negative).action is ScanAction.CHARGE
    assert scan(free, (), now=FIRST_ENDS, balance=negative).action is ScanAction.CHARGE
    # 不会记 shortfall；只会因停用而转 PAST_DUE。
    decision = scan(free, now=CHARGE_AT, balance=negative, account_active=False)
    assert decision.action is ScanAction.UNCHANGED
    decision = scan(free, now=FIRST_ENDS, balance=negative, account_active=False)
    assert decision.action is ScanAction.PAST_DUE
    past_due = dataclasses.replace(PAST_DUE, monthly_fee=Decimal("0E-8"))
    decision = scan(past_due, (), now=PAST_DUE_AT + dt.timedelta(days=1), balance=negative)
    assert decision.action is ScanAction.RECOVER
    assert decision.allowance_available


def test_small_fee_with_a_negative_balance_is_a_shortfall() -> None:
    cheap = dataclasses.replace(ACTIVE, monthly_fee=Decimal("0.01000000"))
    decision = scan(cheap, now=CHARGE_AT, balance=Decimal("-0.50000000"))
    assert decision.action is ScanAction.RECORD_SHORTFALL
    assert decision.shortfall_sequence == 2
