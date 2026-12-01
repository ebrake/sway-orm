//! Schema diff computation and in-memory migration replay.
//!
//! Contract types (`Snapshot`, `TableDef`, `MigrationOp`, ...) live in
//! `sway-codec`. This crate compares snapshots and applies operations to
//! schema state. SQL rendering lives in `sway-sql`; replay has no SQL or
//! database dependencies.

mod diff;
mod naming;
pub mod replay;

pub use diff::compute_diff;
pub use naming::infer_migration_name;
pub use replay::{apply_operation, resolve_operation, RetainedSequences};

// Contract types re-exported for convenience (canonical home: sway-codec).
pub use sway_codec::{
    CheckDef, EnumFieldRef, ExtensionName, FieldDef, ForeignKeyDef, HypertableDef, IndexDef,
    IndexKey, MigrateError, MigrationOp, Snapshot, TableDef,
};

pub type Result<T> = std::result::Result<T, MigrateError>;
