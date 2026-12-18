"""Exercise get_or_create with independent connections and explicit transactions."""

import asyncio

import pytest

from sway import Field, Model, atomic
from sway.core.wrapper import DatabaseError
from sway.exceptions import ExclusionViolationError, UniqueViolationError
from sway.queries import execute_raw

from .conftest import Author

pytestmark = pytest.mark.asyncio


@pytest.fixture
def unique_race(db, monkeypatch):
    async def insert_winner(self, *, is_create, update_fields):
        if self.name == "Loser":
            # Commit on the pool after the lookup, before our INSERT.
            await Author.create(email=self.email, name="Winner", client=db)

    monkeypatch.setattr(Author, "pre_save", insert_winner)


async def test_get_or_create_preserves_unique_violation_without_savepoint(
    db, unique_race
):
    class Client:
        async def execute(self, ir):
            return await tx.execute(ir)

    with pytest.raises(UniqueViolationError, match="email") as caught:
        async with atomic(using=db.name) as tx:
            await Author.get_or_create(
                email="winner@test.com", defaults={"name": "Loser"}, client=Client()
            )
    assert isinstance(caught.value.__cause__, DatabaseError)


@pytest.mark.parametrize("transactional", [False, True])
async def test_get_or_create_recovers_after_unique_violation(
    db, unique_race, transactional
):
    async def race():
        author, created = await Author.get_or_create(
            email="winner@test.com", defaults={"name": "Loser"}, using=db.name
        )
        assert author.name == "Winner" and not created
        assert await Author.filter(email=author.email).count(using=db.name) == 1

    if not transactional:
        await race()
        return
    async with atomic(using=db.name):
        await race()
        with pytest.raises(UniqueViolationError, match="email"):
            await Author.get_or_create(
                name="Someone else", defaults={"email": "bob@test.com"}, using=db.name
            )
        assert await Author.count(using=db.name) == 4


async def test_concurrent_get_or_create_in_one_transaction(db):
    async with atomic(using=db.name) as tx:
        same = await asyncio.gather(
            *(
                Author.get_or_create(
                    email="carol@test.com", defaults={"name": "Carol"}, client=tx
                )
                for _ in range(2)
            )
        )
        assert sorted(created for _, created in same) == [False, True]
        assert same[0][0].id == same[1][0].id
        different = await asyncio.gather(
            *(
                Author.get_or_create(email=email, defaults={"name": "New"}, client=tx)
                for email in ("dave@test.com", "erin@test.com")
            )
        )
        assert [created for _, created in different] == [True, True]
        emails = ["carol@test.com", "dave@test.com", "erin@test.com"]
        assert await Author.filter(email__in=emails).count(using=db.name) == 3


async def test_get_or_create_on_a_composite_key(db):
    class Seat(Model):
        venue: int
        number: str
        holder: str | None = None

        class Meta:
            is_table = True
            table_name = "get_or_create_seats"
            primary_key = ("venue", "number")

    await execute_raw(
        "CREATE TABLE get_or_create_seats (venue integer, number text, "
        "holder text UNIQUE, PRIMARY KEY (venue, number))",
        using=db.name,
    )
    async with atomic(using=db.name):
        seat, created = await Seat.get_or_create(
            venue=1, number="A1", defaults={"holder": "ann"}, using=db.name
        )
        assert created and seat.holder == "ann"
        again, created = await Seat.get_or_create(venue=1, number="A1", using=db.name)
        assert not created and again.holder == "ann"
        with pytest.raises(UniqueViolationError, match="holder"):
            await Seat.get_or_create(
                venue=1, number="A2", defaults={"holder": "ann"}, using=db.name
            )
        assert await Seat.count(using=db.name) == 1


async def test_autocommit_preserves_unique_violation(db):
    with pytest.raises(UniqueViolationError, match="email"):
        await Author.get_or_create(
            name="Someone else", defaults={"email": "bob@test.com"}, using=db.name
        )


@pytest.mark.parametrize("explicit_pool", [False, True])
async def test_get_or_create_accepts_deferrable_constraints(db, explicit_pool):
    await execute_raw(
        "ALTER TABLE authors ADD UNIQUE (name, email) DEFERRABLE", using=db.name
    )
    # An explicit pool stays in autocommit even in an ambient atomic block.
    async with atomic(using=db.name):
        route = {"client": db} if explicit_pool else {"using": db.name}
        author, created = await Author.get_or_create(
            email="carol@test.com", defaults={"name": "Carol"}, **route
        )
        assert await Author.filter(email=author.email).count(using=db.name) == 1
    assert created and author.name == "Carol"


@pytest.mark.parametrize("transactional", [False, True])
async def test_get_or_create_recovers_after_exclusion_violation(
    db, monkeypatch, transactional
):
    await execute_raw(
        "ALTER TABLE authors ADD CONSTRAINT exclude_name EXCLUDE USING btree (name WITH =)",
        using=db.name,
    )

    async def insert_winner(self, *, is_create, update_fields):
        if self.email == "loser@test.com":
            await Author.create(name=self.name, email="winner@test.com", client=db)

    monkeypatch.setattr(Author, "pre_save", insert_winner)
    async with atomic(using=db.name) as tx:
        client = tx if transactional else db
        author, created = await Author.get_or_create(
            name="Carol", defaults={"email": "loser@test.com"}, client=client
        )
        assert not created and author.email == "winner@test.com"
        with pytest.raises(ExclusionViolationError, match="exclude_name"):
            await Author.get_or_create(
                email="other@test.com", defaults={"name": "Carol"}, client=client
            )
        assert await Author.count(client=client) == 4


async def test_trigger_redirected_insert_runs_creation_hook(db, monkeypatch):
    await execute_raw("CREATE TABLE child_authors () INHERITS (authors)", using=db.name)
    await execute_raw(
        """CREATE FUNCTION redirect_author() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO child_authors SELECT NEW.*;
            RETURN NULL;
        END;
        $$""",
        using=db.name,
    )
    await execute_raw(
        "CREATE TRIGGER redirect BEFORE INSERT ON authors "
        "FOR EACH ROW EXECUTE FUNCTION redirect_author()",
        using=db.name,
    )
    saved = []

    async def record_save(self, *, is_create, update_fields):
        saved.append((self.email, is_create))

    monkeypatch.setattr(Author, "post_save", record_save)
    author, created = await Author.get_or_create(
        email="carol@test.com", defaults={"name": "Carol"}, using=db.name
    )
    assert created and author.name == "Carol"
    assert saved == [("carol@test.com", True)]
    assert await Author.filter(email=author.email).count(using=db.name) == 1
