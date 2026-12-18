# Frequently Asked Questions

Common questions and answers about Sway.

## General

### What is Sway?

Sway ORM is an asynchronous Python ORM for PostgreSQL. It combines:

- Pydantic v2 models with Django-style query syntax.
- Rust query compilation and migration planning.
- Psycopg's native PostgreSQL driver and asynchronous connection pool.

### Why Rust?

Rust validates Sway's query representation, generates SQL and parameter metadata, and computes migration schema diffs and DDL. Psycopg handles database I/O and transactions. [Internals](advanced/internals.md)

### Which databases are supported?

| Database | Status | Features |
|----------|--------|----------|
| PostgreSQL | Full support | RETURNING, JSONB, Arrays, UPSERT |

PostgreSQL **18 or newer** is required and checked when a pool connects.
See the [changelog](https://github.com/ebrake/sway-orm/blob/main/CHANGELOG.md) for the additions and compatibility notes.

### Is Sway production-ready?

Sway is suitable for production use with these considerations:

- Core CRUD operations are stable
- Advanced features (migrations, M2M) are still maturing
- Thoroughly test your specific use case

## Installation

### How do I install Sway?

Install into a Python 3.15 virtual environment.

```bash
pip install 'sway-orm[binary]'
```

### What are the system requirements?

- Python 3.15+
- PostgreSQL 18+
- No Rust compiler needed (wheels are pre-built)

### How do I install from source?

```bash
# Clone repository
git clone https://github.com/ebrake/sway-orm.git
cd sway-orm

# Install Rust (if not installed)
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh

# Build and install from the repository root in an activated virtual environment
python -m pip install maturin
maturin develop --release
```

## Models

### How do I define a model?

```python
from sway import Model, Field

class User(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str
    email: str = Field(db_unique=True)

    class Meta:
        is_table = True
```

### Why isn't my model creating a table?

Ensure you have `is_table = True` in the Meta class:

```python
class User(Model):
    class Meta:
        is_table = True  # Required!
```

### How do I use UUIDs as primary keys?

```python
from uuid import UUID

class User(Model):
    id: UUID = Field(
        db_pk=True,
        db_default="gen_random_uuid()"  # PostgreSQL
    )

    class Meta:
        is_table = True
```

### How do I add Pydantic validation?

Sway fields support all Pydantic validation:

```python
class User(Model):
    age: int = Field(ge=0, le=150)
    email: str = Field(pattern=r"^[\w.-]+@[\w.-]+\.\w+$")
    name: str = Field(min_length=1, max_length=100)
```

## Queries

### How do I filter with OR conditions?

Use Q expressions:

```python
from sway import Q

users = await User.filter(
    Q(status="active") | Q(premium=True)
).all()
```

### How do I do case-insensitive search?

Use `__icontains`, `__iexact`, etc.:

```python
users = await User.filter(name__icontains="alice").all()
users = await User.filter(email__iexact="ALICE@EXAMPLE.COM").all()
```

### How do I paginate results?

```python
# Page 1 (first 20)
page1 = await User.limit(20).all()

# Page 2
page2 = await User.offset(20).limit(20).all()

# With ordering
users = await User.order_by("-created_at").limit(20).offset(40).all()
```

### How do I count rows efficiently?

```python
# Don't do this (loads all rows)
count = len(await User.all())

# Do this instead
count = await User.filter(status="active").count()
```

### How do I load related objects?

Use `join()` for FK relations:

```python
# Without join - author not loaded
posts = await Post.all()
for post in posts:
    print(post.author)  # None - not loaded

# With join - author loaded in same query
posts = await Post.join("author").all()
for post in posts:
    print(post.author.name)  # Data available
```

### How do I do atomic updates?

Use F expressions:

```python
from sway import F

# Atomic increment
await Post.filter(id=1).update(views=F("views") + 1)

# Atomic decrement
await User.filter(id=1).update(balance=F("balance") - 100)
```

## Connections

### How do I connect to the database?

```python
from sway import db

await db.init(default="postgresql://user:pass@localhost/mydb")
```

### How do I configure connection pooling?

```python
from sway import db, PoolSettings

await db.init(
    default="postgresql://localhost/mydb",
    settings=PoolSettings(
        max_connections=20,
        min_connections=5,
        acquire_timeout=30,
    ),
)
```

### How do I use multiple databases?

```python
await db.init(
    default="postgresql://localhost/main",
    analytics="postgresql://localhost/analytics",
)

# Use specific database
events = await Event.all(using="analytics")
```

### How do I close connections properly?

```python
from sway import db

# In application shutdown
await db.close()

# With FastAPI lifespan
app = FastAPI(lifespan=db.lifespan(default="postgresql://localhost/mydb"))
```

## Transactions

### How do I use transactions?

```python
from sway.db import transaction

async with transaction.atomic():
    user = await User.create(name="Alice")
    await Account.create(user_id=user.id, balance=0)
```

### What happens on exception?

The transaction is automatically rolled back:

```python
async with transaction.atomic():
    await User.create(name="Alice")
    raise ValueError("Oops!")  # Transaction rolled back
```

### How do I use savepoints?

Nest `transaction.atomic()` blocks:

```python
async with transaction.atomic():
    await User.create(name="Alice")

    try:
        async with transaction.atomic():
            await User.create(name="Bob")
            raise ValueError()  # Inner transaction rolled back
    except ValueError:
        pass  # Alice is still committed

    await User.create(name="Charlie")
```

### How do I lock rows?

Use `for_update()` or `for_share()`:

```python
from sway.db import transaction

async with transaction.atomic():
    user = await User.filter(id=1).for_update().first()
    user.balance -= 100
    await user.save()
```

## Performance

### Why are my queries slow?

Common causes:

1. **Missing indexes**: Add `db_index=True` to filtered fields
2. **Queries in loops**: Use `join()` or `prefetch()` to load related objects
3. **Large result sets**: Use `limit()` and pagination
4. **Missing connection pool**: Configure `min_connections > 0`

### How do I analyze query performance?

```python
# Get query plan
plan = await User.filter(age__gte=18).explain()
print(plan)

# With execution times
plan = await User.filter(age__gte=18).explain(analyze=True)
```

### How do I see the generated SQL?

```python
sql, params = User.filter(age__gte=18).sql()
print(sql)  # SELECT ... WHERE age >= $1
print(params)  # [18]
```

## Errors

### NotFoundError

Raised when `get()` finds no rows:

```python
try:
    user = await User.get(id=999)
except NotFoundError:
    print("User not found")

# Or use get_or_none
user = await User.get_or_none(id=999)
```

### MultipleObjectsReturned

Raised when `get()` finds multiple rows:

```python
# Wrong - status is not unique
user = await User.get(status="active")

# Correct - use unique field
user = await User.get(email="alice@example.com")

# Or use first() for non-unique queries
user = await User.filter(status="active").first()
```

### IntegrityError

Raised on constraint violations:

```python
try:
    await User.create(email="duplicate@example.com")
except IntegrityError:
    print("Email already exists")

# Better: use get_or_create
user, created = await User.get_or_create(
    email="alice@example.com",
    defaults={"name": "Alice"}
)
```

## Migrations

### How do I create migrations?

```bash
sway makemigrations
```

### How do I apply migrations?

```bash
sway migrate
```

### How do I see migration status?

```bash
sway showmigrations
```

### How do I rollback a migration?

```bash
sway migrate 0001  # Rollback to migration 0001
```
