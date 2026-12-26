use crate::compiler::quote_identifier;
use crate::ir::SqlParam;
#[cfg(any(feature = "python", test))]
use crate::wire_exec::{pg_micros_to_ymdhmsu, ymdhmsu_to_pg_micros};
use crate::wire_exec::{rewrite_django_sql, WireDialect, WireParam};

/// Formats a datetime shifted by `offset_us` (UTC offset in microseconds) into
/// a naive UTC ISO-8601 string matching Django's SQLite `adapt_datetimefield_value`
/// when `USE_TZ=True` and `connection.timezone == UTC`.
#[cfg(any(feature = "python", test))]
#[allow(clippy::too_many_arguments)]
pub fn format_sqlite_utc_datetime(
    year: i32,
    month: u8,
    day: u8,
    hour: u8,
    minute: u8,
    second: u8,
    microsecond: u32,
    offset_us: i64,
) -> Option<String> {
    let pg_micros = ymdhmsu_to_pg_micros(
        year,
        month,
        day,
        hour,
        minute,
        second,
        microsecond,
        offset_us,
    )?;
    let (uy, um, ud, uh, umin, usec, umicro) = pg_micros_to_ymdhmsu(pg_micros)?;
    if umicro == 0 {
        Some(format!(
            "{uy:04}-{um:02}-{ud:02} {uh:02}:{umin:02}:{usec:02}"
        ))
    } else {
        Some(format!(
            "{uy:04}-{um:02}-{ud:02} {uh:02}:{umin:02}:{usec:02}.{umicro:06}"
        ))
    }
}

/// Rewrites Django `%s`-parameterized SQL to SQLite `?` placeholders in-place
/// with zero heap allocation, preserving single-quoted string literals,
/// double-quoted identifiers, and SQL comments (`/* ... */`, `-- ...`) verbatim
/// and unescaping `%%` -> `%`.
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
                if c == b'%' && read_idx < len && bytes[read_idx] == b'%' {
                    read_idx += 1;
                }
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
        } else if b == b'/' && read_idx + 1 < len && bytes[read_idx + 1] == b'*' {
            bytes[write_idx] = b'/';
            bytes[write_idx + 1] = b'*';
            write_idx += 2;
            read_idx += 2;
            while read_idx + 1 < len
                && !(bytes[read_idx] == b'*' && bytes[read_idx + 1] == b'/')
            {
                bytes[write_idx] = bytes[read_idx];
                write_idx += 1;
                read_idx += 1;
            }
            if read_idx + 1 < len {
                bytes[write_idx] = b'*';
                bytes[write_idx + 1] = b'/';
                write_idx += 2;
                read_idx += 2;
            } else {
                while read_idx < len {
                    bytes[write_idx] = bytes[read_idx];
                    write_idx += 1;
                    read_idx += 1;
                }
            }
        } else if b == b'-' && read_idx + 1 < len && bytes[read_idx + 1] == b'-' {
            bytes[write_idx] = b'-';
            bytes[write_idx + 1] = b'-';
            write_idx += 2;
            read_idx += 2;
            while read_idx < len && bytes[read_idx] != b'\n' {
                bytes[write_idx] = bytes[read_idx];
                write_idx += 1;
                read_idx += 1;
            }
            if read_idx < len {
                bytes[write_idx] = b'\n';
                write_idx += 1;
                read_idx += 1;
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
        SqlParam::OpaqueIndex(_)
        | SqlParam::OrderLiteral(_)
        | SqlParam::DecimalDefault { .. }
        | SqlParam::SqliteIExact(_) => None,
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
    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::sync::PyOnceLock;
    use pyo3::types::{
        PyDateAccess, PyDateTime, PySequence, PyString, PyTimeAccess, PyTuple,
    };

    use super::{
        format_sqlite_utc_datetime, sql_param_primitive_to_wire, wire_param_has_naive_datetime,
    };
    use crate::compiler::quote_identifier;
    use crate::ir::SqlParam;
    use crate::wire_exec::py_wire::{bind_sqlite_wire_param_one, extract_wire_param_item};
    use crate::wire_exec::{
        format_uuid_hex, is_valid_ymd, parse_uuid_bytes, WireDialect, WireError, WireParam,
    };

    static CACHED_DJANGO_SETTINGS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static CACHED_STD_FIELD_TYPES: PyOnceLock<StandardFieldTypes> = PyOnceLock::new();

    struct StandardFieldTypes {
        deferred_cls: Py<PyAny>,
        deferred_float_cls: Py<PyAny>,
        uuid_field_cls: Py<PyAny>,
        date_field_cls: Py<PyAny>,
        datetime_field_cls: Py<PyAny>,
        time_field_cls: Py<PyAny>,
        duration_field_cls: Py<PyAny>,
        decimal_field_cls: Py<PyAny>,
        py_uuid_cls: Py<PyAny>,
        py_date_cls: Py<PyAny>,
        py_datetime_cls: Py<PyAny>,
        py_time_cls: Py<PyAny>,
        py_timedelta_cls: Py<PyAny>,
        py_decimal_cls: Py<PyAny>,
    }

    fn get_std_field_types(py: Python<'_>) -> Option<&'static StandardFieldTypes> {
        CACHED_STD_FIELD_TYPES
            .get_or_try_init(py, || -> PyResult<StandardFieldTypes> {
                let bridge = py.import("stochelo.bridge")?;
                let models = py.import("django.db.models")?;
                let uuid_mod = py.import("uuid")?;
                let dt_mod = py.import("datetime")?;
                let dec_mod = py.import("decimal")?;
                Ok(StandardFieldTypes {
                    deferred_cls: bridge.getattr("DeferredDbPrep")?.unbind(),
                    deferred_float_cls: bridge.getattr("DeferredFloat")?.unbind(),
                    uuid_field_cls: models.getattr("UUIDField")?.unbind(),
                    date_field_cls: models.getattr("DateField")?.unbind(),
                    datetime_field_cls: models.getattr("DateTimeField")?.unbind(),
                    time_field_cls: models.getattr("TimeField")?.unbind(),
                    duration_field_cls: models.getattr("DurationField")?.unbind(),
                    decimal_field_cls: models.getattr("DecimalField")?.unbind(),
                    py_uuid_cls: uuid_mod.getattr("UUID")?.unbind(),
                    py_date_cls: dt_mod.getattr("date")?.unbind(),
                    py_datetime_cls: dt_mod.getattr("datetime")?.unbind(),
                    py_time_cls: dt_mod.getattr("time")?.unbind(),
                    py_timedelta_cls: dt_mod.getattr("timedelta")?.unbind(),
                    py_decimal_cls: dec_mod.getattr("Decimal")?.unbind(),
                })
            })
            .ok()
    }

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
            .getattr(intern!(py, "USE_TZ"))
            .and_then(|v| v.extract::<bool>())
            .unwrap_or(true)
    }

    fn extract_uuid_bytes_from_py(
        py: Python<'_>,
        val: &Bound<'_, PyAny>,
        py_uuid_cls_ptr: *mut ffi::PyObject,
    ) -> Option<[u8; 16]> {
        let val_ty = val.get_type_ptr() as *mut ffi::PyObject;
        if val_ty == py_uuid_cls_ptr {
            let raw: Vec<u8> = val
                .getattr(intern!(py, "bytes"))
                .and_then(|v| v.extract())
                .ok()?;
            return raw.try_into().ok();
        }
        if let Ok(py_str) = val.cast::<PyString>() {
            let s = py_str.to_str().ok()?;
            return parse_uuid_bytes(s);
        }
        None
    }

    fn try_unwrap_deferred_db_prep_pg(
        py: Python<'_>,
        py_obj: &Bound<'_, PyAny>,
        pg_tz_is_utc: bool,
        cached_reject_naive: &mut Option<bool>,
    ) -> Option<WireParam> {
        let types = get_std_field_types(py)?;
        if py_obj.get_type_ptr() as *mut ffi::PyObject != types.deferred_cls.as_ptr() {
            return None;
        }
        let field = py_obj.getattr(intern!(py, "field")).ok()?;
        let val = py_obj.getattr(intern!(py, "value")).ok()?;
        let field_ty = field.get_type_ptr() as *mut ffi::PyObject;

        if field_ty == types.uuid_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            let arr = extract_uuid_bytes_from_py(py, &val, types.py_uuid_cls.as_ptr())?;
            return Some(WireParam::Uuid(arr));
        }
        if field_ty == types.datetime_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            if val.get_type_ptr() as *mut ffi::PyObject != types.py_datetime_cls.as_ptr() {
                return None;
            }
            let wp = extract_wire_param_item(py, &val, false).ok()?;
            if wire_param_has_naive_datetime(&wp) {
                let reject = *cached_reject_naive
                    .get_or_insert_with(|| is_django_use_tz(py) || !pg_tz_is_utc);
                if reject {
                    return None;
                }
            }
            return Some(wp);
        }
        if field_ty == types.date_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            if val.get_type_ptr() as *mut ffi::PyObject != types.py_date_cls.as_ptr() {
                return None;
            }
            return extract_wire_param_item(py, &val, false).ok();
        }
        if field_ty == types.time_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            if val.get_type_ptr() as *mut ffi::PyObject != types.py_time_cls.as_ptr() {
                return None;
            }
            return extract_wire_param_item(py, &val, false).ok();
        }
        if field_ty == types.duration_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            if val.get_type_ptr() as *mut ffi::PyObject != types.py_timedelta_cls.as_ptr() {
                return None;
            }
            return extract_wire_param_item(py, &val, false).ok();
        }
        if field_ty == types.decimal_field_cls.as_ptr() {
            if val.is_none() {
                return Some(WireParam::Null);
            }
            if val.get_type_ptr() as *mut ffi::PyObject != types.py_decimal_cls.as_ptr() {
                return None;
            }
            let is_finite: bool = val
                .call_method0(intern!(py, "is_finite"))
                .and_then(|v| v.extract())
                .ok()?;
            if !is_finite {
                return None;
            }
            let param = extract_wire_param_item(py, &val, false).ok()?;
            if let WireParam::Decimal(text) = &param
                && text.parse::<i64>().is_ok()
                && py_obj.getattr(intern!(py, "lookup_name")).ok()?.eq("lit").ok()?
            {
                return None;
            }
            return Some(param);
        }
        None
    }

    fn bind_sqlite_datetime_for_field(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        bind_idx: usize,
        val: &Bound<'_, PyAny>,
        sqlite_tz_is_utc: bool,
    ) -> Result<(), WireError> {
        let dt = val
            .cast::<PyDateTime>()
            .map_err(|_| WireError::UnsupportedParam)?;
        let year = dt.get_year();
        let month = dt.get_month();
        let day = dt.get_day();
        let hour = dt.get_hour();
        let minute = dt.get_minute();
        let second = dt.get_second();
        let microsecond = dt.get_microsecond();
        let tzinfo = val
            .getattr(intern!(py, "tzinfo"))
            .map_err(|_| WireError::UnsupportedParam)?;
        let offset_opt = if tzinfo.is_none() {
            None
        } else {
            let offset = val
                .call_method0(intern!(py, "utcoffset"))
                .map_err(|_| WireError::UnsupportedParam)?;
            if offset.is_none() {
                None
            } else {
                let days: i64 = offset
                    .getattr(intern!(py, "days"))
                    .and_then(|v| v.extract())
                    .map_err(|_| WireError::UnsupportedParam)?;
                let secs: i64 = offset
                    .getattr(intern!(py, "seconds"))
                    .and_then(|v| v.extract())
                    .map_err(|_| WireError::UnsupportedParam)?;
                let usecs: i64 = offset
                    .getattr(intern!(py, "microseconds"))
                    .and_then(|v| v.extract())
                    .map_err(|_| WireError::UnsupportedParam)?;
                Some(((days * 86_400) + secs) * 1_000_000 + usecs)
            }
        };

        let iso = match offset_opt {
            None => {
                if is_django_use_tz(py) || !is_valid_ymd(year, month, day) {
                    return Err(WireError::UnsupportedParam);
                }
                if microsecond == 0 {
                    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}")
                } else {
                    format!(
                        "{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}.{microsecond:06}"
                    )
                }
            }
            Some(offset_us) => {
                if !sqlite_tz_is_utc {
                    return Err(WireError::UnsupportedParam);
                }
                format_sqlite_utc_datetime(
                    year,
                    month,
                    day,
                    hour,
                    minute,
                    second,
                    microsecond,
                    offset_us,
                )
                .ok_or(WireError::UnsupportedParam)?
            }
        };
        stmt.raw_bind_parameter(bind_idx, iso.as_str())
            .map_err(|e| WireError::QueryFailed(e.to_string()))
    }

    pub(crate) fn bind_sqlite_plan_param_one(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        bind_idx: usize,
        py_obj: &Bound<'_, PyAny>,
        sqlite_tz_is_utc: bool,
    ) -> Result<(), WireError> {
        if let Some(types) = get_std_field_types(py) {
            if py_obj.get_type_ptr() as *mut ffi::PyObject == types.deferred_float_cls.as_ptr() {
                let val = py_obj
                    .getattr(intern!(py, "value"))
                    .map_err(|_| WireError::UnsupportedParam)?;
                return bind_sqlite_wire_param_one(py, stmt, bind_idx, &val);
            }
            if py_obj.get_type_ptr() as *mut ffi::PyObject == types.deferred_cls.as_ptr() {
                let field = py_obj
                    .getattr(intern!(py, "field"))
                    .map_err(|_| WireError::UnsupportedParam)?;
                let val = py_obj
                    .getattr(intern!(py, "value"))
                    .map_err(|_| WireError::UnsupportedParam)?;
                let field_ty = field.get_type_ptr() as *mut ffi::PyObject;

                if field_ty == types.uuid_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    let arr = extract_uuid_bytes_from_py(py, &val, types.py_uuid_cls.as_ptr())
                        .ok_or(WireError::UnsupportedParam)?;
                    let hex = format_uuid_hex(&arr);
                    return stmt
                        .raw_bind_parameter(bind_idx, hex.as_str())
                        .map_err(|e| WireError::QueryFailed(e.to_string()));
                }
                if field_ty == types.datetime_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    if val.get_type_ptr() as *mut ffi::PyObject != types.py_datetime_cls.as_ptr() {
                        return Err(WireError::UnsupportedParam);
                    }
                    return bind_sqlite_datetime_for_field(
                        py,
                        stmt,
                        bind_idx,
                        &val,
                        sqlite_tz_is_utc,
                    );
                }
                if field_ty == types.date_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    if val.get_type_ptr() as *mut ffi::PyObject != types.py_date_cls.as_ptr() {
                        return Err(WireError::UnsupportedParam);
                    }
                    return bind_sqlite_wire_param_one(py, stmt, bind_idx, &val);
                }
                if field_ty == types.time_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    if val.get_type_ptr() as *mut ffi::PyObject != types.py_time_cls.as_ptr() {
                        return Err(WireError::UnsupportedParam);
                    }
                    return bind_sqlite_wire_param_one(py, stmt, bind_idx, &val);
                }
                if field_ty == types.duration_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    if val.get_type_ptr() as *mut ffi::PyObject != types.py_timedelta_cls.as_ptr() {
                        return Err(WireError::UnsupportedParam);
                    }
                    return bind_sqlite_wire_param_one(py, stmt, bind_idx, &val);
                }
                if field_ty == types.decimal_field_cls.as_ptr() {
                    if val.is_none() {
                        return stmt
                            .raw_bind_parameter(bind_idx, rusqlite::types::Null)
                            .map_err(|e| WireError::QueryFailed(e.to_string()));
                    }
                    if val.get_type_ptr() as *mut ffi::PyObject != types.py_decimal_cls.as_ptr() {
                        return Err(WireError::UnsupportedParam);
                    }
                    let is_finite: bool = val
                        .call_method0(intern!(py, "is_finite"))
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    if !is_finite {
                        return Err(WireError::UnsupportedParam);
                    }
                    return bind_sqlite_wire_param_one(py, stmt, bind_idx, &val);
                }
                return Err(WireError::UnsupportedParam);
            }
        }
        bind_sqlite_wire_param_one(py, stmt, bind_idx, py_obj)
    }

    /// Converts compiled `SqlParam`s directly into `Vec<WireParam>` without
    /// constructing an intermediate Python parameter tuple. Standard Django
    /// `DeferredDbPrep` wrappers (UUID/Date/DateTime/Time/Duration/Decimal)
    /// are resolved directly in Rust; returns `None` when any parameter
    /// requires custom Python-level resolution (e.g. custom field subclasses,
    /// JSONField, naive datetime on PostgreSQL when `USE_TZ` or non-UTC
    /// timezone is active, non-finite float, or an unsupported Python type).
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
                SqlParam::OpaqueIndex(idx) | SqlParam::DecimalDefault { index: idx, .. } => {
                    let py_obj = opaque_values.get(idx)?.bind(py);
                    if let Some(types) = get_std_field_types(py)
                        && py_obj.get_type_ptr() as *mut ffi::PyObject
                            == types.deferred_float_cls.as_ptr()
                    {
                        let value = py_obj.getattr(intern!(py, "value")).ok()?;
                        out.push(if dialect == WireDialect::Postgres {
                            WireParam::Decimal(value.str().ok()?.to_str().ok()?.to_owned())
                        } else {
                            WireParam::Float(value.extract().ok()?)
                        });
                        continue;
                    }
                    if let Ok(wp) = extract_wire_param_item(py, py_obj, allow_array) {
                        if dialect == WireDialect::Postgres && wire_param_has_naive_datetime(&wp) {
                            let reject = *cached_reject_naive
                                .get_or_insert_with(|| is_django_use_tz(py) || !pg_tz_is_utc);
                            if reject {
                                return None;
                            }
                        }
                        out.push(wp);
                    } else if dialect == WireDialect::Postgres {
                        let wp = try_unwrap_deferred_db_prep_pg(
                            py,
                            py_obj,
                            pg_tz_is_utc,
                            &mut cached_reject_naive,
                        )?;
                        out.push(wp);
                    } else {
                        return None;
                    }
                }
                prim => {
                    out.push(sql_param_primitive_to_wire(prim)?);
                }
            }
        }
        if dialect == WireDialect::Postgres && out.iter().any(WireParam::contains_nul_text) {
            return None;
        }
        Some(out)
    }

    /// Extracts a single Python PK value into a PostgreSQL `WireParam`,
    /// unwrapping standard `DeferredDbPrep` and applying the exact same
    /// naive-datetime timezone guard as `_resolve_wire_params`.
    pub(crate) fn py_pk_to_wire_param_pg(
        py: Python<'_>,
        pk_val: &Bound<'_, PyAny>,
        pg_tz_is_utc: bool,
    ) -> Option<WireParam> {
        if let Ok(wp) = extract_wire_param_item(py, pk_val, false) {
            if wp.contains_nul_text()
                || (wire_param_has_naive_datetime(&wp) && (is_django_use_tz(py) || !pg_tz_is_utc))
            {
                return None;
            }
            return Some(wp);
        }
        let mut cached_reject_naive = None;
        try_unwrap_deferred_db_prep_pg(py, pk_val, pg_tz_is_utc, &mut cached_reject_naive)
    }

    /// Binds compiled `SqlParam`s directly onto a prepared `rusqlite::Statement`
    /// without allocating an intermediate `Vec<WireParam>` or Python tuple.
    pub(crate) fn bind_sqlite_sql_params(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        sql_params: &[SqlParam],
        opaque_values: &[Py<PyAny>],
        sqlite_tz_is_utc: bool,
    ) -> Result<(), WireError> {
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
                SqlParam::SqliteIExact(_) => Err(WireError::UnsupportedParam),
                SqlParam::OpaqueIndex(opaque_idx)
                | SqlParam::OrderLiteral(opaque_idx)
                | SqlParam::DecimalDefault { index: opaque_idx, .. } => match opaque_values.get(*opaque_idx) {
                    Some(py_obj) => bind_sqlite_plan_param_one(
                        py,
                        stmt,
                        bind_idx,
                        py_obj.bind(py),
                        sqlite_tz_is_utc,
                    ),
                    None => Err(WireError::UnsupportedParam),
                },
            };
            res?;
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
            "/* user's trace %s */ SELECT \"t\".\"id\" FROM \"t\" WHERE \"t\".\"a\" = %s -- note's %s\n AND \"t\".\"b\" = %s /* end */",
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

    #[test]
    fn format_sqlite_utc_datetime_converts_offsets_and_micros() {
        assert_eq!(
            format_sqlite_utc_datetime(2025, 3, 15, 10, 30, 0, 0, 0).as_deref(),
            Some("2025-03-15 10:30:00")
        );
        assert_eq!(
            format_sqlite_utc_datetime(2025, 3, 15, 12, 30, 0, 123_456, 7_200 * 1_000_000)
                .as_deref(),
            Some("2025-03-15 10:30:00.123456")
        );
        assert_eq!(
            format_sqlite_utc_datetime(2025, 3, 15, 22, 30, 0, 0, -5 * 3_600 * 1_000_000)
                .as_deref(),
            Some("2025-03-16 03:30:00")
        );
    }
}
