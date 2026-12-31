"""Versions to deploy: commits in a throw-away git repository, and their images (AIH-TASK-343).

部署脚本认的「版本」是提交：镜像标签是完整 SHA，迁移兼容检查从 git 读迁移文件。所以每个版本都是
临时仓库里的一个真实提交，内容默认取自当前检出（含没提交的改动），一个接一个叠上去。

应用镜像与前端镜像各只完整构建一次；每个版本在应用镜像上加一层薄层，前端只加一个标签。薄层做三件事：

- 把供应商地址改成测试栈里的模拟供应商。改的是镜像内 `ANTHROPIC_MESSAGES_URL` 那个常量，没有恰好
  替换到一处就让构建失败，免得镜像悄悄去连真实的 Anthropic；
- 换成这个版本的迁移目录；
- 需要时放进故障（`Fault`）。应用代码里没有任何测试开关：故障写在薄层里，只在环境变量
  `DEPLOY_TEST_API`（由测试栈的覆盖文件给两个接口各设一个）点名的接口上发生，worker、beat 不受影响。
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = "alembic/versions"
API_ROLE_VARIABLE = "DEPLOY_TEST_API"
LABEL = "acuven.deploy-test"
# 这些只在完整构建时进镜像，薄层带不进去：版本之间不许不同。
_BAKED = ("app", "frontend", "pyproject.toml", "Dockerfile", "alembic.ini", "alembic/env.py")

# 测试专用的一张表：先有一个迁移建它，后面的版本再删掉它的一列。不碰产品的表
SCRATCH_TABLE = "deploy_test_scratch"
_MIGRATION = """\
revision = "{revision}"
down_revision = "{down_revision}"
branch_labels = None
depends_on = None
{declaration}

def upgrade() -> None:
    from alembic import op

    op.execute("{statement}")


def downgrade() -> None:
    raise NotImplementedError
"""

_THIN_DOCKERFILE = """\
ARG BASE
FROM ${BASE}
USER root
COPY patch.py /tmp/patch.py
RUN python /tmp/patch.py && rm -f /tmp/patch.py
RUN rm -rf /srv/billing/alembic/versions
COPY versions /srv/billing/alembic/versions
USER 10001:10001
"""

_PATCH = '''\
import importlib.util
import pathlib
import re
import sys

APP = pathlib.Path(importlib.util.find_spec("app").submodule_search_locations[0])
PROVIDER_URL = {provider_url!r}
FAULT = {fault!r}
SERVICES = {services!r}

provider = APP / "ai_api" / "anthropic_provider.py"
source = provider.read_text(encoding="utf-8")
source, replaced = re.subn(
    r'^(ANTHROPIC_MESSAGES_URL\\b[^=\\n]*= )"https://[^"\\n]+"$',
    lambda match: match.group(1) + '"' + PROVIDER_URL + '"',
    source,
    flags=re.MULTILINE,
)
if replaced != 1:
    sys.exit(
        "deploy test: the constant ANTHROPIC_MESSAGES_URL was found "
        + str(replaced)
        + " times in app/ai_api/anthropic_provider.py, expected once; the image would call the"
        + " real provider"
    )
provider.write_text(source, encoding="utf-8")

FAULTS = {{
    "start": """
import os as _os

if _os.environ.get("{variable}") in SERVICES:
    raise SystemExit("deploy test: this version does not start")
""",
    "unready": """
import os as _os

if _os.environ.get("{variable}") in SERVICES:
    _healthy_app = app

    async def app(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/healthz/ai":
            await _healthy_app(scope, receive, send)
            return
        headers = [(b"content-type", b"text/plain")]
        await send({{"type": "http.response.start", "status": 503, "headers": headers}})
        await send({{"type": "http.response.body", "body": b"deploy test: not ready"}})
""",
}}
if FAULT:
    main = APP / "main.py"
    addition = FAULTS[FAULT].replace("SERVICES", repr(SERVICES))
    main.write_text(main.read_text(encoding="utf-8") + addition, encoding="utf-8")
'''


@dataclass(frozen=True)
class Fault:
    """What is wrong with a version, and on which of the two apis."""

    kind: Literal["start", "unready"]
    services: tuple[str, ...] = ("api", "api-b")


@dataclass(frozen=True)
class Version:
    name: str
    sha: str
    image: str
    frontend_image: str


def run(*command: str, cwd: Path | None = None, text: str | None = None) -> str:
    """Run a preparation command; its whole output is in the error when it fails."""
    done = subprocess.run(
        command,
        cwd=cwd,
        input=text,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1200,
    )
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:4])} ... failed:\n{done.stdout}")
    return done.stdout


class Versions:
    """Builds versions into `repository` (also the deploy directory) and pushes their images."""

    def __init__(self, work: Path, project: str, registry: str, provider_url: str) -> None:
        self.repository = work / "repo"
        self._work = work
        self._project = project
        self._provider_url = provider_url
        self.image_repository = f"{registry}/billing"
        self._app_base = f"{project}-app-base:local"
        self._frontend_base = f"{project}-frontend-base:local"
        self._base_sha = self._start_repository()
        label = f"{LABEL}={project}"
        run(
            "docker",
            "build",
            "-q",
            "--label",
            label,
            "-t",
            self._app_base,
            ".",
            cwd=self.repository,
        )
        run(
            *("docker", "build", "-q", "--label", label, "-t", self._frontend_base, "."),
            cwd=self.repository / "frontend",
        )

    def create(
        self,
        name: str,
        *,
        files: Mapping[str, str] | None = None,
        from_commit: Mapping[str, str] | None = None,
        remove: tuple[str, ...] = (),
        fault: Fault | None = None,
    ) -> Version:
        """Commit a version on top of the checked-out one, build its images and push them.

        `files` 是「路径 → 新内容」（多加的迁移也写在这里），`from_commit` 是「路径 → 历史提交」，
        那几个文件取自本仓库的那个提交，`remove` 是要删掉的文件。改动会留给后面的版本；
        `fault` 不会，它只属于这一版的镜像。
        """
        for path, commit in (from_commit or {}).items():
            self._write(path, _git_bytes("show", f"{commit}:{path}"))
        for path, content in (files or {}).items():
            self._write(path, content.encode())
        for path in remove:
            (self.repository / path).unlink()
        self._git("add", "-A")
        self._git("commit", "-q", "--allow-empty", "-m", name)
        sha = self._git("rev-parse", "HEAD").strip()
        baked = self._git("diff", "--name-only", self._base_sha, sha, "--", *_BAKED).split()
        if baked:
            raise ValueError(f"{name} changes files that only the full build carries: {baked}")
        version = Version(
            name,
            sha,
            f"{self.image_repository}:{sha}",
            f"{self.image_repository}-frontend:{sha}",
        )
        self._build(version, fault)
        for image in (version.image, version.frontend_image):
            run("docker", "push", "-q", image)
            # 本机不留这个标签，部署脚本才是真的从仓库拉
            run("docker", "image", "rm", image)
        return version

    def adds_a_column(self) -> dict[str, str]:
        """The file of a migration that creates `SCRATCH_TABLE` with the column `retired`."""
        return self._migration(
            "29990101_deploy_test_add",
            f"CREATE TABLE {SCRATCH_TABLE} (id INT PRIMARY KEY, retired INT)",
        )

    def drops_the_column(self, safe_after: Version) -> dict[str, str]:
        """The file of a migration that drops it: safe once everything runs `safe_after`."""
        return self._migration(
            "29990102_deploy_test_drop",
            f"ALTER TABLE {SCRATCH_TABLE} DROP COLUMN retired",
            f'SAFE_AFTER = "{safe_after.sha}"\n',
        )

    def fails(self, *, after_one: bool = False) -> dict[str, str]:
        """The file of a migration that cannot run; `after_one` puts one that works before it.

        改一张不存在的表。用 DDL：MySQL 执行它之前先提交，前一条迁移写下的版本就留在库里。
        """
        before = self.adds_a_column() if after_one else {}
        for path, content in before.items():
            self._write(path, content.encode())
        return before | self._migration(
            "29990103_deploy_test_fail", "ALTER TABLE deploy_test_missing ADD COLUMN extra INT"
        )

    def _migration(self, name: str, statement: str, declaration: str = "") -> dict[str, str]:
        content = _MIGRATION.format(
            revision=name.split("_", 1)[1],
            down_revision=self._migration_head(),
            statement=statement,
            declaration=declaration,
        )
        return {f"{MIGRATIONS}/{name}.py": content}

    def _migration_head(self) -> str:
        """The only revision in the repository that no other migration builds on."""
        revisions, below = set(), set()
        for path in (self.repository / MIGRATIONS).glob("*.py"):
            values = {}
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                target = node.targets[0] if isinstance(node, ast.Assign) else None
                target = node.target if isinstance(node, ast.AnnAssign) else target
                if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                    values[target.id] = ast.literal_eval(node.value)
            revisions.add(values["revision"])
            down = values["down_revision"]
            below.update(down if isinstance(down, tuple) else (down,))
        (head,) = revisions - below
        return head

    def _start_repository(self) -> str:
        """A repository with the files of the current checkout, uncommitted changes included."""
        tracked = _git_bytes("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        for name in sorted({item.decode() for item in tracked.split(b"\0") if item}):
            source = REPO_ROOT / name
            if source.is_file():
                target = self.repository / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(source, target)
        run("git", "init", "-q", str(self.repository))
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "current checkout")
        return self._git("rev-parse", "HEAD").strip()

    def _git(self, *arguments: str) -> str:
        return run(
            "git",
            *("-c", "user.name=deploy test", "-c", "user.email=deploy-test@example.com"),
            *("-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"),
            *arguments,
            cwd=self.repository,
        )

    def _write(self, path: str, content: bytes) -> None:
        target = self.repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        # 已有的文件原地改写，保留可执行位
        target.write_bytes(content)

    def _build(self, version: Version, fault: Fault | None) -> None:
        context = self._work / "thin"
        shutil.rmtree(context, ignore_errors=True)
        context.mkdir()
        shutil.copytree(
            self.repository / MIGRATIONS,
            context / "versions",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (context / "Dockerfile").write_text(_THIN_DOCKERFILE, encoding="utf-8")
        (context / "patch.py").write_text(
            _PATCH.format(
                provider_url=self._provider_url,
                fault=fault.kind if fault else "",
                services=fault.services if fault else (),
                variable=API_ROLE_VARIABLE,
            ),
            encoding="utf-8",
        )
        run(
            *("docker", "build", "-q", "--build-arg", f"BASE={self._app_base}"),
            *("--label", f"{LABEL}.version={version.name}", "-t", version.image, "."),
            cwd=context,
        )
        run(
            *("docker", "build", "-q", "-t", version.frontend_image, "-"),
            text=f'FROM {self._frontend_base}\nLABEL {LABEL}.version="{version.name}"\n',
        )


def _git_bytes(*arguments: str) -> bytes:
    done = subprocess.run(
        ["git", "-c", f"safe.directory={REPO_ROOT.as_posix()}", *arguments],
        cwd=REPO_ROOT,
        env=os.environ | {"LC_ALL": "C"},
        capture_output=True,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(arguments)} failed: {done.stderr.decode('utf-8', 'replace')}"
        )
    return done.stdout
