# Sway ORM

Sway ORM is a type-safe, asynchronous ORM for PostgreSQL with Pydantic models and a Rust core.

**Requires PostgreSQL 18+ and Python 3.15+.** CI tests PostgreSQL 18 and 19. The Rust core checks the server version when connecting. Both `postgres://` and `postgresql://` connection URLs are supported.

## Features

- Pydantic v2 models with validation, type hints, and serialization.
- Familiar `Model.objects.filter()` queries, joins, relationship prefetch, aggregates, and bulk operations.
- Native PostgreSQL arrays, JSONB, enums, UUIDs, decimals, `RETURNING`, and row locks.
- Array and JSON lookups: `contains`, `contained_by`, and `overlap`.
- Async transactions with nested savepoints and public transaction-depth reporting.
- PostgreSQL `LISTEN`/`NOTIFY` subscriptions on dedicated connections with `db.listen()`.
- Composite primary keys and declarative TimescaleDB hypertables.
- Schema migrations with extension management, PostgreSQL advisory locking, and transactional DDL.
- Rust SQL generation, connection pooling, and native Python rows for ORM reads.
- Atomic get-or-create and scan I/O statistics on PostgreSQL 19.
- Cache-disabled unnamed statements for PostgreSQL/PgBouncer, including cold custom-type decoding without replaying queries.

- Generated type stubs for models and queries, checked with mypy, pyright, and ty.

## Installation

```bash
pip install sway-orm
```

`sway-orm` includes the Python ORM and its Rust extension, `sway._sway_core`. The ORM import and CLI are both `sway`.

To build this checkout:

```bash
uv venv --python 3.15
source .venv/bin/activate
uv pip install maturin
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
        await User.objects.create(
            name="Alice", email="alice@example.com", tags=["python"]
        )
        users = await User.objects.filter(tags__contains=["python"]).all()
        print(users)
    finally:
        await db.close()


asyncio.run(main())
```

For managed schema changes, run `sway init`, `sway makemigrations`, and `sway migrate`. See the [documentation](https://github.com/ebrake/sway-orm/blob/main/docs/index.md), [connection guide](https://github.com/ebrake/sway-orm/blob/main/docs/guide/connections.md), and [contributor guide](https://github.com/ebrake/sway-orm/blob/main/.github/CONTRIBUTING.md).

See the [changelog](https://github.com/ebrake/sway-orm/blob/main/docs/changelog.md) for release notes.

## License

Sway ORM is available under the [MIT license](https://github.com/ebrake/sway-orm/blob/main/LICENSE.md). The bundled SQLx PostgreSQL driver carries its MIT and Apache-2.0 licenses.
