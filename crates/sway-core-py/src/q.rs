//! Resolve a Q tree in a single call, keeping Python's lookup and serializer
//! hooks for fields that need them. No Python object outlives the query.

use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use sway_sql::filter::expression::{MAX_FILTER_CONDITIONS, MAX_FILTER_DEPTH};

use crate::serialize::has_builtin_serializer;

fn check_depth(depth: usize) -> PyResult<()> {
    if depth > MAX_FILTER_DEPTH {
        return Err(PyValueError::new_err(format!(
            "Filters allow at most {MAX_FILTER_DEPTH} nested boolean groups"
        )));
    }
    Ok(())
}

fn count_leaf(count: &mut usize) -> PyResult<()> {
    *count += 1;
    if *count > MAX_FILTER_CONDITIONS {
        return Err(PyValueError::new_err(format!(
            "Filters allow at most {MAX_FILTER_CONDITIONS} conditions. Use __in for lists of values."
        )));
    }
    Ok(())
}

/// Bounded by the same depth as the SQL compiler. Count emitted conditions,
/// including lookups such as year that expand into multiple comparisons.
fn check_ir(node: &Bound<'_, PyAny>, depth: usize, count: &mut usize) -> PyResult<()> {
    check_depth(depth)?;
    let py = node.py();
    let op = node.get_item(intern!(py, "type"))?;
    if op.eq(intern!(py, "condition"))? {
        count_leaf(count)?;
    } else if op.eq(intern!(py, "not"))? {
        check_ir(&node.get_item(intern!(py, "condition"))?, depth + 1, count)?;
    } else {
        for child in node.get_item(intern!(py, "conditions"))?.try_iter()? {
            check_ir(&child?, depth + 1, count)?;
        }
    }
    Ok(())
}

/// Construct one group. Empty Q expressions disappear, unary AND/OR groups
/// collapse, and an AND absorbs nested ANDs from multi-field lookups.
fn group<'py>(
    py: Python<'py>,
    op: &str,
    mut nodes: Vec<Bound<'py, PyAny>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if nodes.is_empty() || (op != "not" && nodes.len() == 1) {
        return Ok(nodes.pop());
    }
    let result = PyDict::new(py);
    result.set_item(intern!(py, "type"), op)?;
    if op == "not" {
        result.set_item(intern!(py, "condition"), &nodes[0])?;
    } else {
        let conditions = intern!(py, "conditions");
        let children = PyList::empty(py);
        for node in nodes {
            if op == "and" && node.get_item(intern!(py, "type"))?.eq(intern!(py, "and"))? {
                for child in node.get_item(conditions)?.try_iter()? {
                    children.append(child?)?;
                }
            } else {
                children.append(node)?;
            }
        }
        result.set_item(conditions, children)?;
    }
    Ok(Some(result.into_any()))
}

type Comparison<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>);

struct Resolver<'a, 'py> {
    model: &'a Bound<'py, PyAny>,
    query: &'a Bound<'py, PyAny>,
    q_type: &'a Bound<'py, PyAny>,
    registry: &'a Bound<'py, PyDict>,
    builtins: &'a Bound<'py, PyDict>,
    templates: Bound<'py, PyDict>,
}

impl<'py> Resolver<'_, 'py> {
    fn comparison(&self, expr: &Bound<'py, PyAny>) -> PyResult<Option<Comparison<'py>>> {
        if !expr.get_type().is(self.q_type) {
            return Ok(None);
        }
        let kwargs = expr.getattr(intern!(expr.py(), "_kwargs"))?;
        let kwargs = kwargs.cast::<PyDict>()?;
        if kwargs.len() != 1 {
            return Ok(None);
        }
        let Some((key, value)) = kwargs.iter().next() else {
            return Ok(None);
        };
        if !key.is_exact_instance_of::<PyString>()
            || !(value.is_exact_instance_of::<PyInt>()
                || value.is_exact_instance_of::<PyString>()
                || value.is_exact_instance_of::<PyFloat>()
                || value.is_exact_instance_of::<PyBool>()
                || value.is_exact_instance_of::<PyBytes>())
            || !has_builtin_serializer(&value, self.registry, self.builtins)?
        {
            return Ok(None);
        }
        let name = key.cast::<PyString>()?.to_str()?;
        if matches!(
            name.split_once("__"),
            None | Some((_, "exact" | "gt" | "gte" | "lt" | "lte"))
        ) {
            return Ok(Some((key, value)));
        }
        Ok(None)
    }

    /// A simple, non-null comparison is independent of its value. Resolve
    /// its first occurrence with the normal Python lookup machinery, then
    /// copy the validated template for subsequent built-in scalars. Scope
    /// templates to one traversal and invalidate them across user callbacks.
    fn leaf(&self, expr: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let py = expr.py();
        let resolve = || expr.call_method1(intern!(py, "_ensure_node"), (self.model, self.query));
        let Some((key, value)) = self.comparison(expr)? else {
            self.templates.clear();
            return resolve();
        };
        if let Some(template) = self.templates.get_item(&key)? {
            let node = template.cast::<PyDict>()?.copy()?;
            node.set_item(intern!(py, "value"), value)?;
            return Ok(node.into_any());
        }
        let node = resolve()?;
        self.templates.set_item(key, &node)?;
        Ok(node)
    }
}

enum Step<'py> {
    Visit(Bound<'py, PyAny>),
    End,
}

#[pyfunction(name = "_resolve_filter")]
pub(crate) fn resolve_filter<'py>(
    expr: &Bound<'py, PyAny>,
    q_type: &Bound<'py, PyAny>,
    model: &Bound<'py, PyAny>,
    query: &Bound<'py, PyAny>,
    registry: &Bound<'py, PyDict>,
    builtins: &Bound<'py, PyDict>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = expr.py();
    let resolver = Resolver {
        model,
        query,
        q_type,
        registry,
        builtins,
        templates: PyDict::new(py),
    };
    let mut steps = vec![Step::Visit(expr.clone())];
    let mut groups = Vec::new();
    let mut nodes = Vec::new();
    let mut leaves = 0;
    while let Some(step) = steps.pop() {
        match step {
            Step::Visit(item) => {
                let op = item.getattr(intern!(py, "_op"))?;
                if op.is_none() {
                    let node = resolver.leaf(&item)?;
                    if !node.is_none() {
                        count_leaf(&mut leaves)?;
                        nodes.push(node);
                    }
                    continue;
                }
                let op = op.cast::<PyString>()?.to_str()?;
                let op = match op {
                    "and" => "and",
                    "or" => "or",
                    "not" => "not",
                    _ => return Err(PyValueError::new_err("Unknown Q operator")),
                };
                if op == "not" || groups.last().map(|&(parent, _)| parent) != Some(op) {
                    groups.push((op, nodes.len()));
                    check_depth(groups.len())?;
                    steps.push(Step::End);
                }
                let children = item.getattr(intern!(py, "_children"))?;
                steps.extend(children.cast::<PyList>()?.iter().rev().map(Step::Visit));
            }
            Step::End => {
                let Some((op, start)) = groups.pop() else {
                    return Err(PyValueError::new_err("Unmatched Q group"));
                };
                let children = nodes.split_off(start);
                if let Some(node) = group(py, op, children)? {
                    nodes.push(node);
                }
            }
        }
    }
    let result = nodes.pop();
    if let Some(node) = &result {
        check_ir(node, 0, &mut 0)?;
    }
    Ok(result)
}

/// Each filter() or having() appends a (previous, node) pair. Flatten once
/// at the IR boundary, so branching queries can share immutable prefixes.
#[pyfunction(name = "_finish_filter")]
pub(crate) fn finish_filter<'py>(
    chain: &Bound<'py, PyTuple>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = chain.py();
    let mut nodes = Vec::new();
    let mut link = chain.clone().into_any();
    while !link.is_none() {
        let pair = link.cast::<PyTuple>()?;
        nodes.push(pair.get_item(1)?);
        link = pair.get_item(0)?;
    }
    nodes.reverse();
    let result = group(py, "and", nodes)?;
    if let Some(node) = &result {
        check_ir(node, 0, &mut 0)?;
    }
    Ok(result)
}
