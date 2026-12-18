"""Plain models batch together. User callbacks retain their original ordering."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError, field_serializer

from sway import Field, Model
from sway.models.db_schema import _database_schemas
from sway.models.registry import register_table
from sway.queries.mixins import execution
from sway.tests.helpers import StubExecuteClient


class SimpleBatchRow(Model):
    id: int | None = Field(default=None, db_pk=True)
    label: str = Field(db_column="title")
    note: str | None = None

    class Meta:
        is_table = True


class BatchChild(Model):
    id: int = Field(db_pk=True)
    parent: SimpleBatchRow | None = None

    class Meta:
        is_table = True


@pytest.mark.asyncio
async def test_batch_validation_and_serialization_use_one_call(monkeypatch):
    schemas = _database_schemas(SimpleBatchRow)
    assert schemas.batch_serializer is not None
    assert schemas.key_validator is not None
    serializer = Mock(wraps=schemas.batch_serializer)
    keys = Mock(wraps=schemas.key_validator)
    monkeypatch.setattr(schemas, "batch_serializer", serializer)
    monkeypatch.setattr(schemas, "key_validator", keys)
    client = StubExecuteClient(
        [{"affected": 2, "inserted_ids": ["1", "2"]}, {"affected": 2}]
    )
    rows = await SimpleBatchRow.bulk_create(
        [{"label": "left"}, {"label": "right", "note": None}], client=client
    )
    assert [obj.id for obj in rows] == [1, 2]
    assert client.calls[0]["bulk_values"] == [
        {"title": "left"},
        {"title": "right", "note": None},
    ]
    keys.validate_python.assert_called_once_with(["1", "2"])
    assert serializer.to_python.call_count == 1
    await SimpleBatchRow.bulk_update(rows, ["label"], client=client)
    assert serializer.to_python.call_count == 2


def test_invalid_generated_key_reports_first_scalar_failure():
    schemas = _database_schemas(SimpleBatchRow)
    with pytest.raises(ValidationError) as single:
        schemas.key_adapter.validate_python("bad")
    with pytest.raises(ValidationError) as batch:
        schemas.validate_keys([1, "bad", "ignored"])
    assert batch.value.errors() == single.value.errors()
    assert batch.value.title == single.value.title


@pytest.mark.asyncio
async def test_join_validates_unique_rows_in_one_batch(monkeypatch):
    for model in (SimpleBatchRow, BatchChild):
        register_table(model, overwrite=True)
    validate = Mock(wraps=execution._validate_db_rows)
    monkeypatch.setattr(execution, "_validate_db_rows", validate)
    data = {
        "parent": {
            "columns": ["id", "label", "note"],
            "data": {2: [2, "a", None], 3: [3, "b", None]},
            "refs": [2, 2, 3],
        }
    }
    client = StubExecuteClient([[["id", "parent_id"], [[1, 2], [2, 2], [3, 3]], data]])
    rows = await BatchChild.join("parent").all(client=client)
    assert rows[0].parent is rows[1].parent
    assert rows[2].parent is not rows[0].parent
    assert [
        len(call.args[1])
        for call in validate.call_args_list
        if call.args[0] is SimpleBatchRow
    ] == [2]


@pytest.mark.asyncio
async def test_hooked_models_serialize_only_until_empty_payload():
    events = []

    class CustomBatchRow(Model):
        id: int | None = Field(default=None, db_pk=True)
        label: str | None = None

        @field_serializer("label")
        def log(self, value):
            events.append(value)
            return value

        class Meta:
            is_table = True

    from sway.exceptions import ManagerError

    with pytest.raises(ManagerError, match="empty payload"):
        await CustomBatchRow.bulk_create(
            [{"label": "one"}, {}, {"label": "two"}], client=StubExecuteClient([])
        )
    assert events == ["one", None]


def test_rebuild_invalidates_list_schemas():
    before = _database_schemas(SimpleBatchRow)
    SimpleBatchRow.model_rebuild(force=True)
    after = _database_schemas(SimpleBatchRow)
    assert before.batch_serializer is not after.batch_serializer
    assert before.key_validator is not after.key_validator
