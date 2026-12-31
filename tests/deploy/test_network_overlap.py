"""The new network cannot be created; the old definition brings everything back (AIH-TASK-349).

对应设计 #916 v11 §7「新网络建不出来」一行：新网段与主机上另一个网络重叠。预演发现不了，等停了整栈、
删了旧网络才失败；回滚用的是同一份网络定义，所以不回滚，由人手动部署上一版。
"""

from __future__ import annotations

from stack import Stack

SUBNET = "10.203.0.0/24"
TAKEN = "10.203.0.0/25"


def test_the_previous_version_restores_what_an_overlapping_subnet_took_down(
    stack: Stack,
) -> None:
    old = stack.versions.create("old")
    assert stack.deploy(old).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    stack.assert_both_answer(target, "first")
    stack.wait_for_empty_outbox()
    kept, schema, network = stack.kept_data(), stack.schema(), stack.network()
    assert network is not None
    stack.occupy(TAKEN)

    overlapping = stack.versions.create("overlapping", files=stack.on_subnet(SUBNET))
    failed = stack.deploy(overlapping, manual=True)
    assert failed.returncode not in (0, -9)
    # 停在拉起 Redis 那一步：没有迁移，也没有回滚
    assert failed.moves[-3:] == ["stack stopped", "containers removed", "redis started"]
    assert "migrated" not in failed.moves
    assert "rolling back to" not in failed.log
    assert "the project network could not be created" in failed.log
    assert "trigger the Deploy workflow manually for the previous version" in failed.log
    assert stack.network() is None
    # compose 建网络失败之前可能已经建好 redis 的容器，但没有一个在跑
    running = [name for name, c in stack.containers().items() if c and c.status == "running"]
    assert running == []
    assert stack.volumes() == kept[0]

    restored = stack.deploy(old, manual=True)
    assert restored.returncode == 0
    stack.assert_serving(old)
    stack.assert_names_resolve()
    back = stack.network()
    assert back is not None and back.subnet == network.subnet
    assert (stack.kept_data(), stack.schema()) == (kept, schema)
    stack.start_provider()
    asked = stack.assert_both_answer(target, "restored")
    print(
        f"\noverlapping: {failed.seconds:.0f}s, previous version: {restored.seconds:.0f}s,"
        f" then {asked} requests, 0 failed"
    )
