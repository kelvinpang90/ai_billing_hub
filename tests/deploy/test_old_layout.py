"""From the layout with a single api to the one with two, under load (AIH-TASK-345).

对应设计 #916 v11 §7「旧布局升级」一行。旧布局的 docker-compose.yml 与 billing.conf 取自两个接口上线
之前的提交：只有 api、没有别名 billing_api、nginx 没有 /nginx-target。其余文件是当前检出的。旧布局用
docker compose 直接拉起，不用旧的部署脚本。
"""

from __future__ import annotations

import pytest
from load import Load, Target
from stack import ALIAS, Stack
from versions import REPO_ROOT, Fault, Version

OLD_LAYOUT_COMMIT = "c67e0ef6e7d1a50164ad0bd8340b6e0814effeb2"
LAYOUT = ("docker-compose.yml", "deploy/nginx/billing.conf")


@pytest.fixture(scope="module")
def old(stack: Stack) -> Version:
    version = stack.versions.create("old", from_commit=dict.fromkeys(LAYOUT, OLD_LAYOUT_COMMIT))
    stack.start_by_hand(version)
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, old: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _current_layout() -> dict[str, str]:
    return {path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in LAYOUT}


def _assert_old_layout(stack: Stack, old: Version) -> None:
    assert "api-b" not in stack.services()
    assert stack.container("api-b") is None
    api = stack.container("api")
    assert api is not None and (api.image, api.health) == (old.image, "healthy")
    assert ALIAS not in stack.aliases(api)
    # 旧配置没有这个地址，请求落到前端，回的是页面
    assert stack.nginx_target() not in ("both", "api", "api-b")


def test_a_deploy_onto_the_old_layout_fails_no_request(
    stack: Stack, old: Version, target: Target
) -> None:
    _assert_old_layout(stack, old)
    version = stack.versions.create("two apis", files=_current_layout())
    events_before = stack.usage_events()

    with Load("upgrade", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\ndeploy onto the old layout: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode == 0
    stack.assert_billed_once(load, events_before)
    stack.assert_serving(version)
    stack.assert_both_answer(target, "after-upgrade")


def test_a_bad_api_b_on_the_old_layout_rolls_back_to_two_old_apis(
    stack: Stack, old: Version, target: Target
) -> None:
    stack.start_by_hand(old)
    _assert_old_layout(stack, old)
    version = stack.versions.create(
        "bad api-b", files=_current_layout(), fault=Fault("unready", ("api-b",))
    )
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load("bad-upgrade", target) as load:
        load.wait_until_answered()
        outcome = stack.deploy(version)
    print(f"\nfailed deploy onto the old layout: {outcome.seconds:.0f}s\n{load.summary()}")

    assert outcome.returncode != 0
    assert "api-b did not pass the direct check" in outcome.log
    stack.assert_billed_once(load, events_before)
    # 两个都是旧镜像，但按新的 compose 重建过，所以都有别名
    stack.assert_serving(old)
    stack.assert_both_answer(target, "after-rollback")
