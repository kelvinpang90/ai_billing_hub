"""The continuing check of the long-prompt pricing rules (design gate #911 v7 §2.4, AIH-TASK-282).

The design §7 row **长提示的规则下落**: after go-live a model-level rule for the normal code makes
the long-prompt code fall to a wider fixed-rate rule, or to a rule with another multiplier, or
the same rule is published but not yet in effect — all three are P1 and listed; both codes on
one multiplier rule, or the long-prompt code with its own model-level rule, are not reported.

Also: a project without a usable key is not checked; a catalog without either code is OK and says
which code is not built; a long-prompt code that is only an alias is P1 for every checked
project; a retired model still counts as built; the check makes no locking read and writes
nothing; the command's three exit codes.

SQLite only: rows are inserted directly (SQLite does not enforce the foreign keys; the user ids
are placeholders). uuids are generated; multipliers are fictional.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, delete, event
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from app import cli
from app.ai_api.billing_model import LONG_PROMPT_RULES
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.core.database import create_session_factory
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider, CatalogStatus
from app.models.base import Base
from app.models.pricing_rules import (
    PricingRule,
    PricingRuleStatus,
    PricingScope,
    PricingStrategy,
)
from app.models.tenancy import Project, Tenant
from app.repositories.pricing_rules import resolve_pricing_rule
from app.services import alerts, long_prompt_rules
from app.services.alerts import AlertContext, AlertLevel, AlertResult

NOW = dt.datetime(2026, 12, 27, 4, 30, 0)
DAY = dt.timedelta(days=1)
NORMAL = LONG_PROMPT_RULES[0].model_code
LONG = LONG_PROMPT_RULES[0].billing_code
NOT_BUILT = f"{NORMAL}, {LONG} not built"
PLACEHOLDER_USER = 1

GLOBAL = PricingScope.GLOBAL
GLOBAL_MODEL = PricingScope.GLOBAL_PROVIDER_MODEL
CUSTOMER_PROVIDER = PricingScope.CUSTOMER_PROVIDER
CUSTOMER_MODEL = PricingScope.CUSTOMER_PROVIDER_MODEL
PROJECT_MODEL = PricingScope.PROJECT_PROVIDER_MODEL
MARKUP = PricingStrategy.MARKUP
FIXED_RATE = PricingStrategy.FIXED_RATE

_LOCKING = ("FOR UPDATE", "FOR SHARE", "LOCK IN SHARE MODE")


def _id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield create_session_factory(engine)
    engine.dispose()


class World:
    """One Anthropic provider, the two codes, and tenants with projects."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.provider_id = 0
        self.models: dict[str, int] = {}

    def add_provider(self) -> int:
        with self.factory() as session:
            row = AiProvider(
                public_id=_id(),
                code="anthropic",
                display_name="Fictional Anthropic",
                status=CatalogStatus.ACTIVE,
                created_at=NOW - 30 * DAY,
                updated_at=NOW - 30 * DAY,
            )
            session.add(row)
            session.commit()
            self.provider_id = row.id
        return self.provider_id

    def add_model(self, code: str, status: CatalogStatus = CatalogStatus.ACTIVE) -> int:
        with self.factory() as session:
            row = AiModel(
                public_id=_id(),
                provider_id=self.provider_id,
                code=code,
                display_name=f"Fictional {code}",
                status=status,
                created_at=NOW - 30 * DAY,
                updated_at=NOW - 30 * DAY,
            )
            session.add(row)
            session.commit()
            self.models[code] = row.id
        return row.id

    def add_alias(self, alias: str, target: str, start: dt.datetime | None = None) -> None:
        with self.factory() as session:
            session.add(
                AiModelAlias(
                    public_id=_id(),
                    provider_id=self.provider_id,
                    model_id=self.models[target],
                    alias=alias,
                    effective_from=start,
                    effective_to=None,
                    created_at=NOW - 30 * DAY,
                    closed_at=None,
                )
            )
            session.commit()

    def add_project(self, key: AiClientKeyStatus | None = AiClientKeyStatus.ACTIVE) -> Project:
        """A tenant with one project; `key` is the status of its one AI key (`None`: no key)."""
        with self.factory() as session:
            tenant = Tenant(
                public_id=_id(),
                company_name="Fictional Sdn Bhd",
                email="tenant@long-prompt-test.example.com",
                created_at=NOW - 30 * DAY,
                updated_at=NOW - 30 * DAY,
            )
            session.add(tenant)
            session.flush()
            project = Project(
                public_id=_id(),
                tenant_id=tenant.id,
                name="Fictional chatbot",
                created_at=NOW - 30 * DAY,
                updated_at=NOW - 30 * DAY,
            )
            session.add(project)
            session.flush()
            if key is not None:
                session.add(
                    AiClientKey(
                        tenant_id=tenant.id,
                        project_id=project.id,
                        client_id=f"aik_{uuid.uuid4().hex}",
                        token_sha256="0" * 64,
                        status=key,
                        created_at=NOW - 30 * DAY,
                        revoked_at=NOW - DAY if key is AiClientKeyStatus.REVOKED else None,
                    )
                )
            session.commit()
            session.expunge(project)
        return project

    def add_rule(
        self,
        scope: PricingScope,
        strategy: PricingStrategy = MARKUP,
        *,
        project: Project | None = None,
        model: str | None = None,
        multiplier: str = "1.5",
        start: dt.datetime | None = NOW - 10 * DAY,
        end: dt.datetime | None = None,
    ) -> PricingRule:
        """One published rule `[start, end)`; GLOBAL defaults to no start."""
        if scope is GLOBAL and start == NOW - 10 * DAY:
            start = None
        with self.factory() as session:
            row = PricingRule(
                public_id=_id(),
                priority_scope=scope,
                tenant_id=project.tenant_id if scope.has_customer and project else None,
                project_id=project.id if scope.has_project and project else None,
                provider_id=self.provider_id if scope.has_provider else None,
                model_id=self.models[model] if scope.has_model and model else None,
                strategy=strategy,
                markup_multiplier=Decimal(multiplier) if strategy is MARKUP else None,
                status=PricingRuleStatus.PUBLISHED,
                effective_from=start,
                effective_to=end,
                created_by=PLACEHOLDER_USER,
                approved_by=PLACEHOLDER_USER,
                created_at=NOW - 30 * DAY,
                updated_at=NOW - 30 * DAY,
                approved_at=NOW - 30 * DAY,
            )
            session.add(row)
            session.commit()
            session.expunge(row)
        return row


def built(factory: sessionmaker[Session]) -> World:
    """The provider and both codes in the catalog."""
    world = World(factory)
    world.add_provider()
    world.add_model(NORMAL)
    world.add_model(LONG)
    return world


def report(factory: sessionmaker[Session]) -> long_prompt_rules.LongPromptReport:
    with factory() as session:
        try:
            return long_prompt_rules.check(session, NOW)
        finally:
            session.rollback()


def member(factory: sessionmaker[Session]) -> AlertResult:
    with factory() as session:
        return alerts.long_prompt_rules(session, AlertContext(now=NOW, currencies=("USD",)))


def hits(found: long_prompt_rules.LongPromptReport) -> list[tuple[str, dt.datetime, str, str]]:
    """(project, moment, normal rule, long rule) of each mismatch; `none` for no hit."""
    return [
        (
            item.project_public_id,
            item.moment,
            item.normal.public_id if item.normal else "none",
            item.long.public_id if item.long else "none",
        )
        for item in found.mismatches
    ]


# --- §7「长提示的规则下落」: the three reported cases -----------------------------------------


def test_a_model_rule_for_the_normal_code_leaves_the_long_code_on_a_wider_fixed_rate(
    factory,
) -> None:
    world = built(factory)
    project = world.add_project()
    world.add_rule(GLOBAL)
    fixed = world.add_rule(CUSTOMER_PROVIDER, FIXED_RATE, project=project)
    own = world.add_rule(CUSTOMER_MODEL, FIXED_RATE, project=project, model=NORMAL)

    found = report(factory)

    assert hits(found) == [(project.public_id, NOW, own.public_id, fixed.public_id)]
    assert member(factory) == AlertResult(
        AlertLevel.P1, "1 project with a long prompt rule mismatch"
    )


def test_a_model_rule_with_another_multiplier_is_reported(factory) -> None:
    world = built(factory)
    project = world.add_project()
    base = world.add_rule(GLOBAL, multiplier="1.2")
    assert member(factory) == AlertResult(AlertLevel.OK, "no long prompt rule mismatch")

    own = world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL, multiplier="1.5")

    assert hits(report(factory)) == [(project.public_id, NOW, own.public_id, base.public_id)]
    assert member(factory).level is AlertLevel.P1


def test_the_same_rule_published_but_not_yet_in_effect_is_reported_before_it_starts(
    factory,
) -> None:
    world = built(factory)
    project = world.add_project()
    base = world.add_rule(GLOBAL, multiplier="1.2")
    later = NOW + DAY
    own = world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL, start=later)

    found = report(factory)

    # Right now both codes share the multiplier rule; from `later` they part.
    assert hits(found) == [(project.public_id, later, own.public_id, base.public_id)]
    assert member(factory).level is AlertLevel.P1


# --- §7「长提示的规则下落」: the two cases that are not reported --------------------------------


def test_both_codes_on_the_same_multiplier_rule_are_ok(factory) -> None:
    world = built(factory)
    project = world.add_project()
    world.add_rule(GLOBAL)
    world.add_rule(CUSTOMER_PROVIDER, project=project, multiplier="1.3")

    assert report(factory).mismatches == ()
    assert member(factory) == AlertResult(AlertLevel.OK, "no long prompt rule mismatch")


def test_the_long_code_with_its_own_model_rule_is_ok(factory) -> None:
    world = built(factory)
    project = world.add_project()
    world.add_rule(GLOBAL)
    world.add_rule(CUSTOMER_MODEL, FIXED_RATE, project=project, model=NORMAL)
    world.add_rule(CUSTOMER_MODEL, FIXED_RATE, project=project, model=LONG)
    # A narrower level for the long code is fine too.
    later = NOW + DAY
    world.add_rule(PROJECT_MODEL, project=project, model=LONG, start=later)

    assert report(factory).mismatches == ()
    assert member(factory).level is AlertLevel.OK


def test_the_long_codes_own_rule_on_a_wider_level_is_reported(factory) -> None:
    world = built(factory)
    project = world.add_project()
    world.add_rule(GLOBAL)
    own = world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL)
    wider = world.add_rule(GLOBAL_MODEL, project=project, model=LONG)

    assert hits(report(factory)) == [(project.public_id, NOW, own.public_id, wider.public_id)]


def test_no_rule_at_all_is_a_mismatch(factory) -> None:
    world = built(factory)
    project = world.add_project()

    assert hits(report(factory)) == [(project.public_id, NOW, "none", "none")]
    assert member(factory).level is AlertLevel.P1


# --- which projects ----------------------------------------------------------------------------


def test_only_projects_with_an_active_key_are_checked(factory) -> None:
    world = built(factory)
    checked = world.add_project()
    world.add_project(key=AiClientKeyStatus.REVOKED)
    world.add_project(key=None)

    found = report(factory)

    assert [item.project_public_id for item in found.mismatches] == [checked.public_id]
    assert member(factory) == AlertResult(
        AlertLevel.P1, "1 project with a long prompt rule mismatch"
    )


def test_the_summary_has_only_the_project_count(factory) -> None:
    world = built(factory)
    projects = [world.add_project() for _ in range(2)]
    rule = world.add_rule(GLOBAL, FIXED_RATE)

    result = member(factory)

    assert result == AlertResult(AlertLevel.P1, "2 projects with a long prompt rule mismatch")
    for project in projects:
        assert project.public_id not in result.summary
    assert rule.public_id not in result.summary


# --- the catalog -------------------------------------------------------------------------------


@pytest.mark.parametrize("present", [NORMAL, LONG], ids=["no long code", "no normal code"])
def test_a_missing_code_is_ok_and_named(factory, present: str) -> None:
    world = World(factory)
    world.add_provider()
    world.add_model(present)
    world.add_project()
    missing = LONG if present == NORMAL else NORMAL

    found = report(factory)

    assert found.mismatches == ()
    assert found.not_built == (missing,)
    assert member(factory) == AlertResult(AlertLevel.OK, f"{missing} not built")
    assert long_prompt_rules.describe(found) == [
        "no long prompt rule mismatch",
        f"{missing} not built: its events stay MODEL_UNKNOWN and are not charged",
    ]


def test_without_the_provider_neither_code_is_built(factory) -> None:
    World(factory).add_project()

    assert member(factory) == AlertResult(AlertLevel.OK, NOT_BUILT)


@pytest.mark.parametrize("with_normal", [True, False], ids=["normal built", "normal missing"])
def test_a_long_code_that_is_only_an_alias_is_reported_for_every_project(
    factory, with_normal: bool
) -> None:
    world = World(factory)
    world.add_provider()
    world.add_model("claude-other")
    if with_normal:
        world.add_model(NORMAL)
    world.add_alias(LONG, "claude-other")
    first, second = world.add_project(), world.add_project()
    base = world.add_rule(GLOBAL)

    found = report(factory)

    expected_normal = base.public_id if with_normal else "none"
    assert sorted(hits(found)) == sorted(
        (project.public_id, NOW, expected_normal, base.public_id) for project in (first, second)
    )
    assert all(item.alias for item in found.mismatches)
    assert found.not_built == ()
    assert member(factory) == AlertResult(
        AlertLevel.P1, "2 projects with a long prompt rule mismatch"
    )
    assert long_prompt_rules.describe(found)[0].endswith(f"; {LONG} is only an alias")


def test_an_alias_that_starts_later_is_not_checked(factory) -> None:
    world = World(factory)
    world.add_provider()
    world.add_model(NORMAL)
    world.add_alias(LONG, NORMAL, start=NOW + DAY)
    world.add_project()
    world.add_rule(GLOBAL)

    found = report(factory)

    assert found.mismatches == ()
    assert found.not_built == (LONG,)


def test_a_retired_model_still_counts_as_built(factory) -> None:
    world = World(factory)
    world.add_provider()
    world.add_model(NORMAL)
    world.add_model(LONG, status=CatalogStatus.RETIRED)
    project = world.add_project()
    world.add_rule(GLOBAL, FIXED_RATE)

    found = report(factory)

    assert found.not_built == ()
    assert [item.project_public_id for item in found.mismatches] == [project.public_id]


# --- reads only --------------------------------------------------------------------------------


def _locking_statements(factory: sessionmaker[Session], run) -> list[str]:
    """Every ORM statement `run` executes that would lock rows on MySQL."""
    seen: list[str] = []
    with factory() as session:

        @event.listens_for(session, "do_orm_execute")
        def _capture(state: ORMExecuteState) -> None:
            seen.append(str(state.statement.compile(dialect=mysql.dialect())))

        try:
            run(session)
            assert not session.new and not session.dirty and not session.deleted
        finally:
            session.rollback()
    return [text for text in seen if any(word in text for word in _LOCKING)]


def test_the_check_makes_no_locking_read_and_writes_nothing(factory) -> None:
    world = built(factory)
    world.add_model("claude-other")
    project = world.add_project()
    world.add_rule(GLOBAL)
    world.add_rule(CUSTOMER_MODEL, FIXED_RATE, project=project, model=NORMAL, end=NOW + DAY)
    world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL, start=NOW + DAY)
    writes: list[str] = []
    engine: Engine = factory.kw["bind"]

    @event.listens_for(engine, "before_cursor_execute")
    def _writes(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(statement)

    # The harness sees the locks of the billing path's default, which stays as it was …
    billing = _locking_statements(
        factory,
        lambda session: resolve_pricing_rule(
            session,
            project.tenant_id,
            project.id,
            world.provider_id,
            world.models[NORMAL],
            NOW,
        ),
    )
    assert billing
    # … and the check, the alert member and the alias lookup make none.
    assert _locking_statements(factory, lambda session: long_prompt_rules.check(session, NOW)) == []
    assert (
        _locking_statements(
            factory,
            lambda session: alerts.long_prompt_rules(
                session, AlertContext(now=NOW, currencies=("USD",))
            ),
        )
        == []
    )
    assert writes == []

    # The alias lookup, with the long code's own model row gone.
    with factory() as session:
        session.execute(delete(AiModel).where(AiModel.code == LONG))
        session.commit()
    world.add_alias(LONG, "claude-other")
    writes.clear()
    assert _locking_statements(factory, lambda session: long_prompt_rules.check(session, NOW)) == []
    assert writes == []


# --- the command -------------------------------------------------------------------------------


@pytest.fixture
def file_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'billing.sqlite'}")
    Base.metadata.create_all(engine)
    yield create_session_factory(engine)
    engine.dispose()


def _point_cli_at(monkeypatch, url: str) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: None)
    monkeypatch.setattr(cli, "create_database_engine", lambda _settings: create_engine(url))
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)


def _url(factory: sessionmaker[Session]) -> str:
    return factory.kw["bind"].url.render_as_string(hide_password=False)


def test_the_command_lists_mismatches_and_exits_1(file_factory, monkeypatch, capsys) -> None:
    world = built(file_factory)
    project = world.add_project()
    base = world.add_rule(GLOBAL, multiplier="1.2")
    own = world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL)
    _point_cli_at(monkeypatch, _url(file_factory))

    assert cli.main(["ai-long-prompt-rules"]) == 1

    assert capsys.readouterr().out == (
        f"project {project.public_id} at {NOW.isoformat()}Z: "
        f"{NORMAL} -> {own.public_id} CUSTOMER_PROVIDER_MODEL; "
        f"{LONG} -> {base.public_id} GLOBAL\n"
    )


def test_the_command_writes_none_when_a_code_has_no_rule(file_factory, monkeypatch, capsys) -> None:
    world = built(file_factory)
    project = world.add_project()
    own = world.add_rule(CUSTOMER_MODEL, project=project, model=NORMAL)
    _point_cli_at(monkeypatch, _url(file_factory))

    assert cli.main(["ai-long-prompt-rules"]) == 1

    assert capsys.readouterr().out.endswith(
        f"{NORMAL} -> {own.public_id} CUSTOMER_PROVIDER_MODEL; {LONG} -> none\n"
    )


def test_the_command_exits_0_without_mismatches(file_factory, monkeypatch, capsys) -> None:
    world = built(file_factory)
    world.add_project()
    world.add_rule(GLOBAL)
    _point_cli_at(monkeypatch, _url(file_factory))

    assert cli.main(["ai-long-prompt-rules"]) == 0

    assert capsys.readouterr().out == "no long prompt rule mismatch\n"


def test_the_command_exits_0_when_a_code_is_not_built(file_factory, monkeypatch, capsys) -> None:
    world = World(file_factory)
    world.add_provider()
    world.add_model(NORMAL)
    world.add_project()
    _point_cli_at(monkeypatch, _url(file_factory))

    assert cli.main(["ai-long-prompt-rules"]) == 0

    assert capsys.readouterr().out == (
        "no long prompt rule mismatch\n"
        f"{LONG} not built: its events stay MODEL_UNKNOWN and are not charged\n"
    )


def test_the_command_exits_2_when_the_database_cannot_be_read(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A database without the tables: the first read fails.
    _point_cli_at(monkeypatch, f"sqlite+pysqlite:///{tmp_path / 'empty.sqlite'}")

    assert cli.main(["ai-long-prompt-rules"]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Database error (OperationalError)" in captured.err
