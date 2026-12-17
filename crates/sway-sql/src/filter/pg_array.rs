//! PostgreSQL array types of columns with an array `db_type` override: the
//! type a filter value is cast to (`INTEGER[]` where the spec alone would say
//! `BIGINT[]`), and which values it can hold.

use sea_query::{ArrayType, Value};
use sway_codec::ColumnTypeSpec;

use crate::error::{QueryError, Result};
use crate::spec_sql::canonical_type;
use crate::utils::bind::{mismatched_array_element, postgres_enum_cast_type};
use crate::Dialect;

/// PostgreSQL array type of a column whose `db_type` is an array override,
/// for casting values to it. Size and precision modifiers are dropped
/// (`VARCHAR(5)[]` casts to `VARCHAR[]`) so the cast can neither truncate
/// nor round a value into a match.
///
/// The override is spliced into the SQL text. It comes from the model
/// definition, never from query input, and `pg_array_base` only passes
/// plain type names; an override it cannot read is an error rather than an
/// uncast value, which would fail later as a confusing "operator does not
/// exist".
pub(super) fn pg_array_type(db_type: &str) -> Result<String> {
    let db_type = db_type.trim();
    let base = pg_array_base(db_type).ok_or_else(|| {
        QueryError::UnsupportedOperation(format!(
            "db_type '{db_type}' is not a one-dimensional array of a plain type, \
             such as INTEGER[] or VARCHAR(50)[]"
        ))
    })?;
    if base.eq_ignore_ascii_case("JSON") {
        // json has no equality operator, so json[] values cannot compare.
        return Err(QueryError::UnsupportedOperation(
            "json[] columns have no equality operator; use jsonb[]".into(),
        ));
    }
    Ok(format!("{base}[]"))
}

/// PostgreSQL array type of an array column: its array `db_type` override,
/// or else the canonical type DDL renders for the element spec, likewise
/// without modifiers.
pub(super) fn pg_column_array_type(item: &ColumnTypeSpec, db_type: Option<&str>) -> Result<String> {
    match db_type.map(str::trim) {
        Some(db_type) if db_type.ends_with("[]") => pg_array_type(db_type),
        _ => {
            let canonical = canonical_type(item, Dialect::Postgres, false);
            pg_array_type(&format!("{canonical}[]"))
        }
    }
}

/// Element type of an array DDL type (`VARCHAR(50)[]`) without modifiers.
/// `None` for non-array types and anything that is not a plain type name:
/// a dotted path of bare or double-quoted identifiers, or one of
/// PostgreSQL's multi-word type names (`DOUBLE PRECISION`).
fn pg_array_base(db_type: &str) -> Option<String> {
    let inner = db_type.trim().strip_suffix("[]")?;

    // FLOAT's precision picks the type: FLOAT(1..24) is real, FLOAT(25..53)
    // double precision, and bare FLOAT double precision.
    if let Some(precision) = pg_float_precision(inner) {
        return match precision.parse::<u8>() {
            Ok(1..=24) => Some("REAL".to_string()),
            Ok(25..=53) => Some("DOUBLE PRECISION".to_string()),
            _ => None,
        };
    }

    // Drop "(n)" / "(p,s)" wherever it sits ("TIMESTAMP(3) WITH TIME ZONE"),
    // but not inside a quoted identifier.
    let mut base = String::with_capacity(inner.len());
    let mut depth = 0u32;
    let mut quoted = false;
    for ch in inner.chars() {
        match ch {
            '"' if depth == 0 => {
                quoted = !quoted;
                base.push(ch);
            }
            _ if quoted => base.push(ch),
            '(' => depth += 1,
            ')' => depth = depth.checked_sub(1)?,
            _ if depth == 0 => base.push(ch),
            _ => {}
        }
    }
    if depth != 0 || quoted {
        return None;
    }

    let base = base.trim();
    let base = if is_type_path(base) {
        base.to_string()
    } else {
        let words: Vec<&str> = base.split_whitespace().collect();
        if words.len() < 2 || !words.iter().all(|w| is_type_keyword(w)) {
            return None;
        }
        words.join(" ")
    };
    // A bare CHAR means CHAR(1); BPCHAR keeps the stored values' length.
    if matches!(
        base.to_ascii_uppercase().as_str(),
        "CHAR" | "CHARACTER" | "NCHAR" | "NATIONAL CHAR" | "NATIONAL CHARACTER"
    ) {
        return Some("BPCHAR".to_string());
    }
    Some(base)
}

/// A type name such as `int4`, `app.status` or `"App"."Status"`:
/// dot-separated identifiers, each bare or double-quoted.
pub(super) fn is_type_path(name: &str) -> bool {
    let mut rest = name;
    loop {
        rest = if let Some(quoted) = rest.strip_prefix('"') {
            match quoted.find('"') {
                Some(end) if end > 0 => &quoted[end + 1..],
                _ => return false,
            }
        } else {
            let end = rest
                .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .unwrap_or(rest.len());
            if end == 0 || rest.starts_with(|c: char| c.is_ascii_digit()) {
                return false;
            }
            &rest[end..]
        };
        match rest.strip_prefix('.') {
            Some(next) => rest = next,
            None => return rest.is_empty(),
        }
    }
}

/// A word of PostgreSQL's multi-word type names (`DOUBLE PRECISION`,
/// `TIMESTAMP WITH TIME ZONE`, `INTERVAL DAY TO SECOND`, ...).
fn is_type_keyword(word: &str) -> bool {
    const KEYWORDS: &[&str] = &[
        "BIT",
        "CHAR",
        "CHARACTER",
        "DAY",
        "DOUBLE",
        "HOUR",
        "INTERVAL",
        "MINUTE",
        "MONTH",
        "NATIONAL",
        "PRECISION",
        "SECOND",
        "TIME",
        "TIMESTAMP",
        "TO",
        "VARYING",
        "WITH",
        "WITHOUT",
        "YEAR",
        "ZONE",
    ];
    KEYWORDS.iter().any(|k| k.eq_ignore_ascii_case(word))
}

/// The text inside the parentheses of `FLOAT ( p )`, any case and spacing.
fn pg_float_precision(element: &str) -> Option<&str> {
    let element = element.trim();
    let (name, rest) = element.split_at_checked(5)?;
    if !name.eq_ignore_ascii_case("FLOAT") {
        return None;
    }
    let inside = rest.trim_start().strip_prefix('(')?.strip_suffix(')')?;
    Some(inside.trim())
}

/// Value range of a narrower integer array type (`db_type="SMALLINT[]"`).
/// `None` when the type holds every `i64`.
fn pg_int_range(base: &str) -> Option<(i64, i64)> {
    match base.to_ascii_uppercase().as_str() {
        "SMALLINT" | "INT2" => Some((i16::MIN.into(), i16::MAX.into())),
        "INTEGER" | "INT" | "INT4" => Some((i32::MIN.into(), i32::MAX.into())),
        _ => None,
    }
}

/// The first element of an array value that the column's array type cannot
/// hold, shown as text: an integer outside a `SMALLINT[]` / `INTEGER[]`
/// range, or a finite float that overflows or underflows `REAL[]`. Casting
/// such a value would fail the query ("smallint out of range", "value out
/// of range: overflow"). NaN and ±Infinity fit `REAL`, as they do in
/// PostgreSQL.
pub(super) fn out_of_range_element(value: &Value, array_type: &str) -> Option<String> {
    let Value::Array(_, Some(elements)) = value else {
        return None;
    };
    elements
        .iter()
        .find(|element| !fits_pg_array_type(element, array_type))
        .map(|element| match element {
            Value::BigInt(Some(n)) => n.to_string(),
            Value::Double(Some(x)) => x.to_string(),
            other => format!("{other:?}"),
        })
}

/// Whether one array element fits the column's array type (see
/// `out_of_range_element`).
pub(super) fn fits_pg_array_type(element: &Value, array_type: &str) -> bool {
    let Some(base) = array_type.strip_suffix("[]") else {
        return true;
    };
    match element {
        Value::BigInt(Some(n)) => {
            pg_int_range(base).is_none_or(|(min, max)| (min..=max).contains(n))
        }
        #[allow(clippy::cast_possible_truncation)]
        Value::Double(Some(x))
            if matches!(base.to_ascii_uppercase().as_str(), "REAL" | "FLOAT4") =>
        {
            let narrowed = *x as f32;
            !x.is_finite() || (narrowed.is_finite() && (narrowed != 0.0 || *x == 0.0))
        }
        _ => true,
    }
}

/// Values bound for one scalar column, as one PostgreSQL array parameter,
/// and the array type to cast it to, for values written to the column.
/// Comparisons use [`pg_compare_array`].
///
/// A string or JSON value takes the column's type (`db_type` override, enum,
/// `UUID`, ...); every other kind keeps its own type, so an integer beyond
/// an `INTEGER` column's range compares unequal rather than failing the
/// cast.
///
/// `None` when the values cannot form one array: none at all, an unknown or
/// array column (arrays of arrays are not one-dimensional), values that
/// bound as different kinds, or a column type the cast cannot name.
pub(crate) fn pg_value_array(
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
) -> Option<(Value, String)> {
    if matches!(spec, ColumnTypeSpec::Unknown | ColumnTypeSpec::Array { .. }) {
        return None;
    }
    let column_array = || {
        let column_type = match db_type.map(str::trim) {
            Some(db_type) => db_type.to_string(),
            None => canonical_type(spec, Dialect::Postgres, false),
        };
        pg_array_type(&format!("{column_type}[]")).ok()
    };
    let (array_type, cast) = match values.first()? {
        Value::Bool(_) => (ArrayType::Bool, "BOOLEAN[]".to_string()),
        Value::BigInt(_) => (ArrayType::BigInt, "BIGINT[]".to_string()),
        Value::Double(_) => (ArrayType::Double, "DOUBLE PRECISION[]".to_string()),
        Value::Decimal(_) => (ArrayType::Decimal, "NUMERIC[]".to_string()),
        Value::Bytes(_) => (ArrayType::Bytes, "BYTEA[]".to_string()),
        Value::Uuid(_) => (ArrayType::Uuid, "UUID[]".to_string()),
        Value::ChronoDate(_) => (ArrayType::ChronoDate, "DATE[]".to_string()),
        Value::ChronoTime(_) => (ArrayType::ChronoTime, "TIME[]".to_string()),
        Value::ChronoDateTime(_) => (ArrayType::ChronoDateTime, "TIMESTAMP[]".to_string()),
        Value::ChronoDateTimeUtc(_) => (ArrayType::ChronoDateTimeUtc, "TIMESTAMPTZ[]".to_string()),
        Value::String(_) => (ArrayType::String, column_array()?),
        Value::Json(_) => (ArrayType::Json, column_array()?),
        _ => return None,
    };
    let operand = Value::Array(array_type, Some(Box::new(values.to_vec())));
    mismatched_array_element(&operand)
        .is_none()
        .then_some((operand, cast))
}

/// Values compared with one scalar column, as one PostgreSQL array
/// parameter, and the array type to cast it to: the operand of
/// `col = ANY($n::T[])`.
///
/// Like [`pg_value_array`], except that strings compare as one string bound
/// on its own does. Psycopg sends a `str` as `text`, so `col = $1` compares
/// as text, and `col = ANY($1::TEXT[])` resolves the same operator. Cast to
/// the column's type instead, a CITEXT column would compare
/// case-insensitively, a domain would check its constraint on every value,
/// and a CHAR column would ignore trailing spaces. An enum column's strings
/// are cast to the enum, as a single value is.
pub(crate) fn pg_compare_array(
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
) -> Option<(Value, String)> {
    let (operand, cast) = pg_value_array(values, spec, db_type)?;
    if !matches!(operand, Value::Array(ArrayType::String, _)) {
        return Some((operand, cast));
    }
    let cast = match postgres_enum_cast_type(spec) {
        Some(enum_type) => format!("{enum_type}[]"),
        None => "TEXT[]".to_string(),
    };
    Some((operand, cast))
}

/// List values of one array column, as one `TEXT[]` parameter of
/// PostgreSQL array literals (`'{"1","2"}'`), and the array type to cast
/// each to where it is written: the type the list binds as on its own
/// (`BIGINT[]`, an enum's array type, ...), so writing it converts to the
/// column's type exactly as a single row's parameter does.
/// JSON lists cast to `JSON[]` for a `JSON[]` column and `JSONB[]` otherwise.
///
/// Arrays of arrays are not one-dimensional, so lists cannot form one array
/// parameter of their own type; as text, each list is one element.
///
/// `None` when the values are not all lists (or NULL) of one supported type,
/// an element binds as a different kind than its list, or an element has no
/// exact text form here, such as a date outside years 1 to 9999.
pub(crate) fn pg_list_literal_array(
    values: &[Value],
    spec: &ColumnTypeSpec,
    db_type: Option<&str>,
) -> Option<(Value, String)> {
    let ColumnTypeSpec::Array { item } = spec else {
        return None;
    };
    let Value::Array(array_type, _) = values.first()? else {
        return None;
    };
    let cast = match array_type {
        ArrayType::Bool => "BOOLEAN[]".to_string(),
        ArrayType::BigInt => "BIGINT[]".to_string(),
        ArrayType::Double => "DOUBLE PRECISION[]".to_string(),
        ArrayType::Decimal => "NUMERIC[]".to_string(),
        ArrayType::Bytes => "BYTEA[]".to_string(),
        ArrayType::Uuid => "UUID[]".to_string(),
        ArrayType::ChronoDate => "DATE[]".to_string(),
        ArrayType::ChronoTime => "TIME[]".to_string(),
        ArrayType::ChronoDateTime => "TIMESTAMP[]".to_string(),
        ArrayType::ChronoDateTimeUtc => "TIMESTAMPTZ[]".to_string(),
        ArrayType::Json => {
            if db_type
                .and_then(pg_array_base)
                .is_some_and(|base| base.eq_ignore_ascii_case("JSON"))
            {
                "JSON[]".to_string()
            } else {
                "JSONB[]".to_string()
            }
        }
        ArrayType::String => match item.as_ref() {
            ColumnTypeSpec::Enum { .. } => postgres_enum_cast_type(spec)?,
            _ => "TEXT[]".to_string(),
        },
        _ => return None,
    };
    let literals = values
        .iter()
        .map(|value| match value {
            Value::Array(element_type, elements)
                if element_type == array_type && mismatched_array_element(value).is_none() =>
            {
                match elements {
                    None => Some(Value::String(None)),
                    Some(elements) => pg_array_literal(elements).map(|l| Value::String(Some(l))),
                }
            }
            _ => None,
        })
        .collect::<Option<Vec<_>>>()?;
    Some((
        Value::Array(ArrayType::String, Some(Box::new(literals))),
        cast,
    ))
}

/// One element of an array literal.
enum Element {
    Null,
    Text(String),
}

/// A one-dimensional PostgreSQL array literal: each element double-quoted
/// with `"` and `\` escaped, NULL bare.
fn pg_array_literal(elements: &[Value]) -> Option<String> {
    let mut literal = String::from("{");
    for (index, element) in elements.iter().enumerate() {
        if index > 0 {
            literal.push(',');
        }
        match pg_element_text(element)? {
            Element::Null => literal.push_str("NULL"),
            Element::Text(text) => {
                literal.push('"');
                for ch in text.chars() {
                    if ch == '"' || ch == '\\' {
                        literal.push('\\');
                    }
                    literal.push(ch);
                }
                literal.push('"');
            }
        }
    }
    literal.push('}');
    Some(literal)
}

/// An element as text its type's input function reads back exactly, or
/// `None` when there is no such text here.
fn pg_element_text(element: &Value) -> Option<Element> {
    use chrono::Datelike;
    use std::fmt::Write;
    let in_range = |year: i32| (1..=9999).contains(&year);
    let text = match element {
        Value::Bool(b) => b.map(|b| if b { "t" } else { "f" }.to_string()),
        Value::BigInt(n) => n.map(|n| n.to_string()),
        Value::Double(x) => x.map(|x| {
            if x.is_nan() {
                "NaN".to_string()
            } else if x.is_infinite() {
                if x > 0.0 { "Infinity" } else { "-Infinity" }.to_string()
            } else {
                // Rust prints the shortest text that reads back as `x`.
                x.to_string()
            }
        }),
        Value::Decimal(d) => d.map(|d| d.to_string()),
        Value::String(s) => s.clone(),
        Value::Bytes(b) => b.as_ref().map(|b| {
            let mut hex = String::with_capacity(2 + 2 * b.len());
            hex.push_str("\\x");
            for byte in b {
                let _ = write!(hex, "{byte:02x}");
            }
            hex
        }),
        Value::Uuid(u) => u.map(|u| u.to_string()),
        Value::ChronoDate(d) => match d {
            Some(d) if !in_range(d.year()) => return None,
            d => d.map(|d| d.format("%Y-%m-%d").to_string()),
        },
        Value::ChronoTime(t) => t.map(|t| t.format("%H:%M:%S%.f").to_string()),
        Value::ChronoDateTime(dt) => match dt {
            Some(dt) if !in_range(dt.year()) => return None,
            dt => dt.map(|dt| dt.format("%Y-%m-%d %H:%M:%S%.f").to_string()),
        },
        Value::ChronoDateTimeUtc(dt) => match dt {
            Some(dt) if !in_range(dt.year()) => return None,
            dt => dt.map(|dt| dt.format("%Y-%m-%d %H:%M:%S%.f+00:00").to_string()),
        },
        Value::Json(j) => j.as_ref().map(ToString::to_string),
        _ => return None,
    };
    Some(text.map_or(Element::Null, Element::Text))
}

#[cfg(test)]
mod tests {
    use sea_query::value::ArrayType;

    use super::*;

    #[test]
    fn array_base_drops_modifiers() {
        assert_eq!(pg_array_base("VARCHAR(100)[]").as_deref(), Some("VARCHAR"));
        assert_eq!(
            pg_array_base("numeric(10, 2)[]").as_deref(),
            Some("numeric")
        );
        assert_eq!(pg_array_base("INTEGER[]").as_deref(), Some("INTEGER"));
        assert_eq!(
            pg_array_base("TIMESTAMP(3) WITH TIME ZONE[]").as_deref(),
            Some("TIMESTAMP WITH TIME ZONE")
        );
        assert_eq!(pg_array_base("CHAR(3)[]").as_deref(), Some("BPCHAR"));
        assert_eq!(pg_array_base("FLOAT(24)[]").as_deref(), Some("REAL"));
        assert_eq!(pg_array_base("float ( 1 )[]").as_deref(), Some("REAL"));
        for precise in ["FLOAT(25)[]", "FLOAT(53)[]"] {
            assert_eq!(
                pg_array_base(precise).as_deref(),
                Some("DOUBLE PRECISION"),
                "{precise}"
            );
        }
        assert_eq!(pg_array_base("FLOAT[]").as_deref(), Some("FLOAT"));
        assert_eq!(pg_array_base("FLOAT8[]").as_deref(), Some("FLOAT8"));
        for invalid in ["FLOAT(0)[]", "FLOAT(54)[]", "FLOAT(x)[]"] {
            assert_eq!(pg_array_base(invalid), None, "{invalid}");
        }
        assert_eq!(
            pg_array_base(r#""app"."status"[]"#).as_deref(),
            Some(r#""app"."status""#)
        );
        // Parentheses inside a quoted name are part of the name.
        assert_eq!(
            pg_array_base(r#""my(type)"[]"#).as_deref(),
            Some(r#""my(type)""#)
        );
        assert_eq!(
            pg_array_base("character varying(20)[]").as_deref(),
            Some("character varying")
        );
        assert_eq!(pg_array_base("NCHAR(3)[]").as_deref(), Some("BPCHAR"));
    }

    #[test]
    fn array_base_rejects_non_arrays_and_odd_text() {
        assert_eq!(pg_array_base("JSONB"), None);
        assert_eq!(pg_array_base("INT); DROP TABLE x; --[]"), None);
        assert_eq!(pg_array_base("VARCHAR(10[]"), None);
        assert_eq!(pg_array_base("[]"), None);
        // Several words are only a type name when PostgreSQL spells one so.
        assert_eq!(pg_array_base("INT OR TRUE[]"), None);
        for odd in [r#""app[]"#, r#"app"[]"#, r#"""[]"#, "1int[]", "app.[]"] {
            assert_eq!(pg_array_base(odd), None, "{odd}");
        }
    }

    #[test]
    fn unreadable_array_override_is_an_error() {
        assert_eq!(pg_array_type("INTEGER(4)[]").unwrap(), "INTEGER[]");
        assert_eq!(pg_array_type(" smallint[] ").unwrap(), "smallint[]");
        for db_type in [
            "INT[][]",
            "VARCHAR(10[]",
            "INT; DROP TABLE x[]",
            "INT OR TRUE[]",
            "[]",
        ] {
            let err = pg_array_type(db_type).unwrap_err().to_string();
            assert!(err.contains(db_type), "{db_type}: {err}");
        }
        let err = pg_array_type("JSON[]").unwrap_err().to_string();
        assert!(err.contains("use jsonb[]"), "{err}");
    }

    #[test]
    fn column_array_types_fall_back_to_the_canonical_type() {
        use ColumnTypeSpec as S;
        let item = S::BigInteger;
        assert_eq!(
            pg_column_array_type(&item, Some("INTEGER(4)[]")).unwrap(),
            "INTEGER[]"
        );
        // Not an array override: the canonical type applies.
        assert_eq!(
            pg_column_array_type(&item, Some("JSONB")).unwrap(),
            "BIGINT[]"
        );
        assert_eq!(pg_column_array_type(&item, None).unwrap(), "BIGINT[]");
        assert!(pg_column_array_type(&item, Some("INT[][]")).is_err());

        let cases = [
            (S::BigInteger, "BIGINT[]"),
            (S::Timedelta, "BIGINT[]"),
            (S::Double, "DOUBLE PRECISION[]"),
            (S::Boolean, "BOOLEAN[]"),
            (S::String { length: Some(20) }, "VARCHAR[]"),
            (S::Text, "TEXT[]"),
            (S::Blob, "BYTEA[]"),
            (S::DateTime, "TIMESTAMP[]"),
            (S::DateTimeUtc, "TIMESTAMPTZ[]"),
            (S::Date, "DATE[]"),
            (S::Time, "TIME[]"),
            (S::Uuid, "UUID[]"),
            (
                S::Decimal {
                    precision: Some(10),
                    scale: Some(2),
                },
                "NUMERIC[]",
            ),
            (S::Json, "JSONB[]"),
            (S::JsonBinary, "JSONB[]"),
            (
                S::Enum {
                    name: "app.status".into(),
                    values: vec![],
                },
                r#""app"."status"[]"#,
            ),
        ];
        for (item, expected) in cases {
            assert_eq!(
                pg_column_array_type(&item, None).unwrap(),
                expected,
                "{item:?}"
            );
        }
    }

    fn ints(ns: &[Option<i64>]) -> Value {
        let elements = ns.iter().map(|n| Value::BigInt(*n)).collect();
        Value::Array(ArrayType::BigInt, Some(Box::new(elements)))
    }

    fn floats(xs: &[f64]) -> Value {
        let elements = xs.iter().map(|x| Value::Double(Some(*x))).collect();
        Value::Array(ArrayType::Double, Some(Box::new(elements)))
    }

    #[test]
    fn narrow_integer_types_hold_only_their_range() {
        assert_eq!(
            out_of_range_element(&ints(&[Some(1), Some(-32768)]), "SMALLINT[]"),
            None
        );
        assert_eq!(
            out_of_range_element(&ints(&[Some(1), Some(100_000)]), "smallint[]").as_deref(),
            Some("100000")
        );
        let over_i32 = ints(&[Some(i64::from(i32::MAX) + 1)]);
        assert!(out_of_range_element(&over_i32, "INTEGER[]").is_some());
        assert!(out_of_range_element(&over_i32, "INT4[]").is_some());
        assert_eq!(out_of_range_element(&over_i32, "BIGINT[]"), None);
        // NULL elements are never out of range.
        assert_eq!(out_of_range_element(&ints(&[None]), "SMALLINT[]"), None);
    }

    #[test]
    fn real_holds_its_range_and_non_finite_values() {
        let fits = floats(&[3.0e38, -3.0e38, 0.0, -0.0, 1.5, 1e-40]);
        assert_eq!(out_of_range_element(&fits, "REAL[]"), None);
        assert_eq!(out_of_range_element(&fits, "float4[]"), None);
        // PostgreSQL's real holds NaN and the infinities.
        let non_finite = floats(&[f64::NAN, f64::INFINITY, f64::NEG_INFINITY]);
        assert_eq!(out_of_range_element(&non_finite, "REAL[]"), None);
        for x in [1e300, -1e300, 1e-300] {
            assert!(out_of_range_element(&floats(&[1.0, x]), "REAL[]").is_some());
            assert_eq!(
                out_of_range_element(&floats(&[x]), "DOUBLE PRECISION[]"),
                None
            );
        }

        // FLOAT(24) is real, so it gets the same check.
        let real = pg_array_type("FLOAT(24)[]").unwrap();
        assert_eq!(real, "REAL[]");
        assert!(out_of_range_element(&floats(&[1e300]), &real).is_some());
    }
}
