"""The whole production stack in throw-away containers, deployed by the real script (AIH-TASK-343).

用仓库真实的 docker-compose.yml 加一份运行时生成的覆盖文件起整栈，执行原样的 deploy/deploy.sh，镜像
从回环地址上的临时 registry 真拉。部署脚本、compose、nginx 配置都来自 `versions.py` 的临时仓库。

覆盖文件 `deploy-test.yml` 与真实 compose 的不同只有：

- 多一个服务 `provider`：模拟的 Anthropic（provider.py）；
- `api`、`api-b` 各多一个环境变量 `DEPLOY_TEST_API`，写明自己是哪一个（故障据此只在一个上发生）。

对外端口不写在覆盖文件里，走 compose 本来就有的 `BILLING_HTTP_PORT`（写在临时 `.env`）。网段沿用
compose 里钉死的那一段：nginx 的访问名单与应用的可信代理都按它写。所以同一时间只能起一个栈，
网段被占用时直接报错。

脚本发出的 docker 命令都经过 PATH 上的一个包装：按顺序记录、转发；`image prune` 只记录不转发，免得
清掉开发机上别的镜像。包装还能在第 N 条匹配的命令返回之后，对部署脚本的整个进程组（含它自己）发
SIGKILL，用来模拟部署中途断开（`Kill`）。

清理只按自己的项目名与标签删；口令、密钥都是这次运行现造的，打印日志前会抹掉。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import provider
import yaml
from load import Target
from versions import API_ROLE_VARIABLE, LABEL, Version, Versions, run

HERE = Path(__file__).resolve().parent
OVERRIDE = "deploy-test.yml"
PROVIDER_IMAGE = "python:3.12-slim"
REGISTRY_IMAGE = "registry:2"
HOST = "127.0.0.1"
MODEL = "claude-haiku-5-5"
DEPLOY_TIMEOUT_SECONDS = 900
APIS = ("api", "api-b")

_WRAPPER = """\
#!/usr/bin/env bash
# 部署脚本看到的 docker：记录、转发，按要求在某条命令返回后切断整个进程组。
line="$(printf '%q ' "$@")"
printf '%s\\n' "$line" >> "$DEPLOY_TEST_COMMANDS"
if [ "${1:-} ${2:-}" = "image prune" ]; then
    exit 0
fi
rc=0
"$DEPLOY_TEST_DOCKER" "$@" || rc=$?
if [ -n "${DEPLOY_TEST_KILL_PATTERN:-}" ] && [[ "$line" =~ $DEPLOY_TEST_KILL_PATTERN ]]; then
    printf 'x' >> "$DEPLOY_TEST_COMMANDS.matched"
    if [ "$(wc -c < "$DEPLOY_TEST_COMMANDS.matched")" -eq "$DEPLOY_TEST_KILL_NTH" ]; then
        kill -KILL 0
    fi
fi
exit "$rc"
"""

# 在 api 容器里执行，走应用自己的服务，只用运行账号的权限。
_SEED = """
import datetime as dt
import hashlib
import json
import sys
from decimal import Decimal

from sqlalchemy import select

from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.core.config import get_settings
from app.core.crypto import encrypt_secret, load_keyring
from app.core.database import create_database_engine, create_session_factory
from app.models.auth import User, UserRole, UserStatus
from app.models.integration import CredentialStatus, IntegrationCredential
from app.models.pricing_rules import PricingScope, PricingStrategy
from app.models.tenancy import Project, Tenant
from app.models.wallet import ReferenceType, TransactionType
from app.repositories import wallet
from app.schemas.provider_prices import ComponentInput
from app.services import ai_catalog, customers, fx_rates, pricing_rules, provider_prices
from app.services.auth import RequestContext
from app.services.integration_auth import credential_aad

settings = get_settings()
factory = create_session_factory(create_database_engine(settings))
now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0) - dt.timedelta(minutes=1)
context = RequestContext(ip_address="203.0.113.9", user_agent="deploy-test")
common = {"context": context, "clock": lambda: now}

with factory() as session:
    admin = User(
        email="admin@deploy-test.example.com",
        password_hash="not-a-real-hash",
        role=UserRole.ADMIN,
        status=UserStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    session.add(admin)
    session.commit()

provider = ai_catalog.create_provider(
    factory, actor=admin, code="anthropic", display_name="Fictional provider", **common
)
model = ai_catalog.create_model(
    factory,
    actor=admin,
    provider_id=provider.id,
    code=PARAMETERS["model"],
    display_name="Fictional model",
    **common,
)
rates = {
    "LLM_INPUT_TOKEN": "0.0625",
    "LLM_OUTPUT_TOKEN": "0.25",
    "LLM_CACHE_WRITE_TOKEN": "0.125",
    "LLM_CACHE_READ_TOKEN": "0.0125",
}
price = provider_prices.create_draft(
    factory,
    actor=admin,
    provider_id=provider.id,
    model_id=model.id,
    source_currency="USD",
    source_reference="Fictional price page",
    components=[
        ComponentInput.model_validate(
            {"component_code": code, "unit_quantity": "1000", "rate_amount": rate}
        )
        for code, rate in rates.items()
    ],
    **common,
)
provider_prices.publish(
    factory, actor=admin, price_version_id=price.id, effective_from=None, **common
)
rate = fx_rates.create_draft(
    factory,
    actor=admin,
    base_currency="USD",
    rate=Decimal("4.5"),
    observed_at=now,
    source_reference="Fictional quote",
    **common,
)
fx_rates.publish(factory, actor=admin, fx_rate_id=rate.id, effective_from=None, **common)
rule = pricing_rules.create_draft(
    factory,
    actor=admin,
    priority_scope=PricingScope.GLOBAL,
    customer_id=None,
    project_id=None,
    provider_id=None,
    model_id=None,
    strategy=PricingStrategy.MARKUP,
    markup_multiplier=Decimal("2"),
    components=None,
    **common,
)
pricing_rules.publish(factory, actor=admin, rule_id=rule.id, effective_from=None, **common)

customer = customers.create_customer(
    factory,
    actor=admin,
    company_name="Fictional Sdn Bhd",
    email="customer@deploy-test.example.com",
    context=context,
    now=now,
)
project = customers.create_project(
    factory, actor=admin, customer_id=customer.id, name="Chatbot", context=context, now=now
)
with factory() as session:
    tenant_id = session.scalar(select(Tenant.id).where(Tenant.public_id == customer.id))
    project_id = session.scalar(select(Project.id).where(Project.public_id == project.id))
    public_api_key = "ak_" + "0" * 32
    encrypted, key_version = encrypt_secret(
        load_keyring(settings),
        PARAMETERS["signing_secret"],
        associated_data=credential_aad(public_api_key, 1),
    )
    session.add(
        IntegrationCredential(
            tenant_id=tenant_id,
            project_id=project_id,
            public_api_key=public_api_key,
            key_version=1,
            encrypted_secret=encrypted,
            encryption_key_version=key_version,
            status=CredentialStatus.ACTIVE,
            valid_from=now,
            created_at=now,
        )
    )
    session.add(
        AiClientKey(
            tenant_id=tenant_id,
            project_id=project_id,
            client_id=PARAMETERS["client_id"],
            token_sha256=hashlib.sha256(PARAMETERS["token"].encode()).hexdigest(),
            status=AiClientKeyStatus.ACTIVE,
            created_at=now,
            revoked_at=None,
        )
    )
    # 预付费客户：余额给足，免得测试途中扣到零被停用
    wallet.post_transaction(
        session,
        tenant_id=tenant_id,
        transaction_type=TransactionType.ADJUSTMENT_CREDIT,
        amount=Decimal("100000"),
        reference_type=ReferenceType.ADMIN_ADJUSTMENT,
        reference_id="deploy-test",
        now=now,
        created_by=admin.id,
        description="Fictional top-up for a deploy test",
        actor_role="ADMIN",
    )
    session.commit()
print("seeded")
"""


class SubnetTaken(RuntimeError):
    pass


@dataclass(frozen=True)
class Kill:
    """SIGKILL the whole deploy after the `nth` docker command matching `pattern` returned.

    `pattern` 是 bash 的扩展正则，匹配包装记下的那一行（参数按 bash 的 %q 写法，以空格分隔）。
    """

    pattern: str
    nth: int = 1


@dataclass(frozen=True)
class Outcome:
    returncode: int  # 被 Kill 切断时是 -9
    log: str
    commands: tuple[str, ...]  # 脚本发出的 docker 命令，按顺序
    seconds: float


@dataclass(frozen=True)
class Container:
    id: str
    image: str
    status: str
    health: str


class Stack:
    """One stack at a time. `close()` removes everything it made, whatever happened before."""

    def __init__(self) -> None:
        self.project = f"billing-deploy-test-{secrets.token_hex(3)}"
        parent = os.environ.get("BILLING_DEPLOY_TEST_DIR") or None
        self.work = Path(tempfile.mkdtemp(prefix=f"{self.project}-", dir=parent))
        # 包装单独放：上面那个目录要让 docker 那一侧也看得见，可能是不许执行文件的挂载
        self._bin = Path(tempfile.mkdtemp(prefix=f"{self.project}-bin-"))
        self.logs: list[str] = []
        self._runs = 0
        self._secrets: list[str] = []
        self._docker = shutil.which("docker") or "docker"
        self._registry = f"{self.project}-registry"

    def start(self) -> None:
        """The registry, the first commit and the two base images. No service runs yet."""
        registry = f"{HOST}:{_free_port()}"
        run(
            *("docker", "run", "-d", "--name", self._registry),
            *("--label", f"{LABEL}={self.project}", "-p", f"{registry}:5000", REGISTRY_IMAGE),
        )
        self.versions = Versions(
            self.work, self.project, registry, f"http://provider:{provider.PORT}/v1/messages"
        )
        self.directory = self.versions.repository
        self._check_subnet()
        self._write_wrapper()
        self._write_configuration()

    # -- deploying --

    def checkout(self, version: Version) -> None:
        """What the Deploy workflow does before it calls the script."""
        run("git", "checkout", "-q", "--detach", version.sha, cwd=self.directory)
        self._write_override()

    def deploy(
        self,
        version: Version,
        *,
        manual: bool = False,
        kill: Kill | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> Outcome:
        """Run deploy/deploy.sh for `version`; `manual` is a workflow_dispatch (outage allowed)."""
        self.checkout(version)
        outcome = self.script(
            ["bash", "deploy/deploy.sh", version.sha],
            kill=kill,
            environment={
                "BILLING_IMAGE_REPO": self.versions.image_repository,
                "BILLING_DEPLOY_STATE_FILE": str(self.work / "last-good-deploy"),
                "BILLING_SMOKE_URL": f"http://{HOST}:{self.port}",
                "ACUVEN_DEPLOY_LOCK": str(self.work / "deploy.lock"),
                **({"BILLING_ALLOW_OUTAGE": "1"} if manual else {}),
                **(environment or {}),
            },
        )
        self.logs.append(
            f"--- deploy {version.name} ({version.sha}): exit {outcome.returncode}"
            f" after {outcome.seconds:.0f}s\n{outcome.log}"
        )
        return outcome

    def script(
        self,
        command: list[str],
        *,
        kill: Kill | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> Outcome:
        """Run a script in its own process group, with the docker wrapper first on PATH."""
        self._runs += 1
        output = self.work / f"run-{self._runs}.log"
        commands = self.work / f"run-{self._runs}.commands"
        commands.touch()
        env = self._environment() | dict(environment or {})
        env |= {
            "PATH": f"{self._bin}{os.pathsep}{env['PATH']}",
            "DEPLOY_TEST_DOCKER": self._docker,
            "DEPLOY_TEST_COMMANDS": str(commands),
        }
        if kill is not None:
            env |= {
                "DEPLOY_TEST_KILL_PATTERN": kill.pattern,
                "DEPLOY_TEST_KILL_NTH": str(kill.nth),
            }
        began = time.monotonic()
        with output.open("wb") as sink:
            process = subprocess.Popen(
                command,
                cwd=self.directory,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                returncode = process.wait(DEPLOY_TIMEOUT_SECONDS)
            except BaseException:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                self.logs.append(f"--- cut off\n{_read(output)}")
                raise
        return Outcome(
            returncode,
            _read(output),
            tuple(_read(commands).splitlines()),
            time.monotonic() - began,
        )

    # -- looking --

    def services(self) -> tuple[str, ...]:
        """The services of the checked-out compose file, without the ones only the test adds."""
        return tuple(self._compose_file()["services"])

    def container(self, service: str) -> Container | None:
        """The container of a service in any state; None when there is none."""
        found = self._docker_output(
            *("ps", "-a", "--no-trunc", "--format", "{{.ID}}"),
            *("--filter", f"label=com.docker.compose.project={self.project}"),
            *("--filter", f"label=com.docker.compose.service={service}"),
            *("--filter", "label=com.docker.compose.oneoff=False"),
        ).split()
        if not found:
            return None
        assert len(found) == 1, f"{service} has {len(found)} containers"
        state = json.loads(self._docker_output("inspect", found[0]))[0]
        return Container(
            state["Id"],
            state["Config"]["Image"],
            state["State"]["Status"],
            state["State"].get("Health", {}).get("Status", "-"),
        )

    def containers(self) -> dict[str, Container | None]:
        return {service: self.container(service) for service in self.services()}

    def nginx_target(self) -> str:
        """Where the edge proxy sends AI traffic now: both, api or api-b."""
        return self.compose(
            *("exec", "-T", "billing_nginx", "wget", "-q", "-O", "-"),
            "http://127.0.0.1/nginx-target",
        ).strip()

    def compose(self, *arguments: str, text: str | None = None) -> str:
        return self._docker_output("compose", *arguments, text=text)

    # -- the callers' side --

    def start_provider(self) -> None:
        self.compose("up", "-d", "--no-build", "--no-deps", "provider")
        deadline = time.monotonic() + 30
        while True:
            try:
                self.provider_calls()
                return
            except RuntimeError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)

    def provider_calls(self) -> dict[str, int]:
        """How often the provider received each request id."""
        code = (
            "import urllib.request as u;"
            f"answer = u.urlopen('http://127.0.0.1:{provider.PORT}/calls', timeout=10);"
            "print(answer.read().decode())"
        )
        return json.loads(self.compose("exec", "-T", "provider", "python", "-c", code))

    def seed(self) -> Target:
        """A funded customer with an AI key, a signing credential, the model and its price."""
        token = self._secret(secrets.token_urlsafe(24))
        parameters = {
            "client_id": "aic_deploy_test",
            "token": token,
            "signing_secret": self._secret(secrets.token_urlsafe(24)),
            "model": MODEL,
        }
        # 参数随脚本从标准输入进去，不出现在命令行上
        self.compose(
            *("exec", "-T", "api", "python", "-"), text=f"PARAMETERS = {parameters!r}\n{_SEED}"
        )
        return Target(HOST, self.port, parameters["client_id"], token, MODEL)

    def usage_events(self) -> int:
        return int(self.sql("SELECT COUNT(*) FROM usage_events"))

    def wait_for_empty_outbox(self, seconds: float = 180) -> None:
        """Until every recorded use has been delivered to the billing side."""
        waiting = (
            "SELECT status, COUNT(*) FROM ai_usage_outbox WHERE status <> 'DELIVERED' GROUP BY 1"
        )
        deadline = time.monotonic() + seconds
        while left := self.sql(waiting):
            if time.monotonic() > deadline:
                raise AssertionError(f"the usage outbox did not drain within {seconds}s: {left}")
            time.sleep(1)

    def sql(self, statement: str) -> str:
        client = 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -N -B "$MYSQL_DATABASE"'
        return self.compose("exec", "-T", "mysql", "sh", "-c", client, text=statement).strip()

    # -- the end --

    def diagnostics(self) -> str:
        """The deploy logs, then the last lines of every container, without any secret."""
        parts = list(self.logs)
        listing = subprocess.run(
            [
                *("docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"),
                *("--filter", f"label=com.docker.compose.project={self.project}"),
            ],
            capture_output=True,
            text=True,
        ).stdout
        parts.append(f"--- containers\n{listing}")
        for line in listing.splitlines():
            name = line.split("\t")[0]
            done = subprocess.run(
                ["docker", "logs", "--tail", "60", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            parts.append(f"--- {name}\n{done.stdout}")
        return self.redact("\n".join(parts))

    def redact(self, text: str) -> str:
        for value in self._secrets:
            text = text.replace(value, "***")
        return text

    def close(self) -> None:
        """Remove this run's containers, networks, volumes and images; nothing else."""
        mine = f"label=com.docker.compose.project={self.project}"
        ours = f"label={LABEL}={self.project}"
        for listing, removal in (
            (("ps", "-aq", "--filter", mine), ("rm", "-f", "-v")),
            (("ps", "-aq", "--filter", ours), ("rm", "-f", "-v")),
            (("network", "ls", "-q", "--filter", mine), ("network", "rm")),
            (("volume", "ls", "-q", "--filter", mine), ("volume", "rm")),
            (("image", "ls", "-aq", "--filter", ours), ("image", "rm", "-f")),
        ):
            found = subprocess.run(["docker", *listing], capture_output=True, text=True).stdout
            if ids := list(dict.fromkeys(found.split())):
                done = subprocess.run(["docker", *removal, *ids], capture_output=True, text=True)
                if done.returncode != 0:
                    print(f"cleanup: docker {' '.join(removal)}: {done.stderr.strip()}")
        for directory in (self.work, self._bin):
            shutil.rmtree(directory, ignore_errors=True)

    # -- preparation --

    def _compose_file(self) -> dict[str, Any]:
        return yaml.safe_load((self.directory / "docker-compose.yml").read_text(encoding="utf-8"))

    def _check_subnet(self) -> None:
        pinned = ipaddress.ip_network(
            self._compose_file()["networks"]["default"]["ipam"]["config"][0]["subnet"]
        )
        ids = run("docker", "network", "ls", "-q").split()
        for network in json.loads(run("docker", "network", "inspect", *ids)):
            for config in (network.get("IPAM") or {}).get("Config") or []:
                taken = ipaddress.ip_network(config.get("Subnet") or "0.0.0.0/32", strict=False)
                if taken.version == pinned.version and taken.overlaps(pinned):
                    raise SubnetTaken(
                        f"the subnet {pinned} pinned in docker-compose.yml is used by the docker"
                        f" network {network['Name']} ({taken}). Only one stack can run at a time:"
                        " stop the other one, or remove what a killed run left behind"
                    )

    def _secret(self, value: str) -> str:
        self._secrets.append(value)
        return value

    def _write_configuration(self) -> None:
        self.port = _free_port()
        # 运行账号的口令只许字母数字、至少 24 位
        values = {
            "COMPOSE_PROJECT_NAME": self.project,
            "COMPOSE_FILE": f"docker-compose.yml:{OVERRIDE}",
            "BILLING_HTTP_PORT": str(self.port),
            # 默认每 10 秒投递 20 条，跟不上每秒 5 个请求；调大只为少等，投递逻辑不变
            "BILLING_AI_DELIVERY_BATCH": "100",
            "BILLING_MYSQL_ROOT_PASSWORD": self._secret(secrets.token_hex(16)),
            "BILLING_MYSQL_PASSWORD": self._secret(secrets.token_hex(16)),
            "BILLING_MYSQL_RUNTIME_PASSWORD": self._secret(secrets.token_hex(16)),
        }
        (self.directory / ".env").write_text(
            "".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8"
        )
        master = self._secret(base64.b64encode(secrets.token_bytes(32)).decode())
        files = {
            "jwt.key": self._secret(secrets.token_urlsafe(48)),
            "master.key": f"1:{master}",
            "monitor.token": self._secret(secrets.token_hex(32)),
            "anthropic.key": self._secret(secrets.token_hex(16)),
            "smtp.password": "",
        }
        directory = self.directory / "secrets"
        directory.mkdir()
        for name, value in files.items():
            (directory / name).write_text(f"{value}\n" if value else "", encoding="utf-8")
            # 容器里的应用用 10001 这个用户读
            (directory / name).chmod(0o444)
        shutil.copy(HERE / "provider.py", self.work / "provider.py")
        with (self.directory / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write(f"{OVERRIDE}\n")

    def _write_override(self) -> None:
        present = self._compose_file()["services"]
        services: dict[str, Any] = {
            # 旧布局的 compose 里没有 api-b：只写有的
            name: {"environment": {API_ROLE_VARIABLE: name}}
            for name in APIS
            if name in present
        }
        services["provider"] = {
            "image": PROVIDER_IMAGE,
            "command": ["python", "/provider.py"],
            # 应答拖得久，停的时候不等
            "init": True,
            "stop_grace_period": "1s",
            "volumes": [f"{self.work / 'provider.py'}:/provider.py:ro"],
        }
        (self.directory / OVERRIDE).write_text(
            yaml.safe_dump({"services": services}, sort_keys=False), encoding="utf-8"
        )

    def _write_wrapper(self) -> None:
        wrapper = self._bin / "docker"
        wrapper.write_text(_WRAPPER, encoding="utf-8")
        wrapper.chmod(0o755)
        # 不能执行时 bash 会跳过它、悄悄用真的 docker：不记录，也拦不住 image prune
        if shutil.which("docker", path=str(self._bin)) is None or not _runs(wrapper):
            raise RuntimeError(f"the docker wrapper in {self._bin} cannot be executed")

    def _environment(self) -> dict[str, str]:
        # 本机的 COMPOSE_* 与 BILLING_* 不许影响用例，更不许让它碰到别的项目
        return {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("COMPOSE_", "BILLING_", "ACUVEN_", "DEPLOY_TEST_"))
        }

    def _docker_output(self, *arguments: str, text: str | None = None) -> str:
        done = subprocess.run(
            [self._docker, *arguments],
            cwd=self.directory,
            env=self._environment(),
            input=text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if done.returncode != 0:
            raise RuntimeError(f"docker {shlex.join(arguments)[:300]} failed: {done.stderr}")
        return done.stdout


def changed(
    before: Mapping[str, Container | None], after: Mapping[str, Container | None]
) -> Iterable[str]:
    """Services whose container is not the same one any more."""
    return [name for name in after if before.get(name) is None or before[name].id != after[name].id]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _runs(wrapper: Path) -> bool:
    # 走只记录不转发的那条路，不碰 docker
    try:
        done = subprocess.run(
            [wrapper, "image", "prune"], env=os.environ | {"DEPLOY_TEST_COMMANDS": os.devnull}
        )
    except OSError:
        return False
    return done.returncode == 0


def _free_port() -> int:
    """A port chosen here rather than by docker: on Docker Desktop its own choice of a published
    port is only reachable from Windows, not from where the script and the daemon run."""
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]
