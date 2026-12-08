"""The runtime database account, `python -m app.cli db-runtime-account` (AIH-TASK-271).

Rows 1–12 of design gate #881 v3 §7:

- 正常路径（建号）: the command creates the account; `SHOW GRANTS` is exactly
  USAGE plus the four DML privileges; its password logs in;
- 幂等: a second run exits 0 and changes nothing;
- DDL 被拒: as the runtime account, TRUNCATE / DROP TABLE / ALTER TABLE /
  CREATE TABLE / CREATE TRIGGER / DROP TRIGGER / CREATE DATABASE each fail with
  1142 / 1044 / 1227; tables, trigger and ledger rows are all still there;
- 正常路径（应用语句）: DML, GET_LOCK / RELEASE_LOCK, the session lock wait,
  a READ COMMITTED transaction, FOR UPDATE SKIP LOCKED;
- 触发器照常: a ledger insert moves the wallet's balance and version; an UPDATE
  of it is refused by the trigger (SIGNAL SQLSTATE 45000);
- 端到端: a usage billing sweep on a runtime-account engine bills as root does;
- 授权多出, 作用域多出, 误配成全权限: exit 1, the differences listed;
- 口令不一致: exit 1, the existing password untouched;
- 输入校验: exit 2, with an engine stand-in that fails if it is ever called;
- 日志不泄密: no output or log record carries a password or a connection string.

The MySQL cases need `BILLING_TEST_DATABASE_URL` (root, this worker's own database);
they skip without it — **a skip is not a pass**, CI sets it. MySQL accounts are
server-wide, so the runtime account is `rt_<xdist worker>`, dropped by root before
and after every case. Root migrates, seeds and cleans; DDL by the runtime account
appears only as statements expected to fail. The billing world is copied from
test_usage_billing_concurrency.py (fictional prices and rates).
"""

from __future__ import annotations

import datetime as dt
import itertools
import logging
import os
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal

import pytest
from alembic.config import Config
from sqlalchemy import Engine, create_engine, delete, func, inspect, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app import cli
from app.core.config import Settings, get_settings
from app.core.database import create_database_engine, create_session_factory
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider
from app.models.auth import User, UserRole, UserStatus
from app.models.integration import CredentialStatus, IntegrationCredential, ProjectStatusDelivery
from app.models.pricing_rules import PricingRule, PricingScope, PricingStrategy
from app.models.tenancy import Project, Tenant
from app.models.usage import UsageEvent, UsageEventStatus
from app.models.wallet import ReferenceType, TransactionType, Wallet, WalletTransaction
from app.repositories import usage_events as event_repository
from app.repositories import wallet as wallet_repository
from app.schemas.provider_prices import ComponentInput
from app.services import (
    ai_catalog,
    customers,
    db_runtime_account,
    fx_rates,
    pricing_rules,
    provider_prices,
    usage_billing,
)
from app.services.auth import RequestContext

TEST_EMAIL_DOMAIN = "@db-runtime-account-test.example.com"
CONTEXT = RequestContext(ip_address="203.0.113.9", user_agent="db-runtime-account-test")

T0 = dt.datetime(2026, 9, 29, 8, 30, 0)
EVENT_AT = dt.datetime(2026, 9, 29, 9, 30, 0, 250000)
NOW = dt.datetime(2026, 9, 29, 10, 30, 0, 500000)
LEASE_SECONDS = 120
MAX_ATTEMPTS = 10
SLOTS = 2

TOKENS = {
    "input_tokens": 1000,
    "output_tokens": 2000,
    "cache_creation_input_tokens": 500,
    "cache_read_input_tokens": 3000,
}
# Fictional USD prices per 1 000 tokens and a fictional rate: see test_usage_billing.py.
USD_RATES = {
    "LLM_INPUT_TOKEN": "0.0625",
    "LLM_OUTPUT_TOKEN": "0.25",
    "LLM_CACHE_WRITE_TOKEN": "0.125",
    "LLM_CACHE_READ_TOKEN": "0.0078125",
}
FX_RATE = "4.5"
PER_THOUSAND = "1000"
MARKUP_BILLABLE = Decimal("5.83593750")
OPENING = Decimal("10000")

# MySQL error numbers. DDL by the runtime account may raise any of the three privilege
# errors (table / database / "you need the … privilege").
_ER_TABLEACCESS_DENIED = 1142
_ER_DBACCESS_DENIED = 1044
_ER_SPECIFIC_ACCESS_DENIED = 1227
_PRIVILEGE_ERRORS = (_ER_TABLEACCESS_DENIED, _ER_DBACCESS_DENIED, _ER_SPECIFIC_ACCESS_DENIED)
# A trigger's SIGNAL SQLSTATE '45000' reaches the client as this error.
_ER_SIGNAL_EXCEPTION = 1644
_ER_ACCESS_DENIED = 1045

_LEDGER_TRIGGER = "trg_wallet_transactions_before_update"
_PROBE = "rt_probe"

_NUMBERS = itertools.count(1)


class Clock:
    def __init__(self, moment: dt.datetime) -> None:
        self.now = moment

    def __call__(self) -> dt.datetime:
        return self.now


# --- the world (as in test_usage_billing_concurrency.py) ---------------------------------


class World:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.clock = Clock(T0)
        with factory() as session:
            admin = User(
                email=f"admin-{next(_NUMBERS)}{TEST_EMAIL_DOMAIN}",
                password_hash="not-a-real-hash",
                role=UserRole.ADMIN,
                status=UserStatus.ACTIVE,
                created_at=T0,
                updated_at=T0,
            )
            session.add(admin)
            session.commit()
            self.admin = admin
        self.provider = ai_catalog.create_provider(
            factory,
            actor=self.admin,
            code="anthropic",
            display_name="Fictional provider",
            context=CONTEXT,
            clock=self.clock,
        )
        self.model = ai_catalog.create_model(
            factory,
            actor=self.admin,
            provider_id=self.provider.id,
            code="claude-x",
            display_name="Fictional model",
            context=CONTEXT,
            clock=self.clock,
        )
        self.tenant_id, self.project_id, self.credential_id = self._tenant()
        self.fund(OPENING)

    def _tenant(self) -> tuple[int, int, int]:
        number = next(_NUMBERS)
        detail = customers.create_customer(
            self.factory,
            actor=self.admin,
            company_name="Fictional Hot Tenant Sdn Bhd",
            email=f"tenant-{number}{TEST_EMAIL_DOMAIN}",
            context=CONTEXT,
            now=T0,
        )
        project = customers.create_project(
            self.factory,
            actor=self.admin,
            customer_id=detail.id,
            name="Chatbot",
            context=CONTEXT,
            now=T0,
        )
        with self.factory() as session:
            tenant_id = session.execute(
                select(Tenant.id).where(Tenant.public_id == detail.id)
            ).scalar_one()
            project_id = session.execute(
                select(Project.id).where(Project.public_id == project.id)
            ).scalar_one()
            credential = IntegrationCredential(
                tenant_id=tenant_id,
                project_id=project_id,
                public_api_key=f"ak_{number:032d}",
                key_version=1,
                encrypted_secret="not-a-real-ciphertext",
                encryption_key_version=1,
                status=CredentialStatus.ACTIVE,
                valid_from=T0,
                created_at=T0,
            )
            session.add(credential)
            session.commit()
            return tenant_id, project_id, credential.id

    def fund(self, amount: Decimal) -> None:
        with self.factory() as session:
            wallet_repository.post_transaction(
                session,
                tenant_id=self.tenant_id,
                transaction_type=TransactionType.ADJUSTMENT_CREDIT,
                amount=amount,
                reference_type=ReferenceType.ADMIN_ADJUSTMENT,
                reference_id=f"fund-{next(_NUMBERS)}",
                now=T0,
                created_by=self.admin.id,
                description="Fictional top-up for a billing test",
                actor_role="ADMIN",
            )
            session.commit()

    def price_draft(self, rates: Mapping[str, str] = USD_RATES) -> str:
        components = [
            ComponentInput.model_validate(
                {"component_code": code, "unit_quantity": PER_THOUSAND, "rate_amount": rate}
            )
            for code, rate in rates.items()
        ]
        return provider_prices.create_draft(
            self.factory,
            actor=self.admin,
            provider_id=self.provider.id,
            model_id=self.model.id,
            source_currency="USD",
            source_reference="Fictional price page",
            components=components,
            context=CONTEXT,
            clock=self.clock,
        ).id

    def publish_price(self, draft: str) -> str:
        return provider_prices.publish(
            self.factory,
            actor=self.admin,
            price_version_id=draft,
            effective_from=None,
            context=CONTEXT,
            clock=self.clock,
        ).id

    def fx_draft(self, rate: str = FX_RATE) -> str:
        return fx_rates.create_draft(
            self.factory,
            actor=self.admin,
            base_currency="USD",
            rate=Decimal(rate),
            observed_at=T0,
            source_reference="Fictional quote",
            context=CONTEXT,
            clock=self.clock,
        ).id

    def publish_fx(self, draft: str) -> str:
        return fx_rates.publish(
            self.factory,
            actor=self.admin,
            fx_rate_id=draft,
            effective_from=None,
            context=CONTEXT,
            clock=self.clock,
        ).id

    def rule_draft(self, multiplier: str = "2") -> str:
        """A GLOBAL MARKUP draft."""
        return pricing_rules.create_draft(
            self.factory,
            actor=self.admin,
            priority_scope=PricingScope.GLOBAL,
            customer_id=None,
            project_id=None,
            provider_id=None,
            model_id=None,
            strategy=PricingStrategy.MARKUP,
            markup_multiplier=Decimal(multiplier),
            components=None,
            context=CONTEXT,
            clock=self.clock,
        ).id

    def publish_rule(self, draft: str) -> str:
        return pricing_rules.publish(
            self.factory,
            actor=self.admin,
            rule_id=draft,
            effective_from=None,
            context=CONTEXT,
            clock=self.clock,
        ).id

    def publish_markup_usd(self) -> None:
        self.publish_price(self.price_draft())
        self.publish_fx(self.fx_draft())
        self.publish_rule(self.rule_draft())

    def event(self, occurred_at: dt.datetime = EVENT_AT) -> int:
        number = next(_NUMBERS)
        with self.factory() as session:
            meter = event_repository.find_meter_type(session, "LLM_TOKEN")
            assert meter is not None
            row = event_repository.insert_event(
                session,
                event_id=f"00000000-0000-7000-8000-{number:012d}",
                schema_version="1.0",
                tenant_id=self.tenant_id,
                project_id=self.project_id,
                integration_credential_id=self.credential_id,
                request_id=f"call-{number}",
                conversation_id=None,
                provider_code_raw="anthropic",
                model_code_raw="claude-x",
                usage_meter_type_id=meter.id,
                payload_shape=meter.payload_shape,
                quantity_kind=meter.quantity_kind,
                unit=meter.unit,
                tokens=dict(TOKENS),
                quantity=None,
                payload_fingerprint="0" * 64,
                occurred_at=occurred_at,
                now=T0,
            )
            session.commit()
            return row.id

    def row(self, event_id: int) -> UsageEvent:
        with self.factory() as session:
            found = session.get(UsageEvent, event_id)
            assert found is not None
            session.expunge(found)
            return found

    def usage_rows(self) -> list[WalletTransaction]:
        statement = select(WalletTransaction).where(
            WalletTransaction.transaction_type == TransactionType.AI_USAGE,
            WalletTransaction.tenant_id == self.tenant_id,
        )
        with self.factory() as session:
            found = list(session.execute(statement).scalars())
            session.expunge_all()
            return found

    def wallet(self) -> tuple[Decimal, int]:
        """The wallet's balance and version."""
        with self.factory() as session:
            statement = select(Wallet.balance, Wallet.version).where(
                Wallet.tenant_id == self.tenant_id
            )
            balance, version = session.execute(statement).one()
            return balance, version


def clean(engine: Engine) -> None:
    """⚠️ The database is shared: wipe this file's rows before and after every case, as
    test_usage_billing_concurrency.py does (the ledger refuses DELETE, so root turns the
    foreign key checks off and truncates; the lock rows of 0014 / 0015 stay)."""
    truncated = (
        "usage_event_conflicts",
        "usage_events",
        "wallet_transactions",
        "provider_price_components",
        "provider_price_versions",
        "pricing_rule_components",
        "pricing_rules",
        "fx_fetch_attempts",
        "fx_rate_versions",
        "domain_outbox",
        "audit_logs",
    )
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        try:
            for table in truncated:
                connection.exec_driver_sql(f"TRUNCATE TABLE {table}")
        finally:
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")
    with engine.connect() as connection:
        project_rules = select(func.count()).select_from(PricingRule)
        left = connection.execute(project_rules.where(PricingRule.project_id.is_not(None)))
        assert left.scalar_one() == 0
    with engine.begin() as connection:
        ours = select(Tenant.id).where(Tenant.email.like(f"%{TEST_EMAIL_DOMAIN}"))
        connection.execute(
            delete(IntegrationCredential).where(IntegrationCredential.tenant_id.in_(ours))
        )
        connection.execute(
            delete(ProjectStatusDelivery).where(ProjectStatusDelivery.tenant_id.in_(ours))
        )
        connection.execute(delete(Project).where(Project.tenant_id.in_(ours)))
        connection.execute(delete(Wallet).where(Wallet.tenant_id.in_(ours)))
        connection.execute(delete(Tenant).where(Tenant.email.like(f"%{TEST_EMAIL_DOMAIN}")))
        connection.execute(delete(AiModelAlias))
        connection.execute(delete(AiModel))
        connection.execute(delete(AiProvider))
        connection.execute(delete(User).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}")))


# --- the command ------------------------------------------------------------------------


def run_command(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    database_url: str,
    root_password: str,
) -> tuple[int, str, str]:
    """`python -m app.cli db-runtime-account` with these inputs: exit code, stdout, stderr."""
    monkeypatch.setenv("BILLING_DATABASE_URL", database_url)
    monkeypatch.setenv("BILLING_MYSQL_ROOT_PASSWORD", root_password)
    get_settings.cache_clear()
    try:
        code = cli.main(["db-runtime-account"])
    finally:
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    return code, out, err


def assert_no_secrets(seen: str, *passwords: str) -> None:
    """日志不泄密: no password and no connection string anywhere in `seen`."""
    for password in passwords:
        assert password not in seen
    assert "://" not in seen


# --- input validation (unit: no database) -------------------------------------------------

GOOD_PASSWORD = "A1b2C3d4E5f6G7h8J9k0L1m2"
ROOT_PASSWORD = "fictional-root-password"


def _url(
    *,
    driver: str = "mysql+pymysql",
    user: str = "rt_unit",
    password: str = GOOD_PASSWORD,
    database: str = "billing_unit",
) -> str:
    # A fictional host: the engine stand-in fails before anything could connect to it.
    url = URL.create(
        driver, username=user, password=password, host="db.invalid", port=3306, database=database
    )
    return url.render_as_string(hide_password=False)


@pytest.fixture
def no_database(monkeypatch) -> list[Settings]:
    """An engine stand-in that must never be called: validation fails before any connection."""
    calls: list[Settings] = []

    def never(settings: Settings) -> Engine:
        calls.append(settings)
        raise AssertionError("an engine was built although the input is invalid")

    monkeypatch.setattr(db_runtime_account, "create_database_engine", never)
    return calls


_SHORT = GOOD_PASSWORD[:23]


@pytest.mark.parametrize(
    ("database_url", "password"),
    [
        pytest.param(_url(user="root"), GOOD_PASSWORD, id="user-root"),
        pytest.param(_url(user="rt-app"), GOOD_PASSWORD, id="user-dash"),
        pytest.param(_url(user="rt'app"), GOOD_PASSWORD, id="user-quote"),
        pytest.param(_url(user="r" * 33), GOOD_PASSWORD, id="user-33-chars"),
        pytest.param(_url(database="billing-x"), GOOD_PASSWORD, id="database-dash"),
        pytest.param(_url(password=_SHORT + "@"), _SHORT + "@", id="password-at"),
        pytest.param(_url(password=_SHORT), _SHORT, id="password-23-chars"),
        pytest.param(_url(driver="postgresql+psycopg"), GOOD_PASSWORD, id="not-mysql"),
        pytest.param(_url(driver="mysql+mysqldb"), GOOD_PASSWORD, id="not-pymysql"),
        pytest.param("not a url", GOOD_PASSWORD, id="not-a-url"),
    ],
)
def test_invalid_input_exits_2_without_connecting(
    monkeypatch, capsys, caplog, no_database, database_url: str, password: str
) -> None:
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(monkeypatch, capsys, database_url, ROOT_PASSWORD)

    assert code == 2
    assert no_database == []
    assert out == ""
    assert err.strip()
    assert_no_secrets(out + err + caplog.text, password, ROOT_PASSWORD)


def test_an_empty_root_password_exits_2_without_connecting(
    monkeypatch, capsys, caplog, no_database
) -> None:
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(monkeypatch, capsys, _url(), "")

    assert code == 2
    assert no_database == []
    assert "BILLING_MYSQL_ROOT_PASSWORD" in err
    assert_no_secrets(out + err + caplog.text, GOOD_PASSWORD)


def test_the_grant_check_compares_scopes_and_privileges_exactly() -> None:
    expected = db_runtime_account.expected_grants("billing")

    def differences(lines: list[str]) -> list[str]:
        parsed = db_runtime_account.parse_grants(lines)
        return db_runtime_account.grant_differences(parsed, expected)

    usage = "GRANT USAGE ON *.* TO `rt`@`%`"
    dml = "GRANT DELETE, UPDATE, INSERT, SELECT ON `billing`.* TO `rt`@`%`"
    assert db_runtime_account.parse_grants([dml, usage]) == expected
    assert differences([usage, dml]) == []
    assert differences([usage, dml + " WITH GRANT OPTION"]) == ["extra on billing.*: GRANT OPTION"]
    assert differences([usage, "GRANT SELECT, INSERT ON `billing`.* TO `rt`@`%`"]) == [
        "missing on billing.*: DELETE, UPDATE"
    ]
    assert differences([dml]) == ["missing on *.*: USAGE"]
    assert differences([usage, dml, "GRANT `billing_role`@`%` TO `rt`@`%`"]) == [
        "extra on (roles): `billing_role`@`%`"
    ]


# --- MySQL fixtures -----------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    user: str
    password: str
    database: str
    # The runtime account's connection string on this worker's database.
    url: str
    root_password: str

    def url_with(self, password: str) -> str:
        return _account_url(self.url, self.user, password)

    def settings(self) -> Settings:
        return get_settings().model_copy(update={"database_url": self.url})

    def ok_line(self) -> str:
        return f"db runtime account {self.user}@% ok on {self.database}\n"


def _account_url(base: str, user: str, password: str) -> str:
    url = make_url(base).set(username=user, password=password)
    return url.render_as_string(hide_password=False)


def _as_root(engine: Engine, statement: str, **values: object) -> None:
    with engine.connect() as opened:
        connection = opened.execution_options(isolation_level="AUTOCOMMIT")
        connection.execute(text(statement), values)


def _drop_user(engine: Engine, user: str) -> None:
    _as_root(engine, f"DROP USER IF EXISTS '{user}'@'%'")


@pytest.fixture
def root_engine(monkeypatch) -> Iterator[Engine]:
    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; these cases need a real MySQL")
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()
    created = create_engine(url)
    clean(created)
    try:
        yield created
    finally:
        clean(created)
        created.dispose()
        get_settings.cache_clear()


@pytest.fixture
def account(root_engine) -> Iterator[Account]:
    """This xdist worker's runtime account name (accounts are server-wide), not created yet."""
    root = root_engine.url
    assert root.username == "root" and root.password and root.database
    user = f"rt_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    password = secrets.token_hex(16)
    url = _account_url(root.render_as_string(hide_password=False), user, password)
    _drop_user(root_engine, user)
    try:
        yield Account(
            user=user,
            password=password,
            database=root.database,
            url=url,
            root_password=root.password,
        )
    finally:
        _drop_user(root_engine, user)


@pytest.fixture
def runtime_engine(account) -> Iterator[Engine]:
    """The account created by the service, and an engine that logs in as it."""
    report = db_runtime_account.ensure_runtime_account(account.settings(), account.root_password)
    assert report.outcome is db_runtime_account.Outcome.OK, report.problems
    engine = create_database_engine(account.settings())
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def world(root_engine) -> World:
    """Seeded by root."""
    return World(create_session_factory(root_engine))


def grants(engine: Engine, user: str) -> tuple[int, dict[str, set[str]]]:
    """`SHOW GRANTS` as root: the number of lines and scope → privileges, parsed here
    rather than by the code under test."""
    with engine.connect() as connection:
        lines = connection.execute(text(f"SHOW GRANTS FOR '{user}'@'%'")).scalars().all()
    parsed: dict[str, set[str]] = {}
    for line in lines:
        head, _, rest = line.partition(" ON ")
        scope, _, tail = rest.partition(" TO ")
        assert head.startswith("GRANT ") and tail and " WITH " not in tail, line
        parsed[scope.replace("`", "")] = set(head.removeprefix("GRANT ").split(", "))
    return len(lines), parsed


def exactly_dml(account: Account) -> tuple[int, dict[str, set[str]]]:
    privileges = set(db_runtime_account.RUNTIME_PRIVILEGES)
    return 2, {"*.*": {"USAGE"}, f"{account.database}.*": privileges}


def logged_in_as(url: str) -> str:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return connection.execute(text("SELECT CURRENT_USER()")).scalar_one()
    finally:
        engine.dispose()


# --- creating the account -----------------------------------------------------------------


def test_the_command_creates_the_account_with_exactly_dml(
    root_engine, account, monkeypatch, capsys, caplog
) -> None:
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(monkeypatch, capsys, account.url, account.root_password)

    assert (code, out, err) == (0, account.ok_line(), "")
    assert grants(root_engine, account.user) == exactly_dml(account)
    assert logged_in_as(account.url) == f"{account.user}@%"
    assert_no_secrets(out + err + caplog.text, account.password, account.root_password)


def test_the_command_is_idempotent(root_engine, account, monkeypatch, capsys) -> None:
    first = run_command(monkeypatch, capsys, account.url, account.root_password)
    after_first = grants(root_engine, account.user)
    second = run_command(monkeypatch, capsys, account.url, account.root_password)

    assert first == second == (0, account.ok_line(), "")
    assert after_first == grants(root_engine, account.user) == exactly_dml(account)
    assert logged_in_as(account.url) == f"{account.user}@%"


# --- what the runtime account cannot do -----------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "TRUNCATE TABLE wallet_transactions",
        "DROP TABLE wallet_transactions",
        f"ALTER TABLE wallet_transactions ADD COLUMN {_PROBE} INT",
        f"CREATE TABLE {_PROBE} (id INT PRIMARY KEY)",
        f"CREATE TRIGGER trg_{_PROBE} BEFORE INSERT ON wallets FOR EACH ROW SET NEW.version = 0",
        f"DROP TRIGGER {_LEDGER_TRIGGER}",
        "CREATE DATABASE {database}_" + _PROBE,
    ],
)
def test_the_runtime_account_cannot_run_ddl(
    root_engine, account, runtime_engine, world, statement: str
) -> None:
    """INV-4, INV-5, INV-12: refused; tables, trigger and ledger rows all still there."""
    with root_engine.connect() as connection:
        ledger_rows = connection.execute(
            select(func.count()).select_from(WalletTransaction)
        ).scalar_one()
    assert ledger_rows >= 1

    with runtime_engine.connect() as connection:
        with pytest.raises(DBAPIError) as raised:
            connection.execute(text(statement.format(database=account.database)))

    errno = raised.value.orig.args[0]
    assert errno in _PRIVILEGE_ERRORS, errno
    inspector = inspect(root_engine)
    assert inspector.has_table("wallet_transactions")
    assert not inspector.has_table(_PROBE)
    columns = {column["name"] for column in inspector.get_columns("wallet_transactions")}
    assert _PROBE not in columns
    with root_engine.connect() as connection:
        after = connection.execute(select(func.count()).select_from(WalletTransaction))
        assert after.scalar_one() == ledger_rows
        triggers = set(
            connection.execute(
                text(
                    "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS"
                    " WHERE TRIGGER_SCHEMA = DATABASE()"
                )
            ).scalars()
        )
        databases = connection.execute(
            text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :name"),
            {"name": f"{account.database}_{_PROBE}"},
        ).scalar_one()
    assert _LEDGER_TRIGGER in triggers
    assert f"trg_{_PROBE}" not in triggers
    assert databases == 0


# --- what the application does still works ------------------------------------------------


def test_the_runtime_account_runs_the_application_statements(root_engine, runtime_engine) -> None:
    factory = create_session_factory(runtime_engine)
    # INSERT.
    with factory() as session:
        users = [
            User(
                email=f"dml-{next(_NUMBERS)}{TEST_EMAIL_DOMAIN}",
                password_hash="not-a-real-hash",
                role=UserRole.ADMIN,
                status=UserStatus.ACTIVE,
                created_at=T0,
                updated_at=T0,
            )
            for _ in range(2)
        ]
        session.add_all(users)
        session.commit()
        held_id, free_id = users[0].id, users[1].id

    # FOR UPDATE SKIP LOCKED passes the row root holds and locks the other; UPDATE it.
    edited = NOW.replace(microsecond=0)
    with root_engine.connect() as holder:
        transaction = holder.begin()
        holder.execute(select(User.id).where(User.id == held_id).with_for_update())
        try:
            with factory() as session:
                statement = (
                    select(User)
                    .where(User.id.in_([held_id, free_id]))
                    .with_for_update(skip_locked=True)
                )
                locked = session.execute(statement).scalars().all()
                assert [user.id for user in locked] == [free_id]
                locked[0].updated_at = edited
                session.commit()
        finally:
            transaction.rollback()

    # SELECT, then DELETE.
    ours = User.id.in_([held_id, free_id])
    with factory() as session:
        found = session.get(User, free_id)
        assert found is not None and found.updated_at == edited
        session.execute(delete(User).where(ours))
        session.commit()
    with factory() as session:
        left = session.execute(select(func.count()).select_from(User).where(ours))
        assert left.scalar_one() == 0

    with runtime_engine.connect() as connection:
        # Named locks (sweep slots, payment and retention tasks).
        name = "CONCAT(DATABASE(), ' db-runtime-account probe')"
        assert connection.execute(text(f"SELECT GET_LOCK({name}, 0)")).scalar() == 1
        assert connection.execute(text(f"SELECT RELEASE_LOCK({name})")).scalar() == 1
        # The billing transaction's session lock wait.
        connection.execute(text("SET SESSION innodb_lock_wait_timeout = 5"))
        lock_wait = connection.execute(text("SELECT @@SESSION.innodb_lock_wait_timeout"))
        assert lock_wait.scalar() == 5
        connection.rollback()

    with runtime_engine.connect() as connection:
        connection.execution_options(isolation_level="READ COMMITTED")
        with connection.begin():
            isolation = connection.execute(text("SELECT @@transaction_isolation")).scalar()
            assert isolation == "READ-COMMITTED"
            connection.execute(select(func.count()).select_from(User)).scalar_one()


def test_the_ledger_triggers_work_under_the_runtime_account(runtime_engine, world) -> None:
    """INV-4 / INV-5: the insert moves the wallet; an UPDATE of the ledger row is refused."""
    balance, version = world.wallet()
    factory = create_session_factory(runtime_engine)
    with factory() as session:
        posted = wallet_repository.post_transaction(
            session,
            tenant_id=world.tenant_id,
            transaction_type=TransactionType.ADJUSTMENT_CREDIT,
            amount=Decimal("2.5"),
            reference_type=ReferenceType.ADMIN_ADJUSTMENT,
            reference_id=f"runtime-{next(_NUMBERS)}",
            now=T0,
            created_by=world.admin.id,
            description="Fictional credit by the runtime account",
            actor_role="ADMIN",
        )
        session.commit()
        ledger_id = posted.transaction.id

    assert world.wallet() == (balance + Decimal("2.5"), version + 1)

    with runtime_engine.connect() as connection:
        with pytest.raises(DBAPIError) as raised:
            connection.execute(
                text("UPDATE wallet_transactions SET description = 'edited' WHERE id = :id"),
                {"id": ledger_id},
            )
        connection.rollback()

    errno, message = raised.value.orig.args[:2]
    assert (errno, message) == (_ER_SIGNAL_EXCEPTION, "wallet_transactions is append-only")
    assert world.wallet() == (balance + Decimal("2.5"), version + 1)


def _sweep(factory: sessionmaker[Session]) -> usage_billing.SweepResult:
    return usage_billing.bill_pending_events(
        factory,
        lease_seconds=LEASE_SECONDS,
        max_attempts=MAX_ATTEMPTS,
        clock=lambda: NOW,
        parallelism=SLOTS,
    )


def test_a_usage_billing_sweep_bills_as_it_does_under_root(
    root_engine, runtime_engine, world
) -> None:
    """端到端: one event billed by a runtime-account sweep, one by a root sweep."""
    world.publish_markup_usd()
    balance, _version = world.wallet()

    by_runtime = world.event()
    runtime_result = _sweep(create_session_factory(runtime_engine))
    by_root = world.event()
    root_result = _sweep(create_session_factory(root_engine))

    processed_once = {usage_billing.Outcome.PROCESSED: 1}
    assert runtime_result.outcomes == root_result.outcomes == processed_once
    ledger = {line.reference_id: line for line in world.usage_rows()}
    assert len(ledger) == 2
    for event_id in (by_runtime, by_root):
        row = world.row(event_id)
        assert row.status is UsageEventStatus.PROCESSED
        assert row.billable_cost == MARKUP_BILLABLE
        line = ledger[row.event_id]
        assert row.wallet_transaction_id == line.id
        assert line.amount == -MARKUP_BILLABLE
    assert world.wallet()[0] == balance - 2 * MARKUP_BILLABLE


# --- the check refuses anything but exactly the four ------------------------------------------


@pytest.mark.parametrize(
    ("grant", "listed"),
    [
        pytest.param("GRANT DROP ON `{database}`.* TO '{user}'@'%'", ["DROP"], id="extra-drop"),
        pytest.param(
            "GRANT SELECT ON mysql.* TO '{user}'@'%'", ["mysql.*", "SELECT"], id="extra-scope"
        ),
        pytest.param(
            "GRANT ALL PRIVILEGES ON `{database}`.* TO '{user}'@'%'",
            ["ALL PRIVILEGES"],
            id="all-privileges",
        ),
    ],
)
def test_more_than_dml_exits_1_and_lists_the_difference(
    root_engine, account, monkeypatch, capsys, caplog, grant: str, listed: list[str]
) -> None:
    assert run_command(monkeypatch, capsys, account.url, account.root_password)[0] == 0
    _as_root(root_engine, grant.format(database=account.database, user=account.user))
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(monkeypatch, capsys, account.url, account.root_password)

    assert code == 1
    assert out == ""
    assert err.startswith("extra on ")
    for name in listed:
        assert name in err
    assert_no_secrets(out + err + caplog.text, account.password, account.root_password)


def test_another_password_exits_1_and_leaves_the_account_alone(
    root_engine, account, monkeypatch, capsys, caplog
) -> None:
    old = secrets.token_hex(16)
    grantee = f"'{account.user}'@'%'"
    _as_root(root_engine, f"CREATE USER {grantee} IDENTIFIED BY :password", password=old)
    privileges = ", ".join(db_runtime_account.RUNTIME_PRIVILEGES)
    _as_root(root_engine, f"GRANT {privileges} ON `{account.database}`.* TO {grantee}")
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(monkeypatch, capsys, account.url, account.root_password)

    assert code == 1
    assert out == ""
    assert f"MySQL error {_ER_ACCESS_DENIED}" in err
    assert "rotation" in err
    # Not changed: the old password still logs in, the new one does not.
    assert logged_in_as(account.url_with(old)) == f"{account.user}@%"
    with pytest.raises(DBAPIError) as raised:
        logged_in_as(account.url)
    assert raised.value.orig.args[0] == _ER_ACCESS_DENIED
    assert grants(root_engine, account.user) == exactly_dml(account)
    assert_no_secrets(out + err + caplog.text, account.password, old, account.root_password)


def test_a_wrong_root_password_exits_1_without_leaking(
    account, monkeypatch, capsys, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    wrong = secrets.token_hex(16)

    code, out, err = run_command(monkeypatch, capsys, account.url, wrong)

    assert code == 1
    assert out == ""
    assert f"MySQL error {_ER_ACCESS_DENIED}" in err
    assert_no_secrets(out + err + caplog.text, account.password, wrong, account.root_password)
