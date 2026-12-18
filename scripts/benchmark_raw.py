"""Compare execute_raw on two release builds with PYTHONPATH roots as arguments."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from uuid import UUID

from pydantic import BaseModel


class Row(BaseModel):
    id: int
    token: UUID
    price: Decimal
    stamp: datetime


async def measure(url):
    import sway
    from sway import execute_raw
    from sway.db import AsyncDatabase, PoolSettings

    assert Path(sway.__file__).resolve().parents[1] == Path(os.environ["PYTHONPATH"])
    timings = {}
    async with AsyncDatabase(
        url, settings=PoolSettings(min_connections=1, max_connections=1)
    ) as db:
        for size in (1, 100, 10000):
            sql = f"SELECT * FROM bench_raw ORDER BY id LIMIT {size}"
            for model in (None, Row):
                samples = []
                for _ in range(1 + (9 if size == 10000 else 51)):
                    start = perf_counter_ns()
                    rows = await execute_raw(sql, model=model, client=db)
                    samples.append((perf_counter_ns() - start) / 1e6)
                    assert len(rows) == size
                    if model is None:
                        assert isinstance(rows[-1], dict)
                        assert rows[-1]["token"] == str(UUID(int=size))
                        assert rows[-1]["price"] == str(Decimal(size).scaleb(-1))
                    else:
                        assert rows[-1] == Row(
                            id=size,
                            token=UUID(int=size),
                            price=Decimal(size) / 10,
                            stamp=datetime(2026, 1, 1),
                        )
                    del rows
                timings[f"{size} {'model' if model else 'dict'}"] = median(samples[1:])
    return timings


def compare():
    import psycopg
    from testcontainers.community.postgres import PostgresContainer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("trials must be positive")
    builds = [args.baseline.resolve(), args.candidate.resolve()]
    results = [{}, {}]
    with PostgresContainer("postgres:18-alpine") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2:", "postgresql:")
        with psycopg.connect(url) as conn:
            conn.execute(
                "CREATE TABLE bench_raw AS SELECT i AS id, "
                "lpad(to_hex(i),32,'0')::uuid AS token, "
                "(i / 10::numeric)::numeric(12,1) AS price, "
                "timestamp '2026-01-01' AS stamp FROM generate_series(1,10000) i"
            )
            conn.execute("ALTER TABLE bench_raw ADD PRIMARY KEY (id)")
            conn.execute("ANALYZE bench_raw")
        for trial in range(args.trials):
            for index in (1, 0) if trial % 2 else (0, 1):
                output = subprocess.check_output(
                    [sys.executable, __file__, "--worker"],
                    env=dict(os.environ, PYTHONPATH=str(builds[index])),
                    input=url,
                    text=True,
                )
                for workload, ms in json.loads(output).items():
                    results[index].setdefault(workload, []).append(ms)
    for workload in results[0]:
        before, after = (median(result[workload]) for result in results)
        print(
            f"{workload:12} {before:.3f} -> {after:.3f} ms ({after / before - 1:+.1%})"
        )


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        print(json.dumps(asyncio.run(measure(sys.stdin.read()))))
    else:
        compare()
