"""`execute_raw` binds a list as one typed PostgreSQL array.

A list parameter used to arrive as `text` holding JSON-like text, so
`col = ANY($1::uuid[])` either failed or, with a hand-built `'{...}'`
string, cast the text on every row once a generic plan was chosen. These
tests check the parameter type the server sees, and that typed lists match
rows without a cast.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from sway import Field, Model, atomic, execute_raw
from sway.models.registry import register_table

from .conftest import AllTypes

UUID_A = UUID("550e8400-e29b-41d4-a716-446655440000")
# Offsets with seconds, as zones had before standard time; `isoformat()`
# writes them as +HH:MM:SS, which RFC 3339 has no form for.
LMT_EAST = timezone(timedelta(minutes=9, seconds=21))
LMT_WEST = timezone(-timedelta(hours=4, minutes=56, seconds=2, microseconds=5))


class BytesOnlyClient:
    """A client with only `execute`, so results arrive as msgpack bytes."""

    def __init__(self, client):
        self.client = client

    async def execute(self, ir):
        return await self.client.execute(ir)


class JsonGrid(Model):
    id: int | None = Field(default=None, db_pk=True)
    cells: list[list[int]] = Field(db_type="JSONB")
    payload: dict | list | None = Field(default=None, db_nullable=True)

    class Meta:
        is_table = True
        table_name = "raw_param_json_grids"


class LmtStamp(Model):
    id: int | None = Field(default=None, db_pk=True)
    stamp: datetime = Field(db_type="TIMESTAMPTZ")

    class Meta:
        is_table = True
        table_name = "raw_param_lmt_stamps"


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("in_transaction", [False, True])
@pytest.mark.parametrize(
    ("param", "pg_type"),
    [
        ([1, 2], "bigint[]"),
        ((1, 2), "bigint[]"),
        ([1, 2.5], "double precision[]"),
        ([True, None], "boolean[]"),
        (["a", "b"], "text[]"),
        ([b"a"], "bytea[]"),
        ([UUID_A], "uuid[]"),
        ([Decimal("1.50")], "numeric[]"),
        ([date(2024, 1, 1)], "date[]"),
        ([datetime(2024, 1, 1, 12)], "timestamp without time zone[]"),
        ([datetime(2024, 1, 1, 12, tzinfo=UTC)], "timestamp with time zone[]"),
        ([time(12, 30)], "time without time zone[]"),
        ([1, "a"], "jsonb"),
        ({"a": 1}, "jsonb"),
        (1, "bigint"),
        ("a", "text"),
    ],
)
async def test_parameter_type(db, in_transaction: bool, param: Any, pg_type: str):
    sql = "SELECT pg_typeof($1)::text AS t"
    if in_transaction:
        async with atomic(using=db.name):
            rows = await execute_raw(sql, [param], using=db.name)
    else:
        rows = await execute_raw(sql, [param], using=db.name)
    assert rows == [{"t": pg_type}]


async def test_values_survive_the_array(db):
    rows = await execute_raw(
        "SELECT $1::text AS ints, $2::text AS uuids, $3::text AS texts,"
        " $4 = ARRAY['2024-01-01 12:00:00+00'::timestamptz] AS stamps",
        [
            [1, None, -(2**63)],
            [UUID_A],
            ['a "quoted", {braced} value', None],
            [datetime(2024, 1, 1, 12, tzinfo=UTC)],
        ],
        using=db.name,
    )
    assert rows == [
        {
            "ints": "{1,NULL,-9223372036854775808}",
            "uuids": f"{{{UUID_A}}}",
            "texts": '{"a \\"quoted\\", {braced} value",NULL}',
            "stamps": True,
        }
    ]


async def test_decimal_lists_keep_every_digit(db):
    exact = Decimal("0." + "1" * 28)
    too_long = Decimal("0." + "1" * 30)
    rows = await execute_raw(
        "SELECT $1::text AS exact, pg_typeof($2)::text AS t, $2 ->> 0 AS too_long",
        [[exact], [too_long]],
        using=db.name,
    )
    assert rows == [
        {"exact": "{" + str(exact) + "}", "t": "jsonb", "too_long": str(too_long)}
    ]


async def test_any_matches_typed_lists_without_a_cast(db):
    first, second, third = uuid4(), uuid4(), uuid4()
    created = [
        await AllTypes.create(using=db.name, int_val=n, uuid_val=value)
        for n, value in ((1, first), (2, second), (3, third))
    ]
    ids = [row.id for row in created]

    rows = await execute_raw(
        "SELECT int_val FROM all_types WHERE uuid_val = ANY($1) ORDER BY int_val",
        [[first, third]],
        using=db.name,
    )
    assert [row["int_val"] for row in rows] == [1, 3]

    rows = await execute_raw(
        "SELECT int_val FROM all_types WHERE id = ANY($1) AND int_val <> ALL($2)"
        " ORDER BY int_val",
        [ids, [2]],
        using=db.name,
    )
    assert [row["int_val"] for row in rows] == [1, 3]

    rows = await execute_raw(
        "SELECT count(*) AS n FROM unnest($1) AS u(value)"
        " JOIN all_types ON all_types.uuid_val = u.value",
        [(second,)],
        using=db.name,
    )
    assert rows == [{"n": 1}]


@pytest.mark.parametrize("param", [[], [None]])
@pytest.mark.parametrize(
    "condition", ["uuid_val = ANY($1)", "uuid_val = ANY($1::uuid[])", "id = ANY($1)"]
)
async def test_empty_and_null_lists_take_their_type_from_the_query(
    db, param: list[Any], condition: str
):
    await AllTypes.create(using=db.name, uuid_val=uuid4())
    rows = await execute_raw(
        f"SELECT count(*) AS n FROM all_types WHERE {condition}",
        [param],
        using=db.name,
    )
    assert rows == [{"n": 0}]


async def test_dicts_and_mixed_lists_bind_as_json(db):
    rows = await execute_raw(
        "SELECT $1 ->> 'name' AS name, jsonb_array_length($2) AS n,"
        " jsonb_typeof($2 -> 2) AS third",
        [{"name": 'quote " and \\ slash'}, [1, "a", None]],
        using=db.name,
    )
    assert rows == [{"name": 'quote " and \\ slash', "n": 3, "third": "null"}]


async def test_json_text_still_feeds_jsonb_functions(db):
    rows = await execute_raw(
        "SELECT array_agg(value ORDER BY value) AS values"
        " FROM jsonb_array_elements_text($1::jsonb) AS value",
        [json.dumps(["b", "a"])],
        using=db.name,
    )
    assert rows == [{"values": ["a", "b"]}]


async def test_prepared_statement_holds_the_array_type(db):
    """The server-side statement takes `uuid[]`, not `text` to cast per row."""
    typed = "SELECT count(*) AS n FROM all_types WHERE uuid_val = ANY($1)"
    literal = "SELECT count(*) AS n FROM all_types WHERE uuid_val = ANY($1::uuid[])"
    lookup = (
        "SELECT parameter_types::text AS types FROM pg_prepared_statements"
        " WHERE statement = $1"
    )
    async with atomic(using=db.name):
        await execute_raw(typed, [[UUID_A]], using=db.name)
        await execute_raw(literal, [f"{{{UUID_A}}}"], using=db.name)
        typed_types = await execute_raw(lookup, [typed], using=db.name)
        literal_types = await execute_raw(lookup, [literal], using=db.name)
    assert typed_types == [{"types": "{uuid[]}"}]
    assert literal_types == [{"types": "{text}"}]


@pytest.mark.parametrize("bytes_only", [False, True])
async def test_json_arrays_of_arrays_read_back_intact(db, bytes_only: bool):
    """A JSON array of arrays is not a multi-dimensional SQL array."""
    client = BytesOnlyClient(db) if bytes_only else db
    rows = await execute_raw(
        "SELECT $1 AS nested, $2 AS mixed, $3::json AS plain",
        [[[1], [2]], [1, [2]], json.dumps([[3, [4]]])],
        client=client,
    )
    assert rows == [{"nested": [[1], [2]], "mixed": [1, [2]], "plain": [[3, [4]]]}]

    # A uuid column sends the whole row through per-value conversion.
    rows = await execute_raw(
        "SELECT $1::uuid AS id, $2 AS nested, ARRAY[[1, 2], [3, 4]] AS matrix",
        [UUID_A, [[1, 2]]],
        client=client,
    )
    assert [{**row, "id": str(row["id"])} for row in rows] == [
        {"id": str(UUID_A), "nested": [[1, 2]], "matrix": None}
    ]


async def test_integers_a_double_would_round_bind_as_json(db):
    rows = await execute_raw(
        "SELECT pg_typeof($1)::text AS t, $1 AS v, pg_typeof($2)::text AS exact",
        [[9007199254740993, 0.5], [9007199254740992, 0.5]],
        using=db.name,
    )
    assert rows == [
        {"t": "jsonb", "v": [9007199254740993, 0.5], "exact": "double precision[]"}
    ]
    assert type(rows[0]["v"][0]) is int


async def test_decimal_lists_keep_their_scale(db):
    rows = await execute_raw(
        "SELECT $1::text AS v",
        [[Decimal("1.00E-7"), Decimal("0E-9"), Decimal("-1.50")]],
        using=db.name,
    )
    assert rows == [{"v": "{0.000000100,0.000000000,-1.50}"}]


async def test_offsets_with_seconds_bind_as_timestamptz(db):
    east = datetime(2024, 1, 1, 12, tzinfo=LMT_EAST)
    west = datetime(2024, 1, 1, 12, tzinfo=LMT_WEST)
    rows = await execute_raw(
        "SELECT pg_typeof($1)::text AS t,"
        " $1 = ARRAY['2024-01-01 11:50:39+00', '2024-01-01 16:56:02.000005+00']"
        "::timestamptz[] AS same,"
        " pg_typeof($2)::text AS scalar,"
        " $2 = '2024-01-01 11:50:39+00'::timestamptz AS scalar_same",
        [[east, west], east],
        using=db.name,
    )
    assert rows == [
        {
            "t": "timestamp with time zone[]",
            "same": True,
            "scalar": "timestamp with time zone",
            "scalar_same": True,
        }
    ]


async def test_model_timestamptz_columns_take_offsets_with_seconds(db):
    register_table(LmtStamp, overwrite=True)
    await execute_raw(
        "CREATE TABLE raw_param_lmt_stamps"
        " (id bigserial PRIMARY KEY, stamp timestamptz NOT NULL)",
        using=db.name,
    )
    east = datetime(2024, 1, 1, 12, tzinfo=LMT_EAST)
    row = await LmtStamp.create(stamp=east, using=db.name)
    found = await LmtStamp.get(id=row.id, using=db.name)
    assert found.stamp == east
    assert await LmtStamp.filter(stamp=east).count(using=db.name) == 1


@pytest.mark.parametrize("param", [{1: "a"}, [{"x": {True: 1}}], {None: 1}])
async def test_dict_keys_must_be_strings(db, param: Any):
    """Other keys fail before the statement runs, as they always have."""
    await execute_raw("CREATE TABLE raw_param_keys (v jsonb)", using=db.name)
    with pytest.raises(ValueError, match="not allowed for map key"):
        await execute_raw(
            "INSERT INTO raw_param_keys VALUES ($1)", [param], using=db.name
        )
    rows = await execute_raw("SELECT count(*) AS n FROM raw_param_keys", using=db.name)
    assert rows == [{"n": 0}]


@pytest.mark.parametrize(
    ("param", "reason"),
    [
        ({"a": float("nan")}, "NaN has no JSON form"),
        ([{"a": [float("-inf")]}], "infinity has no JSON form"),
    ],
)
async def test_values_without_a_json_form_name_the_reason(db, param: Any, reason: str):
    with pytest.raises(RuntimeError, match=rf"Raw SQL parameter \$1: {reason}"):
        await execute_raw("SELECT $1 AS v", [param], using=db.name)


async def test_json_model_fields_keep_arrays_of_arrays(db):
    register_table(JsonGrid, overwrite=True)
    await execute_raw(
        "CREATE TABLE raw_param_json_grids"
        " (id bigserial PRIMARY KEY, cells jsonb NOT NULL, payload jsonb)",
        using=db.name,
    )
    grid = await JsonGrid.create(cells=[[1, 2]], payload=[[3], []], using=db.name)
    assert (grid.cells, grid.payload) == ([[1, 2]], [[3], []])
    for client in (db, BytesOnlyClient(db)):
        found = await JsonGrid.get(id=grid.id, client=client)
        assert (found.cells, found.payload) == ([[1, 2]], [[3], []])

    grid.cells = [[4], [5, 6]]
    await grid.save(using=db.name)
    assert grid.cells == [[4], [5, 6]]
    found = await JsonGrid.get(id=grid.id, using=db.name)
    assert found.cells == [[4], [5, 6]]
