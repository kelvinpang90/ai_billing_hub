"""Customer portal endpoints (design gate #368 v12 §2「客户端」, §6).

契约见 [docs/api.md](../../docs/api.md)「客户门户认证」。

⚠️ **每个处理函数的第一条语句是 `require_customer(request)`**（写接口用
`require_customer_writable(request)`）。与管理端的 `require_admin` 一样是显式调用，不挂路由器
依赖；漏调由 `tests/backend/test_customer_api.py` 的路由守卫用例兜底。

⚠️ **租户只取自 `CustomerPrincipal.tenant_id`**（INV-8、spec §90）：这里的路径、查询串、请求体都
没有租户参数，带了也不读。

⚠️ 以后的客户写接口用 `require_customer_writable`，并且**必须**在自己的写事务里、写入之前调用
`app.services.account_status.lock_tenant_for_customer_write`：依赖只是提前拒绝
（设计 §2「依赖」）。

钱包与流水（AIH-TASK-099，设计闸门 #393 v3 §2）：只读，四种账户状态都能读，
用 `require_customer`。一个普通会话、不加锁、不提交、不写审计；与管理端钱包流水一样直接调
repository。

项目与用量（AIH-TASK-104，设计闸门 #398 v4 §2）：同样只读、用 `require_customer`。用量只列
`PROCESSED`，日期按马来西亚日历日；类型、范围与格式由 FastAPI 在处理函数之前判（422），日期是否
存在、必填与先后、92 天与游标在鉴权之后判（422）。MySQL 上查询超过执行时间预算是 422
`QUERY_TOO_BROAD`，另记一条 `customer_usage_query_timeout` 日志：只带 `request_id` 与客户
`public_id`，不带任何查询参数的值（设计 §6）。

本月用量（AIH-TASK-107，设计闸门 #403 v1 §2）：同样只读、用 `require_customer`。`month` 的形状
由 FastAPI 在处理函数之前判，范围（2020-01 到 2099-12）在鉴权之后、任何日期运算之前判（422）；
省略时取请求时刻（UTC）加 8 小时后的年月，同一请求只取一次「现在」。超时与用量页同一个 422 与
同一条日志。

用量导出（AIH-TASK-115，设计闸门 #435 v10 §2「接口一」）：筛选与用量页相同，但日期恒必填（带
`event_id` 也要），没有 `page_size` 与 `cursor`。

钱包流水导出（AIH-TASK-116，设计闸门 #435 v10 §2「接口二」）：只有必填的
`from_date`、`to_date`，按流水的 `created_at`（记账时间）的马来西亚日取，按
`wallet_sequence` 倒序。先确认钱包存在，**早于获取租约**：缺钱包照 #393 抛
`RuntimeError(WALLET_MISSING)`，不经 `CustomerExportFailed`。之后的租约、错误处理与
行数上限与用量导出相同。

⚠️ **导出租约**（INV-1）：在任何查询之前不阻塞地获取，拿不到 503 `EXPORT_BUSY`
且不发查询；拿到后只放进 `request.scope` 的租约槽，**之后不在任何地方释放**——
唯一的释放点是最外层 `ExportLeaseMiddleware` 的 `finally`（app/core/csv_export.py）。

⚠️ **所有错误响应都在租约内发出**：`Exception` 的处理器挂在租约中间件外面，
未处理的异常会让租约先于 500 释放。所以从拿到租约起，查询、投影、拼 CSV 在一个
`try` 里：`AppError`（`EXPORT_TOO_LARGE`、`QUERY_TOO_BROAD`）原样抛出；其他
`Exception` 记 `customer_export_failed`（带栈、不带参数值）后只设标志，离开 `except`
块、置空持有数据的局部变量再抛 `CustomerExportFailed`，新异常不链回原异常。
不捕获 `BaseException`。

月度汇总导出（AIH-TASK-119，设计闸门 #457 v1 §2）：与 `GET /usage-summary` 同一个
repository 函数、同一个 5 键视图，唯一的差别是 `month` 必填。文件恒为一个月、约 2 KB，
所以**不获取、不持有导出租约**，也不用 `CustomerExportFailed`：意外错误照常由通用 500 处理。

会话列表（AIH-TASK-121，设计闸门 #460 v2 §2「接口一」）：只读、用 `require_customer`。日期规则与
用量页相同（恒必填），游标是会话游标（与用量事件的游标不通用）；超时与用量页同一个 422 与同一条
日志。

会话摘要导出（AIH-TASK-122，设计闸门 #460 v2 §2「接口二」）：与会话列表同一个 repository 函数、
同一个 9 键视图，只有 `from_date`、`to_date`、`project_id`，没有 `page_size` 与 `cursor`。行数可达
20 000，所以**占导出租约**；租约、错误处理与行数上限与用量导出逐步相同。

通知（AIH-TASK-127，设计闸门 #471 v7 §2「客户接口」）：列表只读、用 `require_customer`，只按
`source_outbox_id`（记账顺序）倒序，游标是通知 id，在鉴权之后判（不是小写 UUID 或本租户查不到
都是 422 `cursor`）。标已读与全部已读是**第一批客户写接口**：`require_customer_writable`，
在自己的写事务里先 `lock_tenant_for_customer_write` 再写；路径参数在鉴权之后判，不是小写 UUID
与查不到同是 404 `NOTIFICATION_NOT_FOUND`。不写审计：已读只影响客户自己的显示（设计 §6）。

月度对账单（AIH-TASK-160，设计闸门 #565 v6 §2「客户接口」、§6）：只读、用 `require_customer`，
四种账户状态都能读。只读本租户 `FINALIZED` 的行，不按租户当前的 `billing_mode` 过滤：从预付改为
内部计量的客户仍能看到改之前的对账单。详情按 `tenant_id` 与 `public_id` 一起查，路径参数在鉴权
之后判：不是小写 UUID、不存在、别的客户的、非 `FINALIZED` 的同是 404 `STATEMENT_NOT_FOUND`。
视图是 app/schemas/statements.py 的客户白名单（不含 `cutoff_at`、`ledger_high_sequence` 与生成者）。

对账单 PDF 下载（AIH-TASK-217，设计闸门 #708 v3 §2「客户接口」）：由 app/api/statement_download.py
完成（管理端共用），这里只传令牌主体的租户；同样只读、用 `require_customer`。

导出的 Excel 版本（AIH-TASK-236，设计闸门 #753 v1 §2「参数 format」「各接口的改法」）：四个导出接口
多一个查询参数 `format`（缺省 `csv`，只认 `csv` / `xlsx`，FastAPI 在处理函数之前判）。只在
「拼文件 → 构造响应」那一步分支：查询、筛选、上限、租约、错误码与日志对两种格式是同一段代码；
`xlsx` 的文件名主干与 CSV 相同、只换扩展名，工作表名是程序常量。
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.auth import require_customer, require_customer_writable, require_session_factory
from app.api.statement_download import StatementPdfResponse, statement_pdf_response
from app.core.csv_export import (
    EXPORT_LEASE_SCOPE_KEY,
    EXPORT_MAX_ROWS,
    CustomerExportFailed,
    ExportBusy,
    ExportCsvResponse,
    ExportTooLarge,
    csv_response,
    try_acquire_export_lease,
    write_csv,
)
from app.core.database import session_scope
from app.core.errors import AppError
from app.core.logging import current_request_id
from app.core.xlsx_export import XLSX_MEDIA_TYPE, write_xlsx, xlsx_response
from app.models.statements import MonthlyStatement, StatementStatus
from app.models.tenancy import Tenant
from app.repositories import notifications as notifications_repository
from app.repositories import subscriptions as subscription_repository
from app.repositories import tenancy as tenancy_repository
from app.repositories import usage_events as usage_repository
from app.repositories import wallet as wallet_repository
from app.schemas.customer import CustomerMe
from app.schemas.customer_conversations import (
    CONVERSATION_EXPORT_COLUMNS,
    CONVERSATION_EXPORT_INTEGER_COLUMNS,
    CONVERSATION_EXPORT_TEXT_COLUMNS,
    CustomerConversationPage,
    customer_conversation_export_cells,
    customer_conversation_page,
    decode_conversation_cursor,
)
from app.schemas.customer_notifications import (
    CustomerNotificationPage,
    CustomerNotificationsMarked,
    CustomerNotificationView,
    NotificationNotFound,
    customer_notification_page,
    customer_notification_view,
    is_notification_id,
)
from app.schemas.customer_usage import (
    USAGE_DATE_PATTERN,
    USAGE_EXPORT_COLUMNS,
    USAGE_EXPORT_INTEGER_COLUMNS,
    USAGE_EXPORT_TEXT_COLUMNS,
    USAGE_MONTH_PATTERN,
    USAGE_SUMMARY_EXPORT_COLUMNS,
    USAGE_SUMMARY_EXPORT_INTEGER_COLUMNS,
    USAGE_SUMMARY_EXPORT_TEXT_COLUMNS,
    CustomerProjectList,
    CustomerUsageEventPage,
    CustomerUsageQueryTooBroad,
    CustomerUsageSummaryView,
    InvalidCustomerUsageQuery,
    customer_project_list,
    customer_usage_event_page,
    customer_usage_export_cells,
    customer_usage_summary_export_cells,
    customer_usage_summary_view,
    decode_cursor,
    usage_month,
    usage_period,
)
from app.schemas.customer_wallet import (
    WALLET_EXPORT_COLUMNS,
    WALLET_EXPORT_INTEGER_COLUMNS,
    WALLET_EXPORT_TEXT_COLUMNS,
    CustomerWalletTransactionPage,
    CustomerWalletView,
    customer_wallet_export_cells,
    customer_wallet_transaction_page,
    customer_wallet_view,
)
from app.schemas.customers import DEFAULT_PAGE_SIZE, MAX_PAGE, MAX_PAGE_SIZE, Page
from app.schemas.envelope import ApiResponse, success
from app.schemas.statements import (
    CustomerStatementDetail,
    CustomerStatementSummary,
    StatementNotFound,
    customer_statement_detail,
    customer_statement_summary,
    is_statement_id,
)
from app.schemas.usage_ingest import (
    EVENT_ID_PATTERN,
    MODEL_PATTERN,
    PROVIDER_PATTERN,
    REQUEST_ID_PATTERN,
)
from app.schemas.wallet_transactions import MAX_WALLET_SEQUENCE
from app.services.account_status import READ_ONLY_STATUSES, lock_tenant_for_customer_write
from app.services.auth import utc_now
from app.services.customers import CustomerNotFound

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/customer", tags=["customer"])

# 与管理端钱包流水同一范围；超出是 422，不静默截断。
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
# 对账单列表的页码：与管理端对账单列表同一范围。
PageNumber = Annotated[int, Query(ge=1, le=MAX_PAGE)]
BeforeSequence = Annotated[int | None, Query(ge=1, le=MAX_WALLET_SEQUENCE)]
# 用量筛选的格式与用量摄取相同（设计 §2「接口二」）。
UsageDate = Annotated[str | None, Query(pattern=USAGE_DATE_PATTERN)]
ProviderFilter = Annotated[str | None, Query(pattern=PROVIDER_PATTERN)]
ModelFilter = Annotated[str | None, Query(pattern=MODEL_PATTERN)]
ConversationFilter = Annotated[str | None, Query(pattern=REQUEST_ID_PATTERN)]
EventIdFilter = Annotated[str | None, Query(pattern=EVENT_ID_PATTERN)]
# 本月用量的月份（设计 #403 §2）：形状在鉴权之前判，范围在鉴权之后判。
UsageMonthParam = Annotated[str | None, Query(pattern=USAGE_MONTH_PATTERN)]
# 导出的编码（设计 #753 §2「参数 format」）：只认小写的这两个值，其他 422 `query.format`。
ExportFormatParam = Annotated[Literal["csv", "xlsx"], Query(alias="format")]
# OpenAPI 的 200 列出两种媒体类型；响应类仍是 `ExportCsvResponse`。
_EXPORT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"content": {"text/csv": {}, XLSX_MEDIA_TYPE: {}}}
}
# xlsx 的工作表名：程序常量，不拼任何输入。
_USAGE_EXPORT_SHEET = "usage-events"
_WALLET_EXPORT_SHEET = "wallet-transactions"
_USAGE_SUMMARY_EXPORT_SHEET = "usage-summary"
_CONVERSATION_EXPORT_SHEET = "conversations"


@router.get("/me", response_model=ApiResponse[CustomerMe])
def customer_me(request: Request) -> ApiResponse[CustomerMe]:
    """The caller's own customer: `{customer_id, company_name, account_status, read_only}`.

    四种账户状态都能读：只读限制在写接口那一层（AIH-TASK-020 的契约）。
    """
    principal = require_customer(request)
    with require_session_factory(request)() as session:
        tenant = session.get(Tenant, principal.tenant_id)
        if tenant is None:
            # 外键保证不会发生。
            raise CustomerNotFound
        view = CustomerMe(
            customer_id=tenant.public_id,
            company_name=tenant.company_name,
            account_status=tenant.account_status,
            # 与 `require_customer_writable` 同一个集合：两处对「只读」的判定不会对不上。
            read_only=tenant.account_status in READ_ONLY_STATUSES,
        )
    return success(view, request_id=current_request_id())


@router.get("/wallet", response_model=ApiResponse[CustomerWalletView])
def customer_wallet(request: Request) -> ApiResponse[CustomerWalletView]:
    """The caller's own wallet: balance, billing state, and whether AI service is on.

    四种账户状态都能读（#368 只读契约）。
    """
    principal = require_customer(request)
    with require_session_factory(request)() as session:
        summary = wallet_repository.get_wallet_summary(session, principal.tenant_id)
        if summary is None:
            # 每个客户都有钱包（建客户同事务、迁移 0006 回填）。缺了是数据不一致，照管理端客户详情
            # 的先例走 500；消息只是问题码，不含任何客户数据。
            raise RuntimeError(wallet_repository.WALLET_MISSING)
        # 租户级显示（设计闸门 #952 v9 §2.4）：任一启用的项目已公布有额度。普通读，只用于显示。
        allowance = subscription_repository.has_enabled_allowance(session, principal.tenant_id)
        view = customer_wallet_view(summary, allowance_available=allowance)
    return success(view, request_id=current_request_id())


@router.get("/wallet/transactions", response_model=ApiResponse[CustomerWalletTransactionPage])
def customer_wallet_transactions(
    request: Request,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    before_sequence: BeforeSequence = None,
) -> ApiResponse[CustomerWalletTransactionPage]:
    """The caller's own ledger, newest first; pass `next_before_sequence` back for the next page.

    游标是本租户内的序号，拿别的客户的序号来也只会翻到自己的行（INV-8）。
    """
    principal = require_customer(request)
    with require_session_factory(request)() as session:
        # 先确认钱包存在：否则「没有钱包、也没有账本行」会被一个看似正常的空页掩盖
        # （设计 v3）。
        if wallet_repository.get_wallet_for_tenant(session, principal.tenant_id) is None:
            raise RuntimeError(wallet_repository.WALLET_MISSING)
        # 多取一行，只用来判断还有没有下一页；不按来源筛选。
        rows = wallet_repository.list_transactions_for_tenant(
            session,
            principal.tenant_id,
            limit=page_size + 1,
            before_sequence=before_sequence,
            reference_type=None,
        )
        page = customer_wallet_transaction_page(rows, page_size=page_size)
    return success(page, request_id=current_request_id())


@router.get(
    "/wallet/transactions/export",
    response_class=ExportCsvResponse,
    responses=_EXPORT_RESPONSES,
)
def customer_wallet_transactions_export(
    request: Request,
    from_date: UsageDate = None,
    to_date: UsageDate = None,
    export_format: ExportFormatParam = "csv",
) -> ExportCsvResponse:
    """The caller's own ledger rows booked in the period as one CSV attachment, at most 20 000.

    按 `created_at`（记账时间）的马来西亚日取，按 `wallet_sequence` 倒序
    （账本的真实顺序，`balance_after` 逐行连得上）。租户只取自会话（INV-8）。
    """
    principal = require_customer(request)
    created_from, created_to = usage_period(from_date, to_date, has_event_id=False)
    # 日期恒必填：`usage_period` 已对缺失的抛 422，这里两端都有值。
    assert created_from is not None and created_to is not None
    # 数据库没配置时在这里 503，早于获取租约。
    factory = require_session_factory(request)
    # 先确认钱包存在，早于获取租约：缺钱包不能被一个只有表头的文件掩盖（#393 v3）。
    with factory() as session:
        if wallet_repository.get_wallet_for_tenant(session, principal.tenant_id) is None:
            raise RuntimeError(wallet_repository.WALLET_MISSING)
    token = try_acquire_export_lease()
    if token is None:
        raise ExportBusy
    # 只 hold，不在这里释放：最外层中间件在整个响应发完后释放。
    request.scope[EXPORT_LEASE_SCOPE_KEY].hold(token)
    rows = None
    body = None
    response = None
    failed = False
    try:
        try:
            with factory() as session:
                # 多取一行，只用来判「超了」。
                rows = wallet_repository.list_transactions_for_customer_export(
                    session,
                    principal.tenant_id,
                    created_from=created_from,
                    created_to=created_to,
                    limit=EXPORT_MAX_ROWS + 1,
                )
        except usage_repository.QueryTooBroad:
            _log_query_timeout(factory, principal.tenant_id)
            raise CustomerUsageQueryTooBroad from None
        if len(rows) > EXPORT_MAX_ROWS:
            raise ExportTooLarge
        if export_format == "xlsx":
            body = write_xlsx(
                WALLET_EXPORT_COLUMNS,
                (customer_wallet_export_cells(row) for row in rows),
                WALLET_EXPORT_TEXT_COLUMNS,
                WALLET_EXPORT_INTEGER_COLUMNS,
                sheet_title=_WALLET_EXPORT_SHEET,
            )
            rows = None
            response = xlsx_response(f"wallet-transactions_{from_date}_{to_date}.xlsx", body)
        else:
            body = write_csv(
                WALLET_EXPORT_COLUMNS,
                (customer_wallet_export_cells(row) for row in rows),
                WALLET_EXPORT_TEXT_COLUMNS,
            )
            # 拼好就丢掉结果列表：之后进程里只留响应体这一份。
            rows = None
            response = csv_response(f"wallet-transactions_{from_date}_{to_date}.csv", body)
        body = None
    except AppError:
        raise
    except Exception:
        # 与 handle_unexpected_error 同一口径：栈进日志，不带参数值与文件内容。
        logger.exception("customer_export_failed", extra={"path": request.url.path})
        failed = True
    if failed:
        # 在 except 块之外抛：新异常没有 `__context__`，原异常与它引用的数据此时已可回收。
        rows = None
        body = None
        response = None
        raise CustomerExportFailed
    return response


@router.get("/projects", response_model=ApiResponse[CustomerProjectList])
def customer_projects(request: Request) -> ApiResponse[CustomerProjectList]:
    """Every project of the caller, oldest first, each with exactly `id` and `name`. Not paged."""
    principal = require_customer(request)
    with require_session_factory(request)() as session:
        projects = tenancy_repository.list_projects_for_tenant(session, principal.tenant_id)
        view = customer_project_list(projects)
    return success(view, request_id=current_request_id())


@router.get("/usage-events", response_model=ApiResponse[CustomerUsageEventPage])
def customer_usage_events(
    request: Request,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    from_date: UsageDate = None,
    to_date: UsageDate = None,
    project_id: str | None = None,
    provider: ProviderFilter = None,
    model: ModelFilter = None,
    conversation_id: ConversationFilter = None,
    event_id: EventIdFilter = None,
    cursor: str | None = None,
) -> ApiResponse[CustomerUsageEventPage]:
    """The caller's billed usage events, newest first; pass `next_cursor` back for older ones.

    项目、`event_id`、`conversation_id` 与游标都只是租户条件之上的附加条件：拿别的客户的值来
    只会得到空页（INV-8）。
    """
    principal = require_customer(request)
    occurred_from, occurred_to = usage_period(from_date, to_date, has_event_id=event_id is not None)
    before = None if cursor is None else decode_cursor(cursor)
    factory = require_session_factory(request)
    try:
        with factory() as session:
            # 多取一行，只用来判断还有没有下一页。
            rows = usage_repository.list_processed_events_for_customer(
                session,
                principal.tenant_id,
                limit=page_size + 1,
                project_id=project_id,
                provider=provider,
                model=model,
                conversation_id=conversation_id,
                event_id=event_id,
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                before=before,
            )
            page = customer_usage_event_page(rows, page_size=page_size)
    except usage_repository.QueryTooBroad:
        _log_query_timeout(factory, principal.tenant_id)
        raise CustomerUsageQueryTooBroad from None
    return success(page, request_id=current_request_id())


@router.get(
    "/usage-events/export",
    response_class=ExportCsvResponse,
    responses=_EXPORT_RESPONSES,
)
def customer_usage_events_export(
    request: Request,
    from_date: UsageDate = None,
    to_date: UsageDate = None,
    project_id: str | None = None,
    provider: ProviderFilter = None,
    model: ModelFilter = None,
    conversation_id: ConversationFilter = None,
    event_id: EventIdFilter = None,
    export_format: ExportFormatParam = "csv",
) -> ExportCsvResponse:
    """The caller's billed usage events as one CSV attachment, newest first, at most 20 000 rows.

    筛选与 `GET /usage-events` 相同；日期恒必填，所以 `has_event_id` 恒为假。
    拿别的客户的项目、`event_id`、`conversation_id` 来只会得到只有表头的文件（INV-8）。
    """
    principal = require_customer(request)
    occurred_from, occurred_to = usage_period(from_date, to_date, has_event_id=False)
    # 数据库没配置时在这里 503，早于获取租约。
    factory = require_session_factory(request)
    token = try_acquire_export_lease()
    if token is None:
        raise ExportBusy
    # 只 hold，不在这里释放：最外层中间件在整个响应发完后释放。
    request.scope[EXPORT_LEASE_SCOPE_KEY].hold(token)
    rows = None
    body = None
    response = None
    failed = False
    try:
        try:
            with factory() as session:
                # 多取一行，只用来判「超了」。
                rows = usage_repository.list_processed_events_for_customer(
                    session,
                    principal.tenant_id,
                    limit=EXPORT_MAX_ROWS + 1,
                    project_id=project_id,
                    provider=provider,
                    model=model,
                    conversation_id=conversation_id,
                    event_id=event_id,
                    occurred_from=occurred_from,
                    occurred_to=occurred_to,
                )
        except usage_repository.QueryTooBroad:
            _log_query_timeout(factory, principal.tenant_id)
            raise CustomerUsageQueryTooBroad from None
        if len(rows) > EXPORT_MAX_ROWS:
            raise ExportTooLarge
        if export_format == "xlsx":
            body = write_xlsx(
                USAGE_EXPORT_COLUMNS,
                (customer_usage_export_cells(row) for row in rows),
                USAGE_EXPORT_TEXT_COLUMNS,
                USAGE_EXPORT_INTEGER_COLUMNS,
                sheet_title=_USAGE_EXPORT_SHEET,
            )
            rows = None
            response = xlsx_response(f"usage-events_{from_date}_{to_date}.xlsx", body)
        else:
            body = write_csv(
                USAGE_EXPORT_COLUMNS,
                (customer_usage_export_cells(row) for row in rows),
                USAGE_EXPORT_TEXT_COLUMNS,
            )
            # 拼好就丢掉结果列表：之后进程里只留响应体这一份。
            rows = None
            response = csv_response(f"usage-events_{from_date}_{to_date}.csv", body)
        body = None
    except AppError:
        raise
    except Exception:
        # 与 handle_unexpected_error 同一口径：栈进日志，不带参数值与文件内容。
        logger.exception("customer_export_failed", extra={"path": request.url.path})
        failed = True
    if failed:
        # 在 except 块之外抛：新异常没有 `__context__`，原异常与它引用的数据此时已可回收。
        rows = None
        body = None
        response = None
        raise CustomerExportFailed
    return response


@router.get("/usage-summary", response_model=ApiResponse[CustomerUsageSummaryView])
def customer_usage_summary(
    request: Request, month: UsageMonthParam = None
) -> ApiResponse[CustomerUsageSummaryView]:
    """The caller's billed usage in one Malaysian calendar month (default: the current one).

    两条 SELECT 在同一个会话里、不提交（同一快照）；没有事件的日子补 0。未来的月份照常 200、全为 0。
    """
    principal = require_customer(request)
    # 「现在」只取这一次；先判 `month` 的范围，再做任何日期运算。
    period = usage_month(month, now=utc_now())
    factory = require_session_factory(request)
    try:
        with factory() as session:
            summary = usage_repository.summarize_processed_events_for_customer(
                session,
                principal.tenant_id,
                occurred_from=period.from_utc,
                occurred_to=period.to_utc,
            )
    except usage_repository.QueryTooBroad:
        _log_query_timeout(factory, principal.tenant_id)
        raise CustomerUsageQueryTooBroad from None
    view = customer_usage_summary_view(period.first_day, summary)
    return success(view, request_id=current_request_id())


@router.get(
    "/usage-summary/export",
    response_class=ExportCsvResponse,
    responses=_EXPORT_RESPONSES,
)
def customer_usage_summary_export(
    request: Request,
    month: UsageMonthParam = None,
    export_format: ExportFormatParam = "csv",
) -> ExportCsvResponse:
    """The caller's billed usage in one Malaysian calendar month as a CSV: a row a day, then TOTAL.

    与 `GET /usage-summary` 同一个函数、同一个视图，只是 `month` 必填。不占导出租约。
    """
    principal = require_customer(request)
    # 文件用于对账：月份由客户明确选择，不默认当月。
    if month is None:
        raise InvalidCustomerUsageQuery("month")
    period = usage_month(month, now=utc_now())
    factory = require_session_factory(request)
    try:
        with factory() as session:
            summary = usage_repository.summarize_processed_events_for_customer(
                session,
                principal.tenant_id,
                occurred_from=period.from_utc,
                occurred_to=period.to_utc,
            )
    except usage_repository.QueryTooBroad:
        _log_query_timeout(factory, principal.tenant_id)
        raise CustomerUsageQueryTooBroad from None
    view = customer_usage_summary_view(period.first_day, summary)
    if export_format == "xlsx":
        # 与 CSV 一样不占租约、不包 try：意外错误由通用 500 处理。
        body = write_xlsx(
            USAGE_SUMMARY_EXPORT_COLUMNS,
            customer_usage_summary_export_cells(view),
            USAGE_SUMMARY_EXPORT_TEXT_COLUMNS,
            USAGE_SUMMARY_EXPORT_INTEGER_COLUMNS,
            sheet_title=_USAGE_SUMMARY_EXPORT_SHEET,
        )
        return xlsx_response(f"usage-summary_{view.month}.xlsx", body)
    body = write_csv(
        USAGE_SUMMARY_EXPORT_COLUMNS,
        customer_usage_summary_export_cells(view),
        USAGE_SUMMARY_EXPORT_TEXT_COLUMNS,
    )
    return csv_response(f"usage-summary_{view.month}.csv", body)


@router.get("/conversations", response_model=ApiResponse[CustomerConversationPage])
def customer_conversations(
    request: Request,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    from_date: UsageDate = None,
    to_date: UsageDate = None,
    project_id: str | None = None,
    cursor: str | None = None,
) -> ApiResponse[CustomerConversationPage]:
    """The caller's conversations in the period, latest activity first; `next_cursor` for older.

    每个（项目, `conversation_id`）一行，只算区间内已计费、`conversation_id` 非空的请求。
    项目与游标都只是租户条件之上的附加条件：拿别的客户的值来只会得到空页（INV-8）。
    """
    principal = require_customer(request)
    occurred_from, occurred_to = usage_period(from_date, to_date, has_event_id=False)
    # 日期恒必填：`usage_period` 已对缺失的抛 422，这里两端都有值。
    assert occurred_from is not None and occurred_to is not None
    before = None if cursor is None else decode_conversation_cursor(cursor)
    factory = require_session_factory(request)
    try:
        with factory() as session:
            # 多取一行，只用来判断还有没有下一页。
            rows = usage_repository.list_conversations_for_customer(
                session,
                principal.tenant_id,
                occurred_from=occurred_from,
                occurred_to=occurred_to,
                limit=page_size + 1,
                project_id=project_id,
                before=before,
            )
            page = customer_conversation_page(rows, page_size=page_size)
    except usage_repository.QueryTooBroad:
        _log_query_timeout(factory, principal.tenant_id)
        raise CustomerUsageQueryTooBroad from None
    return success(page, request_id=current_request_id())


@router.get(
    "/conversations/export",
    response_class=ExportCsvResponse,
    responses=_EXPORT_RESPONSES,
)
def customer_conversations_export(
    request: Request,
    from_date: UsageDate = None,
    to_date: UsageDate = None,
    project_id: str | None = None,
    export_format: ExportFormatParam = "csv",
) -> ExportCsvResponse:
    """The caller's conversations in the period as one CSV attachment, at most 20 000 rows.

    口径与排序同 `GET /conversations`（最后活动倒序），一次取完、没有游标。拿别的客户的项目来
    只会得到只有表头的文件（INV-8）。
    """
    principal = require_customer(request)
    occurred_from, occurred_to = usage_period(from_date, to_date, has_event_id=False)
    # 日期恒必填：`usage_period` 已对缺失的抛 422，这里两端都有值。
    assert occurred_from is not None and occurred_to is not None
    # 数据库没配置时在这里 503，早于获取租约。
    factory = require_session_factory(request)
    token = try_acquire_export_lease()
    if token is None:
        raise ExportBusy
    # 只 hold，不在这里释放：最外层中间件在整个响应发完后释放。
    request.scope[EXPORT_LEASE_SCOPE_KEY].hold(token)
    rows = None
    body = None
    response = None
    failed = False
    try:
        try:
            with factory() as session:
                # 多取一行，只用来判「超了」。
                rows = usage_repository.list_conversations_for_customer(
                    session,
                    principal.tenant_id,
                    occurred_from=occurred_from,
                    occurred_to=occurred_to,
                    limit=EXPORT_MAX_ROWS + 1,
                    project_id=project_id,
                )
        except usage_repository.QueryTooBroad:
            _log_query_timeout(factory, principal.tenant_id)
            raise CustomerUsageQueryTooBroad from None
        if len(rows) > EXPORT_MAX_ROWS:
            raise ExportTooLarge
        if export_format == "xlsx":
            body = write_xlsx(
                CONVERSATION_EXPORT_COLUMNS,
                (customer_conversation_export_cells(row) for row in rows),
                CONVERSATION_EXPORT_TEXT_COLUMNS,
                CONVERSATION_EXPORT_INTEGER_COLUMNS,
                sheet_title=_CONVERSATION_EXPORT_SHEET,
            )
            rows = None
            response = xlsx_response(f"conversations_{from_date}_{to_date}.xlsx", body)
        else:
            body = write_csv(
                CONVERSATION_EXPORT_COLUMNS,
                (customer_conversation_export_cells(row) for row in rows),
                CONVERSATION_EXPORT_TEXT_COLUMNS,
            )
            # 拼好就丢掉结果列表：之后进程里只留响应体这一份。
            rows = None
            response = csv_response(f"conversations_{from_date}_{to_date}.csv", body)
        body = None
    except AppError:
        raise
    except Exception:
        # 与 handle_unexpected_error 同一口径：栈进日志，不带参数值与文件内容。
        logger.exception("customer_export_failed", extra={"path": request.url.path})
        failed = True
    if failed:
        # 在 except 块之外抛：新异常没有 `__context__`，原异常与它引用的数据此时已可回收。
        rows = None
        body = None
        response = None
        raise CustomerExportFailed
    return response


@router.get("/notifications", response_model=ApiResponse[CustomerNotificationPage])
def customer_notifications(
    request: Request,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    cursor: str | None = None,
) -> ApiResponse[CustomerNotificationPage]:
    """The caller's notifications, newest booking first, with the unread count.

    只按 `source_outbox_id` 倒序（记账顺序），不按时间。游标是上一页最后一条的
    `notification_id`，只在本租户内查：别的客户的通知 id 与不存在的一样是 422（INV-8）。
    """
    principal = require_customer(request)
    if cursor is not None and not is_notification_id(cursor):
        raise InvalidCustomerUsageQuery("cursor")
    with require_session_factory(request)() as session:
        before = None
        if cursor is not None:
            before = notifications_repository.source_outbox_id_for(
                session, principal.tenant_id, cursor
            )
            if before is None:
                raise InvalidCustomerUsageQuery("cursor")
        # 多取一行，只用来判断还有没有下一页。
        rows = notifications_repository.list_for_tenant(
            session,
            principal.tenant_id,
            limit=page_size + 1,
            before_source_outbox_id=before,
        )
        # 与列表同一个会话里读。
        unread = notifications_repository.count_unread(session, principal.tenant_id)
        page = customer_notification_page(rows, page_size=page_size, unread_count=unread)
    return success(page, request_id=current_request_id())


@router.post(
    "/notifications/{notification_id}/read",
    response_model=ApiResponse[CustomerNotificationView],
)
def customer_notification_read(
    request: Request, notification_id: str
) -> ApiResponse[CustomerNotificationView]:
    """Mark one of the caller's notifications read; return it.

    已读的再标一次不改 `read_at`，照样 200。不是小写 UUID、不存在或属于别的客户都是 404。
    """
    principal = require_customer_writable(request)
    if not is_notification_id(notification_id):
        raise NotificationNotFound
    now = utc_now().replace(microsecond=0)
    with session_scope(require_session_factory(request)) as session:
        # 写入之前锁租户行重查账户状态：依赖只是提前拒绝。
        lock_tenant_for_customer_write(session, principal.tenant_id)
        row = notifications_repository.mark_read(
            session, principal.tenant_id, notification_id, now=now
        )
        if row is None:
            raise NotificationNotFound
        view = customer_notification_view(row)
    return success(view, request_id=current_request_id())


@router.post("/notifications/read-all", response_model=ApiResponse[CustomerNotificationsMarked])
def customer_notifications_read_all(request: Request) -> ApiResponse[CustomerNotificationsMarked]:
    """Mark every unread notification of the caller read; `marked` is how many (0 when none).

    之后才提交的通知仍是未读。
    """
    principal = require_customer_writable(request)
    now = utc_now().replace(microsecond=0)
    with session_scope(require_session_factory(request)) as session:
        # 写入之前锁租户行重查账户状态：依赖只是提前拒绝。
        lock_tenant_for_customer_write(session, principal.tenant_id)
        marked = notifications_repository.mark_all_read(session, principal.tenant_id, now=now)
    return success(CustomerNotificationsMarked(marked=marked), request_id=current_request_id())


@router.get("/statements", response_model=ApiResponse[Page[CustomerStatementSummary]])
def customer_statements(
    request: Request,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> ApiResponse[Page[CustomerStatementSummary]]:
    """The caller's finalized statements, latest period first. None at all is an empty page."""
    principal = require_customer(request)
    # 不看租户当前的 billing_mode：改为内部计量之前的对账单照常列出。
    conditions = (
        MonthlyStatement.tenant_id == principal.tenant_id,
        MonthlyStatement.status == StatementStatus.FINALIZED,
    )
    listing = (
        select(MonthlyStatement)
        .where(*conditions)
        .order_by(MonthlyStatement.period_start.desc(), MonthlyStatement.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    counting = select(func.count()).select_from(MonthlyStatement).where(*conditions)
    with require_session_factory(request)() as session:
        found = session.execute(listing).scalars().all()
        total = session.execute(counting).scalar_one()
        listing_page = Page[CustomerStatementSummary](
            items=[customer_statement_summary(statement) for statement in found],
            page=page,
            page_size=page_size,
            total=total,
        )
    return success(listing_page, request_id=current_request_id())


@router.get("/statements/{statement_id}", response_model=ApiResponse[CustomerStatementDetail])
def customer_statement(request: Request, statement_id: str) -> ApiResponse[CustomerStatementDetail]:
    """One of the caller's finalized statements with its whole snapshot.

    不是小写 UUID、不存在、别的客户的、非 `FINALIZED` 的同是 404，不区分（INV-8）。
    """
    principal = require_customer(request)
    if not is_statement_id(statement_id):
        raise StatementNotFound
    query = select(MonthlyStatement).where(
        MonthlyStatement.tenant_id == principal.tenant_id,
        MonthlyStatement.public_id == statement_id,
        MonthlyStatement.status == StatementStatus.FINALIZED,
    )
    with require_session_factory(request)() as session:
        statement = session.execute(query).scalar_one_or_none()
        if statement is None:
            raise StatementNotFound
        detail = customer_statement_detail(statement)
    return success(detail, request_id=current_request_id())


@router.get("/statements/{statement_id}/download", response_class=StatementPdfResponse)
def customer_statement_download(request: Request, statement_id: str) -> StatementPdfResponse:
    """One of the caller's finalized statements as a PDF attachment; 404 otherwise.

    只读：`DISABLED` 也能下载。不是小写 UUID、不存在、别的客户的、非 `FINALIZED` 的同是 404。
    """
    principal = require_customer(request)
    return statement_pdf_response(
        require_session_factory(request), statement_id, tenant_id=principal.tenant_id
    )


def _log_query_timeout(factory: sessionmaker[Session], tenant_id: int) -> None:
    """One `customer_usage_query_timeout` warning with only `request_id` and the customer.

    不带任何查询参数的值（日期、月份、项目、`event_id`、`conversation_id`）。
    """
    with factory() as session:
        tenant = session.get(Tenant, tenant_id)
        customer_id = None if tenant is None else tenant.public_id
    logger.warning(
        "customer_usage_query_timeout",
        extra={"request_id": current_request_id(), "customer_id": customer_id},
    )
