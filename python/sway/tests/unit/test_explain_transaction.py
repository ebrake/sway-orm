"""EXPLAIN in a transaction finishes its savepoint rollback before commit."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import psycopg
import pytest

from sway.core import _psycopg
from sway.core.wrapper import DatabaseError

UNDO = "ROLLBACK TO SAVEPOINT sway_explain; RELEASE SAVEPOINT sway_explain"


class _FakeCursor:
    error: Exception | None = None

    def __init__(self, connection: Any) -> None:
        pass

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, *args: Any, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error

    async def fetchall(self) -> list[tuple[str]]:
        return [("plan",)]


@pytest.fixture
def pool(monkeypatch):
    pool = _psycopg._Pool(AsyncMock(), "postgresql://localhost/test", {}, 30, None)
    monkeypatch.setitem(_psycopg._pools, "explain", pool)
    monkeypatch.setattr(
        _psycopg.wrapper, "render_sql_debug", lambda *_, **__: ("SELECT 1", [])
    )
    monkeypatch.setattr(_psycopg, "AsyncRawCursor", _FakeCursor)
    return pool


def _statements(connection: AsyncMock) -> list[str]:
    return [args.args[0] for args in connection.execute.await_args_list]


@pytest.mark.asyncio
async def test_cancelled_explain_rolls_back_savepoint_before_commit(pool):
    connection = pool.pool.getconn.return_value
    undo_started, release = asyncio.Event(), asyncio.Event()

    async def execute(query: str, *args: Any, **kwargs: Any) -> None:
        if query == UNDO:
            undo_started.set()
            await release.wait()

    connection.execute.side_effect = execute
    tx_id = await _psycopg.begin_transaction("explain")
    explain = asyncio.create_task(
        _psycopg.explain("explain", b"", analyze=True, tx_id=tx_id)
    )
    await undo_started.wait()
    explain.cancel()
    commit = asyncio.create_task(_psycopg.commit_transaction(tx_id))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not explain.done()
    assert not commit.done()
    assert "COMMIT" not in _statements(connection)

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await explain
    await commit
    assert _statements(connection) == [
        "BEGIN",
        "SAVEPOINT sway_explain",
        UNDO,
        "COMMIT",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_fails", [False, True])
async def test_failed_explain_rollback_refuses_commit(pool, monkeypatch, plan_fails):
    if plan_fails:
        monkeypatch.setattr(
            _FakeCursor, "error", psycopg.errors.DivisionByZero("division by zero")
        )
    connection = pool.pool.getconn.return_value

    async def execute(query: str, *args: Any, **kwargs: Any) -> None:
        if query == UNDO:
            raise psycopg.OperationalError("connection lost")

    connection.execute.side_effect = execute
    tx_id = await _psycopg.begin_transaction("explain")
    expected = "division by zero" if plan_fails else "connection lost"
    with pytest.raises(DatabaseError, match=expected):
        await _psycopg.explain("explain", b"", analyze=True, tx_id=tx_id)
    with pytest.raises(DatabaseError, match="EXPLAIN savepoint rollback"):
        await _psycopg.commit_transaction(tx_id)
    assert _statements(connection) == [
        "BEGIN",
        "SAVEPOINT sway_explain",
        UNDO,
        "ROLLBACK",
    ]
    pool.pool.putconn.assert_awaited_once_with(connection)
