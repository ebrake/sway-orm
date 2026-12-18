"""Regression tests for native Q resolution and shared predicate prefixes."""

import pickle
from copy import deepcopy
from datetime import date

import pytest

from sway import Count, Field, Model, Q
from sway.core.ir import filter_condition, filter_or
from sway.core.types import TYPE_REGISTRY, TypeDescriptor
from sway.queries import q as filters


class NativeFilterItem(Model):
    id: int = Field(db_pk=True)
    score: int | None = Field(default=None, db_column="rank")
    stamp: date
    name: str

    class Meta:
        is_table = True


def test_repeated_comparisons_use_one_lookup_per_key(monkeypatch):
    calls = []
    original = filters._resolve_lookup

    def resolve(model, key):
        calls.append(key)
        return original(model, key)

    monkeypatch.setattr(filters, "_resolve_lookup", resolve)
    expr = Q()
    for n in range(1000):
        expr |= Q(score__gte=n) & Q(id=n + 1)
    tree = NativeFilterItem.filter(expr).to_ir()["filter_tree"]
    assert calls == ["score__gte", "id"]
    assert tree["conditions"][42]["conditions"] == [
        filter_condition("score", ">=", 42, column="rank"),
        filter_condition("id", "=", 43, not_null=True),
    ]


def test_native_and_python_grouping_match(monkeypatch):
    expr = ~(
        (Q(id=1, score=3) & Q() & Q(score=None) & Q(score=7))
        | (Q(stamp__year=2026) & ~Q(score__in=[None, 2]))
        | Q(name__startswith="s%")
        | (Q() & ~Q())
    )
    query = NativeFilterItem.filter(expr).exclude(id=2).filter(id__lt=9)
    native = query.to_ir()
    monkeypatch.setattr(filters, "_resolve_filter", None)
    monkeypatch.setattr(filters, "_finish_filter", None)
    reference = NativeFilterItem.filter(expr).exclude(id=2).filter(id__lt=9)
    assert native == reference.to_ir()


def test_serializer_can_change_registry_mid_tree(monkeypatch):
    calls = []

    class Switch:
        pass

    def convert(value):
        calls.append(value)
        if value == 4:
            raise ValueError("four")
        return str(value)

    def switch(_):
        monkeypatch.setitem(TYPE_REGISTRY, int, TypeDescriptor("numeric", convert))
        return 2

    monkeypatch.setitem(TYPE_REGISTRY, Switch, TypeDescriptor("generic", switch))
    expr = (
        Q(score=0)
        | Q(score=1)
        | Q(score=Switch())
        | Q(score=3)
        | Q(score=4)
        | Q(score=5)
    )
    with pytest.raises(ValueError, match="four"):
        NativeFilterItem.filter(expr)
    assert calls == [3, 4]


def test_non_comparison_lookups_and_subclasses_do_not_use_templates():
    class Custom(Q):
        def _ensure_node(self, model_class=None, query=None):
            return filter_condition("score", "=", 100)

    expr = Q(score=1) | Custom(score=2) | Q(score=None) | Q(score=3)
    expr |= Q(name__contains="a") | Q(name__contains="b")
    node = expr.to_filter_node(NativeFilterItem)
    assert node is not None
    children = node["conditions"]
    assert [child["value"] for child in children] == [1, 100, None, 3, "%a%", "%b%"]
    assert children[2]["operator"] == "IS NULL"


def test_clones_share_where_and_having_prefixes_until_materialization():
    base = (
        NativeFilterItem.filter(id=1)
        .annotate(total=Count("id"))
        .group_by("id")
        .having(total__gt=1)
    )
    query = base
    for n in range(2, 1001):
        previous = query
        query = query.filter(score=n).having(total__lt=n)
        assert query._filter_chain is not None and previous._filter_chain is not None
        assert query._having is not None and previous._having is not None
        assert query._filter_chain.head[0] is previous._filter_chain.head
        assert query._having.head[0] is previous._having.head
    for key in ("filter_tree", "having"):
        assert base.to_ir()[key]["type"] == "condition"
        assert [node["value"] for node in query.to_ir()[key]["conditions"]] == list(
            range(1, 1001)
        )


def test_size_checks_count_expanded_leaves_and_complete_clauses():
    expr = Q(stamp__year=2026)
    for _ in range(13):
        expr |= expr
    where = NativeFilterItem.filter(expr)
    assert len(where.to_ir()["filter_tree"]["conditions"]) == 8192
    with pytest.raises(ValueError, match="16384 conditions"):
        where.filter(id=1).to_ir()
    with pytest.raises(ValueError, match="16384 conditions"):
        NativeFilterItem.filter(expr | Q(id=1))
    nested = Q(id=1)
    for _ in range(32):
        nested = ~nested
    assert NativeFilterItem.filter(nested).to_ir()["filter_tree"]["type"] == "not"
    with pytest.raises(ValueError, match="32 nested"):
        NativeFilterItem.exclude(nested).to_ir()


@pytest.fixture(params=["native", "python"])
def filter_backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(filters, "_resolve_filter", None)
        monkeypatch.setattr(filters, "_finish_filter", None)
    else:
        assert filters._finish_filter is not None


def test_filter_tree_accepts_and_exposes_ir_nodes(filter_backend):
    base = NativeFilterItem.filter(id=1).filter(score=2)
    tree = base._build_filter_tree()
    query = NativeFilterItem.filter(id=99)
    query._filter_tree = tree
    assert query.to_ir()["filter_tree"] == tree

    branch = query.exclude(id=3)
    excluded = base.exclude(id=3).to_ir()["filter_tree"]
    assert branch._filter_tree is not None
    assert branch._filter_tree == excluded
    cursor = filter_condition("id", ">", 4)
    branch._filter_tree = filter_or(branch._filter_tree, cursor)
    expected = filter_or(excluded, cursor)
    assert branch.to_ir()["filter_tree"] == expected
    assert branch.filter(id=5).to_ir()["filter_tree"]["conditions"][0] == expected
    branch._filter_tree = None
    assert branch._build_filter_tree() is None
    assert query._filter_tree == tree


def test_long_chains_round_trip_without_recursion(filter_backend):
    query = NativeFilterItem.filter(id=0).annotate(total=Count("id")).group_by("id")
    query = query.having(total__gt=0)
    for n in range(1, 16_384):
        query = query.filter(id=n) if n % 2 else query.exclude(id=n)
        query = query.having(total__gt=n)

    expected = query.to_ir()
    for restored in (deepcopy(query), pickle.loads(pickle.dumps(query))):
        assert restored.to_ir() == expected
        tree = restored._filter_tree
        assert tree is not None
        tree["conditions"][0]["value"] = -1
        assert restored.to_ir()["filter_tree"]["conditions"][0]["value"] == -1
        assert query.to_ir()["filter_tree"]["conditions"][0]["value"] == 0
