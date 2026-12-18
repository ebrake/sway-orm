"""Transaction management with Django-style atomic() context manager.

This module provides transaction support with automatic commit/rollback
and nested transaction handling via savepoints.

Usage:
    from sway.db import transaction

    # Basic transaction
    async with transaction.atomic():
        await User.create(name="Alice")
        await Order.create(user_id=1)
        # Commits on exit, rolls back on exception

    # Explicit rollback
    async with transaction.atomic() as tx:
        await User.create(name="Alice")
        tx.set_rollback()  # Force rollback even without exception

    # Nested transactions (savepoints)
    async with transaction.atomic():
        await User.create(name="Alice")
        try:
            async with transaction.atomic():
                await User.create(name="Bob")
                raise ValueError("oops")
        except ValueError:
            pass  # Bob rolled back to savepoint, Alice still pending
        # Alice commits

Classes:
    AsyncTransaction:
        Low-level transaction wrapper. Holds tx_id from Rust.
        execute() sends queries through the transaction.

    AtomicTransactionContext:
        High-level context manager for atomic(). Manages nesting
        via savepoints. Tracks depth per connection alias.

    TransactionTimeoutError:
        Raised when transaction exceeds configured timeout.

Functions:
    atomic(using="default", timeout=None):
        Create atomic context manager. Django-compatible API.

    get_active_transaction(using="default"):
        Get current transaction for connection (or None).
        Used by QueryManager to route queries through active tx.

    get_transaction_depth(using="default"):
        Get atomic() depth for the connection alias and current task.
        Returns 0 outside atomic(), 1 in the outermost block, and 2+ when nested.

ContextVar Storage:
    _ACTIVE_TRANSACTIONS stores {alias: {transaction, frames, task}}
    per async context. This allows concurrent requests to have separate
    transaction state. The 'task' field tracks ownership via asyncio.current_task()
    to prevent child tasks from inheriting parent transactions through ContextVar.

Savepoint Handling:
    Nested atomic() calls create savepoints (sp_1, sp_2, ...).
    Inner exception rolls back to savepoint, not entire transaction.
    This matches Django/PostgreSQL behavior.

Rust Integration:
    _begin_transaction(pool_name) → tx_id
    _execute_in_transaction(pool_name, tx_id, ir_bytes) → bytes
    _commit_transaction(tx_id)
    _rollback_transaction(tx_id)
    _create_savepoint(tx_id, name)
    _rollback_to_savepoint(tx_id, name)
    _release_savepoint(tx_id, name)
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
lazy import asyncio

from sway.core._parameters import PackedQuery, pack_query
from sway.db.pool import _normalize_duration
from sway.db.registry import get_connection
lazy from sway.core import begin_transaction as _begin_transaction
lazy from sway.core import commit_transaction as _commit_transaction
lazy from sway.core import create_savepoint as _create_savepoint
lazy from sway.core import execute_in_transaction as _execute_in_transaction
lazy from sway.core import execute_rows_in_transaction as _execute_rows_in_transaction
lazy from sway.core import release_savepoint as _release_savepoint
lazy from sway.core import rollback_to_savepoint as _rollback_to_savepoint
lazy from sway.core import rollback_transaction as _rollback_transaction
lazy from sway.core._psycopg import execute_in_savepoint as _execute_in_savepoint
lazy from sway.core._psycopg import execute_mutation_in_transaction
lazy from sway.core.wrapper import DatabaseError
lazy from sway.queries._result_set import fetch_raw_result, fetch_result

if TYPE_CHECKING:
    from sway.db.pool import AsyncDatabase
    from sway.queries._result_set import ResultSet


# Active transactions per connection (ContextVar for async safety)
_ACTIVE_TRANSACTIONS: ContextVar[dict[str, dict[str, Any]]] = ContextVar(
    "sway_active_transactions",
    default={},
)


def _get_owned_entry(using: str) -> dict[str, Any] | None:
    """Return the transaction entry only if it belongs to the current task."""
    entry = _ACTIVE_TRANSACTIONS.get().get(using)
    if not entry:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        # No running event loop (e.g. a worker thread with a copied context)
        return None
    if entry.get("task") is task:
        return entry
    return None


class TransactionTimeoutError(TimeoutError):
    """Raised when a transaction exceeds the configured timeout."""


class AsyncTransaction:
    """Wrapper for executing queries within a database transaction."""

    def __init__(self, database: AsyncDatabase, timeout: float | None = None):
        self._database = database
        self._tx_id: int | None = None
        self._timeout = timeout
        self._deadline: float | None = None
        self._timed_out = False
        self._rollback_only = False

    @property
    def id(self) -> int:
        if self._tx_id is None:
            raise RuntimeError("Transaction not started")
        return self._tx_id

    def _remaining_timeout(self) -> float | None:
        if self._deadline is None:
            return None
        loop = asyncio.get_running_loop()
        return self._deadline - loop.time()

    def _expired(self) -> bool:
        remaining = self._remaining_timeout()
        return self._timed_out or (remaining is not None and remaining <= 0)

    async def execute(self, ir: dict[str, Any]) -> bytes:
        return await self._run(_execute_in_transaction, ir)

    async def execute_rows(self, ir: dict[str, Any]) -> ResultSet:
        """Execute a SELECT on this transaction and return its decoded rows."""
        return await self._run(_execute_rows_in_transaction, ir)

    # Only the built-in backend also accepts raw statements that may write.
    _execute_raw_rows = execute_rows

    async def execute_in_savepoint(self, ir: dict[str, Any]) -> bytes:
        """Execute one statement in its own savepoint on this transaction."""
        return await self._run(_execute_in_savepoint, ir)

    async def _execute_mutation(
        self,
        ir: dict[str, Any],
        wire_columns: frozenset[str],
        *,
        savepoint: bool = False,
    ) -> dict[str, Any]:
        execute = partial(
            execute_mutation_in_transaction,
            wire_columns=wire_columns,
            savepoint=savepoint,
        )
        return await self._run(execute, ir)

    async def _run[T](
        self,
        execute: Callable[[str, int, PackedQuery], Awaitable[T]],
        ir: dict[str, Any],
    ) -> T:
        tx_id = self.id
        if self._timed_out:
            raise TransactionTimeoutError(
                "Transaction can no longer be used because its timeout elapsed"
            )

        ir_bytes = pack_query(ir)
        remaining = self._remaining_timeout()
        if remaining is None:
            return await execute(self._database.name, tx_id, ir_bytes)

        msg = f"Transaction {tx_id} exceeded timeout"
        if remaining <= 0:
            self._timed_out = True
            raise TransactionTimeoutError(msg)
        try:
            return await asyncio.wait_for(
                execute(self._database.name, tx_id, ir_bytes), remaining
            )
        except TimeoutError as exc:
            self._timed_out = True
            raise TransactionTimeoutError(msg) from exc

    async def __aenter__(self) -> AsyncTransaction:
        await self._database.ensure_connected()
        self._tx_id = await _begin_transaction(self._database.name)
        if self._timeout is not None:
            loop = asyncio.get_running_loop()
            self._deadline = loop.time() + self._timeout
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        tx_id = self._tx_id
        expired = self._expired()
        rollback_only = self._rollback_only
        self._tx_id = None
        self._deadline = None
        self._timed_out = False
        self._rollback_only = False

        if tx_id is None:
            return

        if expired or rollback_only or exc_type is not None:
            await _rollback_transaction(tx_id)
            if exc_type is None:
                if rollback_only:
                    raise DatabaseError(
                        f"Transaction {tx_id} rolled back because a nested "
                        "savepoint rollback did not complete"
                    )
                raise TransactionTimeoutError(f"Transaction {tx_id} exceeded timeout")
        else:
            await _commit_transaction(tx_id)


class AtomicTransactionContext:
    """Context manager that reuses or creates transactions per connection alias."""

    def __init__(
        self,
        using: str = "default",
        timeout: float | None = None,
        database: AsyncDatabase | None = None,
    ):
        self.using = using
        self.timeout = timeout
        self._database = database

    async def __aenter__(self) -> AtomicTransactionContext:
        entry = _get_owned_entry(self.using)
        frame: dict[str, Any] = {
            "context": self,
            "savepoint": None,
            "outer_deadline": None,
            "force_rollback": False,
        }
        if entry:
            transaction: AsyncTransaction = entry["transaction"]
            if transaction._expired():
                raise TransactionTimeoutError(
                    f"Transaction {transaction.id} exceeded timeout"
                )

            # A failed savepoint must leave the nesting depth unchanged.
            savepoint = f"sp_{len(entry['frames']) + 1}"
            await _create_savepoint(transaction.id, savepoint)

            outer_deadline = transaction._deadline
            if self.timeout is not None:
                deadline = asyncio.get_running_loop().time() + self.timeout
                if outer_deadline is None or deadline < outer_deadline:
                    transaction._deadline = deadline
            frame["savepoint"] = savepoint
            frame["outer_deadline"] = outer_deadline
            entry["frames"].append(frame)
            return self

        # Use provided database instance or get from registry
        database = (
            self._database
            if self._database is not None
            else await get_connection(self.using)
        )
        tx = AsyncTransaction(database, timeout=self.timeout)
        await tx.__aenter__()
        state = dict(_ACTIVE_TRANSACTIONS.get())
        state[self.using] = {
            "transaction": tx,
            "frames": [frame],
            "task": asyncio.current_task(),
        }
        _ACTIVE_TRANSACTIONS.set(state)
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        entry = _get_owned_entry(self.using)
        if (
            not entry
            or not entry["frames"]
            or entry["frames"][-1]["context"] is not self
        ):
            raise RuntimeError("transaction.atomic context mismatch")

        frame = entry["frames"].pop()
        tx: AsyncTransaction = entry["transaction"]
        savepoint = frame["savepoint"]
        if savepoint is None:
            state = dict(_ACTIVE_TRANSACTIONS.get())
            # Top-level transaction - commit or rollback entire transaction
            state.pop(self.using, None)
            _ACTIVE_TRANSACTIONS.set(state)
            if exc_type is None and frame["force_rollback"] and not tx._expired():
                exc_val = RuntimeError("transaction marked for rollback")
                exc_type = RuntimeError
            await tx.__aexit__(exc_type, exc_val, exc_tb)
        else:
            expired = tx._expired()
            if tx._deadline != frame["outer_deadline"]:
                # Only the inner block tightened this deadline. The outer
                # deadline still applies when work resumes after rollback.
                tx._deadline = frame["outer_deadline"]
                tx._timed_out = False
            if exc_type is not None or frame["force_rollback"] or expired:
                try:
                    await _rollback_to_savepoint(tx.id, savepoint)
                except BaseException:
                    tx._rollback_only = True
                    raise
            # ROLLBACK TO retains the named savepoint in PostgreSQL.
            await _release_savepoint(tx.id, savepoint)
            if expired and exc_type is None:
                raise TransactionTimeoutError(f"Transaction {tx.id} exceeded timeout")

    def set_rollback(self, rollback: bool = True) -> None:
        entry = _get_owned_entry(self.using)
        if entry:
            for frame in reversed(entry["frames"]):
                if frame["context"] is self:
                    frame["force_rollback"] = bool(rollback)
                    return
        raise RuntimeError("No active transaction to mark for rollback")

    @property
    def transaction(self) -> AsyncTransaction:
        # Explicit handles can use the entry inherited by a child task.
        entry = _ACTIVE_TRANSACTIONS.get().get(self.using)
        if entry and any(frame["context"] is self for frame in entry["frames"]):
            tx: AsyncTransaction = entry["transaction"]
            return tx
        raise RuntimeError("transaction.atomic context not entered")

    async def _execute_mutation(
        self,
        ir: dict[str, Any],
        wire_columns: frozenset[str],
        *,
        savepoint: bool = False,
    ) -> dict[str, Any]:
        from sway.queries._result_set import fetch_mutation

        return await fetch_mutation(
            self.transaction, ir, wire_columns, savepoint=savepoint
        )

    async def execute(self, ir: dict[str, Any]) -> bytes:
        return await self.transaction.execute(ir)

    async def execute_in_savepoint(self, ir: dict[str, Any]) -> bytes:
        return await self.transaction.execute_in_savepoint(ir)

    async def execute_rows(self, ir: dict[str, Any]) -> ResultSet:

        return await fetch_result(self.transaction, ir)

    async def _execute_raw_rows(self, ir: dict[str, Any]) -> ResultSet:
        return await fetch_raw_result(self.transaction, ir)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.transaction, item)


def atomic(
    *,
    using: str = "default",
    timeout: float | int | timedelta | None = None,
) -> AtomicTransactionContext:
    """Create an atomic transaction context."""
    normalized = _normalize_duration(timeout)
    return AtomicTransactionContext(using=using, timeout=normalized)


def get_active_transaction(using: str = "default") -> AsyncTransaction | None:
    """Get the currently active transaction for a connection alias."""
    entry = _get_owned_entry(using)
    if entry:
        tx: AsyncTransaction = entry["transaction"]
        return tx
    return None


def get_transaction_depth(using: str = "default") -> int:
    """Return the atomic() depth for a connection alias in the calling task.

    Returns 0 when no atomic() block is active, 1 in the outermost block,
    and 2+ in nested blocks. Transactions owned by other tasks are excluded.
    """
    entry = _get_owned_entry(using)
    if entry:
        return len(entry["frames"])
    return 0


__all__ = [
    "AsyncTransaction",
    "TransactionTimeoutError",
    "AtomicTransactionContext",
    "atomic",
    "get_active_transaction",
    "get_transaction_depth",
]
