"""Large-request slots of the standard interface.

设计闸门 #911 v7 §2.5，§7「大请求名额」的单元部分。
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

import pytest

from app.ai_api.large_requests import LargeRequestsBusy, LargeRequestSlots

THRESHOLD = 1_048_576
LARGE = THRESHOLD + 1
WAIT = 0.2


def slots() -> LargeRequestSlots:
    return LargeRequestSlots(threshold_bytes=THRESHOLD, slots=2, wait_seconds=WAIT)


async def assert_exactly_two_slots(pool: LargeRequestSlots) -> None:
    """Two large requests get in together and a third is busy: neither more nor fewer slots."""
    assert pool.available == 2
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(pool.hold(LARGE))
        await stack.enter_async_context(pool.hold(LARGE))
        assert pool.available == 0
        with pytest.raises(LargeRequestsBusy):
            async with pool.hold(LARGE):
                pass
    assert pool.available == 2


async def hold_until(pool: LargeRequestSlots, entered: asyncio.Event, release: asyncio.Event):
    async with pool.hold(LARGE):
        entered.set()
        await release.wait()


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.parametrize("field", ["threshold_bytes", "slots", "wait_seconds"])
def test_limits_must_be_positive(field: str, value: int) -> None:
    limits = {"threshold_bytes": THRESHOLD, "slots": 2, "wait_seconds": WAIT, field: value}
    with pytest.raises(ValueError):
        LargeRequestSlots(**limits)


def test_a_length_equal_to_the_threshold_takes_no_slot() -> None:
    async def scenario() -> None:
        pool = slots()
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(pool.hold(LARGE))
            await stack.enter_async_context(pool.hold(LARGE))
            assert pool.available == 0
            # 名额全满时，恰好等于阈值的照样直接进来，也不占名额。
            async with pool.hold(THRESHOLD):
                assert pool.available == 0
            async with pool.hold(0):
                assert pool.available == 0
        assert pool.available == 2

    asyncio.run(scenario())


def test_a_large_request_takes_one_slot_and_returns_it() -> None:
    async def scenario() -> None:
        pool = slots()
        async with pool.hold(LARGE):
            assert pool.available == 1
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_the_third_large_request_waits_the_configured_time_then_is_busy() -> None:
    async def scenario() -> None:
        pool = slots()
        loop = asyncio.get_running_loop()
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(pool.hold(LARGE))
            await stack.enter_async_context(pool.hold(LARGE))
            started = loop.time()
            with pytest.raises(LargeRequestsBusy):
                async with pool.hold(LARGE):
                    pytest.fail("the third large request must not get a slot")
            assert loop.time() - started >= WAIT * 0.9
            assert pool.available == 0
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_a_waiting_request_gets_the_slot_once_one_is_returned() -> None:
    async def scenario() -> None:
        pool = slots()
        entered, release = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(hold_until(pool, entered, release))
        await entered.wait()
        async with pool.hold(LARGE):
            waiting_entered = asyncio.Event()
            waiting = asyncio.create_task(hold_until(pool, waiting_entered, asyncio.Event()))
            await asyncio.sleep(0)
            assert not waiting_entered.is_set()
            release.set()
            await first
            await asyncio.wait_for(waiting_entered.wait(), WAIT)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_cancelling_while_processing_returns_the_slot() -> None:
    async def scenario() -> None:
        pool = slots()
        entered = [asyncio.Event(), asyncio.Event()]
        tasks = [asyncio.create_task(hold_until(pool, event, asyncio.Event())) for event in entered]
        for event in entered:
            await event.wait()
        assert pool.available == 0
        for task in tasks:
            task.cancel()
        for task in tasks:
            with pytest.raises(asyncio.CancelledError):
                await task
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_an_exception_while_processing_returns_the_slot() -> None:
    async def scenario() -> None:
        pool = slots()
        for _ in range(3):
            with pytest.raises(RuntimeError):
                async with pool.hold(LARGE):
                    raise RuntimeError("provider failed")
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_cancelling_while_waiting_neither_takes_nor_returns_a_slot() -> None:
    async def scenario() -> None:
        pool = slots()
        entered = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()
        holders = [asyncio.create_task(hold_until(pool, event, release)) for event in entered]
        for event in entered:
            await event.wait()
        waiter_entered = asyncio.Event()
        waiter = asyncio.create_task(hold_until(pool, waiter_entered, asyncio.Event()))
        await asyncio.sleep(0.01)
        assert not waiter_entered.is_set()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # 等待途中被取消的那个没占名额，也不能多还一个。
        assert pool.available == 0
        release.set()
        await asyncio.gather(*holders)
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())


def test_cancelling_right_after_a_slot_is_handed_over_returns_it() -> None:
    async def scenario() -> None:
        pool = slots()
        entered = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()
        holders = [asyncio.create_task(hold_until(pool, event, release)) for event in entered]
        for event in entered:
            await event.wait()
        waiter_entered = asyncio.Event()
        waiter = asyncio.create_task(hold_until(pool, waiter_entered, asyncio.Event()))
        await asyncio.sleep(0.01)
        # 名额交给等待者的同一轮里取消它：交过去的名额必须还回来。
        release.set()
        await asyncio.gather(*holders)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await assert_exactly_two_slots(pool)

    asyncio.run(scenario())
