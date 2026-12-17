"""Schema management. create/drop tables from registered models."""

import json
from typing import TYPE_CHECKING, Any

lazy from sway.core import migration_compute_diff, migration_to_sql
lazy from sway.migrations.extract import extract_current_schema
lazy from sway.migrations.utils import detect_dialect, with_extension_schema
lazy from sway.queries.raw import execute_raw

if TYPE_CHECKING:
    from sway.db.pool import AsyncDatabase


async def create_tables(
    database: AsyncDatabase, *, extension_schema: str | None = None
) -> None:
    """Create all tables for registered models.

    Generates dialect-aware DDL via sea-query and executes it.
    No migration files or tracking table needed.

    Args:
        database: Connected AsyncDatabase instance.
        extension_schema: Schema for required extensions that are missing.
            None uses the first schema in the search path.
    """
    dialect = detect_dialect(database.url)
    current = extract_current_schema(dialect=dialect)
    empty: dict[str, Any] = {"version": 1, "tables": {}}
    ops = json.loads(migration_compute_diff(json.dumps(empty), json.dumps(current)))
    ops = [with_extension_schema(op, extension_schema) for op in ops]
    statements = migration_to_sql(json.dumps(ops), dialect)
    if any(table.get("hypertable") for table in current["tables"].values()):
        # Imported at call time, not as a lazy module import: tests replace
        # sway.db.transaction.AsyncTransaction and expect this call to see it.
        from sway.db.transaction import AsyncTransaction

        async with AsyncTransaction(database) as tx:
            for sql in statements:
                await execute_raw(sql, client=tx)
        return
    for sql in statements:
        await execute_raw(sql, client=database)


async def drop_tables(database: AsyncDatabase) -> None:
    """Drop all tables for registered models.

    Handles FK constraints per dialect.

    Args:
        database: Connected AsyncDatabase instance.
    """
    dialect = detect_dialect(database.url)
    current = extract_current_schema(dialect=dialect)
    table_names = list(current.get("tables", {}).keys())

    if not table_names:
        return

    tables = ", ".join('"' + name.replace('"', '""') + '"' for name in table_names)
    await execute_raw(f"DROP TABLE IF EXISTS {tables} CASCADE", client=database)
