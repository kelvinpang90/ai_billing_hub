"""A deploy cut off once traffic is pinned, or once the first api is replaced (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。切断后只有 api 在接，第二次部署照样留着它、先换 api-b。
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


@pytest.mark.parametrize("name", ["reload to api", "api-b replaced"])
def test_api_keeps_serving_and_the_next_deploy_starts_over(
    stack: Stack, target: Target, name: str
) -> None:
    outcome = stack.cut_off_under_load(stack.versions.create(name), name, target)
    assert outcome.recreated == ["api-b", "api"]
    assert outcome.targets == ["api", "api-b", "both"]
