"""ledger and notifications: the subscription fee type, eight notification types, their project

照设计闸门 #952 v9（docs/design/SUBSCRIPTION-BILLING.md）§2.1「wallet_transactions」与
「notifications」、§2.6「通知的类型与存储」。只放宽两张已有表，没有写入方：

- `wallet_transactions`：`ck_wallet_transactions_sign` 的借方加 `SUBSCRIPTION_FEE`；
  `ck_wallet_transactions_reference_type` 加 `SUBSCRIPTION_PERIOD` ↔ `SUBSCRIPTION_FEE`。
  列、其余三条 CHECK、索引与触发器都不变。
- `notifications`：`ck_notifications_type` 加八种类型；加可空的 `project_id`、索引与指向
  `projects` 的 `(project_id, tenant_id)` 复合外键（INV-8）；新 CHECK `ck_notifications_project`：
  六种按项目的类型必须有项目，其余类型必须没有。`ck_notifications_threshold` 不变。

`app/models/wallet.py` 与 `app/models/notifications.py` 同步声明，
tests/backend/test_subscription_ledger_migration.py 比对两边。

步骤
----

1. 读 `information_schema`，逐样看两张表上要改的东西（账本两条 CHECK；通知的列、索引、外键与两条
   CHECK）是「改之前」「改之后」还是别的样子：列比类型、可空性、默认值，索引比列、唯一性与前缀长度，
   外键比列、引用与删除规则，CHECK 比条件，没有生效的当作不在。
2. 每张表必须整张都是「改之前」或整张都是「改之后」。否则抛错点名，**不发任何 DDL**，版本不前进。
3. 是「改之前」的表各发一条 `ALTER TABLE`，先账本、后通知；已是「改之后」的跳过。

每条 `ALTER TABLE` 是原子的，所以本迁移自己只会留下「两张都没改」「只改了账本」「两张都改了」。

`--sql` 离线模式读不了库：按两张都没改，输出那两条 `ALTER TABLE`。

§132 第 13 条分析
-----------------

**已有数据**：不改、不回填。新 CHECK 允许的类型包含旧的全部，已有账本行都满足；已有通知行的
`project_id` 取空，正是旧类型要求的。换 CHECK 不触发账本的防改触发器，账本行不变（INV-5）。

**锁表与停机**：加 CHECK 与外键，MySQL 只能用 COPY 方式重建这两张表：期间可读、不可写。账本不可写
时，用量扣费、充值入账与调账的写入排队；通知不可写时，出站事件的投递排队。两张表都不在 AI 请求路径
上。耗时随行数增长：设计 §8 要求上线前按生产行数实测，等不起时停下，拆成分步迁移。建通知的外键时短
暂取 `projects` 的元数据锁，它在 AI 请求路径上：等正在进行的、碰过它的事务结束，等不到就在 3 秒后
失败（alembic/env.py 的 `lock_wait_timeout`），旧版本照跑；与 0044 相同。不需要停机。

**备份**：要求前置备份（与 0005–0045 同一口径）。本版不写任何业务数据。

**部署顺序**：`deploy.sh` 先迁移、再换镜像。旧代码写的都是旧类型，不带 `project_id`，满足全部新
约束；没有收紧旧版本会写的任何数据，所以不需要声明「先部署某个提交」。不能反过来先换镜像：新代码查询
`notifications` 会因缺列失败；`deploy.sh` 迁移失败就不换镜像。

**失败处理**：⚠️ MySQL 的 DDL 不参与事务，但单条语句是原子的。每个窗口：

- 检查没过，或第一条 `ALTER TABLE` 失败（锁等待超时、进程被杀）→ 两张表都没改，版本仍是
  `0045_usage_allowance`；排除原因后重新部署。
- 账本改完、通知没改完 → 版本仍是 0045，旧代码照跑（账本只是多允许一种没人写的类型）；重新部署时
  跳过账本，只改通知。
- 两张都改完、写版本号之前中断 → 重新部署时不发 DDL，只前进版本。
- 有手工改过的东西 → 抛错点名，不发 DDL。人对照设计把那张表改回「改之前」，再重新部署。

**回滚**：只回滚代码不需要降级：旧代码不写新类型，也不读新列。但一旦写过 `SUBSCRIPTION_FEE`，旧代码
生成对账单会失败，只能前滚（设计 §8）。降级只由人手工、在线执行，先停掉写入方；离线模式判断不了
新类型用过没有，直接抛错。账本或通知用过任何一种新类型就拒绝、不发 DDL（带项目的通知只能是新类型）；
都没有时先改回通知、再改回账本。检查之后才写进来的新类型行，会让恢复旧 CHECK 的那条语句自己失败。

Revision ID: 0046_subscription_ledger
Revises: 0045_usage_allowance
Create Date: 2026-12-30
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0046_subscription_ledger"
down_revision: str | None = "0045_usage_allowance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ⚠️ 冻结的字面量：`_NEW_*` 与两个模型一致、`_OLD_*` 与 0006、0028 一致，测试比对。
_OLD_SIGN = (
    "(transaction_type IN ('ADJUSTMENT_CREDIT', 'BONUS', 'REBILL_CREDIT', 'TOPUP') AND amount > 0)"
    " OR (transaction_type IN ('ADJUSTMENT_DEBIT', 'AI_USAGE', 'REBILL_DEBIT',"
    " 'REFUND_ADJUSTMENT') AND amount < 0)"
    " OR (transaction_type IN ('SYSTEM_CORRECTION') AND amount <> 0)"
)
_NEW_SIGN = (
    "(transaction_type IN ('ADJUSTMENT_CREDIT', 'BONUS', 'REBILL_CREDIT', 'TOPUP') AND amount > 0)"
    " OR (transaction_type IN ('ADJUSTMENT_DEBIT', 'AI_USAGE', 'REBILL_DEBIT',"
    " 'REFUND_ADJUSTMENT', 'SUBSCRIPTION_FEE') AND amount < 0)"
    " OR (transaction_type IN ('SYSTEM_CORRECTION') AND amount <> 0)"
)
_OLD_REFERENCE = (
    "(reference_type = 'USAGE_EVENT' AND transaction_type IN ('AI_USAGE'))"
    " OR (reference_type = 'PAYMENT' AND transaction_type IN ('TOPUP'))"
    " OR (reference_type = 'ADMIN_ADJUSTMENT' AND transaction_type IN"
    " ('ADJUSTMENT_CREDIT', 'ADJUSTMENT_DEBIT', 'BONUS', 'REFUND_ADJUSTMENT'))"
    " OR (reference_type = 'REBILL' AND transaction_type IN ('REBILL_CREDIT', 'REBILL_DEBIT'))"
    " OR (reference_type = 'SYSTEM' AND transaction_type IN ('SYSTEM_CORRECTION'))"
)
_NEW_REFERENCE = (
    f"{_OLD_REFERENCE}"
    " OR (reference_type = 'SUBSCRIPTION_PERIOD' AND transaction_type IN ('SUBSCRIPTION_FEE'))"
)
_OLD_TYPE = "notification_type IN ('LOW_BALANCE', 'SUSPENDED', 'REACTIVATED')"
_NEW_TYPE = (
    "notification_type IN ('LOW_BALANCE', 'SUSPENDED', 'REACTIVATED', 'ALLOWANCE_WARNING',"
    " 'ALLOWANCE_EXHAUSTED', 'ALLOWANCE_RESTORED', 'SUBSCRIPTION_PAYMENT_DUE',"
    " 'SUBSCRIPTION_PAST_DUE', 'SUBSCRIPTION_ENDED', 'SUSPENDED_PARTIAL', 'REACTIVATED_PARTIAL')"
)
_PROJECT_TYPES = (
    "('ALLOWANCE_WARNING', 'ALLOWANCE_EXHAUSTED', 'ALLOWANCE_RESTORED',"
    " 'SUBSCRIPTION_PAYMENT_DUE', 'SUBSCRIPTION_PAST_DUE', 'SUBSCRIPTION_ENDED')"
)
_NEW_PROJECT = (
    f"(notification_type IN {_PROJECT_TYPES} AND project_id IS NOT NULL)"
    f" OR (notification_type NOT IN {_PROJECT_TYPES} AND project_id IS NULL)"
)

_LEDGER_UPGRADE = f"""
ALTER TABLE wallet_transactions
    DROP CHECK ck_wallet_transactions_sign,
    DROP CHECK ck_wallet_transactions_reference_type,
    ADD CONSTRAINT ck_wallet_transactions_sign CHECK ({_NEW_SIGN}),
    ADD CONSTRAINT ck_wallet_transactions_reference_type CHECK ({_NEW_REFERENCE})
"""
_NOTIFICATIONS_UPGRADE = f"""
ALTER TABLE notifications
    DROP CHECK ck_notifications_type,
    ADD COLUMN project_id BIGINT NULL,
    ADD INDEX ix_notifications_project (project_id, tenant_id),
    ADD CONSTRAINT fk_notifications_project FOREIGN KEY (project_id, tenant_id)
        REFERENCES projects (id, tenant_id) ON DELETE RESTRICT,
    ADD CONSTRAINT ck_notifications_type CHECK ({_NEW_TYPE}),
    ADD CONSTRAINT ck_notifications_project CHECK ({_NEW_PROJECT})
"""
_NOTIFICATIONS_DOWNGRADE = f"""
ALTER TABLE notifications
    DROP CHECK ck_notifications_project,
    DROP CHECK ck_notifications_type,
    DROP FOREIGN KEY fk_notifications_project,
    DROP INDEX ix_notifications_project,
    DROP COLUMN project_id,
    ADD CONSTRAINT ck_notifications_type CHECK ({_OLD_TYPE})
"""
_LEDGER_DOWNGRADE = f"""
ALTER TABLE wallet_transactions
    DROP CHECK ck_wallet_transactions_reference_type,
    DROP CHECK ck_wallet_transactions_sign,
    ADD CONSTRAINT ck_wallet_transactions_sign CHECK ({_OLD_SIGN}),
    ADD CONSTRAINT ck_wallet_transactions_reference_type CHECK ({_OLD_REFERENCE})
"""

_COLUMN_QUERY = (
    "SELECT COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA FROM information_schema.COLUMNS"
    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'notifications'"
    " AND COLUMN_NAME = 'project_id'"
)
_INDEX_QUERY = (
    "SELECT COLUMN_NAME, NON_UNIQUE, SUB_PART FROM information_schema.STATISTICS"
    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'notifications'"
    " AND INDEX_NAME = 'ix_notifications_project' ORDER BY SEQ_IN_INDEX"
)
_FOREIGN_KEY_QUERY = (
    "SELECT k.COLUMN_NAME, k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, r.DELETE_RULE"
    " FROM information_schema.KEY_COLUMN_USAGE k"
    " JOIN information_schema.REFERENTIAL_CONSTRAINTS r"
    " ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME"
    " WHERE k.TABLE_SCHEMA = DATABASE() AND k.TABLE_NAME = 'notifications'"
    " AND k.CONSTRAINT_NAME = 'fk_notifications_project' ORDER BY k.ORDINAL_POSITION"
)
# 只取生效的：NOT ENFORCED 的等于没有。CHECK 的名字在一个库里唯一。
_CHECKS_QUERY = (
    "SELECT c.CONSTRAINT_NAME, c.CHECK_CLAUSE FROM information_schema.CHECK_CONSTRAINTS c"
    " JOIN information_schema.TABLE_CONSTRAINTS t"
    " ON t.CONSTRAINT_SCHEMA = c.CONSTRAINT_SCHEMA AND t.CONSTRAINT_NAME = c.CONSTRAINT_NAME"
    " WHERE c.CONSTRAINT_SCHEMA = DATABASE() AND t.CONSTRAINT_TYPE = 'CHECK' AND t.ENFORCED = 'YES'"
    " AND c.CONSTRAINT_NAME IN ('ck_wallet_transactions_sign',"
    " 'ck_wallet_transactions_reference_type', 'ck_notifications_type', 'ck_notifications_project')"
)
_LEDGER_USED = (
    "SELECT 1 FROM wallet_transactions WHERE transaction_type = 'SUBSCRIPTION_FEE'"
    " OR reference_type = 'SUBSCRIPTION_PERIOD' LIMIT 1"
)
# 带项目的只能是新类型（ck_notifications_project），查类型就够了。
_NOTIFICATIONS_USED = f"SELECT 1 FROM notifications WHERE NOT ({_OLD_TYPE}) LIMIT 1"


def _canonical(condition: str) -> str:
    """A condition without what MySQL changes when it stores one: quotes around names, brackets,
    charset introducers, letter case, blanks, and `IN ('X')`, which it stores as `= 'X'`."""
    text = condition.replace("\\'", "'")
    text = re.sub(r"_(?:utf8mb4|utf8mb3|latin1)(?=')", "", text)
    text = re.sub(r"(?i)(?<!not )\bin\s*\(('[^']*')\)", r"= \1", text)
    return re.sub(r"[`()\s]", "", text).lower()


# 名字 → (改之前, 改之后)；`None` = 不在。写成第 1 步读出来的样子。
_LEDGER: dict[str, tuple[object, object]] = {
    "check ck_wallet_transactions_sign": (_canonical(_OLD_SIGN), _canonical(_NEW_SIGN)),
    "check ck_wallet_transactions_reference_type": (
        _canonical(_OLD_REFERENCE),
        _canonical(_NEW_REFERENCE),
    ),
}
_NOTIFICATIONS: dict[str, tuple[object, object]] = {
    # (类型, 可空, 默认值, EXTRA)。
    "column project_id": (None, ("bigint", "YES", None, "")),
    # (列, 唯一)。
    "index ix_notifications_project": (None, (("project_id", "tenant_id"), False)),
    # (列, 引用表, 引用列, 删除规则)。
    "foreign key fk_notifications_project": (
        None,
        (("project_id", "tenant_id"), "projects", ("id", "tenant_id"), "RESTRICT"),
    ),
    "check ck_notifications_type": (_canonical(_OLD_TYPE), _canonical(_NEW_TYPE)),
    "check ck_notifications_project": (None, _canonical(_NEW_PROJECT)),
}


def _found(bind: sa.engine.Connection) -> dict[str, object]:
    """What this revision touches, as the database describes it (step 1)."""
    found: dict[str, object] = {
        f"check {name}": _canonical(clause)
        for name, clause in bind.execute(sa.text(_CHECKS_QUERY)).all()
    }
    column = bind.execute(sa.text(_COLUMN_QUERY)).first()
    if column is not None:
        found["column project_id"] = tuple(column)
    index = bind.execute(sa.text(_INDEX_QUERY)).all()
    if index:
        columns = tuple(c if prefix is None else f"{c}({prefix})" for c, _, prefix in index)
        found["index ix_notifications_project"] = (columns, not index[0][1])
    key = bind.execute(sa.text(_FOREIGN_KEY_QUERY)).all()
    if key:
        found["foreign key fk_notifications_project"] = (
            tuple(row[0] for row in key),
            key[0][1],
            tuple(row[2] for row in key),
            key[0][3],
        )
    return found


def _changed(bind: sa.engine.Connection, action: str) -> tuple[bool, bool]:
    """Whether the ledger and the notifications are already as this revision leaves them. A table
    that is neither as before nor as after is refused (step 2)."""
    found = _found(bind)
    result = []
    problems = []
    for table, items in (("wallet_transactions", _LEDGER), ("notifications", _NOTIFICATIONS)):
        states = {}
        for name, (before, after) in items.items():
            shape = found.get(name)
            if shape == after:
                states[name] = "as after"
            elif shape == before:
                states[name] = "as before"
            else:
                states[name] = "missing" if shape is None else "different"
        kinds = set(states.values())
        if kinds not in ({"as before"}, {"as after"}):
            problems.append(f"{table}: " + ", ".join(f"{n} ({s})" for n, s in states.items()))
        result.append(kinds == {"as after"})
    if problems:
        raise RuntimeError(
            f"Cannot {action} 0046: a table is neither as before this revision nor as after it: "
            + "; ".join(problems)
            + ". No DDL was issued. Each table is changed in one statement, so it was changed by"
            " hand: have a person compare it with design gate #952 §2.1 first"
        )
    return result[0], result[1]


def upgrade() -> None:
    ledger, notifications = False, False
    if not op.get_context().as_sql:
        ledger, notifications = _changed(op.get_bind(), "upgrade to")
    if not ledger:
        op.execute(_LEDGER_UPGRADE)
    if not notifications:
        op.execute(_NOTIFICATIONS_UPGRADE)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "Cannot downgrade 0046 in --sql offline mode: whether a subscription fee or one of the"
            " new notification types was written can only be checked against the database. Run the"
            " downgrade online"
        )
    # ⚠️ 执行前提（见文件头「回滚」）：写入方已停，由人手工执行。
    bind = op.get_bind()
    ledger, notifications = _changed(bind, "downgrade")
    used = [
        table
        for table, query in (
            ("wallet_transactions", _LEDGER_USED),
            ("notifications", _NOTIFICATIONS_USED),
        )
        if bind.execute(sa.text(query)).first() is not None
    ]
    if used:
        raise RuntimeError(
            f"Cannot downgrade 0046: {' and '.join(used)} hold rows of the subscription types."
            " Nothing was changed; roll forward instead (design gate #952 §8)"
        )
    if notifications:
        op.execute(_NOTIFICATIONS_DOWNGRADE)
    if ledger:
        op.execute(_LEDGER_DOWNGRADE)
