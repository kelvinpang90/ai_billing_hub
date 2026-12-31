"""Asynchronous billing of usage events (design gate #181 v2, AIH-TASK-032).

spec §7、§8、§25、§78、§80–§84、§110；REQ-INGEST-002；ADR-0003、ADR-0010、ADR-0011。
四条路径，各自的事务边界照设计 §2「事务边界」：

- **认领**（`claim_events`）：短事务。`SELECT … FOR UPDATE SKIP LOCKED` 取至多 20 条可处理的
  事件（`RECEIVED`，或到期的 `FAILED_RETRYABLE`，且 `occurred_at ≤ now_c`），改成 `PROCESSING`、
  每条一个新的防护令牌、租约、`attempt_count + 1`，提交。多个 worker 并行认领互不阻塞、不会
  认领同一行；
- **处理**（`process_event`）：一个事件一个事务，①–⑨ 全部在里面（含 `post_transaction` 内的钱包、
  账本、计费状态跃迁、审计与 outbox）。第一步锁住事件行核对「仍是 `PROCESSING` 且令牌是自己的」，
  否则放弃；
- **失败记录**（`record_failure`）：处理事务因意外异常、锁超时或死锁回滚之后另开的短事务，令牌
  仍匹配才写 `FAILED_RETRYABLE` + 退避（2^n 秒，封顶 300），达到上限写 `FAILED_FINAL`；
- **卡住回收**（`recover_stale_processing`）：短事务，`SKIP LOCKED` 取租约已过期的 `PROCESSING`
  —— 仍被某个处理事务持有行锁的事件不会被回收，只回收持有者已崩溃的孤儿。

⚠️ **锁顺序全局唯一**（设计 §2，`docs/database-schema.md`）：事件行（X）→ 供应商行（S）→
`fx_rate_locks`（S）→ `pricing_rule_locks`（S）→ 钱包（X）→ 账期（X）→ 租户（X）。② 读租户是普通读
（只用于 `CLOSED` 判断）。**三把共享锁都拿到之后**才取 `now_r` 并核对 `occurred_at ≤ now_r`
（025 / T-B / T-C / T-D 共同依赖的契约）；模型未知时 `resolve_model` 拿不到供应商锁，FX 与规则锁
照样先拿，⑤ 照样在它们之后。

⚠️ **只经 `post_transaction` 写账本与改余额**（INV-4）：`AI_USAGE`、金额 = −计费额（`ChargeResult`
的存储值原样取负，不再舍入）、`reference = USAGE_EVENT / event_id`。计费额为 0 不写账本（账本
CHECK 要求 `AI_USAGE < 0`），事件照样 `PROCESSED`、快照齐全。`replayed` 记 WARNING 后照常
`PROCESSED`（指向已有行）；`LedgerConflict` 判 `FAILED_FINAL`（`LEDGER_CONFLICT`），原账本行不动；
`TenantClosed`（② 读到关户前的旧值、⑧ 锁内读到 `CLOSED`）判 `FAILED_FINAL`（`ACCOUNT_CLOSED`）。

⚠️ **先扣项目额度，不够的部分再扣钱包**（设计闸门 #952 v9 §2.3，AIH-TASK-312）：只对 `PREPAID` 且
计价额 C > 0 的事件。⑧ 先锁钱包，再按 `ends_at` 升序锁该项目 `usable_from ≤ occurred_at < ends_at`
的账期，取第一个还有剩余的；**一个事件只用一个账期**，不够的部分从钱包扣，不拆到第二期。
`covered = min(C, 剩余)`、`billable = C − covered`（`subscription_rules.split_cost`）。
`billable > 0` 照上面调用 `post_transaction`（金额 −billable），失败时额度不动；
`billable = 0` 不经过它，所以自己锁租户行核对 `CLOSED`。
之后才增加 `allowance_used`、写 `warned_at` / `exhausted_at`；
首次到 80% 且账期未结束时写 `ALLOWANCE_WARNING` 出站事件
（一笔直接用完的不写，用完由扫描公布）。快照的 `billable_cost` 是钱包实际扣款，
另写 `subscription_period_id` 与 `allowance_covered_amount`。
不读、不锁、不改 `project_subscriptions`；内部计量与零计价事件的路径不变。

⚠️ 本模块的事务把 `innodb_lock_wait_timeout` 设为会话级 10 秒（MySQL）：发布方持排他锁时，
计费等待超过 10 秒就回滚、按可重试记一次，不长时间占着 worker。

⚠️ 日志绑定 `event_id`、`tenant_id`、`project_id`（§94），不打印金额与载荷；异常只记类型与
错误码（设计 §6）。

**扫描名额**（设计闸门 #522 v4 §2「改动点」第 0 条，AIH-TASK-141）：`bill_pending_events` 给了
`parallelism` 时，整轮扫描先在一条专用的 `AUTOCOMMIT` 连接上抢一把 MySQL 命名锁
`<库名>:usage-billing-sweep:<i>`（`i = 1 … parallelism`，`GET_LOCK` 超时 0），抢不到就不认领、
返回 0；每次认领与每次处理之前确认名额仍在自己手里，丢了就停下，本批剩余事件交给卡住回收。
名额不进入任何认领或处理事务，不改它们的 SQL、锁顺序与事务边界；SQLite 上不做限制。
"""

from __future__ import annotations

import datetime as dt
import enum
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final

from sqlalchemy import or_, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import session_scope
from app.models.ai_catalog import QUANTITY_FIELD, TOKEN_FIELDS, PayloadShape
from app.models.notifications import NotificationType
from app.models.subscriptions import SubscriptionPeriod
from app.models.tenancy import AccountStatus, BillingMode, Project, Tenant
from app.models.usage import ERROR_MESSAGE_LENGTH, UsageEvent, UsageEventStatus
from app.models.wallet import ReferenceType, TransactionType
from app.repositories import ai_catalog as catalog
from app.repositories import fx_rates as rates
from app.repositories import pricing_rules as rules
from app.repositories import subscriptions as subscription_repository
from app.repositories import wallet as wallet_repository
from app.repositories.wallet import LedgerConflict, TenantClosed, WalletNotFound, post_transaction
from app.services import subscription_events
from app.services.auth import utc_now
from app.services.pricing_engine import (
    ChargeOverflow,
    ChargeResolution,
    ChargeResult,
    ChargeStatus,
    price_resolved,
    resolve_charge_inputs,
)
from app.services.subscription_rules import (
    AllowanceSplit,
    allowance_marks,
    remaining_allowance,
    split_cost,
)

logger = logging.getLogger(__name__)

# 取当前时间（不带时区的 UTC）。可注入，测试据此冻结时钟。
type Clock = Callable[[], dt.datetime]
# 单调时钟（秒），只用来量一轮扫描的预算。
type Ticker = Callable[[], float]

# 设计 §2 写定的数值。
CLAIM_BATCH: Final = 20
# 一轮扫描的预算：Beat 每 10 秒一次、expires 9 秒，留出余量。
SWEEP_BUDGET_SECONDS: Final = 8.0
RECOVERY_BATCH: Final = 500
LOCK_WAIT_TIMEOUT_SECONDS: Final = 10
BACKOFF_CAP_SECONDS: Final = 300

# `error_code`。计价错误的细分码来自 T-G（`PricingErrorCode`），溢出来自 `ChargeOverflow.code`。
ACCOUNT_CLOSED: Final = "ACCOUNT_CLOSED"
LEDGER_CONFLICT: Final = "LEDGER_CONFLICT"
AMOUNT_OUT_OF_RANGE: Final = ChargeOverflow.code
STALE_PROCESSING: Final = "STALE_PROCESSING"
STALE_PROCESSING_EXHAUSTED: Final = "STALE_PROCESSING_EXHAUSTED"
# 意外异常的三种：锁等待超时、死锁、其余一切。
LOCK_WAIT_TIMEOUT: Final = "LOCK_WAIT_TIMEOUT"
DEADLOCK: Final = "DEADLOCK"
UNEXPECTED_ERROR: Final = "UNEXPECTED_ERROR"

# MySQL 错误号。
_ER_LOCK_WAIT_TIMEOUT: Final = 1205
_ER_LOCK_DEADLOCK: Final = 1213
# 会话级（默认 50 秒）。⚠️ 计费 worker 用自己的引擎（app/tasks/usage_billing.py），连接回池后
# 带着这个值也只影响计费自己的事务。
_SET_LOCK_WAIT: Final = text(f"SET SESSION innodb_lock_wait_timeout = {LOCK_WAIT_TIMEOUT_SECONDS}")

# 扫描名额的命名锁名字（设计闸门 #522 v4 §2）：只在 SQL 里拼，`slot` 是绑定参数。带上库名，是因为
# 命名锁在整个 MySQL 实例内共享：压测库、CI 的各个测试库不能和生产库抢同一组名额。
# ⚠️ 字面量里的冒号要写成 `\:`：`text()` 找绑定参数时不看引号，`':usage-…'` 会被当成参数 `usage`。
_SWEEP_SLOT_NAME: Final = r"CONCAT(DATABASE(), '\:usage-billing-sweep\:', :slot)"
_GET_LOCK: Final = text(f"SELECT GET_LOCK({_SWEEP_SLOT_NAME}, 0)")
_HOLDS_LOCK: Final = text(f"SELECT IS_USED_LOCK({_SWEEP_SLOT_NAME}) = CONNECTION_ID()")
_RELEASE_LOCK: Final = text(f"SELECT RELEASE_LOCK({_SWEEP_SLOT_NAME})")

# 可认领的状态（`FAILED_RETRYABLE` 还要到期）。
CLAIMABLE_STATUSES: Final = (UsageEventStatus.RECEIVED, UsageEventStatus.FAILED_RETRYABLE)


class Outcome(enum.StrEnum):
    """What one processing attempt ended in (for the task's log line and the tests)."""

    PROCESSED = "PROCESSED"
    MODEL_UNKNOWN = "MODEL_UNKNOWN"
    PRICING_ERROR = "PRICING_ERROR"
    FX_RATE_ERROR = "FX_RATE_ERROR"
    FAILED_FINAL = "FAILED_FINAL"
    # ⑤：持锁后 `occurred_at > now_r`，改回 RECEIVED（防御性，不应发生）。
    NOT_DUE = "NOT_DUE"
    # ①：不再是 PROCESSING，或令牌不是自己的（已被回收、另有人处理）。
    ABANDONED = "ABANDONED"
    # 意外异常：主事务回滚，失败另行记录（FAILED_RETRYABLE 或达到上限的 FAILED_FINAL）。
    FAILED = "FAILED"


@dataclass(frozen=True)
class Claim:
    """One claimed event: its internal id and the fencing token this claim wrote."""

    id: int
    token: str


@dataclass(frozen=True)
class SweepResult:
    claimed: int
    outcomes: dict[Outcome, int] = field(default_factory=dict)


def backoff_seconds(attempt_count: int) -> int:
    """`min(2^n, 300)` seconds, `n` the attempts so far (counted at claim time)."""
    # 指数先夹到 16：2^16 早已超过封顶，不让一个异常大的计数算出巨大的整数。
    exponent = min(max(attempt_count, 0), 16)
    return min(2**exponent, BACKOFF_CAP_SECONDS)


def failure_code(error: BaseException) -> str:
    """`LOCK_WAIT_TIMEOUT` / `DEADLOCK` from MySQL's error number, `UNEXPECTED_ERROR` otherwise."""
    if isinstance(error, DBAPIError) and error.orig is not None:
        arguments = getattr(error.orig, "args", ())
        number = arguments[0] if arguments else None
        if number == _ER_LOCK_WAIT_TIMEOUT:
            return LOCK_WAIT_TIMEOUT
        if number == _ER_LOCK_DEADLOCK:
            return DEADLOCK
    return UNEXPECTED_ERROR


def _seconds(moment: dt.datetime) -> dt.datetime:
    # MySQL 的 DATETIME 不存小数秒（插入时还会四舍五入）：服务端时间一律截到整秒。
    return moment.replace(microsecond=0)


def _limit_lock_wait(session: Session) -> None:
    """Session-level `innodb_lock_wait_timeout = 10` (MySQL; SQLite has no such wait)."""
    if session.get_bind().dialect.name == "mysql":
        session.execute(_SET_LOCK_WAIT)


def _lock_event(session: Session, event_id: int) -> UsageEvent | None:
    # ⚠️ `populate_existing=True`：锁拿到了，读到的也必须是库里的当前值。
    statement = (
        select(UsageEvent)
        .where(UsageEvent.id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one_or_none()


def _holds(event: UsageEvent | None, claim: Claim) -> bool:
    """The fencing check: still PROCESSING under this claim's token."""
    return (
        event is not None
        and event.status is UsageEventStatus.PROCESSING
        and event.claim_token == claim.token
    )


def _clear_claim(event: UsageEvent) -> None:
    # 所有离开 PROCESSING 的跃迁都同时清空三列认领字段（认领 CHECK 要求）。
    event.claim_token = None
    event.claimed_at = None
    event.lease_expires_at = None


def _context(event: UsageEvent) -> dict[str, object]:
    """What a log line about an event carries (§94): ids only, never amounts or the payload."""
    return {
        "event_id": event.event_id,
        "tenant_id": event.tenant_id,
        "project_id": event.project_id,
    }


# --- 认领 -------------------------------------------------------------------------------


def claim_events(
    factory: sessionmaker[Session],
    *,
    lease_seconds: int,
    clock: Clock = utc_now,
    limit: int = CLAIM_BATCH,
) -> list[Claim]:
    """Claim up to `limit` due events in one short transaction (design §2 Ⓐ–Ⓒ).

    提交之后 `PROCESSING` 对外可见（§82「safely claim RECEIVED → PROCESSING」）。`occurred_at`
    晚于当前时间的事件（摄取允许最多 300 秒的未来偏差）不认领、尝试次数不变，到时再说。
    """
    with session_scope(factory) as session:
        _limit_lock_wait(session)
        now = clock()
        due = or_(UsageEvent.next_attempt_at.is_(None), UsageEvent.next_attempt_at <= now)
        statement = (
            select(UsageEvent.id)
            .where(
                UsageEvent.status.in_(CLAIMABLE_STATUSES),
                due,
                UsageEvent.occurred_at <= now,
            )
            .order_by(UsageEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        ids = list(session.execute(statement).scalars().all())
        claimed_at = _seconds(now)
        lease_expires_at = claimed_at + dt.timedelta(seconds=lease_seconds)
        claims = []
        for event_id in ids:
            # 每次认领一个新的 uuid4：被回收后再认领的事件，原处理者在 ① 看到令牌不同而放弃。
            token = str(uuid.uuid4())
            session.execute(
                update(UsageEvent)
                .where(UsageEvent.id == event_id)
                .values(
                    status=UsageEventStatus.PROCESSING,
                    claim_token=token,
                    claimed_at=claimed_at,
                    lease_expires_at=lease_expires_at,
                    attempt_count=UsageEvent.attempt_count + 1,
                )
                .execution_options(synchronize_session=False)
            )
            claims.append(Claim(id=event_id, token=token))
    return claims


# --- 处理 -------------------------------------------------------------------------------


def _quantities(event: UsageEvent) -> dict[str, int | Decimal]:
    """The event's quantities by 025's `quantity_field` (the four token fields, or `quantity`)."""
    if event.payload_shape is PayloadShape.LLM_TOKEN_FIELDS:
        return {name: getattr(event, name) for name in TOKEN_FIELDS}
    assert event.quantity is not None
    return {QUANTITY_FIELD: event.quantity}


def _settle(
    event: UsageEvent,
    status: UsageEventStatus,
    code: str | None,
    resolution: ChargeResolution | None = None,
) -> None:
    """Leave PROCESSING for an error state: no financial effect, the claim cleared.

    已解析到的模型照样写进 `provider_id` / `model_id`（模型未知时为空），给管理员看缺什么。
    """
    model = resolution.model if resolution is not None else None
    event.provider_id = model.provider_id if model is not None else None
    event.model_id = model.model_id if model is not None else None
    event.status = status
    event.error_code = code
    event.error_message = None
    event.next_attempt_at = None
    _clear_claim(event)


@dataclass(frozen=True)
class _AllowanceUse:
    """The one period an event draws on, and how its cost splits (design gate #952 v9 §2.3)."""

    period: SubscriptionPeriod
    split: AllowanceSplit


def _first_with_allowance(periods: list[SubscriptionPeriod]) -> SubscriptionPeriod | None:
    """The first period (`ends_at` ascending) that has allowance left; never more than one."""
    for period in periods:
        if period.allowance_used < period.allowance_granted:
            return period
    return None


def _use_allowance(
    session: Session,
    event: UsageEvent,
    tenant: Tenant,
    use: _AllowanceUse,
    balance: Decimal,
    processed_at: dt.datetime,
) -> None:
    """Draw `covered` from the locked period: `allowance_used`, `warned_at`, `exhausted_at`.

    首次到 80% 写 `warned_at`；账期未结束（`processed_at < ends_at`）且这一笔没有直接用完时才写
    `ALLOWANCE_WARNING`（`balance` 是这笔扣款之后钱包锁内的余额）。用完只写 `exhausted_at`，
    通知由扫描公布。
    """
    period = use.period
    covered = use.split.covered
    marks = allowance_marks(period.allowance_used, covered, period.allowance_granted)
    period.allowance_used = period.allowance_used + covered
    if marks.warned and period.warned_at is None:
        period.warned_at = processed_at
        if marks.warning_notice and processed_at < period.ends_at:
            project = session.get(Project, event.project_id)
            assert project is not None
            subscription_events.add_subscription_changed(
                session,
                tenant=tenant,
                project_public_id=project.public_id,
                notice=NotificationType.ALLOWANCE_WARNING,
                balance=balance,
                # 用量处理不读订阅行：不改公布值，两个键都为空（§2.6）。
                allowance_available=None,
                status_version=None,
                now=processed_at,
            )
    if marks.exhausted and period.exhausted_at is None:
        period.exhausted_at = processed_at


def _write_snapshot(
    event: UsageEvent,
    resolution: ChargeResolution,
    charge: ChargeResult,
    billing_mode: BillingMode,
    wallet_transaction_id: int | None,
    processed_at: dt.datetime,
    allowance: _AllowanceUse | None = None,
) -> None:
    """⑨: the §14 / §79 snapshot, stored values exactly as T-G returned them; PROCESSED.

    用了额度时（`allowance`）`billable_cost` 是钱包实际扣款 C − covered，另写账期与抵扣额；
    没用额度的事件不碰这两列。
    """
    assert resolution.model is not None and resolution.provider_price is not None
    assert resolution.pricing_rule is not None
    event.provider_id = resolution.model.provider_id
    event.model_id = resolution.model.model_id
    event.provider_price_version_id = resolution.provider_price.version_id
    event.pricing_rule_id = resolution.pricing_rule.rule_id
    event.fx_rate_version_id = (
        resolution.fx_rate.version_id if resolution.fx_rate is not None else None
    )
    event.provider_source_currency = charge.provider_source_currency
    event.provider_source_cost = charge.provider_source_cost
    event.fx_rate_applied = charge.fx_rate_applied
    event.estimated_provider_cost_myr = charge.estimated_provider_cost_myr
    event.billing_mode_snapshot = billing_mode.value
    if billing_mode is BillingMode.INTERNAL_METERED_ONLY:
        event.billable_cost = Decimal(0)
        event.reference_customer_price = charge.billable_cost
    elif allowance is not None:
        event.billable_cost = allowance.split.billable
        event.reference_customer_price = None
        event.subscription_period_id = allowance.period.id
        event.allowance_covered_amount = allowance.split.covered
    else:
        event.billable_cost = charge.billable_cost
        event.reference_customer_price = None
    event.wallet_transaction_id = wallet_transaction_id
    event.status = UsageEventStatus.PROCESSED
    # ADR-0003：入账期间按 `processed_at`（本事务的服务端时刻，整秒）。
    event.processed_at = processed_at
    event.error_code = None
    event.error_message = None
    event.next_attempt_at = None
    _clear_claim(event)


def _process(session: Session, claim: Claim, clock: Clock) -> Outcome:
    """①–⑨ in the caller's transaction. Writes go through the event row and `post_transaction`."""
    _limit_lock_wait(session)
    # ① 事件行（X），核对防护令牌。
    event = _lock_event(session, claim.id)
    if not _holds(event, claim):
        return Outcome.ABANDONED
    assert event is not None

    # ② 租户：普通读。只用于 CLOSED 判断（终态，读到旧值的窗口由关户前置条件挡住）。
    tenant = session.get(Tenant, event.tenant_id)
    assert tenant is not None
    if tenant.account_status is AccountStatus.CLOSED:
        # AIH-TASK-020 的契约：关户后不入账，进人工复核。DISABLED 照常计费（§112.1）。
        _settle(event, UsageEventStatus.FAILED_FINAL, ACCOUNT_CLOSED)
        return Outcome.FAILED_FINAL

    # ③ 供应商行（S）：`resolve_model` 里加锁。供应商代码未知时没有锁可拿，
    # 下面照样判 MODEL_UNKNOWN。返回值留给 ⑥，不再解析第二遍（设计闸门 #528 v1）。
    model = catalog.resolve_model(
        session, event.provider_code_raw, event.model_code_raw, event.occurred_at
    )
    # ④ fx_rate_locks（S）→ pricing_rule_locks（S）。
    rates.lock_fx_rates_shared(session)
    rules.lock_pricing_rules_shared(session)

    # ⑤ 三把共享锁都拿到之后才取 now_r。认领时已过滤 occurred_at ≤ now_c，这里不应成立。
    now = clock()
    if not catalog.is_due(event.occurred_at, now):
        event.status = UsageEventStatus.RECEIVED
        event.attempt_count = event.attempt_count - 1
        _clear_claim(event)
        return Outcome.NOT_DUE

    # ⑥ 价格版本、汇率、规则（T-G）。传入 ③ 的模型：模型与三把共享锁不再取第二遍。
    # 模型未知时 `model` 为 None，走默认路径自己再解析一次，返回 MODEL_UNKNOWN。
    resolution = resolve_charge_inputs(
        session,
        tenant_id=event.tenant_id,
        # 事件的项目由集成凭据派生（§11），项目级规则只给本项目的事件计费（设计闸门 #507 v4）。
        project_id=event.project_id,
        provider_code=event.provider_code_raw,
        model_code=event.model_code_raw,
        meter_type_id=event.usage_meter_type_id,
        occurred_at=event.occurred_at,
        locking=True,
        resolved_model=model,
    )
    if resolution.status is not ChargeStatus.PRICED:
        code = resolution.error_code.value if resolution.error_code is not None else None
        _settle(event, UsageEventStatus(resolution.status.value), code, resolution)
        return Outcome(resolution.status.value)

    # ⑦ 计价（纯函数）。
    try:
        charge = price_resolved(resolution, _quantities(event))
    except ChargeOverflow:
        _settle(event, UsageEventStatus.FAILED_FINAL, AMOUNT_OUT_OF_RANGE, resolution)
        return Outcome.FAILED_FINAL

    # ⑧ 扣费：钱包（X）→ 账期（X）→ 租户（X）。跃迁、status_version、审计、outbox、低余额事件都在
    # `post_transaction` 里面；额度在它之后才改（设计闸门 #952 v9 §2.3）。
    processed_at = _seconds(now)
    wallet_transaction_id: int | None = None
    allowance: _AllowanceUse | None = None
    if tenant.billing_mode is BillingMode.PREPAID and charge.billable_cost > 0:
        # 钱包锁提前到读账期之前；`post_transaction` 再锁一次是同一把锁。
        wallet = wallet_repository.lock_wallet(session, event.tenant_id)
        if wallet is None:
            raise WalletNotFound("WALLET_NOT_FOUND")
        # 钱包锁内的余额；有新账本行时换成它的 `balance_after`。
        balance = wallet.balance
        periods = subscription_repository.lock_usable_periods(
            session,
            tenant_id=event.tenant_id,
            project_id=event.project_id,
            occurred_at=event.occurred_at,
        )
        period = _first_with_allowance(periods)
        billable = charge.billable_cost
        if period is not None:
            remaining = remaining_allowance(period.allowance_granted, period.allowance_used)
            allowance = _AllowanceUse(period, split_cost(charge.billable_cost, remaining))
            billable = allowance.split.billable
        if billable > 0:
            # 先入账、后改额度：这里判失败时额度还没动。
            try:
                posted = post_transaction(
                    session,
                    tenant_id=event.tenant_id,
                    transaction_type=TransactionType.AI_USAGE,
                    amount=-billable,
                    reference_type=ReferenceType.USAGE_EVENT,
                    reference_id=event.event_id,
                    now=processed_at,
                )
            except LedgerConflict:
                # 同一 event_id 已有金额不同的账本行：只可能是缺陷。原账本行不动，P1 告警。
                logger.error(
                    "A usage event's ledger reference was already posted with another amount",
                    extra={**_context(event), "error_code": LEDGER_CONFLICT},
                )
                _settle(event, UsageEventStatus.FAILED_FINAL, LEDGER_CONFLICT, resolution)
                return Outcome.FAILED_FINAL
            except TenantClosed:
                # ② 是普通读，可能读到关户提交前的旧值；⑧ 的租户锁内读到 CLOSED（设计闸门 #707
                # v3 §2「契约一」）。与 ② 判出的结果相同：不入账，进人工复核。
                logger.info(
                    "A usage event's tenant was closed before it could be posted",
                    extra=_context(event),
                )
                _settle(event, UsageEventStatus.FAILED_FINAL, ACCOUNT_CLOSED, resolution)
                return Outcome.FAILED_FINAL
            if posted.replayed:
                # 已有同额账本行：前一次提交了账本却没提交事件 —— 二者同事务，所以同样是缺陷信号。
                logger.warning(
                    "A usage event's ledger row already existed; linking it instead of posting",
                    extra=_context(event),
                )
            else:
                balance = posted.balance
            wallet_transaction_id = posted.transaction.id
        elif wallet_repository.lock_tenant(session, event.tenant_id).account_status is (
            AccountStatus.CLOSED
        ):
            # 完全由额度抵扣：不经过 `post_transaction`，所以改额度之前自己在租户锁内核对关户，
            # 结果与它相同：额度不动，进人工复核。
            logger.info(
                "A usage event's tenant was closed before its allowance could be used",
                extra=_context(event),
            )
            _settle(event, UsageEventStatus.FAILED_FINAL, ACCOUNT_CLOSED, resolution)
            return Outcome.FAILED_FINAL
        if allowance is not None:
            _use_allowance(session, event, tenant, allowance, balance, processed_at)

    # ⑨ 快照、PROCESSED、processed_at、清认领。提交由调用方的 session_scope 做。
    _write_snapshot(
        event,
        resolution,
        charge,
        tenant.billing_mode,
        wallet_transaction_id,
        processed_at,
        allowance,
    )
    return Outcome.PROCESSED


def record_failure(
    factory: sessionmaker[Session],
    claim: Claim,
    *,
    code: str,
    error_type: str,
    max_attempts: int,
    clock: Clock = utc_now,
) -> UsageEventStatus | None:
    """After the processing transaction rolled back: one short transaction (design §2).

    仍是 PROCESSING 且令牌是自己的才写：`FAILED_RETRYABLE`，`next_attempt_at = now + min(2^n, 300)`
    （`n` 即认领时已 +1 的 `attempt_count`）；达到 `max_attempts` 写 `FAILED_FINAL`（保留这次的
    错误码）。返回写入的状态；令牌不匹配时什么都不写，返回 `None`。
    """
    with session_scope(factory) as session:
        _limit_lock_wait(session)
        event = _lock_event(session, claim.id)
        if not _holds(event, claim):
            return None
        assert event is not None
        now = _seconds(clock())
        event.error_code = code
        event.error_message = error_type[:ERROR_MESSAGE_LENGTH]
        if event.attempt_count >= max_attempts:
            event.status = UsageEventStatus.FAILED_FINAL
            event.next_attempt_at = None
        else:
            event.status = UsageEventStatus.FAILED_RETRYABLE
            wait = dt.timedelta(seconds=backoff_seconds(event.attempt_count))
            event.next_attempt_at = now + wait
        _clear_claim(event)
        return event.status


def process_event(
    factory: sessionmaker[Session],
    claim: Claim,
    *,
    max_attempts: int,
    clock: Clock = utc_now,
) -> Outcome:
    """One event, one transaction (①–⑨). An unexpected error rolls it back and is recorded apart.

    记失败的短事务本身也失败时（例如数据库此刻不可用），事件停在 PROCESSING，租约过期后由
    卡住回收处理（设计 §5）。
    """
    try:
        with session_scope(factory) as session:
            return _process(session, claim, clock)
    except Exception as error:
        code = failure_code(error)
        error_type = type(error).__name__
        logger.warning(
            "Billing a usage event failed; the attempt is recorded",
            extra={"usage_event": claim.id, "error_type": error_type, "error_code": code},
        )
        try:
            record_failure(
                factory,
                claim,
                code=code,
                error_type=error_type,
                max_attempts=max_attempts,
                clock=clock,
            )
        except Exception as again:
            logger.error(
                "Recording a billing failure failed; stale recovery takes the event over",
                extra={"usage_event": claim.id, "error_type": type(again).__name__},
            )
        return Outcome.FAILED


# --- 扫描名额（设计闸门 #522 v4 §2） -------------------------------------------------------


def _get_lock(connection: Connection, slot: int) -> int | None:
    """`GET_LOCK(<slot name>, 0)`, as MySQL returns it (1 / 0 / None). Raises on failure."""
    return connection.execute(_GET_LOCK, {"slot": slot}).scalar()


def _holds_lock(connection: Connection, slot: int) -> int | None:
    """`IS_USED_LOCK(<slot name>) = CONNECTION_ID()`, as MySQL returns it. Raises on failure."""
    return connection.execute(_HOLDS_LOCK, {"slot": slot}).scalar()


def _release_lock(connection: Connection, slot: int) -> int | None:
    """`RELEASE_LOCK(<slot name>)`, as MySQL returns it (1 / 0 / None). Raises on failure."""
    return connection.execute(_RELEASE_LOCK, {"slot": slot}).scalar()


@dataclass(frozen=True)
class _SweepSlot:
    """The slot this sweep holds; `connection` is `None` where nothing is limited (SQLite)."""

    connection: Connection | None
    slot: int

    def held(self) -> bool:
        """Before every claim and event: still ours? 0, NULL or an error means lost."""
        if self.connection is None:
            return True
        try:
            result = _holds_lock(self.connection, self.slot)
        except Exception as error:
            logger.warning(
                "The usage billing sweep slot could not be confirmed; the sweep stops",
                extra={"slot": self.slot, "error_type": type(error).__name__},
            )
            return False
        if result != 1:
            logger.warning(
                "The usage billing sweep slot was lost; the sweep stops",
                extra={"slot": self.slot, "result": result},
            )
            return False
        return True


def _take_slot(connection: Connection, parallelism: int) -> int | None:
    """Slots 1 … `parallelism` in order, `GET_LOCK` with no wait; the first one taken, or `None`.

    `GET_LOCK` 返回 NULL 或语句失败时不再试后面的名额（多半是这条连接或 MySQL 有问题，跳过这一轮）；
    失败时丢弃连接，不把可能带着命名锁的连接还回池里。
    """
    for slot in range(1, parallelism + 1):
        try:
            result = _get_lock(connection, slot)
        except Exception as error:
            logger.warning(
                "Taking a usage billing sweep slot failed; this sweep is skipped",
                extra={"slot": slot, "error_type": type(error).__name__},
            )
            connection.invalidate()
            return None
        if result is None:
            logger.warning(
                "Taking a usage billing sweep slot returned NULL; this sweep is skipped",
                extra={"slot": slot},
            )
            return None
        if result == 1:
            return slot
    logger.debug(
        "Every usage billing sweep slot is taken; this sweep is skipped",
        extra={"parallelism": parallelism},
    )
    return None


def _give_back(connection: Connection, slot: int) -> None:
    """`RELEASE_LOCK`; when that fails, invalidate the connection (MySQL drops the lock with it)."""
    try:
        result = _release_lock(connection, slot)
    except Exception as error:
        logger.warning(
            "Releasing the usage billing sweep slot failed; its connection is discarded",
            extra={"slot": slot, "error_type": type(error).__name__},
        )
        connection.invalidate()
        return
    if result != 1:
        logger.warning(
            "The usage billing sweep slot was not released; its connection is discarded",
            extra={"slot": slot, "result": result},
        )
        connection.invalidate()


@contextmanager
def _sweep_slot(factory: sessionmaker[Session], parallelism: int) -> Iterator[_SweepSlot | None]:
    """One of `parallelism` sweep slots for the whole sweep, or `None` when none can be taken.

    专用连接（`AUTOCOMMIT`，不与认领和处理的 session 共用）；结束时（包括抛异常、名额已丢）在
    `finally` 里释放。SQLite 没有命名锁：名额永远抢得到。
    """
    engine = factory.kw["bind"]
    assert engine is not None
    if engine.dialect.name != "mysql":
        yield _SweepSlot(connection=None, slot=1)
        return
    connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        slot = _take_slot(connection, parallelism)
        if slot is None:
            yield None
            return
        try:
            yield _SweepSlot(connection=connection, slot=slot)
        finally:
            _give_back(connection, slot)
    finally:
        connection.close()


def _sweep(
    factory: sessionmaker[Session],
    held: Callable[[], bool],
    *,
    lease_seconds: int,
    max_attempts: int,
    clock: Clock,
    ticker: Ticker,
    budget_seconds: float,
) -> SweepResult:
    started = ticker()
    claimed = 0
    outcomes: Counter[Outcome] = Counter()
    while ticker() - started < budget_seconds:
        if not held():
            break
        claims = claim_events(factory, lease_seconds=lease_seconds, clock=clock)
        if not claims:
            break
        claimed += len(claims)
        for claim in claims:
            # 名额丢了：本批剩下的留在 PROCESSING，租约过期后由卡住回收放回。
            if not held():
                return SweepResult(claimed=claimed, outcomes=dict(outcomes))
            outcomes[process_event(factory, claim, max_attempts=max_attempts, clock=clock)] += 1
    return SweepResult(claimed=claimed, outcomes=dict(outcomes))


def bill_pending_events(
    factory: sessionmaker[Session],
    *,
    lease_seconds: int,
    max_attempts: int,
    clock: Clock = utc_now,
    ticker: Ticker = time.monotonic,
    budget_seconds: float = SWEEP_BUDGET_SECONDS,
    parallelism: int | None = None,
) -> SweepResult:
    """One Beat run: claim and process until nothing is due or the 8-second budget is spent.

    预算只在认领前检查：已认领的一批全部处理完，不留给租约。`parallelism` 给了值时先抢
    `parallelism` 个扫描名额之一，抢不到就不认领、返回 `claimed == 0`；`None` 不抢名额。
    """
    if parallelism is not None and parallelism < 1:
        raise ValueError("parallelism must be at least 1")

    def sweep(held: Callable[[], bool]) -> SweepResult:
        return _sweep(
            factory,
            held,
            lease_seconds=lease_seconds,
            max_attempts=max_attempts,
            clock=clock,
            ticker=ticker,
            budget_seconds=budget_seconds,
        )

    if parallelism is None:
        return sweep(lambda: True)
    with _sweep_slot(factory, parallelism) as slot:
        if slot is None:
            return SweepResult(claimed=0)
        return sweep(slot.held)


# --- 卡住回收（§110） ------------------------------------------------------------------


def recover_stale_processing(
    factory: sessionmaker[Session],
    *,
    max_attempts: int,
    clock: Clock = utc_now,
    limit: int = RECOVERY_BATCH,
) -> int:
    """Release events whose lease expired while still PROCESSING (design §2). Returns how many.

    ⚠️ `FOR UPDATE SKIP LOCKED`：仍被某个处理事务持有行锁的事件（即使已过租约，例如在等钱包锁）
    不会被回收，所以回收不与正在进行的处理竞争；只有持有者已崩溃、连接已断、行锁已释放的孤儿
    才会被回收。未达上限：`FAILED_RETRYABLE`（`STALE_PROCESSING`，立即可再认领）；达到上限：
    `FAILED_FINAL`（`STALE_PROCESSING_EXHAUSTED`）。
    """
    with session_scope(factory) as session:
        _limit_lock_wait(session)
        now = clock()
        statement = (
            select(UsageEvent)
            .where(
                UsageEvent.status == UsageEventStatus.PROCESSING,
                UsageEvent.lease_expires_at < now,
            )
            .order_by(UsageEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        stale = list(session.execute(statement).scalars().all())
        stamp = _seconds(now)
        for event in stale:
            claimed_at = event.claimed_at
            if event.attempt_count >= max_attempts:
                event.status = UsageEventStatus.FAILED_FINAL
                event.error_code = STALE_PROCESSING_EXHAUSTED
                event.next_attempt_at = None
            else:
                event.status = UsageEventStatus.FAILED_RETRYABLE
                event.error_code = STALE_PROCESSING
                event.next_attempt_at = stamp
            event.error_message = None
            _clear_claim(event)
            logger.warning(
                "Recovered a usage event stuck in PROCESSING past its lease",
                extra={
                    **_context(event),
                    "claimed_at": claimed_at.isoformat() if claimed_at is not None else None,
                    "attempt_count": event.attempt_count,
                    "error_code": event.error_code,
                },
            )
        return len(stale)


__all__ = [
    "ACCOUNT_CLOSED",
    "AMOUNT_OUT_OF_RANGE",
    "BACKOFF_CAP_SECONDS",
    "CLAIMABLE_STATUSES",
    "CLAIM_BATCH",
    "DEADLOCK",
    "LEDGER_CONFLICT",
    "LOCK_WAIT_TIMEOUT",
    "LOCK_WAIT_TIMEOUT_SECONDS",
    "RECOVERY_BATCH",
    "STALE_PROCESSING",
    "STALE_PROCESSING_EXHAUSTED",
    "SWEEP_BUDGET_SECONDS",
    "UNEXPECTED_ERROR",
    "Claim",
    "Outcome",
    "SweepResult",
    "backoff_seconds",
    "bill_pending_events",
    "claim_events",
    "failure_code",
    "process_event",
    "record_failure",
    "recover_stale_processing",
]
