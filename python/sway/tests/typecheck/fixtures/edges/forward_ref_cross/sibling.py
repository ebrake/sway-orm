"""Sibling module for forward_ref_cross — defines the Owner model."""

from __future__ import annotations

from sway import Field, Model


class Owner(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = Field(default="")

    class Meta:
        is_table = True


class Clinic:
    class Vet(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True


Vet = Clinic.Vet
