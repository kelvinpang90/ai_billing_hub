"""Project subscription reads for the effective status (design gate #952 v9 §2.4, AIH-TASK-309).

⚠️ **只做普通读**：不加锁、不比较额度、不读账期。放行只看已公布的 `allowance_available`；它的
每次变化都在租户行锁内推进 `status_version`，所以与租户状态在同一个事务里读到的值彼此对应。

⚠️ **只认未结束的那份**：按 `open_slot = project_id` 定位（唯一索引，已结束的 `open_slot` 为空、
查不到）。没有未结束的订阅就是没有额度（`False`）。`PAST_DUE` 的 `allowance_available` 由 CHECK
保证为假。

读取一律带 `tenant_id`：别的租户的项目与不存在的一样，没有额度（INV-8）。
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, select
from sqlalchemy.orm import Session

from app.models.subscriptions import ProjectSubscription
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


__all__ = ["allowance_available", "allowance_by_project", "open_subscription_of"]
