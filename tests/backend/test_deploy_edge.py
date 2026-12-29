"""部署时切换边缘 nginx 的流量指向（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.2 后半、§2.5「nginx
配置改了但不能 reload」、§5 reload 各行、§7「磁盘与 nginx 不一致」「切流量失败」「指向退不回去」
「取消固定前核对别名」；AIH-TASK-289）。

真的执行 `deploy/lib/edge.sh` 里的函数（写法同 test_deploy.py 的 run_start_database）：假 docker
模拟 billing_nginx 的工作进程、`/nginx-target` 的回答、`nginx -t`、reload、强制重建与 DNS，并记下
每一次调用，用例按顺序断言。等待的间隔与上限经环境变量改短。临时文件按相对路径写在每个用例
自己的状态目录里。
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
LIB = REPO_ROOT / "deploy" / "lib" / "edge.sh"

PROJECT = "billing"
RUNTIME = Path("deploy") / "nginx" / "runtime"
TARGET_FILE = RUNTIME / "api-target.inc"
NGINX_ID = "nginx-1"

API_IP = "10.201.0.3"
API_B_IP = "10.201.0.4"
NETS = {
    "billing_nginx": ("billing_default 10.201.0.10", "proxy_net 172.19.0.5"),
    "api": (f"billing_default {API_IP}",),
    "api-b": (f"billing_default {API_B_IP}",),
}

# 状态目录：
#   containers          每行「编号 服务 状态 健康」；没有这一行就是容器不存在
#   live                /nginx-target 的回答；没有文件时是旧配置，前端回一页 HTML
#   workers             每行「PID active|shutting 剩余」：
#                       shutting 的还要被 ps 看到几次才退出，-1 是永不退出
#   linger              reload 后旧工作进程的「剩余」
#   reloads / tests     按顺序取的 reload 方式与 nginx -t 结果，用完后是 normal / ok
#       normal    换工作进程，按磁盘上的文件回答
#       rejected  主进程拒绝新配置：返回 0，什么都不变
#       fail      返回非零，什么都不变
#       half      回答变了，工作进程没换
#       stale     工作进程换了，回答没变
#   nginx_log           每次 nginx -t、reload、重建时磁盘上的文件指向谁
#   alias               billing_api 解析出的地址
#   nets/<服务>         docker inspect 看到的「网络 地址」
#   其余是开关：no_endpoint（新配置也没有 /nginx-target）wget_fail ps_fail inspect_fail
#   recreate_fail recreate_same_id recreate_no_endpoint；recreate_health、recreate_heal
FAKE_DOCKER = r"""#!/usr/bin/env bash
S="$FAKE_STATE"
C="$S/containers"
F="$S/deploy/nginx/runtime/api-target.inc"
printf '%s\n' "$*" >> "$S/calls"

unexpected() { echo "unexpected: $*" >&2; exit 2; }

# 磁盘上的临时文件指向谁；没有文件是 both。
disk_target() {
    if [ ! -e "$F" ]; then echo both; return; fi
    t="$(sed -n 's/^set \$billing_target \(.*\);$/\1/p' "$F")"
    echo "${t:-garbled}"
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

set_nginx() {
    awk -v id="$1" -v st="$2" -v he="$3" \
        '$2 == "billing_nginx" { $1 = id; $3 = st; $4 = he } { print }' "$C" > "$C.new"
    mv "$C.new" "$C"
}

load_config() {
    [ -e "$S/no_endpoint" ] && return 0
    disk_target > "$S/live"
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

if [ "$1" = "compose" ]; then
    shift
    verb="$1"
    shift
    case "$verb" in
        config)
            [ "$*" = "--no-interpolate" ] || unexpected "compose config $*"
            printf 'name: %s\nservices:\n  billing_nginx:\n    image: nginx\n' "$FAKE_PROJECT"
            exit 0 ;;
        exec)
            [ "$1 $2" = "-T billing_nginx" ] || unexpected "compose exec $*"
            shift 2
            if [ "$(field_of billing_nginx 3)" != "running" ]; then
                echo 'service "billing_nginx" is not running' >&2
                exit 1
            fi
            case "$*" in
                "wget -q -T 2 -O - http://127.0.0.1/nginx-target")
                    if [ -e "$S/wget_fail" ]; then
                        echo "wget: can't connect to remote host" >&2
                        exit 1
                    fi
                    if [ -f "$S/live" ]; then
                        cat "$S/live"
                    else
                        echo '<!doctype html><title>x</title>'
                    fi
                    exit 0 ;;
                "ps -o pid,args")
                    [ -e "$S/ps_fail" ] && { echo "ps: boom" >&2; exit 1; }
                    list_workers
                    exit 0 ;;
                "nginx -t")
                    echo "test $(disk_target)" >> "$S/nginx_log"
                    if [ "$(next_of tests ok)" = "fail" ]; then
                        echo 'nginx: [emerg] unknown directive "sett"' >&2
                        echo 'nginx: configuration file /etc/nginx/nginx.conf test failed' >&2
                        exit 1
                    fi
                    echo 'nginx: configuration file /etc/nginx/nginx.conf test is successful' >&2
                    exit 0 ;;
                "nginx -s reload")
                    mode="$(next_of reloads normal)"
                    echo "reload $(disk_target) $mode" >> "$S/nginx_log"
                    case "$mode" in
                        normal) new_workers; load_config ;;
                        rejected) ;;
                        half) load_config ;;
                        stale) new_workers ;;
                        fail)
                            echo 'nginx: [error] invalid PID number "" in "/run/nginx.pid"' >&2
                            exit 1 ;;
                        *) unexpected "reload mode $mode" ;;
                    esac
                    exit 0 ;;
                "nslookup -type=a billing_api 127.0.0.11")
                    printf 'Server:\t\t127.0.0.11\nAddress:\t127.0.0.11:53\n\n'
                    if [ ! -s "$S/alias" ]; then
                        echo "** server can't find billing_api: NXDOMAIN"
                        exit 1
                    fi
                    echo "Non-authoritative answer:"
                    while read -r ip; do
                        printf 'Name:\tbilling_api\nAddress: %s\n\n' "$ip"
                    done < "$S/alias"
                    exit 0 ;;
            esac
            unexpected "compose exec $*" ;;
        up)
            if [ "$*" != "-d --no-build --no-deps --force-recreate billing_nginx" ]; then
                unexpected "compose up $*"
            fi
            echo "recreate $(disk_target)" >> "$S/nginx_log"
            if [ -e "$S/recreate_fail" ]; then
                echo "Error: billing_nginx failed to start" >&2
                exit 1
            fi
            id="$(field_of billing_nginx 1)"
            [ -e "$S/recreate_same_id" ] || id="nginx-recreated"
            health="$(cat "$S/recreate_health")"
            if [ -s "$S/recreate_heal" ]; then
                cp "$S/recreate_heal" "$S/heal_left"
                health=starting
            fi
            set_nginx "$id" running "$health"
            # ⚠️ 新容器的 PID 与旧的重复。
            printf '7 active 0\n8 active 0\n' > "$S/workers"
            if [ -e "$S/recreate_no_endpoint" ]; then
                rm -f "$S/live"
            else
                disk_target > "$S/live"
            fi
            exit 0 ;;
    esac
    unexpected "compose $verb $*"
fi

case "$1" in
    ps)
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
        [ -e "$S/inspect_fail" ] && { echo boom >&2; exit 1; }
        awk -v s="$service" '$2 == s { print $1 }' "$C"
        exit 0 ;;
    inspect)
        [ -e "$S/inspect_fail" ] && { echo boom >&2; exit 1; }
        id="${!#}"
        line="$(awk -v n="$id" '$1 == n' "$C")"
        [ -n "$line" ] || { echo "Error: No such object: $id" >&2; exit 1; }
        read -r _ service status health <<< "$line"
        case "$*" in
            *".NetworkSettings.Networks"*)
                cat "$S/nets/$service" 2>/dev/null
                exit 0 ;;
            *"{{.State.Status}}"*) ;;
            *) unexpected "inspect $*" ;;
        esac
        if [ "$service" = "billing_nginx" ] && [ -s "$S/heal_left" ]; then
            left="$(cat "$S/heal_left")"
            if [ "$left" -le 0 ]; then
                rm -f "$S/heal_left"
                set_nginx "$id" running healthy
                health=healthy
            else
                echo $((left - 1)) > "$S/heal_left"
            fi
        fi
        printf '%s %s\n' "$status" "$health"
        exit 0 ;;
esac
unexpected "docker $*"
"""

# ⚠️ 先 `cd` 再用 `$PWD` 拼 PATH（同 test_deploy.py）：Windows 上 tmp_path 是 `C:/...`，盘符后的
# 冒号会把 PATH 切开。runner 和 deploy.sh 一样开着 `set -euo pipefail`。
RUNNER = r"""#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
log() { printf 'LOG %s\n' "$*"; }
COMPOSE="docker compose"
source "$PWD/edge.sh"
source "$PWD/steps.sh"
echo "FINISHED"
"""

SOURCE_ONLY_RUNNER = r"""#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
compgen -v | sort > vars_before
set -o > options_before
shopt > shopt_before
source "$PWD/edge.sh" > sourced_output
compgen -v | sort > vars_after
set -o > options_after
shopt > shopt_after
compgen -A function | sort > functions_after
"""

PUBLIC_FUNCTIONS = (
    "edge_set_target",
    "edge_write_target",
    "edge_confirm_target",
    "edge_current_target",
    "edge_wait_old_workers",
    "edge_check_alias",
    "edge_unpin",
    "edge_update_config",
)

# 在 nginx 容器里执行的命令与唯一会动容器的命令，换成短名按顺序断言。
STEP_NAMES = {
    "compose exec -T billing_nginx wget -q -T 2 -O - http://127.0.0.1/nginx-target": "target",
    "compose exec -T billing_nginx ps -o pid,args": "ps",
    "compose exec -T billing_nginx nginx -t": "test",
    "compose exec -T billing_nginx nginx -s reload": "reload",
    "compose exec -T billing_nginx nslookup -type=a billing_api 127.0.0.11": "nslookup",
    "compose up -d --no-build --no-deps --force-recreate billing_nginx": "recreate",
}
READS = ("compose config --no-interpolate", "ps -a --no-trunc ", "inspect --format ")

SWITCH = ["target", "ps", "test", "reload", "ps", "target"]


def pinned(target: str) -> str:
    return f"set $billing_api http://{target}:8000;\nset $billing_target {target};\n"


@dataclass
class Edge:
    nginx: str = "running"  # missing 表示没有容器
    api: str = "running"
    api_b: str = "running"
    live: str | None = "both"  # None：读不到（旧配置）
    disk: str | None = None  # 临时文件的原内容；None：没有
    workers: tuple[str, ...] = ("7 active 0", "8 active 0")
    linger: int = 1
    reloads: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    nets: dict[str, tuple[str, ...]] = field(default_factory=lambda: dict(NETS))
    alias: tuple[str, ...] = (API_IP, API_B_IP)
    recreate_health: str = "healthy"
    recreate_heal: int = 0


@dataclass
class Outcome:
    rcs: list[int]
    drains: list[tuple[str, str]]
    stdout: str
    calls: list[str]
    nginx_log: list[str]
    state: Path

    @property
    def rc(self) -> int:
        return self.rcs[-1]

    def disk(self) -> str | None:
        path = self.state / TARGET_FILE
        return path.read_text(encoding="utf-8") if path.exists() else None

    def live(self) -> str | None:
        path = self.state / "live"
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def runtime_files(self) -> list[str]:
        path = self.state / RUNTIME
        return sorted(p.name for p in path.iterdir()) if path.exists() else []

    def steps(self) -> list[str]:
        return [STEP_NAMES[c] for c in self.calls if c in STEP_NAMES]

    def changes(self) -> list[str]:
        """只看 nginx -t、reload 与重建（确认时的轮询次数取决于时间）。"""
        return [s for s in self.steps() if s in ("test", "reload", "recreate")]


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


def setup(tmp_path: Path, edge: Edge) -> Path:
    state = tmp_path / "state"
    (state / "bin").mkdir(parents=True)
    write(state / "edge.sh", LIB.read_text(encoding="utf-8"))
    write(state / "bin" / "docker", FAKE_DOCKER).chmod(0o755)
    write(state / "calls", "")
    write(state / "nginx_log", "")
    containers = []
    for service, status, cid in (
        ("billing_nginx", edge.nginx, NGINX_ID),
        ("api", edge.api, "api-1"),
        ("api-b", edge.api_b, "api-b-1"),
    ):
        if status != "missing":
            health = "healthy" if status == "running" else "-"
            containers.append(f"{cid} {service} {status} {health}")
    write(state / "containers", lines(containers))
    if edge.live is not None:
        write(state / "live", edge.live + "\n")
    if edge.disk is not None:
        write(state / TARGET_FILE, edge.disk)
    write(state / "workers", lines(edge.workers))
    write(state / "linger", f"{edge.linger}\n")
    write(state / "nextpid", "20\n")
    write(state / "reloads", lines(edge.reloads))
    write(state / "tests", lines(edge.tests))
    write(state / "alias", lines(edge.alias))
    for service, nets in edge.nets.items():
        write(state / "nets" / service, lines(nets))
    write(state / "recreate_health", edge.recreate_health + "\n")
    if edge.recreate_heal:
        write(state / "recreate_heal", f"{edge.recreate_heal}\n")
    for flag in edge.flags:
        write(state / flag, "")
    return state


def run_env(allow: bool, extra: dict[str, str] | None, drop: tuple[str, ...]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "BILLING_ALLOW_OUTAGE",
            "HEALTH_TIMEOUT_SECONDS",
            "BILLING_HEALTH_TIMEOUT_SECONDS",
            "BILLING_EDGE_CONFIRM_SECONDS",
            "BILLING_EDGE_DRAIN_SECONDS",
            "BILLING_EDGE_POLL_SECONDS",
            "COMPOSE",
            "BILLING_COMPOSE",
            "EDGE_DRAIN_PIDS",
            "EDGE_DRAIN_CONTAINER",
        )
    }
    env.update(
        FAKE_PROJECT=PROJECT,
        BILLING_EDGE_CONFIRM_SECONDS="1",
        BILLING_EDGE_DRAIN_SECONDS="1",
        BILLING_EDGE_POLL_SECONDS="0.05",
        HEALTH_TIMEOUT_SECONDS="1",
    )
    if allow:
        env["BILLING_ALLOW_OUTAGE"] = "1"
    env.update(extra or {})
    for name in drop:
        env.pop(name, None)
    return env


def run(
    tmp_path: Path,
    edge: Edge,
    *commands: str,
    allow: bool = False,
    env: dict[str, str] | None = None,
    drop: tuple[str, ...] = (),
) -> Outcome:
    """按顺序执行；以 edge_ 开头的是函数调用，记下返回码与交接的全局变量，其余原样执行。"""
    state = setup(tmp_path, edge)
    script = []
    for command in commands:
        if command.startswith("edge_"):
            script.append(
                f"rc=0; {command} || rc=$?; "
                'echo "RC=$rc DRAIN=${EDGE_DRAIN_PIDS:-}|${EDGE_DRAIN_CONTAINER:-}"'
            )
        else:
            script.append(command)
    write(state / "steps.sh", lines(script))
    runner = write(state / "run.sh", RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)],
        env=run_env(allow, env, drop),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0 and "FINISHED" in done.stdout, done.stdout + done.stderr
    assert "unexpected" not in done.stderr, done.stderr
    results = re.findall(r"^RC=(\d+) DRAIN=(.*)\|(.*)$", done.stdout, re.M)
    calls = (state / "calls").read_text(encoding="utf-8").splitlines()
    for call in calls:
        assert call in STEP_NAMES or call.startswith(READS), call
    return Outcome(
        [int(rc) for rc, _, _ in results],
        [(pids, container) for _, pids, container in results],
        done.stdout,
        calls,
        (state / "nginx_log").read_text(encoding="utf-8").splitlines(),
        state,
    )


# --------------------------------------------------------------------------
# 被 source 时没有副作用；不调用 exit；所有 reload 与重建只有一处
# --------------------------------------------------------------------------


def test_sourcing_the_library_only_defines_functions(tmp_path: Path) -> None:
    state = setup(tmp_path, Edge())
    runner = write(state / "run.sh", SOURCE_ONLY_RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)],
        env=run_env(False, None, ()),
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""

    def read(name: str) -> str:
        return (state / name).read_text(encoding="utf-8")

    assert read("sourced_output") == ""
    assert read("vars_before") == read("vars_after")
    assert read("options_before") == read("options_after")
    assert read("shopt_before") == read("shopt_after")
    functions = read("functions_after").split()
    for name in PUBLIC_FUNCTIONS:
        assert name in functions
    assert read("calls") == ""
    assert not (state / RUNTIME).exists()


def code_lines() -> list[str]:
    return [
        line
        for line in LIB.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_library_never_exits() -> None:
    assert not re.search(r"\bexit\b", "\n".join(code_lines()))


def test_every_reload_and_recreate_has_one_place() -> None:
    code = code_lines()
    assert len([line for line in code if "nginx -s reload" in line]) == 1
    ups = [line for line in code if re.search(r"\$compose up\b", line)]
    assert len(ups) == 1
    assert "-d --no-build --no-deps --force-recreate billing_nginx" in ups[0]
    joined = "\n".join(code)
    assert not re.search(r"\$compose (stop|start|restart|kill|rm|down|run|create)\b", joined)
    assert not re.search(r"\bdocker (stop|start|restart|kill|rm|run|exec|network)\b", joined)


def test_the_two_contents_are_constants() -> None:
    text = LIB.read_text(encoding="utf-8")
    body = text[text.index("_edge_content() {") :]
    body = body[: body.index("\n}\n")]
    for target in ("api", "api-b"):
        first, second = pinned(target).splitlines()
        assert f"'{first}' '{second}'" in body


def test_the_header_documents_every_public_function_and_variable() -> None:
    text = LIB.read_text(encoding="utf-8")
    header = text[: text.index("_edge_compose() {")]
    for name in re.findall(r"^(edge_\w+)\(\) \{", text, re.M):
        assert name in header, name
    assert sorted(re.findall(r"^(edge_\w+)\(\) \{", text, re.M)) == sorted(PUBLIC_FUNCTIONS)
    for variable in (
        "COMPOSE",
        "BILLING_ALLOW_OUTAGE",
        "HEALTH_TIMEOUT_SECONDS",
        "BILLING_HEALTH_TIMEOUT_SECONDS",
        "BILLING_EDGE_CONFIRM_SECONDS",
        "BILLING_EDGE_DRAIN_SECONDS",
        "BILLING_EDGE_POLL_SECONDS",
        "EDGE_DRAIN_PIDS",
        "EDGE_DRAIN_CONTAINER",
    ):
        assert variable in header, variable
    for code in ("返回 0", "返回 1", "返回 2", "返回 3"):
        assert code in header, code
    assert re.search(r"BILLING_EDGE_CONFIRM_SECONDS .*默认 10", header)
    assert re.search(r"BILLING_EDGE_DRAIN_SECONDS .*默认 85", header)


def test_the_defaults_are_the_design_limits() -> None:
    code = "\n".join(code_lines())
    assert '"${BILLING_EDGE_CONFIRM_SECONDS:-}" 10' in code
    assert '"${BILLING_EDGE_DRAIN_SECONDS:-}" 85' in code


# --------------------------------------------------------------------------
# §2.2：切流量
# --------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["api", "api-b"])
def test_pinning_writes_the_constant_reloads_and_confirms(tmp_path: Path, target: str) -> None:
    out = run(tmp_path, Edge(), f"edge_set_target {target}")
    assert out.rc == 0, out.stdout
    assert out.steps() == SWITCH
    assert out.disk() == pinned(target)
    # 先写同目录临时文件再改名，不留下临时文件与备份。
    assert out.runtime_files() == ["api-target.inc"]
    assert out.nginx_log == [f"test {target}", f"reload {target} normal"]
    assert out.drains == [("7 8", NGINX_ID)]


def test_both_removes_the_file(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(live="api", disk=pinned("api")), "edge_set_target both")
    assert out.rc == 0, out.stdout
    assert out.steps() == SWITCH
    assert out.disk() is None
    assert out.runtime_files() == []
    assert out.nginx_log == ["test both", "reload both normal"]
    assert out.live() == "both"


@pytest.mark.parametrize("target", ["api", "api-b", "both"])
def test_a_target_that_is_already_right_is_reloaded_anyway(tmp_path: Path, target: str) -> None:
    edge = Edge(live=target, disk=None if target == "both" else pinned(target))
    out = run(tmp_path, edge, f"edge_set_target {target}")
    assert out.rc == 0, out.stdout
    assert out.steps() == SWITCH


@pytest.mark.parametrize(
    "command",
    [
        "edge_set_target",
        "edge_set_target 'api; rm -rf /'",
        "edge_set_target billing_api",
        "edge_set_target api bogus",
        "edge_unpin both",
        "edge_update_config other",
    ],
)
def test_a_bad_argument_changes_nothing(tmp_path: Path, command: str) -> None:
    out = run(tmp_path, Edge(), command)
    assert out.rc == 3, out.stdout
    assert out.calls == []
    assert out.runtime_files() == []


@pytest.mark.parametrize(
    "original",
    [None, pinned("api-b"), "set $billing_target api-b;\n# edited by hand\n"],
    ids=["no-file", "pinned", "residue"],
)
def test_a_failing_nginx_test_restores_the_file_and_does_not_reload(
    tmp_path: Path, original: str | None
) -> None:
    """§7「切流量失败」：nginx -t 不通过。原内容原样恢复，不 reload。"""
    out = run(tmp_path, Edge(disk=original, tests=("fail",)), "edge_set_target api")
    assert out.rc == 3, out.stdout
    assert out.steps() == ["target", "ps", "test"]
    assert out.nginx_log == ["test api"]
    assert out.disk() == original
    assert out.runtime_files() == ([] if original is None else ["api-target.inc"])
    assert "test failed" in out.stdout
    assert out.drains == [("", "")]


def test_workers_that_cannot_be_listed_change_nothing(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(flags=("ps_fail",)), "edge_set_target api")
    assert out.rc == 3, out.stdout
    assert out.steps() == ["target", "ps"]
    assert out.runtime_files() == []


# --------------------------------------------------------------------------
# §2.2「reload 必须确认生效」与退回；§5「reload 失败，含返回 0 但没生效」
# --------------------------------------------------------------------------


@pytest.mark.parametrize("before", ["both", "api"])
@pytest.mark.parametrize("mode", ["rejected", "fail", "half", "stale"])
def test_a_reload_that_does_not_take_effect_is_rolled_back(
    tmp_path: Path, mode: str, before: str
) -> None:
    """rejected 就是 reload 返回 0 但主进程拒绝了新配置（例如 limit_req_zone 换了 key）。

    half：回答对了，但工作进程没换；stale：工作进程换了，回答不对。两项要同时看到。
    """
    disk = None if before == "both" else pinned(before)
    out = run(tmp_path, Edge(live=before, disk=disk, reloads=(mode,)), "edge_set_target api-b")
    assert out.rc == 1, out.stdout
    assert out.steps()[:4] == ["target", "ps", "test", "reload"]
    assert out.changes() == ["test", "reload", "test", "reload"]
    assert out.nginx_log == [
        "test api-b",
        f"reload api-b {mode}",
        f"test {before}",
        f"reload {before} normal",
    ]
    assert out.disk() == disk
    assert out.live() == before
    assert f"restored to {before}" in out.stdout
    assert out.drains == [("", "")]


def test_the_confirmation_limit_comes_from_the_environment(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Edge(reloads=("rejected", "rejected")),
        "edge_set_target api",
        env={"BILLING_EDGE_CONFIRM_SECONDS": "2"},
    )
    assert out.rc == 1, out.stdout
    assert "did not take effect within 2s" in out.stdout


@pytest.mark.parametrize("mode", ["rejected", "half"])
def test_disk_and_nginx_disagreeing_rolls_back_to_what_nginx_answered(
    tmp_path: Path, mode: str
) -> None:
    """§7「磁盘与 nginx 不一致」：文件写 api-b、nginx 回答 api，再加上 reload 失败。

    按 api 正在接流量处理；退回时写的是 nginx 的回答 api，不是磁盘上原来的 api-b。
    """
    edge = Edge(live="api", disk=pinned("api-b"), reloads=(mode,))
    out = run(
        tmp_path,
        edge,
        'echo "CURRENT=$(edge_current_target)"',
        "edge_set_target both api",
    )
    assert "CURRENT=api\n" in out.stdout
    assert out.rc == 1, out.stdout
    assert out.nginx_log == ["test both", f"reload both {mode}", "test api", "reload api normal"]
    assert out.disk() == pinned("api")
    assert out.live() == "api"
    assert "recreate" not in out.steps()


@pytest.mark.parametrize(
    ("command", "before", "left"),
    [
        ("edge_set_target api-b", "both", "api-b"),
        ("edge_set_target api", "api-b", "api"),
        ("edge_set_target both api-b", "api-b", "api-b"),
    ],
    ids=["pin-api-b", "switch-to-api", "unpin-from-api-b"],
)
def test_a_target_that_cannot_be_rolled_back_is_unknown(
    tmp_path: Path, command: str, before: str, left: str
) -> None:
    """§7「指向退不回去」：reload 后回答是新值但没确认生效，退回也不成功。

    文件留成选定接流量的那个：切流量时是要切到的，取消固定时是原来固定的。不再 reload。
    """
    disk = None if before == "both" else pinned(before)
    edge = Edge(live=before, disk=disk, reloads=("half", "rejected"))
    out = run(tmp_path, edge, command)
    assert out.rc == 2, out.stdout
    assert out.changes() == ["test", "reload", "test", "reload"]
    assert out.disk() == pinned(left)
    assert "traffic target of nginx is unknown" in out.stdout
    assert "do not roll back" in out.stdout
    assert out.drains == [("", "")]


@pytest.mark.parametrize(
    ("edge", "rc"),
    [
        (Edge(live=None), 0),
        (Edge(live=None, reloads=("rejected", "rejected")), 1),
        (Edge(live=None, flags=("no_endpoint",)), 1),
        (Edge(live=None, flags=("wget_fail",)), 1),
        (Edge(live=None, reloads=("half", "rejected")), 2),
    ],
    ids=[
        "new-config-answers",
        "reload-rejected",
        "new-config-without-endpoint",
        "cannot-reach-endpoint",
        "half-applied",
    ],
)
def test_an_old_configuration_without_the_endpoint_counts_as_both(
    tmp_path: Path, edge: Edge, rc: int
) -> None:
    """读不到 /nginx-target：判当前指向按两个都接，确认生效按没生效。

    之前、之后都读不到算退回成功。
    """
    out = run(tmp_path, edge, "edge_set_target api")
    assert out.rc == rc, out.stdout
    assert "could not read /nginx-target" in out.stdout
    if rc == 0:
        assert out.steps() == SWITCH
        assert out.disk() == pinned("api")
    elif rc == 1:
        # 退回 = 按两个都接写，就是删掉文件。
        assert out.nginx_log[2] == "test both"
        assert out.nginx_log[3].startswith("reload both ")
        assert out.disk() is None
        assert out.runtime_files() == []
    else:
        assert out.disk() == pinned("api")


# --------------------------------------------------------------------------
# nginx 没在跑：只写文件，拉起后读 /nginx-target 确认
# --------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["api", "api-b", "both"])
@pytest.mark.parametrize("status", ["exited", "created", "restarting", "paused", "missing"])
def test_when_nginx_is_not_running_only_the_file_is_written(
    tmp_path: Path, status: str, target: str
) -> None:
    out = run(tmp_path, Edge(nginx=status, disk=pinned("api-b")), f"edge_set_target {target}")
    assert out.rc == 0, out.stdout
    assert out.steps() == []
    assert out.nginx_log == []
    assert out.disk() == (None if target == "both" else pinned(target))
    assert f"edge_confirm_target {target}" in out.stdout
    assert out.drains == [("", "")]


@pytest.mark.parametrize(("live", "rc"), [("api", 0), ("both", 1), ("api-b", 1), (None, 1)])
def test_confirming_the_target_after_nginx_starts(
    tmp_path: Path, live: str | None, rc: int
) -> None:
    out = run(tmp_path, Edge(live=live), "edge_confirm_target api")
    assert out.rc == rc, out.stdout
    assert set(out.steps()) == {"target"}


def test_the_current_target_reads_nginx_not_the_disk(tmp_path: Path) -> None:
    out = run(
        tmp_path / "a",
        Edge(live="api-b", disk=pinned("api")),
        'echo "CURRENT=$(edge_current_target)"',
    )
    assert "CURRENT=api-b\n" in out.stdout
    unreadable = run(tmp_path / "b", Edge(live=None), 'echo "CURRENT=$(edge_current_target)"')
    assert "CURRENT=both\n" in unreadable.stdout


# --------------------------------------------------------------------------
# §2.3 第 2 步：等 reload 之前的工作进程退出
# --------------------------------------------------------------------------


def test_waiting_includes_workers_left_by_an_earlier_reload(tmp_path: Path) -> None:
    """PID 5 是更早的 reload 留下、正在退出的；它可能仍指向要换的接口，也要等它退出。"""
    edge = Edge(workers=("5 shutting 4", "7 active 0", "8 active 0"))
    out = run(
        tmp_path,
        edge,
        "edge_set_target api",
        "edge_wait_old_workers",
        env={"BILLING_EDGE_DRAIN_SECONDS": "30"},
    )
    assert out.rcs == [0, 0], out.stdout
    assert out.drains == [("5 7 8", NGINX_ID), ("", "")]
    # 确认时 7、8 已在 shutting down、随后退出；5 还要再被看到两次才退出。
    assert out.steps() == [*SWITCH, "ps", "ps", "ps"]
    assert "all nginx workers from before the reload have exited" in out.stdout


def test_workers_that_never_exit_are_logged_at_the_limit(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Edge(linger=-1),
        "edge_set_target api-b",
        "edge_wait_old_workers",
        env={"BILLING_EDGE_DRAIN_SECONDS": "1"},
    )
    assert out.rcs == [0, 0], out.stdout
    assert re.search(r"WARNING: .*after 1s .*still running \(pids 7 8\); continuing", out.stdout)
    assert out.drains[-1] == ("", "")
    assert "recreate" not in out.steps()


@pytest.mark.parametrize(
    ("edge", "pids", "container"),
    [
        (Edge(), "7 8", "nginx-older"),
        (Edge(nginx="exited"), "7 8", NGINX_ID),
        (Edge(nginx="missing"), "7 8", NGINX_ID),
    ],
    ids=["replaced", "stopped", "removed"],
)
def test_a_replaced_or_stopped_nginx_has_no_old_workers(
    tmp_path: Path, edge: Edge, pids: str, container: str
) -> None:
    out = run(
        tmp_path,
        edge,
        f'EDGE_DRAIN_PIDS="{pids}"',
        f'EDGE_DRAIN_CONTAINER="{container}"',
        "edge_wait_old_workers",
        env={"BILLING_EDGE_DRAIN_SECONDS": "30"},
    )
    assert out.rc == 0, out.stdout
    assert out.steps() == []
    assert out.drains == [("", "")]


def test_nothing_recorded_means_nothing_to_wait_for(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(), "edge_wait_old_workers")
    assert out.rc == 0
    assert out.calls == []


def test_a_failed_switch_hands_over_no_workers(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(reloads=("rejected",)), "edge_set_target api", "edge_wait_old_workers")
    assert out.rcs == [1, 0]
    assert "no nginx workers from before the last reload" in out.stdout


# --------------------------------------------------------------------------
# §7「取消固定前核对别名」
# --------------------------------------------------------------------------


def test_the_alias_check_passes_with_exactly_both_apis(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(), "edge_check_alias")
    assert out.rc == 0, out.stdout
    assert out.steps() == ["nslookup"]
    assert f"api {API_IP} and api-b {API_B_IP} on billing_default" in out.stdout


ON_ANOTHER_NETWORK = "10.9.0.3"


@pytest.mark.parametrize(
    "alias",
    [
        (API_IP,),
        (API_IP, API_B_IP, "10.201.0.9"),
        (API_IP, "10.201.0.9"),
        (ON_ANOTHER_NETWORK, API_B_IP),
        (API_IP, API_IP),
        (),
    ],
    ids=["one", "three", "wrong", "other-network", "duplicate", "nxdomain"],
)
def test_a_wrong_alias_keeps_the_pin(tmp_path: Path, alias: tuple[str, ...]) -> None:
    nets = dict(NETS)
    nets["api"] = (f"billing_default {API_IP}", f"other {ON_ANOTHER_NETWORK}")
    edge = Edge(live="api-b", disk=pinned("api-b"), alias=alias, nets=nets)
    out = run(tmp_path, edge, "edge_unpin api-b")
    assert out.rc == 1, out.stdout
    assert out.steps() == ["nslookup"]
    assert out.disk() == pinned("api-b")
    assert "keeping the pinned target" in out.stdout
    assert "traffic stays on api-b only" in out.stdout


@pytest.mark.parametrize(
    "edge",
    [
        Edge(api_b="exited"),
        Edge(api="missing"),
        Edge(nets={**NETS, "api-b": ("other 10.9.0.4",)}),
        Edge(
            nets={
                **NETS,
                "api": (f"billing_default {API_IP}", "proxy_net 172.19.0.7"),
                "api-b": (f"billing_default {API_B_IP}", "proxy_net 172.19.0.8"),
            }
        ),
    ],
    ids=["api-b-stopped", "no-api", "no-shared-network", "two-shared-networks"],
)
def test_the_alias_check_needs_exactly_one_shared_network(tmp_path: Path, edge: Edge) -> None:
    out = run(tmp_path, edge, "edge_check_alias")
    assert out.rc == 1, out.stdout
    assert out.steps() == []


def test_unpinning_after_the_alias_check_removes_the_file(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(live="api-b", disk=pinned("api-b")), "edge_unpin api-b")
    assert out.rc == 0, out.stdout
    assert out.steps() == ["nslookup", *SWITCH]
    assert out.disk() is None
    assert out.live() == "both"


@pytest.mark.parametrize("target", ["api", "both"])
def test_writing_the_target_never_reloads(tmp_path: Path, target: str) -> None:
    """马上要拉起或重建 nginx 时用：它启动就读到固定指向（设计 §2.8「边缘 nginx 停着」）。"""
    edge = Edge(nginx="exited", disk=pinned("api-b"))
    out = run(tmp_path, edge, f"edge_write_target {target}")
    assert out.rc == 0, out.stdout
    assert out.steps() == []
    assert out.disk() == (None if target == "both" else pinned(target))


def test_unpinning_that_cannot_be_rolled_back_leaves_the_pinned_api(tmp_path: Path) -> None:
    edge = Edge(live="api-b", disk=pinned("api-b"), reloads=("half", "rejected"))
    out = run(tmp_path, edge, "edge_unpin api-b")
    assert out.rc == 2, out.stdout
    assert out.disk() == pinned("api-b")


# --------------------------------------------------------------------------
# §2.5「nginx 配置改了但不能 reload」：放行与不放行
# --------------------------------------------------------------------------


def test_a_working_reload_does_not_recreate_nginx(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(), "edge_update_config api", allow=True)
    assert out.rc == 0, out.stdout
    assert out.steps() == SWITCH


@pytest.mark.parametrize(
    ("reloads", "rc"),
    [(("rejected",), 1), (("fail",), 1), (("half", "rejected"), 2)],
    ids=["rejected", "reload-failed", "unknown"],
)
def test_a_merge_deploy_does_not_recreate_nginx(
    tmp_path: Path, reloads: tuple[str, ...], rc: int
) -> None:
    out = run(tmp_path, Edge(reloads=reloads), "edge_update_config api")
    assert out.rc == rc, out.stdout
    assert "recreate" not in out.steps()
    assert "trigger the Deploy workflow manually" in out.stdout


def test_a_failing_nginx_test_is_not_recreated_even_when_allowed(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(tests=("fail",)), "edge_update_config api", allow=True)
    assert out.rc == 3, out.stdout
    assert out.changes() == ["test"]
    assert out.runtime_files() == []


@pytest.mark.parametrize(
    "reloads",
    [("rejected", "rejected"), ("fail", "fail"), ("half", "rejected")],
    ids=["rejected", "reload-failed", "unknown"],
)
def test_a_manual_deploy_recreates_nginx_and_confirms(
    tmp_path: Path, reloads: tuple[str, ...]
) -> None:
    """新容器的 PID 与旧的相同（7、8）；按编号变了、健康、/nginx-target 确认，不比较 PID。"""
    out = run(
        tmp_path,
        Edge(reloads=reloads),
        "edge_update_config api",
        allow=True,
        env={"HEALTH_TIMEOUT_SECONDS": "30"},
    )
    assert out.rc == 0, out.stdout
    assert out.changes() == ["test", "reload", "test", "reload", "recreate"]
    # 重建之前文件已重新写成要的指向（指向不明时也一样）。
    assert out.nginx_log[-1] == "recreate api"
    assert out.steps()[-1] == "target"
    assert out.disk() == pinned("api")
    assert out.live() == "api"
    assert "WARNING" in out.stdout
    assert out.drains == [("", "")]
    containers = (out.state / "containers").read_text(encoding="utf-8")
    assert "nginx-recreated billing_nginx running healthy" in containers


def test_the_recreated_nginx_is_waited_for_until_healthy(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Edge(reloads=("rejected", "rejected"), recreate_heal=3),
        "edge_update_config api-b",
        allow=True,
        env={"HEALTH_TIMEOUT_SECONDS": "30"},
    )
    assert out.rc == 0, out.stdout
    assert (
        "waiting for the recreated billing_nginx to become healthy (running starting)" in out.stdout
    )


@pytest.mark.parametrize(
    ("edge", "message"),
    [
        (
            Edge(reloads=("rejected", "rejected"), flags=("recreate_fail",)),
            "recreating billing_nginx failed",
        ),
        (
            Edge(reloads=("rejected", "rejected"), flags=("recreate_same_id",)),
            "still the old container after 1s",
        ),
        (
            Edge(reloads=("rejected", "rejected"), recreate_health="unhealthy"),
            "did not become healthy within 1s",
        ),
        (
            Edge(reloads=("rejected", "rejected"), flags=("recreate_no_endpoint",)),
            "does not send traffic to api",
        ),
    ],
    ids=["up-fails", "same-container", "unhealthy", "wrong-target"],
)
def test_a_recreated_nginx_that_is_still_wrong_fails(
    tmp_path: Path, edge: Edge, message: str
) -> None:
    out = run(tmp_path, edge, "edge_update_config api", allow=True)
    assert out.rc == 2, out.stdout
    assert out.changes()[-1] == "recreate"
    assert message in out.stdout
    assert out.disk() == pinned("api")


def test_the_health_wait_falls_back_to_the_deploy_variable(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Edge(reloads=("rejected", "rejected"), recreate_health="unhealthy"),
        "edge_update_config api",
        allow=True,
        env={"BILLING_HEALTH_TIMEOUT_SECONDS": "1"},
        drop=("HEALTH_TIMEOUT_SECONDS",),
    )
    assert out.rc == 2, out.stdout
    assert "did not become healthy within 1s" in out.stdout


def test_only_one_means_allowed(tmp_path: Path) -> None:
    out = run(
        tmp_path,
        Edge(reloads=("rejected",)),
        "edge_update_config api",
        env={"BILLING_ALLOW_OUTAGE": "true"},
    )
    assert out.rc == 1, out.stdout
    assert "recreate" not in out.steps()


def test_updating_while_nginx_is_stopped_only_writes_the_file(tmp_path: Path) -> None:
    out = run(tmp_path, Edge(nginx="exited"), "edge_update_config api-b", allow=True)
    assert out.rc == 0, out.stdout
    assert out.steps() == []
    assert out.disk() == pinned("api-b")
