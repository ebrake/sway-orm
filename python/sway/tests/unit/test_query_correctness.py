"""Regression tests for query and write safety."""

import msgpack
import pytest

from sway import Coalesce, Field, Lower, Model, RawSQL
from sway.core import wrapper
from sway.core.ir import filter_condition
from sway.exceptions import UniqueViolationError
from sway.models.registry import register_table
from sway.queries.q import Q
from sway.tests.helpers import StubExecuteClient


class Item(Model):
    id: int = Field(db_pk=True)
    price: int

    class Meta:
        is_table = True


class Scribe(Model):
    id: int = Field(db_pk=True)
    name: str

    class Meta:
        is_table = True


class Manuscript(Model):
    id: int | None = Field(default=None, db_pk=True)
    words: int
    note: str | None = None
    scribe: Scribe | None = None

    class Meta:
        is_table = True


def test_negation_checks_null_only_where_the_column_can_be_null():
    register_table(Scribe)
    register_table(Manuscript)

    def where(query):
        return query.sql()[0].split(" WHERE ", 1)[1]

    # A primary key is NOT NULL even when its annotation allows None.
    assert where(Manuscript.exclude(id=1)) == 'NOT "id" = $1'
    in_list = where(Manuscript.exclude(id__in=[1, 2]))
    assert in_list.startswith("NOT ") and "IS" not in in_list, in_list
    assert where(Manuscript.exclude(words__lt=5)) == 'NOT "words" < $1'
    assert where(Manuscript.exclude(note="x")) == '(NOT "note" = $1) OR "note" IS NULL'
    # A LEFT JOIN can make a NOT NULL column NULL.
    joined = where(Manuscript.exclude(scribe__name="x"))
    assert joined.startswith("(NOT ") and joined.endswith('"name" IS NULL'), joined


@pytest.mark.asyncio
async def test_distinct_count_skips_deduplication_only_with_the_full_key():
    register_table(Scribe)
    register_table(Manuscript)

    class Keyless(Model):
        value: int

        class Meta:
            is_table = True

    class Edition(Model):
        number: int = Field(db_column="edition_no")
        language: str

        class Meta:
            is_table = True
            primary_key = ("number", "language")

    async def count_ir(query):
        client = StubExecuteClient([[{"_count": 2}]])
        await query.distinct().count(client=client)
        return client.calls[0]

    ir = await count_ir(Manuscript.filter(words=1))
    assert "distinct" not in ir
    sql, _ = wrapper.render_sql_debug(msgpack.packb(ir), "postgres", False)
    assert sql.startswith("SELECT COUNT(*)") and ' WHERE "words" = $1' in sql
    assert sql.count("SELECT") == 1
    assert "distinct" not in await count_ir(Manuscript.query().select("note"))
    assert (await count_ir(Manuscript.values("note")))["distinct"]
    raw = RawSQL("generate_series(1, 2)")
    for expr in (raw, Coalesce(raw, 0)):
        annotated = Manuscript.annotate(step=expr)
        assert (await count_ir(annotated.values("id", "step")))["distinct"]
        assert "distinct" not in await count_ir(annotated.values("id"))
    scalar = Manuscript.annotate(x=Lower("note")).values("id", "x")
    assert "distinct" not in await count_ir(scalar)
    assert (await count_ir(Manuscript.values("scribe_id")))["distinct"]
    assert "distinct" not in await count_ir(Manuscript.values("id", "scribe_id"))
    assert "distinct" not in await count_ir(Manuscript.join("scribe"))
    assert (await count_ir(Keyless.query()))["distinct"]
    assert (await count_ir(Edition.values("number")))["distinct"]
    assert "distinct" not in await count_ir(Edition.values("number", "language"))


@pytest.mark.asyncio
async def test_reject_unsupported_writes_and_terminals_before_execution():
    client = StubExecuteClient([])
    base = Item.query()
    for query in (base[1:3], base.offset(2), base.limit(0), base.order_by("-id")):
        with pytest.raises(ValueError, match="sliced|ordered"):
            await query.update(price=0, client=client)
        with pytest.raises(ValueError, match="sliced|ordered"):
            await query.increment("price", client=client)
        with pytest.raises(ValueError, match="sliced|ordered"):
            await query.delete(client=client)
    with pytest.raises(ValueError, match="sliced"):
        await base[:3].last(client=client)
    with pytest.raises(ValueError, match="annotate"):
        await base.group_by("price").sum("price", client=client)
    with pytest.raises(ValueError, match="steps"):
        base[1:4:2]
    assert not client.calls


@pytest.mark.asyncio
async def test_writes_translate_core_exceptions():
    class FailingClient:
        async def execute(self, ir) -> bytes:
            raise wrapper.UniqueViolationError("duplicate")

    client = FailingClient()
    item = Item(id=1, price=1)
    for write in (
        lambda: Item.filter(id=1).update(price=2, client=client),
        lambda: Item.filter(id=1).increment("price", client=client),
        lambda: Item.filter(id=1).delete(client=client),
        lambda: Item.bulk_update([item], ["price"], client=client),
        lambda: item.save(client=client),
    ):
        with pytest.raises(UniqueViolationError, match="duplicate") as exc:
            await write()
        assert isinstance(exc.value.__cause__, wrapper.UniqueViolationError)


@pytest.mark.asyncio
async def test_mutations_use_only_joins_referenced_by_filters():
    register_table(Item)

    class Author(Model):
        id: int = Field(db_pk=True)
        status: str
        profile: Item

        class Meta:
            is_table = True

    class Event(Model):
        timestamp: int
        author: Author

        class Meta:
            is_table = True

    class Post(Model):
        id: int = Field(db_pk=True)
        author: Author
        category: Item

        class Meta:
            is_table = True

    client = StubExecuteClient([{"affected": 1}] * 7)
    events = Event.join("author").filter(timestamp=1)
    await events.update(timestamp=2, client=client)
    await events.delete(client=client)
    await Post.join("author").filter(id=1).delete(client=client)
    for call in client.calls:
        assert "joins" not in call and "mutation_keys" not in call

    await Post.join("author").filter(
        Q(filter_condition("author.status", "=", "active"))
    ).delete(client=client)
    posts = Post.join("author", "category")
    await posts.filter(author__status="active").delete(client=client)
    await posts.exclude(author__status="active").delete(client=client)
    await posts.filter(author__profile__price=1).delete(client=client)
    assert [[join["path"] for join in call["joins"]] for call in client.calls[3:]] == [
        ["author"],
        ["author"],
        ["author"],
        ["author", "author__profile"],
    ]
    with pytest.raises(ValueError, match="Joined mutations require a primary key"):
        await Event.filter(author__status="active").delete(client=client)
