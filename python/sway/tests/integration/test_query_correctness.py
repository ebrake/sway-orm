"""Query behavior that depends on PostgreSQL evaluation and transaction state."""

import asyncio
import itertools
import json
from typing import Any

import psycopg
import pytest

from sway import Count, Field, Model, Q, RawSQL, atomic
from sway.core.wrapper import DatabaseError
from sway.queries import execute_raw

from .conftest import Author, Comment, Post, Tag

pytestmark = pytest.mark.asyncio


async def test_joined_writes_restrict_the_whole_predicate(db):
    posts = Post.filter(Q(author__name="Alice") | Q(id=4))
    assert await posts.increment("views", using=db.name) == 3
    assert await Post.filter(id=4, views=1).exists(using=db.name)
    assert await Post.filter(id=3, views=80).exists(using=db.name)
    rows = await Post.filter(author__name="Bob", published=True).update(
        using=db.name, title="Updated", returning=True
    )
    assert [row.id for row in rows] == [3]
    assert await Comment.filter(post__author__name="Alice").delete(using=db.name) == 2
    assert await Comment.count(using=db.name) == 1


async def test_joined_delete_matches_every_component_of_the_key(db):
    class LocalPost(Model):
        number: int = Field(db_column="post_no")
        author: Author | None = None

        class Meta:
            is_table = True
            table_name = "local_posts"
            primary_key = ("number", "author_id")

    await execute_raw(
        "CREATE TABLE local_posts (post_no integer, author_id integer, "
        "PRIMARY KEY (post_no, author_id))",
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO local_posts VALUES (1, 1), (1, 2), (2, 1)", using=db.name
    )
    matching = LocalPost.filter(author__name="Alice", number=1)
    assert await matching.delete(using=db.name) == 1
    assert await LocalPost.count(using=db.name) == 2


async def test_exclude_retains_nulls_and_ignores_none_in_in_lists(db):
    async def ids(query):
        return (
            await query.order_by("id").values_list("id", flat=True).all(using=db.name)
        )

    assert await ids(Post.exclude(category_id__in=[1, None])) == [3, 4, 5, 6]
    assert await ids(Post.exclude(category_id=1, published=True)) == [3, 4, 5, 6]
    assert await ids(Post.exclude(Q(category_id=1) | Q(id=6))) == [3, 4, 5]
    assert await ids(Post.exclude(category_id=None)) == [1, 2, 3, 5]
    assert await Post.exclude(category_id__in=[None]).count(using=db.name) == 6
    assert await Post.filter(category_id__in=[None]).count(using=db.name) == 0


def _sql_and(x, y):
    if x is False or y is False:
        return False
    return None if x is None or y is None else True


def _sql_or(x, y):
    if x is True or y is True:
        return True
    return None if x is None or y is None else False


def _excluded(x):
    """``~q`` and ``exclude()``: TRUE unless q is TRUE, NULL included."""
    return x is not True


async def test_negations_keep_unknown_rows_at_every_depth(db):
    class Flag(Model):
        id: int | None = Field(default=None, db_pk=True)
        a: int | None = None
        b: str | None = None
        n: int
        tags: list[str] | None = Field(default=None, db_type="JSONB")

        class Meta:
            is_table = True
            table_name = "negation_flags"

    await execute_raw(
        "CREATE TABLE negation_flags (id integer PRIMARY KEY, a integer, b text, "
        "n integer NOT NULL, tags jsonb)",
        using=db.name,
    )
    rows = [
        {"id": i + 1, "a": a, "b": b, "n": i, "tags": tags}
        for i, (a, b, tags) in enumerate(
            itertools.product((1, 2, None), ("x", "y", None), (["x"], [], None))
        )
    ]
    for row in rows:
        tags = None if row["tags"] is None else json.dumps(row["tags"])
        await execute_raw(
            "INSERT INTO negation_flags VALUES ($1, $2::integer, $3::text, $4, $5::jsonb)",
            [row["id"], row["a"], row["b"], row["n"], tags],
            using=db.name,
        )

    # Each Q with its value in SQL's three-valued logic: None is unknown.
    a, b = Q(a=1), Q(b="x")
    n, pk = Q(n__lt=5), Q(id__in=[1, 2])

    def a_(r):
        return None if r["a"] is None else r["a"] == 1

    def b_(r):
        return None if r["b"] is None else r["b"] == "x"

    def n_(r):
        return r["n"] < 5

    def pk_(r):
        return r["id"] in (1, 2)

    cases = [
        (Flag.filter(~a), lambda r: _excluded(a_(r))),
        (Flag.filter(~~a), lambda r: _excluded(_excluded(a_(r)))),
        (Flag.filter(~(a & b)), lambda r: _excluded(_sql_and(a_(r), b_(r)))),
        (Flag.filter(~(a | b)), lambda r: _excluded(_sql_or(a_(r), b_(r)))),
        (
            Flag.filter(~(a & ~b)),
            lambda r: _excluded(_sql_and(a_(r), _excluded(b_(r)))),
        ),
        (
            Flag.filter(~~(a | ~b)),
            lambda r: _excluded(_excluded(_sql_or(a_(r), _excluded(b_(r))))),
        ),
        (
            Flag.filter(~(n & ~a)),
            lambda r: _excluded(_sql_and(n_(r), _excluded(a_(r)))),
        ),
        (Flag.filter(~(pk | a)), lambda r: _excluded(_sql_or(pk_(r), a_(r)))),
        (Flag.filter(~(n | pk)), lambda r: _excluded(_sql_or(n_(r), pk_(r)))),
        (
            Flag.filter(n).exclude(a=1, b="x"),
            lambda r: n_(r) and _excluded(_sql_and(a_(r), b_(r))),
        ),
        (Flag.exclude(a__range=(None, 1)), lambda r: True),
        (
            Flag.exclude(tags__contains=["x"]),
            lambda r: _excluded(None if r["tags"] is None else "x" in r["tags"]),
        ),
    ]
    for query, expected in cases:
        ids = await query.order_by("id").values_list("id", flat=True).all(using=db.name)
        assert ids == [r["id"] for r in rows if expected(r) is True], query


async def test_counts_take_no_row_locks(db):
    async def table_locks():
        rows = await execute_raw(
            "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() "
            "AND relation = 'posts'::regclass",
            using=db.name,
        )
        return {row["mode"] for row in rows}

    locked = Post.filter(published=True).for_update()
    async with atomic(using=db.name):
        assert await locked.values("author_id").distinct().count(using=db.name) == 3
        assert await locked.group_by("author_id").count(using=db.name) == 3
        shared = Post.filter(id=4).for_share()
        assert await locked.union(shared).count(using=db.name) == 5
        assert await locked.order_by("id")[:2].count(using=db.name) == 2
        assert "RowShareLock" not in await table_locks()
        await locked.all(using=db.name)
        assert "RowShareLock" in await table_locks()


async def test_distinct_model_count_does_not_compare_json(db):
    class Document(Model):
        id: int = Field(db_pk=True)
        category: int
        payload: dict = Field(db_type="JSON")

        class Meta:
            is_table = True
            table_name = "documents"

    await execute_raw(
        "CREATE TABLE documents (id integer PRIMARY KEY, category integer, payload json)",
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO documents VALUES (1, 1, '{}'), (2, 1, '{}')", using=db.name
    )
    assert await Document.filter(category=1).distinct().count(using=db.name) == 2
    projected = Document.filter(category=1).select("payload").distinct()
    assert await projected.count(using=db.name) == 2


async def test_count_set_returning_annotation(db):
    annotated = Post.filter(id=1).annotate(step=RawSQL("generate_series(1, 2)"))
    for query in (annotated, annotated.values("id", "step").distinct()):
        rows = await query.fetch_rows(db)
        assert await query.count(using=db.name) == len(rows) == 2


async def test_count_projected_rows_and_sequential_unions(db):
    assert await Post.values("author_id").distinct().count(using=db.name) == 3
    assert await Post.query().group_by("published").count(using=db.name) == 2
    grouped = Post.annotate(n=Count("*")).group_by("published").having(n__gt=2)
    assert await grouped.count(using=db.name) == 1
    first = Post.filter(id=1)
    pair = first.union(Post.filter(id__in=[1, 2]))
    mixed = pair.union_all(first)
    assert await pair.count(using=db.name) == 2
    assert await mixed.count(using=db.name) == 3
    assert [row.id for row in await mixed.order_by("id").all(using=db.name)] == [
        1,
        1,
        2,
    ]
    nested = first.union(Post.filter(id=2).union_all(first))
    assert await nested.count(using=db.name) == 2
    assert await mixed[:2].count(using=db.name) == 2


async def test_slice_composition_and_empty_terminals(db):
    page = Post.order_by("id")[1:4]
    assert [p.id for p in await page[1:8].all(using=db.name)] == [3, 4]
    assert [p.id for p in await page[1].all(using=db.name)] == [3]
    assert await page[3].first(using=db.name) is None
    assert not await page[3:5].exists(using=db.name)
    assert await page[3:5].count(using=db.name) == 0


async def test_case_insensitive_lookups_with_nondeterministic_collation(db):
    if not await execute_raw(
        "SELECT 1 FROM pg_collation WHERE collprovider = 'i' LIMIT 1", using=db.name
    ):
        pytest.skip("ICU collations unavailable")

    class Label(Model):
        id: int = Field(db_pk=True)
        name: str = Field(db_type='text COLLATE "ci"')

        class Meta:
            is_table = True
            table_name = "collated_labels"

    await execute_raw(
        "CREATE COLLATION ci (provider = icu, locale = 'und-u-ks-level2', "
        "deterministic = false)",
        using=db.name,
    )
    await execute_raw(
        'CREATE TABLE collated_labels (id integer PRIMARY KEY, name text COLLATE "ci")',
        using=db.name,
    )
    await execute_raw(
        "INSERT INTO collated_labels VALUES (1, 'Rust_Code'), (2, 'RustXCode')",
        using=db.name,
    )
    for query in (
        Label.filter(name__icontains="T_C"),
        Label.filter(name__iexact="RUST_CODE"),
    ):
        assert [row.id for row in await query.all(using=db.name)] == [1]


async def test_iexact_uses_declared_turkish_collation(db):
    if not await execute_raw(
        "SELECT 1 FROM pg_collation WHERE collname = 'tr-x-icu' AND collprovider = 'i'",
        using=db.name,
    ):
        pytest.skip("Turkish ICU collation unavailable")

    class TurkishLabel(Model):
        id: int = Field(db_pk=True)
        name: str = Field(db_type='text COLLATE "tr-x-icu"')

        class Meta:
            is_table = True
            table_name = "turkish_labels"

    await execute_raw(
        'CREATE TABLE turkish_labels (id integer PRIMARY KEY, name text COLLATE "tr-x-icu")',
        using=db.name,
    )
    await execute_raw("INSERT INTO turkish_labels VALUES (1, 'I')", using=db.name)
    rows = await TurkishLabel.filter(name__iexact="I").all(using=db.name)
    assert [row.id for row in rows] == [1]


async def test_explain_sees_uncommitted_rows(db):
    async with atomic(using=db.name) as tx:
        await Tag.create(name="uncommitted", using=db.name)
        query = Tag.filter(name="uncommitted")
        implicit: Any = await query.explain(analyze=True, format="json", using=db.name)
        explicit: Any = await query.explain(analyze=True, format="json", client=tx)
        pooled: Any = await query.explain(analyze=True, format="json", client=db)
        assert pooled[0]["Plan"]["Actual Rows"] == 0
        assert implicit[0]["Plan"]["Actual Rows"] == 1
        assert explicit[0]["Plan"]["Actual Rows"] == 1


async def test_explain_failure_keeps_transaction_usable(db):
    kept = Tag.filter(name="kept")
    failing = kept.annotate(boom=RawSQL("1 / (id - id)"))
    async with atomic(using=db.name) as tx:
        await Tag.create(name="kept", using=db.name)
        with pytest.raises(DatabaseError, match="division by zero"):
            await failing.explain(analyze=True, using=db.name)
        with pytest.raises(DatabaseError, match="division by zero"):
            await failing.explain(analyze=True, client=tx)
        async with atomic(using=db.name):
            with pytest.raises(DatabaseError, match="division by zero"):
                await failing.explain(analyze=True, using=db.name)
            assert await kept.count(using=db.name) == 1
        assert await kept.count(using=db.name) == 1
    assert await kept.count(using=db.name) == 1


async def test_cancelled_explain_rolls_back_its_writes(db, monkeypatch):
    await execute_raw("CREATE TABLE explain_writes (id integer)", using=db.name)
    await execute_raw(
        "CREATE FUNCTION explain_write() RETURNS integer LANGUAGE sql "
        "AS 'INSERT INTO explain_writes VALUES (1) RETURNING 1'",
        using=db.name,
    )
    undo_started, release = asyncio.Event(), asyncio.Event()
    execute = psycopg.AsyncConnection.execute

    async def delayed_undo(self, query, *args, **kwargs):
        if str(query).startswith("ROLLBACK TO SAVEPOINT sway_explain"):
            undo_started.set()
            await release.wait()
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", delayed_undo)
    explained = Tag.filter(name="explained")
    writing = explained.annotate(written=RawSQL("explain_write()"))
    async with atomic(using=db.name) as tx:
        await Tag.create(name="explained", using=db.name)
        task = asyncio.create_task(writing.explain(analyze=True, client=tx))
        await undo_started.wait()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await explained.count(using=db.name) == 1
    writes = await execute_raw("SELECT count(*) AS n FROM explain_writes", using=db.name)
    assert writes == [{"n": 0}]
