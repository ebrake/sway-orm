"""Batch preparation preserves the single-row write contract and callback order."""

from collections.abc import Mapping
from unittest.mock import Mock

import pytest
from pydantic import field_serializer, model_serializer

from sway import Field, Model
from sway.core import wrapper
from sway.core.types import TYPE_REGISTRY, TypeDescriptor
from sway.exceptions import ManagerError
from sway.models import serializers
from sway.queries.insert import InsertQuery
from sway.queries.mixins import mutation
from sway.tests.helpers import StubExecuteClient


class BatchRecord(Model):
    id: int | None = Field(default=None, db_pk=True, db_column="record_id")
    label: str = Field(default="fallback", db_column="display_name")
    note: str | None = None
    alias: str | None = Field(default=None, exclude_if=lambda v: v is None)

    class Meta:
        is_table = True


class ListPairs(Mapping):
    """A custom mapping whose items() yields lists, not tuples."""

    def __init__(self, data):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def items(self):
        return [[key, value] for key, value in self._data.items()]


class PairsRecord(Model):
    id: int | None = Field(default=None, db_pk=True, db_column="record_id")
    label: str = Field(default="fallback", db_column="display_name")
    note: str | None = None

    @model_serializer(mode="wrap")
    def as_pairs(self, handler):
        return ListPairs(handler(self))

    class Meta:
        is_table = True


@pytest.mark.asyncio
async def test_bulk_create_prepares_and_serializes_each_batch_once(monkeypatch):
    prepare = Mock(wraps=mutation._insert_payloads)
    encode = Mock(wraps=wrapper.serialize_bulk_insert)
    monkeypatch.setattr(mutation, "_insert_payloads", prepare)
    monkeypatch.setattr(wrapper, "serialize_bulk_insert", encode)
    stub = StubExecuteClient([
        {"affected": 2, "inserted_ids": [1, 2]},
        {"affected": 1, "inserted_ids": [3]},
    ])

    rows = await BatchRecord.bulk_create(
        [BatchRecord(), {"label": "second", "note": None}, {"id": 3, "note": "last"}],
        client=stub,
        batch_size=2,
    )

    assert prepare.call_count == encode.call_count == 2
    assert [call["bulk_values"] for call in stub.calls] == [
        [{"display_name": "fallback"}, {"display_name": "second", "note": None}],
        [{"record_id": 3, "display_name": "fallback", "note": "last"}],
    ]
    assert [row.id for row in rows] == [1, 2, 3]
    assert "note" not in rows[0].model_fields_set
    assert rows[1].model_fields_set == {"id", "label", "note"}


@pytest.mark.asyncio
async def test_bulk_create_stops_at_first_empty_payload():
    events = []

    class SparseRecord(Model):
        id: int | None = Field(default=None, db_pk=True)
        label: str | None = None

        @field_serializer("label")
        def record(self, value):
            events.append(value)
            return value

        class Meta:
            is_table = True

    stub = StubExecuteClient([])
    with pytest.raises(ManagerError, match="empty payload"):
        await SparseRecord.bulk_create(
            [{"label": "first"}, {}, {"label": "last"}], client=stub
        )
    assert events == ["first", None]
    assert not stub.calls


@pytest.mark.asyncio
async def test_bulk_update_filters_before_aliasing_and_marks_only_written_rows(monkeypatch):
    encode = Mock(wraps=wrapper.serialize_bulk_update)
    monkeypatch.setattr(wrapper, "serialize_bulk_update", encode)
    stub = StubExecuteClient([{"affected": 1}])
    missing_key = BatchRecord(alias="skip")
    empty = BatchRecord(id=1)
    present = BatchRecord(id=2, alias="include")
    present.model_fields_set.remove("alias")

    assert await BatchRecord.bulk_update(
        [missing_key, empty, present], ["alias"], client=stub
    ) == 1
    assert encode.call_count == 1
    assert stub.calls[0]["bulk_update"]["rows"] == [
        {"filters": {"record_id": 2}, "values": {"alias": "include"}}
    ]
    assert "alias" in present.model_fields_set
    assert "alias" not in empty.model_fields_set


@pytest.mark.asyncio
async def test_bulk_update_runs_custom_serializers_in_row_order(monkeypatch):
    events = []

    class WatchedRecord(Model):
        id: int = Field(db_pk=True)
        label: str = Field(db_column="display_name")

        @field_serializer("label")
        def record(self, value):
            events.append(("field", value))
            return value.upper()

        class Meta:
            is_table = True

    def replace(value):
        events.append(("registry", value))
        return f"<{value}>"

    monkeypatch.setitem(TYPE_REGISTRY, str, TypeDescriptor("string", replace))
    rows = [WatchedRecord(id=1, label="a"), WatchedRecord(id=1, label="b")]
    stub = StubExecuteClient([{"affected": 1}])
    assert await WatchedRecord.bulk_update(rows, ["label"], client=stub) == 1
    assert events == [("field", "a"), ("registry", "A"), ("field", "b"), ("registry", "B")]
    assert stub.calls[0]["bulk_update"]["rows"] == [
        {"filters": {"id": 1}, "values": {"display_name": "<A>"}},
        {"filters": {"id": 1}, "values": {"display_name": "<B>"}},
    ]


def test_bulk_insert_resolves_alias_collisions_before_serializing(monkeypatch):
    events = []

    def record(value):
        events.append(value)
        return value.upper()

    monkeypatch.setitem(TYPE_REGISTRY, str, TypeDescriptor("string", record))
    rows = [
        {"label": "shadowed", "display_name": "kept"},
        {"note": {"__expr__": "data"}},
    ]
    assert InsertQuery(BatchRecord).bulk_values(rows).to_ir()["bulk_values"] == [
        {"display_name": "KEPT"},
        {"note": {"__expr__": "DATA"}},
    ]
    assert events == ["kept", "data"]


@pytest.mark.asyncio
async def test_bulk_create_unpacks_any_pair_from_custom_mapping_items():
    rows = [PairsRecord(), PairsRecord(label="second", note=None)]
    expected = [{"label": "fallback"}, {"label": "second", "note": None}]

    assert [serializers._dump_insert_data(row) for row in rows] == expected
    assert serializers._insert_payloads(PairsRecord, rows) == expected
    pairs = ListPairs({"label": "direct", "note": None})
    assert InsertQuery(PairsRecord).bulk_values([pairs]).to_ir()["bulk_values"] == [
        {"display_name": "direct", "note": None}
    ]

    stub = StubExecuteClient([{"affected": 2, "inserted_ids": [1, 2]}])
    created = await PairsRecord.bulk_create(rows, client=stub)
    assert stub.calls[0]["bulk_values"] == [
        {"display_name": "fallback"},
        {"display_name": "second", "note": None},
    ]
    assert [row.id for row in created] == [1, 2]
