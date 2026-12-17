"""Migration history tracking."""

from pathlib import Path
from typing import Any

from sway.core.ir import build_raw_sql_ir
from sway.db.registry import get_connection as _get_connection_async
from sway.migrations.replay import _historical_names, _topological_sort_migrations
from sway.migrations.utils import (
    detect_dialect,
    list_migration_files,
    load_migration_module,
    parse_query_result,
)

MIGRATIONS_TABLE = "sway_migrations"
CREATE_HISTORY = f"""
    CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (
        id SERIAL PRIMARY KEY,
        name VARCHAR(255) NOT NULL UNIQUE,
        applied_at TIMESTAMP NOT NULL
    )
    """


async def ensure_migrations_table(db_alias: str = "default") -> None:
    """Create migrations tracking table if it doesn't exist.

    Args:
        db_alias: Database connection alias
    """
    db_conn = await _get_connection_async(db_alias)

    detect_dialect(db_conn.url)

    # Execute using IR
    create_ir = build_raw_sql_ir(sql=CREATE_HISTORY)
    await db_conn.execute(create_ir)


async def get_applied_migrations(db_alias: str = "default") -> list[str]:
    """Get list of applied migration names.

    Args:
        db_alias: Database connection alias

    Returns:
        List of applied migration names (sorted by applied_at)
    """
    await ensure_migrations_table(db_alias)

    db_conn = await _get_connection_async(db_alias)

    # Query applied migrations
    query_sql = f"""
    SELECT name FROM {MIGRATIONS_TABLE}
    ORDER BY id ASC
    """

    query_ir = build_raw_sql_ir(sql=query_sql)
    result_bytes = await db_conn.execute(query_ir)
    rows = parse_query_result(result_bytes)
    return [row["name"] for row in rows if "name" in row]


async def record_migration(name: str, db_alias: str = "default") -> None:
    """Record that a migration has been applied.

    Args:
        name: Migration name (e.g., "0001_initial")
        db_alias: Database connection alias
    """
    await ensure_migrations_table(db_alias)

    db_conn = await _get_connection_async(db_alias)

    detect_dialect(db_conn.url)

    # Insert migration record with dialect-specific SQL
    insert_sql = f"""
    INSERT INTO {MIGRATIONS_TABLE} (name, applied_at)
    VALUES ($1, NOW())
    """
    params = [name]

    insert_ir = build_raw_sql_ir(
        sql=insert_sql,
        params=params,
    )
    await db_conn.execute(insert_ir)


async def remove_migration(name: str, db_alias: str = "default") -> None:
    """Remove a migration record (for rollback).

    Args:
        name: Migration name to remove
        db_alias: Database connection alias
    """
    db_conn = await _get_connection_async(db_alias)

    detect_dialect(db_conn.url)

    delete_sql = f"""
    DELETE FROM {MIGRATIONS_TABLE}
    WHERE name = $1
    """

    delete_ir = build_raw_sql_ir(sql=delete_sql, params=[name])
    await db_conn.execute(delete_ir)


def get_migration_files(migrations_dir: str = "migrations") -> list[Path]:
    """Get list of migration files sorted by number.

    Args:
        migrations_dir: Path to migrations directory

    Returns:
        List of migration file paths
    """
    return _topological_sort_migrations(list_migration_files(migrations_dir))


def _validated_modules(files: list[Path]) -> dict[Path, Any]:
    """Each historical name must belong to exactly one surviving baseline."""
    modules = {path: load_migration_module(path) for path in files}
    current = {path.stem for path in modules}
    owners: dict[str, Path] = {}
    for path, module in modules.items():
        historical = _historical_names(module)
        if reused := historical & current:
            files_to_rename = ", ".join(f"{name}.py" for name in sorted(reused))
            raise ValueError(
                f"Reused migration name in history replaced by {path.stem}. "
                f"Rename the new migration file(s): {files_to_rename}"
            )
        for name in historical:
            if name in owners:
                raise ValueError(
                    f"{owners[name].name} and {path.name} replace the same history. "
                    "Keep only one squash."
                )
            owners[name] = path
    return modules


def _resolve_history(
    files: list[Path], applied: list[str]
) -> tuple[list[str], dict[str, list[str]]]:
    return _resolve_validated_history(_validated_modules(files), applied)


def _resolve_validated_history(
    modules: dict[Path, Any], applied: list[str]
) -> tuple[list[str], dict[str, list[str]]]:
    """Map complete pre-squash histories to their replacement, in applied order.

    Return the obsolete names too, so a writer can reconcile them under lock.
    A partial history cannot safely run either the baseline or the remaining
    deleted files.
    """
    present = set(applied)
    obsolete: dict[str, list[str]] = {}
    for path, module in modules.items():
        replaces = set(getattr(module, "replaces", ()))
        if not replaces:
            continue
        covered = present.copy()
        for baseline, old_names in getattr(module, "replaced_squashes", {}).items():
            if covered.issuperset(old_names):
                covered.add(baseline)
        previous = _historical_names(module) & present
        if not previous:
            continue
        if path.stem not in present and not covered.issuperset(replaces):
            raise ValueError(
                f"Only part of the history replaced by {path.stem} was applied. "
                "Complete the original migrations before switching to the squash."
            )
        obsolete[path.stem] = sorted(previous)
    if not obsolete:
        return applied, {}
    replacement = {name: new for new, names in obsolete.items() for name in names}
    return list(dict.fromkeys(replacement.get(n, n) for n in applied)), obsolete


def get_pending_migrations(
    migrations_dir: str = "migrations",
    applied: list[str] | None = None,
) -> list[Path]:
    """Get list of pending (unapplied) migrations.

    Args:
        migrations_dir: Path to migrations directory
        applied: List of applied migration names (if None, will query database)

    Returns:
        List of pending migration file paths
    """
    all_migrations = get_migration_files(migrations_dir)
    history, _ = _resolve_history(all_migrations, applied or [])
    applied_set = set(history)

    pending = []
    for filepath in all_migrations:
        # Extract migration name (0001_initial.py -> 0001_initial)
        name = filepath.stem
        if name not in applied_set:
            pending.append(filepath)

    return pending


__all__ = [
    "ensure_migrations_table",
    "get_applied_migrations",
    "record_migration",
    "remove_migration",
    "get_migration_files",
    "get_pending_migrations",
]
