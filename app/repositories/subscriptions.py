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

**扫描**（设计闸门 #952 v9 §4「扫描的步骤」，AIH-TASK-316）：`sweep_candidates` 是第 1 步的普通读，
在单独的事务里做完就关闭；`lock_subscription_skip_locked` 是每份订阅事务的第一句（`SKIP LOCKED`），
之后与改条款同一条次序：钱包 → `lock_unexpired_periods` → 租户 → 项目。

**关户与开通内部计量**（设计闸门 #952 v9 §2.6、§4，AIH-TASK-315）：`count_open_subscriptions`
与 `tenant_has_subscription` 按租户读，都是普通读。⚠️ 调用方必须已持有该租户的钱包锁与租户锁，
且本事务在拿到这两把锁之前没有做过普通读（REPEATABLE READ 的快照在第一次普通读时建立）：订阅的
新增与状态变化都在钱包锁内提交，锁后建立的快照看得到之前已提交的全部。

**停机与复机通知**（设计闸门 #952 v9 §2.6「通知怎么判定」，AIH-TASK-319）：
`allowance_before_version` 是投递分支结算事务里的普通读，不加锁。历史行只追加、版本条件固定，
所以同一条事件不论消费几次都读到同一个答案；唯一会变的是项目启用与否。

**低余额邮件**（设计闸门 #952 v9 §2.6，AIH-TASK-320）：`has_enabled_allowance` 也是结算事务里的
普通读，读的是结算那一刻已公布的值（设计写明「结算这条事件时读」）。

**租户级显示**（设计闸门 #952 v9 §2.4，AIH-TASK-321）：`allowance_projects`（客户详情）与
`tenants_with_enabled_allowance`（客户列表，一页一次）与 `has_enabled_allowance` 同一口径：启用的
项目、未结束的订阅、已公布有额度。普通读，只用于显示，不进出站事件与放行判定。

**管理端 GET**（设计闸门 #952 v9 §2.5「管理端 GET」，AIH-TASK-322）：`subscription_to_show`
取未结束的那份，没有就取最近一份（按 `id` 最大）；`list_periods` 与 `count_periods` 只读这一份
订阅的账期，按 `sequence` 从大到小分页。都是普通读，不加锁。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.models.subscriptions import (
    ProjectSubscription,
    SubscriptionAllowanceChange,
    SubscriptionPeriod,
    SubscriptionStatus,
)
from app.models.tenancy import IntegrationStatus, Project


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


def allowance_before_version(session: Session, tenant_id: int, status_version: int) -> list[bool]:
    """Whether each enabled project of the tenant had an allowance just before `status_version`.

    每个启用的项目一个值：取 `subscription_allowance_changes` 里该项目版本**小于** `status_version`
    的最后一行（跨该项目先后的几份订阅），没有就是没有额度（`False`）。没有启用的项目时为空。
    A plain read.
    """
    change = SubscriptionAllowanceChange
    last_before = (
        select(change.available)
        .where(
            change.tenant_id == Project.tenant_id,
            change.project_id == Project.id,
            change.status_version < status_version,
        )
        .order_by(change.status_version.desc(), change.id.desc())
        .limit(1)
        .correlate(Project)
        .scalar_subquery()
    )
    rows = session.execute(
        select(Project.id, last_before)
        .where(
            Project.tenant_id == tenant_id,
            Project.integration_status == IntegrationStatus.ENABLED,
        )
        .order_by(Project.id)
    ).all()
    return [bool(available) for _project_id, available in rows]


def has_enabled_allowance(session: Session, tenant_id: int) -> bool:
    """Whether any enabled project of the tenant has a published allowance now. A plain read.

    低余额邮件（设计闸门 #952 v9 §2.6，AIH-TASK-320）在结算事件的事务里读：只看未结束的那份订阅
    已公布的值，与租户级显示的 `allowance_projects` 同一口径。
    """
    statement = (
        select(Project.id)
        .join(ProjectSubscription, open_subscription_of(Project.tenant_id, Project.id))
        .where(
            Project.tenant_id == tenant_id,
            Project.integration_status == IntegrationStatus.ENABLED,
            ProjectSubscription.allowance_available.is_(True),
        )
        .limit(1)
    )
    return session.execute(statement).first() is not None


def allowance_projects(session: Session, tenant_id: int) -> list[tuple[str, str]]:
    """`(project public_id, name)` of the tenant's enabled projects with a published allowance.

    租户级显示（设计闸门 #952 v9 §2.4，AIH-TASK-321）：客户详情的 `allowance_projects`，与
    `has_enabled_allowance` 同一口径。按项目的内部 id 升序（最早建的在前）。A plain read.
    ⚠️ 只用于显示：不进出站事件、不决定放行与通知。
    """
    statement = (
        select(Project.public_id, Project.name)
        .join(ProjectSubscription, open_subscription_of(Project.tenant_id, Project.id))
        .where(
            Project.tenant_id == tenant_id,
            Project.integration_status == IntegrationStatus.ENABLED,
            ProjectSubscription.allowance_available.is_(True),
        )
        .order_by(Project.id)
    )
    return [(str(public_id), str(name)) for public_id, name in session.execute(statement)]


def tenants_with_enabled_allowance(session: Session, tenant_ids: Collection[int]) -> set[int]:
    """Which of `tenant_ids` have an enabled project with a published allowance, in one read.

    客户列表（AIH-TASK-321）用它一次取完一页，语句数不随客户数增加。空集合不查库。A plain read.
    """
    if not tenant_ids:
        return set()
    statement = (
        select(Project.tenant_id)
        .join(ProjectSubscription, open_subscription_of(Project.tenant_id, Project.id))
        .where(
            Project.tenant_id.in_(list(tenant_ids)),
            Project.integration_status == IntegrationStatus.ENABLED,
            ProjectSubscription.allowance_available.is_(True),
        )
        .distinct()
    )
    return {int(tenant_id) for tenant_id in session.execute(statement).scalars()}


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


def subscription_to_show(
    session: Session, tenant_id: int, project_id: int
) -> ProjectSubscription | None:
    """The project's open subscription, else its newest one (largest `id`), else `None`.

    A plain read（管理端 GET）。
    """
    current = get_open_subscription(session, tenant_id, project_id)
    if current is not None:
        return current
    statement = (
        select(ProjectSubscription)
        .where(
            ProjectSubscription.project_id == project_id,
            ProjectSubscription.tenant_id == tenant_id,
        )
        .order_by(ProjectSubscription.id.desc())
        .limit(1)
    )
    return session.execute(statement).scalar_one_or_none()


def _periods_of(subscription: ProjectSubscription) -> ColumnElement[bool]:
    return and_(
        SubscriptionPeriod.subscription_id == subscription.id,
        SubscriptionPeriod.tenant_id == subscription.tenant_id,
        SubscriptionPeriod.project_id == subscription.project_id,
    )


def list_periods(
    session: Session, subscription: ProjectSubscription, *, offset: int, limit: int
) -> list[SubscriptionPeriod]:
    """One page of the subscription's periods, newest first (`sequence` descending).

    A plain read.
    """
    # 边界由接口层校验（422）；这里只挡住调用方写错。
    if offset < 0 or limit < 1:
        raise ValueError("offset must not be negative and limit must be at least 1")
    statement = (
        select(SubscriptionPeriod)
        .where(_periods_of(subscription))
        .order_by(SubscriptionPeriod.sequence.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(session.execute(statement).scalars().all())


def count_periods(session: Session, subscription: ProjectSubscription) -> int:
    """How many periods the subscription has. A plain read."""
    statement = (
        select(func.count()).select_from(SubscriptionPeriod).where(_periods_of(subscription))
    )
    return int(session.execute(statement).scalar_one())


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


def sweep_candidates(session: Session, now: dt.datetime) -> list[tuple[int, str]]:
    """`(id, public_id)` of every subscription not `ENDED`, in the scan's order. A plain read.

    设计闸门 #952 v9 §4「扫描的步骤」第 1 步（AIH-TASK-316）：先是已到收费或结束时刻的
    （`next_charge_at ≤ now`、`current_ends_at ≤ now`，以及 `PAST_DUE`：它随时可能恢复或满 30 天），
    再是其余的，各按 `id` 升序。不设上限。结果只当线索：每份在自己的事务里加锁重读。
    """
    due = or_(
        ProjectSubscription.status == SubscriptionStatus.PAST_DUE,
        ProjectSubscription.next_charge_at <= now,
        ProjectSubscription.current_ends_at <= now,
    )
    statement = (
        select(ProjectSubscription.id, ProjectSubscription.public_id)
        .where(ProjectSubscription.status != SubscriptionStatus.ENDED)
        .order_by(case((due, 0), else_=1), ProjectSubscription.id)
    )
    return [(int(row.id), str(row.public_id)) for row in session.execute(statement)]


def lock_subscription_skip_locked(
    session: Session, subscription_id: int
) -> ProjectSubscription | None:
    """`SELECT … FOR UPDATE SKIP LOCKED` one subscription by id, refreshed.

    别的事务正持有这一行时立即返回 `None`（扫描跳过它，下一轮再来）。不看状态：已 `ENDED` 的也照样
    返回，由调用方判断。SQLite 没有行锁，照常读出。
    """
    statement = (
        select(ProjectSubscription)
        .where(ProjectSubscription.id == subscription_id)
        .with_for_update(skip_locked=True)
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
    "allowance_before_version",
    "allowance_by_project",
    "allowance_projects",
    "count_open_subscriptions",
    "count_periods",
    "get_by_idempotency_key",
    "get_open_subscription",
    "has_enabled_allowance",
    "has_subscription",
    "list_periods",
    "lock_open_subscription",
    "lock_subscription_skip_locked",
    "lock_unexpired_periods",
    "lock_usable_periods",
    "open_subscription_of",
    "subscription_to_show",
    "sweep_candidates",
    "tenant_has_subscription",
    "tenants_with_enabled_allowance",
]
