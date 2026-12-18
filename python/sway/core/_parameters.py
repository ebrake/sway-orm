"""Separate a native UUID array from the query sent to the SQL compiler."""

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sway._msgpack import msgpack
from sway.core._result_arrays import ArrayRequest
from sway.core.types import serialize_value

UUID_SAMPLE = "00000000-0000-0000-0000-000000000000"


class UUIDStrings(list[str]):
    """Keep the public IR serializable while retaining the original immutable UUIDs."""

    __slots__ = ("native", "_snapshot")

    def __init__(self, strings: list[str], values: list[UUID]) -> None:
        super().__init__(strings)
        self.native = tuple(values)
        self._snapshot = tuple(strings)

    def unchanged(self) -> bool:
        # The public IR is mutable. Only reuse the original objects when every
        # string is still in its original position, without calling user __eq__.
        return len(self) == len(self._snapshot) and all(
            a is b for a, b in zip(self, self._snapshot, strict=True)
        )


@dataclass(frozen=True, slots=True)
class UUIDQuery:
    shape: bytes
    values: tuple[UUID, ...]


type PackedQuery = bytes | UUIDQuery


def _filter_type_key(ir: dict[str, Any], name: str | None) -> str | None:
    # Match resolve_column in sway-sql: join aliases take precedence over
    # the base table prefix used to escape dotted column names.
    if name is None or "." not in name:
        return name
    prefix = name.split(".", 1)[0]
    if any(join["alias"] == prefix for join in ir.get("joins") or []):
        return name
    return name.removeprefix(f"{ir['table']}.")


def pack_query(ir: dict[str, Any]) -> PackedQuery:
    """Snapshot parameters before awaiting a connection or transaction lock."""
    where = ir.get("filter_tree")
    if (
        type(where) is dict
        and type(values := where.get("value")) is UUIDStrings
        and values
        and where.get("type") == "condition"
        and where.get("operator") == "IN"
        and ir.get("op") == "select"
        and not ir.get("annotations")
        and not ir.get("having")
        and not ir.get("union_query")
        and not ir.get("union_tail")
        and (ir.get("column_types") or {}).get(
            _filter_type_key(ir, where.get("column", where.get("field")))
        )
        == {"kind": "uuid"}
        and values.unchanged()
    ):
        # No other expression can introduce an array bind here. A single
        # element exercises the same type resolution and ANY cast as the list.
        shape = {**ir, "filter_tree": {**where, "value": [UUID_SAMPLE]}}
        packed = cast(bytes, msgpack.packb(shape, default=serialize_value))
        return UUIDQuery(ArrayRequest.attach(packed, ir), values.native)
    packed = cast(bytes, msgpack.packb(ir, default=serialize_value))
    return ArrayRequest.attach(packed, ir)
