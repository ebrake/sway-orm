"""Sway defers its database backend and migrations until code needs them.

Each scenario runs in a fresh interpreter, since the modules loaded by
the test session itself would hide what a cold import loads.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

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


def _run(code: str, *, lazy_all: bool = False, cwd: Path | None = None) -> str:
    """Run code in a fresh interpreter and return its last line of output."""
    flags = ["-X", "lazy_imports=all"] if lazy_all else []
    result = subprocess.run(
        [sys.executable, "-B", *flags, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=True,
        cwd=cwd,
    )
    return result.stdout.splitlines()[-1]


def _loaded_after(code: str) -> set[str]:
    """Run code in a fresh interpreter and return which watched modules loaded."""
    watched = BACKEND + MIGRATIONS + ("asyncio",)
    report = f"""
import json as _json, sys as _sys
print(_json.dumps([m for m in {watched!r} if m in _sys.modules]))
"""
    return set(json.loads(_run(textwrap.dedent(code) + report)))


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


def test_cli_registers_commands_under_lazy_imports_all():
    output = _run(
        """
        from sway.cli import app
        print(type(app).__name__, len(app.registered_commands), len(app.registered_groups))
        """,
        lazy_all=True,
    )

    assert output == "Typer 6 1"


def test_import_models_registers_reexported_models_under_lazy_imports_all(
    tmp_path: Path,
):
    package = tmp_path / "app_models"
    package.mkdir()
    (package / "__init__.py").write_text("from .user import User\n")
    (package / "user.py").write_text(
        textwrap.dedent(
            """
            from sway import Field, Model

            class User(Model):
                id: int | None = Field(default=None, db_pk=True)
                name: str

                class Meta:
                    is_table = True
            """
        )
    )

    output = _run(
        """
        from sway.migrations.config import import_models
        from sway.models.registry import registered_tables
        import_models(["app_models"])
        print(sorted(registered_tables()))
        """,
        lazy_all=True,
        cwd=tmp_path,
    )

    assert output == "['app_models.user.User']"


def test_models_and_query_sql_work_under_lazy_imports_all():
    output = _run(
        MODELS
        + """
sql, _ = Book.filter(author__name="x").sql()
print(sql.split()[0])
""",
        lazy_all=True,
    )

    assert output == "SELECT"
