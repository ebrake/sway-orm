//! Convert compiler values and result metadata to Python objects.

use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyBytes, PyDict, PyList, PyString, PyTuple, PyType};
use sea_query::Value as QueryValue;
use serde_json::Value as JsonValue;

/// Convert sea_query `Value` slice to a Python list.
pub(crate) fn values_to_py<'py>(
    py: Python<'py>,
    values: &[QueryValue],
) -> PyResult<Bound<'py, PyAny>> {
    let list = PyList::empty(py);
    for value in values {
        list.append(value_to_py(py, value))?;
    }
    Ok(list.into_any())
}

/// Convert a single sea_query `Value` to a Python object.
#[allow(unreachable_patterns)]
pub(crate) fn value_to_py(py: Python<'_>, value: &QueryValue) -> Py<PyAny> {
    match value {
        QueryValue::Bool(Some(v)) => PyBool::new(py, *v).to_owned().unbind().into_any(),
        QueryValue::Bool(None) => py.None(),
        QueryValue::TinyInt(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::TinyInt(None) => py.None(),
        QueryValue::SmallInt(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::SmallInt(None) => py.None(),
        QueryValue::Int(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::Int(None) => py.None(),
        QueryValue::BigInt(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::BigInt(None) => py.None(),
        QueryValue::TinyUnsigned(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::TinyUnsigned(None) => py.None(),
        QueryValue::SmallUnsigned(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::SmallUnsigned(None) => py.None(),
        QueryValue::Unsigned(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::Unsigned(None) => py.None(),
        QueryValue::BigUnsigned(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::BigUnsigned(None) => py.None(),
        QueryValue::Float(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::Float(None) => py.None(),
        QueryValue::Double(Some(v)) => (*v).into_pyobject(py).unwrap().unbind().into_any(),
        QueryValue::Double(None) => py.None(),
        QueryValue::String(Some(s)) => PyString::new(py, s.as_str()).unbind().into_any(),
        QueryValue::String(None) => py.None(),
        QueryValue::Char(Some(c)) => {
            let text = c.to_string();
            PyString::new(py, &text).unbind().into_any()
        }
        QueryValue::Char(None) => py.None(),
        QueryValue::Bytes(Some(bytes)) => PyBytes::new(py, bytes.as_slice()).unbind().into_any(),
        QueryValue::Bytes(None) => py.None(),
        _ => PyString::new(py, &format!("{value:?}")).unbind().into_any(),
    }
}

/// Convert sea_query values to Python list of (type_tag, value) tuples.
pub(crate) fn values_to_py_tagged<'py>(
    py: Python<'py>,
    values: &[QueryValue],
) -> PyResult<Bound<'py, PyAny>> {
    let list = PyList::empty(py);
    for value in values {
        list.append(value_to_py_tagged(py, value)?)?;
    }
    Ok(list.into_any())
}

/// Convert a single sea_query `Value` to a Python (type_tag, value) tuple.
#[allow(unreachable_patterns)]
fn value_to_py_tagged<'py>(py: Python<'py>, value: &QueryValue) -> PyResult<Bound<'py, PyTuple>> {
    let (tag, val): (&str, Py<PyAny>) = match value {
        QueryValue::Bool(Some(v)) => ("Bool", PyBool::new(py, *v).to_owned().unbind().into_any()),
        QueryValue::Bool(None) => ("Bool", py.None()),
        QueryValue::TinyInt(Some(v)) => (
            "TinyInt",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::TinyInt(None) => ("TinyInt", py.None()),
        QueryValue::SmallInt(Some(v)) => (
            "SmallInt",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::SmallInt(None) => ("SmallInt", py.None()),
        QueryValue::Int(Some(v)) => ("Int", (*v).into_pyobject(py).unwrap().unbind().into_any()),
        QueryValue::Int(None) => ("Int", py.None()),
        QueryValue::BigInt(Some(v)) => (
            "BigInt",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::BigInt(None) => ("BigInt", py.None()),
        QueryValue::TinyUnsigned(Some(v)) => (
            "TinyUnsigned",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::TinyUnsigned(None) => ("TinyUnsigned", py.None()),
        QueryValue::SmallUnsigned(Some(v)) => (
            "SmallUnsigned",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::SmallUnsigned(None) => ("SmallUnsigned", py.None()),
        QueryValue::Unsigned(Some(v)) => (
            "Unsigned",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::Unsigned(None) => ("Unsigned", py.None()),
        QueryValue::BigUnsigned(Some(v)) => (
            "BigUnsigned",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::BigUnsigned(None) => ("BigUnsigned", py.None()),
        QueryValue::Float(Some(v)) => {
            ("Float", (*v).into_pyobject(py).unwrap().unbind().into_any())
        }
        QueryValue::Float(None) => ("Float", py.None()),
        QueryValue::Double(Some(v)) => (
            "Double",
            (*v).into_pyobject(py).unwrap().unbind().into_any(),
        ),
        QueryValue::Double(None) => ("Double", py.None()),
        QueryValue::String(Some(s)) => {
            ("String", PyString::new(py, s.as_str()).unbind().into_any())
        }
        QueryValue::String(None) => ("String", py.None()),
        QueryValue::Char(Some(c)) => (
            "Char",
            PyString::new(py, &c.to_string()).unbind().into_any(),
        ),
        QueryValue::Char(None) => ("Char", py.None()),
        QueryValue::Bytes(Some(bytes)) => (
            "Bytes",
            PyBytes::new(py, bytes.as_slice()).unbind().into_any(),
        ),
        QueryValue::Bytes(None) => ("Bytes", py.None()),
        QueryValue::Json(Some(j)) => (
            "Json",
            PyString::new(py, &j.to_string()).unbind().into_any(),
        ),
        QueryValue::Json(None) => ("Json", py.None()),
        QueryValue::Uuid(Some(u)) => (
            "Uuid",
            PyString::new(py, &u.to_string()).unbind().into_any(),
        ),
        QueryValue::Uuid(None) => ("Uuid", py.None()),
        QueryValue::Decimal(Some(d)) => (
            "Decimal",
            PyString::new(py, &d.to_string()).unbind().into_any(),
        ),
        QueryValue::Decimal(None) => ("Decimal", py.None()),
        QueryValue::ChronoDateTime(Some(dt)) => (
            "ChronoDateTime",
            PyString::new(py, &dt.to_string()).unbind().into_any(),
        ),
        QueryValue::ChronoDateTime(None) => ("ChronoDateTime", py.None()),
        QueryValue::ChronoDateTimeUtc(Some(dt)) => (
            "ChronoDateTimeUtc",
            PyString::new(py, &dt.to_rfc3339()).unbind().into_any(),
        ),
        QueryValue::ChronoDateTimeUtc(None) => ("ChronoDateTimeUtc", py.None()),
        QueryValue::ChronoDate(Some(d)) => (
            "ChronoDate",
            PyString::new(py, &d.to_string()).unbind().into_any(),
        ),
        QueryValue::ChronoDate(None) => ("ChronoDate", py.None()),
        QueryValue::ChronoTime(Some(t)) => (
            "ChronoTime",
            PyString::new(py, &t.to_string()).unbind().into_any(),
        ),
        QueryValue::ChronoTime(None) => ("ChronoTime", py.None()),
        QueryValue::Array(arr_type, Some(vals)) => {
            let inner = PyList::empty(py);
            for v in vals.iter() {
                let (_, py_val) = value_to_py_tagged(py, v).map_or_else(
                    |_| ("Unknown".to_string(), py.None()),
                    |t| {
                        let tag: String = t.get_item(0).unwrap().extract().unwrap();
                        let val: Py<PyAny> = t.get_item(1).unwrap().unbind();
                        (tag, val)
                    },
                );
                inner.append(py_val).ok();
            }
            (
                "Array",
                PyTuple::new(
                    py,
                    &[
                        PyString::new(py, &format!("{arr_type:?}")).into_any(),
                        inner.into_any(),
                    ],
                )
                .unwrap()
                .unbind()
                .into_any(),
            )
        }
        QueryValue::Array(arr_type, None) => (
            "Array",
            PyTuple::new(
                py,
                &[
                    PyString::new(py, &format!("{arr_type:?}")).into_any(),
                    py.None().into_bound(py).into_any(),
                ],
            )
            .unwrap()
            .unbind()
            .into_any(),
        ),
        other => {
            let repr = format!("{other:?}");
            let tag = repr.split('(').next().unwrap_or("Unknown");
            (
                "Unknown",
                PyString::new(py, &format!("{tag}:{repr}"))
                    .unbind()
                    .into_any(),
            )
        }
    };
    PyTuple::new(
        py,
        &[
            PyString::new(py, tag).into_any(),
            val.into_bound(py).into_any(),
        ],
    )
}

pub(crate) static UUID_TYPE: PyOnceLock<Py<PyType>> = PyOnceLock::new();
pub(crate) static DECIMAL_TYPE: PyOnceLock<Py<PyType>> = PyOnceLock::new();

/// Recursively convert `serde_json::Value` to a Python object.
pub(crate) fn json_to_py(py: Python<'_>, value: &JsonValue) -> PyResult<Py<PyAny>> {
    Ok(match value {
        JsonValue::Null => py.None(),
        JsonValue::Bool(v) => PyBool::new(py, *v).to_owned().unbind().into_any(),
        JsonValue::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.into_pyobject(py).unwrap().unbind().into_any()
            } else if let Some(u) = n.as_u64() {
                u.into_pyobject(py).unwrap().unbind().into_any()
            } else if let Some(f) = n.as_f64() {
                f.into_pyobject(py).unwrap().unbind().into_any()
            } else {
                py.None()
            }
        }
        JsonValue::String(s) => PyString::new(py, s).unbind().into_any(),
        JsonValue::Array(items) => {
            let list = PyList::empty(py);
            for item in items {
                list.append(json_to_py(py, item)?)?;
            }
            list.unbind().into_any()
        }
        JsonValue::Object(map) => {
            let dict = PyDict::new(py);
            for (key, val) in map {
                dict.set_item(key, json_to_py(py, val)?)?;
            }
            dict.unbind().into_any()
        }
    })
}
