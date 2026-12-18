# Queries

Sway uses a Django-style QuerySet API for database queries.

## Query Builder Pattern

Queries are built by chaining methods. The query executes when you call a terminal method like `all()` or `get()`.

```python
# Build query (not executed yet)
query = User.filter(status="active").order_by("-created_at").limit(10)

# Execute query
users = await query.all()
```

## Model class methods

Start a query or execute a database operation on the model class.

```python
class User(Model):
    # ... fields ...

    class Meta:
        is_table = True

# Fetch all rows
users = await User.all()
```

Use `User.query()` to start with an unfiltered query. If a model field
or custom method uses a query method's name, that attribute takes
precedence. For example, a model with a `count` field can use
`await User.query().count()`. The standalone `Query(User)` and
`QueryManager(User)` entry points also work when `query` is used on the model.

## Query Methods

### Retrieving Objects

#### all()

Get all records:

```python
users = await User.all()
```

With filters:

```python
active_users = await User.filter(status="active").all()
```

#### get()

Get exactly one record (raises exception if not found or multiple found):

```python
from sway.exceptions import NotFoundError, MultipleObjectsReturned

try:
    user = await User.get(id=1)
except NotFoundError:
    print("User not found")
except MultipleObjectsReturned:
    print("Multiple users found")
```

#### get_or_none()

Get one record or None:

```python
user = await User.get_or_none(email="alice@example.com")
if user:
    print(f"Found: {user.name}")
```

#### first() / last()

Get first or last record (first applies LIMIT 1; last reverses ordering or defaults to PK descending):

```python
first_user = await User.first()
last_user = await User.last()
```

With filters (use limit):

```python
users = await User.filter(status="active").order_by("-created_at").limit(1).all()
newest_active = users[0] if users else None
```

### Filtering

#### filter()

Add WHERE conditions (AND):

```python
# Simple equality
users = await User.filter(status="active").all()

# Multiple conditions (AND)
users = await User.filter(status="active", age__gte=18).all()

# Chained filters (also AND)
users = await User.filter(status="active").filter(age__gte=18).all()
```

#### exclude()

Exclude matching records:

```python
# NOT status = 'banned'
users = await User.exclude(status="banned").all()

# Combine with filter
users = await User.filter(age__gte=18).exclude(role="bot").all()
```

See [Filtering](filtering.md) for complete lookup reference.

### Ordering

#### order_by()

Sort results:

```python
# Ascending
users = await User.order_by("name").all()

# Descending (prefix with -)
users = await User.order_by("-created_at").all()

# Multiple columns
users = await User.order_by("status", "-created_at").all()

# Random order
users = await User.order_by("?").all()
```

### Pagination

#### limit() / offset()

```python
# First 10 records
users = await User.limit(10).all()

# Skip 20, take 10 (pagination)
users = await User.offset(20).limit(10).all()
```

Slicing a query again narrows the existing page. For example,
`User.order_by("id")[10:20][3:15]` returns rows 14 through 20.
Calling `last()` after a slice, limit or offset raises `ValueError`.

### Selecting Fields

#### values()

Return dictionaries instead of model instances:

```python
# Select specific fields
users = await User.values("id", "email").all()
# [{"id": 1, "email": "alice@example.com"}, ...]
```

#### values_list()

Return tuples:

```python
# As tuples
users = await User.values_list("id", "email").all()
# [(1, "alice@example.com"), ...]

# Flat list (single field only)
ids = await User.values_list("id", flat=True).all()
# [1, 2, 3, ...]
```

#### Result types

Projected rows return Python values such as `UUID`, `Decimal`, `datetime`,
`date`, `time`, and `timedelta`. PostgreSQL `TIME` returns a naive `time` and
`TIMETZ` returns a timezone-aware `time`. Elements in one-dimensional arrays
from model fields and untyped expressions such as `RawSQL` get the same typed
conversion. SQL `NULL` becomes `None`. These rules also apply to `first()`, `last()`, and
`get()` on a values query.
```python
# Account.id is annotated as UUID.
account_ids = await Account.values_list("id", flat=True).all()
is_present = account.id in account_ids
```

Sway keeps strings for fields annotated as `str` or `list[str]` over
typed columns such as `UUID` or `UUID[]`, including optional and `Annotated`
forms. This applies to direct projections, `F()` references, type-preserving
`Coalesce()` and `Greatest()` calls, and `Min` and `Max`, including the terminal
methods. A pass-through keeps strings if any referenced field uses a string
type. Widening literals such as `Decimal("1.5")` produce a computed, typed
result. Enum columns return their underlying values.

Typed conversion, including for `Sum` and `Avg` annotations, requires a core
that returns result kinds. Untagged values remain raw. Keep annotation aliases
within 63 bytes. PostgreSQL truncates longer aliases in grouped and non-grouped
queries. `values()` returns the wire value under the truncated name.
`values_list()` returns `None` for the requested alias because it cannot find
that name in the result. Grouping restores long `group_by()` and field labels.

The core preserves PostgreSQL text for temporal values outside Python's range,
including `infinity`, `-infinity`, and `24:00:00` (with its offset for
`TIMETZ`). The core sends non-finite `NUMERIC` values as PostgreSQL text
(`NaN`, `Infinity`, or `-Infinity`). Fields with a decimal result kind
return the corresponding `Decimal` value, including for aggregates.

#### distinct()

Remove duplicates:

```python
cities = await User.values("city").distinct().all()
```

### Aggregation

#### count()

```python
count = await User.count()
count = await User.filter(status="active").count()
```

`count()` counts the rows returned by the query, including the effects of
`distinct()`, grouping, unions, limits and offsets.

#### sum() / avg() / max() / min()

```python
total = await Order.sum("amount")
average = await User.avg("age")
highest = await Product.max("price")
lowest = await Product.min("price")
```

For a grouped query use [annotate()](aggregation.md) to calculate a value for
each group. The four scalar methods above raise `ValueError` after `group_by()`.

### Existence Check

#### exists()

```python
has_admins = await User.filter(role="admin").exists()
if has_admins:
    print("At least one admin exists")
```

### Creating Records

#### create()

```python
user = await User.create(
    name="Alice",
    email="alice@example.com",
    age=30
)
print(user.id)  # Auto-generated
```

#### bulk_create()

Insert multiple records efficiently:

```python
users = [
    User(name="Alice", email="alice@example.com"),
    User(name="Bob", email="bob@example.com"),
    User(name="Carol", email="carol@example.com"),
]
created = await User.bulk_create(users)
```

`bulk_create()` binds each column's values as one array parameter and inserts
the rows with `unnest`, so one statement inserts any number of objects without
reaching PostgreSQL's limit of 65,535 bind parameters; a list field's values
bind as one array of array literals. Objects with a list of lists, a field of
unknown type, values of mixed types in one field, or different fields left
unset (which take their database default) bind one parameter per value
instead. Past the limit, set `batch_size`; each batch commits on its own:

```python
# Insert in batches of 100
created = await User.bulk_create(users, batch_size=100)
```

#### get_or_create()

Get existing or create new:

```python
user, created = await User.get_or_create(
    email="alice@example.com",
    defaults={"name": "Alice", "age": 30}
)
if created:
    print("Created new user")
else:
    print("Found existing user")
```

Use a unique constraint on the lookup fields to prevent duplicates. If another
request wins the insert race, Sway repeats the lookup and returns the matching
row with `created=False`. The `pre_save` hook runs before the attempted insert.
Only a successful insert runs `post_save`.

If the lookup misses, Sway builds the new row from direct field values and
`defaults`. Lookups such as `name__contains` supply no insert values. If no
values remain, Sway raises `ManagerError`.

Sway uses a plain `INSERT`. Inside a Sway transaction, a savepoint protects
the insert so a conflict leaves the transaction usable. If the insert raises
`UniqueViolationError` or `ExclusionViolationError` and the second lookup
finds no row, Sway re-raises that error with its constraint details. Other
integrity errors propagate without a second lookup. Constraints deferred
until commit can still fail at commit. At higher isolation levels you may
need to retry the transaction.

A custom `client` that runs inside a transaction gets the same protection only
if it implements `async def execute_in_savepoint(self, ir) -> bytes`, which
runs one statement in its own savepoint. A wrapper around a Sway transaction
can forward the call to the transaction's `execute_in_savepoint()`. Sway uses
the method only when it is defined in the same class as `execute` or in a
subclass of it. Any subclass that overrides `execute()`, including a subclass
of `AsyncTransaction` or `AtomicTransactionContext`, must also override
`execute_in_savepoint()`. Sway's `execute_in_savepoint()` bypasses `execute()`,
so a subclass that logs in `execute()` should also log in its
`execute_in_savepoint()` override. Without savepoint support, a lost race
aborts the transaction. Sway still re-raises the original violation with its
constraint details.

If a `BEFORE INSERT` trigger redirects the insert and returns `NULL`, Sway
reports `created=True` and runs `post_save` on the submitted instance. No
generated values are available from `RETURNING` in that case.

#### get_or_create_atomic()

On PostgreSQL 19 and newer, use a single statement to insert a row or return the
existing row for a unique key. The model must have a primary key. In `conflict`,
specify the fields of a `NOT DEFERRABLE` unique constraint or of a non-partial
unique index over plain columns, and supply their values. A single field can be
passed as a string. PostgreSQL does not accept a deferrable constraint as the
conflict target, even when it is `INITIALLY IMMEDIATE`. Partial unique indexes
(for example `... WHERE deleted_at IS NULL`) and expression indexes cannot be
used either: the generated `ON CONFLICT (...)` target has no predicate or
expression, so PostgreSQL cannot infer those indexes.

```python
user, created = await User.get_or_create_atomic(
    conflict=["email"],
    email="alice@example.com",
    defaults={"name": "Alice", "age": 30},
)
```

On a composite-key model the conflict columns must match a key declared on the
model. The whole primary key, a unique field or an unconditional unique index
over columns is eligible. Column order may differ. A default-key instance
`save()` upserts by the whole primary key and requires all its values in the
insert. Use `Model.create()` for an intentional insert. Future manager
upsert and bulk conflict APIs must apply the same target check.
When combining a model projection with reverse or many-to-many prefetch,
select the source field referenced by the foreign key.

The existing row is returned as stored. Defaults and sequences can still be
evaluated during the insert attempt. `pre_save` runs for each attempt and
`post_save` runs only when a new row is inserted. A trigger that suppresses the
insert without returning a row causes `ManagerError`. PostgreSQL 18 raises
`sway.exceptions.UnsupportedServerVersionError`.

#### update_or_create()

Get existing, update it, or create new:

```python
user, created = await User.update_or_create(
    email="alice@example.com",
    defaults={"name": "Alice", "age": 31},
)

if created:
    print("Created new user")
else:
    print("Updated existing user")
```

Uses the normal ORM create/save path, including aliased fields and save hooks.

### Updating Records

`update()`, `increment()` and `delete()` support filters across foreign keys.
Sway requires a primary key and selects matching keys in a subquery only
when a filter references a related model. The subquery includes every column
of a composite key. Joins used only for eager loading have no effect on writes.
These methods raise `ValueError` for queries with slicing,
ordering, grouping or unions. To update a page, select the keys first and
filter a new query with `__in`.

#### update()

Bulk update matching records:

```python
# Returns number of affected rows
count = await User.filter(status="pending").update(status="active")
print(f"Updated {count} users")

# Pass returning=True to get updated model instances
users = await User.filter(status="pending").update(status="active", returning=True)
```

With F expressions:

```python
from sway import F

# Atomic increment
await Post.filter(id=1).update(views=F("views") + 1)
```

#### bulk_update()

Update multiple model instances:

```python
users = await User.filter(status="pending").all()
for user in users:
    user.status = "active"

count = await User.bulk_update(users, ["status"])
```

When the update uses `unnest`, each column's values bind as one array parameter
regardless of how many instances you update. A list field's values bind as one
array of array literals. The update falls back to CASE WHEN if a field's values
cannot form one array (such as lists of lists), the primary key is JSON or has a
`COLLATE` in `db_type`, or instances whose keys may compare equal set different
fields.

CASE WHEN binds two parameters per instance for each field it sets, plus one
for the key array. Keys that cannot form one array, such as JSON keys or keys
with a `COLLATE` in `db_type`, bind one parameter per instance in the WHERE
clause. Under PostgreSQL's 65,535-parameter limit, about 65,535 / (2 × fields)
instances fit when each sets every field, or about 65,535 / (2 × fields + 1)
without a key array. PostgreSQL checks the WHEN clauses in order for each
updated row, so execution time grows with the square of the instance count.
Batch large updates. For instances whose primary keys PostgreSQL finds equal,
each field takes the value of the first instance that sets it.

#### increment()

Atomic field increment:

```python
await Post.filter(id=1).increment("views", by=1)
await Product.filter(id=1).increment("stock", by=-1)  # Decrement
```

### Deleting Records

#### delete()

Bulk delete matching records:

```python
count = await User.filter(status="deleted").delete()
```

### Joins

#### join()

Eager load related models:

```python
# Load author with each post
posts = await Post.join("author").all()
for post in posts:
    print(f"{post.title} by {post.author.name}")
```

#### prefetch()

Load reverse relations:

```python
# Load posts for each author
authors = await Author.prefetch("posts").all()
for author in authors:
    print(f"{author.name} has {len(author.posts)} posts")
```

See [Relations](relations.md) for more.

### Locking

#### for_update()

Lock rows for update (PostgreSQL):

```python
from sway.db import transaction

async with transaction.atomic():
    user = await User.filter(id=1).for_update().first()
    user.balance -= 100
    await user.save()
```

#### for_share()

Lock rows for reading:

```python
async with transaction.atomic():
    users = await User.filter(status="active").for_share().all()
```

### Union

Combine query results:

```python
admins = User.filter(role="admin")
moderators = User.filter(role="moderator")

# UNION (distinct)
staff = await admins.union(moderators).all()

# UNION ALL (keep duplicates)
all_staff = await admins.union_all(moderators).all()
```

### Debugging

#### sql()

Get generated SQL:

```python
query = User.filter(age__gte=18).limit(10)
sql, params = query.sql()
print(f"SQL: {sql}")
print(f"Params: {params}")
```

With specific dialect:

```python
sql, params = query.sql(dialect="postgres")
```

#### explain()

Get query plan:

```python
plan = await User.filter(age__gte=18).explain()
print(plan)

# With actual execution times
plan = await User.filter(age__gte=18).explain(analyze=True)

# With scan I/O statistics (PostgreSQL 19+)
plan = await User.filter(age__gte=18).explain(analyze=True, io=True)
```

`io=True` requires `analyze=True`, which executes the query. On PostgreSQL 18,
requesting `io=True` raises `sway.exceptions.UnsupportedServerVersionError`.

## Query Immutability

Queries are immutable. Each method returns a new query:

```python
base = User.filter(status="active")
admins = base.filter(role="admin")    # base is unchanged
users = base.filter(role="user")      # base is unchanged

# base, admins, and users are different queries
```

## Specifying Database

Use `using` parameter to specify which database:

```python
# Default database
users = await User.all()

# Specific database
users = await User.all(using="analytics")
```

## Next Steps

- [Filtering](filtering.md) — Complete lookup reference
- [Expressions](expressions.md) — F expressions for database operations
- [Aggregation](aggregation.md) — GROUP BY and aggregate functions
