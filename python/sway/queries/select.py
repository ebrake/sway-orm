"""SELECT query builder with Django-style fluent interface.

This module provides the Query class - the primary way to build SELECT queries
in Sway. Query objects are immutable: each method returns a new Query instance.

Architecture:
    Query inherits from multiple mixins that provide different capabilities:
        FilteringMixin: filter(), exclude()
        PaginationMixin: limit(), offset(), order_by(), distinct(), values()
        JoiningMixin: join(), prefetch()
        AggregationMixin: annotate(), group_by(), having(), count(), sum()
        ExecutionMixin: fetch_all(), fetch_models(), exists(), all()
        MutationMixin: update(), delete(), increment()
        DebugMixin: sql(), explain(), union()

Immutability:
    All methods return new Query instances via _clone(). The original is unchanged.

    base = User.filter(active=True)
    admins = base.filter(role="admin")  # base is unchanged
    users = base.filter(role="user")    # base is unchanged

State Attributes:
    _filter_chain: Immutable chain of WHERE filters
    _limit_value: LIMIT value
    _offset_value: OFFSET value
    _order_by_fields: List of (field, direction) tuples
    _selected_fields: Explicit field list or None for all
    _distinct: DISTINCT flag
    _join_specs: JOIN descriptors
    _annotations: Annotation aliases {alias: Aggregate | scalar expression}
    _group_by_fields: GROUP BY columns
    _lock_type: "update" | "share" | None for row locking

Execution:
    to_ir() converts Query state to dict (Intermediate Representation).
    IR is serialized to MessagePack and sent to Rust for SQL generation.

    The IR includes column_types (ColumnTypeSpec dicts per column)
    which enables type-aware decoding in Rust without expensive type_info() calls.

Example:
    query = (
        User
        .filter(status="active")
        .exclude(role="bot")
        .order_by("-created_at")
        .limit(10)
    )
    ir = query.to_ir()
    # {"table": "user", "columns": [...], "col_types": {"id": "int", ...}, ...}
"""

from collections.abc import Iterator
from typing import Any, Generic, Self, TypeVar

from sway.core import ir
from sway.models.lookups import _resolve_related_field
from sway.models.registry import ensure_finalized
from sway.models.utils import _unwrap_optional
from sway.queries.base import _model_key
from sway.queries.expressions import (
    _coerce_expression,
    _is_scalar_annotation,
    _map_expression_columns,
    _resolve_column_name,
)
from sway.queries.joins import _JoinDescriptor
from sway.queries.mixins import (
    AggregationMixin,
    DebugMixin,
    ExecutionMixin,
    FilteringMixin,
    JoiningMixin,
    MutationMixin,
    PaginationMixin,
)
from sway.queries.mixins.joining import _POSTGRES_IDENTIFIER_BYTES
from sway.queries.q import FilterChain, finish_filter
lazy from sway.models.base import _AGGREGATE_DESTINATION_KINDS, Model

TModel = TypeVar("TModel", bound="Model")


def _contains_raw_sql(node: Any) -> bool:
    if isinstance(node, list):
        return any(_contains_raw_sql(arg) for arg in node)
    if not isinstance(node, dict) or node.get("type") == "value":
        return False
    return node.get("type") == "raw" or any(
        _contains_raw_sql(child) for child in node.values()
    )


class Query(
    FilteringMixin[TModel],
    PaginationMixin[TModel],
    JoiningMixin[TModel],
    AggregationMixin[TModel],
    ExecutionMixin[TModel],
    MutationMixin[TModel],
    DebugMixin[TModel],
    Generic[TModel],
):
    """
    Query builder for SELECT operations.

    Combines all query capabilities through mixins:
    - FilteringMixin: filter, exclude
    - PaginationMixin: limit, offset, order_by, distinct, values, values_list
    - JoiningMixin: join, prefetch
    - AggregationMixin: annotate, group_by, having, count, sum, avg, max, min
    - ExecutionMixin: fetch_all, fetch_one, fetch_models, exists, all
    - MutationMixin: update, delete, increment
    - DebugMixin: sql, query, explain, union, union_all
    """

    def __init__(self, model_class: type[TModel]):
        ensure_finalized(model_class)
        self.model_class = model_class
        # Filtering state
        self._filter_chain: FilterChain | None = None
        # Pagination state
        self._limit_value: int | None = None
        self._offset_value: int | None = None
        self._order_by_fields: list[tuple[str, str]] = []
        self._selected_fields: list[str] | None = None
        self._distinct: bool = False
        self._result_mode: str | None = None
        self._values_flat: bool = False
        # Joining state
        self._join_specs: list[_JoinDescriptor] = []
        self._prefetch_paths: list[str] = []
        # Aggregation state
        self._annotations: dict[str, Any] = {}
        self._group_by_fields: list[str] = []
        self._having: FilterChain | None = None
        # Union state
        self._unions: list[tuple[bool, Query]] = []
        # Locking state (FOR UPDATE / FOR SHARE)
        self._lock_type: str | None = None
        self._retry_safe = False
        # Shortcut query flags (count / exists)
        self._count: bool = False
        self._exists: bool = False

    def _clone(self) -> Self:
        """Create a copy of this query."""
        clone = self.__class__(self.model_class)
        # Filtering
        clone._filter_chain = self._filter_chain
        # Pagination
        clone._limit_value = self._limit_value
        clone._offset_value = self._offset_value
        clone._order_by_fields = list(self._order_by_fields)
        clone._selected_fields = (
            None if self._selected_fields is None else list(self._selected_fields)
        )
        clone._distinct = self._distinct
        clone._result_mode = self._result_mode
        clone._values_flat = self._values_flat
        # Joining
        clone._join_specs = list(self._join_specs)
        clone._prefetch_paths = list(self._prefetch_paths)
        # Aggregation
        clone._annotations = dict(self._annotations)
        clone._group_by_fields = list(self._group_by_fields)
        clone._having = self._having
        # Union
        clone._unions = list(self._unions)
        # Locking
        clone._lock_type = self._lock_type
        clone._retry_safe = self._retry_safe
        # Shortcut flags
        clone._count = self._count
        clone._exists = self._exists
        return clone

    def select(self, *fields: str) -> Self:
        """Specify fields to select."""
        if not fields:
            raise ValueError("select() requires at least one column name")
        clone = self._clone()
        clone._selected_fields = list(fields)
        return clone

    def retry_safe(self) -> Self:
        """Allow one retry on disconnect for this side-effect-free SELECT.

        The caller must ensure the entire query is safe to repeat. Sway
        skips retries for row locks, writes and transactional execution.
        """
        clone = self._clone()
        clone._retry_safe = True
        return clone

    def for_update(self) -> Self:
        """Add FOR UPDATE lock to query.

        Locks selected rows for update, preventing other transactions
        from modifying them until the current transaction commits.


        Returns:
            Query with FOR UPDATE lock

        Examples:
            async with atomic():
                user = await User.filter(id=1).for_update().first()
                user.balance -= 100
                await user.save()
        """
        clone = self._clone()
        clone._lock_type = "update"
        return clone

    def for_share(self) -> Self:
        """Add FOR SHARE lock to query.

        Locks selected rows for reading, preventing other transactions
        from modifying them (but allowing reads) until the current
        transaction commits.


        Returns:
            Query with FOR SHARE lock

        Examples:
            async with atomic():
                users = await User.filter(status="active").for_share().all()
                # Other transactions can read but not modify these rows
        """
        clone = self._clone()
        clone._lock_type = "share"
        return clone

    def _base_ir_ref(self, column: str) -> str:
        table = self.model_class.get_table_name()
        if column.startswith(f"{table}."):
            return f"{table}.{column}"
        return column

    def _ir_ref(self, field: str, join_specs: dict[str, _JoinDescriptor]) -> str:
        related = _resolve_related_field(self.model_class, field)
        if related is None:
            column = self._column_for_field(field)
            # Keep an explicit table qualifier unless it names a literal db_column.
            if (
                column == field
                and column not in self.model_class._db_meta.reverse_column_map
            ):
                return column
            return self._base_ir_ref(column)
        path = "__".join(name for name, _ in related.joins)
        return f"{join_specs[path].alias}.{related.column_meta.db_column}"

    def _grouped_ir_ref(
        self, field: str, join_specs: dict[str, _JoinDescriptor]
    ) -> str:
        ref = self._ir_ref(field, join_specs)
        if (
            ref in self._annotations
            and _resolve_related_field(self.model_class, field) is None
            and ref == self._column_for_field(field)
        ):
            return f"{self.model_class.get_table_name()}.{ref}"
        return ref

    def _output_label(self, field: str) -> str:
        """Result label of a grouped query's projected field: the relation
        path for a related field, the field name for a base column."""
        if _resolve_related_field(self.model_class, field) is not None:
            return field
        if field in self.model_class._db_meta.field_metadata:
            return field
        rmap = self.model_class._db_meta.reverse_column_map or {}
        return rmap.get(field, field)

    def _is_grouped(self) -> bool:
        """Whether the query aggregates or groups, so SQL returns grouped rows."""
        return bool(self._group_by_fields or self._aggregate_annotations())

    def _implicit_join_fields(self) -> list[str]:
        """Fields whose relation paths the query joins without an explicit
        join(): group keys, aggregate inputs and ordering fields. Annotation
        aliases and random ordering are not fields."""
        fields = [
            field
            for field in self._group_by_fields
            if not _is_scalar_annotation(self._annotations.get(field))
        ]
        for agg_obj in self._aggregate_annotations().values():
            if hasattr(agg_obj, "to_ir"):
                input_field = agg_obj.to_ir().get("field")
                if input_field is not None:
                    fields.append(input_field)
        fields.extend(
            field
            for field, _direction in self._order_by_fields
            if field != "?" and field not in self._annotations
        )
        return fields

    def _own_join_specs(self) -> dict[str, _JoinDescriptor]:
        """Explicit and filter joins, plus the joins that group keys,
        aggregate inputs and ordering fields need."""
        specs = {descriptor.path: descriptor for descriptor in self._join_specs}
        for field in self._implicit_join_fields():
            related = _resolve_related_field(self.model_class, field)
            if related is None:
                continue
            path = "__".join(name for name, _ in related.joins)
            if path not in specs:
                self._compute_join_descriptors(path, specs)
        return specs

    def _branches(self) -> Iterator[Query[Any]]:
        yield self
        for _, branch in self._unions:
            yield from branch._branches()

    def _union_join_paths(self) -> tuple[str, ...]:
        """Collect shared relation paths in projection order for a UNION."""
        paths: dict[str, None] = {}
        for branch in self._branches():
            if branch.model_class is not self.model_class or branch._is_grouped():
                return ()
            paths.update(dict.fromkeys(branch._own_join_specs()))
        return tuple(paths)

    def _planned_join_specs(
        self, paths: tuple[str, ...] | None = None
    ) -> dict[str, _JoinDescriptor]:
        specs = self._own_join_specs()
        if paths is None and self._unions:
            paths = self._union_join_paths()
        if not paths:
            return specs
        # Existing descriptors may already be referenced by a filter.
        for path in paths:
            if path not in specs:
                self._compute_join_descriptors(path, specs)
        return {path: specs[path] for path in paths}

    def _projection_fields(self) -> list[str]:
        if self._selected_fields is not None:
            if not self._selected_fields:
                raise ValueError("SELECT query must include at least one column")
            return [
                name
                for name in self._selected_fields
                if not _is_scalar_annotation(self._annotations.get(name))
            ]

        fields = []
        for field_name, field_info in self.model_class.model_fields.items():
            if getattr(field_info, "db_reverse_fk", None) or getattr(
                field_info, "db_m2m", False
            ):
                continue
            # Select the physical FK column instead of the relation field.
            if field_info.annotation is not None:
                inner_type, _ = _unwrap_optional(field_info.annotation)
                if isinstance(inner_type, type) and issubclass(inner_type, Model):
                    continue
            fields.append(field_name)
        return fields

    def _grouped_labels(
        self, join_specs: dict[str, _JoinDescriptor]
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return SQL aliases by column reference and original long labels by alias."""
        labels: dict[str, str] = {}
        for field in self._group_by_fields:
            if _is_scalar_annotation(self._annotations.get(field)):
                if (
                    self._selected_fields is not None
                    and field not in self._selected_fields
                ):
                    raise ValueError(
                        f"group_by({field!r}) refers to an annotation that is not "
                        "selected; include it in values()/values_list()"
                    )
                continue
            label = self._output_label(field)
            if label in self._annotations:
                raise ValueError(
                    f"Annotation alias {label!r} duplicates a group_by() column; "
                    "choose another name"
                )
            labels.setdefault(self._grouped_ir_ref(field, join_specs), label)
        if not self._aggregate_annotations():
            for field in self._projection_fields():
                labels.setdefault(
                    self._grouped_ir_ref(field, join_specs), self._output_label(field)
                )

        taken = set(labels.values()) | self._annotations.keys()
        restored: dict[str, str] = {}
        alias_number = 0
        for ref, label in labels.items():
            if len(label.encode("utf-8")) <= _POSTGRES_IDENTIFIER_BYTES:
                continue
            alias = f"_sway_k{alias_number}"
            while alias in taken:
                alias_number += 1
                alias = f"_sway_k{alias_number}"
            taken.add(alias)
            labels[ref] = alias
            restored[alias] = label
        return labels, restored

    def _primary_key_columns(self) -> tuple[str, ...]:
        meta = self.model_class._db_meta
        return meta.primary_key or ((meta.pk_column,) if meta.pk_column else ())

    def _mutation_scope(self) -> dict[str, Any]:
        if self._limit_value is not None or self._offset_value is not None:
            raise ValueError("Cannot mutate a sliced query (limit or offset)")
        if self._order_by_fields:
            raise ValueError("Cannot mutate an ordered query")
        if self._unions or self._is_grouped() or self._having:
            raise ValueError("Cannot mutate a union or grouped query")
        if not self._join_specs or (tree := self._build_filter_tree()) is None:
            return {}
        aliases: set[str] = set()
        nodes = [tree]
        while nodes:
            node = nodes.pop()
            if node["type"] == "condition":
                prefix, dot, _ = (
                    node.get("column") or node.get("field") or ""
                ).partition(".")
                if dot:
                    aliases.add(prefix)
            elif node["type"] == "not":
                nodes.append(node["condition"])
            else:
                nodes.extend(node["conditions"])

        # Parents precede children, so walk backwards to include each ancestor.
        paths: set[str] = set()
        for spec in reversed(self._join_specs):
            if spec.alias in aliases or spec.path in paths:
                paths.add(spec.path)
                if spec.parent_path:
                    paths.add(spec.parent_path)
        joins = [spec for spec in self._join_specs if spec.path in paths]
        if not joins:
            return {}

        keys = self._primary_key_columns()
        if not keys:
            raise ValueError("Joined mutations require a primary key")
        return {
            "joins": self._join_specs_to_ir(joins),
            "project_joins": False,
            "mutation_keys": list(keys),
            "column_types": self._column_types_for_query(joins),
            "bind_types": self._bind_types_for_query(joins),
            "column_db_types": self._column_db_types_for_query(joins),
        }

    def _column_types_for_query(
        self, join_specs: list[_JoinDescriptor]
    ) -> dict[str, dict] | None:
        """Return base and joined column type specs keyed by SQL/result column names."""
        base_types = self.model_class._db_meta.column_types or {}
        column_types: dict[str, dict] = dict(base_types)

        for descriptor in join_specs:
            target_types = descriptor.target_model._db_meta.column_types or {}
            for _field, column in descriptor.columns:
                spec = target_types.get(column)
                if spec is None:
                    continue
                column_types[f"{descriptor.alias}.{column}"] = spec

        return column_types or None

    def _text_column_refs(
        self, join_specs: list[_JoinDescriptor], *, for_models: bool
    ) -> list[str]:
        def wire_columns(model: type[Model]) -> frozenset[str]:
            metadata = model._db_meta
            return metadata.model_wire_columns if for_models else metadata.text_columns

        columns = set(wire_columns(self.model_class))
        for descriptor in join_specs:
            target_columns = wire_columns(descriptor.target_model)
            columns.update(
                f"{descriptor.alias}.{column}"
                for _, column in descriptor.columns
                if column in target_columns
            )
        return sorted(columns)

    def _bind_types_for_query(
        self, join_specs: list[_JoinDescriptor]
    ) -> dict[str, dict] | None:
        """Return base and joined binding-only type hints keyed by SQL column
        reference ("alias.column" for joined columns, as filters name them)."""
        bind_types = dict(self.model_class._db_meta.bind_types or {})

        for descriptor in join_specs:
            target_hints = descriptor.target_model._db_meta.bind_types or {}
            for _field, column in descriptor.columns:
                hint = target_hints.get(column)
                if hint is not None:
                    bind_types[f"{descriptor.alias}.{column}"] = hint

        return bind_types or None

    def _column_db_types_for_query(
        self, join_specs: list[_JoinDescriptor]
    ) -> dict[str, str] | None:
        """Return base and joined db_type overrides keyed by SQL column
        reference ("alias.column" for joined columns, as filters name them)."""
        column_db_types = dict(self.model_class._db_meta.column_db_types or {})

        for descriptor in join_specs:
            target_db_types = descriptor.target_model._db_meta.column_db_types or {}
            for _field, column in descriptor.columns:
                db_type = target_db_types.get(column)
                if db_type is not None:
                    column_db_types[f"{descriptor.alias}.{column}"] = db_type

        return column_db_types or None

    def to_ir(self) -> dict[str, Any]:
        """Convert query to IR format for Rust execution."""
        return self._build_ir(for_models=self._result_mode is None)

    def _rows_are_unique(self) -> bool:
        """Forward FK joins preserve uniqueness when the full base key is selected."""
        if self._unions or self._is_grouped():
            return False
        keys = self._primary_key_columns()
        if not keys:
            return False
        # Set-returning SQL can repeat a base key in the projection.
        if any(
            _contains_raw_sql(_coerce_expression(obj)._expr)
            for alias, obj in self._annotations.items()
            if self._selected_fields is None or alias in self._selected_fields
        ):
            return False
        if self._selected_fields is None or self._will_append_pk(
            for_models=self._result_mode is None
        ):
            return True
        columns = {self._column_for_field(field) for field in self._selected_fields}
        return all(key in columns for key in keys)

    def _will_append_pk(self, *, for_models: bool) -> bool:
        pk_column = self.model_class._db_meta.pk_column
        return (
            for_models
            and pk_column is not None
            and self._primary_key_columns() == (pk_column,)
            and self._can_append_pk(pk_column)
        )

    def _can_append_pk(self, pk_column: str) -> bool:
        """Check whether every UNION branch can add the same key column.

        Annotated branches are ineligible: aggregates replace the selected
        columns in SQL, so only some branches would gain the key.
        """
        for branch in self._branches():
            if (
                branch.model_class is not self.model_class
                or branch._selected_fields is None
                or branch._group_by_fields
                or branch._annotations
                or any(
                    branch._column_for_field(field) == pk_column
                    for field in branch._selected_fields
                )
            ):
                return False
        return True

    def _union_projects_joins(
        self, for_models: bool, *, append_pk: bool = False
    ) -> bool:
        """Check whether every UNION branch can project its joined columns."""
        for branch in self._branches():
            if branch._selected_fields is not None:
                if not for_models:
                    return False
                # Forward FK joins add only one set of values per base key.
                if (
                    branch._distinct
                    and not append_pk
                    and not any(
                        branch._column_for_field(field)
                        == branch.model_class._db_meta.pk_column
                        for field in branch._selected_fields
                    )
                ):
                    return False
        return True

    def _aggregate_annotations(self) -> dict[str, Any]:
        return {
            alias: obj
            for alias, obj in self._annotations.items()
            if not _is_scalar_annotation(obj)
        }

    def _has_aggregate_annotations(self) -> bool:
        for branch in self._branches():
            if branch._aggregate_annotations():
                return True
        return False

    def _build_ir(
        self,
        *,
        for_models: bool,
        append_pk: bool | None = None,
        project_joins: bool | None = None,
        union_join_paths: tuple[str, ...] | None = None,
        result_kinds: bool | None = None,
    ) -> dict[str, Any]:
        table_name = self.model_class.get_table_name()

        # Scalar annotations (Coalesce/Greatest/F-arithmetic) are emitted through
        # `annotations`, not `cols`; aggregates go through `aggregates`.
        scalar_annotations = {
            alias: obj
            for alias, obj in self._annotations.items()
            if _is_scalar_annotation(obj)
        }
        aggregate_annotations = self._aggregate_annotations()
        grouped = self._is_grouped()
        if scalar_annotations and not grouped:
            # Ordinary projections still use physical column labels.
            for meta in self.model_class._db_meta.field_metadata.values():
                if meta.db_column in scalar_annotations:
                    raise ValueError(
                        f"annotate() alias {meta.db_column!r} conflicts with a model "
                        "column; choose another name"
                    )

        fields = self._projection_fields()
        pk_column = self.model_class._db_meta.pk_column
        if append_pk is None:
            append_pk = self._will_append_pk(for_models=for_models)
        if project_joins is None:
            project_joins = self._union_projects_joins(for_models, append_pk=append_pk)
        if union_join_paths is None and self._unions:
            union_join_paths = self._union_join_paths() if project_joins else ()
        join_specs = self._planned_join_specs(union_join_paths)
        emitted_annotations = (
            list(scalar_annotations)
            if self._selected_fields is None
            else list(
                dict.fromkeys(
                    field
                    for field in self._selected_fields
                    if field in scalar_annotations
                )
            )
        )

        order_by = []
        for field, direction in self._order_by_fields:
            if field in scalar_annotations and field not in emitted_annotations:
                raise ValueError(
                    f"order_by({field!r}) refers to an annotation that is not "
                    "selected; include it in values()/values_list()"
                )
            if field == "?" or field in self._annotations:
                order_by.append((field, direction))
                continue

            related = _resolve_related_field(self.model_class, field)
            if related is None:
                column = self._column_for_field(field)
                ref = (
                    f"{table_name}.{column}"
                    if column in self._annotations
                    else self._base_ir_ref(column)
                )
            else:
                projected_group_key = field in self._group_by_fields and (
                    bool(aggregate_annotations) or field in fields
                )
                if not project_joins and self._unions and not projected_group_key:
                    raise ValueError(
                        "ordering a union by a related field needs the default projection"
                    )
                if (
                    self._distinct
                    and not project_joins
                    and not grouped
                    and not self._count
                    and not self._exists
                ):
                    raise ValueError(
                        f"Cannot order by related field {field!r} with distinct() "
                        "and an explicit projection"
                    )
                path = "__".join(name for name, _ in related.joins)
                ref = f"{join_specs[path].alias}.{related.column_meta.db_column}"
            order_by.append((ref, direction))

        if grouped:
            for field in fields:
                if (
                    field not in self._group_by_fields
                    and field not in self._annotations
                    and _resolve_related_field(self.model_class, field) is not None
                ):
                    raise ValueError(
                        f"Related field {field!r} must be in group_by() to be "
                        "returned by an aggregate query"
                    )
            db_columns = [
                field
                if field in self._annotations
                else self._grouped_ir_ref(field, join_specs)
                for field in fields
            ]
        else:
            db_columns = [
                self._base_ir_ref(self._column_for_field(field)) for field in fields
            ]
        if append_pk and pk_column is not None:
            db_columns.append(self._base_ir_ref(pk_column))

        # Build filter_tree
        final_filter_tree = self._build_filter_tree()

        # Convert aggregate annotations to aggregates IR format
        aggregates_ir = None
        if aggregate_annotations:
            aggregates_ir = []
            for alias, agg_obj in aggregate_annotations.items():
                if not hasattr(agg_obj, "to_ir"):
                    raise TypeError(f"annotate() received non-expression: {agg_obj!r}")
                agg_spec = agg_obj.to_ir()
                func_name = agg_spec.get("func", "").lower()
                input_field = agg_spec.get("field")
                agg_ir: dict[str, Any] = {
                    "op": func_name,
                    "field": self._ir_ref(input_field, join_specs)
                    if input_field is not None
                    else None,
                    "alias": alias,
                }
                if agg_spec.get("distinct"):
                    agg_ir["distinct"] = True
                aggregates_ir.append(agg_ir)

        annotations_ir = None
        if emitted_annotations:
            annotations_ir = []
            for alias in emitted_annotations:
                obj = scalar_annotations[alias]
                node = _coerce_expression(obj)._expr
                annotations_ir.append(
                    {
                        "alias": alias,
                        "expr": _map_expression_columns(
                            node,
                            lambda name: _resolve_column_name(name, self.model_class),
                        ),
                    }
                )

        group_by_columns = [
            field
            if _is_scalar_annotation(self._annotations.get(field))
            else self._grouped_ir_ref(field, join_specs)
            for field in self._group_by_fields
        ]
        output_labels = self._grouped_labels(join_specs)[0] if grouped else None
        descriptors = list(join_specs.values())
        text_labels: list[str] = []
        destination_kinds: dict[str, str] = {}
        if for_models and result_kinds and aggregate_annotations:
            metadata = self.model_class._db_meta
            for alias in aggregate_annotations:
                destination = metadata.field_metadata.get(
                    metadata.reverse_column_map.get(alias, alias)
                )
                if destination is None:
                    continue
                if destination.db_column in metadata.model_wire_columns:
                    text_labels.append(alias)
                    continue
                kind = next(
                    (
                        kind
                        for annotation, kind in _AGGREGATE_DESTINATION_KINDS.items()
                        if destination.python_type is annotation
                    ),
                    None,
                )
                if kind is None:
                    text_labels.append(alias)
                else:
                    destination_kinds[alias] = kind

        # Keep chained operations in order. A union supplied as a right-hand
        # operand remains a nested query with its own ordering and limits.
        unions = [
            (
                all_rows,
                branch._build_ir(
                    for_models=for_models,
                    append_pk=append_pk,
                    project_joins=project_joins,
                    union_join_paths=union_join_paths,
                    result_kinds=result_kinds,
                ),
            )
            for all_rows, branch in self._unions
        ]

        payload = ir.build_select_ir(
            table=table_name,
            columns=db_columns,
            column_types=self._column_types_for_query(descriptors),
            result_kinds=result_kinds,
            text_columns=(
                self._text_column_refs(descriptors, for_models=for_models)
                if result_kinds
                else None
            ),
            text_labels=text_labels,
            destination_kinds=destination_kinds,
            bind_types=self._bind_types_for_query(descriptors),
            column_db_types=self._column_db_types_for_query(descriptors),
            model=_model_key(self.model_class),
            column_mappings=None,
            output_labels=output_labels or None,
            filter_tree=final_filter_tree,
            distinct=self._distinct or None,
            limit=self._limit_value,
            offset=self._offset_value,
            order_by=order_by or None,
            joins=self._join_specs_to_ir(descriptors) or None,
            project_joins=False if join_specs and not project_joins else None,
            group_by=group_by_columns or None,
            having=finish_filter(self._having),
            aggregates=aggregates_ir,
            annotations=annotations_ir,
            lock=self._lock_type,
            pk_column=pk_column if join_specs else None,
            union_query=unions[0][1] if unions else None,
            union_all=True if unions and unions[0][0] else None,
            union_tail=unions[1:],
            count=self._count or None,
            exists=self._exists or None,
        )
        if self._retry_safe and not any(q._lock_type for q in self._branches()):
            payload["retry_safe"] = True
        return payload


__all__ = ["Query"]
