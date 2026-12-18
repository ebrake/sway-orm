"""Many-to-many prefetch resolves the through table by path and foreign keys."""

import pytest

from sway import Field, Model
from sway.exceptions import FieldLookupError
from sway.models.registry import register_table
from sway.tests.helpers import StubExecuteClient


class Stamp(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True
        table_name = "dotted_stamps"


class Folio(Model):
    id: int = Field(db_pk=True)
    stamps: list[Stamp] = Field(
        db_m2m=True, db_through="test_through_model.FolioStamp"
    )

    class Meta:
        is_table = True
        table_name = "dotted_folios"


class FolioStamp(Model):
    id: int = Field(db_pk=True)
    folio: Folio
    stamp: Stamp

    class Meta:
        is_table = True
        table_name = "dotted_folio_stamps"


class Badge(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True
        table_name = "ambiguous_badges"


class Player(Model):
    id: int = Field(db_pk=True)
    badges: list[Badge] = Field(db_m2m=True, db_through="Award")

    class Meta:
        is_table = True
        table_name = "ambiguous_players"


class Awards:
    """Holds the through model outside the module scope of Player."""

    class Award(Model):
        id: int = Field(db_pk=True)
        player: Player
        badge: Badge

        class Meta:
            is_table = True
            table_name = "ambiguous_awards"


class Decoys:
    """Holds a model with the same name that links other models."""

    class Award(Model):
        id: int = Field(db_pk=True)
        folio: Folio
        stamp: Stamp

        class Meta:
            is_table = True
            table_name = "decoy_awards"


class Award(Model):
    """Shares the scope of Player and the through name, but links other models."""

    id: int = Field(db_pk=True)
    folio: Folio
    stamp: Stamp

    class Meta:
        is_table = True
        table_name = "scoped_decoy_awards"


class Club:
    """Nests a source model whose through model is declared at module level."""

    class Member(Model):
        id: int = Field(db_pk=True)
        badges: list[Badge] = Field(db_m2m=True, db_through="Membership")

        class Meta:
            is_table = True
            table_name = "club_members"


class Elsewhere:
    """Holds a same-named through model that links the same models."""

    class Membership(Model):
        id: int = Field(db_pk=True)
        member: Club.Member
        badge: Badge

        class Meta:
            is_table = True
            table_name = "elsewhere_memberships"


class Membership(Model):
    """Shares the module of Club.Member, so it wins over Elsewhere.Membership."""

    id: int = Field(db_pk=True)
    member: Club.Member
    badge: Badge

    class Meta:
        is_table = True
        table_name = "club_memberships"


@pytest.mark.asyncio
async def test_many_to_many_through_model_by_trailing_dotted_path():
    for model in (Stamp, Folio, FolioStamp):
        register_table(model)
    client = StubExecuteClient([(["id"], [[1]]), (["folio_id", "stamp_id"], [])])
    await Folio.prefetch("stamps").fetch_models(client)
    tables = [call["table"] for call in client.calls]
    assert tables == ["dotted_folios", "dotted_folio_stamps"]


@pytest.mark.asyncio
async def test_many_to_many_through_model_named_like_another_model():
    for model in (Badge, Player, Awards.Award, Decoys.Award):
        register_table(model)
    client = StubExecuteClient([(["id"], [[1]]), (["player_id", "badge_id"], [])])
    await Player.prefetch("badges").fetch_models(client)
    tables = [call["table"] for call in client.calls]
    assert tables == ["ambiguous_players", "ambiguous_awards"]


@pytest.mark.asyncio
async def test_many_to_many_through_model_skips_same_scope_decoy():
    for model in (Badge, Player, Award, Awards.Award):
        register_table(model)
    client = StubExecuteClient([(["id"], [[1]]), (["player_id", "badge_id"], [])])
    await Player.prefetch("badges").fetch_models(client)
    tables = [call["table"] for call in client.calls]
    assert tables == ["ambiguous_players", "ambiguous_awards"]


@pytest.mark.asyncio
async def test_nested_source_prefers_through_model_in_its_module():
    for model in (Badge, Club.Member, Elsewhere.Membership, Membership):
        register_table(model)
    client = StubExecuteClient([(["id"], [[1]]), (["member_id", "badge_id"], [])])
    await Club.Member.prefetch("badges").fetch_models(client)
    tables = [call["table"] for call in client.calls]
    assert tables == ["club_members", "club_memberships"]


@pytest.mark.asyncio
async def test_ambiguous_many_to_many_foreign_keys_raise_before_link_query():
    class Label(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

    class Entry(Model):
        id: int = Field(db_pk=True)
        labels: list[Label] = Field(db_m2m=True, db_through="EntryLabel")

        class Meta:
            is_table = True

    class EntryLabel(Model):
        id: int = Field(db_pk=True)
        entry: Entry
        label: Label
        previous_label: Label

        class Meta:
            is_table = True

    client = StubExecuteClient([(["id"], [[1]])])
    with pytest.raises(FieldLookupError, match="exactly one foreign key"):
        await Entry.prefetch("labels").fetch_models(client)
    assert len(client.calls) == 1
