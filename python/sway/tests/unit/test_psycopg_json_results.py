"""json and jsonb result columns in the psycopg backend (`_columnar`).

psycopg already loads a JSON value as plain Python data, so it needs no
conversion. In particular a JSON array of arrays is not a multi-dimensional
SQL array, which results carry as `None`.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from sway.core._psycopg import _columnar

UUID_A = UUID("550e8400-e29b-41d4-a716-446655440000")
INT8, UUID_OID, JSON, JSONB, INT4_ARRAY = 20, 2950, 114, 3802, 1007


def _cursor(**columns: int) -> SimpleNamespace:
    return SimpleNamespace(
        description=[
            SimpleNamespace(name=name, type_code=oid) for name, oid in columns.items()
        ]
    )


def _metadata(**overrides: Any) -> dict[str, Any]:
    return {"types": None, "encodings": {}, "relations": [], **overrides}


@pytest.mark.parametrize("typed", [False, True])
def test_json_arrays_of_arrays_are_not_sql_arrays(typed: bool) -> None:
    cursor = _cursor(id=UUID_OID, doc=JSONB, raw=JSON, matrix=INT4_ARRAY)
    rows = [(UUID_A, [[1, 2], []], [1, [2]], [[1, 2], [3, 4]])]
    result = _columnar(cursor, rows, _metadata(), typed=typed)
    assert result[1] == [[str(UUID_A), [[1, 2], []], [1, [2]], None]]


@pytest.mark.parametrize("typed", [False, True])
def test_results_of_plain_and_json_columns_skip_conversion(typed: bool) -> None:
    rows = [(1, [[1]]), (2, {"a": [[2]]})]
    result = _columnar(_cursor(id=INT8, doc=JSONB), rows, _metadata(), typed=typed)
    assert result[1] is rows


def test_wire_encoded_json_still_converts_numbers() -> None:
    """A `Json[...]` or `str` field reads JSON under the wire encoding."""
    rows = [([[1, 2]],), (1.5,), ({"a": [[1]]},)]
    metadata = _metadata(encodings={"doc": "wire"})
    result = _columnar(_cursor(doc=JSONB), rows, metadata, typed=True)
    assert result[1] == [[[[1, 2]]], ["1.5"], [{"a": [[1]]}]]


def test_related_json_columns_keep_arrays_of_arrays() -> None:
    cursor = _cursor(id=INT8, doc__id=INT8, doc__cells=JSONB)
    relation = {
        "prefix": "doc",
        "fields": ["id", "cells"],
        "wire_indices": [],
        "types": [None, None],
        "pk_index": 0,
    }
    rows = [(1, 7, [[1, 2]])]
    _, data, related, _ = _columnar(
        cursor, rows, _metadata(relations=[relation]), typed=True
    )
    assert data == [[1]]
    assert related["doc"]["data"] == {7: [7, [[1, 2]]]}
