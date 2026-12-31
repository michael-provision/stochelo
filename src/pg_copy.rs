use std::error::Error as StdError;
use std::fmt::Write as _;

use postgres::types::private::BytesMut;
use postgres::types::{to_sql_checked, Format, IsNull, ToSql, Type};

use crate::compiler::quote_identifier;
#[cfg(test)]
use crate::wire_exec::{
    days_from_civil, encode_pg_inet, encode_pg_numeric_str, is_valid_ymd, parse_uuid_bytes,
    ymdhmsu_to_pg_micros,
};

pub const PGCOPY_HEADER: &[u8; 19] = b"PGCOPY\n\xff\r\n\0\0\0\0\0\0\0\0\0";
pub const PGCOPY_TRAILER: &[u8; 2] = &[0xff, 0xff];

#[cfg(any(feature = "python", test))]
const PG_EPOCH_UNIX_DAYS: i64 = 10_957;

pub const PG_COL_INT2: u8 = 1;
pub const PG_COL_INT4: u8 = 2;
pub const PG_COL_INT8: u8 = 3;
pub const PG_COL_FLOAT4: u8 = 4;
pub const PG_COL_FLOAT8: u8 = 5;
pub const PG_COL_BOOL: u8 = 6;
pub const PG_COL_TEXT: u8 = 7;
pub const PG_COL_VARCHAR: u8 = 8;
pub const PG_COL_BYTEA: u8 = 9;
pub const PG_COL_UUID: u8 = 10;
pub const PG_COL_DATE: u8 = 11;
pub const PG_COL_TIMESTAMP: u8 = 12;
pub const PG_COL_TIMESTAMPTZ: u8 = 13;
pub const PG_COL_TIME: u8 = 14;
pub const PG_COL_INTERVAL: u8 = 15;
pub const PG_COL_NUMERIC: u8 = 16;
pub const PG_COL_JSON: u8 = 17;
pub const PG_COL_JSONB: u8 = 18;
pub const PG_COL_INET: u8 = 19;
pub const PG_COL_CIDR: u8 = 20;
pub const PG_COL_ARRAY_1D: u8 = 21;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgBulkColKind {
    Int2,
    Int4,
    Int8,
    Float4,
    Float8,
    Bool,
    Text,
    Varchar,
    Bytea,
    Uuid,
    Date,
    Timestamp,
    Timestamptz,
    Time,
    Interval,
    Numeric,
    Json,
    Jsonb,
    Inet,
    Cidr,
    Array1d,
}

impl PgBulkColKind {
    pub fn from_tag(tag: u8) -> Option<Self> {
        match tag {
            PG_COL_INT2 => Some(Self::Int2),
            PG_COL_INT4 => Some(Self::Int4),
            PG_COL_INT8 => Some(Self::Int8),
            PG_COL_FLOAT4 => Some(Self::Float4),
            PG_COL_FLOAT8 => Some(Self::Float8),
            PG_COL_BOOL => Some(Self::Bool),
            PG_COL_TEXT => Some(Self::Text),
            PG_COL_VARCHAR => Some(Self::Varchar),
            PG_COL_BYTEA => Some(Self::Bytea),
            PG_COL_UUID => Some(Self::Uuid),
            PG_COL_DATE => Some(Self::Date),
            PG_COL_TIMESTAMP => Some(Self::Timestamp),
            PG_COL_TIMESTAMPTZ => Some(Self::Timestamptz),
            PG_COL_TIME => Some(Self::Time),
            PG_COL_INTERVAL => Some(Self::Interval),
            PG_COL_NUMERIC => Some(Self::Numeric),
            PG_COL_JSON => Some(Self::Json),
            PG_COL_JSONB => Some(Self::Jsonb),
            PG_COL_INET => Some(Self::Inet),
            PG_COL_CIDR => Some(Self::Cidr),
            PG_COL_ARRAY_1D => Some(Self::Array1d),
            _ => None,
        }
    }

    pub fn pg_scalar_oid(self) -> Option<u32> {
        match self {
            Self::Int2 => Some(Type::INT2.oid()),
            Self::Int4 => Some(Type::INT4.oid()),
            Self::Int8 => Some(Type::INT8.oid()),
            Self::Float4 => Some(Type::FLOAT4.oid()),
            Self::Float8 => Some(Type::FLOAT8.oid()),
            Self::Bool => Some(Type::BOOL.oid()),
            Self::Text => Some(Type::TEXT.oid()),
            Self::Varchar => Some(Type::VARCHAR.oid()),
            Self::Bytea => Some(Type::BYTEA.oid()),
            Self::Uuid => Some(Type::UUID.oid()),
            Self::Date => Some(Type::DATE.oid()),
            Self::Timestamp => Some(Type::TIMESTAMP.oid()),
            Self::Timestamptz => Some(Type::TIMESTAMPTZ.oid()),
            Self::Time => Some(Type::TIME.oid()),
            Self::Interval => Some(Type::INTERVAL.oid()),
            Self::Numeric => Some(Type::NUMERIC.oid()),
            Self::Json => Some(Type::JSON.oid()),
            Self::Jsonb => Some(Type::JSONB.oid()),
            Self::Inet => Some(Type::INET.oid()),
            Self::Cidr => Some(Type::CIDR.oid()),
            Self::Array1d => None,
        }
    }

    pub fn pg_array_type(self) -> Option<Type> {
        match self {
            Self::Int2 => Some(Type::INT2_ARRAY),
            Self::Int4 => Some(Type::INT4_ARRAY),
            Self::Int8 => Some(Type::INT8_ARRAY),
            Self::Float4 => Some(Type::FLOAT4_ARRAY),
            Self::Float8 => Some(Type::FLOAT8_ARRAY),
            Self::Bool => Some(Type::BOOL_ARRAY),
            Self::Text => Some(Type::TEXT_ARRAY),
            Self::Varchar => Some(Type::VARCHAR_ARRAY),
            Self::Bytea => Some(Type::BYTEA_ARRAY),
            Self::Uuid => Some(Type::UUID_ARRAY),
            Self::Date => Some(Type::DATE_ARRAY),
            Self::Timestamp => Some(Type::TIMESTAMP_ARRAY),
            Self::Timestamptz => Some(Type::TIMESTAMPTZ_ARRAY),
            Self::Time => Some(Type::TIME_ARRAY),
            Self::Interval => Some(Type::INTERVAL_ARRAY),
            Self::Numeric => Some(Type::NUMERIC_ARRAY),
            Self::Json => Some(Type::JSON_ARRAY),
            Self::Jsonb => Some(Type::JSONB_ARRAY),
            Self::Inet => Some(Type::INET_ARRAY),
            Self::Cidr => Some(Type::CIDR_ARRAY),
            Self::Array1d => None,
        }
    }
}

pub fn quote_pg_cursor_name(name: &str) -> Result<String, String> {
    if name.is_empty() {
        return Err("cursor name must not be empty".to_string());
    }
    if name.as_bytes().contains(&0) {
        return Err("cursor name must not contain NUL bytes".to_string());
    }
    let mut quoted = String::with_capacity(name.len() + 2);
    quote_identifier(&mut quoted, name);
    Ok(quoted)
}

pub fn build_declare_cursor_sql(
    name: &str,
    query_sql: &str,
    with_hold: bool,
    scrollable: Option<bool>,
) -> Result<String, String> {
    let quoted_name = quote_pg_cursor_name(name)?;
    let trimmed = query_sql.trim_end();
    let clean_sql = trimmed.strip_suffix(';').unwrap_or(trimmed);
    if clean_sql.trim().is_empty() {
        return Err("cursor query SQL must not be empty".to_string());
    }
    let scroll_clause = match scrollable {
        Some(true) => "SCROLL ",
        Some(false) => "NO SCROLL ",
        None => "",
    };
    let hold_clause = if with_hold { "WITH HOLD " } else { "" };
    let mut out = String::with_capacity(quoted_name.len() + clean_sql.len() + 40);
    let _ = write!(
        out,
        "DECLARE {quoted_name} {scroll_clause}CURSOR {hold_clause}FOR {clean_sql}"
    );
    Ok(out)
}

pub fn build_fetch_cursor_sql(name: &str, count: i64) -> Result<String, String> {
    let quoted_name = quote_pg_cursor_name(name)?;
    if count < 0 {
        Ok(format!("FETCH ALL FROM {quoted_name}"))
    } else {
        Ok(format!("FETCH FORWARD {count} FROM {quoted_name}"))
    }
}

pub fn build_close_cursor_sql(name: &str) -> Result<String, String> {
    let quoted_name = quote_pg_cursor_name(name)?;
    Ok(format!("CLOSE {quoted_name}"))
}

pub fn build_copy_binary_sql(table: &str, columns: &[String]) -> String {
    let mut sql = String::with_capacity(64 + table.len() + columns.len() * 16);
    sql.push_str("COPY ");
    quote_identifier(&mut sql, table);
    sql.push_str(" (");
    for (idx, col) in columns.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
    }
    sql.push_str(") FROM STDIN (FORMAT BINARY)");
    sql
}

#[inline]
pub fn write_copy_header(out: &mut BytesMut) {
    out.extend_from_slice(PGCOPY_HEADER);
}

#[inline]
pub fn write_copy_row_header(out: &mut BytesMut, col_count: usize) -> Result<(), String> {
    let count_i16 = i16::try_from(col_count).map_err(|_| "too many columns for COPY".to_string())?;
    out.extend_from_slice(&count_i16.to_be_bytes());
    Ok(())
}

#[inline]
pub fn write_copy_null(out: &mut BytesMut) {
    out.extend_from_slice(&(-1i32).to_be_bytes());
}

#[inline]
pub fn write_copy_field_bytes(out: &mut BytesMut, data: &[u8]) -> Result<(), String> {
    let len_i32 = i32::try_from(data.len()).map_err(|_| "COPY field too large".to_string())?;
    out.extend_from_slice(&len_i32.to_be_bytes());
    out.extend_from_slice(data);
    Ok(())
}

#[inline]
pub fn write_copy_trailer(out: &mut BytesMut) {
    out.extend_from_slice(PGCOPY_TRAILER);
}

#[derive(Debug)]
pub struct PgPreEncodedBinaryParam {
    pub bytes: BytesMut,
}

impl ToSql for PgPreEncodedBinaryParam {
    fn to_sql(
        &self,
        _ty: &Type,
        out: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn StdError + Sync + Send>> {
        out.extend_from_slice(&self.bytes);
        Ok(IsNull::No)
    }

    fn encode_format(&self, _ty: &Type) -> Format {
        Format::Binary
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }

    to_sql_checked!();
}

pub struct PgBinaryArrayColBuilder {
    buf: BytesMut,
    has_null: bool,
    row_count: usize,
}

impl PgBinaryArrayColBuilder {
    pub fn new(elem_oid: u32, row_count: usize, est_bytes_per_row: usize) -> Result<Self, String> {
        let cap = 20usize.saturating_add(row_count.saturating_mul(est_bytes_per_row.max(8)));
        let mut buf = BytesMut::with_capacity(cap);
        if row_count == 0 {
            buf.extend_from_slice(&0i32.to_be_bytes());
            buf.extend_from_slice(&0i32.to_be_bytes());
            buf.extend_from_slice(&elem_oid.to_be_bytes());
        } else {
            let dim_len =
                i32::try_from(row_count).map_err(|_| "UNNEST array too large".to_string())?;
            buf.extend_from_slice(&1i32.to_be_bytes());
            buf.extend_from_slice(&0i32.to_be_bytes());
            buf.extend_from_slice(&elem_oid.to_be_bytes());
            buf.extend_from_slice(&dim_len.to_be_bytes());
            buf.extend_from_slice(&1i32.to_be_bytes());
        }
        Ok(Self {
            buf,
            has_null: false,
            row_count,
        })
    }

    #[inline]
    pub fn push_null(&mut self) {
        self.has_null = true;
        self.buf.extend_from_slice(&(-1i32).to_be_bytes());
    }

    #[inline]
    pub fn push_bytes(&mut self, data: &[u8]) -> Result<(), String> {
        let len = i32::try_from(data.len()).map_err(|_| "array element too large".to_string())?;
        self.buf.extend_from_slice(&len.to_be_bytes());
        self.buf.extend_from_slice(data);
        Ok(())
    }

    #[inline]
    pub fn reserve_len_slot(&mut self) -> usize {
        let pos = self.buf.len();
        self.buf.extend_from_slice(&0i32.to_be_bytes());
        pos
    }

    #[inline]
    pub fn buf_mut(&mut self) -> &mut BytesMut {
        &mut self.buf
    }

    #[inline]
    pub fn finish_len_slot(&mut self, slot_pos: usize) -> Result<(), String> {
        let data_len = self.buf.len() - (slot_pos + 4);
        let len_i32 =
            i32::try_from(data_len).map_err(|_| "array element too large".to_string())?;
        self.buf[slot_pos..slot_pos + 4].copy_from_slice(&len_i32.to_be_bytes());
        Ok(())
    }

    pub fn finish(mut self) -> PgPreEncodedBinaryParam {
        if self.row_count > 0 && self.has_null {
            self.buf[4..8].copy_from_slice(&1i32.to_be_bytes());
        }
        PgPreEncodedBinaryParam { bytes: self.buf }
    }
}

#[cfg(any(feature = "python", test))]
pub fn is_finite_decimal_str(s: &str) -> bool {
    !s.is_empty()
        && !s
            .bytes()
            .any(|b| b == b'n' || b == b'N' || b == b'i' || b == b'I')
}

#[cfg(any(feature = "python", test))]
pub fn write_json_escaped_str(out: &mut BytesMut, s: &str) {
    out.extend_from_slice(b"\"");
    let bytes = s.as_bytes();
    let mut start = 0usize;
    for (idx, &b) in bytes.iter().enumerate() {
        let esc: Option<&[u8]> = match b {
            b'"' => Some(b"\\\""),
            b'\\' => Some(b"\\\\"),
            0x08 => Some(b"\\b"),
            0x0c => Some(b"\\f"),
            b'\n' => Some(b"\\n"),
            b'\r' => Some(b"\\r"),
            b'\t' => Some(b"\\t"),
            0x00..=0x1f => None,
            _ => continue,
        };
        if start < idx {
            out.extend_from_slice(&bytes[start..idx]);
        }
        if let Some(rep) = esc {
            out.extend_from_slice(rep);
        } else {
            const HEX: &[u8; 16] = b"0123456789abcdef";
            let buf = [
                b'\\',
                b'u',
                b'0',
                b'0',
                HEX[(b >> 4) as usize],
                HEX[(b & 0x0f) as usize],
            ];
            out.extend_from_slice(&buf);
        }
        start = idx + 1;
    }
    if start < bytes.len() {
        out.extend_from_slice(&bytes[start..]);
    }
    out.extend_from_slice(b"\"");
}

#[cfg(feature = "python")]
pub mod py_pg_copy {
    use postgres::Row as PgRow;
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess, PyList, PyString, PyTime,
        PyTimeAccess, PyTuple,
    };

    use super::{
        is_finite_decimal_str, write_copy_header, write_copy_null, write_copy_row_header,
        write_copy_trailer, write_json_escaped_str, PgBinaryArrayColBuilder, PgBulkColKind,
        PgPreEncodedBinaryParam, PG_EPOCH_UNIX_DAYS,
    };
    use crate::wire_exec::py_wire::{
        get_cached_decimal_cls, get_cached_utc_tz, get_cached_uuid_cls, get_wire_common_keys,
    };
    use crate::wire_exec::{
        days_from_civil, encode_pg_inet, encode_pg_numeric_str, is_valid_ymd, parse_uuid_bytes,
        ymdhmsu_to_pg_micros,
    };
    use postgres::types::private::BytesMut;
    use postgres::types::Type;

    struct BulkEncodeCtx<'py> {
        py_none: *mut ffi::PyObject,
        py_true: *mut ffi::PyObject,
        uuid_cls: *mut ffi::PyObject,
        decimal_cls: *mut ffi::PyObject,
        utc_tz: *mut ffi::PyObject,
        key_int: Bound<'py, PyString>,
        key_tzinfo: Bound<'py, PyString>,
        key_utcoffset: Bound<'py, PyString>,
        key_tobytes: Bound<'py, PyString>,
        use_tz: bool,
        session_tz_is_utc: bool,
    }

    impl<'py> BulkEncodeCtx<'py> {
        fn new(py: Python<'py>, use_tz: bool, session_tz_is_utc: bool) -> PyResult<Self> {
            let py_none = py.None().as_ptr();
            let py_true = true.into_pyobject(py)?.as_ptr();
            let uuid_cls = get_cached_uuid_cls(py)
                .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("uuid import failed"))?
                .as_ptr();
            let decimal_cls = get_cached_decimal_cls(py)
                .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("decimal import failed"))?
                .as_ptr();
            let utc_tz = get_cached_utc_tz(py)
                .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("utc tz import failed"))?
                .as_ptr();
            Ok(Self {
                py_none,
                py_true,
                uuid_cls,
                decimal_cls,
                utc_tz,
                key_int: PyString::intern(py, "int"),
                key_tzinfo: PyString::intern(py, "tzinfo"),
                key_utcoffset: PyString::intern(py, "utcoffset"),
                key_tobytes: PyString::intern(py, "tobytes"),
                use_tz,
                session_tz_is_utc,
            })
        }
    }

    #[inline]
    unsafe fn write_py_json_into(
        py: Python<'_>,
        ptr: *mut ffi::PyObject,
        out: &mut BytesMut,
        ascii_only: bool,
        depth: usize,
        py_none: *mut ffi::PyObject,
        py_true: *mut ffi::PyObject,
    ) -> bool {
        if depth > 48 {
            return false;
        }
        if ptr == py_none {
            out.extend_from_slice(b"null");
            return true;
        }
        unsafe {
            if ffi::PyBool_Check(ptr) != 0 {
                if ptr == py_true {
                    out.extend_from_slice(b"true");
                } else {
                    out.extend_from_slice(b"false");
                }
                return true;
            }
            if ffi::PyLong_CheckExact(ptr) != 0 {
                let mut overflow: std::ffi::c_int = 0;
                let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                if overflow == 0 && ffi::PyErr_Occurred().is_null() {
                    let mut tmp = [0u8; 24];
                    let s = format_i64_into(v, &mut tmp);
                    out.extend_from_slice(s);
                    return true;
                }
                if !ffi::PyErr_Occurred().is_null() {
                    ffi::PyErr_Clear();
                }
                let bound = Bound::from_borrowed_ptr(py, ptr);
                let Ok(s_obj) = bound.str() else {
                    return false;
                };
                let Ok(s) = s_obj.to_str() else {
                    return false;
                };
                out.extend_from_slice(s.as_bytes());
                return true;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                let f = ffi::PyFloat_AS_DOUBLE(ptr);
                if !f.is_finite() {
                    return false;
                }
                let bound = Bound::from_borrowed_ptr(py, ptr);
                let Ok(r_obj) = bound.repr() else {
                    return false;
                };
                let Ok(s) = r_obj.to_str() else {
                    return false;
                };
                out.extend_from_slice(s.as_bytes());
                return true;
            }
            if ffi::PyUnicode_CheckExact(ptr) != 0 {
                let mut size: ffi::Py_ssize_t = 0;
                let data_ptr = ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size);
                if data_ptr.is_null() {
                    ffi::PyErr_Clear();
                    return false;
                }
                let bytes = std::slice::from_raw_parts(data_ptr as *const u8, size as usize);
                if bytes.contains(&0) {
                    return false;
                }
                let Ok(s) = std::str::from_utf8(bytes) else {
                    return false;
                };
                if ascii_only && !s.is_ascii() {
                    return false;
                }
                write_json_escaped_str(out, s);
                return true;
            }
            if ffi::PyList_CheckExact(ptr) != 0 {
                let len = ffi::PyList_GET_SIZE(ptr);
                out.extend_from_slice(b"[");
                for i in 0..len {
                    if i > 0 {
                        out.extend_from_slice(b", ");
                    }
                    let item = ffi::PyList_GET_ITEM(ptr, i);
                    if !write_py_json_into(
                        py,
                        item,
                        out,
                        ascii_only,
                        depth + 1,
                        py_none,
                        py_true,
                    ) {
                        return false;
                    }
                }
                out.extend_from_slice(b"]");
                return true;
            }
            if ffi::PyTuple_CheckExact(ptr) != 0 {
                let len = ffi::PyTuple_GET_SIZE(ptr);
                out.extend_from_slice(b"[");
                for i in 0..len {
                    if i > 0 {
                        out.extend_from_slice(b", ");
                    }
                    let item = ffi::PyTuple_GET_ITEM(ptr, i);
                    if !write_py_json_into(
                        py,
                        item,
                        out,
                        ascii_only,
                        depth + 1,
                        py_none,
                        py_true,
                    ) {
                        return false;
                    }
                }
                out.extend_from_slice(b"]");
                return true;
            }
            if ffi::PyDict_CheckExact(ptr) != 0 {
                out.extend_from_slice(b"{");
                let mut pos: ffi::Py_ssize_t = 0;
                let mut key: *mut ffi::PyObject = std::ptr::null_mut();
                let mut val: *mut ffi::PyObject = std::ptr::null_mut();
                let mut first = true;
                while ffi::PyDict_Next(ptr, &mut pos, &mut key, &mut val) != 0 {
                    if ffi::PyUnicode_CheckExact(key) == 0 {
                        return false;
                    }
                    let mut ksize: ffi::Py_ssize_t = 0;
                    let kptr = ffi::PyUnicode_AsUTF8AndSize(key, &mut ksize);
                    if kptr.is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    let kbytes = std::slice::from_raw_parts(kptr as *const u8, ksize as usize);
                    if kbytes.contains(&0) {
                        return false;
                    }
                    let Ok(ks) = std::str::from_utf8(kbytes) else {
                        return false;
                    };
                    if ascii_only && !ks.is_ascii() {
                        return false;
                    }
                    if !first {
                        out.extend_from_slice(b", ");
                    }
                    first = false;
                    write_json_escaped_str(out, ks);
                    out.extend_from_slice(b": ");
                    if !write_py_json_into(
                        py,
                        val,
                        out,
                        ascii_only,
                        depth + 1,
                        py_none,
                        py_true,
                    ) {
                        return false;
                    }
                }
                out.extend_from_slice(b"}");
                return true;
            }
        }
        false
    }

    #[inline]
    fn format_i64_into(val: i64, buf: &mut [u8; 24]) -> &[u8] {
        let mut idx = buf.len();
        let neg = val < 0;
        let mut n: u64 = if neg {
            val.wrapping_neg() as u64
        } else {
            val as u64
        };
        if n == 0 {
            idx -= 1;
            buf[idx] = b'0';
            return &buf[idx..];
        }
        while n > 0 {
            idx -= 1;
            buf[idx] = b'0' + (n % 10) as u8;
            n /= 10;
        }
        if neg {
            idx -= 1;
            buf[idx] = b'-';
        }
        &buf[idx..]
    }

    unsafe fn encode_py_scalar_binary(
        py: Python<'_>,
        ptr: *mut ffi::PyObject,
        kind: PgBulkColKind,
        ctx: &BulkEncodeCtx<'_>,
        out: &mut BytesMut,
    ) -> bool {
        unsafe {
            match kind {
                PgBulkColKind::Int2 => {
                    if ffi::PyLong_CheckExact(ptr) == 0 {
                        return false;
                    }
                    let mut overflow: std::ffi::c_int = 0;
                    let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 || !ffi::PyErr_Occurred().is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    let Ok(v16) = i16::try_from(v) else {
                        return false;
                    };
                    out.extend_from_slice(&v16.to_be_bytes());
                    true
                }
                PgBulkColKind::Int4 => {
                    if ffi::PyLong_CheckExact(ptr) == 0 {
                        return false;
                    }
                    let mut overflow: std::ffi::c_int = 0;
                    let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 || !ffi::PyErr_Occurred().is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    let Ok(v32) = i32::try_from(v) else {
                        return false;
                    };
                    out.extend_from_slice(&v32.to_be_bytes());
                    true
                }
                PgBulkColKind::Int8 => {
                    if ffi::PyLong_CheckExact(ptr) == 0 {
                        return false;
                    }
                    let mut overflow: std::ffi::c_int = 0;
                    let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 || !ffi::PyErr_Occurred().is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    out.extend_from_slice(&v.to_be_bytes());
                    true
                }
                PgBulkColKind::Float4 => {
                    let f: f32 = if ffi::PyFloat_CheckExact(ptr) != 0 {
                        ffi::PyFloat_AS_DOUBLE(ptr) as f32
                    } else if ffi::PyLong_CheckExact(ptr) != 0 {
                        let mut overflow: std::ffi::c_int = 0;
                        let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                        if overflow != 0 || !ffi::PyErr_Occurred().is_null() {
                            ffi::PyErr_Clear();
                            return false;
                        }
                        v as f32
                    } else {
                        return false;
                    };
                    out.extend_from_slice(&f.to_bits().to_be_bytes());
                    true
                }
                PgBulkColKind::Float8 => {
                    let f: f64 = if ffi::PyFloat_CheckExact(ptr) != 0 {
                        ffi::PyFloat_AS_DOUBLE(ptr)
                    } else if ffi::PyLong_CheckExact(ptr) != 0 {
                        let mut overflow: std::ffi::c_int = 0;
                        let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                        if overflow != 0
                            || !ffi::PyErr_Occurred().is_null()
                            || !(-9_007_199_254_740_992..=9_007_199_254_740_992).contains(&v)
                        {
                            if !ffi::PyErr_Occurred().is_null() {
                                ffi::PyErr_Clear();
                            }
                            return false;
                        }
                        v as f64
                    } else {
                        return false;
                    };
                    out.extend_from_slice(&f.to_bits().to_be_bytes());
                    true
                }
                PgBulkColKind::Bool => {
                    if ffi::PyBool_Check(ptr) == 0 {
                        return false;
                    }
                    out.extend_from_slice(&[u8::from(ptr == ctx.py_true)]);
                    true
                }
                PgBulkColKind::Text | PgBulkColKind::Varchar => {
                    if ffi::PyUnicode_CheckExact(ptr) == 0 {
                        return false;
                    }
                    let mut size: ffi::Py_ssize_t = 0;
                    let data_ptr = ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size);
                    if data_ptr.is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    let bytes = std::slice::from_raw_parts(data_ptr as *const u8, size as usize);
                    if bytes.contains(&0) {
                        return false;
                    }
                    out.extend_from_slice(bytes);
                    true
                }
                PgBulkColKind::Bytea => {
                    if ffi::PyBytes_CheckExact(ptr) != 0 {
                        let len = ffi::PyBytes_Size(ptr);
                        if len < 0 {
                            ffi::PyErr_Clear();
                            return false;
                        }
                        let data_ptr = ffi::PyBytes_AS_STRING(ptr) as *const u8;
                        out.extend_from_slice(std::slice::from_raw_parts(data_ptr, len as usize));
                        return true;
                    }
                    if ffi::PyByteArray_CheckExact(ptr) != 0 {
                        let len = ffi::PyByteArray_GET_SIZE(ptr) as usize;
                        let data_ptr = ffi::PyByteArray_AS_STRING(ptr) as *const u8;
                        out.extend_from_slice(std::slice::from_raw_parts(data_ptr, len));
                        return true;
                    }
                    if ffi::PyMemoryView_Check(ptr) != 0 {
                        let bound = Bound::from_borrowed_ptr(py, ptr);
                        let Ok(b_obj) = bound.call_method0(&ctx.key_tobytes) else {
                            return false;
                        };
                        let Ok(bytes) = b_obj.extract::<Vec<u8>>() else {
                            return false;
                        };
                        out.extend_from_slice(&bytes);
                        return true;
                    }
                    false
                }
                PgBulkColKind::Uuid => {
                    if ffi::Py_TYPE(ptr) as *mut ffi::PyObject == ctx.uuid_cls {
                        let bound = Bound::from_borrowed_ptr(py, ptr);
                        let Ok(int_obj) = bound.getattr(&ctx.key_int) else {
                            return false;
                        };
                        let Ok(u) = int_obj.extract::<u128>() else {
                            return false;
                        };
                        out.extend_from_slice(&u.to_be_bytes());
                        return true;
                    }
                    if ffi::PyUnicode_CheckExact(ptr) != 0 {
                        let mut size: ffi::Py_ssize_t = 0;
                        let data_ptr = ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size);
                        if data_ptr.is_null() {
                            ffi::PyErr_Clear();
                            return false;
                        }
                        let bytes =
                            std::slice::from_raw_parts(data_ptr as *const u8, size as usize);
                        let Ok(s) = std::str::from_utf8(bytes) else {
                            return false;
                        };
                        let Some(raw) = parse_uuid_bytes(s) else {
                            return false;
                        };
                        out.extend_from_slice(&raw);
                        return true;
                    }
                    false
                }
                PgBulkColKind::Date => {
                    let bound = Bound::from_borrowed_ptr(py, ptr);
                    if !bound.is_instance_of::<PyDate>() || bound.is_instance_of::<PyDateTime>() {
                        return false;
                    }
                    let Ok(d) = bound.cast::<PyDate>() else {
                        return false;
                    };
                    let y = d.get_year();
                    let m = d.get_month();
                    let day = d.get_day();
                    if !is_valid_ymd(y, m, day) {
                        return false;
                    }
                    let Ok(pg_days) = i32::try_from(days_from_civil(y, m, day) - PG_EPOCH_UNIX_DAYS)
                    else {
                        return false;
                    };
                    out.extend_from_slice(&pg_days.to_be_bytes());
                    true
                }
                PgBulkColKind::Timestamp => {
                    let bound = Bound::from_borrowed_ptr(py, ptr);
                    if !bound.is_instance_of::<PyDateTime>() {
                        return false;
                    }
                    let Ok(tzinfo) = bound.getattr(&ctx.key_tzinfo) else {
                        return false;
                    };
                    if !tzinfo.is_none() {
                        return false;
                    }
                    let Ok(dt) = bound.cast::<PyDateTime>() else {
                        return false;
                    };
                    let Some(us) = ymdhmsu_to_pg_micros(
                        dt.get_year(),
                        dt.get_month(),
                        dt.get_day(),
                        dt.get_hour(),
                        dt.get_minute(),
                        dt.get_second(),
                        dt.get_microsecond(),
                        0,
                    ) else {
                        return false;
                    };
                    out.extend_from_slice(&us.to_be_bytes());
                    true
                }
                PgBulkColKind::Timestamptz => {
                    let bound = Bound::from_borrowed_ptr(py, ptr);
                    if !bound.is_instance_of::<PyDateTime>() {
                        return false;
                    }
                    let Ok(tzinfo) = bound.getattr(&ctx.key_tzinfo) else {
                        return false;
                    };
                    let offset_us: i64 = if ctx.use_tz {
                        if tzinfo.is_none() {
                            return false;
                        }
                        if tzinfo.as_ptr() == ctx.utc_tz {
                            0
                        } else {
                            let Ok(off) = bound.call_method0(&ctx.key_utcoffset) else {
                                return false;
                            };
                            if off.is_none() {
                                return false;
                            }
                            let Ok(td) = off.cast::<PyDelta>() else {
                                return false;
                            };
                            (i64::from(td.get_days()) * 86_400 + i64::from(td.get_seconds()))
                                * 1_000_000
                                + i64::from(td.get_microseconds())
                        }
                    } else {
                        if !tzinfo.is_none() || !ctx.session_tz_is_utc {
                            return false;
                        }
                        0
                    };
                    let Ok(dt) = bound.cast::<PyDateTime>() else {
                        return false;
                    };
                    let Some(us) = ymdhmsu_to_pg_micros(
                        dt.get_year(),
                        dt.get_month(),
                        dt.get_day(),
                        dt.get_hour(),
                        dt.get_minute(),
                        dt.get_second(),
                        dt.get_microsecond(),
                        offset_us,
                    ) else {
                        return false;
                    };
                    out.extend_from_slice(&us.to_be_bytes());
                    true
                }
                PgBulkColKind::Time => {
                    let bound = Bound::from_borrowed_ptr(py, ptr);
                    if !bound.is_instance_of::<PyTime>() {
                        return false;
                    }
                    let Ok(tzinfo) = bound.getattr(&ctx.key_tzinfo) else {
                        return false;
                    };
                    if !tzinfo.is_none() {
                        return false;
                    }
                    let Ok(t) = bound.cast::<PyTime>() else {
                        return false;
                    };
                    let total_us = ((i64::from(t.get_hour()) * 3600
                        + i64::from(t.get_minute()) * 60
                        + i64::from(t.get_second()))
                        * 1_000_000)
                        + i64::from(t.get_microsecond());
                    out.extend_from_slice(&total_us.to_be_bytes());
                    true
                }
                PgBulkColKind::Interval => {
                    let bound = Bound::from_borrowed_ptr(py, ptr);
                    if !bound.is_instance_of::<PyDelta>() {
                        return false;
                    }
                    let Ok(td) = bound.cast::<PyDelta>() else {
                        return false;
                    };
                    let days = td.get_days();
                    let micros =
                        i64::from(td.get_seconds()) * 1_000_000 + i64::from(td.get_microseconds());
                    out.extend_from_slice(&micros.to_be_bytes());
                    out.extend_from_slice(&days.to_be_bytes());
                    out.extend_from_slice(&0i32.to_be_bytes());
                    true
                }
                PgBulkColKind::Numeric => {
                    if ffi::Py_TYPE(ptr) as *mut ffi::PyObject == ctx.decimal_cls {
                        let bound = Bound::from_borrowed_ptr(py, ptr);
                        let Ok(s_obj) = bound.str() else {
                            return false;
                        };
                        let Ok(s) = s_obj.to_str() else {
                            return false;
                        };
                        if !is_finite_decimal_str(s) {
                            return false;
                        }
                        return encode_pg_numeric_str(s, out).is_ok();
                    }
                    if ffi::PyLong_CheckExact(ptr) != 0 {
                        let mut overflow: std::ffi::c_int = 0;
                        let v = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                        if overflow == 0 && ffi::PyErr_Occurred().is_null() {
                            let mut tmp = [0u8; 24];
                            let s_bytes = format_i64_into(v, &mut tmp);
                            if let Ok(s) = std::str::from_utf8(s_bytes) {
                                return encode_pg_numeric_str(s, out).is_ok();
                            }
                            return false;
                        }
                        if !ffi::PyErr_Occurred().is_null() {
                            ffi::PyErr_Clear();
                        }
                        let bound = Bound::from_borrowed_ptr(py, ptr);
                        let Ok(s_obj) = bound.str() else {
                            return false;
                        };
                        let Ok(s) = s_obj.to_str() else {
                            return false;
                        };
                        return encode_pg_numeric_str(s, out).is_ok();
                    }
                    if ffi::PyUnicode_CheckExact(ptr) != 0 {
                        let mut size: ffi::Py_ssize_t = 0;
                        let data_ptr = ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size);
                        if data_ptr.is_null() {
                            ffi::PyErr_Clear();
                            return false;
                        }
                        let bytes =
                            std::slice::from_raw_parts(data_ptr as *const u8, size as usize);
                        let Ok(s) = std::str::from_utf8(bytes) else {
                            return false;
                        };
                        if !is_finite_decimal_str(s) {
                            return false;
                        }
                        return encode_pg_numeric_str(s, out).is_ok();
                    }
                    false
                }
                PgBulkColKind::Json => {
                    write_py_json_into(py, ptr, out, true, 0, ctx.py_none, ctx.py_true)
                }
                PgBulkColKind::Jsonb => {
                    out.extend_from_slice(&[1u8]);
                    write_py_json_into(py, ptr, out, false, 0, ctx.py_none, ctx.py_true)
                }
                PgBulkColKind::Inet | PgBulkColKind::Cidr => {
                    if ffi::PyUnicode_CheckExact(ptr) == 0 {
                        return false;
                    }
                    let mut size: ffi::Py_ssize_t = 0;
                    let data_ptr = ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size);
                    if data_ptr.is_null() {
                        ffi::PyErr_Clear();
                        return false;
                    }
                    let bytes = std::slice::from_raw_parts(data_ptr as *const u8, size as usize);
                    let Ok(s) = std::str::from_utf8(bytes) else {
                        return false;
                    };
                    if s.is_empty() {
                        return false;
                    }
                    let Some(raw) = encode_pg_inet(s, kind == PgBulkColKind::Cidr) else {
                        return false;
                    };
                    out.extend_from_slice(&raw);
                    true
                }
                PgBulkColKind::Array1d => false,
            }
        }
    }

    unsafe fn encode_py_array_1d_binary(
        py: Python<'_>,
        ptr: *mut ffi::PyObject,
        elem_kind: PgBulkColKind,
        max_chars: Option<usize>,
        ctx: &BulkEncodeCtx<'_>,
        out: &mut BytesMut,
    ) -> bool {
        let Some(elem_oid) = elem_kind.pg_scalar_oid() else {
            return false;
        };
        unsafe {
            let (is_list, len) = if ffi::PyList_CheckExact(ptr) != 0 {
                (true, ffi::PyList_GET_SIZE(ptr) as usize)
            } else if ffi::PyTuple_CheckExact(ptr) != 0 {
                (false, ffi::PyTuple_GET_SIZE(ptr) as usize)
            } else {
                return false;
            };
            if len == 0 {
                out.extend_from_slice(&0i32.to_be_bytes());
                out.extend_from_slice(&0i32.to_be_bytes());
                out.extend_from_slice(&elem_oid.to_be_bytes());
                return true;
            }
            let Ok(dim_len) = i32::try_from(len) else {
                return false;
            };
            let hdr_pos = out.len();
            out.extend_from_slice(&1i32.to_be_bytes());
            out.extend_from_slice(&0i32.to_be_bytes());
            out.extend_from_slice(&elem_oid.to_be_bytes());
            out.extend_from_slice(&dim_len.to_be_bytes());
            out.extend_from_slice(&1i32.to_be_bytes());
            let mut has_null = false;
            for idx in 0..len {
                let item_ptr = if is_list {
                    ffi::PyList_GET_ITEM(ptr, idx as isize)
                } else {
                    ffi::PyTuple_GET_ITEM(ptr, idx as isize)
                };
                if item_ptr == ctx.py_none {
                    has_null = true;
                    out.extend_from_slice(&(-1i32).to_be_bytes());
                } else {
                    let slot = out.len();
                    out.extend_from_slice(&0i32.to_be_bytes());
                    if !encode_py_scalar_binary(py, item_ptr, elem_kind, ctx, out) {
                        return false;
                    }
                    let el_len = out.len() - (slot + 4);
                    if elem_kind == PgBulkColKind::Varchar
                        && let Some(limit) = max_chars
                        && el_len > limit
                        && ffi::PyUnicode_GetLength(item_ptr) as usize > limit
                    {
                        return false;
                    }
                    let Ok(el_len_i32) = i32::try_from(el_len) else {
                        return false;
                    };
                    out[slot..slot + 4].copy_from_slice(&el_len_i32.to_be_bytes());
                }
            }
            if has_null {
                out[hdr_pos + 4..hdr_pos + 8].copy_from_slice(&1i32.to_be_bytes());
            }
            true
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn encode_py_objs_to_copy_binary(
        py: Python<'_>,
        objs: &Bound<'_, PyList>,
        start: usize,
        end: usize,
        attnames: &Bound<'_, PyTuple>,
        col_specs: &[(u8, u8)],
        check_model_cls: Option<&Bound<'_, PyAny>>,
        require_non_null_col_idx: Option<usize>,
        array_widths: Option<&[Option<usize>]>,
        use_tz: bool,
        session_tz_is_utc: bool,
    ) -> PyResult<Option<BytesMut>> {
        let col_count = attnames.len();
        if col_count == 0 || col_specs.len() != col_count || end > objs.len() || start >= end {
            return Ok(None);
        }
        let mut parsed_cols: Vec<(PgBulkColKind, Option<PgBulkColKind>)> =
            Vec::with_capacity(col_count);
        for &(tag, elem_tag) in col_specs {
            let Some(kind) = PgBulkColKind::from_tag(tag) else {
                return Ok(None);
            };
            let elem_kind = if kind == PgBulkColKind::Array1d {
                let Some(ek) = PgBulkColKind::from_tag(elem_tag) else {
                    return Ok(None);
                };
                if ek == PgBulkColKind::Array1d {
                    return Ok(None);
                }
                Some(ek)
            } else {
                None
            };
            parsed_cols.push((kind, elem_kind));
        }

        let ctx = BulkEncodeCtx::new(py, use_tz, session_tz_is_utc)?;
        let model_cls_ptr = check_model_cls.map(|c| c.as_ptr());

        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        unsafe {
            for idx in 0..col_count {
                attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
            }
        }

        let row_count = end - start;
        let est_cap = 32usize.saturating_add(row_count.saturating_mul(col_count.saturating_mul(24)));
        let mut buf = BytesMut::with_capacity(est_cap);
        write_copy_header(&mut buf);

        unsafe {
            for row_idx in start..end {
                let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
                if let Some(expected_cls) = model_cls_ptr {
                    if ffi::Py_TYPE(obj_ptr) as *mut ffi::PyObject != expected_cls {
                        return Ok(None);
                    }
                }
                let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
                if obj_dict.is_null() {
                    return Err(PyErr::fetch(py));
                }
                if write_copy_row_header(&mut buf, col_count).is_err() {
                    ffi::Py_DECREF(obj_dict);
                    return Ok(None);
                }
                for col_idx in 0..col_count {
                    let val_ptr = ffi::PyDict_GetItem(obj_dict, attname_ptrs[col_idx]);
                    if val_ptr.is_null() {
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    }
                    if val_ptr == ctx.py_none {
                        if require_non_null_col_idx == Some(col_idx) {
                            ffi::Py_DECREF(obj_dict);
                            return Ok(None);
                        }
                        write_copy_null(&mut buf);
                        continue;
                    }
                    let slot = buf.len();
                    buf.extend_from_slice(&0i32.to_be_bytes());
                    let (kind, elem_kind) = parsed_cols[col_idx];
                    let ok = if kind == PgBulkColKind::Array1d {
                        encode_py_array_1d_binary(
                            py,
                            val_ptr,
                            elem_kind.expect("validated"),
                            array_widths.and_then(|w| w.get(col_idx)).copied().flatten(),
                            &ctx,
                            &mut buf,
                        )
                    } else {
                        encode_py_scalar_binary(py, val_ptr, kind, &ctx, &mut buf)
                    };
                    if !ok {
                        if !ffi::PyErr_Occurred().is_null() {
                            ffi::PyErr_Clear();
                        }
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    }
                    let field_len = buf.len() - (slot + 4);
                    let Ok(field_len_i32) = i32::try_from(field_len) else {
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    };
                    buf[slot..slot + 4].copy_from_slice(&field_len_i32.to_be_bytes());
                }
                ffi::Py_DECREF(obj_dict);
            }
        }
        write_copy_trailer(&mut buf);
        Ok(Some(buf))
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn encode_py_objs_to_unnest_arrays(
        py: Python<'_>,
        objs: &Bound<'_, PyList>,
        start: usize,
        end: usize,
        attnames: &Bound<'_, PyTuple>,
        col_specs: &[(u8, u8)],
        check_model_cls: Option<&Bound<'_, PyAny>>,
        require_pk_none_attname: Option<&Bound<'_, PyString>>,
        use_tz: bool,
        session_tz_is_utc: bool,
    ) -> PyResult<Option<Vec<(PgPreEncodedBinaryParam, Type)>>> {
        let col_count = attnames.len();
        if col_count == 0 || col_specs.len() != col_count || end > objs.len() || start >= end {
            return Ok(None);
        }
        let row_count = end - start;
        let mut parsed_cols: Vec<(PgBulkColKind, Type)> = Vec::with_capacity(col_count);
        let mut builders: Vec<PgBinaryArrayColBuilder> = Vec::with_capacity(col_count);
        for &(tag, _elem_tag) in col_specs {
            let Some(kind) = PgBulkColKind::from_tag(tag) else {
                return Ok(None);
            };
            let (Some(elem_oid), Some(arr_ty)) = (kind.pg_scalar_oid(), kind.pg_array_type())
            else {
                return Ok(None);
            };
            let est = match kind {
                PgBulkColKind::Text | PgBulkColKind::Varchar | PgBulkColKind::Json | PgBulkColKind::Jsonb => 28,
                PgBulkColKind::Uuid | PgBulkColKind::Interval => 20,
                _ => 12,
            };
            let Ok(builder) = PgBinaryArrayColBuilder::new(elem_oid, row_count, est) else {
                return Ok(None);
            };
            parsed_cols.push((kind, arr_ty));
            builders.push(builder);
        }

        let ctx = BulkEncodeCtx::new(py, use_tz, session_tz_is_utc)?;
        let model_cls_ptr = check_model_cls.map(|c| c.as_ptr());
        let pk_none_ptr = require_pk_none_attname.map(|s| s.as_ptr());

        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        unsafe {
            for idx in 0..col_count {
                attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
            }
        }

        unsafe {
            for row_idx in start..end {
                let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
                if let Some(expected_cls) = model_cls_ptr {
                    if ffi::Py_TYPE(obj_ptr) as *mut ffi::PyObject != expected_cls {
                        return Ok(None);
                    }
                }
                let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
                if obj_dict.is_null() {
                    return Err(PyErr::fetch(py));
                }
                if let Some(pk_key) = pk_none_ptr {
                    let pk_val = ffi::PyDict_GetItem(obj_dict, pk_key);
                    if !pk_val.is_null() && pk_val != ctx.py_none {
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    }
                }
                for col_idx in 0..col_count {
                    let val_ptr = ffi::PyDict_GetItem(obj_dict, attname_ptrs[col_idx]);
                    if val_ptr.is_null() {
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    }
                    let builder = &mut builders[col_idx];
                    if val_ptr == ctx.py_none {
                        builder.push_null();
                        continue;
                    }
                    let slot = builder.reserve_len_slot();
                    let ok = encode_py_scalar_binary(
                        py,
                        val_ptr,
                        parsed_cols[col_idx].0,
                        &ctx,
                        builder.buf_mut(),
                    );
                    if !ok || builder.finish_len_slot(slot).is_err() {
                        if !ffi::PyErr_Occurred().is_null() {
                            ffi::PyErr_Clear();
                        }
                        ffi::Py_DECREF(obj_dict);
                        return Ok(None);
                    }
                }
                ffi::Py_DECREF(obj_dict);
            }
        }

        let out = builders
            .into_iter()
            .zip(parsed_cols)
            .map(|(b, (_kind, arr_ty))| (b.finish(), arr_ty))
            .collect();
        Ok(Some(out))
    }

    pub(crate) fn finalize_bulk_objs_state(
        py: Python<'_>,
        objs: &Bound<'_, PyList>,
        start: usize,
        end: usize,
        db_alias: &Bound<'_, PyString>,
    ) -> PyResult<()> {
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let py_false = false.into_pyobject(py)?.to_owned();

        unsafe {
            for row_idx in start..end {
                let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
                let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
                if obj_dict.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let state_ptr = ffi::PyDict_GetItem(obj_dict, key_state);
                if !state_ptr.is_null() {
                    let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
                    if !state_dict.is_null() {
                        ffi::PyDict_SetItem(state_dict, key_db, db_alias.as_ptr());
                        ffi::PyDict_SetItem(state_dict, key_adding, py_false.as_ptr());
                        ffi::Py_DECREF(state_dict);
                    }
                }
                ffi::Py_DECREF(obj_dict);
            }
        }
        Ok(())
    }

    pub(crate) fn finalize_bulk_objs_with_returned_pks(
        py: Python<'_>,
        objs: &Bound<'_, PyList>,
        start: usize,
        end: usize,
        pk_attname: &Bound<'_, PyString>,
        db_alias: &Bound<'_, PyString>,
        pg_rows: &[PgRow],
    ) -> PyResult<()> {
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let py_false = false.into_pyobject(py)?.to_owned();

        let pk_ty = pg_rows
            .first()
            .and_then(|r| r.columns().first())
            .map(|c| c.type_().clone());

        unsafe {
            for (offset, row_idx) in (start..end).enumerate() {
                let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
                let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
                if obj_dict.is_null() {
                    return Err(PyErr::fetch(py));
                }
                if let Some(row) = pg_rows.get(offset) {
                    let pk_py: Bound<'_, PyAny> = match pk_ty.as_ref() {
                        Some(t) if *t == Type::INT8 => {
                            let v: i64 = row.try_get(0).map_err(|e| {
                                pyo3::exceptions::PyRuntimeError::new_err(e.to_string())
                            })?;
                            v.into_pyobject(py)?.into_any()
                        }
                        Some(t) if *t == Type::INT4 => {
                            let v: i32 = row.try_get(0).map_err(|e| {
                                pyo3::exceptions::PyRuntimeError::new_err(e.to_string())
                            })?;
                            v.into_pyobject(py)?.into_any()
                        }
                        Some(t) if *t == Type::INT2 => {
                            let v: i16 = row.try_get(0).map_err(|e| {
                                pyo3::exceptions::PyRuntimeError::new_err(e.to_string())
                            })?;
                            v.into_pyobject(py)?.into_any()
                        }
                        _ => {
                            let v: String = row.try_get(0).map_err(|e| {
                                pyo3::exceptions::PyRuntimeError::new_err(e.to_string())
                            })?;
                            v.into_pyobject(py)?.into_any()
                        }
                    };
                    ffi::PyDict_SetItem(obj_dict, pk_attname.as_ptr(), pk_py.as_ptr());
                }
                let state_ptr = ffi::PyDict_GetItem(obj_dict, key_state);
                if !state_ptr.is_null() {
                    let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
                    if !state_dict.is_null() {
                        ffi::PyDict_SetItem(state_dict, key_db, db_alias.as_ptr());
                        ffi::PyDict_SetItem(state_dict, key_adding, py_false.as_ptr());
                        ffi::Py_DECREF(state_dict);
                    }
                }
                ffi::Py_DECREF(obj_dict);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn copy_header_and_trailer_match_pg_spec() {
        let mut buf = BytesMut::new();
        write_copy_header(&mut buf);
        assert_eq!(buf.len(), 19);
        assert_eq!(&buf[..11], b"PGCOPY\n\xff\r\n\0");
        assert_eq!(&buf[11..15], &[0, 0, 0, 0]);
        assert_eq!(&buf[15..19], &[0, 0, 0, 0]);

        write_copy_row_header(&mut buf, 2).unwrap();
        write_copy_field_bytes(&mut buf, &42i32.to_be_bytes()).unwrap();
        write_copy_null(&mut buf);
        write_copy_trailer(&mut buf);

        assert_eq!(&buf[19..21], &2i16.to_be_bytes());
        assert_eq!(&buf[21..25], &4i32.to_be_bytes());
        assert_eq!(&buf[25..29], &42i32.to_be_bytes());
        assert_eq!(&buf[29..33], &(-1i32).to_be_bytes());
        assert_eq!(&buf[33..35], &(-1i16).to_be_bytes());
    }

    #[test]
    fn binary_array_col_builder_tracks_null_flag_and_elements() {
        let mut b = PgBinaryArrayColBuilder::new(Type::INT4.oid(), 3, 8).unwrap();
        b.push_bytes(&10i32.to_be_bytes()).unwrap();
        b.push_null();
        b.push_bytes(&(-5i32).to_be_bytes()).unwrap();
        let param = b.finish();
        let raw = &param.bytes;
        assert_eq!(i32::from_be_bytes(raw[0..4].try_into().unwrap()), 1);
        assert_eq!(i32::from_be_bytes(raw[4..8].try_into().unwrap()), 1);
        assert_eq!(
            u32::from_be_bytes(raw[8..12].try_into().unwrap()),
            Type::INT4.oid()
        );
        assert_eq!(i32::from_be_bytes(raw[12..16].try_into().unwrap()), 3);
        assert_eq!(i32::from_be_bytes(raw[16..20].try_into().unwrap()), 1);
        assert_eq!(i32::from_be_bytes(raw[20..24].try_into().unwrap()), 4);
        assert_eq!(i32::from_be_bytes(raw[24..28].try_into().unwrap()), 10);
        assert_eq!(i32::from_be_bytes(raw[28..32].try_into().unwrap()), -1);
        assert_eq!(i32::from_be_bytes(raw[32..36].try_into().unwrap()), 4);
        assert_eq!(i32::from_be_bytes(raw[36..40].try_into().unwrap()), -5);
    }

    #[test]
    fn binary_array_col_builder_without_nulls_clears_null_flag() {
        let mut b = PgBinaryArrayColBuilder::new(Type::BOOL.oid(), 2, 4).unwrap();
        b.push_bytes(&[1u8]).unwrap();
        b.push_bytes(&[0u8]).unwrap();
        let param = b.finish();
        let raw = &param.bytes;
        assert_eq!(i32::from_be_bytes(raw[4..8].try_into().unwrap()), 0);
        assert_eq!(raw.len(), 20 + 5 + 5);
    }

    #[test]
    fn cursor_sql_builders_quote_identifiers_and_handle_clauses() {
        assert!(quote_pg_cursor_name("").is_err());
        assert!(quote_pg_cursor_name("bad\0name").is_err());
        assert_eq!(quote_pg_cursor_name("c\"1").unwrap(), "\"c\"\"1\"");

        let decl = build_declare_cursor_sql("cur_1", "SELECT 1;", false, Some(false)).unwrap();
        assert_eq!(decl, "DECLARE \"cur_1\" NO SCROLL CURSOR FOR SELECT 1");

        let decl_hold =
            build_declare_cursor_sql("cur\"2", "SELECT * FROM t", true, Some(true)).unwrap();
        assert_eq!(
            decl_hold,
            "DECLARE \"cur\"\"2\" SCROLL CURSOR WITH HOLD FOR SELECT * FROM t"
        );

        assert_eq!(
            build_fetch_cursor_sql("cur_1", 50).unwrap(),
            "FETCH FORWARD 50 FROM \"cur_1\""
        );
        assert_eq!(
            build_fetch_cursor_sql("cur_1", -1).unwrap(),
            "FETCH ALL FROM \"cur_1\""
        );
        assert_eq!(
            build_close_cursor_sql("cur_1").unwrap(),
            "CLOSE \"cur_1\""
        );
    }

    #[test]
    fn copy_sql_builder_quotes_table_and_columns() {
        let sql = build_copy_binary_sql(
            "my\"table",
            &["id".to_string(), "col\"a".to_string()],
        );
        assert_eq!(
            sql,
            "COPY \"my\"\"table\" (\"id\", \"col\"\"a\") FROM STDIN (FORMAT BINARY)"
        );
    }

    #[test]
    fn finite_decimal_guard_and_json_escaping() {
        assert!(is_finite_decimal_str("123.45"));
        assert!(is_finite_decimal_str("-0.0001"));
        assert!(is_finite_decimal_str("1.5E+10"));
        assert!(!is_finite_decimal_str("NaN"));
        assert!(!is_finite_decimal_str("sNaN"));
        assert!(!is_finite_decimal_str("Infinity"));
        assert!(!is_finite_decimal_str("-Infinity"));

        let mut buf = BytesMut::new();
        write_json_escaped_str(&mut buf, "a\"b\\c\nd\te\x01");
        assert_eq!(&buf[..], b"\"a\\\"b\\\\c\\nd\\te\\u0001\"");
    }

    #[test]
    fn pg_bulk_col_kind_oids_and_arrays_complete() {
        for tag in 1..=20u8 {
            let kind = PgBulkColKind::from_tag(tag).unwrap();
            assert!(kind.pg_scalar_oid().is_some());
            assert!(kind.pg_array_type().is_some());
        }
        assert_eq!(
            PgBulkColKind::from_tag(PG_COL_ARRAY_1D),
            Some(PgBulkColKind::Array1d)
        );
        assert!(PgBulkColKind::Array1d.pg_scalar_oid().is_none());
        assert_eq!(PgBulkColKind::Varchar.pg_scalar_oid(), Some(1043));
        assert_eq!(PgBulkColKind::Text.pg_scalar_oid(), Some(25));
    }

    #[test]
    fn numeric_inet_uuid_temporal_binary_helpers_roundtrip_size() {
        let mut num_buf = BytesMut::new();
        encode_pg_numeric_str("-12345.67890", &mut num_buf).unwrap();
        assert!(num_buf.len() >= 8);
        assert_eq!(u16::from_be_bytes(num_buf[4..6].try_into().unwrap()), 0x4000);

        let inet_raw = encode_pg_inet("192.168.1.10", false).unwrap();
        assert_eq!(inet_raw.len(), 8);
        assert_eq!(inet_raw[0], 2);
        assert_eq!(inet_raw[1], 32);

        let u = parse_uuid_bytes("550e8400-e29b-41d4-a716-446655440000").unwrap();
        assert_eq!(u.len(), 16);

        assert!(is_valid_ymd(2026, 12, 23));
        assert_eq!(days_from_civil(2000, 1, 1) - PG_EPOCH_UNIX_DAYS, 0);
        assert_eq!(ymdhmsu_to_pg_micros(2000, 1, 1, 0, 0, 0, 0, 0), Some(0));
    }
}
