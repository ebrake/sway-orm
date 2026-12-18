"""Named Psycopg connection pools and Sway execution clients.

AsyncDatabase runs Sway queries through the native Psycopg pool.
PoolSettings configures connection limits, timeouts, TLS, and the
per-connection prepared statement cache.
"""

from dataclasses import dataclass
from datetime import timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, cast
lazy import asyncio

from sway._msgpack import msgpack
from sway.core._result_arrays import ArrayRequest
from sway.core.types import serialize_value
from sway.db.registry import register_connection
lazy from sway.core import close_all_pools, close_pool
lazy from sway.core import execute as _execute
lazy from sway.core import execute_rows as _execute_rows
lazy from sway.core import init_pool as _init_pool
lazy from sway.core import init_pool_overwrite as _init_pool_overwrite
lazy from sway.core import pool_backend as _pool_backend
lazy from sway.core._psycopg import execute_mutation as _execute_mutation

if TYPE_CHECKING:
    from sway.queries._result_set import ResultSet


def _msgpack_encoder(obj: Any) -> Any:
    """Encode non-native types for msgpack via TYPE_REGISTRY."""
    return serialize_value(obj)


def _pack_request(ir: dict[str, Any]) -> bytes:
    packed = cast(bytes, msgpack.packb(ir, default=_msgpack_encoder))
    return ArrayRequest.attach(packed, ir)


def _normalize_duration(value: float | int | timedelta | None) -> float | None:
    """Convert duration to float seconds."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        result = value.total_seconds()
    elif isinstance(value, (int, float)):
        result = float(value)
    else:
        raise TypeError(
            f"Duration value must be int, float, or timedelta, got {type(value).__name__}"
        )
    if result < 0:
        raise ValueError(f"Duration must be non-negative, got {result}")
    return result


def _validate_url_scheme(url: str) -> None:
    """Accept PostgreSQL connection URL schemes only."""
    if not url.startswith(("postgres://", "postgresql://")):
        raise ValueError(
            "PostgreSQL 18 or newer is required; use postgres:// or postgresql://."
        )


@dataclass
class PoolSettings:
    """Configuration for a named PostgreSQL pool.

    With ping_before_acquire=None (default), the pool pings after 30 idle
    seconds, on pending socket events or if inspection fails. True always
    pings and False skips checkout checks. query_timeout limits each SQL
    statement's network wait, including statements in transactions.
    """

    max_connections: int | None = None
    min_connections: int | None = None
    acquire_timeout: float | int | timedelta | None = None
    idle_timeout: float | int | timedelta | None = None
    max_lifetime: float | int | timedelta | None = None
    ping_before_acquire: bool | None = None

    # Transaction cleanup settings
    transaction_timeout: float | int | timedelta | None = None
    transaction_cleanup_interval: float | int | timedelta | None = (
        60  # 1 minute (cleanup interval)
    )

    # TLS settings (PostgreSQL)
    # ssl_mode controls both TLS requirement and certificate verification:
    #   PG:    "disable", "allow", "prefer", "require", "verify-ca", "verify-full"
    ssl_mode: str | None = None
    ssl_root_cert: str | None = None  # Path to CA certificate
    ssl_client_cert: str | None = None  # Path to client certificate (mTLS)
    ssl_client_key: str | None = None  # Path to client private key (mTLS)

    # PostgreSQL-specific
    pg_application_name: str | None = None  # Visible in pg_stat_activity
    pg_statement_cache_capacity: int | None = None  # Prepared statement cache size
    connect_timeout: float | int | timedelta | None = None
    query_timeout: float | int | timedelta | None = None

    def to_payload(self) -> dict[str, Any] | None:
        payload: dict[str, Any] = {}

        if self.max_connections is not None:
            payload["max_connections"] = int(self.max_connections)
        if self.min_connections is not None:
            payload["min_connections"] = int(self.min_connections)
        if (value := _normalize_duration(self.idle_timeout)) is not None:
            payload["idle_timeout"] = value
        if (value := _normalize_duration(self.acquire_timeout)) is not None:
            payload["acquire_timeout"] = value
        if (value := _normalize_duration(self.connect_timeout)) is not None:
            payload["connect_timeout"] = value
        if (value := _normalize_duration(self.query_timeout)) is not None:
            if not isfinite(value) or value == 0:
                raise ValueError("query_timeout must be finite and positive")
            payload["query_timeout"] = value
        if (value := _normalize_duration(self.max_lifetime)) is not None:
            payload["max_lifetime"] = value
        if self.ping_before_acquire is not None:
            payload["ping_before_acquire"] = bool(self.ping_before_acquire)

        # Add transaction cleanup settings
        if (value := _normalize_duration(self.transaction_timeout)) is not None:
            payload["transaction_timeout"] = value
        if (
            value := _normalize_duration(self.transaction_cleanup_interval)
        ) is not None:
            payload["transaction_cleanup_interval"] = value

        # TLS settings
        if self.ssl_mode is not None:
            payload["ssl_mode"] = str(self.ssl_mode)
        if self.ssl_root_cert is not None:
            payload["ssl_root_cert"] = str(self.ssl_root_cert)
        if self.ssl_client_cert is not None:
            payload["ssl_client_cert"] = str(self.ssl_client_cert)
        if self.ssl_client_key is not None:
            payload["ssl_client_key"] = str(self.ssl_client_key)

        # PostgreSQL-specific
        if self.pg_application_name is not None:
            payload["pg_application_name"] = str(self.pg_application_name)
        if self.pg_statement_cache_capacity is not None:
            payload["pg_statement_cache_capacity"] = int(
                self.pg_statement_cache_capacity
            )

        return payload or None


class AsyncDatabase:
    """Async database connection manager."""

    def __init__(
        self,
        url: str,
        *,
        name: str = "default",
        settings: PoolSettings | None = None,
        auto_register: bool = True,
        overwrite: bool = False,
    ):
        """
        Initialize database connection wrapper.

        Args:
            url: Database connection URL (e.g., "postgresql://user:pass@host/db").
            name: Identifier of the pool (used to look it up in Rust registry).
            settings: Optional pool configuration.
            auto_register: Automatically store this instance for later retrieval.
            overwrite: Replace previously registered connection with the same name.
        """
        _validate_url_scheme(url)

        self.url = url
        self.name = name
        self.settings = settings or PoolSettings()
        self.backend: str | None = None
        self._connected = False
        self._connect_lock = asyncio.Lock()
        self._overwrite = overwrite

        if auto_register:
            register_connection(self, overwrite=overwrite)

    @property
    def connected(self) -> bool:
        """Return True if the connection pool has been initialised."""
        return self._connected

    async def connect(self) -> None:
        """Establish database connection pool."""
        async with self._connect_lock:
            if self._connected:
                return

            payload = self.settings.to_payload()
            if self._overwrite:
                await _init_pool_overwrite(self.name, self.url, payload)
            else:
                await _init_pool(self.name, self.url, payload)
            self.backend = await _pool_backend(self.name)
            self._connected = True

    async def disconnect(self) -> None:
        """Close database connection pool."""
        async with self._connect_lock:
            if not self._connected:
                return

            try:
                await close_pool(self.name)
            finally:
                self._connected = False

    async def ensure_connected(self) -> None:
        """Connect on demand if not connected yet."""
        if not self._connected:
            await self.connect()

    async def _execute_mutation(
        self, ir: dict[str, Any], wire_columns: frozenset[str]
    ) -> dict[str, Any]:
        return await _execute_mutation(self.name, self._pack_query(ir), wire_columns)

    async def execute(self, ir: dict[str, Any]) -> bytes:
        """
        Execute a query using the IR format against this database.

        Args:
            ir: Query intermediate representation.

        Returns:
            MessagePack bytes containing query results.
        """
        result: bytes = await _execute(self.name, self._pack_query(ir))
        return result

    async def execute_rows(self, ir: dict[str, Any]) -> ResultSet:
        """Execute a SELECT and return its decoded rows."""
        result: ResultSet = await _execute_rows(self.name, self._pack_query(ir))
        return result

    # Only the built-in backend also accepts raw statements that may write.
    _execute_raw_rows = execute_rows

    def _pack_query(self, ir: dict[str, Any]) -> bytes:
        if not self._connected:
            raise RuntimeError(
                f"Database '{self.name}' not connected. Call connect() first."
            )
        return _pack_request(ir)

    async def __aenter__(self) -> AsyncDatabase:
        """Context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit."""
        await self.disconnect()


__all__ = [
    "AsyncDatabase",
    "PoolSettings",
    "close_all_pools",
]
