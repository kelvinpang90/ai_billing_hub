"""The first deploy into an empty environment, and a normal deploy under load (AIH-TASK-343).

对应设计 #916 v11 §7 的「空环境首次部署」「部署中断 AI」「测试本身有效」三行。用例共用一个栈、按书写
顺序跑：首次部署 → 持续请求中部署下一版 → 同样的负载、但部署脚本不等旧工作进程退出。
"""

from __future__ import annotations

import re

import pytest
from load import KINDS, Load, Target
from stack import APIS, Kill, Outcome, Stack, changed
from versions import Fault, Version, run

ROLLOUT = "deploy/lib/rollout.sh"
WAIT_FOR_OLD_WORKERS = "        edge_wait_old_workers || rc=$?\n"
# 部署脚本每确认一次 reload 生效写一行，指向是它从运行中的 nginx 读到的
CONFIRMED = re.compile(r"the reload took effect: .* /nginx-target answers (\S+)")
RECREATED = re.compile(r"^compose up .*--force-recreate (.+?) ?$")
UNTOUCHED = ("mysql", "redis", "billing_nginx")


def _assert_all_healthy(stack: Stack, version: Version) -> None:
    containers = stack.containers()
    assert set(containers) >= {*APIS, *UNTOUCHED, "celery-worker", "celery-beat", "frontend"}
    for service, container in containers.items():
        assert container is not None, f"{service} does not exist"
        assert (container.status, container.health) == ("running", "healthy"), service
    for service in (*APIS, "celery-worker", "celery-beat"):
        assert containers[service].image == version.image, service
    assert containers["frontend"].image == version.frontend_image
    assert stack.nginx_target() == "both"


def _recreated(outcome: Outcome) -> list[str]:
    return [match[1] for line in outcome.commands if (match := RECREATED.match(line))]


@pytest.fixture(scope="module")
def first(stack: Stack) -> tuple[Version, Outcome]:
    version = stack.versions.create("first")
    outcome = stack.deploy(version)
    assert outcome.returncode == 0, "the first deploy failed"
    return version, outcome


@pytest.fixture(scope="module")
def target(stack: Stack, first: tuple[Version, Outcome]) -> Target:
    stack.start_provider()
    return stack.seed()


def test_the_first_deploy_into_an_empty_environment_brings_everything_up(
    stack: Stack, first: tuple[Version, Outcome]
) -> None:
    version, outcome = first
    _assert_all_healthy(stack, version)
    assert "(first deploy)" in outcome.log
    # 从 registry 真拉，不在部署时构建；清理悬空镜像的那条只记录不转发
    assert any(line.startswith("compose pull ") for line in outcome.commands)
    assert "image prune -f " in outcome.commands
    print(f"\nfirst deploy: {outcome.seconds:.0f}s")


def test_a_normal_deploy_fails_no_request_and_bills_each_once(stack: Stack, target: Target) -> None:
    version = stack.versions.create("second")
    before = stack.containers()
    events_before = stack.usage_events()

    with Load("normal", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\nnormal deploy: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode == 0
    assert not load.failures, load.summary()
    assert {result.kind for result in load.results} == set(KINDS)
    sent = {result.request_id: 1 for result in load.results}
    calls = stack.provider_calls()
    assert {name: count for name, count in calls.items() if name.startswith("normal-")} == sent
    stack.wait_for_empty_outbox()
    assert stack.usage_events() - events_before == len(sent)

    _assert_all_healthy(stack, version)
    assert set(changed(before, stack.containers())) == set(before) - set(UNTOUCHED)
    assert CONFIRMED.findall(outcome.log) == ["api", "api-b", "both"]
    assert _recreated(outcome) == ["api-b", "api"]


def test_the_load_notices_a_deploy_that_does_not_wait_for_old_workers(
    stack: Stack, target: Target
) -> None:
    """The proof that the case above can fail: same load, one step of the script removed."""
    script = (stack.directory / ROLLOUT).read_text(encoding="utf-8")
    assert script.count(WAIT_FOR_OLD_WORKERS) == 1
    version = stack.versions.create(
        "without waiting", files={ROLLOUT: script.replace(WAIT_FOR_OLD_WORKERS, "")}
    )
    with Load("impatient", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\ndeploy without waiting: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode == 0
    assert "for the nginx workers from before the reload to finish" not in outcome.log
    # 只认停机造成的那一种：nginx 收齐请求后连不上 api，模型没被调用。别的偶发失败不算数
    calls = stack.provider_calls()
    caused = [
        result
        for result in load.failures
        if result.status == 424
        and "AI_GATEWAY_UNAVAILABLE" in result.error
        and result.request_id not in calls
    ]
    assert caused, "removing the wait went unnoticed: raise the load, keep this assertion"


# 下面两条验证后续场景（AIH-TASK-345～349）要用的工具本身


def test_a_kill_ends_the_whole_script_right_after_the_nth_command(stack: Stack) -> None:
    script = "docker version; docker image prune --help; docker version; docker version; echo alive"
    outcome = stack.script(["bash", "-c", script], kill=Kill("^version ", 2))
    assert outcome.returncode == -9
    assert outcome.commands == ("version ", "image prune --help ", "version ")
    assert "alive" not in outcome.log
    # 转发了的话会打印它的用法
    assert "prune" not in outcome.log


@pytest.mark.parametrize("kind", ["start", "unready"])
def test_a_fault_hits_only_the_named_api(stack: Stack, kind: str) -> None:
    version = stack.versions.create(f"fault {kind}", fault=Fault(kind, ("api-b",)))
    probe = """
import asyncio, app.main
sent = []
async def send(message): sent.append(message)
async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
scope = {"type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
         "path": "/healthz/ai", "raw_path": b"/healthz/ai", "query_string": b"", "root_path": "",
         "headers": [], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
asyncio.run(app.main.app(scope, receive, send))
print(b"".join(message.get("body", b"") for message in sent).decode())
"""
    answers = {}
    for service in APIS:
        try:
            answers[service] = run(
                *("docker", "run", "--rm", "-i", "--network", "none"),
                *("-e", f"DEPLOY_TEST_API={service}", version.image, "python", "-"),
                text=probe,
            )
        except RuntimeError as error:
            answers[service] = str(error)
    message = {"start": "this version does not start", "unready": "deploy test: not ready"}[kind]
    assert message in answers["api-b"]
    assert "deploy test" not in answers["api"]
    assert "AI_STORE_UNAVAILABLE" in answers["api"]
