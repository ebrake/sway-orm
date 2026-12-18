"""Model-bound query entry points.

Model classes delegate their query methods to a bound QueryManager.

Design:
    QueryManager is a thin proxy that creates Query instances.
    All actual functionality lives in Query and its mixins.
    Manager methods just return Query(model) with the appropriate method called.

Example:
    class User(Model):
        ...

    # All methods return Query objects or execute queries
    users = await User.all()
    user = await User.filter(id=1).get()
    new_user = await User.create(name="Alice")
"""

from collections.abc import Coroutine, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, cast, overload

from sway.core.wrapper import DatabaseError
from sway.exceptions import (
    ExclusionViolationError,
    IntegrityError,
    ManagerError,
    NotFoundError,
    UniqueViolationError,
)
from sway.models.registry import ensure_finalized
from sway.models.serializers import _derive_create_data
from sway.queries._result_set import _supports_capability
from sway.queries.base import (
    SupportsExecuteInSavepoint,
    _resolve_execution_client,
    _SavepointClient,
)
from sway.queries.select import Query

if TYPE_CHECKING:
    from sway.models.base import Model
    from sway.queries.base import SupportsExecute
    from sway.queries.typed import (
        FlatValuesListQuery,
        ValuesListQuery,
        ValuesQuery,
    )


TModel = TypeVar("TModel", bound="Model")


class QueryManager(Generic[TModel]):
    """Manager that provides Query access for a model.

    The manager creates a fresh Query for each operation.
    """

    def __init__(self, model_class: type[TModel]) -> None:
        self.model_class = model_class

    def _query(self) -> Query[TModel]:
        """Create a new Query for this model."""
        return Query(self.model_class)

    # --- Query building methods (return Query) ---

    def query(self) -> Query[TModel]:
        """Return a Query builder for this model."""
        return self._query()

    def filter(self, *args: Any, **kwargs: Any) -> Query[TModel]:
        """Filter by Q-expressions or field lookups."""
        return self._query().filter(*args, **kwargs)

    def exclude(self, *args: Any, **kwargs: Any) -> Query[TModel]:
        """Exclude rows matching conditions (NOT filter)."""
        return self._query().exclude(*args, **kwargs)

    def values(self, *fields: str) -> ValuesQuery[TModel]:
        """Return dicts instead of models."""
        return self._query().values(*fields)

    @overload
    def values_list(
        self, field: str, /, *, flat: Literal[True]
    ) -> FlatValuesListQuery[TModel]: ...

    @overload
    def values_list(
        self, *fields: str, flat: Literal[False] = ...
    ) -> ValuesListQuery[TModel]: ...

    @overload
    def values_list(
        self, *fields: str, flat: bool
    ) -> ValuesListQuery[TModel] | FlatValuesListQuery[TModel]: ...

    def values_list(self, *fields: str, flat: bool = False) -> Any:
        """Return tuples/lists instead of models."""
        return self._query().values_list(*fields, flat=flat)

    def distinct(self, distinct: bool = True) -> Query[TModel]:
        """Add DISTINCT to query."""
        return self._query().distinct(distinct)

    def join(self, *paths: str) -> Query[TModel]:
        """Eager load relations via JOIN."""
        return self._query().join(*paths)

    def prefetch(self, *paths: str) -> Query[TModel]:
        """Prefetch relations in separate queries."""
        return self._query().prefetch(*paths)

    def for_update(self) -> Query[TModel]:
        """Add FOR UPDATE lock."""
        return self._query().for_update()

    def for_share(self) -> Query[TModel]:
        """Add FOR SHARE lock."""
        return self._query().for_share()

    def order_by(self, *fields: str) -> Query[TModel]:
        """Order results by fields. Prefix with '-' for descending."""
        return self._query().order_by(*fields)

    def limit(self, value: int) -> Query[TModel]:
        """Limit number of results."""
        return self._query().limit(value)

    def offset(self, value: int) -> Query[TModel]:
        """Skip first N results."""
        return self._query().offset(value)

    def annotate(self, **annotations: Any) -> Query[TModel]:
        """Add aggregate annotations."""
        return self._query().annotate(**annotations)

    # --- Execution methods (delegate to Query) ---

    @overload
    def all(
        self,
        *,
        using: str | None = ...,
        client: SupportsExecute | None = ...,
        mode: Literal["models"] = ...,
    ) -> Coroutine[Any, Any, list[TModel]]: ...

    @overload
    def all(
        self,
        *,
        using: str | None = ...,
        client: SupportsExecute | None = ...,
        mode: str,
    ) -> Coroutine[Any, Any, Any]: ...

    def all(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        mode: str = "models",
    ) -> Coroutine[Any, Any, Any]:
        """Execute query and return all results.

        Args:
            using: Database alias
            client: Optional database client
            mode: Result mode ("models", "dict", "list", "msgpack")
        """
        q: Query[TModel] = self._query()
        if mode == "dict":
            q = q.values()
        elif mode == "list":
            q = q.values_list()
        elif mode == "msgpack":
            q._result_mode = "msgpack"
        return q.all(using=using, client=client)

    async def first(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel | None:
        """Return first result or None."""
        return await self._query().first(using=using, client=client)

    async def last(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> TModel | None:
        """Return last result or None."""
        return await self._query().last(using=using, client=client)

    async def get(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **filters: Any,
    ) -> TModel:
        """Return exactly one result. Raises NotFoundError/MultipleObjectsReturned."""
        q = self._query()
        if filters:
            q = q.filter(**filters)
        return await q.get(using=using, client=client)

    async def get_or_none(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **filters: Any,
    ) -> TModel | None:
        """Return one result or None. Raises MultipleObjectsReturned if many."""
        q = self._query()
        if filters:
            q = q.filter(**filters)
        return await q.get_or_none(using=using, client=client)

    async def get_or_create(
        self,
        *,
        defaults: dict[str, Any] | None = None,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **filters: Any,
    ) -> tuple[TModel, bool]:
        """Get existing object or create a new one.

        Args:
            defaults: Field values to use when creating (not for lookup)
            using: Database alias
            client: Optional database client
            **filters: Lookup conditions for finding existing object

        Returns:
            Tuple of (instance, created) where created is True if new object was made

        Protect the insert with a savepoint when the client implements
        `execute_in_savepoint`, as Sway transactions do. Retry the lookup
        after a unique or exclusion violation, preserving the original error
        if the retry lookup fails because the transaction is aborted, or
        finds no row.
        """
        try:
            return await self.get(using=using, client=client, **filters), False
        except NotFoundError:
            pass
        data = _derive_create_data(filters, defaults)
        if not data:
            raise ManagerError("get_or_create() requires field values or defaults")
        instance = self.model_class(**data)
        # Run the hooks outside the handler, unlike create(), so that a hook's
        # own unique violation is never mistaken for a lost insert race.
        await instance.pre_save(is_create=True, update_fields=None)
        executor = await _resolve_execution_client(using, client)
        insert_client = (
            _SavepointClient(cast(SupportsExecuteInSavepoint, executor))
            if _supports_capability(executor, "execute_in_savepoint")
            else executor
        )
        try:
            created = await self._query()._insert_new(
                instance, using=None, client=insert_client, in_place=False
            )
        except (UniqueViolationError, ExclusionViolationError) as exc:
            try:
                existing = await self.get_or_none(client=executor, **filters)
            except DatabaseError as lookup_error:
                if getattr(lookup_error.__cause__, "sqlstate", None) == "25P02":
                    raise exc from lookup_error
                raise
            if existing is None:
                raise
            return existing, False
        await created.post_save(is_create=True, update_fields=None)
        return created, True

    async def get_or_create_atomic(
        self,
        *,
        conflict: str | Sequence[str],
        defaults: dict[str, Any] | None = None,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **values: Any,
    ) -> tuple[TModel, bool]:
        """Insert or return the conflicting row in one statement on PostgreSQL 19+.

        ``conflict`` is a field name or a sequence of field names. They must be
        declared on the model when its database primary key is composite. They must be
        the columns of a non-deferrable unique constraint or of a non-partial
        unique index over plain columns. ``values`` accepts declared field
        names, not lookups. ``defaults`` overrides matching keys in the
        proposed row. Defaults and sequences can be evaluated even when the row
        already exists.

        ``pre_save`` runs before the attempt. ``post_save`` runs on creation.
        """
        ensure_finalized(self.model_class)
        fields = [conflict] if isinstance(conflict, str) else list(conflict)
        if not fields:
            raise ManagerError(
                "get_or_create_atomic() requires at least one conflict field"
            )
        declared = self.model_class._db_meta.field_metadata
        if any("__" in key and key not in declared for key in values):
            raise ManagerError(
                "get_or_create_atomic() only accepts direct field values"
            )

        instance = self.model_class(**(values | (defaults or {})))
        await instance.pre_save(is_create=True, update_fields=None)
        instance, created = await self._query()._insert_instance(
            instance,
            using=using,
            client=client,
            in_place=False,
            conflict_select=fields,
        )
        if created:
            await instance.post_save(is_create=True, update_fields=None)
        return instance, created

    async def exists(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> bool:
        """Check if any records match."""
        return await self._query().exists(using=using, client=client)

    async def count(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> int:
        """Count all records using SQL COUNT(*)."""
        return await self._query().count(using=using, client=client)

    async def sum(
        self,
        field: str,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> Any:
        """Calculate sum of field values."""
        return await self._query().sum(field, using=using, client=client)

    async def avg(
        self,
        field: str,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> Any:
        """Calculate average of field values."""
        return await self._query().avg(field, using=using, client=client)

    async def max(
        self,
        field: str,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> Any:
        """Get maximum field value."""
        return await self._query().max(field, using=using, client=client)

    async def min(
        self,
        field: str,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> Any:
        """Get minimum field value."""
        return await self._query().min(field, using=using, client=client)

    # --- Mutation methods (delegate to Query) ---

    async def create(
        self,
        *,
        instance: TModel | None = None,
        using: str | None = None,
        client: SupportsExecute | None = None,
        _skip_hooks: bool = False,
        **data: Any,
    ) -> TModel:
        """Create a new record in the database."""
        return await self._query().create(
            instance=instance,
            using=using,
            client=client,
            _skip_hooks=_skip_hooks,
            **data,
        )

    async def bulk_create(
        self,
        objects: Iterable[TModel | dict[str, Any]],
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        batch_size: int | None = None,
    ) -> list[TModel]:
        """Bulk insert multiple objects efficiently."""
        return await self._query().bulk_create(
            objects,
            using=using,
            client=client,
            batch_size=batch_size,
        )

    async def bulk_update(
        self,
        objects: Iterable[TModel],
        fields: Iterable[str],
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
    ) -> int:
        """Bulk update multiple objects with CASE WHEN."""
        return await self._query().bulk_update(
            objects,
            fields,
            using=using,
            client=client,
        )

    async def update_or_create(
        self,
        *,
        defaults: dict[str, Any] | None = None,
        using: str | None = None,
        client: SupportsExecute | None = None,
        **filters: Any,
    ) -> tuple[TModel, bool]:
        """Get existing object and update it, or create it if it does not exist.

        Args:
            defaults: Field values to use when creating or updating
            using: Database alias
            client: Optional database client
            **filters: Lookup conditions for finding existing object

        Returns:
            Tuple of (instance, created) where created is True if a new
            object was made.
        """
        try:
            obj = await self.get(using=using, client=client, **filters)
        except NotFoundError:
            create_data = _derive_create_data(filters, defaults)
            try:
                obj = await self.create(using=using, client=client, **create_data)
                return obj, True
            except IntegrityError:
                obj = await self.get(using=using, client=client, **filters)

        if not defaults:
            return obj, False

        for key, value in defaults.items():
            setattr(obj, key, value)

        saved_obj = await obj.save(
            client=client,
            using=using,
            update_fields=defaults.keys(),
        )
        return saved_obj, False

    async def upsert(self, *args: Any, **kwargs: Any) -> Any:
        """Not implemented yet."""
        # Future upsert and bulk conflict APIs must use validate_conflict_target.
        raise ManagerError("upsert() is not implemented yet")


__all__ = [
    "QueryManager",
]
