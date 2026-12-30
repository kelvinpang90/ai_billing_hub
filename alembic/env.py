"""Alembic environment.

连接串从 `app.core.config` 读（`BILLING_DATABASE_URL`），**不从 `alembic.ini`
读** —— 仓库是公开的，配置只许有一个入口，而且那个入口不落盘。
"""

from __future__ import annotations

from sqlalchemy import engine_from_config, event, pool

from alembic import context
from app.ai_api import models as _ai_client_key_models  # noqa: F401  (registers AI client keys)
from app.ai_api import outbox as _ai_outbox_models  # noqa: F401  (registers AI usage outbox)
from app.core.config import get_settings

# 必须 import 所有模型模块，`Base.metadata` 才是完整的；否则 autogenerate 会把
# 没被 import 的表当成「已删除」，生成一个 drop table 的迁移。
from app.models import (
    ai_catalog as _ai_catalog_models,  # noqa: F401  (registers the five catalog tables)
)
from app.models import (
    auth as _auth_models,  # noqa: F401  (registers users/refresh_tokens/audit_logs)
)
from app.models import (
    fx_rates as _fx_rate_models,  # noqa: F401  (registers the three fx rate tables)
)
from app.models import (
    integration as _integration_models,  # noqa: F401  (registers the two integration tables)
)
from app.models import (
    notifications as _notification_models,  # noqa: F401  (registers notifications)
)
from app.models import (
    payment_settings as _payment_settings_models,  # noqa: F401  (registers payment_settings)
)
from app.models import (
    payments as _payment_models,  # noqa: F401  (registers payments/payment_gateway_events)
)
from app.models import (
    pricing_rules as _pricing_rule_models,  # noqa: F401  (registers the three pricing rule tables)
)
from app.models import (
    provider_cost_reconciliations as _provider_cost_models,  # noqa: F401  (registers the table)
)
from app.models import (
    provider_prices as _provider_price_models,  # noqa: F401  (registers the two price tables)
)
from app.models import (
    receipts as _receipt_models,  # noqa: F401  (registers payment_receipts/receipt_number_series)
)
from app.models import (
    statements as _statement_models,  # noqa: F401  (registers monthly_statements)
)
from app.models import (
    subscriptions as _subscription_models,  # noqa: F401  (registers the three subscription tables)
)
from app.models import (
    tax_policy as _tax_policy_models,  # noqa: F401  (registers the two tax policy tables)
)
from app.models import (
    tenancy as _tenancy_models,  # noqa: F401  (registers tenants/projects)
)
from app.models import (
    usage as _usage_models,  # noqa: F401  (registers usage_events/usage_event_conflicts)
)
from app.models import (
    usage_rebills as _usage_rebill_models,  # noqa: F401  (registers the two rebill tables)
)
from app.models import (
    wallet as _wallet_models,  # noqa: F401  (registers wallets/wallet_transactions)
)
from app.models import (
    wallet_reconciliation as _reconciliation_models,  # noqa: F401  (registers runs/findings)
)
from app.models.base import Base  # noqa: F401  (imported for metadata side effects)

config = context.config
target_metadata = Base.metadata

# 设计闸门 #916 v11 §2.6「等锁上限 3 秒」：MySQL 的 lock_wait_timeout
# 默认一年，一条 ALTER 等在长事务后面时，后来的查询（包括 AI 鉴权）
# 全排在它后面。3 秒低于 AI 读写库的 5 秒时限；等不到就失败，旧版本继续跑。
MIGRATION_LOCK_WAIT_TIMEOUT_SECONDS = 3


def _limit_lock_wait(dbapi_connection, _connection_record) -> None:
    """Session-level `lock_wait_timeout`, set on the raw DBAPI connection as it is made.

    ⚠️ 不能在 `connectable.connect()` 之后用 `connection.execute` 设：
    SQLAlchemy 会因此自动开启事务，`context.begin_transaction()` 见到
    已有事务就不再提交，`alembic_version` 随连接关闭被回滚。
    这里直接走 DBAPI 游标，`SET` 不开启 MySQL 事务。
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"SET SESSION lock_wait_timeout = {MIGRATION_LOCK_WAIT_TIMEOUT_SECONDS}")
    finally:
        cursor.close()


def _database_url() -> str:
    url = get_settings().database_url
    if not url:
        raise RuntimeError(
            "BILLING_DATABASE_URL is not set; alembic cannot run without a target database."
        )
    return url


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of executing it (`alembic upgrade --sql`)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _database_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    if connectable.dialect.name == "mysql":
        event.listen(connectable, "connect", _limit_lock_wait)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            # 列类型变更默认不被 autogenerate 检测到 —— 对一个金额必须是
            # DECIMAL(20,8) 的系统来说，那正是最不能漏的一类变更。
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
