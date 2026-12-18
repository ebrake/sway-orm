//! Filter expression building for WHERE clauses

use std::collections::HashMap;

use sea_query::ExprTrait;
use sea_query::{ArrayType, Expr, LikeExpr, SimpleExpr, Value};
use sway_codec::{Aggregate, AggregateOp, ColumnTypeSpec, Filter, FilterNode, JoinSpec};

use super::array::{build_array_filter, ArrayOp};
use super::pg_array::{is_type_path, out_of_range_element, pg_array_type, pg_compare_array};
use super::render::{render, render_col};
use crate::aggregate::build_aggregate_for_table;
use crate::error::{QueryError, Result};
use crate::utils::bind::ensure_array_elements;
use crate::utils::identifier::resolve_column;
use crate::utils::{bind_value, typed_value_expr};
use crate::Dialect;

/// Type of an aggregate's result, for binding the values a HAVING condition
/// compares it with: derived from the column it aggregates, never from a
/// column that shares its alias.
///
/// MIN / MAX have the column's own type, `db_type` override included. SUM /
/// AVG of an integer are exact numerics (`numeric` on PostgreSQL), so a
/// `Decimal` value binds as a decimal; integers and floats bind as they are.
fn aggregate_type<'a>(
    agg: &Aggregate,
    scope: ColumnScope<'_>,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&'a HashMap<String, String>>,
) -> (ColumnTypeSpec, Option<&'a str>) {
    let field = resolve_column(
        scope.base_table,
        scope.joins,
        agg.field.as_deref().unwrap_or("*"),
        false,
    );
    let field_spec = field.lookup(col_types).unwrap_or(&ColumnTypeSpec::Unknown);
    match agg.op {
        AggregateOp::Count => (ColumnTypeSpec::BigInteger, None),
        AggregateOp::Min | AggregateOp::Max => (
            field_spec.clone(),
            field.lookup(db_types).map(String::as_str),
        ),
        AggregateOp::Sum | AggregateOp::Avg => {
            let spec = match field_spec {
                ColumnTypeSpec::Double => ColumnTypeSpec::Double,
                ColumnTypeSpec::BigInteger | ColumnTypeSpec::Decimal { .. } => {
                    ColumnTypeSpec::Decimal {
                        precision: None,
                        scale: None,
                    }
                }
                ColumnTypeSpec::Timedelta => ColumnTypeSpec::Timedelta,
                _ => ColumnTypeSpec::Unknown,
            };
            (spec, None)
        }
    }
}

/// PostgreSQL array type that a filter's array values are cast to: the
/// column's `db_type` override, since an `INTEGER[]` column has no `=` with
/// the `bigint[]` the value binds as. An override that is not an array type
/// leaves values as they bind.
fn pg_array_cast(
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
    dialect: Dialect,
) -> Option<Result<String>> {
    match (dialect, spec, db_type) {
        (Dialect::Postgres, ColumnTypeSpec::Array { .. }, Some(db_type))
            if db_type.trim().ends_with("[]") =>
        {
            Some(pg_array_type(db_type))
        }
        _ => None,
    }
}

/// `typed_value_expr`, plus the `pg_array_cast` of an array value.
///
/// `=`, `!=` and `IN` answer values the array type cannot hold themselves;
/// an ordering comparison against one raises rather than fail the cast.
/// On PostgreSQL, an array element of another type than the column's (a
/// float in a `list[Decimal]`) raises, as it would bind as NULL. JSON arrays
/// so the members of a union element type (`list[str | int]`) all match.
fn filter_value_expr(
    value: Value,
    spec: &ColumnTypeSpec,
    array_cast: Option<&Result<String>>,
    dialect: Dialect,
) -> Result<SimpleExpr> {
    ensure_array_elements(&value)?;
    match (array_cast, &value) {
        (Some(Ok(array_type)), Value::Array(..)) => {
            if let Some(shown) = out_of_range_element(&value, array_type) {
                return Err(QueryError::InvalidQuery(format!(
                    "Array element {shown} is out of range for {array_type}"
                )));
            }
            Ok(Expr::cust_with_values(
                format!("$1::{array_type}"),
                vec![value],
            ))
        }
        // An override that cannot be read only fails a filter that needs it.
        (Some(Err(err)), Value::Array(..)) => Err(err.clone()),
        _ => Ok(typed_value_expr(value, spec, dialect)),
    }
}

/// Private execution operator advertised by compilers that support UUID slots.
pub const UUID_ARRAY_OPERATOR: &str = "IN_UUID_PARAM";

// SeaQuery collects Values in final SQL placeholder order. Reserve its unsigned
// array variant for execution slots. Sway has no unsigned array column type
// and binds all ordinary integer lists as BigInt, including raw parameters.
fn uuid_array_parameter(value: &rmpv::Value, spec: &ColumnTypeSpec) -> Result<Value> {
    let slot = value.as_u64().and_then(|n| u32::try_from(n).ok());
    let (Some(slot), ColumnTypeSpec::Uuid) = (slot, spec) else {
        return Err(QueryError::InvalidQuery(
            "A UUID array parameter requires a UUID column and an unsigned slot".into(),
        ));
    };
    Ok(Value::Array(
        ArrayType::Unsigned,
        Some(Box::new(vec![Value::Unsigned(Some(slot))])),
    ))
}

/// Read a UUID array reference after SeaQuery has ordered the parameters.
#[must_use]
pub fn uuid_array_slot(value: &Value) -> Option<u32> {
    let Value::Array(ArrayType::Unsigned, Some(items)) = value else {
        return None;
    };
    match items.as_slice() {
        [Value::Unsigned(slot)] => *slot,
        _ => None,
    }
}

/// One array operand for an `IN` list, and the PostgreSQL array type it is
/// cast to, for `col = ANY($n::T[])` (see [`pg_compare_array`]). JSON columns
/// keep the list expanded, one parameter per value, like the other columns
/// whose values do not form one array.
fn in_array_operand(
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
) -> Option<(Value, String)> {
    if matches!(spec, ColumnTypeSpec::Json | ColumnTypeSpec::JsonBinary) {
        return None;
    }
    pg_compare_array(values, spec, db_type)
}

/// Whether an array value has an element the column's array type cannot
/// hold, so it equals no stored value.
fn out_of_range(value: &Value, array_cast: Option<&Result<String>>) -> bool {
    match array_cast {
        Some(Ok(array_type)) => out_of_range_element(value, array_type).is_some(),
        _ => false,
    }
}

/// `=` (`equal`) or `!=` against a value that equals no stored value: NULL
/// for a NULL column, as the comparison would be, and a constant otherwise.
fn never_equal(col: &Expr, equal: bool, dialect: Dialect) -> SimpleExpr {
    let template = if equal {
        "(CASE WHEN {col} IS NULL THEN NULL ELSE FALSE END)"
    } else {
        "(CASE WHEN {col} IS NULL THEN NULL ELSE TRUE END)"
    };
    render_col(template, col, dialect)
}

/// Left side of LIKE / ILIKE. A `str` field stored as JSON matches the
/// string it reads back as, not its quoted JSON text.
///
/// The document is not always a string: a `str` value that is JSON text
/// (`'123'`, `'null'`) is stored as that JSON value. A JSON null matches
/// nothing on every backend; other documents match as each database prints
/// them.
fn like_target(col: Expr, spec: &ColumnTypeSpec, dialect: Dialect) -> Expr {
    if !matches!(spec, ColumnTypeSpec::Json | ColumnTypeSpec::JsonBinary) {
        return col;
    }
    let template = match dialect {
        Dialect::Postgres => "{col} #>> '{}'",
        // JSON_UNQUOTE() prints a JSON null as 'null'; `#>>` and
        // json_extract() give SQL NULL.

        // on text that is not JSON, so it is checked first; such text
        // matches as stored. Flags 9 accept RFC 8259 text (1) and strictly
        // valid JSONB blobs (8).
    };
    Expr::expr(render_col(template, &col, dialect))
}

// Only interpolate a complete identifier path, never arbitrary db_type SQL.
fn pattern_collation(db_type: &str) -> Option<&str> {
    for (offset, word) in db_type.match_indices(char::is_whitespace) {
        let suffix = db_type[offset + word.len()..].trim_start();
        let Some((keyword, name)) = suffix.split_once(char::is_whitespace) else {
            continue;
        };
        if keyword.eq_ignore_ascii_case("collate") {
            let name = name.trim();
            return (is_type_path(name) && !name.contains([';', '\0'])).then_some(name);
        }
    }
    None
}

fn like_escape(filter: &Filter) -> Result<Option<char>> {
    let Some(escape) = filter.escape.as_deref() else {
        return Ok(None);
    };

    let mut chars = escape.chars();
    match (chars.next(), chars.next()) {
        (Some(ch), None) => Ok(Some(ch)),
        _ => Err(QueryError::InvalidQuery(
            "LIKE escape requires a single character".into(),
        )),
    }
}

/// Build filter clause from FilterNode tree.
///
/// default_table: if provided, unqualified columns will be prefixed with this table name
/// col_types: type hints for typed value conversion in filter conditions
/// db_types: `db_type` overrides, keyed like `col_types`
/// aggregates: if provided (HAVING), alias references are substituted with aggregate expressions
pub fn build_filter_node(
    node: &FilterNode,
    default_table: Option<&str>,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&HashMap<String, String>>,
    aggregates: Option<&[Aggregate]>,
    dialect: Dialect,
) -> Result<SimpleExpr> {
    build_filter_node_with_scope(
        node,
        ColumnScope {
            base_table: default_table,
            table: default_table,
            joins: &[],
        },
        col_types,
        db_types,
        aggregates,
        dialect,
    )
}

#[derive(Clone, Copy)]
pub(crate) struct ColumnScope<'a> {
    pub base_table: Option<&'a str>,
    pub table: Option<&'a str>,
    pub joins: &'a [JoinSpec],
}

impl<'a> ColumnScope<'a> {
    pub(crate) fn unqualified(base_table: &'a str) -> Self {
        Self {
            base_table: Some(base_table),
            table: None,
            joins: &[],
        }
    }

    /// Columns of `base_table`, written as `"base_table"."col"`.
    pub(crate) fn qualified(base_table: &'a str) -> Self {
        Self {
            base_table: Some(base_table),
            table: Some(base_table),
            joins: &[],
        }
    }
}

pub(crate) fn build_filter_node_with_scope(
    node: &FilterNode,
    column_scope: ColumnScope<'_>,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&HashMap<String, String>>,
    aggregates: Option<&[Aggregate]>,
    dialect: Dialect,
) -> Result<SimpleExpr> {
    check_filter_size(node, 0, &mut 0)?;
    FilterScope {
        columns: column_scope,
        col_types,
        db_types,
        aggregates,
        dialect,
    }
    .build(node)
}

// Bound the whole WHERE or HAVING, including groups nested under NOT. Lists
// passed to IN count as one condition. Keep in sync with queries/q.py.
pub const MAX_FILTER_CONDITIONS: usize = 16_384;
pub const MAX_FILTER_DEPTH: usize = 32;

fn check_filter_size(node: &FilterNode, depth: usize, count: &mut usize) -> Result<()> {
    if depth > MAX_FILTER_DEPTH {
        return Err(QueryError::InvalidQuery(format!(
            "Filters allow at most {MAX_FILTER_DEPTH} nested boolean groups"
        )));
    }
    match node {
        FilterNode::Condition(_) => {
            *count += 1;
            if *count > MAX_FILTER_CONDITIONS {
                return Err(QueryError::InvalidQuery(format!(
                    "Filters allow at most {MAX_FILTER_CONDITIONS} conditions. Use __in for lists of values."
                )));
            }
        }
        FilterNode::And { conditions } | FilterNode::Or { conditions } => {
            for child in conditions {
                check_filter_size(child, depth + 1, count)?;
            }
        }
        FilterNode::Not { condition } => check_filter_size(condition, depth + 1, count)?,
    }
    Ok(())
}

/// When a compiled condition can be NULL, which decides how its negation
/// keeps the rows for which it is unknown.
enum Nulls {
    /// Never NULL, so plain `NOT` negates it.
    Never,
    /// NULL only when this column is NULL, and never TRUE then.
    WithColumn(SimpleExpr),
    /// Possibly NULL for other reasons.
    Unknown,
}

/// Everything a filter tree compiles against.
#[derive(Clone, Copy)]
struct FilterScope<'a> {
    columns: ColumnScope<'a>,
    col_types: Option<&'a HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&'a HashMap<String, String>>,
    aggregates: Option<&'a [Aggregate]>,
    dialect: Dialect,
}

impl FilterScope<'_> {
    /// SQL that is TRUE exactly when `node` holds.
    ///
    /// Filters only reach WHERE and HAVING, where FALSE and NULL both drop
    /// the row, so only the TRUE set has to be exact.
    fn build(&self, node: &FilterNode) -> Result<SimpleExpr> {
        match node {
            FilterNode::Condition(filter) => self.condition(filter),
            FilterNode::And { conditions } => self.combine(conditions, "AND", false),
            FilterNode::Or { conditions } => self.combine(conditions, "OR", false),
            FilterNode::Not { condition } => self.build_negated(condition),
        }
    }

    /// SQL that is TRUE exactly when `node` is FALSE or NULL: an excluded
    /// condition keeps the rows for which it is unknown.
    ///
    /// A subtree that is never NULL keeps a plain `NOT`. Otherwise the
    /// negation moves down to the conditions (De Morgan), so each one keeps
    /// an index-friendly form. A negated negation is the inner condition
    /// itself, since every negation is TRUE or FALSE.
    fn build_negated(&self, node: &FilterNode) -> Result<SimpleExpr> {
        if self.never_null(node) {
            return Ok(self.build(node)?.not());
        }
        match node {
            FilterNode::Condition(filter) => {
                let predicate = self.condition(filter)?;
                Ok(match self.nulls(filter) {
                    Nulls::Never => predicate.not(),
                    Nulls::WithColumn(column) => predicate.not().or(column.is_null()),
                    Nulls::Unknown => Expr::cust_with_exprs("(($1) IS NOT TRUE)", [predicate]),
                })
            }
            FilterNode::And { conditions } => self.combine(conditions, "AND", true),
            FilterNode::Or { conditions } => self.combine(conditions, "OR", true),
            FilterNode::Not { condition } => self.build(condition),
        }
    }

    /// `conditions` joined with `op`, or their negations joined with the
    /// other operator.
    fn combine(&self, conditions: &[FilterNode], op: &str, negated: bool) -> Result<SimpleExpr> {
        match conditions {
            [] => Err(QueryError::InvalidQuery(format!(
                "{op} node must have at least one condition"
            ))),
            [node] if negated => self.build_negated(node),
            [node] => self.build(node),
            _ => {
                // SeaQuery renders and drops binary expressions recursively.
                // Splitting in half preserves bind order with logarithmic depth.
                let (left, right) = conditions.split_at(conditions.len() / 2);
                let left = self.combine(left, op, negated)?;
                let right = self.combine(right, op, negated)?;
                Ok(if (op == "OR") == negated {
                    left.and(right)
                } else {
                    left.or(right)
                })
            }
        }
    }

    fn never_null(&self, node: &FilterNode) -> bool {
        match node {
            FilterNode::Condition(filter) => matches!(self.nulls(filter), Nulls::Never),
            FilterNode::And { conditions } | FilterNode::Or { conditions } => {
                conditions.iter().all(|node| self.never_null(node))
            }
            FilterNode::Not { condition } => self.never_null(condition),
        }
    }

    fn condition(&self, filter: &Filter) -> Result<SimpleExpr> {
        apply_filter(
            filter,
            self.columns,
            self.col_types,
            self.db_types,
            self.aggregates,
            self.dialect,
        )
    }

    /// How `apply_filter`'s SQL for `filter` can be NULL.
    ///
    /// A comparison of the plain column with values that are not NULL is NULL
    /// only when the column is. Aggregates, array operators and JSON columns
    /// can be NULL otherwise. A NOT NULL column of the queried table makes the
    /// comparison never NULL; a joined column can still be NULL from a LEFT
    /// JOIN.
    fn nulls(&self, filter: &Filter) -> Nulls {
        let operator = filter.operator.as_str();
        if matches!(operator, "IS NULL" | "IS NOT NULL") {
            return Nulls::Never;
        }
        let compares = matches!(
            operator,
            "=" | "!="
                | ">"
                | ">="
                | "<"
                | "<="
                | "LIKE"
                | "ILIKE"
                | "IN"
                | UUID_ARRAY_OPERATOR
                | "BETWEEN"
        );
        let col_name = filter.column.as_ref().unwrap_or(&filter.field);
        let aggregate = self
            .aggregates
            .is_some_and(|aggs| aggs.iter().any(|a| a.alias.as_deref() == Some(col_name)));
        if !compares || aggregate || has_nil(&filter.value) {
            return Nulls::Unknown;
        }
        let column = resolve_column(self.columns.base_table, self.columns.joins, col_name, true);
        if matches!(
            column.lookup(self.col_types),
            Some(ColumnTypeSpec::Json | ColumnTypeSpec::JsonBinary)
        ) {
            return Nulls::Unknown;
        }
        if filter.not_null && column.join.is_none() {
            return Nulls::Never;
        }
        Nulls::WithColumn(Expr::col(column.column_ref(self.columns.table)))
    }
}

/// Whether a filter value is NULL or holds a NULL.
fn has_nil(value: &rmpv::Value) -> bool {
    match value {
        rmpv::Value::Nil => true,
        rmpv::Value::Array(items) => items.iter().any(has_nil),
        _ => false,
    }
}

/// Apply filter to expression.
/// If the aggregate scope contains a matching alias,
/// the aggregate expression (e.g. SUM("views")) is used instead of a column ref.
fn apply_filter(
    filter: &Filter,
    column_scope: ColumnScope<'_>,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&HashMap<String, String>>,
    aggregates: Option<&[Aggregate]>,
    dialect: Dialect,
) -> Result<SimpleExpr> {
    let col_name = filter.column.as_ref().unwrap_or(&filter.field);
    let column = resolve_column(column_scope.base_table, column_scope.joins, col_name, true);
    let col_spec = column.lookup(col_types).unwrap_or(&ColumnTypeSpec::Unknown);
    let col_db_type = column.lookup(db_types).map(String::as_str);

    // HAVING: substitute aggregate alias with aggregate expression
    let agg_match =
        aggregates.and_then(|aggs| aggs.iter().find(|a| a.alias.as_deref() == Some(col_name)));

    if let Some(op) = ArrayOp::from_operator(&filter.operator) {
        if agg_match.is_some() {
            return Err(QueryError::InvalidQuery(
                "Array lookups cannot filter on aggregate aliases".into(),
            ));
        }
        if matches!(col_spec, ColumnTypeSpec::Unknown) {
            return Err(QueryError::InvalidQuery(format!(
                "Array lookup on '{col_name}' needs its column type, which this query does not provide"
            )));
        }
        return build_array_filter(
            &Expr::col(column.column_ref(column_scope.table)),
            op,
            &filter.value,
            col_spec,
            col_db_type,
            dialect,
        );
    }

    // An aggregate is typed by its result, not by the column of the same name.
    let agg_spec;
    let (col, spec, db_type) = if let Some(agg) = agg_match {
        let (agg_type, agg_db_type) = aggregate_type(agg, column_scope, col_types, db_types);
        agg_spec = agg_type;
        (
            Expr::expr(build_aggregate_for_table(
                agg,
                column_scope.base_table,
                column_scope.table,
                column_scope.joins,
            )?),
            &agg_spec,
            agg_db_type,
        )
    } else {
        (
            Expr::col(column.column_ref(column_scope.table)),
            col_spec,
            col_db_type,
        )
    };

    // Resolved once: an IN list would otherwise reparse db_type per value.
    let array_cast = pg_array_cast(spec, db_type, dialect);
    let array_cast = array_cast.as_ref();
    let typed = |value: Value| filter_value_expr(value, spec, array_cast, dialect);
    let val = bind_value(&filter.value, spec);

    let expr = match filter.operator.as_str() {
        // A value the column's array type cannot hold equals no stored value.
        "=" if out_of_range(&val, array_cast) => never_equal(&col, true, dialect),
        "!=" if out_of_range(&val, array_cast) => never_equal(&col, false, dialect),
        "=" => col.eq(typed(val)?),
        "!=" => col.ne(typed(val)?),
        ">" => col.gt(typed(val)?),
        ">=" => col.gte(typed(val)?),
        "<" => col.lt(typed(val)?),
        "<=" => col.lte(typed(val)?),
        "LIKE" => {
            let text = filter.value.as_str().ok_or_else(|| {
                QueryError::InvalidQuery("LIKE operator requires string value".into())
            })?;
            let mut pattern = LikeExpr::new(text);
            if let Some(escape) = like_escape(filter)? {
                pattern = pattern.escape(escape);
            }
            like_target(col, spec, dialect).like(pattern)
        }
        "ILIKE" => {
            let text = filter.value.as_str().ok_or_else(|| {
                QueryError::InvalidQuery("ILIKE operator requires string value".into())
            })?;
            // Nondeterministic collations support LIKE but reject ILIKE.
            // Keep ESCAPE outside LOWER and let PostgreSQL fold both operands.
            let target = like_target(col, spec, dialect);
            let pattern = Expr::val(text.to_owned());
            let pattern = match db_type.and_then(pattern_collation) {
                Some(name) => {
                    Expr::cust_with_exprs("$1 COLLATE $2", [pattern, Expr::cust(name.to_owned())])
                }
                None => pattern,
            };
            match like_escape(filter)? {
                Some(ch) if ch.to_lowercase().ne([ch]) => {
                    return Err(QueryError::InvalidQuery(
                        "ILIKE escape character must not change case".into(),
                    ));
                }
                Some(ch) => Expr::cust_with_exprs(
                    "LOWER($1) LIKE LOWER($2) ESCAPE $3",
                    [target, pattern, Expr::Constant(ch.into())],
                ),
                None => Expr::cust_with_exprs("LOWER($1) LIKE LOWER($2)", [target, pattern]),
            }
        }
        UUID_ARRAY_OPERATOR => render(
            "({col} = ANY({arg}::UUID[]))",
            &col,
            &uuid_array_parameter(&filter.value, spec)?,
            dialect,
        ),
        "IN" => {
            if let rmpv::Value::Array(arr) = &filter.value {
                // Values the column's array type cannot hold match nothing.
                let values: Vec<Value> = arr
                    .iter()
                    .map(|v| bind_value(v, spec))
                    .filter(|v| !out_of_range(v, array_cast))
                    .collect();
                if values.is_empty() && !arr.is_empty() {
                    never_equal(&col, true, dialect)
                } else if let Some((operand, cast)) = in_array_operand(&values, spec, db_type) {
                    // One parameter for the whole list, so no list length
                    // reaches PostgreSQL's 65,535 bind parameter limit.
                    render(
                        &format!("({{col}} = ANY({{arg}}::{cast}))"),
                        &col,
                        &operand,
                        dialect,
                    )
                } else {
                    let values = values.into_iter().map(typed).collect::<Result<Vec<_>>>()?;
                    col.is_in(values)
                }
            } else {
                return Err(QueryError::InvalidQuery(
                    "IN operator requires array value".to_string(),
                ));
            }
        }
        "BETWEEN" => {
            if let rmpv::Value::Array(arr) = &filter.value {
                if arr.len() != 2 {
                    return Err(QueryError::InvalidQuery(
                        "BETWEEN operator requires exactly two values".to_string(),
                    ));
                }
                let start = typed(bind_value(&arr[0], spec))?;
                let end = typed(bind_value(&arr[1], spec))?;
                col.between(start, end)
            } else {
                return Err(QueryError::InvalidQuery(
                    "BETWEEN operator requires array value".to_string(),
                ));
            }
        }
        "IS NULL" => col.is_null(),
        "IS NOT NULL" => col.is_not_null(),
        op => {
            return Err(QueryError::UnsupportedOperation(format!(
                "Unsupported operator: {op}",
            )))
        }
    };

    Ok(expr)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::build_sql;
    use sway_codec::QueryIR;

    fn condition() -> FilterNode {
        FilterNode::Condition(Filter {
            field: "n".into(),
            operator: "=".into(),
            value: 1.into(),
            column: None,
            escape: None,
            not_null: true,
        })
    }

    #[test]
    fn uuid_slots_follow_sql_parameters_and_check_the_column_type() {
        let slot = |index: i32| {
            FilterNode::Condition(Filter {
                field: "id".into(),
                operator: "IN_UUID_PARAM".into(),
                value: index.into(),
                column: None,
                escape: None,
                not_null: false,
            })
        };
        let mut ir = QueryIR {
            table: "records".into(),
            cols: Some(vec!["id".into()]),
            column_types: Some(HashMap::from([("id".into(), ColumnTypeSpec::Uuid)])),
            filter_tree: Some(FilterNode::And {
                conditions: vec![slot(1), condition(), slot(0)],
            }),
            ..Default::default()
        };
        let (sql, params) = build_sql(&ir, Dialect::Postgres).unwrap();
        assert!(sql.contains("ANY($1::UUID[])"));
        assert!(sql.contains("ANY($3::UUID[])"));
        assert_eq!(
            params.iter().map(uuid_array_slot).collect::<Vec<_>>(),
            [Some(1), None, Some(0)]
        );
        ir.filter_tree = Some(slot(-1));
        assert!(build_sql(&ir, Dialect::Postgres).is_err());
        ir.filter_tree = Some(slot(0));
        ir.column_types = None;
        assert!(build_sql(&ir, Dialect::Postgres).is_err());
    }

    #[test]
    fn wide_or_renders_and_drops_at_the_limit() {
        let ir = QueryIR {
            table: "numbers".into(),
            cols: Some(vec!["n".into()]),
            filter_tree: Some(FilterNode::Or {
                conditions: vec![condition(); MAX_FILTER_CONDITIONS],
            }),
            ..Default::default()
        };
        let (sql, params) = build_sql(&ir, Dialect::Postgres).unwrap();
        assert_eq!(params.len(), MAX_FILTER_CONDITIONS);
        assert_eq!(sql.matches(" OR ").count(), MAX_FILTER_CONDITIONS - 1);
    }

    #[test]
    fn limits_apply_across_mixed_groups_and_negations() {
        let wide = FilterNode::Or {
            conditions: vec![condition(); MAX_FILTER_CONDITIONS],
        };
        let too_many = FilterNode::And {
            conditions: vec![wide, condition()],
        };
        let mut too_deep = condition();
        for _ in 0..=MAX_FILTER_DEPTH {
            too_deep = FilterNode::Not {
                condition: Box::new(too_deep),
            };
        }
        for node in [too_many, too_deep] {
            let result = build_filter_node(&node, None, None, None, None, Dialect::Postgres);
            assert!(matches!(result, Err(QueryError::InvalidQuery(_))));
        }
    }
}
