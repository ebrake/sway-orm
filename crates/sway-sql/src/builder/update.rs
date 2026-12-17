//! UPDATE query building

use sea_query::{PostgresQueryBuilder, Query, Value};
use sway_codec::QueryIR;

use super::select::mutation_filter;
use crate::error::Result;
use crate::utils::{assignment_expr, ColumnIdent, ExprTypes, TableIdent};
use crate::Dialect;

/// Build UPDATE query from QueryIR
pub fn build_update(ir: &QueryIR, dialect: Dialect) -> Result<(String, Vec<Value>)> {
    // Check for bulk update first
    if let Some(bulk) = &ir.bulk_update {
        return super::bulk::build_bulk_update(ir, bulk, dialect);
    }

    let table = TableIdent(ir.table.clone());
    let mut query = Query::update();
    query.table(table);

    if let Some(values) = &ir.values {
        for (col, val) in values {
            query.value(
                ColumnIdent(col.clone()),
                assignment_expr(val, col, ExprTypes::of(ir), dialect)?,
            );
        }
    }

    if let Some(expr) = mutation_filter(ir, dialect)? {
        query.and_where(expr);
    }

    if crate::emits_returning(ir, dialect) {
        query.returning_all();
    }

    let (sql, values) = match dialect {
        Dialect::Postgres => query.build(PostgresQueryBuilder),
    };

    Ok((sql, values.0))
}
