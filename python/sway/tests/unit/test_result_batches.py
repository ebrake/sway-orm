"""Native projection, deduplication and attachment against the wire contract."""

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from sway import Field, Model
from sway._msgpack import msgpack
from sway.core import wrapper
from sway.core._psycopg import _columnar
from sway.models.registry import register_table
from sway.queries._result_set import MsgpackResultSet, PostgresResultSet
from sway.queries.mixins.execution import _merge_relation_columns


def _joined_rows(typed=True):
    cursor: Any = SimpleNamespace(
        description=[
            SimpleNamespace(name=name, type_code=oid)
            for name, oid in (
                ("id", 20),
                ("parent__cost", 1700),
                ("parent__key", 3802),
                ("parent__next__id", 20),
            )
        ]
    )
    meta = {
        "types": None,
        "encodings": {},
        "relations": [
            {
                "prefix": "parent",
                "fields": ["cost", "key"],
                "types": [None, None],
                "wire_indices": [],
                "pk_index": 1,
            },
            {
                "prefix": "parent__next",
                "fields": ["id"],
                "types": [None],
                "wire_indices": [],
                "pk_index": 0,
            },
        ],
    }
    return _columnar(
        cursor,
        [
            (1, Decimal("1.230"), {"a": 1}, 10),
            (2, Decimal("9.90"), {"a": 1}, 10),
            (3, None, None, None),
            (4, Decimal("2.50"), [1, 2], None),
        ],
        meta,
        typed=typed,
    )


@pytest.mark.parametrize("typed", [False, True])
def test_split_join_preserves_wire_keys_and_first_seen_order(typed):
    payload = _joined_rows(typed)
    relation = payload[2]["parent"]
    first, second = msgpack.packb({"a": 1}), msgpack.packb([1, 2])
    assert relation["refs"] == [first, first, None, second]
    assert list(relation["data"]) == [first, second]
    assert relation["data"][first] == ["1.230", {"a": 1}]
    assert ("kinds" in relation) is typed
    wire = MsgpackResultSet(
        msgpack.unpackb(msgpack.packb(payload), strict_map_key=False)
    )
    native = PostgresResultSet(payload)
    expected = wire.dicts(wire.columns)
    _merge_relation_columns(expected, wire, wire.relation_prefixes)
    actual = native.joined_dicts(native.columns)
    assert actual == expected
    assert list(actual[0]) == ["id", "parent__cost", "parent__key", "parent__next__id"]
    assert actual[1]["parent__cost"] == (Decimal("1.230") if typed else "1.230")
    assert actual[2]["parent__key"] is None
    assert actual[0]["parent__key"] is actual[1]["parent__key"]
    assert native.relation("parent") is native.relation("parent")
    nested = native.nested_relation("parent__next", "parent")
    assert nested is not None and len(nested) == 4
    assert nested[2] == [0, None]
    assert nested[3].by_root() == [0, 0, None, None]


def test_conflicting_child_keeps_ordered_root_references():
    data = _joined_rows()
    data[2]["parent__next"]["refs"][0] = None
    result = PostgresResultSet(data)
    assert result.nested_relation("parent__next", "parent") is None
    child = result.relation("parent__next")
    assert child is not None
    assert child[2] == [None, 0, None, None]


def test_physical_projection_preserves_duplicate_keys_and_skips_columns(monkeypatch):
    rows = [(1, "a", 2), (3, "b", None)]
    result = PostgresResultSet([["id", "label", "id"], rows])
    project = Mock(wraps=wrapper._project_dicts)
    monkeypatch.setattr(wrapper, "_project_dicts", project)
    assert result.project_dicts(["first", None, "last"]) == [
        {"first": 1, "last": 2},
        {"first": 3, "last": None},
    ]
    project.assert_called_once()
    assert result.dicts(result.columns) == [
        {"id": 2, "label": "a"},
        {"id": None, "label": "b"},
    ]
    assert result.tuples([2, None, 0]) == [(2, None, 1), (None, None, 3)]
    assert result.column(1) == ["a", "b"]
    assert result.project_dicts([None] * 3) == [{}, {}]
    with pytest.raises(ValueError, match="projection width"):
        result.project_dicts(["one"])


class BatchParent(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True


class BatchRoot(Model):
    id: int = Field(db_pk=True)
    parent: BatchParent | None = None

    class Meta:
        is_table = True


@pytest.mark.asyncio
async def test_plain_join_attaches_models_once_per_batch(monkeypatch):
    register_table(BatchParent, overwrite=True)
    register_table(BatchRoot, overwrite=True)

    class Client:
        async def execute(self, ir):
            pytest.fail("unexpected MessagePack request")

        async def execute_rows(self, ir):
            return PostgresResultSet(
                [
                    ["id", "parent_id"],
                    [[1, 42], [2, 42], [3, None]],
                    {
                        "parent": {
                            "columns": ["id"],
                            "data": {42: [42]},
                            "refs": [42, 42, None],
                        }
                    },
                ]
            )

    attach = Mock(wraps=wrapper._attach_join)
    monkeypatch.setattr(wrapper, "_attach_join", attach)
    first, second, orphan = await BatchRoot.join("parent").all(client=Client())
    attach.assert_called_once()
    assert first.parent is second.parent
    assert first.parent is not None
    assert first.parent.id == getattr(first, "parent_id") == 42
    assert orphan.parent is None
    assert all("parent" in obj.model_fields_set for obj in (first, second, orphan))
