"""A migration fails while AI is down: everything comes back on the old version (AIH-TASK-349).

对应设计 #916 v11 §7「换网络后迁移失败」一行。整栈已经停了（换网络停的，或本来就停着），迁移失败时
不能就地退出，要用回滚版本把服务都拉起来，而且不再跑迁移。每种情形都从空的数据卷开始。
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from load import Target
from stack import Outcome, Stack
from versions import MIGRATIONS, SCRATCH_TABLE, Version

SUBNET = "10.202.0.0/24"


@dataclass(frozen=True)
class Before:
    version: Version
    target: Target
    schema: str


@pytest.fixture(scope="module")
def old(stack: Stack) -> Version:
    return stack.versions.create("old")


@pytest.fixture
def before(stack: Stack, old: Version) -> Before:
    """The old version on new volumes, with a few billed requests."""
    stack.start_over()
    assert stack.volumes() == {}
    assert stack.deploy(old).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    stack.assert_both_answer(target, "first")
    stack.wait_for_empty_outbox()
    return Before(old, target, stack.schema())


def _assert_rolled_back(stack: Stack, before: Before, outcome: Outcome, events: int) -> None:
    """The deploy failed at the migration, and the rollback did not run one again."""
    assert outcome.returncode not in (0, -9)
    assert "migration failed; AI is down" in outcome.log
    assert f"rolled back to {before.version.image}; " in outcome.log
    assert outcome.moves.count("migrated") == 1
    assert "both apis replaced" in outcome.moves[outcome.moves.index("migrated") :]
    stack.assert_serving(before.version)
    stack.assert_names_resolve()
    assert stack.usage_events() == events
    stack.start_provider()
    asked = stack.assert_both_answer(before.target, "rolled-back")
    stack.wait_for_empty_outbox()
    assert stack.usage_events() == events + asked
    print(f"\n{outcome.seconds:.0f}s, then {asked} requests, 0 failed")


@pytest.mark.parametrize("after_one", [False, True], ids=["the first", "after one that worked"])
def test_on_a_new_network(stack: Stack, before: Before, after_one: bool) -> None:
    files = stack.on_subnet(SUBNET) | stack.versions.fails(after_one=after_one)
    version = stack.versions.create(f"fails, {after_one=}", files=files)
    assert sum(path.startswith(MIGRATIONS) for path in files) == 1 + after_one
    events, network = stack.usage_events(), stack.network()

    outcome = stack.deploy(version, manual=True)

    assert "stack stopped" in outcome.moves
    replaced = stack.network()
    assert replaced is not None and network is not None
    assert replaced.id != network.id and replaced.subnet == SUBNET
    _assert_rolled_back(stack, before, outcome, events)
    schema = stack.schema()
    if after_one:
        # 前一条已经写下版本，它建的表也在
        assert schema.splitlines()[0] == "deploy_test_add" and SCRATCH_TABLE in schema
    else:
        assert schema == before.schema


def test_when_the_whole_stack_was_already_down(stack: Stack, before: Before) -> None:
    version = stack.versions.create("fails, down", files=stack.versions.fails())
    events, network = stack.usage_events(), stack.network()
    stack.compose("stop")

    outcome = stack.deploy(version)

    assert "stack stopped" not in outcome.moves
    assert stack.network() == network
    _assert_rolled_back(stack, before, outcome, events)
    assert stack.schema() == before.schema
