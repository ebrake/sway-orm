"""Squash migration history into a single initial migration.

Replays all migration files in memory, computes the final schema, and
replaces the whole history with one ``0001_<name>_<suffix>.py`` written in the
current (ColumnTypeSpec) format. This is the conversion path referenced
by the legacy-format warning.

Manual operations (``ctx.execute()`` with raw SQL) are schema-neutral and
are NOT carried over — affected files are reported so the user can move
that logic manually.

Old files are deleted after the new file is generated successfully
(version control is the backup). The new file is rendered into a temporary
directory first, so a generation failure cannot lose existing history.

The generated baseline declares the migrations it replaces so an already
deployed database can adopt it without running its DDL again.
"""

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from sway.core import migration_compute_diff
from sway.migrations.context import MigrationContext
from sway.migrations.generator import generate_migration_file
from sway.migrations.replay import (
    SchemaState,
    _apply_module_ops,
    _topological_sort_migrations,
)
from sway.migrations.tracker import _validated_modules
from sway.migrations.utils import (
    list_migration_files,
    op_uses_legacy_fields,
)


@dataclass
class SquashResult:
    """Outcome of a squash run."""

    new_file: Path | None
    deleted_files: list[str] = field(default_factory=list)
    raw_sql_files: list[str] = field(default_factory=list)
    legacy_files: list[str] = field(default_factory=list)
    table_count: int = 0


def squash_migrations(
    migrations_dir: str | Path,
    name: str = "squashed",
) -> SquashResult:
    """Squash all migrations in ``migrations_dir`` into one initial file.

    Returns a SquashResult; ``new_file is None`` means there was nothing
    to squash (no migration files found).
    """
    migrations_path = Path(migrations_dir)
    files = list_migration_files(migrations_path)
    if not files:
        return SquashResult(new_file=None)

    modules = _validated_modules(_topological_sort_migrations(files))

    # Replay history per file, tracking raw-SQL and legacy-format usage
    state = SchemaState(track_retained_sequences=True)
    raw_sql_files: list[str] = []
    legacy_files: list[str] = []

    replaces = [file.stem for file in files]
    ancestors: dict[str, list[str]] = {}
    for file, module in modules.items():
        if module is None or not hasattr(module, "upgrade"):
            continue
        if previous := getattr(module, "replaces", ()):
            # Oldest first so databases can skip an intermediate squash.
            ancestors.update(getattr(module, "replaced_squashes", {}))
            ancestors[file.stem] = list(previous)
        ctx = MigrationContext(mode="collect")
        module.upgrade(ctx)
        if ctx.has_raw_sql:
            raw_sql_files.append(file.name)
        operations = ctx.get_collected_operations()
        if any(op_uses_legacy_fields(op) for op in operations):
            legacy_files.append(file.name)
        _apply_module_ops(state, file, operations)

    state.require_squashable()

    # Final schema → create ops via the Rust diff (empty → state):
    # CreateTable operations come out topologically sorted by FK deps.
    snapshot = state.to_snapshot()
    empty = {"version": 1, "tables": {}}
    ops_json = migration_compute_diff(json.dumps(empty), json.dumps(snapshot))
    ops = json.loads(ops_json)

    # Render into a temp dir first: numbering restarts at 0001 and a
    # generation failure cannot lose the existing history.
    with tempfile.TemporaryDirectory() as tmp:
        tmp_file = generate_migration_file(ops, migrations_dir=tmp, name=name)
        if (
            tmp_file.stem in replaces
            or tmp_file.stem in ancestors
            or any(tmp_file.stem in earlier for earlier in ancestors.values())
        ):
            raise ValueError(
                f"Squash name collision: {tmp_file.name}. Retry the squash."
            )
        metadata = f"depends_on = None\nreplaces = {replaces!r}"
        if ancestors:
            metadata += f"\nreplaced_squashes = {ancestors!r}"
        content = tmp_file.read_text().replace("depends_on = None", metadata, 1)
        new_name = tmp_file.name

    deleted = [f.name for f in files]
    for f in files:
        f.unlink()

    new_file = migrations_path / new_name
    new_file.write_text(content)

    return SquashResult(
        new_file=new_file,
        deleted_files=deleted,
        raw_sql_files=raw_sql_files,
        legacy_files=legacy_files,
        table_count=len(snapshot["tables"]),
    )


__all__ = ["SquashResult", "squash_migrations"]
