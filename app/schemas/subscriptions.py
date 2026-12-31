"""Request and response shapes for the admin subscription endpoints (design gate #952 v9 §2.5).

实现登记为 AIH-TASK-322；规则全在 app/services/subscriptions.py，这里只管形状。

⚠️ **金额只收十进制 JSON 字符串**（INV-10）：至多 12 位整数、8 位小数，没有符号、没有指数，
**不舍入**（§2.1「金额上限与现有接口一致」）。月费 ≥ 0，额度 > 0。JSON 数字一律 422：浮点数进不来。

⚠️ 开通的幂等键只收小写 uuid（与手工调账同一个写法）：MySQL 上键列是二进制排序规则，大小写不同就是
不同的键。自助接口的键另有前缀，不经这里。

⚠️ 请求体 `extra="forbid"`：不能带客户、项目、状态、`created_by` 或任何 id。客户与项目只来自路径，
操作者只来自令牌（INV-8）。

⚠️ 响应模型是字段白名单（§2.5「管理端返回的订阅字段」）：不返回幂等键、请求指纹与内部 id。
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Annotated, Final

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from app.models.subscriptions import SubscriptionPeriod
from app.schemas.customers import Page, money_text
from app.services.subscriptions import SubscriptionView

# 整数部分 1–12 位，小数 1–8 位，不带符号。⚠️ 用 [0-9] 而不是 \d：\d 还认全角与其他文字的数字。
_MONEY_PATTERN: Final = re.compile(r"[0-9]{1,12}(\.[0-9]{1,8})?")
_IDEMPOTENCY_KEY_PATTERN: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _parse_money(value: object) -> Decimal:
    """A non-negative decimal string → `Decimal`, never through float."""
    # 422 只列字段名，不回显值（app/core/errors.py），所以这里的文案里也不放值。
    if not isinstance(value, str):
        raise ValueError("must be a JSON string")
    if _MONEY_PATTERN.fullmatch(value) is None:
        raise ValueError("is not a decimal with at most 12 integer and 8 fraction digits")
    return Decimal(value)


def _parse_allowance(value: object) -> Decimal:
    amount = _parse_money(value)
    if amount.is_zero():
        raise ValueError("must be greater than zero")
    return amount


_MONEY_SCHEMA: Final = {"type": "string", "pattern": _MONEY_PATTERN.pattern}
# 月费 ≥ 0：填 0 表示在平台外收，平台只发额度（§10 第 1 条）。
_Fee = Annotated[Decimal, BeforeValidator(_parse_money), WithJsonSchema(_MONEY_SCHEMA)]
_Allowance = Annotated[Decimal, BeforeValidator(_parse_allowance), WithJsonSchema(_MONEY_SCHEMA)]
# 去掉首尾空白后长度 1–255：写进审计的 `reason` 列。只写业务说明，不写个人数据。
_Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class OpenSubscriptionRequest(BaseModel):
    """`POST …/subscription`：开通并立即收第一期。"""

    model_config = ConfigDict(extra="forbid")

    monthly_fee: _Fee
    allowance_amount: _Allowance
    reason: _Reason
    idempotency_key: str

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def _lowercase_uuid(cls, value: object) -> object:
        if not isinstance(value, str) or _IDEMPOTENCY_KEY_PATTERN.fullmatch(value) is None:
            raise ValueError("idempotency_key must be a lowercase uuid")
        return value


class ChangeSubscriptionTermsRequest(BaseModel):
    """`PATCH …/subscription`：改下一期起的月费或额度（§2.5「改条款的请求」）。

    至少给一个，都没给 422；只给一个时另一个不变。显式的 `null` 是 422：「不改」就是不带这个字段。
    """

    model_config = ConfigDict(extra="forbid")

    monthly_fee: _Fee | None = None
    allowance_amount: _Allowance | None = None
    reason: _Reason

    @field_validator("monthly_fee", "allowance_amount", mode="before")
    @classmethod
    def _not_null(cls, value: object) -> object:
        # 只对显式传入的值运行（默认值不校验），所以「没带」与「带了 null」分得开。
        if value is None:
            raise ValueError("must not be null")
        return value

    @model_validator(mode="after")
    def _at_least_one_term(self) -> ChangeSubscriptionTermsRequest:
        if self.monthly_fee is None and self.allowance_amount is None:
            raise ValueError("give monthly_fee, allowance_amount or both")
        return self


class SubscriptionReasonRequest(BaseModel):
    """`POST …/subscription/cancel` 与 `…/resume`：只有原因。"""

    model_config = ConfigDict(extra="forbid")

    reason: _Reason


class AdminSubscriptionView(BaseModel):
    """§2.5 的十三个订阅字段。金额是恰好 8 位小数的字符串；时刻是 UTC，不带时区。"""

    subscription_id: str
    project_id: str
    status: str
    monthly_fee: str
    allowance_amount: str
    allowance_available: bool
    cancel_at_period_end: bool
    next_charge_at: dt.datetime | None
    current_ends_at: dt.datetime
    shortfall_at: dt.datetime | None
    past_due_at: dt.datetime | None
    ended_at: dt.datetime | None
    created_at: dt.datetime


class SubscriptionPeriodView(BaseModel):
    """§2.5 的九个账期字段：收费当时的快照与已用额度。"""

    sequence: int
    starts_at: dt.datetime
    ends_at: dt.datetime
    usable_from: dt.datetime
    fee: str
    allowance_granted: str
    allowance_used: str
    warned_at: dt.datetime | None
    exhausted_at: dt.datetime | None


class ProjectSubscriptionView(BaseModel):
    """`GET …/subscription`：未结束的那份，没有就最近一份；从没有过时 `subscription` 为 `null`。"""

    subscription: AdminSubscriptionView | None
    periods: Page[SubscriptionPeriodView]


def admin_subscription_view(view: SubscriptionView) -> AdminSubscriptionView:
    return AdminSubscriptionView(
        subscription_id=view.subscription_id,
        project_id=view.project_id,
        status=view.status.value,
        monthly_fee=money_text(view.monthly_fee),
        allowance_amount=money_text(view.allowance_amount),
        allowance_available=view.allowance_available,
        cancel_at_period_end=view.cancel_at_period_end,
        next_charge_at=view.next_charge_at,
        current_ends_at=view.current_ends_at,
        shortfall_at=view.shortfall_at,
        past_due_at=view.past_due_at,
        ended_at=view.ended_at,
        created_at=view.created_at,
    )


def period_view(row: SubscriptionPeriod) -> SubscriptionPeriodView:
    return SubscriptionPeriodView(
        sequence=row.sequence,
        starts_at=row.starts_at,
        ends_at=row.ends_at,
        usable_from=row.usable_from,
        fee=money_text(row.fee),
        allowance_granted=money_text(row.allowance_granted),
        allowance_used=money_text(row.allowance_used),
        warned_at=row.warned_at,
        exhausted_at=row.exhausted_at,
    )


def project_subscription_view(
    subscription: SubscriptionView | None,
    periods: Sequence[SubscriptionPeriod],
    *,
    page: int,
    page_size: int,
    total: int,
) -> ProjectSubscriptionView:
    return ProjectSubscriptionView(
        subscription=admin_subscription_view(subscription) if subscription is not None else None,
        periods=Page[SubscriptionPeriodView](
            items=[period_view(row) for row in periods],
            page=page,
            page_size=page_size,
            total=total,
        ),
    )


__all__ = [
    "AdminSubscriptionView",
    "ChangeSubscriptionTermsRequest",
    "OpenSubscriptionRequest",
    "ProjectSubscriptionView",
    "SubscriptionPeriodView",
    "SubscriptionReasonRequest",
    "admin_subscription_view",
    "period_view",
    "project_subscription_view",
]
