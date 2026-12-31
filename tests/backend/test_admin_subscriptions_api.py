"""Admin project subscription endpoints end to end (design gate #952 v9 §2.5, §6, §7; AIH-TASK-322).

开通、改条款、取消、撤回与查看的接口契约：成功、重放、§2.5 的每个错误码、请求体校验、权限、越权，
以及 §7「余额为 0 仍可用」：余额恰好等于月费时开通，之后经标准接口调用 AI 得到 200，且没有停机通知。

锁、判定次序与写入在 app/services/subscriptions.py，它们的单测与并发用例在
test_subscription_service.py、test_subscription_changes.py 与 test_subscription_concurrency.py；
这里只测接口这一层把它们接对了。

- 接口用例跑两遍（`api` 夹具）：SQLite（所有连接共用一条，TestClient 在线程池里跑端点）与真 MySQL。
  没有 `BILLING_TEST_DATABASE_URL` 时 MySQL 那一半 skip —— **skip 不算通过**，CI 设了它。
- 「余额为 0 仍可用」用标准接口的测试世界（test_ai_anthropic_api.py，SQLite 临时文件库，供应商在
  transport 层造假），加上 SQLite 版的钱包触发器（test_usage_billing.py 的同一段）。
- 时间一律注入：本模块把 app/api/admin_subscriptions.py 的 `utc_now` 换成世界的冻结时钟，不 sleep。

访问令牌直接用 `issue_access_token` 签：ADMIN 走完 2FA 才拿得到它，那条路径在 test_auth_api.py。
幂等键在运行时用 `uuid.uuid4()` 生成，不写成字面量（secret-scan）。
"""

from __future__ import annotations

import ast
import datetime as dt
import pathlib
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from subscription_world import (
    DAY,
    AllowanceWorld,
    PeriodSpec,
    deliver_pending_notices,
    http_worlds,
    wire_outbox_to,
)
from test_usage_billing import _SQLITE_LEDGER_TRIGGER, T0, TEST_EMAIL_DOMAIN

from app.api import admin_subscriptions
from app.core.config import Settings
from app.core.tokens import issue_access_token
from app.main import create_app
from app.models.auth import AuditAction, User, UserRole, UserStatus
from app.models.notifications import Notification, NotificationType
from app.models.subscriptions import SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingMode, IntegrationStatus, Tenant
from app.services.auth import utc_now

ROUTER_FILE = pathlib.Path("app/api/admin_subscriptions.py")
CUSTOMERS = "/api/v1/admin/customers"
ZERO_ID = "00000000-0000-4000-8000-000000000000"
REASON = "Fictional subscription for an API test"

ENVELOPE_FIELDS = {"success", "data", "error", "request_id"}
# §2.5「管理端返回的订阅字段」。断言「恰好等于」：多一个键（幂等键、指纹、内部 id）就红。
SUBSCRIPTION_FIELDS = {
    "subscription_id",
    "project_id",
    "status",
    "monthly_fee",
    "allowance_amount",
    "allowance_available",
    "cancel_at_period_end",
    "next_charge_at",
    "current_ends_at",
    "shortfall_at",
    "past_due_at",
    "ended_at",
    "created_at",
}
PERIOD_FIELDS = {
    "sequence",
    "starts_at",
    "ends_at",
    "usable_from",
    "fee",
    "allowance_granted",
    "allowance_used",
    "warned_at",
    "exhausted_at",
}
PAGE_FIELDS = {"items", "page", "page_size", "total"}


# --- 夹具与帮手 -----------------------------------------------------------------


def _settings(tmp_path: pathlib.Path, **overrides: Any) -> Settings:
    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    return Settings(**{"database_url": "", "jwt_secret_file": str(key), **overrides})


def _user(factory: Any, role: UserRole) -> int:
    now = utc_now()
    with factory() as session:
        user = User(
            email=f"api-{uuid.uuid4().hex}{TEST_EMAIL_DOMAIN}",
            password_hash="not-a-real-hash",
            role=role,
            status=UserStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        session.add(user)
        session.commit()
        return int(user.id)


def _bearer(application: FastAPI, user_id: int, role: UserRole) -> dict[str, str]:
    """A signed access token. The role claim is only a claim; the server reads the db."""
    token = issue_access_token(
        application.state.settings,
        user_id=user_id,
        role=role.value,
        session_id=uuid.uuid4().hex,
        now=utc_now(),
    )
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Api:
    world: AllowanceWorld
    app: FastAPI
    client: TestClient
    admin: dict[str, str]

    def headers(self, role: UserRole) -> dict[str, str]:
        return _bearer(self.app, _user(self.world.factory, role), role)


@pytest.fixture(params=["sqlite", "mysql"])
def api(request, tmp_path, monkeypatch) -> Iterator[Api]:
    for world in http_worlds(request.param, monkeypatch):
        application = create_app(_settings(tmp_path))
        application.state.engine = world.factory.kw["bind"]
        application.state.session_factory = world.factory
        # 时间注入：接口取的「现在」就是世界的冻结时钟。
        monkeypatch.setattr(admin_subscriptions, "utc_now", world.clock)
        client = TestClient(application)
        yield Api(world, application, client, _bearer(application, world.admin.id, UserRole.ADMIN))


def url(tenant: Any, suffix: str = "", *, customer_id: str | None = None) -> str:
    customer = customer_id if customer_id is not None else tenant.public_id
    return f"{CUSTOMERS}/{customer}/projects/{tenant.project_public_id}/subscription{suffix}"


def open_body(
    fee: str = "30", allowance: str = "10", *, key: str | None = None, reason: str = REASON
) -> dict[str, Any]:
    return {
        "monthly_fee": fee,
        "allowance_amount": allowance,
        "reason": reason,
        "idempotency_key": key if key is not None else str(uuid.uuid4()),
    }


def data(response) -> dict[str, Any]:
    body = response.json()
    assert set(body) == ENVELOPE_FIELDS
    assert body["success"] is True and body["error"] is None
    return body["data"]


def error_code(response) -> str:
    body = response.json()
    assert set(body) == ENVELOPE_FIELDS
    assert body["success"] is False and body["data"] is None
    return body["error"]["code"]


def opened(api: Api, tenant: Any, **body: Any) -> dict[str, Any]:
    response = api.client.post(url(tenant), json=open_body(**body), headers=api.admin)
    assert response.status_code == 201, response.text
    return data(response)


def audits_of(api: Api, action: AuditAction) -> int:
    return sum(1 for row in api.world.subscription_audits() if row.action == action)


def iso(moment: dt.datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


# --- 鉴权写在第一条语句 ---------------------------------------------------------


def _handlers() -> list[ast.FunctionDef]:
    tree = ast.parse(ROUTER_FILE.read_text(encoding="utf-8"))
    return [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and isinstance(decorator.func.value, ast.Name)
            and decorator.func.value.id == "router"
            for decorator in node.decorator_list
        )
    ]


def test_every_handler_starts_with_require_admin() -> None:
    """§6: the first statement (after the docstring) of each of the five handlers is the check."""
    handlers = _handlers()
    assert len(handlers) == 5

    for handler in handlers:
        body = handler.body
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            body = body[1:]
        statement = body[0]
        value = statement.value if isinstance(statement, ast.Assign | ast.Expr) else None
        assert isinstance(value, ast.Call), handler.name
        assert isinstance(value.func, ast.Name) and value.func.id == "require_admin"
        assert [ast.unparse(arg) for arg in value.args] == ["request"]


# --- 开通 -----------------------------------------------------------------------


def test_opening_charges_period_one_and_returns_201_with_exactly_the_admin_fields(api) -> None:
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "30")

    response = api.client.post(url(tenant), json=open_body("30", "10"), headers=api.admin)

    assert response.status_code == 201, response.text
    view = data(response)
    assert set(view) == SUBSCRIPTION_FIELDS
    [row] = world.subscriptions_of(tenant)
    [period] = world.periods_of(row.public_id)
    assert view == {
        "subscription_id": row.public_id,
        "project_id": tenant.project_public_id,
        "status": "ACTIVE",
        "monthly_fee": "30.00000000",
        "allowance_amount": "10.00000000",
        "allowance_available": True,
        "cancel_at_period_end": False,
        "next_charge_at": iso(period.ends_at - DAY),
        "current_ends_at": iso(period.ends_at),
        "shortfall_at": None,
        "past_due_at": None,
        "ended_at": None,
        "created_at": iso(T0),
    }
    assert (period.sequence, period.starts_at, period.usable_from) == (1, T0, T0)
    [fee_row] = world.fee_rows(tenant)
    assert (fee_row.amount, fee_row.reference_id) == (Decimal("-30"), period.public_id)
    assert world.footprint(tenant)["balance"] == Decimal(0)
    assert audits_of(api, AuditAction.SUBSCRIPTION_OPENED) == 1
    # 操作者只来自令牌。
    assert row.created_by == world.admin.id


def test_the_smallest_allowance_and_a_zero_fee_are_accepted(api) -> None:
    """边界值：月费 0（在平台外收，不看余额、不写账本）、额度 0.00000001。"""
    tenant = api.world.tenant()

    view = opened(api, tenant, fee="0", allowance="0.00000001")

    assert (view["monthly_fee"], view["allowance_amount"]) == ("0.00000000", "0.00000001")
    assert api.world.fee_rows(tenant) == []


def test_replaying_the_key_returns_200_and_the_subscription_as_it_is_now(api) -> None:
    """§2.5：同键同内容重发 200，返回那份订阅**现在**的状态（已改过条款也一样），什么都不写。"""
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "30")
    key = str(uuid.uuid4())
    first = opened(api, tenant, key=key)
    changed = api.client.patch(
        url(tenant), json={"monthly_fee": "20", "reason": REASON}, headers=api.admin
    )
    assert changed.status_code == 200, changed.text
    before = world.footprint(tenant)

    replay = api.client.post(url(tenant), json=open_body(key=key), headers=api.admin)

    assert replay.status_code == 200, replay.text
    view = data(replay)
    assert view == {**first, "monthly_fee": "20.00000000"}
    assert world.footprint(tenant) == before


def test_replaying_an_ended_subscriptions_key_returns_it_ended(api) -> None:
    world = api.world
    tenant = world.tenant()
    key = str(uuid.uuid4())
    first = opened(api, tenant, fee="0", key=key)
    world.make_past_due(first["subscription_id"], T0)
    ended = api.client.post(url(tenant, "/cancel"), json={"reason": REASON}, headers=api.admin)
    assert ended.status_code == 200, ended.text

    replay = api.client.post(url(tenant), json=open_body(fee="0", key=key), headers=api.admin)

    assert replay.status_code == 200, replay.text
    assert data(replay)["status"] == "ENDED"


@pytest.mark.parametrize(
    "change",
    [{"fee": "31"}, {"allowance": "11"}, {"reason": "Another fictional reason"}],
    ids=["fee", "allowance", "reason"],
)
def test_the_same_key_with_other_content_is_409_and_writes_nothing(api, change) -> None:
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "100")
    key = str(uuid.uuid4())
    opened(api, tenant, key=key)
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=open_body(key=key, **change), headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "IDEMPOTENCY_CONFLICT")
    assert world.footprint(tenant) == before


def test_another_customer_cannot_replay_a_key(api) -> None:
    """键全局唯一：别的客户用同一个键是冲突，拿不到这份订阅的任何字段（INV-8）。"""
    world = api.world
    ours, theirs = world.tenant("a"), world.tenant("b")
    key = str(uuid.uuid4())
    opened(api, ours, fee="0", key=key)

    response = api.client.post(url(theirs), json=open_body(fee="0", key=key), headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "IDEMPOTENCY_CONFLICT")
    assert world.subscriptions_of(theirs) == []


def test_a_second_opening_on_the_project_is_409_already_open(api) -> None:
    world = api.world
    tenant = world.tenant()
    opened(api, tenant, fee="0")
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=open_body(fee="0"), headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "SUBSCRIPTION_ALREADY_OPEN")
    assert world.footprint(tenant) == before


def test_reopening_after_the_subscription_ended_is_a_new_one(api) -> None:
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    world.make_past_due(first["subscription_id"], T0)
    api.client.post(url(tenant, "/cancel"), json={"reason": REASON}, headers=api.admin)

    again = opened(api, tenant, fee="0")

    assert again["subscription_id"] != first["subscription_id"]
    assert again["status"] == "ACTIVE"


def test_not_enough_balance_is_409_and_writes_nothing(api) -> None:
    """§7「开通余额不足」：订阅、账期、账本、审计都没有新行。"""
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "29.5")
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=open_body("30"), headers=api.admin)

    assert (response.status_code, error_code(response)) == (
        409,
        "SUBSCRIPTION_INSUFFICIENT_BALANCE",
    )
    assert world.footprint(tenant) == before


def _internal(world: AllowanceWorld, tenant: Any) -> None:
    world.set_billing_mode(tenant, BillingMode.INTERNAL_METERED_ONLY)


def _account_disabled(world: AllowanceWorld, tenant: Any) -> None:
    world.set_account_status(tenant, AccountStatus.DISABLED)


def _project_disabled(world: AllowanceWorld, tenant: Any) -> None:
    world.set_project_status(tenant, IntegrationStatus.DISABLED)


@pytest.mark.parametrize(
    "make", [_internal, _account_disabled, _project_disabled], ids=lambda make: make.__name__
)
def test_an_ineligible_customer_or_project_is_409_not_eligible(
    api, make: Callable[[AllowanceWorld, Any], None]
) -> None:
    world = api.world
    tenant = world.tenant()
    make(world, tenant)
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=open_body(fee="0"), headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "SUBSCRIPTION_NOT_ELIGIBLE")
    assert world.footprint(tenant) == before


def test_a_closed_account_is_409_account_closed_before_not_eligible(api) -> None:
    world = api.world
    tenant = world.tenant()
    world.set_account_status(tenant, AccountStatus.CLOSED)
    world.set_project_status(tenant, IntegrationStatus.DISABLED)
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=open_body(fee="0"), headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "ACCOUNT_CLOSED")
    assert world.footprint(tenant) == before


_DROP = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("monthly_fee", 30),
        ("monthly_fee", "-1"),
        ("monthly_fee", "+1"),
        ("monthly_fee", "1e2"),
        ("monthly_fee", "1234567890123"),
        ("monthly_fee", "1.123456789"),
        ("monthly_fee", "１"),
        ("monthly_fee", None),
        ("monthly_fee", _DROP),
        ("allowance_amount", "0"),
        ("allowance_amount", "0.00000000"),
        ("allowance_amount", 10),
        ("allowance_amount", _DROP),
        ("reason", "   "),
        ("reason", "x" * 256),
        ("reason", _DROP),
        ("idempotency_key", ZERO_ID.upper().replace("0", "A")),
        ("idempotency_key", "not-a-uuid"),
        ("idempotency_key", ""),
        ("idempotency_key", _DROP),
        ("tenant_id", "1"),
        ("status", "ACTIVE"),
    ],
)
def test_an_invalid_opening_body_is_422_and_writes_nothing(api, field: str, value: object) -> None:
    """金额只收十进制字符串（月费 ≥ 0、额度 > 0、至多 12 位整数与 8 位小数），幂等键是小写 uuid，
    原因必填；请求体不能带别的字段。"""
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "100")
    body = open_body()
    if value is _DROP:
        body.pop(field)
    else:
        body[field] = value
    before = world.footprint(tenant)

    response = api.client.post(url(tenant), json=body, headers=api.admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert world.footprint(tenant) == before


# --- 改条款 ---------------------------------------------------------------------


def test_changing_terms_moves_only_the_subscription_row(api) -> None:
    """§4：已收费的账期不动，从下一次收费起生效；只给一个时另一个不变。"""
    world = api.world
    tenant = world.tenant()
    world.fund(tenant, "30")
    first = opened(api, tenant)

    response = api.client.patch(
        url(tenant), json={"allowance_amount": "12.5", "reason": REASON}, headers=api.admin
    )

    assert response.status_code == 200, response.text
    view = data(response)
    assert set(view) == SUBSCRIPTION_FIELDS
    assert view == {**first, "allowance_amount": "12.50000000"}
    [period] = world.periods_of(first["subscription_id"])
    assert (period.fee, period.allowance_granted) == (Decimal(30), Decimal(10))
    assert audits_of(api, AuditAction.SUBSCRIPTION_TERMS_CHANGED) == 1


def test_changing_terms_to_the_current_values_is_200_and_writes_nothing(api) -> None:
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    before = world.footprint(tenant)

    response = api.client.patch(
        url(tenant),
        json={"monthly_fee": "0.000", "allowance_amount": "10", "reason": REASON},
        headers=api.admin,
    )

    assert response.status_code == 200, response.text
    assert data(response) == first
    assert world.footprint(tenant) == before


def test_terms_of_a_past_due_subscription_can_change(api) -> None:
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    world.make_past_due(first["subscription_id"], T0)

    response = api.client.patch(
        url(tenant), json={"monthly_fee": "5", "reason": REASON}, headers=api.admin
    )

    assert response.status_code == 200, response.text
    assert (data(response)["status"], data(response)["monthly_fee"]) == ("PAST_DUE", "5.00000000")


@pytest.mark.parametrize(
    "body",
    [
        {"reason": REASON},
        {"monthly_fee": None, "reason": REASON},
        {"allowance_amount": None, "reason": REASON},
        {"monthly_fee": "1"},
        {"monthly_fee": "1", "reason": " "},
        {"monthly_fee": 1, "reason": REASON},
        {"monthly_fee": "-1", "reason": REASON},
        {"allowance_amount": "0", "reason": REASON},
        {"monthly_fee": "1", "reason": REASON, "status": "ENDED"},
    ],
    ids=[
        "no_terms",
        "null_fee",
        "null_allowance",
        "no_reason",
        "blank_reason",
        "number",
        "negative",
        "zero_allowance",
        "extra_field",
    ],
)
def test_an_invalid_terms_body_is_422_and_writes_nothing(api, body) -> None:
    world = api.world
    tenant = world.tenant()
    opened(api, tenant, fee="0")
    before = world.footprint(tenant)

    response = api.client.patch(url(tenant), json=body, headers=api.admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert world.footprint(tenant) == before


# --- 取消与撤回 -----------------------------------------------------------------


def test_cancel_and_resume_flip_the_flag_once_each_and_repeat_writes_nothing(api) -> None:
    """§7「取消与撤回」的接口一侧：重复请求 200、不写库。"""
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    reason = {"reason": REASON}

    cancelled = api.client.post(url(tenant, "/cancel"), json=reason, headers=api.admin)
    assert cancelled.status_code == 200, cancelled.text
    assert data(cancelled) == {**first, "cancel_at_period_end": True}
    after_cancel = world.footprint(tenant)
    again = api.client.post(url(tenant, "/cancel"), json=reason, headers=api.admin)
    assert (again.status_code, data(again)) == (200, data(cancelled))
    assert world.footprint(tenant) == after_cancel

    resumed = api.client.post(url(tenant, "/resume"), json=reason, headers=api.admin)
    assert resumed.status_code == 200, resumed.text
    assert data(resumed) == first
    after_resume = world.footprint(tenant)
    again = api.client.post(url(tenant, "/resume"), json=reason, headers=api.admin)
    assert (again.status_code, data(again)) == (200, first)
    assert world.footprint(tenant) == after_resume

    assert audits_of(api, AuditAction.SUBSCRIPTION_CANCEL_REQUESTED) == 1
    assert audits_of(api, AuditAction.SUBSCRIPTION_CANCEL_WITHDRAWN) == 1


def test_cancelling_a_past_due_subscription_ends_it_now(api) -> None:
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    world.make_past_due(first["subscription_id"], T0)
    world.clock.now = T0 + dt.timedelta(hours=1)

    response = api.client.post(url(tenant, "/cancel"), json={"reason": REASON}, headers=api.admin)

    assert response.status_code == 200, response.text
    view = data(response)
    assert (view["status"], view["ended_at"], view["next_charge_at"]) == (
        "ENDED",
        iso(T0 + dt.timedelta(hours=1)),
        None,
    )
    assert view["cancel_at_period_end"] is False
    assert audits_of(api, AuditAction.SUBSCRIPTION_STATUS_CHANGED) == 1
    assert audits_of(api, AuditAction.SUBSCRIPTION_CANCEL_REQUESTED) == 0


def test_resuming_a_past_due_subscription_is_409_state_conflict(api) -> None:
    world = api.world
    tenant = world.tenant()
    first = opened(api, tenant, fee="0")
    world.make_past_due(first["subscription_id"], T0)
    before = world.footprint(tenant)

    response = api.client.post(url(tenant, "/resume"), json={"reason": REASON}, headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "SUBSCRIPTION_STATE_CONFLICT")
    assert world.footprint(tenant) == before


CHANGES = [
    ("PATCH", "", {"monthly_fee": "1", "reason": REASON}),
    ("POST", "/cancel", {"reason": REASON}),
    ("POST", "/resume", {"reason": REASON}),
]
CHANGE_IDS = ["terms", "cancel", "resume"]


@pytest.mark.parametrize(("method", "suffix", "body"), CHANGES, ids=CHANGE_IDS)
def test_a_project_that_never_had_one_is_404_not_found(api, method, suffix, body) -> None:
    world = api.world
    tenant = world.tenant()
    before = world.footprint(tenant)

    response = api.client.request(method, url(tenant, suffix), json=body, headers=api.admin)

    assert (response.status_code, error_code(response)) == (404, "SUBSCRIPTION_NOT_FOUND")
    assert world.footprint(tenant) == before


@pytest.mark.parametrize(("method", "suffix", "body"), CHANGES, ids=CHANGE_IDS)
def test_a_project_whose_subscription_ended_is_409_ended(api, method, suffix, body) -> None:
    world = api.world
    tenant = world.tenant()
    world.subscribe(
        tenant,
        PeriodSpec(T0 - 40 * DAY, T0 - 10 * DAY, Decimal(10)),
        status=SubscriptionStatus.ENDED,
    )
    before = world.footprint(tenant)

    response = api.client.request(method, url(tenant, suffix), json=body, headers=api.admin)

    assert (response.status_code, error_code(response)) == (409, "SUBSCRIPTION_ENDED")
    assert world.footprint(tenant) == before


# --- 查看 -----------------------------------------------------------------------


def test_a_project_that_never_had_one_reads_null_and_an_empty_page(api) -> None:
    tenant = api.world.tenant()

    response = api.client.get(url(tenant), headers=api.admin)

    assert response.status_code == 200, response.text
    assert data(response) == {
        "subscription": None,
        "periods": {"items": [], "page": 1, "page_size": 20, "total": 0},
    }


def test_the_view_lists_the_periods_newest_first_in_pages(api) -> None:
    world = api.world
    tenant = world.tenant()
    starts = [T0 + n * 30 * DAY for n in range(4)]
    world.subscribe(
        tenant,
        *(PeriodSpec(start, start + 30 * DAY, Decimal(10)) for start in starts[:3]),
    )
    [row] = world.subscriptions_of(tenant)

    first = data(api.client.get(url(tenant), params={"page_size": 2}, headers=api.admin))
    second = data(
        api.client.get(url(tenant), params={"page": 2, "page_size": 2}, headers=api.admin)
    )

    assert set(first) == {"subscription", "periods"}
    assert set(first["subscription"]) == SUBSCRIPTION_FIELDS
    assert first["subscription"]["subscription_id"] == row.public_id
    assert set(first["periods"]) == PAGE_FIELDS
    assert (first["periods"]["page"], first["periods"]["page_size"]) == (1, 2)
    assert first["periods"]["total"] == second["periods"]["total"] == 3
    items = first["periods"]["items"] + second["periods"]["items"]
    assert all(set(item) == PERIOD_FIELDS for item in items)
    assert [item["sequence"] for item in items] == [3, 2, 1]
    assert items[-1] == {
        "sequence": 1,
        "starts_at": iso(starts[0]),
        "ends_at": iso(starts[1]),
        "usable_from": iso(starts[0]),
        "fee": "30.00000000",
        "allowance_granted": "10.00000000",
        "allowance_used": "0.00000000",
        "warned_at": None,
        "exhausted_at": None,
    }


def test_the_view_shows_the_open_one_and_only_its_periods(api) -> None:
    world = api.world
    tenant = world.tenant()
    world.subscribe(
        tenant,
        PeriodSpec(T0 - 70 * DAY, T0 - 40 * DAY, Decimal(10)),
        PeriodSpec(T0 - 40 * DAY, T0 - 10 * DAY, Decimal(10)),
        status=SubscriptionStatus.ENDED,
    )
    world.subscribe(tenant, PeriodSpec(T0, T0 + 30 * DAY, Decimal(10)))
    _, current = world.subscriptions_of(tenant)

    view = data(api.client.get(url(tenant), headers=api.admin))

    assert view["subscription"]["subscription_id"] == current.public_id
    assert view["subscription"]["status"] == "ACTIVE"
    assert [item["sequence"] for item in view["periods"]["items"]] == [1]
    assert view["periods"]["total"] == 1


def test_without_an_open_one_the_view_shows_the_newest(api) -> None:
    world = api.world
    tenant = world.tenant()
    for start in (T0 - 100 * DAY, T0 - 50 * DAY):
        world.subscribe(
            tenant,
            PeriodSpec(start, start + 30 * DAY, Decimal(10)),
            status=SubscriptionStatus.ENDED,
        )
    _, newest = world.subscriptions_of(tenant)

    view = data(api.client.get(url(tenant), headers=api.admin))

    assert view["subscription"]["subscription_id"] == newest.public_id
    assert view["subscription"]["status"] == "ENDED"


@pytest.mark.parametrize(
    "params",
    [{"page": 0}, {"page": 10_001}, {"page_size": 0}, {"page_size": 101}],
    ids=["page_0", "page_over", "size_0", "size_over"],
)
def test_out_of_range_paging_is_422(api, params) -> None:
    tenant = api.world.tenant()

    response = api.client.get(url(tenant), params=params, headers=api.admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")


# --- 404 与越权 -----------------------------------------------------------------

ROUTES = [
    ("POST", "", open_body),
    ("PATCH", "", lambda: {"monthly_fee": "1", "reason": REASON}),
    ("POST", "/cancel", lambda: {"reason": REASON}),
    ("POST", "/resume", lambda: {"reason": REASON}),
    ("GET", "", lambda: None),
]
ROUTE_IDS = ["open", "terms", "cancel", "resume", "view"]


@pytest.mark.parametrize(("method", "suffix", "body"), ROUTES, ids=ROUTE_IDS)
def test_an_unknown_customer_is_404(api, method, suffix, body) -> None:
    tenant = api.world.tenant()

    response = api.client.request(
        method, url(tenant, suffix, customer_id=ZERO_ID), json=body(), headers=api.admin
    )

    assert (response.status_code, error_code(response)) == (404, "CUSTOMER_NOT_FOUND")


@pytest.mark.parametrize(("method", "suffix", "body"), ROUTES, ids=ROUTE_IDS)
def test_an_unknown_project_is_404(api, method, suffix, body) -> None:
    tenant = api.world.tenant()
    path = f"{CUSTOMERS}/{tenant.public_id}/projects/{ZERO_ID}/subscription{suffix}"

    response = api.client.request(method, path, json=body(), headers=api.admin)

    assert (response.status_code, error_code(response)) == (404, "PROJECT_NOT_FOUND")


@pytest.mark.parametrize(("method", "suffix", "body"), ROUTES, ids=ROUTE_IDS)
def test_another_customers_project_is_404_and_untouched(api, method, suffix, body) -> None:
    """§7「越权」：客户 A 的编号配客户 B 的项目，与项目不存在一样 404。

    B 的订阅一行不动（INV-8）。
    """
    world = api.world
    ours, theirs = world.tenant("a"), world.tenant("b")
    opened(api, theirs, fee="0")
    before = world.footprint(theirs), world.footprint(ours)

    response = api.client.request(
        method, url(theirs, suffix, customer_id=ours.public_id), json=body(), headers=api.admin
    )

    assert (response.status_code, error_code(response)) == (404, "PROJECT_NOT_FOUND")
    assert (world.footprint(theirs), world.footprint(ours)) == before
    assert world.subscriptions_of(ours) == []


# --- 权限 -----------------------------------------------------------------------


@pytest.mark.parametrize(("method", "suffix", "body"), ROUTES[:4], ids=ROUTE_IDS[:4])
@pytest.mark.parametrize("role", [UserRole.ADMIN_READONLY, UserRole.CUSTOMER])
def test_writes_are_admin_only(api, method, suffix, body, role) -> None:
    """§6：写接口只限 ADMIN。只读管理员与客户会话都是 403 `ADMIN_REQUIRED`，什么都不写。"""
    world = api.world
    tenant = world.tenant()
    opened(api, tenant, fee="0")
    before = world.footprint(tenant)

    response = api.client.request(
        method, url(tenant, suffix), json=body(), headers=api.headers(role)
    )

    assert (response.status_code, error_code(response)) == (403, "ADMIN_REQUIRED")
    assert world.footprint(tenant) == before


def test_without_a_token_every_route_is_401(api) -> None:
    tenant = api.world.tenant()
    for method, suffix, body in ROUTES:
        response = api.client.request(method, url(tenant, suffix), json=body())
        assert (response.status_code, error_code(response)) == (401, "TOKEN_INVALID"), method


def test_the_view_has_the_customer_detail_roles(api) -> None:
    """GET 与客户详情相同：只读管理员读到与管理员相同的内容，客户会话 403。"""
    world = api.world
    tenant = world.tenant()
    opened(api, tenant, fee="0")

    as_admin = api.client.get(url(tenant), headers=api.admin)
    as_readonly = api.client.get(url(tenant), headers=api.headers(UserRole.ADMIN_READONLY))
    as_customer = api.client.get(url(tenant), headers=api.headers(UserRole.CUSTOMER))

    assert (as_admin.status_code, as_readonly.status_code) == (200, 200)
    assert data(as_readonly) == data(as_admin)
    assert (as_customer.status_code, error_code(as_customer)) == (403, "ADMIN_REQUIRED")


# --- §7「余额为 0 仍可用」 -------------------------------------------------------


@pytest.fixture
def ai_world(tmp_path, monkeypatch):
    """The standard interface's world (SQLite file database).

    With a JWT key and the wallet trigger.
    """
    from test_ai_anthropic_api import _build_world

    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    for world in _build_world("sqlite", tmp_path, monkeypatch, jwt_secret_file=str(key)):
        with world.runtime.engine.begin() as connection:
            connection.exec_driver_sql(_SQLITE_LEDGER_TRIGGER)
        yield world


def test_opening_with_the_balance_exactly_the_fee_keeps_ai_on_without_a_suspension(
    ai_world, monkeypatch
) -> None:
    """§1 第 5 条、§7「余额为 0 仍可用」：扣完月费余额 0，但项目已公布有额度。经标准接口调用 AI
    得到 200；停机事件消费之后没有「服务已暂停」，也没有「没有额度的项目已停用」。"""
    world = ai_world
    client = world.client
    moment = utc_now().replace(microsecond=0)
    monkeypatch.setattr(admin_subscriptions, "utc_now", lambda: moment)
    admin = _bearer(world.app, _user(world.factory, UserRole.ADMIN), UserRole.ADMIN)

    created = client.post(
        CUSTOMERS,
        json={"company_name": "Fictional Chatbot Sdn Bhd", "email": f"e2e{TEST_EMAIL_DOMAIN}"},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    customer_id = data(created)["id"]
    project = client.post(
        f"{CUSTOMERS}/{customer_id}/projects", json={"name": "Chatbot"}, headers=admin
    )
    assert project.status_code == 201, project.text
    project_id = data(project)["id"]
    issued = client.post(
        f"{CUSTOMERS}/{customer_id}/projects/{project_id}/ai-access/client-keys", headers=admin
    )
    assert issued.status_code == 201, issued.text
    ai_key = (data(issued)["client_id"], data(issued)["token"])

    # 余额 0、没有订阅：照旧被拦，供应商没被调用。
    assert world.post(ai_key).status_code == 403
    assert world.calls == 0

    credit = client.post(
        f"{CUSTOMERS}/{customer_id}/wallet/adjustments",
        json={
            "transaction_type": "ADJUSTMENT_CREDIT",
            "amount": "30",
            "reason": "Fictional top-up",
            "idempotency_key": str(uuid.uuid4()),
        },
        headers=admin,
    )
    assert credit.status_code == 201, credit.text
    subscription = client.post(
        f"{CUSTOMERS}/{customer_id}/projects/{project_id}/subscription",
        json=open_body("30", "10"),
        headers=admin,
    )
    assert subscription.status_code == 201, subscription.text
    assert data(subscription)["allowance_available"] is True

    detail = data(client.get(f"{CUSTOMERS}/{customer_id}", headers=admin))
    assert (detail["wallet"]["balance"], detail["billing_status"]) == ("0.00000000", "SUSPENDED")
    assert detail["allowance_projects"] == [{"project_id": project_id, "name": "Chatbot"}]

    response = world.post(ai_key)

    assert response.status_code == 200, response.text
    assert world.calls == 1

    wire_outbox_to(world.factory, monkeypatch)
    results = deliver_pending_notices(world.factory, customer_id)
    assert results and not {"retry-later", "dead-lettered"} & set(results)
    with world.factory() as session:
        tenant_id = session.execute(
            select(Tenant.id).where(Tenant.public_id == customer_id)
        ).scalar_one()
        kinds = set(
            session.execute(
                select(Notification.notification_type).where(Notification.tenant_id == tenant_id)
            ).scalars()
        )
    assert not kinds & {NotificationType.SUSPENDED, NotificationType.SUSPENDED_PARTIAL}
