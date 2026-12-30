"""A configuration that nginx refuses to reload, deployed by hand (AIH-TASK-346).

对应设计 #916 v11 §7「reload 返回 0 但没生效」一行的手动触发：重建边缘 nginx，新配置生效，
部署照常做完。重建的那几秒没有入口，当时在途或发出的请求允许失败，其余必须成功。

再测一次 nginx 内存里还留着“只走 api”的情形，见 test_reload_merge.py：结果相同，且 api 在流量
切走之前没有被重建。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import APIS, RELOAD, Kill, Stack, changed, edge_config
from versions import Version


@pytest.fixture(scope="module")
def first(stack: Stack) -> Version:
    version = stack.versions.create("first", files=edge_config("first", other_key=False))
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, first: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _assert_released(stack: Stack, target: Target, name: str, *, other_key: bool) -> None:
    """Deploy a changed key by hand, which recreates the edge proxy and then goes on as usual."""
    version = stack.versions.create(name, files=edge_config(name, other_key=other_key))
    before = stack.containers()
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load(name, target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version, manual=True)

    assert outcome.returncode == 0
    gone = outcome.logged("recreating billing_nginx because the reload did not take effect")
    back = outcome.logged("billing_nginx was recreated and sends traffic to api$") + 1
    print(
        f"\n{name}: {outcome.seconds:.0f}s, the edge proxy was away for at most {back - gone:.0f}s"
        f"\n{load.summary()}"
    )
    stack.assert_billed_once(
        load,
        events_before,
        may_fail=lambda result: result.started < back and result.finished >= gone,
    )
    # api 一直接着流量，直到 api-b 换好、切过去之后才轮到它
    assert outcome.recreated == ["billing_nginx", "api-b", "api"]
    assert outcome.targets == ["api-b", "both"]
    assert {"billing_nginx", *APIS} <= set(changed(before, stack.containers()))
    assert stack.edge_config_in_use() == name
    stack.assert_serving(version)
    stack.assert_both_answer(target, f"after-{name}")


def test_a_manual_deploy_recreates_the_edge_proxy_and_succeeds(
    stack: Stack, first: Version, target: Target
) -> None:
    stack.assert_serving(first)
    _assert_released(stack, target, "manual", other_key=True)


def test_it_does_the_same_when_nginx_still_sends_everything_to_api(
    stack: Stack, target: Target
) -> None:
    interrupted = stack.versions.create(
        "interrupted", files=edge_config("interrupted", other_key=True)
    )
    before = stack.containers()
    assert stack.deploy(interrupted, kill=Kill(RELOAD)).returncode == -9
    stack.wait_for_nginx_target("api")
    assert list(changed(before, stack.containers())) == []

    # 内存里现在是换过的 key，所以换回原来的同样 reload 不了
    _assert_released(stack, target, "manual-pinned", other_key=False)
