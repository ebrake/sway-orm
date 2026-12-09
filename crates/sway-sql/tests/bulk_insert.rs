//! SQL generation for bulk INSERT: rows as `unnest` arrays, one parameter
//! per column, and the VALUES form for rows that cannot be.

use std::collections::HashMap;

use sea_query::{ArrayType, Value};
use sway_codec::{ColumnTypeSpec, ConflictAction, OnConflict, Operation, QueryIR};
use sway_sql::{build_sql, Dialect};

type Row = HashMap<String, rmpv::Value>;

fn row(id: i64, name: &str) -> Row {
    HashMap::from([
        ("id".to_string(), id.into()),
        ("name".to_string(), rmpv::Value::String(name.into())),
    ])
}

fn ir(rows: Vec<Row>) -> QueryIR {
    QueryIR {
        op: Operation::Insert,
        table: "users".into(),
        column_types: Some(HashMap::from([
            ("id".into(), ColumnTypeSpec::BigInteger),
            ("name".into(), ColumnTypeSpec::String { length: Some(100) }),
            (
                "tags".into(),
                ColumnTypeSpec::Array {
                    item: Box::new(ColumnTypeSpec::Text),
                },
            ),
            (
                "grid".into(),
                ColumnTypeSpec::Array {
                    item: Box::new(ColumnTypeSpec::Array {
                        item: Box::new(ColumnTypeSpec::BigInteger),
                    }),
                },
            ),
            (
                "status".into(),
                ColumnTypeSpec::Enum {
                    name: "post_status_enum".into(),
                    values: vec!["draft".into(), "published".into()],
                },
            ),
        ])),
        bulk_values: Some(rows),
        pk_column: Some("id".into()),
        ..Default::default()
    }
}

#[test]
fn rows_bind_as_one_array_per_column() {
    let (sql, params) = build_sql(&ir(vec![row(1, "a"), row(2, "b")]), Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        r#"INSERT INTO "users" ("id", "name") SELECT unnest($1::BIGINT[]), unnest($2::VARCHAR[]) RETURNING "id""#
    );
    assert_eq!(
        params,
        [
            Value::Array(
                ArrayType::BigInt,
                Some(Box::new(vec![
                    Value::BigInt(Some(1)),
                    Value::BigInt(Some(2))
                ]))
            ),
            Value::Array(
                ArrayType::String,
                Some(Box::new(vec![
                    Value::String(Some("a".into())),
                    Value::String(Some("b".into()))
                ]))
            ),
        ]
    );
}

#[test]
fn rows_past_the_bind_parameter_limit_bind_one_parameter_per_column() {
    let rows = (0..70_000).map(|id| row(id, "x")).collect();
    let (_, params) = build_sql(&ir(rows), Dialect::Postgres).unwrap();
    assert_eq!(params.len(), 2);
}

#[test]
fn enum_values_cast_to_the_enum_array() {
    let rows = vec![
        HashMap::from([("status".to_string(), "draft".into())]),
        HashMap::from([("status".to_string(), rmpv::Value::Nil)]),
    ];
    let (sql, _) = build_sql(&ir(rows), Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        r#"INSERT INTO "users" ("status") SELECT unnest($1::"post_status_enum"[]) RETURNING "id""#
    );
}

#[test]
fn string_values_cast_to_a_db_type_override() {
    let mut ir = ir(vec![row(1, "a")]);
    ir.column_db_types = Some(HashMap::from([("name".into(), "CITEXT".into())]));
    let (sql, _) = build_sql(&ir, Dialect::Postgres).unwrap();
    assert!(sql.contains("unnest($2::CITEXT[])"), "{sql}");
}

#[test]
fn conflict_update_follows_the_arrays() {
    let mut ir = ir(vec![row(1, "a"), row(2, "b")]);
    ir.on_conflict = Some(OnConflict {
        columns: vec!["id".into()],
        action: ConflictAction::Update,
        update_columns: Some(vec!["name".into()]),
        update_values: Some(HashMap::from([("visits".into(), 0.into())])),
        inserted_alias: None,
    });
    let (sql, params) = build_sql(&ir, Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        concat!(
            r#"INSERT INTO "users" AS "__sway_target" ("id", "name") "#,
            r#"SELECT unnest($1::BIGINT[]), unnest($2::VARCHAR[]) "#,
            r#"ON CONFLICT ("id") DO UPDATE SET "name" = "excluded"."name", "visits" = $3 "#,
            r#"RETURNING "id""#,
        )
    );
    assert_eq!(params.len(), 3);
}

#[test]
fn a_column_some_rows_leave_out_takes_values_for_its_default() {
    let rows = vec![row(1, "a"), HashMap::from([("id".to_string(), 2.into())])];
    let (sql, _) = build_sql(&ir(rows), Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        r#"INSERT INTO "users" ("id", "name") VALUES ($1, $2), ($3, DEFAULT) RETURNING "id""#
    );
}

#[test]
fn values_that_cannot_form_one_array_take_values() {
    // A list of lists: arrays of arrays are not one-dimensional.
    let grid = |id: i64| {
        HashMap::from([
            ("id".to_string(), id.into()),
            (
                "grid".to_string(),
                rmpv::Value::Array(vec![rmpv::Value::Array(vec![id.into()])]),
            ),
        ])
    };
    // A column without a type, or with only a binding hint.
    let untyped = |id: i64| {
        HashMap::from([
            ("id".to_string(), id.into()),
            ("note".to_string(), rmpv::Value::String("n".into())),
        ])
    };
    // Values that bound as different kinds.
    let mixed = vec![
        row(1, "a"),
        HashMap::from([
            ("id".to_string(), rmpv::Value::String("2".into())),
            ("name".to_string(), rmpv::Value::String("b".into())),
        ]),
    ];
    // An expression.
    let expression = vec![HashMap::from([
        ("id".to_string(), 1.into()),
        (
            "name".to_string(),
            rmpv::Value::Map(vec![(
                rmpv::Value::String("__expr__".into()),
                rmpv::Value::Map(vec![
                    (
                        rmpv::Value::String("type".into()),
                        rmpv::Value::String("value".into()),
                    ),
                    (
                        rmpv::Value::String("value".into()),
                        rmpv::Value::String("a".into()),
                    ),
                ]),
            )]),
        ),
    ])];
    let mut hinted = ir(vec![untyped(1), untyped(2)]);
    hinted.bind_types = Some(HashMap::from([(
        "note".into(),
        ColumnTypeSpec::Decimal {
            precision: None,
            scale: None,
        },
    )]));

    for ir in [
        ir(vec![grid(1), grid(2)]),
        ir(vec![untyped(1), untyped(2)]),
        hinted,
        ir(mixed),
        ir(expression),
    ] {
        let (sql, _) = build_sql(&ir, Dialect::Postgres).unwrap();
        assert!(sql.contains(" VALUES ("), "{sql}");
        assert!(!sql.contains("unnest"), "{sql}");
    }
}

#[test]
fn list_values_bind_as_array_literals() {
    let tags = |id: i64, tags: rmpv::Value| {
        HashMap::from([("id".to_string(), id.into()), ("tags".to_string(), tags)])
    };
    let text = |s: &str| rmpv::Value::String(s.into());
    let rows = vec![
        tags(
            1,
            rmpv::Value::Array(vec![text(r#"a"b\c"#), text("NULL"), rmpv::Value::Nil]),
        ),
        tags(2, rmpv::Value::Array(vec![])),
        tags(3, rmpv::Value::Nil),
    ];
    let (sql, params) = build_sql(&ir(rows), Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        r#"INSERT INTO "users" ("id", "tags") SELECT unnest($1::BIGINT[]), CAST(unnest($2::TEXT[]) AS TEXT[]) RETURNING "id""#
    );
    assert_eq!(
        params[1],
        Value::Array(
            ArrayType::String,
            Some(Box::new(vec![
                Value::String(Some(r#"{"a\"b\\c","NULL",NULL}"#.into())),
                Value::String(Some("{}".into())),
                Value::String(None),
            ]))
        )
    );
}

#[test]
fn json_list_values_cast_to_the_column_array_type() {
    let mut values = row(1, "a");
    values.insert(
        "items".into(),
        rmpv::Value::Array(vec![rmpv::Value::Map(vec![("a".into(), 1.into())])]),
    );
    let mut query = ir(vec![values]);
    query.column_types.as_mut().unwrap().insert(
        "items".into(),
        ColumnTypeSpec::Array {
            item: Box::new(ColumnTypeSpec::JsonBinary),
        },
    );
    for (db_type, cast) in [
        (None, "JSONB[]"),
        (Some("JSONB[]"), "JSONB[]"),
        (Some(" json[] "), "JSON[]"),
    ] {
        query.column_db_types = db_type.map(|ty| HashMap::from([("items".into(), ty.into())]));
        let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
        assert_eq!(
            sql,
            format!(
                r#"INSERT INTO "users" ("id", "items", "name") SELECT unnest($1::BIGINT[]), CAST(unnest($2::TEXT[]) AS {cast}), unnest($3::VARCHAR[]) RETURNING "id""#
            )
        );
    }
}

#[test]
fn offset_times_in_a_time_list_fall_back_to_values() {
    let values = |id: i64, clock: &str| {
        HashMap::from([
            ("id".into(), id.into()),
            ("clocks".into(), rmpv::Value::Array(vec![clock.into()])),
        ])
    };
    let mut query = ir(vec![values(1, "08:00:00"), values(2, "08:00:00+05:00")]);
    query.column_types.as_mut().unwrap().insert(
        "clocks".into(),
        ColumnTypeSpec::Array {
            item: Box::new(ColumnTypeSpec::Time),
        },
    );
    query.column_db_types = Some(HashMap::from([("clocks".into(), "TIMETZ[]".into())]));
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.contains(" VALUES ("), "{sql}");
    assert!(!sql.contains("unnest"), "{sql}");
}
