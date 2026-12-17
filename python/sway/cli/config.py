"""Configuration commands (init)."""

import typer

from sway.cli.app import app
from sway.migrations.config import load_config, save_config


@app.command()
def init() -> None:
    """
    Initialize Sway configuration.

    Interactively asks for configuration values and creates sway_config.py.
    """
    typer.echo("🔧 Initializing Sway configuration...")
    typer.echo()

    # Check if config already exists
    existing = load_config()
    if existing:
        typer.secho("Found existing sway_config.py:", fg=typer.colors.YELLOW)
        typer.echo(f"  MODELS = {existing.models}")
        typer.echo(f"  DIALECT = {existing.dialect}")
        typer.echo(f"  MIGRATIONS_DIR = {existing.migrations_dir}")
        # URLs can contain credentials in both userinfo and query parameters.
        masked = dict.fromkeys(existing.databases, "***")
        typer.echo(f"  DATABASES = {masked}")
        typer.echo(f"  EXTENSION_SCHEMA = {existing.extension_schema}")
        typer.echo()
        if not typer.confirm("Overwrite existing configuration?"):
            typer.echo("Aborted.")
            raise typer.Exit(0)
        typer.echo()

    # Ask for models
    typer.echo("📦 Models configuration")
    typer.echo("   Enter Python modules containing your Model classes.")
    typer.echo("   Examples: 'models', 'app.models', 'myapp.db.models'")
    typer.echo()

    models_input = typer.prompt(
        "   Models module(s)",
        default="models",
    )
    # Parse comma or space separated list
    models = [m.strip() for m in models_input.replace(",", " ").split() if m.strip()]

    typer.echo()

    dialect = "postgres"

    # Ask for database URL
    typer.echo("🔗 Database connection")
    default_url = typer.prompt(
        "   Database URL",
        default="postgresql://localhost/mydb",
        hide_input=True,
    )

    typer.echo()

    # Ask for migrations directory
    migrations_dir = typer.prompt(
        "📁 Migrations directory",
        default="migrations",
    )

    typer.echo()

    # Save config
    databases = {"default": default_url}
    save_config(
        models=models,
        dialect=dialect,
        migrations_dir=migrations_dir,
        databases=databases,
        # Not prompted for: an overwrite keeps the existing value.
        extension_schema=existing.extension_schema if existing else None,
    )

    typer.secho(
        "✅ Configuration saved to sway_config.py", fg=typer.colors.GREEN, bold=True
    )
    typer.echo()
    typer.echo("Next steps:")
    typer.echo("  1. Edit sway_config.py to adjust settings if needed")
    typer.echo("  2. Create your models in the specified module")
    typer.echo("  3. Run 'sway makemigrations' to generate migrations")
    typer.echo("  4. Run 'sway migrate' to apply migrations")
