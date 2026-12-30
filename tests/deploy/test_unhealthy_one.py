"""One api is already unhealthy when the deploy begins (AIH-TASK-346).

对应设计 #916 v11 §7「开始时一个不健康」一行的前三种：api 卡死、api-b 卡死（docker pause），api 的
/healthz/ai 返回 503 而 /healthz 正常。流量从第 5 步起固定到可用的那个，先换不可用的。

起始状态用 docker compose 直接拉起，不经部署脚本。卡死的那个仍会分到一半请求：确认固定流量之前发出的
请求允许失败，之后的必须全部成功。只跑短请求，拖着的长请求不是这里要看的。
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from load import Load, Profile, Target
from stack import APIS, Stack, changed
from versions import Fault, Version

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)


@pytest.fixture(scope="module")
def old(stack: Stack) -> Version:
    version = stack.versions.create("old")
    stack.start_by_hand(version)
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, old: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _deploy_with_one_unhealthy(
    stack: Stack, target: Target, name: str, bad: str, break_it: Callable[[], object]
) -> None:
    """`break_it` 在负载已经跑通之后执行；`bad` 是不可用的那个。"""
    good = next(service for service in APIS if service != bad)
    before = stack.containers()
    version = stack.versions.create(f"new {name}")
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load(name, target, ONLY_SHORT) as load:
        load.wait_until_answered()
        break_it()
        outcome = stack.deploy(version)
    pinned = outcome.confirmed()
    after = [result for result in load.results if result.started >= pinned]
    print(
        f"\ndeploy with {name}: {outcome.seconds:.0f}s\n{load.summary()}"
        f"\n  sent after traffic was pinned to {good}: {len(after)},"
        f" {sum(not result.ok for result in after)} failed"
    )

    assert outcome.returncode == 0
    assert after
    stack.assert_billed_once(load, events_before, may_fail=lambda result: result.started < pinned)
    # 先固定到可用的那个，换好不可用的才切过去：从没指向过还没换好的它
    assert outcome.targets == [good, bad, "both"]
    assert outcome.recreated == [bad, good]
    assert set(APIS) <= set(changed(before, stack.containers()))
    stack.assert_serving(version)
    stack.assert_both_answer(target, f"after-{name}")


@pytest.mark.parametrize("bad", APIS)
def test_a_hung_api_gets_no_traffic_from_the_first_reload_on(
    stack: Stack, old: Version, target: Target, bad: str
) -> None:
    stack.start_by_hand(old)
    stack.assert_serving(old)

    def hang() -> None:
        stack.signal_api(bad, "pause")
        container = stack.container(bad)
        assert container is not None and container.status == "paused"

    _deploy_with_one_unhealthy(stack, target, f"{bad}-hung", bad, hang)


def test_an_api_that_is_not_ready_for_ai_gets_no_traffic_from_the_first_reload_on(
    stack: Stack, target: Target
) -> None:
    unready = stack.versions.create("api not ready", fault=Fault("unready", ("api",)))
    stack.start_by_hand(unready)
    # Docker 只看 /healthz，所以看上去一切正常；只有直接检查认得出来
    stack.assert_serving(unready)

    _deploy_with_one_unhealthy(stack, target, "api-not-ready", "api", lambda: None)
