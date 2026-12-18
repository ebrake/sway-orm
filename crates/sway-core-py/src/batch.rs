//! Project Psycopg rows without copying their values across the interpreter boundary.
//! The rows contain Python objects, so these loops stay attached to Python.

use pyo3::exceptions::{PyIndexError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySequence, PyString, PyTuple};

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(split_join_rows, m)?)?;
    m.add_function(wrap_pyfunction!(project_dicts, m)?)?;
    m.add_function(wrap_pyfunction!(project_tuples, m)?)?;
    m.add_function(wrap_pyfunction!(project_column, m)?)?;
    m.add_function(wrap_pyfunction!(join_positions, m)?)?;
    m.add_function(wrap_pyfunction!(compact_refs, m)?)?;
    m.add_function(wrap_pyfunction!(merge_join, m)?)?;
    m.add_function(wrap_pyfunction!(attach_join, m)?)?;
    Ok(())
}

struct Join<'py> {
    start: usize,
    end: usize,
    key: usize,
    data: Bound<'py, PyDict>,
    refs: Bound<'py, PyList>,
}

/// Split all joins in one pass. Keep the first occurrence and the original key
/// for each row, since this envelope is also returned to MessagePack clients.
#[pyfunction(name = "_split_join_rows")]
fn split_join_rows<'py>(
    rows: &Bound<'py, PyList>,
    width: usize,
    relations: &Bound<'py, PyList>,
    kinds: Option<&Bound<'py, PyList>>,
    pack: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyDict>)> {
    let py = rows.py();
    let mut start = width;
    let mut joins = Vec::with_capacity(relations.len());
    let related = PyDict::new(py);
    for relation in relations.iter() {
        let fields = relation.get_item("fields")?;
        let count = fields.len()?;
        let pk = relation.get_item("pk_index")?.extract::<usize>()?;
        if pk >= count {
            return Err(PyIndexError::new_err("missing join key in projection"));
        }
        let end = start
            .checked_add(count)
            .ok_or_else(|| PyValueError::new_err("invalid join width"))?;
        let data = PyDict::new(py);
        let refs = PyList::empty(py);
        let output = PyDict::new(py);
        output.set_item("columns", fields)?;
        output.set_item("data", &data)?;
        output.set_item("refs", &refs)?;
        if let Some(tags) = kinds {
            output.set_item("kinds", tags.get_slice(start, end))?;
        }
        related.set_item(relation.get_item("prefix")?, output)?;
        joins.push(Join {
            start,
            end,
            key: start + pk,
            data,
            refs,
        });
        start = end;
    }

    let roots = PyList::empty(py);
    for row in rows.iter() {
        // Native rows without pending conversions can still be tuples.
        let row = row.cast::<PySequence>()?;
        roots.append(row.get_slice(0, width)?)?;
        for join in &joins {
            let mut key = row.get_item(join.key)?;
            if key.is_instance_of::<PyList>() || key.is_instance_of::<PyDict>() {
                key = pack.call1((key,))?;
            }
            if !key.is_none() && !join.data.contains(&key)? {
                join.data
                    .set_item(&key, row.get_slice(join.start, join.end)?)?;
            }
            join.refs.append(key)?;
        }
    }
    Ok((roots, related))
}

/// A None label omits a physical column. Repeated labels keep their first
/// position and last value, as with Python's dict(zip(keys, row)).
#[pyfunction(name = "_project_dicts")]
fn project_dicts<'py>(
    rows: &Bound<'py, PyList>,
    keys: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let selected: Vec<_> = keys
        .iter()
        .enumerate()
        .filter(|(_, k)| !k.is_none())
        .collect();
    let output = PyList::empty(rows.py());
    for row in rows.iter() {
        let row = row.cast::<PySequence>()?;
        let dict = PyDict::new(rows.py());
        for (index, key) in &selected {
            dict.set_item(key, row.get_item(*index)?)?;
        }
        output.append(dict)?;
    }
    Ok(output)
}

#[pyfunction(name = "_project_tuples")]
fn project_tuples<'py>(
    rows: &Bound<'py, PyList>,
    indices: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let indices: Vec<Option<usize>> = indices.extract()?;
    let py = rows.py();
    let output = PyList::empty(py);
    let mut values = Vec::with_capacity(indices.len());
    for row in rows.iter() {
        let row = row.cast::<PySequence>()?;
        for index in &indices {
            values.push(index.map(|i| row.get_item(i)).transpose()?);
        }
        output.append(PyTuple::new(py, values.drain(..))?)?;
    }
    Ok(output)
}

#[pyfunction(name = "_project_column")]
fn project_column<'py>(rows: &Bound<'py, PyList>, index: usize) -> PyResult<Bound<'py, PyList>> {
    let output = PyList::empty(rows.py());
    for row in rows.iter() {
        output.append(row.cast::<PySequence>()?.get_item(index)?)?;
    }
    Ok(output)
}

/// Translate wire keys to positions in the unique rows, once per relation.
#[pyfunction(name = "_join_positions")]
fn join_positions<'py>(
    data: &Bound<'py, PyDict>,
    refs: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let positions = PyDict::new(data.py());
    for (i, key) in data.keys().iter().enumerate() {
        positions.set_item(key, i)?;
    }
    let output = PyList::empty(data.py());
    for key in refs.iter() {
        output.append(if key.is_none() {
            None
        } else {
            positions.get_item(key)?
        })?;
    }
    Ok(output)
}

/// Compress root-indexed references when each parent has only one child.
/// A conflicting child requires the caller's ordered root-by-root fallback.
#[pyfunction(name = "_compact_refs")]
fn compact_refs(
    parents: &Bound<'_, PyList>,
    children: &Bound<'_, PyList>,
    unique_parents: &Bound<'_, PyList>,
) -> PyResult<Option<Vec<Option<usize>>>> {
    if parents.len() != children.len() {
        return Err(PyValueError::new_err("join reference lengths differ"));
    }
    let mut refs = vec![None; unique_parents.len()];
    for (parent, child) in parents.iter().zip(children.iter()) {
        if !parent.is_none() {
            let slot = refs
                .get_mut(parent.extract::<usize>()?)
                .ok_or_else(|| PyIndexError::new_err("invalid parent position"))?;
            let child = child.extract::<Option<usize>>()?;
            if *slot.get_or_insert(child) != child {
                return Ok(None);
            }
        }
    }
    Ok(Some(refs.into_iter().map(Option::flatten).collect()))
}

/// Build prefixed fields only once for each distinct related row.
#[pyfunction(name = "_merge_join")]
fn merge_join(
    roots: &Bound<'_, PyList>,
    keys: &Bound<'_, PyList>,
    columns: &Bound<'_, PyList>,
    rows: &Bound<'_, PyList>,
    refs: &Bound<'_, PyList>,
) -> PyResult<()> {
    let py = roots.py();
    let labels: Vec<_> = keys.iter().zip(columns.iter()).collect();
    let missing = PyDict::new(py);
    for (key, _) in &labels {
        missing.set_item(key, py.None())?;
    }
    let projected = PyList::empty(py);
    for row in rows.iter() {
        let row = row.cast::<PyDict>()?;
        let fields = PyDict::new(py);
        for (key, column) in &labels {
            fields.set_item(key, row.get_item(column)?)?;
        }
        projected.append(fields)?;
    }
    for (root, index) in roots.iter().zip(refs.iter()) {
        let fields = if index.is_none() {
            missing.clone()
        } else {
            projected
                .get_item(index.extract()?)?
                .cast_into::<PyDict>()?
        };
        root.cast::<PyDict>()?.update(fields.as_mapping())?;
    }
    Ok(())
}

/// Only for ordinary models with stable parent identities. As in the Python
/// fallback, populating a relation never assigns its foreign key column.
#[pyfunction(name = "_attach_join")]
fn attach_join(
    parents: &Bound<'_, PyList>,
    name: &Bound<'_, PyString>,
    instances: &Bound<'_, PyList>,
    refs: &Bound<'_, PyList>,
) -> PyResult<()> {
    let py = parents.py();
    if parents.len() != refs.len() {
        return Err(PyValueError::new_err("join reference lengths differ"));
    }
    for (parent, index) in parents.iter().zip(refs.iter()) {
        let target = if index.is_none() {
            None
        } else {
            Some(instances.get_item(index.extract()?)?)
        };
        parent
            .getattr(pyo3::intern!(py, "__dict__"))?
            .set_item(name, target)?;
        parent
            .getattr(pyo3::intern!(py, "__pydantic_fields_set__"))?
            .call_method1(pyo3::intern!(py, "add"), (name,))?;
    }
    Ok(())
}
