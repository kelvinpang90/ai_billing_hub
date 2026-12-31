"""A deploy cut off after the worker, beat and the frontend; is every cut covered (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。另外照一次正常部署的记录，核对会动容器的命令与 reload 每一类
都有切断的用例：脚本以后多出一类而没有用例时，这里失败。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from load import Target
from stack import CUTS, Stack


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    return stack.seed()


def test_every_command_that_touches_a_container_is_cut_somewhere(
    stack: Stack, target: Target
) -> None:
    outcome = stack.deploy(stack.versions.create("uninterrupted"))
    assert outcome.returncode == 0
    print(f"\nthe commands of a normal deploy: {outcome.moves}")
    unknown = [move for move in outcome.moves if move not in CUTS]
    assert not unknown, f"no case cuts the deploy off after these: {unknown}"

    # 清单里的每一类（正常部署用不到的也算）都要有用例点名
    cases = "".join(
        path.read_text(encoding="utf-8") for path in Path(__file__).parent.glob("test_cut_*.py")
    )
    assert [name for name in CUTS if f'"{name}"' not in cases] == []


def test_cut_off_after_the_worker_beat_and_the_frontend(stack: Stack, target: Target) -> None:
    version = stack.versions.create("all replaced")
    outcome = stack.cut_off_under_load(version, "others replaced", target)
    assert outcome.targets == ["api", "api-b", "both"]
