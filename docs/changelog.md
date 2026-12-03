# Changelog

## Unreleased

- `import sway` loads Psycopg, the connection pool, asyncio, and the migrations system only when code first needs them. Importing Sway, defining models, rendering query SQL, and starting the `sway` CLI no longer import Psycopg.
- A missing Psycopg or libpq now raises `ImportError` at the first database call instead of at `import sway`. A stale Rust core prints its warning when models or queries are first used.
- Sway runs under `-X lazy_imports=all` (or `PYTHON_LAZY_IMPORTS=all`). The `sway` CLI keeps its commands, and `makemigrations` finds models that a package re-exports from its submodules.
- `import sway` no longer makes internal submodules such as `sway.core.types` available as attributes. Import them explicitly, for example `import sway.core.types`.
- Set `EXTENSION_SCHEMA` in `sway_config.py` to install missing extensions into a named schema with `CREATE EXTENSION IF NOT EXISTS ... WITH SCHEMA`. Existing migrations follow the setting, and installed extensions are never moved. `apply_migrations()`, `rollback_migrations()`, `MigrationContext`, and `create_tables()` accept `extension_schema=`. [Extension schema](guide/migrations.md#extension-schema)
- The Rust core ABI version is 7. Rebuild a source checkout with `make build-core-dev`.
- `sway generate-stubs` types module constants written as `frozendict({...})` or `frozenset({...})`, for example `frozendict[str, int]`, instead of `Any`.
- `sway.models.lookups.ARRAY_OPERATORS` is a read-only `frozendict`.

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
