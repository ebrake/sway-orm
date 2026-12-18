"""Native prefetch attachment and traversal across relation levels."""

from unittest.mock import Mock

import pytest

from sway import Field, Model
from sway.core import wrapper
from sway.exceptions import FieldLookupError
from sway.models.registry import register_table
from sway.models.utils import _LoadedFieldsSet
from sway.queries.mixins.execution import _attach_prefetch, _prefetch_key
from sway.tests.helpers import StubExecuteClient


class BatchLeaf(Model):
    id: int = Field(db_pk=True)
    branch_id: int

    class Meta:
        is_table = True


class BatchBranch(Model):
    id: int = Field(db_pk=True)
    tree_id: int
    leaves: list[BatchLeaf] = Field(db_reverse_fk="branch_id")

    class Meta:
        is_table = True


class BatchTree(Model):
    id: int = Field(db_pk=True)
    branches: list[BatchBranch] = Field(db_reverse_fk="tree_id")

    class Meta:
        is_table = True


@pytest.mark.asyncio
async def test_nested_reverse_uses_one_batch_per_level_and_independent_lists(monkeypatch):
    for model in (BatchTree, BatchBranch, BatchLeaf):
        register_table(model, overwrite=True)
    attach = Mock(wraps=wrapper._prefetch_attach)
    nested = Mock(wraps=wrapper._prefetch_nested)
    monkeypatch.setattr(wrapper, "_prefetch_attach", attach)
    monkeypatch.setattr(wrapper, "_prefetch_nested", nested)
    stub = StubExecuteClient([
        (["id"], [[1], [1], [2], [3], [4]]),
        (["id", "tree_id"], [[5, 2], [6, 1], [7, 2]]),
        (["id", "branch_id"], [[10, 5], [11, 6], [12, 7]]),
    ])
    first, repeated, second, empty, other = await BatchTree.prefetch(
        "branches__leaves"
    ).all(client=stub)
    assert attach.call_count == 2
    assert nested.call_count == 1
    # Recurse over groups in first-seen child-key order, once per group,
    # even when two parents have the same key.
    assert [obj.id for obj in attach.call_args.args[0]] == [5, 7, 6]
    assert first.branches is not repeated.branches
    assert first.branches[0] is repeated.branches[0]
    assert first.branches[0].leaves[0].id == 11
    assert [b.leaves[0].id for b in second.branches] == [10, 12]
    assert empty.branches == other.branches == []
    assert empty.branches is not other.branches
    assert "branches" not in first.model_fields_set


def test_custom_descriptors_receive_copies_and_nested_traversal_reads_back(monkeypatch):
    calls = []

    class Replacement:
        def __set__(self, obj, values):
            calls.append(obj)
            obj.__dict__["replacement"] = tuple(reversed(values))
            values.clear()

        def __get__(self, obj, owner):
            return self if obj is None else obj.__dict__["replacement"]

    owners = [BatchTree(id=1), BatchTree(id=2)]
    group: list[Model] = [BatchBranch(id=i, tree_id=1) for i in (4, 5)]
    monkeypatch.setattr(BatchTree, "branches", Replacement(), raising=False)
    _attach_prefetch(owners, [group, group], BatchTree, "branches")
    assert calls == owners
    assert len(group) == 2
    assert wrapper._prefetch_nested(owners, "branches") == list(reversed(group)) * 2


def test_prefetch_checks_partial_projection_even_after_a_complete_parent():
    complete = BatchTree(id=1)
    partial = BatchTree(id=2)
    object.__setattr__(partial, "__pydantic_fields_set__", _LoadedFieldsSet())
    with pytest.raises(FieldLookupError, match="requires selecting 'id'"):
        _prefetch_key(BatchTree, None, [complete, partial])
    partial.model_fields_set.add("id")
    assert _prefetch_key(BatchTree, None, [complete, partial]).name == "id"


def test_inconsistent_attachment_size_is_rejected():
    with pytest.raises(ValueError, match="one prefetch group per parent"):
        wrapper._prefetch_attach([BatchTree(id=1)], [], "branches")
