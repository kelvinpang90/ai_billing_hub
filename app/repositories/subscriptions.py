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

**开通的普通读**（设计闸门 #952 v9 §4「开通的步骤」第 2 步，AIH-TASK-313）：
`get_by_idempotency_key` 与 `get_open_subscription` 都不加锁。⚠️ 调用方必须已在
`READ COMMITTED` 下持有该租户的钱包锁与租户锁：同一客户的开通由钱包锁串行，锁后的
普通读看得到之前已提交的订阅；加锁读会对不存在的键取间隙锁。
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


def get_by_idempotency_key(session: Session, idempotency_key: str) -> ProjectSubscription | None:
    """The subscription opened under this key, whatever its tenant or status. A plain read.

    键全局唯一（`uq_project_subscriptions_idempotency_key`），所以至多一行；
    别的客户用过同一个键也查得到，由调用方按内容指纹判成冲突。
    """
    # ⚠️ `populate_existing=True`：会话里已有的对象也要换成库里刚读到的值。
    statement = (
        select(ProjectSubscription)
        .where(ProjectSubscription.idempotency_key == idempotency_key)
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one_or_none()


def get_open_subscription(
    session: Session, tenant_id: int, project_id: int
) -> ProjectSubscription | None:
    """The project's subscription that is not `ENDED`, if any. A plain read."""
    statement = (
        select(ProjectSubscription)
        .where(open_subscription_of(tenant_id, project_id))
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one_or_none()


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
    "get_by_idempotency_key",
    "get_open_subscription",
    "lock_usable_periods",
    "open_subscription_of",
]
