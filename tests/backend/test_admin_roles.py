"""ADMIN_READONLY and `python -m app.cli admin-role` (design gate #886 v2 §2, §4, §5, §7).

Every CLI case runs through `cli.main([...])` with `capsys` against a SQLite file database built
by `create_all`; the CLI builds its own engine from `BILLING_DATABASE_URL`, so the fixture points
that variable at the same file and clears the settings cache around each case. The API cases
serve the same file, so a role the CLI changes is what the next request sees.

The concurrent demotion runs only on MySQL (SQLite has no row locks). It needs
`BILLING_TEST_DATABASE_URL` pointing at a database that may be wiped and skips without it —
**a skip is not a pass**, CI sets it. Emails are on the reserved `example.com` domain.
"""

from __future__ import annotations

import base64
import builtins
import datetime as dt
import getpass
import io
import itertools
import json
import os
import sys
import threading
import time
import uuid
from collections.abc import Iterator

import pytest
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app import cli
from app.core.config import Settings, get_settings
from app.core.database import create_session_factory
from app.core.tokens import issue_access_token
from app.main import create_app
from app.models.auth import AuditAction, AuditLog, User, UserRole, UserStatus
from app.models.base import Base
from app.services import admin_roles, tax_policy
from app.services.auth import RequestContext

TEST_EMAIL_DOMAIN = "@admin-role-test.example.com"
COMMAND = "admin-role"
STAMP = dt.datetime(2026, 12, 8, 3, 4, 5)
REASON = "Acceptance admin read-only before first real customer"
CUSTOMERS = "/api/v1/admin/customers"

LOCK_POLL_LIMIT_SECONDS = 10.0
LOCK_POLL_INTERVAL_SECONDS = 0.05

_EMAIL_NUMBERS = itertools.count(1)


# --- helpers ----------------------------------------------------------------------


def make_user(
    factory: sessionmaker[Session],
    *,
    role: UserRole = UserRole.ADMIN,
    status: UserStatus = UserStatus.ACTIVE,
) -> User:
    """A committed user, detached with its columns loaded."""
    with factory() as session:
        user = User(
            email=f"user-{next(_EMAIL_NUMBERS)}{TEST_EMAIL_DOMAIN}",
            password_hash="not-a-real-hash",
            role=role,
            status=status,
            created_at=STAMP,
            updated_at=STAMP,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        session.expunge(user)
        return user


def run(user_id: int, role: str, reason: str = REASON) -> int:
    return cli.main([COMMAND, "--user-id", str(user_id), "--role", role, "--reason", reason])


def user_rows(factory: sessionmaker[Session]) -> list[tuple[object, ...]]:
    with factory() as session:
        statement = select(User.id, User.role, User.status, User.updated_at).order_by(User.id)
        return [tuple(row) for row in session.execute(statement)]


def role_of(factory: sessionmaker[Session], user_id: int) -> UserRole:
    with factory() as session:
        return session.execute(select(User.role).where(User.id == user_id)).scalar_one()


def audits(factory: sessionmaker[Session]) -> list[AuditLog]:
    with factory() as session:
        return list(session.execute(select(AuditLog).order_by(AuditLog.id)).scalars().all())


def snapshot(factory: sessionmaker[Session]) -> tuple[list[tuple[object, ...]], int]:
    return user_rows(factory), len(audits(factory))


def assert_one_role_change(log: AuditLog, user_id: int, before: str, after: str) -> None:
    assert log.action is AuditAction.USER_ROLE_CHANGED
    assert (log.entity_type, log.entity_id) == ("users", str(user_id))
    assert json.loads(log.before_state or "{}") == {"role": before}
    assert json.loads(log.after_state or "{}") == {"role": after}
    assert log.reason == REASON
    assert (log.actor_user_id, log.actor_role) == (None, None)
    assert (log.ip_address, log.user_agent) == (None, "cli")


def assert_no_email(factory: sessionmaker[Session], *texts: str) -> None:
    """Design §6: neither the terminal nor the audit trail carries an email."""
    for log in audits(factory):
        texts += (log.before_state or "", log.after_state or "", log.reason or "")
    for value in texts:
        assert "@" not in value, value


# --- fixtures ---------------------------------------------------------------------


@pytest.fixture
def database_url(monkeypatch, tmp_path) -> Iterator[str]:
    # A file, not `:memory:`: the CLI opens its own engine and must see the same database.
    url = f"sqlite+pysqlite:///{(tmp_path / 'admin-role.db').as_posix()}"
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    try:
        yield url
    finally:
        get_settings.cache_clear()


@pytest.fixture
def factory(database_url) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    try:
        yield create_session_factory(engine)
    finally:
        engine.dispose()


@pytest.fixture
def app(factory, tmp_path) -> FastAPI:
    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(os.urandom(32)).decode()}\n", encoding="utf-8")
    application = create_app(
        Settings(jwt_secret_file=str(key), master_key_file=str(master), database_url="")
    )
    application.state.session_factory = factory
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def token_for(application: FastAPI, user: User) -> dict[str, str]:
    token = issue_access_token(
        application.state.settings,
        user_id=user.id,
        role=user.role.value,
        session_id=uuid.uuid4().hex,
        now=dt.datetime.now(dt.UTC).replace(tzinfo=None),
    )
    return {"Authorization": f"Bearer {token}"}


def error_code(response) -> str:
    return response.json()["error"]["code"]


class _UnreadableStdin(io.StringIO):
    """An empty standard input that fails the case if anything reads it."""

    def read(self, *_args: object) -> str:
        raise AssertionError("the CLI read standard input")

    def readline(self, *_args: object) -> str:
        raise AssertionError("the CLI read standard input")


@pytest.fixture
def never_prompts(monkeypatch) -> None:
    def prompted(*_args: object, **_options: object) -> str:
        raise AssertionError("the CLI prompted for input")

    monkeypatch.setattr(builtins, "input", prompted)
    monkeypatch.setattr(getpass, "getpass", prompted)
    monkeypatch.setattr(sys, "stdin", _UnreadableStdin(""))


# --- the role at the API ------------------------------------------------------------


def test_a_disabled_readonly_account_with_a_valid_token_is_401(factory, app, client) -> None:
    """Design §7「停用的只读账号」."""
    user = make_user(factory, role=UserRole.ADMIN_READONLY, status=UserStatus.DISABLED)

    response = client.get(CUSTOMERS, headers=token_for(app, user))

    assert (response.status_code, error_code(response)) == (401, "TOKEN_INVALID")


def test_a_demotion_takes_effect_on_the_next_request(factory, app, client, capsys) -> None:
    """Design §7「降权即时生效」: the same token can still GET but no longer POST."""
    make_user(factory)
    target = make_user(factory)
    headers = token_for(app, target)
    assert client.get(CUSTOMERS, headers=headers).status_code == 200

    assert run(target.id, "ADMIN_READONLY") == 0
    capsys.readouterr()
    before = user_rows(factory)

    posted = client.post(
        CUSTOMERS, json={"company_name": "Probe", "email": "probe@example.com"}, headers=headers
    )
    fetched = client.get(CUSTOMERS, headers=headers)

    assert (posted.status_code, error_code(posted)) == (403, "ADMIN_REQUIRED")
    assert fetched.status_code == 200
    assert fetched.json()["data"]["items"] == []
    assert user_rows(factory) == before


def test_a_promotion_takes_effect_on_the_next_request(factory, app, client, capsys) -> None:
    target = make_user(factory, role=UserRole.ADMIN_READONLY)
    headers = token_for(app, target)
    body = {"company_name": "Probe", "email": "probe@example.com"}
    assert client.post(CUSTOMERS, json=body, headers=headers).status_code == 403

    assert run(target.id, "ADMIN") == 0
    capsys.readouterr()

    assert client.post(CUSTOMERS, json=body, headers=headers).status_code == 201


# --- the normal path, the second run and a DISABLED account ------------------------------


def test_demoting_then_promoting_changes_the_role_and_audits_each(factory, capsys) -> None:
    """Design §7「CLI 正常路径与审计」."""
    make_user(factory)
    target = make_user(factory)

    assert run(target.id, "ADMIN_READONLY") == 0
    down = capsys.readouterr()
    assert (down.out, down.err) == (f"user {target.id}: ADMIN -> ADMIN_READONLY\n", "")
    assert role_of(factory, target.id) is UserRole.ADMIN_READONLY

    assert run(target.id, "ADMIN") == 0
    up = capsys.readouterr()
    assert (up.out, up.err) == (f"user {target.id}: ADMIN_READONLY -> ADMIN\n", "")
    assert role_of(factory, target.id) is UserRole.ADMIN

    first, second = audits(factory)
    assert_one_role_change(first, target.id, "ADMIN", "ADMIN_READONLY")
    assert_one_role_change(second, target.id, "ADMIN_READONLY", "ADMIN")
    assert_no_email(factory, down.out, down.err, up.out, up.err)
    with factory() as session:
        status = session.execute(select(User.status).where(User.id == target.id)).scalar_one()
    assert status is UserStatus.ACTIVE


def test_the_reason_is_stored_without_surrounding_whitespace(factory, capsys) -> None:
    make_user(factory)
    target = make_user(factory)
    padded = "  " + "x" * admin_roles.REASON_MAX_LENGTH + "\t\n"

    assert run(target.id, "ADMIN_READONLY", padded) == 0

    (log,) = audits(factory)
    assert log.reason == "x" * admin_roles.REASON_MAX_LENGTH


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.ADMIN_READONLY])
def test_running_it_again_says_unchanged_and_writes_nothing(factory, capsys, role) -> None:
    """Design §7「CLI 幂等」: the rerun is the read-back, not a second change."""
    make_user(factory)
    target = make_user(factory, role=role)
    before = snapshot(factory)

    assert run(target.id, role.value) == 0

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (f"user {target.id}: {role.value} (unchanged)\n", "")
    assert snapshot(factory) == before


def test_a_disabled_admin_can_be_demoted_and_stays_disabled(factory, capsys) -> None:
    """Design §4, §7「DISABLED 账号改角色」."""
    make_user(factory)
    target = make_user(factory, status=UserStatus.DISABLED)

    assert run(target.id, "ADMIN_READONLY") == 0

    assert capsys.readouterr().out == f"user {target.id}: ADMIN -> ADMIN_READONLY\n"
    with factory() as session:
        row = session.execute(select(User.role, User.status).where(User.id == target.id)).one()
    assert (row.role, row.status) == (UserRole.ADMIN_READONLY, UserStatus.DISABLED)
    (log,) = audits(factory)
    assert_one_role_change(log, target.id, "ADMIN", "ADMIN_READONLY")


# --- refusals ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "role"),
    [
        ("   ", "ADMIN_READONLY"),
        ("", "ADMIN_READONLY"),
        ("x" * (admin_roles.REASON_MAX_LENGTH + 1), "ADMIN_READONLY"),
        (REASON, "CUSTOMER"),
        (REASON, "admin_readonly"),
    ],
    ids=["blank-reason", "empty-reason", "long-reason", "customer-role", "lower-case-role"],
)
def test_bad_arguments_exit_two_without_connecting(
    factory, capsys, monkeypatch, reason: str, role: str
) -> None:
    make_user(factory)
    target = make_user(factory)
    before = snapshot(factory)

    def no_database(*_args: object, **_options: object) -> None:
        raise AssertionError("the CLI built a database engine")

    monkeypatch.setattr(cli, "create_database_engine", no_database)

    assert run(target.id, role, reason) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() != ""
    assert snapshot(factory) == before


@pytest.mark.parametrize("target", ["missing", "customer"])
def test_a_bad_target_exits_two_and_writes_nothing(factory, capsys, target: str) -> None:
    make_user(factory)
    if target == "missing":
        user_id = 999_999
    else:
        user_id = make_user(factory, role=UserRole.CUSTOMER).id
    before = snapshot(factory)

    for role in ("ADMIN", "ADMIN_READONLY"):
        assert run(user_id, role) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() != ""
    assert snapshot(factory) == before
    assert_no_email(factory, captured.out, captured.err)


def test_a_missing_reason_is_an_argparse_error(factory, capsys) -> None:
    target = make_user(factory)

    with pytest.raises(SystemExit) as exited:
        cli.main([COMMAND, "--user-id", str(target.id), "--role", "ADMIN_READONLY"])

    assert exited.value.code == 2
    assert "--reason" in capsys.readouterr().err
    assert audits(factory) == []


@pytest.mark.parametrize("others", ["none", "disabled-admin", "readonly-admin"])
def test_the_last_active_admin_is_never_demoted(factory, capsys, others: str) -> None:
    """Design §7「不让 ADMIN 清零」: only ACTIVE ADMIN rows count."""
    target = make_user(factory)
    if others == "disabled-admin":
        make_user(factory, status=UserStatus.DISABLED)
    elif others == "readonly-admin":
        make_user(factory, role=UserRole.ADMIN_READONLY)
    before = snapshot(factory)

    assert run(target.id, "ADMIN_READONLY") == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "active ADMIN" in captured.err
    assert snapshot(factory) == before


def test_a_failing_audit_write_leaves_the_role_unchanged(factory, capsys, monkeypatch) -> None:
    """Design §3 INV-13, §7「原子性」: role and audit commit together or not at all."""
    make_user(factory)
    target = make_user(factory)
    before = snapshot(factory)

    def failing_audit(*_args: object, **_options: object) -> None:
        raise OperationalError("INSERT INTO audit_logs", {}, Exception("audit write failed"))

    monkeypatch.setattr(admin_roles, "record_audit", failing_audit)

    assert run(target.id, "ADMIN_READONLY") == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Run the same command again" in captured.err
    assert snapshot(factory) == before
    assert role_of(factory, target.id) is UserRole.ADMIN


def test_it_never_prompts_on_any_path(factory, capsys, never_prompts) -> None:
    """Design §2: no `input()`, no `getpass`, no read of standard input (`exec -T` works)."""
    only = make_user(factory)
    assert run(only.id, "ADMIN_READONLY", " ") == 2
    assert run(999_999, "ADMIN_READONLY") == 2
    assert run(only.id, "ADMIN_READONLY") == 1
    make_user(factory)
    assert run(only.id, "ADMIN_READONLY") == 0
    assert run(only.id, "ADMIN_READONLY") == 0


# --- the second line of defence in the write services ----------------------------------------


def test_a_readonly_admin_cannot_approve_the_initial_tax_policy(factory) -> None:
    """Design §1「现有行为」, §7「写服务的二道防线」: tax_policy keeps its ADMIN-only check."""
    readonly = make_user(factory, role=UserRole.ADMIN_READONLY)

    with pytest.raises(tax_policy.TaxPolicyApproverInvalid):
        tax_policy.publish_initial_tax_policy(
            factory,
            approver_email=readonly.email,
            context=RequestContext(ip_address=None, user_agent="cli"),
        )

    assert audits(factory) == []


# --- two demotions at once, on MySQL (design §4「并发」) ----------------------------------------


_LOCK_WAITS_ON_USERS = text(
    "SELECT COUNT(*) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = 'users'"
)


@pytest.fixture
def mysql_factory(monkeypatch) -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("BILLING_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("BILLING_TEST_DATABASE_URL is not set; the concurrent case needs a real MySQL")
    monkeypatch.setenv("BILLING_DATABASE_URL", url)
    get_settings.cache_clear()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        get_settings.cache_clear()
        engine = create_engine(url)
        clean(engine)
        # ⚠️ The database is shared with other cases: ACTIVE ADMIN rows they left behind would
        # count as "another ADMIN". Park them as DISABLED for this case and put them back after.
        with engine.begin() as connection:
            parked = list(
                connection.execute(
                    select(User.id).where(
                        User.role == UserRole.ADMIN, User.status == UserStatus.ACTIVE
                    )
                ).scalars()
            )
            if parked:
                connection.execute(
                    update(User).where(User.id.in_(parked)).values(status=UserStatus.DISABLED)
                )
        try:
            yield create_session_factory(engine)
        finally:
            clean(engine)
            if parked:
                with engine.begin() as connection:
                    connection.execute(
                        update(User).where(User.id.in_(parked)).values(status=UserStatus.ACTIVE)
                    )
            engine.dispose()
    finally:
        get_settings.cache_clear()


def clean(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("TRUNCATE TABLE audit_logs")
    with engine.begin() as connection:
        connection.execute(delete(User).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}")))


def test_two_concurrent_demotions_leave_exactly_one_active_admin(
    mysql_factory, monkeypatch
) -> None:
    """Design §7「并发降权」: each of two ACTIVE ADMINs is demoted by its own thread at once.

    先到的那条在锁住两行、过了检查之后停住，直到在 `performance_schema` 里看到另一条在等
    `users` 的行锁，才写审计并提交 —— 两条命令因此一定重叠，而不是碰巧先后跑完。后到的那条
    拿到锁时读到的是已提交的降权，判定只剩自己，退出 1。
    """
    first = make_user(mysql_factory)
    second = make_user(mysql_factory)
    probe = create_engine(os.environ["BILLING_TEST_DATABASE_URL"])
    real_record_audit = admin_roles.record_audit
    holding = threading.Event()
    saw_a_waiter = threading.Event()

    def record_audit_after_the_other_waits(*args: object, **options: object) -> None:
        holding.set()
        deadline = time.monotonic() + LOCK_POLL_LIMIT_SECONDS
        with probe.connect() as connection:
            while time.monotonic() < deadline:
                if connection.execute(_LOCK_WAITS_ON_USERS).scalar_one():
                    saw_a_waiter.set()
                    break
                connection.rollback()
                time.sleep(LOCK_POLL_INTERVAL_SECONDS)
        real_record_audit(*args, **options)

    monkeypatch.setattr(admin_roles, "record_audit", record_audit_after_the_other_waits)
    codes: dict[int, int] = {}
    errors: list[BaseException] = []

    def demote(user_id: int) -> None:
        try:
            codes[user_id] = run(user_id, "ADMIN_READONLY")
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    try:
        leader = threading.Thread(target=demote, args=(first.id,))
        leader.start()
        assert holding.wait(LOCK_POLL_LIMIT_SECONDS), "the first demotion never took its locks"
        follower = threading.Thread(target=demote, args=(second.id,))
        follower.start()
        leader.join(LOCK_POLL_LIMIT_SECONDS * 3)
        follower.join(LOCK_POLL_LIMIT_SECONDS * 3)
    finally:
        probe.dispose()

    assert errors == []
    assert saw_a_waiter.is_set(), "the second demotion was never seen waiting for a users row lock"
    assert codes == {first.id: 0, second.id: 1}
    assert (role_of(mysql_factory, first.id), role_of(mysql_factory, second.id)) == (
        UserRole.ADMIN_READONLY,
        UserRole.ADMIN,
    )
    (log,) = audits(mysql_factory)
    assert_one_role_change(log, first.id, "ADMIN", "ADMIN_READONLY")
