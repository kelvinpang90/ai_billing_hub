"""A new version that is bad on both apis is rolled back without losing a request (AIH-TASK-346).

对应设计 #916 v11 §7「新版本坏」一行：新镜像起不来；起得来但 /healthz/ai 返回 503。两种都在换第一个
接口时就停下，旧的那个一直接着流量。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import Stack, changed
from versions import Fault, Version


@pytest.fixture(scope="module")
def good(stack: Stack) -> Version:
    version = stack.versions.create("good")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, good: Version) -> Target:
    stack.start_provider()
    return stack.seed()


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("start", "api-b did not become healthy within"),
        ("unready", "api-b did not pass the direct check"),
    ],
)
def test_a_bad_version_is_rolled_back_and_no_request_fails(
    stack: Stack, good: Version, target: Target, kind: str, reason: str
) -> None:
    stack.assert_serving(good)
    before = stack.containers()
    version = stack.versions.create(f"bad {kind}", fault=Fault(kind))
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load(f"bad-{kind}", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\ndeploy of a bad version ({kind}): {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    assert reason in outcome.log
    stack.assert_billed_once(load, events_before)
    # 坏的那个换了又换回来；api 从头到尾没被动过，一直接着流量
    assert outcome.recreated == ["api-b", "api-b"]
    assert outcome.targets == ["api", "both"]
    assert list(changed(before, stack.containers())) == ["api-b"]
    stack.assert_serving(good)
    stack.assert_both_answer(target, f"after-bad-{kind}")
