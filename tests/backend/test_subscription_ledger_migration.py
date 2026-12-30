"""0046_subscription_ledger（设计闸门 #952 v9 §2.1「wallet_transactions」「notifications」、§2.6；
AIH-TASK-304）.

Without a database: the chain and the head; the migration's frozen literals are what the models
declare, and its "before" is what 0006 and 0028 built; the `--sql` upgrade is two statements and the
offline downgrade refuses.

On SQLite and MySQL: every ledger type is taken with its own sign and source and refused with any
other; every notification type is taken with a project or without one, never both, and never with a
project of another customer.

Only on a real MySQL (`BILLING_TEST_DATABASE_URL`; a skip is not a pass, CI never skips): rows from
before 0046 stay as they were; the migrated tables are the ones the models would build; down and up
again; a run cut after each statement; a table changed by hand is refused before any DDL; a
downgrade once a new type was written is refused.
"""

from __future__ import annotations

import io
import os
import re
from collections.abc import Iterator
from decimal import Decimal
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from alembic import command

# 与 alembic/env.py 同一组模块：让 Base.metadata 装上全部的表，`create_all` 才建得出外键。
from app.ai_api import models as _ai_client_key_models  # noqa: F401
from app.ai_api import outbox as _ai_outbox_models  # noqa: F401
from app.models.base import Base
from app.models.notifications import (
    PROJECT_NOTIFICATION_TYPES,
    Notification,
    NotificationType,
)
from app.models.usage import UsageEvent as _UsageEvent  # noqa: F401
from app.models.wallet import (
    CREDIT_TYPES,
    DEBIT_TYPES,
    REFERENCE_TYPE_FOR,
    ReferenceType,
    TransactionType,
    WalletTransaction,
)

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")
needs_mysql = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="BILLING_TEST_DATABASE_URL is not set; migration tests need a real MySQL",
)

_REVISION = "0046_subscription_ledger"
_DOWN_REVISION = "0045_usage_allowance"
_LEDGER = "wallet_transactions"
_NOTIFICATIONS = "notifications"
_SIGN = "ck_wallet_transactions_sign"
_REFERENCE = "ck_wallet_transactions_reference_type"
_TYPE = "ck_notifications_type"
_PROJECT = "ck_notifications_project"
_INDEX = "ix_notifications_project"
_FOREIGN_KEY = "fk_notifications_project"
_NOW = "2026-12-30 08:00:00"

_OLD_TYPES = ("LOW_BALANCE", "SUSPENDED", "REACTIVATED")


def _scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config("alembic.ini"))


def _migration(revision: str = _REVISION) -> ModuleType:
    return _scripts().get_revision(revision).module


def _squashed(statement: str) -> str:
    return " ".join(statement.split())


def _ddl(statements: list[str]) -> list[str]:
    words = {"CREATE", "DROP", "ALTER", "RENAME", "TRUNCATE"}
    return [_squashed(s) for s in statements if s.split()[0].upper() in words]


# --- no database ---------------------------------------------------------------------------


def test_0046_follows_0045_and_is_the_head() -> None:
    migration = _migration()

    assert (migration.revision, migration.down_revision) == (_REVISION, _DOWN_REVISION)
    # `alembic_version.version_num` is VARCHAR(32).
    assert len(migration.revision) <= 32
    assert _scripts().get_current_head() == _REVISION


def test_0046_declares_what_the_models_declare() -> None:
    migration = _migration()
    checks = {
        str(c.name): _squashed(str(c.sqltext))
        for table in (WalletTransaction.__table__, Notification.__table__)
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint)
    }

    assert checks[_SIGN] == migration._NEW_SIGN
    assert checks[_REFERENCE] == migration._NEW_REFERENCE
    assert checks[_TYPE] == migration._NEW_TYPE
    assert checks[_PROJECT] == migration._NEW_PROJECT

    table = Notification.__table__
    column = table.c.project_id
    assert (column.nullable, column.server_default) == (True, None)
    assert isinstance(column.type, sa.BigInteger)
    [index] = [i for i in table.indexes if i.name == _INDEX]
    shape = (tuple(c.name for c in index.columns), bool(index.unique))
    assert (None, shape) == migration._NOTIFICATIONS[f"index {_INDEX}"]
    [key] = [k for k in table.foreign_key_constraints if k.name == _FOREIGN_KEY]
    shape = (
        tuple(key.column_keys),
        key.referred_table.name,
        tuple(e.column.name for e in key.elements),
        key.ondelete,
    )
    assert (None, shape) == migration._NOTIFICATIONS[f"foreign key {_FOREIGN_KEY}"]


def test_0046_starts_from_what_0006_and_0028_built() -> None:
    migration = _migration()
    ledger = _migration("0006_wallets_ledger")._CHECKS
    notifications = _migration("0028_notifications")._CHECKS
    canonical = migration._canonical

    assert canonical(migration._OLD_SIGN) == canonical(ledger[_SIGN][1])
    assert canonical(migration._OLD_REFERENCE) == canonical(ledger[_REFERENCE][1])
    assert canonical(migration._OLD_TYPE) == canonical(notifications[_TYPE])


def test_the_new_types_are_the_ones_of_the_design() -> None:
    """设计 §2.6 的表：八种新类型，两个 `_PARTIAL` 没有单一项目。"""
    assert [kind.value for kind in NotificationType] == [
        *_OLD_TYPES,
        "ALLOWANCE_WARNING",
        "ALLOWANCE_EXHAUSTED",
        "ALLOWANCE_RESTORED",
        "SUBSCRIPTION_PAYMENT_DUE",
        "SUBSCRIPTION_PAST_DUE",
        "SUBSCRIPTION_ENDED",
        "SUSPENDED_PARTIAL",
        "REACTIVATED_PARTIAL",
    ]
    without = {*_OLD_TYPES, "SUSPENDED_PARTIAL", "REACTIVATED_PARTIAL"}
    assert set(PROJECT_NOTIFICATION_TYPES) == set(NotificationType) - without


def test_0046_offline_upgrade_is_two_statements_and_the_downgrade_refuses(monkeypatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", "mysql+pymysql://user@127.0.0.1/offline")
    get_settings.cache_clear()
    upgraded, downgraded = io.StringIO(), io.StringIO()
    try:
        command.upgrade(
            Config("alembic.ini", output_buffer=upgraded),
            f"{_DOWN_REVISION}:{_REVISION}",
            sql=True,
        )
        with pytest.raises(RuntimeError, match="offline"):
            command.downgrade(
                Config("alembic.ini", output_buffer=downgraded),
                f"{_REVISION}:{_DOWN_REVISION}",
                sql=True,
            )
    finally:
        get_settings.cache_clear()

    migration = _migration()
    sent = _squashed(upgraded.getvalue())
    assert re.findall(r"^(?:ALTER|CREATE|DROP) .*", upgraded.getvalue(), re.M) == [
        f"ALTER TABLE {_LEDGER}",
        f"ALTER TABLE {_NOTIFICATIONS}",
    ]
    assert _squashed(migration._LEDGER_UPGRADE) in sent
    assert _squashed(migration._NOTIFICATIONS_UPGRADE) in sent
    assert "ALTER" not in downgraded.getvalue()


# --- rows: both databases ------------------------------------------------------------------

# tenant -> its project.
_PROJECTS = {1: 11, 2: 21}
_ADMIN = 1


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _insert(connection: Connection, table: str, values: dict[str, object]) -> None:
    """Untyped, so that illegal values reach the database instead of the ORM's own checks."""
    target = sa.table(table, *(sa.column(name) for name in values))
    connection.execute(target.insert().values(**values))


def _parents(connection: Connection) -> None:
    """Two customers, each with a project and an empty wallet."""
    for tenant_id, project_id in _PROJECTS.items():
        stamps = {"created_at": _NOW, "updated_at": _NOW}
        _insert(
            connection,
            "tenants",
            {
                "id": tenant_id,
                "public_id": _uuid(tenant_id),
                "company_name": "fictional company",
                "email": "billing@example.com",
                "billing_status": "ACTIVE",
                "status_version": 0,
                **stamps,
            },
        )
        _insert(
            connection,
            "projects",
            {
                "id": project_id,
                "public_id": _uuid(project_id),
                "tenant_id": tenant_id,
                "name": "fictional project",
                **stamps,
            },
        )
        _insert(
            connection,
            "wallets",
            {
                "id": tenant_id,
                "tenant_id": tenant_id,
                "currency": "MYR",
                "balance": "0",
                "version": 0,
                **stamps,
            },
        )


def _ledger_row(kind: str, amount: str, source: str) -> dict[str, object]:
    """The first row of the first wallet; `created_by` only where it is needed (no such user)."""
    return {
        "public_id": _uuid(1),
        "wallet_id": 1,
        "tenant_id": 1,
        "wallet_sequence": 1,
        "transaction_type": kind,
        "amount": amount,
        "balance_before": "0",
        "balance_after": amount,
        "reference_type": source,
        "reference_id": "source-one",
        "description": "fictional reason",
        "created_by": _ADMIN if source == "ADMIN_ADJUSTMENT" else None,
        "created_at": _NOW,
    }


def _notification(kind: str, project_id: int | None, n: int = 1) -> dict[str, object]:
    return {
        "public_id": _uuid(n),
        "tenant_id": 1,
        "notification_type": kind,
        "source_outbox_id": n,
        "balance": "12.5",
        "threshold": "50" if kind == "LOW_BALANCE" else None,
        "occurred_at": _NOW,
        "created_at": _NOW,
        "project_id": project_id,
    }


@pytest.fixture
def alembic_config(monkeypatch) -> Iterator[Config]:
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    yield Config("alembic.ini")
    get_settings.cache_clear()


@pytest.fixture
def mysql_rows(alembic_config: Config) -> Iterator[Connection]:
    """At head, inside one transaction that is rolled back."""
    command.upgrade(alembic_config, "head")
    engine = sa.create_engine(TEST_DATABASE_URL)
    _execute(engine, *_EMPTY)
    try:
        with engine.connect() as connection:
            _parents(connection)
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


@pytest.fixture
def sqlite_rows() -> Iterator[Connection]:
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with engine.connect() as connection:
            # Off by default, and ignored inside a transaction.
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            connection.commit()
            _parents(connection)
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("mysql", marks=needs_mysql)])
def rows(request) -> Connection:
    """Two customers with a project and an empty wallet each, foreign keys enforced."""
    return request.getfixturevalue(f"{request.param}_rows")


@pytest.fixture
def ledger(rows: Connection) -> Connection:
    """`rows`, with the user that adjustments name."""
    _insert(
        rows,
        "users",
        {
            "id": _ADMIN,
            "email": "admin@example.com",
            "password_hash": "not-a-hash",
            "role": "ADMIN",
            "status": "ACTIVE",
            "failed_login_count": 0,
            "lockout_level": 0,
            "created_at": _NOW,
            "updated_at": _NOW,
        },
    )
    return rows


def _refused(connection: Connection, name: str, table: str, values: dict[str, object]) -> None:
    with pytest.raises(DBAPIError) as raised:
        with connection.begin_nested():
            _insert(connection, table, values)
    # SQLite does not name a violated foreign key.
    if connection.dialect.name == "mysql" or name.startswith("ck_"):
        assert name in str(raised.value.orig)


def _signs(kind: TransactionType) -> set[str]:
    if kind in CREDIT_TYPES:
        return {"5"}
    return {"-5"} if kind in DEBIT_TYPES else {"5", "-5"}


@pytest.mark.parametrize("kind", list(TransactionType), ids=str)
def test_a_ledger_row_has_the_sign_and_the_source_of_its_type(
    ledger: Connection, kind: TransactionType
) -> None:
    source = REFERENCE_TYPE_FOR[kind]
    for amount in {"5", "-5", "0"} - _signs(kind):
        _refused(ledger, _SIGN, _LEDGER, _ledger_row(kind.value, amount, source.value))
    good = sorted(_signs(kind))[0]
    for other in set(ReferenceType) - {source}:
        _refused(ledger, _REFERENCE, _LEDGER, _ledger_row(kind.value, good, other.value))

    _insert(ledger, _LEDGER, _ledger_row(kind.value, good, source.value))

    found = ledger.execute(sa.text(f"SELECT transaction_type FROM {_LEDGER}")).scalar_one()
    assert found == kind.value


@pytest.mark.parametrize("kind", list(NotificationType), ids=str)
def test_a_notification_has_a_project_exactly_when_its_type_needs_one(
    rows: Connection, kind: NotificationType
) -> None:
    good, bad = (11, None) if kind in PROJECT_NOTIFICATION_TYPES else (None, 11)
    _refused(rows, _PROJECT, _NOTIFICATIONS, _notification(kind.value, bad))

    _insert(rows, _NOTIFICATIONS, _notification(kind.value, good))

    found = rows.execute(sa.text(f"SELECT project_id FROM {_NOTIFICATIONS}")).scalar_one()
    assert found == good


def test_an_unknown_notification_type_is_refused(rows: Connection) -> None:
    _refused(rows, _TYPE, _NOTIFICATIONS, _notification("UNKNOWN", None))


@pytest.mark.parametrize("project_id", [21, 999], ids=["other customer", "unknown"])
def test_a_notification_cannot_name_a_project_that_is_not_its_customers(
    rows: Connection, project_id: int
) -> None:
    """INV-8."""
    kind = NotificationType.ALLOWANCE_EXHAUSTED.value
    _refused(rows, _FOREIGN_KEY, _NOTIFICATIONS, _notification(kind, project_id))
    _insert(rows, _NOTIFICATIONS, _notification(kind, 11))


@pytest.mark.parametrize("kind", sorted(set(NotificationType) - {NotificationType.LOW_BALANCE}))
def test_only_low_balance_has_a_threshold(rows: Connection, kind: NotificationType) -> None:
    """The threshold check of 0028 is unchanged and covers the new types."""
    project_id = 11 if kind in PROJECT_NOTIFICATION_TYPES else None
    row = _notification(kind.value, project_id) | {"threshold": "50"}
    _refused(rows, "ck_notifications_threshold", _NOTIFICATIONS, row)


# --- the migration itself: MySQL -----------------------------------------------------------

# TRUNCATE: the ledger's triggers refuse DELETE. Elsewhere only the rows of this file.
_EMPTY = (
    f"DELETE FROM {_NOTIFICATIONS}",
    f"TRUNCATE TABLE {_LEDGER}",
    "DELETE FROM wallets WHERE tenant_id IN (1, 2)",
    "DELETE FROM projects WHERE id IN (11, 21)",
    "DELETE FROM tenants WHERE id IN (1, 2)",
    f"DELETE FROM users WHERE id = {_ADMIN}",
)


def _execute(engine: Engine, *statements: str) -> None:
    """On one connection, foreign key checks off."""
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        for statement in statements:
            connection.exec_driver_sql(statement)
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


def _set_version(engine: Engine, version: str) -> None:
    _execute(engine, f"UPDATE alembic_version SET version_num = '{version}'")


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar())


def _shown(engine: Engine) -> dict[str, list[str]]:
    """Both tables, one line per column, key or constraint, in no particular order."""
    shown = {}
    with engine.connect() as connection:
        for table in (_LEDGER, _NOTIFICATIONS):
            text = connection.exec_driver_sql(f"SHOW CREATE TABLE `{table}`").one()[1]
            text = re.sub(r" AUTO_INCREMENT=\d+", "", text)
            shown[table] = sorted(line.strip().rstrip(",") for line in text.splitlines())
    return shown


def _triggers(engine: Engine) -> list[tuple[object, ...]]:
    query = (
        "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_TIMING, EVENT_MANIPULATION,"
        " ACTION_STATEMENT FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()"
        " ORDER BY TRIGGER_NAME"
    )
    with engine.connect() as connection:
        return [tuple(row) for row in connection.exec_driver_sql(query)]


def _contents(engine: Engine, table: str) -> list[dict[str, object]]:
    with engine.connect() as connection:
        found = connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").mappings()
        return [dict(row) for row in found]


def _rebuild(engine: Engine) -> None:
    """Empty the database and build it again, whatever a test left of the two tables."""
    with engine.connect() as connection:
        tables = sa.inspect(connection).get_table_names()
    _execute(engine, *(f"DROP TABLE `{table}`" for table in tables))
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture
def engine(alembic_config: Config) -> Iterator[Engine]:
    """At 0046 with none of the rows; afterwards at head again, whatever the test did."""
    engine = sa.create_engine(TEST_DATABASE_URL)
    command.upgrade(alembic_config, "head")
    _execute(engine, *_EMPTY)
    command.downgrade(alembic_config, _REVISION)
    built = _shown(engine)
    try:
        yield engine
    finally:
        _execute(engine, *_EMPTY)
        if _version(engine) == _DOWN_REVISION:
            try:
                command.upgrade(alembic_config, _REVISION)
            except RuntimeError:
                pass  # A table the test changed by hand: rebuilt below.
        if _version(engine) == _REVISION and _shown(engine) == built:
            command.upgrade(alembic_config, "head")
        else:
            _rebuild(engine)
        engine.dispose()


@pytest.fixture
def statements() -> Iterator[list[str]]:
    """Every statement any engine (Alembic's own included) sends."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _many) -> None:
        seen.append(statement)

    sa.event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        sa.event.remove(Engine, "before_cursor_execute", record)


@needs_mysql
def test_0046_builds_what_the_models_declare(engine: Engine) -> None:
    """The lines of what 0046 touches, next to those `create_all` builds elsewhere."""
    touched = (_SIGN, _REFERENCE, _TYPE, "project_id")

    def ours(built: Engine) -> list[str]:
        lines = [line for table in _shown(built).values() for line in table]
        return [line for line in lines if any(name in line for name in touched)]

    database = f"{engine.url.database}_model"
    _execute(engine, f"DROP DATABASE IF EXISTS `{database}`", f"CREATE DATABASE `{database}`")
    from_model = sa.create_engine(engine.url.set(database=database))
    try:
        Base.metadata.create_all(from_model)
        assert ours(engine) == ours(from_model)
        # Three checks, and the column with its index, its foreign key and its check.
        assert len(ours(engine)) == 7
    finally:
        from_model.dispose()
        _execute(engine, f"DROP DATABASE `{database}`")


@needs_mysql
def test_0046_down_and_up_again(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    migration = _migration()
    built, triggers = _shown(engine), _triggers(engine)
    statements.clear()

    command.downgrade(alembic_config, _DOWN_REVISION)
    assert _ddl(statements) == [
        _squashed(migration._NOTIFICATIONS_DOWNGRADE),
        _squashed(migration._LEDGER_DOWNGRADE),
    ]
    left = _shown(engine)
    text = " ".join(line for table in left.values() for line in table)
    assert "SUBSCRIPTION" not in text and "project_id" not in text and "PARTIAL" not in text
    assert _triggers(engine) == triggers
    statements.clear()

    command.upgrade(alembic_config, _REVISION)
    assert _ddl(statements) == [
        _squashed(migration._LEDGER_UPGRADE),
        _squashed(migration._NOTIFICATIONS_UPGRADE),
    ]
    assert _shown(engine) == built
    assert _triggers(engine) == triggers


@needs_mysql
def test_0046_leaves_rows_from_before_as_they_were(alembic_config: Config, engine: Engine) -> None:
    command.downgrade(alembic_config, _DOWN_REVISION)
    with engine.begin() as connection:
        _parents(connection)
        _insert(connection, _LEDGER, _ledger_row("AI_USAGE", "-5", "USAGE_EVENT"))
        for n, kind in enumerate(_OLD_TYPES, start=1):
            row = _notification(kind, None, n)
            del row["project_id"]
            _insert(connection, _NOTIFICATIONS, row)
    ledger, wallets = _contents(engine, _LEDGER), _contents(engine, "wallets")
    notifications = _contents(engine, _NOTIFICATIONS)
    assert (len(ledger), len(notifications)) == (1, 3)

    command.upgrade(alembic_config, _REVISION)
    assert _contents(engine, _LEDGER) == ledger
    assert _contents(engine, "wallets") == wallets
    assert _contents(engine, _NOTIFICATIONS) == [
        {**row, "project_id": None} for row in notifications
    ]

    # Rows of the old types do not stand in the way of a downgrade.
    command.downgrade(alembic_config, _DOWN_REVISION)
    assert _contents(engine, _LEDGER) == ledger
    assert _contents(engine, _NOTIFICATIONS) == notifications


@needs_mysql
@pytest.mark.parametrize("done", [1, 2], ids=["after the ledger", "after both"])
def test_0046_after_an_interrupted_upgrade_does_what_is_left(
    alembic_config: Config, engine: Engine, statements: list[str], done: int
) -> None:
    migration = _migration()
    built = _shown(engine)
    upgrades = [migration._LEDGER_UPGRADE, migration._NOTIFICATIONS_UPGRADE]
    command.downgrade(alembic_config, _DOWN_REVISION)
    _execute(engine, *upgrades[:done])
    statements.clear()

    command.upgrade(alembic_config, _REVISION)

    assert _ddl(statements) == [_squashed(s) for s in upgrades[done:]]
    assert _shown(engine) == built
    assert _version(engine) == _REVISION


@needs_mysql
@pytest.mark.parametrize("done", [1, 2], ids=["after the notifications", "after both"])
def test_0046_after_an_interrupted_downgrade_does_what_is_left(
    alembic_config: Config, engine: Engine, statements: list[str], done: int
) -> None:
    migration = _migration()
    downgrades = [migration._NOTIFICATIONS_DOWNGRADE, migration._LEDGER_DOWNGRADE]
    _execute(engine, *downgrades[:done])
    statements.clear()

    command.downgrade(alembic_config, _DOWN_REVISION)

    assert _ddl(statements) == [_squashed(s) for s in downgrades[done:]]
    assert _version(engine) == _DOWN_REVISION


# What a person did to the finished tables -> what the refusal says about it.
_HAND_MADE: dict[str, tuple[tuple[str, ...], str]] = {
    "a looser sign check": (
        (f"ALTER TABLE {_LEDGER} DROP CHECK {_SIGN}, ADD CONSTRAINT {_SIGN} CHECK (amount <> 0)",),
        f"check {_SIGN} (different)",
    ),
    "no source check": (
        (f"ALTER TABLE {_LEDGER} DROP CHECK {_REFERENCE}",),
        f"check {_REFERENCE} (missing)",
    ),
    "a source check that is not enforced": (
        (f"ALTER TABLE {_LEDGER} ALTER CHECK {_REFERENCE} NOT ENFORCED",),
        f"check {_REFERENCE} (missing)",
    ),
    "a smaller type": (
        (
            f"ALTER TABLE {_NOTIFICATIONS} DROP FOREIGN KEY {_FOREIGN_KEY},"
            " MODIFY project_id INT NULL",
        ),
        "column project_id (different)",
    ),
    "a unique index": (
        (
            f"ALTER TABLE {_NOTIFICATIONS} DROP INDEX {_INDEX},"
            f" ADD UNIQUE INDEX {_INDEX} (project_id, tenant_id)",
        ),
        f"index {_INDEX} (different)",
    ),
    "a cascading foreign key": (
        (
            f"ALTER TABLE {_NOTIFICATIONS} DROP FOREIGN KEY {_FOREIGN_KEY}",
            f"ALTER TABLE {_NOTIFICATIONS} ADD CONSTRAINT {_FOREIGN_KEY}"
            " FOREIGN KEY (project_id, tenant_id) REFERENCES projects (id, tenant_id)"
            " ON DELETE CASCADE",
        ),
        f"foreign key {_FOREIGN_KEY} (different)",
    ),
    # Absent is also how it was before: the table is half one and half the other.
    "no foreign key": (
        (f"ALTER TABLE {_NOTIFICATIONS} DROP FOREIGN KEY {_FOREIGN_KEY}",),
        f"foreign key {_FOREIGN_KEY} (as before)",
    ),
    "no project check": (
        (f"ALTER TABLE {_NOTIFICATIONS} DROP CHECK {_PROJECT}",),
        f"check {_PROJECT} (as before)",
    ),
}


@needs_mysql
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("case", list(_HAND_MADE))
def test_0046_refuses_a_table_changed_by_hand_before_any_ddl(
    alembic_config: Config, engine: Engine, statements: list[str], case: str, direction: str
) -> None:
    changes, named = _HAND_MADE[case]
    _execute(engine, *changes)
    start, run, target = {
        "upgrade": (_DOWN_REVISION, command.upgrade, _REVISION),
        "downgrade": (_REVISION, command.downgrade, _DOWN_REVISION),
    }[direction]
    _set_version(engine, start)
    before = _shown(engine)
    statements.clear()

    with pytest.raises(RuntimeError) as raised:
        run(alembic_config, target)

    message = str(raised.value)
    assert named in message and "No DDL was issued" in message
    # Only the table that was changed is named.
    other = _NOTIFICATIONS if _LEDGER in changes[0] else _LEDGER
    assert f"{other}:" not in message
    assert _ddl(statements) == []
    assert _shown(engine) == before
    assert _version(engine) == start


@needs_mysql
@pytest.mark.parametrize("table", [_LEDGER, _NOTIFICATIONS])
def test_0046_downgrade_refuses_once_a_new_type_was_written(
    alembic_config: Config, engine: Engine, statements: list[str], table: str
) -> None:
    with engine.begin() as connection:
        _parents(connection)
        if table == _LEDGER:
            _insert(connection, table, _ledger_row("SUBSCRIPTION_FEE", "-5", "SUBSCRIPTION_PERIOD"))
        else:
            _insert(connection, table, _notification("SUSPENDED_PARTIAL", None))
    before, rows = _shown(engine), _contents(engine, table)
    statements.clear()

    with pytest.raises(RuntimeError, match=f"{table} hold rows of the subscription types"):
        command.downgrade(alembic_config, _DOWN_REVISION)

    assert _ddl(statements) == []
    assert _shown(engine) == before
    assert _contents(engine, table) == rows
    assert _contents(engine, "wallets")[0]["balance"] == Decimal("-5" if table == _LEDGER else "0")
    assert _version(engine) == _REVISION
