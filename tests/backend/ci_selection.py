"""Which collected tests CI does not need to run twice, and which ones go first (for conftest.py).

不以 `test_` 开头，pytest 不会把它当用例收集；判定逻辑的用例在 test_ci_selection.py。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SQLITE_ID = re.compile(r"(?<=[\[-])sqlite(?=[\]-])")


def _directly_parametrized(item) -> set[str]:
    names: set[str] = set()
    for mark in item.iter_markers("parametrize"):
        argnames = mark.args[0] if mark.args else mark.kwargs["argnames"]
        if isinstance(argnames, str):
            argnames = argnames.split(",")
        names.update(name.strip() for name in argnames)
    return names


def _mysql_twin_id(item) -> str | None:
    """The node id of the same case on MySQL, or None when no fixture put this one on SQLite."""
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return None
    direct = _directly_parametrized(item)
    # 先认类型再比较：参数可能是 SQLAlchemy 表达式，它的 `==` 不返回布尔值。
    on_sqlite = any(
        isinstance(value, str) and value == "sqlite" and name not in direct
        for name, value in callspec.params.items()
    )
    return _SQLITE_ID.sub("mysql", item.nodeid) if on_sqlite else None


def split_sqlite_twins(items: Iterable) -> tuple[list, list]:
    """Return `(kept, twins)`: a twin is a SQLite case whose exact MySQL counterpart is collected.

    只认**夹具**切换到 SQLite 的用例，而且其余参数完全相同的 MySQL 用例必须也被收集到。
    用例自己 `parametrize("dialect", ...)` 的不算：它们比对两种方言各自生成的 SQL，并不重复。
    """
    items = list(items)
    collected = {item.nodeid for item in items}
    kept, twins = [], []
    for item in items:
        (twins if _mysql_twin_id(item) in collected else kept).append(item)
    return kept, twins


def long_running_first(items: Iterable) -> list:
    """Move the cases marked `long_running` to the front; everything else keeps its order.

    一片要等自己最慢的那条跑完才结束：长用例排在后面开跑，其他 worker 就空等它。放在分片之前做，
    按位置轮流分时，排在最前的几条正好各落到不同的片。
    """
    return sorted(items, key=lambda item: item.get_closest_marker("long_running") is None)
