"""The subscription scan, every 60 seconds (design gate #952 v9 §2.4, §4; AIH-TASK-316).

**数据库是事实来源，Beat 只是触发**（INV-14）：消息不带内容，每一轮扫库里未结束的订阅，到期的续期、
转欠费、结束，并公布额度的变化。队列丢了、Beat 停了，恢复后第一轮接着做；停摆期间已公布的
`allowance_available` 保持不变（INV-1），见 docs/runbook.md「订阅扫描停止」。

重叠运行是安全的：每份订阅先 `SKIP LOCKED` 锁行、锁内重读再判定，续期另有
`(subscription_id, sequence)` 与账本来源两个唯一约束兜底。逻辑全在
app/services/subscription_sweep.py，这里只建连接池、记一行日志。
"""

from __future__ import annotations

import logging
from functools import lru_cache

from celery import shared_task
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.database import create_database_engine, create_session_factory
from app.services.auth import utc_now
from app.services.subscription_rules import ScanAction
from app.services.subscription_sweep import sweep_subscriptions

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _session_factory() -> sessionmaker[Session]:
    """One engine per worker process (同 app/tasks/outbox.py)."""
    return create_session_factory(create_database_engine(get_settings()))


@shared_task(name="app.tasks.subscriptions.sweep")
def sweep() -> int:
    """Beat entry point. Returns how many subscriptions changed state or were charged."""
    result = sweep_subscriptions(_session_factory(), clock=utc_now)
    # 只记数量，不记客户与金额（§6）。
    counts = {action.value: count for action, count in sorted(result.actions.items())}
    acted = sum(
        count for action, count in result.actions.items() if action is not ScanAction.UNCHANGED
    )
    if acted or result.failed:
        logger.info(
            "Subscription scan finished",
            extra={
                "candidates": result.candidates,
                "skipped": result.skipped,
                "failed": result.failed,
                **counts,
            },
        )
    return acted


__all__ = ["sweep"]
