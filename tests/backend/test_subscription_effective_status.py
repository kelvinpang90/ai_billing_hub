"""The effective status counts the project's subscription allowance (design gate #952 v9 §2.4).

AIH-TASK-309：公式的真值表在 test_status_version.py，状态 webhook 在 test_status_delivery.py。
这里是：

- **读额度**（`app/repositories/subscriptions.py`）：只认本项目未结束的那份，没有就是 `False`；
  别的租户、别的项目、欠费与已结束的都不算；按租户一次读出每个项目；SQLite 与 MySQL 各一次；
- **effective-status**：余额为 0、有额度时 `ALLOW_AI`，`billing_status` 照实是 `SUSPENDED`；
  管理员停用时有额度也拦截；
- **租户级出站事件不读订阅**（§2.4、§2.6）：钱包与账户状态写的 `effective_status` 是
  「没有额度的项目的有效状态」；
- **项目集成状态跃迁在租户锁内读额度**：事件里的有效状态计入额度；真 MySQL 上，
  跃迁等在租户行锁上时提交的额度变化也会被读到
  （等锁用 `performance_schema.data_lock_waits` 判断）。

MySQL 那部分需要 `BILLING_TEST_DATABASE_URL` 指向一个**可以被清空的**库，没设时 skip ——
**不要把 skipped 读成 passed**，CI 设了它并把 skipped 判成失败。
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from alembic import command
from app.api import integration_usage
from app.core.config import Settings
from app.core.crypto import encrypt_secret, load_keyring
from app.core.database import create_session_factory, session_scope
from app.core.nonce import NonceStore
from app.main import create_app
from app.models.auth import DomainOutbox, User, UserRole, UserStatus
from app.models.base import Base
from app.models.integration import CredentialStatus, IntegrationCredential, ProjectStatusDelivery
from app.models.subscriptions import ProjectSubscription, SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingStatus, IntegrationStatus, Project, Tenant
from app.models.wallet import ReferenceType, TransactionType, Wallet
from app.repositories import subscriptions, tenancy
from app.repositories.wallet import EVENT_BILLING_STATUS_CHANGED, create_wallet, post_transaction
from app.services.account_status import EVENT_ACCOUNT_STATUS_CHANGED, change_account_status
from app.services.auth import RequestContext
from app.services.integration_auth import canonical_request, credential_aad, sign
from app.services.project_integration import (
    EVENT_INTEGRATION_STATUS_CHANGED,
    change_integration_status,
)

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")
TEST_EMAIL_DOMAIN = "@subscription-effective-status-test.example.com"
COMPANY = "Subscription Effective Status Test Sdn Bhd"

NOW = dt.datetime(2026, 12, 30, 9, 0, 0)
LATER = NOW + dt.timedelta(minutes=1)
CONTEXT = RequestContext(ip_address="203.0.113.95", user_agent="subscription-effective-test")
REASON = "Subscription effective status test reason"

STATUS_PATH = "/api/v1/integration/effective-status"
# 只有字母与下划线：secret-scan 不命中（CLAUDE.md「写后端测试的约定」）。
API_KEY = "ak_" + "e" * 32
SIGNING_PHRASE = "a-subscription-effective-status-phrase"

LOCK_POLL_LIMIT_SECONDS = 10.0
LOCK_POLL_INTERVAL_SECONDS = 0.05
_WAITING_ON_TENANTS = text(
    "SELECT COUNT(*) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = 'tenants'"
)


# --- 夹具 -----------------------------------------------------------------------


@pytest.fixture(params=["sqlite", "mysql"])
def factory(request, monkeypatch) -> Iterator[sessionmaker[Session]]:
    if request.param == "mysql":
        yield from _mysql_factory(monkeypatch)
        return
    yield from _sqlite_factory()


@pytest.fixture
def mysql_factory(monkeypatch) -> Iterator[sessionmaker[Session]]:
    yield from _mysql_factory(monkeypatch)


def _sqlite_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield create_session_factory(engine)
    engine.dispose()


def _mysql_factory(monkeypatch) -> Iterator[sessionmaker[Session]]:
    if not TEST_DATABASE_URL:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; the MySQL half needs a real MySQL")
    # 建表走 alembic：生成列 `open_slot`、CHECK 与钱包触发器以迁移建出来的为准。
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()

    engine = create_engine(TEST_DATABASE_URL, pool_size=10, max_overflow=4)
    _clean(engine)
    try:
        yield create_session_factory(engine)
    finally:
        _clean(engine)
        engine.dispose()


def _clean(engine: Engine) -> None:
    """⚠️ 库是共享的，每个用例前后都清场（同 test_status_delivery.py）。"""
    ours = select(Tenant.id).where(Tenant.company_name == COMPANY)
    our_tenants = select(Tenant.public_id).where(Tenant.company_name == COMPANY)
    our_projects = select(Project.public_id).where(Project.tenant_id.in_(ours))
    with engine.begin() as connection:
        # 账本拒绝 DELETE，只能 TRUNCATE；0018 起 usage_events 有外键引用账本。
        connection.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        try:
            connection.execute(text("TRUNCATE TABLE wallet_transactions"))
        finally:
            connection.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        # 审计表同理：0010 的触发器拒绝 DELETE，TRUNCATE 是 DDL、不经触发器。
        connection.execute(text("TRUNCATE TABLE audit_logs"))
    with engine.begin() as connection:
        connection.execute(
            delete(DomainOutbox).where(
                or_(
                    DomainOutbox.aggregate_id.in_(our_tenants),
                    DomainOutbox.aggregate_id.in_(our_projects),
                )
            )
        )
        # 这里只写订阅行，不写账期与变化历史（那两张表拒绝 DELETE）。订阅与投递行都引用项目。
        connection.execute(
            delete(ProjectSubscription).where(ProjectSubscription.tenant_id.in_(ours))
        )
        connection.execute(
            delete(ProjectStatusDelivery).where(ProjectStatusDelivery.tenant_id.in_(ours))
        )
        connection.execute(delete(Project).where(Project.tenant_id.in_(ours)))
        connection.execute(delete(Wallet).where(Wallet.tenant_id.in_(ours)))
        connection.execute(delete(Tenant).where(Tenant.company_name == COMPANY))
        connection.execute(delete(User).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}")))


# --- 帮手 -----------------------------------------------------------------------


def make_admin(factory) -> User:
    with factory() as session:
        user = User(
            email=f"{uuid.uuid4().hex}{TEST_EMAIL_DOMAIN}",
            password_hash="not-a-real-hash",
            role=UserRole.ADMIN,
            status=UserStatus.ACTIVE,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(user)
        session.commit()
        return user


def make_customer(factory) -> tuple[int, str]:
    """A tenant with an empty wallet: ENABLED, SUSPENDED, PREPAID, version 0."""
    with factory() as session:
        tenant = tenancy.create_tenant(
            session, company_name=COMPANY, email="ops@example.com", now=NOW
        )
        create_wallet(session, tenant_id=tenant.id, now=NOW)
        session.commit()
        return int(tenant.id), tenant.public_id


def make_project(factory, tenant_id: int, name: str = "Chatbot") -> tuple[int, str]:
    with factory() as session:
        project = tenancy.create_project(session, tenant_id=tenant_id, name=name, now=NOW)
        session.commit()
        return int(project.id), project.public_id


def add_subscription(
    factory,
    tenant_id: int,
    project_id: int,
    *,
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    available: bool = True,
) -> int:
    """Only the subscription row (its writers belong to other tasks); no period, no version."""
    ended = status is SubscriptionStatus.ENDED
    with factory() as session:
        row = ProjectSubscription(
            public_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            project_id=project_id,
            status=status,
            monthly_fee=Decimal("30"),
            allowance_amount=Decimal("10"),
            anchor_at=NOW,
            anchor_index=0,
            last_sequence=1,
            current_ends_at=NOW + dt.timedelta(days=30),
            next_charge_at=None if ended else NOW + dt.timedelta(days=29),
            cancel_at_period_end=False,
            idempotency_key=str(uuid.uuid4()),
            request_fingerprint="0" * 64,
            allowance_available=available,
            ended_at=NOW if ended else None,
            created_by=None,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(row)
        session.commit()
        return int(row.id)


def set_project_disabled(factory, project_id: int) -> None:
    """Direct db write, no version: a disabled project to re-enable through the service."""
    with factory() as session:
        statement = update(Project).where(Project.id == project_id)
        session.execute(statement.values(integration_status=IntegrationStatus.DISABLED))
        session.commit()


def payloads(factory, event_type: str, aggregate_id: str) -> list[dict[str, object]]:
    statement = (
        select(DomainOutbox.payload_json)
        .where(DomainOutbox.event_type == event_type, DomainOutbox.aggregate_id == aggregate_id)
        .order_by(DomainOutbox.id)
    )
    with factory() as session:
        return [json.loads(row) for row in session.execute(statement).scalars()]


def enable(factory, admin: User, customer_id: str, project_id: str, now: dt.datetime) -> None:
    change_integration_status(
        factory,
        actor=admin,
        customer_id=customer_id,
        project_id=project_id,
        integration_status=IntegrationStatus.ENABLED,
        reason=REASON,
        context=CONTEXT,
        now=now,
    )


# --- 读额度 ---------------------------------------------------------------------


def test_no_subscription_is_no_allowance(factory) -> None:
    tenant_id, _customer = make_customer(factory)
    project_id, _public = make_project(factory, tenant_id)
    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is False
        assert subscriptions.allowance_by_project(session, tenant_id) == {project_id: False}


@pytest.mark.parametrize(
    ("status", "available", "expected"),
    [
        (SubscriptionStatus.ACTIVE, True, True),
        (SubscriptionStatus.ACTIVE, False, False),
        (SubscriptionStatus.PAST_DUE, False, False),
        (SubscriptionStatus.ENDED, False, False),
    ],
)
def test_only_the_published_value_of_the_open_subscription_counts(
    factory, status: SubscriptionStatus, available: bool, expected: bool
) -> None:
    tenant_id, _customer = make_customer(factory)
    project_id, _public = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, status=status, available=available)
    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is expected
        assert subscriptions.allowance_by_project(session, tenant_id) == {project_id: expected}


def test_an_ended_subscription_gives_way_to_the_open_one(factory) -> None:
    """已结束的那份查不到（`open_slot` 为空）；之后新开的那份才算。"""
    tenant_id, _customer = make_customer(factory)
    project_id, _public = make_project(factory, tenant_id)
    add_subscription(
        factory, tenant_id, project_id, status=SubscriptionStatus.ENDED, available=False
    )
    add_subscription(factory, tenant_id, project_id, available=True)
    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is True


def test_the_allowance_belongs_to_one_project_of_one_tenant(factory) -> None:
    """别的项目、别的租户都读不到这份额度（INV-8）；按租户一次读出它的每一个项目。"""
    tenant_id, _customer = make_customer(factory)
    covered, _public = make_project(factory, tenant_id, "Covered")
    bare, _other = make_project(factory, tenant_id, "Bare")
    other_tenant, _other_customer = make_customer(factory)
    theirs, _theirs = make_project(factory, other_tenant)
    add_subscription(factory, tenant_id, covered, available=True)

    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, covered) is True
        assert subscriptions.allowance_available(session, tenant_id, bare) is False
        assert subscriptions.allowance_available(session, other_tenant, covered) is False
        assert subscriptions.allowance_by_project(session, tenant_id) == {
            covered: True,
            bare: False,
        }
        assert subscriptions.allowance_by_project(session, other_tenant) == {theirs: False}


# --- effective-status -----------------------------------------------------------


class Clock:
    def __init__(self, moment: dt.datetime) -> None:
        self.now = moment

    def __call__(self) -> dt.datetime:
        return self.now


class FakeRedis:
    """redis-py's `SET … NX PXAT`, in memory."""

    def __init__(self) -> None:
        self.keys: dict[str, int] = {}

    def set(self, name: str, value: int, *, nx: bool, pxat: int) -> bool | None:
        if nx and name in self.keys:
            return None
        self.keys[name] = pxat
        return True


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    """The integration API on in-memory SQLite, as in test_usage_ingest_api.py."""
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(bytes(32)).decode()}\n", encoding="utf-8")
    settings = Settings(database_url="", master_key_file=str(master), redis_url="")
    application = create_app(settings)
    # StaticPool: the endpoint runs in a thread pool; the in-memory database is one connection.
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    application.state.engine = engine
    application.state.session_factory = create_session_factory(engine)
    application.state.nonce_store = NonceStore(FakeRedis())
    monkeypatch.setattr(integration_usage, "utc_now", Clock(NOW))
    yield application
    engine.dispose()


class Integration:
    """One tenant, its project and the project's signing credential."""

    def __init__(self, app: FastAPI) -> None:
        self.factory: sessionmaker[Session] = app.state.session_factory
        self.client = TestClient(app, raise_server_exceptions=False)
        self.tenant_id, self.customer_id = make_customer(self.factory)
        self.project_id, self.project_public_id = make_project(self.factory, self.tenant_id)
        keyring = load_keyring(app.state.settings)
        aad = credential_aad(API_KEY, 1)
        encrypted, master_version = encrypt_secret(keyring, SIGNING_PHRASE, associated_data=aad)
        with self.factory() as session:
            session.add(
                IntegrationCredential(
                    tenant_id=self.tenant_id,
                    project_id=self.project_id,
                    public_api_key=API_KEY,
                    key_version=1,
                    encrypted_secret=encrypted,
                    encryption_key_version=master_version,
                    status=CredentialStatus.ACTIVE,
                    valid_from=NOW - dt.timedelta(days=1),
                    valid_until=None,
                    created_at=NOW - dt.timedelta(days=1),
                    revoked_at=None,
                )
            )
            session.commit()
        self._requests = 0

    def read(self) -> dict:
        self._requests += 1
        timestamp = str(int(NOW.replace(tzinfo=dt.UTC).timestamp()))
        attempt_id = f"status-{self._requests}"
        canonical = canonical_request("GET", STATUS_PATH, timestamp, attempt_id, b"")
        headers = {
            "X-Acuven-Api-Key": API_KEY,
            "X-Acuven-Key-Version": "1",
            "X-Acuven-Timestamp": timestamp,
            "X-Acuven-Request-Id": attempt_id,
            "X-Acuven-Signature": sign(SIGNING_PHRASE, canonical),
        }
        response = self.client.get(STATUS_PATH, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def set_account(self, status: AccountStatus) -> None:
        with self.factory() as session:
            statement = update(Tenant).where(Tenant.id == self.tenant_id)
            session.execute(statement.values(account_status=status))
            session.commit()


def test_effective_status_allows_a_zero_balance_with_an_allowance(app) -> None:
    """余额为 0：没有额度时 `BALANCE_NOT_POSITIVE`；有额度时 `ALLOW_AI`，`billing_status` 照实。"""
    integration = Integration(app)
    before = integration.read()
    assert (before["billing_status"], before["effective_status"], before["reason_code"]) == (
        "SUSPENDED",
        "BLOCK_AI",
        "BALANCE_NOT_POSITIVE",
    )

    add_subscription(integration.factory, integration.tenant_id, integration.project_id)
    after = integration.read()

    assert after == {
        "tenant_id": integration.customer_id,
        "project_id": integration.project_public_id,
        "billing_mode": "PREPAID",
        "billing_status": "SUSPENDED",
        "account_status": "ENABLED",
        "effective_status": "ALLOW_AI",
        "status_version": 0,
        "project_integration_status": "ENABLED",
        "reason_code": None,
        "effective_at": NOW.isoformat(),
    }


@pytest.mark.parametrize(
    ("account", "reason"),
    [
        (AccountStatus.DISABLED, "ACCOUNT_DISABLED"),
        (AccountStatus.PENDING_ACTIVATION, "ACCOUNT_PENDING_ACTIVATION"),
        (AccountStatus.CLOSED, "ACCOUNT_CLOSED"),
    ],
)
def test_effective_status_with_an_allowance_still_honours_an_account_block(
    app, account: AccountStatus, reason: str
) -> None:
    integration = Integration(app)
    add_subscription(integration.factory, integration.tenant_id, integration.project_id)
    integration.set_account(account)

    data = integration.read()

    assert (data["effective_status"], data["reason_code"]) == ("BLOCK_AI", reason)


def test_effective_status_with_an_allowance_still_honours_a_project_block(app) -> None:
    integration = Integration(app)
    add_subscription(integration.factory, integration.tenant_id, integration.project_id)
    set_project_disabled(integration.factory, integration.project_id)

    data = integration.read()

    assert (data["effective_status"], data["reason_code"]) == (
        "BLOCK_AI",
        "PROJECT_INTEGRATION_DISABLED",
    )


def test_effective_status_ignores_another_projects_allowance(app) -> None:
    integration = Integration(app)
    sibling, _public = make_project(integration.factory, integration.tenant_id, "Sibling")
    add_subscription(integration.factory, integration.tenant_id, sibling)

    data = integration.read()

    assert (data["effective_status"], data["reason_code"]) == ("BLOCK_AI", "BALANCE_NOT_POSITIVE")


# --- 租户级出站事件不读订阅 ---------------------------------------------------------


def test_a_balance_suspension_event_ignores_the_allowance(factory) -> None:
    """§2.4：`tenant.billing_status_changed` 的 `effective_status` 是「没有额度的项目」的。"""
    tenant_id, customer_id = make_customer(factory)
    project_id, _public = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id)
    # 直接改库造一个 ACTIVE 的租户（不加版本），再扣一笔让它停用。
    # ⚠️ 同一租户在 SQLite 上只记一笔账：那里没有推进钱包的触发器。
    with factory() as session:
        statement = update(Tenant).where(Tenant.id == tenant_id)
        session.execute(statement.values(billing_status=BillingStatus.ACTIVE))
        session.commit()
    with session_scope(factory) as session:
        post_transaction(
            session,
            tenant_id=tenant_id,
            transaction_type=TransactionType.AI_USAGE,
            amount=-Decimal("5"),
            reference_type=ReferenceType.USAGE_EVENT,
            reference_id=str(uuid.uuid4()),
            now=LATER,
        )

    [payload] = payloads(factory, EVENT_BILLING_STATUS_CHANGED, customer_id)
    assert (payload["billing_status"], payload["effective_status"]) == ("SUSPENDED", "BLOCK_AI")


def test_an_account_status_event_ignores_the_allowance(factory) -> None:
    tenant_id, customer_id = make_customer(factory)
    project_id, _public = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id)
    admin = make_admin(factory)
    for status, now in ((AccountStatus.DISABLED, NOW), (AccountStatus.ENABLED, LATER)):
        change_account_status(
            factory,
            actor=admin,
            customer_id=customer_id,
            account_status=status,
            reason=REASON,
            context=CONTEXT,
            now=now,
        )

    events = payloads(factory, EVENT_ACCOUNT_STATUS_CHANGED, customer_id)
    # 重新启用后余额仍为 0：租户级事件按没有额度写 BLOCK_AI，即使这个项目有额度。
    assert [(event["account_status"], event["effective_status"]) for event in events] == [
        ("DISABLED", "BLOCK_AI"),
        ("ENABLED", "BLOCK_AI"),
    ]


# --- 项目集成状态跃迁在租户锁内读额度 ----------------------------------------------------


@pytest.mark.parametrize(("available", "expected"), [(True, "ALLOW_AI"), (False, "BLOCK_AI")])
def test_an_integration_status_event_counts_the_allowance(
    factory, available: bool, expected: str
) -> None:
    tenant_id, customer_id = make_customer(factory)
    project_id, project_public_id = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, available=available)
    set_project_disabled(factory, project_id)

    enable(factory, make_admin(factory), customer_id, project_public_id, LATER)

    [payload] = payloads(factory, EVENT_INTEGRATION_STATUS_CHANGED, project_public_id)
    assert (payload["integration_status"], payload["effective_status"]) == ("ENABLED", expected)
    assert payload["reason_code"] == (None if available else "BALANCE_NOT_POSITIVE")


def _wait_until_someone_waits_on_tenants(engine: Engine) -> None:
    deadline = time.monotonic() + LOCK_POLL_LIMIT_SECONDS
    with engine.connect() as connection:
        while time.monotonic() < deadline:
            if connection.execute(_WAITING_ON_TENANTS).scalar_one():
                return
            connection.rollback()
            time.sleep(LOCK_POLL_INTERVAL_SECONDS)
    pytest.fail(
        f"no transaction was seen waiting for a tenants row lock in {LOCK_POLL_LIMIT_SECONDS}s"
    )


def test_a_transition_waiting_on_the_tenant_reads_the_allowance_committed_meanwhile(
    mysql_factory,
) -> None:
    """额度在租户行锁内变化；跃迁拿到锁之后才读，读到的是刚提交的值，而不是更早的快照。"""
    factory = mysql_factory
    tenant_id, customer_id = make_customer(factory)
    project_id, project_public_id = make_project(factory, tenant_id)
    subscription_id = add_subscription(factory, tenant_id, project_id, available=False)
    set_project_disabled(factory, project_id)
    admin = make_admin(factory)

    # 写方后进先出：失败时先回滚、放开锁，线程池再等跃迁结束，不会互相卡住。
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as writer:
        locked = tenancy.get_tenant_by_public_id(writer, customer_id, for_update=True)
        assert locked is not None
        writer.execute(
            update(ProjectSubscription)
            .where(ProjectSubscription.id == subscription_id)
            .values(allowance_available=True)
        )
        writer.flush()
        transition = pool.submit(enable, factory, admin, customer_id, project_public_id, LATER)
        _wait_until_someone_waits_on_tenants(factory.kw["bind"])
        writer.commit()
        transition.result(timeout=LOCK_POLL_LIMIT_SECONDS)

    [payload] = payloads(factory, EVENT_INTEGRATION_STATUS_CHANGED, project_public_id)
    assert (payload["effective_status"], payload["reason_code"]) == ("ALLOW_AI", None)
