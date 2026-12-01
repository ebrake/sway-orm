# Sway ORM — Rust core

This crate builds `sway._sway_core`, the native extension bundled in [sway-orm](https://github.com/ebrake/sway-orm). It requires PostgreSQL 18+ and Python 3.15+.

It provides PostgreSQL SQL generation, typed parameter binding, row decoding, connection pools, transactions, and migration support.

The core includes the vendored SQLx PostgreSQL driver with cache-disabled unnamed statements and deferred custom-type metadata resolution. See the [first-release notes](https://github.com/ebrake/sway-orm/blob/main/docs/changelog.md) and [connection guide](https://github.com/ebrake/sway-orm/blob/main/docs/guide/connections.md).

The core uses the MIT license. The bundled SQLx driver carries its MIT and Apache-2.0 licenses.
