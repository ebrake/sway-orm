"""Sway CLI - Database migration and management tool."""

import importlib

# Importing a command module registers its commands on the Typer app. Import
# them by name so registration also runs under ``-X lazy_imports=all``, which
# defers plain imports that nothing reads.
for _command_module in ("codegen", "config", "migrations"):
    importlib.import_module(f"sway.cli.{_command_module}")

# Bind ``app`` after the command modules: importing the ``sway.cli.app``
# submodule sets this package's ``app`` attribute to the submodule, which would
# replace an earlier lazy binding of the Typer app.
from sway.cli.app import app  # noqa: E402

__all__ = ["app"]
