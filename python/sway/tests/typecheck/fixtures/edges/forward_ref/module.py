"""Edge: string forward ref to sibling Model in same module."""

from __future__ import annotations

from sway import Field, Model


class Category(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = Field(default="")
    items: list[Item] = Field(db_reverse_fk="category_id")

    class Meta:
        is_table = True


class Item(Model):
    id: int | None = Field(default=None, db_pk=True)
    name: str = Field(default="")
    category: "Category | None" = Field(default=None)

    class Meta:
        is_table = True


class Book(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True


class NamedModel(Model):
    def label(self) -> str:
        return "note"


class Catalog(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True

    class Note(NamedModel):
        id: int = Field(db_pk=True)
        book: "Book" = Field(default=None)

        class Meta:
            is_table = True
