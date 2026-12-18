"""The execution compiler sees the UUID array shape, Psycopg gets the values."""

from copy import deepcopy
from uuid import UUID

import pytest

from sway import Field, Model
from sway._msgpack import msgpack
from sway.core import wrapper
from sway.core._parameters import UUIDQuery, pack_query
from sway.core._psycopg import _bind_params, _query_shape
from sway.core._result_arrays import ArrayRequest
from sway.core.types import TYPE_REGISTRY, TypeDescriptor


class Record(Model):
    id: UUID = Field(db_pk=True, db_column="record_id")
    text: str

    class Meta:
        is_table = True
        table_name = "native_param_records"


class DottedRecord(Model):
    id: UUID = Field(db_pk=True, db_column="legacy.id")
    code: str = Field(db_column="legacy.code")
    other: UUID = Field(db_column="records.legacy.code")

    class Meta:
        is_table = True
        table_name = "records"


def _prepare(packed):
    sql, tagged, metadata = wrapper.prepare_postgres(_query_shape(packed))
    return sql, _bind_params(packed, tagged), metadata


def test_query_shape_and_native_values():
    ids = [UUID(int=n) for n in range(1, 1001)]
    source = list(ids)
    query = Record.filter(id__in=iter(source)).limit(5).offset(2)
    source.clear()
    ir = query.to_ir()
    assert ir["filter_tree"]["value"] == list(map(str, ids))
    full = msgpack.packb(ir)
    assert query.sql(with_types=True) == wrapper.render_sql_debug(full, with_types=True)
    packed = pack_query(ir)
    assert isinstance(packed, UUIDQuery)
    assert len(packed.shape) < 1024
    other = pack_query(Record.filter(id__in=ids[-1:]).limit(5).offset(2).to_ir())
    assert isinstance(other, UUIDQuery)
    assert packed.shape == other.shape
    assert _prepare(packed) == _prepare(full)
    _, params, _ = _prepare(packed)
    assert all(a is b for a, b in zip(params[0], ids, strict=True))
    assert _prepare(pack_query(deepcopy(ir))) == _prepare(full)


def test_uuid_in_preserves_array_result_hints():
    class TaggedRecord(Model):
        id: UUID = Field(db_pk=True)
        tags: list[str] = Field(db_type="TEXT")

        class Meta:
            is_table = True
            table_name = "native_param_tagged_records"

    packed = pack_query(TaggedRecord.filter(id__in=[UUID(int=1)]).to_ir())
    assert isinstance(packed, UUIDQuery)
    assert isinstance(packed.shape, ArrayRequest)
    assert packed.shape.columns == {"tags": True}


def test_dotted_uuid_column_uses_native_values():
    ir = DottedRecord.filter(id__in=[UUID(int=1), UUID(int=2)]).to_ir()
    packed = pack_query(ir)
    assert isinstance(packed, UUIDQuery)
    assert _prepare(packed) == _prepare(msgpack.packb(ir))


def test_qualified_text_column_does_not_use_namesake_uuid_type():
    ids = [UUID(int=1), UUID(int=2)]
    ir = DottedRecord.filter(code__in=ids).to_ir()
    assert ir["filter_tree"]["column"] == "records.legacy.code"
    packed = pack_query(ir)
    assert packed == msgpack.packb(ir)
    assert _prepare(packed)[1] == [list(map(str, ids))]


def test_changed_ir_never_reuses_old_uuids():
    ids = [UUID(int=1), UUID(int=2)]
    ir = Record.filter(id__in=ids).to_ir()
    before = pack_query(ir)
    ir["filter_tree"]["value"].reverse()
    after = pack_query(ir)
    assert isinstance(after, bytes)
    assert _prepare(before)[1] == [ids]
    assert _prepare(after)[1] == [ids[::-1]]


def test_other_shapes_keep_complete_wire_values():
    ids = [UUID(int=1), UUID(int=2)]
    base = Record.filter(id__in=ids)
    for query in (
        Record.filter(id__in=[]),
        Record.filter(id__in=[ids[0], str(ids[1])]),
        Record.filter(text__in=ids),
        base.filter(text="other"),
        base.union(Record.filter(id__in=ids[::-1])),
    ):
        ir = query.to_ir()
        assert pack_query(ir) == msgpack.packb(ir)


def test_uuid_serializer_override(monkeypatch):
    replacement = UUID(int=2)
    monkeypatch.setitem(
        TYPE_REGISTRY, UUID, TypeDescriptor("uuid", lambda _: str(replacement))
    )
    ir = Record.filter(id__in=[UUID(int=1)]).to_ir()
    assert pack_query(ir) == msgpack.packb(ir)
    assert _prepare(pack_query(ir))[1] == [[replacement]]


@pytest.mark.parametrize("count", [0, 2])
def test_unexpected_array_layout_fails_before_execution(count):
    packed = pack_query(Record.filter(id__in=[UUID(int=1)]).to_ir())
    assert isinstance(packed, UUIDQuery)
    _, tagged, _ = wrapper.prepare_postgres(packed.shape)
    with pytest.raises(ValueError, match="array bind"):
        _bind_params(packed, tagged * count)
