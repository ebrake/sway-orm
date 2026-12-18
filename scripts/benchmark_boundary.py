"""Compare row validation and UUID query compilation on a release build.

Run with a disposable PostgreSQL container via testcontainers. See
docs/advanced/boundary-benchmarks.md for the build and measurement protocol.
"""

import argparse
import asyncio
from datetime import datetime
from decimal import Decimal
from importlib import import_module
from statistics import median
from time import perf_counter_ns
from typing import Any, cast
from uuid import UUID

import psycopg
from psycopg.rows import AsyncRowFactory, class_row, dict_row, tuple_row
from pydantic import BaseModel, TypeAdapter

from sway import Field, Model
from sway._msgpack import msgpack
from sway.core import wrapper
from sway.core._psycopg import _bind, _columnar
from sway.models.db_schema import _validate_loaded_rows
from sway.queries._result_set import PostgresResultSet, project_rows


class Record(BaseModel):
    id: int
    token: UUID
    amount: Decimal
    stamp: datetime


class TableRow(Model):
    id: int = Field(db_pk=True)
    token: UUID
    amount: Decimal
    stamp: datetime

    class Meta:
        is_table = True
        table_name = "boundary_rows"


def balanced(names, trial):
    # Every method gets each position once per full rotation.
    offset = trial % len(names)
    return names[offset:] + names[:offset]


async def measure_rows(connection, size, trials):
    query = TableRow.order_by("id").limit(size)
    ir = query._build_ir(for_models=True, result_kinds=True)
    sql, tagged, metadata = wrapper.prepare_postgres(msgpack.packb(ir))
    params = [_bind(*pair) for pair in tagged]
    adapter = TypeAdapter(list[Record])
    factories: dict[str, AsyncRowFactory[Any]] = {
        "Sway tuples": tuple_row,
        "Sway dict": dict_row,
        "Pydantic list": dict_row,
        "Pydantic class": class_row(Record),
    }

    async def read(method):
        async with psycopg.AsyncRawCursor(
            connection, row_factory=factories[method]
        ) as cursor:
            await cursor.execute(sql, params or None)
            rows = await cursor.fetchall()
            if method == "Pydantic class":
                return rows
            if method == "Pydantic list":
                return adapter.validate_python(rows)
            if method == "Sway tuples":
                result = PostgresResultSet(
                    _columnar(cursor, rows, metadata, typed=True, native=True)
                )
                mapped, fields = project_rows(result, TableRow, result.columns)
            else:
                mapped = cast(list[dict[str, Any]], rows)
                fields = set(TableRow.model_fields)
            return _validate_loaded_rows(TableRow, mapped, projected_fields=fields)

    samples = {name: [] for name in factories}
    for trial in range(-1, trials):
        for name in balanced(list(factories), trial):
            start = perf_counter_ns()
            rows = await read(name)
            elapsed = perf_counter_ns() - start
            assert len(rows) == size
            for i in (0, size // 2, size - 1):
                row = rows[i]
                assert type(row) is (TableRow if name.startswith("Sway") else Record)
                assert row.id == i + 1 and row.token == UUID(int=row.id)
                assert row.amount == Decimal(row.id) / 10
                assert row.stamp == datetime(2026, 1, 1)
            del rows
            if trial >= 0:
                samples[name].append(elapsed / 1e6)
    for name, times in samples.items():
        print(f"rows {size:6} {name:18} {median(times):9.3f} ms")


def fixture(values):
    return {
        "proto": 1,
        "op": "select",
        "table": "boundary_rows",
        "cols": ["id"],
        "column_types": {"token": {"kind": "uuid"}},
        "filter_tree": {
            "type": "condition",
            "field": "token",
            "operator": "IN",
            "value": values,
        },
    }


def bind(compiled):
    statement, tagged, metadata = compiled
    return statement, [_bind(*pair) for pair in tagged], metadata


def measure_compiler(size, trials):
    prepare = getattr(import_module("sway._sway_core"), "_prepare_fixture", None)
    if prepare is None:
        raise RuntimeError("Rebuild with the bench-boundary Cargo feature")
    values = [UUID(int=i + 1) for i in range(size)]
    adapter = TypeAdapter(dict[str, Any])

    def packed():
        ir = fixture([str(value) for value in values])
        return bind(wrapper.prepare_postgres(msgpack.packb(ir)))

    def direct():
        return bind(prepare(fixture([str(value) for value in values])))

    def pydantic_json():
        return bind(prepare(adapter.dump_json(fixture(values))))

    def separate():
        # A nonempty UUID IN emits one array bind for every size here.
        # Compile a representative value, then retain the original UUID list.
        statement, _, metadata = wrapper.prepare_postgres(
            msgpack.packb(fixture([str(values[0])]))
        )
        return statement, [values], metadata

    methods = {
        "MessagePack": packed,
        "Direct PyO3": direct,
        "Pydantic JSON": pydantic_json,
        "Separate binds": separate,
    }
    expected = packed()
    assert expected[1] == [values]
    samples = {name: [] for name in methods}
    repeats = max(5, 3000 // size)
    for trial in range(-1, trials):
        for name in balanced(list(methods), trial):
            run = methods[name]
            assert run() == expected
            start = perf_counter_ns()
            for _ in range(repeats):
                run()
            elapsed = perf_counter_ns() - start
            if trial >= 0:
                samples[name].append(elapsed / repeats / 1000)
    for name, times in samples.items():
        print(f"UUIDs {size:5} {name:18} {median(times):9.3f} us")


async def measure_driver(trials):
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("postgres:18-alpine") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2:", "postgresql:")
        async with await psycopg.AsyncConnection.connect(url) as connection:
            await connection.execute(
                "CREATE TEMP TABLE boundary_rows AS "
                "SELECT i AS id, lpad(to_hex(i),32,'0')::uuid AS token, "
                "i / 10::numeric AS amount, timestamp '2026-01-01' AS stamp "
                "FROM generate_series(1,10000) i"
            )
            await connection.execute("ALTER TABLE boundary_rows ADD PRIMARY KEY (id)")
            for size in (1, 100, 10000):
                await measure_rows(connection, size, trials)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=12)
    parser.add_argument("--only", choices=("rows", "compiler"))
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("trials must be positive")
    if args.only != "rows":
        for count in (1, 100, 10000):
            measure_compiler(count, args.trials)
    if args.only != "compiler":
        asyncio.run(measure_driver(args.trials))
