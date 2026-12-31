"""Email templates (ADR-0009 第 2 节; spec §47).

**只用标准库**（`string.Template`），不加依赖。每个模板是标题、正文与一组必需参数；
渲染只做占位符替换，链接与到期时刻怎么拼由调用方决定（app/tasks/outbox.py）。

⚠️ **只有英文**（Kelvin 2026-11-03 定）：不加语言字段，要双语时再加。

⚠️ 以后新增一类邮件 = **在这里加一个模板**，不在 outbox 里拼字符串 ——
ADR-0009 记着 `rs-roof-pms` 没有模板层是缺点，第二类邮件出现之前先抽出来，正是为此。

两个现有模板的标题与正文从改动前的 app/tasks/outbox.py 逐字搬来，只把链接与到期时刻
换成占位符；tests/backend/test_notification_adapter.py 逐字钉住渲染结果。

**订阅通知**（设计闸门 #952 v9 §2.6「通知的类型与存储」，AIH-TASK-320）：八种新通知各一个模板。
`ALLOWANCE_EXHAUSTED`、`SUBSCRIPTION_PAST_DUE`、`SUBSCRIPTION_ENDED` 按余额是否大于 0 分两种说法：
正文是一张以 `balance_state` 参数为键的表，两种说法共用标题与参数。项目名称只在正文里；
除余额外不写金额与日期，也不写成本、毛利、管理员原因与内部编号（§6）。
低余额邮件给有项目已公布有额度的客户另有一个模板，比原来的多一句，其余逐字相同。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from string import Template
from typing import Final

TEMPLATE_PASSWORD_RESET: Final = "password_reset"
TEMPLATE_PORTAL_INVITATION: Final = "portal_invitation"
# 低余额、停机、复机通知邮件（设计闸门 #559 v2 §2「模板」，AIH-TASK-152）。
TEMPLATE_NOTIFICATION_LOW_BALANCE: Final = "notification_low_balance"
TEMPLATE_NOTIFICATION_SUSPENDED: Final = "notification_suspended"
TEMPLATE_NOTIFICATION_REACTIVATED: Final = "notification_reactivated"
# 付款邮件（设计闸门 #589 v2 §2「付款邮件」，AIH-TASK-198）。
TEMPLATE_PAYMENT_RECEIPT: Final = "payment_receipt"
# 密码已修改通知（设计闸门 #751 v3 §2「改密通知」，I5）。
TEMPLATE_PASSWORD_CHANGED: Final = "password_changed"
# 订阅通知邮件（设计闸门 #952 v9 §2.6，AIH-TASK-320）。
TEMPLATE_NOTIFICATION_LOW_BALANCE_ALLOWANCE: Final = "notification_low_balance_allowance"
TEMPLATE_NOTIFICATION_ALLOWANCE_WARNING: Final = "notification_allowance_warning"
TEMPLATE_NOTIFICATION_ALLOWANCE_EXHAUSTED: Final = "notification_allowance_exhausted"
TEMPLATE_NOTIFICATION_ALLOWANCE_RESTORED: Final = "notification_allowance_restored"
TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAYMENT_DUE: Final = "notification_subscription_payment_due"
TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAST_DUE: Final = "notification_subscription_past_due"
TEMPLATE_NOTIFICATION_SUBSCRIPTION_ENDED: Final = "notification_subscription_ended"
TEMPLATE_NOTIFICATION_SUSPENDED_PARTIAL: Final = "notification_suspended_partial"
TEMPLATE_NOTIFICATION_REACTIVATED_PARTIAL: Final = "notification_reactivated_partial"

# 分两种说法的模板用这个参数选正文：余额大于 0（之后从钱包扣）与不大于 0（AI 已停，请充值）。
BALANCE_STATE: Final = "balance_state"
BALANCE_POSITIVE: Final = "positive"
BALANCE_NOT_POSITIVE: Final = "not_positive"


@dataclass(frozen=True)
class RenderedEmail:
    """A template filled in: what goes into `OutgoingEmail` besides the recipient."""

    subject: str
    body: str


@dataclass(frozen=True)
class _EmailTemplate:
    subject: str
    # 一个正文，或以 `balance_state` 参数的取值为键的几个正文（标题与参数相同）。
    body: Template | Mapping[str, Template]
    required: frozenset[str]


# 三种「之后从钱包扣 / AI 已停」的说法共用的两段
# （设计 §2.6：余额大于 0 时写明「账户与项目启用期间」，因为转欠费也可能是停用造成的）。
_CHARGED_TO_BALANCE: Final = (
    "While the account and the project are enabled, further usage of this project "
    "is charged to your prepaid balance, which is RM $balance.\n\n"
)
_SUSPENDED_FOR_BALANCE: Final = (
    "Your prepaid balance is RM $balance, so AI services for this project are now suspended. "
    "To top up, please contact your Acuven contact.\n\n"
)
_PORTAL_LINK: Final = "You can check your balance in the customer portal:\n$link"


def _by_balance(opening: str) -> Mapping[str, Template]:
    return {
        BALANCE_POSITIVE: Template(opening + _CHARGED_TO_BALANCE + _PORTAL_LINK),
        BALANCE_NOT_POSITIVE: Template(opening + _SUSPENDED_FOR_BALANCE + _PORTAL_LINK),
    }


_PROJECT_KEYS: Final = frozenset({"company_name", "project_name", "balance", "link"})


_TEMPLATES: Final[Mapping[str, _EmailTemplate]] = {
    TEMPLATE_PASSWORD_RESET: _EmailTemplate(
        subject="Reset your Acuven Billing password",
        body=Template(
            "We received a request to reset the password for your Acuven Billing account.\n\n"
            "Open this link to choose a new password:\n$link\n\n"
            "The link can be used once, and expires shortly.\n\n"
            "If you did not ask for this, you can ignore this email — "
            "your password has not changed."
        ),
        required=frozenset({"link"}),
    ),
    TEMPLATE_PORTAL_INVITATION: _EmailTemplate(
        subject="Your invitation to the Acuven Billing customer portal",
        body=Template(
            "You have been invited to the Acuven Billing customer portal.\n\n"
            "Open this link to set your password and activate your account:\n$link\n\n"
            "The link can be used once, and expires at $deadline. "
            "If it has expired, ask your Acuven contact to send a new invitation.\n\n"
            "If you are waiting for another email from us and cannot find it, "
            "please check your spam or junk folder.\n\n"
            "If you were not expecting this invitation, you can ignore this email."
        ),
        required=frozenset({"link", "deadline"}),
    ),
    # ⚠️ 三封通知信的标题固定、不含任何 payload 值；文案**只说计费状态，不说服务状态**：
    # 复机后 AI 服务是否可用还看账户与项目状态（spec §24、§27），所以不写「服务已恢复」。
    TEMPLATE_NOTIFICATION_LOW_BALANCE: _EmailTemplate(
        subject="Your Acuven Billing balance is low",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "has fallen to RM $balance, "
            "at or below your low-balance threshold of RM $threshold.\n\n"
            "This was recorded at $occurred_at.\n\n"
            "AI services billed to this account are suspended when the balance reaches RM 0.00. "
            "To top up, please contact your Acuven contact.\n\n"
            "You can check your balance in the customer portal:\n$link"
        ),
        required=frozenset({"company_name", "balance", "threshold", "occurred_at", "link"}),
    ),
    TEMPLATE_NOTIFICATION_SUSPENDED: _EmailTemplate(
        subject="Your Acuven Billing account is suspended",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "reached RM $balance at $occurred_at, "
            "so AI services billed to this account are now suspended.\n\n"
            "This balance suspension is lifted automatically once the balance is above RM 0.00. "
            "To top up, please contact your Acuven contact.\n\n"
            "You can check your balance in the customer portal:\n$link"
        ),
        required=frozenset({"company_name", "balance", "occurred_at", "link"}),
    ),
    TEMPLATE_NOTIFICATION_REACTIVATED: _EmailTemplate(
        subject="Your Acuven Billing balance suspension has been lifted",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "is RM $balance as of $occurred_at, "
            "so this account is no longer suspended for its balance.\n\n"
            "If AI services are still unavailable, the account or one of its projects "
            "may be disabled for another reason; please contact your Acuven contact.\n\n"
            "You can check your balance in the customer portal:\n$link"
        ),
        required=frozenset({"company_name", "balance", "occurred_at", "link"}),
    ),
    # ⚠️ 标题固定、不含任何 payload 值；不带附件，收据在门户里下载（Kelvin 2026-11-07 定）。
    TEMPLATE_PAYMENT_RECEIPT: _EmailTemplate(
        subject="We have received your Acuven Billing payment",
        body=Template(
            "We have received your payment of RM $amount for the Acuven Billing account of "
            "$company_name, made at $paid_at.\n"
            "It has been added to your prepaid balance.\n\n"
            "Receipt number: $receipt_number\n\n"
            "You can view this payment and download the receipt in the customer portal:\n"
            "$link"
        ),
        required=frozenset({"amount", "company_name", "paid_at", "receipt_number", "link"}),
    ),
    # ⚠️ 标题固定；正文不写邮箱、角色、IP、设备、令牌，ADMIN 与 CUSTOMER 同一个模板
    # （设计闸门 #751 v3 §2「改密通知」、§9 备选 F）。链接是忘记密码页，不带查询参数。
    TEMPLATE_PASSWORD_CHANGED: _EmailTemplate(
        subject="Your Acuven Billing password was changed",
        body=Template(
            "The password for your Acuven Billing account was changed at $changed_at.\n"
            "For your security, every signed-in session has been signed out.\n\n"
            "If you made this change, you do not need to do anything.\n\n"
            "If you did not make this change, someone else may have access to your email.\n"
            "Reset your password again straight away from this page, and contact Acuven:\n"
            "$link"
        ),
        required=frozenset({"changed_at", "link"}),
    ),
    # --- 订阅通知（设计闸门 #952 v9 §2.6，AIH-TASK-320） ---
    # ⚠️ 标题固定、不含项目名称或任何 payload 值；链接与低余额邮件相同。
    # 低余额邮件的另一个版本：只多「有订阅额度的项目可继续使用，直到额度用完」一句，
    # 其余与上面逐字相同。
    TEMPLATE_NOTIFICATION_LOW_BALANCE_ALLOWANCE: _EmailTemplate(
        subject="Your Acuven Billing balance is low",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "has fallen to RM $balance, "
            "at or below your low-balance threshold of RM $threshold.\n\n"
            "This was recorded at $occurred_at.\n\n"
            "AI services billed to this account are suspended when the balance reaches RM 0.00. "
            "Projects with a subscription allowance can continue to be used "
            "until their allowance is used up. "
            "To top up, please contact your Acuven contact.\n\n"
            "You can check your balance in the customer portal:\n$link"
        ),
        required=frozenset({"company_name", "balance", "threshold", "occurred_at", "link"}),
    ),
    TEMPLATE_NOTIFICATION_ALLOWANCE_WARNING: _EmailTemplate(
        subject="Your Acuven Billing subscription allowance is 80% used",
        body=Template(
            "The project $project_name of the Acuven Billing account for $company_name "
            "has used 80% of its subscription allowance for the current period.\n\n"
            "Once the allowance is used up, further usage of this project "
            "is charged to your prepaid balance, which is RM $balance.\n\n" + _PORTAL_LINK
        ),
        required=_PROJECT_KEYS,
    ),
    TEMPLATE_NOTIFICATION_ALLOWANCE_EXHAUSTED: _EmailTemplate(
        subject="Your Acuven Billing subscription allowance is used up",
        body=_by_balance(
            "The project $project_name of the Acuven Billing account for $company_name "
            "has used up its subscription allowance for the current period.\n\n"
        ),
        required=_PROJECT_KEYS | {BALANCE_STATE},
    ),
    # 收费事务只在账户与项目都启用、计费状态为 SUSPENDED 时写这一种，所以可以说 AI 已恢复。
    TEMPLATE_NOTIFICATION_ALLOWANCE_RESTORED: _EmailTemplate(
        subject="Your Acuven Billing subscription allowance is available",
        body=Template(
            "The project $project_name of the Acuven Billing account for $company_name "
            "has a subscription allowance again, so AI services for this project "
            "are no longer suspended.\n\n"
            "Usage of this project is covered by the allowance until it is used up. "
            "The prepaid balance of the account is RM $balance.\n\n" + _PORTAL_LINK
        ),
        required=_PROJECT_KEYS,
    ),
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAYMENT_DUE: _EmailTemplate(
        subject="Your Acuven Billing subscription cannot be renewed yet",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "is RM $balance, which is not enough to renew the subscription "
            "of the project $project_name.\n\n"
            "To keep the subscription allowance without a break, please top up "
            "before the current period ends. "
            "To top up, please contact your Acuven contact.\n\n" + _PORTAL_LINK
        ),
        required=_PROJECT_KEYS,
    ),
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAST_DUE: _EmailTemplate(
        subject="Your Acuven Billing subscription is past due",
        body=_by_balance(
            "The subscription of the project $project_name of the Acuven Billing account "
            "for $company_name was not renewed when its period ended, "
            "so this project no longer has a subscription allowance.\n\n"
        ),
        required=_PROJECT_KEYS | {BALANCE_STATE},
    ),
    TEMPLATE_NOTIFICATION_SUBSCRIPTION_ENDED: _EmailTemplate(
        subject="Your Acuven Billing subscription has ended",
        body=_by_balance(
            "The subscription of the project $project_name of the Acuven Billing account "
            "for $company_name has ended, "
            "so this project no longer has a subscription allowance.\n\n"
        ),
        required=_PROJECT_KEYS | {BALANCE_STATE},
    ),
    # 两个 PARTIAL 没有单一项目：写「没有订阅额度的项目」。
    # 复机那封与 REACTIVATED 同理，只说计费状态。
    TEMPLATE_NOTIFICATION_SUSPENDED_PARTIAL: _EmailTemplate(
        subject="Some of your Acuven Billing projects are suspended",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "reached RM $balance, so AI services for the projects without "
            "a subscription allowance are now suspended.\n\n"
            "Projects with a subscription allowance can continue to be used "
            "until their allowance is used up. "
            "To top up, please contact your Acuven contact.\n\n" + _PORTAL_LINK
        ),
        required=frozenset({"company_name", "balance", "link"}),
    ),
    TEMPLATE_NOTIFICATION_REACTIVATED_PARTIAL: _EmailTemplate(
        subject="The balance suspension of your Acuven Billing projects has been lifted",
        body=Template(
            "The prepaid balance of the Acuven Billing account for $company_name "
            "is RM $balance, so the projects without a subscription allowance "
            "are no longer suspended for the balance.\n\n"
            "If AI services are still unavailable, the account or one of its projects "
            "may be disabled for another reason; please contact your Acuven contact.\n\n"
            + _PORTAL_LINK
        ),
        required=frozenset({"company_name", "balance", "link"}),
    ),
}


def render_email(template: str, params: Mapping[str, str]) -> RenderedEmail | None:
    """Fill in one template, or None when the key is unknown or the params do not fit.

    ⚠️ 参数的键集合必须与必需集合**完全相等**：缺一个会留下半封信，多一个说明调用方与
    模板对不上 —— 两种都不发。用 `substitute` 而不是 `safe_substitute`：
    后者会把没替换的 `$link` 原样留在正文里发出去。**不抛异常。**

    分两种说法的模板按 `balance_state` 选正文，取值不是已知的两种也不发。
    """
    found = _TEMPLATES.get(template)
    if found is None or set(params) != found.required:
        return None
    chosen = (
        found.body
        if isinstance(found.body, Template)
        else found.body.get(params.get(BALANCE_STATE, ""))
    )
    if chosen is None:
        return None
    try:
        body = chosen.substitute(params)
    except (KeyError, ValueError):
        return None
    return RenderedEmail(subject=found.subject, body=body)


__all__ = [
    "BALANCE_NOT_POSITIVE",
    "BALANCE_POSITIVE",
    "BALANCE_STATE",
    "TEMPLATE_NOTIFICATION_ALLOWANCE_EXHAUSTED",
    "TEMPLATE_NOTIFICATION_ALLOWANCE_RESTORED",
    "TEMPLATE_NOTIFICATION_ALLOWANCE_WARNING",
    "TEMPLATE_NOTIFICATION_LOW_BALANCE",
    "TEMPLATE_NOTIFICATION_LOW_BALANCE_ALLOWANCE",
    "TEMPLATE_NOTIFICATION_REACTIVATED",
    "TEMPLATE_NOTIFICATION_REACTIVATED_PARTIAL",
    "TEMPLATE_NOTIFICATION_SUBSCRIPTION_ENDED",
    "TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAST_DUE",
    "TEMPLATE_NOTIFICATION_SUBSCRIPTION_PAYMENT_DUE",
    "TEMPLATE_NOTIFICATION_SUSPENDED",
    "TEMPLATE_NOTIFICATION_SUSPENDED_PARTIAL",
    "TEMPLATE_PASSWORD_CHANGED",
    "TEMPLATE_PASSWORD_RESET",
    "TEMPLATE_PAYMENT_RECEIPT",
    "TEMPLATE_PORTAL_INVITATION",
    "RenderedEmail",
    "render_email",
]
