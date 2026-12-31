"""Opening a subscription, publishing the allowance, charging a period (gate #952 v9; AIH-TASK-313).

设计 §7 在这里覆盖的行（并发的几行在 test_subscription_concurrency.py）：

- **开通幂等**：同键重发只有一份订阅、一行账本，返回那份订阅**现在**的状态（改过条款也一样）；
  同键不同内容 409 `IDEMPOTENCY_CONFLICT`；读到旧值之后撞唯一约束，按重放或 409 处理；
- **开通余额不足**：余额差 0.01 时 409，订阅、账期、账本、审计、出站事件、版本都没有变化；
  月费 0.01、钱包 −0.50 也一样；
- **月费为 0、有欠款时开通**：钱包 −0.50（以及恰好为 0）时开通成功、立即放行，没有账本行，
  通知为 `ALLOWANCE_RESTORED`；同一客户没有额度的项目仍被拦；
- **余额为 0 仍可用**的服务一半：余额恰好等于月费时开通，停机事件的版本大于「有额度」的版本，
  项目照常放行；
- **事务中途失败**：在每个写入点之后注入失败，全部回滚；重跑之后只有一次效果；
- 以及 §2.5 的其余错误码（已有未结束的订阅、不可收费、已关户、404、422）、
  `created_by` 必填、公布值没变时什么都不写、由有变无时操作者为系统。

SQLite 与真 MySQL 各一遍（`allowance_world`）；没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半
skip —— **skip 不是 pass**，CI 设了它。时间一律由世界的冻结时钟注入。
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import pytest
from sqlalchemy import event, update
from subscription_world import ALLOWANCE, FEE, OPEN_REASON, AllowanceWorld
from test_usage_billing import T0

from app.models.auth import AuditAction, User, UserRole, UserStatus
from app.models.notifications import NotificationType
from app.models.subscriptions import ProjectSubscription, SubscriptionStatus
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    BillingStatus,
    EffectiveStatus,
    IntegrationStatus,
    Project,
    ReasonCode,
    Tenant,
    compose_effective_status,
)
from app.models.wallet import ReferenceType
from app.repositories import subscriptions as subscription_repository
from app.repositories import wallet as wallet_repository
from app.repositories.wallet import EVENT_BILLING_STATUS_CHANGED
from app.services import subscriptions
from app.services.customers import CustomerNotFound
from app.services.integration_access import ProjectNotFound
from app.services.project_integration import AccountClosed
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED
from app.services.subscriptions import (
    SubscriptionAlreadyOpen,
    SubscriptionIdempotencyConflict,
    SubscriptionInsufficientBalance,
    SubscriptionNotEligible,
    SubscriptionRequestInvalid,
    publish_allowance,
)

# 开通在 T0（整秒）：吉隆坡时间 9 月 29 日 16:30，推一个月是 10 月 29 日 16:30。
ENDS = dt.datetime(2026, 10, 29, 8, 30, 0)
NEXT_CHARGE = ENDS - dt.timedelta(hours=24)
ZERO = Decimal(0)


def _funded(world: AllowanceWorld, amount: str | Decimal | None = "100"):
    tenant = world.tenant()
    if amount is not None:
        world.fund(tenant, amount)
    return tenant


def _effective(world: AllowanceWorld, tenant) -> tuple[EffectiveStatus, ReasonCode | None]:
    """The project's effective status, the published allowance read the way access.py does."""
    with world.factory() as session:
        row = session.get(Tenant, tenant.id)
        assert row is not None
        allowance = subscription_repository.allowance_available(
            session, tenant.id, tenant.project_id
        )
        project = session.get(Project, tenant.project_id)
        assert project is not None
        return compose_effective_status(
            row.account_status,
            row.billing_status,
            row.billing_mode,
            project.integration_status,
            allowance_available=allowance,
        )


# --- 正常路径 ------------------------------------------------------------------------


def test_opening_charges_period_one_and_publishes_the_allowance(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)

    opened = world.open(tenant)

    assert opened.created is True
    view = opened.subscription
    [row] = world.subscriptions_of(tenant)
    assert view.subscription_id == row.public_id
    assert view.project_id == tenant.project_public_id
    assert (view.status, view.allowance_available, view.cancel_at_period_end) == (
        SubscriptionStatus.ACTIVE,
        True,
        False,
    )
    assert (view.monthly_fee, view.allowance_amount) == (FEE, ALLOWANCE)
    assert (view.current_ends_at, view.next_charge_at, view.created_at) == (ENDS, NEXT_CHARGE, T0)
    assert (view.shortfall_at, view.past_due_at, view.ended_at) == (None, None, None)
    # 订阅行：起点是开通时刻，第 1 期，开通的管理员。
    assert (row.anchor_at, row.anchor_index, row.last_sequence) == (T0, 0, 1)
    assert row.created_by == world.admin.id
    assert len(row.request_fingerprint) == 64

    [period] = world.periods_of(row.public_id)
    assert (period.sequence, period.starts_at, period.ends_at, period.usable_from) == (
        1,
        T0,
        ENDS,
        T0,
    )
    assert (period.fee, period.allowance_granted, period.allowance_used) == (FEE, ALLOWANCE, ZERO)
    assert (period.warned_at, period.exhausted_at) == (None, None)

    # 月费：一行账本，来源是账期的 public_id，操作者是管理员。
    [fee] = world.fee_rows(tenant)
    assert fee.amount == -FEE
    assert (fee.reference_type, fee.reference_id) == (
        ReferenceType.SUBSCRIPTION_PERIOD,
        period.public_id,
    )
    assert fee.created_by == world.admin.id
    assert fee.metadata_json == {"subscription": row.public_id, "sequence": 1}
    assert world.balance(tenant) == Decimal(70)
    assert world.verify(tenant) == []

    # 充值是版本 1，公布「有额度」是版本 2；余额仍为正，没有停机。
    tenant_row = world.tenant_row(tenant)
    assert (tenant_row.billing_status, tenant_row.status_version) == (BillingStatus.ACTIVE, 2)
    assert world.allowance_changes(tenant) == [(2, True)]
    [payload] = world.outbox(tenant, EVENT_SUBSCRIPTION_CHANGED)
    assert Decimal(payload.pop("balance")) == Decimal(100)
    assert payload == {
        "notice": None,
        "project_id": tenant.project_public_id,
        "allowance_available": True,
        "status_version": 2,
    }

    opened_audit, published_audit = world.subscription_audits()
    assert opened_audit.action is AuditAction.SUBSCRIPTION_OPENED
    assert (opened_audit.entity_id, opened_audit.actor_user_id) == (row.public_id, world.admin.id)
    assert (opened_audit.reason, opened_audit.before_state) == (OPEN_REASON, None)
    assert json.loads(opened_audit.after_state or "{}") == {
        "project_id": tenant.project_public_id,
        "status": "ACTIVE",
        "monthly_fee": "30.00000000",
        "allowance_amount": "10.00000000",
    }
    assert published_audit.action is AuditAction.SUBSCRIPTION_ALLOWANCE_CHANGED
    assert (published_audit.entity_id, published_audit.actor_user_id) == (
        row.public_id,
        world.admin.id,
    )
    assert json.loads(published_audit.before_state or "{}") == {"allowance_available": False}
    assert json.loads(published_audit.after_state or "{}") == {"allowance_available": True}


def test_a_fee_equal_to_the_balance_suspends_after_the_allowance_version(
    allowance_world,
) -> None:
    """§7「余额为 0 仍可用」：先公布、后扣费，停机事件的版本大于「有额度」的版本。"""
    world = allowance_world
    tenant = _funded(world, FEE)

    world.open(tenant)

    assert world.balance(tenant) == ZERO
    tenant_row = world.tenant_row(tenant)
    assert (tenant_row.billing_status, tenant_row.status_version) == (BillingStatus.SUSPENDED, 3)
    [published] = world.outbox(tenant, EVENT_SUBSCRIPTION_CHANGED)
    suspended = world.outbox(tenant, EVENT_BILLING_STATUS_CHANGED)[-1]
    assert suspended["billing_status"] == "SUSPENDED"
    assert published["status_version"] == 2
    assert suspended["status_version"] == 3 > published["status_version"]
    # 公布时余额仍为正：AI 本来就在用，不发「已恢复」。
    assert published["notice"] is None
    assert world.allowance_changes(tenant) == [(2, True)]
    # 钱包为 0，但这个项目有额度：照常放行。
    assert _effective(world, tenant) == (EffectiveStatus.ALLOW_AI, None)


@pytest.mark.parametrize("balance", ["0", "-0.5"])
def test_a_zero_fee_opens_with_a_debt_and_lets_ai_through(allowance_world, balance) -> None:
    """§7「月费为 0、有欠款时开通」：不看余额，立即放行，没有账本行；同一客户的 CRM 仍被拦。"""
    world = allowance_world
    tenant = _funded(world, None)
    if Decimal(balance) < 0:
        world.debit(tenant, Decimal(balance).copy_negate())
    crm = world.project(tenant.public_id, "CRM")
    version_before = world.tenant_row(tenant).status_version

    opened = world.open(tenant, fee="0")

    assert opened.created is True
    assert opened.subscription.allowance_available is True
    assert world.fee_rows(tenant) == []
    assert world.balance(tenant) == Decimal(balance)
    [period] = world.periods_of(opened.subscription.subscription_id)
    assert period.fee == ZERO
    tenant_row = world.tenant_row(tenant)
    assert tenant_row.billing_status is BillingStatus.SUSPENDED
    assert tenant_row.status_version == version_before + 1
    [payload] = world.outbox(tenant, EVENT_SUBSCRIPTION_CHANGED)
    # 锁内 SUSPENDED：AI 刚从停用恢复。
    assert payload["notice"] == NotificationType.ALLOWANCE_RESTORED.value
    assert Decimal(payload["balance"]) == Decimal(balance)
    assert payload["status_version"] == version_before + 1
    assert _effective(world, tenant) == (EffectiveStatus.ALLOW_AI, None)
    assert _effective(world, crm) == (EffectiveStatus.BLOCK_AI, ReasonCode.BALANCE_NOT_POSITIVE)
    assert world.verify(tenant) == []


# --- 开通余额不足 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("funded", "debited", "fee"),
    [("29.99", None, "30"), (None, "0.5", "0.01")],
    ids=["short_by_one_cent", "a_debt_and_a_cent_fee"],
)
def test_a_short_balance_is_409_and_writes_nothing(allowance_world, funded, debited, fee) -> None:
    world = allowance_world
    tenant = _funded(world, funded)
    if debited is not None:
        world.debit(tenant, debited)
    before = world.footprint(tenant)

    with pytest.raises(SubscriptionInsufficientBalance) as raised:
        world.open(tenant, fee=fee)

    assert (raised.value.code, raised.value.http_status) == (
        "SUBSCRIPTION_INSUFFICIENT_BALANCE",
        409,
    )
    assert world.footprint(tenant) == before
    assert before["subscriptions"] == before["periods"] == before["audits"] == 0


# --- 开通幂等 ------------------------------------------------------------------------


def test_the_same_key_replays_the_current_state(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    first = world.open(tenant, key="open-replayed")
    after_first = world.footprint(tenant)

    again = world.open(tenant, key="open-replayed")

    assert again.created is False
    assert again.subscription == first.subscription
    assert world.footprint(tenant) == after_first
    assert len(world.fee_rows(tenant)) == 1

    # 订阅改过条款、又结束了：重发返回它**现在**的状态，仍不写库。
    with world.factory() as session:
        session.execute(
            update(ProjectSubscription)
            .where(ProjectSubscription.public_id == first.subscription.subscription_id)
            .values(
                monthly_fee=Decimal(40),
                status=SubscriptionStatus.ENDED,
                allowance_available=False,
                next_charge_at=None,
                ended_at=T0,
            )
        )
        session.commit()
    ended = world.footprint(tenant)

    later = world.open(tenant, key="open-replayed")

    assert later.created is False
    assert later.subscription.subscription_id == first.subscription.subscription_id
    assert (later.subscription.status, later.subscription.monthly_fee) == (
        SubscriptionStatus.ENDED,
        Decimal(40),
    )
    assert later.subscription.allowance_available is False
    assert world.footprint(tenant) == ended


@pytest.mark.parametrize(
    "change",
    [{"fee": "31"}, {"allowance": "11"}, {"reason": "Another fictional reason"}],
    ids=["fee", "allowance", "reason"],
)
def test_the_same_key_with_other_content_is_409(allowance_world, change) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant, key="open-conflict")
    before = world.footprint(tenant)

    with pytest.raises(SubscriptionIdempotencyConflict) as raised:
        world.open(tenant, key="open-conflict", **change)

    assert (raised.value.code, raised.value.http_status) == ("IDEMPOTENCY_CONFLICT", 409)
    assert world.footprint(tenant) == before


def test_the_key_is_checked_before_anything_else(allowance_world) -> None:
    """§4 第 2 步：先判幂等键。另一个客户用同一个键是冲突；同键重发在关户之后照样重放。"""
    world = allowance_world
    tenant = _funded(world)
    other = _funded(world)
    first = world.open(tenant, key="open-shared")

    with pytest.raises(SubscriptionIdempotencyConflict):
        world.open(other, key="open-shared")

    world.set_account_status(tenant, AccountStatus.CLOSED)
    replayed = world.open(tenant, key="open-shared")
    assert (replayed.created, replayed.subscription.subscription_id) == (
        False,
        first.subscription.subscription_id,
    )
    assert world.subscriptions_of(other) == []


def test_a_unique_conflict_after_a_stale_read_is_replayed(allowance_world, monkeypatch) -> None:
    """读到「没有」之后撞上已提交的同键行（及同一项目的未结束订阅）：回滚后重判为重放。"""
    world = allowance_world
    tenant = _funded(world)
    first = world.open(tenant, key="open-raced")
    after_first = world.footprint(tenant)
    _stale_once(monkeypatch, "get_by_idempotency_key", "get_open_subscription")

    again = world.open(tenant, key="open-raced")

    assert (again.created, again.subscription.subscription_id) == (
        False,
        first.subscription.subscription_id,
    )
    assert world.footprint(tenant) == after_first


def test_a_unique_conflict_on_another_customers_key_is_409(allowance_world, monkeypatch) -> None:
    world = allowance_world
    tenant = _funded(world)
    other = _funded(world)
    world.open(tenant, key="open-raced-elsewhere")
    before = world.footprint(other)
    _stale_once(monkeypatch, "get_by_idempotency_key")

    with pytest.raises(SubscriptionIdempotencyConflict):
        world.open(other, key="open-raced-elsewhere")

    assert world.footprint(other) == before


def _stale_once(monkeypatch, *names: str) -> None:
    """The first call of each named read returns None, as a read before the other commit would."""
    for name in names:
        real = getattr(subscription_repository, name)
        calls = {"count": 0}

        def stale(*args, _real=real, _calls=calls, **kwargs):
            _calls["count"] += 1
            if _calls["count"] == 1:
                return None
            return _real(*args, **kwargs)

        monkeypatch.setattr(subscription_repository, name, stale)


# --- §2.5 的其余错误码 -----------------------------------------------------------------


def test_a_second_opening_of_an_open_project_is_409(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    before = world.footprint(tenant)

    with pytest.raises(SubscriptionAlreadyOpen) as raised:
        world.open(tenant)

    assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_ALREADY_OPEN", 409)
    assert world.footprint(tenant) == before


@pytest.mark.parametrize("case", ["internal_metering", "account_disabled", "project_disabled"])
def test_an_ineligible_customer_or_project_is_409(allowance_world, case) -> None:
    world = allowance_world
    tenant = _funded(world)
    if case == "internal_metering":
        world.set_billing_mode(tenant, BillingMode.INTERNAL_METERED_ONLY)
    elif case == "account_disabled":
        world.set_account_status(tenant, AccountStatus.DISABLED)
    else:
        world.set_project_status(tenant, IntegrationStatus.DISABLED)
    before = world.footprint(tenant)

    with pytest.raises(SubscriptionNotEligible) as raised:
        world.open(tenant, fee="0")

    assert (raised.value.code, raised.value.http_status) == ("SUBSCRIPTION_NOT_ELIGIBLE", 409)
    assert world.footprint(tenant) == before


def test_a_closed_account_is_409_before_not_eligible(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.set_account_status(tenant, AccountStatus.CLOSED)
    world.set_project_status(tenant, IntegrationStatus.DISABLED)
    before = world.footprint(tenant)

    with pytest.raises(AccountClosed) as raised:
        world.open(tenant)

    assert (raised.value.code, raised.value.http_status) == ("ACCOUNT_CLOSED", 409)
    assert world.footprint(tenant) == before


def test_an_unknown_customer_or_someone_elses_project_is_404(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    other = _funded(world)

    with pytest.raises(CustomerNotFound):
        subscriptions.open_subscription(
            world.factory,
            actor=world.admin,
            customer_id="00000000-0000-4000-8000-000000000000",
            project_id=tenant.project_public_id,
            monthly_fee=FEE,
            allowance_amount=ALLOWANCE,
            reason=OPEN_REASON,
            idempotency_key="open-unknown",
            context=subscriptions.SYSTEM_CONTEXT,
            clock=world.clock,
        )
    with pytest.raises(ProjectNotFound):
        subscriptions.open_subscription(
            world.factory,
            actor=world.admin,
            customer_id=tenant.public_id,
            project_id=other.project_public_id,
            monthly_fee=FEE,
            allowance_amount=ALLOWANCE,
            reason=OPEN_REASON,
            idempotency_key="open-elsewhere",
            context=subscriptions.SYSTEM_CONTEXT,
            clock=world.clock,
        )
    assert world.subscriptions_of(tenant) == world.subscriptions_of(other) == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"fee": "-0.01"}, "monthly_fee"),
        ({"fee": "0.000000001"}, "monthly_fee"),
        ({"fee": "1000000000000"}, "monthly_fee"),
        ({"allowance": "0"}, "allowance_amount"),
        ({"allowance": "-1"}, "allowance_amount"),
        ({"reason": "   "}, "reason"),
        ({"reason": "x" * 256}, "reason"),
        ({"key": ""}, "idempotency_key"),
        ({"key": " padded"}, "idempotency_key"),
        ({"key": "k" * 129}, "idempotency_key"),
    ],
)
def test_an_invalid_request_is_422_and_names_the_field(allowance_world, change, field) -> None:
    world = allowance_world
    tenant = _funded(world)
    before = world.footprint(tenant)

    with pytest.raises(SubscriptionRequestInvalid) as raised:
        world.open(tenant, **change)

    assert (raised.value.code, raised.value.http_status) == ("VALIDATION_ERROR", 422)
    assert field in raised.value.message
    assert world.footprint(tenant) == before


def test_a_float_amount_is_422(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)

    with pytest.raises(SubscriptionRequestInvalid):
        subscriptions.open_subscription(
            world.factory,
            actor=world.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            monthly_fee=30.0,  # type: ignore[arg-type]
            allowance_amount=ALLOWANCE,
            reason=OPEN_REASON,
            idempotency_key="open-float",
            context=subscriptions.SYSTEM_CONTEXT,
            clock=world.clock,
        )


def test_an_admin_opening_must_name_its_actor(allowance_world) -> None:
    """`created_by` 必填：数据库允许为空（给自助接口），服务层缺了就拒绝。"""
    world = allowance_world
    tenant = _funded(world)
    anonymous = User(role=UserRole.ADMIN, status=UserStatus.ACTIVE)
    readonly = User(id=world.admin.id, role=UserRole.ADMIN_READONLY, status=UserStatus.ACTIVE)
    before = world.footprint(tenant)

    with pytest.raises(ValueError, match="created_by"):
        world.open(tenant, actor=anonymous)
    with pytest.raises(PermissionError):
        world.open(tenant, actor=readonly)

    assert world.footprint(tenant) == before


# --- 事务中途失败 -----------------------------------------------------------------------


class Injected(Exception):
    """A failure injected right after one write of the opening transaction."""


# (语句开头, 第几次)：开通事务里依次发生的每一次写入。
WRITES = [
    ("insert into project_subscriptions", 1),
    ("insert into audit_logs", 1),
    ("insert into subscription_periods", 1),
    ("update project_subscriptions", 1),
    ("update tenants", 1),
    ("insert into domain_outbox", 1),
    ("update project_status_deliveries", 1),
    ("insert into subscription_allowance_changes", 1),
    ("insert into audit_logs", 2),
    ("insert into wallet_transactions", 1),
]


@pytest.mark.parametrize(("prefix", "nth"), WRITES)
def test_a_failure_after_any_write_rolls_everything_back(allowance_world, prefix, nth) -> None:
    """§7「事务中途失败」：注入失败后什么都没留下；重跑只有一次效果（INV-2、INV-13）。"""
    world = allowance_world
    tenant = _funded(world)
    before = world.footprint(tenant)
    engine = world.factory.kw["bind"]
    seen = {"count": 0}

    def fail_after(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        if " ".join(statement.replace("`", "").lower().split()).startswith(prefix):
            seen["count"] += 1
            if seen["count"] == nth:
                raise Injected(prefix)

    event.listen(engine, "after_cursor_execute", fail_after)
    try:
        with pytest.raises(Injected):
            world.open(tenant, key="open-injected")
    finally:
        event.remove(engine, "after_cursor_execute", fail_after)

    assert seen["count"] == nth
    assert world.footprint(tenant) == before

    opened = world.open(tenant, key="open-injected")

    assert opened.created is True
    after = world.footprint(tenant)
    assert (after["subscriptions"], after["periods"], after["changes"]) == (1, 1, 1)
    assert after["ledger"] == before["ledger"] + 1
    assert after["audits"] == 2
    assert world.balance(tenant) == Decimal(70)
    assert world.verify(tenant) == []


# --- 公布额度 -------------------------------------------------------------------------


def _publish(world: AllowanceWorld, tenant, available: bool, **options) -> bool:
    """Lock wallet and tenant, publish, commit — the way the scan will."""
    with world.factory() as session:
        wallet = wallet_repository.lock_wallet(session, tenant.id)
        assert wallet is not None
        locked = wallet_repository.lock_tenant(session, tenant.id)
        subscription = subscription_repository.get_open_subscription(
            session, tenant.id, tenant.project_id
        )
        assert subscription is not None
        changed = publish_allowance(
            session,
            subscription=subscription,
            tenant=locked,
            project_public_id=tenant.project_public_id,
            available=available,
            balance=wallet.balance,
            now=T0 + dt.timedelta(hours=1),
            **options,
        )
        session.commit()
        return changed


def test_publishing_the_same_value_writes_nothing(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    before = world.footprint(tenant)

    assert _publish(world, tenant, True) is False

    assert world.footprint(tenant) == before


def test_publishing_no_allowance_is_one_version_one_row_one_event(allowance_world) -> None:
    """由有变无（扫描的写法）：版本 +1，历史行用新版本，通知由调用方给，审计的操作者是系统。"""
    world = allowance_world
    tenant = _funded(world)
    opened = world.open(tenant)
    version = world.tenant_row(tenant).status_version

    changed = _publish(world, tenant, False, removed_notice=NotificationType.ALLOWANCE_EXHAUSTED)

    assert changed is True
    [row] = world.subscriptions_of(tenant)
    assert row.allowance_available is False
    assert row.updated_at == T0 + dt.timedelta(hours=1)
    assert world.tenant_row(tenant).status_version == version + 1
    assert world.allowance_changes(tenant) == [(version, True), (version + 1, False)]
    payload = world.outbox(tenant, EVENT_SUBSCRIPTION_CHANGED)[-1]
    assert Decimal(payload.pop("balance")) == Decimal(70)
    assert payload == {
        "notice": "ALLOWANCE_EXHAUSTED",
        "project_id": tenant.project_public_id,
        "allowance_available": False,
        "status_version": version + 1,
    }
    audit = world.subscription_audits()[-1]
    assert audit.action is AuditAction.SUBSCRIPTION_ALLOWANCE_CHANGED
    assert audit.entity_id == opened.subscription.subscription_id
    assert (audit.actor_user_id, audit.actor_role, audit.reason) == (None, "SYSTEM", None)
    assert json.loads(audit.after_state or "{}") == {"allowance_available": False}
    assert _effective(world, tenant) == (EffectiveStatus.ALLOW_AI, None)


def test_publishing_on_a_closed_tenant_refuses_and_writes_nothing(allowance_world) -> None:
    world = allowance_world
    tenant = _funded(world)
    world.open(tenant)
    world.set_account_status(tenant, AccountStatus.CLOSED)
    before = world.footprint(tenant)

    with pytest.raises(AccountClosed):
        _publish(world, tenant, False)

    assert world.footprint(tenant) == before
