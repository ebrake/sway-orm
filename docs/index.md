# Sway ORM

Sway ORM is a type-safe asynchronous ORM for PostgreSQL with Pydantic models, a Rust SQL compiler, and Psycopg as its native database driver. It requires **PostgreSQL 18+** and **Python 3.15+**.

<p align="center">
  <img src="https://img.shields.io/github/license/ebrake/sway-orm" alt="License">
  <img src="https://github.com/ebrake/sway-orm/actions/workflows/test.yml/badge.svg" alt="Tests">
  <img src="https://img.shields.io/pypi/v/sway-orm" alt="PyPI version">
  <img src="https://img.shields.io/pypi/pyversions/sway-orm" alt="Python versions">
  <img src="https://static.pepy.tech/badge/sway-orm" alt="PyPI Downloads">
</p>

## Quick Links

<div class="grid cards" markdown>

-   :material-download:{ .lg .middle } **Installation**

    ---

    Install Sway and set up your environment

    [:octicons-arrow-right-24: Getting started](getting-started/installation.md)

-   :material-rocket-launch:{ .lg .middle } **Quick Start**

    ---

    Build your first app in 5 minutes

    [:octicons-arrow-right-24: Quick start](getting-started/quickstart.md)

-   :material-book-open-variant:{ .lg .middle } **Guide**

    ---

    Learn Sway step by step

    [:octicons-arrow-right-24: User guide](guide/models.md)

-   :material-api:{ .lg .middle } **API Reference**

    ---

    Complete API documentation

    [:octicons-arrow-right-24: Cheatsheet](cheatsheet.md)

</div>

## Features

- **Model queries** — Start directly with `Model.filter()`
- **Pydantic v2 models** — Full validation, type hints, serialization
- **Async-first** — Built for modern async Python with `asyncio`
- **Rust compiler** — Query compilation, schema diffing, and migration DDL
- **Psycopg driver** — Async PostgreSQL execution and native connection pools
- **PostgreSQL 18+** — Native arrays, JSONB, enums, row locks, and `RETURNING`
- **[Scalar expressions](guide/expressions.md)** — `Coalesce`, `Greatest`, `Concat`, `Value`, `RawSQL`, and `F` arithmetic in annotations and updates
- **[Typed containment](guide/filtering.md#array-lookups)** — `contains`, `contained_by`, and `overlap` for arrays and JSON arrays
- **[NULL-aware uniqueness](guide/models.md#unique-indexes-and-nulls)** — `NULLS NOT DISTINCT` for unique fields and indexes
- **Transactions** — `transaction.atomic()` context manager with savepoints
- **[PostgreSQL notifications](guide/connections.md#postgresql-notifications)** — `db.listen()` subscribes on a dedicated connection
- **[Migrations](guide/migrations.md#schema-replay)** — Rust schema replay, advisory locking, and Django-style migration commands
- **[Generated stubs](guide/models.md#generated-type-stubs)** — Typed query methods with mypy, pyright, and ty coverage
- **[Transaction depth](guide/transactions.md#inspecting-transaction-depth)** — Inspect the current task's nested `atomic()` blocks
- **[PgBouncer support](guide/connections.md#postgresql-settings)** — Unnamed statements with the statement cache disabled

## How Sway works

### Performance

Sway compiles queries in Rust and executes them through Psycopg's asynchronous PostgreSQL driver. Psycopg decodes database rows into Python values, which Sway uses for projections and Pydantic model validation.

### Type Safety

Built on Pydantic v2, Sway provides full type checking for models and queries. Your IDE understands your database schema.

### Familiar API

Sway uses Django-style lookups and starts queries directly on the model.

```python
await User.filter(age__gte=18).exclude(status="banned").order_by("-created_at").all()
```

### Async Native

Sway uses the Psycopg async driver for database I/O.

```python
from sway.db import transaction

async with transaction.atomic():
    user = await User.create(name="Alice")
    await Profile.create(user_id=user.id)
```

## Database Support

| Database   | Min Version | Status | Notes |
|------------|-------------|--------|-------|
| PostgreSQL | 18+ | Tested on 18 and 19 | RETURNING, UPSERT, FOR UPDATE/SHARE, JSONB, Arrays |
