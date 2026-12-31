"""A deploy cut off right after the second api was replaced (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。切断时 api 刚建好、还没验过，只有 api-b 在接。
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


def test_api_b_keeps_serving_and_api_is_replaced_again(stack: Stack, target: Target) -> None:
    version = stack.versions.create("second replaced")
    outcome = stack.cut_off_under_load(version, "api replaced", target)
    assert outcome.recreated == ["api", "api-b"]
    assert outcome.targets == ["api-b", "api", "both"]
