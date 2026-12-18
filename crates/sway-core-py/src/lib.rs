//! PyO3 extension for SQL compilation, parameter serialization, and migrations.
//! Python passes a MessagePack query IR to the compiler and receives SQL,
//! typed parameters, and result metadata for the PostgreSQL execution backend.

// Use mimalloc as global allocator if feature enabled
#[cfg(feature = "mimalloc")]
#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

// Use jemalloc as global allocator if feature enabled
#[cfg(feature = "jemalloc")]
#[global_allocator]
static GLOBAL: tikv_jemallocator::Jemalloc = tikv_jemallocator::Jemalloc;

mod batch;
#[cfg(feature = "bench-boundary")]
mod benchmark;
mod convert;
mod errors;
mod execute;
mod migration;
mod native;
mod prefetch;
mod q;
mod serialize;

use pyo3::prelude::*;

/// ABI version for compatibility checking
const ABI_VERSION: u32 = 10;

/// Python module definition
#[pymodule(name = "_sway_core", gil_used = false)]
fn sway_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__abi_version__", ABI_VERSION)?;
    m.add(
        "_uuid_array_operator",
        sway_sql::filter::expression::UUID_ARRAY_OPERATOR,
    )?;

    m.add_function(wrap_pyfunction!(prefetch::prefetch_attach, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_keys_loaded, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_nested, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_distinct, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_reverse, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch::prefetch_many, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_column_values, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_bulk_insert, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_bulk_update, m)?)?;
    m.add_function(wrap_pyfunction!(serialize::serialize_filter_list, m)?)?;
    m.add_function(wrap_pyfunction!(execute::render_sql_debug, m)?)?;
    m.add_function(wrap_pyfunction!(execute::prepare_postgres, m)?)?;

    batch::register(m)?;
    #[cfg(feature = "bench-boundary")]
    m.add_function(wrap_pyfunction!(benchmark::prepare_fixture, m)?)?;
    m.add_function(wrap_pyfunction!(native::native_rows, m)?)?;

    // Migration functions
    m.add_class::<migration::SchemaReplay>()?;
    m.add_class::<migration::ModelKeys>()?;
    m.add_function(wrap_pyfunction!(migration::migration_compute_diff, m)?)?;
    m.add_function(wrap_pyfunction!(migration::migration_to_sql, m)?)?;
    m.add_function(wrap_pyfunction!(migration::migration_validate_schema, m)?)?;
    m.add_function(wrap_pyfunction!(
        migration::migration_validate_extension_name,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(migration::migration_infer_name, m)?)?;

    // Exception types shared with the Python execution backend
    m.add("DatabaseError", m.py().get_type::<errors::DatabaseError>())?;
    m.add(
        "_ListenerFailed",
        m.py().get_type::<errors::_ListenerFailed>(),
    )?;
    m.add(
        "UnsupportedServerVersionError",
        m.py().get_type::<errors::UnsupportedServerVersionError>(),
    )?;
    m.add(
        "IntegrityError",
        m.py().get_type::<errors::IntegrityError>(),
    )?;
    m.add(
        "UniqueViolationError",
        m.py().get_type::<errors::UniqueViolationError>(),
    )?;
    m.add(
        "ForeignKeyViolationError",
        m.py().get_type::<errors::ForeignKeyViolationError>(),
    )?;
    m.add(
        "NotNullViolationError",
        m.py().get_type::<errors::NotNullViolationError>(),
    )?;
    m.add(
        "CheckViolationError",
        m.py().get_type::<errors::CheckViolationError>(),
    )?;
    m.add(
        "ExclusionViolationError",
        m.py().get_type::<errors::ExclusionViolationError>(),
    )?;

    m.add_function(wrap_pyfunction!(q::resolve_filter, m)?)?;
    m.add_function(wrap_pyfunction!(q::finish_filter, m)?)?;

    Ok(())
}
