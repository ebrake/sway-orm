import subprocess
import sys
from types import ModuleType
from unittest.mock import AsyncMock, Mock

import pytest

from sway._msgpack import msgpack
from sway.core import wrapper
from sway.core.wrapper import _load_functions
from sway.db import pool
from sway.db.pool import AsyncDatabase
from sway.queries._result_set import MsgpackResultSet, fetch_result


@pytest.mark.asyncio
async def test_stale_core_uses_raising_stubs(monkeypatch, capsys):
    stale_core = ModuleType("sway._sway_core")
    stale_render = Mock()
    stale_core.__dict__.update(__abi_version__=5, render_sql_debug=stale_render)
    monkeypatch.setitem(sys.modules, "sway._sway_core", stale_core)

    functions = _load_functions()

    warning = capsys.readouterr().err
    expected = wrapper.EXPECTED_ABI_VERSION
    assert f"ABI version mismatch: expected {expected}, got 5" in warning
    assert "Reinstall sway-orm, or run make build-core-dev" in warning
    with pytest.raises(RuntimeError, match="missing 'prepare_postgres'"):
        functions["prepare_postgres"](b"")
    with pytest.raises(RuntimeError, match="missing 'render_sql_debug'"):
        functions["render_sql_debug"](b"")
    from sway import core
    from sway.db import schema
    from sway.migrations.context import MigrationContext

    monkeypatch.setattr(core, "SchemaReplay", functions["SchemaReplay"])
    for mode in ("collect", "execute"):
        ctx = MigrationContext(mode=mode)
        with pytest.raises(RuntimeError, match="Reinstall sway-orm"):
            ctx.create_table("events", [], primary_key=["id", "part"])
        assert ctx.get_collected_operations() == [] and ctx._sql_statements == []
    database = Mock(spec=AsyncDatabase, url="postgresql://localhost/example")
    dispatch = AsyncMock()
    monkeypatch.setattr(schema, "execute_raw", dispatch)
    monkeypatch.setattr(
        schema, "migration_compute_diff", functions["migration_compute_diff"]
    )
    with pytest.raises(RuntimeError, match="Reinstall sway-orm"):
        await schema.create_tables(database)
    dispatch.assert_not_called()
    stale_render.assert_not_called()


def test_compiler_and_backend_exports():
    core = pytest.importorskip("sway._sway_core")

    from sway.core import _psycopg

    assert core.__abi_version__ == wrapper.EXPECTED_ABI_VERSION
    assert wrapper.prepare_postgres is core.prepare_postgres
    assert wrapper.explain_query is _psycopg.explain
    assert wrapper.execute_rows is _psycopg.execute_rows
    assert wrapper.execute_rows_in_transaction is _psycopg.execute_rows_in_transaction


class ExecuteOverride(AsyncDatabase):
    async def execute(self, ir):
        return await super().execute({**ir, "traced": True})


class ExecuteAndRowsOverride(ExecuteOverride):
    async def execute(self, ir):
        return await super().execute(ir)

    async def execute_rows(self, ir):
        return await super().execute_rows(ir)


class RowsOverride(AsyncDatabase):
    async def execute_rows(self, ir):
        return await super().execute_rows(ir)


class ForwardingClient:
    def __init__(self, url, *, auto_register):
        self.db = AsyncDatabase(url, auto_register=auto_register)

    def __getattr__(self, name):
        return getattr(self.db, name)

    async def execute(self, ir):
        return await self.db.execute({**ir, "traced": True})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_type", "use_native_rows"),
    [
        (ExecuteOverride, False),
        (ExecuteAndRowsOverride, True),
        (ForwardingClient, False),
        (AsyncDatabase, True),
        (RowsOverride, True),
    ],
)
async def test_fetch_result_respects_execute_owner(
    monkeypatch, client_type, use_native_rows
):
    url = "postgresql://localhost/test"
    ir = {"op": "select"}
    native_rows = MsgpackResultSet([["id"], [[1]]])
    execute_rows = AsyncMock(return_value=native_rows)
    execute = AsyncMock(return_value=msgpack.packb([["id"], [[2]]]))
    monkeypatch.setattr(pool, "_execute_rows", execute_rows)
    monkeypatch.setattr(pool, "_execute", execute)
    monkeypatch.setattr(AsyncDatabase, "_pack_query", lambda _self, query: query)
    client = client_type(url, auto_register=False)

    rows = await fetch_result(client, ir)

    if use_native_rows:
        assert rows is native_rows
        execute_rows.assert_awaited_once_with("default", ir)
        execute.assert_not_called()
    else:
        assert rows.column(0) == [2]
        execute.assert_awaited_once_with("default", {**ir, "traced": True})
        execute_rows.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_result_respects_instance_execute_override(monkeypatch):
    client = AsyncDatabase("postgresql://localhost/test", auto_register=False)
    execute = AsyncMock(return_value=msgpack.packb([["id"], [[2]]]))
    execute_rows = AsyncMock()
    monkeypatch.setattr(client, "execute", execute)
    monkeypatch.setattr(pool, "_execute_rows", execute_rows)
    ir = {"op": "select"}

    rows = await fetch_result(client, ir)

    assert rows.column(0) == [2]
    execute.assert_awaited_once_with(ir)
    execute_rows.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_result_uses_rows_mixin_before_database():
    expected_ir = {"op": "select"}
    native_rows = MsgpackResultSet([["id"], [[1]]])

    class NativeRowsMixin:
        async def execute_rows(self, ir):
            assert ir == expected_ir
            return native_rows

    class Client(NativeRowsMixin, AsyncDatabase):
        pass

    client = Client("postgresql://localhost/test", auto_register=False)

    assert await fetch_result(client, expected_ir) is native_rows


@pytest.mark.asyncio
async def test_fetch_result_respects_slotted_execute_override():
    class Client(AsyncDatabase):
        __slots__ = ("execute",)

        async def execute_rows(self, ir):
            pytest.fail(f"execute_rows bypassed the slotted execute override for {ir}")

    client = Client("postgresql://localhost/test", auto_register=False)
    execute = AsyncMock(return_value=msgpack.packb([["id"], [[2]]]))
    client.execute = execute
    ir = {"op": "select"}

    rows = await fetch_result(client, ir)

    assert rows.column(0) == [2]
    execute.assert_awaited_once_with(ir)


def test_native_types_report_bundled_module():
    assert wrapper.IntegrityError.__module__ == "sway._sway_core"
    assert wrapper.SchemaReplay.__module__ == "sway._sway_core"


def test_import_sway_leaves_top_level_extension_unloaded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, sway; assert '_sway_core' not in sys.modules",
        ],
        check=True,
    )


def test_stale_key_binding_is_required_only_for_explicit_keys(monkeypatch):
    from sway import Model
    from sway import core
    from sway.models.registry import registered_tables

    missing = wrapper._make_stub("ModelKeys")
    monkeypatch.setattr(core, "ModelKeys", missing)

    class LegacyWithoutCore(Model):
        value: int

        class Meta:
            is_table = True

    assert LegacyWithoutCore in registered_tables().values()
    with pytest.raises(RuntimeError, match="Reinstall sway-orm"):

        class ExplicitWithoutCore(Model):
            value: int
            other: int

            class Meta:
                is_table = True
                primary_key = ("value", "other")
