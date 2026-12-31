"""Shared world of the subscription allowance tests (design gate #952 v9, AIH-TASK-312).

test_usage_billing.py 的 `World`（服务建的租户、价格、规则，冻结时钟）加上**直接写库**的订阅与账期：
开通与续期的服务是别的任务交付的，这里只写行。fixture 在 tests/backend/conftest.py 里注册：

- `allowance_world`：SQLite 与真 MySQL 各一遍；
- `allowance_mysql_world`：只在真 MySQL 上。

没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip（skip 不算通过，CI 设了它）。

⚠️ 这个模块被 conftest 导入时还没执行 `pytest_configure`（xdist 换库名），所以 test_usage_billing
在 fixture 里才导入（它在模块顶层读库地址），与 ai_mysql_world.py 同一个写法。

⚠️ MySQL 上账期与变化历史拒绝 DELETE（触发器），订阅与账期又引用 `clean` 要删的租户、项目：每条用例
前后先关外键检查 TRUNCATE 这三张表，再交给 test_usage_billing 的 `clean`。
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
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models.auth import DomainOutbox
from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
from app.models.tenancy import BillingMode, Tenant
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED

DAY = dt.timedelta(days=1)
FEE = Decimal("30")

_SUBSCRIPTION_TABLES = (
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

    # -- reading back --

    def period(self, period_id: int) -> SubscriptionPeriod:
        with self.factory() as session:
            found = session.get(SubscriptionPeriod, period_id)
            assert found is not None
            session.expunge(found)
            return found

    def used(self, period_id: int) -> Decimal:
        return self.period(period_id).allowance_used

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
