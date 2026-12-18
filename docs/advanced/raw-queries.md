# Raw Queries

For complex queries not expressible through the ORM, Sway supports raw SQL.

!!! warning "SQL Injection"
    Always use parameterized queries. Never interpolate user input directly into SQL strings.

## execute_raw()

The primary way to execute raw SQL:

```python
from sway import execute_raw

# Simple SELECT
users = await execute_raw("SELECT * FROM users WHERE age > $1", [18])

# Returns list of dicts
for user in users:
    print(user["name"], user["email"])
```

### Connection Resolution

`execute_raw()` uses the same connection resolution as `Model`:

1. Active transaction (if inside `atomic()`)
2. Named connection (`using="alias"`)
3. Default connection

```python
# Uses default connection
results = await execute_raw("SELECT * FROM users")

# Uses specific connection
results = await execute_raw("SELECT * FROM metrics", using="analytics")

# Inside transaction - automatically uses same transaction
async with transaction.atomic():
    await User.create(name="Alice")
    await execute_raw(
        "INSERT INTO audit_log (user_id, action) VALUES ($1, $2)",
        [1, "created"]
    )
    # Both operations in same transaction
```

### Results as Models

Pass `model=` to validate each row as a Pydantic model, by column name. The
call returns `list[Model]`, and type checkers infer it:

```python
from pydantic import BaseModel

class Activity(BaseModel):
    user_id: int
    last_seen: datetime
    idle: timedelta

rows = await execute_raw(
    "SELECT user_id, max(seen_at) AS last_seen, now() - max(seen_at) AS idle "
    "FROM visits GROUP BY user_id",
    model=Activity,
)
rows[0].idle  # timedelta
```

Values reach the model with their native types, as they do for model queries:
`datetime`, `date`, `time`, `timedelta`, `Decimal`, and `UUID`, alone or in
arrays.

A Sway table model maps `db_column` names to fields. A Sway model ignores
columns that are not its fields, such as `count(*) OVER () AS total`; another
Pydantic model treats them as its `extra` setting says:

```python
users = await execute_raw(
    "SELECT *, count(*) OVER () AS total FROM users WHERE age > $1", [18],
    model=User,
)
```

A model built from a row that has every one of its columns saves like one
from `User.filter()`. A row that lacks some of them loads the model as
`.only()` does: `save()` writes only the columns the row held, and leaves the
others as they are in the database. If the row lacks the primary key,
`save()` raises `ManagerError` rather than insert a copy.

```python
[user] = await execute_raw("SELECT id, name FROM users WHERE id = $1", [1], model=User)
user.name = "Alice"
await user.save()  # UPDATE users SET name = ... WHERE id = 1
```

`INSERT ... RETURNING *` and the other write forms return models too. If a row
does not validate, `execute_raw()` raises Pydantic's `ValidationError`; the
statement has already run by then, so a write has happened unless the
transaction around it rolls back.

## RawSQL in Annotations

Use raw SQL expressions in annotations:

```python
from sway import RawSQL

# Custom SQL expression
results = await User.annotate(
    name_length=RawSQL("LENGTH(name)")
).all()

# Database-specific functions
results = await User.annotate(
    created_date=RawSQL("DATE(created_at)")
).all()
```

## Query.sql()

Get the generated SQL without executing:

```python
query = User.filter(age__gte=18).order_by("-created_at").limit(10)

# Get SQL and parameters
sql, params = query.sql()
print(f"SQL: {sql}")
print(f"Params: {params}")

# With specific dialect
sql, params = query.sql(dialect="postgres")
```

## Common Use Cases

### Window Functions

```python
# Window functions (not supported in ORM)
results = await execute_raw("""
    SELECT
        id,
        name,
        salary,
        RANK() OVER (ORDER BY salary DESC) as rank
    FROM employees
    WHERE department_id = $1
""", [department_id])
```

### Database-Specific Features

```python
# PostgreSQL JSONB operators
results = await execute_raw("""
    SELECT * FROM products
    WHERE metadata @> '{"featured": true}'::jsonb
""")

# PostgreSQL full-text search
results = await execute_raw("""
    SELECT * FROM articles
    WHERE to_tsvector('english', content) @@ plainto_tsquery('english', $1)
""", [search_term])

```

### Complex Joins

```python
# Self-join with aliases
results = await execute_raw("""
    SELECT
        e.name as employee,
        m.name as manager
    FROM employees e
    LEFT JOIN employees m ON e.manager_id = m.id
    WHERE e.department_id = $1
""", [department_id])
```

### Recursive CTEs

```python
# Recursive category tree
results = await execute_raw("""
    WITH RECURSIVE category_tree AS (
        SELECT id, name, parent_id, 0 as depth
        FROM categories
        WHERE parent_id IS NULL

        UNION ALL

        SELECT c.id, c.name, c.parent_id, ct.depth + 1
        FROM categories c
        JOIN category_tree ct ON c.parent_id = ct.id
    )
    SELECT * FROM category_tree
    ORDER BY depth, name
""")
```

### Bulk Operations

```python
# UPSERT (PostgreSQL)
sql = """
    INSERT INTO products (sku, name, price)
    VALUES ($1, $2, $3)
    ON CONFLICT (sku)
    DO UPDATE SET
        name = EXCLUDED.name,
        price = EXCLUDED.price
"""

for product in products:
    await execute_raw(sql, [product.sku, product.name, product.price])
```

## Parameter Binding

### PostgreSQL

Uses `$1`, `$2`, etc.:

```python
results = await execute_raw(
    "SELECT * FROM users WHERE age >= $1 AND status = $2",
    [18, "active"]
)
```

### Lists and Dicts

A list or tuple binds as one PostgreSQL array of its elements' type:

| Elements | Parameter type |
|---|---|
| `int` | `bigint[]` |
| `int` and `float` | `double precision[]`, when a double holds every `int` exactly |
| `bool` | `boolean[]` |
| `str` or a string `Enum` | `text[]` |
| `bytes` | `bytea[]` |
| `UUID` | `uuid[]` |
| `Decimal` | `numeric[]` |
| `date` | `date[]` |
| `datetime` without a time zone | `timestamp[]` |
| `datetime` with a time zone | `timestamptz[]` |
| `time` without a time zone | `time[]` |

`None` elements bind as NULL. A double holds every integer up to 2**53 exactly, but rounds some larger ones, so a list that mixes `float` with such an `int` binds as `jsonb` instead, which keeps every digit. PostgreSQL parses the array once, when the statement binds, so compare with `col = ANY($1)` and leave out the cast:

```python
rows = await execute_raw(
    "SELECT * FROM orders WHERE customer_id = ANY($1)",
    [[customer.id for customer in customers]],
)
```

A cast to the parameter's own type, such as `$1::uuid[]` for a list of `UUID`, changes nothing. A cast to another type converts every element: `$1::int[]` on `bigint[]`, or `$1::uuid[]` on a list of strings. Once PostgreSQL uses a generic plan for the statement, it can repeat that conversion for every row it filters.

An empty list, or a list of only `None`, binds without a type, so PostgreSQL takes its type from the query: `uuid_col = ANY($1)` and `$1::uuid[]` both work. Where nothing in the query gives the type, as in `unnest($1)`, add a cast.

A dict binds as `jsonb`. So does a list that cannot form one array, such as one that mixes kinds (`[1, "a"]`) or holds lists, dicts, or `timedelta` values. To pass a list as JSON, pass its JSON text:

```python
import json

rows = await execute_raw(
    "SELECT value FROM jsonb_array_elements_text($1::jsonb) AS value",
    [json.dumps(["a", "b"])],
)
```

A dict's keys must be strings, in the dict and in any dict it holds. Any other key, such as an `int`, raises an error before the statement runs; pass `json.dumps(...)` to have it convert keys.

A `str` binds as `text`, even when it holds an array literal such as `'{1,2}'`. Pass a list instead. One exception predates list parameters: a `str` that reads as an ISO 8601 datetime with a UTC offset, such as `'2024-01-01T12:00:00+02:00'`, binds as `timestamptz`. That includes an offset with seconds, such as `+00:09:21`, which `datetime.isoformat()` writes for zones before standard time. The strings in a list always bind as `text`.

## Mixing Raw and ORM

### Filter with Raw SQL

```python
# Get IDs from raw query
results = await execute_raw("""
    SELECT user_id FROM user_scores
    WHERE score > (SELECT AVG(score) FROM user_scores)
""")
user_ids = [r["user_id"] for r in results]

# Use in ORM query
high_scorers = await User.filter(id__in=user_ids).all()
```

### Supplement ORM Queries

```python
# ORM for basic query
users = await User.filter(status="active").all()

# Raw SQL for complex aggregation
user_ids = [u.id for u in users]
stats = await execute_raw("""
    SELECT user_id, COUNT(*) as post_count
    FROM posts
    WHERE user_id = ANY($1)
    GROUP BY user_id
""", [user_ids])
```

## Transaction Support

Raw queries automatically participate in transactions:

```python
from sway import atomic, execute_raw

async with atomic():
    # ORM operation
    user = await User.create(name="Alice")

    # Raw SQL in same transaction
    await execute_raw(
        "INSERT INTO audit_log (user_id, action) VALUES ($1, $2)",
        [user.id, "created"]
    )
    # Both commit together or rollback together
```

## explain()

Analyze query performance:

```python
# Using ORM explain
plan = await User.filter(age__gte=18).explain(analyze=True)

# Raw SQL explain
results = await execute_raw("EXPLAIN ANALYZE SELECT * FROM users WHERE age >= 18")
```

Inside `atomic()`, or with `client=` set to a transaction, `explain()` runs on that transaction's connection, so the plan counts its uncommitted rows. Sway wraps the `EXPLAIN` in a savepoint and always rolls it back: a failed `explain()` leaves the transaction usable, and with `analyze=True` its writes are rolled back and its row locks released. A cancelled `explain()` still finishes that rollback. If the rollback fails, the transaction rolls back instead of committing and raises `DatabaseError`. Pass `client=` a database to plan outside the transaction.

## Best Practices

### 1. Prefer ORM When Possible

```python
# Use ORM for standard operations
users = await User.filter(status="active").all()

# Use raw SQL only for unsupported features
results = await execute_raw(
    "SELECT * FROM users WHERE metadata @> $1::jsonb",
    ['{"vip": true}']
)
```

### 2. Parameterize Everything

```python
# GOOD
await execute_raw("SELECT * FROM users WHERE email = $1", [user_email])

# BAD - SQL injection risk!
await execute_raw(f"SELECT * FROM users WHERE email = '{user_email}'")
```

### 3. Document Complex Queries

```python
async def get_user_activity_report(user_id: int):
    """
    Get user activity report with window functions.

    Returns posts with running total of views and rank within user's posts.
    """
    return await execute_raw("""
        SELECT
            id,
            title,
            views,
            SUM(views) OVER (ORDER BY created_at) as running_total,
            RANK() OVER (ORDER BY views DESC) as view_rank
        FROM posts
        WHERE author_id = $1
        ORDER BY created_at DESC
    """, [user_id])
```

## Limitations

### Values in Dict Results

Without `model=`, rows are dicts of plain values. Dates and times arrive as
ISO 8601 strings, a `timestamptz` in UTC, an `interval` as an ISO 8601
duration such as `P1DT3.000000S`, and `numeric` and `uuid` values as strings:

```python
rows = await execute_raw("SELECT created_at FROM users WHERE id = $1", [1])
rows[0]["created_at"]  # "2026-01-02T01:04:05+00:00"

[row] = await execute_raw("SELECT created_at FROM users WHERE id = $1", [1], model=User)
row.created_at  # datetime
```

Pass `model=` for native values. See [Results as Models](#results-as-models).

### Multi-Dimensional Arrays

A multi-dimensional SQL array, such as an `int[][]` column, reads as `None`,
in dicts and in models. Select it as JSON to read nested lists:

```python
rows = await execute_raw("SELECT to_jsonb(grid) AS grid FROM boards")
rows[0]["grid"]  # [[1, 2], [3, 4]]
```

## API Reference

```python
@overload
async def execute_raw(
    sql: str,
    params: list[Any] | None = None,
    *,
    model: None = None,
    using: str | None = None,
    client: SupportsExecute | None = None,
) -> list[dict[str, Any]]: ...

@overload
async def execute_raw[M: BaseModel](
    sql: str,
    params: list[Any] | None = None,
    *,
    model: type[M],
    using: str | None = None,
    client: SupportsExecute | None = None,
) -> list[M]: ...
    """
    Execute raw SQL query.

    Args:
        sql: SQL with PostgreSQL placeholders ($1, $2, ...)
        params: Query parameters (use these to prevent SQL injection!)
        model: A Pydantic model to validate each row as, by column name.
        using: Connection alias (default: "default")
        client: Explicit client (AsyncDatabase, AsyncTransaction or any SupportsExecute)

    Returns:
        List of dicts for SELECT queries, or of `model` instances.
        Empty list for INSERT/UPDATE/DELETE without RETURNING.

    Raises:
        RuntimeError: If no connection is available.
        ManagerError: If both 'using' and 'client' are provided.
        ValueError: If the decoded response has an invalid result envelope.
            The SQL statement may already have executed.
        pydantic.ValidationError: If a row does not validate as `model`.
            The SQL statement has already executed.
    """
```

## Next Steps

- [Internals](internals.md) — Rust core architecture
- [Performance](performance.md) — Optimization techniques
- [Queries](../guide/queries.md) — ORM query reference
