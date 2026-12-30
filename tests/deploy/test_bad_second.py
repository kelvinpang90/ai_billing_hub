"""The first api is replaced well, the second one turns out bad (AIH-TASK-346).

对应设计 #916 v11 §7「第二个换坏」一行。故障只在 api 上发生：api-b 换成新版、接了全部流量之后，api
才换坏。回滚要先把 api 换回旧版、流量切过去，再换 api-b。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import Stack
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


def test_a_bad_second_api_rolls_both_back_and_no_request_fails(
    stack: Stack, good: Version, target: Target
) -> None:
    stack.assert_serving(good)
    version = stack.versions.create("bad api", fault=Fault("start", ("api",)))
    events_before = stack.usage_events()

    with Load("bad-second", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\ndeploy with a bad second api: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    assert "api did not become healthy within" in outcome.log
    stack.assert_billed_once(load, events_before)
    assert outcome.recreated == ["api-b", "api", "api", "api-b"]
    assert outcome.targets == ["api", "api-b", "api", "both"]
    stack.assert_serving(good)
    stack.assert_both_answer(target, "after-bad-second")
