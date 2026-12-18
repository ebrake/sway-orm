# Database Connections

Sway ORM requires **PostgreSQL 18 or newer**. Sway checks the server version before registering a new Psycopg `AsyncConnectionPool`. Both URL schemes below are accepted.

## Quick Start

```python
from sway import db

# Initialize
await db.init(default="postgresql://localhost/mydb")

# Use models
users = await User.all()

# Close
await db.close()
```

## Connection URLs

| Database | URL Format |
|----------|------------|
| PostgreSQL | `postgresql://user:pass@host:5432/database` |
| PostgreSQL | `postgres://user:pass@host:5432/database` |

## High-Level API

### db.init()

Initialize one or more database connections:

```python
from sway import db, PoolSettings

# Single database
await db.init(default="postgresql://localhost/mydb")

# Multiple databases
await db.init(
    default="postgresql://localhost/main",
    analytics="postgresql://localhost/analytics",
    cache="postgresql://localhost/app",
)

# With custom settings
await db.init(
    default="postgresql://localhost/mydb",
    settings=PoolSettings(max_connections=20),
)
```

### db.close()

Close all connections gracefully:

```python
await db.close()
```

This rolls back any active transactions before closing.

### db.connect()

Context manager for scripts and tests:

```python
async with db.connect("postgresql://localhost/app") as conn:
    users = await User.all()
# Connection closed automatically
```

With custom name:

```python
async with db.connect("postgresql://localhost/app", name="test") as conn:
    users = await User.all(using="test")
```

### db.lifespan()

FastAPI integration:

```python
from fastapi import FastAPI
from sway import db

app = FastAPI(
    lifespan=db.lifespan(
        default="postgresql://localhost/mydb",
        settings=PoolSettings(max_connections=50),
    )
)

@app.get("/users")
async def get_users():
    return await User.all()
```

## AsyncDatabase

Low-level connection wrapper:

```python
from sway import AsyncDatabase, PoolSettings

database = AsyncDatabase(
    "postgresql://localhost/mydb",
    name="default",
    settings=PoolSettings(max_connections=20),
)

# Manual lifecycle
await database.connect()
# ... use database ...
await database.disconnect()

# Or as context manager
async with database:
    users = await User.all()
```

## Pool Settings

Configure connection pool behavior:

```python
from sway import PoolSettings

settings = PoolSettings(
    # Pool size
    max_connections=20,           # Maximum pool size
    min_connections=5,            # Minimum idle connections

    # Timeouts
    acquire_timeout=30.0,         # Max wait for connection (seconds)
    connect_timeout=10,           # Max wait per new connection address (seconds)
    query_timeout=None,           # Optional client-side statement timeout
    idle_timeout=600.0,           # Close idle connections after (seconds)
    max_lifetime=1800.0,          # Max connection age (seconds)

    # Health check
    ping_before_acquire=None,     # Conditional ping (default)

    # Transaction cleanup
    transaction_timeout=None,     # No pool-level transaction age limit
)
```

| `ping_before_acquire` | What happens at checkout |
| --- | --- |
| `None` (default) | Ping after 30 idle seconds. Otherwise inspect the socket locally and ping only on pending events or if inspection fails. |
| `True` | Ping every time, as in 2.0.0. Use this if a proxy silently drops idle connections. |
| `False` | Skip both checks. The first statement can fail even after an ordinary server disconnect. |

Idle time starts when a connection opens or returns to the pool. If a ping
fails, the pool can replace the connection before sending your SQL. Each ping
uses the remaining `acquire_timeout` budget, capped by `query_timeout` if set.
A proxy can silently drop a connection while its local socket looks healthy.
Even a successful ping cannot guarantee the next statement will succeed.

### Read recovery and query timeouts

For a query you know is safe to repeat, opt in to one retry after a confirmed
connection loss. Sway returns the broken connection to the pool for disposal
before acquiring another one.

```python
user = await User.filter(id=42).retry_safe().first()
```

Only mark reads without side effects. A `SELECT` can call a function that
writes data, and the retry can see newer data. The flag applies to the
selected query. Separate prefetch queries do not inherit it. Sway skips
retries for raw SQL, row locks, writes, transactions, timeouts and ordinary
SQL errors.

Set `PoolSettings(query_timeout=5)` to bound each statement's network wait,
including inside transactions. Use a positive number of seconds or a
`timedelta`. The default is `None`. The limit applies separately to each
attempt and excludes pool acquisition and Python result processing.
On expiry Sway closes the connection and reports a database error. Exit
any active transaction. The server may still finish the statement. If you
lose a write or commit response, verify the outcome before retrying.

Set `transaction_timeout` to a duration in seconds or a `timedelta` to enable
[automatic rollback of long-running transactions](transactions.md#pool-level-transaction-cleanup).

### Connection timeouts and TCP keepalives

`acquire_timeout` limits how long a caller waits for a pooled connection and
defaults to 30 seconds. `connect_timeout` limits how long Psycopg waits to open
a new connection at each address. By default, Sway uses the smaller of 10 seconds
and `acquire_timeout`, rounded up to whole seconds. Psycopg enforces a two-second
minimum. If rounding or that minimum would put the default above the acquire
window, Sway applies the acquire deadline to the pool worker.

Set `PoolSettings(connect_timeout=5)` or add `?connect_timeout=5` to the URL to
override the default. `PoolSettings` takes precedence when both are set and
accepts seconds or a `timedelta`, rounded up to whole seconds.

Pool and notification connections also use these TCP settings to detect dead
peers and stalled sockets on supported platforms.

| URL parameter | Default | Effect |
|---|---:|---|
| `keepalives` | `1` | Enable client-side TCP keepalives |
| `keepalives_idle` | `15` | Send a probe after 15 seconds of inactivity |
| `keepalives_interval` | `5` | Retry an unacknowledged probe after 5 seconds |
| `keepalives_count` | `3` | Treat the connection as dead after 3 missed probes |
| `tcp_user_timeout` | `30000` | Close the connection after 30,000 milliseconds of unacknowledged data |

Override any TCP default in the database URL, for example
`postgresql://localhost/mydb?keepalives_idle=30&tcp_user_timeout=45000`.
See [PostgreSQL connection parameters](https://www.postgresql.org/docs/18/libpq-connect.html#LIBPQ-PARAMKEYWORDS).

### TLS Settings

Configure TLS for PostgreSQL connections:

```python
settings = PoolSettings(
    # TLS mode (controls both requirement and certificate verification)
    #   PG:    "disable", "allow", "prefer", "require", "verify-ca", "verify-full"
    ssl_mode="require",

    # CA certificate (for verify-ca / verify-full modes)
    ssl_root_cert="/path/to/ca.pem",

    # Client certificate + key (for mTLS)
    ssl_client_cert="/path/to/client-cert.pem",
    ssl_client_key="/path/to/client-key.pem",
)
```

!!! note "Server certificate verification"
    Psycopg follows libpq's TLS settings. Use `verify-full` to verify the
    server certificate and hostname. Set `ssl_root_cert` to the CA file for
    your PostgreSQL deployment. [PostgreSQL SSL support](https://www.postgresql.org/docs/18/libpq-ssl.html)

### PostgreSQL Settings

```python
settings = PoolSettings(
    pg_application_name="my-app",       # Visible in pg_stat_activity
    pg_statement_cache_capacity=200,    # Prepared statement cache size (default: 100)
)
```

Sway maps the cache capacity to Psycopg's per-connection prepared statement
limit. Set `pg_statement_cache_capacity=0` to use unnamed statements, for
example when connecting through PgBouncer in transaction mode. [Psycopg prepared statements](https://www.psycopg.org/psycopg3/docs/advanced/prepare.html)

## Schema Management

Create or drop all registered model tables programmatically — no migration files needed. Useful for tests, scripts, and rapid prototyping.

```python
from sway import create_tables, drop_tables

# Create all tables
await create_tables(database)

# Drop all tables (handles FK constraints per dialect)
await drop_tables(database)
```

`create_tables()` generates dialect-aware DDL via the migration diff engine and executes it. `drop_tables()` uses PostgreSQL `CASCADE` to handle foreign key dependencies.

!!! tip "For production"
    Use [migrations](migrations.md) for production schema management. `create_tables()` / `drop_tables()` are best suited for tests and throwaway environments.

## Multiple Databases

### Configuration

```python
await db.init(
    default="postgresql://localhost/main",
    analytics="postgresql://localhost/analytics",
    archive="postgresql://localhost/archive",
)
```

### Using Specific Database

```python
# Default database
users = await User.all()

# Specific database
events = await Event.all(using="analytics")
old_users = await LegacyUser.all(using="legacy")
```

### Transactions Across Databases

Each database has separate transactions:

```python
from sway.db import transaction

# Transaction on default database
async with transaction.atomic():
    await User.create(name="Alice")

# Transaction on analytics database
async with transaction.atomic(using="analytics"):
    await Event.create(type="signup")
```

## Connection Registry

### Get Connection by Name

```python
from sway import get_connection

conn = await get_connection("default")
print(conn.connected)  # True
```

### Register Custom Connection

```python
from sway import AsyncDatabase, register_connection

database = AsyncDatabase("postgresql://localhost/custom", name="custom")
register_connection(database)
await database.connect()

# Now available as "custom"
users = await User.all(using="custom")
```

### Disconnect All

```python
from sway import disconnect_all

await disconnect_all()  # Close all registered connections
```

## PostgreSQL Notifications

`db.listen()` subscribes before entering the context. Publish from another task or database session.

```python
from sway import db, execute_raw

async def watch():
    async with db.listen("run_changed", using="default") as listener:
        async for notification in listener:
            print(notification.channel, notification.payload, notification.pid)

async def publish():
    await execute_raw("SELECT pg_notify($1, $2)", ["run_changed", "run-123"])
```

Each immutable `db.Notification` has a `channel` and `payload` (strings) and the publisher's backend `pid` (an integer).
Use `recv()` or async iteration, with one pending receive per listener. Calling `close()` or
closing or replacing the named pool ends iteration and causes `recv()` to raise `db.ListenerClosedError`.

The listener reconnects automatically after a lost connection. Attempts share the same backoff
and acquire-timeout budget when replacement connections drop immediately after `LISTEN`.
If it cannot reconnect within the pool's acquire timeout, `recv()` raises `DatabaseError`,
the listener stays open, and the next receive retries. Other transient errors, such as a server
shutdown or a read-only standby rejecting `LISTEN`, have the same behavior.
A terminal receive error also raises `DatabaseError` and closes the listener.
Later calls to `recv()` or async iteration raise `db.ListenerClosedError` with the original error message.

Each listener uses one extra connection outside the named pool's limit. It inherits the URL, TLS, and
connection settings and runs independently of `atomic()`.
`LISTEN` requires a direct PostgreSQL URL or a PgBouncer session-mode URL. Channel names are case-sensitive like `pg_notify()`.
Pass at least one unique name of 1–63 UTF-8 bytes with no NUL. Invalid names raise `ValueError`.

!!! note
    Notifications are wake-up hints. Notifications sent while the listener is reconnecting are lost.
    Subscribe before reading state and reconcile periodically. For periodic timeouts, keep one
    pending receive task and wait with `asyncio.wait()`. Cancelling a receive can drop a notification.
    See [the runnable example](https://github.com/ebrake/sway-orm/blob/main/examples/listen_notify.py).

## Error Handling

```python
from sway import db
from sway.exceptions import ManagerError

try:
    await db.init(default="postgresql://invalid-host/db")
except Exception as e:
    print(f"Connection failed: {e}")
```

## Best Practices

### 1. Use Context Managers for Scripts

```python
async def main():
    async with db.connect("postgresql://localhost/app"):
        # Automatic cleanup on exit
        await run_app()
```

### 2. Use Lifespan for Web Apps

```python
app = FastAPI(lifespan=db.lifespan(default="postgresql://..."))
```

### 3. Configure Pool Size Based on Workload

```python
# Web API: many short connections
PoolSettings(max_connections=50, min_connections=10)

# Background worker: fewer long connections
PoolSettings(max_connections=10, min_connections=2)

```

### 4. Set Appropriate Timeouts

```python
# Production
PoolSettings(
    acquire_timeout=30,      # Don't wait forever
    idle_timeout=300,        # Close idle after 5 min
    max_lifetime=3600,       # Refresh connections hourly
)
```

## Advanced: Multiple Databases

### Per-Database Settings

```python
from sway import AsyncDatabase, PoolSettings

# Main database: high concurrency
main_db = AsyncDatabase(
    "postgresql://localhost/main",
    name="default",
    settings=PoolSettings(
        max_connections=50,
        min_connections=10,
    ),
)

# Analytics: read-heavy, fewer connections
analytics_db = AsyncDatabase(
    "postgresql://localhost/analytics",
    name="analytics",
    settings=PoolSettings(
        max_connections=10,
        min_connections=2,
    ),
)

await main_db.connect()
await analytics_db.connect()
```

### Read Replicas

```python
await db.init(
    default="postgresql://primary/db",
    replica="postgresql://replica/db",
)

async def get_user(user_id: int):
    # Read from replica
    return await User.get(id=user_id, using="replica")

async def update_user(user_id: int, **data):
    # Write to primary
    await User.filter(id=user_id).update(**data)
```

### Cross-Database Operations

```python
async def sync_user_to_analytics(user_id: int):
    # Read from main
    user = await User.get(id=user_id)

    # Write to analytics
    await UserProfile.create(
        user_id=user.id,
        name=user.name,
        using="analytics"
    )
```

### Dynamic Tenant Connections

```python
from sway import AsyncDatabase

class TenantConnectionPool:
    def __init__(self):
        self._connections: dict[int, AsyncDatabase] = {}

    async def get_connection(self, tenant_id: int) -> AsyncDatabase:
        if tenant_id not in self._connections:
            tenant = await Tenant.get(id=tenant_id)
            conn = AsyncDatabase(
                tenant.database_url,
                name=f"tenant_{tenant_id}",
            )
            await conn.connect()
            self._connections[tenant_id] = conn
        return self._connections[tenant_id]

    async def close_all(self):
        for conn in self._connections.values():
            await conn.disconnect()
        self._connections.clear()

tenant_pool = TenantConnectionPool()
```

### FastAPI with Multiple Databases

```python
from fastapi import FastAPI, Depends, Request
from sway import db, PoolSettings

app = FastAPI(
    lifespan=db.lifespan(
        default="postgresql://localhost/main",
        analytics="postgresql://localhost/analytics",
        settings=PoolSettings(max_connections=20),
    )
)

@app.get("/users")
async def get_users():
    return await User.all()

@app.get("/events")
async def get_events():
    return await Event.all(using="analytics")
```

### Testing with Multiple Databases

```python
import pytest

@pytest.fixture
async def test_dbs():
    await db.init(
        default="postgresql://localhost/app",
        analytics="postgresql://localhost/app",
    )
    yield
    await db.close()

@pytest.mark.asyncio
async def test_cross_db(test_dbs):
    user = await User.create(name="Test")
    await Event.create(
        type="test",
        user_id=user.id,
        using="analytics"
    )

    events = await Event.filter(user_id=user.id).all(using="analytics")
    assert len(events) == 1
```

## Next Steps

- [Queries](queries.md) — Query your models
- [Transactions](transactions.md) — Transaction handling
