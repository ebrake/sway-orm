//! Exception types shared with the Python execution backend.

use pyo3::exceptions::PyRuntimeError;

pyo3::create_exception!(
    sway._sway_core,
    DatabaseError,
    PyRuntimeError,
    "A database call failed."
);
pyo3::create_exception!(sway._sway_core, _ListenerFailed, PyRuntimeError);
pyo3::create_exception!(
    sway._sway_core,
    UnsupportedServerVersionError,
    DatabaseError,
    "The PostgreSQL server version does not support the requested feature."
);
pyo3::create_exception!(
    sway._sway_core,
    IntegrityError,
    DatabaseError,
    "A database constraint was violated."
);
pyo3::create_exception!(
    sway._sway_core,
    UniqueViolationError,
    IntegrityError,
    "A UNIQUE constraint was violated."
);
pyo3::create_exception!(
    sway._sway_core,
    ForeignKeyViolationError,
    IntegrityError,
    "A FOREIGN KEY constraint was violated."
);
pyo3::create_exception!(
    sway._sway_core,
    NotNullViolationError,
    IntegrityError,
    "A NOT NULL constraint was violated."
);
pyo3::create_exception!(
    sway._sway_core,
    CheckViolationError,
    IntegrityError,
    "A CHECK constraint was violated."
);
pyo3::create_exception!(
    sway._sway_core,
    ExclusionViolationError,
    IntegrityError,
    "An EXCLUDE constraint was violated."
);
