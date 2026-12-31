"""A deploy cut off before it changes where traffic goes, then deployed again (AIH-TASK-347).

对应设计 #916 v11 §7「中途断开」一行：预检、Redis、账号核对、迁移。切断时两个接口都没被碰过，流量也
没动，所以这里只发短请求；长请求与上传在 test_cut_first_api.py 等文件里跑。
"""

from __future__ import annotations

import pytest
from load import Profile, Target
from stack import Stack, changed
from versions import MIGRATIONS

ONLY_SHORT = Profile(long_lanes=0, upload_lanes=0)

_MIGRATION = """\
revision = "deploy_test_cut"
down_revision = {head!r}
branch_labels = None
depends_on = None


def upgrade() -> None:
    from alembic import op

    op.execute("CREATE TABLE deploy_test_cut (id INT PRIMARY KEY)")


def downgrade() -> None:
    raise NotImplementedError
"""


@pytest.fixture(scope="module")
def target(stack: Stack) -> Target:
    assert stack.deploy(stack.versions.create("old")).returncode == 0, "the first deploy failed"
    stack.start_provider()
    return stack.seed()


def test_cut_off_while_it_only_looks(stack: Stack, target: Target) -> None:
    """`nginx -t` in a throw-away container and the dry run: one case, neither moves anything."""
    version = stack.versions.create("after looking")
    before = stack.containers()
    stack.cut_off(version, "nginx config checked")
    assert list(changed(before, stack.containers())) == []
    stack.cut_off_under_load(version, "dry run", target, ONLY_SHORT)


@pytest.mark.parametrize("name", ["redis started", "account checked"])
def test_cut_off_before_the_migration(stack: Stack, target: Target, name: str) -> None:
    stack.cut_off_under_load(stack.versions.create(name), name, target, ONLY_SHORT)


def test_cut_off_after_the_migration(stack: Stack, target: Target) -> None:
    """The schema is new, both apis are old; they keep serving and the second deploy goes on."""
    head = stack.sql("SELECT version_num FROM alembic_version")
    version = stack.versions.create(
        "migrated",
        files={f"{MIGRATIONS}/29990101_deploy_test_cut.py": _MIGRATION.format(head=head)},
    )
    stack.cut_off_under_load(version, "migrated", target, ONLY_SHORT)
    assert stack.sql("SELECT version_num FROM alembic_version") == "deploy_test_cut"
