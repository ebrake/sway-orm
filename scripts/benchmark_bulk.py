"""Compare complete bulk operations against a second release build.

Run with PYTHONPATH=python and --baseline /path/to/baseline/python.
Each worker writes to its own temporary table on a disposable PostgreSQL
instance. For small batches report the median of 15 requests per worker
to reduce the effect of connection and statement warmup.
"""

import argparse
import asyncio
import json
import os
import resource
import subprocess
import sys
from pathlib import Path
from statistics import median
from time import perf_counter

import sway
from sway import Field, Model
from sway.db import AsyncDatabase
from sway.db.pool import PoolSettings
from sway.queries.raw import execute_raw


class BulkRow(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str
    score: int

    class Meta:
        is_table = True
        table_name = "bulk_rows"


async def measure(url: str, n: int) -> list[float]:
    async with AsyncDatabase(
        url, settings=PoolSettings(min_connections=1, max_connections=1)
    ) as db:
        await execute_raw(
            "CREATE TEMP TABLE bulk_rows (id bigserial PRIMARY KEY, name text, score bigint)",
            client=db,
        )
        inserts, updates = [], []
        for request in range(15 if n <= 1000 else 1):
            if request:
                await execute_raw("TRUNCATE bulk_rows RESTART IDENTITY", client=db)
            rows = [BulkRow(name=str(i), score=i) for i in range(n)]
            start = perf_counter()
            await BulkRow.bulk_create(rows, client=db)
            create_ms = (perf_counter() - start) * 1000
            assert all(row.id == index + 1 for index, row in enumerate(rows))
            for row in rows:
                row.score += 1
            start = perf_counter()
            affected = await BulkRow.bulk_update(rows, ["score", "name"], client=db)
            update_ms = (perf_counter() - start) * 1000
            assert affected == n
            assert await BulkRow.filter(score=n).count(client=db) == 1
            inserts.append(create_ms)
            updates.append(update_ms)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return [
        median(inserts),
        median(updates),
        peak / (1024**2 if sys.platform == "darwin" else 1024),
    ]


def main() -> None:
    from testcontainers.community.postgres import PostgresContainer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    paths = {
        "current": Path(sway.__file__).resolve().parents[1],
        "baseline": args.baseline,
    }
    if not all((path / "sway").is_dir() for path in paths.values()):
        parser.error("Expected paths to Python directories containing sway")
    with PostgresContainer("postgres:18-alpine") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2:", "postgresql:")
        for n in (100, 1000, 10000, 40000):
            samples = {name: [] for name in paths}
            for trial in range(args.trials):
                for name in reversed(paths) if trial % 2 else paths:
                    env = dict(
                        os.environ, PYTHONPATH=str(paths[name]), SWAY_BULK_SIZE=str(n)
                    )
                    result = subprocess.check_output(
                        [sys.executable, __file__], env=env, input=url, text=True
                    )
                    samples[name].append(json.loads(result))
            for name, results in samples.items():
                create, update, rss = map(median, zip(*results, strict=True))
                print(
                    f"{n} {name} create {create:.3f} ms update {update:.3f} ms peak {rss:.3f} MiB",
                    flush=True,
                )


if __name__ == "__main__":
    if size := os.getenv("SWAY_BULK_SIZE"):
        print(json.dumps(asyncio.run(measure(sys.stdin.read(), int(size)))))
    else:
        main()
