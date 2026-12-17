//! SQL generation for `IN` filters: one array parameter for the whole list
//! where the column's values form a PostgreSQL array, and one parameter per
//! value otherwise.

use std::collections::HashMap;

use sea_query::{ArrayType, Value};
use sway_codec::{ColumnTypeSpec, Filter, FilterNode, QueryIR};
use sway_sql::{build_sql, Dialect};

fn s(v: &str) -> rmpv::Value {
    rmpv::Value::String(v.into())
}

fn ints(values: impl IntoIterator<Item = i64>) -> rmpv::Value {
    rmpv::Value::Array(values.into_iter().map(rmpv::Value::from).collect())
}

fn build_in(
    value: rmpv::Value,
    spec: ColumnTypeSpec,
    db_type: Option<&str>,
) -> (String, Vec<Value>) {
    let ir = QueryIR {
        table: "posts".into(),
        cols: Some(vec!["id".into()]),
        column_types: Some(HashMap::from([("col".into(), spec)])),
        column_db_types: db_type.map(|db_type| HashMap::from([("col".into(), db_type.into())])),
        filter_tree: Some(FilterNode::Condition(Filter {
            field: "col".into(),
            operator: "IN".into(),
            value,
            column: None,
            escape: None,
            not_null: false,
        })),
        ..Default::default()
    };
    build_sql(&ir, Dialect::Postgres).unwrap()
}

fn assert_any(sql: &str, cast: &str) {
    assert!(
        sql.ends_with(&format!(r#"WHERE ("col" = ANY($1::{cast}))"#)),
        "{sql}"
    );
}

#[test]
fn integers_bind_as_one_bigint_array() {
    let (sql, params) = build_in(ints([1, 2, 3]), ColumnTypeSpec::BigInteger, None);
    assert_any(&sql, "BIGINT[]");
    assert_eq!(
        params,
        [Value::Array(
            ArrayType::BigInt,
            Some(Box::new(vec![
                Value::BigInt(Some(1)),
                Value::BigInt(Some(2)),
                Value::BigInt(Some(3)),
            ]))
        )]
    );
}

#[test]
fn integers_keep_bigint_under_a_narrower_override() {
    // A value beyond INTEGER must match nothing, not fail an INTEGER[] cast.
    let (sql, params) = build_in(
        ints([1, 1 << 31]),
        ColumnTypeSpec::BigInteger,
        Some("INTEGER"),
    );
    assert_any(&sql, "BIGINT[]");
    assert_eq!(params.len(), 1);
}

#[test]
fn a_list_past_the_bind_parameter_limit_is_one_parameter() {
    let (sql, params) = build_in(ints(0..70_000), ColumnTypeSpec::BigInteger, None);
    assert_any(&sql, "BIGINT[]");
    assert_eq!(params.len(), 1);
}

#[test]
fn strings_bind_as_text() {
    // Psycopg sends a string as text, so `col = $1` compares as text; the
    // list must too, whatever the column's own type (case-insensitive
    // CITEXT, a domain's CHECK, CHAR's padding).
    let words = || rmpv::Value::Array(vec![s("a"), s("b")]);
    let text = || ColumnTypeSpec::Text;
    let string = || ColumnTypeSpec::String { length: Some(5) };
    let cases = [
        (text(), None, "TEXT[]"),
        (string(), None, "TEXT[]"),
        (text(), Some("citext"), "TEXT[]"),
        (string(), Some("VARCHAR(50)"), "TEXT[]"),
        (string(), Some("CHAR(3)"), "TEXT[]"),
        (text(), Some("short_code"), "TEXT[]"),
        (
            ColumnTypeSpec::Enum {
                name: "post_status_enum".into(),
                values: vec![],
            },
            None,
            r#""post_status_enum"[]"#,
        ),
    ];
    for (spec, db_type, cast) in cases {
        let (sql, params) = build_in(words(), spec, db_type);
        assert_any(&sql, cast);
        assert_eq!(params.len(), 1);
    }
}

#[test]
fn typed_values_keep_their_own_type() {
    let uuid = "6ba7b810-9dad-11d1-80b4-00c04fd430c8";
    let decimal = ColumnTypeSpec::Decimal {
        precision: Some(10),
        scale: Some(2),
    };
    let cases = [
        (
            rmpv::Value::Array(vec![s(uuid)]),
            ColumnTypeSpec::Uuid,
            "UUID[]",
        ),
        (
            rmpv::Value::Array(vec![s("2024-01-02")]),
            ColumnTypeSpec::Date,
            "DATE[]",
        ),
        (
            rmpv::Value::Array(vec![s("2024-01-02T03:04:05+00:00")]),
            ColumnTypeSpec::DateTimeUtc,
            "TIMESTAMPTZ[]",
        ),
        (rmpv::Value::Array(vec![s("1.50")]), decimal, "NUMERIC[]"),
        (
            rmpv::Value::Array(vec![true.into()]),
            ColumnTypeSpec::Boolean,
            "BOOLEAN[]",
        ),
        (
            rmpv::Value::Array(vec![rmpv::Value::F64(1.5)]),
            ColumnTypeSpec::Double,
            "DOUBLE PRECISION[]",
        ),
    ];
    for (value, spec, cast) in cases {
        let (sql, params) = build_in(value, spec, None);
        assert_any(&sql, cast);
        assert_eq!(params.len(), 1);
    }
}

#[test]
fn null_elements_stay_in_the_array() {
    let value = rmpv::Value::Array(vec![1.into(), rmpv::Value::Nil]);
    let (sql, params) = build_in(value, ColumnTypeSpec::BigInteger, None);
    assert_any(&sql, "BIGINT[]");
    assert_eq!(
        params,
        [Value::Array(
            ArrayType::BigInt,
            Some(Box::new(vec![Value::BigInt(Some(1)), Value::BigInt(None)]))
        )]
    );

    let (sql, _) = build_in(
        rmpv::Value::Array(vec![rmpv::Value::Nil]),
        ColumnTypeSpec::Text,
        None,
    );
    assert_any(&sql, "TEXT[]");
}

#[test]
fn an_empty_list_keeps_its_constant_false() {
    // sea-query renders an empty IN as the comparison 1 = 2.
    let (sql, params) = build_in(ints([]), ColumnTypeSpec::BigInteger, None);
    assert!(sql.ends_with("WHERE $1 = $2"), "{sql}");
    assert_eq!(params.len(), 2);
}

#[test]
fn lists_without_one_array_type_expand() {
    let decimal = ColumnTypeSpec::Decimal {
        precision: None,
        scale: None,
    };
    let cases = [
        // No column type to cast to.
        (ints([1, 2]), ColumnTypeSpec::Unknown),
        // JSON values have no array form here.
        (ints([1, 2]), ColumnTypeSpec::JsonBinary),
        // An integer beyond 64 bits binds as a string beside the others.
        (
            rmpv::Value::Array(vec![1.into(), rmpv::Value::from(1_u64 << 63)]),
            ColumnTypeSpec::BigInteger,
        ),
        // An integer and a decimal bind as different kinds.
        (rmpv::Value::Array(vec![1.into(), s("1.5")]), decimal),
    ];
    for (value, spec) in cases {
        let (sql, params) = build_in(value, spec.clone(), None);
        assert!(
            sql.ends_with(r#"WHERE "col" IN ($1, $2)"#),
            "{spec:?}: {sql}"
        );
        assert_eq!(params.len(), 2);
    }
}
