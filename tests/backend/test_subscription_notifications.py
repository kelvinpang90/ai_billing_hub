"""Subscription notices and the per-project suspension rule (gate #952 v9 §2.6, AIH-TASK-319).

S8：消费事件、判定、写门户通知与邮件行（AIH-TASK-319），以及八种新类型的邮件（AIH-TASK-320）。
设计 §7 在这里覆盖的行：

- **多项目通知**：钱包归零，两个项目都有额度 / 只有一个有 / 都没有：不发、
  `SUSPENDED_PARTIAL`、与现在相同；充值复机同样三种；
- **通知并发：先无额度**、**通知并发：先停机**：真 MySQL 上让后到的一方停在钱包锁上（顺序版两库
  各一遍）；
- **结束后的停机通知**：订阅已结束，之后钱包由正变 ≤ 0：照常 `SUSPENDED`；
- **重复消费**：停机事件第一次消费失败、其间额度又变化，再消费：通知不增加、内容不变；
- **通知类型**：六种项目通知各产生一次，余额为正、为 0 各一次：类型、项目、余额正确，门户一条、
  邮件一封（经真实 `EmailAdapter` 与记录型假 transport 发出，再投一遍不重发）；
  两个 `_PARTIAL` 各一封、不写项目名称；项目名称的空白在 payload 里压好；
- **低余额邮件**（§2.6）：没有订阅、有启用且有额度的项目、有额度的项目已停用三种：只有第二种多
  `has_allowance` 与那一句，其余逐字与改动前相同；
- **月费为 0 的恢复**：钱包为 0、为 −0.50 各一次：立即放行，一条 `ALLOWANCE_RESTORED`，钱包不变、
  没有账本行；
- **额度用完且余额为 0**：最后一次用量用完额度：恰好一条 `ALLOWANCE_EXHAUSTED`，余额 0（AI 已停）。

规则本身（纯函数）另有不碰数据库的用例：`allowance_available` 与 `status_version` 同时有值、同时为
null（欠费后结束）、只有一个为 null 三种，`notice` 未知或缺键，停机事件的三种入参与 `status_version`
的写法。没有订阅的客户由 test_notification_delivery.py 的现有用例覆盖。

集成用例在 SQLite 与真 MySQL 上各一遍（conftest 注册的 `allowance_world`），并发用例只在真 MySQL 上
（`allowance_mysql_world`）；没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip —— **skip 不是
pass**，CI 设了它。「对方确实在等行锁」查 `performance_schema.data_lock_waits`。时间一律由世界的
冻结时钟注入，没有固定 sleep（轮询等锁的间隔除外）。金额都是二进制精确的小数
（见 test_usage_billing）。
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Final

import pytest
from sqlalchemy import select, text, update
from subscription_world import DAY, AllowanceWorld
from test_notification_email import BASE_URL, EXPECTED, SUBSCRIPTION_EXPECTED, FakeTransport
from test_usage_billing import MAX_ATTEMPTS, T0

from app.core.config import Settings
from app.core.notification_adapter import EmailAdapter
from app.models.auth import DomainOutbox, OutboxStatus
from app.models.notifications import PROJECT_NOTIFICATION_TYPES, Notification, NotificationType
from app.models.subscriptions import SubscriptionStatus
from app.models.tenancy import EffectiveStatus, IntegrationStatus, Project
from app.repositories.wallet import (
    AGGREGATE_TENANT,
    EVENT_BILLING_STATUS_CHANGED,
    EVENT_LOW_BALANCE,
)
from app.services import subscription_sweep, usage_billing
from app.services.auth import utc_now
from app.services.notifications import (
    AllowanceCoverage,
    InvalidPayload,
    NoNotification,
    NotificationDraft,
    notification_for,
)
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED
from app.services.subscription_rules import ScanAction
from app.services.subscription_sweep import scan_subscription
from app.services.usage_billing import Claim, Outcome
from app.tasks import outbox as outbox_task

HOUR = dt.timedelta(hours=1)
ZERO = Decimal(0)
HALF = Decimal("0.5")
# 开通在 T0：第 1 期到 10 月 29 日 08:30（UTC），提前 24 小时收第 2 期
# （同 test_subscription_sweep）。
ENDS = dt.datetime(2026, 10, 29, 8, 30, 0)
NEXT_CHARGE = ENDS - DAY
# publish_audio_fixed_myr：每秒 MYR 0.0625。8 秒 = 0.5（恰好一份额度），16 秒 = 1.0。
EXACT_SECONDS = "8"
DOUBLE_SECONDS = "16"

SUSPENDED = NotificationType.SUSPENDED
REACTIVATED = NotificationType.REACTIVATED
SUSPENDED_PARTIAL = NotificationType.SUSPENDED_PARTIAL
REACTIVATED_PARTIAL = NotificationType.REACTIVATED_PARTIAL
EXHAUSTED = NotificationType.ALLOWANCE_EXHAUSTED
RESTORED = NotificationType.ALLOWANCE_RESTORED
ENDED = NotificationType.SUBSCRIPTION_ENDED

ZERO_UUID = "00000000-0000-0000-0000-000000000000"
PROJECT_UUID = "11111111-1111-4111-8111-111111111111"
# 通知邮件 payload 的六个基本键（设计闸门 #559 v2 §2）。
EMAIL_KEYS: Final = frozenset(
    {"to", "company_name", "notification_type", "balance", "threshold", "occurred_at"}
)

# 某个表上有人在等行锁（与 test_subscription_sweep_concurrency.py 同一条查询）。
_WAITERS_ON_TABLE: Final = text(
    "SELECT COUNT(DISTINCT w.REQUESTING_THREAD_ID) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = :table_name"
)
LOCK_WAIT_LIMIT_SECONDS: Final = 20.0
POLL_SECONDS: Final = 0.05
GATE_SECONDS: Final = 30.0
JOIN_SECONDS: Final = 60.0


# --- 规则：纯函数，不碰数据库（unit） ----------------------------------------------------------

NOW = dt.datetime(2026, 10, 27, 5, 12, 9)

# 写入方 `add_subscription_changed` 的两种形状：改了公布值（两个键有值）与没改（两个键为 null）。
CHANGED = {
    "notice": "ALLOWANCE_EXHAUSTED",
    "project_id": PROJECT_UUID,
    "allowance_available": False,
    "balance": "12.50000000",
    "status_version": 7,
}
UNPUBLISHED = {
    **CHANGED,
    "notice": "SUBSCRIPTION_ENDED",
    "allowance_available": None,
    "status_version": None,
}
# 钱包写的停机事件（app/repositories/wallet.py）。
STATUS = {
    "billing_status": "SUSPENDED",
    "billing_mode": "PREPAID",
    "effective_status": "SUSPENDED",
    "status_version": 4,
    "reason": "BALANCE_NON_POSITIVE",
    "balance": "0.00000000",
    "wallet_transaction": ZERO_UUID,
}


def _without(payload: dict[str, object], key: str) -> dict[str, object]:
    return {name: value for name, value in payload.items() if name != key}


def rule(
    event_type: str,
    payload: object,
    coverage: AllowanceCoverage = AllowanceCoverage.NONE,
):
    return notification_for(
        event_type=event_type,
        aggregate_type=AGGREGATE_TENANT,
        payload_json=json.dumps(payload),
        created_at=NOW,
        allowance_coverage=coverage,
    )


@pytest.mark.parametrize("notice", [kind.value for kind in PROJECT_NOTIFICATION_TYPES])
def test_each_notice_becomes_a_draft_for_its_project(notice: str) -> None:
    assert rule(EVENT_SUBSCRIPTION_CHANGED, {**CHANGED, "notice": notice}) == NotificationDraft(
        NotificationType(notice), Decimal("12.5"), None, NOW, PROJECT_UUID
    )


def test_a_null_notice_makes_no_notification() -> None:
    assert rule(EVENT_SUBSCRIPTION_CHANGED, {**CHANGED, "notice": None}) == NoNotification()
    assert rule(EVENT_SUBSCRIPTION_CHANGED, {**UNPUBLISHED, "notice": None}) == NoNotification()


@pytest.mark.parametrize(
    ("available", "version"),
    [(False, 7), (True, 3), (None, None)],
    ids=["both-set", "both-set-true", "both-null-ended-from-past-due"],
)
def test_the_two_published_keys_set_together_or_both_null_are_valid(available, version) -> None:
    """§2.6：两个键同时有值或同时为 null，与 `notice` 是哪一种无关。欠费后结束是同时为 null。"""
    payload = {
        **CHANGED,
        "notice": "SUBSCRIPTION_ENDED",
        "allowance_available": available,
        "status_version": version,
    }

    assert rule(EVENT_SUBSCRIPTION_CHANGED, payload) == NotificationDraft(
        ENDED, Decimal("12.5"), None, NOW, PROJECT_UUID
    )


SUBSCRIPTION_INVALID = {
    "only-version-null": {**CHANGED, "status_version": None},
    "only-allowance-null": {**CHANGED, "allowance_available": None},
    # 先校验、再分类：`notice` 为 null 也不放过。
    "only-one-null-without-notice": {**CHANGED, "notice": None, "status_version": None},
    "missing-notice": _without(CHANGED, "notice"),
    "missing-project": _without(CHANGED, "project_id"),
    "missing-balance": _without(CHANGED, "balance"),
    "missing-allowance": _without(CHANGED, "allowance_available"),
    "missing-version": _without(CHANGED, "status_version"),
    "unknown-notice": {**CHANGED, "notice": "ALLOWANCE_GONE"},
    "partial-notice": {**CHANGED, "notice": "SUSPENDED_PARTIAL"},
    "old-type-notice": {**CHANGED, "notice": "SUSPENDED"},
    "number-notice": {**CHANGED, "notice": 1},
    "empty-project": {**CHANGED, "project_id": ""},
    "number-project": {**CHANGED, "project_id": 5},
    "exponent-balance": {**CHANGED, "balance": "1e3"},
    "number-allowance": {**CHANGED, "allowance_available": 0},
    "zero-version": {**CHANGED, "status_version": 0},
    "text-version": {**CHANGED, "status_version": "7"},
    "boolean-version": {**CHANGED, "status_version": True},
}


@pytest.mark.parametrize("case", list(SUBSCRIPTION_INVALID))
def test_the_rule_rejects_an_invalid_subscription_payload(case: str) -> None:
    assert isinstance(rule(EVENT_SUBSCRIPTION_CHANGED, SUBSCRIPTION_INVALID[case]), InvalidPayload)


def test_a_subscription_event_that_is_not_a_tenant_aggregate_is_invalid() -> None:
    outcome = notification_for(
        event_type=EVENT_SUBSCRIPTION_CHANGED,
        aggregate_type="users",
        payload_json=json.dumps(CHANGED),
        created_at=NOW,
        allowance_coverage=AllowanceCoverage.NONE,
    )
    assert isinstance(outcome, InvalidPayload)


@pytest.mark.parametrize(
    ("status", "coverage", "expected"),
    [
        ("SUSPENDED", AllowanceCoverage.ALL, None),
        ("SUSPENDED", AllowanceCoverage.SOME, SUSPENDED_PARTIAL),
        ("SUSPENDED", AllowanceCoverage.NONE, SUSPENDED),
        ("ACTIVE", AllowanceCoverage.ALL, None),
        ("ACTIVE", AllowanceCoverage.SOME, REACTIVATED_PARTIAL),
        ("ACTIVE", AllowanceCoverage.NONE, REACTIVATED),
    ],
)
def test_a_billing_status_event_follows_the_coverage(status, coverage, expected) -> None:
    """§2.6：全部有额度不出；部分有额度出 `_PARTIAL`（没有单一项目）；没有与现在相同。"""
    payload = {**STATUS, "billing_status": status, "balance": "3.25000000"}

    outcome = rule(EVENT_BILLING_STATUS_CHANGED, payload, coverage)

    if expected is None:
        assert outcome == NoNotification()
    else:
        assert outcome == NotificationDraft(expected, Decimal("3.25"), None, NOW, None)


@pytest.mark.parametrize("version", [0, -1, "4", True, None, 4.0])
def test_a_billing_status_event_with_a_bad_status_version_is_invalid(version) -> None:
    """有这个键但不是正整数：按现有的无效事件处理，内部计量客户也一样。"""
    payload = {**STATUS, "status_version": version}
    assert isinstance(rule(EVENT_BILLING_STATUS_CHANGED, payload), InvalidPayload)
    internal = {**payload, "billing_mode": "INTERNAL_METERED_ONLY"}
    assert isinstance(rule(EVENT_BILLING_STATUS_CHANGED, internal), InvalidPayload)


def test_an_internal_metered_tenant_makes_no_notification_whatever_the_coverage() -> None:
    internal = {**STATUS, "billing_mode": "INTERNAL_METERED_ONLY"}
    for coverage in AllowanceCoverage:
        assert rule(EVENT_BILLING_STATUS_CHANGED, internal, coverage) == NoNotification()


# --- 集成：世界与帮手 ---------------------------------------------------------------------------


@pytest.fixture
def world(allowance_world: AllowanceWorld, monkeypatch) -> AllowanceWorld:
    """SQLite and a real MySQL, with the outbox task wired to the same database."""
    allowance_world.wire_outbox(monkeypatch)
    return allowance_world


@pytest.fixture
def notice_mysql_world(allowance_mysql_world: AllowanceWorld, monkeypatch) -> AllowanceWorld:
    """A real MySQL only, wired the same way."""
    allowance_mysql_world.wire_outbox(monkeypatch)
    return allowance_mysql_world


def _kinds(notices: list[Notification]) -> list[tuple[NotificationType, int | None, Decimal]]:
    return [(notice.notification_type, notice.project_id, notice.balance) for notice in notices]


def _add_event(world: AllowanceWorld, tenant, event_type: str, payload: dict[str, Any]) -> int:
    with world.factory() as session:
        row = DomainOutbox(
            event_type=event_type,
            aggregate_type=AGGREGATE_TENANT,
            aggregate_id=tenant.public_id,
            payload_json=json.dumps(payload, sort_keys=True),
            status=OutboxStatus.PENDING,
            attempt_count=0,
            next_retry_at=T0,
            created_at=T0,
        )
        session.add(row)
        session.commit()
        return int(row.id)


def _outbox_row(world: AllowanceWorld, outbox_id: int) -> DomainOutbox:
    with world.factory() as session:
        row = session.get(DomainOutbox, outbox_id)
        assert row is not None
        session.expunge(row)
        return row


def _period_id(world: AllowanceWorld, subscription_id: str) -> int:
    [period] = world.periods_of(subscription_id)
    return int(period.id)


# --- 多项目通知 -----------------------------------------------------------------------------


@pytest.mark.parametrize("subscribed", ["both", "one", "none"])
def test_suspension_and_reactivation_follow_the_enabled_projects(world, subscribed) -> None:
    """§7「多项目通知」：钱包归零与充值复机，各三种。

    两个项目都有额度：不发；只有一个有：`SUSPENDED_PARTIAL` / `REACTIVATED_PARTIAL`，没有项目，
    各一行邮件行（payload 不带项目名称）；
    都没有：`SUSPENDED` / `REACTIVATED`，与现在相同（各一行邮件行）。
    """
    chatbot = world.tenant()
    crm = world.project(chatbot.public_id, "CRM")
    # 新客户是 SUSPENDED：充值写一条复机事件（没有额度历史，与现在相同），先结算掉。
    world.fund(chatbot, {"both": "60", "one": "30", "none": "10"}[subscribed])
    assert world.deliver_notices(chatbot) == ["notified"]
    mark = world.last_outbox_id()
    world.clock.now = T0
    if subscribed in ("both", "one"):
        world.open(chatbot)
    if subscribed == "both":
        world.open(crm)
    if subscribed == "none":
        world.debit(chatbot, "10")
    assert world.balance(chatbot) == ZERO

    # 开通写一条 `notice` 为 null 的订阅事件（钱包为正，不是「AI 已恢复」）；扣月费的那次开通
    # 在同一事务里写停机事件。
    suspending = {
        "both": ["no-notification", "no-notification", "no-notification"],
        "one": ["no-notification", "notified"],
        "none": ["notified"],
    }[subscribed]
    assert world.deliver_notices(chatbot, after=mark) == suspending
    suspended = world.notices(chatbot, after=mark)
    middle = world.last_outbox_id()
    world.fund(chatbot, "5")
    reactivating = ["no-notification"] if subscribed == "both" else ["notified"]
    assert world.deliver_notices(chatbot, after=middle) == reactivating
    reactivated = world.notices(chatbot, after=middle)

    if subscribed == "both":
        assert (suspended, reactivated) == ([], [])
    elif subscribed == "one":
        assert _kinds(suspended) == [(SUSPENDED_PARTIAL, None, ZERO)]
        assert _kinds(reactivated) == [(REACTIVATED_PARTIAL, None, Decimal(5))]
        emails = world.notification_emails(suspended + reactivated)
        assert [email["notification_type"] for email in emails] == [
            "SUSPENDED_PARTIAL",
            "REACTIVATED_PARTIAL",
        ]
        assert all(set(email) == EMAIL_KEYS for email in emails)
    else:
        assert _kinds(suspended) == [(SUSPENDED, None, ZERO)]
        assert _kinds(reactivated) == [(REACTIVATED, None, Decimal(5))]
        emails = world.notification_emails(suspended + reactivated)
        assert [email["notification_type"] for email in emails] == ["SUSPENDED", "REACTIVATED"]
    # 停机与复机事件都已结算，不论出没出通知（连同标记之前的那条复机事件）。
    assert world.outbox_statuses(chatbot, EVENT_BILLING_STATUS_CHANGED) == [OutboxStatus.SENT] * 3


def test_a_disabled_project_does_not_count(world) -> None:
    """只看启用的项目：有额度的 Chatbot 加一个停用的 CRM 算「全部有额度」，不发；只剩停用的项目时
    「没有启用的项目」，与现在相同。"""
    chatbot = world.tenant()
    crm = world.project(chatbot.public_id, "CRM")
    world.set_project_status(crm, IntegrationStatus.DISABLED)
    world.fund(chatbot, "30")
    mark = world.last_outbox_id()
    world.clock.now = T0
    world.open(chatbot)

    world.deliver_notices(chatbot, after=mark)
    assert world.notices(chatbot, after=mark) == []

    world.set_project_status(chatbot, IntegrationStatus.DISABLED)
    mark = world.last_outbox_id()
    world.fund(chatbot, "5")
    world.debit(chatbot, "5")
    world.deliver_notices(chatbot, after=mark)
    assert [notice.notification_type for notice in world.notices(chatbot, after=mark)] == [
        REACTIVATED,
        SUSPENDED,
    ]


def test_only_history_before_the_event_version_counts(world) -> None:
    """版本**小于** v 的最后一行：与事件同一版本的历史行不算；没有 `status_version` 的旧行按没有
    额度处理。"""
    tenant = world.tenant()
    world.fund(tenant, "100")
    world.clock.now = T0
    world.open(tenant)
    [(version, available)] = world.allowance_changes(tenant)
    assert available is True
    mark = world.last_outbox_id()
    same = _add_event(
        world, tenant, EVENT_BILLING_STATUS_CHANGED, {**STATUS, "status_version": version}
    )
    after = _add_event(
        world, tenant, EVENT_BILLING_STATUS_CHANGED, {**STATUS, "status_version": version + 1}
    )
    legacy = _add_event(
        world, tenant, EVENT_BILLING_STATUS_CHANGED, _without(STATUS, "status_version")
    )

    assert world.deliver_notices(tenant, after=mark) == ["notified", "no-notification", "notified"]

    assert [
        (n.source_outbox_id, n.notification_type) for n in world.notices(tenant, after=mark)
    ] == [
        (same, SUSPENDED),
        (legacy, SUSPENDED),
    ]
    assert _outbox_row(world, after).status is OutboxStatus.SENT


# --- 通知并发：两种次序 -----------------------------------------------------------------------


def _short_funded(world: AllowanceWorld, funds: str):
    """Audio prices, a tenant funded with `funds`, a subscription with an allowance of 0.5 opened
    at T0 (fee 30). Returns the tenant, the subscription's public_id and the mark after funding."""
    world.publish_audio_fixed_myr()
    tenant = world.tenant()
    world.fund(tenant, funds)
    mark = world.last_outbox_id()
    world.clock.now = T0
    opened = world.open(tenant, allowance=HALF)
    return tenant, opened.subscription.subscription_id, mark


def _subscription_row_id(world: AllowanceWorld, tenant) -> int:
    [row] = world.subscriptions_of(tenant)
    return int(row.id)


def test_allowance_gone_first_then_suspension(world) -> None:
    """§7「通知并发：先无额度」的顺序版：扫描先公布「无额度」（余额 0.5），之后用量把钱包扣到 0：
    依次为「之后从钱包扣」与「服务已暂停」，各一条。"""
    tenant, _sid, mark = _short_funded(world, "30.5")
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + HOUR)
    assert world.bill(T0 + 2 * HOUR).outcomes == {Outcome.PROCESSED: 1}
    world.sweep(T0 + 3 * HOUR)
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + 3 * HOUR)
    assert world.bill(T0 + 4 * HOUR).outcomes == {Outcome.PROCESSED: 1}

    world.deliver_notices(tenant, after=mark)

    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(EXHAUSTED, tenant.project_id, HALF), (SUSPENDED, None, ZERO)]
    assert [email["notification_type"] for email in world.notification_emails(notices)] == [
        "ALLOWANCE_EXHAUSTED",
        "SUSPENDED",
    ]


def test_suspension_first_then_allowance_gone(world) -> None:
    """§7「通知并发：先停机」的顺序版：用量先把钱包扣到 −0.25（停机），扫描再公布「无额度」，停机
    事件最后才消费：只有一条「AI 已停，请充值」。"""
    tenant, _sid, mark = _short_funded(world, "30.25")
    world.event(tenant, seconds=DOUBLE_SECONDS, occurred_at=T0 + HOUR)
    assert world.bill(T0 + 2 * HOUR).outcomes == {Outcome.PROCESSED: 1}
    world.sweep(T0 + 3 * HOUR)

    world.deliver_notices(tenant, after=mark, event_type=EVENT_SUBSCRIPTION_CHANGED)
    assert world.deliver_notices(tenant, after=mark, event_type=EVENT_BILLING_STATUS_CHANGED) == [
        "no-notification"
    ]

    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(EXHAUSTED, tenant.project_id, Decimal("-0.25"))]
    [email] = world.notification_emails(notices)
    assert (email["notification_type"], email["balance"]) == ("ALLOWANCE_EXHAUSTED", "-0.25000000")


class Gate:
    """The first caller of the wrapped function waits here until `release()`."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.released = threading.Event()
        self._fired = False
        self._lock = threading.Lock()

    def wrap(self, real: Callable[..., Any], *, after: bool = False) -> Callable[..., Any]:
        def gated(*args: Any, **kwargs: Any) -> Any:
            if after:
                result = real(*args, **kwargs)
                self._hold_once()
                return result
            self._hold_once()
            return real(*args, **kwargs)

        return gated

    def _hold_once(self) -> None:
        with self._lock:
            first = not self._fired
            self._fired = True
        if first:
            self.reached.set()
            assert self.released.wait(GATE_SECONDS), "nobody released the gate"

    def wait_reached(self) -> None:
        assert self.reached.wait(GATE_SECONDS), "never reached the gate"


def _run(outcomes: dict[str, object], name: str, action: Callable[[], object]) -> threading.Thread:
    def run() -> None:
        try:
            outcomes[name] = action()
        except BaseException as error:  # reported by the assertions
            outcomes[name] = error

    return threading.Thread(target=run, name=name)


def _join(*threads: threading.Thread) -> None:
    for thread in threads:
        if thread.ident is not None:
            thread.join(JOIN_SECONDS)
            assert not thread.is_alive(), f"{thread.name} did not finish"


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


def _race(
    world: AllowanceWorld, monkeypatch, first: str, subscription_id: int, claim: Claim
) -> dict[str, object]:
    """The scan and the usage, `first` holding its locks until the other waits on the wallet.

    扫描停在 `_decide`（订阅、钱包、账期、租户、项目都已锁住）；用量停在 `lock_usable_periods`
    之后（钱包与账期都已锁住）。
    """
    gate = Gate()
    if first == "scan":
        monkeypatch.setattr(subscription_sweep, "_decide", gate.wrap(subscription_sweep._decide))
    else:
        locking = usage_billing.subscription_repository.lock_usable_periods
        monkeypatch.setattr(
            usage_billing.subscription_repository,
            "lock_usable_periods",
            gate.wrap(locking, after=True),
        )
    outcomes: dict[str, object] = {}
    scan = _run(
        outcomes,
        "scan",
        lambda: scan_subscription(world.factory, subscription_id, clock=world.clock),
    )
    usage = _run(
        outcomes,
        "usage",
        lambda: usage_billing.process_event(
            world.factory, claim, max_attempts=MAX_ATTEMPTS, clock=world.clock
        ),
    )
    holder, waiter = (scan, usage) if first == "scan" else (usage, scan)

    holder.start()
    try:
        gate.wait_reached()
        waiter.start()
        # 两边共有的第一把锁是钱包：后到的那个停在这里。
        _wait_until_waiting_on(world, "wallets")
    finally:
        gate.released.set()
        _join(holder, waiter)
    return outcomes


def test_concurrent_allowance_gone_first(notice_mysql_world, monkeypatch) -> None:
    """§7「通知并发：先无额度」（MySQL）：扫描先提交「无额度」；用量已建立旧快照、正等扫描持有的
    钱包锁，拿到后把钱包扣到 0。依次为「之后从钱包扣」「服务已暂停」，各一条。"""
    world = notice_mysql_world
    tenant, _sid, mark = _short_funded(world, "30.5")
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + HOUR)
    assert world.bill(T0 + 2 * HOUR).outcomes == {Outcome.PROCESSED: 1}
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + 3 * HOUR)
    [claim] = world.claim(T0 + 4 * HOUR)

    outcomes = _race(world, monkeypatch, "scan", _subscription_row_id(world, tenant), claim)

    assert outcomes == {"scan": ScanAction.UNCHANGED, "usage": Outcome.PROCESSED}, outcomes
    assert world.balance(tenant) == ZERO
    world.deliver_notices(tenant, after=mark)
    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(EXHAUSTED, tenant.project_id, HALF), (SUSPENDED, None, ZERO)]


def test_concurrent_suspension_first(notice_mysql_world, monkeypatch) -> None:
    """§7「通知并发：先停机」（MySQL）：用量先提交停机；扫描等钱包锁后公布「无额度」；停机事件
    最后才消费。只有一条「AI 已停，请充值」。"""
    world = notice_mysql_world
    tenant, _sid, mark = _short_funded(world, "30.25")
    world.event(tenant, seconds=DOUBLE_SECONDS, occurred_at=T0 + HOUR)
    [claim] = world.claim(T0 + 2 * HOUR)

    outcomes = _race(world, monkeypatch, "usage", _subscription_row_id(world, tenant), claim)

    assert outcomes == {"scan": ScanAction.UNCHANGED, "usage": Outcome.PROCESSED}, outcomes
    assert world.balance(tenant) == Decimal("-0.25")
    world.deliver_notices(tenant, after=mark, event_type=EVENT_SUBSCRIPTION_CHANGED)
    assert world.deliver_notices(tenant, after=mark, event_type=EVENT_BILLING_STATUS_CHANGED) == [
        "no-notification"
    ]
    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(EXHAUSTED, tenant.project_id, Decimal("-0.25"))]


# --- 结束后、重复消费 ---------------------------------------------------------------------------


def test_a_suspension_after_the_subscription_ended_is_sent_as_usual(world) -> None:
    """§7「结束后的停机通知」：取消的订阅到期 `ENDED`（余额 70，「之后从钱包扣」），之后钱包由正
    变 0：照常发「服务已暂停」。"""
    tenant = world.tenant()
    world.fund(tenant, "100")
    mark = world.last_outbox_id()
    world.clock.now = T0
    world.open(tenant)
    world.cancel(tenant)
    world.sweep(ENDS)
    [row] = world.subscriptions_of(tenant)
    assert row.status is SubscriptionStatus.ENDED
    world.debit(tenant, "70")

    world.deliver_notices(tenant, after=mark)

    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(ENDED, tenant.project_id, Decimal(70)), (SUSPENDED, None, ZERO)]
    assert [email["notification_type"] for email in world.notification_emails(notices)] == [
        "SUBSCRIPTION_ENDED",
        "SUSPENDED",
    ]


def test_consuming_a_suspension_again_after_the_allowance_changed_gives_the_same_notice(
    world, monkeypatch
) -> None:
    """§7「重复消费」：Chatbot 有额度、CRM 没有，钱包归零。第一次消费在插入通知后失败（回滚），
    其间 Chatbot 的额度用完、公布「无额度」；再消费仍是 `SUSPENDED_PARTIAL`，之后再投也不增加。"""
    chatbot = world.tenant()
    world.project(chatbot.public_id, "CRM")
    world.fund(chatbot, "30")
    mark = world.last_outbox_id()
    world.clock.now = T0
    opened = world.open(chatbot)
    real_insert = outbox_task._insert_notification

    def insert_then_fail(session, **kwargs):
        real_insert(session, **kwargs)
        raise RuntimeError("the connection dropped here")

    monkeypatch.setattr(outbox_task, "_insert_notification", insert_then_fail)
    assert world.deliver_notices(chatbot, after=mark, event_type=EVENT_BILLING_STATUS_CHANGED) == [
        "retry-later"
    ]
    assert world.notices(chatbot, after=mark) == []
    monkeypatch.setattr(outbox_task, "_insert_notification", real_insert)

    world.use_up(_period_id(world, opened.subscription.subscription_id), T0 + HOUR)
    world.sweep(T0 + 2 * HOUR)
    assert [available for _, available in world.allowance_changes(chatbot)] == [True, False]

    assert world.deliver_notices(chatbot, after=mark, event_type=EVENT_BILLING_STATUS_CHANGED) == [
        "notified"
    ]
    [first] = world.notices(chatbot, after=mark)
    assert _kinds([first]) == [(SUSPENDED_PARTIAL, None, ZERO)]
    # 已结算的行再投一次（Redis 重投、另一个 worker）：不再判定、不再插入。
    assert outbox_task.deliver(first.source_outbox_id) == "already-settled"

    world.deliver_notices(chatbot, after=mark)
    notices = world.notices(chatbot, after=mark)
    assert _kinds(notices) == [
        (SUSPENDED_PARTIAL, None, ZERO),
        (EXHAUSTED, chatbot.project_id, ZERO),
    ]
    assert notices[0].public_id == first.public_id


# --- 通知类型 -----------------------------------------------------------------------------------


def _project_notice(tenant, kind: NotificationType, balance: str) -> dict[str, object]:
    return {
        **UNPUBLISHED,
        "notice": kind.value,
        "project_id": tenant.project_public_id,
        "balance": balance,
    }


def _send_emails(world: AllowanceWorld, monkeypatch, notices: list[Notification]) -> list[Any]:
    """Deliver the email rows of these notices through a real `EmailAdapter`; what was sent.

    `wire_outbox` 不许建适配器、前端基址留空（通知类事件不需要）；发信这一步换成记录型假 transport
    与一个有基址的配置。每行投两遍：第二遍是 `already-settled`，不再发。
    """
    transport = FakeTransport()
    settings = Settings(
        frontend_base_url=BASE_URL, outbox_retry_base_seconds=60, outbox_max_attempts=3
    )
    monkeypatch.setattr(outbox_task, "get_settings", lambda: settings)
    monkeypatch.setattr(
        outbox_task, "build_adapter", lambda _channel, _settings: EmailAdapter(transport)
    )
    statement = (
        select(DomainOutbox.id)
        .where(
            DomainOutbox.event_type == outbox_task.EVENT_NOTIFICATION_EMAIL,
            DomainOutbox.aggregate_id.in_([notice.public_id for notice in notices]),
        )
        .order_by(DomainOutbox.id)
    )
    with world.factory() as session:
        ids = [int(outbox_id) for outbox_id in session.execute(statement).scalars()]
        session.execute(
            update(DomainOutbox)
            .where(DomainOutbox.id.in_(ids))
            .values(next_retry_at=utc_now() - dt.timedelta(minutes=1))
        )
        session.commit()
    assert [outbox_task.deliver(outbox_id) for outbox_id in ids] == ["sent"] * len(ids)
    assert [outbox_task.deliver(outbox_id) for outbox_id in ids] == ["already-settled"] * len(ids)
    return transport.sent


@pytest.mark.parametrize("balance", ["12.50000000", "0.00000000"], ids=["positive", "zero"])
def test_every_project_notice_becomes_one_notification_and_one_email(
    world, monkeypatch, balance
) -> None:
    """§7「通知类型」：六种项目通知各一次，余额为正、为 0 各一次：类型、项目与余额正确，门户一条、
    邮件一封（payload 带项目名称的快照）。两个 `_PARTIAL` 由多项目通知那几条用例产生。"""
    tenant = world.tenant()
    mark = world.last_outbox_id()
    ids = [
        _add_event(
            world, tenant, EVENT_SUBSCRIPTION_CHANGED, _project_notice(tenant, kind, balance)
        )
        for kind in PROJECT_NOTIFICATION_TYPES
    ]

    assert world.deliver_notices(tenant, after=mark) == ["notified"] * len(ids)

    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [
        (kind, tenant.project_id, Decimal(balance)) for kind in PROJECT_NOTIFICATION_TYPES
    ]
    assert [notice.source_outbox_id for notice in notices] == ids
    assert all(notice.threshold is None and notice.occurred_at == T0 for notice in notices)
    assert all(_outbox_row(world, outbox_id).status is OutboxStatus.SENT for outbox_id in ids)
    emails = world.notification_emails(notices)
    assert [email["notification_type"] for email in emails] == [
        kind.value for kind in PROJECT_NOTIFICATION_TYPES
    ]
    for email in emails:
        assert set(email) == EMAIL_KEYS | {"project_name"}
        assert (email["project_name"], email["balance"], email["threshold"]) == (
            "Chatbot",
            balance,
            None,
        )

    sent = _send_emails(world, monkeypatch, notices)

    case = "positive" if Decimal(balance) > 0 else "zero"
    assert len(sent) == len(notices)
    for email, kind in zip(sent, PROJECT_NOTIFICATION_TYPES, strict=True):
        subject, body = SUBSCRIPTION_EXPECTED[kind.value][case]
        assert email.subject == subject
        # 期望正文写的是「Customer Chatbot / Contoh Sdn Bhd」，这里的项目与公司名不同。
        assert email.body == body.replace("Customer Chatbot", "Chatbot").replace(
            "Contoh Sdn Bhd", "Fictional a Sdn Bhd"
        )


def test_a_partial_suspension_sends_one_email_without_a_project(world, monkeypatch) -> None:
    """两个 PARTIAL 类型：一条通知一封邮件，写「没有订阅额度的项目」，不写项目名称。"""
    chatbot = world.tenant()
    world.project(chatbot.public_id, "CRM")
    world.fund(chatbot, "30")
    mark = world.last_outbox_id()
    world.clock.now = T0
    world.open(chatbot)
    world.deliver_notices(chatbot, after=mark)
    middle = world.last_outbox_id()
    world.fund(chatbot, "5")
    world.deliver_notices(chatbot, after=middle)

    notices = world.notices(chatbot, after=mark)
    assert [notice.notification_type for notice in notices] == [
        SUSPENDED_PARTIAL,
        REACTIVATED_PARTIAL,
    ]
    sent = _send_emails(world, monkeypatch, notices)

    assert [email.subject for email in sent] == [
        SUBSCRIPTION_EXPECTED["SUSPENDED_PARTIAL"]["zero"][0],
        SUBSCRIPTION_EXPECTED["REACTIVATED_PARTIAL"]["positive"][0],
    ]
    for email in sent:
        assert "the projects without a subscription allowance" in email.body
        assert "Chatbot" not in email.body and "CRM" not in email.body


def test_the_project_name_snapshot_collapses_whitespace(world, monkeypatch) -> None:
    """§2.6：项目名称只放正文；连续空白与换行在写邮件 payload 时压成一个空格。"""
    tenant = world.tenant()
    with world.factory() as session:
        session.execute(
            update(Project)
            .where(Project.id == tenant.project_id)
            .values(name="  Customer \n\n\t Chatbot   v2 ")
        )
        session.commit()
    mark = world.last_outbox_id()
    _add_event(
        world,
        tenant,
        EVENT_SUBSCRIPTION_CHANGED,
        _project_notice(tenant, NotificationType.ALLOWANCE_WARNING, "12.50000000"),
    )

    assert world.deliver_notices(tenant, after=mark) == ["notified"]

    notices = world.notices(tenant, after=mark)
    [payload] = world.notification_emails(notices)
    assert payload["project_name"] == "Customer Chatbot v2"
    [email] = _send_emails(world, monkeypatch, notices)
    assert "Chatbot" not in email.subject
    assert email.body.startswith("The project Customer Chatbot v2 of the Acuven Billing account")


LOW_EVENT = {"balance": "45.00000000", "threshold": "50.00000000", "wallet_transaction": ZERO_UUID}


@pytest.mark.parametrize("allowance", ["none", "enabled", "disabled-project"])
def test_the_low_balance_email_mentions_the_allowance_only_for_an_enabled_project(
    world, monkeypatch, allowance
) -> None:
    """§2.6「低余额邮件」：客户有**启用的**项目已公布有额度时 payload 多 `has_allowance: true`，正文
    加一句；没有订阅、或有额度的项目已停用时，payload 与信都与改动前逐字相同。"""
    tenant = world.tenant()
    if allowance != "none":
        world.fund(tenant, "100")
        world.clock.now = T0
        world.open(tenant)
    if allowance == "disabled-project":
        world.set_project_status(tenant, IntegrationStatus.DISABLED)
    mark = world.last_outbox_id()
    _add_event(world, tenant, EVENT_LOW_BALANCE, LOW_EVENT)

    assert world.deliver_notices(tenant, after=mark) == ["notified"]

    notices = world.notices(tenant, after=mark)
    assert [notice.notification_type for notice in notices] == [NotificationType.LOW_BALANCE]
    [payload] = world.notification_emails(notices)
    if allowance == "enabled":
        assert set(payload) == EMAIL_KEYS | {"has_allowance"}
        assert payload["has_allowance"] is True
    else:
        assert set(payload) == EMAIL_KEYS
    [email] = _send_emails(world, monkeypatch, notices)
    assert email.subject == EXPECTED["LOW_BALANCE"][1]
    sentence = (
        "Projects with a subscription allowance can continue to be used until their allowance "
        "is used up. "
    )
    assert (sentence in email.body) is (allowance == "enabled")
    shown = (
        "The prepaid balance of the Acuven Billing account for Fictional a Sdn Bhd has fallen to "
        "RM 45.00, at or below your low-balance threshold of RM 50.00.\n"
        "\n"
        # 事件的 `created_at` 是 T0（2026-09-29 08:30 UTC）。
        "This was recorded at 2026-09-29 16:30 Malaysia time, UTC+8 (2026-09-29 08:30 UTC).\n"
        "\n"
        "AI services billed to this account are suspended when the balance reaches RM 0.00. "
        + (sentence if allowance == "enabled" else "")
        + "To top up, please contact your Acuven contact.\n"
        "\n"
        "You can check your balance in the customer portal:\n"
        "https://billing.example.com/portal/wallet"
    )
    assert email.body == shown


def test_a_null_notice_is_settled_without_a_notification(world) -> None:
    tenant = world.tenant()
    mark = world.last_outbox_id()
    payload = {**CHANGED, "notice": None, "project_id": tenant.project_public_id}
    outbox_id = _add_event(world, tenant, EVENT_SUBSCRIPTION_CHANGED, payload)

    assert world.deliver_notices(tenant, after=mark) == ["no-notification"]

    assert _outbox_row(world, outbox_id).status is OutboxStatus.SENT
    assert world.notices(tenant, after=mark) == []


@pytest.mark.parametrize("case", ["other-tenant", "unknown", "only-one-null"])
def test_a_subscription_event_that_cannot_be_placed_is_retried(world, case) -> None:
    """项目不属于这个客户（INV-8）、不存在，或两个公布值键只有一个为 null：按无效处理，走现有的
    重试（之后死信），不写通知。"""
    tenant = world.tenant()
    other = world.tenant("b")
    project = {
        "other-tenant": other.project_public_id,
        "unknown": PROJECT_UUID,
        "only-one-null": tenant.project_public_id,
    }[case]
    payload = {**CHANGED, "project_id": project}
    if case == "only-one-null":
        payload["status_version"] = None
    mark = world.last_outbox_id()
    outbox_id = _add_event(world, tenant, EVENT_SUBSCRIPTION_CHANGED, payload)

    assert world.deliver_notices(tenant, after=mark) == ["retry-later"]

    row = _outbox_row(world, outbox_id)
    assert (row.status, row.attempt_count) == (OutboxStatus.PENDING, 1)
    assert world.notices(tenant, after=mark) == []
    assert world.notices(other) == []


# --- 月费为 0 的恢复、额度用完且余额为 0 ----------------------------------------------


@pytest.mark.parametrize("debt", [None, "0.5"], ids=["zero", "minus-0.50"])
def test_a_free_renewal_restores_the_ai_with_one_notice(world, debt) -> None:
    """§7「月费为 0 的恢复」：钱包为 0、为 −0.50，本期用完，下一期发放：立即放行，一条
    「AI 已恢复」；钱包余额不变，没有账本行。"""
    tenant = world.tenant()
    if debt is not None:
        world.debit(tenant, debt)
    balance = world.balance(tenant)
    world.clock.now = T0
    opened = world.open(tenant, fee="0")
    sid = opened.subscription.subscription_id
    world.use_up(_period_id(world, sid), T0 + HOUR)
    world.sweep(T0 + 2 * HOUR)
    assert world.effective(tenant)[0] is EffectiveStatus.BLOCK_AI
    world.deliver_notices(tenant)
    mark = world.last_outbox_id()

    world.sweep(NEXT_CHARGE)

    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    assert world.deliver_notices(tenant, after=mark) == ["notified"]
    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(RESTORED, tenant.project_id, balance)]
    assert [email["notification_type"] for email in world.notification_emails(notices)] == [
        "ALLOWANCE_RESTORED"
    ]
    assert world.balance(tenant) == balance
    assert world.fee_rows(tenant) == []
    # 开通那一刻也是「AI 已恢复」（钱包不为正、开通前已停），中间是「额度已用完」。
    assert [n.notification_type for n in world.notices(tenant)] == [RESTORED, EXHAUSTED, RESTORED]


def test_the_last_usage_of_the_allowance_with_an_empty_wallet_sends_one_notice(world) -> None:
    """§7「额度用完且余额为 0」：月费扣完余额 0（有额度，不发停机），最后一次用量用完额度：恰好一条
    `ALLOWANCE_EXHAUSTED`，余额 0（AI 已停）。"""
    tenant, _sid, mark = _short_funded(world, "30")
    assert world.balance(tenant) == ZERO
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + HOUR)
    assert world.bill(T0 + 2 * HOUR).outcomes == {Outcome.PROCESSED: 1}
    world.sweep(T0 + 3 * HOUR)

    world.deliver_notices(tenant, after=mark)

    notices = world.notices(tenant, after=mark)
    assert _kinds(notices) == [(EXHAUSTED, tenant.project_id, ZERO)]
    assert world.effective(tenant)[0] is EffectiveStatus.BLOCK_AI
