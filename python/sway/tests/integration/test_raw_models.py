"""`execute_raw(..., model=M)` validates each result row as `M`.

Values reach the model with their native types, as they do for model
queries. A Sway model maps `db_column` names to fields, and one built from a
row that lacks some of its columns saves only the columns the row held.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from sway import atomic, execute_raw
from sway._msgpack import msgpack
from sway.exceptions import ManagerError
from sway.models.utils import _LoadedFieldsSet

from .conftest import AliasedEvent, Event, Post

pytestmark = pytest.mark.asyncio

UUID_A = UUID("550e8400-e29b-41d4-a716-446655440000")


class BytesOnlyClient:
    """A client without native rows, so results arrive as MessagePack."""

    def __init__(self, client):
        self.client = client

    async def execute(self, ir):
        return await self.client.execute(ir)


class Values(BaseModel):
    elapsed: timedelta
    elapsed_items: list[timedelta | None]
    stamp: datetime
    amount: Decimal
    key: UUID
    count: int


VALUES_SQL = """
    SELECT interval '1 day 3 seconds' AS elapsed,
           ARRAY[interval '-1 microsecond', NULL] AS elapsed_items,
           '2026-01-02 03:04:05+02'::timestamptz AS stamp,
           1.2300::numeric AS amount, $1::uuid AS key, 7 AS count
"""


async def test_values_keep_their_native_types(db):
    expected = Values(
        elapsed=timedelta(days=1, seconds=3),
        elapsed_items=[timedelta(microseconds=-1), None],
        stamp=datetime(2026, 1, 2, 1, 4, 5, tzinfo=UTC),
        amount=Decimal("1.2300"),
        key=UUID_A,
        count=7,
    )
    for client in (db, BytesOnlyClient(db)):
        [row] = await execute_raw(VALUES_SQL, [UUID_A], model=Values, client=client)
        assert row == expected
        assert row.amount.as_tuple().exponent == -4


async def test_raw_records_and_arrays_of_records_are_lists(db):
    class Records(BaseModel):
        model_config = ConfigDict(strict=True)
        r: list[str]
        rs: list[list[str]]

    sql = "SELECT ROW(1,'a') AS r, ARRAY[ROW(2,'b')] AS rs"
    expected = [{"r": ["1", "a"], "rs": [["2", "b"]]}]
    assert await execute_raw(sql, client=BytesOnlyClient(db)) == expected
    async with atomic(using=db.name) as tx:
        for client in (db, tx, tx.transaction):
            assert await execute_raw(sql, client=client) == expected
            [row] = await execute_raw(sql, model=Records, client=client)
            assert row.model_dump() == expected[0]


async def test_raw_packs_only_the_request_and_executes_writes_once(db, monkeypatch):
    class Record(BaseModel):
        id: int
        amount: Decimal

    pack = Mock(wraps=msgpack.packb)
    unpack = Mock(wraps=msgpack.unpackb)
    monkeypatch.setattr(msgpack, "packb", pack)
    monkeypatch.setattr(msgpack, "unpackb", unpack)
    async with atomic(using=db.name) as tx:
        for client in (db, tx, tx.transaction):
            pack.reset_mock()
            assert await execute_raw(
                "SELECT 1.2300::numeric AS amount", client=client
            ) == [{"amount": "1.2300"}]
            assert await execute_raw(VALUES_SQL, [UUID_A], model=Values, client=client)
            assert pack.call_count == 2
            assert all(call.args[0]["op"] == "raw" for call in pack.call_args_list)

        await execute_raw("CREATE TEMP TABLE raw_writes (id serial, amount numeric)", client=tx)
        rows = await execute_raw(
            "INSERT INTO raw_writes (amount) VALUES (1.23) RETURNING *",
            client=tx,
            model=Record,
        )
        assert rows == [Record(id=1, amount=Decimal("1.23"))]
        assert await execute_raw("SELECT id FROM raw_writes", client=tx) == [{"id": 1}]
        unpack.assert_not_called()


async def test_db_columns_map_to_fields(aliased_db):
    rows = await execute_raw(
        "SELECT * FROM aliased_events ORDER BY id",
        model=AliasedEvent,
        using=aliased_db.name,
    )
    assert rows == await AliasedEvent.order_by("id").all(using=aliased_db.name)
    assert [row.title for row in rows] == ["Morning A", "Midnight"]


async def test_a_full_row_saves_like_a_model_query(db):
    [post] = await execute_raw(
        "SELECT * FROM posts WHERE id = $1", [1], model=Post, client=db
    )
    queried = await Post.get(id=1, using=db.name)
    assert post == queried
    assert not isinstance(post.model_fields_set, _LoadedFieldsSet)
    post.views = 121
    await post.save(using=db.name)
    assert (await Post.get(id=1, using=db.name)).views == 121


async def test_a_partial_row_saves_only_its_columns(db):
    before = await Post.get(id=1, using=db.name)
    [post] = await execute_raw(
        "SELECT id, title FROM posts WHERE id = $1", [1], model=Post, client=db
    )
    assert isinstance(post.model_fields_set, _LoadedFieldsSet)
    assert post.views == 0  # the field's default, not the stored value
    post.title = "Renamed"
    await post.save(using=db.name)
    after = await Post.get(id=1, using=db.name)
    assert after.title == "Renamed"
    assert after.model_dump(exclude={"title"}) == before.model_dump(exclude={"title"})


async def test_a_row_without_its_primary_key_cannot_be_saved(db):
    [post] = await execute_raw(
        "SELECT title, body FROM posts WHERE id = $1", [1], model=Post, client=db
    )
    count = await Post.count(using=db.name)
    with pytest.raises(ManagerError, match="primary key"):
        await post.save(using=db.name)
    assert await Post.count(using=db.name) == count


async def test_columns_that_are_not_fields_are_ignored(db):
    posts = await execute_raw(
        "SELECT *, count(*) OVER () AS total FROM posts ORDER BY id",
        model=Post,
        client=db,
    )
    assert posts == await Post.order_by("id").all(using=db.name)
    assert not isinstance(posts[0].model_fields_set, _LoadedFieldsSet)


async def test_returning_rows_validate_as_models(event_db):
    stamp = datetime(2026, 5, 1, 12, 0)
    [event] = await execute_raw(
        "INSERT INTO events (title, created_at) VALUES ($1, $2::timestamp) RETURNING *",
        ["Inserted", stamp],
        model=Event,
        using=event_db.name,
    )
    assert event.id is not None
    assert event == await Event.get(id=event.id, using=event_db.name)


async def test_rows_read_in_the_active_transaction(event_db):
    sql = "INSERT INTO events (title, created_at) VALUES ($1, $2::timestamp) RETURNING *"
    with pytest.raises(RuntimeError, match="roll back"):
        async with atomic(using=event_db.name):
            [event] = await execute_raw(
                sql,
                ["Rolled back", datetime(2026, 5, 1)],
                model=Event,
                using=event_db.name,
            )
            [seen] = await execute_raw(
                "SELECT * FROM events WHERE id = $1",
                [event.id],
                model=Event,
                using=event_db.name,
            )
            assert seen == event
            raise RuntimeError("roll back")
    assert await Event.get_or_none(id=event.id, using=event_db.name) is None


async def test_a_mismatched_row_raises_validation_error(db):
    with pytest.raises(ValidationError):
        await execute_raw("SELECT 'x' AS count", model=Values, client=db)
