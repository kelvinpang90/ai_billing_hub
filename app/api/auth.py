"""Authentication endpoints (spec §53; design gate Issue #32 v5).

路径前缀是 `/api/v1/` 而不是裸路径：`deploy/nginx/billing.conf` 把 `/api/` 整段
转给后端且**不改写路径**，所以浏览器、nginx 日志、应用日志里的 uri 是同一个
字符串。改成裸路径就要在边缘加一条规则，三处也就对不上了。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import APIRouter, Request, Response

from app.core.clientip import FORWARDED_FOR_HEADER, resolve_client_ip
from app.core.errors import AppError
from app.core.logging import current_request_id
from app.core.ratelimit import RateLimited, TokenBucket
from app.core.tokens import TOKEN_TYPE_ACCESS, AuthNotConfigured, InvalidToken, decode_token
from app.models.auth import User, UserRole, UserStatus
from app.models.tenancy import Tenant
from app.schemas.auth import (
    AcceptInvitationRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LoginResponse,
    ResetPasswordRequest,
    SecondFactorRequest,
)
from app.schemas.envelope import ApiResponse, success
from app.services.account_status import READ_ONLY_STATUSES, AccountReadOnly
from app.services.auth import (
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
    IssuedSession,
    RequestContext,
    TokenReused,
    authenticate,
    complete_second_factor,
    logout,
    refresh_session,
    token_password_version,
)
from app.services.password_reset import request_reset, reset_password
from app.services.portal_accounts import accept_invitation

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def client_ip(request: Request) -> str | None:
    """The caller's address, honouring `X-Forwarded-For` only from trusted peers.

    ⚠️ **不能直接用 `request.client.host`。**经 nginx 时它对每个请求都是同一个
    值（nginx 的容器地址），后果是按来源限流退化成**全局**限流 —— 任何人发到
    第 21 个认证请求，所有人都拿 429。审计里的地址也会全都一样，取证时没用。
    判定逻辑与「为什么只在可信代理后面才采信 XFF」见 app/core/clientip.py。
    """
    return resolve_client_ip(
        peer=request.client.host if request.client else None,
        forwarded_for=request.headers.get(FORWARDED_FOR_HEADER),
        trusted=getattr(request.app.state, "trusted_proxies", ()),
    )


def request_context(request: Request) -> RequestContext:
    """Who is calling, for the audit trail (spec §66)."""
    return RequestContext(
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


def _rate_limit(request: Request) -> None:
    """Apply the in-process backstop. The primary control is nginx's limit_req."""
    bucket: TokenBucket | None = getattr(request.app.state, "auth_rate_limiter", None)
    if bucket is None:
        return
    bucket.check(client_ip(request) or "unknown")


def require_session_factory(request: Request):  # noqa: ANN202 - sessionmaker type is verbose
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        # 与 `/readyz` 的处置一致：没有数据库就明说，不要拿一个假地址去连。
        raise AppError(
            "The service is not ready to authenticate.",
            code="DATABASE_NOT_CONFIGURED",
            http_status=503,
        )
    return factory


def _set_refresh_cookie(response: Response, request: Request, issued: IssuedSession) -> None:
    settings = request.app.state.settings
    response.set_cookie(
        REFRESH_COOKIE_NAME,
        issued.refresh_token,
        # httpOnly：XSS 拿不到刷新令牌。访问令牌则由前端只放在内存里。
        httponly=True,
        # 默认 True。本地跑 http 时要在 .env 里显式关掉 —— 让不安全成为
        # 一次有意识的选择，而不是默认值。
        secure=settings.session_cookie_secure,
        # strict 而不是 lax：刷新端点没有任何跨站使用场景。
        samesite="strict",
        path=REFRESH_COOKIE_PATH,
        max_age=settings.refresh_token_ttl_seconds,
    )


@router.post("/login", response_model=ApiResponse[LoginResponse])
def login(
    request: Request, response: Response, payload: LoginRequest
) -> ApiResponse[LoginResponse]:
    """First step: email + password (spec §53).

    ⚠️ **密码对不等于登进来了。**启用了 2FA、或身为必须启用 2FA 的 ADMIN 时，
    这里只发一张 `pending_token`，客户端要拿它去走 `/login/totp`（或先
    `/2fa/enrol`）。
    """
    _rate_limit(request)
    settings = request.app.state.settings
    outcome = authenticate(
        require_session_factory(request),
        settings,
        email=payload.email,
        password=payload.password,
        context=request_context(request),
    )
    if outcome.issued is None:
        # 停在第二因子那一步：**不发 cookie**，因为还没有会话。
        return success(
            LoginResponse(stage=outcome.stage, pending_token=outcome.pending_token),
            request_id=current_request_id(),
        )

    _set_refresh_cookie(response, request, outcome.issued)
    return success(
        LoginResponse(
            access_token=outcome.issued.access_token,
            token_type="Bearer",
            expires_in=settings.access_token_ttl_seconds,
        ),
        request_id=current_request_id(),
    )


@router.post("/login/totp", response_model=ApiResponse[LoginResponse])
def login_second_factor(
    request: Request, response: Response, payload: SecondFactorRequest
) -> ApiResponse[LoginResponse]:
    """Second step: a TOTP code, or a recovery code if the authenticator is gone."""
    _rate_limit(request)
    settings = request.app.state.settings
    issued, remaining = complete_second_factor(
        require_session_factory(request),
        settings,
        pending_token=payload.pending_token,
        code=payload.code,
        context=request_context(request),
    )
    _set_refresh_cookie(response, request, issued)
    return success(
        LoginResponse(
            access_token=issued.access_token,
            token_type="Bearer",
            expires_in=settings.access_token_ttl_seconds,
            recovery_codes_remaining=remaining,
        ),
        request_id=current_request_id(),
    )


@router.post("/refresh", response_model=ApiResponse[LoginResponse])
def refresh(request: Request, response: Response) -> ApiResponse[LoginResponse]:
    """Rotate the refresh token and mint a new access token."""
    _rate_limit(request)
    settings = request.app.state.settings
    raw = request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw:
        raise TokenReused
    issued = refresh_session(
        require_session_factory(request),
        settings,
        raw_token=raw,
        context=request_context(request),
    )
    _set_refresh_cookie(response, request, issued)
    return success(
        LoginResponse(
            access_token=issued.access_token,
            expires_in=settings.access_token_ttl_seconds,
        ),
        request_id=current_request_id(),
    )


@router.post("/logout", response_model=ApiResponse[dict])
def logout_endpoint(request: Request, response: Response) -> ApiResponse[dict]:
    """Revoke the whole token family. Idempotent — repeating it still returns 200."""
    raw = request.cookies.get(REFRESH_COOKIE_NAME)
    if raw:
        logout(require_session_factory(request), raw_token=raw, context=request_context(request))
    # 无论如何都清 cookie：留着一个已吊销的令牌只会让下次刷新拿到 401。
    response.delete_cookie(REFRESH_COOKIE_NAME, path=REFRESH_COOKIE_PATH)
    return success({}, request_id=current_request_id())


def _trigger_outbox(request: Request, outbox_id: int | None) -> None:
    """Nudge the worker to deliver this row now, instead of waiting for the sweep.

    ⚠️ **触发失败必须当没事发生。**行已经和业务变更同事务落库了；broker 不通时
    正确的行为是照常返回 200，等周期恢复任务补投（spec §74.6、Invariant 14）。
    在这里抛出去只会把一次「信晚到一分钟」升级成「重置请求失败」。

    ⚠️ 用 `send_task` 按名字发，而不是 import 那个任务函数：API 进程不需要、也
    不应该把 worker 那一侧的模块拉进来。
    """
    celery = getattr(request.app.state, "celery_app", None)
    if celery is None or outbox_id is None:
        return
    try:
        celery.send_task("app.tasks.outbox.deliver", args=[outbox_id])
    except Exception:  # noqa: BLE001 - 见上：触发失败不得影响这个请求的结果
        logger.warning("Could not queue an outbox delivery; the sweep will pick it up")


@router.post("/password/forgot", response_model=ApiResponse[dict])
def forgot_password(request: Request, payload: ForgotPasswordRequest) -> ApiResponse[dict]:
    """Start a password reset (spec §53).

    ⚠️ **对任何输入都返回同一个 200 和同一个空 body** —— 邮箱不存在、账号停用、
    邮件发不出去，外部一律看不出区别。任何差异化的响应都会把这个**不需要凭据**
    的接口变成一个用户枚举工具。

    ⚠️ 限流在这里尤其要紧：它是一个「谁都能调、每次调用都让我们发一封信」的
    端点，不限流就是一台指向任意邮箱的邮件轰炸放大器。
    """
    _rate_limit(request)
    # ⚠️ 触发走 `on_queued` 交给服务层，**不在这里调**：服务层给这个端点上了一个
    # 固定的耗时下限（反用户枚举），而在下限之外做的任何事都会重新变成一条可测量
    # 的差异 —— 实测那几毫秒就足以把两条路径重新分开。
    request_reset(
        require_session_factory(request),
        request.app.state.settings,
        email=payload.email,
        context=request_context(request),
        on_queued=lambda outbox_id: _trigger_outbox(request, outbox_id),
    )
    return success({}, request_id=current_request_id())


@router.post("/password/reset", response_model=ApiResponse[dict])
def reset_password_endpoint(request: Request, payload: ResetPasswordRequest) -> ApiResponse[dict]:
    """Consume a reset token and set a new password (spec §53).

    这一个**可以**明说令牌不对：调用方手上已经有一张令牌，告诉他这张不能用
    不泄漏任何他还不知道的事。与上面那个端点的非对称是刻意的。
    """
    _rate_limit(request)
    reset_password(
        require_session_factory(request),
        request.app.state.settings,
        token=payload.token,
        new_password=payload.new_password,
        context=request_context(request),
    )
    return success({}, request_id=current_request_id())


@router.post("/invitation/accept", response_model=ApiResponse[dict])
def accept_invitation_endpoint(
    request: Request, payload: AcceptInvitationRequest
) -> ApiResponse[dict]:
    """Set the first password of an invited portal account (design gate #368 v12 §2).

    令牌类错误一律 400 `INVALID_INVITATION_TOKEN`，不细分（设计 §6「限流与枚举」）；租户已关户
    409 `ACCOUNT_CLOSED`；强度不合格 400 `WEAK_PASSWORD`。判定顺序全在服务层。不自动登录：
    前端转登录页。

    ⚠️ 路径在 `/api/v1/auth/` 下，落在 nginx 的认证限流区；进程内令牌桶只在这里显式调用时生效。
    """
    _rate_limit(request)
    accept_invitation(
        require_session_factory(request),
        token=payload.token,
        password=payload.password,
        context=request_context(request),
    )
    return success({}, request_id=current_request_id())


def require_current_user(request: Request) -> User:
    """Resolve the caller from the `Authorization: Bearer` header.

    ⚠️ **主体只从已验签的令牌里取。**请求体、查询串、任何头里的 `user_id`
    一律忽略 —— 那是 Invariant 8（租户不可互访）的地基，主体错了后面每一条
    租户过滤都建在错的东西上。

    ⚠️ `expected_type` 显式写成访问令牌：2FA 的 pending 令牌拿到这里必须被拒，
    否则第二因子等于不存在。

    ⚠️ 令牌上的 `pwv` 必须等于库里当前的 `password_version`（设计闸门 #369 v6
    §2「使用点」）：改密码之前签发的访问令牌从改密码提交那一刻起被拒，不等过期。
    返回的 `user.password_version` 因此等于这张令牌的 `pwv`，调用方可以直接用它。
    """
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise InvalidToken

    payload = decode_token(request.app.state.settings, token, expected_type=TOKEN_TYPE_ACCESS)
    factory = require_session_factory(request)
    with factory() as session:
        user = session.get(User, int(payload["sub"]))
        if user is None or user.status is not UserStatus.ACTIVE:
            # 停用的账号必须立刻失效，不能等访问令牌自然过期。
            raise InvalidToken
        if user.password_version != token_password_version(payload):
            # 改过密码：之前的全部会话失效。
            raise InvalidToken
        session.expunge(user)
        return user


class AdminRequired(AppError):
    """A valid, active caller who is not an ADMIN."""

    def __init__(self) -> None:
        super().__init__(
            "Administrator access is required.",
            code="ADMIN_REQUIRED",
            http_status=403,
        )


# 只读管理员能用的 HTTP 方法（设计闸门 #886 v2 §2）。
_READONLY_METHODS = frozenset({"GET", "HEAD"})


def require_admin(request: Request) -> User:
    """Resolve the caller and require the ADMIN role (design gate #96 v3 §2).

    ⚠️ **角色以数据库为准，令牌里的 `role` claim 不被信任。**`require_current_user`
    每次都读库，所以把某人降成 CUSTOMER 立刻生效，不用等访问令牌过期。

    ADMIN 只有过了 2FA 才拿得到访问令牌（`services/auth.py` 的登录流程），这里不再
    重复检查 2FA。

    ⚠️ 每个 `/api/v1/admin` 处理函数都要**显式**调用它（设计 §9：与
    `require_current_user` 的用法一致，不挂路由器依赖）。漏调由
    `tests/backend/test_admin_customers_api.py` 的路由枚举用例兜底。

    ADMIN_READONLY（设计闸门 #886 v2 §2「授权判定」）只在 GET / HEAD 时放行，其余方法 403
    `ADMIN_REQUIRED`。⚠️ **只看方法、不看路径、没有例外清单**：新加的写接口不用记得任何事就
    对只读角色关闭；只计算不写库的 POST 预览同样拒绝，是有意的。
    """
    user = require_current_user(request)
    if user.role is UserRole.ADMIN:
        return user
    if user.role is UserRole.ADMIN_READONLY and request.method in _READONLY_METHODS:
        return user
    raise AdminRequired


class CustomerRequired(AppError):
    """A valid, active caller who is not a CUSTOMER attached to a tenant."""

    def __init__(self) -> None:
        super().__init__(
            "Customer access is required.",
            code="CUSTOMER_REQUIRED",
            http_status=403,
        )


@dataclass(frozen=True)
class CustomerPrincipal:
    """The caller of a customer endpoint and the one tenant it may see (INV-8).

    ⚠️ 客户侧所有查询的租户条件都来自这里的 `tenant_id`（设计 §6「租户过滤」）。
    """

    user: User
    tenant_id: int


def require_customer(request: Request) -> CustomerPrincipal:
    """Resolve the caller; require an `ACTIVE` CUSTOMER with a tenant (design gate #368 v12 §2).

    ⚠️ **`tenant_id` 取自库里的 user 行**，不取自令牌，也不取自请求的路径、查询串或请求体
    （spec §90）：客户请求里根本没有租户参数，带了也不读。

    ⚠️ `tenant_id` 为空的 CUSTOMER 一律 403 `CUSTOMER_REQUIRED`。数据库刻意不强制「CUSTOMER
    必须有租户」（设计 §9 备选 F），这一处是它的兜底：这样的用户拿不到任何租户数据。

    ⚠️ 每个 `/api/v1/customer` 处理函数都要**显式**调用它（或 `require_customer_writable`），
    与 `require_admin` 的用法一致；漏调由 `tests/backend/test_customer_api.py` 的路由守卫兜底。
    """
    user = require_current_user(request)
    if user.role is not UserRole.CUSTOMER or user.tenant_id is None:
        raise CustomerRequired
    return CustomerPrincipal(user=user, tenant_id=user.tenant_id)


def require_customer_writable(request: Request) -> CustomerPrincipal:
    """`require_customer`, then refuse early when the tenant is `DISABLED` or `CLOSED`.

    ⚠️ **只是提前拒绝，不是保证**（设计 §2「依赖」）：读完状态这个会话就结束了，之后管理员
    仍可能停用租户。每个客户写操作都必须在自己的写事务里、写入之前调用
    `app.services.account_status.lock_tenant_for_customer_write`，由它锁租户行后重查。
    """
    principal = require_customer(request)
    factory = require_session_factory(request)
    with factory() as session:
        tenant = session.get(Tenant, principal.tenant_id)
        if tenant is None:
            # 外键保证不会发生；真发生了也不放行到写接口。
            raise CustomerRequired
        if tenant.account_status in READ_ONLY_STATUSES:
            raise AccountReadOnly
    return principal


__all__ = [
    "AdminRequired",
    "AuthNotConfigured",
    "CustomerPrincipal",
    "CustomerRequired",
    "RateLimited",
    "client_ip",
    "request_context",
    "require_admin",
    "require_current_user",
    "require_customer",
    "require_customer_writable",
    "require_session_factory",
    "router",
]
