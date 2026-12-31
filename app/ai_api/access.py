"""Read-only access decisions for the AI messages request path."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from dataclasses import dataclass
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai_api.billing_model import is_billing_only
from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.models.ai_catalog import AiModel, AiModelAlias, AiProvider, CatalogStatus
from app.models.subscriptions import ProjectSubscription
from app.models.tenancy import (
    EffectiveStatus,
    Project,
    ReasonCode,
    Tenant,
    compose_effective_status,
)

DEFAULT_PROVIDER: Final = "anthropic"


@dataclass(frozen=True)
class Principal:
    internal_tenant_id: int
    internal_project_id: int
    tenant_id: str
    project_id: str


@dataclass(frozen=True)
class AccessDecision:
    internal_tenant_id: int
    internal_project_id: int
    tenant_id: str
    project_id: str
    model_code: str


class AuthenticationFailed(Exception):
    pass


class ServiceBlocked(Exception):
    pass


class ModelNotAllowed(Exception):
    pass


def _token_from_header(value: str | None) -> str:
    if value is None or not value.startswith("Bearer "):
        raise AuthenticationFailed
    token = value.removeprefix("Bearer ")
    if not token:
        raise AuthenticationFailed
    return token


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _authenticate_in(session: Session, *, client_id: str, token: str) -> Principal:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    key = session.scalar(
        select(AiClientKey).where(
            AiClientKey.client_id == client_id,
            AiClientKey.status == AiClientKeyStatus.ACTIVE,
        )
    )
    if key is None or not hmac.compare_digest(digest, key.token_sha256):
        raise AuthenticationFailed
    project = session.get(Project, key.project_id)
    tenant = session.get(Tenant, key.tenant_id)
    if project is None or tenant is None or project.tenant_id != tenant.id:
        raise AuthenticationFailed
    effective, reason = compose_effective_status(
        tenant.account_status,
        tenant.billing_status,
        tenant.billing_mode,
        project.integration_status,
        allowance_available=False,
    )
    if reason is ReasonCode.BALANCE_NOT_POSITIVE:
        effective, _reason = compose_effective_status(
            tenant.account_status,
            tenant.billing_status,
            tenant.billing_mode,
            project.integration_status,
            allowance_available=_allowance_available_in(session, project.id),
        )
    if effective is EffectiveStatus.BLOCK_AI:
        raise ServiceBlocked
    return Principal(key.tenant_id, key.project_id, tenant.public_id, project.public_id)


def _allowance_available_in(session: Session, project_id: int) -> bool:
    """The published allowance of the project's open subscription (design gate #952 v9 §2.4).

    只在余额条件不满足时才调用，正常客户不多一次查询。按 `open_slot` 唯一定位，已结束的订阅查不到；
    普通读、不加锁，只看已公布的状态：不比较额度、不读账期。扫描停了、账期已过时公布值保持不变，
    照样放行（§5「扫描停机跨过账期结束」）。
    """
    available = session.scalar(
        select(ProjectSubscription.allowance_available).where(
            ProjectSubscription.open_slot == project_id
        )
    )
    return bool(available)


def _resolve_model_in(
    session: Session, model: str, now: dt.datetime, provider: str = DEFAULT_PROVIDER
) -> str:
    direct = session.scalar(
        select(AiModel.code)
        .join(AiProvider, AiProvider.id == AiModel.provider_id)
        .where(
            AiProvider.code == provider,
            AiProvider.status == CatalogStatus.ACTIVE,
            AiModel.code == model,
            AiModel.status == CatalogStatus.ACTIVE,
        )
    )
    if direct is None:
        alias = session.scalar(
            select(AiModel.code)
            .join(AiProvider, AiProvider.id == AiModel.provider_id)
            .join(
                AiModelAlias,
                and_(
                    AiModelAlias.provider_id == AiProvider.id,
                    AiModelAlias.model_id == AiModel.id,
                ),
            )
            .where(
                AiProvider.code == provider,
                AiProvider.status == CatalogStatus.ACTIVE,
                AiModelAlias.alias == model,
                AiModel.status == CatalogStatus.ACTIVE,
                or_(AiModelAlias.effective_from.is_(None), AiModelAlias.effective_from <= now),
                or_(AiModelAlias.effective_to.is_(None), AiModelAlias.effective_to > now),
            )
        )
        if alias is None:
            raise ModelNotAllowed
        direct = alias
    if is_billing_only(model) or is_billing_only(direct):
        raise ModelNotAllowed
    return direct


def authenticate(
    factory: sessionmaker[Session], *, client_id: str | None, token: str | None
) -> Principal:
    """Authenticate the raw key and inspect status in its own read transaction; no model needed.

    设计闸门 #911 v7 §2.5「先验密钥，再读请求体」：标准接口在读请求体之前调用它。
    """
    if not token or not client_id:
        raise AuthenticationFailed
    with factory() as session:
        return _authenticate_in(session, client_id=client_id, token=token)


def resolve_model(
    factory: sessionmaker[Session], model: str, provider: str = DEFAULT_PROVIDER
) -> str:
    """The catalog code for a direct code or a live alias, in its own read transaction.

    只供计价的代码（`is_billing_only`）无论直接请求还是经别名都拒绝。只查 `provider` 名下的
    模型与别名（设计闸门 #927 v3 §2.5）：一个地址不能调另一家供应商的模型；供应商停用时拒绝。
    """
    now = _now()
    with factory() as session:
        return _resolve_model_in(session, model, now, provider)


def resolve_access(
    factory: sessionmaker[Session], *, client_id: str | None, authorization: str | None, model: str
) -> AccessDecision:
    """Authenticate, then inspect status and the Anthropic catalog in one read transaction."""
    token = _token_from_header(authorization)
    if not client_id:
        raise AuthenticationFailed
    now = _now()
    with factory() as session:
        principal = _authenticate_in(session, client_id=client_id, token=token)
        code = _resolve_model_in(session, model, now)
        return AccessDecision(
            principal.internal_tenant_id,
            principal.internal_project_id,
            principal.tenant_id,
            principal.project_id,
            code,
        )
