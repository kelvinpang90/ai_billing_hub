"""A configuration that nginx refuses to reload, deployed by a merge (AIH-TASK-346).

对应设计 #916 v11 §7「reload 返回 0 但没生效」一行的合并触发。限流区的 key 换了、大小没变：
检查能过，reload 命令返回 0，运行中的 nginx 却继续用旧配置。部署必须看出来并停下，不动任何接口。

再测一次 nginx 内存里还留着“只走 api”的情形：上次部署固定流量之后就断开了。这时 /nginx-target 在
reload 前后都回答要的值，只看它会误以为生效了。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import RELOAD, Kill, Stack, changed, edge_config
from versions import Version

NOT_IN_EFFECT = "the nginx configuration did not take effect with a reload"


@pytest.fixture(scope="module")
def first(stack: Stack) -> Version:
    version = stack.versions.create("first", files=edge_config("first", other_key=False))
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, first: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _assert_refused(stack: Stack, target: Target, name: str, running: str, serves: str) -> None:
    """Deploy the changed key by a merge; `running` and `serves` must stay as they are."""
    version = stack.versions.create(name, files=edge_config(name, other_key=True))
    before = stack.containers()
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load(name, target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\n{name}: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    assert NOT_IN_EFFECT in outcome.log
    assert "no api has been recreated" in outcome.log
    stack.assert_billed_once(load, events_before)
    assert outcome.recreated == [] and outcome.targets == []
    assert list(changed(before, stack.containers())) == []
    assert stack.edge_config_in_use() == running
    assert stack.nginx_target() == serves


def test_a_merge_deploy_stops_before_it_touches_an_api(
    stack: Stack, first: Version, target: Target
) -> None:
    stack.assert_serving(first)
    _assert_refused(stack, target, "merge", running="first", serves="both")
    stack.assert_serving(first)


def test_it_also_stops_when_nginx_still_sends_everything_to_api(
    stack: Stack, first: Version, target: Target
) -> None:
    interrupted = stack.versions.create(
        "interrupted", files=edge_config("interrupted", other_key=False)
    )
    before = stack.containers()
    assert stack.deploy(interrupted, kill=Kill(RELOAD)).returncode == -9
    stack.wait_for_nginx_target("api")
    assert list(changed(before, stack.containers())) == []

    _assert_refused(stack, target, "merge-pinned", running="interrupted", serves="api")
