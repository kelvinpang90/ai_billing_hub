"""A deploy cut off right after traffic was switched, or after it was unpinned (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。切换之后新的 api-b 在接、api 还是旧的，第二次部署要留着
api-b、先换 api；取消固定之后两个都是新的、都在接，第二次就是一次平常的部署。
"""

from __future__ import annotations

import pytest
from load import Target
from stack import Stack


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    return stack.seed()


def test_cut_off_after_the_switch(stack: Stack, target: Target) -> None:
    version = stack.versions.create("switched")
    outcome = stack.cut_off_under_load(version, "reload to api-b", target)
    assert outcome.recreated == ["api", "api-b"]
    assert outcome.targets == ["api-b", "api", "both"]


def test_cut_off_after_the_unpinning(stack: Stack, target: Target) -> None:
    version = stack.versions.create("unpinned")
    outcome = stack.cut_off_under_load(version, "reload to both", target)
    assert outcome.recreated == ["api-b", "api"]
    assert outcome.targets == ["api", "api-b", "both"]
