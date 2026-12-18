"""Nested factories with stringized annotations."""

from __future__ import annotations

from sway import Field, Model


class Item(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True


def test_postponed_annotation_finds_enclosing_table():
    class Widget(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    def make_order():
        class Order(Model):
            widget: Widget | None = None

            class Meta:
                is_table = True

        return Order

    order = make_order()
    assert order.model_fields["widget"].annotation == Widget | None
    assert '"widget_code"' in order.query().sql()[0]


def test_postponed_annotation_prefers_enclosing_table_over_module():
    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    def make_order():
        class Order(Model):
            item: Item

            class Meta:
                is_table = True

        return Order

    order = make_order()
    assert order.model_fields["item"].annotation is Item
    assert order._db_meta.field_metadata["item"].foreign_key.target_field == "code"


def test_postponed_annotation_prefers_explicit_and_captured_bindings():
    def make_app():
        class Item(Model):
            code: str = Field(db_pk=True)

            class Meta:
                is_table = True

        def explicit(Item=Item):
            class Order(Model):
                item: Item

                class Meta:
                    is_table = True

            return Order

        def captured():
            class Order(Model):
                item: Item

                class Meta:
                    is_table = True

            return Order, Item

        def implicit():
            class Order(Model):
                item: Item

                class Meta:
                    is_table = True

            return Order

        return Item, explicit, captured, implicit

    original, explicit, captured, implicit = make_app()
    latest, *_ = make_app()
    assert explicit().model_fields["item"].annotation is original
    order, bound = captured()
    assert order.model_fields["item"].annotation is bound is original
    assert implicit().model_fields["item"].annotation is latest
