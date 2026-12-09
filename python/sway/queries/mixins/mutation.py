"""Mutation mixin for query building."""

import dataclasses
import itertools
import warnings
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from enum import Enum
from functools import cache, partial
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    TypeVar,
    get_args,
    get_origin,
    overload,
)

from pydantic import TypeAdapter

# pydantic's TypeForm: pyright treats typing.TypeForm as a different type.
from typing_extensions import TypeForm  # noqa: UP035

from sway._msgpack import msgpack
from sway.core import ir
from sway.core.types import serialize_value
from sway.db.pool import AsyncDatabase
from sway.db.transaction import AsyncTransaction, AtomicTransactionContext
from sway.exceptions import ManagerError, UnsupportedServerVersionError
from sway.models.db_schema import (
    _PRIVATE_DEFAULTS,
    _changed_private_containers,
    _dump_db_fields,
    _validate_db_row,
    _validate_db_rows,
)
from sway.models.serializers import (
    _dump_insert_data,
    _dump_update_data,
    _normalize_instance,
    _prepare_fk_columns,
    _unsaved_related_error,
)
from sway.models.utils import _unpack_annotated, _unwrap_optional
from sway.queries.base import (
    SupportsExecute,
    _build_bind_types,
    _build_column_db_types,
    _build_column_types,
    _field_columns,
    _map_values_to_columns,
    _model_key,
    _resolve_execution_client,
    _serialize_column_values,
    _translate_core_error,
)
from sway.queries.expressions import (
    F,
    Value,
    _Expression,
    _serialize_value_for_ir,
)
from sway.queries.insert import InsertQuery
lazy from sway.core import create_savepoint as _create_savepoint
lazy from sway.core import release_savepoint as _release_savepoint
lazy from sway.core import rollback_to_savepoint as _rollback_to_savepoint
lazy from sway.models.base import _PRIVATE_ASSIGNMENTS, _pk_is_set

if TYPE_CHECKING:
    from sway.models.base import Model


TModel = TypeVar("TModel", bound="Model")


def _hydrate_models(
    model_class: type[TModel], columns: list[str], rows: list[list[Any]]
) -> list[TModel]:
    """Convert raw columns + rows into validated model instances."""
    rmap = model_class._db_meta.reverse_column_map
    field_columns = [rmap.get(c, c) for c in columns] if rmap else columns
    return _validate_db_rows(
        model_class, [dict(zip(field_columns, row)) for row in rows]
    )


PG_MAX_PARAMS = 65_535
"""PostgreSQL's limit on the bind parameters of one statement."""


def _batches[T](items: list[T], size: int) -> list[list[T]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


def _binds_as_one_array(spec: dict[str, Any]) -> bool:
    """Whether a column's values can bind as one array parameter: a known
    scalar type, or a list of one (as array literals)."""
    kind: str = spec.get("kind", "unknown")
    if kind == "array":
        item: str = spec.get("item", {}).get("kind", "unknown")
        return item not in ("array", "unknown")
    return kind != "unknown"


_SAVEPOINTS = itertools.count(1)


@asynccontextmanager
async def _one_transaction(
    client: SupportsExecute, statements: int
) -> AsyncIterator[SupportsExecute]:
    """Run the statements of one call all or nothing.

    Several statements on a database run in a transaction of their own. In a
    transaction, they run in a savepoint, rolled back when any of them
    fails, so an error the caller catches, even one raised before a
    statement reaches PostgreSQL, leaves none of the call's writes behind.
    Other clients run the statements as they are given.
    """
    if statements <= 1:
        yield client
        return
    if isinstance(client, AsyncDatabase):
        async with AsyncTransaction(client) as transaction:
            yield transaction
        return
    owner = (
        client.transaction if isinstance(client, AtomicTransactionContext) else client
    )
    if not isinstance(owner, AsyncTransaction):
        yield client
        return
    savepoint = f"sway_bulk_{next(_SAVEPOINTS)}"
    await _create_savepoint(owner.id, savepoint)
    try:
        yield client
    except BaseException:
        await _rollback_to_savepoint(owner.id, savepoint)
        await _release_savepoint(owner.id, savepoint)
        raise
    await _release_savepoint(owner.id, savepoint)


def _mutation_error(exc: Exception) -> Exception:
    """The error a mutation raises for a failure of its statement."""
    if isinstance(exc, ManagerError | UnsupportedServerVersionError):
        return exc
    translated = _translate_core_error(exc)
    if translated is not None:
        return translated
    return ManagerError(str(exc))


_NO_KEY = object()


@dataclasses.dataclass
class _InsertOutcome:
    """What one bulk_create row's result confirms, applied after commit."""

    key: Any = _NO_KEY
    fields: set[str] = dataclasses.field(default_factory=set)
    persisted: Literal["row", "pk"] | None = None

    def apply(self, instance: Model, pk_field: str | None) -> None:
        if self.key is not _NO_KEY:
            assert pk_field is not None
            setattr(instance, pk_field, self.key)
        instance.model_fields_set.update(self.fields)
        if self.persisted == "row":
            instance._mark_row_persisted()
        elif self.persisted == "pk":
            instance._mark_pk_persisted()


def _insert_outcomes(
    payloads: list[dict[str, Any]],
    result: dict[str, Any],
    pk_field: str | None,
    pk_adapter: TypeAdapter[Any] | None,
) -> tuple[list[_InsertOutcome], bool]:
    """Each row's outcome of one INSERT, and whether some generated keys
    could not be matched to their rows."""
    ids = result.get("inserted_ids", [])
    count = len(payloads)
    # Confirmed inserts also make defaulted non-PK target values usable.
    all_inserted = result.get("affected") == count
    outcomes = [
        _InsertOutcome(
            fields=set(payload.keys() - {pk_field}) if all_inserted else set()
        )
        for payload in payloads
    ]
    if pk_field is None or pk_adapter is None:
        if all_inserted:
            for outcome in outcomes:
                outcome.persisted = "row"
        return outcomes, False

    if len(ids) == count and all(key is not None for key in ids):
        for outcome, key, payload in zip(outcomes, ids, payloads):
            outcome.key = pk_adapter.validate_python(key)
            outcome.fields.update(payload)
            outcome.persisted = "row"
        return outcomes, False

    submitted = [
        (outcome, payload, msgpack.packb(serialize_value(payload[pk_field])))
        for outcome, payload in zip(outcomes, payloads)
        if payload.get(pk_field) is not None
    ]
    if not ids and all_inserted:
        # Some clients only report a row count.
        for outcome in outcomes:
            outcome.persisted = "pk"
    else:
        sent = Counter(key for _, _, key in submitted)
        returned = Counter(
            msgpack.packb(serialize_value(key)) for key in ids if key is not None
        )
        for outcome, payload, key in submitted:
            if sent[key] == returned[key] == 1:
                outcome.persisted = "pk"
                outcome.fields.update(payload)
    return outcomes, len(submitted) != count


@contextmanager
def _track_private_assignments() -> Iterator[
    tuple[list[tuple[Model, str]], dict[int, dict[str, Any]]]
]:
    """Record (model, private name) pairs assigned while validating."""

    assigned: list[tuple[Model, str]] = []
    token = _PRIVATE_ASSIGNMENTS.set(assigned)
    snapshots: dict[int, dict[str, Any]] = {}
    snapshot_token = _PRIVATE_DEFAULTS.set(snapshots)
    try:
        yield assigned, snapshots
    finally:
        _PRIVATE_DEFAULTS.reset(snapshot_token)
        _PRIVATE_ASSIGNMENTS.reset(token)


def _refresh_in_place(
    instance: Model, hydrated: Model, assigned_private: set[str]
) -> None:
    """Apply a returned row while retaining the instance's local state.

    Private attributes are taken from ``hydrated`` only when its validation
    assigned them (validator-derived state) or when ``instance`` has none yet.
    Defaults and factory values (e.g. ``PrivateAttr(default_factory=uuid4)``)
    are never assigned through ``__setattr__``, so local state survives.
    """
    instance._refresh_db_fields(hydrated)

    if hydrated.__pydantic_private__ is not None:
        private = dict(instance.__pydantic_private__ or {})
        for name, value in hydrated.__pydantic_private__.items():
            if name in assigned_private or name not in private:
                private[name] = value
        object.__setattr__(instance, "__pydantic_private__", private)

    if hydrated.__pydantic_extra__ is not None:
        extras = {**(instance.__pydantic_extra__ or {}), **hydrated.__pydantic_extra__}
        object.__setattr__(instance, "__pydantic_extra__", extras)


def _decode_returning_models(
    model_class: type[TModel], result: dict[str, Any]
) -> list[TModel]:
    """Decode mutation-returning result {columns, rows} into model instances."""
    rows = result.get("rows", [])
    if not rows:
        return []
    return _hydrate_models(model_class, result.get("columns", []), rows)


def _decode_columnar_models(
    model_class: type[TModel], result: list[Any]
) -> list[TModel]:
    """Decode columnar SELECT result [columns, rows] into model instances."""
    if len(result) < 2 or not result[1]:
        return []
    return _hydrate_models(model_class, result[0], result[1])


def _is_enum_annotation(annotation: TypeForm[Any]) -> bool:
    annotation, _ = _unpack_annotated(annotation)
    annotation, _ = _unwrap_optional(annotation)
    origin = get_origin(annotation)
    if origin is list:
        args = get_args(annotation)
        return bool(args) and _is_enum_annotation(args[0])
    if origin is not None:
        return any(
            arg is not type(None) and _is_enum_annotation(arg)
            for arg in get_args(annotation)
        )
    return isinstance(annotation, type) and issubclass(annotation, Enum)


@cache
def _enum_type_adapter(python_type: TypeForm[Any]) -> TypeAdapter:
    return TypeAdapter(python_type)


def _validate_enum_update_values(
    model_class: type[Model],
    values: dict[str, Any],
) -> dict[str, Any]:
    validated = dict(values)
    metadata = model_class._db_meta.field_metadata
    for field, value in values.items():
        # A bare Value() is a plain literal for the target column: validate it
        # like a raw value. Any other expression is computed by the database.
        is_literal = isinstance(value, Value)
        if not is_literal and isinstance(value, (F, _Expression)):
            continue
        meta = metadata.get(field)
        if meta is not None and _is_enum_annotation(meta.python_type):
            raw = value._expr["value"] if is_literal else value
            if raw is None and meta.nullable:
                checked = None
            else:
                # mypy does not count TypeForm as Hashable; the cache has always
                # been keyed by the field's annotation.
                adapter = _enum_type_adapter(meta.python_type)  # type: ignore[arg-type]
                checked = adapter.validate_python(raw)
            validated[field] = Value(checked) if is_literal else checked
    return validated


class MutationMixin(Generic[TModel]):
    """Mixin providing data mutation capabilities."""

    # These attributes are defined in the base Query class
    model_class: type[TModel]

    def _build_filter_tree(self) -> ir.FilterNode | None:
        """Must be implemented by FilteringMixin."""
        raise NotImplementedError

    async def increment(
        self,
        field: str,
        by: int | float = 1,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> int:
        """
        Atomically increment a field value.

        Args:
            field: Field name to increment
            by: Amount to increment (default 1)
            using: Database alias
            client: Optional database client

        Returns:
            Number of affected rows

        Examples:
            await Post.filter(id=42).increment("views", by=1)
            await User.filter(is_active=True).increment("login_count")
        """
        exec_client = await _resolve_execution_client(using, client)
        column_types = _build_column_types(self.model_class)
        update_ir = ir.build_update_ir(
            table=self.model_class.get_table_name(),
            values=_map_values_to_columns(
                self.model_class,
                {field: _serialize_value_for_ir(F(field) + by, self.model_class)},
            ),
            filter_tree=self._build_filter_tree(),
            column_types=column_types,
            bind_types=_build_bind_types(self.model_class),
            column_db_types=_build_column_db_types(self.model_class),
            model=_model_key(self.model_class),
        )
        result_bytes = await exec_client.execute(update_ir)
        result = msgpack.unpackb(result_bytes, raw=False)
        affected: int = result.get("affected", 0)
        return affected

    @overload
    async def update(
        self,
        *,
        returning: Literal[True],
        using: str | None = ...,
        client: SupportsExecute | None = ...,
        **values: Any,
    ) -> list[TModel]: ...

    @overload
    async def update(
        self,
        *,
        returning: Literal[False] = ...,
        using: str | None = ...,
        client: SupportsExecute | None = ...,
        **values: Any,
    ) -> int: ...

    async def update(
        self,
        *,
        returning: bool = False,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **values: Any,
    ) -> int | list[TModel]:
        """
        Update records matching the query.

        Args:
            returning: If True, return updated model instances.
                Default False — returns number of affected rows (Django-compatible).
            using: Database alias
            client: Optional database client
            **values: Field values to update

        Returns:
            Number of affected rows (default), or list of updated model instances
            if returning=True.

        Examples:
            count = await Post.filter(id=42).update(status="published")
            posts = await Post.filter(id=42).update(
                status="published", returning=True
            )
        """
        exec_client = await _resolve_execution_client(using, client)
        model_class = self.model_class
        column_types = _build_column_types(model_class)
        values = _validate_enum_update_values(model_class, values)
        serialized_values = _serialize_column_values(
            values,
            _field_columns(model_class),
            partial(_serialize_value_for_ir, model_class=model_class),
        )

        update_ir = ir.build_update_ir(
            table=model_class.get_table_name(),
            values=serialized_values,
            filter_tree=self._build_filter_tree(),
            column_types=column_types,
            bind_types=_build_bind_types(model_class),
            column_db_types=_build_column_db_types(model_class),
            model=_model_key(model_class),
            returning=returning,
        )
        result_bytes = await exec_client.execute(update_ir)
        result = msgpack.unpackb(result_bytes, raw=False)
        if returning:
            return _decode_returning_models(model_class, result)
        affected: int = result.get("affected", 0)
        return affected

    async def delete(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> int:
        """
        Delete records matching the query.

        Args:
            using: Database alias
            client: Optional database client

        Returns:
            Number of affected rows

        Examples:
            await Post.filter(id=42).delete()
            await User.filter(is_active=False).delete()
        """
        exec_client = await _resolve_execution_client(using, client)
        delete_ir = ir.build_delete_ir(
            table=self.model_class.get_table_name(),
            filter_tree=self._build_filter_tree(),
            column_types=_build_column_types(self.model_class),
            bind_types=_build_bind_types(self.model_class),
            column_db_types=_build_column_db_types(self.model_class),
            model=_model_key(self.model_class),
        )
        result_bytes = await exec_client.execute(delete_ir)
        result = msgpack.unpackb(result_bytes, raw=False)
        affected: int = result.get("affected", 0)
        return affected

    def _primary_key_field(self) -> str | None:
        """Get primary key field name."""
        return self.model_class._db_meta.pk_field

    async def _run_mutation(
        self, query: Any, client: SupportsExecute
    ) -> dict[str, Any]:
        """Execute mutation query with error handling."""
        try:
            result = await query.execute(client)
        except Exception as exc:
            error = _mutation_error(exc)
            if error is exc:
                raise
            raise error from exc
        if not isinstance(result, dict):
            raise ManagerError("Mutation response must be a dict")
        return result

    async def create(
        self,
        *,
        instance: TModel | None = None,
        using: str | None = None,
        client: SupportsExecute | None = None,
        _skip_hooks: bool = False,
        **data: Any,
    ) -> TModel:
        """
        Create a new record in the database.

        Args:
            instance: Model instance to insert and populate in place (alternative to **data)
            using: Database alias
            client: Optional database client
            _skip_hooks: Skip pre_save/post_save hooks
            **data: Field values for the new record

        Returns:
            Created model instance with populated PK

        Examples:
            user = await User.create(name="Alice", email="alice@example.com")
            # Or with instance:
            user = User(name="Alice")
            user = await User.create(instance=user)
        """
        if instance is not None and data:
            raise ManagerError(
                "create() accepts either 'instance' or field values, not both"
            )
        in_place = instance is not None
        if instance is None:
            if not data:
                raise ManagerError("create() requires an instance or field values")
            instance = self.model_class(**data)

        # Call pre_save hook
        if not _skip_hooks:
            await instance.pre_save(is_create=True, update_fields=None)

        created, _ = await self._insert_instance(
            instance,
            using=using,
            client=client,
            in_place=in_place,
            restore_relations=not in_place,
        )

        if not _skip_hooks:
            await created.post_save(is_create=True, update_fields=None)

        return created

    async def _insert_instance(
        self,
        instance: TModel,
        *,
        using: str | None,
        client: SupportsExecute | None,
        in_place: bool,
        restore_relations: bool = False,
        upsert: bool = False,
        update_fields: set[str] | None = None,
        conflict_select: list[str] | None = None,
    ) -> tuple[TModel, bool]:
        """Insert an instance and report whether a new row was created."""
        exec_client = await _resolve_execution_client(using, client)
        _prepare_fk_columns(instance, None)
        payload = _dump_insert_data(instance)
        pk_field = self._primary_key_field()
        meta = self.model_class._db_meta
        conflict_columns = None
        key_fields: set[str] = set()
        if upsert:
            assert pk_field is not None
            key_fields.add(pk_field)
            if meta.has_composite_key:
                assert meta.primary_key is not None
                conflict_columns = meta.primary_key
                key_fields.update(
                    meta.reverse_column_map.get(column, column)
                    for column in conflict_columns
                )
                missing = sorted(
                    field for field in key_fields if payload.get(field) is None
                )
                if missing:
                    raise ManagerError(
                        "A default-key upsert requires all primary key values "
                        f"in the insert payload; missing: {', '.join(missing)}"
                    )
            elif payload.get(pk_field) is None:
                raise ManagerError(
                    "pre_save cleared the primary key for a default-key upsert"
                )
        if not payload:
            raise ManagerError("create() requires at least one value")
        query = InsertQuery(self.model_class).values(**payload)
        inserted_alias: str | None = None
        if conflict_select is not None:
            query = query.on_conflict_do_select(conflict_select)
            assert query._on_conflict is not None
            inserted_alias = query._on_conflict["inserted_alias"]
        elif upsert:
            if update_fields is None:
                excluded = [field for field in payload if field not in key_fields]
                explicit = {}
            else:
                requested = update_fields - key_fields
                excluded = sorted(requested & payload.keys())
                explicit = _dump_update_data(instance, requested - payload.keys())
            if excluded or explicit:
                query = query.on_conflict_update(
                    excluded, values=explicit, columns=conflict_columns
                )
                assert query._on_conflict is not None
                inserted_alias = query._on_conflict["inserted_alias"]
            else:
                query = query.on_conflict_do_nothing(columns=conflict_columns)
        result = await self._run_mutation(query, exec_client)

        inserted = inserted_alias is None
        hydrated = None
        owned = False
        persisted: dict[str, Any] = {}
        supplied_relations = (
            instance.model_fields_set & meta.virtual_fields
            if restore_relations
            else set()
        )
        rows = result.get("rows")
        if conflict_select is not None and not rows:
            raise ManagerError("get_or_create_atomic() did not return a row")
        inserted_ids = result.get("inserted_ids", [])
        with _track_private_assignments() as (assigned, snapshots):
            row_dict = None
            if rows:
                columns: list[str] = list(result.get("columns", []))
                row = list(rows[0])
                if columns and columns[-1] == inserted_alias:
                    # The SQL builder appends the outcome flag after RETURNING *,
                    # so read the last column even if the table has an unmapped
                    # column of the same name earlier in the row.
                    inserted = bool(row.pop())
                    columns.pop()
                rmap = meta.reverse_column_map
                row_dict = {
                    rmap.get(col, col): value for col, value in zip(columns, row)
                }
            elif (
                inserted_alias is None
                and pk_field
                and inserted_ids
                and inserted_ids[0] is not None
            ):
                # Only the submitted columns and returned key were persisted.
                row_dict = {**payload, pk_field: inserted_ids[0]}
            if row_dict is not None:
                if supplied_relations:
                    # Take the snapshot before validators can mutate the row.
                    db_values = row_dict if rows else payload
                    for name in supplied_relations & meta.fk_links.keys():
                        _, column, _ = meta.fk_links[name]
                        if column in db_values:
                            persisted[column] = deepcopy(db_values[column])
                    hydrated, owned = _validate_db_row(
                        self.model_class, row_dict, owned=True
                    )
                else:
                    hydrated = _validate_db_row(
                        self.model_class, row_dict, track_private=in_place
                    )
        assigned_private = {name for obj, name in assigned if obj is hydrated}
        if upsert and hydrated is None:
            # No row came back: either the key already exists or a trigger
            # suppressed the insert. Persistence is unconfirmed, so the default
            # key stays retryable; the next full save() upserts either way.
            inserted = False
            if in_place:
                assert pk_field is not None
                instance.__pydantic_fields_set__.discard(pk_field)

        if hydrated is not None:
            if in_place:
                baseline = snapshots.get(id(hydrated), {})
                changed_private = _changed_private_containers(hydrated, baseline)
                _refresh_in_place(
                    instance, hydrated, assigned_private | changed_private
                )
            else:
                if owned:
                    hydrated._restore_create_relations(instance, persisted)
                instance = hydrated
        elif not upsert and not inserted_ids and result.get("affected") == 1:
            instance.model_fields_set.update(payload)
            instance._mark_pk_persisted()

        return instance, inserted

    async def bulk_create(
        self,
        objects: Iterable[TModel | dict[str, Any]],
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        batch_size: int | None = None,
    ) -> list[TModel]:
        """
        Insert multiple objects efficiently.

        Each column's values bind as one array parameter, inserted with
        ``unnest``, so any number of objects fits PostgreSQL's limit of
        65,535 bind parameters; a list field's values bind as one array of
        array literals. Lists of lists, fields of unknown type, values of
        mixed types in one field, and objects that leave out different
        fields (which take their DEFAULT) bind one parameter per value.

        Args:
            objects: Iterable of model instances or dicts
            using: Database alias
            client: Optional database client
            batch_size: At most this many objects per INSERT statement. By
                default, all of them, except that objects with lists of
                lists, fields of unknown type, or different fields left unset split
                to fit PostgreSQL's limit of 65,535 bind parameters, as does a
                batch_size given. Several statements run in one transaction,
                or in a savepoint of the caller's, so the call inserts all
                objects or none. An object may refer to one of an earlier
                statement whose key the database generates.

        Returns:
            List of created model instances
        """
        instances = [_normalize_instance(self.model_class, obj) for obj in objects]
        if not instances:
            return []
        if batch_size is not None and batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")

        exec_client = await _resolve_execution_client(using, client)

        # A reference to an object of this call whose key the database
        # generates is filled once an earlier statement has inserted it.
        positions: dict[int, int] = {}
        for index, instance in enumerate(instances):
            positions.setdefault(id(instance), index)
        all_payloads: list[dict[str, Any]] = []
        all_deferred = []
        for instance in instances:
            deferred = _prepare_fk_columns(
                instance, None, defer=lambda related: id(related) in positions
            )
            payload = _dump_insert_data(instance)
            for _, column, _, _ in deferred:
                payload[column] = None  # Filled before its statement runs.
            if not payload:
                raise ManagerError("bulk_create() encountered an empty payload")
            all_payloads.append(payload)
            all_deferred.append(deferred)
        limit = len(all_payloads)
        # Each column's values bind as one array, a list field's as array
        # literals, except that VALUES, with one parameter per value, inserts
        # rows that leave out different columns (DEFAULT), lists of lists and
        # values of unknown type.
        fields = {field for payload in all_payloads for field in payload}
        specs = self.model_class._db_meta.column_types or {}
        renames = _field_columns(self.model_class)
        if any(len(payload) != len(fields) for payload in all_payloads) or any(
            not _binds_as_one_array(specs.get(renames.get(field, field), {}))
            for field in fields
        ):
            limit = max(1, PG_MAX_PARAMS // len(fields))
        batch_size = limit if batch_size is None else min(batch_size, limit)
        for index, deferred in enumerate(all_deferred):
            for relation, _, related, _ in deferred:
                if positions[id(related)] // batch_size >= index // batch_size:
                    raise _unsaved_related_error(relation)
        batches = list(
            zip(
                _batches(instances, batch_size),
                _batches(all_payloads, batch_size),
                _batches(all_deferred, batch_size),
                strict=True,
            )
        )

        pk_field = self._primary_key_field()
        pk_adapter = (
            TypeAdapter(self.model_class.model_fields[pk_field].annotation or Any)
            if pk_field is not None
            else None
        )
        outcomes: dict[int, _InsertOutcome] = {}

        def inserted_key(related: Model, target_field: str) -> Any:
            """The target value of a row an earlier statement inserted, as
            _related_key will read it once the call commits."""
            outcome = outcomes.get(id(related))
            if outcome is None:
                return None
            if target_field == pk_field and outcome.key is not _NO_KEY:
                value = outcome.key
            elif target_field in outcome.fields or (
                target_field == pk_field and outcome.persisted == "pk"
            ):
                value = getattr(related, target_field, None)
            else:
                return None
            return value if _pk_is_set(value) else None

        # Mark instances saved only once every batch has committed.
        batch_outcomes: list[list[_InsertOutcome]] = []
        unmatched = []
        committing = False
        try:
            async with _one_transaction(exec_client, len(batches)) as batch_client:
                for batch, payloads, deferred_refs in batches:
                    for payload, deferred in zip(payloads, deferred_refs):
                        for relation, column, related, target_field in deferred:
                            key = inserted_key(related, target_field)
                            if key is None:
                                raise _unsaved_related_error(relation)
                            payload[column] = key
                    query = InsertQuery(self.model_class).bulk_values(payloads)
                    result = await self._run_mutation(query, batch_client)
                    rows, keys_unmatched = _insert_outcomes(
                        payloads, result, pk_field, pk_adapter
                    )
                    batch_outcomes.append(rows)
                    for instance, outcome in zip(batch, rows):
                        outcomes.setdefault(id(instance), outcome)
                    if keys_unmatched:
                        unmatched.append(len(batch))
                committing = True
        except Exception as exc:
            # A deferred constraint fails at COMMIT, after every statement.
            if not committing:
                raise
            error = _mutation_error(exc)
            if error is exc:
                raise
            raise error from exc

        for instance, payload, deferred in zip(
            instances, all_payloads, all_deferred, strict=True
        ):
            for _, column, _, _ in deferred:
                values: dict[str, Any] = instance.__dict__  # pyright: ignore[reportAssignmentType] (https://github.com/microsoft/pyright/issues/11548)
                values[column] = payload[column]
                instance.__pydantic_fields_set__.add(column)
        for (batch, _, _), rows in zip(batches, batch_outcomes, strict=True):
            for instance, outcome in zip(batch, rows):
                outcome.apply(instance, pk_field)
        for count in unmatched:
            warnings.warn(
                f"bulk_create could not match generated keys to {count} inputs",
                RuntimeWarning,
                stacklevel=2,
            )

        return instances

    async def bulk_update(
        self,
        objects: Iterable[TModel],
        fields: Iterable[str],
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> int:
        """
        Bulk update multiple objects in one UPDATE statement.

        Each column's values bind as one array parameter, joined to the table
        with ``unnest``, so any number of objects fits PostgreSQL's limit of
        65,535 bind parameters; a list field's values bind as one array of
        array literals. Fields whose values cannot form one array, such as
        lists of lists, bind two parameters per object and column with CASE
        WHEN, so past about 32,000 objects per column they exceed it.
        Of objects whose primary keys PostgreSQL finds equal, the first one's
        values apply.

        Args:
            objects: Instances to update
            fields: Field names to update
            using: Database alias
            client: Optional database client

        Returns:
            Number of affected rows

        Examples:
            users = await User.filter(is_active=True).all()
            for user in users:
                user.login_count += 1
            await User.bulk_update(users, ["login_count"])
        """
        objects_list = list(objects)
        if not objects_list:
            return 0

        fields_list = list(fields)
        if not fields_list:
            raise ManagerError("bulk_update() requires at least one field")
        columns = dict.fromkeys(
            self.model_class._resolve_update_columns(fields_list, implicit=False)
        )

        pk_field = self._primary_key_field()
        if not pk_field:
            raise ManagerError("bulk_update() requires a primary key")

        pk_column = self.model_class._db_meta.field_metadata[pk_field].db_column

        exec_client = await _resolve_execution_client(using, client)

        # Build bulk_update payload
        column_map = _field_columns(self.model_class)
        bulk_entries: list[dict[str, Any]] = []
        written: list[tuple[TModel, dict[str, Any]]] = []
        for obj in objects_list:
            pk_value = getattr(obj, pk_field)
            if pk_value is None:
                continue

            _prepare_fk_columns(obj, columns)
            all_values = _dump_db_fields(obj)

            # Extract requested fields and map to db_column names
            values = {
                field_name: all_values[field_name]
                for field_name in columns
                if field_name in all_values
            }
            mapped_values = _serialize_column_values(
                values, column_map, _serialize_value_for_ir, map_first=False
            )

            if mapped_values:
                written.append((obj, values))
                bulk_entries.append(
                    {
                        "filters": {pk_column: pk_value},
                        "values": mapped_values,
                    }
                )

        if not bulk_entries:
            return 0

        column_types = _build_column_types(self.model_class)
        update_ir = ir.build_update_ir(
            table=self.model_class.get_table_name(),
            bulk_update=bulk_entries,
            column_types=column_types,
            column_db_types=_build_column_db_types(self.model_class),
            bind_types=_build_bind_types(self.model_class),
            model=_model_key(self.model_class),
        )

        result_bytes = await exec_client.execute(update_ir)
        result = msgpack.unpackb(result_bytes, raw=False)
        affected = int(result.get("affected", 0))
        if affected == len(bulk_entries):
            for obj, values in written:
                obj.model_fields_set.update(values)
        return affected
