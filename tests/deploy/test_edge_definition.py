"""Another port for the edge proxy: refused by a merge, done by a release (AIH-TASK-349).

对应设计 #916 v11 §7「边缘 nginx 定义变化」一行。新版给它多发布一个端口，原来的端口留着，所以请求
从头到尾都发到同一个地址，看得出断了多久。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from load import Load, Target
from stack import APIS, HOST, Stack, changed, free_port
from versions import Version

COMPOSE = "docker-compose.yml"
PORT = '      - "${BILLING_HTTP_BIND:-127.0.0.1}:${BILLING_HTTP_PORT:-8080}:80"\n'


@pytest.fixture(scope="module")
def old(stack: Stack) -> Version:
    version = stack.versions.create("old")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, old: Version) -> Target:
    stack.start_provider()
    return stack.seed()


@pytest.fixture(scope="module")
def other(target: Target) -> Target:
    """The same customer, through the port that only the new version publishes."""
    return replace(target, port=free_port())


@pytest.fixture(scope="module")
def version(stack: Stack, other: Target) -> Version:
    text = (stack.directory / COMPOSE).read_text(encoding="utf-8")
    assert text.count(PORT) == 1
    added = f'      - "{HOST}:{other.port}:80"\n'
    return stack.versions.create("new port", files={COMPOSE: text.replace(PORT, PORT + added)})


def test_a_merge_is_refused(stack: Stack, old: Version, target: Target, version: Version) -> None:
    stack.assert_serving(old)
    containers, network, events_before = stack.containers(), stack.network(), stack.usage_events()
    with Load("merge", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\nmerge: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode not in (0, -9)
    assert "the definition of billing_nginx changed" in outcome.log
    assert "Refusing to deploy, nothing has been changed" in outcome.log
    assert set(outcome.moves) == {"nginx config checked"}
    assert (stack.containers(), stack.network()) == (containers, network)
    stack.assert_billed_once(load, events_before)


def test_a_release_recreates_it_without_touching_the_apis(
    stack: Stack, old: Version, target: Target, other: Target, version: Version
) -> None:
    stack.assert_serving(old)
    stack.wait_for_empty_outbox()
    before, network, events_before = stack.containers(), stack.network(), stack.usage_events()
    with stack.events() as events, Load("release", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version, manual=True)
        stopped = {
            name: events.wait(before[name].id, "kill").at for name in ("billing_nginx", *APIS)
        }

    assert outcome.returncode == 0
    gone = stopped["billing_nginx"]
    back = outcome.logged("billing_nginx is healthy$") + 1
    print(
        f"\nrelease: {outcome.seconds:.0f}s, the edge proxy was away for at most"
        f" {back - gone:.0f}s\n{load.summary()}"
    )
    # 重建它的那几秒没有入口，当时在途或发出的请求允许失败，其余必须成功
    stack.assert_billed_once(
        load,
        events_before,
        may_fail=lambda result: result.started < back and result.finished >= gone,
    )
    # 它好了以后才轮到两个接口，照平常那样一个一个换
    assert gone < back - 1 <= min(stopped[name] for name in APIS)
    assert outcome.moves.index("edge proxy started") < outcome.moves.index("api-b replaced")
    assert outcome.recreated == ["api-b", "api"]
    assert outcome.targets == ["api-b", "both"]
    assert {"billing_nginx", *APIS} <= set(changed(before, stack.containers()))
    assert not {"mysql", "redis"} & set(changed(before, stack.containers()))
    assert stack.network() == network
    stack.assert_serving(version)
    stack.assert_both_answer(other, "new-port")
