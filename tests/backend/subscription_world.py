"""Shared world of the subscription allowance tests (design gate #952 v9, AIH-TASK-312).

test_usage_billing.py 的 `World`（服务建的租户、价格、规则，冻结时钟）加上**直接写库**的订阅与账期
（`subscribe`），经开通服务的 `open`（AIH-TASK-313）、经改条款、取消、撤回服务的 `terms`、
`cancel`、`withdraw`（AIH-TASK-314），扫描的 `sweep` 与 `use_up`（AIH-TASK-316），以及读回的帮手：
有效状态、订阅、账期、
变化历史、月费账本行、订阅审计。fixture 在 tests/backend/conftest.py 里注册：

- `allowance_world`：SQLite 与真 MySQL 各一遍；
- `allowance_mysql_world`：只在真 MySQL 上。

没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip（skip 不算通过，CI 设了它）。

⚠️ 这个模块被 conftest 导入时还没执行 `pytest_configure`（xdist 换库名），所以 test_usage_billing
在 fixture 里才导入（它在模块顶层读库地址），与 ai_mysql_world.py 同一个写法。

⚠️ MySQL 上账期与变化历史拒绝 DELETE（触发器），订阅与账期又引用 `clean` 要删的租户、项目：每条用例
前后先关外键检查 TRUNCATE 这三张表与 `notifications`，再交给 test_usage_billing 的 `clean`。

通知的投递（AIH-TASK-319）：`deliver_notices` 依次投递该客户 PENDING 的通知类事件，`notices` 读回
门户通知。调用方先把 app/tasks/outbox.py 接到 `factory` 上（`wire_outbox`）。没有 world 的用例用
模块级的 `wire_outbox_to` 与 `deliver_pending_notices`（AIH-TASK-322）。

管理端订阅接口的 HTTP 用例（AIH-TASK-322）用 `http_worlds`：SQLite 那一半所有连接共用一条
（TestClient 在线程池里跑端点），MySQL 那一半与 `allowance_world` 相同。
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models.auth import AuditLog, DomainOutbox, OutboxStatus, User
from app.models.notifications import Notification
from app.models.subscriptions import (
    ProjectSubscription,
    SubscriptionAllowanceChange,
    SubscriptionPeriod,
    SubscriptionStatus,
)
from app.models.tenancy import (
    BillingMode,
    EffectiveStatus,
    IntegrationStatus,
    Project,
    ReasonCode,
    Tenant,
    compose_effective_status,
)
from app.models.wallet import ReferenceType, TransactionType, Wallet, WalletTransaction
from app.repositories import subscriptions as subscription_repository
from app.repositories import wallet as wallet_repository
from app.services.auth import RequestContext
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED
from app.services.subscription_sweep import SweepResult, sweep_subscriptions
from app.services.subscriptions import (
    ENTITY_SUBSCRIPTION,
    OpenedSubscription,
    SubscriptionView,
    cancel_subscription,
    change_terms,
    open_subscription,
    withdraw_cancel,
)

DAY = dt.timedelta(days=1)
FEE = Decimal("30")
ALLOWANCE = Decimal("10")
OPEN_REASON = "Fictional subscription opened for a test"
CHANGE_REASON = "Fictional subscription change for a test"
OPEN_CONTEXT = RequestContext(ip_address="203.0.113.31", user_agent="subscription-test")

_SUBSCRIPTION_TABLES = (
    # 通知行引用租户与项目（AIH-TASK-319 的投递会写它们）。
    "notifications",
    "subscription_allowance_changes",
    "subscription_periods",
    "project_subscriptions",
)
_NUMBERS = itertools.count(1)


@dataclass(frozen=True)
class PeriodSpec:
    """One period to insert; `usable_from` defaults to `starts_at`."""

    starts_at: dt.datetime
    ends_at: dt.datetime
    granted: Decimal
    used: Decimal = Decimal(0)
    usable_from: dt.datetime | None = None


class AllowanceWorld:
    """A test_usage_billing `World` (every attribute not defined here is its) with subscriptions."""

    def __init__(self, billing: Any) -> None:
        self.billing = billing
        self.factory: sessionmaker[Session] = billing.factory

    def __getattr__(self, name: str) -> Any:
        # Only reached for names not found here; `billing` itself must never be delegated.
        if name == "billing":
            raise AttributeError(name)
        return getattr(self.billing, name)

    # -- writing the rows directly --

    def subscribe(
        self,
        tenant: Any,
        *periods: PeriodSpec,
        status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    ) -> list[int]:
        """A subscription of the tenant's project with `periods` (sequence 1, 2, … in the order
        given); returns the period row ids. `ENDED` / `PAST_DUE` carry what their CHECKs want."""
        assert periods
        last = periods[-1]
        first = periods[0]
        ended = status is SubscriptionStatus.ENDED
        with self.factory() as session:
            subscription = ProjectSubscription(
                public_id=str(uuid.uuid4()),
                tenant_id=tenant.id,
                project_id=tenant.project_id,
                status=status,
                monthly_fee=FEE,
                allowance_amount=last.granted,
                anchor_at=first.starts_at,
                anchor_index=len(periods) - 1,
                last_sequence=len(periods),
                current_ends_at=last.ends_at,
                next_charge_at=None if ended else last.ends_at - DAY,
                cancel_at_period_end=False,
                idempotency_key=f"allowance-test-{next(_NUMBERS)}",
                request_fingerprint="0" * 64,
                allowance_available=status is SubscriptionStatus.ACTIVE,
                past_due_at=last.ends_at if status is SubscriptionStatus.PAST_DUE else None,
                ended_at=last.ends_at if ended else None,
                created_by=None,
                created_at=first.starts_at,
                updated_at=first.starts_at,
            )
            session.add(subscription)
            session.flush()
            rows = []
            for sequence, spec in enumerate(periods, start=1):
                row = SubscriptionPeriod(
                    public_id=str(uuid.uuid4()),
                    subscription_id=subscription.id,
                    tenant_id=tenant.id,
                    project_id=tenant.project_id,
                    sequence=sequence,
                    starts_at=spec.starts_at,
                    ends_at=spec.ends_at,
                    usable_from=spec.usable_from or spec.starts_at,
                    fee=FEE,
                    allowance_granted=spec.granted,
                    allowance_used=spec.used,
                    warned_at=None,
                    exhausted_at=None,
                )
                session.add(row)
                rows.append(row)
            session.commit()
            return [int(row.id) for row in rows]

    def set_billing_mode(self, tenant: Any, mode: BillingMode) -> None:
        with self.factory() as session:
            session.execute(update(Tenant).where(Tenant.id == tenant.id).values(billing_mode=mode))
            session.commit()

    def set_project_status(self, tenant: Any, status: IntegrationStatus) -> None:
        with self.factory() as session:
            session.execute(
                update(Project)
                .where(Project.id == tenant.project_id)
                .values(integration_status=status)
            )
            session.commit()

    def debit(self, tenant: Any, amount: str | Decimal) -> None:
        """Take `amount` out of the wallet through the ledger; the balance may go negative."""
        with self.factory() as session:
            wallet_repository.post_transaction(
                session,
                tenant_id=tenant.id,
                transaction_type=TransactionType.ADJUSTMENT_DEBIT,
                amount=-Decimal(amount),
                reference_type=ReferenceType.ADMIN_ADJUSTMENT,
                reference_id=f"debit-{next(_NUMBERS)}",
                now=self.clock(),
                created_by=self.admin.id,
                description="Fictional debit for a subscription test",
                actor_role="ADMIN",
            )
            session.commit()

    # -- opening through the service (AIH-TASK-313) --

    def open(
        self,
        tenant: Any,
        *,
        fee: str | Decimal = FEE,
        allowance: str | Decimal = ALLOWANCE,
        key: str | None = None,
        reason: str = OPEN_REASON,
        actor: User | None = None,
    ) -> OpenedSubscription:
        """`open_subscription` for the tenant's project, as its admin, at the world's clock."""
        return open_subscription(
            self.factory,
            actor=actor if actor is not None else self.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            monthly_fee=Decimal(fee),
            allowance_amount=Decimal(allowance),
            reason=reason,
            idempotency_key=key if key is not None else f"open-{next(_NUMBERS)}",
            context=OPEN_CONTEXT,
            clock=self.clock,
        )

    # -- changing through the service (AIH-TASK-314) --

    def terms(
        self,
        tenant: Any,
        *,
        fee: str | Decimal | None = None,
        allowance: str | Decimal | None = None,
        reason: str = CHANGE_REASON,
        actor: User | None = None,
    ) -> SubscriptionView:
        """`change_terms` for the tenant's project; `None` leaves that term out of the request."""
        return change_terms(
            self.factory,
            actor=actor if actor is not None else self.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            monthly_fee=None if fee is None else Decimal(fee),
            allowance_amount=None if allowance is None else Decimal(allowance),
            reason=reason,
            context=OPEN_CONTEXT,
            clock=self.clock,
        )

    def cancel(
        self, tenant: Any, *, reason: str = CHANGE_REASON, actor: User | None = None
    ) -> SubscriptionView:
        return cancel_subscription(
            self.factory,
            actor=actor if actor is not None else self.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            reason=reason,
            context=OPEN_CONTEXT,
            clock=self.clock,
        )

    def withdraw(
        self, tenant: Any, *, reason: str = CHANGE_REASON, actor: User | None = None
    ) -> SubscriptionView:
        return withdraw_cancel(
            self.factory,
            actor=actor if actor is not None else self.admin,
            customer_id=tenant.public_id,
            project_id=tenant.project_public_id,
            reason=reason,
            context=OPEN_CONTEXT,
            clock=self.clock,
        )

    # -- the scan (AIH-TASK-316) --

    def sweep(self, at: dt.datetime) -> SweepResult:
        """One `sweep_subscriptions` run with the world's clock frozen at `at`."""
        self.clock.now = at
        return sweep_subscriptions(self.factory, clock=self.clock)

    def use_up(self, period_id: int, at: dt.datetime) -> None:
        """Mark the period used up the way usage billing leaves it (only allowed columns move)."""
        with self.factory() as session:
            session.execute(
                update(SubscriptionPeriod)
                .where(SubscriptionPeriod.id == period_id)
                .values(
                    allowance_used=SubscriptionPeriod.allowance_granted,
                    warned_at=at,
                    exhausted_at=at,
                )
            )
            session.commit()

    def effective(self, tenant: Any) -> tuple[EffectiveStatus, ReasonCode | None]:
        """The project's effective status, the published allowance read the way access.py does."""
        with self.factory() as session:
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

    def make_past_due(self, subscription_public_id: str, at: dt.datetime) -> None:
        """Write the row the way the scan's `PAST_DUE` transition leaves it (AIH-TASK-316)."""
        with self.factory() as session:
            session.execute(
                update(ProjectSubscription)
                .where(ProjectSubscription.public_id == subscription_public_id)
                .values(
                    status=SubscriptionStatus.PAST_DUE,
                    allowance_available=False,
                    past_due_at=at,
                    updated_at=at,
                )
            )
            session.commit()

    # -- reading back --

    def subscriptions_of(self, tenant: Any) -> list[ProjectSubscription]:
        """The tenant's subscriptions (every project), oldest first, detached."""
        statement = (
            select(ProjectSubscription)
            .where(ProjectSubscription.tenant_id == tenant.id)
            .order_by(ProjectSubscription.id)
        )
        with self.factory() as session:
            rows = list(session.execute(statement).scalars())
            for row in rows:
                session.expunge(row)
            return rows

    def periods_of(self, subscription_public_id: str) -> list[SubscriptionPeriod]:
        statement = (
            select(SubscriptionPeriod)
            .join(
                ProjectSubscription,
                ProjectSubscription.id == SubscriptionPeriod.subscription_id,
            )
            .where(ProjectSubscription.public_id == subscription_public_id)
            .order_by(SubscriptionPeriod.sequence)
        )
        with self.factory() as session:
            rows = list(session.execute(statement).scalars())
            for row in rows:
                session.expunge(row)
            return rows

    def allowance_changes(self, tenant: Any) -> list[tuple[int, bool]]:
        """`(status_version, available)` of the tenant's history rows, oldest first."""
        statement = (
            select(
                SubscriptionAllowanceChange.status_version, SubscriptionAllowanceChange.available
            )
            .where(SubscriptionAllowanceChange.tenant_id == tenant.id)
            .order_by(SubscriptionAllowanceChange.id)
        )
        with self.factory() as session:
            return [
                (int(version), bool(available)) for version, available in session.execute(statement)
            ]

    def fee_rows(self, tenant: Any) -> list[WalletTransaction]:
        statement = (
            select(WalletTransaction)
            .where(
                WalletTransaction.tenant_id == tenant.id,
                WalletTransaction.transaction_type == TransactionType.SUBSCRIPTION_FEE,
            )
            .order_by(WalletTransaction.wallet_sequence)
        )
        with self.factory() as session:
            rows = list(session.execute(statement).scalars())
            for row in rows:
                session.expunge(row)
            return rows

    def subscription_audits(self) -> list[AuditLog]:
        """Every audit row on a subscription, oldest first."""
        statement = (
            select(AuditLog)
            .where(AuditLog.entity_type == ENTITY_SUBSCRIPTION)
            .order_by(AuditLog.id)
        )
        with self.factory() as session:
            rows = list(session.execute(statement).scalars())
            for row in rows:
                session.expunge(row)
            return rows

    def outbox(self, tenant: Any, event_type: str) -> list[dict[str, Any]]:
        """The payloads of the tenant's outbox rows of this type, oldest first."""
        statement = (
            select(DomainOutbox.payload_json)
            .where(
                DomainOutbox.event_type == event_type,
                DomainOutbox.aggregate_id == tenant.public_id,
            )
            .order_by(DomainOutbox.id)
        )
        with self.factory() as session:
            return [json.loads(text) for text in session.execute(statement).scalars()]

    def footprint(self, tenant: Any) -> dict[str, object]:
        """Everything opening a subscription may write, as committed."""

        def count(model: type, *conditions: object) -> int:
            statement = select(func.count()).select_from(model).where(*conditions)
            return int(session.execute(statement).scalar_one())

        with self.factory() as session:
            found = session.get(Tenant, tenant.id)
            assert found is not None
            balance = session.execute(
                select(Wallet.balance).where(Wallet.tenant_id == tenant.id)
            ).scalar_one()
            return {
                "tenant": (
                    found.billing_status,
                    found.status_version,
                    found.status_changed_at,
                ),
                "balance": balance,
                "subscriptions": count(ProjectSubscription),
                "periods": count(SubscriptionPeriod),
                "changes": count(SubscriptionAllowanceChange),
                "ledger": count(WalletTransaction, WalletTransaction.tenant_id == tenant.id),
                "outbox": count(DomainOutbox, DomainOutbox.aggregate_id == tenant.public_id),
                "audits": count(AuditLog, AuditLog.entity_type == ENTITY_SUBSCRIPTION),
            }

    def period(self, period_id: int) -> SubscriptionPeriod:
        with self.factory() as session:
            found = session.get(SubscriptionPeriod, period_id)
            assert found is not None
            session.expunge(found)
            return found

    def used(self, period_id: int) -> Decimal:
        return self.period(period_id).allowance_used

    # -- notifications (AIH-TASK-319) --

    def wire_outbox(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Point app/tasks/outbox.py at this world's database (`wire_outbox_to`)."""
        wire_outbox_to(self.factory, monkeypatch)

    def last_outbox_id(self) -> int:
        """The newest outbox row id (0 if none): a mark for `deliver_notices` and `notices`."""
        with self.factory() as session:
            return int(session.execute(select(func.max(DomainOutbox.id))).scalar_one() or 0)

    def deliver_notices(
        self, tenant: Any, *, after: int = 0, event_type: str | None = None
    ) -> list[str]:
        """`deliver` every PENDING notification event of the tenant newer than `after`, oldest
        first (or only those of `event_type`); returns what each delivery said
        (`deliver_pending_notices`)."""
        return deliver_pending_notices(
            self.factory, tenant.public_id, after=after, event_type=event_type
        )

    def outbox_statuses(self, tenant: Any, event_type: str) -> list[OutboxStatus]:
        """The statuses of the tenant's outbox rows of this type, oldest first."""
        statement = (
            select(DomainOutbox.status)
            .where(
                DomainOutbox.event_type == event_type,
                DomainOutbox.aggregate_id == tenant.public_id,
            )
            .order_by(DomainOutbox.id)
        )
        with self.factory() as session:
            return list(session.execute(statement).scalars())

    def notices(self, tenant: Any, *, after: int = 0) -> list[Notification]:
        """The tenant's portal notifications from outbox rows after `after`, in outbox order."""
        statement = (
            select(Notification)
            .where(Notification.tenant_id == tenant.id, Notification.source_outbox_id > after)
            .order_by(Notification.source_outbox_id)
        )
        with self.factory() as session:
            rows = list(session.execute(statement).scalars())
            for row in rows:
                session.expunge(row)
            return rows

    def notification_emails(self, notices: list[Notification]) -> list[dict[str, Any]]:
        """The payloads of the email rows written for these notifications, oldest first."""
        from app.tasks import outbox as outbox_task

        statement = (
            select(DomainOutbox.payload_json)
            .where(
                DomainOutbox.event_type == outbox_task.EVENT_NOTIFICATION_EMAIL,
                DomainOutbox.aggregate_id.in_([notice.public_id for notice in notices]),
            )
            .order_by(DomainOutbox.id)
        )
        with self.factory() as session:
            return [json.loads(text) for text in session.execute(statement).scalars()]

    def subscription_events(self, tenant: Any) -> list[dict[str, Any]]:
        """The payloads of the tenant's `tenant.subscription_changed` rows, oldest first."""
        statement = (
            select(DomainOutbox.payload_json)
            .where(
                DomainOutbox.event_type == EVENT_SUBSCRIPTION_CHANGED,
                DomainOutbox.aggregate_id == tenant.public_id,
            )
            .order_by(DomainOutbox.id)
        )
        with self.factory() as session:
            return [json.loads(text) for text in session.execute(statement).scalars()]


# --- notifications without a world (AIH-TASK-319, AIH-TASK-322) -------------------------------


def wire_outbox_to(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    """Point app/tasks/outbox.py at `factory`; building an adapter fails the test.

    前端基址留空：通知类事件不需要它（与 test_notification_delivery 的 `_wire` 同一个写法）。
    """
    from app.core.config import Settings
    from app.tasks import outbox as outbox_task

    def no_adapter(_channel: object, _settings: object) -> object:
        raise AssertionError("notification events must not build a notification adapter")

    settings = Settings(frontend_base_url="", outbox_retry_base_seconds=60, outbox_max_attempts=3)
    monkeypatch.setattr(outbox_task, "_session_factory", lambda: factory)
    monkeypatch.setattr(outbox_task, "get_settings", lambda: settings)
    monkeypatch.setattr(outbox_task, "build_adapter", no_adapter)


def deliver_pending_notices(
    factory: sessionmaker[Session],
    tenant_public_id: str,
    *,
    after: int = 0,
    event_type: str | None = None,
) -> list[str]:
    """`deliver` every PENDING notification event of the tenant newer than `after`, oldest first
    (or only those of `event_type`); returns what each delivery said.

    投递前把这些行的 `next_retry_at` 提前到真实时钟之前：领取按真实时钟判断是否到期。
    """
    from app.services.auth import utc_now
    from app.tasks import outbox as outbox_task

    types = [event_type] if event_type is not None else sorted(outbox_task.NOTIFICATION_EVENTS)
    statement = (
        select(DomainOutbox.id)
        .where(
            DomainOutbox.aggregate_id == tenant_public_id,
            DomainOutbox.status == OutboxStatus.PENDING,
            DomainOutbox.event_type.in_(types),
            DomainOutbox.id > after,
        )
        .order_by(DomainOutbox.id)
    )
    with factory() as session:
        ids = [int(outbox_id) for outbox_id in session.execute(statement).scalars()]
        if ids:
            session.execute(
                update(DomainOutbox)
                .where(DomainOutbox.id.in_(ids))
                .values(next_retry_at=utc_now() - dt.timedelta(minutes=1))
            )
        session.commit()
    return [outbox_task.deliver(outbox_id) for outbox_id in ids]


# --- factories and fixtures -----------------------------------------------------------------


def wipe_subscriptions(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        try:
            for table in _SUBSCRIPTION_TABLES:
                connection.exec_driver_sql(f"TRUNCATE TABLE {table}")
        finally:
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


def _mysql_factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    from alembic.config import Config
    from sqlalchemy import create_engine
    from test_usage_billing import clean

    from alembic import command
    from app.core.config import get_settings
    from app.core.database import create_session_factory

    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; the MySQL half needs a real MySQL")
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()
    engine = create_engine(url)
    wipe_subscriptions(engine)
    clean(engine)
    try:
        yield create_session_factory(engine)
    finally:
        wipe_subscriptions(engine)
        clean(engine)
        engine.dispose()


def _shared_sqlite_factory() -> Iterator[sessionmaker[Session]]:
    """test_usage_billing 的 SQLite 库，但所有连接共用一条（`StaticPool`）。

    HTTP 用例用它：TestClient 在线程池里跑同步端点，内存库每个线程一条连接的话，端点看到的是一个
    空库（理由见 test_auth_api.py 的 in_memory_engine）。
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    from test_usage_billing import _SQLITE_LEDGER_TRIGGER, seed_meter_types

    from app.core.database import create_session_factory
    from app.models.base import Base

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(_SQLITE_LEDGER_TRIGGER)
    factory = create_session_factory(engine)
    seed_meter_types(factory)
    try:
        yield factory
    finally:
        engine.dispose()


def http_worlds(kind: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[AllowanceWorld]:
    """One world for HTTP cases (AIH-TASK-322): `sqlite` shares one connection, `mysql` is real.

    没有 `BILLING_TEST_DATABASE_URL` 时 `mysql` skip。
    """
    if kind == "mysql":
        yield from _world(_mysql_factory(monkeypatch))
        return
    yield from _world(_shared_sqlite_factory())


def _world(factories: Iterator[sessionmaker[Session]]) -> Iterator[AllowanceWorld]:
    from test_usage_billing import World as BillingWorld

    for factory in factories:
        yield AllowanceWorld(BillingWorld(factory))


@pytest.fixture(params=["sqlite", "mysql"])
def allowance_world(request, monkeypatch) -> Iterator[AllowanceWorld]:
    """SQLite and a real MySQL."""
    from test_usage_billing import _sqlite_factory

    if request.param == "mysql":
        yield from _world(_mysql_factory(monkeypatch))
        return
    yield from _world(_sqlite_factory())


@pytest.fixture
def allowance_mysql_world(monkeypatch) -> Iterator[AllowanceWorld]:
    """A real MySQL only."""
    yield from _world(_mysql_factory(monkeypatch))
