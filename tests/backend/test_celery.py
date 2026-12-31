"""Celery wiring and the defaults that protect the financial invariants."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from celery.schedules import crontab

from app.core.celery_app import (
    TASK_LIFECYCLE_LOGGERS,
    TASK_MODULES,
    USAGE_BILLING_SWEEP_PARALLELISM,
    RedisNotConfigured,
    create_celery_app,
    quiet_task_lifecycle_logs,
)
from app.core.config import Settings
from app.tasks.ping import ping

MEMORY_BROKER = "memory://"
# 设计闸门 #522 v4：`usage-billing-sweep-1` … `usage-billing-sweep-N`。
SWEEP_ENTRIES = [
    f"usage-billing-sweep-{slot}" for slot in range(1, USAGE_BILLING_SWEEP_PARALLELISM + 1)
]
TEST_REDIS_URL = os.environ.get("BILLING_TEST_REDIS_URL", "")

needs_redis = pytest.mark.skipif(
    not TEST_REDIS_URL,
    reason="BILLING_TEST_REDIS_URL is not set; broker tests need a real Redis",
)


@pytest.fixture
def celery_app():
    return create_celery_app(Settings(redis_url=MEMORY_BROKER))


def test_worker_refuses_to_start_without_a_broker() -> None:
    """API 没配数据库要能起（存活探针），worker 没配 broker 不能起 —— 它没有存在意义。"""
    with pytest.raises(RedisNotConfigured):
        create_celery_app(Settings(redis_url=""))


def test_results_are_not_stored_in_redis(celery_app) -> None:
    """Invariant 14：丢了 Redis 不能摧毁已持久化的财务工作。

    结果放 Redis 会让人依赖它做判断，而 Redis 是可丢的。任务的产出必须落库，
    落不了库就是这个任务没做完。
    """
    assert celery_app.conf.task_ignore_result is True
    assert celery_app.conf.result_backend is None


def test_worker_crash_redelivers_instead_of_losing_the_message(celery_app) -> None:
    """acks_late + reject_on_worker_lost：被 kill 时消息回队列，不是「已 ack 没做完」。

    代价是任务必须幂等 —— 对这个系统本来就是硬要求（Invariant 2/3）。
    """
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    # 配合 acks_late：预取多了，一个 worker 崩掉会让一批消息同时重投。
    assert celery_app.conf.worker_prefetch_multiplier == 1


def test_pickle_is_not_accepted(celery_app) -> None:
    """pickle 反序列化 = 允许 broker 上的任意代码在 worker 里执行。"""
    assert celery_app.conf.accept_content == ["json"]
    assert celery_app.conf.task_serializer == "json"
    assert "pickle" not in celery_app.conf.accept_content


def test_worker_does_not_hijack_our_json_logging(celery_app) -> None:
    """Celery 默认劫持 root logger，把 T0.3 装的 JSON handler 顶掉。

    不关的话，worker 打纯文本、API 打 JSON，集中日志里两半对不上，**而且
    worker 那半完全不过脱敏**（§94）。这是起一次真 worker 才看得见的。
    """
    assert celery_app.conf.worker_hijack_root_logger is False
    assert celery_app.conf.worker_redirect_stdouts is False


@pytest.fixture
def lifecycle_levels():
    """这两个 logger 是进程全局的：用完还原，不影响别的用例。"""
    loggers = [logging.getLogger(name) for name in TASK_LIFECYCLE_LOGGERS]
    before = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, before, strict=True):
        logger.setLevel(level)


def test_the_worker_logs_failures_but_not_every_routine_task(lifecycle_levels, caplog) -> None:
    """⚠️ 成功的任务逐条写日志时约 1.3 MB/小时，轮转容量撑不到每天一次的外送，
    出事前的日志先被顶掉（disk 维度因此从 2026-12-11 起几乎每轮都报）。

    起一个真 worker（内存 broker）跑：压掉的只能是例行的两行，失败与任务自己的日志都要在。
    """
    app = Celery("lifecycle-logs", broker=MEMORY_BROKER, set_as_current=False)
    app.conf.update(
        task_ignore_result=True, worker_hijack_root_logger=False, worker_redirect_stdouts=False
    )
    own = logging.getLogger("tests.lifecycle_logs")

    @app.task(name="lifecycle.ok")
    def ok() -> None:
        own.info("the task did something")

    @app.task(name="lifecycle.broken")
    def broken() -> None:
        raise RuntimeError("boom")

    drained = threading.Event()

    @app.task(name="lifecycle.last")
    def last() -> None:
        drained.set()

    def run_both() -> list[logging.LogRecord]:
        caplog.clear()
        drained.clear()
        with start_worker(app, pool="solo", perform_ping_check=False, loglevel="INFO"):
            ok.delay()
            broken.delay()
            # solo 池一个一个跑：轮到最后这个时，前两个连同它们的日志都已经完了。
            last.delay()
            assert drained.wait(timeout=30)
        return [r for r in caplog.records if r.name in (*TASK_LIFECYCLE_LOGGERS, own.name)]

    caplog.set_level(logging.INFO)
    # 对照：不压时两行都在 —— Celery 换了 logger 名字，这里先红。
    noisy = {(r.name, r.levelno) for r in run_both()}
    assert {(name, logging.INFO) for name in TASK_LIFECYCLE_LOGGERS} <= noisy

    quiet_task_lifecycle_logs()
    records = run_both()
    assert sorted((r.name, r.levelno) for r in records) == [
        ("celery.app.trace", logging.ERROR),
        (own.name, logging.INFO),
    ]
    failure = next(r for r in records if r.levelno == logging.ERROR)
    assert "lifecycle.broken" in failure.getMessage() and "boom" in failure.getMessage()


def test_the_worker_entry_point_quiets_the_routine_task_logs() -> None:
    """上一条用例测的是函数本身；这里确认 `-A app.worker` 真的调用了它。"""
    code = (
        "import logging, app.worker\n"
        "from app.core.celery_app import TASK_LIFECYCLE_LOGGERS as names\n"
        "print(*(logging.getLogger(n).level for n in names), logging.getLogger().level)"
    )
    env = {**os.environ, "BILLING_REDIS_URL": MEMORY_BROKER, "BILLING_LOG_LEVEL": "INFO"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == [str(logging.WARNING), str(logging.WARNING), str(logging.INFO)]


def test_schedule_runs_on_utc(celery_app) -> None:
    """spec §109：时间戳存 UTC。beat 的调度时刻要和账本时间同一个基准。"""
    assert celery_app.conf.timezone == "UTC"
    assert celery_app.conf.enable_utc is True


def test_the_periodic_tasks_include_the_ai_usage_delivery_sweep(
    celery_app,
) -> None:
    """周期条目只放**真的需要跑**的那些，不放示例条目（示例条目会被真的跑起来）。

    ⚠️ T0.8d 之前这里断言的是「beat 为空」。outbox 那一条不是可选的：
    没有这个扫描，Redis 一丢、或者 worker 在触发之后挂掉，那些 outbox 行就
    **永远躺在库里**没人再看一眼（Invariant 14），而用户那边只表现为没收到信。
    AIH-TASK-040 加了第二条：每天三次的 BNM 汇率拉取。AIH-TASK-032 加了用量计费的
    扫描与卡住回收（摄取端不入队，没有它们事件永远停在 RECEIVED）。AIH-TASK-051 加了
    状态 webhook 的 dispatch（待推送的状态只在库里，没有它什么都不会发出去）。
    """
    assert set(celery_app.conf.beat_schedule) == {
        "outbox-recovery",
        "fx-fetch",
        *SWEEP_ENTRIES,
        "usage-stale-recovery",
        "status-webhook-dispatch",
        "ai_api.deliver_due",
        "wallet-reconciliation-step",
        "statements-generate-due",
        "payment-events-process-due",
        "payment-reconcile-due",
        "receipts-issue-missing",
        "retention-purge",
        "subscription-sweep",
    }
    assert "usage-billing-sweep" not in celery_app.conf.beat_schedule
    entry = celery_app.conf.beat_schedule["outbox-recovery"]
    assert entry["task"] == "app.tasks.outbox.recover"


@pytest.mark.parametrize(
    ("name", "task", "every", "expires"),
    [
        *((name, "app.tasks.usage_billing.bill_pending_events", 10, 9) for name in SWEEP_ENTRIES),
        ("usage-stale-recovery", "app.tasks.usage_billing.recover_stale_processing", 60, 54),
    ],
)
def test_usage_billing_runs_every_10_seconds_and_recovers_every_60(
    celery_app, name: str, task: str, every: int, expires: int
) -> None:
    """设计闸门 #181 v2 §2：扫描每 10 秒（expires 9），卡住回收每 60 秒（expires 54）。

    `expires` 短于周期：beat 停摆后再起来，攒下的触发不一口气放出去
    （重叠运行安全，但白抢同一批行）。
    """
    entry = celery_app.conf.beat_schedule[name]

    assert entry["task"] == task
    assert entry["schedule"] == every
    assert entry["options"] == {"expires": expires}
    assert entry["options"]["expires"] < entry["schedule"]


def test_beat_sends_one_sweep_per_slot_and_one_stale_recovery(celery_app) -> None:
    """设计闸门 #522 v4 §7：扫描条目恰好 `USAGE_BILLING_SWEEP_PARALLELISM` 个
    （`usage-billing-sweep-1` … `-N`，同一个任务），卡住回收只有一个。"""
    assert isinstance(USAGE_BILLING_SWEEP_PARALLELISM, int)
    assert USAGE_BILLING_SWEEP_PARALLELISM >= 1
    assert USAGE_BILLING_SWEEP_PARALLELISM == 2
    schedule = celery_app.conf.beat_schedule
    sweeps = [
        name
        for name, entry in schedule.items()
        if entry["task"] == "app.tasks.usage_billing.bill_pending_events"
    ]
    assert sorted(sweeps) == sorted(SWEEP_ENTRIES)
    assert len(sweeps) == USAGE_BILLING_SWEEP_PARALLELISM
    recoveries = [
        name
        for name, entry in schedule.items()
        if entry["task"] == "app.tasks.usage_billing.recover_stale_processing"
    ]
    assert recoveries == ["usage-stale-recovery"]


def test_the_usage_billing_tasks_are_registered(celery_app) -> None:
    import app.tasks.usage_billing  # noqa: F401

    assert "app.tasks.usage_billing.bill_pending_events" in celery_app.tasks
    assert "app.tasks.usage_billing.recover_stale_processing" in celery_app.tasks


def test_the_status_webhook_dispatch_runs_every_15_seconds(celery_app) -> None:
    """设计闸门 #241 v6 §2「配置」：beat 间隔 15 秒、`expires = 14`。

    一次 dispatch 的预算 12 秒（`BILLING_STATUS_WEBHOOK_DISPATCH_BUDGET_SECONDS`）小于间隔；
    `expires` 短于周期：beat 停摆后再起来，攒下的触发不一口气放出去。
    """
    entry = celery_app.conf.beat_schedule["status-webhook-dispatch"]

    assert entry["task"] == "app.tasks.status_webhook.dispatch"
    assert entry["schedule"] == 15
    assert entry["options"] == {"expires": 14}
    assert entry["options"]["expires"] < entry["schedule"]
    assert Settings().status_webhook_dispatch_budget_seconds < entry["schedule"]


def test_the_status_webhook_task_is_registered(celery_app) -> None:
    import app.tasks.status_webhook  # noqa: F401

    assert "app.tasks.status_webhook.dispatch" in celery_app.tasks


def test_the_ai_usage_delivery_task_is_registered_and_expires_before_its_next_sweep(
    celery_app,
) -> None:
    import app.ai_api.delivery  # noqa: F401

    entry = celery_app.conf.beat_schedule["ai_api.deliver_due"]
    assert entry == {
        "task": "ai_api.deliver_due",
        "schedule": 10,
        "options": {"expires": 9},
    }
    assert "ai_api.deliver_due" in celery_app.tasks


def test_the_fx_fetch_runs_once_a_day_after_the_dataset_is_updated(celery_app) -> None:
    """设计闸门 #908 v1 §2「调度」：`crontab(minute=30, hour=9)`，expires 3600 秒。

    Celery 的时区是 UTC，所以是吉隆坡（固定 UTC+8）17:30。数据集当天的报价下午才更新
    （2026-12-18 实测 15:40），定得早会拿到前一天的。
    """
    entry = celery_app.conf.beat_schedule["fx-fetch"]

    assert entry["task"] == "app.tasks.fx_fetch.fetch"
    assert entry["schedule"] == crontab(minute=30, hour=9)
    assert entry["schedule"].minute == {30}
    assert entry["schedule"].hour == {9}
    assert entry["options"] == {"expires": 3600}


def test_the_fx_fetch_task_is_registered(celery_app) -> None:
    """Beat 发出去的名字必须有人认领，否则 worker 只会报 NotRegistered。"""
    # Importing the module registers its shared task, as the worker does through `include`.
    import app.tasks.fx_fetch  # noqa: F401

    assert "app.tasks.fx_fetch.fetch" in celery_app.tasks


def test_monthly_statements_are_generated_every_hour_on_the_hour(celery_app) -> None:
    """设计闸门 #565 v6 §2「Celery 任务」：`crontab(minute=0)`（与 `FX_FETCH_SCHEDULE` 同一写法），
    expires 3240 秒。所以「第 2 日 01:00 之后的第一个整点」就是 01:00 本身。"""
    entry = celery_app.conf.beat_schedule["statements-generate-due"]

    assert entry["task"] == "app.tasks.statements.generate_due"
    assert entry["schedule"] == crontab(minute=0)
    assert entry["schedule"].minute == {0}
    assert entry["schedule"].hour == set(range(24))
    assert entry["options"] == {"expires": 3240}
    assert entry["options"]["expires"] < 3600


def test_the_statements_task_is_registered(celery_app) -> None:
    import app.tasks.statements  # noqa: F401

    assert "app.tasks.statements" in celery_app.conf.include
    assert "app.tasks.statements.generate_due" in celery_app.tasks


def test_the_retention_purge_runs_daily_after_the_backup_and_the_log_shipping(celery_app) -> None:
    """设计闸门 #833 v7 §2「任务与配置」、§7「Beat」。

    每天 20:17 UTC（马来西亚 04:17），expires 3600 秒。
    马来西亚是固定 UTC+8：排在 03:17 的全量备份与 03:47 的日志外送之后。
    """
    entry = celery_app.conf.beat_schedule["retention-purge"]

    assert entry["task"] == "app.tasks.retention.purge"
    assert entry["schedule"] == crontab(minute=17, hour=20)
    assert entry["schedule"].minute == {17}
    assert entry["schedule"].hour == {20}
    assert [(hour + 8) % 24 for hour in entry["schedule"].hour] == [4]
    assert entry["options"] == {"expires": 3600}


def test_the_retention_task_is_registered(celery_app) -> None:
    import app.tasks.retention  # noqa: F401

    assert "app.tasks.retention" in celery_app.conf.include
    assert "app.tasks.retention.purge" in celery_app.tasks


def test_the_subscription_sweep_runs_every_60_seconds(celery_app) -> None:
    """设计闸门 #952 v9 §2.4：每 60 秒一次，`expires = 54` 短于周期。

    beat 停摆后再起来，攒下的触发不一口气放出去；重叠运行只有一次效果（每份订阅
    `SKIP LOCKED`、锁内重读，见 test_subscription_sweep.py）。
    """
    entry = celery_app.conf.beat_schedule["subscription-sweep"]

    assert entry["task"] == "app.tasks.subscriptions.sweep"
    assert entry["schedule"] == 60
    assert entry["options"] == {"expires": 54}
    assert entry["options"]["expires"] < entry["schedule"]


def test_the_subscription_sweep_task_is_registered(celery_app) -> None:
    import app.tasks.subscriptions  # noqa: F401

    assert "app.tasks.subscriptions" in celery_app.conf.include
    assert "app.tasks.subscriptions.sweep" in celery_app.tasks


def test_the_sweep_does_not_pile_up_while_beat_is_down(celery_app) -> None:
    """⚠️ beat 停了一小时再起来时，攒下的几十次触发**不该**一口气全放出去。

    它们做的是同一件事，只会让 worker 抢同一批行。`expires` 短于周期就让过期的
    那些自己消失 —— 没有它，一次 beat 重启会制造一波自己打自己的重复投递。
    """
    entry = celery_app.conf.beat_schedule["outbox-recovery"]

    assert entry["options"]["expires"] < entry["schedule"]


def test_task_modules_are_listed_explicitly(celery_app) -> None:
    """不用 autodiscover：它靠约定扫包，改了包名时只是**安静地少注册一个任务**。"""
    assert TASK_MODULES == [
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
    assert celery_app.conf.include == TASK_MODULES


def test_ping_returns_a_fresh_utc_timestamp() -> None:
    first = ping()

    assert first.endswith("+00:00")
    assert ping() >= first


@needs_redis
def test_dispatching_reaches_a_real_redis_queue() -> None:
    """eager 模式跑不到的那一半：序列化、连接、入队。

    不起 worker —— 只验消息**进得去队列**。worker 消费是 T0.6 起完整栈之后
    的事；这里要挡的是「配线错了，任务安静地没被投出去」。
    """
    import redis

    client = redis.from_url(TEST_REDIS_URL)
    queue = "t05-probe"
    client.delete(queue)

    app = create_celery_app(Settings(redis_url=TEST_REDIS_URL))
    app.send_task("app.tasks.ping", queue=queue)

    assert client.llen(queue) == 1
    client.delete(queue)
