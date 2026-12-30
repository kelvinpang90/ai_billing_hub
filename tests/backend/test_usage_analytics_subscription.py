"""Allowance covered amounts and subscription fee income of the margin analytics (AIH-TASK-307).

设计闸门 #952 v9 §2.6「毛利报表」：每个分组与合计另列预付事件的额度抵扣额
（`prepaid_allowance_covered_amount`，不进 `prepaid_billable_cost`）；`subscription_fee_income` 是
`created_at` 落在 `[created_from, created_to)` 的 `SUBSCRIPTION_FEE` 账本行金额取反之和，只有合计，
能按客户筛选。毛利公式在接口层（AIH-TASK-308），本文件只测仓储。

世界是共用的 rebill_world（conftest 注册的 `rebill_world` 夹具）：默认数量下每个事件完整价格 4.5、
估算成本 2.25；`covered` 的事件挂在项目的订阅账期上，钱包只扣剩下的，全部抵掉时没有账本行。
月费行经 `post_transaction` 直接写（写它的服务是别的任务的）。金额都是二进制精确的
（SQLite 账本 CHECK 在 REAL 上算）；MySQL 分支逐位断言。时间一律注入，不 sleep。

MySQL 那一半需要 `BILLING_TEST_DATABASE_URL`，没设时 skip ——
**不要把 skipped 读成 passed**，CI 设了它。uuid 是全零占位。
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any, Final

from provider_cost_world import zero_uuid
from rebill_world import A1, A2, B1, I1, INTERNAL, A, B, LineSpec, RebillWorld
from sqlalchemy import event, func, select

from app.models.wallet import ReferenceType, TransactionType, WalletTransaction
from app.repositories.usage_analytics import (
    UsageAnalyticsRow,
    UsageAnalyticsTotals,
    list_usage_analytics,
    subscription_fee_income,
    usage_analytics_totals,
)
from app.repositories.wallet import post_transaction

# 马来西亚 2026-11-01 00:00 到 2026-12-01 00:00。
WINDOW_FROM: Final = dt.datetime(2026, 10, 31, 16, 0, 0)
WINDOW_TO: Final = dt.datetime(2026, 11, 30, 16, 0, 0)
SECOND: Final = dt.timedelta(seconds=1)
GROUPINGS: Final = ("provider", "model", "customer", "project", "feature", "day", "month")
NO_FILTERS: Final[dict[str, str | None]] = {
    "customer_id": None,
    "project_id": None,
    "provider": None,
    "model": None,
    "feature": None,
}
UNKNOWN_ID: Final = "00000000-0000-0000-0000-000000000000"
CHARGE: Final = Decimal("4.5")
ESTIMATED: Final = Decimal("2.25")


# --- 写与读 ---------------------------------------------------------------------------


def post_fee(world: RebillWorld, customer: str, amount: str, created_at: dt.datetime) -> None:
    """One `SUBSCRIPTION_FEE` row (amount < 0) of the customer, booked at `created_at`."""
    with world.factory() as session:
        post_transaction(
            session,
            tenant_id=world.customers[customer].tenant_id,
            transaction_type=TransactionType.SUBSCRIPTION_FEE,
            amount=Decimal(amount),
            reference_type=ReferenceType.SUBSCRIPTION_PERIOD,
            reference_id=zero_uuid(world.number()),
            now=created_at,
        )
        session.commit()


def post_adjustment_credit(
    world: RebillWorld, customer: str, amount: str, created_at: dt.datetime
) -> None:
    """A manual credit correcting a fee: it does not reduce the fee income (设计 §2.6)."""
    with world.factory() as session:
        post_transaction(
            session,
            tenant_id=world.customers[customer].tenant_id,
            transaction_type=TransactionType.ADJUSTMENT_CREDIT,
            amount=Decimal(amount),
            reference_type=ReferenceType.ADMIN_ADJUSTMENT,
            reference_id=zero_uuid(world.number()),
            now=created_at,
            created_by=world.admin_id,
            description="Fictional correction of a subscription fee",
        )
        session.commit()


def income(
    world: RebillWorld,
    customer_id: str | None = None,
    *,
    created_from: dt.datetime = WINDOW_FROM,
    created_to: dt.datetime = WINDOW_TO,
) -> Decimal:
    with world.factory() as session:
        return subscription_fee_income(
            session, customer_id=customer_id, created_from=created_from, created_to=created_to
        )


def totals_of(world: RebillWorld, **filters: str | None) -> UsageAnalyticsTotals:
    with world.factory() as session:
        return usage_analytics_totals(
            session,
            occurred_from=WINDOW_FROM,
            occurred_to=WINDOW_TO,
            **{**NO_FILTERS, **filters},
        )


def grouped(world: RebillWorld, group_by: str) -> dict[str | None, UsageAnalyticsRow]:
    with world.factory() as session:
        rows, total = list_usage_analytics(
            session,
            group_by=group_by,
            offset=0,
            limit=100,
            occurred_from=WINDOW_FROM,
            occurred_to=WINDOW_TO,
            **NO_FILTERS,
        )
    assert len(rows) == total, group_by
    return {row.group_key: row for row in rows}


def covered_by(world: RebillWorld, group_by: str) -> dict[str | None, Decimal]:
    return {
        key: row.prepaid_allowance_covered_amount for key, row in grouped(world, group_by).items()
    }


def is_mysql(world: RebillWorld) -> bool:
    return bool(world.factory.kw["bind"].dialect.name == "mysql")


def assert_groups_add_up(world: RebillWorld) -> None:
    """Every grouping's rows add up to the totals, the allowance column included."""
    totals = totals_of(world)
    for group_by in GROUPINGS:
        rows = list(grouped(world, group_by).values())
        for field in UsageAnalyticsTotals._fields:
            value = getattr(totals, field)
            start: Any = Decimal(0) if isinstance(value, Decimal) else 0
            assert sum((getattr(row, field) for row in rows), start) == value, (group_by, field)


def ledger_rows(world: RebillWorld, kind: TransactionType) -> int:
    with world.factory() as session:
        statement = (
            select(func.count())
            .select_from(WalletTransaction)
            .where(WalletTransaction.transaction_type == kind)
        )
        return int(session.execute(statement).scalar_one())


# --- 用例 -----------------------------------------------------------------------------


def test_a_fully_covered_event_has_cost_and_allowance_but_no_revenue(rebill_world) -> None:
    world = rebill_world
    ref = world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4), covered="4.5")
    assert (ref.billable_cost, ref.wallet_transaction_id) == (Decimal(0), None)
    assert ledger_rows(world, TransactionType.AI_USAGE) == 0

    totals = totals_of(world)
    assert (totals.event_count, totals.prepaid_event_count) == (1, 1)
    # 抵扣额不进收入：收入是钱包实际扣的 0，成本照算。
    assert totals.prepaid_billable_cost == Decimal(0)
    assert totals.prepaid_estimated_cost == ESTIMATED
    assert totals.prepaid_allowance_covered_amount == CHARGE
    assert isinstance(totals.prepaid_allowance_covered_amount, Decimal)
    customer = grouped(world, "customer")[world.customers[A].public_id]
    assert (customer.prepaid_billable_cost, customer.prepaid_allowance_covered_amount) == (
        Decimal(0),
        CHARGE,
    )
    assert covered_by(world, "project") == {world.projects[A1].public_id: CHARGE}
    # 没有月费行：订阅费收入为 0。
    assert income(world) == Decimal(0)
    if is_mysql(world):
        assert format(totals.prepaid_allowance_covered_amount, "f") == "4.50000000"
        assert format(customer.prepaid_allowance_covered_amount, "f") == "4.50000000"
    assert_groups_add_up(world)


def test_covered_and_overage_split_the_full_price_between_allowance_and_wallet(
    rebill_world,
) -> None:
    world = rebill_world
    partial = world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4), covered="1.5")
    world.add_event(project=A2, occurred_at=dt.datetime(2026, 11, 12, 4))
    world.add_event(project=B1, occurred_at=dt.datetime(2026, 11, 14, 4), covered="4.5")
    world.add_event(project=I1, occurred_at=dt.datetime(2026, 11, 15, 4))
    # 超出额度的部分照常从钱包扣，有 `AI_USAGE` 行。
    assert partial.billable_cost == Decimal("3")
    assert partial.wallet_transaction_id is not None

    totals = totals_of(world)
    assert (totals.event_count, totals.prepaid_event_count, totals.internal_event_count) == (
        4,
        3,
        1,
    )
    assert totals.prepaid_billable_cost == Decimal("7.5")
    assert totals.prepaid_estimated_cost == 3 * ESTIMATED
    assert totals.prepaid_allowance_covered_amount == Decimal("6")
    # 内部计量不受影响：参考价是完整价格，抵扣额只算预付事件。
    assert (totals.internal_estimated_cost, totals.internal_reference_price) == (
        ESTIMATED,
        CHARGE,
    )
    by_customer = grouped(world, "customer")
    expected = {
        A: (Decimal("7.5"), Decimal("1.5")),
        B: (Decimal(0), Decimal("4.5")),
        INTERNAL: (Decimal(0), Decimal(0)),
    }
    for name, (revenue, covered) in expected.items():
        row = by_customer[world.customers[name].public_id]
        assert (row.prepaid_billable_cost, row.prepaid_allowance_covered_amount) == (
            revenue,
            covered,
        ), name
    assert covered_by(world, "project") == {
        world.projects[A1].public_id: Decimal("1.5"),
        world.projects[A2].public_id: Decimal(0),
        world.projects[B1].public_id: Decimal("4.5"),
        world.projects[I1].public_id: Decimal(0),
    }
    # 每个事件：钱包扣款 + 抵扣额 = 完整价格。
    a1 = grouped(world, "project")[world.projects[A1].public_id]
    assert a1.prepaid_billable_cost + a1.prepaid_allowance_covered_amount == CHARGE
    if is_mysql(world):
        assert (
            format(totals.prepaid_billable_cost, "f"),
            format(totals.prepaid_allowance_covered_amount, "f"),
        ) == (
            "7.50000000",
            "6.00000000",
        )
    assert_groups_add_up(world)


def test_the_fee_income_is_the_negated_sum_of_the_fee_rows_only(rebill_world) -> None:
    world = rebill_world
    world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4), covered="1.5")
    post_fee(world, A, "-30", dt.datetime(2026, 11, 5, 0, 0, 0))
    post_fee(world, B, "-12.5", dt.datetime(2026, 11, 6, 0, 0, 0))
    # 手工调账更正月费：不冲减订阅费收入；用量的 `AI_USAGE` 行也不算。
    post_adjustment_credit(world, A, "30", dt.datetime(2026, 11, 7, 0, 0, 0))
    assert ledger_rows(world, TransactionType.AI_USAGE) == 1

    value = income(world)
    assert value == Decimal("42.5")
    assert isinstance(value, Decimal)
    if is_mysql(world):
        assert format(value, "f") == "42.50000000"
    # 月费不进分组与合计的任何用量数字。
    totals = totals_of(world)
    assert (totals.prepaid_billable_cost, totals.prepaid_allowance_covered_amount) == (
        Decimal("3"),
        Decimal("1.5"),
    )
    assert_groups_add_up(world)


def test_period_boundaries_are_half_open_for_fees_and_for_covered_events(rebill_world) -> None:
    world = rebill_world
    # 月费按 `created_at`：左端点计、右端点不计。
    post_fee(world, A, "-1", WINDOW_FROM - SECOND)
    post_fee(world, A, "-2", WINDOW_FROM)
    post_fee(world, A, "-4", WINDOW_TO - SECOND)
    post_fee(world, A, "-8", WINDOW_TO)
    assert income(world) == Decimal("6")
    assert income(world, created_from=WINDOW_TO, created_to=WINDOW_TO + SECOND) == Decimal("8")
    # 抵扣额按事件的 `occurred_at`，与月费的入账时刻无关。
    world.add_event(project=A1, occurred_at=WINDOW_FROM - SECOND, covered="0.25")
    world.add_event(project=A1, occurred_at=WINDOW_FROM, covered="0.5")
    world.add_event(project=A1, occurred_at=WINDOW_TO - SECOND, covered="1")
    world.add_event(project=A1, occurred_at=WINDOW_TO, covered="2")
    totals = totals_of(world)
    assert (totals.event_count, totals.prepaid_allowance_covered_amount) == (2, Decimal("1.5"))
    # 马来西亚日：2026-11-01 与 2026-11-30 各一个。
    assert covered_by(world, "day") == {
        "2026-11-01": Decimal("0.5"),
        "2026-11-30": Decimal("1"),
    }
    assert covered_by(world, "month") == {"2026-11": Decimal("1.5")}
    assert_groups_add_up(world)


def test_filtering_by_customer_narrows_both_the_allowance_and_the_fee_income(
    rebill_world,
) -> None:
    world = rebill_world
    world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4), covered="1.5")
    world.add_event(project=A2, occurred_at=dt.datetime(2026, 11, 11, 4), covered="0.5")
    world.add_event(project=B1, occurred_at=dt.datetime(2026, 11, 12, 4), covered="4.5")
    post_fee(world, A, "-30", dt.datetime(2026, 11, 5))
    post_fee(world, A, "-10", dt.datetime(2026, 11, 20))
    post_fee(world, B, "-12.5", dt.datetime(2026, 11, 6))
    a, b = world.customers[A].public_id, world.customers[B].public_id

    assert (income(world), income(world, a), income(world, b)) == (
        Decimal("52.5"),
        Decimal("40"),
        Decimal("12.5"),
    )
    assert totals_of(world, customer_id=a).prepaid_allowance_covered_amount == Decimal("2")
    assert totals_of(world, customer_id=b).prepaid_allowance_covered_amount == Decimal("4.5")
    assert totals_of(
        world, project_id=world.projects[A2].public_id
    ).prepaid_allowance_covered_amount == Decimal("0.5")

    # 查不到客户：订阅费收入为 0、合计全零，都不发聚合查询。
    engine = world.factory.kw["bind"]
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        unknown_income = income(world, UNKNOWN_ID)
        unknown_totals = totals_of(world, customer_id=UNKNOWN_ID)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert unknown_income == Decimal(0)
    assert unknown_totals.prepaid_allowance_covered_amount == Decimal(0)
    assert statements
    assert not any("wallet_transactions" in text or "usage_events" in text for text in statements)


def test_rebill_differences_and_allowance_coexist_in_one_group(rebill_world) -> None:
    world = rebill_world
    rebilled = world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4))
    world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 11, 4), covered="1.5")
    world.add_event(project=B1, occurred_at=dt.datetime(2026, 11, 12, 4))
    # 抵扣过的事件不能 Rebill：只改没有抵扣的那个，4.5 → 5.5（差额 +1）。
    world.add_rebill(A, [LineSpec(rebilled, "5.5")], created_at=dt.datetime(2026, 11, 20))
    post_fee(world, A, "-30", dt.datetime(2026, 11, 5))

    a1 = grouped(world, "project")[world.projects[A1].public_id]
    assert a1.event_count == 2
    # 收入 = 4.5 + 1（差额）+ 3（超额部分）；抵扣额单列，不被差额改动。
    assert a1.prepaid_billable_cost == Decimal("8.5")
    assert a1.prepaid_allowance_covered_amount == Decimal("1.5")
    totals = totals_of(world)
    assert (totals.prepaid_billable_cost, totals.prepaid_allowance_covered_amount) == (
        Decimal("13"),
        Decimal("1.5"),
    )
    # `REBILL_DEBIT` 行不算订阅费。
    assert ledger_rows(world, TransactionType.REBILL_DEBIT) == 1
    assert income(world) == Decimal("30")
    if is_mysql(world):
        assert (
            format(a1.prepaid_billable_cost, "f"),
            format(a1.prepaid_allowance_covered_amount, "f"),
        ) == (
            "8.50000000",
            "1.50000000",
        )
    assert_groups_add_up(world)


def test_without_subscriptions_the_allowance_and_the_fee_income_are_zero(rebill_world) -> None:
    world = rebill_world
    world.add_event(project=A1, occurred_at=dt.datetime(2026, 11, 10, 4))
    world.add_event(project=B1, occurred_at=dt.datetime(2026, 11, 12, 4))
    world.add_event(project=I1, occurred_at=dt.datetime(2026, 11, 15, 4))

    totals = totals_of(world)
    assert totals.prepaid_billable_cost == 2 * CHARGE
    assert totals.prepaid_estimated_cost == 2 * ESTIMATED
    assert totals.prepaid_allowance_covered_amount == Decimal(0)
    for group_by in GROUPINGS:
        assert set(covered_by(world, group_by).values()) == {Decimal(0)}, group_by
    assert income(world) == Decimal(0)
    if is_mysql(world):
        assert format(totals.prepaid_allowance_covered_amount, "f") == "0.00000000"
    assert_groups_add_up(world)
