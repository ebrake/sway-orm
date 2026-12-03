"""Sway defers its database backend and migrations until code needs them.

Each scenario runs in a fresh interpreter, since the modules loaded by
the test session itself would hide what a cold import loads.
"""

import json
import subprocess
import sys
import textwrap

BACKEND = ("psycopg", "psycopg_pool", "sway.core._psycopg")
MIGRATIONS = ("sway.migrations.extract",)

MODELS = """
from sway import Field, Model

class Author(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str

    class Meta:
        is_table = True

class Book(Model):
    id: int | None = Field(default=None, db_pk=True)
    title: str
    author: Author

    class Meta:
        is_table = True
"""


def _loaded_after(code: str) -> set[str]:
    """Run code in a fresh interpreter and return which watched modules loaded."""
    watched = BACKEND + MIGRATIONS + ("asyncio",)
    script = textwrap.dedent(code) + textwrap.dedent(
        f"""
        import json as _json, sys as _sys
        print(_json.dumps([m for m in {watched!r} if m in _sys.modules]))
        """
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(json.loads(result.stdout.splitlines()[-1]))


def test_import_sway_loads_no_backend_or_migrations():
    loaded = _loaded_after("import sway")

    assert loaded.isdisjoint(BACKEND + MIGRATIONS + ("asyncio",))


def test_models_and_query_sql_load_no_backend_or_migrations():
    loaded = _loaded_after(
        MODELS
        + """
sql, params = Book.filter(title__startswith="A", author__name="x").sql()
assert "SELECT" in sql and params
"""
    )

    assert loaded.isdisjoint(BACKEND + MIGRATIONS + ("asyncio",))


def test_cli_import_loads_no_backend():
    loaded = _loaded_after("import sway.cli")

    assert loaded.isdisjoint(BACKEND)


def test_backend_loads_when_execution_is_reached():
    loaded = _loaded_after("import sway.core\nsway.core.execute")

    assert set(BACKEND) <= loaded
