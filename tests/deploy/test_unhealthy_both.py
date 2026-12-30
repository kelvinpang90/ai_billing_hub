"""Both apis hang when the deploy begins, and a redeploy as the repair (AIH-TASK-346).

对应设计 #916 v11 §7「开始时一个不健康」一行的“都卡死”，与「重新部署同一版」一行。都卡死时没有好的
去处：流量留在 api，换好 api-b 就切过去，从那时起恢复。
"""

from __future__ import annotations

import pytest
from load import Load, Profile, Target
from stack import APIS, Stack, changed
from versions import Version

# 卡死期间每个请求都要拖到超时，发得慢些，免得积压几百个；恢复之后的请求照样够多
SLOWER = Profile(short_per_second=2, long_lanes=0, upload_lanes=0)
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


def test_a_deploy_repairs_a_stack_whose_apis_both_hang(
    stack: Stack, old: Version, target: Target
) -> None:
    stack.assert_serving(old)
    version = stack.versions.create("new")
    events_before = stack.usage_events()

    with Load("both-hung", target, SLOWER) as load:
        load.wait_until_answered()
        for service in APIS:
            stack.signal_api(service, "pause")
        outcome = stack.deploy(version)
    # 第二次确认的 reload 把流量切给第一个换好的接口
    recovered = outcome.confirmed(2)
    after = [result for result in load.results if result.started >= recovered]
    print(
        f"\ndeploy with both apis hung: {outcome.seconds:.0f}s\n{load.summary()}"
        f"\n  sent after the first new api served: {len(after)},"
        f" {sum(not result.ok for result in after)} failed"
    )

    assert outcome.returncode == 0
    assert "neither api is usable; the degraded api keeps serving" in outcome.log
    assert after
    stack.assert_billed_once(
        load, events_before, may_fail=lambda result: result.started < recovered
    )
    assert outcome.targets == ["api", "api-b", "both"]
    assert outcome.recreated == ["api-b", "api"]
    stack.assert_serving(version)
    stack.assert_both_answer(target, "after-both-hung")


def test_deploying_the_same_commit_again_repairs_a_hung_api(
    stack: Stack, old: Version, target: Target
) -> None:
    stack.start_by_hand(old)
    stack.assert_serving(old)
    before = stack.containers()
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load("same-commit", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        stack.signal_api("api", "pause")
        outcome = stack.deploy(old)
    pinned = outcome.confirmed()
    after = [result for result in load.results if result.started >= pinned]
    print(
        f"\nsame commit again with api hung: {outcome.seconds:.0f}s\n{load.summary()}"
        f"\n  sent after traffic was pinned to api-b: {len(after)},"
        f" {sum(not result.ok for result in after)} failed"
    )

    assert outcome.returncode == 0
    stack.assert_billed_once(load, events_before, may_fail=lambda result: result.started < pinned)
    # 镜像与配置都没变，compose 自己不会重建它们；脚本强制重建，卡死的才修得好
    assert set(APIS) <= set(changed(before, stack.containers()))
    stack.assert_serving(old)
    stack.assert_both_answer(target, "after-same-commit")
