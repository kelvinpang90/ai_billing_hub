"""Request and response shapes for admin customer management (design gate #96 v3 §2).

⚠️ **响应模型是字段白名单，不直接序列化 ORM 对象**（与 app/schemas/auth.py 同一条）。
内部自增 `id`、`low_balance_threshold`，以及以后给 `tenants` / `projects` 加的任何列，
都不会因为模型多了一列而**静默**出现在响应里（INV-7、INV-8）。对外的 `id` 就是
`public_id`。

⚠️ 余额是字符串，不是数字（INV-10）：先 quantize 到 8 位再 `format(value, "f")`。
刚建好的钱包在内存里是 `Decimal(0)`，不先 quantize 会输出 `"0"`，与之后从库里读回的
`"0.00000000"` 不一致。
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    StringConstraints,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from app.models.base import quantize_money
from app.models.tenancy import Project, Tenant, ai_service_enabled
from app.models.wallet import Wallet

if TYPE_CHECKING:
    # 只用于类型标注：`account_closure` 在模块顶层导入本文件的 `CustomerDetail`，运行时导入会成环。
    from app.services.account_closure import ClosureCheck

# 分页边界（spec §108；设计 §2）。超出范围是 422，不静默截断。`page` 的上限防止
# OFFSET 溢出变成 500。
MAX_PAGE = 10_000
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20

# 与 `tenants.email` 的列宽一致。
_EMAIL_LENGTH = 320


def _blank_to_none(value: object) -> object:
    """可空文本：去掉首尾空白，剩下空串就存成 NULL。"""
    if isinstance(value, str):
        return value.strip() or None
    return value


# 必填名称：去掉首尾空白后长度 1–255。
_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
_ContactName = Annotated[
    Annotated[str, StringConstraints(max_length=255)] | None, BeforeValidator(_blank_to_none)
]
_Phone = Annotated[
    Annotated[str, StringConstraints(max_length=32)] | None, BeforeValidator(_blank_to_none)
]
_Description = Annotated[
    Annotated[str, StringConstraints(max_length=1000)] | None, BeforeValidator(_blank_to_none)
]


class CreateCustomerRequest(BaseModel):
    """⚠️ 多余字段一律拒绝：请求体不能指定 `public_id`、`billing_status`、余额或任何 id。"""

    model_config = ConfigDict(extra="forbid")

    company_name: _Name
    email: EmailStr
    contact_name: _ContactName = None
    phone: _Phone = None

    @field_validator("email", mode="before")
    @classmethod
    def _email_fits_the_column(cls, value: object) -> object:
        if isinstance(value, str) and len(value) > _EMAIL_LENGTH:
            # 422 只列字段名，不回显这个值。
            raise ValueError("email is too long")
        return value


class UpdateCustomerRequest(BaseModel):
    """部分更新客户资料（AIH-TASK-009）：只改请求体里出现的字段。

    ⚠️ 多余字段一律拒绝：`billing_status`、`account_status`、`status_version`、`public_id`、
    余额、阈值都不能经这里改 —— 计费状态只由 `post_transaction` 改变，账户状态只走
    `POST …/account-status`（AIH-TASK-020），其余各归各的任务。

    `company_name` / `email` 必填列，显式传 `null` 是 422；`contact_name` / `phone`
    传 `null` 或空白就是清空。一个字段都不带也是 422。
    """

    model_config = ConfigDict(extra="forbid")

    company_name: _Name | None = None
    email: EmailStr | None = None
    contact_name: _ContactName = None
    phone: _Phone = None

    @field_validator("company_name", "email", mode="before")
    @classmethod
    def _required_columns_are_not_null(cls, value: object) -> object:
        # 只对显式传入的值运行（默认值不校验），所以「没带」与「带了 null」分得开。
        if value is None:
            raise ValueError("must not be null")
        return value

    @field_validator("email", mode="before")
    @classmethod
    def _email_fits_the_column(cls, value: object) -> object:
        if isinstance(value, str) and len(value) > _EMAIL_LENGTH:
            raise ValueError("email is too long")
        return value

    @model_validator(mode="after")
    def _at_least_one_field(self) -> UpdateCustomerRequest:
        if not self.model_fields_set:
            raise ValueError("no fields to update")
        return self

    def changes(self) -> dict[str, str | None]:
        """Only the fields the client actually sent."""
        return {name: getattr(self, name) for name in self.model_fields_set}


class CreateProjectRequest(BaseModel):
    """⚠️ 项目归属只来自路径里的客户，请求体里的 `tenant_id` 之类一律 422（INV-8）。"""

    model_config = ConfigDict(extra="forbid")

    name: _Name
    description: _Description = None


# 去掉首尾空白后长度 1–255：写进审计的 `reason` 列（§66）。只写业务说明，不写个人数据。
_Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ChangeAccountStatusRequest(BaseModel):
    """改账户状态（AIH-TASK-020，设计闸门 #136 v2 §2）。

    ⚠️ 目标只能是 `ENABLED` / `DISABLED`，大小写敏感：`PENDING_ACTIVATION`
    没有产生路径，`CLOSED` 只由 `POST …/close` 产生（AIH-TASK-213），都是 422。
    多余字段一律拒绝：`status_version`、`billing_status`、余额、任何 id 都不能经这里带进来
    —— 客户只来自路径（INV-8）。
    """

    model_config = ConfigDict(extra="forbid")

    account_status: Literal["ENABLED", "DISABLED"]
    reason: _Reason


class CloseAccountRequest(BaseModel):
    """关户（AIH-TASK-213，设计闸门 #707 v4 §2「接口」）：只有原因。

    ⚠️ 多余字段一律拒绝：目标状态、`status_version`、余额、任何 id 都不能经这里带进来 ——
    客户只来自路径（INV-8），目标永远是 `CLOSED`。原因只进审计。
    """

    model_config = ConfigDict(extra="forbid")

    reason: _Reason


class EnableInternalMeteringRequest(BaseModel):
    """One-way, audited conversion before any usage or wallet transaction."""

    model_config = ConfigDict(extra="forbid")

    reason: _Reason


class WalletView(BaseModel):
    currency: str
    # 恰好 8 位小数的定点字符串，永远不是浮点数。
    balance: str
    version: int


class CustomerSummary(BaseModel):
    """列表项。详情另附 `wallet`。"""

    id: str
    company_name: str
    contact_name: str | None
    email: str
    phone: str | None
    billing_status: str
    billing_mode: str
    ai_service_enabled: bool
    account_status: str
    status_version: int
    created_at: dt.datetime
    updated_at: dt.datetime


class AllowanceProjectView(BaseModel):
    """One enabled project with a published allowance (design gate #952 v9 §2.4)."""

    # 项目的 `public_id`。
    project_id: str
    name: str


class CustomerDetail(CustomerSummary):
    wallet: WalletView
    # 启用且已公布有额度的项目，最早建的在前；没有就是空列表（设计闸门 #952 v9 §2.4）。
    # 只用于显示：非空时 `ai_service_enabled` 的余额条件按满足算。
    allowance_projects: list[AllowanceProjectView]


class ClosureCheckView(BaseModel):
    """The `data` of GET `…/closure-check` (design gate #707 v4 §2「接口」): exactly these keys.

    ⚠️ 只有账户状态、余额、各类计数、截断标志与原因码；没有成本、毛利、个人数据（INV-7）。
    `blockers` 的顺序同 POST `…/close` 的判定顺序，`CLOSED` 时为空。
    """

    account_status: str
    # 恰好 8 位小数的定点字符串，与 `WalletView.balance` 同一写法。
    balance: str
    unresolved_usage_events: int
    unresolved_ai_usage: int
    unresolved_payments: int
    unresolved_payment_events: int
    payment_events_truncated: bool
    # 未结束（`ACTIVE`、`PAST_DUE`）的订阅（设计闸门 #952 v9 §2.6）。
    open_subscriptions: int
    blockers: list[str]


class ChangeIntegrationStatusRequest(BaseModel):
    """改项目集成状态（AIH-TASK-050，设计闸门 #241 v6 §2「接口」）。

    ⚠️ 多余字段一律拒绝：项目与客户只来自路径（INV-8），`status_version` 不能经这里带进来。
    原因只进审计；服务函数按同一条规则再校验一次。
    """

    model_config = ConfigDict(extra="forbid")

    integration_status: Literal["ENABLED", "DISABLED"]
    reason: _Reason


class SetStatusWebhookRequest(BaseModel):
    """设置或清除状态 webhook 地址（AIH-TASK-050，设计闸门 #241 v6 §2「接口」）。

    ⚠️ `url` 必填：缺失是 422，显式 `null` 表示清除。规范化与校验在服务层
    （`normalize_status_webhook_url`），这里只管形状。多余字段一律拒绝。
    """

    model_config = ConfigDict(extra="forbid")

    url: str | None


# 低余额阈值（AIH-TASK-109，设计闸门 #433 v2 §2「接口二」）：整数最多 12 位、小数最多 2 位。
# ⚠️ 用 [0-9] 而不是 \d，理由同调账金额：\d 还认全角与其他文字的数字。
_THRESHOLD_PATTERN: Final = re.compile(r"[0-9]{1,12}(\.[0-9]{1,2})?")


def _parse_threshold(value: object) -> Decimal | None:
    """A positive decimal string with at most 2 fraction digits → `Decimal`, or `null`.

    不经 float（INV-10），不舍入：超出就是 422。存库前由服务层 `quantize_money` 到 8 位。
    """
    # 422 只列字段名，不回显值（app/core/errors.py），所以这里的文案里也不放值。
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("low_balance_threshold must be a JSON string or null")
    if _THRESHOLD_PATTERN.fullmatch(value) is None:
        raise ValueError(
            "low_balance_threshold is not a decimal with at most 12 integer and 2 fraction digits"
        )
    threshold = Decimal(value)
    if threshold <= 0:
        # 余额 ≤ 0 已经是 SUSPENDED；不想提醒用 null（设计 §2）。
        raise ValueError("low_balance_threshold must be greater than zero")
    return threshold


_Threshold = Annotated[
    Decimal | None,
    BeforeValidator(_parse_threshold),
    WithJsonSchema(
        {"anyOf": [{"type": "string", "pattern": _THRESHOLD_PATTERN.pattern}, {"type": "null"}]}
    ),
]


class SetLowBalanceThresholdRequest(BaseModel):
    """设置或清除低余额阈值（AIH-TASK-109，设计闸门 #433 v2 §2「接口二」）。

    ⚠️ `low_balance_threshold` 必填：缺失是 422，显式 `null` 表示清除（不提醒）。多余字段
    一律拒绝：客户只来自路径（INV-8），`tenant_id` / `customer_id` 之类进不来。
    """

    model_config = ConfigDict(extra="forbid")

    low_balance_threshold: _Threshold


class LowBalanceThresholdView(BaseModel):
    """The `data` of GET / PUT `…/low-balance-threshold`: exactly this one key.

    恰好 8 位小数的字符串（`money_text`），未设置为 `null`。
    """

    low_balance_threshold: str | None


class ProjectView(BaseModel):
    """⚠️ 只有 `status_webhook_configured`，没有地址本身：地址的路径里可能带集成方的令牌，
    完整地址只出现在 `…/status-webhook` 的 PUT 与 GET 里（设计闸门 #241 v6 §2）。
    """

    id: str
    name: str
    description: str | None
    integration_status: str
    status_webhook_configured: bool
    created_at: dt.datetime
    updated_at: dt.datetime


class StatusWebhookSettings(BaseModel):
    """The `data` of PUT / GET `…/status-webhook`: the normalized address, or `null`.

    ⚠️ 只有这两个接口返回完整地址；项目对象只有 `status_webhook_configured`。
    """

    status_webhook_url: str | None
    status_webhook_configured: bool


class Page[T](BaseModel):
    """spec §108 的传统分页：小数据集，`total` 一条 COUNT 即可。"""

    items: list[T]
    page: int
    page_size: int
    total: int


def money_text(value: Decimal) -> str:
    """`Decimal` → 恰好 8 位小数的字符串，如 `"0.00000000"`。"""
    return format(quantize_money(value), "f")


def _customer_fields(tenant: Tenant, *, allowance_available: bool) -> dict[str, Any]:
    return {
        "id": tenant.public_id,
        "company_name": tenant.company_name,
        "contact_name": tenant.contact_name,
        "email": tenant.email,
        "phone": tenant.phone,
        "billing_status": tenant.billing_status.value,
        "billing_mode": tenant.billing_mode.value,
        # 租户级显示（设计闸门 #952 v9 §2.4）：`allowance_available` 是「任一启用的项目已公布
        # 有额度」。只用于显示，不进出站事件与放行判定。
        "ai_service_enabled": ai_service_enabled(tenant, allowance_available=allowance_available),
        "account_status": tenant.account_status.value,
        "status_version": tenant.status_version,
        "created_at": tenant.created_at,
        "updated_at": tenant.updated_at,
    }


def low_balance_threshold_view(threshold: Decimal | None) -> LowBalanceThresholdView:
    return LowBalanceThresholdView(
        low_balance_threshold=money_text(threshold) if threshold is not None else None
    )


def customer_summary(tenant: Tenant, *, allowance_available: bool) -> CustomerSummary:
    """`allowance_available`: whether any enabled project has a published allowance."""
    return CustomerSummary(**_customer_fields(tenant, allowance_available=allowance_available))


def customer_detail(
    tenant: Tenant, wallet: Wallet, allowance_projects: Sequence[tuple[str, str]]
) -> CustomerDetail:
    """`allowance_projects`: `(public_id, name)` from `subscriptions.allowance_projects`."""
    return CustomerDetail(
        **_customer_fields(tenant, allowance_available=bool(allowance_projects)),
        wallet=WalletView(
            currency=wallet.currency,
            balance=money_text(wallet.balance),
            version=wallet.version,
        ),
        allowance_projects=[
            AllowanceProjectView(project_id=project_id, name=name)
            for project_id, name in allowance_projects
        ],
    )


def closure_check_view(check: ClosureCheck) -> ClosureCheckView:
    """服务层 `ClosureCheck` → 接口视图，逐字段转换（设计 §2「接口」）。"""
    return ClosureCheckView(
        account_status=check.account_status.value,
        balance=money_text(check.balance),
        unresolved_usage_events=check.blockers.usage_events,
        unresolved_ai_usage=check.blockers.ai_usage,
        unresolved_payments=check.blockers.payments,
        unresolved_payment_events=check.blockers.payment_events,
        payment_events_truncated=check.blockers.payment_events_truncated,
        open_subscriptions=check.blockers.open_subscriptions,
        blockers=list(check.codes),
    )


def project_view(project: Project) -> ProjectView:
    return ProjectView(
        id=project.public_id,
        name=project.name,
        description=project.description,
        integration_status=project.integration_status.value,
        status_webhook_configured=project.status_webhook_url is not None,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )
