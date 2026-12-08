"""The runtime database account (design gate #881 v3 §2「新命令」, §7 rows 1–12, AIH-TASK-271).

Rows of design §7 covered here:

- **正常路径（建号）**, **幂等** — the service and `python -m app.cli db-runtime-account`
  against a real MySQL: exactly USAGE + the four DML privileges, and it logs in;
- **DDL 被拒** — the runtime account's TRUNCATE / DROP TABLE / ALTER TABLE / CREATE TABLE /
  CREATE TRIGGER / DROP TRIGGER / CREATE DATABASE are refused (1142 / 1044 / 1227);
  the ledger, its triggers and its rows stay;
- **正常路径（应用语句）**, **触发器在运行账号下照常工作**;
- **端到端代表路径** — one billing sweep under the runtime account, the same as under root;
- **授权多出**, **授权作用域多出**, **误配成全权限账号**, **口令不一致** — exit 1;
- **输入校验** — exit 2 without a connection (an engine stand-in that must not be called);
- **日志不泄密** — no password and no URL in stdout, stderr or the log records.

The MySQL cases need `BILLING_TEST_DATABASE_URL` (root, this worker's database); they skip
without it — **a skip is not a pass**, CI sets it. MySQL accounts are server-wide and the xdist
workers share one server, so the account name carries the worker id; the fixture drops it at the
end. Root builds the account, migrates this worker's database and seeds and wipes it; the runtime
account runs DDL only as statements expected to be refused. The billing world is copied from
test_usage_billing_concurrency.py. Passwords are letters only (CLAUDE.md: no digits in secret
literals).
"""

from __future__ import annotations

import datetime as dt
import itertools
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal

import pytest
from alembic.config import Config
from sqlalchemy import Engine, create_engine, delete, func, inspect, select, text, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app import cli
from app.core.config import Settings, get_settings
from app.core.database import create_session_factory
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
    fx_rates,
    pricing_rules,
    provider_prices,
    usage_billing,
)
from app.services import db_runtime_account as runtime_account
from app.services.auth import RequestContext
from app.services.db_runtime_account import (
    RUNTIME_PRIVILEGES,
    Status,
    expected_grants,
    grant_difference,
    parse_grants,
)
from app.services.usage_billing import Outcome

# Letters only, at least 24 (the runtime password format); none of them is a real credential.
RUNTIME_PASSWORD = "RuntimeAccountPassphraseForTests"
OTHER_RUNTIME_PASSWORD = "AnotherRuntimeAccountPassphrase"
WRONG_ROOT_PASSWORD = "NotTheSuperuserPassphrase"
UNIT_ROOT_PASSWORD = "a-perfectly-fine-superuser-passphrase"

TEST_EMAIL_DOMAIN = "@db-runtime-account-test.example.com"
CONTEXT = RequestContext(ip_address="203.0.113.9", user_agent="db-runtime-account-test")
COMMAND = ["db-runtime-account"]

# MySQL error numbers.
_ER_DBACCESS_DENIED = 1044
_ER_ACCESS_DENIED = 1045
_ER_TABLEACCESS_DENIED = 1142
_ER_SPECIFIC_ACCESS_DENIED = 1227
_ER_SIGNAL_EXCEPTION = 1644
_PRIVILEGE_ERRORS = {_ER_DBACCESS_DENIED, _ER_TABLEACCESS_DENIED, _ER_SPECIFIC_ACCESS_DENIED}

_NUMBERS = itertools.count(1)


# --- the billing world (as in test_usage_billing_concurrency.py) -----------------------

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


class Clock:
    def __init__(self, moment: dt.datetime) -> None:
        self.now = moment

    def __call__(self) -> dt.datetime:
        return self.now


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
            company_name="Fictional Runtime Account Tenant Sdn Bhd",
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

    def fund(self, amount: Decimal, factory: sessionmaker[Session] | None = None) -> int:
        """An admin credit through `factory` (the world's own by default); the ledger row id."""
        with (factory or self.factory)() as session:
            posted = wallet_repository.post_transaction(
                session,
                tenant_id=self.tenant_id,
                transaction_type=TransactionType.ADJUSTMENT_CREDIT,
                amount=amount,
                reference_type=ReferenceType.ADMIN_ADJUSTMENT,
                reference_id=f"fund-{next(_NUMBERS)}",
                now=T0,
                created_by=self.admin.id,
                description="Fictional top-up for a runtime account test",
                actor_role="ADMIN",
            )
            session.commit()
            return int(posted.transaction.id)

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
        """A global MARKUP draft."""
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

    def bill(self, factory: sessionmaker[Session], at: dt.datetime) -> usage_billing.SweepResult:
        return usage_billing.bill_pending_events(
            factory,
            lease_seconds=LEASE_SECONDS,
            max_attempts=MAX_ATTEMPTS,
            clock=lambda: at,
            parallelism=SLOTS,
        )

    def row(self, event_id: int) -> UsageEvent:
        with self.factory() as session:
            found = session.get(UsageEvent, event_id)
            assert found is not None
            session.expunge(found)
            return found

    def usage_rows(self, reference_id: str) -> list[WalletTransaction]:
        statement = select(WalletTransaction).where(
            WalletTransaction.transaction_type == TransactionType.AI_USAGE,
            WalletTransaction.tenant_id == self.tenant_id,
            WalletTransaction.reference_id == reference_id,
        )
        with self.factory() as session:
            found = list(session.execute(statement).scalars())
            session.expunge_all()
            return found

    def wallet(self) -> tuple[Decimal, int]:
        """(balance, version), as committed."""
        with self.factory() as session:
            statement = select(Wallet.balance, Wallet.version).where(
                Wallet.tenant_id == self.tenant_id
            )
            balance, version = session.execute(statement).one()
            return balance, version


def clean(engine: Engine) -> None:
    """⚠️ The database is shared: wipe this file's rows before and after every case (as
    test_usage_billing_concurrency.py does: the ledger refuses DELETE, so root TRUNCATEs it with
    the foreign key checks off; the lock rows of 0014 / 0015 stay)."""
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


# --- the MySQL fixtures ------------------------------------------------------------------


@dataclass(frozen=True)
class Mysql:
    """Root on this worker's test database, and the name of this worker's runtime account."""

    root: Engine
    root_url: URL
    user: str

    @property
    def database(self) -> str:
        assert self.root_url.database is not None
        return self.root_url.database

    @property
    def root_password(self) -> str:
        return self.root_url.password or ""

    @property
    def account(self) -> str:
        return f"'{self.user}'@'%'"

    def runtime_url(self, password: str = RUNTIME_PASSWORD) -> str:
        return self.root_url.set(username=self.user, password=password).render_as_string(
            hide_password=False
        )

    def settings(self, password: str = RUNTIME_PASSWORD) -> Settings:
        return Settings(database_url=self.runtime_url(password))

    def as_root(self, statement: str, **values: object) -> None:
        with self.root.connect() as opened:
            connection = opened.execution_options(isolation_level="AUTOCOMMIT")
            connection.execute(text(statement), values)

    def grants(self) -> dict[str, frozenset[str]]:
        with self.root.connect() as connection:
            rows = connection.execute(text(f"SHOW GRANTS FOR {self.account}")).scalars()
            return parse_grants(str(row) for row in rows)

    def account_exists(self) -> bool:
        with self.root.connect() as connection:
            found = connection.execute(
                text("SELECT COUNT(*) FROM mysql.user WHERE user = :user AND host = '%'"),
                {"user": self.user},
            )
            return found.scalar_one() == 1

    def can_log_in(self, password: str) -> bool:
        engine = create_engine(self.runtime_url(password))
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return True
        except OperationalError as error:
            assert error.orig.args[0] == _ER_ACCESS_DENIED
            return False
        finally:
            engine.dispose()

    def secrets(self) -> tuple[str, ...]:
        """What no output may contain: both runtime passwords, the root password, the URLs."""
        root_url = self.root_url.render_as_string(hide_password=False)
        return (
            RUNTIME_PASSWORD,
            OTHER_RUNTIME_PASSWORD,
            self.root_password,
            self.runtime_url(),
            root_url,
        )


def _worker_account() -> str:
    # MySQL accounts are server-wide: one per xdist worker.
    return f"rt_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"


@pytest.fixture
def mysql(monkeypatch) -> Iterator[Mysql]:
    # Read here, not at import: conftest's `pytest_configure` gives each worker its own database.
    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; these cases need a real MySQL")
    # ⚠️ The schema must come from alembic: only the migrations build the ledger triggers.
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()
    root = create_engine(url, pool_size=10, max_overflow=4)
    world = Mysql(root=root, root_url=make_url(url), user=_worker_account())
    world.as_root(f"DROP USER IF EXISTS {world.account}")
    clean(root)
    try:
        yield world
    finally:
        clean(root)
        world.as_root(f"DROP USER IF EXISTS {world.account}")
        root.dispose()


@pytest.fixture
def runtime(mysql) -> Iterator[Engine]:
    """An engine logged in as the runtime account, created by the service."""
    report = runtime_account.ensure_runtime_account(mysql.settings(), mysql.root_password)
    assert report.status is Status.OK, report.problems
    engine = create_engine(mysql.runtime_url())
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def world(mysql) -> World:
    return World(create_session_factory(mysql.root))


@pytest.fixture
def run_command(monkeypatch, capsys) -> Callable[[str, str], tuple[int, str, str]]:
    """`python -m app.cli db-runtime-account` with these two environment values.

    Returns (exit code, stdout, stderr).
    """

    def run(database_url: str, root_password: str) -> tuple[int, str, str]:
        monkeypatch.setenv("BILLING_DATABASE_URL", database_url)
        monkeypatch.setenv("BILLING_MYSQL_ROOT_PASSWORD", root_password)
        get_settings.cache_clear()
        try:
            code = cli.main(COMMAND)
        finally:
            get_settings.cache_clear()
        out, err = capsys.readouterr()
        return code, out, err

    return run


def assert_no_secrets(text_value: str, secrets: tuple[str, ...]) -> None:
    for secret in secrets:
        if secret:
            assert secret not in text_value


# --- SHOW GRANTS parsing (no database) ---------------------------------------------------


def test_the_privileges_are_the_four_dml_ones() -> None:
    assert RUNTIME_PRIVILEGES == ("SELECT", "INSERT", "UPDATE", "DELETE")
    assert expected_grants("billing") == {
        "*.*": frozenset({"USAGE"}),
        "billing.*": frozenset(RUNTIME_PRIVILEGES),
    }


def test_grants_compare_as_scope_to_privilege_sets_not_as_text() -> None:
    lines = [
        "GRANT DELETE, UPDATE, INSERT, SELECT ON `billing`.* TO `rt_app`@`%`",
        "GRANT USAGE ON *.* TO `rt_app`@`%`",
    ]

    assert parse_grants(lines) == expected_grants("billing")
    assert grant_difference(parse_grants(lines), expected_grants("billing")) == ({}, {})


@pytest.mark.parametrize(
    ("lines", "extra", "missing"),
    [
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT SELECT, INSERT, UPDATE, DELETE, DROP ON `billing`.* TO `rt_app`@`%`",
            ],
            {"billing.*": {"DROP"}},
            {},
            id="extra-privilege",
        ),
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT SELECT, INSERT, UPDATE, DELETE ON `billing`.* TO `rt_app`@`%`",
                "GRANT SELECT ON `mysql`.* TO `rt_app`@`%`",
            ],
            {"mysql.*": {"SELECT"}},
            {},
            id="extra-scope",
        ),
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT SELECT, INSERT, UPDATE, DELETE ON `billing`.* TO `rt_app`@`%` "
                "WITH GRANT OPTION",
            ],
            {"billing.*": {"GRANT OPTION"}},
            {},
            id="grant-option",
        ),
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT ALL PRIVILEGES ON `billing`.* TO `rt_app`@`%`",
            ],
            {"billing.*": {"ALL PRIVILEGES"}},
            {"billing.*": set(RUNTIME_PRIVILEGES)},
            id="all-privileges",
        ),
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT SELECT, INSERT ON `billing`.* TO `rt_app`@`%`",
            ],
            {},
            {"billing.*": {"UPDATE", "DELETE"}},
            id="missing-privileges",
        ),
        pytest.param(
            ["GRANT USAGE ON *.* TO `rt_app`@`%`"],
            {},
            {"billing.*": set(RUNTIME_PRIVILEGES)},
            id="missing-scope",
        ),
        pytest.param(
            [
                "GRANT USAGE ON *.* TO `rt_app`@`%`",
                "GRANT SELECT, INSERT, UPDATE, DELETE ON `billing`.* TO `rt_app`@`%`",
                "GRANT `some_role`@`%` TO `rt_app`@`%`",
            ],
            {"(unrecognised grant)": {"UNRECOGNISED"}},
            {},
            id="unrecognised-line",
        ),
    ],
)
def test_any_extra_or_missing_grant_is_a_difference(lines, extra, missing) -> None:
    found_extra, found_missing = grant_difference(parse_grants(lines), expected_grants("billing"))

    assert {scope: set(names) for scope, names in found_extra.items()} == extra
    assert {scope: set(names) for scope, names in found_missing.items()} == missing


# --- input validation (no database) ------------------------------------------------------


def _url(
    *,
    user: str | None = "rt_app",
    password: str | None = RUNTIME_PASSWORD,
    database: str | None = "billing",
    driver: str = "mysql+pymysql",
) -> str:
    return URL.create(
        driver,
        username=user,
        password=password,
        host="mysql",
        port=3306,
        database=database,
        query={"charset": "utf8mb4"},
    ).render_as_string(hide_password=False)


_INVALID_INPUTS = [
    pytest.param(_url(user="root"), UNIT_ROOT_PASSWORD, id="user-root"),
    pytest.param(_url(user="rt-app"), UNIT_ROOT_PASSWORD, id="user-with-dash"),
    pytest.param(_url(user="rt'app"), UNIT_ROOT_PASSWORD, id="user-with-quote"),
    pytest.param(_url(user="r" * 33), UNIT_ROOT_PASSWORD, id="user-too-long"),
    pytest.param(_url(user=None), UNIT_ROOT_PASSWORD, id="no-user"),
    pytest.param(
        _url(password=RUNTIME_PASSWORD[:12] + "@" + RUNTIME_PASSWORD[12:]),
        UNIT_ROOT_PASSWORD,
        id="password-with-at",
    ),
    pytest.param(_url(password=RUNTIME_PASSWORD[:23]), UNIT_ROOT_PASSWORD, id="password-of-23"),
    pytest.param(_url(password=None), UNIT_ROOT_PASSWORD, id="no-password"),
    pytest.param(_url(database="billing-x"), UNIT_ROOT_PASSWORD, id="database-with-dash"),
    pytest.param(_url(database=None), UNIT_ROOT_PASSWORD, id="no-database"),
    pytest.param(_url(driver="mysql+mysqldb"), UNIT_ROOT_PASSWORD, id="another-mysql-driver"),
    pytest.param("sqlite+pysqlite:///:memory:", UNIT_ROOT_PASSWORD, id="not-mysql"),
    pytest.param("", UNIT_ROOT_PASSWORD, id="no-url"),
    pytest.param(_url(), "", id="root-password-empty"),
]


class _NoDatabase:
    """An engine factory that must not be called: validation failures never connect."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, settings: Settings) -> Engine:
        self.calls += 1
        raise AssertionError("validation failed, yet an engine was built")


@pytest.mark.parametrize(("database_url", "root_password"), _INVALID_INPUTS)
def test_invalid_input_is_refused_without_a_connection(database_url, root_password) -> None:
    never = _NoDatabase()

    report = runtime_account.ensure_runtime_account(
        Settings(database_url=database_url), root_password, engine_factory=never
    )

    assert report.status is Status.INVALID
    assert never.calls == 0
    assert_no_secrets(" ".join(report.problems), (RUNTIME_PASSWORD, UNIT_ROOT_PASSWORD))


@pytest.mark.parametrize(("database_url", "root_password"), _INVALID_INPUTS)
def test_the_command_exits_2_on_invalid_input_without_a_connection(
    monkeypatch, run_command, caplog, database_url, root_password
) -> None:
    never = _NoDatabase()
    monkeypatch.setattr(runtime_account, "create_database_engine", never)
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(database_url, root_password)

    assert code == 2
    assert never.calls == 0
    assert out == ""
    assert err.strip()
    everything = out + err + caplog.text
    assert_no_secrets(everything, (RUNTIME_PASSWORD, UNIT_ROOT_PASSWORD))
    if database_url:
        assert database_url not in everything


def test_valid_input_goes_on_to_the_database() -> None:
    """The stand-in above is meaningful: with valid input it is called (and here it fails)."""
    never = _NoDatabase()

    with pytest.raises(AssertionError, match="an engine was built"):
        runtime_account.ensure_runtime_account(
            Settings(database_url=_url()), UNIT_ROOT_PASSWORD, engine_factory=never
        )

    assert never.calls == 1


# --- creating the account (MySQL) --------------------------------------------------------


def test_the_command_creates_the_account_with_exactly_the_dml_grants(
    mysql, run_command, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    assert not mysql.account_exists()

    code, out, err = run_command(mysql.runtime_url(), mysql.root_password)

    assert (code, err) == (0, "")
    assert out == f"db runtime account {mysql.user}@% ok on {mysql.database}\n"
    assert mysql.grants() == expected_grants(mysql.database)
    assert mysql.can_log_in(RUNTIME_PASSWORD)
    assert_no_secrets(out + err + caplog.text, mysql.secrets())


def test_running_it_twice_changes_nothing(mysql, run_command) -> None:
    first = run_command(mysql.runtime_url(), mysql.root_password)
    grants = mysql.grants()
    second = run_command(mysql.runtime_url(), mysql.root_password)

    assert first[0] == second[0] == 0
    assert first == second
    assert mysql.grants() == grants == expected_grants(mysql.database)
    assert mysql.can_log_in(RUNTIME_PASSWORD)


def test_the_service_reports_the_account_and_database(mysql) -> None:
    report = runtime_account.ensure_runtime_account(mysql.settings(), mysql.root_password)

    assert report.status is Status.OK
    assert (report.user, report.database) == (mysql.user, mysql.database)
    assert (report.problems, dict(report.extra), dict(report.missing)) == ((), {}, {})


# --- grants that are not exactly the four (MySQL) -----------------------------------------


def test_an_extra_privilege_fails_and_is_listed(mysql, run_command, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    assert run_command(mysql.runtime_url(), mysql.root_password)[0] == 0
    mysql.as_root(f"GRANT DROP ON `{mysql.database}`.* TO {mysql.account}")

    code, out, err = run_command(mysql.runtime_url(), mysql.root_password)

    assert (code, out) == (1, "")
    assert f"extra on {mysql.database}.*: DROP" in err
    assert "missing" not in err
    assert_no_secrets(out + err + caplog.text, mysql.secrets())
    # Nothing was revoked: the account is left as it was.
    assert mysql.grants()[f"{mysql.database}.*"] == frozenset({*RUNTIME_PRIVILEGES, "DROP"})


def test_an_extra_scope_fails_and_is_listed(mysql, run_command, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    assert run_command(mysql.runtime_url(), mysql.root_password)[0] == 0
    mysql.as_root(f"GRANT SELECT ON `mysql`.* TO {mysql.account}")

    code, out, err = run_command(mysql.runtime_url(), mysql.root_password)

    assert (code, out) == (1, "")
    assert "extra on mysql.*: SELECT" in err
    assert_no_secrets(out + err + caplog.text, mysql.secrets())
    report = runtime_account.ensure_runtime_account(mysql.settings(), mysql.root_password)
    assert report.status is Status.GRANTS_MISMATCH
    assert dict(report.extra) == {"mysql.*": frozenset({"SELECT"})}
    assert dict(report.missing) == {}


def test_an_account_with_all_privileges_fails(mysql, run_command, caplog) -> None:
    """Misconfigured as the migration account (ALL on the database)."""
    caplog.set_level(logging.DEBUG)
    mysql.as_root(f"CREATE USER {mysql.account} IDENTIFIED BY :password", password=RUNTIME_PASSWORD)
    mysql.as_root(f"GRANT ALL PRIVILEGES ON `{mysql.database}`.* TO {mysql.account}")

    code, out, err = run_command(mysql.runtime_url(), mysql.root_password)

    assert (code, out) == (1, "")
    assert "ALL PRIVILEGES" in err
    assert_no_secrets(out + err + caplog.text, mysql.secrets())
    report = runtime_account.ensure_runtime_account(mysql.settings(), mysql.root_password)
    assert report.status is Status.GRANTS_MISMATCH
    assert "ALL PRIVILEGES" in report.extra[f"{mysql.database}.*"]


def test_another_password_fails_and_the_account_keeps_its_own(mysql, run_command, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    mysql.as_root(
        f"CREATE USER {mysql.account} IDENTIFIED BY :password", password=OTHER_RUNTIME_PASSWORD
    )

    code, out, err = run_command(mysql.runtime_url(RUNTIME_PASSWORD), mysql.root_password)

    assert (code, out) == (1, "")
    assert f"cannot log in as {mysql.user}@%" in err
    assert_no_secrets(out + err + caplog.text, mysql.secrets())
    # No ALTER USER: the old password still logs in, the new one does not.
    assert mysql.can_log_in(OTHER_RUNTIME_PASSWORD)
    assert not mysql.can_log_in(RUNTIME_PASSWORD)
    report = runtime_account.ensure_runtime_account(mysql.settings(), mysql.root_password)
    assert report.status is Status.LOGIN_FAILED


def test_a_wrong_superuser_password_fails_without_leaking(mysql, run_command, caplog) -> None:
    caplog.set_level(logging.DEBUG)

    code, out, err = run_command(mysql.runtime_url(), WRONG_ROOT_PASSWORD)

    assert (code, out) == (1, "")
    assert f"MySQL error {_ER_ACCESS_DENIED}" in err
    assert_no_secrets(out + err + caplog.text, (*mysql.secrets(), WRONG_ROOT_PASSWORD))
    assert not mysql.account_exists()


# --- what the runtime account can and cannot do (MySQL) -----------------------------------

_PROBE_TABLE = "rt_probe"
_PROBE_TRIGGER = "trg_rt_probe"

_DDL = [
    pytest.param("TRUNCATE TABLE wallet_transactions", id="truncate-ledger"),
    pytest.param("DROP TABLE wallet_transactions", id="drop-table"),
    pytest.param("ALTER TABLE wallet_transactions ADD COLUMN rt_probe INT NULL", id="alter-table"),
    pytest.param(f"CREATE TABLE {_PROBE_TABLE} (id INT PRIMARY KEY)", id="create-table"),
    pytest.param(
        f"CREATE TRIGGER {_PROBE_TRIGGER} BEFORE INSERT ON wallets FOR EACH ROW "
        "SET NEW.updated_at = NEW.updated_at",
        id="create-trigger",
    ),
    pytest.param("DROP TRIGGER trg_wallet_transactions_before_update", id="drop-ledger-trigger"),
    pytest.param("CREATE DATABASE `{probe_database}`", id="create-database"),
]


def _schema_state(mysql: Mysql, probe_database: str) -> dict[str, object]:
    inspector = inspect(mysql.root)
    with mysql.root.connect() as connection:
        triggers = connection.execute(
            text(
                "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS"
                " WHERE TRIGGER_SCHEMA = DATABASE()"
            )
        ).scalars()
        databases = connection.execute(
            text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :name"),
            {"name": probe_database},
        )
        return {
            "tables": sorted(inspector.get_table_names()),
            "ledger columns": [
                column["name"] for column in inspector.get_columns("wallet_transactions")
            ],
            "triggers": sorted(triggers),
            "probe databases": databases.scalar_one(),
            "ledger rows": connection.execute(
                select(func.count()).select_from(WalletTransaction)
            ).scalar_one(),
        }


@pytest.mark.parametrize("statement", _DDL)
def test_the_runtime_account_cannot_run_ddl(mysql, runtime, world, statement) -> None:
    """INV-4, INV-5, INV-12: the ledger, its triggers and its rows survive."""
    probe_database = f"{mysql.database}_rt_probe"
    before = _schema_state(mysql, probe_database)
    assert "wallet_transactions" in before["tables"]
    assert "trg_wallet_transactions_before_update" in before["triggers"]
    assert before["ledger rows"] == 1
    try:
        with runtime.connect() as connection:
            with pytest.raises(DBAPIError) as raised:
                connection.execute(text(statement.format(probe_database=probe_database)))
            connection.rollback()
    finally:
        # Only if the statement wrongly succeeded: put the probes away (root).
        mysql.as_root(f"DROP TRIGGER IF EXISTS {_PROBE_TRIGGER}")
        mysql.as_root(f"DROP TABLE IF EXISTS {_PROBE_TABLE}")
        mysql.as_root(f"DROP DATABASE IF EXISTS `{probe_database}`")

    assert raised.value.orig.args[0] in _PRIVILEGE_ERRORS
    assert _schema_state(mysql, probe_database) == before


def test_the_application_statements_work_under_the_runtime_account(mysql, runtime) -> None:
    factory = create_session_factory(runtime)
    email = f"runtime-{next(_NUMBERS)}{TEST_EMAIL_DOMAIN}"
    mine = select(User).where(User.email == email)

    # INSERT / SELECT / UPDATE.
    with factory() as session:
        session.add(
            User(
                email=email,
                password_hash="not-a-real-hash",
                role=UserRole.ADMIN,
                status=UserStatus.ACTIVE,
                created_at=T0,
                updated_at=T0,
            )
        )
        session.commit()
    with factory() as session:
        session.execute(mine).scalar_one().password_hash = "another-not-a-real-hash"
        session.commit()
    with factory() as session:
        assert session.execute(mine).scalar_one().password_hash == "another-not-a-real-hash"

    # FOR UPDATE SKIP LOCKED: a row locked by another transaction is passed by.
    with factory() as holder:
        holder.execute(mine.with_for_update()).scalar_one()
        with factory() as skipper:
            skipped = skipper.execute(mine.with_for_update(skip_locked=True)).scalars().all()
            skipper.rollback()
        holder.rollback()
    assert skipped == []
    with factory() as session:
        assert len(session.execute(mine.with_for_update(skip_locked=True)).scalars().all()) == 1
        session.rollback()

    # DELETE.
    with factory() as session:
        session.execute(delete(User).where(User.email == email))
        session.commit()
    with factory() as session:
        assert session.execute(mine).scalar_one_or_none() is None

    # Named locks and the session-level lock wait.
    lock_name = f"{mysql.database}:db-runtime-account-test"
    with runtime.connect() as connection:
        assert (
            connection.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": lock_name}).scalar() == 1
        )
        assert (
            connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name}).scalar()
            == 1
        )
        connection.execute(text("SET SESSION innodb_lock_wait_timeout = 5"))
        waited = connection.execute(text("SELECT @@SESSION.innodb_lock_wait_timeout")).scalar()
        connection.rollback()
    assert waited == 5

    # A READ COMMITTED transaction (as password_reset.py starts one).
    with factory() as session:
        session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        level = session.execute(text("SELECT @@transaction_isolation")).scalar()
        session.execute(select(func.count()).select_from(User)).scalar_one()
        session.commit()
    assert level == "READ-COMMITTED"


def test_the_ledger_triggers_work_under_the_runtime_account(runtime, world) -> None:
    balance, version = world.wallet()
    amount = Decimal("12.5")

    ledger_id = world.fund(amount, factory=create_session_factory(runtime))

    # The AFTER INSERT trigger (DEFINER: the account that migrated) moved the wallet.
    assert world.wallet() == (balance + amount, version + 1)
    with runtime.connect() as connection:
        with pytest.raises(DBAPIError) as raised:
            connection.execute(
                update(WalletTransaction)
                .where(WalletTransaction.id == ledger_id)
                .values(description="Edited by the runtime account")
            )
        connection.execute(text("GET DIAGNOSTICS CONDITION 1 @rt_sqlstate = RETURNED_SQLSTATE"))
        sqlstate = connection.execute(text("SELECT @rt_sqlstate")).scalar()
        connection.rollback()
    assert raised.value.orig.args[0] == _ER_SIGNAL_EXCEPTION
    assert sqlstate == "45000"
    assert world.wallet() == (balance + amount, version + 1)


def test_a_billing_sweep_under_the_runtime_account_matches_root(mysql, runtime, world) -> None:
    """端到端代表路径: one event billed under root, one under the runtime account."""
    world.publish_markup_usd()
    world.clock.now = NOW
    by_root = world.event()
    assert world.bill(world.factory, NOW).outcomes == {Outcome.PROCESSED: 1}
    by_runtime = world.event()

    result = world.bill(create_session_factory(runtime), NOW)

    assert result.outcomes == {Outcome.PROCESSED: 1}
    root_row, runtime_row = world.row(by_root), world.row(by_runtime)
    assert root_row.status is runtime_row.status is UsageEventStatus.PROCESSED
    assert runtime_row.billable_cost == root_row.billable_cost == MARKUP_BILLABLE
    for row in (root_row, runtime_row):
        [line] = world.usage_rows(row.event_id)
        assert row.wallet_transaction_id == line.id
        assert line.amount == -row.billable_cost
    assert world.wallet()[0] == OPENING - 2 * MARKUP_BILLABLE
    with world.factory() as session:
        assert wallet_repository.verify_wallet(session, world.tenant_id) == []
