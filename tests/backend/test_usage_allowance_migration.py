"""0045_usage_allowance（设计闸门 #952 v9 §2.1「usage_events 加两列」、INV-6、INV-8；AIH-TASK-303）.

Without a database: the chain and the head; the migration's frozen literals are what the model
declares; the `--sql` upgrade is one statement and the offline downgrade refuses.

On SQLite and MySQL: each check refuses the row it is there for, the edge rows next to them are
taken, and an event cannot use a period of another project or customer.

Only on a real MySQL (`BILLING_TEST_DATABASE_URL`; a skip is not a pass, CI never skips): the two
columns of a processed event are frozen; rows from before 0045 get the defaults; the migrated table
is the one the model would build; down and up again; a run cut before the version was written; a
table changed by hand is refused before any DDL; a downgrade with a used allowance is refused.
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
from sqlalchemy.dialects import mysql
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from alembic import command

# 与 alembic/env.py 同一组模块：让 Base.metadata 装上全部的表，`create_all` 才建得出外键。
from app.ai_api import models as _ai_client_key_models  # noqa: F401
from app.ai_api import outbox as _ai_outbox_models  # noqa: F401
from app.models.base import Base
from app.models.usage import UsageEvent

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")
needs_mysql = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="BILLING_TEST_DATABASE_URL is not set; migration tests need a real MySQL",
)

_REVISION = "0045_usage_allowance"
_DOWN_REVISION = "0044_subscriptions"
_COLUMNS = ("subscription_period_id", "allowance_covered_amount")
_INDEX = "ix_usage_events_subscription_period"
_FOREIGN_KEY = "fk_usage_events_subscription_period"
_COVERED = "ck_usage_events_allowance_covered"
_PERIOD = "ck_usage_events_allowance_period"
_UNPROCESSED = "ck_usage_events_unprocessed_allowance"
_NOW = "2026-12-30 08:00:00"
_LATER = "2027-01-30 08:00:00"


def _scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config("alembic.ini"))


def _migration() -> ModuleType:
    return _scripts().get_revision(_REVISION).module


def _squashed(statement: str) -> str:
    return " ".join(statement.split())


def _ddl(statements: list[str]) -> list[str]:
    words = {"CREATE", "DROP", "ALTER", "RENAME", "TRUNCATE"}
    return [_squashed(s) for s in statements if s.split()[0].upper() in words]


# --- no database ---------------------------------------------------------------------------


def test_0045_follows_0044_and_is_the_head() -> None:
    migration = _migration()

    assert (migration.revision, migration.down_revision) == (_REVISION, _DOWN_REVISION)
    # `alembic_version.version_num` is VARCHAR(32).
    assert len(migration.revision) <= 32
    assert _scripts().get_current_head() == _REVISION


def test_0045_declares_what_the_model_declares() -> None:
    migration = _migration()
    table = UsageEvent.__table__
    indexes = {str(i.name): i for i in table.indexes}
    constraints = {str(c.name): c for c in table.constraints}

    assert tuple(migration._COLUMNS) == _COLUMNS
    for name, (kind, nullable, default, extra) in migration._COLUMNS.items():
        column = table.c[name]
        declared = (
            column.type.compile(dialect=mysql.dialect()).lower().replace("numeric", "decimal")
        )
        assert declared.replace(", ", ",") == kind
        assert column.nullable is (nullable == "YES")
        server_default = column.server_default
        assert (server_default is None) == (default is None)
        assert server_default is None or Decimal(server_default.arg) == Decimal(default)
        assert extra == ""

    index = indexes[migration._INDEX_NAME]
    assert (tuple(c.name for c in index.columns), bool(index.unique)) == migration._INDEX
    key = constraints[migration._FOREIGN_KEY_NAME]
    assert isinstance(key, sa.ForeignKeyConstraint)
    assert migration._FOREIGN_KEY == (
        tuple(key.column_keys),
        key.referred_table.name,
        tuple(e.column.name for e in key.elements),
        key.ondelete,
    )
    assert migration._CHECKS == {
        name: str(constraints[name].sqltext) for name in (_COVERED, _PERIOD, _UNPROCESSED)
    }


def test_0045_offline_upgrade_is_one_statement_and_the_downgrade_refuses(monkeypatch) -> None:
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

    assert re.findall(r"^(?:ALTER|CREATE|DROP) .*", upgraded.getvalue(), re.M) == [
        "ALTER TABLE usage_events"
    ]
    assert _squashed(_migration()._ADD) in _squashed(upgraded.getvalue())
    assert "DROP" not in upgraded.getvalue() + downgraded.getvalue()


# --- rows: both databases ------------------------------------------------------------------

# tenant, project: two projects of one customer, and one of another.
_CHATBOT = (1, 11)
_CRM = (1, 12)
_OTHER = (2, 21)
# The period of each, by id.
_PERIODS = {1: _CHATBOT, 2: _CRM, 3: _OTHER}


def _uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _insert(connection: Connection, table: str, values: dict[str, object]) -> None:
    """Untyped, so that illegal values reach the database instead of the ORM's own checks."""
    target = sa.table(table, *(sa.column(name) for name in values))
    connection.execute(target.insert().values(**values))


def _event(n: int, **changes: object) -> dict[str, object]:
    """An event of the chatbot project, priced at nothing for the wallet but not processed yet.

    Its catalog, price and credential rows do not exist: foreign keys are off while it is inserted,
    and later updates that leave those columns alone do not check them again.
    """
    tenant_id, project_id = _CHATBOT
    return {
        "id": n,
        "public_id": _uuid(n),
        "event_id": f"event-{n}",
        "schema_version": "1.0",
        "tenant_id": tenant_id,
        "project_id": project_id,
        "integration_credential_id": 1,
        "request_id": f"request-{n}",
        "provider_code_raw": "fictional",
        "model_code_raw": "fictional-model",
        "provider_id": 1,
        "model_id": 1,
        "usage_meter_type_id": 1,
        "payload_shape": "QUANTITY",
        "quantity_kind": "INTEGER",
        "quantity": "1",
        "unit": "REQUEST",
        "payload_fingerprint": "0" * 64,
        "occurred_at": _NOW,
        "received_at": _NOW,
        "processed_at": _NOW,
        "created_at": _NOW,
        "provider_price_version_id": 1,
        "pricing_rule_id": 1,
        "provider_source_currency": "MYR",
        "provider_source_cost": "0.1",
        "estimated_provider_cost_myr": "0.1",
        "billable_cost": "0",
        "billing_mode_snapshot": "PREPAID",
        **changes,
    }


def _periods(connection: Connection) -> None:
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
    for n, (tenant_id, project_id) in _PERIODS.items():
        scope = {"tenant_id": tenant_id, "project_id": project_id}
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
        _insert(
            connection,
            "project_subscriptions",
            {
                "id": n,
                "public_id": _uuid(n),
                **scope,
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
            },
        )
        _insert(
            connection,
            "subscription_periods",
            {
                "id": n,
                "public_id": _uuid(n),
                "subscription_id": n,
                **scope,
                "sequence": 1,
                "starts_at": _NOW,
                "ends_at": _LATER,
                "usable_from": _NOW,
                "fee": "300",
                "allowance_granted": "100",
                "allowance_used": "0",
            },
        )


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
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
            # Rows another test left behind must not collide with this module's fixed ids.
            for table in ("usage_events", "projects", "tenants"):
                connection.exec_driver_sql(f"DELETE FROM {table}")
            _periods(connection)
            _insert(connection, "usage_events", _event(1))
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")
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
            _periods(connection)
            _insert(connection, "usage_events", _event(1))
            connection.commit()
            # Off by default, and ignored inside a transaction.
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            connection.commit()
            yield connection
            connection.rollback()
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("mysql", marks=needs_mysql)])
def rows(request) -> Connection:
    """Three periods and one unprocessed event, foreign keys enforced on both databases."""
    return request.getfixturevalue(f"{request.param}_rows")


def _write(connection: Connection, status: str, period: int | None, covered: str) -> None:
    connection.execute(
        sa.text(
            "UPDATE usage_events SET status = :status, subscription_period_id = :period,"
            " allowance_covered_amount = :covered WHERE id = 1"
        ),
        {"status": status, "period": period, "covered": covered},
    )


def _refused(connection: Connection, name: str, statement) -> None:
    with pytest.raises(DBAPIError) as raised:
        with connection.begin_nested():
            statement()
    # SQLite does not name a violated foreign key.
    if connection.dialect.name == "mysql" or name.startswith("ck_"):
        assert name in str(raised.value.orig)


def test_an_event_uses_no_allowance_until_it_says_so(rows: Connection) -> None:
    found = rows.execute(sa.text(f"SELECT {', '.join(_COLUMNS)} FROM usage_events")).one()
    assert (found[0], Decimal(found[1])) == (None, Decimal(0))


@pytest.mark.parametrize(
    ("status", "period", "covered", "check"),
    [
        ("PROCESSED", None, "-0.00000001", _COVERED),
        ("PROCESSED", None, "0.00000001", _PERIOD),
        ("PROCESSED", 1, "0", _PERIOD),
        ("RECEIVED", 1, "0.5", _UNPROCESSED),
        ("PRICING_ERROR", 1, "0.5", _UNPROCESSED),
        ("FAILED_FINAL", 1, "0.5", _UNPROCESSED),
    ],
)
def test_an_illegal_allowance_is_refused(
    rows: Connection, status: str, period: int | None, covered: str, check: str
) -> None:
    _refused(rows, check, lambda: _write(rows, status, period, covered))


@pytest.mark.parametrize(
    ("status", "period", "covered"),
    [
        ("PROCESSED", None, "0"),
        ("PROCESSED", 1, "0.00000001"),
        ("PROCESSED", 1, "100"),
        ("PRICING_ERROR", None, "0"),
    ],
)
def test_an_edge_allowance_is_taken(
    rows: Connection, status: str, period: int | None, covered: str
) -> None:
    _write(rows, status, period, covered)
    found = rows.execute(sa.text(f"SELECT status, {', '.join(_COLUMNS)} FROM usage_events")).one()
    assert (found[0], found[1]) == (status, period)
    # SQLite has no DECIMAL: it hands back a float.
    assert round(Decimal(found[2]), 8) == Decimal(covered)


@pytest.mark.parametrize("period", [2, 3, 999], ids=["other project", "other customer", "unknown"])
def test_an_event_cannot_use_a_period_that_is_not_its_projects(
    rows: Connection, period: int
) -> None:
    """设计 §7「挂错账期」（INV-8）。"""
    _refused(rows, _FOREIGN_KEY, lambda: _write(rows, "PROCESSED", period, "0.5"))
    _write(rows, "PROCESSED", 1, "0.5")


# --- processed events: MySQL ----------------------------------------------------------------


@needs_mysql
@pytest.mark.parametrize(
    "assignment",
    [
        "allowance_covered_amount = 0.6",
        "subscription_period_id = 2",
        "subscription_period_id = NULL, allowance_covered_amount = 0",
    ],
)
def test_the_allowance_of_a_processed_event_is_frozen(
    mysql_rows: Connection, assignment: str
) -> None:
    """The trigger of 0018 covers the new columns (INV-6)."""
    _write(mysql_rows, "PROCESSED", 1, "0.5")
    statement = sa.text(f"UPDATE usage_events SET {assignment} WHERE id = 1")
    _refused(
        mysql_rows,
        "a processed usage event is immutable",
        lambda: mysql_rows.execute(statement),
    )


@needs_mysql
def test_a_period_that_paid_for_usage_is_summed_through_the_index(mysql_rows: Connection) -> None:
    _write(mysql_rows, "PROCESSED", 1, "0.5")
    query = (
        "SELECT SUM(allowance_covered_amount) FROM usage_events WHERE subscription_period_id = 1"
    )

    assert mysql_rows.exec_driver_sql(query).scalar_one() == Decimal("0.5")
    [plan] = mysql_rows.exec_driver_sql(f"EXPLAIN {query}").mappings()
    assert _INDEX in str(plan["possible_keys"]).split(",")


# --- the migration itself: MySQL -----------------------------------------------------------


def _execute(engine: Engine, *statements: str) -> None:
    """On one connection, foreign key checks off."""
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        for statement in statements:
            connection.exec_driver_sql(statement)
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


def _insert_event(engine: Engine, **values: object) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        _insert(connection, "usage_events", _event(1, **values))
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


def _set_version(engine: Engine, version: str) -> None:
    _execute(engine, f"UPDATE alembic_version SET version_num = '{version}'")


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar())


def _shown(engine: Engine, table: str = "usage_events") -> list[str]:
    """One line per column, key or constraint; the order of columns does not matter here."""
    with engine.connect() as connection:
        shown = connection.exec_driver_sql(f"SHOW CREATE TABLE `{table}`").one()[1]
    shown = re.sub(r" AUTO_INCREMENT=\d+", "", shown)
    return sorted(line.strip().rstrip(",") for line in shown.splitlines())


def _triggers(engine: Engine) -> list[tuple[object, ...]]:
    query = (
        "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_TIMING, EVENT_MANIPULATION,"
        " ACTION_STATEMENT FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()"
        " ORDER BY TRIGGER_NAME"
    )
    with engine.connect() as connection:
        return [tuple(row) for row in connection.exec_driver_sql(query)]


def _undo(engine: Engine) -> None:
    """Take out whatever is left of 0045, in whatever shape a test gave it."""
    table = "TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usage_events'"
    ours = f"('{_FOREIGN_KEY}', '{_COVERED}', '{_PERIOD}', '{_UNPROCESSED}')"
    with engine.connect() as connection:
        constraints = connection.exec_driver_sql(
            "SELECT CONSTRAINT_NAME, CONSTRAINT_TYPE FROM information_schema.TABLE_CONSTRAINTS"
            f" WHERE {table} AND CONSTRAINT_NAME IN {ours}"
        ).all()
        index = connection.exec_driver_sql(
            f"SELECT 1 FROM information_schema.STATISTICS WHERE {table} AND INDEX_NAME = '{_INDEX}'"
        ).first()
        columns = connection.exec_driver_sql(
            f"SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE {table}"
            f" AND COLUMN_NAME IN {_COLUMNS}"
        ).scalars()
        clauses = [
            *(f"DROP {'CHECK' if kind == 'CHECK' else kind} {name}" for name, kind in constraints),
            *([f"DROP INDEX {_INDEX}"] if index else []),
            *(f"DROP COLUMN {name}" for name in columns),
        ]
    if clauses:
        _execute(engine, f"ALTER TABLE usage_events {', '.join(clauses)}")


@pytest.fixture
def engine(alembic_config: Config) -> Iterator[Engine]:
    """At 0045 with no events; afterwards rebuilt and back at head, whatever the test did."""
    engine = sa.create_engine(TEST_DATABASE_URL)
    command.upgrade(alembic_config, "head")
    _execute(engine, "DELETE FROM usage_events")
    command.downgrade(alembic_config, _REVISION)
    try:
        yield engine
    finally:
        _execute(engine, "DELETE FROM usage_events")
        _undo(engine)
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


@needs_mysql
def test_0045_builds_what_the_model_declares(engine: Engine) -> None:
    """The lines that mention the new columns, next to those `create_all` builds elsewhere."""

    def ours(built: Engine) -> list[str]:
        return [line for line in _shown(built) if any(name in line for name in _COLUMNS)]

    database = f"{engine.url.database}_model"
    _execute(engine, f"DROP DATABASE IF EXISTS `{database}`", f"CREATE DATABASE `{database}`")
    from_model = sa.create_engine(engine.url.set(database=database))
    try:
        Base.metadata.create_all(from_model)
        assert ours(engine) == ours(from_model)
        # Two columns, the index, the foreign key and three checks.
        assert len(ours(engine)) == 7
    finally:
        from_model.dispose()
        _execute(engine, f"DROP DATABASE `{database}`")


@needs_mysql
def test_0045_down_and_up_again(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    built, triggers = _shown(engine), _triggers(engine)
    periods = _shown(engine, "subscription_periods")
    statements.clear()

    command.downgrade(alembic_config, _DOWN_REVISION)
    assert _ddl(statements) == [_squashed(_migration()._DROP)]
    left = _shown(engine)
    assert not [line for line in left if "allowance" in line or "subscription" in line]
    assert set(left) < set(built)
    assert _triggers(engine) == triggers
    statements.clear()

    command.upgrade(alembic_config, _REVISION)
    assert _ddl(statements) == [_squashed(_migration()._ADD)]
    assert _shown(engine) == built
    assert _shown(engine, "subscription_periods") == periods
    assert _triggers(engine) == triggers


@needs_mysql
@pytest.mark.parametrize("status", ["PROCESSED", "RECEIVED"])
def test_0045_gives_rows_from_before_the_defaults(
    alembic_config: Config, engine: Engine, status: str
) -> None:
    command.downgrade(alembic_config, _DOWN_REVISION)
    _insert_event(engine, status=status)
    query = "SELECT * FROM usage_events"
    with engine.connect() as connection:
        before = dict(connection.exec_driver_sql(query).mappings().one())

    command.upgrade(alembic_config, _REVISION)

    with engine.connect() as connection:
        after = dict(connection.exec_driver_sql(query).mappings().one())
    assert after == {**before, _COLUMNS[0]: None, _COLUMNS[1]: Decimal(0)}


@needs_mysql
def test_0045_after_a_run_cut_before_the_version_only_moves_the_version(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    built = _shown(engine)
    _set_version(engine, _DOWN_REVISION)
    statements.clear()

    command.upgrade(alembic_config, _REVISION)

    assert _ddl(statements) == []
    assert _shown(engine) == built
    assert _version(engine) == _REVISION


@needs_mysql
def test_0045_downgrade_after_a_run_cut_before_the_version_only_moves_the_version(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    command.downgrade(alembic_config, _DOWN_REVISION)
    _set_version(engine, _REVISION)
    statements.clear()

    command.downgrade(alembic_config, _DOWN_REVISION)

    assert _ddl(statements) == []
    assert _version(engine) == _DOWN_REVISION


_KEY = "(subscription_period_id, tenant_id, project_id)"
_CASCADE = (
    f"ADD CONSTRAINT {_FOREIGN_KEY} FOREIGN KEY {_KEY}"
    " REFERENCES subscription_periods (id, tenant_id, project_id) ON DELETE CASCADE"
)
_HAND_MADE: dict[str, tuple[tuple[str, ...], str]] = {
    "another type": (
        ("MODIFY allowance_covered_amount DECIMAL(20, 6) NOT NULL DEFAULT 0",),
        "column allowance_covered_amount (different)",
    ),
    "no default": (
        ("MODIFY allowance_covered_amount DECIMAL(20, 8) NOT NULL",),
        "column allowance_covered_amount (different)",
    ),
    "a missing index": (
        (f"DROP FOREIGN KEY {_FOREIGN_KEY}", f"DROP INDEX {_INDEX}"),
        f"index {_INDEX} (missing); foreign key {_FOREIGN_KEY} (missing)",
    ),
    "a unique index": (
        (f"DROP INDEX {_INDEX}, ADD UNIQUE INDEX {_INDEX} {_KEY}",),
        f"index {_INDEX} (different)",
    ),
    "a missing foreign key": (
        (f"DROP FOREIGN KEY {_FOREIGN_KEY}",),
        f"foreign key {_FOREIGN_KEY} (missing)",
    ),
    "a cascading foreign key": (
        (f"DROP FOREIGN KEY {_FOREIGN_KEY}", _CASCADE),
        f"foreign key {_FOREIGN_KEY} (different)",
    ),
    "a looser check under the same name": (
        (
            f"DROP CHECK {_COVERED},"
            f" ADD CONSTRAINT {_COVERED} CHECK (allowance_covered_amount >= -1)",
        ),
        f"check {_COVERED} (different)",
    ),
    "a check that is not enforced": (
        (f"ALTER CHECK {_UNPROCESSED} NOT ENFORCED",),
        f"check {_UNPROCESSED} (missing)",
    ),
}


@needs_mysql
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("case", list(_HAND_MADE))
def test_0045_refuses_a_table_changed_by_hand_before_any_ddl(
    alembic_config: Config, engine: Engine, statements: list[str], case: str, direction: str
) -> None:
    changes, named = _HAND_MADE[case]
    _execute(engine, *(f"ALTER TABLE usage_events {change}" for change in changes))
    start, run, target = {
        "upgrade": (_DOWN_REVISION, command.upgrade, _REVISION),
        "downgrade": (_REVISION, command.downgrade, _DOWN_REVISION),
    }[direction]
    _set_version(engine, start)
    before = _shown(engine)
    statements.clear()

    with pytest.raises(RuntimeError) as raised:
        run(alembic_config, target)

    # Exactly this difference is named, nothing else.
    assert f"not as designed: {named}. No DDL was issued" in str(raised.value)
    assert _ddl(statements) == []
    assert _shown(engine) == before
    assert _version(engine) == start


@needs_mysql
def test_0045_refuses_a_lone_column_made_by_hand(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    command.downgrade(alembic_config, _DOWN_REVISION)
    _execute(engine, "ALTER TABLE usage_events ADD COLUMN subscription_period_id BIGINT NULL")
    statements.clear()

    with pytest.raises(RuntimeError, match=r"column allowance_covered_amount \(missing\)"):
        command.upgrade(alembic_config, _REVISION)

    assert _ddl(statements) == []
    assert _version(engine) == _DOWN_REVISION


@needs_mysql
def test_0045_downgrade_refuses_once_an_allowance_was_used(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    _insert_event(
        engine, status="PROCESSED", subscription_period_id=1, allowance_covered_amount="0.5"
    )
    before = _shown(engine)
    statements.clear()

    with pytest.raises(RuntimeError, match="paid from a subscription allowance"):
        command.downgrade(alembic_config, _DOWN_REVISION)

    assert _ddl(statements) == []
    assert _shown(engine) == before
    assert _version(engine) == _REVISION
