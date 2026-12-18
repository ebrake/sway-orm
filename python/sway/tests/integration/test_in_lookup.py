"""`__in` lists bind as one array parameter.

PostgreSQL allows at most 65,535 bind parameters in one statement. These
tests use lists longer than that through every path that compiles `__in`,
and check that typed lists still match as they did with one parameter per
value.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from sway import Field, Model, Q
from sway.models.registry import register_table
from sway.queries.raw import execute_raw

from .conftest import AllTypes, Author, BytesModel, Post, Tag

PAST_LIMIT = 70_000


async def _many_authors(db) -> list[int]:
    await execute_raw(
        "INSERT INTO authors (name, email, active) "
        "SELECT 'bulk ' || g, 'bulk' || g || '@test.com', TRUE "
        f"FROM generate_series(1, {PAST_LIMIT}) AS g",
        using=db.name,
    )
    authors = await (
        Author.filter(name__startswith="bulk ")
        .order_by("id")
        .values_list("id", flat=True)
        .all(using=db.name)
    )
    assert len(authors) == PAST_LIMIT
    return list(authors)


class TextOverride(Model):
    """Text columns whose `db_type` gives them other comparison rules."""

    id: int | None = Field(default=None, db_pk=True)
    email: str = Field(db_type="CITEXT")
    code: str = Field(db_type="short_code")
    fixed: str = Field(db_type="CHAR(3)")

    class Meta:
        is_table = True
        table_name = "text_overrides"


async def _ids(query, db) -> list[int]:
    return sorted(await query.values_list("id", flat=True).all(using=db.name))


class TestPastTheParameterLimit:
    @pytest.mark.asyncio
    async def test_filter_and_exclude(self, db):
        ids = await _many_authors(db)
        total = await Author.count(using=db.name)

        assert await Author.filter(id__in=ids).count(using=db.name) == PAST_LIMIT
        assert (
            await Author.exclude(id__in=ids).count(using=db.name)
            == total - PAST_LIMIT
        )
        assert (
            await Author.filter(~Q(id__in=ids)).count(using=db.name)
            == total - PAST_LIMIT
        )

    @pytest.mark.asyncio
    async def test_update_and_delete(self, db):
        ids = await _many_authors(db)

        updated = await Author.filter(id__in=ids).update(
            active=False, using=db.name
        )
        assert updated == PAST_LIMIT
        assert (
            await Author.filter(id__in=ids, active=False).count(using=db.name)
            == PAST_LIMIT
        )

        deleted = await Author.filter(id__in=ids).delete(using=db.name)
        assert deleted == PAST_LIMIT
        assert await Author.filter(id__in=ids).count(using=db.name) == 0

    @pytest.mark.asyncio
    async def test_reverse_fk_prefetch(self, db):
        ids = await _many_authors(db)
        await Post.create(title="Last", author_id=ids[-1], using=db.name)

        authors = (
            await Author.filter(name__startswith="bulk ")
            .prefetch("posts")
            .order_by("id")
            .all(using=db.name)
        )
        assert len(authors) == PAST_LIMIT
        assert [p.title for p in authors[-1].posts] == ["Last"]
        assert authors[0].posts == []

    @pytest.mark.asyncio
    async def test_many_to_many_prefetch(self, db):
        author = await Author.create(
            name="Prolific", email="prolific@test.com", using=db.name
        )
        await execute_raw(
            "INSERT INTO posts (title, body, author_id, views, published) "
            "SELECT 'bulk ' || g, '', "
            f"{author.id}, 0, FALSE FROM generate_series(1, {PAST_LIMIT}) AS g",
            using=db.name,
        )
        tag = await Tag.create(name="bulk-tag", using=db.name)
        last = await Post.filter(title=f"bulk {PAST_LIMIT}").get(using=db.name)
        await execute_raw(
            f"INSERT INTO post_tags (post_id, tag_id) VALUES ({last.id}, {tag.id})",
            using=db.name,
        )

        posts = (
            await Post.filter(title__startswith="bulk ")
            .prefetch("tags")
            .order_by("id")
            .all(using=db.name)
        )
        assert len(posts) == PAST_LIMIT
        assert [t.name for t in posts[-1].tags] == ["bulk-tag"]
        assert posts[0].tags == []


class TestTypedLists:
    @pytest.mark.asyncio
    async def test_scalar_types_match(self, db):
        low = UUID("10000000-0000-4000-8000-000000000001")
        high = UUID("90000000-0000-4000-8000-000000000003")
        moment = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
        first = await AllTypes.create(
            int_val=1,
            str_val="a",
            float_val=1.5,
            bool_val=True,
            datetime_val=moment,
            date_val=date(2024, 1, 2),
            uuid_val=low,
            decimal_val=Decimal("2"),
            using=db.name,
        )
        await AllTypes.create(
            int_val=2,
            str_val="b",
            float_val=2.5,
            bool_val=False,
            date_val=date(2025, 1, 2),
            uuid_val=high,
            decimal_val=Decimal("3.25"),
            using=db.name,
        )

        cases = [
            {"int_val__in": [1, 1 << 40]},
            {"str_val__in": ["a", "z"]},
            {"float_val__in": [1.5, 9.0]},
            {"bool_val__in": [True]},
            {"datetime_val__in": [moment]},
            {"date_val__in": [date(2024, 1, 2)]},
            {"uuid_val__in": [low, str(UUID(int=7))]},
            {"decimal_val__in": [2, 7]},
            {"decimal_val__in": [Decimal("2.0000"), Decimal("9")]},
        ]
        for filters in cases:
            rows = await AllTypes.filter(**filters).all(using=db.name)
            assert [row.id for row in rows] == [first.id], filters

    @pytest.mark.asyncio
    async def test_bytes_match(self, db):
        row = await BytesModel.create(data=b"\x00\x01", using=db.name)
        await BytesModel.create(data=b"\x02", using=db.name)
        rows = await BytesModel.filter(data__in=[b"\x00\x01", b"\xff"]).all(
            using=db.name
        )
        assert [r.id for r in rows] == [row.id]

    @pytest.mark.asyncio
    async def test_null_elements_ignored_under_exclusion(self, db):
        # posts.category_id: two seeded posts have no category.
        with_category = await Post.filter(category_id=1).count(using=db.name)
        total = await Post.count(using=db.name)

        # NULL in the list never matches a NULL column.
        assert (
            await Post.filter(category_id__in=[1, None]).count(using=db.name)
            == with_category
        )
        # Both exclusions keep NULL columns and ignore None in the list.
        assert (
            await Post.exclude(category_id__in=[1, None]).count(using=db.name)
            == total - with_category
        )
        assert (
            await Post.exclude(category_id__in=[1]).count(using=db.name)
            == total - with_category
        )

    @pytest.mark.asyncio
    async def test_empty_list(self, db):
        total = await Post.count(using=db.name)
        assert await Post.filter(id__in=[]).count(using=db.name) == 0
        assert await Post.exclude(id__in=[]).count(using=db.name) == total

    @pytest.mark.asyncio
    async def test_text_overrides_compare_as_one_value_does(self, db):
        # Psycopg binds a string as text, so `col = $1` compares as text: a
        # CITEXT column case-sensitively, a domain without its CHECK, and a
        # CHAR column with trailing spaces significant. An IN list must
        # compare the same way, however long.
        register_table(TextOverride)
        for stmt in [
            "CREATE EXTENSION IF NOT EXISTS citext",
            "CREATE DOMAIN short_code AS text CHECK (length(VALUE) <= 3)",
            "CREATE TABLE text_overrides (id BIGSERIAL PRIMARY KEY, "
            "email citext NOT NULL, code short_code NOT NULL, fixed char(3) NOT NULL)",
            "INSERT INTO text_overrides (email, code, fixed) "
            "VALUES ('a@x.com', 'ab', 'ab'), ('b@x.com', 'cd', 'cd')",
        ]:
            await execute_raw(stmt, using=db.name)

        padding = [f"pad{i}" for i in range(PAST_LIMIT)]
        cases = [
            ("email", "A@x.com"),
            ("email", "a@x.com"),
            ("code", "ab"),
            ("code", "toolong"),
            ("fixed", "ab "),
            ("fixed", "ab"),
        ]
        for column, value in cases:
            matched = await _ids(TextOverride.filter(**{column: value}), db)
            unmatched = await _ids(TextOverride.exclude(**{column: value}), db)
            for values in ([value], [value, *padding]):
                lookup = {f"{column}__in": values}
                case = (column, value, len(values))
                assert await _ids(TextOverride.filter(**lookup), db) == matched, case
                assert await _ids(TextOverride.exclude(**lookup), db) == unmatched, case


@pytest.mark.asyncio
async def test_uuid_in_binds_complete_list_in_pool_and_transaction(db, monkeypatch):
    from sway import atomic
    from sway.core import _psycopg
    from sway.core._parameters import UUIDQuery

    ids = [UUID(int=i) for i in range(1, 1025)]
    for value in (UUID(int=0), ids[0], ids[-1], None):
        await AllTypes.create(uuid_val=value, using=db.name)

    native_binds = []
    bind_params = _psycopg._bind_params

    def record_bind(packed, tagged):
        native_binds.append(isinstance(packed, UUIDQuery))
        return bind_params(packed, tagged)

    monkeypatch.setattr(_psycopg, "_bind_params", record_bind)
    query = AllTypes.filter(uuid_val__in=[*ids, None, ids[0]]).order_by("id")
    assert [row.uuid_val for row in await query.all(using=db.name)] == [ids[0], ids[-1]]
    assert native_binds == [True]
    async with atomic(using=db.name):
        native_binds.clear()
        assert await query.count(using=db.name) == 2
        assert native_binds == [True]
        native_binds.clear()
        plan: Any = await query.explain(analyze=True, format="json", using=db.name)
        assert plan[0]["Plan"]["Actual Rows"] == 2
        assert native_binds == [True]
        native_binds.clear()
        assert await query.values_list("uuid_val", flat=True).limit(1).offset(1).all(
            using=db.name
        ) == [ids[-1]]
        assert native_binds == [True]


@pytest.mark.asyncio
async def test_nested_uuid_slots_and_nullable_exclusion(db):
    from sway import atomic

    zero, first, last = UUID(int=0), UUID(int=1), UUID(int=2)
    for value in (zero, first, last, None):
        await AllTypes.create(uuid_val=value, using=db.name)
    query = (
        AllTypes.filter(Q(uuid_val__in=[first]) | Q(uuid_val__in=[str(zero)]))
        .exclude(uuid_val__in=[zero, last])
        .order_by("id")
    )
    assert [row.uuid_val for row in await query.all(using=db.name)] == [first]
    async with atomic(using=db.name):
        assert await query.count(using=db.name) == 1
        plan: Any = await query.explain(analyze=True, format="json", using=db.name)
        assert plan[0]["Plan"]["Actual Rows"] == 1
        rows = await AllTypes.exclude(
            Q(uuid_val__in=[zero, first]) | Q(uuid_val__in=[last])
        ).all(using=db.name)
        assert [row.uuid_val for row in rows] == [None]
