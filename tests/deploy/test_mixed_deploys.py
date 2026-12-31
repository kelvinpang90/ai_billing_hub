"""Another version deployed while the two apis run different ones (AIH-TASK-348).

对应设计 #916 v11 §7「版本不一致时部署另一版」的（a）与「版本不一致时部署失败」两行。起始状态：部署
N 时在流量切给 api-b 之后断开，api 是 N-1、api-b 是 N、只有 api-b 在接。这里的 N+1 没有删除迁移。
"""

from __future__ import annotations

import pytest
from load import Load, Profile, Target
from stack import Stack
from versions import Fault, Version

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)


@pytest.fixture(scope="module")
def before(stack: Stack) -> Version:
    version = stack.versions.create("first n-1")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, before: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def test_a_later_version_deploys_onto_two_different_ones(
    stack: Stack, before: Version, target: Target
) -> None:
    stack.assert_serving(before)
    version = stack.versions.create("n")
    later = stack.versions.create("n+1")
    events_before = stack.usage_events()

    with Load("later", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        stack.mix_versions(before, version)
        outcome = stack.redeploy(later)
    print(f"\nn+1 onto n-1 and n: {outcome.seconds:.0f}s\n{load.summary()}")

    stack.assert_billed_once(load, events_before)
    # 留着在接的 api-b，先换 api
    assert outcome.recreated == ["api", "api-b"]
    assert outcome.targets == ["api-b", "api", "both"]
    stack.assert_both_answer(target, "after-later")


def test_a_bad_later_version_leaves_everything_on_the_rollback_version(
    stack: Stack, target: Target
) -> None:
    good = stack.versions.create("second n-1")
    stack.redeploy(good)
    version = stack.versions.create("second n")
    bad = stack.versions.create("bad n+1", fault=Fault("start"))
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load("bad-later", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        stack.mix_versions(good, version)
        outcome = stack.deploy(bad)
    print(f"\nbad n+1 onto n-1 and n: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    assert f"rolled back to {good.image}" in outcome.log
    stack.assert_billed_once(load, events_before)
    # 回滚版本是上次成功的 N-1，不是正在接流量的 N：两个接口都要换回去
    assert outcome.recreated == ["api", "api", "api-b"]
    assert outcome.targets == ["api-b", "api", "both"]
    stack.assert_serving(good)
    stack.assert_both_answer(target, "after-bad-later")
