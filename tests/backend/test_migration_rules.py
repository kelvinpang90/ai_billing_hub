"""Migration rules of design gate #916 v11 §2.6 (AIH-TASK-286).

三条规则，对应设计 §7 的「删除迁移必须声明」「迁移锁」「迁移写法」：

- **等锁上限 3 秒**：`alembic/env.py` 在线模式下给 MySQL 迁移连接设
  会话级 `lock_wait_timeout = 3`。用临时目录里的 env.py 副本与样例迁移、
  连测试自建的临时库来证明（不往 `alembic/versions` 放东西，
  也不碰 worker 库的版本表）。
- **SAFE_AFTER 声明**：`upgrade()` 里有删列、删表、改名时，模块级必须有
  独占一行的 `SAFE_AFTER = "<40 位小写十六进制提交 SHA>"`。
  部署脚本按这一行的原文解析（AIH-TASK-287），所以写法差一点也失败。
  收紧约束查不出来，靠审查清单（scripts/review_checklist.md）。
- **AI 请求路径用到的表只许在线改**：见 `AI_PATH_TABLES`。

静态检查用 ast 读每个新迁移除 `downgrade()` 以外的全部代码（辅助函数、
模块级字符串常量都算），找出 op 上的结构操作，以及 `execute`、
`exec_driver_sql`、`sa.text` 收到的 SQL。SQL 必须是测试读得出的字面量：
字符串、模块级字符串常量、函数里只赋值一次的局部变量，以及它们的
f-string 与 `+`；别的（函数返回值、SQLAlchemy 表达式）一律失败并提示改写。
只读写数据的语句（SELECT、INSERT、UPDATE、DELETE、SET……）不算改结构。
`ALTER TABLE t DROP c` 不写 COLUMN 也是删列，同样要 SAFE_AFTER。

方言分支只认 `if op.get_bind().dialect.name == "mysql":` 这一种写法：
`if` 体按 MySQL 查，`else` 按 SQLite 查（SQLite 的删除与改名不要
SAFE_AFTER，也可以用 op 方法改上面那些表），分支之外按 MySQL 查。

实现时已有的迁移按文件名冻结在 `FROZEN_MIGRATIONS`，历史迁移不追溯。

MySQL 那几条需要 `BILLING_TEST_DATABASE_URL`；本地没设时 skip，
不要把 skipped 读成 passed。
"""

from __future__ import annotations

import ast
import os
import pathlib
import re
import shutil
import textwrap
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from alembic import command

ROOT = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "alembic" / "versions"
ENV_PY = ROOT / "alembic" / "env.py"

TEST_DATABASE_URL = os.environ.get("BILLING_TEST_DATABASE_URL", "")

needs_mysql = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="BILLING_TEST_DATABASE_URL is not set; the lock-wait tests need a real MySQL",
)

# ⚠️ 冻结的清单：本规则落地时已有的迁移，不追溯。不许往里加，加进来的
# 新迁移就逃过了检查：`test_the_frozen_list_ends_at_0043` 钉住最大的序号。
FROZEN_MIGRATIONS = frozenset(
    {
        "20260911_0001_baseline.py",
        "20260912_0002_auth_tables.py",
        "20260912_0003_two_factor.py",
        "20260912_0004_password_reset_outbox.py",
        "20260919_0005_tenants_projects.py",
        "20260919_0006_wallets_ledger.py",
        "20260925_0007_integration_access.py",
        "20260928_0008_webhook_signing.py",
        "20260928_0009_tenant_account_status.py",
        "20260928_0010_audit_logs_append_only.py",
        "20260928_0011_audit_logs_query_indexes.py",
        "20260929_0012_ai_catalog.py",
        "20260929_0013_provider_prices.py",
        "20260929_0014_pricing_rules.py",
        "20260929_0015_fx_rates.py",
        "20260929_0017_usage_events.py",
        "20260929_0018_usage_billing.py",
        "20260930_0016_lock_tables_no_update.py",
        "20261008_0019_internal_metering.py",
        "20261009_0020_status_sync.py",
        "20261013_0021_ai_module.py",
        "20261017_0022_tax_policy.py",
        "20261018_0023_wallet_ledger_reference_index.py",
        "20261019_0024_session_revocation.py",
        "20261019_0025_customer_portal_accounts.py",
        "20261023_0026_usage_customer_indexes.py",
        "20261026_0027_wallet_transactions_created_index.py",
        "20261028_0028_notifications.py",
        "20261029_0029_wallet_reconciliation.py",
        "20261030_0030_pricing_rule_project_scope.py",
        "20261031_0031_provider_price_backstop.py",
        "20261101_0032_pricing_rule_backstop.py",
        "20261101_0033_fx_rate_backstop.py",
        "20261101_0034_tax_policy_backstop.py",
        "20261104_0035_monthly_statements.py",
        "20261106_0036_payments.py",
        "20261107_0037_payment_review.py",
        "20261108_0038_payment_settings.py",
        "20261109_0039_payment_receipts.py",
        "20261116_0040_reset_request_index.py",
        "20261117_0041_provider_cost_reconciliations.py",
        "20261124_0042_usage_rebills.py",
        "20261219_0043_fx_auto_publish.py",
    }
)
LAST_FROZEN_SEQUENCE = 43

# 设计 §2.6：AI 请求路径用到的表。
AI_PATH_TABLES = frozenset(
    {
        "ai_client_keys",
        "tenants",
        "projects",
        "ai_providers",
        "ai_models",
        "ai_model_aliases",
        "ai_usage_outbox",
        "project_subscriptions",
    }
)

_SEQUENCE = re.compile(r"\d{8}_(\d{4})_")


def _sequence(filename: str) -> int | None:
    match = _SEQUENCE.match(filename)
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# 静态检查
# ---------------------------------------------------------------------------

# 部署脚本按这一行的原文解析（AIH-TASK-287）：
# 顶格、双引号、等号两边各一个空格、行尾无注释。
SAFE_AFTER_LINE = re.compile(r'SAFE_AFTER = "[0-9a-f]{40}"')

# op 上的结构操作，及其表名参数（位置序号, 关键字名）。`create_table`
# 建的是新表，不算改已有的表；`batch_alter_table` 本身不发 DDL，
# 里面的每个操作各算一条。
_OP_TABLE_ARGS: dict[str, tuple[tuple[int, str], ...]] = {
    "add_column": ((0, "table_name"),),
    "drop_column": ((0, "table_name"),),
    "alter_column": ((0, "table_name"),),
    "drop_table": ((0, "table_name"),),
    "rename_table": ((0, "old_table_name"), (1, "new_table_name")),
    "create_index": ((1, "table_name"),),
    "drop_index": ((1, "table_name"),),
    "create_unique_constraint": ((1, "table_name"),),
    "create_foreign_key": ((1, "source_table"),),
    "create_check_constraint": ((1, "table_name"),),
    "create_primary_key": ((1, "table_name"),),
    "drop_constraint": ((1, "table_name"),),
    "create_table_comment": ((0, "table_name"),),
    "drop_table_comment": ((0, "table_name"),),
    "batch_alter_table": ((0, "table_name"),),
    "create_table": (),
    "drop_all": (),
}
_OP_REMOVALS = frozenset({"drop_column", "drop_table", "rename_table", "drop_all"})

# 只读写数据、不改结构的语句。
_DATA_KEYWORDS = frozenset(
    {
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "REPLACE",
        "WITH",
        "SET",
        "DO",
        "SHOW",
        "DESCRIBE",
        "DESC",
        "EXPLAIN",
        "PRAGMA",
        "VALUES",
    }
)

# `ALTER TABLE t DROP c` 不写 COLUMN 也是删列；DROP 后面跟这些词的不是。
_DROP_NOT_A_COLUMN = (
    "COLUMN",
    "TABLE",
    "TABLES",
    "TEMPORARY",
    "INDEX",
    "KEY",
    "UNIQUE",
    "FULLTEXT",
    "SPATIAL",
    "PRIMARY",
    "FOREIGN",
    "CONSTRAINT",
    "CHECK",
    "DEFAULT",
    "PARTITION",
    "TRIGGER",
    "VIEW",
    "PROCEDURE",
    "FUNCTION",
    "EVENT",
    "DATABASE",
    "SCHEMA",
    "USER",
    "ROLE",
    "SERVER",
    "TABLESPACE",
    "LOGFILE",
    "RESOURCE",
    "UNDO",
)
_REMOVALS = (
    ("DROP COLUMN", re.compile(r"\bDROP\s+COLUMN\b", re.I)),
    ("DROP TABLE", re.compile(r"\bDROP\s+(?:TEMPORARY\s+)?TABLES?\b", re.I)),
    ("RENAME", re.compile(r"\bRENAME\b(?!\s+(?:INDEX|KEY)\b)", re.I)),
    ("CHANGE", re.compile(r"\bCHANGE\b", re.I)),
    (
        "DROP <column> (without the COLUMN keyword)",
        re.compile(rf"\bDROP\s+(?!(?:{'|'.join(_DROP_NOT_A_COLUMN)})\b)[`\w]", re.I),
    ),
)

_IDENT = r"(`?[\w$]+`?(?:\.`?[\w$]+`?)?)"
_SINGLE_TARGET = (
    ("alter", re.compile(rf"^ALTER\s+TABLE\s+{_IDENT}", re.I)),
    ("truncate", re.compile(rf"^TRUNCATE\s+(?:TABLE\s+)?{_IDENT}", re.I)),
    (
        "alter",
        re.compile(
            r"^CREATE\s+(?:UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\s+\S+\s+"
            rf"(?:USING\s+\w+\s+)?ON\s+{_IDENT}",
            re.I,
        ),
    ),
    ("alter", re.compile(rf"^DROP\s+INDEX\s+\S+\s+ON\s+{_IDENT}", re.I)),
    (
        "trigger",
        re.compile(
            r"^CREATE\s+(?:DEFINER\s*=\s*\S+\s+)?TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+"
            rf"(?:BEFORE|AFTER)\s+(?:INSERT|UPDATE|DELETE)\s+ON\s+{_IDENT}",
            re.I,
        ),
    ),
)
_DROP_TABLES = re.compile(r"^DROP\s+(?:TEMPORARY\s+)?TABLES?\s+(?:IF\s+EXISTS\s+)?(.+)$", re.I)
_RENAME_TABLES = re.compile(r"^RENAME\s+TABLES?\s+(.+)$", re.I)
_DROP_TRIGGER = re.compile(r"^DROP\s+TRIGGER\b", re.I)
_CREATE_TABLE = re.compile(r"^CREATE\s+(?:TEMPORARY\s+)?TABLE\b", re.I)
_LEADING_COMMENT = re.compile(r"^\s*(?:--[^\n]*(?:\n|$)|#[^\n]*(?:\n|$)|/\*(?!!).*?\*/)", re.S)
_ADDS_FOREIGN_KEY_OR_CHECK = re.compile(
    r"\bADD\b(?:(?!\bADD\b|\bDROP\b).)*?\b(?:FOREIGN\s+KEY|REFERENCES|CHECK)\b", re.I | re.S
)
_MYSQL_DIALECT_NAME = ast.dump(ast.parse("op.get_bind().dialect.name", mode="eval").body)

_DESIGN = "design gate #916 v11 §2.6"
_OP_EXECUTE_ONLY = "AI request path tables change only through op.execute with literal SQL"


def _squash(sql: str) -> str:
    return " ".join(sql.split())


def _statements(sql: str) -> list[str]:
    """Split on `;`, drop leading comments, squash whitespace; empty pieces are left out."""
    statements = []
    for piece in sql.split(";"):
        while match := _LEADING_COMMENT.match(piece):
            piece = piece[match.end() :]
        if squashed := _squash(piece):
            statements.append(squashed)
    return statements


def _first_keyword(statement: str) -> str:
    match = re.match(r"\(*\s*([A-Za-z]+)", statement)
    return match.group(1).upper() if match else ""


def _changes_structure(statement: str) -> bool:
    return _first_keyword(statement) not in _DATA_KEYWORDS


def _removal_kinds(statement: str) -> list[str]:
    if not _changes_structure(statement):
        return []
    return [what for what, pattern in _REMOVALS if pattern.search(statement)]


def _table_name(raw: str) -> str:
    return raw.strip().strip("`\"'").split(".")[-1].strip("`\"'").lower()


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w$]+", text.lower()))


def _target(statement: str) -> tuple[str, set[str]]:
    """What kind of structural statement this is, and which existing tables it changes."""
    for kind, pattern in _SINGLE_TARGET:
        if match := pattern.match(statement):
            return kind, {_table_name(match.group(1))}
    if match := _DROP_TABLES.match(statement):
        return "drop_table", _words(match.group(1))
    if match := _RENAME_TABLES.match(statement):
        return "rename_table", _words(match.group(1))
    if _DROP_TRIGGER.match(statement):
        return "trigger", set()
    if _CREATE_TABLE.match(statement):
        return "create_table", set()
    # 看不出形状的（OPTIMIZE、LOCK TABLES、CREATE VIEW……）：
    # 提到哪张表就算改了哪张。
    return "other", _words(statement)


def _online(statement: str) -> bool:
    algorithms = [a.upper() for a in re.findall(r"\bALGORITHM\s*=\s*(\w+)", statement, re.I)]
    locks = [lock.upper() for lock in re.findall(r"\bLOCK\s*=\s*(\w+)", statement, re.I)]
    return algorithms == ["INSTANT"] or (algorithms == ["INPLACE"] and locks == ["NONE"])


def _is_text_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "text"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "text"
        and isinstance(func.value, ast.Name)
        and func.value.id in {"sa", "sqlalchemy"}
    )


def _is_mysql_branch(test: ast.expr) -> bool:
    """Only `if op.get_bind().dialect.name == "mysql":` counts as a dialect branch."""
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "mysql"
        and ast.dump(test.left) == _MYSQL_DIALECT_NAME
    )


def _single_assignment(node: ast.stmt) -> tuple[str, ast.expr] | None:
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ):
        return node.targets[0].id, node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
        return node.target.id, node.value
    return None


def _function_scope(func: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, ast.expr | None]:
    """Locals assigned once by a plain `name = value`; parameters and the rest are unknown."""
    stores = Counter(
        node.id
        for node in ast.walk(func)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    )
    values = {}
    for node in ast.walk(func):
        if isinstance(node, ast.stmt) and (assignment := _single_assignment(node)):
            values[assignment[0]] = assignment[1]
    arguments = func.args
    parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
    parameters += [a for a in (arguments.vararg, arguments.kwarg) if a is not None]
    scope: dict[str, ast.expr | None] = {parameter.arg: None for parameter in parameters}
    for name, count in stores.items():
        scope[name] = values.get(name) if count == 1 else None
    return scope


class _Resolver:
    """Turns an expression into the SQL text it always evaluates to, or `None` when it cannot."""

    def __init__(self, tree: ast.Module) -> None:
        assigned: Counter[str] = Counter()
        values: dict[str, ast.expr] = {}
        for node in tree.body:
            if assignment := _single_assignment(node):
                values[assignment[0]] = assignment[1]
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        assigned[child.id] += 1
        self._module = {name: value for name, value in values.items() if assigned[name] == 1}

    def module_text(self, name: str) -> str | None:
        return self.resolve(ast.Name(id=name, ctx=ast.Load()), {})

    def resolve(
        self, node: ast.AST, scope: dict[str, ast.expr | None], seen: frozenset[str] = frozenset()
    ) -> str | None:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return node.value
            if isinstance(node.value, int) and not isinstance(node.value, bool):
                return str(node.value)
            return None
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    parts.append(str(value.value))
                    continue
                if not isinstance(value, ast.FormattedValue) or value.format_spec is not None:
                    return None
                part = self.resolve(value.value, scope, seen)
                if part is None:
                    return None
                parts.append(part)
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.resolve(node.left, scope, seen)
            right = self.resolve(node.right, scope, seen)
            return None if left is None or right is None else left + right
        if _is_text_call(node):
            assert isinstance(node, ast.Call)
            if len(node.args) != 1 or node.keywords:
                return None
            return self.resolve(node.args[0], scope, seen)
        if isinstance(node, ast.Name):
            if node.id in seen:
                return None
            seen = seen | {node.id}
            if node.id in scope:
                local = scope[node.id]
                return None if local is None else self.resolve(local, scope, seen)
            value = self._module.get(node.id)
            return None if value is None else self.resolve(value, {}, seen)
        return None


@dataclass(frozen=True)
class _Statement:
    line: int
    sqlite: bool
    via_op_execute: bool
    sql: str


@dataclass(frozen=True)
class _OpCall:
    line: int
    sqlite: bool
    method: str
    tables: tuple[str, ...] | None  # None：op 上的调用，表名读不出
    renames: bool


class _Collector:
    def __init__(self, tree: ast.Module) -> None:
        self.resolver = _Resolver(tree)
        self.statements: list[_Statement] = []
        self.op_calls: list[_OpCall] = []
        self.problems: list[str] = []
        self.site_texts: set[str] = set()
        self._consumed: set[int] = set()

    def walk(self, node: ast.AST, scope: dict[str, ast.expr | None], sqlite: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = {**scope, **_function_scope(node)}
        if isinstance(node, ast.If) and _is_mysql_branch(node.test):
            for child in node.body:
                self.walk(child, scope, sqlite)
            for child in node.orelse:
                self.walk(child, scope, True)
            return
        if isinstance(node, ast.Call):
            self._call(node, scope, sqlite)
        for child in ast.iter_child_nodes(node):
            self.walk(child, scope, sqlite)

    def _call(self, node: ast.Call, scope: dict[str, ast.expr | None], sqlite: bool) -> None:
        if _is_text_call(node):
            if id(node) not in self._consumed:
                self._sql(node, node.args[0] if node.args else None, scope, sqlite, False)
            return
        func = node.func
        if not isinstance(func, ast.Attribute):
            return
        on_op = isinstance(func.value, ast.Name) and func.value.id == "op"
        if func.attr in {"execute", "exec_driver_sql"}:
            argument = node.args[0] if node.args else None
            if argument is not None and _is_text_call(argument):
                self._consumed.add(id(argument))
            self._sql(node, argument, scope, sqlite, on_op and func.attr == "execute")
        elif func.attr in _OP_TABLE_ARGS:
            self._op_call(node, func.attr, on_op, scope, sqlite)

    def _sql(
        self,
        node: ast.Call,
        argument: ast.expr | None,
        scope: dict[str, ast.expr | None],
        sqlite: bool,
        via_op_execute: bool,
    ) -> None:
        sql = None if argument is None else self.resolver.resolve(argument, scope)
        if sql is None:
            self.problems.append(
                f"line {node.lineno}: the SQL is not a literal this test can read; write it as a"
                " string literal or a module-level string constant (f-strings and + of those are"
                f" fine) so the rules of {_DESIGN} can be checked"
            )
            return
        self.site_texts.add(_squash(sql))
        for statement in _statements(sql):
            self.statements.append(_Statement(node.lineno, sqlite, via_op_execute, statement))

    def _op_call(
        self,
        node: ast.Call,
        method: str,
        on_op: bool,
        scope: dict[str, ast.expr | None],
        sqlite: bool,
    ) -> None:
        tables: tuple[str, ...] | None = ()
        if on_op:
            names = []
            for index, keyword in _OP_TABLE_ARGS[method]:
                if len(node.args) > index:
                    expression = node.args[index]
                else:
                    expression = next((k.value for k in node.keywords if k.arg == keyword), None)
                value = None if expression is None else self.resolver.resolve(expression, scope)
                if value is None:
                    tables = None
                    break
                names.append(_table_name(value))
            else:
                tables = tuple(names)
        renames = method == "alter_column" and any(
            k.arg == "new_column_name" for k in node.keywords
        )
        self.op_calls.append(_OpCall(node.lineno, sqlite, method, tables, renames))


def _downgrade(tree: ast.Module) -> ast.AST | None:
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "downgrade":
            return node
    return None


def _checked_constants(tree: ast.Module, resolver: _Resolver) -> list[tuple[str, int, str]]:
    """Module-level string constants, except those only `downgrade()` uses (maybe via others)."""
    downgrade = _downgrade(tree)
    constants: dict[str, tuple[ast.stmt, str]] = {}
    for node in tree.body:
        if (assignment := _single_assignment(node)) and (
            text := resolver.module_text(assignment[0])
        ) is not None:
            constants[assignment[0]] = (node, text)
    owners = {id(node): name for name, (node, _) in constants.items()}
    references: dict[str, list[str | None]] = {name: [] for name in constants}
    for node in tree.body:
        owner = "<downgrade>" if node is downgrade else owners.get(id(node))
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Name)
                and isinstance(child.ctx, ast.Load)
                and child.id in constants
            ):
                references[child.id].append(owner)
    skipped = {name for name, found in references.items() if found}
    changed = True
    while changed:
        changed = False
        for name in sorted(skipped):
            if any(
                owner is None or (owner != "<downgrade>" and owner not in skipped)
                for owner in references[name]
            ):
                skipped.discard(name)
                changed = True
    return [
        (name, node.lineno, text) for name, (node, text) in constants.items() if name not in skipped
    ]


def _safe_after_declared(source: str, tree: ast.Module) -> bool:
    lines = [
        number
        for number, line in enumerate(source.splitlines(), start=1)
        if SAFE_AFTER_LINE.fullmatch(line)
    ]
    assigned = [
        node.lineno
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "SAFE_AFTER"
    ]
    return source.count("SAFE_AFTER") == 1 and len(lines) == 1 and assigned == lines


def _safe_after_problems(source: str, tree: ast.Module, collector: _Collector) -> list[str]:
    removals = [
        f"line {s.line}: {what}"
        for s in collector.statements
        if not s.sqlite
        for what in _removal_kinds(s.sql)
    ]
    removals += [
        f"line {c.line}: op.{c.method}" if c.method != "alter_column" else f"line {c.line}: rename"
        for c in collector.op_calls
        if not c.sqlite and (c.method in _OP_REMOVALS or c.renames)
    ]
    for name, line, text in _checked_constants(tree, collector.resolver):
        if _squash(text) in collector.site_texts:
            continue
        removals += [
            f"line {line}: {what} in module constant {name}"
            for statement in _statements(text)
            for what in _removal_kinds(statement)
        ]
    if "SAFE_AFTER" in source:
        if _safe_after_declared(source, tree):
            return []
        return [
            'SAFE_AFTER must be exactly one top-level line `SAFE_AFTER = "<40 lowercase hex'
            ' commit sha>"` (double quotes, one space around =, no comment), and the name may'
            " not appear anywhere else in the file: deploy.sh parses that line verbatim"
            " (AIH-TASK-287)"
        ]
    if removals:
        return [
            f"SAFE_AFTER missing: upgrade() drops or renames ({'; '.join(removals)}). Add"
            ' the top-level line `SAFE_AFTER = "<40 lowercase hex commit sha>"`, the commit'
            f" on main after which no code uses the old structure ({_DESIGN})"
        ]
    return []


def _foreign_key_check_problems(tree: ast.Module, collector: _Collector) -> list[str]:
    texts = [(s.line, s.sql) for s in collector.statements]
    texts += [(line, text) for _, line, text in _checked_constants(tree, collector.resolver)]
    return [
        f"line {line}: turning off foreign_key_checks is not allowed ({_DESIGN}); a change that"
        " needs it has to raise the design version first"
        for line, text in texts
        if "foreign_key_checks" in text.lower()
    ]


def _ai_table_problems(collector: _Collector) -> list[str]:
    problems: list[str] = []
    touched: set[str] = set()
    ddl: dict[str, _Statement] = {}
    for statement in collector.statements:
        if not statement.sqlite and _changes_structure(statement.sql):
            ddl.setdefault(statement.sql.upper(), statement)
    for statement in ddl.values():
        kind, tables = _target(statement.sql)
        ai = sorted(tables & AI_PATH_TABLES)
        if not ai:
            continue
        touched.update(ai)
        where = f"line {statement.line} ({', '.join(ai)})"
        if kind == "truncate":
            problems.append(f"{where}: TRUNCATE is not allowed on AI request path tables")
        if not statement.via_op_execute:
            problems.append(f"{where}: {_OP_EXECUTE_ONLY}")
        if kind in {"alter", "other"} and not _online(statement.sql):
            problems.append(
                f"{where}: needs ALGORITHM=INSTANT, or ALGORITHM=INPLACE, LOCK=NONE ({_DESIGN})"
            )
        if kind == "alter" and _ADDS_FOREIGN_KEY_OR_CHECK.search(statement.sql):
            problems.append(
                f"{where}: adding a FOREIGN KEY or CHECK has no online form here (FOREIGN"
                " KEY needs foreign_key_checks off, CHECK has none); raise the design"
                " version first"
            )
    mysql_calls = [c for c in collector.op_calls if not c.sqlite]
    for call in mysql_calls:
        if call.tables is None:
            problems.append(
                f"line {call.line}: cannot tell which table op.{call.method} changes; pass the"
                " table name as a literal"
            )
            continue
        ai = sorted(set(call.tables) & AI_PATH_TABLES)
        if ai:
            touched.update(ai)
            problems.append(
                f"line {call.line} ({', '.join(ai)}): op.{call.method}: {_OP_EXECUTE_ONLY}"
            )
    count = len(ddl) + sum(1 for c in mysql_calls if c.method != "batch_alter_table")
    if touched and count != 1:
        problems.append(
            f"a migration that changes {', '.join(sorted(touched))} may hold only one DDL"
            f" statement (MySQL DDL cannot roll back); this one has {count} ({_DESIGN})"
        )
    return problems


def migration_violations(source: str) -> list[str]:
    """Every rule of design #916 v11 §2.6 a migration breaks; empty when it follows them all."""
    tree = ast.parse(source)
    collector = _Collector(tree)
    downgrade = _downgrade(tree)
    for node in tree.body:
        if node is not downgrade:
            collector.walk(node, {}, False)
    return [
        *collector.problems,
        *_safe_after_problems(source, tree, collector),
        *_foreign_key_check_problems(tree, collector),
        *_ai_table_problems(collector),
    ]


# ---------------------------------------------------------------------------
# 对真实迁移目录
# ---------------------------------------------------------------------------


def test_the_frozen_list_ends_at_0043() -> None:
    """新迁移加进清单就逃过了检查；清单里最大的序号一变就红。"""
    assert max(_sequence(name) or 0 for name in FROZEN_MIGRATIONS) == LAST_FROZEN_SEQUENCE


def test_the_frozen_list_is_exactly_the_migrations_up_to_0043() -> None:
    on_disk = {path.name for path in VERSIONS.glob("*.py")}
    assert FROZEN_MIGRATIONS <= on_disk
    up_to_last = {
        name
        for name in on_disk
        if (sequence := _sequence(name)) is not None and sequence <= LAST_FROZEN_SEQUENCE
    }
    assert up_to_last == FROZEN_MIGRATIONS


def test_new_migrations_follow_the_rules() -> None:
    found = {
        path.name: problems
        for path in sorted(VERSIONS.glob("*.py"))
        if path.name not in FROZEN_MIGRATIONS
        and (problems := migration_violations(path.read_text(encoding="utf-8")))
    }
    assert found == {}


def test_the_ai_path_tables_exist() -> None:
    from app.ai_api import models as _ai_client_keys  # noqa: F401
    from app.ai_api import outbox as _ai_outbox  # noqa: F401
    from app.models import ai_catalog as _ai_catalog  # noqa: F401
    from app.models import subscriptions as _subscriptions  # noqa: F401
    from app.models import tenancy as _tenancy  # noqa: F401
    from app.models.base import Base

    assert AI_PATH_TABLES <= set(Base.metadata.tables)


# ---------------------------------------------------------------------------
# 样例：SAFE_AFTER
# ---------------------------------------------------------------------------

_HEAD = """\
import sqlalchemy as sa

from alembic import op

revision = "0044_sample"
down_revision = "0043_fx_auto_publish"
"""
_SHA = "0123456789abcdef0123456789abcdef01234567"
_DECLARED = f'SAFE_AFTER = "{_SHA}"\n'
_EMPTY_DOWNGRADE = "\n\ndef downgrade():\n    pass\n"


def _declared(body: str) -> str:
    return _DECLARED + textwrap.dedent(body)


def _violations(body: str) -> list[str]:
    return migration_violations(_HEAD + textwrap.dedent(body) + _EMPTY_DOWNGRADE)


def _assert_flagged(body: str, expected: str) -> None:
    found = _violations(body)
    assert any(expected in problem for problem in found), found


REMOVALS_WITHOUT_DECLARATION = {
    "op_drop_column": """
        def upgrade():
            op.drop_column("wallets", "legacy")
    """,
    "op_drop_table": """
        def upgrade():
            op.drop_table("legacy_things")
    """,
    "op_rename_table": """
        def upgrade():
            op.rename_table("legacy_things", "things")
    """,
    "op_rename_column": """
        def upgrade():
            op.alter_column("wallets", "old_name", new_column_name="new_name")
    """,
    "batch_drop_column": """
        def upgrade():
            with op.batch_alter_table("wallets") as batch:
                batch.drop_column("legacy")
    """,
    "sql_drop_column": """
        def upgrade():
            op.execute("ALTER TABLE wallets DROP COLUMN legacy")
    """,
    "sql_drop_column_lower_case_across_lines": '''
        def upgrade():
            op.execute("""
                alter table wallets
                    drop
                    column legacy
            """)
    ''',
    "sql_drop_without_column_keyword": """
        def upgrade():
            op.execute("ALTER TABLE wallets DROP legacy")
    """,
    "sql_drop_table": """
        def upgrade():
            op.execute("DROP TABLE IF EXISTS legacy_things")
    """,
    "sql_rename_column": """
        def upgrade():
            op.execute("ALTER TABLE wallets RENAME COLUMN old_name TO new_name")
    """,
    "sql_rename_table": """
        def upgrade():
            op.execute("RENAME TABLE legacy_things TO things")
    """,
    "sql_rename_to": """
        def upgrade():
            op.execute("ALTER TABLE legacy_things RENAME TO things")
    """,
    "sql_change": """
        def upgrade():
            op.execute("ALTER TABLE wallets CHANGE old_name new_name INT NOT NULL")
    """,
    "sql_change_column": """
        def upgrade():
            op.execute("Alter Table wallets Change Column old_name new_name INT NOT NULL")
    """,
    "helper_function": """
        def _drop_legacy():
            op.execute("ALTER TABLE wallets DROP COLUMN legacy")


        def upgrade():
            _drop_legacy()
    """,
    "module_constant": """
        _DROP = "ALTER TABLE wallets DROP COLUMN legacy"


        def upgrade():
            op.execute(_DROP)
    """,
    "f_string_of_constants": """
        _TABLE = "wallets"
        _COLUMN = "legacy"


        def upgrade():
            op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN {_COLUMN}")
    """,
    "concatenated_fragment": """
        _DROP_PART = "DROP COLUMN legacy"


        def upgrade():
            op.execute("ALTER TABLE wallets " + _DROP_PART)
    """,
    "bind_execute_text": """
        def upgrade():
            op.get_bind().execute(sa.text("DROP TABLE legacy_things"))
    """,
    "exec_driver_sql": """
        def upgrade():
            bind = op.get_bind()
            bind.exec_driver_sql("DROP TABLE legacy_things")
    """,
    "text_in_a_local": """
        def upgrade():
            statement = sa.text("DROP TABLE legacy_things")
            op.get_bind().execute(statement)
    """,
    "constant_reached_through_a_parameter": """
        _DROP = "ALTER TABLE wallets DROP COLUMN legacy"


        def _run(sql):
            op.execute(sql)


        def upgrade():
            _run(_DROP)
    """,
    "sqlite_branch_written_another_way": """
        def upgrade():
            if op.get_bind().dialect.name == "sqlite":
                op.drop_column("wallets", "legacy")
    """,
    "inside_the_mysql_branch": """
        def upgrade():
            if op.get_bind().dialect.name == "mysql":
                op.execute("ALTER TABLE wallets DROP COLUMN legacy, ALGORITHM=INSTANT")
    """,
}


@pytest.mark.parametrize(
    "body", list(REMOVALS_WITHOUT_DECLARATION.values()), ids=list(REMOVALS_WITHOUT_DECLARATION)
)
def test_a_removal_without_safe_after_fails(body: str) -> None:
    _assert_flagged(body, "SAFE_AFTER missing")


@pytest.mark.parametrize(
    "body", list(REMOVALS_WITHOUT_DECLARATION.values()), ids=list(REMOVALS_WITHOUT_DECLARATION)
)
def test_the_same_removal_with_safe_after_passes_that_rule(body: str) -> None:
    found = _violations(_declared(body))
    assert not any("SAFE_AFTER" in problem for problem in found), found


NOT_LITERAL = {
    "function_result": """
        def _ddl():
            return "ALTER TABLE wallets ADD COLUMN note TEXT"


        def upgrade():
            op.execute(_ddl())
    """,
    "sqlalchemy_expression": """
        def upgrade():
            things = sa.table("things", sa.column("id"))
            op.execute(things.delete())
    """,
    "parameter": """
        def _run(sql):
            op.execute(sql)


        def upgrade():
            _run("ALTER TABLE wallets ADD COLUMN note TEXT")
    """,
    "format_call": """
        def upgrade():
            op.execute("ALTER TABLE {} DROP COLUMN legacy".format("wallets"))
    """,
    "reassigned_local": """
        def upgrade():
            sql = "ALTER TABLE wallets ADD COLUMN a INT"
            sql = sql + ", DROP COLUMN legacy"
            op.execute(sql)
    """,
}


@pytest.mark.parametrize("body", list(NOT_LITERAL.values()), ids=list(NOT_LITERAL))
def test_sql_the_test_cannot_read_fails(body: str) -> None:
    _assert_flagged(body, "not a literal")


_DROP_LEGACY = """
def upgrade():
    op.drop_column("wallets", "legacy")
"""
_ADD_NOTE = """
def upgrade():
    op.add_column("wallets", sa.Column("note", sa.Text()))
"""

MALFORMED_DECLARATIONS = {
    "single_quotes": f"SAFE_AFTER = '{_SHA}'\n",
    "short_sha": f'SAFE_AFTER = "{_SHA[:-1]}"\n',
    "upper_case_hex": f'SAFE_AFTER = "{_SHA.upper()}"\n',
    "trailing_comment": f'SAFE_AFTER = "{_SHA}"  # merged as #900\n',
    "no_spaces": f'SAFE_AFTER="{_SHA}"\n',
    "two_spaces": f'SAFE_AFTER  = "{_SHA}"\n',
    "annotated": f'SAFE_AFTER: str = "{_SHA}"\n',
    "mentioned_again": f"{_DECLARED}# SAFE_AFTER is the commit that stopped using legacy\n",
    "assigned_twice": f"{_DECLARED}SAFE_AFTER = SAFE_AFTER\n",
    "indented": f'if True:\n    SAFE_AFTER = "{_SHA}"\n',
    "inside_a_string": f'"""\nSAFE_AFTER = "{_SHA}"\n"""\n',
    "short_branch_name": 'SAFE_AFTER = "main"\n',
}


@pytest.mark.parametrize(
    "declaration", list(MALFORMED_DECLARATIONS.values()), ids=list(MALFORMED_DECLARATIONS)
)
def test_a_malformed_safe_after_fails(declaration: str) -> None:
    _assert_flagged(declaration + _DROP_LEGACY, "SAFE_AFTER must be")


@pytest.mark.parametrize(
    "declaration", list(MALFORMED_DECLARATIONS.values()), ids=list(MALFORMED_DECLARATIONS)
)
def test_a_malformed_safe_after_fails_even_without_a_removal(declaration: str) -> None:
    _assert_flagged(declaration + _ADD_NOTE, "SAFE_AFTER must be")


NO_DECLARATION_NEEDED = {
    "add_column": """
        def upgrade():
            op.add_column("wallets", sa.Column("note", sa.Text()))
    """,
    "rename_index_and_key": """
        def upgrade():
            op.execute("ALTER TABLE wallets RENAME INDEX ix_a TO ix_b")
            op.execute("ALTER TABLE wallets RENAME KEY ix_c TO ix_d")
    """,
    "drop_index_constraint_check_foreign_key_default": """
        def upgrade():
            op.drop_index("ix_wallets_a", table_name="wallets")
            op.drop_constraint("uq_wallets_b", "wallets", type_="unique")
            op.execute("ALTER TABLE wallets DROP INDEX ix_c")
            op.execute("ALTER TABLE wallets DROP CHECK ck_d")
            op.execute("ALTER TABLE wallets DROP FOREIGN KEY fk_e")
            op.execute("ALTER TABLE wallets DROP PRIMARY KEY")
            op.execute("ALTER TABLE wallets ALTER COLUMN f DROP DEFAULT")
            op.execute("DROP TRIGGER IF EXISTS trg_wallets")
    """,
    "data_only_statements": """
        def upgrade():
            op.execute("UPDATE wallets SET note = 'drop table, rename, change'")
            op.get_bind().execute(sa.text("SELECT 1 FROM wallets WHERE note = 'drop column'"))
    """,
    "only_in_downgrade": """
        _DROP_THINGS = "DROP TABLE things"


        def upgrade():
            op.create_table("things", sa.Column("id", sa.Integer(), primary_key=True))


        def downgrade():
            op.execute(_DROP_THINGS)
            op.drop_column("wallets", "note")
    """,
    "only_in_the_sqlite_branch": """
        def upgrade():
            if op.get_bind().dialect.name == "mysql":
                op.execute("ALTER TABLE wallets MODIFY note TEXT NULL")
            else:
                with op.batch_alter_table("wallets") as batch:
                    batch.alter_column("note", new_column_name="note_text")
                    batch.drop_column("legacy")
                op.execute("ALTER TABLE _wallets_tmp RENAME TO wallets")
    """,
    "declared_without_a_removal": _declared(
        """
        def upgrade():
            op.add_column("wallets", sa.Column("note", sa.Text()))
        """
    ),
}


@pytest.mark.parametrize(
    "body", list(NO_DECLARATION_NEEDED.values()), ids=list(NO_DECLARATION_NEEDED)
)
def test_no_safe_after_needed(body: str) -> None:
    source = _HEAD + textwrap.dedent(body)
    if "def downgrade" not in source:
        source += _EMPTY_DOWNGRADE
    assert migration_violations(source) == []


# ---------------------------------------------------------------------------
# 样例：AI 请求路径用到的表
# ---------------------------------------------------------------------------

AI_TABLE_VIOLATIONS = {
    "op_add_column": (
        """
        def upgrade():
            op.add_column("tenants", sa.Column("note", sa.Text()))
        """,
        "only through op.execute",
    ),
    "op_create_index": (
        """
        def upgrade():
            op.create_index("ix_ai_models_note", "ai_models", ["note"])
        """,
        "only through op.execute",
    ),
    "op_foreign_key_from_the_table": (
        """
        def upgrade():
            op.create_foreign_key("fk_x", "ai_models", "things", ["thing_id"], ["id"])
        """,
        "only through op.execute",
    ),
    "op_rename_table": (
        _declared(
            """
            def upgrade():
                op.rename_table("ai_model_aliases", "ai_model_aliases_old")
            """
        ),
        "only through op.execute",
    ),
    "batch_outside_a_branch": (
        """
        def upgrade():
            with op.batch_alter_table("projects") as batch:
                batch.add_column(sa.Column("note", sa.Text()))
        """,
        "only through op.execute",
    ),
    "op_method_in_the_mysql_branch": (
        """
        def upgrade():
            if op.get_bind().dialect.name == "mysql":
                op.add_column("tenants", sa.Column("note", sa.Text()))
        """,
        "only through op.execute",
    ),
    "branch_written_another_way": (
        """
        def upgrade():
            bind = op.get_bind()
            if bind.dialect.name == "mysql":
                op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            else:
                op.add_column("tenants", sa.Column("note", sa.Text()))
        """,
        "only through op.execute",
    ),
    "table_name_not_literal": (
        """
        def _table():
            return "tenants"


        def upgrade():
            op.add_column(_table(), sa.Column("note", sa.Text()))
        """,
        "cannot tell which table",
    ),
    "no_algorithm": (
        """
        def upgrade():
            op.execute("ALTER TABLE ai_client_keys ADD COLUMN note TEXT")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "inplace_without_lock_none": (
        """
        def upgrade():
            op.execute("ALTER TABLE ai_providers ADD INDEX ix_code (code), ALGORITHM=INPLACE")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "inplace_with_shared_lock": (
        """
        def upgrade():
            op.execute(
                "ALTER TABLE ai_providers ADD INDEX ix_code (code),"
                " ALGORITHM=INPLACE, LOCK=SHARED"
            )
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "copy": (
        """
        def upgrade():
            op.execute("ALTER TABLE ai_models MODIFY note TEXT NULL, ALGORITHM=COPY")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "lower_case_and_backticks": (
        """
        def upgrade():
            op.execute("alter table `ai_model_aliases` add column note text")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "create_index_without_algorithm": (
        """
        def upgrade():
            op.execute("CREATE INDEX ix_outbox_created ON ai_usage_outbox (created_at)")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "statement_of_unknown_shape": (
        """
        def upgrade():
            op.execute("OPTIMIZE TABLE tenants")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "not_op_execute": (
        """
        def upgrade():
            op.get_bind().execute(
                sa.text("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            )
        """,
        "only through op.execute",
    ),
    "exec_driver_sql": (
        """
        def upgrade():
            op.get_bind().exec_driver_sql(
                "ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT"
            )
        """,
        "only through op.execute",
    ),
    "a_second_ddl_by_op": (
        """
        def upgrade():
            op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            op.create_table("things", sa.Column("id", sa.Integer(), primary_key=True))
        """,
        "only one DDL",
    ),
    "two_statements_in_one_string": (
        """
        def upgrade():
            op.execute(
                "ALTER TABLE tenants ADD COLUMN a INT, ALGORITHM=INSTANT;"
                " ALTER TABLE tenants ADD COLUMN b INT, ALGORITHM=INSTANT"
            )
        """,
        "only one DDL",
    ),
    "drop_table_plus_another": (
        _declared(
            """
            def upgrade():
                op.execute("DROP TABLE ai_usage_outbox")
                op.execute("DROP TABLE legacy_things")
            """
        ),
        "only one DDL",
    ),
    "trigger_plus_alter": (
        """
        def upgrade():
            op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            op.execute("DROP TRIGGER IF EXISTS trg_tenants_no_delete")
        """,
        "only one DDL",
    ),
    "truncate_table": (
        """
        def upgrade():
            op.execute("TRUNCATE TABLE ai_usage_outbox")
        """,
        "TRUNCATE is not allowed",
    ),
    "truncate": (
        """
        def upgrade():
            op.execute("truncate projects")
        """,
        "TRUNCATE is not allowed",
    ),
    "foreign_key_checks_off": (
        """
        def upgrade():
            op.execute("SET SESSION FOREIGN_KEY_CHECKS = 0")
            op.execute(
                "ALTER TABLE projects ADD CONSTRAINT fk_x FOREIGN KEY (thing_id)"
                " REFERENCES things (id), ALGORITHM=INPLACE, LOCK=NONE"
            )
        """,
        "foreign_key_checks",
    ),
    "foreign_key_checks_in_a_constant": (
        """
        _OFF = "SET foreign_key_checks = 0"


        def upgrade():
            pass
        """,
        "foreign_key_checks",
    ),
    "project_subscriptions_without_an_algorithm": (
        """
        def upgrade():
            op.execute("ALTER TABLE project_subscriptions ADD COLUMN note TEXT")
        """,
        "needs ALGORITHM=INSTANT",
    ),
    "add_foreign_key": (
        """
        def upgrade():
            op.execute(
                "ALTER TABLE projects ADD CONSTRAINT fk_x FOREIGN KEY (thing_id)"
                " REFERENCES things (id), ALGORITHM=INPLACE, LOCK=NONE"
            )
        """,
        "FOREIGN KEY or CHECK",
    ),
    "add_check": (
        """
        def upgrade():
            op.execute(
                "ALTER TABLE tenants ADD CONSTRAINT ck_x CHECK (note <> ''),"
                " ALGORITHM=INPLACE, LOCK=NONE"
            )
        """,
        "FOREIGN KEY or CHECK",
    ),
}


@pytest.mark.parametrize(
    ("body", "expected"), list(AI_TABLE_VIOLATIONS.values()), ids=list(AI_TABLE_VIOLATIONS)
)
def test_changing_an_ai_path_table_the_wrong_way_fails(body: str, expected: str) -> None:
    _assert_flagged(body, expected)


AI_TABLE_ONLINE = {
    "instant": """
        def upgrade():
            op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
    """,
    "inplace_lock_none": """
        def upgrade():
            op.execute(
                "ALTER TABLE ai_models ADD INDEX ix_ai_models_note (note),"
                " ALGORITHM=INPLACE, LOCK=NONE"
            )
    """,
    "create_index_inplace": """
        def upgrade():
            op.execute(
                "CREATE INDEX ix_outbox_created ON ai_usage_outbox (created_at)"
                " ALGORITHM=INPLACE LOCK=NONE"
            )
    """,
    "new_table_pointing_at_them": """
        def upgrade():
            op.create_table(
                "project_notes",
                sa.Column("id", sa.Integer(), primary_key=True),
                sa.Column("project_id", sa.CHAR(36), sa.ForeignKey("projects.id")),
            )
            op.create_index("ix_project_notes_project", "project_notes", ["project_id"])
            op.create_foreign_key("fk_x", "project_notes", "tenants", ["tenant_id"], ["id"])
            op.execute(
                "CREATE TABLE model_notes (id INT PRIMARY KEY, model_id CHAR(36),"
                " FOREIGN KEY (model_id) REFERENCES ai_models (id))"
            )
            op.execute(
                "ALTER TABLE model_notes ADD CONSTRAINT fk_y FOREIGN KEY (model_id)"
                " REFERENCES ai_models (id)"
            )
    """,
    "data_statements_do_not_count": """
        def upgrade():
            op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            op.execute("UPDATE tenants SET note = '' WHERE note IS NULL")
            op.get_bind().execute(sa.text("SELECT COUNT(*) FROM projects"))
            op.execute("DELETE FROM ai_usage_outbox WHERE 1 = 0")
    """,
    "drop_table": _declared(
        """
        def upgrade():
            op.execute("DROP TABLE ai_usage_outbox")
        """
    ),
    "rename_table": _declared(
        """
        def upgrade():
            op.execute("RENAME TABLE ai_model_aliases TO ai_model_aliases_old")
        """
    ),
    "create_trigger": """
        def upgrade():
            op.execute(
                "CREATE TRIGGER trg_keys_no_delete BEFORE DELETE ON ai_client_keys FOR EACH ROW"
                " SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'append only'"
            )
    """,
    "drop_trigger": """
        def upgrade():
            op.execute("DROP TRIGGER IF EXISTS trg_keys_no_delete")
    """,
    "dialect_branches": """
        def upgrade():
            if op.get_bind().dialect.name == "mysql":
                op.execute("ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT")
            else:
                op.add_column("tenants", sa.Column("note", sa.Text()))
                op.create_index("ix_tenants_note", "tenants", ["note"])
    """,
    "same_statement_on_two_paths": """
        _ADD_NOTE = "ALTER TABLE tenants ADD COLUMN note TEXT, ALGORITHM=INSTANT"


        def upgrade():
            if op.get_context().as_sql:
                op.execute(_ADD_NOTE)
                return
            if "note" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("tenants")}:
                return
            op.execute(_ADD_NOTE)
    """,
    "only_in_downgrade": """
        def upgrade():
            pass


        def downgrade():
            op.drop_column("tenants", "note")
            op.drop_index("ix_tenants_note", table_name="tenants")
    """,
    "other_tables_may_have_several_ddl": """
        def upgrade():
            op.add_column("wallets", sa.Column("note", sa.Text()))
            op.create_index("ix_wallets_note", "wallets", ["note"])
            op.execute("ALTER TABLE wallets ADD COLUMN memo TEXT")
    """,
}


@pytest.mark.parametrize("body", list(AI_TABLE_ONLINE.values()), ids=list(AI_TABLE_ONLINE))
def test_changing_an_ai_path_table_online_passes(body: str) -> None:
    source = _HEAD + textwrap.dedent(body)
    if "def downgrade" not in source:
        source += _EMPTY_DOWNGRADE
    assert migration_violations(source) == []


# ---------------------------------------------------------------------------
# env.py：等锁上限（集成）
# ---------------------------------------------------------------------------

_SCRATCH_HEAD = """\
import sqlalchemy as sa

from alembic import op

revision = "0001_scratch"
down_revision = None
branch_labels = None
depends_on = None
"""

_RECORD_LOCK_WAIT = (
    _SCRATCH_HEAD
    + """

def upgrade():
    op.execute("CREATE TABLE probe (lock_wait_timeout INT NOT NULL)")
    op.execute("INSERT INTO probe SELECT @@SESSION.lock_wait_timeout")


def downgrade():
    op.execute("DROP TABLE probe")
"""
)

_ALTER_HELD_TABLE = (
    _SCRATCH_HEAD
    + """

def upgrade():
    op.execute("ALTER TABLE held ADD COLUMN extra INT, ALGORITHM=INSTANT")


def downgrade():
    op.execute("ALTER TABLE held DROP COLUMN extra")
"""
)

_SQLITE_SCRATCH = (
    _SCRATCH_HEAD
    + """

def upgrade():
    op.create_table("probe", sa.Column("id", sa.Integer(), primary_key=True))
    op.execute("INSERT INTO probe (id) VALUES (1)")


def downgrade():
    op.drop_table("probe")
"""
)


def _scratch_alembic(directory: pathlib.Path, migration: str) -> Config:
    """A copy of the real env.py and one sample migration; alembic/versions is not touched."""
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ENV_PY, directory / "env.py")
    versions = directory / "versions"
    versions.mkdir()
    (versions / "0001_scratch.py").write_text(migration, encoding="utf-8")
    config = Config()
    config.set_main_option("script_location", str(directory))
    return config


@pytest.fixture
def point_alembic_at(monkeypatch) -> Iterator[Callable[[str], None]]:
    # env.py 从 app.core.config 读连接串，而 get_settings() 带 lru_cache。
    from app.core.config import get_settings

    def point(url: str) -> None:
        monkeypatch.setenv("BILLING_DATABASE_URL", url)
        get_settings.cache_clear()

    yield point
    get_settings.cache_clear()


@pytest.fixture
def scratch_mysql() -> Iterator[str]:
    """A database of its own, so the worker database's alembic_version is never touched."""
    base = make_url(TEST_DATABASE_URL)
    name = f"{base.database}_rules_{uuid.uuid4().hex[:8]}"
    admin = sa.create_engine(base.set(database=""), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE `{name}`")
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
        admin.dispose()


@needs_mysql
def test_the_migration_connection_waits_three_seconds_and_still_commits(
    tmp_path: pathlib.Path, scratch_mysql: str, point_alembic_at
) -> None:
    """迁移里读到的会话值是 3；重新连接后，迁移写的行与版本号都在。

    说明 alembic 照常提交了：没提交的话，INSERT 与版本号都随连接关闭被回滚。
    """
    point_alembic_at(scratch_mysql)
    command.upgrade(_scratch_alembic(tmp_path / "scripts", _RECORD_LOCK_WAIT), "head")

    engine = sa.create_engine(scratch_mysql, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            recorded = connection.execute(sa.text("SELECT lock_wait_timeout FROM probe"))
            assert recorded.scalars().all() == [3]
            version = connection.execute(sa.text("SELECT version_num FROM alembic_version"))
            assert version.scalar_one() == "0001_scratch"
    finally:
        engine.dispose()


@needs_mysql
def test_a_migration_behind_a_metadata_lock_gives_up_and_does_not_block_queries(
    tmp_path: pathlib.Path, scratch_mysql: str, point_alembic_at
) -> None:
    """设计 §7「迁移锁」：另一个事务占着元数据锁时，改这张表约 3 秒后失败。

    失败之后别的连接立即能查这张表：ALTER 已经放弃，后来的查询不再排在它后面。
    """
    point_alembic_at(scratch_mysql)
    engine = sa.create_engine(scratch_mysql, poolclass=NullPool)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE held (id INT PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO held VALUES (1)")
    config = _scratch_alembic(tmp_path / "scripts", _ALTER_HELD_TABLE)

    holder = engine.connect()
    try:
        # 事务不结束，就一直占着 held 的共享元数据锁。
        holder.execute(sa.text("SELECT id FROM held")).all()

        started = time.monotonic()
        with pytest.raises(DBAPIError) as raised:
            command.upgrade(config, "head")
        waited = time.monotonic() - started
        assert raised.value.orig.args[0] == 1205  # ER_LOCK_WAIT_TIMEOUT
        assert 2.5 <= waited < 8

        with engine.connect() as probe:
            probe.exec_driver_sql("SET SESSION lock_wait_timeout = 5")
            started = time.monotonic()
            assert probe.execute(sa.text("SELECT COUNT(*) FROM held")).scalar_one() == 1
            assert time.monotonic() - started < 1
            columns = probe.execute(
                sa.text(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS"
                    " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'held'"
                )
            )
            assert columns.scalars().all() == ["id"]
    finally:
        holder.rollback()
        holder.close()
        engine.dispose()


def test_sqlite_migrations_are_left_alone(tmp_path: pathlib.Path, point_alembic_at) -> None:
    """SQLite 不认 `SET SESSION`：设到了这里会直接报错。

    重新连接后能读到迁移写的行与版本号。
    """
    url = f"sqlite:///{(tmp_path / 'scratch.sqlite').as_posix()}"
    point_alembic_at(url)
    command.upgrade(_scratch_alembic(tmp_path / "scripts", _SQLITE_SCRATCH), "head")

    engine = sa.create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT id FROM probe")).scalars().all() == [1]
            version = connection.execute(sa.text("SELECT version_num FROM alembic_version"))
            assert version.scalar_one() == "0001_scratch"
    finally:
        engine.dispose()
