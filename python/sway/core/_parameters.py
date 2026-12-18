"""Separate native UUID arrays from the query sent to the SQL compiler."""

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sway._msgpack import msgpack
from sway.core._result_arrays import ArrayRequest
from sway.core.types import serialize_value
from sway.core.wrapper import _uuid_array_operator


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
    arrays: tuple[tuple[UUID, ...], ...]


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


def _filter_shape(
    node: dict[str, Any], ir: dict[str, Any], arrays: list[tuple[UUID, ...]]
) -> dict[str, Any]:
    """Copy only paths containing eligible predicates. Public IR stays intact."""
    kind = node.get("type")
    if kind == "condition":
        values = node.get("value")
        if (
            type(values) is UUIDStrings
            and values
            and node.get("operator") == "IN"
            and (ir.get("column_types") or {}).get(
                _filter_type_key(ir, node.get("column", node.get("field")))
            )
            == {"kind": "uuid"}
            and values.unchanged()
        ):
            slot = len(arrays)
            arrays.append(values.native)
            return {**node, "operator": _uuid_array_operator, "value": slot}
    elif kind == "not":
        child = _filter_shape(node["condition"], ir, arrays)
        if child is not node["condition"]:
            return {**node, "condition": child}
    elif kind in ("and", "or"):
        children = node["conditions"]
        changed = None
        for index, child in enumerate(children):
            shape = _filter_shape(child, ir, arrays)
            if shape is not child:
                if changed is None:
                    changed = list(children)
                changed[index] = shape
        if changed is not None:
            return {**node, "conditions": changed}
    return node


def pack_query(ir: dict[str, Any]) -> PackedQuery:
    """Snapshot parameters before awaiting a connection or transaction lock."""
    where = ir.get("filter_tree")
    arrays: list[tuple[UUID, ...]] = []
    if (
        _uuid_array_operator is not None
        and type(where) is dict
        and ir.get("op") == "select"
        and not ir.get("union_query")
        and not ir.get("union_tail")
    ):
        shape = _filter_shape(where, ir, arrays)
        if arrays:
            ir = {**ir, "filter_tree": shape}
    packed = cast(bytes, msgpack.packb(ir, default=serialize_value))
    request = ArrayRequest.attach(packed, ir)
    return UUIDQuery(request, tuple(arrays)) if arrays else request
