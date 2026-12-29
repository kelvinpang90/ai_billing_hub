"""部署时的数据库、缓存、边缘代理与项目网络（docs/design/ZERO-DOWNTIME-DEPLOY.md v11
§2.4 第 3～5 步、§2.5、§2.8、§7；AIH-TASK-288）。

真的执行 `deploy/lib/infra.sh` 里的函数（写法同 test_deploy.py 的 run_start_database）：假 docker
按一份容器清单回答 `ps`、`inspect`、`network ls`，按 compose 的规则改它（`up`、`stop`、`rm`），
并记下每一次调用，用例按顺序断言。等健康的间隔与上限经环境变量改短。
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
LIB = REPO_ROOT / "deploy" / "lib" / "infra.sh"

PROJECT = "billing"
NETWORK = f"{PROJECT}_default"
# 接入后的服务清单（AIH-TASK-292 给 compose 加上 api-b）。
SERVICES = (
    "mysql",
    "redis",
    "api",
    "api-b",
    "celery-worker",
    "celery-beat",
    "frontend",
    "billing_nginx",
)
APIS = ("api", "api-b")
PROTECTED = ("mysql", "billing_nginx", *APIS)

# §2.5 预演的实测原文（compose 5.8.0 与 5.4.0，退出码都是 0）。
DRY_RUN_UNCHANGED = f" Container {PROJECT}-redis-1  Running\n"
DRY_RUN_CHANGED = {
    "5.8.0": (
        f'level=warning msg="network \\"{NETWORK}\\" config has changed but it is still used by '
        'api, mysql, outside the current service selection: not recreated"\n'
    ),
    "5.4.0": (
        f" Network {NETWORK}  Removing\n"
        f" Network {NETWORK}  Removed\n"
        f" Network {NETWORK}  Creating\n"
        f" Network {NETWORK}  Created\n"
    ),
}

# 状态目录：
#   containers   每行「名字 项目 服务 一次性 状态 健康 哈希」，`-` 表示没有（标签、探针）
#   newhash/<服务>   `compose config --hash` 算出的新值；没有文件时算不出来
#   network      本栈默认网络的名字；文件不存在表示网络不存在
#   net_changed  存在时表示网络定义变了，预演输出 dryrun_changed 的内容
#   heal/<名字>  还要被 inspect 几次才变成 running healthy
#   health_after/<服务>  up 之后的健康（默认 healthy）
#   其余是失败开关：fail_ps fail_inspect fail_network_ls fail_hash dryrun_fail
#   fail_stop fail_rm up_fail_<服务> net_broken（新网络建不出来）still_changed（换完仍说变了）
FAKE_DOCKER = r"""#!/usr/bin/env bash
S="$FAKE_STATE"
C="$S/containers"
printf '%s\n' "$*" >> "$S/calls"

set_container() {  # 名字 状态 健康 哈希（空串表示不改）
    awk -v n="$1" -v st="$2" -v he="$3" -v ha="$4" '
        $1 == n { if (st != "") $5 = st; if (he != "") $6 = he; if (ha != "") $7 = ha }
        { print }' "$C" > "$C.new" && mv "$C.new" "$C"
}

new_hash() { cat "$S/newhash/$1" 2>/dev/null || echo "-"; }

if [ "$1" = "compose" ]; then
    shift
    verb="$1"
    shift
    case "$verb" in
        config)
            case "${1:-}" in
                --no-interpolate)
                    printf 'name: %s\nservices:\n  redis:\n    image: redis\n' "$FAKE_PROJECT"
                    exit 0 ;;
                --services)
                    printf '%s\n' $FAKE_SERVICES
                    exit 0 ;;
                --hash)
                    [ -e "$S/fail_hash" ] && { echo "boom" >&2; exit 1; }
                    [ -f "$S/newhash/$2" ] || { echo "no such service: $2" >&2; exit 1; }
                    printf '%s %s\n' "$2" "$(cat "$S/newhash/$2")"
                    exit 0 ;;
            esac
            echo "unexpected compose config: $*" >&2
            exit 2 ;;
        up)
            dry=""
            svc=""
            for a in "$@"; do
                case "$a" in
                    --dry-run) dry=1 ;;
                    -*) ;;
                    *) svc="$a" ;;
                esac
            done
            if [ -n "$dry" ]; then
                if [ -e "$S/dryrun_fail" ]; then
                    echo "Error response from daemon: dry run failed" >&2
                    exit 1
                fi
                if [ -e "$S/net_changed" ]; then
                    cat "$S/dryrun_changed" >&2
                else
                    printf ' Container %s-redis-1  Running\n' "$FAKE_PROJECT" >&2
                fi
                exit 0
            fi
            [ -n "$svc" ] || { echo "up without a service name" >&2; exit 2; }
            if [ -s "$S/network" ] && [ -e "$S/net_changed" ]; then
                others="$(awk -v s="$svc" '$3 != s' "$C")"
                if [ -n "$others" ]; then
                    # 5.8.0：网络还被别的容器用着，只警告、不换
                    cat "$S/dryrun_changed" >&2
                else
                    rm -f "$S/network"
                fi
            fi
            if [ ! -s "$S/network" ]; then
                if [ -e "$S/net_broken" ]; then
                    msg="Error response from daemon: invalid pool request"
                    echo "$msg: Pool overlaps with other one on this address space" >&2
                    exit 1
                fi
                printf '%s\n' "$FAKE_PROJECT"_default > "$S/network"
                [ -e "$S/still_changed" ] || rm -f "$S/net_changed"
            fi
            if [ -e "$S/up_fail_$svc" ]; then
                echo "Error: $svc failed to start" >&2
                exit 1
            fi
            health="$(cat "$S/health_after/$svc" 2>/dev/null || echo healthy)"
            name="$(awk -v p="$FAKE_PROJECT" -v s="$svc" \
                '$2 == p && $3 == s && $4 == "False" { print $1; exit }' "$C")"
            if [ -n "$name" ]; then
                set_container "$name" running "$health" "$(new_hash "$svc")"
            else
                printf '%s-%s-1 %s %s False running %s %s\n' "$FAKE_PROJECT" "$svc" \
                    "$FAKE_PROJECT" "$svc" "$health" "$(new_hash "$svc")" >> "$C"
            fi
            echo " Container $FAKE_PROJECT-$svc-1  Started" >&2
            exit 0 ;;
        stop)
            [ -e "$S/fail_stop" ] && { echo "boom" >&2; exit 1; }
            [ $# -eq 0 ] || { echo "stop with arguments" >&2; exit 2; }
            awk -v p="$FAKE_PROJECT" \
                '$2 == p && $4 == "False" { $5 = "exited"; $6 = "-" } { print }' \
                "$C" > "$C.new" && mv "$C.new" "$C"
            exit 0 ;;
        rm)
            [ -e "$S/fail_rm" ] && { echo "boom" >&2; exit 1; }
            [ "$*" = "-f" ] || { echo "unexpected rm: $*" >&2; exit 2; }
            awk -v p="$FAKE_PROJECT" '!($2 == p && $4 == "False" && $5 == "exited")' \
                "$C" > "$C.new" && mv "$C.new" "$C"
            exit 0 ;;
    esac
    echo "unexpected compose call: $verb $*" >&2
    exit 2
fi

case "$1" in
    ps)
        [ -e "$S/fail_ps" ] && { echo boom >&2; exit 1; }
        shift
        project="" service="" oneoff="" network=""
        while [ $# -gt 0 ]; do
            case "$1" in
                -a|--no-trunc) shift ;;
                --format) shift 2 ;;
                --filter)
                    case "$2" in
                        label=com.docker.compose.project=*) project="${2#*project=}" ;;
                        label=com.docker.compose.service=*) service="${2#*service=}" ;;
                        label=com.docker.compose.oneoff=*) oneoff="${2#*oneoff=}" ;;
                        network=*) network="${2#network=}" ;;
                        *) echo "unexpected filter: $2" >&2; exit 2 ;;
                    esac
                    shift 2 ;;
                *) echo "unexpected ps argument: $1" >&2; exit 2 ;;
            esac
        done
        if [ -n "$network" ]; then
            [ "$(cat "$S/network" 2>/dev/null)" = "$network" ] || exit 0
            awk '{ for (i = 2; i <= 4; i++) if ($i == "-") $i = ""
                   print $1 "|" $2 "|" $3 "|" $4 }' "$C"
            exit 0
        fi
        if [ -z "$project" ] || [ -z "$service" ] || [ -z "$oneoff" ]; then
            echo "ps without the label filters" >&2
            exit 2
        fi
        awk -v p="$project" -v s="$service" -v o="$oneoff" \
            '$2 == p && $3 == s && $4 == o { print $1 }' "$C"
        exit 0 ;;
    inspect)
        [ -e "$S/fail_inspect" ] && { echo boom >&2; exit 1; }
        id="${!#}"
        line="$(awk -v n="$id" '$1 == n' "$C")"
        [ -n "$line" ] || { echo "No such object: $id" >&2; exit 1; }
        if [ -f "$S/heal/$id" ]; then
            left="$(cat "$S/heal/$id")"
            if [ "$left" -le 0 ]; then
                rm -f "$S/heal/$id"
                set_container "$id" running healthy ""
                line="$(awk -v n="$id" '$1 == n' "$C")"
            else
                echo $(( left - 1 )) > "$S/heal/$id"
            fi
        fi
        read -r _ _ _ _ status health hash <<< "$line"
        [ "$hash" != "-" ] || hash=""
        printf '%s %s %s\n' "$status" "$health" "$hash"
        exit 0 ;;
    network)
        [ "$2" = "ls" ] || { echo "unexpected network call: $*" >&2; exit 2; }
        [ -e "$S/fail_network_ls" ] && { echo boom >&2; exit 1; }
        want_project="label=com.docker.compose.project=$FAKE_PROJECT"
        want_network="label=com.docker.compose.network=default"
        case "$*" in *"$want_project"*"$want_network"*) ;; *) exit 0 ;; esac
        cat "$S/network" 2>/dev/null
        exit 0 ;;
esac
echo "unexpected docker call: $*" >&2
exit 2
"""

# ⚠️ 先 `cd` 再用 `$PWD` 拼 PATH（与 test_deploy.py 同一条）：Windows 上 tmp_path 是 `C:/...`，
# 盘符后的冒号会把 PATH 切开。runner 和 deploy.sh 一样开着 `set -euo pipefail`。
RUNNER = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
shift
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
log() { printf 'LOG %s\\n' "$*"; }
COMPOSE="docker compose"
source "$PWD/infra.sh"
rc=0
"$@" || rc=$?
echo "RC=$rc"
"""

# §2.4 第 3～5 步里本任务那几条，按接入后的顺序串起来；任何一步不通过就停。
DEPLOY_STEPS = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
log() { printf 'LOG %s\\n' "$*"; }
COMPOSE="docker compose"
source "$PWD/infra.sh"
rc=0
infra_check_outage || rc=$?
[ "$rc" -eq 0 ] || { echo "STOPPED outage $rc"; exit 0; }
rc=0
infra_check_network || rc=$?
case "$rc" in
    0) replace=0 ;;
    2) replace=1 ;;
    *) echo "STOPPED network $rc"; exit 0 ;;
esac
rc=0
infra_start_redis "$replace" || rc=$?
[ "$rc" -eq 0 ] || { echo "STOPPED redis $rc"; exit 0; }
rc=0
infra_ensure_mysql || rc=$?
[ "$rc" -eq 0 ] || { echo "STOPPED mysql $rc"; exit 0; }
rc=0
infra_ensure_edge_nginx || rc=$?
[ "$rc" -eq 0 ] || { echo "STOPPED nginx $rc"; exit 0; }
echo "ALL DONE"
"""

SOURCE_ONLY_RUNNER = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
export PATH="$PWD/bin:$PATH"
compgen -v | sort > vars_before
set -o > options_before
shopt > shopt_before
source "$PWD/infra.sh" > sourced_output
compgen -v | sort > vars_after
set -o > options_after
shopt > shopt_after
compgen -A function | sort > functions_after
"""


def old_hash(service: str) -> str:
    return f"h1-{service}"


def new_hash(service: str) -> str:
    return f"h2-{service}"


@dataclass
class Box:
    service: str
    status: str = "running"
    health: str = "healthy"
    hash: str | None = None  # None：与新定义相同
    project: str = PROJECT
    oneoff: str = "False"
    name: str = ""

    def line(self, changed: set[str]) -> str:
        name = self.name or f"{self.project}-{self.service}-1"
        if self.hash is not None:
            config_hash = self.hash
        elif self.service in changed:
            config_hash = old_hash(self.service)
        else:
            config_hash = new_hash(self.service)
        fields = (
            name,
            self.project,
            self.service,
            self.oneoff,
            self.status,
            self.health,
            config_hash,
        )
        return " ".join(fields)


def stack(**overrides: Box | None) -> list[Box]:
    """整栈都在运行、健康；按服务名覆盖，None 表示没有这个容器。"""
    boxes = []
    for service in SERVICES:
        box = overrides.get(service.replace("-", "_"), Box(service))
        if box is not None:
            boxes.append(box)
    return boxes


@dataclass
class Outcome:
    rc: int | None
    stdout: str
    stderr: str
    calls: list[str]
    containers: list[str]
    network: str | None
    state: Path
    start: list[Box] = field(default_factory=list)

    def status_of(self, service: str) -> str | None:
        for line in self.containers:
            words = line.split()
            if words[1] == PROJECT and words[2] == service and words[3] == "False":
                return words[4]
        return None


def write(path: Path, text: str) -> Path:
    # ⚠️ 一律 LF：Windows 上默认写成 CRLF，bash 读到的每一行都拖着 `\r`。
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def bash() -> str:
    found = shutil.which("bash")
    assert found is not None, "需要 bash（CI 是 ubuntu-latest，本地用 git-bash）"
    return found


def setup(
    tmp_path: Path,
    boxes: list[Box] | None = None,
    *,
    changed: tuple[str, ...] = (),
    network: bool = True,
    net_changed: str | None = None,
    flags: tuple[str, ...] = (),
    heal: dict[str, int] | None = None,
    health_after: dict[str, str] | None = None,
) -> Path:
    state = tmp_path / "state"
    (state / "bin").mkdir(parents=True)
    write(state / "infra.sh", LIB.read_text(encoding="utf-8"))
    write(state / "bin" / "docker", FAKE_DOCKER).chmod(0o755)
    write(state / "calls", "")
    boxes = stack() if boxes is None else boxes
    write(state / "containers", "".join(box.line(set(changed)) + "\n" for box in boxes))
    for service in SERVICES:
        write(state / "newhash" / service, new_hash(service) + "\n")
    if network:
        write(state / "network", NETWORK + "\n")
    if net_changed is not None:
        write(state / "net_changed", "")
        write(state / "dryrun_changed", DRY_RUN_CHANGED[net_changed])
    for flag in flags:
        write(state / flag, "")
    for name, count in (heal or {}).items():
        write(state / "heal" / name, f"{count}\n")
    for service, health in (health_after or {}).items():
        write(state / "health_after" / service, health + "\n")
    return state


def run_env(allow: bool, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "BILLING_ALLOW_OUTAGE",
            "HEALTH_TIMEOUT_SECONDS",
            "BILLING_HEALTH_TIMEOUT_SECONDS",
            "BILLING_INFRA_POLL_SECONDS",
            "COMPOSE",
            "BILLING_COMPOSE",
        )
    }
    env.update(
        FAKE_PROJECT=PROJECT,
        FAKE_SERVICES=" ".join(SERVICES),
        HEALTH_TIMEOUT_SECONDS="5",
        BILLING_INFRA_POLL_SECONDS="0",
    )
    if allow:
        env["BILLING_ALLOW_OUTAGE"] = "1"
    env.update(extra)
    return env


def collect(state: Path, done: subprocess.CompletedProcess[str], rc: int | None) -> Outcome:
    network_file = state / "network"
    return Outcome(
        rc,
        done.stdout,
        done.stderr,
        (state / "calls").read_text(encoding="utf-8").splitlines(),
        (state / "containers").read_text(encoding="utf-8").splitlines(),
        network_file.read_text(encoding="utf-8").strip() if network_file.exists() else None,
        state,
    )


def call(
    tmp_path: Path,
    function: str,
    *args: str,
    boxes: list[Box] | None = None,
    allow: bool = False,
    env: dict[str, str] | None = None,
    drop: tuple[str, ...] = (),
    **state_options,
) -> Outcome:
    state = setup(tmp_path, boxes, **state_options)
    runner = write(state / "run.sh", RUNNER)
    full_env = run_env(allow, **(env or {}))
    for name in drop:
        full_env.pop(name, None)
    done = subprocess.run(
        [bash(), str(runner), str(state), function, *args],
        env=full_env,
        capture_output=True,
        text=True,
    )
    found = re.search(r"^RC=(\d+)$", done.stdout, re.M)
    assert found is not None, done.stdout + done.stderr
    assert "unexpected" not in done.stderr, done.stderr
    outcome = collect(state, done, int(found.group(1)))
    outcome.start = stack() if boxes is None else boxes
    return outcome


# --------------------------------------------------------------------------
# 怎么认「改动命令」
# --------------------------------------------------------------------------

COMPOSE_MUTATING = {
    "up",
    "start",
    "restart",
    "stop",
    "rm",
    "down",
    "kill",
    "pause",
    "unpause",
    "create",
    "run",
}
READ_ONLY_DOCKER = {"ps", "inspect"}


def mutations(calls: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    """返回 (调用, 对象)。对象为空元组表示整栈。"""
    found = []
    for line in calls:
        words = line.split()
        if words[0] == "compose":
            if words[1] == "config" or "--dry-run" in words:
                continue
            assert words[1] in COMPOSE_MUTATING, line
            targets = tuple(w for w in words[2:] if not w.startswith("-"))
            found.append((line, targets))
            continue
        if words[0] in READ_ONLY_DOCKER or words[:2] == ["network", "ls"]:
            continue
        raise AssertionError(f"docker 的改动命令不该出现：{line}")
    return found


def assert_read_only(outcome: Outcome) -> None:
    assert mutations(outcome.calls) == [], outcome.calls


def ups(outcome: Outcome) -> list[str]:
    return [line for line, _ in mutations(outcome.calls) if line.startswith("compose up ")]


def running_at_start(boxes: list[Box]) -> set[str]:
    return {
        box.service
        for box in boxes
        if box.project == PROJECT
        and box.oneoff == "False"
        and box.status in ("running", "paused")
        and box.service in PROTECTED
    }


def assert_running_untouched(outcome: Outcome) -> None:
    """没有一条改动命令以开始时在运行的 mysql、billing_nginx 或接口为对象（整栈命令也算）。"""
    protected = running_at_start(outcome.start)
    for line, targets in mutations(outcome.calls):
        hit = protected if not targets else protected & set(targets)
        assert not hit, f"{line} 动了运行中的 {sorted(hit)}"


# --------------------------------------------------------------------------
# 被 source 时没有副作用；不调用 exit
# --------------------------------------------------------------------------


def test_sourcing_the_library_only_defines_functions(tmp_path: Path) -> None:
    state = setup(tmp_path)
    runner = write(state / "run.sh", SOURCE_ONLY_RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)], env=run_env(False), capture_output=True, text=True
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
    for name in (
        "infra_check_outage",
        "infra_check_network",
        "infra_start_redis",
        "infra_ensure_mysql",
        "infra_ensure_edge_nginx",
    ):
        assert name in functions
    assert read("calls") == ""


def code_lines() -> list[str]:
    return [
        line
        for line in LIB.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_the_library_never_exits() -> None:
    assert not re.search(r"\bexit\b", "\n".join(code_lines()))


def test_the_library_never_downs_or_removes_volumes() -> None:
    code = "\n".join(code_lines())
    assert not re.search(r"\$compose\s+down\b", code)
    assert re.search(r"\$compose rm -f;", code)
    assert not re.search(r"\$compose\s+rm\b[^\n]*\s-v\b", code)
    assert not re.search(r"--volumes\b", code)
    # 所有真跑的 up 都带 --no-deps 与 --no-build，且都点了名。
    for line in code_lines():
        if re.search(r"\$compose up\b", line):
            assert "--no-deps" in line and "--no-build" in line, line


def test_the_header_documents_every_public_function_and_variable() -> None:
    text = LIB.read_text(encoding="utf-8")
    header = text[: text.index("_infra_compose() {")]
    for name in re.findall(r"^(infra_\w+)\(\) \{", text, re.M):
        assert name in header, name
    for variable in (
        "COMPOSE",
        "BILLING_ALLOW_OUTAGE",
        "HEALTH_TIMEOUT_SECONDS",
        "BILLING_HEALTH_TIMEOUT_SECONDS",
        "BILLING_INFRA_POLL_SECONDS",
    ):
        assert variable in header, variable
    for code in ("返回 0", "返回 1", "返回 2", "返回 3"):
        assert code in header, code


# --------------------------------------------------------------------------
# §2.4 第 3 步：中断检查
# --------------------------------------------------------------------------


def test_unchanged_definitions_pass_with_read_only_commands(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_outage")
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert outcome.calls == [
        "compose config --no-interpolate",
        "ps -a --no-trunc --filter label=com.docker.compose.project=billing"
        " --filter label=com.docker.compose.service=mysql"
        " --filter label=com.docker.compose.oneoff=False --format {{.ID}}",
        outcome.calls[2],
        "compose config --hash mysql",
        outcome.calls[4],
        outcome.calls[5],
        "compose config --hash billing_nginx",
    ]
    assert outcome.calls[2].startswith("inspect ") and outcome.calls[2].endswith(" billing-mysql-1")
    assert "label=com.docker.compose.service=billing_nginx" in outcome.calls[4]
    assert outcome.calls[5].endswith(" billing-billing_nginx-1")


@pytest.mark.parametrize("service", ["mysql", "billing_nginx"])
def test_a_changed_definition_is_refused_on_a_merge(tmp_path: Path, service: str) -> None:
    outcome = call(tmp_path, "infra_check_outage", changed=(service,))
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    refusal = [line for line in outcome.stdout.splitlines() if "Refusing to deploy" in line]
    assert len(refusal) == 1
    assert f"recreates the running {service}" in refusal[0]
    assert "trigger the Deploy workflow manually" in refusal[0]
    other = "mysql" if service == "billing_nginx" else "billing_nginx"
    assert f"running {other}" not in refusal[0]


@pytest.mark.parametrize("service", ["mysql", "billing_nginx"])
def test_a_changed_definition_is_allowed_with_a_warning(tmp_path: Path, service: str) -> None:
    outcome = call(tmp_path, "infra_check_outage", changed=(service,), allow=True)
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert re.search(rf"WARNING: .*running {service} will be recreated", outcome.stdout)


def test_both_changed_are_named_together(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_outage", changed=("mysql", "billing_nginx"))
    assert outcome.rc == 1
    assert "the definition of mysql billing_nginx changed" in outcome.stdout


def test_a_paused_container_counts_as_running(tmp_path: Path) -> None:
    boxes = stack(mysql=Box("mysql", status="paused"))
    outcome = call(tmp_path, "infra_check_outage", boxes=boxes, changed=("mysql",))
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)


@pytest.mark.parametrize("status", ["exited", "created", "dead", "restarting", "missing"])
@pytest.mark.parametrize("service", ["mysql", "billing_nginx"])
def test_a_container_that_is_not_running_is_not_a_change(
    tmp_path: Path, service: str, status: str
) -> None:
    box = None if status == "missing" else Box(service, status=status, health="-")
    boxes = stack(**{service: box})
    outcome = call(tmp_path, "infra_check_outage", boxes=boxes, changed=(service,))
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert f"config --hash {service}" not in "\n".join(outcome.calls)


@pytest.mark.parametrize("service", ["mysql", "billing_nginx"])
def test_a_missing_hash_label_counts_as_changed(tmp_path: Path, service: str) -> None:
    boxes = stack(**{service: Box(service, hash="-")})
    outcome = call(tmp_path, "infra_check_outage", boxes=boxes)
    assert outcome.rc == 1, outcome.stdout
    assert "no com.docker.compose.config-hash label" in outcome.stdout
    assert_read_only(outcome)


def test_a_new_hash_that_cannot_be_computed_counts_as_changed(tmp_path: Path) -> None:
    refused = call(tmp_path / "a", "infra_check_outage", flags=("fail_hash",))
    assert refused.rc == 1, refused.stdout
    assert "could not compute its new config hash" in refused.stdout
    allowed = call(tmp_path / "b", "infra_check_outage", flags=("fail_hash",), allow=True)
    assert allowed.rc == 0
    assert "WARNING" in allowed.stdout


def test_a_container_that_cannot_be_inspected_counts_as_changed(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_outage", flags=("fail_inspect",))
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)


def test_only_one_means_allowed(tmp_path: Path) -> None:
    outcome = call(
        tmp_path, "infra_check_outage", changed=("mysql",), env={"BILLING_ALLOW_OUTAGE": "true"}
    )
    assert outcome.rc == 1


def test_one_off_containers_are_not_the_service(tmp_path: Path) -> None:
    """compose run 留下的 mysql 一次性容器不是 mysql 服务：只查 oneoff=False。"""
    boxes = [
        *stack(mysql=None),
        Box("mysql", oneoff="True", name="billing-mysql-run-1", hash="-"),
    ]
    outcome = call(tmp_path, "infra_check_outage", boxes=boxes)
    assert outcome.rc == 0, outcome.stdout


# --------------------------------------------------------------------------
# §2.5：网络定义变没变
# --------------------------------------------------------------------------

DRY_RUN_CALL = "compose up -d --dry-run --no-build --no-deps redis"


def test_an_unchanged_network_passes(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_network")
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert outcome.calls == [
        "compose config --no-interpolate",
        "network ls --filter label=com.docker.compose.project=billing"
        " --filter label=com.docker.compose.network=default --format {{.Name}}",
        DRY_RUN_CALL,
    ]


@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_a_changed_network_is_refused_on_a_merge(tmp_path: Path, version: str) -> None:
    outcome = call(tmp_path, "infra_check_network", net_changed=version)
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    assert "Refusing to deploy" in outcome.stdout
    assert "trigger the Deploy workflow manually" in outcome.stdout
    assert DRY_RUN_CALL in outcome.calls


@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_a_changed_network_is_replaced_when_allowed(tmp_path: Path, version: str) -> None:
    outcome = call(tmp_path, "infra_check_network", net_changed=version, allow=True)
    assert outcome.rc == 2, outcome.stdout
    assert_read_only(outcome)
    assert "WARNING" in outcome.stdout


def test_a_failing_dry_run_counts_as_changed(tmp_path: Path) -> None:
    refused = call(tmp_path / "a", "infra_check_network", flags=("dryrun_fail",))
    assert refused.rc == 1, refused.stdout
    assert "dry run failed" in refused.stdout
    assert_read_only(refused)
    allowed = call(tmp_path / "b", "infra_check_network", flags=("dryrun_fail",), allow=True)
    assert allowed.rc == 2


def test_a_missing_network_is_not_a_change(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_network", boxes=[], network=False)
    assert outcome.rc == 0, outcome.stdout
    assert DRY_RUN_CALL not in outcome.calls
    assert_read_only(outcome)


def test_a_network_list_that_fails_counts_as_changed(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_network", flags=("fail_network_ls",))
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)


@pytest.mark.parametrize(
    "overrides",
    [
        {"billing_nginx": None},
        {"billing_nginx": Box("billing_nginx", status="exited", health="-")},
        {"billing_nginx": Box("billing_nginx", status="paused")},
        {"billing_nginx": Box("billing_nginx", status="restarting", health="-")},
        {"api": None, "api_b": None},
        {
            "api": Box("api", status="restarting", health="-"),
            "api_b": Box("api-b", status="paused"),
        },
        {"api": Box("api", status="exited", health="-"), "api_b": None},
    ],
    ids=[
        "nginx-missing",
        "nginx-exited",
        "nginx-paused",
        "nginx-restarting",
        "no-apis",
        "apis-restarting-and-paused",
        "api-exited-no-api-b",
    ],
)
@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_when_ai_is_already_down_no_manual_deploy_is_needed(
    tmp_path: Path, version: str, overrides: dict[str, Box | None]
) -> None:
    outcome = call(tmp_path, "infra_check_network", boxes=stack(**overrides), net_changed=version)
    assert outcome.rc == 2, outcome.stdout
    assert "already down" in outcome.stdout
    assert_read_only(outcome)


@pytest.mark.parametrize(
    "overrides",
    [
        {"api": None},
        {"api_b": Box("api-b", status="restarting", health="-")},
        {"api": Box("api", health="unhealthy")},
    ],
    ids=["only-api-b", "only-api", "api-running-but-unhealthy"],
)
def test_one_api_running_still_needs_a_manual_deploy(
    tmp_path: Path, overrides: dict[str, Box | None]
) -> None:
    outcome = call(tmp_path, "infra_check_network", boxes=stack(**overrides), net_changed="5.8.0")
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)


def test_containers_that_cannot_be_inspected_do_not_count_as_down(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_check_network", net_changed="5.4.0", flags=("fail_inspect",))
    assert outcome.rc == 1, outcome.stdout


# --------------------------------------------------------------------------
# §2.5「放行时怎么换网络」与 §2.4 第 4 步前两条：Redis
# --------------------------------------------------------------------------

REDIS_UP = "compose up -d --no-build --no-deps redis"


def test_redis_without_a_network_change_touches_only_redis(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_start_redis")
    assert outcome.rc == 0, outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]
    assert DRY_RUN_CALL not in outcome.calls
    assert outcome.network == NETWORK


@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_replacing_the_network_stops_removes_then_starts_redis(
    tmp_path: Path, version: str
) -> None:
    outcome = call(tmp_path, "infra_start_redis", "1", net_changed=version, allow=True)
    assert outcome.rc == 0, outcome.stdout
    changes = [line for line, _ in mutations(outcome.calls)]
    assert changes == ["compose stop", "compose rm -f", REDIS_UP]
    order = [
        outcome.calls.index("compose config --services"),
        next(i for i, c in enumerate(outcome.calls) if f"--filter network={NETWORK}" in c),
        outcome.calls.index("compose stop"),
        outcome.calls.index("compose rm -f"),
        outcome.calls.index(REDIS_UP),
        len(outcome.calls) - 1 - outcome.calls[::-1].index(DRY_RUN_CALL),
    ]
    assert order == sorted(order), outcome.calls
    assert outcome.calls[-1] == DRY_RUN_CALL
    # 网络按新定义重建，只剩新的 redis；其余由后面各步逐个新建。
    assert not (outcome.state / "net_changed").exists()
    assert [line.split()[2] for line in outcome.containers] == ["redis"]
    assert outcome.status_of("redis") == "running"


def test_the_network_is_replaced_without_volumes_or_down(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_start_redis", "1", net_changed="5.8.0")
    assert outcome.rc == 0, outcome.stdout
    for line, _ in mutations(outcome.calls):
        words = line.split()
        assert words[1] != "down", line
        assert "-v" not in words and "--volumes" not in words, line


@pytest.mark.parametrize(
    "outsider",
    [
        Box("web", project="other", name="other-web-1"),
        Box("api", project="other", name="other-api-1"),
        Box("api", oneoff="True", name="billing-api-run-0123abcd", hash="-"),
        Box("mysql", oneoff="True", status="exited", health="-", name="billing-mysql-run-1"),
        Box("legacy", name="billing-legacy-1"),
        Box("-", project="-", oneoff="-", name="hand-started", hash="-", health="-"),
    ],
    ids=[
        "other-project",
        "same-service-name",
        "one-off",
        "stopped-one-off",
        "not-a-service",
        "no-labels",
    ],
)
def test_a_foreign_container_on_the_network_is_refused(tmp_path: Path, outsider: Box) -> None:
    boxes = [*stack(), outsider]
    outcome = call(tmp_path, "infra_start_redis", "1", boxes=boxes, net_changed="5.4.0", allow=True)
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    refusal = [line for line in outcome.stdout.splitlines() if "refusing to replace" in line]
    assert len(refusal) == 1
    assert outsider.name in refusal[0]
    for box in stack():
        assert f"{box.project}-{box.service}-1" not in refusal[0]
    assert (outcome.state / "net_changed").exists()


def test_a_legacy_api_b_not_in_the_compose_file_is_foreign(tmp_path: Path) -> None:
    """手动回滚到本设计之前的版本后留下的 api-b：服务清单里没有它。"""
    state_env = {"FAKE_SERVICES": " ".join(s for s in SERVICES if s != "api-b")}
    outcome = call(
        tmp_path, "infra_start_redis", "1", net_changed="5.8.0", allow=True, env=state_env
    )
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    assert "billing-api-b-1" in outcome.stdout


def test_still_changed_after_replacing_fails(tmp_path: Path) -> None:
    outcome = call(
        tmp_path, "infra_start_redis", "1", net_changed="5.4.0", flags=("still_changed",)
    )
    assert outcome.rc == 1, outcome.stdout
    assert outcome.calls[-1] == DRY_RUN_CALL
    assert "still says" in outcome.stdout
    # 只停与删过整栈、起过 redis，没有停别的东西或再动别的。
    assert [line for line, _ in mutations(outcome.calls)] == [
        "compose stop",
        "compose rm -f",
        REDIS_UP,
    ]


@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_a_new_network_that_cannot_be_created_has_its_own_code(
    tmp_path: Path, version: str
) -> None:
    outcome = call(tmp_path, "infra_start_redis", "1", net_changed=version, flags=("net_broken",))
    assert outcome.rc == 3, outcome.stdout
    assert outcome.network is None
    assert outcome.containers == []
    assert "trigger the Deploy workflow manually" in outcome.stdout
    assert "previous version" in outcome.stdout
    assert DRY_RUN_CALL not in outcome.calls


def test_no_network_at_the_start_that_cannot_be_created(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_start_redis", boxes=[], network=False, flags=("net_broken",))
    assert outcome.rc == 3, outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]


def test_no_network_at_the_start_is_created_by_redis(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_start_redis", boxes=[], network=False)
    assert outcome.rc == 0, outcome.stdout
    assert outcome.network == NETWORK
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]


def test_the_network_is_created_but_redis_does_not_start(tmp_path: Path) -> None:
    outcome = call(
        tmp_path, "infra_start_redis", "1", net_changed="5.8.0", flags=("up_fail_redis",)
    )
    assert outcome.rc == 1, outcome.stdout
    assert outcome.network == NETWORK
    assert [line for line, _ in mutations(outcome.calls)] == [
        "compose stop",
        "compose rm -f",
        REDIS_UP,
    ]


def test_redis_failing_without_a_network_change(tmp_path: Path) -> None:
    outcome = call(tmp_path, "infra_start_redis", flags=("up_fail_redis",))
    assert outcome.rc == 1, outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]
    assert_running_untouched(outcome)


def test_redis_that_never_becomes_healthy_fails(tmp_path: Path) -> None:
    outcome = call(
        tmp_path,
        "infra_start_redis",
        health_after={"redis": "unhealthy"},
        env={"HEALTH_TIMEOUT_SECONDS": "1", "BILLING_INFRA_POLL_SECONDS": "0.2"},
    )
    assert outcome.rc == 1, outcome.stdout
    assert "redis did not become healthy within 1s" in outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]


@pytest.mark.parametrize(
    ("flag", "expected"),
    [("fail_stop", ["compose stop"]), ("fail_rm", ["compose stop", "compose rm -f"])],
)
def test_stopping_or_removing_failing_stops_there(
    tmp_path: Path, flag: str, expected: list[str]
) -> None:
    outcome = call(tmp_path, "infra_start_redis", "1", net_changed="5.4.0", flags=(flag,))
    assert outcome.rc == 1, outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == expected


# --------------------------------------------------------------------------
# §2.4 第 4 步第三条、第 5 步第二条：MySQL 与边缘 nginx
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "changed", "stays"),
    [("running", (), 0), ("running", ("billing_nginx",), 1), ("exited", (), 1), ("paused", (), 1)],
)
def test_whether_the_edge_nginx_stays_is_read_only(
    tmp_path: Path, status: str, changed: tuple[str, ...], stays: int
) -> None:
    boxes = stack(billing_nginx=Box("billing_nginx", status=status))
    outcome = call(tmp_path, "infra_edge_nginx_stays", boxes=boxes, changed=changed)
    assert outcome.rc == stays, outcome.stdout
    assert_read_only(outcome)


@pytest.mark.parametrize(
    ("stopped", "down"),
    [((), 1), (("api",), 1), (("api", "api-b"), 0), (("billing_nginx",), 0), (("mysql",), 1)],
)
def test_ai_is_down_without_the_edge_or_without_any_api(
    tmp_path: Path, stopped: tuple[str, ...], down: int
) -> None:
    boxes = stack(**{name.replace("-", "_"): Box(name, status="exited") for name in stopped})
    outcome = call(tmp_path, "infra_ai_down", boxes=boxes)
    assert outcome.rc == down, outcome.stdout
    assert_read_only(outcome)


ENSURE = {"mysql": "infra_ensure_mysql", "billing_nginx": "infra_ensure_edge_nginx"}
BOTH = pytest.mark.parametrize("service", sorted(ENSURE))


def up_of(service: str) -> str:
    return f"compose up -d --no-build --no-deps {service}"


@BOTH
@pytest.mark.parametrize("allow", [False, True])
def test_running_healthy_and_unchanged_is_not_touched(
    tmp_path: Path, service: str, allow: bool
) -> None:
    outcome = call(tmp_path, ENSURE[service], allow=allow)
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert "not touching it" in outcome.stdout


@BOTH
@pytest.mark.parametrize("status", ["exited", "created", "dead", "missing"])
def test_stopped_or_missing_is_started(tmp_path: Path, service: str, status: str) -> None:
    box = None if status == "missing" else Box(service, status=status, health="-")
    outcome = call(tmp_path, ENSURE[service], boxes=stack(**{service: box}), changed=(service,))
    assert outcome.rc == 0, outcome.stdout
    assert ups(outcome) == [up_of(service)]
    assert len(mutations(outcome.calls)) == 1
    assert outcome.status_of(service) == "running"


@BOTH
def test_a_changed_definition_is_refused_without_doing_anything(
    tmp_path: Path, service: str
) -> None:
    outcome = call(tmp_path, ENSURE[service], changed=(service,))
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    assert "trigger the Deploy workflow manually" in outcome.stdout


@BOTH
def test_a_changed_definition_is_recreated_when_allowed(tmp_path: Path, service: str) -> None:
    outcome = call(tmp_path, ENSURE[service], changed=(service,), allow=True)
    assert outcome.rc == 0, outcome.stdout
    assert ups(outcome) == [up_of(service)]
    assert len(mutations(outcome.calls)) == 1
    assert "WARNING" in outcome.stdout
    assert (
        f"{PROJECT}-{service}-1 {PROJECT} {service} False running healthy {new_hash(service)}"
        in (outcome.containers)
    )


@BOTH
def test_a_missing_hash_label_is_a_change(tmp_path: Path, service: str) -> None:
    refused = call(
        tmp_path / "a", ENSURE[service], boxes=stack(**{service: Box(service, hash="-")})
    )
    assert refused.rc == 1, refused.stdout
    assert_read_only(refused)
    unknown = call(tmp_path / "b", ENSURE[service], flags=("fail_hash",))
    assert unknown.rc == 1, unknown.stdout
    assert_read_only(unknown)


@BOTH
def test_restarting_and_unchanged_is_waited_for(tmp_path: Path, service: str) -> None:
    box = Box(service, status="restarting", health="-")
    outcome = call(
        tmp_path, ENSURE[service], boxes=stack(**{service: box}), heal={f"billing-{service}-1": 2}
    )
    assert outcome.rc == 0, outcome.stdout
    assert_read_only(outcome)
    assert "waiting for it without touching it" in outcome.stdout


@BOTH
def test_restarting_that_never_recovers_is_not_restarted(tmp_path: Path, service: str) -> None:
    box = Box(service, status="restarting", health="-")
    outcome = call(
        tmp_path,
        ENSURE[service],
        boxes=stack(**{service: box}),
        env={"HEALTH_TIMEOUT_SECONDS": "1", "BILLING_INFRA_POLL_SECONDS": "0.2"},
    )
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    assert f"{service} did not become healthy within 1s" in outcome.stdout


@BOTH
@pytest.mark.parametrize("allow", [False, True])
def test_restarting_and_changed_is_recreated(tmp_path: Path, service: str, allow: bool) -> None:
    box = Box(service, status="restarting", health="-")
    outcome = call(
        tmp_path, ENSURE[service], boxes=stack(**{service: box}), changed=(service,), allow=allow
    )
    assert outcome.rc == 0, outcome.stdout
    assert ups(outcome) == [up_of(service)]


@BOTH
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_paused_is_left_for_a_human(
    tmp_path: Path, service: str, changed: bool, allow: bool
) -> None:
    box = Box(service, status="paused")
    outcome = call(
        tmp_path,
        ENSURE[service],
        boxes=stack(**{service: box}),
        changed=(service,) if changed else (),
        allow=allow,
    )
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)
    assert "paused" in outcome.stdout and "by hand" in outcome.stdout


@BOTH
def test_running_but_unhealthy_is_waited_for_not_restarted(tmp_path: Path, service: str) -> None:
    box = Box(service, health="starting")
    healed = call(
        tmp_path / "a",
        ENSURE[service],
        boxes=stack(**{service: box}),
        heal={f"billing-{service}-1": 2},
    )
    assert healed.rc == 0, healed.stdout
    assert_read_only(healed)

    never = call(
        tmp_path / "b",
        ENSURE[service],
        boxes=stack(**{service: Box(service, health="unhealthy")}),
        env={"HEALTH_TIMEOUT_SECONDS": "1", "BILLING_INFRA_POLL_SECONDS": "0.2"},
    )
    assert never.rc == 1, never.stdout
    assert_read_only(never)
    # 等的上限沿用 HEALTH_TIMEOUT_SECONDS，期间只查不动。
    assert len([c for c in never.calls if c.startswith("inspect ")]) >= 2


@BOTH
def test_the_wait_falls_back_to_the_deploy_variable(tmp_path: Path, service: str) -> None:
    """HEALTH_TIMEOUT_SECONDS 没设时取 deploy.sh 读的那个环境变量。"""
    outcome = call(
        tmp_path,
        ENSURE[service],
        boxes=stack(**{service: Box(service, health="unhealthy")}),
        env={"BILLING_HEALTH_TIMEOUT_SECONDS": "1", "BILLING_INFRA_POLL_SECONDS": "0.2"},
        drop=("HEALTH_TIMEOUT_SECONDS",),
    )
    assert outcome.rc == 1, outcome.stdout
    assert f"{service} did not become healthy within 1s" in outcome.stdout


@BOTH
def test_a_failing_up_fails(tmp_path: Path, service: str) -> None:
    box = Box(service, status="exited", health="-")
    outcome = call(
        tmp_path, ENSURE[service], boxes=stack(**{service: box}), flags=(f"up_fail_{service}",)
    )
    assert outcome.rc == 1, outcome.stdout
    assert ups(outcome) == [up_of(service)]


@BOTH
def test_started_but_never_healthy_fails(tmp_path: Path, service: str) -> None:
    outcome = call(
        tmp_path,
        ENSURE[service],
        boxes=stack(**{service: None}),
        health_after={service: "unhealthy"},
        env={"HEALTH_TIMEOUT_SECONDS": "1", "BILLING_INFRA_POLL_SECONDS": "0.2"},
    )
    assert outcome.rc == 1, outcome.stdout
    assert ups(outcome) == [up_of(service)]


@BOTH
def test_a_container_that_cannot_be_inspected_is_not_touched(tmp_path: Path, service: str) -> None:
    outcome = call(tmp_path, ENSURE[service], flags=("fail_inspect",), allow=True)
    assert outcome.rc == 1, outcome.stdout
    assert_read_only(outcome)


# --------------------------------------------------------------------------
# §7「中断检查」与「不碰运行中的 MySQL 与 nginx」：按接入后的顺序走第 3～5 步里这些函数
# --------------------------------------------------------------------------


@dataclass
class Start:
    boxes: list[Box]
    changed: tuple[str, ...] = ()
    net_changed: str | None = None
    network: bool = True


STARTS = {
    "normal": Start(stack()),
    "first-rollout-no-api-b": Start(stack(api_b=None)),
    "mysql-changed": Start(stack(), changed=("mysql",)),
    "nginx-changed": Start(stack(), changed=("billing_nginx",)),
    "both-changed": Start(stack(), changed=("mysql", "billing_nginx")),
    "redis-changed": Start(stack(), changed=("redis",)),
    "network-changed-5.8.0": Start(stack(), net_changed="5.8.0"),
    "network-changed-5.4.0": Start(stack(), net_changed="5.4.0"),
    "one-api-restarting-network-changed": Start(
        stack(api_b=Box("api-b", status="restarting", health="-")), net_changed="5.8.0"
    ),
    "api-unhealthy": Start(stack(api=Box("api", health="unhealthy"))),
    "mysql-stopped": Start(stack(mysql=Box("mysql", status="exited", health="-"))),
    "mysql-stopped-and-changed": Start(
        stack(mysql=Box("mysql", status="exited", health="-")), changed=("mysql",)
    ),
    "nginx-stopped": Start(stack(billing_nginx=Box("billing_nginx", status="exited", health="-"))),
    "mysql-paused": Start(stack(mysql=Box("mysql", status="paused"))),
    "nginx-hash-label-missing": Start(stack(billing_nginx=Box("billing_nginx", hash="-"))),
    "whole-stack-stopped": Start(
        [Box(s, status="exited", health="-") for s in SERVICES], changed=("mysql",)
    ),
    "new-host": Start([], network=False),
}


def run_steps(tmp_path: Path, start: Start, allow: bool) -> Outcome:
    state = setup(
        tmp_path,
        start.boxes,
        changed=start.changed,
        net_changed=start.net_changed,
        network=start.network,
    )
    runner = write(state / "steps.sh", DEPLOY_STEPS)
    done = subprocess.run(
        [bash(), str(runner), str(state)], env=run_env(allow), capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "unexpected" not in done.stderr, done.stderr
    outcome = collect(state, done, None)
    outcome.start = start.boxes
    return outcome


@pytest.mark.parametrize("name", sorted(STARTS))
def test_a_merge_deploy_never_touches_running_mysql_nginx_or_apis(
    tmp_path: Path, name: str
) -> None:
    outcome = run_steps(tmp_path, STARTS[name], allow=False)
    assert_running_untouched(outcome)


EXPECTED_MERGE = {
    "normal": "ALL DONE",
    "first-rollout-no-api-b": "ALL DONE",
    "mysql-changed": "STOPPED outage 1",
    "nginx-changed": "STOPPED outage 1",
    "both-changed": "STOPPED outage 1",
    "redis-changed": "ALL DONE",
    "network-changed-5.8.0": "STOPPED network 1",
    "network-changed-5.4.0": "STOPPED network 1",
    "one-api-restarting-network-changed": "STOPPED network 1",
    "api-unhealthy": "ALL DONE",
    "mysql-stopped": "ALL DONE",
    "mysql-stopped-and-changed": "ALL DONE",
    "nginx-stopped": "ALL DONE",
    "mysql-paused": "STOPPED mysql 1",
    "nginx-hash-label-missing": "STOPPED outage 1",
    "whole-stack-stopped": "ALL DONE",
    "new-host": "ALL DONE",
}


@pytest.mark.parametrize("name", sorted(STARTS))
def test_where_a_merge_deploy_stops(tmp_path: Path, name: str) -> None:
    outcome = run_steps(tmp_path, STARTS[name], allow=False)
    assert EXPECTED_MERGE[name] in outcome.stdout, outcome.stdout
    if EXPECTED_MERGE[name].startswith(("STOPPED outage", "STOPPED network")):
        # 在第 3 步被拦下：什么都没动。
        assert_read_only(outcome)


def test_a_merge_deploy_touches_only_redis_on_a_normal_stack(tmp_path: Path) -> None:
    outcome = run_steps(tmp_path, STARTS["normal"], allow=False)
    assert [line for line, _ in mutations(outcome.calls)] == [REDIS_UP]


@pytest.mark.parametrize("name", ["mysql-changed", "nginx-changed", "both-changed"])
def test_a_manual_deploy_recreates_only_what_changed(tmp_path: Path, name: str) -> None:
    start = STARTS[name]
    outcome = run_steps(tmp_path, start, allow=True)
    assert "ALL DONE" in outcome.stdout, outcome.stdout
    expected = [REDIS_UP] + [up_of(s) for s in ("mysql", "billing_nginx") if s in start.changed]
    assert [line for line, _ in mutations(outcome.calls)] == expected


@pytest.mark.parametrize("version", sorted(DRY_RUN_CHANGED))
def test_a_manual_deploy_replaces_the_network_then_starts_one_by_one(
    tmp_path: Path, version: str
) -> None:
    outcome = run_steps(tmp_path, STARTS[f"network-changed-{version}"], allow=True)
    assert "ALL DONE" in outcome.stdout, outcome.stdout
    assert [line for line, _ in mutations(outcome.calls)] == [
        "compose stop",
        "compose rm -f",
        REDIS_UP,
        up_of("mysql"),
        up_of("billing_nginx"),
    ]
    assert not (outcome.state / "net_changed").exists()


@pytest.mark.parametrize(
    "overrides",
    [
        {"billing_nginx": Box("billing_nginx", status="exited", health="-")},
        {"api": Box("api", status="exited", health="-"), "api_b": None},
    ],
    ids=["nginx-down", "apis-down"],
)
def test_a_merge_deploy_replaces_the_network_when_ai_is_already_down(
    tmp_path: Path, overrides: dict[str, Box | None]
) -> None:
    """唯一的例外：网络定义变了而 AI 本来就断着，照 §2.5 停整栈（含运行中的 mysql）。"""
    start = Start(stack(**overrides), net_changed="5.8.0")
    outcome = run_steps(tmp_path, start, allow=False)
    assert "ALL DONE" in outcome.stdout, outcome.stdout
    changes = [line for line, _ in mutations(outcome.calls)]
    assert changes[:3] == ["compose stop", "compose rm -f", REDIS_UP]
    assert up_of("mysql") in changes
    assert not (outcome.state / "net_changed").exists()
