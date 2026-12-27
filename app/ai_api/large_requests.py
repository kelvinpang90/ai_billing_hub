"""Per-process slots for large standard-interface requests (设计闸门 #911 v7 §2.5).

`Content-Length` 超过阈值的算大请求，每个进程同时最多处理配置的个数，最多等配置的秒数，
等不到抛 `LargeRequestsBusy`（由路由映射成 503 `AI_BUSY`）。名额从读请求体之前占到
Anthropic 应答或失败为止；正常结束、异常与取消（包括等待途中取消）都归还，且只归还一次。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class LargeRequestsBusy(Exception):
    """No large-request slot became free within the configured wait."""


class LargeRequestSlots:
    """One instance per process; limits come from the constructor, not from settings at import."""

    def __init__(self, *, threshold_bytes: int, slots: int, wait_seconds: float) -> None:
        if threshold_bytes <= 0 or slots <= 0 or wait_seconds <= 0:
            raise ValueError("threshold_bytes, slots and wait_seconds must be positive")
        self._threshold_bytes = threshold_bytes
        self._slots = slots
        self._wait_seconds = wait_seconds
        self._semaphore = asyncio.Semaphore(slots)
        self._in_use = 0

    @property
    def available(self) -> int:
        """Slots not held right now."""
        return self._slots - self._in_use

    @asynccontextmanager
    async def hold(self, content_length: int) -> AsyncIterator[None]:
        """Hold a slot for a declared length above the threshold; pass smaller ones straight in."""
        if content_length <= self._threshold_bytes:
            yield
            return
        try:
            async with asyncio.timeout(self._wait_seconds):
                await self._semaphore.acquire()
        except TimeoutError:
            raise LargeRequestsBusy from None
        # 等待途中取消时 `acquire` 自己不占名额（得到后才被取消的也由它交还），走不到这里。
        self._in_use += 1
        try:
            yield
        finally:
            self._in_use -= 1
            self._semaphore.release()
