"""Sway CLI - Database migration and management tool."""

# Import command modules to register them with the app (side-effect: registers commands)
from sway.cli import codegen, config, migrations  # noqa: F401
from sway.cli.app import app

__all__ = ["app"]
