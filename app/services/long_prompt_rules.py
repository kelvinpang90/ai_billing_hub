"""The standing check on long-prompt pricing rules (design gate #911 v7 §2.4, AIH-TASK-282).

设计 §2.4「上线后持续检查」：定价规则漏配时长提示代码会静默落到更宽的一级、按错的倍数或
普通价扣款。这里对每个有 `ACTIVE` AI 密钥的项目，在当前时刻、以及每条已发布但未生效的规则的
生效时刻，分别解析普通代码与长提示代码命中的规则。只有两种情况算正常：

- 两者命中同一条 `MARKUP` 规则；
- 长提示代码命中为它单独定的模型级规则（规则的模型就是长提示代码），且级别不比普通代码命中
  的那条更宽（`SCOPE_ORDER`）。

其他情况都算异常，包括任一方没有命中规则。两种用法：`/internal/alerts` 的
`usage_pricing_error` 一行里的成员 `long_prompt_rules`（P1，摘要只有项目个数），与只读命令
`python -m app.cli ai-long-prompt-rules`（逐行列出项目）。

- 长提示代码与阈值表取自 `app.ai_api.billing_model.LONG_PROMPT_RULES`，不另写一份；
- 目录里没有普通代码或长提示代码（「建了」只看代码恰好相同的模型行，`RETIRED` 也算，与计费
  一致；只有别名不算）时这一对不查、算 OK：事件停在 `MODEL_UNKNOWN`、不扣款，由现有成员告警；
- 例外（登记时定，设计没有写）：长提示代码没有自己的模型行、却是此刻有效的别名（不论指向
  哪个模型）时，计费会按那个模型的价格扣款，对每个受检项目都算异常。未来才生效的别名不查。

⚠️ **全是普通读**：模型目录不用会加锁的 `resolve_model`，规则用
`resolve_pricing_rule(..., lock=False)`，也不拿 `pricing_rule_locks`。告警只是提示，不应让
发布、改映射等它。从不写库、不写审计。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai_api.billing_model import LONG_PROMPT_RULES, LongPromptRule
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider
from app.models.pricing_rules import SCOPE_ORDER, PricingRule, PricingRuleStatus, PricingStrategy
from app.models.tenancy import Project
from app.repositories.pricing_rules import ResolvedPricingRule, resolve_pricing_rule

# 两个代码都在这个供应商的目录里查（设计 §2.4 的表只有 Anthropic 的模型）。
PROVIDER_CODE: Final = "anthropic"


@dataclass(frozen=True)
class CheckedProject:
    """A project with an ACTIVE AI key: internal ids for resolution, the public id for output."""

    tenant_id: int
    project_id: int
    public_id: str


@dataclass(frozen=True)
class Mismatch:
    """One project at one moment whose two codes do not resolve to an accepted pair of rules.

    `alias_of`：长提示代码只是别名时它此刻指向的模型代码，`billing_rule` 是那个模型命中的规则。
    """

    project_public_id: str
    moment: dt.datetime
    model_code: str
    model_rule: ResolvedPricingRule | None
    billing_code: str
    billing_rule: ResolvedPricingRule | None
    alias_of: str | None = None


@dataclass(frozen=True)
class LongPromptReport:
    """`missing`：目录里没有模型行的代码（表的顺序）；`aliases`：只是有效别名的长提示代码。"""

    missing: tuple[str, ...]
    aliases: tuple[str, ...]
    mismatches: tuple[Mismatch, ...]

    @property
    def project_count(self) -> int:
        return len({mismatch.project_public_id for mismatch in self.mismatches})


def _rank(rule: ResolvedPricingRule) -> int:
    return SCOPE_ORDER.index(rule.priority_scope)


def accepted(
    model_rule: ResolvedPricingRule | None,
    billing_rule: ResolvedPricingRule | None,
    billing_model_id: int,
) -> bool:
    """The two accepted cases of §2.4; anything else, a missing hit included, is a mismatch."""
    if model_rule is None or billing_rule is None:
        return False
    if model_rule.rule_id == billing_rule.rule_id:
        return billing_rule.strategy is PricingStrategy.MARKUP
    own = billing_rule.priority_scope.has_model and billing_rule.model_id == billing_model_id
    return own and _rank(billing_rule) <= _rank(model_rule)


def checked_projects(session: Session) -> list[CheckedProject]:
    """Every project with at least one ACTIVE AI key, by public id."""
    statement = (
        select(Project.tenant_id, Project.id, Project.public_id)
        .join(
            AiClientKey,
            and_(AiClientKey.project_id == Project.id, AiClientKey.tenant_id == Project.tenant_id),
        )
        .where(AiClientKey.status == AiClientKeyStatus.ACTIVE)
        .distinct()
        .order_by(Project.public_id)
    )
    return [CheckedProject(*row) for row in session.execute(statement).tuples()]


def _moments(session: Session, now: dt.datetime) -> list[dt.datetime]:
    """`now`, then the start of every published rule that is not in effect yet, in order."""
    statement = (
        select(PricingRule.effective_from)
        .where(
            PricingRule.status == PricingRuleStatus.PUBLISHED,
            PricingRule.effective_from > now,
        )
        .distinct()
    )
    future = {moment for moment in session.execute(statement).scalars() if moment is not None}
    return [now, *sorted(future)]


def _model(session: Session, provider_id: int, code: str) -> AiModel | None:
    """The model row with exactly this code, whatever its status (as billing resolves it)."""
    statement = select(AiModel).where(AiModel.provider_id == provider_id, AiModel.code == code)
    return session.execute(statement).scalar_one_or_none()


def _alias_target(
    session: Session, provider_id: int, alias: str, now: dt.datetime
) -> AiModel | None:
    """The model a live alias segment points at now; future segments are not looked at."""
    statement = (
        select(AiModel)
        .join(
            AiModelAlias,
            and_(
                AiModelAlias.model_id == AiModel.id,
                AiModelAlias.provider_id == AiModel.provider_id,
            ),
        )
        .where(
            AiModelAlias.provider_id == provider_id,
            AiModelAlias.alias == alias,
            or_(AiModelAlias.effective_from.is_(None), AiModelAlias.effective_from <= now),
            or_(AiModelAlias.effective_to.is_(None), AiModelAlias.effective_to > now),
        )
    )
    return session.execute(statement).scalar_one_or_none()


def _rule(
    session: Session,
    project: CheckedProject,
    model: AiModel | None,
    moment: dt.datetime,
) -> ResolvedPricingRule | None:
    if model is None:
        return None
    return resolve_pricing_rule(
        session,
        project.tenant_id,
        project.project_id,
        model.provider_id,
        model.id,
        moment,
        lock=False,
    )


def _check_rule(
    session: Session,
    rule: LongPromptRule,
    provider: AiProvider | None,
    projects: Sequence[CheckedProject],
    moments: Sequence[dt.datetime],
    now: dt.datetime,
) -> tuple[list[str], bool, list[Mismatch]]:
    """`(codes not in the catalog, the billing code is only an alias, mismatches)` of one row."""
    if provider is None:
        return [rule.model_code, rule.billing_code], False, []
    model = _model(session, provider.id, rule.model_code)
    billing = _model(session, provider.id, rule.billing_code)
    missing = [
        code
        for code, row in ((rule.model_code, model), (rule.billing_code, billing))
        if row is None
    ]
    if billing is None:
        target = _alias_target(session, provider.id, rule.billing_code, now)
        if target is not None:
            # 例外优先：不论普通代码建没建，每个受检项目都算异常。摘要里写「是别名」，不再
            # 写它「不在目录里」。
            aliased = [
                Mismatch(
                    project.public_id,
                    now,
                    rule.model_code,
                    _rule(session, project, model, now),
                    rule.billing_code,
                    _rule(session, project, target, now),
                    alias_of=target.code,
                )
                for project in projects
            ]
            return [code for code in missing if code != rule.billing_code], True, aliased
    if model is None or billing is None:
        return missing, False, []
    found: list[Mismatch] = []
    for project in projects:
        for moment in moments:
            model_rule = _rule(session, project, model, moment)
            billing_rule = _rule(session, project, billing, moment)
            if not accepted(model_rule, billing_rule, billing.id):
                found.append(
                    Mismatch(
                        project.public_id,
                        moment,
                        rule.model_code,
                        model_rule,
                        rule.billing_code,
                        billing_rule,
                    )
                )
    return missing, False, found


def check(session: Session, now: dt.datetime) -> LongPromptReport:
    """Every row of `LONG_PROMPT_RULES` against every checked project, plain reads only.

    `now` 是不带时区的 UTC。异常按表的顺序、项目公开标识、时刻排列。
    """
    statement = select(AiProvider).where(AiProvider.code == PROVIDER_CODE)
    provider = session.execute(statement).scalar_one_or_none()
    projects = checked_projects(session)
    moments = _moments(session, now)
    missing: list[str] = []
    aliases: list[str] = []
    mismatches: list[Mismatch] = []
    for rule in LONG_PROMPT_RULES:
        absent, alias, found = _check_rule(session, rule, provider, projects, moments, now)
        missing.extend(absent)
        if alias:
            aliases.append(rule.billing_code)
        mismatches.extend(found)
    return LongPromptReport(tuple(missing), tuple(aliases), tuple(mismatches))


def read_report(factory: sessionmaker[Session], now: dt.datetime) -> LongPromptReport:
    """`check` in its own read-only transaction, never committed (the CLI's entry point)."""
    with factory() as session:
        try:
            return check(session, now)
        finally:
            session.rollback()


def _stamp(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def notes(report: LongPromptReport) -> list[str]:
    """`<code> not in catalog` and `<code> is an alias`, in the table's order."""
    return [f"{code} not in catalog" for code in report.missing] + [
        f"{code} is an alias" for code in report.aliases
    ]


def summary(report: LongPromptReport) -> str:
    """The alert summary: the notes and the number of projects, no identifier, no amount."""
    count = report.project_count
    projects = "1 project" if count == 1 else f"{count} projects"
    return "; ".join([*notes(report), f"{projects} with a long-prompt rule mismatch"])


def _hit(rule: ResolvedPricingRule | None) -> str:
    return "none" if rule is None else f"{rule.public_id} {rule.priority_scope.value}"


def report_lines(report: LongPromptReport) -> list[str]:
    """The command's stdout: one line per mismatch, or one line saying there is none.

    每行 `<项目公开标识> <时刻> <普通代码> <规则公开标识|none> [<级别>] <长提示代码>
    <规则公开标识|none> [<级别>]`，长提示代码只是别名时行尾另加 `alias-of <模型代码>`。
    """
    if not report.mismatches:
        return ["; ".join([*notes(report), "no project with a long-prompt rule mismatch"])]
    lines = []
    for mismatch in report.mismatches:
        line = (
            f"{mismatch.project_public_id} {_stamp(mismatch.moment)} "
            f"{mismatch.model_code} {_hit(mismatch.model_rule)} "
            f"{mismatch.billing_code} {_hit(mismatch.billing_rule)}"
        )
        if mismatch.alias_of is not None:
            line += f" alias-of {mismatch.alias_of}"
        lines.append(line)
    return lines


__all__ = [
    "PROVIDER_CODE",
    "CheckedProject",
    "LongPromptReport",
    "Mismatch",
    "accepted",
    "check",
    "checked_projects",
    "notes",
    "read_report",
    "report_lines",
    "summary",
]
