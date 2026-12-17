"""Apply or reverse migrations on a single locked PostgreSQL session."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, LiteralString, cast

from sway.db.registry import get_connection as _get_connection_async
from sway.migrations.context import MigrationContext
from sway.migrations.replay import (
    SchemaState,
    _apply_module_ops,
    _get_migration_dependency,
    _historical_names,
)
from sway.migrations.tracker import (
    CREATE_HISTORY,
    _resolve_validated_history,
    _validated_modules,
    get_migration_files,
)
from sway.migrations.utils import load_migration_module
lazy from sway.core._psycopg import _database_errors, _pool

if TYPE_CHECKING:
    from psycopg import AsyncConnection

MIGRATION_LOCK_KEY = 0x4F587944
_LOCK_POLL_INTERVAL = 0.5


async def _write_history(
    connection: AsyncConnection[Any], name: str, *, reverse: bool
) -> None:
    if reverse:
        await connection.execute("DELETE FROM sway_migrations WHERE name = %s", (name,))
    else:
        await connection.execute(
            "INSERT INTO sway_migrations (name, applied_at) VALUES (%s, NOW())", (name,)
        )


@asynccontextmanager
async def _locked_history(
    db_alias: str, files: list[Path]
) -> AsyncGenerator[tuple[AsyncConnection[Any], list[str]]]:
    """Serialize planning and execution, even on a single-connection pool."""
    modules = _validated_modules(files)
    db = await _get_connection_async(db_alias)
    with _database_errors():
        async with _pool(db.name).pool.connection() as connection:
            try:
                # Blocking here holds a snapshot that CREATE INDEX CONCURRENTLY waits on.
                while True:
                    result = await connection.execute(
                        "SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_KEY,)
                    )
                    row = await result.fetchone()
                    if row and row[0]:
                        break
                    await asyncio.sleep(_LOCK_POLL_INTERVAL)
                try:
                    # Even first-time creation must wait for the previous writer.
                    await connection.execute(cast(LiteralString, CREATE_HISTORY))
                    rows = await connection.execute(
                        "SELECT name FROM sway_migrations ORDER BY id"
                    )
                    names = [row[0] for row in await rows.fetchall()]
                    history, obsolete = _resolve_validated_history(modules, names)
                    if obsolete:
                        async with connection.transaction():
                            for baseline, replaced in obsolete.items():
                                # Keep the earliest row's id and timestamp even
                                # if someone already faked the baseline later.
                                group = set(replaced) | {baseline}
                                first = next(n for n in names if n in group)
                                await connection.execute(
                                    "DELETE FROM sway_migrations WHERE name = ANY(%s)",
                                    (list(group - {first}),),
                                )
                                if first != baseline:
                                    await connection.execute(
                                        "UPDATE sway_migrations SET name = %s WHERE name = %s",
                                        (baseline, first),
                                    )
                    yield connection, history
                finally:
                    await connection.execute(
                        "SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,)
                    )
            except BaseException:
                # Cancellation may interrupt acquisition or release. Never give
                # the pool a session that could still own an advisory lock.
                await connection.close()
                raise


def _require_migration_module(filepath: Path) -> Any:
    """Load a migration module, raising on failure.

    Args:
        filepath: Path to migration file

    Returns:
        Loaded module

    Raises:
        ImportError: If module cannot be loaded
    """
    module = load_migration_module(filepath)
    if module is None:
        raise ImportError(f"Cannot load migration from {filepath}")
    return module


def replay_migrations_up_to(
    migrations_dir: str,
    target_migration: Path,
    include_target: bool = False,
) -> SchemaState:
    """Replay migrations up to (but not including) target to get schema state.

    Args:
        migrations_dir: Path to migrations directory
        target_migration: Target migration path
        include_target: If True, include target migration in replay

    Returns:
        SchemaState after replaying migrations
    """
    state = SchemaState()
    migration_files = get_migration_files(migrations_dir)

    for filepath in migration_files:
        # Stop before target (or at target if include_target is False)
        if filepath == target_migration and not include_target:
            break

        module = _require_migration_module(filepath)

        if hasattr(module, "upgrade"):
            ctx = MigrationContext(mode="collect")
            module.upgrade(ctx)

            _apply_module_ops(state, filepath, ctx.get_collected_operations())

        # Stop after target if include_target is True
        if filepath == target_migration and include_target:
            break

    return state


def _target_index(files: list[Path], target: str) -> int:
    """Return the desired end of the migration prefix (exclusive)."""
    if target.lower() == "zero":
        return 0
    return _migration_index(files, target) + 1


def _migration_index(files: list[Path], target: str) -> int:
    """Find an exact stem or a unique underscore-delimited prefix."""
    matches = []
    for index, path in enumerate(files):
        if path.stem == target:
            return index
        if path.stem.startswith(target + "_"):
            matches.append(index)
    if len(matches) != 1:
        reason = "ambiguous" if matches else "not found"
        raise ValueError(f"Target migration '{target}' {reason}")
    return matches[0]


def _check_migration_dependency(
    name: str, module: Any, applied: set[str], aliases: dict[str, str]
) -> None:
    dependency = _get_migration_dependency(module)
    if dependency is not None and aliases.get(dependency, dependency) not in applied:
        raise RuntimeError(
            f"Migration '{name}' depends on '{dependency}' which has not been applied yet."
        )


def _check_rollback_dependency(
    selected: set[str],
    modules: dict[str, Any],
    applied: set[str],
    aliases: dict[str, str],
) -> None:
    for name in applied - selected:
        dependency = _get_migration_dependency(modules.get(name))
        if dependency is None:
            continue
        dependency = aliases.get(dependency, dependency)
        if dependency in selected:
            raise RuntimeError(
                f"Cannot roll back '{dependency}': migration '{name}' depends on it."
            )


async def _execute_plan(
    connection: AsyncConnection[Any],
    files: list[Path],
    applied: list[str],
    names: list[str],
    *,
    reverse: bool,
    fake: bool,
    extension_schema: str | None,
) -> list[str]:
    if not names:
        return []
    paths = {path.stem: path for path in files}
    known = set(applied)
    selected = set(names)
    modules = {name: _require_migration_module(path) for name, path in paths.items()}
    aliases = {
        old: name for name in applied for old in _historical_names(modules.get(name))
    }
    if reverse:
        for name in names:
            if name not in paths:
                raise FileNotFoundError(f"Migration file not found: {name}.py")
            if name not in known:
                raise ValueError(f"Migration '{name}' is not applied")
        _check_rollback_dependency(selected, modules, known, aliases)

    # Reconstruct the installed schema once, then advance it with each
    # upgrade/downgrade. In particular, zero doesn't replay every prefix.
    state = SchemaState()
    if not fake:
        for name in applied:
            if name not in modules:
                continue
            ctx = MigrationContext(mode="collect")
            modules[name].upgrade(ctx)
            _apply_module_ops(state, paths[name], ctx.get_collected_operations())

    for name in names:
        module = modules[name]
        if not reverse:
            _check_migration_dependency(name, module, known, aliases)
        ctx = MigrationContext(
            mode="execute", schema_state=state, extension_schema=extension_schema
        )
        if not fake:
            operation = "downgrade" if reverse else "upgrade"
            if not hasattr(module, operation):
                raise RuntimeError(f"Migration {name} missing {operation}() function")
            getattr(module, operation)(ctx)
            state.finish_migration(paths[name].name)

        async def write_history(migration: str = name) -> None:
            await _write_history(connection, migration, reverse=reverse)

        await ctx._execute_collected_sql(
            connection,
            write_history,
            atomic=fake or getattr(module, "atomic", True) is not False,
        )
        if not reverse:
            known.add(name)
            aliases.update(dict.fromkeys(_historical_names(module), name))
    return names


async def migrate_to(
    migrations_dir: str,
    db_alias: str,
    target: str | None,
    fake: bool,
    extension_schema: str | None,
    *,
    forward_only: bool = False,
) -> tuple[str, list[str]]:
    """Choose the direction and exact files after reading the locked history."""
    files = get_migration_files(migrations_dir)
    stop = len(files) if target is None else _target_index(files, target)
    async with _locked_history(db_alias, files) as (connection, applied):
        known = set(applied)
        pending = [p.stem for p in files[:stop] if p.stem not in known]
        later = {p.stem for p in files[stop:]}
        reverse = not forward_only and bool(known & later)
        if reverse and pending:
            raise ValueError(
                "Target requires both applying and reversing migrations. Resolve the history gaps first."
            )
        if target is not None and not forward_only and stop == 0:
            reverse = True
            names = applied[::-1]
        elif reverse:
            names = [name for name in reversed(applied) if name in later]
        else:
            names = pending

        changed = await _execute_plan(
            connection,
            files,
            applied,
            names,
            reverse=reverse,
            fake=fake,
            extension_schema=extension_schema,
        )
        return ("rollback" if reverse else "apply"), changed


async def apply_migrations(
    migrations_dir: str = "migrations",
    db_alias: str = "default",
    target: str | None = None,
    fake: bool = False,
    extension_schema: str | None = None,
) -> list[str]:
    """Apply pending migrations up to the target, never rolling back."""
    _, changed = await migrate_to(
        migrations_dir, db_alias, target, fake, extension_schema, forward_only=True
    )
    return changed


async def rollback_migration(
    migration_name: str,
    migrations_dir: str = "migrations",
    db_alias: str = "default",
    fake: bool = False,
    extension_schema: str | None = None,
) -> None:
    """Reverse one applied migration after checking for dependent migrations."""
    files = get_migration_files(migrations_dir)
    async with _locked_history(db_alias, files) as (connection, applied):
        await _execute_plan(
            connection,
            files,
            applied,
            [migration_name],
            reverse=True,
            fake=fake,
            extension_schema=extension_schema,
        )


async def rollback_migrations(
    steps: int = 1,
    migrations_dir: str = "migrations",
    db_alias: str = "default",
    fake: bool = False,
    extension_schema: str | None = None,
) -> list[str]:
    """Reverse the last N applied migrations in reverse application order."""
    if steps < 0:
        raise ValueError("steps must be non-negative")
    if steps == 0:
        return []
    files = get_migration_files(migrations_dir)
    async with _locked_history(db_alias, files) as (connection, applied):
        return await _execute_plan(
            connection,
            files,
            applied,
            applied[-steps:][::-1],
            reverse=True,
            fake=fake,
            extension_schema=extension_schema,
        )


__all__ = [
    "apply_migrations",
    "rollback_migration",
    "rollback_migrations",
]
