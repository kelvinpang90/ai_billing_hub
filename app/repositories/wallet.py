"""Wallet and ledger data access (spec §7, §8, §77, §78, §81; design gate #88 v6).

⚠️ **只 flush，不 commit**（与 app/repositories/tenancy.py 同一约定）。一次记账的
账本行、调账审计、计费状态跃迁与出站事件由调用方在同一个事务里一次提交
（Invariant 13）。

⚠️ **这里没有任何 UPDATE wallets。**账本行由 `post_transaction` 插入，钱包的
余额与版本由迁移 0006 的 AFTER INSERT 触发器在同一条语句里推进；直接改钱包会被
BEFORE UPDATE 触发器拒绝。也没有任何更新或删除账本的函数（Invariant 5）。

⚠️ **加锁顺序固定为钱包 → 租户**，同一租户的记账与状态跃迁因此串行，不会互相
死锁。这一层不重试：锁等待超时与死锁以 `OperationalError` 抛给调用方，由它回滚
后决定是否重试 —— 幂等键保证重试只有一次效果。

⚠️ 这里不写日志。异常消息只含问题码，不含 `description` 或 `metadata_json`。

客户钱包流水导出（AIH-TASK-116，设计闸门 #435 v10 §2「接口二」）：
`list_transactions_for_customer_export` 只读、不加锁，只 SELECT 客户白名单需要的 8 列；
MySQL 上的执行预算、`QueryTooBroad` 与 3024 转换复用 app/repositories/usage_events.py 的。

余额核对的流式判定（AIH-TASK-130，设计闸门 #474 v13 §2「钱包判定」）：
`check_wallet_snapshot` 在调用方的事务里只用普通读，按键集分块读账本、逐行喂给
`ledger_problems_in_order`，内存与账本行数无关；`ledger_problems` 排序后委托它，规则只有一份。
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, NamedTuple

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.models.auth import AuditAction, AuditLog, DomainOutbox, OutboxStatus, User
from app.models.base import MONEY_PRECISION, MONEY_SCALE
from app.models.tenancy import (
    AccountStatus,
    BillingMode,
    BillingStatus,
    IntegrationStatus,
    Tenant,
    compose_effective_status,
)
from app.models.usage import UsageEvent
from app.models.wallet import (
    ADJUSTMENT_REFERENCE_TYPES,
    CREDIT_TYPES,
    DEBIT_TYPES,
    REFERENCE_TYPE_FOR,
    WALLET_CURRENCY,
    ReferenceType,
    TransactionType,
    Wallet,
    WalletTransaction,
)
from app.repositories.tenancy import bump_status_version
from app.repositories.usage_events import CUSTOMER_USAGE_QUERY_TIMEOUT_MS, run_bounded

# 出站事件（设计 §2）。⚠️ 这两个字符串是将来投递任务选处理器的键，改名等于让
# 已经躺在 domain_outbox 里的行认不出自己。
EVENT_BILLING_STATUS_CHANGED: Final = "tenant.billing_status_changed"
EVENT_LOW_BALANCE: Final = "tenant.low_balance"
AGGREGATE_TENANT: Final = "tenant"
ENTITY_WALLET_TRANSACTION: Final = "wallet_transaction"
# 计费状态跃迁的操作者是系统本身，不是任何用户。
SYSTEM_ACTOR_ROLE: Final = "SYSTEM"
REASON_BALANCE_POSITIVE: Final = "BALANCE_POSITIVE"
REASON_BALANCE_NON_POSITIVE: Final = "BALANCE_NON_POSITIVE"

# `list_transactions_for_tenant` 一页的上限。
MAX_PAGE_SIZE: Final = 200

# INV-7（成本、毛利）与 INV-9（对话内容）：metadata_json 里不许出现的键，
# 任意嵌套层级、不分大小写。
FORBIDDEN_METADATA_KEYS: Final = frozenset(
    {
        "cost",
        "provider_cost",
        "margin",
        "estimated_provider_cost_myr",
        "prompt",
        "response",
        "messages",
        "content",
    }
)

# `verify_wallet` 的问题码。空列表 = 一致。
WALLET_MISSING: Final = "WALLET_MISSING"
LEDGER_MISSING: Final = "LEDGER_MISSING"
BALANCE_NOT_LEDGER_SUM: Final = "BALANCE_NOT_LEDGER_SUM"
BALANCE_NOT_LAST_BALANCE_AFTER: Final = "BALANCE_NOT_LAST_BALANCE_AFTER"
VERSION_NOT_LAST_SEQUENCE: Final = "VERSION_NOT_LAST_SEQUENCE"
SEQUENCE_GAP: Final = "SEQUENCE_GAP"
CHAIN_BROKEN: Final = "CHAIN_BROKEN"
ROW_ARITHMETIC_BROKEN: Final = "ROW_ARITHMETIC_BROKEN"
BILLING_STATUS_MISMATCH: Final = "BILLING_STATUS_MISMATCH"

# `TenantClosed` 的问题码，与支付确认与人工入账的 `TENANT_CLOSED` 同一个字符串。
TENANT_CLOSED: Final = "TENANT_CLOSED"

# `check_wallet_snapshot` 每块账本 SELECT 在 MySQL 上的执行上限（毫秒，设计闸门 #474 v13 §2）。
LEDGER_CHUNK_TIMEOUT_MS: Final = 60000

_QUANTUM = Decimal(1).scaleb(-MONEY_SCALE)
# DECIMAL(20,8) 装得下的绝对值上限（不含）：整数部分 12 位。
_MONEY_LIMIT = Decimal(10) ** (MONEY_PRECISION - MONEY_SCALE)
# 与列宽一致：wallet_transactions.reference_id / description、audit_logs.actor_role。
_REFERENCE_ID_LENGTH = 64
_DESCRIPTION_LENGTH = 255
_ACTOR_ROLE_LENGTH = 32
# audit_logs.user_agent 的列宽，与 app/services/auth.py 的 `record_audit` 同一截法。
_USER_AGENT_LENGTH = 512


class LedgerError(Exception):
    """Base of every ledger error. The message is a problem code, never business data."""


class InvalidAmount(LedgerError):
    """Not a finite, non-zero Decimal that fits DECIMAL(20,8) without rounding."""


class InvalidTransaction(LedgerError):
    """Type, sign, source, reason, actor, reference or metadata is not acceptable."""


class WalletNotFound(LedgerError):
    """The tenant has no wallet."""


class LedgerConflict(LedgerError):
    """The same financial source was already posted with a different effect."""


class TenantClosed(LedgerError):
    """The tenant is CLOSED: no new ledger row (design gate #707 v3 §2「契约一」)."""


@dataclass(frozen=True)
class PostResult:
    transaction: WalletTransaction
    # True = 同一来源已记过且完全一致：返回既有行，什么都没写。
    replayed: bool

    @property
    def balance(self) -> Decimal:
        """以账本行为准：钱包对象在记账后已过期（触发器在库里改写了它）。"""
        return self.transaction.balance_after


@dataclass(frozen=True)
class LedgerLine:
    """What `ledger_problems` needs from one ledger row."""

    wallet_sequence: int
    amount: Decimal
    balance_before: Decimal
    balance_after: Decimal


# --- 纯函数：不碰数据库，test_wallet_rules.py 直接测 ---------------------------


def fits_money(value: Decimal) -> bool:
    return abs(value) < _MONEY_LIMIT


def validate_amount(amount: object) -> Decimal:
    """Return `amount` unchanged if it may be posted; raise `InvalidAmount` otherwise.

    ⚠️ **不舍入。**超过 8 位小数直接拒绝：spec §80 那唯一一次 `ROUND_HALF_UP`
    发生在定价层，账本层再舍入一次就成了第二次。判据是「存进 DECIMAL(20,8) 会不会
    改变这个值」，所以 `Decimal("1.500000000")` 可以，`Decimal("0.000000001")` 不行。
    """
    # float 存不下十进制小数；int 与 str 让「调用方以为自己传的是什么」变得含糊。
    if not isinstance(amount, Decimal):
        raise InvalidAmount("AMOUNT_NOT_DECIMAL")
    if not amount.is_finite():
        raise InvalidAmount("AMOUNT_NOT_FINITE")
    if amount.is_zero():
        raise InvalidAmount("AMOUNT_ZERO")
    # 先判范围再 quantize：超大的值 quantize 会超出 Decimal 上下文精度。
    if not fits_money(amount):
        raise InvalidAmount("AMOUNT_OUT_OF_RANGE")
    if amount.quantize(_QUANTUM) != amount:
        raise InvalidAmount("AMOUNT_TOO_MANY_DECIMAL_PLACES")
    return amount


def coerce_transaction_type(value: object) -> TransactionType:
    try:
        return TransactionType(value)
    except ValueError:
        raise InvalidTransaction("UNKNOWN_TRANSACTION_TYPE") from None


def coerce_reference_type(value: object) -> ReferenceType:
    try:
        return ReferenceType(value)
    except ValueError:
        raise InvalidTransaction("UNKNOWN_REFERENCE_TYPE") from None


def check_transaction_shape(
    transaction_type: TransactionType,
    amount: Decimal,
    reference_type: ReferenceType,
) -> None:
    """Type ↔ sign ↔ source, the same rules as the database CHECKs."""
    if transaction_type in CREDIT_TYPES and amount <= 0:
        raise InvalidTransaction("CREDIT_MUST_BE_POSITIVE")
    if transaction_type in DEBIT_TYPES and amount >= 0:
        raise InvalidTransaction("DEBIT_MUST_BE_NEGATIVE")
    if REFERENCE_TYPE_FOR[transaction_type] is not reference_type:
        raise InvalidTransaction("REFERENCE_TYPE_MISMATCH")


def check_reference_id(reference_id: object) -> None:
    if not isinstance(reference_id, str) or not reference_id.strip():
        raise InvalidTransaction("REFERENCE_ID_REQUIRED")
    if len(reference_id) > _REFERENCE_ID_LENGTH:
        raise InvalidTransaction("REFERENCE_ID_TOO_LONG")


def check_reason_and_actor(
    reference_type: ReferenceType,
    description: str | None,
    created_by: int | None,
    actor_role: str | None = None,
) -> None:
    """spec §8、§60：调账与系统更正必须有原因，调账还必须有操作者。"""
    if description is not None and len(description) > _DESCRIPTION_LENGTH:
        raise InvalidTransaction("DESCRIPTION_TOO_LONG")
    if actor_role is not None and len(actor_role) > _ACTOR_ROLE_LENGTH:
        raise InvalidTransaction("ACTOR_ROLE_TOO_LONG")
    if reference_type in ADJUSTMENT_REFERENCE_TYPES and not (description or "").strip():
        raise InvalidTransaction("REASON_REQUIRED")
    if reference_type is ReferenceType.ADMIN_ADJUSTMENT and created_by is None:
        raise InvalidTransaction("ACTOR_REQUIRED")


def _has_forbidden_key(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN_METADATA_KEYS or _has_forbidden_key(item):
                return True
        return False
    if isinstance(value, list | tuple):
        return any(_has_forbidden_key(item) for item in value)
    return False


def check_metadata(metadata: object) -> None:
    """INV-7 / INV-9: no cost, margin or conversation content, at any depth."""
    if metadata is None:
        return
    if not isinstance(metadata, Mapping):
        raise InvalidTransaction("METADATA_NOT_AN_OBJECT")
    if _has_forbidden_key(metadata):
        raise InvalidTransaction("METADATA_FORBIDDEN_KEY")
    try:
        # 在写入之前就发现存不进 JSON 列的值（Decimal、NaN、任意对象）。
        json.dumps(metadata, allow_nan=False)
    except (TypeError, ValueError):
        raise InvalidTransaction("METADATA_NOT_JSON") from None


def billing_status_for(balance: Decimal) -> BillingStatus:
    """spec §7 第 8–10 条：> 0 为 ACTIVE，≤ 0 为 SUSPENDED（正好为 0 也暂停）。"""
    return BillingStatus.ACTIVE if balance > 0 else BillingStatus.SUSPENDED


def billing_transition(current: BillingStatus, balance: Decimal) -> BillingStatus | None:
    """The status to move to, or None when the balance does not change it."""
    wanted = billing_status_for(balance)
    return None if wanted == current else wanted


def crosses_low_balance(threshold: Decimal | None, before: Decimal, after: Decimal) -> bool:
    """spec §7 第 11 条：只在从阈值之上跌到阈值及以下的那一笔发。"""
    return threshold is not None and before > threshold >= after


def ledger_problems(
    *,
    balance: Decimal,
    version: int,
    billing_status: BillingStatus,
    lines: Sequence[LedgerLine],
) -> list[str]:
    """Compare a wallet with its ledger. An empty list means they agree."""
    ordered = sorted(lines, key=lambda line: line.wallet_sequence)
    return ledger_problems_in_order(
        balance=balance,
        version=version,
        billing_status=billing_status,
        lines=ordered,
    )


def ledger_problems_in_order(
    *,
    balance: Decimal,
    version: int,
    billing_status: BillingStatus,
    lines: Iterable[LedgerLine],
) -> list[str]:
    """`ledger_problems` for lines already in ascending `wallet_sequence`, consumed one by one.

    ⚠️ 不排序、不留行：只累加合计、行数、上一行的 `balance_after`、序号是否恰为 1..n 与
    链、算术两个标志，所以内存与行数无关。问题码与顺序和 `ledger_problems` 完全相同。
    """
    total = Decimal(0)
    count = 0
    last: LedgerLine | None = None
    numbered = True
    # 钱包从空开始，所以第一行的前余额必须是 0。
    previous = Decimal(0)
    chained = arithmetic = True
    for line in lines:
        count += 1
        total += line.amount
        # 第 k 行（从 1 起）的序号必须是 k：与「序号列表 == 1..n」等价。
        numbered = numbered and line.wallet_sequence == count
        chained = chained and line.balance_before == previous
        arithmetic = arithmetic and line.balance_after == line.balance_before + line.amount
        previous = line.balance_after
        last = line
    problems = []
    if version > 0 and last is None:
        # `TRUNCATE` 不经触发器（设计 §10 的残余风险），会表现成这样。
        problems.append(LEDGER_MISSING)
    if balance != total:
        problems.append(BALANCE_NOT_LEDGER_SUM)
    if last is not None and balance != last.balance_after:
        problems.append(BALANCE_NOT_LAST_BALANCE_AFTER)
    if version != (last.wallet_sequence if last is not None else 0):
        problems.append(VERSION_NOT_LAST_SEQUENCE)
    if not numbered:
        problems.append(SEQUENCE_GAP)
    if not chained:
        problems.append(CHAIN_BROKEN)
    if not arithmetic:
        problems.append(ROW_ARITHMETIC_BROKEN)
    if billing_status != billing_status_for(balance):
        problems.append(BILLING_STATUS_MISMATCH)
    return problems


# --- 数据库入口 -----------------------------------------------------------------


def create_wallet(session: Session, *, tenant_id: int, now: dt.datetime) -> Wallet:
    """Insert and flush an empty MYR wallet. A second one for the tenant is refused.

    由之后的客户管理服务在「建客户」的同一个事务里调用。重复创建由
    `uq_wallets_tenant_id` 拒绝（`IntegrityError`）。
    """
    wallet = Wallet(
        tenant_id=tenant_id,
        currency=WALLET_CURRENCY,
        balance=Decimal(0),
        version=0,
        created_at=now,
        updated_at=now,
    )
    session.add(wallet)
    session.flush()
    return wallet


def get_wallet_for_tenant(session: Session, tenant_id: int) -> Wallet | None:
    statement = select(Wallet).where(Wallet.tenant_id == tenant_id)
    return session.execute(statement).scalar_one_or_none()


@dataclass(frozen=True)
class WalletSummary:
    """What the customer wallet card reads (design gate #393 v3 §2「接口一」).

    余额与三个状态出自同一条 SELECT：同一个一致性读快照，不会读到「余额已变、状态未变」的组合
    （INV-13）。低余额阈值也出自这一条（设计闸门 #433 v2 §2「接口三」）。
    """

    currency: str
    balance: Decimal
    billing_mode: BillingMode
    billing_status: BillingStatus
    account_status: AccountStatus
    # `None` = 管理员没设，不提醒。
    low_balance_threshold: Decimal | None


def get_wallet_summary(session: Session, tenant_id: int) -> WalletSummary | None:
    """One `tenants JOIN wallets` SELECT, no lock, no write; `None` when there is no wallet."""
    statement = (
        select(
            Wallet.currency,
            Wallet.balance,
            Tenant.billing_mode,
            Tenant.billing_status,
            Tenant.account_status,
            Tenant.low_balance_threshold,
        )
        .select_from(Tenant)
        .join(Wallet, Wallet.tenant_id == Tenant.id)
        .where(Tenant.id == tenant_id)
    )
    row = session.execute(statement).one_or_none()
    return None if row is None else WalletSummary(**row._mapping)


def post_transaction(
    session: Session,
    *,
    tenant_id: int,
    transaction_type: TransactionType | str,
    amount: Decimal,
    reference_type: ReferenceType | str,
    reference_id: str,
    now: dt.datetime,
    created_by: int | None = None,
    description: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    actor_role: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> PostResult:
    """Append one ledger row and everything that must commit with it. Flushes, never commits.

    同一次 flush 里：账本行（触发器随之推进钱包）；调账与系统更正的审计；计费状态
    跃迁（租户、审计、`tenant.billing_status_changed`）；低余额事件。

    `ip_address` / `user_agent` 由服务层传入，只写进 `WALLET_ADJUSTMENT_POSTED` 审计
    （设计闸门 #111 v1 §2）。计费状态跃迁的审计不带它们：那一条的操作者是系统。

    同一来源 `(reference_type, reference_id)` 已记过时：钱包、类型、金额都一致就
    返回既有行（`replayed=True`，什么都不写），否则 `LedgerConflict`；这两者都在锁租户
    之前，不看账户状态。租户已 `CLOSED` 时抛 `TenantClosed`（先于 `BALANCE_OUT_OF_RANGE`）。
    所有校验错误都在任何写入之前抛出。
    """
    kind = coerce_transaction_type(transaction_type)
    source = coerce_reference_type(reference_type)
    value = validate_amount(amount)
    check_transaction_shape(kind, value, source)
    check_reference_id(reference_id)
    check_reason_and_actor(source, description, created_by, actor_role)
    check_metadata(metadata)

    wallet = _lock_wallet(session, tenant_id)
    if wallet is None:
        raise WalletNotFound("WALLET_NOT_FOUND")

    # 在钱包锁内查重。别的租户用过同一来源也是冲突：`wallet_id` 不同。
    existing = _find_by_reference(session, source, reference_id)
    if existing is not None:
        same_effect = (
            existing.wallet_id == wallet.id
            and existing.transaction_type == kind
            and existing.amount == value
        )
        if not same_effect:
            raise LedgerConflict("REFERENCE_ALREADY_POSTED_WITH_DIFFERENT_PAYLOAD")
        return PostResult(transaction=existing, replayed=True)

    tenant = _lock_tenant(session, tenant_id)
    # 关户之后不入账（AIH-TASK-020 的契约）。在租户行锁内判，与关户事务串行；
    # 重放与冲突已在上面返回或抛出，不看账户状态。此时还没写过任何行。
    if tenant.account_status is AccountStatus.CLOSED:
        raise TenantClosed(TENANT_CLOSED)
    # `balance_before` 与序号取自锁内刚刷新的钱包行。
    before = wallet.balance
    after = before + value
    if not fits_money(after):
        raise InvalidAmount("BALANCE_OUT_OF_RANGE")

    row = WalletTransaction(
        public_id=str(uuid.uuid4()),
        wallet_id=wallet.id,
        tenant_id=tenant_id,
        wallet_sequence=wallet.version + 1,
        transaction_type=kind,
        amount=value,
        balance_before=before,
        balance_after=after,
        reference_type=source,
        reference_id=reference_id,
        description=description,
        metadata_json=dict(metadata) if metadata is not None else None,
        created_by=created_by,
        created_at=now,
    )
    session.add(row)
    if source in ADJUSTMENT_REFERENCE_TYPES:
        audit = _adjustment_audit(
            row, actor_role=actor_role, ip_address=ip_address, user_agent=user_agent
        )
        session.add(audit)
    _apply_billing_status(session, tenant, row)
    # 低余额事件只对预付客户（设计闸门 #433 v2 §2）：与客户侧 `low_balance` 同一规则。
    # `tenant` 是锁内刚刷新的行，`billing_mode` 与阈值都是已提交的最新值。
    if tenant.billing_mode is BillingMode.PREPAID and crosses_low_balance(
        tenant.low_balance_threshold, before, after
    ):
        payload = {
            "balance": _money_text(after),
            "threshold": _money_text(tenant.low_balance_threshold),
            "wallet_transaction": row.public_id,
        }
        session.add(_outbox_event(EVENT_LOW_BALANCE, tenant, payload, now))

    session.flush()
    # ⚠️ 钱包已被 AFTER INSERT 触发器在库里改写，内存里这份必然过期。
    session.expire(wallet)
    return PostResult(transaction=row, replayed=False)


@dataclass(frozen=True)
class LedgerRow:
    """One ledger row as the admin ledger view reads it (design gate #351 v2 §2「查询」).

    只有选出来的这几列：不读 `metadata_json`，也不碰用量事件的成本与毛利（INV-7）。
    `usage_event_public_id` 经 `usage_events.wallet_transaction_id`（唯一）反查，查不到是
    `None`；`created_by_email` 是操作者的邮箱，系统写入的行是 `None`。
    """

    public_id: str
    wallet_sequence: int
    transaction_type: str
    amount: Decimal
    balance_before: Decimal
    balance_after: Decimal
    reference_type: str
    reference_id: str
    usage_event_public_id: str | None
    description: str | None
    created_by_email: str | None
    created_at: dt.datetime


def list_transactions_for_tenant(
    session: Session,
    tenant_id: int,
    *,
    limit: int,
    before_sequence: int | None = None,
    reference_type: ReferenceType | None = None,
) -> list[LedgerRow]:
    """Newest first. Keyset paging: pass the last sequence seen as `before_sequence`.

    一条 SELECT，不加锁、不写。两个 LEFT JOIN 都按唯一键各查一行，所以行数不会变多。
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    statement = (
        select(
            WalletTransaction.public_id,
            WalletTransaction.wallet_sequence,
            WalletTransaction.transaction_type,
            WalletTransaction.amount,
            WalletTransaction.balance_before,
            WalletTransaction.balance_after,
            WalletTransaction.reference_type,
            WalletTransaction.reference_id,
            UsageEvent.public_id.label("usage_event_public_id"),
            WalletTransaction.description,
            User.email.label("created_by_email"),
            WalletTransaction.created_at,
        )
        .select_from(WalletTransaction)
        .outerjoin(UsageEvent, UsageEvent.wallet_transaction_id == WalletTransaction.id)
        .outerjoin(User, User.id == WalletTransaction.created_by)
        .where(WalletTransaction.tenant_id == tenant_id)
    )
    if reference_type is not None:
        statement = statement.where(WalletTransaction.reference_type == reference_type)
    if before_sequence is not None:
        statement = statement.where(WalletTransaction.wallet_sequence < before_sequence)
    newest_first = WalletTransaction.wallet_sequence.desc()
    statement = statement.order_by(newest_first).limit(min(limit, MAX_PAGE_SIZE))
    return [LedgerRow(**row._mapping) for row in session.execute(statement)]


class CustomerLedgerExportRow(NamedTuple):
    """Exactly the eight columns the customer ledger export selects (design gate #435 v10 §2).

    不读 `description`、`metadata_json`、`balance_before`，不 JOIN 用户表（不读操作者邮箱）：
    INV-7。`reference_type` 与 `reference_id` 只用来判 `event_id`，不出客户白名单。
    """

    public_id: str
    wallet_sequence: int
    transaction_type: str
    amount: Decimal
    balance_after: Decimal
    reference_type: str
    reference_id: str
    created_at: dt.datetime


def customer_ledger_export_statement(
    tenant_id: int,
    *,
    created_from: dt.datetime,
    created_to: dt.datetime,
    limit: int,
    timeout_ms: int = CUSTOMER_USAGE_QUERY_TIMEOUT_MS,
) -> Select[Any]:
    """The one SELECT of a customer ledger export; the hint is rendered on MySQL only.

    租户与 `created_at` 区间两个条件恒在（INV-8）；按序号倒序（账本的真实顺序），不按
    `created_at`：它是写入时取的时间，不保证与序号同序。不加锁。
    """
    return (
        select(
            WalletTransaction.public_id,
            WalletTransaction.wallet_sequence,
            WalletTransaction.transaction_type,
            WalletTransaction.amount,
            WalletTransaction.balance_after,
            WalletTransaction.reference_type,
            WalletTransaction.reference_id,
            WalletTransaction.created_at,
        )
        .where(
            WalletTransaction.tenant_id == tenant_id,
            WalletTransaction.created_at >= created_from,
            WalletTransaction.created_at < created_to,
        )
        .order_by(WalletTransaction.wallet_sequence.desc())
        .limit(limit)
        # 优化器提示紧跟 SELECT 关键字；SQLite（只在测试里用）不渲染。
        .prefix_with(f"/*+ MAX_EXECUTION_TIME({int(timeout_ms)}) */", dialect="mysql")
    )


def list_transactions_for_customer_export(
    session: Session,
    tenant_id: int,
    *,
    created_from: dt.datetime,
    created_to: dt.datetime,
    limit: int,
    timeout_ms: int = CUSTOMER_USAGE_QUERY_TIMEOUT_MS,
) -> list[CustomerLedgerExportRow]:
    """Up to `limit` ledger rows booked in `[created_from, created_to)`, newest sequence first.

    一条 SELECT，不加锁、不写。`timeout_ms` 只给测试用。MySQL 超时（3024）抛
    `QueryTooBroad`（与客户用量查询同一个异常、同一个转换）；其他数据库错误原样抛出。
    """
    statement = customer_ledger_export_statement(
        tenant_id,
        created_from=created_from,
        created_to=created_to,
        limit=limit,
        timeout_ms=timeout_ms,
    )
    return [CustomerLedgerExportRow(*row) for row in run_bounded(session, statement)]


class WalletCheck(NamedTuple):
    """What `check_wallet_snapshot` saw (design gate #474 v13 §2「钱包判定」).

    ⚠️ 字段名与顺序是 AIH-TASK-131 的契约：核对运行按这几个名字取值写进 findings。
    """

    problem_codes: list[str]
    # 快照里的钱包行；钱包不存在时两者都是 `None`。
    balance: Decimal | None
    version: int | None
    # 实际读到的账本行数。
    ledger_rows: int


def _ledger_chunk_statement(
    wallet_id: int,
    tenant_id: int,
    *,
    after_sequence: int | None,
    chunk_rows: int,
) -> Select[Any]:
    """One keyset chunk of a wallet's ledger, the four `LedgerLine` columns in sequence order.

    `after_sequence` 为 `None`（第一块）时不设序号下界，任何序号的行都不会被跳过。优化器
    提示紧跟 SELECT 关键字，只在 MySQL 上渲染；SQLite（只在测试里用）不渲染。不加锁。
    """
    # 列的顺序即 LedgerLine 的字段顺序。
    statement = select(
        WalletTransaction.wallet_sequence,
        WalletTransaction.amount,
        WalletTransaction.balance_before,
        WalletTransaction.balance_after,
    ).where(
        WalletTransaction.wallet_id == wallet_id,
        WalletTransaction.tenant_id == tenant_id,
    )
    if after_sequence is not None:
        statement = statement.where(WalletTransaction.wallet_sequence > after_sequence)
    return (
        statement.order_by(WalletTransaction.wallet_sequence)
        .limit(chunk_rows)
        .prefix_with(f"/*+ MAX_EXECUTION_TIME({LEDGER_CHUNK_TIMEOUT_MS}) */", dialect="mysql")
    )


def check_wallet_snapshot(
    session: Session,
    tenant_id: int,
    *,
    chunk_rows: int = 5000,
    on_chunk: Callable[[], None] | None = None,
) -> WalletCheck:
    """Judge one wallet against its ledger, read in keyset chunks inside the caller's transaction.

    ⚠️ 只用普通读：不加锁、不提交、不开新事务。在 REPEATABLE READ 下调用方事务里的几次读
    看到同一个快照，并发记账既不被阻塞、也不会被误判为不一致（设计 §2「要点」）。
    每块一条 SELECT（不用 `yield_per`），读完一块、逐行喂给判定之后调用一次 `on_chunk`
    （给了的话）；读到空块才停。MySQL 上单块超时的数据库错误原样抛给调用方。
    """
    if chunk_rows < 1:
        raise ValueError("chunk_rows must be at least 1")
    # 只选列，不经身份映射：读到的一定是库里（快照里）的值。
    wallet_query = select(Wallet.id, Wallet.balance, Wallet.version).where(
        Wallet.tenant_id == tenant_id
    )
    wallet = session.execute(wallet_query).one_or_none()
    if wallet is None:
        return WalletCheck([WALLET_MISSING], None, None, 0)
    tenant_query = select(Tenant.billing_status).where(Tenant.id == tenant_id)
    billing_status = session.execute(tenant_query).scalar_one()
    wallet_id = wallet.id
    read = 0

    def stream() -> Iterator[LedgerLine]:
        nonlocal read
        after: int | None = None
        while True:
            statement = _ledger_chunk_statement(
                wallet_id, tenant_id, after_sequence=after, chunk_rows=chunk_rows
            )
            chunk = session.execute(statement).all()
            if not chunk:
                return
            for row in chunk:
                read += 1
                yield LedgerLine(*row)
            # 生成器在判定取下一行时才走到这里：这一块已全部喂完。
            if on_chunk is not None:
                on_chunk()
            after = chunk[-1].wallet_sequence

    problems = ledger_problems_in_order(
        balance=wallet.balance,
        version=wallet.version,
        billing_status=billing_status,
        lines=stream(),
    )
    return WalletCheck(problems, wallet.balance, wallet.version, read)


def lock_wallet(session: Session, tenant_id: int) -> Wallet | None:
    """`SELECT … FOR UPDATE` the tenant's wallet, refreshed; `None` when it has none.

    给要在记账之前就持有钱包锁的调用方（用量扣额度，设计闸门 #952 v9 §2.3）；之后在同一事务里调用
    `post_transaction` 再锁一次是同一把锁，不改变次序。
    """
    return _lock_wallet(session, tenant_id)


def lock_tenant(session: Session, tenant_id: int) -> Tenant:
    """`SELECT … FOR UPDATE` the tenant row, refreshed. ⚠️ Only after `lock_wallet` (钱包 → 租户)."""
    return _lock_tenant(session, tenant_id)


def verify_wallet(session: Session, tenant_id: int) -> list[str]:
    """Problem codes for this tenant's wallet; an empty list means it is consistent.

    只报告，不修复：不一致按数据事故处理（设计闸门 #474 v13 §1）。
    """
    return check_wallet_snapshot(session, tenant_id).problem_codes


# --- 内部 -------------------------------------------------------------------------


def _lock_wallet(session: Session, tenant_id: int) -> Wallet | None:
    # ⚠️ `populate_existing=True` 不能少：没有它，会话里已有的 Wallet 对象会被原样
    # 返回 —— 锁拿到了，读到的却是旧值（app/services/password_reset.py 踩过）。
    statement = (
        select(Wallet)
        .where(Wallet.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one_or_none()


def _lock_tenant(session: Session, tenant_id: int) -> Tenant:
    # 钱包锁之后才取：加锁顺序固定为钱包 → 租户。同上，必须刷新会话里的旧对象，
    # 否则跃迁判定与 `status_version` 都会基于旧值。
    statement = (
        select(Tenant)
        .where(Tenant.id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return session.execute(statement).scalar_one()


def _find_by_reference(
    session: Session,
    reference_type: ReferenceType,
    reference_id: str,
) -> WalletTransaction | None:
    # ⚠️ 刻意不加锁：对不存在的键加锁读会取间隙锁，不同租户相邻的来源 ID 会
    # 互相阻塞甚至死锁。同一钱包已由钱包锁串行；漏网的并发插入由唯一约束兜底
    # （IntegrityError，调用方重试即走重放或冲突分支）。
    statement = select(WalletTransaction).where(
        WalletTransaction.reference_type == reference_type,
        WalletTransaction.reference_id == reference_id,
    )
    return session.execute(statement).scalar_one_or_none()


def _apply_billing_status(session: Session, tenant: Tenant, row: WalletTransaction) -> None:
    """Move the tenant's billing status if the new balance requires it (design §2 table)."""
    wanted = billing_transition(tenant.billing_status, row.balance_after)
    if wanted is None:
        # 在 SUSPENDED 下继续扣费不产生新的跃迁、审计或事件（spec §7 第 11 条）。
        return
    before_state = {
        "billing_status": tenant.billing_status.value,
        "status_version": tenant.status_version,
    }
    if wanted is BillingStatus.ACTIVE:
        reason = REASON_BALANCE_POSITIVE
    else:
        reason = REASON_BALANCE_NON_POSITIVE

    def make_event(locked: Tenant) -> DomainOutbox:
        # bump 在版本 +1 之后才调用：payload 里一定是新版本。按名字取 `_outbox_event`，
        # 测试对它的替换照常生效。
        effective, _reason = compose_effective_status(
            locked.account_status,
            locked.billing_status,
            locked.billing_mode,
            IntegrationStatus.ENABLED,
            # 租户级事件不读订阅（设计闸门 #952 v9 §2.4）：`effective_status` 的含义是「没有额度的
            # 项目的有效状态」。对外推送的状态由 status_delivery.py 逐项目重算。
            allowance_available=False,
        )
        payload = {
            "billing_status": wanted.value,
            "billing_mode": locked.billing_mode.value,
            "effective_status": effective.value,
            "status_version": locked.status_version,
            "reason": reason,
            "balance": _money_text(row.balance_after),
            "wallet_transaction": row.public_id,
        }
        return _outbox_event(EVENT_BILLING_STATUS_CHANGED, locked, payload, row.created_at)

    # 锁内刚读到的值 + 1（调用方已按钱包 → 租户加锁）。
    tenant.billing_status = wanted
    bump_status_version(session, tenant, row.created_at, make_event=make_event)
    after_state = {
        "billing_status": wanted.value,
        "status_version": tenant.status_version,
        "balance": _money_text(row.balance_after),
        "wallet_transaction": row.public_id,
    }
    session.add(
        AuditLog(
            actor_user_id=None,
            actor_role=SYSTEM_ACTOR_ROLE,
            action=AuditAction.TENANT_BILLING_STATUS_CHANGED,
            entity_type=AGGREGATE_TENANT,
            entity_id=tenant.public_id,
            before_state=_json(before_state),
            after_state=_json(after_state),
            reason=reason,
            created_at=row.created_at,
        )
    )


def _adjustment_audit(
    row: WalletTransaction,
    *,
    actor_role: str | None,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> AuditLog:
    # spec §60：操作者、前后余额、原因、账本行。⚠️ 不写 metadata_json。
    return AuditLog(
        actor_user_id=row.created_by,
        actor_role=actor_role,
        action=AuditAction.WALLET_ADJUSTMENT_POSTED,
        entity_type=ENTITY_WALLET_TRANSACTION,
        entity_id=row.public_id,
        before_state=_json({"balance": _money_text(row.balance_before)}),
        after_state=_json({"balance": _money_text(row.balance_after)}),
        ip_address=ip_address,
        # 截到列宽：User-Agent 是客户端可控的，不截会让一次插入直接报错。
        user_agent=user_agent[:_USER_AGENT_LENGTH] if user_agent else None,
        reason=row.description,
        created_at=row.created_at,
    )


def _outbox_event(
    event_type: str,
    tenant: Tenant,
    payload: dict[str, object],
    now: dt.datetime,
) -> DomainOutbox:
    # ⚠️ payload 里没有联系人等个人数据，也没有成本或毛利（设计 §2）。
    # 以 PENDING 持久保存：app/tasks/outbox.py 的 recover 只重投有处理器的类型，
    # 这两类在接上投递之前不会被重试成死信（INV-14）。
    return DomainOutbox(
        event_type=event_type,
        aggregate_type=AGGREGATE_TENANT,
        aggregate_id=tenant.public_id,
        payload_json=_json(payload),
        status=OutboxStatus.PENDING,
        attempt_count=0,
        next_retry_at=now,
        created_at=now,
    )


def _money_text(value: Decimal | None) -> str | None:
    # 定点格式：`str(Decimal("0E-8"))` 是 "0E-8"，读的人与下游都不该收到这种写法。
    return None if value is None else format(value, "f")


def _json(value: Mapping[str, object]) -> str:
    return json.dumps(value, sort_keys=True)
