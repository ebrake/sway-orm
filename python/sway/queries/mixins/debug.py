"""Debug mixin for query building."""

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar, cast

from sway._msgpack import msgpack
from sway.core._parameters import PackedQuery, pack_query
from sway.db.pool import _msgpack_encoder
from sway.queries.base import SupportsExecute, _query_transaction, _resolve_pool_name
lazy from sway.core.wrapper import explain_query, render_sql_debug

if TYPE_CHECKING:
    from sway.models.base import Model
    from sway.queries.select import Query


TModel = TypeVar("TModel", bound="Model")


class DebugMixin(Generic[TModel]):
    """Mixin providing debugging and introspection capabilities."""

    # These attributes are defined in the base Query class
    model_class: type[TModel]
    _unions: list[tuple[bool, Query]]

    def _clone(self) -> Self:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def to_ir(self) -> dict[str, Any]:
        """Must be implemented by the main Query class."""
        raise NotImplementedError

    def sql(
        self,
        *,
        dialect: str = "postgres",
        with_types: bool = False,
    ) -> tuple[str, list[Any]]:
        """
        Return SQL representation and parameters for debugging.

        This calls Rust's render_sql_debug() to generate real SQL using the same
        logic that executes queries, ensuring consistency. Works without database
        connection.

        Args:
            dialect: SQL dialect - "postgres"
            with_types: If True, params are returned as (type_tag, value) tuples
                showing the exact sea_query Value variant used for binding.

        Returns:
            tuple: (sql_string, parameters)

        Examples:
            sql, params = User.filter(age__gte=18).sql()
            sql, params = User.filter(age__gte=18).sql(with_types=True)
            # params = [("BigInt", 18)]
        """
        query_ir = self.to_ir()
        ir_bytes = cast(bytes, msgpack.packb(query_ir, default=_msgpack_encoder))
        result: tuple[str, list[Any]] = render_sql_debug(ir_bytes, dialect, with_types)
        return result

    def query(self) -> dict[str, Any]:
        """
        Return query IR (Intermediate Representation) for inspection.

        Returns:
            dict: Query IR structure that would be sent to Rust

        Examples:
            query_ir = User.filter(age__gte=18).query()
            print(query_ir)
        """
        return self.to_ir()

    def explain(
        self,
        *,
        using: str | None = None,
        client: SupportsExecute | None = None,
        analyze: bool = False,
        format: str = "text",
        io: bool = False,
    ) -> Coroutine[Any, Any, str]:
        """
        Get query execution plan from the database.

        Args:
            using: Database alias to use
            client: Optional database client
            analyze: Whether to execute the query and show actual times
            format: Output format - "text" or "json"
            io: Include scan I/O statistics (PostgreSQL 19+, requires analyze=True)

        Returns:
            Query plan from database

        Examples:
            plan = await User.filter(age__gte=18).explain()
            plan = await User.filter(age__gte=18).explain(analyze=True)
        """

        async def runner() -> str:
            query_ir = self.to_ir()
            transaction = _query_transaction(using, client)
            if transaction is not None:

                async def explain_in_transaction(
                    pool: str, tx_id: int, payload: PackedQuery
                ) -> str:
                    plan: str = await explain_query(
                        pool,
                        payload,
                        analyze=analyze,
                        format=format,
                        io=io,
                        tx_id=tx_id,
                    )
                    return plan

                return await transaction._run(explain_in_transaction, query_ir)
            pool_name = _resolve_pool_name(using, client)
            ir_bytes = pack_query(query_ir)
            plan: str = await explain_query(
                pool_name, ir_bytes, analyze=analyze, format=format, io=io
            )
            return plan

        return runner()

    def union(self, other_query: Query) -> Self:
        """
        Combine with another query using UNION (removes duplicates).

        Args:
            other_query: Query to union with

        Examples:
            active = User.filter(status="active")
            premium = User.filter(status="premium")
            combined = active.union(premium)
        """
        clone = self._clone()
        clone._unions.append((False, other_query))
        return clone

    def union_all(self, other_query: Query) -> Self:
        """
        Combine with another query using UNION ALL (keeps duplicates).

        Args:
            other_query: Query to union with

        Examples:
            q1 = User.filter(age__gte=18)
            q2 = User.filter(status="premium")
            combined = q1.union_all(q2)
        """
        clone = self._clone()
        clone._unions.append((True, other_query))
        return clone
