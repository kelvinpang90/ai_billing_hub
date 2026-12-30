"""0044_subscriptions（设计闸门 #952 v9 §2.1 前三张表、§4「数据库约束」、§7、§8；AIH-TASK-302）.

Without a database: the chain and the head; the migration's frozen literals and the model declare
the same columns, indexes, foreign keys and checks in the same order; the `--sql` upgrade is three
tables and four triggers, and the offline downgrade refuses.

On SQLite and MySQL: every check, unique key and foreign key refuses the row it is there for, and
the edge rows next to them are taken.

Only on a real MySQL (`BILLING_TEST_DATABASE_URL`; a skip is not a pass, CI never skips): the
triggers; the migrated tables are the ones the model would build; down and up again; a run cut
after each statement is finished by the next one; tables or triggers that differ are refused
before any DDL; a downgrade with rows is refused.
"""

from __future__ import annotations

import io
import os
import re
from collections.abc import Iterator
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from alembic import command
from app.models import subscriptions as models
from app.models.base import Base

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")
needs_mysql = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="BILLING_TEST_DATABASE_URL is not set; migration tests need a real MySQL",
)

_REVISION = "0044_subscriptions"
_DOWN_REVISION = "0043_fx_auto_publish"
_SUBSCRIPTIONS = "project_subscriptions"
_PERIODS = "subscription_periods"
_ALLOWANCE_LOG = "subscription_allowance_changes"
_TABLES = (_SUBSCRIPTIONS, _PERIODS, _ALLOWANCE_LOG)
_MODELS = {
    _SUBSCRIPTIONS: models.ProjectSubscription,
    _PERIODS: models.SubscriptionPeriod,
    _ALLOWANCE_LOG: models.SubscriptionAllowanceChange,
}
_NOW = "2026-12-30 08:00:00"
_LATER = "2027-01-30 08:00:00"


def _scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config("alembic.ini"))


def _migration() -> ModuleType:
    """The module Alembic itself runs, so a test may patch what it asks."""
    return _scripts().get_revision(_REVISION).module


def _ddl() -> list[str]:
    """The seven statements of the upgrade, in order."""
    migration = _migration()
    return [
        migration._CREATE_SUBSCRIPTIONS,
        migration._CREATE_PERIODS,
        migration._CREATE_ALLOWANCE_LOG,
        migration._CREATE_PERIODS_UPDATE,
        migration._CREATE_PERIODS_DELETE,
        migration._CREATE_ALLOWANCE_LOG_UPDATE,
        migration._CREATE_ALLOWANCE_LOG_DELETE,
    ]


def _heads(statements: list[str]) -> list[str]:
    """`CREATE TABLE x`, `CREATE TRIGGER y`, `DROP TABLE z`: the DDL among the statements."""
    return [
        " ".join(s.split()[:3]).rstrip(",")
        for s in statements
        if s.split()[0].upper() in {"CREATE", "DROP", "ALTER", "RENAME", "TRUNCATE"}
    ]


_ALL_HEADS = [
    "CREATE TABLE project_subscriptions",
    "CREATE TABLE subscription_periods",
    "CREATE TABLE subscription_allowance_changes",
    "CREATE TRIGGER trg_subscription_periods_before_update",
    "CREATE TRIGGER trg_subscription_periods_before_delete",
    "CREATE TRIGGER trg_subscription_allowance_changes_before_update",
    "CREATE TRIGGER trg_subscription_allowance_changes_before_delete",
]


# --- no database ---------------------------------------------------------------------------


def test_0044_follows_0043_and_is_the_head() -> None:
    migration = _migration()

    assert (migration.revision, migration.down_revision) == (_REVISION, _DOWN_REVISION)
    # `alembic_version.version_num` is VARCHAR(32).
    assert len(migration.revision) <= 32
    assert _scripts().get_current_head() == _REVISION


def _model_column(column: sa.Column) -> tuple[str, str, str, str]:
    """The model's column the way information_schema.COLUMNS describes it."""
    kind = column.type.compile(dialect=mysql.dialect()).split(" COLLATE")[0].lower()
    kind = kind.replace("numeric", "decimal").replace("integer", "int").replace(", ", ",")
    extra = "auto_increment" if column.primary_key else ""
    if column.computed is not None:
        assert column.computed.persisted is True
        extra = "STORED GENERATED"
    return (
        column.name,
        "tinyint(1)" if kind == "bool" else kind,
        "YES" if column.nullable else "NO",
        extra,
    )


@pytest.mark.parametrize("name", _TABLES)
def test_0044_declares_what_the_model_declares(name: str) -> None:
    """Columns in order; indexes, foreign keys and checks under the same names, in one order."""
    migration = _migration()
    table = _MODELS[name].__table__
    declared = _MODELS[name].__table_args__
    uniques = [a for a in declared if isinstance(a, sa.UniqueConstraint)]
    indexes = [a for a in declared if isinstance(a, sa.Index)]
    keys = [a for a in declared if isinstance(a, sa.ForeignKeyConstraint)]
    checks = [a for a in declared if isinstance(a, sa.CheckConstraint)]

    assert [_model_column(c) for c in table.columns] == migration._COLUMNS[name]
    assert list(migration._INDEXES[name].items()) == [
        ("PRIMARY", (("id",), True)),
        *((str(u.name), (tuple(c.name for c in u.columns), True)) for u in uniques),
        *((str(i.name), (tuple(c.name for c in i.columns), bool(i.unique))) for i in indexes),
    ]
    assert list(migration._FOREIGN_KEYS[name].items()) == [
        (
            str(k.name),
            (
                tuple(k.column_keys),
                k.referred_table.name,
                tuple(e.column.name for e in k.elements),
                k.ondelete,
            ),
        )
        for k in keys
    ]
    assert {rule for *_, rule in migration._FOREIGN_KEYS[name].values()} == {"RESTRICT"}
    assert list(migration._CHECKS[name].items()) == [(str(c.name), str(c.sqltext)) for c in checks]
    # Every foreign key has an index that starts with its columns: MySQL adds no hidden one.
    for columns, *_ in migration._FOREIGN_KEYS[name].values():
        assert any(i[: len(columns)] == columns for i, _ in migration._INDEXES[name].values())


def test_0044_key_collation_open_slot_and_status_are_the_models() -> None:
    migration = _migration()
    columns = models.ProjectSubscription.__table__.c
    key = columns.idempotency_key.type.dialect_impl(mysql.dialect())

    assert (key.length, key.collation) == (128, "utf8mb4_0900_bin")
    assert key.collation == migration._KEY_COLLATION
    assert str(columns.open_slot.computed.sqltext) == migration._OPEN_SLOT
    assert [s.value for s in models.SubscriptionStatus] == ["ACTIVE", "PAST_DUE", "ENDED"]
    assert re.findall(r"'(\w+)'", models.STATUS_CHECK) == [
        s.value for s in models.SubscriptionStatus
    ]


def test_0044_offline_upgrade_is_seven_statements_and_the_downgrade_refuses(monkeypatch) -> None:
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

    created = re.findall(r"^CREATE (?:TABLE|TRIGGER) \w+", upgraded.getvalue(), re.M)
    assert created == _ALL_HEADS
    assert "DROP" not in upgraded.getvalue() + downgraded.getvalue()


# --- rows: both databases ------------------------------------------------------------------

# tenant, project: two projects of one customer, and one of another.
_CHATBOT = (1, 11)
_CRM = (1, 12)
_OTHER = (2, 21)


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _insert(connection: Connection, table: str, values: dict[str, object]) -> None:
    """Untyped, so that illegal values reach the database instead of the ORM's own checks."""
    target = sa.table(table, *(sa.column(name) for name in values))
    connection.execute(target.insert().values(**values))


def _subscription(n: int, scope: tuple[int, int] = _CHATBOT, **changes: object) -> dict:
    tenant_id, project_id = scope
    return {
        "id": n,
        "public_id": _uuid(n),
        "tenant_id": tenant_id,
        "project_id": project_id,
        "status": "ACTIVE",
        "monthly_fee": "300",
        "allowance_amount": "100",
        "anchor_at": _NOW,
        "anchor_index": 0,
        "last_sequence": 1,
        "current_ends_at": _LATER,
        "next_charge_at": _LATER,
        "cancel_at_period_end": 0,
        "idempotency_key": f"key-{n}",
        "request_fingerprint": "0" * 64,
        "allowance_available": 1,
        "created_at": _NOW,
        "updated_at": _NOW,
        **changes,
    }


_ENDED = {"status": "ENDED", "next_charge_at": None, "allowance_available": 0, "ended_at": _NOW}


def _period(n: int, scope: tuple[int, int] = _CHATBOT, **changes: object) -> dict:
    tenant_id, project_id = scope
    return {
        "id": n,
        "public_id": _uuid(n),
        "subscription_id": 1,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "sequence": n,
        "starts_at": _NOW,
        "ends_at": _LATER,
        "usable_from": _NOW,
        "fee": "300",
        "allowance_granted": "100",
        "allowance_used": "20",
        **changes,
    }


def _allowance_change(n: int, scope: tuple[int, int] = _CHATBOT, **changes: object) -> dict:
    tenant_id, project_id = scope
    return {
        "id": n,
        "subscription_id": 1,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "status_version": n,
        "available": 1,
        "created_at": _NOW,
        **changes,
    }


def _parents(connection: Connection) -> None:
    for tenant_id in (1, 2):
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
                "created_at": _NOW,
                "updated_at": _NOW,
            },
        )
    for tenant_id, project_id in (_CHATBOT, _CRM, _OTHER):
        _insert(
            connection,
            "projects",
            {
                "id": project_id,
                "public_id": _uuid(project_id),
                "tenant_id": tenant_id,
                "name": "fictional project",
                "created_at": _NOW,
                "updated_at": _NOW,
            },
        )


def _all_rows(connection: Connection) -> None:
    """One subscription with one period and one change of its allowance."""
    _parents(connection)
    _insert(connection, _SUBSCRIPTIONS, _subscription(1))
    _insert(connection, _PERIODS, _period(1))
    _insert(connection, _ALLOWANCE_LOG, _allowance_change(1))


@pytest.fixture
def alembic_config(monkeypatch) -> Iterator[Config]:
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    yield Config("alembic.ini")
    get_settings.cache_clear()


def _clear_parents(connection: Connection) -> None:
    """Rows another test left behind must not collide with this module's fixed ids. Undone with
    the rest of the transaction."""
    connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
    for table in ("projects", "tenants"):
        connection.exec_driver_sql(f"DELETE FROM {table}")
    connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


@pytest.fixture
def mysql_rows(alembic_config: Config) -> Iterator[Connection]:
    """At head, inside one transaction that is rolled back."""
    command.upgrade(alembic_config, "head")
    engine = sa.create_engine(TEST_DATABASE_URL)
    try:
        with engine.connect() as connection:
            _clear_parents(connection)
            _all_rows(connection)
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


@pytest.fixture
def sqlite_rows() -> Iterator[Connection]:
    engine = sa.create_engine("sqlite+pysqlite:///:memory:")
    sa.event.listen(
        engine, "connect", lambda dbapi, _record: dbapi.execute("PRAGMA foreign_keys = ON")
    )
    tables = [Base.metadata.tables[t] for t in ("tenants", "users", "projects", *_TABLES)]
    Base.metadata.create_all(engine, tables=tables)
    try:
        with engine.connect() as connection:
            _all_rows(connection)
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("mysql", marks=needs_mysql)])
def rows(request) -> Connection:
    """`_all_rows` in place, foreign keys enforced on both databases."""
    return request.getfixturevalue(f"{request.param}_rows")


def _refused(connection: Connection, constraint: str, statement) -> None:
    with pytest.raises(DBAPIError) as raised:
        with connection.begin_nested():
            statement()
    # SQLite names a violated CHECK only; for a unique key it names the columns, for a foreign key
    # nothing.
    if connection.dialect.name == "mysql" or constraint.startswith("ck_"):
        assert constraint in str(raised.value.orig)


_ILLEGAL_ROWS: dict[str, tuple[str, dict[str, object], str]] = {
    "an unknown status": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, status="PAUSED", allowance_available=0),
        "ck_project_subscriptions_status",
    ),
    "a negative fee": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, monthly_fee="-0.00000001"),
        "ck_project_subscriptions_monthly_fee",
    ),
    "an allowance of 0": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, allowance_amount="0"),
        "ck_project_subscriptions_allowance_amount",
    ),
    "an ended subscription still to be charged": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, **{**_ENDED, "next_charge_at": _LATER}),
        "ck_project_subscriptions_ended_not_charged",
    ),
    "past due with an allowance": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, status="PAST_DUE"),
        "ck_project_subscriptions_allowance_available",
    ),
    "ended with an allowance": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, **{**_ENDED, "allowance_available": 1}),
        "ck_project_subscriptions_allowance_available",
    ),
    "the same public_id": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, public_id=_uuid(1)),
        "uq_project_subscriptions_public_id",
    ),
    "the same idempotency key, another customer": (
        _SUBSCRIPTIONS,
        _subscription(2, _OTHER, idempotency_key="key-1"),
        "uq_project_subscriptions_idempotency_key",
    ),
    "a second open subscription of the project": (
        _SUBSCRIPTIONS,
        _subscription(2, status="PAST_DUE", allowance_available=0),
        "ux_project_subscriptions_open_slot",
    ),
    "a project of another customer": (
        _SUBSCRIPTIONS,
        _subscription(2, (2, 12)),
        "fk_project_subscriptions_project",
    ),
    "an unknown creator": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, created_by=999_999_999),
        "fk_project_subscriptions_created_by",
    ),
    "a negative used allowance": (
        _PERIODS,
        _period(2, allowance_used="-0.00000001"),
        "ck_subscription_periods_allowance_used",
    ),
    "more used than granted": (
        _PERIODS,
        _period(2, allowance_used="100.00000001"),
        "ck_subscription_periods_allowance_used",
    ),
    "a period with the same public_id": (
        _PERIODS,
        _period(2, public_id=_uuid(1)),
        "uq_subscription_periods_public_id",
    ),
    "the same sequence charged twice": (
        _PERIODS,
        _period(2, sequence=1),
        "uq_subscription_periods_sequence",
    ),
    "a period under another project of the customer": (
        _PERIODS,
        _period(2, _CRM),
        "fk_subscription_periods_subscription",
    ),
    "a period under another customer": (
        _PERIODS,
        _period(2, _OTHER),
        "fk_subscription_periods_subscription",
    ),
    "a period with only the customer wrong": (
        _PERIODS,
        _period(2, (2, 11)),
        "fk_subscription_periods_subscription",
    ),
    "the same status version twice": (
        _ALLOWANCE_LOG,
        _allowance_change(2, status_version=1),
        "uq_subscription_allowance_changes_version",
    ),
    "a change under another project of the customer": (
        _ALLOWANCE_LOG,
        _allowance_change(2, _CRM),
        "fk_subscription_allowance_changes_subscription",
    ),
    "a change under another customer": (
        _ALLOWANCE_LOG,
        _allowance_change(2, _OTHER),
        "fk_subscription_allowance_changes_subscription",
    ),
}


@pytest.mark.parametrize("case", list(_ILLEGAL_ROWS))
def test_an_illegal_row_is_refused(rows: Connection, case: str) -> None:
    table, values, constraint = _ILLEGAL_ROWS[case]
    _refused(rows, constraint, lambda: _insert(rows, table, values))


_LEGAL_ROWS: dict[str, tuple[str, dict[str, object]]] = {
    "a fee of 0": (_SUBSCRIPTIONS, _subscription(2, _CRM, monthly_fee="0")),
    "the smallest allowance": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, allowance_amount="0.00000001"),
    ),
    "past due without an allowance": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, status="PAST_DUE", allowance_available=0, past_due_at=_NOW),
    ),
    "a key that differs only in letter case": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, idempotency_key="KEY-1"),
    ),
    "a key of 128 characters": (
        _SUBSCRIPTIONS,
        _subscription(2, _CRM, idempotency_key="k" * 128),
    ),
    "an ended subscription next to the open one": (_SUBSCRIPTIONS, _subscription(2, **_ENDED)),
    "an allowance used up": (_PERIODS, _period(2, allowance_used="100", exhausted_at=_NOW)),
    "the next status version": (_ALLOWANCE_LOG, _allowance_change(2, available=0)),
}


@pytest.mark.parametrize("case", list(_LEGAL_ROWS))
def test_an_edge_row_is_taken(rows: Connection, case: str) -> None:
    table, values = _LEGAL_ROWS[case]
    _insert(rows, table, values)
    count = rows.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
    assert count == 2


def _update(connection: Connection, table: str, assignment: str) -> None:
    connection.execute(sa.text(f"UPDATE {table} SET {assignment} WHERE id = 1"))


def test_open_slot_frees_the_project_once_the_subscription_ends(rows: Connection) -> None:
    def slots() -> list[int | None]:
        found = rows.execute(sa.text(f"SELECT open_slot FROM {_SUBSCRIPTIONS} ORDER BY id"))
        return list(found.scalars())

    assert slots() == [11]
    _update(rows, _SUBSCRIPTIONS, "status = 'PAST_DUE', allowance_available = 0")
    assert slots() == [11]
    _update(rows, _SUBSCRIPTIONS, "status = 'ENDED', next_charge_at = NULL")
    assert slots() == [None]
    _insert(rows, _SUBSCRIPTIONS, _subscription(2))
    assert slots() == [None, 11]


@pytest.mark.parametrize(
    "assignment", ["status = 'PAST_DUE'", "status = 'ENDED', next_charge_at = NULL"]
)
def test_leaving_active_with_the_allowance_still_published_is_refused(
    rows: Connection, assignment: str
) -> None:
    """设计 §7「数据库约束」。"""
    _refused(
        rows,
        "ck_project_subscriptions_allowance_available",
        lambda: _update(rows, _SUBSCRIPTIONS, assignment),
    )
    # The other way round: publishing an allowance on a row that is no longer active.
    _update(rows, _SUBSCRIPTIONS, f"{assignment}, allowance_available = 0")
    _refused(
        rows,
        "ck_project_subscriptions_allowance_available",
        lambda: _update(rows, _SUBSCRIPTIONS, "allowance_available = 1"),
    )


@pytest.mark.parametrize(
    ("table", "row_id"), [("projects", _CHATBOT[1]), (_SUBSCRIPTIONS, 1)], ids=["project", "sub"]
)
def test_a_parent_with_records_cannot_be_deleted(rows: Connection, table: str, row_id: int) -> None:
    def delete() -> None:
        rows.execute(sa.text(f"DELETE FROM {table} WHERE id = :id"), {"id": row_id})

    _refused(rows, "fk_", delete)


# --- triggers: MySQL -----------------------------------------------------------------------

_IMMUTABLE_PERIOD = "a paid subscription period is immutable"
_ONLY_ONCE = "warned_at and exhausted_at are written once"
_REFUSED_WRITES: dict[str, tuple[str, str]] = {
    **{
        f"period {column}": (f"UPDATE {_PERIODS} SET {column} = {value}", _IMMUTABLE_PERIOD)
        for column, value in {
            "id": "2",
            "public_id": f"'{_uuid(9)}'",
            "subscription_id": "2",
            "tenant_id": "2",
            "project_id": "12",
            "sequence": "2",
            "starts_at": f"'{_LATER}'",
            "ends_at": f"'{_NOW}'",
            "usable_from": f"'{_LATER}'",
            "fee": "299.99999999",
            "allowance_granted": "100.00000001",
        }.items()
    },
    "period allowance given back": (
        f"UPDATE {_PERIODS} SET allowance_used = 19.99999999",
        "the used allowance of a subscription period never decreases",
    ),
    "period deleted": (f"DELETE FROM {_PERIODS}", "subscription_periods rows cannot be deleted"),
    **{
        f"allowance change {column}": (
            f"UPDATE {_ALLOWANCE_LOG} SET {column} = {column}",
            "subscription_allowance_changes rows are immutable",
        )
        for column in ("available", "status_version", "created_at")
    },
    "allowance change deleted": (
        f"DELETE FROM {_ALLOWANCE_LOG}",
        "subscription_allowance_changes rows are immutable",
    ),
}


def test_every_period_column_is_either_frozen_or_one_of_the_three() -> None:
    frozen = {c.removeprefix("period ") for c in _REFUSED_WRITES if c.startswith("period ")}
    columns = {c.name for c in models.SubscriptionPeriod.__table__.columns}
    assert columns - frozen == {"allowance_used", "warned_at", "exhausted_at"}


@needs_mysql
@pytest.mark.parametrize("case", list(_REFUSED_WRITES))
def test_a_trigger_refuses_the_write(mysql_rows: Connection, case: str) -> None:
    statement, message = _REFUSED_WRITES[case]
    _refused(mysql_rows, message, lambda: mysql_rows.execute(sa.text(statement)))


@needs_mysql
def test_a_period_takes_more_usage_and_each_mark_once(mysql_rows: Connection) -> None:
    _update(mysql_rows, _PERIODS, "allowance_used = 80")
    for column in ("warned_at", "exhausted_at"):
        _update(mysql_rows, _PERIODS, f"allowance_used = 100, {column} = '{_NOW}'")
        # Writing the same value again is no change.
        _update(mysql_rows, _PERIODS, f"allowance_used = 100, {column} = '{_NOW}'")
        for value in (f"'{_LATER}'", "NULL"):
            _refused(
                mysql_rows,
                _ONLY_ONCE,
                lambda c=column, v=value: _update(mysql_rows, _PERIODS, f"{c} = {v}"),
            )


# --- the migration itself: MySQL -----------------------------------------------------------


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


_DROP_OURS = f"DROP TABLE IF EXISTS {', '.join(reversed(_TABLES))}"


@pytest.fixture
def engine(alembic_config: Config) -> Iterator[Engine]:
    """At 0044 with empty tables; afterwards rebuilt and back at head, whatever the test did."""
    engine = sa.create_engine(TEST_DATABASE_URL)
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, _REVISION)
    try:
        yield engine
    finally:
        _execute(engine, _DROP_OURS)
        _set_version(engine, _DOWN_REVISION)
        command.upgrade(alembic_config, "head")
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


def _shown(connection: Connection, table: str) -> str:
    """Without the counter, which even a rolled-back insert moves."""
    shown = connection.exec_driver_sql(f"SHOW CREATE TABLE `{table}`").one()[1]
    return re.sub(r" AUTO_INCREMENT=\d+", "", shown)


def _built(engine: Engine) -> dict[str, list[str]]:
    """Our tables as MySQL shows them, one line per column or key, and our triggers' bodies."""
    inspector = sa.inspect(engine)
    built = {}
    with engine.connect() as connection:
        for table in _TABLES:
            if inspector.has_table(table):
                lines = _shown(connection, table).splitlines()
                built[table] = sorted(line.strip().rstrip(",") for line in lines)
        for name, *rest in connection.execute(sa.text(_migration()._TRIGGERS_QUERY)):
            built[name] = [str(value) for value in rest]
    return built


def _other_tables(engine: Engine) -> dict[str, str]:
    with engine.connect() as connection:
        return {
            table: _shown(connection, table)
            for table in sa.inspect(engine).get_table_names()
            if table not in _TABLES
        }


@needs_mysql
def test_0044_builds_the_tables_the_model_declares(engine: Engine) -> None:
    migrated = {t: shown for t, shown in _built(engine).items() if t in _TABLES}
    _execute(engine, _DROP_OURS)
    Base.metadata.create_all(engine, tables=[m.__table__ for m in _MODELS.values()])

    assert list(migrated) == list(_TABLES)
    assert _built(engine) == migrated


@needs_mysql
def test_0044_down_and_up_again(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    built, others = _built(engine), _other_tables(engine)
    statements.clear()

    command.downgrade(alembic_config, _DOWN_REVISION)
    assert [s for s in statements if _heads([s])] == [
        "DROP TABLE subscription_allowance_changes, subscription_periods, project_subscriptions"
    ]
    assert _built(engine) == {}
    assert _other_tables(engine) == others
    statements.clear()

    command.upgrade(alembic_config, _REVISION)
    assert _heads(statements) == _ALL_HEADS
    assert _built(engine) == built
    assert _other_tables(engine) == others


@needs_mysql
@pytest.mark.parametrize("done", range(1, 8))
def test_0044_finishes_a_run_that_was_cut(
    alembic_config: Config, engine: Engine, statements: list[str], done: int
) -> None:
    """After each statement; with all seven done only the version was not written."""
    built = _built(engine)
    _execute(engine, _DROP_OURS)
    _execute(engine, *_ddl()[:done])
    _set_version(engine, _DOWN_REVISION)
    statements.clear()

    command.upgrade(alembic_config, _REVISION)

    assert _heads(statements) == _ALL_HEADS[done:]
    assert _built(engine) == built
    assert _version(engine) == _REVISION


@needs_mysql
@pytest.mark.parametrize("done", [1, 2])
def test_0044_downgrade_after_a_run_that_was_cut(
    alembic_config: Config, engine: Engine, done: int
) -> None:
    _execute(engine, _DROP_OURS)
    _execute(engine, *_ddl()[:done])

    command.downgrade(alembic_config, _DOWN_REVISION)

    assert _built(engine) == {}
    assert _version(engine) == _DOWN_REVISION


_USED_CHECK = "ck_subscription_periods_allowance_used"
_AVAILABLE_CHECK = "ck_project_subscriptions_allowance_available"
_SCOPE_KEY = (
    "ADD CONSTRAINT fk_subscription_periods_subscription"
    " FOREIGN KEY (subscription_id, tenant_id, project_id)"
    " REFERENCES project_subscriptions (id, tenant_id, project_id) ON DELETE CASCADE"
)
_HAND_MADE: dict[str, tuple[tuple[str, ...], str]] = {
    "an extra column": (
        (f"ALTER TABLE {_SUBSCRIPTIONS} ADD COLUMN note TEXT",),
        f"table {_SUBSCRIPTIONS} (columns)",
    ),
    "a nullable amount": (
        (f"ALTER TABLE {_PERIODS} MODIFY fee DECIMAL(20, 8) NULL",),
        f"table {_PERIODS} (columns)",
    ),
    "a key with the default collation": (
        (
            f"ALTER TABLE {_SUBSCRIPTIONS} MODIFY idempotency_key VARCHAR(128)"
            " COLLATE utf8mb4_0900_ai_ci NOT NULL",
        ),
        f"table {_SUBSCRIPTIONS} (collation of idempotency_key)",
    ),
    "another open_slot": (
        (
            f"ALTER TABLE {_SUBSCRIPTIONS} MODIFY open_slot BIGINT"
            " GENERATED ALWAYS AS (CASE WHEN status = 'ACTIVE' THEN project_id END) STORED",
        ),
        f"table {_SUBSCRIPTIONS} (expression of open_slot)",
    ),
    "a missing index": (
        (f"ALTER TABLE {_PERIODS} DROP INDEX ix_subscription_periods_project_ends",),
        f"table {_PERIODS} (indexes)",
    ),
    "an index on a prefix": (
        (
            f"ALTER TABLE {_SUBSCRIPTIONS} DROP INDEX uq_project_subscriptions_idempotency_key,"
            " ADD UNIQUE INDEX uq_project_subscriptions_idempotency_key (idempotency_key(16))",
        ),
        f"table {_SUBSCRIPTIONS} (indexes)",
    ),
    "a cascading foreign key": (
        (
            f"ALTER TABLE {_PERIODS} DROP FOREIGN KEY fk_subscription_periods_subscription",
            f"ALTER TABLE {_PERIODS} {_SCOPE_KEY}",
        ),
        f"table {_PERIODS} (foreign keys)",
    ),
    "a looser check under the same name": (
        (
            f"ALTER TABLE {_PERIODS} DROP CHECK {_USED_CHECK},"
            f" ADD CONSTRAINT {_USED_CHECK} CHECK (allowance_used >= 0)",
        ),
        f"table {_PERIODS} (check constraints)",
    ),
    "a check that is not enforced": (
        (f"ALTER TABLE {_SUBSCRIPTIONS} ALTER CHECK {_AVAILABLE_CHECK} NOT ENFORCED",),
        f"table {_SUBSCRIPTIONS} (check constraints)",
    ),
    "a trigger that does nothing": (
        (
            "DROP TRIGGER trg_subscription_periods_before_delete",
            f"CREATE TRIGGER trg_subscription_periods_before_delete BEFORE DELETE ON {_PERIODS}"
            " FOR EACH ROW BEGIN END",
        ),
        "trigger trg_subscription_periods_before_delete",
    ),
    "a trigger on another event": (
        (
            "DROP TRIGGER trg_subscription_allowance_changes_before_delete",
            "CREATE TRIGGER trg_subscription_allowance_changes_before_delete"
            f" BEFORE INSERT ON {_ALLOWANCE_LOG} FOR EACH ROW BEGIN END",
        ),
        "trigger trg_subscription_allowance_changes_before_delete",
    ),
}


@needs_mysql
@pytest.mark.parametrize("case", list(_HAND_MADE))
def test_0044_refuses_what_differs_before_any_ddl(
    alembic_config: Config, engine: Engine, statements: list[str], case: str
) -> None:
    changes, named = _HAND_MADE[case]
    _execute(engine, *changes)
    # Something is also missing, so a run that did not check first would send DDL.
    _execute(engine, "DROP TRIGGER trg_subscription_allowance_changes_before_update")
    _set_version(engine, _DOWN_REVISION)
    before = _built(engine)
    statements.clear()

    with pytest.raises(RuntimeError) as raised:
        command.upgrade(alembic_config, _REVISION)

    # Exactly this one difference is named, nothing else.
    assert f"not as designed: {named}. No DDL was issued" in str(raised.value)
    assert _heads(statements) == []
    assert _built(engine) == before
    assert _version(engine) == _DOWN_REVISION


@needs_mysql
def test_0044_stops_first_when_it_could_not_create_triggers(
    alembic_config: Config, engine: Engine, statements: list[str], monkeypatch
) -> None:
    command.downgrade(alembic_config, _DOWN_REVISION)
    # binlog on, log_bin_trust_function_creators off: a server-wide setting other workers share,
    # so the answer is stood in rather than the server changed.
    # Undone before the fixture upgrades again.
    statements.clear()

    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="ERROR 1419"):
        patched.setattr(_migration(), "_PREREQUISITE_QUERY", "SELECT 1, 0")
        command.upgrade(alembic_config, _REVISION)

    assert _heads(statements) == []
    assert _version(engine) == _DOWN_REVISION


@needs_mysql
@pytest.mark.parametrize(
    ("table", "row"),
    [
        (_SUBSCRIPTIONS, _subscription(1)),
        (_PERIODS, _period(1)),
        (_ALLOWANCE_LOG, _allowance_change(1)),
    ],
    ids=_TABLES,
)
def test_0044_downgrade_refuses_a_table_with_a_row(
    alembic_config: Config, engine: Engine, statements: list[str], table: str, row: dict
) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        _insert(connection, table, row)
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")
    before = _built(engine)
    statements.clear()

    with pytest.raises(RuntimeError, match=f"{table} is not empty"):
        command.downgrade(alembic_config, _DOWN_REVISION)

    assert _heads(statements) == []
    assert _built(engine) == before
    assert _version(engine) == _REVISION
