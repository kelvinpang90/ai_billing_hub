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
SIGKILL，用来模拟部署中途断开（`Kill`）；会动容器的命令按 `KINDS` 归类，逐类切断（`CUTS`）。
命令一开始就记下来，所以用例能在某条命令执行期间做事（`On`），
再配合容器事件（`Stack.events`）知道容器是什么时候停下的。

清理只按自己的项目名与标签删；口令、密钥都是这次运行现造的，打印日志前会抹掉。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Any

import provider
import yaml
from load import Load, Profile, Result, Target, ask
from versions import API_ROLE_VARIABLE, LABEL, REPO_ROOT, Version, Versions, run

HERE = Path(__file__).resolve().parent
OVERRIDE = "deploy-test.yml"
PROVIDER_IMAGE = "python:3.12-slim"
REGISTRY_IMAGE = "registry:2"
HOST = "127.0.0.1"
MODEL = "claude-haiku-5-5"
DEPLOY_TIMEOUT_SECONDS = 900
APIS = ("api", "api-b")
ALIAS = "billing_api"  # 两个接口容器共用的名字，边缘 nginx 按它转发
PINNED = "deploy/nginx/runtime/api-target.inc"  # 部署途中固定流量指向的临时文件
EDGE_CONFIG = "deploy/nginx/billing.conf"
RELOAD = "^compose exec -T billing_nginx nginx -s reload "

# 部署日志里每确认一次 reload 生效写一行，指向是脚本从运行中的 nginx 读到的
_CONFIRMED = re.compile(r"the reload took effect: .* /nginx-target answers (\S+)")
_RECREATED = re.compile(r"^compose up .*--force-recreate (.+?) ?$")

# 部署脚本会动容器的每一类命令（设计 §2.8 第一张表）：名字 → 包装记下的那一行。
# 写法 bash 与 Python 都认。
KINDS = {
    "nginx config checked": "^run --rm --network none ",
    "dry run": "^compose up .*--dry-run .*redis $",
    "redis started": "^compose up -d --no-build --no-deps redis $",
    "mysql started": "^compose up -d --no-build --no-deps mysql $",
    "edge proxy started": "^compose up -d --no-build --no-deps billing_nginx $",
    "edge proxy recreated": "^compose up .*--force-recreate billing_nginx $",
    "stack stopped": "^compose stop $",
    "containers removed": "^compose rm -f $",
    "account checked": "^compose run .* app.cli db-runtime-account $",
    "migrated": "^compose run .* alembic upgrade head $",
    "api-b replaced": "^compose up .*--force-recreate api-b $",
    "api replaced": "^compose up .*--force-recreate api $",
    "both apis replaced": "^compose up .*--force-recreate api api-b $",
    "others replaced": "^compose up .* celery-worker celery-beat frontend $",
}
# 只看不动的命令。两边都不认识的，`Outcome.moves` 原样列出来
_LOOKING = re.compile(
    r"^(compose (config|ps|pull) |compose exec -T billing_nginx (nginx -t|wget|ps|nslookup) "
    r"|compose exec -T api(-b)? python -c |(ps|images|inspect|pull) |network ls "
    r"|image (inspect|ls|prune|rm) )"
)

_WRAPPER = """\
#!/usr/bin/env bash
# 部署脚本看到的 docker：记录、转发，按要求在某条命令返回后切断整个进程组。
# reload 另记一行当时的临时指向文件：从命令本身看不出流量要去哪。
line="$(printf '%q ' "$@")"
printf '%s\\n' "$line" >> "$DEPLOY_TEST_COMMANDS"
if [ "${1:-} ${2:-}" = "image prune" ]; then
    exit 0
fi
if [[ "$line" == *" nginx -s reload " ]]; then
    pinned="$(tr '\\n' ' ' 2>/dev/null < "$DEPLOY_TEST_PINNED")"
    printf '%s\\n' "$pinned" >> "$DEPLOY_TEST_COMMANDS.reloads"
fi
cut=no
if [ -n "${DEPLOY_TEST_KILL_PATTERN:-}" ] && [[ "$line" =~ $DEPLOY_TEST_KILL_PATTERN ]]; then
    printf 'x' >> "$DEPLOY_TEST_COMMANDS.matched"
    if [ "$(wc -c < "$DEPLOY_TEST_COMMANDS.matched")" -eq "$DEPLOY_TEST_KILL_NTH" ]; then
        cut=yes
    fi
fi
if [ "$cut" = yes ] && [ -n "${DEPLOY_TEST_KILL_INSTEAD:-}" ]; then
    set -- $DEPLOY_TEST_KILL_INSTEAD
fi
rc=0
"$DEPLOY_TEST_DOCKER" "$@" || rc=$?
if [ "$cut" = yes ]; then
    kill -KILL 0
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


# 客户门户的账号与一张访问令牌。令牌只有 10 分钟寿命，所以每次要用时现签。
_CUSTOMER_TOKEN = """
import datetime as dt

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import create_database_engine, create_session_factory
from app.core.tokens import issue_access_token
from app.models.auth import User, UserRole, UserStatus
from app.models.tenancy import Tenant

settings = get_settings()
now = dt.datetime.now(dt.UTC).replace(tzinfo=None, microsecond=0)
with create_session_factory(create_database_engine(settings))() as session:
    user = session.scalar(select(User).where(User.role == UserRole.CUSTOMER))
    if user is None:
        user = User(
            email="customer@deploy-test.example.com",
            password_hash="not-a-real-hash",
            role=UserRole.CUSTOMER,
            status=UserStatus.ACTIVE,
            tenant_id=session.scalar(select(Tenant.id)),
            created_at=now,
            updated_at=now,
        )
        session.add(user)
        session.commit()
    print(
        issue_access_token(
            settings,
            user_id=user.id,
            role=user.role.value,
            session_id="deploy-test",
            now=now,
            password_version=user.password_version,
        )
    )
"""


class SubnetTaken(RuntimeError):
    pass


@dataclass(frozen=True)
class Kill:
    """SIGKILL the whole deploy after the `nth` docker command matching `pattern` returned.

    `pattern` 是 bash 的扩展正则，匹配包装记下的那一行（参数按 bash 的 %q 写法，以空格分隔）。
    写了 `instead` 就不执行那条命令，改为执行它（docker 的参数，以空格分隔）：模拟那条命令做到一半。
    """

    pattern: str
    nth: int = 1
    instead: str = ""


@dataclass(frozen=True)
class On:
    """Call `action` when the `nth` docker command matching `pattern` begins, while it runs.

    `pattern` 是 Python 正则，匹配包装记下的那一行。`action` 在自己的线程里跑，可以等别的事发生；
    它抛出的错误由 `deploy()` 抛出，没等到那条命令也算错。
    """

    pattern: str
    action: Callable[[], None]
    nth: int = 1


@dataclass(frozen=True)
class Event:
    container: str  # 完整编号
    action: str  # kill（发信号）或 die（已经停下）
    at: float  # epoch 秒


# 在哪里切断部署：每一类命令第一次返回之后，加上正常部署里的三次 reload（固定、切换、取消固定）
CUTS = {name: Kill(pattern) for name, pattern in KINDS.items()} | {
    "reload to api": Kill(RELOAD, 1),
    "reload to api-b": Kill(RELOAD, 2),
    "reload to both": Kill(RELOAD, 3),
}


def _pinned_target(content: str) -> str:
    """Where the text of the temporary target file sends traffic; no file means both."""
    if not content.strip():
        return "both"
    found = re.search(r"set \$billing_target (\S+);", content)
    return found[1] if found else content


def edge_config(name: str, *, other_key: bool) -> dict[str, str]:
    """The nginx configuration for a version; a running nginx tells its `name` when asked.

    `other_key` 换掉标准 AI 接口那个限流区的 key，大小不变：`nginx -t` 能过，reload 命令也返回 0，
    但运行中的主进程会拒绝整份新配置（设计 §2.2）。`name` 写在一个多加的地址里，看它的回答就知道
    内存里跑的是哪一份，见 `Stack.edge_config_in_use`。
    """
    text = (REPO_ROOT / EDGE_CONFIG).read_text(encoding="utf-8")
    zone = "limit_req_zone $binary_remote_addr zone=billing_ai_standard:"
    place = "    location = /nginx-target {\n"
    assert text.count(zone) == text.count(place) == 1
    if other_key:
        text = text.replace(zone, zone.replace("$binary_remote_addr", "$remote_addr"))
    marker = (
        f'    location = /deploy-test-config {{\n        return 200 "config {name}\\n";\n    }}\n\n'
    )
    return {EDGE_CONFIG: text.replace(place, marker + place)}


class Events:
    """The stop signals and exits of the stack's containers, as docker reports them."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def all(self) -> list[Event]:
        events = []
        for line in _read(self._path).splitlines(keepends=True):
            if line.endswith("\n"):
                event = json.loads(line)
                events.append(Event(event["Actor"]["ID"], event["Action"], event["timeNano"] / 1e9))
        return events

    def wait(self, container: str, action: str, seconds: float = 120) -> Event:
        deadline = time.monotonic() + seconds
        while True:
            for event in self.all():
                if (event.container, event.action) == (container, action):
                    return event
            if time.monotonic() > deadline:
                raise AssertionError(f"no {action} event of {container[:12]} within {seconds}s")
            time.sleep(0.02)


@dataclass(frozen=True)
class Outcome:
    returncode: int  # 被 Kill 切断时是 -9
    log: str
    commands: tuple[str, ...]  # 脚本发出的 docker 命令，按顺序
    seconds: float
    problems: tuple[str, ...] = ()  # `On` 的动作出的错，或没等到的命令
    began: float = 0.0  # epoch 秒
    reloads: tuple[str, ...] = ()  # 每次 reload 时临时指向文件的内容，空的是没有这个文件

    @property
    def moves(self) -> list[str]:
        """Every command that can touch a container, in order, by its name in `CUTS`.

        reload 按当时要的指向命名。认不出的命令原样列出，和哪一类都对不上。
        """
        names = []
        reloads = iter(self.reloads)
        for line in self.commands:
            if re.match(RELOAD, line):
                names.append(f"reload to {_pinned_target(next(reloads))}")
            elif not _LOOKING.match(line):
                kinds = [name for name, pattern in KINDS.items() if re.match(pattern, line)]
                names.append(kinds[0] if len(kinds) == 1 else line)
        return names

    @property
    def targets(self) -> list[str]:
        """Where traffic went, in order, according to the confirmed reloads.

        连着几次 reload 指向同一个算一项：回滚会把第 5 步重做一遍，流量没有变。
        """
        return [target for target, _ in groupby(_CONFIRMED.findall(self.log))]

    @property
    def recreated(self) -> list[str]:
        """The services of every `up --force-recreate`, in order."""
        return [match[1] for line in self.commands if (match := _RECREATED.match(line))]

    def confirmed(self, nth: int = 1) -> float:
        """From when on the nth confirmed reload certainly holds, in epoch seconds."""
        return self.logged(_CONFIRMED.pattern, nth) + 1

    def logged(self, pattern: str, nth: int = 1) -> float:
        """When the nth log line matching `pattern` was written, in epoch seconds.

        日志只写到秒，这里给的是那一秒的开头：真正的时刻在它之后不到一秒。
        """
        lines = [line for line in self.log.splitlines() if re.search(pattern, line)]
        assert len(lines) >= nth, f"{len(lines)} log lines match {pattern!r}, wanted {nth}"
        hours, minutes, seconds = map(int, lines[nth - 1][:8].split(":"))
        day = 86_400
        at = self.began // day * day + hours * 3600 + minutes * 60 + seconds
        return at if at >= int(self.began) else at + day  # 过了零点（UTC）


@dataclass(frozen=True)
class Container:
    id: str
    image: str
    status: str
    health: str
    started: str  # docker 记的启动时间；编号没变但重启过，也看得出来


@dataclass(frozen=True)
class Network:
    id: str
    subnet: str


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
        registry = f"{HOST}:{free_port()}"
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
        on: Sequence[On] = (),
        environment: Mapping[str, str] | None = None,
    ) -> Outcome:
        """Run deploy/deploy.sh for `version`; `manual` is a workflow_dispatch (outage allowed)."""
        self.checkout(version)
        outcome = self.script(
            ["bash", "deploy/deploy.sh", version.sha],
            kill=kill,
            on=on,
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
        if outcome.problems:
            raise AssertionError("; ".join(outcome.problems))
        return outcome

    def script(
        self,
        command: list[str],
        *,
        kill: Kill | None = None,
        on: Sequence[On] = (),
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
            "DEPLOY_TEST_PINNED": str(self.directory / PINNED),
        }
        if kill is not None:
            env |= {
                "DEPLOY_TEST_KILL_PATTERN": kill.pattern,
                "DEPLOY_TEST_KILL_NTH": str(kill.nth),
                "DEPLOY_TEST_KILL_INSTEAD": kill.instead,
            }
        began, clock = time.monotonic(), time.time()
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
            watch = _Watch(commands, on)
            try:
                returncode = process.wait(DEPLOY_TIMEOUT_SECONDS)
            except BaseException:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                self.logs.append(f"--- cut off\n{_read(output)}")
                raise
            finally:
                problems = watch.close()
        reloads = Path(f"{commands}.reloads")
        return Outcome(
            returncode,
            _read(output),
            tuple(_read(commands).splitlines()),
            time.monotonic() - began,
            problems,
            clock,
            tuple(_read(reloads).splitlines()) if reloads.exists() else (),
        )

    def cut_off(self, version: Version, name: str, *, manual: bool = False) -> Outcome:
        """Deploy `version` and cut the script off right after the command `CUTS` calls `name`."""
        outcome = self.deploy(version, manual=manual, kill=CUTS[name])
        assert outcome.returncode == -9, f"the deploy was not cut off after {name!r}"
        assert outcome.moves[-1] == name, outcome.moves
        return outcome

    def redeploy(self, version: Version) -> Outcome:
        """The deploy after a cut one, by a merge: it succeeds and leaves nothing behind."""
        outcome = self.deploy(version)
        assert outcome.returncode == 0
        assert not (self.directory / PINNED).exists()
        self.assert_serving(version)
        return outcome

    def cut_off_under_load(
        self, version: Version, name: str, target: Target, profile: Profile | None = None
    ) -> Outcome:
        """Cut a deploy off, deploy the same version again; no request fails. Returns the second.

        请求从切断之前就开始，一直到第二次部署结束。
        """
        self.wait_for_empty_outbox()
        events_before = self.usage_events()
        label = name.replace(" ", "-")
        with Load(label, target, profile or Profile()) as load:
            load.wait_until_answered()
            cut = self.cut_off(version, name)
            outcome = self.redeploy(version)
        print(
            f"\ncut off after {name!r}: {cut.seconds:.0f}s, deployed again:"
            f" {outcome.seconds:.0f}s\n{load.summary()}"
        )
        self.assert_billed_once(load, events_before)
        self.assert_both_answer(target, f"after-{label}")
        return outcome

    def start_by_hand(self, version: Version) -> None:
        """Bring `version` up with plain docker compose, the way an older layout got there.

        不经过部署脚本。栈里已经有东西时，把应用、前端与边缘 nginx 按这一版重建，多出来的服务删掉，
        数据库与 Redis 留着，上次部署留下的固定指向也清掉。最后写下部署脚本成功后会留的两样东西：
        钉在 `.env` 里的镜像与成功记录。
        """
        self.checkout(version)
        (self.directory / PINNED).unlink(missing_ok=True)
        env_file = self.directory / ".env"
        images = {
            "BILLING_IMAGE": version.image,
            "BILLING_FRONTEND_IMAGE": version.frontend_image,
        }
        kept = [line for line in _read(env_file).splitlines() if line.split("=")[0] not in images]
        env_file.write_text(
            "".join(f"{line}\n" for line in [*kept, *(f"{k}={v}" for k, v in images.items())]),
            encoding="utf-8",
        )
        values = dict(line.split("=", 1) for line in kept)
        self.compose("pull", "--quiet", "api", "frontend")
        self.compose("up", "-d", "--no-build", "--wait", "mysql", "redis")
        run_once = ("run", "--rm", "--no-deps", "-T")
        self.compose(
            *(*run_once, "-e", "BILLING_MYSQL_ROOT_PASSWORD"),
            *("api", "python", "-m", "app.cli", "db-runtime-account"),
            environment={"BILLING_MYSQL_ROOT_PASSWORD": values["BILLING_MYSQL_ROOT_PASSWORD"]},
        )
        url = f"billing:{values['BILLING_MYSQL_PASSWORD']}@mysql:3306/billing?charset=utf8mb4"
        self.compose(
            *(*run_once, "-e", "BILLING_DATABASE_URL", "api", "alembic", "upgrade", "head"),
            environment={"BILLING_DATABASE_URL": f"mysql+pymysql://{url}"},
        )
        rest = [name for name in self.services() if name not in ("mysql", "redis")]
        self.compose(
            *("up", "-d", "--no-build", "--no-deps", "--force-recreate", "--remove-orphans"),
            *("--wait", *rest),
        )
        (self.work / "last-good-deploy").write_text(
            f"tag={version.sha}\napi_image={version.image}\n"
            f"frontend_image={version.frontend_image}\n",
            encoding="utf-8",
        )

    def on_subnet(self, subnet: str) -> dict[str, str]:
        """The checked-out files with another subnet, everywhere the present one is written."""
        present = self._compose_file()["networks"]["default"]["ipam"]["config"][0]["subnet"]
        files = {}
        for path in ("docker-compose.yml", EDGE_CONFIG):
            text = (self.directory / path).read_text(encoding="utf-8")
            assert present in text, path
            files[path] = text.replace(present, subnet)
        return files

    def occupy(self, subnet: str) -> None:
        """Another network on this host, which has nothing to do with the stack."""
        self._docker_output(
            *("network", "create", "--label", f"{LABEL}={self.project}", "--subnet", subnet),
            f"{self.project}-other",
        )

    @contextmanager
    def foreign_container(self) -> Iterator[str]:
        """A container on the project network that is not part of the stack; yields its id."""
        network = self.network()
        assert network is not None
        container = self._docker_output(
            *("run", "-d", "--init", "--name", f"{self.project}-foreign"),
            *("--label", f"{LABEL}={self.project}", "--network", network.id),
            *(PROVIDER_IMAGE, "sleep", "infinity"),
        ).strip()
        try:
            yield container
        finally:
            self._docker_output("rm", "-f", container)

    def start_over(self) -> None:
        """Remove the stack with its data, as if nothing had ever been deployed here."""
        self._remove_stack()
        (self.work / "last-good-deploy").unlink(missing_ok=True)
        (self.directory / PINNED).unlink(missing_ok=True)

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
            state["State"]["StartedAt"],
        )

    def is_running(self, container: str) -> bool:
        state = json.loads(self._docker_output("inspect", container))[0]["State"]
        return state["Running"]

    def containers(self) -> dict[str, Container | None]:
        return {service: self.container(service) for service in self.services()}

    def network(self) -> Network | None:
        """The project network; None when there is none."""
        found = self._docker_output(
            *("network", "ls", "-q", "--no-trunc"),
            *("--filter", f"label=com.docker.compose.project={self.project}"),
        ).split()
        if not found:
            return None
        (network,) = json.loads(self._docker_output("network", "inspect", *found))
        (config,) = network["IPAM"]["Config"]
        return Network(network["Id"], config["Subnet"])

    def assert_names_resolve(self) -> None:
        """Every service finds every service by its name, at the address that one has now."""
        services = self.services()
        addresses = {service: self.addresses(service) for service in services}
        script = 'for name in "$@"; do echo "$name $(getent hosts "$name")"; done'
        for service in services:
            answer = self.compose("exec", "-T", service, "sh", "-c", script, "sh", *services)
            found = {line.split()[0]: line.split()[1:2] for line in answer.splitlines()}
            for name in services:
                assert set(found[name]) & addresses[name], f"{service} finds {name}: {found[name]}"

    def aliases(self, container: Container) -> set[str]:
        """The names other containers of this stack can find it under."""
        networks = self._networks(container.id)
        return {name for network in networks.values() for name in network["Aliases"] or ()}

    def api_at(self, address: str) -> str | None:
        """Which api has this address now; the provider reports where a request came from."""
        for service in APIS:
            if self.container(service) is not None and address in self.addresses(service):
                return service
        return None

    def addresses(self, service: str) -> set[str]:
        """The addresses of a service's container; one per network it is on."""
        container = self.container(service)
        assert container is not None, service
        return {network["IPAddress"] for network in self._networks(container.id).values()}

    def _networks(self, container: str) -> dict[str, Any]:
        state = json.loads(self._docker_output("inspect", container))[0]
        return state["NetworkSettings"]["Networks"]

    @contextmanager
    def events(self) -> Iterator[Events]:
        """Records the stops of this stack's containers until the block ends.

        ⚠️ 要边跑边收：docker 自己只留最近的 256 条，健康检查几分钟就把它挤满。
        """
        self._runs += 1
        path = self.work / f"run-{self._runs}.events"
        with path.open("wb") as sink:
            process = subprocess.Popen(
                [
                    *(self._docker, "events", "--format", "{{json .}}"),
                    *("--filter", "type=container", "--filter", "event=kill"),
                    *("--filter", "event=die"),
                    *("--filter", f"label=com.docker.compose.project={self.project}"),
                ],
                stdout=sink,
            )
        try:
            # 订阅生效之后才算开始：第一次收到东西之前没有任何提示，留一点时间
            time.sleep(1)
            assert process.poll() is None, "docker events ended at once"
            yield Events(path)
        finally:
            process.terminate()
            process.wait()

    def signal_api(self, service: str, command: str) -> str:
        """`docker stop`, `kill` or `pause` one api; returns the id of its container."""
        container = self.container(service)
        assert container is not None and container.status == "running", service
        self._docker_output(command, container.id)
        return container.id

    def start_again(self, service: str) -> None:
        """Start a stopped container and wait until it is healthy and serves again."""
        self.compose("up", "-d", "--no-build", "--no-deps", "--no-recreate", "--wait", service)

    def assert_serving(self, version: Version) -> None:
        """Everything runs `version` and is healthy; both apis have the alias and get traffic."""
        containers = self.containers()
        assert set(APIS) < set(containers)
        for service, container in containers.items():
            assert container is not None, f"{service} does not exist"
            assert (container.status, container.health) == ("running", "healthy"), service
        for service in (*APIS, "celery-worker", "celery-beat"):
            assert containers[service].image == version.image, service
        assert containers["frontend"].image == version.frontend_image
        for service in APIS:
            assert ALIAS in self.aliases(containers[service]), f"{service} has no alias {ALIAS}"
        assert self.nginx_target() == "both"

    def assert_both_answer(self, target: Target, name: str) -> int:
        """Requests really reach both apis, judging by where the provider sees them come from.

        返回发了几个，个个成功。
        """
        seen: set[str | None] = set()
        for number in range(40):
            result = ask(target, f"{name}-probe-{number}", 0)
            assert result.ok, result
            seen.add(self.api_at(self.provider_sources()[result.request_id]))
            if seen == set(APIS):
                return number + 1
        raise AssertionError(f"40 requests in a row only reached {seen}")

    def nginx_target(self) -> str:
        """Where the edge proxy sends AI traffic now: both, api or api-b."""
        return self.compose(
            *("exec", "-T", "billing_nginx", "wget", "-q", "-O", "-"),
            "http://127.0.0.1/nginx-target",
        ).strip()

    def wait_for_nginx_target(self, target: str, seconds: float = 10) -> None:
        """`nginx -s reload` only sends a signal; the answer changes a moment later."""
        deadline = time.monotonic() + seconds
        while (answer := self.nginx_target()) != target:
            assert time.monotonic() < deadline, f"nginx sends traffic to {answer}, not {target}"
            time.sleep(0.2)

    def edge_config_in_use(self) -> str:
        """The name given to `edge_config`, as answered by the running edge proxy."""
        answer = self.compose(
            *("exec", "-T", "billing_nginx", "wget", "-q", "-T", "5", "-O", "-"),
            "http://127.0.0.1/deploy-test-config",
        ).strip()
        # 没有这个地址的配置会把请求交给前端，回的是页面
        assert answer.startswith("config "), answer[:200]
        return answer.removeprefix("config ")

    def compose(
        self,
        *arguments: str,
        text: str | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        return self._docker_output("compose", *arguments, text=text, environment=environment)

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
        return self._ask_provider("calls")

    def provider_sources(self) -> dict[str, str]:
        """The address each request id came from."""
        return self._ask_provider("sources")

    def _ask_provider(self, what: str) -> dict[str, Any]:
        code = (
            "import urllib.request as u;"
            f"answer = u.urlopen('http://127.0.0.1:{provider.PORT}/{what}', timeout=10);"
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

    def customer_token(self) -> str:
        """A session of the seeded customer's portal account, valid for ten minutes."""
        token = self.compose("exec", "-T", "api", "python", "-", text=_CUSTOMER_TOKEN).strip()
        return self._secret(token)

    def fill_export(self, rows: int) -> str:
        """Billed events for one day, about 1 KB each as CSV; returns the query that exports them.

        照一条真的已计费事件复制，金额改成 0（0 元事件没有账本行）。编号里填双引号：CSV 里一个变
        两个，行更宽，但仍是单字节字符，接口拼文件时不多占内存。
        """
        self.wait_for_empty_outbox()
        billed = "SELECT id FROM usage_events WHERE status = 'PROCESSED' ORDER BY id LIMIT 1"
        deadline = time.monotonic() + 60
        while not (template := self.sql(billed)):
            assert time.monotonic() < deadline, "no usage event has been billed"
            time.sleep(1)
        changes = {
            "public_id": "UUID()",
            "event_id": "RPAD(CONCAT('export-', n), 64, '\"')",
            "request_id": "REPEAT('\"', 128)",
            "conversation_id": "REPEAT('\"', 128)",
            "feature": "REPEAT('\"', 64)",
            "billable_cost": "0",
            "wallet_transaction_id": "NULL",
            "occurred_at": "'2026-01-15 00:00:00' + INTERVAL n SECOND",
        }
        columns = self.sql(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'usage_events' AND column_name <> 'id' AND extra NOT LIKE '%GEN%'"
        ).split()
        assert set(changes) < set(columns)
        self.sql(
            f"SET SESSION cte_max_recursion_depth = {rows};"
            f" INSERT INTO usage_events ({', '.join(columns)})"
            f" WITH RECURSIVE numbers (n) AS"
            f" (SELECT 1 UNION ALL SELECT n + 1 FROM numbers WHERE n < {rows})"
            f" SELECT {', '.join(changes.get(name, name) for name in columns)}"
            f" FROM usage_events JOIN numbers WHERE usage_events.id = {template};"
            " ANALYZE TABLE usage_events;"
        )
        return "from_date=2026-01-15&to_date=2026-01-15"

    def mix_versions(self, old: Version, new: Version) -> None:
        """Leave `old` on api and `new` on api-b, which serves alone: a deploy cut off halfway."""
        self.cut_off(new, "reload to api-b")
        self.wait_for_nginx_target("api-b")
        images = {name: self.container(name).image for name in (*APIS, "celery-worker")}
        assert images == {"api": old.image, "api-b": new.image, "celery-worker": old.image}

    def schema(self) -> str:
        """The migration the database is at, and every column of every table."""
        return self.sql(
            "SELECT version_num FROM alembic_version;"
            " SELECT table_name, column_name, column_type FROM information_schema.columns"
            " WHERE table_schema = DATABASE() ORDER BY 1, 2"
        )

    def volumes(self) -> dict[str, str]:
        """When each named volume was made."""
        names = self._docker_output(
            *("volume", "ls", "-q"),
            *("--filter", f"label=com.docker.compose.project={self.project}"),
        ).split()
        if not names:
            return {}
        volumes = json.loads(self._docker_output("volume", "inspect", *names))
        return {volume["Name"]: volume["CreatedAt"] for volume in volumes}

    def kept_data(self) -> tuple[dict[str, str], int]:
        """When each named volume was made, and how many usage events there are."""
        return self.volumes(), self.usage_events()

    def usage_events(self) -> int:
        return int(self.sql("SELECT COUNT(*) FROM usage_events"))

    def assert_billed_once(
        self,
        load: Load,
        events_before: int,
        *,
        others: Sequence[Result] = (),
        may_fail: Callable[[Result], bool] = lambda result: False,
    ) -> None:
        """Every request succeeded, reached the provider once and left one usage event.

        `others` 是负载以外单独发的请求，同样算数。`may_fail` 认得出的失败除外：供应商至多收到一次；
        它可能记过用量才断，所以事件条数允许多出这几条。
        """
        results = [*load.results, *others]
        excused = [result for result in results if not result.ok and may_fail(result)]
        lost = [result for result in results if not result.ok and result not in excused]
        assert not lost, f"{lost[:5]}\n{load.summary()}"
        calls = self.provider_calls()
        for result in results:
            count = calls.get(result.request_id, 0)
            assert count == 1 or (count == 0 and result in excused), (count, result)
        self.wait_for_empty_outbox()
        answered = len(results) - len(excused)
        events = self.usage_events() - events_before
        assert answered <= events <= answered + len(excused), (answered, events)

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
        ours = f"label={LABEL}={self.project}"
        self._remove((("ps", "-aq", "--filter", ours), ("rm", "-f", "-v")))
        self._remove_stack()
        self._remove(
            (("network", "ls", "-q", "--filter", ours), ("network", "rm")),
            (("image", "ls", "-aq", "--filter", ours), ("image", "rm", "-f")),
        )
        for directory in (self.work, self._bin):
            shutil.rmtree(directory, ignore_errors=True)

    def _remove_stack(self) -> None:
        mine = f"label=com.docker.compose.project={self.project}"
        self._remove(
            (("ps", "-aq", "--filter", mine), ("rm", "-f", "-v")),
            (("network", "ls", "-q", "--filter", mine), ("network", "rm")),
            (("volume", "ls", "-q", "--filter", mine), ("volume", "rm")),
        )

    def _remove(self, *kinds: tuple[tuple[str, ...], tuple[str, ...]]) -> None:
        for listing, removal in kinds:
            found = subprocess.run(["docker", *listing], capture_output=True, text=True).stdout
            if ids := list(dict.fromkeys(found.split())):
                done = subprocess.run(["docker", *removal, *ids], capture_output=True, text=True)
                if done.returncode != 0:
                    print(f"cleanup: docker {' '.join(removal)}: {done.stderr.strip()}")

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
        self.port = free_port()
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
        # 边缘 nginx 的内核缓冲区固定得小：默认能自动长到两边各几 MB、机器不同大小也不同，
        # 慢速下载的后半截有时在 85 秒之内就全到了 nginx 手上，「拖过 85 秒」就造不出来。
        services.setdefault("billing_nginx", {})["sysctls"] = {
            "net.ipv4.tcp_rmem": "4096 131072 262144",
            "net.ipv4.tcp_wmem": "4096 16384 262144",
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

    def _docker_output(
        self,
        *arguments: str,
        text: str | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        done = subprocess.run(
            [self._docker, *arguments],
            cwd=self.directory,
            env=self._environment() | dict(environment or {}),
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


class _Watch:
    """Follows the commands the wrapper writes down and starts the actions they trigger."""

    def __init__(self, commands: Path, on: Sequence[On]) -> None:
        self._commands = commands
        self._waiting = list(on)
        self._actions: list[threading.Thread] = []
        self._problems: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._follow, daemon=True)
        self._thread.start()

    def close(self) -> tuple[str, ...]:
        self._stop.set()
        self._thread.join()
        for action in self._actions:
            action.join()
        missed = [f"no docker command matched {on.pattern!r}" for on in self._waiting]
        return (*self._problems, *missed)

    def _follow(self) -> None:
        last = False
        while not last and self._waiting:
            last = self._stop.wait(0.05)
            lines = _read(self._commands).splitlines()
            for on in list(self._waiting):
                if sum(bool(re.search(on.pattern, line)) for line in lines) >= on.nth:
                    self._waiting.remove(on)
                    action = threading.Thread(target=self._act, args=(on,), daemon=True)
                    self._actions.append(action)
                    action.start()

    def _act(self, on: On) -> None:
        try:
            on.action()
        except Exception as error:
            self._problems.append(f"{on.pattern!r}: {error!r}")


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


def free_port() -> int:
    """A port chosen here rather than by docker: on Docker Desktop its own choice of a published
    port is only reachable from Windows, not from where the script and the daemon run."""
    with socket.socket() as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]
