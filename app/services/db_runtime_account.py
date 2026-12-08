"""Create and check the runtime database account (design gate #881 v3 §2, AIH-TASK-271).

运行账号只有 `<库名>`.* 上的 DML，DDL 留给迁移账号与 root。
以 root 幂等地建号、授权，核对 `SHOW GRANTS` **恰好**等于期望，
再用运行账号自己登录一次。`app/cli.py` 的 `db-runtime-account`
只做参数与退出码（照 `restore-verify` 的分工）。

输入只有两样：运行账号的连接串（用户名、口令、主机、端口、库名
都从它解析）与 root 口令。

⚠️ 不执行 `ALTER USER`、`REVOKE`、`DROP USER`。账号已存在时不改
口令：口令不一致就在第 5 步停下，按 runbook 换名轮换（设计 §4、§6）；
多出的授权由人收回（设计 §5）。

⚠️ 返回的文本不含运行口令、root 口令、连接串，也不含 `SHOW GRANTS`
的原文（设计 §6「日志」）；数据库异常只报 MySQL 错误号。引擎一律用
`create_database_engine`：它开了 `hide_parameters`，`CREATE USER`
出错时异常文本里也没有绑定的口令。
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

from sqlalchemy import Engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from app.core.config import Settings
from app.core.database import create_database_engine

# 权限清单只写在这一处：第 3 步授权、第 4 步核对与测试都从它取。
RUNTIME_PRIVILEGES: Final = ("SELECT", "INSERT", "UPDATE", "DELETE")

DRIVER: Final = "mysql+pymysql"
GLOBAL_SCOPE: Final = "*.*"
_USAGE: Final = "USAGE"
_GRANT_OPTION: Final = "GRANT OPTION"
# 不是 `GRANT … ON … TO …` 的行（例如授予角色）记在这个作用域下，
# 核对时一定算多出。
_ROLES_SCOPE: Final = "(roles)"

# 标识符只靠正则保证能直接拼进 SQL，不靠转义（设计 §2「校验」）。
_IDENTIFIER: Final = re.compile(r"[A-Za-z0-9_]{1,32}")
_PASSWORD: Final = re.compile(r"[A-Za-z0-9]{24,}")

_GRANT_LINE: Final = re.compile(
    r"GRANT (?P<privileges>.+?) ON (?P<scope>.+?) TO (?P<grantee>\S+)"
    r"(?P<option> WITH GRANT OPTION)?"
)
_ROLE_LINE: Final = re.compile(r"GRANT (?P<roles>.+?) TO (?P<grantee>\S+)(?: WITH ADMIN OPTION)?")

ROTATION_HINT: Final = (
    "the runtime account exists with another password; follow the runbook's rotation "
    "steps (a new runtime account name), do not change its password"
)


class Outcome(enum.IntEnum):
    """The command's exit code."""

    OK = 0
    # 核对不恰好、登录失败，或 root 连不上 / 语句出错。
    FAILED = 1
    # 输入校验没过；没有连库。
    INVALID = 2


@dataclass(frozen=True)
class Report:
    outcome: Outcome
    # 校验没过时为空串。
    user: str = ""
    database: str = ""
    # 给标准错误的行：只有作用域、权限名、MySQL 错误号与固定提示。
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Account:
    url: URL
    user: str
    password: str
    database: str


def ensure_runtime_account(settings: Settings, root_password: str) -> Report:
    """Steps 1–6 of design §2 for the account in `settings.database_url`.

    `settings` 只取 `database_url`（运行账号的连接串）；
    池参数随它交给 `create_database_engine`。
    """
    account, problem = _parse(settings.database_url, root_password)
    if account is None:
        return Report(Outcome.INVALID, problems=(problem,))

    # 同一主机、端口与库，换成 root（`set` 负责转义）。
    root_url = account.url.set(username="root", password=root_password)
    root_engine = _engine(settings, root_url)
    try:
        differences = _create_and_check(root_engine, account)
    except SQLAlchemyError as error:
        return _failed(account, f"root steps failed: {_mysql_error(error)}")
    finally:
        root_engine.dispose()
    if differences:
        return _failed(account, *differences)

    # 第 5 步：用运行账号的连接串新开一个连接。
    runtime_engine = _engine(settings, account.url)
    try:
        with runtime_engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        login = f"runtime account login failed: {_mysql_error(error)}"
        return _failed(account, login, ROTATION_HINT)
    finally:
        runtime_engine.dispose()

    return Report(Outcome.OK, user=account.user, database=account.database)


def expected_grants(database: str) -> dict[str, frozenset[str]]:
    return {
        GLOBAL_SCOPE: frozenset({_USAGE}),
        f"{database}.*": frozenset(RUNTIME_PRIVILEGES),
    }


def parse_grants(lines: Iterable[str]) -> dict[str, frozenset[str]]:
    """`SHOW GRANTS` lines → scope → privileges; `WITH GRANT OPTION` adds `GRANT OPTION`.

    作用域去掉反引号（`` `billing`.* `` → `billing.*`），同一作用域的
    多行合并。不比较原文顺序。
    """
    grants: dict[str, set[str]] = {}
    for line in lines:
        matched = _GRANT_LINE.fullmatch(line.strip())
        if matched is None:
            role = _ROLE_LINE.fullmatch(line.strip())
            roles = role.group("roles") if role is not None else "unrecognised grant"
            grants.setdefault(_ROLES_SCOPE, set()).update(_split(roles))
            continue
        scope = matched.group("scope").replace("`", "")
        privileges = grants.setdefault(scope, set())
        privileges.update(item.upper() for item in _split(matched.group("privileges")))
        if matched.group("option"):
            privileges.add(_GRANT_OPTION)
    return {scope: frozenset(privileges) for scope, privileges in grants.items()}


def grant_differences(
    actual: Mapping[str, frozenset[str]], expected: Mapping[str, frozenset[str]]
) -> list[str]:
    """Extra and missing privileges per scope; empty only when the two are exactly equal."""
    lines: list[str] = []
    for scope in sorted(set(actual) | set(expected)):
        have = actual.get(scope, frozenset())
        want = expected.get(scope, frozenset())
        if extra := have - want:
            lines.append(f"extra on {scope}: {', '.join(sorted(extra))}")
        if missing := want - have:
            lines.append(f"missing on {scope}: {', '.join(sorted(missing))}")
    return lines


def _parse(database_url: str, root_password: str) -> tuple[_Account | None, str]:
    """Validate the input (design §2); the messages never repeat the values themselves."""
    try:
        url = make_url(database_url)
    except ArgumentError:
        return None, "database_url is not a database URL"
    if url.drivername != DRIVER:
        return None, f"database_url must use {DRIVER}"
    user, password, database = url.username or "", url.password or "", url.database or ""
    if _IDENTIFIER.fullmatch(user) is None:
        return None, "runtime user name must match [A-Za-z0-9_]{1,32}"
    if user == "root":
        return None, "runtime user name must not be root"
    if _IDENTIFIER.fullmatch(database) is None:
        return None, "database name must match [A-Za-z0-9_]{1,32}"
    if _PASSWORD.fullmatch(password) is None:
        return None, "runtime password must match [A-Za-z0-9]{24,}"
    if not root_password:
        return None, "BILLING_MYSQL_ROOT_PASSWORD is not set"
    return _Account(url=url, user=user, password=password, database=database), ""


def _engine(settings: Settings, url: URL) -> Engine:
    rendered = url.render_as_string(hide_password=False)
    return create_database_engine(settings.model_copy(update={"database_url": rendered}))


def _create_and_check(root_engine: Engine, account: _Account) -> list[str]:
    """Steps 1–4 on one root connection in autocommit; the differences step 4 found."""
    grantee = f"'{account.user}'@'%'"
    privileges = ", ".join(RUNTIME_PRIVILEGES)
    with root_engine.connect() as opened:
        connection = opened.execution_options(isolation_level="AUTOCOMMIT")
        # 1. 账号语句不进 binlog：账号由每次部署重建（设计 §2）。
        connection.execute(text("SET SESSION sql_log_bin = 0"))
        # 2. 口令走驱动参数绑定；账号已存在时不改口令。
        connection.execute(
            text(f"CREATE USER IF NOT EXISTS {grantee} IDENTIFIED BY :password"),
            {"password": account.password},
        )
        # 3. 只授常量里的四项；可重复执行。
        connection.execute(text(f"GRANT {privileges} ON `{account.database}`.* TO {grantee}"))
        # 4. 恰好相等：多出的权限、作用域、WITH GRANT OPTION 与缺少的项都算不等。
        lines = connection.execute(text(f"SHOW GRANTS FOR {grantee}")).scalars().all()
    return grant_differences(parse_grants(lines), expected_grants(account.database))


def _split(items: str) -> list[str]:
    return [item.strip() for item in items.split(",") if item.strip()]


def _mysql_error(error: SQLAlchemyError) -> str:
    """Only the MySQL error number: the message is never echoed."""
    original = getattr(error, "orig", None)
    args = getattr(original, "args", ())
    if args and isinstance(args[0], int):
        return f"MySQL error {args[0]}"
    return type(error).__name__


def _failed(account: _Account, *problems: str) -> Report:
    return Report(
        Outcome.FAILED, user=account.user, database=account.database, problems=tuple(problems)
    )
