"""Measure building and rendering large predicates without a database.

Run with PYTHONPATH=python and --baseline /path/to/baseline/python.
"""

import argparse
import json
import os
import resource
import subprocess
import sys
from pathlib import Path
from statistics import median
from time import perf_counter

import sway
from sway import Field, Model, Q


class Row(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True


def sample(size: int, chained: bool) -> tuple[float, float, float]:
    start = perf_counter()
    if chained:
        query = Row.filter(id__gte=0)
        for i in range(1, size):
            query = query.filter(id__gte=i)
    else:
        expr = Q(id=0)
        for i in range(1, size):
            expr |= Q(id=i)
        query = Row.filter(expr)
    built = perf_counter()
    sql, params = query.sql()
    end = perf_counter()
    assert sql and params == list(range(size))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return (
        1000 * (built - start),
        1000 * (end - built),
        rss / (1024**2 if sys.platform == "darwin" else 1024),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    paths = {
        "current": Path(sway.__file__).resolve().parents[1],
        "baseline": args.baseline,
    }
    if not (args.baseline / "sway").is_dir():
        parser.error("--baseline must contain the sway package")
    for kind in ("or", "chained"):
        for n in (10, 1000, 4096, 16384):
            results = {name: [] for name in paths}
            for trial in range(args.trials):
                for name in reversed(paths) if trial % 2 else paths:
                    env = dict(
                        os.environ,
                        PYTHONPATH=str(paths[name]),
                        SWAY_FILTER_SAMPLE=f"{kind} {n}",
                    )
                    raw = subprocess.check_output(
                        [sys.executable, __file__], env=env, text=True
                    )
                    results[name].append(json.loads(raw))
            for name, timings in results.items():
                build, render, rss = map(median, zip(*timings, strict=True))
                total = median(b + r for b, r, _ in timings)
                print(
                    f"{kind} {n} {name} build {build:.3f} ms render {render:.3f} ms total {total:.3f} ms peak {rss:.1f} MiB",
                    flush=True,
                )


if __name__ == "__main__":
    if case := os.environ.get("SWAY_FILTER_SAMPLE"):
        kind, n = case.split()
        sample(10, kind == "chained")
        print(json.dumps(sample(int(n), kind == "chained")))
    else:
        main()
