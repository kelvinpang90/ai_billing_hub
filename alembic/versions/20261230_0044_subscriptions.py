"""subscriptions: a project's subscription, its paid periods, and the append-only record of when
its allowance became (un)available

照设计闸门 #952 v9（docs/design/SUBSCRIPTION-BILLING.md）§2.1 前三张表、§4「数据库约束」与 §8。
**只建三张新表与四个触发器**，不改任何已有的表，不回填，没有写入方（写入方由后续任务交付）：

- `project_subscriptions`：一行一份订阅。生成列 `open_slot` 未结束时等于 `project_id`、结束后为空，
  加唯一索引，所以一个项目至多一份未结束的订阅。CHECK 保证欠费或已结束的订阅不可能是「有额度」。
  不建触发器：条款、状态与公布值都要改。
- `subscription_periods`：一行一个账期，月费与额度是收费当时的快照。触发器拒绝 DELETE；UPDATE 只许
  `allowance_used`（只增不减）、`warned_at`、`exhausted_at`（只许由空变为非空）。
- `subscription_allowance_changes`：每次「有 ↔ 无额度」一行，只追加。触发器拒绝 UPDATE 与 DELETE。

账期与变化行经 `(subscription_id, tenant_id, project_id)` 复合外键指向订阅，订阅经
`(project_id, tenant_id)` 指向项目：租户、项目、订阅三者一致由数据库保证（INV-8）。外键都是
RESTRICT；每个外键在子表上都有显式声明、前导列一致的索引，MySQL 不另建隐式索引。

`app/models/subscriptions.py` 同步声明了这些列、索引与约束（同名同序），
tests/backend/test_subscriptions_migration.py 比对两边。

步骤
----

1. 读 `information_schema`，逐张判表：存在时比列（名称、顺序、类型、可空性、自增与生成列、
   `idempotency_key` 的排序规则）、主键与索引、外键（含删除规则）、生效的 CHECK 与生成列的条件。
   不比服务端默认值。
2. 读这四个名字的触发器，比所在表、时机、事件与主体（去掉首尾空白后逐字相等）。
3. 任何一项不同 → 抛错点名，**不发任何 DDL**，版本不前进。
4. 都在且一致 → 不发 DDL，只前进版本。
5. 只在要发 DDL 时预检 `@@log_bin` 与 `@@log_bin_trust_function_creators`（照 0042）：开着 binlog 而
   开关关着时应用账号建不了触发器（ERROR 1419），在第一条 DDL 之前抛错。
6. 缺什么建什么：三条 `CREATE TABLE`（父表在前，索引、外键、CHECK 都在里面），再四条
   `CREATE TRIGGER`；已在的不动。

`--sql` 离线模式读不了库：按「什么都没做过」输出三条 `CREATE TABLE` 与四条 `CREATE TRIGGER`。

§132 第 13 条分析
-----------------

**已有数据**：不读写任何已有行，不改任何已有表的列、索引、约束与触发器。

**锁表与停机**：建外键时对父表 `projects`、`users` 各取一次短暂的元数据锁，不扫行；等不到就在 3 秒
后失败（alembic/env.py 的 `lock_wait_timeout`），旧版本照跑。触发器只建在两张空的新表上。
不需要停机。`project_subscriptions` 从此算 AI 请求路径上的表：以后改它只许在线改（设计 §8）；这里
是新建，不受「一个迁移一条 DDL」的限制。

**备份**：要求前置备份（与 0005–0043 同一口径）。本版不写任何业务数据。

**部署顺序**：`deploy.sh` 先迁移、再换镜像。新旧代码并存时，旧代码不知道这三张表；新代码也还没有
读写方。先后都安全。

**失败处理**：⚠️ MySQL 的 DDL 不参与事务，每条语句各自隐式提交；单条语句是原子的。每个窗口：

- 预检失败，或第一条 `CREATE TABLE` 失败（锁等待超时、进程被杀）→ 什么都没建，版本仍是
  `0043_fx_auto_publish`；排除原因后重新部署。
- 任意两条语句之间中断 → 前几张表（空）或前几个触发器已在，版本仍是 0043；重新部署时判为形状正确，
  只补缺的。这期间没有写入方，缺触发器不会让行被改。
- 全部建成、写版本号之前中断 → 重新部署时不发 DDL，只前进版本。
- 有同名但形状不同的表或触发器 → 抛错点名，不发 DDL。人对照设计查看；确认是手工建的、表里没有行，
  才删掉它再重新部署。有行就停下，按数据事故处理。

**回滚**：只回滚代码不需要降级，旧代码不读这三张表。降级只由人手工、在线执行，先停掉写入方；离线模式
判断不了表里有没有行，直接抛错。任一张表有行就拒绝、不发 DDL：它们是财务记录，留存照账本
（设计 §6）。都为空时一条 `DROP TABLE` 删掉在的那几张（MySQL 8 的原子 DDL，触发器随表删除）。

Revision ID: 0044_subscriptions
Revises: 0043_fx_auto_publish
Create Date: 2026-12-30
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0044_subscriptions"
down_revision: str | None = "0043_fx_auto_publish"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SUBSCRIPTIONS = "project_subscriptions"
_PERIODS = "subscription_periods"
_ALLOWANCE_LOG = "subscription_allowance_changes"
# 建的顺序：父表在前。
_TABLES = (_SUBSCRIPTIONS, _PERIODS, _ALLOWANCE_LOG)

# ⚠️ 冻结的字面量：条件文本与 app/models/subscriptions.py 一致，测试比对两边。
_OPEN_SLOT = "CASE WHEN status <> 'ENDED' THEN project_id END"
_STATUS_CHECK = "status IN ('ACTIVE', 'PAST_DUE', 'ENDED')"
_MONTHLY_FEE_CHECK = "monthly_fee >= 0"
_ALLOWANCE_AMOUNT_CHECK = "allowance_amount > 0"
_ENDED_NOT_CHARGED_CHECK = "status <> 'ENDED' OR next_charge_at IS NULL"
_ALLOWANCE_AVAILABLE_CHECK = "status = 'ACTIVE' OR allowance_available = 0"
_ALLOWANCE_USED_CHECK = "allowance_used >= 0 AND allowance_used <= allowance_granted"

_CREATE_SUBSCRIPTIONS = f"""
CREATE TABLE project_subscriptions (
    id BIGINT NOT NULL AUTO_INCREMENT,
    public_id CHAR(36) NOT NULL,
    tenant_id BIGINT NOT NULL,
    project_id BIGINT NOT NULL,
    status VARCHAR(16) NOT NULL,
    monthly_fee DECIMAL(20, 8) NOT NULL,
    allowance_amount DECIMAL(20, 8) NOT NULL,
    anchor_at DATETIME NOT NULL,
    anchor_index INT NOT NULL,
    last_sequence INT NOT NULL,
    current_ends_at DATETIME NOT NULL,
    next_charge_at DATETIME NULL,
    cancel_at_period_end TINYINT(1) NOT NULL,
    idempotency_key VARCHAR(128) COLLATE utf8mb4_0900_bin NOT NULL,
    request_fingerprint CHAR(64) NOT NULL,
    allowance_available TINYINT(1) NOT NULL,
    shortfall_sequence INT NULL,
    shortfall_at DATETIME NULL,
    past_due_at DATETIME NULL,
    ended_at DATETIME NULL,
    created_by BIGINT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    open_slot BIGINT GENERATED ALWAYS AS ({_OPEN_SLOT}) STORED,
    PRIMARY KEY (id),
    CONSTRAINT uq_project_subscriptions_public_id UNIQUE (public_id),
    CONSTRAINT uq_project_subscriptions_idempotency_key UNIQUE (idempotency_key),
    CONSTRAINT uq_project_subscriptions_id_scope UNIQUE (id, tenant_id, project_id),
    UNIQUE INDEX ux_project_subscriptions_open_slot (open_slot),
    INDEX ix_project_subscriptions_project (project_id, tenant_id),
    INDEX ix_project_subscriptions_created_by (created_by),
    CONSTRAINT fk_project_subscriptions_project FOREIGN KEY (project_id, tenant_id)
        REFERENCES projects (id, tenant_id) ON DELETE RESTRICT,
    CONSTRAINT fk_project_subscriptions_created_by FOREIGN KEY (created_by)
        REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT ck_project_subscriptions_status CHECK ({_STATUS_CHECK}),
    CONSTRAINT ck_project_subscriptions_monthly_fee CHECK ({_MONTHLY_FEE_CHECK}),
    CONSTRAINT ck_project_subscriptions_allowance_amount CHECK ({_ALLOWANCE_AMOUNT_CHECK}),
    CONSTRAINT ck_project_subscriptions_ended_not_charged CHECK ({_ENDED_NOT_CHARGED_CHECK}),
    CONSTRAINT ck_project_subscriptions_allowance_available CHECK ({_ALLOWANCE_AVAILABLE_CHECK})
)
"""

_CREATE_PERIODS = f"""
CREATE TABLE subscription_periods (
    id BIGINT NOT NULL AUTO_INCREMENT,
    public_id CHAR(36) NOT NULL,
    subscription_id BIGINT NOT NULL,
    tenant_id BIGINT NOT NULL,
    project_id BIGINT NOT NULL,
    sequence INT NOT NULL,
    starts_at DATETIME NOT NULL,
    ends_at DATETIME NOT NULL,
    usable_from DATETIME NOT NULL,
    fee DECIMAL(20, 8) NOT NULL,
    allowance_granted DECIMAL(20, 8) NOT NULL,
    allowance_used DECIMAL(20, 8) NOT NULL,
    warned_at DATETIME NULL,
    exhausted_at DATETIME NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_subscription_periods_public_id UNIQUE (public_id),
    CONSTRAINT uq_subscription_periods_sequence UNIQUE (subscription_id, sequence),
    CONSTRAINT uq_subscription_periods_id_scope UNIQUE (id, tenant_id, project_id),
    INDEX ix_subscription_periods_project_ends (project_id, ends_at),
    INDEX ix_subscription_periods_subscription (subscription_id, tenant_id, project_id),
    CONSTRAINT fk_subscription_periods_subscription
        FOREIGN KEY (subscription_id, tenant_id, project_id)
        REFERENCES project_subscriptions (id, tenant_id, project_id) ON DELETE RESTRICT,
    CONSTRAINT ck_subscription_periods_allowance_used CHECK ({_ALLOWANCE_USED_CHECK})
)
"""

_CREATE_ALLOWANCE_LOG = """
CREATE TABLE subscription_allowance_changes (
    id BIGINT NOT NULL AUTO_INCREMENT,
    subscription_id BIGINT NOT NULL,
    tenant_id BIGINT NOT NULL,
    project_id BIGINT NOT NULL,
    status_version BIGINT NOT NULL,
    available TINYINT(1) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_subscription_allowance_changes_version UNIQUE (subscription_id, status_version),
    INDEX ix_subscription_allowance_changes_subscription (subscription_id, tenant_id, project_id),
    CONSTRAINT fk_subscription_allowance_changes_subscription
        FOREIGN KEY (subscription_id, tenant_id, project_id)
        REFERENCES project_subscriptions (id, tenant_id, project_id) ON DELETE RESTRICT
)
"""

# 触发器主体。MySQL 把 `FOR EACH ROW` 之后的部分原样存进 ACTION_STATEMENT，第 2 步逐字比较。
_PERIODS_UPDATE_BODY = """
BEGIN
    IF NOT (NEW.id <=> OLD.id)
       OR NOT (NEW.public_id <=> OLD.public_id)
       OR NOT (NEW.subscription_id <=> OLD.subscription_id)
       OR NOT (NEW.tenant_id <=> OLD.tenant_id)
       OR NOT (NEW.project_id <=> OLD.project_id)
       OR NOT (NEW.sequence <=> OLD.sequence)
       OR NOT (NEW.starts_at <=> OLD.starts_at)
       OR NOT (NEW.ends_at <=> OLD.ends_at)
       OR NOT (NEW.usable_from <=> OLD.usable_from)
       OR NOT (NEW.fee <=> OLD.fee)
       OR NOT (NEW.allowance_granted <=> OLD.allowance_granted) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'a paid subscription period is immutable';
    END IF;
    IF NEW.allowance_used < OLD.allowance_used THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'the used allowance of a subscription period never decreases';
    END IF;
    IF (OLD.warned_at IS NOT NULL AND NOT (NEW.warned_at <=> OLD.warned_at))
       OR (OLD.exhausted_at IS NOT NULL AND NOT (NEW.exhausted_at <=> OLD.exhausted_at)) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'warned_at and exhausted_at are written once';
    END IF;
END
"""
_PERIODS_DELETE_BODY = """
BEGIN
    SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'subscription_periods rows cannot be deleted';
END
"""
_ALLOWANCE_LOG_BODY = """
BEGIN
    SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'subscription_allowance_changes rows are immutable';
END
"""

_CREATE_PERIODS_UPDATE = f"""
CREATE TRIGGER trg_subscription_periods_before_update
BEFORE UPDATE ON subscription_periods
FOR EACH ROW
{_PERIODS_UPDATE_BODY}
"""
_CREATE_PERIODS_DELETE = f"""
CREATE TRIGGER trg_subscription_periods_before_delete
BEFORE DELETE ON subscription_periods
FOR EACH ROW
{_PERIODS_DELETE_BODY}
"""
_CREATE_ALLOWANCE_LOG_UPDATE = f"""
CREATE TRIGGER trg_subscription_allowance_changes_before_update
BEFORE UPDATE ON subscription_allowance_changes
FOR EACH ROW
{_ALLOWANCE_LOG_BODY}
"""
_CREATE_ALLOWANCE_LOG_DELETE = f"""
CREATE TRIGGER trg_subscription_allowance_changes_before_delete
BEFORE DELETE ON subscription_allowance_changes
FOR EACH ROW
{_ALLOWANCE_LOG_BODY}
"""

# 触发器名 → (所在表, 时机, 事件, 主体)。
_TRIGGERS: dict[str, tuple[str, str, str, str]] = {
    "trg_subscription_periods_before_update": (
        _PERIODS,
        "BEFORE",
        "UPDATE",
        _PERIODS_UPDATE_BODY,
    ),
    "trg_subscription_periods_before_delete": (
        _PERIODS,
        "BEFORE",
        "DELETE",
        _PERIODS_DELETE_BODY,
    ),
    "trg_subscription_allowance_changes_before_update": (
        _ALLOWANCE_LOG,
        "BEFORE",
        "UPDATE",
        _ALLOWANCE_LOG_BODY,
    ),
    "trg_subscription_allowance_changes_before_delete": (
        _ALLOWANCE_LOG,
        "BEFORE",
        "DELETE",
        _ALLOWANCE_LOG_BODY,
    ),
}

# 第 1 步比的形状。列：(名称, 类型, 可空, EXTRA)，按建表顺序；写成 information_schema 里的样子。
_COLUMNS: dict[str, list[tuple[str, str, str, str]]] = {
    _SUBSCRIPTIONS: [
        ("id", "bigint", "NO", "auto_increment"),
        ("public_id", "char(36)", "NO", ""),
        ("tenant_id", "bigint", "NO", ""),
        ("project_id", "bigint", "NO", ""),
        ("status", "varchar(16)", "NO", ""),
        ("monthly_fee", "decimal(20,8)", "NO", ""),
        ("allowance_amount", "decimal(20,8)", "NO", ""),
        ("anchor_at", "datetime", "NO", ""),
        ("anchor_index", "int", "NO", ""),
        ("last_sequence", "int", "NO", ""),
        ("current_ends_at", "datetime", "NO", ""),
        ("next_charge_at", "datetime", "YES", ""),
        ("cancel_at_period_end", "tinyint(1)", "NO", ""),
        ("idempotency_key", "varchar(128)", "NO", ""),
        ("request_fingerprint", "char(64)", "NO", ""),
        ("allowance_available", "tinyint(1)", "NO", ""),
        ("shortfall_sequence", "int", "YES", ""),
        ("shortfall_at", "datetime", "YES", ""),
        ("past_due_at", "datetime", "YES", ""),
        ("ended_at", "datetime", "YES", ""),
        ("created_by", "bigint", "YES", ""),
        ("created_at", "datetime", "NO", ""),
        ("updated_at", "datetime", "NO", ""),
        ("open_slot", "bigint", "YES", "STORED GENERATED"),
    ],
    _PERIODS: [
        ("id", "bigint", "NO", "auto_increment"),
        ("public_id", "char(36)", "NO", ""),
        ("subscription_id", "bigint", "NO", ""),
        ("tenant_id", "bigint", "NO", ""),
        ("project_id", "bigint", "NO", ""),
        ("sequence", "int", "NO", ""),
        ("starts_at", "datetime", "NO", ""),
        ("ends_at", "datetime", "NO", ""),
        ("usable_from", "datetime", "NO", ""),
        ("fee", "decimal(20,8)", "NO", ""),
        ("allowance_granted", "decimal(20,8)", "NO", ""),
        ("allowance_used", "decimal(20,8)", "NO", ""),
        ("warned_at", "datetime", "YES", ""),
        ("exhausted_at", "datetime", "YES", ""),
    ],
    _ALLOWANCE_LOG: [
        ("id", "bigint", "NO", "auto_increment"),
        ("subscription_id", "bigint", "NO", ""),
        ("tenant_id", "bigint", "NO", ""),
        ("project_id", "bigint", "NO", ""),
        ("status_version", "bigint", "NO", ""),
        ("available", "tinyint(1)", "NO", ""),
        ("created_at", "datetime", "NO", ""),
    ],
}
_KEY_COLLATION = "utf8mb4_0900_bin"

# 索引名 → (列, 唯一)。
_INDEXES: dict[str, dict[str, tuple[tuple[str, ...], bool]]] = {
    _SUBSCRIPTIONS: {
        "PRIMARY": (("id",), True),
        "uq_project_subscriptions_public_id": (("public_id",), True),
        "uq_project_subscriptions_idempotency_key": (("idempotency_key",), True),
        "uq_project_subscriptions_id_scope": (("id", "tenant_id", "project_id"), True),
        "ux_project_subscriptions_open_slot": (("open_slot",), True),
        "ix_project_subscriptions_project": (("project_id", "tenant_id"), False),
        "ix_project_subscriptions_created_by": (("created_by",), False),
    },
    _PERIODS: {
        "PRIMARY": (("id",), True),
        "uq_subscription_periods_public_id": (("public_id",), True),
        "uq_subscription_periods_sequence": (("subscription_id", "sequence"), True),
        "uq_subscription_periods_id_scope": (("id", "tenant_id", "project_id"), True),
        "ix_subscription_periods_project_ends": (("project_id", "ends_at"), False),
        "ix_subscription_periods_subscription": (
            ("subscription_id", "tenant_id", "project_id"),
            False,
        ),
    },
    _ALLOWANCE_LOG: {
        "PRIMARY": (("id",), True),
        "uq_subscription_allowance_changes_version": (("subscription_id", "status_version"), True),
        "ix_subscription_allowance_changes_subscription": (
            ("subscription_id", "tenant_id", "project_id"),
            False,
        ),
    },
}

# 外键名 → (列, 引用表, 引用列, 删除规则)。
_SCOPE = ("subscription_id", "tenant_id", "project_id")
_SCOPE_TARGET = ("id", "tenant_id", "project_id")
_FOREIGN_KEYS: dict[str, dict[str, tuple[tuple[str, ...], str, tuple[str, ...], str]]] = {
    _SUBSCRIPTIONS: {
        "fk_project_subscriptions_project": (
            ("project_id", "tenant_id"),
            "projects",
            ("id", "tenant_id"),
            "RESTRICT",
        ),
        "fk_project_subscriptions_created_by": (("created_by",), "users", ("id",), "RESTRICT"),
    },
    _PERIODS: {
        "fk_subscription_periods_subscription": (
            _SCOPE,
            _SUBSCRIPTIONS,
            _SCOPE_TARGET,
            "RESTRICT",
        ),
    },
    _ALLOWANCE_LOG: {
        "fk_subscription_allowance_changes_subscription": (
            _SCOPE,
            _SUBSCRIPTIONS,
            _SCOPE_TARGET,
            "RESTRICT",
        ),
    },
}

_CHECKS: dict[str, dict[str, str]] = {
    _SUBSCRIPTIONS: {
        "ck_project_subscriptions_status": _STATUS_CHECK,
        "ck_project_subscriptions_monthly_fee": _MONTHLY_FEE_CHECK,
        "ck_project_subscriptions_allowance_amount": _ALLOWANCE_AMOUNT_CHECK,
        "ck_project_subscriptions_ended_not_charged": _ENDED_NOT_CHARGED_CHECK,
        "ck_project_subscriptions_allowance_available": _ALLOWANCE_AVAILABLE_CHECK,
    },
    _PERIODS: {"ck_subscription_periods_allowance_used": _ALLOWANCE_USED_CHECK},
    _ALLOWANCE_LOG: {},
}

_IN_OUR_TABLES = (
    "IN ('project_subscriptions', 'subscription_periods', 'subscription_allowance_changes')"
)
_COLUMNS_QUERY = (
    "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, EXTRA, COLLATION_NAME,"
    " GENERATION_EXPRESSION FROM information_schema.COLUMNS"
    f" WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME {_IN_OUR_TABLES}"
    " ORDER BY TABLE_NAME, ORDINAL_POSITION"
)
_INDEXES_QUERY = (
    "SELECT TABLE_NAME, INDEX_NAME, COLUMN_NAME, NON_UNIQUE, SUB_PART"
    " FROM information_schema.STATISTICS"
    f" WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME {_IN_OUR_TABLES}"
    " ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
)
_FOREIGN_KEYS_QUERY = (
    "SELECT k.TABLE_NAME, k.CONSTRAINT_NAME, k.COLUMN_NAME, k.REFERENCED_TABLE_NAME,"
    " k.REFERENCED_COLUMN_NAME, r.DELETE_RULE FROM information_schema.KEY_COLUMN_USAGE k"
    " JOIN information_schema.REFERENTIAL_CONSTRAINTS r"
    " ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME"
    f" WHERE k.TABLE_SCHEMA = DATABASE() AND k.TABLE_NAME {_IN_OUR_TABLES}"
    " ORDER BY k.TABLE_NAME, k.CONSTRAINT_NAME, k.ORDINAL_POSITION"
)
# 只取生效的：NOT ENFORCED 的等于没有。
_CHECKS_QUERY = (
    "SELECT t.TABLE_NAME, c.CONSTRAINT_NAME, c.CHECK_CLAUSE"
    " FROM information_schema.CHECK_CONSTRAINTS c"
    " JOIN information_schema.TABLE_CONSTRAINTS t"
    " ON t.CONSTRAINT_SCHEMA = c.CONSTRAINT_SCHEMA AND t.CONSTRAINT_NAME = c.CONSTRAINT_NAME"
    f" WHERE c.CONSTRAINT_SCHEMA = DATABASE() AND t.TABLE_NAME {_IN_OUR_TABLES}"
    " AND t.CONSTRAINT_TYPE = 'CHECK' AND t.ENFORCED = 'YES'"
)
# 按名字找：触发器名在库内唯一，同名的挂在别的表上也要看见。
_TRIGGERS_QUERY = (
    "SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_TIMING, EVENT_MANIPULATION, ACTION_STATEMENT"
    " FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME IN ("
    "'trg_subscription_periods_before_update', 'trg_subscription_periods_before_delete',"
    " 'trg_subscription_allowance_changes_before_update',"
    " 'trg_subscription_allowance_changes_before_delete')"
)
_PREREQUISITE_QUERY = "SELECT @@log_bin, @@log_bin_trust_function_creators"


def _canonical(condition: str) -> str:
    """A condition without what MySQL adds when it stores one: quotes around names, brackets,
    charset introducers, letter case, blanks."""
    text = condition.replace("\\'", "'")
    text = re.sub(r"_(?:utf8mb4|utf8mb3|latin1)(?=')", "", text)
    return re.sub(r"[`()\s]", "", text).lower()


def _table_problems(bind: sa.engine.Connection) -> tuple[set[str], list[str]]:
    """Which of the three tables exist, and how those differ from the design (step 1)."""
    columns: dict[str, list[tuple[str, str, str, str]]] = {}
    details: dict[tuple[str, str], tuple[str | None, str]] = {}
    for table, name, kind, nullable, extra, collation, expression in bind.execute(
        sa.text(_COLUMNS_QUERY)
    ).all():
        columns.setdefault(table, []).append((name, kind, nullable, extra))
        details[table, name] = (collation, _canonical(expression or ""))
    indexes: dict[str, dict[str, tuple[tuple[str, ...], bool]]] = {t: {} for t in _TABLES}
    for table, name, column, non_unique, prefix in bind.execute(sa.text(_INDEXES_QUERY)).all():
        listed = indexes[table].get(name, ((), True))[0]
        part = column if prefix is None else f"{column}({prefix})"
        indexes[table][name] = ((*listed, part), not non_unique)
    foreign_keys: dict[str, dict[str, tuple[tuple[str, ...], str, tuple[str, ...], str]]] = {
        t: {} for t in _TABLES
    }
    for table, name, column, referred, referred_column, rule in bind.execute(
        sa.text(_FOREIGN_KEYS_QUERY)
    ).all():
        ours, _, theirs, _ = foreign_keys[table].get(name, ((), "", (), ""))
        foreign_keys[table][name] = ((*ours, column), referred, (*theirs, referred_column), rule)
    checks: dict[str, dict[str, str]] = {t: {} for t in _TABLES}
    for table, name, clause in bind.execute(sa.text(_CHECKS_QUERY)).all():
        checks[table][name] = _canonical(clause)

    problems = []
    for table in columns:
        expected_checks = {name: _canonical(text) for name, text in _CHECKS[table].items()}
        wrong = [
            what
            for what, matches in (
                ("columns", columns[table] == _COLUMNS[table]),
                ("indexes", indexes[table] == _INDEXES[table]),
                ("foreign keys", foreign_keys[table] == _FOREIGN_KEYS[table]),
                ("check constraints", checks[table] == expected_checks),
            )
            if not matches
        ]
        if table == _SUBSCRIPTIONS and "columns" not in wrong:
            if details[table, "idempotency_key"][0] != _KEY_COLLATION:
                wrong.append("collation of idempotency_key")
            if details[table, "open_slot"][1] != _canonical(_OPEN_SLOT):
                wrong.append("expression of open_slot")
        if wrong:
            problems.append(f"table {table} ({', '.join(wrong)})")
    return set(columns), problems


def _trigger_problems(bind: sa.engine.Connection) -> tuple[set[str], list[str]]:
    """Which of the four triggers exist, and those that are not the design's (step 2)."""
    found = {
        name: (table, timing, event, body.strip())
        for name, table, timing, event, body in bind.execute(sa.text(_TRIGGERS_QUERY)).all()
    }
    problems = [
        f"trigger {name}"
        for name, (*where, body) in _TRIGGERS.items()
        if name in found and found[name] != (*where, body.strip())
    ]
    return set(found), problems


def upgrade() -> None:
    tables: set[str] = set()
    triggers: set[str] = set()
    if not op.get_context().as_sql:
        bind = op.get_bind()
        # ⚠️ 先判、再写：任何一项不对都不动库，版本也不前进。
        tables, problems = _table_problems(bind)
        triggers, trigger_problems = _trigger_problems(bind)
        problems += trigger_problems
        if problems:
            raise RuntimeError(
                "Cannot upgrade to 0044: already there but not as designed: "
                + "; ".join(problems)
                + ". No DDL was issued. Have a person compare them with design gate #952 §2.1;"
                " remove one only when it is known to be hand-made and its table holds no row"
            )
        if tables == set(_TABLES) and triggers == set(_TRIGGERS):
            return
        log_bin, trusted = bind.execute(sa.text(_PREREQUISITE_QUERY)).one()
        if int(log_bin) == 1 and int(trusted) != 1:
            raise RuntimeError(
                "MySQL has binary logging on and log_bin_trust_function_creators OFF, so this"
                " account cannot create the subscription triggers (ERROR 1419). Set"
                " log_bin_trust_function_creators = ON first; nothing has been changed."
            )

    if _SUBSCRIPTIONS not in tables:
        op.execute(_CREATE_SUBSCRIPTIONS)
    if _PERIODS not in tables:
        op.execute(_CREATE_PERIODS)
    if _ALLOWANCE_LOG not in tables:
        op.execute(_CREATE_ALLOWANCE_LOG)
    if "trg_subscription_periods_before_update" not in triggers:
        op.execute(_CREATE_PERIODS_UPDATE)
    if "trg_subscription_periods_before_delete" not in triggers:
        op.execute(_CREATE_PERIODS_DELETE)
    if "trg_subscription_allowance_changes_before_update" not in triggers:
        op.execute(_CREATE_ALLOWANCE_LOG_UPDATE)
    if "trg_subscription_allowance_changes_before_delete" not in triggers:
        op.execute(_CREATE_ALLOWANCE_LOG_DELETE)


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError(
            "Cannot downgrade 0044 in --sql offline mode: whether the subscription tables hold"
            " any row can only be checked against the database. Run the downgrade online"
        )
    # ⚠️ 执行前提（见文件头「回滚」）：写入方已停，由人手工执行。
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    present = [table for table in _TABLES if inspector.has_table(table)]
    if not present:
        return
    for table in present:
        if bind.execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None:
            raise RuntimeError(
                f"Cannot downgrade 0044: {table} is not empty and holds financial records"
                " (design gate #952 §6). Nothing was changed; roll back the code without"
                " downgrading"
            )
    # 一条语句：要么都删、要么都不删；触发器随表删除。子表在前。
    op.execute(f"DROP TABLE {', '.join(reversed(present))}")
