"""Integration tests for pool settings (TLS, backend-specific options)."""

from __future__ import annotations

import asyncio
import uuid
from time import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from sway import AsyncDatabase, PoolSettings, db, disconnect_all
from sway.core import _psycopg
from sway.core.wrapper import DatabaseError
from sway.queries.raw import execute_raw

from .conftest import _DIALECTS
from .test_listen import run_postgres_proxy


@pytest_asyncio.fixture(params=_DIALECTS)
async def pool_db(request, postgres_database_url):
    """Bare database connection (no tables/seed) for pool settings tests."""
    url = postgres_database_url
    database = AsyncDatabase(
        url, name=f"pool_{request.param}_{uuid.uuid4().hex[:6]}", overwrite=True
    )
    yield database
    await disconnect_all()


class TestPoolSettings:
    @pytest.mark.asyncio
    async def test_ssl_mode(self, pool_db):
        settings = PoolSettings(ssl_mode="require")
        query = "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"

        pool_db.settings = settings
        try:
            await pool_db.connect()
        except RuntimeError as e:
            if "does not support TLS" in str(e):
                pytest.skip("Server does not support TLS")
            raise

        rows = await execute_raw(query, using=pool_db.name)

        if pool_db.backend == "postgres":
            assert rows[0]["ssl"] is True
        else:
            assert rows[0]["Value"] != ""

    @pytest.mark.asyncio
    async def test_pg_application_name(self, pool_db):
        if not pool_db.url.startswith("postgres"):
            pytest.skip("PostgreSQL-only setting")

        pool_db.settings = PoolSettings(pg_application_name="sway-test")
        await pool_db.connect()

        rows = await execute_raw(
            "SELECT application_name FROM pg_stat_activity "
            "WHERE pid = pg_backend_pid()",
            using=pool_db.name,
        )
        assert rows[0]["application_name"] == "sway-test"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ping", [None, False, True])
    async def test_ping_before_acquire(self, pool_db, monkeypatch, ping):
        check = AsyncMock(wraps=AsyncConnectionPool.check_connection)
        monkeypatch.setattr(AsyncConnectionPool, "check_connection", check)
        if ping is not None:
            pool_db.settings = PoolSettings(ping_before_acquire=ping)
        await pool_db.connect()

        for _ in range(2):
            rows = await execute_raw("SELECT 1 AS ok", using=pool_db.name)
            assert rows[0]["ok"] == 1
        assert check.await_count == (2 if ping is True else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("ping", [None, False, True])
async def test_idle_disconnect_before_transaction(postgres_url, ping):
    name = f"idle_{uuid.uuid4().hex}"
    settings = PoolSettings(max_connections=1, ping_before_acquire=ping)
    async with (
        db.connect(postgres_url, name=name, settings=settings),
        await AsyncConnection.connect(postgres_url, autocommit=True) as admin,
    ):
        async with _psycopg._pool(name).pool.connection() as connection:
            pid = connection.info.backend_pid
        cursor = await admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
        assert await cursor.fetchone() == (True,)
        # Wait for the disconnect to reach the client socket.
        async with asyncio.timeout(5):
            while not _psycopg._socket_needs_ping(connection.fileno()):
                await asyncio.sleep(0.01)
        if ping is False:
            with pytest.raises(DatabaseError):
                async with db.atomic(using=name):
                    pytest.fail("A stale connection should fail BEGIN without a check")
        async with db.atomic(using=name):
            rows = await execute_raw("SELECT pg_backend_pid() AS pid", using=name)
            assert rows[0]["pid"] != pid


@pytest.mark.asyncio
async def test_lost_insert_response_is_not_replayed(postgres_url):
    """An INSERT can commit even when the client sees a connection error."""
    name = f"ack_{uuid.uuid4().hex}"
    settings = PoolSettings(max_connections=1)
    async with (
        run_postgres_proxy(postgres_url, plaintext=True) as proxy,
        db.connect(proxy.url, name=name, settings=settings) as database,
    ):
        await execute_raw(f"CREATE TABLE {name} (value int)", client=database)
        try:
            proxy.drop_insert_response = True
            with pytest.raises(DatabaseError):
                await execute_raw(f"INSERT INTO {name} VALUES (1)", client=database)
            assert not proxy.drop_insert_response
            rows = await execute_raw(f"SELECT value FROM {name}", client=database)
            assert rows == [{"value": 1}]
        finally:
            await execute_raw(f"DROP TABLE {name}", client=database)


@pytest.mark.asyncio
async def test_query_pool_acquire_timeout_raises_database_error(postgres_url):
    name = f"timeout_{uuid.uuid4().hex}"
    settings = PoolSettings(max_connections=1, acquire_timeout=0.5)
    async with db.connect(postgres_url, name=name, settings=settings) as database:
        async with db.atomic(using=name):
            # An explicit database client bypasses the transaction and needs a pool slot.
            with pytest.raises(DatabaseError, match="pool timed out") as error:
                await execute_raw("SELECT 1", client=database)
            assert isinstance(error.value, RuntimeError)


@pytest.mark.asyncio
async def test_stalled_connection_times_out_and_pool_recovers(postgres_url, caplog):
    settings = PoolSettings(
        min_connections=0, max_connections=1, acquire_timeout=5, connect_timeout=2
    )
    async with run_postgres_proxy(postgres_url) as proxy:
        name = f"stalled_{uuid.uuid4().hex}"
        async with db.connect(proxy.url, name=name, settings=settings) as database:
            # The version probe uses real Postgres. Stall the pool's first connection.
            proxy.stall_startup = True
            loop = asyncio.get_running_loop()
            started = loop.time()
            log_started = time()
            caplog.clear()
            with pytest.raises(DatabaseError, match="pool timed out"):
                await execute_raw("SELECT 1", client=database)
            assert 4.5 <= loop.time() - started <= 7

            failures = [
                record
                for record in caplog.records
                if record.name == "psycopg.pool"
                and record.getMessage().startswith("error connecting")
            ]
            assert failures
            assert "connection timeout expired" in failures[0].getMessage()
            assert 1.5 <= failures[0].created - log_started <= 3.5

            proxy.stall_startup = False
            rows = await execute_raw("SELECT 1 AS ok", client=database)
            assert rows[0]["ok"] == 1
