"""`bulk_update` binds one array parameter per column.

PostgreSQL allows at most 65,535 bind parameters in one statement, which the
CASE WHEN form reached at about 20,000 objects for one field.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from sway import Field, Model
from sway._msgpack import msgpack
from sway.core import ir
from sway.queries.base import _resolve_execution_client
from sway.queries.raw import execute_raw

from .conftest import AllTypes, Author, BulkKeyShadow, BulkRowsTable

PAST_LIMIT = 70_000


class CharKeyed(Model):
    id: str = Field(db_pk=True, max_length=3, db_type="CHAR(3)")
    name: str = ""
    note: str | None = Field(default=None, exclude_if=lambda value: value is None)

    class Meta:
        is_table = True
        table_name = "char_keyed"


class GridRow(Model):
    id: int | None = Field(default=None, db_pk=True)
    grid: list[list[int]] | None = Field(default=None, db_nullable=True)

    class Meta:
        is_table = True
        table_name = "bulk_grid_rows"


class JsonListRow(Model):
    id: int = Field(db_pk=True)
    label: str
    items: list[dict] | None = Field(
        default=None, db_nullable=True, exclude_if=lambda value: value is None
    )

    class Meta:
        is_table = True
        table_name = "bulk_json_list_rows"


@pytest.mark.asyncio
async def test_objects_past_the_parameter_limit(db):
    await execute_raw(
        "INSERT INTO authors (name, email, active) "
        "SELECT 'bulk ' || g, 'bulk' || g || '@test.com', TRUE "
        f"FROM generate_series(1, {PAST_LIMIT}) AS g",
        using=db.name,
    )
    authors = await Author.filter(name__startswith="bulk ").all(using=db.name)
    assert len(authors) == PAST_LIMIT
    for author in authors:
        author.name = f"renamed {author.id}"
        author.active = False

    affected = await Author.bulk_update(authors, ["name", "active"], using=db.name)
    assert affected == PAST_LIMIT
    assert (
        await Author.filter(name__startswith="renamed ", active=False).count(
            using=db.name
        )
        == PAST_LIMIT
    )
    sample = await Author.get(id=authors[123].id, using=db.name)
    assert sample.name == f"renamed {authors[123].id}"


@pytest.mark.asyncio
async def test_the_first_object_of_a_key_wins(db):
    first = await Author.get(id=1, using=db.name)
    second = await Author.get(id=1, using=db.name)
    other = await Author.get(id=2, using=db.name)
    first.name, second.name, other.name = "first", "second", "other"

    affected = await Author.bulk_update(
        [first, other, second], ["name"], using=db.name
    )
    assert affected == 2
    assert (await Author.get(id=1, using=db.name)).name == "first"
    assert (await Author.get(id=2, using=db.name)).name == "other"


@pytest.mark.asyncio
async def test_typed_values_and_nulls_round_trip(db):
    rows = [
        await AllTypes.create(int_val=i, using=db.name) for i in range(3)
    ]
    moment = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    uuid = UUID("10000000-0000-4000-8000-000000000001")
    rows[0].str_val = "text"
    rows[0].float_val = 1.5
    rows[0].bool_val = True
    rows[0].datetime_val = moment
    rows[0].date_val = date(2024, 1, 2)
    rows[0].uuid_val = uuid
    rows[0].decimal_val = Decimal("2.5")
    rows[0].json_val = {"a": [1, 2]}
    rows[1].json_val = {"b": None}
    rows[2].uuid_val = None
    fields = [
        "str_val",
        "float_val",
        "bool_val",
        "datetime_val",
        "date_val",
        "uuid_val",
        "decimal_val",
        "json_val",
    ]

    assert await AllTypes.bulk_update(rows, fields, using=db.name) == 3

    stored = await AllTypes.filter(id__in=[r.id for r in rows]).order_by("id").all(
        using=db.name
    )
    assert [
        (
            s.str_val,
            s.float_val,
            s.bool_val,
            s.datetime_val,
            s.date_val,
            s.uuid_val,
            s.decimal_val,
            s.json_val,
        )
        for s in stored
    ] == [
        # datetime_val is a naive field: an aware value is stored as UTC.
        (
            "text",
            1.5,
            True,
            moment.replace(tzinfo=None),
            date(2024, 1, 2),
            uuid,
            Decimal("2.5"),
            {"a": [1, 2]},
        ),
        ("", 0.0, False, None, None, None, None, {"b": None}),
        ("", 0.0, False, None, None, None, None, None),
    ]


@pytest.mark.asyncio
async def test_list_fields_still_update(db):
    row = await AllTypes.create(int_list=[1], str_list=["a"], using=db.name)
    row.int_list = [2, 3]
    row.str_list = None
    assert (
        await AllTypes.bulk_update([row], ["int_list", "str_list"], using=db.name)
        == 1
    )
    stored = await AllTypes.get(id=row.id, using=db.name)
    assert (stored.int_list, stored.str_list) == ([2, 3], None)


@pytest.mark.asyncio
@pytest.mark.parametrize("set_first", [True, False], ids=["set-first", "unset-first"])
async def test_json_list_update_preserves_excluded_items(db, set_first):
    await execute_raw(
        "CREATE TABLE bulk_json_list_rows "
        "(id BIGINT PRIMARY KEY, label TEXT NOT NULL, items JSONB[])",
        using=db.name,
    )
    original = [{"original": True}]
    replacement = [{"updated": [1, 2]}]
    await JsonListRow.create(id=1, label="old", items=original, using=db.name)
    await JsonListRow.create(id=2, label="old", items=original, using=db.name)

    # Updating label keeps the object with excluded items in the batch.
    setting = JsonListRow(id=1, label="set", items=replacement)
    skipping = JsonListRow(id=2, label="skipped")
    rows = [setting, skipping] if set_first else [skipping, setting]
    assert await JsonListRow.bulk_update(rows, ["label", "items"], using=db.name) == 2

    stored = await JsonListRow.order_by("id").all(using=db.name)
    assert [(row.label, row.items) for row in stored] == [
        ("set", replacement),
        ("skipped", original),
    ]


async def _bulk_update_rows(db, table, rows, column_types, column_db_types=None):
    """Run a bulk UPDATE IR directly: unlike `bulk_update()`, its rows may
    set different columns."""
    client = await _resolve_execution_client(db.name, None)
    result = await client.execute(
        ir.build_update_ir(
            table=table,
            bulk_update=rows,
            column_types=column_types,
            column_db_types=column_db_types,
        )
    )
    return msgpack.unpackb(result, raw=False)["affected"]


@pytest.mark.asyncio
async def test_rows_of_one_key_merge_per_column(db):
    affected = await _bulk_update_rows(
        db,
        "authors",
        [
            {"filters": {"id": 1}, "values": {"name": "Ada"}},
            {"filters": {"id": 1}, "values": {"active": False}},
            {"filters": {"id": 1}, "values": {"name": "late", "active": True}},
        ],
        {
            "id": {"kind": "big_integer"},
            "name": {"kind": "string", "length": 100},
            "active": {"kind": "boolean"},
        },
    )
    assert affected == 1
    author = await Author.get(id=1, using=db.name)
    assert (author.name, author.active) == ("Ada", False)


@pytest.mark.asyncio
async def test_omitted_values_skip_a_not_null_domain(db):
    await execute_raw(
        "CREATE DOMAIN nonempty_text AS TEXT NOT NULL CHECK (VALUE <> '')",
        using=db.name,
    )
    await execute_raw(
        "CREATE TABLE domain_rows "
        "(id BIGINT PRIMARY KEY, name nonempty_text, visits BIGINT NOT NULL)",
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO domain_rows VALUES (1, 'one', 0), (2, 'two', 0)",
        using=db.name,
    )
    affected = await _bulk_update_rows(
        db,
        "domain_rows",
        [
            {"filters": {"id": 1}, "values": {"name": "uno", "visits": 1}},
            {"filters": {"id": 2}, "values": {"visits": 2}},
        ],
        {
            "id": {"kind": "big_integer"},
            "name": {"kind": "text"},
            "visits": {"kind": "big_integer"},
        },
        {"name": "nonempty_text"},
    )
    assert affected == 2
    rows = await execute_raw(
        "SELECT id, name, visits FROM domain_rows ORDER BY id", using=db.name
    )
    assert [(r["id"], r["name"], r["visits"]) for r in rows] == [
        (1, "uno", 1),
        (2, "two", 2),
    ]


@pytest.mark.asyncio
async def test_a_key_named_like_the_derived_table_column(db):
    rows = [
        await BulkKeyShadow.create(name=name, using=db.name) for name in ("a", "b")
    ]
    for row in rows:
        row.name = f"{row.name}!"

    assert await BulkKeyShadow.bulk_update(rows, ["name"], using=db.name) == 2
    stored = await BulkKeyShadow.order_by("id").all(using=db.name)
    assert [row.name for row in stored] == ["a!", "b!"]


@pytest.mark.asyncio
async def test_every_row_setting_a_domain_skips_keys_without_a_row(db):
    await execute_raw(
        "CREATE DOMAIN nonempty_text AS TEXT NOT NULL CHECK (VALUE <> '')",
        using=db.name,
    )
    await execute_raw(
        "CREATE TABLE domain_keys (id BIGINT PRIMARY KEY, name nonempty_text)",
        using=db.name,
    )
    await execute_raw("INSERT INTO domain_keys VALUES (1, 'one')", using=db.name)
    affected = await _bulk_update_rows(
        db,
        "domain_keys",
        [
            {"filters": {"id": 1}, "values": {"name": "uno"}},
            # No row has this key, so its value is never assigned or checked.
            {"filters": {"id": 2}, "values": {"name": ""}},
        ],
        {"id": {"kind": "big_integer"}, "name": {"kind": "text"}},
        {"name": "nonempty_text"},
    )
    assert affected == 1
    rows = await execute_raw("SELECT name FROM domain_keys", using=db.name)
    assert [r["name"] for r in rows] == ["uno"]


@pytest.mark.asyncio
@pytest.mark.parametrize("upper_first", [False, True])
async def test_the_first_key_a_collation_finds_equal_wins(db, upper_first):
    await execute_raw(
        "CREATE COLLATION case_insensitive "
        "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)",
        using=db.name,
    )
    await execute_raw(
        "CREATE TABLE collated_keys "
        "(id TEXT COLLATE case_insensitive PRIMARY KEY, name TEXT)",
        using=db.name,
    )
    # Many table rows, so that the order in which PostgreSQL meets the input
    # rows does not pick the first one by chance.
    await execute_raw(
        "INSERT INTO collated_keys "
        "SELECT 'k' || g, '' FROM generate_series(1, 500) g",
        using=db.name,
    )
    rows = []
    for n in range(1, 501):
        keys = [f"K{n}", f"k{n}"] if upper_first else [f"k{n}", f"K{n}"]
        rows += [
            {"filters": {"id": key}, "values": {"name": name}}
            for key, name in zip(keys, ["first", "second"], strict=True)
        ]
    affected = await _bulk_update_rows(
        db,
        "collated_keys",
        rows,
        {"id": {"kind": "text"}, "name": {"kind": "text"}},
    )
    assert affected == 500
    stored = await execute_raw(
        "SELECT name, count(*) AS n FROM collated_keys GROUP BY name",
        using=db.name,
    )
    assert [(r["name"], r["n"]) for r in stored] == [("first", 500)]


@pytest.mark.asyncio
async def test_a_table_named_like_the_derived_table(db):
    rows = [
        await BulkRowsTable.create(name=name, using=db.name) for name in ("a", "b")
    ]
    for row in rows:
        row.name = f"{row.name}!"

    assert await BulkRowsTable.bulk_update(rows, ["name"], using=db.name) == 2
    stored = await BulkRowsTable.order_by("id").all(using=db.name)
    assert [row.name for row in stored] == ["a!", "b!"]


@pytest.mark.asyncio
async def test_case_when_matches_many_keys_in_one_statement(db):
    # A list of lists has no one-dimensional array form, so it uses CASE WHEN.
    # This exceeds the roughly 10,000 rows where the nested OR overflowed.
    count = 12_000
    # Sway binds nested lists as text in this path.
    await execute_raw(
        "CREATE TABLE bulk_grid_rows (id BIGSERIAL PRIMARY KEY, grid TEXT)",
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO bulk_grid_rows (id) "
        f"SELECT g FROM generate_series(1, {count}) AS g",
        using=db.name,
    )
    rows = await GridRow.all(using=db.name)
    assert len(rows) == count
    for row in rows:
        assert row.id is not None
        row.grid = [[row.id, 0]]

    assert await GridRow.bulk_update(rows, ["grid"], using=db.name) == count
    [sample] = await execute_raw(
        "SELECT grid FROM bulk_grid_rows WHERE id = $1",
        [count],
        using=db.name,
    )
    assert json.loads(sample["grid"]) == [[count, 0]]


@pytest.mark.asyncio
async def test_case_when_where_matches_keys_as_each_branch_does(db):
    # IN would resolve two text keys against CHAR(3) as CHAR, ignoring
    # trailing spaces, while each WHEN compares as text: "ab " must not
    # reach "ab". Objects that set different fields take CASE WHEN.
    await execute_raw(
        "CREATE TABLE char_keyed (id CHAR(3) PRIMARY KEY, name TEXT NOT NULL, "
        "note TEXT)",
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO char_keyed (id, name) VALUES ('ab', 'old')", using=db.name
    )
    objects = [CharKeyed(id="ab ", name="x"), CharKeyed(id="zz", name="y", note="n")]
    assert await CharKeyed.bulk_update(objects, ["name", "note"], using=db.name) == 0
    stored = await CharKeyed.get(id="ab", using=db.name)
    assert stored.name == "old"
