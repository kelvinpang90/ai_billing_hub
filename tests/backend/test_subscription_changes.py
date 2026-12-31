"""Changing terms, cancelling and withdrawing a cancel (gate #952 v9 §2.5, §4, §7; AIH-TASK-314).

设计 §7 在这里覆盖的两行，只断言服务这一半；要扫描才看得到的结果（到期 `ENDED`、照常续、
下一期结束才 `ENDED`；改条款分别从下一期、再下一期、恢复那一期生效）由 AIH-TASK-316 断言：

- **取消与撤回**：收费前取消只改标记；取消后撤回清掉标记；下一期已收费后取消，两期都不动、
  `current_ends_at` 是下一期的结束时刻；各重复一次不写库；
- **改条款**：`ACTIVE`、下一期已收费、`PAST_DUE` 时只改订阅行的月费与额度，已有账期不动；
  `ENDED` 时 409；相同内容重发不写库。

以及 §4 的「`PAST_DUE` 取消」一行（转 `ENDED`、写 `ended_at`、清空 `next_charge_at`、只写
`SUBSCRIPTION_STATUS_CHANGED`、一行 `SUBSCRIPTION_ENDED` 通知事件、版本不推进）、欠费时撤回 409
`SUBSCRIPTION_STATE_CONFLICT`、§2.5「动作作用于哪一份」的 404 与 409、422、操作者与失败回滚。

SQLite 与真 MySQL 各一遍（`allowance_world`）；末尾三条只在真 MySQL 上（`allowance_mysql_world`）：
「订阅 → 钱包」的加锁次序与等锁期间被结束。等锁看 `performance_schema.data_lock_waits`。没有
`BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip —— **skip 不是 pass**，CI 设了它。时间一律由世界的
冻结时钟注入。
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Final

import pytest
from sqlalchemy import event, text, update
from sqlalchemy.exc import OperationalError
from subscription_world import (
    ALLOWANCE,
    CHANGE_REASON,
    DAY,
    FEE,
    OPEN_CONTEXT,
    AllowanceWorld,
    PeriodSpec,
)
from test_usage_billing import T0, Tenancy

from app.models.auth import AuditAction, AuditLog, User, UserRole, UserStatus
from app.models.subscriptions import ProjectSubscription, SubscriptionStatus
from app.repositories import subscriptions as subscription_repository
from app.repositories import wallet as wallet_repository
from app.services.customers import CustomerNotFound
from app.services.integration_access import ProjectNotFound
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED
from app.services.subscriptions import (
    SubscriptionEnded,
    SubscriptionNotFound,
    SubscriptionRequestInvalid,
    SubscriptionStateConflict,
    SubscriptionView,
    change_terms,
)

# 开通在 T0：第 1 期到 10 月 29 日 08:30（UTC），提前 24 小时收下一期。
ENDS = dt.datetime(2026, 10, 29, 8, 30, 0)
NEXT_CHARGE = ENDS - dt.timedelta(hours=24)
LATER = T0 + dt.timedelta(days=3, hours=2)

LOCK_WAIT_LIMIT_SECONDS: Final = 20.0
POLL_SECONDS: Final = 0.05
JOIN_SECONDS: Final = 60.0
# 某个表上有人在等行锁（与 test_subscription_concurrency.py 同一条查询）。
_WAITERS_ON_TABLE: Final = text(
    "SELECT COUNT(DISTINCT w.REQUESTING_THREAD_ID) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = :table_name"
)


def _funded(world: AllowanceWorld, amount: str = "100"):
    tenant = world.tenant()
    world.fund(tenant, amount)
    return tenant


def _state(world: AllowanceWorld, tenant) -> dict[str, object]:
    """`footprint` plus the subscription rows and period rows as committed."""
    subscriptions = world.subscriptions_of(tenant)
    return {
        **world.footprint(tenant),
        "subscription_rows": [
            (
                row.public_id,
                row.status,
                row.monthly_fee,
                row.allowance_amount,
                bool(row.cancel_at_period_end),
                bool(row.allowance_available),
                row.next_charge_at,
                row.current_ends_at,
                row.past_due_at,
                row.ended_at,
                row.updated_at,
            )
            for row in subscriptions
        ],
        "period_rows": [
            (
                period.sequence,
                period.starts_at,
                period.ends_at,
                period.usable_from,
                period.fee,
                period.allowance_granted,
                period.allowance_used,
            )
            for row in subscriptions
            for period in world.periods_of(row.public_id)
        ],
    }


def _same_except(before: dict[str, object], after: dict[str, object], *keys: str) -> None:
    assert {k: v for k, v in after.items() if k not in keys} == {
        k: v for k, v in before.items() if k not in keys
    }


@contextmanager
def _writes(world: AllowanceWorld) -> Iterator[list[str]]:
    """Every INSERT, UPDATE or DELETE sent to the database while the block runs."""
    engine = world.factory.kw["bind"]
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        head = " ".join(statement.split()).lower()
        if head.startswith(("insert", "update", "delete")):
            seen.append(head)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _assert_audit(
    audit: AuditLog,
    world: AllowanceWorld,
    action: AuditAction,
    subscription_id: str,
    before: dict[str, object],
    after: dict[str, object],
    at: dt.datetime,
) -> None:
    assert audit.action is action
    assert (audit.entity_type, audit.entity_id) == ("subscription", subscription_id)
    assert (audit.actor_user_id, audit.actor_role) == (world.admin.id, "ADMIN")
    assert audit.reason == CHANGE_REASON
    assert json.loads(audit.before_state or "{}") == before
    assert json.loads(audit.after_state or "{}") == after
    assert audit.created_at == at


def _repeat_writes_nothing(
    world: AllowanceWorld, tenant, action: Callable[[], SubscriptionView]
) -> SubscriptionView:
    """Run `action` again: 200 with the same state, not one write."""
    settled = _state(world, tenant)
    with _writes(world) as writes:
        view = action()
    assert writes == []
    assert _state(world, tenant) == settled
    return view


def _two_periods(world: AllowanceWorld, tenant) -> tuple[dt.datetime, dt.datetime]:
    """An `ACTIVE` subscription whose next period was charged ahead; the clock after that charge."""
    first_ends = T0 + 30 * DAY
    second_ends = first_ends + 30 * DAY
    world.subscribe(
        tenant,
        PeriodSpec(T0, first_ends, ALLOWANCE),
        PeriodSpec(first_ends, second_ends, ALLOWANCE, usable_from=first_ends - DAY),
    )
    world.clock.now = first_ends - DAY + dt.timedelta(hours=1)
    return first_ends, second_ends


# --- 取消与撤回：ACTIVE ------------------------------------------------------------------


def test_cancelling_an_active_subscription_only_sets_the_flag(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    before = _state(world, tenant)
    world.clock.now = LATER

    view = world.cancel(tenant)

    assert view.subscription_id == opened.subscription_id
    assert view.cancel_at_period_end is True
    assert (view.status, view.allowance_available) == (SubscriptionStatus.ACTIVE, True)
    assert (view.next_charge_at, view.current_ends_at, view.ended_at) == (NEXT_CHARGE, ENDS, None)
    [row] = world.subscriptions_of(tenant)
    assert bool(row.cancel_at_period_end) is True
    assert row.updated_at == LATER
    after = _state(world, tenant)
    # 只多了一条审计：没有账本、出站事件、变化历史，版本不动，账期不动。
    _same_except(before, after, "audits", "subscription_rows")
    assert after["audits"] == before["audits"] + 1
    _assert_audit(
        world.subscription_audits()[-1],
        world,
        AuditAction.SUBSCRIPTION_CANCEL_REQUESTED,
        opened.subscription_id,
        {"cancel_at_period_end": False},
        {"cancel_at_period_end": True},
        LATER,
    )

    again = _repeat_writes_nothing(world, tenant, lambda: world.cancel(tenant))
    assert again == view


def test_withdrawing_a_cancel_clears_the_flag(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.cancel(tenant)
    before = _state(world, tenant)
    world.clock.now = LATER

    view = world.withdraw(tenant)

    assert view.cancel_at_period_end is False
    assert (view.status, view.allowance_available) == (SubscriptionStatus.ACTIVE, True)
    after = _state(world, tenant)
    _same_except(before, after, "audits", "subscription_rows")
    assert after["audits"] == before["audits"] + 1
    _assert_audit(
        world.subscription_audits()[-1],
        world,
        AuditAction.SUBSCRIPTION_CANCEL_WITHDRAWN,
        opened.subscription_id,
        {"cancel_at_period_end": True},
        {"cancel_at_period_end": False},
        LATER,
    )

    again = _repeat_writes_nothing(world, tenant, lambda: world.withdraw(tenant))
    assert again == view


def test_withdrawing_without_a_cancel_writes_nothing(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription

    view = _repeat_writes_nothing(world, tenant, lambda: world.withdraw(tenant))

    assert view == opened


def test_cancelling_after_the_next_period_is_charged_keeps_both_periods(allowance_world) -> None:
    """下一期已提前收费：取消在下一期结束时生效，`current_ends_at` 就是那个日期。"""
    world = allowance_world
    tenant = _funded(world)
    _, second_ends = _two_periods(world, tenant)
    before = _state(world, tenant)

    view = world.cancel(tenant)

    assert view.cancel_at_period_end is True
    assert view.status is SubscriptionStatus.ACTIVE
    assert view.current_ends_at == second_ends
    after = _state(world, tenant)
    assert after["period_rows"] == before["period_rows"]
    _same_except(before, after, "audits", "subscription_rows")

    _repeat_writes_nothing(world, tenant, lambda: world.cancel(tenant))


# --- 取消：PAST_DUE ---------------------------------------------------------------------


def test_cancelling_a_past_due_subscription_ends_it_now(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.make_past_due(opened.subscription_id, ENDS)
    ended_at = ENDS + 2 * DAY
    world.clock.now = ended_at
    before = _state(world, tenant)
    version = world.tenant_row(tenant).status_version
    changes = world.allowance_changes(tenant)
    audits = len(world.subscription_audits())

    view = world.cancel(tenant)

    assert (view.status, view.ended_at, view.next_charge_at) == (
        SubscriptionStatus.ENDED,
        ended_at,
        None,
    )
    # `cancel_at_period_end` 不变，`past_due_at` 留着（告警据它算欠费天数）。
    assert (view.cancel_at_period_end, view.allowance_available) == (False, False)
    assert view.past_due_at == ENDS
    # 公布值本来就是假：不推进版本、不写变化历史。
    assert world.tenant_row(tenant).status_version == version
    assert world.allowance_changes(tenant) == changes
    after = _state(world, tenant)
    _same_except(before, after, "audits", "outbox", "subscription_rows")
    assert after["outbox"] == before["outbox"] + 1

    # 只写 SUBSCRIPTION_STATUS_CHANGED 一行，没有取消的那一行。
    [audit] = world.subscription_audits()[audits:]
    _assert_audit(
        audit,
        world,
        AuditAction.SUBSCRIPTION_STATUS_CHANGED,
        opened.subscription_id,
        {"status": "PAST_DUE", "ended_at": None, "next_charge_at": "2026-10-28T08:30:00"},
        {"status": "ENDED", "ended_at": "2026-10-31T08:30:00", "next_charge_at": None},
        ended_at,
    )
    payload = world.outbox(tenant, EVENT_SUBSCRIPTION_CHANGED)[-1]
    assert Decimal(payload.pop("balance")) == Decimal(100) - FEE
    assert payload == {
        "notice": "SUBSCRIPTION_ENDED",
        "project_id": tenant.project_public_id,
        "allowance_available": None,
        "status_version": None,
    }
    # 项目腾出了「未结束的订阅」那个位置。
    with world.factory() as session:
        assert (
            subscription_repository.get_open_subscription(session, tenant.id, tenant.project_id)
            is None
        )

    # 再来：三个动作都是 409 SUBSCRIPTION_ENDED，什么都不写。
    settled = _state(world, tenant)
    for action in (
        lambda: world.cancel(tenant),
        lambda: world.withdraw(tenant),
        lambda: world.terms(tenant, fee="40"),
    ):
        with pytest.raises(SubscriptionEnded) as raised:
            action()
        assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_ENDED", 409)
    assert _state(world, tenant) == settled


def test_a_past_due_subscription_without_a_next_charge_moment_ends_the_same(
    allowance_world,
) -> None:
    """`next_charge_at` 原来就为空时它不算变化，不进审计。"""
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.make_past_due(opened.subscription_id, ENDS)
    with world.factory() as session:
        session.execute(
            update(ProjectSubscription)
            .where(ProjectSubscription.public_id == opened.subscription_id)
            .values(next_charge_at=None)
        )
        session.commit()
    world.clock.now = LATER + 30 * DAY

    world.cancel(tenant)

    audit = world.subscription_audits()[-1]
    assert audit.action is AuditAction.SUBSCRIPTION_STATUS_CHANGED
    assert json.loads(audit.before_state or "{}") == {"status": "PAST_DUE", "ended_at": None}
    assert json.loads(audit.after_state or "{}") == {
        "status": "ENDED",
        "ended_at": (LATER + 30 * DAY).isoformat(),
    }


def test_after_an_end_the_actions_apply_to_the_new_open_subscription(allowance_world) -> None:
    """§2.5「动作作用于哪一份」：该项目未结束的那份；结束了的那份不再被改。"""
    world = allowance_world
    tenant = _funded(world)
    first = world.open(tenant).subscription
    world.make_past_due(first.subscription_id, ENDS)
    world.clock.now = ENDS + DAY
    world.cancel(tenant)
    second = world.open(tenant).subscription

    view = world.cancel(tenant)

    assert view.subscription_id == second.subscription_id != first.subscription_id
    old, new = world.subscriptions_of(tenant)
    assert (old.status, bool(old.cancel_at_period_end)) == (SubscriptionStatus.ENDED, False)
    assert (new.status, bool(new.cancel_at_period_end)) == (SubscriptionStatus.ACTIVE, True)


def test_withdrawing_when_past_due_is_409_and_writes_nothing(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.make_past_due(opened.subscription_id, ENDS)
    world.clock.now = ENDS + DAY
    before = _state(world, tenant)

    with _writes(world) as writes, pytest.raises(SubscriptionStateConflict) as raised:
        world.withdraw(tenant)

    assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_STATE_CONFLICT", 409)
    assert writes == []
    assert _state(world, tenant) == before


# --- 改条款 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "before_terms", "after_terms"),
    [
        ({"fee": "40"}, {"monthly_fee": "30.00000000"}, {"monthly_fee": "40.00000000"}),
        (
            {"allowance": "25.5"},
            {"allowance_amount": "10.00000000"},
            {"allowance_amount": "25.50000000"},
        ),
        (
            {"fee": "0", "allowance": "12"},
            {"monthly_fee": "30.00000000", "allowance_amount": "10.00000000"},
            {"monthly_fee": "0.00000000", "allowance_amount": "12.00000000"},
        ),
        # 月费与现在相同：审计只含变了的额度。
        (
            {"fee": "30.00000000", "allowance": "12"},
            {"allowance_amount": "10.00000000"},
            {"allowance_amount": "12.00000000"},
        ),
    ],
    ids=["fee", "allowance", "both", "fee_unchanged"],
)
def test_changing_terms_changes_only_the_subscription_row(
    allowance_world, change, before_terms, after_terms
) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    before = _state(world, tenant)
    world.clock.now = LATER

    view = world.terms(tenant, **change)

    expected_fee = Decimal(change.get("fee", FEE))
    expected_allowance = Decimal(change.get("allowance", ALLOWANCE))
    assert (view.monthly_fee, view.allowance_amount) == (expected_fee, expected_allowance)
    assert (view.status, view.allowance_available, view.next_charge_at) == (
        SubscriptionStatus.ACTIVE,
        True,
        NEXT_CHARGE,
    )
    [row] = world.subscriptions_of(tenant)
    assert (row.monthly_fee, row.allowance_amount, row.updated_at) == (
        expected_fee,
        expected_allowance,
        LATER,
    )
    # 已收费的第 1 期是收费当时的快照，不动。
    [period] = world.periods_of(opened.subscription_id)
    assert (period.fee, period.allowance_granted) == (FEE, ALLOWANCE)
    after = _state(world, tenant)
    _same_except(before, after, "audits", "subscription_rows")
    assert after["audits"] == before["audits"] + 1
    _assert_audit(
        world.subscription_audits()[-1],
        world,
        AuditAction.SUBSCRIPTION_TERMS_CHANGED,
        opened.subscription_id,
        before_terms,
        after_terms,
        LATER,
    )

    again = _repeat_writes_nothing(world, tenant, lambda: world.terms(tenant, **change))
    assert again == view


@pytest.mark.parametrize(
    "change",
    [{"fee": "30"}, {"allowance": "10.00000000"}, {"fee": "30", "allowance": "10"}],
    ids=["fee", "allowance", "both"],
)
def test_terms_equal_to_the_current_ones_write_nothing(allowance_world, change) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription

    view = _repeat_writes_nothing(world, tenant, lambda: world.terms(tenant, **change))

    assert view == opened


def test_changing_terms_after_the_next_period_is_charged_leaves_both_periods(
    allowance_world,
) -> None:
    """下一期已提前收费：两期都是收费当时的快照，新条款要等再下一期。"""
    world = allowance_world
    tenant = _funded(world)
    _two_periods(world, tenant)
    before = _state(world, tenant)

    view = world.terms(tenant, fee="45", allowance="20")

    assert (view.monthly_fee, view.allowance_amount) == (Decimal(45), Decimal(20))
    after = _state(world, tenant)
    assert after["period_rows"] == before["period_rows"]
    _same_except(before, after, "audits", "subscription_rows")


def test_changing_terms_when_past_due_keeps_it_past_due(allowance_world) -> None:
    """欠费时也能改：恢复那一期按新条款收（由扫描断言），订阅仍是 `PAST_DUE`。"""
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.make_past_due(opened.subscription_id, ENDS)
    world.clock.now = ENDS + DAY
    before = _state(world, tenant)

    view = world.terms(tenant, fee="20")

    assert (view.status, view.monthly_fee, view.allowance_amount) == (
        SubscriptionStatus.PAST_DUE,
        Decimal(20),
        ALLOWANCE,
    )
    assert (view.past_due_at, view.ended_at, view.allowance_available) == (ENDS, None, False)
    after = _state(world, tenant)
    _same_except(before, after, "audits", "subscription_rows")
    assert world.subscription_audits()[-1].action is AuditAction.SUBSCRIPTION_TERMS_CHANGED


# --- §2.5 的作用对象与错误码 --------------------------------------------------------------


def _act(world: AllowanceWorld, tenant, action: str) -> SubscriptionView:
    if action == "terms":
        return world.terms(tenant, fee="40")
    if action == "cancel":
        return world.cancel(tenant)
    return world.withdraw(tenant)


ACTIONS = ["terms", "cancel", "withdraw"]


@pytest.mark.parametrize("action", ACTIONS)
def test_a_project_that_never_had_a_subscription_is_404(allowance_world, action) -> None:
    world = allowance_world
    tenant = _funded(world)
    before = _state(world, tenant)

    with pytest.raises(SubscriptionNotFound) as raised:
        _act(world, tenant, action)

    assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_NOT_FOUND", 404)
    assert _state(world, tenant) == before


@pytest.mark.parametrize("action", ACTIONS)
def test_a_project_whose_subscriptions_all_ended_is_409(allowance_world, action) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.subscribe(
        tenant, PeriodSpec(T0 - 60 * DAY, T0 - 30 * DAY, ALLOWANCE), status=SubscriptionStatus.ENDED
    )
    before = _state(world, tenant)

    with _writes(world) as writes, pytest.raises(SubscriptionEnded) as raised:
        _act(world, tenant, action)

    assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_ENDED", 409)
    assert writes == []
    assert _state(world, tenant) == before


@pytest.mark.parametrize("action", ACTIONS)
def test_another_project_of_the_customer_is_not_the_subscribed_one(allowance_world, action) -> None:
    """同一客户的另一个项目没有订阅：404，订阅的那个项目不受影响（INV-8）。"""
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    crm = world.project(tenant.public_id, "CRM")
    before = _state(world, tenant)

    with pytest.raises(SubscriptionNotFound):
        _act(world, crm, action)

    assert _state(world, tenant) == before


@pytest.mark.parametrize("action", ACTIONS)
def test_an_unknown_customer_or_someone_elses_project_is_404(allowance_world, action) -> None:
    world = allowance_world
    tenant = _funded(world)
    other = _funded(world)
    world.open(tenant)
    before = _state(world, tenant)

    unknown = Tenancy("00000000-0000-4000-8000-000000000000", 0, 0, 0, tenant.project_public_id)
    with pytest.raises(CustomerNotFound):
        _act(world, unknown, action)
    elsewhere = Tenancy(other.public_id, other.id, 0, 0, tenant.project_public_id)
    with pytest.raises(ProjectNotFound):
        _act(world, elsewhere, action)

    assert _state(world, tenant) == before


@pytest.mark.parametrize(
    ("action", "options", "fields"),
    [
        ("terms", {}, ("monthly_fee", "allowance_amount")),
        ("terms", {"fee": "-0.01"}, ("monthly_fee",)),
        ("terms", {"fee": "0.000000001"}, ("monthly_fee",)),
        ("terms", {"fee": "1000000000000"}, ("monthly_fee",)),
        ("terms", {"allowance": "0"}, ("allowance_amount",)),
        ("terms", {"allowance": "-1"}, ("allowance_amount",)),
        ("terms", {"fee": "40", "reason": "   "}, ("reason",)),
        ("cancel", {"reason": ""}, ("reason",)),
        ("cancel", {"reason": "x" * 256}, ("reason",)),
        ("withdraw", {"reason": "  "}, ("reason",)),
    ],
)
def test_an_invalid_request_is_422_and_names_the_field(
    allowance_world, action, options, fields
) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    world.cancel(tenant)
    before = _state(world, tenant)
    act = {"terms": world.terms, "cancel": world.cancel, "withdraw": world.withdraw}[action]

    with _writes(world) as writes, pytest.raises(SubscriptionRequestInvalid) as raised:
        act(tenant, **options)

    assert (raised.value.code, raised.value.http_status) == ("VALIDATION_ERROR", 422)
    for field in fields:
        assert field in raised.value.message
    assert writes == []
    assert _state(world, tenant) == before


def test_a_float_fee_is_422(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)

    before = _state(world, tenant)

    with pytest.raises(SubscriptionRequestInvalid):
        change_terms(
            world.factory,
            actor=world.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            monthly_fee=40.0,  # type: ignore[arg-type]
            allowance_amount=None,
            reason=CHANGE_REASON,
            context=OPEN_CONTEXT,
            clock=world.clock,
        )

    assert _state(world, tenant) == before


@pytest.mark.parametrize("action", ACTIONS)
def test_only_an_admin_with_an_id_may_change(allowance_world, action) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    anonymous = User(role=UserRole.ADMIN, status=UserStatus.ACTIVE)
    readonly = User(id=world.admin.id, role=UserRole.ADMIN_READONLY, status=UserStatus.ACTIVE)
    before = _state(world, tenant)
    act = {"terms": world.terms, "cancel": world.cancel, "withdraw": world.withdraw}[action]
    options: dict[str, Any] = {"fee": "40"} if action == "terms" else {}

    with pytest.raises(ValueError, match="actor"):
        act(tenant, actor=anonymous, **options)
    with pytest.raises(PermissionError):
        act(tenant, actor=readonly, **options)

    assert _state(world, tenant) == before


# --- 事务中途失败 --------------------------------------------------------------------------


class Injected(Exception):
    """A failure injected right after one write of the change transaction."""


@pytest.mark.parametrize(
    "prefix",
    ["update project_subscriptions", "insert into audit_logs", "insert into domain_outbox"],
)
def test_a_failure_after_any_write_of_a_past_due_cancel_rolls_back(allowance_world, prefix) -> None:
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant).subscription
    world.make_past_due(opened.subscription_id, ENDS)
    world.clock.now = ENDS + DAY
    before = _state(world, tenant)
    engine = world.factory.kw["bind"]
    seen = {"count": 0}

    def fail_after(_conn, _cursor, statement, *_rest) -> None:
        if " ".join(statement.replace("`", "").lower().split()).startswith(prefix):
            seen["count"] += 1
            raise Injected(prefix)

    event.listen(engine, "after_cursor_execute", fail_after)
    try:
        with pytest.raises(Injected):
            world.cancel(tenant)
    finally:
        event.remove(engine, "after_cursor_execute", fail_after)

    assert seen["count"] == 1
    assert _state(world, tenant) == before

    view = world.cancel(tenant)

    assert view.status is SubscriptionStatus.ENDED
    after = _state(world, tenant)
    assert (after["audits"], after["outbox"]) == (before["audits"] + 1, before["outbox"] + 1)


# --- 加锁次序（只在真 MySQL 上） ---------------------------------------------------------


def _run(outcomes: dict[str, object], action: Callable[[], object]) -> threading.Thread:
    def run() -> None:
        try:
            outcomes["result"] = action()
        except BaseException as error:  # reported by the assertions
            outcomes["result"] = error

    return threading.Thread(target=run, name="change")


def _wait_until_waiting_on(world: AllowanceWorld, table: str) -> None:
    engine = world.factory.kw["bind"]
    deadline = time.monotonic() + LOCK_WAIT_LIMIT_SECONDS
    with engine.connect() as connection:
        while True:
            waiting = connection.execute(_WAITERS_ON_TABLE, {"table_name": table}).scalar_one()
            connection.rollback()
            if waiting:
                return
            assert time.monotonic() < deadline, f"nobody was seen waiting on {table}"
            time.sleep(POLL_SECONDS)


def _join(thread: threading.Thread) -> None:
    if thread.ident is not None:
        thread.join(JOIN_SECONDS)
        assert not thread.is_alive(), f"{thread.name} did not finish"


def test_the_subscription_is_locked_before_the_wallet(allowance_mysql_world) -> None:
    """取消停在钱包锁上时，订阅行已在它手里：别人 `NOWAIT` 拿不到（订阅 → 钱包）。"""
    world = allowance_mysql_world
    tenant = _funded(world)
    world.open(tenant)
    [row] = world.subscriptions_of(tenant)
    outcomes: dict[str, object] = {}
    thread = _run(outcomes, lambda: world.cancel(tenant))

    holder = world.factory()
    try:
        assert wallet_repository.lock_wallet(holder, tenant.id) is not None
        thread.start()
        _wait_until_waiting_on(world, "wallets")
        with world.factory() as probe:
            with pytest.raises(OperationalError):
                probe.execute(
                    text("SELECT id FROM project_subscriptions WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": row.id},
                )
            probe.rollback()
    finally:
        holder.rollback()
        holder.close()
        _join(thread)

    view = outcomes["result"]
    assert isinstance(view, SubscriptionView), view
    assert view.cancel_at_period_end is True


def test_a_cancel_waiting_on_the_subscription_sees_the_committed_row(
    allowance_mysql_world,
) -> None:
    """另一个事务（如扫描）先锁住订阅行：取消等在它上面，拿到时读到的是已提交的值。"""
    world = allowance_mysql_world
    tenant = _funded(world)
    world.open(tenant)
    outcomes: dict[str, object] = {}
    thread = _run(outcomes, lambda: world.cancel(tenant))

    holder = world.factory()
    try:
        locked = subscription_repository.lock_open_subscription(
            holder, tenant.id, tenant.project_id
        )
        assert locked is not None
        thread.start()
        _wait_until_waiting_on(world, "project_subscriptions")
        locked.allowance_amount = Decimal(15)
        holder.commit()
    finally:
        holder.rollback()
        holder.close()
        _join(thread)

    view = outcomes["result"]
    assert isinstance(view, SubscriptionView), view
    assert (view.cancel_at_period_end, view.allowance_amount) == (True, Decimal(15))


def test_a_cancel_waiting_while_the_subscription_is_ended_is_409(allowance_mysql_world) -> None:
    """等锁期间对方把订阅结束了：拿到锁之后不是未结束的那份，409 `SUBSCRIPTION_ENDED`、不写库。"""
    world = allowance_mysql_world
    tenant = _funded(world)
    world.open(tenant)
    outcomes: dict[str, object] = {}
    thread = _run(outcomes, lambda: world.cancel(tenant))

    holder = world.factory()
    try:
        locked = subscription_repository.lock_open_subscription(
            holder, tenant.id, tenant.project_id
        )
        assert locked is not None
        thread.start()
        _wait_until_waiting_on(world, "project_subscriptions")
        locked.status = SubscriptionStatus.ENDED
        locked.allowance_available = False
        locked.next_charge_at = None
        locked.ended_at = T0
        holder.commit()
    finally:
        holder.rollback()
        holder.close()
        _join(thread)
    settled = _state(world, tenant)

    assert isinstance(outcomes["result"], SubscriptionEnded), outcomes["result"]
    [row] = world.subscriptions_of(tenant)
    assert (row.status, bool(row.cancel_at_period_end)) == (SubscriptionStatus.ENDED, False)
    # 只有开通的两条审计；取消什么都没写。
    assert settled["audits"] == 2
