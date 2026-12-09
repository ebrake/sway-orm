# Changelog

## Unreleased

### Large `__in` lists and bulk updates

- `bulk_create()` binds one array parameter per column and inserts the rows with `unnest`, so it inserts any number of objects in one statement. A list field's values bind as one `TEXT[]` parameter of array literals, each cast to the list's array type. Objects with lists of lists, fields of unknown type, or different fields left unset keep the VALUES form, and split into as many INSERT statements as PostgreSQL's limit of 65,535 bind parameters needs, instead of failing past it; an explicit `batch_size` splits further only to stay under that limit. When a call runs several statements, they run in one transaction, or in a savepoint inside `atomic()`, so it inserts every object or none, even when the caller catches the error. That includes an explicit `batch_size`, which used to commit each batch on its own. An object may still refer to one of an earlier batch whose key the database generates; its foreign key is filled as the batches run, and no object is marked saved until all of them have.
- `bulk_create()` is as fast as before below 100 rows and faster from there. Median of 30 prepared INSERTs into a three-column table on PostgreSQL 19:

    | Rows | VALUES | `unnest` | `unnest` / VALUES |
    |---:|---:|---:|---:|
    | 1 | 0.62 ms | 0.65 ms | 1.05× |
    | 10 | 0.47 ms | 0.48 ms | 1.00× |
    | 100 | 0.98 ms | 0.71 ms | 0.72× |
    | 1,000 | 5.6 ms | 3.0 ms | 0.54× |
    | 10,000 | 54 ms | 22 ms | 0.40× |
    | 20,000 | 109 ms | 43 ms | 0.40× |

- `bulk_update()` binds one array parameter per column and joins the rows with `unnest`, so it updates any number of objects in one statement. Of objects whose primary keys PostgreSQL finds equal, such as `0.0` and `-0.0`, `Decimal("1.0")` and `Decimal("1.00")`, strings that the column's collation finds equal, or naive datetimes that a `TIMESTAMPTZ` column finds equal in the session's time zone, the first one's values apply. Primary keys of JSON fields or with a `COLLATE` in `db_type` keep the CASE WHEN form. String values cast to the column's type only for the rows they update, so a value of an object whose row no longer exists is not checked against a domain. A list field's values bind as one `TEXT[]` parameter of array literals, cast to the list's array type only for the rows they update. Fields whose values do not form one array, such as lists of lists, keep the CASE WHEN form. That form matches the objects' keys with one array parameter, `key = ANY($1::T[])`, instead of an `OR` per object, which crashed the process past tens of thousands of objects; it compares as each `WHEN` does, so a `CHAR` key with trailing spaces selects no row that no `WHEN` updates.
- An `__in` list binds as one array parameter, `col = ANY($1::T[])`, so filters, `exclude()`, QuerySet `update()` and `delete()`, and `prefetch()` accept lists past PostgreSQL's limit of 65,535 bind parameters. The SQL text no longer depends on the list's length, so one prepared statement serves every length. Lists on JSON or array columns, and lists whose values bind as different types, still bind one parameter per value. A list of strings binds as `text[]`, as one string binds as `text`, so it compares as `=` does on columns whose `db_type` is CITEXT, a domain, or CHAR; an enum column's list binds as the enum's array type.

## 1.2.1

- Pool-level transaction timeouts are opt-in. `PoolSettings.transaction_timeout` now defaults to `None`. Set it to 300 seconds to retain the previous five-minute limit. [Pool-level transaction cleanup](guide/transactions.md#pool-level-transaction-cleanup)

## 1.2.0

### Faster startup and lazy imports

- Sway defers loading Psycopg, the connection pool, `asyncio`, and the migration system until first use. You can import Sway, define models, render query SQL, and start the `sway` CLI without loading Psycopg or libpq.
- Sway supports Python 3.15’s `-X lazy_imports=all` and `PYTHON_LAZY_IMPORTS=all`. CLI commands remain available, and `makemigrations` discovers models re-exported by a package’s submodules.

### PostgreSQL migrations

- Set `EXTENSION_SCHEMA` in `sway_config.py` to install missing PostgreSQL extensions into a named schema. Existing migrations honor the setting and leave installed extensions in place. `apply_migrations()`, `rollback_migrations()`, `MigrationContext`, and `create_tables()` also accept `extension_schema=`. [Extension schema](guide/migrations.md#extension-schema)

### Typing

- Sway uses Python 3.15’s native deferred annotations and annotates parameters that accept type expressions with `TypeForm`. CI checks the library with Pyright and mypy, and generated stubs remain covered by mypy, Pyright, and ty.
- `sway generate-stubs` infers generic types for constants defined with `frozendict({...})` or `frozenset({...})`, such as `frozendict[str, int]`.

### Upgrade notes

- Import internal submodules explicitly if you use them, for example `import sway.core.types`. `import sway` alone no longer exposes them as package attributes.
- Missing Psycopg or libpq raises `ImportError` when you first use the database. A stale Rust core prints its warning when models or queries first need it.
- `sway.models.lookups.ARRAY_OPERATORS` is now read-only.
- The Rust core ABI is now version 7. If you run Sway from a source checkout, rebuild it with `make build-core-dev`.

## 1.1.1

- Restore SQLx parity for pool acquisition by bounding Psycopg connection attempts by default. A stalled handshake releases the pool worker so it can retry and grow the pool.
- Add `PoolSettings.connect_timeout` and TCP keepalive defaults for pooled and notification connections. [Connection settings](guide/connections.md#connection-timeouts-and-tcp-keepalives)

## 1.1.0

### PostgreSQL driver

- Sway executes PostgreSQL queries with Psycopg 3.3.9 or later and its native asynchronous connection pool. Psycopg also handles transactions, savepoints, and dedicated notification connections. The bundled SQLx driver was removed.
- Install `sway-orm[binary]` for Psycopg with bundled libpq. Free-threaded Python uses `sway-orm` with system libpq. [Installation](getting-started/installation.md)
- Rust compiles queries and plans migrations. The PyO3 extension supplies SQL, parameter types, and result metadata to the Python execution layer. [Internals](advanced/internals.md)

### Breaking changes

- Async connections on Windows require a selector event loop. [Installation](getting-started/installation.md)
- Model queries and writes now start directly on the model class. Replace `User.objects.filter(...)`, `User.objects.get(...)`, and `User.objects.create(...)` with `User.filter(...)`, `User.get(...)`, and `User.create(...)`. Regenerate existing type stubs with `sway generate-stubs` after updating call sites.
- Model fields and custom methods take precedence over query methods with the same name. For example, if `User` defines a `count` field, use `await User.query().count()` to count rows. [Model class methods](guide/queries.md#model-class-methods)

## 1.0.0

The first release of Sway ORM supports PostgreSQL 18+ and Python 3.15+. Install `sway-orm` from PyPI, import `sway` in Python, and run migrations with `sway` on the command line.

Native Rust wheels are available for CPython 3.15, including free-threaded builds, on Linux, Apple Silicon macOS, and Windows.

### Core Features

- Pydantic v2 models with validation, type hints, and serialization.
- Generated type stubs for models and queries, checked with mypy, pyright, and ty.
- Familiar `Model.objects.filter()` queries, joins, relationship prefetch, aggregates, and bulk operations.
- Async SQL generation and execution in Rust, with native Python rows for ORM reads.
- Named connection pools and FastAPI startup and shutdown with `db.lifespan()`.
- Async transactions with nested savepoints and public transaction-depth reporting.
- `Q` and `F` expressions, raw SQL, `UNION` queries, and query plans with `explain()`.
- Schema migrations with `sway makemigrations` and `sway migrate`. Apply pending migrations out of order when their declared dependencies are satisfied. See [migration dependencies](https://github.com/ebrake/sway-orm/blob/main/docs/guide/migrations.md#migration-dependencies).

### Built for PostgreSQL

- Native arrays, JSONB, enums, UUIDs, and decimals, plus `RETURNING` and row-level locking.
- Array and JSON lookups with `contains`, `contained_by`, and `overlap`.
- Composite primary keys, `NULLS NOT DISTINCT` constraints, and declarative TimescaleDB hypertables.
- Migration support for extension management, PostgreSQL advisory locks, and transactional DDL where supported.
- `LISTEN`/`NOTIFY` subscriptions on dedicated connections with `db.listen()`.
- Atomic get-or-create and scan I/O statistics on PostgreSQL 19.
- Cache-disabled unnamed statements for PostgreSQL and PgBouncer, including cold custom-type decoding without replaying queries.
