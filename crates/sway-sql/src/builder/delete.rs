//! DELETE query building

use sea_query::{PostgresQueryBuilder, Query, Value};
use sway_codec::QueryIR;

use super::select::mutation_filter;
use crate::error::Result;
use crate::utils::TableIdent;
use crate::Dialect;

/// Build DELETE query from QueryIR
pub fn build_delete(ir: &QueryIR, dialect: Dialect) -> Result<(String, Vec<Value>)> {
    let table = TableIdent(ir.table.clone());
    let mut query = Query::delete();
    query.from_table(table);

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
