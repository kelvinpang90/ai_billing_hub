"""The subscription scan under concurrency on a real MySQL (gate #952 v9 §4, §7; AIH-TASK-317).

S7a 的并发证据。设计 §7 在这里覆盖的行（顺序版在 test_subscription_sweep.py）：

- **并发续期**：两个扫描同时续同一份：一个账期、一行账本。一次让先到的停在收费之后（已插入
  账期、已扣月费、未提交），后到的 `SKIP LOCKED` 立即跳过、不等锁；一次放开跑；
- **欠费恢复**的「两个扫描并发」：`PAST_DUE` 后充值，同上两种：回到 `ACTIVE`、恰好收一次、
  起点为恢复时刻；
- **扫描与续期并发**：扫描 A 已读候选；扫描 B 续期并提交、余额归零；A 再处理同一订阅：A 看到
  下一期、保持「有额度」，历史表没有多余的行，AI 不中断。另一种次序：A 处理时 B 还没提交，
  A 跳过，下一轮照常；
- **用量与续期并发**：两种先后各跑一次，让后到的一方确实停在钱包锁上；
- **扫描与用量并发**：用量用掉最后的额度、扫描同时核对公布值，两种先后各跑一次；
- 以上一起**同时跑 200 轮**（用量、两个扫描；每三轮有一轮另有一个客户的相邻项目同时跑用量与
  扫描）：没有死锁；结束后 §5 的两条核对都成立、公布值等于实际值、历史表没有多余的行。

§4「为什么不会读到旧值」：扫描先到时，用量的快照早于续期提交，钱包锁之后的加锁读仍读到新的
一期（用量与续期并发，扫描先）；用量先到时，扫描在锁内读到已用完、同一轮公布「无额度」（扫描与
用量并发，用量先）。「为什么不会死锁」：每种次序都以已知结果结束，200 轮里任何一个事务因死锁或
锁等待超时失败，用量会是 `FAILED`、扫描会抛 `OperationalError`，都会让断言失败。

核对（§5）由这里自己写查询，正式实现在 AIH-TASK-318：每个账期的 `allowance_used` 等于其事件
抵扣额之和；每个月费 > 0 的账期恰有一行金额相符的账本。「没有停用通知」由 AIH-TASK-319 断言，
这里不查通知。

⚠️ 只能对着真 MySQL 跑：SQLite 没有行锁，也没有隔离级别可设。需要 `BILLING_TEST_DATABASE_URL`，
CI 设了；没设时整个文件 skip —— **skip 不是 pass**。

编排（不改业务代码）：

- 让一方停在锁内：monkeypatch 包住它锁后才调用的函数，在里面等一个 `threading.Event`，只有第一个
  调用方停。扫描停在 `_decide`（订阅、钱包、账期、租户、项目都已锁住）或 `charge_period` 之后；
  用量停在 `lock_usable_periods` 之后（钱包与账期都已锁住）；
- 「对方确实在等行锁」查 `performance_schema.data_lock_waits` 联 `performance_schema.data_locks`，
  按 `DATABASE()` 与表名过滤（与 test_usage_allowance.py 同一条查询），不用
  `information_schema.INNODB_TRX`。两个扫描之间按设计是 `SKIP LOCKED`，不会等锁：那几条用例断言的
  是后到的那个在持有者提交之前就已返回「跳过」；
- 每一步等待都有上限，超时即失败；用例结束（含失败）时放开暂停点、join 每个线程。时间一律由世界
  的冻结时钟注入，没有 sleep（轮询等锁的间隔除外）。金额都是二进制精确的小数
  （见 test_usage_billing）。
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

import pytest
from sqlalchemy import func, select, text
from subscription_world import FEE, AllowanceWorld
from test_usage_billing import MAX_ATTEMPTS, T0

from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
from app.models.tenancy import EffectiveStatus
from app.models.usage import UsageEvent, UsageEventStatus
from app.models.wallet import ReferenceType, WalletTransaction
from app.repositories import subscriptions as subscription_repository
from app.services import subscription_sweep, usage_billing
from app.services.subscription_rules import ScanAction, whole_second
from app.services.subscription_sweep import SweepResult, scan_subscription, sweep_subscriptions
from app.services.usage_billing import Claim, Outcome

# 某个表上有人在等行锁（与 test_usage_allowance.py 同一条查询）。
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

DAY = dt.timedelta(days=1)
HOUR = dt.timedelta(hours=1)
MINUTE = dt.timedelta(minutes=1)
ZERO = Decimal(0)
# 开通在 T0：第 1 期到 10 月 29 日 08:30（UTC），提前 24 小时收第 2 期
# （同 test_subscription_sweep）。
ENDS = dt.datetime(2026, 10, 29, 8, 30, 0)
NEXT_CHARGE = ENDS - DAY
RECOVERED_AT = ENDS + DAY
# 核对只看结束时间在最近 35 天内或尚未结束的账期（§5）。
RECONCILE_WINDOW = dt.timedelta(days=35)

# publish_audio_fixed_myr：每秒 MYR 0.0625。额度 0.5 = 8 秒；16 秒 = 1.0，跨界拆成 0.5 + 0.5。
HALF = Decimal("0.5")
EXACT_SECONDS = "8"
SPLIT_SECONDS = "16"

ROUNDS: Final = 200

ACTIVE = SubscriptionStatus.ACTIVE
CHARGE = ScanAction.CHARGE
UNCHANGED = ScanAction.UNCHANGED


# --- 编排 ----------------------------------------------------------------------------------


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


def _waiters(world: AllowanceWorld, table: str) -> int:
    engine = world.factory.kw["bind"]
    with engine.connect() as connection:
        return int(connection.execute(_WAITERS_ON_TABLE, {"table_name": table}).scalar_one())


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


def _scan(world: AllowanceWorld, subscription_id: int) -> ScanAction | None:
    """Steps 2–8 of the scan for one subscription at the world's clock."""
    return scan_subscription(world.factory, subscription_id, clock=world.clock)


def _sweep(world: AllowanceWorld) -> SweepResult:
    """A whole scan at the world's clock (unlike `world.sweep`, the clock is not moved)."""
    return sweep_subscriptions(world.factory, clock=world.clock)


def _process(world: AllowanceWorld, claim: Claim) -> Outcome:
    return usage_billing.process_event(
        world.factory, claim, max_attempts=MAX_ATTEMPTS, clock=world.clock
    )


# --- 世界 ----------------------------------------------------------------------------------


def _opened(world: AllowanceWorld, *funds: str, allowance: Decimal = HALF):
    """A tenant funded with `funds` and a subscription opened at T0.

    Returns the tenant, the subscription's public_id and its row id.
    """
    tenant = world.tenant()
    for amount in funds:
        world.fund(tenant, amount)
    world.clock.now = T0
    opened = world.open(tenant, allowance=allowance)
    [row] = world.subscriptions_of(tenant)
    return tenant, opened.subscription.subscription_id, int(row.id)


def _subscription(world: AllowanceWorld, tenant) -> ProjectSubscription:
    [row] = world.subscriptions_of(tenant)
    return row


def _history(world: AllowanceWorld, tenant) -> list[bool]:
    return [available for _, available in world.allowance_changes(tenant)]


def _published_and_actual(world: AllowanceWorld, subscription_id: int) -> tuple[bool, bool]:
    """The published `allowance_available` and the value §2.4 says it should have now.

    实际值：订阅 `ACTIVE`，且存在 `usable_from ≤ now < ends_at`、已用 < 额度的账期。
    """
    now = whole_second(world.clock())
    usable = (
        select(func.count())
        .select_from(SubscriptionPeriod)
        .where(
            SubscriptionPeriod.subscription_id == subscription_id,
            SubscriptionPeriod.usable_from <= now,
            SubscriptionPeriod.ends_at > now,
            SubscriptionPeriod.allowance_used < SubscriptionPeriod.allowance_granted,
        )
    )
    with world.factory() as session:
        subscription = session.get(ProjectSubscription, subscription_id)
        assert subscription is not None
        actual = subscription.status is ACTIVE and session.execute(usable).scalar_one() > 0
        return bool(subscription.allowance_available), bool(actual)


def _reconciliation_problems(world: AllowanceWorld) -> list[str]:
    """§5's two checks over the periods that ended in the last 35 days or have not ended.

    每个账期的 `allowance_used` 等于其事件抵扣额之和；每个月费 > 0 的账期恰有一行金额相符的账本
    （来源 `SUBSCRIPTION_PERIOD`，`reference_id` 是账期的 `public_id`）。月费为 0 的账期没有账本行。
    """
    since = whole_second(world.clock()) - RECONCILE_WINDOW
    periods = select(
        SubscriptionPeriod.id,
        SubscriptionPeriod.public_id,
        SubscriptionPeriod.fee,
        SubscriptionPeriod.allowance_used,
    ).where(SubscriptionPeriod.ends_at >= since)
    covered = (
        select(UsageEvent.subscription_period_id, func.sum(UsageEvent.allowance_covered_amount))
        .where(UsageEvent.subscription_period_id.is_not(None))
        .group_by(UsageEvent.subscription_period_id)
    )
    fees = (
        select(
            WalletTransaction.reference_id,
            func.count(),
            func.sum(WalletTransaction.amount),
        )
        .where(WalletTransaction.reference_type == ReferenceType.SUBSCRIPTION_PERIOD)
        .group_by(WalletTransaction.reference_id)
    )
    with world.factory() as session:
        rows = session.execute(periods).all()
        covered_by = {int(pid): Decimal(total) for pid, total in session.execute(covered)}
        fee_rows = {str(ref): (int(n), Decimal(total)) for ref, n, total in session.execute(fees)}
    problems = []
    for period_id, public_id, fee, used in rows:
        if covered_by.get(int(period_id), ZERO) != used:
            problems.append(f"period {public_id}: allowance_used is not its events' cover")
        expected = (1, -fee) if fee > 0 else None
        if fee_rows.get(str(public_id)) != expected:
            problems.append(f"period {public_id}: the fee ledger rows do not match")
    return problems


def _assert_settled(world: AllowanceWorld, tenant, subscription_id: int) -> None:
    """After everything committed: §5's checks hold and the wallet matches its ledger."""
    assert _reconciliation_problems(world) == []
    assert world.verify(tenant) == []
    published, actual = _published_and_actual(world, subscription_id)
    assert published == actual


# --- 并发续期、欠费恢复：两个扫描 -----------------------------------------------------------------


def _past_due(world: AllowanceWorld):
    """A subscription fallen past due for a short balance, then topped up; clock at recovery."""
    tenant, sid, row_id = _opened(world, "30", "29.5")
    assert world.sweep(NEXT_CHARGE).actions == {ScanAction.RECORD_SHORTFALL: 1}
    assert world.sweep(ENDS).actions == {ScanAction.PAST_DUE: 1}
    world.fund(tenant, "0.5")
    world.clock.now = RECOVERED_AT
    return tenant, sid, row_id


def _assert_renewed_once(world: AllowanceWorld, tenant, sid: str, row_id: int) -> None:
    assert len(world.periods_of(sid)) == 2
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert world.balance(tenant) == Decimal(40)
    # 公布值一直为真：历史表只有开通那一行。
    assert _history(world, tenant) == [True]
    _assert_settled(world, tenant, row_id)


def _assert_recovered_once(world: AllowanceWorld, tenant, sid: str, row_id: int) -> None:
    row = _subscription(world, tenant)
    assert (row.status, row.past_due_at, row.allowance_available) == (ACTIVE, None, True)
    # 起点为恢复时刻。
    assert (row.anchor_at, row.anchor_index, row.last_sequence) == (RECOVERED_AT, 0, 2)
    _, second = world.periods_of(sid)
    assert (second.starts_at, second.usable_from) == (RECOVERED_AT, RECOVERED_AT)
    assert [fee.amount for fee in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert world.balance(tenant) == ZERO
    # 开通「有」、欠费「无」、恢复「有」：各一行，没有多余的。
    assert _history(world, tenant) == [True, False, True]
    _assert_settled(world, tenant, row_id)


@pytest.mark.parametrize("case", ["renewal", "recovery"])
def test_a_second_scan_skips_a_subscription_being_charged_without_waiting(
    allowance_mysql_world, monkeypatch, case
) -> None:
    """§7「并发续期」「欠费恢复」：先到的扫描已插入账期、扣了月费、还没提交；后到的那个
    `SKIP LOCKED` 立即跳过（不等锁），持有者提交后只有一次效果。"""
    world = allowance_mysql_world
    if case == "renewal":
        tenant, sid, row_id = _opened(world, "100")
        world.clock.now = NEXT_CHARGE
        expected = CHARGE
    else:
        tenant, sid, row_id = _past_due(world)
        expected = ScanAction.RECOVER
    gate = Gate()
    monkeypatch.setattr(
        subscription_sweep,
        "charge_period",
        gate.wrap(subscription_sweep.charge_period, after=True),
    )
    outcomes: dict[str, object] = {}
    holder = _run(outcomes, "holder", lambda: _scan(world, row_id))

    holder.start()
    try:
        gate.wait_reached()
        # 持有者还停在收费之后：后到的扫描已经返回「跳过」，没有人在等订阅行。
        assert _scan(world, row_id) is None
        assert holder.is_alive()
        assert _waiters(world, "project_subscriptions") == 0
    finally:
        gate.released.set()
        _join(holder)

    assert outcomes["holder"] is expected, outcomes["holder"]
    # 下一轮锁内重读到的已是新状态：不再收费。
    assert _scan(world, row_id) is UNCHANGED
    if case == "renewal":
        _assert_renewed_once(world, tenant, sid, row_id)
    else:
        _assert_recovered_once(world, tenant, sid, row_id)


@pytest.mark.parametrize("case", ["renewal", "recovery"])
def test_two_scans_running_freely_charge_once(allowance_mysql_world, case) -> None:
    """不停在任何地方、两个整轮扫描同时出发：恰好一次收费，另一个跳过或判为不变。"""
    world = allowance_mysql_world
    if case == "renewal":
        tenant, sid, row_id = _opened(world, "100")
        world.clock.now = NEXT_CHARGE
        expected = CHARGE
    else:
        tenant, sid, row_id = _past_due(world)
        expected = ScanAction.RECOVER
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def after_barrier() -> object:
        barrier.wait(GATE_SECONDS)
        return _sweep(world)

    threads = [_run(outcomes, f"scan-{n}", after_barrier) for n in (1, 2)]
    for thread in threads:
        thread.start()
    _join(*threads)

    results = list(outcomes.values())
    assert all(isinstance(result, SweepResult) for result in results), results
    sweeps = [result for result in results if isinstance(result, SweepResult)]
    actions: Counter[ScanAction] = Counter()
    for result in sweeps:
        actions.update(result.actions)
    assert sum(result.failed for result in sweeps) == 0
    assert actions[expected] == 1
    assert actions[UNCHANGED] + sum(result.skipped for result in sweeps) == 1
    assert set(actions) <= {expected, UNCHANGED}
    if case == "renewal":
        _assert_renewed_once(world, tenant, sid, row_id)
    else:
        _assert_recovered_once(world, tenant, sid, row_id)


# --- 扫描与续期并发 ---------------------------------------------------------------------------


def test_a_scan_that_read_its_candidates_sees_the_renewal_another_scan_committed(
    allowance_mysql_world, monkeypatch
) -> None:
    """§7「扫描与续期并发」：A 已读候选，B 续期并提交，A 再处理同一份。

    A 读候选的只读事务还开着；B 续期后余额归零。
    """
    world = allowance_mysql_world
    tenant, sid, row_id = _opened(world, "60")
    world.clock.now = NEXT_CHARGE
    gate = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "sweep_candidates",
        gate.wrap(subscription_repository.sweep_candidates, after=True),
    )
    outcomes: dict[str, object] = {}
    scan_a = _run(outcomes, "a", lambda: _sweep(world))

    scan_a.start()
    try:
        gate.wait_reached()
        renewed = _sweep(world)
        assert renewed.actions == {CHARGE: 1}, renewed
        assert world.balance(tenant) == ZERO
    finally:
        gate.released.set()
        _join(scan_a)

    # A 锁内重读：看到下一期，判为不变，公布值保持「有额度」。
    assert outcomes["a"] == SweepResult(candidates=1, actions={UNCHANGED: 1}), outcomes["a"]
    assert len(world.periods_of(sid)) == 2
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert _subscription(world, tenant).allowance_available is True
    assert _history(world, tenant) == [True]
    # 余额 0，但这个项目有额度：AI 不中断。
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    _assert_settled(world, tenant, row_id)


def test_a_scan_meeting_a_renewal_in_progress_skips_it_until_the_next_round(
    allowance_mysql_world, monkeypatch
) -> None:
    """§7「扫描与续期并发」的另一种次序：A 已读候选；B 正在续期、还没提交时 A 处理同一份：
    A 跳过、不等锁；B 提交后，下一轮判为不变。"""
    world = allowance_mysql_world
    tenant, sid, row_id = _opened(world, "60")
    world.clock.now = NEXT_CHARGE
    read = Gate()
    charging = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "sweep_candidates",
        read.wrap(subscription_repository.sweep_candidates, after=True),
    )
    monkeypatch.setattr(
        subscription_sweep,
        "charge_period",
        charging.wrap(subscription_sweep.charge_period, after=True),
    )
    outcomes: dict[str, object] = {}
    scan_a = _run(outcomes, "a", lambda: _sweep(world))
    scan_b = _run(outcomes, "b", lambda: _sweep(world))

    scan_a.start()
    try:
        read.wait_reached()
        scan_b.start()
        charging.wait_reached()
        read.released.set()
        # A 在 B 提交之前就结束了：它没有等 B 持有的订阅行。
        _join(scan_a)
        assert scan_b.is_alive()
    finally:
        read.released.set()
        charging.released.set()
        _join(scan_a, scan_b)

    assert outcomes["a"] == SweepResult(candidates=1, actions={}, skipped=1), outcomes["a"]
    assert outcomes["b"] == SweepResult(candidates=1, actions={CHARGE: 1}), outcomes["b"]
    assert world.sweep(NEXT_CHARGE + MINUTE).actions == {UNCHANGED: 1}
    assert len(world.periods_of(sid)) == 2
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert _history(world, tenant) == [True]
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    _assert_settled(world, tenant, row_id)


# --- 用量与续期并发、扫描与用量并发：让后到的一方停在钱包锁上 ------------------------------


def _hold_first(monkeypatch, first: str) -> Gate:
    """Stop `first` under its locks: the scan before deciding (subscription, wallet, periods,
    tenant and project locked), the usage after locking its periods (wallet and periods locked)."""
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
    return gate


def _scan_and_usage(
    world: AllowanceWorld, monkeypatch, first: str, row_id: int, claim: Claim
) -> dict[str, object]:
    """Run the scan and the usage with `first` holding its locks until the other waits on the
    wallet (seen in `performance_schema.data_lock_waits`)."""
    gate = _hold_first(monkeypatch, first)
    outcomes: dict[str, object] = {}
    scan = _run(outcomes, "scan", lambda: _scan(world, row_id))
    usage = _run(outcomes, "usage", lambda: _process(world, claim))
    holder, waiter = (scan, usage) if first == "scan" else (usage, scan)

    holder.start()
    try:
        gate.wait_reached()
        waiter.start()
        # 两边的第一把共有的锁都是钱包：后到的那个停在这里。
        _wait_until_waiting_on(world, "wallets")
    finally:
        gate.released.set()
        _join(holder, waiter)
    return outcomes


@pytest.mark.parametrize("first", ["scan", "usage"])
def test_a_usage_and_a_renewal_of_one_customer_queue_on_the_wallet(
    allowance_mysql_world, monkeypatch, first
) -> None:
    """§7「用量与续期并发」：本期已用完，续期与一笔发生在收费时刻的用量同时处理。

    扫描先：用量已建立快照、正等钱包锁时续期提交；锁内的加锁读看到新的一期，由它抵扣（§4
    「为什么不会读到旧值」），新的一期因此也用完，下一轮扫描才公布「无额度」。用量先：那时还没有
    下一期，从钱包扣；续期随后照常收费，新的一期未用，公布值保持「有额度」。"""
    world = allowance_mysql_world
    world.publish_audio_fixed_myr()
    tenant, sid, row_id = _opened(world, "100")
    [this] = world.periods_of(sid)
    # 本期由一笔真实的用量用完（核对要求已用等于事件抵扣额之和）。
    world.event(tenant, seconds=EXACT_SECONDS, occurred_at=T0 + HOUR)
    assert world.bill(T0 + 2 * HOUR).outcomes == {Outcome.PROCESSED: 1}
    assert world.used(this.id) == HALF
    event_id = world.event(tenant, seconds=EXACT_SECONDS, occurred_at=NEXT_CHARGE)
    [claim] = world.claim(NEXT_CHARGE)

    outcomes = _scan_and_usage(world, monkeypatch, first, row_id, claim)

    assert outcomes == {"scan": CHARGE, "usage": Outcome.PROCESSED}, outcomes
    _, following = world.periods_of(sid)
    assert following.usable_from == NEXT_CHARGE
    event = world.row(event_id)
    assert event.status is UsageEventStatus.PROCESSED
    if first == "scan":
        assert (event.subscription_period_id, event.allowance_covered_amount) == (
            following.id,
            HALF,
        )
        assert event.billable_cost == ZERO
        assert world.usage_rows(tenant) == []
        assert world.balance(tenant) == Decimal(40)
    else:
        assert (event.subscription_period_id, event.allowance_covered_amount) == (None, ZERO)
        assert event.billable_cost == HALF
        assert world.used(following.id) == ZERO
        assert world.balance(tenant) == Decimal("39.5")
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE, -FEE]
    assert _history(world, tenant) == [True]
    assert world.effective(tenant) == (EffectiveStatus.ALLOW_AI, None)
    if first == "scan":
        # 新的一期也被这笔用完；用量不重新公布，公布值晚一轮（§2.4 接受的延迟），下一轮公布。
        assert world.used(following.id) == HALF
        assert _published_and_actual(world, row_id) == (True, False)
        assert _scan(world, row_id) is UNCHANGED
        assert _published_and_actual(world, row_id) == (False, False)
        assert _history(world, tenant) == [True, False]
        # 再扫一轮：不再写。
        assert _scan(world, row_id) is UNCHANGED
        assert _history(world, tenant) == [True, False]
        assert len(world.periods_of(sid)) == 2
        assert [row.amount for row in world.fee_rows(tenant)] == [-FEE, -FEE]
    else:
        assert _published_and_actual(world, row_id) == (True, True)
    _assert_settled(world, tenant, row_id)


@pytest.mark.parametrize("first", ["scan", "usage"])
def test_the_last_of_the_allowance_used_during_a_scan_is_published_once(
    allowance_mysql_world, monkeypatch, first
) -> None:
    """§7「扫描与用量并发」的两种次序（还没到收费时刻）：一笔用量用掉最后的额度。

    用量先：扫描等钱包锁，拿到后锁内读到已用完，同一轮公布「无额度」。扫描先：用量等钱包锁，
    扫描判为不变；公布值晚一轮（§2.4 接受的延迟，只会多放行、不会误停），下一轮公布。
    两种次序的历史表都恰好多一行。"""
    world = allowance_mysql_world
    world.publish_audio_fixed_myr()
    tenant, sid, row_id = _opened(world, "100")
    [this] = world.periods_of(sid)
    event_id = world.event(tenant, seconds=EXACT_SECONDS, occurred_at=NEXT_CHARGE - 2 * HOUR)
    [claim] = world.claim(NEXT_CHARGE - HOUR)
    version = world.tenant_row(tenant).status_version

    outcomes = _scan_and_usage(world, monkeypatch, first, row_id, claim)

    assert outcomes == {"scan": UNCHANGED, "usage": Outcome.PROCESSED}, outcomes
    event = world.row(event_id)
    assert (event.subscription_period_id, event.allowance_covered_amount) == (this.id, HALF)
    assert world.used(this.id) == HALF
    if first == "usage":
        assert _published_and_actual(world, row_id) == (False, False)
    else:
        assert _published_and_actual(world, row_id) == (True, False)
        assert _history(world, tenant) == [True]
        assert _scan(world, row_id) is UNCHANGED
    assert _published_and_actual(world, row_id) == (False, False)
    assert world.tenant_row(tenant).status_version == version + 1
    # 再扫一轮：不再写。
    assert _scan(world, row_id) is UNCHANGED
    assert _history(world, tenant) == [True, False]
    assert len(world.periods_of(sid)) == 1
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE]
    assert world.balance(tenant) == Decimal(70)
    _assert_settled(world, tenant, row_id)


# --- 200 轮：用量、两个扫描、相邻客户同时跑 ------------------------------------------------


@dataclass(frozen=True)
class _Customer:
    """One customer of a round: `renews` — the wallet pays the next fee; `exact` — the usage is
    exactly the allowance (fully covered, no ledger row), otherwise twice it (split)."""

    tenant: Any
    public_id: str
    subscription_id: int
    event_id: int
    renews: bool
    exact: bool
    scans: int


def _round_customer(world: AllowanceWorld, *, renews: bool, exact: bool, scans: int) -> _Customer:
    tenant, sid, row_id = _opened(world, "100" if renews else "30")
    seconds = EXACT_SECONDS if exact else SPLIT_SECONDS
    # 发生在本期、下一期可用之前：无论谁先，用量都只能用本期的额度。
    event_id = world.event(tenant, seconds=seconds, occurred_at=NEXT_CHARGE - HOUR)
    return _Customer(tenant, sid, row_id, event_id, renews, exact, scans)


def _round(world: AllowanceWorld, index: int) -> list[_Customer]:
    """The customers of round `index`, the neighbour (if any) first so their projects are adjacent.

    四种轮次轮流：付得起 / 付不起下一期月费，用量恰好用完 / 跨界拆分；每三轮有一轮另有一个客户。
    """
    renews = index % 2 == 0
    exact = index // 2 % 2 == 0
    customers = []
    if index % 3 == 0:
        customers.append(_round_customer(world, renews=not renews, exact=exact, scans=1))
    customers.append(_round_customer(world, renews=renews, exact=exact, scans=2))
    return customers


def _race(world: AllowanceWorld, customers: list[_Customer]) -> dict[str, object]:
    """Every usage and every scan of the round, released together at the charge moment."""
    claims = {claim.id: claim for claim in world.claim(NEXT_CHARGE)}
    assert sorted(claims) == sorted(customer.event_id for customer in customers)
    jobs: dict[str, Callable[[], object]] = {}
    for customer in customers:
        claim = claims[customer.event_id]
        jobs[f"usage-{customer.event_id}"] = lambda claim=claim: _process(world, claim)
        for n in range(customer.scans):
            row_id = customer.subscription_id
            jobs[f"scan-{customer.event_id}-{n}"] = lambda row_id=row_id: _scan(world, row_id)
    barrier = threading.Barrier(len(jobs))
    outcomes: dict[str, object] = {}

    def after_barrier(job: Callable[[], object]) -> Callable[[], object]:
        def run() -> object:
            barrier.wait(GATE_SECONDS)
            return job()

        return run

    threads = [_run(outcomes, name, after_barrier(job)) for name, job in jobs.items()]
    for thread in threads:
        thread.start()
    _join(*threads)
    return outcomes


def _assert_customer_after_the_race(
    world: AllowanceWorld, customer: _Customer, outcomes: dict[str, object], index: int
) -> None:
    where = (index, customer.public_id)
    assert outcomes[f"usage-{customer.event_id}"] is Outcome.PROCESSED, (where, outcomes)
    actions = [outcomes[f"scan-{customer.event_id}-{n}"] for n in range(customer.scans)]
    acted = [action for action in actions if action is not None]
    assert all(isinstance(action, ScanAction) for action in acted), (where, actions)
    charge = CHARGE if customer.renews else ScanAction.RECORD_SHORTFALL
    # 一个扫描收费或记欠款；另一个（若有）跳过，或在它提交之后判为不变。
    assert acted.count(charge) == 1, (where, actions)
    assert set(acted) <= {charge, UNCHANGED}, (where, actions)

    # 公布值只可能晚一轮：多放行，不会误停（INV-1）。
    published, actual = _published_and_actual(world, customer.subscription_id)
    assert published == actual or (published and not actual), where
    assert _scan(world, customer.subscription_id) is UNCHANGED, where
    assert _published_and_actual(world, customer.subscription_id) == (
        customer.renews,
        customer.renews,
    ), where

    event = world.row(customer.event_id)
    [this, *following] = world.periods_of(customer.public_id)
    assert (event.subscription_period_id, event.allowance_covered_amount) == (this.id, HALF), where
    assert event.billable_cost == (ZERO if customer.exact else HALF), where
    assert len(following) == (1 if customer.renews else 0), where
    if following:
        assert following[0].allowance_used == ZERO, where
    fees = 2 if customer.renews else 1
    assert [row.amount for row in world.fee_rows(customer.tenant)] == [-FEE] * fees, where
    # 续期：公布值一直为真，只有开通那一行；付不起：恰好多一行「无额度」。
    history = [True] if customer.renews else [True, False]
    assert _history(world, customer.tenant) == history, where
    opening = Decimal(100) if customer.renews else Decimal(30)
    spent = FEE * fees + (ZERO if customer.exact else HALF)
    assert world.balance(customer.tenant) == opening - spent, where
    assert world.verify(customer.tenant) == [], where


@pytest.mark.long_running
def test_usage_scans_and_renewals_running_together_for_200_rounds(allowance_mysql_world) -> None:
    """§7「用量与续期并发」「扫描与用量并发」：同时跑 200 轮，无死锁；结束后两条核对都通过、
    公布值等于实际值、历史表没有多余的行。

    每轮一个新客户（另每三轮多一个相邻的客户）：用量用掉本期最后的额度，同时两个扫描在收费时刻
    处理这份订阅（相邻客户一个扫描）。用量与扫描都直接调用（`process_event`、`scan_subscription`），
    只处理本轮的事件与订阅：前几轮的订阅不进入本轮。"""
    world = allowance_mysql_world
    world.publish_audio_fixed_myr()
    everyone: list[_Customer] = []

    for index in range(ROUNDS):
        customers = _round(world, index)
        outcomes = _race(world, customers)
        for customer in customers:
            _assert_customer_after_the_race(world, customer, outcomes, index)
        everyone.extend(customers)

    assert len(everyone) == ROUNDS + (ROUNDS + 2) // 3
    assert _reconciliation_problems(world) == []
    for customer in everyone:
        assert _published_and_actual(world, customer.subscription_id) == (
            customer.renews,
            customer.renews,
        )
