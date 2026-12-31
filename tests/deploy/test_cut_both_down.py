"""A deploy cut off while it brings a stopped api pair or a stopped MySQL back (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。AI 本来就断着，只看再部署一次能不能恢复、数据还在不在；
合并触发就行。
"""

from __future__ import annotations

import pytest
from load import Target
from stack import APIS, Stack


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    # 留下几条用量，之后看它们还在不在
    stack.assert_both_answer(target, "first")
    stack.wait_for_empty_outbox()
    return target


def test_cut_off_after_both_apis_were_started_together(stack: Stack, target: Target) -> None:
    version = stack.versions.create("both started")
    kept = stack.kept_data()
    for service in APIS:
        stack.signal_api(service, "stop")
    stack.cut_off(version, "both apis replaced")
    stack.redeploy(version)
    assert stack.kept_data() == kept
    stack.assert_both_answer(target, "after-both")


def test_cut_off_after_mysql_was_started(stack: Stack, target: Target) -> None:
    version = stack.versions.create("mysql started")
    stack.wait_for_empty_outbox()
    kept = stack.kept_data()
    stack.compose("stop", "mysql")
    stack.cut_off(version, "mysql started")
    stack.redeploy(version)
    assert stack.kept_data() == kept
    stack.assert_both_answer(target, "after-mysql")
