//! SQL for negated filters (`exclude()`, `~Q`). A negation keeps the rows
//! for which its condition is unknown. Conditions that are never NULL keep a
//! plain `NOT`; the others stay index-friendly where their NULLs come only
//! from their column.

use std::collections::HashMap;

use sway_codec::{
    Aggregate, AggregateOp, ColumnTypeSpec, Filter, FilterNode, JoinColumn, JoinSpec, QueryIR,
};
use sway_sql::{build_sql, Dialect};

fn s(v: &str) -> rmpv::Value {
    rmpv::Value::String(v.into())
}

fn leaf(column: &str, operator: &str, value: rmpv::Value, not_null: bool) -> FilterNode {
    FilterNode::Condition(Filter {
        field: column.into(),
        operator: operator.into(),
        value,
        column: None,
        escape: None,
        not_null,
    })
}

/// `status = 'banned'` on a nullable column.
fn status() -> FilterNode {
    leaf("status", "=", s("banned"), false)
}

/// `score > 10` on a nullable column.
fn score() -> FilterNode {
    leaf("score", ">", 10.into(), false)
}

/// `created < 100` on a NOT NULL column.
fn created() -> FilterNode {
    leaf("created", "<", 100.into(), true)
}

/// `id IN (1, 2)` on the primary key.
fn id_in() -> FilterNode {
    leaf(
        "id",
        "IN",
        rmpv::Value::Array(vec![1.into(), 2.into()]),
        true,
    )
}

fn not(node: FilterNode) -> FilterNode {
    FilterNode::Not {
        condition: Box::new(node),
    }
}

fn and(nodes: Vec<FilterNode>) -> FilterNode {
    FilterNode::And { conditions: nodes }
}

fn or(nodes: Vec<FilterNode>) -> FilterNode {
    FilterNode::Or { conditions: nodes }
}

fn ir(filter: FilterNode) -> QueryIR {
    QueryIR {
        table: "events".into(),
        cols: Some(vec!["id".into()]),
        column_types: Some(HashMap::from([
            ("status".into(), ColumnTypeSpec::Text),
            ("score".into(), ColumnTypeSpec::BigInteger),
            ("created".into(), ColumnTypeSpec::BigInteger),
            ("id".into(), ColumnTypeSpec::BigInteger),
            ("payload".into(), ColumnTypeSpec::JsonBinary),
            (
                "tags".into(),
                ColumnTypeSpec::Array {
                    item: Box::new(ColumnTypeSpec::Text),
                },
            ),
        ])),
        filter_tree: Some(filter),
        ..Default::default()
    }
}

fn where_clause(filter: FilterNode) -> String {
    let (sql, _) = build_sql(&ir(filter), Dialect::Postgres).unwrap();
    sql.split_once(" WHERE ")
        .expect("WHERE clause")
        .1
        .to_owned()
}

#[test]
fn not_null_columns_keep_a_plain_not() {
    assert_eq!(where_clause(not(created())), r#"NOT "created" < $1"#);
    assert_eq!(
        where_clause(not(and(vec![created(), id_in()]))),
        r#"NOT ("created" < $1 AND (("id" = ANY($2::BIGINT[]))))"#
    );
    assert_eq!(
        where_clause(not(not(created()))),
        r#"NOT (NOT "created" < $1)"#
    );
    assert_eq!(
        where_clause(not(leaf("status", "IS NULL", rmpv::Value::Nil, false))),
        r#"NOT "status" IS NULL"#
    );
}

#[test]
fn nullable_columns_keep_rows_where_the_column_is_null() {
    assert_eq!(
        where_clause(not(status())),
        r#"(NOT "status" = $1) OR "status" IS NULL"#
    );
    assert_eq!(
        where_clause(not(and(vec![status(), score()]))),
        r#"(NOT "status" = $1) OR "status" IS NULL OR ((NOT "score" > $2) OR "score" IS NULL)"#
    );
    assert_eq!(
        where_clause(not(or(vec![status(), created()]))),
        r#"((NOT "status" = $1) OR "status" IS NULL) AND (NOT "created" < $2)"#
    );
}

#[test]
fn a_negated_negation_is_the_condition_itself() {
    // ~~a excludes a's NULL rows, as ~a is TRUE or FALSE.
    assert_eq!(where_clause(not(not(status()))), r#""status" = $1"#);
    // ~(a & ~b): a not TRUE, or b TRUE.
    assert_eq!(
        where_clause(not(and(vec![status(), not(score())]))),
        r#"(NOT "status" = $1) OR "status" IS NULL OR "score" > $2"#
    );
}

#[test]
fn conditions_null_for_other_reasons_use_is_not_true() {
    // A NULL bound, as `range=(None, x)` sends.
    let open_range = leaf(
        "created",
        "BETWEEN",
        rmpv::Value::Array(vec![rmpv::Value::Nil, 5.into()]),
        true,
    );
    assert_eq!(
        where_clause(not(open_range)),
        r#"(("created" BETWEEN $1 AND $2) IS NOT TRUE)"#
    );
    // A JSON document can hold a JSON null.
    let json = leaf("payload", "=", s("x"), true);
    assert!(where_clause(not(json)).ends_with("IS NOT TRUE)"));
    assert!(where_clause(not(leaf(
        "tags",
        "ARRAY_OVERLAP",
        rmpv::Value::Array(vec![s("x")]),
        true
    )))
    .ends_with("IS NOT TRUE)"));
}

#[test]
fn joined_columns_check_null_even_when_not_null() {
    let mut query = ir(not(FilterNode::Condition(Filter {
        field: "name".into(),
        operator: "=".into(),
        value: s("Ann"),
        column: Some("author.name".into()),
        escape: None,
        not_null: true,
    })));
    query.joins = Some(vec![JoinSpec {
        path: "author".into(),
        alias: "author".into(),
        parent: None,
        table: "authors".into(),
        source_column: "author_id".into(),
        target_column: "id".into(),
        target_default_collation: false,
        result_prefix: "author".into(),
        columns: vec![JoinColumn {
            field: "name".into(),
            column: "name".into(),
        }],
        pk_column: None,
    }]);
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(
        sql.ends_with(r#"WHERE (NOT "author"."name" = $1) OR "author"."name" IS NULL"#),
        "{sql}"
    );
}

#[test]
fn having_aggregates_use_is_not_true() {
    let mut query = ir(not(leaf("total", ">", 5.into(), true)));
    let filter = query.filter_tree.take();
    query.having = filter;
    query.group_by = Some(vec!["status".into()]);
    query.aggregates = Some(vec![Aggregate {
        op: AggregateOp::Sum,
        field: Some("score".into()),
        alias: Some("total".into()),
        distinct: None,
    }]);
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.ends_with("> $1) IS NOT TRUE)"), "{sql}");
}
