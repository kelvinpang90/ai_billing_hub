"""Opening a project subscription, and the two writers it shares.

设计闸门 #952 v9，AIH-TASK-313（S6b 的第一半）：管理员开通（§4「开通的步骤」），
以及两个共用函数。

- `publish_allowance`：公布「本项目有没有额度」（§2.4「谁来改它」）。值没变就
  什么都不写；变了就在调用方已持有的租户行锁内，经 `bump_status_version` 推进
  版本并写一行 `tenant.subscription_changed`（由无变有、锁内 `billing_status`
  为 `SUSPENDED` 时 `notice = ALLOWANCE_RESTORED`），再写一行
  `subscription_allowance_changes`（版本号是推进之后的值）与一条
  `SUBSCRIPTION_ALLOWANCE_CHANGED` 审计。
- `charge_period`：收费与建账期，开通、续期与 `PAST_DUE` 恢复共用（续期与恢复
  由 AIH-TASK-316 接上）。次序写死：插入账期 → 订阅行跟上这一期 → 公布
  「有额度」→ 最后经 `post_transaction` 扣月费。**先公布、后扣费**：扣到 0 时
  停机事件的版本一定大于「有额度」的版本（§4「并发与幂等」）。月费为 0 不写
  账本行（账本不收 0 金额）。

**开通**（`open_subscription`）：

0. 单独的只读事务：客户与项目存在（否则 404），取内部 id，读完就关闭；
1. 主事务：MySQL 上本会话第一句设 `READ COMMITTED`（写法照
   app/services/usage_rebill.py），然后锁钱包、锁租户（`FOR UPDATE`）、锁项目
   （`FOR SHARE`），与 §4「加锁次序」一致；开通不锁已有的订阅行；
2. 普通读，**先判幂等键**：同键同内容返回那份订阅**现在**的状态
   （`created = False`，哪怕它已改过条款、已结束）；同键不同内容 409
   `IDEMPOTENCY_CONFLICT`。没有这个键，再判该项目有未结束的订阅：409
   `SUBSCRIPTION_ALREADY_OPEN`；
3. 判定可收费（`check_chargeable`）：`ACCOUNT_CLOSED` 先于
   `SUBSCRIPTION_NOT_ELIGIBLE`，最后 `SUBSCRIPTION_INSUFFICIENT_BALANCE`。
   判定在任何插入之前，失败时什么都没写；
4. 插入订阅行与 `SUBSCRIPTION_OPENED` 审计，再 `charge_period`，提交。

撞唯一约束（幂等键，或「一个项目一份未结束的订阅」）时整个事务回滚，开新事务
按第 2 步重判一次：重放、`IDEMPOTENCY_CONFLICT` 或 `SUBSCRIPTION_ALREADY_OPEN`；
判不出来就原样抛出。同一客户的开通由钱包锁串行，这条路只在不同客户用了同一个
键时才走到。锁等待超时与死锁（`OperationalError`）不重试，同键重发即可。

⚠️ 管理员开通时 `created_by` 必填：`actor` 没有 id 就拒绝（列允许为空，是给
自助接口留的）。
⚠️ 时间一律由 `clock` 注入，拿到锁之后才取、截到整秒。不写日志；错误消息不带
金额。全程 `Decimal`。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import session_scope
from app.core.errors import AppError
from app.models.auth import AuditAction, DomainOutbox, User, UserRole
from app.models.base import MONEY_SCALE
from app.models.notifications import NotificationType
from app.models.subscriptions import (
    IDEMPOTENCY_KEY_LENGTH,
    ProjectSubscription,
    SubscriptionAllowanceChange,
    SubscriptionPeriod,
    SubscriptionStatus,
)
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    BillingStatus,
    IntegrationStatus,
    Project,
    Tenant,
)
from app.models.wallet import ReferenceType, TransactionType, Wallet
from app.repositories import subscriptions as subscription_repository
from app.repositories import tenancy
from app.repositories.wallet import (
    TenantClosed,
    fits_money,
    lock_tenant,
    lock_wallet,
    post_transaction,
)
from app.schemas.customers import money_text
from app.services import subscription_events
from app.services.auth import RequestContext, record_audit
from app.services.customers import CustomerNotFound
from app.services.integration_access import ProjectNotFound
from app.services.project_integration import AccountClosed
from app.services.subscription_rules import NewPeriod, affordable, eligible, first_period

# 审计的 entity_type；entity_id 是订阅的 public_id（§2.5「审计动作」）。
ENTITY_SUBSCRIPTION: Final = "subscription"
# 扫描写的审计没有操作者（与计费状态跃迁同一个角色名）。
SYSTEM_ACTOR_ROLE: Final = "SYSTEM"
# 与 `audit_logs.reason` 的列宽一致。
REASON_LENGTH: Final = 255
# 没有请求的写入方（扫描）用它记审计。
SYSTEM_CONTEXT: Final = RequestContext(ip_address=None, user_agent=None)

_QUANTUM: Final = Decimal(1).scaleb(-MONEY_SCALE)
_ZERO: Final = Decimal(0)
# 唯一约束冲突的识别：MySQL 的消息带约束名，SQLite 的带「表.列」。
_UNIQUE_MARKERS: Final = (
    "uq_project_subscriptions_idempotency_key",
    "project_subscriptions.idempotency_key",
    "ux_project_subscriptions_open_slot",
    "project_subscriptions.open_slot",
)

# 取当前时间（不带时区的 UTC）。可注入，测试据此冻结时钟。
type Clock = Callable[[], dt.datetime]


# --- 错误（§2.5；消息不带金额） -----------------------------------------------


class SubscriptionRequestInvalid(AppError):
    """A request field only the service can judge. Names the fields, never the values."""

    def __init__(self, *fields: str) -> None:
        names = ", ".join(sorted(set(fields)))
        super().__init__(
            f"Invalid request fields: {names}", code="VALIDATION_ERROR", http_status=422
        )


class SubscriptionAlreadyOpen(AppError):
    def __init__(self) -> None:
        super().__init__(
            "The project already has an open subscription.",
            code="SUBSCRIPTION_ALREADY_OPEN",
            http_status=409,
        )


class SubscriptionInsufficientBalance(AppError):
    def __init__(self) -> None:
        super().__init__(
            "The wallet balance does not cover the monthly fee.",
            code="SUBSCRIPTION_INSUFFICIENT_BALANCE",
            http_status=409,
        )


class SubscriptionNotEligible(AppError):
    """Internal metering, or the account or the project is not enabled."""

    def __init__(self) -> None:
        super().__init__(
            "The customer or the project cannot be charged for a subscription.",
            code="SUBSCRIPTION_NOT_ELIGIBLE",
            http_status=409,
        )


class SubscriptionIdempotencyConflict(AppError):
    """The same key with a different request; the code is the existing `IDEMPOTENCY_CONFLICT`."""

    def __init__(self) -> None:
        super().__init__(
            "This idempotency key was already used for a different request.",
            code="IDEMPOTENCY_CONFLICT",
            http_status=409,
        )


# --- 结果 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubscriptionView:
    """The admin fields of one subscription (§2.5): no idempotency key, fingerprint or row id."""

    subscription_id: str
    project_id: str
    status: SubscriptionStatus
    monthly_fee: Decimal
    allowance_amount: Decimal
    allowance_available: bool
    cancel_at_period_end: bool
    next_charge_at: dt.datetime | None
    current_ends_at: dt.datetime
    shortfall_at: dt.datetime | None
    past_due_at: dt.datetime | None
    ended_at: dt.datetime | None
    created_at: dt.datetime


@dataclass(frozen=True)
class OpenedSubscription:
    """`created`: True on the first opening (201); False when the key was replayed (200)."""

    subscription: SubscriptionView
    created: bool


def subscription_view(
    subscription: ProjectSubscription, project_public_id: str
) -> SubscriptionView:
    return SubscriptionView(
        subscription_id=subscription.public_id,
        project_id=project_public_id,
        status=subscription.status,
        monthly_fee=subscription.monthly_fee,
        allowance_amount=subscription.allowance_amount,
        allowance_available=bool(subscription.allowance_available),
        cancel_at_period_end=bool(subscription.cancel_at_period_end),
        next_charge_at=subscription.next_charge_at,
        current_ends_at=subscription.current_ends_at,
        shortfall_at=subscription.shortfall_at,
        past_due_at=subscription.past_due_at,
        ended_at=subscription.ended_at,
        created_at=subscription.created_at,
    )


# --- 请求校验与指纹 ---------------------------------------------------------------


def _money(value: object, *, positive: bool) -> Decimal | None:
    """`value` if it is a finite Decimal that DECIMAL(20,8) stores unrounded and ≥ 0.

    `positive` 时还要大于 0。
    """
    if not isinstance(value, Decimal) or not value.is_finite() or not fits_money(value):
        return None
    if value.quantize(_QUANTUM) != value:
        return None
    if value < _ZERO or (positive and value == _ZERO):
        return None
    return value


def request_fingerprint(
    *,
    customer_id: str,
    project_id: str,
    monthly_fee: Decimal,
    allowance_amount: Decimal,
    reason: str,
) -> str:
    """SHA-256 of tenant, project, fee and allowance (both 8 decimals) and reason (§2.1)."""
    canonical = json.dumps(
        {
            "tenant": customer_id,
            "project": project_id,
            "monthly_fee": format(monthly_fee.quantize(_QUANTUM), "f"),
            "allowance_amount": format(allowance_amount.quantize(_QUANTUM), "f"),
            "reason": reason,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- 共用：可收费 -------------------------------------------------------------------


def check_chargeable(tenant: Tenant, project: Project, wallet: Wallet | None, fee: Decimal) -> None:
    """§4「可收费」under the tenant and project locks; raise the §2.5 code that applies.

    `ACCOUNT_CLOSED` 先于 `SUBSCRIPTION_NOT_ELIGIBLE`（内部计量、账户或项目未
    启用；没有钱包的客户也收不了月费），最后 `SUBSCRIPTION_INSUFFICIENT_BALANCE`。
    月费为 0 时完全不看余额，钱包为负也照发额度。
    """
    if tenant.account_status is AccountStatus.CLOSED:
        raise AccountClosed
    enabled = eligible(
        prepaid=tenant.billing_mode is BillingMode.PREPAID,
        account_active=tenant.account_status is AccountStatus.ENABLED,
        project_active=project.integration_status is IntegrationStatus.ENABLED,
    )
    if not enabled or wallet is None:
        raise SubscriptionNotEligible
    if not affordable(fee, wallet.balance):
        raise SubscriptionInsufficientBalance


# --- 共用：公布额度 -----------------------------------------------------------------


def publish_allowance(
    session: Session,
    *,
    subscription: ProjectSubscription,
    tenant: Tenant,
    project_public_id: str,
    available: bool,
    balance: Decimal,
    now: dt.datetime,
    actor: User | None = None,
    context: RequestContext = SYSTEM_CONTEXT,
    reason: str | None = None,
    removed_notice: NotificationType | None = None,
) -> bool:
    """Publish the project's `allowance_available`; return whether it changed.

    值没变：什么都不写，返回 False。变了：订阅行改值；`bump_status_version` 推进
    版本并写一行 `tenant.subscription_changed`（两个公布值键是改后的值与新版本）；
    写一行变化历史（版本号是推进之后的值）；写一条 `SUBSCRIPTION_ALLOWANCE_CHANGED`
    审计（`actor` 为空时操作者是系统、原因为空，§2.5）。

    `notice`：由无变有、锁内 `billing_status` 为 `SUSPENDED`（AI 刚从停用恢复）时
    是 `ALLOWANCE_RESTORED`，由无变有的其余情况为空；由有变无时用调用方给的
    `removed_notice`（用完、欠费、结束各有各的通知）。

    ⚠️ 调用方必须已持有该租户的行锁（`tenant` 是锁内刚刷新的行）与订阅行（开通
    时是本事务刚插入的）；`balance` 是钱包锁内的余额。`CLOSED` 的租户在写任何
    东西之前拒绝（`ACCOUNT_CLOSED`）：关户时刻取 `status_changed_at`，关户之后
    不许再推进版本。设为真时订阅必须是 `ACTIVE`（CHECK）。
    """
    if bool(subscription.allowance_available) == available:
        return False
    if available and removed_notice is not None:
        raise ValueError("removed_notice is only for a change to no allowance")
    if available and subscription.status is not SubscriptionStatus.ACTIVE:
        raise ValueError("only an ACTIVE subscription can have an allowance")
    if tenant.id != subscription.tenant_id:
        raise ValueError("the tenant is not the subscription's")
    if tenant.account_status is AccountStatus.CLOSED:
        raise AccountClosed
    if available:
        restored = tenant.billing_status is BillingStatus.SUSPENDED
        notice = NotificationType.ALLOWANCE_RESTORED if restored else None
    else:
        notice = removed_notice

    def make_event(locked: Tenant) -> DomainOutbox:
        # bump 在版本 +1 之后才调用：payload 里一定是新版本。
        # 按模块属性取，测试对它的替换照常生效。
        return subscription_events.add_subscription_changed(
            session,
            tenant=locked,
            project_public_id=project_public_id,
            notice=notice,
            balance=balance,
            allowance_available=available,
            status_version=locked.status_version,
            now=now,
        )

    subscription.allowance_available = available
    subscription.updated_at = now
    tenancy.bump_status_version(session, tenant, now, make_event=make_event)
    session.add(
        SubscriptionAllowanceChange(
            subscription_id=subscription.id,
            tenant_id=subscription.tenant_id,
            project_id=subscription.project_id,
            status_version=tenant.status_version,
            available=available,
            created_at=now,
        )
    )
    record_audit(
        session,
        action=AuditAction.SUBSCRIPTION_ALLOWANCE_CHANGED,
        context=context,
        now=now,
        actor=actor,
        actor_role=SYSTEM_ACTOR_ROLE if actor is None else None,
        entity_type=ENTITY_SUBSCRIPTION,
        entity_id=subscription.public_id,
        before_state={"allowance_available": not available},
        after_state={"allowance_available": available},
        reason=reason,
    )
    session.flush()
    return True


# --- 共用：收费与建账期 -------------------------------------------------------------


def charge_period(
    session: Session,
    *,
    subscription: ProjectSubscription,
    tenant: Tenant,
    project: Project,
    wallet: Wallet,
    period: NewPeriod,
    now: dt.datetime,
    actor: User | None = None,
    context: RequestContext = SYSTEM_CONTEXT,
    reason: str | None = None,
) -> SubscriptionPeriod:
    """Insert `period`, move the subscription onto it, publish the allowance, charge the fee.

    开通、续期与 `PAST_DUE` 恢复共用。⚠️ 调用方必须已按「（订阅 →）钱包 →
    （账期 →）租户 → 项目」拿到锁，`tenant`、`project`、`wallet` 都是锁内刚刷新的
    行；订阅已是 `ACTIVE`（恢复时由调用方先改状态、清空 `past_due_at`）。调用方
    应在插入任何行之前用 `check_chargeable` 判过；这里在写入之前再判一次，不满足
    时照 §2.5 抛错（`ACCOUNT_CLOSED`、`SUBSCRIPTION_NOT_ELIGIBLE`、
    `SUBSCRIPTION_INSUFFICIENT_BALANCE`）。

    次序（§4 开通第 4 步、扫描第 8 步）：

    1. 插入账期；
    2. 订阅行的起点、序号、结束时刻、下次收费时刻跟上这一期，两个 shortfall 列清空；
    3. 公布「有额度」（§2.4：收费事务里直接设为真，**先于**扣月费）；
    4. 月费大于 0 时经 `post_transaction` 扣款：`SUBSCRIPTION_FEE`，来源是账期的
       `public_id`；停复机与低余额事件在它里面。

    只 flush，不提交。
    """
    if subscription.status is not SubscriptionStatus.ACTIVE:
        raise ValueError("only an ACTIVE subscription is charged")
    check_chargeable(tenant, project, wallet, period.fee)
    balance = wallet.balance

    row = SubscriptionPeriod(
        public_id=str(uuid.uuid4()),
        subscription_id=subscription.id,
        tenant_id=subscription.tenant_id,
        project_id=subscription.project_id,
        sequence=period.sequence,
        starts_at=period.starts_at,
        ends_at=period.ends_at,
        usable_from=period.usable_from,
        fee=period.fee,
        allowance_granted=period.allowance_granted,
        allowance_used=_ZERO,
        warned_at=None,
        exhausted_at=None,
    )
    session.add(row)
    session.flush()

    subscription.anchor_at = period.anchor_at
    subscription.anchor_index = period.anchor_index
    subscription.last_sequence = period.sequence
    subscription.current_ends_at = period.ends_at
    subscription.next_charge_at = period.next_charge_at
    subscription.shortfall_sequence = None
    subscription.shortfall_at = None
    subscription.updated_at = now
    session.flush()

    publish_allowance(
        session,
        subscription=subscription,
        tenant=tenant,
        project_public_id=project.public_id,
        available=True,
        balance=balance,
        now=now,
        actor=actor,
        context=context,
        reason=reason,
    )

    if period.fee > _ZERO:
        try:
            post_transaction(
                session,
                tenant_id=subscription.tenant_id,
                transaction_type=TransactionType.SUBSCRIPTION_FEE,
                amount=-period.fee,
                reference_type=ReferenceType.SUBSCRIPTION_PERIOD,
                reference_id=row.public_id,
                now=now,
                created_by=actor.id if actor is not None else None,
                description=f"Subscription fee, period {period.sequence}",
                # 只有编号与期号：没有任何成本键（INV-7）。
                metadata={"subscription": subscription.public_id, "sequence": period.sequence},
            )
        except TenantClosed:
            raise AccountClosed from None
    session.flush()
    return row


# --- 开通 ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Request:
    customer_id: str
    project_id: str
    monthly_fee: Decimal
    allowance_amount: Decimal
    reason: str
    idempotency_key: str
    fingerprint: str


def _checked_request(
    *,
    customer_id: str,
    project_id: str,
    monthly_fee: object,
    allowance_amount: object,
    reason: object,
    idempotency_key: object,
) -> _Request:
    fee = _money(monthly_fee, positive=False)
    allowance = _money(allowance_amount, positive=True)
    trimmed = reason.strip() if isinstance(reason, str) else ""
    key = idempotency_key if isinstance(idempotency_key, str) else ""
    bad: list[str] = []
    if fee is None:
        bad.append("monthly_fee")
    if allowance is None:
        bad.append("allowance_amount")
    if not 1 <= len(trimmed) <= REASON_LENGTH:
        bad.append("reason")
    if not key.strip() or key != key.strip() or len(key) > IDEMPOTENCY_KEY_LENGTH:
        bad.append("idempotency_key")
    if bad or fee is None or allowance is None:
        raise SubscriptionRequestInvalid(*bad)
    return _Request(
        customer_id=customer_id,
        project_id=project_id,
        monthly_fee=fee,
        allowance_amount=allowance,
        reason=trimmed,
        idempotency_key=key,
        fingerprint=request_fingerprint(
            customer_id=customer_id,
            project_id=project_id,
            monthly_fee=fee,
            allowance_amount=allowance,
            reason=trimmed,
        ),
    )


def open_subscription(
    session_factory: sessionmaker[Session],
    *,
    actor: User,
    customer_id: str,
    project_id: str,
    monthly_fee: Decimal,
    allowance_amount: Decimal,
    reason: str,
    idempotency_key: str,
    context: RequestContext,
    clock: Clock,
) -> OpenedSubscription:
    """Open the project's subscription and charge period 1, or replay the one under this key.

    见模块说明的第 0 至 4 步。`actor` 是开通的管理员，写进 `created_by`：没有 id
    就拒绝（`ValueError`），不是管理员 `PermissionError`。
    """
    if actor is None or actor.id is None:
        raise ValueError("created_by is required: an admin opening must name its actor")
    if actor.role is not UserRole.ADMIN:
        raise PermissionError("admin required")
    request = _checked_request(
        customer_id=customer_id,
        project_id=project_id,
        monthly_fee=monthly_fee,
        allowance_amount=allowance_amount,
        reason=reason,
        idempotency_key=idempotency_key,
    )

    # 第 0 步：单独的只读事务。
    with session_factory() as session:
        tenant_id, project_row_id = _resolve(session, customer_id, project_id)
        session.rollback()

    try:
        return _open_once(
            session_factory,
            actor=actor,
            request=request,
            tenant_id=tenant_id,
            project_row_id=project_row_id,
            context=context,
            clock=clock,
        )
    except IntegrityError as error:
        if not _is_unique_conflict(error):
            raise
        # 另一个事务先提交了同一个键或同一个项目的订阅，本事务已整个回滚：
        # 开新事务按第 2 步重判一次。
        with session_factory() as session:
            judged = _judge(session, request, tenant_id, project_row_id)
            session.rollback()
        if judged is None:
            raise
        return judged


def _resolve(session: Session, customer_id: str, project_id: str) -> tuple[int, int]:
    tenant = tenancy.get_tenant_by_public_id(session, customer_id)
    if tenant is None:
        raise CustomerNotFound
    project = tenancy.get_project_for_tenant(session, tenant.id, project_id)
    if project is None:
        raise ProjectNotFound
    return int(tenant.id), int(project.id)


def _lock_project_shared(session: Session, tenant_id: int, project_id: int) -> Project:
    """`SELECT … FOR SHARE` the project under this tenant only (INV-8); SQLite ignores it."""
    statement = (
        select(Project)
        .where(Project.id == project_id, Project.tenant_id == tenant_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    project = session.execute(statement).scalar_one_or_none()
    if project is None:
        raise ProjectNotFound
    return project


def _is_unique_conflict(error: IntegrityError) -> bool:
    message = str(error.orig)
    return any(marker in message for marker in _UNIQUE_MARKERS)


def _project_public_id(session: Session, project_id: int) -> str:
    statement = select(Project.public_id).where(Project.id == project_id)
    return session.execute(statement).scalar_one()


def _judge(
    session: Session, request: _Request, tenant_id: int, project_row_id: int
) -> OpenedSubscription | None:
    """第 2 步：幂等键先于未结束的订阅。都没有时 `None`（可以开通）。"""
    key = request.idempotency_key
    existing = subscription_repository.get_by_idempotency_key(session, key)
    if existing is not None:
        if existing.request_fingerprint != request.fingerprint:
            raise SubscriptionIdempotencyConflict
        view = subscription_view(existing, _project_public_id(session, existing.project_id))
        return OpenedSubscription(subscription=view, created=False)
    if subscription_repository.get_open_subscription(session, tenant_id, project_row_id):
        raise SubscriptionAlreadyOpen
    return None


def _open_once(
    session_factory: sessionmaker[Session],
    *,
    actor: User,
    request: _Request,
    tenant_id: int,
    project_row_id: int,
    context: RequestContext,
    clock: Clock,
) -> OpenedSubscription:
    with session_scope(session_factory) as session:
        # 第 1 步。⚠️ 必须是本会话的第一句：`execution_options` 只在为本事务
        # 取连接时生效一次。只在 mysql 方言上设（SQLite 方言不接受，也没有行锁
        # 与快照问题）；归还连接时隔离级别还原，不泄漏到连接池。
        if session.get_bind().dialect.name == "mysql":
            session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        # 钱包 → 租户 → 项目（共享）。同一客户的开通、扫描与扣款由钱包锁串行。
        wallet = lock_wallet(session, tenant_id)
        tenant = lock_tenant(session, tenant_id)
        project = _lock_project_shared(session, tenant_id, project_row_id)
        # 锁之后取时间、截到整秒：created_at 不早于它看到的最新状态。
        now = clock().replace(microsecond=0)

        # 第 2 步：锁后的普通读。
        judged = _judge(session, request, tenant_id, project_row_id)
        if judged is not None:
            return judged

        # 第 3 步：在任何插入之前判定。
        check_chargeable(tenant, project, wallet, request.monthly_fee)
        if wallet is None:
            # check_chargeable 已拒绝没有钱包的客户；这里只为收窄类型。
            raise SubscriptionNotEligible
        period = first_period(now, request.monthly_fee, request.allowance_amount)

        # 第 4 步：订阅行先以「没有额度」插入，由 charge_period 公布。插入时外键
        # 对项目行的共享锁排在租户锁之后，与「停用项目」同方向。
        subscription = ProjectSubscription(
            public_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            project_id=project_row_id,
            status=SubscriptionStatus.ACTIVE,
            monthly_fee=request.monthly_fee,
            allowance_amount=request.allowance_amount,
            anchor_at=period.anchor_at,
            anchor_index=period.anchor_index,
            last_sequence=period.sequence,
            current_ends_at=period.ends_at,
            next_charge_at=period.next_charge_at,
            cancel_at_period_end=False,
            idempotency_key=request.idempotency_key,
            request_fingerprint=request.fingerprint,
            allowance_available=False,
            shortfall_sequence=None,
            shortfall_at=None,
            past_due_at=None,
            ended_at=None,
            created_by=actor.id,
            created_at=now,
            updated_at=now,
        )
        session.add(subscription)
        session.flush()
        record_audit(
            session,
            action=AuditAction.SUBSCRIPTION_OPENED,
            context=context,
            now=now,
            actor=actor,
            entity_type=ENTITY_SUBSCRIPTION,
            entity_id=subscription.public_id,
            after_state={
                "project_id": project.public_id,
                "status": SubscriptionStatus.ACTIVE.value,
                "monthly_fee": money_text(request.monthly_fee),
                "allowance_amount": money_text(request.allowance_amount),
            },
            reason=request.reason,
        )
        charge_period(
            session,
            subscription=subscription,
            tenant=tenant,
            project=project,
            wallet=wallet,
            period=period,
            now=now,
            actor=actor,
            context=context,
            reason=request.reason,
        )
        view = subscription_view(subscription, project.public_id)
    # `session_scope` 在这里提交。
    return OpenedSubscription(subscription=view, created=True)


__all__ = [
    "ENTITY_SUBSCRIPTION",
    "SYSTEM_CONTEXT",
    "OpenedSubscription",
    "SubscriptionAlreadyOpen",
    "SubscriptionIdempotencyConflict",
    "SubscriptionInsufficientBalance",
    "SubscriptionNotEligible",
    "SubscriptionRequestInvalid",
    "SubscriptionView",
    "charge_period",
    "check_chargeable",
    "open_subscription",
    "publish_allowance",
    "request_fingerprint",
    "subscription_view",
]
