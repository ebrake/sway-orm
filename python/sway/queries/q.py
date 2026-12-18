"""Q-expressions for complex boolean filter logic (AND/OR/NOT).

Q objects allow building complex WHERE clauses that cannot be expressed
with simple keyword arguments. They support boolean operators &, |, ~.

Basic Usage:
    Q(age__gte=18)          → age >= 18
    Q(name="Alice")         → name = 'Alice'
    Q(status__in=["a","b"]) → status IN ('a', 'b')

FK Traversal:
    Q(user__age__gte=18)    → JOIN user, WHERE user.age >= 18
    Q(author__name="Bob")   → JOIN author, WHERE author.name = 'Bob'

Combining with AND:
    Q(age__gte=18) & Q(status="active")
    → age >= 18 AND status = 'active'

Combining with OR:
    Q(role="admin") | Q(role="moderator")
    → role = 'admin' OR role = 'moderator'

Negation with NOT:
    ~Q(status="banned")
    → NOT (status = 'banned')

Complex Nesting:
    Q(age__gte=18) & (Q(status="active") | Q(premium=True))
    → age >= 18 AND (status = 'active' OR premium = true)

Implementation:
    Q stores either:
    - _kwargs: dict of field lookups (leaf node)
    - _op + _children: boolean operation with child Q objects

    to_filter_node(model_class, query) converts the Q tree to FilterNode
    IR format that Rust understands. If query is provided and FK paths are used,
    JOINs are automatically added to the query.

Usage in Queries:
    User.filter(Q(age__gte=18) | Q(premium=True))
    User.filter(Q(status="active"), name__startswith="A")  # mixed
    User.exclude(Q(role="bot") | Q(status="banned"))
    Post.filter(user__age__gte=18)  # FK traversal with auto-JOIN
"""

from typing import TYPE_CHECKING, Any

from sway.core.ir import FilterNode, filter_and, filter_not, filter_or
from sway.core.types import _BUILTIN_TYPE_REGISTRY, TYPE_REGISTRY
from sway.core.wrapper import _finish_filter, _resolve_filter
from sway.models.lookups import _build_lookup_conditions, _resolve_lookup

if TYPE_CHECKING:
    from sway.models.base import Model

# Bound expansion before packing. The SQL builder enforces the same limits
# across the complete WHERE or HAVING, including multiple Q expressions.
_MAX_FILTER_CONDITIONS = 16_384
_MAX_FILTER_DEPTH = 32


class Q:
    """
    Q-expression for building complex filter conditions with AND/OR/NOT logic.

    Usage:
        Q(age__gte=18) & Q(status="active")
        Q(age__gte=18) | Q(premium=True)
        ~Q(status="banned")
        Q(age__gte=18) & (Q(status="active") | Q(status="premium"))
    """

    _node: FilterNode | None
    _kwargs: dict[str, Any]
    _op: str | None
    _children: list[Q]

    def __init__(self, *args: Any, **kwargs: Any):
        """
        Create a Q expression from conditions.

        Args:
            **kwargs: Field lookups (e.g., age__gte=18, name__contains="John")
        """
        self._op = None
        self._children = []

        if args and not kwargs:
            # Q(condition_node) - wrap existing FilterNode
            if len(args) == 1 and isinstance(args[0], dict):
                self._node = args[0]
                self._kwargs = {}
            else:
                raise ValueError(
                    "Q() with positional args must receive a single FilterNode dict"
                )
        elif not args and kwargs:
            # Q(age=18, status="active") - build from kwargs
            self._node = None
            self._kwargs = kwargs
        elif not args and not kwargs:
            # Q() - empty, will be filtered out
            self._node = None
            self._kwargs = {}
        else:
            raise ValueError(
                "Q() accepts either positional FilterNode or keyword lookups, not both"
            )

    def _ensure_node(
        self,
        model_class: type[Model] | None = None,
        query: Any = None,
    ) -> FilterNode | None:
        """Convert kwargs to FilterNode if needed.

        Args:
            model_class: Model class for field resolution
            query: Optional query object for adding JOINs when FK paths are used
        """
        if self._node is not None:
            return self._node
        if not self._kwargs:
            return None

        if model_class is None:
            raise ValueError(
                "Q expression with kwargs requires model_class to resolve fields"
            )

        conditions: list[FilterNode] = []

        for key, value in self._kwargs.items():
            # e.g. "name__icontains", or "user__age__gte" through FK relations
            resolved, lookup = _resolve_lookup(model_class, key)
            column_meta = resolved.column_meta

            qualified_column = None
            if resolved.joins:
                join_path = "__".join(name for name, _ in resolved.joins)
                alias = (
                    query._add_join_path(join_path).alias
                    if query is not None
                    else join_path
                )
                qualified_column = f"{alias}.{column_meta.db_column}"
            elif "." in column_meta.db_column:
                qualified_column = (
                    f"{model_class.get_table_name()}.{column_meta.db_column}"
                )

            field_conditions = _build_lookup_conditions(
                resolved.final_model,
                resolved.final_field,
                lookup,
                value,
                column_meta,
            )
            # A LEFT JOIN can make a NOT NULL column NULL. A primary key is
            # NOT NULL even when its annotation allows None.
            not_null = not resolved.joins and (
                not column_meta.nullable or column_meta.primary_key
            )
            for cond in field_conditions:
                if qualified_column is not None:
                    cond.column = qualified_column
                cond.not_null = not_null
            conditions.extend([c.to_ir() for c in field_conditions])

        if not conditions:
            return None
        if len(conditions) == 1:
            return conditions[0]
        return filter_and(*conditions)

    def __and__(self, other: Q) -> Q:
        """Combine with AND logic: Q(...) & Q(...)"""
        if not isinstance(other, Q):
            raise TypeError(f"Cannot AND Q with {type(other)}")
        result = Q()
        result._op = "and"
        result._children = [self, other]
        return result

    def __or__(self, other: Q) -> Q:
        """Combine with OR logic: Q(...) | Q(...)"""
        if not isinstance(other, Q):
            raise TypeError(f"Cannot OR Q with {type(other)}")
        result = Q()
        result._op = "or"
        result._children = [self, other]
        return result

    def __invert__(self) -> Q:
        """Negate with NOT logic: ~Q(...)"""
        result = Q()
        result._op = "not"
        result._children = [self]
        return result

    def to_filter_node(
        self,
        model_class: type[Model],
        query: Any = None,
    ) -> FilterNode | None:
        """
        Convert Q expression to FilterNode for IR.

        Args:
            model_class: Model class for field resolution
            query: Optional query object for adding JOINs when FK paths are used

        Returns:
            FilterNode dict or None if empty
        """
        if self._op is None:
            return self._ensure_node(model_class, query)

        if _resolve_filter is not None:
            result: FilterNode | None = _resolve_filter(
                self, Q, model_class, query, TYPE_REGISTRY, _BUILTIN_TYPE_REGISTRY
            )
            return result
        return _FilterResolver(model_class, query).resolve(self, 0)

    def __repr__(self) -> str:
        op = getattr(self, "_op", None)
        if op:
            children = getattr(self, "_children", [])
            if op == "not":
                return f"~{children[0]!r}"
            else:
                sep = f" {op.upper()} "
                return f"({sep.join(repr(c) for c in children)})"
        elif self._node:
            return f"Q({self._node})"
        else:
            return f"Q({', '.join(f'{k}={v!r}' for k, v in self._kwargs.items())})"


# A clone shares the immutable prefix of its WHERE and HAVING clauses. Each
# call appends a pair and resolves its lookups immediately, as before.
type _Link = tuple[_Link | None, FilterNode]


class FilterChain:
    """Keep the native tuple layout, but serialize without recursive links."""

    __slots__ = ("head",)

    def __init__(self, previous: FilterChain | None, node: FilterNode) -> None:
        self.head: _Link = (previous.head if previous is not None else None, node)

    def nodes(self) -> list[FilterNode]:
        link: _Link | None = self.head
        nodes: list[FilterNode] = []
        while link is not None:
            link, node = link
            nodes.append(node)
        nodes.reverse()
        return nodes

    def __reduce__(self) -> tuple[Any, tuple[list[FilterNode]]]:
        # Both pickle and deepcopy use this representation.
        return _restore_chain, (self.nodes(),)


def _restore_chain(nodes: list[FilterNode]) -> FilterChain:
    items = iter(nodes)
    chain = FilterChain(None, next(items))
    for node in items:
        chain = FilterChain(chain, node)
    return chain


def finish_filter(chain: FilterChain | None) -> FilterNode | None:
    if chain is None:
        return None
    if _finish_filter is not None:
        result: FilterNode | None = _finish_filter(chain.head)
        return result
    nodes = chain.nodes()
    return nodes[0] if len(nodes) == 1 else filter_and(*nodes)


class _FilterResolver:
    """Keep constructing query IR when the native extension is unavailable."""

    def __init__(self, model_class: type[Model], query: Any) -> None:
        self.model_class = model_class
        self.query = query
        self.leaves = 0

    def resolve(self, expr: Q, depth: int) -> FilterNode | None:
        if depth > _MAX_FILTER_DEPTH:
            raise ValueError(
                f"Filters allow at most {_MAX_FILTER_DEPTH} nested boolean groups"
            )
        op = expr._op
        if op is None:
            node = expr._ensure_node(self.model_class, self.query)
            if node is not None:
                self.leaves += 1
                if self.leaves > _MAX_FILTER_CONDITIONS:
                    raise ValueError(
                        f"Filters allow at most {_MAX_FILTER_CONDITIONS} conditions. "
                        "Use __in for lists of values."
                    )
            return node
        if op == "not":
            node = self.resolve(expr._children[0], depth + 1)
            return filter_not(node) if node is not None else None

        # A chain built with | or & can be thousands of nodes deep. Walk
        # runs of the same operator iteratively, resolving left to right.
        pending = list(reversed(expr._children))
        nodes: list[FilterNode] = []
        while pending:
            child = pending.pop()
            if child._op == op:
                pending.extend(reversed(child._children))
                continue
            node = self.resolve(child, depth + 1)
            if node is not None:
                nodes.append(node)
        if len(nodes) < 2:
            return nodes[0] if nodes else None
        return filter_and(*nodes) if op == "and" else filter_or(*nodes)


__all__ = ["Q"]
