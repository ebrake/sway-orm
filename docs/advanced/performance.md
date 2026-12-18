# Performance

Sway compiles queries in Rust and executes them through Psycopg's native asynchronous driver.

## Architecture Overview

```mermaid
graph LR
    Python["Python query builder"] -->|"MessagePack query IR"| Rust["Rust SQL compiler"]
    Rust -->|"SQL and parameter metadata"| Driver["Psycopg async pool"]
    Driver <-->|"SQL and rows"| DB["PostgreSQL 18+"]
    Driver -->|"Python rows"| Result["Sway projections and Pydantic models"]
```

The compiler validates the query representation and uses SeaQuery to generate
SQL. Psycopg reuses connections and decodes PostgreSQL rows into Python values.
Sway applies projection and join metadata and validates full model reads with
Pydantic. Use `.values()` or `.values_list()` for the columns you need.

Built-in writes return affected counts, generated keys and `RETURNING` rows
directly to the ORM. As on reads, validators can receive Psycopg values such
as UUIDs and decimals. Custom clients using `execute()` still return
MessagePack, so a validator that runs before type conversion should also
accept the corresponding strings.

## Query Optimization

### Select Only Needed Fields

```python
# BAD: Loads all columns
users = await User.all()

# GOOD: Load only what you need
users = await User.values("id", "name").all()
```

### Use Limits

```python
# BAD: Loads all records
users = await User.filter(status="active").all()

# GOOD: Paginate
users = await User.filter(status="active").limit(100).all()
```

### Batch Operations

```python
# BAD: N individual inserts
for item in items:
    await Item.create(**item)

# GOOD: Bulk insert
await Item.bulk_create([Item(**item) for item in items])
```

### Use F Expressions

```python
# BAD: Read-modify-write (race condition + 2 queries)
post = await Post.get(id=1)
post.views += 1
await post.save()

# GOOD: Atomic update (1 query)
await Post.filter(id=1).update(views=F("views") + 1)
```

### Avoid Querying in Loops

```python
# BAD: Multiple queries
posts = await Post.all()
for post in posts:
    author = await Author.get(id=post.author_id)  # N queries!

# GOOD: Eager loading with join (1 query)
posts = await Post.join("author").all()
for post in posts:
    print(post.author.name)  # Data already loaded
```

## Connection Pool Tuning

### Pool Size

```python
from sway import PoolSettings

# Web API: many concurrent connections
settings = PoolSettings(
    max_connections=50,
    min_connections=10,
)

# Background worker: fewer long-lived connections
settings = PoolSettings(
    max_connections=10,
    min_connections=2,
)

```

### Connection Lifecycle

```python
settings = PoolSettings(
    acquire_timeout=30,     # Don't wait forever
    idle_timeout=300,       # Close idle after 5 min
    max_lifetime=3600,      # Refresh connections hourly
    ping_before_acquire=None,  # Ping after 30 idle seconds or on socket events
)
```

The default [pool check](../guide/connections.md#pool-settings) avoids a
network round trip for fresh or recently used connections with quiet sockets.
If a proxy drops connections sooner than 30 seconds, `ping_before_acquire=True`
checks every checkout. See [read recovery and query timeouts](../guide/connections.md#read-recovery-and-query-timeouts)
for failures after checkout.

## Indexing Strategies

### Single-Column Indexes

```python
class User(Model):
    email: str = Field(db_index=True)  # For equality lookups
    created_at: datetime = Field(db_index=True)  # For range queries

    class Meta:
        is_table = True
```

### Composite Indexes

```python
from sway import Index

class Event(Model):
    user_id: int
    created_at: datetime

    class Meta:
        is_table = True
        indexes = [
            # Order matters: (user_id, date) supports:
            # - WHERE user_id = ?
            # - WHERE user_id = ? AND date > ?
            # But NOT: WHERE date > ? (without user_id)
            Index(("user_id", "created_at")),
        ]
```

### Partial Indexes

```python
class User(Model):
    email: str
    deleted_at: datetime | None = None

    class Meta:
        is_table = True
        indexes = [
            # Only index active users
            Index(("email",), unique=True, where="deleted_at IS NULL"),
        ]
```

## Explain Queries

Analyze query performance:

```python
# Get query plan
plan = await User.filter(age__gte=18).explain()
print(plan)

# With execution times
plan = await User.filter(age__gte=18).explain(analyze=True)
print(plan)
```

On PostgreSQL 19 and newer, `.explain(analyze=True, io=True)` also reports
I/O requests and prefetch statistics for supported scan nodes.

PostgreSQL output example:

```
Seq Scan on users  (cost=0.00..1.50 rows=33 width=40)
  Filter: (age >= 18)
```

Add index if you see "Seq Scan" on large tables.

## Async Concurrency

### Concurrent Queries

```python
import asyncio

# BAD: Sequential
user = await User.get(id=1)
posts = await Post.filter(author_id=1).all()
comments = await Comment.filter(user_id=1).all()

# GOOD: Concurrent
user, posts, comments = await asyncio.gather(
    User.get(id=1),
    Post.filter(author_id=1).all(),
    Comment.filter(user_id=1).all(),
)
```

### Task Groups (Python 3.11+)

```python
async with asyncio.TaskGroup() as tg:
    user_task = tg.create_task(User.get(id=1))
    posts_task = tg.create_task(Post.filter(author_id=1).all())

user = user_task.result()
posts = posts_task.result()
```

## Benchmarking Tips

### Warm Up

```python
# Warm up connection pool
await User.first()

# Then benchmark
import time
start = time.perf_counter()
for _ in range(1000):
    await User.filter(status="active").all()
elapsed = time.perf_counter() - start
print(f"1000 queries in {elapsed:.2f}s ({1000/elapsed:.0f} qps)")
```

### Realistic Conditions

- Use production-like data volumes
- Test with concurrent connections
- Include network latency

## Common Bottlenecks

| Symptom | Cause | Solution |
|---------|-------|----------|
| Slow queries | Missing index | Add index, use explain() |
| High latency | Queries in loops | Use join() or prefetch() |
| Pool exhaustion | Too few connections | Increase max_connections |
| Lock contention | Long transactions | Shorten transactions |
| Memory spikes | Large result sets | Use limit(), pagination |

## Performance Checklist

- [ ] Use `values()` to select only needed columns
- [ ] Add indexes for filtered columns
- [ ] Use `join()` to load related objects
- [ ] Use `bulk_create()` for batch inserts
- [ ] Use `F()` expressions for atomic updates
- [ ] Configure appropriate pool size
- [ ] Profile slow queries with `explain()`
- [ ] Use `asyncio.gather()` for concurrent queries

## Next Steps

- [Internals](internals.md) — Rust core architecture
- [Connections](../guide/connections.md) — Connection configuration
