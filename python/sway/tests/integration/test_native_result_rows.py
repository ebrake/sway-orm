"""Native SELECT rows and the MessagePack-only client adapter."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from unittest.mock import Mock
from uuid import UUID

import pytest
import pytest_asyncio
from pydantic import BeforeValidator, Json, field_validator, model_validator
from pydantic_core import core_schema

from sway import Avg, Coalesce, Field, Max, Min, Model, Sum, atomic
from sway._msgpack import msgpack
from sway.core.ir import build_delete_ir, build_raw_sql_ir
from sway.core.types import TYPE_REGISTRY, TypeDescriptor
from sway.db import AsyncDatabase, AsyncTransaction
from sway.models.registry import register_table
from sway.queries._result_set import fetch_result
from sway.queries.insert import InsertQuery
from sway.queries.raw import execute_raw

from .conftest import AllTypes, Author


@pytest.mark.asyncio
async def test_native_execution_packs_once_without_python_decode(db, monkeypatch):
    query = build_raw_sql_ir(sql="SELECT $1::bigint AS n", params=[42])
    pack = Mock(wraps=msgpack.packb)
    unpack = Mock(wraps=msgpack.unpackb)
    monkeypatch.setattr(msgpack, "packb", pack)
    monkeypatch.setattr(msgpack, "unpackb", unpack)

    async with atomic(using=db.name) as tx:
        for client in (db, tx):
            pack.reset_mock()
            rows = await client.execute_rows(query)
            assert rows.column(0) == [42]
            assert pack.call_count == 1
            assert pack.call_args.args[0] is query
            unpack.assert_not_called()


class BytesOnlyClient:
    def __init__(self, client):
        self.client = client

    async def execute(self, ir):
        return await self.client.execute(ir)


@pytest.mark.asyncio
async def test_mutations_pack_requests_only(db, monkeypatch):
    pack = Mock(wraps=msgpack.packb)
    unpack = Mock(wraps=msgpack.unpackb)
    monkeypatch.setattr(msgpack, "packb", pack)
    monkeypatch.setattr(msgpack, "unpackb", unpack)
    token = UUID(int=42)
    item = await AllTypes.create(
        client=db, uuid_val=token, decimal_val=Decimal("1.23"),
        json_val={"nested": [[1], [2]]},
    )
    assert item.uuid_val == token
    assert item.decimal_val == Decimal("1.23")
    assert item.json_val == {"nested": [[1], [2]]}
    async with atomic(using=db.name) as tx:
        batch = await AllTypes.bulk_create([AllTypes(), AllTypes()], client=tx)
        assert all(row.id is not None for row in batch)
        assert batch[0].id != batch[1].id
        [changed] = await AllTypes.filter(id=item.id).update(
            decimal_val=Decimal("2.34"), returning=True, client=tx.transaction
        )
        assert changed.decimal_val == Decimal("2.34")
        assert changed.uuid_val == token
        assert await AllTypes.filter(id=item.id).delete(client=tx) == 1
        _, created = await Author.get_or_create(
            email="native@test.com", defaults={"name": "Native"}, client=tx
        )
        assert created
    assert [call.args[0]["op"] for call in pack.call_args_list] == [
        "insert", "insert", "update", "delete", "select", "insert"
    ]
    unpack.assert_not_called()


@pytest.mark.asyncio
async def test_mutation_respects_execute_override(db):
    class WrappedDatabase(AsyncDatabase):
        async def execute(self, ir):
            calls.append(ir["op"])
            return await db.execute(ir)

    calls = []
    client = WrappedDatabase(db.url, auto_register=False)
    row = await AllTypes.create(client=client, uuid_val=UUID(int=7))
    assert row.uuid_val == UUID(int=7)
    assert calls == ["insert"]


@pytest.mark.asyncio
async def test_returning_passes_native_values_to_validation(db):
    seen = []

    class Returned(Model):
        id: int = Field(db_pk=True)
        token: UUID
        amount: Decimal
        stamp: datetime = Field(db_type="TIMESTAMPTZ")
        label: str = Field(db_type="UUID")

        @model_validator(mode="before")
        @classmethod
        def capture(cls, data):
            seen.append(dict(data))
            return data

        class Meta:
            is_table = True
            table_name = "native_returned"

    register_table(Returned, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_returned (id bigint PRIMARY KEY, token uuid, "
        "amount numeric, stamp timestamptz, label uuid)", client=db
    )
    token = UUID(int=45)
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    await Returned.create(
        id=1, token=token, amount=Decimal("1.23"), stamp=stamp, label=str(token), client=db
    )
    assert seen[-1]["token"] == token
    assert seen[-1]["stamp"] == stamp
    assert seen[-1]["label"] == str(token)
    seen.clear()
    [row] = await Returned.filter(id=1).update(
        amount=Decimal("2.34"), returning=True, client=db
    )
    assert row.amount == Decimal("2.34")
    assert seen[-1]["amount"] == row.amount
    assert seen[-1]["token"] == token
    assert seen[-1]["label"] == str(token)


class NativeResultChild(Model):
    id: int = Field(db_pk=True)
    parent: AllTypes | None = None
    stamp: datetime = Field(db_type="TIMESTAMPTZ")
    elapsed: timedelta

    class Meta:
        is_table = True
        table_name = "native_result_child"


class NativeChainNode(Model):
    id: int = Field(db_pk=True)
    parent: "NativeChainNode | None" = None
    label: str

    class Meta:
        is_table = True
        table_name = "native_chain_nodes"


def assert_typed_equal(native, wire):
    assert type(native) is type(wire)
    assert native == wire
    if isinstance(native, Model):
        for key in type(native).model_fields:
            assert_typed_equal(getattr(native, key), getattr(wire, key))
    elif isinstance(native, dict):
        for key, value in native.items():
            assert_typed_equal(value, wire[key])
    elif isinstance(native, (list, tuple)):
        for left, right in zip(native, wire, strict=True):
            assert_typed_equal(left, right)
    elif isinstance(native, (datetime, time)):
        assert type(native.tzinfo) is type(wire.tzinfo)


@pytest.mark.asyncio
async def test_native_select_matches_messagepack_models_values_and_joins(db):
    register_table(NativeResultChild, overwrite=True)
    token = UUID(int=50)
    parent = await AllTypes.create(
        using=db.name,
        int_val=7,
        str_val="typed",
        float_val=1.5,
        bool_val=True,
        datetime_val=datetime(2026, 11, 26, 13, 4, 5, 6),
        date_val=date(2026, 11, 26),
        time_val=time(13, 4, 5, 6),
        uuid_val=token,
        decimal_val=Decimal("1.2300"),
        json_val={"x": [1, "text", None]},
        str_list=["one", "two"],
        int_list=[1, 2],
        decimal_list=[Decimal("1.23"), Decimal("-4.56")],
    )
    await execute_raw(
        "CREATE TABLE native_result_child (id bigint PRIMARY KEY, parent_id bigint, "
        "stamp timestamptz, elapsed bigint)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_child VALUES "
        "(1, $1, '2026-11-26 13:04:05.000006+02', 1234567), "
        "(2, $1, '2026-11-26 13:04:05.000006+02', 2000000), "
        "(3, NULL, '2026-11-26 13:04:05.000006+02', 0)",
        [parent.id],
        client=db,
    )

    wire = BytesOnlyClient(db)
    all_types = AllTypes.filter(id=parent.id)
    joined = NativeResultChild.join("parent").order_by("id")
    for query in (
        all_types,
        all_types.values(),
        all_types.values_list("uuid_val", "decimal_val"),
        all_types.values_list("uuid_val", flat=True),
        joined,
        joined.values(),
        joined.values_list(),
        joined.values_list("stamp", "elapsed"),
    ):
        assert_typed_equal(await query.all(client=db), await query.all(client=wire))

    for client in (db, wire):
        first, sibling, orphan = await joined.all(client=client)
        assert first.parent is not None
        assert first.parent is sibling.parent
        assert first.parent.uuid_val == token
        assert orphan.parent is None
        assert first.stamp.tzinfo is timezone.utc


@pytest.mark.asyncio
async def test_flat_native_join_resolves_each_level_and_missing_ancestors(db):
    register_table(NativeChainNode, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_chain_nodes (id bigint PRIMARY KEY, parent_id bigint, label text)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_chain_nodes VALUES "
        "(1, NULL, 'one'), (2, 1, 'two'), (3, 2, 'three'), "
        "(4, 3, 'four'), (5, 3, 'five')",
        client=db,
    )
    query = NativeChainNode.join("parent__parent__parent").order_by("id")
    flat = await query.fetch_rows(db)
    wire = await query.fetch_rows(BytesOnlyClient(db))
    assert_typed_equal(flat, wire)
    assert list(flat[0]) == list(wire[0])
    assert [row["parent__parent__parent__label"] for row in flat] == [
        None, None, None, "one", "one",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("hook", ["model_validator", "field_validator", "post_init"])
async def test_nested_join_resolves_replaced_parent_after_child_validation(db, hook):
    roots = []

    def replace_posts():
        for root in roots:
            root.post = canonical

    class JoinAuthor(Model):
        id: int = Field(db_pk=True)

        if hook == "model_validator":
            @model_validator(mode="after")
            def replace(self):
                replace_posts()
                return self

        if hook == "field_validator":
            @field_validator("id", mode="before")
            @classmethod
            def replace(cls, value):
                replace_posts()
                return value

        if hook == "post_init":
            def model_post_init(self, context):
                replace_posts()

        class Meta:
            is_table = True
            table_name = "join_hook_authors"

    class JoinPost(Model):
        id: int = Field(db_pk=True)
        author: JoinAuthor | None = None

        class Meta:
            is_table = True
            table_name = "join_hook_posts"

    class JoinComment(Model):
        id: int = Field(db_pk=True)
        post: JoinPost | None = None

        def model_post_init(self, context):
            roots.append(self)

        class Meta:
            is_table = True
            table_name = "join_hook_comments"

    for model in (JoinAuthor, JoinPost, JoinComment):
        register_table(model, overwrite=True)
    for sql in (
        "CREATE TABLE join_hook_authors (id bigint PRIMARY KEY)",
        "CREATE TABLE join_hook_posts (id bigint PRIMARY KEY, author_id bigint)",
        "CREATE TABLE join_hook_comments (id bigint PRIMARY KEY, post_id bigint)",
        "INSERT INTO join_hook_authors VALUES (1)",
        "INSERT INTO join_hook_posts VALUES (2, 1)",
        "INSERT INTO join_hook_comments VALUES (3, 2), (4, 2)",
    ):
        await execute_raw(sql, client=db)

    query = JoinComment.join("post__author").order_by("id")
    for client in (db, BytesOnlyClient(db)):
        roots.clear()
        canonical = JoinPost(id=2)
        first, second = await query.all(client=client)
        assert first.post is second.post is canonical
        assert canonical.author is not None
        assert canonical.author.id == 1
        assert "author" in canonical.model_fields_set


@pytest.mark.asyncio
async def test_select_uses_native_pool_transaction_and_atomic_context(db, monkeypatch):
    saved = await AllTypes.create(using=db.name, int_val=17)

    async def fail_if_bytes(*_args, **_kwargs):
        pytest.fail("SELECT unexpectedly used execute()")

    monkeypatch.setattr(type(db), "execute", fail_if_bytes)
    monkeypatch.setattr(AsyncTransaction, "execute", fail_if_bytes)
    query = AllTypes.filter(id=saved.id).values_list("int_val", flat=True)
    assert await query.all(client=db) == [17]
    async with AsyncTransaction(db) as transaction:
        assert await query.all(client=transaction) == [17]
    async with atomic(using=db.name) as context:
        assert await query.all(client=context) == [17]
        assert await query.all(using=db.name) == [17]


class WireAmount(StrEnum):
    EXACT = "1.2300"


def require_text(value):
    assert type(value) is str
    return value


class RegisteredUUID(UUID):
    @classmethod
    def __get_pydantic_core_schema__(cls, _source, _handler):
        return core_schema.no_info_plain_validator_function(
            lambda value: cls(require_text(value))
        )


def require_uuid(value):
    assert type(value) is UUID
    return value


class WireModel(Model):
    id: int = Field(db_pk=True)
    external: str = Field(db_type="UUID")
    amount: WireAmount = Field(db_type="NUMERIC(10,4)")
    fixed: Literal["1.2300"] = Field(db_type="NUMERIC(10,4)")
    json_amount: Json[Decimal] = Field(db_type="NUMERIC(10,4)")
    date_text: str = Field(db_type="DATE")
    timestamp_text: str = Field(db_type="TIMESTAMP")
    custom: RegisteredUUID = Field(db_type="UUID")
    native: Annotated[UUID, BeforeValidator(require_uuid)]
    elapsed: timedelta
    elapsed_items: list[timedelta]

    @field_validator("external", "amount", "fixed", mode="before")
    @classmethod
    def validate_wire_fields(cls, value):
        return require_text(value)

    class Meta:
        is_table = True
        table_name = "native_result_wire"


@pytest_asyncio.fixture
async def wire_model_row(db, monkeypatch):
    monkeypatch.setitem(TYPE_REGISTRY, RegisteredUUID, TypeDescriptor("uuid", str))
    register_table(WireModel, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_wire (id bigint PRIMARY KEY, external uuid, "
        "amount numeric(10,4), fixed numeric(10,4), custom uuid, native uuid, "
        "elapsed bigint, elapsed_items bigint[], json_amount numeric(10,4), "
        "date_text date, timestamp_text timestamp)",
        client=db,
    )
    micros = 2**53 + 1
    await execute_raw(
        "INSERT INTO native_result_wire VALUES "
        "(1, $1::uuid, 1.23, 1.23, $1::uuid, $1::uuid, $2, ARRAY[$2, -$2], "
        "1.23, '2024-01-02', '2024-01-03 04:05:06')",
        [str(UUID(int=7)), micros],
        client=db,
    )
    return micros


@pytest.mark.asyncio
async def test_wire_model_fields_and_native_before_validators(db, wire_model_row):
    micros = wire_model_row
    for client in (db, BytesOnlyClient(db)):
        [row] = await WireModel.all(client=client)
        assert row.external == str(UUID(int=7))
        assert row.amount is WireAmount.EXACT
        assert row.fixed == "1.2300"
        assert_typed_equal(row.json_amount, Decimal("1.2300"))
        assert row.custom == RegisteredUUID(int=7)
        assert row.native == UUID(int=7)
    [row] = await WireModel.all(client=db)
    assert row.elapsed == timedelta(microseconds=micros)
    assert row.elapsed_items == [
        timedelta(microseconds=micros),
        timedelta(microseconds=-micros),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("wire_model_row")
async def test_union_preserves_first_projection_wire_values(db):
    base = WireModel.query()
    fields = tuple(
        name for name in WireModel.model_fields if name not in {"external", "native"}
    )
    query = base.select("external", "native", *fields).union_all(
        base.select("native", "external", *fields)
    )
    projection = base.select("external").union_all(base.select("native"))
    token = str(UUID(int=7))
    for client in (db, BytesOnlyClient(db)):
        rows = await query.all(client=client)
        assert_typed_equal([row.external for row in rows], [token, token])
        assert_typed_equal(
            await projection.values("external").all(client=client),
            [{"external": token}, {"external": token}],
        )
        assert_typed_equal(
            await projection.values_list("external", flat=True).all(client=client),
            [token, token],
        )


@pytest.mark.asyncio
@pytest.mark.usefixtures("wire_model_row")
async def test_union_decodes_widened_wire_columns(db):
    base = WireModel.query()
    fields = tuple(
        name
        for name in WireModel.model_fields
        if name not in {"date_text", "timestamp_text"}
    )
    query = (
        base.select("date_text", "timestamp_text", *fields)
        .union_all(base.select("timestamp_text", "date_text", *fields))
        .order_by("date_text")
    )
    projection = (
        base.select("date_text")
        .union_all(base.select("timestamp_text"))
        .order_by("date_text")
    )
    expected = ["2024-01-02T00:00:00", "2024-01-03T04:05:06"]
    for client in (db, BytesOnlyClient(db)):
        rows = await query.all(client=client)
        assert_typed_equal([row.date_text for row in rows], expected)
        assert_typed_equal(
            await projection.values_list("date_text", flat=True).all(client=client),
            expected,
        )


@pytest.mark.asyncio
async def test_union_tags_widened_native_columns_and_textualizes_widened_numbers(db):
    class WidenedResult(Model):
        id: int = Field(db_pk=True)
        native_date: date | None = None
        stamp: datetime | None = Field(default=None, db_type="TIMESTAMP")
        text_amount: str | None = Field(default=None, db_type="NUMERIC")
        json_amount: Json[Decimal] | None = Field(default=None, db_type="NUMERIC")
        float_amount: float | None = None

        class Meta:
            is_table = True
            table_name = "native_result_widened"

    register_table(WidenedResult, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_widened (id bigint PRIMARY KEY, native_date date, "
        "stamp timestamp, text_amount numeric, json_amount numeric, float_amount float8)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_widened VALUES "
        "(1, '2024-01-02', '2024-01-03 04:05:06', 1.23, 2.34, 5)",
        client=db,
    )
    base = WidenedResult.query()
    dates = (
        base.select("native_date")
        .union_all(base.select("stamp"))
        .order_by("native_date")
    )
    text = (
        base.select("text_amount")
        .union_all(base.select("float_amount"))
        .order_by("text_amount")
    )
    json = (
        base.select("json_amount")
        .union_all(base.select("float_amount"))
        .order_by("json_amount")
    )
    expected_dates = [datetime(2024, 1, 2), datetime(2024, 1, 3, 4, 5, 6)]
    for client in (db, BytesOnlyClient(db)):
        assert_typed_equal(
            await dates.values().all(client=client),
            [{"native_date": value} for value in expected_dates],
        )
        assert_typed_equal(
            await dates.values_list("native_date", flat=True).all(client=client),
            expected_dates,
        )
        assert_typed_equal(
            [row.text_amount for row in await text.all(client=client)], ["1.23", "5"]
        )
        assert_typed_equal(
            await text.values().all(client=client),
            [{"text_amount": "1.23"}, {"text_amount": "5"}],
        )
        assert_typed_equal(
            [row.json_amount for row in await json.all(client=client)],
            [Decimal("2.34"), Decimal("5")],
        )


@pytest.mark.asyncio
async def test_string_array_in_text_column_parses_on_writes_and_reads(db):
    class StringTags(Model):
        id: int = Field(db_pk=True)
        tags: list[str] | None = None

        class Meta:
            is_table = True
            table_name = "native_result_string_tags"

    register_table(StringTags, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_string_tags (id bigint PRIMARY KEY, tags text)",
        client=db,
    )
    row = await StringTags.create(id=1, tags=["a", "b"], client=db)
    assert row.tags == ["a", "b"]
    row.tags = ["c", "d"]
    assert (await row.save(client=db)).tags == ["c", "d"]
    [updated] = await StringTags.filter(id=1).update(
        tags=["a", "b"], returning=True, client=db
    )
    assert updated.tags == ["a", "b"]
    assert (await StringTags.create(id=2, tags=None, client=db)).tags is None

    ordered = StringTags.query().order_by("id")
    for client in (db, BytesOnlyClient(db)):
        rows = await ordered.all(client=client)
        assert [row.tags for row in rows] == [["a", "b"], None]
        tags = await ordered.values_list("tags", flat=True).all(client=client)
        assert tags == [["a", "b"], None]


@pytest.mark.asyncio
async def test_array_field_in_text_column_parses_with_any_sibling_columns(db):
    # A view, or a column never migrated to an array type, holds array text.
    class TextTags(Model):
        id: UUID = Field(db_pk=True)
        stamp: datetime = Field(db_type="TIMESTAMPTZ")
        tags: list[int] | None = None

        class Meta:
            is_table = True
            table_name = "native_result_text_tags"

    register_table(TextTags, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_text_tags "
        "(id uuid PRIMARY KEY, stamp timestamptz, tags text)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_text_tags VALUES "
        "($1::uuid, '2026-11-26 13:04:05+02', '{1,2}'), "
        "($2::uuid, '2026-11-26 13:04:05+02', NULL)",
        [UUID(int=1), UUID(int=2)],
        client=db,
    )
    ordered = TextTags.query().order_by("id")
    for client in (db, BytesOnlyClient(db)):
        rows = await ordered.all(client=client)
        assert [row.tags for row in rows] == [[1, 2], None]
        # Each sibling column takes a different conversion path. Projections
        # return the parsed array text; models validate its items.
        for query, expected in (
            (ordered.values_list("tags", flat=True), [["1", "2"], None]),
            (
                ordered.values_list("id", "tags"),
                [(UUID(int=1), ["1", "2"]), (UUID(int=2), None)],
            ),
            (
                ordered.values("stamp", "tags"),
                [
                    {"stamp": rows[0].stamp, "tags": ["1", "2"]},
                    {"stamp": rows[1].stamp, "tags": None},
                ],
            ),
        ):
            assert_typed_equal(await query.all(client=client), expected)


@pytest.mark.asyncio
async def test_aggregate_aliases_keep_wire_text_for_json_model_fields(db):
    class JsonAggregateResult(Model):
        amount: Json[Decimal] | None = Field(default=None, db_type="NUMERIC")
        renamed: Json[Decimal] | None = Field(
            default=None, db_type="NUMERIC", db_column="stored_amount"
        )
        other_numeric: Decimal | None = None
        quantity: int | None = None
        total: Json[int] | None = Field(default=None, db_type="JSONB")

        class Meta:
            is_table = True
            table_name = "native_result_json_aggregate"

    register_table(JsonAggregateResult, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_json_aggregate "
        "(amount numeric, stored_amount numeric, other_numeric numeric, "
        "quantity bigint, total jsonb)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_json_aggregate VALUES "
        "(1.23, 4.56, 2, 10, NULL), (3, 7, 8, 20, NULL)",
        client=db,
    )
    base = JsonAggregateResult
    cases = [
        ("amount", "amount", Sum("amount"), Decimal("4.23")),
        ("amount", "amount", Max("other_numeric"), Decimal("8")),
        ("stored_amount", "renamed", Sum("renamed"), Decimal("11.56")),
        ("total", "total", Sum("quantity"), 30),
    ]
    for client in (db, BytesOnlyClient(db)):
        for alias, field, aggregate, expected in cases:
            query = base.annotate(**{alias: aggregate})
            [model] = await query.all(client=client)
            assert_typed_equal(getattr(model, field), expected)
            [row] = await query.values(alias).all(client=client)
            assert_typed_equal(row[alias], expected)


@pytest.mark.asyncio
async def test_integer_average_keeps_postgres_precision_for_decimal_model_fields(db):
    class AverageResult(Model):
        quantity: int | None = None
        mean: Decimal | None = None

        class Meta:
            is_table = True
            table_name = "native_result_integer_average"

    register_table(AverageResult, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_integer_average (quantity bigint, mean numeric)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_integer_average (quantity) VALUES (0), (0), (1)",
        client=db,
    )
    [expected] = await execute_raw(
        "SELECT avg(quantity)::text AS mean FROM native_result_integer_average",
        client=db,
    )
    query = AverageResult.annotate(mean=Avg("quantity"))
    for client in (db, BytesOnlyClient(db)):
        [model] = await query.all(client=client)
        assert_typed_equal(model.mean, Decimal(expected["mean"]))
        [row] = await query.values("mean").all(client=client)
        assert_typed_equal(row["mean"], float(expected["mean"]))


@pytest.mark.asyncio
async def test_duration_extrema_reach_model_validators_as_timedeltas(db):
    class DurationResult(Model):
        duration: timedelta | None = None
        shortest: timedelta | None = None
        longest: timedelta | None = None

        @field_validator("shortest", "longest", mode="before")
        @classmethod
        def require_duration(cls, value):
            assert value is None or isinstance(value, timedelta)
            return value

        class Meta:
            is_table = True
            table_name = "native_duration_extrema"

    register_table(DurationResult, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_duration_extrema (duration bigint, shortest bigint, longest bigint)",
        client=db,
    )
    query = DurationResult.annotate(shortest=Min("duration"), longest=Max("duration"))
    clients = (db, BytesOnlyClient(db))
    for client in clients:
        [row] = await query.all(client=client)
        assert row.shortest is None and row.longest is None

    await execute_raw(
        "INSERT INTO native_duration_extrema (duration) VALUES (-1), (1500001)", client=db
    )
    for client in clients:
        [row] = await query.all(client=client)
        assert row.shortest == timedelta(microseconds=-1)
        assert row.longest == timedelta(microseconds=1_500_001)

    micros = 2**53 + 1
    await execute_raw(
        "INSERT INTO native_duration_extrema (duration) VALUES ($1)", [micros], client=db
    )
    [row] = await query.all(client=db)
    assert row.longest == timedelta(microseconds=micros)


@pytest.mark.asyncio
async def test_duration_sum_uses_wire_microseconds_for_integer_model_fields(db):
    class DurationSumResult(Model):
        duration: timedelta | None = None
        total: int | None = None

        class Meta:
            is_table = True
            table_name = "native_result_duration_sum"

    register_table(DurationSumResult, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_result_duration_sum (duration bigint, total bigint)",
        client=db,
    )
    await execute_raw(
        "INSERT INTO native_result_duration_sum (duration) VALUES (500000), (1000000)",
        client=db,
    )
    query = DurationSumResult.annotate(total=Sum("duration"))
    for client in (db, BytesOnlyClient(db)):
        [model] = await query.all(client=client)
        assert_typed_equal(model.total, 1_500_000)
        [row] = await query.values("total").all(client=client)
        assert_typed_equal(row["total"], timedelta(seconds=1.5))


@pytest.mark.asyncio
async def test_raw_result_rows_keep_wire_fallbacks_and_duplicate_keys(db):
    query = {
        "proto": 1,
        "op": "raw",
        "table": "",
        "result_kinds": True,
        "sql": """
            SELECT 1 AS label, 2 AS label, '0001-01-02 BC'::date AS bc,
                '10000-01-02'::timestamp AS future, 'infinity'::date AS infinity,
                '24:00'::time AS midnight, '13:30:00+02:00:01'::timetz AS offset,
                '1.2300'::numeric AS scale, ARRAY[[1, 2], [3, 4]] AS matrix,
                ARRAY['2026-11-28'::date, 'infinity', NULL] AS dates
            FROM generate_series(1, 2)
        """,
    }
    native = await fetch_result(db, query)
    wire = await fetch_result(BytesOnlyClient(db), query)
    assert len(native) == len(wire) == 2
    assert native.columns == wire.columns
    rows = native.dicts(native.columns)
    assert_typed_equal(rows, wire.dicts(wire.columns))
    assert rows[0]["label"] == 2
    assert rows[0]["matrix"] is None
    assert rows[0]["dates"] == [date(2026, 11, 28), "infinity", None]
    assert rows[0]["scale"].as_tuple().exponent == -4
    assert rows[0]["offset"].utcoffset() == timedelta(hours=2, seconds=1)
    assert list(rows[0])[2] is list(rows[1])[2]
    assert native.tuples([0, 1, None]) == [(1, 2, None)] * 2
    project = getattr(native, "project_dicts", None)
    assert callable(project)
    keys: list[str | None] = [None] * len(native.columns)
    keys[0], keys[2] = "renamed", "bc"
    assert project(keys) == [{"renamed": 1, "bc": rows[0]["bc"]}] * 2
    assert_typed_equal(project(native.columns), rows)
    with pytest.raises(ValueError, match="projection width"):
        project([])
    assert native.column(0) == [1, 1]
    assert native.relation("missing") is None
    with pytest.raises(ValueError, match="requires a SELECT or Raw operation"):
        await db.execute_rows(build_delete_ir(table="all_types"))


@pytest.mark.asyncio
async def test_raw_rows_preserve_wire_types_and_duplicate_labels(db):
    sql = """
        SELECT '12345678-1234-5678-9abc-def012345678'::uuid AS u,
               1.2300::numeric AS n, '2026-01-02 03:04:05+02'::timestamptz AS t,
               interval '2.5 seconds' AS duration,
               ARRAY[interval '1 day 3 seconds', NULL] AS durations, ARRAY[1, NULL] AS a,
               '{"key":[null,true]}'::jsonb AS j, decode('ff', 'hex') AS b,
               NULL::text AS empty, 1 AS repeated, 2 AS repeated
    """
    expected = [{
        "u": "12345678-1234-5678-9abc-def012345678",
        "n": "1.2300",
        "t": "2026-01-02T01:04:05+00:00",
        "duration": "P0DT2.500000S",
        "durations": ["P1DT3.000000S", None],
        "a": [1, None],
        "j": {"key": [None, True]},
        "b": b"\xff",
        "empty": None,
        "repeated": 2,
    }]
    async with AsyncTransaction(db) as tx:
        for client in (db, tx):
            assert_typed_equal(await execute_raw(sql, client=client), expected)
            assert await execute_raw(sql + " WHERE false", client=client) == []

        count_sql = "SELECT count(*) AS n FROM raw_write"
        assert await execute_raw("CREATE TEMP TABLE raw_write (id int)", client=tx) == []
        assert await execute_raw("INSERT INTO raw_write VALUES (1)", client=tx) == []
        assert await execute_raw(count_sql, client=tx) == [{"n": 1}]
        assert await execute_raw("DELETE FROM raw_write RETURNING id", client=tx) == [{"id": 1}]
        assert await execute_raw(count_sql, client=tx) == [{"n": 0}]


@pytest.mark.asyncio
async def test_json_union_in_text_column_keeps_json_text(db):
    class Document(Model):
        id: int = Field(db_pk=True)
        payload: Json[list[str] | dict[str, str]]
        revision: int

        class Meta:
            is_table = True
            table_name = "native_json_union"

    register_table(Document, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_json_union (id bigint PRIMARY KEY, payload text, revision bigint)",
        client=db,
    )
    await execute_raw(
        """INSERT INTO native_json_union VALUES (1, '{"a":"b"}', 0)""", client=db
    )
    for client in (db, BytesOnlyClient(db)):
        [row] = await Document.query().all(client=client)
        assert row.payload == {"a": "b"}
    [updated] = await Document.filter(id=1).update(
        revision=1, returning=True, client=db
    )
    assert updated.payload == {"a": "b"}


@pytest.mark.asyncio
async def test_lists_with_text_override_on_reads_and_writes(db):
    class Tags(Model):
        id: int = Field(db_pk=True)
        tags: list[str] = Field(default=None, db_type="TEXT", db_default="'{a,b}'")
        numbers: list[int] = Field(default=None, db_type="TEXT", db_default="'{1,2}'")
        revision: int

        class Meta:
            is_table = True
            table_name = "native_text_override"

    class Entry(Model):
        id: int = Field(db_pk=True)
        owner: Tags | None = None

        class Meta:
            is_table = True
            table_name = "native_text_entry"

    for model in (Tags, Entry):
        register_table(model, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_text_override "
        "(id bigint PRIMARY KEY, tags text DEFAULT '{a,b}', "
        "numbers text DEFAULT '{1,2}', revision bigint)",
        client=db,
    )
    await execute_raw(
        "CREATE TABLE native_text_entry (id bigint PRIMARY KEY, owner_id bigint)",
        client=db,
    )
    await execute_raw("INSERT INTO native_text_entry VALUES (1, 1)", client=db)

    def check(row):
        assert row.tags == ["a", "b"]
        assert row.numbers == [1, 2]

    # A filter must match the array text supplied by the server.
    row = await Tags.create(id=1, revision=0, client=db)
    check(row)
    assert await Tags.filter(tags=["a", "b"]).count(using=db.name) == 1
    assert await Tags.filter(tags__in=[["a", "b"], ["c"]]).count(using=db.name) == 1
    row.revision = 1
    check(await row.save(update_fields=["revision"], client=db))
    [updated] = await Tags.filter(id=1).update(revision=2, returning=True, client=db)
    check(updated)
    for client in (db, BytesOnlyClient(db)):
        [row] = await Tags.query().all(client=client)
        check(row)
        [entry] = await Entry.join("owner").all(client=client)
        check(entry.owner)


@pytest.mark.asyncio
async def test_lists_bind_as_array_text_in_text_columns(db):
    class TextLists(Model):
        id: int = Field(db_pk=True)
        tags: list[str] = Field(db_type="TEXT")
        numbers: list[int] = Field(default_factory=list, db_type="VARCHAR(100)")

        class Meta:
            is_table = True
            table_name = "native_text_lists"

    register_table(TextLists, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_text_lists "
        "(id bigint PRIMARY KEY, tags text, numbers varchar(100))",
        client=db,
    )
    tags = ["a", 'say "hi"', "back\\slash", "c,d", "NULL", ""]
    row = await TextLists.create(id=1, tags=tags, numbers=[1, 2], client=db)
    assert row.tags == tags
    assert row.numbers == [1, 2]
    # Writes store PostgreSQL array text, which reads parse back into lists.
    assert await execute_raw(
        "SELECT tags, numbers FROM native_text_lists", client=db
    ) == [
        {
            "tags": r'{a,"say \"hi\"","back\\slash","c,d","NULL",""}',
            "numbers": "{1,2}",
        }
    ]
    for client in (db, BytesOnlyClient(db)):
        [fetched] = await TextLists.query().all(client=client)
        assert fetched.tags == tags
        assert fetched.numbers == [1, 2]

    [updated] = await TextLists.filter(id=1).update(
        tags=["x", "y"], returning=True, client=db
    )
    assert updated.tags == ["x", "y"]
    assert await TextLists.filter(tags=["x", "y"]).count(using=db.name) == 1

    await TextLists.bulk_create(
        [TextLists(id=2, tags=["b"]), TextLists(id=3, tags=[], numbers=[3])],
        client=db,
    )
    rows = await TextLists.query().order_by("id").all(client=db)
    assert [(row.tags, row.numbers) for row in rows] == [
        (["x", "y"], [1, 2]),
        (["b"], []),
        ([], [3]),
    ]

    await (
        InsertQuery(TextLists)
        .values(id=2, tags=["proposed"], numbers=[4])
        .on_conflict_update(["numbers"], values={"tags": ["conflict"]})
        .execute(db)
    )
    found, created = await TextLists.get_or_create(
        tags=["conflict"], defaults={"id": 4}, using=db.name
    )
    assert not created and found.id == 2 and found.numbers == [4]
    changed, created = await TextLists.update_or_create(
        id=2, defaults={"tags": ["changed"]}, using=db.name
    )
    assert not created and changed.tags == ["changed"]
    assert await TextLists.filter(tags=["changed"]).count(using=db.name) == 1


@pytest.mark.asyncio
async def test_coalesce_list_literal_in_text_column(db):
    class NullableTags(Model):
        id: int = Field(db_pk=True)
        tags: list[str] | None = Field(db_type="TEXT")

        class Meta:
            is_table = True
            table_name = "native_nullable_tags"

    register_table(NullableTags, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_nullable_tags (id bigint PRIMARY KEY, tags text)", client=db
    )
    await NullableTags.create(id=1, tags=None, client=db)
    await NullableTags.filter(id=1).update(tags=Coalesce("tags", ["a"]), client=db)
    assert await execute_raw("SELECT tags FROM native_nullable_tags", client=db) == [
        {"tags": "{a}"}
    ]
    [row] = await NullableTags.filter(tags=["a"]).all(client=db)
    assert row.tags == ["a"]


@pytest.mark.asyncio
async def test_float_list_filter_matches_postgres_array_text(db):
    class Samples(Model):
        id: int = Field(db_pk=True)
        samples: list[float] = Field(db_type="TEXT")

        class Meta:
            is_table = True
            table_name = "native_samples"

    register_table(Samples, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_samples (id bigint PRIMARY KEY, samples text)", client=db
    )
    await execute_raw(
        "INSERT INTO native_samples VALUES (1, (ARRAY[1e-7::float8, 1.5])::text)",
        client=db,
    )
    [row] = await Samples.filter(samples=[1e-7, 1.5]).all(client=db)
    assert row.samples == [1e-7, 1.5]


@pytest.mark.asyncio
async def test_json_and_any_lists_keep_bracketed_text(db):
    class Payloads(Model):
        id: int = Field(db_pk=True)
        payload: Json[list[str]] = Field(db_type="TEXT", db_column="stored_payload")
        other: Any = Field(db_type="TEXT")

        class Meta:
            is_table = True
            table_name = "native_payloads"

    register_table(Payloads, overwrite=True)
    await execute_raw(
        "CREATE TABLE native_payloads "
        "(id bigint PRIMARY KEY, stored_payload text, other text)",
        client=db,
    )
    values = ["a", "b"]
    # Pydantic parses the JSON input into a list before the insert binds it.
    row = await Payloads.create(id=1, payload='["a","b"]', other=values, client=db)
    assert row.payload == values
    [fetched] = await Payloads.filter(payload=values).all(client=db)
    assert fetched.payload == values
    assert fetched.other == '["a", "b"]'


@pytest.mark.asyncio
async def test_convert_legacy_list_text(db):
    class LegacyLists(Model):
        id: int = Field(db_pk=True)
        col: list[str] = Field(db_type="TEXT")
        numbers: list[int] = Field(db_type="VARCHAR(100)")

        class Meta:
            is_table = True
            table_name = "t"

    register_table(LegacyLists, overwrite=True)
    await execute_raw(
        "CREATE TABLE t (id bigint PRIMARY KEY, col text, numbers varchar(100))",
        client=db,
    )
    await execute_raw(
        """INSERT INTO t VALUES (1, '["a", "b"]', '[1, 2]')""", client=db
    )
    # Apply the Unreleased changelog query to each plain list column.
    for column in ("col", "numbers"):
        await execute_raw(
            f"UPDATE t SET {column} = ARRAY(SELECT jsonb_array_elements_text({column}::jsonb))::text "
            f"WHERE {column} LIKE '[%';",
            client=db,
        )
    [row] = await LegacyLists.query().all(client=db)
    assert row.col == ["a", "b"] and row.numbers == [1, 2]
    assert await LegacyLists.filter(col=["a", "b"], numbers=[1, 2]).count(using=db.name) == 1
