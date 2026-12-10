"""The single Python → ColumnTypeSpec mapping point.

Converts a field's Python annotation + user ``db_type`` + constraints into a
``ColumnTypeSpec`` dict — the tagged form the Rust core deserializes
(``{"kind": "decimal", "precision": 10, "scale": 2}``).

This module is the only place in the Python layer that classifies types.
Everything else (model finalization, migrations extract, F-expression
literals) delegates here. ``TYPE_REGISTRY`` keeps its other roles
(msgpack value serialization, lookup categories) untouched.

Two roles of ``db_type`` are split deliberately:
- its *semantic kind* (for binding/decoding) is derived here via
  ``_KNOWN_DB_TYPES``;
- its *verbatim DDL string* travels separately (``FieldDef.db_type``)
  and is never classified in Rust.

Unknown annotations and unrecognized ``db_type`` strings return ``None``:
the column is simply omitted from ``column_types`` and Rust falls back to
native conversion / runtime DB type info — exactly the legacy behavior.
"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from operator import eq
from typing import Any, TypeIs, get_args, get_origin
from uuid import UUID

# pydantic's TypeForm: pyright treats typing.TypeForm as a different type.
from typing_extensions import TypeForm  # noqa: UP035

from sway.core.types import _BUILTIN_TYPE_REGISTRY, TYPE_REGISTRY

ColumnSpec = dict[str, Any]

# Scalar Python type → spec kind (exact type() lookup, no issubclass).
_PY_SCALAR_KINDS: frozendict[type, str] = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        bool: "boolean",
        int: "big_integer",
        float: "double",
        str: "string",
        bytes: "blob",
        bytearray: "blob",
        datetime: "date_time",
        date: "date",
        time: "time",
        timedelta: "timedelta",
        UUID: "uuid",
        Decimal: "decimal",
        dict: "json",
    }
)

# Uppercased SQL type name (precision stripped) → spec kind.
# Mirrors the legacy Rust `classify_type` table: only names whose binding
# semantics are known. Anything else → None (native conversion).
_KNOWN_DB_TYPES: frozendict[str, str] = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        "INT": "big_integer",
        "INTEGER": "big_integer",
        "BIGINT": "big_integer",
        "SMALLINT": "big_integer",
        "TINYINT": "big_integer",
        "SERIAL": "big_integer",
        "BIGSERIAL": "big_integer",
        "SMALLSERIAL": "big_integer",
        "INT2": "big_integer",
        "INT4": "big_integer",
        "INT8": "big_integer",
        "TIMEDELTA": "timedelta",
        "INTERVAL": "timedelta",
        "FLOAT": "double",
        "DOUBLE": "double",
        "REAL": "double",
        "FLOAT4": "double",
        "FLOAT8": "double",
        "DOUBLE PRECISION": "double",
        "BOOL": "boolean",
        "BOOLEAN": "boolean",
        "TEXT": "text",
        "STR": "text",
        "VARCHAR": "string",
        "CHAR": "string",
        "UUID": "uuid",
        "JSON": "json",
        "JSONB": "json_binary",
        "DATETIME": "date_time",
        "TIMESTAMP": "date_time",
        "TIMESTAMPTZ": "date_time_utc",
        "DATE": "date",
        "TIME": "time",
        "TIMETZ": "time",
        "BYTES": "blob",
        "BYTEA": "blob",
        "BLOB": "blob",
        "DECIMAL": "decimal",
        "NUMERIC": "decimal",
    }
)


def compute_column_type(
    python_type: TypeForm[Any],
    db_type: str | None = None,
    *,
    max_length: int | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
) -> ColumnSpec | None:
    """Compute the ColumnTypeSpec dict for a column.

    Priority: explicit ``db_type`` (semantic kind via _KNOWN_DB_TYPES,
    parameters parsed from e.g. ``NUMERIC(10,2)``/``VARCHAR(100)``),
    otherwise the Python annotation. Returns None when nothing is known —
    the column is then omitted from ``column_types``.
    """
    enum_spec = _spec_from_enum_annotation(python_type, db_type)
    if enum_spec is not None:
        return enum_spec
    if db_type:
        return _spec_from_db_type(db_type)
    return _spec_from_annotation(
        python_type,
        max_length=max_length,
        max_digits=max_digits,
        decimal_places=decimal_places,
    )


def bind_spec_for_db_type_override(
    python_type: TypeForm[Any],
    db_type: str | None,
    *,
    max_length: int | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
) -> ColumnSpec | None:
    """Binding-only spec for a column whose explicit ``db_type`` has no column spec.

    Such a column (MONEY, CITEXT, a domain) is left out of ``column_types`` so
    Rust decodes it natively, but a Decimal or UUID value still needs its
    Python type to bind correctly: msgpack carries both as strings. The hint
    comes from the annotation. Enums are excluded: an explicit ``db_type`` on
    an enum field means a plain verbatim column.
    """
    if not db_type or _spec_from_db_type(db_type) is not None:
        return None
    spec = _spec_from_annotation(
        python_type,
        max_length=max_length,
        max_digits=max_digits,
        decimal_places=decimal_places,
    )
    if spec is None or _spec_has_enum(spec):
        return None
    return spec


def _spec_has_enum(spec: ColumnSpec) -> bool:
    if spec.get("kind") == "enum":
        return True
    item = spec.get("item")
    return isinstance(item, dict) and _spec_has_enum(item)


def spec_for_literal(value_type: type) -> ColumnSpec | None:
    """Spec for an F-expression literal by its Python type.

    Used to recover typed bindings (Decimal, UUID, datetime, ...) for values
    that msgpack-encode as strings. Returns None for types msgpack carries
    natively with correct binding.
    """
    if _is_enum_type(value_type):
        return _enum_spec(value_type)
    kind = _PY_SCALAR_KINDS.get(value_type)
    return {"kind": kind} if kind is not None else None


# Kinds whose values a raw SQL list binds as one PostgreSQL array. A
# timedelta has no array kind (it serializes to microseconds) and a dict is
# JSON, so lists holding either bind as JSON.
_RAW_ARRAY_KINDS = frozenset(
    {
        "boolean",
        "big_integer",
        "double",
        "text",
        "blob",
        "date_time",
        "date_time_utc",
        "date",
        "time",
        "uuid",
        "decimal",
    }
)
_INT64 = range(-(2**63), 2**63)


def raw_param_types(params: list[Any]) -> list[ColumnSpec | None] | None:
    """Binding specs for raw SQL parameters, one per parameter.

    ``serialize_value`` sends a UUID, Decimal or date as a string, so the
    core cannot tell a list of them from a list of strings. These specs keep
    the Python types:

    - A list or tuple whose non-``None`` elements share one kind binds as one
      typed PostgreSQL array: ``int`` as ``bigint[]``, ``int`` mixed with
      ``float`` as ``double precision[]`` when a double holds every ``int``
      exactly, ``str`` as ``text[]``, ``UUID`` as ``uuid[]``, and so on. An
      empty or all-``None`` list binds as an array without a type, so
      PostgreSQL takes its type from the query.
    - A dict, or a list that cannot form one array (mixed kinds, nested
      lists, dicts, timedelta, floats with an ``int`` a double would round),
      binds as JSONB.
    - Every other parameter binds as before (``None``).

    Returns ``None`` when no parameter needs a spec.
    """
    specs = [_raw_param_spec(param) for param in params]
    return specs if any(spec is not None for spec in specs) else None


def _raw_param_spec(value: Any) -> ColumnSpec | None:
    if isinstance(value, (list, tuple)):
        kinds = {_raw_element_kind(item) for item in value if item is not None}
        if kinds == {"big_integer", "double"}:
            # A double rounds some integers past 2**53; JSON keeps them.
            if not _doubles_hold(value):
                return {"kind": "json_binary"}
            kinds = {"double"}
        if len(kinds) > 1 or not kinds <= _RAW_ARRAY_KINDS:
            return {"kind": "json_binary"}
        # An empty or all-None list: Psycopg sends it without a type.
        kind = kinds.pop() if kinds else "text"
        return {"kind": "array", "item": {"kind": kind}}
    if isinstance(value, dict):
        return {"kind": "json_binary"}
    return None


def _raw_element_kind(value: Any) -> str | None:
    """Array kind of one raw list element, or ``None`` if it has none."""
    if isinstance(value, Enum):
        value = value.value
    value_type = type(value)
    # An application that replaces a type's serializer decides its wire form.
    if TYPE_REGISTRY.get(value_type) is not _BUILTIN_TYPE_REGISTRY.get(value_type):
        return None
    if value_type is int and value not in _INT64:
        return None
    if value_type is Decimal and not _exact_decimal(value):
        return None
    if value_type is datetime:
        return "date_time" if value.utcoffset() is None else "date_time_utc"
    if value_type is time and value.utcoffset() is not None:
        return None
    kind = _PY_SCALAR_KINDS.get(value_type)
    return "text" if kind == "string" else kind


def _doubles_hold(values: list[Any] | tuple[Any, ...]) -> bool:
    """Whether a double holds every element of an int and float list exactly."""
    try:
        # One pass in C for plain ints and floats. ``None`` and an Enum that
        # is not an IntEnum raise, and NaN is unequal to itself: those take
        # the element-wise check.
        if all(map(eq, map(float, values), values)):
            return True
    except TypeError:
        pass
    return all(map(_double_holds, values))


def _double_holds(value: Any) -> bool:
    """Whether a double holds an element of an int and float list exactly."""
    if isinstance(value, Enum):
        value = value.value
    # Python compares an int with a float exactly. The list's ints are in
    # int64, so float() cannot overflow.
    return type(value) is not int or float(value) == value


def _exact_decimal(value: Decimal) -> bool:
    """Whether the core's 96-bit decimal holds ``value`` without rounding.

    It keeps at most 28 decimal places once trailing zeros go, and a
    coefficient below 2**96. A list holding any other Decimal, or NaN or
    infinity, binds as JSON, which keeps every digit as text.

    Reads the digit tuple without building the value as an integer, which
    could take minutes (``1E+100000000``) or pass Python's limit on integer
    string conversion (a coefficient past 4,300 digits).
    """
    if not value.is_finite():
        return False
    _, digits, exponent = value.as_tuple()
    significant = len(bytes(digits).rstrip(b"\0"))
    if not significant:
        return True  # Zero, whatever its exponent.
    scale = -int(exponent) - (len(digits) - significant)
    if scale > 28:
        return False
    # Digits of the integer coefficient at scale max(scale, 0); 2**96 has 29.
    width = significant + max(0, -scale)
    if width != 29:
        return width < 29
    coefficient = int("".join(map(str, digits[:significant])))
    shift: int = 10 ** max(0, -scale)
    return coefficient * shift < 2**96


def _spec_from_db_type(db_type: str) -> ColumnSpec | None:
    upper = db_type.upper().strip()

    if upper.endswith("[]"):
        item = _spec_from_db_type(upper[:-2])
        return {"kind": "array", "item": item} if item else None

    base, params = _split_type_params(upper)
    kind = _KNOWN_DB_TYPES.get(base)
    if kind is None:
        return None

    spec: ColumnSpec = {"kind": kind}
    if kind == "string" and params:
        spec["length"] = params[0]
    elif kind == "decimal" and params:
        spec["precision"] = params[0]
        if len(params) > 1:
            spec["scale"] = params[1]
    return spec


def _spec_from_annotation(
    python_type: TypeForm[Any],
    *,
    max_length: int | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
) -> ColumnSpec | None:
    origin = get_origin(python_type)

    # dict[K, V] -> json
    if origin is dict:
        return {"kind": "json"}

    # list[T] -> array of T; constraints apply to the element
    # (legacy parity: max_length on a list field meant VARCHAR(n)[] elements)
    if origin is list:
        args = get_args(python_type)
        if args:
            item = _spec_from_annotation(
                args[0],
                max_length=max_length,
                max_digits=max_digits,
                decimal_places=decimal_places,
            )
            if item:
                return {"kind": "array", "item": item}
        return None

    # Union types (including Optional[T]) -> first non-None arg
    if origin is not None:
        for arg in get_args(python_type):
            if arg is not type(None):
                result = _spec_from_annotation(
                    arg,
                    max_length=max_length,
                    max_digits=max_digits,
                    decimal_places=decimal_places,
                )
                if result:
                    return result
        return None

    # The table is keyed by class; other type forms (TypeVar, NewType) miss.
    kind = _PY_SCALAR_KINDS.get(python_type) if isinstance(python_type, type) else None
    if kind is None:
        if _is_enum_type(python_type):
            return _enum_spec(python_type)
        return None

    spec: ColumnSpec = {"kind": kind}
    if kind == "string" and max_length is not None:
        spec["length"] = max_length
    elif kind == "decimal":
        if max_digits is not None:
            spec["precision"] = max_digits
        if decimal_places is not None:
            spec["scale"] = decimal_places
    return spec


def _spec_from_enum_annotation(
    python_type: TypeForm[Any],
    db_type: str | None,
) -> ColumnSpec | None:
    if db_type:
        # Explicit db_type = plain verbatim column, enum machinery off.
        return None
    enum_info = _enum_annotation_info(python_type)
    if enum_info is None:
        return None
    enum_type, is_array = enum_info
    spec = _enum_spec(enum_type)
    return {"kind": "array", "item": spec} if is_array else spec


def _enum_annotation_info(python_type: TypeForm[Any]) -> tuple[type[Enum], bool] | None:
    origin = get_origin(python_type)
    if origin is list:
        args = get_args(python_type)
        if not args:
            return None
        inner = _enum_annotation_info(args[0])
        return (inner[0], True) if inner is not None else None
    if origin is not None:
        for arg in get_args(python_type):
            if arg is type(None):
                continue
            enum_info = _enum_annotation_info(arg)
            if enum_info is not None:
                return enum_info
        return None
    return (python_type, False) if _is_enum_type(python_type) else None


def _is_enum_type(value: object) -> TypeIs[type[Enum]]:
    return isinstance(value, type) and issubclass(value, Enum)


def _enum_spec(enum_type: type[Enum]) -> ColumnSpec:
    return {
        "kind": "enum",
        "name": _default_enum_type_name(enum_type),
        "values": _enum_values(enum_type),
    }


def _enum_values(enum_type: type[Enum]) -> list[str]:
    values = []
    for member in enum_type:
        value = member.value
        if not isinstance(value, str):
            raise TypeError(
                f"Enum field '{enum_type.__name__}' must define string values. "
                "Use a str-valued Enum for database enum columns, or annotate "
                "the field as int for integer storage."
            )
        values.append(value)
    return values


def _default_enum_type_name(enum_type: type[Enum]) -> str:
    name = enum_type.__name__
    parts: list[str] = []
    for index, char in enumerate(name):
        if char.isupper() and index > 0:
            prev = name[index - 1]
            next_char = name[index + 1] if index + 1 < len(name) else ""
            if prev != "_" and (not prev.isupper() or next_char.islower()):
                parts.append("_")
        parts.append(char.lower())
    return f"{''.join(parts)}_enum"


def _split_type_params(upper: str) -> tuple[str, list[int]]:
    """Split "NUMERIC(10,2)" → ("NUMERIC", [10, 2]); no parens → (name, [])."""
    if "(" not in upper:
        return upper, []
    base, _, rest = upper.partition("(")
    params: list[int] = []
    for part in rest.rstrip(")").split(","):
        part = part.strip()
        if part.isdigit():
            params.append(int(part))
        else:
            return base.strip(), []
    return base.strip(), params


# Legacy migration-file type names ("int", "str", "decimal", "custom_thing",
# "int[]") → spec kind. Used only by the legacy reader in migrations
# (to_snapshot normalization).
_LEGACY_NAME_KINDS: frozendict[str, str] = frozendict(
    {  # pyright: ignore[reportCallIssue] (stale frozendict stub in pyright 1.1.414)
        "int": "big_integer",
        "str": "string",
        "float": "double",
        "bool": "boolean",
        "bytes": "blob",
        "datetime": "date_time",
        "date": "date",
        "time": "time",
        "timedelta": "timedelta",
        "uuid": "uuid",
        "decimal": "decimal",
        "json": "json",
    }
)


def spec_from_legacy_name(
    name: str,
    *,
    max_length: int | None = None,
    max_digits: int | None = None,
    decimal_places: int | None = None,
) -> ColumnSpec:
    """Spec from a legacy migration-file type name.

    Unknown names (custom annotation classes) collapse to ``unknown`` —
    they always rendered as TEXT and bound natively. Never returns None:
    ``FieldDef.column_type`` is required on the Rust side.
    """
    if name.endswith("[]"):
        item = spec_from_legacy_name(
            name[:-2],
            max_length=max_length,
            max_digits=max_digits,
            decimal_places=decimal_places,
        )
        return {"kind": "array", "item": item}

    kind = _LEGACY_NAME_KINDS.get(name)
    if kind is None:
        return {"kind": "unknown"}

    spec: ColumnSpec = {"kind": kind}
    if kind == "string" and max_length is not None:
        spec["length"] = max_length
    elif kind == "decimal":
        if max_digits is not None:
            spec["precision"] = max_digits
        if decimal_places is not None:
            spec["scale"] = decimal_places
    return spec


__all__ = [
    "ColumnSpec",
    "compute_column_type",
    "raw_param_types",
    "spec_for_literal",
    "spec_from_legacy_name",
]
