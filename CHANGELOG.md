# Changelog

## 2.1.1

This release updates development tooling and generated-stub tests. The runtime API, native ABI and database schema are unchanged.

- Sway now checks generated stubs with [ty 1.5.0](https://github.com/astral-sh/ty/releases/tag/1.5.0) and [mypy 2.5.0](https://github.com/python/mypy/blob/v2.5.0/CHANGELOG.md#mypy-25). The new mypy release improves generic type inference for calls with an expected result type.
- The repository's [ty configuration](ty.toml) enables return type inference for unannotated generators and reports incomplete matches and discarded coroutines as errors. A new test verifies that ty identifies a missing enum case when an async generator yields a field from a query result.

## 2.1.0

**Upgrading from 2.0.1**. If you store plain scalar lists in text columns, [convert existing rows and defaults](#lists-in-text-columns) before using 2.1.0. The core ABI advances from 9 to 10. Rebuild source checkouts with `make build-core`, even if an earlier development build already reports ABI 10.

### Native UUID filters and MessagePack

Sway can pass multiple UUID lists directly to Psycopg in SELECT filters, including nested `AND`, `OR` and `NOT` conditions. This extends [#59](https://github.com/ebrake/sway-orm/pull/59) to compound queries. For each eligible `__in` list, the SQL compiler receives a slot number and Psycopg receives every UUID. Mixed lists and custom serializers keep the full payload.

In a local PostgreSQL 18 benchmark, `filter(id__in=left).exclude(id__in=right).count()` used 10,000 UUIDs on the left and 5,000 on the right. Compiler input shrank from **570,256 to 274 bytes**. Median preparation time fell from 11.77 to 1.54 ms, and end-to-end count time fell **34%**, from 28.02 to 18.44 ms. These are medians of six warmed trials alternating full payloads and slots on the same release build.

Built-in model reads, [`execute_raw()` results](https://github.com/ebrake/sway-orm/pull/53) and [mutation results](https://github.com/ebrake/sway-orm/pull/55) skip MessagePack encoding. Sway still uses MessagePack for query structure, most parameters and results returned through `execute()`, including `count()`, `exists()` and terminal aggregates. See [where Sway uses MessagePack](https://github.com/ebrake/sway-orm/blob/f4392bbd8446793bc4a81bc6ccef19e038ae6260/docs/advanced/internals.md#where-sway-uses-messagepack).

### PostgreSQL reads

Sway converts mixed rows and timestamp arrays in Rust. It reuses driver tuples when values are ready to use and copies rows that need conversion or deferred decoding.

### Lists in text columns

Sway now writes plain scalar lists in TEXT and VARCHAR columns as PostgreSQL array text (`{a,b}`) instead of `["a", "b"]`. Convert existing rows before reads and filters can match them. Leave `Json` fields and nested lists unchanged.

```sql
UPDATE t SET col = ARRAY(SELECT jsonb_array_elements_text(col::jsonb))::text WHERE col LIKE '[%';
```

Also replace legacy defaults such as `DEFAULT '[]'` with `ALTER TABLE t ALTER COLUMN col SET DEFAULT '{}'`.

The query assumes valid JSON. Quotes and backslashes round-trip, but invalid escapes such as `\u{1b}` abort the statement. For boolean lists, map `true` and `false` to `t` and `f` to match Sway’s filters.

### PostgreSQL enum arrays

Sway now decodes PostgreSQL enum arrays into lists on typed reads and writes with `RETURNING`, even when Psycopg returns the array as text. This fixes a validation error when creating a model with an enum array.

Checking Psycopg’s text loaders reduced median conversion time for 100 enum-array rows by **13%** compared with the initial fix that queried the type registry (322 µs to 281 µs). This in-memory benchmark used a development build and excluded database I/O and model creation.

### Latency benchmarks

Together, the three changes below reduced median latency by **45%** for a filter returning 949 users and **54%** for a join returning 20,000 posts with their users. Each individual change was measured separately against Sway 2.0.1.

| Build | Filter | Join |
| --- | ---: | ---: |
| Sway 2.0.1 | 3.366 ms | 120.27 ms |
| [Compiled temporal decoding (#54)](https://github.com/ebrake/sway-orm/pull/54) | 2.561 ms | 85.99 ms |
| [Tuple reuse for UTC timestamps and text (#56)](https://github.com/ebrake/sway-orm/pull/56) | 2.726 ms | 120.28 ms |
| Rust row conversion | 2.618 ms | 89.26 ms |
| **All three changes** | **1.845 ms** | **55.39 ms** |

The [benchmark workloads](https://github.com/mr-fatalyst/oxyde-benchmarks/tree/cc4abdf95a861b1a7eafb1e6ddac8511d766f545) used 1,000 users, 20 posts per user, and a pool of 5 to 20 connections. Timings include query construction, database execution and model creation. Each cell is the median of five round medians with rotating run order. Each round measured 45 filtered reads and 12 joins after five warmups per workload. All builds used release optimizations, Python 3.15, binary Psycopg 3.3.10 and PostgreSQL 18.7 in UTC.

In a separate in-memory measurement, converting 10,000 rows with a UTC timestamp and a timestamp array took 7.51 ms on 2.0.1 and 1.12 ms with all three changes. This measurement excludes database I/O and model creation.

## 2.0.1

- **Lower checkout latency**. Sway checks the PostgreSQL socket locally, saving one network round trip per checkout on fresh and recently used connections with quiet sockets. By default, it pings after 30 seconds of inactivity, when the socket has pending events or when local inspection fails.
- **Read recovery**. Mark a side-effect-free query with `.retry_safe()` to retry it once on another pooled connection after a confirmed disconnect. Sway never retries raw SQL, writes, locking reads or statements in a transaction.
- **Client-side timeouts**. Set `PoolSettings(query_timeout=5)` to limit a statement's network wait to five seconds. The default leaves query duration unrestricted. Checkout pings now respect the remaining acquisition budget.
- **Upgrading from 2.0.0**. Set `PoolSettings(ping_before_acquire=True)` to keep pinging on every checkout. Explicit `False` skips both the local check and the ping. A silent network failure can escape the local check and cause the first statement to fail. If a write loses its response, verify whether it committed before retrying. See [pool settings](docs/guide/connections.md#pool-settings).

## 2.0.0

Sway ORM 2.0.0 improves correctness, predictability, and failure recovery, which are arguably the most important qualities of an ORM.

### Highlights

- **Low-latency queries**. Sway keeps typed PostgreSQL values in their native form, batches joins in Rust and reuses prepared statements for repeated writes.
- **Data integrity**. An interrupted savepoint rollback prevents the outer transaction from committing. Ordinary migrations commit schema changes and history together.
- **Security**. Sway treats JSON as data even when it contains `__expr__`, quotes schema identifiers and hides database URLs in `sway init`.
- **Query correctness**. Writes respect their filters, exclusions retain nullable rows and counts reflect unions and pagination.
- **Concurrency**. Migration commands wait for one another, and `get_or_create()` can recover when another transaction inserts the matching row first.
- **Model resolution**. Sway reports ambiguous relationships so you can specify the intended model by module path.

### Latency benchmarks

Each row compares median latency across six alternating trials of release builds before and after the linked change. These are individual improvements during development, not cumulative speedups over 1.4.1. The database workloads used PostgreSQL 18. Filter timings cover construction and SQL rendering only.

| Workload | Change | Before | After | Latency reduction |
| --- | --- | ---: | ---: | ---: |
| Typed read, 100 rows | [#45](https://github.com/ebrake/sway-orm/pull/45) | 1.211 ms | 0.926 ms | 24% |
| Typed read, 10,000 rows | [#45](https://github.com/ebrake/sway-orm/pull/45) | 41.144 ms | 18.519 ms | 55% |
| Typed read, 100,000 rows | [#45](https://github.com/ebrake/sway-orm/pull/45) | 471.796 ms | 207.503 ms | 56% |
| Bulk insert, 40,000 rows | [#46](https://github.com/ebrake/sway-orm/pull/46) | 184.4 ms | 149.6 ms | 19% |
| Flat join | [#47](https://github.com/ebrake/sway-orm/pull/47) | 214.1 ms | 182.0 ms | 15% |
| Eight-level flat join | [#47](https://github.com/ebrake/sway-orm/pull/47) | 754.6 ms | 619.6 ms | 18% |
| Bulk update, 40,000 rows | [#48](https://github.com/ebrake/sway-orm/pull/48) | 227.874 ms | 194.509 ms | 15% |
| OR expression, 16,384 predicates | [#50](https://github.com/ebrake/sway-orm/pull/50) | 68.0 ms | 29.6 ms | 56% |
| Chained filters, 16,384 predicates | [#50](https://github.com/ebrake/sway-orm/pull/50) | 365.5 ms | 66.0 ms | 82% |

The baseline was `2c3521d5` for all measurements except the bulk update, which used `a4131c9d`. Typed reads selected a key, UUID, decimal and timestamp.

### Upgrading

- **Breaking change** `PoolSettings(test_before_acquire=...)` is renamed to `ping_before_acquire`. The default is unchanged: the pool pings each connection before handing it out.
- The Rust core ABI advances from 8 to 9. Rebuild source checkouts with `make build-core-dev`.
- **Custom migration runners**. Reading the removed private attribute `MigrationContext._non_transactional_ddl` raises `AttributeError`. Honor module-level `atomic = False` in both directions. In atomic migrations, commit preceding statements before each [enum addition](docs/guide/migrations.md#enum-migrations), run each addition separately, then commit the remaining statements and migration history together.
- **Query instrumentation**. Reading the removed private attribute `Query._union_query` raises `AttributeError`. To inspect chained unions, iterate over the `(all_rows, branch)` pairs in the private `Query._unions` list in order. `True` means `UNION ALL` and `False` means `UNION`.

### SQL and transactions

- INSERT and UPDATE bind JSON objects containing `__expr__` as data. Only Sway expressions can supply SQL.
- CHECK constraints and `drop_tables()` quote identifiers, including reserved words and mixed-case names. `add_check()` and `drop_check()` accept `schema.table`.
- Dropping or changing a mixed-case CHECK constraint created by 1.4.1 or earlier falls back to the lowercase name PostgreSQL stored.
- Generated Python migrations preserve quotes, backslashes and line breaks in identifiers and CHECK expressions.
- `sway init` hides database URLs when displaying existing settings and reading a new URL.
- If a nested block's savepoint rollback is interrupted, the outer transaction rolls back instead of committing.
- A transaction that exceeds the pool's `transaction_timeout` raises `TransactionTimeoutError` on commit. `atomic(timeout=...)` also checks its deadline on exit, even if no query ran.
- Calling `set_rollback()` on a nested `atomic()` block rolls back only that block. Sway now releases the savepoint after a rollback.
- `create_tables()` runs all statements in one transaction so a failed statement rolls back earlier schema changes.
- `migrate` and `showmigrations` close their connections before exiting. Closing a pool waits for expiry tasks and attempts every rollback even if one fails. `disconnect()` clears the connected flag on failure.

### Models

- The nested model shadowing check now uses annotations as written, even after forward reference resolution.
- Queries and `makemigrations` now report unresolved table annotations before generating SQL or migrations.
- Nested models no longer overwrite module attributes. String annotations use the defining scope, enclosing tables and module. Defining a local model after a sibling has bound its name to an outer table raises `ValueError`. Generated stubs include typed queries for class-nested models. See [nested models](docs/guide/models.md#nested-models).
- Sway validates ordinary joined rows and generated keys in batches and reuses compiled serializers for bulk writes on plain models.

### Migrations

- Concurrent migration commands wait for the advisory lock and re-read history. Ordinary upgrades and downgrades commit their SQL and history change together. Enum additions commit separately. Set `atomic = False` in a migration file for commands such as `CREATE INDEX CONCURRENTLY`. [Transaction boundaries](docs/guide/migrations.md#schema-replay)
- `makemigrations` prompts for table and column renames on interactive terminals and warns before generating drops or required columns without defaults. `sqlmigrate` includes raw SQL in execution order.
- Targeted rollbacks use the applied migration names. `rollback_migrations(steps=0)` does nothing and `migrate zero` replays history once. Squashed migrations record the files they replace so fully migrated databases can adopt a baseline with `sway migrate`. Sway adds random suffixes to generated names and rejects reuse of replaced names and two squashes of the same history.

### Query fixes

- `explain()` runs on the active transaction's connection and sees its uncommitted writes. A savepoint that is always rolled back keeps errors and `analyze=True` side effects out of the transaction. The rollback finishes even if `explain()` is cancelled, and if it fails, the transaction rolls back at exit and raises `DatabaseError` instead of committing. Passing `client=` a transaction that has not started or has finished raises `RuntimeError`, as other queries do.
- Many-to-many prefetch checks fully qualified foreign key targets when resolving same-named through models and rejects ambiguous links.
- Prefetch now checks selected keys and attaches ordinary relation lists in Rust. Each parent gets its own list.
- **Behavior change** Prefetch, joins, lookups and migration generation resolve related models by module path. A class annotation never resolves to a same-named model from another module. A string relation target that matches several registered models raises `FieldLookupError` in queries and `ValueError` in migration generation. Use the module-qualified name to disambiguate it. Reverse foreign key prefetch raises `FieldLookupError` when the named field's foreign key targets a different model.
- **Behavior change** `exclude()` and `~Q(...)` retain rows where the predicate evaluates to SQL NULL. Add an explicit `__isnull=False` filter to omit those rows. `~~Q(...)` matches only rows where the predicate is true. Conditions on NOT NULL columns of the queried model negate with a plain `NOT`, as before, and the others add a NULL check on their column, so indexes and partition pruning still apply. An `__in` list ignores `None`.
- `update()`, `increment()` and `delete()` reject slices, explicit ordering, grouping and unions. Only filters that reference a related model require a primary key and use a subquery to match every column of the key. Write methods, including `bulk_update()` and `save()`, raise Sway exceptions for database failures.
- Chained slices respect earlier bounds. `last()` rejects sliced queries. `count()` counts rows after slicing, grouping, `distinct()` and unions. It also counts extra rows from set-returning `RawSQL` annotations and takes no row locks. Chained unions retain every operand. Use `annotate()` for per-group aggregates. Terminal aggregates such as `sum()` reject `group_by()`.
- PostgreSQL lowercases both sides of case-insensitive `LIKE` lookups, supporting nondeterministic collations and indexes on `lower(column)`.
- `get_or_create()` protects the insert with a savepoint inside Sway transactions. Custom clients opt in by implementing `execute_in_savepoint()`. Subclasses of `AsyncTransaction` or `atomic()` contexts that override `execute()` must also override `execute_in_savepoint()` to keep the savepoint. The same rule applies to `execute_rows()`. After a `UniqueViolationError` or `ExclusionViolationError`, `get_or_create()` returns the matching row or re-raises the original error with its constraint details.
- `ExclusionViolationError`, a subclass of `IntegrityError`, reports EXCLUDE constraint violations.

### Performance and robustness

- Rust projects PostgreSQL rows, groups joined records and attaches ordinary relations in batches.
- INSERT, UPDATE and explicit ON CONFLICT assignments preserve input order so repeated writes can reuse prepared statements.
- Long AND and OR chains compile as balanced trees. Each WHERE or HAVING clause allows [16,384 conditions and 32 nested groups](docs/guide/filtering.md#combining-q-objects). Rust walks ordinary `Q` expressions iteratively. Chaining filters shares earlier conditions until the query is compiled.
- SQL compilation releases the GIL. The driver uses the compiler's execution metadata, avoids temporary type tags for array elements and reuses converted rows within each joined result.
- Typed PostgreSQL reads keep native UUIDs, decimals and temporal values when the requested representation matches the driver’s output.
- Typed reads parse a list field with non-`str` items, such as `list[int]` or `list[UUID]`, that is stored in a text, varchar or char column (for example in a view), whichever other columns the query selects. A `list[str]` field still reads such a column as text.
- Rust maps and encodes the values of each `bulk_create()` and `bulk_update()` batch in one call. Custom serializers still run in row order. Updates gain more because Rust also selects each row's fields and builds its key filter.

## 1.4.1

- A table model that nests another table, through a foreign key or any other field, reuses the related model's compiled validator and serializer instead of compiling the related model's schema into its own. Each model used to compile its whole graph of related tables. In an application with 465 related tables, memory after importing the models fell from 665 MiB to 271 MiB per process.
- A table whose primary key has a default no longer wraps its validator to keep a defaulted key out of `model_fields_set`. Its `post_init` does that unless the model has an `after` or `wrap` model validator, which still uses the wrap. pydantic-core never reuses a validator whose root is a wrap.

## 1.4.0

- Sway requires pydantic 2.14.4, psycopg 3.3.10 and typer 0.29.3 or later.
- On PostgreSQL 19, a new pool connection no longer queries the catalog for the `oid8` type. Psycopg 3.3.10 loads `oid8` and `oid8[]` values as `int` in text and binary formats.
- The Rust extension builds with Rust 1.100.1 and updated crates. The optional `jemalloc` feature uses tikv-jemallocator 0.8, which bundles jemalloc 5.4.0.
- Development uses ruff 0.17.7, ty 1.4.0 and pytest-asyncio 1.5.0, and the docs build uses mkdocs-material 9.8.2.

## 1.3.1

- Development and CI use `venv` and `pip` on Python 3.15. The [installation guide](docs/getting-started/installation.md) shows the updated setup.
- Stub generation uses Python's built-in sentinel. Field constraint handling and nested prefetch use unpacking in comprehensions.
- PyPI releases are published through the official PyPA GitHub Action with trusted publishing.

## 1.3.0

### Raw SQL list parameters

- `execute_raw()` binds a list or tuple as one PostgreSQL array of its elements' type: `int` as `bigint[]`, `str` as `text[]`, `UUID` as `uuid[]`, `Decimal` as `numeric[]`, dates and times as their array types. `col = ANY($1)` matches without a cast, and PostgreSQL parses the array once when the statement binds. A list used to bind as `text` holding JSON-like text, so `$1::uuid[]` rejected it, and a hand-built `'{...}'` string cast to an array type could be parsed again for every row under a generic plan. [Lists and dicts](docs/advanced/raw-queries.md#lists-and-dicts)
- An empty list, or one holding only `None`, binds without a type, so PostgreSQL takes its type from the query.
- A dict binds as `jsonb`, and so does a list that cannot form one array, such as one that mixes kinds or holds lists or dicts. Both used to bind as text that was not always valid JSON.
- A list that mixes `int` and `float` binds as `double precision[]` only when a double holds every `int` exactly, as it does up to 2**53. Otherwise it binds as `jsonb`, which keeps every digit.

### Raw SQL results as models

- `execute_raw(sql, params, model=M)` validates each row as the Pydantic model `M` and returns `list[M]`, which type checkers infer. Values reach the model with their native types, such as `timedelta`, `datetime`, `Decimal` and `UUID`, as they do for model queries. A Sway table model maps `db_column` names to fields, and a Sway model ignores columns that are not its fields. A row that has all of the model's columns saves like a model from `filter()`; a row that lacks some loads the model as `.only()` does, so `save()` writes only the columns the row held. If a row does not validate, `execute_raw()` raises Pydantic's `ValidationError` after the statement has run. [Results as models](docs/advanced/raw-queries.md#results-as-models)

### Fixes

- A `json` or `jsonb` value holding an array of arrays, such as `[[1, 2]]`, reads back intact from `execute_raw()`, from model queries, and in the row that `create()` and `save()` read back. It used to read as `None`, the same result Sway gives for a multidimensional SQL array.
- An `interval` value reads back from `execute_raw()` as an ISO 8601 duration string, such as `P1DT3.000000S` for one day and three seconds, and so does an `interval[]` element. It used to read as `None`. A multi-dimensional SQL array still reads as `None`.
- An aware `datetime` whose UTC offset has seconds binds as `timestamptz`, in raw parameters and in model columns. Python writes such an offset as `+00:09:21` for zones before standard time, and RFC 3339 has no form for it, so the value used to bind as text, which a `timestamptz` column rejects, or to fail in a list.
- A raw `str` parameter written with such an offset now binds as `timestamptz` too, as one with an RFC 3339 offset already did.

### Faster JSON results

- Sway no longer converts `json` and `jsonb` values in Python after psycopg loads them, since psycopg already gives plain data. A result whose other columns are integers, booleans, text or `bytea` now skips conversion entirely, and other results skip it for their JSON values. Time to convert 10,000 fetched rows whose JSON values are small objects, before model validation. Each figure is the fastest of 9 repeats, averaged over two runs on an arm64 Mac:

    | Columns | Query | 1.2.2 | 1.3.0 | 1.3.0 / 1.2.2 |
    |---|---|---:|---:|---:|
    | `bigint`, `jsonb` | `execute_raw()` | 2.81 ms | 0.001 ms | 0.0004× |
    | `bigint`, `jsonb` | model or `values()` | 7.45 ms | 0.001 ms | 0.0002× |
    | `bigint`, `uuid`, `jsonb` | `execute_raw()` | 6.41 ms | 5.24 ms | 0.82× |
    | `bigint`, `uuid`, `jsonb` | model or `values()` | 12.83 ms | 10.42 ms | 0.81× |

### Upgrade notes

- Pass a list meant as JSON as `json.dumps(...)`. A list passed for `$n::jsonb`, for example to `jsonb_array_elements_text($n::jsonb)`, now binds as an array, and PostgreSQL has no cast from an array to `jsonb`.
- A hand-built array literal such as `'{...}'` still binds as `text`. To avoid casting it on every row, pass a list and drop the cast or cast to the list's own type.
- The Rust core ABI is now version 8. If you run Sway from a source checkout, rebuild it with `make build-core-dev`.

## 1.2.2

### Large `__in` lists and bulk updates

- `bulk_create()` binds one array parameter per column and inserts the rows with `unnest`, so it inserts any number of objects in one statement. A list field's values bind as one `TEXT[]` parameter of array literals, each cast to the list's array type. Objects with lists of lists, fields of unknown type, values of mixed types in one field, or different fields left unset keep the VALUES form, with one parameter per value; past the limit they still need `batch_size`.
- `bulk_create()` is faster from 100 rows. Median of 30 prepared INSERTs into a three-column table on PostgreSQL 19:

    | Rows | VALUES | `unnest` | `unnest` / VALUES |
    |---:|---:|---:|---:|
    | 100 | 0.98 ms | 0.71 ms | 0.72× |
    | 1,000 | 5.6 ms | 3.0 ms | 0.54× |
    | 10,000 | 54 ms | 22 ms | 0.40× |
    | 20,000 | 109 ms | 43 ms | 0.40× |

- `bulk_update()` binds one array parameter per column when it joins rows with `unnest`. For objects whose primary keys PostgreSQL finds equal, such as `0.0` and `-0.0`, `Decimal("1.0")` and `Decimal("1.00")`, strings that the column's collation finds equal, or naive datetimes that a `TIMESTAMPTZ` column finds equal in the session's time zone, each field takes the value of the first object that sets it. String values cast to the column's type only for the rows they update, so a value of an object whose row no longer exists is not checked against a domain. A list field's values bind as one `TEXT[]` parameter of array literals, cast to the list's array type only for the rows they update. Fields whose values do not form one array, such as lists of lists, keep the CASE WHEN form. That form binds two parameters per object for each field it sets. It matches keys that can form an array with one parameter, `key = ANY($1::T[])`, avoiding the nested `OR` that crashed the process at about 10,000 objects. About 65,535 / (2 × fields) objects fit when each sets every field. For one updated field, that is about 32,000 objects, up from about 21,000. Keys that cannot form one array, such as JSON keys or keys with a `COLLATE` in `db_type`, still bind one key parameter per object in the WHERE clause, so their one-field limit is about 21,000. CASE WHEN execution time grows with the square of the object count, so batch large updates.
- An `__in` list binds as one array parameter, `col = ANY($1::T[])`, so filters, `exclude()`, QuerySet `update()` and `delete()`, and `prefetch()` accept lists past PostgreSQL's limit of 65,535 bind parameters. The SQL text no longer depends on the list's length, so one prepared statement serves every length. Lists on JSON or array columns, and lists whose values bind as different types, still bind one parameter per value. A list of strings binds as `text[]`, as one string binds as `text`, so it compares as `=` does on columns whose `db_type` is CITEXT, a domain, or CHAR; an enum column's list binds as the enum's array type.

## 1.2.1

- Pool-level transaction timeouts are opt-in. `PoolSettings.transaction_timeout` now defaults to `None`. Set it to 300 seconds to retain the previous five-minute limit. [Pool-level transaction cleanup](docs/guide/transactions.md#pool-level-transaction-cleanup)

## 1.2.0

### Faster startup and lazy imports

- Sway defers loading Psycopg, the connection pool, `asyncio`, and the migration system until first use. You can import Sway, define models, render query SQL, and start the `sway` CLI without loading Psycopg or libpq.
- Sway supports Python 3.15’s `-X lazy_imports=all` and `PYTHON_LAZY_IMPORTS=all`. CLI commands remain available, and `makemigrations` discovers models re-exported by a package’s submodules.

### PostgreSQL migrations

- Set `EXTENSION_SCHEMA` in `sway_config.py` to install missing PostgreSQL extensions into a named schema. Existing migrations honor the setting and leave installed extensions in place. `apply_migrations()`, `rollback_migrations()`, `MigrationContext`, and `create_tables()` also accept `extension_schema=`. [Extension schema](docs/guide/migrations.md#extension-schema)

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
- Add `PoolSettings.connect_timeout` and TCP keepalive defaults for pooled and notification connections. [Connection settings](docs/guide/connections.md#connection-timeouts-and-tcp-keepalives)

## 1.1.0

### PostgreSQL driver

- Sway executes PostgreSQL queries with Psycopg 3.3.9 or later and its native asynchronous connection pool. Psycopg also handles transactions, savepoints, and dedicated notification connections. The bundled SQLx driver was removed.
- Install `sway-orm[binary]` for Psycopg with bundled libpq. Free-threaded Python uses `sway-orm` with system libpq. [Installation](docs/getting-started/installation.md)
- Rust compiles queries and plans migrations. The PyO3 extension supplies SQL, parameter types, and result metadata to the Python execution layer. [Internals](docs/advanced/internals.md)

### Breaking changes

- Async connections on Windows require a selector event loop. [Installation](docs/getting-started/installation.md)
- Model queries and writes now start directly on the model class. Replace `User.objects.filter(...)`, `User.objects.get(...)`, and `User.objects.create(...)` with `User.filter(...)`, `User.get(...)`, and `User.create(...)`. Regenerate existing type stubs with `sway generate-stubs` after updating call sites.
- Model fields and custom methods take precedence over query methods with the same name. For example, if `User` defines a `count` field, use `await User.query().count()` to count rows. [Model class methods](docs/guide/queries.md#model-class-methods)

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
