"""The standing check on long-prompt pricing rules (design gate #911 v7 §2.4, §7, AIH-TASK-282).

The design §7 row **长提示的规则下落**: after go-live a model-level rule is added for the plain
code, and the long-prompt code falls to a wider level with a fixed rate, or to a rule with a
different multiplier; the same rule published but not yet in effect; both codes on the same
multiplier rule; the long-prompt code with its own model-level rule. The first three are P1 and
list the project, the last two are not reported.

Also: a project without an ACTIVE AI key is not checked; either code missing from the catalog is OK
(and says so); a long-prompt code that is only a live alias is P1 for every checked project; a
RETIRED model counts as built; the check makes no locking read and never takes the rule lock;
`python -m app.cli ai-long-prompt-rules` exits 0, 1 and 2.

SQLite only, tables from `create_all`; rows are written directly with placeholder user references
(SQLite does not enforce the foreign keys), every CHECK holds. Multipliers are fictional; FIXED_RATE
rules carry no components because the check only looks at the strategy.
"""

from __future__ import annotations

import datetime as dt
import itertools
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from app import cli
from app.ai_api.billing_model import LONG_PROMPT_RULES
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.core.database import create_session_factory
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider, CatalogStatus
from app.models.auth import AuditLog
from app.models.base import Base
from app.models.pricing_rules import PricingRule, PricingRuleStatus, PricingScope, PricingStrategy
from app.models.tenancy import Project, Tenant
from app.repositories import pricing_rules as rule_repository
from app.services import alerts, long_prompt_rules
from app.services.alerts import AlertContext, AlertLevel, AlertResult

NOW = dt.datetime(2026, 12, 27, 4, 0, 0)
DAY = dt.timedelta(days=1)
T0 = dt.datetime(2026, 1, 1)
PLAIN = "claude-haiku-5-5"
LONG = "claude-haiku-5-5:over-100k"
OK_SUMMARY = "0 projects with a long-prompt rule mismatch"

_NUMBERS = itertools.count(1)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield create_session_factory(engine)
    engine.dispose()


# --- helpers ----------------------------------------------------------------------


def _uuid() -> str:
    return str(uuid.uuid4())


def add_provider(factory: sessionmaker[Session], code: str = "anthropic") -> int:
    with factory() as session:
        row = AiProvider(
            public_id=_uuid(), code=code, display_name=code, created_at=T0, updated_at=T0
        )
        session.add(row)
        session.commit()
        return row.id


def add_model(
    factory: sessionmaker[Session],
    provider_id: int,
    code: str,
    status: CatalogStatus = CatalogStatus.ACTIVE,
) -> int:
    with factory() as session:
        row = AiModel(
            public_id=_uuid(),
            provider_id=provider_id,
            code=code,
            display_name=code,
            status=status,
            created_at=T0,
            updated_at=T0,
        )
        session.add(row)
        session.commit()
        return row.id


def add_alias(
    factory: sessionmaker[Session],
    provider_id: int,
    model_id: int,
    alias: str,
    effective_from: dt.datetime | None = None,
) -> None:
    with factory() as session:
        session.add(
            AiModelAlias(
                public_id=_uuid(),
                provider_id=provider_id,
                model_id=model_id,
                alias=alias,
                effective_from=effective_from,
                effective_to=None,
                created_at=T0,
            )
        )
        session.commit()


def add_project(
    factory: sessionmaker[Session], key: AiClientKeyStatus | None = AiClientKeyStatus.ACTIVE
) -> tuple[int, int, str]:
    """A tenant with one project and (unless `key` is None) one AI key: `(tenant, project, id)`."""
    number = next(_NUMBERS)
    with factory() as session:
        tenant = Tenant(
            public_id=_uuid(),
            company_name=f"Fictional {number} Sdn Bhd",
            email=f"tenant-{number}@long-prompt-test.example.com",
            created_at=T0,
            updated_at=T0,
        )
        session.add(tenant)
        session.flush()
        project = Project(
            public_id=_uuid(),
            tenant_id=tenant.id,
            name=f"Fictional {number}",
            created_at=T0,
            updated_at=T0,
        )
        session.add(project)
        session.flush()
        if key is not None:
            session.add(
                AiClientKey(
                    tenant_id=tenant.id,
                    project_id=project.id,
                    client_id=f"aic_{number:036d}",
                    token_sha256=f"{number:064d}",
                    status=key,
                    created_at=T0,
                    revoked_at=T0 if key is AiClientKeyStatus.REVOKED else None,
                )
            )
        session.commit()
        return tenant.id, project.id, project.public_id


def add_rule(
    factory: sessionmaker[Session],
    scope: PricingScope,
    *,
    multiplier: str | None = None,
    tenant_id: int | None = None,
    project_id: int | None = None,
    provider_id: int | None = None,
    model_id: int | None = None,
    effective_from: dt.datetime | None = None,
) -> str:
    """A PUBLISHED rule; MARKUP when `multiplier` is given, FIXED_RATE otherwise."""
    strategy = PricingStrategy.MARKUP if multiplier is not None else PricingStrategy.FIXED_RATE
    with factory() as session:
        row = PricingRule(
            public_id=_uuid(),
            priority_scope=scope,
            tenant_id=tenant_id,
            project_id=project_id,
            provider_id=provider_id,
            model_id=model_id,
            strategy=strategy,
            markup_multiplier=Decimal(multiplier) if multiplier is not None else None,
            status=PricingRuleStatus.PUBLISHED,
            effective_from=effective_from,
            effective_to=None,
            created_by=1,
            approved_by=1,
            created_at=T0,
            updated_at=T0,
            approved_at=T0,
        )
        session.add(row)
        session.commit()
        return row.public_id


class World:
    """Anthropic with both codes and a GLOBAL rule; one project with an ACTIVE key."""

    def __init__(self, factory: sessionmaker[Session], *, global_multiplier: str | None) -> None:
        self.factory = factory
        self.provider = add_provider(factory)
        self.plain = add_model(factory, self.provider, PLAIN)
        self.long = add_model(factory, self.provider, LONG)
        self.global_rule = add_rule(factory, PricingScope.GLOBAL, multiplier=global_multiplier)
        self.tenant, self.project, self.project_public_id = add_project(factory)

    def customer_model_rule(
        self, model_id: int, multiplier: str | None, effective_from: dt.datetime | None = None
    ) -> str:
        return add_rule(
            self.factory,
            PricingScope.CUSTOMER_PROVIDER_MODEL,
            multiplier=multiplier,
            tenant_id=self.tenant,
            provider_id=self.provider,
            model_id=model_id,
            effective_from=effective_from,
        )


def report(factory: sessionmaker[Session], now: dt.datetime = NOW):
    with factory() as session:
        return long_prompt_rules.check(session, now)


def member(factory: sessionmaker[Session], now: dt.datetime = NOW) -> AlertResult:
    with factory() as session:
        return alerts.long_prompt_rules(session, AlertContext(now=now, currencies=("USD",)))


def p1(count: int) -> AlertResult:
    noun = "1 project" if count == 1 else f"{count} projects"
    return AlertResult(AlertLevel.P1, f"{noun} with a long-prompt rule mismatch")


# --- the table ---------------------------------------------------------------------


def test_the_codes_come_from_the_billing_model_table() -> None:
    assert [(rule.model_code, rule.billing_code) for rule in LONG_PROMPT_RULES] == [(PLAIN, LONG)]


# --- §7「长提示的规则下落」: the three reported cases -----------------------------------------


def test_falling_to_a_wider_fixed_rate_is_p1_and_lists_the_project(factory) -> None:
    world = World(factory, global_multiplier=None)
    plain_rule = world.customer_model_rule(world.plain, "1.50000000")

    assert member(factory) == p1(1)
    found = report(factory)
    assert len(found.mismatches) == 1
    mismatch = found.mismatches[0]
    assert mismatch.project_public_id == world.project_public_id
    assert mismatch.moment == NOW
    assert mismatch.model_rule is not None and mismatch.model_rule.public_id == plain_rule
    assert mismatch.billing_rule is not None
    assert mismatch.billing_rule.public_id == world.global_rule
    assert mismatch.billing_rule.strategy is PricingStrategy.FIXED_RATE
    assert long_prompt_rules.report_lines(found) == [
        f"{world.project_public_id} 2026-12-27T04:00:00Z "
        f"{PLAIN} {plain_rule} CUSTOMER_PROVIDER_MODEL "
        f"{LONG} {world.global_rule} GLOBAL"
    ]


def test_falling_to_a_different_multiplier_is_p1(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    world.customer_model_rule(world.plain, "1.50000000")

    assert member(factory) == p1(1)


def test_a_published_rule_not_yet_in_effect_is_reported_before_it_starts(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    starts = NOW + DAY
    world.customer_model_rule(world.plain, "1.50000000", effective_from=starts)

    # At NOW both codes still hit the GLOBAL multiplier; the future start is checked too.
    assert member(factory) == p1(1)
    [mismatch] = report(factory).mismatches
    assert mismatch.moment == starts
    # Once that moment is past, the same rule is still a mismatch, now at the current moment.
    [later] = report(factory, starts + DAY).mismatches
    assert later.moment == starts + DAY


# --- §7: the two accepted cases ----------------------------------------------------------


def test_both_codes_on_the_same_multiplier_rule_is_ok(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    assert member(factory) == AlertResult(AlertLevel.OK, OK_SUMMARY)

    # A customer-level multiplier shared by both codes is accepted as well.
    add_rule(factory, PricingScope.CUSTOMER, multiplier="1.30000000", tenant_id=world.tenant)
    assert member(factory) == AlertResult(AlertLevel.OK, OK_SUMMARY)


def test_both_codes_on_the_same_fixed_rate_rule_is_p1(factory) -> None:
    """The same FIXED_RATE rule prices the long prompt at the plain rate."""
    World(factory, global_multiplier=None)
    assert member(factory) == p1(1)


def test_the_long_prompt_code_with_its_own_model_rule_is_ok(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    world.customer_model_rule(world.plain, "1.50000000")
    world.customer_model_rule(world.long, None)

    assert member(factory) == AlertResult(AlertLevel.OK, OK_SUMMARY)
    assert long_prompt_rules.report_lines(report(factory)) == [
        "no project with a long-prompt rule mismatch"
    ]


def test_an_own_model_rule_wider_than_the_plain_one_is_p1(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    world.customer_model_rule(world.plain, "1.50000000")
    add_rule(
        factory,
        PricingScope.GLOBAL_PROVIDER_MODEL,
        multiplier="7.50000000",
        provider_id=world.provider,
        model_id=world.long,
    )

    assert member(factory) == p1(1)


def test_no_rule_for_either_code_is_p1(factory) -> None:
    provider = add_provider(factory)
    add_model(factory, provider, PLAIN)
    add_model(factory, provider, LONG)
    _, _, project = add_project(factory)

    assert member(factory) == p1(1)
    assert long_prompt_rules.report_lines(report(factory)) == [
        f"{project} 2026-12-27T04:00:00Z {PLAIN} none {LONG} none"
    ]


# --- which projects are checked -------------------------------------------------------


def test_only_projects_with_an_active_key_are_checked(factory) -> None:
    world = World(factory, global_multiplier="1.20000000")
    revoked_tenant, _, _ = add_project(factory, key=AiClientKeyStatus.REVOKED)
    keyless_tenant, _, _ = add_project(factory, key=None)
    for tenant_id in (revoked_tenant, keyless_tenant):
        add_rule(
            factory,
            PricingScope.CUSTOMER_PROVIDER_MODEL,
            multiplier="1.50000000",
            tenant_id=tenant_id,
            provider_id=world.provider,
            model_id=world.plain,
        )
    assert member(factory) == AlertResult(AlertLevel.OK, OK_SUMMARY)

    world.customer_model_rule(world.plain, "1.50000000")
    second_tenant, _, _ = add_project(factory)
    add_rule(
        factory,
        PricingScope.CUSTOMER_PROVIDER_MODEL,
        multiplier="1.60000000",
        tenant_id=second_tenant,
        provider_id=world.provider,
        model_id=world.plain,
    )

    result = member(factory)
    assert result == p1(2)
    # The summary carries the count only: no tenant, no project, no amount.
    assert world.project_public_id not in result.summary
    assert "1.5" not in result.summary


# --- the catalog ---------------------------------------------------------------------


def test_a_missing_long_prompt_model_is_ok_and_says_so(factory) -> None:
    provider = add_provider(factory)
    add_model(factory, provider, PLAIN)
    add_project(factory)

    expected = f"{LONG} not in catalog; {OK_SUMMARY}"
    assert member(factory) == AlertResult(AlertLevel.OK, expected)
    assert long_prompt_rules.report_lines(report(factory)) == [
        f"{LONG} not in catalog; no project with a long-prompt rule mismatch"
    ]


def test_a_missing_plain_model_is_ok_and_says_so(factory) -> None:
    provider = add_provider(factory)
    add_model(factory, provider, LONG)
    add_project(factory)

    assert member(factory) == AlertResult(AlertLevel.OK, f"{PLAIN} not in catalog; {OK_SUMMARY}")


def test_a_model_under_another_provider_does_not_count(factory) -> None:
    other = add_provider(factory, "other-provider")
    add_model(factory, other, PLAIN)
    add_model(factory, other, LONG)
    add_project(factory)

    expected = f"{PLAIN} not in catalog; {LONG} not in catalog; {OK_SUMMARY}"
    assert member(factory) == AlertResult(AlertLevel.OK, expected)


def test_a_long_prompt_code_that_is_only_a_live_alias_is_p1_for_every_project(factory) -> None:
    provider = add_provider(factory)
    plain = add_model(factory, provider, PLAIN)
    add_rule(factory, PricingScope.GLOBAL, multiplier="1.20000000")
    add_alias(factory, provider, plain, LONG)
    _, _, first = add_project(factory)
    _, _, second = add_project(factory)

    assert member(factory) == AlertResult(
        AlertLevel.P1, f"{LONG} is an alias; 2 projects with a long-prompt rule mismatch"
    )
    lines = long_prompt_rules.report_lines(report(factory))
    assert len(lines) == 2
    assert all(line.endswith(f"alias-of {PLAIN}") for line in lines)
    assert {line.split()[0] for line in lines} == {first, second}


def test_an_alias_is_p1_even_without_the_plain_model(factory) -> None:
    provider = add_provider(factory)
    other = add_model(factory, provider, "claude-other")
    add_alias(factory, provider, other, LONG)
    add_project(factory)

    assert member(factory) == AlertResult(
        AlertLevel.P1,
        f"{PLAIN} not in catalog; {LONG} is an alias; 1 project with a long-prompt rule mismatch",
    )


def test_a_future_alias_is_not_looked_at(factory) -> None:
    provider = add_provider(factory)
    plain = add_model(factory, provider, PLAIN)
    add_alias(factory, provider, plain, LONG, effective_from=NOW + DAY)
    add_project(factory)

    assert member(factory) == AlertResult(AlertLevel.OK, f"{LONG} not in catalog; {OK_SUMMARY}")


def test_a_retired_model_counts_as_built(factory) -> None:
    provider = add_provider(factory)
    add_model(factory, provider, PLAIN)
    add_model(factory, provider, LONG, status=CatalogStatus.RETIRED)
    add_rule(factory, PricingScope.GLOBAL)
    add_project(factory)

    assert member(factory) == p1(1)


# --- plain reads only -------------------------------------------------------------------


def test_the_check_makes_no_locking_read_and_takes_no_rule_lock(factory, monkeypatch) -> None:
    world = World(factory, global_multiplier="1.20000000")
    world.customer_model_rule(world.plain, "1.50000000")
    world.customer_model_rule(world.long, "7.50000000", effective_from=NOW + DAY)

    def no_lock(*_args: object, **_options: object) -> None:
        raise AssertionError("the check took the pricing rule lock")

    monkeypatch.setattr(rule_repository, "lock_pricing_rules_shared", no_lock)
    monkeypatch.setattr(rule_repository, "lock_pricing_rules", no_lock)
    # One `(locking?, SQL)` per statement, in order. SQLite renders no lock clause, so the
    # statement objects are inspected instead of the SQL text.
    seen: list[tuple[bool, str]] = []

    def record(state: ORMExecuteState) -> None:
        locking = getattr(state.statement, "_for_update_arg", None) is not None
        seen.append((locking, str(state.statement)))

    with factory() as session:
        event.listen(session, "do_orm_execute", record)
        result = alerts.long_prompt_rules(session, AlertContext(now=NOW, currencies=("USD",)))
        assert not session.new and not session.dirty and not session.deleted
        checked = list(seen)
        # The recorder does see the default, locking resolution of the billing path.
        rule_repository.resolve_pricing_rule(
            session, world.tenant, world.project, world.provider, world.plain, NOW
        )
        billing = seen[len(checked) :]

    assert result.level is AlertLevel.P1
    assert any("pricing_rules" in text for _, text in checked)
    assert not [text for locking, text in checked if locking]
    assert billing and all(locking for locking, _ in billing)


# --- the command ------------------------------------------------------------------------


@pytest.fixture
def file_factory(tmp_path: Path, monkeypatch) -> Iterator[sessionmaker[Session]]:
    """A SQLite file the command opens through its own engine."""
    url = f"sqlite+pysqlite:///{(tmp_path / 'billing.sqlite').as_posix()}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(cli, "create_database_engine", lambda _settings: create_engine(url))
    yield create_session_factory(engine)
    engine.dispose()


def _counts(factory: sessionmaker[Session]) -> tuple[int, int]:
    with factory() as session:
        rules = session.execute(select(func.count()).select_from(PricingRule)).scalar_one()
        audits = session.execute(select(func.count()).select_from(AuditLog)).scalar_one()
    return int(rules), int(audits)


def test_the_command_exits_zero_without_a_mismatch(file_factory, capsys) -> None:
    World(file_factory, global_multiplier="1.20000000")
    before = _counts(file_factory)

    assert cli.main(["ai-long-prompt-rules"]) == 0

    captured = capsys.readouterr()
    assert captured.out == "no project with a long-prompt rule mismatch\n"
    assert _counts(file_factory) == before


def test_the_command_says_when_a_model_is_not_built(file_factory, capsys) -> None:
    provider = add_provider(file_factory)
    add_model(file_factory, provider, PLAIN)

    assert cli.main(["ai-long-prompt-rules"]) == 0

    assert capsys.readouterr().out == (
        f"{LONG} not in catalog; no project with a long-prompt rule mismatch\n"
    )


def test_the_command_exits_one_and_lists_the_projects(file_factory, capsys) -> None:
    world = World(file_factory, global_multiplier=None)
    plain_rule = world.customer_model_rule(world.plain, "1.50000000")
    before = _counts(file_factory)

    assert cli.main(["ai-long-prompt-rules"]) == 1

    [line] = capsys.readouterr().out.splitlines()
    fields = line.split()
    assert fields[0] == world.project_public_id
    assert fields[2:] == [
        PLAIN,
        plain_rule,
        "CUSTOMER_PROVIDER_MODEL",
        LONG,
        world.global_rule,
        "GLOBAL",
    ]
    assert _counts(file_factory) == before


def test_the_command_exits_two_when_the_database_cannot_be_read(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    url = f"sqlite+pysqlite:///{(tmp_path / 'empty.sqlite').as_posix()}"
    monkeypatch.setattr(cli, "create_database_engine", lambda _settings: create_engine(url))

    assert cli.main(["ai-long-prompt-rules"]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Database error (OperationalError)")
