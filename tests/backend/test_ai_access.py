"""Authentication and model resolution as two separate calls (设计闸门 #911 v7 §2.5).

标准接口先验密钥、查状态，再读请求体、查模型；两步各自开只读会话。现有接口的
`resolve_access` 复用同一套判断，仍是一次只读事务。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from sqlalchemy import Engine, create_engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai_api.access import (
    AccessDecision,
    AuthenticationFailed,
    ModelNotAllowed,
    Principal,
    ServiceBlocked,
    authenticate,
    resolve_access,
    resolve_model,
)
from app.ai_api.database import create_ai_session_factory
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider, CatalogStatus
from app.models.base import Base
from app.models.tenancy import AccountStatus, BillingStatus, IntegrationStatus, Project, Tenant

MODEL = "claude-model-l"
HAIKU = "claude-haiku-5-5"
LONG_PROMPT = "claude-haiku-5-5:over-100k"
TENANT_A = ("aic_tenant_a", "token-tenant-a")
TENANT_B = ("aic_tenant_b", "token-tenant-b")
REVOKED = ("aic_tenant_a_revoked", "token-tenant-a-revoked")
CATALOG_TABLES = ("ai_providers", "ai_models", "ai_model_aliases")


@dataclass(frozen=True)
class Party:
    tenant_id: int
    project_id: int
    tenant_public_id: str
    project_public_id: str

    def principal(self) -> Principal:
        return Principal(
            self.tenant_id, self.project_id, self.tenant_public_id, self.project_public_id
        )


@dataclass
class Store:
    engine: Engine
    factory: sessionmaker[Session]
    a: Party
    b: Party
    statements: list[str]
    sessions: int = 0

    def counting_factory(self) -> sessionmaker[Session]:
        def open_session() -> Session:
            self.sessions += 1
            return self.factory()

        return open_session  # type: ignore[return-value]

    def catalog_statements(self) -> list[str]:
        return [
            statement
            for statement in self.statements
            if any(table in statement.lower() for table in CATALOG_TABLES)
        ]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _party(session: Session, name: str, now: dt.datetime) -> Party:
    tenant = Tenant(
        public_id=str(uuid.uuid4()),
        company_name=f"AI access {name}",
        email=f"ai-access-{name}@example.com",
        billing_status=BillingStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    session.add(tenant)
    session.flush()
    project = Project(
        public_id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        name=f"AI access {name}",
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    session.flush()
    return Party(tenant.id, project.id, tenant.public_id, project.public_id)


def _key(
    session: Session, party: Party, key: tuple[str, str], now: dt.datetime, *, revoked: bool = False
) -> None:
    session.add(
        AiClientKey(
            tenant_id=party.tenant_id,
            project_id=party.project_id,
            client_id=key[0],
            token_sha256=hashlib.sha256(key[1].encode()).hexdigest(),
            status=AiClientKeyStatus.REVOKED if revoked else AiClientKeyStatus.ACTIVE,
            created_at=now,
            revoked_at=now if revoked else None,
        )
    )


def _model(
    session: Session,
    provider: AiProvider,
    code: str,
    now: dt.datetime,
    status: CatalogStatus = CatalogStatus.ACTIVE,
) -> AiModel:
    model = AiModel(
        public_id=str(uuid.uuid4()),
        provider_id=provider.id,
        code=code,
        display_name=code,
        status=status,
        created_at=now,
        updated_at=now,
    )
    session.add(model)
    session.flush()
    return model


def _alias(
    session: Session,
    provider: AiProvider,
    model: AiModel,
    alias: str,
    now: dt.datetime,
    effective_to: dt.datetime | None = None,
) -> None:
    session.add(
        AiModelAlias(
            public_id=str(uuid.uuid4()),
            provider_id=provider.id,
            model_id=model.id,
            alias=alias,
            effective_from=None,
            effective_to=effective_to,
            created_at=now - dt.timedelta(days=1),
            closed_at=effective_to,
        )
    )


def _seed(factory: sessionmaker[Session]) -> tuple[Party, Party]:
    now = _now()
    with factory.begin() as session:
        provider = AiProvider(
            public_id=str(uuid.uuid4()),
            code="anthropic",
            display_name="Anthropic",
            status=CatalogStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        session.add(provider)
        session.flush()
        model = _model(session, provider, MODEL, now)
        _model(session, provider, "claude-retired", now, CatalogStatus.RETIRED)
        # claude-x 此刻生效；claude-old 一小时前已截止。
        _alias(session, provider, model, "claude-x", now)
        _alias(session, provider, model, "claude-old", now, now - dt.timedelta(hours=1))
        # 只供计价的代码：直接建成模型、经别名指向它、以及被当成普通模型的别名。
        long_prompt = _model(session, provider, LONG_PROMPT, now)
        _alias(session, provider, long_prompt, "claude-long-alias", now)
        haiku = _model(session, provider, HAIKU, now)
        _alias(session, provider, haiku, "claude-haiku-latest", now)
        a = _party(session, "a", now)
        b = _party(session, "b", now)
        _key(session, a, TENANT_A, now)
        _key(session, a, REVOKED, now, revoked=True)
        _key(session, b, TENANT_B, now)
    return a, b


@pytest.fixture
def store() -> Iterator[Store]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = create_ai_session_factory(engine)
    a, b = _seed(factory)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield Store(engine, factory, a, b, statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)
        engine.dispose()


def _block_tenant_a(store: Store) -> None:
    with store.factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == store.a.tenant_id)
            .values(account_status=AccountStatus.DISABLED)
        )
    store.statements.clear()


# --- authenticate：只鉴权与判断状态，不需要模型名 ---


def test_authenticate_returns_internal_and_public_ids_without_a_model(store: Store) -> None:
    factory = store.counting_factory()

    assert authenticate(factory, client_id=TENANT_A[0], token=TENANT_A[1]) == store.a.principal()
    assert authenticate(factory, client_id=TENANT_B[0], token=TENANT_B[1]) == store.b.principal()

    assert store.sessions == 2
    assert store.catalog_statements() == []


@pytest.mark.parametrize(
    ("client_id", "token"),
    [
        (None, TENANT_A[1]),
        ("", TENANT_A[1]),
        (TENANT_A[0], None),
        (TENANT_A[0], ""),
        (TENANT_A[0], "token-wrong"),
        (TENANT_A[0], TENANT_B[1]),
        (TENANT_B[0], TENANT_A[1]),
        REVOKED,
        ("aic_unknown", TENANT_A[1]),
    ],
    ids=[
        "no_client_id",
        "empty_client_id",
        "no_token",
        "empty_token",
        "wrong_token",
        "other_tenants_token",
        "other_tenants_client_id",
        "revoked",
        "unknown_client",
    ],
)
def test_authentication_failures_never_reach_the_catalog(
    store: Store, client_id: str | None, token: str | None
) -> None:
    with pytest.raises(AuthenticationFailed):
        authenticate(store.factory, client_id=client_id, token=token)

    assert store.catalog_statements() == []


def test_authenticate_takes_the_raw_key_not_a_bearer_header(store: Store) -> None:
    with pytest.raises(AuthenticationFailed):
        authenticate(store.factory, client_id=TENANT_A[0], token=f"Bearer {TENANT_A[1]}")


@pytest.mark.parametrize(
    ("tenant_values", "project_values"),
    [
        ({"account_status": AccountStatus.DISABLED}, {}),
        ({}, {"integration_status": IntegrationStatus.DISABLED}),
    ],
    ids=["account_disabled", "project_disabled"],
)
def test_a_blocked_project_is_reported_by_authenticate(
    store: Store, tenant_values: dict[str, object], project_values: dict[str, object]
) -> None:
    with store.factory.begin() as session:
        if tenant_values:
            session.execute(
                update(Tenant).where(Tenant.id == store.a.tenant_id).values(**tenant_values)
            )
        if project_values:
            session.execute(
                update(Project).where(Project.id == store.a.project_id).values(**project_values)
            )
    store.statements.clear()

    with pytest.raises(ServiceBlocked):
        authenticate(store.factory, client_id=TENANT_A[0], token=TENANT_A[1])
    assert store.catalog_statements() == []
    # 别的租户不受影响。
    assert (
        authenticate(store.factory, client_id=TENANT_B[0], token=TENANT_B[1]) == store.b.principal()
    )


def test_authenticate_does_not_depend_on_the_catalog(store: Store) -> None:
    with store.factory.begin() as session:
        session.execute(update(AiProvider).values(status=CatalogStatus.RETIRED))

    assert (
        authenticate(store.factory, client_id=TENANT_A[0], token=TENANT_A[1]) == store.a.principal()
    )


# --- resolve_model：只在目录里解析模型名 ---


@pytest.mark.parametrize(
    ("model", "code"),
    [(MODEL, MODEL), ("claude-x", MODEL), (HAIKU, HAIKU), ("claude-haiku-latest", HAIKU)],
    ids=["direct", "alias", "haiku", "haiku-alias"],
)
def test_resolve_model_returns_the_catalog_code(store: Store, model: str, code: str) -> None:
    factory = store.counting_factory()

    assert resolve_model(factory, model) == code
    assert store.sessions == 1


@pytest.mark.parametrize(
    "model",
    ["claude-retired", "claude-unknown", "claude-old", LONG_PROMPT, "claude-long-alias"],
    ids=["retired", "unknown", "expired-alias", "billing-only-code", "alias-to-billing-only"],
)
def test_resolve_model_rejects_what_the_catalog_does_not_allow(store: Store, model: str) -> None:
    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, model)


def test_a_billing_only_code_is_rejected_even_as_an_alias(store: Store) -> None:
    now = _now()
    with store.factory.begin() as session:
        provider = session.scalar(select(AiProvider).where(AiProvider.code == "anthropic"))
        model = session.scalar(select(AiModel).where(AiModel.code == MODEL))
        # 直接匹配落空，只剩别名这一条路。
        session.execute(
            update(AiModel).where(AiModel.code == LONG_PROMPT).values(status=CatalogStatus.RETIRED)
        )
        _alias(session, provider, model, LONG_PROMPT, now)

    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, LONG_PROMPT)


def test_a_retired_provider_allows_no_model(store: Store) -> None:
    with store.factory.begin() as session:
        session.execute(update(AiProvider).values(status=CatalogStatus.RETIRED))

    for model in (MODEL, "claude-x"):
        with pytest.raises(ModelNotAllowed):
            resolve_model(store.factory, model)


def test_resolve_model_never_reports_authentication_or_status(store: Store) -> None:
    _block_tenant_a(store)
    with store.factory.begin() as session:
        session.execute(
            update(AiClientKey)
            .where(AiClientKey.status == AiClientKeyStatus.ACTIVE)
            .values(status=AiClientKeyStatus.REVOKED, revoked_at=_now())
        )
    store.statements.clear()

    assert resolve_model(store.factory, MODEL) == MODEL
    assert not any("ai_client_keys" in statement.lower() for statement in store.statements)


# --- resolve_access：复用同一套判断，仍是一次只读事务 ---


def test_resolve_access_still_decides_in_one_session(store: Store) -> None:
    factory = store.counting_factory()

    decision = resolve_access(
        factory, client_id=TENANT_A[0], authorization=f"Bearer {TENANT_A[1]}", model="claude-x"
    )

    assert decision == AccessDecision(
        store.a.tenant_id,
        store.a.project_id,
        store.a.tenant_public_id,
        store.a.project_public_id,
        MODEL,
    )
    assert store.sessions == 1
    # 先查密钥，后查目录。
    first_catalog = store.statements.index(store.catalog_statements()[0])
    first_key = next(
        index
        for index, statement in enumerate(store.statements)
        if "ai_client_keys" in statement.lower()
    )
    assert first_key < first_catalog


@pytest.mark.parametrize(
    ("authorization", "model", "error"),
    [
        (f"Bearer {TENANT_B[1]}", MODEL, AuthenticationFailed),
        (TENANT_A[1], MODEL, AuthenticationFailed),
        (f"Bearer {TENANT_A[1]}", "claude-unknown", ModelNotAllowed),
        (f"Bearer {TENANT_A[1]}", LONG_PROMPT, ModelNotAllowed),
    ],
    ids=["wrong_token", "not_bearer", "unknown_model", "billing_only"],
)
def test_resolve_access_reports_the_same_failures(
    store: Store, authorization: str, model: str, error: type[Exception]
) -> None:
    with pytest.raises(error):
        resolve_access(
            store.factory, client_id=TENANT_A[0], authorization=authorization, model=model
        )
    if error is AuthenticationFailed:
        assert store.catalog_statements() == []


# --- 供应商作为参数（设计闸门 #927 v3 §2.5）：一个地址不能调另一家的模型 ---

TRANSCRIBE = "gpt-transcribe"


def _seed_openai(store: Store) -> None:
    now = _now()
    with store.factory.begin() as session:
        provider = AiProvider(
            public_id=str(uuid.uuid4()),
            code="openai",
            display_name="OpenAI",
            status=CatalogStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        session.add(provider)
        session.flush()
        model = _model(session, provider, TRANSCRIBE, now)
        _alias(session, provider, model, "gpt-transcribe-latest", now)
        _model(session, provider, "gpt-retired", now, CatalogStatus.RETIRED)
    store.statements.clear()


@pytest.mark.parametrize("model", [TRANSCRIBE, "gpt-transcribe-latest"], ids=["direct", "alias"])
def test_resolve_model_finds_an_openai_model_under_openai(store: Store, model: str) -> None:
    _seed_openai(store)
    factory = store.counting_factory()

    assert resolve_model(factory, model, "openai") == TRANSCRIBE
    assert resolve_model(factory, model, provider="openai") == TRANSCRIBE
    assert store.sessions == 2


@pytest.mark.parametrize("model", [TRANSCRIBE, "gpt-transcribe-latest"], ids=["direct", "alias"])
def test_the_anthropic_lookup_never_finds_an_openai_model(store: Store, model: str) -> None:
    _seed_openai(store)

    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, model)
    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, model, "anthropic")


@pytest.mark.parametrize(
    "model",
    [MODEL, "claude-x", HAIKU, "claude-haiku-latest"],
    ids=["direct", "alias", "haiku", "haiku-alias"],
)
def test_the_openai_lookup_never_finds_an_anthropic_model(store: Store, model: str) -> None:
    _seed_openai(store)

    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, model, "openai")
    # The default is still Anthropic.
    assert resolve_model(store.factory, model) == resolve_model(store.factory, model, "anthropic")


@pytest.mark.parametrize("model", ["gpt-retired", "gpt-unknown"])
def test_the_openai_lookup_follows_the_same_catalog_rules(store: Store, model: str) -> None:
    _seed_openai(store)

    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, model, "openai")


def test_a_retired_openai_provider_allows_no_model_and_leaves_anthropic_alone(store: Store) -> None:
    _seed_openai(store)
    with store.factory.begin() as session:
        session.execute(
            update(AiProvider)
            .where(AiProvider.code == "openai")
            .values(status=CatalogStatus.RETIRED)
        )

    for model in (TRANSCRIBE, "gpt-transcribe-latest"):
        with pytest.raises(ModelNotAllowed):
            resolve_model(store.factory, model, "openai")
    assert resolve_model(store.factory, MODEL) == MODEL


def test_a_retired_anthropic_provider_leaves_openai_alone(store: Store) -> None:
    _seed_openai(store)
    with store.factory.begin() as session:
        session.execute(
            update(AiProvider)
            .where(AiProvider.code == "anthropic")
            .values(status=CatalogStatus.RETIRED)
        )

    with pytest.raises(ModelNotAllowed):
        resolve_model(store.factory, MODEL)
    assert resolve_model(store.factory, TRANSCRIBE, "openai") == TRANSCRIBE


def test_an_unknown_provider_allows_no_model(store: Store) -> None:
    _seed_openai(store)

    for model in (MODEL, TRANSCRIBE):
        with pytest.raises(ModelNotAllowed):
            resolve_model(store.factory, model, "unknown")


def test_resolve_access_still_looks_only_at_anthropic(store: Store) -> None:
    _seed_openai(store)

    with pytest.raises(ModelNotAllowed):
        resolve_access(
            store.factory,
            client_id=TENANT_A[0],
            authorization=f"Bearer {TENANT_A[1]}",
            model=TRANSCRIBE,
        )
    assert (
        resolve_access(
            store.factory,
            client_id=TENANT_A[0],
            authorization=f"Bearer {TENANT_A[1]}",
            model=MODEL,
        ).model_code
        == MODEL
    )


def test_resolve_access_reports_blocked_before_the_model(store: Store) -> None:
    _block_tenant_a(store)

    with pytest.raises(ServiceBlocked):
        resolve_access(
            store.factory,
            client_id=TENANT_A[0],
            authorization=f"Bearer {TENANT_A[1]}",
            model="claude-unknown",
        )
    assert store.catalog_statements() == []
