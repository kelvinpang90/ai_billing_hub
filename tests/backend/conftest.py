"""Test plumbing: one MySQL database per xdist worker, sharding across CI jobs, cheap fixed costs.

前两件事只在对应环境变量存在时生效；本地直接 `python -m pytest` 时不做。第三件始终生效：用例有
一万多条，每条都付一遍的固定开销（密码哈希、加载全部迁移脚本）才是耗时的大头。

另外在这里注册跨文件共用的 fixture（定义在不以 `test_` 开头的辅助模块里），用例模块直接按名字用。
"""

from __future__ import annotations

import os

import pytest
from ai_mysql_world import (
    ai_billing_hub,  # noqa: F401  (registers the shared fixture)
    mysql_world,  # noqa: F401  (registers the shared fixture)
)
from ai_sdk_server import (
    ai_openai_sdk_server,  # noqa: F401  (registers the shared fixture)
    ai_sdk_server,  # noqa: F401  (registers the shared fixture)
)
from alembic.script import ScriptDirectory
from argon2 import PasswordHasher
from ci_selection import long_running_first, split_sqlite_twins
from payment_world import (
    paid_payment_maker,  # noqa: F401  (registers the shared fixture)
    payment_settings_seeder,  # noqa: F401  (registers the shared fixture)
)
from provider_cost_world import (
    provider_cost_db,  # noqa: F401  (registers the shared fixture)
    provider_cost_mysql,  # noqa: F401  (registers the shared fixture)
    provider_cost_mysql_world,  # noqa: F401  (registers the shared fixture)
    provider_cost_sqlite,  # noqa: F401  (registers the shared fixture)
    provider_cost_world,  # noqa: F401  (registers the shared fixture)
)
from rebill_world import (
    rebill_db,  # noqa: F401  (registers the shared fixture)
    rebill_world,  # noqa: F401  (registers the shared fixture)
)
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from subscription_world import (
    allowance_mysql_world,  # noqa: F401  (registers the shared fixture)
    allowance_world,  # noqa: F401  (registers the shared fixture)
)

from app.core import passwords


def _use_cheap_password_hashing() -> None:
    """Hash test passwords with the smallest Argon2id parameters.

    算法、编码格式与代码路径都不变，只降开销参数。生产参数由 test_passwords.py 的
    `test_the_production_hashing_cost` 重新加载一份模块来钉住，不受这里影响。
    """
    passwords._hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    passwords._DUMMY_HASH = passwords._hasher.hash("dummy-password-for-constant-time-login")


def _load_migration_scripts_once() -> None:
    """Reuse one `ScriptDirectory` per process instead of importing every migration on each call.

    每条 MySQL 用例都先 `upgrade head`；库已经在 head 时，时间几乎全花在重新加载全部迁移脚本上。
    这里只缓存脚本目录（只读）：库当前在哪个版本仍然每次现查，该跑的迁移照跑，env.py 也照样执行。
    """
    original = ScriptDirectory.from_config
    loaded: dict[str, ScriptDirectory] = {}

    def from_config(config) -> ScriptDirectory:
        location = os.path.abspath(config.get_main_option("script_location"))
        if location not in loaded:
            loaded[location] = original(config)
        return loaded[location]

    ScriptDirectory.from_config = staticmethod(from_config)


def _dropping_sqlite_twins() -> bool:
    return os.environ.get("BILLING_TEST_DROP_SQLITE_TWINS") == "1"


def pytest_configure(config) -> None:
    """Cut the fixed per-test costs, then give every xdist worker its own MySQL database.

    MySQL 用例都在同一个库上「升到 head → 清表 → 断言」，迁移用例还会 downgrade 到 base。
    多个 worker 共用一个库会互相踩，所以并行时每个 worker 改用 `<库名>_<worker id>`。
    用例模块在导入时读 `BILLING_TEST_DATABASE_URL`，而 `pytest_configure` 先于收集执行，
    所以只改这一个环境变量就够了；不并行（没有 worker id）时什么都不做。
    """
    # ⚠️ 没有 MySQL 时 MySQL 那一半会 skip，再去掉 SQLite 就是两半都没跑。在这里报错而不是收集时：
    # 收集时抛出来，xdist 只显示一个看不出原因的内部错误。
    if _dropping_sqlite_twins() and not os.environ.get("BILLING_TEST_DATABASE_URL"):
        raise pytest.UsageError("BILLING_TEST_DROP_SQLITE_TWINS needs BILLING_TEST_DATABASE_URL")
    _use_cheap_password_hashing()
    _load_migration_scripts_once()
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    url = os.environ.get("BILLING_TEST_DATABASE_URL")
    if not worker or not url:
        return
    base = make_url(url)
    database = f"{base.database}_{worker}"
    admin = create_engine(base.set(database=""), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS `{database}`")
    finally:
        admin.dispose()
    os.environ["BILLING_TEST_DATABASE_URL"] = base.set(database=database).render_as_string(
        hide_password=False
    )


def _drop_sqlite_twins(config, items) -> None:
    """Leave out the SQLite half of cases that also run on MySQL (CI only).

    生产只有 MySQL，同一条用例在 CI 里不必再跑一遍 SQLite。本地不设这个变量，两半照旧。
    """
    if not _dropping_sqlite_twins():
        return
    kept, twins = split_sqlite_twins(items)
    if twins:
        config.hook.pytest_deselected(items=twins)
    items[:] = kept


def pytest_collection_modifyitems(config, items) -> None:
    """Drop the SQLite twins, then keep only this shard's tests: position % total == index.

    CI 的 `backend-tests` 矩阵从 `strategy.job-index` / `job-total` 传进这两个值，所以各片
    合起来**恰好**是全集，不重不漏。按位置轮流分而不是按文件分：同一个文件里的慢用例与 MySQL
    用例会摊到各片上；标了 `long_running` 的先排到最前。
    分出去的用例记为 deselected，不是 skipped，CI 的「不许 skip」判定照旧。
    ⚠️ 只设了其中一个，或者值不合法，直接报错 —— 静默跑全集或跑空集都会让人误读结果。
    """
    _drop_sqlite_twins(config, items)
    index = os.environ.get("BILLING_TEST_SHARD_INDEX")
    total = os.environ.get("BILLING_TEST_SHARD_TOTAL")
    if index is None and total is None:
        return
    try:
        index_value, total_value = int(index or ""), int(total or "")
    except ValueError:
        raise pytest.UsageError(f"Bad shard settings: index={index!r}, total={total!r}") from None
    if not 0 <= index_value < total_value:
        raise pytest.UsageError(f"Bad shard settings: index={index!r}, total={total!r}")
    items[:] = long_running_first(items)
    kept = [item for position, item in enumerate(items) if position % total_value == index_value]
    dropped = [item for position, item in enumerate(items) if position % total_value != index_value]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept
