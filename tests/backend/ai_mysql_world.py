"""The AI-module MySQL worlds shared by delivery, ops and billing tests (registered in conftest).

不以 `test_` 开头，pytest 不会把它当用例收集。conftest.py 导入它时还没执行
`pytest_configure`（那里给每个 xdist worker 换库名），所以库地址必须在 fixture 里读，
不能在模块顶层读；test_usage_billing 在模块顶层读库地址，所以也只在 fixture 里导入。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app.ai_api import client_rules, delivery
from app.ai_api.anthropic_provider import send_message
from app.ai_api.database import AiDatabaseExecutor, create_ai_session_factory
from app.ai_api.held import HeldBuffer
from app.ai_api.large_requests import LargeRequestSlots
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.ai_api.outbox import AiUsageOutbox
from app.ai_api.provider import AnthropicProvider
from app.ai_api.routes import AiRuntime
from app.core.config import Settings, get_settings
from app.core.crypto import encrypt_secret, load_keyring
from app.main import create_app
from app.models.ai_catalog import AiModel
from app.models.integration import IntegrationCredential
from app.models.tenancy import Project, Tenant
from app.models.usage import UsageEvent
from app.models.wallet import ReferenceType, TransactionType, WalletTransaction
from app.repositories import wallet as wallet_repository
from app.schemas.provider_prices import ComponentInput
from app.services import ai_catalog, provider_prices, usage_billing
from app.services.auth import RequestContext
from app.services.integration_auth import credential_aad
from app.services.usage_billing import SweepResult


@dataclass(frozen=True)
class World:
    factory: sessionmaker[Session]
    tenant_id: int
    project_id: int
    tenant_public_id: str
    project_public_id: str


@pytest.fixture
def mysql_world(monkeypatch) -> Iterator[World]:
    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; these cases need real MySQL")
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    get_settings.cache_clear()
    engine = create_engine(url, pool_size=6, max_overflow=2)
    factory = create_ai_session_factory(engine)
    now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    with factory.begin() as session:
        tenant_public_id = str(uuid.uuid4())
        project_public_id = str(uuid.uuid4())
        tenant = Tenant(
            public_id=tenant_public_id,
            company_name="AI delivery",
            email="delivery@example.com",
            created_at=now,
            updated_at=now,
        )
        session.add(tenant)
        session.flush()
        project = Project(
            public_id=project_public_id,
            tenant_id=tenant.id,
            name="AI delivery",
            created_at=now,
            updated_at=now,
        )
        session.add(project)
        session.flush()
        world = World(factory, tenant.id, project.id, tenant_public_id, project_public_id)
    try:
        yield world
    finally:
        with engine.begin() as connection:
            connection.execute(
                delete(AiUsageOutbox).where(AiUsageOutbox.tenant_id == world.tenant_id)
            )
            connection.execute(delete(UsageEvent).where(UsageEvent.tenant_id == world.tenant_id))
            connection.execute(
                delete(IntegrationCredential).where(
                    IntegrationCredential.tenant_id == world.tenant_id
                )
            )
            connection.execute(delete(Project).where(Project.id == world.project_id))
            connection.execute(delete(Tenant).where(Tenant.id == world.tenant_id))
        engine.dispose()


# --- 从标准接口到账本（设计闸门 #911 v7 §7 的计费各行，AIH-TASK-284） ---

HAIKU = "claude-haiku-5-5"
HAIKU_ALIAS = "claude-haiku-latest"
HAIKU_DATED = "claude-haiku-5-5-20261201"
LONG_PROMPT = "claude-haiku-5-5:over-100k"
STANDARD_PATH = "/anthropic/v1/messages"
LEGACY_PATH = "/v1/messages"
FEATURE = "customer_service.reply"
LEGACY_FEATURE = "crm.contact_summary"
# 虚构的 USD 供应商价，每 1 000 token；长提示代码每一项都是普通价的 5 倍（§2.4）。
HAIKU_RATES = {
    "LLM_INPUT_TOKEN": "0.0625",
    "LLM_OUTPUT_TOKEN": "0.25",
    "LLM_CACHE_WRITE_TOKEN": "0.125",
    "LLM_CACHE_READ_TOKEN": "0.0125",
}
LONG_PROMPT_RATES = {
    "LLM_INPUT_TOKEN": "0.3125",
    "LLM_OUTPUT_TOKEN": "1.25",
    "LLM_CACHE_WRITE_TOKEN": "0.625",
    "LLM_CACHE_READ_TOKEN": "0.0625",
}
FX_RATE = Decimal("4.5")
MARKUP = Decimal("2")
PER_THOUSAND = "1000"
SMALL_USAGE = {
    "input_tokens": 10,
    "output_tokens": 4,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
}
_MASTER_KEY = "1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
_CONTEXT = RequestContext(ip_address="203.0.113.9", user_agent="ai-billing-test")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def reply_bytes(model: str, usage: Mapping[str, int]) -> bytes:
    """A complete Anthropic message, as the mocked provider answers both interfaces."""
    return json.dumps(
        {
            "id": "msg_billing",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "answer"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": dict(usage),
        }
    ).encode()


@dataclass(frozen=True)
class Caller:
    """A customer's project: its AI key (client id, token), signing credential and wallet."""

    tenancy: Any
    key: tuple[str, str]

    @property
    def tenant_id(self) -> int:
        return self.tenancy.id

    @property
    def project_id(self) -> int:
        return self.tenancy.project_id

    @property
    def tenant_public_id(self) -> str:
        return self.tenancy.public_id

    @property
    def project_public_id(self) -> str:
        return self.tenancy.project_public_id


class BillingHub:
    """The app with both interfaces and ingestion, the outbox delivery and the billing worker.

    全部是真实代码，库是 MySQL；只有 Anthropic 在 transport 层造假（`respond`），
    它记下每一次请求。投递照 test_ai_delivery.py 的做法：真实的 `deliver_due` 认领、
    解密签名凭据，再由 `_send` 签名后经进程内的摄取端点送进去。
    """

    def __init__(
        self,
        billing: Any,
        ai_factory: sessionmaker[Session],
        settings: Settings,
        client: TestClient,
    ) -> None:
        self.billing = billing
        self.ai_factory = ai_factory
        self.settings = settings
        self.client = client
        self.provider_requests: list[httpx2.Request] = []
        self.receipts: list[tuple[int, str | None]] = []
        self.usage: Mapping[str, int] = SMALL_USAGE
        self.reply_model = HAIKU_DATED
        self.respond: Callable[[httpx2.Request], httpx2.Response] = self.reply
        self._last = dt.datetime.min

    # -- catalog and customers --

    def _model(self, code: str, *aliases: str) -> str:
        billing = self.billing
        model = ai_catalog.create_model(
            billing.factory,
            actor=billing.admin,
            provider_id=billing.provider.id,
            code=code,
            display_name=code,
            context=_CONTEXT,
            clock=billing.clock,
        )
        for alias in aliases:
            ai_catalog.map_alias(
                billing.factory,
                actor=billing.admin,
                provider_id=billing.provider.id,
                alias=alias,
                model_id=model.id,
                context=_CONTEXT,
                clock=billing.clock,
            )
        return model.id

    def _price(self, model_id: str, rates: Mapping[str, str]) -> None:
        billing = self.billing
        components = [
            ComponentInput.model_validate(
                {"component_code": code, "unit_quantity": PER_THOUSAND, "rate_amount": rate}
            )
            for code, rate in rates.items()
        ]
        draft = provider_prices.create_draft(
            billing.factory,
            actor=billing.admin,
            provider_id=billing.provider.id,
            model_id=model_id,
            source_currency="USD",
            source_reference="Fictional price page",
            components=components,
            context=_CONTEXT,
            clock=billing.clock,
        )
        provider_prices.publish(
            billing.factory,
            actor=billing.admin,
            price_version_id=draft.id,
            effective_from=None,
            context=_CONTEXT,
            clock=billing.clock,
        )

    def publish_catalog(self) -> None:
        """Haiku 5.5 with an alias and a dated name, its USD price, the rate, a global MARKUP."""
        self._price(self._model(HAIKU, HAIKU_ALIAS, HAIKU_DATED), HAIKU_RATES)
        self.billing.fx(rate=str(FX_RATE))
        self.billing.rule(multiplier=str(MARKUP))

    def add_long_prompt_model(self) -> None:
        """What §2.4 asks the admin to do: the long-prompt code as a model with its own price."""
        self._price(self._model(LONG_PROMPT), LONG_PROMPT_RATES)

    def caller(self, name: str, opening: str | Decimal | None = "1000") -> Caller:
        """A new PREPAID customer and project with an AI key; funded unless `opening` is None."""
        tenancy = self.billing.tenant(name)
        number = uuid.uuid4().hex
        key = (f"aic_billing_{number[:16]}", f"token-billing-{number}")
        with self.billing.factory.begin() as session:
            credential = session.get(IntegrationCredential, tenancy.credential_id)
            assert credential is not None
            credential.encrypted_secret, credential.encryption_key_version = encrypt_secret(
                load_keyring(self.settings),
                f"sk_billing_{number}",
                associated_data=credential_aad(credential.public_api_key, credential.key_version),
            )
            session.add(
                AiClientKey(
                    tenant_id=tenancy.id,
                    project_id=tenancy.project_id,
                    client_id=key[0],
                    token_sha256=hashlib.sha256(key[1].encode()).hexdigest(),
                    status=AiClientKeyStatus.ACTIVE,
                    created_at=_now(),
                    revoked_at=None,
                )
            )
        if opening is not None:
            self.billing.fund(tenancy, opening)
        return Caller(tenancy, key)

    def top_up(self, caller: Caller, amount: str | Decimal) -> None:
        with self.billing.factory() as session:
            wallet_repository.post_transaction(
                session,
                tenant_id=caller.tenant_id,
                transaction_type=TransactionType.ADJUSTMENT_CREDIT,
                amount=Decimal(amount),
                reference_type=ReferenceType.ADMIN_ADJUSTMENT,
                reference_id=f"top-up-{uuid.uuid4().hex[:16]}",
                now=self._moment(),
                created_by=self.billing.admin.id,
                description="Fictional top-up for a billing test",
                actor_role="ADMIN",
            )
            session.commit()

    # -- calling --

    def reply(self, request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=reply_bytes(self.reply_model, self.usage))

    async def transport(self, request: httpx2.Request) -> httpx2.Response:
        self.provider_requests.append(request)
        return self.respond(request)

    @property
    def provider_calls(self) -> int:
        return len(self.provider_requests)

    def forwarded_models(self) -> list[str]:
        return [json.loads(request.content)["model"] for request in self.provider_requests]

    def post(
        self,
        caller: Caller,
        *,
        model: str = HAIKU,
        feature: str = FEATURE,
        headers: Mapping[str, str] | None = None,
    ):
        """`POST /anthropic/v1/messages` with the headers §2.2 asks a product to send."""
        merged = {
            "X-Api-Key": caller.key[1],
            "X-Acuven-Client-Id": caller.key[0],
            "anthropic-version": "2023-06-01",
            "X-Acuven-Feature": feature,
            **(headers or {}),
        }
        body = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
        return self.client.post(STANDARD_PATH, headers=merged, content=json.dumps(body).encode())

    def post_legacy(self, caller: Caller, *, model: str = HAIKU, feature: str = LEGACY_FEATURE):
        """The existing `POST /v1/messages` with the same key."""
        return self.client.post(
            LEGACY_PATH,
            headers={
                "X-Acuven-Client-Id": caller.key[0],
                "Authorization": f"Bearer {caller.key[1]}",
            },
            json={
                "feature": feature,
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 16,
            },
        )

    # -- delivery and billing --

    def _send(self, row, credential, secret, _endpoint) -> tuple[int, bytes]:
        """Sign like `delivery._request`, but post through the in-process ingestion endpoint."""
        body = row.payload_json.encode()
        headers = client_rules.signed_headers(
            credential.public_api_key,
            credential.key_version,
            secret,
            body,
            timestamp=str(int(dt.datetime.now(dt.UTC).timestamp())),
            attempt_id=client_rules.new_ulid(),
        )
        response = self.client.post(client_rules.INGEST_PATH, content=body, headers=headers)
        self.receipts.append((response.status_code, response.json().get("data", {}).get("status")))
        return response.status_code, response.content

    def outbox(self) -> list[AiUsageOutbox]:
        with self.ai_factory() as session:
            return list(session.scalars(select(AiUsageOutbox).order_by(AiUsageOutbox.id)))

    def deliver(self) -> list[tuple[int, str | None]]:
        """Run the real delivery once; the ingestion receipts of this run."""
        start = len(self.receipts)
        delivery.deliver_due(self.ai_factory, self.settings, send=self._send)
        return self.receipts[start:]

    def _moment(self) -> dt.datetime:
        # 比墙钟晚 2 秒，刚写下的事件一定已到期（occurred_at ≤ 计费时刻）。单调递增，
        # 扣款与充值的账本时刻不倒退。
        moment = max(_now() + dt.timedelta(seconds=2), self._last + dt.timedelta(seconds=1))
        self._last = moment
        return moment

    def bill(self) -> SweepResult:
        moment = self._moment()
        return usage_billing.bill_pending_events(
            self.billing.factory, lease_seconds=120, max_attempts=10, clock=lambda: moment
        )

    # -- reading back --

    def events(self, caller: Caller) -> list[UsageEvent]:
        statement = (
            select(UsageEvent)
            .where(UsageEvent.tenant_id == caller.tenant_id)
            .order_by(UsageEvent.id)
        )
        with self.billing.factory() as session:
            rows = list(session.scalars(statement))
            session.expunge_all()
            return rows

    def ledger(self, caller: Caller) -> list[WalletTransaction]:
        return self.billing.usage_rows(caller.tenancy)

    def balance(self, caller: Caller) -> Decimal:
        return self.billing.balance(caller.tenancy)

    def tenant(self, caller: Caller) -> Tenant:
        return self.billing.tenant_row(caller.tenancy)

    def model_row_id(self, code: str) -> int:
        with self.billing.factory() as session:
            return int(session.scalars(select(AiModel.id).where(AiModel.code == code)).one())


def _hub_settings(tmp_path) -> Settings:
    anthropic_key = tmp_path / "anthropic.key"
    anthropic_key.write_text("provider-test-key\n", encoding="utf-8")
    master_key = tmp_path / "master.key"
    master_key.write_text(_MASTER_KEY, encoding="utf-8")
    return Settings(
        database_url="",
        jwt_secret_file="",
        ai_anthropic_key_file=str(anthropic_key),
        master_key_file=str(master_key),
        ai_ingest_base_url="http://api:8000",
        ai_delivery_batch=20,
        ai_delivery_run_budget_seconds=45,
        ai_delivery_lease_seconds=60,
    )


@pytest.fixture
def ai_billing_hub(tmp_path, monkeypatch) -> Iterator[BillingHub]:
    """test_usage_billing's MySQL world under the app, the outbox delivery and the worker.

    没有 `BILLING_TEST_DATABASE_URL` 时 skip（skip 不算通过，CI 设了它）。目录里只有
    Haiku 5.5 及其别名、带日期的名字与价格；长提示代码由用例自己 `add_long_prompt_model`。
    """
    from test_usage_billing import World as BillingWorld
    from test_usage_billing import _mysql_factory

    factories = _mysql_factory(monkeypatch)
    billing = BillingWorld(next(factories))
    engine = billing.factory.kw["bind"]
    settings = _hub_settings(tmp_path)
    ai_factory = create_ai_session_factory(engine)
    application = create_app(settings)
    runtime = AiRuntime(
        engine=engine,
        session_factory=ai_factory,
        executor=AiDatabaseExecutor(
            threads=settings.ai_db_threads, queue_max=settings.ai_db_queue_max
        ),
        held_buffer=HeldBuffer(10),
        key_file=settings.ai_anthropic_key_file,
        large_requests=LargeRequestSlots(
            threshold_bytes=settings.ai_standard_large_request_bytes,
            slots=settings.ai_standard_large_request_slots,
            wait_seconds=settings.ai_standard_large_request_wait_seconds,
        ),
    )
    # 不进 lifespan（没配库时它会把 ai_runtime 置空），状态直接装上。
    application.state.engine = engine
    application.state.session_factory = billing.factory
    application.state.ai_runtime = runtime
    hub = BillingHub(
        billing, ai_factory, settings, TestClient(application, raise_server_exceptions=False)
    )

    async def send(body: bytes, key: str | None, remaining: float, **kwargs: Any):
        return await send_message(
            body, key, remaining, transport=httpx2.MockTransport(hub.transport)
        )

    monkeypatch.setattr("app.ai_api.anthropic_routes.send_message", send)
    monkeypatch.setattr(
        "app.ai_api.routes.AnthropicProvider",
        lambda key: AnthropicProvider(key, transport=httpx2.MockTransport(hub.transport)),
    )
    monkeypatch.setattr(delivery, "_resolve", lambda _url: ("127.0.0.1", "api", 8000))
    try:
        hub.publish_catalog()
        yield hub
    finally:
        runtime.executor.shutdown()
        with engine.begin() as connection:
            connection.execute(delete(AiUsageOutbox))
            connection.execute(delete(AiClientKey))
        next(factories, None)
