"""The CI-only selection: no SQLite case already covered on MySQL, long cases first."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from ci_selection import long_running_first, split_sqlite_twins
from sqlalchemy import column


def _item(nodeid: str, params: dict | None = None, direct: object = None) -> SimpleNamespace:
    marks = [] if direct is None else [SimpleNamespace(args=(direct, []), kwargs={})]
    item = SimpleNamespace(nodeid=nodeid, iter_markers=lambda name: marks)
    if params is not None:
        item.callspec = SimpleNamespace(params=params)
    return item


def _dropped(*items: SimpleNamespace) -> list[str]:
    kept, twins = split_sqlite_twins(items)
    assert len(kept) + len(twins) == len(items)
    return [item.nodeid for item in twins]


def test_only_the_sqlite_half_of_a_pair_is_dropped() -> None:
    assert _dropped(
        _item("t.py::a[sqlite-1]", {"db": "sqlite", "n": 1}, "n"),
        _item("t.py::a[mysql-1]", {"db": "mysql", "n": 1}, "n"),
        _item("t.py::plain"),
    ) == ["t.py::a[sqlite-1]"]


def test_a_case_without_its_exact_mysql_twin_stays() -> None:
    """参数不同就不是同一条用例；只在 SQLite 上跑的用例也必须留下。"""
    assert (
        _dropped(
            _item("t.py::a[sqlite-1]", {"db": "sqlite", "n": 1}, "n"),
            _item("t.py::a[mysql-2]", {"db": "mysql", "n": 2}, "n"),
            _item("t.py::b[sqlite]", {"db": "sqlite"}),
        )
        == []
    )


@pytest.mark.parametrize("argnames", ["dialect", "dialect, n", ("dialect", "n")])
def test_a_directly_parametrized_dialect_stays(argnames: object) -> None:
    """这类用例比对每种方言自己的 SQL，两条的断言不一样。"""
    assert (
        _dropped(
            _item("t.py::sql[sqlite]", {"dialect": "sqlite"}, argnames),
            _item("t.py::sql[mysql]", {"dialect": "mysql"}, argnames),
        )
        == []
    )


def test_parameters_that_are_sql_expressions_are_not_compared() -> None:
    assert _dropped(_item("t.py::a[x]", {"clause": column("x")})) == []


def test_long_cases_go_first_and_nothing_is_lost() -> None:
    def case(name: str, long: bool) -> SimpleNamespace:
        return SimpleNamespace(name=name, get_closest_marker=lambda _: object() if long else None)

    items = [case("a", False), case("b", True), case("c", False), case("d", True)]
    assert [item.name for item in long_running_first(items)] == ["b", "d", "a", "c"]
