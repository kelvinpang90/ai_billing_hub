"""usage_events: the subscription period an event used, and how much of its price it covered

照设计闸门 #952 v9（docs/design/SUBSCRIPTION-BILLING.md）§2.1「usage_events 加两列」、§3 INV-6 与
INV-8。只加列与约束，没有写入方（计费由后续任务交付）：

- `subscription_period_id`：这个事件用了哪个账期的额度，没用额度时为空。
  `(subscription_period_id, tenant_id, project_id)` 复合外键指向账期，数据库拒绝把一个项目的用量挂到
  另一个项目或另一个客户的账期上。
- `allowance_covered_amount`：额度抵掉的金额，默认 0。完整客户价 = `billable_cost` + 这一列。
- 三条 CHECK：抵扣额不为负；抵扣额大于 0 当且仅当有账期；没处理完的事件没有账期。
- 一个索引，前导列是账期：既是外键的索引，也供按账期汇总抵扣额。

`billable_cost` 的含义（钱包实际扣款）与 0018 的三个触发器都不改。其中
`trg_usage_events_processed_immutable` 拒绝对已处理事件的任何 UPDATE，自然覆盖这两列。

`app/models/usage.py` 同步声明了这些列、索引与约束（同名），
tests/backend/test_usage_allowance_migration.py 比对两边。

步骤
----

1. 读 `information_schema`，看这七样东西（两列、索引、外键、三条 CHECK）各在不在、形状对不对：
   列比类型、可空性、默认值；索引比列、唯一性与前缀长度；外键比列、引用与删除规则；CHECK 比条件，
   没有生效的当作不在。
2. 都在且一致 → 不发 DDL，只前进版本。
3. 有的在、有的不在，或有任何一样不同 → 抛错点名，**不发任何 DDL**，版本不前进。
4. 都不在 → 一条 `ALTER TABLE` 全部加上。

第 4 步是一条原子语句，所以本迁移自己只会留下「都不在」或「都在」；只有一部分在，一定是人手工改过。

`--sql` 离线模式读不了库：按「都不在」输出那一条 `ALTER TABLE`。

§132 第 13 条分析
-----------------

**已有数据**：不改、不回填。已有行在新列上取默认值（账期为空、抵扣额 0），三条 CHECK 在这样的行上
都成立。加列不触发 UPDATE 触发器，已处理的事件不受影响。

**锁表与停机**：同一条语句里加外键与 CHECK，MySQL 只能用 COPY 方式重建 `usage_events`：期间可读、
不可写，摄取与计费的写入排队，用量入账变慢；这张表不在 AI 请求路径上，AI 调用不受影响。耗时随行数
增长：设计 §8 要求上线前按生产行数实测；行数大到等不起时停下，拆成分步迁移（设计 §10）。开头要等
正在进行的、碰过这张表或 `subscription_periods` 的事务结束，等不到就在 3 秒后失败（alembic/env.py
的 `lock_wait_timeout`），旧版本照跑。不需要停机。

**备份**：要求前置备份（与 0005–0044 同一口径）。本版不写任何业务数据。

**部署顺序**：`deploy.sh` 先迁移、再换镜像。旧代码插入与更新时不带这两列，取默认值，满足全部新约束；
新约束只管新列，没有收紧旧版本会写的任何数据，所以不需要声明「先部署某个提交」。不能反过来先换镜像：
新代码查询 `usage_events` 会因缺列失败；`deploy.sh` 迁移失败就不换镜像。

**失败处理**：⚠️ MySQL 的 DDL 不参与事务，但单条语句是原子的。每个窗口：

- 检查没过，或 `ALTER TABLE` 失败（锁等待超时、进程被杀）→ 什么都没加，版本仍是
  `0044_subscriptions`；排除原因后重新部署。
- `ALTER TABLE` 成功、写版本号之前中断 → 重新部署时判为都在，不发 DDL，只前进版本。
- 有手工改过的东西 → 抛错点名，不发 DDL。人对照设计查看，确认两列没有写过值，才删掉它们再重新部署。

**回滚**：只回滚代码不需要降级，旧代码不读这两列。降级只由人手工、在线执行，先停掉写入方；离线
模式判断不了列里有没有值，直接抛错。任何一行有账期或抵扣额就拒绝、不发 DDL：那是财务证据（INV-6）。
都没有时一条 `ALTER TABLE` 全部删掉；形状与设计不同时同样拒绝。

Revision ID: 0045_usage_allowance
Revises: 0044_subscriptions
Create Date: 2026-12-30
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0045_usage_allowance"
down_revision: str | None = "0044_subscriptions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ⚠️ 冻结的字面量：条件文本与 app/models/usage.py 一致，测试比对两边。
_COVERED_CHECK = "allowance_covered_amount >= 0"
# 「大于 0 当且仅当账期非空」。写成两组条件，不用布尔等式。
_PERIOD_CHECK = (
    "(allowance_covered_amount > 0 AND subscription_period_id IS NOT NULL)"
    " OR (allowance_covered_amount <= 0 AND subscription_period_id IS NULL)"
)
_UNPROCESSED_CHECK = "status = 'PROCESSED' OR subscription_period_id IS NULL"

_ADD = f"""
ALTER TABLE usage_events
    ADD COLUMN subscription_period_id BIGINT NULL,
    ADD COLUMN allowance_covered_amount DECIMAL(20, 8) NOT NULL DEFAULT 0,
    ADD INDEX ix_usage_events_subscription_period
        (subscription_period_id, tenant_id, project_id),
    ADD CONSTRAINT fk_usage_events_subscription_period
        FOREIGN KEY (subscription_period_id, tenant_id, project_id)
        REFERENCES subscription_periods (id, tenant_id, project_id) ON DELETE RESTRICT,
    ADD CONSTRAINT ck_usage_events_allowance_covered CHECK ({_COVERED_CHECK}),
    ADD CONSTRAINT ck_usage_events_allowance_period CHECK ({_PERIOD_CHECK}),
    ADD CONSTRAINT ck_usage_events_unprocessed_allowance CHECK ({_UNPROCESSED_CHECK})
"""
_DROP = """
ALTER TABLE usage_events
    DROP CHECK ck_usage_events_unprocessed_allowance,
    DROP CHECK ck_usage_events_allowance_period,
    DROP CHECK ck_usage_events_allowance_covered,
    DROP FOREIGN KEY fk_usage_events_subscription_period,
    DROP INDEX ix_usage_events_subscription_period,
    DROP COLUMN allowance_covered_amount,
    DROP COLUMN subscription_period_id
"""

# 第 1 步比的形状，写成 information_schema 里的样子。
# 列名 → (类型, 可空, 默认值, EXTRA)。
_COLUMNS: dict[str, tuple[str, str, str | None, str]] = {
    "subscription_period_id": ("bigint", "YES", None, ""),
    "allowance_covered_amount": ("decimal(20,8)", "NO", "0.00000000", ""),
}
_SCOPE = ("subscription_period_id", "tenant_id", "project_id")
_INDEX_NAME = "ix_usage_events_subscription_period"
# (列, 唯一)。
_INDEX = (_SCOPE, False)
_FOREIGN_KEY_NAME = "fk_usage_events_subscription_period"
# (列, 引用表, 引用列, 删除规则)。
_FOREIGN_KEY = (_SCOPE, "subscription_periods", ("id", "tenant_id", "project_id"), "RESTRICT")
_CHECKS: dict[str, str] = {
    "ck_usage_events_allowance_covered": _COVERED_CHECK,
    "ck_usage_events_allowance_period": _PERIOD_CHECK,
    "ck_usage_events_unprocessed_allowance": _UNPROCESSED_CHECK,
}

_COLUMNS_QUERY = (
    "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA"
    " FROM information_schema.COLUMNS"
    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usage_events'"
    " AND COLUMN_NAME IN ('subscription_period_id', 'allowance_covered_amount')"
)
_INDEX_QUERY = (
    "SELECT COLUMN_NAME, NON_UNIQUE, SUB_PART FROM information_schema.STATISTICS"
    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'usage_events'"
    f" AND INDEX_NAME = '{_INDEX_NAME}' ORDER BY SEQ_IN_INDEX"
)
_FOREIGN_KEY_QUERY = (
    "SELECT k.COLUMN_NAME, k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, r.DELETE_RULE"
    " FROM information_schema.KEY_COLUMN_USAGE k"
    " JOIN information_schema.REFERENTIAL_CONSTRAINTS r"
    " ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME"
    " WHERE k.TABLE_SCHEMA = DATABASE() AND k.TABLE_NAME = 'usage_events'"
    f" AND k.CONSTRAINT_NAME = '{_FOREIGN_KEY_NAME}' ORDER BY k.ORDINAL_POSITION"
)
# 只取生效的：NOT ENFORCED 的等于没有。
_CHECKS_QUERY = (
    "SELECT c.CONSTRAINT_NAME, c.CHECK_CLAUSE FROM information_schema.CHECK_CONSTRAINTS c"
    " JOIN information_schema.TABLE_CONSTRAINTS t"
    " ON t.CONSTRAINT_SCHEMA = c.CONSTRAINT_SCHEMA AND t.CONSTRAINT_NAME = c.CONSTRAINT_NAME"
    " WHERE c.CONSTRAINT_SCHEMA = DATABASE() AND t.TABLE_NAME = 'usage_events'"
    " AND t.CONSTRAINT_TYPE = 'CHECK' AND t.ENFORCED = 'YES'"
    " AND c.CONSTRAINT_NAME IN ('ck_usage_events_allowance_covered',"
    " 'ck_usage_events_allowance_period', 'ck_usage_events_unprocessed_allowance')"
)
_USED_QUERY = (
    "SELECT 1 FROM usage_events"
    " WHERE subscription_period_id IS NOT NULL OR allowance_covered_amount <> 0 LIMIT 1"
)


def _canonical(condition: str) -> str:
    """A condition without what MySQL adds when it stores one: quotes around names, brackets,
    charset introducers, letter case, blanks."""
    text = condition.replace("\\'", "'")
    text = re.sub(r"_(?:utf8mb4|utf8mb3|latin1)(?=')", "", text)
    return re.sub(r"[`()\s]", "", text).lower()


def _expected() -> dict[str, object]:
    """The seven things this revision adds, by name."""
    return {
        **{f"column {name}": shape for name, shape in _COLUMNS.items()},
        f"index {_INDEX_NAME}": _INDEX,
        f"foreign key {_FOREIGN_KEY_NAME}": _FOREIGN_KEY,
        **{f"check {name}": _canonical(text) for name, text in _CHECKS.items()},
    }


def _found(bind: sa.engine.Connection) -> dict[str, object]:
    """Those of the seven that exist, as the database describes them (step 1)."""
    found: dict[str, object] = {
        f"column {name}": tuple(shape)
        for name, *shape in bind.execute(sa.text(_COLUMNS_QUERY)).all()
    }
    index = bind.execute(sa.text(_INDEX_QUERY)).all()
    if index:
        columns = tuple(c if prefix is None else f"{c}({prefix})" for c, _, prefix in index)
        found[f"index {_INDEX_NAME}"] = (columns, not index[0][1])
    key = bind.execute(sa.text(_FOREIGN_KEY_QUERY)).all()
    if key:
        found[f"foreign key {_FOREIGN_KEY_NAME}"] = (
            tuple(row[0] for row in key),
            key[0][1],
            tuple(row[2] for row in key),
            key[0][3],
        )
    for name, clause in bind.execute(sa.text(_CHECKS_QUERY)).all():
        found[f"check {name}"] = _canonical(clause)
    return found


def _in_place(bind: sa.engine.Connection, action: str) -> bool:
    """Whether all seven are there (`True`) or none (`False`); anything else is refused."""
    found = _found(bind)
    if not found:
        return False
    problems = [
        f"{name} ({'different' if name in found else 'missing'})"
        for name, shape in _expected().items()
        if found.get(name) != shape
    ]
    if problems:
        raise RuntimeError(
            f"Cannot {action} 0045: usage_events is partly changed already, not as designed: "
            + "; ".join(problems)
            + ". No DDL was issued. This revision adds everything in one statement, so the table"
            " was changed by hand: have a person compare it with design gate #952 §2.1 first"
        )
    return True


def upgrade() -> None:
    if not op.get_context().as_sql and _in_place(op.get_bind(), "upgrade to"):
        return
    op.execute(_ADD)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "Cannot downgrade 0045 in --sql offline mode: whether any usage event used an"
            " allowance can only be checked against the database. Run the downgrade online"
        )
    # ⚠️ 执行前提（见文件头「回滚」）：写入方已停，由人手工执行。
    bind = op.get_bind()
    if not _in_place(bind, "downgrade"):
        return
    if bind.execute(sa.text(_USED_QUERY)).first() is not None:
        raise RuntimeError(
            "Cannot downgrade 0045: usage_events holds events paid from a subscription allowance"
            " (INV-6). Nothing was changed; roll back the code without downgrading"
        )
    op.execute(_DROP)
