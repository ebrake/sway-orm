//! Apply a projection's conversion plan to Psycopg tuples in a single pass.

use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

// Column position, type spec, result encoding, OID, and whether lists are JSON.
type WireColumn<'py> = (usize, Bound<'py, PyAny>, Bound<'py, PyAny>, u32, bool);

struct Timestamp<'py> {
    datetime: Bound<'py, PyAny>,
    utc: Bound<'py, PyAny>,
}

impl<'py> Timestamp<'py> {
    fn normalize(&self, value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = value.py();
        if !value.is_instance(&self.datetime)?
            || value.getattr(pyo3::intern!(py, "tzinfo"))?.is(&self.utc)
        {
            return Ok(None);
        }
        value
            .call_method1(pyo3::intern!(py, "astimezone"), (&self.utc,))
            .map(Some)
    }
}

/// SQL arrays only support one dimension here. Preserve nulls and values
/// outside Python's date range. Never edit the driver's array in place.
fn array_value<'py>(
    value: &Bound<'py, PyAny>,
    timestamp: Option<&Timestamp<'py>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let Ok(items) = value.cast::<PyList>() else {
        return Ok(None);
    };
    if items.iter().any(|item| item.is_instance_of::<PyList>()) {
        return Ok(Some(value.py().None().into_bound(value.py())));
    }
    let mut changed = None;
    if let Some(timestamp) = timestamp {
        for (i, item) in items.iter().enumerate() {
            if let Some(normalized) = timestamp.normalize(&item)? {
                changed
                    .get_or_insert_with(|| items.get_slice(0, items.len()))
                    .set_item(i, normalized)?;
            }
        }
    }
    Ok(changed.map(Bound::into_any))
}

#[pyfunction(name = "_native_rows")]
pub(crate) fn native_rows<'py>(
    rows: &Bound<'py, PyList>,
    converted: &Bound<'py, PyList>,
    arrays: &Bound<'py, PyList>,
    utc: &Bound<'py, PyList>,
    mutable: bool,
    wire_cell: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    if converted.is_empty() && arrays.is_empty() && utc.is_empty() && !mutable {
        return Ok(rows.clone());
    }
    let converted: Vec<WireColumn<'py>> = converted.extract()?;
    let arrays: Vec<(usize, bool)> = arrays.extract()?;
    let utc: Vec<usize> = utc.extract()?;
    let datetime = rows.py().import("datetime")?;
    let timestamp = Timestamp {
        datetime: datetime.getattr("datetime")?,
        utc: datetime.getattr("UTC")?,
    };
    let mut output = None;
    for (position, row) in rows.iter().enumerate() {
        let row = row.cast::<PyTuple>()?;
        let mut changed = mutable.then(|| row.to_list());
        for (i, spec, encoding, oid, json) in &converted {
            let value = row.get_item(*i)?;
            if value.is_none() || (*json && value.is_instance_of::<PyList>()) {
                continue;
            }
            // Share uncommon conversions (text arrays, aggregates and wire
            // keys) with MessagePack execution, including its error behavior.
            let encoded = wire_cell.call1((&value, spec, encoding, oid))?;
            if !encoded.is(&value) {
                changed
                    .get_or_insert_with(|| row.to_list())
                    .set_item(*i, encoded)?;
            }
        }
        for &(i, normalize) in &arrays {
            if let Some(value) = array_value(&row.get_item(i)?, normalize.then_some(&timestamp))? {
                changed
                    .get_or_insert_with(|| row.to_list())
                    .set_item(i, value)?;
            }
        }
        for &i in &utc {
            if let Some(value) = timestamp.normalize(&row.get_item(i)?)? {
                changed
                    .get_or_insert_with(|| row.to_list())
                    .set_item(i, value)?;
            }
        }
        if let Some(changed) = changed {
            output
                .get_or_insert_with(|| rows.get_slice(0, rows.len()))
                .set_item(position, changed)?;
        }
    }
    Ok(output.unwrap_or_else(|| rows.clone()))
}
