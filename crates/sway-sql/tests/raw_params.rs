//! Raw SQL parameters: a `param_types` entry binds a list as one typed
//! PostgreSQL array and a dict as JSON; a parameter without one binds by its
//! msgpack type, as before.

use sea_query::{ArrayType, Value};
use sway_codec::{ColumnTypeSpec, Operation, QueryIR};
use sway_sql::{build_sql, Dialect, QueryError};
use uuid::Uuid;

const UUID_A: &str = "550e8400-e29b-41d4-a716-446655440000";
const UUID_B: &str = "6ba7b810-9dad-11d1-80b4-00c04fd430c8";

fn s(v: &str) -> rmpv::Value {
    rmpv::Value::String(v.into())
}

fn list(values: Vec<rmpv::Value>) -> rmpv::Value {
    rmpv::Value::Array(values)
}

fn array_of(item: ColumnTypeSpec) -> ColumnTypeSpec {
    ColumnTypeSpec::Array {
        item: Box::new(item),
    }
}

fn raw(
    params: Vec<rmpv::Value>,
    param_types: Option<Vec<Option<ColumnTypeSpec>>>,
) -> Result<Vec<Value>, QueryError> {
    let ir = QueryIR {
        op: Operation::Raw,
        sql: Some("SELECT $1".into()),
        params: Some(params),
        param_types,
        ..Default::default()
    };
    build_sql(&ir, Dialect::Postgres).map(|(_, values)| values)
}

fn bind_one(value: rmpv::Value, spec: Option<ColumnTypeSpec>) -> Result<Value, QueryError> {
    raw(vec![value], Some(vec![spec])).map(|mut values| values.remove(0))
}

fn array(arr_type: ArrayType, values: Vec<Value>) -> Value {
    Value::Array(arr_type, Some(Box::new(values)))
}

#[test]
fn params_without_types_bind_by_msgpack_type() {
    let values = raw(
        vec![rmpv::Value::from(7), s("x"), list(vec![1.into(), 2.into()])],
        None,
    )
    .unwrap();
    assert_eq!(
        values,
        [
            Value::BigInt(Some(7)),
            Value::String(Some("x".into())),
            Value::String(Some("[1, 2]".into())),
        ]
    );
}

#[test]
fn a_missing_entry_binds_that_param_by_msgpack_type() {
    let values = raw(
        vec![s("x"), list(vec![1.into()])],
        Some(vec![None, Some(array_of(ColumnTypeSpec::BigInteger))]),
    )
    .unwrap();
    assert_eq!(
        values,
        [
            Value::String(Some("x".into())),
            array(ArrayType::BigInt, vec![Value::BigInt(Some(1))]),
        ]
    );
}

#[test]
fn integer_list_binds_as_bigint_array() {
    let value = bind_one(
        list(vec![1.into(), 2.into()]),
        Some(array_of(ColumnTypeSpec::BigInteger)),
    )
    .unwrap();
    assert_eq!(
        value,
        array(
            ArrayType::BigInt,
            vec![Value::BigInt(Some(1)), Value::BigInt(Some(2))]
        )
    );
}

#[test]
fn uuid_list_binds_as_uuid_array() {
    let value = bind_one(
        list(vec![s(UUID_A), s(UUID_B)]),
        Some(array_of(ColumnTypeSpec::Uuid)),
    )
    .unwrap();
    assert_eq!(
        value,
        array(
            ArrayType::Uuid,
            vec![
                Value::Uuid(Some(Uuid::parse_str(UUID_A).unwrap())),
                Value::Uuid(Some(Uuid::parse_str(UUID_B).unwrap())),
            ]
        )
    );
}

#[test]
fn text_list_keeps_datetime_like_strings_and_nulls() {
    let value = bind_one(
        list(vec![s("2024-01-01T00:00:00+00:00"), rmpv::Value::Nil]),
        Some(array_of(ColumnTypeSpec::Text)),
    )
    .unwrap();
    assert_eq!(
        value,
        array(
            ArrayType::String,
            vec![
                Value::String(Some("2024-01-01T00:00:00+00:00".into())),
                Value::String(None),
            ]
        )
    );
}

#[test]
fn empty_list_binds_as_empty_array() {
    let value = bind_one(list(vec![]), Some(array_of(ColumnTypeSpec::Text))).unwrap();
    assert_eq!(value, array(ArrayType::String, vec![]));
}

#[test]
fn integers_in_a_double_list_bind_as_doubles() {
    let value = bind_one(
        list(vec![1.into(), rmpv::Value::F64(2.5)]),
        Some(array_of(ColumnTypeSpec::Double)),
    )
    .unwrap();
    assert_eq!(
        value,
        array(
            ArrayType::Double,
            vec![Value::Double(Some(1.0)), Value::Double(Some(2.5))]
        )
    );
}

#[test]
fn aware_datetime_list_binds_as_timestamptz_array() {
    let value = bind_one(
        list(vec![s("2024-01-01T12:00:00+02:00")]),
        Some(array_of(ColumnTypeSpec::DateTimeUtc)),
    )
    .unwrap();
    assert!(
        matches!(&value, Value::Array(ArrayType::ChronoDateTimeUtc, Some(items))
            if matches!(items.as_slice(), [Value::ChronoDateTimeUtc(Some(dt))]
                if dt.to_rfc3339() == "2024-01-01T10:00:00+00:00")),
        "{value:?}"
    );
}

#[test]
fn dict_and_mixed_list_bind_as_json() {
    let dict = rmpv::Value::Map(vec![(s("a"), rmpv::Value::Nil)]);
    let mixed = list(vec![1.into(), s("a"), rmpv::Value::Nil]);
    let values = raw(
        vec![dict, mixed],
        Some(vec![
            Some(ColumnTypeSpec::JsonBinary),
            Some(ColumnTypeSpec::JsonBinary),
        ]),
    )
    .unwrap();
    let json: Vec<String> = values
        .iter()
        .map(|value| match value {
            Value::Json(Some(json)) => json.to_string(),
            other => panic!("expected JSON, got {other:?}"),
        })
        .collect();
    assert_eq!(json, [r#"{"a":null}"#, r#"[1,"a",null]"#]);
}

#[test]
fn list_element_of_another_type_is_an_error() {
    let err = bind_one(
        list(vec![s(UUID_A), s("not-a-uuid")]),
        Some(array_of(ColumnTypeSpec::Uuid)),
    )
    .unwrap_err();
    assert!(
        matches!(&err, QueryError::InvalidQuery(message)
            if message.starts_with("Raw SQL parameter $1:") && message.contains("does not match")),
        "{err:?}"
    );
}

#[test]
fn value_without_a_json_form_is_an_error() {
    let err = bind_one(
        list(vec![rmpv::Value::F64(f64::NAN), s("a")]),
        Some(ColumnTypeSpec::JsonBinary),
    )
    .unwrap_err();
    assert!(
        matches!(&err, QueryError::InvalidQuery(message)
            if message.starts_with("Raw SQL parameter $1:") && message.contains("no JSON form")),
        "{err:?}"
    );
}

#[test]
fn param_types_must_match_params() {
    let err = raw(vec![1.into(), 2.into()], Some(vec![None])).unwrap_err();
    assert!(
        matches!(&err, QueryError::InvalidQuery(message)
            if message == "Raw query has 2 params but 1 param_types"),
        "{err:?}"
    );

    let ir = QueryIR {
        op: Operation::Raw,
        sql: Some("SELECT $1".into()),
        params: Some(vec![1.into()]),
        param_types: Some(vec![None, None]),
        ..Default::default()
    };
    assert!(ir.validate().is_err());
}

#[test]
fn decimal_list_never_rounds() {
    let exact = format!("0.{}", "1".repeat(28));
    let value = bind_one(
        list(vec![s(&exact)]),
        Some(array_of(ColumnTypeSpec::Decimal {
            precision: None,
            scale: None,
        })),
    )
    .unwrap();
    assert!(
        matches!(&value, Value::Array(ArrayType::Decimal, Some(items))
            if matches!(items.as_slice(), [Value::Decimal(Some(d))] if d.to_string() == exact)),
        "{value:?}"
    );

    let too_long = format!("0.{}", "1".repeat(29));
    let err = bind_one(
        list(vec![s(&too_long)]),
        Some(array_of(ColumnTypeSpec::Decimal {
            precision: None,
            scale: None,
        })),
    )
    .unwrap_err();
    assert!(
        matches!(&err, QueryError::InvalidQuery(message)
            if message.contains("no exact form")),
        "{err:?}"
    );
}

fn decimal_array() -> ColumnTypeSpec {
    array_of(ColumnTypeSpec::Decimal {
        precision: None,
        scale: None,
    })
}

/// Each element of a bound decimal array as text, `NULL` for a null one.
fn decimal_texts(value: &Value) -> Vec<String> {
    match value {
        Value::Array(ArrayType::Decimal, Some(items)) => items
            .iter()
            .map(|item| match item {
                Value::Decimal(Some(decimal)) => decimal.to_string(),
                Value::Decimal(None) => "NULL".into(),
                other => panic!("expected a decimal, got {other:?}"),
            })
            .collect(),
        other => panic!("expected a decimal array, got {other:?}"),
    }
}

#[test]
fn decimal_list_binds_the_exact_value() {
    // `from_scientific` rounds the mantissa to 28 places before applying
    // the exponent, which would bind 0.
    let value = bind_one(
        list(vec![s("0.00000000000000000000000000001e28"), s("1E+28")]),
        Some(decimal_array()),
    )
    .unwrap();
    assert_eq!(
        decimal_texts(&value),
        ["0.1", "10000000000000000000000000000"]
    );
}

#[test]
fn decimal_list_keeps_the_written_scale() {
    let value = bind_one(
        list(vec![
            s("1.00E-7"),
            s("0E-9"),
            s("1.50"),
            s("2E+3"),
            rmpv::Value::Nil,
            7.into(),
        ]),
        Some(decimal_array()),
    )
    .unwrap();
    assert_eq!(
        decimal_texts(&value),
        ["0.000000100", "0.000000000", "1.50", "2000", "NULL", "7"]
    );
}

#[test]
fn decimal_list_element_of_another_type_is_still_an_error() {
    let err = bind_one(
        list(vec![s("1.5"), rmpv::Value::F64(2.5)]),
        Some(decimal_array()),
    )
    .unwrap_err();
    assert!(
        matches!(&err, QueryError::InvalidQuery(message) if message.contains("does not match")),
        "{err:?}"
    );
}

/// Python's `isoformat()` writes an offset with seconds (zones before
/// standard time) as `±HH:MM:SS[.ffffff]`, which RFC 3339 lacks.
#[test]
fn offsets_with_seconds_bind_as_timestamptz() {
    let value = bind_one(
        list(vec![
            s("2024-01-01T12:00:00+00:09:21"),
            s("2024-01-01T12:00:00.000001-04:56:02.000005"),
        ]),
        Some(array_of(ColumnTypeSpec::DateTimeUtc)),
    )
    .unwrap();
    let Value::Array(ArrayType::ChronoDateTimeUtc, Some(items)) = &value else {
        panic!("expected a timestamptz array, got {value:?}");
    };
    let stamps: Vec<String> = items
        .iter()
        .map(|item| match item {
            Value::ChronoDateTimeUtc(Some(dt)) => dt.to_rfc3339(),
            other => panic!("expected a timestamptz, got {other:?}"),
        })
        .collect();
    assert_eq!(
        stamps,
        [
            "2024-01-01T11:50:39+00:00",
            "2024-01-01T16:56:02.000006+00:00"
        ]
    );

    let scalars = raw(vec![s("2024-01-01T12:00:00+00:09:21")], None).unwrap();
    assert!(
        matches!(scalars.as_slice(), [Value::ChronoDateTimeUtc(Some(dt))]
            if dt.to_rfc3339() == "2024-01-01T11:50:39+00:00"),
        "{scalars:?}"
    );
}

#[test]
fn strings_that_only_end_like_an_offset_stay_text() {
    let texts = [
        UUID_A,
        "",
        "x",
        "+00:09:2",
        "+00:09:21",
        "name-12:34:56",
        "日本+00:09:21",
        "x日+00:09:2",
        "ééééé-04:56:02.000005",
    ];
    let values = raw(texts.iter().map(|text| s(text)).collect(), None).unwrap();
    assert_eq!(values, texts.map(|text| Value::String(Some(text.into()))));
}

fn map(pairs: Vec<(rmpv::Value, rmpv::Value)>) -> rmpv::Value {
    rmpv::Value::Map(pairs)
}

fn json_error(value: rmpv::Value) -> String {
    match bind_one(value, Some(ColumnTypeSpec::JsonBinary)) {
        Err(QueryError::InvalidQuery(message)) => {
            assert!(message.starts_with("Raw SQL parameter $1:"), "{message}");
            message
        }
        other => panic!("expected an error, got {other:?}"),
    }
}

#[test]
fn dict_keys_that_repeat_as_json_text_are_an_error() {
    let message = json_error(map(vec![(1.into(), s("a")), (s("1"), s("b"))]));
    assert!(message.contains("repeats key '1'"), "{message}");

    let nested = list(vec![
        map(vec![(s("x"), 1.into())]),
        map(vec![(true.into(), 1.into()), (s("true"), 2.into())]),
    ]);
    let message = json_error(nested);
    assert!(message.contains("repeats key 'true'"), "{message}");
}

#[test]
fn dict_keys_without_json_text_are_an_error() {
    for (key, named) in [
        (rmpv::Value::Nil, "dict key None"),
        (rmpv::Value::F64(1.5), "dict key 1.5"),
        (rmpv::Value::Binary(b"k".to_vec()), "has no JSON form"),
        (list(vec![1.into()]), "has no JSON form"),
    ] {
        let message = json_error(list(vec![map(vec![(key, 1.into())])]));
        assert!(message.contains(named), "{message}");
    }
}

#[test]
fn int_and_bool_dict_keys_take_their_json_dumps_text() {
    let value = bind_one(
        map(vec![
            (1.into(), s("a")),
            ((-2).into(), s("b")),
            (true.into(), s("c")),
            (
                false.into(),
                map(vec![(3.into(), list(vec![false.into()]))]),
            ),
        ]),
        Some(ColumnTypeSpec::JsonBinary),
    )
    .unwrap();
    assert_eq!(
        value,
        Value::Json(Some(Box::new(serde_json::json!({
            "1": "a",
            "-2": "b",
            "true": "c",
            "false": {"3": [false]},
        }))))
    );
}

#[test]
fn values_without_a_json_form_name_the_reason() {
    for (value, reason) in [
        (rmpv::Value::F64(f64::NAN), "NaN has no JSON form"),
        (
            rmpv::Value::F64(f64::NEG_INFINITY),
            "infinity has no JSON form",
        ),
        (
            rmpv::Value::Ext(1, vec![0]),
            "extension type has no JSON form",
        ),
    ] {
        let message = json_error(list(vec![s("a"), map(vec![(s("k"), value)])]));
        assert!(message.contains(reason), "{message}");
    }
}
