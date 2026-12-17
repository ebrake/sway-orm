"""The compiler sends typed binds and execution flags to the PostgreSQL adapter."""

from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.types.numeric import Int8

from sway._msgpack import msgpack
from sway.core import ir, wrapper
from sway.core._psycopg import _bind


@pytest.mark.parametrize(
    "values",
    [["a", None, "b"], [True, False, None], [None, b"\x00"], [], [None]],
)
def test_array_of_native_values_reuses_compiler_list(values):
    query = ir.build_raw_sql_ir(sql="SELECT $1", params=[values])
    _, [(tag, payload)], metadata = wrapper.prepare_postgres(msgpack.packb(query))
    assert tag == "Array"
    assert _bind(tag, payload) is payload[1]
    assert payload[1] == values
    assert metadata["op"] == "raw"
    assert metadata["required_server_version"] is None


def test_null_array_retains_its_oid_and_returning_metadata():
    types = {"numbers": {"kind": "array", "item": {"kind": "big_integer"}}}
    query = ir.build_insert_ir(
        table="test_table",
        values={"numbers": None},
        pk_column="id",
        returning=True,
        column_types=types,
        on_conflict={
            "columns": ["numbers"],
            "action": "select",
            "inserted_alias": "created",
        },
    )
    _, [param], metadata = wrapper.prepare_postgres(msgpack.packb(query))
    assert param == ("Array", ("BigInt", None))
    assert _bind(*param).oid == psycopg.adapters.types["int8"].array_oid
    assert metadata["op"] == "insert"
    assert metadata["returning"] is True
    assert metadata["has_pk"] is True
    assert "relations" not in metadata
    assert metadata["types"] == types
    assert metadata["required_server_version"] == [190_000, "ON CONFLICT DO SELECT"]


def test_concurrent_debug_and_execution_keep_array_parameters_isolated():
    def compile_query(i):
        values = [i, None, 2**40 + i]
        query = ir.build_raw_sql_ir(sql="SELECT $1", params=[values])
        packed = msgpack.packb(query)
        sql, params, _ = wrapper.prepare_postgres(packed)
        assert wrapper.render_sql_debug(packed, "postgres", True) == (sql, params)
        assert params == [("Array", ("BigInt", values))]
        bound = _bind(*params[0])
        assert bound == values
        assert isinstance(bound[0], Int8)
        assert isinstance(bound[2], Int8)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(compile_query, range(32)))


@pytest.mark.parametrize("op", ["insert", "update", "upsert"])
def test_assignments_follow_input_order_across_compilations(op):
    for n in range(12):
        values = {"z": n, "a": n + 1, "m": n + 2}
        expected = [n, n + 1, n + 2]
        if op == "update":
            query = ir.build_update_ir(table="items", values=values)
            sql = 'UPDATE "items" SET "z" = $1, "a" = $2, "m" = $3'
        elif op == "insert":
            query = ir.build_insert_ir(table="items", values=values)
            sql = 'INSERT INTO "items" ("z", "a", "m") VALUES ($1, $2, $3)'
        else:
            query = ir.build_insert_ir(
                table="items",
                values=values,
                on_conflict={
                    "columns": ["z"],
                    "action": "update",
                    "update_values": {"m": n + 3, "a": n + 4},
                },
            )
            sql = (
                'INSERT INTO "items" AS "__sway_target" ("z", "a", "m") '
                'VALUES ($1, $2, $3) ON CONFLICT ("z") DO UPDATE SET "m" = $4, "a" = $5'
            )
            expected.extend([n + 3, n + 4])
        assert wrapper.render_sql_debug(msgpack.packb(query)) == (sql, expected)


@pytest.mark.parametrize(
    "query",
    [
        ir.build_insert_ir(table="items", values={"data": [{"nested": {1: "a"}}]}),
        ir.build_update_ir(table="items", values={"data": {False: 0}}),
        ir.build_select_ir(
            table="items",
            columns=["id"],
            filter_tree=ir.filter_condition("data", "=", {"nested": {None: 1}}),
        ),
    ],
)
def test_execution_preserves_strict_messagepack_keys(query):
    with pytest.raises(ValueError, match="not allowed for map key"):
        wrapper.prepare_postgres(msgpack.packb(query))
