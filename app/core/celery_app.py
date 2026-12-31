"""Celery application factory.

**Redis 只承载投递触发，数据库才是事实来源**（spec §74.6：「Redis/Celery
carries delivery triggers only; database Outbox state remains the recoverable
source of truth」）。下面每一条默认值都是从这句话和 Invariant 14 推出来的，
不是抄的模板：

- **不存任务结果**（`task_ignore_result`）。结果放 Redis 会让人依赖它做判断，
  而 Redis 是可丢的 —— Invariant 14 要求丢了队列也不能摧毁已持久化的财务工作。
  任务的产出必须落库，落不了库就是这个任务没做完。
- **`task_acks_late` + `task_reject_on_worker_lost`**：worker 被 kill 时消息
  回到队列重投，而不是「已 ack 但没做完」。代价是任务必须幂等 —— 对这个系统
  本来就是硬要求（Invariant 2/3）。
- **`worker_prefetch_multiplier = 1`**：配合 acks_late。预取多了，一个 worker
  崩掉会让一批消息同时重投，放大重复。
- **只收 JSON**。pickle 反序列化等于允许 broker 上的任意代码执行 —— broker
  被攻破时，那是从「能读队列」直接升级成「能在 worker 里跑代码」。
- **UTC**（spec §109）。beat 的调度时刻要和账本时间同一个基准。
"""

from __future__ import annotations

import logging

from celery import Celery
from celery.schedules import crontab

from app.core.config import Settings

# 任务模块要显式列出来，不用 autodiscover：autodiscover 靠约定扫包，加错目录
# 或改了包名时它只是**安静地少注册一个任务**，调用方拿到 NotRegistered 才发现。
TASK_MODULES = [
    "app.tasks.ping",
    "app.tasks.outbox",
    "app.tasks.fx_fetch",
    "app.tasks.usage_billing",
    "app.tasks.status_webhook",
    "app.ai_api.delivery",
    "app.tasks.wallet_reconciliation",
    "app.tasks.statements",
    "app.tasks.payment_events",
    "app.tasks.payment_reconcile",
    "app.tasks.receipts",
    "app.tasks.retention",
    "app.tasks.subscriptions",
]

# Outbox 的周期恢复（spec §25、§98.1；Invariant 14）。
# ⚠️ **这一条不是优化，是可恢复性本身。**没有它，「Redis 被清空」或者「worker 在
# 触发之后、投递之前挂掉」都会让那些行永远躺在库里：状态 PENDING、谁也不再看
# 它们一眼，而用户那边只表现为「没收到信」。
# 60 秒是与「用户点了忘记密码之后能接受等多久」对齐的 —— 正常路径由 API 直接
# 触发，这一条是兜底。
OUTBOX_RECOVERY_SECONDS = 60.0

# 汇率拉取（设计闸门 #908 v1 §2「调度」）：一天一次，UTC 09:30 = 吉隆坡 17:30。数据集当天的
# 报价下午才更新（2026-12-18 是 15:40），定得早会拿到前一天的。每次要的都是「最新一条」，
# 漏掉的一天由下一次补上，所以不需要一天多次。
FX_FETCH_SCHEDULE = crontab(minute=30, hour=9)
# beat 停了又起来时，过期一小时的那次不再补发（下一次调度照常）。
FX_FETCH_EXPIRES_SECONDS = 3600

# 用量计费（设计闸门 #181 v2 §2「外部系统与异步边界」，AIH-TASK-032）。⚠️ 与 outbox 恢复同理，
# 这两条就是计费本身：摄取端不入队，没有它们事件永远停在 RECEIVED（REQ-INGEST-002）。
# 扫描每 10 秒（§119 的 p95 ≤ 60 秒）、一轮预算 8 秒；卡住回收每 60 秒。`expires` 取周期的
# 0.9：beat 停摆后再起来，攒下的触发不一口气放出去（重叠运行安全，但白抢同一批行）。
USAGE_BILLING_SWEEP_SECONDS = 10.0
USAGE_BILLING_SWEEP_EXPIRES_SECONDS = 9.0
# 计费扫描并行（设计闸门 #522 v4 §2，AIH-TASK-141）：Beat 每 10 秒派这么多个扫描
# （`usage-billing-sweep-1` … `-N`），每个扫描先抢 N 个「扫描名额」（MySQL 命名锁）之一，抢不到
# 立即返回 0，所以同时计费的扫描最多 N 个，与扫描各自跑了多久无关。
# 用常量而不是配置项：周期、`expires`、预算都是这里的常量，同一处管理；改它必须同时改
# celery-worker 的并发（docker-compose.yml 的 `BILLING_CELERY_CONCURRENCY`），不应该让 `.env`
# 单独改一边。⚠️ celery-worker 的并发必须**至少比它多 1**：计费最多占 N 个子进程，留至少 1 个
# 给其他周期任务（状态推送、outbox 恢复、卡住回收……）。
USAGE_BILLING_SWEEP_PARALLELISM = 2
USAGE_STALE_RECOVERY_SECONDS = 60.0
USAGE_STALE_RECOVERY_EXPIRES_SECONDS = 54.0

# 状态 webhook 投递（设计闸门 #241 v6 §2「配置」，AIH-TASK-051）。
# ⚠️ 与用量计费同理，这一条就是推送本身：待推送的状态只在库里（版本差 + 投递行），
# 没有它什么都不会发出去。每 15 秒一次（§119 的首次推送 p95 ≤ 60 秒），
# 一次 dispatch 的预算 12 秒；`expires = 14`，beat 停摆后再起来不一口气放出去。
STATUS_WEBHOOK_DISPATCH_SECONDS = 15.0
STATUS_WEBHOOK_DISPATCH_EXPIRES_SECONDS = 14.0

# 钱包余额核对（设计闸门 #474 v13 §2「核对运行」，AIH-TASK-132）：每 300 秒一次 step，
# 一次至多约 20 秒扫描；进度在库里，任何一次触发都从游标继续。`expires = 270`，
# beat 停摆后再起来不一口气放出去（领不到租约的只会返回 busy）。
WALLET_RECONCILIATION_STEP_SECONDS = 300.0
WALLET_RECONCILIATION_STEP_EXPIRES_SECONDS = 270.0

# 月度对账单补生成（设计闸门 #565 v6 §2「Celery 任务」，AIH-TASK-157）：每小时整点一次，
# 所以「第 2 日 01:00 之后的第一个整点」就是 01:00 本身。每一轮从首个账期扫到最近到期的账期，
# 缺什么补什么（INV-14）。`expires = 3240`（周期的 0.9）：beat 停摆后再起来不一口气放出去。
STATEMENTS_GENERATE_DUE_SCHEDULE = crontab(minute=0)
STATEMENTS_GENERATE_DUE_EXPIRES_SECONDS = 3240

# 支付事件处理（设计闸门 #580 v3 §2「事件处理任务」，AIH-TASK-175）：间隔取
# `payment_event_poll_seconds`（缺省 15 秒），`expires` 为间隔减 1 秒。⚠️ 回调只落库、不入队，
# 这一条就是事件处理本身（INV-14）；开关关闭时每一轮直接返回。
PAYMENT_EVENTS_EXPIRES_MARGIN_SECONDS = 1

# 支付补对账（设计闸门 #585 v3 §2「补对账」，AIH-TASK-180）：间隔取
# `payment_reconcile_poll_seconds`（缺省 60 秒），`expires` 为间隔减 1 秒。丢失回调的支付只靠它
# 收口（INV-14）；开关关闭时每一轮直接返回。
PAYMENT_RECONCILE_EXPIRES_MARGIN_SECONDS = 1

# 收据补发扫描（设计闸门 #589 v2 §2「补发扫描」，AIH-TASK-201）：每 300 秒，`expires` 为间隔减
# 1 秒。本批上线前的 `PAID` 与开具检查曾经不过的支付只靠它补开收据（INV-14）；不看开关。
RECEIPT_SWEEP_SECONDS = 300.0
RECEIPT_SWEEP_EXPIRES_SECONDS = RECEIPT_SWEEP_SECONDS - 1

# 数据留存清理（设计闸门 #833 v7 §2「任务与配置」，AIH-TASK-264）：每天 20:17 UTC = 马来西亚
# 04:17。排在 03:17 的全量备份与 03:47 的日志外送之后：当天的备份先拿到清理前的全部行（删除不可
# 恢复，只有备份里还有），清理也不与备份的长一致读、两者的磁盘与网络 I/O 挤在同一时段。
# `expires = 3600`：beat 停摆后再起来，晚了一小时以上的那次不再补发，规则可重放，次日照常
# （INV-14）；三项开关全 `off`（缺省）时每一轮直接返回。
RETENTION_PURGE_SCHEDULE = crontab(minute=17, hour=20)
RETENTION_PURGE_EXPIRES_SECONDS = 3600

# 订阅扫描（设计闸门 #952 v9 §2.4、§4，AIH-TASK-316）：每 60 秒一次，到期的续期、转欠费、
# 结束，并公布额度的变化（用完后最多约 60 秒才公布「无额度」，§2.4 已接受）。⚠️ 续期只靠它：
# 停了，提前 24 小时的续期窗口用完之后客户就断档（INV-1 由「公布值保持不变」兜住，但不会续期）。
# `expires = 54`（周期的 0.9）：beat 停摆后再起来不一口气放出去；重叠运行安全（每份订阅
# `SKIP LOCKED`，锁内重读）。
SUBSCRIPTION_SWEEP_SECONDS = 60.0
SUBSCRIPTION_SWEEP_EXPIRES_SECONDS = 54.0


# Celery 给每个成功的任务打两行 INFO：前者 "Task … received"，后者 "Task … succeeded"。
TASK_LIFECYCLE_LOGGERS = ("celery.worker.strategy", "celery.app.trace")


class RedisNotConfigured(RuntimeError):
    """No broker URL configured; the worker cannot start."""


def quiet_task_lifecycle_logs() -> None:
    """Stop logging every received / succeeded task; failures stay at ERROR.

    周期任务每小时约 1 800 次、绝大多数空转，这两行合计约 1.3 MB/小时（2026-12-18 生产实测），
    每容器 30 MB 的轮转容量撑不到每天一次的外送：出事前的日志先被它们顶掉。
    任务做了事由任务自己记；任务在不在跑看 `celery inspect stats` 的 `total`（docs/runbook.md）。

    ⚠️ Celery 自己的重试（`self.retry`）也是 `celery.app.trace` 的 INFO。现在没有任务用它；
    以后要用，重试原因由任务自己以 WARNING 记。
    """
    for name in TASK_LIFECYCLE_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def create_celery_app(settings: Settings) -> Celery:
    if not settings.redis_url:
        raise RedisNotConfigured("BILLING_REDIS_URL is not configured.")

    app = Celery("acuven_billing", broker=settings.redis_url, include=TASK_MODULES)
    app.conf.update(
        task_ignore_result=True,
        result_backend=None,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        timezone="UTC",
        enable_utc=True,
        # broker 启动时不可用不该让 worker 直接退出 —— 容器编排下那只是
        # 无限重启；重试等它起来才是对的。
        broker_connection_retry_on_startup=True,
        # ⚠️ Celery 默认**劫持 root logger**，把 T0.3 装的 JSON handler 顶掉。
        # 不关掉的话，worker 打的是纯文本、API 打的是 JSON，集中日志里两半
        # 对不上，而且 worker 那半**完全不过脱敏**（§94）。这是实测发现的：
        # 起一次真 worker 才看得见，单元测试看不见。
        worker_hijack_root_logger=False,
        # 同理：默认会把 worker 的 stdout/stderr 重定向进 logger，print 出来的
        # 东西会绕过我们的 formatter。
        worker_redirect_stdouts=False,
        # ⚠️ 每派发一次就把调度状态落盘（默认是**每 3 分钟**才同步一次）。
        #
        # 这不是为了持久化，是为了**让 beat 有一个可探测的存活信号**：beat 自己
        # 不接受 `celery inspect ping`（那问的是 worker），而它崩掉是**静默故障** ——
        # 周期任务全停、API 一切正常、没有任何报错。改成每次派发都落盘之后，
        # `beat-schedule` 文件的 mtime 就成了「beat 上一次真的干活是什么时候」，
        # 容器健康检查拿它做判据（见 docker-compose.yml 的 celery-beat）。
        #
        # ⚠️ 默认值下这个信号**不够用**：实测连续观察三个 60 秒周期，mtime 停在
        # 第一次同步的时刻不动。拿默认行为做探针，等于给它一个 3 分钟的盲区，
        # 而且那个盲区的宽度是 celery 的内部默认值，我们改不了也看不见。
        beat_sync_every=1,
        # 周期任务在需要它们的那个任务里注册（对账扫描、状态轮询……）。
        # **不放示例条目** —— 示例条目会被真的跑起来。
        beat_schedule={
            "outbox-recovery": {
                "task": "app.tasks.outbox.recover",
                "schedule": OUTBOX_RECOVERY_SECONDS,
                # ⚠️ `expires` 比周期略短：beat 停了一小时再起来时，**不要**把
                # 攒下的几十次触发一口气全放出去 —— 它们做的是同一件事，
                # 只会让 worker 白白抢同一批行。
                "options": {"expires": OUTBOX_RECOVERY_SECONDS * 0.9},
            },
            "fx-fetch": {
                "task": "app.tasks.fx_fetch.fetch",
                "schedule": FX_FETCH_SCHEDULE,
                "options": {"expires": FX_FETCH_EXPIRES_SECONDS},
            },
            # 同一个任务、同一个周期的 N 个条目：同一时刻入队，prefetch 1 下落到不同的子进程。
            **{
                f"usage-billing-sweep-{slot}": {
                    "task": "app.tasks.usage_billing.bill_pending_events",
                    "schedule": USAGE_BILLING_SWEEP_SECONDS,
                    "options": {"expires": USAGE_BILLING_SWEEP_EXPIRES_SECONDS},
                }
                for slot in range(1, USAGE_BILLING_SWEEP_PARALLELISM + 1)
            },
            "usage-stale-recovery": {
                "task": "app.tasks.usage_billing.recover_stale_processing",
                "schedule": USAGE_STALE_RECOVERY_SECONDS,
                "options": {"expires": USAGE_STALE_RECOVERY_EXPIRES_SECONDS},
            },
            "status-webhook-dispatch": {
                "task": "app.tasks.status_webhook.dispatch",
                "schedule": STATUS_WEBHOOK_DISPATCH_SECONDS,
                "options": {"expires": STATUS_WEBHOOK_DISPATCH_EXPIRES_SECONDS},
            },
            "ai_api.deliver_due": {
                "task": "ai_api.deliver_due",
                "schedule": settings.ai_delivery_sweep_seconds,
                "options": {"expires": settings.ai_delivery_sweep_seconds * 0.9},
            },
            "wallet-reconciliation-step": {
                "task": "app.tasks.wallet_reconciliation.step",
                "schedule": WALLET_RECONCILIATION_STEP_SECONDS,
                "options": {"expires": WALLET_RECONCILIATION_STEP_EXPIRES_SECONDS},
            },
            "statements-generate-due": {
                "task": "app.tasks.statements.generate_due",
                "schedule": STATEMENTS_GENERATE_DUE_SCHEDULE,
                "options": {"expires": STATEMENTS_GENERATE_DUE_EXPIRES_SECONDS},
            },
            "payment-events-process-due": {
                "task": "app.tasks.payment_events.process_due",
                "schedule": settings.payment_event_poll_seconds,
                "options": {
                    "expires": settings.payment_event_poll_seconds
                    - PAYMENT_EVENTS_EXPIRES_MARGIN_SECONDS
                },
            },
            "payment-reconcile-due": {
                "task": "app.tasks.payment_reconcile.run_due",
                "schedule": settings.payment_reconcile_poll_seconds,
                "options": {
                    "expires": settings.payment_reconcile_poll_seconds
                    - PAYMENT_RECONCILE_EXPIRES_MARGIN_SECONDS
                },
            },
            "receipts-issue-missing": {
                "task": "app.tasks.receipts.issue_missing",
                "schedule": RECEIPT_SWEEP_SECONDS,
                "options": {"expires": RECEIPT_SWEEP_EXPIRES_SECONDS},
            },
            "retention-purge": {
                "task": "app.tasks.retention.purge",
                "schedule": RETENTION_PURGE_SCHEDULE,
                "options": {"expires": RETENTION_PURGE_EXPIRES_SECONDS},
            },
            "subscription-sweep": {
                "task": "app.tasks.subscriptions.sweep",
                "schedule": SUBSCRIPTION_SWEEP_SECONDS,
                "options": {"expires": SUBSCRIPTION_SWEEP_EXPIRES_SECONDS},
            },
        },
    )
    return app
