"""Create and check the runtime database account (design gate #881 v3 §2, AIH-TASK-271).

运行账号（api、worker、beat 用的那个）只有业务库上的
SELECT / INSERT / UPDATE / DELETE：账本、审计等表的不可变靠触发器，而 TRUNCATE、DROP、
ALTER、DROP TRIGGER 是 DDL，不经过触发器；运行账号没有这些权限，常驻进程失守时也清不掉、
删不掉账本（INV-4、INV-5、INV-12）。

输入只有两样：运行账号的连接串（`settings.database_url`，解析出用户名、口令、主机、
端口、库名）与 root 口令。校验不过就返回 `Status.INVALID`，不建任何连接。
之后以 root 连同一主机，一个连接、自动提交：

1. `SET SESSION sql_log_bin = 0`：账号语句不进 binlog，账号由每次部署重建
   （设计 §8「恢复」）；
2. `CREATE USER IF NOT EXISTS`：口令走驱动参数绑定；账号已存在时**不改口令**（设计 §4）；
3. `GRANT` 只授 `RUNTIME_PRIVILEGES`，可重复执行；
4. `SHOW GRANTS` 解析成「作用域 → 权限集合」，必须**恰好**等于期望：多出的权限、作用域、
   `WITH GRANT OPTION` 与缺少的项都算不等；
5. 用运行账号的连接串新开一个连接执行 `SELECT 1`：口令与已有账号不一致时在这里失败。

⚠️ 不执行 `ALTER USER`、`REVOKE`、`DROP USER`：多出的授权由人按 runbook 收回，口令不一致按
「换名轮换」处理（设计 §6）。

⚠️ 报告里只有用户名、库名、作用域与权限名，不含口令、连接串，也不含 `SHOW GRANTS` 的原文
（设计 §6「日志」）。engine 一律用 `create_database_engine` 建：它开了 `hide_parameters`，
CREATE USER 出错时异常文本不带绑定的口令。
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import Engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from app.core.config import Settings
from app.core.database import create_database_engine

# 权限清单只写在这一处：第 3 步的 GRANT、第 4 步的期望与测试都从它取（设计 §2）。
RUNTIME_PRIVILEGES: Final = ("SELECT", "INSERT", "UPDATE", "DELETE")

DRIVER: Final = "mysql+pymysql"
# 用户名与库名直接拼进 SQL 标识符，口令拼进连接串：只允许这些字符，不靠转义
# （设计 §2「校验」）。
_NAME: Final = re.compile(r"[A-Za-z0-9_]{1,32}")
_PASSWORD: Final = re.compile(r"[A-Za-z0-9]{24,}")
_ROOT: Final = "root"
# 账号的主机部分固定为 `%`（设计 §2 第 2–4 步）。
ACCOUNT_HOST: Final = "%"

GLOBAL_SCOPE: Final = "*.*"
# `SHOW GRANTS` 里认不出的行（角色授权、partial revokes 的 REVOKE 行等）一律记在
# 这个作用域下：期望里没有它，所以必然判为「多出」。
UNRECOGNISED_SCOPE: Final = "(unrecognised grant)"
GRANT_OPTION: Final = "GRANT OPTION"

_GRANT_LINE: Final = re.compile(
    r"GRANT (?P<privileges>.+?) ON (?P<scope>.+?) TO \S+(?P<option> WITH GRANT OPTION)?"
)
# 逗号分隔，但列级权限 `SELECT (`a`, `b`)` 括号里的逗号不算。
_PRIVILEGE_SEPARATOR: Final = re.compile(r",\s*(?![^()]*\))")

EngineFactory = Callable[[Settings], Engine]
Grants = Mapping[str, frozenset[str]]


class Status(enum.Enum):
    OK = "ok"
    # 输入校验不过；没有连库。
    INVALID = "invalid"
    # 以 root 执行第 1–4 步时出错（root 登录失败、MySQL 不可达等）。
    UNREACHABLE = "unreachable"
    # 第 4 步：授权不恰好等于期望。
    GRANTS_MISMATCH = "grants_mismatch"
    # 第 5 步：运行账号登录失败。
    LOGIN_FAILED = "login_failed"


@dataclass(frozen=True)
class Report:
    """The outcome. `problems` are the lines for stderr: no password, URL or raw SHOW GRANTS."""

    status: Status
    user: str | None = None
    database: str | None = None
    problems: tuple[str, ...] = ()
    extra: Grants = field(default_factory=dict)
    missing: Grants = field(default_factory=dict)


@dataclass(frozen=True)
class _Account:
    user: str
    database: str
    url: URL

    @property
    def quoted(self) -> str:
        # 用户名已按 `_NAME` 校验过，可以直接放进引号里。
        return f"'{self.user}'@'{ACCOUNT_HOST}'"


class _Invalid(Exception):
    """Validation failed; the message names the field, never its value."""


def _account(database_url: str, root_password: str) -> _Account:
    try:
        url = make_url(database_url)
    except ArgumentError:
        raise _Invalid("BILLING_DATABASE_URL is not a database URL") from None
    if url.drivername != DRIVER:
        raise _Invalid(f"BILLING_DATABASE_URL must use {DRIVER}")
    user, database = url.username or "", url.database or ""
    if _NAME.fullmatch(user) is None:
        raise _Invalid("the runtime account name must match [A-Za-z0-9_]{1,32}")
    if user.lower() == _ROOT:
        raise _Invalid("the runtime account must not be the MySQL superuser")
    if _NAME.fullmatch(database) is None:
        raise _Invalid("the database name must match [A-Za-z0-9_]{1,32}")
    if _PASSWORD.fullmatch(url.password or "") is None:
        raise _Invalid("the runtime account password must match [A-Za-z0-9]{24,}")
    if not root_password:
        raise _Invalid("BILLING_MYSQL_ROOT_PASSWORD is not set")
    return _Account(user=user, database=database, url=url)


def expected_grants(database: str) -> dict[str, frozenset[str]]:
    """`{*.*: {USAGE}, <db>.*: RUNTIME_PRIVILEGES}`: what step 4 requires, exactly."""
    return {
        GLOBAL_SCOPE: frozenset({"USAGE"}),
        f"{database}.*": frozenset(RUNTIME_PRIVILEGES),
    }


def parse_grants(lines: Iterable[str]) -> dict[str, frozenset[str]]:
    """`SHOW GRANTS` rows → scope (backticks removed, e.g. `billing.*`) → privilege names.

    不比较原文顺序；`WITH GRANT OPTION` 记成该作用域上的 `GRANT OPTION`；认不出的行记在
    `UNRECOGNISED_SCOPE` 下。
    """
    parsed: dict[str, set[str]] = {}
    for line in lines:
        matched = _GRANT_LINE.fullmatch(line.strip())
        if matched is None:
            parsed.setdefault(UNRECOGNISED_SCOPE, set()).add("UNRECOGNISED")
            continue
        scope = matched["scope"].replace("`", "")
        privileges = parsed.setdefault(scope, set())
        privileges.update(
            name.strip().upper() for name in _PRIVILEGE_SEPARATOR.split(matched["privileges"])
        )
        if matched["option"]:
            privileges.add(GRANT_OPTION)
    return {scope: frozenset(names) for scope, names in parsed.items()}


def grant_difference(actual: Grants, expected: Grants) -> tuple[Grants, Grants]:
    """(extra, missing): per scope, what `actual` has beyond `expected` and what it lacks."""
    extra = {
        scope: frozenset(names - expected.get(scope, frozenset()))
        for scope, names in actual.items()
        if names - expected.get(scope, frozenset())
    }
    missing = {
        scope: frozenset(names - actual.get(scope, frozenset()))
        for scope, names in expected.items()
        if names - actual.get(scope, frozenset())
    }
    return extra, missing


def _mysql_error(error: SQLAlchemyError) -> str:
    """The MySQL error number when there is one; never the message (it may name hosts)."""
    args = getattr(getattr(error, "orig", None), "args", ())
    if args and isinstance(args[0], int):
        return f"MySQL error {args[0]}"
    return type(error).__name__


def _difference_lines(extra: Grants, missing: Grants) -> tuple[str, ...]:
    lines = [
        f"extra on {scope}: {', '.join(sorted(names))}" for scope, names in sorted(extra.items())
    ]
    lines += [
        f"missing on {scope}: {', '.join(sorted(names))}"
        for scope, names in sorted(missing.items())
    ]
    return tuple(lines)


def _create_and_read_grants(engine: Engine, account: _Account, password: str) -> list[str]:
    """Steps 1–4 on one autocommit connection; the `SHOW GRANTS` rows."""
    with engine.connect() as opened:
        connection = opened.execution_options(isolation_level="AUTOCOMMIT")
        connection.execute(text("SET SESSION sql_log_bin = 0"))
        connection.execute(
            text(f"CREATE USER IF NOT EXISTS {account.quoted} IDENTIFIED BY :password"),
            {"password": password},
        )
        connection.execute(
            text(
                f"GRANT {', '.join(RUNTIME_PRIVILEGES)} ON `{account.database}`.* "
                f"TO {account.quoted}"
            )
        )
        rows = connection.execute(text(f"SHOW GRANTS FOR {account.quoted}")).scalars()
        return [str(row) for row in rows]


def _log_in(engine: Engine) -> None:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))


def ensure_runtime_account(
    settings: Settings,
    root_password: str,
    *,
    engine_factory: EngineFactory | None = None,
) -> Report:
    """Create the runtime account of `settings.database_url` if missing, grant, check, log in.

    `engine_factory` 缺省是 `create_database_engine`，在调用时才取（测试可替换模块上的名字）。
    """
    try:
        account = _account(settings.database_url, root_password)
    except _Invalid as invalid:
        return Report(Status.INVALID, problems=(str(invalid),))
    factory = engine_factory or create_database_engine
    user, database = account.user, account.database

    # `set` 负责转义：root 口令里有 @ : / # 也不会把连接串切错位置（同 restore-verify）。
    root_url = account.url.set(username=_ROOT, password=root_password)
    root_engine = factory(
        settings.model_copy(update={"database_url": root_url.render_as_string(hide_password=False)})
    )
    try:
        lines = _create_and_read_grants(root_engine, account, account.url.password or "")
    except SQLAlchemyError as error:
        return Report(
            Status.UNREACHABLE,
            user,
            database,
            problems=(
                f"could not create or check {user}@{ACCOUNT_HOST} as the MySQL superuser "
                f"({_mysql_error(error)})",
            ),
        )
    finally:
        root_engine.dispose()

    extra, missing = grant_difference(parse_grants(lines), expected_grants(database))
    if extra or missing:
        return Report(
            Status.GRANTS_MISMATCH,
            user,
            database,
            problems=(
                f"grants of {user}@{ACCOUNT_HOST} are not exactly "
                f"{', '.join(RUNTIME_PRIVILEGES)} on {database}.*",
                *_difference_lines(extra, missing),
            ),
            extra=extra,
            missing=missing,
        )

    runtime_engine = factory(settings)
    try:
        _log_in(runtime_engine)
    except SQLAlchemyError as error:
        return Report(
            Status.LOGIN_FAILED,
            user,
            database,
            problems=(
                f"cannot log in as {user}@{ACCOUNT_HOST} ({_mysql_error(error)}); if the account "
                "already exists with another password, do not align it: rotate by renaming "
                "the runtime account (docs/runbook.md)",
            ),
        )
    finally:
        runtime_engine.dispose()
    return Report(Status.OK, user, database)
