from __future__ import annotations

from typing import assert_type

from module import Pet
from sibling import Clinic, Owner


async def run() -> tuple[list[Pet], list[Owner]]:
    pet = await Pet.create(vet=Clinic.Vet(id=1))
    assert_type(pet.vet, Clinic.Vet | None)
    return await Pet.all(), await Owner.all()
