"""The effective status counts the project's subscription allowance (design gate #952 v9 §2.4).

本任务（AIH-TASK-309）覆盖：

- **读取**（`app/repositories/subscriptions.py`）：没有订阅、`ACTIVE` 有 / 无额度、`PAST_DUE`、
  `ENDED`、别的租户的项目、按租户一次读出；
- **effective-status**：余额 0（`SUSPENDED`）且本项目有额度 → `ALLOW_AI`，`billing_status` 照旧
  `SUSPENDED`；没有额度的项目、管理员停用照旧拦截；
- **项目集成状态的出站事件**：在租户锁内读额度，事件里的有效状态按本项目计算；
- **租户级出站事件**（余额、账户状态）：一律按「没有额度的项目」合成，不读订阅（设计 §2.6）；
- **只在真 MySQL 上**：读取跑在迁移建出来的表上（CHECK、生成列）；订阅写入方持有租户锁时，
  改项目状态等它提交，读到的是提交后的值（等锁用 `performance_schema.data_lock_waits` 判断）。

状态 webhook 的推送在 test_status_delivery.py，公式的真值表在 test_status_version.py。

MySQL 那部分需要 `BILLING_TEST_DATABASE_URL` 指向一个**可以被清空的**库，没设时 skip ——
**不要把 skipped 读成 passed**，CI 设了它并把 skipped 判成失败。
"""

from __future__ import annotations

import base64
import datetime as dt
import itertools
import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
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
from app.models.integration import CredentialStatus, IntegrationCredential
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

NOW = dt.datetime(2026, 12, 30, 9, 0, 0)
LATER = NOW + dt.timedelta(minutes=1)
COMPANY = "Subscription Effective Status Test Sdn Bhd"
TEST_EMAIL_DOMAIN = "@subscription-effective-status-test.example.com"
CONTEXT = RequestContext(ip_address="203.0.113.52", user_agent="subscription-status-test")
REASON = "Subscription effective status test reason"

STATUS_PATH = "/api/v1/integration/effective-status"
_REQUEST_NUMBERS = itertools.count(1)

# 等锁的轮询：只用来确认对方确实在等，到上限还没看到就判失败。
LOCK_POLL_INTERVAL_SECONDS = 0.05
LOCK_POLL_LIMIT_SECONDS = 10

_WAITING_ON_TABLE = text(
    "SELECT COUNT(*) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = :table_name"
)


# --- 夹具 -----------------------------------------------------------------------


@pytest.fixture(params=["sqlite", "mysql"])
def factory(request, monkeypatch) -> Iterator[sessionmaker[Session]]:
    if request.param == "mysql":
        yield from _mysql_factory(monkeypatch)
        return
    yield from _sqlite_factory()


@pytest.fixture
def sqlite_factory() -> Iterator[sessionmaker[Session]]:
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
    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; the MySQL half needs a real MySQL")
    # 建表走 alembic：CHECK、生成列与复合外键以迁移建出来的为准。
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()

    engine = create_engine(url, pool_size=10, max_overflow=4)
    _clean(engine)
    try:
        yield create_session_factory(engine)
    finally:
        _clean(engine)
        engine.dispose()


def _clean(engine: Engine) -> None:
    """⚠️ 库是共享的，每个用例前后都清场。这里不建账期与变化历史，订阅行删得掉。"""
    ours = select(Tenant.id).where(Tenant.company_name == COMPANY)
    our_tenants = select(Tenant.public_id).where(Tenant.company_name == COMPANY)
    our_projects = select(Project.public_id).where(Project.tenant_id.in_(ours))
    with engine.begin() as connection:
        # 0010 的触发器拒绝 DELETE，TRUNCATE 是 DDL、不经触发器（同 test_status_delivery.py）。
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
        connection.execute(
            delete(ProjectSubscription).where(ProjectSubscription.tenant_id.in_(ours))
        )
        connection.execute(delete(Project).where(Project.tenant_id.in_(ours)))
        connection.execute(delete(Wallet).where(Wallet.tenant_id.in_(ours)))
        connection.execute(delete(Tenant).where(Tenant.company_name == COMPANY))
        connection.execute(delete(User).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}")))


# --- 帮手 -----------------------------------------------------------------------


def make_tenant(factory) -> tuple[int, str]:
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


def subscription_row(
    tenant_id: int, project_id: int, status: SubscriptionStatus, *, allowance: bool
) -> ProjectSubscription:
    """One subscription row as the later writers will leave it; this task has no writer."""
    ended = status is SubscriptionStatus.ENDED
    return ProjectSubscription(
        public_id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        project_id=project_id,
        status=status,
        monthly_fee=Decimal("300"),
        allowance_amount=Decimal("100"),
        anchor_at=NOW,
        anchor_index=0,
        last_sequence=1,
        current_ends_at=NOW + dt.timedelta(days=30),
        next_charge_at=None if ended else NOW + dt.timedelta(days=29),
        cancel_at_period_end=False,
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="f" * 64,
        allowance_available=allowance,
        past_due_at=NOW if status is SubscriptionStatus.PAST_DUE else None,
        ended_at=NOW if ended else None,
        created_at=NOW,
        updated_at=NOW,
    )


def add_subscription(
    factory, tenant_id: int, project_id: int, status: SubscriptionStatus, *, allowance: bool
) -> None:
    with factory() as session:
        session.add(subscription_row(tenant_id, project_id, status, allowance=allowance))
        session.commit()


def events(factory, event_type: str) -> list[dict[str, object]]:
    with factory() as session:
        rows = session.scalars(
            select(DomainOutbox.payload_json)
            .where(DomainOutbox.event_type == event_type)
            .order_by(DomainOutbox.id)
        ).all()
    return [json.loads(row) for row in rows]


# --- 读取 -----------------------------------------------------------------------


def test_no_subscription_is_no_allowance(factory) -> None:
    tenant_id, _ = make_tenant(factory)
    project_id, _ = make_project(factory, tenant_id)

    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is False
        assert dict(subscriptions.allowance_by_project(session, tenant_id)) == {}


@pytest.mark.parametrize(
    ("status", "allowance", "expected"),
    [
        (SubscriptionStatus.ACTIVE, True, True),
        (SubscriptionStatus.ACTIVE, False, False),
        (SubscriptionStatus.PAST_DUE, False, False),
        (SubscriptionStatus.ENDED, False, False),
    ],
)
def test_the_open_subscription_decides(
    factory, status: SubscriptionStatus, allowance: bool, expected: bool
) -> None:
    tenant_id, _ = make_tenant(factory)
    project_id, _ = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, status, allowance=allowance)

    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is expected


def test_an_ended_subscription_does_not_hide_the_open_one(factory) -> None:
    """一个项目可以有多份已结束的订阅，至多一份未结束；只看未结束的那份。"""
    tenant_id, _ = make_tenant(factory)
    project_id, _ = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ENDED, allowance=False)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ACTIVE, allowance=True)

    with factory() as session:
        assert subscriptions.allowance_available(session, tenant_id, project_id) is True


def test_reads_are_scoped_to_the_tenant(factory) -> None:
    """INV-8：别的租户的项目编号，带着自己的租户读不到它的额度。"""
    mine, _ = make_tenant(factory)
    theirs, _ = make_tenant(factory)
    their_project, _ = make_project(factory, theirs)
    add_subscription(factory, theirs, their_project, SubscriptionStatus.ACTIVE, allowance=True)

    with factory() as session:
        assert subscriptions.allowance_available(session, mine, their_project) is False
        assert dict(subscriptions.allowance_by_project(session, mine)) == {}
        assert subscriptions.allowance_available(session, theirs, their_project) is True


def test_allowance_by_project_reads_every_open_subscription_of_the_tenant(factory) -> None:
    tenant_id, _ = make_tenant(factory)
    chatbot, _ = make_project(factory, tenant_id, "Chatbot")
    crm, _ = make_project(factory, tenant_id, "CRM")
    overdue, _ = make_project(factory, tenant_id, "Overdue")
    ended, _ = make_project(factory, tenant_id, "Ended")
    add_subscription(factory, tenant_id, chatbot, SubscriptionStatus.ACTIVE, allowance=True)
    add_subscription(factory, tenant_id, overdue, SubscriptionStatus.PAST_DUE, allowance=False)
    add_subscription(factory, tenant_id, ended, SubscriptionStatus.ENDED, allowance=False)

    with factory() as session:
        found = dict(subscriptions.allowance_by_project(session, tenant_id))

    assert found == {chatbot: True, overdue: False}
    assert crm not in found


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
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(bytes(32)).decode()}\n", encoding="utf-8")
    application = create_app(Settings(database_url="", master_key_file=str(master), redis_url=""))
    # StaticPool：接口跑在线程池里，内存库只有一条连接。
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


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


class Integration:
    """One project's signing credential, as its integrated backend holds it."""

    def __init__(self, app: FastAPI, number: int) -> None:
        factory = app.state.session_factory
        self.tenant_id, self.tenant_public_id = make_tenant(factory)
        self.project_id, self.project_public_id = make_project(factory, self.tenant_id)
        # 与 test_usage_ingest_api.py 同一种占位：全零加序号。
        self.public_key = f"ak_{number:032d}"
        self.shared = f"sk_{number:064d}"
        keyring = load_keyring(app.state.settings)
        encrypted, master_version = encrypt_secret(
            keyring, self.shared, associated_data=credential_aad(self.public_key, 1)
        )
        with factory() as session:
            session.add(
                IntegrationCredential(
                    tenant_id=self.tenant_id,
                    project_id=self.project_id,
                    public_api_key=self.public_key,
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

    def read(self, client: TestClient) -> dict:
        timestamp = str(int(NOW.replace(tzinfo=dt.UTC).timestamp()))
        attempt_id = f"status-{next(_REQUEST_NUMBERS)}"
        canonical = canonical_request("GET", STATUS_PATH, timestamp, attempt_id, b"")
        headers = {
            "X-Acuven-Api-Key": self.public_key,
            "X-Acuven-Key-Version": "1",
            "X-Acuven-Timestamp": timestamp,
            "X-Acuven-Request-Id": attempt_id,
            "X-Acuven-Signature": sign(self.shared, canonical),
        }
        response = client.get(STATUS_PATH, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["data"]


def test_effective_status_with_allowance_and_zero_balance_is_allow_ai(app, client) -> None:
    """设计 §2.4：余额 0（`SUSPENDED`）、本项目有额度 → `ALLOW_AI`，`billing_status` 照旧。"""
    integration = Integration(app, 1)
    factory = app.state.session_factory
    add_subscription(
        factory,
        integration.tenant_id,
        integration.project_id,
        SubscriptionStatus.ACTIVE,
        allowance=True,
    )

    assert integration.read(client) == {
        "tenant_id": integration.tenant_public_id,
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
    "status", [SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE, SubscriptionStatus.ENDED]
)
def test_effective_status_without_allowance_is_blocked_as_before(
    app, client, status: SubscriptionStatus
) -> None:
    integration = Integration(app, 1)
    add_subscription(
        app.state.session_factory,
        integration.tenant_id,
        integration.project_id,
        status,
        allowance=False,
    )

    data = integration.read(client)

    assert (data["effective_status"], data["reason_code"]) == ("BLOCK_AI", "BALANCE_NOT_POSITIVE")


def test_effective_status_sees_only_its_own_projects_allowance(app, client) -> None:
    """同一客户的另一个项目有额度，本项目照旧拦截（设计 §1「同一客户的其他项目」）。"""
    integration = Integration(app, 1)
    factory = app.state.session_factory
    other_project, _ = make_project(factory, integration.tenant_id, "Other")
    add_subscription(
        factory, integration.tenant_id, other_project, SubscriptionStatus.ACTIVE, allowance=True
    )

    data = integration.read(client)

    assert (data["effective_status"], data["reason_code"]) == ("BLOCK_AI", "BALANCE_NOT_POSITIVE")


@pytest.mark.parametrize(
    ("account", "integration_status", "reason"),
    [
        (AccountStatus.DISABLED, IntegrationStatus.ENABLED, "ACCOUNT_DISABLED"),
        (AccountStatus.PENDING_ACTIVATION, IntegrationStatus.ENABLED, "ACCOUNT_PENDING_ACTIVATION"),
        (AccountStatus.CLOSED, IntegrationStatus.ENABLED, "ACCOUNT_CLOSED"),
        (AccountStatus.ENABLED, IntegrationStatus.DISABLED, "PROJECT_INTEGRATION_DISABLED"),
    ],
)
def test_effective_status_allowance_never_bypasses_an_admin_block(
    app, client, account: AccountStatus, integration_status: IntegrationStatus, reason: str
) -> None:
    integration = Integration(app, 1)
    factory = app.state.session_factory
    add_subscription(
        factory,
        integration.tenant_id,
        integration.project_id,
        SubscriptionStatus.ACTIVE,
        allowance=True,
    )
    with factory() as session:
        session.execute(
            update(Tenant).where(Tenant.id == integration.tenant_id).values(account_status=account)
        )
        session.execute(
            update(Project)
            .where(Project.id == integration.project_id)
            .values(integration_status=integration_status)
        )
        session.commit()

    data = integration.read(client)

    assert (data["effective_status"], data["reason_code"]) == ("BLOCK_AI", reason)


# --- 出站事件 -------------------------------------------------------------------


def _disable_directly(factory, project_id: int) -> None:
    """Direct db write, no version: a disabled project to re-enable through the service."""
    with factory() as session:
        session.execute(
            update(Project)
            .where(Project.id == project_id)
            .values(integration_status=IntegrationStatus.DISABLED)
        )
        session.commit()


@pytest.mark.parametrize(
    ("allowance", "effective", "reason"),
    [(True, "ALLOW_AI", None), (False, "BLOCK_AI", "BALANCE_NOT_POSITIVE")],
)
def test_the_project_event_counts_the_projects_allowance(
    sqlite_factory, allowance: bool, effective: str, reason: str | None
) -> None:
    """项目事件按本项目合成：重新启用一个余额为 0、有额度的项目 → `ALLOW_AI`。"""
    factory = sqlite_factory
    admin = make_admin(factory)
    tenant_id, customer_id = make_tenant(factory)
    project_id, project_public_id = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ACTIVE, allowance=allowance)
    _disable_directly(factory, project_id)

    change_integration_status(
        factory,
        actor=admin,
        customer_id=customer_id,
        project_id=project_public_id,
        integration_status=IntegrationStatus.ENABLED,
        reason=REASON,
        context=CONTEXT,
        now=LATER,
    )

    [payload] = events(factory, EVENT_INTEGRATION_STATUS_CHANGED)
    assert (payload["effective_status"], payload["reason_code"]) == (effective, reason)
    assert payload["status_version"] == 1


def test_the_balance_event_is_the_status_of_a_project_without_allowance(sqlite_factory) -> None:
    """设计 §2.6：余额事件不读订阅，`effective_status` 是「没有额度的项目的有效状态」。"""
    factory = sqlite_factory
    tenant_id, _ = make_tenant(factory)
    project_id, _ = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ACTIVE, allowance=True)
    # 直接改库造一个仍是 ACTIVE 的租户（不加版本），再扣到 ≤ 0：一次余额跃迁。
    # ⚠️ SQLite 上同一租户只记一笔账：那里没有推进钱包的触发器。
    with factory() as session:
        session.execute(
            update(Tenant).where(Tenant.id == tenant_id).values(billing_status=BillingStatus.ACTIVE)
        )
        session.commit()

    with session_scope(factory) as session:
        post_transaction(
            session,
            tenant_id=tenant_id,
            transaction_type=TransactionType.AI_USAGE,
            amount=-Decimal("1"),
            reference_type=ReferenceType.USAGE_EVENT,
            reference_id=str(uuid.uuid4()),
            now=LATER,
        )

    [payload] = events(factory, EVENT_BILLING_STATUS_CHANGED)
    assert (payload["billing_status"], payload["effective_status"]) == ("SUSPENDED", "BLOCK_AI")


def test_the_account_event_is_the_status_of_a_project_without_allowance(sqlite_factory) -> None:
    """设计 §2.6：账户事件同样不读订阅。重新启用后余额仍为 0 → `BLOCK_AI`，即使项目有额度。"""
    factory = sqlite_factory
    admin = make_admin(factory)
    tenant_id, customer_id = make_tenant(factory)
    project_id, _ = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ACTIVE, allowance=True)

    for status in (AccountStatus.DISABLED, AccountStatus.ENABLED):
        change_account_status(
            factory,
            actor=admin,
            customer_id=customer_id,
            account_status=status,
            reason=REASON,
            context=CONTEXT,
            now=LATER,
        )

    disabled, enabled = events(factory, EVENT_ACCOUNT_STATUS_CHANGED)
    assert disabled["effective_status"] == "BLOCK_AI"
    assert (enabled["account_status"], enabled["effective_status"]) == ("ENABLED", "BLOCK_AI")


# --- 只在真 MySQL 上：在租户锁内读 ----------------------------------------------------


def _wait_for_a_tenant_lock_wait(engine: Engine) -> None:
    deadline = time.monotonic() + LOCK_POLL_LIMIT_SECONDS
    with engine.connect() as connection:
        while True:
            waiting = connection.execute(_WAITING_ON_TABLE, {"table_name": "tenants"}).scalar_one()
            connection.rollback()
            if waiting:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(LOCK_POLL_INTERVAL_SECONDS)
    pytest.fail(f"no one was seen waiting for a tenants row lock within {LOCK_POLL_LIMIT_SECONDS}s")


def test_the_project_transition_reads_the_allowance_under_the_tenant_lock(mysql_factory) -> None:
    """订阅写入方（设计 §2.4：在租户行锁内改公布值）持有租户锁时，改项目状态先等锁；
    对方提交「有额度」之后才读，事件里是 `ALLOW_AI`，不是锁前的旧值。
    """
    factory = mysql_factory
    engine = factory.kw["bind"]
    admin = make_admin(factory)
    tenant_id, customer_id = make_tenant(factory)
    project_id, project_public_id = make_project(factory, tenant_id)
    add_subscription(factory, tenant_id, project_id, SubscriptionStatus.ACTIVE, allowance=False)
    _disable_directly(factory, project_id)
    errors: list[Exception] = []

    def transition() -> None:
        try:
            change_integration_status(
                factory,
                actor=admin,
                customer_id=customer_id,
                project_id=project_public_id,
                integration_status=IntegrationStatus.ENABLED,
                reason=REASON,
                context=CONTEXT,
                now=LATER,
            )
        except Exception as error:
            # 线程里的失败带回主线程断言。
            errors.append(error)

    worker = threading.Thread(target=transition)
    with factory() as writer:
        writer.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
        worker.start()
        try:
            _wait_for_a_tenant_lock_wait(engine)
            writer.execute(
                update(ProjectSubscription)
                .where(ProjectSubscription.project_id == project_id)
                .values(allowance_available=True)
            )
            writer.commit()
        finally:
            worker.join(LOCK_POLL_LIMIT_SECONDS)

    assert not worker.is_alive()
    assert errors == []
    [payload] = events(factory, EVENT_INTEGRATION_STATUS_CHANGED)
    assert (payload["effective_status"], payload["reason_code"]) == ("ALLOW_AI", None)
