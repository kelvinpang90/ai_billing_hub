"""Project subscriptions: monthly fee with an included AI allowance (design gate #952 v9 §2.1).

三张表（迁移 0044）：`project_subscriptions` 一行一份订阅，`subscription_periods` 一行一个账期，
`subscription_allowance_changes` 每次「有 ↔ 无额度」一行。

- **额度不是钱**：单独记在账期上，不进钱包余额，到期作废不需要扣款（spec §7）。
- **`allowance_available` 是已公布的状态**，AI 请求的放行只看它；欠费或已结束的订阅由 CHECK 保证
  不可能是「有额度」。值变化时要在租户行锁内同时推进 `tenants.status_version`、写一行变化历史。
- 租户、项目、订阅三者一致由复合外键保证（INV-8）。

本任务（AIH-TASK-302）只有数据库层，没有写入方；开通、续期、扣额度的服务由后续任务交付。时间一律
不带时区的 UTC，由调用方传入。

⚠️ 账期不可删、只有三列可改，变化历史不可改删，都由 MySQL 触发器保证（迁移 0044）。SQLite 上没有
这些触发器。

⚠️ 约束名、条件文本与生成列表达式同迁移 0044 一致，
tests/backend/test_subscriptions_migration.py 比对两边。
"""

from __future__ import annotations

import datetime as dt
import enum
from typing import Final

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Enum,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

# 外键指向这些表：import 这几个模块，表才在同一个 metadata 里。
from app.models import auth as _auth_models  # noqa: F401
from app.models import tenancy as _tenancy_models  # noqa: F401
from app.models.base import Base, Money

# SQLite 只对 INTEGER PRIMARY KEY 自增（与 app/models/tenancy.py 同一个写法）。
_PrimaryKey = BigInteger().with_variant(Integer, "sqlite")
_ForeignKeyInt = BigInteger().with_variant(Integer, "sqlite")

_PUBLIC_ID_LENGTH = 36
_STATUS_LENGTH = 16
# 自助接口的键带项目编号前缀，所以比别处的 36 宽。
IDEMPOTENCY_KEY_LENGTH: Final = 128
# 键区分大小写与重音：库默认的排序规则会把 `a` 与 `A` 当成同一个键。
IDEMPOTENCY_KEY_COLLATION: Final = "utf8mb4_0900_bin"
REQUEST_FINGERPRINT_LENGTH: Final = 64


class SubscriptionStatus(enum.StrEnum):
    """设计 §4。`ENDED` 是终态；`PAST_DUE` 是到期没续成，没有额度，用量照旧从钱包扣。"""

    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    ENDED = "ENDED"


# ⚠️ 下面的条件文本与迁移 0044 逐字一致。
OPEN_SLOT_EXPRESSION: Final = "CASE WHEN status <> 'ENDED' THEN project_id END"
STATUS_CHECK: Final = "status IN ('ACTIVE', 'PAST_DUE', 'ENDED')"
MONTHLY_FEE_CHECK: Final = "monthly_fee >= 0"
ALLOWANCE_AMOUNT_CHECK: Final = "allowance_amount > 0"
ENDED_NOT_CHARGED_CHECK: Final = "status <> 'ENDED' OR next_charge_at IS NULL"
ALLOWANCE_AVAILABLE_CHECK: Final = "status = 'ACTIVE' OR allowance_available = 0"
ALLOWANCE_USED_CHECK: Final = "allowance_used >= 0 AND allowance_used <= allowance_granted"


class ProjectSubscription(Base):
    """One subscription of one project; at most one per project is not `ENDED`.

    ⚠️ AI 请求路径会读这张表：以后改表结构只许在线改（设计闸门 #916 v11 §2.6）。
    """

    __tablename__ = "project_subscriptions"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    public_id: Mapped[str] = mapped_column(CHAR(_PUBLIC_ID_LENGTH), nullable=False)
    tenant_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    project_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    status: Mapped[SubscriptionStatus] = mapped_column(
        Enum(SubscriptionStatus, native_enum=False, length=_STATUS_LENGTH), nullable=False
    )
    # 含税 MYR。下一次续期按这两个值收；已开始的账期看它自己的快照。
    monthly_fee: Mapped[Money] = mapped_column(nullable=False)
    allowance_amount: Mapped[Money] = mapped_column(nullable=False)
    # 计费起点，以及当前账期是起点之后的第几个月：每期都从起点重新推算，不从上一期累加。
    anchor_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    anchor_index: Mapped[int] = mapped_column(Integer, nullable=False)
    # 最近一个账期的序号与结束时刻。
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    current_ends_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 下次收费时刻；`ENDED` 时为空（CHECK）。
    next_charge_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(
        String(IDEMPOTENCY_KEY_LENGTH).with_variant(
            String(IDEMPOTENCY_KEY_LENGTH, collation=IDEMPOTENCY_KEY_COLLATION), "mysql"
        ),
        nullable=False,
    )
    # 租户、项目、月费、额度与原因的 sha256 十六进制：同键不同内容时据此拒绝。
    request_fingerprint: Mapped[str] = mapped_column(
        CHAR(REQUEST_FINGERPRINT_LENGTH), nullable=False
    )
    # 已公布的「本项目有没有额度」，放行只看它。
    allowance_available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # 因余额不足没续成的是第几期、首次发生的时刻：同一期只通知一次。
    shortfall_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shortfall_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # 转 `PAST_DUE` 的时刻，30 天从它算起；恢复时清空。
    past_due_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # 开通的管理员；不是由后台用户开通的为空。
    created_by: Mapped[int | None] = mapped_column(_ForeignKeyInt, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 生成列（STORED）：只读，ORM 从不写它。
    open_slot: Mapped[int | None] = mapped_column(
        _ForeignKeyInt, Computed(OPEN_SLOT_EXPRESSION, persisted=True)
    )

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_project_subscriptions_public_id"),
        UniqueConstraint("idempotency_key", name="uq_project_subscriptions_idempotency_key"),
        # `id` 本来就唯一；这个约束只为让账期与变化历史的复合外键成立。
        UniqueConstraint("id", "tenant_id", "project_id", name="uq_project_subscriptions_id_scope"),
        # 一个项目至多一份未结束的订阅；放行也按它定位。
        Index("ux_project_subscriptions_open_slot", "open_slot", unique=True),
        # 显式声明：外键用它们，MySQL 不另建隐式索引。
        Index("ix_project_subscriptions_project", "project_id", "tenant_id"),
        Index("ix_project_subscriptions_created_by", "created_by"),
        ForeignKeyConstraint(
            ["project_id", "tenant_id"],
            ["projects.id", "projects.tenant_id"],
            name="fk_project_subscriptions_project",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_project_subscriptions_created_by",
            ondelete="RESTRICT",
        ),
        CheckConstraint(STATUS_CHECK, name="ck_project_subscriptions_status"),
        CheckConstraint(MONTHLY_FEE_CHECK, name="ck_project_subscriptions_monthly_fee"),
        CheckConstraint(ALLOWANCE_AMOUNT_CHECK, name="ck_project_subscriptions_allowance_amount"),
        CheckConstraint(ENDED_NOT_CHARGED_CHECK, name="ck_project_subscriptions_ended_not_charged"),
        CheckConstraint(
            ALLOWANCE_AVAILABLE_CHECK, name="ck_project_subscriptions_allowance_available"
        ),
    )


def _to_subscription(name: str) -> ForeignKeyConstraint:
    """租户与项目一并指向订阅，数据库保证三者一致（INV-8）。"""
    return ForeignKeyConstraint(
        ["subscription_id", "tenant_id", "project_id"],
        [
            "project_subscriptions.id",
            "project_subscriptions.tenant_id",
            "project_subscriptions.project_id",
        ],
        name=name,
        ondelete="RESTRICT",
    )


class SubscriptionPeriod(Base):
    """One paid period, half-open `[starts_at, ends_at)`.

    ⚠️ 触发器拒绝 DELETE；UPDATE 只许 `allowance_used`（只增不减）、`warned_at`、`exhausted_at`
    （各只写一次）。纠正已收的月费走手工调账。
    """

    __tablename__ = "subscription_periods"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    # 也是月费那一行账本的 `reference_id`，所以这里不存账本行的 id。
    public_id: Mapped[str] = mapped_column(CHAR(_PUBLIC_ID_LENGTH), nullable=False)
    subscription_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    tenant_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    project_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    starts_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    ends_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 从何时起可以动用：收费时刻与 `starts_at` 中较早的一个。
    usable_from: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    # 收费当时的快照。
    fee: Mapped[Money] = mapped_column(nullable=False)
    allowance_granted: Mapped[Money] = mapped_column(nullable=False)
    allowance_used: Mapped[Money] = mapped_column(nullable=False)
    # 用到 80%、用完的时刻。
    warned_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    exhausted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_subscription_periods_public_id"),
        # 同一期只收一次。
        UniqueConstraint("subscription_id", "sequence", name="uq_subscription_periods_sequence"),
        # 供用量事件的复合外键引用。
        UniqueConstraint("id", "tenant_id", "project_id", name="uq_subscription_periods_id_scope"),
        # 计费与扫描按项目查可用的账期。
        Index("ix_subscription_periods_project_ends", "project_id", "ends_at"),
        Index("ix_subscription_periods_subscription", "subscription_id", "tenant_id", "project_id"),
        _to_subscription("fk_subscription_periods_subscription"),
        CheckConstraint(ALLOWANCE_USED_CHECK, name="ck_subscription_periods_allowance_used"),
    )


class SubscriptionAllowanceChange(Base):
    """One change of the published `allowance_available`, at one `tenants.status_version`.

    用来事后回答「状态版本 v 那一刻，这个项目有没有额度」。⚠️ 只追加：触发器拒绝 UPDATE 与 DELETE。
    """

    __tablename__ = "subscription_allowance_changes"

    id: Mapped[int] = mapped_column(_PrimaryKey, primary_key=True, autoincrement=True)
    subscription_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    tenant_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    project_id: Mapped[int] = mapped_column(_ForeignKeyInt, nullable=False)
    # 这次变化推进之后的 `tenants.status_version`。
    status_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "subscription_id", "status_version", name="uq_subscription_allowance_changes_version"
        ),
        Index(
            "ix_subscription_allowance_changes_subscription",
            "subscription_id",
            "tenant_id",
            "project_id",
        ),
        _to_subscription("fk_subscription_allowance_changes_subscription"),
    )


__all__ = [
    "ALLOWANCE_AMOUNT_CHECK",
    "ALLOWANCE_AVAILABLE_CHECK",
    "ALLOWANCE_USED_CHECK",
    "ENDED_NOT_CHARGED_CHECK",
    "IDEMPOTENCY_KEY_COLLATION",
    "IDEMPOTENCY_KEY_LENGTH",
    "MONTHLY_FEE_CHECK",
    "OPEN_SLOT_EXPRESSION",
    "REQUEST_FINGERPRINT_LENGTH",
    "STATUS_CHECK",
    "ProjectSubscription",
    "SubscriptionAllowanceChange",
    "SubscriptionPeriod",
    "SubscriptionStatus",
]
