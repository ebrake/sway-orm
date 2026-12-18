"""Nested model namespaces and table registration."""

import sys
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

from sway import Field, Model
from sway.models.registry import assert_no_pending_models, registered_tables


class Item(Model):
    id: int = Field(db_pk=True)
    price: int

    class Meta:
        is_table = True


class Author(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True


if TYPE_CHECKING:
    # The runtime test deliberately leaves these names out of module globals.
    Shelf = Book = Appendix = Widget = Model
    CodeType = Label = MissingValue = str


class Catalog:
    class Shelf(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "catalog_shelves"

    class Book(Model):
        id: int = Field(db_pk=True)
        shelf: Shelf | None = None

        class Meta:
            is_table = True
            table_name = "catalog_books"

    class Note(Model):
        id: int = Field(db_pk=True)
        book: "Book"
        # A later sibling, which resolves once it is defined.
        appendix: Appendix | None = None

        class Meta:
            is_table = True
            table_name = "catalog_notes"

    class Appendix(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True
            table_name = "catalog_appendices"


def test_models_nested_in_a_class_body_resolve_their_siblings():
    assert_no_pending_models()
    for model, field, target in [
        (Catalog.Book, "shelf", Catalog.Shelf),
        (Catalog.Note, "book", Catalog.Book),
        (Catalog.Note, "appendix", Catalog.Appendix),
    ]:
        key = model._db_meta.field_metadata[field].foreign_key
        assert key is not None and key.target_field == "id"
        assert model.model_fields[field].annotation in (target, target | None)
    assert "Shelf" not in globals() and "Book" not in globals()


def test_module_level_subclass_resolves_inherited_nested_annotations(monkeypatch):
    module = ModuleType("special_books")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    vars(module)["Catalog"] = Catalog
    exec(
        """
class SpecialBook(Catalog.Book):
    class Meta:
        is_table = True
""",
        vars(module),
    )

    assert_no_pending_models()
    book = module.SpecialBook
    assert book._db_meta.field_metadata["shelf"].python_type is Catalog.Shelf
    assert book(id=1, shelf=Catalog.Shelf(id=2)).shelf_id == 2
    assert "Shelf" not in vars(module)


@pytest.mark.parametrize("invalid", ["primary_key = ('missing',)", ""])
def test_failed_module_redefinition_preserves_previous_binding(monkeypatch, invalid):
    module = ModuleType("part_models")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(
        """
from sway import Field, Model

class Part(Model):
    code: str = Field(db_pk=True)

    class Meta:
        is_table = True
""",
        vars(module),
    )
    first = module.Part
    with pytest.raises(ValueError, match="primary_key|db_nulls_distinct"):
        exec(
            f"""
class Part(Model):
    id: int = Field(db_pk=True)
    label: str = Field(db_nulls_distinct=False)

    class Meta:
        is_table = True
        {invalid}
""",
            vars(module),
        )

    assert module.Part is registered_tables()["part_models.Part"] is first


def test_pending_sibling_ignores_failed_definition():
    class Shipment(Model):
        id: int = Field(db_pk=True)
        part: "Part"

        class Meta:
            is_table = True

    with pytest.raises(ValueError, match="db_nulls_distinct"):

        class Part(Model):
            id: int = Field(db_pk=True)
            label: str = Field(db_nulls_distinct=False)

            class Meta:
                is_table = True

    class Part(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    assert_no_pending_models()
    assert Shipment.model_fields["part"].annotation is Part
    assert Shipment(id=1, part=Part(code="abc")).model_dump()["part_code"] == "abc"
    assert "part_id" not in Shipment.model_fields


@pytest.mark.parametrize("failure", ["class creation", "finalization"])
def test_failed_local_redefinition_does_not_shadow_the_earlier_class(failure):
    class Part(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    first = Part
    if failure == "class creation":
        with pytest.raises(ValueError, match="primary_key"):

            class Part(Model):
                code: str = Field(db_pk=True)

                class Meta:
                    is_table = True
                    primary_key = ("missing",)

    else:
        with pytest.raises(ValueError, match="db_nulls_distinct"):

            class Part(Model):
                code: str = Field(db_pk=True)
                label: str = Field(db_nulls_distinct=False)

                class Meta:
                    is_table = True

    class Shipment(Model):
        id: int = Field(db_pk=True)
        part: "Part"

        class Meta:
            is_table = True

    key = Shipment._db_meta.field_metadata["part"].foreign_key
    assert key is not None
    assert key.target == f"{first.__module__}.{first.__qualname__}"
    assert Shipment.model_fields["part"].annotation is first
    assert registered_tables()[key.target] is first
    assert "JOIN" in Shipment.join("part").sql()[0]


def test_local_model_does_not_replace_module_class():
    original = globals()["Item"]

    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    class Order(Model):
        id: int = Field(db_pk=True)
        item: Item

        class Meta:
            is_table = True

    assert globals()["Item"] is original
    key = Order._db_meta.field_metadata["item"].foreign_key
    assert key is not None and key.target_field == "code"


def test_nested_factory_prefers_enclosing_table_over_module_name():
    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    def make_order():
        class Order(Model):
            id: int = Field(db_pk=True)
            item: "Item"

            class Meta:
                is_table = True

        return Order

    order = make_order()
    assert order.model_fields["item"].annotation is Item
    assert order._db_meta.field_metadata["item"].foreign_key.target_field == "code"


def test_delayed_factory_uses_explicit_binding_before_latest_registration():
    def make_app(prefix):
        class Item(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True
                table_name = f"{prefix}_items"

        def make_order(Item=Item):
            class Order(Model):
                item: "Item"

                class Meta:
                    is_table = True

            return Order

        return make_order

    a = make_app("a")
    b = make_app("b")
    assert a().model_fields["item"].annotation.get_table_name() == "a_items"
    assert b().model_fields["item"].annotation.get_table_name() == "b_items"


def test_local_annotation_resolves_model_returned_by_another_scope():
    def make_author():
        class Author(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

        return Author

    Author = make_author()

    class Post(Model):
        id: int = Field(db_pk=True)
        author: "Author"

        class Meta:
            is_table = True

    assert_no_pending_models()
    assert Post.model_fields["author"].annotation is Author
    assert "author_id" in Post.model_fields
    key = Post._db_meta.field_metadata["author"].foreign_key
    assert key is not None and key.column_name == "author_id"
    assert key.target == f"{Author.__module__}.{Author.__qualname__}"
    author = Author(id=1)
    assert Post(id=2, author=author).author is author


def test_local_non_table_annotation_uses_latest_factory_definition():
    def make_customer():
        class Address(Model):
            city: str

        class Customer(Model):
            id: int = Field(db_pk=True)
            addresses: list["Address"] = Field(db_type="JSONB")

            class Meta:
                is_table = True

        assert_no_pending_models()
        field = Customer._db_meta.field_metadata["addresses"]
        assert field.python_type == list[Address]
        column_types = Customer._db_meta.column_types
        assert column_types is not None
        assert column_types["addresses"] == {"kind": "json_binary"}
        assert field.foreign_key is None
        assert not Customer._db_meta.fk_links
        assert "addresses_id" not in Customer.model_fields
        assert "addresses_id" not in Customer._db_meta.field_metadata
        return Customer, Address

    first, first_address = make_customer()
    second, second_address = make_customer()
    assert first_address is not second_address
    assert first.model_fields["addresses"].annotation == list[first_address]
    assert second.model_fields["addresses"].annotation == list[second_address]


def test_local_forward_reference_waits_for_current_factory_definition():
    def make_customer():
        class Customer(Model):
            id: int = Field(db_pk=True)
            addresses: list["Address"] = Field(db_type="JSONB")

            class Meta:
                is_table = True

        class Address(Model):
            city: str

        assert_no_pending_models()
        assert (
            Customer._db_meta.field_metadata["addresses"].python_type == list[Address]
        )
        return Customer, Address

    first, first_address = make_customer()
    second, second_address = make_customer()
    assert first_address is not second_address
    assert first.model_fields["addresses"].annotation == list[first_address]
    assert second.model_fields["addresses"].annotation == list[second_address]


def test_inherited_annotations_use_the_declaring_scope(monkeypatch):
    module = ModuleType("inherited_models")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(
        """
from sway import Field, Model

class Catalog:
    class Node(Model):
        id: int = Field(db_pk=True)
        parent: "Node | None" = None
        shelf: "Shelf"

        class Meta:
            is_table = True

    class Shelf(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

    class Base(Model):
        shelf: Shelf | None = None

    class Book(Base):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

class SpecialNode(Catalog.Node):
    class Meta:
        is_table = True

class Item(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True

class LegacyItem(Model):
    code: str = Field(db_pk=True)

    class Meta:
        is_table = True

def make_base():
    Item = LegacyItem

    class Base(Model):
        id: int = Field(db_pk=True)

    return Base

class Order(make_base()):
    item: "Item"

    class Meta:
        is_table = True
""",
        vars(module),
    )
    assert_no_pending_models()
    for model, field, target in [
        (module.SpecialNode, "parent", module.Catalog.Node),
        (module.SpecialNode, "shelf", module.Catalog.Shelf),
        (module.Catalog.Book, "shelf", module.Catalog.Shelf),
        (module.Order, "item", module.Item),
    ]:
        key = model._db_meta.field_metadata[field].foreign_key
        assert key.target == f"{target.__module__}.{target.__qualname__}"
        assert model.model_fields[field].annotation in (target, target | None)
        assert f"{field}_id" in model.model_fields
    assert "item_code" not in module.Order.model_fields


def _order_then_local_item_unquoted():
    class Order(Model):
        item: Item

        class Meta:
            is_table = True

    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True


def _order_then_local_item_quoted():
    class Order(Model):
        item: "Item"

        class Meta:
            is_table = True

    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True


@pytest.mark.parametrize(
    "factory", [_order_then_local_item_unquoted, _order_then_local_item_quoted]
)
def test_later_sibling_cannot_shadow_module_table_in_factory(factory):
    # Python binds the local Item only after its class is created, so both
    # forms first resolve to the module table.
    with pytest.raises(
        ValueError,
        match=r"Order.item already resolved to [\w.]*test_nested_models\.Item\. "
        r"Define .*_order_then_local_item_\w+.<locals>.Item first",
    ):
        factory()


def test_later_sibling_cannot_shadow_enclosing_table():
    class Item(Model):
        id: int = Field(db_pk=True)

        class Meta:
            is_table = True

    def make_order():
        class Order(Model):
            item: "Item"

            class Meta:
                is_table = True

        class Item(Model):
            code: str = Field(db_pk=True)

            class Meta:
                is_table = True

    with pytest.raises(
        ValueError,
        match=r"Order.item already resolved to .*Item.*make_order.<locals>.Item first",
    ):
        make_order()


def test_later_sibling_cannot_shadow_module_table():
    with pytest.raises(
        ValueError,
        match=r"Order.item already resolved to .*test_nested_models.Item.*Shop.Item first",
    ):

        class Shop:
            class Order(Model):
                item: "Item"

                class Meta:
                    is_table = True

            class Item(Model):
                code: str = Field(db_pk=True)

                class Meta:
                    is_table = True


def test_inherited_forward_reference_to_later_sibling():
    class Catalog:
        class Base(Model):
            shelf: "Shelf | None" = None

        class Shelf(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

        class Book(Base):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

    def factory():
        class Base(Model):
            shelf: "Shelf | None" = None

        class Shelf(Model):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

        class Book(Base):
            id: int = Field(db_pk=True)

            class Meta:
                is_table = True

        return Book, Shelf

    for book, shelf in [(Catalog.Book, Catalog.Shelf), factory(), factory()]:
        assert_no_pending_models()
        assert book._db_meta.field_metadata["shelf"].python_type is shelf


@pytest.mark.parametrize("annotation", ['"Item"', 'Annotated[legacy.Item, "Item"]'])
def test_sibling_shadowing_uses_type_bindings(monkeypatch, annotation):
    module = ModuleType("aliased_models")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    source = f"""
from types import SimpleNamespace
from typing import Annotated
from sway import Field, Model

class LegacyItem(Model):
    id: int = Field(db_pk=True)

    class Meta:
        is_table = True

Item = LegacyItem
legacy = SimpleNamespace(Item=LegacyItem)

class Shop:
    class Order(Model):
        item: {annotation}

        class Meta:
            is_table = True

    class Item(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True
"""
    if annotation == '"Item"':
        with pytest.raises(
            ValueError, match="Order.item already resolved to .*LegacyItem"
        ):
            exec(source, vars(module))
    else:
        exec(source, vars(module))
        assert (
            module.Shop.Order._db_meta.field_metadata["item"].python_type
            is module.LegacyItem
        )


@pytest.fixture
def pending_order(monkeypatch):
    module = ModuleType("pending_orders")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(
        """
from sway import Field, Model

class Order(Model):
    id: int = Field(db_pk=True)
    widget: "Widget"

    class Meta:
        is_table = True
""",
        vars(module),
    )
    return module.Order


@pytest.mark.asyncio
async def test_unresolved_table_rejected_before_query_or_raw_execution(pending_order):
    from sway import execute_raw

    message = r"pending_orders.Order.*widget.*Widget"
    with pytest.raises(RuntimeError, match=message):
        pending_order.filter(id=1).sql()
    with pytest.raises(RuntimeError, match=message):
        await execute_raw("SELECT 1", model=pending_order)


def test_makemigrations_rejects_unresolved_table(
    pending_order, monkeypatch, tmp_path, capsys
):
    from types import SimpleNamespace

    import typer

    from sway.cli import migrations

    config = SimpleNamespace(
        models=["pending_orders"], dialect="postgres", migrations_dir=tmp_path
    )
    monkeypatch.setattr(migrations, "load_config_or_exit", lambda: config)
    monkeypatch.setattr(migrations, "import_models", lambda models: 1)
    with pytest.raises(typer.Exit) as error:
        migrations.makemigrations("orders", dry_run=False)
    assert error.value.exit_code == 1
    assert (
        "pending_orders.Order has unresolved annotations: widget (Widget)"
        in capsys.readouterr().out
    )
    assert not list(tmp_path.iterdir())


def test_first_query_retries_after_module_binding(pending_order, monkeypatch):
    class Product(Model):
        code: str = Field(db_pk=True)

        class Meta:
            is_table = True

    monkeypatch.setattr(sys.modules["pending_orders"], "Widget", Product, raising=False)
    sql, _ = pending_order.filter(id=1).sql()
    assert '"widget_code"' in sql
    assert_no_pending_models()


def test_unresolved_reference_is_not_finalized_as_a_scalar(monkeypatch):
    from typing import ForwardRef

    import sway.models.base as base

    # Even a hint provider returning a residual ForwardRef must defer the FK.
    original = base._model_type_hints

    def hints(model):
        if model.__name__ == "Order":
            return {"widget": ForwardRef("Widget")}
        return original(model)

    monkeypatch.setattr(base, "_model_type_hints", hints)

    class Order(Model):
        widget: "Widget"

        class Meta:
            is_table = True

    with pytest.raises(RuntimeError, match=r"Order.*widget.*Widget"):
        Order.query()


def test_superseded_pending_order_still_requires_finalization():
    def factory():
        class Order(Model):
            widget: "Widget"

            class Meta:
                is_table = True

        return Order

    first = factory()
    second = factory()
    with pytest.raises(RuntimeError, match=r"Order.*widget.*Widget"):
        first.query()
    assert second in registered_tables().values()


def test_query_only_retries_its_own_table(pending_order):
    from sway.models.registry import _PENDING_MODELS

    module = sys.modules["pending_orders"]
    exec(
        """
class Invoice(Model):
    label: "Label" = Field(db_nulls_distinct=False)

    class Meta:
        is_table = True

Label = Widget = str
""",
        vars(module),
    )
    pending_order.query()
    assert module.Invoice in _PENDING_MODELS
    assert module.Invoice in registered_tables().values()
    with pytest.raises(ValueError, match="db_nulls_distinct"):
        module.Invoice.query()
    assert module.Invoice not in registered_tables().values()


def test_related_queries_reject_pending_replacement(pending_order):
    module = sys.modules["pending_orders"]
    exec(
        """
class Writer(Model):
    id: int = Field(db_pk=True, db_column="author_key")

    class Meta:
        is_table = True

class Post(Model):
    id: int = Field(db_pk=True)
    author: Writer

    class Meta:
        is_table = True

class Writer(Model):
    id: int = Field(db_pk=True)
    missing: "Missing"

    class Meta:
        is_table = True
""",
        vars(module),
    )
    with pytest.raises(RuntimeError, match=r"Writer.*missing.*Missing"):
        module.Post.join("author").sql()
    with pytest.raises(RuntimeError, match=r"Writer.*missing.*Missing"):
        module.Post.filter(author__id=1).sql()


@pytest.mark.asyncio
async def test_instance_and_atomic_operations_reject_pending_table(pending_order):
    order = pending_order.model_construct(id=7)
    for operation in (order.save, order.delete, order.refresh):
        with pytest.raises(RuntimeError, match=r"Order.*widget.*Widget"):
            await operation()
    with pytest.raises(RuntimeError, match=r"Order.*widget.*Widget"):
        await pending_order.get_or_create_atomic(conflict="id", id=7)


@pytest.mark.asyncio
async def test_save_retries_before_choosing_update(pending_order, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    order = pending_order.model_construct(id=7, widget="new")
    monkeypatch.setattr(sys.modules["pending_orders"], "Widget", str, raising=False)
    query = Mock(update=AsyncMock(return_value=[order]))
    filtered = Mock(return_value=query)
    monkeypatch.setattr(pending_order._query_manager, "filter", filtered)
    await order.save()
    filtered.assert_called_once_with(id=7)
    query.update.assert_awaited_once()


@pytest.mark.asyncio
async def test_drop_tables_only_needs_names(pending_order, monkeypatch):
    from unittest.mock import AsyncMock

    from sway.db import schema

    execute = AsyncMock()
    monkeypatch.setattr(schema, "execute_raw", execute)
    database = AsyncMock()
    await schema.drop_tables(database)
    execute.assert_awaited_once_with(
        'DROP TABLE IF EXISTS "order" CASCADE', client=database
    )


def test_pending_fk_reports_unresolved_target_key(pending_order):
    module = sys.modules["pending_orders"]
    exec(
        """
class Parent(Model):
    code: "CodeType" = Field(db_pk=True)

    class Meta:
        is_table = True

class Child(Model):
    parent: Parent

    class Meta:
        is_table = True
""",
        vars(module),
    )
    with pytest.raises(RuntimeError, match=r"parent \(Parent.code: CodeType\)"):
        module.Child.query()


def test_migration_prefers_exact_factory_key():
    from sway.migrations.extract import extract_current_schema
    from sway.models.registry import register_table

    register_table(Item)

    def factory():
        class Item(Model):
            code: str = Field(db_pk=True)

            class Meta:
                is_table = True
                table_name = "factory_items"

        class Order(Model):
            id: int = Field(db_pk=True)
            item: "Item"

            class Meta:
                is_table = True

    factory()
    fk = extract_current_schema()["tables"]["order"]["foreign_keys"][0]
    assert fk["ref_table"] == "factory_items"
    assert fk["ref_columns"] == ["code"]


@pytest.mark.parametrize("via_pending", [False, True])
def test_failed_finalization_retries_all_fields(monkeypatch, via_pending):
    from sway.models.registry import finalize_pending

    class Invoice(Model):
        id: int = Field(db_pk=True)
        label: "Label" = Field(db_nulls_distinct=False)  # noqa: UP037 - test a string forward reference

        class Meta:
            is_table = True

    monkeypatch.setitem(globals(), "Label", str)
    with pytest.raises(ValueError, match="db_nulls_distinct"):
        if via_pending:
            finalize_pending()
        else:
            Invoice.query()
    assert Invoice not in registered_tables().values()
    assert not Invoice.__table_finalized__
    assert not Invoice._db_meta.field_metadata
    with pytest.raises(ValueError, match="db_nulls_distinct"):
        Invoice.query()
    assert not Invoice.__table_finalized__
    assert not Invoice._db_meta.field_metadata


def test_first_use_skips_unresolved_non_table():
    from sway.models.registry import ensure_finalized

    class Dto(Model):
        value: "MissingValue"  # noqa: UP037 - intentionally unresolved string

    ensure_finalized(Dto)


def test_failed_fk_resolution_retries_target_type(monkeypatch):
    class Parent(Model):
        code: "int | CodeType" = Field(db_pk=True)

        class Meta:
            is_table = True

    class Child(Model):
        id: int = Field(db_pk=True)
        parent: Parent

        class Meta:
            is_table = True

    monkeypatch.setitem(globals(), "CodeType", 42)
    for _ in range(2):
        with pytest.raises(TypeError):
            Child.query()
        assert not Child.__table_finalized__
        assert not Child.__fk_fields_resolved__
        assert "parent_code" not in Child.model_fields


def test_failed_fk_rebuild_removes_synthetic_fields(pending_order, monkeypatch):
    from sway.models import base

    monkeypatch.setattr(sys.modules["pending_orders"], "Widget", Author, raising=False)

    def fail_rebuild(model):
        assert "widget_id" in model.model_fields
        raise TypeError("rebuild failed")

    monkeypatch.setattr(base, "_rebuild_with_nested_validators", fail_rebuild)
    with pytest.raises(TypeError, match="rebuild failed"):
        pending_order.query()
    assert not pending_order.__fk_fields_resolved__
    assert "widget_id" not in pending_order.__annotations__
    assert "widget_id" not in pending_order.model_fields


@pytest.mark.parametrize("concurrent_use", ["same", "different", "pending"])
def test_first_use_locks_only_its_model(pending_order, monkeypatch, concurrent_use):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sway.models import registry

    if concurrent_use == "different":
        class Audit(Model):
            id: int = Field(db_pk=True)
            label: "Label"

            class Meta:
                is_table = True

        assert not Audit.__table_finalized__
        monkeypatch.setitem(globals(), "Label", str)

    monkeypatch.setattr(sys.modules["pending_orders"], "Widget", Author, raising=False)
    entered = Event()
    release = Event()
    started = Event()
    calls = []
    finalize = registry._finalize_model

    def slow_finalize(model):
        if model is pending_order:
            calls.append(model)
            assert len(calls) == 1
            entered.set()
            assert release.wait(timeout=10)
        return finalize(model)

    def first_use(model):
        registry.ensure_finalized(model)
        assert model.__table_finalized__
        return set(model._db_meta.field_metadata)

    def concurrent_attempt():
        started.set()
        if concurrent_use == "pending":
            registry.finalize_pending()
            assert pending_order in registry._PENDING_MODELS
            assert not pending_order.__table_finalized__
            return None
        return first_use(Audit if concurrent_use == "different" else pending_order)

    monkeypatch.setattr(registry, "_finalize_model", slow_finalize)
    expected = {"id", "widget", "widget_id"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(first_use, pending_order)
        try:
            assert entered.wait(timeout=5)
            second = pool.submit(concurrent_attempt)
            assert started.wait(timeout=5)
            if concurrent_use == "different":
                assert second.result(timeout=5) == {"id", "label"}
            elif concurrent_use == "pending":
                assert second.result(timeout=5) is None
            else:
                assert not second.done()
        finally:
            release.set()
        assert first.result(timeout=5) == expected
        if concurrent_use == "same":
            assert second.result(timeout=5) == expected
    assert calls == [pending_order]
    assert pending_order.__table_finalized__
    assert set(pending_order._db_meta.field_metadata) == expected
