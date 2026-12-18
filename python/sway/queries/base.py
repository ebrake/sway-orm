"""Shared utilities, protocols, and helpers for query builders.

This module provides common functionality used across all query types
(SELECT, INSERT, UPDATE, DELETE).

Protocol:
    SupportsExecute: Interface for objects that can execute queries.
        - AsyncDatabase implements this
        - AsyncTransaction implements this
        Any object with async execute(ir: dict) -> bytes works.

Type Variables:
    TQuery: TypeVar bound to Query for method chaining with correct return types.

Helper Functions:
    _model_key(model_class) -> str:
        Returns "{module}.{qualname}" for model identification.

    _resolve_registered_model(key, target_model=None) -> type[Model]:
        Resolve a class by exact key or a string by unambiguous name.

    _primary_key_meta(model_class) -> ColumnMeta:
        Get metadata for primary key field.

    _collect_model_columns(model_class) -> list[(field, column)]:
        Get all (field_name, db_column) pairs.

    _map_values_to_columns(model_class, values) -> dict:
        Convert field names to database column names in a dict.

    _field_columns(model_class) -> dict:
        Get the cached field-to-column renames.

    _serialize_column_values(values, columns, fallback) -> dict:
        Map field names and convert write values to IR objects.

    _resolve_execution_client(using, client) -> SupportsExecute:
        Resolve connection from using="alias" or client object.
        Checks active transaction first.

    _resolve_pool_name(using, client) -> str:
        Get pool name for schema/explain operations.

Caching:
    Used for efficient list[Model] validation in fetch_models().
"""

from collections.abc import Callable, Mapping
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeVar,
    cast,
    runtime_checkable,
)

from sway.core import wrapper as _core
from sway.core.types import _BUILTIN_TYPE_REGISTRY, TYPE_REGISTRY
from sway.db.pool import AsyncDatabase
from sway.db.registry import get_connection
from sway.db.transaction import (
    AsyncTransaction,
    AtomicTransactionContext,
    get_active_transaction,
)
from sway.exceptions import (
    CheckViolationError,
    ExclusionViolationError,
    FieldLookupError,
    ForeignKeyViolationError,
    IntegrityError,
    ManagerError,
    NotNullViolationError,
    UniqueViolationError,
)
from sway.models.metadata import ColumnMeta, db_column_for
from sway.models.registry import ensure_finalized, registered_tables
from sway.models.serializers import _get_virtual_fields

if TYPE_CHECKING:
    from sway.models.base import Model
    from sway.queries._result_set import ResultSet
    from sway.queries.select import Query


# Core exception → sway exception, most specific first (core classes form
# the same hierarchy, so IntegrityError must be checked last).
_CORE_ERROR_MAP: tuple[tuple[type[BaseException], type[IntegrityError]], ...] = (
    (_core.UniqueViolationError, UniqueViolationError),
    (_core.ForeignKeyViolationError, ForeignKeyViolationError),
    (_core.NotNullViolationError, NotNullViolationError),
    (_core.CheckViolationError, CheckViolationError),
    (_core.ExclusionViolationError, ExclusionViolationError),
    (_core.IntegrityError, IntegrityError),
)


def _translate_core_error(exc: BaseException) -> ManagerError | None:
    """Map backend exception types onto the public Sway hierarchy."""
    for core_cls, sway_cls in _CORE_ERROR_MAP:
        if isinstance(exc, core_cls):
            return sway_cls(str(exc))
    return None


def _model_key(model_class: type[Model]) -> str:
    """Return fully qualified identifier for a model."""
    return f"{model_class.__module__}.{model_class.__qualname__}"


@runtime_checkable
class SupportsExecute(Protocol):
    """Protocol for objects that can execute queries."""

    async def execute(self, ir: dict[str, Any]) -> bytes: ...


class SupportsExecuteRows(Protocol):
    """Optional capability for clients that deliver decoded SELECT rows.

    Native rows require `execute_rows` at the same or an earlier position than
    `execute` in the method resolution order and a class-bound `execute`.
    """

    async def execute_rows(self, ir: dict[str, Any]) -> ResultSet: ...


class SupportsExecuteInSavepoint(Protocol):
    """Optional capability for clients that run a statement in its own savepoint.

    `get_or_create()` uses it so a failed insert leaves an open transaction
    usable. The same method resolution rule as `SupportsExecuteRows` applies.
    """

    async def execute_in_savepoint(self, ir: dict[str, Any]) -> bytes: ...


class _SavepointClient:
    """Run each statement through the wrapped client's savepoint method."""

    def __init__(self, client: SupportsExecuteInSavepoint) -> None:
        self._client = client

    async def execute(self, ir: dict[str, Any]) -> bytes:
        return await self._client.execute_in_savepoint(ir)

    async def _execute_mutation(
        self, ir: dict[str, Any], wire_columns: frozenset[str]
    ) -> dict[str, Any]:
        from sway.queries._result_set import fetch_mutation

        return await fetch_mutation(
            cast(SupportsExecute, self._client), ir, wire_columns, savepoint=True
        )


# TypeVar for query builders (covariant for subclassing)
TQuery = TypeVar("TQuery", bound="Query")


def _resolve_registered_model(
    model_key: str, target_model: type[Model] | None = None
) -> type[Model]:
    """Resolve classes by exact registry key and strings by exact or unique suffix."""
    tables = registered_tables()
    if target_model is not None:
        model_key = _model_key(target_model)
    model = tables.get(model_key)
    if model is not None:
        ensure_finalized(model)
        return model
    if target_model is not None:
        raise FieldLookupError(f"Related model '{model_key}' is not registered")

    # Only string references can name a model by a partial path.
    suffix = f".{model_key}"
    matches = [key for key in tables if key.endswith(suffix)]
    if len(matches) == 1:
        model = tables[matches[0]]
        ensure_finalized(model)
        return model
    if matches:
        raise FieldLookupError(
            f"Related model {model_key!r} matches {len(matches)} registered models: "
            f"{', '.join(sorted(matches))}. Use the module-qualified name."
        )
    raise FieldLookupError(f"Related model '{model_key}' is not registered")


def _primary_key_meta(model_class: type[Model]) -> ColumnMeta:
    """Get primary key metadata from model (uses cached pk_field)."""
    pk = model_class._db_meta.pk_field
    if pk is not None:
        return model_class._db_meta.field_metadata[pk]
    raise FieldLookupError(f"{model_class.__name__} has no primary key field")


def _build_column_types(model_class: type[Model]) -> dict[str, dict] | None:
    """Get cached column_types mapping (ColumnTypeSpec dicts) from model metadata."""
    return model_class._db_meta.column_types


def _build_bind_types(model_class: type[Model]) -> dict[str, dict] | None:
    """Get cached binding-only type hints by column from model metadata."""
    return model_class._db_meta.bind_types


def _build_column_db_types(model_class: type[Model]) -> dict[str, str] | None:
    """Get cached db_type overrides by column from model metadata."""
    return model_class._db_meta.column_db_types


def _collect_model_columns(model_class: type[Model]) -> list[tuple[str, str]]:
    """Collect all (field_name, db_column) pairs from model.

    Excludes virtual fields (reverse FK, M2M, FK model fields) using
    _get_virtual_fields() as the single source of truth.
    """
    virtual = _get_virtual_fields(model_class)
    return [
        (meta.name, meta.db_column)
        for meta in model_class._db_meta.field_metadata.values()
        if meta.name not in virtual
    ]


def _map_values_to_columns(
    model_class: type[Model],
    values: dict[str, Any],
) -> dict[str, Any]:
    """Map field names to database column names."""
    return {db_column_for(model_class, key): value for key, value in values.items()}


def _field_columns(model_class: type[Model]) -> dict[str, str]:
    """Get the cached field-to-column renames (other names are their column)."""
    return model_class._db_meta.column_map


def _serialize_column_values(
    values: Mapping[str, Any],
    columns: dict[str, str],
    fallback: Callable[[Any], Any],
    *,
    map_first: bool = True,
) -> dict[str, Any]:
    """Map fields to columns and serialize their values for the write IR.

    The core converts common scalars itself and calls ``fallback`` for the rest,
    including any type whose TYPE_REGISTRY serializer was replaced.
    """
    if type(values) is not dict:
        # Preserve overridden items() methods, as the old write path did.
        values = dict(values.items())
    serialized: dict[str, Any] = _core.serialize_column_values(
        values, columns, fallback, TYPE_REGISTRY, _BUILTIN_TYPE_REGISTRY, map_first
    )
    return serialized


async def _resolve_execution_client(
    using: str | None,
    client: SupportsExecute | None,
) -> SupportsExecute:
    """Resolve the execution client from using/client parameters."""
    if client is not None and using is not None:
        raise ManagerError("Provide either 'client' or 'using', not both")
    if client is not None:
        return client

    alias = using or "default"
    active_tx = get_active_transaction(alias)
    if active_tx is not None:
        return active_tx
    return await get_connection(alias)


def _query_transaction(
    using: str | None, client: SupportsExecute | None
) -> AsyncTransaction | None:
    """Resolve the transaction without enlisting an explicit pool or custom client."""
    if client is not None and using is not None:
        raise ManagerError("Provide either 'client' or 'using', not both")
    if isinstance(client, AtomicTransactionContext):
        return client.transaction
    if isinstance(client, AsyncTransaction):
        return client
    if client is None:
        return get_active_transaction(using or "default")
    return None


def _resolve_pool_name(
    using: str | None,
    client: SupportsExecute | None,
) -> str:
    """
    Resolve pool name from using or client parameters.

    Args:
        using: Database alias
        client: Database client (AsyncDatabase or AsyncTransaction)

    Returns:
        Pool name string

    Raises:
        ManagerError: If both using and client are provided
    """
    if client is not None and using is not None:
        raise ManagerError("Provide either 'client' or 'using', not both")

    if client is not None:
        # Try to get pool name from client
        if isinstance(client, AsyncDatabase):
            return client.name
        elif isinstance(client, AsyncTransaction):
            return client._database.name
        else:
            # Unknown client type, try to get name attribute
            if hasattr(client, "name"):
                return str(getattr(client, "name"))
            database = getattr(client, "_database", None)
            if hasattr(database, "name"):
                return str(getattr(database, "name"))
            ctype = type(client).__name__
            raise ManagerError(f"Cannot determine pool name from client: {ctype}")

    # Use alias
    return using or "default"


__all__ = [
    "SupportsExecute",
    "SupportsExecuteInSavepoint",
    "TQuery",
    "_model_key",
    "_resolve_registered_model",
    "_primary_key_meta",
    "_collect_model_columns",
    "_build_bind_types",
    "_map_values_to_columns",
    "_field_columns",
    "_serialize_column_values",
    "_resolve_execution_client",
    "_resolve_pool_name",
]
