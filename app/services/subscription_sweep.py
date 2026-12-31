"""The subscription scan: renew, fall past due, end, publish the allowance (gate #952 v9, S7a).

AIH-TASK-316。Beat 每 60 秒调一次 `sweep_subscriptions`（app/tasks/subscriptions.py）。
**数据库是事实来源**：任务只扫库里未结束的订阅，消息不带内容（INV-14）；扫描停了，
已公布的 `allowance_available` 保持上一次的值，在用的客户不会被误停（INV-1）。

§4「扫描的步骤」：

1. **找候选**：单独一个只读事务，取未结束订阅的 id，读完就关闭，结果只当线索。先处理已到收费或
   结束时刻的，再处理其余的，各按 `id` 排序；不设每轮上限（订阅数不超过项目数）。
2. **每份订阅一个新事务**，MySQL 上第一句设 `READ COMMITTED`（与开通同一个写法）。
3. 第一条 SQL：`SELECT … FOR UPDATE SKIP LOCKED` 这份订阅。拿不到就跳过，下一轮再来；已 `ENDED`
   就结束。
4. 锁钱包。此后才取时间（整秒）：之后读到的状态都不早于它。
5. `FOR UPDATE` 读这份订阅未到期的账期，按 `ends_at` 升序。
6. 锁租户、锁项目（共享）。
7. 由 `decide_scan`（AIH-TASK-311）按「结束 → 收费 → 转 `PAST_DUE` → 不变」定跃迁。
8. 照跃迁写库。要收费就由 `charge_period`（AIH-TASK-313）插入新账期、**先公布「有额度」、后扣
   月费**；其余跃迁之后按 §2.4 核对，与已公布的值不同才由 `publish_allowance` 公布。提交。

各跃迁写什么（§4 状态表、§2.6）：

- `CHARGE`（续期）：建下一期、扣月费、清空两个 shortfall 列；公布值由无变有且锁内 `SUSPENDED` 时
  通知 `ALLOWANCE_RESTORED`。
- `RECOVER`（`PAST_DUE` 恢复）：状态回到 `ACTIVE`、清空 `past_due_at`，写
  `SUBSCRIPTION_STATUS_CHANGED` 审计，再同 `CHARGE`（从此刻起算、重置起点）。
- `RECORD_SHORTFALL`（钱不够续期）：写两个 shortfall 列，同一事务写一行
  `SUBSCRIPTION_PAYMENT_DUE` 通知事件（不改公布值，两个公布值键为 `None`）。判定在订阅行锁内，
  `shortfall_sequence` 已是这一期就不会走到这里，所以同一期只写一次。
- `PAST_DUE`：写 `past_due_at`，shortfall 两列保留；额度置假（原来为真才推进版本、写历史行），
  通知 `SUBSCRIPTION_PAST_DUE`；审计。
- `END`：写 `ended_at`、清空 `next_charge_at`；额度置假，通知 `SUBSCRIPTION_ENDED`；审计。
  已取消的到期、`PAST_DUE` 满 30 天都走这里，都不收费。
- `UNCHANGED`：只核对公布值。由有变无（用完）时通知 `ALLOWANCE_EXHAUSTED`。

`PAST_DUE`、`END` 的通知恰好一行：额度原来为真时就是公布值变化那一行（两个键有值），原来已是
假时另写一行（两个键为 `None`）。**因取消或欠费失去额度时不写 `ALLOWANCE_EXHAUSTED`**，由各自的
通知说明。

失败：一份订阅抛错只回滚它自己的事务、记一行日志（订阅编号与异常类型，不含金额与异常文本），
继续下一份；下一轮重试（§5「续期提交失败」）。两个扫描同时跑：`SKIP LOCKED` 让后到的跳过正在处理
的那份；先到的提交之后，后到的锁内重读到的已是新状态，判定为不变，所以只有一次效果。

⚠️ 时间一律由 `clock` 注入（不带时区的 UTC）。全程 `Decimal`。
"""

from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy.orm import Session, sessionmaker

from app.core.database import session_scope
from app.models.auth import AuditAction
from app.models.notifications import NotificationType
from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingMode, IntegrationStatus, Project, Tenant
from app.models.wallet import Wallet
from app.repositories import subscriptions as subscription_repository
from app.repositories.wallet import lock_tenant, lock_wallet
from app.services import subscription_events
from app.services.auth import record_audit
from app.services.subscription_rules import (
    PeriodSnapshot,
    ScanAction,
    ScanDecision,
    SubscriptionSnapshot,
    decide_scan,
    whole_second,
)
from app.services.subscriptions import (
    ENTITY_SUBSCRIPTION,
    SYSTEM_ACTOR_ROLE,
    SYSTEM_CONTEXT,
    Clock,
    charge_period,
    lock_project_shared,
    publish_allowance,
    read_committed,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepResult:
    """One run: how many candidates, the transitions made, and how many were skipped or failed.

    `skipped`：被别的事务锁着（`SKIP LOCKED`），或读完候选之后已结束。
    """

    candidates: int
    actions: dict[ScanAction, int] = field(default_factory=dict)
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True)
class _Locked:
    """What one scan holds, in order: subscription → wallet → periods → tenant → project."""

    subscription: ProjectSubscription
    wallet: Wallet
    periods: list[SubscriptionPeriod]
    tenant: Tenant
    project: Project
    now: dt.datetime


def sweep_subscriptions(session_factory: sessionmaker[Session], *, clock: Clock) -> SweepResult:
    """One scan over every subscription that is not `ENDED` (§4「扫描的步骤」)."""
    # 第 1 步：单独的只读事务，读完就关闭。
    with session_factory() as session:
        candidates = subscription_repository.sweep_candidates(session, whole_second(clock()))
        session.rollback()

    actions: Counter[ScanAction] = Counter()
    skipped = failed = 0
    for subscription_id, public_id in candidates:
        try:
            action = scan_subscription(session_factory, subscription_id, clock=clock)
        except Exception as error:
            # session_scope 已回滚这一份；下一轮重试。只记编号与异常类型：异常文本里可能有金额。
            logger.error(
                "Subscription scan failed",
                extra={"subscription_id": public_id, "error_type": type(error).__name__},
            )
            failed += 1
            continue
        if action is None:
            skipped += 1
        else:
            actions[action] += 1
    return SweepResult(
        candidates=len(candidates), actions=dict(actions), skipped=skipped, failed=failed
    )


def scan_subscription(
    session_factory: sessionmaker[Session], subscription_id: int, *, clock: Clock
) -> ScanAction | None:
    """Steps 2–8 for one subscription in one transaction; `None` when it was skipped."""
    with session_scope(session_factory) as session:
        # 第 2 步。
        read_committed(session)
        # 第 3 步：第一条 SQL。
        subscription = subscription_repository.lock_subscription_skip_locked(
            session, subscription_id
        )
        if subscription is None or subscription.status is SubscriptionStatus.ENDED:
            return None
        # 第 4 步。
        wallet = lock_wallet(session, subscription.tenant_id)
        if wallet is None:
            # 每个客户建档时就有钱包（create_wallet），有订阅的客户不会没有。
            raise ValueError("a subscribed customer has no wallet")
        now = whole_second(clock())
        # 第 5、6 步。
        periods = subscription_repository.lock_unexpired_periods(session, subscription, now)
        tenant = lock_tenant(session, subscription.tenant_id)
        project = lock_project_shared(session, subscription.tenant_id, subscription.project_id)
        locked = _Locked(
            subscription=subscription,
            wallet=wallet,
            periods=periods,
            tenant=tenant,
            project=project,
            now=now,
        )
        # 第 7 步。
        decision = _decide(locked)
        # 第 8 步。
        _apply(session, locked, decision)
        return decision.action
    # `session_scope` 在这里提交。


# --- 判定 ---------------------------------------------------------------------------


def _decide(locked: _Locked) -> ScanDecision:
    subscription = locked.subscription
    snapshot = SubscriptionSnapshot(
        status=subscription.status,
        monthly_fee=subscription.monthly_fee,
        allowance_amount=subscription.allowance_amount,
        anchor_at=subscription.anchor_at,
        anchor_index=subscription.anchor_index,
        last_sequence=subscription.last_sequence,
        current_ends_at=subscription.current_ends_at,
        next_charge_at=subscription.next_charge_at,
        cancel_at_period_end=bool(subscription.cancel_at_period_end),
        shortfall_sequence=subscription.shortfall_sequence,
        past_due_at=subscription.past_due_at,
    )
    periods = [
        PeriodSnapshot(
            usable_from=period.usable_from,
            ends_at=period.ends_at,
            allowance_granted=period.allowance_granted,
            allowance_used=period.allowance_used,
        )
        for period in locked.periods
    ]
    return decide_scan(
        snapshot,
        periods,
        balance=locked.wallet.balance,
        prepaid=locked.tenant.billing_mode is BillingMode.PREPAID,
        account_active=locked.tenant.account_status is AccountStatus.ENABLED,
        project_active=locked.project.integration_status is IntegrationStatus.ENABLED,
        now=locked.now,
    )


# --- 照跃迁写库 ---------------------------------------------------------------------


def _apply(session: Session, locked: _Locked, decision: ScanDecision) -> None:
    action = decision.action
    if action is ScanAction.CHARGE or action is ScanAction.RECOVER:
        # 新的一期从此刻起可用：charge_period 已在扣费之前公布「有额度」。
        if not decision.allowance_available:
            raise ValueError("a charged period always has allowance")
        if action is ScanAction.RECOVER:
            _recover(session, locked)
        _charge(session, locked, decision)
        return
    if action is ScanAction.PAST_DUE:
        _leave_active(session, locked, SubscriptionStatus.PAST_DUE)
        return
    if action is ScanAction.END:
        _leave_active(session, locked, SubscriptionStatus.ENDED)
        return
    if action is ScanAction.RECORD_SHORTFALL:
        _record_shortfall(session, locked, decision)
    # 记 shortfall 与不变之后：按 §2.4 核对公布值。这两条路上由有变无只可能是用完。
    _publish(
        session,
        locked,
        decision.allowance_available,
        removed_notice=NotificationType.ALLOWANCE_EXHAUSTED,
    )


def _charge(session: Session, locked: _Locked, decision: ScanDecision) -> None:
    if decision.period is None:
        raise ValueError("a charge decision carries its period")
    charge_period(
        session,
        subscription=locked.subscription,
        tenant=locked.tenant,
        project=locked.project,
        wallet=locked.wallet,
        period=decision.period,
        now=locked.now,
    )


def _recover(session: Session, locked: _Locked) -> None:
    """`PAST_DUE` → `ACTIVE`; the caller then charges the period starting now (§4)."""
    subscription = locked.subscription
    before: dict[str, object] = {
        "status": SubscriptionStatus.PAST_DUE.value,
        "past_due_at": _iso(subscription.past_due_at),
    }
    after: dict[str, object] = {"status": SubscriptionStatus.ACTIVE.value, "past_due_at": None}
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.past_due_at = None
    subscription.updated_at = locked.now
    session.flush()
    _status_audit(session, locked, before, after)


def _record_shortfall(session: Session, locked: _Locked, decision: ScanDecision) -> None:
    """The balance does not cover the next period: remember which one, notify once (§4)."""
    if decision.shortfall_sequence is None:
        raise ValueError("a shortfall decision carries its sequence")
    subscription = locked.subscription
    subscription.shortfall_sequence = decision.shortfall_sequence
    subscription.shortfall_at = locked.now
    subscription.updated_at = locked.now
    _notice_event(session, locked, NotificationType.SUBSCRIPTION_PAYMENT_DUE)
    session.flush()


def _leave_active(session: Session, locked: _Locked, status: SubscriptionStatus) -> None:
    """`ACTIVE` → `PAST_DUE`, or → `ENDED` from either: the allowance goes in the same flush."""
    subscription = locked.subscription
    now = locked.now
    before: dict[str, object] = {"status": subscription.status.value}
    after: dict[str, object] = {"status": status.value}
    if status is SubscriptionStatus.PAST_DUE:
        before["past_due_at"] = None
        after["past_due_at"] = _iso(now)
        subscription.past_due_at = now
        notice = NotificationType.SUBSCRIPTION_PAST_DUE
    else:
        before["ended_at"] = None
        after["ended_at"] = _iso(now)
        if subscription.next_charge_at is not None:
            before["next_charge_at"] = _iso(subscription.next_charge_at)
            after["next_charge_at"] = None
        subscription.ended_at = now
        subscription.next_charge_at = None
        notice = NotificationType.SUBSCRIPTION_ENDED
    # ⚠️ 状态与额度在同一次 flush 里落库：CHECK 不许离开 `ACTIVE` 的行仍「有额度」。
    # publish_allowance 先改公布值、再推进版本，期间才会 flush。
    subscription.status = status
    subscription.updated_at = now
    _status_audit(session, locked, before, after)
    changed = _publish(session, locked, False, removed_notice=notice)
    if not changed:
        # 原来就没有额度：公布值不变、不推进版本，通知另写一行（两个公布值键为 None，§2.6）。
        _notice_event(session, locked, notice)
    session.flush()


# --- 共用 ---------------------------------------------------------------------------


def _publish(
    session: Session,
    locked: _Locked,
    available: bool,
    *,
    removed_notice: NotificationType,
) -> bool:
    return publish_allowance(
        session,
        subscription=locked.subscription,
        tenant=locked.tenant,
        project_public_id=locked.project.public_id,
        available=available,
        balance=locked.wallet.balance,
        now=locked.now,
        removed_notice=None if available else removed_notice,
    )


def _notice_event(session: Session, locked: _Locked, notice: NotificationType) -> None:
    """A notice that does not change the published allowance (§2.6: both keys `None`)."""
    subscription_events.add_subscription_changed(
        session,
        tenant=locked.tenant,
        project_public_id=locked.project.public_id,
        notice=notice,
        balance=locked.wallet.balance,
        allowance_available=None,
        status_version=None,
        now=locked.now,
    )


def _status_audit(
    session: Session, locked: _Locked, before: dict[str, object], after: dict[str, object]
) -> None:
    """`SUBSCRIPTION_STATUS_CHANGED` with no actor and no reason (§2.5: written by the scan)."""
    record_audit(
        session,
        action=AuditAction.SUBSCRIPTION_STATUS_CHANGED,
        context=SYSTEM_CONTEXT,
        now=locked.now,
        actor=None,
        actor_role=SYSTEM_ACTOR_ROLE,
        entity_type=ENTITY_SUBSCRIPTION,
        entity_id=locked.subscription.public_id,
        before_state=before,
        after_state=after,
        reason=None,
    )


def _iso(moment: dt.datetime | None) -> str | None:
    """A naive UTC moment to the second, as the audit states write it."""
    return None if moment is None else moment.replace(microsecond=0).isoformat()


__all__ = ["SweepResult", "scan_subscription", "sweep_subscriptions"]
