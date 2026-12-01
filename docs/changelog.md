# Changelog

## 1.0.0

The first release of Sway ORM supports PostgreSQL 18+ and Python 3.15+. Install `sway-orm` from PyPI, import `sway` in Python, and run migrations with `sway` on the command line.

- Define typed Pydantic models and build asynchronous queries with joins, prefetch, aggregates, and bulk operations.
- Use PostgreSQL arrays, JSONB, enums, composite primary keys, `NULLS NOT DISTINCT`, and row locks.
- Manage schema changes with transactional migrations, extension installation, advisory locking, and declarative TimescaleDB hypertables.
- Subscribe to PostgreSQL notifications with `db.listen()` and use nested transactions with savepoints.
- Use native Rust wheels for CPython 3.15, including free-threaded builds, on Linux, Apple Silicon macOS, and Windows.

### Moving an existing application

Update application and migration-file imports to `sway`, use `sway` in scripts, and rename the CLI configuration file to `sway_config.py`. Application table names and migration filenames can stay as they are.

Before running migration commands against an existing database, stop any other migration runners and rename its migration history table to `sway_migrations` in the same schema. This preserves the applied migration records. Run `sway showmigrations` to confirm that the history matches the migration files before applying new changes.
