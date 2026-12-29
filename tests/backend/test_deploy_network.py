"""网络定义变化的真实 compose 测试（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.5、§7）。

`deploy/lib/infra.sh` 靠 compose 的预演发现网络改动、靠停整栈并删容器来换网络。这两件事取决于
compose 本身的行为，假 docker（test_deploy_infra.py）证明不了，所以这里用真实的 docker 与 compose：
每个用例写一份自己的 compose 小文件，起 redis、mysql、billing_nginx、api、api-b 五个同名服务
（只有 redis 是真镜像，其余用 busybox 代替），直接调用 infra.sh 的函数。

CI 装与生产相同版本的 compose（.github/workflows/ci.yml）；本机版本不同时照跑，只打印版本。
没有 docker 时跳过，CI 把跳过判成失败。

⚠️ 项目名与网段按 xdist worker 与进程区分，避开生产那一段（10.201.0.0/24）；每个用例结束时
无论成败都删掉自己的容器、网络与卷，只按自己的项目名删，不碰本机别的东西。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "deploy" / "lib" / "infra.sh"

REDIS_IMAGE = "redis:7-alpine"
SMALL_IMAGE = "busybox:1.37"
OTHERS = ("mysql", "api", "api-b", "billing_nginx")
SERVICES = ("redis", *OTHERS)
MARKER = "kept-across-the-network-change"
PRODUCTION_SECOND_OCTET = 201

# 与 test_deploy_infra.py 同一写法：先 cd 进用例目录，compose 文件名用相对路径。
RUNNER = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
shift
log() { printf 'LOG %s\\n' "$*"; }
COMPOSE="docker compose"
source "$PWD/infra.sh"
rc=0
"$@" || rc=$?
echo "RC=$rc"
"""


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        done = subprocess.run(["docker", "info"], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return False
    return done.returncode == 0


@pytest.fixture(scope="module", autouse=True)
def compose_version() -> str:
    if not _docker_available():
        pytest.skip("needs a running docker daemon; CI has one and counts a skip as a failure")
    version = subprocess.run(
        ["docker", "compose", "version", "--short"], capture_output=True, text=True, timeout=30
    ).stdout.strip()
    print(f"docker compose {version}")
    return version


@dataclass
class Outcome:
    rc: int
    output: str


@dataclass
class Stack:
    """One throw-away compose project and the subnets it may use."""

    directory: Path
    project: str
    prefix: str  # 前两段加第三段的起点，如 10.210.4

    def subnet(self, index: int) -> str:
        first, second, third = self.prefix.split(".")
        return f"{first}.{second}.{int(third) + index}.0/24"

    def address(self, index: int, host: int) -> str:
        return self.subnet(index).replace(".0/24", f".{host}")

    @property
    def network(self) -> str:
        return f"{self.project}_default"

    def write(self, network: dict[str, Any]) -> None:
        def small(**extra: Any) -> dict[str, Any]:
            return {
                "image": SMALL_IMAGE,
                "command": ["tail", "-f", "/dev/null"],
                # PID 1 不理 SIGTERM，没有 init 时每次 stop 都要等满宽限期
                "init": True,
                "healthcheck": {"test": ["CMD", "true"], "interval": "1s", "retries": 30},
                **extra,
            }

        api = small(networks={"default": {"aliases": ["billing_api"]}})
        document = {
            "name": self.project,
            "services": {
                "redis": {
                    "image": REDIS_IMAGE,
                    "healthcheck": {
                        "test": ["CMD", "redis-cli", "ping"],
                        "interval": "1s",
                        "retries": 30,
                    },
                },
                "mysql": small(volumes=["mysql-data:/data"]),
                "api": api,
                "api-b": api,
                "billing_nginx": small(),
            },
            "networks": {"default": network},
            "volumes": {"mysql-data": {}},
        }
        (self.directory / "docker-compose.yml").write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8", newline="\n"
        )

    def env(self, *, allow: bool = False) -> dict[str, str]:
        # 本机的 COMPOSE_* 与 BILLING_* 不许影响用例，更不许让它碰到别的项目
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("COMPOSE_", "BILLING_"))
        }
        env |= {"BILLING_INFRA_POLL_SECONDS": "0.3", "HEALTH_TIMEOUT_SECONDS": "60"}
        if allow:
            env["BILLING_ALLOW_OUTAGE"] = "1"
        return env

    def call(self, *command: str, allow: bool = False) -> Outcome:
        bash = shutil.which("bash")
        assert bash is not None, "bash is required (CI: ubuntu-latest, local: git-bash)"
        done = subprocess.run(
            [bash, str(self.directory / "run.sh"), self.directory.as_posix(), *command],
            env=self.env(allow=allow),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        output = done.stdout + done.stderr
        codes = [line for line in done.stdout.splitlines() if line.startswith("RC=")]
        assert codes, output
        return Outcome(int(codes[-1][3:]), output)

    def docker(self, *arguments: str, check: bool = True) -> str:
        done = subprocess.run(
            ["docker", *arguments],
            cwd=self.directory,
            env=self.env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if check:
            assert done.returncode == 0, f"docker {arguments}: {done.stdout}{done.stderr}"
        return done.stdout.strip()

    def up(self, *services: str) -> None:
        for service in services:
            self.docker("compose", "up", "-d", "--no-build", "--no-deps", service)

    def exec(self, service: str, *command: str, check: bool = True) -> str:
        return self.docker("compose", "exec", "-T", service, *command, check=check)

    def snapshot(self) -> dict[str, tuple[str, ...]]:
        """Id, start time, network id and address of every container of the project."""
        ids = self.docker(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
        ).split()
        if not ids:
            return {}
        result = {}
        for item in json.loads(self.docker("inspect", *ids)):
            networks = item["NetworkSettings"]["Networks"]
            assert list(networks) == [self.network]
            result[item["Config"]["Labels"]["com.docker.compose.service"]] = (
                item["Id"],
                item["State"]["Status"],
                item["State"]["StartedAt"],
                networks[self.network]["NetworkID"],
                networks[self.network]["IPAddress"],
            )
        return result

    def network_definition(self) -> dict[str, Any] | None:
        listed = self.docker("network", "ls", "--format", "{{.Name}}").splitlines()
        if self.network not in listed:
            return None
        return json.loads(self.docker("network", "inspect", self.network))[0]

    def addresses(self) -> dict[str, str]:
        return {service: fields[4] for service, fields in self.snapshot().items()}

    def assert_everyone_resolves(self) -> None:
        """Every service and the shared alias resolve to the containers' current addresses."""
        addresses = self.addresses()
        assert set(addresses) == set(SERVICES)
        expected = {service: {addresses[service]} for service in SERVICES}
        expected["billing_api"] = {addresses["api"], addresses["api-b"]}
        # 每个容器只进一次，一次问完所有名字（docker exec 每次要零点几秒）
        ask = 'for n in %s; do echo "== $n"; nslookup -type=a $n. 2>&1; done; true'
        for source in OTHERS:
            answers = self.exec(source, "sh", "-c", ask % " ".join(expected))
            by_name = dict(part.split("\n", 1) for part in answers.split("== ")[1:])
            for name, wanted in expected.items():
                answer = by_name[name]
                # 前两行是 DNS 服务器自己的地址，答案在 `Name:` 之后
                found = {
                    line.split()[-1]
                    for line in answer.partition("Name:")[2].splitlines()
                    if line.startswith("Address")
                }
                assert found == wanted, f"{source} -> {name}: {answer}"
        # 从 redis 一侧也走一遍：它是换网络后第一个新建的
        assert (
            self.exec("redis", "getent", "hosts", "billing_nginx").split()[0]
            in (expected["billing_nginx"])
        )

    def cleanup(self) -> None:
        label = f"label=com.docker.compose.project={self.project}"
        ids = self.docker("ps", "-aq", "--filter", label, check=False).split()
        ids += self.docker(
            "ps", "-aq", "--filter", f"name=^{self.project}-foreign$", check=False
        ).split()
        if ids:
            self.docker("rm", "-f", *ids, check=False)
        for network in (self.network, f"{self.project}_other"):
            self.docker("network", "rm", network, check=False)
        self.docker("volume", "rm", "-f", f"{self.project}_mysql-data", check=False)


def _worker_number() -> int:
    digits = "".join(ch for ch in os.environ.get("PYTEST_XDIST_WORKER", "0") if ch.isdigit())
    return int(digits or "0")


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    """The five services running on the first subnet, with a marker in the named volume."""
    # 第二段按 worker 分（202 起，避开生产的 201），第三段按进程分四个一组
    second = PRODUCTION_SECOND_OCTET + 1 + _worker_number() % 50
    third = os.getpid() % 64 * 4
    item = Stack(tmp_path, f"aihnet{_worker_number()}p{os.getpid()}", f"10.{second}.{third}")
    (tmp_path / "infra.sh").write_text(
        LIB.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
    )
    (tmp_path / "run.sh").write_text(RUNNER, encoding="utf-8", newline="\n")
    item.write(base_network(item))
    try:
        yield item
    finally:
        item.cleanup()


def base_network(stack: Stack) -> dict[str, Any]:
    return {"ipam": {"config": [{"subnet": stack.subnet(0)}]}}


def changed_network(stack: Stack, change: str) -> dict[str, Any]:
    network = base_network(stack)
    if change == "subnet":
        network["ipam"]["config"][0]["subnet"] = stack.subnet(1)
    elif change == "gateway":
        network["ipam"]["config"][0]["gateway"] = stack.address(0, 254)
    elif change == "driver_opts":
        network["driver_opts"] = {"com.docker.network.driver.mtu": "1400"}
    else:
        assert change == "labels"
        network["labels"] = {"acuven.test": "changed"}
    return network


def start(stack: Stack) -> dict[str, tuple[str, ...]]:
    stack.up(*SERVICES)
    stack.exec("mysql", "sh", "-c", f"echo {MARKER} > /data/marker")
    before = stack.snapshot()
    assert set(before) == set(SERVICES)
    return before


def assert_the_definition_is_live(stack: Stack, change: str) -> None:
    live = stack.network_definition()
    assert live is not None
    config = live["IPAM"]["Config"][0]
    if change == "subnet":
        assert config["Subnet"] == stack.subnet(1)
    elif change == "gateway":
        assert config["Gateway"] == stack.address(0, 254)
    elif change == "driver_opts":
        assert live["Options"]["com.docker.network.driver.mtu"] == "1400"
    else:
        assert live["Labels"]["acuven.test"] == "changed"


def replace_and_bring_everything_up(stack: Stack, before: dict[str, tuple[str, ...]]) -> None:
    """Redis first with the replace flag, then the other four one at a time (§2.5)."""
    redis = stack.call("infra_start_redis", "1", allow=True)
    assert redis.rc == 0, redis.output
    stack.up(*OTHERS)
    after = stack.snapshot()
    assert set(after) == set(SERVICES)
    assert {fields[1] for fields in after.values()} == {"running"}
    # 全部是新容器，全部在同一张新网络上
    assert not {fields[0] for fields in after.values()} & {fields[0] for fields in before.values()}
    [network_id] = {fields[3] for fields in after.values()}
    assert network_id not in {fields[3] for fields in before.values()}
    stack.assert_everyone_resolves()
    assert stack.exec("mysql", "cat", "/data/marker") == MARKER


CHANGES = ("subnet", "gateway", "driver_opts", "labels")


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_network_is_refused_then_replaced_when_allowed(stack: Stack, change: str) -> None:
    before = start(stack)
    stack.write(changed_network(stack, change))

    refused = stack.call("infra_check_network")

    assert refused.rc == 1, refused.output
    assert "trigger the Deploy workflow manually" in refused.output
    assert stack.snapshot() == before
    stack.assert_everyone_resolves()

    allowed = stack.call("infra_check_network", allow=True)

    assert allowed.rc == 2, allowed.output
    assert stack.snapshot() == before
    replace_and_bring_everything_up(stack, before)
    assert_the_definition_is_live(stack, change)


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_network_needs_no_permission_when_the_edge_is_down(
    stack: Stack, change: str
) -> None:
    before = start(stack)
    stack.docker("compose", "stop", "billing_nginx")
    stack.write(changed_network(stack, change))

    checked = stack.call("infra_check_network")

    assert checked.rc == 2, checked.output
    assert "billing_nginx is exited, so AI is already down" in checked.output
    replace_and_bring_everything_up(stack, before)
    assert_the_definition_is_live(stack, change)


def test_a_foreign_container_on_the_network_blocks_the_replacement(stack: Stack) -> None:
    before = start(stack)
    foreign = f"{stack.project}-foreign"
    stack.docker(
        "run", "-d", "--init", "--name", foreign, "--network", stack.network,
        SMALL_IMAGE, "tail", "-f", "/dev/null",
    )  # fmt: skip
    foreign_before = stack.docker("inspect", "--format", "{{.Id}} {{.State.StartedAt}}", foreign)
    stack.write(changed_network(stack, "subnet"))
    assert stack.call("infra_check_network", allow=True).rc == 2

    refused = stack.call("infra_start_redis", "1", allow=True)

    assert refused.rc == 1, refused.output
    assert foreign in refused.output
    assert stack.snapshot() == before
    assert foreign_before == stack.docker(
        "inspect", "--format", "{{.Id}} {{.State.StartedAt}}", foreign
    )
    stack.assert_everyone_resolves()


def test_an_overlapping_subnet_has_its_own_code_and_the_old_definition_recovers(
    stack: Stack,
) -> None:
    before = start(stack)
    stack.docker("network", "create", "--subnet", stack.subnet(2), f"{stack.project}_other")
    overlapping = base_network(stack)
    overlapping["ipam"]["config"][0]["subnet"] = stack.subnet(2)
    stack.write(overlapping)
    # 预演发现不了重叠：照样只说要换
    assert stack.call("infra_check_network", allow=True).rc == 2

    failed = stack.call("infra_start_redis", "1", allow=True)

    assert failed.rc == 3, failed.output
    assert "could not be created" in failed.output
    assert stack.network_definition() is None

    stack.write(base_network(stack))
    # 手动部署上一个版本：网络不存在不算变，照常逐个拉起
    assert stack.call("infra_check_network").rc == 0
    recovered = stack.call("infra_start_redis")
    assert recovered.rc == 0, recovered.output
    stack.up(*OTHERS)

    after = stack.snapshot()
    assert set(after) == set(SERVICES)
    assert not {fields[0] for fields in after.values()} & {fields[0] for fields in before.values()}
    stack.assert_everyone_resolves()
    assert stack.exec("mysql", "cat", "/data/marker") == MARKER


def test_an_unchanged_or_missing_network_is_not_a_change(stack: Stack) -> None:
    missing = stack.call("infra_check_network")
    assert missing.rc == 0, missing.output
    assert stack.network_definition() is None

    before = start(stack)
    unchanged = stack.call("infra_check_network")

    assert unchanged.rc == 0, unchanged.output
    # 接着走部署的那一步：Redis 已在跑，不重建
    assert stack.call("infra_start_redis").rc == 0
    assert stack.snapshot() == before
