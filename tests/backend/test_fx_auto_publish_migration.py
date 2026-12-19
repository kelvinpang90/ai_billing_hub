"""0043_fx_auto_publish（设计闸门 #908 v1 §2「数据库」、§7、§8）.

Without a database: the chain and the head; the new condition is the model's and the old one is
0015's; the `--sql` upgrade is the one ALTER and the offline downgrade refuses.

On a real MySQL (`BILLING_TEST_DATABASE_URL`; a skip is not a pass, CI never skips): down and up
again with rows keeps every row; a half-recorded run (the ALTER done, the version not written)
only moves the version; a downgrade with a version published by the system is refused before any
DDL; a CHECK changed by hand is refused both ways.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import os
import pathlib
from collections.abc import Iterator
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from alembic import command
from app.models.fx_rates import APPROVED_CHECK

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")
needs_mysql = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="BILLING_TEST_DATABASE_URL is not set; migration tests need a real MySQL",
)

_REVISION = "0043_fx_auto_publish"
_DOWN_REVISION = "0042_usage_rebills"
_VERSIONS = pathlib.Path("alembic/versions")
_WRITTEN_AT = dt.datetime(2026, 10, 1, 9, 30)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"migration_{name}", _VERSIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_0043() -> ModuleType:
    return _load("20261219_0043_fx_auto_publish")


# --- no database ---------------------------------------------------------------------------


def test_0043_follows_0042_and_is_the_head() -> None:
    migration = _load_0043()

    assert (migration.revision, migration.down_revision) == (_REVISION, _DOWN_REVISION)
    # `alembic_version.version_num` is VARCHAR(32).
    assert len(migration.revision) <= 32
    assert ScriptDirectory.from_config(Config("alembic.ini")).get_current_head() == _REVISION


def test_0043_conditions_are_the_models_and_0015s() -> None:
    migration = _load_0043()
    table, old = _load("20260929_0015_fx_rates")._CHECKS[migration._CHECK_NAME]

    assert table == migration._VERSIONS == "fx_rate_versions"
    assert migration._CHECK == APPROVED_CHECK
    assert " ".join(migration._CHECK_0015.split()) == " ".join(old.split())


def _offline(monkeypatch) -> tuple[Config, io.StringIO]:
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", "mysql+pymysql://user@127.0.0.1/offline")
    get_settings.cache_clear()
    buffer = io.StringIO()
    return Config("alembic.ini", output_buffer=buffer), buffer


def test_0043_offline_upgrade_is_one_alter_and_the_downgrade_refuses(monkeypatch) -> None:
    config, buffer = _offline(monkeypatch)
    try:
        command.upgrade(config, f"{_DOWN_REVISION}:{_REVISION}", sql=True)
        with pytest.raises(RuntimeError, match="offline"):
            command.downgrade(config, f"{_REVISION}:{_DOWN_REVISION}", sql=True)
    finally:
        from app.core.config import get_settings

        get_settings.cache_clear()

    emitted = [s for s in buffer.getvalue().split(";") if "ALTER TABLE" in s]
    assert len(emitted) == 1
    assert "DROP CHECK ck_fx_rate_versions_approved" in emitted[0]
    assert f"ADD CONSTRAINT ck_fx_rate_versions_approved CHECK ({APPROVED_CHECK})" in emitted[0]


# --- a real MySQL --------------------------------------------------------------------------


@pytest.fixture
def alembic_config(monkeypatch) -> Iterator[Config]:
    from app.core.config import get_settings

    monkeypatch.setenv("BILLING_DATABASE_URL", TEST_DATABASE_URL)
    get_settings.cache_clear()
    yield Config("alembic.ini")
    get_settings.cache_clear()


def _clean(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 0")
        try:
            connection.exec_driver_sql("TRUNCATE TABLE fx_fetch_attempts")
            connection.exec_driver_sql("TRUNCATE TABLE fx_rate_versions")
        finally:
            connection.exec_driver_sql("SET FOREIGN_KEY_CHECKS = 1")


@pytest.fixture
def engine(alembic_config: Config) -> Iterator[Engine]:
    """At 0043 with no versions; afterwards back at head, clean, with 0043's CHECK in place."""
    engine = create_engine(TEST_DATABASE_URL)
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, _REVISION)
    _clean(engine)
    try:
        yield engine
    finally:
        _clean(engine)
        _set_check(engine, _load_0043()._CHECK)
        _set_version(engine, _REVISION)
        command.upgrade(alembic_config, "head")
        engine.dispose()


def _set_check(engine: Engine, condition: str) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(_load_0043()._replace_check(condition))


def _set_version(engine: Engine, version: str) -> None:
    with engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": version})


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one())


def _clause(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return _load_0043()._current_clause(connection)


def _draft(engine: Engine, number: int, *, published: bool) -> None:
    """One BNM draft; `published` makes it a version published by the system (no approver)."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO fx_rate_versions (public_id, base_currency, quote_currency, rate,"
                " source, source_reference, source_quote_date, observed_at, status, created_at,"
                " updated_at) VALUES (:public_id, 'USD', 'MYR', 1.1111111111, 'BNM',"
                " 'fictional rate for a migration test', :quote_date, :now, 'DRAFT', :now, :now)"
            ),
            {
                "public_id": f"00000000-0000-0000-0000-{number:012d}",
                "quote_date": dt.date(2026, 9, number),
                "now": _WRITTEN_AT,
            },
        )
        if published:
            connection.execute(
                text(
                    "UPDATE fx_rate_versions SET status = 'PUBLISHED', approved_at = :now"
                    " WHERE source_quote_date = :quote_date"
                ),
                {"quote_date": dt.date(2026, 9, number), "now": _WRITTEN_AT},
            )


def _rows(engine: Engine) -> list[tuple]:
    with engine.connect() as connection:
        found = connection.execute(text("SELECT * FROM fx_rate_versions ORDER BY id"))
        return [tuple(row) for row in found]


def _alters(engine_statements: list[str]) -> list[str]:
    return [s for s in engine_statements if s.lstrip().upper().startswith("ALTER")]


@pytest.fixture
def statements() -> Iterator[list[str]]:
    """Every statement any engine (Alembic's own included) sends."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _many) -> None:
        seen.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(Engine, "before_cursor_execute", record)


@needs_mysql
def test_0043_down_and_up_again_keeps_every_row(alembic_config: Config, engine: Engine) -> None:
    migration = _load_0043()
    _draft(engine, 1, published=False)
    before = _rows(engine)
    assert _clause(engine) == migration._CLAUSE

    command.downgrade(alembic_config, _DOWN_REVISION)
    assert _clause(engine) == migration._CLAUSE_0015
    assert _rows(engine) == before

    command.upgrade(alembic_config, _REVISION)
    assert _clause(engine) == migration._CLAUSE
    assert _rows(engine) == before
    _draft(engine, 2, published=True)


@needs_mysql
def test_0043_a_run_that_stopped_before_the_version_only_moves_it(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    _set_version(engine, _DOWN_REVISION)
    statements.clear()

    command.upgrade(alembic_config, _REVISION)

    assert _alters(statements) == []
    assert _version(engine) == _REVISION


@needs_mysql
def test_0043_downgrade_refuses_a_version_published_by_the_system(
    alembic_config: Config, engine: Engine, statements: list[str]
) -> None:
    _draft(engine, 1, published=True)
    before = _rows(engine)
    statements.clear()

    with pytest.raises(RuntimeError, match="published by the system"):
        command.downgrade(alembic_config, _DOWN_REVISION)

    assert _alters(statements) == []
    assert _rows(engine) == before
    assert _version(engine) == _REVISION


@needs_mysql
@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_0043_refuses_a_check_changed_by_hand(
    alembic_config: Config, engine: Engine, statements: list[str], direction: str
) -> None:
    _set_check(engine, "status <> 'PUBLISHED' OR approved_at IS NOT NULL")
    if direction == "upgrade":
        _set_version(engine, _DOWN_REVISION)
    start = _version(engine)
    statements.clear()

    with pytest.raises(RuntimeError, match="changed by hand"):
        if direction == "upgrade":
            command.upgrade(alembic_config, _REVISION)
        else:
            command.downgrade(alembic_config, _DOWN_REVISION)

    assert _alters(statements) == []
    assert _version(engine) == start
