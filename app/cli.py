"""Operational commands: `python -m app.cli ...`

**管理员账号只能在这里创建，没有自助注册端点。**一个能自己注册管理员的 HTTP
端点就是整个计费平台的后门 —— 它守着钱包调整、定价发布和退款。

T0.8d（忘记密码 / 重置密码）落地之前，**管理员密码重置也走这里**。那是一条带
期限的临时路径，写在 TODO 的 T0.9 上线前置里。

**首条税务政策也只能在这里发布**（`publish-initial-tax-policy`，设计闸门 #332 v3 §2），
部署后由运维执行一次，步骤见 docs/runbook.md「税务政策：首条政策的发布（只做一次）」。

**管理员角色也只能在这里改**（`admin-role`，设计闸门 #886 v2 §2）：在 ADMIN 与 ADMIN_READONLY 之间
切换，理由与 `create-admin` 相同 —— 能在 HTTP 上给自己提权的端点就是后门。
"""

from __future__ import annotations

import argparse
import getpass
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.database import (
    DatabaseNotConfigured,
    create_database_engine,
    create_session_factory,
)
from app.core.emails import InvalidEmail, normalise_email
from app.core.passwords import WeakPassword, hash_password, validate_password_strength
from app.models.auth import AuditAction, User, UserRole, UserStatus
from app.services import tax_policy
from app.services.auth import RequestContext, record_audit, utc_now

# 设计 §5「提交结果不明」：COMMIT 已发出、确认丢了时，这里分不清提交了没有。原样重跑就是核对：
# 「表里有任何一行就拒绝」，退出码 1 = 上次已提交，退出码 0 = 上次没提交、这次发布了。
COMMIT_UNKNOWN_HINT = (
    "If the error happened at commit, the policy may already be published; "
    "run the same command again to find out."
)


def _read_password(supplied: str | None) -> str:
    """Prompt twice unless the caller passed one explicitly.

    ⚠️ 默认走 `getpass`，**不从命令行参数读**：命令行参数会进 shell 历史、
    进 `ps` 的输出、进容器的进程列表。`--password` 只留给非交互场景，
    并且帮助文本里写明了它的代价。
    """
    if supplied is not None:
        return supplied
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Repeat password: ")
    if first != second:
        print("Passwords do not match.", file=sys.stderr)
        raise SystemExit(2)
    return first


def create_admin(email: str, password: str | None) -> int:
    settings = get_settings()
    try:
        # ⚠️ 和登录端点走同一个函数。CLI 不校验的话，能建出一个登录端点拒绝的
        # 账号 —— 账号存在、密码正确、却永远登不进去。
        normalised = normalise_email(email)
    except InvalidEmail as exc:
        print(exc.message, file=sys.stderr)
        return 2
    secret = _read_password(password)

    try:
        validate_password_strength(secret, email=normalised)
    except WeakPassword as exc:
        print(exc.message, file=sys.stderr)
        return 2

    engine = create_database_engine(settings)
    session_factory = create_session_factory(engine)
    now = utc_now()

    with session_factory() as session:
        # 唯一约束是真正的保证；这次查询只是为了给出一句像样的错误。
        from sqlalchemy import select

        if session.execute(select(User).where(User.email == normalised)).scalar_one_or_none():
            print(f"An account already exists for {normalised}.", file=sys.stderr)
            return 1

        user = User(
            email=normalised,
            password_hash=hash_password(secret),
            role=UserRole.ADMIN,
            status=UserStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        session.add(user)
        session.flush()
        record_audit(
            session,
            action=AuditAction.USER_CREATED,
            # 这条不是 HTTP 请求，没有来源地址；写死 "cli" 比留空更好读。
            context=RequestContext(ip_address=None, user_agent="cli"),
            now=now,
            actor=user,
            entity_type="users",
            entity_id=str(user.id),
            # ⚠️ after_state 只放显式挑好的字段，绝不 dump 整个对象。
            after_state={"email": normalised, "role": UserRole.ADMIN.value},
            reason="BOOTSTRAP",
        )
        session.commit()

    print(f"Created admin {normalised}.")
    # ADMIN 的 2FA 是强制的（spec §54），所以新账号第一次登录会停在注册那一步。
    # 说清楚比让人对着 `stage=ENROL_2FA` 猜要好。
    print(
        "Next: sign in once to set up two-factor authentication "
        "(the first login returns stage=ENROL_2FA).",
        file=sys.stderr,
    )
    return 0


def publish_initial_tax_policy(email: str) -> int:
    """Publish the first MY / SST tax policy once; stdout gets its `public_id` and nothing else.

    ⚠️ **从不提示输入**：不调 `input()` / `getpass`、不读标准输入，`docker compose exec -T`
    也能跑。防手滑靠 runbook 的核对步骤，不靠交互确认（设计 §9）。
    """
    settings = get_settings()
    try:
        # 与 `create_admin` 同一个函数；格式不对就不连库。
        normalised = normalise_email(email)
    except InvalidEmail as exc:
        print(exc.message, file=sys.stderr)
        return 2

    engine = create_database_engine(settings)
    session_factory = create_session_factory(engine)
    try:
        public_id = tax_policy.publish_initial_tax_policy(
            session_factory,
            approver_email=normalised,
            # 这条不是 HTTP 请求，没有来源地址（同 `create_admin`）。
            context=RequestContext(ip_address=None, user_agent="cli"),
        )
    except tax_policy.TaxPolicyAlreadyExists:
        print("A tax policy version already exists; nothing was written.", file=sys.stderr)
        return 1
    except tax_policy.TaxPolicyApproverInvalid:
        # 不存在 / 不是 ADMIN / 已停用三种不区分（设计 §6）。
        print(f"No active ADMIN account for {normalised}; nothing was written.", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        # 异常照常抛出（引擎 hide_parameters=True，不带 SQL 参数），非零退出。
        print(COMMIT_UNKNOWN_HINT, file=sys.stderr)
        raise
    finally:
        engine.dispose()

    print(public_id)
    print(
        f"Published tax policy {tax_policy.INITIAL_JURISDICTION.value}/"
        f"{tax_policy.INITIAL_POLICY_TYPE.value} effective from "
        f"{tax_policy.INITIAL_EFFECTIVE_FROM.isoformat()} UTC.",
        file=sys.stderr,
    )
    return 0


def restore_verify(database: str) -> int:
    """Check a restored database (app/services/restore_verify.py); exit 1 if any check fails.

    用 root 连恢复库：应用账号只有生产库的权限。口令从环境变量 `BILLING_MYSQL_ROOT_PASSWORD`
    读（由 deploy/restore_verify.sh 从 `.env` 传入），不走命令行参数，免得进 `ps` 与 shell 历史。
    """
    import os
    import re

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy.engine import make_url

    from app.core.crypto import load_keyring
    from app.services.restore_verify import verify

    # 与 deploy/restore.sh 对目标库名的限制相同。
    if re.fullmatch(r"[A-Za-z0-9_]+", database) is None:
        print("database name must be [A-Za-z0-9_]", file=sys.stderr)
        return 2
    password = os.environ.get("BILLING_MYSQL_ROOT_PASSWORD", "")
    if not password:
        print("BILLING_MYSQL_ROOT_PASSWORD is not set", file=sys.stderr)
        return 2
    settings = get_settings()
    # `set` 负责转义：口令里有 @ : / # 也不会把 DSN 切错位置。
    url = make_url(settings.database_url).set(username="root", password=password, database=database)
    engine = create_database_engine(
        settings.model_copy(update={"database_url": url.render_as_string(hide_password=False)})
    )
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    if head is None:
        print("alembic.ini has no migration head", file=sys.stderr)
        return 2
    report = verify(
        create_session_factory(engine), keyring=load_keyring(settings), expected_head=head
    )
    for line in report.facts:
        print(line)
    for line in report.failures:
        print(f"FAIL {line}")
    if report.passed:
        print("restore verify passed")
        return 0
    print(f"restore verify FAILED: {len(report.failures)} problem(s)")
    return 1


def db_runtime_account() -> int:
    """Create and check the runtime account (app/services/db_runtime_account.py).

    运行账号取自 `BILLING_DATABASE_URL`；root 口令只从环境变量
    `BILLING_MYSQL_ROOT_PASSWORD` 读，不设命令行参数（同 `restore_verify`）。
    退出码：0 成功；1 核对或登录失败；2 校验失败（没连库）。
    ⚠️ 只打印用户名、库名、作用域与权限名：不打印口令与连接串（设计闸门 #881 v3 §6「日志」）。
    """
    import os

    from app.services import db_runtime_account as runtime_account

    report = runtime_account.ensure_runtime_account(
        get_settings(), os.environ.get("BILLING_MYSQL_ROOT_PASSWORD", "")
    )
    if report.status is runtime_account.Status.OK:
        account = f"{report.user}@{runtime_account.ACCOUNT_HOST}"
        print(f"db runtime account {account} ok on {report.database}")
        return 0
    for line in report.problems:
        print(line, file=sys.stderr)
    return 2 if report.status is runtime_account.Status.INVALID else 1


def admin_role(user_id: int, role: str, reason: str) -> int:
    """Switch one account between ADMIN and ADMIN_READONLY (design gate #886 v2 §2「改角色命令」).

    退出码：0 成功或 unchanged；1 会让 ACTIVE ADMIN 清零，或数据库失败；2 参数或目标不合法
    （参数不合法时不连库）。stdout 只有 `user <id>: <旧> -> <新>` 或
    `user <id>: <角色> (unchanged)`。
    ⚠️ 不打印邮箱、不读标准输入、不提示（`docker compose exec -T` 能跑），不吊销会话。
    """
    from app.services import admin_roles

    try:
        admin_roles.parse_role(role)
        admin_roles.normalise_reason(reason)
    except admin_roles.AdminRoleInvalid as exc:
        print(exc, file=sys.stderr)
        return 2

    engine = create_database_engine(get_settings())
    try:
        change = admin_roles.change_admin_role(
            create_session_factory(engine),
            user_id=user_id,
            role=role,
            reason=reason,
            # 这条不是 HTTP 请求，没有来源地址（同 `create_admin`）。
            context=RequestContext(ip_address=None, user_agent="cli"),
        )
    except admin_roles.AdminRoleInvalid as exc:
        print(exc, file=sys.stderr)
        return 2
    except admin_roles.AdminRoleLastActiveAdmin as exc:
        print(exc, file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        # 只打异常类名：引擎 hide_parameters=True，但这里连消息也不打，免得带出连接信息。
        # 提交确认丢失时可能已改，原样重跑即核对（设计 §5）。
        print(
            f"Database error ({type(exc).__name__}); the role may be unchanged. "
            "Run the same command again to find out.",
            file=sys.stderr,
        )
        return 1
    finally:
        engine.dispose()

    print(change.describe())
    return 0


def ai_long_prompt_rules() -> int:
    """List projects whose long-prompt code hits a wrong rule (design gate #911 v7 §2.4).

    `usage_pricing_error` 一行里 `long_prompt_rules` 报 P1 时跑它：每个异常一行
    `<项目公开标识> <时刻> <普通代码> <规则公开标识> <级别> <长提示代码> <规则公开标识> <级别>`
    （没有命中写 `none`）；没有异常时打印一行说明。退出码：0 没有异常；1 有异常；2 读库失败。
    ⚠️ 只读：一个只读事务、从不提交，不写审计；不打印租户、金额与倍数。
    """
    from app.services import long_prompt_rules

    try:
        engine = create_database_engine(get_settings())
    except DatabaseNotConfigured as exc:
        print(exc.message, file=sys.stderr)
        return 2
    try:
        report = long_prompt_rules.read_report(create_session_factory(engine), utc_now())
    except SQLAlchemyError as exc:
        # 只打异常类名（同 `admin_role`），免得带出连接信息。
        print(f"Database error ({type(exc).__name__}); nothing was checked.", file=sys.stderr)
        return 2
    finally:
        engine.dispose()

    for line in long_prompt_rules.report_lines(report):
        print(line)
    return 1 if report.mismatches else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    admin = sub.add_parser("create-admin", help="Create an ADMIN account.")
    admin.add_argument("--email", required=True)
    admin.add_argument(
        "--password",
        default=None,
        help="Avoid this outside automation: it lands in shell history and `ps` output.",
    )

    tax = sub.add_parser(
        "publish-initial-tax-policy",
        help="Publish the first tax policy (MY/SST). Run once, after deployment.",
    )
    tax.add_argument("--approved-by-email", required=True)

    requeue = sub.add_parser("ai-usage-requeue", help="Requeue eligible AI usage dead letters.")
    requeue.add_argument("event_ids", nargs="+")
    requeue.add_argument("--include-delivered", action="store_true")
    requeue.add_argument("--reason", required=True)

    dead_ack = sub.add_parser(
        "ai-usage-dead-ack", help="Acknowledge handled AI usage dead letters."
    )
    dead_ack.add_argument("event_ids", nargs="+")
    dead_ack.add_argument("--reason", required=True)

    held = sub.add_parser("ai-usage-held", help="Resolve or reconstruct held AI usage.")
    held_sub = held.add_subparsers(dest="held_command", required=True)
    for name in ("release", "discard", "ack"):
        command = held_sub.add_parser(name)
        command.add_argument("event_ids", nargs="+")
        command.add_argument("--reason", required=True)
    held_import = held_sub.add_parser("import")
    held_import.add_argument("--from-log-line", action="append", required=True)
    held_import.add_argument("--reason", required=True)

    verify_restore = sub.add_parser(
        "restore-verify", help="Read-only checks on a database restored from backup."
    )
    verify_restore.add_argument("--database", required=True)

    sub.add_parser(
        "db-runtime-account",
        help="Create the DML-only runtime database account if missing, then check it.",
    )

    sub.add_parser(
        "ai-long-prompt-rules",
        help="Read-only: list projects whose long-prompt model code resolves to a wrong rule.",
    )

    role = sub.add_parser("admin-role", help="Switch an account between ADMIN and ADMIN_READONLY.")
    role.add_argument("--user-id", type=int, required=True)
    # 不用 choices：不合法的角色由服务层拒绝，退出 2，提示与其余参数错误一致。
    role.add_argument("--role", required=True, help="ADMIN or ADMIN_READONLY")
    role.add_argument("--reason", required=True)

    args = parser.parse_args(argv)
    if args.command == "admin-role":
        return admin_role(args.user_id, args.role, args.reason)
    if args.command == "restore-verify":
        return restore_verify(args.database)
    if args.command == "db-runtime-account":
        return db_runtime_account()
    if args.command == "ai-long-prompt-rules":
        return ai_long_prompt_rules()
    if args.command == "create-admin":
        return create_admin(args.email, args.password)
    if args.command == "publish-initial-tax-policy":
        return publish_initial_tax_policy(args.approved_by_email)
    if args.command == "ai-usage-requeue":
        from app.ai_api.ops import run_requeue

        return run_requeue(
            args.event_ids, reason=args.reason, include_delivered=args.include_delivered
        )
    if args.command == "ai-usage-dead-ack":
        from app.ai_api.ops import run_dead_ack

        return run_dead_ack(args.event_ids, reason=args.reason)
    if args.command == "ai-usage-held":
        from app.ai_api.ops import run_held

        if args.held_command == "import":
            return run_held("import", args.from_log_line, reason=args.reason)
        return run_held(args.held_command, args.event_ids, reason=args.reason)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
