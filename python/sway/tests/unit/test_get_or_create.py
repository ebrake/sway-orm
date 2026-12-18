"""Insert outcomes and hooks for get_or_create()."""

import pytest

from sway import Field, Model
from sway.exceptions import CheckViolationError, ManagerError, UniqueViolationError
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
@pytest.mark.parametrize("error_type", [UniqueViolationError, CheckViolationError])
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
    assert len(client.calls) == (2 if error_type is UniqueViolationError else 1)
