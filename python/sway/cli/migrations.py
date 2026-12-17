"""Migration commands (makemigrations, migrate, showmigrations, sqlmigrate)."""

import json
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any
lazy import asyncio

import typer

from sway.cli.app import (
    app,
    ensure_migrations_dir,
    init_databases,
    load_config_or_exit,
    require_databases,
)
lazy from sway.migrations.config import import_models
lazy from sway.migrations.replay import MigrationReplayError, SchemaState, _replay_state
lazy from sway.migrations.utils import list_migration_files


def _confirm_renames(
    state: SchemaState, current: dict[str, Any]
) -> list[dict[str, Any]]:
    """Prompt for each candidate. Replay confirmed changes before diffing FKs and indexes."""
    if sys.stdin is None or not sys.stdin.isatty():
        return []
    renames: list[dict[str, Any]] = []
    before = state.tables
    after = current["tables"]
    available = after.keys() - before.keys()
    for old in sorted(before.keys() - after.keys()):
        for new in sorted(available):
            if typer.confirm(f"Did you rename table {old} to {new}?", default=False):
                op = {"type": "rename_table", "old_name": old, "new_name": new}
                state.apply_operation(op)
                renames.append(op)
                available.remove(new)
                break

    before = state.tables
    for table in sorted(before.keys() & after.keys()):
        existing = {f["name"]: f for f in before[table]["fields"]}
        desired = {f["name"]: f for f in after[table]["fields"]}
        available = desired.keys() - existing.keys()
        for old in sorted(existing.keys() - desired.keys()):
            for new in sorted(available):
                if existing[old]["column_type"] != desired[new]["column_type"]:
                    continue
                if typer.confirm(
                    f"Did you rename {table}.{old} to {table}.{new}?", default=False
                ):
                    op = {
                        "type": "rename_column",
                        "table": table,
                        "old_name": old,
                        "new_name": new,
                    }
                    state.apply_operation(op)
                    renames.append(op)
                    available.remove(new)
                    break
    return renames


def _warn_destructive_changes(operations: list[dict[str, Any]]) -> None:
    for op in operations:
        kind = op["type"]
        if kind in ("drop_table", "drop_column"):
            target = (
                op["name"] if kind == "drop_table" else f"{op['table']}.{op['field']}"
            )
            typer.secho(
                f"WARNING: dropping {target} will delete its data. If this is a rename, "
                "use rename_table or rename_column before applying the migration.",
                fg=typer.colors.RED,
                bold=True,
                err=True,
            )
        if kind == "add_column":
            field = op["field"]
            if (
                not field["nullable"]
                and field.get("default") is None
                and not field.get("auto_increment")
            ):
                typer.secho(
                    f"WARNING: {op['table']}.{field['name']} is NOT NULL without a default. "
                    "For a populated table, add it as nullable, backfill existing rows, then set NOT NULL.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )


@app.command()
def makemigrations(
    name: str | None = typer.Option(None, help="Migration name"),
    dry_run: bool = typer.Option(
        False, help="Show what would be created without actually creating"
    ),
) -> None:
    """
    Create migration files by comparing current models with replayed migrations.

    Scans all Model subclasses, replays existing migrations,
    computes diff, and generates a new migration file if changes detected.
    """
    from sway.core import migration_compute_diff, migration_infer_name
    from sway.migrations import (
        extract_current_schema,
        generate_migration_file,
    )

    # Load config
    config = load_config_or_exit()

    typer.echo("📝 Creating migrations...")
    typer.echo()

    # Import models
    typer.echo("0️⃣  Loading models...")
    imported = import_models(config.models)
    if imported == 0:
        typer.secho("   ❌ No modules imported", fg=typer.colors.RED)
        raise typer.Exit(1)
    typer.echo(f"   ✅ Imported {imported} module(s)")

    # Step 1: Extract current schema from models
    typer.echo()
    typer.echo("1️⃣  Extracting schema from models...")
    try:
        current_schema = extract_current_schema(dialect=config.dialect)
        table_count = len(current_schema["tables"])
        tables = ", ".join(current_schema["tables"].keys())
        if table_count > 0:
            typer.echo(f"   ✅ Found {table_count} table(s): {tables}")
        else:
            typer.secho("   ⚠️  No tables found", fg=typer.colors.YELLOW)
            typer.echo("   Make sure your models have 'class Meta: is_table = True'")
    except Exception as e:
        typer.secho(f"   ❌ Error extracting schema: {e}", fg=typer.colors.RED)
        raise typer.Exit(1)

    # Step 2: Replay existing migrations
    typer.echo()
    typer.echo("2️⃣  Replaying existing migrations...")
    migrations_path = ensure_migrations_dir(config.migrations_dir, dry_run=dry_run)

    if not migrations_path.exists():
        state = SchemaState()
    else:
        try:
            state = _replay_state(config.migrations_dir)
            migration_count = len(list_migration_files(migrations_path))
            typer.echo(f"   ✅ Replayed {migration_count} migration(s)")
        except MigrationReplayError as e:
            typer.secho(f"❌ {e}", fg=typer.colors.RED)
            raise typer.Exit(1) from None
        except Exception as e:
            typer.secho(f"   ❌ Error replaying migrations: {e}", fg=typer.colors.RED)
            typer.echo("   Fix the broken migration(s) before running makemigrations.")
            raise typer.Exit(1)

    # Step 3: Compute diff
    typer.echo()
    typer.echo("3️⃣  Computing diff...")
    try:
        renames = _confirm_renames(state, current_schema)
        operations_json = migration_compute_diff(
            json.dumps(state.to_snapshot()), json.dumps(current_schema)
        )
        operations = renames + json.loads(operations_json)
        _warn_destructive_changes(operations)

        if not operations:
            typer.echo()
            typer.secho("   ✨ No changes detected", fg=typer.colors.GREEN)
            return

        typer.echo(f"   ✅ Found {len(operations)} operation(s):")
        for op in operations:
            op_type = op.get("type", "unknown")
            if op_type == "ensure_extension":
                typer.echo(f"      + extension {op['name']}")
            elif op_type == "remove_extension_requirement":
                typer.echo(
                    f"      - extension {op['name']} (requirement only; not dropped)"
                )
            elif op_type == "alter_primary_key":
                typer.echo(
                    f"      - {op_type} {op['table']} {op.get('old') or []} -> {op['new']}"
                )
            elif op_type == "drop_primary_key":
                typer.echo(f"      - {op_type} {op['table']} {op['old']}")
            elif op_type == "create_table":
                typer.echo(f"      - Create table: {op['table']['name']}")
            elif op_type in ("rename_table", "rename_column"):
                typer.echo(f"      - {op_type}: {op['old_name']} -> {op['new_name']}")
            elif op_type == "drop_table":
                typer.echo(f"      - Drop table: {op['name']}")
            elif op_type == "add_column":
                typer.echo(f"      - Add column: {op['table']}.{op['field']['name']}")
            elif op_type == "drop_column":
                typer.echo(f"      - Drop column: {op['table']}.{op['field']}")
            elif op_type == "convert_to_hypertable":
                typer.echo(
                    f"      - Convert {op['table']} to a hypertable on {op['time_column']}"
                )
            elif op_type == "set_hypertable_state":
                typer.echo(
                    f"      - Manual hypertable migration required for {op['table']}"
                )
            elif op_type == "alter_enum_type":
                typer.secho(
                    f"      - Manual enum change: {op['name']} "
                    f"{op['old_values']} -> {op['new_values']}",
                    fg=typer.colors.YELLOW,
                )
            else:
                typer.echo(f"      - {op_type}")

        if any(op.get("type") == "alter_enum_type" for op in operations):
            typer.secho(
                "   ⚠️  One or more enum types changed in a way that requires "
                "manual SQL. The migration file will include a ctx.require_manual(...) "
                "guard; replace it with ctx.execute(...) and keep ctx.alter_enum_type(...).",
                fg=typer.colors.YELLOW,
            )

    except Exception as e:
        typer.secho(f"   ❌ Error computing diff: {e}", fg=typer.colors.RED)
        raise typer.Exit(1)

    # Enum additions run outside the transaction that hypertable DDL requires.
    batches = [(operations, name)]
    if any(
        op["type"] == "convert_to_hypertable"
        or (op["type"] == "create_table" and op["table"].get("hypertable") is not None)
        for op in operations
    ):
        enum_additions = [op for op in operations if op["type"] == "add_enum_value"]
        if enum_additions:
            remaining = [op for op in operations if op["type"] != "add_enum_value"]
            batches = [(enum_additions, None), (remaining, name)]

    # Step 4: Generate migration files
    typer.echo()
    if dry_run:
        for batch, batch_name in batches:
            if len(batches) > 1 and batch_name is None:
                batch_name = migration_infer_name(json.dumps(batch))
            typer.secho(
                "   [DRY RUN] Would create migration file", fg=typer.colors.YELLOW
            )
            typer.echo(f"   Migration name: {batch_name or 'auto'}")
            typer.echo(f"   Operations: {len(batch)}")
    else:
        typer.echo("4️⃣  Generating migration file...")
        try:
            with ExitStack() as cleanup:
                written: list[Path] = []
                for batch, batch_name in batches:
                    filepath = generate_migration_file(
                        batch,
                        migrations_dir=config.migrations_dir,
                        name=batch_name,
                        depends_on=written[-1].stem if written else None,
                    )
                    cleanup.callback(filepath.unlink, missing_ok=True)
                    written.append(filepath)
                cleanup.pop_all()
            for filepath in written:
                typer.echo()
                typer.secho(
                    f"   ✅ Created: {filepath}", fg=typer.colors.GREEN, bold=True
                )
        except Exception as e:
            typer.secho(f"   ❌ Error generating migration: {e}", fg=typer.colors.RED)
            raise typer.Exit(1)

        # Step 5: Generate type stubs
        typer.echo()
        typer.echo("5️⃣  Generating type stubs...")
        try:
            from sway.codegen import generate_stubs_for_models, write_stubs
            from sway.models.registry import registered_tables

            models = list(registered_tables().values())
            if models:
                stub_mapping = generate_stubs_for_models(models)
                write_stubs(stub_mapping)
                typer.secho(
                    f"   ✅ Generated {len(stub_mapping)} stub file(s)",
                    fg=typer.colors.GREEN,
                )
            else:
                typer.echo("   ⚠️  No models to generate stubs for")
        except Exception as e:
            typer.secho(
                f"   ⚠️  Warning: Could not generate stubs: {e}",
                fg=typer.colors.YELLOW,
            )
            # Don't fail migration on stub generation errors


@app.command()
def migrate(
    target: str | None = typer.Argument(None, help="Target migration name (e.g. 0001)"),
    fake: bool = typer.Option(
        False, help="Mark migrations as applied without running SQL"
    ),
    db_alias: str = typer.Option("default", help="Database connection alias"),
) -> None:
    """
    Apply all pending migrations.

    Runs all migrations that haven't been applied yet.
    Specify migration name to migrate to a specific version.
    """
    from sway.migrations.executor import migrate_to

    # Load config
    config = load_config_or_exit()
    require_databases(config, db_alias)

    typer.echo("⏳ Applying migrations...")
    typer.echo()

    if fake:
        typer.secho(
            "⚠️  [FAKE MODE] Marking migrations as applied without executing SQL",
            fg=typer.colors.YELLOW,
        )
        typer.echo()

    async def run_migrate() -> tuple[str, list[str]]:
        await init_databases({db_alias: config.databases[db_alias]})
        return await migrate_to(
            config.migrations_dir, db_alias, target, fake, config.extension_schema
        )

    try:
        result = asyncio.run(run_migrate())
        action, migrations = result
        if not migrations:
            message = (
                "No migrations to roll back"
                if action == "rollback"
                else "No pending migrations"
            )
            typer.secho(f"✨ {message}", fg=typer.colors.GREEN)

        if migrations:
            typer.echo()
            if action == "rollback":
                typer.secho(
                    f"✅ Rolled back {len(migrations)} migration(s)",
                    fg=typer.colors.GREEN,
                    bold=True,
                )
            else:
                typer.secho(
                    f"✅ Applied {len(migrations)} migration(s)",
                    fg=typer.colors.GREEN,
                    bold=True,
                )
            for name in migrations:
                typer.echo(f"   - {name}")

    except MigrationReplayError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from None
    except Exception as e:
        typer.secho(f"❌ Error applying migrations: {e}", fg=typer.colors.RED)
        raise typer.Exit(1)


@app.command()
def showmigrations(
    db_alias: str = typer.Option("default", help="Database connection alias"),
) -> None:
    """
    Show list of all migrations with their status (applied/pending).
    """
    from sway.migrations import get_applied_migrations, get_migration_files
    from sway.migrations.tracker import _resolve_history

    # Load config
    config = load_config_or_exit()
    require_databases(config, db_alias)

    typer.echo("📋 Migrations status:")
    typer.echo()

    async def run_show() -> list[str]:
        # Initialize database connection
        await init_databases({db_alias: config.databases[db_alias]})

        # Get applied migrations
        return await get_applied_migrations(db_alias)

    try:
        applied = asyncio.run(run_show())

        # Get all migration files
        all_migrations = get_migration_files(config.migrations_dir)
        history, _ = _resolve_history(all_migrations, applied)
        applied_set = set(history) & {file.stem for file in all_migrations}

        if not all_migrations:
            typer.secho("No migrations found", fg=typer.colors.YELLOW)
            return

        # Show status for each migration
        for migration_path in all_migrations:
            name = migration_path.stem
            if name in applied_set:
                typer.secho(f"  [✓] {name}", fg=typer.colors.GREEN)
            else:
                typer.echo(f"  [ ] {name}")

        typer.echo()
        typer.echo(f"Total: {len(all_migrations)} migration(s)")
        typer.echo(f"Applied: {len(applied_set)}")
        typer.echo(f"Pending: {len(all_migrations) - len(applied_set)}")

    except Exception as e:
        typer.secho(f"❌ Error reading migrations: {e}", fg=typer.colors.RED)
        raise typer.Exit(1)


@app.command()
def sqlmigrate(
    name: str,
) -> None:
    """
    Print the SQL for a specific migration.

    Args:
        name: Name of the migration file (e.g., 0001_initial)
    """
    from sway.core import migration_to_sql
    from sway.migrations.context import MigrationContext
    from sway.migrations.executor import _migration_index, replay_migrations_up_to
    from sway.migrations.utils import list_migration_files, load_migration_module

    # Load config
    config = load_config_or_exit()

    typer.echo(f"📝 SQL for migration: {name}")
    typer.echo()

    try:
        # Find migration file
        files = list_migration_files(config.migrations_dir)
        try:
            migration_path = files[_migration_index(files, name)]
        except ValueError as exc:
            typer.secho(f"❌ {exc}", fg=typer.colors.RED)
            raise typer.Exit(1) from None

        # Import migration module
        module = load_migration_module(migration_path)

        if module is None or not hasattr(module, "upgrade"):
            typer.secho("❌ Migration missing upgrade() function", fg=typer.colors.RED)
            raise typer.Exit(1)

        # Create context in collect mode to get operations
        ctx = MigrationContext(mode="collect", dialect=config.dialect)
        module.upgrade(ctx)

        operations = ctx.get_collected_operations()

        if not operations and not ctx.has_raw_sql:
            typer.echo("-- No operations (empty migration)")
            return

        from sway.migrations.replay import resolve_alter_column
        from sway.migrations.utils import normalize_op_fields, with_extension_schema

        resolved = []
        if any(
            op["type"]
            in (
                "alter_column",
                "drop_column",
                "alter_primary_key",
                "drop_primary_key",
                "convert_to_hypertable",
                "set_hypertable_state",
            )
            for op in operations
        ):
            state = replay_migrations_up_to(
                config.migrations_dir, migration_path, include_target=False
            )
            for op in operations:
                if op["type"] == "alter_column":
                    resolved.append(
                        resolve_alter_column(
                            state,
                            op["table"],
                            op["column"],
                            op.get("changes", {}),
                            op.get("key_columns"),
                        )
                    )
                elif op["type"] in (
                    "drop_column",
                    "alter_primary_key",
                    "drop_primary_key",
                ):
                    resolved.append(state.resolve_operation(op))
                else:
                    resolved.append(normalize_op_fields(op))
                state.apply_operation(op)
        else:
            resolved = [normalize_op_fields(op) for op in operations]

        # Convert operations to SQL
        resolved = [
            with_extension_schema(op, config.extension_schema) for op in resolved
        ]
        sql_statements: list[str] = []
        for index, operation in enumerate(resolved):
            sql_statements.extend(ctx._raw_sql.get(index, ()))
            sql_statements.extend(
                migration_to_sql(json.dumps([operation]), config.dialect)
            )
        sql_statements.extend(ctx._raw_sql.get(len(resolved), ()))

        # Print SQL
        typer.secho(f"-- Generated SQL ({config.dialect}):", fg=typer.colors.CYAN)
        typer.echo()
        for sql in sql_statements:
            typer.echo(sql)
            typer.echo()

        # Manual ops emit no SQL — surface them so the preview is not empty.
        for op in operations:
            if op.get("type") == "remove_extension_requirement":
                typer.echo(
                    f"-- remove extension requirement {op['name']} "
                    "(no SQL; extension remains installed)"
                )
                typer.echo()
            if op.get("type") == "set_hypertable_state":
                typer.echo(
                    f"-- Manual hypertable migration for {op['table']} (state update has no SQL)"
                )
            if op.get("type") == "alter_enum_type":
                typer.secho(
                    f"-- manual migration required: enum {op['name']} "
                    f"{op['old_values']} -> {op['new_values']} "
                    "(no automatic SQL; the migration file pairs this with "
                    "ctx.require_manual(...))",
                    fg=typer.colors.YELLOW,
                )
                typer.echo()

    except MigrationReplayError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from None
    except Exception as e:
        typer.secho(f"❌ Error generating SQL: {e}", fg=typer.colors.RED)
        raise typer.Exit(1)


# ── sway migrations <subcommand> ────────────────────────────────────────

migrations_app = typer.Typer(help="Migration maintenance commands")
app.add_typer(migrations_app, name="migrations")


@migrations_app.command("squash")
def squash(
    name: str = typer.Option(
        "squashed", help="Name suffix for the new initial migration"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
) -> None:
    """
    Squash the whole migration history into a single initial migration.

    Replays all migration files in memory, computes the final schema and
    replaces the history with one 0001_<name>_<suffix>.py in the current format.
    Old files are deleted (version control is your backup). Manual SQL
    (ctx.execute) is NOT carried over — affected files are listed.

    Run `sway migrate` to adopt a squash on a fully migrated database.
    """
    from sway.migrations.squash import squash_migrations

    config = load_config_or_exit()
    files = list_migration_files(config.migrations_dir)

    if not files:
        typer.secho(
            "Nothing to squash: no migration files found.", fg=typer.colors.YELLOW
        )
        raise typer.Exit(0)

    typer.echo(f"Will squash {len(files)} migration file(s) into one:")
    for f in files:
        typer.echo(f"  • {f.name}")
    typer.echo()

    if not yes and not typer.confirm(
        "Delete these files and write a new 0001 migration?"
    ):
        raise typer.Exit(0)

    try:
        result = squash_migrations(config.migrations_dir, name=name)
    except MigrationReplayError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from None
    except Exception as e:
        typer.secho(f"❌ Squash failed: {e}", fg=typer.colors.RED)
        raise typer.Exit(1) from None

    assert result.new_file is not None
    typer.secho(
        f"✅ Created {result.new_file.name} ({result.table_count} table(s)), "
        f"deleted {len(result.deleted_files)} file(s).",
        fg=typer.colors.GREEN,
    )

    if result.raw_sql_files:
        typer.echo()
        typer.secho(
            "⚠️  These files contained manual SQL (ctx.execute) that was NOT "
            "carried over — move it manually if still needed:",
            fg=typer.colors.YELLOW,
        )
        for fname in result.raw_sql_files:
            typer.echo(f"  • {fname}")

    typer.echo()
    typer.echo(
        "Run sway migrate to apply the baseline or adopt a fully applied history."
    )
