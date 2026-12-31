"""Tenant and project identity tables (spec §75, §76; docs/database-schema.md).

AIH-TASK-004 只建了身份与归属字段。AIH-TASK-005（设计闸门 #88）在 `tenants` 上
加了由余额驱动的 `billing_status`、`status_version` 与 `low_balance_threshold`；
币种由 `wallets.currency` 承载，不在租户上重复。AIH-TASK-020（设计闸门 #136 v2）
加了管理员控制的 `account_status`（迁移 0009）。AIH-TASK-047（设计闸门 #241 v6）加了
项目的 `integration_status`、`status_webhook_url` 与租户的 `status_changed_at`（迁移 0020）；
AIH-TASK-048 加了有效状态的唯一公式 `compose_effective_status`。集成状态与地址的写路径归
后续任务。

⚠️ `backend_base_url` 不建（设计 #241 §1）；webhook 密钥列由 `project_webhook_secrets` 取代。
清单与理由见 `docs/database-schema.md`「尚未建的列」。

对外只用 `public_id`（uuid4 字符串），内部自增 `id` 不出库（spec §115：猜不到
别人的 tenant ID）。时间一律不带时区的 UTC（spec §109），由调用方传入。
"""

from __future__ import annotations

import datetime as dt
import enum
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import MONEY_PRECISION, MONEY_SCALE, Base

# 与 app/models/auth.py 同一个写法：生产 MySQL 要 BIGINT，而内存 SQLite 只对
# `INTEGER PRIMARY KEY` 自增。
_PrimaryKey = BigInteger().with_variant(Integer, "sqlite")
_ForeignKeyInt = BigInteger().with_variant(Integer, "sqlite")

# uuid4 的规范字符串形式恰好 36 个字符，定长。
_PUBLIC_ID_LENGTH = 36

# 枚举列宽写死，理由见 app/models/auth.py 的 `_ENUM_LENGTH`。
_ENUM_LENGTH = 64


class BillingStatus(enum.StrEnum):
    """由余额驱动的计费状态（spec §7 第 8–10 条、§24；设计闸门 #88）。

    余额 > 0 为 `ACTIVE`，≤ 0 为 `SUSPENDED` —— **正好为 0 也是暂停**。
    只由 `app/repositories/wallet.py` 的 `post_transaction` 改变。管理员控制的
    `account_status` 是另一维（`AccountStatus`）。
    """

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"


class BillingMode(enum.StrEnum):
    """How usage affects the wallet. Internal mode is assigned only by controlled provisioning."""

    PREPAID = "PREPAID"
    INTERNAL_METERED_ONLY = "INTERNAL_METERED_ONLY"


class AccountStatus(enum.StrEnum):
    """管理员控制的账户生命周期（spec §24、§56；设计闸门 #136 v2）。

    与 `BillingStatus` 互相独立，共用 `status_version`。只由
    `app/services/account_status.py` 改变。本任务只产生 `ENABLED` / `DISABLED`：
    `PENDING_ACTIVATION` 没有产生路径（V1 没有自助注册），`CLOSED` 归关户任务 ——
    两者都是合法取值，免得以后再改列与 CHECK。
    """

    PENDING_ACTIVATION = "PENDING_ACTIVATION"
    ENABLED = "ENABLED"
    DISABLED = "DISABLED"
    CLOSED = "CLOSED"


class IntegrationStatus(enum.StrEnum):
    """项目的集成状态（spec §24、§25；设计闸门 #241 v6）。

    已有与新建的项目都是 `ENABLED`。`DISABLED` 的项目不推送状态 webhook、有效状态为
    `BLOCK_AI`；跃迁与合成归后续任务（设计 §8 拆分第 2、3 项）。
    """

    ENABLED = "ENABLED"
    DISABLED = "DISABLED"


class EffectiveStatus(enum.StrEnum):
    """集成方据以放行或拦截 AI 调用的合成结果（spec §24；设计闸门 #241 v6 §2）。"""

    ALLOW_AI = "ALLOW_AI"
    BLOCK_AI = "BLOCK_AI"


class ReasonCode(enum.StrEnum):
    """`BLOCK_AI` 的原因（设计 #241 §2「有效状态合成」）；`ALLOW_AI` 时没有原因码。

    ⚠️ 只给集成方后端，不给终端用户（设计 §6）。
    """

    ACCOUNT_CLOSED = "ACCOUNT_CLOSED"
    ACCOUNT_DISABLED = "ACCOUNT_DISABLED"
    ACCOUNT_PENDING_ACTIVATION = "ACCOUNT_PENDING_ACTIVATION"
    PROJECT_INTEGRATION_DISABLED = "PROJECT_INTEGRATION_DISABLED"
    BALANCE_NOT_POSITIVE = "BALANCE_NOT_POSITIVE"


def compose_effective_status(
    account_status: AccountStatus,
    billing_status: BillingStatus,
    billing_mode: BillingMode,
    integration_status: IntegrationStatus,
    *,
    allowance_available: bool,
) -> tuple[EffectiveStatus, ReasonCode | None]:
    """The one formula for the effective status (design #241 §2): first match blocks.

    ⚠️ 判定顺序固定：管理员动作（账户 1–3、项目 4）排在余额（5）前面，充值后集成方看到的
    仍是管理员停用的原因（spec §24：充值不得重开被管理员停用的租户 / 项目）。内部计量的
    租户不受余额停用影响。

    `allowance_available` 是本项目未结束订阅已公布的「有额度」（设计闸门 #952 v9 §2.4），
    只在余额那一步起作用：有额度也不能绕过管理员的停用。必填、不设默认值：漏传时类型检查报错。
    按项目的调用方从 `app/repositories/subscriptions.py` 读；租户级的出站事件一律传 `False`。
    """
    if account_status is AccountStatus.CLOSED:
        return EffectiveStatus.BLOCK_AI, ReasonCode.ACCOUNT_CLOSED
    if account_status is AccountStatus.DISABLED:
        return EffectiveStatus.BLOCK_AI, ReasonCode.ACCOUNT_DISABLED
    if account_status is AccountStatus.PENDING_ACTIVATION:
        return EffectiveStatus.BLOCK_AI, ReasonCode.ACCOUNT_PENDING_ACTIVATION
    if integration_status is IntegrationStatus.DISABLED:
        return EffectiveStatus.BLOCK_AI, ReasonCode.PROJECT_INTEGRATION_DISABLED
    if (
        billing_mode is BillingMode.PREPAID
        and billing_status is not BillingStatus.ACTIVE
        and not allowance_available
    ):
        return EffectiveStatus.BLOCK_AI, ReasonCode.BALANCE_NOT_POSITIVE
    return EffectiveStatus.ALLOW_AI, None


def ai_service_enabled(tenant: Tenant, *, allowance_available: bool) -> bool:
    """Internal tenants bypass balance suspension, never an admin or safety disable.

    租户级：项目维度按 `ENABLED` 传入 `compose_effective_status`，不另写一份公式（设计 §2）。
    `allowance_available` 原样传给公式，必填（设计闸门 #952 v9 §2.4）。
    """
    effective, _reason = compose_effective_status(
        tenant.account_status,
        tenant.billing_status,
        tenant.billing_mode,
        IntegrationStatus.ENABLED,
        allowance_available=allowance_available,
    )
    return effective is EffectiveStatus.ALLOW_AI


# 与迁移 0009 的列宽一致（设计 §2「数据库」）。
_ACCOUNT_STATUS_LENGTH = 32
# 与迁移 0020 的列宽一致（设计闸门 #241 §2「数据库」）。
_INTEGRATION_STATUS_LENGTH = 16
STATUS_WEBHOOK_URL_LENGTH = 2048


class Tenant(Base):
    """spec §75: identity columns plus the balance-driven billing status."""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(CHAR(_PUBLIC_ID_LENGTH), unique=True, nullable=False)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # ⚠️ contact_name / email / phone 是个人数据（REQ-PRIV-001）：不进日志、不进
    # 异常消息。email 是联系邮箱不是登录账号，**刻意不唯一**：同一联系人可以
    # 对应多家公司。
    contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # ⚠️ 这两列只经 `post_transaction` 改变，与账本行同一事务（INV-13）。
    # 新租户余额为 0，按 spec §7 第 10 条就是 SUSPENDED；充值使余额 > 0 后
    # 自动变成 ACTIVE。
    billing_status: Mapped[BillingStatus] = mapped_column(
        Enum(BillingStatus, native_enum=False, length=_ENUM_LENGTH),
        nullable=False,
        default=BillingStatus.SUSPENDED,
    )
    billing_mode: Mapped[BillingMode] = mapped_column(
        Enum(BillingMode, native_enum=False, length=32),
        nullable=False,
        default=BillingMode.PREPAID,
        server_default=BillingMode.PREPAID.value,
    )
    # ⚠️ 只经 `app/services/account_status.py` 改变，在租户行锁内与 `status_version`、
    # 审计、outbox 同一事务（INV-13）。已有与新建的租户都是 ENABLED（设计 §9）。
    account_status: Mapped[AccountStatus] = mapped_column(
        Enum(AccountStatus, native_enum=False, length=_ACCOUNT_STATUS_LENGTH),
        nullable=False,
        default=AccountStatus.ENABLED,
        server_default=AccountStatus.ENABLED.value,
    )
    # 只增不减（spec §24）：每次真实跃迁都 +1。⚠️ 唯一入口是
    # `app/repositories/tenancy.py` 的 `bump_status_version`，只在租户行锁内调用。
    status_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 最近一次状态跃迁的时刻（迁移 0020）。旧行为空，读取时回退到 `created_at`。
    status_changed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # 金额列，与 `Money` 同精度。NULL = 不发低余额事件。
    low_balance_threshold: Mapped[Decimal | None] = mapped_column(
        Numeric(MONEY_PRECISION, MONEY_SCALE, asdecimal=True),
        nullable=True,
    )

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    # ⚠️ 条件文本与迁移 0006 / 0009 逐字一致（空白除外），test_migrations.py 比对两边。
    __table_args__ = (
        CheckConstraint(
            "billing_status IN ('ACTIVE', 'SUSPENDED')",
            name="ck_tenants_billing_status",
        ),
        CheckConstraint(
            "billing_mode IN ('PREPAID', 'INTERNAL_METERED_ONLY')",
            name="ck_tenants_billing_mode",
        ),
        CheckConstraint(
            "account_status IN ('PENDING_ACTIVATION', 'ENABLED', 'DISABLED', 'CLOSED')",
            name="ck_tenants_account_status",
        ),
        CheckConstraint("status_version >= 0", name="ck_tenants_status_version"),
        CheckConstraint(
            "low_balance_threshold IS NULL OR low_balance_threshold >= 0",
            name="ck_tenants_low_balance_threshold",
        ),
    )


class Project(Base):
    """spec §76, identity and ownership columns only; `description` per §57."""

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(CHAR(_PUBLIC_ID_LENGTH), unique=True, nullable=False)
    # ⚠️ RESTRICT 而不是 CASCADE：项目将来挂着钱包扣费、用量与账本，删租户时
    # 级联删掉它们等于删财务记录。要删租户，先显式处理它的项目。
    tenant_id: Mapped[int] = mapped_column(
        _ForeignKeyInt, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # 迁移 0020：已有项目回填 ENABLED。
    integration_status: Mapped[IntegrationStatus] = mapped_column(
        Enum(IntegrationStatus, native_enum=False, length=_INTEGRATION_STATUS_LENGTH),
        nullable=False,
        default=IntegrationStatus.ENABLED,
        server_default=IntegrationStatus.ENABLED.value,
    )
    # ⚠️ 路径里可能带集成方的令牌：不进日志、审计与异常消息（设计 #241 §6）。
    status_webhook_url: Mapped[str | None] = mapped_column(
        String(STATUS_WEBHOOK_URL_LENGTH), nullable=True
    )

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        # 按租户列项目的查询走这条索引。
        Index("ix_projects_tenant_id", "tenant_id"),
        # ⚠️ 条件文本与迁移 0020 逐字一致（空白除外），test_migrations.py 比对两边。
        CheckConstraint(
            "integration_status IN ('ENABLED', 'DISABLED')",
            name="ck_projects_integration_status",
        ),
        # `id` 本来就唯一；这个约束只为让 `integration_credentials` 的复合外键
        # `(project_id, tenant_id)` 成立：凭据行的租户与项目所属租户由数据库保证一致
        # （INV-8；AIH-TASK-012，迁移 0007）。
        UniqueConstraint("id", "tenant_id", name="uq_projects_id_tenant"),
    )
