"""Last step of an api shutdown: let the kernel deliver what is already written.

uvicorn 的优雅停机只等到「响应都交给了内核」。慢速下载的最后几 MB 这时还在内核的发送缓冲区里；
进程一退出，容器的网络随之拆除，那一段就丢了，客户端收到截断的文件。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

API_PORT = 8000  # Dockerfile 的 --port
# 健康的慢速下载也不是匀速收的：经两层 nginx 每秒 50 KB 时，实测两次进展最长隔 21.8 秒。
# 60 秒是 nginx 自己的上限（send_timeout 默认值），客户端那么久一点没收，它就先断开了。
# 总时长由容器的停机宽限（compose 的 stop_grace_period）封顶。
STALLED_AFTER_SECONDS = 60.0
POLL_SECONDS = 0.1
TCP_TABLE = Path("/proc/net/tcp")


def unsent_bytes(port: int) -> int:
    """Bytes written to connections of `port` that the peer has not acknowledged.

    已经被进程关掉、内核还在发的连接也列在这张表里。没有这张表的系统（本机开发）按 0 算。
    """
    try:
        rows = TCP_TABLE.read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return 0
    total = 0
    for row in rows:
        _, local, _, _, queues, *_ = row.split()
        if int(local.rpartition(":")[2], 16) == port:
            total += int(queues.partition(":")[0], 16)
    return total


async def wait_until_sent(
    port: int = API_PORT, stalled_after_seconds: float = STALLED_AFTER_SECONDS
) -> None:
    """Return once everything is delivered, or once no peer has taken anything for a while."""
    remaining = unsent_bytes(port)
    progress_at = time.monotonic()
    while remaining:
        if time.monotonic() - progress_at >= stalled_after_seconds:
            logger.warning(
                "api shutdown: %d bytes were not delivered, no progress for %.0fs",
                remaining,
                stalled_after_seconds,
            )
            return
        await asyncio.sleep(POLL_SECONDS)
        before, remaining = remaining, unsent_bytes(port)
        if remaining != before:
            progress_at = time.monotonic()
