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

from collections.abc import Collection, Iterable, Iterator, Mapping
from typing import Any, TypeVar

from pydantic_core import PydanticUndefined

from sway.core.types import _BUILTIN_TYPE_REGISTRY, TYPE_REGISTRY
from sway.exceptions import ManagerError
from sway.models.db_schema import _dump_db_fields, _dump_plain_batch
lazy from sway.models.base import Model, _related_key

TModel = TypeVar("TModel", bound="Model")


def _prepare_fk_columns(instance: Model, columns: Collection[str] | None) -> None:
    """Check and fill foreign keys for the columns being written."""
    links = type(instance)._db_meta.fk_links
    if not links:
        return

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
                raise ValueError(
                    f"Cannot write '{relation}': save the related object first"
                )
            values[column] = key
            instance.__pydantic_fields_set__.add(column)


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
    return _omit_unset_nulls(data, instance.model_fields_set)


def _omit_unset_nulls(
    data: Mapping[str, Any], explicitly_set: set[str]
) -> dict[str, Any]:
    """Drop None values the caller never set, keeping explicit NULLs."""
    return {
        name: value
        for name, value in data.items()
        if value is not None or name in explicitly_set
    }


def _insert_payloads(model: type[TModel], batch: list[TModel]) -> list[dict[str, Any]]:
    dumps = _dump_plain_batch(model, batch, insert=True)
    payloads = []
    for index, instance in enumerate(batch):
        if dumps is None:
            _prepare_fk_columns(instance, None)
            payload = _dump_insert_data(instance)
        else:
            payload = _omit_unset_nulls(dumps[index], instance.model_fields_set)
        if not payload:
            raise ManagerError("bulk_create() encountered an empty payload")
        payloads.append(payload)
    return payloads


def _update_dumps(
    model: type[TModel], objects: list[TModel], columns: Collection[str], pk_field: str
) -> Iterator[tuple[TModel, Any, dict[str, Any]]]:
    # A registry callback can change later rows. Keep dumping them lazily.
    if (
        len(objects) > 1
        and TYPE_REGISTRY == _BUILTIN_TYPE_REGISTRY
        and all(
            type(obj) is model and obj.__dict__.get(pk_field) is not None
            for obj in objects
        )
        and (dumps := _dump_plain_batch(model, objects, insert=False)) is not None
    ):
        for obj, data in zip(objects, dumps, strict=True):
            yield obj, getattr(obj, pk_field), data
        return
    for obj in objects:
        pk_value = getattr(obj, pk_field)
        if pk_value is not None:
            _prepare_fk_columns(obj, columns)
            yield obj, pk_value, _dump_db_fields(obj)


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
