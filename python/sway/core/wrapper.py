"""Dynamic import of the sway._sway_core extension with ABI version checking.

This module loads the Rust PyO3 extension bundled with sway-orm
and provides stub functions if the module is not available or incompatible.

ABI Version:
    EXPECTED_ABI_VERSION must match __abi_version__ in the Rust module.
    If mismatch, ImportError is raised prompting rebuild.

Import Strategy:
    1. Try to load sway._sway_core
    2. Check ABI version
    3. Export available functions with hasattr() checks for backwards compat
    4. If import fails, create stub functions that raise RuntimeError

Why Stub Functions?
    Allows Python code to import sway even without the Rust module built.
    Useful for:
    - IDE autocomplete without full build
    - Documentation generation
    - Partial testing (model definitions, IR building)

Functions Exported:
    Pool management:
        init_pool, init_pool_overwrite, close_pool, close_all_pools

    Notifications:
        listen

    Query execution:
        execute, execute_in_transaction, execute_rows, execute_rows_in_transaction

    Write-value serialization:
        serialize_column_values, serialize_bulk_insert, serialize_bulk_update

    Transactions:
        begin_transaction, commit_transaction, rollback_transaction
        create_savepoint, rollback_to_savepoint, release_savepoint

    Debugging:
        render_sql, render_sql_debug, explain_query

    Migrations:
        SchemaReplay, migration_compute_diff, migration_to_sql,
        migration_validate_schema, migration_validate_extension_name, migration_infer_name

    Validation:
        register_validator (no-op, not implemented in Rust)
"""

import importlib
import sys
from collections.abc import Callable
from typing import Any

# The Psycopg execution backend loads on first use, so defining models and
# building queries does not import psycopg or open a pool.
lazy from ._psycopg import (
    begin_transaction,
    close_all_pools,
    close_pool,
    commit_transaction,
    create_savepoint,
    execute,
    execute_in_transaction,
    execute_rows,
    execute_rows_in_transaction,
    init_pool,
    init_pool_overwrite,
    listen,
    pool_backend,
    release_savepoint,
    render_sql,
    rollback_to_savepoint,
    rollback_transaction,
)
lazy from ._psycopg import explain as explain_query

# Expected ABI version - must match __abi_version__ in Rust module
EXPECTED_ABI_VERSION = 10

_REINSTALL_CORE = "Reinstall sway-orm, or run make build-core-dev in a source checkout."

_FUNCTIONS = (
    "_prefetch_attach",
    "_prefetch_keys_loaded",
    "_prefetch_nested",
    "_prefetch_distinct",
    "_prefetch_reverse",
    "_prefetch_many",
    "serialize_column_values",
    "serialize_bulk_insert",
    "serialize_bulk_update",
    "render_sql_debug",
    "prepare_postgres",
    "_native_rows",
    "_split_join_rows",
    "_project_dicts",
    "_project_tuples",
    "_project_column",
    "_join_positions",
    "_compact_refs",
    "_merge_join",
    "_attach_join",
    "ModelKeys",
    "SchemaReplay",
    "migration_compute_diff",
    "migration_to_sql",
    "migration_validate_schema",
    "migration_validate_extension_name",
    "migration_infer_name",
    "register_validator",
)
_NOOP_FUNCTIONS = frozenset({"migration_validate_extension_name", "register_validator"})


def _make_stub(name: str) -> Callable[..., Any]:
    """Create a fallback for a function unavailable in the Rust extension."""
    if name in _NOOP_FUNCTIONS:

        def noop_stub(*args: Any, **kwargs: Any) -> None:
            pass

        noop_stub.__name__ = name
        return noop_stub

    def missing_stub(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            f"Rust core module not available or missing '{name}'. {_REINSTALL_CORE}"
        )

    missing_stub.__name__ = name
    return missing_stub


def _load_functions() -> dict[str, Callable[..., Any]]:
    """Load functions from Rust module or create stubs."""
    exports: dict[str, Callable[..., Any]] = {}

    try:
        core = importlib.import_module("sway._sway_core")

        # ABI version check
        abi_version = getattr(core, "__abi_version__", None)
        if abi_version is None:
            raise ImportError("Rust core module does not expose __abi_version__")
        if abi_version != EXPECTED_ABI_VERSION:
            raise ImportError(
                f"ABI version mismatch: expected {EXPECTED_ABI_VERSION}, "
                f"got {abi_version}"
            )

        # Older ABI-compatible cores can build filters with the Python serializer.
        for helper in ("_resolve_filter", "_finish_filter"):
            if hasattr(core, helper):
                exports[helper] = getattr(core, helper)
        if hasattr(core, "serialize_filter_list"):
            exports["serialize_filter_list"] = core.serialize_filter_list

        for name in _FUNCTIONS:
            function = getattr(core, name, None)
            exports[name] = function if function is not None else _make_stub(name)

    except ImportError as e:
        print(
            f"Warning: Failed to import Rust core module: {e}. {_REINSTALL_CORE}",
            file=sys.stderr,
        )
        print("Sway ORM will not be fully functional.", file=sys.stderr)

        # Create all stubs
        for name in _FUNCTIONS:
            exports[name] = _make_stub(name)

    return exports


# Load functions once at module import
_exports = _load_functions()

# Export individual functions for IDE support and type checking
_prefetch_attach = _exports["_prefetch_attach"]
_prefetch_keys_loaded = _exports["_prefetch_keys_loaded"]
_prefetch_nested = _exports["_prefetch_nested"]
_prefetch_distinct = _exports["_prefetch_distinct"]
_prefetch_reverse = _exports["_prefetch_reverse"]
_prefetch_many = _exports["_prefetch_many"]
register_validator = _exports["register_validator"]
render_sql_debug = _exports["render_sql_debug"]
prepare_postgres = _exports["prepare_postgres"]
migration_compute_diff = _exports["migration_compute_diff"]
migration_to_sql = _exports["migration_to_sql"]
migration_validate_schema = _exports["migration_validate_schema"]
migration_validate_extension_name = _exports["migration_validate_extension_name"]
migration_infer_name = _exports["migration_infer_name"]
_native_rows = _exports["_native_rows"]
_split_join_rows = _exports["_split_join_rows"]
_project_dicts = _exports["_project_dicts"]
_project_tuples = _exports["_project_tuples"]
_project_column = _exports["_project_column"]
_join_positions = _exports["_join_positions"]
_compact_refs = _exports["_compact_refs"]
_merge_join = _exports["_merge_join"]
_attach_join = _exports["_attach_join"]
ModelKeys = _exports["ModelKeys"]
SchemaReplay = _exports["SchemaReplay"]
_resolve_filter = _exports.get("_resolve_filter")
_finish_filter = _exports.get("_finish_filter")
serialize_filter_list = _exports.get("serialize_filter_list")
serialize_column_values = _exports["serialize_column_values"]
serialize_bulk_insert = _exports["serialize_bulk_insert"]
serialize_bulk_update = _exports["serialize_bulk_update"]


# Older compilers still accept the full IN list.
try:
    _uuid_array_operator: str | None = importlib.import_module(
        "sway._sway_core"
    )._uuid_array_operator
except ImportError, AttributeError:
    _uuid_array_operator = None


# The Python backend uses these exception types to report PostgreSQL errors.
try:
    from sway._sway_core import (  # type: ignore[import-untyped, import-not-found, unused-ignore]
        CheckViolationError,
        DatabaseError,
        ForeignKeyViolationError,
        IntegrityError,
        NotNullViolationError,
        UniqueViolationError,
    )
except ImportError:  # pragma: no cover - extension missing

    class DatabaseError(RuntimeError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""

    class IntegrityError(DatabaseError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""

    class UniqueViolationError(IntegrityError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""

    class ForeignKeyViolationError(IntegrityError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""

    class NotNullViolationError(IntegrityError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""

    class CheckViolationError(IntegrityError):  # type: ignore[no-redef]
        """Stub: Rust core module not available."""


try:
    UnsupportedServerVersionError = importlib.import_module(
        "sway._sway_core"
    ).UnsupportedServerVersionError
except ImportError, AttributeError:  # pragma: no cover - extension missing or older

    class UnsupportedServerVersionError(DatabaseError):  # type: ignore[no-redef]
        """Stub: Rust core does not expose feature version checks."""


try:
    ExclusionViolationError = importlib.import_module(
        "sway._sway_core"
    ).ExclusionViolationError
except ImportError, AttributeError:  # pragma: no cover - extension missing or older

    class ExclusionViolationError(IntegrityError):  # type: ignore[no-redef]
        """Stub: Rust core does not expose exclusion violations."""


__all__ = [
    "listen",
    "execute",
    "execute_in_transaction",
    "execute_rows",
    "execute_rows_in_transaction",
    "serialize_column_values",
    "serialize_bulk_insert",
    "serialize_bulk_update",
    "init_pool",
    "init_pool_overwrite",
    "close_pool",
    "close_all_pools",
    "begin_transaction",
    "commit_transaction",
    "rollback_transaction",
    "create_savepoint",
    "rollback_to_savepoint",
    "release_savepoint",
    "register_validator",
    "pool_backend",
    "render_sql",
    "render_sql_debug",
    "explain_query",
    "migration_compute_diff",
    "migration_to_sql",
    "migration_validate_schema",
    "migration_validate_extension_name",
    "migration_infer_name",
    "ModelKeys",
    "SchemaReplay",
    "DatabaseError",
    "UnsupportedServerVersionError",
    "IntegrityError",
    "UniqueViolationError",
    "ForeignKeyViolationError",
    "NotNullViolationError",
    "CheckViolationError",
    "ExclusionViolationError",
]
