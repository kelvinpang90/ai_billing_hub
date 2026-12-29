"""部署前的迁移兼容检查（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.6、§7；AIH-TASK-287）。

真的执行 `deploy/lib/migration_compat.sh` 的 `check_migration_compat`：临时 git 仓库造出
N-1、N、N+1 几个版本，假 docker 按项目与服务标签报出容器。git 经一个只记录、不改动的转发
脚本走真实的 git，用来断言检查只执行只读命令。

⚠️ 临时仓库自己设置提交身份，并用 `GIT_CONFIG_GLOBAL`、`GIT_CONFIG_NOSYSTEM` 挡住用户与系统的
git 配置：`core.quotepath`、`core.autocrlf` 这类设置会改变 git 的输出，用例就不再只取决于自己。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB = REPO_ROOT / "deploy" / "lib" / "migration_compat.sh"

PROJECT = "billing"
IMAGE_REPO = "ghcr.io/o/r"
MISSING_SHA = "0123456789abcdef0123456789abcdef01234567"

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Migration Compat Test",
    "GIT_AUTHOR_EMAIL": "migration-compat@example.invalid",
    "GIT_COMMITTER_NAME": "Migration Compat Test",
    "GIT_COMMITTER_EMAIL": "migration-compat@example.invalid",
    "GIT_TERMINAL_PROMPT": "0",
}

# 只认 `compose config` 与 `ps -a` 两种调用；其余一律当成意外、非零退出并记下来。
# ⚠️ 不带项目或服务过滤时一个容器都不报：查询漏了过滤条件，用例就会看到「没有容器」而放行，
# 在需要拒绝的场景里失败。
FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_STATE/docker_calls"
if [ "$1 $2" = "compose config" ]; then
    [ -e "$FAKE_STATE/fail_config" ] && { echo boom >&2; exit 1; }
    # 和真实的 compose 一样，第一行是项目名。这里的服务清单里没有 api-b。
    printf 'name: %s\nservices:\n  api:\n    image: x\n' "$FAKE_PROJECT"
    exit 0
fi
if [ "$1 $2" = "ps -a" ]; then
    [ -e "$FAKE_STATE/fail_ps" ] && { echo boom >&2; exit 1; }
    project=""
    service=""
    p_label="label=com.docker.compose.project="
    s_label="label=com.docker.compose.service="
    shift 2
    while [ $# -gt 0 ]; do
        case "$1" in
            --filter)
                case "$2" in
                    "$p_label"*) project="${2#"$p_label"}" ;;
                    "$s_label"*) service="${2#"$s_label"}" ;;
                    *) echo "unexpected filter: $2" >&2; exit 2 ;;
                esac
                shift 2
                ;;
            --format) shift 2 ;;
            --no-trunc) shift ;;
            *) echo "unexpected: $1" >&2; exit 2 ;;
        esac
    done
    # 每行：项目 服务 容器名 镜像 状态。`-a` 时不管状态都报。
    while read -r p s name image state; do
        [ -n "$p" ] || continue
        if [ "$p" = "$project" ] && [ "$s" = "$service" ]; then
            printf '%s %s\n' "$name" "$image"
        fi
    done < "$FAKE_STATE/containers"
    exit 0
fi
echo "unexpected docker call: $*" >&2
exit 2
"""

FAKE_GIT = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_STATE/git_calls"
exec "$REAL_GIT" "$@"
"""

# ⚠️ 先 `cd` 再用 `$PWD` 拼 PATH（与 test_deploy.py 同一条）：Windows 上 tmp_path 是 `C:/...`，
# 盘符后的冒号会把 PATH 切开。runner 开着 `set -euo pipefail`，和 deploy.sh 一样，
# 并且直接调用函数：返回非零时脚本在这里停下，哨兵打不出来。
RUNNER = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
REAL_GIT="$(command -v git)"
export REAL_GIT
export PATH="$PWD/bin:$PATH"
log() { printf 'LOG %s\\n' "$*"; }
source "$PWD/fn.sh"
cd "$2"
shift 2
check_migration_compat "$@"
echo "CHECK PASSED"
"""

SOURCE_ONLY_RUNNER = """#!/usr/bin/env bash
set -euo pipefail
cd "$1"
export FAKE_STATE="$PWD"
REAL_GIT="$(command -v git)"
export REAL_GIT
export PATH="$PWD/bin:$PATH"
compgen -v | sort > vars_before
set -o > options_before
shopt > shopt_before
source "$PWD/fn.sh" > sourced_output
compgen -v | sort > vars_after
set -o > options_after
shopt > shopt_after
compgen -A function | sort > functions_after
"""

READ_ONLY_GIT = {"cat-file", "ls-tree", "show", "merge-base"}


def migration(revision: str, body: str = "pass", declaration: str = "") -> str:
    return (
        f'"""{revision}."""\n\n'
        "from alembic import op\n\n"
        f'revision = "{revision}"\n'
        f"{declaration}\n\n"
        "def upgrade() -> None:\n"
        f"    {body}\n"
    )


class Repo:
    def __init__(self, root: Path) -> None:
        root.mkdir()
        self.root = root
        self.git("init", "-q")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=git_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, message: str, files: dict[str, str] | None = None) -> str:
        for rel, text in (files or {}).items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", message)
        return self.git("rev-parse", "HEAD")


def git_env() -> dict[str, str]:
    env = {**os.environ, **GIT_ENV}
    for leaked in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(leaked, None)
    return env


@dataclass
class History:
    """线性历史：base → N-1 → N（不再用旧列）→ N+1a（只加列）→ N+1b（删旧列）。

    N+1b 的 SAFE_AFTER 指向 N。
    """

    repo: Repo
    n_minus_1: str
    n: str
    n_plus_1_add: str
    n_plus_1_drop: str


DROP_MIGRATION = "alembic/versions/0003_drop_legacy.py"


@pytest.fixture
def history(tmp_path: Path) -> History:
    repo = Repo(tmp_path / "repo")
    repo.commit(
        "base",
        {
            "alembic/versions/0001_baseline.py": migration("0001"),
            "alembic/env.py": "# not a migration\n",
            "app/models.py": "legacy = True\n",
        },
    )
    n_minus_1 = repo.commit("N-1", {"app/feature.py": "feature = 1\n"})
    n = repo.commit("N: stop using legacy", {"app/models.py": "legacy = False\n"})
    n_plus_1_add = repo.commit(
        "N+1a: add a column",
        {"alembic/versions/0002_add_note.py": migration("0002", 'op.add_column("t", None)')},
    )
    n_plus_1_drop = repo.commit(
        "N+1b: drop legacy",
        {DROP_MIGRATION: migration("0003", 'op.drop_column("t", "legacy")', f'SAFE_AFTER = "{n}"')},
    )
    return History(repo, n_minus_1, n, n_plus_1_add, n_plus_1_drop)


@dataclass
class Outcome:
    returncode: int
    stdout: str
    stderr: str
    docker_calls: list[str]
    git_calls: list[str]

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and "CHECK PASSED" in self.stdout

    @property
    def refused(self) -> bool:
        return (
            self.returncode != 0
            and "CHECK PASSED" not in self.stdout
            and "refusing to deploy" in self.stdout
        )

    @property
    def problems(self) -> list[str]:
        """每个不满足的组合一行。"""
        return [line for line in self.stdout.splitlines() if " runs '" in line]


def container(service: str, name: str, version: str, state: str = "running") -> str:
    return f"{PROJECT} {service} {name} {IMAGE_REPO}:{version} {state}"


def write(path: Path, text: str) -> Path:
    # ⚠️ 一律 LF：Windows 上默认写成 CRLF，bash 读到的每一行都拖着 `\r`。
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def setup_state(tmp_path: Path, containers: list[str], fail: tuple[str, ...] = ()) -> Path:
    state = tmp_path / "state"
    (state / "bin").mkdir(parents=True)
    write(state / "fn.sh", LIB.read_text(encoding="utf-8"))
    write(state / "containers", "".join(f"{line}\n" for line in containers))
    write(state / "docker_calls", "")
    write(state / "git_calls", "")
    write(state / "bin" / "docker", FAKE_DOCKER).chmod(0o755)
    write(state / "bin" / "git", FAKE_GIT).chmod(0o755)
    for flag in fail:
        write(state / flag, "")
    return state


def bash() -> str:
    found = shutil.which("bash")
    assert found is not None, "需要 bash（CI 是 ubuntu-latest，本地用 git-bash）"
    return found


def run_env(rehearsal: bool = False) -> dict[str, str]:
    env = {**git_env(), "COMPOSE": "docker compose", "FAKE_PROJECT": PROJECT}
    env.pop("BILLING_IMAGE_REPO", None)
    if not rehearsal:
        env["BILLING_IMAGE_REPO"] = IMAGE_REPO
    return env


def assert_read_only(outcome: Outcome) -> None:
    for call in outcome.docker_calls:
        assert call.startswith(("compose config", "ps -a ")), call
    for call in outcome.git_calls:
        words = call.split()
        if words[:2] == ["-c", "core.quotepath=off"]:
            words = words[2:]
        assert words and words[0] in READ_ONLY_GIT, call
        if words[0] == "merge-base":
            assert words[1] == "--is-ancestor", call
        if words[0] == "cat-file":
            assert words[1] == "-e", call


def check(
    tmp_path: Path,
    history: History,
    target: str,
    rollback: str = "",
    containers: list[str] | None = None,
    fail: tuple[str, ...] = (),
    rehearsal: bool = False,
) -> Outcome:
    state = setup_state(tmp_path, containers or [], fail)
    runner = write(state / "run.sh", RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state), str(history.repo.root), target, rollback],
        env=run_env(rehearsal),
        capture_output=True,
        text=True,
    )
    outcome = Outcome(
        done.returncode,
        done.stdout,
        done.stderr,
        (state / "docker_calls").read_text(encoding="utf-8").splitlines(),
        (state / "git_calls").read_text(encoding="utf-8").splitlines(),
    )
    # 函数里每条 git、docker 调用都自带 `2>/dev/null`，这里出现的只可能是 shell 自己的报错。
    assert outcome.stderr == "", outcome.stderr
    assert_read_only(outcome)
    return outcome


def all_at(version: str) -> list[str]:
    return [
        container("api", "billing-api-1", version),
        container("api-b", "billing-api-b-1", version),
        container("celery-worker", "billing-celery-worker-1", version),
        container("celery-beat", "billing-celery-beat-1", version),
    ]


# --------------------------------------------------------------------------
# 被 source 时没有副作用
# --------------------------------------------------------------------------


def test_sourcing_the_library_only_defines_functions(tmp_path: Path) -> None:
    state = setup_state(tmp_path, [])
    runner = write(state / "run.sh", SOURCE_ONLY_RUNNER)
    done = subprocess.run(
        [bash(), str(runner), str(state)], env=run_env(), capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""

    def read(name: str) -> str:
        return (state / name).read_text(encoding="utf-8")

    assert read("sourced_output") == ""
    assert read("vars_before") == read("vars_after")
    assert read("options_before") == read("options_after")
    assert read("shopt_before") == read("shopt_after")
    assert "check_migration_compat" in read("functions_after").split()
    assert read("docker_calls") == ""
    assert read("git_calls") == ""


def test_the_library_never_exits() -> None:
    code = "\n".join(
        line
        for line in LIB.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    )
    assert not re.search(r"\bexit\b", code)


# --------------------------------------------------------------------------
# §7「迁移兼容检查」：接口都满足但 worker 是旧版；标签不是 SHA；提交找不到；没有容器
# --------------------------------------------------------------------------


def test_both_apis_satisfy_but_the_worker_is_older(tmp_path: Path, history: History) -> None:
    containers = [
        container("api", "billing-api-1", history.n),
        container("api-b", "billing-api-b-1", history.n),
        container("celery-worker", "billing-celery-worker-1", history.n_minus_1),
        container("celery-beat", "billing-celery-beat-1", history.n),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    line = outcome.problems[0]
    assert "billing-celery-worker-1" in line
    assert history.n_minus_1 in line
    assert DROP_MIGRATION in line
    assert history.n in line.replace(history.n_minus_1, "")
    assert "First fully deploy a version that contains the missing commit" in outcome.stdout


@pytest.mark.parametrize(
    "tag",
    ["latest", "main", "abc1234", "N" * 40, "ABCDEF0123456789ABCDEF0123456789ABCDEF01"],
)
def test_a_tag_that_is_not_a_full_sha_is_refused(
    tmp_path: Path, history: History, tag: str
) -> None:
    containers = [*all_at(history.n)[:3], container("celery-beat", "billing-celery-beat-1", tag)]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    assert "billing-celery-beat-1" in outcome.problems[0]
    assert "not a full commit SHA" in outcome.problems[0]


def test_an_image_without_a_tag_is_refused(tmp_path: Path, history: History) -> None:
    # 镜像标签被删掉后，docker ps 报的是镜像 ID。
    containers = [
        *all_at(history.n)[:3],
        f"{PROJECT} celery-beat billing-celery-beat-1 sha256:{'a' * 64} exited",
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems


def test_a_commit_that_git_does_not_know_is_refused(tmp_path: Path, history: History) -> None:
    containers = [
        *all_at(history.n)[:3],
        container("celery-beat", "billing-celery-beat-1", MISSING_SHA),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    assert MISSING_SHA in outcome.problems[0]
    assert "not in git" in outcome.problems[0]


def test_a_tag_is_refused_even_when_nothing_needs_safe_after(
    tmp_path: Path, history: History
) -> None:
    """标签不对就没法判断，与这次有没有删除迁移无关。"""
    containers = [container("api", "billing-api-1", "latest")]
    outcome = check(tmp_path, history, history.n_plus_1_add, containers=containers)
    assert outcome.refused, outcome.stdout


def test_no_containers_and_no_rollback_passes(tmp_path: Path, history: History) -> None:
    outcome = check(tmp_path, history, history.n_plus_1_drop)
    assert outcome.passed, outcome.stdout
    assert outcome.problems == []


# --------------------------------------------------------------------------
# §7「停着的旧容器」：反复重启的 api-b 是更早的版本，且不在 compose 文件里
# --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["restarting", "exited", "created"])
def test_a_stopped_or_restarting_legacy_api_b_counts(
    tmp_path: Path, history: History, state: str
) -> None:
    containers = [
        container("api", "billing-api-1", history.n),
        container("api-b", "billing-api-b-1", history.n_minus_1, state),
        container("celery-worker", "billing-celery-worker-1", history.n),
        container("celery-beat", "billing-celery-beat-1", history.n),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    assert "billing-api-b-1" in outcome.problems[0]
    # 按项目与服务标签查所有容器，不经 compose 的服务清单（那里面没有 api-b）。
    queries = [call for call in outcome.docker_calls if call.startswith("ps -a ")]
    assert any(
        f"label=com.docker.compose.project={PROJECT}" in call
        and "label=com.docker.compose.service=api-b" in call
        for call in queries
    ), queries


def test_containers_of_other_projects_and_services_are_ignored(
    tmp_path: Path, history: History
) -> None:
    containers = [
        *all_at(history.n),
        f"other api other-api-1 {IMAGE_REPO}:{history.n_minus_1} running",
        container("frontend", "billing-frontend-1", history.n_minus_1),
        container("mysql", "billing-mysql-1", "8.4"),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.passed, outcome.stdout


# --------------------------------------------------------------------------
# §7「版本不一致时部署另一版」与「回滚之后再删列」里迁移前拒绝的那一部分
# --------------------------------------------------------------------------


def mixed(history: History) -> list[str]:
    """N-1 在跑，部署 N 时在 api-b 换好后切断。"""
    return [
        container("api", "billing-api-1", history.n_minus_1),
        container("api-b", "billing-api-b-1", history.n),
        container("celery-worker", "billing-celery-worker-1", history.n_minus_1),
        container("celery-beat", "billing-celery-beat-1", history.n_minus_1),
    ]


def test_mixed_versions_then_a_release_without_removals_passes(
    tmp_path: Path, history: History
) -> None:
    outcome = check(
        tmp_path, history, history.n_plus_1_add, history.n_minus_1, containers=mixed(history)
    )
    assert outcome.passed, outcome.stdout


def test_mixed_versions_then_a_removal_is_refused(tmp_path: Path, history: History) -> None:
    outcome = check(
        tmp_path, history, history.n_plus_1_drop, history.n_minus_1, containers=mixed(history)
    )
    assert outcome.refused, outcome.stdout
    who = sorted(
        line.split(" runs ")[0].split("migration compatibility: ")[1] for line in outcome.problems
    )
    assert who == [
        "container billing-api-1 (api)",
        "container billing-celery-beat-1 (celery-beat)",
        "container billing-celery-worker-1 (celery-worker)",
        "the rollback version",
    ]
    for line in outcome.problems:
        assert history.n_minus_1 in line
        assert DROP_MIGRATION in line
        assert f"needs commit {history.n}" in line


def test_after_fully_deploying_n_the_removal_passes(tmp_path: Path, history: History) -> None:
    outcome = check(
        tmp_path, history, history.n_plus_1_drop, history.n, containers=all_at(history.n)
    )
    assert outcome.passed, outcome.stdout


def test_two_api_versions_both_satisfying_pass(tmp_path: Path, history: History) -> None:
    containers = [
        container("api", "billing-api-1", history.n),
        container("api-b", "billing-api-b-1", history.n_plus_1_add),
        container("celery-worker", "billing-celery-worker-1", history.n),
        container("celery-beat", "billing-celery-beat-1", history.n_plus_1_add),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, history.n, containers=containers)
    assert outcome.passed, outcome.stdout


def test_two_api_versions_only_one_satisfying_is_refused(tmp_path: Path, history: History) -> None:
    containers = [
        container("api", "billing-api-1", history.n_plus_1_add),
        container("api-b", "billing-api-b-1", history.n_minus_1),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    assert "billing-api-b-1" in outcome.problems[0]


def test_after_a_rollback_the_removal_is_refused(tmp_path: Path, history: History) -> None:
    """N 部署失败、已回滚到 N-1，再部署带删除迁移的 N+1。"""
    outcome = check(
        tmp_path,
        history,
        history.n_plus_1_drop,
        history.n_minus_1,
        containers=all_at(history.n_minus_1),
    )
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 5, outcome.problems


def test_only_the_rollback_version_falls_short(tmp_path: Path, history: History) -> None:
    outcome = check(
        tmp_path, history, history.n_plus_1_drop, history.n_minus_1, containers=all_at(history.n)
    )
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1, outcome.problems
    assert "the rollback version" in outcome.problems[0]
    assert history.n_minus_1 in outcome.problems[0]


def test_the_rollback_version_may_be_a_full_image_name(tmp_path: Path, history: History) -> None:
    refused = check(
        tmp_path / "a",
        history,
        history.n_plus_1_drop,
        f"{IMAGE_REPO}:{history.n_minus_1}",
        containers=all_at(history.n),
    )
    assert refused.refused, refused.stdout
    assert f"'{history.n_minus_1}'" in refused.problems[0]
    passed = check(
        tmp_path / "b",
        history,
        history.n_plus_1_drop,
        f"registry.example:5000/o/r:{history.n}",
        containers=all_at(history.n),
    )
    assert passed.passed, passed.stdout


def test_only_a_rollback_version_and_no_containers_is_still_checked(
    tmp_path: Path, history: History
) -> None:
    outcome = check(tmp_path, history, history.n_plus_1_drop, history.n_minus_1)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 1


def test_two_containers_on_the_same_version_each_get_a_line(
    tmp_path: Path, history: History
) -> None:
    containers = [
        container("api", "billing-api-1", history.n_minus_1),
        container("api-b", "billing-api-b-1", history.n_minus_1),
    ]
    outcome = check(tmp_path, history, history.n_plus_1_drop, containers=containers)
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 2, outcome.problems
    # 同一版本只查一次。
    ancestry = [call for call in outcome.git_calls if call.startswith("merge-base")]
    assert ancestry == [f"merge-base --is-ancestor {history.n} {history.n_minus_1}"]


# --------------------------------------------------------------------------
# 放行的情形
# --------------------------------------------------------------------------


def test_a_target_older_than_what_runs_passes(tmp_path: Path, history: History) -> None:
    """往回部署时没有「目标有、线上没有」的迁移。"""
    outcome = check(
        tmp_path,
        history,
        history.n,
        history.n_plus_1_drop,
        containers=all_at(history.n_plus_1_drop),
    )
    assert outcome.passed, outcome.stdout


def test_migrations_without_safe_after_pass_for_old_versions(
    tmp_path: Path, history: History
) -> None:
    outcome = check(
        tmp_path,
        history,
        history.n_plus_1_add,
        history.n_minus_1,
        containers=all_at(history.n_minus_1),
    )
    assert outcome.passed, outcome.stdout


def test_redeploying_the_same_version_passes(tmp_path: Path, history: History) -> None:
    outcome = check(
        tmp_path,
        history,
        history.n_plus_1_drop,
        history.n_plus_1_drop,
        containers=all_at(history.n_plus_1_drop),
    )
    assert outcome.passed, outcome.stdout


def test_rehearsal_mode_warns_and_skips(tmp_path: Path, history: History) -> None:
    outcome = check(
        tmp_path,
        history,
        "not-a-sha",
        history.n_minus_1,
        containers=all_at("latest"),
        rehearsal=True,
    )
    assert outcome.passed, outcome.stdout
    assert "WARNING" in outcome.stdout
    assert "rehearsal" in outcome.stdout
    assert outcome.docker_calls == []
    assert outcome.git_calls == []


# --------------------------------------------------------------------------
# 目标提交
# --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["branch", "short", "upper", "missing", "empty"])
def test_a_bad_target_is_refused(tmp_path: Path, history: History, kind: str) -> None:
    target = {
        "branch": "main",
        "short": history.n_plus_1_drop[:12],
        "upper": history.n_plus_1_drop.upper(),
        "missing": MISSING_SHA,
        "empty": "",
    }[kind]
    outcome = check(tmp_path, history, target)
    assert outcome.refused, outcome.stdout
    assert outcome.docker_calls == []


def test_the_target_is_read_from_git_not_the_worktree(tmp_path: Path, history: History) -> None:
    # 工作区里把声明删掉、另放一个没提交的删除迁移：检查只看目标提交里的内容。
    (history.repo.root / DROP_MIGRATION).write_bytes(migration("0003").encode())
    (history.repo.root / "alembic/versions/0004_uncommitted.py").write_bytes(
        migration("0004", declaration=f'SAFE_AFTER = "{MISSING_SHA}"').encode()
    )
    refused = check(
        tmp_path / "a", history, history.n_plus_1_drop, containers=all_at(history.n_minus_1)
    )
    assert refused.refused, refused.stdout
    assert all("0004_uncommitted" not in line for line in refused.problems)
    passed = check(tmp_path / "b", history, history.n_plus_1_drop, containers=all_at(history.n))
    assert passed.passed, passed.stdout


# --------------------------------------------------------------------------
# SAFE_AFTER 只认 AIH-TASK-286 规定的那一行原文
# --------------------------------------------------------------------------

MALFORMED = {
    "single_quotes": "SAFE_AFTER = '{sha}'",
    "short_sha": 'SAFE_AFTER = "{short}"',
    "upper_case_hex": 'SAFE_AFTER = "{upper}"',
    "trailing_comment": 'SAFE_AFTER = "{sha}"  # merged as #900',
    "no_spaces": 'SAFE_AFTER="{sha}"',
    "two_spaces": 'SAFE_AFTER  = "{sha}"',
    "annotated": 'SAFE_AFTER: str = "{sha}"',
    "mentioned_again": 'SAFE_AFTER = "{sha}"\n# SAFE_AFTER is the commit that stopped using legacy',
    "mentioned_in_the_docstring": 'SAFE_AFTER = "{sha}"\n"""See SAFE_AFTER above."""',
    "assigned_twice": 'SAFE_AFTER = "{sha}"\nSAFE_AFTER = SAFE_AFTER',
    "declared_twice": 'SAFE_AFTER = "{sha}"\nSAFE_AFTER = "{sha}"',
    "indented": 'if True:\n    SAFE_AFTER = "{sha}"',
    "short_branch_name": 'SAFE_AFTER = "main"',
    "only_a_comment": "# SAFE_AFTER is not needed here",
}


@pytest.mark.parametrize("kind", sorted(MALFORMED))
def test_a_malformed_declaration_is_refused(tmp_path: Path, history: History, kind: str) -> None:
    declaration = MALFORMED[kind].format(
        sha=history.n, short=history.n[:-1], upper=history.n.upper()
    )
    target = history.repo.commit(
        f"malformed {kind}",
        {"alembic/versions/0004_odd.py": migration("0004", declaration=declaration)},
    )
    # 线上都已包含 N：拒绝只能是因为写法。
    outcome = check(tmp_path, history, target, history.n, containers=all_at(history.n))
    assert outcome.refused, outcome.stdout
    assert outcome.problems, outcome.stdout
    assert all("0004_odd.py" in line for line in outcome.problems)
    assert all("mentions SAFE_AFTER" in line for line in outcome.problems)


def test_the_exact_declaration_line_is_accepted(tmp_path: Path, history: History) -> None:
    target = history.repo.commit(
        "well formed",
        {
            "alembic/versions/0004_ok.py": migration(
                "0004", declaration=f'SAFE_AFTER = "{history.n}"'
            )
        },
    )
    outcome = check(tmp_path, history, target, history.n, containers=all_at(history.n))
    assert outcome.passed, outcome.stdout


def test_crlf_line_endings_do_not_hide_the_declaration(tmp_path: Path, history: History) -> None:
    text = migration("0004", declaration=f'SAFE_AFTER = "{history.n}"').replace("\n", "\r\n")
    target = history.repo.commit("crlf", {"alembic/versions/0004_crlf.py": text})
    passed = check(tmp_path / "a", history, target, history.n, containers=all_at(history.n))
    assert passed.passed, passed.stdout
    refused = check(tmp_path / "b", history, target, containers=all_at(history.n_minus_1))
    assert refused.refused, refused.stdout


# --------------------------------------------------------------------------
# 读不到就按不满足处理
# --------------------------------------------------------------------------


def test_a_safe_after_commit_git_cannot_resolve_is_refused(
    tmp_path: Path, history: History
) -> None:
    target = history.repo.commit(
        "points nowhere",
        {
            "alembic/versions/0004_nowhere.py": migration(
                "0004", declaration=f'SAFE_AFTER = "{MISSING_SHA}"'
            )
        },
    )
    outcome = check(tmp_path, history, target, containers=all_at(history.n))
    assert outcome.refused, outcome.stdout
    assert len(outcome.problems) == 4, outcome.problems
    assert all(MISSING_SHA in line for line in outcome.problems)


@pytest.mark.parametrize("flag", ["fail_ps", "fail_config"])
def test_failing_to_list_containers_is_refused(tmp_path: Path, history: History, flag: str) -> None:
    outcome = check(tmp_path, history, history.n_plus_1_add, fail=(flag,))
    assert outcome.refused, outcome.stdout


def test_an_empty_project_name_is_refused(tmp_path: Path, history: History) -> None:
    state = setup_state(tmp_path, all_at(history.n_minus_1))
    runner = write(state / "run.sh", RUNNER)
    env = {**run_env(), "FAKE_PROJECT": ""}
    done = subprocess.run(
        [bash(), str(runner), str(state), str(history.repo.root), history.n_plus_1_drop, ""],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0
    assert "CHECK PASSED" not in done.stdout
    assert "refusing to deploy" in done.stdout
