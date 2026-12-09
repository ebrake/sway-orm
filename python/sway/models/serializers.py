"""Serialization utilities for INSERT/UPDATE operations.

This module handles conversion of Model instances to dict payloads
suitable for database operations. It filters out virtual fields and
handles Pydantic's model_dump() options.

Virtual Fields:
    Fields with db_reverse_fk or db_m2m are "virtual" - they represent
    relations loaded via JOINs but don't have actual database columns.
    These must be excluded from INSERT/UPDATE payloads.

    class Post(Model):
        id: int = Field(db_pk=True)
        author_id: int  # Real column
        comments: list[Comment] = Field(db_reverse_fk="post")  # Virtual

Functions:
    _get_virtual_fields(model_class) -> frozenset[str]:
        Return names of virtual (relation) fields.

    _dump_insert_data(instance) -> dict:
        Serialize instance for INSERT. Includes default/default_factory
        values; omits a column only when it is None and was not set
        explicitly. Excludes virtual fields.

    _dump_update_data(instance, fields) -> dict:
        Serialize specific fields for UPDATE. Includes None values.
        Excludes virtual fields.

    _derive_create_data(filters, defaults) -> dict:
        Merge filter kwargs with defaults for get_or_create().
        Only includes exact lookups (no __gte, __contains, etc.).

    _normalize_instance(model_class, payload) -> Model:
        Convert dict to model instance, or return instance as-is.
        Used by bulk_create() to accept mixed input.
"""

from collections.abc import Callable, Collection, Iterable
from typing import Any, TypeVar

from pydantic_core import PydanticUndefined

from sway.exceptions import ManagerError
from sway.models.db_schema import _dump_db_fields
lazy from sway.models.base import Model, _related_key

TModel = TypeVar("TModel", bound="Model")


type _FkReference = tuple[str, str, Model, str]
"""(relation, FK column field, related object, target field)."""


def _prepare_fk_columns(
    instance: Model,
    columns: Collection[str] | None,
    defer: Callable[[Model], bool] | None = None,
) -> list[_FkReference]:
    """Check and fill foreign keys for the columns being written.

    A related object without its key raises, unless ``defer`` accepts it:
    that reference is returned, and its column left unset, for the caller
    to fill once the related object is written.
    """
    deferred: list[_FkReference] = []
    links = type(instance)._db_meta.fk_links
    if not links:
        return deferred

    values: dict[str, Any] = instance.__dict__  # pyright: ignore[reportAssignmentType] (https://github.com/microsoft/pyright/issues/11548)
    for name, (relation, column, target_field) in links.items():
        if (
            name != relation
            or (columns is not None and column not in columns)
            or values.get(column) is not None
        ):
            continue
        related = values.get(relation)
        if isinstance(related, Model):
            key = _related_key(related, target_field)
            if key is None:
                if defer is not None and defer(related):
                    deferred.append((relation, column, related, target_field))
                    continue
                raise _unsaved_related_error(relation)
            values[column] = key
            instance.__pydantic_fields_set__.add(column)
    return deferred


def _unsaved_related_error(relation: str) -> ValueError:
    return ValueError(f"Cannot write '{relation}': save the related object first")


def _get_virtual_fields(model_class: type[Model]) -> frozenset[str]:
    """Get field names that are virtual and don't correspond to database columns.

    Virtual fields include:
    - db_reverse_fk: reverse FK relations (e.g., posts: list[Post])
    - db_m2m: many-to-many relations (e.g., tags: list[Tag])
    - FK model fields: (e.g., author: Author) — real column is author_id
    """
    return model_class._db_meta.virtual_fields


def _dump_insert_data(instance: Model) -> dict[str, Any]:
    """Serialize model instance for INSERT operation.

    Excludes virtual relation fields (db_reverse_fk, db_m2m) and Pydantic
    computed fields that don't correspond to actual database columns.

    Values filled from ``default=`` / ``default_factory`` are included. A
    column is omitted only when its value is None AND the field was not set
    explicitly: an untouched ``Field(default=None, db_pk=True)`` pk stays out
    of the INSERT so the database sequence fills it, while an explicit
    ``field=None`` reaches the database as NULL (e.g. to override a
    server-side default).
    """
    excluded = type(instance).model_computed_fields.keys() | _get_virtual_fields(
        type(instance)
    )
    pk_field = type(instance)._db_meta.pk_field
    pk_value = (
        getattr(instance, pk_field, PydanticUndefined)
        if pk_field
        else PydanticUndefined
    )
    if pk_field and pk_value is PydanticUndefined:
        excluded.add(pk_field)
    data = _dump_db_fields(instance, exclude=excluded)
    if pk_field and pk_value is not PydanticUndefined and pk_value is not None:
        data.setdefault(pk_field, pk_value)
    explicitly_set = instance.model_fields_set
    return {
        name: value
        for name, value in data.items()
        if value is not None or name in explicitly_set
    }


def _dump_update_data(instance: Model, fields: Iterable[str]) -> dict[str, Any]:
    """Serialize specific fields of model instance for UPDATE operation.

    Excludes virtual relation fields (db_reverse_fk, db_m2m) and Pydantic
    computed fields that don't correspond to actual database columns.
    """
    virtual_fields = _get_virtual_fields(instance.__class__)
    computed_fields = set(instance.__class__.model_computed_fields.keys())
    excluded = virtual_fields | computed_fields
    snapshot = _dump_db_fields(instance)
    return {
        field: snapshot[field]
        for field in fields
        if field in snapshot and field not in excluded
    }


def _derive_create_data(
    filters: dict[str, Any],
    defaults: dict[str, Any] | None,
) -> dict[str, Any]:
    """Derive data for create operation from filters and defaults."""
    data: dict[str, Any] = {}
    for key, value in filters.items():
        if "__" not in key:
            data[key] = value
    if defaults:
        data.update(defaults)
    return data


def _normalize_instance(
    model_class: type[TModel],
    payload: Any,
) -> TModel:
    """Normalize payload to model instance."""
    if isinstance(payload, model_class):
        return payload
    if isinstance(payload, dict):
        return model_class(**payload)
    raise ManagerError(
        f"Unsupported payload type for {model_class.__name__}: {type(payload).__name__}"
    )


__all__ = [
    "_get_virtual_fields",
    "_dump_insert_data",
    "_dump_update_data",
    "_derive_create_data",
    "_normalize_instance",
]
