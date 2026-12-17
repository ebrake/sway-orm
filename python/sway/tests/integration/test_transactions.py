"""Integration tests for transactions, savepoints, and rollback."""
from __future__ import annotations

import pytest

from sway import atomic, execute_raw

from .conftest import Author


class TestAtomic:
    @pytest.mark.asyncio
    async def test_atomic_commit(self, db):
        """Data persists after successful atomic block."""
        async with atomic(using=db.name):
            await Author.create(
                name="TxAuthor", email="tx@test.com", using=db.name
            )

        authors = await Author.filter(name="TxAuthor").all(using=db.name)
        assert len(authors) == 1
        assert authors[0].email == "tx@test.com"

    @pytest.mark.asyncio
    async def test_atomic_rollback(self, db):
        """Data is rolled back when exception is raised."""
        with pytest.raises(ValueError, match="force rollback"):
            async with atomic(using=db.name):
                await Author.create(
                    name="RollbackAuthor", email="rb@test.com", using=db.name
                )
                raise ValueError("force rollback")

        authors = await Author.filter(name="RollbackAuthor").all(using=db.name)
        assert len(authors) == 0

    @pytest.mark.asyncio
    async def test_set_rollback(self, db):
        """set_rollback() forces rollback without raising an exception."""
        async with atomic(using=db.name) as ctx:
            await Author.create(
                name="ForcedRollback", email="fr@test.com", using=db.name
            )
            ctx.set_rollback()

        authors = await Author.filter(name="ForcedRollback").all(using=db.name)
        assert len(authors) == 0


class TestNestedTransaction:
    @pytest.mark.asyncio
    async def test_nested_set_rollback(self, db):
        async with atomic(using=db.name):
            await Author.create(name="Outer", email="outer@test.com", using=db.name)
            async with atomic(using=db.name) as inner:
                await Author.create(name="Inner", email="inner@test.com", using=db.name)
                inner.set_rollback()
            await Author.create(name="After", email="after@test.com", using=db.name)

        rows = await Author.filter(name__in=["Outer", "Inner", "After"]).all(using=db.name)
        assert {row.name for row in rows} == {"Outer", "After"}

    @pytest.mark.asyncio
    async def test_nested_savepoint(self, db):
        """Inner atomic rolls back to savepoint, outer commits."""
        async with atomic(using=db.name):
            await Author.create(
                name="Outer", email="outer@test.com", using=db.name
            )
            try:
                async with atomic(using=db.name):
                    await Author.create(
                        name="Inner", email="inner@test.com", using=db.name
                    )
                    raise ValueError("inner fails")
            except ValueError:
                pass

        outer = await Author.filter(name="Outer").all(using=db.name)
        assert len(outer) == 1

        inner = await Author.filter(name="Inner").all(using=db.name)
        assert len(inner) == 0


class TestRawInTransaction:
    @pytest.mark.asyncio
    async def test_create_tables_rolls_back_on_ddl_failure(self, db, monkeypatch):
        from sway.core.wrapper import DatabaseError
        from sway.db import schema

        create = "CREATE TABLE partial_schema (id int)"
        monkeypatch.setattr(schema, "migration_to_sql", lambda *_: [create, create])
        with pytest.raises(DatabaseError, match="already exists"):
            await schema.create_tables(db)
        rows = await execute_raw(
            "SELECT to_regclass('partial_schema') IS NULL AS absent", using=db.name
        )
        assert rows == [{"absent": True}]

    @pytest.mark.asyncio
    async def test_execute_raw_in_transaction(self, db):
        """execute_raw participates in the active transaction."""
        if db.url.startswith("postgres"):
            sql = "INSERT INTO authors (name, email, active) VALUES ($1, $2, $3)"
        else:
            sql = "INSERT INTO authors (name, email, active) VALUES (?, ?, ?)"
        async with atomic(using=db.name):
            await execute_raw(sql, ["RawTx", "rawtx@test.com", True], using=db.name)

        authors = await Author.filter(name="RawTx").all(using=db.name)
        assert len(authors) == 1
        assert authors[0].email == "rawtx@test.com"
