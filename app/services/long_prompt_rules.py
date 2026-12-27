"""The continuing check of the long-prompt pricing rules (design gate #911 v7 §2.4, AIH-TASK-282).

设计 §2.4「上线后持续检查」：定价规则按八级往下找，客户只给普通代码配了模型级规则时，长提示
代码会落到更宽的一级，静默扣错。这里对每个有 `ACTIVE` AI 密钥的项目，在当前时刻、以及每条
已发布但未生效、可能落到这个项目的规则的生效时刻，分别解析普通代码与长提示代码命中哪条规则。
只有两种情况算正常：

- 两者命中同一条 `MARKUP` 规则；
- 长提示代码命中为它单独定的模型级规则（规则的模型就是长提示代码），且级别不比普通代码命中的
  那条更宽（`SCOPE_ORDER`）。

其他情况一律异常，包括任一方没有命中。`usage_pricing_error` 告警行的成员 `long_prompt_rules`
只报项目个数（P1）；`python -m app.cli ai-long-prompt-rules` 逐行列出（docs/runbook.md）。

目录里没有普通代码、或没有长提示代码的模型行：这一对不查（OK）。事件停在 `MODEL_UNKNOWN`、
不扣款，由现有成员告警。「建了」只看有没有代码恰好相同的模型行，停用的也算（与
`resolve_model` 相同）。例外（登记时定，设计没有写）：长提示代码没有自己的模型行、却是当前
有效的别名时，计费会按别名指向的模型扣款，每个受检项目都算异常；未来才生效的别名不查。

长提示代码与对应的普通代码取自 `app/ai_api/billing_model.py` 的 `LONG_PROMPT_RULES`。

⚠️ **全是普通读，不拿规则锁、不加行锁**：模型与别名不经 `resolve_model`（它对供应商行加共享
锁），规则用 `resolve_pricing_rule(..., lock=False)`。检查只是提示，不参与计费，不应让发布等它；
调用方的事务只读、从不提交。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app.ai_api.billing_model import LONG_PROMPT_RULES, LongPromptRule
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider
from app.models.pricing_rules import (
    SCOPE_ORDER,
    PricingRule,
    PricingRuleStatus,
    PricingStrategy,
)
from app.models.tenancy import Project
from app.repositories.pricing_rules import ResolvedPricingRule, resolve_pricing_rule

# 两个代码都在这个供应商的目录里查（Hub 只接 Anthropic）。
PROVIDER_CODE: Final = "anthropic"


@dataclass(frozen=True)
class Mismatch:
    """One project at one moment whose long-prompt code is not priced as it should be.

    `normal` / `long` 是两个代码各自命中的规则（`None` = 没有命中）。`alias`：长提示代码没有
    自己的模型行、只是当前有效的别名，`long` 是按别名指向的模型解析出的规则。
    """

    project_public_id: str
    moment: dt.datetime
    model_code: str
    billing_code: str
    normal: ResolvedPricingRule | None
    long: ResolvedPricingRule | None
    alias: bool = False


@dataclass(frozen=True)
class LongPromptReport:
    """The mismatches, ordered by project then moment, and the codes the catalog lacks."""

    mismatches: tuple[Mismatch, ...]
    not_built: tuple[str, ...]

    @property
    def project_count(self) -> int:
        return len({mismatch.project_public_id for mismatch in self.mismatches})


@dataclass(frozen=True)
class _Checked:
    project_id: int
    tenant_id: int
    public_id: str


@dataclass(frozen=True)
class _FutureStart:
    effective_from: dt.datetime
    tenant_id: int | None
    project_id: int | None
    provider_id: int | None
    model_id: int | None


def _provider(session: Session) -> AiProvider | None:
    statement = select(AiProvider).where(AiProvider.code == PROVIDER_CODE)
    return session.execute(statement).scalar_one_or_none()


def _model(session: Session, provider_id: int, code: str) -> AiModel | None:
    """The model row of exactly this code, retired or not (as billing resolves it)."""
    statement = select(AiModel).where(AiModel.provider_id == provider_id, AiModel.code == code)
    return session.execute(statement).scalar_one_or_none()


def _alias_target(
    session: Session, provider_id: int, code: str, now: dt.datetime
) -> AiModel | None:
    """The model `code` points at as an alias in effect at `now`: the condition of
    `resolve_model`, without its locks. Segments do not overlap; more than one raises."""
    in_effect = select(AiModelAlias).where(
        AiModelAlias.provider_id == provider_id,
        AiModelAlias.alias == code,
        or_(AiModelAlias.effective_from.is_(None), AiModelAlias.effective_from <= now),
        or_(AiModelAlias.effective_to.is_(None), AiModelAlias.effective_to > now),
    )
    segment = session.execute(in_effect).scalar_one_or_none()
    if segment is None:
        return None
    target = select(AiModel).where(
        AiModel.id == segment.model_id, AiModel.provider_id == provider_id
    )
    return session.execute(target).scalar_one()


def _checked_projects(session: Session) -> list[_Checked]:
    """Projects with at least one ACTIVE AI key, by public id."""
    usable = exists().where(
        AiClientKey.project_id == Project.id, AiClientKey.status == AiClientKeyStatus.ACTIVE
    )
    statement = (
        select(Project.id, Project.tenant_id, Project.public_id)
        .where(usable)
        .order_by(Project.public_id)
    )
    return [_Checked(row.id, row.tenant_id, row.public_id) for row in session.execute(statement)]


def _future_starts(session: Session, now: dt.datetime) -> list[_FutureStart]:
    """Every published rule that has not started yet: its start and its scope columns."""
    statement = select(
        PricingRule.effective_from,
        PricingRule.tenant_id,
        PricingRule.project_id,
        PricingRule.provider_id,
        PricingRule.model_id,
    ).where(
        PricingRule.status == PricingRuleStatus.PUBLISHED,
        PricingRule.effective_from.is_not(None),
        PricingRule.effective_from > now,
    )
    return [
        _FutureStart(
            row.effective_from, row.tenant_id, row.project_id, row.provider_id, row.model_id
        )
        for row in session.execute(statement)
    ]


def _moments(
    now: dt.datetime,
    starts: Sequence[_FutureStart],
    project: _Checked,
    provider_id: int,
    model_ids: tuple[int, ...],
) -> list[dt.datetime]:
    """`now`, then the starts of the future rules that could fall to this project's two codes."""
    later = {
        start.effective_from
        for start in starts
        if start.tenant_id in (None, project.tenant_id)
        and start.project_id in (None, project.project_id)
        and start.provider_id in (None, provider_id)
        and start.model_id in (None, *model_ids)
    }
    return [now, *sorted(later)]


def consistent(
    normal: ResolvedPricingRule | None, long: ResolvedPricingRule | None, long_model_id: int
) -> bool:
    """The two normal cases of §2.4; everything else, a missing hit included, is a mismatch."""
    if normal is None or long is None:
        return False
    if normal.rule_id == long.rule_id:
        return long.strategy is PricingStrategy.MARKUP
    return long.model_id == long_model_id and SCOPE_ORDER.index(
        long.priority_scope
    ) <= SCOPE_ORDER.index(normal.priority_scope)


def _resolve(
    session: Session, project: _Checked, provider_id: int, model: AiModel | None, at: dt.datetime
) -> ResolvedPricingRule | None:
    if model is None:
        return None
    return resolve_pricing_rule(
        session, project.tenant_id, project.project_id, provider_id, model.id, at, lock=False
    )


def _check_rule(
    session: Session,
    rule: LongPromptRule,
    provider: AiProvider | None,
    projects: Sequence[_Checked],
    starts: Sequence[_FutureStart],
    now: dt.datetime,
) -> tuple[list[Mismatch], list[str]]:
    """The mismatches of one long-prompt rule and the codes of it the catalog lacks."""
    if provider is None:
        return [], [rule.model_code, rule.billing_code]
    normal_model = _model(session, provider.id, rule.model_code)
    long_model = _model(session, provider.id, rule.billing_code)
    if long_model is None:
        target = _alias_target(session, provider.id, rule.billing_code, now)
        if target is not None:
            # 计费会把长提示代码解析成别名指向的模型，按它的价格扣款：不论普通代码建没建。
            return [
                Mismatch(
                    project_public_id=project.public_id,
                    moment=now,
                    model_code=rule.model_code,
                    billing_code=rule.billing_code,
                    normal=_resolve(session, project, provider.id, normal_model, now),
                    long=_resolve(session, project, provider.id, target, now),
                    alias=True,
                )
                for project in projects
            ], []
    missing = [
        code
        for code, model in ((rule.model_code, normal_model), (rule.billing_code, long_model))
        if model is None
    ]
    if normal_model is None or long_model is None:
        return [], missing
    found: list[Mismatch] = []
    model_ids = (normal_model.id, long_model.id)
    for project in projects:
        for moment in _moments(now, starts, project, provider.id, model_ids):
            normal = _resolve(session, project, provider.id, normal_model, moment)
            long = _resolve(session, project, provider.id, long_model, moment)
            if not consistent(normal, long, long_model.id):
                found.append(
                    Mismatch(
                        project_public_id=project.public_id,
                        moment=moment,
                        model_code=rule.model_code,
                        billing_code=rule.billing_code,
                        normal=normal,
                        long=long,
                    )
                )
    return found, []


def check(session: Session, now: dt.datetime) -> LongPromptReport:
    """Every long-prompt rule of the AI module against every checked project. Plain reads only.

    `now` 是不带时区的 UTC。读库失败时 SQLAlchemy 的异常照常抛出，由调用方处理。
    """
    provider = _provider(session)
    projects = _checked_projects(session)
    starts = _future_starts(session, now)
    mismatches: list[Mismatch] = []
    not_built: list[str] = []
    for rule in LONG_PROMPT_RULES:
        found, missing = _check_rule(session, rule, provider, projects, starts, now)
        mismatches.extend(found)
        not_built.extend(code for code in missing if code not in not_built)
    mismatches.sort(key=lambda item: (item.project_public_id, item.moment, item.model_code))
    return LongPromptReport(tuple(mismatches), tuple(not_built))


def _stamp(moment: dt.datetime) -> str:
    return f"{moment.isoformat()}Z"


def _hit(rule: ResolvedPricingRule | None) -> str:
    if rule is None:
        return "none"
    return f"{rule.public_id} {rule.priority_scope.value}"


def describe(report: LongPromptReport) -> list[str]:
    """The lines of `ai-long-prompt-rules`: one per mismatch, or one saying there is none, then
    one per code the catalog lacks. Public ids only; no tenant, no amount."""
    lines = [
        f"project {item.project_public_id} at {_stamp(item.moment)}: "
        f"{item.model_code} -> {_hit(item.normal)}; {item.billing_code} -> {_hit(item.long)}"
        + (f"; {item.billing_code} is only an alias" if item.alias else "")
        for item in report.mismatches
    ]
    if not lines:
        lines.append("no long prompt rule mismatch")
    lines.extend(
        f"{code} not built: its events stay MODEL_UNKNOWN and are not charged"
        for code in report.not_built
    )
    return lines


__all__ = [
    "PROVIDER_CODE",
    "LongPromptReport",
    "Mismatch",
    "check",
    "consistent",
    "describe",
]
