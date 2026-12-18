"""Tests for execute_raw function."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from typing import Any

import msgpack
import pytest
from pydantic import BaseModel, ValidationError

from sway import Field, Model
from sway.db.registry import _CONNECTIONS
from sway.db.transaction import _ACTIVE_TRANSACTIONS
from sway.exceptions import ManagerError
from sway.models.utils import _LoadedFieldsSet
from sway.queries._result_set import MsgpackResultSet
from sway.queries.raw import execute_raw


class StubExecuteClient:
    """Stub client that records calls and returns columnar data."""

    def __init__(self, columns: list[str], rows: list[list]):
        self.columns = columns
        self.rows = rows
        self.calls: list[dict[str, Any]] = []
        self.name = "stub"

    async def execute(self, ir: dict[str, Any]) -> bytes:
        self.calls.append(ir)
        return msgpack.packb((self.columns, self.rows))


class StubDatabase:
    """Stub database for registry."""

    def __init__(self, name: str = "default"):
        self.name = name
        self._connected = True
        self.calls: list[dict] = []

    @property
    def connected(self):
        return self._connected

    async def connect(self):
        self._connected = True

    async def execute(self, ir: dict[str, Any]) -> bytes:
        self.calls.append(ir)
        return msgpack.packb((["id", "name"], [[1, "Alice"], [2, "Bob"]]))


@pytest.fixture
def reset_state():
    """Reset registry and transactions."""
    _CONNECTIONS.clear()
    _ACTIVE_TRANSACTIONS.set({})
    yield
    _CONNECTIONS.clear()
    _ACTIVE_TRANSACTIONS.set({})


class TestExecuteRawIR:
    """Test IR generation."""

    @pytest.mark.asyncio
    async def test_builds_correct_ir(self, reset_state):
        """execute_raw builds correct IR structure."""
        stub = StubExecuteClient(["id"], [[1]])

        await execute_raw("SELECT 1", client=stub)

        assert len(stub.calls) == 1
        ir = stub.calls[0]
        assert ir["op"] == "raw"
        assert ir["proto"] == 1
        assert ir["sql"] == "SELECT 1"
        assert ir["params"] == []
        assert ir["table"] == ""

    @pytest.mark.asyncio
    async def test_passes_params(self, reset_state):
        """execute_raw passes params correctly."""
        stub = StubExecuteClient(["id"], [[1]])

        await execute_raw(
            "SELECT * FROM users WHERE age > $1 AND status = $2",
            [18, "active"],
            client=stub,
        )

        ir = stub.calls[0]
        assert ir["params"] == [18, "active"]
        assert "param_types" not in ir

    @pytest.mark.asyncio
    async def test_list_params_carry_param_types(self, reset_state):
        """A list param sends its array spec; scalars send None."""
        stub = StubExecuteClient(["id"], [[1]])

        await execute_raw(
            "SELECT * FROM users WHERE id = ANY($1) AND status = $2",
            [[1, 2], "active"],
            client=stub,
        )

        ir = stub.calls[0]
        assert ir["params"] == [[1, 2], "active"]
        assert ir["param_types"] == [
            {"kind": "array", "item": {"kind": "big_integer"}},
            None,
        ]

    @pytest.mark.asyncio
    async def test_none_params_becomes_empty_list(self, reset_state):
        """None params converted to empty list."""
        stub = StubExecuteClient(["x"], [[1]])

        await execute_raw("SELECT 1", None, client=stub)

        assert stub.calls[0]["params"] == []


class TestExecuteRawResult:
    """Test result conversion."""

    @pytest.mark.asyncio
    async def test_converts_columnar_to_dicts(self, reset_state):
        """Columnar (columns, rows) converted to list[dict]."""
        stub = StubExecuteClient(
            ["id", "name", "age"],
            [[1, "Alice", 30], [2, "Bob", 25]],
        )

        result = await execute_raw("SELECT ...", client=stub)

        assert result == [
            {"id": 1, "name": "Alice", "age": 30},
            {"id": 2, "name": "Bob", "age": 25},
        ]

    @pytest.mark.asyncio
    async def test_empty_result(self, reset_state):
        """Empty result returns empty list."""
        stub = StubExecuteClient(["id"], [])

        result = await execute_raw("SELECT ...", client=stub)

        assert result == []

    @pytest.mark.asyncio
    async def test_single_row(self, reset_state):
        """Single row result."""
        stub = StubExecuteClient(["count"], [[42]])

        result = await execute_raw("SELECT COUNT(*)", client=stub)

        assert result == [{"count": 42}]


class TestExecuteRawConnection:
    """Test connection resolution."""

    @pytest.mark.asyncio
    async def test_uses_explicit_client(self, reset_state):
        """Explicit client is used."""
        stub = StubExecuteClient(["x"], [[1]])

        await execute_raw("SELECT 1", client=stub)

        assert len(stub.calls) == 1

    @pytest.mark.asyncio
    async def test_uses_registry_default(self, reset_state):
        """Uses 'default' from registry when no client/using."""
        db = StubDatabase("default")
        _CONNECTIONS["default"] = db

        await execute_raw("SELECT 1")

        assert len(db.calls) == 1

    @pytest.mark.asyncio
    async def test_uses_named_connection(self, reset_state):
        """using='analytics' uses that connection."""
        db = StubDatabase("analytics")
        _CONNECTIONS["analytics"] = db

        await execute_raw("SELECT 1", using="analytics")

        assert len(db.calls) == 1

    @pytest.mark.asyncio
    async def test_error_when_both_client_and_using(self, reset_state):
        """Error when both client and using provided."""
        stub = StubExecuteClient(["x"], [[1]])

        with pytest.raises(ManagerError):
            await execute_raw("SELECT 1", client=stub, using="default")

    @pytest.mark.asyncio
    async def test_error_when_connection_not_found(self, reset_state):
        """Error when connection not in registry."""
        with pytest.raises(KeyError, match="not registered"):
            await execute_raw("SELECT 1", using="nonexistent")


class TestExecuteRawTransaction:
    """Test transaction integration."""

    @pytest.mark.asyncio
    async def test_uses_active_transaction(self, reset_state):
        """Uses active transaction when inside atomic()."""
        tx_stub = StubExecuteClient(["x"], [[1]])
        tx_stub._database = StubDatabase("default")

        # Simulate active transaction
        _ACTIVE_TRANSACTIONS.set({
            "default": {
                "transaction": tx_stub,
                "depth": 1,
                "force_rollback": False,
                "task": asyncio.current_task(),
            }
        })

        # Register db but should use tx instead
        db = StubDatabase("default")
        _CONNECTIONS["default"] = db

        await execute_raw("SELECT 1")

        # Transaction was used, not db directly
        assert len(tx_stub.calls) == 1
        assert len(db.calls) == 0

    @pytest.mark.asyncio
    async def test_uses_db_when_no_active_transaction(self, reset_state):
        """Uses db when no active transaction."""
        db = StubDatabase("default")
        _CONNECTIONS["default"] = db

        # No active transaction
        _ACTIVE_TRANSACTIONS.set({})

        await execute_raw("SELECT 1")

        assert len(db.calls) == 1

    @pytest.mark.asyncio
    async def test_respects_using_for_transaction_lookup(self, reset_state):
        """Transaction lookup uses 'using' alias."""
        tx_default = StubExecuteClient(["x"], [[1]])
        tx_default._database = StubDatabase("default")

        tx_analytics = StubExecuteClient(["y"], [[2]])
        tx_analytics._database = StubDatabase("analytics")

        _ACTIVE_TRANSACTIONS.set({
            "default": {
                "transaction": tx_default,
                "depth": 1,
                "force_rollback": False,
                "task": asyncio.current_task(),
            },
            "analytics": {
                "transaction": tx_analytics,
                "depth": 1,
                "force_rollback": False,
                "task": asyncio.current_task(),
            },
        })

        db_default = StubDatabase("default")
        db_analytics = StubDatabase("analytics")
        _CONNECTIONS["default"] = db_default
        _CONNECTIONS["analytics"] = db_analytics

        # Should use analytics transaction
        await execute_raw("SELECT 1", using="analytics")

        assert len(tx_analytics.calls) == 1
        assert len(tx_default.calls) == 0


class TestExecuteRawEdgeCases:
    """Test edge cases."""

    @pytest.mark.asyncio
    async def test_multiline_sql(self, reset_state):
        """Multiline SQL preserved."""
        stub = StubExecuteClient(["id"], [[1]])

        sql = """
            SELECT id, name
            FROM users
            WHERE age > $1
            ORDER BY name
        """
        await execute_raw(sql, [18], client=stub)

        assert stub.calls[0]["sql"] == sql

    @pytest.mark.asyncio
    async def test_complex_params(self, reset_state):
        """Complex param types passed through."""
        stub = StubExecuteClient(["id"], [[1]])

        params = [
            42,
            "string",
            3.14,
            True,
            None,
            ["list", "of", "values"],
            {"key": "value"},
        ]
        await execute_raw("SELECT ...", params, client=stub)

        assert stub.calls[0]["params"] == params
        assert stub.calls[0]["param_types"] == [
            None,
            None,
            None,
            None,
            None,
            {"kind": "array", "item": {"kind": "text"}},
            {"kind": "json_binary"},
        ]

    @pytest.mark.asyncio
    async def test_empty_sql(self, reset_state):
        """Empty SQL string passed through (db will error)."""
        stub = StubExecuteClient(["x"], [[1]])

        await execute_raw("", client=stub)

        assert stub.calls[0]["sql"] == ""


class SelectRowsClient:
    def __init__(self, response: bytes | Exception):
        self.response = response
        self.execute_calls = []
        self.rows_calls = []

    async def execute(self, ir):
        self.execute_calls.append(ir)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def execute_rows(self, ir):
        self.rows_calls.append(ir)
        assert ir["op"] == "select"
        return MsgpackResultSet([])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "params", "payload", "expected"),
    [
        ("SELECT $1 AS id", [7], [{"id": 7}, {"legacy": 8}], [{"id": 7}, {"legacy": 8}]),
        ("CREATE TABLE items (id int)", [], ([], []), []),
        ("INSERT INTO items VALUES ($1)", [7], ([], []), []),
        ("DELETE FROM items WHERE id = $1 RETURNING id", [7], (["id"], [[7]]), [{"id": 7}]),
    ],
)
async def test_raw_uses_execute_once(sql, params, payload, expected):
    client = SelectRowsClient(msgpack.packb(payload))
    assert await execute_raw(sql, params, client=client) == expected
    assert client.execute_calls == [
        {"proto": 1, "op": "raw", "table": "", "sql": sql, "params": params}
    ]
    assert client.rows_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ([], []),
        (([], [[]]), [{}]),
        ((["x", "x"], [[1, 2]], {}), [{"x": 2}]),
        (([], [], None, None), []),
        ((["day", "n"], [["2026-01-02", 7]], None, ["date", None]),
         [{"day": date(2026, 1, 2), "n": 7}]),
    ],
)
async def test_raw_accepts_wire_envelopes(payload, expected):
    client = SelectRowsClient(msgpack.packb(payload))
    assert await execute_raw("SELECT 1", client=client) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="nil"),
        pytest.param(0, id="scalar"),
        pytest.param({"id": 1}, id="bare-map"),
        pytest.param([{"id": 1}, []], id="mixed-legacy-rows"),
        pytest.param([{"id": 1}, {2: "value"}], id="non-string-legacy-key"),
        pytest.param([["id"]], id="missing-rows"),
        pytest.param([["id"], [], None, None, None], id="extra-slot"),
        pytest.param([[1], []], id="non-string-column"),
        pytest.param([["id"], {}], id="rows-map"),
        pytest.param([["id"], [{"id": 1}]], id="row-map"),
        pytest.param([["id"], [[1], []]], id="short-row"),
        pytest.param([["id"], [[1, 2]]], id="long-row"),
        pytest.param([["id"], [], 5], id="invalid-relations"),
        pytest.param([["id"], [], None, "uuid"], id="kinds-string"),
        pytest.param([["id"], [], None, []], id="kinds-width"),
        pytest.param([["id"], [], None, ["unknown"]], id="unknown-kind"),
        pytest.param([["id"], [], None, [[]]], id="non-string-kind"),
    ],
)
async def test_raw_rejects_malformed_write_response_once(payload):
    client = SelectRowsClient(msgpack.packb(payload))
    sql = "DELETE FROM items WHERE id = $1 RETURNING id"
    with pytest.raises(ValueError, match=r"^Invalid raw SQL result envelope$"):
        await execute_raw(sql, [7], client=client)
    assert client.execute_calls == [
        {"proto": 1, "op": "raw", "table": "", "sql": sql, "params": [7]}
    ]
    assert client.rows_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [RuntimeError("write failed"), b"\xc1"])
async def test_failed_write_is_executed_once(response):
    client = SelectRowsClient(response)
    sql = "DELETE FROM items RETURNING id"
    error = RuntimeError if isinstance(response, RuntimeError) else msgpack.FormatError
    with pytest.raises(error) as caught:
        await execute_raw(sql, client=client)
    if isinstance(response, RuntimeError):
        assert caught.value is response
    assert client.execute_calls == [
        {"proto": 1, "op": "raw", "table": "", "sql": sql, "params": []}
    ]
    assert client.rows_calls == []


class RawRow(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = Field(db_column="label")
    note: str = "default"

    class Meta:
        is_table = True
        table_name = "raw_model_rows"


class RawInitRow(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = Field(db_column="label")
    note: str = "default"

    class Meta:
        is_table = True
        table_name = "raw_model_init_rows"

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)


class RawReport(BaseModel):
    n: int
    elapsed: timedelta


def _payload(columns, rows, kinds=None) -> bytes:
    return msgpack.packb([columns, rows, None, kinds or [None] * len(columns)])


@pytest.mark.asyncio
async def test_model_rows_request_kinds_through_execute():
    client = SelectRowsClient(
        _payload(["n", "elapsed"], [[1, "P1DT3.000000S"]], [None, "timedelta"])
    )
    rows = await execute_raw("SELECT ...", [7], model=RawReport, client=client)
    assert rows == [RawReport(n=1, elapsed=timedelta(days=1, seconds=3))]
    assert client.execute_calls == [
        {
            "proto": 1,
            "op": "raw",
            "table": "",
            "sql": "SELECT ...",
            "params": [7],
            "result_kinds": True,
        }
    ]
    assert client.rows_calls == []


@pytest.mark.asyncio
async def test_dict_rows_request_no_kinds():
    client = SelectRowsClient(_payload(["n"], [[1]]))
    assert await execute_raw("SELECT ...", client=client) == [{"n": 1}]
    assert "result_kinds" not in client.execute_calls[0]


@pytest.mark.asyncio
async def test_model_rows_reject_a_malformed_envelope():
    client = SelectRowsClient(msgpack.packb([["id"], [[1, 2]]]))
    with pytest.raises(ValueError, match=r"^Invalid raw SQL result envelope$"):
        await execute_raw("DELETE ... RETURNING id", model=RawRow, client=client)
    assert len(client.execute_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [RawRow, RawInitRow])
async def test_a_row_with_every_column_loads_the_whole_model(model):
    payload = _payload(["id", "label", "note", "total"], [[1, "a", "x", 9]])
    [row] = await execute_raw(
        "SELECT ...", model=model, client=SelectRowsClient(payload)
    )
    assert (row.id, row.name, row.note) == (1, "a", "x")
    assert not isinstance(row.model_fields_set, _LoadedFieldsSet)
    assert not hasattr(row, "total")


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [RawRow, RawInitRow])
async def test_a_row_without_some_columns_loads_them_as_only_does(model):
    payload = _payload(["id", "label", "total"], [[1, "a", 9], [2, "b", 9]])
    rows = await execute_raw(
        "SELECT ...", model=model, client=SelectRowsClient(payload)
    )
    assert [(row.id, row.name, row.note) for row in rows] == [
        (1, "a", "default"),
        (2, "b", "default"),
    ]
    for row in rows:
        assert isinstance(row.model_fields_set, _LoadedFieldsSet)
        assert row.model_fields_set == {"id", "name"}


@pytest.mark.asyncio
async def test_legacy_rows_load_each_row_by_its_own_keys():
    payload = msgpack.packb(
        [{"id": 1, "label": "a", "note": "x"}, {"id": 2, "label": "b"}]
    )
    rows = await execute_raw(
        "SELECT ...", model=RawRow, client=SelectRowsClient(payload)
    )
    assert [row.model_fields_set for row in rows] == [
        {"id", "name", "note"},
        {"id", "name"},
    ]
    assert all(isinstance(row.model_fields_set, _LoadedFieldsSet) for row in rows)


@pytest.mark.asyncio
async def test_a_row_that_does_not_validate_raises_validation_error():
    payload = _payload(["n", "elapsed"], [["x", None]])
    with pytest.raises(ValidationError):
        await execute_raw(
            "SELECT ...", model=RawReport, client=SelectRowsClient(payload)
        )


@pytest.mark.asyncio
async def test_first_use_preserves_non_table_model_fields():
    from sway.models.registry import ensure_finalized

    class Author(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

    class Dto(Model):
        author: Author
        total: int

    ensure_finalized(Dto)
    assert list(Dto.model_fields) == ["author", "total"]
    client = SelectRowsClient(_payload(["author", "total"], [[{"id": 1}, 3]]))
    rows = await execute_raw("SELECT ...", model=Dto, client=client)
    assert list(Dto.model_fields) == ["author", "total"]
    assert rows == [Dto(author=Author(id=1), total=3)]
