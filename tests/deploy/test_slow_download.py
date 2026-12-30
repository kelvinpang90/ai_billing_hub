"""Exports that are still being read when their api is told to stop (AIH-TASK-345).

对应设计 #916 v11 §7「摘流量超时」一行的下载部分。每个接口同时只做一个导出，所以两个导出同时在
下载，就是两个接口手上各有一个。从把流量移走的那次 reload 起慢慢读 100 秒：这时脚本已经等满 85 秒、
给接口发了停止信号，而接口的停机宽限还没用完，导出必须仍然完整。
"""

from __future__ import annotations

import time

import pytest
from load import Load, Profile, SlowDownload, Target
from stack import Events, On, Stack
from versions import Version

ROWS = 20_000  # 导出的上限
RELOAD = r"^compose exec -T billing_nginx nginx -s reload $"
READ_AFTER_THE_RELOAD = 100.0
STILL_WAITING = "nginx workers from before the reload are still running"
LOAD = Profile(upload_lanes=0)


@pytest.fixture(scope="module")
def first(stack: Stack) -> Version:
    version = stack.versions.create("first")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, first: Version) -> Target:
    stack.start_provider()
    return stack.seed()


@pytest.fixture(scope="module")
def query(stack: Stack, target: Target) -> str:
    with Load("template", target, Profile(long_lanes=0, upload_lanes=0)) as load:
        load.wait_until_answered()
    return stack.fill_export(ROWS)


def _id(stack: Stack, service: str) -> str:
    container = stack.container(service)
    assert container is not None, service
    return container.id


def _assert_outlived_the_signal(
    events: Events, container: str, released: float, downloads: list[SlowDownload]
) -> None:
    """The api was told to stop during the slow reading and stayed until the export was out."""
    signal, died = events.wait(container, "kill").at, events.wait(container, "die").at
    print(
        f"  told to stop {released - signal:.0f}s before the reading sped up,"
        f" exited {died - released:.1f}s after it"
    )
    assert signal < released < died
    for download in downloads:
        assert download.complete, download.summary()
        assert download.lines == ROWS + 1, download.summary()


def test_an_export_of_the_first_api_replaced_is_complete(
    stack: Stack, target: Target, query: str, first: Version
) -> None:
    stack.assert_serving(first)
    version = stack.versions.create("second")
    old = _id(stack, "api-b")
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()
    token = stack.customer_token()
    downloads = [SlowDownload(target, f"export {name}", query, token) for name in ("one", "two")]
    released: list[float] = []

    def read_slowly_then_finish() -> None:
        time.sleep(READ_AFTER_THE_RELOAD)
        released.append(time.time())
        for download in downloads:
            download.finish()

    with stack.events() as events, Load("export-first", target, LOAD) as load:
        load.wait_until_answered()
        for download in downloads:
            download.start()
        assert all(download.running for download in downloads), "each api should have one export"
        outcome = stack.deploy(version, on=[On(RELOAD, read_slowly_then_finish, nth=1)])
        for download in downloads:
            download.join()
        print(f"\ndeploy with an export on each api: {outcome.seconds:.0f}s")
        for download in downloads:
            print(download.summary())
        assert outcome.returncode == 0
        assert outcome.log.count(STILL_WAITING) == 1
        _assert_outlived_the_signal(events, old, released[0], downloads)
    print(load.summary())
    stack.assert_billed_once(load, events_before)
    stack.assert_serving(version)


def test_an_export_of_the_second_api_replaced_is_complete(
    stack: Stack, target: Target, query: str
) -> None:
    before = stack.containers()
    assert stack.nginx_target() == "both"
    assert all(item is not None and item.health == "healthy" for item in before.values())
    version = stack.versions.create("third")
    old = _id(stack, "api")
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()
    download = SlowDownload(target, "export while pinned", query, stack.customer_token())
    released: list[float] = []

    def read_slowly_then_finish() -> None:
        time.sleep(READ_AFTER_THE_RELOAD)
        released.append(time.time())
        download.finish()

    with stack.events() as events, Load("export-second", target, LOAD) as load:
        load.wait_until_answered()
        outcome = stack.deploy(
            version,
            on=[
                # 重建 api-b 时流量已经固定到 api，导出只能落在它手上
                On(r"^compose up .*--force-recreate api-b $", download.start),
                On(RELOAD, read_slowly_then_finish, nth=2),
            ],
        )
        download.join()
        print(f"\ndeploy with an export on api: {outcome.seconds:.0f}s\n{download.summary()}")
        assert outcome.returncode == 0
        assert outcome.log.count(STILL_WAITING) == 1
        _assert_outlived_the_signal(events, old, released[0], [download])
    print(load.summary())
    stack.assert_billed_once(load, events_before)
    stack.assert_serving(version)
