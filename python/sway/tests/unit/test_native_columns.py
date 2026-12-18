"""Native typed reads need neither wire text nor a second validation pass."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from sway.core import _psycopg as driver
from sway.queries._result_set import MsgpackResultSet, PostgresResultSet


def project(oids, rows, *, native=True, types=None, encodings=None, relations=None):
    columns = [
        SimpleNamespace(name=f"v{i}", type_code=oid) for i, oid in enumerate(oids)
    ]
    return driver._columnar(
        cast(Any, SimpleNamespace(description=columns)),
        rows,
        {
            "types": types or {},
            "encodings": encodings or {},
            "relations": relations or [],
        },
        typed=True,
        native=native,
    )


def test_typed_native_scalars_reuse_psycopg_rows(monkeypatch):
    def fail(value):
        pytest.fail(f"unexpected wire conversion of {value!r}")

    monkeypatch.setattr(driver, "_wire", fail)
    row = (
        UUID(int=1),
        Decimal("2.3000"),
        date.today(),
        time(4),
        datetime(2020, 1, 1),
        timedelta(days=-2),
        [[1, 2]],
    )
    rows = [row]
    data = project([2950, 1700, 1082, 1083, 1114, 1186, 3802], rows)
    assert data[1] is rows
    assert data[3] is None
    result = PostgresResultSet(data)
    for i, value in enumerate(row):
        assert result.column(i)[0] is value


@pytest.mark.parametrize("native", [True, False])
def test_unregistered_enum_array_uses_field_type(native):
    literal = '{"needs,review",published}'
    data = project(
        [50001, 50002, 3802],
        [(literal, literal, literal)],
        native=native,
        types={
            "v0": {"kind": "array"},
            "v1": {"kind": "string"},
            "v2": {"kind": "array"},
        },
    )
    assert list(data[1][0]) == [["needs,review", "published"], literal, literal]


def test_utc_and_wire_text_keep_driver_tuples():
    class AlreadyUTC(datetime):
        def astimezone(self, tz=None):
            pytest.fail("already UTC")

    stamp = AlreadyUTC(2026, 1, 1, tzinfo=UTC)
    rows = [(stamp, "text"), (None, None), ("infinity", "{a,b}")]
    data = project([1184, 1043], rows, encodings={"v1": "wire"})
    assert data[1] is rows and data[3] is None
    assert PostgresResultSet(data).column(0) == [stamp, None, "infinity"]
    assert driver._wire(stamp) == "2026-01-01T00:00:00+00:00"


def test_utc_fast_path_checks_every_row_and_column():
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    offset = stamp.astimezone(timezone(timedelta(hours=2)))
    other_zero = stamp.replace(tzinfo=timezone(timedelta(0), "other"))
    rows = [(stamp, stamp), (stamp, offset), (None, other_zero)]
    data = project([1184, 1184], rows)
    values = PostgresResultSet(data).column(1)
    assert values == [stamp] * 3
    assert all(value.tzinfo is UTC for value in values)
    assert rows[1][1] is offset

    rows = [(stamp,), (other_zero,)]
    data = project([1184], rows)
    assert data[1] is not rows
    values = PostgresResultSet(data).column(0)
    assert values == [stamp, stamp]
    assert all(value.tzinfo is UTC for value in values)


def test_native_mixed_projection_matches_wire_and_preserves_scale():
    oids = [2950, 1700, 1184, 1185, 2951, 1182, 1007, 3802, 1187, 1700]
    stamp = datetime(2020, 1, 2, tzinfo=timezone(timedelta(hours=2)))
    rows = [
        (
            UUID(int=42),
            Decimal("1.2300"),
            stamp,
            [None, stamp],
            [UUID(int=4)],
            [date.today(), None, "infinity"],
            [[1, 2]],
            [[1, 2]],
            [timedelta(days=-1)],
            Decimal("1.200"),
        )
    ]

    def read(native):
        return MsgpackResultSet(
            project(oids, rows, native=native, encodings={"v9": "wire"})
        ).tuples(list(range(10)))[0]

    actual = read(True)
    assert actual == read(False)
    assert actual[1].as_tuple().exponent == -4
    assert actual[2].tzinfo is actual[3][1].tzinfo is UTC
    assert actual[6] is None and actual[7] == [[1, 2]]
    assert actual[9] == "1.200"


@pytest.mark.parametrize("native", [True, False], ids=["native", "msgpack"])
def test_wire_encoded_record_array_is_converted_once(native):
    rows = [([("2", "b")],)]
    data = project([2287], rows, native=native, encodings={"v0": "wire"})
    assert data[1][0][0] == [["2", "b"]]


def test_batch_copies_only_changed_rows_and_arrays(monkeypatch):
    from unittest.mock import Mock

    batch = Mock(wraps=driver.wrapper._native_rows)
    monkeypatch.setattr(driver.wrapper, "_native_rows", batch)
    utc = datetime(2026, 1, 1, tzinfo=UTC)
    local = utc.astimezone(timezone(timedelta(hours=-7)))
    day = date(2026, 1, 1)
    stamps = [None, local]
    matrix = [[day]]
    rows = [
        (utc, [utc, None, "infinity"], [day]),
        (local, stamps, matrix),
        (None, None, None),
    ]
    data = project([1184, 1185, 1182], rows)
    batch.assert_called_once()
    assert data[1][0] is rows[0]
    assert data[1][2] is rows[2]
    assert data[1][1][0].tzinfo is UTC
    assert data[1][1][1] == [None, utc]
    assert data[1][1][1][1].tzinfo is UTC
    assert data[1][1][2] is None
    assert stamps[1] is local and matrix == [[day]]


def test_tuple_join_and_converted_row_share_the_first_related_object():
    relation = {
        "fields": ["id", "stamp"],
        "prefix": "r",
        "types": [None, None],
        "wire_indices": [],
        "pk_index": 0,
    }
    utc = datetime(2026, 1, 1, tzinfo=UTC)
    local = utc.astimezone(timezone(timedelta(hours=2)))
    rows = [(1, 5, utc), (2, 5, local), (3, None, None)]
    data = project([20, 20, 1184], rows, relations=[relation])
    result = PostgresResultSet(data)
    assert result.column(0) == [1, 2, 3]
    related_rows = result.relation("r")
    assert related_rows is not None
    _, related, refs = related_rows
    assert refs == [0, 0, None]
    assert related[0]["stamp"] is utc


def test_tagged_join_key_uses_wire_equality():
    relation = {
        "fields": ["id", "uuid"],
        "prefix": "r",
        "types": [None, None],
        "wire_indices": [],
        "pk_index": 0,
    }
    rows = [(i, Decimal(n), UUID(int=i)) for i, n in enumerate(("1.0", "1.00", "1.0"))]

    def read(native):
        return MsgpackResultSet(
            project([20, 1700, 2950], rows, native=native, relations=[relation])
        ).relation("r")

    assert read(True) == read(False)
    assert read(True)[2] == [0, 1, 0]


# Integer arrays exercise the non-wire path by default.
INTEGER_ARRAY = {"kind": "array", "item": {"kind": "big_integer"}}


@pytest.mark.parametrize("text_oid", [25, 1042, 1043])
@pytest.mark.parametrize(
    ("oid", "value"),
    [
        # A native scalar: the projection would reuse psycopg's rows.
        (2950, UUID(int=1)),
        # TIMESTAMPTZ: per-column native conversion.
        (1184, datetime(2020, 1, 1, tzinfo=UTC)),
        # Only plain columns: the rows would pass through unconverted.
        (20, 1),
    ],
)
def test_array_field_in_text_column_parses_with_any_sibling(oid, value, text_oid):
    rows = [(value, "{1,2}"), (value, None)]

    def read(native):
        return MsgpackResultSet(
            project(
                [oid, text_oid], rows, native=native, types={"v1": INTEGER_ARRAY}
            )
        ).tuples([1])

    # Validation converts the items of the parsed text array.
    assert read(True) == read(False) == [(["1", "2"],), (None,)]


def test_array_field_in_text_relation_column_parses():
    relation = {
        "fields": ["id", "tags"],
        "prefix": "r",
        "types": [None, INTEGER_ARRAY],
        "wire_indices": [],
        "pk_index": 0,
    }
    rows = [(1, 5, "{1,2}"), (2, 5, "{1,2}"), (3, 6, None)]

    def read(native):
        return MsgpackResultSet(
            project([20, 20, 25], rows, native=native, relations=[relation])
        ).relation("r")

    assert read(True) == read(False)
    _, related, refs = read(True)
    assert related == [{"id": 5, "tags": ["1", "2"]}, {"id": 6, "tags": None}]
    assert refs == [0, 0, 1]


def test_text_columns_keep_fast_paths_unless_array_parsing_is_needed():
    rows = [(UUID(int=1), "{1,2}")]
    # No array field: psycopg's rows are reused as they are.
    assert project([2950, 25], rows)[1] is rows

    # Wire encoding parses the array but keeps its items as strings.
    def read(native):
        wire = project(
            [2950, 25], rows, native=native, types={"v1": INTEGER_ARRAY},
            encodings={"v1": "wire"},
        )
        return MsgpackResultSet(wire).tuples([1])

    assert read(True) == read(False) == [(["1", "2"],)]


def test_array_result_intent_opts_text_columns_into_list_binding():
    from sway._msgpack import msgpack
    from sway.core._parameters import pack_query
    from sway.core._result_arrays import ArrayRequest, ArrayResultSpec

    ir = {
        "column_types": {
            "v0": ArrayResultSpec({"kind": "string", "length": 50}, True),
            "v1": ArrayResultSpec(INTEGER_ARRAY, False),
        }
    }
    packed = pack_query(ir)
    assert msgpack.unpackb(packed) == {
        "column_types": {
            "v0": {"kind": "list_string", "length": 50},
            "v1": INTEGER_ARRAY,
        }
    }
    metadata = {"types": msgpack.unpackb(packed)["column_types"]}
    assert isinstance(packed, ArrayRequest)
    packed.apply(metadata)
    for native in (True, False):
        rows = [("{a,b}", '{"a":"b"}')]
        result = project(
            [1043, 25], rows, native=native, types=metadata["types"],
            encodings={"v0": "wire", "v1": "wire"},
        )
        assert result[1] == [[["a", "b"], '{"a":"b"}']]


def test_json_merge_preserves_database_field_options():
    from pydantic import Json

    from sway import Field, Model

    class Payload(Model):
        id: int = Field(db_pk=True)
        payload: Json[list[str]] = Field(
            db_type="TEXT", db_column="stored_payload", db_index=True, db_comment="JSON"
        )

        class Meta:
            is_table = True

    meta = Payload._db_meta.field_metadata["payload"]
    assert meta.db_column == "stored_payload"
    assert meta.db_type == "TEXT"
    assert meta.index is True
    assert meta.comment == "JSON"
