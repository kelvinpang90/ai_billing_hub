"""整份 deploy.sh 的走向（AIH-TASK-292）。

对应 docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.4、§2.5、§2.8、§5，§7「命令清单」
「第 4 步失败的走向」「每个服务都有人管」「不碰运行中的 MySQL 与 nginx」。

真的执行 `deploy/deploy.sh` 与它 source 的 infra.sh、edge.sh、rollout.sh，只把 docker、curl、
flock 换成假的，把 migration_compat.sh 换成只记参数的桩（它自己的用例在
test_deploy_migration_compat.py，要真的 git 仓库）。假 docker 把整栈放在一份 JSON 里，
每次 `up` 时按 nginx 当时的指向判断有没有重建正在接流量的接口，记进 violations。
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"

REPO = "ghcr.io/acme/billing"
OLD_TAG = "a" * 40
NEW_TAG = "b" * 40
MID_TAG = "c" * 40
OLD, NEW, MID = (f"{REPO}:{tag}" for tag in (OLD_TAG, NEW_TAG, MID_TAG))
OLD_WEB, NEW_WEB = (f"{REPO}-frontend:{tag}" for tag in (OLD_TAG, NEW_TAG))
OTHERS = ("celery-worker", "celery-beat", "frontend")
SERVICES = ("mysql", "redis", "api", "api-b", *OTHERS, "billing_nginx")
PINNED = "deploy/nginx/runtime/api-target.inc"

FAKE_DOCKER = r'''
import json, os, re, sys
from pathlib import Path

root = Path(os.environ["FAKE_STATE"])
state_file = root / "state.json"
state = json.loads(state_file.read_text(encoding="utf-8"))
args = sys.argv[1:]
containers = state["containers"]
fail = state["fail"]
PINNED = root / "deploy/nginx/runtime/api-target.inc"
FLAGS = ("-d", "--no-build", "--no-deps", "--force-recreate", "--dry-run")


def finish(code=0, out="", err=""):
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(code)


def unexpected():
    finish(2, err="unexpected: " + " ".join(args) + "\n")


def record(line):
    state["calls"].append(line)


def failing(step):
    """fail[step] is how many more times that step fails; -1 is forever."""
    left = fail.get(step, 0)
    if left > 0:
        fail[step] = left - 1
    return left != 0


def disk_target():
    if not PINNED.exists():
        return "both"
    return re.search(r"billing_target (\S+);", PINNED.read_text(encoding="utf-8")).group(1)


def live():
    return state["nginx"]["live"] or "both"


def running(service):
    return containers.get(service, {}).get("status") in ("running", "paused")


def image_of(service):
    if service == "frontend":
        return os.environ.get("BILLING_FRONTEND_IMAGE", "web:local")
    if service in ("mysql", "redis", "billing_nginx"):
        return service + ":1"
    return os.environ.get("BILLING_IMAGE", "acuven-billing-hub:local")


def start(service):
    state["seq"] += 1
    image = image_of(service)
    health, ai = "healthy", True
    if image in state["bad"].get(service, []) or failing("health " + service):
        health, ai = "unhealthy", False
    containers[service] = {
        "id": f"{service}-r{state['seq']}", "status": "running", "health": health,
        "image": image, "hash": state["hashes"].get(service, "h"), "alias": True, "ai": ai,
    }
    if service == "billing_nginx":
        state["nginx"] = {"live": disk_target(), "workers": [[state["seq"] * 10, "active"]],
                          "stale": False}


def up(rest):
    flags = [a for a in rest if a in FLAGS]
    services = [a for a in rest if a not in FLAGS]
    record("up " + " ".join(rest))
    if not services or "--no-deps" not in flags or "--no-build" not in flags:
        state["violations"].append("up " + " ".join(rest))
    network = state["network"]
    if "--dry-run" in flags:
        if failing("dry-run"):
            finish(1, err="boom\n")
        finish(out="" if not network["changed"] else " Network billing_default Recreate\n")
    if not network["exists"] or (network["changed"] and not containers):
        network["exists"] = False
        if failing("network"):
            finish(1, err="Pool overlaps with other one on this address space\n")
        network.update(exists=True, changed=failing("network stays old"))
    for service in services:
        if failing("up " + service):
            finish(1, err="cannot start " + service + "\n")
    for service in services:
        old = containers.get(service)
        if running(service):
            if service in ("api", "api-b") and running("billing_nginx") \
                    and live() in ("both", service):
                state["violations"].append(f"recreated {service} while nginx sends to {live()}")
            if service in ("mysql", "billing_nginx"):
                state["violations"].append("touched the running " + service)
        same = old and old["status"] == "running" and old["image"] == image_of(service) \
            and old["hash"] == state["hashes"].get(service, "h")
        if same and "--force-recreate" not in flags:
            continue
        start(service)
    finish()


def nginx_exec(rest):
    nginx = state["nginx"]
    if containers.get("billing_nginx", {}).get("status") != "running":
        finish(1, err="not running\n")
    command = " ".join(rest)
    if command.startswith("wget"):
        finish(out=(nginx["live"] or "<!doctype html>") + "\n")
    if command == "ps -o pid,args":
        lines = ["PID COMMAND", "1 nginx: master process nginx"]
        for pid, kind in nginx["workers"]:
            tail = " is shutting down" if kind == "shutting" else ""
            lines.append(f"{pid} nginx: worker process{tail}")
        nginx["workers"] = [w for w in nginx["workers"] if w[1] == "active"]
        finish(out="\n".join(lines) + "\n")
    if command == "nginx -t":
        finish()
    if command == "nginx -s reload":
        record("reload " + disk_target())
        if not nginx["stale"]:
            state["seq"] += 1
            nginx["workers"] = [[p, "shutting"] for p, _ in nginx["workers"]]
            nginx["workers"].append([state["seq"] * 10, "active"])
            nginx["live"] = disk_target()
        finish()
    if command.startswith("nslookup"):
        out = "Server: 127.0.0.11\nAddress: 127.0.0.11:53\n\n"
        for service, ip in (("api", "10.0.0.3"), ("api-b", "10.0.0.4")):
            if running(service) and containers[service]["alias"]:
                out += f"Name:\tbilling_api\nAddress: {ip}\n"
        finish(out=out)
    unexpected()


def compose(verb, rest):
    if verb == "config":
        if rest == ["--no-interpolate"]:
            finish(out="name: billing\nservices:\n")
        if rest == ["--services"]:
            finish(out="\n".join(state["services"]) + "\n")
        if rest[:1] == ["--hash"]:
            finish(out=f"{rest[1]} {state['hashes'].get(rest[1], 'h')}\n")
        if rest == ["--format", "json"]:
            finish(out=json.dumps({"services": {"billing_nginx": {
                "image": "nginx:test",
                "volumes": [{"type": "bind", "source": "/srv/conf", "target": "/etc/nginx/conf.d",
                             "read_only": True},
                            {"type": "volume", "source": "cache", "target": "/cache"}],
            }}}))
        unexpected()
    if verb == "pull":
        record("pull " + " ".join(rest))
        finish(1 if failing("pull") else 0)
    if verb == "ps":
        wanted = [a for a in rest if a in state["services"]]
        finish(out="".join(
            f"{s} {containers[s]['health']}\n" for s in wanted if running(s)))
    if verb == "exec":
        service, command = rest[1], rest[2:]
        if service == "billing_nginx":
            nginx_exec(command)
        box = containers.get(service, {})
        ok = box.get("status") == "running" and (box["ai"] or command[3] == "/healthz")
        finish(0 if ok and box["health"] == "healthy" else 1)
    if verb == "up":
        up(rest)
    if verb == "stop":
        record("stop " + " ".join(rest))
        for name, box in containers.items():
            if failing("stop " + name):
                finish(1, err="cannot stop " + name + "\n")
            box["status"] = "exited"
        finish()
    if verb == "rm":
        record("rm " + " ".join(rest))
        for name in list(containers):
            if failing("rm " + name):
                finish(1, err="cannot remove " + name + "\n")
            if not running(name):
                del containers[name]
        finish()
    if verb == "run":
        step = "migrate" if "alembic" in rest else "account"
        record("run " + step)
        state["runs"].append([step, " ".join(rest), sorted(
            k for k in os.environ if k in ("BILLING_DATABASE_URL", "BILLING_MYSQL_ROOT_PASSWORD"))])
        finish(1 if failing(step) else 0)
    unexpected()


def by_id(wanted):
    for service, box in containers.items():
        if box["id"] == wanted:
            return service, box
    finish(1, err="No such object\n")


if args[0] == "compose":
    compose(args[1], args[2:])
if args[0] == "run":
    record("docker " + " ".join(args))
    finish(1 if failing("nginx -t") else 0)
if args[0] == "pull":
    record("docker " + " ".join(args))
    if failing("pull rollback"):
        finish(1)
    state["images"].append(args[-1])
    finish()
if args[0] == "network":
    finish(out="billing_default\n" if state["network"]["exists"] else "")
if args[0] == "image":
    if args[1] == "prune":
        finish()
    if args[1] == "inspect":
        known = args[-1] in state["images"]
        finish(0 if known else 1, out="sha:" + args[-1] + "\n" if known else "")
if args[0] == "images":
    finish()
if args[0] == "ps":
    line = " ".join(args)
    template = args[args.index("--format") + 1]
    if "network=" in line:
        rows = [f"{b['id']}|billing|{s}|False" for s, b in containers.items()]
        finish(out="\n".join(rows + state["foreign"]) + "\n")
    match = re.search(r"compose\.service=(\S+)", line)
    boxes = [b for s, b in containers.items() if match is None or s == match.group(1)]
    key = {"{{.ID}}": "id", "{{.Image}}": "image"}[template]
    finish(out="".join(b[key] + "\n" for b in boxes))
if args[0] == "inspect":
    service, box = by_id(args[-1])
    template = args[2]
    if ".Aliases" in template:
        finish(out=("billing_api " if box["alias"] else "") + service)
    if "IPAddress" in template:
        ips = {"api": "10.0.0.3", "api-b": "10.0.0.4"}
        finish(out=f"billing_default {ips.get(service, '10.0.0.9')}\n")
    last = "sha:" + box["image"] if "{{.Image}}" in template else box["hash"]
    if "config-hash" not in template and "{{.Image}}" not in template:
        last = ""
    finish(out=f"{box['status']} {box['health']} {last}\n")
unexpected()
'''

COMPAT_STUB = """
check_migration_compat() {
    printf '%s %s\\n' "$1" "$2" >> "$FAKE_STATE/compat"
    [ ! -e "$FAKE_STATE/compat_refuses" ]
}
"""

FAKE_CURL = """#!/usr/bin/env bash
[ ! -e "$FAKE_STATE/smoke_fails" ] || exit 22
case "$*" in
    */healthz/ai) printf '%s' '{"data":{"status":"ok"},"error":null}' ;;
    *" -D - "*) printf 'x-frame-options: DENY\\r\\n' ;;
esac
"""

# ⚠️ 先 `cd` 再用 `$PWD` 拼 PATH，理由同 test_deploy.py 的 RUNNER。
RUNNER = """#!/usr/bin/env bash
cd "$1"
export FAKE_STATE="$1"
export PATH="$PWD/bin:$PATH"
export ACUVEN_DEPLOY_LOCK="$PWD/deploy.lock"
exec bash "$PWD/deploy/deploy.sh" "$2"
"""

ENV_FILE = """BILLING_MYSQL_ROOT_PASSWORD=root-passphrase
BILLING_MYSQL_PASSWORD=migration-passphrase
"""


def box(service: str, image: str, **changes) -> dict:
    base = {
        "id": f"{service}-0",
        "status": "running",
        "health": "healthy",
        "image": image,
        "hash": "h",
        "alias": True,
        "ai": True,
    }
    return base | changes


def healthy_stack() -> dict:
    images = dict.fromkeys(SERVICES, OLD)
    images |= {"mysql": "mysql:1", "redis": "redis:1", "billing_nginx": "billing_nginx:1"}
    images["frontend"] = OLD_WEB
    return {
        "containers": {name: box(name, images[name]) for name in SERVICES},
        "services": list(SERVICES),
        "nginx": {"live": "both", "workers": [[7, "active"]], "stale": False},
        "network": {"exists": True, "changed": False},
        "hashes": {},
        "images": [OLD, NEW, MID, OLD_WEB, NEW_WEB],
        "bad": {},
        "fail": {},
        "foreign": [],
        "calls": [],
        "runs": [],
        "violations": [],
        "seq": 0,
    }


@dataclass
class Result:
    code: int
    out: str
    state: dict
    work: Path

    @property
    def calls(self) -> list[str]:
        return self.state["calls"]

    def moved(self) -> list[str]:
        """会动容器的调用。预演、一次性的 nginx -t、拉镜像不算。"""
        return [
            call
            for call in self.calls
            if call.split()[0] in ("up", "stop", "rm", "run") and "--dry-run" not in call
        ]

    def images(self) -> dict[str, str]:
        return {name: item["image"] for name, item in self.state["containers"].items()}

    def assert_all_on(self, tag: str) -> None:
        images = self.images()
        assert set(images) == set(SERVICES), self.out
        for name in ("api", "api-b", "celery-worker", "celery-beat"):
            assert images[name] == f"{REPO}:{tag}", (name, self.out)
        assert images["frontend"] == f"{REPO}-frontend:{tag}", self.out
        for name, item in self.state["containers"].items():
            assert (item["status"], item["health"]) == ("running", "healthy"), (name, self.out)
        assert self.state["nginx"]["live"] == "both", self.out
        assert not (self.work / PINNED).exists()


def deploy(
    tmp_path: Path,
    state: dict,
    *,
    manual: bool = False,
    record: str | None = f"tag={OLD_TAG}\napi_image={OLD}\nfrontend_image={OLD_WEB}\n",
    pinned: str | None = None,
    flags: tuple[str, ...] = (),
    tag: str = NEW_TAG,
    env_file: str = ENV_FILE,
) -> Result:
    bash = shutil.which("bash")
    assert bash is not None, "需要 bash（CI 是 ubuntu-latest，本地用 git-bash）"
    work = tmp_path / "work"
    if not work.exists():
        (work / "bin").mkdir(parents=True)
        (work / "deploy" / "lib").mkdir(parents=True)
        (work / PINNED).parent.mkdir(parents=True)

    def put(rel: str, text: str) -> Path:
        target = work / rel
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    for rel in ("deploy.sh", "lib/infra.sh", "lib/edge.sh", "lib/rollout.sh"):
        put(f"deploy/{rel}", (DEPLOY / rel).read_text(encoding="utf-8"))
    put("deploy/lib/migration_compat.sh", COMPAT_STUB)
    put("fake_docker.py", FAKE_DOCKER)
    python = Path(sys.executable).as_posix()
    put(
        "bin/docker",
        f'#!/usr/bin/env bash\nexec "{python}" -I -S "$FAKE_STATE/fake_docker.py" "$@"\n',
    )
    put("bin/python3", f'#!/usr/bin/env bash\nexec "{python}" "$@"\n')
    put("bin/curl", FAKE_CURL)
    put("bin/flock", "#!/usr/bin/env bash\nexit 0\n")
    for tool in ("docker", "python3", "curl", "flock"):
        (work / "bin" / tool).chmod(0o755)
    put("run.sh", RUNNER)
    put(".env", env_file)
    put("state.json", json.dumps(state))
    if record is not None:
        put(".last-good-deploy", record)
    if pinned is not None:
        put(
            PINNED,
            f"set $billing_api http://{pinned}:8000;\nset $billing_target {pinned};\n",
        )
    for flag in flags:
        put(flag, "")

    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("BILLING_", "ACUVEN_", "COMPOSE"))
    }
    env |= {
        # 假 docker 是 Windows 上的 python.exe：不关掉的话 Git Bash 会改写 /healthz 这类参数
        "MSYS_NO_PATHCONV": "1",
        "MSYS2_ARG_CONV_EXCL": "*",
        "BILLING_IMAGE_REPO": REPO,
        "BILLING_ALLOW_OUTAGE": "1" if manual else "",
        "BILLING_HEALTH_TIMEOUT_SECONDS": "0",
        "BILLING_ROLLOUT_HEALTH_SECONDS": "0",
        "BILLING_EDGE_CONFIRM_SECONDS": "1",
        "BILLING_EDGE_DRAIN_SECONDS": "2",
        "BILLING_INFRA_POLL_SECONDS": "0.01",
        "BILLING_EDGE_POLL_SECONDS": "0.01",
        "BILLING_ROLLOUT_POLL_SECONDS": "0.01",
    }
    done = subprocess.run(
        [bash, str(work / "run.sh"), work.as_posix(), tag],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    out = done.stdout
    assert "unexpected:" not in out, out
    after = json.loads((work / "state.json").read_text(encoding="utf-8"))
    return Result(done.returncode, out, after, work)


def stop_all(state: dict) -> None:
    for item in state["containers"].values():
        item["status"] = "exited"


def legacy(state: dict) -> None:
    del state["containers"]["api-b"]
    state["containers"]["api"]["alias"] = False
    state["nginx"]["live"] = None


def legacy_with_unused_b(state: dict) -> None:
    legacy(state)
    state["containers"]["api-b"] = box("api-b", MID)


def cut_off(state: dict) -> None:
    state["containers"]["api-b"]["image"] = MID
    state["nginx"]["live"] = "api-b"


def api_hangs(state: dict) -> None:
    state["containers"]["api"].update(health="unhealthy", ai=False)


def api_b_restarts(state: dict) -> None:
    state["containers"]["api-b"].update(status="restarting", health="-", ai=False)


def both_degraded(state: dict) -> None:
    for name in ("api", "api-b"):
        state["containers"][name].update(health="unhealthy", ai=False)


def new_host(state: dict) -> None:
    state["containers"].clear()
    state["network"]["exists"] = False


def mysql_stopped(state: dict) -> None:
    state["containers"]["mysql"]["status"] = "exited"


def nginx_stopped(state: dict) -> None:
    state["containers"]["billing_nginx"]["status"] = "exited"


def network_half_replaced(state: dict) -> None:
    state["network"]["changed"] = True
    stop_all(state)
    del state["containers"]["billing_nginx"]


START_STATES: dict[str, tuple[Callable[[dict], None] | None, str | None]] = {
    "normal": (None, None),
    "legacy layout": (legacy, None),
    "legacy layout with an unused api-b": (legacy_with_unused_b, None),
    "previous deploy cut off": (cut_off, "api-b"),
    "api hangs": (api_hangs, None),
    "api-b keeps restarting": (api_b_restarts, None),
    "both degraded": (both_degraded, None),
    "whole stack stopped": (stop_all, None),
    "new host": (new_host, None),
    "network half replaced and AI down": (network_half_replaced, None),
    "mysql stopped": (mysql_stopped, None),
    "edge nginx stopped": (nginx_stopped, "api"),
}


@pytest.mark.parametrize("name", START_STATES)
def test_a_merge_deploy_recovers_every_start_state(tmp_path, name: str) -> None:
    """§2.8 第二张表：合并触发的部署从每种起始状态都走到「两个都是新版、都接流量」。

    ⚠️ violations 为空同时钉住三件事：正在接流量的接口从不被重建；正在运行的 MySQL 与边缘
    nginx 从不被 `up`；没有哪条 `up` 不带服务名、--no-deps 或 --no-build。
    """
    change, pinned = START_STATES[name]
    state = healthy_stack()
    if change is not None:
        change(state)
    done = deploy(tmp_path, state, pinned=pinned)
    assert done.code == 0, done.out
    assert done.state["violations"] == []
    done.assert_all_on(NEW_TAG)
    assert f"tag={NEW_TAG}" in (done.work / ".last-good-deploy").read_text(encoding="utf-8")


def test_the_normal_deploy_runs_the_documented_order(tmp_path) -> None:
    """§2.4：每一步的命令与顺序；运行中的 MySQL 与边缘 nginx 一条命令都没有。"""
    done = deploy(tmp_path, healthy_stack())
    recreate = "up -d --no-build --no-deps --force-recreate "
    assert done.calls == [
        "pull --quiet api frontend",
        "docker run --rm --network none -v /srv/conf:/etc/nginx/conf.d:ro -v cache:/cache"
        " --entrypoint nginx nginx:test -t",
        "up -d --dry-run --no-build --no-deps redis",
        "up -d --no-build --no-deps redis",
        "run account",
        "run migrate",
        "reload api",
        recreate + "api-b",
        "reload api-b",
        recreate + "api",
        "reload both",
        "up -d --no-build --no-deps celery-worker celery-beat frontend",
    ]
    assert (done.work / "compat").read_text(encoding="utf-8") == f"{NEW_TAG} {OLD}\n"


def test_the_migration_url_reaches_only_the_migration(tmp_path) -> None:
    """⚠️ 迁移账号的连接串只给迁移那一条命令；口令不出现在命令行与日志里。"""
    done = deploy(tmp_path, healthy_stack())
    runs = {step: (line, names) for step, line, names in done.state["runs"]}
    assert "BILLING_DATABASE_URL" not in runs["account"][1]
    assert "BILLING_DATABASE_URL" in runs["migrate"][1]
    assert "passphrase" not in done.out
    assert not any("passphrase" in line for line, _ in runs.values())


# --- 回滚版本（§2.4 第 1 步）---------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (f"api_image={OLD}\nfrontend_image={OLD_WEB}\n", OLD),
        # 没有记录，或演练模式写的（没有镜像名）：取 api 容器的，停着的也算
        (None, MID),
        ("tag=x\napi_image=\nfrontend_image=\n", MID),
    ],
)
def test_the_rollback_version_is_the_last_good_deploy(tmp_path, record, expected) -> None:
    state = healthy_stack()
    state["containers"]["api"].update(image=MID, status="exited")
    done = deploy(tmp_path, state, record=record)
    assert done.code == 0, done.out
    assert (done.work / "compat").read_text(encoding="utf-8") == f"{NEW_TAG} {expected}\n"


def test_a_missing_rollback_image_is_pulled_before_anything_changes(tmp_path) -> None:
    state = healthy_stack()
    state["images"] = [NEW, NEW_WEB]
    done = deploy(tmp_path, state)
    assert done.code == 0, done.out
    pulls = [call for call in done.calls if call.startswith("docker pull")]
    assert pulls == [f"docker pull --quiet {OLD}", f"docker pull --quiet {OLD_WEB}"]
    assert done.calls.index(pulls[-1]) < done.calls.index(done.moved()[0])


# --- 动手前的检查（§2.4 第 3 步）-------------------------------------------------


def refuse_pull(state: dict) -> None:
    state["fail"]["pull"] = 1


def refuse_rollback_pull(state: dict) -> None:
    state["images"] = []
    state["fail"]["pull rollback"] = 1


def refuse_nginx(state: dict) -> None:
    state["fail"]["nginx -t"] = 1


def change_mysql(state: dict) -> None:
    state["hashes"]["mysql"] = "new"


def change_nginx(state: dict) -> None:
    state["hashes"]["billing_nginx"] = "new"


def change_network(state: dict) -> None:
    state["network"]["changed"] = True


@pytest.mark.parametrize(
    "change",
    [refuse_pull, refuse_rollback_pull, refuse_nginx, change_mysql, change_nginx, change_network],
)
def test_a_refused_merge_deploy_changes_nothing(tmp_path, change) -> None:
    state = healthy_stack()
    change(state)
    before = copy.deepcopy(state["containers"])
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert "nothing has been changed" in done.out.splitlines()[-1], done.out
    assert done.moved() == []
    assert done.state["containers"] == before


def test_an_incompatible_migration_is_refused_before_anything_changes(tmp_path) -> None:
    done = deploy(tmp_path, healthy_stack(), flags=("compat_refuses",))
    assert done.code != 0
    assert "nothing has been changed" in done.out.splitlines()[-1], done.out
    assert done.moved() == []


@pytest.mark.parametrize(
    "env_file",
    [
        "BILLING_MYSQL_PASSWORD=migration-passphrase\n",
        "BILLING_MYSQL_ROOT_PASSWORD=root-passphrase\n",
        ENV_FILE + "BILLING_MYSQL_RUNTIME_USER=billing\n",
    ],
)
def test_a_bad_env_file_is_refused_before_the_stack_is_stopped(tmp_path, env_file) -> None:
    """⚠️ 放行换网络时第 4 步一开头就停整栈，`.env` 缺值不能等到那之后才发现。"""
    state = healthy_stack()
    change_network(state)
    done = deploy(tmp_path, state, manual=True, env_file=env_file)
    assert done.code != 0
    assert "nothing has been changed" in done.out.splitlines()[-1], done.out
    assert done.moved() == []


# --- 手动放行（§2.5）------------------------------------------------------------


@pytest.mark.parametrize("change", [change_mysql, change_nginx, change_network])
def test_a_manual_deploy_makes_the_interrupting_change(tmp_path, change) -> None:
    state = healthy_stack()
    change(state)
    done = deploy(tmp_path, state, manual=True)
    assert done.code == 0, done.out
    done.assert_all_on(NEW_TAG)
    assert done.state["network"] == {"exists": True, "changed": False}
    for service, wanted in state["hashes"].items():
        assert done.state["containers"][service]["hash"] == wanted
    recreated = [v for v in done.state["violations"] if not v.startswith("touched")]
    assert recreated == []


def test_a_foreign_container_blocks_replacing_the_network(tmp_path) -> None:
    """什么都没动时就不回滚：哪怕 AI 本来就断着，也只是拒绝（§5）。"""
    state = healthy_stack()
    network_half_replaced(state)
    state["foreign"] = ["stranger|other|web|False"]
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert "stranger" in done.out
    assert "nothing has been changed" in done.out.splitlines()[-1], done.out
    assert done.moved() == []


# --- 第 4 步失败的走向（§2.4、§7）-----------------------------------------------

# 每一行：失败的地方，与它失败几次（回滚里还要再用到的步骤只失败一次）。
STEP4_FAILURES = {
    "redis": {"up redis": 1},
    "mysql": {"up mysql": 1},
    "account": {"account": 1},
    "migration": {"migrate": 1},
}
REPLACE_FAILURES = {
    "stop": {"stop redis": 1},
    "remove": {"rm redis": 1},
    "redis": {"up redis": 1},
    "preview": {"network stays old": 1},
    "mysql": {"up mysql": 1},
    "account": {"account": 1},
    "migration": {"migrate": 1},
}


@pytest.mark.parametrize("step", [name for name in STEP4_FAILURES if name != "mysql"])
def test_step4_failing_while_ai_is_up_leaves_the_old_version_alone(tmp_path, step) -> None:
    state = healthy_stack()
    state["fail"] = dict(STEP4_FAILURES[step])
    before = {n: b["id"] for n, b in state["containers"].items()}
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert "the application containers are untouched" in done.out.splitlines()[-1], done.out
    assert {n: b["id"] for n, b in done.state["containers"].items()} == before


@pytest.mark.parametrize("step", STEP4_FAILURES)
@pytest.mark.parametrize("rollback", [True, False])
def test_step4_failing_while_ai_is_down(tmp_path, step, rollback) -> None:
    """AI 断着时不能就这样退出：有回滚版本就用它把全部服务拉起来，没有就保留现场。"""
    state = healthy_stack()
    if rollback:
        stop_all(state)
    else:
        new_host(state)
    state["fail"] = dict(STEP4_FAILURES[step])
    done = deploy(tmp_path, state, **({} if rollback else {"record": None}))
    assert done.code != 0
    if rollback:
        assert f"rolled back to {OLD}" in done.out.splitlines()[-1], done.out
        done.assert_all_on(OLD_TAG)
        assert done.calls.count("run migrate") == (1 if step == "migration" else 0)
        assert done.state["violations"] == []
    else:
        assert "there is no rollback version" in done.out.splitlines()[-1], done.out
        assert not {"api", "api-b", *OTHERS} & set(done.state["containers"])


@pytest.mark.parametrize("step", REPLACE_FAILURES)
def test_failing_after_the_stack_was_stopped_rolls_back(tmp_path, step) -> None:
    """从停整栈开始的任何失败都走回滚；没删掉的旧容器先再删一次（留着会丢服务名）。"""
    state = healthy_stack()
    change_network(state)
    # 按顺序停：边缘 nginx 先停下，AI 就断了
    names = ("billing_nginx", *(n for n in SERVICES if n != "billing_nginx"))
    state["containers"] = {name: state["containers"][name] for name in names}
    state["fail"] = dict(REPLACE_FAILURES[step])
    old_ids = {b["id"] for b in state["containers"].values()}
    done = deploy(tmp_path, state, manual=True)
    assert done.code != 0
    assert f"rolled back to {OLD}" in done.out.splitlines()[-1], done.out
    done.assert_all_on(OLD_TAG)
    assert not old_ids & {b["id"] for b in done.state["containers"].values()}
    stops = [call for call in done.calls if call.startswith("stop")]
    assert len(stops) == (2 if step in ("stop", "remove") else 1)


def test_a_network_that_cannot_be_created_is_not_rolled_back(tmp_path) -> None:
    """回滚用的是同一份网络定义，必然再失败一次；日志写明怎么恢复。"""
    state = healthy_stack()
    change_network(state)
    state["fail"] = {"network": -1}
    done = deploy(tmp_path, state, manual=True)
    assert done.code != 0
    assert "rolling back to" not in done.out
    assert "trigger the Deploy workflow manually for the previous version" in done.out
    assert done.calls.count("up -d --no-build --no-deps redis") == 1
    assert "run migrate" not in done.calls


def test_a_rollback_that_also_fails_says_where_it_stopped(tmp_path) -> None:
    """前一个失败不挡后一个：MySQL 起不来，其余服务照样按回滚版本拉起。"""
    state = healthy_stack()
    stop_all(state)
    state["fail"] = {"up mysql": -1}
    done = deploy(tmp_path, state)
    assert done.code != 0
    last = done.out.splitlines()[-1]
    assert "the rollback did not finish (failed: mysql)" in last, done.out
    assert "no migration has run" in done.out
    images = done.images()
    assert images["api"] == images["api-b"] == images["celery-worker"] == OLD
    assert images["frontend"] == OLD_WEB


def test_a_released_mysql_that_does_not_start_leaves_the_apis_alone(tmp_path) -> None:
    """§5：旧定义不在这次检出里，回滚救不回它；接口与边缘 nginx 不动，日志写明恢复办法。"""
    state = healthy_stack()
    change_mysql(state)
    state["fail"] = {"health mysql": -1}
    done = deploy(tmp_path, state, manual=True)
    assert done.code != 0
    assert "which recreates mysql with its old definition" in done.out
    assert "rolling back to" not in done.out
    assert "run migrate" not in done.calls
    for name in ("api", "api-b", "billing_nginx"):
        assert done.state["containers"][name]["id"] == f"{name}-0"


# --- 第 5 步：nginx 配置改了但 reload 不生效（§2.5）-------------------------------


def test_a_merge_deploy_stops_when_the_reload_does_not_take_effect(tmp_path) -> None:
    state = healthy_stack()
    state["nginx"]["stale"] = True
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert "no api has been recreated" in done.out.splitlines()[-1], done.out
    assert "trigger the Deploy workflow manually" in done.out
    assert "rolling back to" not in done.out
    for name in ("api", "api-b", "billing_nginx"):
        assert done.state["containers"][name]["id"] == f"{name}-0"


def test_a_manual_deploy_recreates_nginx_when_the_reload_does_not_take_effect(tmp_path) -> None:
    state = healthy_stack()
    state["nginx"]["stale"] = True
    done = deploy(tmp_path, state, manual=True)
    assert done.code == 0, done.out
    done.assert_all_on(NEW_TAG)
    assert "up -d --no-build --no-deps --force-recreate billing_nginx" in done.calls


def test_both_apis_down_and_a_stale_nginx_asks_for_a_manual_deploy(tmp_path) -> None:
    state = healthy_stack()
    state["nginx"].update(stale=True, live="api")
    for name in ("api", "api-b"):
        state["containers"][name]["status"] = "exited"
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert "that recreates billing_nginx and starts everything" in done.out, done.out
    assert "rolling back to" not in done.out
    again = tmp_path / "again"
    again.mkdir()
    done = deploy(again, state, manual=True)
    assert done.code == 0, done.out
    done.assert_all_on(NEW_TAG)


# --- 第 6～8 步失败：同一套回滚（§5）---------------------------------------------


@pytest.mark.parametrize("service", ["api", "api-b", "celery-worker", "celery-beat", "frontend"])
def test_a_bad_new_version_is_rolled_back_everywhere(tmp_path, service) -> None:
    state = healthy_stack()
    state["bad"] = {service: [NEW, NEW_WEB]}
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert f"rolled back to {OLD}" in done.out.splitlines()[-1], done.out
    done.assert_all_on(OLD_TAG)
    assert done.state["violations"] == []
    assert f"tag={OLD_TAG}" in (done.work / ".last-good-deploy").read_text(encoding="utf-8")


def test_a_failed_smoke_test_is_rolled_back_everywhere(tmp_path) -> None:
    done = deploy(tmp_path, healthy_stack(), flags=("smoke_fails",))
    assert done.code != 0
    assert f"rolled back to {OLD}" in done.out.splitlines()[-1], done.out
    done.assert_all_on(OLD_TAG)
    assert done.state["violations"] == []


def test_both_new_apis_failing_from_down_are_rolled_back_together(tmp_path) -> None:
    """§4 的第一个例外：没有一个是好的，两个一起换回去。"""
    state = healthy_stack()
    stop_all(state)
    state["bad"] = {"api": [NEW], "api-b": [NEW]}
    done = deploy(tmp_path, state)
    assert done.code != 0
    assert f"rolled back to {OLD}" in done.out.splitlines()[-1], done.out
    done.assert_all_on(OLD_TAG)
    together = "up -d --no-build --no-deps --force-recreate api api-b"
    assert done.calls.count(together) == 2


def test_a_failed_first_deploy_is_left_for_inspection(tmp_path) -> None:
    state = healthy_stack()
    new_host(state)
    state["bad"] = {"api": [NEW]}
    done = deploy(tmp_path, state, record=None)
    assert done.code != 0
    assert "leaving the stack up for inspection" in done.out.splitlines()[-1], done.out
    assert done.state["containers"]["api-b"]["image"] == NEW
    assert done.state["nginx"]["live"] == "api-b"


# --- 静态核对：命令清单与服务归属（§2.8 第一张表）----------------------------------


def code_lines(name: str) -> list[str]:
    text = (DEPLOY / name).read_text(encoding="utf-8")
    joined = re.sub(r"\\\n\s*", "", text)
    return [line.strip() for line in joined.splitlines() if not line.lstrip().startswith("#")]


MOVES = re.compile(
    r"""(?:\$COMPOSE|\$compose|docker(?:\ compose)?)\s+
        (?P<command>(?:up|down|stop|start|restart|rm|run|create|kill|pause|unpause|cp
           |container|update|rename|scale|watch)\b[^|;)]*)""",
    re.VERBOSE,
)


def moving_commands() -> set[str]:
    found: set[str] = set()
    for name in (
        "deploy.sh",
        "lib/infra.sh",
        "lib/edge.sh",
        "lib/rollout.sh",
        "lib/migration_compat.sh",
    ):
        for line in code_lines(name):
            if re.match(r'(?:log|die|step4_failed)\b|"', line):
                continue
            for match in MOVES.finditer(line):
                command = re.sub(r"\s*(?:\|\|.*|&&.*|2>.*)$", "", match["command"]).strip()
                found.add(command)
    return found


def test_the_scripts_move_containers_only_with_the_documented_commands() -> None:
    """§2.8：会动容器的命令全部列在那张表里，脚本里不许有别的。

    ⚠️ 加一条新命令时这里会红：先看设计的表里有没有它，再改这份清单。
    """
    account = "run --rm --no-deps -T -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli"
    assert moving_commands() == {
        'run --rm --network none "${mounts[@]}" --entrypoint nginx "$image" -t',
        "up -d --dry-run --no-build --no-deps redis",
        "up -d --no-build --no-deps redis",
        'up -d --no-build --no-deps "$service"',
        "up -d --no-build --no-deps --force-recreate billing_nginx",
        "stop",
        "rm -f",
        f"{account} db-runtime-account",
        "run --rm --no-deps -e BILLING_DATABASE_URL api alembic upgrade head",
        "up -d --no-build --no-deps --force-recreate $services",
        "up -d --no-build --no-deps celery-worker celery-beat frontend",
    }


def test_every_up_names_its_services_and_never_pulls_in_dependencies() -> None:
    ups = [command for command in moving_commands() if command.startswith("up ")]
    assert ups
    for command in ups:
        assert "--no-deps" in command and "--no-build" in command, command
        assert not command.split()[-1].startswith("-"), command


def test_nginx_is_reloaded_only_through_the_one_function() -> None:
    hits = {
        name: sum("nginx -s reload" in line for line in code_lines(name))
        for name in ("deploy.sh", "lib/infra.sh", "lib/edge.sh", "lib/rollout.sh")
    }
    assert hits == {"deploy.sh": 0, "lib/infra.sh": 0, "lib/edge.sh": 1, "lib/rollout.sh": 0}


def test_every_compose_service_belongs_to_exactly_one_step(tmp_path) -> None:
    """全新主机上部署一次：compose 里的每个服务都恰好被一条 `up` 拉起，没有漏的。"""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    state = healthy_stack()
    new_host(state)
    done = deploy(tmp_path, state, record=None)
    assert done.code == 0, done.out
    started = [
        word
        for call in done.moved()
        if call.startswith("up ")
        for word in call.split()[1:]
        if not word.startswith("-")
    ]
    assert sorted(started) == sorted(compose["services"])
