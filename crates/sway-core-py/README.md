# Sway ORM Rust core

This crate builds `sway._sway_core`, the native extension bundled in [sway-orm](https://github.com/ebrake/sway-orm). Sway requires PostgreSQL 18+ and Python 3.15+.

The extension validates query IR, compiles PostgreSQL SQL, and provides typed parameters and result metadata. It also handles schema replay and migration planning. Psycopg manages connections and executes statements. See the [internals guide](https://github.com/ebrake/sway-orm/blob/main/docs/advanced/internals.md).

The core uses the MIT license. [License](https://github.com/ebrake/sway-orm/blob/main/LICENSE.md)
