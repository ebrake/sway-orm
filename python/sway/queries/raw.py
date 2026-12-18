"""Raw SQL execution with automatic connection resolution.

This module provides execute_raw() - a function for executing arbitrary SQL
while respecting the same connection resolution as model queries.

Connection Resolution:
    1. Explicit client parameter (AsyncDatabase or AsyncTransaction)
    2. Active transaction (if inside atomic())
    3. Named connection (using="alias")
    4. Default connection ("default")

Example:
    from sway import execute_raw

    # Simple query (uses default connection)
    users = await execute_raw("SELECT * FROM users WHERE age > $1", [18])

    # Inside transaction - automatically uses same transaction
    async with transaction.atomic():
        await User.create(name="Alice")
        await execute_raw("INSERT INTO audit_log VALUES ($1, $2)", [1, "created"])

    # Specific connection
    stats = await execute_raw("SELECT ...", using="analytics")

    # Rows as models
    users = await execute_raw("SELECT * FROM users WHERE age > $1", [18], model=User)
"""

from functools import lru_cache
from typing import TYPE_CHECKING, Any, overload

from pydantic import BaseModel, TypeAdapter

from sway.core.column_types import raw_param_types
from sway.models.db_schema import _validate_loaded_rows
from sway.models.registry import ensure_finalized
from sway.models.utils import _LoadedFieldsSet
from sway.queries._result_set import (
    MsgpackResultSet,
    _remap_columns,
    fetch_msgpack_result,
    project_rows,
)
from sway.queries.base import _resolve_execution_client
lazy from sway.models.base import Model

if TYPE_CHECKING:
    from sway.queries.base import SupportsExecute


@overload
async def execute_raw(
    sql: str,
    params: list[Any] | None = None,
    *,
    model: None = None,
    using: str | None = None,
    client: SupportsExecute | None = None,
) -> list[dict[str, Any]]: ...


@overload
async def execute_raw[M: BaseModel](
    sql: str,
    params: list[Any] | None = None,
    *,
    model: type[M],
    using: str | None = None,
    client: SupportsExecute | None = None,
) -> list[M]: ...


async def execute_raw(
    sql: str,
    params: list[Any] | None = None,
    *,
    model: type[BaseModel] | None = None,
    using: str | None = None,
    client: SupportsExecute | None = None,
) -> list[Any]:
    """
    Execute raw SQL query.

    Uses the same connection resolution as model queries:
    - Active transaction (if inside atomic())
    - Named connection (using="alias")
    - Default connection

    Args:
        sql: SQL with PostgreSQL placeholders ($1, $2, ...)
        params: Query parameters (use these to prevent SQL injection!).
            A list or tuple binds as one PostgreSQL array of its elements'
            type (``int`` as ``bigint[]``, ``str`` as ``text[]``, ``UUID``
            as ``uuid[]``, ...), so compare with ``col = ANY($1)`` and no
            cast. A dict, or a list that cannot form one array, binds as
            ``jsonb``; pass ``json.dumps(...)`` for a list meant as JSON.
        model: A Pydantic model to validate each row as, by column name.
            Values reach it with their native types (``timedelta``,
            ``datetime``, ``Decimal``, ``UUID``, ...). For a Sway table
            model, columns map to fields through ``db_column``, and a row
            that lacks some of the model's columns loads it as ``.only()``
            does, so ``save()`` writes only the columns the row held.
        using: Connection alias (default: "default")
        client: Explicit client (AsyncDatabase or AsyncTransaction)

    Returns:
        List of dicts for SELECT queries, or of ``model`` instances.
        Empty list for INSERT/UPDATE/DELETE without RETURNING.

    Raises:
        RuntimeError: If no connection is available.
        ManagerError: If both 'using' and 'client' are provided.
        ValueError: If the decoded response has an invalid result envelope.
            The SQL statement may already have executed.
        pydantic.ValidationError: If a row does not validate as ``model``.
            The SQL statement has already executed.

    Example:
        # Simple SELECT
        users = await execute_raw("SELECT * FROM users WHERE age > $1", [18])

        # Inside transaction (automatically uses same tx)
        async with transaction.atomic():
            await User.create(name="Alice")
            await execute_raw(
                "INSERT INTO audit_log (user_id, action) VALUES ($1, $2)",
                [1, "created"]
            )

        # PostgreSQL-specific features
        results = await execute_raw(
            "SELECT * FROM products WHERE metadata @> $1::jsonb",
            ['{"featured": true}']
        )

        # A list binds as one typed array
        orders = await execute_raw(
            "SELECT * FROM orders WHERE customer_id = ANY($1)",
            [customer_ids]
        )

        # Different connection
        stats = await execute_raw("SELECT ...", using="analytics")

    Warning:
        Always use parameterized queries! Never interpolate user input:

        # GOOD
        await execute_raw("SELECT * FROM users WHERE email = $1", [email])

        # BAD - SQL injection risk!
        await execute_raw(f"SELECT * FROM users WHERE email = '{email}'")
    """
    if model is not None and issubclass(model, Model):
        ensure_finalized(model)
    execution_client = await _resolve_execution_client(using, client)

    ir: dict[str, Any] = {
        "proto": 1,
        "op": "raw",
        "table": "",
        "sql": sql,
        "params": params or [],
    }
    if params and (param_types := raw_param_types(params)) is not None:
        ir["param_types"] = param_types

    if model is not None:
        # Kinds let the result restore values to their native types.
        ir["result_kinds"] = True
    # Always through `execute`: `execute_rows` only promises SELECT rows, and
    # raw SQL may write.
    result = await fetch_msgpack_result(execution_client, ir, strict_raw=True)
    if model is None:
        return result.dicts(result.columns)
    return _validate_rows(model, result)


def _validate_rows(model: type[BaseModel], result: MsgpackResultSet) -> list[Any]:
    if not issubclass(model, Model):
        return _rows_adapter(model).validate_python(result.dicts(result.columns))
    rows, projected_fields = project_rows(result, model, result.columns)
    # A row that lacks some of the model's columns loads it as `.only()` does.
    columns = model.model_fields.keys() - model._db_meta.virtual_fields
    if result.legacy_rows is None:
        partial = not columns <= set(_remap_columns(result.columns, model))
    else:
        # Legacy dict rows keep their column names, and can differ in keys.
        if rmap := model._db_meta.reverse_column_map:
            rows = [{rmap.get(k, k): v for k, v in row.items()} for row in rows]
        partial = any(not columns <= row.keys() for row in rows)
    return _validate_loaded_rows(
        model,
        rows,
        projected_fields=projected_fields,
        loaded=_LoadedFieldsSet if partial else None,
    )


@lru_cache(maxsize=128)
def _rows_adapter(model: Any) -> TypeAdapter[list[Any]]:
    return TypeAdapter(list[model])  # pyright: ignore[reportInvalidTypeForm]


__all__ = ["execute_raw"]
