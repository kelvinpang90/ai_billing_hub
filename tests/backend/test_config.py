"""Settings 的取值约束（spec §53、设计闸门 #37）。

配置项的失败方式是**静默**的：一个越界的值不会报错，只会让某条路径行为怪异。
所以能靠类型系统挡住的，就不要靠「记得别设错」。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError

from app.core.config import Settings

AI_DURATION_FIELDS = (
    "ai_provider_timeout_seconds",
    "ai_request_deadline_seconds",
    "ai_db_pool_timeout_seconds",
    "ai_db_connect_timeout_seconds",
    "ai_db_rw_timeout_seconds",
)


def test_the_ai_settings_default_to_the_approved_design_values() -> None:
    settings = Settings()

    assert settings.ai_anthropic_key_file == "/run/secrets/billing_anthropic_key"
    assert tuple(getattr(settings, field) for field in AI_DURATION_FIELDS) == (
        60.0,
        75.0,
        2.0,
        2.0,
        5.0,
    )
    assert all(isinstance(getattr(settings, field), float) for field in AI_DURATION_FIELDS)
    assert (
        settings.ai_db_threads,
        settings.ai_db_queue_max,
        settings.ai_max_request_bytes,
        settings.ai_max_output_tokens,
        settings.ai_held_buffer_max,
        settings.ai_held_retry_seconds,
        settings.ai_pending_alert_seconds,
    ) == (10, 20, 65_536, 4_000, 1_000, 30, 900)


def test_the_ai_settings_reject_invalid_limits_and_infeasible_deadlines() -> None:
    for field in (
        *AI_DURATION_FIELDS,
        "ai_db_threads",
        "ai_db_queue_max",
        "ai_max_request_bytes",
        "ai_max_output_tokens",
        "ai_held_buffer_max",
        "ai_held_retry_seconds",
        "ai_pending_alert_seconds",
    ):
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{field: bad})
    with pytest.raises(ValidationError):
        Settings(ai_max_request_bytes=81_921)

    with pytest.raises(ValidationError):
        Settings(ai_request_deadline_seconds=32)
    assert Settings(ai_request_deadline_seconds=33).ai_request_deadline_seconds == 33


AI_STANDARD_FIELDS = (
    "ai_standard_max_request_bytes",
    "ai_standard_max_output_tokens",
    "ai_standard_large_request_bytes",
    "ai_standard_large_request_slots",
    "ai_standard_large_request_wait_seconds",
)


def test_the_ai_standard_settings_default_to_the_approved_design_values() -> None:
    settings = Settings()

    assert tuple(getattr(settings, field) for field in AI_STANDARD_FIELDS) == (
        31_457_280,
        8_192,
        1_048_576,
        2,
        5.0,
    )
    assert isinstance(settings.ai_standard_large_request_wait_seconds, float)


def test_the_ai_standard_settings_must_be_positive() -> None:
    for field in AI_STANDARD_FIELDS:
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{field: bad})


def test_the_ai_standard_settings_have_upper_bounds() -> None:
    assert Settings(ai_standard_max_request_bytes=31_457_280).ai_standard_max_request_bytes == (
        31_457_280
    )
    with pytest.raises(ValidationError):
        Settings(ai_standard_max_request_bytes=31_457_281)

    wait = Settings(ai_standard_large_request_wait_seconds=5).ai_standard_large_request_wait_seconds
    assert wait == 5.0
    with pytest.raises(ValidationError):
        Settings(ai_standard_large_request_wait_seconds=5.01)


def test_the_large_request_threshold_must_not_exceed_the_body_limit() -> None:
    fits = Settings(
        ai_standard_max_request_bytes=2_000_000, ai_standard_large_request_bytes=2_000_000
    )
    assert fits.ai_standard_large_request_bytes == 2_000_000
    with pytest.raises(ValidationError):
        Settings(ai_standard_max_request_bytes=2_000_000, ai_standard_large_request_bytes=2_000_001)
    # 只调小上限、阈值留默认值时同样挡住。
    with pytest.raises(ValidationError):
        Settings(ai_standard_max_request_bytes=1_048_575)


def test_the_slot_wait_does_not_raise_the_ai_deadline_lower_bound() -> None:
    # 名额等待不算进鉴权与写入时限推出的下限（剩余时间不够在运行时处理）。
    assert (
        Settings(
            ai_request_deadline_seconds=33, ai_standard_large_request_wait_seconds=5
        ).ai_request_deadline_seconds
        == 33
    )


AI_TRANSCRIPTION_LIMITS = (
    "ai_transcription_max_request_bytes",
    "ai_transcription_max_audio_seconds",
)


def test_the_ai_transcription_settings_default_to_the_approved_design_values() -> None:
    settings = Settings()

    # 空串 = 未配置（设计闸门 #927 v3 §2.8）。
    assert settings.ai_openai_key_file == ""
    assert settings.ai_transcription_max_request_bytes == 17_825_792
    assert settings.ai_transcription_max_audio_seconds == 300


def test_the_ai_transcription_limits_must_be_positive() -> None:
    for field in AI_TRANSCRIPTION_LIMITS:
        assert getattr(Settings(**{field: 1}), field) == 1
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{field: bad})


def test_the_ai_transcription_limits_have_upper_bounds() -> None:
    assert (
        Settings(ai_transcription_max_request_bytes=17_825_792).ai_transcription_max_request_bytes
        == 17_825_792
    )
    with pytest.raises(ValidationError):
        Settings(ai_transcription_max_request_bytes=17_825_793)

    assert (
        Settings(ai_transcription_max_audio_seconds=1_500).ai_transcription_max_audio_seconds
        == 1_500
    )
    with pytest.raises(ValidationError):
        Settings(ai_transcription_max_audio_seconds=1_501)


def test_the_ai_transcription_settings_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_AI_OPENAI_KEY_FILE", "/run/secrets/billing_openai_key")
    monkeypatch.setenv("BILLING_AI_TRANSCRIPTION_MAX_REQUEST_BYTES", "1000000")
    monkeypatch.setenv("BILLING_AI_TRANSCRIPTION_MAX_AUDIO_SECONDS", "600")

    settings = Settings()
    assert settings.ai_openai_key_file == "/run/secrets/billing_openai_key"
    assert settings.ai_transcription_max_request_bytes == 1_000_000
    assert settings.ai_transcription_max_audio_seconds == 600


def test_the_ai_pending_alert_threshold_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_AI_PENDING_ALERT_SECONDS", "123")

    assert Settings().ai_pending_alert_seconds == 123


def test_the_ai_deadline_lower_bound_tracks_database_timeouts() -> None:
    database_timeouts = {
        "ai_db_pool_timeout_seconds": 1,
        "ai_db_connect_timeout_seconds": 1,
        "ai_db_rw_timeout_seconds": 1,
    }
    assert (
        Settings(ai_request_deadline_seconds=11, **database_timeouts).ai_request_deadline_seconds
        == 11
    )
    with pytest.raises(ValidationError):
        Settings(ai_request_deadline_seconds=10, **database_timeouts)

    database_timeouts["ai_db_rw_timeout_seconds"] = 10
    assert (
        Settings(ai_request_deadline_seconds=47, **database_timeouts).ai_request_deadline_seconds
        == 47
    )
    with pytest.raises(ValidationError):
        Settings(ai_request_deadline_seconds=46, **database_timeouts)


def test_pending_token_ttls_must_be_positive(tmp_path) -> None:
    """非正值**必须让进程起不来**，不能签出一张立即过期的令牌。

    ⚠️ 这条挡的是一种「配置对了一半」的故障：TTL 设成 0 或负数时，pending 令牌
    签发即过期，于是 ADMIN 永远走不完 spec §54 强制的 2FA 注册 —— **全部新管理员
    被锁在门外**，而症状是「密码明明对却一直说令牌无效」，指不回配置。

    宁可起不来，也不要一个「看起来能用、实际谁都登不进」的部署（设计闸门 #37）。
    """
    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")

    for field in ("pending_token_ttl_seconds", "enrolment_pending_token_ttl_seconds"):
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(jwt_secret_file=str(key), **{field: bad})

    # 正数照常通过 —— 少了这一句，上面那组断言在「构造 Settings 本来就会炸」
    # 时也会全绿，测的就不是约束本身了。
    ok = Settings(jwt_secret_file=str(key), pending_token_ttl_seconds=1)
    assert ok.pending_token_ttl_seconds == 1


def test_pending_token_ttl_defaults_differ_by_path() -> None:
    """两条路径的默认值不同，且注册那条更长。

    默认值被拉平的话，「注册路径来不及」这个缺陷会**悄悄回归**：功能全对、
    测试全绿，只有真人第一次注册 2FA 时才发现（设计闸门 #37）。
    """
    settings = Settings()
    assert settings.pending_token_ttl_seconds == 120
    assert settings.enrolment_pending_token_ttl_seconds == 600
    assert settings.enrolment_pending_token_ttl_seconds > settings.pending_token_ttl_seconds


def test_the_new_delivery_settings_reject_non_positive_values() -> None:
    """T0.8d 新增的这几项同样只接受正数。

    ⚠️ 每一项设成 0 或负数都会带来一种「配置对了一半」的故障，而且都不报错：

    - `password_reset_ttl_seconds` = 0 → 令牌签发即过期，**没有人能重置密码**，
      症状是「链接一点开就说失效」
    - `outbox_max_attempts` = 0 → 每一封信第一次失败就进死信，**永不重试**
    - `outbox_retry_base_seconds` = 0 → 退避没有间隔，一个持续故障会把 worker
      变成一台空转的机器
    - `outbox_recovery_batch` = 0 → 周期扫描一行也捡不起来，**恢复机制静默失效**，
      而这正是 Invariant 14 的那一半
    """
    fields = (
        "password_reset_ttl_seconds",
        "outbox_max_attempts",
        "outbox_retry_base_seconds",
        "outbox_recovery_batch",
    )
    for field in fields:
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{field: bad})

    # 正数照常通过 —— 少了这一句，上面那组断言在「构造 Settings 本来就会炸」
    # 时也会全绿。
    ok = Settings(password_reset_ttl_seconds=300, outbox_max_attempts=1)
    assert ok.password_reset_ttl_seconds == 300


# --- 认证配置下界（AIH-TASK-232，设计闸门 #751 v3 §2「配置下界」） --------------------

AUTH_FIELD_LOWER_BOUNDS = {
    "access_token_ttl_seconds": 60,
    "login_max_failures": 3,
    "login_lockout_seconds": 300,
    "auth_rate_limit_burst": 3,
    "auth_rate_limit_per_minute": 3,
}


@pytest.mark.parametrize(("field", "lower"), AUTH_FIELD_LOWER_BOUNDS.items())
def test_the_auth_settings_accept_their_lower_bound_and_reject_one_below(
    field: str, lower: int
) -> None:
    """每一项都只是防误配的下限；默认值与生产现值都远在其上。"""
    assert getattr(Settings(**{field: lower}), field) == lower
    with pytest.raises(ValidationError):
        Settings(**{field: lower - 1})


def test_the_refresh_idle_period_must_outlast_the_access_token_by_a_minute() -> None:
    """闲置期限从刷新令牌签发时刻算：不比访问令牌寿命长出 60 秒，活跃用户也会被登出。"""
    with pytest.raises(ValidationError):
        Settings(access_token_ttl_seconds=600, refresh_token_idle_seconds=659)

    ok = Settings(access_token_ttl_seconds=600, refresh_token_idle_seconds=660)
    assert ok.refresh_token_idle_seconds == 660


def test_the_refresh_lifetime_must_not_be_shorter_than_the_idle_period() -> None:
    """绝对寿命短于闲置期限时，闲置期限永远不起作用。"""
    with pytest.raises(ValidationError):
        Settings(refresh_token_idle_seconds=1_800, refresh_token_ttl_seconds=1_799)

    ok = Settings(refresh_token_idle_seconds=1_800, refresh_token_ttl_seconds=1_800)
    assert ok.refresh_token_ttl_seconds == 1_800


def test_the_reset_interval_must_not_exceed_the_reset_token_lifetime() -> None:
    """被限频时窗口内那封信的链接必须还有效。"""
    with pytest.raises(ValidationError):
        Settings(password_reset_ttl_seconds=600, password_reset_min_interval_seconds=601)

    ok = Settings(password_reset_ttl_seconds=600, password_reset_min_interval_seconds=600)
    assert ok.password_reset_min_interval_seconds == 600


def test_the_reset_interval_stays_between_one_minute_and_one_hour() -> None:
    """令牌寿命设到 3600 以上，只测区间本身。"""
    for bad in (59, 3_601):
        with pytest.raises(ValidationError):
            Settings(password_reset_ttl_seconds=7_200, password_reset_min_interval_seconds=bad)

    for good in (60, 3_600):
        settings = Settings(
            password_reset_ttl_seconds=3_600, password_reset_min_interval_seconds=good
        )
        assert settings.password_reset_min_interval_seconds == good


def test_the_auth_settings_default_to_the_design_values() -> None:
    """默认值（即生产现值）不变，且满足全部下界与跨字段关系。"""
    settings = Settings()

    assert (
        settings.access_token_ttl_seconds,
        settings.refresh_token_idle_seconds,
        settings.refresh_token_ttl_seconds,
        settings.login_max_failures,
        settings.login_lockout_seconds,
        settings.auth_rate_limit_burst,
        settings.auth_rate_limit_per_minute,
        settings.password_reset_min_interval_seconds,
    ) == (600, 1_800, 43_200, 5, 900, 20, 10, 300)


def test_the_reset_interval_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_PASSWORD_RESET_MIN_INTERVAL_SECONDS", "120")

    assert Settings().password_reset_min_interval_seconds == 120


def test_the_smtp_port_must_be_a_real_port() -> None:
    """0 或 70000 连不上任何东西，而现象是「连接超时」—— 指不回配置。"""
    for bad in (0, -1, 65_536):
        with pytest.raises(ValidationError):
            Settings(smtp_port=bad)

    assert Settings(smtp_port=465).smtp_port == 465


def test_the_ingest_batch_limits_default_to_100_events_and_1_mib() -> None:
    """设计闸门 #180 v3 §2：spec §39 的默认 100 条；请求体 1 MiB，与 nginx 集成前缀块相同。"""
    settings = Settings()

    assert settings.ingest_batch_max == 100
    assert settings.ingest_batch_max_bytes == 1024 * 1024


def test_the_ingest_batch_limits_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_INGEST_BATCH_MAX", "10")
    monkeypatch.setenv("BILLING_INGEST_BATCH_MAX_BYTES", "65536")

    settings = Settings()

    assert (settings.ingest_batch_max, settings.ingest_batch_max_bytes) == (10, 65_536)


def test_the_ingest_batch_limits_reject_values_that_disable_the_endpoint() -> None:
    """0 条的上限让每一批都 `BATCH_TOO_LARGE`；小于单条上限 16 KiB 的请求体上限连一个满长的
    元素都装不下。两种都是「端点在、却什么也收不了」，必须让进程起不来。
    """
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(ingest_batch_max=bad)
    for bad in (0, -1, 16 * 1024 - 1):
        with pytest.raises(ValidationError):
            Settings(ingest_batch_max_bytes=bad)

    # 边界值照常通过 —— 少了这一句，上面的断言在「构造 Settings 本来就会炸」时也会全绿。
    ok = Settings(ingest_batch_max=1, ingest_batch_max_bytes=16 * 1024)
    assert (ok.ingest_batch_max, ok.ingest_batch_max_bytes) == (1, 16 * 1024)


def test_the_usage_billing_lease_and_attempt_limit_default_to_120_seconds_and_10() -> None:
    """设计闸门 #181 v2 §2：`BILLING_USAGE_LEASE_SECONDS` 默认 120，`BILLING_USAGE_MAX_ATTEMPTS`
    默认 10。"""
    settings = Settings()

    assert (settings.usage_lease_seconds, settings.usage_max_attempts) == (120, 10)


def test_the_usage_billing_settings_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_USAGE_LEASE_SECONDS", "300")
    monkeypatch.setenv("BILLING_USAGE_MAX_ATTEMPTS", "5")

    settings = Settings()

    assert (settings.usage_lease_seconds, settings.usage_max_attempts) == (300, 5)


def test_the_usage_billing_settings_reject_non_positive_values() -> None:
    """租约 0 让每次认领立刻过期，回收与处理抢同一批事件；上限 0 让第一次失败就 FAILED_FINAL。"""
    for field in ("usage_lease_seconds", "usage_max_attempts"):
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{field: bad})

    ok = Settings(usage_lease_seconds=1, usage_max_attempts=1)
    assert (ok.usage_lease_seconds, ok.usage_max_attempts) == (1, 1)


STATUS_WEBHOOK_FIELDS = (
    "status_webhook_timeout_seconds",
    "status_webhook_retry_base_seconds",
    "status_webhook_retry_cap_seconds",
    "status_webhook_lease_seconds",
    "status_webhook_dispatch_budget_seconds",
)

AI_DELIVERY_FIELDS = (
    "ai_delivery_sweep_seconds",
    "ai_delivery_batch",
    "ai_delivery_lease_seconds",
    "ai_delivery_run_budget_seconds",
)


def test_ai_delivery_settings_default_to_the_approved_design_values() -> None:
    settings = Settings()

    assert settings.ai_ingest_base_url == "http://api:8000"
    assert tuple(getattr(settings, name) for name in AI_DELIVERY_FIELDS) == (10, 20, 60, 45)


def test_ai_delivery_settings_reject_invalid_timing_and_ingest_protocol() -> None:
    for name in AI_DELIVERY_FIELDS:
        with pytest.raises(ValidationError):
            Settings(**{name: 0})
    for invalid in (
        "https://api",
        "http://api/path",
        "http://user:pass@api",
        "http://api:bad",
        "http://api:70000",
        "http://api:0",
    ):
        with pytest.raises(ValidationError):
            Settings(ai_ingest_base_url=invalid)
    with pytest.raises(ValidationError):
        Settings(ai_delivery_run_budget_seconds=47)
    with pytest.raises(ValidationError):
        Settings(ai_delivery_lease_seconds=59)


def test_the_status_webhook_settings_default_to_the_design_values() -> None:
    """设计闸门 #241 v6 §2「配置」：超时 5、退避基数 30、上限 3600、租约 60、预算 12。"""
    settings = Settings()

    assert tuple(getattr(settings, name) for name in STATUS_WEBHOOK_FIELDS) == (
        5,
        30,
        3600,
        60,
        12,
    )


def test_the_status_webhook_settings_come_from_the_environment(monkeypatch) -> None:
    """`BILLING_` 前缀。"""
    for name, value in zip(STATUS_WEBHOOK_FIELDS, ("3", "10", "600", "45", "9"), strict=True):
        monkeypatch.setenv(f"BILLING_{name.upper()}", value)

    settings = Settings()

    assert tuple(getattr(settings, name) for name in STATUS_WEBHOOK_FIELDS) == (3, 10, 600, 45, 9)


def test_the_status_webhook_settings_reject_values_that_break_delivery() -> None:
    """超时 0 等于不设超时；退避 0 让失败的项目空转；租约 0 让每次领取立刻过期、被重复领取；
    预算 0 让 dispatch 一行也不领。租约不大于超时、上限小于基数同样让进程起不来。
    """
    for name in STATUS_WEBHOOK_FIELDS:
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                Settings(**{name: bad})
    with pytest.raises(ValidationError):
        Settings(status_webhook_timeout_seconds=60, status_webhook_lease_seconds=60)
    with pytest.raises(ValidationError):
        Settings(status_webhook_retry_base_seconds=60, status_webhook_retry_cap_seconds=59)

    # 边界值照常通过 —— 少了这一句，上面的断言在「构造 Settings 本来就会炸」时也会全绿。
    ok = Settings(
        status_webhook_timeout_seconds=1,
        status_webhook_lease_seconds=2,
        status_webhook_retry_base_seconds=7,
        status_webhook_retry_cap_seconds=7,
        status_webhook_dispatch_budget_seconds=1,
    )
    assert (ok.status_webhook_lease_seconds, ok.status_webhook_retry_cap_seconds) == (2, 7)


def test_email_is_unconfigured_by_default() -> None:
    """ADR-0009：**空 host = 未配置，是合法状态** —— 开发与 CI 不需要真实凭据。

    ⚠️ 而且默认值里不许出现任何真实主机名（仓库是公开的）。
    """
    settings = Settings()

    assert settings.smtp_host == ""
    assert settings.smtp_password_file == ""
    assert settings.frontend_base_url == ""


# --- 前端基址（AIH-TASK-233，设计闸门 #751 v3 §2「frontend_base_url 的格式」） ---------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("https://billing.example.com", "https://billing.example.com"),
        ("http://billing.example.com", "http://billing.example.com"),
        ("https://billing.example.com:8443", "https://billing.example.com:8443"),
        ("https://billing.example.com/", "https://billing.example.com"),
        ("  https://billing.example.com/  ", "https://billing.example.com"),
    ],
)
def test_the_frontend_base_url_is_normalised_to_a_root_without_trailing_slash(
    raw: str, expected: str
) -> None:
    """空与全空白是「未配置」；合法值去掉首尾空白与末尾 `/`，与渲染处的 `rstrip("/")` 幂等。"""
    assert Settings(frontend_base_url=raw).frontend_base_url == expected


@pytest.mark.parametrize(
    "bad",
    [
        "billing.example.com",
        "ftp://billing.example.com",
        "https://",
        "https://someone@billing.example.com",
        "https://someone:secret@billing.example.com",
        "https://billing.example.com:abc",
        "https://billing.example.com:0",
        "https://billing.example.com:70000",
        "https://billing.example.com/app",
        "https://billing.example.com//",
        "https://billing.example.com?",
        "https://billing.example.com?a=1",
        "https://billing.example.com#",
        "https://billing.example.com#x",
        "https://billing.example .com",
        "https://billing.\nexample.com",
        "https://billing.\texample.com",
        "https://billing.example.com\\",
    ],
)
def test_the_frontend_base_url_rejects_anything_but_an_http_root(bad: str) -> None:
    """配错时链接是坏的，症状要到用户点不开才暴露：让进程起不来。

    末尾单独一个 `?` / `#` 的 `query` / `fragment` 是空串，只查它们拦不住；`urlsplit` 会
    悄悄去掉制表符与换行，校验看到的与拼进邮件的不是同一个字符串；带路径前缀的链接都是 404。
    """
    with pytest.raises(ValidationError):
        Settings(frontend_base_url=bad)


def test_the_frontend_base_url_must_be_https_in_production() -> None:
    """重置与邀请链接带一次性令牌：生产拒 http；空串（未配置）照常合法。"""
    with pytest.raises(ValidationError):
        Settings(environment="production", frontend_base_url="http://billing.example.com")

    https = Settings(environment="production", frontend_base_url="https://billing.example.com/")
    assert https.frontend_base_url == "https://billing.example.com"
    assert Settings(environment="production", frontend_base_url="").frontend_base_url == ""
    # 本地照常允许 http（compose 的本地默认值就是 http 的本机地址）。
    local = Settings(environment="local", frontend_base_url="http://billing.example.com")
    assert local.frontend_base_url == "http://billing.example.com"


# --- FX 拉取（设计闸门 #183 v3 §2「BNM 适配器」、#908 v1 §2 PR A） ---------------------


def test_the_fx_defaults_fetch_usd_from_the_open_data_platform_over_https() -> None:
    """默认：政府开放数据平台、只拉 USD、超时 10 秒。

    两个默认地址都是 ADR-0001 派生要求登记的主机名例外，只限 app/core/config.py 那两项，
    所以这里不重写主机名，只断言它们是 HTTPS 根地址。
    """
    settings = Settings()

    assert settings.fx_source == "my_open_data"
    for url in (settings.fx_open_data_base_url, settings.fx_bnm_base_url):
        default_url = urlsplit(url)
        assert default_url.scheme == "https"
        assert default_url.hostname
        assert (default_url.path, default_url.query, default_url.fragment) == ("", "", "")
    assert settings.fx_currencies == "USD"
    assert settings.fx_currency_codes == ("USD",)
    assert settings.fx_fetch_timeout_seconds == 10
    assert settings.fx_auto_publish is True


def test_the_fx_currencies_are_parsed_in_order() -> None:
    settings = Settings(fx_currencies="USD, EUR,JPY")

    assert settings.fx_currency_codes == ("USD", "EUR", "JPY")
    assert settings.fx_currencies == "USD,EUR,JPY"


def test_the_fx_currencies_reject_anything_but_distinct_upper_case_codes() -> None:
    """逗号分隔、大写三字母、不含 MYR、不为空、不重复（设计 §2 配置）。

    ⚠️ 配错的值必须让进程起不来：不转大写、不跳过空项。配错的项被悄悄跳过的话，
    结果就是「每天都在跑、一个币种也没拉」，要等 `fx_stale` 五天后才发现。
    """
    for bad in (
        "",
        " ",
        "usd",
        "US",
        "USDX",
        "USD,",
        ",USD",
        "USD,,EUR",
        "MYR",
        "USD,MYR",
        "USD,USD",
        "U5D",
        "USD;EUR",
    ):
        with pytest.raises(ValidationError):
            Settings(fx_currencies=bad)


def test_the_fx_currencies_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_FX_CURRENCIES", "USD,EUR")

    assert Settings().fx_currency_codes == ("USD", "EUR")


@pytest.mark.parametrize("setting", ["fx_bnm_base_url", "fx_open_data_base_url"])
def test_the_fx_base_urls_must_be_https(setting: str) -> None:
    """只接受 HTTPS 的 `base_url`：汇率走明文就能被中间人改成任何数。"""
    for bad in (
        "http://bnm.example.com",
        "ftp://bnm.example.com",
        "bnm.example.com",
        "https://",
        "https://bnm.example.com?x=1",
        "https://bnm.example.com#top",
        "https://someone@bnm.example.com",
        "",
    ):
        with pytest.raises(ValidationError):
            Settings(**{setting: bad})

    settings = Settings(**{setting: "https://bnm.example.com/"})
    assert getattr(settings, setting) == "https://bnm.example.com"


def test_the_fx_source_and_timeout_are_checked() -> None:
    """来源只有 `my_open_data` 与 `bnm`。

    超时 0 或负数等于不设超时，worker 会被一个卡住的连接永久占着。
    """
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(fx_fetch_timeout_seconds=bad)
    with pytest.raises(ValidationError):
        Settings(fx_source="manual")
    assert Settings(fx_source="bnm").fx_source == "bnm"

    assert Settings(fx_fetch_timeout_seconds=3).fx_fetch_timeout_seconds == 3


def test_the_customer_portal_settings_default_to_the_design_values() -> None:
    """设计闸门 #368 v10 §2：客户 2FA 默认不强制；邀请令牌默认 72 小时。"""
    settings = Settings()

    assert settings.customer_2fa_required is False
    assert settings.customer_invitation_ttl_seconds == 259_200


def test_the_customer_portal_settings_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_CUSTOMER_2FA_REQUIRED", "true")
    monkeypatch.setenv("BILLING_CUSTOMER_INVITATION_TTL_SECONDS", "3600")

    settings = Settings()

    assert (settings.customer_2fa_required, settings.customer_invitation_ttl_seconds) == (
        True,
        3600,
    )


def test_the_customer_invitation_ttl_must_be_positive() -> None:
    """0 或负数让邀请签发即过期，每个新客户都接受不了邀请。"""
    for bad in (0, -1):
        with pytest.raises(ValidationError):
            Settings(customer_invitation_ttl_seconds=bad)

    # 下界本身照常通过。
    assert Settings(customer_invitation_ttl_seconds=1).customer_invitation_ttl_seconds == 1


RETENTION_MODE_FIELDS = (
    "retention_refresh_tokens_mode",
    "retention_password_reset_tokens_mode",
    "retention_recovery_codes_mode",
    # 设计闸门 #862 v2 §2「注册与配置」（AIH-TASK-266）。
    "retention_domain_outbox_mode",
    # 设计闸门 #862 v2 §2「注册与配置」（AIH-TASK-267）。
    "retention_notifications_mode",
    # 设计闸门 #862 v2 §2「注册与配置」（AIH-TASK-268）。
    "retention_wallet_reconciliation_findings_mode",
    "retention_wallet_reconciliation_runs_mode",
)


def test_the_retention_settings_default_to_off_and_fifty_thousand_rows() -> None:
    """设计闸门 #833 v7 §2「任务与配置」、#862 v2 §1「可观察的完成标准」第 4 条。

    每项缺省 `off`（部署后什么都不发生，§8），每轮上限 50000。
    """
    settings = Settings()

    assert [getattr(settings, name) for name in RETENTION_MODE_FIELDS] == ["off"] * 7
    assert settings.retention_domain_outbox_mode == "off"
    assert settings.retention_notifications_mode == "off"
    assert settings.retention_wallet_reconciliation_findings_mode == "off"
    assert settings.retention_wallet_reconciliation_runs_mode == "off"
    assert settings.retention_max_rows_per_item == 50_000


@pytest.mark.parametrize("name", RETENTION_MODE_FIELDS)
@pytest.mark.parametrize("mode", ["off", "count", "delete"])
def test_each_retention_mode_accepts_off_count_and_delete(name: str, mode: str) -> None:
    assert getattr(Settings(**{name: mode}), name) == mode


@pytest.mark.parametrize("name", RETENTION_MODE_FIELDS)
@pytest.mark.parametrize("bad", ["", "on", "true", "DELETE", "purge", " delete"])
def test_an_unknown_retention_mode_fails_validation(name: str, bad: str) -> None:
    """设计 §5「配置不合法」：认不出的模式值让配置校验失败，不能落到「删除」那一支。"""
    with pytest.raises(ValidationError):
        Settings(**{name: bad})


def test_the_retention_row_cap_stays_between_one_thousand_and_one_million() -> None:
    """设计 §5「配置不合法」：上限越界让配置校验失败；两端本身照常通过。"""
    for bad in (0, 999, 1_000_001):
        with pytest.raises(ValidationError):
            Settings(retention_max_rows_per_item=bad)

    for good in (1_000, 1_000_000):
        assert Settings(retention_max_rows_per_item=good).retention_max_rows_per_item == good


def test_the_retention_settings_come_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("BILLING_RETENTION_REFRESH_TOKENS_MODE", "count")
    monkeypatch.setenv("BILLING_RETENTION_PASSWORD_RESET_TOKENS_MODE", "delete")
    monkeypatch.setenv("BILLING_RETENTION_RECOVERY_CODES_MODE", "off")
    monkeypatch.setenv("BILLING_RETENTION_DOMAIN_OUTBOX_MODE", "count")
    monkeypatch.setenv("BILLING_RETENTION_NOTIFICATIONS_MODE", "delete")
    monkeypatch.setenv("BILLING_RETENTION_WALLET_RECONCILIATION_FINDINGS_MODE", "count")
    monkeypatch.setenv("BILLING_RETENTION_WALLET_RECONCILIATION_RUNS_MODE", "delete")
    monkeypatch.setenv("BILLING_RETENTION_MAX_ROWS_PER_ITEM", "2000")

    settings = Settings()

    assert [getattr(settings, name) for name in RETENTION_MODE_FIELDS] == [
        "count",
        "delete",
        "off",
        "count",
        "delete",
        "count",
        "delete",
    ]
    assert settings.retention_max_rows_per_item == 2000


@pytest.mark.parametrize(
    "key",
    [
        "BILLING_RETENTION_RECOVERY_CODES_MODE",
        "BILLING_RETENTION_DOMAIN_OUTBOX_MODE",
        "BILLING_RETENTION_NOTIFICATIONS_MODE",
        "BILLING_RETENTION_WALLET_RECONCILIATION_FINDINGS_MODE",
        "BILLING_RETENTION_WALLET_RECONCILIATION_RUNS_MODE",
    ],
)
def test_an_unknown_retention_mode_in_the_environment_fails_validation(
    monkeypatch, key: str
) -> None:
    monkeypatch.setenv(key, "on")

    with pytest.raises(ValidationError):
        Settings()
