"""Long boolean chains keep their grouping and left-to-right parameter order."""

import pytest

from sway import Field, Model, Q
from sway.core.ir import filter_condition


class FilterItem(Model):
    id: int = Field(db_pk=True)
    score: int | None = None

    class Meta:
        is_table = True


def test_long_or_and_negated_nullable_or() -> None:
    expression = Q()
    for n in range(4097):
        expression |= Q(score=n)
    sql, params = FilterItem.filter(expression).sql()
    assert sql.count(" OR ") == 4096
    assert params == list(range(4097))

    sql, params = FilterItem.exclude(expression).sql()
    assert sql.count(" AND ") == 4096
    assert sql.count(" IS NULL") == 4097
    assert params == list(range(4097))


def test_right_nested_and_preserves_other_groups() -> None:
    expression = Q(score=0) | Q(score=1)
    for n in range(2, 2048):
        expression = Q(id=n) & expression
    sql, params = FilterItem.filter(expression).sql()
    assert sql.count(" AND ") == 2046
    assert sql.count(" OR ") == 1
    assert params == [*range(2047, 1, -1), 0, 1]


def test_chained_filters_do_not_consume_nesting_limit_or_mutate_parent() -> None:
    base = FilterItem.filter(id=1).filter(score=2)
    query = base
    for n in range(3, 100):
        query = query.exclude(id=n)
    assert query.sql()[1] == list(range(1, 100))
    assert base.sql()[1] == [1, 2]


def test_oversized_filter_and_excessive_nesting_fail_before_encoding() -> None:
    leaf = Q(filter_condition("id", "=", 1))
    expression = leaf
    for _ in range(14):
        expression |= expression
    with pytest.raises(ValueError, match="16384 conditions"):
        FilterItem.filter(expression | leaf)

    expression = leaf
    for _ in range(33):
        expression = ~expression
    with pytest.raises(ValueError, match="32 nested boolean groups"):
        FilterItem.filter(expression)
