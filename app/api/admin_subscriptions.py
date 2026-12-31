"""Admin project subscription endpoints: open, change terms, cancel, resume and view.

设计闸门 #952 v9 §2.5、§4、§6；契约见 [docs/api.md](../../docs/api.md)「管理端项目订阅」。实现登记为
AIH-TASK-322（S10b）。⚠️ **合并即开放开通**：这是订阅设计最后上线的一层（§8「顺序」）。

开通、改条款、取消、撤回的锁、判定次序、写入与审计全在 app/services/subscriptions.py，这一层只做
鉴权、请求体形状与转发。GET 只读：一个普通会话几条 SELECT，不提交、不写审计；没有服务层，这一层
直接调 repository，与钱包流水的写法一致。

⚠️ **每个处理函数的第一条语句是 `require_admin(request)`**，与 app/api/admin_customers.py 同一条：
鉴权是显式调用，不挂在路由器上。写接口只放行 ADMIN；GET 与客户详情相同，ADMIN_READONLY 也能读
（`require_admin` 按方法判定）。`tests/backend/test_admin_customers_api.py` 从应用的路由表枚举
`/api/v1/admin` 下的全部路由逐个验 401 / 403 且不写库。

⚠️ 请求体与查询参数由 FastAPI 在处理函数**之前**校验：没带令牌、参数又不合法的请求拿到的是 422 而不是
401。422 只列字段名、不回显值。

客户与项目只来自路径（INV-8）：客户不存在 404 `CUSTOMER_NOT_FOUND`；项目不存在或不属于该客户都是
404 `PROJECT_NOT_FOUND`，分不出是哪一种。

这一层不写日志：金额与原因只进订阅行、账本与审计（§6）。时间取 `utc_now()`，测试 monkeypatch
本模块的这个名字。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response, status

from app.api.auth import request_context, require_admin, require_session_factory
from app.core.logging import current_request_id
from app.repositories import subscriptions as subscription_repository
from app.repositories import tenancy
from app.schemas.customers import DEFAULT_PAGE_SIZE, MAX_PAGE, MAX_PAGE_SIZE
from app.schemas.envelope import ApiResponse, success
from app.schemas.subscriptions import (
    AdminSubscriptionView,
    ChangeSubscriptionTermsRequest,
    OpenSubscriptionRequest,
    ProjectSubscriptionView,
    SubscriptionReasonRequest,
    admin_subscription_view,
    project_subscription_view,
)
from app.services import subscriptions
from app.services.auth import utc_now
from app.services.customers import CustomerNotFound
from app.services.integration_access import ProjectNotFound

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_SUBSCRIPTION = "/customers/{customer_id}/projects/{project_id}/subscription"

# 超出范围是 422，不静默截断（spec §108）。
PageNumber = Annotated[int, Query(ge=1, le=MAX_PAGE)]
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]


@router.post(
    _SUBSCRIPTION,
    status_code=status.HTTP_201_CREATED,
    response_model=ApiResponse[AdminSubscriptionView],
)
def open_project_subscription(
    request: Request,
    response: Response,
    customer_id: str,
    project_id: str,
    payload: OpenSubscriptionRequest,
) -> ApiResponse[AdminSubscriptionView]:
    """Open the subscription and charge period 1: 201; the same key and content again: 200.

    重放返回那份订阅**现在**的状态（哪怕它已改过条款、已结束），什么都不写。
    """
    admin = require_admin(request)
    opened = subscriptions.open_subscription(
        require_session_factory(request),
        actor=admin,
        customer_id=customer_id,
        project_id=project_id,
        monthly_fee=payload.monthly_fee,
        allowance_amount=payload.allowance_amount,
        reason=payload.reason,
        idempotency_key=payload.idempotency_key,
        context=request_context(request),
        clock=utc_now,
    )
    if not opened.created:
        response.status_code = status.HTTP_200_OK
    return success(admin_subscription_view(opened.subscription), request_id=current_request_id())


@router.patch(_SUBSCRIPTION, response_model=ApiResponse[AdminSubscriptionView])
def change_project_subscription_terms(
    request: Request,
    customer_id: str,
    project_id: str,
    payload: ChangeSubscriptionTermsRequest,
) -> ApiResponse[AdminSubscriptionView]:
    """Change the fee and/or allowance from the next charge on; the same values write nothing."""
    admin = require_admin(request)
    view = subscriptions.change_terms(
        require_session_factory(request),
        actor=admin,
        customer_id=customer_id,
        project_id=project_id,
        monthly_fee=payload.monthly_fee,
        allowance_amount=payload.allowance_amount,
        reason=payload.reason,
        context=request_context(request),
        clock=utc_now,
    )
    return success(admin_subscription_view(view), request_id=current_request_id())


@router.post(_SUBSCRIPTION + "/cancel", response_model=ApiResponse[AdminSubscriptionView])
def cancel_project_subscription(
    request: Request,
    customer_id: str,
    project_id: str,
    payload: SubscriptionReasonRequest,
) -> ApiResponse[AdminSubscriptionView]:
    """`ACTIVE`: cancel at period end. `PAST_DUE`: end it now. Already cancelled: no write."""
    admin = require_admin(request)
    view = subscriptions.cancel_subscription(
        require_session_factory(request),
        actor=admin,
        customer_id=customer_id,
        project_id=project_id,
        reason=payload.reason,
        context=request_context(request),
        clock=utc_now,
    )
    return success(admin_subscription_view(view), request_id=current_request_id())


@router.post(_SUBSCRIPTION + "/resume", response_model=ApiResponse[AdminSubscriptionView])
def resume_project_subscription(
    request: Request,
    customer_id: str,
    project_id: str,
    payload: SubscriptionReasonRequest,
) -> ApiResponse[AdminSubscriptionView]:
    """Withdraw the cancel before it takes effect (`ACTIVE` only). Not cancelled: no write."""
    admin = require_admin(request)
    view = subscriptions.withdraw_cancel(
        require_session_factory(request),
        actor=admin,
        customer_id=customer_id,
        project_id=project_id,
        reason=payload.reason,
        context=request_context(request),
        clock=utc_now,
    )
    return success(admin_subscription_view(view), request_id=current_request_id())


@router.get(_SUBSCRIPTION, response_model=ApiResponse[ProjectSubscriptionView])
def get_project_subscription(
    request: Request,
    customer_id: str,
    project_id: str,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> ApiResponse[ProjectSubscriptionView]:
    """The open subscription, else the newest one, and one page of its periods, newest first.

    从没有过订阅：200，`subscription` 为 `null`、`periods` 为空页。
    """
    require_admin(request)
    with require_session_factory(request)() as session:
        tenant = tenancy.get_tenant_by_public_id(session, customer_id)
        if tenant is None:
            raise CustomerNotFound
        project = tenancy.get_project_for_tenant(session, tenant.id, project_id)
        if project is None:
            raise ProjectNotFound
        found = subscription_repository.subscription_to_show(session, tenant.id, project.id)
        if found is None:
            view = project_subscription_view(None, [], page=page, page_size=page_size, total=0)
        else:
            rows = subscription_repository.list_periods(
                session, found, offset=(page - 1) * page_size, limit=page_size
            )
            view = project_subscription_view(
                subscriptions.subscription_view(found, project.public_id),
                rows,
                page=page,
                page_size=page_size,
                total=subscription_repository.count_periods(session, found),
            )
    return success(view, request_id=current_request_id())
