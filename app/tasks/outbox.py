"""Domain Outbox delivery (spec §74.6, §25, §98.1; ADR-0009 第 3 节).

**数据库是事实来源，队列只是投递触发。**这条不是措辞，是整个模块的形状：

- `deliver(id)` 只做一件事：把某一行投出去。它**不假设自己是被谁调起来的** ——
  正常路径是业务提交后 `delay()` 一下，异常路径是 `recover()` 从库里扫出来。
  两条路径走同一个函数，所以「Redis 整个丢了」与「worker 崩在半路」都不需要
  第二套逻辑（Invariant 14）。
- 领取靠一条**带完整前置条件的 UPDATE 的受影响行数**，不靠先读后写。

⚠️ **投递是 at-least-once，不是 exactly-once。**发信这一步在事务外（SMTP 往返
可能很慢，不能占着数据库事务），所以「信已经发出去、worker 在标记 SENT 之前
崩掉」会导致同一封信发第二遍。对密码重置这是无害的：两封信里是**同一张令牌**，
用掉一次另一封自然失效。ADR-0009 说的「重试不得产生第二条逻辑通知」指的是不
产生第二行 outbox —— 那一条这里是满足的。

**通知类事件**（`tenant.low_balance`、`tenant.billing_status_changed`，
设计闸门 #471 v7 §2「投递」）不发信：领取之后在一个事务里结算这一行并插入一条门户通知，
同一事务再写一行 `NOTIFICATION_EMAIL_REQUESTED`（设计闸门 #559 v2，AIH-TASK-153），
三者原子提交，所以同一行不论投递几次最多一条通知、一行邮件行。信由邮件行另行投递。

**订阅**（设计闸门 #952 v9 §2.6，AIH-TASK-319）：`tenant.subscription_changed` 也是通知类事件，
走同一套结算、去重、重试与死信，通知行写 `project_id`。停机与复机事件在结算事务里按每个启用的
项目在事件版本之前有没有额度判定（`_allowance_coverage`）。

**订阅通知邮件**（设计闸门 #952 v9 §2.6，AIH-TASK-320）：八种新类型也在结算事务里写邮件行，
每种类型一个模板（app/core/email_templates.py）。说某一个项目的六种在 payload 里多一个项目名称的
快照；低余额事件在客户有启用的项目已公布有额度时多一个 `has_allowance: true`。其他旧类型的 payload
与发出的邮件与改动前逐字相同。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from typing import Final
from urllib.parse import quote

from celery import shared_task
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.database import create_database_engine, create_session_factory
from app.core.email_templates import (
    BALANCE_NOT_POSITIVE,
    BALANCE_POSITIVE,
    BALANCE_STATE,
    TEMPLATE_NOTIFICATION_ALLOWANCE_EXHAUSTED,
    TEMPLATE_NOTIFICATION_ALLOWANCE_RESTORED,
    TEMPLATE_NOTIFICATION_ALLOWANCE_WARNING,
    TEMPLATE_NOTIFICATION_LOW_BALANCE,
    TEMPLATE_NOTIFICATION_LOW_BALANCE_ALLOWANCE,
    TEMPLATE_NOTIFICATION_REACTIVATED,
    TEMPLATE_NOTIFICATION_REACTIVATED_PARTIAL,
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_ENDED,
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAST_DUE,
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAYMENT_DUE,
    TEMPLATE_NOTIFICATION_SUSPENDED,
    TEMPLATE_NOTIFICATION_SUSPENDED_PARTIAL,
    TEMPLATE_PASSWORD_CHANGED,
    TEMPLATE_PASSWORD_RESET,
    TEMPLATE_PAYMENT_RECEIPT,
    TEMPLATE_PORTAL_INVITATION,
)
from app.core.notification_adapter import Channel, OutboundMessage, build_adapter
from app.models.auth import DomainOutbox, OutboxStatus
from app.models.base import quantize_money
from app.models.notifications import PROJECT_NOTIFICATION_TYPES, Notification, NotificationType
from app.models.tenancy import Project, Tenant
from app.repositories import subscriptions as subscription_repository
from app.repositories.wallet import EVENT_BILLING_STATUS_CHANGED, EVENT_LOW_BALANCE
from app.services.auth import utc_now
from app.services.notifications import (
    AllowanceCoverage,
    InvalidPayload,
    NotificationDraft,
    is_status_version,
    notification_for,
    parse_money,
)
from app.services.password_reset import EVENT_PASSWORD_CHANGED, EVENT_PASSWORD_RESET
from app.services.portal_accounts import EVENT_PORTAL_INVITATION
from app.services.receipts import EVENT_RECEIPT_EMAIL
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _session_factory() -> sessionmaker[Session]:
    """One engine per worker process. ⚠️ 每个任务建一个 engine 会把连接池的意义
    抹掉 —— 每次投递都要重新握手，而投递是这个 worker 最频繁的动作。"""
    return create_session_factory(create_database_engine(get_settings()))


def _backoff_seconds(settings: Settings, attempt: int) -> int:
    """Wait before attempt `attempt` (1-based): base * 2^(attempt-1)."""
    return settings.outbox_retry_base_seconds * (2 ** max(attempt - 1, 0))


def _render_password_reset(
    settings: Settings, payload: dict[str, object]
) -> OutboundMessage | None:
    """Build the reset message, or None when we cannot (which counts as a failure)."""
    base = settings.frontend_base_url.strip().rstrip("/")
    if not base:
        # ⚠️ 没有基址就拼不出可点的链接。**不发一封带半截 URL 的信** ——
        # 那比不发更糟：用户以为流程走通了，实际点不动，还会以为是自己的问题。
        logger.error("BILLING_FRONTEND_BASE_URL is not configured; cannot build a reset link")
        return None

    to = str(payload.get("to") or "")
    token = str(payload.get("token") or "")
    if not to or not token:
        logger.error("A password reset outbox row is missing its recipient or token")
        return None

    # quote 不是装饰：令牌是 URL-safe base64，但**别的事件将来未必是**，而一个
    # 没转义的查询参数会把链接在某些邮件客户端里截断 —— 症状是「有些人点不开」。
    link = f"{base}/reset-password?token={quote(token, safe='')}"
    return OutboundMessage(
        channel=Channel.EMAIL,
        recipient=to,
        template=TEMPLATE_PASSWORD_RESET,
        params={"link": link},
    )


# 马来西亚时间：固定偏移 UTC+8，不依赖 tzdata
# （设计闸门 #368 v12 §2「邀请邮件」）。马来西亚不实行夏令时，
# 固定偏移就是它的全部规则；worker 镜像里有没有 tzdata 不该决定信能不能发出去。
_MALAYSIA = dt.timezone(dt.timedelta(hours=8))


def _malaysia_time(raw: object) -> str | None:
    """A moment from the payload, as Malaysia time to the minute plus UTC; None if unusable.

    邀请信的 `expires_at` 与通知邮件的 `occurred_at`（设计闸门 #559 v2 §2「渲染」）都经它格式化。

    ⚠️ **只用 payload 里的值，不读当前配置、不写相对时长**（设计闸门 #368 v12 §2）：
    邀请信的到期时刻与令牌行的 `expires_at` 是同一个值（不带时区的 UTC、整秒），
    outbox 重试或有效期配置改动之后，信里的到期时刻仍与令牌真实的到期时刻一致。
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    utc = moment.astimezone(dt.UTC)
    local = moment.astimezone(_MALAYSIA)
    return f"{local:%Y-%m-%d %H:%M} Malaysia time, UTC+8 ({utc:%Y-%m-%d %H:%M} UTC)"


def _render_portal_invitation(
    settings: Settings, payload: dict[str, object]
) -> OutboundMessage | None:
    """Build the portal invitation message, or None when we cannot (which counts as a failure)."""
    base = settings.frontend_base_url.strip().rstrip("/")
    if not base:
        # 与重置邮件同一处理：拼不出可点的链接就不发。
        # 客户的账号是 `INVITED`、没有可用密码，一封点不动的邀请信等于一条死路。
        logger.error("BILLING_FRONTEND_BASE_URL is not configured; cannot build an invitation link")
        return None

    to = str(payload.get("to") or "")
    token = str(payload.get("token") or "")
    deadline = _malaysia_time(payload.get("expires_at"))
    if not to or not token or deadline is None:
        logger.error("A portal invitation outbox row is missing its recipient, token or expiry")
        return None

    # 路径与参数名由前端 `routes/paths.ts` 登记
    # （`acceptInvitation`、`ACCEPT_INVITATION_TOKEN_PARAM`），
    # 由 tests/backend/test_invitation_link.py 机械比对。
    link = f"{base}/accept-invitation?token={quote(token, safe='')}"
    return OutboundMessage(
        channel=Channel.EMAIL,
        recipient=to,
        template=TEMPLATE_PORTAL_INVITATION,
        params={"link": link, "deadline": deadline},
    )


# --- 通知邮件（设计闸门 #559 v2 §2「新事件类型」「渲染」，AIH-TASK-152） ---------------------

EVENT_NOTIFICATION_EMAIL: Final = "NOTIFICATION_EMAIL_REQUESTED"
# `aggregate_id` 是那条通知的 `public_id`（设计 §2）。
AGGREGATE_NOTIFICATION: Final = "notification"

# payload 的键恰好这 6 个（设计 §2 payload 表），多一个少一个都不发。
# 订阅通知（设计闸门 #952 v9 §2.6，AIH-TASK-320）在这 6 个之外：说某一个项目的六种多一个
# `project_name`（写邮件行时的快照，空白已压好）；低余额邮件在客户有启用的项目已公布有额度时多一个
# `has_allowance: true`，没有这个键的照旧渲染。其他类型的 payload 与改动前逐字相同。
_NOTIFICATION_EMAIL_KEYS: Final = frozenset(
    {"to", "company_name", "notification_type", "balance", "threshold", "occurred_at"}
)
_PROJECT_NAME_KEY: Final = "project_name"
_HAS_ALLOWANCE_KEY: Final = "has_allowance"
_PROJECT_TYPES: Final = frozenset(kind.value for kind in PROJECT_NOTIFICATION_TYPES)
_NOTIFICATION_TEMPLATES: Final = {
    NotificationType.LOW_BALANCE.value: TEMPLATE_NOTIFICATION_LOW_BALANCE,
    NotificationType.SUSPENDED.value: TEMPLATE_NOTIFICATION_SUSPENDED,
    NotificationType.REACTIVATED.value: TEMPLATE_NOTIFICATION_REACTIVATED,
    NotificationType.ALLOWANCE_WARNING.value: TEMPLATE_NOTIFICATION_ALLOWANCE_WARNING,
    NotificationType.ALLOWANCE_EXHAUSTED.value: TEMPLATE_NOTIFICATION_ALLOWANCE_EXHAUSTED,
    NotificationType.ALLOWANCE_RESTORED.value: TEMPLATE_NOTIFICATION_ALLOWANCE_RESTORED,
    NotificationType.SUBSCRIPTION_PAYMENT_DUE.value: TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAYMENT_DUE,
    NotificationType.SUBSCRIPTION_PAST_DUE.value: TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAST_DUE,
    NotificationType.SUBSCRIPTION_ENDED.value: TEMPLATE_NOTIFICATION_SUBSCRIPTION_ENDED,
    NotificationType.SUSPENDED_PARTIAL.value: TEMPLATE_NOTIFICATION_SUSPENDED_PARTIAL,
    NotificationType.REACTIVATED_PARTIAL.value: TEMPLATE_NOTIFICATION_REACTIVATED_PARTIAL,
}
# 按余额是否大于 0 分两种说法的类型（设计 §2.6）。
_BY_BALANCE_TYPES: Final = frozenset(
    {
        NotificationType.ALLOWANCE_EXHAUSTED.value,
        NotificationType.SUBSCRIPTION_PAST_DUE.value,
        NotificationType.SUBSCRIPTION_ENDED.value,
    }
)
# 三种旧类型的信写发生时刻；新类型除余额外不写金额与日期（设计 §2.6）。
_DATED_TYPES: Final = frozenset(
    {
        NotificationType.LOW_BALANCE.value,
        NotificationType.SUSPENDED.value,
        NotificationType.REACTIVATED.value,
    }
)
_CENT: Final = Decimal("0.01")


def project_name_snapshot(name: str) -> str:
    """A project name as it goes into an email: runs of whitespace and newlines become one
    space, none at either end (设计闸门 #952 v9 §2.6「写邮件 payload 时压好」)."""
    return " ".join(name.split())


def _display_money(value: Decimal) -> str:
    """An amount as shown to the customer: 2 decimals, HALF_UP, thousands separators.

    ⚠️ 先 `quantize(ROUND_HALF_UP)` 再格式化：`Decimal.__format__` 按上下文舍入，
    默认是 `ROUND_HALF_EVEN`，`"0.125"` 会显示成 `0.12`（spec §80，与门户
    `formatAmountRounded(amount, 2)` 同一规则）。量化结果为 0 时去掉符号，不显示 `-0.00`。
    只显示，不经 float，不改任何持久值。
    """
    rounded = value.quantize(_CENT, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = abs(rounded)
    return f"{rounded:,.2f}"


def _render_notification_email(
    settings: Settings, payload: dict[str, object]
) -> OutboundMessage | None:
    """Build a notification email (one template per notification type), or None when we cannot
    (which counts as a failure).

    ⚠️ 日志是固定文本，**不带任何 payload 值**（收件人、公司名、项目名称、金额，设计 §6）。
    """
    base = settings.frontend_base_url.strip().rstrip("/")
    if not base:
        # 与重置信、邀请信同一判定：拼不出可点的链接就不发。
        logger.error("BILLING_FRONTEND_BASE_URL is not configured; cannot build a wallet link")
        return None

    notification_type = payload.get("notification_type")
    if not isinstance(notification_type, str) or notification_type not in _NOTIFICATION_TEMPLATES:
        logger.error("A notification email outbox row has an unknown notification type")
        return None

    expected = set(_NOTIFICATION_EMAIL_KEYS)
    if notification_type in _PROJECT_TYPES:
        expected.add(_PROJECT_NAME_KEY)
    if notification_type == NotificationType.LOW_BALANCE.value and _HAS_ALLOWANCE_KEY in payload:
        expected.add(_HAS_ALLOWANCE_KEY)
    if set(payload) != expected:
        logger.error("A notification email outbox row does not have the expected payload keys")
        return None

    to = payload["to"]
    # 列已经 `EmailStr` 校验；这一条只是不把 payload 原样塞进信头。
    if not isinstance(to, str) or not to or "\r" in to or "\n" in to:
        logger.error("A notification email outbox row has an unusable recipient")
        return None

    company_name = payload["company_name"]
    if not isinstance(company_name, str) or not company_name:
        logger.error("A notification email outbox row has an unusable company name")
        return None

    balance = parse_money(payload["balance"])
    if balance is None:
        logger.error("A notification email outbox row has an invalid balance")
        return None

    params = {"company_name": company_name, "balance": _display_money(balance)}
    template = _NOTIFICATION_TEMPLATES[notification_type]
    if notification_type in _PROJECT_TYPES:
        project_name = payload[_PROJECT_NAME_KEY]
        # 写入方已压好空白；没压好的（或空的）不是它写的行。
        if (
            not isinstance(project_name, str)
            or not project_name
            or project_name != project_name_snapshot(project_name)
        ):
            logger.error("A notification email outbox row has an unusable project name")
            return None
        params["project_name"] = project_name
    if notification_type in _BY_BALANCE_TYPES:
        # 看原始余额，不看显示值：0.004 显示成 0.00，仍是大于 0。
        params[BALANCE_STATE] = BALANCE_POSITIVE if balance > 0 else BALANCE_NOT_POSITIVE
    if _HAS_ALLOWANCE_KEY in payload:
        if payload[_HAS_ALLOWANCE_KEY] is not True:
            logger.error("A notification email outbox row has an invalid allowance flag")
            return None
        template = TEMPLATE_NOTIFICATION_LOW_BALANCE_ALLOWANCE

    if notification_type == NotificationType.LOW_BALANCE.value:
        threshold = parse_money(payload["threshold"], non_negative=True)
        if threshold is None:
            logger.error("A notification email outbox row has an invalid threshold")
            return None
        params["threshold"] = _display_money(threshold)
    elif payload["threshold"] is not None:
        logger.error("A notification email outbox row has a threshold it should not have")
        return None

    occurred_at = _malaysia_time(payload["occurred_at"])
    if occurred_at is None:
        logger.error("A notification email outbox row has an unreadable occurred_at")
        return None

    # 路径由前端 `routes/paths.ts` 的 `portalWallet` 登记，
    # 由 tests/backend/test_notification_email.py 机械比对。钱包页要登录，不带查询参数。
    # 新类型的时刻照样校验，但不写进信里。
    if notification_type in _DATED_TYPES:
        params["occurred_at"] = occurred_at
    params["link"] = f"{base}/portal/wallet"
    return OutboundMessage(channel=Channel.EMAIL, recipient=to, template=template, params=params)


# --- 付款邮件（设计闸门 #589 v2 §2「付款邮件」，AIH-TASK-198） ------------------------------------

# payload 的键恰好这 6 个，由 app/services/receipts.py 的 `issue_receipt` 写入；多一个少一个都不发。
_RECEIPT_EMAIL_KEYS: Final = frozenset(
    {"to", "company_name", "receipt_number", "amount", "paid_at", "payment_id"}
)
_RECEIPT_NUMBER: Final = re.compile(r"ACV-AIR-[0-9]{4}-[0-9]{6}")
_PAYMENT_PUBLIC_ID: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _render_receipt_email(settings: Settings, payload: dict[str, object]) -> OutboundMessage | None:
    """Build the payment received email, or None when we cannot (which counts as a failure).

    ⚠️ 日志是固定文本，**不带任何 payload 值**（收件人、公司名、收据号、金额，设计 §6）。
    """
    base = settings.frontend_base_url.strip().rstrip("/")
    if not base:
        # 与其他邮件同一判定：拼不出可点的链接就不发。
        logger.error("BILLING_FRONTEND_BASE_URL is not configured; cannot build a payment link")
        return None

    if set(payload) != _RECEIPT_EMAIL_KEYS:
        logger.error("A payment receipt email outbox row does not have the expected payload keys")
        return None

    to = payload["to"]
    if not isinstance(to, str) or not to or "\r" in to or "\n" in to:
        logger.error("A payment receipt email outbox row has an unusable recipient")
        return None

    company_name = payload["company_name"]
    if not isinstance(company_name, str) or not company_name:
        logger.error("A payment receipt email outbox row has an unusable company name")
        return None

    receipt_number = payload["receipt_number"]
    if not isinstance(receipt_number, str) or _RECEIPT_NUMBER.fullmatch(receipt_number) is None:
        logger.error("A payment receipt email outbox row has an invalid receipt number")
        return None

    amount = parse_money(payload["amount"])
    if amount is None or amount <= 0:
        logger.error("A payment receipt email outbox row has an invalid amount")
        return None

    paid_at = _malaysia_time(payload["paid_at"])
    if paid_at is None:
        logger.error("A payment receipt email outbox row has an unreadable paid_at")
        return None

    payment_id = payload["payment_id"]
    if not isinstance(payment_id, str) or _PAYMENT_PUBLIC_ID.fullmatch(payment_id) is None:
        logger.error("A payment receipt email outbox row has an invalid payment id")
        return None

    # 路径由前端 `routes/paths.ts` 的 `portalPaymentResult` 登记（C 的付款结果页，要登录、
    # 不带查询参数），由 tests/backend/test_receipt_email.py 机械比对。
    return OutboundMessage(
        channel=Channel.EMAIL,
        recipient=to,
        template=TEMPLATE_PAYMENT_RECEIPT,
        params={
            "amount": _display_money(amount),
            "company_name": company_name,
            "paid_at": paid_at,
            "receipt_number": receipt_number,
            "link": f"{base}/portal/payments/{payment_id}",
        },
    )


# --- 密码已修改通知（设计闸门 #751 v3 §2「改密通知」，I5） ---------------------------------------

# payload 的键恰好这 2 个（设计 §2），由重置成功的同一事务写入（I6）；多一个少一个都不发。
_PASSWORD_CHANGED_KEYS: Final = frozenset({"to", "changed_at"})


def _render_password_changed(
    settings: Settings, payload: dict[str, object]
) -> OutboundMessage | None:
    """Build the password changed email, or None when we cannot (which counts as a failure).

    ⚠️ 日志是固定文本，**不带任何 payload 值**（收件人、时刻，设计 §6）。
    """
    base = settings.frontend_base_url.strip().rstrip("/")
    if not base:
        # 与其他邮件同一判定：拼不出可点的链接就不发。
        logger.error(
            "BILLING_FRONTEND_BASE_URL is not configured; cannot build a forgot password link"
        )
        return None

    if set(payload) != _PASSWORD_CHANGED_KEYS:
        logger.error("A password changed email outbox row does not have the expected payload keys")
        return None

    to = payload["to"]
    if not isinstance(to, str) or not to or "\r" in to or "\n" in to:
        logger.error("A password changed email outbox row has an unusable recipient")
        return None

    changed_at = _malaysia_time(payload["changed_at"])
    if changed_at is None:
        logger.error("A password changed email outbox row has an unreadable changed_at")
        return None

    # 路径由前端 `routes/paths.ts` 的 `forgotPassword` 登记（在 `RequireAuth` 之外，
    # 不登录也能打开），由 tests/backend/test_password_reset_link.py 机械比对。不带查询参数。
    return OutboundMessage(
        channel=Channel.EMAIL,
        recipient=to,
        template=TEMPLATE_PASSWORD_CHANGED,
        params={"changed_at": changed_at, "link": f"{base}/forgot-password"},
    )


# event_type → 渲染函数。渲染函数只组装模板参数，正文在 app/core/email_templates.py。
#
# ⚠️ 认不出来的事件类型走**普通失败**（重试，最终进死信），不是立刻死信。
# 因为最可能的原因是**滚动更新的时间差**：API 已经在写新事件，worker 镜像还是
# 旧的。这种行在 worker 更新后就能正常投出去 —— 立刻判死信等于把它们永久丢掉，
# 而它们本来只需要等几分钟。重试上限兜住了「真的没人认识它」那种情况。
#
# ⚠️ `recover` 只重投有处理器的类型（`handled_event_types()`，设计闸门 #88 §2）。
# 仍没有处理器的类型（`tenant.account_status_changed`、`tenant.billing_mode_changed`）
# 以 PENDING 持久躺在库里，等以后的任务加上处理器再接手，
# 不会被反复重投、退避成死信（INV-14）。
#
# 门户邀请（AIH-TASK-094）登记之后，恢复扫描才会领
# `PORTAL_INVITATION_REQUESTED` 行；在那之前它们以 PENDING 躺在库里，等的就是这一行。
#
# `NOTIFICATION_EMAIL_REQUESTED`（通知邮件，设计闸门 #559 v2）的生产者是下面的
# `_settle_notification`（AIH-TASK-153：插入通知的同一事务里写这一行）。
#
# `PAYMENT_RECEIPT_EMAIL_REQUESTED`（付款邮件，设计闸门 #589 v2）的生产者是
# app/services/receipts.py 的 `issue_receipt`（开具收据的同一事务里写这一行）。
#
# `PASSWORD_CHANGED_EMAIL_REQUESTED`（改密通知，设计闸门 #751 v3）的生产者由 I6 接入：
# app/services/password_reset.py 的 `reset_password` 在重置成功的同一事务里写这一行。
# 渲染先于生产者登记（I5），所以 I6 上线时第一行就有人投。
_RENDERERS = {
    EVENT_PASSWORD_RESET: _render_password_reset,
    EVENT_PORTAL_INVITATION: _render_portal_invitation,
    EVENT_NOTIFICATION_EMAIL: _render_notification_email,
    EVENT_RECEIPT_EMAIL: _render_receipt_email,
    EVENT_PASSWORD_CHANGED: _render_password_changed,
}

# 通知类事件（设计闸门 #471 v7 §2「投递」）：不调 SMTP、不需要前端基址，
# 规则在 app/services/notifications.py。`tenant.subscription_changed`（设计闸门 #952 v9 §2.6）
# 的生产者是 app/services/subscription_events.py 的 `add_subscription_changed`。
NOTIFICATION_EVENTS: Final = frozenset(
    {EVENT_LOW_BALANCE, EVENT_BILLING_STATUS_CHANGED, EVENT_SUBSCRIPTION_CHANGED}
)


def handled_event_types() -> list[str]:
    """Every event type with a handler: the email ones and the notification ones.

    ⚠️ `recover` 的扫描与 `alerts.outbox_backlog` 的计数用这同一份名单：
    两处各自维护时，一边加了类型另一边忘了，就是「投了却不报积压」或「报积压却没人投」。
    """
    return sorted(set(_RENDERERS) | NOTIFICATION_EVENTS)


@dataclass(frozen=True)
class _Claim:
    """What `deliver` read from the row before claiming it, and the attempt it claimed."""

    outbox_id: int
    # 本次领取写入的 `attempt_count`：结算的前置条件，只有当前领取者能结算这一行。
    attempt: int
    event_type: str
    aggregate_type: str
    aggregate_id: str
    payload_json: str | None
    created_at: dt.datetime


@shared_task(name="app.tasks.outbox.deliver")
def deliver(outbox_id: int) -> str:
    """Deliver one outbox row. Returns what happened, for the logs."""
    settings = get_settings()
    factory = _session_factory()
    now = utc_now()

    with factory() as session:
        row = session.get(DomainOutbox, outbox_id)
        if row is None:
            # 行被删了（或者根本没提交）。不是错误：恢复任务会处理真正该处理的行。
            return "missing"
        if row.status is not OutboxStatus.PENDING:
            return "already-settled"

        attempt = row.attempt_count + 1
        event_type = row.event_type
        raw_payload = row.payload_json
        claim = _Claim(
            outbox_id=outbox_id,
            attempt=attempt,
            event_type=event_type,
            aggregate_type=row.aggregate_type,
            aggregate_id=row.aggregate_id,
            payload_json=raw_payload,
            created_at=row.created_at,
        )

        # ⚠️ 领取 = 一条带完整前置条件的 UPDATE。`attempt_count` 同时充当乐观锁：
        # 两个 worker 同时被触发时，只有一个的受影响行数是 1。
        #
        # ⚠️ 领取的同时就把 `next_retry_at` 推后。这样「worker 崩在发信中途」
        # 的后果只是这一行晚几分钟重投 —— 不需要任何「卡在 PROCESSING 超过 N
        # 分钟就放回去」的清扫逻辑，也就不会有那种逻辑写错时的永久卡死。
        claimed = session.execute(
            update(DomainOutbox)
            .where(
                DomainOutbox.id == outbox_id,
                DomainOutbox.status == OutboxStatus.PENDING,
                DomainOutbox.next_retry_at <= now,
                DomainOutbox.attempt_count == row.attempt_count,
            )
            .values(
                attempt_count=attempt,
                next_retry_at=now + dt.timedelta(seconds=_backoff_seconds(settings, attempt)),
            )
        )
        if int(claimed.rowcount) != 1:
            # 还没到重试时刻，或者被另一个 worker 抢走了。
            return "not-claimed"
        session.commit()

    if event_type in NOTIFICATION_EVENTS:
        return _deliver_notification(factory, settings, claim)

    sent = _attempt_send(settings, event_type=event_type, raw_payload=raw_payload)

    if sent:
        # ⚠️ 连同 payload 一起清空：密码重置的 payload 里是**令牌明文**，
        # 而这一行是长期保留的。它的用途在投递完成的这一瞬就结束了。
        # 受影响 0 行（已被更晚的一次领取接手）时由那一方结算；信已经发出，仍是 sent。
        _settle(factory, claim, status=OutboxStatus.SENT)
        return "sent"

    if attempt >= settings.outbox_max_attempts:
        if not _settle(factory, claim, status=OutboxStatus.FAILED):
            # 这一行已被更晚的一次领取接手（或已结算）：由那一方结算，这里不记 error。
            return "superseded"
        # ⚠️ **error 级别**：没有别人会再碰这一行了，只能靠人。
        logger.error(
            "Giving up on an outbox row after repeated failures",
            extra={"outbox_id": outbox_id, "event_type": event_type, "attempts": attempt},
        )
        return "dead-lettered"

    logger.warning(
        "Outbox delivery failed; it will be retried",
        extra={"outbox_id": outbox_id, "event_type": event_type, "attempt": attempt},
    )
    return "retry-later"


def _settle(factory: sessionmaker[Session], claim: _Claim, *, status: OutboxStatus) -> bool:
    """Close out one email row, only if this claim is still the current one. True if it did.

    前置条件是 `status == PENDING` 且 `attempt_count == claim.attempt`：重复结算无害，
    而且**只有当前领取者能结算**。这补上设计闸门 #471 v7 §10 记下的缺口
    （设计闸门 #559 v2 §2「邮件类结算带上领取次数」）：旧领取者停顿期间行被更晚的一次领取接手时，
    它的结算受影响 0 行，不会把新领取者正在投的行置为 `FAILED` 或 `SENT`。
    对密码重置、门户邀请与通知邮件同样生效；单个领取者时行为不变。

    ⚠️ `payload_json` 一律置空 —— 无论成功还是死信。密码重置的 payload 里是
    令牌明文，而死信那一行同样是长期保留的：投不出去不等于那把钥匙就该一直留着。
    """
    with factory() as session:
        result = session.execute(
            update(DomainOutbox)
            .where(
                DomainOutbox.id == claim.outbox_id,
                DomainOutbox.status == OutboxStatus.PENDING,
                DomainOutbox.attempt_count == claim.attempt,
            )
            .values(status=status, processed_at=utc_now(), payload_json=None)
        )
        session.commit()
        return int(result.rowcount) == 1


def _attempt_send(settings: Settings, *, event_type: str, raw_payload: str | None) -> bool:
    """Render and hand off one message. **Never raises** — failure is a False."""
    renderer = _RENDERERS.get(event_type)
    if renderer is None:
        logger.error("No renderer for this outbox event type", extra={"event_type": event_type})
        return False
    try:
        payload = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError:
        logger.error("An outbox row has unreadable payload JSON", exc_info=True)
        return False
    if not isinstance(payload, dict):
        logger.error("An outbox payload is not an object")
        return False

    message = renderer(settings, payload)
    if message is None:
        return False
    return build_adapter(message.channel, settings).send(message).accepted


# --- 通知类事件（设计闸门 #471 v7 §2「投递」、§4、§5） ------------------------------------
#
# ⚠️ 日志只带 `outbox_id`、`event_type` 与尝试次数（设计 §6）：
# 不带余额、阈值、租户标识，也不带 exc_info —— 数据库异常的消息里有绑定参数。
# 排查看 `domain_outbox` 里保留的 payload。


def _now() -> dt.datetime:
    """`utc_now()` truncated to whole seconds, as in app/services/account_status.py."""
    return utc_now().replace(microsecond=0)


def _deliver_notification(factory: sessionmaker[Session], settings: Settings, claim: _Claim) -> str:
    """Settle one claimed notification row. **Never raises** — the return value says what
    happened."""
    try:
        settled = _settle_notification(factory, claim)
    except Exception:
        # 事务已随会话关闭回滚：行仍 PENDING，没有通知行。
        settled = None
    if settled is not None:
        return settled

    if claim.attempt < settings.outbox_max_attempts:
        logger.warning(
            "Outbox notification failed; it will be retried",
            extra={
                "outbox_id": claim.outbox_id,
                "event_type": claim.event_type,
                "attempt": claim.attempt,
            },
        )
        return "retry-later"

    try:
        dead = _dead_letter_notification(factory, claim)
    except Exception:
        logger.error(
            "Could not dead-letter an outbox notification; it will be retried",
            extra={
                "outbox_id": claim.outbox_id,
                "event_type": claim.event_type,
                "attempts": claim.attempt,
            },
        )
        return "retry-later"
    if not dead:
        # 这一行已被更晚的一次领取接手（或已结算）：由那一方结算，这里不记 error。
        return "superseded"
    # ⚠️ **error 级别**：没有别人会再碰这一行了，只能靠人。payload 保留着供排查。
    logger.error(
        "Giving up on an outbox notification after repeated failures",
        extra={
            "outbox_id": claim.outbox_id,
            "event_type": claim.event_type,
            "attempts": claim.attempt,
        },
    )
    return "dead-lettered"


def _settle_notification(factory: sessionmaker[Session], claim: _Claim) -> str | None:
    """One transaction: settle the row as SENT, insert its notification and that
    notification's email row (INV-13).

    返回值：
    - `notified`：插入了一条通知与它的邮件行；
    - `no-notification`：规则判不出通知，行照常 SENT；
    - `already-settled`：结算 UPDATE 受影响行数不是 1
      （另一个 worker 已结算，或这一行已被更晚的一次领取接手）；
    - None：payload 无效、租户查不到、订阅通知的项目不属于这个租户，已回滚，由调用方走失败分支。

    事务内的异常照常抛出，会话关闭时回滚。
    """
    now = _now()
    with factory() as session:
        settled = session.execute(
            update(DomainOutbox)
            .where(
                DomainOutbox.id == claim.outbox_id,
                DomainOutbox.status == OutboxStatus.PENDING,
                DomainOutbox.attempt_count == claim.attempt,
            )
            # ⚠️ 不清空 payload：通知类 payload 只有余额、阈值、状态与流水 `public_id`，
            # 不含令牌或个人数据，留着供排查（设计 §2）。
            .values(status=OutboxStatus.SENT, processed_at=now)
        )
        if int(settled.rowcount) != 1:
            session.rollback()
            return "already-settled"

        coverage = AllowanceCoverage.NONE
        if claim.event_type == EVENT_BILLING_STATUS_CHANGED:
            coverage = _allowance_coverage(session, claim)
        outcome = notification_for(
            event_type=claim.event_type,
            aggregate_type=claim.aggregate_type,
            payload_json=claim.payload_json,
            created_at=claim.created_at,
            allowance_coverage=coverage,
        )
        if isinstance(outcome, InvalidPayload):
            session.rollback()
            return None
        if not isinstance(outcome, NotificationDraft):
            session.commit()
            return "no-notification"

        # 收件人与公司名是结算时的快照（设计闸门 #559 v2 §2「payload」），与租户 id 同一条 SELECT。
        tenant = session.execute(
            select(Tenant.id, Tenant.email, Tenant.company_name).where(
                Tenant.public_id == claim.aggregate_id
            )
        ).one_or_none()
        if tenant is None:
            # 租户从不删除，不应发生；与 payload 无效同样处理。
            session.rollback()
            return None
        project_id = None
        project_name = None
        if outcome.project_public_id is not None:
            # 只认这个租户的项目（INV-8）：别的租户的项目与不存在的一样，按 payload 无效处理。
            # 项目名称是结算时的快照（设计闸门 #952 v9 §2.6），与项目 id 同一条 SELECT。
            project = session.execute(
                select(Project.id, Project.name).where(
                    Project.public_id == outcome.project_public_id,
                    Project.tenant_id == tenant.id,
                )
            ).one_or_none()
            if project is None:
                session.rollback()
                return None
            project_id = int(project.id)
            project_name = project_name_snapshot(project.name)
        has_allowance = False
        if outcome.notification_type is NotificationType.LOW_BALANCE:
            # 结算这条事件时读（设计 §2.6）：只有低余额邮件看它。
            has_allowance = subscription_repository.has_enabled_allowance(session, int(tenant.id))
        notification_id = _insert_notification(
            session,
            claim=claim,
            tenant_id=int(tenant.id),
            project_id=project_id,
            draft=outcome,
            now=now,
        )
        # 每种通知类型都有模板（AIH-TASK-320）：一条通知恰好一行邮件行。
        _insert_notification_email(
            session,
            notification_id=notification_id,
            to=tenant.email,
            company_name=tenant.company_name,
            project_name=project_name,
            has_allowance=has_allowance,
            draft=outcome,
            now=now,
        )
        session.commit()
        return "notified"


def _allowance_coverage(session: Session, claim: _Claim) -> AllowanceCoverage:
    """How many enabled projects had an allowance just before this billing status event
    (设计闸门 #952 v9 §2.6「通知怎么判定」).

    在结算事务里普通读：每个启用的项目取额度变化历史里版本**小于** v 的最后一行。payload 没有
    `status_version` 的旧行按没有额度处理；有这个键但不是正整数、payload 读不出、租户查不到，
    这里一律给 NONE，由规则与后面的租户查找判无效。
    """
    try:
        payload = json.loads(claim.payload_json) if claim.payload_json else None
    except (ValueError, RecursionError):
        return AllowanceCoverage.NONE
    if not isinstance(payload, dict):
        return AllowanceCoverage.NONE
    version = payload.get("status_version")
    if not is_status_version(version):
        return AllowanceCoverage.NONE
    tenant_id = session.execute(
        select(Tenant.id).where(Tenant.public_id == claim.aggregate_id)
    ).scalar_one_or_none()
    if tenant_id is None:
        return AllowanceCoverage.NONE
    projects = subscription_repository.allowance_before_version(
        session, int(tenant_id), int(version)
    )
    if projects and all(projects):
        return AllowanceCoverage.ALL
    if any(projects):
        return AllowanceCoverage.SOME
    return AllowanceCoverage.NONE


def _insert_notification(
    session: Session,
    *,
    claim: _Claim,
    tenant_id: int,
    project_id: int | None,
    draft: NotificationDraft,
    now: dt.datetime,
) -> str:
    """Add the notification row in the settling transaction; return its `public_id`.
    `source_outbox_id` is unique: the database's own guarantee of one notification per outbox
    row."""
    public_id = str(uuid.uuid4())
    session.add(
        Notification(
            public_id=public_id,
            tenant_id=tenant_id,
            notification_type=draft.notification_type,
            project_id=project_id,
            source_outbox_id=claim.outbox_id,
            balance=draft.balance,
            threshold=draft.threshold,
            occurred_at=draft.occurred_at,
            created_at=now,
        )
    )
    session.flush()
    return public_id


def _payload_money(value: Decimal) -> str:
    """Exactly 8 decimals, fixed point (设计闸门 #559 v2 §2 payload 表「balance」)."""
    return format(quantize_money(value), "f")


def _insert_notification_email(
    session: Session,
    *,
    notification_id: str,
    to: str,
    company_name: str,
    project_name: str | None,
    has_allowance: bool,
    draft: NotificationDraft,
    now: dt.datetime,
) -> None:
    """Add the email row for this notification in the same transaction (设计闸门 #559 v2 §2
    「写邮件 outbox 行」).

    只在插入了通知行之后调用：一条通知类 outbox 行 → 最多一条通知（`source_outbox_id` 唯一）
    → 最多一行邮件行。⚠️ 不 `delay()`：与通知类事件一样只靠 `recover` 触发。

    `project_name` 只有说某一个项目的六种有（已压好空白）；`has_allowance` 只对低余额写，
    且只在为真时写键（设计闸门 #952 v9 §2.6）。其他情况 payload 与改动前逐字相同。
    """
    payload: dict[str, object] = {
        "to": to,
        "company_name": company_name,
        "notification_type": draft.notification_type.value,
        "balance": _payload_money(draft.balance),
        "threshold": None if draft.threshold is None else _payload_money(draft.threshold),
        "occurred_at": draft.occurred_at.isoformat(),
    }
    if project_name is not None:
        payload[_PROJECT_NAME_KEY] = project_name
    if has_allowance and draft.notification_type is NotificationType.LOW_BALANCE:
        payload[_HAS_ALLOWANCE_KEY] = True
    session.add(
        DomainOutbox(
            event_type=EVENT_NOTIFICATION_EMAIL,
            aggregate_type=AGGREGATE_NOTIFICATION,
            aggregate_id=notification_id,
            payload_json=json.dumps(payload, sort_keys=True),
            status=OutboxStatus.PENDING,
            attempt_count=0,
            next_retry_at=now,
            created_at=now,
        )
    )
    session.flush()


def _dead_letter_notification(factory: sessionmaker[Session], claim: _Claim) -> bool:
    """FAILED, only if this claim is still the current one. Keeps the payload.

    ⚠️ 与成功结算一样带 `attempt_count = :attempt`：
    旧领取者停顿期间行被更晚的一次领取接手时，它的死信结算受影响 0 行，
    不会把新领取者正在处理的行置为 FAILED（设计 §4「串行化」）。
    """
    with factory() as session:
        result = session.execute(
            update(DomainOutbox)
            .where(
                DomainOutbox.id == claim.outbox_id,
                DomainOutbox.status == OutboxStatus.PENDING,
                DomainOutbox.attempt_count == claim.attempt,
            )
            .values(status=OutboxStatus.FAILED, processed_at=_now())
        )
        session.commit()
        return int(result.rowcount) == 1


@shared_task(name="app.tasks.outbox.recover")
def recover() -> int:
    """Re-trigger every due row. **This is the Invariant 14 half.**

    ⚠️ 没有这个周期任务，「Redis 被清空」或者「worker 在 `delay()` 之后、投递
    之前挂掉」都会让那些行**永远躺在库里**：状态是 PENDING、谁也不会再看它们
    一眼，而用户那边的表现只是「没收到信」。

    ⚠️ 只捡有处理器的事件类型（`handled_event_types()`：邮件类与通知类）。没有处理器的行
    重投了也只会失败、退避，最后成为死信 —— 而它们本来只是在等以后的任务来处理
    （见 `_RENDERERS` 上方的注释）。

    返回重新触发了多少行（给日志与将来的积压告警用，T0.9）。
    """
    settings = get_settings()
    now = utc_now()
    with _session_factory()() as session:
        due = (
            session.execute(
                select(DomainOutbox.id)
                .where(
                    DomainOutbox.status == OutboxStatus.PENDING,
                    DomainOutbox.next_retry_at <= now,
                    DomainOutbox.event_type.in_(handled_event_types()),
                )
                .order_by(DomainOutbox.id)
                .limit(settings.outbox_recovery_batch)
            )
            .scalars()
            .all()
        )

    for outbox_id in due:
        deliver.delay(outbox_id)
    if due:
        logger.info("Re-queued due outbox rows", extra={"count": len(due)})
    return len(due)


__all__ = [
    "EVENT_NOTIFICATION_EMAIL",
    "NOTIFICATION_EVENTS",
    "deliver",
    "handled_event_types",
    "recover",
]
