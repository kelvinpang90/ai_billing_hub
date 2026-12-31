"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.ai_api.anthropic_routes import router as ai_standard_router
from app.ai_api.database import (
    AiDatabaseExecutor,
    create_ai_database_engine,
    create_ai_session_factory,
)
from app.ai_api.held import HeldBuffer, final_held_attempt, held_retry_loop
from app.ai_api.large_requests import LargeRequestSlots
from app.ai_api.openai_routes import router as ai_transcription_router
from app.ai_api.routes import AiRuntime
from app.ai_api.routes import router as ai_messages_router
from app.api.admin_ai_access import router as admin_ai_access_router
from app.api.admin_ai_catalog import router as admin_ai_catalog_router
from app.api.admin_audit import router as admin_audit_router
from app.api.admin_customers import router as admin_customers_router
from app.api.admin_fx_rates import router as admin_fx_rates_router
from app.api.admin_payment_settings import router as admin_payment_settings_router
from app.api.admin_payments import router as admin_payments_router
from app.api.admin_portal_accounts import router as admin_portal_accounts_router
from app.api.admin_pricing_preview import router as admin_pricing_preview_router
from app.api.admin_pricing_rules import router as admin_pricing_rules_router
from app.api.admin_provider_cost_reconciliations import (
    router as admin_provider_cost_reconciliations_router,
)
from app.api.admin_provider_prices import router as admin_provider_prices_router
from app.api.admin_rebills import router as admin_rebills_router
from app.api.admin_statements import router as admin_statements_router
from app.api.admin_subscriptions import router as admin_subscriptions_router
from app.api.admin_usage_analytics import router as admin_usage_analytics_router
from app.api.admin_usage_events import router as admin_usage_events_router
from app.api.admin_wallet_reconciliation import router as admin_wallet_reconciliation_router
from app.api.auth import router as auth_router
from app.api.customer import router as customer_router
from app.api.customer_payments import router as customer_payments_router
from app.api.health import router as health_router
from app.api.integration_usage import router as integration_usage_router
from app.api.internal_alerts import router as internal_alerts_router
from app.api.me import router as me_router
from app.api.payments import router as payments_router
from app.api.two_factor import router as two_factor_router
from app.core.celery_app import RedisNotConfigured, create_celery_app
from app.core.clientip import parse_trusted_proxies
from app.core.config import Settings, get_settings
from app.core.csv_export import ExportLeaseMiddleware
from app.core.database import (
    DatabaseNotConfigured,
    create_database_engine,
    create_session_factory,
)
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.core.nonce import NonceStore
from app.core.ratelimit import TokenBucket
from app.core.shutdown import wait_until_sent
from app.services.integration_auth import SecretCache

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the ASGI app.

    用工厂而不是模块级单例，测试才能拿到互不干扰的实例；API 保持无状态，
    共享状态一律放 Redis / DB（spec §100）。
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def ai_lifespan(application: FastAPI):
        runtime: AiRuntime | None = None
        retry_task: asyncio.Task[None] | None = None
        if settings.database_url:
            engine = create_ai_database_engine(
                settings.database_url,
                threads=settings.ai_db_threads,
                pool_timeout_seconds=settings.ai_db_pool_timeout_seconds,
                connect_timeout_seconds=settings.ai_db_connect_timeout_seconds,
                rw_timeout_seconds=settings.ai_db_rw_timeout_seconds,
            )
            runtime = AiRuntime(
                engine=engine,
                session_factory=create_ai_session_factory(engine),
                executor=AiDatabaseExecutor(
                    threads=settings.ai_db_threads, queue_max=settings.ai_db_queue_max
                ),
                held_buffer=HeldBuffer(settings.ai_held_buffer_max),
                key_file=settings.ai_anthropic_key_file,
                large_requests=LargeRequestSlots(
                    threshold_bytes=settings.ai_standard_large_request_bytes,
                    slots=settings.ai_standard_large_request_slots,
                    wait_seconds=settings.ai_standard_large_request_wait_seconds,
                ),
                openai_key_file=settings.ai_openai_key_file,
            )
            application.state.ai_runtime = runtime
            retry_task = asyncio.create_task(
                held_retry_loop(
                    runtime.held_buffer,
                    runtime.executor,
                    runtime.session_factory,
                    retry_seconds=settings.ai_held_retry_seconds,
                    timeout_seconds=(
                        settings.ai_db_pool_timeout_seconds
                        + settings.ai_db_connect_timeout_seconds
                        + settings.ai_db_rw_timeout_seconds
                    ),
                )
            )
        else:
            application.state.ai_runtime = None
        try:
            yield
        finally:
            if retry_task is not None:
                retry_task.cancel()
                try:
                    await retry_task
                except asyncio.CancelledError:
                    pass
            if runtime is not None:
                try:
                    await final_held_attempt(
                        runtime.held_buffer,
                        runtime.executor,
                        runtime.session_factory,
                        timeout_seconds=min(
                            5,
                            settings.ai_db_pool_timeout_seconds
                            + settings.ai_db_connect_timeout_seconds
                            + settings.ai_db_rw_timeout_seconds,
                        ),
                    )
                except TimeoutError:
                    # 设计 §2「停机前最后一次落库」：5 秒到点就放弃，剩下的条目只留 CRITICAL 日志。
                    pass
                finally:
                    runtime.executor.shutdown()
                    runtime.engine.dispose()
            # 放在最后：上面的落库不等慢客户端，等到被强制停止也不丢别的东西。
            await wait_until_sent()

    app = FastAPI(
        title="Acuven Central AI Billing Platform",
        debug=settings.debug,
        lifespan=ai_lifespan,
    )
    # 中间件要在异常处理器之前装：处理器要读中间件绑上的 request_id，
    # 才能把它写进 §107 的信封。
    app.add_middleware(RequestContextMiddleware)
    register_error_handlers(app)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(two_factor_router)
    # 当前用户与客户门户（设计闸门 #368 v12 §2）：`/api/v1/me` 刻意不在 `/api/v1/auth/` 下。
    app.include_router(me_router)
    app.include_router(customer_router)
    # 客户的充值选项、支付列表与详情（AIH-TASK-190，设计闸门 #587 v3 §2「客户接口」）：
    # 只读，与开关无关，总是注册。
    app.include_router(customer_payments_router)
    app.include_router(admin_customers_router)
    # 管理端门户账号（AIH-TASK-094，设计闸门 #368 v12 §2）。
    app.include_router(admin_portal_accounts_router)
    app.include_router(admin_audit_router)
    app.include_router(admin_ai_catalog_router)
    app.include_router(admin_ai_access_router)
    app.include_router(admin_provider_prices_router)
    app.include_router(admin_pricing_rules_router)
    app.include_router(admin_fx_rates_router)
    # 供应商成本对账（AIH-TASK-245，设计闸门 #755 v1 §2「管理端接口」）。
    app.include_router(admin_provider_cost_reconciliations_router)
    app.include_router(admin_pricing_preview_router)
    # 用量事件的重新入队（AIH-TASK-032）；查询接口以后加在同一个路由器上。
    app.include_router(admin_usage_events_router)
    app.include_router(admin_usage_analytics_router)
    # 已计费用量的 Rebill：预览、确认、列表与详情
    # （AIH-TASK-256，设计闸门 #830 v12 §2「管理端接口」）。
    app.include_router(admin_rebills_router)
    # 钱包核对的只读视图（AIH-TASK-134，设计闸门 #474 v13 §2「管理端接口」）。
    app.include_router(admin_wallet_reconciliation_router)
    # 月度对账单的列表、详情与按客户补生成（AIH-TASK-159，设计闸门 #565 v6 §2「管理端接口」）。
    app.include_router(admin_statements_router)
    # 项目订阅的开通、改条款、取消、撤回与查看（AIH-TASK-322，设计闸门 #952 v9 §2.5）：
    # 合并即开放开通（§8「顺序」）。
    app.include_router(admin_subscriptions_router)
    # 管理端支付的列表、详情与复核结案（AIH-TASK-183，设计闸门 #585 v3 §2「管理端接口」）：
    # 与开关无关，总是注册。
    app.include_router(admin_payments_router)
    # 管理端支付设置的读取与整体替换（AIH-TASK-191，设计闸门 #587 v3 §2「管理端接口」）：
    # 与开关无关，总是注册。
    app.include_router(admin_payment_settings_router)
    # 集成方的签名接口：错误信封多一个顶层 `retryable`（app/core/errors.py）。
    app.include_router(integration_usage_router)
    # 支付回调与客户建单（AIH-TASK-177，设计闸门 #580 v3 §2）：只在开关打开时注册，
    # 关闭时两个路径都是 404。
    if settings.payments_enabled:
        app.include_router(payments_router)
    # 机器接口，不在 /api/ 下、不套信封（app/api/internal_alerts.py）。
    app.include_router(internal_alerts_router)
    app.include_router(ai_messages_router)
    # 标准接口（设计闸门 #911 v7 §2）：错误正文用 Anthropic SDK 的形状，只影响这一个路径。
    app.include_router(ai_standard_router)
    # 语音转写（设计闸门 #927 v3 §2.1）：错误正文用 OpenAI SDK 的形状，只影响这一个路径；
    # `/openai/` 下其他路径没有路由，是应用现有的 404。
    app.include_router(ai_transcription_router)
    # ⚠️ 必须是最后一个 add_middleware（最外层）：客户导出的租约只在这里、整个请求结束时释放
    # （设计闸门 #435 v10 §2「上限与资源边界」）。没有放进 token 的请求它什么都不做。
    app.add_middleware(ExportLeaseMiddleware)

    app.state.settings = settings
    # 进程内限流兜底（主控是 nginx 的 limit_req，见 deploy/nginx/billing.conf）。
    # 每个应用实例一个桶：它是瞬时状态，重启清空可接受 —— 失效模式是退化到
    # nginx 那一层，而不是安全控制消失。
    # 只有直连对端落在这里时才采信 X-Forwarded-For（见 app/core/clientip.py）。
    app.state.trusted_proxies = parse_trusted_proxies(settings.trusted_proxies)
    app.state.auth_rate_limiter = TokenBucket(
        per_minute=settings.auth_rate_limit_per_minute,
        burst=settings.auth_rate_limit_burst,
    )
    # 摄取端点的两样进程级状态（设计闸门 #176 v8 §2）：解密结果缓存（只在内存，重启清空），
    # 与 nonce 用的 Redis 连接池（超时 0.2 秒；没配 Redis 时每个请求放行并记 WARNING）。
    app.state.secret_cache = SecretCache()
    app.state.nonce_store = NonceStore.from_settings(settings)
    if not settings.jwt_secret_file.strip():
        # 与「没配数据库」同一种处置：照常启动让存活探针能应答，但把缺失说清楚。
        # 认证端点会明确返回 AUTH_NOT_CONFIGURED，而不是签出一个临时密钥——
        # 临时密钥会让配置缺失变成静默的。
        logger.warning("Starting without a JWT signing key; authentication will refuse to serve")
    # 没配数据库不等于起不来。**存活探针必须能应答**，`/readyz` 会明确报
    # DATABASE_NOT_CONFIGURED —— 启动时直接崩掉的话，一个配置笔误会让容器
    # 进入重启循环，而日志里只有一行没人看得见的堆栈。
    try:
        engine = create_database_engine(settings)
    except DatabaseNotConfigured:
        logger.warning("Starting without a database; /readyz will report not configured")
        app.state.engine = None
        app.state.session_factory = None
    else:
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)

    # ⚠️ 这个 Celery 实例在 API 进程里**只用来发投递触发**，一个任务也不执行。
    # 没有 broker 时它是 None，而那**不是**故障：outbox 行已经在库里，周期恢复
    # 任务会补投（spec §74.6、Invariant 14）。唯一的后果是那封信晚一点到。
    try:
        app.state.celery_app = create_celery_app(settings)
    except RedisNotConfigured:
        logger.warning("Starting without a broker; outbox delivery falls back to periodic recovery")
        app.state.celery_app = None
    return app


app = create_app()
