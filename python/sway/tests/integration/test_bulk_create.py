"""`bulk_create` binds one array parameter per column and inserts with
`unnest`; list fields bind as one array of array literals."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from .conftest import ArrayDoc, Author, NullableTypes, TemporalArray

PAST_LIMIT = 70_000


@pytest.mark.asyncio
async def test_objects_past_the_parameter_limit_in_one_statement(db):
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
