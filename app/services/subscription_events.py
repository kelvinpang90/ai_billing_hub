"""The one writer of `tenant.subscription_changed` outbox rows (design gate #952 v9 §2.6).

订阅相关的通知都由这一种出站事件派生，`aggregate_type` 为 `tenant`。payload 固定五个键：

- `notice`：§2.6 表里除两个 `_PARTIAL` 以外的六种之一，或 `None`（照常结算，不出通知）；
- `project_id`：项目的 public_id；
- `allowance_available`、`status_version`：这次改了公布值时是改后的值与推进后的版本，否则两个都是
  `None`（例如用量处理写的 80% 通知：用量处理不读订阅行）。⚠️ 两个键总是同时有值或同时为 `None`；
- `balance`：钱包锁内的余额（定点写法）。

⚠️ 只 add，不 flush、不 commit：与调用方的状态变化同一个事务提交（INV-13）。payload 里没有成本、
毛利、金额以外的个人数据（INV-7）。调用方：

- 用量处理的 `ALLOWANCE_WARNING`（AIH-TASK-312），两个公布值键为 `None`；
- app/services/subscriptions.py 的 `publish_allowance`（AIH-TASK-313）：每次公布值
  变化恰好一行，两个键有值，经 `bump_status_version` 的 `make_event` 写入；
- 同一模块的 `cancel_subscription`（AIH-TASK-314）：管理员取消欠费的订阅，`SUBSCRIPTION_ENDED`。
  欠费的订阅本来就没有额度，公布值不变、不推进版本，所以两个公布值键为 `None`（§2.6）；
- app/services/subscription_sweep.py 的扫描（AIH-TASK-316）：`SUBSCRIPTION_PAYMENT_DUE`
  （钱不够续期，同一期只一次），以及原来就没有额度时转欠费、结束的
  `SUBSCRIPTION_PAST_DUE`、`SUBSCRIPTION_ENDED`，两个公布值键为 `None`；
  公布值有变化的那几种（含 `ALLOWANCE_EXHAUSTED`）经 `publish_allowance` 写。
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from typing import Final

from sqlalchemy.orm import Session

from app.models.auth import DomainOutbox, OutboxStatus
from app.models.notifications import PROJECT_NOTIFICATION_TYPES, NotificationType
from app.models.tenancy import Tenant

# ⚠️ 投递任务按这个字符串选处理器，改名等于让已经躺在 domain_outbox 里的行认不出自己。
EVENT_SUBSCRIPTION_CHANGED: Final = "tenant.subscription_changed"
AGGREGATE_TENANT: Final = "tenant"


def add_subscription_changed(
    session: Session,
    *,
    tenant: Tenant,
    project_public_id: str,
    notice: NotificationType | None,
    balance: Decimal,
    allowance_available: bool | None,
    status_version: int | None,
    now: dt.datetime,
) -> DomainOutbox:
    """Add one PENDING `tenant.subscription_changed` row to the caller's transaction."""
    if notice is not None and notice not in PROJECT_NOTIFICATION_TYPES:
        raise ValueError("notice must be a project notification type")
    if (allowance_available is None) != (status_version is None):
        raise ValueError("allowance_available and status_version are set together or not at all")
    payload = {
        "notice": notice.value if notice is not None else None,
        "project_id": project_public_id,
        "allowance_available": allowance_available,
        "balance": format(balance, "f"),
        "status_version": status_version,
    }
    row = DomainOutbox(
        event_type=EVENT_SUBSCRIPTION_CHANGED,
        aggregate_type=AGGREGATE_TENANT,
        aggregate_id=tenant.public_id,
        payload_json=json.dumps(payload, sort_keys=True),
        status=OutboxStatus.PENDING,
        attempt_count=0,
        next_retry_at=now,
        created_at=now,
    )
    session.add(row)
    return row


__all__ = ["AGGREGATE_TENANT", "EVENT_SUBSCRIPTION_CHANGED", "add_subscription_changed"]
