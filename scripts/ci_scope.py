"""Decide which optional checks a CI run needs: the code checks, and the deploy tests.

CI 的 `changes` job 调用它：事件名从参数传入，改动的文件从标准输入逐行读入，向标准输出写两行
`code=true|false` 与 `deploy=true|false`，追加进 `$GITHUB_OUTPUT`。

`code`：后端测试、后端构建与前端检查跑不跑。只有同时满足下面三条才输出 `false`（跳过代码检查）：
  1. 事件是 `pull_request`。推到 main 一律跑全量，跳错了合并后 main 上的 CI 会立刻变红；
  2. 改动列表非空；
  3. 每个文件都在 SKIPPABLE_PREFIXES / SKIPPABLE_FILES 里。

清单故意窄：只放登记 PR 与收尾 PR 会改的文件，而且后端测试、前端构建都不读它们。
⚠️ 有测试开始读这里的某个文件时，必须把它从清单里拿掉（目前后端测试读的文档只有
docs/runbook.md 与 docs/adr/ADR-0008-sst-tax-treatment.md，都不在清单里）。
`backend-build` 的 `ruff check .` 会检查整棵树，所以即使在清单目录里，ruff 认的文件
（LINTED_SUFFIXES 与 pyproject.toml）也不跳过（Claude 审查 #731 发现）。

`deploy`：部署集成测试（tests/deploy，每个文件约 7 到 15 分钟）跑不跑。
PR 改到 DEPLOY_* 里的文件才跑。应用代码只列三个：`app/main.py` 与
`app/core/shutdown.py` 管启动与退出，`app/ai_api/anthropic_provider.py` 里的供应商地址由
tests/deploy/versions.py 改写，写法一变测试镜像就构建失败。
`alembic/` 不列：测试里前后两版的迁移相同，查不出新迁移与旧代码不兼容，那由
tests/backend/test_migration_rules.py 与部署时的兼容检查管。
推到 main 不跑：分支保护要求 PR 分支最新，合并后的内容就是测过的内容。
别的事件、或 PR 的改动列表是空的，说明判定不正常，照跑。
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable

SKIPPABLE_PREFIXES = (".platform/", "docs/design/")
SKIPPABLE_FILES = frozenset({"docs/TODO.md", "docs/adr/README.md"})
LINTED_SUFFIXES = (".py", ".pyi", ".ipynb")

DEPLOY_PREFIXES = ("deploy/", "tests/deploy/")
DEPLOY_FILES = frozenset(
    {
        "Dockerfile",
        ".dockerignore",
        "frontend/Dockerfile",
        "frontend/.dockerignore",
        "frontend/nginx.conf",
        ".github/workflows/ci.yml",
        "scripts/ci_scope.py",
        "app/main.py",
        "app/core/shutdown.py",
        "app/ai_api/anthropic_provider.py",
    }
)
DEPLOY_COMPOSE_FILE = re.compile(r"docker-compose[^/]*\.yml")


def is_skippable(path: str) -> bool:
    if path.endswith(LINTED_SUFFIXES) or path.rsplit("/", 1)[-1] == "pyproject.toml":
        return False
    return path in SKIPPABLE_FILES or path.startswith(SKIPPABLE_PREFIXES)


def touches_the_deploy(path: str) -> bool:
    return (
        path in DEPLOY_FILES
        or path.startswith(DEPLOY_PREFIXES)
        or DEPLOY_COMPOSE_FILE.fullmatch(path) is not None
    )


def _changed(paths: Iterable[str]) -> list[str]:
    return [path.strip() for path in paths if path.strip()]


def code_checks_needed(event: str, paths: Iterable[str]) -> bool:
    if event != "pull_request":
        return True
    changed = _changed(paths)
    if not changed:
        return True
    return not all(is_skippable(path) for path in changed)


def deploy_tests_needed(event: str, paths: Iterable[str]) -> bool:
    if event == "push":
        return False
    changed = _changed(paths)
    if event != "pull_request" or not changed:
        return True
    return any(touches_the_deploy(path) for path in changed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True, help="github.event_name")
    args = parser.parse_args(argv)
    paths = sys.stdin.read().splitlines()
    for name, needed in (
        ("code", code_checks_needed(args.event, paths)),
        ("deploy", deploy_tests_needed(args.event, paths)),
    ):
        print(f"{name}={'true' if needed else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
