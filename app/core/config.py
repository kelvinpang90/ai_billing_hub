"""Application settings, read from environment variables.

所有配置只有这一个入口。仓库是公开的，默认值里**不许**出现任何真实主机名、
凭据或密钥 —— 需要密钥的配置项在用到它的那个任务里加，并走 Docker secrets
文件注入（ADR-0004），不走环境变量。
例外只有 `fx_bnm_base_url` 与 `fx_open_data_base_url` 的默认值：两个公开汇率接口的根地址，
是 ADR-0001 派生要求里登记的第二、第三个主机名例外（第三方公开服务，不暴露本系统的部署
信息）；只限这两项，不因此允许别的默认值写主机名。
"""

from __future__ import annotations

import logging
import re
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal, NamedTuple
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "production"]
FxSourceName = Literal["my_open_data", "bnm"]
# 与 app/services/retention_purge.py 的 `Mode` 同一组取值（那里再挡一道认不出的值）。
RetentionMode = Literal["off", "count", "delete"]

_logger = logging.getLogger(__name__)

_CURRENCY_CODE: Final = re.compile(r"[A-Z]{3}")
# 汇率都换成 MYR（§17.1），MYR 自己不拉取。
_QUOTE_CURRENCY: Final = "MYR"

# Stripe 密钥前缀（设计闸门 #580 v3 §2「配置」）：`livemode` 由 Stripe 密钥的前缀决定。
LIVE_SECRET_KEY_PREFIX: Final = "sk_live_"
TEST_SECRET_KEY_PREFIX: Final = "sk_test_"
WEBHOOK_SECRET_PREFIX: Final = "whsec_"


def require_https_base_url(value: str) -> str:
    """An `https://` root without query, fragment or credentials, trailing `/` removed.

    配置校验与 BNM 适配器（app/core/fx_source.py）都用它：只接受 HTTPS 的 `base_url`
    （设计闸门 #183 v3 §2「BNM 适配器」）。
    """
    stripped = value.strip()
    parts = urlsplit(stripped)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("must be an https:// root without query, fragment or credentials")
    return stripped.rstrip("/")


def require_http_base_url(value: str) -> str:
    """An internal plain-HTTP root without credentials or URL suffixes."""
    stripped = value.strip()
    parts = urlsplit(stripped)
    try:
        port = parts.port
    except ValueError:  # not a number, or outside 0-65535
        port = 0
    if (
        parts.scheme != "http"
        or not parts.hostname
        or port == 0
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "must be an http:// root with a valid port and no path, query, fragment or credentials"
        )
    return stripped.rstrip("/")


def require_frontend_base_url(value: str) -> str:
    """`""` when unset, else an http(s) root without path, query, fragment or credentials.

    设计闸门 #751 v3 §2「frontend_base_url 的格式」第 1–5 步；返回去掉末尾 `/` 的值。
    生产必须 https（第 6 步）要看 `environment`，
    在 `Settings._frontend_base_url_is_https_in_production`。
    """
    # ① 空 = 未配置，仍合法；全空白也规范成 `""`，与渲染处现有的判空写法一致。
    stripped = value.strip()
    if not stripped:
        return ""
    # ② `urlsplit` 会悄悄去掉制表符与换行再解析：校验看到的与拼进邮件正文的不是同一个
    # 字符串。反斜杠在浏览器里被当成 `/`。
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in stripped):
        raise ValueError("must not contain whitespace, control characters or backslashes")
    # ③ 渲染直接在后面接 `/<路径>?token=…`。`urlsplit` 对末尾单独一个 `?` 给出空的
    # `query`，只查 `query` 拦不住，所以按字符查。
    if "?" in stripped or "#" in stripped:
        raise ValueError("must not contain a query or fragment")
    # ④ 前端从根路由（没有 Vite `base` 与路由 `basename`），带路径前缀拼出的每条链接都是 404。
    parts = urlsplit(stripped)
    try:
        port = parts.port
    except ValueError:  # not a number, or outside 0-65535
        port = 0
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or port == 0
        or parts.path not in ("", "/")
    ):
        raise ValueError("must be an http(s):// root with a valid port and no path or credentials")
    # ⑤ 调用方现有的 `strip().rstrip("/")` 不动，与这里幂等。
    return stripped.rstrip("/")


def parse_currency_codes(value: str) -> tuple[str, ...]:
    """`USD,EUR` → `("USD", "EUR")`: upper-case three letters, not MYR, not empty, no repeats.

    ⚠️ 不自动转大写、不跳过空项：配错的值让进程起不来，
    而不是被悄悄改成「看起来能用」的另一个值。
    """
    codes = tuple(item.strip() for item in value.split(","))
    if not value.strip():
        raise ValueError("at least one currency is required")
    for code in codes:
        if not _CURRENCY_CODE.fullmatch(code):
            raise ValueError("each currency must be three upper-case letters")
        if code == _QUOTE_CURRENCY:
            raise ValueError("MYR is the quote currency and is never fetched")
    if len(set(codes)) != len(codes):
        raise ValueError("a currency is listed twice")
    return codes


def parse_tenant_allowlist(value: str) -> frozenset[str]:
    """`A, ,b` → `{"a", "b"}`: comma-separated tenant `public_id`s, canonical lower-case UUIDs.

    去掉空白与空项；每项必须是 UUID，按 `str(uuid.UUID(项))` 规范成小写带连字符的写法（与租户
    `public_id` 的写法一致）。不是 UUID 时抛 `ValueError`，让进程起不来。
    """
    tenants: set[str] = set()
    for item in value.split(","):
        stripped = item.strip()
        if not stripped:
            continue
        try:
            tenants.add(str(uuid.UUID(stripped)))
        except ValueError:
            raise ValueError("each allowlisted tenant must be a UUID") from None
    return frozenset(tenants)


class Settings(BaseSettings):
    """Environment-driven settings. See .env.example for the local template."""

    model_config = SettingsConfigDict(
        env_prefix="BILLING_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Environment = "local"
    debug: bool = False
    log_level: str = "INFO"

    # 空串 = 未配置。默认值里**不许**出现任何真实主机名或凭据（仓库是公开的；登记过的
    # 例外只有下面两个公开汇率接口的地址，见 ADR-0001），
    # 所以这里不能给一个「看起来能用」的默认连接串。未配置时 `/readyz` 会明确
    # 报 DATABASE_NOT_CONFIGURED，而不是拿着假地址去连然后超时。
    database_url: str = ""

    # --- 连接池（T0.10 的容量基线定的，见 docs/perf-baseline.md）-------------
    #
    # T0.4 当时把这三个值硬编码了，理由写着「池大小要等 T0.10 有了并发基线才知道
    # 该设多少，现在开个旋钮只是猜」。基线跑出来了，所以现在它们是配置项 ——
    # 而**默认值没有变大**，因为基线说的恰恰是「再大也没用」：
    #
    # 写入路径的吞吐在并发 8 就到顶（390/s），16 与 32 反而掉到 ~375/s，
    # 同时 p99 从 37ms 涨到 1665ms。多出来的并发全部变成排队，没有一点变成吞吐。
    #
    # ⚠️ `pool_timeout` 是这次**真正要改**的那个：SQLAlchemy 默认 30 秒。
    # 池满时请求会在那里干等半分钟 —— 对一个 HTTP 接口来说，等 30 秒再成功
    # 比立刻失败更糟：调用方早就超时了，而我们还占着一个线程和一条连接。
    # 5 秒足够跨过一次瞬时尖峰，又不至于把线程池堵死。
    database_pool_size: int = Field(default=5, gt=0)
    database_pool_max_overflow: int = Field(default=10, ge=0)
    database_pool_timeout_seconds: int = Field(default=5, gt=0)

    # 同样是空串 = 未配置。⚠️ Redis **不是**就绪阻断项：spec §74.6 规定
    # 「Redis/Celery 只承载投递触发，数据库 Outbox 才是可恢复的事实来源」，
    # REQ-AVAIL-001 又要求 Redis 不可用不得成为终端 AI 请求路径上的同步依赖。
    # 因为 Redis 挂了就把 API 摘出轮转，恰好制造出 Invariant 1 要防的那种中断。
    redis_url: str = ""

    # --- 认证（T0.8，设计闸门 Issue #32 v5） ---------------------------------

    # 访问令牌签名密钥所在的**文件路径**，不是密钥本身。
    # ⚠️ 密钥绝不走环境变量（ADR-0004 第 2 节）：环境变量会进 /proc/<pid>/environ、
    # 崩溃转储，并被子进程继承。生产上由 Docker secret 挂成文件。
    # 空串 = 未配置：应用照常启动、`/healthz` 照常应答，但认证端点明确报
    # AUTH_NOT_CONFIGURED —— 与数据库未配置时同一种处置。
    # **刻意没有「没配就临时生成一个」的兜底**：那会让配置缺失变成静默的，
    # 而且每次重启都让所有令牌失效。
    jwt_secret_file: str = ""

    # 信封加密的主密钥（KEK）所在的**文件路径**，同样不走环境变量
    # （ADR-0004 第 2 节）。文件里一行一把 `版本:base64`，版本号最大的
    # 那把用于加密 —— 多把并存是为了轮换时老数据仍能解开。
    # 空串 = 未配置：应用照常启动，但 2FA 相关端点明确报
    # ENCRYPTION_NOT_CONFIGURED，**不会临时造一把密钥**。
    master_key_file: str = ""

    # 访问令牌短寿命是刻意的：吊销作用在刷新令牌上，访问令牌靠过期自然失效。
    # 这意味着「吊销后最多还有这么久旧令牌可用」，是明确接受的取舍。
    # ⚠️ `ge=60`（设计闸门 #751 v3 §2「配置下界」）：前端只在 401 时刷新，每次刷新都过一次
    # 认证限流（进程内令牌桶与 nginx `billing_auth`，每来源每分钟 10 次）。低于 60 秒时一个
    # 活跃会话每分钟刷新不止一次，同一出口 IP 后的几个会话就把认证限流吃满，表现为「用着
    # 用着被踢回登录页」。60 秒让每个会话每分钟至多刷新一次。
    access_token_ttl_seconds: int = Field(default=600, ge=60)
    # 刷新令牌的绝对寿命与闲置上限。计费后台不需要长会话。
    # 两者与访问令牌寿命的关系由 `_auth_timings_fit` 校验。
    refresh_token_ttl_seconds: int = 43_200
    refresh_token_idle_seconds: int = 1_800

    # 两步登录中间那张 pending 令牌的寿命。**两条路径刻意不同**（设计闸门 #37）：
    #
    # - 日常登录（已启用 2FA）：掏出手机输 6 位数，120 秒绰绰有余
    # - ADMIN 首次登录（还要当场注册 2FA）：扫码 + 抄下 10 个恢复码 + 输验证码。
    #   T0.8c 整栈实测，脚本化操作、恢复码还是复制而非手抄，`/2fa/confirm` 就用掉
    #   了 113 秒 —— 紧贴 120 秒上限。真人必然超时，而超时后拿到的错误是
    #   「令牌无效」，此刻他正盯着验证码输入框：**现象指向验证码，原因在两步之前**。
    #
    # ⚠️ 只放宽注册那一段。日常登录那条一起延长纯属无谓放宽（没有任何收益，
    # 却把「密码已验、第二因子未验」的窗口整体拉长 5 倍）。
    #
    # ⚠️ `gt=0` 不是装饰：设成 0 或负数时令牌**签发即过期**，ADMIN 永远走不完
    # spec §54 强制的 2FA 注册，**全部新管理员被锁在门外**，而症状是「密码明明
    # 对却一直说令牌无效」。这里让进程直接起不来 —— 与 compose 里密码留空直接
    # 报错停住、签名密钥缺失时不临时生成，是同一种 fail-closed。
    pending_token_ttl_seconds: int = Field(default=120, gt=0)
    enrolment_pending_token_ttl_seconds: int = Field(default=600, gt=0)

    # 账号锁定：连续失败次数与锁定时长。⚠️ 这防的是**针对某个账号**的猜测；
    # 针对来源的高频请求由 auth_rate_limit_* 挡，两者防的不是一回事。
    #
    # ⚠️ 下界（设计闸门 #751 v3 §2「配置下界」）：
    # - `login_max_failures` `ge=3`：1 时一次输错就锁 15 分钟，任何知道邮箱的人每个锁定周期
    #   发一次请求就能把账号一直锁着；2 时大小写锁定键加一次手误就锁。3 次给真人留出两次手误。
    # - `login_lockout_seconds` `ge=300`：递增封顶（×4）时，单个账号的猜测速率上限是
    #   `login_max_failures / (4 × lockout)`。下界组合（3 次、300 秒）约每天 216 次，默认约
    #   每天 120 次；若允许 60 秒则约每天 1080 次，接近按来源限流的量级、锁定形同虚设。
    login_max_failures: int = Field(default=5, ge=3)
    login_lockout_seconds: int = Field(default=900, ge=300)

    # 进程内限流兜底（每来源每分钟）。主控在 nginx 的 limit_req；这一层是为了
    # 「不经 nginx 直接跑 uvicorn」时 Argon2 的调用次数仍有上界。
    # ⚠️ 下界（设计闸门 #751 v3 §2「配置下界」；`TokenBucket` 对非正数的拒绝作为第二道检查保留）：
    # - `auth_rate_limit_per_minute` `ge=3`：被限流的用户一分钟内要能补回完整的一次登录
    #   （3 次）；低于它，一次 429 之后要等一分多钟才能再试。
    # - `auth_rate_limit_burst` `ge=3`：一次冷启动登录要连过三次令牌桶 —— 页面加载的静默
    #   刷新、`/login`、`/login/totp`。容量小于 3 时，没有任何攻击，正常用户也登不完一次。
    auth_rate_limit_per_minute: int = Field(default=10, ge=3)
    auth_rate_limit_burst: int = Field(default=20, ge=3)

    # ⚠️ 默认 True（安全优先）。本地跑 http 时 Secure cookie 不会被发送，
    # 所以本地 .env 要显式设成 false —— 让不安全成为一次**有意识的**选择。
    session_cookie_secure: bool = True

    # 可信反向代理的 CIDR 清单（逗号分隔）。**只有直连对端落在这里时，才采信
    # `X-Forwarded-For`** —— 那个头是客户端可以随便写的。
    #
    # ⚠️ 不配的后果很具体：经 nginx 时每个请求的直连对端都是 nginx，于是
    # 按来源限流变成**全局**限流（任何人发到第 21 个认证请求，所有人都拿 429），
    # 审计里的 ip_address 也全是 nginx 的地址。见 app/core/clientip.py。
    #
    # 默认空 = 不信任任何转发头。直接跑 uvicorn 时这正好是对的；
    # compose 里已按容器网段配好。
    trusted_proxies: str = ""

    # --- 密码重置（T0.8d，同一个设计闸门 Issue #32 v5） ---------------------

    # 重置令牌的寿命。30 分钟是闸门定的：足够去邮箱把信翻出来，又不至于让一封
    # 躺在收件箱里的旧信长期是一把可用的钥匙。
    password_reset_ttl_seconds: int = Field(default=1_800, gt=0)

    # 同一账号两次忘记密码申请之间的最短间隔（设计闸门 #751 v3 §2「限频规则」「配置下界」）：
    # 窗口内的第二次申请照常 200，但不签发令牌、不发信。
    # - 下界 `ge=60`：低于 60 秒时，对一个账号每分钟可发的信已与按来源限流同量级，控制形同虚设。
    # - 上界 `le=3600`：丢了信的真用户最多等 1 小时。
    # - 不大于 `password_reset_ttl_seconds`（`_auth_timings_fit` 校验）：保证被限频时窗口内
    #   那封信的链接一定还有效；否则攻击者可以在每封信过期后、窗口重开前替受害者抢先申请，
    #   让受害者长期拿不到可用链接。
    password_reset_min_interval_seconds: int = Field(default=300, ge=60, le=3600)

    # --- 客户门户认证（AIH-TASK-090，设计闸门 #368 v10 §2） -------------------

    # 为 True 时，未注册 2FA 的 CUSTOMER 和 ADMIN 一样拿到 `ENROL_2FA`（spec §54 客户侧
    # 「supported」，是否强制由这里决定）。默认 False：客户可在门户里自行开启。
    customer_2fa_required: bool = False
    # 门户账号邀请令牌的寿命，默认 72 小时。⚠️ `gt=0`：0 或负数让邀请签发即过期，
    # 每个新客户都接受不了邀请，而症状只是「链接无效或已过期」。
    customer_invitation_ttl_seconds: int = Field(default=259_200, gt=0)

    # 重置链接的基址，例如 `https://billing.example.com`。**空 = 未配置**，
    # 此时信里拼不出可点的链接，投递任务会判为失败并重试（配上就自动补投）。
    #
    # ⚠️ 为什么不从请求的 Host 头推：那个头是客户端可以随便写的，而这里拼出来的
    # 是一封**发给用户、带着一把钥匙**的链接。攻击者只要在申请重置时改一个 Host，
    # 就能让受害者收到一封指向自己服务器的信 —— 受害者点进去，令牌就到了对方手上。
    # 这类漏洞有个名字叫 host header poisoning，密码重置是它最经典的落点。
    # 非空时必须是 http(s) 根地址、生产必须 https（`require_frontend_base_url` 与
    # `_frontend_base_url_is_https_in_production`，设计闸门 #751 v3 §2）。
    frontend_base_url: str = ""

    # --- 出站邮件（ADR-0009；仍是 T0.8d） -----------------------------------

    # **空 host = 未配置**，是一个合法状态（ADR-0009）：开发与 CI 不需要真实
    # 邮箱凭据就能跑通全流程。未配置时发送函数返回 False 并记一条 warning，
    # **不抛异常**（Invariant 1 的同一条道理：邮件服务器的事不该把业务打成 500）。
    smtp_host: str = ""
    smtp_port: int = Field(default=587, gt=0, le=65_535)
    smtp_username: str = ""
    # ⚠️ 密码所在的**文件路径**，不是密码本身 —— 与 JWT 签名密钥、加密主密钥
    # 同一条规矩（ADR-0004 第 2 节）：环境变量会进 /proc/<pid>/environ、崩溃转储，
    # 并被子进程继承。生产上由 Docker secret 挂成文件。
    smtp_password_file: str = ""
    # 发件人地址与认证用户名**分开配**：用 relay + API key 认证时两者不是一回事
    # （ADR-0009 借 rs-roof-pms 的那几条之一）。空则回退到 smtp_username。
    smtp_from: str = ""
    # ⚠️ 不能不设。SMTP 连接卡住时默认会一直等下去，worker 的那个进程就永久占着 ——
    # 积压的信一封也发不出去，而现象只是「队列不动了」。
    smtp_timeout_seconds: int = Field(default=10, gt=0)

    # --- Outbox 投递（spec §74.6、§25、§98.1） -------------------------------

    # 退避基数：第 n 次重试等 base * 2^(n-1) 秒（60s → 2m → 4m … ）。
    outbox_retry_base_seconds: int = Field(default=60, gt=0)
    # 用尽后这一行进 `FAILED` 死信，不再被恢复任务捡起。默认 8 次 ≈ 覆盖约 4 小时
    # 的持续故障。⚠️ **没有上限的重试会把一封永远发不出去的信（比如收件地址根本
    # 不存在）变成一个永久转的循环**，而且它会一直排在别的信前面。
    outbox_max_attempts: int = Field(default=8, gt=0)
    # 恢复任务一次最多领多少行。防止一次积压把 worker 淹掉。
    outbox_recovery_batch: int = Field(default=100, gt=0)

    # --- 集成 API 凭据（AIH-TASK-012，设计闸门 #118 v1） ---------------------

    # 轮换后旧版本还能用多久（秒）。默认 7 天（Kelvin 2026-09-25）；ADR-0004 第 4a 节要求
    # 可配置、不写死。`0` 表示轮换即让旧版本立刻失效。只影响之后的轮换，已写入的
    # `valid_until` 不变。
    credential_rotation_overlap_seconds: int = Field(default=604_800, ge=0)

    # --- 批量用量摄取（AIH-TASK-030，设计闸门 #180 v3 §2） -------------------------

    # 一批最多多少条（spec §39 默认 100）。超出整批 422 `BATCH_TOO_LARGE`，不写任何事件。
    # ⚠️ `gt=0`：设成 0 时每一批都超限，批量端点等于关掉了，而症状只是「集成方一直收 422」。
    ingest_batch_max: int = Field(default=100, gt=0)
    # 批量请求体的应用层上限（字节），超出 413 `PAYLOAD_TOO_LARGE`。⚠️ 默认值必须等于
    # deploy/nginx/billing.conf 集成前缀块的 `client_max_body_size`（1m）：两层给同一个码，
    # 只改一边时 tests/backend/test_compose.py 会红。下界是单条上限 16 KiB：再小就连一个
    # 合法的满长元素都装不下。
    ingest_batch_max_bytes: int = Field(default=1_048_576, ge=16 * 1024)

    # --- FX 汇率拉取（设计闸门 #908 v1 §2 PR A；#183 v3 §2「BNM 适配器」） -----------------

    # 来源实现由 app/core/fx_source.py 的 `build_fx_source` 按它决定。默认走政府开放数据平台
    # 转载的 BNM 中间价；`bnm` 直连 BNM，生产服务器访问它是 403，等对方放行才用得上。
    fx_source: FxSourceName = "my_open_data"
    # 政府开放数据平台接口的根地址，只接受 HTTPS。⚠️ 真实主机名：ADR-0001 派生要求登记的
    # 第三个例外，只限这一项。
    fx_open_data_base_url: str = "https://api.data.gov.my"
    # BNM 公开接口的根地址，只接受 HTTPS。⚠️ 默认值里写了真实主机名：这是 ADR-0001 派生要求
    # 登记的第二个例外（BNM 公开汇率接口，ADR-0005 选定的来源），只限这一项；其余默认值仍然
    # **不许**出现任何真实主机名。
    fx_bnm_base_url: str = "https://api.bnm.gov.my"
    # 每天自动拉取的币种，逗号分隔（V1 只有 USD）。只管自动拉取的范围；手工录入不限于它们。
    fx_currencies: str = "USD"
    # 自动发布的停用开关（#908 §2）：关掉后每天只写草稿，由管理员发布。规则本身（3% 上限等）
    # 在 app/services/fx_rates.py，不可配置。
    fx_auto_publish: bool = True
    # ⚠️ 不能不设：外部接口卡住时 worker 的那个进程会一直占着（同 smtp_timeout_seconds）。
    fx_fetch_timeout_seconds: int = Field(default=10, gt=0)

    # --- 内部告警接口（AIH-TASK-042，设计闸门 #183 v3 §2「内部告警接口」） -------------

    # `GET /internal/alerts` 的 Bearer 令牌所在的**文件路径**，不是令牌本身 —— 与
    # smtp_password_file 同一条规矩（ADR-0004 第 2 节）。生产上由 Docker secret 挂成文件。
    # 空串 = 未配置：接口 404（等于未启用）。**每次请求重新读文件**，轮换令牌不需要重启；
    # 读不出、去首尾空白后少于 32 个字符同样 404，并记一条不含路径的 ERROR
    # （见 app/api/internal_alerts.py）。
    monitor_token_file: str = ""

    # --- AI API（AIH-TASK-062，设计闸门 #281 v23） -----------------------------

    # Anthropic key 只由 api 使用，走 Docker secret 文件而非环境变量。
    ai_anthropic_key_file: str = "/run/secrets/billing_anthropic_key"
    ai_provider_timeout_seconds: float = Field(default=60.0, gt=0)
    ai_request_deadline_seconds: float = Field(default=75.0, gt=0)
    ai_db_pool_timeout_seconds: float = Field(default=2.0, gt=0)
    ai_db_connect_timeout_seconds: float = Field(default=2.0, gt=0)
    ai_db_rw_timeout_seconds: float = Field(default=5.0, gt=0)
    ai_db_threads: int = Field(default=10, gt=0)
    ai_db_queue_max: int = Field(default=20, gt=0)
    ai_max_request_bytes: int = Field(default=65_536, gt=0, le=81_920)
    ai_max_output_tokens: int = Field(default=4_000, gt=0)
    ai_held_buffer_max: int = Field(default=1_000, gt=0)
    ai_held_retry_seconds: int = Field(default=30, gt=0)
    ai_ingest_base_url: str = "http://api:8000"
    ai_delivery_sweep_seconds: float = Field(default=10.0, gt=0)
    ai_delivery_batch: int = Field(default=20, gt=0)
    ai_delivery_lease_seconds: float = Field(default=60.0, gt=0)
    ai_delivery_run_budget_seconds: float = Field(default=45.0, gt=0)
    ai_pending_alert_seconds: int = Field(default=900, gt=0)

    # --- AI 标准接口（AIH-TASK-280，设计闸门 #911 v7 §2.5、§2.7「新配置项」） -------------

    # 请求体上限，默认与上限都是 30 MB（§2.5；Anthropic 自己的上限是 32 MB）。
    ai_standard_max_request_bytes: int = Field(default=31_457_280, gt=0, le=31_457_280)
    # `max_tokens` 上限，与现有接口的 `ai_max_output_tokens` 分开（§2.2）。
    # 设计 v7 写的是 8192；Kelvin 2026-12-30 同意调到 16000（一页很密的菜单照片会被 8192 截断）。
    # 只拦请求，不参与余额判断；扣费按供应商报回的实际用量。
    ai_standard_max_output_tokens: int = Field(default=16_000, gt=0)
    # `Content-Length` 超过它的算大请求；不得大于请求体上限（`_ai_standard_limits_fit`）。
    ai_standard_large_request_bytes: int = Field(default=1_048_576, gt=0)
    # 每个进程同时处理的大请求个数，与等名额的秒数（§2.6 的预算 ≤ 5 秒）。
    # ⚠️ 等名额的时间不算进 `ai_request_deadline_seconds` 的下限：剩余时间不够时在运行时处理。
    ai_standard_large_request_slots: int = Field(default=2, gt=0)
    ai_standard_large_request_wait_seconds: float = Field(default=5.0, gt=0, le=5.0)

    # --- 语音转写（AIH-TASK-296，设计闸门 #927 v3 §2.8） ----------------------------------

    # OpenAI 密钥所在的**文件路径**，只由 api 使用（ADR-0004 第 2 节）。空串 = 未配置：
    # 转写返回 `AI_PROVIDER_NOT_CONFIGURED`，不影响文字调用。compose 在 AIH-TASK-300 才接入。
    ai_openai_key_file: str = ""
    # 请求体上限，默认与上限都是 17 MB（§2.7：WhatsApp 音频最大 16 MB，加上表单本身）。
    ai_transcription_max_request_bytes: int = Field(default=17_825_792, gt=0, le=17_825_792)
    # 时长上限（秒），默认 5 分钟（§2.3）；只用 Hub 粗量的长度判断，不用来计费。
    ai_transcription_max_audio_seconds: int = Field(default=300, gt=0, le=1_500)

    # --- 异步计费（AIH-TASK-032，设计闸门 #181 v2 §2「认领、租约与防护令牌」） -----------

    # 认领的租约（秒）：认领时写 `lease_expires_at = 认领时刻 + 它`，过期仍是 PROCESSING 的
    # 事件由卡住回收任务改回可重试。⚠️ `gt=0`：0 让每次认领都立刻过期，回收会和正在处理的
    # worker 抢同一批事件（防护令牌兜得住，但每条都白做一遍）。远大于一次处理的正常耗时
    # （毫秒级）。
    usage_lease_seconds: int = Field(default=120, gt=0)
    # 一个事件最多被认领几次（认领时 +1）。达到后，失败记录与卡住回收都把它判 FAILED_FINAL。
    # ⚠️ `gt=0`：0 让第一次失败就进 FAILED_FINAL，一次锁超时就要管理员重新入队。
    usage_max_attempts: int = Field(default=10, gt=0)

    # --- 状态 webhook 投递（AIH-TASK-051，设计闸门 #241 v6 §2「配置」） ----------------------

    # 单次 POST 的超时。⚠️ `gt=0`：0 或负数等于不设超时，一个卡住的集成方会永久占着 worker。
    status_webhook_timeout_seconds: int = Field(default=5, gt=0)
    # 退避 = min(base × 2^(n−1), 上限)，n 是连续失败次数。重试**不设放弃上限**（spec §29）。
    status_webhook_retry_base_seconds: int = Field(default=30, gt=0)
    status_webhook_retry_cap_seconds: int = Field(default=3600, gt=0)
    # 单行租约：从这一行被领取时算起，必须大于单次超时（加签名开销），否则请求还在路上，
    # 租约就过期、被别人重复领取。
    status_webhook_lease_seconds: int = Field(default=60, gt=0)
    # 一次 dispatch 的时间预算，小于 beat 间隔 15 秒（app/core/celery_app.py）。
    status_webhook_dispatch_budget_seconds: int = Field(default=12, gt=0)

    # --- 支付（AIH-TASK-173，设计闸门 #580 v3 §2「配置」） ----------------------------------

    # 回调与后台处理。生产默认关；开启步骤见设计 §8。
    payments_enabled: bool = False
    # 客户建单对所有合格租户开放。B（补对账与人工复核）上线前保持关。
    payment_topups_open: bool = False
    # 逗号分隔的租户 `public_id`：`payment_topups_open` 为假时只有它们能建单（生产端点复验用）。
    # 启动时规范成小写带连字符的 UUID；集合见 `payment_topup_tenant_ids`。
    payment_topup_tenant_allowlist: str = ""
    # Stripe 密钥与回调端点签名密钥所在的**文件路径**，不是密钥本身（ADR-0004 第 2 节）。
    # 只在 `payments_enabled` 为真时读取（`read_stripe_credentials`）；compose 暂不接入，
    # 开启支付时由管理员先放宿主机文件、再提交加 secret 的 PR（设计 §8）。
    stripe_secret_key_file: str = ""
    stripe_webhook_secret_file: str = ""
    # Stripe API 的 https 根地址。⚠️ **不写默认值**（ADR-0001：公开仓库不写第三方主机名）；
    # 开关打开而它为空视为未配置。
    stripe_api_base_url: str = ""
    # ⚠️ 不能不设：Stripe 卡住时调用方（建单请求、事件任务）会一直占着。
    stripe_api_timeout_seconds: int = Field(default=10, ge=1, le=60)
    # 建单的最低额、最高额、待付超时与复用窗口不在这里：由管理端支付设置维护
    # （设计闸门 #587 v3，app/services/payment_settings.py），不保留兼容读取。
    # 回调验签的时间窗：签名头的 `t` 与服务端当前时刻相差不超过它。
    payment_webhook_tolerance_seconds: int = Field(default=300, ge=60, le=600)
    # 事件处理任务的 Beat 间隔。
    payment_event_poll_seconds: int = Field(default=15, ge=5, le=300)
    # 补对账（设计闸门 #585 v3 §2「配置」，AIH-TASK-180）：Beat 间隔；建单后多久才开始查
    # （给回调先到的机会）；创建满多久仍 `PENDING` 就超时过期（缺省 7 天）。
    payment_reconcile_poll_seconds: int = Field(default=60, ge=30, le=600)
    payment_reconcile_grace_seconds: int = Field(default=300, ge=60, le=3600)
    payment_reconcile_max_seconds: int = Field(default=604_800, ge=86_400, le=2_592_000)

    # --- 数据留存清理（AIH-TASK-264，设计闸门 #833 v7 §2「任务与配置」） ------------------------

    # 每项一个三值开关（设计 §1「我定的」第 3 条）：`off` 不碰这张表，
    # `count` 只数不删、写一行 INFO，`delete` 真删并写审计。
    # 缺省全 `off`，上线先 `count` 一轮再 `delete`（设计 §8）。
    # 键名是 `retention_<项名>_mode`，项名见 app/services/retention_purge.py 的 `ITEMS`。
    # 保留期是代码常量，不是配置（设计 §1「我定的」第 5 条）：这三项 30 天。
    retention_refresh_tokens_mode: RetentionMode = "off"
    retention_password_reset_tokens_mode: RetentionMode = "off"
    retention_recovery_codes_mode: RetentionMode = "off"
    # `domain_outbox`（AIH-TASK-266，设计闸门 #862 v2 §2「注册与配置」）：结算满 90 天的
    # SENT / FAILED 行；保留期是 app/services/retention_purge.py 的 `DOMAIN_OUTBOX_RETENTION`
    # （ADR-0017 K10）。
    retention_domain_outbox_mode: RetentionMode = "off"
    # `notifications`（AIH-TASK-267，设计闸门 #862 v2 §2「注册与配置」）：写入满 731 天的门户通知，
    # 已读未读一样；保留期是 app/services/retention_purge.py 的 `NOTIFICATIONS_RETENTION`
    # （ADR-0017 K12）。
    retention_notifications_mode: RetentionMode = "off"
    # 钱包核对的发现与运行（AIH-TASK-268，设计闸门 #862 v2 §2「注册与配置」）：
    # 所属运行结束满 731 天、且不是最近一次 COMPLETED（也不比它新）；保留期是
    # app/services/retention_purge.py 的 `WALLET_RECONCILIATION_RETENTION`（ADR-0017 K13）。
    # 两项一起切换；只开运行一项时，有发现的运行不删。
    retention_wallet_reconciliation_findings_mode: RetentionMode = "off"
    retention_wallet_reconciliation_runs_mode: RetentionMode = "off"
    # 每项每轮最多删这么多行（按 1000 行一批）。
    retention_max_rows_per_item: int = Field(default=50_000, ge=1_000, le=1_000_000)

    @field_validator("stripe_api_base_url")
    @classmethod
    def _stripe_api_base_url_is_https(cls, value: str) -> str:
        # 空串 = 未配置，是合法状态；设了就与 `fx_bnm_base_url` 同一个格式校验。
        if not value.strip():
            return ""
        return require_https_base_url(value)

    @field_validator("frontend_base_url")
    @classmethod
    def _frontend_base_url_is_a_root(cls, value: str) -> str:
        # 配错时链接是坏的，症状要到用户点不开才暴露：宁可进程起不来。
        return require_frontend_base_url(value)

    @model_validator(mode="after")
    def _frontend_base_url_is_https_in_production(self) -> Settings:
        # 设计闸门 #751 v3 §2「frontend_base_url 的格式」第 6 步：重置与邀请链接带着一次性
        # 令牌，生产的会话 cookie 是 `Secure`，http 链接会让令牌明文过网。本地默认值是 http，
        # `local` 照常允许；空串（未配置）在生产下照常合法。
        if (
            self.environment == "production"
            and self.frontend_base_url
            and urlsplit(self.frontend_base_url).scheme != "https"
        ):
            raise ValueError("frontend_base_url must be https in production")
        return self

    @field_validator("payment_topup_tenant_allowlist")
    @classmethod
    def _payment_allowlist_is_uuids(cls, value: str) -> str:
        return ",".join(sorted(parse_tenant_allowlist(value)))

    @property
    def payment_topup_tenant_ids(self) -> frozenset[str]:
        """`payment_topup_tenant_allowlist` as a set of canonical tenant `public_id`s."""
        return parse_tenant_allowlist(self.payment_topup_tenant_allowlist)

    @model_validator(mode="after")
    def _status_webhook_timings_fit(self) -> Settings:
        # ⚠️ 配反了不报错，只会让投递行为怪异：宁可进程起不来。
        if self.status_webhook_lease_seconds <= self.status_webhook_timeout_seconds:
            raise ValueError("status_webhook_lease_seconds must exceed the send timeout")
        if self.status_webhook_retry_cap_seconds < self.status_webhook_retry_base_seconds:
            raise ValueError("status_webhook_retry_cap_seconds must not be below the base")
        auth_read_limit = (
            self.ai_db_pool_timeout_seconds
            + self.ai_db_connect_timeout_seconds
            + self.ai_db_rw_timeout_seconds
        )
        write_limit = (
            2 * (self.ai_db_pool_timeout_seconds + self.ai_db_connect_timeout_seconds)
            + 3 * self.ai_db_rw_timeout_seconds
        )
        if self.ai_request_deadline_seconds < auth_read_limit + write_limit + 1:
            raise ValueError("ai_request_deadline_seconds is too short for database timeouts")
        if self.ai_delivery_run_budget_seconds + 10 >= 57:
            raise ValueError(
                "ai_delivery_run_budget_seconds must leave room before the soft time limit"
            )
        if 59 >= self.ai_delivery_lease_seconds:
            raise ValueError("ai_delivery_lease_seconds must exceed the hard time limit")
        return self

    @model_validator(mode="after")
    def _ai_standard_limits_fit(self) -> Settings:
        # 阈值大于上限时没有一个请求会被算成大请求，名额形同虚设：宁可进程起不来。
        if self.ai_standard_large_request_bytes > self.ai_standard_max_request_bytes:
            raise ValueError(
                "ai_standard_large_request_bytes must not exceed ai_standard_max_request_bytes"
            )
        return self

    @model_validator(mode="after")
    def _auth_timings_fit(self) -> Settings:
        # 设计闸门 #751 v3 §2「配置下界」的跨字段关系。⚠️ 配反了不报错，只会让会话或重置
        # 行为怪异：宁可进程起不来。
        #
        # 闲置期限从**当前这张刷新令牌的签发时刻**算，而它与访问令牌同时签发、访问令牌过期后
        # 才会被拿来刷新：闲置期限不长于访问令牌寿命时，每一次刷新都已过闲置期限，活跃用户
        # 每个访问令牌寿命被登出一次。多出的 60 秒是访问令牌过期后用户下一次操作的宽限。
        if self.refresh_token_idle_seconds < self.access_token_ttl_seconds + 60:
            raise ValueError(
                "refresh_token_idle_seconds must be at least access_token_ttl_seconds + 60"
            )
        # 绝对寿命短于闲置期限时闲置期限形同虚设，配置的「闲置多久登出」是假的。
        if self.refresh_token_ttl_seconds < self.refresh_token_idle_seconds:
            raise ValueError(
                "refresh_token_ttl_seconds must not be below refresh_token_idle_seconds"
            )
        # 间隔不大于令牌寿命：被限频时窗口内那封信的链接一定还有效。
        if self.password_reset_min_interval_seconds > self.password_reset_ttl_seconds:
            raise ValueError(
                "password_reset_min_interval_seconds must not exceed password_reset_ttl_seconds"
            )
        return self

    @field_validator("ai_ingest_base_url")
    @classmethod
    def _ai_ingest_base_url_is_http(cls, value: str) -> str:
        return require_http_base_url(value)

    @field_validator("fx_bnm_base_url", "fx_open_data_base_url")
    @classmethod
    def _fx_base_url_is_https(cls, value: str) -> str:
        return require_https_base_url(value)

    @field_validator("fx_currencies")
    @classmethod
    def _fx_currencies_are_codes(cls, value: str) -> str:
        return ",".join(parse_currency_codes(value))

    @property
    def fx_currency_codes(self) -> tuple[str, ...]:
        """`fx_currencies` as a tuple, in the configured order."""
        return parse_currency_codes(self.fx_currencies)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached accessor so settings are parsed once per process."""
    return Settings()


class StripeCredentials(NamedTuple):
    """`(secret_key, webhook_secret, livemode)`; the repr never shows the keys."""

    secret_key: str
    webhook_secret: str
    livemode: bool

    def __repr__(self) -> str:
        return f"StripeCredentials(livemode={self.livemode})"


def _read_secret_file(setting: str, path: str) -> str | None:
    """The stripped file content, or `None` (with an ERROR naming only the path and why)."""
    if not path:
        _logger.error("payments credential unavailable: %s is not set", setting)
        return None
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        # ValueError：UnicodeDecodeError。都不带文件内容。
        _logger.error("payments credential unavailable: %s (unreadable)", path)
        return None
    if not value:
        _logger.error("payments credential unavailable: %s (empty)", path)
        return None
    return value


def read_stripe_credentials(settings: Settings) -> StripeCredentials | None:
    """Read the Stripe secret key and webhook signing secret (设计闸门 #580 v3 §2「配置」).

    开关为假返回 `None`，不读文件。开关为真时读两个文件并去掉首尾空白；任一读不到或为空、
    Stripe 密钥前缀不是 `sk_live_` / `sk_test_`、webhook 签名密钥前缀不是 `whsec_`、或
    `stripe_api_base_url` 为空，视为未配置：返回 `None` 并记 ERROR（只带文件路径与原因）。
    `livemode` 由 Stripe 密钥的前缀决定。⚠️ 密钥不进日志与异常消息。
    """
    if not settings.payments_enabled:
        return None
    secret_key = _read_secret_file("stripe_secret_key_file", settings.stripe_secret_key_file)
    webhook_secret = _read_secret_file(
        "stripe_webhook_secret_file", settings.stripe_webhook_secret_file
    )
    if secret_key is None or webhook_secret is None:
        return None
    if not secret_key.startswith((LIVE_SECRET_KEY_PREFIX, TEST_SECRET_KEY_PREFIX)):
        _logger.error(
            "payments credential unavailable: %s (not a Stripe secret key)",
            settings.stripe_secret_key_file,
        )
        return None
    if not webhook_secret.startswith(WEBHOOK_SECRET_PREFIX):
        _logger.error(
            "payments credential unavailable: %s (not a webhook signing secret)",
            settings.stripe_webhook_secret_file,
        )
        return None
    if not settings.stripe_api_base_url:
        _logger.error("payments credential unavailable: stripe_api_base_url is not set")
        return None
    return StripeCredentials(
        secret_key=secret_key,
        webhook_secret=webhook_secret,
        livemode=secret_key.startswith(LIVE_SECRET_KEY_PREFIX),
    )
