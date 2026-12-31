"""Portal notification rules (design gate #471 v7 §2「通知规则」, AIH-TASK-126).

一个纯函数：输入一条 outbox 行的 `event_type`、`aggregate_type`、
`payload_json`、`created_at`，输出三者之一：一条通知草稿（`NotificationDraft`）、
不出通知（`NoNotification`）、payload 无效（`InvalidPayload`）。

⚠️ **不读数据库、不写数据库、不记日志。**
租户查找在投递分支（app/tasks/outbox.py）的结算事务里做。
判定只看 payload（事件发生时的快照），不读租户当前的计费模式或余额：
通知说的是当时发生了什么。

⚠️ **先校验、再分类**（设计 §2 规则表「任一 → 无效」那一行对所有事件先适用）：
内部计量租户的 payload 不合法时同样是无效，不是「不出通知」。

**订阅**（设计闸门 #952 v9 §2.6「通知怎么判定」「通知的类型与存储」，AIH-TASK-319）：

- `tenant.subscription_changed` 按 `notice` 出通知（草稿带项目的 public_id），`notice` 为 null
  不出；
- `tenant.billing_status_changed` 多一个入参 `allowance_coverage`：该客户启用的项目在事件版本
  之前「全部、部分、没有」已公布有额度。由投递分支在结算事务里读额度变化历史算出，这里只看
  传进来的值：全部 → 不出，部分 → `_PARTIAL` 类型，没有 → 与现在相同。
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final, TypeGuard

from app.models.notifications import PROJECT_NOTIFICATION_TYPES, NotificationType
from app.models.tenancy import BillingMode, BillingStatus
from app.repositories.wallet import (
    AGGREGATE_TENANT,
    EVENT_BILLING_STATUS_CHANGED,
    EVENT_LOW_BALANCE,
)
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED

# 写入方 `_money_text` 用定点格式，余额可以为负；至多 12 位整数、8 位小数 = `DECIMAL(20,8)`。
# 整串匹配（`fullmatch`）：指数写法、`NaN` / `Infinity`、首尾空白都不算金额。
_MONEY: Final = re.compile(r"-?[0-9]{1,12}(\.[0-9]{1,8})?")

# 停机 / 复机：只有这两个计费状态是已知值。
_STATUS_TYPES: Final = {
    BillingStatus.SUSPENDED.value: NotificationType.SUSPENDED,
    BillingStatus.ACTIVE.value: NotificationType.REACTIVATED,
}
# 部分项目有额度时的停机 / 复机（设计闸门 #952 v9 §2.6）。
_PARTIAL_TYPES: Final = {
    NotificationType.SUSPENDED: NotificationType.SUSPENDED_PARTIAL,
    NotificationType.REACTIVATED: NotificationType.REACTIVATED_PARTIAL,
}
# `billing_mode` 键的已知值恰好这两个（设计 §2）：以后新增的计费模式不会被默默当成预付。
_KNOWN_MODES: Final = (BillingMode.PREPAID.value, BillingMode.INTERNAL_METERED_ONLY.value)
# `tenant.subscription_changed` 的 `notice` 只能是说某一个项目的六种（两个 `_PARTIAL` 除外）。
_NOTICES: Final = {kind.value: kind for kind in PROJECT_NOTIFICATION_TYPES}
# 写入方 `add_subscription_changed` 固定写这五个键。
_SUBSCRIPTION_KEYS: Final = frozenset(
    {"notice", "project_id", "allowance_available", "balance", "status_version"}
)


class AllowanceCoverage(enum.Enum):
    """How many of the tenant's enabled projects had a published allowance just before the
    event's `status_version` (设计闸门 #952 v9 §2.6)."""

    ALL = "ALL"
    SOME = "SOME"
    # 也包括没有启用的项目、事件没有 `status_version`（上线前写的旧行）。
    NONE = "NONE"


@dataclass(frozen=True)
class NotificationDraft:
    """What the delivery branch inserts; `tenant_id` is looked up there, not here."""

    notification_type: NotificationType
    balance: Decimal
    # 只有 LOW_BALANCE 非空。
    threshold: Decimal | None
    # outbox 行的 `created_at`，不取处理时刻（设计 §2「时间」）。
    occurred_at: dt.datetime
    # 项目的 public_id：只有 `PROJECT_NOTIFICATION_TYPES` 非空；内部 id 在投递分支按租户查。
    project_public_id: str | None = None


@dataclass(frozen=True)
class NoNotification:
    """A valid event that produces no notification (an internal metered tenant's transition)."""


@dataclass(frozen=True)
class InvalidPayload:
    """The row cannot be turned into a notification; delivery treats it as a failure.

    `reason` 是固定文本，不带 payload 里的任何值。
    """

    reason: str


type NotificationOutcome = NotificationDraft | NoNotification | InvalidPayload


def parse_money(raw: object, *, non_negative: bool = False) -> Decimal | None:
    """A fixed-point money string as a Decimal, or None if it is not one. Never via float.

    通知邮件的渲染（app/tasks/outbox.py，设计闸门 #559 v2 §2「渲染」）复用同一判定。
    """
    if not isinstance(raw, str) or _MONEY.fullmatch(raw) is None:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if non_negative and value < 0:
        return None
    return value


def _payload(raw: str | None) -> dict[str, object] | None:
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _low_balance(payload: dict[str, object], occurred_at: dt.datetime) -> NotificationOutcome:
    # 不检查计费模式：写入方只对预付客户写这类事件（设计闸门 #433 v2 §2）。
    balance = parse_money(payload.get("balance"))
    if balance is None:
        return InvalidPayload("balance is not a valid amount")
    threshold = parse_money(payload.get("threshold"), non_negative=True)
    if threshold is None:
        return InvalidPayload("threshold is not a valid non-negative amount")
    return NotificationDraft(NotificationType.LOW_BALANCE, balance, threshold, occurred_at)


def is_status_version(raw: object) -> TypeGuard[int]:
    """Whether a payload's `status_version` is a positive integer (JSON `true` is not one).

    投递分支取额度变化历史之前用同一判定。
    """
    return isinstance(raw, int) and not isinstance(raw, bool) and raw > 0


def _billing_status_changed(
    payload: dict[str, object], occurred_at: dt.datetime, coverage: AllowanceCoverage
) -> NotificationOutcome:
    status = payload.get("billing_status")
    if not isinstance(status, str) or status not in _STATUS_TYPES:
        return InvalidPayload("billing_status is not a known value")
    balance = parse_money(payload.get("balance"))
    if balance is None:
        return InvalidPayload("balance is not a valid amount")
    # ⚠️ 没有这个键按预付：键与 `billing_mode` 列同一个提交加入（迁移 0019），
    # 没有它的行只能写于内部计量模式出现之前（设计 §2）。
    # 键存在但为 null 或非字符串 → 无效。
    if "billing_mode" not in payload:
        mode = BillingMode.PREPAID.value
    else:
        mode = payload["billing_mode"]
        if not isinstance(mode, str) or mode not in _KNOWN_MODES:
            return InvalidPayload("billing_mode is not a known value")
    # 没有这个键是上线前写的旧行，按没有额度处理（由投递分支传入 NONE）；
    # 有这个键但不是正整数 → 无效（设计闸门 #952 v9 §2.6）。
    if "status_version" in payload and not is_status_version(payload["status_version"]):
        return InvalidPayload("status_version is not a positive integer")
    # 校验全部通过之后才分类。
    if mode == BillingMode.INTERNAL_METERED_ONLY.value:
        return NoNotification()
    if coverage is AllowanceCoverage.ALL:
        return NoNotification()
    kind = _STATUS_TYPES[status]
    if coverage is AllowanceCoverage.SOME:
        kind = _PARTIAL_TYPES[kind]
    return NotificationDraft(kind, balance, None, occurred_at)


def _subscription_changed(
    payload: dict[str, object], occurred_at: dt.datetime
) -> NotificationOutcome:
    # 写入方固定写五个键：少一个就不是它写的行（`notice` 缺键判无效，不当成 null）。
    if not _SUBSCRIPTION_KEYS <= set(payload):
        return InvalidPayload("a subscription event key is missing")
    notice = payload["notice"]
    kind = _NOTICES.get(notice) if isinstance(notice, str) else None
    if notice is not None and kind is None:
        return InvalidPayload("notice is not a known value")
    project = payload["project_id"]
    if not isinstance(project, str) or not project:
        return InvalidPayload("project_id is not a public id")
    balance = parse_money(payload["balance"])
    if balance is None:
        return InvalidPayload("balance is not a valid amount")
    available = payload["allowance_available"]
    version = payload["status_version"]
    if available is not None and not isinstance(available, bool):
        return InvalidPayload("allowance_available is not a boolean")
    if version is not None and not is_status_version(version):
        return InvalidPayload("status_version is not a positive integer")
    # 两个键同时有值或同时为 null 都有效，与 `notice` 是哪一种无关；只有一个为 null 才无效。
    if (available is None) != (version is None):
        return InvalidPayload("allowance_available and status_version are not set together")
    # 校验全部通过之后才分类。
    if kind is None:
        return NoNotification()
    return NotificationDraft(kind, balance, None, occurred_at, project)


def notification_for(
    *,
    event_type: str,
    aggregate_type: str,
    payload_json: str | None,
    created_at: dt.datetime,
    allowance_coverage: AllowanceCoverage,
) -> NotificationOutcome:
    """The notification an outbox row stands for (设计 §2 规则表).

    `allowance_coverage` 只对 `tenant.billing_status_changed` 有意义，其余事件不看它。
    """
    if aggregate_type != AGGREGATE_TENANT:
        return InvalidPayload("aggregate_type is not tenant")
    payload = _payload(payload_json)
    if payload is None:
        return InvalidPayload("payload is not a JSON object")
    if event_type == EVENT_LOW_BALANCE:
        return _low_balance(payload, created_at)
    if event_type == EVENT_BILLING_STATUS_CHANGED:
        return _billing_status_changed(payload, created_at, allowance_coverage)
    if event_type == EVENT_SUBSCRIPTION_CHANGED:
        return _subscription_changed(payload, created_at)
    return InvalidPayload("event_type has no notification rule")


__all__ = [
    "AllowanceCoverage",
    "InvalidPayload",
    "NoNotification",
    "NotificationDraft",
    "NotificationOutcome",
    "is_status_version",
    "notification_for",
    "parse_money",
]
