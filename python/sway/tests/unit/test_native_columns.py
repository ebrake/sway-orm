"""Native typed reads need neither wire text nor a second validation pass."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from sway.core import _psycopg as driver
from sway.queries._result_set import MsgpackResultSet, PostgresResultSet


def project(oids, rows, *, native=True, encodings=None, relations=None):
    columns = [
        SimpleNamespace(name=f"v{i}", type_code=oid) for i, oid in enumerate(oids)
    ]
    return driver._columnar(
        cast(Any, SimpleNamespace(description=columns)),
        rows,
        {"types": {}, "encodings": encodings or {}, "relations": relations or []},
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
