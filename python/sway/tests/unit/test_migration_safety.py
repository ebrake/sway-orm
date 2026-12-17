"""Behavior at the migration generation and execution boundaries."""

import re
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from sway.cli import migrations as cli
from sway.migrations import (
    MigrationContext,
    generate_migration_file,
    get_pending_migrations,
    rollback_migrations,
    squash_migrations,
)
from sway.migrations.executor import _target_index
from sway.migrations.replay import SchemaState
from sway.migrations.utils import load_migration_module


def _field(name):
    return {
        "name": name,
        "column_type": {"kind": "big_integer"},
        "nullable": False,
        "primary_key": False,
        "unique": False,
    }


def test_confirmed_renames_mutate_replay_before_diff(monkeypatch):
    state = SchemaState()
    state.apply_operation(
        {
            "type": "create_table",
            "table": {"name": "old", "fields": [_field("val")], "indexes": []},
        }
    )
    desired = {"tables": {"new": {"name": "new", "fields": [_field("value")]}}}
    prompts = []

    def confirm(prompt, default):
        assert not default
        prompts.append(prompt)
        return True

    monkeypatch.setattr(
        cli, "sys", SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True))
    )
    monkeypatch.setattr(cli.typer, "confirm", confirm)
    ops = cli._confirm_renames(state, desired)
    assert [op["type"] for op in ops] == ["rename_table", "rename_column"]
    assert state.get_field("new", "value") is not None
    assert prompts == [
        "Did you rename table old to new?",
        "Did you rename new.val to new.value?",
    ]


def test_noninteractive_generation_warns_before_destructive_writes(
    tmp_path, monkeypatch
):
    import sway.migrations as migrations

    (tmp_path / "0001_initial.py").write_text(
        f'def upgrade(ctx):\n    ctx.create_table("items", [{_field("old")!r}])\n'
    )
    config = SimpleNamespace(
        migrations_dir=str(tmp_path), dialect="postgres", models=["demo"]
    )
    monkeypatch.setattr(cli, "load_config_or_exit", lambda: config)
    monkeypatch.setattr(cli, "import_models", lambda modules: 1)
    monkeypatch.setattr(
        cli.typer, "confirm", lambda *a, **kw: pytest.fail("unexpected prompt")
    )
    monkeypatch.setattr(
        migrations,
        "extract_current_schema",
        lambda **kw: {
            "version": 1,
            "tables": {
                "items": {"name": "items", "fields": [_field("new")], "indexes": []}
            },
        },
    )
    result = CliRunner().invoke(cli.app, ["makemigrations", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "WARNING: dropping items.old" in result.output
    assert "items.new is NOT NULL" in result.output
    assert "backfill" in result.output
    assert len(list(tmp_path.glob("*.py"))) == 1


def test_generated_check_round_trips_in_both_directions(tmp_path):
    expression = """"code" !~ '\\d+"abc"'
AND "code" <> '\\n' """.strip()
    check = {"name": "check_code", "expression": expression}
    path = generate_migration_file(
        [
            {
                "type": "drop_check",
                "table": "items",
                "name": check["name"],
                "check_def": check,
            },
            {"type": "add_check", "table": "items", "check": check},
        ],
        migrations_dir=tmp_path,
    )
    module = load_migration_module(path)
    assert module is not None
    for operation in (module.upgrade, module.downgrade):
        ctx = MigrationContext(mode="collect")
        operation(ctx)
        assert ctx.get_collected_operations()[-1]["check"] == check


def test_sqlmigrate_raw_sql_in_authored_order(tmp_path, monkeypatch):
    config = SimpleNamespace(
        migrations_dir=str(tmp_path), dialect="postgres", extension_schema=None
    )
    monkeypatch.setattr(cli, "load_config_or_exit", lambda: config)
    (tmp_path / "0001_demo.py").write_text(
        'def upgrade(ctx):\n    ctx.execute("SELECT 1")\n'
        '    ctx.drop_table("items")\n    ctx.execute("SELECT 2")\n'
    )
    result = CliRunner().invoke(cli.app, ["sqlmigrate", "0001_demo"])
    assert result.exit_code == 0, result.output
    assert (
        result.output.index("SELECT 1")
        < result.output.index("DROP TABLE")
        < result.output.index("SELECT 2")
    )


def test_sqlmigrate_hashed_name(tmp_path, monkeypatch):
    config = SimpleNamespace(migrations_dir=str(tmp_path), dialect="postgres")
    monkeypatch.setattr(cli, "load_config_or_exit", lambda: config)
    (tmp_path / "0001_initial_a4c912.py").write_text("def upgrade(ctx): pass\n")
    runner = CliRunner()
    command = ["sqlmigrate", "0001_initial"]
    result = runner.invoke(cli.app, command)
    assert result.exit_code == 0, result.output
    (tmp_path / "0001_initial_f01234.py").touch()
    result = runner.invoke(cli.app, command)
    assert result.exit_code == 1
    assert "ambiguous" in result.output


def test_target_resolution_requires_unique_migration_number(tmp_path):
    files = [tmp_path / name for name in ("0001_a.py", "0001_b.py", "0002_c.py")]
    assert _target_index(files, "0001_b") == 2
    assert _target_index(files, "0002") == 3
    with pytest.raises(ValueError, match="ambiguous"):
        _target_index(files, "0001")
    with pytest.raises(ValueError, match="not found"):
        _target_index(files, "000")


@pytest.mark.asyncio
async def test_no_rollback_without_positive_steps():
    assert await rollback_migrations(steps=0) == []
    with pytest.raises(ValueError, match="non-negative"):
        await rollback_migrations(steps=-1)


def test_squash_recognizes_full_history_and_rejects_partial_history(tmp_path):
    names = ["0001_first", "0002_second"]
    for name in names:
        (tmp_path / f"{name}.py").write_text("def upgrade(ctx): pass\n")
    new = squash_migrations(tmp_path).new_file
    assert new is not None
    module = load_migration_module(new)
    assert module is not None and module.replaces == names
    assert get_pending_migrations(str(tmp_path), names) == []
    assert get_pending_migrations(str(tmp_path), []) == [new]
    with pytest.raises(ValueError, match="Only part"):
        get_pending_migrations(str(tmp_path), names[:1])

    (tmp_path / "0002_after.py").write_text("def upgrade(ctx): pass\n")
    next_baseline = squash_migrations(tmp_path).new_file
    assert next_baseline is not None
    for history in (names, [new.stem]):
        assert get_pending_migrations(str(tmp_path), [*history, "0002_after"]) == []
        with pytest.raises(ValueError, match="Only part"):
            get_pending_migrations(str(tmp_path), history)


def test_squash_refuses_an_existing_name_before_deleting_files(tmp_path, monkeypatch):
    monkeypatch.setattr("sway.migrations.generator._migration_suffix", lambda: "123abc")
    for name in ("0001_initial_123abc", "0002_second"):
        (tmp_path / f"{name}.py").write_text("def upgrade(ctx): pass\n")
    with pytest.raises(ValueError, match="Squash name collision"):
        squash_migrations(tmp_path, name="initial")
    assert sorted(f.stem for f in tmp_path.glob("*.py")) == [
        "0001_initial_123abc",
        "0002_second",
    ]


@pytest.mark.parametrize("name", [None, "custom"])
def test_generated_names_after_squash(tmp_path, monkeypatch, name):
    names = ["0001_initial", "0002_add_email_to_users", "0003_drop_email"]
    for stem in names:
        (tmp_path / f"{stem}.py").write_text("def upgrade(ctx): pass\n")
    baseline = squash_migrations(tmp_path).new_file
    assert baseline is not None
    ops = [{"type": "add_column", "table": "users", "field": _field("email")}]
    suffixes = iter(["123456", "abcdef"])
    monkeypatch.setattr("sway.migrations.generator._migration_suffix", lambda: next(suffixes))
    prefix = f"0002_{name or 'add_email_to_users'}"
    first = generate_migration_file(ops, tmp_path, name)
    first.unlink()
    second = generate_migration_file(ops, tmp_path, name)
    assert first.stem != second.stem
    for path in (first, second):
        assert re.fullmatch(rf"{prefix}_[0-9a-f]{{6}}", path.stem)
        assert path.stem not in names
    assert _target_index([baseline, second], prefix) == 2


@pytest.mark.parametrize("applied", [[], ["0001_baseline"]])
@pytest.mark.parametrize("reused", ["0002_direct", "0002_prior", "0002_ancestor"])
def test_reused_names_rejected_before_apply(tmp_path, applied, reused):
    (tmp_path / "0001_baseline.py").write_text(
        "replaces = ['0002_direct']\n"
        "replaced_squashes = {'0002_prior': ['0002_ancestor']}\n"
        "def upgrade(ctx): pass\n"
    )
    (tmp_path / f"{reused}.py").write_text("def upgrade(ctx): pass\n")
    with pytest.raises(ValueError, match=rf"0001_baseline.*Rename.*{reused}\.py"):
        get_pending_migrations(str(tmp_path), applied)
