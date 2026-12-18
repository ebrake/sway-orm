"""Insert outcomes and hooks for get_or_create()."""

import psycopg
import pytest

from sway import Field, Model
from sway.core import wrapper
from sway.core._psycopg import _database_errors
from sway.db.transaction import AsyncTransaction, AtomicTransactionContext
from sway.exceptions import (
    CheckViolationError,
    ExclusionViolationError,
    IntegrityError,
    ManagerError,
    UniqueViolationError,
)
from sway.queries._result_set import _supports_capability
from sway.queries.base import _translate_core_error
from sway.tests.helpers import StubExecuteClient


TICKET_HOOKS: list[str] = []


class Ticket(Model):
    id: int | None = Field(default=None, db_pk=True)
    code: str

    class Meta:
        is_table = True

    async def pre_save(self, *, is_create: bool, update_fields=None) -> None:
        TICKET_HOOKS.append("pre_save")

    async def post_save(self, *, is_create: bool, update_fields=None) -> None:
        TICKET_HOOKS.append(f"post_save({is_create})")


EMPTY_RETURNING = {"affected": 0, "columns": [], "rows": []}
INSERTED = {"affected": 1, "columns": ["id", "code"], "rows": [[7, "a"]]}


class SavepointClient(StubExecuteClient):
    """Stub client that records which statements ran in a savepoint."""

    def __init__(self, payloads):
        super().__init__(payloads)
        self.savepoint_ops: list[str] = []

    async def execute_in_savepoint(self, ir):
        self.savepoint_ops.append(ir["op"])
        return await self.execute(ir)


@pytest.mark.asyncio
async def test_get_or_create_returns_the_row_a_concurrent_insert_created():
    TICKET_HOOKS.clear()

    class LosingClient(StubExecuteClient):
        async def execute(self, ir):
            if ir["op"] == "insert":
                self.calls.append(ir)
                raise UniqueViolationError("duplicate code")
            return await super().execute(ir)

    client = LosingClient([([], []), (["id", "code"], [[7, "a"]])])
    ticket, created = await Ticket.get_or_create(code="a", client=client)
    assert (ticket.id, created) == (7, False)
    assert [call["op"] for call in client.calls] == ["select", "insert", "select"]
    assert not client.calls[1].get("on_conflict")
    assert TICKET_HOOKS == ["pre_save"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [{}, {"code__contains": "a"}])
async def test_get_or_create_requires_values_only_after_a_miss(filters):
    TICKET_HOOKS.clear()
    client = StubExecuteClient([(["id", "code"], [[7, "a"]]), ([], [])])
    ticket, created = await Ticket.get_or_create(client=client, **filters)
    assert (ticket.id, created) == (7, False)
    with pytest.raises(ManagerError, match="requires field values or defaults"):
        await Ticket.get_or_create(client=client, **filters)
    assert [call["op"] for call in client.calls] == ["select", "select"]
    assert TICKET_HOOKS == []


@pytest.mark.asyncio
async def test_save_reports_creation_even_without_returned_rows():
    TICKET_HOOKS.clear()
    client = StubExecuteClient([EMPTY_RETURNING])
    await Ticket(code="a").save(client=client)
    assert not client.calls[0].get("on_conflict")
    assert TICKET_HOOKS == ["pre_save", "post_save(True)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type",
    [UniqueViolationError, ExclusionViolationError, CheckViolationError, IntegrityError],
)
async def test_autocommit_preserves_insert_error(error_type):
    error = error_type("original constraint")

    class FailingClient(StubExecuteClient):
        async def execute(self, ir):
            if ir["op"] == "insert":
                raise error
            return await super().execute(ir)

    client = FailingClient([([], []), ([], [])])
    with pytest.raises(error_type) as caught:
        await Ticket.get_or_create(code="a", client=client)
    assert caught.value is error
    retried = error_type in (UniqueViolationError, ExclusionViolationError)
    assert len(client.calls) == (2 if retried else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [UniqueViolationError, ExclusionViolationError])
async def test_get_or_create_preserves_violation_when_retry_fails(error_type):
    violation = error_type("original constraint")
    lookup_error = wrapper.DatabaseError("current transaction is aborted")
    lookup_error.__cause__ = psycopg.errors.InFailedSqlTransaction()

    class LosingClient(StubExecuteClient):
        async def execute(self, ir):
            if ir["op"] == "insert":
                raise violation
            if self.calls:
                raise lookup_error
            return await super().execute(ir)

    client = LosingClient([([], [])])
    with pytest.raises(error_type) as caught:
        await Ticket.get_or_create(code="a", client=client)
    assert caught.value is violation
    assert caught.value.__cause__ is lookup_error


@pytest.mark.asyncio
async def test_get_or_create_propagates_unrelated_retry_error():
    lookup_error = wrapper.DatabaseError("pool timeout")

    class LosingClient(StubExecuteClient):
        async def execute(self, ir):
            if ir["op"] == "insert":
                raise UniqueViolationError("duplicate code")
            if self.calls:
                raise lookup_error
            return await super().execute(ir)

    with pytest.raises(wrapper.DatabaseError) as caught:
        await Ticket.get_or_create(code="a", client=LosingClient([([], [])]))
    assert caught.value is lookup_error


@pytest.mark.asyncio
async def test_get_or_create_recovers_after_core_exclusion_violation():
    class LosingClient(StubExecuteClient):
        async def execute(self, ir):
            if ir["op"] == "insert":
                raise wrapper.ExclusionViolationError("overlapping code")
            return await super().execute(ir)

    client = LosingClient([([], []), (["id", "code"], [[7, "a"]])])
    ticket, created = await Ticket.get_or_create(code="a", client=client)
    assert (ticket.id, created) == (7, False)


def test_exclusion_violation_maps_to_its_own_class():
    with pytest.raises(wrapper.ExclusionViolationError) as caught:
        with _database_errors():
            raise psycopg.errors.ExclusionViolation("conflicting key value")
    error = _translate_core_error(caught.value)
    assert type(error) is ExclusionViolationError
    assert isinstance(error, IntegrityError)


@pytest.mark.asyncio
async def test_post_save_unique_violation_is_not_a_lost_race(monkeypatch):
    async def failing_post_save(self, *, is_create, update_fields=None):
        raise UniqueViolationError("audit row exists")

    monkeypatch.setattr(Ticket, "post_save", failing_post_save)
    client = StubExecuteClient([([], []), INSERTED])
    with pytest.raises(UniqueViolationError, match="audit row exists"):
        await Ticket.get_or_create(code="a", client=client)
    assert [call["op"] for call in client.calls] == ["select", "insert"]


@pytest.mark.asyncio
async def test_get_or_create_uses_plain_insert_for_disabled_capabilities():
    class PlainClient(StubExecuteClient):
        execute_in_savepoint = None
        execute_rows = None

        async def execute(self, ir):
            return await super().execute(ir)

    client = PlainClient([([], []), INSERTED])
    assert not _supports_capability(client, "execute_in_savepoint")
    assert not _supports_capability(client, "execute_rows")
    ticket, created = await Ticket.get_or_create(code="a", client=client)
    assert (ticket.id, created) == (7, True)
    assert [call["op"] for call in client.calls] == ["select", "insert"]


@pytest.mark.asyncio
async def test_custom_client_opts_into_the_insert_savepoint():
    TICKET_HOOKS.clear()
    client = SavepointClient([([], []), INSERTED])
    ticket, created = await Ticket.get_or_create(code="a", client=client)
    assert (ticket.id, created) == (7, True)
    assert [call["op"] for call in client.calls] == ["select", "insert"]
    assert client.savepoint_ops == ["insert"]
    assert TICKET_HOOKS == ["pre_save", "post_save(True)"]


@pytest.mark.asyncio
async def test_inherited_savepoint_method_never_bypasses_an_overridden_execute():
    class LoggingClient(SavepointClient):
        def __init__(self, payloads):
            super().__init__(payloads)
            self.logged: list[str] = []

        async def execute(self, ir):
            self.logged.append(ir["op"])
            return await super().execute(ir)

    client = LoggingClient([([], []), INSERTED])
    _, created = await Ticket.get_or_create(code="a", client=client)
    assert created
    assert client.logged == ["select", "insert"]
    assert client.savepoint_ops == []


@pytest.mark.parametrize("client_type", [AsyncTransaction, AtomicTransactionContext])
def test_sway_transactions_offer_the_savepoint(client_type):
    client = object.__new__(client_type)
    assert _supports_capability(client, "execute_in_savepoint")


def test_transaction_overriding_execute_must_also_override_execute_in_savepoint():
    class CustomTransaction(AsyncTransaction):
        async def execute(self, ir):
            return await super().execute(ir)

    class SavepointTransaction(AsyncTransaction):
        async def execute(self, ir):
            return await super().execute(ir)

        async def execute_in_savepoint(self, ir):
            return await super().execute_in_savepoint(ir)

    client = object.__new__(CustomTransaction)
    assert not _supports_capability(client, "execute_in_savepoint")
    client_with_savepoint = object.__new__(SavepointTransaction)
    assert _supports_capability(client_with_savepoint, "execute_in_savepoint")
