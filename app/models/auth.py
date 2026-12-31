"""Authentication tables (spec §53, §54, §66, §74).

表名照 spec §74 的清单：`users` / `refresh_tokens` / `audit_logs`。
`two_factor_settings` 与 `recovery_codes` 归 T0.8b，`password_reset_tokens`
与 `domain_outbox` 归 T0.8d（设计闸门 Issue #32 v5）。

⚠️ **时间一律 UTC**（spec §109）。列上不带时区：MySQL 的 `DATETIME` 本来就
不存时区，而 compose 里的 MySQL 已经钉死 `--default-time-zone=+00:00`。
展示层再转 Asia/Kuala_Lumpur。
"""

from __future__ import annotations

import datetime as dt
import enum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models import tenancy as _tenancy_models  # noqa: F401 - users.tenant_id 指向 tenants
from app.models.base import Base

# ⚠️ SQLite 只对 `INTEGER PRIMARY KEY` 做自增 —— `BIGINT` 主键在 SQLite 上拿不到
# 自增值，插入时直接撞 NOT NULL。生产是 MySQL，要的是 BIGINT（用户与审计行的
# 数量会超过 32 位）；而单元测试跑在内存 SQLite 上。`with_variant` 让两边各取
# 所需，且**不需要在测试里写特例**。
_PrimaryKey = BigInteger().with_variant(Integer, "sqlite")
_ForeignKeyInt = BigInteger().with_variant(Integer, "sqlite")

# ⚠️ 枚举列的宽度**必须写死**。
#
# `Enum(native_enum=False)` 生成的 VARCHAR 宽度默认按**建表那一刻最长的成员**
# 算。往枚举里加一个更长的值不会有任何提示，直到真 MySQL 在插入时报
# `Data too long for column`。而**单元测试看不见它** —— SQLite 根本不强制
# VARCHAR 长度，所以整套用例照样全绿。T0.8b 上真踩过一次：加了
# `RECOVERY_CODES_REGENERATED`（26 字符），列还是按 `LOGIN_FAILED`（12）建的。
#
# 写死一个宽裕的宽度之后，加枚举值不再需要配一次 ALTER。
_ENUM_LENGTH = 64


class UserRole(enum.StrEnum):
    """spec §51：一套认证同时服务 ADMIN 与 CUSTOMER，角色只决定可见的路由。

    ⚠️ **授权必须由后端独立强制执行**，前端藏菜单不构成任何访问控制。
    CUSTOMER 是客户门户账号，挂在某个租户上（`User.tenant_id`），唯一的创建入口是
    管理员开通门户账号：见设计闸门 #368 v10（docs/design/AIH-TASK-089-customer-portal-auth.md）。
    ADMIN 不属于任何租户，由 `ck_users_admin_no_tenant` 强制。

    ADMIN_READONLY 是只读管理员（设计闸门 #886 v2 §2）：管理端只放行 GET / HEAD，与 ADMIN
    一样强制 2FA、不属于任何租户。只能由 `python -m app.cli admin-role` 在 ADMIN 与它之间切换。
    列是写死宽度的 VARCHAR、没有 CHECK，加值不需要迁移。
    """

    ADMIN = "ADMIN"
    ADMIN_READONLY = "ADMIN_READONLY"
    CUSTOMER = "CUSTOMER"


# 管理员角色（设计闸门 #886 v2 §2）：强制 2FA 的判断用它。⚠️ 能否写由 `require_admin` 按方法判定，
# 不要拿它当「能进管理端写接口」的条件。
ADMIN_ROLES = frozenset({UserRole.ADMIN, UserRole.ADMIN_READONLY})


class UserStatus(enum.StrEnum):
    """账号状态。ADMIN 只有 `ACTIVE` / `DISABLED`；`INVITED` 只属于 CUSTOMER（已开通、
    未接受邀请，`ck_users_invited_customer`），状态机见设计闸门 #368 v10 §4。
    """

    ACTIVE = "ACTIVE"
    INVITED = "INVITED"
    DISABLED = "DISABLED"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    # 320 = 邮箱地址的规范上限（本地部分 64 + @ + 域名 255）。
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    # Argon2id 的完整编码串，**参数嵌在里面**，所以以后能逐个升级开销参数。
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, native_enum=False, length=_ENUM_LENGTH), nullable=False
    )
    status: Mapped[UserStatus] = mapped_column(
        Enum(UserStatus, native_enum=False, length=_ENUM_LENGTH),
        nullable=False,
        default=UserStatus.ACTIVE,
    )

    # ⚠️ 这个计数器同时统计密码失败与（T0.8b 之后的）TOTP 失败。分开计数只会
    # 多一个能被分别耗尽的额度。清零的触发点是**令牌真的发出去了**，不是
    # 「某一个因子过了」—— 否则知道密码的人可以无限次猜验证码。
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # ⚠️ 递增锁定的档位。**它刻意不随锁到期而清零** —— `failed_login_count` 会清
    # （否则锁一解开下一次失败立刻又达阈值），但档位必须留着，否则每一轮锁定
    # 都是同样的 15 分钟，攻击者每 15 分钟白拿一轮 5 次猜测窗口，**永远不会被
    # 真正挡住**。只有完整认证成功才清零。
    lockout_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # 密码版本号（设计闸门 #369 v6 §2「核心规则」，迁移 0024）。
    # 签发令牌时写进令牌（JWT 的 `pwv`、刷新令牌行的同名列），使用时
    # 与这里的当前值比较，不等即无效 —— 改密码因此让之前的全部会话失效。
    # ⚠️ **只在由本人设置新密码时 +1**：在已经 `SELECT … FOR UPDATE`
    # 锁住本行的事务里 `password_version = password_version + 1`。
    # 只增不减；新建用户为 0。
    password_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # 门户账号所属的租户（设计闸门 #368 v10 §2，迁移 0025）。ADMIN 为 NULL；
    # CUSTOMER 只在开通时写，之后没有任何接口能改它。⚠️ 「CUSTOMER 必须有租户」
    # 刻意不是数据库约束（设计 §9 备选 F）：`require_customer` 拒绝没有租户的 CUSTOMER。
    tenant_id: Mapped[int | None] = mapped_column(
        _ForeignKeyInt,
        ForeignKey("tenants.id", ondelete="RESTRICT", name="fk_users_tenant"),
        nullable=True,
    )
    # 客户第一次接受邀请的时刻。重新启用时据此回到 `INVITED`（为空）或 `ACTIVE`。
    activated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    refresh_tokens: Mapped[list[RefreshToken]] = relationship(back_populates="user")

    # ⚠️ 条件文本与迁移 0024 / 0025 逐字一致（空白除外），test_migrations.py 比对两边。
    __table_args__ = (
        CheckConstraint("password_version >= 0", name="ck_users_password_version"),
        # spec §52「一个客户一个门户账号」的数据库兜底；ADMIN 的 NULL 不受限。
        UniqueConstraint("tenant_id", name="uq_users_tenant"),
        CheckConstraint("role = 'CUSTOMER' OR tenant_id IS NULL", name="ck_users_admin_no_tenant"),
        CheckConstraint("status IN ('ACTIVE', 'INVITED', 'DISABLED')", name="ck_users_status"),
        CheckConstraint(
            "status <> 'INVITED' OR role = 'CUSTOMER'", name="ck_users_invited_customer"
        ),
    )


class RefreshToken(Base):
    """One row per issued refresh token. Rotation inserts a new row in the same family."""

    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        _ForeignKeyInt, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # 一次登录 = 一个家族。轮换沿用同一个 family_id，所以检测到重放时可以
    # **一次吊销整条链**，而不是只吊销被重放的那一个。
    family_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # SHA-256 十六进制。UNIQUE 既是查找索引，也是并发下的兜底。
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)

    issued_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 非空 = 已经被换过一次。再被提交就是重放。
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # 签发这一行时用户的 `password_version`（设计闸门 #369 v6 §2，迁移 0024）：
    # 取自验证密码时读到的用户行，或被轮换的上一行，不在签发时重新读用户。
    # 与 `users.password_version` 不等即无效；那边只在由本人设置新密码时 +1。
    # 已有行与旧代码插入的行取 0。
    password_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    user: Mapped[User] = relationship(back_populates="refresh_tokens")

    __table_args__ = (
        Index("ix_refresh_tokens_family", "user_id", "family_id"),
        # ⚠️ 条件文本与迁移 0024 一致（空白除外），test_migrations.py 比对两边。
        CheckConstraint("password_version >= 0", name="ck_refresh_tokens_password_version"),
    )


class AuditAction(enum.StrEnum):
    """spec §66 的动作清单，本任务只落地登录相关的几项。

    其余（`CUSTOMER_UPDATE`、`PROJECT_UPDATE` 等）在实现它们的那个任务里加 ——
    **不预先把整张清单塞进来**：没有写入方的枚举值会让人以为那件事已经在记了。
    """

    LOGIN = "LOGIN"
    LOGIN_FAILED = "LOGIN_FAILED"
    LOGOUT = "LOGOUT"
    TOKEN_REUSED = "TOKEN_REUSED"
    USER_CREATED = "USER_CREATED"
    TWO_FACTOR_ENABLED = "TWO_FACTOR_ENABLED"
    RECOVERY_CODES_REGENERATED = "RECOVERY_CODES_REGENERATED"
    PASSWORD_RESET_REQUESTED = "PASSWORD_RESET_REQUESTED"
    PASSWORD_RESET = "PASSWORD_RESET"
    # AIH-TASK-005（设计闸门 #88）：写入方都是 app/repositories/wallet.py 的
    # post_transaction，与账本行同一事务。
    WALLET_ADJUSTMENT_POSTED = "WALLET_ADJUSTMENT_POSTED"
    TENANT_BILLING_STATUS_CHANGED = "TENANT_BILLING_STATUS_CHANGED"
    # AIH-TASK-006（设计闸门 #96）：写入方都是 app/services/customers.py，与所建的行
    # 同一事务。`PROJECT_CREATE` 不在 spec §66 的清单里（那里只有 `PROJECT_UPDATE`），
    # 按 §124「所有动作都有审计」补上，偏离记在 docs/TODO.md。
    CUSTOMER_CREATE = "CUSTOMER_CREATE"
    PROJECT_CREATE = "PROJECT_CREATE"
    # AIH-TASK-009：写入方是 app/services/customers.py 的 update_customer，与客户行同一
    # 事务。列是写死宽度的 VARCHAR、没有 CHECK，加值不需要迁移。
    CUSTOMER_UPDATE = "CUSTOMER_UPDATE"
    INTERNAL_BILLING_MODE_SET = "INTERNAL_BILLING_MODE_SET"
    # AIH-TASK-012（设计闸门 #118）：写入方都是 app/services/integration_access.py，与凭据行
    # 同一事务。前后状态里永远没有 secret、密文与主密钥版本。
    API_KEY_CREATE = "API_KEY_CREATE"
    API_KEY_ROTATE = "API_KEY_ROTATE"
    API_KEY_REVOKE = "API_KEY_REVOKE"
    # AIH-TASK-019（设计闸门 #135）：写入方都是 app/services/webhook_signing.py，与密钥行
    # 同一事务。三个都不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在
    # docs/TODO.md。前后状态里永远没有 secret、密文与主密钥版本。
    WEBHOOK_SECRET_ISSUE = "WEBHOOK_SECRET_ISSUE"
    WEBHOOK_SECRET_ACTIVATE = "WEBHOOK_SECRET_ACTIVATE"
    WEBHOOK_SECRET_RETIRE = "WEBHOOK_SECRET_RETIRE"
    # AIH-TASK-020（设计闸门 #136）：写入方是 app/services/account_status.py，与租户状态、
    # `status_version` 与 outbox 同一事务。一个动作名覆盖账户状态的全部跃迁，对 spec §66 的
    # `TENANT_SUSPEND` / `TENANT_REACTIVATE` 的映射记在 docs/TODO.md。
    TENANT_ACCOUNT_STATUS_CHANGED = "TENANT_ACCOUNT_STATUS_CHANGED"
    # AIH-TASK-025（设计闸门 #163）：写入方都是 app/services/ai_catalog.py，与目录行同一
    # 事务，不写 outbox。八个都不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，
    # 记在 docs/TODO.md。前后状态里指向一律用模型 code，不用内部 id。
    USAGE_METER_TYPE_CREATE = "USAGE_METER_TYPE_CREATE"
    USAGE_METER_TYPE_UPDATE = "USAGE_METER_TYPE_UPDATE"
    AI_PROVIDER_CREATE = "AI_PROVIDER_CREATE"
    AI_PROVIDER_UPDATE = "AI_PROVIDER_UPDATE"
    AI_MODEL_CREATE = "AI_MODEL_CREATE"
    AI_MODEL_UPDATE = "AI_MODEL_UPDATE"
    AI_MODEL_ALIAS_MAP = "AI_MODEL_ALIAS_MAP"
    AI_MODEL_ALIAS_RETIRE = "AI_MODEL_ALIAS_RETIRE"
    # AIH-TASK-026（设计闸门 #177）：写入方都是 app/services/provider_prices.py，与版本行同一
    # 事务，不写 outbox。只有 `PROVIDER_PRICE_PUBLISH` 在 spec §66 的清单里，其余四个按
    # `PROJECT_CREATE` 的先例补上，记在 docs/TODO.md。前后状态里有价格（只在管理端可见）。
    PROVIDER_PRICE_CREATE = "PROVIDER_PRICE_CREATE"
    PROVIDER_PRICE_UPDATE = "PROVIDER_PRICE_UPDATE"
    PROVIDER_PRICE_DISCARD = "PROVIDER_PRICE_DISCARD"
    PROVIDER_PRICE_PUBLISH = "PROVIDER_PRICE_PUBLISH"
    PROVIDER_PRICE_RETIRE = "PROVIDER_PRICE_RETIRE"
    # AIH-TASK-027（设计闸门 #178）：写入方都是 app/services/pricing_rules.py，与规则行同一
    # 事务，不写 outbox。前三个在 spec §66 的清单里；`PRICING_RETIRE`、`PRICING_DISCARD` 按
    # `PROJECT_CREATE` 的先例补上，记在 docs/TODO.md。前后状态里有倍数与单价（只在管理端可见）。
    PRICING_CREATE = "PRICING_CREATE"
    PRICING_UPDATE = "PRICING_UPDATE"
    PRICING_PUBLISH = "PRICING_PUBLISH"
    PRICING_RETIRE = "PRICING_RETIRE"
    PRICING_DISCARD = "PRICING_DISCARD"
    # AIH-TASK-039（设计闸门 #183）：写入方都是 app/services/fx_rates.py，与版本行同一事务。
    # 五个都不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。BNM 拉取的
    # 草稿不写审计（拉取记录就是它的来源证明）。前后状态里有汇率（只在管理端可见）。
    FX_RATE_CREATE = "FX_RATE_CREATE"
    FX_RATE_UPDATE = "FX_RATE_UPDATE"
    FX_RATE_DISCARD = "FX_RATE_DISCARD"
    FX_RATE_PUBLISH = "FX_RATE_PUBLISH"
    FX_RATE_RETIRE = "FX_RATE_RETIRE"
    # AIH-TASK-029（设计闸门 #176）：写入方都是 app/services/usage_ingest.py，
    # 操作者为空（系统）。归属不符在独立事务里写（随后 403）；冲突与冲突行同一事务，
    # 撞去重约束时不写。两个都不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，
    # 记在 PR 描述里。内容里没有载荷。
    USAGE_EVENT_SCOPE_MISMATCH = "USAGE_EVENT_SCOPE_MISMATCH"
    USAGE_EVENT_IDEMPOTENCY_CONFLICT = "USAGE_EVENT_IDEMPOTENCY_CONFLICT"
    # AIH-TASK-032（设计闸门 #181）：写入方是 app/services/usage_requeue.py，与事件改回 RECEIVED
    # 同一事务。不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在 docs/TODO.md。逐个
    # 事件的计费不写审计（事件行 + 账本行就是审计链）。内容里没有金额。
    USAGE_EVENT_REQUEUE = "USAGE_EVENT_REQUEUE"
    # AIH-TASK-049（设计闸门 #241 v6）：写入方都是 app/services/project_integration.py，
    # `entity_type = project`。集成状态跃迁与状态、`status_version`、outbox 同一事务；
    # 改地址与投递行同一事务，前后状态里只有主机名、没有完整地址。两个都不在 spec §66 的
    # 清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    PROJECT_INTEGRATION_STATUS_CHANGED = "PROJECT_INTEGRATION_STATUS_CHANGED"
    PROJECT_STATUS_WEBHOOK_SET = "PROJECT_STATUS_WEBHOOK_SET"

    # AI 密钥的签发与吊销：app/ai_api/admin.py（AIH-TASK-058，设计闸门 #281 v23 §2），
    # `entity_type = ai_client_key`、`entity_id = client_id`。
    AI_CLIENT_KEY_CREATE = "AI_CLIENT_KEY_CREATE"
    AI_CLIENT_KEY_REVOKE = "AI_CLIENT_KEY_REVOKE"
    # AIH-TASK-067（设计闸门 #281 v23 §2）：写入方是 app/ai_api/ops.py，每个 outbox
    # 行的状态改变与一条审计同一事务；entity_type 是 ai_usage_outbox，entity_id 是 event_id。
    AI_USAGE_REQUEUE = "AI_USAGE_REQUEUE"
    AI_USAGE_DEAD_ACK = "AI_USAGE_DEAD_ACK"
    AI_USAGE_HELD_RELEASE = "AI_USAGE_HELD_RELEASE"
    AI_USAGE_HELD_DISCARD = "AI_USAGE_HELD_DISCARD"
    AI_USAGE_HELD_IMPORT = "AI_USAGE_HELD_IMPORT"
    AI_USAGE_REVIEW_ACK = "AI_USAGE_REVIEW_ACK"
    # AIH-TASK-078（设计闸门 #332 v3）：写入方都是 app/services/tax_policy.py，与版本行同一
    # 事务；`entity_type = tax_policy_version`、`entity_id = public_id`。两个都不在 spec §66 的
    # 清单里，按 `PROJECT_CREATE` / `FX_RATE_*` 的先例补上，记在 PR 描述里。
    TAX_POLICY_CREATE = "TAX_POLICY_CREATE"
    TAX_POLICY_PUBLISH = "TAX_POLICY_PUBLISH"
    # AIH-TASK-089 到 098（设计闸门 #368 v10 §6）：门户账号的开通、重发、接受、停用、启用与
    # 重置 2FA，`entity_type = users`。`after_state` 只放 `tenant_public_id`、`status`（重发另加
    # `email_changed`），不放邮箱值。六个都不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上。
    PORTAL_ACCOUNT_CREATED = "PORTAL_ACCOUNT_CREATED"
    PORTAL_INVITATION_RESENT = "PORTAL_INVITATION_RESENT"
    PORTAL_INVITATION_ACCEPTED = "PORTAL_INVITATION_ACCEPTED"
    PORTAL_ACCOUNT_DISABLED = "PORTAL_ACCOUNT_DISABLED"
    PORTAL_ACCOUNT_ENABLED = "PORTAL_ACCOUNT_ENABLED"
    PORTAL_2FA_RESET = "PORTAL_2FA_RESET"
    # AIH-TASK-109（设计闸门 #433 v2 §2「审计」）：写入方是 app/services/customers.py 的
    # set_low_balance_threshold，与租户行的阈值同一事务，只在真实改动时写；`entity_type = tenant`。
    # 不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。前后状态只有
    # `public_id` 与 `low_balance_threshold`。
    TENANT_LOW_BALANCE_THRESHOLD_SET = "TENANT_LOW_BALANCE_THRESHOLD_SET"
    # AIH-TASK-159（设计闸门 #565 v6 §2「管理端接口」）：写入方是 app/api/admin_statements.py
    # 的手动补生成，经 `catch_up_tenant` 的 `before_commit` 钩子与对账单行同一事务，每份新生成的
    # 对账单一条；`entity_type = monthly_statement`、`entity_id = public_id`，`after_state` 只有
    # `period`。不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    STATEMENT_GENERATE = "STATEMENT_GENERATE"
    # AIH-TASK-172（设计闸门 #580 v3 §2「可信确认」、§6「审计」）：写入方是 AIH-TASK-174 的
    # `confirm_payment`（app/services/payments.py），与支付状态、TOPUP 账本行同一事务，每次状态
    # 改变一条；操作者为系统。`before` / `after` 只有 `status`、`status_reason`、
    # `expected_amount`、`confirmed_amount`、`gateway_fee`。不在 spec §66 的清单里，按
    # `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    PAYMENT_STATUS_CHANGE = "PAYMENT_STATUS_CHANGE"
    # AIH-TASK-179（设计闸门 #585 v3 §2「人工复核出口」、§6「审计」）：写入方是 AIH-TASK-182 的
    # `resolve_review`（app/services/payment_review.py），与支付状态、结案字段（CREDIT 时还有
    # TOPUP 账本行）同一事务；操作者为管理员；`entity_type = payments`、`entity_id = public_id`。
    # `before` 为 `status`、`status_reason`、`resolution`（null）、`confirmed_amount`、
    # `confirmed_currency`，`after` 另加 `credited_amount`、`resolution_reason`。不在 spec §66 的
    # 清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    PAYMENT_REVIEW_RESOLVED = "PAYMENT_REVIEW_RESOLVED"
    # AIH-TASK-179（设计闸门 #585 v3 §2「补对账」第 2 段）：写入方是 AIH-TASK-187 的手续费补抓，
    # 与 `gateway_fee` 的条件更新同一事务，影响 1 行时一条；操作者为系统。`before` 为
    # `{"gateway_fee": null}`，`after` 为 `{"gateway_fee": "<定点字符串>"}`。不在 spec §66 的清单
    # 里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    PAYMENT_FEE_RECORDED = "PAYMENT_FEE_RECORDED"
    # AIH-TASK-188（设计闸门 #587 v3 §2「支付设置服务」、§6「审计」）：写入方是 AIH-TASK-189 的
    # `update_payment_settings`（app/services/payment_settings.py），与 `payment_settings` 的条件
    # 更新同一事务，每次修改一条（新值与旧值相同也写）；操作者为管理员；
    # `entity_type = payment_settings`、`entity_id = 1`。`before` / `after` 为全部业务字段与
    # `version`，金额为定点字符串。不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在
    # PR 描述里。
    PAYMENT_SETTINGS_UPDATE = "PAYMENT_SETTINGS_UPDATE"
    # AIH-TASK-244（设计闸门 #755 v1 §2「审计」）：写入方是 `confirm`
    # （app/services/provider_cost_reconciliation.py），与对账记录同一事务，每行一条（根与更正都是
    # 这一个动作）；操作者为管理员；`entity_type = provider_cost_reconciliation`、
    # `entity_id = public_id`。`before` 为 null（根）或被取代行的 `public_id` 与币种、金额，`after`
    # 为新行的金额、汇率版本与估算快照，金额为定点字符串，不含来源说明；`reason` 列写更正理由。
    # 不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上，记在 PR 描述里。
    PROVIDER_COST_RECONCILIATION_CREATE = "PROVIDER_COST_RECONCILIATION_CREATE"
    # AIH-TASK-255（设计闸门 #830 v12 §2「服务」第 7 步）：写入方是 `confirm_rebill`
    # （app/services/usage_rebill.py），与 REBILL_* 账本行、`usage_rebills` 与明细同一事务，每次
    # Rebill 一条；操作者为管理员；`entity_type = usage_rebill`、`entity_id = public_id`。
    # `before` 为 `previous_total`、`event_count`，`after` 为 `corrected_total`、`difference`、
    # 账本行、两个更正版本与规范化的 `selection`，金额为定点字符串，没有估算成本。
    # 在 spec §66 的清单里。
    REBILL = "REBILL"
    # AIH-TASK-263（设计闸门 #833 v7 §2「清理框架」）：写入方是 app/services/retention_purge.py
    # 的 run_purge，每个删除批次一条，与 DELETE 同一事务；操作者为系统；
    # `entity_type = data_retention_run`、`entity_id = 本轮 now 的 UTC 日期`。`after_state` 恰为
    # `{item, cutoff, batch, deleted}`，不含行内容。不在 spec §66 的清单里，按 `PROJECT_CREATE`
    # 的先例补上，记在 PR 描述里。
    DATA_RETENTION_PURGE = "DATA_RETENTION_PURGE"
    # AIH-TASK-274（设计闸门 #886 v2 §2「改角色命令」）：写入方是 app/services/admin_roles.py，
    # 与 `users.role` 的修改同一事务；操作者为空（CLI）；`entity_type = users`。`before` / `after`
    # 恰好一个键 `role`，不含邮箱。不在 spec §66 的清单里，按 `PROJECT_CREATE` 的先例补上。
    USER_ROLE_CHANGED = "USER_ROLE_CHANGED"
    # AIH-TASK-313（设计闸门 #952 v9 §2.5「审计动作」）：写入方都是
    # app/services/subscriptions.py；`entity_type = subscription`、`entity_id` 是订阅的
    # public_id，一个动作一行。`SUBSCRIPTION_OPENED` 与订阅行、第 1 期、月费同一事务，
    # 操作者为管理员，`before` 为空，`after` 为项目、状态与两个条款。
    # `SUBSCRIPTION_ALLOWANCE_CHANGED` 与公布值、`status_version`、变化历史与
    # `tenant.subscription_changed` 同一事务，只在公布值真的变化时写，前后状态只有
    # `allowance_available`；扫描写的行没有操作者、原因为空。
    SUBSCRIPTION_OPENED = "SUBSCRIPTION_OPENED"
    SUBSCRIPTION_ALLOWANCE_CHANGED = "SUBSCRIPTION_ALLOWANCE_CHANGED"
    # AIH-TASK-314（同上 §2.5、§4）：改条款、取消、撤回，写入方同上，操作者为管理员、原因必填，
    # 与订阅行的改动同一事务；与现状相同的请求不写。前后状态只含这次变化的字段：
    # `SUBSCRIPTION_TERMS_CHANGED` 是变了的 `monthly_fee` / `allowance_amount`（定点字符串）；
    # `SUBSCRIPTION_CANCEL_REQUESTED` / `SUBSCRIPTION_CANCEL_WITHDRAWN` 只有
    # `cancel_at_period_end`。`SUBSCRIPTION_STATUS_CHANGED` 是状态跃迁：取消欠费的订阅时一行
    # （`status` 与 `ended_at`，`next_charge_at` 原来不为空时也在内），不另写取消的那一行；
    # 扫描改状态时由 AIH-TASK-316 写，没有操作者、原因为空。
    SUBSCRIPTION_TERMS_CHANGED = "SUBSCRIPTION_TERMS_CHANGED"
    SUBSCRIPTION_CANCEL_REQUESTED = "SUBSCRIPTION_CANCEL_REQUESTED"
    SUBSCRIPTION_CANCEL_WITHDRAWN = "SUBSCRIPTION_CANCEL_WITHDRAWN"
    SUBSCRIPTION_STATUS_CHANGED = "SUBSCRIPTION_STATUS_CHANGED"


class AuditLog(Base):
    """spec §66. Append-only.

    ⚠️ 「Audit records must not be editable through normal application APIs」——
    所以**这个模型没有任何更新路径**，服务层只暴露一个 record() 插入函数。
    字段照 §66 列的那一份。
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    # actor 可以为空：登录失败时我们**不一定知道是谁**（邮箱可能根本不存在），
    # 而那一条恰恰是最该记下来的。
    actor_user_id: Mapped[int | None] = mapped_column(_ForeignKeyInt, nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[AuditAction] = mapped_column(
        Enum(AuditAction, native_enum=False, length=_ENUM_LENGTH), nullable=False
    )
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ⚠️ before/after 是自由 JSON，**最容易被人塞进整个请求体**。写入走服务层的
    # 字段白名单，密码、令牌、TOTP 密钥一律不进（Invariant 9 的同一条道理）。
    before_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 45 = IPv6 加映射前缀的最长形式。
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_audit_logs_actor_created", "actor_user_id", "created_at"),
        # 管理端审计查询的三个索引（AIH-TASK-022，迁移 0011）。排序按 id 倒序，所以前两个把
        # `id` 显式写在末尾：按实体、按动作筛选之后直接按索引顺序倒着读，不用再排序。
        Index("ix_audit_logs_entity", "entity_type", "entity_id", "id"),
        Index("ix_audit_logs_action", "action", "id"),
        # 时间段筛选。
        Index("ix_audit_logs_created_at", "created_at"),
    )


class TwoFactorSetting(Base):
    """One row per user's TOTP enrolment (spec §54; design gate Issue #32 v5).

    ⚠️ `confirmed_at IS NULL` = `PENDING`，**一律按「未启用 2FA」处理**。
    否则「生成了密钥但没扫码确认」会把管理员锁在门外。
    """

    __tablename__ = "two_factor_settings"

    user_id: Mapped[int] = mapped_column(
        _ForeignKeyInt, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # 信封加密后的自描述字符串，格式见 app/core/crypto.py。
    encrypted_totp_secret: Mapped[str] = mapped_column(Text, nullable=False)
    # 单独存一列是为了轮换主密钥时能查出还有哪些行用着老版本 —— 只存在
    # 密文字符串里就得全表扫。
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)

    # ⚠️ 每次 `enrol` +1。`confirm` 必须带上它校验时读到的版本号：期间若有人
    # 重新 `enrol` 换了密钥，版本对不上、确认落空 —— 否则可能把一个**从未被
    # 验证过的密钥**标成已确认。
    secret_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # ⚠️ 防同一个验证码在有效期内被用第二次。判定靠**条件更新**的受影响行数，
    # 不靠应用层先读后写 —— 见 app/services/two_factor.py。
    last_used_counter: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)


class RecoveryCode(Base):
    """Single-use backup codes (spec §54: provide recovery codes, stored hashed)."""

    __tablename__ = "recovery_codes"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        _ForeignKeyInt, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Argon2id。⚠️ 恢复码等价于第二因子本身，**必须哈希**，不能像 TOTP 密钥
    # 那样可还原 —— 校验它只需要比对，不需要读出原文。
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # 重新生成时把旧码全部置上，保证任何时刻至多 10 个可用。
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_recovery_codes_user", "user_id", "used_at", "revoked_at"),)


class TokenPurpose(enum.StrEnum):
    """`password_reset_tokens.purpose`（设计闸门 #368 v10 §2，迁移 0025）。

    一张表装两种一次性令牌：重置密码与门户账号邀请。⚠️ **两种令牌必须按用途隔离**
    （设计 §2「邀请邮件与重置的隔离」）：重置只认 `PASSWORD_RESET`，接受邀请只认
    `INVITATION`，每个按令牌查找或消费的查询都必须带上用途条件 —— 漏写一处，一张
    邀请令牌就能被拿去重置密码，反之亦然。
    """

    PASSWORD_RESET = "PASSWORD_RESET"
    INVITATION = "INVITATION"


# 与迁移 0025 的列宽一致。
_PURPOSE_LENGTH = 32


class PasswordResetToken(Base):
    """One row per reset request (spec §53; design gate Issue #32 v5).

    ⚠️ **只存哈希。**库里没有任何能直接用来重置别人密码的东西 —— 与
    `refresh_tokens` 同一条道理。用 SHA-256 而不是 Argon2id：这是一个 256 位的
    随机串，没有字典可猜，而查表需要**等值索引**（Argon2 每行盐不同，只能全表
    逐行 verify）。密码与恢复码那种「人选的 / 短的」才必须用 Argon2id。
    """

    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        _ForeignKeyInt, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # SHA-256 十六进制。UNIQUE 既是查找索引，也是并发下的兜底。
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 非空 = 已经用掉。⚠️ 单用**靠条件更新的受影响行数**判定，不靠先读后写 ——
    # 中间那一瞬就是 TOCTOU 窗口，同一张令牌会被两个并发请求各用一次。
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 令牌用途，见 `TokenPurpose`。已有行与不写这一列的插入（旧代码）取 `PASSWORD_RESET`。
    purpose: Mapped[TokenPurpose] = mapped_column(
        Enum(TokenPurpose, native_enum=False, length=_PURPOSE_LENGTH),
        nullable=False,
        default=TokenPurpose.PASSWORD_RESET,
        server_default=TokenPurpose.PASSWORD_RESET.value,
    )

    __table_args__ = (
        # 0004 建；0025 不动它：它同时是 `user_id` 外键在 MySQL 上依赖的索引。
        Index("ix_password_reset_tokens_user", "user_id", "used_at"),
        # 0040 建：忘记密码按账号限频的窗口查询（设计 #751 §2「限频规则」；v3 起是
        # READ COMMITTED 下的普通读，不是锁读），只读窗口内的行，不受该账号历史令牌
        # 与邀请令牌数量影响。非唯一。
        Index(
            "ix_password_reset_tokens_user_purpose_created",
            "user_id",
            "purpose",
            "created_at",
        ),
        # ⚠️ 条件文本与迁移 0025 一致（空白除外），test_migrations.py 比对两边。
        CheckConstraint(
            "purpose IN ('PASSWORD_RESET', 'INVITATION')",
            name="ck_password_reset_tokens_purpose",
        ),
    )


class OutboxStatus(enum.StrEnum):
    """⚠️ 刻意没有 `PROCESSING`。

    「领取中」这个状态需要配一个可见性超时，否则 worker 崩在中间的那一行会
    **永远卡在 PROCESSING**，谁也不会再碰它 —— 而那正是 Invariant 14 要防的
    「队列丢了，已持久化的工作也跟着没了」。

    这里改成：领取时把 `next_retry_at` 推后一个退避间隔，状态仍是 `PENDING`。
    worker 崩掉的后果因此变成「这一行晚几分钟重投」，不需要任何额外的超时清扫
    逻辑。代价是崩溃那一次白占一个 `attempt_count` 名额 —— 便宜得多。
    """

    PENDING = "PENDING"
    SENT = "SENT"
    # 重试次数用尽。⚠️ 这是**死信**，不是「失败了以后会再试」：它不会被恢复
    # 任务再捡起来，需要人介入。连续失败告警归 T0.9。
    FAILED = "FAILED"


class DomainOutbox(Base):
    """Transactional outbox (spec §74.6, §25, §98.1; ADR-0009).

    ⚠️ **这张表是事实来源，队列只是投递触发。**行与触发它的业务变更**同事务**
    写入（Invariant 13），Redis / Celery 整个丢掉之后，周期恢复任务仍能从这张表
    把该做而没做的投递重建出来（Invariant 14）。

    反过来说：**任何「只发了队列消息、没写这张表」的做法都是错的** —— Redis
    一丢，那件事就再也没人知道该做了。
    """

    __tablename__ = "domain_outbox"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    # 字段清单照 spec §74.6，一列不多一列不少。
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # ⚠️ 投递密码重置信时，这里**含令牌明文** —— 邮件必须带着它，而库里其他
    # 地方只有哈希。所以投递成功的那一刻会把这一列置空（见 app/tasks/outbox.py）：
    # 它的用途在投递完成的一瞬就结束了，而 outbox 行是长期保留的。
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[OutboxStatus] = mapped_column(
        Enum(OutboxStatus, native_enum=False, length=_ENUM_LENGTH),
        nullable=False,
        default=OutboxStatus.PENDING,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 下一次可以被领取的时刻。新行填 `created_at`（立刻可投）。
    next_retry_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    processed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    # 恢复任务每分钟扫一次「到期的待投递行」，这条索引就是为那个查询建的。
    __table_args__ = (Index("ix_domain_outbox_due", "status", "next_retry_at"),)
