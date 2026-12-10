"""Binding specs for raw SQL parameters (`raw_param_types`)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any
from uuid import UUID

import pytest

from sway.core.column_types import _exact_decimal, raw_param_types
from sway.core.ir import build_raw_sql_ir
from sway.core.types import TYPE_REGISTRY, TypeDescriptor

UUID_A = UUID("550e8400-e29b-41d4-a716-446655440000")
JSON = {"kind": "json_binary"}


def _array(kind: str) -> dict[str, Any]:
    return {"kind": "array", "item": {"kind": kind}}


class Color(Enum):
    RED = "red"
    BLUE = "blue"


@pytest.mark.parametrize(
    ("value", "spec"),
    [
        ([1, 2], _array("big_integer")),
        ((1, 2), _array("big_integer")),
        ([1, 2.5], _array("double")),
        ([True, False], _array("boolean")),
        (["a", None], _array("text")),
        (["2024-01-01T00:00:00+00:00"], _array("text")),
        ([b"a", bytearray(b"b")], _array("blob")),
        ([UUID_A], _array("uuid")),
        ([Decimal("1.5")], _array("decimal")),
        ([Decimal("0." + "1" * 28), Decimal("1.5000000000000000000000000000000")], _array("decimal")),
        ([Decimal("1E+20"), Decimal(2**96 - 1), Decimal("-0")], _array("decimal")),
        ([date(2024, 1, 1)], _array("date")),
        ([datetime(2024, 1, 1)], _array("date_time")),
        ([datetime(2024, 1, 1, tzinfo=UTC)], _array("date_time_utc")),
        ([time(12, 0)], _array("time")),
        ([Color.RED, "blue"], _array("text")),
        ([], _array("text")),
        ([None, None], _array("text")),
    ],
)
def test_list_of_one_kind_binds_as_array(value: Any, spec: dict[str, Any]) -> None:
    assert raw_param_types([value]) == [spec]


@pytest.mark.parametrize(
    "value",
    [
        [1, "a"],
        [True, 1],
        [[1, 2], [3]],
        [{"a": 1}],
        [timedelta(seconds=1)],
        [2**63],
        [Decimal("NaN")],
        [Decimal("0." + "1" * 29)],
        [Decimal(2**96)],
        [datetime(2024, 1, 1), datetime(2024, 1, 1, tzinfo=UTC)],
        [time(12, 0, tzinfo=timezone.utc)],
        {"a": [1, 2]},
    ],
)
def test_other_lists_and_dicts_bind_as_json(value: Any) -> None:
    assert raw_param_types([value]) == [JSON]


class Level(IntEnum):
    LOW = 1
    PAST_DOUBLE = 2**53 + 1


class Size(Enum):
    SMALL = 3
    PAST_DOUBLE = 2**53 + 1


@pytest.mark.parametrize(
    ("value", "spec"),
    [
        ([2**53, 0.5], _array("double")),
        ([2**60, -(2**63), 0.5], _array("double")),
        ([Level.LOW, None, 0.5], _array("double")),
        ([2**53 + 1, 0.5], JSON),
        ([0.5, None, -(2**53 + 1)], JSON),
        ([Level.PAST_DOUBLE, 0.5], JSON),
        ([2**53 + 1, 2**63 - 1], _array("big_integer")),
        ([1, float("nan"), float("inf")], _array("double")),
        ([1, None, 2.5], _array("double")),
        ((Size.SMALL, 0.5), _array("double")),
        ([Size.PAST_DOUBLE, None, 0.5], JSON),
        ((2**53 + 1, float("nan")), JSON),
    ],
)
def test_integers_bind_as_doubles_only_when_exact(
    value: list[Any], spec: dict[str, Any]
) -> None:
    """A double rounds integers past 2**53, so such a list binds as JSON."""
    assert raw_param_types([value]) == [spec]


@pytest.mark.parametrize(
    ("value", "exact"),
    [
        # Construct from digits so the pure-Python Decimal parser can represent
        # the same values without hitting the integer string-conversion limit.
        (Decimal((0, (1,) + (0,) * 5000, 0)), False),
        (Decimal((0, (1,) + (0,) * 5000, -5000)), True),
        (Decimal("1E+100000000"), False),
        (Decimal("1E-100000000"), False),
        (Decimal("0E+100000000"), True),
        (Decimal("-0E-100000000"), True),
        (Decimal(2**96 - 1), True),
        (Decimal(-(2**96 - 1)), True),
        (Decimal(2**96), False),
        (Decimal(f"{2**96 - 1}E-28"), True),
        (Decimal(f"{2**96}E-28"), False),
        (Decimal(f"{2**96 - 1}0000E-32"), True),
        (Decimal("1E+28"), True),
        (Decimal("1E+29"), False),
        (Decimal("1E-28"), True),
        (Decimal("1E-29"), False),
        (Decimal("1.00E-7"), True),
    ],
)
def test_exact_decimal_reads_digits_without_building_huge_integers(
    value: Decimal, exact: bool
) -> None:
    assert _exact_decimal(value) is exact


def test_scalars_need_no_spec() -> None:
    params = [1, "a", 2.5, True, None, UUID_A, Decimal("1"), date(2024, 1, 1)]
    assert raw_param_types(params) is None


def test_specs_follow_param_positions() -> None:
    assert raw_param_types(["a", [UUID_A], None]) == [None, _array("uuid"), None]


def test_replaced_serializer_makes_a_list_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TYPE_REGISTRY, UUID, TypeDescriptor("uuid", lambda v: v.hex))
    assert raw_param_types([[UUID_A]]) == [JSON]


def test_build_raw_sql_ir_sends_param_types() -> None:
    ir = build_raw_sql_ir(sql="SELECT $1, $2", params=[[1], "a"])
    assert ir["param_types"] == [_array("big_integer"), None]
    assert "param_types" not in build_raw_sql_ir(sql="SELECT $1", params=["a"])
    assert "param_types" not in build_raw_sql_ir(sql="SELECT 1")
