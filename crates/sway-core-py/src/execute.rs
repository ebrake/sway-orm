//! Compile query IR to PostgreSQL SQL, bind values, and result metadata.

use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
};

use crate::convert::{json_to_py, values_to_py, values_to_py_tagged};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString, PyTuple};
use sway_codec::{AggregateOp, ColumnTypeSpec, DestinationKind, Operation, QueryIR};
use sway_sql::utils::identifier::{grouped_projection, output_label, resolve_column};
use sway_sql::utils::{
    value::{scalar_preserves_text, scalar_result_spec},
    ExprTypes,
};
use sway_sql::{build_sql, required_server_version, Dialect};

/// Decode and validate a msgpack IR for SQL generation and execution.
fn decode_ir(bytes: &[u8]) -> PyResult<QueryIR> {
    let ir =
        QueryIR::from_msgpack(bytes).map_err(|e| PyErr::new::<PyValueError, _>(e.to_string()))?;
    ir.validate()
        .map_err(|e| PyErr::new::<PyValueError, _>(e.to_string()))?;
    Ok(ir)
}

/// Result-only overrides for projections whose SQL type alone is insufficient.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ResultEncoding {
    Wire,
    Runtime,
    DurationMicros,
    IntegerSum,
    Float,
    Decimal,
}

/// Metadata for related columns appended to the base projection.
struct RelationInfo {
    prefix: String,
    pk_index: usize,
    field_names: Vec<String>,
    column_types: Vec<Option<ColumnTypeSpec>>,
    text_columns: HashSet<usize>,
}

fn relations_for(ir: &QueryIR) -> Option<Vec<RelationInfo>> {
    if !ir.projects_join_columns() {
        return None;
    }

    // Joined columns are typed by their `alias.column` reference, not by
    // their result label, which a base column of the same name may share.
    // UNION arms project the same target model's relation columns.
    let column_types = ir.column_types.as_ref();
    let text_columns = ir
        .text_columns
        .as_ref()
        .filter(|_| ir.result_kinds == Some(true));
    ir.joins.as_ref().map(|joins| {
        joins
            .iter()
            .map(|join| {
                let pk_column = join.pk_column_name();
                // The encoder reports an out-of-range index if the pk is missing.
                let pk_index = join
                    .columns
                    .iter()
                    .position(|c| c.column == pk_column)
                    .unwrap_or(join.columns.len());
                RelationInfo {
                    prefix: join.result_prefix.clone(),
                    pk_index,
                    field_names: join.columns.iter().map(|c| c.field.clone()).collect(),
                    column_types: join
                        .columns
                        .iter()
                        .map(|c| {
                            column_types
                                .and_then(|types| {
                                    types.get(&format!("{}.{}", join.alias, c.column))
                                })
                                .cloned()
                        })
                        .collect(),
                    text_columns: join
                        .columns
                        .iter()
                        .enumerate()
                        .filter_map(|(index, c)| {
                            let keeps_text = text_columns.is_some_and(|text| {
                                text.contains(&format!("{}.{}", join.alias, c.column))
                            });
                            keeps_text.then_some(index)
                        })
                        .collect(),
                }
            })
            .collect()
    })
}

/// Column types for decoding a result, keyed by the result's column labels.
///
/// `ir.column_types` is keyed by column reference and stays as it is for SQL
/// generation, including HAVING. Result labels can differ from it:
///
/// - A grouped query's keys come back under their output labels, typed by the
///   column each one names.
/// - Scalar annotations take their types from the expression. Grouped
///   annotations can reuse physical column names, so use the runtime type
///   when the expression's type is unknown.
/// - An aggregate alias can reuse a column name while producing another type.
///   MIN and MAX return their input's type, so they take the input column's
///   hint. COUNT, SUM and AVG have a different SQL result type from their
///   input. Their result-only encodings are resolved separately.
fn decode_column_types(ir: &QueryIR) -> Option<Cow<'_, HashMap<String, ColumnTypeSpec>>> {
    if ir.count.unwrap_or(false) || ir.exists.unwrap_or(false) {
        return None;
    }
    let column_types = ir.column_types.as_ref()?;
    let joins = ir.joins.as_deref().unwrap_or_default();
    let column_type = |field| {
        let resolved = resolve_column(Some(&ir.table), joins, field, false);
        resolved.lookup(Some(column_types))
    };
    let mut types = Cow::Borrowed(column_types);
    for field in grouped_projection(ir) {
        let label = output_label(ir, field);
        match column_type(field) {
            Some(spec) if types.get(&label) != Some(spec) => {
                types.to_mut().insert(label, spec.clone());
            }
            Some(_) => {}
            None if types.contains_key(&label) => {
                types.to_mut().remove(&label);
            }
            None => {}
        }
    }
    let grouped = ir
        .group_by
        .as_ref()
        .is_some_and(|fields| !fields.is_empty());
    let expr_types = ExprTypes::from(ir.column_types.as_ref());
    for annotation in ir.annotations.iter().flatten() {
        match scalar_result_spec(&annotation.expr, expr_types) {
            Some(spec) if types.get(&annotation.alias) != Some(spec) => {
                types
                    .to_mut()
                    .insert(annotation.alias.clone(), spec.clone());
            }
            None if grouped && types.contains_key(&annotation.alias) => {
                types.to_mut().remove(&annotation.alias);
            }
            _ => {}
        }
    }
    for agg in ir.aggregates.iter().flatten() {
        let Some(alias) = agg.alias.as_ref() else {
            continue;
        };
        let input = match agg.op {
            AggregateOp::Min | AggregateOp::Max => agg.field.as_deref().and_then(column_type),
            AggregateOp::Count | AggregateOp::Sum | AggregateOp::Avg => None,
        };
        match input {
            Some(spec) => {
                types.to_mut().insert(alias.clone(), spec.clone());
            }
            None if types.contains_key(alias) => {
                types.to_mut().remove(alias);
            }
            None => {}
        }
    }
    Some(types)
}

/// Result-only overrides keyed by the SQL output label.
///
/// Aggregate aliases that populate model fields use native encodings when
/// the field accepts the result type, including exact integer averages for
/// Decimal fields. Other model destinations retain wire values.
///
/// In a UNION, wire requirements come from the first arm. Decoding and tags
/// follow the returned PostgreSQL type, and widened wire columns emit text.
/// Other overrides fall back to runtime typing when the branches disagree on
/// the encoding or position of a label.
fn result_encodings(ir: &QueryIR) -> HashMap<String, ResultEncoding> {
    if ir.result_kinds != Some(true) || ir.count == Some(true) || ir.exists == Some(true) {
        return HashMap::new();
    }
    let mut encodings = branch_result_encodings(ir);
    if ir.union_query.is_none() || encodings.is_empty() {
        return encodings;
    }
    let labels = projection_labels(ir);
    for branch in union_branches(ir).skip(1) {
        let other = branch_result_encodings(branch);
        let other_labels = projection_labels(branch);
        for (label, encoding) in &mut encodings {
            if *encoding == ResultEncoding::Wire {
                continue;
            }
            let position = |labels: &[Option<String>]| {
                labels.iter().position(|name| name.as_ref() == Some(label))
            };
            if other.get(label) != Some(encoding) || position(&labels) != position(&other_labels) {
                *encoding = ResultEncoding::Runtime;
            }
        }
    }
    encodings
}

fn union_branches(ir: &QueryIR) -> impl Iterator<Item = &QueryIR> {
    let mut pending = vec![ir];
    std::iter::from_fn(move || {
        let branch = pending.pop()?;
        pending.extend(branch.union_tail.iter().rev().map(|(_, query)| query));
        pending.extend(branch.union_query.as_deref());
        Some(branch)
    })
}

fn projection_labels(ir: &QueryIR) -> Vec<Option<String>> {
    if let Some(aggregates) = &ir.aggregates {
        return aggregates
            .iter()
            .map(|agg| agg.alias.clone())
            .chain(
                grouped_projection(ir)
                    .iter()
                    .map(|field| Some(output_label(ir, field))),
            )
            .collect();
    }
    ir.cols
        .iter()
        .flatten()
        .map(|field| Some(output_label(ir, field)))
        .chain(
            ir.annotations
                .iter()
                .flatten()
                .map(|annotation| Some(annotation.alias.clone())),
        )
        .collect()
}

fn branch_result_encodings(ir: &QueryIR) -> HashMap<String, ResultEncoding> {
    use ColumnTypeSpec as Spec;
    use ResultEncoding as Encoding;

    let mut encodings = HashMap::new();
    let joins = ir.joins.as_deref().unwrap_or_default();
    let resolve = |field| resolve_column(Some(&ir.table), joins, field, false);
    let is_text = |field: &str| {
        let resolved = resolve_column(Some(&ir.table), joins, field, false);
        ir.text_columns
            .as_ref()
            .is_some_and(|text| text.contains(resolved.type_key))
    };
    let is_text_label = |label: &str| {
        ir.text_labels
            .as_ref()
            .is_some_and(|text| text.contains(label))
    };
    let mut set = |label, encoding| {
        if let Some(encoding) = encoding {
            encodings.insert(label, encoding);
        } else {
            encodings.remove(&label);
        }
    };
    if ir.aggregates.is_none() && ir.cols.is_none() {
        for field in ir.text_columns.iter().flatten() {
            set(field.clone(), Some(Encoding::Wire));
        }
    } else {
        let projected = if ir.aggregates.is_some() {
            grouped_projection(ir)
        } else {
            ir.cols.as_deref().unwrap_or_default()
        };
        for field in projected {
            set(
                output_label(ir, field),
                is_text(field).then_some(Encoding::Wire),
            );
        }
    }

    let types = ExprTypes::from(ir.column_types.as_ref());
    for annotation in ir.annotations.iter().flatten() {
        let preserves_text = is_text_label(&annotation.alias)
            || ir
                .text_columns
                .as_ref()
                .is_some_and(|text| scalar_preserves_text(&annotation.expr, types, text));
        let (label, encoding) =
            annotation_encoding(&annotation.alias, preserves_text.then_some(Encoding::Wire));
        set(label.into(), encoding);
    }
    for agg in ir.aggregates.iter().flatten() {
        let Some(alias) = &agg.alias else { continue };
        let spec = agg
            .field
            .as_deref()
            .and_then(|field| resolve(field).lookup(ir.column_types.as_ref()));
        let encoding = match (&agg.op, spec) {
            (AggregateOp::Min | AggregateOp::Max, _) => agg
                .field
                .as_deref()
                .is_some_and(is_text)
                .then_some(Encoding::Wire),
            (AggregateOp::Sum | AggregateOp::Avg, Some(Spec::Timedelta)) => {
                Some(Encoding::DurationMicros)
            }
            (AggregateOp::Sum, Some(Spec::BigInteger)) => Some(Encoding::IntegerSum),
            (AggregateOp::Avg, Some(Spec::BigInteger | Spec::Double)) => Some(Encoding::Float),
            (AggregateOp::Sum | AggregateOp::Avg, Some(Spec::Decimal { .. })) => {
                Some(Encoding::Decimal)
            }
            _ => None,
        };
        let encoding = if is_text_label(alias) {
            Some(Encoding::Wire)
        } else if let Some(&destination) = ir
            .destination_kinds
            .as_ref()
            .and_then(|kinds| kinds.get(alias))
        {
            reconcile_destination(&agg.op, spec, encoding, destination)
        } else {
            encoding
        };
        let (label, encoding) = annotation_encoding(alias, encoding);
        set(label.into(), encoding);
    }
    encodings
}

fn reconcile_destination(
    op: &AggregateOp,
    spec: Option<&ColumnTypeSpec>,
    encoding: Option<ResultEncoding>,
    destination: DestinationKind,
) -> Option<ResultEncoding> {
    use ColumnTypeSpec as Spec;
    use DestinationKind as Kind;
    use ResultEncoding as Encoding;

    if matches!(
        (op, spec, destination),
        (AggregateOp::Avg, Some(Spec::BigInteger), Kind::Decimal)
    ) {
        return Some(Encoding::Decimal);
    }
    let output = match (encoding, op) {
        (Some(Encoding::DurationMicros), _) => Some(Kind::Timedelta),
        (Some(Encoding::Decimal), _) => Some(Kind::Decimal),
        // IntegerSum can fall back to Decimal, which has the same compatible destinations.
        (Some(Encoding::IntegerSum), _) | (None, AggregateOp::Count) => Some(Kind::Int),
        (Some(Encoding::Float), _) => Some(Kind::Float),
        (None, AggregateOp::Min | AggregateOp::Max) => match spec {
            Some(Spec::BigInteger) => Some(Kind::Int),
            Some(Spec::Timedelta) => Some(Kind::Timedelta),
            Some(Spec::Double) => Some(Kind::Float),
            Some(Spec::Decimal { .. }) => Some(Kind::Decimal),
            Some(Spec::DateTime | Spec::DateTimeUtc) => Some(Kind::DateTime),
            Some(Spec::Date) => Some(Kind::Date),
            Some(Spec::Time) => Some(Kind::Time),
            Some(Spec::Uuid) => Some(Kind::Uuid),
            _ => None,
        },
        _ => None,
    };
    let accepts = output.is_some_and(|output| {
        let is_numeric = |kind| matches!(kind, Kind::Int | Kind::Float | Kind::Decimal);
        output == destination || (is_numeric(output) && is_numeric(destination))
    });
    if accepts {
        encoding
    } else {
        Some(Encoding::Wire)
    }
}

fn annotation_encoding(
    alias: &str,
    encoding: Option<ResultEncoding>,
) -> (&str, Option<ResultEncoding>) {
    // PostgreSQL truncates identifiers to 63 bytes at a UTF-8 boundary.
    if alias.len() > 63 {
        (
            &alias[..alias.floor_char_boundary(63)],
            Some(ResultEncoding::Wire),
        )
    } else {
        (alias, encoding)
    }
}

/// Render SQL from IR without pool (sync, defaults to Postgres dialect) → (str, list).
///
/// When `with_types` is true, params are returned as list of (type_tag, value) tuples
/// instead of plain values. This allows tests to verify the exact sea_query Value
/// variant used for parameter binding.
#[pyfunction]
#[pyo3(signature = (ir_bytes, dialect_name=None, with_types=false))]
pub(crate) fn render_sql_debug<'py>(
    py: Python<'py>,
    ir_bytes: &Bound<'py, PyBytes>,
    dialect_name: Option<&str>,
    with_types: bool,
) -> PyResult<Bound<'py, PyTuple>> {
    let ir_data = ir_bytes.as_bytes();

    let (sql, params) = py.detach(|| {
        let ir = decode_ir(ir_data)?;
        let dialect = match dialect_name {
            Some("postgres" | "postgresql") | None => Dialect::Postgres,
            Some(other) => {
                return Err(PyValueError::new_err(format!(
                    "Unknown dialect '{other}'. Use 'postgres'"
                )))
            }
        };
        build_sql(&ir, dialect).map_err(|e| PyRuntimeError::new_err(e.to_string()))
    })?;

    let sql_obj = PyString::new(py, &sql);
    let params_obj = if with_types {
        values_to_py_tagged(py, &params)?
    } else {
        values_to_py(py, &params)?
    };
    PyTuple::new(py, &[sql_obj.into_any(), params_obj])
}

/// Compile the SQL and decode metadata needed by the PostgreSQL execution backend.
#[pyfunction]
pub(crate) fn prepare_postgres<'py>(
    py: Python<'py>,
    ir_bytes: &Bound<'py, PyBytes>,
) -> PyResult<Bound<'py, PyTuple>> {
    // PyBytes is immutable and stays alive until the detached work finishes.
    let ir_data = ir_bytes.as_bytes();
    prepare_with(py, || decode_ir(ir_data))
}

pub(crate) fn prepare_with(
    py: Python<'_>,
    decode: impl FnOnce() -> PyResult<QueryIR> + Send,
) -> PyResult<Bound<'_, PyTuple>> {
    let (sql, params, metadata) = py.detach(|| {
        let ir = decode()?;
        if !ir.has_valid_map_keys() {
            return Err(PyValueError::new_err(
                "Non-string, non-bytes type is not allowed for map key",
            ));
        }
        let (sql, params) = build_sql(&ir, Dialect::Postgres)
            .map_err(|error| PyRuntimeError::new_err(error.to_string()))?;
        Ok::<_, PyErr>((sql, params, execution_metadata(&ir)))
    })?;
    PyTuple::new(
        py,
        [
            PyString::new(py, &sql).into_any(),
            values_to_py_tagged(py, &params)?,
            json_to_py(py, &metadata)?.into_bound(py),
        ],
    )
}

/// Supply the backend's execution flags alongside the projection metadata so
/// Python doesn't have to unpack the query a second time.
fn execution_metadata(ir: &QueryIR) -> serde_json::Value {
    if !matches!(ir.op, Operation::Select | Operation::Raw) {
        let returning = ir.returning.unwrap_or(false);
        return serde_json::json!({
            "op": ir.op,
            "returning": returning,
            "has_pk": ir.pk_column.as_ref().is_some_and(|name| !name.is_empty()),
            "required_server_version": required_server_version(ir),
            "types": ir.column_types.as_ref().filter(|_| returning),
        });
    }
    let encodings: HashMap<_, _> = result_encodings(ir)
        .into_iter()
        .map(|(label, encoding)| {
            let name = match encoding {
                ResultEncoding::Wire => "wire",
                ResultEncoding::Runtime => "runtime",
                ResultEncoding::DurationMicros => "duration",
                ResultEncoding::IntegerSum => "integer_sum",
                ResultEncoding::Float => "float",
                ResultEncoding::Decimal => "decimal",
            };
            (label, name)
        })
        .collect();
    let relations: Vec<_> = relations_for(ir)
        .unwrap_or_default()
        .into_iter()
        .map(|relation| {
            serde_json::json!({
                "prefix": relation.prefix,
                "pk_index": relation.pk_index,
                "fields": relation.field_names,
                "types": relation.column_types,
                "wire_indices": relation.text_columns,
            })
        })
        .collect();
    serde_json::json!({
        "op": ir.op,
        "result_kinds": ir.result_kinds.unwrap_or(false),
        "required_server_version": required_server_version(ir),
        "types": decode_column_types(ir),
        "encodings": encodings,
        "relations": relations,
    })
}

#[cfg(test)]
mod tests {
    use super::{decode_column_types, relations_for, result_encodings, ResultEncoding};
    use std::collections::HashMap;
    use sway_codec::{
        Aggregate, AggregateOp, Annotation, ColumnTypeSpec, DestinationKind, JoinColumn, JoinSpec,
        QueryIR, ScalarExpr,
    };

    #[test]
    fn only_joined_row_queries_use_relation_encoding() {
        let mut ir = QueryIR::default();
        assert!(relations_for(&ir).is_none());

        ir.joins = Some(vec![JoinSpec {
            path: "author".into(),
            alias: "author".into(),
            parent: None,
            table: "authors".into(),
            source_column: "author_id".into(),
            target_column: "author_pk".into(),
            target_default_collation: false,
            pk_column: None,
            result_prefix: "author".into(),
            columns: vec![
                JoinColumn {
                    field: "name".into(),
                    column: "name".into(),
                },
                JoinColumn {
                    field: "id".into(),
                    column: "author_pk".into(),
                },
            ],
        }]);
        // The result label "author__name" may belong to a base column of
        // another type; the joined column is typed by "author.name".
        ir.column_types = Some(HashMap::from([
            ("author__name".into(), ColumnTypeSpec::BigInteger),
            ("author.name".into(), ColumnTypeSpec::Text),
        ]));
        ir.result_kinds = Some(true);
        ir.text_columns = Some(["author.name".into()].into_iter().collect());
        let relations = relations_for(&ir).unwrap();
        assert_eq!(relations.len(), 1);
        assert_eq!(relations[0].prefix, "author");
        assert_eq!(relations[0].pk_index, 1);
        assert_eq!(relations[0].field_names, ["name", "id"]);
        assert_eq!(relations[0].text_columns, [0].into_iter().collect());
        assert_eq!(
            relations[0].column_types,
            vec![Some(ColumnTypeSpec::Text), None]
        );

        ir.count = Some(true);
        assert!(relations_for(&ir).is_none());
        ir.count = None;
        ir.exists = Some(true);
        assert!(relations_for(&ir).is_none());
        ir.exists = None;

        ir.group_by = Some(vec!["author.author_pk".into()]);
        assert!(relations_for(&ir).is_none());
        ir.group_by = None;

        ir.aggregates = Some(vec![Aggregate {
            op: AggregateOp::Sum,
            field: Some("views".into()),
            alias: Some("total".into()),
            distinct: None,
        }]);
        assert!(relations_for(&ir).is_none());
        ir.aggregates = Some(vec![]);
        assert!(relations_for(&ir).is_none());
    }

    #[test]
    fn union_join_wire_columns_follow_the_first_branch() {
        let branch = QueryIR {
            joins: Some(vec![JoinSpec {
                path: "author".into(),
                alias: "author".into(),
                parent: None,
                table: "authors".into(),
                source_column: "author_id".into(),
                target_column: "id".into(),
                target_default_collation: false,
                pk_column: None,
                result_prefix: "author".into(),
                columns: vec![
                    JoinColumn {
                        field: "id".into(),
                        column: "id".into(),
                    },
                    JoinColumn {
                        field: "token".into(),
                        column: "token".into(),
                    },
                ],
            }]),
            result_kinds: Some(true),
            ..Default::default()
        };
        let mut ir = branch.clone();
        ir.text_columns = Some(["author.token".into()].into_iter().collect());
        ir.union_all = Some(true);
        ir.union_query = Some(Box::new(branch));

        assert_eq!(
            relations_for(&ir).unwrap()[0].text_columns,
            [1].into_iter().collect()
        );
    }

    #[test]
    fn relation_identity_uses_the_primary_key_when_joining_an_alternate_key() {
        let ir = QueryIR {
            joins: Some(vec![JoinSpec {
                path: "author".into(),
                alias: "author".into(),
                parent: None,
                table: "authors".into(),
                source_column: "author_tags".into(),
                target_column: "tags".into(),
                target_default_collation: false,
                pk_column: Some("author_pk".into()),
                result_prefix: "author".into(),
                columns: vec![
                    JoinColumn {
                        field: "tags".into(),
                        column: "tags".into(),
                    },
                    JoinColumn {
                        field: "id".into(),
                        column: "author_pk".into(),
                    },
                ],
            }]),
            ..Default::default()
        };
        let relations = relations_for(&ir).unwrap();
        assert_eq!(relations[0].pk_index, 1);
        assert_eq!(relations[0].field_names[relations[0].pk_index], "id");
    }

    fn agg(op: AggregateOp, field: &str, alias: &str) -> Aggregate {
        Aggregate {
            op,
            field: Some(field.into()),
            alias: Some(alias.into()),
            distinct: None,
        }
    }

    #[test]
    fn aggregate_result_encodings_follow_model_destination_kinds() {
        use AggregateOp::{Avg, Count, Max, Min, Sum};
        use ColumnTypeSpec as Spec;
        use DestinationKind as Kind;
        use ResultEncoding as Encoding;

        let cases = [
            (
                Avg,
                Spec::BigInteger,
                Some(Kind::Decimal),
                Some(Encoding::Decimal),
            ),
            (
                Avg,
                Spec::BigInteger,
                Some(Kind::Float),
                Some(Encoding::Float),
            ),
            (Sum, Spec::Timedelta, Some(Kind::Int), Some(Encoding::Wire)),
            (
                Sum,
                Spec::Timedelta,
                Some(Kind::Timedelta),
                Some(Encoding::DurationMicros),
            ),
            (
                Sum,
                Spec::Decimal {
                    precision: None,
                    scale: None,
                },
                Some(Kind::Int),
                Some(Encoding::Decimal),
            ),
            (Max, Spec::Date, Some(Kind::DateTime), Some(Encoding::Wire)),
            (Max, Spec::Date, Some(Kind::Date), None),
            (Min, Spec::Timedelta, Some(Kind::Timedelta), None),
            (Max, Spec::Timedelta, Some(Kind::Timedelta), None),
            (Count, Spec::BigInteger, Some(Kind::Decimal), None),
            (Avg, Spec::BigInteger, None, Some(Encoding::Float)),
        ];
        for (op, spec, destination, expected) in cases {
            let ir = QueryIR {
                result_kinds: Some(true),
                column_types: Some(HashMap::from([("input".into(), spec)])),
                aggregates: Some(vec![agg(op, "input", "result")]),
                destination_kinds: destination.map(|kind| HashMap::from([("result".into(), kind)])),
                ..Default::default()
            };
            assert_eq!(
                result_encodings(&ir).get("result").copied(),
                expected,
                "{ir:?}"
            );
        }

        let native = QueryIR {
            result_kinds: Some(true),
            column_types: Some(HashMap::from([("input".into(), Spec::BigInteger)])),
            aggregates: Some(vec![agg(Avg, "input", "result")]),
            destination_kinds: Some(HashMap::from([("result".into(), Kind::Decimal)])),
            ..Default::default()
        };
        let mut union = native.clone();
        union.union_query = Some(Box::new(native));
        assert_eq!(result_encodings(&union)["result"], Encoding::Decimal);
        union.text_labels = Some(["result".into()].into_iter().collect());
        assert_eq!(result_encodings(&union)["result"], Encoding::Wire);
    }

    #[test]
    fn aggregate_wire_labels_follow_the_destination_and_first_union_arm() {
        let native = QueryIR {
            result_kinds: Some(true),
            column_types: Some(HashMap::from([(
                "amount".into(),
                ColumnTypeSpec::Decimal {
                    precision: None,
                    scale: None,
                },
            )])),
            aggregates: Some(vec![
                agg(AggregateOp::Sum, "amount", "total"),
                agg(AggregateOp::Avg, "amount", "mean"),
                agg(AggregateOp::Min, "amount", "minimum"),
                agg(AggregateOp::Max, "amount", "maximum"),
                agg(AggregateOp::Count, "amount", "count"),
            ]),
            ..Default::default()
        };
        let labels = ["total", "mean", "minimum", "maximum", "count"];
        let baseline = result_encodings(&native);
        assert_eq!(baseline["total"], ResultEncoding::Decimal);
        assert_eq!(baseline["mean"], ResultEncoding::Decimal);
        for label in &labels[2..] {
            assert!(!baseline.contains_key(*label));
        }

        let mut wire = native.clone();
        wire.text_labels = Some(labels.map(str::to_owned).into_iter().collect());
        for label in labels {
            assert_eq!(result_encodings(&wire)[label], ResultEncoding::Wire);
        }
        let mut union = wire;
        union.union_query = Some(Box::new(native));
        for label in labels {
            assert_eq!(result_encodings(&union)[label], ResultEncoding::Wire);
        }
    }

    #[test]
    fn result_encodings_follow_grouped_and_qualified_inputs() {
        let ir = QueryIR {
            table: "entries".into(),
            result_kinds: Some(true),
            text_columns: Some(["amount".into()].into_iter().collect()),
            column_types: Some(HashMap::from([
                (
                    "amount".into(),
                    ColumnTypeSpec::Decimal {
                        precision: None,
                        scale: None,
                    },
                ),
                ("duration".into(), ColumnTypeSpec::Timedelta),
                ("count".into(), ColumnTypeSpec::BigInteger),
            ])),
            group_by: Some(vec!["entries.amount".into()]),
            output_labels: Some(HashMap::from([("entries.amount".into(), "label".into())])),
            aggregates: Some(vec![
                agg(AggregateOp::Min, "entries.amount", "minimum"),
                agg(AggregateOp::Avg, "entries.duration", "mean"),
                agg(AggregateOp::Sum, "entries.count", "total"),
                agg(AggregateOp::Sum, "entries.amount", "price"),
            ]),
            ..Default::default()
        };
        let encodings = result_encodings(&ir);
        assert!(matches!(encodings.get("label"), Some(ResultEncoding::Wire)));
        assert!(matches!(
            encodings.get("minimum"),
            Some(ResultEncoding::Wire)
        ));
        assert!(matches!(
            encodings.get("mean"),
            Some(ResultEncoding::DurationMicros)
        ));
        assert!(matches!(
            encodings.get("total"),
            Some(ResultEncoding::IntegerSum)
        ));
        assert!(matches!(
            encodings.get("price"),
            Some(ResultEncoding::Decimal)
        ));
        assert!(!encodings.contains_key("amount"));
    }

    #[test]
    fn union_wire_columns_follow_the_first_branch() {
        let wire = QueryIR {
            cols: Some(vec!["label".into()]),
            result_kinds: Some(true),
            text_columns: Some(["label".into()].into_iter().collect()),
            ..Default::default()
        };
        let native = QueryIR {
            cols: Some(vec!["token".into()]),
            result_kinds: Some(true),
            ..Default::default()
        };
        let mut ir = wire.clone();
        ir.union_all = Some(true);
        ir.union_query = Some(Box::new(native.clone()));
        assert_eq!(result_encodings(&ir)["label"], ResultEncoding::Wire);

        let mut ir = native;
        ir.union_all = Some(true);
        ir.union_query = Some(Box::new(wire));
        assert_ne!(
            result_encodings(&ir).get("token"),
            Some(&ResultEncoding::Wire)
        );
    }

    #[test]
    fn union_aggregates_use_runtime_typing_when_branch_encodings_differ() {
        let mut branch = QueryIR {
            column_types: Some(HashMap::from([(
                "duration".into(),
                ColumnTypeSpec::Timedelta,
            )])),
            aggregates: Some(vec![agg(AggregateOp::Sum, "duration", "total")]),
            ..Default::default()
        };
        let mut ir = branch.clone();
        ir.result_kinds = Some(true);
        ir.union_all = Some(true);
        ir.union_query = Some(Box::new(branch.clone()));
        assert_eq!(
            result_encodings(&ir)["total"],
            ResultEncoding::DurationMicros
        );

        branch.column_types = Some(HashMap::from([(
            "price".into(),
            ColumnTypeSpec::Decimal {
                precision: Some(12),
                scale: Some(2),
            },
        )]));
        branch.aggregates = Some(vec![agg(AggregateOp::Sum, "price", "total")]);
        ir.union_query = Some(Box::new(branch));
        assert_eq!(result_encodings(&ir)["total"], ResultEncoding::Runtime);
    }

    #[test]
    fn counted_and_summed_aliases_use_runtime_decode_types() {
        let ir = QueryIR {
            column_types: Some(HashMap::from([
                ("author__name".into(), ColumnTypeSpec::Text),
                ("views".into(), ColumnTypeSpec::BigInteger),
                ("duration".into(), ColumnTypeSpec::Timedelta),
                ("author.name".into(), ColumnTypeSpec::Text),
            ])),
            aggregates: Some(vec![
                agg(AggregateOp::Count, "author.name", "author__name"),
                agg(AggregateOp::Sum, "views", "views"),
                agg(AggregateOp::Avg, "duration", "duration"),
            ]),
            ..Default::default()
        };

        let decode_types = decode_column_types(&ir).unwrap();
        assert!(!decode_types.contains_key("author__name"));
        assert!(!decode_types.contains_key("views"));
        assert!(!decode_types.contains_key("duration"));
        assert_eq!(decode_types.get("author.name"), Some(&ColumnTypeSpec::Text));
        assert_eq!(
            ir.column_types.as_ref().unwrap().get("views"),
            Some(&ColumnTypeSpec::BigInteger),
        );
    }

    #[test]
    fn min_and_max_aliases_decode_as_their_input() {
        let ir = QueryIR {
            column_types: Some(HashMap::from([
                ("duration".into(), ColumnTypeSpec::Timedelta),
                ("started".into(), ColumnTypeSpec::Timedelta),
                ("label".into(), ColumnTypeSpec::Text),
                ("author.score".into(), ColumnTypeSpec::Double),
                ("author.duration".into(), ColumnTypeSpec::Timedelta),
            ])),
            aggregates: Some(vec![
                agg(AggregateOp::Max, "duration", "duration"),
                agg(AggregateOp::Min, "started", "started"),
                agg(AggregateOp::Max, "author.score", "label"),
                agg(AggregateOp::Max, "author.duration", "longest"),
                agg(AggregateOp::Sum, "author.duration", "total"),
            ]),
            ..Default::default()
        };

        let decode_types = decode_column_types(&ir).unwrap();
        assert_eq!(
            decode_types.get("duration"),
            Some(&ColumnTypeSpec::Timedelta)
        );
        assert_eq!(
            decode_types.get("started"),
            Some(&ColumnTypeSpec::Timedelta)
        );
        assert_eq!(decode_types.get("label"), Some(&ColumnTypeSpec::Double));
        assert_eq!(
            decode_types.get("longest"),
            Some(&ColumnTypeSpec::Timedelta)
        );
        assert!(!decode_types.contains_key("total"));
    }

    #[test]
    fn count_and_exists_use_runtime_decode_types() {
        let mut ir = QueryIR {
            column_types: Some(HashMap::from([
                ("_count".into(), ColumnTypeSpec::Date),
                ("elapsed_us".into(), ColumnTypeSpec::Timedelta),
            ])),
            count: Some(true),
            ..Default::default()
        };
        assert!(decode_column_types(&ir).is_none());

        ir.count = None;
        ir.exists = Some(true);
        ir.cols = Some(vec!["elapsed_us".into()]);
        ir.group_by = ir.cols.clone();
        ir.output_labels = Some(HashMap::from([("elapsed_us".into(), "exists".into())]));
        assert!(decode_column_types(&ir).is_none());
    }

    #[test]
    fn grouped_keys_decode_under_their_output_labels() {
        let ir = QueryIR {
            table: "items".into(),
            column_types: Some(HashMap::from([
                ("items.supplier__name".into(), ColumnTypeSpec::BigInteger),
                ("supplier.name".into(), ColumnTypeSpec::Text),
            ])),
            group_by: Some(vec!["items.supplier__name".into(), "supplier.name".into()]),
            aggregates: Some(vec![agg(AggregateOp::Count, "id", "n")]),
            output_labels: Some(HashMap::from([
                ("items.supplier__name".into(), "cached_supplier".into()),
                ("supplier.name".into(), "supplier__name".into()),
            ])),
            ..Default::default()
        };

        let decode_types = decode_column_types(&ir).unwrap();
        assert_eq!(
            decode_types.get("cached_supplier"),
            Some(&ColumnTypeSpec::BigInteger)
        );
        assert_eq!(
            decode_types.get("supplier__name"),
            Some(&ColumnTypeSpec::Text)
        );
    }

    #[test]
    fn grouped_scalar_alias_decodes_independently_of_its_namesake_column() {
        let mut ir = QueryIR {
            table: "posts".into(),
            column_types: Some(HashMap::from([
                ("bucket".into(), ColumnTypeSpec::Timedelta),
                ("name".into(), ColumnTypeSpec::Text),
            ])),
            cols: Some(vec!["posts.bucket".into()]),
            group_by: Some(vec!["posts.bucket".into(), "bucket".into()]),
            output_labels: Some(HashMap::from([("posts.bucket".into(), "duration".into())])),
            annotations: Some(vec![Annotation {
                alias: "bucket".into(),
                expr: ScalarExpr::Column {
                    name: "name".into(),
                },
            }]),
            ..Default::default()
        };

        let types = decode_column_types(&ir).unwrap();
        assert_eq!(types.get("duration"), Some(&ColumnTypeSpec::Timedelta));
        assert_eq!(types.get("bucket"), Some(&ColumnTypeSpec::Text));

        ir.annotations.as_mut().unwrap()[0].expr = ScalarExpr::Raw { sql: "42".into() };
        let types = decode_column_types(&ir).unwrap();
        assert_eq!(types.get("duration"), Some(&ColumnTypeSpec::Timedelta));
        assert!(!types.contains_key("bucket"));
    }
}
