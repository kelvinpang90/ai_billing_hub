"""Neither api runs, and only one of the two new ones passes its checks (AIH-TASK-346).

对应设计 #916 v11 §7「只起来一个」一行。新镜像在 api 上的 /healthz/ai 返回 503，api-b 正常。没有回滚
版本时（首次部署）保留 api-b 在接；有回滚版本时先把 api 换回去、流量切过去，再换 api-b。故障只在健康
检查上，api 自己照样答得了 AI 请求：流量要是派错了，从供应商看到的来源地址就认得出来。
"""

from __future__ import annotations

import pytest
from load import Load, Profile, Target, ask
from stack import APIS, On, Outcome, Stack
from versions import Fault, Version

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)
API_NOT_READY = Fault("unready", ("api",))


@pytest.fixture(scope="module")
def first(stack: Stack) -> tuple[Version, Outcome]:
    """The first deploy into an empty environment, which has nothing to roll back to."""
    version = stack.versions.create("first", fault=API_NOT_READY)
    return version, stack.deploy(version)


@pytest.fixture(scope="module")
def target(stack: Stack, first: tuple[Version, Outcome]) -> Target:
    stack.start_provider()
    return stack.seed()


def test_without_a_rollback_version_the_api_that_passed_keeps_serving(
    stack: Stack, first: tuple[Version, Outcome], target: Target
) -> None:
    version, outcome = first
    print(f"\nfirst deploy, only api-b passes: {outcome.seconds:.0f}s")

    assert outcome.returncode not in (0, -9)
    assert "deploy: only api-b passed; traffic is pinned to it" in outcome.log
    assert "there is nothing to roll back to" in outcome.log
    assert outcome.recreated == ["api api-b"]
    assert outcome.targets[-1] == stack.nginx_target() == "api-b"
    for service in APIS:
        container = stack.container(service)
        assert container is not None and container.status == "running", service
        assert container.image == version.image, service

    answers = [ask(target, f"kept-{number}", 0) for number in range(20)]
    assert all(answer.ok for answer in answers), answers
    sources = stack.provider_sources()
    assert {stack.api_at(sources[answer.request_id]) for answer in answers} == {"api-b"}


def test_with_a_rollback_version_both_end_on_it(stack: Stack, target: Target) -> None:
    good = stack.versions.create("good")
    stack.start_by_hand(good)
    stack.assert_serving(good)
    # 用量也是经接口投递的：先等它清空，再停接口
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()
    version = stack.versions.create("only api-b passes", fault=API_NOT_READY)
    for service in APIS:
        stack.signal_api(service, "stop")

    passed: list[str] = []

    def note_the_api_that_passed() -> None:
        # 回滚开始换 api 的那一刻，接流量的还是新版的 api-b
        container = stack.container("api-b")
        assert container is not None and container.image == version.image
        passed.extend(stack.addresses("api-b"))

    with Load("only-one", target, ONLY_SHORT) as load:
        outcome = stack.deploy(
            version, on=[On(r"^compose up .*--force-recreate api $", note_the_api_that_passed)]
        )

    assert outcome.returncode not in (0, -9)
    assert "deploy: only api-b passed; traffic is pinned to it" in outcome.log
    # 开始时没有流量可固定；通过的是 api-b，然后照常逐个换
    assert outcome.targets == ["both", "api-b", "api", "both"]
    assert outcome.recreated == ["api api-b", "api", "api-b"]

    pinned = outcome.confirmed(2)
    # 切给换好的 api 是在确认之前不久生效的，往前让出确认的上限
    switched = outcome.logged("reloading nginx to send traffic to api$")
    after = [result for result in load.results if result.started >= pinned]
    only_one = [result for result in after if result.finished < switched]
    print(
        f"\ndeploy, only api-b passes: {outcome.seconds:.0f}s\n{load.summary()}"
        f"\n  sent after traffic was pinned to api-b: {len(after)},"
        f" {sum(not result.ok for result in after)} failed; {len(only_one)} of them were"
        " answered before the switch to the rolled back api"
    )
    assert only_one
    sources = stack.provider_sources()
    assert {sources[result.request_id] for result in only_one} <= set(passed)
    stack.assert_billed_once(load, events_before, may_fail=lambda result: result.started < pinned)
    stack.assert_serving(good)
    stack.assert_both_answer(target, "after-only-one")
