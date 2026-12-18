# Comparing driver rows and query encodings

Use a release build with the benchmark feature and Docker. The feature adds
a private compiler entry point for the UUID experiment. Default builds omit it.

```bash
source .venv/bin/activate
maturin develop --release -E dev --features bench-boundary
python scripts/benchmark_boundary.py --trials 12
```

Pass `--only rows` or `--only compiler` to run one experiment. Use a multiple
of four trials to balance execution order. Each method warms up once before
timing starts. The script checks that the outputs agree and prints medians.

## Reading rows

Each strategy executes the same precompiled SELECT on one Psycopg connection
to a disposable PostgreSQL 18 container. Timing includes the database round
trip, decoding, fetching and model construction. It excludes pool checkout
and SQL compilation. Every row has an integer, UUID, decimal and timestamp.

- **Sway tuples** uses the built-in projection and cached database validator.
- **Sway dict** uses Psycopg dictionary rows with the same database validator.
- **Pydantic list** passes dictionary rows into a cached
  `TypeAdapter(list[Record])`.
- **Pydantic class** uses Psycopg's `class_row(Record)`.

The plain Pydantic models have no persistence state. These simple columns
need no aliases, joins, partial field tracking or special conversions. A
speedup on this workload alone would be insufficient to replace Sway's
general model loading path.

## Compiling UUID filters

The compiler timings include building a small query dictionary, encoding it,
generating SQL in Rust and preparing Psycopg parameters. They exclude
database execution. Every iteration starts with a nonempty Python list of
UUID objects. The script checks the SQL, parameter values and result metadata
against the MessagePack implementation.

- **MessagePack** sends the query and all UUID strings through the normal compiler.
- **Direct PyO3** extracts this particular query shape from Python objects.
- **Pydantic JSON** uses a cached Pydantic serializer and Rust JSON decoding.
- **Separate binds** compiles a one-element filter and supplies the original
  UUID list as a single array parameter. This estimates the potential gain
  for this fixed SQL shape. It omits the cost of deciding when reuse is safe.

Only this specific nonempty UUID filter is covered. Empty lists, nulls, custom
serializers, fallback operators, mixed types and arbitrary expressions can
change the generated SQL or parameter types. The experiment does not handle
them.

## Sample results

These medians come from 12 trials on one macOS ARM64 machine with Python
3.15, a release build and PostgreSQL 18 in Docker. Timings on small reads
include local network and container scheduling variability.

| Rows | Sway tuples | Sway dict | Pydantic list | Pydantic class |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 0.672 ms | 0.620 ms | 0.583 ms | 0.558 ms |
| 100 | 1.129 ms | 1.059 ms | 1.028 ms | 1.086 ms |
| 10,000 | 13.219 ms | 15.589 ms | 15.774 ms | 19.497 ms |

Direct model construction was fastest on a single row. The existing Sway
tuple projection and batch validator had the lowest median for 10,000 rows.

| UUIDs | MessagePack | Direct PyO3 | Pydantic JSON | Separate binds |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 6.63 µs | 5.44 µs | 5.94 µs | 5.19 µs |
| 100 | 100.11 µs | 100.85 µs | 79.09 µs | 4.79 µs |
| 10,000 | 10,526.95 µs | 10,491.36 µs | 7,952.96 µs | 8.48 µs |

The largest saving came from avoiding repeated UUID conversion. The separate
binds column measures only the work of preparing a query with an existing
list. Psycopg still has to encode every UUID to send it to PostgreSQL.
The JSON experiment covers UUID strings and ordinary query keys. It does
not establish compatibility with binary values or expression extension tags.

## Comparing raw SQL across revisions

Build each checkout in release mode and pass both directories containing
the `sway` package to the comparison script.

```bash
python scripts/benchmark_raw.py /path/to/baseline/python /path/to/candidate/python
```

The script runs six alternating trials against one PostgreSQL 18 container.
Each worker uses a one-connection pool and discards the first call per case.
It reports the median of the per-worker medians for plain dictionaries and
Pydantic models. Negative percentages indicate lower latency.
