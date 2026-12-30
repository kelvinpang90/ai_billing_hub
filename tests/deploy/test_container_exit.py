"""One of the two apis goes away while requests are running (AIH-TASK-345).

对应设计 #916 v11 §7 的「重复调模型」「单个容器退出」两行。只跑短请求：停掉一个接口时，它手上的
长请求按设计由优雅停机做完，不是这里要看的；一个请求归哪个接口，按模拟供应商看到的来源地址认。
"""

from __future__ import annotations

import threading
import time

import pytest
from load import Load, Profile, Result, Target, ask
from stack import Event, Stack
from versions import Version

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)
SECONDS_AFTER_THE_STOP = 30


@pytest.fixture(scope="module")
def version(stack: Stack) -> Version:
    version = stack.versions.create("first")
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, version: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _in_hand(result: Result, signal: Event, died: Event) -> bool:
    """Sent before the container was gone and not answered when it was told to stop."""
    return result.started <= died.at and result.finished >= signal.at


def test_a_killed_api_loses_its_request_and_the_model_is_called_once(
    stack: Stack, target: Target, version: Version
) -> None:
    stack.assert_serving(version)
    stack.assert_both_answer(target, "before-kill")
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()
    answers: list[Result] = []
    held = threading.Thread(
        target=lambda: answers.append(ask(target, "killed-request", 20)), daemon=True
    )

    with stack.events() as events, Load("kill", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        held.start()
        deadline = time.monotonic() + 15
        while (source := stack.provider_sources().get("killed-request")) is None:
            assert time.monotonic() < deadline, "the request did not reach the provider"
            time.sleep(0.2)
        service = stack.api_at(source)
        assert service is not None, f"no api has the address {source}"
        container = stack.signal_api(service, "kill")
        signal, died = events.wait(container, "kill"), events.wait(container, "die")
        # 供应商本来要拖 20 秒才回答：这么快就有结果，只能是连接断了
        held.join(10)
        time.sleep(5)
    print(f"\nkilled {service}\n{load.summary()}\n  the held request: {answers}")

    assert len(answers) == 1, "the held request got no answer within 10s of the kill"
    assert answers[0].status == 424 and "AI_GATEWAY_UNAVAILABLE" in answers[0].error, answers
    # 等过它原定的回答时刻再数：多出来的一次调用不会藏在后面
    time.sleep(max(0.0, answers[0].started + 22 - time.time()))
    assert stack.provider_calls()["killed-request"] == 1
    stack.assert_billed_once(
        load, events_before, may_fail=lambda result: _in_hand(result, signal, died)
    )
    assert load.results[-1].started > died.at + 3
    stack.start_again(service)


def test_requests_go_on_after_one_api_is_stopped(
    stack: Stack, target: Target, version: Version
) -> None:
    stack.assert_serving(version)
    stack.assert_both_answer(target, "before-stop")
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with stack.events() as events, Load("stop", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        container = stack.signal_api("api", "stop")
        signal, died = events.wait(container, "kill"), events.wait(container, "die")
        time.sleep(SECONDS_AFTER_THE_STOP)
    after = [result for result in load.results if result.started > died.at]
    print(
        f"\nstopped api, it took {died.at - signal.at:.1f}s to exit\n{load.summary()}"
        f"\n  sent after it was gone: {len(after)}, {sum(not r.ok for r in after)} failed"
    )

    # 每秒 5 个，30 秒
    assert len(after) >= 5 * SECONDS_AFTER_THE_STOP * 0.9
    assert all(result.ok for result in after), load.summary()
    stack.assert_billed_once(
        load, events_before, may_fail=lambda result: _in_hand(result, signal, died)
    )
    stopped = stack.container("api")
    assert stopped is not None and (stopped.id, stopped.status) == (container, "exited")
    stack.start_again("api")
    stack.assert_serving(version)
