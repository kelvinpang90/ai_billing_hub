"""A migration that drops a column an older version still uses is refused in time (AIH-TASK-348).

对应设计 #916 v11 §7「回滚之后再删列」与「版本不一致时部署另一版」的（b）两行。N-1 建一张测试专用的
表，N 没有新迁移，N+1 删掉其中一列，SAFE_AFTER 写 N：只要主机上还有容器是 N-1，就要在迁移之前拒绝。
"""

from __future__ import annotations

import pytest
from load import Load, Profile, Target
from stack import Outcome, Stack, changed
from versions import SCRATCH_TABLE, Fault, Version

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)
COLUMN = f"{SCRATCH_TABLE}\tretired\t"


@pytest.fixture(scope="module")
def before(stack: Stack) -> Version:
    version = stack.versions.create("n-1", files=stack.versions.adds_a_column())
    assert stack.deploy(version).returncode == 0, "the first deploy failed"
    return version


@pytest.fixture(scope="module")
def target(stack: Stack, before: Version) -> Target:
    stack.start_provider()
    return stack.seed()


def _assert_refused(stack: Stack, removal: Version, needed: Version, old: Version) -> Outcome:
    """Deploying `removal` stops before the migration and touches nothing."""
    containers, schema = stack.containers(), stack.schema()
    assert COLUMN in schema
    outcome = stack.deploy(removal)
    assert outcome.returncode not in (0, -9)
    assert f"(api) runs '{old.sha}'" in outcome.log
    assert f"needs commit {needed.sha} (SAFE_AFTER)" in outcome.log
    assert f"refusing to deploy {removal.sha}, nothing has been changed" in outcome.log
    # 只到动手前的检查为止
    assert set(outcome.moves) == {"nginx config checked", "dry run"}
    assert list(changed(containers, stack.containers())) == []
    assert stack.schema() == schema
    return outcome


def test_it_is_refused_after_a_rollback(stack: Stack, before: Version, target: Target) -> None:
    stack.assert_serving(before)
    # 只在 api 上坏：api-b 已经换好、接过流量，之后才失败并回滚
    version = stack.versions.create("bad n", fault=Fault("start", ("api",)))
    removal = stack.versions.create("n+1", files=stack.versions.drops_the_column(version))
    events_before = stack.usage_events()

    with Load("rolled-back", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        failed = stack.deploy(version)
        stack.assert_serving(before)
        refused = _assert_refused(stack, removal, version, before)
    print(
        f"\nn failed and rolled back: {failed.seconds:.0f}s,"
        f" n+1 refused: {refused.seconds:.0f}s\n{load.summary()}"
    )

    assert failed.returncode not in (0, -9)
    assert failed.targets == ["api", "api-b", "api", "both"]
    stack.assert_billed_once(load, events_before)
    stack.assert_serving(before)
    stack.assert_both_answer(target, "after-rolled-back")


def test_it_is_refused_while_one_api_is_too_old(
    stack: Stack, before: Version, target: Target
) -> None:
    """Refused onto n-1 and n; once n is deployed completely, the same n+1 goes through."""
    stack.assert_serving(before)
    stack.checkout(before)  # 上一条用例的删除迁移不带进这里的 N
    version = stack.versions.create("n")
    removal = stack.versions.create("n+1 again", files=stack.versions.drops_the_column(version))
    stack.wait_for_empty_outbox()
    events_before = stack.usage_events()

    with Load("too-old", target, ONLY_SHORT) as load:
        load.wait_until_answered()
        stack.mix_versions(before, version)
        refused = _assert_refused(stack, removal, version, before)
        assert f"(api-b) runs '{version.sha}'" not in refused.log
        assert stack.nginx_target() == "api-b"
        completed = stack.redeploy(version)
        assert COLUMN in stack.schema()
        removed = stack.redeploy(removal)
    print(
        f"\nn+1 refused onto n-1 and n: {refused.seconds:.0f}s, n completed:"
        f" {completed.seconds:.0f}s, n+1: {removed.seconds:.0f}s\n{load.summary()}"
    )

    stack.assert_billed_once(load, events_before)
    assert COLUMN not in stack.schema() and SCRATCH_TABLE in stack.schema()
    stack.assert_both_answer(target, "after-too-old")
