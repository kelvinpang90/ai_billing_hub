"""Another subnet, released: the whole stack comes back on the new network (AIH-TASK-349).

对应设计 #916 v11 §7「手动放行后整栈恢复」与「网络定义变化，放行」的前两种：手动放行；AI 已经断着时
合并触发；放行后新版接口起不来，回滚到旧版。

换网络要停整栈、删全部容器，模拟供应商也在里面，它的计数随之清零。所以换的时候不发请求，
恢复之后再发。
"""

from __future__ import annotations

import pytest
from load import Target
from stack import APIS, Outcome, Stack, changed
from versions import Fault, Version

SUBNETS = ("10.202.0.0/24", "10.203.0.0/24")


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    # 留下几条用量，之后看它们还在不在
    stack.assert_both_answer(target, "first")
    return target


def _replace(stack: Stack, version: Version, subnet: str, *, manual: bool) -> Outcome:
    """Deploy onto another subnet: a new network, new containers and the same data."""
    stack.wait_for_empty_outbox()
    containers, network, kept = stack.containers(), stack.network(), stack.kept_data()
    outcome = stack.deploy(version, manual=manual)
    replaced = stack.network()
    assert replaced is not None and network is not None
    assert replaced.id != network.id and replaced.subnet == subnet != network.subnet
    assert outcome.moves.count("stack stopped") == outcome.moves.count("containers removed") == 1
    assert set(changed(containers, stack.containers())) == set(containers)
    assert stack.kept_data() == kept
    return outcome


def _assert_recovered(
    stack: Stack, version: Version, target: Target, name: str, outcome: Outcome
) -> None:
    """Everything runs `version`, finds each other by name, and AI requests succeed."""
    stack.assert_serving(version)
    stack.assert_names_resolve()
    stack.start_provider()
    events_before = stack.usage_events()
    asked = stack.assert_both_answer(target, name)
    stack.wait_for_empty_outbox()
    assert stack.usage_events() == events_before + asked
    print(f"\n{name}: {outcome.seconds:.0f}s, then {asked} requests, 0 failed")


def test_a_release_replaces_the_network(stack: Stack, target: Target) -> None:
    version = stack.versions.create("released", files=stack.on_subnet(SUBNETS[0]))
    outcome = _replace(stack, version, SUBNETS[0], manual=True)
    assert outcome.returncode == 0
    _assert_recovered(stack, version, target, "released", outcome)


def test_a_merge_replaces_the_network_when_ai_is_already_down(stack: Stack, target: Target) -> None:
    version = stack.versions.create("already down", files=stack.on_subnet(SUBNETS[1]))
    for service in APIS:
        stack.signal_api(service, "stop")
    outcome = _replace(stack, version, SUBNETS[1], manual=False)
    assert outcome.returncode == 0
    assert "there is no traffic to protect" in outcome.log
    _assert_recovered(stack, version, target, "already-down", outcome)


def test_a_new_version_that_does_not_start_is_rolled_back_on_the_new_network(
    stack: Stack, target: Target
) -> None:
    good = stack.versions.create("good")
    assert stack.deploy(good).returncode == 0
    bad = stack.versions.create("bad", files=stack.on_subnet(SUBNETS[0]), fault=Fault("start"))
    outcome = _replace(stack, bad, SUBNETS[0], manual=True)
    assert outcome.returncode not in (0, -9)
    assert f"rolled back to {good.image}; the deploy of {bad.sha} failed" in outcome.log
    _assert_recovered(stack, good, target, "rolled-back", outcome)
