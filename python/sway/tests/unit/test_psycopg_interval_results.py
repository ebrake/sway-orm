"""interval result columns in the psycopg backend (`_columnar`).

psycopg loads an `interval` as a `timedelta`. Results carry it as an ISO 8601
duration, with or without kinds, and a result set with kinds reads it back as
a `timedelta`.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import msgpack
import pytest

from sway.core._psycopg import _columnar
from sway.queries._result_set import MsgpackResultSet

INTERVAL, INTERVAL_ARRAY = 1186, 1187


def _cursor(**columns: int) -> SimpleNamespace:
    return SimpleNamespace(
        description=[
            SimpleNamespace(name=name, type_code=oid) for name, oid in columns.items()
        ]
    )


def _metadata() -> dict[str, Any]:
    return {"types": None, "encodings": {}, "relations": []}


ROWS = [
    (timedelta(days=1, seconds=3), [timedelta(microseconds=-1), None]),
    (None, None),
]


@pytest.mark.parametrize("typed", [False, True])
def test_intervals_read_as_iso_durations(typed: bool) -> None:
    result = _columnar(
        _cursor(d=INTERVAL, ds=INTERVAL_ARRAY), ROWS, _metadata(), typed=typed
    )
    assert result[1] == [
        ["P1DT3.000000S", ["-P0DT0.000001S", None]],
        [None, None],
    ]
    if typed:
        assert result[3] == ["timedelta", "timedelta[]"]


def test_result_sets_with_kinds_read_intervals_as_timedeltas() -> None:
    data = _columnar(
        _cursor(d=INTERVAL, ds=INTERVAL_ARRAY), ROWS, _metadata(), typed=True
    )
    result = MsgpackResultSet(msgpack.unpackb(msgpack.packb(data)))
    assert result.dicts(result.columns) == [
        {"d": timedelta(days=1, seconds=3), "ds": [timedelta(microseconds=-1), None]},
        {"d": None, "ds": None},
    ]
