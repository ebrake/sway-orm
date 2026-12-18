"""Condition class representing a single WHERE clause comparison.

Condition is the leaf node of the filter tree. It represents a single
comparison like "age >= 18" or "name LIKE '%alice%'".

Attributes:
    field: Python field name (e.g., "age")
    operator: SQL operator ("=", ">", "LIKE", "IN", "IS NULL", etc.)
    value: Comparison value (can be None for IS NULL)
    column: Database column name (may differ from field if db_column set)
    escape: Optional LIKE escape character for pattern filters
    not_null: The column is NOT NULL and belongs to the queried table

Operators:
    "="        → Equality
    ">", ">="  → Greater than
    "<", "<="  → Less than
    "LIKE"     → Pattern match (case-sensitive)
    "ILIKE"    → Pattern match (case-insensitive, PostgreSQL)
    "IN"       → Value in list
    "BETWEEN"  → Range (value is [low, high])
    "IS NULL"  → NULL check
    "IS NOT NULL" → NOT NULL check
    "ARRAY_CONTAINS"     → Array holds every given element
    "ARRAY_CONTAINED_BY" → Every stored element is among the given ones
    "ARRAY_OVERLAP"      → At least one element in common

Creation:
    Conditions are typically created via Field comparison operators:
        User.name == "Alice"  → Condition("name", "=", "Alice")
        User.age >= 18        → Condition("age", ">=", 18)

    Or via lookups module:
        _build_lookup_conditions(User, "name", "contains", "alice", meta)
        → Condition("name", "LIKE", "%alice%")

IR Format:
    to_ir() returns dict for Rust codec. For a LIKE condition with an
    escape character:
    {
        "type": "condition",
        "field": "name",
        "op": "LIKE",
        "value": "A\\_%",
        "column": "name",
        "escape": "\\"
    }
"""

from typing import Any
from uuid import UUID

from sway.core import ir
from sway.core._parameters import UUIDStrings
from sway.core.ir import FilterNode
from sway.core.types import _BUILTIN_TYPE_REGISTRY, TYPE_REGISTRY, serialize_value
from sway.core.wrapper import serialize_filter_list


class Condition:
    """Represents a filter condition."""

    def __init__(
        self,
        field: str,
        operator: str,
        value: Any,
        *,
        column: str | None = None,
        escape: str | None = None,
        not_null: bool = False,
    ):
        self.field = field
        self.operator = operator
        self.value = value
        self.column = column or field
        self.escape = escape
        self.not_null = not_null

    def to_ir(self) -> FilterNode:
        """Convert to IR format expected by the Rust codec.

        Values are serialized via TYPE_REGISTRY so that date, UUID, Decimal
        etc. are converted to msgpack-safe representations before hitting
        the IR dict.
        """
        if (
            self.operator == "IN"
            and type(self.value) is list
            and serialize_filter_list is not None
        ):
            native = (
                bool(self.value)
                and type(self.value[0]) is UUID
                and TYPE_REGISTRY.get(UUID) is _BUILTIN_TYPE_REGISTRY[UUID]
                and all(type(item) is UUID for item in self.value)
            )
            value = serialize_filter_list(
                self.value, serialize_value, TYPE_REGISTRY, _BUILTIN_TYPE_REGISTRY
            )
            if native:
                value = UUIDStrings(value, self.value)
        else:
            value = serialize_value(self.value)
        return ir.filter_condition(
            field=self.field,
            operator=self.operator,
            value=value,
            column=self.column,
            escape=self.escape,
            not_null=self.not_null,
        )


__all__ = ["Condition"]
