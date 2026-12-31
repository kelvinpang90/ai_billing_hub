"""A rollback cut off after it replaced its first api, then a repaired version (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行的回滚途中：新版在 api-b 上起不来，脚本开始回滚，把 api-b 换回
旧版之后断开。api 一直没被碰过、一直在接。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import KINDS, Kill, Stack
from versions import Fault


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    return stack.seed()


def test_the_repaired_version_deploys_after_a_rollback_was_cut_off(
    stack: Stack, target: Target
) -> None:
    bad = stack.versions.create("bad", fault=Fault("start"))
    repaired = stack.versions.create("repaired")
    events_before = stack.usage_events()

    with Load("rollback", target) as load:
        load.wait_until_answered()
        cut = stack.deploy(bad, kill=Kill(KINDS["api-b replaced"], 2))
        outcome = stack.redeploy(repaired)
    print(
        f"\nrollback cut off: {cut.seconds:.0f}s, repaired version: {outcome.seconds:.0f}s"
        f"\n{load.summary()}"
    )

    assert cut.returncode == -9
    assert "rolling back to" in cut.log
    assert cut.recreated == ["api-b", "api-b"] and cut.targets == ["api"]
    stack.assert_billed_once(load, events_before)
    assert outcome.targets == ["api", "api-b", "both"]
    stack.assert_both_answer(target, "after-rollback")
