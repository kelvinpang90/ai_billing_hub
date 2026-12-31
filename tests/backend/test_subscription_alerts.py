"""The subscription criteria merged into `wallet_negative_balance` (design gate #952 v9 §5「告警」
「核对」, §7「告警」; AIH-TASK-318).

§5 告警表每一行刚好不满足与刚好满足：超过 `next_charge_at` 2 小时、超过 `current_ends_at` 10 分钟、
最近一期用完或结束 10 分钟后仍公布有额度、24 小时窗口（`now − 24 小时 < 时刻 ≤ now`）里的转欠费
与欠费满 30 天结束。已停用（账户、项目、内部计量）、已取消、余额不足
（`shortfall_sequence` 是下一期）的订阅不报续期超时。
核对：额度与事件抵扣之和差 0.00000001、月费账本缺失或金额不符都是 P1，
只看 `ends_at > now − 35 天` 的账期，月费为 0 的账期不要账本。
**没有订阅、或订阅都正常时摘要与原来逐字相同**；同一维度取最严重的一级。

订阅与账期直接写库（subscription_world 的 `subscribe`），月费账本经 `post_transaction` 补上（先充值
同样的金额，余额不变）；额度经真的用量计费扣（`publish_audio_fixed_myr`：每秒 MYR 0.0625），
`exhausted_at` 因此是计费那一刻。每个用例先放一次已完成、没有不一致的钱包核对运行，原有两部分
是 OK；支付开关关闭，支付段落不出现。

`allowance_world` 在 SQLite 与真 MySQL 各跑一遍；MySQL 那一半需要 `BILLING_TEST_DATABASE_URL`，
没设时 skip —— **不要把 skipped 读成 passed**，CI 里不许 skip。
MySQL 库是共用的：负余额部分按库里的实际个数拼
（与 test_wallet_reconciliation_alerts.py 同一写法）。时间一律注入，不 sleep。
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterator
from decimal import Decimal

import pytest
import subscription_world
from sqlalchemy import Engine, event, update
from subscription_world import FEE, AllowanceWorld, PeriodSpec
from test_usage_billing import T0, Tenancy
from test_wallet_reconciliation_alerts import below_zero, completed, negative_text
from test_wallet_reconciliation_start import _wipe

from app.core.config import Settings
from app.core.fx_source import kuala_lumpur_date
from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingMode, IntegrationStatus
from app.models.wallet import ReferenceType, TransactionType
from app.repositories import wallet as wallet_repository
from app.services import alerts
from app.services.alerts import AlertContext, AlertLevel, AlertResult
from app.services.usage_billing import Outcome

OK = AlertLevel.OK
P1 = AlertLevel.P1
P2 = AlertLevel.P2

# 马来西亚 2026-10-20 12:00；T0（租户、价格建立的时刻）是 2026-09-29。
NOW = dt.datetime(2026, 10, 20, 4, 0, 0)
SECOND = dt.timedelta(seconds=1)
MINUTE = dt.timedelta(minutes=1)
HOUR = dt.timedelta(hours=1)
DAY = dt.timedelta(days=1)
MONTH = dt.timedelta(days=30)

ALLOWANCE = Decimal("10")
# publish_audio_fixed_myr：1 秒 = MYR 0.0625，额度 0.0625 一笔用完。
ONE_SECOND_PRICE = Decimal("0.0625")
TINY = Decimal("0.00000001")

BASE_RECONCILIATION = "reconciliation 2026-10-20 checked 3 inconsistent 0"
# 摘要只有计数（INV-7）：小写字母、数字、空格、分号、逗号、冒号与日期里的连字符。
SUMMARY_CHARACTERS = re.compile(r"^[a-z0-9 ;,:\-]+$")

# 窗口边界：(时刻, 是否计入)。
WINDOW_EDGES = [
    (NOW, True),
    (NOW - DAY + SECOND, True),
    (NOW - DAY, False),
    (NOW + SECOND, False),
]
EDGE_IDS = ["now", "24h-minus-1s", "exactly-24h", "after-now"]


def segment(
    allowance: int = 0,
    fee: int = 0,
    overdue: int = 0,
    ended: int = 0,
    without: int = 0,
    past_due: int = 0,
    unpaid: int = 0,
) -> str:
    """The paragraph appended after the payment part (design gate #952 v9 §5「告警」)."""
    return (
        f"; subscriptions: allowance mismatch {allowance}, fee ledger mismatch {fee}, "
        f"renewal overdue 2h {overdue}, period ended 10m {ended}, "
        f"allowance without period 10m {without}, past due 24h {past_due}, "
        f"ended unpaid 24h {unpaid}"
    )


# --- fixtures --------------------------------------------------------------------------


@pytest.fixture
def world(
    allowance_world: AllowanceWorld, monkeypatch: pytest.MonkeyPatch
) -> Iterator[AllowanceWorld]:
    """`allowance_world` with one consistent reconciliation run, payments off and an MYR price."""
    factory = allowance_world.factory
    _wipe(factory)
    completed(factory, kuala_lumpur_date(NOW), NOW - HOUR)
    monkeypatch.setattr(alerts, "get_settings", lambda: Settings(payments_enabled=False))
    allowance_world.publish_audio_fixed_myr()
    try:
        yield allowance_world
    finally:
        _wipe(factory)


# --- helpers ---------------------------------------------------------------------------


def evaluate(world: AllowanceWorld, now: dt.datetime = NOW) -> AlertResult:
    with world.factory() as session:
        return alerts.wallet_negative_balance(session, AlertContext(now=now, currencies=("USD",)))


def expect(world: AllowanceWorld, level: AlertLevel, subscriptions: str = "") -> None:
    """The whole line: the original two parts unchanged, then the subscription paragraph if any."""
    negatives = below_zero(world.factory)
    if negatives and level is OK:
        level = P2
    result = evaluate(world)
    expected = f"{negative_text(negatives)}; {BASE_RECONCILIATION}{subscriptions}"
    assert result == AlertResult(level, expected)
    assert SUMMARY_CHARACTERS.match(result.summary)


def customer(world: AllowanceWorld) -> Tenancy:
    """A tenant with an enabled account and project; the wallet stays at 0 (below any fee)."""
    tenant = world.tenant()
    world.set_account_status(tenant, AccountStatus.ENABLED)
    world.set_project_status(tenant, IntegrationStatus.ENABLED)
    return tenant


def pay(world: AllowanceWorld, tenant: Tenancy, period_id: int, amount: Decimal = FEE) -> None:
    """The fee row `charge_period` books for the period, after a top-up of the same amount."""
    world.fund(tenant, amount)
    period = world.period(period_id)
    with world.factory() as session:
        wallet_repository.post_transaction(
            session,
            tenant_id=tenant.id,
            transaction_type=TransactionType.SUBSCRIPTION_FEE,
            amount=-amount,
            reference_type=ReferenceType.SUBSCRIPTION_PERIOD,
            reference_id=period.public_id,
            now=T0,
            description=f"Subscription fee, period {period.sequence}",
        )
        session.commit()


def subscribe(
    world: AllowanceWorld,
    tenant: Tenancy,
    *periods: PeriodSpec,
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    paid: bool = True,
) -> list[int]:
    ids = world.subscribe(tenant, *periods, status=status)
    if paid:
        for period_id in ids:
            pay(world, tenant, period_id)
    return ids


def period_ending(ends_at: dt.datetime, granted: Decimal = ALLOWANCE) -> PeriodSpec:
    return PeriodSpec(starts_at=ends_at - MONTH, ends_at=ends_at, granted=granted)


def healthy(world: AllowanceWorld, granted: Decimal = ALLOWANCE) -> tuple[Tenancy, int]:
    """An `ACTIVE`, paid subscription in the middle of its period, with allowance left."""
    tenant = customer(world)
    (period_id,) = subscribe(world, tenant, period_ending(NOW + 20 * DAY, granted))
    return tenant, period_id


def set_subscription(world: AllowanceWorld, tenant: Tenancy, **values: object) -> None:
    with world.factory() as session:
        session.execute(
            update(ProjectSubscription)
            .where(ProjectSubscription.tenant_id == tenant.id)
            .values(**values)
        )
        session.commit()


def cover(world: AllowanceWorld, tenant: Tenancy, at: dt.datetime) -> None:
    """One 1-second usage billed at `at`, fully covered by the allowance (MYR 0.0625)."""
    world.event(tenant, seconds="1", occurred_at=at - MINUTE)
    assert world.bill(at).outcomes == {Outcome.PROCESSED: 1}


def bump_used(world: AllowanceWorld, period_id: int, by: Decimal) -> None:
    """Raise `allowance_used` (the MySQL trigger only allows it to grow)."""
    with world.factory() as session:
        session.execute(
            update(SubscriptionPeriod)
            .where(SubscriptionPeriod.id == period_id)
            .values(allowance_used=SubscriptionPeriod.allowance_used + by)
        )
        session.commit()


# --- 没有订阅、订阅都正常 ----------------------------------------------------------------


def test_without_subscriptions_the_summary_is_unchanged(world: AllowanceWorld) -> None:
    expect(world, OK)


def test_a_healthy_subscription_with_covered_usage_changes_nothing(world: AllowanceWorld) -> None:
    tenant, period_id = healthy(world)
    cover(world, tenant, NOW - HOUR)
    assert world.used(period_id) == ONE_SECOND_PRICE

    expect(world, OK)


# --- P2：续期超时 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overdue_by", "counted"),
    [(2 * HOUR, False), (2 * HOUR + SECOND, True)],
    ids=["exactly-2h", "2h-and-a-second"],
)
def test_an_enabled_subscription_over_2_hours_past_next_charge_is_p2(
    world: AllowanceWorld, overdue_by: dt.timedelta, counted: bool
) -> None:
    """`next_charge_at = ends_at − 24 小时`：账期还没结束，只有这一行。"""
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - overdue_by + DAY))

    if counted:
        expect(world, P2, segment(overdue=1))
    else:
        expect(world, OK)


@pytest.mark.parametrize(
    "excluded",
    ["cancelled", "account-disabled", "project-disabled", "internal-metered", "shortfall"],
)
def test_cancelled_disabled_or_short_subscriptions_are_not_overdue(
    world: AllowanceWorld, excluded: str
) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW + 20 * HOUR))
    if excluded == "cancelled":
        set_subscription(world, tenant, cancel_at_period_end=True)
    elif excluded == "account-disabled":
        world.set_account_status(tenant, AccountStatus.DISABLED)
    elif excluded == "project-disabled":
        world.set_project_status(tenant, IntegrationStatus.DISABLED)
    elif excluded == "internal-metered":
        world.set_billing_mode(tenant, BillingMode.INTERNAL_METERED_ONLY)
    else:
        # 余额 0、月费 30：扫描已记下下一期（第 2 期）钱不够。
        set_subscription(world, tenant, shortfall_sequence=2, shortfall_at=NOW - 4 * HOUR)

    expect(world, OK)


def test_a_shortfall_of_an_earlier_period_does_not_excuse_the_next(world: AllowanceWorld) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW + 20 * HOUR))
    set_subscription(world, tenant, shortfall_sequence=1, shortfall_at=NOW - MONTH)

    expect(world, P2, segment(overdue=1))


# --- P2：账期结束 10 分钟仍 ACTIVE ---------------------------------------------------------


@pytest.mark.parametrize(
    ("ended_for", "counted"),
    [(10 * MINUTE, False), (10 * MINUTE + SECOND, True)],
    ids=["exactly-10m", "10m-and-a-second"],
)
def test_an_active_subscription_over_10_minutes_past_its_end_is_p2(
    world: AllowanceWorld, ended_for: dt.timedelta, counted: bool
) -> None:
    """已取消（不算续期超时）、已无额度（不算公布值）：只剩这一行。扫描本该把它结束。"""
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - ended_for))
    set_subscription(world, tenant, cancel_at_period_end=True, allowance_available=False)

    if counted:
        expect(world, P2, segment(ended=1))
    else:
        expect(world, OK)


def test_a_past_due_subscription_past_its_end_is_not_counted(world: AllowanceWorld) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - 3 * DAY), status=SubscriptionStatus.PAST_DUE)

    expect(world, OK)


# --- P2：公布有额度、却没有可用的账期 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("exhausted_for", "counted"),
    [(10 * MINUTE, False), (10 * MINUTE + SECOND, True)],
    ids=["exactly-10m", "10m-and-a-second"],
)
def test_allowance_still_published_10_minutes_after_it_ran_out_is_p2(
    world: AllowanceWorld, exhausted_for: dt.timedelta, counted: bool
) -> None:
    tenant, period_id = healthy(world, granted=ONE_SECOND_PRICE)
    cover(world, tenant, NOW - exhausted_for)
    assert world.period(period_id).exhausted_at == NOW - exhausted_for

    if counted:
        expect(world, P2, segment(without=1))
    else:
        expect(world, OK)


def test_allowance_published_after_the_period_ended_counts_with_the_other_rows(
    world: AllowanceWorld,
) -> None:
    """扫描停机跨过账期结束：续期超时、账期结束、公布值三行同时满足。"""
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - 10 * MINUTE - SECOND))

    expect(world, P2, segment(overdue=1, ended=1, without=1))


def test_a_used_up_period_with_the_next_one_usable_is_not_counted(world: AllowanceWorld) -> None:
    """下一期已收费、可以提前用：本期用完不算没有可用的账期。"""
    tenant = customer(world)
    ends_at = NOW + 20 * HOUR
    first, _ = subscribe(
        world,
        tenant,
        period_ending(ends_at, ONE_SECOND_PRICE),
        PeriodSpec(
            starts_at=ends_at,
            ends_at=ends_at + MONTH,
            granted=ALLOWANCE,
            usable_from=NOW - 4 * HOUR,
        ),
    )
    cover(world, tenant, NOW - HOUR)
    assert world.used(first) == ONE_SECOND_PRICE

    expect(world, OK)


def test_a_used_up_period_without_published_allowance_is_not_counted(
    world: AllowanceWorld,
) -> None:
    tenant, _ = healthy(world, granted=ONE_SECOND_PRICE)
    cover(world, tenant, NOW - HOUR)
    set_subscription(world, tenant, allowance_available=False)

    expect(world, OK)


# --- P2：最近 24 小时转欠费、欠费满 30 天结束 -------------------------------------------------


@pytest.mark.parametrize(("moment", "counted"), WINDOW_EDGES, ids=EDGE_IDS)
def test_a_subscription_past_due_in_the_last_24_hours_is_p2(
    world: AllowanceWorld, moment: dt.datetime, counted: bool
) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - 2 * DAY), status=SubscriptionStatus.PAST_DUE)
    set_subscription(world, tenant, past_due_at=moment)

    if counted:
        expect(world, P2, segment(past_due=1))
    else:
        expect(world, OK)


def end(world: AllowanceWorld, tenant: Tenancy, ended_at: dt.datetime, past_due_at: object) -> None:
    set_subscription(
        world,
        tenant,
        status=SubscriptionStatus.ENDED,
        allowance_available=False,
        next_charge_at=None,
        ended_at=ended_at,
        past_due_at=past_due_at,
    )


@pytest.mark.parametrize(("moment", "counted"), WINDOW_EDGES, ids=EDGE_IDS)
def test_a_subscription_ended_after_30_days_past_due_in_the_last_24_hours_is_p2(
    world: AllowanceWorld, moment: dt.datetime, counted: bool
) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(moment - MONTH))
    end(world, tenant, moment, moment - MONTH)

    if counted:
        expect(world, P2, segment(unpaid=1))
    else:
        expect(world, OK)


@pytest.mark.parametrize(
    "past_due_at",
    [NOW - MONTH + SECOND, None],
    ids=["cancelled-while-past-due", "cancelled-at-period-end"],
)
def test_other_endings_are_not_counted(world: AllowanceWorld, past_due_at: object) -> None:
    """欠费不满 30 天就被管理员取消、到期取消（`past_due_at` 为空）：都不是欠费结束。"""
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - MONTH))
    end(world, tenant, NOW, past_due_at)

    expect(world, OK)


def test_a_recovered_subscription_is_not_counted(world: AllowanceWorld) -> None:
    """恢复时 `past_due_at` 已清空。"""
    tenant, _ = healthy(world)
    set_subscription(world, tenant, past_due_at=None)

    expect(world, OK)


# --- P1：核对 ---------------------------------------------------------------------------


def test_used_one_hundred_millionth_above_the_covered_events_is_p1(world: AllowanceWorld) -> None:
    tenant, period_id = healthy(world)
    cover(world, tenant, NOW - HOUR)

    expect(world, OK)

    bump_used(world, period_id, TINY)

    expect(world, P1, segment(allowance=1))


def test_used_without_any_event_is_p1(world: AllowanceWorld) -> None:
    tenant = customer(world)
    spec = period_ending(NOW + 20 * DAY)
    subscribe(
        world,
        tenant,
        PeriodSpec(starts_at=spec.starts_at, ends_at=spec.ends_at, granted=ALLOWANCE, used=TINY),
    )

    expect(world, P1, segment(allowance=1))


def test_a_missing_fee_row_is_p1(world: AllowanceWorld) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW + 20 * DAY), paid=False)

    expect(world, P1, segment(fee=1))


def test_a_fee_row_of_another_amount_is_p1(world: AllowanceWorld) -> None:
    tenant = customer(world)
    (period_id,) = subscribe(world, tenant, period_ending(NOW + 20 * DAY), paid=False)
    pay(world, tenant, period_id, FEE - TINY)

    expect(world, P1, segment(fee=1))


def test_a_zero_fee_period_needs_no_fee_row(
    world: AllowanceWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """月费为 0 不写账本（账本不收 0 金额），核对只看月费 > 0 的账期。"""
    monkeypatch.setattr(subscription_world, "FEE", Decimal("0"))
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW + 20 * DAY), paid=False)

    expect(world, OK)


@pytest.mark.parametrize(
    ("ended_ago", "counted"),
    [(35 * DAY, False), (35 * DAY - SECOND, True)],
    ids=["exactly-35-days", "35-days-minus-1s"],
)
def test_only_periods_ended_within_35_days_are_reconciled(
    world: AllowanceWorld, ended_ago: dt.timedelta, counted: bool
) -> None:
    """账期没有账本、已用也对不上：结束早于 35 天的不再核对。"""
    tenant = customer(world)
    ends_at = NOW - ended_ago
    subscribe(
        world,
        tenant,
        PeriodSpec(starts_at=ends_at - MONTH, ends_at=ends_at, granted=ALLOWANCE, used=TINY),
        status=SubscriptionStatus.ENDED,
        paid=False,
    )

    if counted:
        expect(world, P1, segment(allowance=1, fee=1))
    else:
        expect(world, OK)


def test_each_period_counts_once_in_one_paragraph_at_the_worst_level(
    world: AllowanceWorld,
) -> None:
    """两份坏账本、一份额度不符，加上续期超时：级别取 P1，各类各一个数。"""
    first = customer(world)
    subscribe(world, first, period_ending(NOW + 20 * DAY), paid=False)
    second = customer(world)
    (period_id,) = subscribe(world, second, period_ending(NOW + 20 * DAY), paid=False)
    pay(world, second, period_id, Decimal("1"))
    bump_used(world, period_id, TINY)
    overdue = customer(world)
    subscribe(world, overdue, period_ending(NOW + 20 * HOUR))

    expect(world, P1, segment(allowance=1, fee=2, overdue=1))


# --- 接口与只读 -------------------------------------------------------------------------


def test_the_endpoint_line_carries_the_subscription_paragraph(world: AllowanceWorld) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW + 20 * HOUR))
    negatives = below_zero(world.factory)

    body = alerts.alert_lines(world.factory, ("USD",), clock=lambda: NOW)

    line = f"{negative_text(negatives)}; {BASE_RECONCILIATION}{segment(overdue=1)}"
    assert f"wallet_negative_balance P2 {line}\n" in body


def test_the_subscription_part_only_reads(world: AllowanceWorld) -> None:
    tenant = customer(world)
    subscribe(world, tenant, period_ending(NOW - HOUR), paid=False)
    engine = world.factory.kw["bind"]
    assert isinstance(engine, Engine)
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        result = evaluate(world)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert result.level is P1
    assert seen
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in seen)
    assert not [statement for statement in seen if "FOR UPDATE" in statement.upper()]
