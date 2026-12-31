"""A deploy cut off right after it started or recreated the edge proxy (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。入口停着，或 reload 没生效、由手动触发重建：那几秒 AI
本来就断着，只看再部署一次能不能恢复、数据还在不在；第二次都是合并触发。
"""

from __future__ import annotations

import pytest
from load import Target
from stack import Stack, edge_config


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    # 留下几条用量，之后看它们还在不在
    stack.assert_both_answer(target, "first")
    stack.wait_for_empty_outbox()
    return target


def test_cut_off_after_a_stopped_edge_proxy_was_started(stack: Stack, target: Target) -> None:
    files = edge_config("started", other_key=False)
    version = stack.versions.create("edge started", files=files)
    kept = stack.kept_data()
    stack.compose("stop", "billing_nginx")
    stack.cut_off(version, "edge proxy started")
    stack.redeploy(version)
    assert stack.kept_data() == kept
    stack.assert_both_answer(target, "after-started")


def test_cut_off_after_the_edge_proxy_was_recreated(stack: Stack, target: Target) -> None:
    files = edge_config("recreated", other_key=True)
    version = stack.versions.create("edge recreated", files=files)
    stack.wait_for_empty_outbox()
    kept = stack.kept_data()
    stack.cut_off(version, "edge proxy recreated", manual=True)
    stack.redeploy(version)
    assert stack.kept_data() == kept
    stack.assert_both_answer(target, "after-recreated")
    assert stack.edge_config_in_use() == "recreated"
