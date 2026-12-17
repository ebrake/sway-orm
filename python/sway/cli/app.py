"""Main CLI application and shared utilities."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import typer

lazy from sway.migrations.config import SwayConfig, load_config

# Main application
app = typer.Typer(
    name="sway",
    help="Sway ORM - Database migration and management tool",
    no_args_is_help=True,
)


def load_config_or_exit() -> SwayConfig:
    """Load config from sway_config.py or exit with error.

    Returns:
        SwayConfig instance
    """
    config = load_config()
    if config is None:
        typer.secho(
            "❌ No sway_config.py found",
            fg=typer.colors.RED,
        )
        typer.echo()
        typer.echo("Run 'sway init' to create configuration.")
        raise typer.Exit(1)

    if not config.models:
        typer.secho(
            "❌ No models configured in sway_config.py",
            fg=typer.colors.RED,
        )
        typer.echo()
        typer.echo("Add models to sway_config.py:")
        typer.secho('  MODELS = ["models", "app.models"]', fg=typer.colors.CYAN)
        raise typer.Exit(1)

    return config


def require_databases(config: SwayConfig, db_alias: str = "default") -> None:
    """Validate that databases are configured and alias exists.

    Args:
        config: SwayConfig instance
        db_alias: Database alias to check

    Raises:
        typer.Exit: If validation fails
    """
    if not config.databases:
        typer.secho(
            "❌ No databases configured in sway_config.py",
            fg=typer.colors.RED,
        )
        typer.echo()
        typer.echo("Add DATABASES to sway_config.py:")
        typer.secho(
            '  DATABASES = {"default": "postgresql://localhost/mydb"}',
            fg=typer.colors.CYAN,
        )
        raise typer.Exit(1)

    if db_alias not in config.databases:
        typer.secho(
            f"❌ Database '{db_alias}' not found in sway_config.py",
            fg=typer.colors.RED,
        )
        typer.echo()
        typer.echo(f"Available databases: {list(config.databases.keys())}")
        raise typer.Exit(1)


@asynccontextmanager
async def cli_database(url: str, *, name: str) -> AsyncGenerator[None]:
    """Own the command's pool without replacing an existing connection."""
    from sway.db import AsyncDatabase
    from sway.db.registry import unregister_connection

    database = AsyncDatabase(url, name=name)
    try:
        async with database:
            yield
    finally:
        unregister_connection(name)


def ensure_migrations_dir(migrations_dir: str | Path, dry_run: bool = False) -> Path:
    """Ensure migrations directory exists.

    Args:
        migrations_dir: Path to migrations directory
        dry_run: If True, don't actually create directory

    Returns:
        Path to migrations directory
    """
    path = Path(migrations_dir)
    if not path.exists():
        typer.echo(f"   📁 Creating migrations directory: {path.absolute()}")
        if not dry_run:
            path.mkdir(parents=True, exist_ok=True)
    return path
