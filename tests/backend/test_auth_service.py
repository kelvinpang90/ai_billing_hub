"""Login, lockout, rotation and replay detection (spec §53, §66).

这些分支的共同点是**失败方式安静**：把重放当成正常刷新、把锁定计数在错误的
时刻清零、把令牌发出去却没写审计 —— 每一种都能正常返回 200。
"""

from __future__ import annotations

import base64
import datetime as dt
import gc
import os
import weakref

import pyotp
import pytest
from sqlalchemy import create_engine, select

from app.core.config import Settings
from app.core.database import create_session_factory
from app.core.passwords import hash_password
from app.core.tokens import (
    TOKEN_TYPE_ACCESS,
    TOKEN_TYPE_PENDING_2FA,
    decode_token,
    hash_refresh_token,
)
from app.models.auth import AuditAction, AuditLog, RefreshToken, User, UserRole, UserStatus
from app.models.base import Base
from app.models.tenancy import AccountStatus
from app.repositories import tenancy
from app.services.auth import (
    STAGE_ENROL_2FA,
    STAGE_TOTP_REQUIRED,
    InvalidCredentials,
    IssuedSession,
    RequestContext,
    TokenReused,
    authenticate,
    complete_second_factor,
    logout,
    refresh_session,
    utc_now,
)
from app.services.two_factor import confirm_enrolment, start_enrolment

PASSWORD = "a-perfectly-fine-passphrase"
CONTEXT = RequestContext(ip_address="10.0.0.1", user_agent="pytest")


@pytest.fixture
def settings(tmp_path) -> Settings:
    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(os.urandom(32)).decode()}\n", encoding="utf-8")
    return Settings(
        jwt_secret_file=str(key),
        master_key_file=str(master),
        login_max_failures=3,
        login_lockout_seconds=900,
    )


# 每个用户的 TOTP 密钥与恢复码只在注册那一刻能拿到，之后库里只有密文 / 哈希 ——
# 用例要重复登录就得自己记着。
#
# ⚠️ **键必须是 session factory 对象本身，不能是 `id(session_factory)`。**
# `id()` 是内存地址，**对象被回收后地址会被复用**：`session_factory` 是函数级
# fixture，上一个用例的工厂一释放，下一个用例的新工厂就可能落在同一个地址上，
# 于是这里会把**上一个库**的密钥与恢复码交给它 —— 而那个库里根本没有
# `two_factor_settings` 行，结果是 `TwoFactorNotEnrolled`。
# 实测 40 次「建工厂 → 释放」里有 17 次地址复用；CI 上连续两次撞在**不同**用例
# 上（PR #35 的 34682007589 两轮），本地却一次没撞过 —— 典型的偶发红。
#
# `WeakKeyDictionary` 同时解决两件事：按对象身份索引（活着的工厂彼此绝不串味），
# 且条目随工厂一起消失（死掉的工厂不会把脏数据留给下一个）。
_ENROLLED: weakref.WeakKeyDictionary[object, dict[int, tuple[str, list[str]]]] = (
    weakref.WeakKeyDictionary()
)


def sign_in(session_factory, settings: Settings, *, user_id: int) -> IssuedSession:
    """Complete both steps of login and return the session.

    ⚠️ T0.8b 起，**密码正确不再等于登进来了** —— ADMIN 的 2FA 是强制的
    （spec §54），所以拿到会话必须走完第二步。这个 helper 存在的理由就是让
    「需要一个真会话」的用例不必各自重复这段。

    ⚠️ 只在还没注册时注册。重复调用要能正常登录 —— 有用例会连着登两次
    （「失败—成功—失败—成功」那条）。

    ⚠️ **第二次起用恢复码，不用 TOTP。**同一个 30 秒窗口里的验证码只能用一次
    （防重放，这是刻意的），而把时钟往前推又会让 JWT 的 `iat` 落在未来被拒。
    恢复码正好是为「换一种方式证明自己」准备的，用它最贴近真实。
    """
    per_user = _ENROLLED.setdefault(session_factory, {})
    entry = per_user.get(user_id)
    if entry is None:
        enrolment = start_enrolment(session_factory, settings, user_id=user_id, password_version=0)
        codes = confirm_enrolment(
            session_factory,
            settings,
            user_id=user_id,
            password_version=0,
            code=pyotp.TOTP(enrolment.secret).now(),
            context=CONTEXT,
        )
        entry = (enrolment.secret, list(codes))
        per_user[user_id] = entry
        second_factor = pyotp.TOTP(enrolment.secret).now()
    else:
        second_factor = entry[1].pop()

    outcome = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.pending_token is not None
    issued, _ = complete_second_factor(
        session_factory,
        settings,
        pending_token=outcome.pending_token,
        code=second_factor,
        context=CONTEXT,
    )
    return issued


@pytest.fixture
def session_factory():
    """SQLite in-memory 只够跑这一层的逻辑分支。

    ⚠️ **迁移与 DDL 仍然必须对着真 MySQL 验**（见 test_migrations.py）——
    SQLite 的 DDL 与 MySQL 差得远，在这里跑通证明不了生产上跑得通。
    """
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


def make_user(session_factory, *, email: str = "admin@example.com", **overrides) -> User:
    now = utc_now()
    with session_factory() as session:
        user = User(
            email=email,
            password_hash=hash_password(PASSWORD),
            created_at=now,
            updated_at=now,
            **{"role": UserRole.ADMIN, "status": UserStatus.ACTIVE, **overrides},
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        session.expunge(user)
        return user


def audit_actions(session_factory) -> list[AuditAction]:
    with session_factory() as session:
        return list(session.execute(select(AuditLog.action).order_by(AuditLog.id)).scalars())


# --- 正常路径 -----------------------------------------------------------------


def test_an_admin_without_2fa_is_sent_to_enrol(session_factory, settings: Settings) -> None:
    """⚠️ spec §54：ADMIN 的 2FA 是**强制**的，所以密码对只换来一张 pending 令牌。"""
    make_user(session_factory)
    outcome = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.stage == STAGE_ENROL_2FA
    assert outcome.issued is None
    assert audit_actions(session_factory) == [], "还没登进来，不该有 LOGIN 审计"


def test_a_readonly_admin_without_2fa_is_sent_to_enrol(session_factory, settings: Settings) -> None:
    """设计闸门 #886 v2 §2：只读管理员与 ADMIN 一样强制 2FA，与客户侧的配置无关。"""
    assert settings.customer_2fa_required is False
    make_user(session_factory, role=UserRole.ADMIN_READONLY)
    outcome = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.stage == STAGE_ENROL_2FA
    assert outcome.issued is None
    assert outcome.pending_token is not None
    assert decode_token(settings, outcome.pending_token, expected_type=TOKEN_TYPE_PENDING_2FA)
    assert audit_actions(session_factory) == []


def test_each_login_path_gets_its_own_pending_token_lifetime(
    session_factory, settings: Settings
) -> None:
    """注册那条路径的 pending 令牌更长寿，日常登录那条**没有被顺手一起延长**。

    ⚠️ 这条用例存在的唯一理由是**防止两个签发点把参数传反**（设计闸门 #37）。
    传反了不会有任何东西报错：日常登录变成 10 分钟窗口（无谓放宽），首次注册
    变回 2 分钟（真人做不完）—— 两边都只在很久以后、以「偶尔登不进」的形式
    暴露出来。`test_config.py` 只能证明两个默认值不同，证明不了它们接对了地方。
    """

    def pending_lifetime(outcome) -> int:
        assert outcome.pending_token is not None
        payload = decode_token(
            settings, outcome.pending_token, expected_type=TOKEN_TYPE_PENDING_2FA
        )
        return payload["exp"] - payload["iat"]

    user = make_user(session_factory)

    # 1) 还没注册 2FA 的 ADMIN —— 要扫码 + 抄 10 个恢复码。
    enrol = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert enrol.stage == STAGE_ENROL_2FA
    assert pending_lifetime(enrol) == settings.enrolment_pending_token_ttl_seconds

    # 2) 注册完之后再登录 —— 只需输 6 位数。
    sign_in(session_factory, settings, user_id=user.id)
    totp = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert totp.stage == STAGE_TOTP_REQUIRED
    assert pending_lifetime(totp) == settings.pending_token_ttl_seconds

    # 绝对值也钉一下：两个都跟着同一个配置项走的话，上面两条断言会同时为真。
    assert pending_lifetime(enrol) == 600
    assert pending_lifetime(totp) == 120


def test_login_issues_a_session_and_audits_it(session_factory, settings: Settings) -> None:
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    payload = decode_token(settings, issued.access_token, expected_type=TOKEN_TYPE_ACCESS)
    assert payload["role"] == "ADMIN"
    assert AuditAction.LOGIN in audit_actions(session_factory)


def test_a_customer_without_2fa_login_is_committed(session_factory, settings: Settings) -> None:
    """客户、未启用 2FA 的那条分支直接签发：令牌行、LOGIN 审计与失败计数清零都必须落库。

    ⚠️ 这条分支曾经漏了 commit：令牌照常返回，整笔写入随会话关闭回滚，刷新必然失败
    （AIH-TASK-088 run `d56365f0` 的并发用例暴露）。
    """
    user = make_user(
        session_factory, email="customer@example.com", role=UserRole.CUSTOMER, failed_login_count=2
    )
    outcome = authenticate(
        session_factory, settings, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.issued is not None

    with session_factory() as session:
        rows = list(session.execute(select(RefreshToken)).scalars())
        stored = session.get(User, user.id)
        assert stored is not None
        assert [row.token_hash for row in rows] == [
            hash_refresh_token(outcome.issued.refresh_token)
        ]
        assert (stored.failed_login_count, stored.last_login_at is not None) == (0, True)
    assert audit_actions(session_factory) == [AuditAction.LOGIN]

    rotated = refresh_session(
        session_factory, settings, raw_token=outcome.issued.refresh_token, context=CONTEXT
    )
    assert rotated.refresh_token != outcome.issued.refresh_token


def test_email_matching_is_case_insensitive(session_factory, settings: Settings) -> None:
    """⚠️ `Admin@x.com` 建的账号必须能用 `admin@x.com` 登录。

    不做归一化的话，用户会遇到「密码明明对却登不进去」，而且没有任何线索。
    """
    make_user(session_factory, email="admin@example.com")
    outcome = authenticate(
        session_factory, settings, email="ADMIN@Example.COM", password=PASSWORD, context=CONTEXT
    )
    # 匹配上了就会进第二因子那一步；匹配不上会抛 InvalidCredentials。
    assert outcome.stage == STAGE_ENROL_2FA


# --- 用户枚举 -----------------------------------------------------------------


def test_unknown_email_and_wrong_password_are_indistinguishable(
    session_factory, settings: Settings
) -> None:
    """三种失败共用同一个码与同一句文案（锁定那条见下）。"""
    make_user(session_factory)
    with pytest.raises(InvalidCredentials) as unknown:
        authenticate(
            session_factory,
            settings,
            email="nobody@example.com",
            password=PASSWORD,
            context=CONTEXT,
        )
    with pytest.raises(InvalidCredentials) as wrong:
        authenticate(
            session_factory,
            settings,
            email="admin@example.com",
            password="wrong-one",
            context=CONTEXT,
        )
    assert unknown.value.code == wrong.value.code
    assert unknown.value.message == wrong.value.message


def test_a_failed_login_for_an_unknown_email_is_still_audited(
    session_factory, settings: Settings
) -> None:
    """⚠️ 这一条恰恰最该记：有人在猜不存在的账号，是爆破的早期信号。"""
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory,
            settings,
            email="nobody@example.com",
            password=PASSWORD,
            context=CONTEXT,
        )
    assert audit_actions(session_factory) == [AuditAction.LOGIN_FAILED]


# --- 锁定 ---------------------------------------------------------------------


def test_repeated_failures_lock_the_account(session_factory, settings: Settings) -> None:
    make_user(session_factory)
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            authenticate(
                session_factory,
                settings,
                email="admin@example.com",
                password="wrong",
                context=CONTEXT,
            )
    # 锁定后即使密码正确也拒绝。
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
        )


def test_a_locked_account_is_indistinguishable_from_a_wrong_password(
    session_factory, settings: Settings
) -> None:
    """⚠️ 刻意不返回 423 Locked。

    那个状态码等于告诉对方「这个邮箱存在，而且我正在被爆破」。
    """
    make_user(session_factory)
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            authenticate(
                session_factory,
                settings,
                email="admin@example.com",
                password="wrong",
                context=CONTEXT,
            )
    with pytest.raises(InvalidCredentials) as locked:
        authenticate(
            session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
        )
    assert locked.value.http_status == 401
    assert "lock" not in locked.value.message.lower()


def test_failures_are_not_cumulative_across_a_success(session_factory, settings: Settings) -> None:
    """⚠️ 「连续失败」才锁定。

    成功时不清零的话，历史失败会永久累积，管理员会在一次次正常登录之间
    突然被锁 —— 而看起来像随机故障。
    """
    user = make_user(session_factory)
    for _ in range(settings.login_max_failures - 1):
        with pytest.raises(InvalidCredentials):
            authenticate(
                session_factory,
                settings,
                email="admin@example.com",
                password="wrong",
                context=CONTEXT,
            )
    sign_in(session_factory, settings, user_id=user.id)
    # 再错一次不应该锁定。
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password="wrong", context=CONTEXT
        )
    sign_in(session_factory, settings, user_id=user.id)


def test_an_expired_lock_resets_the_counter_before_judging(
    session_factory, settings: Settings
) -> None:
    """⚠️ 不清零的话，锁一解开、下一次失败立刻又达阈值，实际锁定时长变成无限。"""
    user = make_user(session_factory)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        stored.failed_login_count = settings.login_max_failures
        stored.locked_until = utc_now() - dt.timedelta(seconds=1)
        session.commit()

    # 锁已过期：这一次应该被正常判定（密码对 → 进第二因子那一步）。
    sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.failed_login_count == 0
        assert stored.locked_until is None


def test_an_expired_lock_does_not_immediately_relock_on_the_next_failure(
    session_factory, settings: Settings
) -> None:
    """⚠️ 变异测试补的用例。

    上一条断言的是「**成功**登录后计数为 0」—— 而成功路径本来就会清零，所以
    把 `_clear_lock_if_expired` 里的清零删掉，那条用例照样绿。真正要证明的是：
    锁到期之后再失败一次，**不能立刻又达到阈值**，否则实际锁定时长变成无限。
    """
    user = make_user(session_factory)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        stored.failed_login_count = settings.login_max_failures
        stored.locked_until = utc_now() - dt.timedelta(seconds=1)
        session.commit()

    # 锁已到期：这一次失败应该从 0 重新数起，所以计数落在 1。
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password="wrong", context=CONTEXT
        )
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.failed_login_count == 1
        assert stored.locked_until is None, "一次失败不该重新锁定"


def test_a_failed_attempt_still_counts_when_the_lock_had_just_expired(
    session_factory, settings: Settings
) -> None:
    """锁到期的清零与失败计数的递增走**两个不同的事务**，两者都必须落地。

    只落其中一个的话：只落清零 = 计数永远回不去阈值（爆破无限重试）；
    只落递增 = 锁定时长变成无限。
    """
    user = make_user(session_factory)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        stored.failed_login_count = 2
        stored.locked_until = utc_now() - dt.timedelta(seconds=1)
        session.commit()

    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password="wrong", context=CONTEXT
        )
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        # 清零（2 → 0）与递增（0 → 1）都发生了。
        assert stored.failed_login_count == 1


def _drive_to_lockout(session_factory, settings: Settings) -> None:
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            authenticate(
                session_factory,
                settings,
                email="admin@example.com",
                password="wrong",
                context=CONTEXT,
            )


def _expire_lock(session_factory, user_id: int) -> None:
    with session_factory() as session:
        stored = session.get(User, user_id)
        assert stored is not None
        stored.locked_until = utc_now() - dt.timedelta(seconds=1)
        session.commit()


def test_lockouts_escalate_and_then_cap(session_factory, settings: Settings) -> None:
    """⚠️ 固定时长的锁定挡不住长期爆破。

    每一轮都锁同样的 15 分钟，攻击者每过 15 分钟就白拿一轮 5 次猜测，**永远不会
    被真正挡住**。设计 v5 因此要求 15 → 30 → 60 递增、封顶 60。
    第一版实现成了固定时长（实现闸门判为阻断项）。
    """
    user = make_user(session_factory)
    expected = [
        settings.login_lockout_seconds,
        settings.login_lockout_seconds * 2,
        settings.login_lockout_seconds * 4,
        settings.login_lockout_seconds * 4,  # 封顶：第四轮不再翻倍
    ]

    for round_index, seconds in enumerate(expected, start=1):
        _drive_to_lockout(session_factory, settings)
        with session_factory() as session:
            stored = session.get(User, user.id)
            assert stored is not None
            assert stored.locked_until is not None
            actual = (stored.locked_until - utc_now()).total_seconds()
            # 允许几秒执行时间的偏差。
            assert abs(actual - seconds) < 30, (
                f"round {round_index}: {actual}s, expected {seconds}s"
            )
        _expire_lock(session_factory, user.id)


def test_an_expired_lock_does_not_reset_the_escalation_level(
    session_factory, settings: Settings
) -> None:
    """⚠️ 这条是递增策略的命门。

    锁到期会清 `failed_login_count`（否则锁定时长变成无限），但**绝不能**清
    `lockout_level` —— 清了的话每一轮都从 15 分钟重新开始，递增等于没有。
    """
    user = make_user(session_factory)
    _drive_to_lockout(session_factory, settings)
    _expire_lock(session_factory, user.id)

    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.lockout_level == 1

    # 锁到期后再失败一次：计数从 0 重新数起，但档位还在。
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password="wrong", context=CONTEXT
        )
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.failed_login_count == 1
        assert stored.lockout_level == 1, "锁到期不算「确实是本人」，档位必须留着"


def test_a_successful_login_resets_the_escalation_level(
    session_factory, settings: Settings
) -> None:
    """只有完整认证成功才是「确实是本人在用」的证据。"""
    user = make_user(session_factory)
    _drive_to_lockout(session_factory, settings)
    _expire_lock(session_factory, user.id)

    sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.lockout_level == 0
        assert stored.failed_login_count == 0
        assert stored.locked_until is None


def test_an_unknown_email_still_costs_a_hash_verification(
    session_factory, settings: Settings, monkeypatch
) -> None:
    """⚠️ 变异测试补的用例：原先没有任何断言盯着这条控制。

    用户不存在时如果跳过哈希校验，「存在的慢、不存在的快」本身就是一条
    用户枚举通道 —— 而且它**不会让任何用例变红**。
    """
    calls: list[int] = []
    monkeypatch.setattr("app.services.auth.spend_dummy_verification", lambda: calls.append(1))
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory,
            settings,
            email="nobody@example.com",
            password=PASSWORD,
            context=CONTEXT,
        )
    assert calls, "a missing account must cost the same as a wrong password"


@pytest.mark.skipif(
    not os.environ.get("BILLING_TEST_DATABASE_URL"),
    reason="BILLING_TEST_DATABASE_URL is not set; concurrency needs a real database",
)
def test_concurrent_refresh_lets_exactly_one_through(tmp_path) -> None:
    """⚠️ 变异测试补的用例：把条件更新的判定改成恒真，原先没有任何用例变红。

    两个请求同时拿着同一个刷新令牌进来（重试、双标签页、或攻击者与真用户
    同时用）。**判定必须来自 UPDATE 的受影响行数**，先 SELECT 再 UPDATE 的话，
    两边都会读到 `used_at IS NULL`，于是同一个令牌换出两条会话。

    ⚠️ **这条必须跑在真 MySQL 上。**内存 SQLite 要么每连接一个独立的库、要么
    （用 StaticPool）所有会话共用一条连接 —— 后者意味着两个「并发」事务其实是
    同一个事务，根本模拟不出竞态。第一版就是这么写的，结果两边都被判成重放，
    而那个失败与被测代码无关。
    """
    import threading

    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(os.urandom(32)).decode()}\n", encoding="utf-8")
    local_settings = Settings(jwt_secret_file=str(key), master_key_file=str(master))

    # ⚠️ **用一个独立的库**，不要和迁移用例共用。
    # 第一版共用了：这里的 `drop_all` 把表删掉，而 `alembic_version` 仍停在
    # 最新版，于是 test_migrations 的 downgrade 报 "Unknown table"。
    # 两个用例各自都对，凑在一个库里就互相踩。
    from sqlalchemy.engine import make_url

    base_url = make_url(os.environ["BILLING_TEST_DATABASE_URL"])
    admin_engine = create_engine(base_url.set(database=""), isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS `{base_url.database}_concurrency`")
    admin_engine.dispose()

    engine = create_engine(base_url.set(database=f"{base_url.database}_concurrency"), pool_size=5)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)

    now = utc_now()
    with factory() as session:
        session.add(
            User(
                email="admin@example.com",
                password_hash=hash_password(PASSWORD),
                role=UserRole.ADMIN,
                status=UserStatus.ACTIVE,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

    with factory() as session:
        the_user = session.execute(select(User)).scalar_one()
        user_id = the_user.id
    issued = sign_in(factory, local_settings, user_id=user_id)

    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def attempt() -> None:
        barrier.wait()
        try:
            refresh_session(
                factory, local_settings, raw_token=issued.refresh_token, context=CONTEXT
            )
            outcomes.append("ok")
        except Exception:  # noqa: BLE001 - 这里只关心成功还是失败
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("ok") == 1, f"exactly one rotation may win, got {outcomes}"

    # ⚠️ 「恰好一个成功」**不够**。实现闸门指出的正是这一点：第一版竞争失败那支
    # 只 rollback 抛错、不吊销家族，于是赢的那一方（可能是攻击者）拿到有效的新
    # 令牌而会话继续可用 —— 而上面那条断言照样绿。
    #
    # 竞争失败就是重放，整个家族必须已被吊销。
    with factory() as session:
        rows = list(session.execute(select(RefreshToken)).scalars())
        assert rows
        assert all(row.revoked_at is not None for row in rows), (
            "losing the race is a replay: the whole family must be revoked"
        )
        actions = list(session.execute(select(AuditLog.action)).scalars())
        assert AuditAction.TOKEN_REUSED in actions

    # 不给后面的迁移用例留下表。
    Base.metadata.drop_all(engine)


def test_a_disabled_account_cannot_log_in(session_factory, settings: Settings) -> None:
    make_user(session_factory, status=UserStatus.DISABLED)
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
        )


# --- 刷新与重放 ---------------------------------------------------------------


def test_refresh_rotates_the_token(session_factory, settings: Settings) -> None:
    user = make_user(session_factory)
    first = sign_in(session_factory, settings, user_id=user.id)
    second = refresh_session(
        session_factory, settings, raw_token=first.refresh_token, context=CONTEXT
    )
    assert second.refresh_token != first.refresh_token


def test_reusing_a_refresh_token_revokes_the_whole_family(
    session_factory, settings: Settings
) -> None:
    """⚠️ 这是令牌被盗的处置。

    攻击者用了偷来的令牌之后，真用户下一次刷新会撞上「已使用」，整条链被吊销、
    双方都被踢出去。代价是真用户要重新登录 —— 远好过两边共用一个会话而谁都
    不知道。
    """
    user = make_user(session_factory)
    first = sign_in(session_factory, settings, user_id=user.id)
    refresh_session(session_factory, settings, raw_token=first.refresh_token, context=CONTEXT)

    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token=first.refresh_token, context=CONTEXT)

    with session_factory() as session:
        rows = list(session.execute(select(RefreshToken)).scalars())
        assert rows, "the family should still exist, just revoked"
        assert all(row.revoked_at is not None for row in rows)
    assert AuditAction.TOKEN_REUSED in audit_actions(session_factory)


def test_an_unknown_refresh_token_is_refused(session_factory, settings: Settings) -> None:
    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token="never-issued", context=CONTEXT)


def test_an_expired_refresh_token_is_refused(session_factory, settings: Settings) -> None:
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        row = session.execute(select(RefreshToken)).scalar_one()
        row.expires_at = utc_now() - dt.timedelta(seconds=1)
        session.commit()
    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token=issued.refresh_token, context=CONTEXT)


def test_the_enrolment_cache_dies_with_its_session_factory(settings: Settings) -> None:
    """`sign_in` 记住的密钥与恢复码，**绝不能被下一个 session factory 捡到**。

    ⚠️ 这一条钉的是测试基建自己的一个缺陷，不是产品代码：缓存原本按
    `id(session_factory)` 索引，而 `id()` 是内存地址、对象回收后会被复用 ——
    下一个用例的新工厂落在同一个地址上，就会拿到**上一个库**的恢复码，在自己
    那个（没有 2FA 行的）库里炸成 `TwoFactorNotEnrolled`。

    它只在地址恰好复用时发作，所以表现为**随机某个用例变红**（CI 上连续两轮
    撞在不同用例上，本地一次没撞过）。这里不去赌地址复用，而是直接断言那条
    让复用变得无害的性质：条目随工厂一起消失。

    ⚠️ 比的是**相对基线的增减**，不是绝对条数：`_ENROLLED` 是模块级的，前面的
    用例（CI 上还有带 MySQL 的那条）留下的工厂可能还没被回收，按绝对条数断言
    会在 CI 上偶发 `assert 2 == 1`（AIH-TASK-020 的 run 与收尾 PR 各撞一次）。
    """
    gc.collect()
    baseline = len(_ENROLLED)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    user = make_user(factory)
    sign_in(factory, settings, user_id=user.id)
    assert len(_ENROLLED) == baseline + 1

    del factory
    gc.collect()

    assert len(_ENROLLED) == baseline


def test_an_idle_refresh_token_is_refused(session_factory, settings: Settings) -> None:
    """闲置上限与绝对上限是两条独立的线；只有绝对上限的话，一个被偷走的令牌
    可以安静地躺 11 个小时再用。"""
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        row = session.execute(select(RefreshToken)).scalar_one()
        row.issued_at = utc_now() - dt.timedelta(seconds=settings.refresh_token_idle_seconds + 60)
        session.commit()
    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token=issued.refresh_token, context=CONTEXT)


def test_logout_revokes_the_family_and_is_idempotent(session_factory, settings: Settings) -> None:
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    logout(session_factory, raw_token=issued.refresh_token, context=CONTEXT)
    # 再登出一次仍然不报错 —— 失败的登出没有任何有用语义。
    logout(session_factory, raw_token=issued.refresh_token, context=CONTEXT)
    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token=issued.refresh_token, context=CONTEXT)
    assert AuditAction.LOGOUT in audit_actions(session_factory)


def test_refresh_is_refused_once_the_account_is_disabled(
    session_factory, settings: Settings
) -> None:
    """⚠️ 停用账号必须立刻切断续期，否则一次停用要等刷新令牌自然过期才生效。"""
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        stored.status = UserStatus.DISABLED
        session.commit()
    with pytest.raises(TokenReused):
        refresh_session(session_factory, settings, raw_token=issued.refresh_token, context=CONTEXT)


# --- 审计内容 -----------------------------------------------------------------


def test_audit_rows_never_contain_credentials(session_factory, settings: Settings) -> None:
    """⚠️ before/after 是自由 JSON，最容易被人塞进整个请求体。审计表长期保留。"""
    user = make_user(session_factory)
    issued = sign_in(session_factory, settings, user_id=user.id)
    with session_factory() as session:
        blob = " ".join(
            f"{row.before_state} {row.after_state} {row.reason}"
            for row in session.execute(select(AuditLog)).scalars()
        )
    assert PASSWORD not in blob
    assert issued.refresh_token not in blob
    assert issued.access_token not in blob
    assert "$argon2" not in blob


def test_an_invited_customer_cannot_log_in_even_with_the_right_password(
    session_factory, settings: Settings
) -> None:
    """`INVITED` 被登录拒绝（设计闸门 #368 v10 §2「登录流程的改动」与任务勘误）。

    ⚠️ 用的是**正确密码**、客户未启用 2FA：把判断改回 `is DISABLED`，这一步就直接签发
    会话、用例变红。对外与密码错一样是 `INVALID_CREDENTIALS`，审计 reason `NOT_ACTIVE`。
    """
    make_user(
        session_factory,
        email="customer@example.com",
        role=UserRole.CUSTOMER,
        status=UserStatus.INVITED,
    )
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory,
            settings,
            email="customer@example.com",
            password=PASSWORD,
            context=CONTEXT,
        )

    with session_factory() as session:
        rows = list(session.execute(select(AuditLog)).scalars())
        assert [(row.action, row.reason, row.actor_role) for row in rows] == [
            (AuditAction.LOGIN_FAILED, "NOT_ACTIVE", "CUSTOMER")
        ]
        assert list(session.execute(select(RefreshToken)).scalars()) == []


def test_a_disabled_account_still_audits_disabled(session_factory, settings: Settings) -> None:
    """`DISABLED` 的行为不变：reason 仍是 `DISABLED`，不并进 `NOT_ACTIVE`。"""
    make_user(session_factory, status=UserStatus.DISABLED)
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
        )
    with session_factory() as session:
        reasons = list(session.execute(select(AuditLog.reason)).scalars())
    assert reasons == ["DISABLED"]


def test_a_locked_invited_customer_is_audited_as_locked(
    session_factory, settings: Settings
) -> None:
    """同时处于锁定时沿用现有优先级：reason 记 `LOCKED`。"""
    make_user(
        session_factory,
        email="customer@example.com",
        role=UserRole.CUSTOMER,
        status=UserStatus.INVITED,
        locked_until=utc_now() + dt.timedelta(minutes=5),
    )
    with pytest.raises(InvalidCredentials):
        authenticate(
            session_factory,
            settings,
            email="customer@example.com",
            password=PASSWORD,
            context=CONTEXT,
        )
    with session_factory() as session:
        reasons = list(session.execute(select(AuditLog.reason)).scalars())
    assert reasons == ["LOCKED"]


def _set_status(session_factory, user_id: int, status: UserStatus) -> None:
    with session_factory() as session:
        stored = session.get(User, user_id)
        assert stored is not None
        stored.status = status
        session.commit()


def test_an_invited_customer_cannot_complete_the_second_factor(
    session_factory, settings: Settings
) -> None:
    """拿到 pending 令牌之后变成 `INVITED`，第二步被拒、不写审计、不发会话（任务勘误）。

    ⚠️ 提交的是**有效的恢复码**：把判断改回 `is DISABLED`，这一步就签发会话、用例变红。
    """
    user = make_user(session_factory, email="customer@example.com", role=UserRole.CUSTOMER)
    enrolment = start_enrolment(session_factory, settings, user_id=user.id, password_version=0)
    codes = confirm_enrolment(
        session_factory,
        settings,
        user_id=user.id,
        password_version=0,
        code=pyotp.TOTP(enrolment.secret).now(),
        context=CONTEXT,
    )
    outcome = authenticate(
        session_factory, settings, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.stage == STAGE_TOTP_REQUIRED
    assert outcome.pending_token is not None
    before = audit_actions(session_factory)

    _set_status(session_factory, user.id, UserStatus.INVITED)
    with pytest.raises(InvalidCredentials):
        complete_second_factor(
            session_factory,
            settings,
            pending_token=outcome.pending_token,
            code=codes[0],
            context=CONTEXT,
        )

    assert audit_actions(session_factory) == before
    with session_factory() as session:
        assert list(session.execute(select(RefreshToken)).scalars()) == []


def test_an_invited_customer_cannot_refresh(session_factory, settings: Settings) -> None:
    """持有刷新令牌之后变成 `INVITED`：回滚、`TOKEN_REUSED`、不写审计（任务勘误）。

    ⚠️ 令牌本身完全可用：把判断改回 `is DISABLED`，这一步就轮换成功、用例变红。
    """
    user = make_user(session_factory, email="customer@example.com", role=UserRole.CUSTOMER)
    outcome = authenticate(
        session_factory, settings, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.issued is not None
    before = audit_actions(session_factory)

    _set_status(session_factory, user.id, UserStatus.INVITED)
    with pytest.raises(TokenReused):
        refresh_session(
            session_factory, settings, raw_token=outcome.issued.refresh_token, context=CONTEXT
        )

    assert audit_actions(session_factory) == before
    with session_factory() as session:
        rows = list(session.execute(select(RefreshToken)).scalars())
        # 回滚：旧行没被标成已用、没被吊销，也没有插入新行。
        assert [(row.used_at, row.revoked_at) for row in rows] == [(None, None)]


@pytest.mark.parametrize("required", [False, True])
def test_customer_2fa_required_decides_the_customer_login_stage(
    session_factory, settings: Settings, required: bool
) -> None:
    """`customer_2fa_required`：True 时未注册 2FA 的客户与 ADMIN 一样拿到 `ENROL_2FA`
    （pending 令牌寿命同 ADMIN 注册路径）；False 时直接签发会话。"""
    local = settings.model_copy(update={"customer_2fa_required": required})
    make_user(session_factory, email="customer@example.com", role=UserRole.CUSTOMER)
    outcome = authenticate(
        session_factory, local, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )

    if not required:
        assert (outcome.stage, outcome.pending_token) == (None, None)
        assert outcome.issued is not None
        assert audit_actions(session_factory) == [AuditAction.LOGIN]
        return

    assert outcome.stage == STAGE_ENROL_2FA
    assert outcome.issued is None
    assert outcome.pending_token is not None
    payload = decode_token(local, outcome.pending_token, expected_type=TOKEN_TYPE_PENDING_2FA)
    assert payload["exp"] - payload["iat"] == local.enrolment_pending_token_ttl_seconds
    assert audit_actions(session_factory) == []
    with session_factory() as session:
        assert list(session.execute(select(RefreshToken)).scalars()) == []


def test_customer_2fa_required_does_not_skip_a_confirmed_enrolment(
    session_factory, settings: Settings
) -> None:
    """已注册 2FA 的客户在强制开启时仍走 `TOTP_REQUIRED`，不会被送回去重新注册。"""
    local = settings.model_copy(update={"customer_2fa_required": True})
    user = make_user(session_factory, email="customer@example.com", role=UserRole.CUSTOMER)
    enrolment = start_enrolment(session_factory, local, user_id=user.id, password_version=0)
    confirm_enrolment(
        session_factory,
        local,
        user_id=user.id,
        password_version=0,
        code=pyotp.TOTP(enrolment.secret).now(),
        context=CONTEXT,
    )
    outcome = authenticate(
        session_factory, local, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.stage == STAGE_TOTP_REQUIRED


@pytest.mark.parametrize("account_status", list(AccountStatus))
def test_login_ignores_the_tenant_account_status(
    session_factory, settings: Settings, account_status: AccountStatus
) -> None:
    """登录**不看**租户 `account_status`：四种状态都能登录，只读限制在写接口那一层。"""
    with session_factory() as session:
        tenant = tenancy.create_tenant(
            session, company_name="Example Sdn Bhd", email="contact@example.com", now=utc_now()
        )
        tenant.account_status = account_status
        session.commit()
        tenant_id = tenant.id
    make_user(
        session_factory,
        email="customer@example.com",
        role=UserRole.CUSTOMER,
        tenant_id=tenant_id,
    )
    outcome = authenticate(
        session_factory, settings, email="customer@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.issued is not None


def test_a_correct_password_alone_does_not_reset_the_lockout_counter(
    session_factory, settings: Settings
) -> None:
    """⚠️ **T0.8b 的核心安全规则。**

    清零的触发点必须是「令牌真的发出去了」，不是「密码这一步过了」。
    放在密码那一步的话，知道密码但不知道验证码的人可以**无限次猜 TOTP** ——
    每猜一次都先用正确密码把计数清掉。
    """
    user = make_user(session_factory)
    # 先注册并确认 2FA，让登录停在第二因子那一步。
    enrolment = start_enrolment(session_factory, settings, user_id=user.id, password_version=0)
    confirm_enrolment(
        session_factory,
        settings,
        user_id=user.id,
        password_version=0,
        code=pyotp.TOTP(enrolment.secret).now(),
        context=CONTEXT,
    )

    for _ in range(settings.login_max_failures - 1):
        with pytest.raises(InvalidCredentials):
            authenticate(
                session_factory,
                settings,
                email="admin@example.com",
                password="wrong",
                context=CONTEXT,
            )

    # 密码正确，但停在 TOTP 那一步 —— 计数**不能**被清零。
    outcome = authenticate(
        session_factory, settings, email="admin@example.com", password=PASSWORD, context=CONTEXT
    )
    assert outcome.issued is None
    with session_factory() as session:
        stored = session.get(User, user.id)
        assert stored is not None
        assert stored.failed_login_count == settings.login_max_failures - 1, (
            "密码正确不算认证成功，计数不能清零"
        )
