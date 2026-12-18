"""PostgreSQL execution through Psycopg's asynchronous connection pool."""

import asyncio
import select
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from itertools import count
from math import ceil
from time import monotonic
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    LiteralString,
    Self,
    cast,
)
from uuid import UUID
from weakref import WeakSet

import psycopg
from psycopg import AsyncConnection, AsyncRawCursor, sql
from psycopg.abc import AdaptContext, PQGen
from psycopg.adapt import AdaptersMap, Dumper, Loader
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.array import ArrayLoader
from psycopg.types.datetime import (
    DateLoader,
    TimeLoader,
    TimestampLoader,
    TimestamptzLoader,
    TimetzLoader,
)
from psycopg.types.json import Jsonb
from psycopg.types.numeric import Float4, Float8, Int2, Int4, Int8
from psycopg.types.string import StrDumper
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

from sway._msgpack import msgpack
from sway.core._result_arrays import ArrayRequest
lazy from sway.db.listener import _ListenerFailed
lazy from sway.db.transaction import TransactionTimeoutError
lazy from sway.queries._result_set import PostgresResultSet
lazy from sway.queries._result_types import convert_rows

from . import wrapper
from ._parameters import PackedQuery, UUIDQuery

if TYPE_CHECKING:
    from sway.queries._result_set import ResultSet

_MIN_POSTGRES = 180_000
_BINDERS: frozendict[str, Callable[[Any], Any]] = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        "TinyInt": Int2,
        "SmallInt": Int2,
        "Int": Int4,
        "BigInt": Int8,
        "TinyUnsigned": Int2,
        "SmallUnsigned": Int4,
        "Unsigned": Int8,
        "BigUnsigned": Int8,
        "Float": Float4,
        "Double": Float8,
        "Decimal": Decimal,
        "Uuid": UUID,
        "ChronoDate": date.fromisoformat,
        "ChronoDateTime": datetime.fromisoformat,
        "ChronoDateTimeUtc": datetime.fromisoformat,
        "ChronoTime": time.fromisoformat,
        "Json": lambda value: Jsonb(value, dumps=str),
    }
)
_ERROR_TYPES = (
    (psycopg.errors.UniqueViolation, wrapper.UniqueViolationError),
    (psycopg.errors.ForeignKeyViolation, wrapper.ForeignKeyViolationError),
    (psycopg.errors.NotNullViolation, wrapper.NotNullViolationError),
    (psycopg.errors.CheckViolation, wrapper.CheckViolationError),
    (psycopg.errors.ExclusionViolation, wrapper.ExclusionViolationError),
    (psycopg.IntegrityError, wrapper.IntegrityError),
)
_PG_TYPES = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        "Bool": "bool",
        "TinyInt": "int2",
        "SmallInt": "int2",
        "Int": "int4",
        "BigInt": "int8",
        "TinyUnsigned": "int2",
        "SmallUnsigned": "int4",
        "Unsigned": "int8",
        "BigUnsigned": "int8",
        "Float": "float4",
        "Double": "float8",
        "String": "text",
        "Char": "text",
        "Bytes": "bytea",
        "Decimal": "numeric",
        "Uuid": "uuid",
        "Json": "jsonb",
        "ChronoDate": "date",
        "ChronoDateTime": "timestamp",
        "ChronoDateTimeUtc": "timestamptz",
        "ChronoTime": "time",
    }
)


class _TypedNull:
    oid: ClassVar[int]


@cache
def _null_type(oid: int) -> type[_TypedNull]:
    # Psycopg caches parameter adapters by Python type, so each typed NULL
    # needs a distinct marker to retain the OID chosen by the compiler.
    return type(f"_Null{oid}", (_TypedNull,), {"oid": oid})


class _NullDumper(Dumper):
    def __init__(
        self, cls: type[_TypedNull], context: AdaptContext | None = None
    ) -> None:
        super().__init__(cls, context)
        self.oid = cls.oid

    def dump(self, obj: Any) -> None:
        return None


def _temporal_loader(name: str, implementation: type[Loader]) -> type[Loader]:
    # Register the built-in class before wrapping it so Psycopg can select
    # its compiled implementation. Use a private map to avoid wrapping any
    # application-defined loaders registered on the global adapter context.
    adapters = AdaptersMap()
    oid = psycopg.adapters.types[name].oid
    adapters.register_loader(oid, implementation)
    decoder = adapters.get_loader(oid, psycopg.pq.Format.TEXT) or implementation

    class PreservingLoader(Loader):
        def __init__(self, oid: int, context: Any = None) -> None:
            super().__init__(oid, context)
            self._implementation = decoder(oid, context)

        def load(self, data: Any) -> Any:
            try:
                return self._implementation.load(data)
            except psycopg.DataError:
                value = bytes(data).decode()
                if implementation is TimetzLoader:
                    if not value.startswith("24:"):
                        return time.fromisoformat(value)
                    if value[-3] in ("+", "-"):
                        return value + ":00"
                return value

    return PreservingLoader


_TEMPORAL_LOADERS = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        name: _temporal_loader(name, loader)
        for name, loader in (
            ("date", DateLoader),
            ("time", TimeLoader),
            ("timetz", TimetzLoader),
            ("timestamp", TimestampLoader),
            ("timestamptz", TimestamptzLoader),
        )
    }
)


class _TextArrayLoader(ArrayLoader):
    base_oid = 25
    delimiter = b","


@contextmanager
def _database_errors() -> Generator[None]:
    try:
        yield
    except PoolTimeout as error:
        raise wrapper.DatabaseError(f"Connection pool timed out: {error}") from error
    except (psycopg.Error, PoolClosed) as error:
        for psycopg_error, sway_error in _ERROR_TYPES:
            if isinstance(error, psycopg_error):
                raise sway_error(str(error)) from error
        message = str(error).replace("does not support SSL", "does not support TLS")
        raise wrapper.DatabaseError(message) from error


_IDLE_PING_SECONDS = 30.0
_checkout_deadline: ContextVar[float | None] = ContextVar(
    "sway_checkout_deadline", default=None
)


class _PooledConnection(AsyncConnection[Any]):
    idle_since: float
    query_timeout: float | None = None

    async def wait[T](
        self, gen: PQGen[T], interval: float = 0.1, timeout: float | None = None
    ) -> T:
        # Bound the driver wait itself. Cancelling a stalled statement would
        # otherwise require more network I/O to cancel it and drain the reply.
        deadline = _checkout_deadline.get()
        limit = self.query_timeout
        if deadline is not None:
            remaining = max(0.0, deadline - monotonic())
            limit = remaining if limit is None else min(remaining, limit)
        if limit is None or (timeout is not None and timeout <= limit):
            return await super().wait(gen, interval, timeout)
        try:
            return await super().wait(gen, interval, limit)
        except psycopg.errors._WaitTimeout as error:
            await self.close()
            if deadline is not None:
                raise PoolTimeout("Checkout ping timed out") from error
            raise wrapper.DatabaseError("Query timed out") from error


class _ConnectionPool(AsyncConnectionPool[_PooledConnection]):
    async def getconn(self, timeout: float | None = None) -> _PooledConnection:
        # Psycopg's pool timeout alone doesn't interrupt a stalled check.
        budget = self.timeout if timeout is None else timeout
        with _checkout_deadline.set(monotonic() + budget):
            return await super().getconn(timeout)

    async def putconn(self, conn: _PooledConnection) -> None:
        conn.idle_since = monotonic()
        await super().putconn(conn)


@dataclass
class _Pool:
    pool: _ConnectionPool
    url: str
    connect_options: dict[str, Any]
    acquire_timeout: float
    transaction_timeout: float | None
    transactions: set[int] = field(default_factory=set)
    listeners: WeakSet[_Listener] = field(default_factory=WeakSet)
    expiry_tasks: set[asyncio.Task[None]] = field(default_factory=set)


class _TimedTransactionId(int):
    """Keep expiry visible to the caller without retaining abandoned IDs."""

    expired = False


@dataclass
class _Transaction:
    pool_name: str
    pool: _Pool
    connection: _PooledConnection
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expiry: asyncio.TimerHandle | None = None
    # Set when an EXPLAIN savepoint rollback did not complete.
    rollback_only: bool = False


_pools: dict[str, _Pool] = {}
_transactions: dict[int, _Transaction] = {}
_transaction_ids = count(1)


def _pool(name: str) -> _Pool:
    try:
        return _pools[name]
    except KeyError:
        raise wrapper.DatabaseError(f"Pool '{name}' not found") from None


async def init_pool(name: str, url: str, settings: Any = None) -> None:
    await _init_pool(name, url, settings, overwrite=False)


async def init_pool_overwrite(name: str, url: str, settings: Any = None) -> None:
    await _init_pool(name, url, settings, overwrite=True)


def _socket_needs_ping(fd: int) -> bool:
    # poll also reports hangups and errors, and supports high file descriptors.
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        return bool(poller.poll(0))
    # Windows supports select on sockets.
    readable, _, exceptional = select.select([fd], [], [fd], 0)
    return bool(readable or exceptional)


async def _check_idle_connection(connection: _PooledConnection) -> None:
    if connection.closed:
        raise psycopg.OperationalError("Pooled connection is closed")
    try:
        if (
            monotonic() - connection.idle_since < _IDLE_PING_SECONDS
            and not _socket_needs_ping(connection.fileno())
        ):
            return
    except OSError, ValueError, OverflowError, psycopg.Error:
        # Fall back to the full check if we can't inspect the socket.
        pass
    # Pending data may be a notification or a server disconnect. Let libpq
    # consume it. The pool can replace a failed connection before checkout.
    await AsyncConnectionPool.check_connection(connection)


async def _init_pool(name: str, url: str, settings: Any, *, overwrite: bool) -> None:
    if not url.startswith(("postgres://", "postgresql://")):
        raise wrapper.DatabaseError("Unsupported database URL scheme")
    settings = settings or {}
    if not isinstance(settings, dict):
        settings = settings.to_payload() or {}
    options: dict[str, Any] = {"autocommit": True}
    for source, target in (
        ("ssl_mode", "sslmode"),
        ("ssl_root_cert", "sslrootcert"),
        ("ssl_client_cert", "sslcert"),
        ("ssl_client_key", "sslkey"),
        ("pg_application_name", "application_name"),
    ):
        if source in settings:
            options[target] = settings[source]
    if "sslmode" in options:
        options["sslmode"] = options["sslmode"].lower().replace("_", "-")

    cache_capacity = settings.get("pg_statement_cache_capacity", 100)
    options["prepare_threshold"] = 0 if cache_capacity else None
    timeout = settings.get("acquire_timeout", 30.0)
    min_size = settings.get("min_connections", 0)
    max_size = settings.get("max_connections", 10)
    if min_size > max_size:
        raise wrapper.DatabaseError("min_connections cannot exceed max_connections")

    async def configure(connection: _PooledConnection) -> None:
        connection.idle_since = monotonic()
        connection.query_timeout = settings.get("query_timeout")
        connection.prepared_max = cache_capacity
        connection.adapters.register_dumper(str, StrDumper)
        connection.adapters.register_dumper(_TypedNull, _NullDumper)
        for type_name, loader in _TEMPORAL_LOADERS.items():
            connection.adapters.register_loader(type_name, loader)

    with _database_errors():
        url_options = conninfo_to_dict(url)
        connection_class: type[_PooledConnection] = _PooledConnection
        if "connect_timeout" in settings:
            options["connect_timeout"] = ceil(settings["connect_timeout"])
        elif "connect_timeout" not in url_options:
            connect_timeout = ceil(min(10, timeout))
            options["connect_timeout"] = connect_timeout
            if max(2, connect_timeout) > timeout:
                # The pool's checkout deadline does not cancel its worker.
                # Enforce the budget here if Psycopg's integer timeout is longer.
                class BoundedConnection(_PooledConnection):
                    @classmethod
                    async def connect(cls, conninfo: str = "", **kwargs: Any) -> Self:
                        try:
                            async with asyncio.timeout(timeout):
                                return await super().connect(conninfo, **kwargs)
                        except TimeoutError as error:
                            raise psycopg.errors.ConnectionTimeout(
                                "connection timeout expired"
                            ) from error

                connection_class = BoundedConnection
        for key, default in (
            ("keepalives", 1),
            ("keepalives_idle", 15),
            ("keepalives_interval", 5),
            ("keepalives_count", 3),
            ("tcp_user_timeout", 30000),
        ):
            if key not in url_options:
                options[key] = default

        try:
            async with asyncio.timeout(timeout):
                async with await AsyncConnection.connect(url, **options) as probe:
                    version = probe.info.server_version
        except TimeoutError as error:
            raise wrapper.DatabaseError("Connection pool timed out") from error
        if version < _MIN_POSTGRES:
            raise wrapper.DatabaseError(
                f"PostgreSQL 18 or newer is required; server_version_num is {version}"
            )
        ping = settings.get("ping_before_acquire")
        check: Callable[[_PooledConnection], Awaitable[None]] | None
        if ping is None:
            check = _check_idle_connection
        else:
            check = AsyncConnectionPool.check_connection if ping else None
        pool = _ConnectionPool(
            url,
            connection_class=connection_class,
            kwargs=options,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            max_idle=settings.get("idle_timeout", 600.0),
            max_lifetime=settings.get("max_lifetime", 1800.0),
            check=check,
            configure=configure,
            open=False,
        )
        await pool.open()
        try:
            if min_size:
                await pool.wait()
            previous = _pools.get(name)
            if previous is not None and not overwrite:
                raise wrapper.DatabaseError(f"Pool '{name}' is already registered")
            _pools[name] = _Pool(
                pool, url, options, timeout, settings.get("transaction_timeout")
            )
        except BaseException:
            await pool.close()
            raise

    if previous is not None:
        await _close(previous)


async def _close(pool: _Pool) -> None:
    # Unwind every resource even when a listener or a rollback fails.
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(pool.pool.close)
        cleanup.push_async_callback(_drain_expiry_tasks, pool)
        for tx_id in pool.transactions:
            cleanup.push_async_callback(rollback_transaction, tx_id)
        for listener in pool.listeners:
            cleanup.push_async_callback(listener.close)


async def close_pool(name: str) -> None:
    if (pool := _pools.pop(name, None)) is not None:
        await _close(pool)


async def close_all_pools() -> None:
    async with AsyncExitStack() as cleanup:
        for name in _pools:
            cleanup.push_async_callback(close_pool, name)


async def pool_backend(pool_name: str) -> str:
    _pool(pool_name)
    return "postgres"


def _bind(tag: str, value: Any) -> Any:
    if value is None:
        name = _PG_TYPES.get(tag)
        return _null_type(psycopg.adapters.types[name].oid)() if name else None
    if tag == "Array":
        element_tag, values = value
        if values is None:
            name = _PG_TYPES.get(element_tag)
            return (
                _null_type(psycopg.adapters.types[name].array_oid)() if name else None
            )
        if (convert := _BINDERS.get(element_tag)) is not None:
            return [None if item is None else convert(item) for item in values]
        return values
    if (convert := _BINDERS.get(tag)) is not None:
        return convert(value)
    if tag == "UuidArraySlot":
        raise ValueError("UUID array bind requires a parameter snapshot")
    if tag == "Unknown":
        raise ValueError(f"Unsupported PostgreSQL parameter: {value}")
    return value


async def render_sql(pool_name: str, ir_bytes: bytes) -> tuple[str, list[Any]]:
    _pool(pool_name)
    statement, params = wrapper.render_sql_debug(ir_bytes)
    return statement, params


def _wire(value: Any) -> Any:
    if isinstance(value, list):
        if any(isinstance(item, list) for item in value):
            return None
        return [_wire(item) for item in value]
    if isinstance(value, tuple):
        return [_wire(item) for item in value]
    if isinstance(value, datetime) and value.tzinfo is not None:
        return (value if value.tzinfo is UTC else value.astimezone(UTC)).isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, timedelta):
        # An ISO 8601 duration, which result sets with kinds read back as a
        # timedelta.
        micros = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
        days, remainder = divmod(abs(micros), 86_400_000_000)
        seconds = Decimal(remainder).scaleb(-6)
        return f"{'-' if micros < 0 else ''}P{days}DT{seconds:f}S"
    return value


_COLUMN_KINDS = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        1082: "date",
        1083: "time",
        1114: "datetime",
        1184: "datetime",
        1186: "timedelta",
        1266: "time",
        1700: "decimal",
        2950: "uuid",
        1182: "date[]",
        1183: "time[]",
        1115: "datetime[]",
        1185: "datetime[]",
        1187: "timedelta[]",
        1270: "time[]",
        1231: "decimal[]",
        2951: "uuid[]",
    }
)
# json and jsonb. psycopg loads their values as plain JSON data, which needs
# no conversion; an array of arrays there is JSON, not a multi-dimensional
# SQL array, which `_wire` reads as None.
_JSON_OIDS = frozenset({114, 3802})
# char, varchar and text.
_TEXT_OIDS = frozenset({25, 1042, 1043})
_PLAIN_OIDS = frozenset({16, 17, 20, 21, 23, *_TEXT_OIDS, *_JSON_OIDS})


def _convert_value(
    value: Any, spec: dict[str, Any] | None, encoding: str | None, oid: int = 0
) -> Any:
    if value is None:
        return None
    kind = (spec or {}).get("kind")
    if isinstance(value, str) and value.startswith("{") and _text_array(oid, spec):
        value = _TextArrayLoader(1009).load(value.encode())
    if encoding == "wire":
        if isinstance(value, float):
            return str(value).removesuffix(".0")
        if (
            kind in ("string", "list_string")
            and isinstance(value, (int, float, Decimal))
            and not isinstance(value, bool)
        ):
            return str(value)
        return value
    if encoding == "duration" or kind == "timedelta":
        if isinstance(value, (int, Decimal)):
            return timedelta(microseconds=int(round(value)))
    if encoding == "integer_sum" and isinstance(value, Decimal):
        if -(2**63) <= value < 2**63:
            return int(value)
    if encoding == "float" and isinstance(value, Decimal):
        return float(value)
    if kind == "array":
        element = spec.get("item") if spec else None
        if isinstance(value, list) and element:
            return [_convert_value(item, element, None) for item in value]
    return value


def _text_array(oid: int, spec: dict[str, Any] | None) -> bool:
    """Whether a typed read parses this column's PostgreSQL array text.

    Psycopg returns array literals for text columns and for types it doesn't
    recognize, including user-defined enum arrays. Known types such as JSON
    can contain strings that look like array literals and must stay intact.
    """
    return (
        spec is not None
        and spec.get("parse_array", spec.get("kind") == "array")
        and (
            oid in _TEXT_OIDS
            or psycopg.adapters.get_loader(oid, psycopg.pq.Format.TEXT) is None
        )
    )


def _result_kind(
    oid: int, spec: dict[str, Any] | None, encoding: str | None
) -> str | None:
    if encoding in ("wire", "float"):
        return None
    kind = (spec or {}).get("kind")
    if encoding == "duration" or kind == "timedelta":
        return "timedelta"
    if kind == "array" and (spec or {}).get("item", {}).get("kind") == "timedelta":
        return "timedelta[]"
    return _COLUMN_KINDS.get(oid)


def _wire_cell(
    value: Any, spec: dict[str, Any] | None, encoding: str | None, oid: int
) -> Any:
    return _wire(_convert_value(value, spec, encoding, oid))


def _native_rows(
    rows: list[tuple[Any, ...]],
    oids: list[int],
    transforms: list[tuple[dict[str, Any] | None, str | None]],
    kinds: list[str | None],
    join_keys: set[int],
) -> list[tuple[Any, ...] | list[Any]]:
    """Plan conversions once per projection. Clear tags only for final values."""
    converted = []
    arrays = []
    utc: list[int] = []
    for i, (oid, (spec, encoding)) in enumerate(zip(oids, transforms, strict=True)):
        kind = kinds[i]
        if encoding == "wire" and oid in _TEXT_OIDS and not _text_array(oid, spec):
            continue
        if (
            oid in _PLAIN_OIDS
            and kind is None
            and encoding is None
            and not _text_array(oid, spec)
        ):
            continue
        # Related rows are grouped by their wire keys (including packed lists).
        # Decode those keys once per distinct row after grouping.
        if (
            i in join_keys
            or encoding in ("wire", "float", "integer_sum", "duration")
            or kind != _COLUMN_KINDS.get(oid)
            or kind is None
        ):
            converted.append(
                (i, spec, encoding, oid, oid in _JSON_OIDS and kind is None)
            )
        elif kind.endswith("[]"):
            arrays.append((i, oid == 1185))
            kinds[i] = None
        else:
            if oid == 1184:
                utc.append(i)
            kinds[i] = None

    # Tagged columns are decoded in place by the result set after grouping.
    data: list[tuple[Any, ...] | list[Any]] = wrapper._native_rows(
        rows, converted, arrays, utc, any(kinds), _wire_cell
    )
    return data


def _columnar(
    cursor: AsyncRawCursor[Any],
    rows: list[tuple[Any, ...]],
    metadata: dict[str, Any],
    *,
    typed: bool,
    native: bool = False,
) -> list[Any]:
    columns = list(cursor.description or ())
    names = [col.name for col in columns]
    types = metadata["types"] or {}
    encodings = metadata["encodings"]
    relations = metadata["relations"]
    width = len(columns) - sum(len(relation["fields"]) for relation in relations)
    transforms: list[tuple[dict[str, Any] | None, str | None]] = [
        (types.get(col.name), encodings.get(col.name)) for col in columns[:width]
    ]
    join_keys: set[int] = set()
    for relation in relations:
        join_keys.add(len(transforms) + relation["pk_index"])
        wire = set(relation["wire_indices"])
        transforms.extend(
            (spec, "wire" if idx in wire else None)
            for idx, spec in enumerate(relation["types"])
        )
    kinds = [
        _result_kind(col.type_code, spec, encoding)
        for col, (spec, encoding) in zip(columns, transforms, strict=True)
    ]
    # A projection of native scalars can reuse the driver's tuples directly.
    # Wire text is already text. For TIMESTAMPTZ inspect the actual values:
    # a zero offset alone doesn't guarantee the canonical UTC tzinfo.
    if (
        native
        and typed
        and not relations
        and all(
            (
                encoding in (None, "runtime", "decimal")
                or (encoding == "wire" and col.type_code in _TEXT_OIDS)
            )
            and (
                col.type_code in _PLAIN_OIDS
                or col.type_code in {1082, 1083, 1114, 1184, 1186, 1266, 1700, 2950}
            )
            and kind == _COLUMN_KINDS.get(col.type_code)
            and not _text_array(col.type_code, spec)
            for col, (spec, encoding), kind in zip(
                columns, transforms, kinds, strict=True
            )
        )
        # Check the whole projection before scanning any timestamp column.
        and all(
            not isinstance(row[i], datetime) or row[i].tzinfo is UTC
            for i, col in enumerate(columns)
            if col.type_code == 1184
            for row in rows
        )
    ):
        return [names, rows, None, None]
    if not relations and all(
        col.type_code in _PLAIN_OIDS
        and kind is None
        and (encoding is None or (encoding == "wire" and col.type_code in _TEXT_OIDS))
        and not (typed and _text_array(col.type_code, spec))
        for col, (spec, encoding), kind in zip(columns, transforms, kinds, strict=True)
    ):
        return [names, rows, None, kinds] if typed else [names, rows]
    # A JSON value passes through, except that an encoding (wire text for a
    # `Json[...]` or `str` field) still converts its non-list values.
    json_columns = [
        col.type_code in _JSON_OIDS and kind is None
        for col, kind in zip(columns, kinds, strict=True)
    ]
    if native and typed:
        data = _native_rows(
            rows, [col.type_code for col in columns], transforms, kinds, join_keys
        )
    elif typed and any(json_columns):
        data = [
            [
                value
                if is_json and (encoding is None or isinstance(value, list))
                else _wire(_convert_value(value, spec, encoding, col.type_code))
                for value, (spec, encoding), is_json, col in zip(
                    row, transforms, json_columns, columns, strict=True
                )
            ]
            for row in rows
        ]
    elif typed:
        data = [
            [
                _wire(_convert_value(value, spec, encoding, col.type_code))
                for value, (spec, encoding), col in zip(
                    row, transforms, columns, strict=True
                )
            ]
            for row in rows
        ]
    elif any(json_columns):
        # Convert the other columns in a copy of each row, which costs less
        # than pairing every value with its column's flag.
        converted = [i for i, is_json in enumerate(json_columns) if not is_json]
        data = []
        for fetched in rows:
            values = list(fetched)
            for i in converted:
                values[i] = _wire(values[i])
            data.append(values)
    else:
        data = [[_wire(value) for value in row] for row in rows]
    related = None
    if relations:
        data, related = wrapper._split_join_rows(
            data, width, relations, kinds if typed else None, msgpack.packb
        )
    if typed:
        return [names[:width], data, related or None, kinds[:width]]
    if related:
        return [names[:width], data, related]
    return [names, data]


def _query_shape(query: PackedQuery) -> bytes:
    return query.shape if isinstance(query, UUIDQuery) else query


def _bind_params(query: PackedQuery, tagged: list[tuple[str, Any]]) -> list[Any]:
    if not isinstance(query, UUIDQuery):
        return [_bind(tag, value) for tag, value in tagged]

    # Slots index the snapshot, while the compiler chooses placeholder order.
    params: list[Any] = []
    seen: set[int] = set()
    for tag, value in tagged:
        if tag != "UuidArraySlot":
            params.append(_bind(tag, value))
        elif (
            type(value) is not int
            or not 0 <= value < len(query.arrays)
            or value in seen
        ):
            raise ValueError("Invalid UUID array bind slot")
        else:
            seen.add(value)
            params.append(list(query.arrays[value]))
    if len(seen) != len(query.arrays):
        raise ValueError("Missing UUID array bind slot")
    return params


class _RetryRead(Exception):
    """Return the broken connection before acquiring another one."""


@dataclass(frozen=True, slots=True)
class _Mutation:
    wire_columns: frozenset[str]


type _ResultMode = Literal["bytes", "rows"] | _Mutation
type _QueryResult = PostgresResultSet | bytes | dict[str, Any]


def _mutation_result(
    cursor: AsyncRawCursor[Any],
    rows: list[tuple[Any, ...]],
    metadata: dict[str, Any],
    mode: _Mutation,
) -> dict[str, Any]:
    result: dict[str, Any] = {"affected": cursor.rowcount}
    if not metadata["returning"] and not (
        metadata["op"] == "insert" and metadata["has_pk"]
    ):
        return result

    # Reuse SELECT conversions, including UTC normalization, array dimensions
    # and fields that require text even when PostgreSQL returns a native type.
    projection = {
        "types": metadata["types"],
        "encodings": dict.fromkeys(mode.wire_columns, "wire"),
        "relations": [],
    }
    names, values, _, kinds = _columnar(
        cursor, rows, projection, typed=True, native=True
    )
    if kinds is not None:
        convert_rows(values, kinds, standard_tz=True)
    if metadata["returning"]:
        result.update(columns=names, rows=values)
    else:
        result["inserted_ids"] = [row[0] for row in values]
    return result


async def _query(
    connection: AsyncConnection[Any],
    ir_bytes: PackedQuery,
    *,
    mode: _ResultMode,
    allow_retry: bool = False,
) -> _QueryResult:
    # Rust already decoded the IR to compile the statement. Keep the full
    # payload (including large bulk writes) out of Python's execution metadata.
    shape = _query_shape(ir_bytes)
    statement, tagged, metadata = wrapper.prepare_postgres(shape)
    if isinstance(shape, ArrayRequest):
        shape.apply(metadata)
    operation = metadata["op"]
    is_read = operation in {"select", "raw"}
    native = mode == "rows"
    if isinstance(mode, _Mutation) and is_read:
        raise ValueError("Mutation execution requires a write operation")
    if native and not is_read:
        raise ValueError("Native row execution requires a SELECT or Raw operation")
    if required := metadata["required_server_version"]:
        version, feature = required
        if connection.info.server_version < version:
            raise wrapper.UnsupportedServerVersionError(
                f"{feature} requires PostgreSQL {version // 10_000} or newer"
            )
    params = _bind_params(ir_bytes, tagged)
    with _database_errors():
        async with AsyncRawCursor(connection) as cursor:
            try:
                await cursor.execute(
                    statement, params or None, prepare=False if not params else None
                )
            except psycopg.OperationalError as error:
                # Only decode the opt-in on a failed SELECT. Raw SQL can
                # perform writes even when it produces a result set.
                if allow_retry and operation == "select" and connection.broken:
                    ir = msgpack.unpackb(shape, raw=False, strict_map_key=False)
                    if ir.get("retry_safe") is True and not ir.get("lock"):
                        raise _RetryRead from error
                raise
            rows = await cursor.fetchall() if cursor.description is not None else []
            if is_read:
                data = _columnar(
                    cursor,
                    rows,
                    metadata,
                    typed=metadata["result_kinds"],
                    native=native,
                )
                return (
                    PostgresResultSet(data)
                    if native
                    else cast(bytes, msgpack.packb(data))
                )
            if isinstance(mode, _Mutation):
                return _mutation_result(cursor, rows, metadata, mode)
            columns = list(cursor.description or ())
            result: dict[str, Any] = {"affected": cursor.rowcount}
            specs = metadata["types"] or {}
            if metadata["returning"]:
                returned = [list(row) for row in rows]
                for i, column in enumerate(columns):
                    if column.type_code in _JSON_OIDS:
                        continue
                    spec = specs.get(column.name)
                    parse = _text_array(column.type_code, spec)
                    for values in returned:
                        value = values[i]
                        if parse:
                            value = _convert_value(value, spec, None, column.type_code)
                        values[i] = _wire(value)
                result.update(columns=[col.name for col in columns], rows=returned)
            elif operation == "insert" and metadata["has_pk"]:
                result["inserted_ids"] = [
                    _wire(
                        _convert_value(
                            row[0],
                            specs.get(columns[0].name),
                            None,
                            columns[0].type_code,
                        )
                    )
                    for row in rows
                ]
            return cast(bytes, msgpack.packb(result))


async def _pooled_query(
    pool_name: str, ir_bytes: PackedQuery, *, mode: _ResultMode
) -> _QueryResult:
    pool = _pool(pool_name).pool
    with _database_errors():
        try:
            async with pool.connection() as connection:
                return await _query(connection, ir_bytes, mode=mode, allow_retry=True)
        except _RetryRead:
            pass
        async with pool.connection() as connection:
            return await _query(connection, ir_bytes, mode=mode)


async def execute_mutation(
    pool_name: str, ir_bytes: PackedQuery, wire_columns: frozenset[str]
) -> dict[str, Any]:
    result = await _pooled_query(pool_name, ir_bytes, mode=_Mutation(wire_columns))
    return cast(dict[str, Any], result)


async def execute(pool_name: str, ir_bytes: PackedQuery) -> bytes:
    return cast(bytes, await _pooled_query(pool_name, ir_bytes, mode="bytes"))


async def execute_rows(pool_name: str, ir_bytes: PackedQuery) -> ResultSet:
    return cast("ResultSet", await _pooled_query(pool_name, ir_bytes, mode="rows"))


async def _expire_transaction(tx_id: _TimedTransactionId) -> None:
    try:
        await rollback_transaction(tx_id)
    except Exception as exc:
        asyncio.get_running_loop().call_exception_handler(
            {
                "message": f"Failed to roll back expired transaction {tx_id}",
                "exception": exc,
            }
        )


def _start_expiry(pool: _Pool, tx_id: _TimedTransactionId) -> None:
    tx_id.expired = True
    task = asyncio.create_task(_expire_transaction(tx_id))
    pool.expiry_tasks.add(task)
    task.add_done_callback(pool.expiry_tasks.discard)


async def _drain_expiry_tasks(pool: _Pool) -> None:
    if pool.expiry_tasks:
        await asyncio.gather(*pool.expiry_tasks, return_exceptions=True)


async def begin_transaction(pool_name: str) -> int:
    pool = _pool(pool_name)
    with _database_errors():
        connection = await pool.pool.getconn()
        try:
            await connection.execute("BEGIN")
        except BaseException:
            await pool.pool.putconn(connection)
            raise
    tx_id = next(_transaction_ids)
    transaction = _Transaction(pool_name, pool, connection)
    if pool.transaction_timeout is not None:
        tx_id = _TimedTransactionId(tx_id)
        loop = asyncio.get_running_loop()
        transaction.expiry = loop.call_later(
            pool.transaction_timeout, _start_expiry, pool, tx_id
        )
    _transactions[tx_id] = transaction
    pool.transactions.add(tx_id)
    return tx_id


def _check_expiry(tx_id: int) -> None:
    if isinstance(tx_id, _TimedTransactionId) and tx_id.expired:
        raise TransactionTimeoutError(f"Transaction {tx_id} exceeded pool timeout")


@asynccontextmanager
async def _transaction(
    tx_id: int, pool_name: str | None = None
) -> AsyncGenerator[AsyncConnection[Any]]:
    _check_expiry(tx_id)
    transaction = _transactions.get(tx_id)
    if transaction is None or (
        pool_name is not None and transaction.pool_name != pool_name
    ):
        raise wrapper.DatabaseError(f"Transaction {tx_id} not found")
    async with transaction.lock:
        _check_expiry(tx_id)
        if tx_id not in _transactions:
            raise wrapper.DatabaseError(f"Transaction {tx_id} not found")
        yield transaction.connection


async def _finish_transaction(tx_id: int, command: LiteralString) -> None:
    transaction = _transactions.pop(tx_id, None)
    if transaction is None:
        if command == "COMMIT":
            _check_expiry(tx_id)
            raise wrapper.DatabaseError(f"Transaction {tx_id} not found")
        return
    transaction.pool.transactions.discard(tx_id)
    if transaction.expiry is not None:
        transaction.expiry.cancel()
    async with transaction.lock:
        with _database_errors():
            try:
                # The event loop may not have run the timer yet.
                if (
                    command == "COMMIT"
                    and transaction.expiry is not None
                    and (
                        asyncio.get_running_loop().time() >= transaction.expiry.when()
                        or (isinstance(tx_id, _TimedTransactionId) and tx_id.expired)
                    )
                ):
                    await transaction.connection.execute("ROLLBACK")
                    raise TransactionTimeoutError(
                        f"Transaction {tx_id} exceeded pool timeout"
                    )
                if command == "COMMIT" and transaction.rollback_only:
                    await transaction.connection.execute("ROLLBACK")
                    raise wrapper.DatabaseError(
                        f"Transaction {tx_id} rolled back because an EXPLAIN "
                        "savepoint rollback did not complete"
                    )
                # A query deadline closes the socket. PostgreSQL rolls back
                # on disconnect, and cleanup must preserve the original error.
                if command != "ROLLBACK" or not transaction.connection.closed:
                    await transaction.connection.execute(command)
            finally:
                await transaction.pool.pool.putconn(transaction.connection)


async def commit_transaction(tx_id: int) -> None:
    await _finish_transaction(tx_id, "COMMIT")


async def rollback_transaction(tx_id: int) -> None:
    await _finish_transaction(tx_id, "ROLLBACK")


async def execute_mutation_in_transaction(
    pool_name: str,
    tx_id: int,
    ir_bytes: PackedQuery,
    *,
    wire_columns: frozenset[str],
    savepoint: bool,
) -> dict[str, Any]:
    async with _transaction(tx_id, pool_name) as connection:
        async with AsyncExitStack() as stack:
            if savepoint:
                stack.enter_context(_database_errors())
                await stack.enter_async_context(connection.transaction())
            result = await _query(connection, ir_bytes, mode=_Mutation(wire_columns))
            return cast(dict[str, Any], result)


async def execute_in_transaction(
    pool_name: str, tx_id: int, ir_bytes: PackedQuery
) -> bytes:
    async with _transaction(tx_id, pool_name) as connection:
        return cast(bytes, await _query(connection, ir_bytes, mode="bytes"))


async def execute_in_savepoint(
    pool_name: str, tx_id: int, ir_bytes: PackedQuery
) -> bytes:
    # BEGIN has already run. Keep Psycopg's nested transaction (a savepoint)
    # under the same lock as the statement, even when tasks share a handle.
    async with _transaction(tx_id, pool_name) as connection:
        with _database_errors():
            async with connection.transaction():
                return cast(bytes, await _query(connection, ir_bytes, mode="bytes"))


async def execute_rows_in_transaction(
    pool_name: str, tx_id: int, ir_bytes: PackedQuery
) -> ResultSet:
    async with _transaction(tx_id, pool_name) as connection:
        return cast("ResultSet", await _query(connection, ir_bytes, mode="rows"))


async def _savepoint(tx_id: int, template: LiteralString, name: str) -> None:
    async with _transaction(tx_id) as connection:
        with _database_errors():
            await connection.execute(sql.SQL(template).format(sql.Identifier(name)))


async def create_savepoint(tx_id: int, savepoint_name: str) -> None:
    await _savepoint(tx_id, "SAVEPOINT {}", savepoint_name)


async def rollback_to_savepoint(tx_id: int, savepoint_name: str) -> None:
    await _savepoint(tx_id, "ROLLBACK TO SAVEPOINT {}", savepoint_name)


async def release_savepoint(tx_id: int, savepoint_name: str) -> None:
    await _savepoint(tx_id, "RELEASE SAVEPOINT {}", savepoint_name)


_EXPLAIN_UNDO: LiteralString = (
    "ROLLBACK TO SAVEPOINT sway_explain; RELEASE SAVEPOINT sway_explain"
)


async def _undo_explain(transaction: _Transaction) -> None:
    """Roll back the EXPLAIN savepoint, even if the caller is cancelled.

    The caller holds the transaction lock until the rollback ends. A rollback
    that does not complete keeps the transaction from committing.
    """
    undo = asyncio.create_task(
        transaction.connection.execute(_EXPLAIN_UNDO, prepare=False)
    )
    cancelled: asyncio.CancelledError | None = None
    while not undo.done():
        try:
            await asyncio.wait({undo})
        except asyncio.CancelledError as error:
            cancelled = error
    if undo.cancelled() or undo.exception() is not None:
        transaction.rollback_only = True
    if cancelled is not None:
        raise cancelled
    undo.result()


async def explain(
    pool_name: str,
    ir_bytes: PackedQuery,
    analyze: bool = False,
    format: str = "text",
    io: bool = False,
    *,
    tx_id: int | None = None,
) -> Any:
    format = format.lower()
    if format not in ("text", "json"):
        raise ValueError(f"Unknown EXPLAIN format: {format!r}")
    if io and not analyze:
        raise ValueError("EXPLAIN IO requires analyze=True")
    options = ["FORMAT " + format.upper()]
    if analyze:
        options.append("ANALYZE TRUE")
    if io:
        options.append("IO TRUE")
    statement, tagged = wrapper.render_sql_debug(
        _query_shape(ir_bytes), with_types=True
    )
    with _database_errors():
        context = (
            _transaction(tx_id, pool_name)
            if tx_id is not None
            else _pool(pool_name).pool.connection()
        )
        async with context as connection:
            if io and connection.info.server_version < 190_000:
                raise wrapper.UnsupportedServerVersionError(
                    "EXPLAIN IO requires PostgreSQL 19 or newer"
                )

            async def plan() -> list[Any]:
                async with AsyncRawCursor(connection) as cursor:
                    await cursor.execute(
                        cast(
                            LiteralString, f"EXPLAIN ({', '.join(options)}) {statement}"
                        ),
                        _bind_params(ir_bytes, tagged) or None,
                        prepare=False,
                    )
                    return await cursor.fetchall()

            if tx_id is None:
                rows = await plan()
            else:
                # The plan sees the transaction's writes. Rolling back the
                # savepoint keeps its errors and ANALYZE side effects out.
                # _transaction() found this entry under the lock just now.
                transaction = _transactions[tx_id]
                await connection.execute("SAVEPOINT sway_explain")
                try:
                    rows = await plan()
                except BaseException as error:
                    try:
                        await _undo_explain(transaction)
                    except Exception as cleanup:
                        error.add_note(
                            f"Rolling back the EXPLAIN savepoint failed: {cleanup}"
                        )
                    raise
                await _undo_explain(transaction)
    return rows[0][0] if format == "json" else "\n".join(row[0] for row in rows)


type _Notification = tuple[str, str, int]


class _Listener:
    def __init__(self, pool: _Pool, channels: list[str]) -> None:
        self._pool = pool
        self._channels = channels
        self._connection: AsyncConnection[Any] | None = None
        self._notifications: AsyncGenerator[psycopg.Notify] | None = None
        self._pending: asyncio.Task[_Notification | None] | None = None
        self._closed = False
        self._terminal: str | None = None

    async def open(self, timeout: float) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        async with asyncio.timeout(timeout):
            connection = await AsyncConnection.connect(
                self._pool.url, **self._pool.connect_options
            )
        commands = sql.SQL("; ").join(
            sql.SQL("LISTEN {}").format(sql.Identifier(channel))
            for channel in self._channels
        )
        subscription = asyncio.create_task(connection.execute(commands, prepare=False))
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.shield(subscription)
        except BaseException:
            # Closing the connection first also unblocks a stalled LISTEN.
            await connection.close()
            subscription.cancel()
            await asyncio.gather(subscription, return_exceptions=True)
            raise
        self._connection = connection
        self._notifications = connection.notifies()

    async def recv(self) -> _Notification | None:
        if self._terminal is not None:
            raise _ListenerFailed(self._terminal)
        if self._closed:
            return None
        if self._pending is None:
            self._pending = asyncio.create_task(self._receive())
        pending = self._pending
        try:
            result = await asyncio.shield(pending)
        except asyncio.CancelledError:
            if self._closed:
                return None
            raise
        except BaseException:
            self._pending = None
            raise
        self._pending = None
        return result

    async def _receive(self) -> _Notification | None:
        loop = asyncio.get_running_loop()
        deadline = None
        while not self._closed:
            try:
                if self._notifications is None:
                    timeout = (
                        self._pool.acquire_timeout
                        if deadline is None
                        else max(0, deadline - loop.time())
                    )
                    await self.open(timeout)
                stream = self._notifications
                assert stream is not None
                notification = await anext(stream)
                return notification.channel, notification.payload, notification.pid
            except psycopg.Error as error:
                await self._disconnect()
                code = error.sqlstate or ""
                if code.startswith(("28", "3D")) or "is not permitted to log in" in str(
                    error
                ):
                    self._terminal = str(error)
                    raise wrapper.DatabaseError(str(error)) from error
                if not isinstance(error, psycopg.OperationalError):
                    self._terminal = str(error)
                    raise wrapper.DatabaseError(str(error)) from error
                if deadline is None:
                    deadline = loop.time() + self._pool.acquire_timeout
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise wrapper.DatabaseError(
                        "Notification listener pool timed out"
                    ) from error
                await asyncio.sleep(min(0.05, remaining))
            except TimeoutError as error:
                raise wrapper.DatabaseError(
                    "Notification listener pool timed out"
                ) from error
        return None

    async def _disconnect(self) -> None:
        if self._notifications is not None:
            await self._notifications.aclose()
            self._notifications = None
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def close(self) -> None:
        self._closed = True
        self._pool.listeners.discard(self)
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
            self._pending = None
        await self._disconnect()

    def __del__(self) -> None:
        if self._connection is not None:
            self._connection.pgconn.finish()


def listen(pool_name: str, channels: list[str]) -> Awaitable[_Listener]:
    if any(not isinstance(channel, str) for channel in channels):
        raise TypeError("Listener channels must be strings")
    return _listen(pool_name, channels)


async def _listen(pool_name: str, channels: list[str]) -> _Listener:
    if (
        not channels
        or len(channels) != len(set(channels))
        or any(
            not 1 <= len(channel.encode()) <= 63 or "\0" in channel
            for channel in channels
        )
    ):
        raise ValueError("Invalid listener channels")
    pool = _pool(pool_name)
    handle = _Listener(pool, channels)
    try:
        with _database_errors():
            await handle.open(pool.acquire_timeout)
    except TimeoutError as error:
        raise wrapper.DatabaseError("Notification listener pool timed out") from error
    pool.listeners.add(handle)
    return handle
