"""bulk_create and bulk_update split past PostgreSQL's 65,535 bind
parameters, and run their statements in one transaction."""

from __future__ import annotations

import pytest

from sway import atomic
from sway.core.wrapper import UniqueViolationError as CoreUniqueViolationError
from sway.exceptions import IntegrityError
from sway.queries.raw import execute_raw

from .conftest import AllTypes, Author, Tag

PAST_LIMIT = 70_000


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
async def test_bulk_update_is_all_or_nothing(db):
    first = await Author.create(name="first", email="first@test.com", using=db.name)
    second = await Author.create(name="second", email="second@test.com", using=db.name)
    taken = await Author.create(name="taken", email="taken@test.com", using=db.name)
    first.email = "renamed@test.com"
    second.email = taken.email

    # bulk_update raises the core error class; only create-style paths map it
    # onto sway.exceptions.
    with pytest.raises(CoreUniqueViolationError):
        await Author.bulk_update(
            [first, second], ["email"], using=db.name, batch_size=1
        )

    stored = await Author.get(id=first.id, using=db.name)
    assert stored.email == "first@test.com"


@pytest.mark.asyncio
async def test_bulk_update_case_when_past_the_limit(db):
    # List fields keep the CASE WHEN form, 3 parameters per object.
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
