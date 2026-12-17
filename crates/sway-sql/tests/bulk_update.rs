//! SQL generation for bulk UPDATE: rows joined as `unnest` arrays, one
//! parameter per column, and the CASE WHEN form for rows that cannot be.

use std::collections::HashMap;

use sea_query::{ArrayType, Value};
use sway_codec::{
    BulkUpdate, BulkUpdateRow, ColumnTypeSpec, Filter, FilterNode, Operation, QueryIR,
};
use sway_sql::{build_sql, Dialect};

fn row(id: rmpv::Value, values: &[(&str, rmpv::Value)]) -> BulkUpdateRow {
    BulkUpdateRow {
        filters: HashMap::from([("id".to_string(), id)]),
        values: values
            .iter()
            .map(|(column, value)| ((*column).to_string(), value.clone()))
            .collect(),
    }
}

fn name(value: &str) -> (&'static str, rmpv::Value) {
    ("name", rmpv::Value::String(value.into()))
}

fn ir(rows: Vec<BulkUpdateRow>, name_spec: ColumnTypeSpec) -> QueryIR {
    QueryIR {
        op: Operation::Update,
        table: "users".into(),
        column_types: Some(HashMap::from([
            ("id".into(), ColumnTypeSpec::BigInteger),
            ("name".into(), name_spec),
            ("visits".into(), ColumnTypeSpec::BigInteger),
        ])),
        bulk_update: Some(BulkUpdate { rows }),
        ..Default::default()
    }
}

fn varchar() -> ColumnTypeSpec {
    ColumnTypeSpec::String { length: Some(100) }
}

/// A list of lists: no one-dimensional array form, so the CASE WHEN form.
fn nested_list() -> ColumnTypeSpec {
    ColumnTypeSpec::Array {
        item: Box::new(ColumnTypeSpec::Array {
            item: Box::new(ColumnTypeSpec::BigInteger),
        }),
    }
}

#[test]
fn rows_join_as_one_array_per_column() {
    let rows = vec![row(1.into(), &[name("a")]), row(2.into(), &[name("b")])];
    let (sql, params) = build_sql(&ir(rows, varchar()), Dialect::Postgres).unwrap();
    assert_eq!(
        sql,
        r#"UPDATE "users" SET "name" = CAST("__sway_rows"."__sway_v0" AS VARCHAR) FROM (SELECT unnest($1::BIGINT[]) AS "__sway_k0", unnest($2::TEXT[]) AS "__sway_v0") AS "__sway_rows" WHERE "users"."id" = "__sway_rows"."__sway_k0""#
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
    let rows = (0..70_000)
        .map(|id| row(id.into(), &[name("x"), ("visits", id.into())]))
        .collect();
    let (_, params) = build_sql(&ir(rows, varchar()), Dialect::Postgres).unwrap();
    assert_eq!(params.len(), 3);
}

#[test]
fn a_column_some_rows_leave_out_keeps_its_value_there() {
    let rows = vec![
        row(1.into(), &[name("a"), ("visits", 5.into())]),
        row(2.into(), &[name("b")]),
    ];
    let (sql, params) = build_sql(&ir(rows, varchar()), Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#""visits" = (CASE WHEN ("__sway_rows"."__sway_s1") THEN "__sway_rows"."__sway_v1" ELSE "users"."visits" END)"#),
        "{sql}"
    );
    assert!(
        sql.contains(r#"unnest($4::BOOLEAN[]) AS "__sway_s1""#),
        "{sql}"
    );
    assert_eq!(
        params[2],
        Value::Array(
            ArrayType::BigInt,
            Some(Box::new(vec![Value::BigInt(Some(5)), Value::BigInt(None)]))
        )
    );
    assert_eq!(
        params[3],
        Value::Array(
            ArrayType::Bool,
            Some(Box::new(vec![
                Value::Bool(Some(true)),
                Value::Bool(Some(false))
            ]))
        )
    );
}

#[test]
fn the_first_row_of_a_key_wins() {
    let rows = vec![
        row(1.into(), &[name("first")]),
        row(2.into(), &[name("other")]),
        row(1.into(), &[name("second")]),
    ];
    let (_, params) = build_sql(&ir(rows, varchar()), Dialect::Postgres).unwrap();
    assert_eq!(
        params[1],
        Value::Array(
            ArrayType::String,
            Some(Box::new(vec![
                Value::String(Some("first".into())),
                Value::String(Some("other".into()))
            ]))
        )
    );
}

#[test]
fn enum_values_cast_to_the_enum_array() {
    let spec = ColumnTypeSpec::Enum {
        name: "user_status".into(),
        values: vec![],
    };
    let (sql, _) = build_sql(
        &ir(vec![row(1.into(), &[name("active")])], spec),
        Dialect::Postgres,
    )
    .unwrap();
    assert!(
        sql.contains(r#"unnest($2::TEXT[]) AS "__sway_v0""#),
        "{sql}"
    );
    assert!(
        sql.contains(r#""name" = CAST("__sway_rows"."__sway_v0" AS "user_status")"#),
        "{sql}"
    );
}

#[test]
fn string_keys_compare_as_text_and_values_take_the_column_type() {
    // A key matches a row as `col = $1` would: psycopg binds a string as
    // text, so a CITEXT key compares case-sensitively. Values are written,
    // so they take the column's type where assigned.
    let key = |v: &str| rmpv::Value::String(v.into());
    let rows = vec![row(key("a"), &[name("x")]), row(key("b"), &[name("y")])];
    let mut ir = ir(rows, ColumnTypeSpec::Text);
    if let Some(types) = ir.column_types.as_mut() {
        types.insert("id".into(), ColumnTypeSpec::Text);
    }
    ir.column_db_types = Some(HashMap::from([
        ("id".into(), "CITEXT".into()),
        ("name".into(), "CITEXT".into()),
    ]));
    let (sql, _) = build_sql(&ir, Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#"unnest($1::TEXT[]) AS "__sway_k0""#),
        "{sql}"
    );
    assert!(
        sql.contains(r#"unnest($3::TEXT[]) AS "__sway_v0""#),
        "{sql}"
    );
    assert!(
        sql.contains(r#""name" = CAST("__sway_rows"."__sway_v0" AS CITEXT)"#),
        "{sql}"
    );
}

#[test]
fn returning_returns_only_the_updated_table() {
    let mut query = ir(vec![row(1.into(), &[name("a")])], varchar());
    query.returning = Some(true);
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.ends_with(r#"RETURNING "users".*"#), "{sql}");
}

#[test]
fn rows_without_one_array_per_column_use_case_when() {
    let cases = [
        // No column type to cast the values to.
        (vec![row(1.into(), &[name("a")])], ColumnTypeSpec::Unknown),
        // Lists of lists have no one-dimensional array form.
        (
            vec![row(
                1.into(),
                &[(
                    "name",
                    rmpv::Value::Array(vec![rmpv::Value::Array(vec![1.into()])]),
                )],
            )],
            nested_list(),
        ),
        // A NULL key matches with IS NULL.
        (vec![row(rmpv::Value::Nil, &[name("a")])], varchar()),
        // Values of different kinds.
        (
            vec![
                row(1.into(), &[name("a")]),
                row(2.into(), &[("name", 3.into())]),
            ],
            varchar(),
        ),
    ];
    for (rows, spec) in cases {
        let (sql, _) = build_sql(&ir(rows, spec.clone()), Dialect::Postgres).unwrap();
        assert!(sql.contains("CASE WHEN"), "{spec:?}: {sql}");
        assert!(!sql.contains("unnest"), "{spec:?}: {sql}");
    }
}

fn with_key(mut query: QueryIR, spec: ColumnTypeSpec, db_type: Option<&str>) -> QueryIR {
    if let Some(types) = query.column_types.as_mut() {
        types.insert("id".into(), spec);
    }
    if let Some(db_type) = db_type {
        query
            .column_db_types
            .get_or_insert_with(HashMap::new)
            .insert("id".into(), db_type.into());
    }
    query
}

fn strings(values: &[&str]) -> Value {
    Value::Array(
        ArrayType::String,
        Some(Box::new(
            values
                .iter()
                .map(|v| Value::String(Some((*v).into())))
                .collect(),
        )),
    )
}

#[test]
fn rows_of_one_key_merge_per_column() {
    // Each column takes the first row of the key that sets it, as the first
    // matching WHEN does in the CASE form.
    let rows = vec![
        row(1.into(), &[name("Ada")]),
        row(1.into(), &[("visits", 5.into())]),
        row(1.into(), &[name("x"), ("visits", 9.into())]),
    ];
    let (sql, params) = build_sql(&ir(rows, varchar()), Dialect::Postgres).unwrap();
    assert!(!sql.contains("__sway_s"), "{sql}");
    assert_eq!(
        params,
        [
            Value::Array(
                ArrayType::BigInt,
                Some(Box::new(vec![Value::BigInt(Some(1))]))
            ),
            strings(&["Ada"]),
            Value::Array(
                ArrayType::BigInt,
                Some(Box::new(vec![Value::BigInt(Some(5))]))
            ),
        ]
    );
}

#[test]
fn keys_equal_in_postgres_merge() {
    let cases = [
        (
            ColumnTypeSpec::Double,
            rmpv::Value::F64(-0.0),
            rmpv::Value::F64(0.0),
        ),
        (
            ColumnTypeSpec::Decimal {
                precision: None,
                scale: None,
            },
            rmpv::Value::String("1.0".into()),
            rmpv::Value::String("1.00".into()),
        ),
    ];
    for (spec, a, b) in cases {
        let rows = vec![row(a, &[name("first")]), row(b, &[name("second")])];
        let query = with_key(ir(rows, varchar()), spec.clone(), None);
        let (_, params) = build_sql(&query, Dialect::Postgres).unwrap();
        let Value::Array(_, Some(keys)) = &params[0] else {
            panic!("{spec:?}: {params:?}");
        };
        assert_eq!(keys.len(), 1, "{spec:?}: {params:?}");
        assert_eq!(params[1], strings(&["first"]), "{spec:?}");
    }
}

#[test]
fn keys_the_arrays_cannot_bind_use_case_when() {
    let cases = [
        // jsonb equality is semantic.
        (
            ColumnTypeSpec::JsonBinary,
            None,
            rmpv::Value::Map(vec![("a".into(), 1.into())]),
        ),
        // The array cast cannot name a type with a collation.
        (
            ColumnTypeSpec::Text,
            Some(r#"TEXT COLLATE "und-ci""#),
            rmpv::Value::String("a".into()),
        ),
    ];
    for (spec, db_type, key) in cases {
        let query = with_key(ir(vec![row(key, &[name("a")])], varchar()), spec, db_type);
        let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
        assert!(sql.contains("CASE WHEN"), "{db_type:?}: {sql}");
        assert!(!sql.contains("unnest"), "{db_type:?}: {sql}");
    }
}

#[test]
fn string_keys_keep_only_the_first_row_matching_a_table_row() {
    // A collation the client cannot see may find "A" and "a" equal, so
    // PostgreSQL drops a row when an earlier one matches the same table row.
    let key = |v: &str| rmpv::Value::String(v.into());
    let rows = vec![row(key("a"), &[name("x")]), row(key("A"), &[name("y")])];
    let query = with_key(ir(rows, varchar()), ColumnTypeSpec::Text, None);
    let (sql, params) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#"unnest($2::BIGINT[]) AS "__sway_o""#),
        "{sql}"
    );
    assert!(
        sql.contains(
            r#"NOT EXISTS (SELECT 1 FROM unnest($4::TEXT[]) WITH ORDINALITY AS "__sway_e"("__sway_k0", "__sway_o") WHERE "users"."id" = "__sway_e"."__sway_k0" AND "__sway_e"."__sway_o" < "__sway_rows"."__sway_o")"#
        ),
        "{sql}"
    );
    assert_eq!(params[0], strings(&["a", "A"]));
    assert_eq!(params[3], strings(&["a", "A"]));
}

#[test]
fn naive_timestamp_keys_keep_only_the_first_row_matching_a_table_row() {
    // Against TIMESTAMPTZ, PostgreSQL converts naive keys in the session's
    // time zone: 02:30 and 03:30 on 2024-03-10 are one instant in New York.
    let key = |v: &str| rmpv::Value::String(v.into());
    let rows = vec![
        row(key("2024-03-10T02:30:00"), &[name("x")]),
        row(key("2024-03-10T03:30:00"), &[name("y")]),
    ];
    let query = with_key(ir(rows, varchar()), ColumnTypeSpec::DateTimeUtc, None);
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#"unnest($1::TIMESTAMP[]) AS "__sway_k0""#),
        "{sql}"
    );
    assert!(
        sql.contains(r"NOT EXISTS (SELECT 1 FROM unnest($4::TIMESTAMP[]) WITH ORDINALITY"),
        "{sql}"
    );
}

#[test]
fn keys_other_than_strings_need_no_first_row_check() {
    let enum_spec = ColumnTypeSpec::Enum {
        name: "user_status".into(),
        values: vec![],
    };
    let cases = [
        (ColumnTypeSpec::BigInteger, rmpv::Value::from(1)),
        (enum_spec, rmpv::Value::String("active".into())),
        // Aware timestamps are instants whatever the session's time zone.
        (
            ColumnTypeSpec::DateTimeUtc,
            rmpv::Value::String("2024-03-10T02:30:00+00:00".into()),
        ),
    ];
    for (spec, key) in cases {
        let query = with_key(
            ir(vec![row(key, &[name("a")])], varchar()),
            spec.clone(),
            None,
        );
        let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
        assert!(sql.contains("unnest"), "{spec:?}: {sql}");
        assert!(!sql.contains("__sway_o"), "{spec:?}: {sql}");
        assert!(!sql.contains("NOT EXISTS"), "{spec:?}: {sql}");
    }
}

#[test]
fn string_keys_of_rows_that_set_different_columns_use_case_when() {
    // PostgreSQL picks one row per table row, but the CASE form takes each
    // column from the first row that sets it.
    let key = |v: &str| rmpv::Value::String(v.into());
    let rows = vec![
        row(key("a"), &[name("x")]),
        row(key("b"), &[("visits", 1.into())]),
    ];
    let query = with_key(ir(rows, varchar()), ColumnTypeSpec::Text, None);
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.contains("CASE WHEN"), "{sql}");
    assert!(!sql.contains("unnest"), "{sql}");
}

#[test]
fn a_column_some_rows_leave_out_casts_strings_where_assigned() {
    // Cast as one array, the NULL placeholder of row 2 would fail a NOT NULL
    // domain's check before its flag kept the stored value.
    let rows = vec![
        row(1.into(), &[name("a"), ("visits", 1.into())]),
        row(2.into(), &[("visits", 2.into())]),
    ];
    let mut query = ir(rows, ColumnTypeSpec::Text);
    query.column_db_types = Some(HashMap::from([("name".into(), "nonempty_text".into())]));
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#"unnest($2::TEXT[]) AS "__sway_v0""#),
        "{sql}"
    );
    assert!(
        sql.contains(
            r#"THEN CAST("__sway_rows"."__sway_v0" AS nonempty_text) ELSE "users"."name" END"#
        ),
        "{sql}"
    );

    // Set in every row, the values still cast only where assigned: a value
    // of a key that matches no row is never checked.
    let mut query = ir(vec![row(1.into(), &[name("a")])], ColumnTypeSpec::Text);
    query.column_db_types = Some(HashMap::from([("name".into(), "nonempty_text".into())]));
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.contains(r"unnest($2::TEXT[])"), "{sql}");
    assert!(
        sql.contains(r#""name" = CAST("__sway_rows"."__sway_v0" AS nonempty_text)"#),
        "{sql}"
    );
}

#[test]
fn derived_tables_are_not_named_like_the_updated_table() {
    let key = |v: &str| rmpv::Value::String(v.into());
    for table in ["__sway_rows", "__sway_e"] {
        let mut query = with_key(
            ir(vec![row(key("a"), &[name("x")])], varchar()),
            ColumnTypeSpec::Text,
            None,
        );
        query.table = table.into();
        let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
        let rows = if table == "__sway_rows" {
            "__sway_rows_"
        } else {
            "__sway_rows"
        };
        let earlier = if table == "__sway_e" {
            "__sway_e_"
        } else {
            "__sway_e"
        };
        assert!(sql.contains(&format!(r#") AS "{rows}" WHERE"#)), "{sql}");
        assert!(
            sql.contains(&format!(r#"WITH ORDINALITY AS "{earlier}"("#)),
            "{sql}"
        );
        assert!(
            sql.contains(&format!(r#""{table}"."id" = "{rows}"."__sway_k0""#)),
            "{sql}"
        );
    }
}

#[test]
fn reads_of_the_updated_table_are_qualified() {
    // A column of the updated table named like a derived table column.
    let mut query = ir(
        vec![BulkUpdateRow {
            filters: HashMap::from([("__sway_k0".to_string(), 1.into())]),
            values: HashMap::from([("visits".to_string(), 2.into())]),
        }],
        varchar(),
    );
    if let Some(types) = query.column_types.as_mut() {
        types.insert("__sway_k0".into(), ColumnTypeSpec::BigInteger);
    }
    query.filter_tree = Some(FilterNode::Condition(Filter {
        field: "name".into(),
        operator: "=".into(),
        value: "a".into(),
        column: None,
        escape: None,
        not_null: false,
    }));
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#""users"."__sway_k0" = "__sway_rows"."__sway_k0""#),
        "{sql}"
    );
    assert!(sql.contains(r#""users"."name" = "#), "{sql}");
}

#[test]
fn case_form_matches_keys_with_one_array() {
    // sea-query nests an OR one level per row; this many rows overflowed
    // the stack before the keys became one array.
    let rows = (0..100_000)
        .map(|id| {
            row(
                id.into(),
                &[(
                    "name",
                    rmpv::Value::Array(vec![rmpv::Value::Array(vec![id.into()])]),
                )],
            )
        })
        .collect();
    let (sql, params) = build_sql(&ir(rows, nested_list()), Dialect::Postgres).unwrap();
    assert!(
        sql.contains(r#"WHERE ("id" = ANY($200001::BIGINT[]))"#),
        "{}",
        &sql[sql.len() - 200..]
    );
    assert!(!sql.contains(" IN "));
    assert_eq!(params.len(), 200_001);
}

#[test]
fn case_form_string_keys_match_as_each_when_does() {
    // IN would compare two text keys with a CHAR column as CHAR, ignoring
    // trailing spaces, while each WHEN compares as text.
    let grid = |n: i64| rmpv::Value::Array(vec![rmpv::Value::Array(vec![n.into()])]);
    let rows = vec![
        row("ab ".into(), &[("grid", grid(1))]),
        row("cd".into(), &[("grid", grid(2))]),
    ];
    let mut query = with_key(ir(rows, varchar()), varchar(), Some("CHAR(3)"));
    if let Some(types) = query.column_types.as_mut() {
        types.insert("grid".into(), nested_list());
    }
    let (sql, params) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.contains(r#"WHERE ("id" = ANY($5::TEXT[]))"#), "{sql}");
    assert_eq!(params[4], strings(&["ab ", "cd"]));
}

#[test]
fn case_form_keys_without_one_array_match_with_a_flat_or() {
    // A COLLATE in db_type cannot name the array type, and jsonb equality is
    // semantic: the WHERE repeats each WHEN's condition, without nesting.
    let cases = [
        (
            ColumnTypeSpec::Text,
            Some(r#"TEXT COLLATE "und-ci""#),
            (0..100_000)
                .map(|id: i64| rmpv::Value::String(id.to_string().into()))
                .collect::<Vec<_>>(),
        ),
        (
            ColumnTypeSpec::JsonBinary,
            None,
            vec![
                rmpv::Value::Map(vec![("a".into(), 1.into())]),
                rmpv::Value::Map(vec![("b".into(), 2.into())]),
            ],
        ),
    ];
    for (spec, db_type, keys) in cases {
        let count = keys.len();
        let rows = keys.into_iter().map(|key| row(key, &[name("a")])).collect();
        let query = with_key(ir(rows, varchar()), spec, db_type);
        let (sql, params) = build_sql(&query, Dialect::Postgres).unwrap();
        let where_clause = &sql[sql.find("WHERE").unwrap()..];
        assert!(
            where_clause.starts_with(r#"WHERE ("id" = $"#),
            "{db_type:?}"
        );
        assert_eq!(
            where_clause.matches(" OR ").count(),
            count - 1,
            "{db_type:?}"
        );
        assert!(!where_clause.contains(" IN "), "{db_type:?}");
        assert_eq!(params.len(), 3 * count, "{db_type:?}");
    }
}

#[test]
fn list_values_bind_as_array_literals_cast_where_assigned() {
    let list = |values: Vec<rmpv::Value>| rmpv::Value::Array(values);
    let cases = [
        (
            ColumnTypeSpec::BigInteger,
            list(vec![1.into(), rmpv::Value::Nil, (-2).into()]),
            "BIGINT[]",
            r#"{"1",NULL,"-2"}"#,
        ),
        (
            ColumnTypeSpec::Double,
            list(vec![
                f64::NAN.into(),
                f64::INFINITY.into(),
                f64::NEG_INFINITY.into(),
                0.1.into(),
                (-0.0).into(),
            ]),
            "DOUBLE PRECISION[]",
            r#"{"NaN","Infinity","-Infinity","0.1","-0"}"#,
        ),
        (
            ColumnTypeSpec::Blob,
            list(vec![rmpv::Value::Binary(vec![0, 255])]),
            "BYTEA[]",
            r#"{"\\x00ff"}"#,
        ),
        (
            ColumnTypeSpec::Boolean,
            list(vec![true.into(), false.into()]),
            "BOOLEAN[]",
            r#"{"t","f"}"#,
        ),
        (
            ColumnTypeSpec::JsonBinary,
            list(vec![
                rmpv::Value::Map(vec![("a".into(), 1.into())]),
                "text".into(),
            ]),
            "JSONB[]",
            r#"{"{\"a\":1}","\"text\""}"#,
        ),
        (
            ColumnTypeSpec::Enum {
                name: "app.status".into(),
                values: vec!["draft".into()],
            },
            list(vec![rmpv::Value::String("draft".into())]),
            r#""app"."status"[]"#,
            r#"{"draft"}"#,
        ),
    ];
    for (item, value, cast, literal) in cases {
        let spec = ColumnTypeSpec::Array {
            item: Box::new(item),
        };
        let rows = vec![row(1.into(), &[("name", value)])];
        let (sql, params) = build_sql(&ir(rows, spec), Dialect::Postgres).unwrap();
        assert!(
            sql.contains(&format!(
                r#"SET "name" = CAST("__sway_rows"."__sway_v0" AS {cast})"#
            )),
            "{sql}"
        );
        assert!(sql.contains("unnest($2::TEXT[])"), "{sql}");
        assert_eq!(params[1], strings(&[literal]), "{cast}");
    }
}

#[test]
fn json_list_assignment_matches_the_column_type_when_some_rows_leave_it_out() {
    let spec = ColumnTypeSpec::Array {
        item: Box::new(ColumnTypeSpec::JsonBinary),
    };
    let items = rmpv::Value::Array(vec![rmpv::Value::Map(vec![("a".into(), 1.into())])]);
    let rows = vec![row(1.into(), &[("name", items)]), row(2.into(), &[])];
    let mut query = ir(rows, spec);
    for (db_type, cast) in [
        (None, "JSONB[]"),
        (Some("JSONB[]"), "JSONB[]"),
        (Some("JSON[]"), "JSON[]"),
    ] {
        query.column_db_types = db_type.map(|ty| HashMap::from([("name".into(), ty.into())]));
        let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
        assert!(
            sql.contains(&format!(
                r#""name" = (CASE WHEN ("__sway_rows"."__sway_s0") THEN CAST("__sway_rows"."__sway_v0" AS {cast}) ELSE "users"."name" END)"#
            )),
            "{sql}"
        );
        assert!(
            sql.contains(r#"unnest($2::TEXT[]) AS "__sway_v0""#),
            "{sql}"
        );
        assert!(
            sql.contains(r#"unnest($3::BOOLEAN[]) AS "__sway_s0""#),
            "{sql}"
        );
    }
}

#[test]
fn offset_times_in_a_time_list_fall_back_to_case_when() {
    let spec = ColumnTypeSpec::Array {
        item: Box::new(ColumnTypeSpec::Time),
    };
    let clocks = |clock: &str| rmpv::Value::Array(vec![clock.into()]);
    let rows = vec![
        row(1.into(), &[("name", clocks("08:00:00"))]),
        row(2.into(), &[("name", clocks("08:00:00+05:00"))]),
    ];
    let mut query = ir(rows, spec);
    query.column_db_types = Some(HashMap::from([("name".into(), "TIMETZ[]".into())]));
    let (sql, _) = build_sql(&query, Dialect::Postgres).unwrap();
    assert!(sql.contains(r#"SET "name" = (CASE WHEN"#), "{sql}");
    assert!(!sql.contains("unnest"), "{sql}");
}
