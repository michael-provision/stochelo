use crate::compiler::quote_identifier;
use crate::ir::SqlParam;
use crate::wire_exec::{rewrite_django_sql, WireDialect, WireParam};

/// Rewrites Django `%s`-parameterized SQL to SQLite `?` placeholders in-place
/// with zero heap allocation, preserving single-quoted string literals and
/// double-quoted identifiers verbatim and unescaping `%%` -> `%`.
pub fn rewrite_django_sql_in_place_sqlite(sql: String) -> (String, usize) {
    if !sql.as_bytes().contains(&b'%') {
        return (sql, 0);
    }
    let mut bytes = sql.into_bytes();
    let len = bytes.len();
    let mut read_idx = 0usize;
    let mut write_idx = 0usize;
    let mut count = 0usize;

    while read_idx < len {
        let b = bytes[read_idx];
        if b == b'\'' || b == b'"' {
            let quote = b;
            bytes[write_idx] = b;
            write_idx += 1;
            read_idx += 1;
            while read_idx < len {
                let c = bytes[read_idx];
                bytes[write_idx] = c;
                write_idx += 1;
                read_idx += 1;
                if c == quote {
                    if read_idx < len && bytes[read_idx] == quote {
                        bytes[write_idx] = quote;
                        write_idx += 1;
                        read_idx += 1;
                    } else {
                        break;
                    }
                }
            }
        } else if b == b'%' && read_idx + 1 < len {
            let next = bytes[read_idx + 1];
            if next == b's' {
                bytes[write_idx] = b'?';
                write_idx += 1;
                read_idx += 2;
                count += 1;
            } else if next == b'%' {
                bytes[write_idx] = b'%';
                write_idx += 1;
                read_idx += 2;
            } else {
                bytes[write_idx] = b'%';
                write_idx += 1;
                read_idx += 1;
            }
        } else {
            bytes[write_idx] = b;
            write_idx += 1;
            read_idx += 1;
        }
    }

    bytes.truncate(write_idx);
    let rewritten =
        String::from_utf8(bytes).expect("in-place ASCII placeholder rewrite preserves UTF-8");
    (rewritten, count)
}

/// Converts compiled Django `%s` SQL into dialect-native SQL (`?` for SQLite,
/// `$1, $2, ...` for PostgreSQL), avoiding allocations when no placeholders
/// or `%` escapes are present and rewriting SQLite in-place.
pub fn compile_sql_for_dialect(
    sql: String,
    dialect: WireDialect,
    param_count: usize,
) -> (String, usize) {
    if param_count == 0 && !sql.as_bytes().contains(&b'%') {
        return (sql, 0);
    }
    match dialect {
        WireDialect::Sqlite => rewrite_django_sql_in_place_sqlite(sql),
        WireDialect::Postgres => rewrite_django_sql(&sql, WireDialect::Postgres),
    }
}

/// Builds a direct dialect-native primary-key lookup query:
/// `SELECT "t"."c1", ... FROM "t" WHERE "t"."pk" = ?/$1 LIMIT 2`
/// (or `IS NULL LIMIT 2` when `pk_is_null` is true).
pub fn build_get_pk_sql_into(
    out: &mut String,
    table: &str,
    pk_col: &str,
    select_cols: &[&str],
    dialect: WireDialect,
    pk_is_null: bool,
) {
    out.clear();
    out.push_str("SELECT ");
    for (idx, col) in select_cols.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        quote_identifier(out, table);
        out.push('.');
        quote_identifier(out, col);
    }
    out.push_str(" FROM ");
    quote_identifier(out, table);
    out.push_str(" WHERE ");
    quote_identifier(out, table);
    out.push('.');
    quote_identifier(out, pk_col);
    if pk_is_null {
        out.push_str(" IS NULL LIMIT 2");
    } else {
        match dialect {
            WireDialect::Sqlite => out.push_str(" = ? LIMIT 2"),
            WireDialect::Postgres => out.push_str(" = $1 LIMIT 2"),
        }
    }
}

/// Convenience allocating wrapper around `build_get_pk_sql_into`.
pub fn build_get_pk_sql(
    table: &str,
    pk_col: &str,
    select_cols: &[&str],
    dialect: WireDialect,
    pk_is_null: bool,
) -> String {
    let mut out = String::with_capacity(64 + select_cols.len() * (table.len() + 18));
    build_get_pk_sql_into(&mut out, table, pk_col, select_cols, dialect, pk_is_null);
    out
}

/// Converts a primitive `SqlParam` directly into a `WireParam` without touching Python.
/// Returns `None` for non-finite floats or `OpaqueIndex`.
#[inline]
pub fn sql_param_primitive_to_wire(param: SqlParam) -> Option<WireParam> {
    match param {
        SqlParam::Null => Some(WireParam::Null),
        SqlParam::Bool(b) => Some(WireParam::Bool(b)),
        SqlParam::Int(n) => Some(WireParam::Int(n)),
        SqlParam::Float(f) => {
            if f.is_finite() {
                Some(WireParam::Float(f))
            } else {
                None
            }
        }
        SqlParam::Str(s) => Some(WireParam::Str(s)),
        SqlParam::Bytes(b) => Some(WireParam::Bytes(b)),
        SqlParam::OpaqueIndex(_) => None,
    }
}

/// Returns true if a `WireParam` is (or contains inside a 1-D array) a naive datetime.
pub fn wire_param_has_naive_datetime(p: &WireParam) -> bool {
    match p {
        WireParam::DateTime { aware: false, .. } => true,
        WireParam::Array(items) => items
            .iter()
            .any(|el| matches!(el, WireParam::DateTime { aware: false, .. })),
        _ => false,
    }
}

#[cfg(feature = "python")]
pub(crate) mod py_plan_exec {
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::sync::PyOnceLock;
    use pyo3::types::{PySequence, PyString, PyTuple};

    use super::{sql_param_primitive_to_wire, wire_param_has_naive_datetime};
    use crate::compiler::quote_identifier;
    use crate::ir::SqlParam;
    use crate::wire_exec::py_wire::{bind_sqlite_wire_param_one, extract_wire_param_item};
    use crate::wire_exec::{WireDialect, WireError, WireParam};

    static CACHED_DJANGO_SETTINGS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

    fn is_django_use_tz(py: Python<'_>) -> bool {
        let Ok(settings_obj) = CACHED_DJANGO_SETTINGS.get_or_try_init(py, || {
            py.import("django.conf")
                .and_then(|m| m.getattr("settings"))
                .map(|s| s.unbind())
        }) else {
            return true;
        };
        settings_obj
            .bind(py)
            .getattr("USE_TZ")
            .and_then(|v| v.extract::<bool>())
            .unwrap_or(true)
    }

    /// Converts compiled `SqlParam`s directly into `Vec<WireParam>` without
    /// constructing an intermediate Python parameter tuple. Returns `None`
    /// when any parameter requires Python-level resolution (e.g. `DeferredDbPrep`,
    /// naive datetime on PostgreSQL when `USE_TZ` or non-UTC timezone is active,
    /// non-finite float, or an unsupported Python type).
    pub(crate) fn sql_params_to_wire_params(
        py: Python<'_>,
        sql_params: Vec<SqlParam>,
        opaque_values: &[Py<PyAny>],
        dialect: WireDialect,
        pg_tz_is_utc: bool,
    ) -> Option<Vec<WireParam>> {
        if sql_params.is_empty() {
            return Some(Vec::new());
        }
        let allow_array = dialect == WireDialect::Postgres;
        let mut out = Vec::with_capacity(sql_params.len());
        let mut cached_reject_naive: Option<bool> = None;

        for param in sql_params {
            match param {
                SqlParam::OpaqueIndex(idx) => {
                    let py_obj = opaque_values.get(idx)?.bind(py);
                    let wp = extract_wire_param_item(py, py_obj, allow_array).ok()?;
                    if dialect == WireDialect::Postgres && wire_param_has_naive_datetime(&wp) {
                        let reject = *cached_reject_naive
                            .get_or_insert_with(|| is_django_use_tz(py) || !pg_tz_is_utc);
                        if reject {
                            return None;
                        }
                    }
                    out.push(wp);
                }
                prim => {
                    out.push(sql_param_primitive_to_wire(prim)?);
                }
            }
        }
        Some(out)
    }

    /// Extracts a single Python PK value into a PostgreSQL `WireParam`,
    /// applying the exact same naive-datetime timezone guard as `_resolve_wire_params`.
    pub(crate) fn py_pk_to_wire_param_pg(
        py: Python<'_>,
        pk_val: &Bound<'_, PyAny>,
        pg_tz_is_utc: bool,
    ) -> Option<WireParam> {
        let wp = extract_wire_param_item(py, pk_val, false).ok()?;
        if wire_param_has_naive_datetime(&wp) && (is_django_use_tz(py) || !pg_tz_is_utc) {
            return None;
        }
        Some(wp)
    }

    /// Binds compiled `SqlParam`s directly onto a prepared `rusqlite::Statement`
    /// without allocating an intermediate `Vec<WireParam>` or Python tuple.
    pub(crate) fn bind_sqlite_sql_params(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        sql_params: &[SqlParam],
        opaque_values: &[Py<PyAny>],
    ) -> Result<(), WireError> {
        stmt.clear_bindings();
        for (idx, param) in sql_params.iter().enumerate() {
            let bind_idx = idx + 1;
            let res = match param {
                SqlParam::Null => stmt
                    .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                    .map_err(|e| WireError::QueryFailed(e.to_string())),
                SqlParam::Bool(b) => stmt
                    .raw_bind_parameter(bind_idx, if *b { 1i64 } else { 0i64 })
                    .map_err(|e| WireError::QueryFailed(e.to_string())),
                SqlParam::Int(n) => stmt
                    .raw_bind_parameter(bind_idx, *n)
                    .map_err(|e| WireError::QueryFailed(e.to_string())),
                SqlParam::Float(f) => {
                    if !f.is_finite() {
                        Err(WireError::UnsupportedParam)
                    } else {
                        stmt.raw_bind_parameter(bind_idx, *f)
                            .map_err(|e| WireError::QueryFailed(e.to_string()))
                    }
                }
                SqlParam::Str(s) => stmt
                    .raw_bind_parameter(bind_idx, s.as_str())
                    .map_err(|e| WireError::QueryFailed(e.to_string())),
                SqlParam::Bytes(b) => stmt
                    .raw_bind_parameter(bind_idx, b.as_slice())
                    .map_err(|e| WireError::QueryFailed(e.to_string())),
                SqlParam::OpaqueIndex(opaque_idx) => match opaque_values.get(*opaque_idx) {
                    Some(py_obj) => {
                        bind_sqlite_wire_param_one(py, stmt, bind_idx, py_obj.bind(py))
                    }
                    None => Err(WireError::UnsupportedParam),
                },
            };
            if let Err(err) = res {
                stmt.clear_bindings();
                return Err(err);
            }
        }
        Ok(())
    }

    /// Writes `SELECT "t"."c1", ... FROM "t" WHERE "t"."pk" = ?/$1 LIMIT 2`
    /// directly into `out` from a Python sequence (fast-pathed for `tuple` of `str`).
    pub(crate) fn build_get_pk_sql_from_py(
        out: &mut String,
        table: &str,
        pk_col: &str,
        select_cols: &Bound<'_, PyAny>,
        dialect: WireDialect,
        pk_is_null: bool,
    ) -> Result<(), WireError> {
        out.clear();
        out.push_str("SELECT ");
        if let Ok(tup) = select_cols.cast::<PyTuple>() {
            let len = tup.len();
            if len == 0 {
                return Err(WireError::UnsupportedParam);
            }
            for idx in 0..len {
                if idx > 0 {
                    out.push_str(", ");
                }
                let item_ptr = unsafe { ffi::PyTuple_GET_ITEM(tup.as_ptr(), idx as isize) };
                if item_ptr.is_null() {
                    return Err(WireError::UnsupportedParam);
                }
                let item = unsafe { Bound::from_borrowed_ptr(tup.py(), item_ptr) };
                let py_str = item
                    .cast::<PyString>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                let col = py_str.to_str().map_err(|_| WireError::UnsupportedParam)?;
                quote_identifier(out, table);
                out.push('.');
                quote_identifier(out, col);
            }
        } else {
            let seq = select_cols
                .cast::<PySequence>()
                .map_err(|_| WireError::UnsupportedParam)?;
            let len = seq.len().map_err(|_| WireError::UnsupportedParam)?;
            if len == 0 {
                return Err(WireError::UnsupportedParam);
            }
            for idx in 0..len {
                if idx > 0 {
                    out.push_str(", ");
                }
                let item = seq
                    .get_item(idx)
                    .map_err(|_| WireError::UnsupportedParam)?;
                let py_str = item
                    .cast::<PyString>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                let col = py_str.to_str().map_err(|_| WireError::UnsupportedParam)?;
                quote_identifier(out, table);
                out.push('.');
                quote_identifier(out, col);
            }
        }
        out.push_str(" FROM ");
        quote_identifier(out, table);
        out.push_str(" WHERE ");
        quote_identifier(out, table);
        out.push('.');
        quote_identifier(out, pk_col);
        if pk_is_null {
            out.push_str(" IS NULL LIMIT 2");
        } else {
            match dialect {
                WireDialect::Sqlite => out.push_str(" = ? LIMIT 2"),
                WireDialect::Postgres => out.push_str(" = $1 LIMIT 2"),
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sqlite_in_place_rewrite_matches_rewrite_django_sql() {
        let cases = [
            "SELECT \"t\".\"id\" FROM \"t\"",
            "SELECT \"t\".\"id\" FROM \"t\" WHERE \"t\".\"a\" = %s AND \"t\".\"b\" >= %s LIMIT 10",
            "SELECT \"t\".\"id\", \"100%s\" FROM \"t\" WHERE \"t\".\"note\" != '%s''%s' AND \"t\".\"a\" = %s AND \"t\".\"m\" = (\"t\".\"x\" %% %s)",
            "SELECT \"t\".\"id\" FROM \"t\" WHERE \"t\".\"label\" = '50%%' AND \"t\".\"v\" = %s",
            "SELECT \"t\".\"id\" FROM \"t\" WHERE \"t\".\"name\" LIKE %s ESCAPE '\\'",
        ];
        for sql in cases {
            let expected = rewrite_django_sql(sql, WireDialect::Sqlite);
            let actual = rewrite_django_sql_in_place_sqlite(sql.to_owned());
            assert_eq!(actual, expected, "mismatch for SQL: {sql}");
        }
    }

    #[test]
    fn compile_sql_for_dialect_matches_rewrite_for_both_dialects() {
        let sql = "SELECT \"books\".\"id\" FROM \"books\" WHERE \"books\".\"author_id\" = %s AND \"books\".\"pages\" > %s";
        assert_eq!(
            compile_sql_for_dialect(sql.to_owned(), WireDialect::Sqlite, 2),
            rewrite_django_sql(sql, WireDialect::Sqlite)
        );
        assert_eq!(
            compile_sql_for_dialect(sql.to_owned(), WireDialect::Postgres, 2),
            rewrite_django_sql(sql, WireDialect::Postgres)
        );

        let no_param = "SELECT COUNT(*) FROM \"books\"";
        assert_eq!(
            compile_sql_for_dialect(no_param.to_owned(), WireDialect::Sqlite, 0),
            (no_param.to_owned(), 0)
        );
        assert_eq!(
            compile_sql_for_dialect(no_param.to_owned(), WireDialect::Postgres, 0),
            (no_param.to_owned(), 0)
        );
    }

    #[test]
    fn build_get_pk_sql_sqlite_and_postgres() {
        let cols = ["id", "title", "author_id"];
        assert_eq!(
            build_get_pk_sql("books", "id", &cols, WireDialect::Sqlite, false),
            "SELECT \"books\".\"id\", \"books\".\"title\", \"books\".\"author_id\" FROM \"books\" WHERE \"books\".\"id\" = ? LIMIT 2"
        );
        assert_eq!(
            build_get_pk_sql("books", "id", &cols, WireDialect::Postgres, false),
            "SELECT \"books\".\"id\", \"books\".\"title\", \"books\".\"author_id\" FROM \"books\" WHERE \"books\".\"id\" = $1 LIMIT 2"
        );
        assert_eq!(
            build_get_pk_sql("books", "id", &cols, WireDialect::Postgres, true),
            "SELECT \"books\".\"id\", \"books\".\"title\", \"books\".\"author_id\" FROM \"books\" WHERE \"books\".\"id\" IS NULL LIMIT 2"
        );
        assert_eq!(
            build_get_pk_sql("my\"tbl", "pk\"col", &["pk\"col", "v"], WireDialect::Sqlite, false),
            "SELECT \"my\"\"tbl\".\"pk\"\"col\", \"my\"\"tbl\".\"v\" FROM \"my\"\"tbl\" WHERE \"my\"\"tbl\".\"pk\"\"col\" = ? LIMIT 2"
        );
    }

    #[test]
    fn sql_param_primitive_to_wire_handles_all_variants() {
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Null), Some(WireParam::Null));
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Bool(true)), Some(WireParam::Bool(true)));
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Int(42)), Some(WireParam::Int(42)));
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Float(3.5)), Some(WireParam::Float(3.5)));
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Float(f64::NAN)), None);
        assert_eq!(sql_param_primitive_to_wire(SqlParam::Float(f64::INFINITY)), None);
        assert_eq!(
            sql_param_primitive_to_wire(SqlParam::Str("hi".into())),
            Some(WireParam::Str("hi".into()))
        );
        assert_eq!(
            sql_param_primitive_to_wire(SqlParam::Bytes(vec![1, 2])),
            Some(WireParam::Bytes(vec![1, 2]))
        );
        assert_eq!(sql_param_primitive_to_wire(SqlParam::OpaqueIndex(0)), None);
    }

    #[test]
    fn naive_datetime_detection_works_for_scalar_and_array() {
        let naive = WireParam::DateTime {
            pg_micros: 0,
            iso: "2026-01-01 00:00:00".into(),
            aware: false,
        };
        let aware = WireParam::DateTime {
            pg_micros: 0,
            iso: "2026-01-01 00:00:00+00:00".into(),
            aware: true,
        };
        assert!(wire_param_has_naive_datetime(&naive));
        assert!(!wire_param_has_naive_datetime(&aware));
        assert!(wire_param_has_naive_datetime(&WireParam::Array(vec![
            WireParam::Null,
            naive
        ])));
        assert!(!wire_param_has_naive_datetime(&WireParam::Array(vec![
            WireParam::Null,
            aware
        ])));
    }
}
