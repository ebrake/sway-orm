"""Global registry of Model table classes.

This module maintains a global dict mapping model keys to model classes.
Models are auto-registered when defined with Meta.is_table = True.
First use waits only for finalization of the same model. Class creation
never waits for finalization and skips busy models to avoid import deadlocks.

Model Key Format:
    "{module}.{qualname}" e.g., "myapp.models.User"

This ensures unique identification even for models with same class names
in different modules.

Functions:
    register_table(model, overwrite=False):
        Add model to registry. Raises ValueError if already registered
        and overwrite=False.

    unregister_table(model):
        Remove model from registry (no-op if not registered).

    registered_tables() -> dict[str, type[Model]]:
        Return copy of registry.

    iter_tables() -> tuple[type[Model], ...]:
        Return tuple of registered model classes.

    clear_registry():
        Remove all models (used in tests for cleanup).

    finalize_pending():
        Finalize all pending models: FK resolve + metadata parse + PK cache.

    assert_no_pending_models():
        Fail-fast check that all models are finalized.

Auto-Registration:
    Models with Meta.is_table = True are automatically registered in
    SwayModelMeta.__new__() after Pydantic has created the model's fields.

    class User(Model):
        class Meta:
            is_table = True  # Auto-registers as "myapp.models.User"

Migration Integration:
    The migration system uses registered_tables() to discover models
    and generate schema diffs.
"""

from collections.abc import Generator
from contextlib import contextmanager
from threading import RLock
from typing import TYPE_CHECKING

lazy from sway.migrations.extract import _extract_models_schema
lazy from sway.models.metadata import is_column_field

if TYPE_CHECKING:
    from sway.models.base import Model

_TABLES: dict[str, type[Model]] = {}
_PENDING_MODELS: set[type[Model]] = set()
_LOCK_CREATION = RLock()


def _finalize_lock(model: type[Model]) -> RLock:
    # A subclass must never share its parent's lock.
    lock: RLock | None = model.__dict__.get("__finalize_lock__")
    if lock is None:
        with _LOCK_CREATION:
            lock = model.__dict__.get("__finalize_lock__")
            if lock is None:
                lock = RLock()
                setattr(model, "__finalize_lock__", lock)
    return lock


def _model_key(model: type[Model]) -> str:
    return f"{model.__module__}.{model.__qualname__}"


def _finalize_model(model: type[Model]) -> bool:
    """Try to fully finalize a single model: FK resolve → parse → column_types → PK cache.

    Returns True if model is fully finalized, False if it should be retried later.
    """
    # Step 1: Resolve FK fields if needed
    pending_fk = getattr(model, "__pending_fk_fields__", [])
    if pending_fk:
        fk_resolved = getattr(model, "__fk_fields_resolved__", False)
        if not fk_resolved:
            model.__fk_fields_resolved__ = False
            model._resolve_fk_fields()
            if not getattr(model, "__fk_fields_resolved__", False):
                return False

    meta = model._db_meta
    # Relation descriptors may have registered entries before tag parsing.
    relations = meta.relations.copy()
    try:
        if not _finalize_metadata(model):
            return False
        model.__table_finalized__ = True
        return True
    finally:
        if not model.__table_finalized__:
            # A retry must parse every field, even after a deferred NameError.
            meta.field_metadata.clear()
            meta.column_map.clear()
            meta.fk_links.clear()
            meta.virtual_fields = frozenset()
            meta.relations = relations
            meta.column_types = None
            meta.text_columns = frozenset()
            meta.model_wire_columns = frozenset()
            meta.column_db_types = None
            meta.bind_types = None
            meta.reverse_column_map.clear()
            meta.pk_field = None
            meta.pk_column = None
            meta.primary_key = None
            meta.hypertable_column = None
            meta._key_descriptor = None
            meta._model = None


def _finalize_metadata(model: type[Model]) -> bool:
    # Step 2: Parse field tags → field_metadata
    if not model._db_meta.field_metadata:
        try:
            model._parse_field_tags()
        except NameError:
            return False

    # Step 3: Compute column_types for IR
    if model._db_meta.column_types is None:
        model._compute_column_types()

    # Step 4: Cache PK field
    if model._db_meta.pk_field is None:
        for field_name, field_meta in model._db_meta.field_metadata.items():
            if field_meta.primary_key:
                model._db_meta.pk_field = field_name
                model._db_meta.pk_column = field_meta.db_column
                break

    meta = model._db_meta
    meta._model = model
    if meta.primary_key_fields is not None or meta.hypertable is not None:

        def column(name: str, option: str) -> str:
            field = meta.field_metadata.get(name)
            if field is None or not is_column_field(field):
                raise ValueError(
                    f"{model.__qualname__}.Meta.{option}: {name!r} is not a stored model field"
                )
            return field.db_column

        if meta.primary_key_fields is not None:
            meta.primary_key = tuple(
                column(n, "primary_key") for n in meta.primary_key_fields
            )
            _ = meta.key_descriptor
        if meta.hypertable is not None:
            declaration = meta.hypertable
            if declaration.primary_key is not None and meta.primary_key != tuple(
                column(n, "hypertable") for n in declaration.primary_key
            ):
                raise ValueError(
                    f"{model.__qualname__}: conflicting primary_key declarations"
                )
            meta.hypertable_column = column(declaration.time_column, "hypertable")
            _extract_models_schema((model,), "postgres", emit_warnings=False)

    return True


def finalize_pending() -> None:
    """Finalize all pending models: FK resolve + metadata parse + PK cache.

    Called from SwayModelMeta.__new__ after Pydantic completes model creation.
    Class creation never waits for a busy model. Busy models and models with
    unresolved references stay pending for first use or the next definition.
    """
    error = None
    while _PENDING_MODELS:
        finalized = False
        for model in list(_PENDING_MODELS):
            lock = _finalize_lock(model)
            if not lock.acquire(blocking=False):
                continue
            try:
                if model in _PENDING_MODELS and _finalize_model(model):
                    _PENDING_MODELS.discard(model)
                    finalized = True
            except (ValueError, TypeError, RuntimeError) as exc:
                unregister_table(model)
                if error is None:
                    error = exc
                else:
                    error.add_note(f"{_model_key(model)} was unregistered: {exc}")
            finally:
                lock.release()
        if not finalized:
            break
    if error is not None:
        raise error


@contextmanager
def _finalize_registration(model: type[Model]) -> Generator[None]:
    """Try the new table first, restoring its predecessor on failure."""
    key = _model_key(model)
    previous = _TABLES.get(key)
    was_pending = previous in _PENDING_MODELS
    lock = _finalize_lock(model)
    acquired = False
    try:
        yield
        acquired = lock.acquire(blocking=False)
        if acquired and model in _PENDING_MODELS and _finalize_model(model):
            _PENDING_MODELS.discard(model)
    except Exception:
        if _TABLES.get(key) is model:
            unregister_table(model)
        if previous is not None and key not in _TABLES:
            _TABLES[key] = previous
            if was_pending:
                _PENDING_MODELS.add(previous)
        raise
    finally:
        if acquired:
            lock.release()


def register_table(model: type[Model], *, overwrite: bool = False) -> None:
    """Register an ORM model that represents a database table.

    All table models are added to _PENDING_MODELS for finalization.
    Finalization is triggered from SwayModelMeta.__new__ after Pydantic completes.
    """
    key = _model_key(model)
    existing = _TABLES.get(key)
    if existing is model:
        return
    if existing is not None:
        if not overwrite:
            raise ValueError(f"Table '{key}' is already registered")
        _PENDING_MODELS.discard(existing)
    _finalize_lock(model)
    model.__table_finalized__ = False
    _TABLES[key] = model
    _PENDING_MODELS.add(model)


def unregister_table(model: type[Model]) -> None:
    """Remove a model from the registry if present."""
    _TABLES.pop(_model_key(model), None)
    _PENDING_MODELS.discard(model)


def registered_tables() -> dict[str, type[Model]]:
    """Return a copy of the registered table mapping."""
    return dict(_TABLES)


def iter_tables() -> tuple[type[Model], ...]:
    """Return tuple of registered model classes."""
    return tuple(_TABLES.values())


def clear_registry() -> None:
    """Reset the registry (intended for tests)."""
    _TABLES.clear()
    _PENDING_MODELS.clear()


def ensure_finalized(model: type[Model]) -> None:
    """Retry deferred annotations before using a table's metadata."""
    if not model._is_table or model.__table_finalized__:
        return
    with _finalize_lock(model):
        if model.__table_finalized__:
            return
        try:
            finalized = _finalize_model(model)
        except ValueError, TypeError, RuntimeError:
            if _TABLES.get(_model_key(model)) is model:
                unregister_table(model)
            raise
        if finalized:
            _PENDING_MODELS.discard(model)
        else:
            from sway.models.base import _unresolved_annotations

            raise RuntimeError(
                f"{_model_key(model)} has unresolved annotations: "
                f"{_unresolved_annotations(model)}"
            )


def assert_no_pending_models() -> None:
    """Verify all models are finalized. Call at startup after all imports.

    Raises RuntimeError if any models are still pending finalization.
    """
    if _PENDING_MODELS:
        names = ", ".join(m.__name__ for m in _PENDING_MODELS)
        raise RuntimeError(f"Models not finalized (unresolved forward refs?): {names}")


__all__ = [
    "register_table",
    "unregister_table",
    "registered_tables",
    "iter_tables",
    "clear_registry",
    "finalize_pending",
    "assert_no_pending_models",
]
