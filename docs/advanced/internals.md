# Internals

Sway's Python API builds queries and validates model data with Pydantic.
The Rust extension validates the query representation, compiles PostgreSQL SQL,
and computes schema diffs and migration DDL. Psycopg manages the PostgreSQL
connections and executes the compiled statements.

## Architecture Overview

```mermaid
flowchart LR
    API["Sway models and queries"] -->|"MessagePack query IR"| Compiler["Rust compiler via PyO3"]
    Compiler -->|"SQL, parameters, and result metadata"| Pool["Psycopg async pool"]
    API -->|"Native UUID lists by slot"| Pool
    Pool <-->|"SQL and rows"| DB["PostgreSQL 18+"]
    Pool -->|"Python rows"| Result["Projections and Pydantic models"]
```

## Where Sway uses MessagePack

| Boundary | What crosses it |
| --- | --- |
| Python to Rust | The query IR, including most filter values, raw SQL parameters and write payloads. Eligible UUID lists travel separately during execution. `.sql()` packs the full query. |
| Rust to Python | PyO3 returns a SQL string, tagged parameters and result metadata as Python objects. |
| Psycopg to PostgreSQL | The driver uses the PostgreSQL protocol. |
| Results to callers | Built-in model reads, `execute_raw()` and native mutations skip result packing. The byte-returning `execute()` interface still packs results for `fetch_msgpack()`, `count()`, `exists()`, terminal aggregates, migration tracking and compatibility with custom clients. |

Sway also uses a MessagePack extension for write expressions such as
`F("views") + 1`. It packs individual keys when a joined key is a list or
dictionary, or when a bulk insert needs to match returned keys to inputs.

## Rust Crates

### sway-codec

**Purpose**: Define and validate the IR (Intermediate Representation) protocol.

**Location**: `crates/sway-codec/src/lib.rs`

Key types (selected fields):

```rust
pub struct QueryIR {
    pub proto: u32,
    pub op: Operation,
    pub table: String,
    pub cols: Option<Vec<String>>,
    pub filter_tree: Option<FilterNode>,
    pub limit: Option<i64>,
    pub offset: Option<i64>,
    pub order_by: Option<Vec<(String, String)>>,
    pub values: Option<HashMap<String, rmpv::Value>>,
    pub column_types: Option<HashMap<String, ColumnTypeSpec>>,
    pub column_db_types: Option<HashMap<String, String>>,
    pub bind_types: Option<HashMap<String, ColumnTypeSpec>>,
    pub joins: Option<Vec<JoinSpec>>,
    pub aggregates: Option<Vec<Aggregate>>,
    pub annotations: Option<Vec<Annotation>>,
    pub group_by: Option<Vec<String>>,
    pub having: Option<FilterNode>,
    pub returning: Option<bool>,
    pub distinct: Option<bool>,
    // ... more fields (bulk_values, union_query, etc.)
}

pub enum Operation {
    Select,
    Insert,
    Update,
    Delete,
    Raw,
}

pub enum FilterNode {
    Condition(Filter),
    And { conditions: Vec<FilterNode> },
    Or { conditions: Vec<FilterNode> },
    Not { condition: Box<FilterNode> },
}

pub struct Filter {
    pub field: String,
    pub operator: String,
    pub value: rmpv::Value,
    pub column: Option<String>,
}
```

`ColumnTypeSpec` is a tagged type contract shared by binding, decoding, and
migrations. `column_db_types` retains verbatim SQL overrides for typed filter
casts. `bind_types` supplies binding-only hints for custom SQL types; explicit
`column_types` entries win, and hints never alter result decoding.

Scalar annotations use a typed `ScalarExpr` tree (column, literal, arithmetic,
function, and raw SQL nodes), decoded once at the core boundary. Literal type
hints are decoded leniently; invalid or absent hints become unknown. The SQL
compiler distinguishes real column specs from binding-only hints when typing
sibling literals. Annotation result types follow pass-through columns when
safe and otherwise use native decoding. The protocol number remains 1, so the
Python dependency requires core 0.3.1 or newer for scalar annotations.

### sway-sql

**Purpose**: Generate SQL from IR using sea-query.

**Location**: `crates/sway-sql/src/`

Modules: `builder/` (select, insert, update, delete, bulk), `filter/`, `aggregate/`, `utils/`, `error/`.

Key functions:

```rust
pub fn build_sql(ir: &QueryIR, dialect: Dialect) -> Result<(String, Vec<Value>)> {
    match ir.op {
        Operation::Select => build_select(ir, dialect),
        Operation::Insert => build_insert(ir, dialect),
        Operation::Update => build_update(ir, dialect),
        Operation::Delete => build_delete(ir, dialect),
        Operation::Raw => build_raw(ir, dialect),
    }
}

pub enum Dialect {
    Postgres,
}
```

### PostgreSQL execution

Sway's Python execution layer adapts the compiled parameters to Psycopg
types, then executes the SQL with PostgreSQL's native `$1` placeholders.
The result metadata controls how Sway returns projections and assembles
related rows. The built-in pool and transactions return decoded rows for
model queries and `execute_raw()`, including raw statements with `RETURNING`.
Raw SQL can write, so Sway never sends it through a custom client's SELECT-only
`execute_rows()` method. Such clients continue to return MessagePack via
`execute()`.

For SELECTs, each eligible UUID `__in` predicate in the WHERE tree gets a
numbered slot. This includes predicates nested under AND, OR and NOT. The
public IR and `.sql()` keep the full list. Execution sends the slot number
to Rust and keeps the original UUIDs in an immutable snapshot for the pool,
transactions, EXPLAIN and read retries. Rust checks the resolved column type
and emits `UuidArraySlot` in SQL parameter order alongside ordinary binds.
The adapter checks that each slot occurs exactly once and supplies the
corresponding list to Psycopg.

Only nonempty lists of exact `UUID` objects using the built-in serializer
qualify. A mixed or edited list keeps its serialized values even if another
predicate uses a slot. HAVING predicates, unions and writes keep the full
payload. If the installed compiler lacks the slot operator, Sway packs all
values as usual.

### sway-migrate

**Purpose**: Schema replay, diffing, and migration SQL generation.

**Location**: `crates/sway-migrate/src/`

Rust replay shares typed migration operations with diffing and SQL generation.
The Python `SchemaState` wrapper normalizes legacy operations and exposes
canonical snapshots through `tables` and `to_snapshot()`. State changes go
through `apply_operation()`, and field-level reads avoid serializing the whole
schema for each alteration. See [Schema Replay](../guide/migrations.md#schema-replay).

Key functions:

```rust
// Compute diff between two schema snapshots
pub fn compute_diff(old: &Snapshot, new: &Snapshot) -> Vec<MigrationOp>

// Migration struct with SQL generation
pub struct Migration {
    pub name: String,
    pub operations: Vec<MigrationOp>,
}

impl Migration {
    pub fn to_sql(&self, dialect: Dialect) -> Result<Vec<String>>
}
```

### sway-core-py

The PyO3 extension exposes the query compiler, migration functions, and
schema replay classes. The compiler returns SQL together with parameter
types, projection types, and join metadata. Python uses that metadata to
bind values and construct the result after Psycopg fetches the rows.

## Query Execution

```mermaid
sequenceDiagram
    participant App as Sway query API
    participant Rust as Rust SQL compiler
    participant Pool as Psycopg async pool
    participant DB as PostgreSQL
    App->>Rust: Query IR
    Rust-->>App: SQL, parameters, and result metadata
    App->>Pool: Execute with a pooled connection
    Pool->>DB: SQL and bound parameters
    DB-->>Pool: Result rows
    Pool-->>App: Python values
```

### IR Format Example

```python
# Python query
User.filter(age__gte=18, status="active").order_by("-created_at").limit(10)

# Generated IR (Python dict → MessagePack)
{
    "op": "select",
    "table": "users",
    "model": "myapp.models.User",
    "cols": ["id", "name", "email", "age", "status", "created_at"],
    "filter_tree": {
        "type": "and",
        "conditions": [
            {"type": "condition", "field": "age", "operator": "gte", "value": 18},
            {"type": "condition", "field": "status", "operator": "eq", "value": "active"}
        ]
    },
    "order_by": [["created_at", "desc"]],
    "limit": 10
}
```

## Connections and Transactions

Each named database owns a Psycopg `AsyncConnectionPool`. A transaction
checks out a connection for its lifetime, and nested `atomic()` blocks use
PostgreSQL savepoints on that connection. A notification subscription
uses a dedicated Psycopg connection so it doesn't consume an application
pool slot.

## Building from Source

```bash
# Build all crates
cargo build --release

# Build the Python package and extension from the repository root
make build-core

# Run Rust tests
cargo test --workspace

# Run with logging
RUST_LOG=debug cargo test
```

## Debugging

### Inspect Pool Events

```python
import logging

logging.basicConfig(level=logging.INFO)
logging.getLogger("psycopg.pool").setLevel(logging.DEBUG)
```

### Inspect IR

```python
query = User.filter(age__gte=18)
ir = query.to_ir()
from pprint import pprint
pprint(ir)
```

### Check SQL

```python
sql, params = query.sql(dialect="postgres")
print(sql)
print(params)
```

## Performance Considerations

Query time includes compilation, connection checkout, database execution,
result conversion, and model validation. Measure with the same SQL, pool
configuration, and output shape when comparing execution backends.
[Performance guide](performance.md)

## Contributing

### Adding a New Operation

1. Define IR in `sway-codec`:
   ```rust
   pub struct NewOperationIR { ... }
   ```

2. Add SQL generation in `sway-sql`:
   ```rust
   fn build_new_operation(ir: &NewOperationIR, dialect: Dialect) -> Result<...>
   ```

3. Include any new parameter and result metadata in the PyO3 compiler output.

4. Add Python wrapper in `python/sway/queries/`

5. Rebuild from the repository root:
   ```bash
   make build-core-dev
   ```

## Next Steps

- [Performance](performance.md) — Optimization techniques
- [Raw Queries](raw-queries.md) — Direct SQL execution
- [Connections](../guide/connections.md) — Connection configuration
