"""Sway migrations system.

This module provides database migration functionality:
- Schema extraction from models
- Migration replay in memory
- MigrationContext for upgrade/downgrade operations
- Migration file generation
- Migration tracking and execution
"""

from __future__ import annotations

lazy from sway.migrations.context import MigrationContext
lazy from sway.migrations.executor import (
    apply_migrations,
    rollback_migration,
    rollback_migrations,
)
lazy from sway.migrations.extract import extract_current_schema
lazy from sway.migrations.generator import generate_migration_file
lazy from sway.migrations.replay import SchemaState, replay_migrations
lazy from sway.migrations.squash import SquashResult, squash_migrations
lazy from sway.migrations.tracker import (
    ensure_migrations_table,
    get_applied_migrations,
    get_migration_files,
    get_pending_migrations,
    record_migration,
    remove_migration,
)

__all__ = [
    "SquashResult",
    "squash_migrations",
    "extract_current_schema",
    "SchemaState",
    "replay_migrations",
    "MigrationContext",
    "generate_migration_file",
    "apply_migrations",
    "rollback_migration",
    "rollback_migrations",
    "ensure_migrations_table",
    "get_applied_migrations",
    "get_migration_files",
    "get_pending_migrations",
    "record_migration",
    "remove_migration",
]
