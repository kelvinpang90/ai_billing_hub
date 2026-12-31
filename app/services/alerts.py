"""Alert dimensions behind `GET /internal/alerts` (design gate #183 v3 §2, AIH-TASK-042).

设计 §2「内部告警接口」「两个告警维度」。每个维度一行：
`<维度> <OK|P1|P2> <一句摘要>`。`deploy/monitor.sh` 每 5 分钟读一次，
按维度各推一个 Healthchecks 检查。

**维度注册表**是下面的 `DIMENSIONS`：一个有序列表，每个维度一个只读查询函数。
T-E（幂等冲突）、T-H（定价错误、汇率错误、未知模型、失败、处理积压、负余额、
outbox 积压，设计闸门 #181 v2 §2「告警维度」，AIH-TASK-032）往里加，不改接口形状。
`wallet_negative_balance` 另并入钱包核对的结果（设计闸门 #474 v13 §2「告警」，AIH-TASK-133）
与支付的判据（设计闸门 #580 v3 §2「告警」，AIH-TASK-175；
设计闸门 #585 v3 §2「告警」，AIH-TASK-181）；其后再接订阅的判据与核对（设计闸门 #952 v9 §5
「告警」，AIH-TASK-318），同样不加维度与 Healthchecks 检查。
`usage_processing_backlog` 在积压、PROCESSING、过期租约三部分之后另接两段（设计闸门 #565 v6
§2「告警」，AIH-TASK-158）：到期后 6 至 30 小时内仍缺失的对账单 P2，最近 24 小时晚到用量的
条数或金额占比达到 1% P2；Healthchecks 已 20/20，按 Kelvin 2026-11-04 的决定不加维度。
其后再接第六段（设计闸门 #755 v1 §2「告警」，AIH-TASK-250）：上一个 UTC 月结束后第 9 至 12 天
内，有范围内已处理事件的供应商仍没有当前对账记录 P2；同样不加维度。
2026-11-21（Kelvin 定，给别的项目腾 3 个 Healthchecks 位置）五个维度并成两行：
`fx_fetch` 并进 `fx_stale`，`usage_fx_rate_error`、`usage_model_unknown` 并进
`usage_pricing_error`，见「合并维度」。长提示规则的持续检查 `long_prompt_rules`（设计闸门 #911
v7 §2.4，AIH-TASK-282）是 `usage_pricing_error` 那一行的第四个成员，同样不加检查。
`fx_unpublished`（设计闸门 #908 v1）同样只是 `fx_stale` 那一行的成员，不加检查。

⚠️ **维度查询全是普通读，不拿 `fx_rate_locks`**（设计 v3）：告警只是提示，
不参与计费，不应让发布等它。整次请求一个只读事务，从不提交。

⚠️ **摘要只有计数、日期与币种**（设计 §2、§6、INV-7）：
不含租户、金额（汇率本身也不写）或任何个人数据。`usage_processing_backlog` 的第六段
另含供应商代码（设计闸门 #755 v1 §2「告警」），仍没有金额与租户。

多币种汇总进一行（设计 v3）：级别取各配置币种里最严重的；
有不 OK 的币种时只列它们各一小段，都 OK 时列各币种最近的日期；
币种按 `BILLING_FX_CURRENCIES` 的顺序。
"""

from __future__ import annotations

import datetime as dt
import enum
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Final

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, not_, or_, select
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.ai_api.outbox import AiUsageOutbox, AiUsageOutboxStatus
from app.core.config import get_settings, read_stripe_credentials
from app.core.fx_source import kuala_lumpur_date
from app.models.auth import DomainOutbox, OutboxStatus
from app.models.fx_rates import (
    PERIOD_STATUSES,
    QUOTE_CURRENCY,
    FxFetchAttempt,
    FxFetchOutcome,
    FxRateSourceType,
    FxRateStatus,
    FxRateVersion,
)
from app.models.integration import ProjectStatusDelivery, ProjectWebhookSecret, WebhookSecretStatus
from app.models.payments import (
    Payment,
    PaymentEventProcessingStatus,
    PaymentGatewayEvent,
    PaymentResolution,
    PaymentStatus,
)
from app.models.receipts import PaymentReceipt
from app.models.statements import MonthlyStatement
from app.models.subscriptions import ProjectSubscription, SubscriptionPeriod, SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingMode, IntegrationStatus, Project, Tenant
from app.models.usage import UsageEvent, UsageEventStatus
from app.models.wallet import ReferenceType, TransactionType, Wallet, WalletTransaction
from app.models.wallet_reconciliation import ReconciliationRunStatus, WalletReconciliationRun
from app.payments.stripe_gateway import CHARGE_EVENT_TYPES, CHARGE_REFUNDED
from app.repositories import provider_cost_reconciliations as reconciliations
from app.repositories.usage_events import count_conflicts_since

# ⚠️ 整个模块 import、用时取属性：`FIRST_RECONCILIATION_MONTH` 不拷进本模块的命名空间，
# 测试 monkeypatch 那个模块上的常量才生效。
from app.services import long_prompt_rules as long_prompt_checks
from app.services import provider_cost_reconciliation as provider_costs
from app.services.auth import utc_now
from app.services.fx_rates import quote_date_of
from app.services.statements import (
    StatementPeriod,
    due_periods,
    is_eligible,
    period_containing,
    previous_period,
)
from app.services.status_delivery import ENCRYPTION_NOT_CONFIGURED, SECRET_DECRYPT_FAILED
from app.services.subscription_rules import PAST_DUE_LIMIT
from app.services.usage_billing import AMOUNT_OUT_OF_RANGE, LEDGER_CONFLICT
from app.tasks import outbox as outbox_tasks

type Clock = Callable[[], dt.datetime]

# `fx_fetch`：72 小时内没有任何成功、且至少一条 FAILED = 连续 3 天拉取失败。
FX_FETCH_WINDOW: Final = dt.timedelta(hours=72)
# `fx_stale`：报价日距今（吉隆坡日期相减）**超过** 5 个日历日。
# Kelvin 2026-09-29 选定（设计 §10 第 2 条）。
FX_STALE_DAYS: Final = 5
# `fx_unpublished`：比现行版本新的草稿留了这么久还没发布。盖住写草稿与自动发布两个事务之间的
# 正常间隔（设计闸门 #908 v1 §2「告警」）。
FX_UNPUBLISHED_GRACE: Final = dt.timedelta(minutes=10)
# `usage_event_conflicts`：最近 24 小时里有任何一条幂等冲突即 P2
# （设计闸门 #176 v8 §2「告警」；spec §23 要求的数据完整性告警）。
CONFLICT_WINDOW: Final = dt.timedelta(hours=24)

# 用量计费的维度（设计闸门 #181 v2 §2「告警维度」）。
# `usage_failed`：FAILED_RETRYABLE 已重试这么多次即告警。
RETRYING_ALERT_ATTEMPTS: Final = 3
# 这两个错误码的 FAILED_FINAL 是缺陷或数据异常，P1；其余 P2。
FAILED_P1_CODES: Final = (LEDGER_CONFLICT, AMOUNT_OUT_OF_RANGE)
# `usage_processing_backlog`：最早的可处理事件等待超过 5 分钟（§119 p99）P2，超过 30 分钟 P1；
# 租约已过期仍未回收的 PROCESSING（回收任务停了）P2，过期超过 10 分钟 P1。
BACKLOG_P2_WAIT: Final = dt.timedelta(minutes=5)
BACKLOG_P1_WAIT: Final = dt.timedelta(minutes=30)
STALE_LEASE_P1_AGE: Final = dt.timedelta(minutes=10)
# `usage_processing_backlog` 的缺失对账单部分（设计闸门 #565 v6 §2「告警」，AIH-TASK-158）：
# 只在 `cutoff(M) + 6 小时 <= now < cutoff(M) + 30 小时` 里报，只报 24 小时
# （Kelvin 2026-11-04 定）。
# monitor.sh 每个维度一个 Healthchecks 检查，只在状态切换时通知一次：数据缺陷导致的永久停出
# 若一直报，这个维度的检查会一直 down，遮住之后同一维度的积压与过期租约（P1）。
STATEMENT_MISSING_GRACE: Final = dt.timedelta(hours=6)
STATEMENT_MISSING_WINDOW: Final = dt.timedelta(hours=24)
# 晚到用量部分：最近 24 小时入账的用量里晚到的条数或金额占比达到 1% 即 P2。
LATE_USAGE_WINDOW: Final = dt.timedelta(hours=24)
LATE_USAGE_SHARE_P2: Final = Decimal("0.01")
_HUNDREDTH: Final = Decimal("0.01")
# 供应商成本部分（设计闸门 #755 v1 §2「告警」，AIH-TASK-250）：只在
# `period_end(m) + 9 天 <= now < period_end(m) + 12 天` 里报，只报 72 小时：
# 持续红会遮住同一检查后来的故障（同上，`docs/TODO.md:113`）。
PROVIDER_COST_UNRECONCILED_GRACE: Final = dt.timedelta(days=9)
PROVIDER_COST_UNRECONCILED_WINDOW: Final = dt.timedelta(days=3)
# `outbox_backlog`：有处理器的事件类型超过 10 分钟仍 PENDING（§120）。
OUTBOX_BACKLOG_AGE: Final = dt.timedelta(minutes=10)
# `outbox_backlog` 的死信部分（AIH-TASK-149）：有处理器的行在这段时间内结算为 FAILED 即 P2。
OUTBOX_DEAD_LETTER_WINDOW: Final = dt.timedelta(days=7)
# `wallet_negative_balance` 的核对部分（设计闸门 #474 v13 §2「告警」）：最近一次完成早于
# `now - 30 小时` 即 `stale`；`run_date` 晚于今天或 `finished_at` 晚于 `now + 10 分钟` 是时钟异常。
RECONCILIATION_STALE_AFTER: Final = dt.timedelta(hours=30)
RECONCILIATION_CLOCK_TOLERANCE: Final = dt.timedelta(minutes=10)
# `wallet_negative_balance` 的支付部分（设计闸门 #580 v3 §2「告警」，AIH-TASK-175）：
# 窗口一律是 `now − 24 小时 < 时刻 ≤ now`；最老未处理事件的年龄**超过** 900 秒 P2。
PAYMENT_ALERT_WINDOW: Final = dt.timedelta(hours=24)
PAYMENT_OPEN_EVENT_P2_SECONDS: Final = 900
# 设计闸门 #585 v3 §2「告警」（AIH-TASK-181）：`expires_at` 过了 1 小时仍 `PENDING` P2。
PAYMENT_STALE_PENDING_AFTER: Final = dt.timedelta(seconds=3600)
# 设计闸门 #589 v2 §2「告警」（AIH-TASK-201）：`PAID` 在 `paid_at` 之后 1 小时（12 轮补发扫描）
# 仍没有收据 P2。
RECEIPT_MISSING_AFTER: Final = dt.timedelta(seconds=3600)
# `wallet_negative_balance` 的订阅部分（设计闸门 #952 v9 §5「告警」，AIH-TASK-318）：
# 超过 `next_charge_at` 2 小时没续；超过 `current_ends_at`、最近一期用完或结束 10 分钟扫描没动；
# 最近 24 小时转欠费或欠费满 30 天结束。「超过」都是严格大于。
SUBSCRIPTION_RENEWAL_OVERDUE_AFTER: Final = dt.timedelta(hours=2)
SUBSCRIPTION_SCAN_STALE_AFTER: Final = dt.timedelta(minutes=10)
SUBSCRIPTION_STATUS_WINDOW: Final = dt.timedelta(hours=24)
# 核对只看结束时间在最近 35 天内或尚未结束的账期（`ends_at > now − 35 天`）。
SUBSCRIPTION_RECONCILE_WINDOW: Final = dt.timedelta(days=35)
_OPEN_EVENT_STATUSES: Final = (
    PaymentEventProcessingStatus.RECEIVED,
    PaymentEventProcessingStatus.RETRY,
    PaymentEventProcessingStatus.PROCESSING,
)
_FAILED_EVENT_STATUSES: Final = (
    PaymentEventProcessingStatus.UNMATCHED,
    PaymentEventProcessingStatus.REJECTED,
)
# 每行摘要最多列几个细分码（设计 §2）。
MAX_CODES: Final = 3
# `ai_usage_outbox`：PENDING / SENDING 超过此秒数 P2；人工处置项一律 P1。
AI_PENDING_ALERT_SECONDS: Final = 900

# 状态 webhook 的维度（设计闸门 #241 v6 §2「健康告警维度」，AIH-TASK-052）。
# `failing`：落后且连续失败这么多次。按默认退避，第 6 次失败在第一次失败后约 15 分钟。
STATUS_WEBHOOK_FAILING_ATTEMPTS: Final = 6
# `signing error`：加密配置坏了（密钥解不开、主密钥未配置），P1。
STATUS_WEBHOOK_SIGNING_ERRORS: Final = (SECRET_DECRYPT_FAILED, ENCRYPTION_NOT_CONFIGURED)

# 三种都是成功：BNM 答「无记录」不是失败（设计 §2 `fx_fetch_attempts`）。
_SUCCESSFUL_OUTCOMES: Final = (
    FxFetchOutcome.NEW_DRAFT,
    FxFetchOutcome.NO_NEW_QUOTE,
    FxFetchOutcome.NO_QUOTE_FOR_DATE,
)


class AlertLevel(enum.StrEnum):
    """Severity of one dimension. P1 is more severe than P2; the order is `_SEVERITY`, not the
    declaration order of the members."""

    OK = "OK"
    P1 = "P1"
    P2 = "P2"


# 递增严重度：OK < P2 < P1（docs/deployment.md：磁盘 90% 报 P1、80% 报 P2）。
_SEVERITY: Final = {AlertLevel.OK: 0, AlertLevel.P2: 1, AlertLevel.P1: 2}


@dataclass(frozen=True)
class AlertContext:
    """What a dimension reads besides the database: the clock and the configured currencies."""

    # 不带时区的 UTC。
    now: dt.datetime
    currencies: tuple[str, ...]
    ai_pending_alert_seconds: int = AI_PENDING_ALERT_SECONDS


@dataclass(frozen=True)
class AlertResult:
    level: AlertLevel
    summary: str


@dataclass(frozen=True)
class Dimension:
    """One line of the alerts endpoint: a name and a read-only query."""

    name: str
    check: Callable[[Session, AlertContext], AlertResult]


@dataclass(frozen=True)
class _CurrencyResult:
    level: AlertLevel
    text: str


def _combine(results: Sequence[_CurrencyResult]) -> AlertResult:
    """The worst level; the pieces that are not OK if any, otherwise every piece."""
    if not results:
        return AlertResult(AlertLevel.OK, "no currencies configured")
    level = max((result.level for result in results), key=_SEVERITY.__getitem__)
    shown = results
    if level is not AlertLevel.OK:
        shown = [result for result in results if result.level is not AlertLevel.OK]
    return AlertResult(level, "; ".join(result.text for result in shown))


def _days(count: int) -> str:
    return f"{count} calendar day" if count == 1 else f"{count} calendar days"


# --- fx_fetch ---------------------------------------------------------------------


def _fx_fetch_currency(session: Session, currency: str, since: dt.datetime) -> _CurrencyResult:
    recent = (FxFetchAttempt.base_currency == currency, FxFetchAttempt.attempted_at >= since)
    successes = (
        select(func.max(FxFetchAttempt.attempted_at))
        .select_from(FxFetchAttempt)
        .where(*recent, FxFetchAttempt.outcome.in_(_SUCCESSFUL_OUTCOMES))
    )
    last_success = session.execute(successes).scalar_one()
    if last_success is not None:
        day = kuala_lumpur_date(last_success).isoformat()
        return _CurrencyResult(AlertLevel.OK, f"{currency} last success {day}")
    failed = (
        select(func.count())
        .select_from(FxFetchAttempt)
        .where(*recent, FxFetchAttempt.outcome == FxFetchOutcome.FAILED)
    )
    failures = session.execute(failed).scalar_one()
    if failures:
        text = f"{currency} no successful fetch in 72 hours ({failures} failed)"
        return _CurrencyResult(AlertLevel.P2, text)
    # 72 小时内一条记录都没有：从未运行或 Beat 停了，由 `fx_stale` 负责（设计 §2）。
    return _CurrencyResult(AlertLevel.OK, f"{currency} no fetch in 72 hours")


def fx_fetch(session: Session, context: AlertContext) -> AlertResult:
    """P2 when a configured currency has failed fetches and no success in the last 72 hours."""
    since = context.now - FX_FETCH_WINDOW
    results = [_fx_fetch_currency(session, code, since) for code in context.currencies]
    return _combine(results)


# --- fx_stale ---------------------------------------------------------------------


def _in_effect(session: Session, currency: str, moment: dt.datetime) -> FxRateVersion | None:
    """The version covering `moment`: the condition of `resolve_fx_rate`, without a lock."""
    statement = select(FxRateVersion).where(
        FxRateVersion.base_currency == currency,
        FxRateVersion.quote_currency == QUOTE_CURRENCY,
        FxRateVersion.status.in_(PERIOD_STATUSES),
        or_(FxRateVersion.effective_from.is_(None), FxRateVersion.effective_from <= moment),
        or_(FxRateVersion.effective_to.is_(None), FxRateVersion.effective_to > moment),
    )
    return session.execute(statement).scalar_one_or_none()


def _fx_stale_currency(session: Session, currency: str, now: dt.datetime) -> _CurrencyResult:
    version = _in_effect(session, currency, now)
    if version is None:
        # 包括「只有未来的预约」：此刻取不到汇率。
        return _CurrencyResult(AlertLevel.P2, f"{currency} no rate in effect")
    quoted = quote_date_of(version)
    age = (kuala_lumpur_date(now) - quoted).days
    level = AlertLevel.P2 if age > FX_STALE_DAYS else AlertLevel.OK
    return _CurrencyResult(level, f"{currency} quoted {quoted.isoformat()} ({_days(age)})")


def fx_stale(session: Session, context: AlertContext) -> AlertResult:
    """P2 when the rate in effect was quoted over 5 calendar days ago, or there is none."""
    results = [_fx_stale_currency(session, code, context.now) for code in context.currencies]
    return _combine(results)


# --- fx_unpublished（设计闸门 #908 v1 §2「告警」） ------------------------------------------


def _fx_unpublished_currency(session: Session, currency: str, now: dt.datetime) -> _CurrencyResult:
    version = _in_effect(session, currency, now)
    if version is None:
        # 没有生效的版本由 `fx_stale` 报。
        return _CurrencyResult(AlertLevel.OK, f"{currency} no rate in effect")
    statement = select(func.max(FxRateVersion.source_quote_date)).where(
        FxRateVersion.base_currency == currency,
        FxRateVersion.quote_currency == QUOTE_CURRENCY,
        FxRateVersion.source == FxRateSourceType.BNM,
        FxRateVersion.status == FxRateStatus.DRAFT,
        FxRateVersion.source_quote_date > quote_date_of(version),
        FxRateVersion.created_at <= now - FX_UNPUBLISHED_GRACE,
    )
    waiting = session.execute(statement).scalar_one()
    if waiting is None:
        return _CurrencyResult(AlertLevel.OK, f"{currency} none waiting")
    return _CurrencyResult(AlertLevel.P2, f"{currency} quote {waiting.isoformat()} not published")


def fx_unpublished(session: Session, context: AlertContext) -> AlertResult:
    """P2 when a quote newer than the rate in effect is still a draft: it needs a person."""
    results = [_fx_unpublished_currency(session, code, context.now) for code in context.currencies]
    return _combine(results)


# --- usage_event_conflicts ----------------------------------------------------------


def usage_event_conflicts(session: Session, context: AlertContext) -> AlertResult:
    """P2 when an idempotency conflict was recorded in the last 24 hours (the count and the
    earliest one). 冲突表只增，同一冲突请求重发不加行，所以计数就是不同冲突的条数。"""
    count, earliest = count_conflicts_since(session, context.now - CONFLICT_WINDOW)
    if count == 0 or earliest is None:
        return AlertResult(AlertLevel.OK, "no conflicts in 24 hours")
    noun = "conflict" if count == 1 else "conflicts"
    since = earliest.strftime("%Y-%m-%dT%H:%M:%SZ")
    return AlertResult(AlertLevel.P2, f"{count} {noun} in 24 hours, earliest {since}")


# --- 用量计费（AIH-TASK-032）：摘要只有计数、最早时刻与至多 3 个细分码 --------------------


def _stamp(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _events(count: int) -> str:
    return "1 event" if count == 1 else f"{count} events"


def _codes(session: Session, *conditions: object) -> list[str]:
    """At most `MAX_CODES` distinct error codes of the matching events, in alphabetical order."""
    statement = (
        select(UsageEvent.error_code)
        .where(*conditions, UsageEvent.error_code.is_not(None))
        .distinct()
        .order_by(UsageEvent.error_code)
        .limit(MAX_CODES)
    )
    return [str(code) for code in session.execute(statement).scalars().all()]


def _with_codes(summary: str, codes: Sequence[str]) -> str:
    return f"{summary}, codes {', '.join(codes)}" if codes else summary


def _error_state(session: Session, status: UsageEventStatus) -> AlertResult:
    """P2 when any event is in `status`: the count, the earliest `received_at`, the codes."""
    in_state = UsageEvent.status == status
    statement = select(func.count(), func.min(UsageEvent.received_at)).where(in_state)
    count, earliest = session.execute(statement).one()
    if not count or earliest is None:
        return AlertResult(AlertLevel.OK, f"no {status.value} events")
    summary = f"{_events(int(count))} {status.value}, earliest received {_stamp(earliest)}"
    return AlertResult(AlertLevel.P2, _with_codes(summary, _codes(session, in_state)))


def usage_pricing_error(session: Session, context: AlertContext) -> AlertResult:
    """P2 when any event is in PRICING_ERROR (no price, no rule, or one lacks a component)."""
    return _error_state(session, UsageEventStatus.PRICING_ERROR)


def usage_fx_rate_error(session: Session, context: AlertContext) -> AlertResult:
    """P2 when any event is in FX_RATE_ERROR (a non-MYR price without a rate in effect)."""
    return _error_state(session, UsageEventStatus.FX_RATE_ERROR)


def usage_model_unknown(session: Session, context: AlertContext) -> AlertResult:
    """P2 when any event is in MODEL_UNKNOWN (§84: the reported model resolves to nothing)."""
    return _error_state(session, UsageEventStatus.MODEL_UNKNOWN)


def long_prompt_rules(session: Session, context: AlertContext) -> AlertResult:
    """P1 when a checked project's long-prompt code resolves to a rule other than the two accepted
    ones (design gate #911 v7 §2.4「上线后持续检查」, AIH-TASK-282).

    判定见 app/services/long_prompt_rules.py；普通读，不拿 `pricing_rule_locks`。摘要只有项目
    个数与目录说明（没建的代码、只是别名的代码），不含租户、项目标识与金额；具体项目由
    `python -m app.cli ai-long-prompt-rules` 列出。
    """
    report = long_prompt_checks.check(session, context.now)
    level = AlertLevel.P1 if report.mismatches else AlertLevel.OK
    return AlertResult(level, long_prompt_checks.summary(report))


def usage_failed(session: Session, context: AlertContext) -> AlertResult:
    """FAILED_FINAL events, or FAILED_RETRYABLE ones retried 3 times or more.

    P1 when a FAILED_FINAL carries `LEDGER_CONFLICT` or `AMOUNT_OUT_OF_RANGE`, otherwise P2.
    """
    final = UsageEvent.status == UsageEventStatus.FAILED_FINAL
    retrying = and_(
        UsageEvent.status == UsageEventStatus.FAILED_RETRYABLE,
        UsageEvent.attempt_count >= RETRYING_ALERT_ATTEMPTS,
    )
    counted = select(func.count(), func.min(UsageEvent.received_at))
    finals, final_since = session.execute(counted.where(final)).one()
    retries, retry_since = session.execute(counted.where(retrying)).one()
    if not finals and not retries:
        return AlertResult(AlertLevel.OK, "no failed events")
    severe = select(func.count()).where(final, UsageEvent.error_code.in_(FAILED_P1_CODES))
    level = AlertLevel.P1 if session.execute(severe).scalar_one() else AlertLevel.P2
    earliest = min(moment for moment in (final_since, retry_since) if moment is not None)
    summary = (
        f"{int(finals)} FAILED_FINAL, {int(retries)} FAILED_RETRYABLE with "
        f"{RETRYING_ALERT_ATTEMPTS}+ attempts, earliest received {_stamp(earliest)}"
    )
    return AlertResult(level, _with_codes(summary, _codes(session, or_(final, retrying))))


def _backlog(session: Session, now: dt.datetime) -> AlertResult:
    """The oldest claimable event waiting, and PROCESSING whose lease expired unrecovered."""
    happened = UsageEvent.occurred_at <= now
    received_since = case(
        (UsageEvent.occurred_at > UsageEvent.received_at, UsageEvent.occurred_at),
        else_=UsageEvent.received_at,
    )
    received = select(func.count(), func.min(received_since)).where(
        UsageEvent.status == UsageEventStatus.RECEIVED, happened
    )
    retry_since = func.coalesce(UsageEvent.next_attempt_at, UsageEvent.received_at)
    retry_due = or_(UsageEvent.next_attempt_at.is_(None), UsageEvent.next_attempt_at <= now)
    retrying = select(func.count(), func.min(retry_since)).where(
        UsageEvent.status == UsageEventStatus.FAILED_RETRYABLE, retry_due, happened
    )
    processing = UsageEvent.status == UsageEventStatus.PROCESSING
    claimed = select(func.count(), func.min(UsageEvent.claimed_at)).where(processing)
    expired = select(func.count(), func.min(UsageEvent.lease_expires_at)).where(
        processing, UsageEvent.lease_expires_at < now
    )

    due_received, received_oldest = session.execute(received).one()
    due_retrying, retrying_oldest = session.execute(retrying).one()
    in_progress, earliest_claim = session.execute(claimed).one()
    stale, earliest_expiry = session.execute(expired).one()
    due = int(due_received) + int(due_retrying)
    waiting = [moment for moment in (received_oldest, retrying_oldest) if moment is not None]
    oldest = min(waiting) if waiting else None

    waited = now - oldest if oldest is not None else dt.timedelta(0)
    expired_for = now - earliest_expiry if earliest_expiry is not None else dt.timedelta(0)
    level = AlertLevel.OK
    if waited > BACKLOG_P2_WAIT or stale:
        level = AlertLevel.P2
    if waited > BACKLOG_P1_WAIT or expired_for > STALE_LEASE_P1_AGE:
        level = AlertLevel.P1

    since = f", oldest since {_stamp(oldest)}" if oldest is not None else ""
    first = f", earliest claimed {_stamp(earliest_claim)}" if earliest_claim is not None else ""
    summary = f"{due} due{since}; {int(in_progress)} PROCESSING{first}; {int(stale)} lease expired"
    return AlertResult(level, summary)


def _missing_statements(session: Session, now: dt.datetime) -> AlertResult:
    """P2 when a statement is still missing 6 to 30 hours after its period's cutoff.

    账期取 `due_periods(now)`（首个账期起）里 `cutoff + 6h <= now < cutoff + 30h` 的；租户是
    生成时 `is_eligible` 的那些（此刻 `PREPAID`、有钱包且钱包早于账期结束）。
    """
    periods = [
        period
        for period in due_periods(now)
        if period.cutoff + STATEMENT_MISSING_GRACE
        <= now
        < period.cutoff + STATEMENT_MISSING_GRACE + STATEMENT_MISSING_WINDOW
    ]
    if not periods:
        return AlertResult(AlertLevel.OK, "0 statements missing")
    candidates = session.execute(
        select(Tenant, Wallet)
        .join(Wallet, Wallet.tenant_id == Tenant.id)
        .where(Tenant.billing_mode == BillingMode.PREPAID)
    ).all()
    missing = 0
    earliest: str | None = None
    for period in periods:
        present = set(
            session.execute(
                select(MonthlyStatement.tenant_id).where(
                    MonthlyStatement.period_start == period.start
                )
            )
            .scalars()
            .all()
        )
        lacking = sum(
            1
            for tenant, wallet in candidates
            if is_eligible(tenant, wallet, period) and tenant.id not in present
        )
        if lacking and earliest is None:
            earliest = period.label
        missing += lacking
    if not missing or earliest is None:
        return AlertResult(AlertLevel.OK, "0 statements missing")
    return AlertResult(AlertLevel.P2, f"{missing} statements missing, earliest period {earliest}")


def _late_usage_segment(
    session: Session,
    tenant_ids: Sequence[int],
    start: dt.datetime,
    end: dt.datetime,
    period: StatementPeriod,
) -> tuple[int, int, Decimal, Decimal]:
    """`(rows, late rows, amount, late amount)` of the `AI_USAGE` rows booked in `[start, end)`.

    `[start, end)` 落在月 `K = period` 之内；晚到 ⇔ `occ < start(K) AND NOT (occ >= start(K-1)
    AND created_at < cutoff(K-1))`，与 `attributed_month` 判定 `t(r) ≠ U` 一致。按 `created_at`
    走 `ix_wallet_transactions_tenant_created`；内连接事件，连不上事件的行不计。
    """
    before = previous_period(period)
    occurred = UsageEvent.occurred_at
    late = and_(
        occurred < period.start,
        not_(and_(occurred >= before.start, WalletTransaction.created_at < before.cutoff)),
    )
    statement = (
        select(
            func.count(),
            func.coalesce(func.sum(case((late, 1), else_=0)), 0),
            func.coalesce(func.sum(WalletTransaction.amount), 0),
            func.coalesce(func.sum(case((late, WalletTransaction.amount), else_=0)), 0),
        )
        .select_from(WalletTransaction)
        .join(UsageEvent, UsageEvent.wallet_transaction_id == WalletTransaction.id)
        .where(
            WalletTransaction.tenant_id.in_(tenant_ids),
            WalletTransaction.created_at >= start,
            WalletTransaction.created_at < end,
            WalletTransaction.transaction_type == TransactionType.AI_USAGE,
        )
    )
    rows, late_rows, amount, late_amount = session.execute(statement).one()
    return int(rows), int(late_rows), Decimal(amount), Decimal(late_amount)


def _share(part: Decimal, whole: Decimal) -> Fraction:
    """The exact ratio; 0 when `whole` is 0. 用量金额为负，按绝对值比。"""
    if not whole:
        return Fraction(0)
    return Fraction(abs(part)) / Fraction(abs(whole))


def _percent(share: Fraction) -> str:
    """For display only: the percentage `ROUND_HALF_UP` to two decimals."""
    value = Decimal(share.numerator) * 100 / Decimal(share.denominator)
    return str(value.quantize(_HUNDREDTH, rounding=ROUND_HALF_UP))


def _late_usage(session: Session, now: dt.datetime) -> AlertResult:
    """P2 when late `AI_USAGE` rows booked in `[now − 24h, now)` reach 1% by count or amount.

    窗口按马来西亚月边界拆成至多两段，每段用该段所在月的常量判定；只统计此刻 `PREPAID`
    的租户。级别用精确的比值与 `LATE_USAGE_SHARE_P2` 比较，摘要里的百分比只用于显示。
    """
    since = now - LATE_USAGE_WINDOW
    tenant_ids = (
        session.execute(select(Tenant.id).where(Tenant.billing_mode == BillingMode.PREPAID))
        .scalars()
        .all()
    )
    rows = late_rows = 0
    amount = late_amount = Decimal(0)
    if tenant_ids:
        start = since
        while start < now:
            period = period_containing(start)
            end = min(period.end, now)
            found = _late_usage_segment(session, tenant_ids, start, end, period)
            rows += found[0]
            late_rows += found[1]
            amount += found[2]
            late_amount += found[3]
            start = end
    by_rows = _share(Decimal(late_rows), Decimal(rows))
    by_amount = _share(late_amount, amount)
    threshold = Fraction(LATE_USAGE_SHARE_P2)
    level = AlertLevel.OK
    if by_rows >= threshold or by_amount >= threshold:
        level = AlertLevel.P2
    summary = (
        f"late usage 24h {late_rows}/{rows} rows ({_percent(by_rows)}%), "
        f"{_percent(by_amount)}% of amount"
    )
    return AlertResult(level, summary)


def _unreconciled_provider_costs(session: Session, now: dt.datetime) -> AlertResult:
    """P2 when last UTC month still lacks a current reconciliation 9 to 12 days after it ended.

    判定月 m 是 `now` 所在 UTC 月的上一个月，早于 `FIRST_RECONCILIATION_MONTH` 不报。窗口内，
    `scope_providers` 一条查询列出 m 里有范围内已处理事件的供应商（按代码升序），逐个调
    `current_record`；不调 `scope_estimate`（不要币种与金额）。普通读、不加锁。
    """
    quiet = AlertResult(AlertLevel.OK, "provider cost reconciled or not due")
    previous = now.replace(day=1) - dt.timedelta(days=1)
    month = f"{previous.year:04d}-{previous.month:02d}"
    if month < provider_costs.FIRST_RECONCILIATION_MONTH:
        return quiet
    start, end = provider_costs.reconciliation_period(month)
    opens = end + PROVIDER_COST_UNRECONCILED_GRACE
    if not opens <= now < opens + PROVIDER_COST_UNRECONCILED_WINDOW:
        return quiet
    lacking = [
        code
        for provider_id, code in reconciliations.scope_providers(
            session, period_start=start, period_end=end
        )
        if reconciliations.current_record(
            session,
            provider_id=provider_id,
            scope=provider_costs.SCOPE_AI_MODULE,
            billing_month=month,
        )
        is None
    ]
    if not lacking:
        return quiet
    return AlertResult(
        AlertLevel.P2, f"provider cost {','.join(lacking)} not reconciled for {month}"
    )


def usage_processing_backlog(session: Session, context: AlertContext) -> AlertResult:
    """The backlog, missing statements, late usage and unreconciled provider costs, in one line.

    可处理：`RECEIVED`，或到期的 `FAILED_RETRYABLE`，且 `occurred_at ≤ now`。等待的起点是它
    变得可处理的时刻：`RECEIVED` 取接收与发生时刻中较晚的那个（未来偏差的事件到点才可认领），
    `FAILED_RETRYABLE` 取 `next_attempt_at`。等待超过 5 分钟 P2、超过 30 分钟 P1；存在租约已
    过期的 `PROCESSING`（回收任务本身停了）P2，过期超过 10 分钟 P1。

    另两段（设计闸门 #565 v6 §2「告警」，AIH-TASK-158）：
    - 缺失对账单：首个账期起、`cutoff(M) + 6h <= now < cutoff(M) + 30h` 的账期 × 生成时合格的
      租户，没有对账单的项数大于 0 即 P2；
    - 晚到用量：`[now − 24h, now)` 内入账的预付租户 `AI_USAGE` 行里 `t(r) ≠ U` 的，条数或金额
      占比 ≥ 1% 即 P2。

    第六段（设计闸门 #755 v1 §2「告警」，AIH-TASK-250）：
    - 供应商成本：判定月 m 为上一个 UTC 月（不早于 `FIRST_RECONCILIATION_MONTH`），
      `period_end(m) + 9 天 <= now < period_end(m) + 12 天` 内，m 里有范围内已处理事件的
      供应商没有当前对账记录即 P2，摘要 `provider cost <code>,<code> not reconciled for <YYYY-MM>`；
      否则（含窗口外）`provider cost reconciled or not due`。

    摘要恰好 `<积压>; <PROCESSING>; <过期租约>; <缺失对账单>; <晚到用量>; <供应商成本>`，
    只有计数、时刻、账期、百分比，以及第六段的供应商代码与月份；级别取各部分最严重的一个。
    """
    backlog = _backlog(session, context.now)
    missing = _missing_statements(session, context.now)
    late = _late_usage(session, context.now)
    provider_cost = _unreconciled_provider_costs(session, context.now)
    parts = (backlog, missing, late, provider_cost)
    level = max((part.level for part in parts), key=_SEVERITY.__getitem__)
    return AlertResult(level, "; ".join(part.summary for part in parts))


def _negative_wallets(session: Session) -> AlertResult:
    """P2 when any wallet is below zero (§120). The count only: no tenant, no amount."""
    statement = select(func.count()).select_from(Wallet).where(Wallet.balance < 0)
    count = int(session.execute(statement).scalar_one())
    if not count:
        return AlertResult(AlertLevel.OK, "no wallet below zero")
    noun = "1 wallet" if count == 1 else f"{count} wallets"
    return AlertResult(AlertLevel.P2, f"{noun} below zero")


def _reconciliation(session: Session, now: dt.datetime) -> AlertResult:
    """The reconciliation runs (design gate #474 v13 §2「告警」).

    正常行：`run_date <= today` 且 `finished_at` 为 NULL 或不晚于 `now + 10 分钟`；其余是时钟
    异常的行（P2 `clock anomaly`），不参与「最近完成」与 `stale`，但照样进入待判运行集。
    「最近完成」是正常行的 `COMPLETED` 里 `id` 最大的一条（插入顺序，不按墙上时钟）；
    待判运行集是它加上 `id` 更大的全部运行，没有它时为全部运行，其中有不一致即 P1。
    `K` 是待判集里除最近完成以外的 `wallets_inconsistent` 最大值。
    """
    run = WalletReconciliationRun
    today = kuala_lumpur_date(now)
    horizon = now + RECONCILIATION_CLOCK_TOLERANCE
    normal = and_(
        run.run_date <= today,
        or_(run.finished_at.is_(None), run.finished_at <= horizon),
    )
    latest = session.execute(
        select(run.id, run.run_date, run.finished_at, run.wallets_checked, run.wallets_inconsistent)
        .where(run.status == ReconciliationRunStatus.COMPLETED, normal)
        .order_by(run.id.desc())
        .limit(1)
    ).one_or_none()
    later = select(func.max(run.wallets_inconsistent))
    if latest is not None:
        later = later.where(run.id > latest.id)
    k = int(session.execute(later).scalar_one() or 0)
    anomalies = (
        select(func.count())
        .select_from(run)
        .where(or_(run.run_date > today, run.finished_at > horizon))
    )
    anomaly_count = int(session.execute(anomalies).scalar_one())

    level = AlertLevel.OK
    if latest is None:
        text = "reconciliation never completed"
        level = AlertLevel.P2
    else:
        text = (
            f"reconciliation {latest.run_date.isoformat()} checked {int(latest.wallets_checked)}"
            f" inconsistent {int(latest.wallets_inconsistent)}"
        )
        # `COMPLETED` 恒有 `finished_at`（`ck_wallet_reconciliation_runs_finished`）。
        finished = latest.finished_at
        if finished is not None and finished < now - RECONCILIATION_STALE_AFTER:
            text += " stale"
            level = AlertLevel.P2
    if k:
        text += f"; later inconsistent {k}"
    if anomaly_count:
        text += f"; clock anomaly {anomaly_count}"
        level = AlertLevel.P2
    if k or (latest is not None and latest.wallets_inconsistent):
        level = AlertLevel.P1
    return AlertResult(level, text)


def _payments_misconfigured() -> bool:
    """`payments_enabled` is on but the credentials or the addresses are unusable.

    凭据读不到、Stripe 密钥前缀不是 `sk_live_` / `sk_test_`、签名密钥前缀不是 `whsec_`、
    `stripe_api_base_url` 为空都由 `read_stripe_credentials` 判定；另加 `frontend_base_url` 为空。
    """
    settings = get_settings()
    if not settings.payments_enabled:
        return False
    return read_stripe_credentials(settings) is None or not settings.frontend_base_url.strip()


def _payments(session: Session, now: dt.datetime) -> AlertResult | None:
    """The payment part (design gate #580 v3 §2「告警」, updated by #585 v3 §2「告警」); `None` when
    there is nothing to report.

    - P1：`status = REVIEW_REQUIRED` 的支付（不论进入多久，结案即消失）；`fingerprint_conflict_at`
      在窗口内的事件；`received_at` 在窗口内、不是 `IGNORED` 的争议与退款事件（不含关联到
      `resolution = CLOSED` 的支付的 `charge.refunded`）；配置判据；
    - P2：`RECEIVED` / `RETRY` / `PROCESSING` 里最早的 `received_at` 已超过 900 秒；`processed_at`
      在窗口内、状态为 `UNMATCHED` 或 `REJECTED` 的事件；`PENDING` 且 `expires_at <= now − 3600 秒`
      的支付；`PAID`、`paid_at <= now − 3600 秒` 且没有收据的支付（设计闸门 #589 v2 §2「告警」）。

    窗口是 `now − 24 小时 < 时刻 ≤ now`。只在任一计数大于 0、最老未处理事件超过 900 秒或配置判据
    触发时返回一段；否则返回 `None`，维度摘要与原来逐字相同。
    """
    since = now - PAYMENT_ALERT_WINDOW
    event = PaymentGatewayEvent
    review = int(
        session.execute(
            select(func.count())
            .select_from(Payment)
            .where(Payment.status == PaymentStatus.REVIEW_REQUIRED)
        ).scalar_one()
    )
    stale_pending = int(
        session.execute(
            select(func.count())
            .select_from(Payment)
            .where(
                Payment.status == PaymentStatus.PENDING,
                Payment.expires_at <= now - PAYMENT_STALE_PENDING_AFTER,
            )
        ).scalar_one()
    )
    refund_after_close = exists().where(
        Payment.id == event.payment_id,
        Payment.resolution == PaymentResolution.CLOSED,
    )
    disputes = int(
        session.execute(
            select(func.count())
            .select_from(event)
            .where(
                event.event_type.in_(CHARGE_EVENT_TYPES),
                event.processing_status != PaymentEventProcessingStatus.IGNORED,
                event.received_at > since,
                event.received_at <= now,
                or_(event.event_type != CHARGE_REFUNDED, ~refund_after_close),
            )
        ).scalar_one()
    )
    conflicts = int(
        session.execute(
            select(func.count())
            .select_from(event)
            .where(event.fingerprint_conflict_at > since, event.fingerprint_conflict_at <= now)
        ).scalar_one()
    )
    oldest = session.execute(
        select(func.min(event.received_at)).where(event.processing_status.in_(_OPEN_EVENT_STATUSES))
    ).scalar_one()
    age = max(0, math.floor((now - oldest).total_seconds())) if oldest is not None else 0
    failed = int(
        session.execute(
            select(func.count())
            .select_from(event)
            .where(
                event.processing_status.in_(_FAILED_EVENT_STATUSES),
                event.processed_at > since,
                event.processed_at <= now,
            )
        ).scalar_one()
    )
    receipts_missing = int(
        session.execute(
            select(func.count())
            .select_from(Payment)
            .where(
                Payment.status == PaymentStatus.PAID,
                Payment.paid_at <= now - RECEIPT_MISSING_AFTER,
                ~exists().where(PaymentReceipt.payment_id == Payment.id),
            )
        ).scalar_one()
    )
    misconfigured = _payments_misconfigured()
    stale = age > PAYMENT_OPEN_EVENT_P2_SECONDS

    if review or conflicts or disputes or misconfigured:
        level = AlertLevel.P1
    elif stale or failed or stale_pending or receipts_missing:
        level = AlertLevel.P2
    else:
        return None
    config = "missing" if misconfigured else "ok"
    summary = (
        f"; payments: review open {review}, event conflicts 24h {conflicts}, "
        f"oldest open event {age}s, unmatched or rejected 24h {failed}, "
        f"stale pending {stale_pending}, disputes or refunds 24h {disputes}, "
        f"receipts missing 1h {receipts_missing}, config {config}"
    )
    return AlertResult(level, summary)


def _subscription_reconciliation(session: Session, now: dt.datetime) -> tuple[int, int]:
    """`(allowance mismatches, fee ledger mismatches)` over the periods in scope, in one query.

    设计闸门 #952 v9 §5「核对」：范围是 `ends_at > now − 35 天` 的账期。
    - 额度：`allowance_used` 不等于挂在这一期的事件 `allowance_covered_amount` 之和
      （没有事件时为 0）；
    - 月费：`fee > 0` 的账期，`(SUBSCRIPTION_PERIOD, public_id)` 的账本行不是恰好一行、
      或那一行不是 `SUBSCRIPTION_FEE`、金额不是 `−fee`、租户不同。
    事件按 `subscription_period_id` 走复合外键的索引，账本按 `(reference_type, reference_id)` 的
    唯一索引；都是关联子查询，一条语句算完，不逐个账期查。
    """
    period = SubscriptionPeriod
    covered = (
        select(func.coalesce(func.sum(UsageEvent.allowance_covered_amount), 0))
        .where(UsageEvent.subscription_period_id == period.id)
        .correlate(period)
        .scalar_subquery()
    )
    reference = and_(
        WalletTransaction.reference_type == ReferenceType.SUBSCRIPTION_PERIOD,
        WalletTransaction.reference_id == period.public_id,
    )
    booked = (
        select(func.count())
        .select_from(WalletTransaction)
        .where(reference)
        .correlate(period)
        .scalar_subquery()
    )
    matching = (
        select(func.count())
        .select_from(WalletTransaction)
        .where(
            reference,
            WalletTransaction.transaction_type == TransactionType.SUBSCRIPTION_FEE,
            WalletTransaction.tenant_id == period.tenant_id,
            WalletTransaction.amount == -period.fee,
        )
        .correlate(period)
        .scalar_subquery()
    )
    allowance_off = period.allowance_used != covered
    fee_off = and_(period.fee > 0, or_(booked != 1, matching != 1))
    statement = (
        select(
            func.coalesce(func.sum(case((allowance_off, 1), else_=0)), 0),
            func.coalesce(func.sum(case((fee_off, 1), else_=0)), 0),
        )
        .select_from(period)
        .where(period.ends_at > now - SUBSCRIPTION_RECONCILE_WINDOW)
    )
    allowance, fee = session.execute(statement).one()
    return int(allowance), int(fee)


def _count(session: Session, statement: Select[tuple[int]]) -> int:
    return int(session.execute(statement).scalar_one())


def _subscriptions(session: Session, now: dt.datetime) -> AlertResult | None:
    """The subscription part (design gate #952 v9 §5「告警」「核对」); `None` when there is nothing
    to report.

    - P1：核对不通过（`_subscription_reconciliation` 的两个计数）；
    - P2 `renewal overdue 2h`：`ACTIVE`、未取消、启用（`PREPAID`、账户与项目启用）的订阅，
      `next_charge_at < now − 2 小时`，且 `shortfall_sequence` 不是下一期（`last_sequence + 1`）；
    - P2 `period ended 10m`：`ACTIVE` 的订阅 `current_ends_at < now − 10 分钟`；
    - P2 `allowance without period 10m`：已公布有额度，没有 `usable_from ≤ now < ends_at` 且
      已用 < 额度的账期，且最近一期（`sequence = last_sequence`）用完（`exhausted_at`）或结束
      （`ends_at`）早于 `now − 10 分钟`；
    - P2 `past due 24h`：`past_due_at` 在 `now − 24 小时 < 时刻 ≤ now`（恢复过的已清空）；
    - P2 `ended unpaid 24h`：`ENDED`、`ended_at` 在同一窗口、`ended_at − past_due_at ≥ 30 天`。

    普通读，不加锁。全部从现有列算出，不另存「上一轮扫描」的时刻。
    """
    allowance_off, fee_off = _subscription_reconciliation(session, now)
    subscription = ProjectSubscription
    active = subscription.status == SubscriptionStatus.ACTIVE

    overdue = _count(
        session,
        select(func.count())
        .select_from(subscription)
        .join(Tenant, Tenant.id == subscription.tenant_id)
        .join(Project, Project.id == subscription.project_id)
        .where(
            active,
            not_(subscription.cancel_at_period_end),
            Tenant.billing_mode == BillingMode.PREPAID,
            Tenant.account_status == AccountStatus.ENABLED,
            Project.integration_status == IntegrationStatus.ENABLED,
            subscription.next_charge_at < now - SUBSCRIPTION_RENEWAL_OVERDUE_AFTER,
            or_(
                subscription.shortfall_sequence.is_(None),
                subscription.shortfall_sequence != subscription.last_sequence + 1,
            ),
        ),
    )
    unscanned = _count(
        session,
        select(func.count())
        .select_from(subscription)
        .where(active, subscription.current_ends_at < now - SUBSCRIPTION_SCAN_STALE_AFTER),
    )
    latest = aliased(SubscriptionPeriod)
    stale_since = now - SUBSCRIPTION_SCAN_STALE_AFTER
    usable = exists().where(
        SubscriptionPeriod.subscription_id == subscription.id,
        SubscriptionPeriod.usable_from <= now,
        SubscriptionPeriod.ends_at > now,
        SubscriptionPeriod.allowance_used < SubscriptionPeriod.allowance_granted,
    )
    stale_allowance = _count(
        session,
        select(func.count())
        .select_from(subscription)
        .join(
            latest,
            and_(
                latest.subscription_id == subscription.id,
                latest.sequence == subscription.last_sequence,
            ),
        )
        .where(
            subscription.allowance_available,
            ~usable.correlate(subscription),
            # 用完与结束取较早的那个：任一早于界限即可。
            or_(latest.ends_at < stale_since, latest.exhausted_at < stale_since),
        ),
    )
    since = now - SUBSCRIPTION_STATUS_WINDOW
    past_due = _count(
        session,
        select(func.count())
        .select_from(subscription)
        .where(subscription.past_due_at > since, subscription.past_due_at <= now),
    )
    ended = session.execute(
        select(subscription.past_due_at, subscription.ended_at).where(
            subscription.status == SubscriptionStatus.ENDED,
            subscription.past_due_at.is_not(None),
            subscription.ended_at > since,
            subscription.ended_at <= now,
        )
    ).all()
    # 时刻相减在 Python 里做：SQLite 与 MySQL 没有共用的写法。窗口只有 24 小时，行数很少。
    ended_unpaid = sum(
        1
        for past_due_at, ended_at in ended
        if past_due_at is not None
        and ended_at is not None
        and ended_at - past_due_at >= PAST_DUE_LIMIT
    )

    if allowance_off or fee_off:
        level = AlertLevel.P1
    elif overdue or unscanned or stale_allowance or past_due or ended_unpaid:
        level = AlertLevel.P2
    else:
        return None
    summary = (
        f"; subscriptions: allowance mismatch {allowance_off}, fee ledger mismatch {fee_off}, "
        f"renewal overdue 2h {overdue}, period ended 10m {unscanned}, "
        f"allowance without period 10m {stale_allowance}, past due 24h {past_due}, "
        f"ended unpaid 24h {ended_unpaid}"
    )
    return AlertResult(level, summary)


def wallet_negative_balance(session: Session, context: AlertContext) -> AlertResult:
    """Negative wallets (P2) merged with the reconciliation runs (design gate #474 v13 §2「告警」):
    an inconsistency in the runs under judgement is P1; never completed, stale or a clock anomaly
    is P2. The summary is `<负余额部分>; <核对部分>`: counts and dates only (INV-7).

    支付的判据也并在这里（设计闸门 #580 v3 §2「告警」、#585 v3 §2「告警」、#589 v2 §2「告警」，
    见 `_payments`）：有要报的时，摘要末尾追加
    `; payments: review open <a>, event conflicts 24h <b>,
    oldest open event <c>s, unmatched or rejected 24h <d>, stale pending <e>,
    disputes or refunds 24h <f>, receipts missing 1h <g>, config <ok|missing>`，
    没有时摘要与原来逐字相同。

    订阅的判据与核对接在支付之后（设计闸门 #952 v9 §5「告警」「核对」，见 `_subscriptions`）：
    有要报的时，摘要末尾再追加
    `; subscriptions: allowance mismatch <a>, fee ledger mismatch <b>, renewal overdue 2h <c>,
    period ended 10m <d>, allowance without period 10m <e>, past due 24h <f>,
    ended unpaid 24h <g>`；没有时（包括没有任何订阅）同样逐字不变。"""
    negative = _negative_wallets(session)
    reconciliation = _reconciliation(session, context.now)
    parts = [negative, reconciliation]
    summary = f"{negative.summary}; {reconciliation.summary}"
    for extra in (_payments(session, context.now), _subscriptions(session, context.now)):
        if extra is not None:
            parts.append(extra)
            summary += extra.summary
    level = max((part.level for part in parts), key=_SEVERITY.__getitem__)
    return AlertResult(level, summary)


def _outbox_pending(session: Session, handled: Sequence[str], now: dt.datetime) -> AlertResult:
    """P2 when a handled row is still PENDING after 10 minutes (§120)."""
    statement = select(func.count(), func.min(DomainOutbox.created_at)).where(
        DomainOutbox.status == OutboxStatus.PENDING,
        DomainOutbox.event_type.in_(handled),
        DomainOutbox.created_at < now - OUTBOX_BACKLOG_AGE,
    )
    count, oldest = session.execute(statement).one()
    if not count or oldest is None:
        return AlertResult(AlertLevel.OK, "no handled outbox row pending over 10 minutes")
    noun = "1 row" if count == 1 else f"{int(count)} rows"
    return AlertResult(
        AlertLevel.P2, f"{noun} pending over 10 minutes, oldest created {_stamp(oldest)}"
    )


def _outbox_dead_letters(session: Session, handled: Sequence[str], now: dt.datetime) -> AlertResult:
    """P2 when a handled row was settled as FAILED in the last 7 days (AIH-TASK-149)."""
    statement = select(func.count(), func.max(DomainOutbox.processed_at)).where(
        DomainOutbox.status == OutboxStatus.FAILED,
        DomainOutbox.event_type.in_(handled),
        DomainOutbox.processed_at > now - OUTBOX_DEAD_LETTER_WINDOW,
    )
    count, latest = session.execute(statement).one()
    if not count or latest is None:
        return AlertResult(AlertLevel.OK, "no dead letter in 7 days")
    noun = "1 dead letter" if count == 1 else f"{int(count)} dead letters"
    return AlertResult(AlertLevel.P2, f"{noun} in 7 days, latest {_stamp(latest)}")


def outbox_backlog(session: Session, context: AlertContext) -> AlertResult:
    """Handled outbox rows pending over 10 minutes (§120) merged with the dead letters of the
    last 7 days (AIH-TASK-149): either part not OK is P2, never P1.

    有处理器的类型是 app/tasks/outbox.py 的 `handled_event_types()`
    （与 `recover` 同一份名单）：邮件类的密码重置与门户邀请，
    通知类的 `tenant.billing_status_changed` 与 `tenant.low_balance`
    （设计闸门 #471 v7 §2「投递」）。仍没有处理器的类型按设计持久等待，不计入。

    - 积压部分：有处理器、`PENDING`、`created_at` 早于 `now - 10 分钟`；
    - 死信部分：有处理器、`FAILED`、`processed_at` 晚于 `now - 7 天`（严格大于；
      `processed_at` 为空的行不计）。邮件重试用尽、通知进死信原本只有一条 error 日志。

    7 天窗口与 `usage_event_conflicts` 的窗口做法一致：不需要确认机制，死信过了窗口
    告警自动恢复；7 天覆盖周末没人看告警的情况。

    摘要恒为 `<积压部分>; <死信部分>`，只有计数与时刻：不含租户、outbox_id、aggregate_id、
    邮箱或 event_type。
    """
    handled = outbox_tasks.handled_event_types()
    pending = _outbox_pending(session, handled, context.now)
    dead = _outbox_dead_letters(session, handled, context.now)
    level = max((pending.level, dead.level), key=_SEVERITY.__getitem__)
    return AlertResult(level, f"{pending.summary}; {dead.summary}")


# --- status_webhook（AIH-TASK-052）：三类问题合在一行，摘要只有计数 ----------------------


def _pushing() -> tuple[ColumnElement[bool], ...]:
    """Projects that push: ENABLED and with an address. Disabled or address-less ones never do."""
    return (
        Project.integration_status == IntegrationStatus.ENABLED,
        Project.status_webhook_url.is_not(None),
    )


def _lagging(session: Session, *conditions: ColumnElement[bool]) -> int:
    """Pushing projects behind the tenant's `status_version` that match `conditions`."""
    delivery = ProjectStatusDelivery
    statement = (
        select(func.count())
        .select_from(delivery)
        .join(
            Project,
            (Project.id == delivery.project_id) & (Project.tenant_id == delivery.tenant_id),
        )
        .join(Tenant, Tenant.id == delivery.tenant_id)
        .where(
            *_pushing(),
            # 「从未送达」当作 -1，与投递的领取条件同一写法。
            func.coalesce(delivery.delivered_version, -1) < Tenant.status_version,
            *conditions,
        )
    )
    return int(session.execute(statement).scalar_one())


def status_webhook(session: Session, context: AlertContext) -> AlertResult:
    """Status webhook problems among pushing projects: P1 on a signing error, P2 when failing or
    missing a secret.

    - `failing`：落后且 `attempt_count ≥ 6`；
    - `missing secret`：由数据推导，没有 `ACTIVE` 签名密钥（不看 `last_error_code`）；
    - `signing error`：落后且 `last_error_code` 为 `SECRET_DECRYPT_FAILED` /
      `ENCRYPTION_NOT_CONFIGURED`。
    """
    delivery = ProjectStatusDelivery
    failing = _lagging(session, delivery.attempt_count >= STATUS_WEBHOOK_FAILING_ATTEMPTS)
    active_secret = exists().where(
        ProjectWebhookSecret.project_id == Project.id,
        ProjectWebhookSecret.status == WebhookSecretStatus.ACTIVE,
    )
    without_secret = select(func.count()).select_from(Project).where(*_pushing(), ~active_secret)
    missing = int(session.execute(without_secret).scalar_one())
    signing = _lagging(session, delivery.last_error_code.in_(STATUS_WEBHOOK_SIGNING_ERRORS))
    if signing:
        level = AlertLevel.P1
    elif failing or missing:
        level = AlertLevel.P2
    else:
        return AlertResult(AlertLevel.OK, "no status webhook problem")
    summary = f"failing {failing}, missing secret {missing}, signing error {signing}"
    return AlertResult(level, summary)


# --- ai_usage_outbox（AIH-TASK-066）：人工处置项 P1，投递积压 P2 ----------------------


def ai_usage_outbox(session: Session, context: AlertContext) -> AlertResult:
    """The AI usage delivery incidents, without tenant, project, or event identifiers."""
    dead = int(
        session.execute(
            select(func.count())
            .select_from(AiUsageOutbox)
            .where(
                AiUsageOutbox.status == AiUsageOutboxStatus.DEAD,
                AiUsageOutbox.dead_acked_at.is_(None),
            )
        ).scalar_one()
    )
    held = int(
        session.execute(
            select(func.count())
            .select_from(AiUsageOutbox)
            .where(AiUsageOutbox.status == AiUsageOutboxStatus.HELD)
        ).scalar_one()
    )
    review = int(
        session.execute(
            select(func.count())
            .select_from(AiUsageOutbox)
            .where(
                AiUsageOutbox.review_required_at.is_not(None),
                AiUsageOutbox.reviewed_at.is_(None),
            )
        ).scalar_one()
    )
    oldest = session.execute(
        select(func.min(AiUsageOutbox.created_at)).where(
            AiUsageOutbox.status.in_((AiUsageOutboxStatus.PENDING, AiUsageOutboxStatus.SENDING))
        )
    ).scalar_one()
    age_seconds = int((context.now - oldest).total_seconds()) if oldest is not None else 0
    summary = (
        f"dead {dead}, held {held}, review required {review}, oldest pending {age_seconds} seconds"
    )
    if dead or held or review:
        return AlertResult(AlertLevel.P1, summary)
    if oldest is not None and oldest < context.now - dt.timedelta(
        seconds=context.ai_pending_alert_seconds
    ):
        return AlertResult(AlertLevel.P2, summary)
    return AlertResult(AlertLevel.OK, summary)


# --- 合并维度（2026-11-21，Kelvin 定）-------------------------------------------------
#
# Healthchecks 免费档 20 个检查已用满，要给别的项目腾 3 个位置（不另开账号）：五个成员并成两个
# 维度。成员的判定、阈值与摘要一律不变，合并只决定「一行里放哪几个成员」：级别取成员里最严重的，
# 摘要按成员顺序列出**每一个**成员的名字、级别与原摘要（OK 的也列），看得出是哪一项出的问题。
# 合并维度沿用一个成员的名字，于是沿用它原来的 Healthchecks 检查与 `.env` 键名。
# 代价与 monitor.sh 并进 disk / services 的那几项相同：这个检查已经红着时，另一个成员出事
# **不会再单独通知**，要看通知正文与 `journalctl -t billing-monitor` 的每一行。

_MEMBER_SEPARATOR: Final = " | "

FX_MEMBERS: Final[tuple[Dimension, ...]] = (
    Dimension("fx_fetch", fx_fetch),
    Dimension("fx_stale", fx_stale),
    Dimension("fx_unpublished", fx_unpublished),
)
# AIH-TASK-032（设计闸门 #181 v2 §2「告警维度」）的三个错误状态，按设计表的顺序；第四个是
# 长提示规则的持续检查（设计闸门 #911 v7 §2.4，AIH-TASK-282），不加 Healthchecks 检查。
USAGE_UNPRICED_MEMBERS: Final[tuple[Dimension, ...]] = (
    Dimension("usage_pricing_error", usage_pricing_error),
    Dimension("usage_fx_rate_error", usage_fx_rate_error),
    Dimension("usage_model_unknown", usage_model_unknown),
    Dimension("long_prompt_rules", long_prompt_rules),
)


def _merge(session: Session, context: AlertContext, members: Sequence[Dimension]) -> AlertResult:
    """The worst level of the members; every member's name, level and summary, in order."""
    results = [(member.name, member.check(session, context)) for member in members]
    level = max((result.level for _, result in results), key=_SEVERITY.__getitem__)
    pieces = [f"{name} {result.level.value}: {result.summary}" for name, result in results]
    return AlertResult(level, _MEMBER_SEPARATOR.join(pieces))


def fx_rates(session: Session, context: AlertContext) -> AlertResult:
    """`fx_fetch`, `fx_stale` and `fx_unpublished` in one line."""
    return _merge(session, context, FX_MEMBERS)


def usage_unpriced(session: Session, context: AlertContext) -> AlertResult:
    """`usage_pricing_error`, `usage_fx_rate_error`, `usage_model_unknown` and
    `long_prompt_rules` in one line."""
    return _merge(session, context, USAGE_UNPRICED_MEMBERS)


# --- 注册表 -------------------------------------------------------------------------

# ⚠️ 有序：接口按这个顺序逐行输出。新维度追加在末尾，名字用小写与下划线
# （monitor.sh 按它拼 `BILLING_HEALTHCHECK_ALERT_<维度大写>_URL`）。
# ⚠️ 前两个合并维度的名字是成员名、不是新名字：改名就要改 `.env` 键名与 Healthchecks 检查。
DIMENSIONS: Final[list[Dimension]] = [
    Dimension("fx_stale", fx_rates),
    Dimension("usage_event_conflicts", usage_event_conflicts),
    # AIH-TASK-032（设计闸门 #181 v2 §2「告警维度」），按设计表的顺序。
    Dimension("usage_pricing_error", usage_unpriced),
    Dimension("usage_failed", usage_failed),
    Dimension("usage_processing_backlog", usage_processing_backlog),
    Dimension("wallet_negative_balance", wallet_negative_balance),
    Dimension("outbox_backlog", outbox_backlog),
    # AIH-TASK-052（设计闸门 #241 v6 §2「健康告警维度」）。
    Dimension("status_webhook", status_webhook),
    # AIH-TASK-066（设计闸门 #281 v23 §2「告警维度」）。
    Dimension("ai_usage_outbox", ai_usage_outbox),
]


def evaluate(session: Session, context: AlertContext) -> list[tuple[str, AlertResult]]:
    """Every registered dimension, in order."""
    return [(dimension.name, dimension.check(session, context)) for dimension in DIMENSIONS]


def render(results: Sequence[tuple[str, AlertResult]]) -> str:
    """`<dimension> <OK|P1|P2> <summary>`, one line each, newline-terminated."""
    return "".join(f"{name} {result.level.value} {result.summary}\n" for name, result in results)


def alert_lines(
    factory: sessionmaker[Session],
    currencies: tuple[str, ...],
    *,
    ai_pending_alert_seconds: int = AI_PENDING_ALERT_SECONDS,
    clock: Clock = utc_now,
) -> str:
    """The body of `GET /internal/alerts`: one read-only transaction, never committed."""
    context = AlertContext(
        now=clock(),
        currencies=currencies,
        ai_pending_alert_seconds=ai_pending_alert_seconds,
    )
    with factory() as session:
        try:
            return render(evaluate(session, context))
        finally:
            session.rollback()


__all__ = [
    "BACKLOG_P1_WAIT",
    "BACKLOG_P2_WAIT",
    "CONFLICT_WINDOW",
    "DIMENSIONS",
    "FAILED_P1_CODES",
    "FX_MEMBERS",
    "FX_FETCH_WINDOW",
    "FX_STALE_DAYS",
    "LATE_USAGE_SHARE_P2",
    "LATE_USAGE_WINDOW",
    "MAX_CODES",
    "OUTBOX_BACKLOG_AGE",
    "OUTBOX_DEAD_LETTER_WINDOW",
    "PAYMENT_ALERT_WINDOW",
    "PAYMENT_OPEN_EVENT_P2_SECONDS",
    "PAYMENT_STALE_PENDING_AFTER",
    "PROVIDER_COST_UNRECONCILED_GRACE",
    "PROVIDER_COST_UNRECONCILED_WINDOW",
    "RECONCILIATION_CLOCK_TOLERANCE",
    "RECONCILIATION_STALE_AFTER",
    "RETRYING_ALERT_ATTEMPTS",
    "STALE_LEASE_P1_AGE",
    "STATEMENT_MISSING_GRACE",
    "STATEMENT_MISSING_WINDOW",
    "STATUS_WEBHOOK_FAILING_ATTEMPTS",
    "STATUS_WEBHOOK_SIGNING_ERRORS",
    "SUBSCRIPTION_RECONCILE_WINDOW",
    "SUBSCRIPTION_RENEWAL_OVERDUE_AFTER",
    "SUBSCRIPTION_SCAN_STALE_AFTER",
    "SUBSCRIPTION_STATUS_WINDOW",
    "USAGE_UNPRICED_MEMBERS",
    "AlertContext",
    "AlertLevel",
    "AlertResult",
    "Dimension",
    "alert_lines",
    "ai_usage_outbox",
    "evaluate",
    "fx_fetch",
    "fx_rates",
    "fx_stale",
    "long_prompt_rules",
    "outbox_backlog",
    "quote_date_of",
    "render",
    "status_webhook",
    "usage_event_conflicts",
    "usage_failed",
    "usage_fx_rate_error",
    "usage_model_unknown",
    "usage_pricing_error",
    "usage_processing_backlog",
    "usage_unpriced",
    "wallet_negative_balance",
]
