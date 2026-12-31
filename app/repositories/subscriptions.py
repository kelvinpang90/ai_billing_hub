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

**改条款、取消、撤回**（设计闸门 #952 v9 §2.5、§4，AIH-TASK-314）：
`lock_open_subscription` 是这些事务的第一把锁（次序：订阅 → 钱包 → 账期 → 租户 → 项目），
`lock_unexpired_periods` 是第三把；`has_subscription` 是普通读，
只用来在没有未结束的订阅时分出 409 `SUBSCRIPTION_ENDED` 与 404。

**关户与开通内部计量**（设计闸门 #952 v9 §2.6、§4，AIH-TASK-315）：`count_open_subscriptions`
与 `tenant_has_subscription` 按租户读，都是普通读。⚠️ 调用方必须已持有该租户的钱包锁与租户锁，
且本事务在拿到这两把锁之前没有做过普通读（REPEATABLE READ 的快照在第一次普通读时建立）：订阅的
新增与状态变化都在钱包锁内提交，锁后建立的快照看得到之前已提交的全部。
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, func, select
from sqlalchemy.orm import Session

from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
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


def lock_open_subscription(
    session: Session, tenant_id: int, project_id: int
) -> ProjectSubscription | None:
    """`SELECT … FOR UPDATE` the project's subscription that is not `ENDED`, refreshed.

    按唯一的 `open_slot` 定位，只锁这一行。⚠️ 等锁期间对方可能把它结束了：调用方拿到之后仍要看
    `status`。
    """
    # ⚠️ `populate_existing=True`：锁拿到了，读到的也必须是库里的当前值。
    statement = (
        select(ProjectSubscription)
        .where(open_subscription_of(tenant_id, project_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one_or_none()


def has_subscription(session: Session, tenant_id: int, project_id: int) -> bool:
    """Whether the project has ever had a subscription, in any status. A plain read."""
    statement = (
        select(ProjectSubscription.id)
        .where(
            ProjectSubscription.project_id == project_id,
            ProjectSubscription.tenant_id == tenant_id,
        )
        .limit(1)
    )
    return session.execute(statement).first() is not None


def count_open_subscriptions(session: Session, tenant_id: int) -> int:
    """How many of the tenant's subscriptions are not `ENDED` (every project). A plain read."""
    statement = (
        select(func.count())
        .select_from(ProjectSubscription)
        .where(
            ProjectSubscription.tenant_id == tenant_id,
            ProjectSubscription.status != SubscriptionStatus.ENDED,
        )
    )
    return int(session.execute(statement).scalar_one())


def tenant_has_subscription(session: Session, tenant_id: int) -> bool:
    """Whether the tenant has ever had a subscription, in any status, on any project.

    A plain read.
    """
    statement = (
        select(ProjectSubscription.id).where(ProjectSubscription.tenant_id == tenant_id).limit(1)
    )
    return session.execute(statement).first() is not None


def lock_unexpired_periods(
    session: Session, subscription: ProjectSubscription, now: dt.datetime
) -> list[SubscriptionPeriod]:
    """The subscription's periods with `ends_at > now`, by `ends_at`, locked (`FOR UPDATE`).

    最多两期（本期与已提前收费的下一期）。⚠️ 调用方必须已持有这份订阅的行锁与该租户的钱包锁。
    """
    statement = (
        select(SubscriptionPeriod)
        .where(
            SubscriptionPeriod.subscription_id == subscription.id,
            SubscriptionPeriod.tenant_id == subscription.tenant_id,
            SubscriptionPeriod.project_id == subscription.project_id,
            SubscriptionPeriod.ends_at > now,
        )
        .order_by(SubscriptionPeriod.ends_at, SubscriptionPeriod.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(session.execute(statement).scalars().all())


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
    "count_open_subscriptions",
    "get_by_idempotency_key",
    "get_open_subscription",
    "has_subscription",
    "lock_open_subscription",
    "lock_unexpired_periods",
    "lock_usable_periods",
    "open_subscription_of",
    "tenant_has_subscription",
]
