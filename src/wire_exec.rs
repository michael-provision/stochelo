use std::collections::HashMap;
use std::error::Error as StdError;
use std::fmt::Write as _;
use std::str::FromStr;
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

use postgres::types::{private::BytesMut, to_sql_checked, Format, FromSql, IsNull, Kind, ToSql, Type};
use postgres::{Client, Row as PgRow, Statement as PgStatement};
use crate::pg_tls::connect_sync_postgres;
use crate::wire_v2::{PgWireQueryErr, is_pg_fatal_or_transport_err, is_pg_stale_plan_err};
use rusqlite::functions::{Aggregate as SqliteAggregate, Context as SqliteFuncContext, FunctionFlags};
use rusqlite::types::{
    ToSqlOutput as SqliteToSqlOutput, Value as SqliteValue, ValueRef as SqliteValueRef,
};
use rusqlite::{
    params_from_iter, Connection as SqliteConnection, OpenFlags, ToSql as SqliteToSql,
};

pub const COERCE_NONE: u8 = 0;
pub const COERCE_BOOL: u8 = 1;
pub const COERCE_INT: u8 = 2;
pub const COERCE_FLOAT: u8 = 3;
pub const COERCE_STR: u8 = 4;
pub const COERCE_COUNT: u8 = 5;
pub const COERCE_UUID: u8 = 6;
pub const COERCE_DATE: u8 = 7;
pub const COERCE_DATETIME_NAIVE: u8 = 8;
pub const COERCE_DATETIME_UTC: u8 = 9;
pub const COERCE_TIME: u8 = 10;
pub const COERCE_DECIMAL: u8 = 11;
pub const COERCE_JSON: u8 = 12;
pub const COERCE_BYTES: u8 = 13;
pub const COERCE_DURATION: u8 = 14;
pub const COERCE_JSON_KEY: u8 = 15;
pub const COERCE_ARRAY: u8 = 16;
pub const COERCE_RANGE: u8 = 17;
pub const COERCE_HSTORE: u8 = 18;
pub const COERCE_RANGE_NAIVE: u8 = 19;
pub const COERCE_TRUNC_DATE: u8 = 20;
#[cfg(feature = "python")]
const COERCE_PG_CURSOR: u8 = 21;
pub const COERCE_DECIMAL_Q_BASE: u8 = 128;
pub const COERCE_DECIMAL_Q_MAX_PLACES: u8 = 30;

const PG_EPOCH_UNIX_DAYS: i64 = 10_957;
pub(crate) const MICROS_PER_DAY: i64 = 86_400_000_000;

#[inline]
pub fn decimal_quantize_places(coercion: u8) -> Option<u8> {
    if coercion >= COERCE_DECIMAL_Q_BASE {
        let dp = coercion - COERCE_DECIMAL_Q_BASE;
        if dp <= COERCE_DECIMAL_Q_MAX_PLACES {
            return Some(dp);
        }
    }
    None
}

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
    PgInt4(i32),
    PgInt8(i64),
    Float(f64),
    Str(String),
    Bytes(Vec<u8>),
    Uuid([u8; 16]),
    Decimal(String),
    Date {
        pg_days: i32,
        iso: String,
    },
    Time {
        micros: i64,
        iso: String,
    },
    DateTime {
        pg_micros: i64,
        iso: String,
        aware: bool,
    },
    Duration {
        days: i32,
        micros: i64,
    },
    Json(String),
    Jsonb(String),
    Array(Vec<WireParam>),
    Range {
        empty: bool,
        lower_inc: bool,
        upper_inc: bool,
        lower: Option<Box<WireParam>>,
        upper: Option<Box<WireParam>>,
    },
    HStore(Vec<(String, Option<String>)>),
}

pub(crate) fn infer_wire_param_oid(p: &WireParam) -> u32 {
    match p {
        WireParam::Null | WireParam::Str(_) => 0,
        WireParam::Array(items) => {
            let mut has_int = false;
            let mut needs_int8 = false;
            for item in items {
                match item {
                    WireParam::Null => {}
                    WireParam::Int(n) => {
                        has_int = true;
                        if i32::try_from(*n).is_err() {
                            needs_int8 = true;
                        }
                    }
                    _ => return 0,
                }
            }
            if has_int && needs_int8 {
                Type::INT8_ARRAY.oid()
            } else {
                0
            }
        }
        WireParam::Bool(_) => Type::BOOL.oid(),
        WireParam::PgInt4(_) => Type::INT4.oid(),
        WireParam::PgInt8(_) => Type::INT8.oid(),
        WireParam::Int(n) => {
            if i16::try_from(*n).is_ok() {
                Type::INT2.oid()
            } else if i32::try_from(*n).is_ok() {
                Type::INT4.oid()
            } else {
                Type::INT8.oid()
            }
        }
        WireParam::Float(_) => Type::FLOAT8.oid(),
        WireParam::Bytes(_) => Type::BYTEA.oid(),
        WireParam::Uuid(_) => Type::UUID.oid(),
        WireParam::Decimal(_) => Type::NUMERIC.oid(),
        WireParam::Date { .. } => Type::DATE.oid(),
        WireParam::Time { .. } => Type::TIME.oid(),
        WireParam::DateTime { aware, .. } => {
            if *aware {
                Type::TIMESTAMPTZ.oid()
            } else {
                Type::TIMESTAMP.oid()
            }
        }
        WireParam::Duration { .. } => Type::INTERVAL.oid(),
        WireParam::Json(_) => Type::JSON.oid(),
        WireParam::Jsonb(_) => Type::JSONB.oid(),
        WireParam::Range { .. } | WireParam::HStore(_) => 0,
    }
}

pub(crate) fn infer_wire_param_oids(params: &[WireParam]) -> Vec<u32> {
    params.iter().map(infer_wire_param_oid).collect()
}

pub(crate) fn pg_type_from_hint_oid(oid: u32) -> Type {
    if oid == 0 {
        Type::new(String::new(), 0, Kind::Simple, String::new())
    } else if let Some(ty) = Type::from_oid(oid) {
        ty
    } else {
        Type::new(String::new(), oid, Kind::Simple, String::new())
    }
}

pub(crate) fn is_pg_prepare_type_mismatch(err: &postgres::Error) -> bool {
    err.as_db_error().is_some_and(|db| {
        db.code() == &postgres::error::SqlState::UNDEFINED_FUNCTION
            && db.where_().is_none()
            && matches!(db.routine(), Some("ParseFuncOrColumn" | "op_error"))
    })
}

pub(crate) fn can_retry_pg_text_equality(
    err: &postgres::Error,
    sql: &str,
    param_oids: &[u32],
) -> bool {
    let Some(db) = err.as_db_error() else {
        return false;
    };
    if !is_pg_prepare_type_mismatch(err)
        || db.routine() != Some("op_error")
        || !crate::wire_v2::first_sql_keyword(sql).eq_ignore_ascii_case("SELECT")
        || param_oids.is_empty()
        || !param_oids.iter().all(|oid| {
            [Type::INT2.oid(), Type::INT4.oid(), Type::INT8.oid()].contains(oid)
        })
    {
        return false;
    }
    let Some(postgres::error::ErrorPosition::Original(pos)) = db.position() else {
        return false;
    };
    sql.chars().nth(pos.saturating_sub(1) as usize) == Some('=')
}

pub(crate) fn build_pg_prepare_types(param_oids: &[u32]) -> Vec<Type> {
    if param_oids.iter().all(|&oid| oid == 0) {
        Vec::new()
    } else {
        param_oids
            .iter()
            .map(|&oid| pg_type_from_hint_oid(oid))
            .collect()
    }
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
    Interrupted,
    AuthorizationDenied(String),
    AcquireTimeout(String),
}

#[cfg(feature = "python")]
pub(crate) fn widen_pg_float4(value: f32) -> f64 {
    value.to_string().parse().unwrap_or(f64::from(value))
}

/// Rewrites Django `%s`-parameterized SQL into SQLite (`?`) or PostgreSQL (`$1, $2, ...`)
/// placeholders while preserving single-quoted string literals (`'...'` with `''` escapes),
/// double-quoted identifiers (`"..."` with `""` escapes), and SQL comments (`/* ... */`, `-- ...`),
/// and unescaping `%%` -> `%` everywhere except in comments.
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
            let mut start = i;
            i += 1;
            while i < len {
                if bytes[i] == quote {
                    if i + 1 < len && bytes[i + 1] == quote {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else if bytes[i] == b'%' && bytes.get(i + 1) == Some(&b'%') {
                    out.push_str(&sql[start..=i]);
                    i += 2;
                    start = i;
                } else {
                    i += 1;
                }
            }
            out.push_str(&sql[start..i]);
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let start = i;
            i += 2;
            while i + 1 < len && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                i += 1;
            }
            i = if i + 1 < len { i + 2 } else { len };
            out.push_str(&sql[start..i]);
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            let start = i;
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            if i < len {
                i += 1;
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
            while i < len
                && bytes[i] != b'\''
                && bytes[i] != b'"'
                && bytes[i] != b'%'
                && bytes[i] != b'/'
                && bytes[i] != b'-'
            {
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

pub(crate) fn days_from_civil(year: i32, month: u8, day: u8) -> i64 {
    let y = i64::from(year) - if month <= 2 { 1 } else { 0 };
    let era = y.div_euclid(400);
    let yoe = (y - era * 400) as u64;
    let m = u64::from(month);
    let d = u64::from(day);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + (doe as i64) - 719_468
}

#[cfg(any(feature = "python", test))]
pub(crate) fn civil_from_days(z: i64) -> (i32, u8, u8) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    (year as i32, m as u8, d as u8)
}

pub(crate) fn is_leap_year(year: i32) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

pub(crate) fn is_valid_ymd(year: i32, month: u8, day: u8) -> bool {
    if !(1..=9999).contains(&year) || !(1..=12).contains(&month) || day == 0 {
        return false;
    }
    let max_day = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(year) {
                29
            } else {
                28
            }
        }
        _ => return false,
    };
    day <= max_day
}

#[cfg(any(feature = "python", test))]
pub(crate) fn pg_days_to_ymd(pg_days: i32) -> Option<(i32, u8, u8)> {
    if pg_days == i32::MAX || pg_days == i32::MIN {
        return None;
    }
    let (y, m, d) = civil_from_days(i64::from(pg_days) + PG_EPOCH_UNIX_DAYS);
    if is_valid_ymd(y, m, d) {
        Some((y, m, d))
    } else {
        None
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn pg_micros_to_ymdhmsu(pg_micros: i64) -> Option<(i32, u8, u8, u8, u8, u8, u32)> {
    if pg_micros == i64::MAX || pg_micros == i64::MIN {
        return None;
    }
    let days = pg_micros.div_euclid(MICROS_PER_DAY);
    let day_us = pg_micros.rem_euclid(MICROS_PER_DAY) as u64;
    let (y, m, d) = civil_from_days(days + PG_EPOCH_UNIX_DAYS);
    if !is_valid_ymd(y, m, d) {
        return None;
    }
    let total_secs = day_us / 1_000_000;
    let micro = (day_us % 1_000_000) as u32;
    let hour = (total_secs / 3600) as u8;
    let minute = ((total_secs % 3600) / 60) as u8;
    let second = (total_secs % 60) as u8;
    Some((y, m, d, hour, minute, second, micro))
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn ymdhmsu_to_pg_micros(
    year: i32,
    month: u8,
    day: u8,
    hour: u8,
    minute: u8,
    second: u8,
    microsecond: u32,
    offset_micros: i64,
) -> Option<i64> {
    if !is_valid_ymd(year, month, day)
        || hour >= 24
        || minute >= 60
        || second >= 60
        || microsecond >= 1_000_000
    {
        return None;
    }
    let pg_days = days_from_civil(year, month, day) - PG_EPOCH_UNIX_DAYS;
    let day_us =
        (i64::from(hour) * 3600 + i64::from(minute) * 60 + i64::from(second)) * 1_000_000
            + i64::from(microsecond);
    pg_days
        .checked_mul(MICROS_PER_DAY)?
        .checked_add(day_us)?
        .checked_sub(offset_micros)
}

#[inline]
fn hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

pub(crate) fn parse_uuid_bytes(s: &str) -> Option<[u8; 16]> {
    let b = s.as_bytes();
    let mut out = [0u8; 16];
    if b.len() == 32 {
        for i in 0..16 {
            let hi = hex_nibble(b[2 * i])?;
            let lo = hex_nibble(b[2 * i + 1])?;
            out[i] = (hi << 4) | lo;
        }
        return Some(out);
    }
    if b.len() == 36
        && b[8] == b'-'
        && b[13] == b'-'
        && b[18] == b'-'
        && b[23] == b'-'
    {
        let mut out_idx = 0usize;
        let mut i = 0usize;
        while i < 36 {
            if i == 8 || i == 13 || i == 18 || i == 23 {
                i += 1;
                continue;
            }
            let hi = hex_nibble(b[i])?;
            let lo = hex_nibble(b[i + 1])?;
            out[out_idx] = (hi << 4) | lo;
            out_idx += 1;
            i += 2;
        }
        return Some(out);
    }
    None
}

pub(crate) fn format_uuid_hex(raw: &[u8; 16]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(32);
    for &byte in raw {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

pub(crate) fn format_uuid_hyphenated(raw: &[u8; 16]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(36);
    for (idx, &byte) in raw.iter().enumerate() {
        if idx == 4 || idx == 6 || idx == 8 || idx == 10 {
            out.push('-');
        }
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

#[inline]
fn parse_digits_u32(b: &[u8]) -> Option<u32> {
    if b.is_empty() {
        return None;
    }
    let mut acc: u32 = 0;
    for &ch in b {
        if !ch.is_ascii_digit() {
            return None;
        }
        acc = acc.checked_mul(10)?.checked_add(u32::from(ch - b'0'))?;
    }
    Some(acc)
}

pub(crate) fn parse_iso_date(s: &str) -> Option<(i32, u8, u8)> {
    let b = s.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let year = parse_digits_u32(&b[0..4])? as i32;
    let month = parse_digits_u32(&b[5..7])? as u8;
    let day = parse_digits_u32(&b[8..10])? as u8;
    if is_valid_ymd(year, month, day) {
        Some((year, month, day))
    } else {
        None
    }
}

fn parse_time_prefix(b: &[u8]) -> Option<(u8, u8, u8, u32, usize)> {
    if b.len() < 5 || b[2] != b':' {
        return None;
    }
    let hour = parse_digits_u32(&b[0..2])? as u8;
    let minute = parse_digits_u32(&b[3..5])? as u8;
    if hour >= 24 || minute >= 60 {
        return None;
    }
    let mut pos = 5;
    let mut second: u8 = 0;
    let mut micro: u32 = 0;
    if pos < b.len() && b[pos] == b':' {
        if pos + 3 > b.len() {
            return None;
        }
        second = parse_digits_u32(&b[pos + 1..pos + 3])? as u8;
        if second >= 60 {
            return None;
        }
        pos += 3;
        if pos < b.len() && b[pos] == b'.' {
            pos += 1;
            let frac_start = pos;
            while pos < b.len() && b[pos].is_ascii_digit() {
                pos += 1;
            }
            let frac_len = pos - frac_start;
            if frac_len == 0 || frac_len > 6 {
                return None;
            }
            let mut val = parse_digits_u32(&b[frac_start..pos])?;
            for _ in frac_len..6 {
                val *= 10;
            }
            micro = val;
        }
    }
    Some((hour, minute, second, micro, pos))
}

pub(crate) fn parse_iso_time(s: &str) -> Option<(u8, u8, u8, u32)> {
    let b = s.as_bytes();
    let (h, m, sec, us, consumed) = parse_time_prefix(b)?;
    if consumed != b.len() {
        return None;
    }
    Some((h, m, sec, us))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct ParsedIsoDateTime {
    pub year: i32,
    pub month: u8,
    pub day: u8,
    pub hour: u8,
    pub minute: u8,
    pub second: u8,
    pub microsecond: u32,
    pub offset_secs: Option<i32>,
}

pub(crate) fn parse_iso_datetime(s: &str) -> Option<ParsedIsoDateTime> {
    let b = s.as_bytes();
    if b.len() < 16 {
        return None;
    }
    let (year, month, day) = parse_iso_date(s.get(..10)?)?;
    if b[10] != b' ' && b[10] != b'T' && b[10] != b't' {
        return None;
    }
    let (hour, minute, second, microsecond, time_len) = parse_time_prefix(&b[11..])?;
    let rest = &b[11 + time_len..];
    let offset_secs = if rest.is_empty() {
        None
    } else if rest == b"Z" || rest == b"z" {
        Some(0)
    } else if rest[0] == b'+' || rest[0] == b'-' {
        let sign: i32 = if rest[0] == b'-' { -1 } else { 1 };
        let tz = &rest[1..];
        let (tz_h, tz_m, tz_s) = match tz.len() {
            2 => (parse_digits_u32(tz)? as i32, 0i32, 0i32),
            4 => (
                parse_digits_u32(&tz[0..2])? as i32,
                parse_digits_u32(&tz[2..4])? as i32,
                0i32,
            ),
            5 if tz[2] == b':' => (
                parse_digits_u32(&tz[0..2])? as i32,
                parse_digits_u32(&tz[3..5])? as i32,
                0i32,
            ),
            6 => (
                parse_digits_u32(&tz[0..2])? as i32,
                parse_digits_u32(&tz[2..4])? as i32,
                parse_digits_u32(&tz[4..6])? as i32,
            ),
            8 if tz[2] == b':' && tz[5] == b':' => (
                parse_digits_u32(&tz[0..2])? as i32,
                parse_digits_u32(&tz[3..5])? as i32,
                parse_digits_u32(&tz[6..8])? as i32,
            ),
            _ => return None,
        };
        if tz_h >= 24 || tz_m >= 60 || tz_s >= 60 {
            return None;
        }
        Some(sign * (tz_h * 3600 + tz_m * 60 + tz_s))
    } else {
        return None;
    };
    Some(ParsedIsoDateTime {
        year,
        month,
        day,
        hour,
        minute,
        second,
        microsecond,
        offset_secs,
    })
}

pub(crate) fn encode_pg_numeric_str(s: &str, out: &mut BytesMut) -> Result<(), String> {
    let trimmed = s.trim();
    if trimmed.eq_ignore_ascii_case("nan") {
        out.extend_from_slice(&0u16.to_be_bytes());
        out.extend_from_slice(&0i16.to_be_bytes());
        out.extend_from_slice(&0xC000u16.to_be_bytes());
        out.extend_from_slice(&0u16.to_be_bytes());
        return Ok(());
    }
    if trimmed.eq_ignore_ascii_case("infinity") || trimmed.eq_ignore_ascii_case("+infinity") {
        out.extend_from_slice(&0u16.to_be_bytes());
        out.extend_from_slice(&0i16.to_be_bytes());
        out.extend_from_slice(&0xD000u16.to_be_bytes());
        out.extend_from_slice(&0u16.to_be_bytes());
        return Ok(());
    }
    if trimmed.eq_ignore_ascii_case("-infinity") {
        out.extend_from_slice(&0u16.to_be_bytes());
        out.extend_from_slice(&0i16.to_be_bytes());
        out.extend_from_slice(&0xF000u16.to_be_bytes());
        out.extend_from_slice(&0u16.to_be_bytes());
        return Ok(());
    }

    let (neg, rest) = if let Some(r) = trimmed.strip_prefix('-') {
        (true, r)
    } else if let Some(r) = trimmed.strip_prefix('+') {
        (false, r)
    } else {
        (false, trimmed)
    };

    let (mantissa_str, exp10): (&str, i32) = if let Some(pos) = rest.find(['e', 'E']) {
        let e_val = rest[pos + 1..]
            .parse::<i32>()
            .map_err(|_| format!("invalid decimal exponent: {s}"))?;
        (&rest[..pos], e_val)
    } else {
        (rest, 0)
    };

    let (int_raw, frac_raw) = match mantissa_str.split_once('.') {
        Some((a, b)) => (a, b),
        None => (mantissa_str, ""),
    };
    if (int_raw.is_empty() && frac_raw.is_empty())
        || !int_raw.bytes().all(|b| b.is_ascii_digit())
        || !frac_raw.bytes().all(|b| b.is_ascii_digit())
    {
        return Err(format!("invalid decimal literal: {s}"));
    }

    const MAX_DSCALE: i64 = 0x3fff;
    let scale = (frac_raw.len() as i64 - i64::from(exp10)).max(0);
    if scale > MAX_DSCALE || exp10 > i32::MAX / 2 {
        return Err("value overflows numeric format".into());
    }

    let mut mantissa = String::with_capacity(int_raw.len() + frac_raw.len());
    mantissa.push_str(int_raw);
    mantissa.push_str(frac_raw);
    let significant = mantissa.trim_start_matches('0');
    let leading_zeros = mantissa.len() - significant.len();
    let digits = significant.trim_end_matches('0').as_bytes();
    let (weight, padding) = if digits.is_empty() {
        (0, 0)
    } else {
        let power = int_raw.len() as i64 + i64::from(exp10) - leading_zeros as i64 - 1;
        let weight = i16::try_from(power.div_euclid(4))
            .map_err(|_| "value overflows numeric format".to_string())?;
        (weight, 3 - power.rem_euclid(4) as usize)
    };
    let ndigits = u16::try_from((padding + digits.len()).div_ceil(4))
        .map_err(|_| "ndigits overflow".to_string())?;
    let sign: u16 = if neg && ndigits != 0 { 0x4000 } else { 0 };
    out.extend_from_slice(&ndigits.to_be_bytes());
    out.extend_from_slice(&weight.to_be_bytes());
    out.extend_from_slice(&sign.to_be_bytes());
    out.extend_from_slice(&(scale as u16).to_be_bytes());

    let mut decimal_digits =
        std::iter::repeat_n(0u16, padding).chain(digits.iter().map(|b| u16::from(b - b'0')));
    for _ in 0..ndigits {
        let mut group = 0u16;
        for _ in 0..4 {
            group = group * 10 + decimal_digits.next().unwrap_or(0);
        }
        out.extend_from_slice(&group.to_be_bytes());
    }
    Ok(())
}

pub(crate) fn encode_pg_numeric_vec(s: &str) -> Result<Vec<u8>, WireError> {
    let mut buf = BytesMut::new();
    encode_pg_numeric_str(s, &mut buf).map_err(|_| WireError::UnsupportedParam)?;
    Ok(buf.into())
}

#[cfg(any(feature = "python", test))]
pub(crate) fn format_pg_inet(raw: &[u8]) -> Option<String> {
    if raw.len() < 4 {
        return None;
    }
    let family = raw[0];
    let bits = raw[1];
    let is_cidr = raw[2];
    let nb = raw[3];
    match family {
        2 => {
            if nb != 4 || raw.len() != 8 || bits > 32 {
                return None;
            }
            let mut out = String::with_capacity(18);
            let _ = write!(out, "{}.{}.{}.{}", raw[4], raw[5], raw[6], raw[7]);
            if is_cidr != 0 || bits < 32 {
                let _ = write!(out, "/{bits}");
            }
            Some(out)
        }
        3 => {
            if nb != 16 || raw.len() != 20 || bits > 128 {
                return None;
            }
            let mut words = [0u16; 8];
            for i in 0..8 {
                words[i] = u16::from_be_bytes([raw[4 + i * 2], raw[5 + i * 2]]);
            }
            let mut best_base: Option<usize> = None;
            let mut best_len: usize = 0;
            let mut cur_base: Option<usize> = None;
            let mut cur_len: usize = 0;
            for (i, &w) in words.iter().enumerate() {
                if w == 0 {
                    if cur_base.is_none() {
                        cur_base = Some(i);
                        cur_len = 1;
                    } else {
                        cur_len += 1;
                    }
                } else if let Some(cb) = cur_base {
                    if cur_len > best_len {
                        best_base = Some(cb);
                        best_len = cur_len;
                    }
                    cur_base = None;
                    cur_len = 0;
                }
            }
            if let Some(cb) = cur_base
                && cur_len > best_len
            {
                best_base = Some(cb);
                best_len = cur_len;
            }
            if best_len < 2 {
                best_base = None;
                best_len = 0;
            }
            let mut out = String::with_capacity(43);
            if best_base == Some(0) && best_len == 6 {
                let _ = write!(out, "::{}.{}.{}.{}", raw[16], raw[17], raw[18], raw[19]);
            } else if best_base == Some(0) && best_len == 5 && words[5] == 0xffff {
                let _ = write!(
                    out,
                    "::ffff:{}.{}.{}.{}",
                    raw[16], raw[17], raw[18], raw[19]
                );
            } else {
                let mut i = 0usize;
                while i < 8 {
                    if Some(i) == best_base {
                        out.push_str("::");
                        i += best_len;
                        continue;
                    }
                    if i > 0 && Some(i) != best_base.map(|b| b + best_len) {
                        out.push(':');
                    }
                    let _ = write!(out, "{:x}", words[i]);
                    i += 1;
                }
            }
            if is_cidr != 0 || bits < 128 {
                let _ = write!(out, "/{bits}");
            }
            Some(out)
        }
        _ => None,
    }
}

pub(crate) fn encode_pg_inet(s: &str, is_cidr: bool) -> Option<Vec<u8>> {
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return None;
    }
    let (addr_str, prefix_opt) = match trimmed.split_once('/') {
        Some((a, p)) => (a, Some(p)),
        None => (trimmed, None),
    };
    match std::net::IpAddr::from_str(addr_str).ok()? {
        std::net::IpAddr::V4(v4) => {
            let bits: u8 = match prefix_opt {
                Some(p) => {
                    let b = p.parse::<u8>().ok()?;
                    if b > 32 {
                        return None;
                    }
                    b
                }
                None => 32,
            };
            let octets = v4.octets();
            if is_cidr {
                let mask: u32 = if bits == 0 { 0 } else { !0u32 << (32 - bits) };
                if (u32::from_be_bytes(octets) & !mask) != 0 {
                    return None;
                }
            }
            let mut out = Vec::with_capacity(8);
            out.extend_from_slice(&[2, bits, u8::from(is_cidr), 4]);
            out.extend_from_slice(&octets);
            Some(out)
        }
        std::net::IpAddr::V6(v6) => {
            let bits: u8 = match prefix_opt {
                Some(p) => {
                    let b = p.parse::<u8>().ok()?;
                    if b > 128 {
                        return None;
                    }
                    b
                }
                None => 128,
            };
            let octets = v6.octets();
            if is_cidr {
                let mask: u128 = if bits == 0 { 0 } else { !0u128 << (128 - bits) };
                if (u128::from_be_bytes(octets) & !mask) != 0 {
                    return None;
                }
            }
            let mut out = Vec::with_capacity(20);
            out.extend_from_slice(&[3, bits, u8::from(is_cidr), 16]);
            out.extend_from_slice(&octets);
            Some(out)
        }
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn pg_interval_to_dsu(days: i32, micros: i64, months: i32) -> Option<(i32, i32, i32)> {
    let month_days: i64 = if months > 0 {
        let m = i64::from(months);
        (m / 12) * 365 + (m % 12) * 30
    } else if months < 0 {
        let m = -i64::from(months);
        -((m / 12) * 365 + (m % 12) * 30)
    } else {
        0
    };
    let extra_days = micros.div_euclid(MICROS_PER_DAY);
    let rem_us = micros.rem_euclid(MICROS_PER_DAY);
    let secs = (rem_us / 1_000_000) as i32;
    let us = (rem_us % 1_000_000) as i32;
    let total_days = i64::from(days)
        .checked_add(month_days)?
        .checked_add(extra_days)?;
    if !(-999_999_999..=999_999_999).contains(&total_days) {
        return None;
    }
    Some((total_days as i32, secs, us))
}

#[cfg(feature = "python")]
#[derive(Debug)]
pub(crate) struct PgRawBytes(pub(crate) Vec<u8>);

#[cfg(feature = "python")]
impl<'a> FromSql<'a> for PgRawBytes {
    fn from_sql(
        _ty: &Type,
        raw: &'a [u8],
    ) -> Result<Self, Box<dyn StdError + Sync + Send>> {
        Ok(Self(raw.to_vec()))
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }
}

#[cfg(feature = "python")]
#[derive(Debug)]
struct PgAnyPresent;

#[cfg(feature = "python")]
impl<'a> FromSql<'a> for PgAnyPresent {
    fn from_sql(
        _ty: &Type,
        _raw: &'a [u8],
    ) -> Result<Self, Box<dyn StdError + Sync + Send>> {
        Ok(Self)
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }
}

pub(crate) fn encode_pg_binary_array_nd(
    elem_oid: u32,
    dims: &[usize],
    elems: &[Option<Vec<u8>>],
    out: &mut BytesMut,
) -> Result<(), Box<dyn StdError + Sync + Send>> {
    if dims.is_empty() || elems.is_empty() || dims.contains(&0) {
        out.extend_from_slice(&0i32.to_be_bytes());
        out.extend_from_slice(&0i32.to_be_bytes());
        out.extend_from_slice(&elem_oid.to_be_bytes());
        return Ok(());
    }
    let ndim = i32::try_from(dims.len()).map_err(|_| "array dimensions too deep")?;
    let has_null: i32 = if elems.iter().any(Option::is_none) {
        1
    } else {
        0
    };
    out.extend_from_slice(&ndim.to_be_bytes());
    out.extend_from_slice(&has_null.to_be_bytes());
    out.extend_from_slice(&elem_oid.to_be_bytes());
    for &d in dims {
        let dim_len = i32::try_from(d).map_err(|_| "array dimension too large")?;
        out.extend_from_slice(&dim_len.to_be_bytes());
        out.extend_from_slice(&1i32.to_be_bytes());
    }
    for el in elems {
        match el {
            None => out.extend_from_slice(&(-1i32).to_be_bytes()),
            Some(raw) => {
                let el_len = i32::try_from(raw.len()).map_err(|_| "array element too large")?;
                out.extend_from_slice(&el_len.to_be_bytes());
                out.extend_from_slice(raw);
            }
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) fn encode_pg_binary_array_1d(
    elem_oid: u32,
    elems: &[Option<Vec<u8>>],
    out: &mut BytesMut,
) -> Result<(), Box<dyn StdError + Sync + Send>> {
    if elems.is_empty() {
        encode_pg_binary_array_nd(elem_oid, &[], &[], out)
    } else {
        encode_pg_binary_array_nd(elem_oid, &[elems.len()], elems, out)
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_binary_array_nd(
    raw: &[u8],
) -> Option<(u32, Vec<usize>, Vec<Option<&[u8]>>)> {
    if raw.len() < 12 {
        return None;
    }
    let ndim = i32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
    let elem_oid = u32::from_be_bytes([raw[8], raw[9], raw[10], raw[11]]);
    if ndim == 0 {
        return if raw.len() == 12 {
            Some((elem_oid, Vec::new(), Vec::new()))
        } else {
            None
        };
    }
    if !(1..=16).contains(&ndim) {
        return None;
    }
    let ndim_usize = ndim as usize;
    let header_len = 12usize.checked_add(ndim_usize.checked_mul(8)?)?;
    if raw.len() < header_len {
        return None;
    }
    let mut dims = Vec::with_capacity(ndim_usize);
    let mut total = 1usize;
    for d in 0..ndim_usize {
        let off = 12 + d * 8;
        let dim_len = i32::from_be_bytes([raw[off], raw[off + 1], raw[off + 2], raw[off + 3]]);
        if dim_len < 0 {
            return None;
        }
        let du = dim_len as usize;
        dims.push(du);
        total = total.checked_mul(du)?;
    }
    let mut elems = Vec::with_capacity(total);
    let mut pos = header_len;
    for _ in 0..total {
        if pos + 4 > raw.len() {
            return None;
        }
        let el_len = i32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
        pos += 4;
        if el_len == -1 {
            elems.push(None);
        } else if el_len >= 0 {
            let n = el_len as usize;
            if pos + n > raw.len() {
                return None;
            }
            elems.push(Some(&raw[pos..pos + n]));
            pos += n;
        } else {
            return None;
        }
    }
    if pos != raw.len() {
        return None;
    }
    Some((elem_oid, dims, elems))
}

#[cfg(test)]
pub(crate) fn decode_pg_binary_array_1d(raw: &[u8]) -> Option<(u32, Vec<Option<&[u8]>>)> {
    let (elem_oid, dims, elems) = decode_pg_binary_array_nd(raw)?;
    if dims.len() <= 1 {
        Some((elem_oid, elems))
    } else {
        None
    }
}

pub(crate) const PG_RANGE_EMPTY: u8 = 0x01;
pub(crate) const PG_RANGE_LB_INC: u8 = 0x02;
pub(crate) const PG_RANGE_UB_INC: u8 = 0x04;
pub(crate) const PG_RANGE_LB_INF: u8 = 0x08;
pub(crate) const PG_RANGE_UB_INF: u8 = 0x10;

pub(crate) fn encode_pg_binary_range(
    empty: bool,
    lower_inc: bool,
    upper_inc: bool,
    lower: Option<&[u8]>,
    upper: Option<&[u8]>,
    out: &mut BytesMut,
) -> Result<(), Box<dyn StdError + Sync + Send>> {
    if empty {
        out.extend_from_slice(&[PG_RANGE_EMPTY]);
        return Ok(());
    }
    let mut flags: u8 = 0;
    if lower.is_none() {
        flags |= PG_RANGE_LB_INF;
    } else if lower_inc {
        flags |= PG_RANGE_LB_INC;
    }
    if upper.is_none() {
        flags |= PG_RANGE_UB_INF;
    } else if upper_inc {
        flags |= PG_RANGE_UB_INC;
    }
    out.extend_from_slice(&[flags]);
    if let Some(lb) = lower {
        let len = i32::try_from(lb.len()).map_err(|_| "range lower bound too large")?;
        out.extend_from_slice(&len.to_be_bytes());
        out.extend_from_slice(lb);
    }
    if let Some(ub) = upper {
        let len = i32::try_from(ub.len()).map_err(|_| "range upper bound too large")?;
        out.extend_from_slice(&len.to_be_bytes());
        out.extend_from_slice(ub);
    }
    Ok(())
}

#[cfg(any(feature = "python", test))]
#[allow(clippy::type_complexity)]
pub(crate) fn decode_pg_binary_range(
    raw: &[u8],
) -> Option<(bool, bool, bool, Option<&[u8]>, Option<&[u8]>)> {
    let &flags = raw.first()?;
    if (flags & PG_RANGE_EMPTY) != 0 {
        return if raw.len() == 1 {
            Some((true, false, false, None, None))
        } else {
            None
        };
    }
    let lower_inc = (flags & PG_RANGE_LB_INC) != 0;
    let upper_inc = (flags & PG_RANGE_UB_INC) != 0;
    let lower_inf = (flags & PG_RANGE_LB_INF) != 0;
    let upper_inf = (flags & PG_RANGE_UB_INF) != 0;
    let mut pos = 1usize;
    let lower = if lower_inf {
        None
    } else {
        if pos + 4 > raw.len() {
            return None;
        }
        let len = i32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
        pos += 4;
        if len < 0 || pos + (len as usize) > raw.len() {
            return None;
        }
        let slice = &raw[pos..pos + (len as usize)];
        pos += len as usize;
        Some(slice)
    };
    let upper = if upper_inf {
        None
    } else {
        if pos + 4 > raw.len() {
            return None;
        }
        let len = i32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
        pos += 4;
        if len < 0 || pos + (len as usize) > raw.len() {
            return None;
        }
        let slice = &raw[pos..pos + (len as usize)];
        pos += len as usize;
        Some(slice)
    };
    if pos != raw.len() {
        return None;
    }
    Some((false, lower_inc, upper_inc, lower, upper))
}

pub(crate) fn pg_range_subtype(ty: &Type) -> Option<Type> {
    match *ty {
        Type::INT4_RANGE => Some(Type::INT4),
        Type::INT8_RANGE => Some(Type::INT8),
        Type::NUM_RANGE => Some(Type::NUMERIC),
        Type::DATE_RANGE => Some(Type::DATE),
        Type::TS_RANGE => Some(Type::TIMESTAMP),
        Type::TSTZ_RANGE => Some(Type::TIMESTAMPTZ),
        _ => None,
    }
}

pub(crate) fn encode_pg_binary_hstore(
    entries: &[(String, Option<String>)],
    out: &mut BytesMut,
) -> Result<(), Box<dyn StdError + Sync + Send>> {
    let count = i32::try_from(entries.len()).map_err(|_| "hstore too many entries")?;
    out.extend_from_slice(&count.to_be_bytes());
    for (k, v) in entries {
        let kb = k.as_bytes();
        let klen = i32::try_from(kb.len()).map_err(|_| "hstore key too large")?;
        out.extend_from_slice(&klen.to_be_bytes());
        out.extend_from_slice(kb);
        match v {
            None => out.extend_from_slice(&(-1i32).to_be_bytes()),
            Some(vs) => {
                let vb = vs.as_bytes();
                let vlen = i32::try_from(vb.len()).map_err(|_| "hstore val too large")?;
                out.extend_from_slice(&vlen.to_be_bytes());
                out.extend_from_slice(vb);
            }
        }
    }
    Ok(())
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_binary_hstore(raw: &[u8]) -> Option<Vec<(&str, Option<&str>)>> {
    if raw.len() < 4 {
        return None;
    }
    let count = i32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
    if count < 0 {
        return None;
    }
    let n = count as usize;
    let mut out = Vec::with_capacity(n);
    let mut pos = 4usize;
    for _ in 0..n {
        if pos + 4 > raw.len() {
            return None;
        }
        let klen = i32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
        pos += 4;
        if klen < 0 || pos + (klen as usize) > raw.len() {
            return None;
        }
        let key = std::str::from_utf8(&raw[pos..pos + (klen as usize)]).ok()?;
        pos += klen as usize;
        if pos + 4 > raw.len() {
            return None;
        }
        let vlen = i32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
        pos += 4;
        let val = if vlen == -1 {
            None
        } else if vlen >= 0 && pos + (vlen as usize) <= raw.len() {
            let s = std::str::from_utf8(&raw[pos..pos + (vlen as usize)]).ok()?;
            pos += vlen as usize;
            Some(s)
        } else {
            return None;
        };
        out.push((key, val));
    }
    if pos != raw.len() {
        return None;
    }
    Some(out)
}

pub(crate) fn format_pg_hstore_text(entries: &[(String, Option<String>)]) -> String {
    if entries.is_empty() {
        return String::new();
    }
    let mut out = String::with_capacity(entries.len() * 16);
    for (idx, (k, v)) in entries.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push('"');
        for ch in k.chars() {
            match ch {
                '\\' => out.push_str("\\\\"),
                '"' => out.push_str("\\\""),
                c => out.push(c),
            }
        }
        out.push_str("\"=>");
        match v {
            None => out.push_str("NULL"),
            Some(vs) => {
                out.push('"');
                for ch in vs.chars() {
                    match ch {
                        '\\' => out.push_str("\\\\"),
                        '"' => out.push_str("\\\""),
                        c => out.push(c),
                    }
                }
                out.push('"');
            }
        }
    }
    out
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_binary_tsvector(raw: &[u8]) -> Option<String> {
    if raw.len() < 4 {
        return None;
    }
    let count = u32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]) as usize;
    let mut out = String::new();
    let mut pos = 4usize;
    for idx in 0..count {
        if idx > 0 {
            out.push(' ');
        }
        let nul_off = raw[pos..].iter().position(|&b| b == 0)?;
        let lexeme = std::str::from_utf8(&raw[pos..pos + nul_off]).ok()?;
        pos += nul_off + 1;
        out.push('\'');
        for ch in lexeme.chars() {
            match ch {
                '\'' => out.push_str("''"),
                '\\' => out.push_str("\\\\"),
                c => out.push(c),
            }
        }
        out.push('\'');
        if pos + 2 > raw.len() {
            return None;
        }
        let npos = u16::from_be_bytes([raw[pos], raw[pos + 1]]) as usize;
        pos += 2;
        if pos + npos * 2 > raw.len() {
            return None;
        }
        if npos > 0 {
            out.push(':');
            for p_idx in 0..npos {
                if p_idx > 0 {
                    out.push(',');
                }
                let word = u16::from_be_bytes([raw[pos], raw[pos + 1]]);
                pos += 2;
                let p = word & 0x3FFF;
                let w = word >> 14;
                let _ = write!(out, "{p}");
                match w {
                    3 => out.push('A'),
                    2 => out.push('B'),
                    1 => out.push('C'),
                    _ => {}
                }
            }
        }
    }
    if pos != raw.len() {
        return None;
    }
    Some(out)
}

fn push_pg_range_bound_text(out: &mut String, bound: &WireParam) -> Result<(), WireError> {
    let raw = match bound {
        WireParam::Int(v) | WireParam::PgInt8(v) => v.to_string(),
        WireParam::PgInt4(v) => v.to_string(),
        WireParam::Float(v) => {
            if !v.is_finite() {
                return Err(WireError::UnsupportedParam);
            }
            v.to_string()
        }
        WireParam::Decimal(s) | WireParam::Str(s) => s.clone(),
        WireParam::Date { iso, .. }
        | WireParam::Time { iso, .. }
        | WireParam::DateTime { iso, .. } => iso.clone(),
        _ => return Err(WireError::UnsupportedParam),
    };
    let needs_quote = raw.is_empty()
        || raw
            .chars()
            .any(|c| c.is_whitespace() || matches!(c, ',' | '(' | ')' | '[' | ']' | '"' | '\\'));
    if !needs_quote {
        out.push_str(&raw);
    } else {
        out.push('"');
        for ch in raw.chars() {
            match ch {
                '\\' => out.push_str("\\\\"),
                '"' => out.push_str("\\\""),
                c => out.push(c),
            }
        }
        out.push('"');
    }
    Ok(())
}

pub(crate) fn format_pg_range_text_wire(
    empty: bool,
    lower_inc: bool,
    upper_inc: bool,
    lower: Option<&WireParam>,
    upper: Option<&WireParam>,
) -> Result<String, WireError> {
    if empty {
        return Ok("empty".to_owned());
    }
    let mut out = String::with_capacity(32);
    out.push(if lower.is_some() && lower_inc { '[' } else { '(' });
    if let Some(lb) = lower {
        push_pg_range_bound_text(&mut out, lb)?;
    }
    out.push(',');
    if let Some(ub) = upper {
        push_pg_range_bound_text(&mut out, ub)?;
    }
    out.push(if upper.is_some() && upper_inc { ']' } else { ')' });
    Ok(out)
}

fn flatten_nd_wire_array(
    items: &[WireParam],
) -> Result<(Vec<usize>, Vec<&WireParam>), WireError> {
    if items.is_empty() {
        return Ok((Vec::new(), Vec::new()));
    }
    let mut has_nested = false;
    let mut has_leaf = false;
    for item in items {
        if matches!(item, WireParam::Array(_)) {
            has_nested = true;
        } else {
            has_leaf = true;
        }
    }
    if has_nested && has_leaf {
        return Err(WireError::UnsupportedParam);
    }
    if !has_nested {
        return Ok((vec![items.len()], items.iter().collect()));
    }
    let mut expected_sub_dims: Option<Vec<usize>> = None;
    let mut flat = Vec::new();
    for item in items {
        let WireParam::Array(sub) = item else {
            return Err(WireError::UnsupportedParam);
        };
        let (sub_dims, sub_flat) = flatten_nd_wire_array(sub)?;
        match &expected_sub_dims {
            None => expected_sub_dims = Some(sub_dims),
            Some(exp) if *exp == sub_dims => {}
            Some(_) => return Err(WireError::UnsupportedParam),
        }
        flat.extend(sub_flat);
    }
    let sub_dims = expected_sub_dims.unwrap_or_default();
    if sub_dims.is_empty() {
        return Ok((Vec::new(), Vec::new()));
    }
    let mut dims = Vec::with_capacity(1 + sub_dims.len());
    dims.push(items.len());
    dims.extend(sub_dims);
    Ok((dims, flat))
}

pub(crate) fn push_pg_array_text_str(out: &mut String, s: &str) {
    let needs_quote = s.is_empty()
        || s.eq_ignore_ascii_case("null")
        || s.chars()
            .any(|c| c.is_whitespace() || c.is_control() || matches!(c, '{' | '}' | ',' | '"' | '\\'));
    if !needs_quote {
        out.push_str(s);
        return;
    }
    out.push('"');
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn format_pg_array_text_literal_wire(items: &[WireParam]) -> Result<String, WireError> {
    let mut out = String::with_capacity(2 + items.len() * 8);
    out.push('{');
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        match item {
            WireParam::Null => out.push_str("NULL"),
            WireParam::Bool(b) => out.push_str(if *b { "t" } else { "f" }),
            WireParam::Int(v) | WireParam::PgInt8(v) => {
                let _ = write!(out, "{v}");
            }
            WireParam::PgInt4(v) => {
                let _ = write!(out, "{v}");
            }
            WireParam::Float(v) => {
                if v.is_nan() {
                    out.push_str("\"NaN\"");
                } else if v.is_infinite() {
                    if v.is_sign_positive() {
                        out.push_str("\"Infinity\"");
                    } else {
                        out.push_str("\"-Infinity\"");
                    }
                } else {
                    let _ = write!(out, "{v}");
                }
            }
            WireParam::Str(s) => push_pg_array_text_str(&mut out, s),
            WireParam::Uuid(raw) => push_pg_array_text_str(&mut out, &format_uuid_hyphenated(raw)),
            WireParam::Decimal(s) => push_pg_array_text_str(&mut out, s),
            WireParam::Date { iso, .. }
            | WireParam::Time { iso, .. }
            | WireParam::DateTime { iso, .. } => push_pg_array_text_str(&mut out, iso),
            WireParam::Json(s) | WireParam::Jsonb(s) => push_pg_array_text_str(&mut out, s),
            WireParam::Array(sub) => {
                out.push_str(&format_pg_array_text_literal_wire(sub)?);
            }
            WireParam::Duration { days, micros } => {
                let _ = write!(out, "\"{days} days {micros:+} microseconds\"");
            }
            WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            } => {
                let range = format_pg_range_text_wire(
                    *empty,
                    *lower_inc,
                    *upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )?;
                push_pg_array_text_str(&mut out, &range);
            }
            WireParam::Bytes(_) | WireParam::HStore(_) => {
                return Err(WireError::UnsupportedParam);
            }
        }
    }
    out.push('}');
    Ok(out)
}

#[derive(Debug, PartialEq)]
pub(crate) enum PgBoundParam {
    Null,
    Bool(bool),
    Int2(i16),
    Int4(i32),
    Int8(i64),
    Oid(u32),
    Float4(f32),
    Float8(f64),
    Text(String),
    TextFmt(String),
    Bytes(Vec<u8>),
    Numeric(Vec<u8>),
    Uuid([u8; 16]),
    Date(i32),
    Time(i64),
    Timestamp(i64),
    Interval(i64, i32, i32),
    Inet(Vec<u8>),
    Json(String),
    Jsonb(String),
    Array {
        elem_oid: u32,
        dims: Vec<usize>,
        elems: Vec<Option<Vec<u8>>>,
    },
    Range {
        empty: bool,
        lower_inc: bool,
        upper_inc: bool,
        lower: Option<Vec<u8>>,
        upper: Option<Vec<u8>>,
    },
    HStore(Vec<(String, Option<String>)>),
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
            Self::Oid(v) => ToSql::to_sql(v, ty, out),
            Self::Float4(v) => ToSql::to_sql(v, ty, out),
            Self::Float8(v) => ToSql::to_sql(v, ty, out),
            Self::Text(s) => ToSql::to_sql(s, ty, out),
            Self::TextFmt(s) => {
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Bytes(b) => ToSql::to_sql(b, ty, out),
            Self::Numeric(raw) => {
                out.extend_from_slice(raw);
                Ok(IsNull::No)
            }
            Self::Uuid(raw) => {
                out.extend_from_slice(raw);
                Ok(IsNull::No)
            }
            Self::Date(days) => {
                out.extend_from_slice(&days.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Time(us) => {
                out.extend_from_slice(&us.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Timestamp(us) => {
                out.extend_from_slice(&us.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Interval(us, days, months) => {
                out.extend_from_slice(&us.to_be_bytes());
                out.extend_from_slice(&days.to_be_bytes());
                out.extend_from_slice(&months.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Inet(raw) => {
                out.extend_from_slice(raw);
                Ok(IsNull::No)
            }
            Self::Json(s) => {
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Jsonb(s) => {
                out.extend_from_slice(&[1u8]);
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Array {
                elem_oid,
                dims,
                elems,
            } => {
                encode_pg_binary_array_nd(*elem_oid, dims, elems, out)?;
                Ok(IsNull::No)
            }
            Self::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            } => {
                encode_pg_binary_range(
                    *empty,
                    *lower_inc,
                    *upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                    out,
                )?;
                Ok(IsNull::No)
            }
            Self::HStore(entries) => {
                encode_pg_binary_hstore(entries, out)?;
                Ok(IsNull::No)
            }
        }
    }

    fn encode_format(&self, _ty: &Type) -> Format {
        match self {
            Self::TextFmt(_) => Format::Text,
            _ => Format::Binary,
        }
    }

    fn accepts(ty: &Type) -> bool {
        let _ = ty;
        true
    }

    to_sql_checked!();
}

fn bind_pg_param_one(p: &WireParam, ty: &Type) -> Result<PgBoundParam, WireError> {
    if let Kind::Domain(inner) = ty.kind() {
        return bind_pg_param_one(p, inner);
    }
    let item = match p {
        WireParam::Null => PgBoundParam::Null,
        WireParam::Bool(b) => match *ty {
            Type::BOOL => PgBoundParam::Bool(*b),
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::PgInt4(n) => return bind_pg_param_one(&WireParam::Int(i64::from(*n)), ty),
        WireParam::Int(n) | WireParam::PgInt8(n) => match *ty {
            Type::INT2 => {
                PgBoundParam::Int2(i16::try_from(*n).map_err(|_| WireError::UnsupportedParam)?)
            }
            Type::INT4 => {
                PgBoundParam::Int4(i32::try_from(*n).map_err(|_| WireError::UnsupportedParam)?)
            }
            Type::INT8 => PgBoundParam::Int8(*n),
            Type::OID => {
                PgBoundParam::Oid(u32::try_from(*n).map_err(|_| WireError::UnsupportedParam)?)
            }
            Type::FLOAT4 => PgBoundParam::Float4(*n as f32),
            Type::FLOAT8 => PgBoundParam::Float8(*n as f64),
            Type::NUMERIC => PgBoundParam::Numeric(encode_pg_numeric_vec(&n.to_string())?),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(n.to_string())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Float(f) => match *ty {
            Type::FLOAT4 => PgBoundParam::Float4(*f as f32),
            Type::FLOAT8 => PgBoundParam::Float8(*f),
            Type::NUMERIC => PgBoundParam::Numeric(encode_pg_numeric_vec(&f.to_string())?),
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Str(s) => match *ty {
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(s.clone())
            }
            Type::REGCONFIG | Type::TS_VECTOR | Type::TSQUERY => PgBoundParam::TextFmt(s.clone()),
            Type::CHAR if s.len() == 1 => PgBoundParam::TextFmt(s.clone()),
            Type::UUID => {
                let raw = parse_uuid_bytes(s).ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Uuid(raw)
            }
            Type::DATE => {
                let (y, m, d) = parse_iso_date(s).ok_or(WireError::UnsupportedParam)?;
                let pg_days = i32::try_from(days_from_civil(y, m, d) - PG_EPOCH_UNIX_DAYS)
                    .map_err(|_| WireError::UnsupportedParam)?;
                PgBoundParam::Date(pg_days)
            }
            Type::TIME => {
                let (h, m, sec, us) = parse_iso_time(s).ok_or(WireError::UnsupportedParam)?;
                let total_us =
                    (i64::from(h) * 3600 + i64::from(m) * 60 + i64::from(sec)) * 1_000_000
                        + i64::from(us);
                PgBoundParam::Time(total_us)
            }
            Type::TIMESTAMP => {
                let dt = parse_iso_datetime(s).ok_or(WireError::UnsupportedParam)?;
                if dt.offset_secs.is_some() {
                    return Err(WireError::UnsupportedParam);
                }
                let us = ymdhmsu_to_pg_micros(
                    dt.year,
                    dt.month,
                    dt.day,
                    dt.hour,
                    dt.minute,
                    dt.second,
                    dt.microsecond,
                    0,
                )
                .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Timestamp(us)
            }
            Type::TIMESTAMPTZ => {
                let dt = parse_iso_datetime(s).ok_or(WireError::UnsupportedParam)?;
                let off = dt.offset_secs.ok_or(WireError::UnsupportedParam)?;
                let us = ymdhmsu_to_pg_micros(
                    dt.year,
                    dt.month,
                    dt.day,
                    dt.hour,
                    dt.minute,
                    dt.second,
                    dt.microsecond,
                    i64::from(off) * 1_000_000,
                )
                .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Timestamp(us)
            }
            Type::NUMERIC => PgBoundParam::Numeric(encode_pg_numeric_vec(s)?),
            Type::INET => {
                PgBoundParam::Inet(encode_pg_inet(s, false).ok_or(WireError::UnsupportedParam)?)
            }
            Type::CIDR => {
                PgBoundParam::Inet(encode_pg_inet(s, true).ok_or(WireError::UnsupportedParam)?)
            }
            Type::JSON => PgBoundParam::Json(s.clone()),
            Type::JSONB => PgBoundParam::Jsonb(s.clone()),
            Type::INT2 => PgBoundParam::Int2(
                s.trim()
                    .parse::<i16>()
                    .map_err(|_| WireError::UnsupportedParam)?,
            ),
            Type::INT4 => PgBoundParam::Int4(
                s.trim()
                    .parse::<i32>()
                    .map_err(|_| WireError::UnsupportedParam)?,
            ),
            Type::INT8 => PgBoundParam::Int8(
                s.trim()
                    .parse::<i64>()
                    .map_err(|_| WireError::UnsupportedParam)?,
            ),
            Type::OID => PgBoundParam::Oid(
                s.trim()
                    .parse::<u32>()
                    .map_err(|_| WireError::UnsupportedParam)?,
            ),
            Type::FLOAT4 => {
                let f = s
                    .trim()
                    .parse::<f32>()
                    .ok()
                    .filter(|v| v.is_finite())
                    .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Float4(f)
            }
            Type::FLOAT8 => {
                let f = s
                    .trim()
                    .parse::<f64>()
                    .ok()
                    .filter(|v| v.is_finite())
                    .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Float8(f)
            }
            Type::BOOL => match s.trim().to_ascii_lowercase().as_str() {
                "true" | "t" | "1" | "yes" | "y" | "on" => PgBoundParam::Bool(true),
                "false" | "f" | "0" | "no" | "n" | "off" => PgBoundParam::Bool(false),
                _ => return Err(WireError::UnsupportedParam),
            },
            _ if matches!(ty.kind(), Kind::Enum(_)) => PgBoundParam::Text(s.clone()),
            _ if matches!(ty.kind(), Kind::Range(_) | Kind::Array(_)) || ty.name() == "hstore" => {
                PgBoundParam::TextFmt(s.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Bytes(b) => match *ty {
            Type::BYTEA => PgBoundParam::Bytes(b.clone()),
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Uuid(raw) => match *ty {
            Type::UUID => PgBoundParam::Uuid(*raw),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(format_uuid_hyphenated(raw))
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Decimal(s) => match *ty {
            Type::NUMERIC => PgBoundParam::Numeric(encode_pg_numeric_vec(s)?),
            Type::FLOAT4 => {
                let f = s
                    .parse::<f32>()
                    .ok()
                    .filter(|v| v.is_finite())
                    .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Float4(f)
            }
            Type::FLOAT8 => {
                let f = s
                    .parse::<f64>()
                    .ok()
                    .filter(|v| v.is_finite())
                    .ok_or(WireError::UnsupportedParam)?;
                PgBoundParam::Float8(f)
            }
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(s.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Date { pg_days, iso } => match *ty {
            Type::DATE => PgBoundParam::Date(*pg_days),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(iso.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Time { micros, iso } => match *ty {
            Type::TIME => PgBoundParam::Time(*micros),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(iso.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::DateTime {
            pg_micros,
            iso,
            aware,
        } => match *ty {
            Type::TIMESTAMP if !*aware => PgBoundParam::Timestamp(*pg_micros),
            Type::TIMESTAMPTZ => PgBoundParam::Timestamp(*pg_micros),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(iso.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Duration { days, micros } => match *ty {
            Type::INTERVAL => PgBoundParam::Interval(*micros, *days, 0),
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Json(s) | WireParam::Jsonb(s) => match *ty {
            Type::JSONB => PgBoundParam::Jsonb(s.clone()),
            Type::JSON => PgBoundParam::Json(s.clone()),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN => {
                PgBoundParam::Text(s.clone())
            }
            _ => return Err(WireError::UnsupportedParam),
        },
        WireParam::Array(items) => {
            if matches!(
                *ty,
                Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN
            ) {
                return Ok(PgBoundParam::Text(format_pg_array_text_literal_wire(items)?));
            }
            let Kind::Array(elem_ty) = ty.kind() else {
                return Err(WireError::UnsupportedParam);
            };
            if let Some(text) = p.array_text_for_binding(elem_ty)? {
                return Ok(PgBoundParam::TextFmt(text));
            }
            let (dims, flat_items) = flatten_nd_wire_array(items)?;
            if dims.is_empty() && !items.is_empty() {
                let text = format_pg_array_text_literal_wire(items)?;
                return Ok(PgBoundParam::TextFmt(text));
            }
            let mut elems: Vec<Option<Vec<u8>>> = Vec::with_capacity(flat_items.len());
            for el in flat_items {
                match el {
                    WireParam::Null => elems.push(None),
                    other => {
                        let bound_el = match bind_pg_param_one(other, elem_ty) {
                            Err(WireError::UnsupportedParam)
                                if matches!(*elem_ty, Type::INT2 | Type::INT4 | Type::INT8)
                                    && other.is_integer_value() =>
                            {
                                let text = format_pg_array_text_literal_wire(items)?;
                                return Ok(PgBoundParam::TextFmt(text));
                            }
                            result => result?,
                        };
                        let mut buf = BytesMut::new();
                        match bound_el
                            .to_sql(elem_ty, &mut buf)
                            .map_err(|_| WireError::UnsupportedParam)?
                        {
                            IsNull::Yes => elems.push(None),
                            IsNull::No => elems.push(Some(buf.to_vec())),
                        }
                    }
                }
            }
            PgBoundParam::Array {
                elem_oid: elem_ty.oid(),
                dims,
                elems,
            }
        }
        WireParam::Range {
            empty,
            lower_inc,
            upper_inc,
            lower,
            upper,
        } => {
            if matches!(
                *ty,
                Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN
            ) {
                let lit = format_pg_range_text_wire(
                    *empty,
                    *lower_inc,
                    *upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )?;
                return Ok(PgBoundParam::Text(lit));
            }
            let sub_ty = pg_range_subtype(ty).ok_or(WireError::UnsupportedParam)?;
            if *empty {
                PgBoundParam::Range {
                    empty: true,
                    lower_inc: false,
                    upper_inc: false,
                    lower: None,
                    upper: None,
                }
            } else {
                let enc_bound =
                    |opt: &Option<Box<WireParam>>| -> Result<Option<Vec<u8>>, WireError> {
                        let Some(bp) = opt else {
                            return Ok(None);
                        };
                        let bound_el = bind_pg_param_one(bp, &sub_ty)?;
                        let mut buf = BytesMut::new();
                        match bound_el
                            .to_sql(&sub_ty, &mut buf)
                            .map_err(|_| WireError::UnsupportedParam)?
                        {
                            IsNull::Yes => Ok(None),
                            IsNull::No => Ok(Some(buf.to_vec())),
                        }
                    };
                let lb = enc_bound(lower)?;
                let ub = enc_bound(upper)?;
                PgBoundParam::Range {
                    empty: false,
                    lower_inc: *lower_inc && lb.is_some(),
                    upper_inc: *upper_inc && ub.is_some(),
                    lower: lb,
                    upper: ub,
                }
            }
        }
        WireParam::HStore(entries) => {
            if ty.name() == "hstore" {
                PgBoundParam::HStore(entries.clone())
            } else if matches!(
                *ty,
                Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN
            ) {
                PgBoundParam::Text(format_pg_hstore_text(entries))
            } else {
                return Err(WireError::UnsupportedParam);
            }
        }
    };
    Ok(item)
}

pub(crate) fn should_prepare_for_hits(prepare_threshold: Option<usize>, hits: usize) -> bool {
    match prepare_threshold {
        None => false,
        Some(k) => hits >= k,
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn parse_prepare_threshold(raw: Option<i64>) -> Result<Option<usize>, &'static str> {
    match raw {
        None => Ok(None),
        Some(n) if n >= 0 => usize::try_from(n)
            .map(Some)
            .map_err(|_| "prepare_threshold out of range"),
        Some(_) => Err("prepare_threshold must be None or a non-negative integer"),
    }
}

#[derive(Debug)]
pub(crate) enum PgUnnamedParam {
    Null,
    Bool(bool),
    Int2(i16),
    Int4(i32),
    Int8(i64),
    Float8(f64),
    UntypedText(String),
    Bytes(Vec<u8>),
    Uuid([u8; 16]),
    Numeric(Vec<u8>),
    Date(i32),
    Time(i64),
    #[cfg(feature = "python")]
    Timetz(i64, i32),
    Timestamp(i64),
    Interval(i64, i32, i32),
    Json(String),
    Jsonb(String),
    Array {
        elem_oid: u32,
        dims: Vec<usize>,
        elems: Vec<Option<Vec<u8>>>,
    },
}

impl ToSql for PgUnnamedParam {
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
            Self::Float8(v) => ToSql::to_sql(v, ty, out),
            Self::UntypedText(s) => {
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Bytes(b) => ToSql::to_sql(b, ty, out),
            Self::Uuid(raw) => {
                out.extend_from_slice(raw);
                Ok(IsNull::No)
            }
            Self::Numeric(raw) => {
                out.extend_from_slice(raw);
                Ok(IsNull::No)
            }
            Self::Date(days) => {
                out.extend_from_slice(&days.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Time(us) => {
                out.extend_from_slice(&us.to_be_bytes());
                Ok(IsNull::No)
            }
            #[cfg(feature = "python")]
            Self::Timetz(us, zone_secs) => {
                out.extend_from_slice(&us.to_be_bytes());
                out.extend_from_slice(&zone_secs.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Timestamp(us) => {
                out.extend_from_slice(&us.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Interval(us, days, months) => {
                out.extend_from_slice(&us.to_be_bytes());
                out.extend_from_slice(&days.to_be_bytes());
                out.extend_from_slice(&months.to_be_bytes());
                Ok(IsNull::No)
            }
            Self::Json(s) => {
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Jsonb(s) => {
                out.extend_from_slice(&[1u8]);
                out.extend_from_slice(s.as_bytes());
                Ok(IsNull::No)
            }
            Self::Array {
                elem_oid,
                dims,
                elems,
            } => {
                encode_pg_binary_array_nd(*elem_oid, dims, elems, out)?;
                Ok(IsNull::No)
            }
        }
    }

    fn encode_format(&self, _ty: &Type) -> Format {
        match self {
            Self::UntypedText(_) => Format::Text,
            _ => Format::Binary,
        }
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }

    to_sql_checked!();
}

pub(crate) fn encode_wire_params_unnamed(
    params: &[WireParam],
) -> Result<Vec<(PgUnnamedParam, Type)>, WireError> {
    let mut out = Vec::with_capacity(params.len());
    for p in params {
        let pair = match p {
            WireParam::Null => (PgUnnamedParam::Null, pg_type_from_hint_oid(0)),
            WireParam::Bool(b) => (PgUnnamedParam::Bool(*b), Type::BOOL),
            WireParam::PgInt4(n) => (PgUnnamedParam::Int4(*n), Type::INT4),
            WireParam::PgInt8(n) => (PgUnnamedParam::Int8(*n), Type::INT8),
            WireParam::Int(n) => {
                if let Ok(v) = i16::try_from(*n) {
                    (PgUnnamedParam::Int2(v), Type::INT2)
                } else if let Ok(v) = i32::try_from(*n) {
                    (PgUnnamedParam::Int4(v), Type::INT4)
                } else {
                    (PgUnnamedParam::Int8(*n), Type::INT8)
                }
            }
            WireParam::Float(f) => (PgUnnamedParam::Float8(*f), Type::FLOAT8),
            WireParam::Str(s) => (PgUnnamedParam::UntypedText(s.clone()), pg_type_from_hint_oid(0)),
            WireParam::Bytes(b) => (PgUnnamedParam::Bytes(b.clone()), Type::BYTEA),
            WireParam::Uuid(raw) => (PgUnnamedParam::Uuid(*raw), Type::UUID),
            WireParam::Decimal(s) => (
                PgUnnamedParam::Numeric(encode_pg_numeric_vec(s)?),
                Type::NUMERIC,
            ),
            WireParam::Date { pg_days, .. } => (PgUnnamedParam::Date(*pg_days), Type::DATE),
            WireParam::Time { micros, .. } => (PgUnnamedParam::Time(*micros), Type::TIME),
            WireParam::DateTime {
                pg_micros, aware, ..
            } => (
                PgUnnamedParam::Timestamp(*pg_micros),
                if *aware {
                    Type::TIMESTAMPTZ
                } else {
                    Type::TIMESTAMP
                },
            ),
            WireParam::Duration { days, micros } => {
                (PgUnnamedParam::Interval(*micros, *days, 0), Type::INTERVAL)
            }
            WireParam::Json(s) => (PgUnnamedParam::Json(s.clone()), Type::JSON),
            WireParam::Jsonb(s) => (PgUnnamedParam::Jsonb(s.clone()), Type::JSONB),
            WireParam::Array(items) => {
                if infer_wire_param_oid(p) == Type::INT8_ARRAY.oid() {
                    let mut elems = Vec::with_capacity(items.len());
                    for el in items {
                        match el {
                            WireParam::Null => elems.push(None),
                            WireParam::Int(n) => elems.push(Some(n.to_be_bytes().to_vec())),
                            _ => return Err(WireError::UnsupportedParam),
                        }
                    }
                    let dim_len = elems.len();
                    (
                        PgUnnamedParam::Array {
                            elem_oid: Type::INT8.oid(),
                            dims: if dim_len == 0 {
                                Vec::new()
                            } else {
                                vec![dim_len]
                            },
                            elems,
                        },
                        Type::INT8_ARRAY,
                    )
                } else {
                    let lit = format_pg_array_text_literal_wire(items)?;
                    (PgUnnamedParam::UntypedText(lit), pg_type_from_hint_oid(0))
                }
            }
            WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            } => {
                let lit = format_pg_range_text_wire(
                    *empty,
                    *lower_inc,
                    *upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )?;
                (PgUnnamedParam::UntypedText(lit), pg_type_from_hint_oid(0))
            }
            WireParam::HStore(entries) => (
                PgUnnamedParam::UntypedText(format_pg_hstore_text(entries)),
                pg_type_from_hint_oid(0),
            ),
        };
        out.push(pair);
    }
    Ok(out)
}

pub(crate) fn encode_wire_params_untyped_text(
    params: &[WireParam],
) -> Result<Vec<(PgUnnamedParam, Type)>, WireError> {
    let mut out = Vec::with_capacity(params.len());
    for p in params {
        let pair = match p {
            WireParam::Null => (PgUnnamedParam::Null, pg_type_from_hint_oid(0)),
            WireParam::Bool(b) => (
                PgUnnamedParam::UntypedText(if *b { "true" } else { "false" }.to_owned()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::PgInt4(n) => (
                PgUnnamedParam::UntypedText(n.to_string()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Int(n) | WireParam::PgInt8(n) => (
                PgUnnamedParam::UntypedText(n.to_string()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Float(f) => (
                PgUnnamedParam::UntypedText(f.to_string()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Str(s) => (PgUnnamedParam::UntypedText(s.clone()), pg_type_from_hint_oid(0)),
            WireParam::Bytes(b) => (PgUnnamedParam::Bytes(b.clone()), Type::BYTEA),
            WireParam::Uuid(raw) => (
                PgUnnamedParam::UntypedText(format_uuid_hyphenated(raw)),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Decimal(s) => (
                PgUnnamedParam::UntypedText(s.clone()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Date { iso, .. }
            | WireParam::Time { iso, .. }
            | WireParam::DateTime { iso, .. } => (
                PgUnnamedParam::UntypedText(iso.clone()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Duration { days, micros } => {
                (PgUnnamedParam::Interval(*micros, *days, 0), Type::INTERVAL)
            }
            WireParam::Json(s) | WireParam::Jsonb(s) => (
                PgUnnamedParam::UntypedText(s.clone()),
                pg_type_from_hint_oid(0),
            ),
            WireParam::Array(items) => {
                let lit = format_pg_array_text_literal_wire(items)?;
                (PgUnnamedParam::UntypedText(lit), pg_type_from_hint_oid(0))
            }
            WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            } => {
                let lit = format_pg_range_text_wire(
                    *empty,
                    *lower_inc,
                    *upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )?;
                (PgUnnamedParam::UntypedText(lit), pg_type_from_hint_oid(0))
            }
            WireParam::HStore(entries) => (
                PgUnnamedParam::UntypedText(format_pg_hstore_text(entries)),
                pg_type_from_hint_oid(0),
            ),
        };
        out.push(pair);
    }
    Ok(out)
}

pub(crate) fn pg_requires_text_input(ty: &Type) -> bool {
    if let Kind::Domain(inner) = ty.kind() {
        return pg_requires_text_input(inner);
    }
    matches!(
        *ty,
        Type::BOOL
            | Type::OID
            | Type::INET
            | Type::CIDR
            | Type::UUID
            | Type::BYTEA
            | Type::BIT
            | Type::VARBIT
            | Type::DATE
            | Type::TIME
            | Type::TIMESTAMP
            | Type::TIMESTAMPTZ
            | Type::INTERVAL
            | Type::INT2
            | Type::INT4
            | Type::INT8
            | Type::NUMERIC
            | Type::FLOAT4
            | Type::FLOAT8
    )
}

impl WireParam {
    #[cfg(any(feature = "python", test))]
    pub(crate) fn contains_nul_text(&self) -> bool {
        match self {
            Self::Str(s) => s.as_bytes().contains(&0),
            Self::Array(items) => items.iter().any(Self::contains_nul_text),
            _ => false,
        }
    }

    fn is_integer_value(&self) -> bool {
        match self {
            Self::Int(_) | Self::PgInt4(_) | Self::PgInt8(_) => true,
            Self::Decimal(text) => {
                let digits = text.strip_prefix('-').unwrap_or(text);
                !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit())
            }
            _ => false,
        }
    }

    pub(crate) fn array_text_for_binding(&self, elem_ty: &Type) -> Result<Option<String>, WireError> {
        fn needs_text(value: &WireParam, elem_ty: &Type) -> bool {
            match value {
                WireParam::Str(_) => true,
                WireParam::DateTime { aware: false, .. } => *elem_ty == Type::TIMESTAMPTZ,
                WireParam::Range { lower, upper, .. } if *elem_ty == Type::TSTZ_RANGE => {
                    [lower, upper]
                        .into_iter()
                        .flatten()
                        .any(|bound| needs_text(bound, &Type::TIMESTAMPTZ))
                }
                WireParam::Array(items) => items.iter().any(|v| needs_text(v, elem_ty)),
                _ => false,
            }
        }

        if let Self::Array(items) = self
            && (*elem_ty == Type::TSTZ_RANGE || pg_requires_text_input(elem_ty))
            && needs_text(self, elem_ty)
        {
            return format_pg_array_text_literal_wire(items).map(Some);
        }
        Ok(None)
    }

    pub(crate) fn naive_tstzrange_text(&self) -> Result<Option<String>, WireError> {
        let Self::Range {
            empty,
            lower_inc,
            upper_inc,
            lower,
            upper,
        } = self
        else {
            return Ok(None);
        };
        let lower = lower.as_deref();
        let upper = upper.as_deref();
        if [lower, upper]
            .into_iter()
            .any(|bound| matches!(bound, Some(Self::DateTime { aware: false, .. })))
        {
            return format_pg_range_text_wire(*empty, *lower_inc, *upper_inc, lower, upper)
                .map(Some);
        }
        Ok(None)
    }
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
        if let WireParam::Str(text) = p
            && pg_requires_text_input(ty)
            && !text.contains('\0')
        {
            bound.push(PgBoundParam::TextFmt(text.clone()));
        } else if *ty == Type::TSTZ_RANGE
            && let Some(text) = p.naive_tstzrange_text()?
        {
            bound.push(PgBoundParam::TextFmt(text));
        } else {
            bound.push(bind_pg_param_one(p, ty)?);
        }
    }
    Ok(bound)
}

impl SqliteToSql for WireParam {
    fn to_sql(&self) -> rusqlite::Result<SqliteToSqlOutput<'_>> {
        match self {
            Self::Null => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Null)),
            Self::Bool(b) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Integer(
                if *b { 1 } else { 0 },
            ))),
            Self::Int(n) | Self::PgInt8(n) => {
                Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Integer(*n)))
            }
            Self::PgInt4(n) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Integer(
                i64::from(*n),
            ))),
            Self::Float(f) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Real(*f))),
            Self::Str(s) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Text(
                s.as_bytes(),
            ))),
            Self::Bytes(b) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Blob(
                b.as_slice(),
            ))),
            Self::Uuid(raw) => Ok(SqliteToSqlOutput::Owned(rusqlite::types::Value::Text(
                format_uuid_hex(raw),
            ))),
            Self::Decimal(s) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Text(
                s.as_bytes(),
            ))),
            Self::Date { iso, .. } => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Text(
                iso.as_bytes(),
            ))),
            Self::Time { iso, .. } => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Text(
                iso.as_bytes(),
            ))),
            Self::DateTime { iso, .. } => Ok(SqliteToSqlOutput::Borrowed(
                SqliteValueRef::Text(iso.as_bytes()),
            )),
            Self::Duration { days, micros } => {
                let total_us = i64::from(*days)
                    .checked_mul(MICROS_PER_DAY)
                    .and_then(|d| d.checked_add(*micros))
                    .ok_or_else(|| {
                        rusqlite::Error::ToSqlConversionFailure("duration overflow".into())
                    })?;
                Ok(SqliteToSqlOutput::Owned(rusqlite::types::Value::Integer(
                    total_us,
                )))
            }
            Self::Json(s) | Self::Jsonb(s) => Ok(SqliteToSqlOutput::Borrowed(SqliteValueRef::Text(
                s.as_bytes(),
            ))),
            Self::Array(_) | Self::Range { .. } | Self::HStore(_) => {
                Err(rusqlite::Error::ToSqlConversionFailure(
                    "postgres-only parameter is not supported on SQLite".into(),
                ))
            }
        }
    }
}

struct SqliteBitAgg {
    op: u8,
}

impl SqliteAggregate<Option<i64>, SqliteValue> for SqliteBitAgg {
    fn init(&self, _ctx: &mut SqliteFuncContext<'_>) -> rusqlite::Result<Option<i64>> {
        Ok(None)
    }

    fn step(
        &self,
        ctx: &mut SqliteFuncContext<'_>,
        acc: &mut Option<i64>,
    ) -> rusqlite::Result<()> {
        let val = match ctx.get_raw(0) {
            SqliteValueRef::Null => return Ok(()),
            SqliteValueRef::Integer(v) => v,
            SqliteValueRef::Real(f) => f as i64,
            SqliteValueRef::Text(b) => std::str::from_utf8(b)
                .ok()
                .and_then(|s| s.trim().parse::<i64>().ok())
                .ok_or_else(|| {
                    rusqlite::Error::UserFunctionError("invalid integer for bit aggregate".into())
                })?,
            SqliteValueRef::Blob(_) => {
                return Err(rusqlite::Error::UserFunctionError(
                    "invalid blob for bit aggregate".into(),
                ));
            }
        };
        *acc = Some(match *acc {
            None => val,
            Some(cur) => match self.op {
                0 => cur & val,
                1 => cur | val,
                _ => cur ^ val,
            },
        });
        Ok(())
    }

    fn finalize(
        &self,
        _ctx: &mut SqliteFuncContext<'_>,
        acc: Option<Option<i64>>,
    ) -> rusqlite::Result<SqliteValue> {
        Ok(match acc.flatten() {
            Some(v) => SqliteValue::Integer(v),
            None => SqliteValue::Null,
        })
    }
}

fn fill_random_uuid_bytes(buf: &mut [u8; 16]) {
    #[cfg(unix)]
    {
        use std::io::Read as _;
        if let Ok(mut f) = std::fs::File::open("/dev/urandom")
            && f.read_exact(buf).is_ok()
        {
            return;
        }
    }
    use std::collections::hash_map::RandomState;
    use std::hash::{BuildHasher as _, Hasher as _};
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(1);
    let c = COUNTER.fetch_add(1, Ordering::Relaxed);
    let now_ns = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0u128, |d| d.as_nanos());
    let mut h1 = RandomState::new().build_hasher();
    h1.write_u64(c);
    h1.write_u128(now_ns);
    let a = h1.finish();
    let mut h2 = RandomState::new().build_hasher();
    h2.write_u64(a ^ c.rotate_left(17));
    h2.write_u128(now_ns.rotate_right(13));
    let b = h2.finish();
    buf[..8].copy_from_slice(&a.to_le_bytes());
    buf[8..].copy_from_slice(&b.to_le_bytes());
}

fn format_uuid_hex_lower(bytes: &[u8; 16]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(32);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn generate_sqlite_uuidv4_hex() -> String {
    let mut bytes = [0u8; 16];
    fill_random_uuid_bytes(&mut bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    format_uuid_hex_lower(&bytes)
}

static UUIDV7_STATE: LazyLock<Mutex<(u64, u16)>> = LazyLock::new(|| Mutex::new((0, 0)));

fn generate_sqlite_uuidv7_hex() -> String {
    let mut bytes = [0u8; 16];
    fill_random_uuid_bytes(&mut bytes);
    let now_ms = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0u64, |d| d.as_millis() as u64)
        & 0x0000_ffff_ffff_ffff;
    let rand_seq = (((bytes[6] as u16) << 8) | (bytes[7] as u16)) & 0x0fff;
    let (ts_ms, seq) = {
        let mut guard = UUIDV7_STATE.lock().unwrap_or_else(|e| e.into_inner());
        let (last_ms, last_seq) = *guard;
        if now_ms > last_ms {
            *guard = (now_ms, rand_seq);
            (now_ms, rand_seq)
        } else if last_seq < 0x0fff {
            let next_seq = last_seq + 1;
            *guard = (last_ms, next_seq);
            (last_ms, next_seq)
        } else {
            let next_ms = (last_ms + 1) & 0x0000_ffff_ffff_ffff;
            *guard = (next_ms, 0);
            (next_ms, 0)
        }
    };
    bytes[0] = ((ts_ms >> 40) & 0xff) as u8;
    bytes[1] = ((ts_ms >> 32) & 0xff) as u8;
    bytes[2] = ((ts_ms >> 24) & 0xff) as u8;
    bytes[3] = ((ts_ms >> 16) & 0xff) as u8;
    bytes[4] = ((ts_ms >> 8) & 0xff) as u8;
    bytes[5] = (ts_ms & 0xff) as u8;
    bytes[6] = 0x70 | ((seq >> 8) as u8 & 0x0f);
    bytes[7] = (seq & 0xff) as u8;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    format_uuid_hex_lower(&bytes)
}

pub(crate) fn register_native_sqlite_dj61_functions(
    conn: &SqliteConnection,
) -> rusqlite::Result<()> {
    conn.create_scalar_function("UUIDV4", 0, FunctionFlags::SQLITE_UTF8, |_ctx| {
        Ok(generate_sqlite_uuidv4_hex())
    })?;
    conn.create_scalar_function("UUIDV7", 0, FunctionFlags::SQLITE_UTF8, |_ctx| {
        Ok(generate_sqlite_uuidv7_hex())
    })?;
    conn.create_aggregate_function(
        "BIT_AND",
        1,
        FunctionFlags::SQLITE_UTF8,
        SqliteBitAgg { op: 0 },
    )?;
    conn.create_aggregate_function(
        "BIT_OR",
        1,
        FunctionFlags::SQLITE_UTF8,
        SqliteBitAgg { op: 1 },
    )?;
    conn.create_aggregate_function(
        "BIT_XOR",
        1,
        FunctionFlags::SQLITE_UTF8,
        SqliteBitAgg { op: 2 },
    )?;
    Ok(())
}

pub(crate) fn open_sqlite(
    path: impl AsRef<std::path::Path>,
    flags: OpenFlags,
) -> rusqlite::Result<SqliteConnection> {
    #[cfg(feature = "sqlite-extension")]
    crate::sqlite_runtime::initialize();
    SqliteConnection::open_with_flags(path, flags)
}

pub(crate) fn sqlite_needs_converter(stmt: &rusqlite::Statement<'_>, coercions: &[u8]) -> bool {
    fn needs_converter(name: &str, coercion: Option<u8>) -> bool {
        let uppercase;
        let name = if name.is_ascii() {
            name
        } else {
            uppercase = name.to_uppercase();
            &uppercase
        };
        if name.eq_ignore_ascii_case("timestamp") {
            return true;
        }
        let Some(coercion) = coercion else {
            return false;
        };
        (coercion != COERCE_BOOL && name.eq_ignore_ascii_case("bool"))
            || (coercion != COERCE_DATE && name.eq_ignore_ascii_case("date"))
            || (coercion != COERCE_TIME && name.eq_ignore_ascii_case("time"))
            || (!matches!(coercion, COERCE_DATETIME_NAIVE | COERCE_DATETIME_UTC)
                && name.eq_ignore_ascii_case("datetime"))
    }

    stmt.columns().iter().enumerate().any(|(index, column)| {
        let coercion = coercions.get(index).copied();
        column
            .decl_type()
            .and_then(|kind| kind.split([' ', '(']).next())
            .is_some_and(|kind| needs_converter(kind, coercion))
            || column
                .name()
                .split_once('[')
                .and_then(|(_, tag)| tag.split_once(']'))
                .is_some_and(|(tag, _)| {
                    let name = tag.rsplit('[').next().unwrap_or_default();
                    needs_converter(name, coercion.map(|_| COERCE_NONE))
                })
    })
}

pub(crate) fn sqlite_recompiled_converter(
    stmt: &rusqlite::Statement<'_>,
    coercions: &[u8],
) -> bool {
    stmt.reset_status(rusqlite::StatementStatus::RePrepare) != 0
        && sqlite_needs_converter(stmt, coercions)
}

pub(crate) fn read_sqlite_statement<T>(
    stmt: &mut rusqlite::Statement<'_>,
    coercions: &[u8],
    checked: bool,
    read: impl FnOnce(&mut rusqlite::Statement<'_>) -> Result<T, WireError>,
) -> Result<T, WireError> {
    if !stmt.readonly() || (!checked && sqlite_needs_converter(stmt, coercions)) {
        return Err(WireError::UnsupportedColumnType);
    }
    let value = read(stmt)?;
    if sqlite_recompiled_converter(stmt, coercions) {
        return Err(WireError::UnsupportedColumnType);
    }
    Ok(value)
}

struct SqliteConnEntry {
    conn: SqliteConnection,
    sql_cache: HashMap<String, (String, usize)>,
}

impl SqliteConnEntry {
    fn open(path: &str) -> Result<Self, WireError> {
        let rw_flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let conn = match open_sqlite(path, rw_flags) {
            Ok(c) => c,
            Err(_) => {
                let ro_flags =
                    OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
                open_sqlite(path, ro_flags)
                    .map_err(|e| WireError::ConnectionFailed(e.to_string()))?
            }
        };
        conn.busy_timeout(Duration::from_millis(5000))
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        conn.execute_batch("PRAGMA query_only = ON;")
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        register_native_sqlite_dj61_functions(&conn)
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

type PgCachedStmtVariant = (Vec<u32>, PgStatement, usize);
type PgStmtMap = HashMap<String, Vec<PgCachedStmtVariant>>;

struct PgConnEntry {
    client: Client,
    stmts: PgStmtMap,
    total_stmts: usize,
    prepare_threshold: Option<usize>,
    hit_counts: HashMap<(String, Vec<u32>), usize>,
}

impl PgConnEntry {
    fn connect(dsn: &str, prepare_threshold: Option<usize>) -> Result<Self, WireError> {
        let (dsn, timezone) = crate::pg_tls::split_pool_dsn(dsn)
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        let mut client =
            connect_sync_postgres(&dsn).map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        client
            .query_typed(
                "SELECT set_config('TimeZone', $1, false)",
                &[(&timezone, postgres::types::Type::TEXT)],
            )
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        Ok(Self {
            client,
            stmts: HashMap::new(),
            total_stmts: 0,
            prepare_threshold,
            hit_counts: HashMap::new(),
        })
    }

    fn has_cached(&self, django_sql: &str, param_oids: &[u32]) -> bool {
        self.stmts
            .get(django_sql)
            .is_some_and(|variants| variants.iter().any(|(oids, _, _)| oids.as_slice() == param_oids))
    }

    fn should_prepare(&self, django_sql: &str, param_oids: &[u32]) -> bool {
        if self.has_cached(django_sql, param_oids) {
            return true;
        }
        let hits = self
            .hit_counts
            .get(&(django_sql.to_owned(), param_oids.to_vec()))
            .copied()
            .unwrap_or(0);
        should_prepare_for_hits(self.prepare_threshold, hits)
    }

    fn record_hit(&mut self, django_sql: &str, param_oids: &[u32]) {
        if self.prepare_threshold.is_none() {
            return;
        }
        if self.hit_counts.len() >= MAX_CACHED_STMTS {
            self.hit_counts.clear();
        }
        let key = (django_sql.to_owned(), param_oids.to_vec());
        let counter = self.hit_counts.entry(key).or_insert(0);
        *counter = counter.saturating_add(1);
    }

    fn query_wire(
        &mut self,
        django_sql: &str,
        params: &[WireParam],
        param_oids: &[u32],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        if !self.should_prepare(django_sql, param_oids) {
            let rows = Self::query_unnamed(&mut self.client, django_sql, params)?;
            self.record_hit(django_sql, param_oids);
            return Ok(rows);
        }
        let (_, stmt, expected_params) = Self::get_or_prepare(
            &mut self.client,
            &mut self.stmts,
            &mut self.total_stmts,
            django_sql,
            param_oids,
        )?;
        if *expected_params != params.len() {
            return Err(WireError::ParamCountMismatch.into());
        }
        let bound = bind_pg_params(params, stmt.params())?;
        let param_refs: Vec<&(dyn ToSql + Sync)> =
            bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
        self.client
            .query(stmt, &param_refs)
            .map_err(PgWireQueryErr::Pg)
    }

    fn query_unnamed(
        client: &mut Client,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != params.len() {
            return Err(WireError::ParamCountMismatch.into());
        }
        if params.is_empty() {
            return client.query_typed(&pg_sql, &[]).map_err(PgWireQueryErr::Pg);
        }
        let encoded = encode_wire_params_unnamed(params)?;
        let typed_refs: Vec<(&(dyn ToSql + Sync), Type)> = encoded
            .iter()
            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
            .collect();
        match client.query_typed(&pg_sql, &typed_refs) {
            Ok(rows) => Ok(rows),
            Err(e) if can_retry_pg_text_equality(&e, &pg_sql, &infer_wire_param_oids(params)) => {
                let fallback = encode_wire_params_untyped_text(params)?;
                let fb_refs: Vec<(&(dyn ToSql + Sync), Type)> = fallback
                    .iter()
                    .map(|(p, _)| (p as &(dyn ToSql + Sync), Type::TEXT))
                    .collect();
                client
                    .query_typed(&pg_sql, &fb_refs)
                    .map_err(PgWireQueryErr::Pg)
            }
            Err(e) => Err(PgWireQueryErr::Pg(e)),
        }
    }

    fn get_or_prepare<'a>(
        client: &mut Client,
        stmts: &'a mut PgStmtMap,
        total_stmts: &mut usize,
        django_sql: &str,
        param_oids: &[u32],
    ) -> Result<&'a PgCachedStmtVariant, PgWireQueryErr> {
        let hit_idx = stmts
            .get(django_sql)
            .and_then(|variants| variants.iter().position(|(oids, _, _)| oids.as_slice() == param_oids));
        if let Some(idx) = hit_idx {
            return Ok(&stmts.get(django_sql).expect("present")[idx]);
        }
        if *total_stmts >= MAX_CACHED_STMTS {
            stmts.clear();
            *total_stmts = 0;
        }
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != param_oids.len() {
            return Err(WireError::ParamCountMismatch.into());
        }
        let prep_types = build_pg_prepare_types(param_oids);
        let stmt = if prep_types.is_empty() {
            client.prepare(&pg_sql)
        } else {
            match client.prepare_typed(&pg_sql, &prep_types) {
                Ok(s) => Ok(s),
                Err(e) if can_retry_pg_text_equality(&e, &pg_sql, param_oids) => {
                    client.prepare_typed(&pg_sql, &vec![Type::TEXT; count]).or(Err(e))
                }
                Err(e) => Err(e),
            }
        }
        .map_err(PgWireQueryErr::Pg)?;
        #[cfg(feature = "python")]
        if stmt
            .columns()
            .iter()
            .any(|col| !crate::wire_v2::pg_type_has_native_binary_decoder(col.type_()))
        {
            return Err(WireError::UnsupportedColumnType.into());
        }
        let variants = stmts.entry(django_sql.to_owned()).or_default();
        variants.push((param_oids.to_vec(), stmt, count));
        *total_stmts += 1;
        Ok(variants.last().expect("inserted"))
    }
}

pub struct WireConnectionPool {
    owner_pid: u32,
    sqlite: HashMap<String, SqliteConnEntry>,
    postgres: HashMap<(String, Option<usize>), PgConnEntry>,
}

impl Default for WireConnectionPool {
    fn default() -> Self {
        Self {
            owner_pid: std::process::id(),
            sqlite: HashMap::new(),
            postgres: HashMap::new(),
        }
    }
}

impl WireConnectionPool {
    pub fn ensure_current_pid(&mut self) {
        let pid = std::process::id();
        if self.owner_pid != pid {
            let old_sqlite = std::mem::take(&mut self.sqlite);
            let old_postgres = std::mem::take(&mut self.postgres);
            std::mem::forget(old_sqlite);
            std::mem::forget(old_postgres);
            self.owner_pid = pid;
        }
    }

    pub fn reset_after_fork(&mut self) {
        let pid = std::process::id();
        if self.owner_pid != pid {
            let old_sqlite = std::mem::take(&mut self.sqlite);
            let old_postgres = std::mem::take(&mut self.postgres);
            std::mem::forget(old_sqlite);
            std::mem::forget(old_postgres);
            self.owner_pid = pid;
        } else {
            self.close_all();
        }
    }

    pub fn close_all(&mut self) {
        self.ensure_current_pid();
        self.sqlite.clear();
        self.postgres.clear();
    }

    pub fn with_sqlite_rows<T, F>(
        &mut self,
        path: &str,
        django_sql: &str,
        params: &[WireParam],
        f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        self.read_sqlite(path, django_sql, params, &[], f)
    }

    fn read_sqlite<T, F>(
        &mut self,
        path: &str,
        django_sql: &str,
        params: &[WireParam],
        coercions: &[u8],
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
                read_sqlite_statement(&mut stmt, coercions, false, |stmt| {
                    let mut rows = stmt
                        .query(params_from_iter(params.iter()))
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                    f(&mut rows)
                })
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
        self.query_postgres_rows_with_threshold(dsn, Some(0), django_sql, params)
    }

    pub fn query_postgres_rows_with_threshold(
        &mut self,
        dsn: &str,
        prepare_threshold: Option<usize>,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, WireError> {
        self.query_postgres_rows_detailed(dsn, prepare_threshold, django_sql, params)
            .map_err(|err| match err {
                PgWireQueryErr::Pg(err) => WireError::QueryFailed(err.to_string()),
                PgWireQueryErr::Fallback(err) => err,
            })
    }

    fn query_postgres_rows_detailed(
        &mut self,
        dsn: &str,
        prepare_threshold: Option<usize>,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        let pool_key = (dsn.to_owned(), prepare_threshold);
        if self
            .postgres
            .get(&pool_key)
            .is_none_or(|entry| entry.client.is_closed())
        {
            let entry = PgConnEntry::connect(dsn, prepare_threshold)?;
            self.postgres.insert(pool_key.clone(), entry);
        }
        let entry = self.postgres.get_mut(&pool_key).expect("inserted");
        let param_oids = infer_wire_param_oids(params);
        let mut result = entry.query_wire(django_sql, params, &param_oids);
        if matches!(&result, Err(PgWireQueryErr::Pg(e)) if is_pg_stale_plan_err(e))
            && entry.has_cached(django_sql, &param_oids)
        {
            if let Some(variants) = entry.stmts.remove(django_sql) {
                entry.total_stmts -= variants.len();
            }
            result = entry.query_wire(django_sql, params, &param_oids);
        }
        if matches!(&result, Err(PgWireQueryErr::Pg(e)) if is_pg_fatal_or_transport_err(e)) {
            self.postgres.remove(&pool_key);
        }
        result
    }
}

static WIRE_POOL: LazyLock<Mutex<WireConnectionPool>> =
    LazyLock::new(|| Mutex::new(WireConnectionPool::default()));

#[cfg(feature = "python")]
pub(crate) fn lock_wire_pool() -> Option<std::sync::MutexGuard<'static, WireConnectionPool>> {
    let mut pool = WIRE_POOL.lock().ok()?;
    pool.ensure_current_pid();
    Some(pool)
}

pub fn close_all_wire_connections() {
    if let Ok(mut pool) = WIRE_POOL.lock() {
        pool.close_all();
    }
}

pub fn reset_wire_pool_after_fork() {
    if let Ok(mut pool) = WIRE_POOL.lock() {
        pool.reset_after_fork();
    }
}

#[cfg(feature = "python")]
pub mod py_wire {
    use std::ffi::c_char;
    use std::marker::PhantomData;

    use pyo3::exceptions::PyValueError;
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::sync::PyOnceLock;
    use pyo3::types::{
        PyBool, PyByteArray, PyBytes, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess,
        PyDict, PyFloat, PyInt, PyList, PySequence, PyString, PyTime, PyTimeAccess, PyTuple,
        PyTzInfo,
    };

    use super::{
        close_all_wire_connections, days_from_civil, decimal_quantize_places,
        decode_pg_binary_array_nd, decode_pg_binary_hstore, decode_pg_binary_range,
        decode_pg_binary_tsvector, format_pg_inet, format_uuid_hex, format_uuid_hyphenated,
        is_valid_ymd, parse_iso_date, parse_iso_datetime, parse_iso_time, parse_prepare_threshold,
        parse_uuid_bytes, pg_days_to_ymd, pg_interval_to_dsu, pg_micros_to_ymdhmsu,
        rewrite_django_sql, ymdhmsu_to_pg_micros, PgAnyPresent, PgNumeric, PgRawBytes, WireDialect,
        widen_pg_float4, WireError, WireParam, COERCE_ARRAY, COERCE_BOOL, COERCE_BYTES, COERCE_COUNT, COERCE_DATE,
        COERCE_DATETIME_NAIVE, COERCE_DATETIME_UTC, COERCE_DECIMAL, COERCE_DECIMAL_Q_MAX_PLACES,
        COERCE_DURATION, COERCE_FLOAT, COERCE_HSTORE, COERCE_INT, COERCE_JSON, COERCE_JSON_KEY,
        COERCE_NONE, COERCE_RANGE, COERCE_RANGE_NAIVE, COERCE_STR, COERCE_TIME, COERCE_TRUNC_DATE,
        COERCE_UUID,
        MICROS_PER_DAY, PG_EPOCH_UNIX_DAYS, lock_wire_pool,
    };
    use postgres::types::FromSql;
    use postgres::types::Type as PgType;
    use postgres::Row as PgRow;
    use rusqlite::types::ValueRef as SqliteValueRef;
    use rusqlite::Row as SqliteRow;

    fn direct_pg_rows(
        py: Python<'_>,
        mut pool: std::sync::MutexGuard<'_, super::WireConnectionPool>,
        dsn: &str,
        prepare_threshold: Option<usize>,
        sql: &str,
        params: &[WireParam],
    ) -> PyResult<Option<Vec<PgRow>>> {
        let result = pool.query_postgres_rows_detailed(dsn, prepare_threshold, sql, params);
        drop(pool);
        crate::wire_v2::pooled_pg_result(py, result)
    }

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
        pub(crate) fn from_bound<'py, T>(obj: Bound<'py, T>) -> Self {
            Self(obj.into_ptr())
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

    struct SqliteDecHelpers {
        decimal_cls: Py<PyAny>,
        from_int: Py<PyAny>,
        from_float: Py<PyAny>,
        quant_ctx: Py<PyAny>,
        quant_exps: Vec<Py<PyAny>>,
        quantize_attr: Py<PyString>,
    }

    pub(crate) struct WireCommonKeys {
        pub(crate) state: Py<PyString>,
        pub(crate) db: Py<PyString>,
        pub(crate) adding: Py<PyString>,
        pub(crate) fields_cache: Py<PyString>,
        pub(crate) dunder_new: Py<PyString>,
    }

    static CACHED_COMMON_KEYS: PyOnceLock<WireCommonKeys> = PyOnceLock::new();

    #[inline]
    pub(crate) fn get_wire_common_keys(py: Python<'_>) -> &'static WireCommonKeys {
        CACHED_COMMON_KEYS.get_or_init(py, || WireCommonKeys {
            state: PyString::intern(py, "_state").unbind(),
            db: PyString::intern(py, "db").unbind(),
            adding: PyString::intern(py, "adding").unbind(),
            fields_cache: PyString::intern(py, "fields_cache").unbind(),
            dunder_new: PyString::intern(py, "__new__").unbind(),
        })
    }

    static CACHED_UUID_CLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static CACHED_DECIMAL_CLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static PG_INTEGER_CLASSES: PyOnceLock<[(Py<PyAny>, PgType); 4]> = PyOnceLock::new();
    static CACHED_SQLITE_DEC_HELPERS: PyOnceLock<SqliteDecHelpers> = PyOnceLock::new();
    static CACHED_JSON_LOADS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static CACHED_JSON_DECODE_ERROR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static CACHED_JSON_DUMPS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    static CACHED_UTC_TZ: PyOnceLock<Py<PyTzInfo>> = PyOnceLock::new();
    static CACHED_TIMEDELTA_CLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

    #[inline]
    fn get_cached_timedelta_cls<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_TIMEDELTA_CLS
            .get_or_try_init(py, || {
                py.import("datetime")
                    .and_then(|m| m.getattr("timedelta"))
                    .map(|c| c.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    #[inline]
    pub(crate) fn get_cached_uuid_cls<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_UUID_CLS
            .get_or_try_init(py, || {
                py.import("uuid")
                    .and_then(|m| m.getattr("UUID"))
                    .map(|c| c.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    #[inline]
    pub(crate) fn get_cached_decimal_cls<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_DECIMAL_CLS
            .get_or_try_init(py, || {
                py.import("decimal")
                    .and_then(|m| m.getattr("Decimal"))
                    .map(|c| c.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    #[inline]
    fn get_cached_sqlite_dec_helpers(py: Python<'_>) -> Result<&'static SqliteDecHelpers, WireError> {
        CACHED_SQLITE_DEC_HELPERS
            .get_or_try_init(py, || -> PyResult<SqliteDecHelpers> {
                let dec_mod = py.import("decimal")?;
                let ctx_cls = dec_mod.getattr("Context")?;
                let dec_cls = dec_mod.getattr("Decimal")?;
                let ctx15 = ctx_cls.call1((15,))?;
                let from_float = ctx15.getattr("create_decimal_from_float")?;
                let from_int = if py.import("django")?.getattr("VERSION")?.ge((6, 1))? {
                    dec_cls.clone()
                } else {
                    from_float.clone()
                };
                let ctx38 = ctx_cls.call1((38,))?;
                let one = dec_cls.call1((1,))?;
                let mut exps = Vec::with_capacity((COERCE_DECIMAL_Q_MAX_PLACES as usize) + 1);
                for dp in 0..=COERCE_DECIMAL_Q_MAX_PLACES {
                    let q = one.call_method1("scaleb", (-(dp as i32),))?;
                    exps.push(q.unbind());
                }
                let quantize_attr = PyString::intern(py, "quantize").unbind();
                Ok(SqliteDecHelpers {
                    decimal_cls: dec_cls.unbind(),
                    from_int: from_int.unbind(),
                    from_float: from_float.unbind(),
                    quant_ctx: ctx38.unbind(),
                    quant_exps: exps,
                    quantize_attr,
                })
            })
            .map_err(|_| WireError::CoercionFailed)
    }

    #[inline]
    fn get_cached_json_loads<'py>(py: Python<'py>) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_JSON_LOADS
            .get_or_try_init(py, || {
                py.import("json")
                    .and_then(|m| m.getattr("loads"))
                    .map(|f| f.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    #[inline]
    fn get_cached_json_decode_error<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_JSON_DECODE_ERROR
            .get_or_try_init(py, || {
                py.import("json")
                    .and_then(|m| m.getattr("JSONDecodeError"))
                    .map(|c| c.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    #[inline]
    pub(crate) fn get_cached_json_dumps<'py>(py: Python<'py>) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_JSON_DUMPS
            .get_or_try_init(py, || {
                py.import("json")
                    .and_then(|m| m.getattr("dumps"))
                    .map(|f| f.unbind())
            })
            .map_err(|_| WireError::UnsupportedParam)?;
        Ok(obj.bind(py))
    }

    static CACHED_PG_RANGE_CLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

    #[inline]
    pub(crate) fn get_cached_pg_range_cls<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyAny>, WireError> {
        let obj = CACHED_PG_RANGE_CLS
            .get_or_try_init(py, || {
                py.import("psycopg.types.range")
                    .and_then(|m| m.getattr("Range"))
                    .or_else(|_| {
                        py.import("django.db.backends.postgresql.psycopg_any")
                            .and_then(|m| m.getattr("Range"))
                    })
                    .map(|c| c.unbind())
            })
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    unsafe fn build_nested_py_list<'py>(
        py: Python<'py>,
        dims: &[usize],
        items: &mut std::vec::IntoIter<OwnedPyPtr>,
    ) -> Result<OwnedPyPtr, WireError> {
        if dims.is_empty() {
            return unsafe {
                OwnedPyPtr::from_new(py, ffi::PyList_New(0)).map_err(|_| WireError::CoercionFailed)
            };
        }
        let len = dims[0];
        let list = unsafe {
            OwnedPyPtr::from_new(py, ffi::PyList_New(len as isize))
                .map_err(|_| WireError::CoercionFailed)?
        };
        if dims.len() == 1 {
            for i in 0..len {
                let item = items.next().ok_or(WireError::CoercionFailed)?;
                unsafe {
                    ffi::PyList_SET_ITEM(list.as_ptr(), i as isize, item.into_raw());
                }
            }
        } else {
            for i in 0..len {
                let sub = unsafe { build_nested_py_list(py, &dims[1..], items)? };
                unsafe {
                    ffi::PyList_SET_ITEM(list.as_ptr(), i as isize, sub.into_raw());
                }
            }
        }
        Ok(list)
    }

    #[inline]
    pub(crate) fn get_cached_utc_tz<'py>(
        py: Python<'py>,
    ) -> Result<&'py Bound<'py, PyTzInfo>, WireError> {
        let obj = CACHED_UTC_TZ
            .get_or_try_init(py, || PyTzInfo::utc(py).map(|tz| tz.to_owned().unbind()))
            .map_err(|_| WireError::CoercionFailed)?;
        Ok(obj.bind(py))
    }

    pub(crate) struct WirePyCache<'py> {
        _marker: PhantomData<&'py ()>,
    }

    impl<'py> WirePyCache<'py> {
        #[inline]
        pub(crate) fn new(_py: Python<'py>) -> PyResult<Self> {
            Ok(Self {
                _marker: PhantomData,
            })
        }

        #[inline]
        pub(crate) fn py_true_ptr(&self) -> *mut ffi::PyObject {
            unsafe { ffi::Py_True() }
        }

        #[inline]
        pub(crate) fn py_false_ptr(&self) -> *mut ffi::PyObject {
            unsafe { ffi::Py_False() }
        }

        #[inline]
        pub(crate) fn py_none_ptr(&self) -> *mut ffi::PyObject {
            unsafe { ffi::Py_None() }
        }

        #[inline]
        fn uuid_from_bytes(
            &mut self,
            py: Python<'py>,
            raw: &[u8; 16],
        ) -> Result<OwnedPyPtr, WireError> {
            let py_bytes = PyBytes::new(py, raw);
            let none = py.None();
            let uuid_cls = get_cached_uuid_cls(py)?;
            let obj = uuid_cls
                .call1((none, py_bytes))
                .map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(obj))
        }

        #[inline]
        fn decimal_from_str(
            &mut self,
            py: Python<'py>,
            s: &str,
            quant_dp: Option<u8>,
        ) -> Result<OwnedPyPtr, WireError> {
            let dec_obj = if let Some(dp) = quant_dp {
                let helpers = get_cached_sqlite_dec_helpers(py)?;
                let raw = helpers
                    .decimal_cls
                    .bind(py)
                    .call1((s,))
                    .map_err(|_| WireError::CoercionFailed)?;
                let exp = helpers.quant_exps[dp as usize].bind(py);
                let ctx = helpers.quant_ctx.bind(py);
                raw.call_method1(helpers.quantize_attr.bind(py), (exp, py.None(), ctx))
                    .map_err(|_| WireError::CoercionFailed)?
            } else {
                let dec_cls = get_cached_decimal_cls(py)?;
                dec_cls.call1((s,)).map_err(|_| WireError::CoercionFailed)?
            };
            Ok(OwnedPyPtr::from_bound(dec_obj))
        }

        #[inline]
        fn decimal_from_int(
            &mut self,
            py: Python<'py>,
            n: i64,
            quant_dp: Option<u8>,
        ) -> Result<OwnedPyPtr, WireError> {
            let helpers = get_cached_sqlite_dec_helpers(py)?;
            let dec = helpers
                .from_int
                .bind(py)
                .call1((n,))
                .map_err(|_| WireError::CoercionFailed)?;
            if let Some(dp) = quant_dp {
                let exp = helpers.quant_exps[dp as usize].bind(py);
                let ctx = helpers.quant_ctx.bind(py);
                let q = dec
                    .call_method1(helpers.quantize_attr.bind(py), (exp, py.None(), ctx))
                    .map_err(|_| WireError::CoercionFailed)?;
                Ok(OwnedPyPtr::from_bound(q))
            } else {
                Ok(OwnedPyPtr::from_bound(dec))
            }
        }

        #[inline]
        fn decimal_from_float(
            &mut self,
            py: Python<'py>,
            f: f64,
            quant_dp: Option<u8>,
        ) -> Result<OwnedPyPtr, WireError> {
            let helpers = get_cached_sqlite_dec_helpers(py)?;
            let dec = helpers
                .from_float
                .bind(py)
                .call1((f,))
                .map_err(|_| WireError::CoercionFailed)?;
            if let Some(dp) = quant_dp {
                let exp = helpers.quant_exps[dp as usize].bind(py);
                let ctx = helpers.quant_ctx.bind(py);
                let q = dec
                    .call_method1(helpers.quantize_attr.bind(py), (exp, py.None(), ctx))
                    .map_err(|_| WireError::CoercionFailed)?;
                Ok(OwnedPyPtr::from_bound(q))
            } else {
                Ok(OwnedPyPtr::from_bound(dec))
            }
        }

        #[inline]
        fn json_loads_str(&mut self, py: Python<'py>, s: &str) -> Result<OwnedPyPtr, WireError> {
            let loads = get_cached_json_loads(py)?;
            let obj = loads
                .call1((s,))
                .map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(obj))
        }

        #[inline]
        fn json_loads_str_or_raw(
            &mut self,
            py: Python<'py>,
            s: &str,
        ) -> Result<OwnedPyPtr, WireError> {
            let loads = get_cached_json_loads(py)?;
            match loads.call1((s,)) {
                Ok(obj) => Ok(OwnedPyPtr::from_bound(obj)),
                Err(err) => {
                    let decode_err_cls = get_cached_json_decode_error(py)?;
                    if err.is_instance(py, decode_err_cls) {
                        unsafe { py_str_from_rust(py, s) }
                    } else {
                        Err(WireError::CoercionFailed)
                    }
                }
            }
        }

        #[inline]
        fn date_from_ymd(
            &mut self,
            py: Python<'py>,
            year: i32,
            month: u8,
            day: u8,
        ) -> Result<OwnedPyPtr, WireError> {
            let d = PyDate::new(py, year, month, day).map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(d))
        }

        #[inline]
        fn time_from_hmsu(
            &mut self,
            py: Python<'py>,
            hour: u8,
            minute: u8,
            second: u8,
            microsecond: u32,
        ) -> Result<OwnedPyPtr, WireError> {
            let t = PyTime::new(py, hour, minute, second, microsecond, None)
                .map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(t))
        }

        #[inline]
        #[allow(clippy::too_many_arguments)]
        fn datetime_from_parts(
            &mut self,
            py: Python<'py>,
            year: i32,
            month: u8,
            day: u8,
            hour: u8,
            minute: u8,
            second: u8,
            microsecond: u32,
            utc: bool,
        ) -> Result<OwnedPyPtr, WireError> {
            let dt = if utc {
                let tz = get_cached_utc_tz(py)?;
                PyDateTime::new(py, year, month, day, hour, minute, second, microsecond, Some(tz))
                    .map_err(|_| WireError::CoercionFailed)?
            } else {
                PyDateTime::new(py, year, month, day, hour, minute, second, microsecond, None)
                    .map_err(|_| WireError::CoercionFailed)?
            };
            Ok(OwnedPyPtr::from_bound(dt))
        }

        #[inline]
        fn timedelta_from_parts(
            &mut self,
            py: Python<'py>,
            days: i32,
            micros: i64,
            months: i32,
        ) -> Result<OwnedPyPtr, WireError> {
            let (d, s, u) =
                pg_interval_to_dsu(days, micros, months).ok_or(WireError::CoercionFailed)?;
            let td = PyDelta::new(py, d, s, u, false).map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(td))
        }

        #[inline]
        fn timedelta_from_float(
            &mut self,
            py: Python<'py>,
            micros: f64,
        ) -> Result<OwnedPyPtr, WireError> {
            if !micros.is_finite() {
                return Err(WireError::CoercionFailed);
            }
            let td_cls = get_cached_timedelta_cls(py)?;
            let obj = td_cls
                .call1((0i64, 0i64, micros))
                .map_err(|_| WireError::CoercionFailed)?;
            Ok(OwnedPyPtr::from_bound(obj))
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
    unsafe fn coerce_int_to_py<'py>(
        py: Python<'py>,
        n: i64,
        dialect: WireDialect,
        coercion: u8,
        cache: &mut WirePyCache<'py>,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_INT | COERCE_COUNT | COERCE_JSON_KEY => {
                    OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if n != 0 {
                    cache.py_true_ptr()
                } else {
                    cache.py_false_ptr()
                })),
                COERCE_FLOAT => OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(n as f64))
                    .map_err(|_| WireError::CoercionFailed),
                COERCE_STR => py_str_from_rust(py, &n.to_string()),
                COERCE_DECIMAL if dialect == WireDialect::Postgres => {
                    let decimal = get_cached_decimal_cls(py)?
                        .call1((n,))
                        .map_err(|_| WireError::CoercionFailed)?;
                    Ok(OwnedPyPtr::from_bound(decimal))
                }
                COERCE_DECIMAL => cache.decimal_from_int(py, n, None),
                COERCE_DURATION => cache.timedelta_from_parts(py, 0, n, 0),
                tag if decimal_quantize_places(tag).is_some() => {
                    cache.decimal_from_int(py, n, decimal_quantize_places(tag))
                }
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_float_to_py<'py>(
        py: Python<'py>,
        f: f64,
        dialect: WireDialect,
        coercion: u8,
        cache: &mut WirePyCache<'py>,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_FLOAT | COERCE_JSON_KEY => {
                    OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f))
                        .map_err(|_| WireError::CoercionFailed)
                }
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if f != 0.0 {
                    cache.py_true_ptr()
                } else {
                    cache.py_false_ptr()
                })),
                COERCE_INT | COERCE_COUNT => OwnedPyPtr::from_new(py, ffi::PyLong_FromDouble(f))
                    .map_err(|_| WireError::CoercionFailed),
                COERCE_STR => py_float_to_str(py, f),
                COERCE_DECIMAL if dialect == WireDialect::Postgres => {
                    let decimal = get_cached_decimal_cls(py)?
                        .call1((f,))
                        .map_err(|_| WireError::CoercionFailed)?;
                    Ok(OwnedPyPtr::from_bound(decimal))
                }
                COERCE_DECIMAL => cache.decimal_from_float(py, f, None),
                COERCE_DURATION => cache.timedelta_from_float(py, f),
                tag if decimal_quantize_places(tag).is_some() => {
                    cache.decimal_from_float(py, f, decimal_quantize_places(tag))
                }
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_str_to_py<'py>(
        py: Python<'py>,
        s: &str,
        coercion: u8,
        cache: &mut WirePyCache<'py>,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_STR => py_str_from_rust(py, s),
                COERCE_BOOL => Ok(OwnedPyPtr::incref(if !s.is_empty() {
                    cache.py_true_ptr()
                } else {
                    cache.py_false_ptr()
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
                COERCE_UUID => {
                    let raw = parse_uuid_bytes(s).ok_or(WireError::CoercionFailed)?;
                    cache.uuid_from_bytes(py, &raw)
                }
                COERCE_DATE => {
                    if let Some((y, m, d)) = parse_iso_date(s) {
                        cache.date_from_ymd(py, y, m, d)
                    } else if let Some(dt) = parse_iso_datetime(s) {
                        cache.date_from_ymd(py, dt.year, dt.month, dt.day)
                    } else {
                        Err(WireError::CoercionFailed)
                    }
                }
                COERCE_TIME => {
                    let (h, m, sec, us) = parse_iso_time(s).ok_or(WireError::CoercionFailed)?;
                    cache.time_from_hmsu(py, h, m, sec, us)
                }
                COERCE_DATETIME_NAIVE => {
                    if let Some(dt) = parse_iso_datetime(s) {
                        if dt.offset_secs.is_some() {
                            return Err(WireError::CoercionFailed);
                        }
                        cache.datetime_from_parts(
                            py,
                            dt.year,
                            dt.month,
                            dt.day,
                            dt.hour,
                            dt.minute,
                            dt.second,
                            dt.microsecond,
                            false,
                        )
                    } else if let Some((y, m, d)) = parse_iso_date(s) {
                        cache.datetime_from_parts(py, y, m, d, 0, 0, 0, 0, false)
                    } else {
                        Err(WireError::CoercionFailed)
                    }
                }
                COERCE_DATETIME_UTC => {
                    if let Some(dt) = parse_iso_datetime(s) {
                        if !matches!(dt.offset_secs, None | Some(0)) {
                            return Err(WireError::CoercionFailed);
                        }
                        cache.datetime_from_parts(
                            py,
                            dt.year,
                            dt.month,
                            dt.day,
                            dt.hour,
                            dt.minute,
                            dt.second,
                            dt.microsecond,
                            true,
                        )
                    } else if let Some((y, m, d)) = parse_iso_date(s) {
                        cache.datetime_from_parts(py, y, m, d, 0, 0, 0, 0, true)
                    } else {
                        Err(WireError::CoercionFailed)
                    }
                }
                COERCE_DECIMAL => cache.decimal_from_str(py, s, None),
                tag if decimal_quantize_places(tag).is_some() => {
                    cache.decimal_from_str(py, s, decimal_quantize_places(tag))
                }
                COERCE_JSON => cache.json_loads_str(py, s),
                COERCE_JSON_KEY => cache.json_loads_str_or_raw(py, s),
                _ => Err(WireError::CoercionFailed),
            }
        }
    }

    #[inline]
    unsafe fn coerce_bool_to_py<'py>(
        py: Python<'py>,
        b: bool,
        coercion: u8,
        cache: &mut WirePyCache<'py>,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            match coercion {
                COERCE_NONE | COERCE_BOOL | COERCE_JSON_KEY => Ok(OwnedPyPtr::incref(if b {
                    cache.py_true_ptr()
                } else {
                    cache.py_false_ptr()
                })),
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
    unsafe fn coerce_null_to_py<'py>(
        py: Python<'py>,
        coercion: u8,
        cache: &WirePyCache<'py>,
    ) -> Result<OwnedPyPtr, WireError> {
        unsafe {
            if coercion == COERCE_COUNT {
                OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(0))
                    .map_err(|_| WireError::CoercionFailed)
            } else {
                Ok(OwnedPyPtr::incref(cache.py_none_ptr()))
            }
        }
    }

    pub(crate) trait WireRow {
        fn is_null_at(&self, idx: usize) -> Result<bool, WireError>;
        unsafe fn decode_cell<'py>(
            &self,
            py: Python<'py>,
            idx: usize,
            coercion: u8,
            cache: &mut WirePyCache<'py>,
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
        unsafe fn decode_cell<'py>(
            &self,
            py: Python<'py>,
            idx: usize,
            coercion: u8,
            cache: &mut WirePyCache<'py>,
        ) -> Result<OwnedPyPtr, WireError> {
            let vref = self
                .get_ref(idx)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
            let coercion = if coercion == COERCE_BOOL
                && !matches!(vref, SqliteValueRef::Null | SqliteValueRef::Integer(0 | 1))
            {
                let declared_bool = self.as_ref().columns()[idx]
                    .decl_type()
                    .and_then(|kind| kind.split([' ', '(']).next())
                    .is_some_and(|kind| kind.eq_ignore_ascii_case("bool"));
                if declared_bool {
                    let truth = match vref {
                        SqliteValueRef::Blob(bytes) | SqliteValueRef::Text(bytes) => {
                            if bytes.is_empty() {
                                return unsafe { coerce_null_to_py(py, coercion, cache) };
                            }
                            bytes == b"1"
                        }
                        _ => false,
                    };
                    return unsafe { coerce_bool_to_py(py, truth, coercion, cache) };
                }
                match vref {
                    SqliteValueRef::Real(0.0 | 1.0) => COERCE_BOOL,
                    SqliteValueRef::Blob(_) => COERCE_BYTES,
                    _ => COERCE_NONE,
                }
            } else {
                coercion
            };
            unsafe {
                match vref {
                    SqliteValueRef::Null => coerce_null_to_py(py, coercion, cache),
                    SqliteValueRef::Integer(n) => coerce_int_to_py(py, n, WireDialect::Sqlite, coercion, cache),
                    SqliteValueRef::Real(f) => coerce_float_to_py(py, f, WireDialect::Sqlite, coercion, cache),
                    SqliteValueRef::Text(bytes) if matches!(coercion, COERCE_NONE | COERCE_STR) => {
                        PyString::from_bytes(py, bytes)
                            .map(OwnedPyPtr::from_bound)
                            .map_err(|err| {
                                if err.is_instance_of::<pyo3::exceptions::PyUnicodeDecodeError>(py) {
                                    WireError::UnsupportedColumnType
                                } else {
                                    WireError::CoercionFailed
                                }
                            })
                    }
                    SqliteValueRef::Text(bytes) => {
                        let s = std::str::from_utf8(bytes)
                            .map_err(|_| WireError::UnsupportedColumnType)?;
                        if coercion == COERCE_DATE && parse_iso_datetime(s).is_some() {
                            return coerce_null_to_py(py, coercion, cache);
                        }
                        coerce_str_to_py(py, s, coercion, cache)
                    }
                    SqliteValueRef::Blob(bytes) => match coercion {
                        COERCE_NONE | COERCE_BYTES => {
                            Ok(OwnedPyPtr::from_bound(PyBytes::new(py, bytes)))
                        }
                        _ => Err(WireError::UnsupportedColumnType),
                    },
                }
            }
        }
    }

    impl WireRow for PgRow {
        #[inline]
        fn is_null_at(&self, idx: usize) -> Result<bool, WireError> {
            if idx >= self.columns().len() {
                return Err(WireError::UnsupportedColumnType);
            }
            Ok(self
                .try_get::<_, Option<PgAnyPresent>>(idx)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?
                .is_none())
        }

        #[inline]
        unsafe fn decode_cell<'py>(
            &self,
            py: Python<'py>,
            idx: usize,
            coercion: u8,
            cache: &mut WirePyCache<'py>,
        ) -> Result<OwnedPyPtr, WireError> {
            let col = self
                .columns()
                .get(idx)
                .ok_or(WireError::UnsupportedColumnType)?;
            let coercion = match coercion {
                super::COERCE_PG_CURSOR if *col.type_() == PgType::JSONB => COERCE_STR,
                super::COERCE_PG_CURSOR => COERCE_NONE,
                tag => tag,
            };
            unsafe {
                match *col.type_() {
                    PgType::BOOL => match self
                        .try_get::<_, Option<bool>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(b) => coerce_bool_to_py(py, b, coercion, cache),
                    },
                    PgType::INT2 => match self
                        .try_get::<_, Option<i16>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(n) => coerce_int_to_py(py, n as i64, WireDialect::Postgres, coercion, cache),
                    },
                    PgType::INT4 => match self
                        .try_get::<_, Option<i32>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(n) => coerce_int_to_py(py, n as i64, WireDialect::Postgres, coercion, cache),
                    },
                    PgType::INT8 => match self
                        .try_get::<_, Option<i64>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(n) => coerce_int_to_py(py, n, WireDialect::Postgres, coercion, cache),
                    },
                    PgType::OID => match self
                        .try_get::<_, Option<u32>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(n) => coerce_int_to_py(py, i64::from(n), WireDialect::Postgres, coercion, cache),
                    },
                    PgType::FLOAT4 => match self
                        .try_get::<_, Option<f32>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(f) => {
                            coerce_float_to_py(py, widen_pg_float4(f), WireDialect::Postgres, coercion, cache)
                        }
                    },
                    PgType::FLOAT8 => match self
                        .try_get::<_, Option<f64>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(f) => coerce_float_to_py(py, f, WireDialect::Postgres, coercion, cache),
                    },
                    PgType::TEXT
                    | PgType::VARCHAR
                    | PgType::BPCHAR
                    | PgType::NAME
                    | PgType::UNKNOWN => match self
                        .try_get::<_, Option<&str>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(s) => coerce_str_to_py(py, s, coercion, cache),
                    },
                    PgType::NUMERIC => match self
                        .try_get::<_, Option<PgNumeric>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(num) => match coercion {
                            COERCE_NONE | COERCE_DECIMAL => {
                                let s = if num.is_nan() {
                                    "NaN".to_string()
                                } else if num.is_pos_inf() {
                                    "Infinity".to_string()
                                } else if num.is_neg_inf() {
                                    "-Infinity".to_string()
                                } else {
                                    num.to_decimal_string().ok_or(WireError::CoercionFailed)?
                                };
                                cache.decimal_from_str(py, &s, None)
                            }
                            tag if decimal_quantize_places(tag).is_some() => {
                                let s = num.to_decimal_string().ok_or(WireError::CoercionFailed)?;
                                cache.decimal_from_str(py, &s, None)
                            }
                            COERCE_FLOAT => {
                                let f = num.to_f64().ok_or(WireError::CoercionFailed)?;
                                OwnedPyPtr::from_new(py, ffi::PyFloat_FromDouble(f))
                                    .map_err(|_| WireError::CoercionFailed)
                            }
                            COERCE_INT | COERCE_COUNT => {
                                if let Some(n) = num.to_i64_trunc() {
                                    return OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                                        .map_err(|_| WireError::CoercionFailed);
                                }
                                let s = num.to_decimal_string().ok_or(WireError::CoercionFailed)?;
                                let dec = cache.decimal_from_str(py, &s, None)?;
                                OwnedPyPtr::from_new(py, ffi::PyNumber_Long(dec.as_ptr()))
                                    .map_err(|_| WireError::CoercionFailed)
                            }
                            COERCE_STR => {
                                let s = num
                                    .to_decimal_string()
                                    .ok_or(WireError::CoercionFailed)?;
                                py_str_from_rust(py, &s)
                            }
                            COERCE_BOOL => Ok(OwnedPyPtr::incref(if !num.is_zero() {
                                cache.py_true_ptr()
                            } else {
                                cache.py_false_ptr()
                            })),
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                    },
                    PgType::UUID => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => {
                            let arr: [u8; 16] = raw
                                .0
                                .try_into()
                                .map_err(|_| WireError::CoercionFailed)?;
                            match coercion {
                                COERCE_NONE | COERCE_UUID => cache.uuid_from_bytes(py, &arr),
                                COERCE_STR => {
                                    py_str_from_rust(py, &format_uuid_hyphenated(&arr))
                                }
                                _ => Err(WireError::UnsupportedColumnType),
                            }
                        }
                    },
                    PgType::DATE => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) if raw.0.len() == 4 => match coercion {
                            COERCE_NONE
                            | COERCE_DATE
                            | COERCE_DATETIME_NAIVE
                            | COERCE_DATETIME_UTC => {
                                let days =
                                    i32::from_be_bytes([raw.0[0], raw.0[1], raw.0[2], raw.0[3]]);
                                let (y, m, d) =
                                    pg_days_to_ymd(days).ok_or(WireError::CoercionFailed)?;
                                cache.date_from_ymd(py, y, m, d)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                        Some(_) => Err(WireError::CoercionFailed),
                    },
                    PgType::TIME => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) if raw.0.len() == 8 => match coercion {
                            COERCE_NONE | COERCE_TIME => {
                                let us = i64::from_be_bytes(
                                    raw.0.try_into().map_err(|_| WireError::CoercionFailed)?,
                                );
                                if !(0..MICROS_PER_DAY).contains(&us) {
                                    return Err(WireError::CoercionFailed);
                                }
                                let total_secs = (us / 1_000_000) as u64;
                                let micro = (us % 1_000_000) as u32;
                                let h = (total_secs / 3600) as u8;
                                let m = ((total_secs % 3600) / 60) as u8;
                                let s = (total_secs % 60) as u8;
                                cache.time_from_hmsu(py, h, m, s, micro)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                        Some(_) => Err(WireError::CoercionFailed),
                    },
                    PgType::TIMESTAMP | PgType::TIMESTAMPTZ if coercion == COERCE_TRUNC_DATE => {
                        let raw = self
                            .try_get::<_, Option<PgRawBytes>>(idx)
                            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                        let Some(raw) = raw else {
                            return coerce_null_to_py(py, coercion, cache);
                        };
                        let us = i64::from_be_bytes(
                            raw.0.try_into().map_err(|_| WireError::CoercionFailed)?,
                        );
                        let (y, m, d, ..) =
                            pg_micros_to_ymdhmsu(us).ok_or(WireError::CoercionFailed)?;
                        cache.date_from_ymd(py, y, m, d)
                    }
                    PgType::TIMESTAMP => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) if raw.0.len() == 8 => match coercion {
                            COERCE_NONE
                            | COERCE_DATE
                            | COERCE_DATETIME_NAIVE
                            | COERCE_DATETIME_UTC => {
                                let us = i64::from_be_bytes(
                                    raw.0.try_into().map_err(|_| WireError::CoercionFailed)?,
                                );
                                let (y, m, d, h, min, sec, micro) =
                                    pg_micros_to_ymdhmsu(us).ok_or(WireError::CoercionFailed)?;
                                cache.datetime_from_parts(py, y, m, d, h, min, sec, micro, false)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                        Some(_) => Err(WireError::CoercionFailed),
                    },
                    PgType::TIMESTAMPTZ => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) if raw.0.len() == 8 => match coercion {
                            COERCE_DATETIME_UTC => {
                                let us = i64::from_be_bytes(
                                    raw.0.try_into().map_err(|_| WireError::CoercionFailed)?,
                                );
                                let (y, m, d, h, min, sec, micro) =
                                    pg_micros_to_ymdhmsu(us).ok_or(WireError::CoercionFailed)?;
                                cache.datetime_from_parts(py, y, m, d, h, min, sec, micro, true)
                            }
                            COERCE_DATETIME_NAIVE => {
                                let us = i64::from_be_bytes(
                                    raw.0.try_into().map_err(|_| WireError::CoercionFailed)?,
                                );
                                let (y, m, d, h, min, sec, micro) =
                                    pg_micros_to_ymdhmsu(us).ok_or(WireError::CoercionFailed)?;
                                cache.datetime_from_parts(py, y, m, d, h, min, sec, micro, false)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                        Some(_) => Err(WireError::CoercionFailed),
                    },
                    PgType::JSON => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => match coercion {
                            COERCE_NONE | COERCE_JSON | COERCE_JSON_KEY => {
                                let s = std::str::from_utf8(&raw.0)
                                    .map_err(|_| WireError::CoercionFailed)?;
                                cache.json_loads_str(py, s)
                            }
                            COERCE_STR => {
                                let s = std::str::from_utf8(&raw.0)
                                    .map_err(|_| WireError::CoercionFailed)?;
                                py_str_from_rust(py, s)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                    },
                    PgType::JSONB => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => match coercion {
                            COERCE_NONE | COERCE_JSON | COERCE_JSON_KEY => {
                                let payload = raw
                                    .0
                                    .strip_prefix(&[1u8])
                                    .ok_or(WireError::CoercionFailed)?;
                                let s = std::str::from_utf8(payload)
                                    .map_err(|_| WireError::CoercionFailed)?;
                                cache.json_loads_str(py, s)
                            }
                            COERCE_STR => {
                                let payload = raw
                                    .0
                                    .strip_prefix(&[1u8])
                                    .ok_or(WireError::CoercionFailed)?;
                                let s = std::str::from_utf8(payload)
                                    .map_err(|_| WireError::CoercionFailed)?;
                                py_str_from_rust(py, s)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                    },
                    PgType::BYTEA => match self
                        .try_get::<_, Option<&[u8]>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(bytes) => match coercion {
                            COERCE_NONE | COERCE_BYTES => {
                                Ok(OwnedPyPtr::from_bound(PyBytes::new(py, bytes)))
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                    },
                    PgType::INET | PgType::CIDR => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => {
                            let s = format_pg_inet(&raw.0).ok_or(WireError::CoercionFailed)?;
                            coerce_str_to_py(py, &s, coercion, cache)
                        }
                    },
                    PgType::INTERVAL => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) if raw.0.len() == 16 => match coercion {
                            COERCE_DURATION | COERCE_NONE => {
                                let us = i64::from_be_bytes(
                                    raw.0[0..8].try_into().map_err(|_| WireError::CoercionFailed)?,
                                );
                                let days = i32::from_be_bytes(
                                    raw.0[8..12]
                                        .try_into()
                                        .map_err(|_| WireError::CoercionFailed)?,
                                );
                                let months = i32::from_be_bytes(
                                    raw.0[12..16]
                                        .try_into()
                                        .map_err(|_| WireError::CoercionFailed)?,
                                );
                                cache.timedelta_from_parts(py, days, us, months)
                            }
                            _ => Err(WireError::UnsupportedColumnType),
                        },
                        Some(_) => Err(WireError::CoercionFailed),
                    },
                    PgType::INT2_ARRAY
                    | PgType::INT4_ARRAY
                    | PgType::INT8_ARRAY
                    | PgType::TEXT_ARRAY
                    | PgType::VARCHAR_ARRAY
                    | PgType::BPCHAR_ARRAY
                    | PgType::NAME_ARRAY
                    | PgType::BOOL_ARRAY
                    | PgType::FLOAT4_ARRAY
                    | PgType::FLOAT8_ARRAY
                    | PgType::UUID_ARRAY
                    | PgType::JSON_ARRAY
                    | PgType::JSONB_ARRAY
                    | PgType::NUMERIC_ARRAY
                    | PgType::DATE_ARRAY
                    | PgType::TIME_ARRAY
                    | PgType::TIMESTAMP_ARRAY
                    | PgType::TIMESTAMPTZ_ARRAY => {
                        if coercion != COERCE_ARRAY && coercion != COERCE_NONE {
                            return Err(WireError::UnsupportedColumnType);
                        }
                        match self
                            .try_get::<_, Option<PgRawBytes>>(idx)
                            .map_err(|e| WireError::QueryFailed(e.to_string()))?
                        {
                            None => coerce_null_to_py(py, coercion, cache),
                            Some(raw) => {
                                let (_, dims, elems) = decode_pg_binary_array_nd(&raw.0)
                                    .ok_or(WireError::UnsupportedColumnType)?;
                                let mut items = Vec::with_capacity(elems.len());
                                for el in elems {
                                    let py_el = match el {
                                        None => OwnedPyPtr::incref(cache.py_none_ptr()),
                                        Some(bytes) => match *col.type_() {
                                            PgType::INT2_ARRAY => {
                                                let arr: [u8; 2] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let n = i16::from_be_bytes(arr);
                                                OwnedPyPtr::from_new(
                                                    py,
                                                    ffi::PyLong_FromLongLong(i64::from(n)),
                                                )
                                                .map_err(|_| WireError::CoercionFailed)?
                                            }
                                            PgType::INT4_ARRAY => {
                                                let arr: [u8; 4] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let n = i32::from_be_bytes(arr);
                                                OwnedPyPtr::from_new(
                                                    py,
                                                    ffi::PyLong_FromLongLong(i64::from(n)),
                                                )
                                                .map_err(|_| WireError::CoercionFailed)?
                                            }
                                            PgType::INT8_ARRAY => {
                                                let arr: [u8; 8] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let n = i64::from_be_bytes(arr);
                                                OwnedPyPtr::from_new(
                                                    py,
                                                    ffi::PyLong_FromLongLong(n),
                                                )
                                                .map_err(|_| WireError::CoercionFailed)?
                                            }
                                            PgType::TEXT_ARRAY
                                            | PgType::VARCHAR_ARRAY
                                            | PgType::BPCHAR_ARRAY
                                            | PgType::NAME_ARRAY => {
                                                let s = std::str::from_utf8(bytes)
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                py_str_from_rust(py, s)?
                                            }
                                            PgType::BOOL_ARRAY => {
                                                if bytes.len() != 1 {
                                                    return Err(WireError::CoercionFailed);
                                                }
                                                OwnedPyPtr::incref(if bytes[0] != 0 {
                                                    cache.py_true_ptr()
                                                } else {
                                                    cache.py_false_ptr()
                                                })
                                            }
                                            PgType::FLOAT4_ARRAY => {
                                                let arr: [u8; 4] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let f = f32::from_be_bytes(arr);
                                                OwnedPyPtr::from_new(
                                                    py,
                                                    ffi::PyFloat_FromDouble(widen_pg_float4(f)),
                                                )
                                                .map_err(|_| WireError::CoercionFailed)?
                                            }
                                            PgType::FLOAT8_ARRAY => {
                                                let arr: [u8; 8] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let f = f64::from_be_bytes(arr);
                                                OwnedPyPtr::from_new(
                                                    py,
                                                    ffi::PyFloat_FromDouble(f),
                                                )
                                                .map_err(|_| WireError::CoercionFailed)?
                                            }
                                            PgType::UUID_ARRAY => {
                                                let arr: [u8; 16] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                cache.uuid_from_bytes(py, &arr)?
                                            }
                                            PgType::JSON_ARRAY => {
                                                let s = std::str::from_utf8(bytes)
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                if coercion == COERCE_NONE {
                                                    py_str_from_rust(py, s)?
                                                } else {
                                                    cache.json_loads_str(py, s)?
                                                }
                                            }
                                            PgType::JSONB_ARRAY => {
                                                let payload = bytes
                                                    .strip_prefix(&[1u8])
                                                    .ok_or(WireError::CoercionFailed)?;
                                                let s = std::str::from_utf8(payload)
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                if coercion == COERCE_NONE {
                                                    py_str_from_rust(py, s)?
                                                } else {
                                                    cache.json_loads_str(py, s)?
                                                }
                                            }
                                            PgType::NUMERIC_ARRAY => {
                                                let num =
                                                    PgNumeric::from_sql(&PgType::NUMERIC, bytes)
                                                        .map_err(|_| WireError::CoercionFailed)?;
                                                let s = if num.is_nan() {
                                                    "NaN".to_owned()
                                                } else if num.is_pos_inf() {
                                                    "Infinity".to_owned()
                                                } else if num.is_neg_inf() {
                                                    "-Infinity".to_owned()
                                                } else {
                                                    num.to_decimal_string()
                                                        .ok_or(WireError::CoercionFailed)?
                                                };
                                                cache.decimal_from_str(py, &s, None)?
                                            }
                                            PgType::DATE_ARRAY => {
                                                let arr: [u8; 4] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let days = i32::from_be_bytes(arr);
                                                let (y, m, d) = pg_days_to_ymd(days)
                                                    .ok_or(WireError::CoercionFailed)?;
                                                cache.date_from_ymd(py, y, m, d)?
                                            }
                                            PgType::TIME_ARRAY => {
                                                let arr: [u8; 8] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let us = i64::from_be_bytes(arr);
                                                if !(0..MICROS_PER_DAY).contains(&us) {
                                                    return Err(WireError::CoercionFailed);
                                                }
                                                let total_secs = (us / 1_000_000) as u64;
                                                let micro = (us % 1_000_000) as u32;
                                                cache.time_from_hmsu(
                                                    py,
                                                    (total_secs / 3600) as u8,
                                                    ((total_secs % 3600) / 60) as u8,
                                                    (total_secs % 60) as u8,
                                                    micro,
                                                )?
                                            }
                                            PgType::TIMESTAMP_ARRAY | PgType::TIMESTAMPTZ_ARRAY => {
                                                let arr: [u8; 8] = bytes
                                                    .try_into()
                                                    .map_err(|_| WireError::CoercionFailed)?;
                                                let us = i64::from_be_bytes(arr);
                                                let (y, m, d, h, min, s, micro) =
                                                    pg_micros_to_ymdhmsu(us)
                                                        .ok_or(WireError::CoercionFailed)?;
                                                let utc = *col.type_() == PgType::TIMESTAMPTZ_ARRAY;
                                                cache.datetime_from_parts(
                                                    py, y, m, d, h, min, s, micro, utc,
                                                )?
                                            }
                                            _ => return Err(WireError::UnsupportedColumnType),
                                        },
                                    };
                                    items.push(py_el);
                                }
                                let mut iter = items.into_iter();
                                build_nested_py_list(py, &dims, &mut iter)
                            }
                        }
                    }
                    PgType::INT4_RANGE
                    | PgType::INT8_RANGE
                    | PgType::NUM_RANGE
                    | PgType::DATE_RANGE
                    | PgType::TS_RANGE
                    | PgType::TSTZ_RANGE => {
                        if !matches!(
                            coercion,
                            COERCE_RANGE | COERCE_RANGE_NAIVE | COERCE_NONE
                        ) {
                            return Err(WireError::UnsupportedColumnType);
                        }
                        match self
                            .try_get::<_, Option<PgRawBytes>>(idx)
                            .map_err(|e| WireError::QueryFailed(e.to_string()))?
                        {
                            None => coerce_null_to_py(py, coercion, cache),
                            Some(raw) => {
                                let (empty, lb_inc, ub_inc, lb_bytes, ub_bytes) =
                                    decode_pg_binary_range(&raw.0)
                                        .ok_or(WireError::CoercionFailed)?;
                                let range_cls = get_cached_pg_range_cls(py)?;
                                if empty {
                                    let kwargs = PyDict::new(py);
                                    kwargs
                                        .set_item("empty", true)
                                        .map_err(|_| WireError::CoercionFailed)?;
                                    let obj = range_cls
                                        .call((), Some(&kwargs))
                                        .map_err(|_| WireError::CoercionFailed)?;
                                    return Ok(OwnedPyPtr::from_bound(obj));
                                }
                                let decode_bound = |opt: Option<&[u8]>,
                                                    cache: &mut WirePyCache<'py>|
                                 -> Result<Bound<'py, PyAny>, WireError> {
                                    let Some(bytes) = opt else {
                                        return Ok(py.None().into_bound(py));
                                    };
                                    let ptr = match *col.type_() {
                                        PgType::INT4_RANGE => {
                                            let arr: [u8; 4] = bytes
                                                .try_into()
                                                .map_err(|_| WireError::CoercionFailed)?;
                                            let n = i32::from_be_bytes(arr);
                                            OwnedPyPtr::from_new(
                                                py,
                                                ffi::PyLong_FromLongLong(i64::from(n)),
                                            )
                                            .map_err(|_| WireError::CoercionFailed)?
                                        }
                                        PgType::INT8_RANGE => {
                                            let arr: [u8; 8] = bytes
                                                .try_into()
                                                .map_err(|_| WireError::CoercionFailed)?;
                                            let n = i64::from_be_bytes(arr);
                                            OwnedPyPtr::from_new(py, ffi::PyLong_FromLongLong(n))
                                                .map_err(|_| WireError::CoercionFailed)?
                                        }
                                        PgType::NUM_RANGE => {
                                            let num = PgNumeric::from_sql(&PgType::NUMERIC, bytes)
                                                .map_err(|_| WireError::CoercionFailed)?;
                                            let s = if num.is_nan() {
                                                "NaN".to_owned()
                                            } else if num.is_pos_inf() {
                                                "Infinity".to_owned()
                                            } else if num.is_neg_inf() {
                                                "-Infinity".to_owned()
                                            } else {
                                                num.to_decimal_string()
                                                    .ok_or(WireError::CoercionFailed)?
                                            };
                                            cache.decimal_from_str(py, &s, None)?
                                        }
                                        PgType::DATE_RANGE => {
                                            let arr: [u8; 4] = bytes
                                                .try_into()
                                                .map_err(|_| WireError::CoercionFailed)?;
                                            let days = i32::from_be_bytes(arr);
                                            let (y, m, d) = pg_days_to_ymd(days)
                                                .ok_or(WireError::CoercionFailed)?;
                                            cache.date_from_ymd(py, y, m, d)?
                                        }
                                        PgType::TS_RANGE | PgType::TSTZ_RANGE => {
                                            let arr: [u8; 8] = bytes
                                                .try_into()
                                                .map_err(|_| WireError::CoercionFailed)?;
                                            let us = i64::from_be_bytes(arr);
                                            let (y, m, d, h, min, s, micro) =
                                                pg_micros_to_ymdhmsu(us)
                                                    .ok_or(WireError::CoercionFailed)?;
                                            let utc = *col.type_() == PgType::TSTZ_RANGE
                                                && coercion != COERCE_RANGE_NAIVE;
                                            cache.datetime_from_parts(
                                                py, y, m, d, h, min, s, micro, utc,
                                            )?
                                        }
                                        _ => return Err(WireError::UnsupportedColumnType),
                                    };
                                    Ok(Bound::from_owned_ptr(py, ptr.into_raw()))
                                };
                                let lb_obj = decode_bound(lb_bytes, cache)?;
                                let ub_obj = decode_bound(ub_bytes, cache)?;
                                let bounds = match (lb_inc, ub_inc) {
                                    (true, true) => "[]",
                                    (true, false) => "[)",
                                    (false, true) => "(]",
                                    (false, false) => "()",
                                };
                                let obj = range_cls
                                    .call1((lb_obj, ub_obj, bounds))
                                    .map_err(|_| WireError::CoercionFailed)?;
                                Ok(OwnedPyPtr::from_bound(obj))
                            }
                        }
                    }
                    PgType::TS_VECTOR => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => {
                            let s = decode_pg_binary_tsvector(&raw.0)
                                .ok_or(WireError::CoercionFailed)?;
                            coerce_str_to_py(py, &s, coercion, cache)
                        }
                    },
                    _ if col.type_().name() == "hstore" => {
                        if coercion != COERCE_HSTORE && coercion != COERCE_NONE {
                            return Err(WireError::UnsupportedColumnType);
                        }
                        match self
                            .try_get::<_, Option<PgRawBytes>>(idx)
                            .map_err(|e| WireError::QueryFailed(e.to_string()))?
                        {
                            None => coerce_null_to_py(py, coercion, cache),
                            Some(raw) => {
                                let pairs = decode_pg_binary_hstore(&raw.0)
                                    .ok_or(WireError::CoercionFailed)?;
                                let dict = PyDict::new(py);
                                for (k, v) in pairs {
                                    match v {
                                        None => dict
                                            .set_item(k, py.None())
                                            .map_err(|_| WireError::CoercionFailed)?,
                                        Some(vs) => dict
                                            .set_item(k, vs)
                                            .map_err(|_| WireError::CoercionFailed)?,
                                    }
                                }
                                Ok(OwnedPyPtr::from_bound(dict))
                            }
                        }
                    }
                    _ if matches!(col.type_().kind(), postgres::types::Kind::Enum(_)) => match self
                        .try_get::<_, Option<PgRawBytes>>(idx)
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        None => coerce_null_to_py(py, coercion, cache),
                        Some(raw) => {
                            let s = std::str::from_utf8(&raw.0)
                                .map_err(|_| WireError::CoercionFailed)?;
                            coerce_str_to_py(py, s, coercion, cache)
                        }
                    },
                    _ => Err(WireError::UnsupportedColumnType),
                }
            }
        }
    }

    fn extract_bytes_like(item: &Bound<'_, PyAny>) -> Result<Vec<u8>, WireError> {
        if item.is_instance_of::<PyBytes>() || item.is_instance_of::<PyByteArray>() {
            return item
                .extract::<Vec<u8>>()
                .map_err(|_| WireError::UnsupportedParam);
        }
        let type_name = item
            .get_type()
            .name()
            .map_err(|_| WireError::UnsupportedParam)?;
        if type_name == "memoryview" {
            return item
                .call_method0("tobytes")
                .and_then(|b| b.extract::<Vec<u8>>())
                .map_err(|_| WireError::UnsupportedParam);
        }
        Err(WireError::UnsupportedParam)
    }

    pub(crate) fn pg_integer_type(item: &Bound<'_, PyAny>) -> Option<PgType> {
        if item.is_exact_instance_of::<PyInt>() {
            return None;
        }
        let py = item.py();
        let classes = PG_INTEGER_CLASSES
            .get_or_try_init(py, || -> PyResult<_> {
                let numeric = py.import("psycopg.types.numeric")?;
                Ok([
                    (numeric.getattr("Int4")?.unbind(), PgType::INT4),
                    (numeric.getattr("Int8")?.unbind(), PgType::INT8),
                    (numeric.getattr("Int2")?.unbind(), PgType::INT2),
                    (numeric.getattr("IntNumeric")?.unbind(), PgType::NUMERIC),
                ])
            })
            .ok()?;
        let ty = item.get_type();
        classes.iter().find_map(|(cls, pg_type)| {
            ty.is(cls.bind(py)).then(|| pg_type.clone())
        })
    }

    #[derive(Debug)]
    pub(crate) enum ParamError {
        Unsupported,
        Json(PyErr),
    }

    impl From<WireError> for ParamError {
        fn from(_: WireError) -> Self {
            Self::Unsupported
        }
    }

    pub(crate) fn extract_wire_param_item(
        py: Python<'_>,
        item: &Bound<'_, PyAny>,
        allow_array: bool,
    ) -> Result<WireParam, ParamError> {
        extract_wire_param_item_depth(py, item, if allow_array { 8 } else { 0 }, false)
    }

    fn extract_wire_param_item_depth(
        py: Python<'_>,
        item: &Bound<'_, PyAny>,
        array_depth_remaining: u8,
        allow_nonfinite: bool,
    ) -> Result<WireParam, ParamError> {
        if item.is_none() {
            Ok(WireParam::Null)
        } else if item.is_instance_of::<PyBool>() {
            let b = item
                .extract::<bool>()
                .map_err(|_| WireError::UnsupportedParam)?;
            Ok(WireParam::Bool(b))
        } else if item.is_instance_of::<PyInt>() {
            if array_depth_remaining > 0 && let Some(ty) = pg_integer_type(item) {
                return match ty {
                    PgType::INT2 => item.extract::<i16>().map(|n| WireParam::Int(n.into())),
                    PgType::INT4 => item.extract::<i32>().map(WireParam::PgInt4),
                    PgType::INT8 => item.extract::<i64>().map(WireParam::PgInt8),
                    PgType::NUMERIC => item.str().and_then(|s| s.extract()).map(WireParam::Decimal),
                    _ => return Err(ParamError::Unsupported),
                }
                .map_err(|_| ParamError::Unsupported);
            }
            if let Ok(n) = item.extract::<i64>() {
                Ok(WireParam::Int(n))
            } else {
                let s: String = item
                    .str()
                    .and_then(|v| v.extract())
                    .map_err(|_| WireError::UnsupportedParam)?;
                Ok(WireParam::Decimal(s))
            }
        } else if item.is_instance_of::<PyFloat>() {
            let f = item
                .extract::<f64>()
                .map_err(|_| WireError::UnsupportedParam)?;
            if !allow_nonfinite && !f.is_finite() {
                return Err(ParamError::Unsupported);
            }
            Ok(WireParam::Float(f))
        } else if item.is_instance_of::<PyString>() {
            let s = item
                .extract::<String>()
                .map_err(|_| WireError::UnsupportedParam)?;
            Ok(WireParam::Str(s))
        } else if item.is_instance_of::<PyBytes>() || item.is_instance_of::<PyByteArray>() {
            let b = item
                .extract::<Vec<u8>>()
                .map_err(|_| WireError::UnsupportedParam)?;
            Ok(WireParam::Bytes(b))
        } else if array_depth_remaining > 0
            && (item.is_instance_of::<PyList>() || item.is_instance_of::<PyTuple>())
        {
            let seq = item
                .cast::<PySequence>()
                .map_err(|_| WireError::UnsupportedParam)?;
            let len = seq.len().map_err(|_| WireError::UnsupportedParam)?;
            let mut elems = Vec::with_capacity(len);
            for i in 0..len {
                let el = seq.get_item(i).map_err(|_| WireError::UnsupportedParam)?;
                elems.push(extract_wire_param_item_depth(
                    py,
                    &el,
                    array_depth_remaining - 1,
                    allow_nonfinite,
                )?);
            }
            Ok(WireParam::Array(elems))
        } else if array_depth_remaining > 0 && item.is_instance_of::<PyDict>() {
            let dict = item
                .cast::<PyDict>()
                .map_err(|_| WireError::UnsupportedParam)?;
            let mut entries = Vec::with_capacity(dict.len());
            for (k, v) in dict.iter() {
                let ks = k
                    .cast::<PyString>()
                    .map_err(|_| WireError::UnsupportedParam)?
                    .extract::<String>()
                    .map_err(|_| WireError::UnsupportedParam)?;
                let vs = if v.is_none() {
                    None
                } else {
                    Some(
                        v.cast::<PyString>()
                            .map_err(|_| WireError::UnsupportedParam)?
                            .extract::<String>()
                            .map_err(|_| WireError::UnsupportedParam)?,
                    )
                };
                entries.push((ks, vs));
            }
            Ok(WireParam::HStore(entries))
        } else if let Ok(dt) = item.cast::<PyDateTime>() {
            let year = dt.get_year();
            let month = dt.get_month();
            let day = dt.get_day();
            let hour = dt.get_hour();
            let minute = dt.get_minute();
            let second = dt.get_second();
            let microsecond = dt.get_microsecond();
            let tzinfo = item
                .getattr("tzinfo")
                .map_err(|_| WireError::UnsupportedParam)?;
            let (aware, offset_us, iso) = if tzinfo.is_none() {
                let iso = if microsecond == 0 {
                    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}")
                } else {
                    format!(
                        "{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}.{microsecond:06}"
                    )
                };
                (false, 0i64, iso)
            } else {
                let offset = item
                    .call_method0("utcoffset")
                    .map_err(|_| WireError::UnsupportedParam)?;
                if offset.is_none() {
                    let iso = item
                        .call_method1("isoformat", (" ",))
                        .and_then(|s| s.extract::<String>())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    (false, 0i64, iso)
                } else {
                    let days: i64 = offset
                        .getattr("days")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let secs: i64 = offset
                        .getattr("seconds")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let usecs: i64 = offset
                        .getattr("microseconds")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let off_us = ((days * 86_400) + secs) * 1_000_000 + usecs;
                    let iso = item
                        .call_method1("isoformat", (" ",))
                        .and_then(|s| s.extract::<String>())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    (true, off_us, iso)
                }
            };
            let pg_micros = ymdhmsu_to_pg_micros(
                year,
                month,
                day,
                hour,
                minute,
                second,
                microsecond,
                offset_us,
            )
            .ok_or(WireError::UnsupportedParam)?;
            Ok(WireParam::DateTime {
                pg_micros,
                iso,
                aware,
            })
        } else if let Ok(d) = item.cast::<PyDate>() {
            let year = d.get_year();
            let month = d.get_month();
            let day = d.get_day();
            if !is_valid_ymd(year, month, day) {
                return Err(ParamError::Unsupported);
            }
            let pg_days = i32::try_from(days_from_civil(year, month, day) - PG_EPOCH_UNIX_DAYS)
                .map_err(|_| WireError::UnsupportedParam)?;
            let iso = format!("{year:04}-{month:02}-{day:02}");
            Ok(WireParam::Date { pg_days, iso })
        } else if let Ok(t) = item.cast::<PyTime>() {
            let tzinfo = item
                .getattr("tzinfo")
                .map_err(|_| WireError::UnsupportedParam)?;
            if !tzinfo.is_none() {
                return Err(ParamError::Unsupported);
            }
            let hour = t.get_hour();
            let minute = t.get_minute();
            let second = t.get_second();
            let microsecond = t.get_microsecond();
            let micros =
                (i64::from(hour) * 3600 + i64::from(minute) * 60 + i64::from(second)) * 1_000_000
                    + i64::from(microsecond);
            let iso = if microsecond == 0 {
                format!("{hour:02}:{minute:02}:{second:02}")
            } else {
                format!("{hour:02}:{minute:02}:{second:02}.{microsecond:06}")
            };
            Ok(WireParam::Time { micros, iso })
        } else if let Ok(td) = item.cast::<PyDelta>() {
            let days = td.get_days();
            let micros =
                i64::from(td.get_seconds()) * 1_000_000 + i64::from(td.get_microseconds());
            Ok(WireParam::Duration { days, micros })
        } else {
            let type_name = item
                .get_type()
                .name()
                .map_err(|_| WireError::UnsupportedParam)?;
            let type_name_str = type_name.to_str().map_err(|_| WireError::UnsupportedParam)?;
            match type_name_str {
                "memoryview" => {
                    let b = item
                        .call_method0("tobytes")
                        .and_then(|v| v.extract::<Vec<u8>>())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    Ok(WireParam::Bytes(b))
                }
                "Binary" => {
                    let inner = item
                        .getattr("obj")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let b = extract_bytes_like(&inner)?;
                    Ok(WireParam::Bytes(b))
                }
                "Jsonb" | "Json" => {
                    let inner = item
                        .getattr("obj")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let dumps = item
                        .getattr("dumps")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let encoder = if dumps.is_none() {
                        get_cached_json_dumps(py)?
                    } else {
                        &dumps
                    };
                    let json_str = encoder
                        .call1((inner,))
                        .map_err(ParamError::Json)?
                        .extract::<String>()
                        .map_err(|_| ParamError::Unsupported)?;
                    if type_name_str == "Jsonb" {
                        Ok(WireParam::Jsonb(json_str))
                    } else {
                        Ok(WireParam::Json(json_str))
                    }
                }
                "UUID" => {
                    let raw: Vec<u8> = item
                        .getattr("bytes")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let arr: [u8; 16] = raw
                        .try_into()
                        .map_err(|_| WireError::UnsupportedParam)?;
                    Ok(WireParam::Uuid(arr))
                }
                "Decimal" => {
                    let is_snan: bool = item
                        .call_method0("is_snan")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    if is_snan {
                        return Err(ParamError::Unsupported);
                    }
                    let s: String = item
                        .str()
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    Ok(WireParam::Decimal(s))
                }
                "IPv4Address" | "IPv6Address" | "IPv4Interface" | "IPv6Interface" => {
                    let s: String = item
                        .str()
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    Ok(WireParam::Str(s))
                }
                "Range" | "NumericRange" | "DateRange" | "DateTimeRange" | "DateTimeTZRange" => {
                    let mod_name: String = item
                        .get_type()
                        .getattr("__module__")
                        .and_then(|m| m.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    if !mod_name.starts_with("psycopg") {
                        return Err(ParamError::Unsupported);
                    }
                    let empty: bool = item
                        .getattr("isempty")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    if empty {
                        return Ok(WireParam::Range {
                            empty: true,
                            lower_inc: false,
                            upper_inc: false,
                            lower: None,
                            upper: None,
                        });
                    }
                    let lower_inc: bool = item
                        .getattr("lower_inc")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let upper_inc: bool = item
                        .getattr("upper_inc")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let lb_obj = item
                        .getattr("lower")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let ub_obj = item
                        .getattr("upper")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let lower = if lb_obj.is_none() {
                        None
                    } else {
                        Some(Box::new(extract_wire_param_item_depth(py, &lb_obj, 0, false)?))
                    };
                    let upper = if ub_obj.is_none() {
                        None
                    } else {
                        Some(Box::new(extract_wire_param_item_depth(py, &ub_obj, 0, false)?))
                    };
                    Ok(WireParam::Range {
                        empty: false,
                        lower_inc,
                        upper_inc,
                        lower,
                        upper,
                    })
                }
                _ => Err(ParamError::Unsupported),
            }
        }
    }

    pub(crate) fn extract_pg_wire_params(
        params: &Bound<'_, PyTuple>,
    ) -> Result<Vec<WireParam>, ParamError> {
        let bound = extract_wire_params(params, WireDialect::Postgres)?;
        if bound.iter().any(WireParam::contains_nul_text) {
            return Err(ParamError::Unsupported);
        }
        Ok(bound)
    }

    pub(crate) fn extract_pg_write_params(
        params: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<Vec<WireParam>>> {
        match extract_pg_wire_params(params) {
            Ok(bound) => Ok(Some(bound)),
            Err(ParamError::Json(err)) => Err(err),
            Err(ParamError::Unsupported) => Ok(None),
        }
    }

    fn is_date_subclass(item: &Bound<'_, PyAny>) -> bool {
        item.is_instance_of::<PyDate>()
            && !item.is_exact_instance_of::<PyDate>()
            && !item.is_exact_instance_of::<PyDateTime>()
    }

    fn extract_wire_params(
        params: &Bound<'_, PyTuple>,
        dialect: WireDialect,
    ) -> Result<Vec<WireParam>, ParamError> {
        let py = params.py();
        let len = params.len();
        let mut out = Vec::with_capacity(len);
        for idx in 0..len {
            let item = params
                .get_item(idx)
                .map_err(|_| WireError::UnsupportedParam)?;
            if dialect == WireDialect::Sqlite && is_date_subclass(&item) {
                return Err(ParamError::Unsupported);
            }
            out.push(extract_wire_param_item_depth(
                py,
                &item,
                8,
                dialect == WireDialect::Postgres,
            )?);
        }
        Ok(out)
    }

    pub(crate) fn bind_sqlite_wire_param_one(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        bind_idx: usize,
        item: &Bound<'_, PyAny>,
    ) -> Result<(), WireError> {
        if item.is_none() {
            stmt.raw_bind_parameter(bind_idx, rusqlite::types::Null)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if item.is_instance_of::<PyBool>() {
            let b = item
                .extract::<bool>()
                .map_err(|_| WireError::UnsupportedParam)?;
            stmt.raw_bind_parameter(bind_idx, if b { 1i64 } else { 0i64 })
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if item.is_instance_of::<PyInt>() {
            let n = item
                .extract::<i64>()
                .map_err(|_| WireError::UnsupportedParam)?;
            stmt.raw_bind_parameter(bind_idx, n)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if item.is_instance_of::<PyFloat>() {
            let f = item
                .extract::<f64>()
                .map_err(|_| WireError::UnsupportedParam)?;
            if !f.is_finite() {
                return Err(WireError::UnsupportedParam);
            }
            stmt.raw_bind_parameter(bind_idx, f)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(py_str) = item.cast::<PyString>() {
            let s = py_str.to_str().map_err(|_| WireError::UnsupportedParam)?;
            stmt.raw_bind_parameter(bind_idx, s)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(py_bytes) = item.cast::<PyBytes>() {
            stmt.raw_bind_parameter(bind_idx, py_bytes.as_bytes())
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(py_ba) = item.cast::<PyByteArray>() {
            let b = unsafe { py_ba.as_bytes() };
            stmt.raw_bind_parameter(bind_idx, b)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if is_date_subclass(item) {
            return Err(WireError::UnsupportedParam);
        } else if let Ok(dt) = item.cast::<PyDateTime>() {
            let year = dt.get_year();
            let month = dt.get_month();
            let day = dt.get_day();
            let hour = dt.get_hour();
            let minute = dt.get_minute();
            let second = dt.get_second();
            let microsecond = dt.get_microsecond();
            let tzinfo = item
                .getattr("tzinfo")
                .map_err(|_| WireError::UnsupportedParam)?;
            let iso = if tzinfo.is_none() {
                if !is_valid_ymd(year, month, day) {
                    return Err(WireError::UnsupportedParam);
                }
                if microsecond == 0 {
                    format!(
                        "{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}"
                    )
                } else {
                    format!(
                        "{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}.{microsecond:06}"
                    )
                }
            } else {
                item.call_method1("isoformat", (" ",))
                    .and_then(|s| s.extract::<String>())
                    .map_err(|_| WireError::UnsupportedParam)?
            };
            stmt.raw_bind_parameter(bind_idx, iso.as_str())
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(d) = item.cast::<PyDate>() {
            let year = d.get_year();
            let month = d.get_month();
            let day = d.get_day();
            if !is_valid_ymd(year, month, day) {
                return Err(WireError::UnsupportedParam);
            }
            let iso = format!("{year:04}-{month:02}-{day:02}");
            stmt.raw_bind_parameter(bind_idx, iso.as_str())
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(t) = item.cast::<PyTime>() {
            let tzinfo = item
                .getattr("tzinfo")
                .map_err(|_| WireError::UnsupportedParam)?;
            if !tzinfo.is_none() {
                return Err(WireError::UnsupportedParam);
            }
            let hour = t.get_hour();
            let minute = t.get_minute();
            let second = t.get_second();
            let microsecond = t.get_microsecond();
            let iso = if microsecond == 0 {
                format!("{hour:02}:{minute:02}:{second:02}")
            } else {
                format!("{hour:02}:{minute:02}:{second:02}.{microsecond:06}")
            };
            stmt.raw_bind_parameter(bind_idx, iso.as_str())
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else if let Ok(td) = item.cast::<PyDelta>() {
            let days = i64::from(td.get_days());
            let micros =
                i64::from(td.get_seconds()) * 1_000_000 + i64::from(td.get_microseconds());
            let total_us = days
                .checked_mul(MICROS_PER_DAY)
                .and_then(|d| d.checked_add(micros))
                .ok_or(WireError::UnsupportedParam)?;
            stmt.raw_bind_parameter(bind_idx, total_us)
                .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        } else {
            let type_name = item
                .get_type()
                .name()
                .map_err(|_| WireError::UnsupportedParam)?;
            let type_name_str = type_name.to_str().map_err(|_| WireError::UnsupportedParam)?;
            match type_name_str {
                "memoryview" => {
                    let b = item
                        .call_method0("tobytes")
                        .and_then(|v| v.extract::<Vec<u8>>())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    stmt.raw_bind_parameter(bind_idx, b.as_slice())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                "Binary" => {
                    let inner = item
                        .getattr("obj")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let b = extract_bytes_like(&inner)?;
                    stmt.raw_bind_parameter(bind_idx, b.as_slice())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                "Jsonb" | "Json" => {
                    let inner = item
                        .getattr("obj")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let dumps = item
                        .getattr("dumps")
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let json_str: String = if !dumps.is_none() {
                        dumps
                            .call1((inner,))
                            .and_then(|v| v.extract())
                            .map_err(|_| WireError::UnsupportedParam)?
                    } else {
                        get_cached_json_dumps(py)?
                            .call1((inner,))
                            .and_then(|v| v.extract())
                            .map_err(|_| WireError::UnsupportedParam)?
                    };
                    stmt.raw_bind_parameter(bind_idx, json_str.as_str())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                "UUID" => {
                    let raw: Vec<u8> = item
                        .getattr("bytes")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let arr: [u8; 16] = raw
                        .try_into()
                        .map_err(|_| WireError::UnsupportedParam)?;
                    let hex = format_uuid_hex(&arr);
                    stmt.raw_bind_parameter(bind_idx, hex.as_str())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                "Decimal" => {
                    let is_snan: bool = item
                        .call_method0("is_snan")
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    if is_snan {
                        return Err(WireError::UnsupportedParam);
                    }
                    let s: String = item
                        .str()
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    stmt.raw_bind_parameter(bind_idx, s.as_str())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                "IPv4Address" | "IPv6Address" | "IPv4Interface" | "IPv6Interface" => {
                    let s: String = item
                        .str()
                        .and_then(|v| v.extract())
                        .map_err(|_| WireError::UnsupportedParam)?;
                    stmt.raw_bind_parameter(bind_idx, s.as_str())
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                }
                _ => return Err(WireError::UnsupportedParam),
            }
        }
        Ok(())
    }

    pub(crate) fn bind_sqlite_wire_params_py(
        stmt: &mut rusqlite::Statement<'_>,
        params: &Bound<'_, PyTuple>,
    ) -> Result<(), WireError> {
        let py = params.py();
        let len = params.len();
        for idx in 0..len {
            let item = params
                .get_item(idx)
                .map_err(|_| WireError::UnsupportedParam)?;
            bind_sqlite_wire_param_one(py, stmt, idx + 1, &item)?;
        }
        Ok(())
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
    pub(crate) unsafe fn populate_model_attrs<'py, R: WireRow>(
        py: Python<'py>,
        row: &R,
        instance_ptr: *mut ffi::PyObject,
        state_ptr: *mut ffi::PyObject,
        key_state: *mut ffi::PyObject,
        attname_ptrs: &[*mut ffi::PyObject],
        coercions: &[u8],
        col_start: usize,
        use_inline_setattr: bool,
        cache: &mut WirePyCache<'py>,
    ) -> Result<(), WireError> {
        unsafe {
            if use_inline_setattr {
                if ffi::PyObject_GenericSetAttr(instance_ptr, key_state, state_ptr) != 0 {
                    return Err(WireError::CoercionFailed);
                }
                for (local_idx, &att_ptr) in attname_ptrs.iter().enumerate() {
                    let coercion = coercions.get(local_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(py, col_start + local_idx, coercion, cache)?;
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
                    let val = row.decode_cell(py, col_start + local_idx, coercion, cache)?;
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
    #[pyo3(signature = (vendor, target, sql, params, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, prepare_threshold=Some(0)))]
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
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };

        let field_count = attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let mut cache = WirePyCache::new(py)?;

        let model_new = model_cls.getattr(keys.dunder_new.bind(py))?;
        let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;

        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        unsafe {
            for idx in 0..field_count {
                attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
            }
        }

        let Some(mut pool) = lock_wire_pool() else {
            return Ok(None);
        };

        match dialect {
            WireDialect::Sqlite => {
                let result = PyList::empty(py);
                let run_res = pool.read_sqlite(target, sql, &wire_params, col_coercions, |rows| {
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
                                key_db,
                                key_adding,
                                db_alias.as_ptr(),
                                cache.py_false_ptr(),
                            )?;
                            populate_model_attrs(
                                py,
                                row,
                                inst.as_ptr(),
                                state.as_ptr(),
                                key_state,
                                &attname_ptrs,
                                col_coercions,
                                0,
                                use_inline_setattr,
                                &mut cache,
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
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
                            key_db,
                            key_adding,
                            db_alias.as_ptr(),
                            cache.py_false_ptr(),
                        )?;
                        populate_model_attrs(
                            py,
                            row,
                            inst.as_ptr(),
                            state.as_ptr(),
                            key_state,
                            &attname_ptrs,
                            col_coercions,
                            0,
                            use_inline_setattr,
                            &mut cache,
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
        cache: &mut WirePyCache<'py>,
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
                cache.py_false_ptr(),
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
                cache,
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
                    if ffi::PyDict_SetItem(
                        parent_cache_ptr,
                        rel.fk_name_ptr,
                        cache.py_none_ptr(),
                    ) != 0
                    {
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
                    cache.py_false_ptr(),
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
                    cache,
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
    #[pyo3(signature = (vendor, target, sql, params, model_cls, state_cls, db_alias, base_attnames, base_coercions, base_use_inline, relations, prepare_threshold=Some(0)))]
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
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };

        let base_count = base_attnames.len();
        let key_state = PyString::intern(py, "_state");
        let key_db = PyString::intern(py, "db");
        let key_adding = PyString::intern(py, "adding");
        let key_fields_cache = PyString::intern(py, "fields_cache");
        let mut cache = WirePyCache::new(py)?;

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

        let Some(mut pool) = lock_wire_pool() else {
            return Ok(None);
        };

        match dialect {
            WireDialect::Sqlite => {
                let result = PyList::empty(py);
                let run_res = pool.read_sqlite(target, sql, &wire_params, base_coercions, |rows| {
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
                                &mut cache,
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
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
                            &mut cache,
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
    #[pyo3(signature = (vendor, target, sql, params, field_names, col_coercions, prepare_threshold=Some(0)))]
    pub fn wire_exec_values<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };

        let field_count = field_names.len();
        let mut cache = WirePyCache::new(py)?;

        let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        unsafe {
            for idx in 0..field_count {
                key_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
            }
        }

        let result = PyList::empty(py);
        let Some(mut pool) = lock_wire_pool() else {
            return Ok(None);
        };

        let mut append_row = |row: &dyn WireRow| -> Result<(), WireError> {
            let row_dict = PyDict::new(py);
            unsafe {
                for (col_idx, &k_ptr) in key_ptrs.iter().enumerate() {
                    let coercion = col_coercions.get(col_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(py, col_idx, coercion, &mut cache)?;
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
            WireDialect::Sqlite => {
                pool.read_sqlite(target, sql, &wire_params, col_coercions, |rows| {
                    while let Some(row) = rows
                        .next()
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        append_row(row)?;
                    }
                    Ok(())
                })
            }
            WireDialect::Postgres => {
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
    #[pyo3(signature = (vendor, target, sql, params, col_coercions, flat, prepare_threshold=Some(0)))]
    pub fn wire_exec_values_list<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        flat: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };

        let mut cache = WirePyCache::new(py)?;
        let result = PyList::empty(py);
        let field_count = col_coercions.len();

        let Some(mut pool) = lock_wire_pool() else {
            return Ok(None);
        };

        let mut append_row = |row: &dyn WireRow| -> Result<(), WireError> {
            unsafe {
                if flat {
                    let coercion = col_coercions.first().copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(py, 0, coercion, &mut cache)?;
                    if ffi::PyList_Append(result.as_ptr(), val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                } else {
                    let out_tuple =
                        OwnedPyPtr::from_new(py, ffi::PyTuple_New(field_count as isize))
                            .map_err(|_| WireError::CoercionFailed)?;
                    for col_idx in 0..field_count {
                        let coercion = col_coercions[col_idx];
                        let val = row.decode_cell(py, col_idx, coercion, &mut cache)?;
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
            WireDialect::Sqlite => {
                pool.read_sqlite(target, sql, &wire_params, col_coercions, |rows| {
                    while let Some(row) = rows
                        .next()
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    {
                        append_row(row)?;
                    }
                    Ok(())
                })
            }
            WireDialect::Postgres => {
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
    #[pyo3(signature = (vendor, target, sql, params, prepare_threshold=Some(0)))]
    pub fn wire_exec_count(
        py: Python<'_>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<i64>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };
        let Some(mut pool) = lock_wire_pool() else {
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
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
                            Ok(PgType::INT2) => row
                                .try_get::<_, Option<i16>>(0)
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
    #[pyo3(signature = (vendor, target, sql, params, prepare_threshold=Some(0)))]
    pub fn wire_exec_exists(
        py: Python<'_>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<bool>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };
        let Some(mut pool) = lock_wire_pool() else {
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
            WireDialect::Postgres => {
                return Ok(
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                        .map(|rows| !rows.is_empty()),
                );
            }
        };

        Ok(res.ok())
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (vendor, target, sql, params, aliases, col_coercions, empty_defaults, prepare_threshold=Some(0)))]
    pub fn wire_exec_aggregate<'py>(
        py: Python<'py>,
        vendor: &str,
        target: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        aliases: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        empty_defaults: &Bound<'py, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(dialect) = WireDialect::from_vendor(vendor) else {
            return Ok(None);
        };
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params, dialect) else {
            return Ok(None);
        };

        let col_count = aliases.len();
        let mut cache = WirePyCache::new(py)?;

        let mut alias_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        let mut default_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        for idx in 0..col_count {
            alias_ptrs.push(aliases.get_item(idx)?.as_ptr());
            default_ptrs.push(empty_defaults.get_item(idx)?.as_ptr());
        }

        let out_dict = PyDict::new(py);
        let Some(mut pool) = lock_wire_pool() else {
            return Ok(None);
        };

        let mut fill_from_row = |opt_row: Option<&dyn WireRow>| -> Result<(), WireError> {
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
                            let val = row.decode_cell(py, idx, coercion, &mut cache)?;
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
            WireDialect::Sqlite => {
                pool.read_sqlite(target, sql, &wire_params, col_coercions, |rows| {
                    let first = rows
                        .next()
                        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
                    fill_from_row(first.map(|r| r as &dyn WireRow))
                })
            }
            WireDialect::Postgres => {
                let Some(pg_rows) =
                    direct_pg_rows(py, pool, target, prep_thresh, sql, &wire_params)?
                else {
                    return Ok(None);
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
    fn rewrite_sql_keeps_quoted_placeholders_and_unescapes_percent() {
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
                "AND \"t\".\"pct\" = '100%' ",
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
                "AND \"t\".\"pct\" = '100%' ",
                "AND \"t\".\"mod\" = 10 % 3"
            )
        );
    }

    #[test]
    fn parameterized_pg_sql_unescapes_quoted_percents_once() {
        let sql = r#"SELECT 'a''b %%s / %%%% / é' AS "cost%%", %s, 10 %% 3"#;
        let (rewritten, count) = rewrite_django_sql(sql, WireDialect::Postgres);
        assert_eq!(rewritten, r#"SELECT 'a''b %s / %% / é' AS "cost%", $1, 10 % 3"#);
        assert_eq!(count, 1);
    }

    #[test]
    fn rewrite_django_sql_preserves_sql_comments_with_quotes() {
        let sql = concat!(
            "/* user's traceparent='00-abc', route='/items/%s' */ ",
            "SELECT \"t\".\"id\" FROM \"t\" WHERE \"t\".\"a\" = %s ",
            "-- trailing user's note %s\n",
            "AND \"t\".\"b\" = %s /* end='100%' */"
        );
        let (sq, sq_cnt) = rewrite_django_sql(sql, WireDialect::Sqlite);
        assert_eq!(sq_cnt, 2);
        assert!(sq.starts_with("/* user's traceparent='00-abc', route='/items/%s' */ "));
        assert!(sq.contains("WHERE \"t\".\"a\" = ? "));
        assert!(sq.contains("-- trailing user's note %s\n"));
        assert!(sq.ends_with("AND \"t\".\"b\" = ? /* end='100%' */"));

        let (pg, pg_cnt) = rewrite_django_sql(sql, WireDialect::Postgres);
        assert_eq!(pg_cnt, 2);
        assert!(pg.contains("WHERE \"t\".\"a\" = $1 "));
        assert!(pg.ends_with("AND \"t\".\"b\" = $2 /* end='100%' */"));
    }

    #[test]
    fn pg_numeric_encoding_respects_wire_limits() {
        for input in [
            "1e-16384",
            "0e-16384",
            "1e131072",
            "1e2147483647",
            "1e-2147483648",
            "0e1073741824",
        ] {
            let mut out = BytesMut::from(&b"prefix"[..]);
            assert!(encode_pg_numeric_str(input, &mut out).is_err(), "{input}");
            assert_eq!(&out[..], b"prefix");
        }
    }

    #[test]
    fn pg_numeric_encoding_preserves_exponent_alignment_and_scale() {
        for (input, weight, scale, sign, digits) in [
            ("1e131071", 32767, 0, 0, vec![1000]),
            ("1e-16383", -4096, 16383, 0, vec![10]),
            ("-001.2345678e-8", -2, 15, 0x4000, vec![1, 2345, 6780]),
            ("0.00012e5", 0, 0, 0, vec![12]),
            ("1.00e-2", -1, 4, 0, vec![100]),
            ("-0.000", 0, 3, 0, vec![]),
            ("0e1073741823", 0, 0, 0, vec![]),
        ] {
            let bytes = encode_pg_numeric_vec(input).unwrap();
            let decoded = PgNumeric::from_sql(&Type::NUMERIC, &bytes).unwrap();
            assert_eq!(
                decoded,
                PgNumeric {
                    weight,
                    sign,
                    dscale: scale,
                    digits
                },
                "{input}"
            );
        }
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
            let writer = open_sqlite(&db_path, OpenFlags::default()).unwrap();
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

    #[test]
    fn rich_wire_calendar_iso_and_uuid_round_trips() {
        assert_eq!(days_from_civil(1970, 1, 1), 0);
        assert_eq!(days_from_civil(2000, 1, 1), PG_EPOCH_UNIX_DAYS);
        assert_eq!(pg_days_to_ymd(0), Some((2000, 1, 1)));
        assert_eq!(pg_days_to_ymd(-1), Some((1999, 12, 31)));
        assert_eq!(pg_days_to_ymd(1), Some((2000, 1, 2)));
        assert_eq!(pg_days_to_ymd(i32::MAX), None);
        assert_eq!(pg_days_to_ymd(i32::MIN), None);

        for (y, m, d) in [
            (1, 1, 1),
            (1969, 12, 31),
            (1970, 1, 1),
            (1999, 12, 31),
            (2000, 2, 29),
            (2024, 2, 29),
            (2026, 6, 15),
            (9999, 12, 31),
        ] {
            let pg_d = (days_from_civil(y, m, d) - PG_EPOCH_UNIX_DAYS) as i32;
            assert_eq!(pg_days_to_ymd(pg_d), Some((y, m, d)));
        }

        assert!(is_valid_ymd(2024, 2, 29));
        assert!(!is_valid_ymd(2025, 2, 29));
        assert!(!is_valid_ymd(1900, 2, 29));
        assert!(is_valid_ymd(2000, 2, 29));

        assert_eq!(parse_iso_date("2026-06-15"), Some((2026, 6, 15)));
        assert_eq!(parse_iso_date("2025-02-29"), None);
        assert_eq!(parse_iso_date("not-a-date"), None);

        assert_eq!(parse_iso_time("09:05:03.123456"), Some((9, 5, 3, 123_456)));
        assert_eq!(parse_iso_time("09:05:03.5"), Some((9, 5, 3, 500_000)));
        assert_eq!(parse_iso_time("09:05"), Some((9, 5, 0, 0)));
        assert_eq!(parse_iso_time("24:00:00"), None);
        assert_eq!(parse_iso_time("09:05:03+00:00"), None);

        assert_eq!(parse_iso_datetime("2026-06-1é 12:34:56"), None);
        let dt1 = parse_iso_datetime("2026-05-01 12:30:45.123456").unwrap();
        assert_eq!(
            dt1,
            ParsedIsoDateTime {
                year: 2026,
                month: 5,
                day: 1,
                hour: 12,
                minute: 30,
                second: 45,
                microsecond: 123_456,
                offset_secs: None,
            }
        );
        let dt2 = parse_iso_datetime("1999-12-31T23:59:59.5Z").unwrap();
        assert_eq!(dt2.offset_secs, Some(0));
        assert_eq!(dt2.microsecond, 500_000);
        let us = ymdhmsu_to_pg_micros(1999, 12, 31, 23, 59, 59, 500_000, 0).unwrap();
        assert_eq!(us, -500_000);
        assert_eq!(
            pg_micros_to_ymdhmsu(us),
            Some((1999, 12, 31, 23, 59, 59, 500_000))
        );
        let dt3 = parse_iso_datetime("2026-05-01 07:30:00-05:00").unwrap();
        assert_eq!(dt3.offset_secs, Some(-18_000));
        let us_utc = ymdhmsu_to_pg_micros(
            dt3.year,
            dt3.month,
            dt3.day,
            dt3.hour,
            dt3.minute,
            dt3.second,
            dt3.microsecond,
            i64::from(dt3.offset_secs.unwrap()) * 1_000_000,
        )
        .unwrap();
        assert_eq!(
            pg_micros_to_ymdhmsu(us_utc),
            Some((2026, 5, 1, 12, 30, 0, 0))
        );

        let raw_u = parse_uuid_bytes("12345678-1234-5678-1234-567812345678").unwrap();
        assert_eq!(
            parse_uuid_bytes("12345678123456781234567812345678"),
            Some(raw_u)
        );
        assert_eq!(format_uuid_hex(&raw_u), "12345678123456781234567812345678");
        assert_eq!(
            format_uuid_hyphenated(&raw_u),
            "12345678-1234-5678-1234-567812345678"
        );
        assert_eq!(parse_uuid_bytes("zzzz"), None);
    }

    #[test]
    fn pg_rich_param_binding_supports_typed_and_string_values() {
        let u = parse_uuid_bytes("11111111-2222-3333-4444-555555555555").unwrap();
        let params = vec![
            WireParam::Bytes(vec![0, 1, 255]),
            WireParam::Uuid(u),
            WireParam::Str("11111111222233334444555555555555".to_string()),
            WireParam::Decimal("42.75".to_string()),
            WireParam::Str("-0.005".to_string()),
            WireParam::Date {
                pg_days: 10,
                iso: "2000-01-11".to_string(),
            },
            WireParam::Str("2000-01-11".to_string()),
            WireParam::Time {
                micros: 3_661_000_000,
                iso: "01:01:01".to_string(),
            },
            WireParam::DateTime {
                pg_micros: 1_000_000,
                iso: "2000-01-01 00:00:01".to_string(),
                aware: false,
            },
            WireParam::DateTime {
                pg_micros: 1_000_000,
                iso: "2000-01-01 00:00:01+00:00".to_string(),
                aware: true,
            },
            WireParam::Json("{\"k\":1}".to_string()),
            WireParam::Str("{\"k\":2}".to_string()),
        ];
        let types = vec![
            Type::BYTEA,
            Type::UUID,
            Type::UUID,
            Type::NUMERIC,
            Type::NUMERIC,
            Type::DATE,
            Type::DATE,
            Type::TIME,
            Type::TIMESTAMP,
            Type::TIMESTAMPTZ,
            Type::JSONB,
            Type::JSON,
        ];
        let bound = bind_pg_params(&params, &types).unwrap();
        assert_eq!(bound[0], PgBoundParam::Bytes(vec![0, 1, 255]));
        assert_eq!(bound[1], PgBoundParam::Uuid(u));
        assert_eq!(
            bound[2],
            PgBoundParam::TextFmt("11111111222233334444555555555555".into())
        );
        assert_eq!(bound[5], PgBoundParam::Date(10));
        assert_eq!(bound[6], PgBoundParam::TextFmt("2000-01-11".into()));
        assert_eq!(bound[7], PgBoundParam::Time(3_661_000_000));
        assert_eq!(bound[8], PgBoundParam::Timestamp(1_000_000));
        assert_eq!(bound[9], PgBoundParam::Timestamp(1_000_000));
        assert_eq!(bound[10], PgBoundParam::Jsonb("{\"k\":1}".to_string()));
        assert_eq!(bound[11], PgBoundParam::Json("{\"k\":2}".to_string()));

        assert_eq!(
            bind_pg_params(
                &[WireParam::DateTime {
                    pg_micros: 0,
                    iso: "2000-01-01 00:00:00+00:00".to_string(),
                    aware: true,
                }],
                &[Type::TIMESTAMP]
            ),
            Err(WireError::UnsupportedParam)
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Str("not-a-number".to_string())], &[Type::NUMERIC]),
            Ok(vec![PgBoundParam::TextFmt("not-a-number".into())])
        );
    }

    #[test]
    fn pg_array_text_parameters_keep_the_driver_representation() {
        for (ty, text) in [
            (Type::INT4_ARRAY, "{37778931862957161709568}"),
            (Type::FLOAT8_ARRAY, "{{1},{2,3}}"),
            (Type::TEXT_ARRAY, r#"{"NULL",NULL,"a,b"}"#),
        ] {
            let bound = bind_pg_params(&[WireParam::Str(text.into())], &[ty]).unwrap();
            assert_eq!(bound, [PgBoundParam::TextFmt(text.into())]);
        }
    }

    #[test]
    fn pg_scalar_array_strings_keep_server_parsing() {
        for (ty, array_ty, text) in [
            (Type::INT2, Type::INT2_ARRAY, "-32769"),
            (Type::INT4, Type::INT4_ARRAY, "0x10"),
            (Type::INT8, Type::INT8_ARRAY, "9223372036854775808"),
            (Type::NUMERIC, Type::NUMERIC_ARRAY, "1_000.2"),
            (Type::FLOAT4, Type::FLOAT4_ARRAY, "1e50"),
            (Type::FLOAT8, Type::FLOAT8_ARRAY, "1e-999"),
            (Type::DATE, Type::DATE_ARRAY, "20250201"),
            (Type::TIME, Type::TIME_ARRAY, "01:23:45.1234567"),
            (Type::INTERVAL, Type::INTERVAL_ARRAY, "P1DT2H"),
        ] {
            let value = WireParam::Str(text.into());
            let params = [value.clone(), WireParam::Array(vec![value, WireParam::Null])];
            assert_eq!(
                bind_pg_params(&params, &[ty, array_ty]).unwrap(),
                vec![
                    PgBoundParam::TextFmt(text.into()),
                    PgBoundParam::TextFmt(format!("{{{text},NULL}}")),
                ]
            );
        }
    }

    #[test]
    fn interval_array_text_keeps_the_sign_of_each_component() {
        let values = [
            WireParam::Duration {
                days: -1,
                micros: 86_399_999_999,
            },
            WireParam::Null,
            WireParam::Duration { days: 2, micros: 3 },
        ];
        assert_eq!(
            format_pg_array_text_literal_wire(&values).unwrap(),
            r#"{"-1 days +86399999999 microseconds",NULL,"2 days +3 microseconds"}"#
        );
    }

    #[test]
    fn pg_string_casts_preserve_whitespace_and_server_syntax() {
        let flag = Type::new(
            "flag".into(),
            999_003,
            Kind::Domain(Type::BOOL),
            "public".into(),
        );
        for (ty, text) in [
            (flag, "tr"),
            (Type::BOOL, "\u{a0}true\u{a0}"),
            (Type::OID, "-1"),
            (Type::UUID, "invalid"),
            (Type::INET, "192.0.2.1 "),
            (Type::CIDR, "10/8"),
            (Type::BYTEA, r"\x41"),
            (Type::BIT, "0"),
            (Type::VARBIT, "0101"),
        ] {
            assert_eq!(
                bind_pg_params(&[WireParam::Str(text.into())], &[ty]).unwrap(),
                vec![PgBoundParam::TextFmt(text.into())]
            );
        }
    }

    #[test]
    fn pg_timestamp_strings_keep_server_parsing() {
        for ty in [Type::TIMESTAMP, Type::TIMESTAMPTZ] {
            for text in ["2025-07-01 00:15:00", "2025-07-01 00:15:00.1234567+00"] {
                let bound =
                    bind_pg_params(&[WireParam::Str(text.into())], std::slice::from_ref(&ty))
                        .unwrap();
                assert_eq!(bound, vec![PgBoundParam::TextFmt(text.into())]);
            }
        }
    }

    #[test]
    fn pg_inet_cidr_and_interval_codec_round_trips() {
        let inet_cases = [
            ("0.0.0.0", "0.0.0.0", false),
            ("192.168.1.1", "192.168.1.1", false),
            ("192.168.1.1/32", "192.168.1.1", false),
            ("192.168.1.0/24", "192.168.1.0/24", false),
            ("::", "::", false),
            ("::1", "::1", false),
            ("2001:0db8:0000:0000:0000:0000:0000:0001", "2001:db8::1", false),
            ("2001:db8:0:0:1:0:0:1", "2001:db8::1:0:0:1", false),
            ("2001:db8:0:0:1:0:0:0", "2001:db8:0:0:1::", false),
            ("0:0:1:0:0:0:1:1", "0:0:1::1:1", false),
            ("::ffff:192.0.2.128", "::ffff:192.0.2.128", false),
            ("::ffff:0.0.0.0", "::ffff:0.0.0.0", false),
            ("::192.0.2.128", "::192.0.2.128", false),
            ("::0.0.0.2", "::2", false),
            ("2001:db8::1/128", "2001:db8::1", false),
            ("2001:db8::1/64", "2001:db8::1/64", false),
            ("192.168.1.1/32", "192.168.1.1/32", true),
            ("192.168.1.0/24", "192.168.1.0/24", true),
            ("::1/128", "::1/128", true),
            ("2001:db8::/32", "2001:db8::/32", true),
        ];
        for (inp, expected, is_cidr) in inet_cases {
            let enc = encode_pg_inet(inp, is_cidr).unwrap_or_else(|| panic!("encode failed: {inp}"));
            let dec = format_pg_inet(&enc).unwrap_or_else(|| panic!("decode failed: {inp}"));
            assert_eq!(dec, expected, "mismatch for input {inp} (is_cidr={is_cidr})");
        }
        assert_eq!(encode_pg_inet("not-an-ip", false), None);
        assert_eq!(encode_pg_inet("192.168.1.1/33", false), None);
        assert_eq!(encode_pg_inet("192.168.1.1/24", true), None);
        assert_eq!(format_pg_inet(&[2, 32, 0, 4, 1, 2, 3]), None);

        assert_eq!(pg_interval_to_dsu(0, 0, 0), Some((0, 0, 0)));
        assert_eq!(pg_interval_to_dsu(0, -1, 0), Some((-1, 86_399, 999_999)));
        assert_eq!(
            pg_interval_to_dsu(2, 3_661_123_456, 0),
            Some((2, 3_661, 123_456))
        );
        assert_eq!(pg_interval_to_dsu(-2, -3_600_000_000, 0), Some((-3, 82_800, 0)));
        assert_eq!(pg_interval_to_dsu(0, 0, 1), Some((30, 0, 0)));
        assert_eq!(pg_interval_to_dsu(0, 0, 12), Some((365, 0, 0)));
        assert_eq!(pg_interval_to_dsu(0, 0, -1), Some((-30, 0, 0)));

        let bound = bind_pg_params(
            &[
                WireParam::Str("192.168.1.1".to_string()),
                WireParam::Str("2001:db8::/32".to_string()),
                WireParam::Duration {
                    days: -3,
                    micros: 10_000_005,
                },
            ],
            &[Type::INET, Type::CIDR, Type::INTERVAL],
        )
        .unwrap();
        assert_eq!(bound[0], PgBoundParam::TextFmt("192.168.1.1".into()));
        assert_eq!(bound[1], PgBoundParam::TextFmt("2001:db8::/32".into()));
        assert_eq!(
            bound[2],
            PgBoundParam::Interval(10_000_005, -3, 0)
        );
    }

    #[test]
    fn wire_param_oid_inference_matches_psycopg() {
        assert_eq!(infer_wire_param_oid(&WireParam::Null), 0);
        assert_eq!(infer_wire_param_oid(&WireParam::Str("abc".to_string())), 0);
        assert_eq!(infer_wire_param_oid(&WireParam::Bool(true)), Type::BOOL.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::PgInt4(300)), Type::INT4.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::PgInt8(300)), Type::INT8.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Int(-32768)), Type::INT2.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Int(32767)), Type::INT2.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Int(32768)), Type::INT4.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Int(-32769)), Type::INT4.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Int(i64::from(i32::MAX) + 1)), Type::INT8.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Float(1.5)), Type::FLOAT8.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Bytes(vec![1])), Type::BYTEA.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Uuid([0u8; 16])), Type::UUID.oid());
        assert_eq!(
            infer_wire_param_oid(&WireParam::Decimal("1.23".to_string())),
            Type::NUMERIC.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Date {
                pg_days: 0,
                iso: "2000-01-01".to_string()
            }),
            Type::DATE.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Time {
                micros: 0,
                iso: "00:00:00".to_string()
            }),
            Type::TIME.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::DateTime {
                pg_micros: 0,
                iso: "2000-01-01 00:00:00".to_string(),
                aware: false
            }),
            Type::TIMESTAMP.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::DateTime {
                pg_micros: 0,
                iso: "2000-01-01 00:00:00+00:00".to_string(),
                aware: true
            }),
            Type::TIMESTAMPTZ.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Duration { days: 1, micros: 0 }),
            Type::INTERVAL.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Json("{}".to_string())),
            Type::JSON.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Jsonb("{}".to_string())),
            Type::JSONB.oid()
        );

        assert!(build_pg_prepare_types(&[]).is_empty());
        assert!(build_pg_prepare_types(&[0, 0]).is_empty());
        let mixed = build_pg_prepare_types(&[0, Type::UUID.oid()]);
        assert_eq!(mixed.len(), 2);
        assert_eq!(mixed[0].oid(), 0);
        assert_eq!(mixed[1].oid(), Type::UUID.oid());
        assert_eq!(infer_wire_param_oid(&WireParam::Array(vec![])), 0);
        assert_eq!(
            infer_wire_param_oid(&WireParam::Array(vec![WireParam::Int(1)])),
            0
        );
    }

    #[test]
    fn text_nul_detection_preserves_binary_values() {
        let text = WireParam::Str("a\0b".into());
        assert!(text.contains_nul_text());
        assert!(
            WireParam::Array(vec![WireParam::Null, WireParam::Array(vec![text])])
                .contains_nul_text()
        );
        let binary = WireParam::Bytes(vec![0, 1]);
        assert!(!WireParam::Array(vec![binary, WireParam::Str("abc".into())]).contains_nul_text());
    }

    #[test]
    fn pg_timestamp_arrays_preserve_unzoned_values() {
        let naive = WireParam::DateTime {
            iso: "2000-01-01 00:15:00".into(),
            pg_micros: 900_000_000,
            aware: false,
        };
        let params = [WireParam::Array(vec![WireParam::Array(vec![
            naive.clone(),
            WireParam::Str("2000-01-01 00:15:00+00".into()),
            WireParam::Null,
        ])])];
        assert_eq!(
            bind_pg_params(&params, &[Type::TIMESTAMPTZ_ARRAY]).unwrap(),
            vec![PgBoundParam::TextFmt(
                r#"{{"2000-01-01 00:15:00","2000-01-01 00:15:00+00",NULL}}"#.into()
            )]
        );
        let typed = [WireParam::Array(vec![naive])];
        assert!(matches!(
            &bind_pg_params(&typed, &[Type::TIMESTAMP_ARRAY]).unwrap()[0],
            PgBoundParam::Array { .. }
        ));
    }

    #[test]
    fn pg_1d_array_binary_codec_and_param_binding() {
        let mut empty_buf = BytesMut::new();
        encode_pg_binary_array_1d(Type::INT4.oid(), &[], &mut empty_buf).unwrap();
        assert_eq!(empty_buf.len(), 12);
        assert_eq!(
            decode_pg_binary_array_1d(&empty_buf),
            Some((Type::INT4.oid(), vec![]))
        );

        let elems = vec![Some(b"alpha".to_vec()), None, Some(b"".to_vec())];
        let mut buf = BytesMut::new();
        encode_pg_binary_array_1d(Type::TEXT.oid(), &elems, &mut buf).unwrap();
        let (oid, decoded) = decode_pg_binary_array_1d(&buf).unwrap();
        assert_eq!(oid, Type::TEXT.oid());
        assert_eq!(
            decoded,
            vec![Some(b"alpha".as_slice()), None, Some(b"".as_slice())]
        );

        // Reject ndim > 1 and truncated buffers
        let mut multidim = buf.to_vec();
        multidim[3] = 2;
        assert_eq!(decode_pg_binary_array_1d(&multidim), None);
        assert_eq!(decode_pg_binary_array_1d(&buf[..buf.len() - 1]), None);

        let u = parse_uuid_bytes("11111111-2222-3333-4444-555555555555").unwrap();
        let params = vec![
            WireParam::Array(vec![WireParam::Int(7), WireParam::Null]),
            WireParam::Array(vec![WireParam::Int(100_000), WireParam::Null]),
            WireParam::Array(vec![WireParam::Int(1_i64 << 40)]),
            WireParam::Array(vec![WireParam::Str("hi".to_string()), WireParam::Null]),
            WireParam::Array(vec![WireParam::Str("vc".to_string())]),
            WireParam::Array(vec![WireParam::Str("bp".to_string())]),
            WireParam::Array(vec![
                WireParam::Bool(true),
                WireParam::Null,
                WireParam::Bool(false),
            ]),
            WireParam::Array(vec![WireParam::Float(1.5), WireParam::Null]),
            WireParam::Array(vec![WireParam::Float(2.5)]),
            WireParam::Array(vec![WireParam::Uuid(u), WireParam::Null]),
            WireParam::Array(vec![]),
        ];
        let types = vec![
            Type::INT2_ARRAY,
            Type::INT4_ARRAY,
            Type::INT8_ARRAY,
            Type::TEXT_ARRAY,
            Type::VARCHAR_ARRAY,
            Type::BPCHAR_ARRAY,
            Type::BOOL_ARRAY,
            Type::FLOAT4_ARRAY,
            Type::FLOAT8_ARRAY,
            Type::UUID_ARRAY,
            Type::INT4_ARRAY,
        ];
        let bound = bind_pg_params(&params, &types).unwrap();
        assert_eq!(bound.len(), 11);
        for (b, ty) in bound.iter().zip(types.iter()) {
            let mut wire = BytesMut::new();
            let is_null = b.to_sql(ty, &mut wire).unwrap();
            assert!(matches!(is_null, IsNull::No));
            let (elem_oid, dec) = decode_pg_binary_array_1d(&wire).unwrap();
            if let Kind::Array(expected_elem) = ty.kind() {
                assert_eq!(elem_oid, expected_elem.oid());
            } else {
                panic!("expected array type");
            }
            if matches!(b, PgBoundParam::Array { elems, .. } if elems.is_empty()) {
                assert!(dec.is_empty());
            } else {
                assert!(!dec.is_empty());
            }
        }

        // Text-resolved array parameters (e.g. CAST(CASE ... AS varchar[])) serialize as PG array literals
        let text_arr = bind_pg_params(
            &[
                WireParam::Array(vec![
                    WireParam::Str("plain".to_string()),
                    WireParam::Null,
                    WireParam::Str("NULL".to_string()),
                    WireParam::Str("".to_string()),
                    WireParam::Str("a\"b\\c,d".to_string()),
                ]),
                WireParam::Array(vec![]),
            ],
            &[Type::TEXT, Type::TEXT],
        )
        .unwrap();
        assert_eq!(
            text_arr,
            vec![
                PgBoundParam::Text("{plain,NULL,\"NULL\",\"\",\"a\\\"b\\\\c,d\"}".to_string()),
                PgBoundParam::Text("{}".to_string()),
            ]
        );

        assert_eq!(
            bind_pg_params(
                &[WireParam::Array(vec![
                    WireParam::Array(vec![WireParam::Int(1), WireParam::Int(2)]),
                    WireParam::Array(vec![WireParam::Int(3)]),
                ])],
                &[Type::INT4_ARRAY]
            ),
            Err(WireError::UnsupportedParam)
        );
        assert_eq!(
            bind_pg_params(
                &[WireParam::Array(vec![
                    WireParam::Int(1),
                    WireParam::Array(vec![WireParam::Int(2)]),
                ])],
                &[Type::INT4_ARRAY]
            ),
            Err(WireError::UnsupportedParam)
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Array(vec![WireParam::Int(1)])], &[Type::INT4]),
            Err(WireError::UnsupportedParam)
        );
    }

    #[test]
    fn pg_integer_array_overflow_keeps_the_original_value_for_postgres() {
        for (ty, n) in [
            (Type::INT2_ARRAY, 100_000_i64),
            (Type::INT2_ARRAY, -32_769),
            (Type::INT4_ARRAY, i64::from(i32::MAX) + 1),
            (Type::INT4_ARRAY, i64::from(i32::MIN) - 1),
        ] {
            let values = WireParam::Array(vec![WireParam::Null, WireParam::Int(n)]);
            assert_eq!(
                bind_pg_params(&[values], &[ty]).unwrap(),
                vec![PgBoundParam::TextFmt(format!("{{NULL,{n}}}"))]
            );
        }
        assert_eq!(
            bind_pg_params(&[WireParam::Int(100_000)], &[Type::INT2]),
            Err(WireError::UnsupportedParam)
        );
    }

    #[test]
    fn pg_integer_arrays_preserve_values_beyond_i64() {
        for n in ["9223372036854775808", "-9223372036854775809"] {
            let params = [WireParam::Array(vec![WireParam::Decimal(n.into())])];
            assert_eq!(
                bind_pg_params(&params, &[Type::INT8_ARRAY]).unwrap(),
                vec![PgBoundParam::TextFmt(format!("{{{n}}}"))]
            );
        }
        let fractional = [WireParam::Array(vec![WireParam::Decimal("1.5".into())])];
        assert_eq!(
            bind_pg_params(&fractional, &[Type::INT8_ARRAY]),
            Err(WireError::UnsupportedParam)
        );
    }

    #[test]
    fn tstzrange_preserves_naive_wall_time_for_postgres() {
        let range = |aware| WireParam::Range {
            empty: false,
            lower_inc: false,
            upper_inc: true,
            lower: None,
            upper: Some(Box::new(WireParam::DateTime {
                pg_micros: 123456,
                iso: "2000-01-01 00:00:00.123456".into(),
                aware,
            })),
        };
        let bound = bind_pg_params(
            &[range(false), range(true)],
            &[Type::TSTZ_RANGE, Type::TSTZ_RANGE],
        )
        .unwrap();
        assert_eq!(
            bound[0],
            PgBoundParam::TextFmt(r#"(,"2000-01-01 00:00:00.123456"]"#.into())
        );
        assert!(matches!(bound[1], PgBoundParam::Range { .. }));

        let arrays = [WireParam::Array(vec![range(false), WireParam::Null])];
        let text = r#"{"(,\"2000-01-01 00:00:00.123456\"]",NULL}"#;
        let bound = bind_pg_params(&arrays, &[Type::TSTZ_RANGE_ARRAY]).unwrap();
        assert_eq!(bound[0], PgBoundParam::TextFmt(text.into()));
        let unnamed = encode_wire_params_unnamed(&arrays).unwrap();
        assert!(matches!(&unnamed[0].0, PgUnnamedParam::UntypedText(s) if s == text));
    }

    #[test]
    fn pg_array_binding_preserves_nested_empty_arrays() {
        let empty = WireParam::Array(vec![]);
        let row = WireParam::Array(vec![WireParam::Int(1)]);
        let cases = [
            (vec![empty.clone(), empty.clone()], "{{},{}}"),
            (vec![WireParam::Array(vec![empty.clone()])], "{{{}}}"),
            (vec![empty.clone()], "{{}}"),
        ];
        for (items, expected) in cases {
            let param = WireParam::Array(items);
            assert_eq!(
                bind_pg_param_one(&param, &Type::INT4_ARRAY).unwrap(),
                PgBoundParam::TextFmt(expected.into())
            );
            let unnamed = encode_wire_params_unnamed(&[param]).unwrap();
            assert!(matches!(&unnamed[0].0, PgUnnamedParam::UntypedText(s) if s == expected));
        }
        let grid = WireParam::Array(vec![row.clone(), row]);
        for (param, expected) in [(empty, vec![]), (grid, vec![2, 1])] {
            let bound = bind_pg_param_one(&param, &Type::INT4_ARRAY).unwrap();
            assert!(matches!(bound, PgBoundParam::Array { dims, .. } if dims == expected));
        }
    }

    #[test]
    fn pg_nd_array_range_hstore_and_tsvector_binary_codecs() {
        // 2D int4 array round-trip
        let mut arr_buf = BytesMut::new();
        let elems_2d = vec![
            Some(1i32.to_be_bytes().to_vec()),
            Some(2i32.to_be_bytes().to_vec()),
            None,
            Some(4i32.to_be_bytes().to_vec()),
        ];
        encode_pg_binary_array_nd(Type::INT4.oid(), &[2, 2], &elems_2d, &mut arr_buf).unwrap();
        let (oid, dims, dec) = decode_pg_binary_array_nd(&arr_buf).unwrap();
        assert_eq!(oid, Type::INT4.oid());
        assert_eq!(dims, vec![2, 2]);
        assert_eq!(dec.len(), 4);
        assert_eq!(dec[0], Some(&1i32.to_be_bytes()[..]));
        assert_eq!(dec[2], None);
        assert_eq!(dec[3], Some(&4i32.to_be_bytes()[..]));

        // Range binary round-trip: bounded [1, 10), empty, unbounded lower (, 5]
        let mut r_buf = BytesMut::new();
        encode_pg_binary_range(
            false,
            true,
            false,
            Some(&1i32.to_be_bytes()),
            Some(&10i32.to_be_bytes()),
            &mut r_buf,
        )
        .unwrap();
        let (empty, lb_inc, ub_inc, lb, ub) = decode_pg_binary_range(&r_buf).unwrap();
        assert!(!empty && lb_inc && !ub_inc);
        assert_eq!(lb, Some(&1i32.to_be_bytes()[..]));
        assert_eq!(ub, Some(&10i32.to_be_bytes()[..]));

        let mut empty_r = BytesMut::new();
        encode_pg_binary_range(true, false, false, None, None, &mut empty_r).unwrap();
        assert_eq!(
            decode_pg_binary_range(&empty_r),
            Some((true, false, false, None, None))
        );

        let mut half_r = BytesMut::new();
        encode_pg_binary_range(false, false, true, None, Some(&5i32.to_be_bytes()), &mut half_r)
            .unwrap();
        assert_eq!(
            decode_pg_binary_range(&half_r),
            Some((false, false, true, None, Some(&5i32.to_be_bytes()[..])))
        );

        // Range text formatting
        assert_eq!(
            format_pg_range_text_wire(true, false, false, None, None).unwrap(),
            "empty"
        );
        assert_eq!(
            format_pg_range_text_wire(
                false,
                true,
                false,
                Some(&WireParam::Int(1)),
                Some(&WireParam::Int(10))
            )
            .unwrap(),
            "[1,10)"
        );

        // HStore binary and text round-trip
        let entries = vec![
            ("a".to_string(), Some("1".to_string())),
            ("k\"\\".to_string(), None),
            ("v".to_string(), Some("x\"y".to_string())),
        ];
        let mut h_buf = BytesMut::new();
        encode_pg_binary_hstore(&entries, &mut h_buf).unwrap();
        let dec_h = decode_pg_binary_hstore(&h_buf).unwrap();
        assert_eq!(
            dec_h,
            vec![("a", Some("1")), ("k\"\\", None), ("v", Some("x\"y"))]
        );
        assert_eq!(
            format_pg_hstore_text(&entries),
            "\"a\"=>\"1\",\"k\\\"\\\\\"=>NULL,\"v\"=>\"x\\\"y\""
        );

        // TSVector binary decode
        let mut tv = Vec::new();
        tv.extend_from_slice(&2u32.to_be_bytes());
        tv.extend_from_slice(b"cat\0");
        tv.extend_from_slice(&1u16.to_be_bytes());
        tv.extend_from_slice(&((3u16 << 14) | 3u16).to_be_bytes());
        tv.extend_from_slice(b"dog\0");
        tv.extend_from_slice(&1u16.to_be_bytes());
        tv.extend_from_slice(&1u16.to_be_bytes());
        assert_eq!(decode_pg_binary_tsvector(&tv).as_deref(), Some("'cat':3A 'dog':1"));
    }

    #[test]
    fn infer_wire_param_oid_int_and_array_widening() {
        assert_eq!(infer_wire_param_oid(&WireParam::Int(1)), Type::INT2.oid());
        assert_eq!(
            infer_wire_param_oid(&WireParam::Int(100_000)),
            Type::INT4.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Int(5_000_000_000)),
            Type::INT8.oid()
        );
        assert_eq!(infer_wire_param_oid(&WireParam::Str("x".to_string())), 0);
        assert_eq!(infer_wire_param_oid(&WireParam::Null), 0);
        assert_eq!(
            infer_wire_param_oid(&WireParam::Array(vec![WireParam::Int(1), WireParam::Int(2)])),
            0
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Array(vec![
                WireParam::Int(1),
                WireParam::Int(100_000)
            ])),
            0
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Array(vec![
                WireParam::Int(42),
                WireParam::Null,
                WireParam::Int(5_000_000_000)
            ])),
            Type::INT8_ARRAY.oid()
        );
        assert_eq!(
            infer_wire_param_oid(&WireParam::Array(vec![
                WireParam::Int(5_000_000_000),
                WireParam::Str("a".to_string())
            ])),
            0
        );
        assert_eq!(infer_wire_param_oid(&WireParam::Array(vec![])), 0);

        let enum_ty = Type::new(
            "status_enum".to_string(),
            999_001,
            Kind::Enum(vec!["pending".to_string(), "running".to_string()]),
            "public".to_string(),
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Str("running".to_string())], &[enum_ty]).unwrap(),
            vec![PgBoundParam::Text("running".to_string())]
        );

        let domain_ty = Type::new(
            "pos_int".to_string(),
            999_002,
            Kind::Domain(Type::INT4),
            "public".to_string(),
        );
        assert_eq!(
            bind_pg_params(&[WireParam::Int(7)], &[domain_ty]).unwrap(),
            vec![PgBoundParam::Int4(7)]
        );
    }

    #[test]
    fn pg_unnamed_params_and_prepare_threshold_policy() {
        assert!(!should_prepare_for_hits(None, 0));
        assert!(!should_prepare_for_hits(None, 100));
        assert!(should_prepare_for_hits(Some(0), 0));
        assert!(!should_prepare_for_hits(Some(3), 0));
        assert!(!should_prepare_for_hits(Some(3), 2));
        assert!(should_prepare_for_hits(Some(3), 3));
        assert!(should_prepare_for_hits(Some(3), 4));

        assert_eq!(parse_prepare_threshold(None), Ok(None));
        assert_eq!(parse_prepare_threshold(Some(0)), Ok(Some(0)));
        assert_eq!(parse_prepare_threshold(Some(5)), Ok(Some(5)));
        assert!(parse_prepare_threshold(Some(-1)).is_err());

        let params = vec![
            WireParam::Null,
            WireParam::Bool(true),
            WireParam::Int(7),
            WireParam::Int(100_000),
            WireParam::Int(5_000_000_000),
            WireParam::Float(1.5),
            WireParam::Str("hello".to_string()),
            WireParam::Bytes(vec![1, 2, 3]),
            WireParam::Array(vec![WireParam::Int(1), WireParam::Int(2)]),
            WireParam::Array(vec![WireParam::Int(5_000_000_000)]),
        ];
        let encoded = encode_wire_params_unnamed(&params).unwrap();
        assert_eq!(encoded.len(), params.len());
        assert_eq!(encoded[0].1.oid(), 0);
        assert_eq!(encoded[1].1, Type::BOOL);
        assert_eq!(encoded[2].1, Type::INT2);
        assert_eq!(encoded[3].1, Type::INT4);
        assert_eq!(encoded[4].1, Type::INT8);
        assert_eq!(encoded[5].1, Type::FLOAT8);
        assert_eq!(encoded[6].1.oid(), 0);
        assert!(matches!(encoded[6].0.encode_format(&encoded[6].1), Format::Text));
        assert_eq!(encoded[7].1, Type::BYTEA);
        assert_eq!(encoded[8].1.oid(), 0);
        assert!(matches!(encoded[8].0.encode_format(&encoded[8].1), Format::Text));
        assert_eq!(encoded[9].1, Type::INT8_ARRAY);

        let untyped = encode_wire_params_untyped_text(&params).unwrap();
        assert_eq!(untyped.len(), params.len());
        assert_eq!(untyped[2].1.oid(), 0);
        assert!(matches!(untyped[2].0.encode_format(&untyped[2].1), Format::Text));
    }

    #[test]
    fn wire_pool_pid_mismatch_forgets_parent_state_and_updates_owner_pid() {
        let mut pool = WireConnectionPool::default();
        assert_eq!(pool.owner_pid, std::process::id());
        pool.owner_pid = std::process::id().wrapping_add(1);
        pool.ensure_current_pid();
        assert_eq!(pool.owner_pid, std::process::id());
        assert!(pool.sqlite.is_empty());
        assert!(pool.postgres.is_empty());

        pool.owner_pid = std::process::id().wrapping_add(2);
        pool.reset_after_fork();
        assert_eq!(pool.owner_pid, std::process::id());
        assert!(pool.sqlite.is_empty());
        assert!(pool.postgres.is_empty());
    }

    #[test]
    fn native_sqlite_dj61_uuid_and_bit_agg_functions() {
        let conn = open_sqlite(":memory:", OpenFlags::default()).unwrap();
        register_native_sqlite_dj61_functions(&conn).unwrap();

        let u4: String = conn.query_row("SELECT UUIDV4()", [], |r| r.get(0)).unwrap();
        assert_eq!(u4.len(), 32);
        assert_eq!(&u4[12..13], "4");
        assert!(matches!(&u4[16..17], "8" | "9" | "a" | "b"));

        let u7a: String = conn.query_row("SELECT UUIDV7()", [], |r| r.get(0)).unwrap();
        let u7b: String = conn.query_row("SELECT UUIDV7()", [], |r| r.get(0)).unwrap();
        assert_eq!(u7a.len(), 32);
        assert_eq!(&u7a[12..13], "7");
        assert!(matches!(&u7a[16..17], "8" | "9" | "a" | "b"));
        assert!(u7b > u7a);

        let (ba, bo, bx): (Option<i64>, Option<i64>, Option<i64>) = conn
            .query_row(
                "SELECT BIT_AND(x), BIT_OR(x), BIT_XOR(x) FROM (SELECT 6 AS x UNION ALL SELECT 3 UNION ALL SELECT NULL)",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!((ba, bo, bx), (Some(2), Some(7), Some(5)));

        let (ea, eo, ex): (Option<i64>, Option<i64>, Option<i64>) = conn
            .query_row(
                "SELECT BIT_AND(x), BIT_OR(x), BIT_XOR(x) FROM (SELECT NULL AS x WHERE 0)",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!((ea, eo, ex), (None, None, None));
    }
}
