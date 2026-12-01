"""Basic tests for new API features."""

from __future__ import annotations

import pytest

from sway import Avg, Coalesce, Concat, Count, Max, Min, Model, Q, RawSQL, Sum
from sway.models.registry import register_table


class TestIndexNullsDistinct:
    @pytest.mark.parametrize("nulls_distinct", [None, True, False])
    def test_stores_option(self, nulls_distinct):
        from sway import Index

        index = Index(["email"], unique=True, nulls_distinct=nulls_distinct)
        assert index.fields == ("email",)
        assert index.nulls_distinct is nulls_distinct
        assert Index(["email"]).nulls_distinct is None

    def test_requires_unique(self):
        from sway import Index

        with pytest.raises(ValueError, match="nulls_distinct requires unique=True"):
            Index(["email"], nulls_distinct=False)
        assert Index(["email"], nulls_distinct=True).unique is False


class SampleModel(Model):
    """Sample model for new features."""

    id: int
    name: str
    age: int | None = None
    status: str = "active"
    views: int = 0

    class Meta:
        is_table = True
        table_name = "sample_model"


@pytest.fixture(autouse=True)
def _register_models():
    """Re-register module-level models after cleanup_registry clears them."""
    register_table(SampleModel, overwrite=True)


def test_q_expressions():
    """Test Q expression creation."""
    q1 = Q(age__gte=18)
    q2 = Q(status="active")

    # AND
    combined_and = q1 & q2
    assert combined_and is not None

    # OR
    combined_or = q1 | q2
    assert combined_or is not None

    # NOT
    negated = ~q1
    assert negated is not None


def test_aggregates():
    """Test aggregate function creation."""
    count_agg = Count("id")
    assert count_agg.func_name == "count"

    sum_agg = Sum("views")
    assert sum_agg.func_name == "sum"

    avg_agg = Avg("age")
    assert avg_agg.func_name == "avg"

    max_agg = Max("age")
    assert max_agg.func_name == "max"

    min_agg = Min("age")
    assert min_agg.func_name == "min"


def test_concat():
    """Test Concat expression."""
    concat = Concat("first_name", "last_name", separator=" ")
    assert concat._expr["name"] == "concat_ws"
    assert concat._expr["args"][0]["value"] == " "


def test_coalesce():
    """Test Coalesce expression."""
    coalesce = Coalesce("nickname", "username", "email")
    assert coalesce._expr["type"] == "func"
    assert coalesce._expr["name"] == "coalesce"
    assert len(coalesce._expr["args"]) == 3


def test_raw_sql():
    """Test RawSQL expression."""
    raw = RawSQL("COUNT(*) > 10")
    assert raw._expr == {"type": "raw", "sql": "COUNT(*) > 10"}


def test_query_introspection():
    """Test sql() and query() methods."""
    query = SampleModel.filter(age__gte=18)
    sql, params = query.sql()
    assert isinstance(sql, str)
    assert isinstance(params, list)

    query_ir = query.query()
    assert isinstance(query_ir, dict)
    assert query_ir["op"] == "select"


def test_query_methods():
    """Test that new query methods exist."""
    # Start a query on the model
    query = SampleModel.filter()

    # Check methods exist
    assert hasattr(query, "exclude")
    assert hasattr(query, "exists")
    assert hasattr(query, "increment")
    assert hasattr(query, "annotate")
    assert hasattr(query, "group_by")
    assert hasattr(query, "having")
    assert hasattr(query, "sum")
    assert hasattr(query, "avg")
    assert hasattr(query, "max")
    assert hasattr(query, "min")
    assert hasattr(query, "union")
    assert hasattr(query, "union_all")
    assert hasattr(query, "explain")


def test_class_query_methods():
    """Query entry points are exposed on model classes."""
    assert callable(SampleModel.bulk_create)
    assert callable(SampleModel.filter)
    assert callable(SampleModel.all)
    assert callable(SampleModel.get)
    assert callable(SampleModel.get_or_create)
    assert callable(SampleModel.update_or_create)
    assert callable(SampleModel.create)
    assert not hasattr(SampleModel, "objects")

    query = SampleModel.filter(id=1)
    assert callable(query.update)
    assert callable(query.delete)
    assert callable(query.increment)


def test_query_method_does_not_shadow_inherited_field_defaults():
    class Entry(SampleModel):
        count: int

    class Derived(Entry):
        pass

    assert Entry.model_fields["count"].is_required()
    assert Derived.model_fields["count"].is_required()
    assert not hasattr(Entry, "count")
    assert not hasattr(Derived, "count")
    assert Derived.query().model_class is Derived


def test_model_methods():
    """Test that new model methods exist."""
    # Check methods exist on class
    assert hasattr(SampleModel, "refresh")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
