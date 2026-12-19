"""fx rate versions: a published BNM version may have no approver (published by the system)

照设计闸门 #908 v1 §2「数据库」与 §8。只换 `fx_rate_versions` 的一条 CHECK
`ck_fx_rate_versions_approved`，同名先删后加，在**一条** `ALTER TABLE` 里：

- 原来（0015）：`PUBLISHED` / `RETIRED` 必有发布人与发布时刻；
- 现在：必有发布时刻；没有发布人的只能是 `source = 'BNM'`（系统按规则自动发布的）。
  手工录入的汇率在数据库层仍不可能无人发布。

`app/models/fx_rates.py` 的 `APPROVED_CHECK` 同步了条件文本，
tests/backend/test_fx_auto_publish_migration.py 比对两边。触发器不用动：0033 的 BEFORE UPDATE
只要求发布之后 `approved_by` 不变，不要求非空。

步骤
----

在线时先读这条 CHECK 的现状：已经是新条件 → 直接返回，不发任何语句；是 0015 的条件 → 发那条
ALTER；都不是（不存在，或被手工改过）→ 抛错、不发任何 DDL，由人对照设计查看。

`--sql` 离线模式读不了库：直接输出那条 ALTER。

§132 第 13 条分析
-----------------

**已有数据**：不改任何已有行。新条件严格放宽，满足旧条件的行都满足新条件。

**锁表与停机**：换 CHECK 让 MySQL 重建 `fx_rate_versions`（`ALGORITHM=COPY`），期间对它的写入在
元数据锁上排队、读照常；ALTER 等正在进行的、碰过它的事务（包括计费）结束。表很小（生产几十行），
秒级以内。不需要停机。

**备份**：要求前置备份（与 0005–0042 同一口径）。本版不写任何业务数据。

**部署顺序**：`deploy.sh` 先迁移、再换镜像。迁移之后、新容器起来之前，旧代码照常运行：约束只
放宽，旧代码写入的已发布行都有发布人。

**失败处理**：⚠️ MySQL 的 DDL 不参与事务，`ALTER TABLE` 与写 `alembic_version` 之间有失败窗口。
只有一条 ALTER，MySQL 8 的 InnoDB DDL 是原子的：

- ALTER 失败（锁等待超时、进程被杀）→ 表不变，版本仍是 `0042_usage_rebills`，重新部署即可；
- ALTER 成功、写版本号之前退出 → 重新部署时判为已是新条件，不发语句，只前进版本。

**回滚**：只回滚代码不需要降级，旧代码能读发布人为空的行。`downgrade` 把旧条件加回去，前提是
没有系统发布的行（`approved_by` 为空的 `PUBLISHED` / `RETIRED`）；有就拒绝、不发任何 DDL：它们可能
已被用量引用（INV-6），不能删，也不能补一个假的发布人。离线降级查不了这个前提，直接拒绝。

Revision ID: 0043_fx_auto_publish
Revises: 0042_usage_rebills
Create Date: 2026-12-19
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0043_fx_auto_publish"
down_revision: str | None = "0042_usage_rebills"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VERSIONS = "fx_rate_versions"
_CHECK_NAME = "ck_fx_rate_versions_approved"
# ⚠️ 冻结的字面量：新条件与 app/models/fx_rates.py 的 APPROVED_CHECK 一致，旧条件与 0015 一致。
_CHECK = (
    "status NOT IN ('PUBLISHED', 'RETIRED')"
    " OR (approved_at IS NOT NULL AND (approved_by IS NOT NULL OR source = 'BNM'))"
)
_CHECK_0015 = (
    "status NOT IN ('PUBLISHED', 'RETIRED')"
    " OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)"
)
# MySQL 8.4 保存这两个条件的规范写法，去掉字符集前缀与引号前的反斜杠之后。
_CLAUSE = (
    "((`status` not in ('PUBLISHED','RETIRED')) or ((`approved_at` is not null)"
    " and ((`approved_by` is not null) or (`source` = 'BNM'))))"
)
_CLAUSE_0015 = (
    "((`status` not in ('PUBLISHED','RETIRED')) or ((`approved_by` is not null)"
    " and (`approved_at` is not null)))"
)
_CLAUSE_QUERY = (
    "SELECT c.CHECK_CLAUSE FROM information_schema.CHECK_CONSTRAINTS c"
    " JOIN information_schema.TABLE_CONSTRAINTS t"
    " ON t.CONSTRAINT_SCHEMA = c.CONSTRAINT_SCHEMA AND t.CONSTRAINT_NAME = c.CONSTRAINT_NAME"
    f" WHERE c.CONSTRAINT_SCHEMA = DATABASE() AND t.TABLE_NAME = '{_VERSIONS}'"
    f" AND c.CONSTRAINT_NAME = '{_CHECK_NAME}' AND t.ENFORCED = 'YES'"
)
_SYSTEM_PUBLISHED_QUERY = (
    f"SELECT 1 FROM {_VERSIONS}"
    " WHERE status IN ('PUBLISHED', 'RETIRED') AND approved_by IS NULL LIMIT 1"
)


def _replace_check(condition: str) -> str:
    return (
        f"ALTER TABLE {_VERSIONS}\n"
        f"    DROP CHECK {_CHECK_NAME},\n"
        f"    ADD CONSTRAINT {_CHECK_NAME} CHECK ({condition})"
    )


def _current_clause(bind: sa.engine.Connection) -> str | None:
    """The enforced CHECK as MySQL stores it, without charset introducers; `None` if absent."""
    clause = bind.execute(sa.text(_CLAUSE_QUERY)).scalar_one_or_none()
    if clause is None:
        return None
    return re.sub(r"_(?:utf8mb4|utf8mb3|latin1)(?=\\?')", "", str(clause)).replace("\\'", "'")


def _unexpected(direction: str, clause: str | None) -> RuntimeError:
    return RuntimeError(
        f"Cannot {direction} 0043: {_CHECK_NAME} on {_VERSIONS} is neither the condition of 0015"
        f" nor the one of 0043 (found: {clause}). No DDL was issued. The table was changed by"
        " hand: have a person compare it with design gate #908 §2 first"
    )


def upgrade() -> None:
    if op.get_context().as_sql:
        op.execute(_replace_check(_CHECK))
        return
    clause = _current_clause(op.get_bind())
    if clause == _CLAUSE:
        return
    if clause != _CLAUSE_0015:
        raise _unexpected("upgrade to", clause)
    op.execute(_replace_check(_CHECK))


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "Cannot downgrade 0043 in --sql offline mode: whether the system has published any"
            " FX rate can only be checked against the database. Run the downgrade online"
        )
    bind = op.get_bind()
    clause = _current_clause(bind)
    if clause == _CLAUSE_0015:
        return
    if clause != _CLAUSE:
        raise _unexpected("downgrade", clause)
    if bind.execute(sa.text(_SYSTEM_PUBLISHED_QUERY)).first() is not None:
        raise RuntimeError(
            f"Cannot downgrade 0043: {_VERSIONS} holds versions published by the system (no"
            " approver). Usage events may refer to them (INV-6), so they can be neither deleted"
            " nor given an approver. Nothing was changed; roll back the code without downgrading"
        )
    op.execute(_replace_check(_CHECK_0015))
