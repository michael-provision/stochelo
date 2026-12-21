use std::collections::HashMap;
use std::error::Error as StdError;
use std::fmt::Write as _;
use std::str::FromStr;
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

use postgres::types::{private::BytesMut, to_sql_checked, FromSql, IsNull, ToSql, Type};
use postgres::{Client, Config, NoTls, Row as PgRow, Statement as PgStatement};
use rusqlite::types::{ToSqlOutput as SqliteToSqlOutput, ValueRef as SqliteValueRef};
use rusqlite::{
    params_from_iter, Connection as SqliteConnection, OpenFlags, ToSql as SqliteToSql,
};

pub const COERCE_NONE: u8 = 0;
pub const COERCE_BOOL: u8 = 1;
pub const COERCE_INT: u8 = 2;
pub const COERCE_FLOAT: u8 = 3;
pub const COERCE_STR: u8 = 4;
pub const COERCE_COUNT: u8 = 5;

const MAX_CACHED_STMTS: usize = 512;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WireDialect {
    Sqlite,
    Postgres,
}

impl WireDialect {
    pub fn from_vendor(vendor: &str) -> Option<Self> {
        match vendor {
            "sqlite" => Some(Self::Sqlite),
            "postgresql" | "postgres" => Some(Self::Postgres),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum WireParam {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WireError {
    UnsupportedDialect,
    UnsupportedParam,
    UnsupportedColumnType,
    ParamCountMismatch,
    CoercionFailed,
    ConnectionFailed(String),
    QueryFailed(String),
}

/// Rewrites Django `%s`-parameterized SQL into SQLite (`?`) or PostgreSQL (`$1, $2, ...`)
/// placeholders while preserving single-quoted string literals (`'...'` with `''` escapes)
/// and double-quoted identifiers (`"..."` with `""` escapes) verbatim, and unescaping `%%` -> `%`.
pub fn rewrite_django_sql(sql: &str, dialect: WireDialect) -> (String, usize) {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len + 16);
    let mut i = 0;
    let mut count: usize = 0;

    while i < len {
        let b = bytes[i];
        if b == b'\'' || b == b'"' {
            let quote = b;
            let start = i;
            i += 1;
            while i < len {
                if bytes[i] == quote {
                    if i + 1 < len && bytes[i + 1] == quote {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            out.push_str(&sql[start..i]);
        } else if b == b'%' && i + 1 < len {
            let next = bytes[i + 1];
            if next == b's' {
                count += 1;
                match dialect {
                    WireDialect::Sqlite => out.push('?'),
                    WireDialect::Postgres => {
                        let _ = write!(out, "${count}");
                    }
                }
                i += 2;
            } else if next == b'%' {
                out.push('%');
                i += 2;
            } else {
                out.push('%');
                i += 1;
            }
        } else {
            let start = i;
            i += 1;
            while i < len && bytes[i] != b'\'' && bytes[i] != b'"' && bytes[i] != b'%' {
                i += 1;
            }
            out.push_str(&sql[start..i]);
        }
    }

    (out, count)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PgNumeric {
    pub weight: i16,
    pub sign: u16,
    pub dscale: u16,
    pub digits: Vec<u16>,
}

impl PgNumeric {
    pub fn is_nan(&self) -> bool {
        self.sign == 0xC000
    }

    pub fn is_pos_inf(&self) -> bool {
        self.sign == 0xD000
    }

    pub fn is_neg_inf(&self) -> bool {
        self.sign == 0xF000
    }

    pub fn is_zero(&self) -> bool {
        !self.is_nan()
            && !self.is_pos_inf()
            && !self.is_neg_inf()
            && self.digits.iter().all(|&d| d == 0)
    }

    pub fn to_decimal_string(&self) -> Option<String> {
        if self.is_nan() || self.is_pos_inf() || self.is_neg_inf() {
            return None;
        }
        let dscale = self.dscale as usize;
        if self.digits.is_empty() {
            if dscale == 0 {
                return Some("0".to_string());
            }
            let mut s = String::with_capacity(2 + dscale);
            s.push_str("0.");
            for _ in 0..dscale {
                s.push('0');
            }
            return Some(s);
        }

        let mut s = String::with_capacity(self.digits.len() * 4 + dscale + 4);
        if self.sign == 0x4000 {
            s.push('-');
        }

        if self.weight < 0 {
            s.push('0');
        } else {
            let int_groups = (self.weight as usize) + 1;
            for idx in 0..int_groups {
                let d = self.digits.get(idx).copied().unwrap_or(0);
                if idx == 0 {
                    let _ = write!(s, "{d}");
                } else {
                    let _ = write!(s, "{d:04}");
                }
            }
        }

        if dscale > 0 {
            s.push('.');
            let mut frac = String::with_capacity(dscale + 8);
            if self.weight < -1 {
                let zero_groups = (-(self.weight as i32) - 1) as usize;
                for _ in 0..(zero_groups * 4).min(dscale) {
                    frac.push('0');
                }
            }
            let start_idx = if self.weight < 0 {
                0
            } else {
                (self.weight as usize) + 1
            };
            for &d in self.digits.get(start_idx..).unwrap_or(&[]) {
                if frac.len() >= dscale {
                    break;
                }
                let _ = write!(frac, "{d:04}");
            }
            if frac.len() > dscale {
                frac.truncate(dscale);
            } else {
                while frac.len() < dscale {
                    frac.push('0');
                }
            }
            s.push_str(&frac);
        }

        Some(s)
    }

    pub fn to_f64(&self) -> Option<f64> {
        if self.is_nan() {
            return Some(f64::NAN);
        }
        if self.is_pos_inf() {
            return Some(f64::INFINITY);
        }
        if self.is_neg_inf() {
            return Some(f64::NEG_INFINITY);
        }
        self.to_decimal_string()?.parse::<f64>().ok()
    }

    pub fn to_i64_trunc(&self) -> Option<i64> {
        if self.is_nan() || self.is_pos_inf() || self.is_neg_inf() {
            return None;
        }
        if self.digits.is_empty() || self.weight < 0 {
            return Some(0);
        }
        let int_groups = (self.weight as usize) + 1;
        let mut acc: i128 = 0;
        for idx in 0..int_groups {
            let d = self.digits.get(idx).copied().unwrap_or(0) as i128;
            acc = acc.checked_mul(10_000)?.checked_add(d)?;
        }
        if self.sign == 0x4000 {
            acc = acc.checked_neg()?;
        }
        i64::try_from(acc).ok()
    }
}

impl<'a> FromSql<'a> for PgNumeric {
    fn from_sql(
        _ty: &Type,
        raw: &'a [u8],
    ) -> Result<Self, Box<dyn StdError + Sync + Send>> {
        if raw.len() < 8 {
            return Err("invalid numeric wire buffer length".into());
        }
        let ndigits = u16::from_be_bytes([raw[0], raw[1]]) as usize;
        let weight = i16::from_be_bytes([raw[2], raw[3]]);
        let sign = u16::from_be_bytes([raw[4], raw[5]]);
        let dscale = u16::from_be_bytes([raw[6], raw[7]]);
        if raw.len() != 8 + ndigits * 2 {
            return Err("invalid numeric digit payload length".into());
        }
        let mut digits = Vec::with_capacity(ndigits);
        for idx in 0..ndigits {
            let off = 8 + idx * 2;
            digits.push(u16::from_be_bytes([raw[off], raw[off + 1]]));
        }
        Ok(Self {
            weight,
            sign,
            dscale,
            digits,
        })
    }

    fn accepts(ty: &Type) -> bool {
        *ty == Type::NUMERIC
    }
}

#[derive(Debug, PartialEq)]
pub(crate) enum PgBoundParam {
    Null,
    Bool(bool),
    Int2(i16),
    Int4(i32),
    Int8(i64),
    Float4(f32),
    Float8(f64),
    Text(String),
}

impl ToSql for PgBoundParam {
    fn to_sql(
        &self,
        ty: &Type,
        out: &mut BytesMut,
    ) -> Result<IsNull, Box<dyn StdError + Sync + Send>> {
        match self {
            Self::Null => Ok(IsNull::Yes),
            Self::Bool(b) => ToSql::to_sql(b, ty, out),
            Self::Int2(v) => ToSql::to_sql(v, ty, out),
            Self::Int4(v) => ToSql::to_sql(v, ty, out),
            Self::Int8(v) => ToSql::to_sql(v, ty, out),
            Self::Float4(v) => ToSql::to_sql(v, ty, out),
            Self::Float8(v) => ToSql::to_sql(v, ty, out),
            Self::Text(s) => ToSql::to_sql(s, ty, out),
        }
    }

    fn accepts(ty: &Type) -> bool {
        let _ = ty;
        true
    }

    to_sql_checked!();
}

pub(crate) fn bind_pg_params(
    params: &[WireParam],
    expected_types: &[Type],
) -> Result<Vec<PgBoundParam>, WireError> {
    if params.len() != expected_types.len() {
        return Err(WireError::ParamCountMismatch);
    }
    let mut bound = Vec::with_capacity(params.len());
    for (p, ty) in params.iter().zip(expected_types.iter()) {
        let item = match p {
            WireParam::Null => PgBoundParam::Null,
            WireParam::Bool(b) => match *ty {
                Type::BOOL => PgBoundParam::Bool(*b),
                _ => return Err(WireError::UnsupportedParam),
            },
            WireParam::Int(n) => match *ty {
                Type::INT2 => PgBoundParam::Int2(
                    i16::try_from(*n).map_err(|_| WireError::UnsupportedParam)?,
                ),
                Type::INT4 => PgBoundParam::Int4(
                    i32::try_from(*n).map_err(|_| WireError::UnsupportedParam)?,
                ),
                Type::INT8 => PgBoundParam::Int8(*n),
                Type::FLOAT4 => PgBoundParam::Float4(*n as f32),
                Type::FLOAT8 => PgBoundParam::Float8(*n as f64),
                Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                    PgBoundParam::Text(n.to_string())
                }
                _ => return Err(WireError::UnsupportedParam),
            },
            WireParam::Float(f) => match *ty {
                Type::FLOAT4 => PgBoundParam::Float4(*f as f32),
                Type::FLOAT8 => PgBoundParam::Float8(*f),
                _ => return Err(WireError::UnsupportedParam),
            },
            WireParam::Str(s) => match *ty {
                Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                    PgBoundParam::Text(s.clone())
                }
                _ => return Err(WireError::UnsupportedParam),
            },
        };
        bound.push(item);
    }
    Ok(bound)
}

impl SqliteToSql for WireParam {
    fn to_sql(&self) -> rusqlite::Result<SqliteToSqlOutput<'_>> {
        let vref = match self {
            Self::Null => SqliteValueRef::Null,
            Self::Bool(b) => SqliteValueRef::Integer(if *b { 1 } else { 0 }),
            Self::Int(n) => SqliteValueRef::Integer(*n),
            Self::Float(f) => SqliteValueRef::Real(*f),
            Self::Str(s) => SqliteValueRef::Text(s.as_bytes()),
        };
        Ok(SqliteToSqlOutput::Borrowed(vref))
    }
}

struct SqliteConnEntry {
    conn: SqliteConnection,
    sql_cache: HashMap<String, (String, usize)>,
}

impl SqliteConnEntry {
    fn open(path: &str) -> Result<Self, WireError> {
        let rw_flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let conn = match SqliteConnection::open_with_flags(path, rw_flags) {
            Ok(c) => c,
            Err(_) => {
                let ro_flags =
                    OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
                SqliteConnection::open_with_flags(path, ro_flags)
                    .map_err(|e| WireError::ConnectionFailed(e.to_string()))?
            }
        };
        conn.busy_timeout(Duration::from_millis(5000))
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        conn.execute_batch("PRAGMA query_only = ON;")
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        conn.set_prepared_statement_cache_capacity(MAX_CACHED_STMTS);
        Ok(Self {
            conn,
            sql_cache: HashMap::new(),
        })
    }

    fn rewrite_cached<'a>(
        sql_cache: &'a mut HashMap<String, (String, usize)>,
        django_sql: &str,
    ) -> &'a (String, usize) {
        if sql_cache.len() >= MAX_CACHED_STMTS && !sql_cache.contains_key(django_sql) {
            sql_cache.clear();
        }
        if !sql_cache.contains_key(django_sql) {
            let rewritten = rewrite_django_sql(django_sql, WireDialect::Sqlite);
            sql_cache.insert(django_sql.to_owned(), rewritten);
        }
        sql_cache.get(django_sql).expect("inserted")
    }
}

struct PgConnEntry {
    client: Client,
    stmts: HashMap<String, (PgStatement, usize)>,
}

impl PgConnEntry {
    fn connect(dsn: &str) -> Result<Self, WireError> {
        let cfg = Config::from_str(dsn).map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        let client = cfg
            .connect(NoTls)
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        Ok(Self {
            client,
            stmts: HashMap::new(),
        })
    }

    fn get_or_prepare<'a>(
        client: &mut Client,
        stmts: &'a mut HashMap<String, (PgStatement, usize)>,
        django_sql: &str,
    ) -> Result<&'a (PgStatement, usize), WireError> {
        if !stmts.contains_key(django_sql) {
            if stmts.len() >= MAX_CACHED_STMTS {
                stmts.clear();
            }
            let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
            let stmt = client
                .prepare(&pg_sql)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
            stmts.insert(django_sql.to_owned(), (stmt, count));
        }
        Ok(stmts.get(django_sql).expect("inserted"))
    }
}

pub struct WireConnectionPool {
    sqlite: HashMap<String, SqliteConnEntry>,
    postgres: HashMap<String, PgConnEntry>,
}

impl Default for WireConnectionPool {
    fn default() -> Self {
        Self {
            sqlite: HashMap::new(),
            postgres: HashMap::new(),
        }
    }
}

impl WireConnectionPool {
    pub fn close_all(&mut self) {
        self.sqlite.clear();
        self.postgres.clear();
    }

    pub fn with_sqlite_rows<T, F>(
        &mut self,
        path: &str,
        django_sql: &str,
        params: &[WireParam],
        mut f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        for attempt in 0..2 {
            if !self.sqlite.contains_key(path) {
                let entry = SqliteConnEntry::open(path)?;
                self.sqlite.insert(path.to_owned(), entry);
            }
            let SqliteConnEntry { conn, sql_cache } = self.sqlite.get_mut(path).expect("inserted");
            let (sqlite_sql, expected_params) =
                SqliteConnEntry::rewrite_cached(sql_cache, django_sql);
            if *expected_params != params.len() {
                return Err(WireError::ParamCountMismatch);
            }
            let exec_res: Result<T, WireError> = (|| {
                let mut stmt = conn
                    .prepare_cached(sqlite_sql)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                let mut rows = stmt
                    .query(params_from_iter(params.iter()))
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                f(&mut rows)
            })();
            match exec_res {
                Ok(val) => return Ok(val),
                Err(WireError::QueryFailed(_)) if attempt == 0 => {
                    self.sqlite.remove(path);
                }
                Err(err) => return Err(err),
            }
        }
        Err(WireError::QueryFailed("sqlite retry exhausted".to_string()))
    }

    pub fn query_postgres_rows(
        &mut self,
        dsn: &str,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, WireError> {
        for attempt in 0..2 {
            let needs_connect = match self.postgres.get(dsn) {
                Some(entry) => entry.client.is_closed(),
                None => true,
            };
            if needs_connect {
                self.postgres.remove(dsn);
                let entry = PgConnEntry::connect(dsn)?;
                self.postgres.insert(dsn.to_owned(), entry);
            }
            let PgConnEntry { client, stmts } = self.postgres.get_mut(dsn).expect("inserted");
            let prep_res = PgConnEntry::get_or_prepare(client, stmts, django_sql);
            let (stmt, expected_params) = match prep_res {
                Ok(pair) => pair,
                Err(WireError::QueryFailed(_)) if attempt == 0 => {
                    self.postgres.remove(dsn);
                    continue;
                }
                Err(err) => return Err(err),
            };
            if *expected_params != params.len() {
                return Err(WireError::ParamCountMismatch);
            }
            let bound = bind_pg_params(params, stmt.params())?;
            let param_refs: Vec<&(dyn ToSql + Sync)> =
                bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
            match client.query(stmt, &param_refs) {
                Ok(rows) => return Ok(rows),
                Err(_) if attempt == 0 => {
                    self.postgres.remove(dsn);
                }
                Err(e) => return Err(WireError::QueryFailed(e.to_string())),
            }
        }
        Err(WireError::QueryFailed(
            "postgres retry exhausted".to_string(),
        ))
    }
}

static WIRE_POOL: LazyLock<Mutex<WireConnectionPool>> =
    LazyLock::new(|| Mutex::new(WireConnectionPool::default()));

pub fn close_all_wire_connections() {
    if let Ok(mut pool) = WIRE_POOL.lock() {
        pool.close_all();
    }
}

#[cfg(feature = "python")]
pub mod py_wire {
    use std::ffi::c_char;

    use pyo3::exceptions::PyValueError;
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

    use super::{
        close_all_wire_connections, rewrite_django_sql, PgNumeric, WireDialect, WireError,
        WireParam, COERCE_BOOL, COERCE_COUNT, COERCE_FLOAT, COERCE_INT, COERCE_NONE, COERCE_STR,
        WIRE_POOL,
    };
    use postgres::types::Type as PgType;
    use postgres::Row as PgRow;
    use rusqlite::types::ValueRef as SqliteValueRef;
    use rusqlite::Row as SqliteRow;

    pub(crate) struct OwnedPyPtr(*mut ffi::PyObject);

    impl OwnedPyPtr {
        #[inline]
        pub(crate) unsafe fn from_new(py: Python<'_>, ptr: *mut ffi::PyObject) -> PyResult<Self> {
            if ptr.is_null() {
                Err(PyErr::fetch(py))
            } else {
                Ok(Self(ptr))
            }
        }

        #[inline]
        pub(crate) unsafe fn incref(ptr: *mut ffi::PyObject) -> Self {
            unsafe {
                ffi::Py_INCREF(ptr);
            }
            Self(ptr)
        }

        #[inline]
        pub(crate) fn as_ptr(&self) -> *mut ffi::PyObject {
            self.0
        }

        #[inline]
        pub(crate) fn into_raw(self) -> *mut ffi::PyObject {
            let ptr = self.0;
            std::mem::forget(self);
            ptr
        }
    }

    impl Drop for OwnedPyPtr {
        fn drop(&mut self) {
            unsafe {
                ffi::Py_DECREF(self.0);
            }
        }
    }

    #[inline]
    unsafe fn py_str_from_rust(py: Python<'_>, s: &str) -> Result<OwnedPyPtr, WireError> {
        let ptr = unsafe {
            ffi::PyUnicode_FromStringAndSize(s.as_ptr() as *const c_char, s.len() as isize)
        };
        unsafe { OwnedPyPtr::from_new(py, ptr) }.map_err(|_| WireError::CoercionFailed)
    }

    #[inline]
    unsafe fn py_float_to_str(py: Python<'_>, f: f64) -> Result<OwnedPyPtr, WireError> {
        let py_f = unsafe { OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f)) }
            .map_err(|_| WireError::CoercionFailed)?;
        unsafe { OwnedPyPtr::from_new(py, ffi::PyObject_Str(py_f.as_ptr())) }
            .map_err(|_| WireError::CoercionFailed)
    }

    #[inline]
    unsafe fn coerce_int_to_py(
        py: Python<'_>,
        n: i64,
        coercion: u8,
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_INT | COERCE_COUNT => {
                    OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if n != 0 { py_true } else { py_false })),
                COERCE_FLOAT => OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(n as f64))
                    .map_err(|_| WireError::CoercionFailed),
                COERCE_STR => py_str_from_rust(py, &n.to_string()),
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_float_to_py(
        py: Python<'_>,
        f: f64,
        coercion: u8,
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_FLOAT => OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f))
                    .map_err(|_| WireError::CoercionFailed),
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if f != 0.0 { py_true } else { py_false })),
                COERCE_INT | COERCE_COUNT => {
                    if !f.is_finite() || f < (i64::MIN as f64) || f >= (i64::MAX as f64) {
                        return Err(WireError::CoercionFailed);
                    }
                    OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(f as i64))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_STR => py_float_to_str(py, f),
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_str_to_py(
        py: Python<'_>,
        s: &str,
        coercion: u8,
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_STR => py_str_from_rust(py, s),
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if !s.is_empty() {
                    py_true
                } else {
                    py_false
                })),
                COERCE_INT | COERCE_COUNT => {
                    let n = s
                        .trim()
                        .parse::<i64>()
                        .map_err(|_| WireError::CoercionFailed)?;
                    OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_FLOAT => {
                    let f = s
                        .trim()
                        .parse::<f64>()
                        .map_err(|_| WireError::CoercionFailed)?;
                    OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f))
                        .map_err(|_| WireError::CoercionFailed)
                }
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_bool_to_py(
        py: Python<'_>,
        b: bool,
        coercion: u8,
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_BOOL => Ok(OwnedPyPtr::incref(if b { py_true } else { py_false })),
                COERCE_INT | COERCE_COUNT => {
                    OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(if b { 1 } else { 0 }))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_FLOAT => OwnedPyPtr::from_new(
                    py,
                    ffi::PyFloat_FromDouble(if b { 1.0 } else { 0.0 }),
                )
                .map_err(|_| WireError::CoercionFailed),
                COERCE_STR => py_str_from_rust(py, if b { "True" } else { "False" }),
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_null_to_py(
        py: Python<'_>,
        coercion: u8,
        py_none: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            if coercion == COERCE_COUNT {
                OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(0))
                    .map_err(|_| WireError::CoercionFailed)
            } else {
                Ok(OwnedPyPtr::incref(py_none))
            }
        }
    }

    pub(crate) trait WireRow {
        fn is_null_at(&self, idx: usize) -> Result<bool, WireError>;
        unsafe fn decode_cell(
            &self,
            py: Python<'_>,
            idx: usize,
            coercion: u8,
            py_true: *mut ffi::PyObject,
            py_false: *mut ffi::PyObject,
            py_none: *mut ffi::PyObject,
        ) -> Result<OwnedPyPtr, WireError>;
    }

    impl WireRow for SqliteRow<'_> {
        #[inline]
        fn is_null_at(&self, idx: usize) -> Result<bool, WireError> {
            match self.get_ref(idx) {
                Ok(SqliteValueRef::Null) => Ok(true),
                Ok(_) => Ok(false),
                Err(e) => Err(WireError::QueryFailed(e.to_string())),
            }
        }

        #[inline]
        unsafe fn decode_cell(
            &self,
            py: Python<'_>,
            idx: usize,
            coercion: u8,
            py_true: *mut ffi::PyObject,
            py_false: *mut ffi::PyObject,
            py_none: *mut ffi::PyObject,
        ) -> Result<OwnedPyPtr, WireError> {
            let vref = self
                .get_ref(idx)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
            unsafe {
                match vref {
                    SqliteValueRef::Null => coerce_null_to_py(py, coercion, py_none),
                    SqliteValueRef::Integer(n) => {
                        coerce_int_to_py(py, n, coercion, py_true, py_false)
                    }
                    SqliteValueRef::Real(f) => {
                        coerce_float_to_py(py, f, coercion, py_true, py_false)
                    }
                    SqliteValueRef::Text(bytes) => {
                        let s = std::str::from_utf8(bytes)
                            .map_err(|_| WireError::UnsupportedColumnType)?;
                        coerce_str_to_py(py, s, coercion, py_true, py_false)
                    }
                    SqliteValueRef::Blob(_) => Err(WireError::UnsupportedColumnType),
                }
            }
        }
    }

    impl WireRow for PgRow {
        #[inline]
        fn is_null_at(&self, idx: usize) -> Result<bool, WireError> {
            let col = self
                .columns()
                .get(idx)
                .ok_or(WireError::UnsupportedColumnType)?;
            match *col.type_() {
                PgType::INT2 => Ok(self
                    .try_get::<_, Option<i16>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::INT4 => Ok(self
                    .try_get::<_, Option<i32>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::INT8 => Ok(self
                    .try_get::<_, Option<i64>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME => Ok(self
                    .try_get::<_, Option<&str>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::BOOL => Ok(self
                    .try_get::<_, Option<bool>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::FLOAT4 => Ok(self
                    .try_get::<_, Option<f32>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::FLOAT8 => Ok(self
                    .try_get::<_, Option<f64>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                PgType::NUMERIC => Ok(self
                    .try_get::<_, Option<PgNumeric>>(idx)
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_none()),
                _ => Err(WireError::UnsupportedColumnType),
            }
        }

        #[inline]
        unsafe fn decode_cell(
            &self,
            py: Python<'_>,
            idx: usize,
            coercion: u8,
            py_true: *mut ffi::PyObject,
            py_false: *mut ffi::PyObject,
            py_none: *mut ffi::PyObject,
        ) -> Result<OwnedPyPtr, WireError> {
            let col = self
                .columns()
                .get(idx)
                .ok_or(WireError::UnsupportedColumnType)?;
            unsafe {
                match *col.type_() {
                    PgType::BOOL => match self
                        .try_get::<_, Option<bool>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(b) => coerce_bool_to_py(py, b, coercion, py_true, py_false),
                    },
                    PgType::INT2 => match self
                        .try_get::<_, Option<i16>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(n) => coerce_int_to_py(py, n as i64, coercion, py_true, py_false),
                    },
                    PgType::INT4 => match self
                        .try_get::<_, Option<i32>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(n) => coerce_int_to_py(py, n as i64, coercion, py_true, py_false),
                    },
                    PgType::INT8 => match self
                        .try_get::<_, Option<i64>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(n) => coerce_int_to_py(py, n, coercion, py_true, py_false),
                    },
                    PgType::FLOAT4 => match self
                        .try_get::<_, Option<f32>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(f) => coerce_float_to_py(py, f as f64, coercion, py_true, py_false),
                    },
                    PgType::FLOAT8 => match self
                        .try_get::<_, Option<f64>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(f) => coerce_float_to_py(py, f, coercion, py_true, py_false),
                    },
                    PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME => match self
                        .try_get::<_, Option<&str>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(s) => coerce_str_to_py(py, s, coercion, py_true, py_false),
                    },
                    PgType::NUMERIC => match self
                        .try_get::<_, Option<PgNumeric>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, py_none),
                        Some(num) => match coercion {
                            COERCE_FLOAT => {
                                let f = num.to_f64().ok_or(WireError::CoercionFailed)?;
                                OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f))
                                    .map_err(|_| WireError::CoercionFailed)
                            }
                            COERCE_INT | COERCE_COUNT => {
                                let n = num.to_i64_trunc().ok_or(WireError::CoercionFailed)?;
                                OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                                    .map_err(|_| WireError::CoercionFailed)
                            }
                            COERCE_STR => {
                                let s = num
                                    .to_decimal_string()
                                    .ok_or(WireError::CoercionFailed)?;
                                py_str_from_rust(py, &s)
                            }
                            COERCE_BOOL => Ok(OwnedPyPtr::incref(if !num.is_zero() {
                                py_true
                            } else {
                                py_false
                            })),
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                    },
                    _ => Err(WireError::UnsupportedColumnType),
                }
            }
        }
    }

    pub(crate) fn extract_wire_params(params: &Bound<'_, PyTuple>) -> Result<Vec<WireParam>, WireError> {
        let len = params.len();
        let mut out = Vec::with_capacity(len);
        for idx in 0..len {
            let item = params
                .get_item(idx)
                .map_err(|_| WireError::UnsupportedParam)?;
            if item.is_none() {
                out.push(WireParam::Null);
            } else if item.is_instance_of::<PyBool>() {
                let b = item
                    .extract::<bool>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                out.push(WireParam::Bool(b));
            } else if item.is_instance_of::<PyInt>() {
                let n = item
                    .extract::<i64>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                out.push(WireParam::Int(n));
            } else if item.is_instance_of::<PyFloat>() {
                let f = item
                    .extract::<f64>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                if !f.is_finite() {
                    return Err(WireError::UnsupportedParam);
                }
                out.push(WireParam::Float(f));
            } else if let Ok(s) = item.extract::<String>() {
                out.push(WireParam::Str(s));
            } else {
                return Err(WireError::UnsupportedParam);
            }
        }
        Ok(out)
    }

    #[inline]
    pub(crate) unsafe fn alloc_model_and_state(
        py: Python<'_>,
        model_new: *mut ffi::PyObject,
        model_cls: *mut ffi::PyObject,
        state_new: *mut ffi::PyObject,
        state_cls: *mut ffi::PyObject,
        key_db: *mut ffi::PyObject,
        key_adding: *mut ffi::PyObject,
        db_alias: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
    ) -> Result<(OwnedPyPtr, OwnedPyPtr), WireError> {
        unsafe {
            let instance = OwnedPyPtr::from_new(py, ffi::PyObject_CallOneArg(model_new, model_cls))
                .map_err(|_| WireError::CoercionFailed)?;
            let state = OwnedPyPtr::from_new(py, ffi::PyObject_CallOneArg(state_new, state_cls))
                .map_err(|_| WireError::CoercionFailed)?;
            if ffi::PyObject_GenericSetAttr(state.as_ptr(), key_db, db_alias) != 0 {
                return Err(WireError::CoercionFailed);
            }
            if ffi::PyObject_GenericSetAttr(state.as_ptr(), key_adding, py_false) != 0 {
                return Err(WireError::CoercionFailed);
            }
            Ok((instance, state))
        }
    }

    #[inline]
    #[allow(clippy::too_many_arguments)]
    pub(crate) unsafe fn populate_model_attrs<R: WireRow>(
        py: Python<'_>,
        row: &R,
        instance_ptr: *mut ffi::PyObject,
        state_ptr: *mut ffi::PyObject,
        key_state: *mut ffi::PyObject,
        attname_ptrs: &[*mut ffi::PyObject],
        coercions: &[u8],
        col_start: usize,
        use_inline_setattr: bool,
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
        py_none: *mut ffi::PyObject,
    ) -> Result<(), WireError> {
        unsafe {
            if use_inline_setattr {
                if ffi::PyObject_GenericSetAttr(instance_ptr, key_state, state_ptr) != 0 {
                    return Err(WireError::CoercionFailed);
                }
                for (local_idx, &att_ptr) in attname_ptrs.iter().enumerate() {
                    let coercion = coercions.get(local_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(
                        py,
                        col_start + local_idx,
                        coercion,
                        py_true,
                        py_false,
                        py_none,
                    )?;
                    if ffi::PyObject_GenericSetAttr(instance_ptr, att_ptr, val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
            } else {
                let inst_dict = OwnedPyPtr::from_new(
                    py,
                    ffi::PyObject_GenericGetDict(instance_ptr, std::ptr::null_mut()),
                )
                .map_err(|_| WireError::CoercionFailed)?;
                if ffi::PyDict_SetItem(inst_dict.as_ptr(), key_state, state_ptr) != 0 {
                    return Err(WireError::CoercionFailed);
                }
                for (local_idx, &att_ptr) in attname_ptrs.iter().enumerate() {
                    let coercion = coercions.get(local_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(
                        py,
                        col_start + local_idx,
                        coercion,
                        py_true,
                        py_false,
                        py_none,
                    )?;
                    if ffi::PyDict_SetItem(inst_dict.as_ptr(), att_ptr, val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
            }
        }
        Ok(())
    }

    #[pyfunction]
    pub fn wire_rewrite_sql(sql: &str, vendor: &str) -> PyResult<(String, usize)> {
        let dialect = WireDialect::from_vendor(vendor)
            .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
        Ok(rewrite_django_sql(sql, dialect))
    }

    #[pyfunction]
    pub fn wire_close_connections() -> PyResult<()> {
        close_all_wire_connections();
        Ok(())
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn wire_exec_models<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };

        let field_count = attnames.len();
        let key_state = PyString::intern(py, "_state");
        let key_db = PyString::intern(py, "db");
        let key_adding = PyString::intern(py, "adding");
        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let py_none = py.None();

        let model_new = model_cls.getattr("__new__")?;
        let state_new = state_cls.getattr("__new__")?;

        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        unsafe {
            for idx in 0..field_count {
                attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
            }
        }

        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        match dialect {
            WireDialect::Sqlite => {
                let result = PyList::empty(py);
                let run_res = pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                    while let Some(row) = rows
                        .next()
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        unsafe {
                            let (inst, state) = alloc_model_and_state(
                                py,
                                model_new.as_ptr(),
                                model_cls.as_ptr(),
                                state_new.as_ptr(),
                                state_cls.as_ptr(),
                                key_db.as_ptr(),
                                key_adding.as_ptr(),
                                db_alias.as_ptr(),
                                py_false.as_ptr(),
                            )?;
                            populate_model_attrs(
                                py,
                                row,
                                inst.as_ptr(),
                                state.as_ptr(),
                                key_state.as_ptr(),
                                &attname_ptrs,
                                col_coercions,
                                0,
                                use_inline_setattr,
                                py_true.as_ptr(),
                                py_false.as_ptr(),
                                py_none.as_ptr(),
                            )?;
                            if ffi::PyList_Append(result.as_ptr(), inst.as_ptr()) != 0 {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                    }
                    Ok(())
                });
                if run_res.is_err() {
                    if PyErr::occurred(py) {
                        let _ = PyErr::take(py);
                    }
                    return Ok(None);
                }
                Ok(Some(result))
            }
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                let list_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
                if list_ptr.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let result = unsafe { OwnedPyPtr::from_new(py, list_ptr)? };
                for (row_idx, row) in pg_rows.iter().enumerate() {
                    let step: Result<(), WireError> = (|| unsafe {
                        let (inst, state) = alloc_model_and_state(
                            py,
                            model_new.as_ptr(),
                            model_cls.as_ptr(),
                            state_new.as_ptr(),
                            state_cls.as_ptr(),
                            key_db.as_ptr(),
                            key_adding.as_ptr(),
                            db_alias.as_ptr(),
                            py_false.as_ptr(),
                        )?;
                        populate_model_attrs(
                            py,
                            row,
                            inst.as_ptr(),
                            state.as_ptr(),
                            key_state.as_ptr(),
                            &attname_ptrs,
                            col_coercions,
                            0,
                            use_inline_setattr,
                            py_true.as_ptr(),
                            py_false.as_ptr(),
                            py_none.as_ptr(),
                        )?;
                        ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, inst.into_raw());
                        Ok(())
                    })();
                    if step.is_err() {
                        if PyErr::occurred(py) {
                            let _ = PyErr::take(py);
                        }
                        return Ok(None);
                    }
                }
                let bound = unsafe { Bound::from_owned_ptr(py, result.into_raw()) };
                Ok(Some(bound.cast_into::<PyList>()?))
            }
        }
    }

    pub(crate) struct WireRelationSpec<'py> {
        pub(crate) fk_name_ptr: *mut ffi::PyObject,
        pub(crate) model_cls: Bound<'py, PyAny>,
        pub(crate) model_new: Bound<'py, PyAny>,
        pub(crate) attname_ptrs: Vec<*mut ffi::PyObject>,
        pub(crate) coercions: Vec<u8>,
        pub(crate) col_start: usize,
        pub(crate) pk_col_offset: usize,
        pub(crate) reverse_cache_name_ptr: Option<*mut ffi::PyObject>,
        pub(crate) parent_rel_idx: Option<usize>,
        pub(crate) use_inline_setattr: bool,
        pub(crate) needs_fields_cache: bool,
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) unsafe fn hydrate_row_with_relations<'py, R: WireRow>(
        py: Python<'py>,
        row: &R,
        model_new: *mut ffi::PyObject,
        model_cls: *mut ffi::PyObject,
        state_new: *mut ffi::PyObject,
        state_cls: *mut ffi::PyObject,
        db_alias: *mut ffi::PyObject,
        key_state: *mut ffi::PyObject,
        key_db: *mut ffi::PyObject,
        key_adding: *mut ffi::PyObject,
        key_fields_cache: *mut ffi::PyObject,
        base_attname_ptrs: &[*mut ffi::PyObject],
        base_coercions: &[u8],
        base_use_inline: bool,
        rel_specs: &[WireRelationSpec<'py>],
        py_true: *mut ffi::PyObject,
        py_false: *mut ffi::PyObject,
        py_none: *mut ffi::PyObject,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            let (base_inst, base_state) = alloc_model_and_state(
                py,
                model_new,
                model_cls,
                state_new,
                state_cls,
                key_db,
                key_adding,
                db_alias,
                py_false,
            )?;
            let base_fields_cache = PyDict::new(py);
            if ffi::PyObject_GenericSetAttr(
                base_state.as_ptr(),
                key_fields_cache,
                base_fields_cache.as_ptr(),
            ) != 0
            {
                return Err(WireError::CoercionFailed);
            }
            populate_model_attrs(
                py,
                row,
                base_inst.as_ptr(),
                base_state.as_ptr(),
                key_state,
                base_attname_ptrs,
                base_coercions,
                0,
                base_use_inline,
                py_true,
                py_false,
                py_none,
            )?;

            let mut hydrated_rels: Vec<Option<(OwnedPyPtr, Option<Bound<'py, PyDict>>)>> =
                Vec::with_capacity(rel_specs.len());

            for rel in rel_specs {
                let (parent_inst_ptr, parent_cache_ptr) = match rel.parent_rel_idx {
                    None => (base_inst.as_ptr(), base_fields_cache.as_ptr()),
                    Some(p_idx) => match &hydrated_rels[p_idx] {
                        Some((p_inst, Some(p_cache))) => (p_inst.as_ptr(), p_cache.as_ptr()),
                        _ => {
                            hydrated_rels.push(None);
                            continue;
                        }
                    },
                };

                if row.is_null_at(rel.pk_col_offset)? {
                    if ffi::PyDict_SetItem(parent_cache_ptr, rel.fk_name_ptr, py_none) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                    hydrated_rels.push(None);
                    continue;
                }

                let (rel_inst, rel_state) = alloc_model_and_state(
                    py,
                    rel.model_new.as_ptr(),
                    rel.model_cls.as_ptr(),
                    state_new,
                    state_cls,
                    key_db,
                    key_adding,
                    db_alias,
                    py_false,
                )?;
                let rel_fields_cache = if rel.needs_fields_cache {
                    let fc = PyDict::new(py);
                    if let Some(rev_ptr) = rel.reverse_cache_name_ptr {
                        if ffi::PyDict_SetItem(fc.as_ptr(), rev_ptr, parent_inst_ptr) != 0 {
                            return Err(WireError::CoercionFailed);
                        }
                    }
                    if ffi::PyObject_GenericSetAttr(
                        rel_state.as_ptr(),
                        key_fields_cache,
                        fc.as_ptr(),
                    ) != 0
                    {
                        return Err(WireError::CoercionFailed);
                    }
                    Some(fc)
                } else {
                    None
                };

                populate_model_attrs(
                    py,
                    row,
                    rel_inst.as_ptr(),
                    rel_state.as_ptr(),
                    key_state,
                    &rel.attname_ptrs,
                    &rel.coercions,
                    rel.col_start,
                    rel.use_inline_setattr,
                    py_true,
                    py_false,
                    py_none,
                )?;

                if ffi::PyDict_SetItem(parent_cache_ptr, rel.fk_name_ptr, rel_inst.as_ptr()) != 0 {
                    return Err(WireError::CoercionFailed);
                }
                hydrated_rels.push(Some((rel_inst, rel_fields_cache)));
            }

            Ok(base_inst)
        }
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn wire_exec_models_with_relations<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        base_attnames: &Bound<'py, PyTuple>,
        base_coercions: &[u8],
        base_use_inline: bool,
        relations: &Bound<'py, PyList>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };

        let base_count = base_attnames.len();
        let key_state = PyString::intern(py, "_state");
        let key_db = PyString::intern(py, "db");
        let key_adding = PyString::intern(py, "adding");
        let key_fields_cache = PyString::intern(py, "fields_cache");
        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let py_none = py.None();

        let base_new = model_cls.getattr("__new__")?;
        let state_new = state_cls.getattr("__new__")?;

        let mut base_attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(base_count);
        unsafe {
            for idx in 0..base_count {
                base_attname_ptrs.push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
            }
        }

        let mut rel_specs: Vec<WireRelationSpec<'py>> = Vec::with_capacity(relations.len());
        for rel_item in relations.iter() {
            let tup = rel_item.cast::<PyTuple>()?;
            let fk_name_obj = tup.get_item(0)?;
            let rel_cls = tup.get_item(1)?;
            let rel_attnames_obj = tup.get_item(2)?;
            let rel_attnames = rel_attnames_obj.cast::<PyTuple>()?;
            let rel_coercions: Vec<u8> = tup.get_item(3)?.extract::<&[u8]>()?.to_vec();
            let col_start: usize = tup.get_item(4)?.extract()?;
            let pk_col_offset: usize = tup.get_item(5)?.extract()?;
            let rev_name_obj = tup.get_item(6)?;
            let reverse_cache_name_ptr = if rev_name_obj.is_none() {
                None
            } else {
                Some(rev_name_obj.as_ptr())
            };
            let parent_rel_idx: Option<usize> = tup.get_item(7)?.extract()?;
            let use_inline_setattr: bool = tup.get_item(8)?.extract()?;

            let rel_new = rel_cls.getattr("__new__")?;
            let mut attname_ptrs = Vec::with_capacity(rel_attnames.len());
            unsafe {
                for idx in 0..rel_attnames.len() {
                    attname_ptrs.push(ffi::PyTuple_GET_ITEM(rel_attnames.as_ptr(), idx as isize));
                }
            }
            rel_specs.push(WireRelationSpec {
                fk_name_ptr: fk_name_obj.as_ptr(),
                model_cls: rel_cls,
                model_new: rel_new,
                attname_ptrs,
                coercions: rel_coercions,
                col_start,
                pk_col_offset,
                reverse_cache_name_ptr,
                parent_rel_idx,
                use_inline_setattr,
                needs_fields_cache: reverse_cache_name_ptr.is_some(),
            });
        }
        for i in 0..rel_specs.len() {
            if let Some(p_idx) = rel_specs[i].parent_rel_idx {
                if p_idx < rel_specs.len() {
                    rel_specs[p_idx].needs_fields_cache = true;
                }
            }
        }

        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        match dialect {
            WireDialect::Sqlite => {
                let result = PyList::empty(py);
                let run_res = pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                    while let Some(row) = rows
                        .next()
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        unsafe {
                            let base_inst = hydrate_row_with_relations(
                                py,
                                row,
                                base_new.as_ptr(),
                                model_cls.as_ptr(),
                                state_new.as_ptr(),
                                state_cls.as_ptr(),
                                db_alias.as_ptr(),
                                key_state.as_ptr(),
                                key_db.as_ptr(),
                                key_adding.as_ptr(),
                                key_fields_cache.as_ptr(),
                                &base_attname_ptrs,
                                base_coercions,
                                base_use_inline,
                                &rel_specs,
                                py_true.as_ptr(),
                                py_false.as_ptr(),
                                py_none.as_ptr(),
                            )?;
                            if ffi::PyList_Append(result.as_ptr(), base_inst.as_ptr()) != 0 {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                    }
                    Ok(())
                });
                if run_res.is_err() {
                    if PyErr::occurred(py) {
                        let _ = PyErr::take(py);
                    }
                    return Ok(None);
                }
                Ok(Some(result))
            }
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                let list_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
                if list_ptr.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let result = unsafe { OwnedPyPtr::from_new(py, list_ptr)? };
                for (row_idx, row) in pg_rows.iter().enumerate() {
                    let base_inst = unsafe {
                        hydrate_row_with_relations(
                            py,
                            row,
                            base_new.as_ptr(),
                            model_cls.as_ptr(),
                            state_new.as_ptr(),
                            state_cls.as_ptr(),
                            db_alias.as_ptr(),
                            key_state.as_ptr(),
                            key_db.as_ptr(),
                            key_adding.as_ptr(),
                            key_fields_cache.as_ptr(),
                            &base_attname_ptrs,
                            base_coercions,
                            base_use_inline,
                            &rel_specs,
                            py_true.as_ptr(),
                            py_false.as_ptr(),
                            py_none.as_ptr(),
                        )
                    };
                    match base_inst {
                        Ok(inst) => unsafe {
                            ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, inst.into_raw());
                        },
                        Err(_) => {
                            if PyErr::occurred(py) {
                                let _ = PyErr::take(py);
                            }
                            return Ok(None);
                        }
                    }
                }
                let bound = unsafe { Bound::from_owned_ptr(py, result.into_raw()) };
                Ok(Some(bound.cast_into::<PyList>()?))
            }
        }
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn wire_exec_values<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };

        let field_count = field_names.len();
        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let py_none = py.None();

        let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        unsafe {
            for idx in 0..field_count {
                key_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
            }
        }

        let result = PyList::empty(py);
        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        let append_row = |row: &dyn WireRow| -> Result<(), WireError> {
            let row_dict = PyDict::new(py);
            unsafe {
                for (col_idx, &k_ptr) in key_ptrs.iter().enumerate() {
                    let coercion = col_coercions.get(col_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(
                        py,
                        col_idx,
                        coercion,
                        py_true.as_ptr(),
                        py_false.as_ptr(),
                        py_none.as_ptr(),
                    )?;
                    if ffi::PyDict_SetItem(row_dict.as_ptr(), k_ptr, val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
                if ffi::PyList_Append(result.as_ptr(), row_dict.as_ptr()) != 0 {
                    return Err(WireError::CoercionFailed);
                }
            }
            Ok(())
        };

        let run_res: Result<(), WireError> = match dialect {
            WireDialect::Sqlite => pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                while let Some(row) = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                {
                    append_row(row)?;
                }
                Ok(())
            }),
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                for row in &pg_rows {
                    if append_row(row).is_err() {
                        if PyErr::occurred(py) {
                            let _ = PyErr::take(py);
                        }
                        return Ok(None);
                    }
                }
                Ok(())
            }
        };

        if run_res.is_err() {
            if PyErr::occurred(py) {
                let _ = PyErr::take(py);
            }
            return Ok(None);
        }

        Ok(Some(result))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn wire_exec_values_list<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        flat: bool,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };

        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let py_none = py.None();
        let result = PyList::empty(py);
        let field_count = col_coercions.len();

        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        let append_row = |row: &dyn WireRow| -> Result<(), WireError> {
            unsafe {
                if flat {
                    let coercion = col_coercions.first().copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(
                        py,
                        0,
                        coercion,
                        py_true.as_ptr(),
                        py_false.as_ptr(),
                        py_none.as_ptr(),
                    )?;
                    if ffi::PyList_Append(result.as_ptr(), val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                } else {
                    let out_tuple =
                        OwnedPyPtr::from_new(py, ffi::PyTuple_New(field_count as isize))
                            .map_err(|_| WireError::CoercionFailed)?;
                    for col_idx in 0..field_count {
                        let coercion = col_coercions[col_idx];
                        let val = row.decode_cell(
                            py,
                            col_idx,
                            coercion,
                            py_true.as_ptr(),
                            py_false.as_ptr(),
                            py_none.as_ptr(),
                        )?;
                        ffi::PyTuple_SET_ITEM(out_tuple.as_ptr(), col_idx as isize, val.into_raw());
                    }
                    if ffi::PyList_Append(result.as_ptr(), out_tuple.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
            }
            Ok(())
        };

        let run_res: Result<(), WireError> = match dialect {
            WireDialect::Sqlite => pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                while let Some(row) = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                {
                    append_row(row)?;
                }
                Ok(())
            }),
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                for row in &pg_rows {
                    if append_row(row).is_err() {
                        if PyErr::occurred(py) {
                            let _ = PyErr::take(py);
                        }
                        return Ok(None);
                    }
                }
                Ok(())
            }
        };

        if run_res.is_err() {
            if PyErr::occurred(py) {
                let _ = PyErr::take(py);
            }
            return Ok(None);
        }

        Ok(Some(result))
    }

    #[pyfunction]
    pub fn wire_exec_count(
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<i64>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        let res: Result<i64, WireError> = match dialect {
            WireDialect::Sqlite => pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                match rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                {
                    None => Ok(0),
                    Some(row) => match row
                        .get_ref(0)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        SqliteValueRef::Integer(n) => Ok(n),
                        SqliteValueRef::Null => Ok(0),
                        _ => Err(WireError::CoercionFailed),
                    },
                }
            }),
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                match pg_rows.first() {
                    None => Ok(0),
                    Some(row) => {
                        let col = row
                            .columns()
                            .first()
                            .ok_or(WireError::UnsupportedColumnType);
                        match col.map(|c| c.type_().clone()) {
                            Ok(PgType::INT8) => row
                                .try_get::<_, Option<i64>>(0)
                                .map(|v| v.unwrap_or(0))
                                .map_err(|e| WireError::QueryFailed(e.to_string())),
                            Ok(PgType::INT4) => row
                                .try_get::<_, Option<i32>>(0)
                                .map(|v| v.unwrap_or(0) as i64)
                                .map_err(|e| WireError::QueryFailed(e.to_string())),
                            _ => Err(WireError::UnsupportedColumnType),
                        }
                    }
                }
            }
        };

        Ok(res.ok())
    }

    #[pyfunction]
    pub fn wire_exec_exists(
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<bool>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        let res: Result<bool, WireError> = match dialect {
            WireDialect::Sqlite => pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                let hit = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_some();
                Ok(hit)
            }),
            WireDialect::Postgres => match pool.query_postgres_rows(target, sql, &wire_params) {
                Ok(pg_rows) => Ok(!pg_rows.is_empty()),
                Err(e) => Err(e),
            },
        };

        Ok(res.ok())
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn wire_exec_aggregate<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        aliases: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        empty_defaults: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };

        let col_count = aliases.len();
        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let py_none = py.None();

        let mut alias_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        let mut default_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        for idx in 0..col_count {
            alias_ptrs.push(aliases.get_item(idx)?.as_ptr());
            default_ptrs.push(empty_defaults.get_item(idx)?.as_ptr());
        }

        let out_dict = PyDict::new(py);
        let Ok(mut pool) = WIRE_POOL.lock() else {
            return Ok(None);
        };

        let fill_from_row = |opt_row: Option<&dyn WireRow>| -> Result<(), WireError> {
            unsafe {
                match opt_row {
                    None => {
                        for idx in 0..col_count {
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                alias_ptrs[idx],
                                default_ptrs[idx],
                            ) != 0
                            {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                    }
                    Some(row) => {
                        for idx in 0..col_count {
                            let coercion = col_coercions.get(idx).copied().unwrap_or(COERCE_NONE);
                            let val = row.decode_cell(
                                py,
                                idx,
                                coercion,
                                py_true.as_ptr(),
                                py_false.as_ptr(),
                                py_none.as_ptr(),
                            )?;
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                alias_ptrs[idx],
                                val.as_ptr(),
                            ) != 0
                            {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                    }
                }
            }
            Ok(())
        };

        let run_res: Result<(), WireError> = match dialect {
            WireDialect::Sqlite => pool.with_sqlite_rows(target, sql, &wire_params, |rows| {
                let first = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                fill_from_row(first.map(|r| r as &dyn WireRow))
            }),
            WireDialect::Postgres => {
                let pg_rows = match pool.query_postgres_rows(target, sql, &wire_params) {
                    Ok(r) => r,
                    Err(_) => return Ok(None),
                };
                fill_from_row(pg_rows.first().map(|r| r as &dyn WireRow))
            }
        };

        if run_res.is_err() {
            if PyErr::occurred(py) {
                let _ = PyErr::take(py);
            }
            return Ok(None);
        }

        Ok(Some(out_dict))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rewrite_sql_sqlite_and_postgres_preserves_literals_and_identifiers() {
        let sql = concat!(
            "SELECT \"t\".\"id\", \"100%s\" FROM \"t\" ",
            "WHERE \"t\".\"note\" != '%s''%s' ",
            "AND \"t\".\"a\" = %s ",
            "AND \"t\".\"b\" LIKE %s ESCAPE '\\' ",
            "AND \"t\".\"c\" = %s ",
            "AND \"t\".\"pct\" = '100%%' ",
            "AND \"t\".\"mod\" = 10 %% 3"
        );
        let (sq_sql, sq_cnt) = rewrite_django_sql(sql, WireDialect::Sqlite);
        assert_eq!(sq_cnt, 3);
        assert_eq!(
            sq_sql,
            concat!(
                "SELECT \"t\".\"id\", \"100%s\" FROM \"t\" ",
                "WHERE \"t\".\"note\" != '%s''%s' ",
                "AND \"t\".\"a\" = ? ",
                "AND \"t\".\"b\" LIKE ? ESCAPE '\\' ",
                "AND \"t\".\"c\" = ? ",
                "AND \"t\".\"pct\" = '100%%' ",
                "AND \"t\".\"mod\" = 10 % 3"
            )
        );

        let (pg_sql, pg_cnt) = rewrite_django_sql(sql, WireDialect::Postgres);
        assert_eq!(pg_cnt, 3);
        assert_eq!(
            pg_sql,
            concat!(
                "SELECT \"t\".\"id\", \"100%s\" FROM \"t\" ",
                "WHERE \"t\".\"note\" != '%s''%s' ",
                "AND \"t\".\"a\" = $1 ",
                "AND \"t\".\"b\" LIKE $2 ESCAPE '\\' ",
                "AND \"t\".\"c\" = $3 ",
                "AND \"t\".\"pct\" = '100%%' ",
                "AND \"t\".\"mod\" = 10 % 3"
            )
        );
    }

    #[test]
    fn pg_numeric_binary_decoding_handles_common_cases() {
        let mk_raw = |weight: i16, sign: u16, dscale: u16, digits: &[u16]| -> Vec<u8> {
            let mut raw = Vec::new();
            raw.extend_from_slice(&(digits.len() as u16).to_be_bytes());
            raw.extend_from_slice(&weight.to_be_bytes());
            raw.extend_from_slice(&sign.to_be_bytes());
            raw.extend_from_slice(&dscale.to_be_bytes());
            for &d in digits {
                raw.extend_from_slice(&d.to_be_bytes());
            }
            raw
        };

        let n1 = PgNumeric::from_sql(&Type::NUMERIC, &mk_raw(0, 0x0000, 2, &[123, 4500])).unwrap();
        assert_eq!(n1.to_decimal_string().as_deref(), Some("123.45"));
        assert!((n1.to_f64().unwrap() - 123.45).abs() < 1e-12);
        assert_eq!(n1.to_i64_trunc(), Some(123));

        let n2 = PgNumeric::from_sql(&Type::NUMERIC, &mk_raw(-1, 0x4000, 4, &[75])).unwrap();
        assert_eq!(n2.to_decimal_string().as_deref(), Some("-0.0075"));
        assert!((n2.to_f64().unwrap() + 0.0075).abs() < 1e-12);
        assert_eq!(n2.to_i64_trunc(), Some(0));

        let n3 = PgNumeric::from_sql(&Type::NUMERIC, &mk_raw(1, 0x0000, 0, &[5])).unwrap();
        assert_eq!(n3.to_decimal_string().as_deref(), Some("50000"));
        assert_eq!(n3.to_i64_trunc(), Some(50000));

        let n4 = PgNumeric::from_sql(&Type::NUMERIC, &mk_raw(-2, 0x0000, 6, &[1200])).unwrap();
        assert_eq!(n4.to_decimal_string().as_deref(), Some("0.000012"));
        assert!((n4.to_f64().unwrap() - 0.000012).abs() < 1e-12);

        let zero = PgNumeric::from_sql(&Type::NUMERIC, &mk_raw(0, 0x0000, 0, &[])).unwrap();
        assert!(zero.is_zero());
        assert_eq!(zero.to_decimal_string().as_deref(), Some("0"));
        assert_eq!(zero.to_i64_trunc(), Some(0));
    }

    #[test]
    fn sqlite_direct_wire_pool_executes_and_caches_statements() {
        let uniq = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let db_path = std::env::temp_dir().join(format!("stochelo_s11_rust_unit_{uniq}.sqlite3"));
        let path_str = db_path.to_str().unwrap().to_owned();

        {
            let writer = SqliteConnection::open(&db_path).unwrap();
            writer
                .execute_batch(
                    "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, score INTEGER, ratio REAL, active INTEGER);
                     INSERT INTO items VALUES (1, 'alpha', 10, 1.5, 1);
                     INSERT INTO items VALUES (2, 'beta', NULL, 2.25, 0);
                     INSERT INTO items VALUES (3, 'gamma', 30, NULL, 1);",
                )
                .unwrap();
        }

        let mut pool = WireConnectionPool::default();
        let sql = "SELECT \"id\", \"name\", \"score\", \"ratio\", \"active\" FROM \"items\" WHERE \"active\" = %s ORDER BY \"id\" ASC";
        let params = vec![WireParam::Bool(true)];

        let out = pool
            .with_sqlite_rows(&path_str, sql, &params, |rows| {
                let mut collected = Vec::new();
                while let Some(r) = rows.next().unwrap() {
                    let id: i64 = r.get(0).unwrap();
                    let name: String = r.get(1).unwrap();
                    let score: Option<i64> = r.get(2).unwrap();
                    let ratio: Option<f64> = r.get(3).unwrap();
                    let active: i64 = r.get(4).unwrap();
                    collected.push((id, name, score, ratio, active != 0));
                }
                Ok(collected)
            })
            .unwrap();

        assert_eq!(
            out,
            vec![
                (1, "alpha".to_string(), Some(10), Some(1.5), true),
                (3, "gamma".to_string(), Some(30), None, true),
            ]
        );

        let count_sql = "SELECT COUNT(*) FROM \"items\" WHERE \"score\" >= %s";
        let cnt = pool
            .with_sqlite_rows(&path_str, count_sql, &[WireParam::Int(10)], |rows| {
                let row = rows.next().unwrap().unwrap();
                Ok(row.get::<_, i64>(0).unwrap())
            })
            .unwrap();
        assert_eq!(cnt, 2);

        pool.close_all();
        let _ = std::fs::remove_file(&db_path);
    }

    #[test]
    fn pg_param_binding_matches_expected_oids_and_rejects_mismatches() {
        let params = vec![
            WireParam::Int(7),
            WireParam::Int(42),
            WireParam::Int(9_000_000_000),
            WireParam::Float(1.5),
            WireParam::Bool(true),
            WireParam::Str("hello".to_string()),
            WireParam::Null,
        ];
        let types = vec![
            Type::INT2,
            Type::INT4,
            Type::INT8,
            Type::FLOAT8,
            Type::BOOL,
            Type::VARCHAR,
            Type::DATE,
        ];
        let bound = bind_pg_params(&params, &types).unwrap();
        assert_eq!(
            bound,
            vec![
                PgBoundParam::Int2(7),
                PgBoundParam::Int4(42),
                PgBoundParam::Int8(9_000_000_000),
                PgBoundParam::Float8(1.5),
                PgBoundParam::Bool(true),
                PgBoundParam::Text("hello".to_string()),
                PgBoundParam::Null,
            ]
        );

        assert_eq!(
            bind_pg_params(&[WireParam::Int(100_000)], &[Type::INT2]),
            Err(WireError::UnsupportedParam)
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Int(1)], &[Type::INT4, Type::INT4]),
            Err(WireError::ParamCountMismatch)
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Bool(true)], &[Type::INT4]),
            Err(WireError::UnsupportedParam)
        );
    }
}
