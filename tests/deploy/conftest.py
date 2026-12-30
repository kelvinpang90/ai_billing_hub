"""Deploy tests: the real deploy script against real containers (design #916 v11 §7).

⚠️ 不在 pyproject.toml 的 testpaths 里，要点名才跑，跑一遍约 7 分钟。期间别在同一台机器上跑别的重活：
磁盘被抢时应用写用量会超时，请求随之失败，与部署无关。

    python -m pytest tests/deploy

要求 Linux、docker（带 compose 与 buildx 插件）、git、bash、curl、flock，以及本项目的 dev 依赖
里的 pytest 与 pyyaml。没有 docker 或不是 Linux 时整组跳过。

在 Windows 上（Docker Desktop）从一个 Linux 容器里跑：它用本机的 docker，但测试的临时目录必须在
docker 所在的虚拟机里也是同一个路径，因为 compose 的绑定挂载由 docker 那一侧解析。已提交的改动经
bundle 带进去，这样换行都是 LF。在仓库根目录用 PowerShell 依次执行：

    git bundle create "$env:TEMP\\deploy-test.bundle" HEAD
    @'
    FROM docker:29-cli AS docker
    FROM python:3.12-slim
    COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
    COPY --from=docker /usr/local/libexec/docker/cli-plugins /usr/local/libexec/docker/cli-plugins
    RUN apt-get update && apt-get install -y --no-install-recommends git curl util-linux
    RUN pip install --no-cache-dir pytest pyyaml
    '@ | docker build -t billing-deploy-test-runner -
    docker run --rm --network host `
      -v /var/run/docker.sock:/var/run/docker.sock `
      -v /var/tmp/billing-deploy-test:/var/tmp/billing-deploy-test `
      -e BILLING_DEPLOY_TEST_DIR=/var/tmp/billing-deploy-test `
      -v "$env:TEMP\\deploy-test.bundle:/src.bundle:ro" billing-deploy-test-runner `
      bash -c "git clone -q /src.bundle /src && cd /src && python -m pytest tests/deploy -s"
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterator

import pytest
from stack import Stack

_current: Stack | None = None


def _why_not() -> str | None:
    if sys.platform != "linux":
        return "deploy tests need Linux; tests/deploy/conftest.py says how to run them on Windows"
    if shutil.which("docker") is None:
        return "deploy tests need docker, which is not installed"
    try:
        done = subprocess.run(["docker", "info"], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "deploy tests need docker, which did not answer within 30s"
    return None if done.returncode == 0 else "deploy tests need a running docker daemon"


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    """An empty environment: images are built, no service of the stack exists yet."""
    global _current
    reason = _why_not()
    if reason is not None:
        pytest.skip(reason)
    _current = Stack()
    try:
        _current.start()
        yield _current
    finally:
        _current.close()
        _current = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Attach the logs while the containers still exist: the fixture removes them afterwards."""
    report = yield
    if report.failed and _current is not None:
        # 回溯会打印各层函数的参数，其中有随标准输入传进容器的密钥
        report.longrepr = _current.redact(str(report.longrepr))
        report.sections.append(("deploy and container logs", _current.diagnostics()))
    return report
