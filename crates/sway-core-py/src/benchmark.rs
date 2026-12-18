//! Opt-in prototypes for scripts/benchmark_boundary.py. Only the fixed
//! UUID IN fixture is supported. No ORM code calls this entry point.

use crate::execute::prepare_with;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};
use std::collections::HashMap;
use sway_codec::{ColumnTypeSpec, Filter, FilterNode, QueryIR};

fn extract_fixture(data: &Bound<'_, PyAny>) -> PyResult<QueryIR> {
    let filter = data.get_item("filter_tree")?;
    let field: String = filter.get_item("field")?.extract()?;
    let spec = data.get_item("column_types")?.get_item(&field)?;
    if !data.get_item("op")?.eq("select")?
        || !filter.get_item("type")?.eq("condition")?
        || !filter.get_item("operator")?.eq("IN")?
        || !spec.get_item("kind")?.eq("uuid")?
    {
        return Err(PyValueError::new_err("expected a UUID IN fixture"));
    }
    let values: Vec<String> = filter.get_item("value")?.extract()?;
    Ok(QueryIR {
        proto: data.get_item("proto")?.extract()?,
        table: data.get_item("table")?.extract()?,
        cols: Some(data.get_item("cols")?.extract()?),
        column_types: Some(HashMap::from([(field.clone(), ColumnTypeSpec::Uuid)])),
        filter_tree: Some(FilterNode::Condition(Filter {
            field,
            operator: "IN".into(),
            value: rmpv::Value::Array(values.into_iter().map(Into::into).collect()),
            column: None,
            escape: None,
            not_null: false,
        })),
        ..QueryIR::default()
    })
}

/// Compare the two input formats with identical validation and SQL generation.
#[pyfunction(name = "_prepare_fixture")]
pub(crate) fn prepare_fixture<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyTuple>> {
    let validate = |ir: QueryIR| {
        ir.validate()
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(ir)
    };
    if let Ok(bytes) = data.cast::<PyBytes>() {
        let input = bytes.as_bytes();
        prepare_with(py, || {
            let ir =
                serde_json::from_slice(input).map_err(|e| PyValueError::new_err(e.to_string()))?;
            validate(ir)
        })
    } else {
        let ir = extract_fixture(data)?;
        prepare_with(py, || validate(ir))
    }
}
