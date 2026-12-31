"""Project subscription reads for the effective status (design gate #952 v9 §2.4).

只读已公布的 `allowance_available`：不比较额度、不查价格，也不扣款。写入方（开通、续期、扫描）归
后续任务。

⚠️ **只做普通读，不加锁**：调用方需要与租户状态同一时刻的值时，自己在租户行锁内或同一个事务里调用
（设计 §2.6「通知怎么判定」）。按项目的读取一律带 `tenant_id`（INV-8）。

一个项目至多一份未结束的订阅（`open_slot` 唯一约束），欠费或已结束的订阅由 CHECK 保证不会是
「有额度」，所以这里按 `status <> ENDED` 取到的那一行就是全部。
"""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.subscriptions import ProjectSubscription, SubscriptionStatus


def allowance_available(session: Session, tenant_id: int, project_id: int) -> bool:
    """The project's published allowance flag; `False` when it has no open subscription."""
    value = session.scalar(
        select(ProjectSubscription.allowance_available).where(
            ProjectSubscription.tenant_id == tenant_id,
            ProjectSubscription.project_id == project_id,
            ProjectSubscription.status != SubscriptionStatus.ENDED,
        )
    )
    return bool(value)


def allowance_by_project(session: Session, tenant_id: int) -> Mapping[int, bool]:
    """Internal project id → published allowance flag, for every open subscription of the tenant.

    一次查询读出；没有未结束订阅的项目不在结果里，调用方按 `False` 处理。
    """
    rows = session.execute(
        select(ProjectSubscription.project_id, ProjectSubscription.allowance_available).where(
            ProjectSubscription.tenant_id == tenant_id,
            ProjectSubscription.status != SubscriptionStatus.ENDED,
        )
    )
    return {int(project_id): bool(available) for project_id, available in rows}


__all__ = ["allowance_available", "allowance_by_project"]
