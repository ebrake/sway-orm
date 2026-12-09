"""bulk_create splits past PostgreSQL's 65,535 bind parameters and runs its
statements in one transaction; bulk_update fits any size in one statement."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from sway import Field, Model, atomic
from sway.exceptions import ForeignKeyViolationError, IntegrityError, ManagerError
from sway.queries.raw import execute_raw

from .conftest import AllTypes, ArrayDoc, Author, NullableTypes, Tag, TemporalArray

PAST_LIMIT = 70_000


class BatchTreeNode(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = ""
    parent: BatchTreeNode | None = None

    class Meta:
        is_table = True
        table_name = "batch_tree_nodes"


class DeferredLink(Model):
    id: int | None = Field(default=None, db_pk=True)
    author_id: int

    class Meta:
        is_table = True
        table_name = "deferred_links"


class CharKeyed(Model):
    id: str = Field(db_pk=True, max_length=3, db_type="CHAR(3)")
    name: str = ""
    note: str | None = Field(default=None, exclude_if=lambda value: value is None)

    class Meta:
        is_table = True
        table_name = "char_keyed"


@pytest.mark.asyncio
async def test_bulk_create_past_the_limit_by_default(db):
    authors = [
        Author(name=f"bulk {i}", email=f"bulk{i}@test.com") for i in range(PAST_LIMIT)
    ]
    created = await Author.bulk_create(authors, using=db.name)
    assert len(created) == PAST_LIMIT
    assert all(author.id is not None for author in authors)
    assert (
        await Author.filter(name__startswith="bulk ").count(using=db.name)
        == PAST_LIMIT
    )


@pytest.mark.asyncio
async def test_bulk_create_matches_generated_keys_in_order(db):
    authors = [
        Author(name=f"bulk {i}", email=f"bulk{i}@test.com") for i in range(PAST_LIMIT)
    ]
    await Author.bulk_create(authors, using=db.name)
    stored = dict(
        await Author.filter(name__startswith="bulk ")
        .values_list("id", "name")
        .all(using=db.name)
    )
    assert all(stored[author.id] == author.name for author in authors)


@pytest.mark.asyncio
async def test_bulk_create_round_trips_each_type(db):
    rows = [
        NullableTypes(
            int_val=2**40,
            str_val="text",
            float_val=1.5,
            bool_val=True,
            datetime_val=datetime(2026, 1, 2, 3, 4, 5),
            date_val=date(2026, 1, 2),
            time_val=time(3, 4, 5),
            uuid_val=uuid4(),
            decimal_val=Decimal("12.3456789012"),
            json_val={"a": [1, 2]},
        ),
        NullableTypes(
            int_val=None,
            str_val=None,
            float_val=None,
            bool_val=None,
            datetime_val=None,
            date_val=None,
            time_val=None,
            uuid_val=None,
            decimal_val=None,
            json_val=None,
        ),
    ]
    await NullableTypes.bulk_create(rows, using=db.name)
    for row in rows:
        stored = await NullableTypes.get(id=row.id, using=db.name)
        assert stored.model_dump() == row.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [None, 10])
async def test_bulk_create_is_all_or_nothing(db, batch_size):
    count = PAST_LIMIT if batch_size is None else 50
    authors = [
        Author(name=f"bulk {i}", email=f"bulk{i}@test.com") for i in range(count)
    ]
    # The last statement's last row repeats the first row's unique email.
    authors[-1].email = authors[0].email

    with pytest.raises(IntegrityError):
        await Author.bulk_create(authors, using=db.name, batch_size=batch_size)

    assert await Author.filter(name__startswith="bulk ").count(using=db.name) == 0
    assert all(author.id is None for author in authors)


@pytest.mark.asyncio
async def test_bulk_create_inside_atomic_shares_the_transaction(db):
    tags = [Tag(name=f"batch_{i}") for i in range(30)]
    with pytest.raises(RuntimeError, match="undo"):
        async with atomic(using=db.name):
            await Tag.bulk_create(tags, using=db.name, batch_size=10)
            raise RuntimeError("undo")
    assert await Tag.filter(name__startswith="batch_").count(using=db.name) == 0


@pytest.mark.asyncio
async def test_bulk_update_case_when_in_one_statement(db):
    # A list field's values bind as one array of array literals.
    count = 30_000
    await execute_raw(
        "INSERT INTO all_types (int_val, str_val, float_val, bool_val) "
        f"SELECT g, '', 0, FALSE FROM generate_series(1, {count}) AS g",
        using=db.name,
    )
    rows = await AllTypes.filter(int_val__gte=1).all(using=db.name)
    assert len(rows) == count
    for row in rows:
        row.int_list = [row.int_val, 0]

    assert await AllTypes.bulk_update(rows, ["int_list"], using=db.name) == count
    sample = await AllTypes.get(int_val=count, using=db.name)
    assert sample.int_list == [count, 0]


@pytest.mark.asyncio
async def test_bulk_create_refers_to_a_key_an_earlier_batch_generated(db):
    await execute_raw(
        "CREATE TABLE batch_tree_nodes (id SERIAL PRIMARY KEY, name TEXT NOT NULL, "
        "parent_id INTEGER REFERENCES batch_tree_nodes (id))",
        using=db.name,
    )
    parent = BatchTreeNode(name="parent")
    child = BatchTreeNode(name="child", parent=parent)
    await BatchTreeNode.bulk_create([parent, child], using=db.name, batch_size=1)
    assert parent.id is not None
    assert child.parent_id == parent.id
    stored = await BatchTreeNode.get(id=child.id, using=db.name)
    assert stored.parent_id == parent.id


@pytest.mark.asyncio
async def test_bulk_create_translates_a_deferred_violation_at_commit(db):
    await execute_raw(
        "CREATE TABLE deferred_links (id SERIAL PRIMARY KEY, author_id INTEGER "
        "NOT NULL REFERENCES authors (id) DEFERRABLE INITIALLY DEFERRED)",
        using=db.name,
    )
    links = [DeferredLink(author_id=999), DeferredLink(author_id=998)]
    with pytest.raises(ForeignKeyViolationError):
        await DeferredLink.bulk_create(links, using=db.name, batch_size=1)
    assert await DeferredLink.filter().count(using=db.name) == 0
    assert all(link.id is None for link in links)


@pytest.mark.asyncio
async def test_bulk_update_where_matches_keys_as_each_case_branch_does(db):
    # IN resolves two text keys against CHAR(3) as CHAR, ignoring trailing
    # spaces, while each WHEN compares as text: "ab " must not reach "ab".
    # String keys of objects that set different fields take CASE WHEN.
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


@pytest.mark.asyncio
async def test_bulk_create_in_atomic_rolls_back_on_a_client_side_error(db):
    rows = [AllTypes(int_val=1), AllTypes(int_val=2**64)]  # Past MessagePack's range.
    async with atomic(using=db.name):
        with pytest.raises(ManagerError):
            await AllTypes.bulk_create(rows, using=db.name, batch_size=1)
        # The first batch rolled back to the savepoint; the transaction stays usable.
        assert await AllTypes.filter(int_val=1).count(using=db.name) == 0
    assert await AllTypes.filter(int_val=1).count(using=db.name) == 0


@pytest.mark.asyncio
async def test_bulk_lists_round_trip_through_array_literals(db):
    tricky = ['a"b', "c\\d", "{e,f}", "NULL", "", " g ", None]
    docs = [
        ArrayDoc(
            name="full",
            tags=tricky,
            scores=[1, -(2**62), 0],
            amounts=[Decimal("1.50"), Decimal("-0.01")],
            ids=[uuid4(), uuid4()],
            times=[datetime(2026, 1, 2, 3, 4, 5, 678901), datetime(1, 1, 1)],
            items=[{"k": 'v"'}, "s"],
        ),
        ArrayDoc(
            name="empty", tags=[], scores=[], amounts=[], ids=[], times=[], items=[]
        ),
        # Every object sets the same fields, so the rows bind as arrays.
        ArrayDoc(
            name="null",
            tags=None,
            scores=None,
            amounts=None,
            ids=None,
            times=None,
            items=None,
        ),
    ]
    await ArrayDoc.bulk_create(docs, using=db.name)
    for doc in docs:
        stored = await ArrayDoc.get(id=doc.id, using=db.name)
        assert stored.model_dump() == doc.model_dump()

    docs[0].tags, docs[1].tags = docs[1].tags, list(reversed(tricky))
    docs[2].scores = [7]
    affected = await ArrayDoc.bulk_update(
        docs, ["tags", "scores"], using=db.name
    )
    assert affected == 3
    for doc in docs:
        stored = await ArrayDoc.get(id=doc.id, using=db.name)
        assert (stored.tags, stored.scores) == (doc.tags, doc.scores)

    temporal = [
        TemporalArray(
            durations=[timedelta(days=1, microseconds=1), timedelta(0)],
            dates=[date(2026, 1, 2), date(9999, 12, 31)],
            times=[time(0, 0), time(23, 59, 59, 999999)],
        )
    ]
    await TemporalArray.bulk_create(temporal, using=db.name)
    stored = await TemporalArray.get(id=temporal[0].id, using=db.name)
    assert stored.model_dump() == temporal[0].model_dump()
