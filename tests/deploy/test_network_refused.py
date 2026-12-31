"""Another subnet: a merge is refused, and so is a release while a stranger is on the network
(AIH-TASK-349).

对应设计 #916 v11 §7「网络定义变化，合并触发」与「网络定义变化，放行」的外来容器一种。网络定义的其他
字段由 tests/backend/test_deploy_network.py 按函数验过，这里只验整份脚本停在动手之前。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import Outcome, Stack
from versions import Version

SUBNET = "10.202.0.0/24"


@pytest.fixture(scope="module")
def old(stack: Stack) -> Version:
    version = stack.versions.create("old")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, old: Version) -> Target:
    stack.start_provider()
    return stack.seed()


@pytest.fixture(scope="module")
def moved(stack: Stack, target: Target) -> Version:
    return stack.versions.create("another subnet", files=stack.on_subnet(SUBNET))


def _refused(stack: Stack, version: Version, target: Target, name: str, *, manual: bool) -> Outcome:
    """The deploy fails before it touches anything, and no request notices."""
    stack.wait_for_empty_outbox()
    containers, network, events_before = stack.containers(), stack.network(), stack.usage_events()
    with Load(name, target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version, manual=manual)
    print(f"\n{name}: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    # 只到动手前的检查为止：没有迁移，也没有停、删或重建任何容器
    assert set(outcome.moves) == {"nginx config checked", "dry run"}
    assert stack.containers() == containers
    assert stack.network() == network
    stack.assert_billed_once(load, events_before)
    return outcome


def test_a_merge_is_refused(stack: Stack, old: Version, target: Target, moved: Version) -> None:
    stack.assert_serving(old)
    outcome = _refused(stack, moved, target, "merge", manual=False)
    assert "Refusing to deploy, nothing has been changed" in outcome.log
    stack.assert_serving(old)


def test_a_release_is_refused_while_a_foreign_container_is_on_the_network(
    stack: Stack, old: Version, target: Target, moved: Version
) -> None:
    stack.assert_serving(old)
    with stack.foreign_container() as foreign:
        outcome = _refused(stack, moved, target, "foreign", manual=True)
        assert stack.is_running(foreign)
    assert "refusing to replace" in outcome.log
    assert f"{stack.project}-foreign" in outcome.log
    stack.assert_serving(old)
