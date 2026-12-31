"""Audited, one-way provisioning of an internal metered-only tenant.

⚠️ 计费模式的跃迁与 `status_version` +1、`status_changed_at`、`tenant.billing_mode_changed`
outbox、审计同一事务（INV-13；设计闸门 #241 v6 §2「`status_version` 递增点收拢」）。

⚠️ **两个事务**（设计闸门 #952 v9 §2.6「开通内部计量」，照 app/services/account_closure.py）：
事务 0 只读、只按 `public_id` 取 `tenants.id`；主事务锁钱包（X）→ 锁租户（X）→ 判定 → 写。主事务
在两把锁之前不做普通读，REPEATABLE READ 的快照因此晚于锁：订阅的开通在钱包锁内提交，锁后的普通读
看得到刚提交的订阅。**有过任何状态的订阅**（月费为 0 的不留账本，钱包检查发现不了）→ 409
`INTERNAL_METERING_NOT_ELIGIBLE`，与其余几条资格同一个错误码。
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import session_scope
from app.core.errors import AppError
from app.models.auth import AuditAction, DomainOutbox, OutboxStatus, User, UserRole
from app.models.integration import IntegrationCredential
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    IntegrationStatus,
    Tenant,
    compose_effective_status,
)
from app.models.usage import UsageEvent
from app.models.wallet import Wallet
from app.repositories import subscriptions as subscription_repository
from app.repositories.tenancy import bump_status_version
from app.schemas.customers import CustomerDetail, customer_detail
from app.services.auth import RequestContext, record_audit, utc_now
from app.services.customers import CustomerNotFound
from app.services.project_integration import AccountClosed

# 出站事件（设计 #241 §2）。⚠️ 这个字符串是将来投递任务选处理器的键，改名等于让
# 已经躺在 domain_outbox 里的行认不出自己。
EVENT_BILLING_MODE_CHANGED: Final = "tenant.billing_mode_changed"
AGGREGATE_TENANT: Final = "tenant"


class InternalMeteringNotEligible(AppError):
    def __init__(self) -> None:
        super().__init__(
            "Internal metering must be enabled before wallet, usage or subscription activity.",
            code="INTERNAL_METERING_NOT_ELIGIBLE",
            http_status=409,
        )


def enable_internal_metering(
    factory: sessionmaker[Session],
    *,
    actor: User,
    customer_id: str,
    reason: str,
    context: RequestContext,
    now: dt.datetime | None = None,
) -> CustomerDetail:
    """Convert one newly provisioned tenant before any billable history exists."""
    if actor.role is not UserRole.ADMIN:
        raise PermissionError("admin required")
    moment = (now or utc_now()).replace(microsecond=0)
    # 事务 0（只读、短）：只取内部 id。
    with session_scope(factory) as session:
        tenant_id = session.execute(
            select(Tenant.id).where(Tenant.public_id == customer_id)
        ).scalar_one_or_none()
    if tenant_id is None:
        raise CustomerNotFound
    with session_scope(factory) as session:
        # Match post_transaction's lock order: wallet, then tenant. A concurrent
        # top-up cannot slip between our eligibility check and the mode change.
        wallet = session.execute(
            select(Wallet)
            .where(Wallet.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if wallet is None:
            raise RuntimeError("WALLET_MISSING")
        tenant = session.execute(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        # Design gate #707 v4 §2: a CLOSED tenant is refused under the tenant lock,
        # before the idempotent "already internal" return. Nothing is written.
        if tenant.account_status is AccountStatus.CLOSED:
            raise AccountClosed
        if tenant.billing_mode is BillingMode.INTERNAL_METERED_ONLY:
            return _detail(session, tenant, wallet)
        existing_usage = session.execute(
            select(UsageEvent.id)
            .where(UsageEvent.tenant_id == tenant.id)
            .limit(1)
            .with_for_update()
        ).first()
        existing_credential = session.execute(
            select(IntegrationCredential.id)
            .where(IntegrationCredential.tenant_id == tenant.id)
            .limit(1)
            .with_for_update()
        ).first()
        # 主事务的第一次普通读：快照在两把锁都拿到之后建立（设计闸门 #952 v9 §2.6、§4）。
        ever_subscribed = subscription_repository.tenant_has_subscription(session, tenant.id)
        if (
            existing_usage is not None
            or existing_credential is not None
            or wallet.version != 0
            or wallet.balance != 0
            or ever_subscribed
        ):
            raise InternalMeteringNotEligible
        previous = tenant.billing_mode

        def make_event(locked: Tenant) -> DomainOutbox:
            # bump 在版本 +1 之后才调用：payload 里一定是新版本。按名字取 `_mode_event`。
            effective, _reason = compose_effective_status(
                locked.account_status,
                locked.billing_status,
                locked.billing_mode,
                IntegrationStatus.ENABLED,
                # 租户级事件不读订阅（设计闸门 #952 v9 §2.4）：`effective_status` 的含义是「没有
                # 额度的项目的有效状态」。对外推送的状态由 status_delivery.py 逐项目重算。
                allowance_available=False,
            )
            payload = {
                "billing_mode": locked.billing_mode.value,
                "previous_billing_mode": previous.value,
                "effective_status": effective.value,
                "status_version": locked.status_version,
                "changed_at": moment.isoformat(),
            }
            return _mode_event(locked, payload, moment)

        # 锁内刚读到的值 + 1（钱包 → 租户的锁都已拿到）。
        tenant.billing_mode = BillingMode.INTERNAL_METERED_ONLY
        bump_status_version(session, tenant, moment, make_event=make_event)
        tenant.updated_at = moment
        record_audit(
            session,
            action=AuditAction.INTERNAL_BILLING_MODE_SET,
            context=context,
            now=moment,
            actor=actor,
            entity_type="tenant",
            entity_id=tenant.public_id,
            before_state={"billing_mode": BillingMode.PREPAID.value},
            after_state={"billing_mode": BillingMode.INTERNAL_METERED_ONLY.value},
            reason=reason,
        )
        return _detail(session, tenant, wallet)


def _detail(session: Session, tenant: Tenant, wallet: Wallet) -> CustomerDetail:
    """The customer detail with the tenant-level display of the allowance (design #952 v9 §2.4).

    ⚠️ 只用于显示：普通读，在钱包锁与租户锁之后才读；出站事件仍传 `allowance_available=False`。
    """
    return customer_detail(
        tenant, wallet, subscription_repository.allowance_projects(session, tenant.id)
    )


def _mode_event(tenant: Tenant, payload: dict[str, object], now: dt.datetime) -> DomainOutbox:
    # ⚠️ payload 里没有原因、没有个人数据（设计 #241 §2）。以 PENDING 持久保存：
    # app/tasks/outbox.py 的 recover 只重投有处理器的类型，这一类在接上投递之前
    # 不会被重试成死信（INV-14）。
    return DomainOutbox(
        event_type=EVENT_BILLING_MODE_CHANGED,
        aggregate_type=AGGREGATE_TENANT,
        aggregate_id=tenant.public_id,
        payload_json=json.dumps(payload, sort_keys=True),
        status=OutboxStatus.PENDING,
        attempt_count=0,
        next_retry_at=now,
        created_at=now,
    )
