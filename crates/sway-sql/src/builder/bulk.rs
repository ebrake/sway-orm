//! Bulk UPDATE query building

use std::collections::{BTreeMap, BTreeSet, HashMap};

use sea_query::{
    Alias, ArrayType, CaseStatement, Cond, Expr, PostgresQueryBuilder, Query, ReturningClause,
    SelectStatement, SimpleExpr, TableRef, Value,
};
use sea_query::{ExprTrait, IntoIden};
use sway_codec::{BulkUpdate, BulkUpdateRow, ColumnTypeSpec, QueryIR};

use crate::error::{QueryError, Result};
use crate::filter::{
    build_filter_node_with_scope, pg_compare_array, pg_list_literal_array, pg_value_array,
    ColumnScope,
};
use crate::utils::{bind_value, typed_value_expr, ColumnIdent, TableIdent};
use crate::Dialect;

/// Derived table that `unnest` turns the rows' arrays into. Its columns are
/// `__sway_k<n>` (keys), `__sway_v<n>` (values), `__sway_s<n>` (whether a
/// row sets a value) and `__sway_o` (a row's position), so they never shadow
/// the updated table's columns.
const ROWS: &str = "__sway_rows";

/// The rows' keys again, in `NOT EXISTS`, to find an earlier row that matches
/// the same row of the table (see `first_match_only`).
const EARLIER: &str = "__sway_e";

/// `base`, or `base` with `_` appended until it differs from the updated
/// table's name: a derived table named like the table would be rejected, and
/// inside a subquery it would hide the table's columns.
fn alias(base: &str, table: &str) -> String {
    let mut alias = base.to_string();
    while alias == table {
        alias.push('_');
    }
    alias
}

/// Build a bulk UPDATE: from one array parameter per column where each
/// column's values form one array, else with CASE WHEN per row.
pub fn build_bulk_update(
    ir: &QueryIR,
    bulk: &BulkUpdate,
    dialect: Dialect,
) -> Result<(String, Vec<Value>)> {
    if let Some(built) = build_bulk_update_unnest(ir, bulk, dialect)? {
        return Ok(built);
    }
    build_bulk_update_case(ir, bulk, dialect)
}

/// Bulk UPDATE joined to its rows as arrays, one parameter per column, so no
/// row count reaches PostgreSQL's 65,535 bind parameter limit:
///
/// ```sql
/// UPDATE "users" SET "name" = "__sway_rows"."__sway_v0"
/// FROM (SELECT unnest($1::BIGINT[]) AS "__sway_k0",
///              unnest($2::VARCHAR[]) AS "__sway_v0") AS "__sway_rows"
/// WHERE "users"."id" = "__sway_rows"."__sway_k0"
/// ```
///
/// Strings and JSON values cast to the column's type only where assigned
/// (see `unnest_value_column`), so a value of a key that matches no row is
/// never checked. A column that some rows leave out also gets a BOOLEAN
/// array of the rows that set it, and the others keep their value.
///
/// Rows whose keys PostgreSQL finds equal (`-0.0` and `0.0`, `1.0` and
/// `1.00`) merge into one: each column takes the first row that sets it, as
/// the first matching WHEN does in the CASE form. Where only PostgreSQL
/// knows which keys match the same row (see `keys_may_collide`), it picks
/// the first row itself (see `first_match_only`).
///
/// `None`, for the CASE form, when the rows do not all match on the same
/// columns, a key is NULL (matched with `IS NULL` per row), the client
/// cannot tell which keys PostgreSQL finds equal (see `canonical_key`), a
/// column's values do not form one array (see `pg_value_array`), or keys
/// may collide and rows set different columns.
fn build_bulk_update_unnest(
    ir: &QueryIR,
    bulk: &BulkUpdate,
    dialect: Dialect,
) -> Result<Option<(String, Vec<Value>)>> {
    let Some(first) = bulk.rows.first() else {
        return Ok(None);
    };
    let keys: BTreeSet<&String> = first.filters.keys().collect();
    if keys.is_empty() {
        return Ok(None);
    }
    let spec_of = |column: &str| {
        ir.column_types
            .as_ref()
            .and_then(|types| types.get(column))
            .unwrap_or(&ColumnTypeSpec::Unknown)
    };
    let db_type_of = |column: &str| {
        ir.column_db_types
            .as_ref()
            .and_then(|types| types.get(column))
            .map(String::as_str)
    };

    // Each key's bound values from its first row, and per column the first
    // value a row of that key sets.
    let mut positions: HashMap<String, usize> = HashMap::new();
    let mut rows: Vec<(Vec<Value>, BTreeMap<&String, &rmpv::Value>)> = Vec::new();
    for row in &bulk.rows {
        if row.filters.len() != keys.len() {
            return Ok(None);
        }
        let mut key = Vec::with_capacity(keys.len());
        let mut identity = Vec::with_capacity(keys.len());
        for column in &keys {
            let value = match row.filters.get(*column) {
                Some(value) if !value.is_nil() => bind_value(value, spec_of(column)),
                _ => return Ok(None),
            };
            let Some(canonical) = canonical_key(&value) else {
                return Ok(None);
            };
            identity.push(canonical);
            key.push(value);
        }
        let position = *positions.entry(format!("{identity:?}")).or_insert_with(|| {
            rows.push((key, BTreeMap::new()));
            rows.len() - 1
        });
        let merged = &mut rows[position].1;
        for (column, value) in &row.values {
            merged.entry(column).or_insert(value);
        }
    }
    let columns: BTreeSet<&String> = rows
        .iter()
        .flat_map(|(_, values)| values.keys().copied())
        .collect();
    if columns.is_empty() {
        return Ok(None);
    }

    let mut select = Query::select();
    let mut query = Query::update();
    query.table(TableIdent(ir.table.clone()));
    let rows_alias = alias(ROWS, &ir.table);
    let derived = |name: &str| Expr::col((Alias::new(rows_alias.as_str()), Alias::new(name)));
    // Reads of the updated table are qualified: a column of its own may be
    // named like one of the derived table's.
    let target = |column: &str| {
        Expr::col((
            TableIdent(ir.table.clone()),
            ColumnIdent(column.to_string()),
        ))
    };

    let mut key_arrays = Vec::with_capacity(keys.len());
    for (index, column) in keys.iter().enumerate() {
        let name = format!("__sway_k{index}");
        let values: Vec<Value> = rows.iter().map(|(key, _)| key[index].clone()).collect();
        let Some(array) = unnest_key_column(
            &mut select,
            &values,
            spec_of(column),
            db_type_of(column),
            &name,
        ) else {
            return Ok(None);
        };
        key_arrays.push(array);
        query.and_where(target(column).eq(derived(&name)));
    }
    if key_arrays
        .iter()
        .any(|(operand, cast)| keys_may_collide(operand, cast))
    {
        // Which row of several matching one table row PostgreSQL takes is
        // decided per row, not per column.
        if bulk
            .rows
            .iter()
            .any(|row| row.values.len() != columns.len())
        {
            return Ok(None);
        }
        let positions: Vec<Value> = (1_i64..)
            .take(rows.len())
            .map(|position| Value::BigInt(Some(position)))
            .collect();
        unnest_column(
            &mut select,
            &positions,
            &ColumnTypeSpec::BigInteger,
            None,
            "__sway_o",
        );
        query.and_where(first_match_only(
            key_arrays,
            keys.iter().map(|column| target(column)).collect(),
            derived("__sway_o"),
            &alias(EARLIER, &ir.table),
        ));
    }

    for (index, column) in columns.iter().enumerate() {
        let spec = spec_of(column);
        let mut values = Vec::with_capacity(rows.len());
        let mut set = Vec::with_capacity(rows.len());
        for (_, row) in &rows {
            let value = row.get(*column).copied();
            set.push(Value::Bool(Some(value.is_some())));
            values.push(bind_value(value.unwrap_or(&rmpv::Value::Nil), spec));
        }
        let name = format!("__sway_v{index}");
        let Some(assigned) = unnest_value_column(
            &mut select,
            &values,
            spec,
            db_type_of(column),
            &name,
            derived(&name),
        ) else {
            return Ok(None);
        };
        let value: SimpleExpr = if set.iter().all(|s| *s == Value::Bool(Some(true))) {
            assigned
        } else {
            let flag = format!("__sway_s{index}");
            unnest_column(&mut select, &set, &ColumnTypeSpec::Boolean, None, &flag);
            CaseStatement::new()
                .case(derived(&flag), assigned)
                .finally(target(column))
                .into()
        };
        query.value(ColumnIdent((*column).clone()), value);
    }

    query.from(TableRef::SubQuery(
        Box::new(select),
        Alias::new(rows_alias.as_str()).into_iden(),
    ));

    if let Some(filter_tree) = &ir.filter_tree {
        let expr = build_filter_node_with_scope(
            filter_tree,
            ColumnScope::qualified(&ir.table),
            ir.column_types.as_ref(),
            ir.column_db_types.as_ref(),
            None,
            dialect,
        )?;
        query.and_where(expr);
    }

    if crate::emits_returning(ir, dialect) {
        // `*` would also return the derived table's columns.
        let table = ir.table.replace('"', "\"\"");
        query.returning(ReturningClause::Exprs(vec![Expr::cust(format!(
            "\"{table}\".*"
        ))]));
    }

    let (sql, values) = match dialect {
        Dialect::Postgres => query.build(PostgresQueryBuilder),
    };
    Ok(Some((sql, values.0)))
}

/// A bound key value as PostgreSQL's equality sees it, so that rows merge
/// where their keys would match the same row: `-0.0` equals `0.0`, and
/// numeric equality ignores scale (`1.0` equals `1.00`). NaN needs nothing:
/// it prints as `NaN` whatever its bits, and PostgreSQL finds NaN equal to
/// NaN. Strings merge only when equal byte for byte, as every collation
/// finds them equal; a nondeterministic collation also finds others equal,
/// which `first_match_only` leaves to PostgreSQL.
///
/// `None` for JSON, whose jsonb equality is semantic. (A `db_type` with a
/// `COLLATE` never gets here: the array cast cannot name its type.)
fn canonical_key(value: &Value) -> Option<Value> {
    match value {
        Value::Double(Some(x)) if *x == 0.0 => Some(Value::Double(Some(0.0))),
        Value::Decimal(Some(d)) => Some(Value::Decimal(Some(d.normalize()))),
        Value::Json(_) => None,
        _ => Some(value.clone()),
    }
}

/// Whether distinct bound keys of one column may match the same row, which
/// only PostgreSQL can tell:
///
/// - Strings compared as text: under a nondeterministic collation, which
///   the client cannot see, `'A'` and `'a'` both match a row stored as `'A'`.
/// - Naive timestamps: a TIMESTAMPTZ column, which a naive value of an
///   aware field also binds against, converts them in the session's time
///   zone, where `2024-03-10 02:30` and `03:30` are one instant in
///   America/New_York.
fn keys_may_collide(operand: &Value, cast: &str) -> bool {
    match operand {
        Value::Array(ArrayType::String, _) => cast == "TEXT[]",
        Value::Array(ArrayType::ChronoDateTime, _) => true,
        _ => false,
    }
}

/// `NOT EXISTS` an earlier row whose keys match the same row of the table:
///
/// ```sql
/// NOT EXISTS (SELECT 1 FROM unnest($4::TEXT[]) WITH ORDINALITY
///                AS "__sway_e"("__sway_k0", "__sway_o")
///             WHERE "users"."id" = "__sway_e"."__sway_k0"
///               AND "__sway_e"."__sway_o" < "__sway_rows"."__sway_o")
/// ```
///
/// Where distinct keys match the same row (see `keys_may_collide`),
/// `UPDATE ... FROM` would take either. This keeps the first, as the first
/// matching WHEN does in the CASE form. It compares the keys with the
/// table's columns, as the join does, so the columns' own collations and
/// the session's time zone decide.
fn first_match_only(
    key_arrays: Vec<(Value, String)>,
    columns: Vec<SimpleExpr>,
    position: SimpleExpr,
    earlier: &str,
) -> SimpleExpr {
    let count = key_arrays.len();
    let arrays = key_arrays
        .iter()
        .enumerate()
        .map(|(index, (_, cast))| format!("${}::{cast}", index + 1))
        .collect::<Vec<_>>()
        .join(", ");
    let names = (0..count)
        .map(|index| format!("\"__sway_k{index}\""))
        .collect::<Vec<_>>()
        .join(", ");
    let matches = (0..count)
        .map(|index| format!("${} = \"{earlier}\".\"__sway_k{index}\"", count + index + 1))
        .collect::<Vec<_>>()
        .join(" AND ");
    let sql = format!(
        "NOT EXISTS (SELECT 1 FROM unnest({arrays}) WITH ORDINALITY \
         AS \"{earlier}\"({names}, \"__sway_o\") \
         WHERE {matches} AND \"{earlier}\".\"__sway_o\" < ${})",
        2 * count + 1
    );
    let exprs = key_arrays
        .into_iter()
        .map(|(operand, _)| Expr::val(operand))
        .chain(columns)
        .chain([position]);
    Expr::cust_with_exprs(sql, exprs)
}

/// Add `unnest($n::T[]) AS "<name>"` for one key column's values to the
/// derived table, typed as `pg_compare_array` types compared values: a row
/// matches a key as `col = $1` would match it. Returns the bound array and
/// its cast, or `None` when the values do not form one array.
fn unnest_key_column(
    select: &mut SelectStatement,
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
    name: &str,
) -> Option<(Value, String)> {
    let (operand, cast) = pg_compare_array(values, spec, db_type)?;
    select.expr_as(
        Expr::cust_with_values(format!("unnest($1::{cast})"), [operand.clone()]),
        Alias::new(name),
    );
    Some((operand, cast))
}

/// Add `unnest($n::T[]) AS "<name>"` for one column's values to the derived
/// table. `false` when the values do not form one array.
fn unnest_column(
    select: &mut SelectStatement,
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
    name: &str,
) -> bool {
    let Some(unnest) = unnest_expr(values, spec, db_type) else {
        return false;
    };
    select.expr_as(unnest, Alias::new(name));
    true
}

/// Add `unnest($n::T[]) AS "<name>"` for one column's values, where rows
/// that leave the column out hold NULL placeholders, and return the
/// expression `value`, the derived column, assigns. Strings and JSON bind as
/// `TEXT[]` / `JSON[]` and cast to the column's type where assigned: cast as
/// a whole array, every value would have to pass that type's checks, such
/// as a NOT NULL domain's, including placeholders and values of keys that
/// match no row. Lists bind as `TEXT[]` of array literals and cast to their
/// own array type where assigned (see `pg_list_literal_array`). Other values
/// bind as their own type.
///
/// `None` when the values do not form one array.
fn unnest_value_column(
    select: &mut SelectStatement,
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
    name: &str,
    value: SimpleExpr,
) -> Option<SimpleExpr> {
    let (operand, cast) = if let Some(array) = pg_value_array(values, spec, db_type) {
        array
    } else {
        let (operand, cast) = pg_list_literal_array(values, spec, db_type)?;
        (operand, format!("{cast}[]"))
    };
    let (bound, element) = match &operand {
        Value::Array(ArrayType::String, _) => ("TEXT[]", cast.strip_suffix("[]")),
        Value::Array(ArrayType::Json, _) => ("JSON[]", cast.strip_suffix("[]")),
        _ => (cast.as_str(), None),
    };
    let assigned = match element {
        Some(element) => Expr::cust_with_expr(format!("CAST($1 AS {element})"), value),
        None => value,
    };
    select.expr_as(
        Expr::cust_with_values(format!("unnest($1::{bound})"), [operand]),
        Alias::new(name),
    );
    Some(assigned)
}

/// `unnest($n::T[])` of one column's values, bound as one array parameter;
/// lists as `CAST(unnest($n::TEXT[]) AS T[])` of array literals (see
/// `pg_list_literal_array`). `None` when the values do not form one array
/// (see `pg_value_array`).
pub(super) fn unnest_expr(
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
) -> Option<SimpleExpr> {
    if let Some((operand, cast)) = pg_value_array(values, spec, db_type) {
        return Some(Expr::cust_with_values(
            format!("unnest($1::{cast})"),
            [operand],
        ));
    }
    let (operand, cast) = pg_list_literal_array(values, spec, db_type)?;
    Some(Expr::cust_with_values(
        format!("CAST(unnest($1::TEXT[]) AS {cast})"),
        [operand],
    ))
}

/// Build bulk UPDATE query using CASE WHEN statements.
///
/// Generates a single UPDATE with CASE WHEN expressions to update multiple rows
/// in one query. Each row has its own filter conditions and values.
///
/// Example output:
/// ```sql
/// UPDATE users SET name = CASE WHEN id = 1 THEN 'Alice'
///                               WHEN id = 2 THEN 'Bob'
///                               ELSE name END
///              WHERE id = ANY($5::BIGINT[])
/// ```
fn build_bulk_update_case(
    ir: &QueryIR,
    bulk: &BulkUpdate,
    dialect: Dialect,
) -> Result<(String, Vec<Value>)> {
    let table = TableIdent(ir.table.clone());
    let mut query = Query::update();
    query.table(table);

    let col_types = ir.column_types.as_ref();

    // Collect all columns that need updating across all rows
    let mut update_columns: BTreeSet<String> = BTreeSet::new();
    // Build WHERE conditions for each row (e.g., id = 1, id = 2)
    let mut row_conditions: Vec<Cond> = Vec::new();

    for row in &bulk.rows {
        for column in row.values.keys() {
            update_columns.insert(column.clone());
        }
        let cond = build_bulk_row_condition(row, col_types, dialect);
        row_conditions.push(cond);
    }

    if update_columns.is_empty() {
        return Err(QueryError::InvalidQuery(
            "bulk_update requires at least one column to update".into(),
        ));
    }

    // For each column, build a CASE WHEN expression:
    // CASE WHEN <row1_filter> THEN <row1_value>
    //      WHEN <row2_filter> THEN <row2_value>
    //      ELSE <current_column_value> END
    for column in update_columns {
        let mut case_stmt = CaseStatement::new();
        let spec = col_types
            .and_then(|ct| ct.get(&column))
            .unwrap_or(&ColumnTypeSpec::Unknown);
        for (row, cond) in bulk.rows.iter().zip(&row_conditions) {
            if let Some(value) = row.values.get(&column) {
                case_stmt = case_stmt.case(
                    cond.clone(),
                    typed_value_expr(bind_value(value, spec), spec, dialect),
                );
            }
        }
        // ELSE keeps current value for rows not matched by this column
        case_stmt = case_stmt.finally(Expr::col(ColumnIdent(column.clone())));
        query.value(ColumnIdent(column), case_stmt);
    }

    // WHERE clause: limit the update to the rows' keys. sea-query renders an
    // OR one nesting level per row, which overflows the stack on tens of
    // thousands of rows, so a single key column matches without nesting.
    if let Some(matches) =
        single_key_match(&bulk.rows, col_types, ir.column_db_types.as_ref(), dialect)
    {
        query.and_where(matches);
    } else {
        let mut filter_cond = Cond::any();
        for cond in &row_conditions {
            filter_cond = filter_cond.add(cond.clone());
        }
        query.cond_where(filter_cond);
    }

    if let Some(filter_tree) = &ir.filter_tree {
        let db_types = ir.column_db_types.as_ref();
        let expr = build_filter_node_with_scope(
            filter_tree,
            ColumnScope::unqualified(&ir.table),
            col_types,
            db_types,
            None,
            dialect,
        )?;
        query.and_where(expr);
    }

    if crate::emits_returning(ir, dialect) {
        query.returning_all();
    }

    let built = match dialect {
        Dialect::Postgres => query.build(PostgresQueryBuilder),
    };

    Ok((built.0, built.1 .0))
}

/// The rows' keys matched with the operator the CASE branches use, when
/// every row filters on the same single column and no key is NULL.
///
/// `IN` would not do: PostgreSQL resolves `key IN ($1, $2)` with one type
/// common to the column and the list, so on a CHAR column two text keys
/// compare as CHAR, ignoring trailing spaces, while each WHEN's `key = $n`
/// compares as text. A row the WHERE selects that no WHEN matches would
/// still be updated, counted and fire its triggers.
///
/// `key = ANY($1::T[])` resolves the same operator as `key = $n` (see
/// `pg_compare_array`). Keys that do not form one array, and JSON keys,
/// whose jsonb equality an array of them may not keep, match with a flat
/// OR of the WHEN conditions themselves.
fn single_key_match(
    rows: &[BulkUpdateRow],
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    db_types: Option<&HashMap<String, String>>,
    dialect: Dialect,
) -> Option<SimpleExpr> {
    let first = rows.first()?;
    if first.filters.len() != 1 {
        return None;
    }
    let key = first.filters.keys().next()?;
    let spec = col_types
        .and_then(|ct| ct.get(key))
        .unwrap_or(&ColumnTypeSpec::Unknown);
    let values = rows
        .iter()
        .map(|row| match row.filters.get(key) {
            Some(value) if row.filters.len() == 1 && !value.is_nil() => {
                Some(bind_value(value, spec))
            }
            _ => None,
        })
        .collect::<Option<Vec<_>>>()?;
    let column: SimpleExpr = Expr::col(ColumnIdent(key.clone()));
    let db_type = db_types
        .and_then(|types| types.get(key))
        .map(String::as_str);
    let array = match spec {
        ColumnTypeSpec::Json | ColumnTypeSpec::JsonBinary => None,
        _ => pg_compare_array(&values, spec, db_type),
    };
    if let Some((operand, cast)) = array {
        return Some(Expr::cust_with_exprs(
            format!("($1 = ANY($2::{cast}))"),
            [column, SimpleExpr::Value(operand)],
        ));
    }
    let placeholders = (2..values.len() + 2)
        .map(|index| format!("$1 = ${index}"))
        .collect::<Vec<_>>()
        .join(" OR ");
    Some(Expr::cust_with_exprs(
        format!("({placeholders})"),
        std::iter::once(column).chain(
            values
                .into_iter()
                .map(|value| typed_value_expr(value, spec, dialect)),
        ),
    ))
}

/// Build AND condition from a row's filters (e.g., `id = 1 AND tenant = 'a'`).
fn build_bulk_row_condition(
    row: &BulkUpdateRow,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    dialect: Dialect,
) -> Cond {
    let mut cond = Cond::all();
    for (column, value) in &row.filters {
        cond = cond.add(build_match_expression(column, value, col_types, dialect));
    }
    cond
}

/// Build a single column match expression, handling NULL with IS NULL.
fn build_match_expression(
    column: &str,
    value: &rmpv::Value,
    col_types: Option<&HashMap<String, ColumnTypeSpec>>,
    dialect: Dialect,
) -> SimpleExpr {
    if value.is_nil() {
        Expr::col(ColumnIdent(column.to_string())).is_null()
    } else {
        let spec = col_types
            .and_then(|ct| ct.get(column))
            .unwrap_or(&ColumnTypeSpec::Unknown);
        Expr::col(ColumnIdent(column.to_string())).eq(typed_value_expr(
            bind_value(value, spec),
            spec,
            dialect,
        ))
    }
}
