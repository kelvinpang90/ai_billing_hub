"""Opening a subscription under concurrency on a real MySQL (gate #952 v9 §4, §7; AIH-TASK-313).

设计 §7 在这里覆盖的两行（非并发各行在 test_subscription_service.py）：

- **开通幂等**的「同键并发」：两个同键同内容的开通同时提交，只有一份订阅、
  一个账期、一行账本、一行变化历史；一个是首次开通，另一个是重放。一次让后到的
  那个确实停在钱包锁上，一次放开跑；
- **开通与停用项目并发**，两种先后各跑一次：没有死锁；先停用则开通 409
  `SUBSCRIPTION_NOT_ELIGIBLE`、什么都不写；先开通则订阅保留、有额度，但 AI
  被项目停用拦住；
- **开通与内部计量并发**（AIH-TASK-315），两种先后各跑一次，再各同时起跑一次：月费为 0 的
  开通与开通内部计量，只有一个成功、另一个 409；没有死锁；不会出现内部计量客户名下有订阅。
  先开通：内部计量已查到客户（事务 0）、正等开通持有的钱包锁时，开通提交 —— 这正是
  **内部计量的旧快照**一行：锁后的普通读看得到刚提交的订阅，409 `INTERNAL_METERING_NOT_ELIGIBLE`、
  不写库。先内部计量：内部计量停在锁后查订阅之后，开通等钱包锁，拿到后读到已不是 `PREPAID`，
  409 `SUBSCRIPTION_NOT_ELIGIBLE`。客户没有集成凭据、钱包从未动过，只差订阅这一条。

⚠️ 只能对着真 MySQL 跑：SQLite 没有行锁，也没有隔离级别可设。需要
`BILLING_TEST_DATABASE_URL`，CI 设了；本地没设时整个文件 skip ——
**skip 不是 pass**。

编排（不改业务代码）：

- 让一方停在锁内：monkeypatch 包住它锁后才调用的函数，在里面等一个
  `threading.Event`，只有第一个调用方停。开通停在第 2 步的幂等查重（钱包、
  租户、项目锁都已拿到）；停用项目停在 `_apply` 之后（租户与项目的排他锁都已
  拿到、还没提交）；
- 「对方确实在等行锁」查 `performance_schema.data_lock_waits` 联
  `performance_schema.data_locks`，按 `DATABASE()` 与表名过滤（写法照
  test_usage_allowance.py），不用 `information_schema.INNODB_TRX`；
- 每一步等待都有上限，超时即失败；用例结束（含失败）时放开暂停点、join 每个
  线程。时间一律注入。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Final

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import OperationalError
from subscription_world import FEE, OPEN_CONTEXT, AllowanceWorld
from test_usage_billing import T0

from app.models.auth import AuditAction, AuditLog
from app.models.integration import IntegrationCredential
from app.models.subscriptions import SubscriptionStatus
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    EffectiveStatus,
    IntegrationStatus,
    Project,
    ReasonCode,
    Tenant,
    compose_effective_status,
)
from app.models.wallet import Wallet
from app.repositories import subscriptions as subscription_repository
from app.schemas.customers import CustomerDetail
from app.services import project_integration
from app.services.internal_billing import InternalMeteringNotEligible, enable_internal_metering
from app.services.project_integration import change_integration_status
from app.services.subscriptions import OpenedSubscription, SubscriptionNotEligible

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
DISABLE_REASON: Final = "Fictional project disabled during an opening"
INTERNAL_REASON: Final = "Fictional internal metering during an opening"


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


def _join(*threads: threading.Thread) -> None:
    for thread in threads:
        if thread.ident is not None:
            thread.join(JOIN_SECONDS)
            assert not thread.is_alive(), f"{thread.name} did not finish"


def _assert_opened_once(world: AllowanceWorld, tenant, outcomes: dict[str, object]) -> None:
    results = list(outcomes.values())
    assert all(isinstance(result, OpenedSubscription) for result in results), results
    opened = [result for result in results if isinstance(result, OpenedSubscription)]
    assert sorted(result.created for result in opened) == [False, True]
    assert len({result.subscription.subscription_id for result in opened}) == 1
    [subscription] = world.subscriptions_of(tenant)
    assert len(world.periods_of(subscription.public_id)) == 1
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE]
    assert len(world.allowance_changes(tenant)) == 1
    assert world.balance(tenant) == Decimal(100) - FEE
    assert world.verify(tenant) == []


# --- 开通幂等：同键并发 -----------------------------------------------------------------


def test_one_key_opened_twice_at_once_is_one_subscription(allowance_mysql_world) -> None:
    world = allowance_mysql_world
    tenant = world.tenant()
    world.fund(tenant, "100")
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def open_after_barrier() -> object:
        barrier.wait(GATE_SECONDS)
        return world.open(tenant, key="open-concurrent")

    threads = [_run(outcomes, f"open-{n}", open_after_barrier) for n in (1, 2)]
    for thread in threads:
        thread.start()
    _join(*threads)

    _assert_opened_once(world, tenant, outcomes)


def test_the_second_opening_of_one_key_waits_on_the_wallet_then_replays(
    allowance_mysql_world, monkeypatch
) -> None:
    world = allowance_mysql_world
    tenant = world.tenant()
    world.fund(tenant, "100")
    gate = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "get_by_idempotency_key",
        gate.wrap(subscription_repository.get_by_idempotency_key),
    )
    outcomes: dict[str, object] = {}
    holder = _run(outcomes, "holder", lambda: world.open(tenant, key="open-held"))
    waiter = _run(outcomes, "waiter", lambda: world.open(tenant, key="open-held"))

    holder.start()
    try:
        gate.wait_reached()
        waiter.start()
        # 后到的那个停在钱包锁上，读不到任何订阅行。
        _wait_until_waiting_on(world, "wallets")
    finally:
        gate.released.set()
        _join(holder, waiter)

    _assert_opened_once(world, tenant, outcomes)
    assert isinstance(outcomes["holder"], OpenedSubscription)
    assert isinstance(outcomes["waiter"], OpenedSubscription)
    assert (outcomes["holder"].created, outcomes["waiter"].created) == (True, False)


# --- 开通与停用项目并发 -----------------------------------------------------------------


def _disable(world: AllowanceWorld, tenant) -> object:
    return change_integration_status(
        world.factory,
        actor=world.admin,
        customer_id=tenant.public_id,
        project_id=tenant.project_public_id,
        integration_status=IntegrationStatus.DISABLED,
        reason=DISABLE_REASON,
        context=OPEN_CONTEXT,
        now=T0,
    )


def _project_effective(world: AllowanceWorld, tenant) -> tuple[EffectiveStatus, Any]:
    with world.factory() as session:
        row = session.get(Tenant, tenant.id)
        project = session.get(Project, tenant.project_id)
        assert row is not None and project is not None
        allowance = subscription_repository.allowance_available(
            session, tenant.id, tenant.project_id
        )
        return compose_effective_status(
            row.account_status,
            row.billing_status,
            row.billing_mode,
            project.integration_status,
            allowance_available=allowance,
        )


def test_disabling_first_makes_the_opening_409(allowance_mysql_world, monkeypatch) -> None:
    """停用先拿到租户与项目锁：开通等在租户锁上，拿到时读到已停用，409 且什么都不写。"""
    world = allowance_mysql_world
    tenant = world.tenant()
    world.fund(tenant, "100")
    before = world.footprint(tenant)
    gate = Gate()
    monkeypatch.setattr(
        project_integration, "_apply", gate.wrap(project_integration._apply, after=True)
    )
    outcomes: dict[str, object] = {}
    disabler = _run(outcomes, "disable", lambda: _disable(world, tenant))
    opener = _run(outcomes, "open", lambda: world.open(tenant))

    disabler.start()
    try:
        gate.wait_reached()
        opener.start()
        # 开通已拿到钱包锁，等在停用持有的租户锁上。
        _wait_until_waiting_on(world, "tenants")
    finally:
        gate.released.set()
        _join(disabler, opener)

    assert not isinstance(outcomes["disable"], BaseException), outcomes["disable"]
    assert isinstance(outcomes["open"], SubscriptionNotEligible), outcomes["open"]
    after = world.footprint(tenant)
    # 停用自己推进了一次版本、写了一行出站事件；订阅那边什么都没有。
    assert (after["subscriptions"], after["periods"], after["changes"], after["audits"]) == (
        0,
        0,
        0,
        0,
    )
    assert (after["ledger"], after["balance"]) == (before["ledger"], before["balance"])
    assert _project_effective(world, tenant) == (
        EffectiveStatus.BLOCK_AI,
        ReasonCode.PROJECT_INTEGRATION_DISABLED,
    )


def test_opening_first_keeps_the_subscription_and_ai_is_blocked(
    allowance_mysql_world, monkeypatch
) -> None:
    """开通先拿到钱包、租户与项目锁：停用等在租户锁上；两边都提交，订阅保留，AI 被拦。"""
    world = allowance_mysql_world
    tenant = world.tenant()
    world.fund(tenant, "100")
    gate = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "get_by_idempotency_key",
        gate.wrap(subscription_repository.get_by_idempotency_key),
    )
    outcomes: dict[str, object] = {}
    opener = _run(outcomes, "open", lambda: world.open(tenant))
    disabler = _run(outcomes, "disable", lambda: _disable(world, tenant))

    opener.start()
    try:
        gate.wait_reached()
        disabler.start()
        # 停用的第一把锁就是租户行，开通正持有它。
        _wait_until_waiting_on(world, "tenants")
    finally:
        gate.released.set()
        _join(opener, disabler)

    assert isinstance(outcomes["open"], OpenedSubscription), outcomes["open"]
    assert not isinstance(outcomes["disable"], BaseException), outcomes["disable"]
    [subscription] = world.subscriptions_of(tenant)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert subscription.allowance_available is True
    assert [row.amount for row in world.fee_rows(tenant)] == [-FEE]
    tenant_row = world.tenant_row(tenant)
    assert tenant_row.account_status is AccountStatus.ENABLED
    # 充值 1、公布额度 2、停用项目 3：停用排在开通之后。
    assert tenant_row.status_version == 3
    assert world.allowance_changes(tenant) == [(2, True)]
    assert _project_effective(world, tenant) == (
        EffectiveStatus.BLOCK_AI,
        ReasonCode.PROJECT_INTEGRATION_DISABLED,
    )
    assert world.verify(tenant) == []


@pytest.mark.parametrize("first", ["open", "disable"])
def test_opening_and_disabling_running_freely_never_deadlock(allowance_mysql_world, first) -> None:
    """不停在任何地方、同时出发：无论谁先，两边都以已知的结果结束，没有死锁或锁等待超时。"""
    world = allowance_mysql_world
    tenant = world.tenant()
    world.fund(tenant, "100")
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def after_barrier(action: Callable[[], object]) -> Callable[[], object]:
        def run() -> object:
            barrier.wait(GATE_SECONDS)
            return action()

        return run

    actions = {
        "open": after_barrier(lambda: world.open(tenant)),
        "disable": after_barrier(lambda: _disable(world, tenant)),
    }
    order = [first, *(name for name in actions if name != first)]
    threads = [_run(outcomes, name, actions[name]) for name in order]
    for thread in threads:
        thread.start()
    _join(*threads)

    assert not isinstance(outcomes["disable"], BaseException), outcomes["disable"]
    opened = outcomes["open"]
    assert isinstance(opened, OpenedSubscription | SubscriptionNotEligible), opened
    subscriptions = world.subscriptions_of(tenant)
    assert len(subscriptions) == (1 if isinstance(opened, OpenedSubscription) else 0)
    assert _project_effective(world, tenant)[0] is EffectiveStatus.BLOCK_AI
    assert world.verify(tenant) == []


# --- 开通与内部计量并发 -----------------------------------------------------------------


def _uncredentialed(world: AllowanceWorld):
    """A new customer whose only bar to internal metering could be a subscription.

    世界建项目时顺带发一把集成凭据（内部计量因此不可开通）：这里删掉它。
    钱包未动过（版本 0、余额 0），没有用量。
    """
    tenant = world.tenant()
    with world.factory() as session:
        session.execute(
            delete(IntegrationCredential).where(IntegrationCredential.tenant_id == tenant.id)
        )
        session.commit()
    return tenant


def _enable_internal(world: AllowanceWorld, tenant) -> object:
    return enable_internal_metering(
        world.factory,
        actor=world.admin,
        customer_id=tenant.public_id,
        reason=INTERNAL_REASON,
        context=OPEN_CONTEXT,
        now=T0,
    )


def _open_free(world: AllowanceWorld, tenant) -> object:
    return world.open(tenant, fee="0")


def _internal_audits(world: AllowanceWorld, tenant) -> int:
    statement = (
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.action == AuditAction.INTERNAL_BILLING_MODE_SET,
            AuditLog.entity_id == tenant.public_id,
        )
    )
    with world.factory() as session:
        return int(session.execute(statement).scalar_one())


def _wallet(world: AllowanceWorld, tenant) -> tuple[Decimal, int]:
    with world.factory() as session:
        wallet = session.execute(select(Wallet).where(Wallet.tenant_id == tenant.id)).scalar_one()
        return wallet.balance, wallet.version


def _assert_one_winner(world: AllowanceWorld, tenant, outcomes: dict[str, object]) -> str:
    """Exactly one side succeeded, the other is its 409; no deadlock; never both at once."""
    for name, outcome in outcomes.items():
        assert not isinstance(outcome, OperationalError), (name, outcome)
    opened, internal = outcomes["open"], outcomes["internal"]
    assert isinstance(opened, OpenedSubscription | SubscriptionNotEligible), opened
    assert isinstance(internal, CustomerDetail | InternalMeteringNotEligible), internal
    winners = [
        name
        for name, outcome in (("open", opened), ("internal", internal))
        if not isinstance(outcome, BaseException)
    ]
    assert len(winners) == 1, outcomes
    for loser in (opened, internal):
        if isinstance(loser, BaseException):
            assert loser.http_status == 409  # type: ignore[attr-defined]
    row = world.tenant_row(tenant)
    subscriptions = world.subscriptions_of(tenant)
    # 不会出现内部计量客户名下有订阅。
    assert not (row.billing_mode is BillingMode.INTERNAL_METERED_ONLY and subscriptions)
    if winners == ["open"]:
        assert row.billing_mode is BillingMode.PREPAID
        assert len(subscriptions) == 1
        assert _internal_audits(world, tenant) == 0
    else:
        assert row.billing_mode is BillingMode.INTERNAL_METERED_ONLY
        assert subscriptions == []
        assert _internal_audits(world, tenant) == 1
    # 月费为 0：不写账本，钱包始终未动。
    assert world.fee_rows(tenant) == []
    assert _wallet(world, tenant) == (Decimal(0), 0)
    return winners[0]


def test_an_opening_committed_while_internal_metering_waits_makes_it_409(
    allowance_mysql_world, monkeypatch
) -> None:
    """§7「内部计量的旧快照」与「开通与内部计量并发」先开通：内部计量已查到客户、正等钱包锁时，
    开通提交；内部计量锁后的普通读看得到这份订阅 → 409，不写库。"""
    world = allowance_mysql_world
    tenant = _uncredentialed(world)
    gate = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "get_by_idempotency_key",
        gate.wrap(subscription_repository.get_by_idempotency_key),
    )
    outcomes: dict[str, object] = {}
    opener = _run(outcomes, "open", lambda: _open_free(world, tenant))
    internal = _run(outcomes, "internal", lambda: _enable_internal(world, tenant))

    opener.start()
    try:
        gate.wait_reached()
        before = world.tenant_row(tenant)
        internal.start()
        # 内部计量的事务 0 已取到客户 id，主事务等在开通持有的钱包锁上。
        _wait_until_waiting_on(world, "wallets")
    finally:
        gate.released.set()
        _join(opener, internal)

    assert isinstance(outcomes["open"], OpenedSubscription), outcomes["open"]
    refused = outcomes["internal"]
    assert isinstance(refused, InternalMeteringNotEligible), refused
    assert (refused.code, refused.http_status) == ("INTERNAL_METERING_NOT_ELIGIBLE", 409)
    assert _assert_one_winner(world, tenant, outcomes) == "open"
    after = world.tenant_row(tenant)
    # 内部计量什么都没写：版本只因开通公布额度 +1，没有计费模式的出站事件。
    assert after.status_version == before.status_version + 1
    assert world.outbox(tenant, "tenant.billing_mode_changed") == []
    [subscription] = world.subscriptions_of(tenant)
    assert subscription.monthly_fee == Decimal(0)
    assert subscription.status is SubscriptionStatus.ACTIVE
    assert world.verify(tenant) == []


def test_internal_metering_committed_first_makes_the_opening_409(
    allowance_mysql_world, monkeypatch
) -> None:
    """§7「开通与内部计量并发」先内部计量：内部计量停在锁后查订阅之后（钱包、租户锁都在手里），
    开通等钱包锁；内部计量提交后，开通锁内读到 `INTERNAL_METERED_ONLY` → 409，什么都不写。"""
    world = allowance_mysql_world
    tenant = _uncredentialed(world)
    gate = Gate()
    monkeypatch.setattr(
        subscription_repository,
        "tenant_has_subscription",
        gate.wrap(subscription_repository.tenant_has_subscription, after=True),
    )
    outcomes: dict[str, object] = {}
    internal = _run(outcomes, "internal", lambda: _enable_internal(world, tenant))
    opener = _run(outcomes, "open", lambda: _open_free(world, tenant))

    internal.start()
    try:
        gate.wait_reached()
        opener.start()
        _wait_until_waiting_on(world, "wallets")
    finally:
        gate.released.set()
        _join(internal, opener)

    assert isinstance(outcomes["internal"], CustomerDetail), outcomes["internal"]
    refused = outcomes["open"]
    assert isinstance(refused, SubscriptionNotEligible), refused
    assert _assert_one_winner(world, tenant, outcomes) == "internal"
    footprint = world.footprint(tenant)
    assert (footprint["subscriptions"], footprint["periods"], footprint["changes"]) == (0, 0, 0)
    assert footprint["audits"] == 0


@pytest.mark.parametrize("first", ["open", "internal"])
def test_opening_and_internal_metering_running_freely_have_one_winner(
    allowance_mysql_world, first
) -> None:
    """不停在任何地方、同时出发：无论谁先，恰好一个成功、另一个 409，没有死锁或锁等待超时。"""
    world = allowance_mysql_world
    tenant = _uncredentialed(world)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def after_barrier(action: Callable[[], object]) -> Callable[[], object]:
        def run() -> object:
            barrier.wait(GATE_SECONDS)
            return action()

        return run

    actions = {
        "open": after_barrier(lambda: _open_free(world, tenant)),
        "internal": after_barrier(lambda: _enable_internal(world, tenant)),
    }
    order = [first, *(name for name in actions if name != first)]
    threads = [_run(outcomes, name, actions[name]) for name in order]
    for thread in threads:
        thread.start()
    _join(*threads)

    _assert_one_winner(world, tenant, outcomes)
