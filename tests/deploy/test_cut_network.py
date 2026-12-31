"""A deploy cut off while it replaces the project network (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行。换网络要停整栈、删容器，只有手动触发才做。停完或删完之后断开，
AI 已经断了，合并触发也接着换完；停到一半断开、AI 还在时，合并触发必须拒绝且什么都不动。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import KINDS, Kill, Stack, changed

COMPOSE = "docker-compose.yml"
SUBNET = "        - subnet: 10.201.0.0/24\n"
GATEWAY = "          gateway: 10.201.0.1\n"


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    # 留下几条用量，之后看它们还在不在
    stack.assert_both_answer(target, "first")
    stack.wait_for_empty_outbox()
    return target


def _other_network(stack: Stack) -> dict[str, str]:
    """The compose file with another network definition: the gateway written out, or not.

    写的就是 docker 本来会选的那个地址，所以网络换了、地址段没变。
    """
    text = (stack.directory / COMPOSE).read_text(encoding="utf-8")
    assert text.count(SUBNET) == 1
    if GATEWAY in text:
        return {COMPOSE: text.replace(GATEWAY, "")}
    return {COMPOSE: text.replace(SUBNET, SUBNET + GATEWAY)}


def test_cut_off_halfway_through_the_stop_while_ai_still_answers(
    stack: Stack, target: Target
) -> None:
    version = stack.versions.create("half stopped", files=_other_network(stack))
    volumes, events_before = stack.kept_data()

    with Load("half-stopped", target) as load:
        load.wait_until_answered()
        half = Kill(KINDS["stack stopped"], instead="compose stop celery-beat")
        cut = stack.deploy(version, manual=True, kill=half)
        assert cut.returncode == -9 and cut.moves[-1] == "stack stopped"
        left = stack.containers()
        refused = stack.deploy(version)
        assert stack.containers() == left
    print(f"\nrefused by a merge: {refused.seconds:.0f}s\n{load.summary()}")

    stopped = [name for name, container in left.items() if container.status != "running"]
    assert stopped == ["celery-beat"]
    assert refused.returncode not in (0, -9)
    assert "Refusing to deploy, nothing has been changed" in refused.log
    assert set(refused.moves) <= {"nginx config checked", "dry run"}
    assert load.results and not load.failures, load.summary()
    # 手动触发会连模拟供应商的容器一起删掉，计数要先取
    calls = stack.provider_calls()
    assert {calls.get(result.request_id) for result in load.results} == {1}

    released = stack.deploy(version, manual=True)
    assert released.returncode == 0
    assert set(changed(left, stack.containers())) == set(left)
    stack.assert_serving(version)
    stack.wait_for_empty_outbox()
    assert stack.kept_data() == (volumes, events_before + len(load.results))
    stack.start_provider()
    stack.assert_both_answer(target, "after-half-stopped")


@pytest.mark.parametrize("name", ["stack stopped", "containers removed"])
def test_a_merge_finishes_the_replacement_once_ai_is_down(
    stack: Stack, target: Target, name: str
) -> None:
    version = stack.versions.create(name, files=_other_network(stack))
    stack.wait_for_empty_outbox()
    kept = stack.kept_data()
    stack.cut_off(version, name, manual=True)
    stack.redeploy(version)
    assert stack.kept_data() == kept
    stack.start_provider()
    stack.assert_both_answer(target, f"after-{name.replace(' ', '-')}")
