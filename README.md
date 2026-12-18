# Sway ORM

Sway ORM is a type-safe, asynchronous ORM for PostgreSQL. It uses Pydantic models, a Rust SQL compiler, and Psycopg as its native database driver.

Sway ORM began as a PostgreSQL-focused fork of [Oxyde ORM](https://github.com/mr-fatalyst/oxyde) by Nikita Ryzhenkov.

**Requires PostgreSQL 18+ and Python 3.15+.** CI tests PostgreSQL 18 and 19. Sway checks the server version when connecting. Both `postgres://` and `postgresql://` connection URLs are supported.

## Prefetch performance

Sway 2.0.1b1 uses conditional connection checks by default. The table shows median operations per second across four alternating rounds on PostgreSQL 18.7 and Python 3.15.2, with each ORM's default connection checks.

| Operation | Sway 2.0.1b1 | Oxyde 0.9.0 | Advantage |
| --- | ---: | ---: | ---: |
| Prefetch | 10.60 | 6.82 | +55% |
| Nested prefetch | 8.49 | 2.99 | +184% |

Each [benchmark](https://github.com/mr-fatalyst/oxyde-benchmarks/tree/cc4abdf95a861b1a7eafb1e6ddac8511d766f545) loaded 1,000 users and 20,000 posts. Nested prefetch also loaded post-tag links. Each round included 10 warmups and 100 measured iterations per operation. Prefetch throughput ranged from 10.19 to 10.78 ops/s for Sway and 6.76 to 16.20 for Oxyde.

## Features

### Core Features

- Pydantic v2 models with validation, type hints, and serialization.
- Generated type stubs for models and queries, checked with mypy, pyright, and ty.
- Familiar `Model.filter()` queries, joins, relationship prefetch, aggregates, and bulk operations.
- Rust query compilation and migration planning, exposed to Python through PyO3.
- Async query execution with Psycopg 3. Its native pool backs named connections and FastAPI lifecycle integration with `db.lifespan()`.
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
- Unnamed statements for PostgreSQL and PgBouncer when the statement cache is disabled.

## Installation

Install into a Python 3.15 virtual environment.

```bash
pip install 'sway-orm[binary]'
```

`sway-orm` includes the Python ORM and its Rust extension, `sway._sway_core`, and installs Psycopg and its async pool. The `binary` extra installs Psycopg's compiled implementation with bundled libpq on supported platforms. For free-threaded Python, install `sway-orm` with system libpq. The ORM import and CLI are both `sway`.

To build this checkout:

```bash
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install maturin
make build-core-dev
```

## Quick start

```python
import asyncio
from sway import Field, Model, db
from sway.db.schema import create_tables


class User(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str
    email: str = Field(db_unique=True)
    tags: list[str] = Field(default_factory=list)

    class Meta:
        is_table = True


async def main():
    await db.init(default="postgresql://user:password@localhost:5432/app")
    try:
        connection = await db.get_connection()
        await create_tables(connection)
        await User.create(
            name="Alice", email="alice@example.com", tags=["python"]
        )
        users = await User.filter(tags__contains=["python"]).all()
        print(users)
    finally:
        await db.close()


asyncio.run(main())
```

For managed schema changes, run `sway init`, `sway makemigrations`, and `sway migrate`. See the [documentation](https://github.com/ebrake/sway-orm/blob/main/docs/index.md), [connection guide](https://github.com/ebrake/sway-orm/blob/main/docs/guide/connections.md), and [contributor guide](https://github.com/ebrake/sway-orm/blob/main/.github/CONTRIBUTING.md).

See the [1.1 upgrade notes](https://github.com/ebrake/sway-orm/blob/main/CHANGELOG.md#110) for the model query API change.

## License

Sway ORM is available under the MIT license. [License](https://github.com/ebrake/sway-orm/blob/main/LICENSE.md)
