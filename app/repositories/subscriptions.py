"""Project subscription reads for the effective status (design gate #952 v9 §2.4, AIH-TASK-309).

⚠️ **只做普通读**：不加锁、不比较额度、不读账期。放行只看已公布的 `allowance_available`；它的
每次变化都在租户行锁内推进 `status_version`，所以与租户状态在同一个事务里读到的值彼此对应。

⚠️ **只认未结束的那份**：按 `open_slot = project_id` 定位（唯一索引，已结束的 `open_slot` 为空、
查不到）。没有未结束的订阅就是没有额度（`False`）。`PAST_DUE` 的 `allowance_available` 由 CHECK
保证为假。

读取一律带 `tenant_id`：别的租户的项目与不存在的一样，没有额度（INV-8）。

**用量扣额度**（设计闸门 #952 v9 §2.3，AIH-TASK-312）：`lock_usable_periods` 是唯一的例外，按
`ends_at` 升序 `FOR UPDATE` 读该项目可动用的账期。⚠️ 调用方必须已持有该租户的钱包锁（次序：钱包 →
账期 → 租户）；它不读、不锁 `project_subscriptions`。
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, select
from sqlalchemy.orm import Session

from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod
from app.models.tenancy import Project


def open_subscription_of(
    tenant_id: SQLColumnExpression[int] | int, project_id: SQLColumnExpression[int] | int
) -> ColumnElement[bool]:
    """The condition that picks the project's open subscription; also a JOIN's ON clause."""
    return and_(
        ProjectSubscription.open_slot == project_id,
        ProjectSubscription.tenant_id == tenant_id,
    )


def allowance_available(session: Session, tenant_id: int, project_id: int) -> bool:
    """The published `allowance_available` of the project's open subscription.

    没有未结束的订阅就是 `False`。
    """
    value = session.execute(
        select(ProjectSubscription.allowance_available).where(
            open_subscription_of(tenant_id, project_id)
        )
    ).scalar_one_or_none()
    return bool(value)


def allowance_by_project(session: Session, tenant_id: int) -> dict[int, bool]:
    """Every project of the tenant (internal id) → its published allowance, in one read.

    没有未结束订阅的项目也在里面，值为 `False`。
    """
    rows = session.execute(
        select(Project.id, ProjectSubscription.allowance_available)
        .select_from(Project)
        .outerjoin(ProjectSubscription, open_subscription_of(Project.tenant_id, Project.id))
        .where(Project.tenant_id == tenant_id)
    ).all()
    return {int(project_id): bool(available) for project_id, available in rows}


def lock_usable_periods(
    session: Session, *, tenant_id: int, project_id: int, occurred_at: dt.datetime
) -> list[SubscriptionPeriod]:
    """The project's periods with `usable_from ≤ occurred_at < ends_at`, by `ends_at`, locked.

    最多两期（本期与已提前收费的下一期）。不看订阅的状态：上一期的用量晚到，订阅已转 `PAST_DUE`
    或 `ENDED` 也照样用那一期剩下的额度（§2.2）。走索引 `(project_id, ends_at)`。
    """
    # ⚠️ `populate_existing=True`：锁拿到了，读到的也必须是库里的当前值。
    statement = (
        select(SubscriptionPeriod)
        .where(
            SubscriptionPeriod.project_id == project_id,
            SubscriptionPeriod.tenant_id == tenant_id,
            SubscriptionPeriod.ends_at > occurred_at,
            SubscriptionPeriod.usable_from <= occurred_at,
        )
        .order_by(SubscriptionPeriod.ends_at, SubscriptionPeriod.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(session.execute(statement).scalars().all())


__all__ = [
    "allowance_available",
    "allowance_by_project",
    "lock_usable_periods",
    "open_subscription_of",
]
