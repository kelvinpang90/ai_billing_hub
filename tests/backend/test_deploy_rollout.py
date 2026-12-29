"""逐个更换两个接口容器与回滚（AIH-TASK-290）。

对应 docs/design/ZERO-DOWNTIME-DEPLOY.md v11：§2.3、§2.4 第 5 步第一条与第 6 步、§4、
§5 接口各行，§7「换好第一个就切过去」「整栈停过后回滚」「流量规则」。

真的执行 `deploy/lib/rollout.sh` 与它依赖的 `deploy/lib/edge.sh` 里的函数，写法同
test_deploy.py 的 run_start_database。假 docker 模拟两个接口容器（状态、健康、镜像 ID、
别名、容器内的直接检查）与 billing_nginx（工作进程、`/nginx-target`、reload、DNS），
记下每一次调用，用例按顺序断言。每次 `up` 时，假 docker 按 nginx 当时的回答判断
被重建的接口是不是正在接流量，记进 violations。等待的间隔与上限经环境变量改短。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "deploy" / "lib" / "rollout.sh"
EDGE = REPO_ROOT / "deploy" / "lib" / "edge.sh"

PROJECT = "billing"
RUNTIME = Path("deploy") / "nginx" / "runtime"
TARGET_FILE = RUNTIME / "api-target.inc"
UP = "compose up -d --no-build --no-deps --force-recreate "

OLD = "ghcr.io/acme/billing:" + "a" * 40
NEW = "ghcr.io/acme/billing:" + "b" * 40
OLD_ID = "sha256:old"
NEW_ID = "sha256:new"
IMAGES = {OLD: OLD_ID, NEW: NEW_ID, OLD_ID: OLD_ID, NEW_ID: NEW_ID}

NETS = {
    "billing_nginx": ("billing_default 10.201.0.10", "proxy_net 172.19.0.5"),
    "api": ("billing_default 10.201.0.3",),
    "api-b": ("billing_default 10.201.0.4",),
}

# 状态目录：
#   containers      每行「编号 服务 状态 健康 镜像ID 别名 healthz ai」
#                   没有这一行就是容器不存在；别名是 yes/no；
#                   healthz、ai 是容器内直接检查的结果 ok/fail
#   images          「镜像名 镜像ID」
#   live            /nginx-target 的回答；没有文件时是旧配置（按两个都接）
#   workers、linger、nextpid、reloads   同 test_deploy_edge.py；reloads 另有 error：
#                   nginx -s reload 以 1 退出，不换工作进程也不改 live
#   outcome_<服务>  按顺序取的重建结果，用完后是 good：
#       good       健康，两项直接检查都通过
#       noai       健康，/healthz/ai 不通过
#       unhealthy  在运行，Docker 健康检查不通过
#       crash      反复重启
#   break_on_<服务> 重建它之后，让文件里写的那个接口的 /healthz/ai 变坏
#   rebuilds        每次 up 的「服务 镜像名」
#   violations      重建了正在接流量（在运行且 nginx 回答它或 both）的接口
#   nginx_log       每次 reload 时磁盘上的文件指向谁与 reload 方式
#   alias_extra     billing_api 多解析出一个地址
FAKE_DOCKER = r"""#!/usr/bin/env bash
S="$FAKE_STATE"
C="$S/containers"
F="$S/deploy/nginx/runtime/api-target.inc"

record() { printf '%s\n' "$*" >> "$S/calls"; }
unexpected() { echo "unexpected: $*" >&2; exit 2; }

disk_target() {
    if [ ! -e "$F" ]; then echo both; return; fi
    t="$(sed -n 's/^set \$billing_target \(.*\);$/\1/p' "$F")"
    echo "${t:-garbled}"
}

live_target() {
    t="$(cat "$S/live" 2>/dev/null)"
    case "$t" in
        api|api-b|both) echo "$t" ;;
        *) echo both ;;
    esac
}

next_of() {
    f="$S/$1"
    if [ -s "$f" ]; then
        head -n 1 "$f"
        tail -n +2 "$f" > "$f.new"
        mv "$f.new" "$f"
    else
        echo "$2"
    fi
}

field_of() {
    awk -v s="$1" -v i="$2" '$2 == s { print $i; exit }' "$C"
}

set_line() {
    awk -v s="$1" -v line="$2" \
        '$2 == s { found = 1; print line; next } { print } END { if (!found) print line }' \
        "$C" > "$C.new"
    mv "$C.new" "$C"
}

set_field() {
    awk -v s="$1" -v i="$2" -v v="$3" '$2 == s { $i = v } { print }' "$C" > "$C.new"
    mv "$C.new" "$C"
}

image_id() {
    awk -v n="$1" '$1 == n { print $2; exit }' "$S/images"
}

new_workers() {
    linger="$(cat "$S/linger")"
    n="$(cat "$S/nextpid")"
    awk -v l="$linger" '$2 == "active" { $2 = "shutting"; $3 = l } { print }' \
        "$S/workers" > "$S/workers.new"
    printf '%s active 0\n%s active 0\n' "$n" "$((n + 1))" >> "$S/workers.new"
    mv "$S/workers.new" "$S/workers"
    echo $((n + 2)) > "$S/nextpid"
}

list_workers() {
    echo "PID   COMMAND"
    echo "    1 nginx: master process nginx -g daemon off;"
    awk '{
        printf "%5s nginx: worker process%s\n", $1, ($2 == "shutting" ? " is shutting down" : "")
    }' "$S/workers"
    awk '$2 == "shutting" && $3 > 0 { $3 = $3 - 1 } !($2 == "shutting" && $3 == 0) { print }' \
        "$S/workers" > "$S/workers.new"
    mv "$S/workers.new" "$S/workers"
}

ip_of() {
    awk '$1 == "billing_default" { print $2; exit }' "$S/nets/$1"
}

resolves() {
    [ "$(field_of "$1" 3)" = "running" ] && [ "$(field_of "$1" 6)" = "yes" ]
}

if [ "$1" = "compose" ]; then
    shift
    verb="$1"
    shift
    case "$verb" in
        config)
            record "compose config $*"
            [ "$*" = "--no-interpolate" ] || unexpected "compose config $*"
            printf 'name: %s\nservices:\n  api:\n    image: x\n' "$FAKE_PROJECT"
            exit 0 ;;
        exec)
            [ "$1" = "-T" ] || unexpected "compose exec $*"
            service="$2"
            shift 2
            if [ "$service" != "billing_nginx" ]; then
                case "$service" in api|api-b) ;; *) unexpected "compose exec $service" ;; esac
                [ "$1 $2" = "python -c" ] || unexpected "compose exec $service $1 $2"
                record "check $service $4 $5"
                printf '%s\n' "$3" > "$S/probe_code"
                if [ "$(field_of "$service" 3)" != "running" ]; then
                    echo "service \"$service\" is not running" >&2
                    exit 1
                fi
                case "$4" in
                    /healthz) col=7 ;;
                    /healthz/ai) col=8 ;;
                    *) unexpected "check path $4" ;;
                esac
                [ "$(field_of "$service" "$col")" = "ok" ] && exit 0
                exit 1
            fi
            record "compose exec -T billing_nginx $*"
            if [ "$(field_of billing_nginx 3)" != "running" ]; then
                echo 'service "billing_nginx" is not running' >&2
                exit 1
            fi
            case "$*" in
                "wget -q -T 2 -O - http://127.0.0.1/nginx-target")
                    if [ -f "$S/live" ]; then cat "$S/live"; else echo '<!doctype html>'; fi
                    exit 0 ;;
                "ps -o pid,args")
                    list_workers
                    exit 0 ;;
                "nginx -t")
                    exit 0 ;;
                "nginx -s reload")
                    mode="$(next_of reloads normal)"
                    echo "reload $(disk_target) $mode" >> "$S/nginx_log"
                    case "$mode" in
                        normal) new_workers; disk_target > "$S/live" ;;
                        rejected) ;;
                        half) disk_target > "$S/live" ;;
                        error) echo 'nginx: [error] reload failed' >&2; exit 1 ;;
                        *) unexpected "reload mode $mode" ;;
                    esac
                    exit 0 ;;
                "nslookup -type=a billing_api 127.0.0.11")
                    printf 'Server:\t\t127.0.0.11\nAddress:\t127.0.0.11:53\n\n'
                    printf 'Non-authoritative answer:\n'
                    for s in api api-b; do
                        if resolves "$s"; then
                            printf 'Name:\tbilling_api\nAddress: %s\n\n' "$(ip_of "$s")"
                        fi
                    done
                    if [ -e "$S/alias_extra" ]; then
                        printf 'Name:\tbilling_api\nAddress: 10.201.0.9\n\n'
                    fi
                    exit 0 ;;
            esac
            unexpected "compose exec $*" ;;
        up)
            record "compose up $*"
            flags="$1 $2 $3 $4"
            [ "$flags" = "-d --no-build --no-deps --force-recreate" ] || unexpected "up $*"
            shift 4
            [ $# -gt 0 ] || unexpected "compose up without a service"
            image="${BILLING_IMAGE:-acuven-billing-hub:local}"
            live="$(live_target)"
            for service in "$@"; do
                case "$service" in api|api-b) ;; *) unexpected "compose up $service" ;; esac
                status="$(field_of "$service" 3)"
                if [ "$status" = "running" ] || [ "$status" = "paused" ]; then
                    if [ "$live" = "both" ] || [ "$live" = "$service" ]; then
                        echo "$service live=$live" >> "$S/violations"
                    fi
                fi
                echo "$service $image" >> "$S/rebuilds"
            done
            for service in "$@"; do
                n=$(( $(cat "$S/seq") + 1 ))
                echo "$n" > "$S/seq"
                id="$(image_id "$image")"
                [ -n "$id" ] || id="sha256:missing"
                case "$(next_of "outcome_$service" good)" in
                    good) rest="running healthy $id yes ok ok" ;;
                    noai) rest="running healthy $id yes ok fail" ;;
                    unhealthy) rest="running unhealthy $id yes fail fail" ;;
                    crash) rest="restarting - $id yes fail fail" ;;
                    *) unexpected "outcome" ;;
                esac
                set_line "$service" "$service-r$n $service $rest"
                if [ -s "$S/break_on_$service" ]; then
                    set_field "$(cat "$S/break_on_$service")" 8 fail
                fi
            done
            exit 0 ;;
    esac
    unexpected "compose $verb $*"
fi

case "$1" in
    ps)
        record "$*"
        shift
        project="" service="" oneoff=""
        while [ $# -gt 0 ]; do
            case "$1" in
                -a|--no-trunc) shift ;;
                --format) [ "$2" = "{{.ID}}" ] || unexpected "ps format $2"; shift 2 ;;
                --filter)
                    case "$2" in
                        label=com.docker.compose.project=*) project="${2#*project=}" ;;
                        label=com.docker.compose.service=*) service="${2#*service=}" ;;
                        label=com.docker.compose.oneoff=False) oneoff=False ;;
                        *) unexpected "ps filter $2" ;;
                    esac
                    shift 2 ;;
                *) unexpected "ps $1" ;;
            esac
        done
        if [ "$project" != "$FAKE_PROJECT" ] || [ -z "$service" ] || [ "$oneoff" != "False" ]; then
            unexpected "ps without the label filters"
        fi
        awk -v s="$service" '$2 == s { print $1 }' "$C"
        exit 0 ;;
    inspect)
        record "$*"
        id="${!#}"
        line="$(awk -v n="$id" '$1 == n' "$C")"
        [ -n "$line" ] || { echo "Error: No such object: $id" >&2; exit 1; }
        read -r _ service status health image alias _ <<< "$line"
        case "$*" in
            *".Aliases"*)
                [ "$alias" = "yes" ] && printf 'billing_api '
                printf '%s ' "$service"
                exit 0 ;;
            *".NetworkSettings.Networks"*)
                cat "$S/nets/$service"
                exit 0 ;;
            *"{{.Image}}"*)
                printf '%s %s %s\n' "$status" "$health" "$image"
                exit 0 ;;
            *"{{.State.Status}}"*)
                printf '%s %s\n' "$status" "$health"
                exit 0 ;;
        esac
        unexpected "inspect $*" ;;
    image)
        record "$*"
        [ "$2 $3 $4" = "inspect --format {{.Id}}" ] || unexpected "image $*"
        id="$(image_id "$5")"
        [ -n "$id" ] || { echo "Error: No such image: $5" >&2; exit 1; }
        echo "$id"
        exit 0 ;;
esac
unexpected "docker $*"
"""

# ⚠️ 先 `cd` 再用 `$PWD` 拼 PATH（同 test_deploy.py）：Windows 上 tmp_path 是 `C:/...`，
# 盘符后的冒号会把 PATH 切开。runner 和 deploy.sh 一样开着 `set -euo pipefail`。
RUNNER = r"""#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
log() { printf 'LOG %s\n' "$*"; }
COMPOSE="docker compose"
source "$PWD/edge.sh"
source "$PWD/rollout.sh"
source "$PWD/steps.sh"
echo "FINISHED"
"""

SOURCE_ONLY_RUNNER = r"""#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
source "$PWD/edge.sh"
compgen -v | sort > vars_before
set -o > options_before
shopt > shopt_before
compgen -A function | sort > functions_before
source "$PWD/rollout.sh" > sourced_output
compgen -v | sort > vars_after
set -o > options_after
shopt > shopt_after
compgen -A function | sort > functions_after
"""

PUBLIC_FUNCTIONS = (
    "rollout_check",
    "rollout_state",
    "rollout_choose",
    "rollout_recreate",
    "rollout_apis",
)

# §2.4 第 5 步（选谁接流量、固定指向）与第 6 步，照接入后的 deploy.sh 会做的那样调用。
STEP5 = [
    'serving="$(rollout_choose)"',
    'echo "SERVING=$serving"',
    'if [ "$serving" = none ]; then from_down=1; target=both; serving=""; '
    'else from_down=0; target="$serving"; fi',
    'rc=0; edge_update_config "$target" || rc=$?; echo "STEP5=$rc"',
]
DEPLOY = [
    f"export BILLING_IMAGE={NEW}",
    *STEP5,
    'echo "=== deploy"',
    'rc=0; rollout_apis deploy "$from_down" "$serving" || rc=$?; echo "RC=$rc"',
]
ROLLBACK = [
    'echo "=== rollback"',
    f"export BILLING_IMAGE={OLD}",
    'rc=0; rollout_apis rollback "$from_down" || rc=$?; echo "RC=$rc"',
]


def pinned(target: str) -> str:
    return f"set $billing_api http://{target}:8000;\nset $billing_target {target};\n"


@dataclass
class Api:
    status: str = "running"  # running paused restarting exited created
    health: str | None = None  # None：在运行就是 healthy，否则 -
    image: str = OLD_ID
    alias: bool = True
    healthz: bool = True
    ai: bool = True


def usable(image: str = OLD_ID, alias: bool = True) -> Api:
    return Api(image=image, alias=alias)


NO_AI = Api(ai=False)
UNHEALTHY = Api(health="unhealthy", healthz=False, ai=False)
PAUSED = Api(status="paused")
RESTARTING = Api(status="restarting", health="-")
EXITED = Api(status="exited", health="-")


@dataclass
class Stack:
    api: Api | None = field(default_factory=usable)
    api_b: Api | None = field(default_factory=usable)
    live: str | None = "both"
    disk: str | None = None
    outcomes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    breaks: dict[str, str] = field(default_factory=dict)
    reloads: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()


@dataclass
class Outcome:
    stdout: str
    calls: list[str]
    state: Path

    @property
    def rcs(self) -> list[int]:
        return [int(rc) for rc in re.findall(r"^RC=(\d+)", self.stdout, re.M)]

    @property
    def rc(self) -> int:
        return self.rcs[-1]

    def read(self, name: str) -> list[str]:
        path = self.state / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def ups(self) -> list[str]:
        return [c[len(UP) :] for c in self.calls if c.startswith(UP)]

    def rebuilds(self) -> list[str]:
        return self.read("rebuilds")

    def violations(self) -> list[str]:
        return self.read("violations")

    def targets(self) -> list[str]:
        """每次生效的 reload 之后 nginx 指向谁。"""
        return [line.split()[1] for line in self.read("nginx_log") if line.endswith(" normal")]

    def live(self) -> str | None:
        path = self.state / "live"
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def disk(self) -> str | None:
        path = self.state / TARGET_FILE
        return path.read_text(encoding="utf-8") if path.exists() else None

    def container(self, service: str) -> list[str]:
        for line in self.read("containers"):
            parts = line.split()
            if parts[1] == service:
                return parts
        raise AssertionError(f"no {service} container")

    def image(self, service: str) -> str:
        return self.container(service)[4]

    def phase(self, name: str) -> str:
        """`=== name` 之后到下一个 `===` 之前的输出。"""
        text = self.stdout.split(f"=== {name}\n", 1)[1]
        return text.split("\n=== ", 1)[0]


def write(path: Path, text: str) -> Path:
    # ⚠️ 一律 LF：Windows 上默认写成 CRLF，bash 读到的每一行都拖着 `\r`。
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def bash() -> str:
    found = shutil.which("bash")
    assert found is not None, "需要 bash（CI 是 ubuntu-latest，本地用 git-bash）"
    return found


def lines(items) -> str:
    return "".join(f"{item}\n" for item in items)


def container_line(cid: str, service: str, api: Api) -> str:
    health = api.health or ("healthy" if api.status == "running" else "-")
    return " ".join(
        [
            cid,
            service,
            api.status,
            health,
            api.image,
            "yes" if api.alias else "no",
            "ok" if api.healthz else "fail",
            "ok" if api.ai else "fail",
        ]
    )


def setup(tmp_path: Path, stack: Stack) -> Path:
    state = tmp_path / "state"
    (state / "bin").mkdir(parents=True)
    write(state / "edge.sh", EDGE.read_text(encoding="utf-8"))
    write(state / "rollout.sh", LIB.read_text(encoding="utf-8"))
    write(state / "bin" / "docker", FAKE_DOCKER).chmod(0o755)
    write(state / "calls", "")
    write(state / "nginx_log", "")
    write(state / "seq", "0\n")
    containers = ["nginx-1 billing_nginx running healthy sha256:nginx no ok ok"]
    for service, api, cid in (("api", stack.api, "api-1"), ("api-b", stack.api_b, "api-b-1")):
        if api is not None:
            containers.append(container_line(cid, service, api))
    write(state / "containers", lines(containers))
    write(state / "images", lines(f"{name} {iid}" for name, iid in IMAGES.items()))
    if stack.live is not None:
        write(state / "live", stack.live + "\n")
    if stack.disk is not None:
        write(state / TARGET_FILE, stack.disk)
    write(state / "workers", "7 active 0\n8 active 0\n")
    write(state / "linger", "1\n")
    write(state / "nextpid", "20\n")
    write(state / "reloads", lines(stack.reloads))
    for service, nets in NETS.items():
        write(state / "nets" / service, lines(nets))
    for service, outcomes in stack.outcomes.items():
        write(state / f"outcome_{service}", lines(outcomes))
    for service, victim in stack.breaks.items():
        write(state / f"break_on_{service}", victim + "\n")
    for flag in stack.flags:
        write(state / flag, "")
    return state


def run_env(extra: dict[str, str] | None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BILLING_", "EDGE_", "ROLLOUT_"))
        and k not in ("COMPOSE", "HEALTH_TIMEOUT_SECONDS")
    }
    env.update(
        FAKE_PROJECT=PROJECT,
        BILLING_EDGE_CONFIRM_SECONDS="1",
        BILLING_EDGE_DRAIN_SECONDS="1",
        BILLING_EDGE_POLL_SECONDS="0.05",
        BILLING_ROLLOUT_HEALTH_SECONDS="1",
        BILLING_ROLLOUT_POLL_SECONDS="0.05",
    )
    env.update(extra or {})
    return env


BOTH_REBUILT_WHILE_RUNNING = ("api live=both", "api-b live=both")


def run(
    tmp_path: Path,
    stack: Stack,
    *commands: str,
    env: dict[str, str] | None = None,
    violations: tuple[str, ...] = (),
) -> Outcome:
    """执行脚本并断言重建正在接流量的接口的只有 violations 这些。

    除 §4 的第一个例外（两个都不可用时一起强制重建）外，一律为空。
    """
    state = setup(tmp_path, stack)
    write(state / "steps.sh", lines(commands))
    runner = write(state / "run.sh", RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)],
        env=run_env(env),
        capture_output=True,
        text=True,
    )
    output = done.stdout + done.stderr
    assert done.returncode == 0 and "FINISHED" in done.stdout, output
    assert "unexpected" not in done.stderr, done.stderr
    calls = (state / "calls").read_text(encoding="utf-8").splitlines()
    out = Outcome(output, calls, state)
    assert out.violations() == list(violations), output
    return out


def assert_both_serve(out: Outcome, image: str) -> None:
    assert out.live() == "both", out.stdout
    assert out.disk() is None
    for service in ("api", "api-b"):
        cid, _, status, health, iid, alias, _, _ = out.container(service)
        assert (status, health, iid, alias) == ("running", "healthy", image, "yes"), cid


# --------------------------------------------------------------------------
# 被 source 时没有副作用；不调用 exit；重建接口只有一处，没有不带服务名的 up
# --------------------------------------------------------------------------


def test_sourcing_the_library_only_defines_functions(tmp_path: Path) -> None:
    state = setup(tmp_path, Stack())
    runner = write(state / "run.sh", SOURCE_ONLY_RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)], env=run_env(None), capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""

    def read(name: str) -> str:
        return (state / name).read_text(encoding="utf-8")

    assert read("sourced_output") == ""
    assert read("vars_before") == read("vars_after")
    assert read("options_before") == read("options_after")
    assert read("shopt_before") == read("shopt_after")
    added = set(read("functions_after").split()) - set(read("functions_before").split())
    assert set(PUBLIC_FUNCTIONS) <= added
    assert all(name.startswith(("rollout_", "_rollout_")) for name in added), added
    assert read("calls") == ""


def code_lines() -> list[str]:
    return [
        line
        for line in LIB.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_library_never_exits() -> None:
    code = "\n".join(code_lines())
    # 容器内 python 的 sys.exit 不是 shell 的 exit。
    assert not re.search(r"(?<!sys\.)\bexit\b", code)


def test_the_only_up_names_its_services_and_lives_in_rollout_recreate() -> None:
    text = LIB.read_text(encoding="utf-8")
    code = code_lines()
    ups = [line for line in code if re.search(r"\$compose up\b", line)]
    assert len(ups) == 1, ups
    assert ups[0].strip() == (
        "if ! $compose up -d --no-build --no-deps --force-recreate $services; then"
    )
    body = text[text.index("rollout_recreate() {") :]
    body = body[: body.index("\n}\n")]
    assert "$compose up" in body
    # services 只能是 api、api-b 或两者，不会为空。
    assert 'api|api-b) services="$which" ;;' in body
    assert 'both) services="api api-b" ;;' in body
    joined = "\n".join(code)
    assert "nginx -s reload" not in joined
    assert not re.search(r"\$compose (stop|start|restart|kill|rm|down|run|create|pull)\b", joined)
    assert not re.search(r"\bdocker (stop|start|restart|kill|rm|run|network)\b", joined)


def test_switching_traffic_goes_through_edge_sh() -> None:
    code = "\n".join(code_lines())
    for name in ("edge_set_target", "edge_wait_old_workers", "edge_unpin", "edge_check_alias"):
        assert name in code, name
    assert "api-target.inc" not in code
    assert "nginx-target" not in code


def test_the_header_documents_every_function_and_variable() -> None:
    text = LIB.read_text(encoding="utf-8")
    header = text[: text.index("_rollout_compose() {")]
    names = re.findall(r"^(rollout_\w+)\(\) \{", text, re.M)
    assert sorted(names) == sorted(PUBLIC_FUNCTIONS)
    for name in names:
        assert name in header, name
    for variable in (
        "COMPOSE",
        "BILLING_IMAGE",
        "BILLING_ROLLOUT_HEALTH_SECONDS",
        "BILLING_ROLLOUT_CHECK_SECONDS",
        "BILLING_ROLLOUT_POLL_SECONDS",
        "ROLLOUT_PASSED",
    ):
        assert variable in header, variable
    for code in ("返回 0", "返回 1", "返回 2", "返回 3"):
        assert code in header, code
    assert re.search(r"BILLING_ROLLOUT_HEALTH_SECONDS .*默认 60", header)
    assert re.search(r"BILLING_ROLLOUT_CHECK_SECONDS .*默认 10", header)


def test_the_defaults_are_the_design_limits() -> None:
    code = "\n".join(code_lines())
    assert '"${BILLING_ROLLOUT_HEALTH_SECONDS:-}" 60' in code
    assert '"${BILLING_ROLLOUT_CHECK_SECONDS:-}" 10' in code


def test_the_direct_check_uses_the_smoke_criterion(tmp_path: Path) -> None:
    """在容器内请求两个路径，每个请求最多 10 秒；AI 就绪按 deploy.sh 冒烟的正文判据。"""
    out = run(
        tmp_path,
        Stack(),
        'rc=0; rollout_check api || rc=$?; echo "RC=$rc"',
        env={"BILLING_ROLLOUT_CHECK_SECONDS": ""},
    )
    assert out.rc == 0, out.stdout
    assert [c for c in out.calls if c.startswith("check ")] == [
        "check api /healthz 10",
        "check api /healthz/ai 10",
    ]
    code = (out.state / "probe_code").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8000" in code
    assert '\\"data\\":{\\"status\\":\\"ok\\"}' in code
    assert "timeout=limit" in code
    assert "signal.alarm(limit)" in code
    smoke = (REPO_ROOT / "deploy" / "deploy.sh").read_text(encoding="utf-8")
    assert '"data":{"status":"ok"}' in smoke


@pytest.mark.parametrize(
    ("api", "state"),
    [
        (usable(), "usable"),
        (NO_AI, "degraded"),
        (Api(healthz=False), "degraded"),
        (UNHEALTHY, "degraded"),
        (Api(health="starting"), "degraded"),
        (PAUSED, "degraded"),
        (RESTARTING, "down"),
        (EXITED, "down"),
        (Api(status="created", health="-"), "down"),
        (None, "down"),
    ],
    ids=[
        "usable",
        "ai-503",
        "healthz-fails",
        "unhealthy",
        "starting",
        "paused",
        "restarting",
        "exited",
        "created",
        "missing",
    ],
)
def test_the_three_states(tmp_path: Path, api: Api | None, state: str) -> None:
    out = run(tmp_path, Stack(api=api), 'echo "STATE=$(rollout_state api)"')
    assert f"STATE={state}\n" in out.stdout


@pytest.mark.parametrize(
    ("stack", "serving"),
    [
        (Stack(live="both"), "api"),
        (Stack(live=None), "api"),
        (Stack(live="api-b", disk=pinned("api-b")), "api-b"),
        (Stack(api=NO_AI, api_b=PAUSED, live="api-b", disk=pinned("api-b")), "api-b"),
        (Stack(api=NO_AI, api_b=PAUSED, live="both"), "api"),
        (Stack(api=PAUSED), "api-b"),
        (Stack(api_b=RESTARTING, live="api-b"), "api"),
        (Stack(api=EXITED, api_b=NO_AI), "api-b"),
        (Stack(api=None, api_b=RESTARTING), "none"),
    ],
    ids=[
        "tie-both",
        "tie-old-config",
        "tie-pinned",
        "both-degraded-pinned",
        "both-degraded-both",
        "better-wins",
        "better-wins-over-pin",
        "degraded-beats-down",
        "neither-running",
    ],
)
def test_choosing_who_serves(tmp_path: Path, stack: Stack, serving: str) -> None:
    out = run(tmp_path, stack, 'echo "SERVING=$(rollout_choose)"')
    assert f"SERVING={serving}\n" in out.stdout
    assert out.ups() == []


# --------------------------------------------------------------------------
# §4：只有一个函数能重建接口，进去先核对流量规则
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stack", "command", "rc"),
    [
        (Stack(live="both"), "rollout_recreate api", 3),
        (Stack(live="api", disk=pinned("api")), "rollout_recreate api", 3),
        (Stack(live=None), "rollout_recreate api-b", 2),
        (Stack(api=PAUSED, live="api"), "rollout_recreate api", 3),
        (Stack(live="api-b", disk=pinned("api-b")), "rollout_recreate api", 0),
        (Stack(api=EXITED, live="both"), "rollout_recreate api", 0),
        (Stack(api_b=None, live="both"), "rollout_recreate api-b", 0),
        (Stack(api=RESTARTING, live="both"), "rollout_recreate api", 0),
        (Stack(api=EXITED, live="both"), "rollout_recreate both", 3),
        (Stack(api=EXITED, api_b=RESTARTING), "rollout_recreate both", 0),
        (Stack(api=NO_AI, api_b=UNHEALTHY), "rollout_recreate both", 3),
        (Stack(api=NO_AI, api_b=UNHEALTHY), "rollout_recreate both outage", 0),
        (Stack(api=NO_AI, api_b=usable()), "rollout_recreate both outage", 3),
        (Stack(api=EXITED, live="both"), "rollout_recreate api outage", 3),
        (Stack(), "rollout_recreate billing_nginx", 3),
        (Stack(), "rollout_recreate", 3),
    ],
    ids=[
        "serving-both",
        "serving-alone",
        "old-config-is-unknown",
        "paused-still-serves",
        "pinned-to-the-other",
        "stopped",
        "missing",
        "restarting",
        "both-while-one-runs",
        "both-while-neither-runs",
        "both-degraded-without-the-exception",
        "both-degraded-exception",
        "exception-needs-neither-usable",
        "exception-only-for-both",
        "not-an-api",
        "no-argument",
    ],
)
def test_the_recreate_guard(tmp_path: Path, stack: Stack, command: str, rc: int) -> None:
    # §4 第一个例外：两个都不可用，虽然在跑也一起重建。
    exception = command.endswith("both outage") and rc == 0
    out = run(
        tmp_path,
        stack,
        f'rc=0; {command} || rc=$?; echo "RC=$rc P=$ROLLOUT_PASSED"',
        violations=BOTH_REBUILT_WHILE_RUNNING if exception else (),
    )
    assert out.rc == rc, out.stdout
    if rc in (2, 3):
        assert out.ups() == []
        assert "P=\n" in out.stdout
    else:
        assert len(out.ups()) == 1
        assert "P=api" in out.stdout
    if rc == 2:
        assert "the traffic target of nginx is unknown" in out.stdout


def test_an_unknown_target_in_the_recreate_guard_stops_the_deploy(tmp_path: Path) -> None:
    """重建 api-b 前读 nginx 的指向时读不到：指向不明，rollout_apis 返回 2，没有 up。"""
    out = run(tmp_path, Stack(), *DEPLOY[:-1], "rm -f live", DEPLOY[-1])
    assert "STEP5=0\n" in out.stdout
    assert out.rc == 2, out.stdout
    assert out.ups() == []
    assert "not recreating api-b: it is running and the traffic target of nginx is unknown" in (
        out.stdout
    )


def test_an_unknown_target_before_recreating_the_second_stops_the_deploy(tmp_path: Path) -> None:
    """api-b 换好、切过去之后，重建 api 前 nginx 停了、读不到指向：返回 2，api 不重建。"""
    stop_nginx = (
        'awk \'$2 == "billing_nginx" { $3 = "exited" } { print }\' containers > c.new'
        " && mv c.new containers"
    )
    edge_set_target = 'eval "orig_$(declare -f edge_set_target)"'
    hook = (
        'edge_set_target() { local rc=0; orig_edge_set_target "$@" || rc=$?; '
        f'[ "$1" = api-b ] && {{ {stop_nginx}; }}; return "$rc"; }}'
    )
    out = run(tmp_path, Stack(), *DEPLOY[:-1], edge_set_target, hook, DEPLOY[-1])
    assert out.rc == 2, out.stdout
    assert out.ups() == ["api-b"]
    assert "not recreating api: it is running and the traffic target of nginx is unknown" in (
        out.stdout
    )


@pytest.mark.parametrize(("wait_rc", "rc"), [(2, 2), (1, 3)])
def test_a_failed_wait_for_the_old_workers_recreates_nothing(
    tmp_path: Path, wait_rc: int, rc: int
) -> None:
    """§2.3 第 2 步没等完（edge_wait_old_workers 非零）就不执行 up。"""
    out = run(
        tmp_path,
        Stack(live="api", disk=pinned("api")),
        f"edge_wait_old_workers() {{ return {wait_rc}; }}",
        'rc=0; rollout_recreate api-b || rc=$?; echo "RC=$rc P=$ROLLOUT_PASSED"',
    )
    assert out.rc == rc, out.stdout
    assert out.ups() == []
    assert "waiting for the old nginx workers failed" in out.stdout


def test_recreating_waits_for_the_old_workers_then_health_then_checks(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Stack(),
        f"export BILLING_IMAGE={NEW}",
        "edge_set_target api",
        'rc=0; rollout_recreate api-b || rc=$?; echo "RC=$rc P=$ROLLOUT_PASSED"',
    )
    assert out.rc == 0, out.stdout
    assert "P=api-b\n" in out.stdout
    reload = out.calls.index("compose exec -T billing_nginx nginx -s reload")
    up = out.calls.index(UP + "api-b")
    # 等旧工作进程（edge_wait_old_workers 读 ps）在 up 之前，直接检查在 up 之后。
    assert "all nginx workers from before the reload have exited" in out.stdout
    assert out.stdout.index("have exited") < out.stdout.index("recreating api-b with")
    assert reload < up
    assert [c for c in out.calls[up:] if c.startswith("check ")] == [
        "check api-b /healthz 10",
        "check api-b /healthz/ai 10",
    ]
    assert out.rebuilds() == [f"api-b {NEW}"]
    assert out.image("api-b") == NEW_ID


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ("crash", "did not become healthy within 1s"),
        ("unhealthy", "did not become healthy within 1s"),
        ("noai", "api-b did not pass the direct check"),
    ],
)
def test_a_recreated_api_that_fails_is_reported(tmp_path: Path, outcome: str, message: str) -> None:
    out = run(
        tmp_path,
        Stack(live="api", disk=pinned("api"), outcomes={"api-b": (outcome,)}),
        'rc=0; rollout_recreate api-b || rc=$?; echo "RC=$rc P=$ROLLOUT_PASSED"',
    )
    assert out.rc == 1, out.stdout
    assert "P=\n" in out.stdout
    assert message in out.stdout


def test_the_health_limit_comes_from_the_environment(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Stack(api=EXITED, outcomes={"api": ("crash",)}),
        'rc=0; rollout_recreate api || rc=$?; echo "RC=$rc"',
        env={"BILLING_ROLLOUT_HEALTH_SECONDS": "2"},
    )
    assert out.rc == 1
    assert "did not become healthy within 2s" in out.stdout


# --------------------------------------------------------------------------
# §2.8 第二张表里与接口有关的起始状态；§7「换好第一个就切过去」「流量规则」
# --------------------------------------------------------------------------


OLD_UNUSED_API_B = Api(status="exited", health="-", alias=False)

STARTS = {
    # 正常：两个接口、同一版、都可用 → 固定 api，先换 api-b
    "normal": (Stack(), "api"),
    # 旧布局（首次上线）：只有 api，没有别名，nginx 是旧配置
    "old-layout": (Stack(api=usable(alias=False), api_b=None, live=None), "api"),
    # 旧布局加一个没人用的 api-b（手动回滚到本设计之前）
    "old-layout-unused-api-b": (
        Stack(api=usable(alias=False), api_b=OLD_UNUSED_API_B, live=None),
        "api",
    ),
    # 上次被切断：只有一个在接，两个版本可能不同；相同时选 nginx 现在指向的那个
    "interrupted": (
        Stack(api=usable(OLD_ID), api_b=usable(NEW_ID), live="api-b", disk=pinned("api-b")),
        "api-b",
    ),
    # 一个卡死、停着或反复重启 → 固定可用的那个，先换坏的
    "api-paused": (Stack(api=PAUSED), "api-b"),
    "api-ai-503": (Stack(api=NO_AI), "api-b"),
    "api-unhealthy": (Stack(api=UNHEALTHY), "api-b"),
    "api-exited": (Stack(api=EXITED), "api-b"),
    "api-restarting": (Stack(api=RESTARTING), "api-b"),
    "api-b-paused": (Stack(api_b=PAUSED, live="api-b", disk=pinned("api-b")), "api"),
    "api-b-restarting": (Stack(api_b=RESTARTING), "api"),
    # 两个都勉强 → 固定现在在接的那个，先换另一个
    "both-degraded": (
        Stack(api=PAUSED, api_b=NO_AI, live="api-b", disk=pinned("api-b")),
        "api-b",
    ),
    "both-degraded-both-serve": (Stack(api=NO_AI, api_b=UNHEALTHY), "api"),
}


@pytest.mark.parametrize("start", list(STARTS))
def test_every_starting_state_ends_with_both_new_apis_serving(tmp_path: Path, start: str) -> None:
    stack, serving = STARTS[start]
    other = "api-b" if serving == "api" else "api"
    out = run(tmp_path, stack, *DEPLOY)
    assert f"SERVING={serving}\n" in out.stdout
    assert "STEP5=0\n" in out.stdout
    assert out.rc == 0, out.stdout
    # 每个接口恰好重建一次，先换没在接的那个。
    assert out.ups() == [other, serving]
    # 指向依次是选定的、刚换好的、两个都接。
    assert out.targets() == [serving, other, "both"]
    assert out.violations() == []
    assert_both_serve(out, NEW_ID)
    if "degraded" in start:
        assert "WARNING: rollout: neither api is usable" in out.stdout


def test_the_first_new_api_takes_traffic_as_soon_as_it_passes(tmp_path: Path) -> None:
    """§7「换好第一个就切过去」。

    指向依次是 api、api-b、两个都接；每个接口恰好重建一次。切给 api-b 之前
    重新检查它一次；api 在 api-b 接流量之后才重建。
    """
    out = run(tmp_path, Stack(), *DEPLOY)
    assert out.rc == 0, out.stdout
    assert out.targets() == ["api", "api-b", "both"]
    assert out.ups() == ["api-b", "api"]
    deploy = out.calls[out.calls.index(UP + "api-b") :]
    reload = deploy.index("compose exec -T billing_nginx nginx -s reload")
    up_api = deploy.index(UP + "api")
    checks = [c for c in deploy[:reload] if c.startswith("check ")]
    # 重建后直接检查一次，切过去之前再检查一次。
    assert checks == ["check api-b /healthz 10", "check api-b /healthz/ai 10"] * 2
    assert reload < up_api


@pytest.mark.parametrize(
    "stack",
    [
        Stack(api=None, api_b=None),
        Stack(api=EXITED, api_b=EXITED),
        Stack(api=RESTARTING, api_b=EXITED, live="api", disk=pinned("api")),
    ],
    ids=["new-host", "stopped", "restarting"],
)
def test_the_whole_stack_stopped_starts_both_together(tmp_path: Path, stack: Stack) -> None:
    """§2.8「整栈停着，或全新主机」。

    两个一起按名字起新镜像，带 --force-recreate；都通过后照样核对别名。
    """
    out = run(tmp_path, stack, *DEPLOY)
    assert "SERVING=none\n" in out.stdout
    assert out.rc == 0, out.stdout
    assert out.ups() == ["api api-b"]
    assert "compose exec -T billing_nginx nslookup -type=a billing_api 127.0.0.11" in out.calls
    assert out.violations() == []
    assert_both_serve(out, NEW_ID)


@pytest.mark.parametrize(
    ("outcomes", "left"),
    [({"api-b": ("noai",)}, "api"), ({"api": ("crash",)}, "api-b")],
    ids=["only-api", "only-api-b"],
)
def test_only_one_of_two_started_together_pins_it(
    tmp_path: Path, outcomes: dict[str, tuple[str, ...]], left: str
) -> None:
    out = run(tmp_path, Stack(api=None, api_b=None, outcomes=outcomes), *DEPLOY)
    assert out.rc == 1, out.stdout
    assert out.live() == left
    assert out.disk() == pinned(left)
    assert f"only {left} passed; traffic is pinned to it" in out.stdout


def test_neither_started_together_passing_fails_without_pinning(tmp_path: Path) -> None:
    stack = Stack(api=None, api_b=None, outcomes={"api": ("noai",), "api-b": ("unhealthy",)})
    out = run(tmp_path, stack, *DEPLOY)
    assert out.rc == 1, out.stdout
    assert out.live() == "both"
    assert out.disk() is None
    assert "neither api passed; traffic is not pinned" in out.stdout


def test_both_started_together_with_a_wrong_alias_pins_api(tmp_path: Path) -> None:
    out = run(tmp_path, Stack(api=None, api_b=None, flags=("alias_extra",)), *DEPLOY)
    assert out.rc == 1, out.stdout
    assert out.live() == "api"
    assert "the alias billing_api is wrong" in out.stdout


def test_a_wrong_alias_at_the_end_keeps_the_pin(tmp_path: Path) -> None:
    """§4：只走 api-b、api 换好但别名解析不对 → 保持只走 api-b，部署失败。"""
    out = run(tmp_path, Stack(flags=("alias_extra",)), *DEPLOY)
    assert out.rc == 1, out.stdout
    assert out.ups() == ["api-b", "api"]
    assert out.live() == "api-b"
    assert out.disk() == pinned("api-b")
    assert out.violations() == []


# --------------------------------------------------------------------------
# 换坏与回滚（§5 接口各行）
# --------------------------------------------------------------------------


def test_the_first_api_failing_keeps_traffic_and_rolls_back(tmp_path: Path) -> None:
    """§5「api-b 换坏」：api 旧版接全部流量。

    回滚把 api-b 换回去；api 已是回滚版本、可用、带别名，不重建。
    """
    out = run(tmp_path, Stack(outcomes={"api-b": ("noai",)}), *DEPLOY, *ROLLBACK)
    assert out.rcs == [1, 0], out.stdout
    assert "api-b failed or was not recreated; traffic stays on api" in out.phase("deploy")
    assert out.ups() == ["api-b", "api-b"]
    assert out.rebuilds() == [f"api-b {NEW}", f"api-b {OLD}"]
    assert "api is already the rollback version" in out.phase("rollback")
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_rolling_back_rebuilds_an_old_api_without_the_alias(tmp_path: Path) -> None:
    """旧布局升级时 api-b 换坏（§7「旧布局升级」后者）。

    api 是回滚版本但没有别名，所以也要重建。
    """
    stack = Stack(api=usable(alias=False), api_b=None, live=None, outcomes={"api-b": ("crash",)})
    out = run(tmp_path, stack, *DEPLOY, *ROLLBACK)
    assert out.rcs == [1, 0], out.stdout
    assert out.ups() == ["api-b", "api-b", "api"]
    assert "does not have the alias billing_api" in out.phase("rollback")
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_the_second_api_failing_keeps_the_first_and_rolls_back(tmp_path: Path) -> None:
    """§5「api 换坏」：api-b 新版接全部流量。

    回滚先把 api 换成回滚版本，切流量，再换 api-b。
    """
    out = run(tmp_path, Stack(outcomes={"api": ("unhealthy",)}), *DEPLOY, *ROLLBACK)
    assert out.rcs == [1, 0], out.stdout
    assert "api failed or was not recreated; traffic stays on api-b" in out.phase("deploy")
    assert out.ups() == ["api-b", "api", "api", "api-b"]
    # 部署：api、api-b；回滚：重新固定 api-b、切到 api、两个都接。
    assert out.targets() == ["api", "api-b", "api-b", "api", "both"]
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_the_first_going_bad_while_the_second_is_replaced(tmp_path: Path) -> None:
    """§4 最后一条：换 api 的途中 api-b 坏了。

    api 换好、验过就切过去，然后按部署失败返回非零。
    """
    out = run(tmp_path, Stack(breaks={"api": "api-b"}), *DEPLOY)
    assert out.rc == 1, out.stdout
    assert out.ups() == ["api-b", "api"]
    assert "api-b went bad (degraded) while api was being recreated" in out.stdout
    assert out.targets() == ["api", "api-b", "api"]
    assert out.live() == "api"
    assert out.disk() == pinned("api")
    assert out.violations() == []


def test_a_first_api_that_goes_bad_before_the_switch_is_not_switched_to(tmp_path: Path) -> None:
    """§2.4：切之前重新检查；不可用就不切，按换坏处理。"""
    # api-b 重建后第一次直接检查通过、第二次（切之前）不通过。
    flaky = (
        'rollout_check() { if [ "$1" = api-b ] && [ -e checked ]; then return 1; fi; '
        '[ "$1" = api-b ] && touch checked; return 0; }'
    )
    out = run(tmp_path, Stack(), *DEPLOY[:-1], flaky, DEPLOY[-1])
    assert out.rc == 1, out.stdout
    assert "api-b is no longer usable (degraded); not switching traffic to it" in out.stdout
    assert out.ups() == ["api-b"]
    assert out.live() == "api"


def test_a_failed_switch_does_not_recreate_the_serving_api(tmp_path: Path) -> None:
    """§5「reload 失败」：第 6 步中途 reload 没生效，指向退回 api，api 不重建。"""
    out = run(tmp_path, Stack(), *DEPLOY[:-1], "printf 'rejected\\n' > reloads", DEPLOY[-1])
    assert out.rc == 1, out.stdout
    assert out.ups() == ["api-b"]
    assert out.live() == "api"
    assert "switching traffic to api-b failed" in out.stdout


def test_an_unknown_target_while_deploying_stops_at_once(tmp_path: Path) -> None:
    out = run(tmp_path, Stack(), *DEPLOY[:-1], "printf 'half\\nrejected\\n' > reloads", DEPLOY[-1])
    assert out.rc == 2, out.stdout
    assert out.ups() == ["api-b"]
    assert "traffic target of nginx is unknown" in out.stdout


def test_an_unknown_target_while_rolling_back_stops_at_once(tmp_path: Path) -> None:
    """§5「回滚途中 reload 也失败」：指向不明就不再动任何接口。

    回滚先重新固定 api-b、换好 api，切给 api 时 reload 没生效、也退不回去。
    api-b 是正在接流量的那个，保持原样（新版本）。
    """
    out = run(
        tmp_path,
        Stack(outcomes={"api": ("unhealthy",)}),
        *DEPLOY,
        "printf 'normal\\nhalf\\nrejected\\n' > reloads",
        *ROLLBACK,
    )
    assert out.rcs == [1, 2], out.stdout
    assert out.ups() == ["api-b", "api", "api"]
    assert "traffic target of nginx is unknown" in out.phase("rollback")
    assert out.image("api-b") == NEW_ID
    assert out.violations() == []


def test_a_failed_pin_while_rolling_back_touches_no_api(tmp_path: Path) -> None:
    """回滚重新固定 api-b 时 reload 信号发不出去。

    退回 reload 之前的回答（api-b），返回 1，不动接口。
    """
    out = run(
        tmp_path,
        Stack(outcomes={"api": ("unhealthy",)}),
        *DEPLOY,
        "printf 'error\\n' > reloads",
        *ROLLBACK,
    )
    assert out.rcs == [1, 1], out.stdout
    rollback = out.phase("rollback")
    assert "sending the reload signal to nginx failed" in rollback
    assert "traffic target restored to api-b" in rollback
    assert "pinning traffic to api-b failed; not touching either api" in rollback
    assert out.ups() == ["api-b", "api"]
    assert out.live() == "api-b"


def test_no_rollback_version_leaves_traffic_where_it_is(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Stack(outcomes={"api-b": ("noai",)}),
        *DEPLOY,
        'echo "=== rollback"',
        "export BILLING_IMAGE=",
        'rc=0; rollout_apis rollback "$from_down" || rc=$?; echo "RC=$rc"',
    )
    assert out.rcs == [1, 1], out.stdout
    assert "there is no rollback version" in out.phase("rollback")
    assert out.ups() == ["api-b"]
    assert out.live() == "api"


def test_a_rollback_version_that_is_not_on_the_host_changes_nothing(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Stack(),
        "export BILLING_IMAGE=ghcr.io/acme/billing:gone",
        'rc=0; rollout_apis rollback 0 || rc=$?; echo "RC=$rc"',
    )
    assert out.rc == 1, out.stdout
    assert out.ups() == []
    assert out.read("nginx_log") == []


def test_apis_already_on_the_rollback_version_are_not_rebuilt(tmp_path: Path) -> None:
    """按镜像 ID 比较：这里给的是 ID 本身（演练模式就是这样），也算同一版。"""
    out = run(
        tmp_path,
        Stack(live="api", disk=pinned("api")),
        f"export BILLING_IMAGE={OLD_ID}",
        'rc=0; rollout_apis rollback 0 || rc=$?; echo "RC=$rc"',
    )
    assert out.rc == 0, out.stdout
    assert out.ups() == []
    assert_both_serve(out, OLD_ID)


def test_the_rollback_compares_image_ids_not_names(tmp_path: Path) -> None:
    """演练模式：两版镜像名可能相同，只有 ID 不同；ID 不同就重建。

    两个都可用、nginx 两个都接 → 选 api 接；api-b 已是回滚版本不重建，api 换过去。
    """
    out = run(
        tmp_path,
        Stack(api=usable(NEW_ID), api_b=usable(OLD_ID), live="both"),
        f"export BILLING_IMAGE={OLD_ID}",
        'rc=0; rollout_apis rollback 0 || rc=$?; echo "RC=$rc"',
    )
    assert out.rc == 0, out.stdout
    assert "image inspect --format {{.Id}} " + OLD_ID in out.calls
    assert out.ups() == ["api"]
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_rolling_back_with_neither_usable_keeps_the_degraded_one(tmp_path: Path) -> None:
    """§4 第二个例外：回滚重新选时两个都不可用，由勉强的那个接。"""
    out = run(
        tmp_path,
        Stack(api=Api(image=NEW_ID, ai=False), api_b=RESTARTING),
        f"export BILLING_IMAGE={OLD}",
        'rc=0; rollout_apis rollback 0 || rc=$?; echo "RC=$rc"',
    )
    assert out.rc == 0, out.stdout
    assert "the degraded api keeps serving" in out.stdout
    assert out.ups() == ["api-b", "api"]
    assert out.targets() == ["api", "api-b", "both"]
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_rolling_back_with_both_degraded_keeps_the_one_nginx_sends_to(tmp_path: Path) -> None:
    """回滚时两个都勉强：相同时选 nginx 现在指向的那个接，先换另一个。"""
    out = run(
        tmp_path,
        Stack(
            api=Api(image=NEW_ID, ai=False),
            api_b=Api(status="paused", image=NEW_ID),
            live="api-b",
            disk=pinned("api-b"),
        ),
        f"export BILLING_IMAGE={OLD}",
        'rc=0; rollout_apis rollback 0 || rc=$?; echo "RC=$rc"',
    )
    assert out.rc == 0, out.stdout
    assert "the degraded api-b keeps serving" in out.stdout
    assert out.ups() == ["api", "api-b"]
    assert out.targets() == ["api-b", "api", "both"]
    assert_both_serve(out, OLD_ID)


# --------------------------------------------------------------------------
# §7「整栈停过后回滚」与 §4 第一个例外
# --------------------------------------------------------------------------


def test_rolling_back_after_the_whole_stack_was_stopped(tmp_path: Path) -> None:
    """两个新接口都在跑但没通过检查：两个一起强制重建成回滚版本。

    这是 §4 写明的第一个例外：它们可能在接流量，但没有一个是好的。
    只有这一次重建会记进 violations。
    """
    stack = Stack(api=None, api_b=None, outcomes={"api": ("noai",), "api-b": ("unhealthy",)})
    out = run(tmp_path, stack, *DEPLOY, *ROLLBACK, violations=BOTH_REBUILT_WHILE_RUNNING)
    assert out.rcs == [1, 0], out.stdout
    assert out.ups() == ["api api-b", "api api-b"]
    assert out.rebuilds() == [f"api {NEW}", f"api-b {NEW}", f"api {OLD}", f"api-b {OLD}"]
    assert "(§4 exception)" in out.phase("rollback")
    assert_both_serve(out, OLD_ID)


@pytest.mark.parametrize(
    ("rollback", "left"),
    [
        ({"api-b": ("noai",)}, "api"),
        ({"api": ("crash",)}, "api-b"),
        ({"api": ("noai",), "api-b": ("unhealthy",)}, None),
    ],
    ids=["only-api", "only-api-b", "neither"],
)
def test_the_forced_rollback_pins_the_one_that_passes(
    tmp_path: Path, rollback: dict[str, tuple[str, ...]], left: str | None
) -> None:
    """之后只有一个通过就固定指向它，都没通过就不固定，两种都返回非零。"""
    # 部署时两个都没通过（只有一个通过时会固定指向它，就不是这个例外了）。
    outcomes = {s: ("noai", *rollback.get(s, ())) for s in ("api", "api-b")}
    out = run(
        tmp_path,
        Stack(api=None, api_b=None, outcomes=outcomes),
        *DEPLOY,
        *ROLLBACK,
        violations=BOTH_REBUILT_WHILE_RUNNING,
    )
    assert out.rcs == [1, 1], out.stdout
    assert out.ups() == ["api api-b", "api api-b"]
    if left is None:
        assert out.live() == "both"
        assert out.disk() is None
        assert "neither api passed; traffic is not pinned" in out.phase("rollback")
    else:
        assert out.live() == left
        assert out.disk() == pinned(left)


def test_one_passing_after_starting_together_is_rolled_back_one_by_one(tmp_path: Path) -> None:
    """§5「两个一起起时只有一个通过检查」。

    AI 由通过的那个接，再按逐个的规则换成回滚版本。
    """
    stack = Stack(api=None, api_b=None, outcomes={"api-b": ("noai",)})
    out = run(tmp_path, stack, *DEPLOY, *ROLLBACK)
    assert out.rcs == [1, 0], out.stdout
    assert out.ups() == ["api api-b", "api-b", "api"]
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


def test_a_first_deploy_without_a_rollback_version_keeps_the_one_that_passed(
    tmp_path: Path,
) -> None:
    stack = Stack(api=None, api_b=None, outcomes={"api-b": ("crash",)})
    out = run(
        tmp_path,
        stack,
        *DEPLOY,
        'echo "=== rollback"',
        "unset BILLING_IMAGE",
        'rc=0; rollout_apis rollback "$from_down" || rc=$?; echo "RC=$rc"',
    )
    assert out.rcs == [1, 1], out.stdout
    assert out.ups() == ["api api-b"]
    assert out.live() == "api"


def test_rolling_back_from_a_stopped_stack_starts_both_together(tmp_path: Path) -> None:
    """§5「两个新接口都起不来」：都没在跑，按回滚版本一起起来。

    反复重启的不在运行，不算正在接流量。
    """
    stack = Stack(api=None, api_b=None, outcomes={"api": ("crash",), "api-b": ("crash",)})
    out = run(tmp_path, stack, *DEPLOY, *ROLLBACK)
    assert out.rcs == [1, 0], out.stdout
    assert out.ups() == ["api api-b", "api api-b"]
    assert out.violations() == []
    assert_both_serve(out, OLD_ID)


# --------------------------------------------------------------------------
# 参数
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "rollout_apis",
        "rollout_apis upgrade 0 api",
        "rollout_apis deploy 2 api",
        "rollout_apis deploy 0",
        "rollout_apis deploy 0 billing_api",
    ],
)
def test_bad_arguments_change_nothing(tmp_path: Path, command: str) -> None:
    out = run(tmp_path, Stack(), f'rc=0; {command} || rc=$?; echo "RC=$rc"')
    assert out.rc == 3, out.stdout
    assert out.calls == []
