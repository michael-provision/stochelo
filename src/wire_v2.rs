use std::collections::HashMap;
#[cfg(feature = "python")]
use std::error::Error as StdError;
#[cfg(any(feature = "python", test))]
use std::future::Future;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, LazyLock, Mutex, RwLock};
#[cfg(any(feature = "python", test))]
use std::task::Poll;
use std::time::{Duration, Instant};

#[cfg(feature = "python")]
use futures_util::TryStreamExt;
#[cfg(any(feature = "python", test))]
use postgres::types::private::BytesMut;
use postgres::types::ToSql;
#[cfg(feature = "python")]
use postgres::types::{to_sql_checked, IsNull, Type};
use postgres::Row as PgRow;
#[cfg(feature = "python")]
use pyo3::types::{PyAnyMethods, PyTupleMethods};
#[cfg(feature = "python")]
use rusqlite::backup::{Backup as SqliteBackup, StepResult as SqliteBackupStepResult};
#[cfg(feature = "python")]
use rusqlite::limits::Limit;
#[cfg(feature = "python")]
use rusqlite::serialize::OwnedData as SqliteOwnedData;
#[cfg(feature = "python")]
use rusqlite::DatabaseName as SqliteDatabaseName;
#[cfg(any(feature = "python", test))]
use rusqlite::{params_from_iter, Connection as SqliteConnection, ErrorCode as RusqliteErrorCode, OpenFlags};
use tokio::runtime::Runtime as TokioRuntime;
use tokio::sync::{Mutex as TokioMutex, Semaphore};
#[cfg(feature = "python")]
use tokio_postgres::SimpleQueryMessage;
use tokio_postgres::{Client as AsyncPgClient, Statement as AsyncPgStatement};

use crate::pg_tls::connect_tokio_postgres;
#[cfg(feature = "python")]
use crate::pg_tls::PgConnectError;
#[cfg(test)]
pub(crate) use crate::wire_exec::decode_pg_binary_array_1d;
#[cfg(any(feature = "python", test))]
pub(crate) use crate::wire_exec::encode_pg_numeric_str;
#[cfg(feature = "python")]
use crate::wire_exec::{
    days_from_civil, decode_pg_binary_array_nd, decode_pg_binary_hstore, decode_pg_binary_range,
    decode_pg_binary_tsvector, encode_pg_binary_array_nd, encode_pg_binary_hstore,
    encode_pg_binary_range, encode_pg_inet, encode_pg_numeric_vec, format_pg_hstore_text,
    format_pg_inet, format_pg_range_text_wire, is_pg_prepare_type_mismatch, is_valid_ymd,
    parse_iso_date, parse_iso_datetime,
    parse_iso_time, parse_prepare_threshold, parse_uuid_bytes, pg_days_to_ymd, pg_interval_to_dsu,
    pg_micros_to_ymdhmsu, pg_range_subtype, pg_type_from_hint_oid, push_pg_array_text_str,
    ymdhmsu_to_pg_micros, PgRawBytes, PgUnnamedParam, MICROS_PER_DAY,
};
use crate::wire_exec::{
    bind_pg_params, build_pg_prepare_types, can_retry_pg_text_equality, encode_wire_params_unnamed,
    encode_wire_params_untyped_text, infer_wire_param_oid, infer_wire_param_oids,
    rewrite_django_sql, should_prepare_for_hits, WireDialect,
    WireError, WireParam,
};

#[cfg(any(feature = "python", test))]
pub(crate) async fn pipeline_ordered<F1, F2, O1, O2>(f1: F1, f2: F2) -> (O1, O2)
where
    F1: Future<Output = O1>,
    F2: Future<Output = O2>,
{
    let mut f1 = std::pin::pin!(f1);
    let mut f2 = std::pin::pin!(f2);
    let mut o1: Option<O1> = None;
    let mut o2: Option<O2> = None;
    std::future::poll_fn(|cx| {
        if o1.is_none() {
            if let Poll::Ready(v) = f1.as_mut().poll(cx) {
                o1 = Some(v);
            }
        }
        if o2.is_none() {
            if let Poll::Ready(v) = f2.as_mut().poll(cx) {
                o2 = Some(v);
            }
        }
        if o1.is_some() && o2.is_some() {
            Poll::Ready((o1.take().unwrap(), o2.take().unwrap()))
        } else {
            Poll::Pending
        }
    })
    .await
}

#[cfg(any(feature = "python", test))]
const MAX_CACHED_STMTS: usize = 512;
const DEFAULT_MAX_PREPARED_STATEMENTS: usize = 256;
const DEFAULT_ASYNC_POOL_MAX_SIZE: usize = 16;
const DEFAULT_ASYNC_POOL_IDLE_TIMEOUT_SECS: f64 = 300.0;
const DEFAULT_ASYNC_POOL_MAX_LIFETIME_SECS: f64 = 3600.0;
const DEFAULT_ASYNC_POOL_ACQUIRE_TIMEOUT_SECS: f64 = 30.0;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct AsyncPgPoolConfig {
    pub max_size: usize,
    pub idle_timeout_secs: Option<f64>,
    pub max_lifetime_secs: Option<f64>,
    pub acquire_timeout_secs: Option<f64>,
}

impl Default for AsyncPgPoolConfig {
    fn default() -> Self {
        Self {
            max_size: DEFAULT_ASYNC_POOL_MAX_SIZE,
            idle_timeout_secs: Some(DEFAULT_ASYNC_POOL_IDLE_TIMEOUT_SECS),
            max_lifetime_secs: Some(DEFAULT_ASYNC_POOL_MAX_LIFETIME_SECS),
            acquire_timeout_secs: Some(DEFAULT_ASYNC_POOL_ACQUIRE_TIMEOUT_SECS),
        }
    }
}

pub fn validate_async_pool_config(
    max_size: usize,
    idle_timeout_secs: Option<f64>,
    max_lifetime_secs: Option<f64>,
    acquire_timeout_secs: Option<f64>,
) -> Result<AsyncPgPoolConfig, String> {
    if max_size < 1 {
        return Err("max_size must be >= 1".to_string());
    }
    for (name, opt) in [
        ("idle_timeout_secs", idle_timeout_secs),
        ("max_lifetime_secs", max_lifetime_secs),
        ("acquire_timeout_secs", acquire_timeout_secs),
    ] {
        if let Some(secs) = opt
            && (!secs.is_finite() || secs <= 0.0)
        {
            return Err(format!("{name} must be a positive finite number or None"));
        }
    }
    Ok(AsyncPgPoolConfig {
        max_size,
        idle_timeout_secs,
        max_lifetime_secs,
        acquire_timeout_secs,
    })
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct AsyncPgPoolStatsSnapshot {
    pub max_size: usize,
    pub idle_connections: usize,
    pub in_use_connections: usize,
    pub total_connects: u64,
    pub total_checkouts: u64,
    pub total_idle_evictions: u64,
    pub total_lifetime_evictions: u64,
    pub total_acquire_timeouts: u64,
}

#[cfg(any(feature = "python", test))]
fn skip_empty_sql_statements(sql: &str) -> &str {
    let mut sql = trim_sql_comments(sql);
    while let Some(rest) = sql.strip_prefix(';') {
        sql = trim_sql_comments(rest);
    }
    sql
}

#[cfg(any(feature = "python", test))]
pub(crate) fn has_multiple_sql_statements(sql: &str) -> bool {
    if !sql.contains(';') {
        return false;
    }
    let sql = skip_empty_sql_statements(sql);
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        let b = bytes[i];
        if matches!(b, b'\'' | b'"' | b'`' | b'[') {
            let q = if b == b'[' { b']' } else { b };
            i += 1;
            while i < len {
                if bytes[i] == q {
                    if i + 1 < len && bytes[i + 1] == q {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            i += 2;
            while i + 1 < len && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                i += 1;
            }
            i = (i + 2).min(len);
        } else if b == b';' {
            i += 1;
            if trim_sql_comments(&sql[i..]).is_empty() {
                return false;
            }
            if let Ok(prefix) = std::ffi::CString::new(&bytes[..i])
                && unsafe { rusqlite::ffi::sqlite3_complete(prefix.as_ptr()) } != 0
            {
                return true;
            }
        } else {
            i += 1;
        }
    }
    false
}

fn trim_sql_comments(sql: &str) -> &str {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        let b = bytes[i];
        if b.is_ascii_whitespace() {
            i += 1;
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            i += 2;
            while i + 1 < len && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                i += 1;
            }
            i = if i + 1 < len { i + 2 } else { len };
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            if i < len {
                i += 1;
            }
        } else {
            break;
        }
    }
    &sql[i..]
}

pub(crate) fn first_sql_keyword(sql: &str) -> &str {
    let trimmed = trim_sql_comments(sql);
    let end = trimmed
        .find(|c: char| c.is_ascii() && !(c.is_ascii_alphanumeric() || matches!(c, '_' | '$')))
        .unwrap_or(trimmed.len());
    &trimmed[..end]
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_dml_keyword(kw: &str) -> bool {
    kw.eq_ignore_ascii_case("INSERT")
        || kw.eq_ignore_ascii_case("UPDATE")
        || kw.eq_ignore_ascii_case("DELETE")
        || kw.eq_ignore_ascii_case("REPLACE")
}

#[cfg(any(feature = "python", test))]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum PgTransactionCommand {
    Begin,
    Finish { rollback: bool, chain: bool },
    RollbackTo,
}

#[cfg(any(feature = "python", test))]
fn pg_transaction_command(sql: &str) -> Option<PgTransactionCommand> {
    let (kw, mut pos) = read_pg_keyword(sql, 0)?;
    let mut next = || {
        let (word, end) = read_pg_keyword(sql, pos).unwrap_or(("", pos));
        pos = end;
        word
    };
    if kw.eq_ignore_ascii_case("BEGIN")
        || (kw.eq_ignore_ascii_case("START") && next().eq_ignore_ascii_case("TRANSACTION"))
    {
        return Some(PgTransactionCommand::Begin);
    }
    let rollback = kw.eq_ignore_ascii_case("ROLLBACK") || kw.eq_ignore_ascii_case("ABORT");
    if !rollback && !kw.eq_ignore_ascii_case("COMMIT") && !kw.eq_ignore_ascii_case("END") {
        return None;
    }
    let mut word = next();
    if word.eq_ignore_ascii_case("PREPARED") {
        return None;
    }
    if word.eq_ignore_ascii_case("WORK") || word.eq_ignore_ascii_case("TRANSACTION") {
        word = next();
    }
    if rollback && word.eq_ignore_ascii_case("TO") {
        return Some(PgTransactionCommand::RollbackTo);
    }
    let chain = word.eq_ignore_ascii_case("AND") && next().eq_ignore_ascii_case("CHAIN");
    Some(PgTransactionCommand::Finish { rollback, chain })
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_rollback_to_savepoint(sql: &str) -> bool {
    pg_transaction_command(sql) == Some(PgTransactionCommand::RollbackTo)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_cacheable_sqlite_dbapi_keyword(kw: &str) -> bool {
    kw.eq_ignore_ascii_case("SELECT")
        || kw.eq_ignore_ascii_case("WITH")
        || kw.eq_ignore_ascii_case("INSERT")
        || kw.eq_ignore_ascii_case("UPDATE")
        || kw.eq_ignore_ascii_case("DELETE")
        || kw.eq_ignore_ascii_case("REPLACE")
        || kw.eq_ignore_ascii_case("BEGIN")
        || kw.eq_ignore_ascii_case("COMMIT")
        || kw.eq_ignore_ascii_case("ROLLBACK")
}

#[cfg(any(feature = "python", test))]
pub(crate) fn invalidates_sqlite_stmt_cache(kw: &str) -> bool {
    kw.eq_ignore_ascii_case("DROP")
        || kw.eq_ignore_ascii_case("PRAGMA")
        || kw.eq_ignore_ascii_case("ALTER")
        || kw.eq_ignore_ascii_case("DETACH")
        || kw.eq_ignore_ascii_case("VACUUM")
}

#[inline]
fn match_pg_dollar_tag(bytes: &[u8], pos: usize) -> Option<usize> {
    let len = bytes.len();
    let mut j = pos + 1;
    if j >= len {
        return None;
    }
    if bytes[j] == b'$' {
        return Some(j + 1);
    }
    let first = bytes[j];
    if first.is_ascii_alphabetic() || first == b'_' || first >= 0x80 {
        j += 1;
        while j < len
            && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_' || bytes[j] >= 0x80)
        {
            j += 1;
        }
        if j < len && bytes[j] == b'$' {
            return Some(j + 1);
        }
    }
    None
}

fn is_pg_client_bind_keyword(kw: &str) -> bool {
    kw.eq_ignore_ascii_case("CREATE")
        || kw.eq_ignore_ascii_case("ALTER")
        || kw.eq_ignore_ascii_case("DROP")
        || kw.eq_ignore_ascii_case("DO")
        || kw.eq_ignore_ascii_case("EXECUTE")
        || kw.eq_ignore_ascii_case("EXPLAIN")
        || kw.eq_ignore_ascii_case("PREPARE")
        || kw.eq_ignore_ascii_case("DEALLOCATE")
        || kw.eq_ignore_ascii_case("SET")
        || kw.eq_ignore_ascii_case("RESET")
        || kw.eq_ignore_ascii_case("GRANT")
        || kw.eq_ignore_ascii_case("REVOKE")
        || kw.eq_ignore_ascii_case("COMMENT")
        || kw.eq_ignore_ascii_case("LOCK")
        || kw.eq_ignore_ascii_case("LISTEN")
        || kw.eq_ignore_ascii_case("UNLISTEN")
        || kw.eq_ignore_ascii_case("NOTIFY")
        || kw.eq_ignore_ascii_case("TRUNCATE")
        || kw.eq_ignore_ascii_case("VACUUM")
        || kw.eq_ignore_ascii_case("ANALYZE")
        || kw.eq_ignore_ascii_case("REINDEX")
        || kw.eq_ignore_ascii_case("CLUSTER")
        || kw.eq_ignore_ascii_case("DISCARD")
        || kw.eq_ignore_ascii_case("LOAD")
        || kw.eq_ignore_ascii_case("SECURITY")
        || kw.eq_ignore_ascii_case("REASSIGN")
        || kw.eq_ignore_ascii_case("REFRESH")
        || kw.eq_ignore_ascii_case("IMPORT")
        || kw.eq_ignore_ascii_case("COPY")
}

pub fn pg_needs_client_side_binding(sql: &str) -> bool {
    pg_needs_client_binding_for_params(sql, false)
}

fn pg_untyped_argument_start(sql: &str, name: &str, end: usize) -> Option<usize> {
    let next = skip_pg_ws_and_comments(sql.as_bytes(), end);
    if sql.as_bytes().get(next) != Some(&b'(') {
        return None;
    }
    matches!(
        name.to_ascii_lowercase().as_str(),
        "select" | "returning" | "row" | "concat" | "concat_ws" | "count" | "format"
            | "num_nulls" | "num_nonnulls"
            | "pg_typeof" | "pg_column_size" | "pg_column_compression" | "pg_collation_for"
            | "pg_column_toast_chunk_id" | "json_build_array" | "jsonb_build_array"
            | "json_build_object" | "jsonb_build_object" | "json_object_agg" | "jsonb_object_agg"
            | "json_object_agg_strict" | "jsonb_object_agg_strict" | "json_object_agg_unique"
            | "jsonb_object_agg_unique" | "json_object_agg_unique_strict" | "jsonb_object_agg_unique_strict"
    )
    .then_some(next + 1)
}

pub(crate) fn pg_needs_client_binding_for_params(sql: &str, has_untyped: bool) -> bool {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    while i < len {
        let b = bytes[i];
        if b.is_ascii_whitespace() || b == b';' {
            i += 1;
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            if i < len {
                i += 1;
            }
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
        } else {
            break;
        }
    }
    let kw_start = i;
    while i < len && (bytes[i].is_ascii_alphabetic() || bytes[i] == b'_') {
        i += 1;
    }
    if i > kw_start && is_pg_client_bind_keyword(&sql[kw_start..i]) {
        return true;
    }
    let mut update_assignment = sql[kw_start..i].eq_ignore_ascii_case("UPDATE");
    if !has_untyped && !update_assignment && !bytes.contains(&b'$') && !bytes.contains(&b';') {
        return false;
    }
    let mut call_depth = 0usize;
    let mut assignment_depth = 0usize;
    let mut j = 0usize;
    let mut saw_semi = false;
    while j < len {
        let b = bytes[j];
        if saw_semi && !b.is_ascii_whitespace() && b != b';' {
            if b == b'-' && j + 1 < len && bytes[j + 1] == b'-' {
                j += 2;
                while j < len && bytes[j] != b'\n' {
                    j += 1;
                }
                if j < len {
                    j += 1;
                }
                continue;
            }
            if b == b'/' && j + 1 < len && bytes[j + 1] == b'*' {
                let mut depth = 1usize;
                j += 2;
                while j < len && depth > 0 {
                    if bytes[j] == b'/' && j + 1 < len && bytes[j + 1] == b'*' {
                        depth += 1;
                        j += 2;
                    } else if bytes[j] == b'*' && j + 1 < len && bytes[j + 1] == b'/' {
                        depth -= 1;
                        j += 2;
                    } else {
                        j += 1;
                    }
                }
                continue;
            }
            return true;
        }
        if b == b'\'' || b == b'"' {
            let q = b;
            j += 1;
            let start = j;
            while j < len {
                if bytes[j] == q {
                    if j + 1 < len && bytes[j + 1] == q {
                        j += 2;
                    } else {
                        j += 1;
                        break;
                    }
                } else {
                    j += 1;
                }
            }
            if has_untyped && call_depth == 0 && q == b'"' && j > start
                && bytes[j - 1] == q
                && let Some(pos) = pg_untyped_argument_start(sql, &sql[start..j - 1], j)
            {
                call_depth = 1;
                j = pos;
            }
        } else if b == b'-' && j + 1 < len && bytes[j + 1] == b'-' {
            j += 2;
            while j < len && bytes[j] != b'\n' {
                j += 1;
            }
            if j < len {
                j += 1;
            }
        } else if b == b'/' && j + 1 < len && bytes[j + 1] == b'*' {
            let mut depth = 1usize;
            j += 2;
            while j < len && depth > 0 {
                if bytes[j] == b'/' && j + 1 < len && bytes[j + 1] == b'*' {
                    depth += 1;
                    j += 2;
                } else if bytes[j] == b'*' && j + 1 < len && bytes[j + 1] == b'/' {
                    depth -= 1;
                    j += 2;
                } else {
                    j += 1;
                }
            }
        } else if b == b'$' {
            if match_pg_dollar_tag(bytes, j).is_some() {
                return true;
            }
            j += 1;
        } else if b == b';' {
            saw_semi = true;
            j += 1;
        } else if update_assignment && assignment_depth == 0 && call_depth == 0 && b == b'=' {
            j += 1;
            let mut pos = skip_pg_ws_and_comments(bytes, j);
            while bytes.get(pos) == Some(&b'(') {
                pos = skip_pg_ws_and_comments(bytes, pos + 1);
            }
            if bytes.get(pos) == Some(&b'%') {
                return true;
            }
        } else if has_untyped && b == b'%' {
            if bytes.get(j + 1) == Some(&b'%') {
                j += 2;
                continue;
            }
            if call_depth > 0 {
                return true;
            }
            let mut next = j + 1;
            if bytes.get(next) == Some(&b'(')
                && let Some(end) = bytes[next..].iter().position(|&ch| ch == b')')
            {
                next += end + 1;
            }
            if matches!(bytes.get(next), Some(b's' | b'b' | b't')) {
                let mut pos = skip_pg_ws_and_comments(bytes, next + 1);
                while bytes.get(pos) == Some(&b')') {
                    pos = skip_pg_ws_and_comments(bytes, pos + 1);
                }
                if read_pg_keyword(sql, pos).is_some_and(|(kw, _)| {
                    kw.eq_ignore_ascii_case("IS")
                        || kw.eq_ignore_ascii_case("ISNULL")
                        || kw.eq_ignore_ascii_case("NOTNULL")
                }) {
                    return true;
                }
                j = next + 1;
            } else {
                j += 1;
            }
        } else if call_depth > 0 {
            match b {
                b'(' => call_depth += 1,
                b')' => call_depth -= 1,
                _ => {}
            }
            j += 1;
        } else if update_assignment && b == b'(' {
            assignment_depth += 1;
            j += 1;
        } else if update_assignment && b == b')' {
            assignment_depth = assignment_depth.saturating_sub(1);
            j += 1;
        } else if (has_untyped || update_assignment) && (b.is_ascii_alphabetic() || b == b'_')
            && let Some((name, end)) = read_pg_keyword(sql, j)
        {
            if update_assignment && assignment_depth == 0 && name.eq_ignore_ascii_case("WHERE") {
                update_assignment = false;
            }
            if has_untyped && let Some(pos) = pg_untyped_argument_start(sql, name, end) {
                call_depth = 1;
                j = pos;
            } else {
                j = end;
            }
        } else {
            j += 1;
        }
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_pg_no_row_ddl_or_control_keyword(kw: &str) -> bool {
    kw.eq_ignore_ascii_case("CREATE")
        || kw.eq_ignore_ascii_case("DROP")
        || kw.eq_ignore_ascii_case("ALTER")
        || kw.eq_ignore_ascii_case("SET")
        || kw.eq_ignore_ascii_case("RESET")
        || kw.eq_ignore_ascii_case("DISCARD")
        || kw.eq_ignore_ascii_case("PREPARE")
        || kw.eq_ignore_ascii_case("DEALLOCATE")
        || kw.eq_ignore_ascii_case("VACUUM")
        || kw.eq_ignore_ascii_case("ANALYZE")
        || kw.eq_ignore_ascii_case("TRUNCATE")
        || kw.eq_ignore_ascii_case("REINDEX")
        || kw.eq_ignore_ascii_case("CLUSTER")
        || kw.eq_ignore_ascii_case("DO")
        || kw.eq_ignore_ascii_case("LOCK")
        || kw.eq_ignore_ascii_case("LISTEN")
        || kw.eq_ignore_ascii_case("UNLISTEN")
        || kw.eq_ignore_ascii_case("NOTIFY")
        || kw.eq_ignore_ascii_case("COMMENT")
        || kw.eq_ignore_ascii_case("GRANT")
        || kw.eq_ignore_ascii_case("REVOKE")
}

fn skip_pg_ws_and_comments(bytes: &[u8], mut i: usize) -> usize {
    let len = bytes.len();
    while i < len {
        let b = bytes[i];
        if b.is_ascii_whitespace() {
            i += 1;
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && !matches!(bytes[i], b'\n' | b'\r') {
                i += 1;
            }
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
        } else {
            break;
        }
    }
    i
}

fn read_pg_keyword(sql: &str, i: usize) -> Option<(&str, usize)> {
    let bytes = sql.as_bytes();
    let pos = skip_pg_ws_and_comments(bytes, i);
    if pos >= bytes.len() {
        return None;
    }
    let b = bytes[pos];
    if !(b.is_ascii_alphabetic() || b == b'_') {
        return None;
    }
    let mut end = pos + 1;
    while end < bytes.len() && (bytes[end].is_ascii_alphanumeric() || bytes[end] == b'_') {
        end += 1;
    }
    Some((&sql[pos..end], end))
}

#[cfg(any(feature = "python", test))]
fn read_pg_ident(bytes: &[u8], i: usize) -> Option<usize> {
    let pos = skip_pg_ws_and_comments(bytes, i);
    if pos >= bytes.len() {
        return None;
    }
    if bytes[pos] == b'"' {
        let mut cur = pos + 1;
        let mut has_char = false;
        while cur < bytes.len() {
            if bytes[cur] == b'"' {
                if cur + 1 < bytes.len() && bytes[cur + 1] == b'"' {
                    has_char = true;
                    cur += 2;
                } else {
                    return if has_char { Some(cur + 1) } else { None };
                }
            } else {
                has_char = true;
                cur += 1;
            }
        }
        return None;
    }
    let b = bytes[pos];
    if !(b.is_ascii_alphabetic() || b == b'_' || b >= 0x80) {
        return None;
    }
    let mut cur = pos + 1;
    while cur < bytes.len()
        && (bytes[cur].is_ascii_alphanumeric()
            || bytes[cur] == b'_'
            || bytes[cur] == b'$'
            || bytes[cur] >= 0x80)
    {
        cur += 1;
    }
    Some(cur)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_pg_alter_sequence_restart_only(stmt: &str) -> bool {
    let bytes = stmt.as_bytes();
    let Some((kw1, after_alter)) = read_pg_keyword(stmt, 0) else {
        return false;
    };
    if !kw1.eq_ignore_ascii_case("ALTER") {
        return false;
    }
    let Some((kw2, mut pos)) = read_pg_keyword(stmt, after_alter) else {
        return false;
    };
    if !kw2.eq_ignore_ascii_case("SEQUENCE") {
        return false;
    }
    let next_start = skip_pg_ws_and_comments(bytes, pos);
    if next_start < bytes.len() && bytes[next_start] != b'"' {
        if let Some((maybe_if, after_if)) = read_pg_keyword(stmt, next_start) {
            if maybe_if.eq_ignore_ascii_case("IF") {
                if let Some((maybe_exists, after_exists)) = read_pg_keyword(stmt, after_if) {
                    if maybe_exists.eq_ignore_ascii_case("EXISTS") {
                        pos = after_exists;
                    }
                }
            }
        }
    }
    let Some(after_ident1) = read_pg_ident(bytes, pos) else {
        return false;
    };
    pos = skip_pg_ws_and_comments(bytes, after_ident1);
    if pos < bytes.len() && bytes[pos] == b'.' {
        let Some(after_ident2) = read_pg_ident(bytes, pos + 1) else {
            return false;
        };
        pos = after_ident2;
    }
    let Some((kw_restart, after_restart)) = read_pg_keyword(stmt, pos) else {
        return false;
    };
    if !kw_restart.eq_ignore_ascii_case("RESTART") {
        return false;
    }
    pos = skip_pg_ws_and_comments(bytes, after_restart);
    let mut require_int = false;
    if pos < bytes.len() && (bytes[pos].is_ascii_alphabetic() || bytes[pos] == b'_') {
        if let Some((kw_with, after_with)) = read_pg_keyword(stmt, pos) {
            if kw_with.eq_ignore_ascii_case("WITH") {
                require_int = true;
                pos = skip_pg_ws_and_comments(bytes, after_with);
            } else {
                return false;
            }
        } else {
            return false;
        }
    }
    if require_int
        || (pos < bytes.len()
            && (bytes[pos] == b'+' || bytes[pos] == b'-' || bytes[pos].is_ascii_digit()))
    {
        if pos < bytes.len() && (bytes[pos] == b'+' || bytes[pos] == b'-') {
            pos += 1;
        }
        let digit_start = pos;
        while pos < bytes.len() && bytes[pos].is_ascii_digit() {
            pos += 1;
        }
        if pos == digit_start {
            return false;
        }
        pos = skip_pg_ws_and_comments(bytes, pos);
    }
    if pos < bytes.len() && bytes[pos] == b';' {
        pos = skip_pg_ws_and_comments(bytes, pos + 1);
    }
    pos == bytes.len()
}

#[cfg(any(feature = "python", test))]
fn find_pg_stmt_end(sql: &str, start: usize) -> usize {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = start;
    let mut atomic_body = false;
    let mut depth = 0usize;
    while i < len {
        let b = bytes[i];
        if b == b';' && depth == 0 {
            if !atomic_body {
                return i;
            }
            i += 1;
            atomic_body = !read_pg_keyword(sql, i).is_some_and(|(kw, _)| kw.eq_ignore_ascii_case("END"));
        } else if b == b'(' {
            depth += 1;
            i += 1;
        } else if b == b')' {
            depth = depth.saturating_sub(1);
            i += 1;
        } else if matches!(b, b'-' | b'/') {
            i = skip_pg_ws_and_comments(bytes, i).max(i + 1);
        } else if matches!(b, b'B' | b'b')
            && (i == start || !is_pg_ident_byte(bytes[i - 1]))
            && let Some((kw, pos)) = read_pg_keyword(sql, i)
            && kw.eq_ignore_ascii_case("BEGIN")
            && let Some((word, after)) = read_pg_keyword(sql, pos)
            && word.eq_ignore_ascii_case("ATOMIC")
            && read_pg_keyword(sql, start).is_some_and(|(kw, _)| kw.eq_ignore_ascii_case("CREATE"))
        {
            atomic_body = !read_pg_keyword(sql, after).is_some_and(|(kw, _)| kw.eq_ignore_ascii_case("END"));
            i = after;
        } else if b == b'\'' || b == b'"' {
            let q = b;
            let escaped = q == b'\''
                && i > 0
                && matches!(bytes[i - 1], b'e' | b'E')
                && (i == 1 || !is_pg_ident_byte(bytes[i - 2]));
            i += 1;
            while i < len {
                if escaped && bytes[i] == b'\\' {
                    i += 2;
                } else if bytes[i] == q {
                    if i + 1 < len && bytes[i + 1] == q {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
        } else if b == b'$' && (i == 0 || !is_pg_ident_byte(bytes[i - 1])) {
            if let Some(tag_end) = match_pg_dollar_tag(bytes, i) {
                let tag = &bytes[i..tag_end];
                i = tag_end;
                while i + tag.len() <= len {
                    if &bytes[i..i + tag.len()] == tag {
                        i += tag.len();
                        break;
                    }
                    i += 1;
                }
            } else {
                i += 1;
            }
        } else {
            i += 1;
        }
    }
    len
}

#[cfg(any(feature = "python", test))]
fn is_pg_ident_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'$' || b >= 0x80
}

#[cfg(any(feature = "python", test))]
fn is_pg_transaction_control_batch(sql: &str) -> bool {
    let Some(stmt) = pg_batch_statements(sql).next() else {
        return false;
    };
    if pg_transaction_command(stmt).is_some() {
        return true;
    }
    read_pg_keyword(stmt, 0).is_some_and(|(kw, pos)| {
        kw.eq_ignore_ascii_case("SAVEPOINT")
            || kw.eq_ignore_ascii_case("RELEASE")
            || kw.eq_ignore_ascii_case("COMMIT")
            || kw.eq_ignore_ascii_case("ROLLBACK")
            || (kw.eq_ignore_ascii_case("PREPARE")
                && read_pg_keyword(stmt, pos)
                    .is_some_and(|(word, _)| word.eq_ignore_ascii_case("TRANSACTION")))
    })
}

#[cfg(any(feature = "python", test))]
fn is_pg_batch(sql: &str) -> bool {
    let bytes = sql.as_bytes();
    sql.contains(';')
        && (bytes.get(skip_pg_ws_and_comments(bytes, 0)) == Some(&b';')
            || pg_batch_statements(sql).nth(1).is_some())
}

#[cfg(any(feature = "python", test))]
fn pg_batch_statements(sql: &str) -> impl Iterator<Item = &str> {
    let bytes = sql.as_bytes();
    let mut pos = 0;
    std::iter::from_fn(move || {
        loop {
            pos = skip_pg_ws_and_comments(bytes, pos);
            match bytes.get(pos)? {
                b';' => pos += 1,
                _ => break,
            }
        }
        let end = find_pg_stmt_end(sql, pos);
        let statement = &sql[pos..end];
        pos = end + 1;
        Some(statement)
    })
}

#[cfg(any(feature = "python", test))]
pub(crate) fn build_pg_nonempty_chunk_sqls(tables: &[String]) -> Vec<(String, usize)> {
    const MAX_COLS_PER_QUERY: usize = 1000;
    let mut chunk_sqls = Vec::with_capacity(tables.len().div_ceil(MAX_COLS_PER_QUERY));
    for chunk in tables.chunks(MAX_COLS_PER_QUERY) {
        let mut sql = String::with_capacity(chunk.len() * 32 + 8);
        sql.push_str("SELECT ");
        for (idx, tbl) in chunk.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            sql.push_str("EXISTS(SELECT 1 FROM ");
            sql.push_str(&quote_pg_savepoint_ident(tbl));
            sql.push(')');
        }
        chunk_sqls.push((sql, chunk.len()));
    }
    chunk_sqls
}

#[cfg(any(feature = "python", test))]
pub(crate) fn build_pg_advanced_seq_direct_chunk_sqls(
    sequences: &[(String, String, i64, u32)],
) -> Vec<(String, usize)> {
    const MAX_COLS_PER_QUERY: usize = 1000;
    let mut chunk_sqls = Vec::with_capacity(sequences.len().div_ceil(MAX_COLS_PER_QUERY));
    for chunk in sequences.chunks(MAX_COLS_PER_QUERY) {
        let mut sql = String::with_capacity(chunk.len() * 84 + 8);
        sql.push_str("SELECT ");
        for (idx, (seq_schema, seq_name, start_val, _)) in chunk.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            sql.push_str("(SELECT is_called IS DISTINCT FROM false OR last_value IS DISTINCT FROM ");
            sql.push_str(&start_val.to_string());
            sql.push_str(" FROM ");
            sql.push_str(&quote_pg_savepoint_ident(seq_schema));
            sql.push('.');
            sql.push_str(&quote_pg_savepoint_ident(seq_name));
            sql.push(')');
        }
        chunk_sqls.push((sql, chunk.len()));
    }
    chunk_sqls
}

#[cfg(any(feature = "python", test))]
pub(crate) fn multi_stmt_invalidates_prepared(sql: &str) -> bool {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut at_stmt_start = true;
    while i < len {
        let b = bytes[i];
        if b.is_ascii_whitespace() {
            i += 1;
        } else if b == b';' {
            at_stmt_start = true;
            i += 1;
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
        } else if b == b'\'' || b == b'"' {
            at_stmt_start = false;
            let q = b;
            i += 1;
            while i < len {
                if bytes[i] == q {
                    if i + 1 < len && bytes[i + 1] == q {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
        } else if b == b'$' {
            at_stmt_start = false;
            if let Some(tag_end) = match_pg_dollar_tag(bytes, i) {
                let tag = &bytes[i..tag_end];
                i = tag_end;
                while i + tag.len() <= len {
                    if &bytes[i..i + tag.len()] == tag {
                        i += tag.len();
                        break;
                    }
                    i += 1;
                }
            } else {
                i += 1;
            }
        } else if at_stmt_start && (b.is_ascii_alphabetic() || b == b'_') {
            let start = i;
            i += 1;
            while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
            }
            let kw = &sql[start..i];
            if kw.eq_ignore_ascii_case("ALTER") {
                let stmt_end = find_pg_stmt_end(sql, start);
                if !is_pg_alter_sequence_restart_only(&sql[start..stmt_end]) {
                    return true;
                }
            } else if kw.eq_ignore_ascii_case("DROP")
                || kw.eq_ignore_ascii_case("DISCARD")
                || kw.eq_ignore_ascii_case("DEALLOCATE")
                || kw.eq_ignore_ascii_case("PREPARE")
                || kw.eq_ignore_ascii_case("DO")
            {
                return true;
            }
            at_stmt_start = false;
        } else {
            at_stmt_start = false;
            i += 1;
        }
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn stmt_keyword_may_change_ddl(kw: &str, sql: &str) -> bool {
    if kw.eq_ignore_ascii_case("ALTER") {
        return !is_pg_alter_sequence_restart_only(sql);
    }
    if kw.eq_ignore_ascii_case("CREATE")
        || kw.eq_ignore_ascii_case("DROP")
        || kw.eq_ignore_ascii_case("DO")
        || kw.eq_ignore_ascii_case("DISCARD")
        || kw.eq_ignore_ascii_case("RESET")
    {
        return true;
    }
    if kw.eq_ignore_ascii_case("SET") {
        return contains_ascii_ignore_case(sql, "search_path")
            || contains_ascii_ignore_case(sql, "role")
            || contains_ascii_ignore_case(sql, "session");
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn multi_stmt_may_change_ddl(sql: &str) -> bool {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut at_stmt_start = true;
    let mut in_set_stmt = false;
    let mut set_stmt_start = 0usize;
    while i < len {
        let b = bytes[i];
        if b.is_ascii_whitespace() {
            i += 1;
        } else if b == b';' {
            if in_set_stmt {
                let slice = &sql[set_stmt_start..i];
                if contains_ascii_ignore_case(slice, "search_path")
                    || contains_ascii_ignore_case(slice, "role")
                    || contains_ascii_ignore_case(slice, "session")
                {
                    return true;
                }
                in_set_stmt = false;
            }
            at_stmt_start = true;
            i += 1;
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
        } else if b == b'\'' || b == b'"' {
            at_stmt_start = false;
            let q = b;
            i += 1;
            while i < len {
                if bytes[i] == q {
                    if i + 1 < len && bytes[i + 1] == q {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
        } else if b == b'$' {
            at_stmt_start = false;
            if let Some(tag_end) = match_pg_dollar_tag(bytes, i) {
                let tag = &bytes[i..tag_end];
                i = tag_end;
                while i + tag.len() <= len {
                    if &bytes[i..i + tag.len()] == tag {
                        i += tag.len();
                        break;
                    }
                    i += 1;
                }
            } else {
                i += 1;
            }
        } else if at_stmt_start && (b.is_ascii_alphabetic() || b == b'_') {
            let start = i;
            i += 1;
            while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
            }
            let kw = &sql[start..i];
            if kw.eq_ignore_ascii_case("ALTER") {
                let stmt_end = find_pg_stmt_end(sql, start);
                if !is_pg_alter_sequence_restart_only(&sql[start..stmt_end]) {
                    return true;
                }
            } else if kw.eq_ignore_ascii_case("CREATE")
                || kw.eq_ignore_ascii_case("DROP")
                || kw.eq_ignore_ascii_case("DO")
                || kw.eq_ignore_ascii_case("DISCARD")
                || kw.eq_ignore_ascii_case("RESET")
            {
                return true;
            }
            if kw.eq_ignore_ascii_case("SET") {
                in_set_stmt = true;
                set_stmt_start = start;
            }
            at_stmt_start = false;
        } else {
            at_stmt_start = false;
            i += 1;
        }
    }
    if in_set_stmt {
        let slice = &sql[set_stmt_start..];
        if contains_ascii_ignore_case(slice, "search_path")
            || contains_ascii_ignore_case(slice, "role")
            || contains_ascii_ignore_case(slice, "session")
        {
            return true;
        }
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn join_sql_flush_batch(sql_list: &[String]) -> String {
    let mut out = String::new();
    for raw in sql_list {
        let trimmed = raw.trim().trim_end_matches(';').trim();
        if trimmed.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push_str("; ");
        }
        out.push_str(trimmed);
    }
    out
}

#[cfg(any(feature = "python", test))]
fn map_sqlite_wire_err(err: rusqlite::Error) -> WireError {
    match &err {
        rusqlite::Error::SqliteFailure(ffi_err, _)
            if ffi_err.code == RusqliteErrorCode::OperationInterrupted =>
        {
            WireError::Interrupted
        }
        rusqlite::Error::SqliteFailure(ffi_err, _)
            if ffi_err.code == RusqliteErrorCode::AuthorizationForStatementDenied =>
        {
            WireError::AuthorizationDenied(err.to_string())
        }
        _ => WireError::QueryFailed(err.to_string()),
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn sqlite_auth_action_to_parts<'a>(
    action: rusqlite::hooks::AuthAction<'a>,
) -> (i32, Option<&'a str>, Option<&'a str>) {
    use rusqlite::ffi as sffi;
    use rusqlite::hooks::{AuthAction, TransactionOperation};

    match action {
        AuthAction::CreateIndex {
            index_name,
            table_name,
        } => (
            sffi::SQLITE_CREATE_INDEX,
            Some(index_name),
            Some(table_name),
        ),
        AuthAction::CreateTable { table_name } => {
            (sffi::SQLITE_CREATE_TABLE, Some(table_name), None)
        }
        AuthAction::CreateTempIndex {
            index_name,
            table_name,
        } => (
            sffi::SQLITE_CREATE_TEMP_INDEX,
            Some(index_name),
            Some(table_name),
        ),
        AuthAction::CreateTempTable { table_name } => {
            (sffi::SQLITE_CREATE_TEMP_TABLE, Some(table_name), None)
        }
        AuthAction::CreateTempTrigger {
            trigger_name,
            table_name,
        } => (
            sffi::SQLITE_CREATE_TEMP_TRIGGER,
            Some(trigger_name),
            Some(table_name),
        ),
        AuthAction::CreateTempView { view_name } => {
            (sffi::SQLITE_CREATE_TEMP_VIEW, Some(view_name), None)
        }
        AuthAction::CreateTrigger {
            trigger_name,
            table_name,
        } => (
            sffi::SQLITE_CREATE_TRIGGER,
            Some(trigger_name),
            Some(table_name),
        ),
        AuthAction::CreateView { view_name } => (sffi::SQLITE_CREATE_VIEW, Some(view_name), None),
        AuthAction::Delete { table_name } => (sffi::SQLITE_DELETE, Some(table_name), None),
        AuthAction::DropIndex {
            index_name,
            table_name,
        } => (sffi::SQLITE_DROP_INDEX, Some(index_name), Some(table_name)),
        AuthAction::DropTable { table_name } => (sffi::SQLITE_DROP_TABLE, Some(table_name), None),
        AuthAction::DropTempIndex {
            index_name,
            table_name,
        } => (
            sffi::SQLITE_DROP_TEMP_INDEX,
            Some(index_name),
            Some(table_name),
        ),
        AuthAction::DropTempTable { table_name } => {
            (sffi::SQLITE_DROP_TEMP_TABLE, Some(table_name), None)
        }
        AuthAction::DropTempTrigger {
            trigger_name,
            table_name,
        } => (
            sffi::SQLITE_DROP_TEMP_TRIGGER,
            Some(trigger_name),
            Some(table_name),
        ),
        AuthAction::DropTempView { view_name } => {
            (sffi::SQLITE_DROP_TEMP_VIEW, Some(view_name), None)
        }
        AuthAction::DropTrigger {
            trigger_name,
            table_name,
        } => (
            sffi::SQLITE_DROP_TRIGGER,
            Some(trigger_name),
            Some(table_name),
        ),
        AuthAction::DropView { view_name } => (sffi::SQLITE_DROP_VIEW, Some(view_name), None),
        AuthAction::Insert { table_name } => (sffi::SQLITE_INSERT, Some(table_name), None),
        AuthAction::Pragma {
            pragma_name,
            pragma_value,
        } => (sffi::SQLITE_PRAGMA, Some(pragma_name), pragma_value),
        AuthAction::Read {
            table_name,
            column_name,
        } => (sffi::SQLITE_READ, Some(table_name), Some(column_name)),
        AuthAction::Select => (sffi::SQLITE_SELECT, None, None),
        AuthAction::Transaction { operation } => {
            let op_str = match operation {
                TransactionOperation::Begin => Some("BEGIN"),
                TransactionOperation::Release => Some("RELEASE"),
                TransactionOperation::Rollback => Some("ROLLBACK"),
                TransactionOperation::Unknown => Some("COMMIT"),
                _ => None,
            };
            (sffi::SQLITE_TRANSACTION, op_str, None)
        }
        AuthAction::Update {
            table_name,
            column_name,
        } => (sffi::SQLITE_UPDATE, Some(table_name), Some(column_name)),
        AuthAction::Attach { filename } => (sffi::SQLITE_ATTACH, Some(filename), None),
        AuthAction::Detach { database_name } => (sffi::SQLITE_DETACH, Some(database_name), None),
        AuthAction::AlterTable {
            database_name,
            table_name,
        } => (
            sffi::SQLITE_ALTER_TABLE,
            Some(database_name),
            Some(table_name),
        ),
        AuthAction::Reindex { index_name } => (sffi::SQLITE_REINDEX, Some(index_name), None),
        AuthAction::Analyze { table_name } => (sffi::SQLITE_ANALYZE, Some(table_name), None),
        AuthAction::CreateVtable {
            table_name,
            module_name,
        } => (
            sffi::SQLITE_CREATE_VTABLE,
            Some(table_name),
            Some(module_name),
        ),
        AuthAction::DropVtable {
            table_name,
            module_name,
        } => (
            sffi::SQLITE_DROP_VTABLE,
            Some(table_name),
            Some(module_name),
        ),
        AuthAction::Function { function_name } => (sffi::SQLITE_FUNCTION, None, Some(function_name)),
        AuthAction::Savepoint {
            operation,
            savepoint_name,
        } => {
            let op_str = match operation {
                TransactionOperation::Begin => Some("BEGIN"),
                TransactionOperation::Release => Some("RELEASE"),
                TransactionOperation::Rollback => Some("ROLLBACK"),
                _ => None,
            };
            (sffi::SQLITE_SAVEPOINT, op_str, Some(savepoint_name))
        }
        AuthAction::Recursive => (sffi::SQLITE_RECURSIVE, None, None),
        AuthAction::Unknown { code, arg1, arg2 } => (code, arg1, arg2),
        _ => (-1, None, None),
    }
}

#[cfg(feature = "python")]
mod sqlite_cursor;

#[cfg(any(feature = "python", test))]
struct SqliteSessionCore {
    owner_pid: u32,
    #[cfg(feature = "python")]
    conn: Option<sqlite_cursor::SessionDb>,
    #[cfg(not(feature = "python"))]
    conn: Option<SqliteConnection>,
    sql_cache: std::cell::RefCell<HashMap<String, (String, usize)>>,
    #[cfg(feature = "python")]
    scratch_sql: std::cell::RefCell<String>,
    isolation_level: Option<String>,
}

#[cfg(any(feature = "python", test))]
impl Drop for SqliteSessionCore {
    fn drop(&mut self) {
        if std::process::id() != self.owner_pid {
            self.discard_inherited_after_fork();
        }
    }
}

#[cfg(any(feature = "python", test))]
impl SqliteSessionCore {
    fn discard_inherited_after_fork(&mut self) {
        if std::process::id() != self.owner_pid {
            if let Some(c) = self.conn.take() {
                std::mem::forget(c);
            }
            self.sql_cache.get_mut().clear();
        }
    }

    fn open(path: &str, uri: bool, timeout_ms: u64) -> Result<Self, rusqlite::Error> {
        let mut flags = OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        if uri {
            flags |= OpenFlags::SQLITE_OPEN_URI;
        }
        let conn = if path == ":memory:" {
            SqliteConnection::open_in_memory_with_flags(flags)?
        } else {
            SqliteConnection::open_with_flags(path, flags)?
        };
        conn.busy_timeout(Duration::from_millis(timeout_ms))?;
        crate::wire_exec::register_native_sqlite_dj61_functions(&conn)?;
        conn.set_prepared_statement_cache_capacity(MAX_CACHED_STMTS);
        Ok(Self {
            owner_pid: std::process::id(),
            #[cfg(feature = "python")]
            conn: Some(conn.into()),
            #[cfg(not(feature = "python"))]
            conn: Some(conn),
            sql_cache: Default::default(),
            #[cfg(feature = "python")]
            scratch_sql: std::cell::RefCell::new(String::with_capacity(256)),
            isolation_level: Some(String::new()),
        })
    }

    #[cfg(test)]
    fn conn_mut(&mut self) -> Result<&mut SqliteConnection, WireError> {
        let conn = self
            .conn
            .as_mut()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        #[cfg(feature = "python")]
        return conn.exclusive().ok_or(WireError::CoercionFailed);
        #[cfg(not(feature = "python"))]
        Ok(conn)
    }

    #[cfg(feature = "python")]
    fn maybe_begin_implicit_tx(
        conn: &SqliteConnection,
        isolation_level: Option<&str>,
        sql: &str,
    ) -> Result<(), rusqlite::Error> {
        let Some(iso) = isolation_level else {
            return Ok(());
        };
        let kw = first_sql_keyword(sql);
        if !is_dml_keyword(kw) {
            return Ok(());
        }
        if conn.is_autocommit() {
            if iso.is_empty() {
                let mut stmt = conn.prepare_cached("BEGIN")?;
                stmt.raw_execute()?;
            } else {
                let begin_sql = format!("BEGIN {iso}");
                let mut stmt = conn.prepare_cached(&begin_sql)?;
                stmt.raw_execute()?;
            }
        }
        Ok(())
    }

    fn begin_tx(&self, mode: Option<&str>) -> Result<(), rusqlite::Error> {
        let Some(conn) = self.conn.as_ref() else {
            return Ok(());
        };
        match mode {
            None | Some("") => {
                let mut stmt = conn.prepare_cached("BEGIN")?;
                stmt.raw_execute()?;
            }
            Some("DEFERRED") => {
                let mut stmt = conn.prepare_cached("BEGIN DEFERRED")?;
                stmt.raw_execute()?;
            }
            Some("IMMEDIATE") => {
                let mut stmt = conn.prepare_cached("BEGIN IMMEDIATE")?;
                stmt.raw_execute()?;
            }
            Some("EXCLUSIVE") => {
                let mut stmt = conn.prepare_cached("BEGIN EXCLUSIVE")?;
                stmt.raw_execute()?;
            }
            Some(other) => {
                let begin_sql = format!("BEGIN {other}");
                let mut stmt = conn.prepare_cached(&begin_sql)?;
                stmt.raw_execute()?;
            }
        }
        Ok(())
    }

    fn commit_tx(&self) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_ref()
            && !conn.is_autocommit()
        {
            let mut stmt = conn.prepare_cached("COMMIT")?;
            stmt.raw_execute()?;
        }
        Ok(())
    }

    fn rollback_tx(&self) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_ref()
            && !conn.is_autocommit()
        {
            let mut stmt = conn.prepare_cached("ROLLBACK")?;
            stmt.raw_execute()?;
        }
        Ok(())
    }

    fn execute_control_sql(&self, sql: &str) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_ref() {
            conn.execute_batch(sql)?;
        }
        Ok(())
    }

    fn rewrite_cached<'a>(
        sql_cache: &'a mut HashMap<String, (String, usize)>,
        django_sql: &str,
    ) -> &'a (String, usize) {
        if !sql_cache.contains_key(django_sql) {
            if sql_cache.len() >= MAX_CACHED_STMTS {
                sql_cache.clear();
            }
            let rewritten = rewrite_django_sql(django_sql, WireDialect::Sqlite);
            sql_cache.insert(django_sql.to_owned(), rewritten);
        }
        sql_cache.get(django_sql).expect("inserted")
    }

    #[allow(dead_code)]
    fn with_wire_rows<T, F>(
        &self,
        django_sql: &str,
        params: &[WireParam],
        mut f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        let Self {
            conn, sql_cache, ..
        } = self;
        let conn = conn
            .as_ref()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let mut cache = sql_cache.try_borrow_mut().map_err(|_| WireError::CoercionFailed)?;
        let (sqlite_sql, expected_params) = if let Some(hit) = cache.get(django_sql) {
            hit
        } else {
            Self::rewrite_cached(&mut cache, django_sql)
        };
        if *expected_params != params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let mut stmt = conn
            .prepare_cached(sqlite_sql)
            .map_err(map_sqlite_wire_err)?;
        drop(cache);
        let mut rows = stmt
            .query(params_from_iter(params.iter()))
            .map_err(map_sqlite_wire_err)?;
        f(&mut rows)
    }

    #[cfg(feature = "python")]
    fn with_wire_rows_py<T, F>(
        &self,
        django_sql: &str,
        params: &pyo3::Bound<'_, pyo3::types::PyTuple>,
        mut f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        let Self {
            conn, sql_cache, ..
        } = self;
        let conn = conn
            .as_ref()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let mut cache = sql_cache.try_borrow_mut().map_err(|_| WireError::CoercionFailed)?;
        let (sqlite_sql, expected_params) = if let Some(hit) = cache.get(django_sql) {
            hit
        } else {
            Self::rewrite_cached(&mut cache, django_sql)
        };
        if *expected_params != params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let mut stmt = conn
            .prepare_cached(sqlite_sql)
            .map_err(map_sqlite_wire_err)?;
        drop(cache);
        if params.is_empty() {
            stmt.clear_bindings();
        } else {
            crate::wire_exec::py_wire::bind_sqlite_wire_params_py(&mut stmt, params)?;
        }
        let mut rows = stmt.raw_query();
        f(&mut rows)
    }

    #[cfg(feature = "python")]
    fn with_direct_sqlite_rows_sql_params<T, F>(
        &self,
        py: pyo3::Python<'_>,
        sqlite_sql: &str,
        expected_params: usize,
        sql_params: &[crate::ir::SqlParam],
        opaque_values: &[pyo3::Py<pyo3::PyAny>],
        sqlite_tz_is_utc: bool,
        mut f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        if expected_params != sql_params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let conn = self
            .conn
            .as_ref()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let mut stmt = conn
            .prepare_cached(sqlite_sql)
            .map_err(map_sqlite_wire_err)?;
        if sql_params.is_empty() {
            stmt.clear_bindings();
        } else {
            crate::plan_exec::py_plan_exec::bind_sqlite_sql_params(
                py,
                &mut stmt,
                sql_params,
                opaque_values,
                sqlite_tz_is_utc,
            )?;
        }
        let mut rows = stmt.raw_query();
        f(&mut rows)
    }

    #[cfg(feature = "python")]
    fn with_get_pk_rows<T, F>(
        &self,
        py: pyo3::Python<'_>,
        table: &str,
        pk_col: &str,
        select_cols: &pyo3::Bound<'_, pyo3::PyAny>,
        pk_val: &pyo3::Bound<'_, pyo3::PyAny>,
        sqlite_tz_is_utc: bool,
        mut f: F,
    ) -> Result<T, WireError>
    where
        F: FnMut(&mut rusqlite::Rows<'_>) -> Result<T, WireError>,
    {
        let pk_is_null = pk_val.is_none();
        let Self {
            conn, scratch_sql, ..
        } = self;
        let conn = conn
            .as_ref()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let mut scratch_sql = scratch_sql.try_borrow_mut().map_err(|_| WireError::CoercionFailed)?;
        crate::plan_exec::py_plan_exec::build_get_pk_sql_from_py(
            &mut scratch_sql,
            table,
            pk_col,
            select_cols,
            WireDialect::Sqlite,
            pk_is_null,
        )?;
        let mut stmt = conn
            .prepare_cached(scratch_sql.as_str())
            .map_err(map_sqlite_wire_err)?;
        drop(scratch_sql);
        stmt.clear_bindings();
        if !pk_is_null {
            if let Err(err) = crate::plan_exec::py_plan_exec::bind_sqlite_plan_param_one(
                py,
                &mut stmt,
                1,
                pk_val,
                sqlite_tz_is_utc,
            ) {
                stmt.clear_bindings();
                return Err(err);
            }
        }
        let mut rows = stmt.raw_query();
        f(&mut rows)
    }
}

#[cfg(feature = "python")]
pub(crate) type PgColDesc = (
    String,
    u32,
    Option<i32>,
    Option<i32>,
    Option<i32>,
    Option<i32>,
);

#[cfg(any(feature = "python", test))]
pub(crate) fn pg_type_internal_size(oid: u32) -> Option<i32> {
    match oid {
        16 | 18 => Some(1),
        21 => Some(2),
        23 | 24 | 26 | 28 | 29 | 700 | 1082 | 2202..=2206 | 3734 | 3769 | 4089 | 4096 | 4191 => {
            Some(4)
        }
        27 | 829 => Some(6),
        20 | 701 | 774 | 790 | 1083 | 1114 | 1184 | 3220 | 5069 => Some(8),
        1266 => Some(12),
        600 | 1033 | 1186 | 2950 => Some(16),
        628 | 718 => Some(24),
        601 | 603 => Some(32),
        19 => Some(64),
        _ => None,
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_col_typemod(
    oid: u32,
    type_modifier: i32,
) -> (Option<i32>, Option<i32>, Option<i32>, Option<i32>) {
    let internal_size = pg_type_internal_size(oid);
    match oid {
        1043 | 1042 | 18 => {
            let display_size = if type_modifier >= 4 {
                Some(type_modifier - 4)
            } else {
                None
            };
            (display_size, internal_size, None, None)
        }
        1560 | 1562 => {
            let display_size = if type_modifier >= 0 {
                Some(type_modifier)
            } else {
                None
            };
            (display_size, internal_size, None, None)
        }
        1700 => {
            if type_modifier >= 4 {
                let adjusted = type_modifier - 4;
                let precision = (adjusted >> 16) & 0xFFFF;
                let raw_scale = adjusted & 0xFFFF;
                let scale = if raw_scale >= 0x400 {
                    raw_scale - 0x800
                } else {
                    raw_scale
                };
                (None, internal_size, Some(precision), Some(scale))
            } else {
                (None, internal_size, None, None)
            }
        }
        1083 | 1266 | 1114 | 1184 => {
            let precision = if type_modifier >= 0 {
                Some(type_modifier & 0xFFFF)
            } else {
                None
            };
            (None, internal_size, precision, None)
        }
        1186 => {
            let precision = if type_modifier >= 0 {
                let p = type_modifier & 0xFFFF;
                if p != 0xFFFF {
                    Some(p)
                } else {
                    None
                }
            } else {
                None
            };
            (None, internal_size, precision, None)
        }
        _ => (None, internal_size, None, None),
    }
}

#[cfg(feature = "python")]
fn extract_pg_col_desc(cols: &[tokio_postgres::Column]) -> Vec<PgColDesc> {
    cols.iter()
        .map(|c| {
            let oid = c.type_().oid();
            let (dsize, isize, prec, scale) = decode_pg_col_typemod(oid, c.type_modifier());
            (c.name().to_owned(), oid, dsize, isize, prec, scale)
        })
        .collect()
}

#[cfg(any(feature = "python", test))]
pub(crate) fn contains_ascii_ignore_case(haystack: &str, needle: &str) -> bool {
    let hb = haystack.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() {
        return true;
    }
    if nb.len() > hb.len() {
        return false;
    }
    hb.windows(nb.len())
        .any(|w| w.eq_ignore_ascii_case(nb))
}

#[cfg(any(feature = "python", test))]
pub(crate) fn sql_may_change_timezone(kw: &str, sql: &str, is_multi_stmt: bool) -> bool {
    if contains_ascii_ignore_case(sql, "set_config") {
        return true;
    }
    if kw.eq_ignore_ascii_case("SET") {
        return contains_ascii_ignore_case(sql, "TIME ZONE")
            || contains_ascii_ignore_case(sql, "TIMEZONE");
    }
    if kw.eq_ignore_ascii_case("RESET") {
        return contains_ascii_ignore_case(sql, "TIME ZONE")
            || contains_ascii_ignore_case(sql, "TIMEZONE")
            || contains_ascii_ignore_case(sql, "ALL");
    }
    if kw.eq_ignore_ascii_case("DISCARD") {
        return contains_ascii_ignore_case(sql, "ALL");
    }
    if is_multi_stmt {
        return contains_ascii_ignore_case(sql, "TIME ZONE")
            || contains_ascii_ignore_case(sql, "TIMEZONE")
            || contains_ascii_ignore_case(sql, "RESET ALL")
            || contains_ascii_ignore_case(sql, "DISCARD ALL");
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn scalar_oid_to_array_oid(oid: u32) -> u32 {
    match oid {
        16 => 1000,
        17 => 1001,
        21 => 1005,
        23 => 1007,
        20 => 1016,
        700 => 1021,
        701 => 1022,
        1082 => 1182,
        1083 => 1183,
        1114 => 1115,
        1184 => 1185,
        1186 => 1187,
        1266 => 1270,
        1700 => 1231,
        2950 => 2951,
        _ => 0,
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn widen_pg_int_oid(a: u32, b: u32) -> Option<u32> {
    let rank = |oid: u32| -> Option<u8> {
        match oid {
            21 => Some(0),
            23 => Some(1),
            20 => Some(2),
            1700 => Some(3),
            _ => None,
        }
    };
    let ra = rank(a)?;
    let rb = rank(b)?;
    Some(match ra.max(rb) {
        0 => 21,
        1 => 23,
        2 => 20,
        _ => 1700,
    })
}

const PG_STACK_PARAM_CAP: usize = 16;

enum ParamOids {
    Inline {
        buf: [u32; PG_STACK_PARAM_CAP],
        len: usize,
    },
    Heap(Vec<u32>),
}

impl ParamOids {
    #[inline]
    fn as_slice(&self) -> &[u32] {
        match self {
            Self::Inline { buf, len } => &buf[..*len],
            Self::Heap(v) => v.as_slice(),
        }
    }
}

#[inline]
fn infer_wire_param_oids_inline(params: &[WireParam]) -> ParamOids {
    let len = params.len();
    if len <= PG_STACK_PARAM_CAP {
        let mut buf = [0u32; PG_STACK_PARAM_CAP];
        for (slot, p) in buf.iter_mut().zip(params.iter()) {
            *slot = infer_wire_param_oid(p);
        }
        ParamOids::Inline { buf, len }
    } else {
        ParamOids::Heap(infer_wire_param_oids(params))
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn parse_max_prepared_statements(raw: Option<i64>) -> Result<usize, &'static str> {
    match raw {
        None => Ok(DEFAULT_MAX_PREPARED_STATEMENTS),
        Some(v) if v >= 0 => usize::try_from(v)
            .map_err(|_| "max_prepared_statements must be None or a non-negative integer"),
        Some(_) => Err("max_prepared_statements must be None or a non-negative integer"),
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn is_pg_fatal_sqlstate(code: &str) -> bool {
    matches!(code, "57P01" | "57P02" | "57P03" | "25P03") || code.starts_with("08")
}

#[cfg(feature = "python")]
#[inline]
pub(crate) fn is_pg_fatal_or_transport_err(e: &postgres::Error) -> bool {
    if e.is_closed() {
        return true;
    }
    match e.as_db_error() {
        None => true,
        Some(db_err) => {
            let sev = db_err.severity();
            if sev.eq_ignore_ascii_case("FATAL") || sev.eq_ignore_ascii_case("PANIC") {
                return true;
            }
            is_pg_fatal_sqlstate(db_err.code().code())
        }
    }
}

#[cfg(feature = "python")]
#[inline]
pub(crate) fn is_pg_stale_plan_or_prepare_err(e: &postgres::Error) -> bool {
    is_pg_prepare_type_mismatch(e) || is_pg_stale_plan_err(e)
}

#[cfg(feature = "python")]
fn is_pg_stale_plan_err(e: &postgres::Error) -> bool {
    if is_pg_fatal_or_transport_err(e) {
        return false;
    }
    e.as_db_error().is_some_and(|db| {
        db.where_().is_none()
            && matches!(
                (db.code().code(), db.routine()),
                ("0A000", Some("RevalidateCachedQuery" | "RevalidateCachedPlan"))
                    | ("26000", Some("FetchPreparedStatement" | "exec_bind_message"))
                    | ("42P05", Some("StorePreparedStatement"))
            )
    })
}

#[cfg(feature = "python")]
#[inline]
pub(crate) fn is_pg_no_binary_output_err(e: &postgres::Error) -> bool {
    e.as_db_error().is_some_and(|db_err| {
        db_err.code().code() == "42883"
            && db_err.where_().is_none()
            && db_err
                .message()
                .contains("no binary output function available")
    })
}

#[cfg(feature = "python")]
#[inline]
pub(crate) fn apply_pg_error_state(
    e: &postgres::Error,
    in_tx: &mut bool,
    tx_aborted: &mut bool,
    io_errored: &mut bool,
) {
    if is_pg_fatal_or_transport_err(e) {
        *io_errored = true;
        *in_tx = false;
        *tx_aborted = false;
    } else if *in_tx && e.as_db_error().is_some() {
        *tx_aborted = true;
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn pg_type_has_native_binary_decoder(ty: &postgres::types::Type) -> bool {
    use postgres::types::{Kind as PgKind, Type as PgType};
    if let PgKind::Domain(inner) = ty.kind() {
        return pg_type_has_native_binary_decoder(inner);
    }
    if matches!(ty.kind(), PgKind::Enum(_)) {
        return true;
    }
    if ty.name() == "citext" || ty.name() == "hstore" {
        return true;
    }
    matches!(
        *ty,
        PgType::BOOL
            | PgType::INT2
            | PgType::INT4
            | PgType::INT8
            | PgType::OID
            | PgType::FLOAT4
            | PgType::FLOAT8
            | PgType::TEXT
            | PgType::VARCHAR
            | PgType::BPCHAR
            | PgType::NAME
            | PgType::UNKNOWN
            | PgType::BYTEA
            | PgType::NUMERIC
            | PgType::UUID
            | PgType::DATE
            | PgType::TIME
            | PgType::TIMETZ
            | PgType::TIMESTAMP
            | PgType::TIMESTAMPTZ
            | PgType::INET
            | PgType::CIDR
            | PgType::INTERVAL
            | PgType::JSON
            | PgType::JSONB
            | PgType::TS_VECTOR
            | PgType::INT2_ARRAY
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
            | PgType::NUMERIC_ARRAY
            | PgType::DATE_ARRAY
            | PgType::TIME_ARRAY
            | PgType::TIMESTAMP_ARRAY
            | PgType::TIMESTAMPTZ_ARRAY
            | PgType::INTERVAL_ARRAY
            | PgType::OID_ARRAY
            | PgType::BYTEA_ARRAY
            | PgType::JSON_ARRAY
            | PgType::JSONB_ARRAY
            | PgType::INT4_RANGE
            | PgType::INT8_RANGE
            | PgType::NUM_RANGE
            | PgType::DATE_RANGE
            | PgType::TS_RANGE
            | PgType::TSTZ_RANGE
    )
}

#[cfg(any(feature = "python", test))]
pub(crate) fn format_pg_sql_str_literal(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push('\'');
        }
        out.push(ch);
    }
    out.push('\'');
    out
}

#[cfg(any(feature = "python", test))]
pub(crate) fn render_pg_sql_with_literals(pg_sql: &str, literals: &[String]) -> Option<String> {
    if literals.is_empty() {
        return Some(pg_sql.to_owned());
    }
    let bytes = pg_sql.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(pg_sql.len() + literals.len() * 16);
    let mut i = 0usize;
    while i < len {
        let b = bytes[i];
        if b == b'\'' || b == b'"' {
            let start = i;
            let q = b;
            i += 1;
            while i < len {
                if bytes[i] == q {
                    if i + 1 < len && bytes[i + 1] == q {
                        i += 2;
                    } else {
                        i += 1;
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            out.push_str(&pg_sql[start..i]);
        } else if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            let start = i;
            i += 2;
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            out.push_str(&pg_sql[start..i]);
        } else if b == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
            let start = i;
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if bytes[i] == b'/' && i + 1 < len && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < len && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            out.push_str(&pg_sql[start..i]);
        } else if b == b'$' {
            if let Some(tag_end) = match_pg_dollar_tag(bytes, i) {
                let start = i;
                let tag = &bytes[i..tag_end];
                i = tag_end;
                while i + tag.len() <= len {
                    if &bytes[i..i + tag.len()] == tag {
                        i += tag.len();
                        break;
                    }
                    i += 1;
                }
                out.push_str(&pg_sql[start..i]);
            } else if i + 1 < len && bytes[i + 1].is_ascii_digit() {
                let digit_start = i + 1;
                let mut digit_end = digit_start;
                while digit_end < len && bytes[digit_end].is_ascii_digit() {
                    digit_end += 1;
                }
                let param_idx: usize = pg_sql[digit_start..digit_end].parse().ok()?;
                if param_idx == 0 || param_idx > literals.len() {
                    return None;
                }
                out.push_str(&literals[param_idx - 1]);
                i = digit_end;
            } else {
                out.push('$');
                i += 1;
            }
        } else {
            let start = i;
            i += 1;
            while i < len && !matches!(bytes[i], b'\'' | b'"' | b'-' | b'/' | b'$') {
                i += 1;
            }
            out.push_str(&pg_sql[start..i]);
        }
    }
    Some(out)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_binary_ltree(raw: &[u8]) -> Option<String> {
    let payload = raw.strip_prefix(&[1u8])?;
    std::str::from_utf8(payload).ok().map(str::to_owned)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_binary_vector(raw: &[u8]) -> Option<String> {
    if raw.len() < 4 {
        return None;
    }
    let dim = u16::from_be_bytes([raw[0], raw[1]]) as usize;
    let unused = u16::from_be_bytes([raw[2], raw[3]]);
    if unused != 0 || raw.len() != 4 + dim * 4 {
        return None;
    }
    let mut out = String::with_capacity(dim * 6 + 2);
    out.push('[');
    for idx in 0..dim {
        if idx > 0 {
            out.push(',');
        }
        let off = 4 + idx * 4;
        let v = f32::from_be_bytes([raw[off], raw[off + 1], raw[off + 2], raw[off + 3]]);
        use std::fmt::Write;
        let _ = write!(out, "{v}");
    }
    out.push(']');
    Some(out)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn decode_pg_text_bytea(s: &str) -> Option<Vec<u8>> {
    if let Some(hex) = s.strip_prefix("\\x").or_else(|| s.strip_prefix("\\X")) {
        if !hex.len().is_multiple_of(2) {
            return None;
        }
        let mut out = Vec::with_capacity(hex.len() / 2);
        let bytes = hex.as_bytes();
        let hex_val = |b: u8| -> Option<u8> {
            match b {
                b'0'..=b'9' => Some(b - b'0'),
                b'a'..=b'f' => Some(b - b'a' + 10),
                b'A'..=b'F' => Some(b - b'A' + 10),
                _ => None,
            }
        };
        let mut i = 0;
        while i < bytes.len() {
            let hi = hex_val(bytes[i])?;
            let lo = hex_val(bytes[i + 1])?;
            out.push((hi << 4) | lo);
            i += 2;
        }
        return Some(out);
    }
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\\' {
            if i + 1 < bytes.len() && bytes[i + 1] == b'\\' {
                out.push(b'\\');
                i += 2;
            } else if i + 3 < bytes.len()
                && (b'0'..=b'3').contains(&bytes[i + 1])
                && (b'0'..=b'7').contains(&bytes[i + 2])
                && (b'0'..=b'7').contains(&bytes[i + 3])
            {
                let v = ((bytes[i + 1] - b'0') << 6)
                    | ((bytes[i + 2] - b'0') << 3)
                    | (bytes[i + 3] - b'0');
                out.push(v);
                i += 4;
            } else {
                return None;
            }
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    Some(out)
}

#[cfg(any(feature = "python", test))]
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum PgTextArrayNode {
    Null,
    Scalar(String),
    Array(Vec<PgTextArrayNode>),
}

#[cfg(any(feature = "python", test))]
pub(crate) fn parse_pg_text_array(s: &str) -> Option<PgTextArrayNode> {
    let bytes = s.as_bytes();
    let mut pos = 0usize;
    if bytes.first() == Some(&b'[') {
        let eq = bytes.iter().position(|&b| b == b'=')?;
        pos = eq + 1;
    }
    fn parse_group(s: &str, bytes: &[u8], pos: &mut usize) -> Option<PgTextArrayNode> {
        if *pos >= bytes.len() || bytes[*pos] != b'{' {
            return None;
        }
        *pos += 1;
        let mut items = Vec::new();
        if *pos < bytes.len() && bytes[*pos] == b'}' {
            *pos += 1;
            return Some(PgTextArrayNode::Array(items));
        }
        loop {
            if *pos >= bytes.len() {
                return None;
            }
            if bytes[*pos] == b'{' {
                items.push(parse_group(s, bytes, pos)?);
            } else if bytes[*pos] == b'"' {
                *pos += 1;
                let mut val = String::new();
                let mut closed = false;
                while *pos < bytes.len() {
                    let b = bytes[*pos];
                    if b == b'\\' {
                        *pos += 1;
                        if *pos >= bytes.len() {
                            return None;
                        }
                        let ch = s[*pos..].chars().next()?;
                        val.push(ch);
                        *pos += ch.len_utf8();
                    } else if b == b'"' {
                        *pos += 1;
                        closed = true;
                        break;
                    } else {
                        let ch = s[*pos..].chars().next()?;
                        val.push(ch);
                        *pos += ch.len_utf8();
                    }
                }
                if !closed {
                    return None;
                }
                items.push(PgTextArrayNode::Scalar(val));
            } else {
                let start = *pos;
                while *pos < bytes.len() && bytes[*pos] != b',' && bytes[*pos] != b'}' {
                    *pos += 1;
                }
                let raw = &s[start..*pos];
                if raw.eq_ignore_ascii_case("NULL") {
                    items.push(PgTextArrayNode::Null);
                } else {
                    items.push(PgTextArrayNode::Scalar(raw.to_owned()));
                }
            }
            if *pos >= bytes.len() {
                return None;
            }
            if bytes[*pos] == b',' {
                *pos += 1;
                continue;
            }
            if bytes[*pos] == b'}' {
                *pos += 1;
                return Some(PgTextArrayNode::Array(items));
            }
            return None;
        }
    }
    let node = parse_group(s, bytes, &mut pos)?;
    if pos != bytes.len() {
        return None;
    }
    Some(node)
}

#[cfg(feature = "python")]
enum PgCoreConnectErr {
    Runtime(String),
    Tls(String),
    Pg(postgres::Error),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[cfg_attr(not(any(feature = "python", test)), allow(dead_code))]
pub(crate) enum PgSqlMode {
    Django,
    Dbapi,
    RawNoParam,
    Native,
}

fn is_django_cursor_command(sql: &str, mode: PgSqlMode) -> bool {
    mode == PgSqlMode::Django
        && (sql.starts_with("DECLARE ") || sql.starts_with("FETCH ") || sql.starts_with("CLOSE "))
}

#[cfg(feature = "python")]
struct PgStmtEntry {
    stmt: AsyncPgStatement,
    expected_params: usize,
    col_meta: Arc<Vec<PgColDesc>>,
    col_types: Arc<Vec<postgres::types::Type>>,
    has_text_fallback_cols: bool,
}

struct PgStmtLruNode<T> {
    sql: String,
    mode: PgSqlMode,
    param_oids: Vec<u32>,
    value: T,
    prev: Option<usize>,
    next: Option<usize>,
}

pub(crate) struct PgStmtLru<T> {
    by_sql: HashMap<String, Vec<(PgSqlMode, Vec<u32>, usize)>>,
    nodes: Vec<Option<PgStmtLruNode<T>>>,
    free: Vec<usize>,
    head: Option<usize>,
    tail: Option<usize>,
    len: usize,
    max_entries: usize,
    hit_counts: HashMap<(String, PgSqlMode, Vec<u32>), usize>,
}

impl<T> Default for PgStmtLru<T> {
    fn default() -> Self {
        Self::with_capacity(DEFAULT_MAX_PREPARED_STATEMENTS)
    }
}

#[cfg_attr(not(any(feature = "python", test)), allow(dead_code))]
impl<T> PgStmtLru<T> {
    pub(crate) fn with_capacity(max_entries: usize) -> Self {
        Self {
            by_sql: HashMap::new(),
            nodes: Vec::new(),
            free: Vec::new(),
            head: None,
            tail: None,
            len: 0,
            max_entries,
            hit_counts: HashMap::new(),
        }
    }

    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.len
    }

    #[inline]
    pub(crate) fn max_entries(&self) -> usize {
        self.max_entries
    }

    fn find_slot(&self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) -> Option<usize> {
        let variants = self.by_sql.get(sql)?;
        variants
            .iter()
            .find(|(m, oids, _)| *m == mode && oids.as_slice() == param_oids)
            .map(|(_, _, slot)| *slot)
    }

    pub(crate) fn contains(&self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) -> bool {
        self.find_slot(sql, mode, param_oids).is_some()
    }

    fn unlink(&mut self, slot: usize) {
        let (prev, next) = {
            let node = self.nodes[slot].as_ref().expect("valid lru slot");
            (node.prev, node.next)
        };
        match prev {
            Some(p) => {
                self.nodes[p].as_mut().expect("valid prev").next = next;
            }
            None => {
                self.head = next;
            }
        }
        match next {
            Some(n) => {
                self.nodes[n].as_mut().expect("valid next").prev = prev;
            }
            None => {
                self.tail = prev;
            }
        }
        let node = self.nodes[slot].as_mut().expect("valid lru slot");
        node.prev = None;
        node.next = None;
    }

    fn link_front(&mut self, slot: usize) {
        let old_head = self.head;
        {
            let node = self.nodes[slot].as_mut().expect("valid lru slot");
            node.prev = None;
            node.next = old_head;
        }
        if let Some(h) = old_head {
            self.nodes[h].as_mut().expect("valid head").prev = Some(slot);
        } else {
            self.tail = Some(slot);
        }
        self.head = Some(slot);
    }

    fn move_to_front(&mut self, slot: usize) {
        if self.head == Some(slot) {
            return;
        }
        self.unlink(slot);
        self.link_front(slot);
    }

    pub(crate) fn get_mut(&mut self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) -> Option<&T> {
        let slot = self.find_slot(sql, mode, param_oids)?;
        self.move_to_front(slot);
        self.nodes[slot].as_ref().map(|n| &n.value)
    }

    pub(crate) fn hit_count(&self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) -> usize {
        self.hit_counts
            .get(&(sql.to_owned(), mode, param_oids.to_vec()))
            .copied()
            .unwrap_or(0)
    }

    pub(crate) fn record_hit(&mut self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) {
        if is_django_cursor_command(sql, mode) {
            return;
        }
        let cap = self.max_entries.max(DEFAULT_MAX_PREPARED_STATEMENTS);
        if self.hit_counts.len() >= cap {
            self.hit_counts.clear();
        }
        let key = (sql.to_owned(), mode, param_oids.to_vec());
        let counter = self.hit_counts.entry(key).or_insert(0);
        *counter = counter.saturating_add(1);
    }

    pub(crate) fn evict_lru(&mut self) -> Option<T> {
        let slot = self.tail?;
        self.unlink(slot);
        let node = self.nodes[slot].take().expect("occupied tail slot");
        self.free.push(slot);
        self.len -= 1;
        if let Some(variants) = self.by_sql.get_mut(&node.sql) {
            if let Some(pos) = variants.iter().position(|(m, oids, s)| {
                *s == slot && *m == node.mode && oids.as_slice() == node.param_oids.as_slice()
            }) {
                variants.swap_remove(pos);
            }
            if variants.is_empty() {
                self.by_sql.remove(&node.sql);
            }
        }
        Some(node.value)
    }

    pub(crate) fn evict_to(&mut self, target_len: usize) -> Vec<T> {
        let mut evicted = Vec::new();
        while self.len > target_len {
            if let Some(val) = self.evict_lru() {
                evicted.push(val);
            } else {
                break;
            }
        }
        evicted
    }

    pub(crate) fn set_max_entries(&mut self, max_entries: usize) -> Vec<T> {
        self.max_entries = max_entries;
        if max_entries == 0 {
            self.clear()
        } else {
            self.evict_to(max_entries)
        }
    }

    pub(crate) fn insert_value(
        &mut self,
        sql: &str,
        mode: PgSqlMode,
        param_oids: &[u32],
        value: T,
    ) -> (Option<&T>, Vec<T>) {
        if self.max_entries == 0 {
            return (None, vec![value]);
        }
        if let Some(slot) = self.find_slot(sql, mode, param_oids) {
            let old = std::mem::replace(
                &mut self.nodes[slot].as_mut().expect("valid slot").value,
                value,
            );
            self.move_to_front(slot);
            return (self.nodes[slot].as_ref().map(|n| &n.value), vec![old]);
        }
        let evicted = self.evict_to(self.max_entries.saturating_sub(1));
        let node = PgStmtLruNode {
            sql: sql.to_owned(),
            mode,
            param_oids: param_oids.to_vec(),
            value,
            prev: None,
            next: None,
        };
        let slot = if let Some(idx) = self.free.pop() {
            self.nodes[idx] = Some(node);
            idx
        } else {
            let idx = self.nodes.len();
            self.nodes.push(Some(node));
            idx
        };
        self.link_front(slot);
        self.by_sql
            .entry(sql.to_owned())
            .or_default()
            .push((mode, param_oids.to_vec(), slot));
        self.len += 1;
        (self.nodes[slot].as_ref().map(|n| &n.value), evicted)
    }

    pub(crate) fn clear(&mut self) -> Vec<T> {
        let mut evicted = Vec::with_capacity(self.len);
        for node in self.nodes.drain(..).flatten() {
            evicted.push(node.value);
        }
        self.by_sql.clear();
        self.free.clear();
        self.head = None;
        self.tail = None;
        self.len = 0;
        self.hit_counts.clear();
        evicted
    }
}

#[cfg(feature = "python")]
type PgStmtCache = PgStmtLru<PgStmtEntry>;

#[cfg(feature = "python")]
impl PgStmtCache {
    fn insert(
        &mut self,
        sql: &str,
        mode: PgSqlMode,
        param_oids: &[u32],
        stmt: AsyncPgStatement,
        expected_params: usize,
    ) -> Option<&PgStmtEntry> {
        let col_meta = Arc::new(extract_pg_col_desc(stmt.columns()));
        let col_types: Vec<postgres::types::Type> =
            stmt.columns().iter().map(|c| c.type_().clone()).collect();
        let has_text_fallback_cols = col_types
            .iter()
            .any(|t| !pg_type_has_native_binary_decoder(t));
        let entry = PgStmtEntry {
            stmt,
            expected_params,
            col_meta,
            col_types: Arc::new(col_types),
            has_text_fallback_cols,
        };
        let (inserted, evicted) = self.insert_value(sql, mode, param_oids, entry);
        drop(evicted);
        inserted
    }
}

#[cfg(any(feature = "python", test))]
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum PendingControlOp {
    Savepoint(String),
    Release(String),
}

#[cfg(any(feature = "python", test))]
fn pg_savepoint_sql(name: &str, release_before: Option<&str>) -> String {
    let name = quote_pg_savepoint_ident(name);
    match release_before {
        Some(prev) => format!(
            "RELEASE SAVEPOINT {}; SAVEPOINT {name}",
            quote_pg_savepoint_ident(prev)
        ),
        None => format!("SAVEPOINT {name}"),
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn quote_pg_savepoint_ident(sid: &str) -> String {
    let mut out = String::with_capacity(sid.len() + 2);
    out.push('"');
    for ch in sid.chars() {
        if ch == '"' {
            out.push('"');
        }
        out.push(ch);
    }
    out.push('"');
    out
}

#[cfg(any(feature = "python", test))]
pub(crate) fn format_pending_control_op(op: &PendingControlOp) -> String {
    match op {
        PendingControlOp::Savepoint(sid) => {
            format!("SAVEPOINT {}", quote_pg_savepoint_ident(sid))
        }
        PendingControlOp::Release(sid) => {
            format!("RELEASE SAVEPOINT {}", quote_pg_savepoint_ident(sid))
        }
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn build_pg_control_batch(
    needs_begin: bool,
    begin_sql: &str,
    pending: &[PendingControlOp],
) -> Option<String> {
    if !needs_begin && pending.is_empty() {
        return None;
    }
    let mut sql = String::new();
    if needs_begin {
        sql.push_str(begin_sql);
    }
    for op in pending {
        if !sql.is_empty() {
            sql.push_str("; ");
        }
        sql.push_str(&format_pending_control_op(op));
    }
    Some(sql)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn try_elide_pending_savepoint_commit(
    pending: &mut Vec<PendingControlOp>,
    sid: &str,
) -> bool {
    if matches!(pending.last(), Some(PendingControlOp::Savepoint(s)) if s == sid) {
        pending.pop();
        true
    } else {
        false
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn try_local_savepoint_rollback(
    pending: &mut Vec<PendingControlOp>,
    sid: &str,
) -> bool {
    if let Some(pos) = pending
        .iter()
        .rposition(|op| matches!(op, PendingControlOp::Savepoint(s) if s == sid))
    {
        let has_later_release = pending[pos + 1..]
            .iter()
            .any(|op| matches!(op, PendingControlOp::Release(_)));
        if !has_later_release {
            pending.truncate(pos + 1);
            return true;
        }
    }
    false
}

#[cfg(feature = "python")]
enum PgWireQueryErr {
    Fallback(#[allow(dead_code)] WireError),
    Pg(postgres::Error),
}

#[cfg(feature = "python")]
impl From<WireError> for PgWireQueryErr {
    fn from(err: WireError) -> Self {
        PgWireQueryErr::Fallback(err)
    }
}

#[cfg(feature = "python")]
fn classify_pg_wire_err(in_tx: bool, e: postgres::Error) -> PgWireQueryErr {
    if is_pg_fatal_or_transport_err(&e) {
        return PgWireQueryErr::Pg(e);
    }
    if !in_tx && is_pg_no_binary_output_err(&e) {
        return PgWireQueryErr::Fallback(WireError::UnsupportedColumnType);
    }
    if e.as_db_error().is_some() && (in_tx || !is_pg_prepare_type_mismatch(&e)) {
        PgWireQueryErr::Pg(e)
    } else {
        PgWireQueryErr::Fallback(WireError::QueryFailed(e.to_string()))
    }
}

#[cfg(feature = "python")]
#[derive(Debug, Clone, Copy)]
struct OpenCursorEntry {
    with_hold: bool,
    needs_existence_check: bool,
}

#[cfg(feature = "python")]
struct PgSessionCore {
    owner_pid: u32,
    runtime: std::mem::ManuallyDrop<TokioRuntime>,
    client: Option<AsyncPgClient>,
    conn_handle: Option<tokio::task::JoinHandle<()>>,
    stmts: PgStmtCache,
    prepare_threshold: Option<usize>,
    io_errored: bool,
    autocommit: bool,
    in_tx: bool,
    tx_aborted: bool,
    pending_savepoint_ops: Vec<PendingControlOp>,
    known_savepoints: Vec<String>,
    savepoints_tracked: bool,
    open_cursors: HashMap<String, OpenCursorEntry>,
    server_version: i32,
    timezone_name: String,
    tz_changed_in_tx: bool,
    ddl_changed_in_tx: bool,
    begin_sql: String,
}

#[cfg(feature = "python")]
impl Drop for PgSessionCore {
    fn drop(&mut self) {
        if std::process::id() != self.owner_pid {
            self.discard_inherited_after_fork();
        } else {
            self.stmts.clear();
            self.client = None;
            self.conn_handle = None;
            unsafe {
                std::mem::ManuallyDrop::drop(&mut self.runtime);
            }
        }
    }
}

#[cfg(feature = "python")]
impl PgSessionCore {
    fn discard_inherited_after_fork(&mut self) {
        if std::process::id() != self.owner_pid {
            if let Some(c) = self.client.take() {
                std::mem::forget(c);
            }
            if let Some(h) = self.conn_handle.take() {
                std::mem::forget(h);
            }
            let old_stmts = std::mem::take(&mut self.stmts);
            std::mem::forget(old_stmts);
            self.pending_savepoint_ops.clear();
            self.known_savepoints.clear();
            self.open_cursors.clear();
            self.savepoints_tracked = true;
            self.in_tx = false;
            self.tx_aborted = false;
            self.tz_changed_in_tx = false;
            self.ddl_changed_in_tx = false;
            self.io_errored = true;
        }
    }

    fn connect(
        dsn: &str,
        isolation_level_sql: Option<String>,
        prepare_threshold: Option<usize>,
        max_prepared_statements: usize,
    ) -> Result<Self, PgCoreConnectErr> {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_io()
            .enable_time()
            .build()
            .map_err(|e| PgCoreConnectErr::Runtime(e.to_string()))?;
        let (client, conn_handle) = runtime
            .block_on(connect_tokio_postgres(dsn))
            .map_err(|e| match e {
                PgConnectError::Tls(tls_err) => PgCoreConnectErr::Tls(tls_err.to_string()),
                PgConnectError::Pg(pg_err) => PgCoreConnectErr::Pg(pg_err),
            })?;
        let meta_row = runtime
            .block_on(client.query_typed_one(
                "SELECT current_setting('server_version_num'), current_setting('TimeZone')",
                &[],
            ))
            .map_err(PgCoreConnectErr::Pg)?;
        let ver_str: &str = meta_row.get(0);
        let server_version = ver_str.trim().parse::<i32>().unwrap_or(160000);
        let timezone_name: String = meta_row.get(1);
        let begin_sql = match isolation_level_sql {
            Some(iso) => format!("BEGIN TRANSACTION ISOLATION LEVEL {iso}"),
            None => "BEGIN".to_string(),
        };
        Ok(Self {
            owner_pid: std::process::id(),
            runtime: std::mem::ManuallyDrop::new(runtime),
            client: Some(client),
            conn_handle: Some(conn_handle),
            stmts: PgStmtCache::with_capacity(max_prepared_statements),
            prepare_threshold,
            io_errored: false,
            autocommit: false,
            in_tx: false,
            tx_aborted: false,
            pending_savepoint_ops: Vec::new(),
            known_savepoints: Vec::new(),
            savepoints_tracked: true,
            open_cursors: HashMap::new(),
            server_version,
            timezone_name,
            tz_changed_in_tx: false,
            ddl_changed_in_tx: false,
            begin_sql,
        })
    }

    #[inline]
    fn can_use_prepared_cache(&self) -> bool {
        self.prepare_threshold.is_some() && self.stmts.max_entries() > 0
    }

    fn should_prepare(&self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) -> bool {
        if self.stmts.max_entries() == 0 || is_django_cursor_command(sql, mode) {
            return false;
        }
        if self.stmts.contains(sql, mode, param_oids) {
            return true;
        }
        should_prepare_for_hits(
            self.prepare_threshold,
            self.stmts.hit_count(sql, mode, param_oids),
        )
    }

    fn record_unnamed_hit(&mut self, sql: &str, mode: PgSqlMode, param_oids: &[u32]) {
        if self.can_use_prepared_cache() {
            self.stmts.record_hit(sql, mode, param_oids);
        }
    }

    fn is_usable(&mut self) -> bool {
        if self.io_errored || self.tx_aborted {
            return false;
        }
        if self.conn_handle.as_ref().is_some_and(|h| h.is_finished()) {
            self.io_errored = true;
            return false;
        }
        let Some(client) = self.client.as_ref() else {
            return false;
        };
        if client.is_closed() {
            self.io_errored = true;
            return false;
        }
        match self.runtime.block_on(client.check_connection()) {
            Ok(()) => true,
            Err(e) => {
                if is_pg_fatal_or_transport_err(&e) {
                    self.io_errored = true;
                    self.in_tx = false;
                    self.tx_aborted = false;
                }
                false
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn prepare_and_cache<'a>(
        runtime: &TokioRuntime,
        client: &AsyncPgClient,
        stmts: &'a mut PgStmtCache,
        sql: &str,
        mode: PgSqlMode,
        param_oids: &[u32],
        control_batch: Option<&str>,
        batch_starts_tx: bool,
        in_tx: &mut bool,
        tx_aborted: &mut bool,
        io_errored: &mut bool,
        allow_text_equality_retry: bool,
    ) -> Result<&'a PgStmtEntry, Result<(usize, usize), postgres::Error>> {
        if stmts.contains(sql, mode, param_oids) {
            if let Some(csql) = control_batch {
                match runtime.block_on(client.batch_execute(csql)) {
                    Ok(()) => {
                        if batch_starts_tx {
                            *in_tx = true;
                        }
                    }
                    Err(e) => {
                        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                        return Err(Err(e));
                    }
                }
            }
            return Ok(stmts.get_mut(sql, mode, param_oids).expect("present"));
        }
        let (pg_sql_owned, expected_params) = match mode {
            PgSqlMode::RawNoParam => (None, 0usize),
            PgSqlMode::Native => (None, param_oids.len()),
            PgSqlMode::Django | PgSqlMode::Dbapi => {
                let (rewritten, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                if count != param_oids.len() {
                    return Err(Ok((count, param_oids.len())));
                }
                (Some(rewritten), count)
            }
        };
        let pg_sql: &str = pg_sql_owned.as_deref().unwrap_or(sql);
        let prep_types = match mode {
            PgSqlMode::RawNoParam => Vec::new(),
            PgSqlMode::Django | PgSqlMode::Dbapi | PgSqlMode::Native => {
                build_pg_prepare_types(param_oids)
            }
        };
        if stmts.max_entries() > 0 && stmts.len() >= stmts.max_entries() {
            let evicted = stmts.evict_to(stmts.max_entries().saturating_sub(1));
            drop(evicted);
        }
        let stmt = if let Some(csql) = control_batch {
            let (b_res, p_res) = if prep_types.is_empty() {
                runtime.block_on(pipeline_ordered(
                    client.batch_execute(csql),
                    client.prepare(pg_sql),
                ))
            } else {
                runtime.block_on(pipeline_ordered(
                    client.batch_execute(csql),
                    client.prepare_typed(pg_sql, &prep_types),
                ))
            };
            match b_res {
                Ok(()) => {
                    if batch_starts_tx {
                        *in_tx = true;
                    }
                }
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(Err(e));
                }
            }
            match p_res {
                Ok(s) => s,
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(Err(e));
                }
            }
        } else if prep_types.is_empty() {
            match runtime.block_on(client.prepare(pg_sql)) {
                Ok(s) => s,
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(Err(e));
                }
            }
        } else {
            match runtime.block_on(client.prepare_typed(pg_sql, &prep_types)) {
                Ok(s) => s,
                Err(e)
                    if allow_text_equality_retry
                        && !*in_tx
                        && can_retry_pg_text_equality(&e, pg_sql, param_oids) =>
                {
                    let types = vec![postgres::types::Type::TEXT; param_oids.len()];
                    match runtime.block_on(client.prepare_typed(pg_sql, &types)) {
                        Ok(s) => s,
                        Err(e2) => {
                            apply_pg_error_state(&e2, in_tx, tx_aborted, io_errored);
                            return Err(Err(e));
                        }
                    }
                }
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(Err(e));
                }
            }
        };
        Ok(stmts
            .insert(sql, mode, param_oids, stmt, expected_params)
            .expect("inserted when max_entries > 0"))
    }

    fn query_stmt_wire(
        runtime: &TokioRuntime,
        client: &AsyncPgClient,
        stmt: &AsyncPgStatement,
        params: &[WireParam],
        needs_begin: bool,
        begin_sql: &str,
        pending_savepoint_ops: &mut Vec<PendingControlOp>,
    ) -> Result<(Option<Result<(), postgres::Error>>, Result<Vec<PgRow>, postgres::Error>), WireError>
    {
        if params.is_empty() {
            let ctrl_batch = build_pg_control_batch(needs_begin, begin_sql, pending_savepoint_ops);
            pending_savepoint_ops.clear();
            return Ok(match ctrl_batch.as_deref() {
                Some(ctrl_sql) => {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(ctrl_sql),
                        client.query(stmt, &[]),
                    ));
                    (Some(b_res), q_res)
                }
                None => (None, runtime.block_on(client.query(stmt, &[]))),
            });
        }
        let bound = bind_pg_params(params, stmt.params())?;
        let ctrl_batch = build_pg_control_batch(needs_begin, begin_sql, pending_savepoint_ops);
        pending_savepoint_ops.clear();
        if bound.len() <= PG_STACK_PARAM_CAP {
            let mut refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP] =
                [&bound[0]; PG_STACK_PARAM_CAP];
            for (dst, src) in refs.iter_mut().zip(bound.iter()) {
                *dst = src;
            }
            let slice = &refs[..bound.len()];
            return Ok(match ctrl_batch.as_deref() {
                Some(ctrl_sql) => {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(ctrl_sql),
                        client.query(stmt, slice),
                    ));
                    (Some(b_res), q_res)
                }
                None => (None, runtime.block_on(client.query(stmt, slice))),
            });
        }
        let param_refs: Vec<&(dyn ToSql + Sync)> =
            bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
        Ok(match ctrl_batch.as_deref() {
            Some(ctrl_sql) => {
                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(ctrl_sql),
                    client.query(stmt, &param_refs),
                ));
                (Some(b_res), q_res)
            }
            None => (None, runtime.block_on(client.query(stmt, &param_refs))),
        })
    }

    fn query_wire_rows(
        &mut self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        self.query_wire_rows_mode(django_sql, PgSqlMode::Django, params)
    }

    fn query_unnamed_wire(
        &mut self,
        sql: &str,
        mode: PgSqlMode,
        params: &[WireParam],
        oids_slice: &[u32],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        let pg_sql_owned = match mode {
            PgSqlMode::RawNoParam => {
                if !params.is_empty() {
                    return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                }
                None
            }
            PgSqlMode::Native => None,
            PgSqlMode::Django | PgSqlMode::Dbapi => {
                let (rewritten, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                if count != params.len() {
                    return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                }
                Some(rewritten)
            }
        };
        let pg_sql: &str = pg_sql_owned.as_deref().unwrap_or(sql);
        let encoded = if params.is_empty() {
            Vec::new()
        } else {
            encode_wire_params_unnamed(params)?
        };
        let typed_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = encoded
            .iter()
            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
            .collect();

        let needs_begin = !self.autocommit && !self.in_tx;
        let ctrl_batch = build_pg_control_batch(
            needs_begin,
            &self.begin_sql,
            &self.pending_savepoint_ops,
        );
        self.pending_savepoint_ops.clear();

        let Self {
            runtime,
            client,
            in_tx,
            tx_aborted,
            io_errored,
            ..
        } = self;
        let client = client
            .as_ref()
            .ok_or_else(|| {
                PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                    "PostgreSQL session is closed".to_string(),
                ))
            })?;

        let (ctrl_res, query_res) = match ctrl_batch.as_deref() {
            Some(ctrl_sql) => {
                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(ctrl_sql),
                    client.query_typed(pg_sql, &typed_refs),
                ));
                (Some(b_res), q_res)
            }
            None => (None, runtime.block_on(client.query_typed(pg_sql, &typed_refs))),
        };
        if let Some(b_res) = ctrl_res {
            match b_res {
                Ok(()) => {
                    if needs_begin {
                        *in_tx = true;
                    }
                }
                Err(e) => {
                    let was_in_tx = *in_tx;
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(classify_pg_wire_err(was_in_tx, e));
                }
            }
        }
        match query_res {
            Ok(rows) => {
                self.record_unnamed_hit(sql, mode, oids_slice);
                Ok(rows)
            }
            Err(e) if !*in_tx && can_retry_pg_text_equality(&e, pg_sql, oids_slice) => {
                let fallback = encode_wire_params_untyped_text(params)?;
                let fb_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = fallback
                    .iter()
                    .map(|(p, _)| (p as &(dyn ToSql + Sync), postgres::types::Type::TEXT))
                    .collect();
                match runtime.block_on(client.query_typed(pg_sql, &fb_refs)) {
                    Ok(rows) => {
                        self.record_unnamed_hit(sql, mode, oids_slice);
                        Ok(rows)
                    }
                    Err(err) => {
                        let was_in_tx = *in_tx;
                        apply_pg_error_state(&err, in_tx, tx_aborted, io_errored);
                        Err(classify_pg_wire_err(was_in_tx, err))
                    }
                }
            }
            Err(e) => {
                let was_in_tx = *in_tx;
                apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                Err(classify_pg_wire_err(was_in_tx, e))
            }
        }
    }

    fn query_wire_rows_mode(
        &mut self,
        sql: &str,
        mode: PgSqlMode,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, PgWireQueryErr> {
        let param_oids = infer_wire_param_oids_inline(params);
        let oids_slice = param_oids.as_slice();
        if !self.should_prepare(sql, mode, oids_slice) {
            return self.query_unnamed_wire(sql, mode, params, oids_slice);
        }
        let needs_begin = !self.autocommit && !self.in_tx;
        if let Some(entry) = self.stmts.get_mut(sql, mode, oids_slice) {
            if entry.expected_params != params.len() {
                return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
            }
            if entry.has_text_fallback_cols {
                return Err(PgWireQueryErr::Fallback(WireError::UnsupportedColumnType));
            }
            let stmt_clone = entry.stmt.clone();
            let Self {
                runtime,
                client,
                begin_sql,
                in_tx,
                tx_aborted,
                io_errored,
                pending_savepoint_ops,
                ..
            } = self;
            let client = client.as_ref().ok_or_else(|| {
                PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                    "PostgreSQL session is closed".to_string(),
                ))
            })?;
            let (ctrl_res, query_res) = Self::query_stmt_wire(
                runtime,
                client,
                &stmt_clone,
                params,
                needs_begin,
                begin_sql,
                pending_savepoint_ops,
            )?;
            if let Some(b_res) = ctrl_res {
                match b_res {
                    Ok(()) => {
                        if needs_begin {
                            *in_tx = true;
                        }
                    }
                    Err(e) => {
                        let was_in_tx = *in_tx;
                        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                        return Err(classify_pg_wire_err(was_in_tx, e));
                    }
                }
            }
            match query_res {
                Ok(rows) => return Ok(rows),
                Err(e) if !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                    self.stmts.clear();
                }
                Err(e) => {
                    let was_in_tx = *in_tx;
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(classify_pg_wire_err(was_in_tx, e));
                }
            }
        }
        let autocommit = self.autocommit;
        let Self {
            runtime,
            client,
            stmts,
            in_tx,
            tx_aborted,
            io_errored,
            pending_savepoint_ops,
            begin_sql,
            ..
        } = self;
        let client = client
            .as_ref()
            .ok_or_else(|| {
                PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                    "PostgreSQL session is closed".to_string(),
                ))
            })?;
        let max_attempts = if *in_tx { 1 } else { 2 };
        for attempt in 0..max_attempts {
            let cur_needs_begin = !autocommit && !*in_tx;
            let ctrl_batch =
                build_pg_control_batch(cur_needs_begin, begin_sql, pending_savepoint_ops);
            pending_savepoint_ops.clear();
            let entry = match Self::prepare_and_cache(
                runtime,
                client,
                stmts,
                sql,
                mode,
                oids_slice,
                ctrl_batch.as_deref(),
                cur_needs_begin,
                in_tx,
                tx_aborted,
                io_errored,
                true,
            ) {
                Ok(e) => e,
                Err(Ok(_)) => {
                    return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                }
                Err(Err(e)) if attempt == 0 && !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                    stmts.clear();
                    continue;
                }
                Err(Err(e)) => return Err(classify_pg_wire_err(*in_tx, e)),
            };
            if entry.has_text_fallback_cols {
                return Err(PgWireQueryErr::Fallback(WireError::UnsupportedColumnType));
            }
            let stmt_clone = entry.stmt.clone();
            let (_, query_res) = Self::query_stmt_wire(
                runtime,
                client,
                &stmt_clone,
                params,
                false,
                begin_sql,
                pending_savepoint_ops,
            )?;
            match query_res {
                Ok(rows) => return Ok(rows),
                Err(e) if attempt == 0 && !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                    stmts.clear();
                }
                Err(e) => {
                    let was_in_tx = *in_tx;
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(classify_pg_wire_err(was_in_tx, e));
                }
            }
        }
        Err(PgWireQueryErr::Fallback(WireError::QueryFailed(
            "postgres query failed".to_string(),
        )))
    }

    fn exec_wire_write_step(
        &mut self,
        sql: &str,
        wire_params: &[WireParam],
        want_rows: bool,
    ) -> Result<AsyncWriteOutcome, postgres::Error> {
        let param_oids = infer_wire_param_oids_inline(wire_params);
        let oids_slice = param_oids.as_slice();
        if !self.should_prepare(sql, PgSqlMode::Django, oids_slice) {
            let (pg_sql, count) = rewrite_django_sql(sql, WireDialect::Postgres);
            if count != wire_params.len() {
                return Ok(AsyncWriteOutcome::Fallback);
            }
            let encoded = if wire_params.is_empty() {
                Vec::new()
            } else {
                let Ok(enc) = encode_wire_params_unnamed(wire_params) else {
                    return Ok(AsyncWriteOutcome::Fallback);
                };
                enc
            };
            let typed_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = encoded
                .iter()
                .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
                .collect();
            let autocommit = self.autocommit;
            let exec_needs_begin = !autocommit && !self.in_tx;
            let exec_ctrl = build_pg_control_batch(
                exec_needs_begin,
                &self.begin_sql,
                &self.pending_savepoint_ops,
            );
            self.pending_savepoint_ops.clear();
            let Self {
                runtime,
                client,
                in_tx,
                tx_aborted,
                io_errored,
                ..
            } = self;
            let Some(client) = client.as_ref() else {
                return Ok(AsyncWriteOutcome::Fallback);
            };
            let step_res = if let Some(ctrl_sql) = exec_ctrl {
                let (b_res, op_res) = if want_rows {
                    let (b, r) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        client.query_typed(&pg_sql, &typed_refs),
                    ));
                    (b, r.map(AsyncWriteOutcome::Returning))
                } else {
                    let (b, r) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        client.execute_typed(&pg_sql, &typed_refs),
                    ));
                    (b, r.map(AsyncWriteOutcome::Affected))
                };
                match b_res {
                    Ok(()) => {
                        if exec_needs_begin {
                            *in_tx = true;
                        }
                    }
                    Err(e) => {
                        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                        return Err(e);
                    }
                }
                op_res
            } else if want_rows {
                runtime
                    .block_on(client.query_typed(&pg_sql, &typed_refs))
                    .map(AsyncWriteOutcome::Returning)
            } else {
                runtime
                    .block_on(client.execute_typed(&pg_sql, &typed_refs))
                    .map(AsyncWriteOutcome::Affected)
            };
            let outcome = match step_res {
                Ok(out) => out,
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(e);
                }
            };
            self.record_unnamed_hit(sql, PgSqlMode::Django, oids_slice);
            return Ok(outcome);
        }

        let autocommit = self.autocommit;
        let Self {
            runtime,
            client,
            stmts,
            begin_sql,
            in_tx,
            tx_aborted,
            io_errored,
            pending_savepoint_ops,
            ..
        } = self;
        let Some(client) = client.as_ref() else {
            return Ok(AsyncWriteOutcome::Fallback);
        };
        let entry = if stmts.contains(sql, PgSqlMode::Django, oids_slice) {
            stmts
                .get_mut(sql, PgSqlMode::Django, oids_slice)
                .expect("present")
        } else {
            let cur_needs_begin = !autocommit && !*in_tx;
            let ctrl = build_pg_control_batch(cur_needs_begin, begin_sql, pending_savepoint_ops);
            pending_savepoint_ops.clear();
            match Self::prepare_and_cache(
                runtime,
                client,
                stmts,
                sql,
                PgSqlMode::Django,
                oids_slice,
                ctrl.as_deref(),
                cur_needs_begin,
                in_tx,
                tx_aborted,
                io_errored,
                false,
            ) {
                Ok(e) => e,
                Err(Ok(_)) => return Ok(AsyncWriteOutcome::Fallback),
                Err(Err(e)) if !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                    stmts.clear();
                    let retry_begin = !autocommit && !*in_tx;
                    let retry_ctrl =
                        build_pg_control_batch(retry_begin, begin_sql, pending_savepoint_ops);
                    pending_savepoint_ops.clear();
                    match Self::prepare_and_cache(
                        runtime,
                        client,
                        stmts,
                        sql,
                        PgSqlMode::Django,
                        oids_slice,
                        retry_ctrl.as_deref(),
                        retry_begin,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        false,
                    ) {
                        Ok(e) => e,
                        Err(Ok(_)) => return Ok(AsyncWriteOutcome::Fallback),
                        Err(Err(e)) => return Err(e),
                    }
                }
                Err(Err(e)) => return Err(e),
            }
        };
        if entry.expected_params != wire_params.len() {
            return Ok(AsyncWriteOutcome::Fallback);
        }
        if want_rows && entry.has_text_fallback_cols {
            return Ok(AsyncWriteOutcome::Fallback);
        }
        let stmt_ref = &entry.stmt;
        let bound = if wire_params.is_empty() {
            Vec::new()
        } else {
            let Ok(b) = bind_pg_params(wire_params, stmt_ref.params()) else {
                return Ok(AsyncWriteOutcome::Fallback);
            };
            b
        };
        let exec_needs_begin = !autocommit && !*in_tx;
        let exec_ctrl = build_pg_control_batch(exec_needs_begin, begin_sql, pending_savepoint_ops);
        pending_savepoint_ops.clear();
        let mut stack_refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP];
        let heap_refs: Vec<&(dyn ToSql + Sync)>;
        let param_slice: &[&(dyn ToSql + Sync)] = if bound.is_empty() {
            &[]
        } else if bound.len() <= PG_STACK_PARAM_CAP {
            stack_refs = [&bound[0]; PG_STACK_PARAM_CAP];
            for (dst, src) in stack_refs.iter_mut().zip(bound.iter()) {
                *dst = src;
            }
            &stack_refs[..bound.len()]
        } else {
            heap_refs = bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
            &heap_refs
        };
        let op_res = if let Some(ctrl_sql) = exec_ctrl {
            let (b_res, op_res) = if want_rows {
                let (b, r) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(&ctrl_sql),
                    client.query(stmt_ref, param_slice),
                ));
                (b, r.map(AsyncWriteOutcome::Returning))
            } else {
                let (b, r) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(&ctrl_sql),
                    client.execute(stmt_ref, param_slice),
                ));
                (b, r.map(AsyncWriteOutcome::Affected))
            };
            match b_res {
                Ok(()) => {
                    if exec_needs_begin {
                        *in_tx = true;
                    }
                }
                Err(e) => {
                    apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                    return Err(e);
                }
            }
            op_res
        } else if want_rows {
            runtime
                .block_on(client.query(stmt_ref, param_slice))
                .map(AsyncWriteOutcome::Returning)
        } else {
            runtime
                .block_on(client.execute(stmt_ref, param_slice))
                .map(AsyncWriteOutcome::Affected)
        };
        op_res.inspect_err(|e| apply_pg_error_state(e, in_tx, tx_aborted, io_errored))
    }
}

#[cfg(any(feature = "python", test))]
pub(crate) fn build_pg_begin_sql(isolation_level: Option<&str>) -> String {
    match isolation_level {
        Some(iso) if !iso.is_empty() => format!("BEGIN TRANSACTION ISOLATION LEVEL {iso}"),
        _ => "BEGIN".to_string(),
    }
}

struct AsyncPgClientEntry {
    client: AsyncPgClient,
    conn_handle: tokio::task::JoinHandle<()>,
    stmts: PgStmtLru<(AsyncPgStatement, usize)>,
    prepare_threshold: Option<usize>,
    created_at: Instant,
    last_used_at: Instant,
}

impl AsyncPgClientEntry {
    async fn connect(dsn: &str, prepare_threshold: Option<usize>) -> Result<Self, WireError> {
        let (dsn, timezone) = crate::pg_tls::split_pool_dsn(dsn)
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        let (client, conn_handle) = connect_tokio_postgres(&dsn)
            .await
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        client
            .query_typed(
                "SELECT set_config('TimeZone', $1, false)",
                &[(&timezone, postgres::types::Type::TEXT)],
            )
            .await
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        let now = Instant::now();
        let max_stmts = if prepare_threshold.is_none() {
            0
        } else {
            DEFAULT_MAX_PREPARED_STATEMENTS
        };
        Ok(Self {
            client,
            conn_handle,
            stmts: PgStmtLru::with_capacity(max_stmts),
            prepare_threshold,
            created_at: now,
            last_used_at: now,
        })
    }

    #[inline]
    fn is_broken(&self) -> bool {
        self.client.is_closed() || self.conn_handle.is_finished()
    }

    #[cfg(feature = "python")]
    fn abort_connection(self) {
        self.conn_handle.abort();
        drop(self.client);
    }

    fn should_prepare(&self, django_sql: &str, param_oids: &[u32]) -> bool {
        if self.stmts.max_entries() == 0 || is_django_cursor_command(django_sql, PgSqlMode::Django) {
            return false;
        }
        if self.stmts.contains(django_sql, PgSqlMode::Django, param_oids) {
            return true;
        }
        should_prepare_for_hits(
            self.prepare_threshold,
            self.stmts.hit_count(django_sql, PgSqlMode::Django, param_oids),
        )
    }

    fn record_hit(&mut self, django_sql: &str, param_oids: &[u32]) {
        if self.prepare_threshold.is_some() && self.stmts.max_entries() > 0 {
            self.stmts
                .record_hit(django_sql, PgSqlMode::Django, param_oids);
        }
    }

    async fn query_unnamed(
        &self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, WireError> {
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        if params.is_empty() {
            return self
                .client
                .query_typed(&pg_sql, &[])
                .await
                .map_err(|e| WireError::QueryFailed(e.to_string()));
        }
        let encoded = encode_wire_params_unnamed(params)?;
        let typed_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = encoded
            .iter()
            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
            .collect();
        match self.client.query_typed(&pg_sql, &typed_refs).await {
            Ok(rows) => Ok(rows),
            Err(e) if can_retry_pg_text_equality(&e, &pg_sql, &infer_wire_param_oids(params)) => {
                let fallback = encode_wire_params_untyped_text(params)?;
                let fb_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = fallback
                    .iter()
                    .map(|(p, _)| (p as &(dyn ToSql + Sync), postgres::types::Type::TEXT))
                    .collect();
                self.client
                    .query_typed(&pg_sql, &fb_refs)
                    .await
                    .map_err(|err| WireError::QueryFailed(err.to_string()))
            }
            Err(e) => Err(WireError::QueryFailed(e.to_string())),
        }
    }

    async fn get_or_prepare(
        &mut self,
        django_sql: &str,
        param_oids: &[u32],
    ) -> Result<(AsyncPgStatement, usize), WireError> {
        if let Some((stmt, cnt)) = self.stmts.get_mut(django_sql, PgSqlMode::Django, param_oids) {
            return Ok((stmt.clone(), *cnt));
        }
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != param_oids.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let prep_types = build_pg_prepare_types(param_oids);
        let stmt = if prep_types.is_empty() {
            self.client.prepare(&pg_sql).await
        } else {
            match self.client.prepare_typed(&pg_sql, &prep_types).await {
                Ok(s) => Ok(s),
                Err(e) if can_retry_pg_text_equality(&e, &pg_sql, param_oids) => {
                    let types = vec![postgres::types::Type::TEXT; count];
                    self.client.prepare_typed(&pg_sql, &types).await.or(Err(e))
                }
                Err(e) => Err(e),
            }
        }
        .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        let (_, evicted) = self.stmts.insert_value(
            django_sql,
            PgSqlMode::Django,
            param_oids,
            (stmt.clone(), count),
        );
        drop(evicted);
        Ok((stmt, count))
    }
}

#[derive(Default)]
struct AsyncPgPoolCounters {
    idle_connections: AtomicUsize,
    in_use_connections: AtomicUsize,
    total_connects: AtomicU64,
    total_checkouts: AtomicU64,
    total_idle_evictions: AtomicU64,
    total_lifetime_evictions: AtomicU64,
    total_acquire_timeouts: AtomicU64,
}

impl AsyncPgPoolCounters {
    fn reset_cumulative(&self) {
        self.total_connects.store(0, Ordering::Relaxed);
        self.total_checkouts.store(0, Ordering::Relaxed);
        self.total_idle_evictions.store(0, Ordering::Relaxed);
        self.total_lifetime_evictions.store(0, Ordering::Relaxed);
        self.total_acquire_timeouts.store(0, Ordering::Relaxed);
    }
}

struct AsyncPoolInUseGuard<'a> {
    counters: &'a AsyncPgPoolCounters,
}

impl<'a> AsyncPoolInUseGuard<'a> {
    fn new(counters: &'a AsyncPgPoolCounters) -> Self {
        counters.in_use_connections.fetch_add(1, Ordering::Relaxed);
        Self { counters }
    }
}

impl Drop for AsyncPoolInUseGuard<'_> {
    fn drop(&mut self) {
        self.counters
            .in_use_connections
            .fetch_sub(1, Ordering::Relaxed);
    }
}

#[cfg(any(feature = "python", test))]
struct OwnedAsyncPoolInUseGuard {
    pool: Arc<AsyncPgDsnPool>,
}

#[cfg(any(feature = "python", test))]
impl OwnedAsyncPoolInUseGuard {
    fn new(pool: Arc<AsyncPgDsnPool>) -> Self {
        pool.counters
            .in_use_connections
            .fetch_add(1, Ordering::Relaxed);
        Self { pool }
    }
}

#[cfg(any(feature = "python", test))]
impl Drop for OwnedAsyncPoolInUseGuard {
    fn drop(&mut self) {
        self.pool
            .counters
            .in_use_connections
            .fetch_sub(1, Ordering::Relaxed);
    }
}

pub struct AsyncPgDsnPool {
    dsn: String,
    prepare_threshold: Option<usize>,
    config: AsyncPgPoolConfig,
    semaphore: Arc<Semaphore>,
    idle: TokioMutex<Vec<AsyncPgClientEntry>>,
    counters: AsyncPgPoolCounters,
}

impl AsyncPgDsnPool {
    pub fn new(dsn: String) -> Self {
        Self::with_prepare_threshold(dsn, Some(0))
    }

    pub fn with_prepare_threshold(dsn: String, prepare_threshold: Option<usize>) -> Self {
        let config = current_async_pool_config();
        Self::with_config(dsn, prepare_threshold, config)
    }

    pub fn with_config(
        dsn: String,
        prepare_threshold: Option<usize>,
        config: AsyncPgPoolConfig,
    ) -> Self {
        Self {
            dsn,
            prepare_threshold,
            config,
            semaphore: Arc::new(Semaphore::new(config.max_size)),
            idle: TokioMutex::new(Vec::new()),
            counters: AsyncPgPoolCounters::default(),
        }
    }

    fn is_lifetime_expired(&self, entry: &AsyncPgClientEntry, now: Instant) -> bool {
        self.config.max_lifetime_secs.is_some_and(|secs| {
            now.saturating_duration_since(entry.created_at) >= Duration::from_secs_f64(secs)
        })
    }

    fn is_idle_expired(&self, entry: &AsyncPgClientEntry, now: Instant) -> bool {
        self.config.idle_timeout_secs.is_some_and(|secs| {
            now.saturating_duration_since(entry.last_used_at) >= Duration::from_secs_f64(secs)
        })
    }

    fn evict_expired_idle(&self, guard: &mut Vec<AsyncPgClientEntry>, now: Instant) {
        let mut i = 0;
        while i < guard.len() {
            let entry = &guard[i];
            if entry.is_broken() {
                guard.swap_remove(i);
                self.counters
                    .idle_connections
                    .fetch_sub(1, Ordering::Relaxed);
            } else if self.is_lifetime_expired(entry, now) {
                guard.swap_remove(i);
                self.counters
                    .idle_connections
                    .fetch_sub(1, Ordering::Relaxed);
                self.counters
                    .total_lifetime_evictions
                    .fetch_add(1, Ordering::Relaxed);
            } else if self.is_idle_expired(entry, now) {
                guard.swap_remove(i);
                self.counters
                    .idle_connections
                    .fetch_sub(1, Ordering::Relaxed);
                self.counters
                    .total_idle_evictions
                    .fetch_add(1, Ordering::Relaxed);
            } else {
                i += 1;
            }
        }
    }

    async fn acquire_permit(&self) -> Result<tokio::sync::SemaphorePermit<'_>, WireError> {
        match self.config.acquire_timeout_secs {
            Some(secs) => {
                let dur = Duration::from_secs_f64(secs);
                match tokio::time::timeout(dur, self.semaphore.acquire()).await {
                    Ok(Ok(permit)) => Ok(permit),
                    Ok(Err(e)) => Err(WireError::ConnectionFailed(e.to_string())),
                    Err(_) => {
                        self.counters
                            .total_acquire_timeouts
                            .fetch_add(1, Ordering::Relaxed);
                        Err(WireError::AcquireTimeout(format!(
                            "async PostgreSQL pool acquire timed out after {secs:.3}s (max_size={})",
                            self.config.max_size
                        )))
                    }
                }
            }
            None => self
                .semaphore
                .acquire()
                .await
                .map_err(|e| WireError::ConnectionFailed(e.to_string())),
        }
    }

    #[cfg(any(feature = "python", test))]
    async fn acquire_owned_permit(
        self: &Arc<Self>,
    ) -> Result<tokio::sync::OwnedSemaphorePermit, WireError> {
        match self.config.acquire_timeout_secs {
            Some(secs) => {
                let dur = Duration::from_secs_f64(secs);
                match tokio::time::timeout(dur, Arc::clone(&self.semaphore).acquire_owned()).await {
                    Ok(Ok(permit)) => Ok(permit),
                    Ok(Err(e)) => Err(WireError::ConnectionFailed(e.to_string())),
                    Err(_) => {
                        self.counters
                            .total_acquire_timeouts
                            .fetch_add(1, Ordering::Relaxed);
                        Err(WireError::AcquireTimeout(format!(
                            "async PostgreSQL pool acquire timed out after {secs:.3}s (max_size={})",
                            self.config.max_size
                        )))
                    }
                }
            }
            None => Arc::clone(&self.semaphore)
                .acquire_owned()
                .await
                .map_err(|e| WireError::ConnectionFailed(e.to_string())),
        }
    }

    async fn checkout(&self) -> Result<AsyncPgClientEntry, WireError> {
        {
            let mut guard = self.idle.lock().await;
            let now = Instant::now();
            while let Some(mut entry) = guard.pop() {
                self.counters
                    .idle_connections
                    .fetch_sub(1, Ordering::Relaxed);
                if entry.is_broken() {
                    continue;
                }
                if self.is_lifetime_expired(&entry, now) {
                    self.counters
                        .total_lifetime_evictions
                        .fetch_add(1, Ordering::Relaxed);
                    continue;
                }
                if self.is_idle_expired(&entry, now) {
                    self.counters
                        .total_idle_evictions
                        .fetch_add(1, Ordering::Relaxed);
                    continue;
                }
                entry.last_used_at = now;
                self.counters
                    .total_checkouts
                    .fetch_add(1, Ordering::Relaxed);
                return Ok(entry);
            }
        }
        let entry = AsyncPgClientEntry::connect(&self.dsn, self.prepare_threshold).await?;
        self.counters.total_connects.fetch_add(1, Ordering::Relaxed);
        self.counters
            .total_checkouts
            .fetch_add(1, Ordering::Relaxed);
        Ok(entry)
    }

    async fn checkin(&self, mut entry: AsyncPgClientEntry) {
        let now = Instant::now();
        if entry.is_broken() {
            return;
        }
        if self.is_lifetime_expired(&entry, now) {
            self.counters
                .total_lifetime_evictions
                .fetch_add(1, Ordering::Relaxed);
            return;
        }
        entry.last_used_at = now;
        let mut guard = self.idle.lock().await;
        self.evict_expired_idle(&mut guard, now);
        if guard.len() < self.config.max_size {
            guard.push(entry);
            self.counters
                .idle_connections
                .fetch_add(1, Ordering::Relaxed);
        }
    }

    pub async fn query_rows(
        &self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, WireError> {
        let _permit = self.acquire_permit().await?;
        let _in_use = AsyncPoolInUseGuard::new(&self.counters);

        let param_oids = infer_wire_param_oids_inline(params);
        let oids_slice = param_oids.as_slice();
        for attempt in 0..2 {
            let mut entry = self.checkout().await?;
            if !entry.should_prepare(django_sql, oids_slice) {
                match entry.query_unnamed(django_sql, params).await {
                    Ok(rows) => {
                        entry.record_hit(django_sql, oids_slice);
                        self.checkin(entry).await;
                        return Ok(rows);
                    }
                    Err(WireError::ParamCountMismatch) => {
                        self.checkin(entry).await;
                        return Err(WireError::ParamCountMismatch);
                    }
                    Err(WireError::UnsupportedParam) => {
                        self.checkin(entry).await;
                        return Err(WireError::UnsupportedParam);
                    }
                    Err(_) if attempt == 0 => {
                        continue;
                    }
                    Err(e) => return Err(e),
                }
            }
            let (stmt, expected_params) = match entry.get_or_prepare(django_sql, oids_slice).await {
                Ok(pair) => pair,
                Err(WireError::ParamCountMismatch) => {
                    self.checkin(entry).await;
                    return Err(WireError::ParamCountMismatch);
                }
                Err(_) if attempt == 0 => {
                    continue;
                }
                Err(e) => return Err(e),
            };
            if expected_params != params.len() {
                self.checkin(entry).await;
                return Err(WireError::ParamCountMismatch);
            }
            let query_res = if params.is_empty() {
                entry.client.query(&stmt, &[]).await
            } else {
                let bound = match bind_pg_params(params, stmt.params()) {
                    Ok(b) => b,
                    Err(e) => {
                        self.checkin(entry).await;
                        return Err(e);
                    }
                };
                if bound.len() <= PG_STACK_PARAM_CAP {
                    let mut refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP] =
                        [&bound[0]; PG_STACK_PARAM_CAP];
                    for (dst, src) in refs.iter_mut().zip(bound.iter()) {
                        *dst = src;
                    }
                    entry.client.query(&stmt, &refs[..bound.len()]).await
                } else {
                    let param_refs: Vec<&(dyn ToSql + Sync)> =
                        bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
                    entry.client.query(&stmt, &param_refs).await
                }
            };
            match query_res {
                Ok(rows) => {
                    self.checkin(entry).await;
                    return Ok(rows);
                }
                Err(_) if attempt == 0 => {
                    continue;
                }
                Err(e) => {
                    return Err(WireError::QueryFailed(e.to_string()));
                }
            }
        }
        Err(WireError::QueryFailed(
            "async postgres retry exhausted".to_string(),
        ))
    }
}

struct PidAsyncRuntimeSlot {
    owner_pid: u32,
    runtime: Option<Arc<TokioRuntime>>,
}

static ASYNC_PG_RUNTIME: LazyLock<RwLock<PidAsyncRuntimeSlot>> = LazyLock::new(|| {
    RwLock::new(PidAsyncRuntimeSlot {
        owner_pid: 0,
        runtime: None,
    })
});

fn build_async_pg_runtime() -> Result<TokioRuntime, WireError> {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .thread_name("stochelo-tokio")
        .enable_all()
        .build()
        .map_err(|e| WireError::ConnectionFailed(format!("failed to initialize tokio runtime: {e}")))
}

pub fn get_async_pg_runtime() -> Result<Arc<TokioRuntime>, WireError> {
    let pid = std::process::id();
    if let Ok(guard) = ASYNC_PG_RUNTIME.read()
        && guard.owner_pid == pid
        && let Some(rt) = &guard.runtime
    {
        return Ok(Arc::clone(rt));
    }
    let mut guard = ASYNC_PG_RUNTIME
        .write()
        .map_err(|_| WireError::ConnectionFailed("async runtime lock poisoned".to_string()))?;
    if guard.owner_pid == pid
        && let Some(rt) = &guard.runtime
    {
        return Ok(Arc::clone(rt));
    }
    if let Some(old_rt) = guard.runtime.take()
        && guard.owner_pid != pid
    {
        std::mem::forget(old_rt);
    }
    let rt = Arc::new(build_async_pg_runtime()?);
    guard.owner_pid = pid;
    guard.runtime = Some(Arc::clone(&rt));
    Ok(rt)
}

pub fn reset_async_pg_runtime_after_fork() {
    let pid = std::process::id();
    if let Ok(mut guard) = ASYNC_PG_RUNTIME.write()
        && guard.owner_pid != pid
    {
        if let Some(old_rt) = guard.runtime.take() {
            std::mem::forget(old_rt);
        }
        guard.owner_pid = pid;
    }
}

static ASYNC_PG_POOL_CONFIG: LazyLock<RwLock<AsyncPgPoolConfig>> =
    LazyLock::new(|| RwLock::new(AsyncPgPoolConfig::default()));

pub fn current_async_pool_config() -> AsyncPgPoolConfig {
    ASYNC_PG_POOL_CONFIG
        .read()
        .map(|g| *g)
        .unwrap_or_default()
}

type AsyncPgPoolKey = (String, Option<usize>);
type AsyncPgPoolMap = HashMap<AsyncPgPoolKey, Arc<AsyncPgDsnPool>>;

#[derive(Default)]
struct ArchivedPoolTotals {
    total_connects: u64,
    total_checkouts: u64,
    total_idle_evictions: u64,
    total_lifetime_evictions: u64,
    total_acquire_timeouts: u64,
}

struct PidAsyncPgPoolRegistry {
    owner_pid: u32,
    pools: AsyncPgPoolMap,
    archived: ArchivedPoolTotals,
}

impl PidAsyncPgPoolRegistry {
    fn new() -> Self {
        Self {
            owner_pid: std::process::id(),
            pools: HashMap::new(),
            archived: ArchivedPoolTotals::default(),
        }
    }

    fn ensure_current_pid(&mut self) {
        let pid = std::process::id();
        if self.owner_pid != pid {
            let old_pools = std::mem::take(&mut self.pools);
            std::mem::forget(old_pools);
            self.archived = ArchivedPoolTotals::default();
            self.owner_pid = pid;
        }
    }

    fn archive_and_clear(&mut self) {
        self.ensure_current_pid();
        for pool in self.pools.values() {
            self.archived.total_connects += pool.counters.total_connects.load(Ordering::Relaxed);
            self.archived.total_checkouts += pool.counters.total_checkouts.load(Ordering::Relaxed);
            self.archived.total_idle_evictions +=
                pool.counters.total_idle_evictions.load(Ordering::Relaxed);
            self.archived.total_lifetime_evictions += pool
                .counters
                .total_lifetime_evictions
                .load(Ordering::Relaxed);
            self.archived.total_acquire_timeouts += pool
                .counters
                .total_acquire_timeouts
                .load(Ordering::Relaxed);
        }
        self.pools.clear();
    }

    fn reset_after_fork(&mut self) {
        let pid = std::process::id();
        if self.owner_pid != pid {
            let old_pools = std::mem::take(&mut self.pools);
            std::mem::forget(old_pools);
            self.archived = ArchivedPoolTotals::default();
            self.owner_pid = pid;
        } else {
            self.archive_and_clear();
        }
    }
}

static ASYNC_PG_POOLS: LazyLock<Mutex<PidAsyncPgPoolRegistry>> =
    LazyLock::new(|| Mutex::new(PidAsyncPgPoolRegistry::new()));

pub fn configure_async_pg_pool(
    max_size: usize,
    idle_timeout_secs: Option<f64>,
    max_lifetime_secs: Option<f64>,
    acquire_timeout_secs: Option<f64>,
) -> Result<(), String> {
    let cfg = validate_async_pool_config(
        max_size,
        idle_timeout_secs,
        max_lifetime_secs,
        acquire_timeout_secs,
    )?;
    let changed = {
        let mut guard = ASYNC_PG_POOL_CONFIG
            .write()
            .map_err(|_| "async pool config lock poisoned".to_string())?;
        let changed = *guard != cfg;
        *guard = cfg;
        changed
    };
    if changed {
        close_all_async_pg_pools();
    }
    Ok(())
}

pub fn get_async_pg_pool_stats() -> AsyncPgPoolStatsSnapshot {
    let cfg = current_async_pool_config();
    let mut snap = AsyncPgPoolStatsSnapshot {
        max_size: cfg.max_size,
        ..AsyncPgPoolStatsSnapshot::default()
    };
    if let Ok(mut reg) = ASYNC_PG_POOLS.lock() {
        reg.ensure_current_pid();
        snap.total_connects = reg.archived.total_connects;
        snap.total_checkouts = reg.archived.total_checkouts;
        snap.total_idle_evictions = reg.archived.total_idle_evictions;
        snap.total_lifetime_evictions = reg.archived.total_lifetime_evictions;
        snap.total_acquire_timeouts = reg.archived.total_acquire_timeouts;
        for pool in reg.pools.values() {
            snap.idle_connections += pool.counters.idle_connections.load(Ordering::Relaxed);
            snap.in_use_connections += pool.counters.in_use_connections.load(Ordering::Relaxed);
            snap.total_connects += pool.counters.total_connects.load(Ordering::Relaxed);
            snap.total_checkouts += pool.counters.total_checkouts.load(Ordering::Relaxed);
            snap.total_idle_evictions +=
                pool.counters.total_idle_evictions.load(Ordering::Relaxed);
            snap.total_lifetime_evictions += pool
                .counters
                .total_lifetime_evictions
                .load(Ordering::Relaxed);
            snap.total_acquire_timeouts += pool
                .counters
                .total_acquire_timeouts
                .load(Ordering::Relaxed);
        }
    }
    snap
}

pub fn reset_async_pg_pool_stats() {
    if let Ok(mut reg) = ASYNC_PG_POOLS.lock() {
        reg.ensure_current_pid();
        reg.archived = ArchivedPoolTotals::default();
        for pool in reg.pools.values() {
            pool.counters.reset_cumulative();
        }
    }
}

pub fn get_async_pg_pool(dsn: &str) -> Result<Arc<AsyncPgDsnPool>, WireError> {
    get_async_pg_pool_with_threshold(dsn, Some(0))
}

pub fn get_async_pg_pool_with_threshold(
    dsn: &str,
    prepare_threshold: Option<usize>,
) -> Result<Arc<AsyncPgDsnPool>, WireError> {
    let config = current_async_pool_config();
    let mut reg = ASYNC_PG_POOLS
        .lock()
        .map_err(|_| WireError::ConnectionFailed("async pool lock poisoned".to_string()))?;
    reg.ensure_current_pid();
    let key = (dsn.to_owned(), prepare_threshold);
    if let Some(pool) = reg.pools.get(&key) {
        return Ok(Arc::clone(pool));
    }
    let pool = Arc::new(AsyncPgDsnPool::with_config(
        dsn.to_owned(),
        prepare_threshold,
        config,
    ));
    reg.pools.insert(key, Arc::clone(&pool));
    Ok(pool)
}

pub fn close_all_async_pg_pools() {
    if let Ok(mut reg) = ASYNC_PG_POOLS.lock() {
        reg.archive_and_clear();
    }
}

pub fn reset_async_pg_pools_after_fork() {
    if let Ok(mut reg) = ASYNC_PG_POOLS.lock() {
        reg.reset_after_fork();
    }
}

pub fn run_async_pg_query(
    dsn: &str,
    django_sql: &str,
    params: &[WireParam],
) -> Result<Vec<PgRow>, WireError> {
    run_async_pg_query_with_threshold(dsn, Some(0), django_sql, params)
}

pub fn run_async_pg_query_with_threshold(
    dsn: &str,
    prepare_threshold: Option<usize>,
    django_sql: &str,
    params: &[WireParam],
) -> Result<Vec<PgRow>, WireError> {
    let pool = get_async_pg_pool_with_threshold(dsn, prepare_threshold)?;
    let rt = get_async_pg_runtime()?;
    rt.block_on(pool.query_rows(django_sql, params))
}

#[cfg(feature = "python")]
#[derive(Debug)]
enum PgDbapiBoundParam {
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
    Numeric(String),
    Uuid([u8; 16]),
    Date(i32),
    Time(i64),
    Timetz(i64, i32),
    Timestamp(i64),
    Interval(i64, i32, i32),
    Inet(Vec<u8>),
    Json(String),
    Jsonb(String),
    GenericArr {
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

#[cfg(feature = "python")]
impl ToSql for PgDbapiBoundParam {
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
            Self::Numeric(s) => {
                encode_pg_numeric_str(s, out)?;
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
            Self::GenericArr {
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

    fn encode_format(&self, _ty: &Type) -> postgres::types::Format {
        match self {
            Self::TextFmt(_) => postgres::types::Format::Text,
            _ => postgres::types::Format::Binary,
        }
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }

    to_sql_checked!();
}

#[cfg(any(feature = "python", test))]
fn pg_fallback_exception_name(code: Option<&str>) -> &'static str {
    match code {
        Some(code) if code.starts_with("23") => "IntegrityError",
        Some(code) if code.starts_with("22") => "DataError",
        Some(code)
            if code.starts_with("42") || code.starts_with("26") || code.starts_with("3F") =>
        {
            "ProgrammingError"
        }
        Some(code) if code.starts_with("0A") => "NotSupportedError",
        Some(code) if code.starts_with("XX") => "InternalError",
        Some(code)
            if code.starts_with("08")
                || code.starts_with("25")
                || code.starts_with("40")
                || code.starts_with("53")
                || code.starts_with("54")
                || code.starts_with("55")
                || code.starts_with("57")
                || code.starts_with("58") =>
        {
            "OperationalError"
        }
        None => "OperationalError",
        Some(_) => "DatabaseError",
    }
}

#[cfg(any(feature = "python", test))]
fn format_pg_db_error_message(
    message: &str,
    detail: Option<&str>,
    hint: Option<&str>,
    where_: Option<&str>,
) -> String {
    let mut msg = message.to_string();
    if let Some(d) = detail {
        msg.push_str("\nDETAIL:  ");
        msg.push_str(d);
    }
    if let Some(h) = hint {
        msg.push_str("\nHINT:  ");
        msg.push_str(h);
    }
    if let Some(w) = where_ {
        msg.push_str("\nCONTEXT:  ");
        msg.push_str(w);
    }
    msg
}

#[cfg(feature = "python")]
mod py_wire_v2 {
    use std::collections::{HashMap, HashSet};
    use std::os::raw::c_int;
    use std::panic::AssertUnwindSafe;
    use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    use postgres::types::{
        private::BytesMut, FromSql, IsNull, Kind as PgKind, ToSql, Type as PgType,
    };
    use postgres::Row as PgRow;
    use pyo3::exceptions::{PyKeyError, PyRuntimeError, PyTimeoutError, PyValueError};
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::sync::{MutexExt, PyOnceLock};
    use pyo3::types::{
        PyBool, PyByteArray, PyBytes, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess,
        PyDict, PyFloat, PyInt, PyList, PyMapping, PySequence, PyString, PyTime, PyTimeAccess,
        PyTuple,
    };
    use rusqlite::functions::{Aggregate, Context as SqliteFuncContext, FunctionFlags};
    use rusqlite::types::{Value as SqliteValue, ValueRef as SqliteValueRef};
    use rusqlite::{ErrorCode as SqliteErrorCode, Row as SqliteRow};
    use std::ops::{Deref, DerefMut};

    use super::{
        PgKeyColumns,
        apply_pg_error_state, build_pg_advanced_seq_direct_chunk_sqls, build_pg_control_batch,
        build_pg_nonempty_chunk_sqls, build_pg_prepare_types, close_all_async_pg_pools,
        contains_ascii_ignore_case, days_from_civil, decode_pg_binary_array_nd,
        decode_pg_binary_hstore, decode_pg_binary_ltree, decode_pg_binary_range,
        decode_pg_binary_tsvector, decode_pg_binary_vector, decode_pg_text_bytea, encode_pg_inet,
        encode_pg_numeric_vec, encode_wire_params_unnamed,
        first_sql_keyword, format_pg_db_error_message, format_pg_hstore_text, format_pg_inet,
        format_pg_range_text_wire, format_pg_sql_str_literal, has_multiple_sql_statements,
        infer_wire_param_oids_inline, invalidates_sqlite_stmt_cache,
        is_cacheable_sqlite_dbapi_keyword, is_dml_keyword, is_pg_alter_sequence_restart_only,
        is_pg_fatal_or_transport_err, is_pg_no_binary_output_err,
        is_pg_no_row_ddl_or_control_keyword,
        is_pg_stale_plan_err, is_pg_stale_plan_or_prepare_err, is_rollback_to_savepoint, is_valid_ymd,
        join_sql_flush_batch, map_sqlite_wire_err, multi_stmt_invalidates_prepared,
        multi_stmt_may_change_ddl, parse_iso_date, parse_iso_datetime, parse_iso_time,
        parse_max_prepared_statements, parse_pg_text_array, parse_prepare_threshold,
        parse_uuid_bytes, pg_days_to_ymd, pg_fallback_exception_name, pg_interval_to_dsu,
        pg_micros_to_ymdhmsu, pg_range_subtype, pg_type_from_hint_oid,
        pg_transaction_command, pg_type_has_native_binary_decoder, pipeline_all, pipeline_ordered,
        push_pg_array_text_str,
        quote_pg_savepoint_ident, render_pg_sql_with_literals, rewrite_django_sql,
        run_async_pg_query_with_threshold, scalar_oid_to_array_oid, stmt_keyword_may_change_ddl,
        try_elide_pending_savepoint_commit, try_local_savepoint_rollback, widen_pg_int_oid,
        ymdhmsu_to_pg_micros, Limit, OpenCursorEntry, ParamOids,
        PendingControlOp, PgColDesc, PgCoreConnectErr, PgDbapiBoundParam, PgRawBytes,
        PgSessionCore, PgSqlMode, PgTextArrayNode, PgTransactionCommand, PgUnnamedParam, PgWireQueryErr,
        SimpleQueryMessage, SqliteBackup, SqliteBackupStepResult, SqliteConnection,
        SqliteDatabaseName, SqliteOwnedData, SqliteSessionCore, TryStreamExt, MICROS_PER_DAY,
    };
    use crate::ir::Dialect;
    use crate::pg_copy::py_pg_copy::{
        encode_py_objs_to_copy_binary, encode_py_objs_to_unnest_arrays, finalize_bulk_objs_state,
        finalize_bulk_objs_with_returned_pks,
    };
    use crate::pg_copy::{
        build_close_cursor_sql, build_declare_cursor_sql, build_fetch_cursor_sql,
    };
    use crate::plan_exec::py_plan_exec::{
        build_get_pk_sql_from_py, py_pk_to_wire_param_pg, sql_params_to_wire_params,
    };
    use crate::plan_exec::rewrite_django_sql_in_place_sqlite;
    use crate::wire_exec::py_wire::{
        alloc_model_and_state, bind_sqlite_wire_params_py, extract_wire_param_item,
        extract_pg_wire_params as extract_wire_params, get_cached_decimal_cls, get_cached_json_dumps, pg_integer_type,
        get_cached_pg_range_cls, get_cached_utc_tz, get_cached_uuid_cls, get_wire_common_keys,
        hydrate_row_with_relations, populate_model_attrs, OwnedPyPtr, WirePyCache,
        WireRelationSpec, WireRow,
    };
    use crate::wire_exec::{
        bind_pg_params, pg_requires_text_input, widen_pg_float4, PgNumeric, WireDialect, WireError,
        WireParam, COERCE_NONE,
    };
    use crate::NativeQueryPlan;

    const PG_EPOCH_UNIX_DAYS: i64 = 10_957;

    static CACHED_TIMEZONE_CLS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

    #[inline]
    fn get_cached_timezone_cls<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
        let obj = CACHED_TIMEZONE_CLS.get_or_try_init(py, || {
            py.import("datetime")
                .and_then(|m| m.getattr("timezone"))
                .map(|c| c.unbind())
        })?;
        Ok(obj.bind(py))
    }

    fn checked_pg_integer_type(obj: &Bound<'_, PyAny>) -> PyResult<Option<PgType>> {
        let Some(ty) = pg_integer_type(obj) else {
            return Ok(None);
        };
        let valid = match ty {
            PgType::INT2 => i16::try_from(obj.extract::<i64>()?).is_ok(),
            PgType::INT4 => i32::try_from(obj.extract::<i64>()?).is_ok(),
            PgType::INT8 => obj.extract::<i64>().is_ok(),
            _ => true,
        };
        if !valid {
            return Err(pg_data_error(
                obj.py(),
                &format!("int out of range for {}: {obj}", ty.name()),
            ));
        }
        Ok(Some(ty))
    }

    fn pg_integer_oid(obj: &Bound<'_, PyAny>, client_binding: bool) -> u32 {
        let Ok(n) = obj.extract::<i64>() else {
            return PgType::NUMERIC.oid();
        };
        if !client_binding && i16::try_from(n).is_ok() {
            PgType::INT2.oid()
        } else if i32::try_from(n).is_ok() {
            PgType::INT4.oid()
        } else {
            PgType::INT8.oid()
        }
    }

    fn infer_pg_scalar_oid_py(
        obj: &Bound<'_, PyAny>,
        client_binding: bool,
    ) -> PyResult<(u32, bool)> {
        if obj.is_none() {
            return Ok((0, false));
        }
        if obj.is_instance_of::<PyBool>() {
            return Ok((PgType::BOOL.oid(), false));
        }
        if obj.is_instance_of::<PyInt>() {
            if !client_binding && let Some(ty) = checked_pg_integer_type(obj)? {
                return Ok((ty.oid(), true));
            }
            return Ok((pg_integer_oid(obj, client_binding), true));
        }
        if obj.is_instance_of::<PyFloat>() {
            if client_binding && obj.extract::<f64>()?.is_finite() {
                return Ok((PgType::NUMERIC.oid(), false));
            }
            return Ok((PgType::FLOAT8.oid(), false));
        }
        if obj.is_instance_of::<PyString>() {
            return Ok((0, false));
        }
        if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            return Ok((PgType::BYTEA.oid(), false));
        }
        if obj.is_instance_of::<PyDateTime>() {
            let tzinfo = obj.getattr("tzinfo")?;
            let aware = !tzinfo.is_none() && !obj.call_method0("utcoffset")?.is_none();
            let oid = if aware {
                PgType::TIMESTAMPTZ.oid()
            } else {
                PgType::TIMESTAMP.oid()
            };
            return Ok((oid, false));
        }
        if obj.is_instance_of::<PyDate>() {
            return Ok((PgType::DATE.oid(), false));
        }
        if obj.is_instance_of::<PyTime>() {
            let tzinfo = obj.getattr("tzinfo")?;
            let aware = !tzinfo.is_none() && !obj.call_method0("utcoffset")?.is_none();
            let oid = if aware {
                PgType::TIMETZ.oid()
            } else {
                PgType::TIME.oid()
            };
            return Ok((oid, false));
        }
        if obj.is_instance_of::<PyDelta>() {
            return Ok((PgType::INTERVAL.oid(), false));
        }
        let type_name = obj.get_type().name()?;
        let oid = match type_name.to_str()? {
            "memoryview" | "Binary" => PgType::BYTEA.oid(),
            "UUID" => PgType::UUID.oid(),
            "Decimal" => PgType::NUMERIC.oid(),
            "Jsonb" => PgType::JSONB.oid(),
            "Json" => PgType::JSON.oid(),
            _ => 0,
        };
        Ok((oid, false))
    }

    fn infer_pg_param_oid_py(obj: &Bound<'_, PyAny>, client_binding: bool) -> PyResult<u32> {
        if obj.is_none() {
            return Ok(0);
        }
        if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            let seq = obj.cast::<PySequence>()?;
            let len = seq.len()?;
            if len == 0 {
                return Ok(0);
            }
            let mut acc_oid: Option<u32> = None;
            let mut acc_is_int = false;
            let mut explicit_int = false;
            for i in 0..len {
                let el = seq.get_item(i)?;
                if el.is_none() {
                    continue;
                }
                let (el_oid, el_is_int) = if el.is_exact_instance_of::<PyInt>() {
                    (pg_integer_oid(&el, false), true)
                } else if el.is_instance_of::<PyList>() || el.is_instance_of::<PyTuple>() {
                    return Ok(0);
                } else if el.is_instance_of::<PyInt>()
                    && let Some(ty) = pg_integer_type(&el)
                {
                    explicit_int = true;
                    (ty.oid(), true)
                } else {
                    infer_pg_scalar_oid_py(&el, false)?
                };
                if el_oid == 0 {
                    return Ok(0);
                }
                match acc_oid {
                    None => {
                        acc_oid = Some(el_oid);
                        acc_is_int = el_is_int;
                    }
                    Some(cur) => {
                        if cur == el_oid && acc_is_int == el_is_int {
                            continue;
                        }
                        if acc_is_int && el_is_int {
                            if explicit_int {
                                return Err(pg_data_error(
                                    obj.py(),
                                    "cannot dump lists of mixed integer types",
                                ));
                            }
                            if let Some(w) = widen_pg_int_oid(cur, el_oid) {
                                acc_oid = Some(w);
                                continue;
                            }
                        }
                        return Ok(0);
                    }
                }
            }
            return Ok(acc_oid.map(scalar_oid_to_array_oid).unwrap_or(0));
        }
        let (oid, _) = infer_pg_scalar_oid_py(obj, client_binding)?;
        Ok(oid)
    }

    fn infer_pg_seq_oids_py(
        seq: &Bound<'_, PySequence>,
        client_binding: bool,
    ) -> PyResult<ParamOids> {
        let len = seq.len()?;
        if len <= super::PG_STACK_PARAM_CAP {
            let mut buf = [0u32; super::PG_STACK_PARAM_CAP];
            for (i, slot) in buf.iter_mut().take(len).enumerate() {
                let item = seq.get_item(i)?;
                *slot = infer_pg_param_oid_py(&item, client_binding)?;
            }
            Ok(ParamOids::Inline { buf, len })
        } else {
            let mut v = Vec::with_capacity(len);
            for i in 0..len {
                let item = seq.get_item(i)?;
                v.push(infer_pg_param_oid_py(&item, client_binding)?);
            }
            Ok(ParamOids::Heap(v))
        }
    }

    fn sqlite_err_to_py(py: Python<'_>, err: rusqlite::Error) -> PyErr {
        if let rusqlite::Error::SqlInputError { msg, .. } = err {
            return sqlite_operational_err_to_py(py, msg);
        }
        let msg = err.to_string();
        let Ok(sqlite3_mod) = py.import("sqlite3") else {
            return PyRuntimeError::new_err(msg);
        };
        let cls_name = match &err {
            rusqlite::Error::SqliteFailure(ffi_err, _) => match ffi_err.code {
                SqliteErrorCode::ConstraintViolation => "IntegrityError",
                SqliteErrorCode::TypeMismatch => "InterfaceError",
                SqliteErrorCode::TooBig => "DataError",
                SqliteErrorCode::OutOfMemory => return pyo3::exceptions::PyMemoryError::new_err(()),
                SqliteErrorCode::AuthorizationForStatementDenied => "DatabaseError",
                SqliteErrorCode::DatabaseBusy
                | SqliteErrorCode::DatabaseLocked
                | SqliteErrorCode::ReadOnly
                | SqliteErrorCode::CannotOpen
                | SqliteErrorCode::SystemIoFailure
                | SqliteErrorCode::DiskFull
                | SqliteErrorCode::DatabaseCorrupt
                | SqliteErrorCode::NotADatabase
                | SqliteErrorCode::Unknown => "OperationalError",
                SqliteErrorCode::ApiMisuse => "ProgrammingError",
                _ => "OperationalError",
            },
            rusqlite::Error::InvalidParameterCount(_, _)
            | rusqlite::Error::InvalidParameterName(_) => "ProgrammingError",
            _ => "DatabaseError",
        };
        if let Ok(exc_cls) = sqlite3_mod.getattr(cls_name) {
            if let Ok(val) = exc_cls.call1((msg.clone(),)) {
                return PyErr::from_value(val);
            }
        }
        PyRuntimeError::new_err(msg)
    }

    fn ensure_single_sqlite_statement(py: Python<'_>, sql: &str) -> PyResult<()> {
        if has_multiple_sql_statements(sql) {
            return Err(PyErr::from_value(py.import("sqlite3")?.call_method1(
                "ProgrammingError",
                ("You can only execute one statement at a time.",),
            )?));
        }
        Ok(())
    }

    fn sqlite_operational_err_to_py(py: Python<'_>, msg: String) -> PyErr {
        if let Ok(sqlite3_mod) = py.import("sqlite3") {
            if let Ok(exc_cls) = sqlite3_mod.getattr("OperationalError") {
                if let Ok(val) = exc_cls.call1((msg.clone(),)) {
                    return PyErr::from_value(val);
                }
            }
        }
        PyRuntimeError::new_err(msg)
    }

    fn sqlite_database_err_to_py(py: Python<'_>, msg: String) -> PyErr {
        if let Ok(sqlite3_mod) = py.import("sqlite3")
            && let Ok(exc_cls) = sqlite3_mod.getattr("DatabaseError")
            && let Ok(val) = exc_cls.call1((msg.clone(),))
        {
            return PyErr::from_value(val);
        }
        PyRuntimeError::new_err(msg)
    }

    fn sqlite_wire_err_to_py_opt<T>(py: Python<'_>, err: WireError) -> PyResult<Option<T>> {
        match err {
            WireError::Interrupted => {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                Err(sqlite_operational_err_to_py(py, "interrupted".to_string()))
            }
            WireError::AuthorizationDenied(msg) => {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                Err(sqlite_database_err_to_py(py, msg))
            }
            _ => {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                Ok(None)
            }
        }
    }

    fn run_sqlite_backup(
        py: Python<'_>,
        src: &SqliteConnection,
        dst: &mut SqliteConnection,
        pages: i32,
        name: &str,
        sleep_ms: u64,
        progress: Option<&Py<PyAny>>,
    ) -> PyResult<()> {
        let src_name = if name.eq_ignore_ascii_case("main") {
            SqliteDatabaseName::Main
        } else if name.eq_ignore_ascii_case("temp") {
            SqliteDatabaseName::Temp
        } else {
            SqliteDatabaseName::Attached(name)
        };
        let backup = SqliteBackup::new_with_names(src, src_name, dst, SqliteDatabaseName::Main)
            .map_err(|e| sqlite_err_to_py(py, e))?;
        let step_pages = if pages <= 0 { -1 } else { pages };
        loop {
            match backup.step(step_pages) {
                Ok(SqliteBackupStepResult::More) => {
                    if let Some(cb) = progress {
                        let p = backup.progress();
                        cb.call1(py, (0i32, p.remaining, p.pagecount))?;
                    }
                }
                Ok(SqliteBackupStepResult::Done) => {
                    if let Some(cb) = progress {
                        let p = backup.progress();
                        cb.call1(py, (101i32, p.remaining, p.pagecount))?;
                    }
                    break;
                }
                Ok(SqliteBackupStepResult::Busy) => {
                    if let Some(cb) = progress {
                        let p = backup.progress();
                        cb.call1(py, (5i32, p.remaining, p.pagecount))?;
                    }
                    if sleep_ms > 0 {
                        py.detach(|| std::thread::sleep(Duration::from_millis(sleep_ms)));
                    }
                }
                Ok(SqliteBackupStepResult::Locked) => {
                    if let Some(cb) = progress {
                        let p = backup.progress();
                        cb.call1(py, (6i32, p.remaining, p.pagecount))?;
                    }
                    if sleep_ms > 0 {
                        py.detach(|| std::thread::sleep(Duration::from_millis(sleep_ms)));
                    }
                }
                Ok(_) => {}
                Err(e) => return Err(sqlite_err_to_py(py, e)),
            }
        }
        Ok(())
    }

    fn build_pg_error_info_dict<'py>(
        py: Python<'py>,
        db_err: &postgres::error::DbError,
    ) -> PyResult<Bound<'py, PyDict>> {
        let info = PyDict::new(py);
        let set_str = |field: u8, value: &str| -> PyResult<()> {
            info.set_item(field as u32, PyBytes::new(py, value.as_bytes()))
        };
        set_str(b'S', db_err.severity())?;
        if let Some(parsed) = db_err.parsed_severity() {
            set_str(b'V', &parsed.to_string())?;
        }
        set_str(b'C', db_err.code().code())?;
        set_str(b'M', db_err.message())?;
        if let Some(detail) = db_err.detail() {
            set_str(b'D', detail)?;
        }
        if let Some(hint) = db_err.hint() {
            set_str(b'H', hint)?;
        }
        match db_err.position() {
            Some(postgres::error::ErrorPosition::Original(pos)) => {
                set_str(b'P', &pos.to_string())?;
            }
            Some(postgres::error::ErrorPosition::Internal { position, query }) => {
                set_str(b'p', &position.to_string())?;
                set_str(b'q', query)?;
            }
            None => {}
        }
        if let Some(where_) = db_err.where_() {
            set_str(b'W', where_)?;
        }
        if let Some(schema) = db_err.schema() {
            set_str(b's', schema)?;
        }
        if let Some(table) = db_err.table() {
            set_str(b't', table)?;
        }
        if let Some(column) = db_err.column() {
            set_str(b'c', column)?;
        }
        if let Some(datatype) = db_err.datatype() {
            set_str(b'd', datatype)?;
        }
        if let Some(constraint) = db_err.constraint() {
            set_str(b'n', constraint)?;
        }
        if let Some(file) = db_err.file() {
            set_str(b'F', file)?;
        }
        if let Some(line) = db_err.line() {
            set_str(b'L', &line.to_string())?;
        }
        if let Some(routine) = db_err.routine() {
            set_str(b'R', routine)?;
        }
        Ok(info)
    }

    fn pg_err_to_py(py: Python<'_>, err: postgres::Error) -> PyErr {
        let db_err = err.as_db_error();
        let msg = if let Some(db_err) = db_err {
            format_pg_db_error_message(
                db_err.message(),
                db_err.detail(),
                db_err.hint(),
                db_err.where_(),
            )
        } else {
            err.to_string()
        };
        let Ok(psycopg_mod) = py.import("psycopg") else {
            return PyRuntimeError::new_err(msg);
        };
        let sqlstate = err.code().map(|s| s.code());
        let exc_cls = sqlstate
            .and_then(|code| {
                let errors_mod = py.import("psycopg.errors").ok()?;
                errors_mod
                    .getattr("lookup")
                    .and_then(|f| f.call1((code,)))
                    .or_else(|_| {
                        errors_mod
                            .getattr("get_base_exception")
                            .and_then(|f| f.call1((code,)))
                    })
                    .ok()
            })
            .or_else(|| {
                psycopg_mod
                    .getattr(pg_fallback_exception_name(sqlstate))
                    .ok()
            });
        if let Some(exc_cls) = exc_cls {
            if let Some(db_err) = db_err {
                if let Ok(info) = build_pg_error_info_dict(py, db_err) {
                    let kwargs = PyDict::new(py);
                    if kwargs.set_item("info", info).is_ok() {
                        if let Ok(val) = exc_cls.call((msg.clone(),), Some(&kwargs)) {
                            return PyErr::from_value(val);
                        }
                    }
                }
            }
            if let Ok(val) = exc_cls.call1((msg.clone(),)) {
                return PyErr::from_value(val);
            }
        }
        PyRuntimeError::new_err(msg)
    }

    fn py_to_sqlite_value(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<SqliteValue> {
        if obj.is_none() {
            return Ok(SqliteValue::Null);
        }
        if obj.is_instance_of::<PyBool>() {
            let b: bool = obj.extract()?;
            return Ok(SqliteValue::Integer(if b { 1 } else { 0 }));
        }
        if obj.is_instance_of::<PyInt>() {
            let n: i64 = obj.extract().map_err(|err: PyErr| {
                if err.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) {
                    pyo3::exceptions::PyOverflowError::new_err(
                        "Python int too large to convert to SQLite INTEGER",
                    )
                } else {
                    err
                }
            })?;
            return Ok(SqliteValue::Integer(n));
        }
        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            return Ok(SqliteValue::Real(f));
        }
        if obj.is_instance_of::<PyString>() {
            return Ok(SqliteValue::Text(obj.extract()?));
        }
        if obj.is_instance_of::<PyBytes>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(SqliteValue::Blob(b));
        }
        if obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(SqliteValue::Blob(b));
        }
        Ok(SqliteValue::Blob(sqlite_buffer_bytes(obj)?.extract()?))
    }

    fn sqlite_buffer_bytes<'py>(obj: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let view = pyo3::types::PyMemoryView::from(obj)?;
        if !view.getattr("c_contiguous")?.is_truthy()? {
            return Err(pyo3::exceptions::PyBufferError::new_err(
                "memoryview: underlying buffer is not C-contiguous",
            ));
        }
        view.call_method0("tobytes")
    }

    fn sqlite_value_ref_to_py<'py>(
        py: Python<'py>,
        vref: SqliteValueRef<'_>,
        on_invalid_text: impl FnOnce() -> PyResult<()>,
    ) -> PyResult<Bound<'py, PyAny>> {
        match vref {
            SqliteValueRef::Null => Ok(py.None().into_bound(py)),
            SqliteValueRef::Integer(n) => Ok(n.into_pyobject(py)?.into_any()),
            SqliteValueRef::Real(f) => Ok(f.into_pyobject(py)?.into_any()),
            SqliteValueRef::Text(b) => match std::str::from_utf8(b) {
                Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                Err(_) => {
                    on_invalid_text()?;
                    Ok(PyBytes::new(py, b).into_any())
                }
            },
            SqliteValueRef::Blob(b) => Ok(PyBytes::new(py, b).into_any()),
        }
    }

    fn sqlite_limit_from_i32(cat: i32) -> Option<Limit> {
        match cat {
            0 => Some(Limit::SQLITE_LIMIT_LENGTH),
            1 => Some(Limit::SQLITE_LIMIT_SQL_LENGTH),
            2 => Some(Limit::SQLITE_LIMIT_COLUMN),
            3 => Some(Limit::SQLITE_LIMIT_EXPR_DEPTH),
            4 => Some(Limit::SQLITE_LIMIT_COMPOUND_SELECT),
            5 => Some(Limit::SQLITE_LIMIT_VDBE_OP),
            6 => Some(Limit::SQLITE_LIMIT_FUNCTION_ARG),
            7 => Some(Limit::SQLITE_LIMIT_ATTACHED),
            8 => Some(Limit::SQLITE_LIMIT_LIKE_PATTERN_LENGTH),
            9 => Some(Limit::SQLITE_LIMIT_VARIABLE_NUMBER),
            10 => Some(Limit::SQLITE_LIMIT_TRIGGER_DEPTH),
            11 => Some(Limit::SQLITE_LIMIT_WORKER_THREADS),
            _ => None,
        }
    }

    fn sqlite_callback_args<'py>(
        py: Python<'py>,
        ctx: &SqliteFuncContext<'_>,
    ) -> PyResult<Bound<'py, PyTuple>> {
        let mut args = Vec::with_capacity(ctx.len());
        for i in 0..ctx.len() {
            let arg = match ctx.get_raw(i) {
                SqliteValueRef::Text(bytes) => std::str::from_utf8(bytes)
                    .map_err(|_| PyValueError::new_err("invalid SQLite text"))?
                    .into_pyobject(py)?
                    .into_any(),
                value => sqlite_value_ref_to_py(py, value, || Ok(()))?,
            };
            args.push(arg);
        }
        PyTuple::new(py, args)
    }

    fn sqlite_callback_error(
        py: Python<'_>,
        err: PyErr,
        message: &'static str,
    ) -> rusqlite::Error {
        let code = if err.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) {
            rusqlite::ffi::SQLITE_TOOBIG
        } else if err.is_instance_of::<pyo3::exceptions::PyMemoryError>(py) {
            rusqlite::ffi::SQLITE_NOMEM
        } else {
            return rusqlite::Error::UserFunctionError(message.into());
        };
        rusqlite::Error::SqliteFailure(rusqlite::ffi::Error::new(code), None)
    }

    struct PySqliteAggregate {
        cls: AssertUnwindSafe<Py<PyAny>>,
    }

    impl Aggregate<AssertUnwindSafe<Py<PyAny>>, SqliteValue> for PySqliteAggregate {
        fn init(
            &self,
            _ctx: &mut SqliteFuncContext<'_>,
        ) -> rusqlite::Result<AssertUnwindSafe<Py<PyAny>>> {
            Python::attach(|py| {
                self.cls.0.call0(py).map(AssertUnwindSafe).map_err(|err| {
                    sqlite_callback_error(
                        py,
                        err,
                        "user-defined aggregate's '__init__' method raised error",
                    )
                })
            })
        }

        fn step(
            &self,
            ctx: &mut SqliteFuncContext<'_>,
            acc: &mut AssertUnwindSafe<Py<PyAny>>,
        ) -> rusqlite::Result<()> {
            Python::attach(|py| {
                sqlite_callback_args(py, ctx)
                    .and_then(|args| acc.0.call_method1(py, "step", args))
                    .map(|_| ())
                    .map_err(|err| {
                        sqlite_callback_error(
                            py,
                            err,
                            "user-defined aggregate's 'step' method raised error",
                        )
                    })
            })
        }

        fn finalize(
            &self,
            _ctx: &mut SqliteFuncContext<'_>,
            acc: Option<AssertUnwindSafe<Py<PyAny>>>,
        ) -> rusqlite::Result<SqliteValue> {
            Python::attach(|py| {
                let Some(inst) = acc else {
                    return Ok(SqliteValue::Null);
                };
                inst.0
                    .call_method0(py, "finalize")
                    .and_then(|res| py_to_sqlite_value(py, res.bind(py)))
                    .map_err(|err| {
                        sqlite_callback_error(
                            py,
                            err,
                            "user-defined aggregate's 'finalize' method raised error",
                        )
                    })
            })
        }
    }

    fn parse_wire_relation_specs<'py>(
        relations: &Bound<'py, PyList>,
        dunder_new: &Bound<'py, PyString>,
    ) -> PyResult<Vec<WireRelationSpec<'py>>> {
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

            let rel_new = rel_cls.getattr(dunder_new)?;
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
        Ok(rel_specs)
    }

    #[allow(clippy::too_many_arguments)]
    fn hydrate_pg_rows_to_models<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        if pg_rows.is_empty() {
            return Ok(Some(PyList::empty(py)));
        }
        let field_count = attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let mut cache = WirePyCache::new(py)?;

        let model_new = model_cls.getattr(keys.dunder_new.bind(py))?;
        let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let attname_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..field_count]
        } else {
            heap_ptrs = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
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
                    attname_ptrs,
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

    #[allow(clippy::too_many_arguments)]
    fn hydrate_pg_rows_to_models_with_relations<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        base_attnames: &Bound<'py, PyTuple>,
        base_coercions: &[u8],
        base_use_inline: bool,
        relations: &Bound<'py, PyList>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        if pg_rows.is_empty() {
            return Ok(Some(PyList::empty(py)));
        }
        let base_count = base_attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let key_fields_cache = keys.fields_cache.as_ptr();
        let mut cache = WirePyCache::new(py)?;

        let dunder_new = keys.dunder_new.bind(py);
        let base_new = model_cls.getattr(dunder_new)?;
        let state_new = state_cls.getattr(dunder_new)?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let base_attname_ptrs: &[*mut ffi::PyObject] = if base_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(base_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..base_count]
        } else {
            heap_ptrs = Vec::with_capacity(base_count);
            unsafe {
                for idx in 0..base_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };
        let rel_specs = parse_wire_relation_specs(relations, dunder_new)?;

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
                    key_state,
                    key_db,
                    key_adding,
                    key_fields_cache,
                    base_attname_ptrs,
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

    fn hydrate_pg_rows_to_values<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        if pg_rows.is_empty() {
            return Ok(Some(PyList::empty(py)));
        }
        let field_count = field_names.len();
        let mut cache = WirePyCache::new(py)?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let key_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..field_count]
        } else {
            heap_ptrs = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };
        let list_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
        if list_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let result = unsafe { OwnedPyPtr::from_new(py, list_ptr)? };
        for (row_idx, row) in pg_rows.iter().enumerate() {
            let step: Result<(), WireError> = (|| unsafe {
                let dict_ptr = ffi::PyDict_New();
                if dict_ptr.is_null() {
                    return Err(WireError::CoercionFailed);
                }
                let row_dict = OwnedPyPtr::from_new(py, dict_ptr)
                    .map_err(|_| WireError::CoercionFailed)?;
                for (col_idx, &k_ptr) in key_ptrs.iter().enumerate() {
                    let coercion = col_coercions.get(col_idx).copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(py, col_idx, coercion, &mut cache)?;
                    if ffi::PyDict_SetItem(row_dict.as_ptr(), k_ptr, val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
                ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, row_dict.into_raw());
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

    fn hydrate_pg_rows_to_values_list<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        col_coercions: &[u8],
        flat: bool,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        if pg_rows.is_empty() {
            return Ok(Some(PyList::empty(py)));
        }
        let mut cache = WirePyCache::new(py)?;
        let list_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
        if list_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let result = unsafe { OwnedPyPtr::from_new(py, list_ptr)? };
        let field_count = col_coercions.len();

        for (row_idx, row) in pg_rows.iter().enumerate() {
            let step: Result<(), WireError> = (|| unsafe {
                if flat {
                    let coercion = col_coercions.first().copied().unwrap_or(COERCE_NONE);
                    let val = row.decode_cell(py, 0, coercion, &mut cache)?;
                    ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, val.into_raw());
                } else {
                    let out_tuple =
                        OwnedPyPtr::from_new(py, ffi::PyTuple_New(field_count as isize))
                            .map_err(|_| WireError::CoercionFailed)?;
                    for col_idx in 0..field_count {
                        let coercion = col_coercions[col_idx];
                        let val = row.decode_cell(py, col_idx, coercion, &mut cache)?;
                        ffi::PyTuple_SET_ITEM(out_tuple.as_ptr(), col_idx as isize, val.into_raw());
                    }
                    ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, out_tuple.into_raw());
                }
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

        fn decode_pg_count(pg_rows: &[PgRow]) -> Option<i64> {
        match pg_rows.first() {
            None => Some(0),
            Some(row) => {
                let col = row.columns().first()?;
                match *col.type_() {
                    PgType::INT8 => row.try_get::<_, Option<i64>>(0).ok().map(|v| v.unwrap_or(0)),
                    PgType::INT4 => row
                        .try_get::<_, Option<i32>>(0)
                        .ok()
                        .map(|v| v.unwrap_or(0) as i64),
                    PgType::INT2 => row
                        .try_get::<_, Option<i16>>(0)
                        .ok()
                        .map(|v| v.unwrap_or(0) as i64),
                    _ => None,
                }
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn hydrate_sqlite_rows_to_models<'py>(
        py: Python<'py>,
        rows: &mut rusqlite::Rows<'_>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
    ) -> Result<Bound<'py, PyList>, WireError> {
        let field_count = attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let mut cache = WirePyCache::new(py).map_err(|_| WireError::CoercionFailed)?;
        let model_new = model_cls
            .getattr(keys.dunder_new.bind(py))
            .map_err(|_| WireError::CoercionFailed)?;
        let state_new = state_cls
            .getattr(keys.dunder_new.bind(py))
            .map_err(|_| WireError::CoercionFailed)?;

        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let attname_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..field_count]
        } else {
            heap_ptrs = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };

        let result = PyList::empty(py);
        while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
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
                    attname_ptrs,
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
        Ok(result)
    }

    #[allow(clippy::too_many_arguments)]
    fn hydrate_sqlite_rows_to_models_with_relations<'py>(
        py: Python<'py>,
        rows: &mut rusqlite::Rows<'_>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        base_attnames: &Bound<'py, PyTuple>,
        base_coercions: &[u8],
        base_use_inline: bool,
        relations: &Bound<'py, PyList>,
    ) -> Result<Bound<'py, PyList>, WireError> {
        let base_count = base_attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let key_fields_cache = keys.fields_cache.as_ptr();
        let mut cache = WirePyCache::new(py).map_err(|_| WireError::CoercionFailed)?;
        let dunder_new = keys.dunder_new.bind(py);
        let base_new = model_cls
            .getattr(dunder_new)
            .map_err(|_| WireError::CoercionFailed)?;
        let state_new = state_cls
            .getattr(dunder_new)
            .map_err(|_| WireError::CoercionFailed)?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let base_attname_ptrs: &[*mut ffi::PyObject] = if base_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(base_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..base_count]
        } else {
            heap_ptrs = Vec::with_capacity(base_count);
            unsafe {
                for idx in 0..base_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };
        let rel_specs =
            parse_wire_relation_specs(relations, dunder_new).map_err(|_| WireError::CoercionFailed)?;

        let result = PyList::empty(py);
        while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
            unsafe {
                let base_inst = hydrate_row_with_relations(
                    py,
                    row,
                    base_new.as_ptr(),
                    model_cls.as_ptr(),
                    state_new.as_ptr(),
                    state_cls.as_ptr(),
                    db_alias.as_ptr(),
                    key_state,
                    key_db,
                    key_adding,
                    key_fields_cache,
                    base_attname_ptrs,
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
        Ok(result)
    }

    fn hydrate_sqlite_rows_to_values<'py>(
        py: Python<'py>,
        rows: &mut rusqlite::Rows<'_>,
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
    ) -> Result<Bound<'py, PyList>, WireError> {
        let field_count = field_names.len();
        let mut cache = WirePyCache::new(py).map_err(|_| WireError::CoercionFailed)?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let key_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..field_count]
        } else {
            heap_ptrs = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };
        let result = PyList::empty(py);
        while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
            let row_dict = PyDict::new(py);
            unsafe {
                for (col_idx, &k_ptr) in key_ptrs.iter().enumerate() {
                    let coercion = col_coercions.get(col_idx).copied().unwrap_or(COERCE_NONE);
                    let val = <SqliteRow<'_> as WireRow>::decode_cell(
                        row,
                        py,
                        col_idx,
                        coercion,
                        &mut cache,
                    )?;
                    if ffi::PyDict_SetItem(row_dict.as_ptr(), k_ptr, val.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
                if ffi::PyList_Append(result.as_ptr(), row_dict.as_ptr()) != 0 {
                    return Err(WireError::CoercionFailed);
                }
            }
        }
        Ok(result)
    }

    fn hydrate_sqlite_rows_to_values_list<'py>(
        py: Python<'py>,
        rows: &mut rusqlite::Rows<'_>,
        col_coercions: &[u8],
        flat: bool,
    ) -> Result<Bound<'py, PyList>, WireError> {
        let mut cache = WirePyCache::new(py).map_err(|_| WireError::CoercionFailed)?;
        let field_count = col_coercions.len();
        let result = PyList::empty(py);
        while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
            unsafe {
                if flat {
                    let coercion = col_coercions.first().copied().unwrap_or(COERCE_NONE);
                    let val = <SqliteRow<'_> as WireRow>::decode_cell(
                        row,
                        py,
                        0,
                        coercion,
                        &mut cache,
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
                        let val = <SqliteRow<'_> as WireRow>::decode_cell(
                            row,
                            py,
                            col_idx,
                            coercion,
                            &mut cache,
                        )?;
                        ffi::PyTuple_SET_ITEM(
                            out_tuple.as_ptr(),
                            col_idx as isize,
                            val.into_raw(),
                        );
                    }
                    if ffi::PyList_Append(result.as_ptr(), out_tuple.as_ptr()) != 0 {
                        return Err(WireError::CoercionFailed);
                    }
                }
            }
        }
        Ok(result)
    }

    fn sqlite_programming_err_to_py(py: Python<'_>, msg: String) -> PyErr {
        match py
            .import("sqlite3")
            .and_then(|m| m.call_method1("ProgrammingError", (msg,)))
        {
            Ok(value) => PyErr::from_value(value),
            Err(err) => err,
        }
    }

    struct SqliteAdapters {
        registry: Py<PyDict>,
        protocol: Py<PyAny>,
        adapt: Py<PyAny>,
    }

    impl SqliteAdapters {
        fn get(py: Python<'_>) -> PyResult<&'static Self> {
            static ADAPTERS: PyOnceLock<SqliteAdapters> = PyOnceLock::new();
            ADAPTERS.get_or_try_init(py, || {
                let sqlite = py.import("sqlite3")?;
                Ok(Self {
                    registry: sqlite.getattr("adapters")?.cast_into::<PyDict>()?.unbind(),
                    protocol: sqlite.getattr("PrepareProtocol")?.unbind(),
                    adapt: sqlite.getattr("adapt")?.unbind(),
                })
            })
        }

        fn direct_row(&self, params: &Bound<'_, PyAny>) -> PyResult<bool> {
            if !params.is_exact_instance_of::<PyTuple>()
                && !params.is_exact_instance_of::<PyList>()
            {
                return Ok(false);
            }
            let py = params.py();
            let registry = self.registry.bind(py);
            let protocol = self.protocol.bind(py);
            for value in params.try_iter()? {
                let value = value?;
                let primitive = value.is_none()
                    || value.is_exact_instance_of::<PyInt>()
                    || value.is_exact_instance_of::<PyFloat>()
                    || value.is_exact_instance_of::<PyString>()
                    || value.is_exact_instance_of::<PyBytes>()
                    || value.is_exact_instance_of::<PyBool>()
                    || value.is_exact_instance_of::<PyByteArray>();
                if !primitive || registry.contains((value.get_type(), protocol))? {
                    return Ok(false);
                }
            }
            Ok(true)
        }

        fn adapt_value<'py>(
            &self,
            idx: usize,
            value: &Bound<'py, PyAny>,
            pending_result: bool,
        ) -> PyResult<Bound<'py, PyAny>> {
            let py = value.py();
            let adapted = self.adapt.bind(py).call1((value, self.protocol.bind(py), value))?;
            let value = if adapted.is_none()
                || adapted.is_instance_of::<PyInt>()
                || adapted.is_instance_of::<PyFloat>()
                || adapted.is_instance_of::<PyString>()
                || adapted.is_instance_of::<PyBytes>()
            {
                adapted
            } else if unsafe { ffi::PyObject_CheckBuffer(adapted.as_ptr()) } != 0 {
                sqlite_buffer_bytes(&adapted)?
            } else if pending_result {
                return Err(sqlite_database_err_to_py(py, "another row available".to_owned()));
            } else {
                let ty = adapted.get_type().name()?;
                return Err(sqlite_programming_err_to_py(
                    py,
                    format!("Error binding parameter {idx}: type '{ty}' is not supported"),
                ));
            };
            if pending_result {
                return Err(PyErr::from_value(py.import("sqlite3")?.call_method1(
                    "InterfaceError",
                    ("bad parameter or other API misuse",),
                )?));
            }
            Ok(value)
        }

        fn adapt_row<'py>(
            &self,
            names: &[Option<String>],
            row: &Bound<'py, PyAny>,
            pending_result: bool,
        ) -> PyResult<Bound<'py, PyTuple>> {
            let py = row.py();
            let mut values = Vec::with_capacity(names.len());
            if let Ok(mapping) = row.cast::<PyMapping>() {
                for (i, name) in names.iter().enumerate() {
                    let idx = i + 1;
                    let key = name.as_deref().ok_or_else(|| {
                        sqlite_programming_err_to_py(
                            py,
                            format!("Binding {idx} has no name, but you supplied a dictionary (which has only names)."),
                        )
                    })?;
                    let key = &key[1..];
                    let value = mapping.get_item(key).map_err(|err| {
                        if err.is_instance_of::<PyKeyError>(py) {
                            sqlite_programming_err_to_py(
                                py,
                                format!("You did not supply a value for binding parameter :{key}."),
                            )
                        } else {
                            err
                        }
                    })?;
                    values.push(self.adapt_value(idx, &value, pending_result)?);
                }
            } else {
                let seq = row.cast::<PySequence>().map_err(|_| {
                    sqlite_programming_err_to_py(py, "parameters are of unsupported type".to_owned())
                })?;
                ensure_sqlite_param_count(py, names.len(), seq.len()?)?;
                for (i, name) in names.iter().enumerate() {
                    if let Some(name) = name
                        && !name.starts_with('?')
                    {
                        let message = format!(
                            "Binding {} ('{name}') is a named parameter, but you supplied a sequence which requires nameless (qmark) placeholders.",
                            i + 1
                        );
                        if py.version_info() >= (3, 14) {
                            return Err(sqlite_programming_err_to_py(py, message));
                        }
                        let warning = std::ffi::CString::new(format!(
                            "{message} Starting with Python 3.14 an sqlite3.ProgrammingError will be raised."
                        ))?;
                        PyErr::warn(
                            py,
                            &py.get_type::<pyo3::exceptions::PyDeprecationWarning>(),
                            &warning,
                            1,
                        )?;
                    }
                    values.push(self.adapt_value(i + 1, &seq.get_item(i)?, pending_result)?);
                }
            }
            PyTuple::new(py, values)
        }
    }

    fn ensure_sqlite_param_count(py: Python<'_>, expected: usize, given: usize) -> PyResult<()> {
        if given == expected {
            return Ok(());
        }
        Err(sqlite_programming_err_to_py(
            py,
            format!(
                "Incorrect number of bindings supplied. The current statement uses {expected}, and there are {given} supplied."
            ),
        ))
    }

    fn bind_sqlite_params(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        params: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<()> {
        let expected = stmt.parameter_count();
        let Some(p) = params else {
            return ensure_sqlite_param_count(py, expected, 0);
        };
        let seq = p.cast::<PySequence>()?;
        ensure_sqlite_param_count(py, expected, seq.len()?)?;
        for idx in 0..expected {
            let item = seq.get_item(idx)?;
            let val = py_to_sqlite_value(py, &item)?;
            stmt.raw_bind_parameter(idx + 1, val)
                .map_err(|e| sqlite_err_to_py(py, e))?;
        }
        Ok(())
    }

    struct ActiveSqliteHook<'a>(&'a AtomicBool);

    impl<'a> ActiveSqliteHook<'a> {
        fn enter(flag: &'a AtomicBool) -> Self {
            flag.store(true, Ordering::Relaxed);
            Self(flag)
        }
    }

    impl Drop for ActiveSqliteHook<'_> {
        fn drop(&mut self) {
            self.0.store(false, Ordering::Relaxed);
        }
    }

    type SqliteColumns = Vec<(String, Option<String>)>;
    type SqliteExecution<'py> = (
        Bound<'py, PyList>,
        Option<SqliteColumns>,
        i64,
        Option<i64>,
    );

    struct SqliteChunk<'py> {
        rows: Bound<'py, PyList>,
        columns: Option<SqliteColumns>,
        more: bool,
    }

    struct SqliteSessionState {
        core: std::cell::RefCell<SqliteSessionCore>,
        in_hook: Arc<AtomicBool>,
        deferred_closes: std::cell::RefCell<Vec<u64>>,
    }

    struct SqliteAccess<'a, G: Deref<Target = SqliteSessionCore>> {
        core: G,
        deferred_closes: &'a std::cell::RefCell<Vec<u64>>,
    }

    impl<G: Deref<Target = SqliteSessionCore>> Deref for SqliteAccess<'_, G> {
        type Target = SqliteSessionCore;

        fn deref(&self) -> &Self::Target {
            &self.core
        }
    }

    impl<G: DerefMut<Target = SqliteSessionCore>> DerefMut for SqliteAccess<'_, G> {
        fn deref_mut(&mut self) -> &mut Self::Target {
            &mut self.core
        }
    }

    impl<G: Deref<Target = SqliteSessionCore>> Drop for SqliteAccess<'_, G> {
        fn drop(&mut self) {
            if !self.deferred_closes.borrow().is_empty() {
                let keys = self.deferred_closes.take();
                if let Some(db) = &self.core.conn {
                    for key in keys {
                        db.discard(key);
                    }
                }
            }
        }
    }

    impl SqliteSessionState {
        fn access<G: Deref<Target = SqliteSessionCore>>(&self, core: G) -> SqliteAccess<'_, G> {
            SqliteAccess {
                core,
                deferred_closes: &self.deferred_closes,
            }
        }

        fn read(&self, py: Python<'_>) -> PyResult<impl Deref<Target = SqliteSessionCore> + '_> {
            if self.in_hook.load(Ordering::Relaxed) {
                return Err(sqlite_programming_err_to_py(
                    py,
                    "Cannot reenter a SQLite authorizer or progress handler.".to_owned(),
                ));
            }
            Ok(self.access(self.core.try_borrow().map_err(|_| Self::busy(py))?))
        }

        fn write(&self, py: Python<'_>) -> PyResult<impl DerefMut<Target = SqliteSessionCore> + '_> {
            Ok(self.access(self.core.try_borrow_mut().map_err(|_| Self::busy(py))?))
        }

        fn busy(py: Python<'_>) -> PyErr {
            sqlite_programming_err_to_py(py, "SQLite connection is busy.".to_owned())
        }
    }

    #[pyclass]
    pub struct RustSqliteSession {
        owner_pid: u32,
        inner: parking_lot::ReentrantMutex<SqliteSessionState>,
    }

    impl RustSqliteSession {
        fn dbapi_connection<'a>(
            py: Python<'_>,
            guard: &'a SqliteSessionCore,
        ) -> PyResult<&'a super::sqlite_cursor::SessionDb> {
            guard.conn.as_ref().ok_or_else(|| {
                sqlite_programming_err_to_py(py, "Cannot operate on a closed database.".to_owned())
            })
        }

        fn dbapi_guard(
            &self,
            py: Python<'_>,
        ) -> PyResult<parking_lot::ReentrantMutexGuard<'_, SqliteSessionState>> {
            self.ensure_owner_pid(py)?;
            Ok(self.inner.lock_py_attached(py))
        }

        fn prepare_bindings<'a>(
            guard: &'a SqliteSessionCore,
            py: Python<'_>,
            sql: &str,
            batch: bool,
        ) -> PyResult<rusqlite::CachedStatement<'a>> {
            let conn = Self::dbapi_connection(py, guard)?;
            let stmt = conn.prepare_cached(sql).map_err(|e| sqlite_err_to_py(py, e))?;
            if batch && stmt.readonly() {
                return Err(sqlite_programming_err_to_py(
                    py,
                    "executemany() can only execute DML statements.".to_owned(),
                ));
            }
            SqliteSessionCore::maybe_begin_implicit_tx(conn, guard.isolation_level.as_deref(), sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            Ok(stmt)
        }

        fn may_have_named_params(sql: &str) -> bool {
            sql.contains([':', '@', '$', '#'])
        }

        fn parameter_names(stmt: &rusqlite::Statement<'_>) -> Vec<Option<String>> {
            (1..=stmt.parameter_count())
                .map(|i| stmt.parameter_name(i).map(str::to_owned))
                .collect()
        }

        fn dbapi_columns(stmt: &rusqlite::Statement<'_>) -> SqliteColumns {
            stmt.columns()
                .into_iter()
                .map(|c| (c.name().to_owned(), c.decl_type().map(str::to_owned)))
                .collect::<Vec<_>>()
        }

        fn read_dbapi_rows<'py>(
            py: Python<'py>,
            rows: &mut rusqlite::Rows<'_>,
            invalid_text: Option<&Bound<'py, PyDict>>,
            limit: Option<usize>,
            describe: bool,
        ) -> PyResult<SqliteChunk<'py>> {
            let mut col_meta = None;
            let mut width = 0;
            let out_rows = PyList::empty(py);
            let mut more = false;
            while let Some(row) = rows.next().map_err(|e| sqlite_err_to_py(py, e))? {
                if width == 0 {
                    width = row.as_ref().column_count();
                    if describe {
                        col_meta = Some(Self::dbapi_columns(row.as_ref()));
                    }
                }
                let tup_ptr = unsafe { ffi::PyTuple_New(width as isize) };
                if tup_ptr.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let tup = unsafe { OwnedPyPtr::from_new(py, tup_ptr)? };
                for idx in 0..width {
                    let vref = row.get_ref(idx).map_err(|e| sqlite_err_to_py(py, e))?;
                    let py_val = sqlite_value_ref_to_py(py, vref, || {
                        if let Some(cells) = invalid_text {
                            let row_idx = if limit.is_some() {
                                more = true;
                                0
                            } else {
                                out_rows.len()
                            };
                            let name = row.as_ref().column_name(idx).map_err(|e| sqlite_err_to_py(py, e))?;
                            cells.set_item((row_idx, idx), name)?;
                        }
                        Ok(())
                    })?;
                    unsafe {
                        ffi::PyTuple_SET_ITEM(tup.as_ptr(), idx as isize, py_val.into_ptr());
                    }
                }
                unsafe {
                    if ffi::PyList_Append(out_rows.as_ptr(), tup.as_ptr()) != 0 {
                        return Err(PyErr::fetch(py));
                    }
                }
                if more || limit == Some(out_rows.len()) {
                    more = true;
                    break;
                }
            }
            Ok(SqliteChunk {
                rows: out_rows,
                columns: col_meta,
                more,
            })
        }

        fn next_cursor_rows<'py>(
            py: Python<'py>,
            db: &super::sqlite_cursor::SessionDb,
            key: u64,
            invalid_text: Option<&Bound<'py, PyDict>>,
            limit: usize,
            describe: bool,
        ) -> PyResult<SqliteChunk<'py>> {
            db.advance(key, |rows| {
                let chunk = Self::read_dbapi_rows(py, rows, invalid_text, Some(limit), describe)?;
                let more = chunk.more;
                Ok((chunk, more))
            })
            .ok_or_else(|| sqlite_programming_err_to_py(py, "Cursor has no active result.".to_owned()))?
        }

        fn execute_batch_row(
            py: Python<'_>,
            stmt: &mut rusqlite::Statement<'_>,
            row: &Bound<'_, PyAny>,
        ) -> PyResult<i64> {
            stmt.clear_bindings();
            bind_sqlite_params(py, stmt, Some(row))?;
            stmt.raw_execute()
                .map(|n| n as i64)
                .map_err(|e| sqlite_err_to_py(py, e))
        }

        #[inline]
        fn discard_if_forked(&self) -> bool {
            if std::process::id() != self.owner_pid {
                if let Some(state) = self.inner.try_lock()
                    && let Ok(mut guard) = state.core.try_borrow_mut()
                {
                    guard.discard_inherited_after_fork();
                }
                true
            } else {
                false
            }
        }

        #[inline]
        fn ensure_owner_pid(&self, py: Python<'_>) -> PyResult<()> {
            let pid = std::process::id();
            if pid != self.owner_pid {
                if let Some(state) = self.inner.try_lock()
                    && let Ok(mut guard) = state.core.try_borrow_mut()
                {
                    guard.discard_inherited_after_fork();
                }
                return Err(sqlite_operational_err_to_py(
                    py,
                    format!(
                        "SQLite session created in PID {} cannot be used in forked child PID {pid}",
                        self.owner_pid
                    ),
                ));
            }
            Ok(())
        }
    }

    #[pymethods]
    impl RustSqliteSession {
        #[new]
        #[pyo3(signature = (path, uri=true, timeout_ms=5000))]
        fn new(py: Python<'_>, path: &str, uri: bool, timeout_ms: u64) -> PyResult<Self> {
            let core = SqliteSessionCore::open(path, uri, timeout_ms)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            Ok(Self {
                owner_pid: std::process::id(),
                inner: parking_lot::ReentrantMutex::new(SqliteSessionState {
                    core: std::cell::RefCell::new(core),
                    in_hook: Arc::default(),
                    deferred_closes: Default::default(),
                }),
            })
        }

        #[getter]
        fn owner_pid(&self) -> u32 {
            self.owner_pid
        }

        fn discard_after_fork(&self) {
            let _ = self.discard_if_forked();
        }

        #[staticmethod]
        fn sqlite_version_info() -> (i32, i32, i32) {
            let v = rusqlite::version_number();
            (v / 1_000_000, (v / 1_000) % 1_000, v % 1_000)
        }

        #[getter]
        fn in_transaction(&self, py: Python<'_>) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(false);
            }
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            Ok(guard
                .conn
                .as_ref()
                .map(|c| !c.is_autocommit())
                .unwrap_or(false))
        }

        #[getter]
        fn isolation_level(&self, py: Python<'_>) -> PyResult<Option<String>> {
            if self.discard_if_forked() {
                return Ok(None);
            }
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            Self::dbapi_connection(py, &guard)?;
            Ok(guard.isolation_level.clone())
        }

        #[setter]
        fn set_isolation_level(&self, py: Python<'_>, level: &Bound<'_, PyAny>) -> PyResult<()> {
            self.ensure_owner_pid(py)?;
            if level.is_none() {
                let state = self.inner.lock_py_attached(py);
                let mut guard = state.write(py)?;
                Self::dbapi_connection(py, &guard)?;
                guard.isolation_level = None;
                guard.commit_tx().map_err(|e| sqlite_err_to_py(py, e))?;
            } else {
                let value = level.cast::<PyString>().map_err(|_| {
                    pyo3::exceptions::PyTypeError::new_err("isolation_level must be str or None")
                })?.to_str()?;
                if value.contains('\0') {
                    return Err(PyValueError::new_err("embedded null character"));
                }
                let mode = ["", "DEFERRED", "IMMEDIATE", "EXCLUSIVE"]
                    .into_iter()
                    .find(|mode| mode.eq_ignore_ascii_case(value))
                    .ok_or_else(|| PyValueError::new_err(
                        "isolation_level string must be '', 'DEFERRED', 'IMMEDIATE', or 'EXCLUSIVE'",
                    ))?;
                self.inner.lock_py_attached(py).write(py)?.isolation_level = Some(mode.to_owned());
            }
            Ok(())
        }

        fn is_closed(&self, py: Python<'_>) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(true);
            }
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            Ok(guard.conn.is_none())
        }

        fn close(&self, py: Python<'_>) -> PyResult<()> {
            if self.discard_if_forked() {
                return Ok(());
            }
            let state = self.inner.lock_py_attached(py);
            let mut guard = state.write(py)?;
            guard.sql_cache.get_mut().clear();
            guard.conn = None;
            Ok(())
        }

        #[pyo3(signature = (mode=None))]
        fn begin(&self, py: Python<'_>, mode: Option<&str>) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            guard.begin_tx(mode).map_err(|e| sqlite_err_to_py(py, e))
        }

        fn execute_control(&self, py: Python<'_>, sql: &str) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            guard
                .execute_control_sql(sql)
                .map_err(|e| sqlite_err_to_py(py, e))
        }

        fn commit(&self, py: Python<'_>) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            guard.commit_tx().map_err(|e| sqlite_err_to_py(py, e))
        }

        fn rollback(&self, py: Python<'_>) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            guard.rollback_tx().map_err(|e| sqlite_err_to_py(py, e))
        }

        fn getlimit(&self, py: Python<'_>, category: i32) -> PyResult<i32> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let lim = sqlite_limit_from_i32(category)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported limit: {category}")))?;
            conn.limit(lim).map_err(|e| sqlite_err_to_py(py, e))
        }

        fn setlimit(&self, py: Python<'_>, category: i32, limit: i32) -> PyResult<i32> {
            let state = self.dbapi_guard(py)?;
            let guard = state.write(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let lim = sqlite_limit_from_i32(category)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported limit: {category}")))?;
            conn.set_limit(lim, limit)
                .map_err(|e| sqlite_err_to_py(py, e))
        }

        #[pyo3(signature = (name, nargs, func, deterministic=false))]
        fn create_function(
            &self,
            py: Python<'_>,
            name: &str,
            nargs: i32,
            func: Py<PyAny>,
            deterministic: bool,
        ) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.write(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let flags = if deterministic {
                FunctionFlags::SQLITE_UTF8 | FunctionFlags::SQLITE_DETERMINISTIC
            } else {
                FunctionFlags::SQLITE_UTF8
            };
            let func_wrap = AssertUnwindSafe(func);
            conn.create_scalar_function(name, nargs, flags, move |ctx| {
                Python::attach(|py| {
                    sqlite_callback_args(py, ctx)
                        .and_then(|args| func_wrap.0.call1(py, args))
                        .and_then(|res| py_to_sqlite_value(py, res.bind(py)))
                        .map_err(|err| {
                            sqlite_callback_error(py, err, "user-defined function raised exception")
                        })
                })
            })
            .map_err(|_| sqlite_operational_err_to_py(py, "Error creating function".to_owned()))?;
            Ok(())
        }

        fn create_aggregate(
            &self,
            py: Python<'_>,
            name: &str,
            nargs: i32,
            agg_cls: Py<PyAny>,
        ) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.write(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            conn.create_aggregate_function(
                name,
                nargs,
                FunctionFlags::SQLITE_UTF8,
                PySqliteAggregate {
                    cls: AssertUnwindSafe(agg_cls),
                },
            )
            .map_err(|_| sqlite_operational_err_to_py(py, "Error creating aggregate".to_owned()))?;
            Ok(())
        }

        fn set_progress_handler(
            &self,
            py: Python<'_>,
            handler: Option<Py<PyAny>>,
            n: i32,
        ) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.write(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            match handler {
                Some(func) if n > 0 => {
                    let func_wrap = AssertUnwindSafe(func);
                    let in_hook = state.in_hook.clone();
                    conn.progress_handler(
                        n as c_int,
                        Some(move || -> bool {
                            let _hook = ActiveSqliteHook::enter(&in_hook);
                            Python::attach(|py| match func_wrap.0.call0(py) {
                                Ok(res) => res.is_truthy(py).unwrap_or(true),
                                Err(_) => true,
                            })
                        }),
                    );
                }
                _ => {
                    conn.progress_handler(0, None::<fn() -> bool>);
                }
            }
            Ok(())
        }

        fn set_authorizer(
            &self,
            py: Python<'_>,
            callback: Option<Py<PyAny>>,
        ) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let mut guard = state.write(py)?;
            guard.sql_cache.get_mut().clear();
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            conn.flush_prepared_statement_cache();
            match callback {
                Some(func) => {
                    let func_wrap = AssertUnwindSafe(func);
                    let in_hook = state.in_hook.clone();
                    conn.authorizer(Some(
                        move |ctx: rusqlite::hooks::AuthContext<'_>| -> rusqlite::hooks::Authorization {
                            let (action_code, arg1, arg2) =
                                super::sqlite_auth_action_to_parts(ctx.action);
                            let _hook = ActiveSqliteHook::enter(&in_hook);
                            Python::attach(|py| {
                                let res = func_wrap.0.call1(
                                    py,
                                    (action_code, arg1, arg2, ctx.database_name, ctx.accessor),
                                );
                                match res {
                                    Ok(val) => match val.extract::<i32>(py) {
                                        Ok(rusqlite::ffi::SQLITE_OK) => {
                                            rusqlite::hooks::Authorization::Allow
                                        }
                                        Ok(rusqlite::ffi::SQLITE_IGNORE) => {
                                            rusqlite::hooks::Authorization::Ignore
                                        }
                                        _ => rusqlite::hooks::Authorization::Deny,
                                    },
                                    Err(_) => rusqlite::hooks::Authorization::Deny,
                                }
                            })
                        },
                    ));
                }
                None => {
                    conn.authorizer(
                        None::<
                            fn(rusqlite::hooks::AuthContext<'_>) -> rusqlite::hooks::Authorization,
                        >,
                    );
                }
            }
            Ok(())
        }

        #[pyo3(signature = (dst_path, pages=-1, name="main", sleep_ms=250, progress=None))]
        fn backup_to_path(
            &self,
            py: Python<'_>,
            dst_path: &str,
            pages: i32,
            name: &str,
            sleep_ms: u64,
            progress: Option<Py<PyAny>>,
        ) -> PyResult<()> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let src = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let mut dst = SqliteConnection::open(dst_path).map_err(|e| sqlite_err_to_py(py, e))?;
            run_sqlite_backup(py, src, &mut dst, pages, name, sleep_ms, progress.as_ref())
        }

        #[pyo3(signature = (target, pages=-1, name="main", sleep_ms=250, progress=None))]
        fn backup_to_session(
            &self,
            py: Python<'_>,
            target: &RustSqliteSession,
            pages: i32,
            name: &str,
            sleep_ms: u64,
            progress: Option<Py<PyAny>>,
        ) -> PyResult<()> {
            self.ensure_owner_pid(py)?;
            target.ensure_owner_pid(py)?;
            if std::ptr::eq(self, target) {
                return Err(sqlite_operational_err_to_py(
                    py,
                    "cannot backup a connection to itself".to_string(),
                ));
            }
            let self_addr = std::ptr::from_ref(self) as usize;
            let target_addr = std::ptr::from_ref(target) as usize;
            let (src_state, dst_state) = if self_addr < target_addr {
                (self.inner.lock_py_attached(py), target.inner.lock_py_attached(py))
            } else {
                let dst = target.inner.lock_py_attached(py);
                (self.inner.lock_py_attached(py), dst)
            };
            let src_guard = src_state.read(py)?;
            let mut dst_guard = dst_state.write(py)?;
            let src = src_guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let dst = dst_guard
                .conn
                .as_mut()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let dst = dst.exclusive().ok_or_else(|| SqliteSessionState::busy(py))?;
            run_sqlite_backup(py, src, dst, pages, name, sleep_ms, progress.as_ref())
        }

        fn is_empty_schema(&self, py: Python<'_>) -> PyResult<bool> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let mut stmt = conn
                .prepare_cached("SELECT 1 FROM sqlite_master LIMIT 1")
                .map_err(|e| sqlite_err_to_py(py, e))?;
            let mut rows = stmt.raw_query();
            let has_row = rows.next().map_err(|e| sqlite_err_to_py(py, e))?.is_some();
            Ok(!has_row)
        }

        fn restore_from_bytes(&self, py: Python<'_>, data: &[u8]) -> PyResult<()> {
            self.ensure_owner_pid(py)?;
            if data.is_empty() {
                return Ok(());
            }
            let res: Result<(), Result<rusqlite::Error, &'static str>> = py.detach(|| {
                let state = self.inner.lock();
                let mut guard = state.access(
                    state.core.try_borrow_mut().map_err(|_| Err("SQLite connection is busy"))?,
                );
                let dst_conn = guard
                    .conn
                    .as_mut()
                    .ok_or(Err("SQLite session is closed"))?
                    .exclusive()
                    .ok_or(Err("SQLite connection is busy"))?;

                let len = data.len();
                let raw_ptr = unsafe { rusqlite::ffi::sqlite3_malloc64(len as u64) }.cast::<u8>();
                let Some(non_null) = std::ptr::NonNull::new(raw_ptr) else {
                    return Err(Ok(rusqlite::Error::SqliteFailure(
                        rusqlite::ffi::Error::new(rusqlite::ffi::SQLITE_NOMEM),
                        None,
                    )));
                };
                unsafe {
                    std::ptr::copy_nonoverlapping(data.as_ptr(), non_null.as_ptr(), len);
                }
                let owned = unsafe { SqliteOwnedData::from_raw_nonnull(non_null, len) };

                let mut src = SqliteConnection::open_in_memory().map_err(Ok)?;
                src.deserialize(SqliteDatabaseName::Main, owned, true)
                    .map_err(Ok)?;
                {
                    let backup = SqliteBackup::new(&src, dst_conn).map_err(Ok)?;
                    backup
                        .run_to_completion(1000, Duration::from_millis(0), None)
                        .map_err(Ok)?;
                }
                dst_conn.flush_prepared_statement_cache();
                guard.sql_cache.get_mut().clear();
                Ok(())
            });
            match res {
                Ok(()) => Ok(()),
                Err(Ok(e)) => Err(sqlite_err_to_py(py, e)),
                Err(Err(msg)) => Err(PyRuntimeError::new_err(msg)),
            }
        }

        fn exec_sql_flush_batch(&self, py: Python<'_>, sql_list: Vec<String>) -> PyResult<()> {
            self.ensure_owner_pid(py)?;
            if sql_list.is_empty() {
                return Ok(());
            }
            let res: Result<(), Result<rusqlite::Error, &'static str>> = py.detach(|| {
                let state = self.inner.lock();
                let mut guard = state.access(
                    state.core.try_borrow_mut().map_err(|_| Err("SQLite connection is busy"))?,
                );
                let conn = guard
                    .conn
                    .as_mut()
                    .ok_or(Err("SQLite session is closed"))?;
                let started_tx = conn.is_autocommit();
                if started_tx {
                    let mut begin_stmt = conn.prepare_cached("BEGIN").map_err(Ok)?;
                    begin_stmt.raw_execute().map_err(Ok)?;
                }
                let mut invalidate_cache = false;
                let mut exec_err: Option<rusqlite::Error> = None;
                for raw_sql in &sql_list {
                    let sql = raw_sql.trim();
                    if sql.is_empty() {
                        continue;
                    }
                    let step_res = if has_multiple_sql_statements(sql) {
                        invalidate_cache = true;
                        conn.execute_batch(sql)
                    } else {
                        let kw = first_sql_keyword(sql);
                        if invalidates_sqlite_stmt_cache(kw) {
                            invalidate_cache = true;
                        }
                        match conn.prepare_cached(sql) {
                            Ok(mut stmt) => stmt.raw_execute().map(|_| ()),
                            Err(e) => Err(e),
                        }
                    };
                    if let Err(e) = step_res {
                        exec_err = Some(e);
                        break;
                    }
                }
                if let Some(err) = exec_err {
                    if started_tx && !conn.is_autocommit() {
                        let _ = conn.execute_batch("ROLLBACK");
                    }
                    if invalidate_cache {
                        conn.flush_prepared_statement_cache();
                    }
                    return Err(Ok(err));
                }
                if started_tx && !conn.is_autocommit() {
                    let mut commit_stmt = conn.prepare_cached("COMMIT").map_err(Ok)?;
                    if let Err(e) = commit_stmt.raw_execute() {
                        if !conn.is_autocommit() {
                            let _ = conn.execute_batch("ROLLBACK");
                        }
                        return Err(Ok(e));
                    }
                }
                if invalidate_cache {
                    conn.flush_prepared_statement_cache();
                }
                Ok(())
            });
            match res {
                Ok(()) => Ok(()),
                Err(Ok(e)) => Err(sqlite_err_to_py(py, e)),
                Err(Err(msg)) => Err(PyRuntimeError::new_err(msg)),
            }
        }

        fn dbapi_fetch_rows<'py>(
            &self,
            py: Python<'py>,
            key: u64,
            invalid_text: &Bound<'py, PyDict>,
            size: usize,
        ) -> PyResult<(Bound<'py, PyList>, Option<i64>)> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let conn = Self::dbapi_connection(py, &guard)?;
            let chunk = Self::next_cursor_rows(py, conn, key, Some(invalid_text), size, false)?;
            let changes = (!chunk.more).then(|| conn.changes() as i64);
            Ok((chunk.rows, changes))
        }

        fn dbapi_close_rows(&self, py: Python<'_>, key: u64) -> PyResult<()> {
            if !self.discard_if_forked() {
                let state = self.dbapi_guard(py)?;
                if !state.in_hook.load(Ordering::Relaxed)
                    && let Ok(guard) = state.core.try_borrow()
                {
                    if let Some(conn) = guard.conn.as_ref() {
                        conn.discard(key);
                    }
                } else {
                    state.deferred_closes.borrow_mut().push(key);
                }
            }
            Ok(())
        }

        #[pyo3(signature = (sql, params=None, *, invalid_text=None, cursor=None))]
        fn dbapi_execute<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: Option<&Bound<'py, PyAny>>,
            invalid_text: Option<&Bound<'py, PyDict>>,
            cursor: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<SqliteExecution<'py>> {
            self.ensure_owner_pid(py)?;
            ensure_single_sqlite_statement(py, sql)?;
            let adapted = match params {
                Some(row)
                    if Self::may_have_named_params(sql)
                        || !SqliteAdapters::get(py)?.direct_row(row)? =>
                {
                    let names = {
                        let state = self.dbapi_guard(py)?;
                        let guard = state.read(py)?;
                        let stmt = Self::prepare_bindings(&guard, py, sql, false)?;
                        Self::parameter_names(&stmt)
                    };
                    Some(SqliteAdapters::get(py)?.adapt_row(&names, row, false)?)
                }
                _ => None,
            };
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let conn = Self::dbapi_connection(py, &guard)?;

            let kw = first_sql_keyword(sql);
            let bind = |stmt: &mut rusqlite::Statement<'_>| {
                if adapted.is_none() {
                    SqliteSessionCore::maybe_begin_implicit_tx(conn, guard.isolation_level.as_deref(), sql)
                        .map_err(|e| sqlite_err_to_py(py, e))?;
                }
                stmt.clear_bindings();
                bind_sqlite_params(py, stmt, adapted.as_ref().map(|row| row.as_any()).or(params))
            };
            let run_stmt = |stmt: &mut rusqlite::Statement<'_>| -> PyResult<SqliteExecution<'py>> {
                bind(stmt)?;
                if stmt.column_count() == 0 {
                    if kw.is_empty() && super::skip_empty_sql_statements(sql).is_empty() {
                        return Ok((PyList::empty(py), None, -1, None));
                    }
                    let changes = stmt.raw_execute().map_err(|e| sqlite_err_to_py(py, e))?;
                    let rowcount = if is_dml_keyword(kw) {
                        changes as i64
                    } else {
                        -1
                    };
                    return Ok((PyList::empty(py), None, rowcount, Some(conn.last_insert_rowid())));
                }

                let mut rows = stmt.raw_query();
                let chunk = Self::read_dbapi_rows(py, &mut rows, invalid_text, None, true)?;
                drop(rows);
                let col_meta = chunk.columns.unwrap_or_else(|| Self::dbapi_columns(stmt));
                let rowcount = if is_dml_keyword(kw) {
                    conn.changes() as i64
                } else {
                    -1
                };
                Ok((chunk.rows, Some(col_meta), rowcount, Some(conn.last_insert_rowid())))
            };

            let cache = is_cacheable_sqlite_dbapi_keyword(kw);
            let cached = cache
                .then(|| conn.prepare_cached(sql))
                .transpose()
                .map_err(|e| sqlite_err_to_py(py, e))?;
            let empty = kw.is_empty() && super::skip_empty_sql_statements(sql).is_empty();
            let res = if let Some(cursor) = cursor
                && !empty
                && cached.as_ref().is_none_or(|stmt| stmt.column_count() != 0)
            {
                drop(cached);
                let mut columns = None;
                let key = conn.open_rows(
                    sql,
                    cache,
                    |e| sqlite_err_to_py(py, e),
                    |stmt| {
                        bind(stmt)?;
                        if !cache && stmt.column_count() != 0 {
                            columns = Some(Self::dbapi_columns(stmt));
                        }
                        Ok(())
                    },
                )?;
                let chunk = Self::next_cursor_rows(py, conn, key, invalid_text, 1, true)?;
                if let Some(meta) = chunk.columns {
                    if let Err(err) = cursor.call_method1("_start_rows", (key,)) {
                        conn.discard(key);
                        return Err(err);
                    }
                    columns = Some(meta);
                } else if cache {
                    let stmt = conn.prepare_cached(sql).map_err(|e| sqlite_err_to_py(py, e))?;
                    columns = Some(Self::dbapi_columns(&stmt));
                }
                let affected = if !is_dml_keyword(kw) {
                    -1
                } else if chunk.more {
                    0
                } else {
                    conn.changes() as i64
                };
                Ok((chunk.rows, columns, affected, Some(conn.last_insert_rowid())))
            } else if let Some(mut stmt) = cached {
                run_stmt(&mut stmt)
            } else {
                let mut stmt = conn.prepare(sql).map_err(|e| sqlite_err_to_py(py, e))?;
                run_stmt(&mut stmt)
            };
            if invalidates_sqlite_stmt_cache(kw) {
                conn.flush_prepared_statement_cache();
            }
            res
        }

        #[pyo3(signature = (sql, param_list, *, cursor=None))]
        fn dbapi_executemany(
            &self,
            py: Python<'_>,
            sql: &str,
            param_list: &Bound<'_, PyAny>,
            cursor: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<i64> {
            self.ensure_owner_pid(py)?;
            ensure_single_sqlite_statement(py, sql)?;
            let rowcount = |total| if is_dml_keyword(first_sql_keyword(sql)) { total } else { -1 };
            let adapters = SqliteAdapters::get(py)?;
            let mut rows = param_list.try_iter()?;
            let mut total = 0;
            let mut pending = None;
            let (names, returns_rows) = {
                let state = self.dbapi_guard(py)?;
                let guard = state.read(py)?;
                let mut stmt = Self::prepare_bindings(&guard, py, sql, true)?;
                let returns_rows = stmt.column_count() != 0;
                if !returns_rows
                    && !Self::may_have_named_params(sql)
                    && (param_list.is_exact_instance_of::<PyList>()
                        || param_list.is_exact_instance_of::<PyTuple>())
                {
                    for item in rows.by_ref() {
                        let row = item?;
                        if !adapters.direct_row(&row)? {
                            pending = Some(Ok(row));
                            break;
                        }
                        total += Self::execute_batch_row(py, &mut stmt, &row)?;
                    }
                    if pending.is_none() {
                        return Ok(rowcount(total));
                    }
                }
                (Self::parameter_names(&stmt), returns_rows)
            };

            if let Some(cursor) = cursor {
                cursor.setattr("_rowcount", rowcount(total))?;
            }
            let mut active = None;
            let result = (|| -> PyResult<i64> {
                let mut last = None;
                for item in pending.into_iter().chain(rows) {
                    let row = adapters.adapt_row(&names, &item?, active.is_some())?;
                    let state = self.dbapi_guard(py)?;
                    let guard = state.read(py)?;
                    let conn = Self::dbapi_connection(py, &guard)?;
                    if returns_rows {
                        let key = match active {
                            Some(key) => key,
                            None => conn.open_rows(
                                sql,
                                true,
                                |err| sqlite_err_to_py(py, err),
                                |stmt| {
                                    stmt.clear_bindings();
                                    bind_sqlite_params(py, stmt, Some(row.as_any()))
                                },
                            )?,
                        };
                        let invalid = PyDict::new(py);
                        let chunk = Self::next_cursor_rows(py, conn, key, Some(&invalid), 1, last.is_none())?;
                        active = chunk.more.then_some(key);
                        if !chunk.more {
                            total += conn.changes() as i64;
                        }
                        if last.is_none() && let Some(cursor) = cursor {
                            let columns = match chunk.columns {
                                Some(columns) => columns,
                                None => {
                                    let stmt = conn.prepare_cached(sql)
                                        .map_err(|e| sqlite_err_to_py(py, e))?;
                                    Self::dbapi_columns(&stmt)
                                }
                            };
                            cursor.call_method1("_set_columns", (columns,))?;
                        }
                        last = Some((chunk.rows, invalid));
                    } else {
                        let mut stmt = conn.prepare_cached(sql).map_err(|e| sqlite_err_to_py(py, e))?;
                        total += Self::execute_batch_row(py, &mut stmt, row.as_any())?;
                    }
                    if let Some(cursor) = cursor {
                        cursor.setattr("_rowcount", rowcount(total))?;
                    }
                }
                if let Some(key) = active && let Some((data, invalid)) = last {
                    if let Some(cursor) = cursor {
                        cursor.call_method1("_executemany_returning", (key, data, invalid))?;
                    } else {
                        let state = self.dbapi_guard(py)?;
                        let guard = state.read(py)?;
                        let conn = Self::dbapi_connection(py, &guard)?;
                        Self::next_cursor_rows(py, conn, key, None, 0, false)?;
                        total = conn.changes() as i64;
                    }
                }
                Ok(rowcount(total))
            })();
            if result.is_err() && let Some(key) = active {
                self.dbapi_close_rows(py, key)?;
            }
            result
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let field_count = attnames.len();
            let keys = get_wire_common_keys(py);
            let key_state = keys.state.as_ptr();
            let key_db = keys.db.as_ptr();
            let key_adding = keys.adding.as_ptr();
            let mut cache = WirePyCache::new(py)?;
            let model_new = model_cls.getattr(keys.dunder_new.bind(py))?;
            let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;

            let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
            let mut heap_ptrs: Vec<*mut ffi::PyObject>;
            let attname_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
                unsafe {
                    for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                        *dst = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
                    }
                }
                &stack_ptrs[..field_count]
            } else {
                heap_ptrs = Vec::with_capacity(field_count);
                unsafe {
                    for idx in 0..field_count {
                        heap_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
                    }
                }
                &heap_ptrs
            };

            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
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
                            attname_ptrs,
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
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(result))
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_with_relations<'py>(
            &self,
            py: Python<'py>,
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
            self.ensure_owner_pid(py)?;
            let base_count = base_attnames.len();
            let keys = get_wire_common_keys(py);
            let key_state = keys.state.as_ptr();
            let key_db = keys.db.as_ptr();
            let key_adding = keys.adding.as_ptr();
            let key_fields_cache = keys.fields_cache.as_ptr();
            let mut cache = WirePyCache::new(py)?;
            let dunder_new = keys.dunder_new.bind(py);
            let base_new = model_cls.getattr(dunder_new)?;
            let state_new = state_cls.getattr(dunder_new)?;
            let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
            let mut heap_ptrs: Vec<*mut ffi::PyObject>;
            let base_attname_ptrs: &[*mut ffi::PyObject] = if base_count <= 32 {
                unsafe {
                    for (idx, dst) in stack_ptrs.iter_mut().take(base_count).enumerate() {
                        *dst = ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize);
                    }
                }
                &stack_ptrs[..base_count]
            } else {
                heap_ptrs = Vec::with_capacity(base_count);
                unsafe {
                    for idx in 0..base_count {
                        heap_ptrs.push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
                    }
                }
                &heap_ptrs
            };
            let rel_specs = parse_wire_relation_specs(relations, dunder_new)?;

            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
                    unsafe {
                        let base_inst = hydrate_row_with_relations(
                            py,
                            row,
                            base_new.as_ptr(),
                            model_cls.as_ptr(),
                            state_new.as_ptr(),
                            state_cls.as_ptr(),
                            db_alias.as_ptr(),
                            key_state,
                            key_db,
                            key_adding,
                            key_fields_cache,
                            base_attname_ptrs,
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
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(result))
        }

        fn exec_values<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let field_count = field_names.len();
            let mut cache = WirePyCache::new(py)?;
            let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
            let mut heap_ptrs: Vec<*mut ffi::PyObject>;
            let key_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
                unsafe {
                    for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                        *dst = ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize);
                    }
                }
                &stack_ptrs[..field_count]
            } else {
                heap_ptrs = Vec::with_capacity(field_count);
                unsafe {
                    for idx in 0..field_count {
                        heap_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
                    }
                }
                &heap_ptrs
            };
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
                    let row_dict = PyDict::new(py);
                    unsafe {
                        for (col_idx, &k_ptr) in key_ptrs.iter().enumerate() {
                            let coercion =
                                col_coercions.get(col_idx).copied().unwrap_or(COERCE_NONE);
                            let val = <SqliteRow<'_> as WireRow>::decode_cell(
                                row,
                                py,
                                col_idx,
                                coercion,
                                &mut cache,
                            )?;
                            if ffi::PyDict_SetItem(row_dict.as_ptr(), k_ptr, val.as_ptr()) != 0 {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                        if ffi::PyList_Append(result.as_ptr(), row_dict.as_ptr()) != 0 {
                            return Err(WireError::CoercionFailed);
                        }
                    }
                }
                Ok(())
            });
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(result))
        }

        fn exec_values_list<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            flat: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let mut cache = WirePyCache::new(py)?;
            let field_count = col_coercions.len();
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows.next().map_err(map_sqlite_wire_err)? {
                    unsafe {
                        if flat {
                            let coercion = col_coercions.first().copied().unwrap_or(COERCE_NONE);
                            let val = <SqliteRow<'_> as WireRow>::decode_cell(
                                row,
                                py,
                                0,
                                coercion,
                                &mut cache,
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
                                let val = <SqliteRow<'_> as WireRow>::decode_cell(
                                    row,
                                    py,
                                    col_idx,
                                    coercion,
                                    &mut cache,
                                )?;
                                ffi::PyTuple_SET_ITEM(
                                    out_tuple.as_ptr(),
                                    col_idx as isize,
                                    val.into_raw(),
                                );
                            }
                            if ffi::PyList_Append(result.as_ptr(), out_tuple.as_ptr()) != 0 {
                                return Err(WireError::CoercionFailed);
                            }
                        }
                    }
                }
                Ok(())
            });
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(result))
        }

        fn exec_count(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<i64>> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let res = guard.with_wire_rows_py(sql, params, |rows| {
                match rows.next().map_err(map_sqlite_wire_err)? {
                    None => Ok(0),
                    Some(row) => match row.get_ref(0).map_err(map_sqlite_wire_err)? {
                        SqliteValueRef::Integer(n) => Ok(n),
                        SqliteValueRef::Null => Ok(0),
                        _ => Err(WireError::CoercionFailed),
                    },
                }
            });
            match res {
                Ok(v) => Ok(Some(v)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        fn exec_exists(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<bool>> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let res = guard.with_wire_rows_py(sql, params, |rows| {
                let hit = rows.next().map_err(map_sqlite_wire_err)?.is_some();
                Ok(hit)
            });
            match res {
                Ok(v) => Ok(Some(v)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_aggregate<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            aliases: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            empty_defaults: &Bound<'py, PyTuple>,
        ) -> PyResult<Option<Bound<'py, PyDict>>> {
            self.ensure_owner_pid(py)?;
            let col_count = aliases.len();
            let mut cache = WirePyCache::new(py)?;
            let out_dict = PyDict::new(py);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                let first = rows.next().map_err(map_sqlite_wire_err)?;
                unsafe {
                    match first {
                        None => {
                            for idx in 0..col_count {
                                if ffi::PyDict_SetItem(
                                    out_dict.as_ptr(),
                                    ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                    ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                                ) != 0
                                {
                                    return Err(WireError::CoercionFailed);
                                }
                            }
                        }
                        Some(row) => {
                            for idx in 0..col_count {
                                let coercion =
                                    col_coercions.get(idx).copied().unwrap_or(COERCE_NONE);
                                let val = <SqliteRow<'_> as WireRow>::decode_cell(
                                    row,
                                    py,
                                    idx,
                                    coercion,
                                    &mut cache,
                                )?;
                                if ffi::PyDict_SetItem(
                                    out_dict.as_ptr(),
                                    ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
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
            });
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(out_dict))
        }

        #[pyo3(signature = (sql, params, returning_single=false))]
        fn exec_write<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            returning_single: bool,
        ) -> PyResult<Option<(i64, Py<PyAny>)>> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let SqliteSessionCore {
                conn,
                sql_cache,
                isolation_level,
                ..
            } = &*guard;
            let Some(conn) = conn.as_ref() else {
                return Ok(None);
            };
            let Ok(mut rewrites) = sql_cache.try_borrow_mut() else {
                return Ok(None);
            };
            let (sqlite_sql, expected_params) = if let Some(hit) = rewrites.get(sql) {
                hit
            } else {
                SqliteSessionCore::rewrite_cached(&mut rewrites, sql)
            };
            if *expected_params != params.len() {
                return Ok(None);
            }
            let mut stmt = conn
                .prepare_cached(sqlite_sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            drop(rewrites);
            if !returning_single && stmt.column_count() > 0 {
                return Ok(None);
            }
            SqliteSessionCore::maybe_begin_implicit_tx(conn, isolation_level.as_deref(), sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            if params.is_empty() {
                stmt.clear_bindings();
            } else if bind_sqlite_wire_params_py(&mut stmt, params).is_err() {
                stmt.clear_bindings();
                return Ok(None);
            }
            if returning_single {
                let mut rows = stmt.raw_query();
                let mut ret_val: Option<Py<PyAny>> = None;
                let mut row_count: i64 = 0;
                while let Some(row) = rows.next().map_err(|e| sqlite_err_to_py(py, e))? {
                    if row_count == 0 {
                        let vref = row.get_ref(0).map_err(|e| sqlite_err_to_py(py, e))?;
                        ret_val = Some(match vref {
                            SqliteValueRef::Integer(n) => unsafe {
                                let ptr = ffi::PyLong_FromLongLong(n);
                                if ptr.is_null() {
                                    return Err(PyErr::fetch(py));
                                }
                                pyo3::Bound::from_owned_ptr(py, ptr).unbind()
                            },
                            other => sqlite_value_ref_to_py(py, other, || Ok(()))?.unbind(),
                        });
                    }
                    row_count += 1;
                }
                Ok(Some((row_count, ret_val.unwrap_or_else(|| py.None()))))
            } else {
                let affected = stmt.raw_execute().map_err(|e| sqlite_err_to_py(py, e))?;
                Ok(Some((affected as i64, py.None())))
            }
        }

        fn exec_write_returning<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let mut cache = WirePyCache::new(py)?;
            let field_count = col_coercions.len();
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let SqliteSessionCore {
                conn,
                sql_cache,
                isolation_level,
                ..
            } = &*guard;
            let Some(conn) = conn.as_ref() else {
                return Ok(None);
            };
            let Ok(mut rewrites) = sql_cache.try_borrow_mut() else {
                return Ok(None);
            };
            let (sqlite_sql, expected_params) = if let Some(hit) = rewrites.get(sql) {
                hit
            } else {
                SqliteSessionCore::rewrite_cached(&mut rewrites, sql)
            };
            if *expected_params != params.len() {
                return Ok(None);
            }
            let mut stmt = conn
                .prepare_cached(sqlite_sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            drop(rewrites);
            SqliteSessionCore::maybe_begin_implicit_tx(conn, isolation_level.as_deref(), sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            if params.is_empty() {
                stmt.clear_bindings();
            } else if bind_sqlite_wire_params_py(&mut stmt, params).is_err() {
                stmt.clear_bindings();
                return Ok(None);
            }
            let result = PyList::empty(py);
            let mut rows = stmt.raw_query();
            while let Some(row) = rows.next().map_err(|e| sqlite_err_to_py(py, e))? {
                unsafe {
                    let out_tuple = OwnedPyPtr::from_new(py, ffi::PyTuple_New(field_count as isize))
                        .map_err(|_| PyRuntimeError::new_err("failed to allocate RETURNING tuple"))?;
                    for col_idx in 0..field_count {
                        let coercion = col_coercions[col_idx];
                        let val = <SqliteRow<'_> as WireRow>::decode_cell(
                            row,
                            py,
                            col_idx,
                            coercion,
                            &mut cache,
                        )
                        .map_err(|_| {
                            if PyErr::occurred(py) {
                                PyErr::fetch(py)
                            } else {
                                PyRuntimeError::new_err("failed to decode RETURNING column")
                            }
                        })?;
                        ffi::PyTuple_SET_ITEM(
                            out_tuple.as_ptr(),
                            col_idx as isize,
                            val.into_raw(),
                        );
                    }
                    if ffi::PyList_Append(result.as_ptr(), out_tuple.as_ptr()) != 0 {
                        return Err(PyErr::fetch(py));
                    }
                }
            }
            Ok(Some(result))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, sqlite_tz_is_utc=false))]
        fn exec_plan_models<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let compiled = plan.compile_select_compiled(Dialect::Sqlite);
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| {
                    hydrate_sqlite_rows_to_models(
                        py,
                        rows,
                        model_cls,
                        state_cls,
                        db_alias,
                        attnames,
                        col_coercions,
                        use_inline_setattr,
                    )
                },
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, model_cls, state_cls, db_alias, base_attnames, base_coercions, base_use_inline, relations, limit_one=None, sqlite_tz_is_utc=false))]
        fn exec_plan_models_with_relations<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            base_attnames: &Bound<'py, PyTuple>,
            base_coercions: &[u8],
            base_use_inline: bool,
            relations: &Bound<'py, PyList>,
            limit_one: Option<(Option<String>, bool)>,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Sqlite,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Sqlite),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| {
                    hydrate_sqlite_rows_to_models_with_relations(
                        py,
                        rows,
                        model_cls,
                        state_cls,
                        db_alias,
                        base_attnames,
                        base_coercions,
                        base_use_inline,
                        relations,
                    )
                },
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[pyo3(signature = (plan, field_names, col_coercions, limit_one=None, sqlite_tz_is_utc=false))]
        fn exec_plan_values<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            limit_one: Option<(Option<String>, bool)>,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Sqlite,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Sqlite),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| hydrate_sqlite_rows_to_values(py, rows, field_names, col_coercions),
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[pyo3(signature = (plan, col_coercions, flat, limit_one=None, sqlite_tz_is_utc=false))]
        fn exec_plan_values_list<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            col_coercions: &[u8],
            flat: bool,
            limit_one: Option<(Option<String>, bool)>,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Sqlite,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Sqlite),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| hydrate_sqlite_rows_to_values_list(py, rows, col_coercions, flat),
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[pyo3(signature = (plan, sqlite_tz_is_utc=false))]
        fn exec_plan_count(
            &self,
            py: Python<'_>,
            plan: &NativeQueryPlan,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<i64>> {
            self.ensure_owner_pid(py)?;
            let compiled = plan.compile_count_compiled(Dialect::Sqlite);
            if compiled.empty_result_set {
                return Ok(Some(0));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| match rows.next().map_err(map_sqlite_wire_err)? {
                    None => Ok(0),
                    Some(row) => match row.get_ref(0).map_err(map_sqlite_wire_err)? {
                        SqliteValueRef::Integer(n) => Ok(n),
                        SqliteValueRef::Null => Ok(0),
                        _ => Err(WireError::CoercionFailed),
                    },
                },
            );
            match res {
                Ok(v) => Ok(Some(v)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[pyo3(signature = (plan, sqlite_tz_is_utc=false))]
        fn exec_plan_exists(
            &self,
            py: Python<'_>,
            plan: &NativeQueryPlan,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<bool>> {
            self.ensure_owner_pid(py)?;
            let compiled = plan.compile_exists_compiled(Dialect::Sqlite);
            if compiled.empty_result_set {
                return Ok(Some(false));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| {
                    let hit = rows.next().map_err(map_sqlite_wire_err)?.is_some();
                    Ok(hit)
                },
            );
            match res {
                Ok(v) => Ok(Some(v)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, agg_items, aliases, col_coercions, empty_defaults, elide_empty=true, sqlite_tz_is_utc=false))]
        fn exec_plan_aggregate<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            agg_items: &Bound<'py, PySequence>,
            aliases: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            empty_defaults: &Bound<'py, PyTuple>,
            elide_empty: bool,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyDict>>> {
            self.ensure_owner_pid(py)?;
            let col_count = aliases.len();
            if col_count != empty_defaults.len() || col_count != col_coercions.len() {
                return Ok(None);
            }
            let (compiled, opaque) =
                plan.compile_aggregate_items_compiled(py, Dialect::Sqlite, agg_items, elide_empty)?;
            let out_dict = PyDict::new(py);
            if compiled.empty_result_set {
                unsafe {
                    for idx in 0..col_count {
                        if ffi::PyDict_SetItem(
                            out_dict.as_ptr(),
                            ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                            ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                        ) != 0
                        {
                            if PyErr::occurred(py) {
                                let _ = PyErr::take(py);
                            }
                            return Ok(None);
                        }
                    }
                }
                return Ok(Some(out_dict));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let mut cache = WirePyCache::new(py)?;
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                opaque.as_slice(),
                sqlite_tz_is_utc,
                |rows| {
                    let first = rows.next().map_err(map_sqlite_wire_err)?;
                    unsafe {
                        match first {
                            None => {
                                for idx in 0..col_count {
                                    if ffi::PyDict_SetItem(
                                        out_dict.as_ptr(),
                                        ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                        ffi::PyTuple_GET_ITEM(
                                            empty_defaults.as_ptr(),
                                            idx as isize,
                                        ),
                                    ) != 0
                                    {
                                        return Err(WireError::CoercionFailed);
                                    }
                                }
                            }
                            Some(row) => {
                                for idx in 0..col_count {
                                    let coercion = col_coercions[idx];
                                    let val = <SqliteRow<'_> as WireRow>::decode_cell(
                                        row,
                                        py,
                                        idx,
                                        coercion,
                                        &mut cache,
                                    )?;
                                    if ffi::PyDict_SetItem(
                                        out_dict.as_ptr(),
                                        ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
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
                },
            );
            if let Err(err) = run_res {
                return sqlite_wire_err_to_py_opt(py, err);
            }
            Ok(Some(out_dict))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, override_col, override_desc, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, sqlite_tz_is_utc=false))]
        fn exec_plan_first<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            override_col: Option<&str>,
            override_desc: bool,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid(py)?;
            let compiled =
                plan.compile_select_limit_one_compiled(Dialect::Sqlite, override_col, override_desc);
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let (sqlite_sql, expected_params) = rewrite_django_sql_in_place_sqlite(compiled.sql);
            let state = self.inner.lock_py_attached(py);
            let guard = state.read(py)?;
            let run_res = guard.with_direct_sqlite_rows_sql_params(
                py,
                &sqlite_sql,
                expected_params,
                &compiled.params,
                plan.opaque_values(),
                sqlite_tz_is_utc,
                |rows| {
                    hydrate_sqlite_rows_to_models(
                        py,
                        rows,
                        model_cls,
                        state_cls,
                        db_alias,
                        attnames,
                        col_coercions,
                        use_inline_setattr,
                    )
                },
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (table, pk_col, select_cols, pk_val, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, sqlite_tz_is_utc=false))]
        fn exec_plan_get_pk<'py>(
            &self,
            py: Python<'py>,
            table: &str,
            pk_col: &str,
            select_cols: &Bound<'py, PyAny>,
            pk_val: &Bound<'py, PyAny>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let run_res = guard.with_get_pk_rows(
                py,
                table,
                pk_col,
                select_cols,
                pk_val,
                sqlite_tz_is_utc,
                |rows| {
                    hydrate_sqlite_rows_to_models(
                        py,
                        rows,
                        model_cls,
                        state_cls,
                        db_alias,
                        attnames,
                        col_coercions,
                        use_inline_setattr,
                    )
                },
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (table, pk_col, select_cols, pk_val, col_coercions, sqlite_tz_is_utc=false))]
        fn exec_plan_get_pk_rows<'py>(
            &self,
            py: Python<'py>,
            table: &str,
            pk_col: &str,
            select_cols: &Bound<'py, PyAny>,
            pk_val: &Bound<'py, PyAny>,
            col_coercions: &[u8],
            sqlite_tz_is_utc: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            let state = self.dbapi_guard(py)?;
            let guard = state.read(py)?;
            let run_res = guard.with_get_pk_rows(
                py,
                table,
                pk_col,
                select_cols,
                pk_val,
                sqlite_tz_is_utc,
                |rows| hydrate_sqlite_rows_to_values_list(py, rows, col_coercions, false),
            );
            match run_res {
                Ok(list) => Ok(Some(list)),
                Err(err) => sqlite_wire_err_to_py_opt(py, err),
            }
        }
    }

    fn format_pg_array_text_literal_py(
        py: Python<'_>,
        obj: &Bound<'_, PyAny>,
        out: &mut String,
    ) -> PyResult<()> {
        let seq = obj.cast::<PySequence>()?;
        let len = seq.len()?;
        out.push('{');
        for i in 0..len {
            if i > 0 {
                out.push(',');
            }
            let el = seq.get_item(i)?;
            if el.is_none() {
                out.push_str("NULL");
            } else if el.is_instance_of::<PyList>() || el.is_instance_of::<PyTuple>() {
                format_pg_array_text_literal_py(py, &el, out)?;
            } else if el.is_instance_of::<PyBool>() {
                let b: bool = el.extract()?;
                out.push_str(if b { "t" } else { "f" });
            } else if el.is_instance_of::<PyInt>() {
                let s: String = el.str()?.extract()?;
                out.push_str(&s);
            } else if el.is_instance_of::<PyFloat>() {
                let f: f64 = el.extract()?;
                if f.is_nan() {
                    out.push_str("\"NaN\"");
                } else if f.is_infinite() {
                    out.push_str(if f.is_sign_positive() {
                        "\"Infinity\""
                    } else {
                        "\"-Infinity\""
                    });
                } else {
                    let s: String = el.str()?.extract()?;
                    out.push_str(&s);
                }
            } else if let Ok(py_str) = el.cast::<PyString>() {
                push_pg_array_text_str(out, py_str.to_str()?);
            } else if el.is_instance_of::<PyBytes>() || el.is_instance_of::<PyByteArray>() {
                let bytes: Vec<u8> = el.extract()?;
                let mut hex = String::with_capacity(2 + bytes.len() * 2);
                hex.push_str("\\x");
                for b in bytes {
                    use std::fmt::Write;
                    let _ = write!(hex, "{b:02x}");
                }
                push_pg_array_text_str(out, &hex);
            } else {
                let s: String = el.str()?.extract()?;
                push_pg_array_text_str(out, &s);
            }
        }
        out.push('}');
        Ok(())
    }

    #[inline]
    fn bind_text_or_textfmt(ty: &PgType, s: String) -> PgDbapiBoundParam {
        if matches!(
            *ty,
            PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME | PgType::UNKNOWN
        ) {
            PgDbapiBoundParam::Text(s)
        } else {
            PgDbapiBoundParam::TextFmt(s)
        }
    }

    fn pg_integer_array_text(
        obj: &Bound<'_, PyAny>,
        elem_ty: &PgType,
    ) -> PyResult<Option<String>> {
        if !matches!(*elem_ty, PgType::INT2 | PgType::INT4 | PgType::INT8 | PgType::NUMERIC) {
            return Ok(None);
        }
        let explicit = |item: Bound<'_, PyAny>| {
            !item.is_exact_instance_of::<PyInt>()
                && item.is_instance_of::<PyInt>()
                && pg_integer_type(&item).is_some()
        };
        let has_wrapper = if let Ok(list) = obj.cast::<PyList>() {
            list.iter().any(explicit)
        } else {
            obj.cast::<PyTuple>()?.iter().any(explicit)
        };
        if !has_wrapper {
            return Ok(None);
        }
        let mut text = String::new();
        format_pg_array_text_literal_py(obj.py(), obj, &mut text)?;
        Ok(Some(text))
    }

    fn pg_data_error(py: Python<'_>, message: &str) -> PyErr {
        match py.import("psycopg").and_then(|pg| pg.call_method1("DataError", (message,))) {
            Ok(error) => PyErr::from_value(error),
            Err(error) => error,
        }
    }

    fn ensure_pg_text_has_no_nul(py: Python<'_>, text: &str) -> PyResult<()> {
        if text.as_bytes().contains(&0) {
            return Err(pg_data_error(
                py,
                "PostgreSQL text fields cannot contain NUL (0x00) bytes",
            ));
        }
        Ok(())
    }

    fn bind_pg_dbapi_statement_param(
        py: Python<'_>,
        obj: &Bound<'_, PyAny>,
        ty: &PgType,
    ) -> PyResult<PgDbapiBoundParam> {
        if let Ok(py_str) = obj.cast::<PyString>() {
            let text = py_str.to_str()?;
            ensure_pg_text_has_no_nul(py, text)?;
            return Ok(bind_text_or_textfmt(ty, text.to_owned()));
        }
        if *ty == PgType::TSTZ_RANGE
            && let Ok(range) = extract_wire_param_item(py, obj, false)
            && let Some(text) = range
                .naive_tstzrange_text()
                .map_err(|_| PyValueError::new_err("invalid timestamp range bound"))?
        {
            return Ok(PgDbapiBoundParam::TextFmt(text));
        }
        match bind_pg_dbapi_param(py, obj, ty)? {
            PgDbapiBoundParam::Numeric(s) => Ok(match encode_pg_numeric_vec(&s) {
                Ok(bytes) => PgDbapiBoundParam::Bytes(bytes),
                Err(_) => PgDbapiBoundParam::TextFmt(s),
            }),
            param => Ok(param),
        }
    }

    fn bind_pg_dbapi_param(
        py: Python<'_>,
        obj: &Bound<'_, PyAny>,
        ty: &PgType,
    ) -> PyResult<PgDbapiBoundParam> {
        if obj.is_none() {
            return Ok(PgDbapiBoundParam::Null);
        }

        if let PgKind::Domain(inner) = ty.kind() {
            return bind_pg_dbapi_param(py, obj, inner);
        }

        if obj.is_instance_of::<PyBool>() {
            let b: bool = obj.extract()?;
            return match *ty {
                PgType::BOOL => Ok(PgDbapiBoundParam::Bool(b)),
                PgType::INT2 => Ok(PgDbapiBoundParam::Int2(if b { 1 } else { 0 })),
                PgType::INT4 => Ok(PgDbapiBoundParam::Int4(if b { 1 } else { 0 })),
                PgType::INT8 => Ok(PgDbapiBoundParam::Int8(if b { 1 } else { 0 })),
                _ => Ok(bind_text_or_textfmt(
                    ty,
                    if b { "true" } else { "false" }.to_string(),
                )),
            };
        }

        if obj.is_instance_of::<PyInt>() {
            if let Ok(n) = obj.extract::<i64>() {
                return match *ty {
                    PgType::INT2 => Ok(PgDbapiBoundParam::Int2(
                        i16::try_from(n).map_err(|_| PyValueError::new_err("int2 overflow"))?,
                    )),
                    PgType::INT4 => Ok(PgDbapiBoundParam::Int4(
                        i32::try_from(n).map_err(|_| PyValueError::new_err("int4 overflow"))?,
                    )),
                    PgType::INT8 => Ok(PgDbapiBoundParam::Int8(n)),
                    PgType::OID => Ok(PgDbapiBoundParam::Oid(
                        u32::try_from(n).map_err(|_| PyValueError::new_err("oid overflow"))?,
                    )),
                    PgType::FLOAT4 => Ok(PgDbapiBoundParam::Float4(n as f32)),
                    PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(n as f64)),
                    PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(n.to_string())),
                    _ => Ok(bind_text_or_textfmt(ty, n.to_string())),
                };
            }
            let s: String = obj.str()?.extract()?;
            return match *ty {
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s)),
                _ => Ok(bind_text_or_textfmt(ty, s)),
            };
        }

        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            return match *ty {
                PgType::FLOAT4 => Ok(PgDbapiBoundParam::Float4(f as f32)),
                PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(f)),
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(obj.str()?.extract()?)),
                _ => Ok(bind_text_or_textfmt(ty, f.to_string())),
            };
        }

        if let Ok(py_str) = obj.cast::<PyString>() {
            let s = py_str.to_str()?;
            ensure_pg_text_has_no_nul(py, s)?;
            return match *ty {
                PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME | PgType::UNKNOWN => {
                    Ok(PgDbapiBoundParam::Text(s.to_owned()))
                }
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s.to_owned())),
                PgType::INET => {
                    let raw = encode_pg_inet(s, false)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid inet: {s}")))?;
                    Ok(PgDbapiBoundParam::Inet(raw))
                }
                PgType::CIDR => {
                    let raw = encode_pg_inet(s, true)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid cidr: {s}")))?;
                    Ok(PgDbapiBoundParam::Inet(raw))
                }
                PgType::JSONB => Ok(PgDbapiBoundParam::Jsonb(s.to_owned())),
                PgType::JSON => Ok(PgDbapiBoundParam::Json(s.to_owned())),
                PgType::UUID => {
                    let arr = parse_uuid_bytes(s)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid uuid: {s}")))?;
                    Ok(PgDbapiBoundParam::Uuid(arr))
                }
                PgType::DATE => {
                    let (y, m, d) = parse_iso_date(s)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid date: {s}")))?;
                    let pg_days = i32::try_from(days_from_civil(y, m, d) - PG_EPOCH_UNIX_DAYS)
                        .map_err(|_| PyValueError::new_err("date out of range"))?;
                    Ok(PgDbapiBoundParam::Date(pg_days))
                }
                PgType::TIME => {
                    let (h, m, sec, us) = parse_iso_time(s)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid time: {s}")))?;
                    let total_us =
                        (i64::from(h) * 3600 + i64::from(m) * 60 + i64::from(sec)) * 1_000_000
                            + i64::from(us);
                    Ok(PgDbapiBoundParam::Time(total_us))
                }
                PgType::TIMESTAMP => {
                    let dt = parse_iso_datetime(s)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid timestamp: {s}")))?;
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
                    .ok_or_else(|| PyValueError::new_err("timestamp out of range"))?;
                    Ok(PgDbapiBoundParam::Timestamp(us))
                }
                PgType::TIMESTAMPTZ => {
                    let dt = parse_iso_datetime(s)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid timestamptz: {s}")))?;
                    let off_us = i64::from(dt.offset_secs.unwrap_or(0)) * 1_000_000;
                    let us = ymdhmsu_to_pg_micros(
                        dt.year,
                        dt.month,
                        dt.day,
                        dt.hour,
                        dt.minute,
                        dt.second,
                        dt.microsecond,
                        off_us,
                    )
                    .ok_or_else(|| PyValueError::new_err("timestamptz out of range"))?;
                    Ok(PgDbapiBoundParam::Timestamp(us))
                }
                PgType::INT2 => Ok(PgDbapiBoundParam::Int2(
                    s.trim()
                        .parse::<i16>()
                        .map_err(|_| PyValueError::new_err("invalid int2"))?,
                )),
                PgType::INT4 => Ok(PgDbapiBoundParam::Int4(
                    s.trim()
                        .parse::<i32>()
                        .map_err(|_| PyValueError::new_err("invalid int4"))?,
                )),
                PgType::INT8 => Ok(PgDbapiBoundParam::Int8(
                    s.trim()
                        .parse::<i64>()
                        .map_err(|_| PyValueError::new_err("invalid int8"))?,
                )),
                PgType::OID => Ok(PgDbapiBoundParam::Oid(
                    s.trim()
                        .parse::<u32>()
                        .map_err(|_| PyValueError::new_err("invalid oid"))?,
                )),
                PgType::FLOAT4 => Ok(PgDbapiBoundParam::Float4(
                    s.trim()
                        .parse::<f32>()
                        .map_err(|_| PyValueError::new_err("invalid float4"))?,
                )),
                PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(
                    s.trim()
                        .parse::<f64>()
                        .map_err(|_| PyValueError::new_err("invalid float8"))?,
                )),
                PgType::BOOL => match s.trim().to_ascii_lowercase().as_str() {
                    "true" | "t" | "1" | "yes" | "y" | "on" => Ok(PgDbapiBoundParam::Bool(true)),
                    "false" | "f" | "0" | "no" | "n" | "off" => {
                        Ok(PgDbapiBoundParam::Bool(false))
                    }
                    _ => Err(PyValueError::new_err("invalid bool")),
                },
                _ => Ok(PgDbapiBoundParam::TextFmt(s.to_owned())),
            };
        }

        if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(PgDbapiBoundParam::Bytes(b));
        }

        if let Ok(dt) = obj.cast::<PyDateTime>() {
            let year = dt.get_year();
            let month = dt.get_month();
            let day = dt.get_day();
            if matches!(*ty, PgType::TIMESTAMP | PgType::TIMESTAMPTZ) {
                let tzinfo = obj.getattr("tzinfo")?;
                let offset_us = if tzinfo.is_none() {
                    0i64
                } else {
                    let offset = obj.call_method0("utcoffset")?;
                    if offset.is_none() {
                        0i64
                    } else if let Ok(td) = offset.cast::<PyDelta>() {
                        (i64::from(td.get_days()) * 86_400 + i64::from(td.get_seconds()))
                            * 1_000_000
                            + i64::from(td.get_microseconds())
                    } else {
                        let days: i64 = offset.getattr("days")?.extract()?;
                        let secs: i64 = offset.getattr("seconds")?.extract()?;
                        let usecs: i64 = offset.getattr("microseconds")?.extract()?;
                        ((days * 86_400) + secs) * 1_000_000 + usecs
                    }
                };
                let total_us = ymdhmsu_to_pg_micros(
                    year,
                    month,
                    day,
                    dt.get_hour(),
                    dt.get_minute(),
                    dt.get_second(),
                    dt.get_microsecond(),
                    offset_us,
                )
                .ok_or_else(|| PyValueError::new_err("timestamp out of range"))?;
                return Ok(PgDbapiBoundParam::Timestamp(total_us));
            }
            if *ty == PgType::DATE {
                if !is_valid_ymd(year, month, day) {
                    return Err(PyValueError::new_err("invalid date"));
                }
                let pg_days = i32::try_from(days_from_civil(year, month, day) - PG_EPOCH_UNIX_DAYS)
                    .map_err(|_| PyValueError::new_err("date out of range"))?;
                return Ok(PgDbapiBoundParam::Date(pg_days));
            }
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(bind_text_or_textfmt(ty, s));
        }

        if let Ok(d) = obj.cast::<PyDate>() {
            if *ty == PgType::DATE {
                let year = d.get_year();
                let month = d.get_month();
                let day = d.get_day();
                if !is_valid_ymd(year, month, day) {
                    return Err(PyValueError::new_err("invalid date"));
                }
                let pg_days = i32::try_from(days_from_civil(year, month, day) - PG_EPOCH_UNIX_DAYS)
                    .map_err(|_| PyValueError::new_err("date out of range"))?;
                return Ok(PgDbapiBoundParam::Date(pg_days));
            }
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(bind_text_or_textfmt(ty, s));
        }

        if let Ok(t) = obj.cast::<PyTime>() {
            let h = i64::from(t.get_hour());
            let m = i64::from(t.get_minute());
            let s = i64::from(t.get_second());
            let us = i64::from(t.get_microsecond());
            let total_us = ((h * 3600) + (m * 60) + s) * 1_000_000 + us;
            if *ty == PgType::TIME {
                return Ok(PgDbapiBoundParam::Time(total_us));
            }
            if *ty == PgType::TIMETZ {
                let tzinfo = obj.getattr("tzinfo")?;
                let offset_secs = if tzinfo.is_none() {
                    0i32
                } else {
                    let offset = obj.call_method0("utcoffset")?;
                    if offset.is_none() {
                        0i32
                    } else if let Ok(td) = offset.cast::<PyDelta>() {
                        td.get_days() * 86_400 + td.get_seconds()
                    } else {
                        let days: i32 = offset.getattr("days")?.extract()?;
                        let secs: i32 = offset.getattr("seconds")?.extract()?;
                        days * 86_400 + secs
                    }
                };
                return Ok(PgDbapiBoundParam::Timetz(total_us, -offset_secs));
            }
            let iso: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(bind_text_or_textfmt(ty, iso));
        }

        if let Ok(td) = obj.cast::<PyDelta>() {
            if *ty == PgType::INTERVAL {
                let days = td.get_days();
                let secs = i64::from(td.get_seconds());
                let us = i64::from(td.get_microseconds());
                return Ok(PgDbapiBoundParam::Interval(secs * 1_000_000 + us, days, 0));
            }
            let s: String = obj.str()?.extract()?;
            return Ok(bind_text_or_textfmt(ty, s));
        }

        if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            if let PgKind::Array(elem_ty) = ty.kind() {
                if let Some(text) = pg_integer_array_text(obj, elem_ty)? {
                    return Ok(PgDbapiBoundParam::TextFmt(text));
                }
                if pg_requires_text_input(elem_ty)
                    && infer_pg_param_oid_py(obj, false)? != ty.oid()
                    && let Ok(array) = extract_wire_param_item(py, obj, true)
                    && let Some(text) = array
                        .array_text_for_binding(elem_ty)
                        .map_err(|_| PyValueError::new_err("invalid array parameter"))?
                {
                    return Ok(PgDbapiBoundParam::TextFmt(text));
                }
                fn flatten_py_nd_array<'py>(
                    py: Python<'py>,
                    obj: &Bound<'py, PyAny>,
                    elem_ty: &PgType,
                    depth: u8,
                ) -> PyResult<(Vec<usize>, Vec<Option<Vec<u8>>>)> {
                    if depth == 0 {
                        return Err(PyValueError::new_err("array dimensions too deep"));
                    }
                    let seq = obj.cast::<PySequence>()?;
                    let len = seq.len()?;
                    if len == 0 {
                        return Ok((Vec::new(), Vec::new()));
                    }
                    let mut items = Vec::with_capacity(len);
                    let mut has_nested = false;
                    let mut has_leaf = false;
                    for i in 0..len {
                        let it = seq.get_item(i)?;
                        if it.is_instance_of::<PyList>() || it.is_instance_of::<PyTuple>() {
                            has_nested = true;
                        } else {
                            has_leaf = true;
                        }
                        items.push(it);
                    }
                    if has_nested && has_leaf {
                        return Err(PyValueError::new_err(
                            "multidimensional array must have regular dimensions",
                        ));
                    }
                    if !has_nested {
                        let mut elems: Vec<Option<Vec<u8>>> = Vec::with_capacity(len);
                        for it in items {
                            if it.is_none() {
                                elems.push(None);
                            } else {
                                let bound_el = bind_pg_dbapi_param(py, &it, elem_ty)?;
                                let mut buf = BytesMut::new();
                                match bound_el
                                    .to_sql(elem_ty, &mut buf)
                                    .map_err(|e| PyValueError::new_err(e.to_string()))?
                                {
                                    IsNull::Yes => elems.push(None),
                                    IsNull::No => elems.push(Some(buf.to_vec())),
                                }
                            }
                        }
                        return Ok((vec![len], elems));
                    }
                    let mut expected_sub_dims: Option<Vec<usize>> = None;
                    let mut flat = Vec::new();
                    for it in items {
                        let (sub_dims, sub_elems) =
                            flatten_py_nd_array(py, &it, elem_ty, depth - 1)?;
                        match &expected_sub_dims {
                            None => expected_sub_dims = Some(sub_dims),
                            Some(exp) if *exp == sub_dims => {}
                            Some(_) => {
                                return Err(PyValueError::new_err(
                                    "multidimensional array must have matching sub-dimensions",
                                ));
                            }
                        }
                        flat.extend(sub_elems);
                    }
                    let sub_dims = expected_sub_dims.unwrap_or_default();
                    if sub_dims.is_empty() {
                        return Ok((Vec::new(), Vec::new()));
                    }
                    let mut dims = Vec::with_capacity(1 + sub_dims.len());
                    dims.push(len);
                    dims.extend(sub_dims);
                    Ok((dims, flat))
                }
                let (dims, elems) = flatten_py_nd_array(py, obj, elem_ty, 8)?;
                return Ok(PgDbapiBoundParam::GenericArr {
                    elem_oid: elem_ty.oid(),
                    dims,
                    elems,
                });
            }
            if matches!(
                *ty,
                PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME | PgType::UNKNOWN
            ) {
                let mut literal = String::new();
                format_pg_array_text_literal_py(py, obj, &mut literal)?;
                return Ok(PgDbapiBoundParam::Text(literal));
            }
        }

        if obj.is_instance_of::<PyDict>() {
            let dict = obj.cast::<PyDict>()?;
            let mut entries = Vec::with_capacity(dict.len());
            for (k, v) in dict.iter() {
                let ks: String = k.str()?.extract()?;
                let vs: Option<String> = if v.is_none() {
                    None
                } else {
                    Some(v.str()?.extract()?)
                };
                entries.push((ks, vs));
            }
            if ty.name() == "hstore" {
                return Ok(PgDbapiBoundParam::HStore(entries));
            }
            return Ok(bind_text_or_textfmt(ty, format_pg_hstore_text(&entries)));
        }

        let type_name = obj.get_type().name()?;
        let type_name_str = type_name.to_str()?;

        if matches!(
            type_name_str,
            "Range" | "NumericRange" | "DateRange" | "DateTimeRange" | "DateTimeTZRange"
        ) {
            let mod_name: String = obj.get_type().getattr("__module__")?.extract()?;
            if mod_name.starts_with("psycopg") {
                let empty: bool = obj.getattr("isempty")?.extract()?;
                if let Some(sub_ty) = pg_range_subtype(ty) {
                    if empty {
                        return Ok(PgDbapiBoundParam::Range {
                            empty: true,
                            lower_inc: false,
                            upper_inc: false,
                            lower: None,
                            upper: None,
                        });
                    }
                    let lower_inc: bool = obj.getattr("lower_inc")?.extract()?;
                    let upper_inc: bool = obj.getattr("upper_inc")?.extract()?;
                    let lb_obj = obj.getattr("lower")?;
                    let ub_obj = obj.getattr("upper")?;
                    let enc_bound = |b: &Bound<'_, PyAny>| -> PyResult<Option<Vec<u8>>> {
                        if b.is_none() {
                            return Ok(None);
                        }
                        let bound_el = bind_pg_dbapi_param(py, b, &sub_ty)?;
                        let mut buf = BytesMut::new();
                        match bound_el
                            .to_sql(&sub_ty, &mut buf)
                            .map_err(|e| PyValueError::new_err(e.to_string()))?
                        {
                            IsNull::Yes => Ok(None),
                            IsNull::No => Ok(Some(buf.to_vec())),
                        }
                    };
                    let lb = enc_bound(&lb_obj)?;
                    let ub = enc_bound(&ub_obj)?;
                    return Ok(PgDbapiBoundParam::Range {
                        empty: false,
                        lower_inc: lower_inc && lb.is_some(),
                        upper_inc: upper_inc && ub.is_some(),
                        lower: lb,
                        upper: ub,
                    });
                }
                if let Ok(WireParam::Range {
                    empty,
                    lower_inc,
                    upper_inc,
                    lower,
                    upper,
                }) = extract_wire_param_item(py, obj, false)
                    && let Ok(lit) = format_pg_range_text_wire(
                        empty,
                        lower_inc,
                        upper_inc,
                        lower.as_deref(),
                        upper.as_deref(),
                    )
                {
                    return Ok(bind_text_or_textfmt(ty, lit));
                }
            }
        }

        if type_name_str == "Jsonb" || type_name_str == "Json" {
            let inner_obj = obj.getattr("obj")?;
            let dumps = obj.getattr("dumps")?;
            let json_str: String = if !dumps.is_none() {
                dumps.call1((inner_obj,))?.extract()?
            } else {
                let json_dumps = get_cached_json_dumps(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import json.dumps"))?;
                json_dumps.call1((inner_obj,))?.extract()?
            };
            return match *ty {
                PgType::JSONB => Ok(PgDbapiBoundParam::Jsonb(json_str)),
                PgType::JSON => Ok(PgDbapiBoundParam::Json(json_str)),
                _ => Ok(bind_text_or_textfmt(ty, json_str)),
            };
        }

        if type_name_str == "memoryview" {
            let b: Vec<u8> = obj.call_method0("tobytes")?.extract()?;
            return Ok(PgDbapiBoundParam::Bytes(b));
        }

        if type_name_str == "Binary" {
            let inner = obj.getattr("obj")?;
            if inner.is_instance_of::<PyBytes>() || inner.is_instance_of::<PyByteArray>() {
                let b: Vec<u8> = inner.extract()?;
                return Ok(PgDbapiBoundParam::Bytes(b));
            }
            let inner_name = inner.get_type().name()?;
            if inner_name == "memoryview" {
                let b: Vec<u8> = inner.call_method0("tobytes")?.extract()?;
                return Ok(PgDbapiBoundParam::Bytes(b));
            }
        }

        if type_name_str == "Decimal" {
            let s: String = obj.str()?.extract()?;
            return match *ty {
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s)),
                PgType::FLOAT4 => Ok(PgDbapiBoundParam::Float4(
                    s.parse::<f32>().unwrap_or(f32::NAN),
                )),
                PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(
                    s.parse::<f64>().unwrap_or(f64::NAN),
                )),
                PgType::INT2 => Ok(PgDbapiBoundParam::Int2(
                    s.trim()
                        .parse::<i16>()
                        .map_err(|_| PyValueError::new_err("invalid int2 decimal"))?,
                )),
                PgType::INT4 => Ok(PgDbapiBoundParam::Int4(
                    s.trim()
                        .parse::<i32>()
                        .map_err(|_| PyValueError::new_err("invalid int4 decimal"))?,
                )),
                PgType::INT8 => Ok(PgDbapiBoundParam::Int8(
                    s.trim()
                        .parse::<i64>()
                        .map_err(|_| PyValueError::new_err("invalid int8 decimal"))?,
                )),
                _ => Ok(bind_text_or_textfmt(ty, s)),
            };
        }

        if type_name_str == "UUID" {
            if *ty == PgType::UUID {
                let raw: Vec<u8> = obj.getattr("bytes")?.extract()?;
                let arr: [u8; 16] = raw
                    .try_into()
                    .map_err(|_| PyValueError::new_err("invalid uuid"))?;
                return Ok(PgDbapiBoundParam::Uuid(arr));
            }
            let s: String = obj.str()?.extract()?;
            return Ok(bind_text_or_textfmt(ty, s));
        }

        let s: String = obj.str()?.extract()?;
        if *ty == PgType::INET {
            let raw = encode_pg_inet(&s, false)
                .ok_or_else(|| PyValueError::new_err(format!("invalid inet: {s}")))?;
            return Ok(PgDbapiBoundParam::Inet(raw));
        }
        if *ty == PgType::CIDR {
            let raw = encode_pg_inet(&s, true)
                .ok_or_else(|| PyValueError::new_err(format!("invalid cidr: {s}")))?;
            return Ok(PgDbapiBoundParam::Inet(raw));
        }
        Ok(bind_text_or_textfmt(ty, s))
    }

    fn decode_pg_timestamptz<'py>(
        py: Python<'py>,
        us: i64,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let utc = get_cached_utc_tz(py)
            .map_err(|_| PyRuntimeError::new_err("failed to get UTC tz"))?;
        let target_tz = tz.filter(|t| !t.is_none() && !t.is(utc));
        let day_shifts: &[i64] = if target_tz.is_some() {
            &[0, 1, -1]
        } else {
            &[0]
        };
        let (day_shift, (y, m, d, h, min, s, micro)) = day_shifts
            .iter()
            .find_map(|&days| {
                let shifted = us.checked_sub(days * MICROS_PER_DAY)?;
                pg_micros_to_ymdhmsu(shifted).map(|parts| (days, parts))
            })
            .ok_or_else(|| pg_data_error(py, "timestamptz out of range"))?;
        let Some(target_tz) = target_tz else {
            let tzinfo = use_tz.then_some(utc);
            return Ok(PyDateTime::new(py, y, m, d, h, min, s, micro, tzinfo)?.into_any());
        };
        let mut local = PyDateTime::new(py, y, m, d, h, min, s, micro, Some(utc))?
            .call_method1("astimezone", (target_tz,))?;
        if day_shift != 0 {
            local = local.add(PyDelta::new(py, day_shift as i32, 0, 0, false)?)?;
        }
        if use_tz {
            return Ok(local);
        }
        let kwargs = PyDict::new(py);
        kwargs.set_item("tzinfo", py.None())?;
        local.call_method("replace", (), Some(&kwargs))
    }

    fn decode_pg_dbapi_scalar_raw<'py>(
        py: Python<'py>,
        elem_oid: u32,
        raw: &[u8],
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        match elem_oid {
            16 if raw.len() == 1 => {
                let b = raw[0] != 0;
                Ok(b.into_pyobject(py)?.to_owned().into_any())
            }
            21 if raw.len() == 2 => {
                let n = i16::from_be_bytes([raw[0], raw[1]]);
                Ok(n.into_pyobject(py)?.into_any())
            }
            23 if raw.len() == 4 => {
                let n = i32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                Ok(n.into_pyobject(py)?.into_any())
            }
            20 if raw.len() == 8 => {
                let n = i64::from_be_bytes(raw.try_into().unwrap());
                Ok(n.into_pyobject(py)?.into_any())
            }
            700 if raw.len() == 4 => {
                let f = f32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                Ok(widen_pg_float4(f).into_pyobject(py)?.into_any())
            }
            701 if raw.len() == 8 => {
                let f = f64::from_be_bytes(raw.try_into().unwrap());
                Ok(f.into_pyobject(py)?.into_any())
            }
            25 | 1043 | 1042 | 19 => {
                let s = String::from_utf8_lossy(raw).into_owned();
                Ok(s.into_pyobject(py)?.into_any())
            }
            114 => {
                let s = String::from_utf8_lossy(raw);
                match text_loader {
                    Some(loader) => loader.call1((elem_oid, s.as_ref())),
                    None => Ok(s.as_ref().into_pyobject(py)?.into_any()),
                }
            }
            3802 => {
                let payload = if raw.first() == Some(&1u8) {
                    &raw[1..]
                } else {
                    raw
                };
                let s = String::from_utf8_lossy(payload).into_owned();
                Ok(s.into_pyobject(py)?.into_any())
            }
            2950 if raw.len() == 16 => {
                let uuid_cls = get_cached_uuid_cls(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import uuid.UUID"))?;
                uuid_cls.call1((py.None(), PyBytes::new(py, raw)))
            }
            1700 => {
                let num = PgNumeric::from_sql(&PgType::NUMERIC, raw)
                    .map_err(|e| PyValueError::new_err(e.to_string()))?;
                let dec_cls = get_cached_decimal_cls(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import decimal.Decimal"))?;
                let s = if num.is_nan() {
                    "NaN".to_string()
                } else if num.is_pos_inf() {
                    "Infinity".to_string()
                } else if num.is_neg_inf() {
                    "-Infinity".to_string()
                } else {
                    num.to_decimal_string().unwrap_or_else(|| "0".to_string())
                };
                dec_cls.call1((s,))
            }
            1082 if raw.len() == 4 => {
                let days = i32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                let (y, m, d) = pg_days_to_ymd(days)
                    .ok_or_else(|| pg_data_error(py, "date out of range"))?;
                Ok(PyDate::new(py, y, m, d)?.into_any())
            }
            1083 if raw.len() == 8 => {
                let us = i64::from_be_bytes(raw.try_into().unwrap());
                if !(0..MICROS_PER_DAY).contains(&us) {
                    return Err(pg_data_error(py, "time out of range"));
                }
                let total_secs = (us / 1_000_000) as u64;
                let micro = (us % 1_000_000) as u32;
                let h = (total_secs / 3600) as u8;
                let m = ((total_secs % 3600) / 60) as u8;
                let s = (total_secs % 60) as u8;
                Ok(PyTime::new(py, h, m, s, micro, None)?.into_any())
            }
            1114 if raw.len() == 8 => {
                let us = i64::from_be_bytes(raw.try_into().unwrap());
                let (y, m, d, h, min, s, micro) = pg_micros_to_ymdhmsu(us)
                    .ok_or_else(|| pg_data_error(py, "timestamp out of range"))?;
                Ok(PyDateTime::new(py, y, m, d, h, min, s, micro, None)?.into_any())
            }
            1184 if raw.len() == 8 => {
                let us = i64::from_be_bytes(raw.try_into().unwrap());
                decode_pg_timestamptz(py, us, use_tz, tz)
            }
            1186 if raw.len() == 16 => {
                let us = i64::from_be_bytes(raw[0..8].try_into().unwrap());
                let days = i32::from_be_bytes(raw[8..12].try_into().unwrap());
                let months = i32::from_be_bytes(raw[12..16].try_into().unwrap());
                let (d, s, u) = pg_interval_to_dsu(days, us, months)
                    .ok_or_else(|| pg_data_error(py, "interval out of timedelta range"))?;
                Ok(PyDelta::new(py, d, s, u, false)?.into_any())
            }
            26 if raw.len() == 4 => {
                let n = u32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                Ok(n.into_pyobject(py)?.into_any())
            }
            17 => Ok(PyBytes::new(py, raw).into_any()),
            _ => match std::str::from_utf8(raw) {
                Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                Err(_) => Ok(PyBytes::new(py, raw).into_any()),
            },
        }
    }

    fn unwrap_pg_domain(mut ty: &PgType) -> &PgType {
        while let PgKind::Domain(inner) = ty.kind() {
            ty = inner;
        }
        ty
    }

    fn push_pg_composite_field_text(out: &mut String, val: &str) {
        let needs_quotes = val.is_empty()
            || val
                .bytes()
                .any(|b| matches!(b, b',' | b'(' | b')' | b'"' | b'\\' | b' ' | b'\t' | b'\n' | b'\r'));
        if !needs_quotes {
            out.push_str(val);
            return;
        }
        out.push('"');
        for ch in val.chars() {
            if ch == '"' || ch == '\\' {
                out.push(ch);
            }
            out.push(ch);
        }
        out.push('"');
    }

    fn decode_pg_binary_composite_text(
        py: Python<'_>,
        raw: &[u8],
        use_tz: bool,
        tz: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Option<String>> {
        if raw.len() < 4 {
            return Ok(None);
        }
        let ncols = i32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
        if ncols < 0 {
            return Ok(None);
        }
        let mut pos = 4usize;
        let mut out = String::from("(");
        for i in 0..(ncols as usize) {
            if i > 0 {
                out.push(',');
            }
            if pos + 8 > raw.len() {
                return Ok(None);
            }
            let field_oid = u32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]);
            let field_len =
                i32::from_be_bytes([raw[pos + 4], raw[pos + 5], raw[pos + 6], raw[pos + 7]]);
            pos += 8;
            if field_len < 0 {
                continue;
            }
            let flen = field_len as usize;
            if pos + flen > raw.len() {
                return Ok(None);
            }
            let fbytes = &raw[pos..pos + flen];
            pos += flen;
            let py_val = decode_pg_dbapi_scalar_raw(py, field_oid, fbytes, use_tz, tz, None)?;
            let s: String = if py_val.is_instance_of::<PyBool>() {
                if py_val.extract::<bool>()? {
                    "t".to_owned()
                } else {
                    "f".to_owned()
                }
            } else {
                py_val.str()?.extract()?
            };
            push_pg_composite_field_text(&mut out, &s);
        }
        if pos != raw.len() {
            return Ok(None);
        }
        out.push(')');
        Ok(Some(out))
    }

    fn decode_pg_dbapi_cell<'py>(
        py: Python<'py>,
        row: &PgRow,
        idx: usize,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let col = &row.columns()[idx];
        let ty = unwrap_pg_domain(col.type_());
        match *ty {
            PgType::BOOL => match row.try_get::<_, Option<bool>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(b) => Ok(b.into_pyobject(py)?.to_owned().into_any()),
            },
            PgType::INT2 => match row.try_get::<_, Option<i16>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(n) => Ok(n.into_pyobject(py)?.into_any()),
            },
            PgType::INT4 => match row.try_get::<_, Option<i32>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(n) => Ok(n.into_pyobject(py)?.into_any()),
            },
            PgType::INT8 => match row.try_get::<_, Option<i64>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(n) => Ok(n.into_pyobject(py)?.into_any()),
            },
            PgType::OID => match row.try_get::<_, Option<u32>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(n) => Ok(n.into_pyobject(py)?.into_any()),
            },
            PgType::FLOAT4 => match row.try_get::<_, Option<f32>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(f) => Ok(widen_pg_float4(f).into_pyobject(py)?.into_any()),
            },
            PgType::FLOAT8 => match row.try_get::<_, Option<f64>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(f) => Ok(f.into_pyobject(py)?.into_any()),
            },
            PgType::TEXT | PgType::VARCHAR | PgType::BPCHAR | PgType::NAME | PgType::UNKNOWN => {
                match row.try_get::<_, Option<&str>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                }
            }
            PgType::BYTEA => match row.try_get::<_, Option<&[u8]>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(b) => Ok(PyBytes::new(py, b).into_any()),
            },
            PgType::NUMERIC => {
                match row.try_get::<_, Option<PgNumeric>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(num) => {
                        let dec_cls = get_cached_decimal_cls(py)
                            .map_err(|_| PyRuntimeError::new_err("failed to import decimal.Decimal"))?;
                        let s = if num.is_nan() {
                            "NaN".to_string()
                        } else if num.is_pos_inf() {
                            "Infinity".to_string()
                        } else if num.is_neg_inf() {
                            "-Infinity".to_string()
                        } else {
                            num.to_decimal_string().unwrap_or_else(|| "0".to_string())
                        };
                        dec_cls.call1((s,))
                    }
                }
            }
            PgType::UUID => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        let uuid_cls = get_cached_uuid_cls(py)
                            .map_err(|_| PyRuntimeError::new_err("failed to import uuid.UUID"))?;
                        uuid_cls.call1((py.None(), PyBytes::new(py, &raw.0)))
                    }
                }
            }
            PgType::DATE => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 4 => {
                        let days = i32::from_be_bytes([raw.0[0], raw.0[1], raw.0[2], raw.0[3]]);
                        let (y, m, d) = pg_days_to_ymd(days)
                            .ok_or_else(|| pg_data_error(py, "date out of range"))?;
                        Ok(PyDate::new(py, y, m, d)?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::TIME => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 8 => {
                        let us = i64::from_be_bytes(raw.0.try_into().unwrap());
                        if !(0..MICROS_PER_DAY).contains(&us) {
                            return Err(pg_data_error(py, "time out of range"));
                        }
                        let total_secs = (us / 1_000_000) as u64;
                        let micro = (us % 1_000_000) as u32;
                        let h = (total_secs / 3600) as u8;
                        let m = ((total_secs % 3600) / 60) as u8;
                        let s = (total_secs % 60) as u8;
                        Ok(PyTime::new(py, h, m, s, micro, None)?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::TIMETZ => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 12 => {
                        let us = i64::from_be_bytes(raw.0[0..8].try_into().unwrap());
                        let zone_secs = i32::from_be_bytes(raw.0[8..12].try_into().unwrap());
                        if !(0..MICROS_PER_DAY).contains(&us) {
                            return Err(pg_data_error(py, "timetz out of range"));
                        }
                        let total_secs = (us / 1_000_000) as u64;
                        let micro = (us % 1_000_000) as u32;
                        let h = (total_secs / 3600) as u8;
                        let m = ((total_secs % 3600) / 60) as u8;
                        let s = (total_secs % 60) as u8;
                        let td = PyDelta::new(py, 0, -zone_secs, 0, true)?;
                        let tz_obj = get_cached_timezone_cls(py)?.call1((td,))?;
                        let tz_info = tz_obj.cast::<pyo3::types::PyTzInfo>()?;
                        Ok(PyTime::new(py, h, m, s, micro, Some(tz_info))?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::TIMESTAMP | PgType::TIMESTAMPTZ => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 8 => {
                        let us = i64::from_be_bytes(raw.0.try_into().unwrap());
                        if *ty == PgType::TIMESTAMPTZ {
                            return decode_pg_timestamptz(py, us, use_tz, tz);
                        }
                        let (y, m, d, h, min, s, micro) = pg_micros_to_ymdhmsu(us)
                            .ok_or_else(|| pg_data_error(py, "timestamp out of range"))?;
                        Ok(PyDateTime::new(py, y, m, d, h, min, s, micro, None)?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::INET | PgType::CIDR => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match format_pg_inet(&raw.0) {
                        Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                        None => Ok(PyBytes::new(py, &raw.0).into_any()),
                    },
                }
            }
            PgType::INTERVAL => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 16 => {
                        let us = i64::from_be_bytes(raw.0[0..8].try_into().unwrap());
                        let days = i32::from_be_bytes(raw.0[8..12].try_into().unwrap());
                        let months = i32::from_be_bytes(raw.0[12..16].try_into().unwrap());
                        let (d, s, u) = pg_interval_to_dsu(days, us, months)
                            .ok_or_else(|| pg_data_error(py, "interval out of timedelta range"))?;
                        Ok(PyDelta::new(py, d, s, u, false)?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::JSON => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => decode_pg_dbapi_scalar_raw(
                        py, ty.oid(), &raw.0, use_tz, tz, text_loader,
                    ),
                }
            }
            PgType::JSONB => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        let payload = if raw.0.first() == Some(&1u8) {
                            &raw.0[1..]
                        } else {
                            &raw.0[..]
                        };
                        let s = String::from_utf8_lossy(payload).into_owned();
                        Ok(s.into_pyobject(py)?.into_any())
                    }
                }
            }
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
            | PgType::NUMERIC_ARRAY
            | PgType::DATE_ARRAY
            | PgType::TIME_ARRAY
            | PgType::TIMESTAMP_ARRAY
            | PgType::TIMESTAMPTZ_ARRAY
            | PgType::INTERVAL_ARRAY
            | PgType::OID_ARRAY
            | PgType::BYTEA_ARRAY
            | PgType::JSON_ARRAY
            | PgType::JSONB_ARRAY => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        if let Some((elem_oid, dims, elems)) = decode_pg_binary_array_nd(&raw.0) {
                            let mut flat: Vec<Bound<'py, PyAny>> = Vec::with_capacity(elems.len());
                            for el in elems {
                                match el {
                                    None => flat.push(py.None().into_bound(py)),
                                    Some(bytes) => {
                                        let py_el = decode_pg_dbapi_scalar_raw(
                                            py, elem_oid, bytes, use_tz, tz, text_loader,
                                        )?;
                                        flat.push(py_el);
                                    }
                                }
                            }
                            fn nest_py_list<'py>(
                                py: Python<'py>,
                                dims: &[usize],
                                iter: &mut std::vec::IntoIter<Bound<'py, PyAny>>,
                            ) -> PyResult<Bound<'py, PyAny>> {
                                if dims.is_empty() {
                                    return Ok(PyList::empty(py).into_any());
                                }
                                let list = PyList::empty(py);
                                if dims.len() == 1 {
                                    for _ in 0..dims[0] {
                                        if let Some(v) = iter.next() {
                                            list.append(v)?;
                                        }
                                    }
                                } else {
                                    for _ in 0..dims[0] {
                                        let sub = nest_py_list(py, &dims[1..], iter)?;
                                        list.append(sub)?;
                                    }
                                }
                                Ok(list.into_any())
                            }
                            let mut iter = flat.into_iter();
                            nest_py_list(py, &dims, &mut iter)
                        } else {
                            Ok(PyBytes::new(py, &raw.0).into_any())
                        }
                    }
                }
            }
            PgType::INT4_RANGE
            | PgType::INT8_RANGE
            | PgType::NUM_RANGE
            | PgType::DATE_RANGE
            | PgType::TS_RANGE
            | PgType::TSTZ_RANGE => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        if let Some((empty, lb_inc, ub_inc, lb_bytes, ub_bytes)) =
                            decode_pg_binary_range(&raw.0)
                        {
                            let range_cls = get_cached_pg_range_cls(py).map_err(|_| {
                                PyRuntimeError::new_err("failed to import psycopg Range")
                            })?;
                            if empty {
                                let kwargs = PyDict::new(py);
                                kwargs.set_item("empty", true)?;
                                return range_cls.call((), Some(&kwargs));
                            }
                            let sub_oid = match *ty {
                                PgType::INT4_RANGE => 23u32,
                                PgType::INT8_RANGE => 20u32,
                                PgType::NUM_RANGE => 1700u32,
                                PgType::DATE_RANGE => 1082u32,
                                PgType::TS_RANGE => 1114u32,
                                PgType::TSTZ_RANGE => 1184u32,
                                _ => 0u32,
                            };
                            let lb_obj = match lb_bytes {
                                None => py.None().into_bound(py),
                                Some(b) => decode_pg_dbapi_scalar_raw(py, sub_oid, b, use_tz, tz, None)?,
                            };
                            let ub_obj = match ub_bytes {
                                None => py.None().into_bound(py),
                                Some(b) => decode_pg_dbapi_scalar_raw(py, sub_oid, b, use_tz, tz, None)?,
                            };
                            let bounds = match (lb_inc, ub_inc) {
                                (true, true) => "[]",
                                (true, false) => "[)",
                                (false, true) => "(]",
                                (false, false) => "()",
                            };
                            range_cls.call1((lb_obj, ub_obj, bounds))
                        } else {
                            Ok(PyBytes::new(py, &raw.0).into_any())
                        }
                    }
                }
            }
            PgType::TS_VECTOR => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match decode_pg_binary_tsvector(&raw.0) {
                        Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                        None => Ok(PyBytes::new(py, &raw.0).into_any()),
                    },
                }
            }
            _ if ty.name() == "hstore" => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match decode_pg_binary_hstore(&raw.0) {
                        Some(pairs) => {
                            let dict = PyDict::new(py);
                            for (k, v) in pairs {
                                match v {
                                    None => dict.set_item(k, py.None())?,
                                    Some(vs) => dict.set_item(k, vs)?,
                                }
                            }
                            Ok(dict.into_any())
                        }
                        None => Ok(PyBytes::new(py, &raw.0).into_any()),
                    },
                }
            }
            _ if ty.name() == "ltree" => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match decode_pg_binary_ltree(&raw.0) {
                        Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                        None => match std::str::from_utf8(&raw.0) {
                            Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                            Err(_) => Ok(PyBytes::new(py, &raw.0).into_any()),
                        },
                    },
                }
            }
            _ if ty.name() == "vector" => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match decode_pg_binary_vector(&raw.0) {
                        Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                        None => match std::str::from_utf8(&raw.0) {
                            Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                            Err(_) => Ok(PyBytes::new(py, &raw.0).into_any()),
                        },
                    },
                }
            }
            _ if matches!(ty.kind(), PgKind::Composite(_)) => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => match decode_pg_binary_composite_text(py, &raw.0, use_tz, tz)? {
                        Some(s) => Ok(s.into_pyobject(py)?.into_any()),
                        None => match std::str::from_utf8(&raw.0) {
                            Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                            Err(_) => Ok(PyBytes::new(py, &raw.0).into_any()),
                        },
                    },
                }
            }
            _ if matches!(ty.kind(), PgKind::Enum(_)) || ty.name() == "citext" => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        let s = String::from_utf8_lossy(&raw.0).into_owned();
                        Ok(s.into_pyobject(py)?.into_any())
                    }
                }
            }
            _ => match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(raw) => match std::str::from_utf8(&raw.0) {
                    Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                    Err(_) => Ok(PyBytes::new(py, &raw.0).into_any()),
                },
            },
        }
    }

    fn render_pg_dbapi_sql(
        py: Python<'_>,
        sql: &str,
        params: &Bound<'_, PySequence>,
        oids: &[u32],
    ) -> PyResult<String> {
        let mut literals = Vec::with_capacity(oids.len());
        for (idx, &oid) in oids.iter().enumerate() {
            let item = params.get_item(idx)?;
            let literal = format_py_param_sql_literal(py, &item)?;
            literals.push(match PgType::from_oid(oid) {
                Some(ty) => format!("({literal})::pg_catalog.{}", ty.name()),
                None => literal,
            });
        }
        render_pg_sql_with_literals(sql, &literals)
            .ok_or_else(|| PyValueError::new_err("failed to render SQL parameters"))
    }

    fn format_py_param_sql_literal(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<String> {
        if obj.is_none() {
            return Ok("NULL".to_owned());
        }
        if obj.is_instance_of::<PyBool>() {
            let b: bool = obj.extract()?;
            return Ok(if b { "true" } else { "false" }.to_owned());
        }
        if obj.is_instance_of::<PyInt>() {
            let s: String = obj.str()?.extract()?;
            return Ok(s);
        }
        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            if f.is_nan() {
                return Ok("'NaN'::float8".to_owned());
            }
            if f.is_infinite() {
                return Ok(if f.is_sign_positive() {
                    "'Infinity'::float8".to_owned()
                } else {
                    "'-Infinity'::float8".to_owned()
                });
            }
            return Ok(format!("{f:?}"));
        }
        if let Ok(py_str) = obj.cast::<PyString>() {
            let s = py_str.to_str()?;
            return Ok(format_pg_sql_str_literal(s));
        }
        if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            let mut hex = String::with_capacity(b.len() * 2 + 12);
            hex.push_str("'\\x");
            for byte in b {
                use std::fmt::Write;
                let _ = write!(hex, "{byte:02x}");
            }
            hex.push_str("'::bytea");
            return Ok(hex);
        }
        if obj.is_instance_of::<PyDateTime>()
            || obj.is_instance_of::<PyDate>()
            || obj.is_instance_of::<PyTime>()
        {
            let iso: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(format_pg_sql_str_literal(&iso));
        }
        if let Ok(td) = obj.cast::<PyDelta>() {
            let days = td.get_days();
            let secs = td.get_seconds();
            let us = td.get_microseconds();
            return Ok(format!("'{days} days {secs} seconds {us} microseconds'::interval"));
        }
        if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            let mut literal = String::new();
            format_pg_array_text_literal_py(py, obj, &mut literal)?;
            return Ok(format_pg_sql_str_literal(&literal));
        }
        if obj.is_instance_of::<PyDict>() {
            let dict = obj.cast::<PyDict>()?;
            let mut entries = Vec::with_capacity(dict.len());
            for (k, v) in dict.iter() {
                let ks: String = k.str()?.extract()?;
                let vs: Option<String> = if v.is_none() {
                    None
                } else {
                    Some(v.str()?.extract()?)
                };
                entries.push((ks, vs));
            }
            return Ok(format_pg_sql_str_literal(&format_pg_hstore_text(&entries)));
        }
        let type_name = obj.get_type().name()?;
        let type_name_str = type_name.to_str()?;
        if type_name_str == "Jsonb" || type_name_str == "Json" {
            let inner_obj = obj.getattr("obj")?;
            let dumps = obj.getattr("dumps")?;
            let json_str: String = if !dumps.is_none() {
                dumps.call1((inner_obj,))?.extract()?
            } else {
                let json_dumps = get_cached_json_dumps(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import json.dumps"))?;
                json_dumps.call1((inner_obj,))?.extract()?
            };
            let suffix = if type_name_str == "Jsonb" {
                "::jsonb"
            } else {
                "::json"
            };
            return Ok(format!("{}{suffix}", format_pg_sql_str_literal(&json_str)));
        }
        if type_name_str == "memoryview" {
            let b: Vec<u8> = obj.call_method0("tobytes")?.extract()?;
            let mut hex = String::with_capacity(b.len() * 2 + 12);
            hex.push_str("'\\x");
            for byte in b {
                use std::fmt::Write;
                let _ = write!(hex, "{byte:02x}");
            }
            hex.push_str("'::bytea");
            return Ok(hex);
        }
        if type_name_str == "Binary" {
            let inner = obj.getattr("obj")?;
            let b: Vec<u8> = if inner.is_instance_of::<PyBytes>() || inner.is_instance_of::<PyByteArray>() {
                inner.extract()?
            } else {
                inner.call_method0("tobytes")?.extract()?
            };
            let mut hex = String::with_capacity(b.len() * 2 + 12);
            hex.push_str("'\\x");
            for byte in b {
                use std::fmt::Write;
                let _ = write!(hex, "{byte:02x}");
            }
            hex.push_str("'::bytea");
            return Ok(hex);
        }
        if matches!(
            type_name_str,
            "Range" | "NumericRange" | "DateRange" | "DateTimeRange" | "DateTimeTZRange"
        ) {
            if let Ok(WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            }) = extract_wire_param_item(py, obj, false)
                && let Ok(lit) = format_pg_range_text_wire(
                    empty,
                    lower_inc,
                    upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )
            {
                return Ok(format_pg_sql_str_literal(&lit));
            }
        }
        if type_name_str == "Decimal" {
            let s: String = obj.str()?.extract()?;
            return Ok(format!("{}::numeric", format_pg_sql_str_literal(&s)));
        }
        if type_name_str == "UUID" {
            let s: String = obj.str()?.extract()?;
            return Ok(format!("{}::uuid", format_pg_sql_str_literal(&s)));
        }
        let s: String = obj.str()?.extract()?;
        Ok(format_pg_sql_str_literal(&s))
    }

    fn decode_pg_text_array_node<'py>(
        py: Python<'py>,
        node: &PgTextArrayNode,
        elem_ty: &PgType,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        match node {
            PgTextArrayNode::Null => Ok(py.None().into_bound(py)),
            PgTextArrayNode::Scalar(s) => {
                decode_pg_text_cell(py, Some(s.as_str()), elem_ty, use_tz, tz, text_loader)
            }
            PgTextArrayNode::Array(items) => {
                let list = PyList::empty(py);
                for it in items {
                    list.append(decode_pg_text_array_node(
                        py, it, elem_ty, use_tz, tz, text_loader,
                    )?)?;
                }
                Ok(list.into_any())
            }
        }
    }

    fn decode_pg_text_cell<'py>(
        py: Python<'py>,
        raw_opt: Option<&str>,
        ty: &PgType,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let Some(s) = raw_opt else {
            return Ok(py.None().into_bound(py));
        };
        let ty = unwrap_pg_domain(ty);
        let load_temporal = || match text_loader {
            Some(loader) => loader.call1((ty.oid(), s)),
            None => Ok(s.into_pyobject(py)?.into_any()),
        };
        match *ty {
            PgType::BOOL => {
                let b = matches!(s, "t" | "true" | "TRUE" | "1");
                Ok(b.into_pyobject(py)?.to_owned().into_any())
            }
            PgType::INT2 => match s.parse::<i16>() {
                Ok(n) => Ok(n.into_pyobject(py)?.into_any()),
                Err(_) => Ok(s.into_pyobject(py)?.into_any()),
            },
            PgType::INT4 => match s.parse::<i32>() {
                Ok(n) => Ok(n.into_pyobject(py)?.into_any()),
                Err(_) => Ok(s.into_pyobject(py)?.into_any()),
            },
            PgType::INT8 => match s.parse::<i64>() {
                Ok(n) => Ok(n.into_pyobject(py)?.into_any()),
                Err(_) => Ok(s.into_pyobject(py)?.into_any()),
            },
            PgType::OID => match s.parse::<u32>() {
                Ok(n) => Ok(n.into_pyobject(py)?.into_any()),
                Err(_) => Ok(s.into_pyobject(py)?.into_any()),
            },
            PgType::FLOAT4 | PgType::FLOAT8 => match s.parse::<f64>() {
                Ok(f) => Ok(f.into_pyobject(py)?.into_any()),
                Err(_) => Ok(s.into_pyobject(py)?.into_any()),
            },
            PgType::NUMERIC => {
                let dec_cls = get_cached_decimal_cls(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import decimal.Decimal"))?;
                dec_cls.call1((s,))
            }
            PgType::UUID => {
                let uuid_cls = get_cached_uuid_cls(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import uuid.UUID"))?;
                uuid_cls.call1((s,))
            }
            PgType::BYTEA => match decode_pg_text_bytea(s) {
                Some(b) => Ok(PyBytes::new(py, &b).into_any()),
                None => Ok(PyBytes::new(py, s.as_bytes()).into_any()),
            },
            PgType::DATE => match parse_iso_date(s) {
                Some((y, m, d)) => Ok(PyDate::new(py, y, m, d)?.into_any()),
                None => load_temporal(),
            },
            PgType::TIME => match parse_iso_time(s) {
                Some((h, m, sec, us)) => Ok(PyTime::new(py, h, m, sec, us, None)?.into_any()),
                None => load_temporal(),
            },
            PgType::TIMESTAMP | PgType::TIMESTAMPTZ => match parse_iso_datetime(s) {
                Some(dt) => {
                    if *ty == PgType::TIMESTAMPTZ {
                        let off_us = i64::from(dt.offset_secs.unwrap_or(0)) * 1_000_000;
                        if let Some(us) = ymdhmsu_to_pg_micros(
                            dt.year,
                            dt.month,
                            dt.day,
                            dt.hour,
                            dt.minute,
                            dt.second,
                            dt.microsecond,
                            off_us,
                        ) && let Some((y, m, d, h, min, sec, micro)) = pg_micros_to_ymdhmsu(us)
                        {
                            let utc = get_cached_utc_tz(py)
                                .map_err(|_| PyRuntimeError::new_err("failed to get UTC tz"))?;
                            if use_tz {
                                let py_dt = PyDateTime::new(
                                    py, y, m, d, h, min, sec, micro, Some(utc),
                                )?;
                                if let Some(target_tz) = tz
                                    && !target_tz.is_none()
                                    && !target_tz.is(utc)
                                {
                                    return py_dt.call_method1("astimezone", (target_tz,));
                                }
                                return Ok(py_dt.into_any());
                            }
                            if let Some(target_tz) = tz
                                && !target_tz.is_none()
                                && !target_tz.is(utc)
                            {
                                let py_dt = PyDateTime::new(
                                    py, y, m, d, h, min, sec, micro, Some(utc),
                                )?;
                                let local = py_dt.call_method1("astimezone", (target_tz,))?;
                                let kwargs = PyDict::new(py);
                                kwargs.set_item("tzinfo", py.None())?;
                                return local.call_method("replace", (), Some(&kwargs));
                            }
                            return Ok(
                                PyDateTime::new(py, y, m, d, h, min, sec, micro, None)?.into_any(),
                            );
                        }
                        Ok(s.into_pyobject(py)?.into_any())
                    } else {
                        Ok(PyDateTime::new(
                            py,
                            dt.year,
                            dt.month,
                            dt.day,
                            dt.hour,
                            dt.minute,
                            dt.second,
                            dt.microsecond,
                            None,
                        )?
                        .into_any())
                    }
                }
                None => load_temporal(),
            },
            _ => {
                if let PgKind::Array(elem_ty) = ty.kind()
                    && matches!(
                        *ty,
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
                            | PgType::NUMERIC_ARRAY
                            | PgType::DATE_ARRAY
                            | PgType::TIME_ARRAY
                            | PgType::TIMESTAMP_ARRAY
                            | PgType::TIMESTAMPTZ_ARRAY
                            | PgType::OID_ARRAY
                            | PgType::BYTEA_ARRAY
                            | PgType::JSON_ARRAY
                            | PgType::JSONB_ARRAY
                    )
                    && let Some(node) = parse_pg_text_array(s)
                {
                    return decode_pg_text_array_node(py, &node, elem_ty, use_tz, tz, text_loader);
                }
                match text_loader {
                    Some(loader)
                        if !matches!(
                            *ty,
                            PgType::TEXT
                                | PgType::VARCHAR
                                | PgType::BPCHAR
                                | PgType::NAME
                                | PgType::UNKNOWN
                                | PgType::JSONB
                        ) =>
                    {
                        loader.call1((ty.oid(), s))
                    }
                    _ => Ok(s.into_pyobject(py)?.into_any()),
                }
            }
        }
    }

    fn decode_pg_text_rows<'py>(
        py: Python<'py>,
        msgs: Vec<SimpleQueryMessage>,
        col_meta: Arc<Vec<PgColDesc>>,
        col_types: Arc<Vec<PgType>>,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<(Bound<'py, PyList>, Option<Vec<PgColDesc>>, i64)> {
        let out_rows = PyList::empty(py);
        let mut command_affected: Option<i64> = None;
        let mut saw_row_desc = !col_meta.is_empty();
        let mut fallback_meta: Option<Vec<PgColDesc>> = None;

        for msg in msgs {
            match msg {
                SimpleQueryMessage::CommandComplete(n) => {
                    command_affected = Some(n as i64);
                }
                SimpleQueryMessage::RowDescription(cols) => {
                    saw_row_desc = true;
                    if col_meta.is_empty() {
                        fallback_meta = Some(
                            cols.iter()
                                .map(|c| (c.name().to_owned(), 25u32, None, None, None, None))
                                .collect(),
                        );
                    }
                }
                SimpleQueryMessage::Row(srow) => {
                    saw_row_desc = true;
                    let ncols = if !col_types.is_empty() {
                        col_types.len()
                    } else {
                        srow.columns().len()
                    };
                    let tup_ptr = unsafe { ffi::PyTuple_New(ncols as isize) };
                    if tup_ptr.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    let tup = unsafe { OwnedPyPtr::from_new(py, tup_ptr)? };
                    for idx in 0..ncols {
                        let py_val = if let Some(ty) = col_types.get(idx) {
                            decode_pg_text_cell(py, srow.get(idx), ty, use_tz, tz, text_loader)?
                        } else {
                            match srow.get(idx) {
                                None => py.None().into_bound(py),
                                Some(s) => s.into_pyobject(py)?.into_any(),
                            }
                        };
                        unsafe {
                            ffi::PyTuple_SET_ITEM(tup.as_ptr(), idx as isize, py_val.into_ptr());
                        }
                    }
                    unsafe {
                        if ffi::PyList_Append(out_rows.as_ptr(), tup.as_ptr()) != 0 {
                            return Err(PyErr::fetch(py));
                        }
                    }
                }
                _ => {}
            }
        }

        if !saw_row_desc {
            return Ok((PyList::empty(py), None, command_affected.unwrap_or(0)));
        }
        let rowcount = out_rows.len() as i64;
        let out_meta = if !col_meta.is_empty() {
            match Arc::try_unwrap(col_meta) {
                Ok(v) => v,
                Err(arc) => (*arc).clone(),
            }
        } else {
            fallback_meta.unwrap_or_default()
        };
        Ok((out_rows, Some(out_meta), rowcount))
    }

    enum PgExecErr {
        LockPoisoned,
        Closed,
        Forked { owner_pid: u32, current_pid: u32 },
        ParamCount(usize, usize),
        Pg(postgres::Error),
    }

    fn pg_exec_err_to_py(py: Python<'_>, err: PgExecErr) -> PyErr {
        match err {
            PgExecErr::LockPoisoned => PyRuntimeError::new_err("pg session lock poisoned"),
            PgExecErr::Closed => {
                pg_operational_err_to_py(py, "PostgreSQL session is closed".to_string())
            }
            PgExecErr::Forked {
                owner_pid,
                current_pid,
            } => pg_operational_err_to_py(
                py,
                format!(
                    "PostgreSQL session created in PID {owner_pid} cannot be used in forked child PID {current_pid}"
                ),
            ),
            PgExecErr::ParamCount(expected, got) => {
                PyValueError::new_err(format!("expected {expected} params, got {got}"))
            }
            PgExecErr::Pg(e) => pg_err_to_py(py, e),
        }
    }

    fn pg_wire_err_to_py_opt<T>(py: Python<'_>, err: PgWireQueryErr) -> PyResult<Option<T>> {
        match err {
            PgWireQueryErr::Pg(e) => Err(pg_exec_err_to_py(py, PgExecErr::Pg(e))),
            PgWireQueryErr::Fallback(_) => Ok(None),
        }
    }

    fn decode_pg_dbapi_rows<'py>(
        py: Python<'py>,
        session: &RustPgSession,
        pg_rows: &[PgRow],
        col_meta: Arc<Vec<PgColDesc>>,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
        text_loader: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<(Bound<'py, PyList>, Option<Vec<PgColDesc>>, i64)> {
        let text_cols: Vec<_> = pg_rows
            .first()
            .into_iter()
            .flat_map(|row| row.columns())
            .enumerate()
            .filter_map(|(idx, col)| {
                (!pg_type_has_native_binary_decoder(col.type_())).then_some(idx)
            })
            .collect();
        let text_rows = if text_cols.is_empty() {
            Vec::new()
        } else {
            py.detach(|| {
                let mut guard = session.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let PgSessionCore {
                    runtime,
                    client,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                runtime
                    .block_on(crate::pg_result_text::format_pg_result_columns(
                        client, pg_rows, &text_cols,
                    ))
                    .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))
            })
            .map_err(|e| pg_exec_err_to_py(py, e))?
            .filter(|rows| rows.len() == pg_rows.len())
            .ok_or_else(|| pg_data_error(py, "cannot format PostgreSQL result columns"))?
        };
        let col_count = col_meta.len();
        let list_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
        if list_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let out_rows = unsafe { OwnedPyPtr::from_new(py, list_ptr)? };
        for (row_idx, row) in pg_rows.iter().enumerate() {
            let tup_ptr = unsafe { ffi::PyTuple_New(col_count as isize) };
            if tup_ptr.is_null() {
                return Err(PyErr::fetch(py));
            }
            let tup = unsafe { OwnedPyPtr::from_new(py, tup_ptr)? };
            let mut text_idx = 0;
            for idx in 0..col_count {
                let py_val = if text_cols.get(text_idx) == Some(&idx) {
                    let value = text_rows[row_idx]
                        .try_get(text_idx)
                        .map_err(|e| pg_err_to_py(py, e))?;
                    text_idx += 1;
                    let ty = row.columns()[idx].type_();
                    decode_pg_text_cell(py, value, ty, use_tz, tz, text_loader)?
                } else {
                    decode_pg_dbapi_cell(py, row, idx, use_tz, tz, text_loader)?
                };
                unsafe {
                    ffi::PyTuple_SET_ITEM(tup.as_ptr(), idx as isize, py_val.into_ptr());
                }
            }
            unsafe {
                ffi::PyList_SET_ITEM(out_rows.as_ptr(), row_idx as isize, tup.into_raw());
            }
        }
        let bound = unsafe { Bound::from_owned_ptr(py, out_rows.into_raw()) };
        let rowcount = pg_rows.len() as i64;
        let out_meta = match Arc::try_unwrap(col_meta) {
            Ok(v) => v,
            Err(arc) => (*arc).clone(),
        };
        Ok((bound.cast_into::<PyList>()?, Some(out_meta), rowcount))
    }

    fn pg_operational_err_to_py(py: Python<'_>, msg: String) -> PyErr {
        if let Ok(psycopg_mod) = py.import("psycopg") {
            if let Ok(exc_cls) = psycopg_mod.getattr("OperationalError") {
                if let Ok(val) = exc_cls.call1((msg.clone(),)) {
                    return PyErr::from_value(val);
                }
            }
        }
        PyValueError::new_err(msg)
    }

    fn sql_returns_rows(kw: &str, sql: &str) -> bool {
        kw.eq_ignore_ascii_case("SELECT")
            || kw.eq_ignore_ascii_case("WITH")
            || kw.eq_ignore_ascii_case("VALUES")
            || kw.eq_ignore_ascii_case("TABLE")
            || kw.eq_ignore_ascii_case("SHOW")
            || kw.eq_ignore_ascii_case("EXPLAIN")
            || kw.eq_ignore_ascii_case("FETCH")
            || contains_ascii_ignore_case(sql, "RETURNING")
    }

    async fn run_dbapi_query_typed(
        client: &super::AsyncPgClient,
        pg_sql: &str,
        params: &[(PgUnnamedParam, PgType)],
    ) -> Result<(Vec<PgRow>, Option<u64>), postgres::Error> {
        let stream = client
            .query_typed_raw(
                pg_sql,
                params
                    .iter()
                    .map(|(p, t)| (p as &(dyn ToSql + Sync), t.clone())),
            )
            .await?;
        let mut stream = std::pin::pin!(stream);
        let mut rows = Vec::new();
        while let Some(row) = stream.try_next().await? {
            rows.push(row);
        }
        let affected = stream.rows_affected();
        Ok((rows, affected))
    }

    fn bind_pg_dbapi_param_unnamed(
        py: Python<'_>,
        obj: &Bound<'_, PyAny>,
        client_binding: bool,
    ) -> PyResult<(PgUnnamedParam, PgType)> {
        let oid_zero = pg_type_from_hint_oid(0);
        if obj.is_none() {
            return Ok((PgUnnamedParam::Null, oid_zero));
        }
        if obj.is_instance_of::<PyBool>() {
            let b: bool = obj.extract()?;
            return Ok((PgUnnamedParam::Bool(b), PgType::BOOL));
        }
        if obj.is_instance_of::<PyInt>() {
            let explicit = if client_binding {
                None
            } else {
                checked_pg_integer_type(obj)?
            };
            if explicit == Some(PgType::INT4) {
                return Ok((PgUnnamedParam::Int4(obj.extract()?), PgType::INT4));
            }
            if explicit == Some(PgType::INT8) {
                return Ok((PgUnnamedParam::Int8(obj.extract()?), PgType::INT8));
            }
            if explicit != Some(PgType::NUMERIC) && let Ok(n) = obj.extract::<i64>() {
                if !client_binding && let Ok(v) = i16::try_from(n) {
                    return Ok((PgUnnamedParam::Int2(v), PgType::INT2));
                }
                if let Ok(v) = i32::try_from(n) {
                    return Ok((PgUnnamedParam::Int4(v), PgType::INT4));
                }
                return Ok((PgUnnamedParam::Int8(n), PgType::INT8));
            }
            let s: String = obj.str()?.extract()?;
            let raw = encode_pg_numeric_vec(&s)
                .map_err(|_| PyValueError::new_err(format!("invalid numeric int: {s}")))?;
            return Ok((PgUnnamedParam::Numeric(raw), PgType::NUMERIC));
        }
        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            if client_binding && f.is_finite() {
                let s: String = obj.str()?.extract()?;
                let raw = encode_pg_numeric_vec(&s)
                    .map_err(|_| PyValueError::new_err(format!("invalid numeric float: {s}")))?;
                return Ok((PgUnnamedParam::Numeric(raw), PgType::NUMERIC));
            }
            return Ok((PgUnnamedParam::Float8(f), PgType::FLOAT8));
        }
        if let Ok(py_str) = obj.cast::<PyString>() {
            let s = py_str.to_str()?;
            ensure_pg_text_has_no_nul(py, s)?;
            return Ok((PgUnnamedParam::UntypedText(s.to_owned()), oid_zero));
        }
        if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok((PgUnnamedParam::Bytes(b), PgType::BYTEA));
        }
        if let Ok(dt) = obj.cast::<PyDateTime>() {
            let year = dt.get_year();
            let month = dt.get_month();
            let day = dt.get_day();
            let tzinfo = obj.getattr("tzinfo")?;
            let (aware, offset_us) = if tzinfo.is_none() {
                (false, 0i64)
            } else {
                let offset = obj.call_method0("utcoffset")?;
                if offset.is_none() {
                    (false, 0i64)
                } else if let Ok(td) = offset.cast::<PyDelta>() {
                    (
                        true,
                        (i64::from(td.get_days()) * 86_400 + i64::from(td.get_seconds()))
                            * 1_000_000
                            + i64::from(td.get_microseconds()),
                    )
                } else {
                    let days: i64 = offset.getattr("days")?.extract()?;
                    let secs: i64 = offset.getattr("seconds")?.extract()?;
                    let usecs: i64 = offset.getattr("microseconds")?.extract()?;
                    (true, ((days * 86_400) + secs) * 1_000_000 + usecs)
                }
            };
            let total_us = ymdhmsu_to_pg_micros(
                year,
                month,
                day,
                dt.get_hour(),
                dt.get_minute(),
                dt.get_second(),
                dt.get_microsecond(),
                offset_us,
            )
            .ok_or_else(|| PyValueError::new_err("timestamp out of range"))?;
            let ty = if aware {
                PgType::TIMESTAMPTZ
            } else {
                PgType::TIMESTAMP
            };
            return Ok((PgUnnamedParam::Timestamp(total_us), ty));
        }
        if let Ok(d) = obj.cast::<PyDate>() {
            let year = d.get_year();
            let month = d.get_month();
            let day = d.get_day();
            if !is_valid_ymd(year, month, day) {
                return Err(PyValueError::new_err("invalid date"));
            }
            let pg_days = i32::try_from(days_from_civil(year, month, day) - PG_EPOCH_UNIX_DAYS)
                .map_err(|_| PyValueError::new_err("date out of range"))?;
            return Ok((PgUnnamedParam::Date(pg_days), PgType::DATE));
        }
        if let Ok(t) = obj.cast::<PyTime>() {
            let h = i64::from(t.get_hour());
            let m = i64::from(t.get_minute());
            let s = i64::from(t.get_second());
            let us = i64::from(t.get_microsecond());
            let total_us = ((h * 3600) + (m * 60) + s) * 1_000_000 + us;
            let tzinfo = obj.getattr("tzinfo")?;
            if !tzinfo.is_none() {
                let offset = obj.call_method0("utcoffset")?;
                if !offset.is_none() {
                    let offset_secs = if let Ok(td) = offset.cast::<PyDelta>() {
                        td.get_days() * 86_400 + td.get_seconds()
                    } else {
                        let days: i32 = offset.getattr("days")?.extract()?;
                        let secs: i32 = offset.getattr("seconds")?.extract()?;
                        days * 86_400 + secs
                    };
                    return Ok((PgUnnamedParam::Timetz(total_us, -offset_secs), PgType::TIMETZ));
                }
            }
            return Ok((PgUnnamedParam::Time(total_us), PgType::TIME));
        }
        if let Ok(td) = obj.cast::<PyDelta>() {
            let days = td.get_days();
            let secs = i64::from(td.get_seconds());
            let us = i64::from(td.get_microseconds());
            return Ok((
                PgUnnamedParam::Interval(secs * 1_000_000 + us, days, 0),
                PgType::INTERVAL,
            ));
        }
        if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            let arr_oid = infer_pg_param_oid_py(obj, false)?;
            if arr_oid != 0
                && let Some(arr_ty) = PgType::from_oid(arr_oid)
                && let PgKind::Array(elem_ty) = arr_ty.kind()
            {
                if let Some(text) = pg_integer_array_text(obj, elem_ty)? {
                    return Ok((PgUnnamedParam::UntypedText(text), arr_ty));
                }
                let seq = obj.cast::<PySequence>()?;
                let len = seq.len()?;
                let mut elems: Vec<Option<Vec<u8>>> = Vec::with_capacity(len);
                for i in 0..len {
                    let it = seq.get_item(i)?;
                    if it.is_none() {
                        elems.push(None);
                    } else {
                        let bound_el = bind_pg_dbapi_param(py, &it, elem_ty)?;
                        let mut buf = BytesMut::new();
                        match bound_el
                            .to_sql(elem_ty, &mut buf)
                            .map_err(|e| PyValueError::new_err(e.to_string()))?
                        {
                            IsNull::Yes => elems.push(None),
                            IsNull::No => elems.push(Some(buf.to_vec())),
                        }
                    }
                }
                let dim_len = elems.len();
                return Ok((
                    PgUnnamedParam::Array {
                        elem_oid: elem_ty.oid(),
                        dims: if dim_len == 0 {
                            Vec::new()
                        } else {
                            vec![dim_len]
                        },
                        elems,
                    },
                    arr_ty,
                ));
            }
            let mut literal = String::new();
            format_pg_array_text_literal_py(py, obj, &mut literal)?;
            return Ok((PgUnnamedParam::UntypedText(literal), oid_zero));
        }
        if obj.is_instance_of::<PyDict>() {
            let dict = obj.cast::<PyDict>()?;
            let mut entries = Vec::with_capacity(dict.len());
            for (k, v) in dict.iter() {
                let ks: String = k.str()?.extract()?;
                let vs: Option<String> = if v.is_none() {
                    None
                } else {
                    Some(v.str()?.extract()?)
                };
                entries.push((ks, vs));
            }
            return Ok((
                PgUnnamedParam::UntypedText(format_pg_hstore_text(&entries)),
                oid_zero,
            ));
        }
        let type_name = obj.get_type().name()?;
        let type_name_str = type_name.to_str()?;
        if matches!(
            type_name_str,
            "Range" | "NumericRange" | "DateRange" | "DateTimeRange" | "DateTimeTZRange"
        ) {
            if let Ok(WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            }) = extract_wire_param_item(py, obj, false)
                && let Ok(lit) = format_pg_range_text_wire(
                    empty,
                    lower_inc,
                    upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )
            {
                return Ok((PgUnnamedParam::UntypedText(lit), oid_zero));
            }
        }
        if type_name_str == "Jsonb" || type_name_str == "Json" {
            let inner_obj = obj.getattr("obj")?;
            let dumps = obj.getattr("dumps")?;
            let json_str: String = if !dumps.is_none() {
                dumps.call1((inner_obj,))?.extract()?
            } else {
                let json_dumps = get_cached_json_dumps(py)
                    .map_err(|_| PyRuntimeError::new_err("failed to import json.dumps"))?;
                json_dumps.call1((inner_obj,))?.extract()?
            };
            return if type_name_str == "Jsonb" {
                Ok((PgUnnamedParam::Jsonb(json_str), PgType::JSONB))
            } else {
                Ok((PgUnnamedParam::Json(json_str), PgType::JSON))
            };
        }
        if type_name_str == "memoryview" {
            let b: Vec<u8> = obj.call_method0("tobytes")?.extract()?;
            return Ok((PgUnnamedParam::Bytes(b), PgType::BYTEA));
        }
        if matches!(
            type_name_str,
            "Range" | "NumericRange" | "DateRange" | "DateTimeRange" | "DateTimeTZRange"
        ) {
            if let Ok(WireParam::Range {
                empty,
                lower_inc,
                upper_inc,
                lower,
                upper,
            }) = extract_wire_param_item(py, obj, false)
                && let Ok(lit) = format_pg_range_text_wire(
                    empty,
                    lower_inc,
                    upper_inc,
                    lower.as_deref(),
                    upper.as_deref(),
                )
            {
                return Ok((PgUnnamedParam::UntypedText(lit), oid_zero));
            }
        }
        if type_name_str == "Binary" {
            let inner = obj.getattr("obj")?;
            if inner.is_instance_of::<PyBytes>() || inner.is_instance_of::<PyByteArray>() {
                let b: Vec<u8> = inner.extract()?;
                return Ok((PgUnnamedParam::Bytes(b), PgType::BYTEA));
            }
            let inner_name = inner.get_type().name()?;
            if inner_name == "memoryview" {
                let b: Vec<u8> = inner.call_method0("tobytes")?.extract()?;
                return Ok((PgUnnamedParam::Bytes(b), PgType::BYTEA));
            }
        }
        if type_name_str == "Decimal" {
            let s: String = obj.str()?.extract()?;
            let value = match encode_pg_numeric_vec(&s) {
                Ok(bytes) => PgUnnamedParam::Numeric(bytes),
                Err(_) => PgUnnamedParam::UntypedText(s),
            };
            return Ok((value, PgType::NUMERIC));
        }
        if type_name_str == "UUID" {
            let raw: Vec<u8> = obj.getattr("bytes")?.extract()?;
            let arr: [u8; 16] = raw
                .try_into()
                .map_err(|_| PyValueError::new_err("invalid uuid"))?;
            return Ok((PgUnnamedParam::Uuid(arr), PgType::UUID));
        }
        let s: String = obj.str()?.extract()?;
        Ok((PgUnnamedParam::UntypedText(s), oid_zero))
    }

    #[cfg(feature = "python")]
    fn refresh_pg_timezone(
        tz_is_utc: &AtomicBool,
        runtime: &super::TokioRuntime,
        client: &super::AsyncPgClient,
        timezone_name: &mut String,
    ) {
        if let Ok(tz_row) = runtime.block_on(client.query_typed_one("SHOW TimeZone", &[])) {
            let tz_s: String = tz_row.get(0);
            tz_is_utc.store(tz_s == "UTC", Ordering::Relaxed);
            *timezone_name = tz_s;
        }
    }

    static NEXT_PG_SESSION_ID: AtomicU64 = AtomicU64::new(1);

    const PG_FLUSH_SAFE_TABLES_SQL: &str = "SELECT \
        c.relname::text, \
        (\
            c.relkind = 'r' \
            AND NOT c.relrowsecurity \
            AND NOT c.relforcerowsecurity \
            AND NOT EXISTS (\
                SELECT 1 FROM pg_catalog.pg_trigger t \
                WHERE t.tgrelid = c.oid \
                  AND NOT t.tgisinternal \
                  AND (t.tgtype & 40) <> 0\
            ) \
            AND NOT EXISTS (\
                SELECT 1 FROM pg_catalog.pg_rewrite r \
                WHERE r.ev_class = c.oid\
            ) \
            AND NOT EXISTS (\
                SELECT 1 FROM pg_catalog.pg_inherits i \
                WHERE i.inhrelid = c.oid OR i.inhparent = c.oid\
            ) \
            AND NOT EXISTS (\
                SELECT 1 FROM pg_catalog.pg_constraint fk \
                WHERE fk.confrelid = c.oid \
                  AND fk.contype = 'f' \
                  AND (NOT fk.condeferrable OR fk.confdeltype <> 'a')\
            ) \
            AND NOT EXISTS (\
                SELECT 1 FROM pg_catalog.pg_event_trigger et \
                WHERE et.evtenabled <> 'D'\
            )\
        ) AS is_safe \
        FROM pg_catalog.pg_class c \
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
        WHERE c.relkind IN ('r', 'p', 'f') \
          AND n.nspname NOT IN ('pg_catalog', 'pg_toast') \
          AND pg_catalog.pg_table_is_visible(c.oid)";

    const PG_FLUSH_FK_EDGES_SQL: &str = "SELECT \
        ref_c.relname::text, \
        CASE \
            WHEN pg_catalog.pg_table_is_visible(src_c.oid) THEN src_c.relname::text \
            ELSE '' \
        END \
        FROM pg_catalog.pg_constraint fk \
        JOIN pg_catalog.pg_class ref_c ON ref_c.oid = fk.confrelid \
        JOIN pg_catalog.pg_class src_c ON src_c.oid = fk.conrelid \
        WHERE fk.contype = 'f' \
          AND pg_catalog.pg_table_is_visible(ref_c.oid)";

    const PG_FLUSH_TABLE_SEQUENCES_SQL: &str = "SELECT DISTINCT \
        c.relname::text, \
        sn.nspname::text, \
        sc.relname::text, \
        sq.seqstart, \
        sc.oid \
        FROM pg_catalog.pg_class c \
        JOIN pg_catalog.pg_depend d \
          ON d.refobjid = c.oid \
         AND d.refclassid = 'pg_catalog.pg_class'::regclass \
         AND d.classid = 'pg_catalog.pg_class'::regclass \
         AND d.deptype IN ('a', 'i') \
        JOIN pg_catalog.pg_class sc \
          ON sc.oid = d.objid \
         AND sc.relkind = 'S' \
        JOIN pg_catalog.pg_namespace sn \
          ON sn.oid = sc.relnamespace \
        JOIN pg_catalog.pg_sequence sq \
          ON sq.seqrelid = sc.oid \
        WHERE c.relkind IN ('r', 'p', 'f') \
          AND pg_catalog.pg_table_is_visible(c.oid)";

    const PG_FLUSH_ADVANCED_SEQS_PG18_SQL: &str = "SELECT sq.seqrelid \
        FROM pg_catalog.pg_sequence sq \
        CROSS JOIN LATERAL pg_catalog.pg_get_sequence_data(sq.seqrelid) sd \
        WHERE sq.seqrelid = ANY($1::oid[]) \
          AND (sd.is_called IS DISTINCT FROM false OR sd.last_value IS DISTINCT FROM sq.seqstart)";

    const PG_INTROSPECT_CONSTRAINTS_SQL: &str = "SELECT \
        c.conname::text, \
        array(\
            SELECT ca.attname::text \
            FROM unnest(c.conkey) WITH ORDINALITY cols(colid, arridx) \
            JOIN pg_attribute AS ca ON cols.colid = ca.attnum \
            WHERE ca.attrelid = c.conrelid \
            ORDER BY cols.arridx\
        ), \
        c.contype::text, \
        (SELECT fkc.relname::text || '.' || fka.attname::text \
        FROM pg_attribute AS fka \
        JOIN pg_class AS fkc ON fka.attrelid = fkc.oid \
        WHERE fka.attrelid = c.confrelid AND fka.attnum = c.confkey[1]), \
        cl.reloptions \
        FROM pg_constraint AS c \
        JOIN pg_class AS cl ON c.conrelid = cl.oid \
        WHERE cl.relname = $1 AND pg_catalog.pg_table_is_visible(cl.oid)";

    const PG_INTROSPECT_INDEXES_SQL: &str = "SELECT \
        indexname::text, \
        array_agg(attname::text ORDER BY arridx), \
        indisunique, \
        indisprimary, \
        array_agg(ordering ORDER BY arridx), \
        amname::text, \
        exprdef, \
        s2.attoptions \
        FROM (\
            SELECT \
                c2.relname as indexname, idx.*, attr.attname, am.amname, \
                CASE \
                    WHEN idx.indexprs IS NOT NULL THEN \
                        pg_get_indexdef(idx.indexrelid) \
                END AS exprdef, \
                CASE am.amname \
                    WHEN $1 THEN \
                        CASE (option & 1) \
                            WHEN 1 THEN 'DESC' ELSE 'ASC' \
                        END \
                END as ordering, \
                c2.reloptions as attoptions \
            FROM (\
                SELECT * \
                FROM \
                    pg_index i, \
                    unnest(i.indkey, i.indoption) \
                        WITH ORDINALITY koi(key, option, arridx)\
            ) idx \
            LEFT JOIN pg_class c ON idx.indrelid = c.oid \
            LEFT JOIN pg_class c2 ON idx.indexrelid = c2.oid \
            LEFT JOIN pg_am am ON c2.relam = am.oid \
            LEFT JOIN \
                pg_attribute attr ON attr.attrelid = c.oid AND attr.attnum = idx.key \
            WHERE c.relname = $2 AND pg_catalog.pg_table_is_visible(c.oid)\
        ) s2 \
        GROUP BY indexname, indisunique, indisprimary, amname, exprdef, attoptions";

    const PG_INTROSPECT_TABLE_LIST_SQL: &str = "SELECT \
        c.relname::text, \
        CASE \
            WHEN c.relispartition THEN 'p' \
            WHEN c.relkind IN ('m', 'v') THEN 'v' \
            ELSE 't' \
        END, \
        obj_description(c.oid, 'pg_class') \
        FROM pg_catalog.pg_class c \
        LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace \
        WHERE c.relkind IN ('f', 'm', 'p', 'r', 'v') \
          AND n.nspname NOT IN ('pg_catalog', 'pg_toast') \
          AND pg_catalog.pg_table_is_visible(c.oid)";

    fn opt_str_slice_to_py_list<'py>(
        py: Python<'py>,
        vals: &[Option<String>],
    ) -> PyResult<Bound<'py, PyList>> {
        let out = PyList::empty(py);
        for item in vals {
            match item {
                Some(s) => out.append(s.as_str())?,
                None => out.append(py.None())?,
            }
        }
        Ok(out)
    }

    type PgOwnedSequenceMeta = (String, String, String, i64, u32);
    type PgSeqCheckSpec = (String, String, i64, u32);
    type PgFlushMetadata = (Vec<String>, Vec<(String, String)>, Vec<PgOwnedSequenceMeta>);

    #[inline]
    fn record_pg_query_err(
        e: tokio_postgres::Error,
        in_tx: &mut bool,
        tx_aborted: &mut bool,
        io_errored: &mut bool,
    ) -> PgExecErr {
        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
        PgExecErr::Pg(e)
    }

    #[pyclass]
    pub struct RustPgSession {
        session_id: u64,
        owner_pid: u32,
        inner: Mutex<PgSessionCore>,
        tz_is_utc: AtomicBool,
        ddl_epoch: AtomicU64,
    }

    impl RustPgSession {
        fn record_transaction_end(&self, core: &mut PgSessionCore, rollback: bool, chain: bool) {
            core.in_tx = chain;
            core.tx_aborted = false;
            core.known_savepoints.clear();
            core.savepoints_tracked = true;
            core.open_cursors.retain(|_, entry| entry.with_hold);
            if core.ddl_changed_in_tx {
                core.ddl_changed_in_tx = false;
                if rollback {
                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                }
            }
        }

        fn finish_transaction(
            &self,
            core: &mut PgSessionCore,
            rollback: bool,
            chain: bool,
            result: Result<(), postgres::Error>,
        ) -> Result<(), PgExecErr> {
            let rolled_back = rollback || core.tx_aborted || result.is_err();
            self.record_transaction_end(core, rolled_back, chain && result.is_ok());
            if result.as_ref().is_err_and(is_pg_fatal_or_transport_err) {
                core.io_errored = true;
            } else if std::mem::take(&mut core.tz_changed_in_tx)
                && let Some(client) = core.client.as_ref()
            {
                refresh_pg_timezone(&self.tz_is_utc, &core.runtime, client, &mut core.timezone_name);
            }
            result.map_err(PgExecErr::Pg)
        }

        #[inline]
        fn discard_if_forked(&self) -> bool {
            if std::process::id() != self.owner_pid {
                if let Ok(mut guard) = self.inner.lock() {
                    guard.discard_inherited_after_fork();
                }
                true
            } else {
                false
            }
        }

        #[inline]
        fn ensure_owner_pid(&self) -> Result<(), PgExecErr> {
            let pid = std::process::id();
            if pid != self.owner_pid {
                if let Ok(mut guard) = self.inner.lock() {
                    guard.discard_inherited_after_fork();
                }
                return Err(PgExecErr::Forked {
                    owner_pid: self.owner_pid,
                    current_pid: pid,
                });
            }
            Ok(())
        }

        fn run_flush_state_check(
            &self,
            tables: &[String],
            sequences: &[PgSeqCheckSpec],
        ) -> Result<(Vec<bool>, Vec<bool>), PgExecErr> {
            if tables.is_empty() && sequences.is_empty() {
                return Ok((Vec::new(), Vec::new()));
            }
            let table_chunks = build_pg_nonempty_chunk_sqls(tables);
            let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
            let use_prepared = guard.can_use_prepared_cache();
            let use_pg18_seq_data = guard.server_version >= 180000;
            let needs_begin = !guard.autocommit && !guard.in_tx;
            let ctrl = build_pg_control_batch(
                needs_begin,
                &guard.begin_sql,
                &guard.pending_savepoint_ops,
            );
            guard.pending_savepoint_ops.clear();
            let PgSessionCore {
                runtime,
                client,
                stmts,
                in_tx,
                tx_aborted,
                io_errored,
                ..
            } = &mut *guard;
            let client = client.as_ref().ok_or(PgExecErr::Closed)?;

            let seq_direct_chunks: Vec<(String, usize)> = if !sequences.is_empty() && !use_pg18_seq_data
            {
                build_pg_advanced_seq_direct_chunk_sqls(sequences)
            } else {
                Vec::new()
            };
            let seq_oids: Vec<u32> = if !sequences.is_empty() && use_pg18_seq_data {
                sequences.iter().map(|(_, _, _, oid)| *oid).collect()
            } else {
                Vec::new()
            };
            let need_pg18_seq_query = !seq_oids.is_empty();
            let oid_array_param_oids: [u32; 1] = [PgType::OID_ARRAY.oid()];

            let all_bool_chunks: Vec<(&str, usize)> = table_chunks
                .iter()
                .map(|(s, n)| (s.as_str(), *n))
                .chain(seq_direct_chunks.iter().map(|(s, n)| (s.as_str(), *n)))
                .collect();

            if use_prepared {
                let mut bool_stmts: Vec<Option<tokio_postgres::Statement>> = all_bool_chunks
                    .iter()
                    .map(|(sql, _)| {
                        stmts
                            .get_mut(sql, PgSqlMode::Native, &[])
                            .map(|e| e.stmt.clone())
                    })
                    .collect();
                let mut pg18_seq_stmt = if need_pg18_seq_query {
                    stmts
                        .get_mut(
                            PG_FLUSH_ADVANCED_SEQS_PG18_SQL,
                            PgSqlMode::Native,
                            &oid_array_param_oids,
                        )
                        .map(|e| e.stmt.clone())
                } else {
                    None
                };

                let missing_bool_indices: Vec<usize> = bool_stmts
                    .iter()
                    .enumerate()
                    .filter_map(|(i, s)| if s.is_none() { Some(i) } else { None })
                    .collect();
                let missing_pg18_seq = need_pg18_seq_query && pg18_seq_stmt.is_none();

                let mut pending_ctrl = ctrl;
                if !missing_bool_indices.is_empty() || missing_pg18_seq {
                    let needed = missing_bool_indices.len() + usize::from(missing_pg18_seq);
                    if stmts.len() + needed > stmts.max_entries() {
                        let evicted = stmts.evict_to(stmts.max_entries().saturating_sub(needed));
                        drop(evicted);
                    }
                    if let Some(ctrl_sql) = pending_ctrl.take() {
                        match runtime.block_on(client.batch_execute(&ctrl_sql)) {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                    }
                    let bool_prep_futs: Vec<_> = missing_bool_indices
                        .iter()
                        .map(|&idx| client.prepare(all_bool_chunks[idx].0))
                        .collect();
                    let (bool_prep_res, seq_prep_res) = if missing_pg18_seq {
                        let (br, sr) = runtime.block_on(pipeline_ordered(
                            pipeline_all(bool_prep_futs),
                            client.prepare_typed(
                                PG_FLUSH_ADVANCED_SEQS_PG18_SQL,
                                &[PgType::OID_ARRAY],
                            ),
                        ));
                        (br, Some(sr))
                    } else {
                        (runtime.block_on(pipeline_all(bool_prep_futs)), None)
                    };
                    for (&idx, res) in missing_bool_indices.iter().zip(bool_prep_res.into_iter()) {
                        let st = res
                            .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                        stmts.insert(
                            all_bool_chunks[idx].0,
                            PgSqlMode::Native,
                            &[],
                            st.clone(),
                            0,
                        );
                        bool_stmts[idx] = Some(st);
                    }
                    if let Some(sr) = seq_prep_res {
                        let st = sr
                            .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                        stmts.insert(
                            PG_FLUSH_ADVANCED_SEQS_PG18_SQL,
                            PgSqlMode::Native,
                            &oid_array_param_oids,
                            st.clone(),
                            1,
                        );
                        pg18_seq_stmt = Some(st);
                    }
                }

                let resolved_bool_stmts: Vec<tokio_postgres::Statement> = bool_stmts
                    .into_iter()
                    .map(|s| s.expect("prepared bool chunk"))
                    .collect();

                let (bool_results, pg18_seq_res) = match (pending_ctrl, pg18_seq_stmt.as_ref()) {
                    (Some(ctrl_sql), Some(seq_st)) => {
                        let bool_futs: Vec<_> = resolved_bool_stmts
                            .iter()
                            .map(|st| client.query_one(st, &[]))
                            .collect();
                        let (b_res, (br, sr)) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            pipeline_ordered(
                                pipeline_all(bool_futs),
                                client.query(seq_st, &[&seq_oids]),
                            ),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        (br, Some(sr))
                    }
                    (Some(ctrl_sql), None) => {
                        let bool_futs: Vec<_> = resolved_bool_stmts
                            .iter()
                            .map(|st| client.query_one(st, &[]))
                            .collect();
                        let (b_res, br) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            pipeline_all(bool_futs),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        (br, None)
                    }
                    (None, Some(seq_st)) => {
                        let bool_futs: Vec<_> = resolved_bool_stmts
                            .iter()
                            .map(|st| client.query_one(st, &[]))
                            .collect();
                        let (br, sr) = runtime.block_on(pipeline_ordered(
                            pipeline_all(bool_futs),
                            client.query(seq_st, &[&seq_oids]),
                        ));
                        (br, Some(sr))
                    }
                    (None, None) => {
                        let bool_futs: Vec<_> = resolved_bool_stmts
                            .iter()
                            .map(|st| client.query_one(st, &[]))
                            .collect();
                        (runtime.block_on(pipeline_all(bool_futs)), None)
                    }
                };

                let mut table_flags = Vec::with_capacity(tables.len());
                let mut seq_direct_flags = Vec::with_capacity(if !use_pg18_seq_data {
                    sequences.len()
                } else {
                    0
                });
                let table_chunk_count = table_chunks.len();
                for (chunk_idx, (res, &(_, count))) in
                    bool_results.into_iter().zip(all_bool_chunks.iter()).enumerate()
                {
                    let row =
                        res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let target = if chunk_idx < table_chunk_count {
                        &mut table_flags
                    } else {
                        &mut seq_direct_flags
                    };
                    for col_idx in 0..count {
                        target.push(row.get::<usize, bool>(col_idx));
                    }
                }
                let seq_flags = if let Some(sr) = pg18_seq_res {
                    let rows =
                        sr.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let adv_oids: HashSet<u32> =
                        rows.iter().map(|r| r.get::<usize, u32>(0)).collect();
                    sequences
                        .iter()
                        .map(|(_, _, _, oid)| adv_oids.contains(oid))
                        .collect()
                } else {
                    seq_direct_flags
                };
                return Ok((table_flags, seq_flags));
            }

            let (bool_results, pg18_seq_res) = match (ctrl, need_pg18_seq_query) {
                (Some(ctrl_sql), true) => {
                    let bool_futs: Vec<_> = all_bool_chunks
                        .iter()
                        .map(|(sql, _)| client.query_typed_one(*sql, &[]))
                        .collect();
                    let (b_res, (br, sr)) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        pipeline_ordered(
                            pipeline_all(bool_futs),
                            client.query_typed(
                                PG_FLUSH_ADVANCED_SEQS_PG18_SQL,
                                &[(&seq_oids, PgType::OID_ARRAY)],
                            ),
                        ),
                    ));
                    match b_res {
                        Ok(()) => {
                            if needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    }
                    (br, Some(sr))
                }
                (Some(ctrl_sql), false) => {
                    let bool_futs: Vec<_> = all_bool_chunks
                        .iter()
                        .map(|(sql, _)| client.query_typed_one(*sql, &[]))
                        .collect();
                    let (b_res, br) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        pipeline_all(bool_futs),
                    ));
                    match b_res {
                        Ok(()) => {
                            if needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    }
                    (br, None)
                }
                (None, true) => {
                    let bool_futs: Vec<_> = all_bool_chunks
                        .iter()
                        .map(|(sql, _)| client.query_typed_one(*sql, &[]))
                        .collect();
                    let (br, sr) = runtime.block_on(pipeline_ordered(
                        pipeline_all(bool_futs),
                        client.query_typed(
                            PG_FLUSH_ADVANCED_SEQS_PG18_SQL,
                            &[(&seq_oids, PgType::OID_ARRAY)],
                        ),
                    ));
                    (br, Some(sr))
                }
                (None, false) => {
                    let bool_futs: Vec<_> = all_bool_chunks
                        .iter()
                        .map(|(sql, _)| client.query_typed_one(*sql, &[]))
                        .collect();
                    (runtime.block_on(pipeline_all(bool_futs)), None)
                }
            };

            let mut table_flags = Vec::with_capacity(tables.len());
            let mut seq_direct_flags = Vec::with_capacity(if !use_pg18_seq_data {
                sequences.len()
            } else {
                0
            });
            let table_chunk_count = table_chunks.len();
            for (chunk_idx, (res, &(_, count))) in
                bool_results.into_iter().zip(all_bool_chunks.iter()).enumerate()
            {
                let row = res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                let target = if chunk_idx < table_chunk_count {
                    &mut table_flags
                } else {
                    &mut seq_direct_flags
                };
                for col_idx in 0..count {
                    target.push(row.get::<usize, bool>(col_idx));
                }
            }
            let seq_flags = if let Some(sr) = pg18_seq_res {
                let rows =
                    sr.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                let adv_oids: HashSet<u32> =
                    rows.iter().map(|r| r.get::<usize, u32>(0)).collect();
                sequences
                    .iter()
                    .map(|(_, _, _, oid)| adv_oids.contains(oid))
                    .collect()
            } else {
                seq_direct_flags
            };
            Ok((table_flags, seq_flags))
        }
    }

    #[pymethods]
    impl RustPgSession {
        #[new]
        #[pyo3(signature = (dsn, isolation_level=None, prepare_threshold=Some(0), max_prepared_statements=None))]
        fn new(
            py: Python<'_>,
            dsn: &str,
            isolation_level: Option<String>,
            prepare_threshold: Option<i64>,
            max_prepared_statements: Option<i64>,
        ) -> PyResult<Self> {
            let prep_thresh =
                parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
            let max_stmts = parse_max_prepared_statements(max_prepared_statements)
                .map_err(PyValueError::new_err)?;
            let core = py
                .detach(|| PgSessionCore::connect(dsn, isolation_level, prep_thresh, max_stmts))
                .map_err(|e| match e {
                    PgCoreConnectErr::Runtime(msg) => PyRuntimeError::new_err(msg),
                    PgCoreConnectErr::Tls(msg) => pg_operational_err_to_py(py, msg),
                    PgCoreConnectErr::Pg(err) => pg_err_to_py(py, err),
                })?;
            let tz_is_utc = AtomicBool::new(core.timezone_name == "UTC");
            Ok(Self {
                session_id: NEXT_PG_SESSION_ID.fetch_add(1, Ordering::Relaxed),
                owner_pid: std::process::id(),
                inner: Mutex::new(core),
                tz_is_utc,
                ddl_epoch: AtomicU64::new(0),
            })
        }

        #[getter]
        fn session_id(&self) -> u64 {
            self.session_id
        }

        #[getter]
        fn ddl_epoch(&self) -> u64 {
            self.ddl_epoch.load(Ordering::Relaxed)
        }

        #[getter]
        fn cached_stmt_count(&self) -> PyResult<usize> {
            if self.discard_if_forked() {
                return Ok(0);
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.stmts.len())
        }

        fn prepared_statement_count(&self) -> PyResult<usize> {
            self.cached_stmt_count()
        }

        #[getter]
        fn max_prepared_statements(&self) -> PyResult<usize> {
            if self.discard_if_forked() {
                return Ok(0);
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.stmts.max_entries())
        }

        fn set_max_prepared_statements(&self, py: Python<'_>, max_stmts: i64) -> PyResult<()> {
            let cap =
                parse_max_prepared_statements(Some(max_stmts)).map_err(PyValueError::new_err)?;
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let evicted = guard.stmts.set_max_entries(cap);
                let had_evictions = !evicted.is_empty();
                drop(evicted);
                if had_evictions
                    && !guard.io_errored
                    && !guard.tx_aborted
                    && let Some(client) = guard.client.as_ref()
                    && !client.is_closed()
                {
                    let _ = guard.runtime.block_on(client.check_connection());
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[getter]
        fn owner_pid(&self) -> u32 {
            self.owner_pid
        }

        fn discard_after_fork(&self) {
            let _ = self.discard_if_forked();
        }

        #[getter]
        fn autocommit(&self) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(false);
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.autocommit)
        }

        #[setter]
        fn set_autocommit(&self, py: Python<'_>, val: bool) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let needs_flush = {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if guard.in_tx && !guard.pending_savepoint_ops.is_empty() {
                    true
                } else {
                    if val && !guard.in_tx {
                        guard.pending_savepoint_ops.clear();
                        guard.known_savepoints.clear();
                        guard.savepoints_tracked = true;
                        guard.tx_aborted = false;
                    }
                    guard.autocommit = val;
                    false
                }
            };
            if needs_flush {
                self.flush_pending_control(py)?;
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                guard.autocommit = val;
            }
            Ok(())
        }

        #[getter]
        fn in_transaction(&self) -> PyResult<bool> {
            self.transaction_state().map(|(in_tx, _)| in_tx)
        }

        #[getter]
        fn transaction_state(&self) -> PyResult<(bool, bool)> {
            if self.discard_if_forked() {
                return Ok((false, false));
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok((guard.in_tx, guard.tx_aborted))
        }

        #[getter]
        fn pending_savepoint_count(&self) -> PyResult<usize> {
            if self.discard_if_forked() {
                return Ok(0);
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.pending_savepoint_ops.len())
        }

        #[getter]
        fn server_version(&self) -> PyResult<i32> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.server_version)
        }

        #[getter]
        fn tz_is_utc(&self) -> bool {
            self.tz_is_utc.load(Ordering::Relaxed)
        }

        fn parameter_status(&self, name: &str) -> PyResult<Option<String>> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            if name.eq_ignore_ascii_case("TimeZone") {
                Ok(Some(guard.timezone_name.clone()))
            } else if name.eq_ignore_ascii_case("client_encoding") {
                Ok(Some("UTF8".to_string()))
            } else {
                Ok(None)
            }
        }

        fn is_closed(&self) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(true);
            }
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.io_errored
                || guard.conn_handle.as_ref().is_some_and(|h| h.is_finished())
                || match guard.client.as_ref() {
                    None => true,
                    Some(c) => c.is_closed(),
                })
        }

        fn reset_for_pool(&self, py: Python<'_>) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(false);
            }
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if guard.io_errored
                    || guard.conn_handle.as_ref().is_some_and(|h| h.is_finished())
                    || guard.client.as_ref().is_none_or(|c| c.is_closed())
                {
                    return Ok(false);
                }
                let has_open_cursors = !guard.open_cursors.is_empty();
                let needs_rollback = guard.in_tx || guard.tx_aborted;
                let has_pending = !guard.pending_savepoint_ops.is_empty();
                guard.pending_savepoint_ops.clear();
                guard.known_savepoints.clear();
                guard.savepoints_tracked = true;
                if needs_rollback || has_open_cursors {
                    let cleanup_sql = match (needs_rollback, has_open_cursors) {
                        (true, true) => "ROLLBACK; CLOSE ALL",
                        (true, false) => "ROLLBACK",
                        (false, true) => "CLOSE ALL",
                        (false, false) => "",
                    };
                    let res = if let Some(client) = guard.client.as_ref() {
                        guard.runtime.block_on(client.batch_execute(cleanup_sql))
                    } else {
                        return Ok(false);
                    };
                    if let Err(e) = res {
                        if is_pg_fatal_or_transport_err(&e) {
                            guard.io_errored = true;
                        }
                        guard.in_tx = false;
                        guard.tx_aborted = false;
                        guard.open_cursors.clear();
                        return Ok(false);
                    }
                    guard.in_tx = false;
                    guard.tx_aborted = false;
                    guard.open_cursors.clear();
                    if guard.ddl_changed_in_tx {
                        guard.ddl_changed_in_tx = false;
                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                    }
                    if guard.tz_changed_in_tx {
                        guard.tz_changed_in_tx = false;
                        let PgSessionCore {
                            runtime,
                            client,
                            timezone_name,
                            ..
                        } = &mut *guard;
                        if let Some(client) = client.as_ref() {
                            refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                        }
                    }
                } else if has_pending {
                    guard.tx_aborted = false;
                }
                guard.autocommit = true;
                Ok(true)
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn close(&self, py: Python<'_>) -> PyResult<()> {
            if self.discard_if_forked() {
                return Ok(());
            }
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                guard.stmts.clear();
                guard.pending_savepoint_ops.clear();
                guard.known_savepoints.clear();
                guard.savepoints_tracked = true;
                guard.open_cursors.clear();
                guard.client = None;
                guard.in_tx = false;
                guard.tx_aborted = false;
                guard.tz_changed_in_tx = false;
                guard.ddl_changed_in_tx = false;
                if let Some(handle) = guard.conn_handle.take() {
                    let _ = guard.runtime.block_on(async move {
                        let _ = tokio::time::timeout(
                            std::time::Duration::from_millis(500),
                            handle,
                        )
                        .await;
                    });
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn commit(&self, py: Python<'_>) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if guard.in_tx {
                    let batch = if !guard.tx_aborted && !guard.pending_savepoint_ops.is_empty() {
                        let mut s = build_pg_control_batch(
                            false,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        )
                        .unwrap_or_default();
                        s.push_str("; COMMIT");
                        s
                    } else {
                        "COMMIT".to_string()
                    };
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    let res = if let Some(client) = client.as_ref() {
                        runtime.block_on(client.batch_execute(&batch))
                    } else {
                        Ok(())
                    };
                    self.finish_transaction(&mut guard, false, false, res)?;
                } else if !guard.pending_savepoint_ops.is_empty() {
                    let has_release = guard
                        .pending_savepoint_ops
                        .iter()
                        .any(|op| matches!(op, PendingControlOp::Release(_)));
                    if has_release {
                        let mut s = build_pg_control_batch(
                            !guard.autocommit,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        )
                        .unwrap_or_default();
                        if !s.is_empty() {
                            s.push_str("; ");
                        }
                        s.push_str("COMMIT");
                        guard.pending_savepoint_ops.clear();
                        guard.known_savepoints.clear();
                        guard.savepoints_tracked = true;
                        let PgSessionCore {
                            runtime, client, ..
                        } = &*guard;
                        let res = if let Some(client) = client.as_ref() {
                            runtime.block_on(client.batch_execute(&s))
                        } else {
                            Ok(())
                        };
                        guard.in_tx = false;
                        guard.tx_aborted = false;
                        if let Err(e) = res {
                            if is_pg_fatal_or_transport_err(&e) {
                                guard.io_errored = true;
                            }
                            return Err(PgExecErr::Pg(e));
                        }
                    } else {
                        guard.pending_savepoint_ops.clear();
                        guard.known_savepoints.clear();
                        guard.savepoints_tracked = true;
                        guard.tx_aborted = false;
                    }
                } else {
                    guard.known_savepoints.clear();
                    guard.savepoints_tracked = true;
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn rollback(&self, py: Python<'_>) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                guard.pending_savepoint_ops.clear();
                guard.known_savepoints.clear();
                guard.savepoints_tracked = true;
                if guard.in_tx {
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    let res = if let Some(client) = client.as_ref() {
                        runtime.block_on(client.batch_execute("ROLLBACK"))
                    } else {
                        Ok(())
                    };
                    guard.in_tx = false;
                    guard.tx_aborted = false;
                    guard.open_cursors.retain(|_, entry| entry.with_hold);
                    if let Err(e) = res {
                        if is_pg_fatal_or_transport_err(&e) {
                            guard.io_errored = true;
                        }
                        return Err(PgExecErr::Pg(e));
                    }
                    if guard.ddl_changed_in_tx {
                        guard.ddl_changed_in_tx = false;
                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                    }
                    if guard.tz_changed_in_tx {
                        guard.tz_changed_in_tx = false;
                        let PgSessionCore {
                            runtime,
                            client,
                            timezone_name,
                            ..
                        } = &mut *guard;
                        if let Some(client) = client.as_ref() {
                            refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                        }
                    }
                }
                guard.tx_aborted = false;
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn queue_savepoint(&self, py: Python<'_>, sid: &str) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let immediate = {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if !guard.tx_aborted && (guard.in_tx || !guard.autocommit) {
                    if guard.savepoints_tracked {
                        guard.known_savepoints.push(sid.to_owned());
                    }
                    guard
                        .pending_savepoint_ops
                        .push(PendingControlOp::Savepoint(sid.to_owned()));
                    false
                } else {
                    true
                }
            };
            if immediate {
                let sql = format!("SAVEPOINT {}", quote_pg_savepoint_ident(sid));
                self.execute_control(py, &sql)?;
            }
            Ok(())
        }

        fn queue_savepoint_commit(&self, py: Python<'_>, sid: &str) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let immediate = {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if !guard.tx_aborted
                    && (guard.in_tx || !guard.autocommit)
                    && guard.savepoints_tracked
                {
                    if let Some(pos) = guard.known_savepoints.iter().rposition(|s| s == sid) {
                        guard.known_savepoints.truncate(pos);
                        if !try_elide_pending_savepoint_commit(&mut guard.pending_savepoint_ops, sid) {
                            guard
                                .pending_savepoint_ops
                                .push(PendingControlOp::Release(sid.to_owned()));
                        }
                        false
                    } else {
                        true
                    }
                } else {
                    true
                }
            };
            if immediate {
                let sql = format!("RELEASE SAVEPOINT {}", quote_pg_savepoint_ident(sid));
                self.execute_control(py, &sql)?;
            }
            Ok(())
        }

        fn exec_savepoint_rollback(&self, py: Python<'_>, sid: &str) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if !guard.tx_aborted
                    && (guard.in_tx || !guard.autocommit)
                    && try_local_savepoint_rollback(&mut guard.pending_savepoint_ops, sid)
                {
                    if guard.savepoints_tracked {
                        if let Some(pos) = guard.known_savepoints.iter().rposition(|s| s == sid) {
                            guard.known_savepoints.truncate(pos + 1);
                        }
                    }
                    return Ok(());
                }
            }
            let rb_sql = format!("ROLLBACK TO SAVEPOINT {}", quote_pg_savepoint_ident(sid));
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if !guard.tx_aborted
                    && (guard.in_tx || !guard.autocommit)
                    && try_local_savepoint_rollback(&mut guard.pending_savepoint_ops, sid)
                {
                    if guard.savepoints_tracked {
                        if let Some(pos) = guard.known_savepoints.iter().rposition(|s| s == sid) {
                            guard.known_savepoints.truncate(pos + 1);
                        }
                    }
                    return Ok(());
                }
                let tx_was_aborted = guard.tx_aborted;
                let needs_begin = !tx_was_aborted && !guard.autocommit && !guard.in_tx;
                let ctrl = if tx_was_aborted {
                    None
                } else {
                    build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    )
                };
                guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        known_savepoints,
                        savepoints_tracked,
                        open_cursors,
                        timezone_name,
                        tz_changed_in_tx,
                        ddl_changed_in_tx,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    if let Some(ctrl_sql) = ctrl {
                        let (b_res, rb_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.batch_execute(&rb_sql),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        match rb_res {
                            Ok(()) => {
                                *tx_aborted = false;
                                for entry in open_cursors.values_mut() {
                                    entry.needs_existence_check = true;
                                }
                                if *savepoints_tracked {
                                    if let Some(pos) = known_savepoints.iter().rposition(|s| s == sid) {
                                        known_savepoints.truncate(pos + 1);
                                    }
                                }
                                if *ddl_changed_in_tx {
                                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                                }
                                if *tz_changed_in_tx {
                                    refresh_pg_timezone(
                                        &self.tz_is_utc,
                                        runtime,
                                        client,
                                        timezone_name,
                                    );
                                }
                                Ok(())
                            }
                            Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                        }
                    } else {
                        match runtime.block_on(client.batch_execute(&rb_sql)) {
                            Ok(()) => {
                                *tx_aborted = false;
                                for entry in open_cursors.values_mut() {
                                    entry.needs_existence_check = true;
                                }
                                if *savepoints_tracked {
                                    if let Some(pos) = known_savepoints.iter().rposition(|s| s == sid) {
                                        known_savepoints.truncate(pos + 1);
                                    }
                                }
                                if *ddl_changed_in_tx {
                                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                                }
                                if *tz_changed_in_tx {
                                    refresh_pg_timezone(
                                        &self.tz_is_utc,
                                        runtime,
                                        client,
                                        timezone_name,
                                    );
                                }
                                Ok(())
                            }
                            Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                        }
                    }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn flush_pending_control(&self, py: Python<'_>) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            {
                let guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if guard.pending_savepoint_ops.is_empty() {
                    return Ok(());
                }
            }
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if guard.pending_savepoint_ops.is_empty() {
                    return Ok(());
                }
                let needs_begin = !guard.autocommit && !guard.in_tx;
                let Some(ctrl_sql) = build_pg_control_batch(
                    needs_begin,
                    &guard.begin_sql,
                    &guard.pending_savepoint_ops,
                ) else {
                    return Ok(());
                };
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                match runtime.block_on(client.batch_execute(&ctrl_sql)) {
                    Ok(()) => {
                        if needs_begin {
                            *in_tx = true;
                        }
                        Ok(())
                    }
                    Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn execute_control(&self, py: Python<'_>, sql: &str) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let is_rb_sp = is_rollback_to_savepoint(sql);
            let touches_sp = contains_ascii_ignore_case(sql, "savepoint");
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if touches_sp {
                    guard.savepoints_tracked = false;
                    guard.known_savepoints.clear();
                }
                let tx_was_aborted = guard.tx_aborted;
                let needs_begin = !(is_rb_sp && tx_was_aborted) && !guard.autocommit && !guard.in_tx;
                let ctrl = if is_rb_sp && tx_was_aborted {
                    None
                } else {
                    build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    )
                };
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    open_cursors,
                    timezone_name,
                    tz_changed_in_tx,
                    ddl_changed_in_tx,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                if let Some(ctrl_sql) = ctrl {
                    let (b_res, c_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        client.batch_execute(sql),
                    ));
                    match b_res {
                        Ok(()) => {
                            if needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    }
                    match c_res {
                        Ok(()) => {
                            if is_rb_sp {
                                *tx_aborted = false;
                                for entry in open_cursors.values_mut() {
                                    entry.needs_existence_check = true;
                                }
                                if *ddl_changed_in_tx {
                                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                                }
                                if *tz_changed_in_tx {
                                    refresh_pg_timezone(
                                        &self.tz_is_utc,
                                        runtime,
                                        client,
                                        timezone_name,
                                    );
                                }
                            }
                            Ok(())
                        }
                        Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                    }
                } else {
                    match runtime.block_on(client.batch_execute(sql)) {
                        Ok(()) => {
                            if is_rb_sp {
                                *tx_aborted = false;
                                for entry in open_cursors.values_mut() {
                                    entry.needs_existence_check = true;
                                }
                                if *ddl_changed_in_tx {
                                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                                }
                                if *tz_changed_in_tx {
                                    refresh_pg_timezone(
                                        &self.tz_is_utc,
                                        runtime,
                                        client,
                                        timezone_name,
                                    );
                                }
                            }
                            Ok(())
                        }
                        Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                    }
                }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn is_usable(&self, py: Python<'_>) -> PyResult<bool> {
            if self.discard_if_forked() {
                return Ok(false);
            }
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                Ok(guard.is_usable())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn ping(&self, py: Python<'_>) -> PyResult<bool> {
            self.is_usable(py)
        }

        fn dbapi_copy_out<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
        ) -> PyResult<Vec<Bound<'py, PyBytes>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let chunks = py
                .detach(|| {
                    self.run_copy(async |client| {
                        let stream = client.copy_out(sql).await?;
                        let mut stream = std::pin::pin!(stream);
                        let mut chunks = Vec::new();
                        while let Some(chunk) = stream.try_next().await? {
                            chunks.push(chunk);
                        }
                        Ok(chunks)
                    })
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            Ok(chunks.iter().map(|chunk| PyBytes::new(py, chunk)).collect())
        }

        fn dbapi_copy_in(&self, py: Python<'_>, sql: &str, payload: &[u8]) -> PyResult<u64> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let payload = BytesMut::from(payload);
            py.detach(|| {
                self.run_copy(async |client| {
                    let stmt = client.prepare(sql).await?;
                    run_copy_in_payload(client, &stmt, payload).await
                })
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (sql, params=None, use_tz=false, tz=None, text_loader=None, client_binding=false))]
        fn dbapi_execute<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: Option<&Bound<'py, PyAny>>,
            use_tz: bool,
            tz: Option<&Bound<'py, PyAny>>,
            text_loader: Option<&Bound<'py, PyAny>>,
            client_binding: bool,
        ) -> PyResult<(Bound<'py, PyList>, Option<Vec<PgColDesc>>, i64)> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let kw = first_sql_keyword(sql);
            let no_params = params.is_none() || params.is_some_and(|p| p.is_none());
            let is_batch = super::is_pg_batch(sql);
            let is_multi_stmt = no_params && is_batch;

            let command = if is_batch {
                None
            } else {
                pg_transaction_command(sql)
            };
            if !no_params && (command.is_some() || is_batch)
                && let Some(values) = params
                && values.is_empty()?
            {
                let (rewritten, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                if count == 0 {
                    return self.dbapi_execute(
                        py, &rewritten, None, use_tz, tz, text_loader, client_binding,
                    );
                }
            }
            if no_params && let Some(command) = command
                && command != PgTransactionCommand::RollbackTo
            {
                py.detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let ctrl = if guard.tx_aborted
                        || matches!(command, PgTransactionCommand::Finish { rollback: true, .. })
                    {
                        None
                    } else {
                        build_pg_control_batch(
                            false,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        )
                    };
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    let res = if let Some(client) = client.as_ref() {
                        if let Some(ctrl_sql) = ctrl {
                            let (b_res, c_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.batch_execute(sql),
                            ));
                            b_res.and(c_res)
                        } else {
                            runtime.block_on(client.batch_execute(sql))
                        }
                    } else {
                        Ok(())
                    };
                    let res = match res {
                        Err(e) if e.code() == Some(&postgres::error::SqlState::SYNTAX_ERROR) => {
                            guard.tx_aborted = guard.in_tx;
                            return Err(PgExecErr::Pg(e));
                        }
                        other => other,
                    };
                    if let PgTransactionCommand::Finish { rollback, chain } = command {
                        return self.finish_transaction(&mut guard, rollback, chain, res);
                    } else if res.is_ok() {
                        guard.in_tx = true;
                        guard.tx_aborted = false;
                    }
                    if let Err(e) = res {
                        if is_pg_fatal_or_transport_err(&e) {
                            guard.io_errored = true;
                            guard.in_tx = false;
                            guard.tx_aborted = false;
                        } else if guard.in_tx && e.as_db_error().is_some() {
                            guard.tx_aborted = true;
                        }
                        return Err(PgExecErr::Pg(e));
                    }
                    Ok(())
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok((PyList::empty(py), None, -1));
            }

            if no_params
                && !is_multi_stmt
                && (kw.eq_ignore_ascii_case("SAVEPOINT")
                    || kw.eq_ignore_ascii_case("RELEASE")
                    || command == Some(PgTransactionCommand::RollbackTo))
            {
                self.execute_control(py, sql)?;
                return Ok((PyList::empty(py), None, -1));
            }

            let is_set_tz = super::sql_may_change_timezone(kw, sql, is_multi_stmt);
            let multi_touches_sp = is_multi_stmt && contains_ascii_ignore_case(sql, "savepoint");

            if no_params && !is_multi_stmt && is_pg_no_row_ddl_or_control_keyword(kw) {
                let clear_stmts = kw.eq_ignore_ascii_case("DROP")
                    || (kw.eq_ignore_ascii_case("ALTER") && !is_pg_alter_sequence_restart_only(sql))
                    || kw.eq_ignore_ascii_case("DISCARD")
                    || kw.eq_ignore_ascii_case("PREPARE")
                    || kw.eq_ignore_ascii_case("DEALLOCATE")
                    || kw.eq_ignore_ascii_case("DO");
                let ddl_changed = stmt_keyword_may_change_ddl(kw, sql);
                py.detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let needs_begin = !guard.autocommit && !guard.in_tx;
                    let ctrl = build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        timezone_name,
                        tz_changed_in_tx,
                        ddl_changed_in_tx,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    if let Some(ctrl_sql) = ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.batch_execute(sql),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        if let Err(e) = q_res {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    } else if let Err(e) = runtime.block_on(client.batch_execute(sql)) {
                        return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                    }
                    if clear_stmts {
                        stmts.clear();
                    }
                    if ddl_changed {
                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                        if *in_tx {
                            *ddl_changed_in_tx = true;
                        }
                    }
                    if is_set_tz {
                        if *in_tx {
                            *tz_changed_in_tx = true;
                        }
                        refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                    }
                    Ok(())
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok((PyList::empty(py), None, -1));
            }

            if no_params && is_multi_stmt {
                let clear_stmts = multi_stmt_invalidates_prepared(sql);
                let ddl_changed = multi_stmt_may_change_ddl(sql);
                let msgs = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        let needs_begin = !guard.autocommit && !guard.in_tx;
                        let ctrl = build_pg_control_batch(
                            needs_begin,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore { runtime, client, in_tx, tx_aborted, io_errored, .. } =
                            &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let mut completed = 0;
                        let query = async {
                            client.simple_query_raw(sql).await?
                                .inspect_ok(|msg| {
                                    if matches!(msg, SimpleQueryMessage::CommandComplete(_)) {
                                        completed += 1;
                                    }
                                })
                                .try_collect::<Vec<_>>().await
                        };
                        let result = if let Some(ctrl_sql) = ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                query,
                            ));
                            b_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                            if needs_begin {
                                *in_tx = true;
                            }
                            q_res
                        } else {
                            runtime.block_on(query)
                        };
                        let mut commands = super::pg_batch_statements(sql).map(pg_transaction_command);
                        let mut refresh_tz = false;
                        for command in commands.by_ref().take(completed).flatten() {
                            match command {
                                PgTransactionCommand::Begin => {
                                    guard.in_tx = true;
                                    guard.tx_aborted = false;
                                }
                                PgTransactionCommand::RollbackTo => {
                                    guard.tx_aborted = false;
                                    for cursor in guard.open_cursors.values_mut() {
                                        cursor.needs_existence_check = true;
                                    }
                                    if guard.ddl_changed_in_tx {
                                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                                    }
                                    refresh_tz |= guard.tz_changed_in_tx;
                                }
                                PgTransactionCommand::Finish { rollback, chain } => {
                                    self.record_transaction_end(&mut guard, rollback, chain);
                                    refresh_tz |= std::mem::take(&mut guard.tz_changed_in_tx);
                                }
                            }
                        }
                        if multi_touches_sp && guard.in_tx {
                            guard.savepoints_tracked = false;
                            guard.known_savepoints.clear();
                        }
                        if let Err(e) = &result
                            && e.as_db_error().is_some()
                            && e.code() != Some(&postgres::error::SqlState::SYNTAX_ERROR)
                            && let Some(PgTransactionCommand::Finish { .. }) = commands.next().flatten()
                        {
                            self.record_transaction_end(&mut guard, true, false);
                            refresh_tz |= std::mem::take(&mut guard.tz_changed_in_tx);
                        }
                        let PgSessionCore {
                            runtime, client, stmts, timezone_name, tz_changed_in_tx,
                            ddl_changed_in_tx, in_tx, tx_aborted, io_errored, ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        if is_set_tz || refresh_tz {
                            if *in_tx && (is_set_tz || result.is_err()) {
                                *tz_changed_in_tx = true;
                            }
                            if result.is_ok()
                                || (!*in_tx && !result.as_ref().is_err_and(is_pg_fatal_or_transport_err))
                            {
                                refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                            }
                        }
                        let msgs = result.map_err(|e| {
                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                        })?;
                        if clear_stmts {
                            stmts.clear();
                        }
                        if ddl_changed {
                            self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                            if *in_tx {
                                *ddl_changed_in_tx = true;
                            }
                        }
                        Ok(msgs)
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;
                let mut rowcount: i64 = -1;
                let out_rows = PyList::empty(py);
                let mut col_meta: Option<Vec<PgColDesc>> = None;
                for m in msgs {
                    match m {
                        SimpleQueryMessage::CommandComplete(n) => {
                            rowcount = n as i64;
                        }
                        SimpleQueryMessage::RowDescription(cols) => {
                            col_meta = Some(
                                cols.iter()
                                    .map(|c| (c.name().to_owned(), 25u32, None, None, None, None))
                                    .collect(),
                            );
                        }
                        SimpleQueryMessage::Row(srow) => {
                            let cols = srow.columns();
                            if col_meta.is_none() {
                                col_meta = Some(
                                    cols.iter()
                                        .map(|c| {
                                            (c.name().to_owned(), 25u32, None, None, None, None)
                                        })
                                        .collect(),
                                );
                            }
                            let tup_ptr = unsafe { ffi::PyTuple_New(cols.len() as isize) };
                            if tup_ptr.is_null() {
                                return Err(PyErr::fetch(py));
                            }
                            let tup = unsafe { OwnedPyPtr::from_new(py, tup_ptr)? };
                            for i in 0..cols.len() {
                                let py_val: Bound<'py, PyAny> = match srow.get(i) {
                                    None => py.None().into_bound(py),
                                    Some(s) => s.into_pyobject(py)?.into_any(),
                                };
                                unsafe {
                                    ffi::PyTuple_SET_ITEM(
                                        tup.as_ptr(),
                                        i as isize,
                                        py_val.into_ptr(),
                                    );
                                }
                            }
                            unsafe {
                                if ffi::PyList_Append(out_rows.as_ptr(), tup.as_ptr()) != 0 {
                                    return Err(PyErr::fetch(py));
                                }
                            }
                        }
                        _ => {}
                    }
                }
                return Ok((out_rows, col_meta, rowcount));
            }

            enum DbapiOutcome {
                NonQuery(u64),
                Rows(Arc<Vec<PgColDesc>>, Vec<PgRow>),
                TextRows(Arc<Vec<PgColDesc>>, Arc<Vec<PgType>>, Vec<SimpleQueryMessage>),
            }

            if no_params {
                let outcome = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        if multi_touches_sp {
                            guard.savepoints_tracked = false;
                            guard.known_savepoints.clear();
                        }
                        if contains_ascii_ignore_case(sql, "pg_cursors") {
                            let needs_begin = !guard.autocommit && !guard.in_tx;
                            let ctrl = build_pg_control_batch(
                                needs_begin,
                                &guard.begin_sql,
                                &guard.pending_savepoint_ops,
                            );
                            guard.pending_savepoint_ops.clear();
                            let PgSessionCore {
                                runtime,
                                client,
                                in_tx,
                                tx_aborted,
                                io_errored,
                                ..
                            } = &mut *guard;
                            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                            return runtime
                                .block_on(async {
                                    if let Some(ctrl_sql) = ctrl {
                                        client.batch_execute(&ctrl_sql).await?;
                                        *in_tx |= needs_begin;
                                    }
                                    let stmt = client.prepare(sql).await?;
                                    let col_meta =
                                        Arc::new(super::extract_pg_col_desc(stmt.columns()));
                                    let col_types: Arc<Vec<PgType>> = Arc::new(
                                        stmt.columns().iter().map(|c| c.type_().clone()).collect(),
                                    );
                                    drop(stmt);
                                    let msgs = client.simple_query(sql).await?;
                                    Ok(DbapiOutcome::TextRows(col_meta, col_types, msgs))
                                })
                                .map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                });
                        }
                        let skip_prepare = kw.eq_ignore_ascii_case("EXPLAIN")
                            || kw.eq_ignore_ascii_case("EXECUTE")
                            || (client_binding && kw.eq_ignore_ascii_case("UPDATE"));
                        if skip_prepare || !guard.should_prepare(sql, PgSqlMode::RawNoParam, &[]) {
                            let autocommit = guard.autocommit;
                            let needs_begin = !autocommit && !guard.in_tx;
                            let ctrl = build_pg_control_batch(
                                needs_begin,
                                &guard.begin_sql,
                                &guard.pending_savepoint_ops,
                            );
                            guard.pending_savepoint_ops.clear();
                            let PgSessionCore {
                                runtime,
                                client,
                                timezone_name,
                                tz_changed_in_tx,
                                in_tx,
                                tx_aborted,
                                io_errored,
                                ..
                            } = &mut *guard;
                            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                            let res = if let Some(ctrl_sql) = ctrl {
                                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    run_dbapi_query_typed(client, sql, &[]),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                q_res
                            } else {
                                runtime.block_on(run_dbapi_query_typed(client, sql, &[]))
                            };
                            return match res {
                                Ok((pg_rows, affected)) => {
                                    if is_set_tz {
                                        if *in_tx {
                                            *tz_changed_in_tx = true;
                                        }
                                        refresh_pg_timezone(
                                            &self.tz_is_utc,
                                            runtime,
                                            client,
                                            timezone_name,
                                        );
                                    }
                                    guard.record_unnamed_hit(sql, PgSqlMode::RawNoParam, &[]);
                                    if !pg_rows.is_empty() {
                                        let col_meta = Arc::new(super::extract_pg_col_desc(
                                            pg_rows[0].columns(),
                                        ));
                                        Ok(DbapiOutcome::Rows(col_meta, pg_rows))
                                    } else if affected.unwrap_or(0) > 0 {
                                        Ok(DbapiOutcome::NonQuery(affected.unwrap()))
                                    } else if sql_returns_rows(kw, sql) {
                                        Ok(DbapiOutcome::Rows(Arc::new(Vec::new()), Vec::new()))
                                    } else {
                                        Ok(DbapiOutcome::NonQuery(affected.unwrap_or(0)))
                                    }
                                }
                                Err(e) if !*in_tx && is_pg_no_binary_output_err(&e) => {
                                    let (col_meta, col_types) =
                                        match runtime.block_on(client.prepare(sql)) {
                                            Ok(tmp_stmt) => {
                                                let meta = Arc::new(super::extract_pg_col_desc(
                                                    tmp_stmt.columns(),
                                                ));
                                                let types = Arc::new(
                                                    tmp_stmt
                                                        .columns()
                                                        .iter()
                                                        .map(|c| c.type_().clone())
                                                        .collect::<Vec<_>>(),
                                                );
                                                drop(tmp_stmt);
                                                (meta, types)
                                            }
                                            Err(_) => (Arc::new(Vec::new()), Arc::new(Vec::new())),
                                        };
                                    match runtime.block_on(client.simple_query(sql)) {
                                        Ok(msgs) => {
                                            guard.record_unnamed_hit(
                                                sql,
                                                PgSqlMode::RawNoParam,
                                                &[],
                                            );
                                            Ok(DbapiOutcome::TextRows(col_meta, col_types, msgs))
                                        }
                                        Err(e2) => Err(record_pg_query_err(
                                            e2, in_tx, tx_aborted, io_errored,
                                        )),
                                    }
                                }
                                Err(e) => Err(record_pg_query_err(
                                    e, in_tx, tx_aborted, io_errored,
                                )),
                            };
                        }
                        let autocommit = guard.autocommit;
                        let PgSessionCore {
                            runtime,
                            client,
                            stmts,
                            timezone_name,
                            tz_changed_in_tx,
                            begin_sql,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            pending_savepoint_ops,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;

                        let max_attempts = if *in_tx { 1 } else { 2 };
                        for attempt in 0..max_attempts {
                            let cached_hit = stmts.contains(sql, PgSqlMode::RawNoParam, &[]);
                            let needs_begin = !autocommit && !*in_tx;
                            let entry = if cached_hit {
                                stmts
                                    .get_mut(sql, PgSqlMode::RawNoParam, &[])
                                    .expect("present")
                            } else {
                                let ctrl = build_pg_control_batch(
                                    needs_begin,
                                    begin_sql,
                                    pending_savepoint_ops,
                                );
                                pending_savepoint_ops.clear();
                                match PgSessionCore::prepare_and_cache(
                                    runtime,
                                    client,
                                    stmts,
                                    sql,
                                    PgSqlMode::RawNoParam,
                                    &[],
                                    ctrl.as_deref(),
                                    needs_begin,
                                    in_tx,
                                    tx_aborted,
                                    io_errored,
                                    false,
                                ) {
                                    Ok(e) => e,
                                    Err(Ok((exp, got))) => {
                                        return Err(PgExecErr::ParamCount(exp, got));
                                    }
                                    Err(Err(e))
                                        if attempt == 0
                                            && !*in_tx
                                            && is_pg_stale_plan_err(&e) =>
                                    {
                                        stmts.clear();
                                        continue;
                                    }
                                    Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                                }
                            };
                            let stmt = entry.stmt.clone();
                            let col_meta = Arc::clone(&entry.col_meta);
                            let col_types = Arc::clone(&entry.col_types);
                            let has_text_fallback = entry.has_text_fallback_cols;
                            let exec_needs_begin = !autocommit && !*in_tx;
                            let exec_ctrl = build_pg_control_batch(
                                exec_needs_begin,
                                begin_sql,
                                pending_savepoint_ops,
                            );
                            pending_savepoint_ops.clear();
                            if has_text_fallback {
                                let text_res = if let Some(ctrl_sql) = exec_ctrl {
                                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                        client.batch_execute(&ctrl_sql),
                                        client.simple_query(sql),
                                    ));
                                    match b_res {
                                        Ok(()) => {
                                            if exec_needs_begin {
                                                *in_tx = true;
                                            }
                                        }
                                        Err(e) => {
                                            return Err(record_pg_query_err(
                                                e, in_tx, tx_aborted, io_errored,
                                            ));
                                        }
                                    }
                                    q_res
                                } else {
                                    runtime.block_on(client.simple_query(sql))
                                };
                                match text_res {
                                    Ok(msgs) => {
                                        if is_set_tz {
                                            if *in_tx {
                                                *tz_changed_in_tx = true;
                                            }
                                            refresh_pg_timezone(
                                                &self.tz_is_utc,
                                                runtime,
                                                client,
                                                timezone_name,
                                            );
                                        }
                                        return Ok(DbapiOutcome::TextRows(
                                            col_meta, col_types, msgs,
                                        ));
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                            }
                            if col_meta.is_empty() {
                                let exec_res = if let Some(ctrl_sql) = exec_ctrl {
                                    let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                        client.batch_execute(&ctrl_sql),
                                        client.execute(&stmt, &[]),
                                    ));
                                    match b_res {
                                        Ok(()) => {
                                            if exec_needs_begin {
                                                *in_tx = true;
                                            }
                                        }
                                        Err(e) => {
                                            return Err(record_pg_query_err(
                                                e, in_tx, tx_aborted, io_errored,
                                            ));
                                        }
                                    }
                                    e_res
                                } else {
                                    runtime.block_on(client.execute(&stmt, &[]))
                                };
                                match exec_res {
                                    Ok(affected) => {
                                        if is_set_tz {
                                            if *in_tx {
                                                *tz_changed_in_tx = true;
                                            }
                                            refresh_pg_timezone(
                                                &self.tz_is_utc,
                                                runtime,
                                                client,
                                                timezone_name,
                                            );
                                        }
                                        return Ok(DbapiOutcome::NonQuery(affected));
                                    }
                                    Err(e)
                                        if attempt == 0
                                            && !*in_tx
                                            && is_pg_stale_plan_err(&e) =>
                                    {
                                        stmts.clear();
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                            } else {
                                let query_res = if let Some(ctrl_sql) = exec_ctrl {
                                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                        client.batch_execute(&ctrl_sql),
                                        client.query(&stmt, &[]),
                                    ));
                                    match b_res {
                                        Ok(()) => {
                                            if exec_needs_begin {
                                                *in_tx = true;
                                            }
                                        }
                                        Err(e) => {
                                            return Err(record_pg_query_err(
                                                e, in_tx, tx_aborted, io_errored,
                                            ));
                                        }
                                    }
                                    q_res
                                } else {
                                    runtime.block_on(client.query(&stmt, &[]))
                                };
                                match query_res {
                                    Ok(pg_rows) => {
                                        if is_set_tz {
                                            if *in_tx {
                                                *tz_changed_in_tx = true;
                                            }
                                            refresh_pg_timezone(
                                                &self.tz_is_utc,
                                                runtime,
                                                client,
                                                timezone_name,
                                            );
                                        }
                                        return Ok(DbapiOutcome::Rows(col_meta, pg_rows));
                                    }
                                    Err(e)
                                        if attempt == 0
                                            && !*in_tx
                                            && is_pg_stale_plan_err(&e) =>
                                    {
                                        stmts.clear();
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                            }
                        }
                        Err(PgExecErr::Closed)
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;
                return match outcome {
                    DbapiOutcome::NonQuery(affected) => Ok((PyList::empty(py), None, affected as i64)),
                    DbapiOutcome::Rows(col_meta, pg_rows) => {
                        decode_pg_dbapi_rows(py, self, &pg_rows, col_meta, use_tz, tz, text_loader)
                    }
                    DbapiOutcome::TextRows(col_meta, col_types, msgs) => {
                        decode_pg_text_rows(py, msgs, col_meta, col_types, use_tz, tz, text_loader)
                    }
                };
            }

            let seq = params
                .expect("non-empty params")
                .cast::<PySequence>()?;
            let param_oids = infer_pg_seq_oids_py(seq, client_binding)?;
            let oids_slice = param_oids.as_slice();

            let (use_prepared, cached_stmt) = {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                let cached = guard
                    .stmts
                    .get_mut(sql, PgSqlMode::Dbapi, oids_slice)
                    .map(|e| {
                        (
                            e.stmt.clone(),
                            e.expected_params,
                            Arc::clone(&e.col_meta),
                            Arc::clone(&e.col_types),
                            e.has_text_fallback_cols,
                        )
                    });
                let should =
                    cached.is_some() || guard.should_prepare(sql, PgSqlMode::Dbapi, oids_slice);
                (should, cached)
            };

            if !use_prepared {
                let (pg_sql, expected_params) = rewrite_django_sql(sql, WireDialect::Postgres);
                let plen = seq.len()?;
                if plen != expected_params {
                    return Err(PyValueError::new_err(format!(
                        "expected {expected_params} params, got {plen}"
                    )));
                }
                let mut unnamed_params: Vec<(PgUnnamedParam, PgType)> =
                    Vec::with_capacity(expected_params);
                for i in 0..expected_params {
                    let item = seq.get_item(i)?;
                    unnamed_params.push(bind_pg_dbapi_param_unnamed(py, &item, client_binding)?);
                }

                enum UnnamedRetry {
                    NoBinaryOutput(postgres::Error),
                    Fatal(PgExecErr),
                }

                let first_try = py.detach(|| -> Result<DbapiOutcome, UnnamedRetry> {
                    let mut guard = self
                        .inner
                        .lock()
                        .map_err(|_| UnnamedRetry::Fatal(PgExecErr::LockPoisoned))?;
                    let autocommit = guard.autocommit;
                    let needs_begin = !autocommit && !guard.in_tx;
                    let ctrl = build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        timezone_name,
                        tz_changed_in_tx,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        ..
                    } = &mut *guard;
                    let client = client
                        .as_ref()
                        .ok_or(UnnamedRetry::Fatal(PgExecErr::Closed))?;
                    let res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            run_dbapi_query_typed(client, &pg_sql, &unnamed_params),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(UnnamedRetry::Fatal(record_pg_query_err(
                                    e, in_tx, tx_aborted, io_errored,
                                )));
                            }
                        }
                        q_res
                    } else {
                        runtime.block_on(run_dbapi_query_typed(client, &pg_sql, &unnamed_params))
                    };
                    match res {
                        Ok((pg_rows, affected)) => {
                            if is_set_tz {
                                if *in_tx {
                                    *tz_changed_in_tx = true;
                                }
                                refresh_pg_timezone(
                                    &self.tz_is_utc,
                                    runtime,
                                    client,
                                    timezone_name,
                                );
                            }
                            guard.record_unnamed_hit(sql, PgSqlMode::Dbapi, oids_slice);
                            if !pg_rows.is_empty() {
                                let col_meta =
                                    Arc::new(super::extract_pg_col_desc(pg_rows[0].columns()));
                                Ok(DbapiOutcome::Rows(col_meta, pg_rows))
                            } else if affected.unwrap_or(0) > 0 {
                                Ok(DbapiOutcome::NonQuery(affected.unwrap()))
                            } else if sql_returns_rows(kw, sql) {
                                Ok(DbapiOutcome::Rows(Arc::new(Vec::new()), Vec::new()))
                            } else {
                                Ok(DbapiOutcome::NonQuery(affected.unwrap_or(0)))
                            }
                        }
                        Err(e) if !*in_tx && is_pg_no_binary_output_err(&e) => {
                            Err(UnnamedRetry::NoBinaryOutput(e))
                        }
                        Err(e) => Err(UnnamedRetry::Fatal(record_pg_query_err(
                            e, in_tx, tx_aborted, io_errored,
                        ))),
                    }
                });

                let outcome = match first_try {
                    Ok(o) => o,
                    Err(UnnamedRetry::Fatal(e)) => return Err(pg_exec_err_to_py(py, e)),
                    Err(UnnamedRetry::NoBinaryOutput(_orig_err)) => {
                        let rendered_sql = render_pg_dbapi_sql(py, &pg_sql, seq, oids_slice)?;
                        py.detach(|| {
                            let mut guard =
                                self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                            let PgSessionCore {
                                runtime,
                                client,
                                in_tx,
                                tx_aborted,
                                io_errored,
                                ..
                            } = &mut *guard;
                            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                            let (col_meta, col_types) =
                                match runtime.block_on(client.prepare(&pg_sql)) {
                                    Ok(tmp_stmt) => {
                                        let meta = Arc::new(super::extract_pg_col_desc(
                                            tmp_stmt.columns(),
                                        ));
                                        let types = Arc::new(
                                            tmp_stmt
                                                .columns()
                                                .iter()
                                                .map(|c| c.type_().clone())
                                                .collect::<Vec<_>>(),
                                        );
                                        drop(tmp_stmt);
                                        (meta, types)
                                    }
                                    Err(_) => (Arc::new(Vec::new()), Arc::new(Vec::new())),
                                };
                            match runtime.block_on(client.simple_query(&rendered_sql)) {
                                Ok(msgs) => {
                                    guard.record_unnamed_hit(sql, PgSqlMode::Dbapi, oids_slice);
                                    Ok(DbapiOutcome::TextRows(col_meta, col_types, msgs))
                                }
                                Err(err) => {
                                    Err(record_pg_query_err(err, in_tx, tx_aborted, io_errored))
                                }
                            }
                        })
                        .map_err(|e| pg_exec_err_to_py(py, e))?
                    }
                };
                return match outcome {
                    DbapiOutcome::NonQuery(affected) => {
                        Ok((PyList::empty(py), None, affected as i64))
                    }
                    DbapiOutcome::Rows(col_meta, pg_rows) => {
                        decode_pg_dbapi_rows(py, self, &pg_rows, col_meta, use_tz, tz, text_loader)
                    }
                    DbapiOutcome::TextRows(col_meta, col_types, msgs) => {
                        decode_pg_text_rows(py, msgs, col_meta, col_types, use_tz, tz, text_loader)
                    }
                };
            }

            let (stmt, expected_params, col_meta, col_types, has_text_fallback_cols) =
                match cached_stmt {
                    Some(hit) => hit,
                    None => py
                        .detach(|| {
                            let mut guard =
                                self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                            let autocommit = guard.autocommit;
                            let PgSessionCore {
                                runtime,
                                client,
                                stmts,
                                begin_sql,
                                in_tx,
                                tx_aborted,
                                io_errored,
                                pending_savepoint_ops,
                                ..
                            } = &mut *guard;
                            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                            let cur_needs_begin = !autocommit && !*in_tx;
                            let ctrl = build_pg_control_batch(
                                cur_needs_begin,
                                begin_sql,
                                pending_savepoint_ops,
                            );
                            pending_savepoint_ops.clear();
                            let entry = match PgSessionCore::prepare_and_cache(
                                runtime,
                                client,
                                stmts,
                                sql,
                                PgSqlMode::Dbapi,
                                oids_slice,
                                ctrl.as_deref(),
                                cur_needs_begin,
                                in_tx,
                                tx_aborted,
                                io_errored,
                                false,
                            ) {
                                Ok(e) => e,
                                Err(Ok((exp, got))) => return Err(PgExecErr::ParamCount(exp, got)),
                                Err(Err(e)) if !*in_tx && is_pg_stale_plan_err(&e) => {
                                    stmts.clear();
                                    let retry_begin = !autocommit && !*in_tx;
                                    let retry_ctrl = build_pg_control_batch(
                                        retry_begin,
                                        begin_sql,
                                        pending_savepoint_ops,
                                    );
                                    pending_savepoint_ops.clear();
                                    PgSessionCore::prepare_and_cache(
                                        runtime,
                                        client,
                                        stmts,
                                        sql,
                                        PgSqlMode::Dbapi,
                                        oids_slice,
                                        retry_ctrl.as_deref(),
                                        retry_begin,
                                        in_tx,
                                        tx_aborted,
                                        io_errored,
                                        false,
                                    )
                                    .map_err(|err| match err {
                                        Ok((exp, got)) => PgExecErr::ParamCount(exp, got),
                                        Err(e) => PgExecErr::Pg(e),
                                    })?
                                }
                                Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                            };
                            Ok((
                                entry.stmt.clone(),
                                entry.expected_params,
                                Arc::clone(&entry.col_meta),
                                Arc::clone(&entry.col_types),
                                entry.has_text_fallback_cols,
                            ))
                        })
                        .map_err(|e| pg_exec_err_to_py(py, e))?,
                };

            let plen = seq.len()?;
            if plen != expected_params {
                return Err(PyValueError::new_err(format!(
                    "expected {expected_params} params, got {plen}"
                )));
            }

            if has_text_fallback_cols {
                let (pg_sql, _) = rewrite_django_sql(sql, WireDialect::Postgres);
                let rendered_sql = render_pg_dbapi_sql(py, &pg_sql, seq, oids_slice)?;
                let outcome = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        let autocommit = guard.autocommit;
                        let PgSessionCore {
                            runtime,
                            client,
                            begin_sql,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            pending_savepoint_ops,
                            timezone_name,
                            tz_changed_in_tx,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let needs_begin = !autocommit && !*in_tx;
                        let ctrl =
                            build_pg_control_batch(needs_begin, begin_sql, pending_savepoint_ops);
                        pending_savepoint_ops.clear();
                        let res = if let Some(ctrl_sql) = ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.simple_query(&rendered_sql),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            q_res
                        } else {
                            runtime.block_on(client.simple_query(&rendered_sql))
                        };
                        match res {
                            Ok(msgs) => {
                                if is_set_tz {
                                    if *in_tx {
                                        *tz_changed_in_tx = true;
                                    }
                                    refresh_pg_timezone(
                                        &self.tz_is_utc,
                                        runtime,
                                        client,
                                        timezone_name,
                                    );
                                }
                                Ok(DbapiOutcome::TextRows(col_meta, col_types, msgs))
                            }
                            Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                        }
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;

                if stmt_keyword_may_change_ddl(kw, sql)
                    || contains_ascii_ignore_case(sql, "set_config")
                {
                    self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                    if let Ok(mut guard) = self.inner.lock()
                        && guard.in_tx
                    {
                        guard.ddl_changed_in_tx = true;
                    }
                }
                return match outcome {
                    DbapiOutcome::TextRows(cm, ct, msgs) => {
                        decode_pg_text_rows(py, msgs, cm, ct, use_tz, tz, text_loader)
                    }
                    DbapiOutcome::NonQuery(affected) => {
                        Ok((PyList::empty(py), None, affected as i64))
                    }
                    DbapiOutcome::Rows(cm, pg_rows) => {
                        decode_pg_dbapi_rows(py, self, &pg_rows, cm, use_tz, tz, text_loader)
                    }
                };
            }

            let mut bound_params: Vec<PgDbapiBoundParam> = Vec::with_capacity(expected_params);
            for (i, ptype) in stmt.params().iter().enumerate() {
                let item = seq.get_item(i)?;
                bound_params.push(bind_pg_dbapi_statement_param(py, &item, ptype)?);
            }

            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let autocommit = guard.autocommit;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        pending_savepoint_ops,
                        timezone_name,
                        tz_changed_in_tx,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let mut stack_refs: [&(dyn ToSql + Sync); super::PG_STACK_PARAM_CAP];
                    let heap_refs: Vec<&(dyn ToSql + Sync)>;
                    let param_slice: &[&(dyn ToSql + Sync)] = if bound_params.is_empty() {
                        &[]
                    } else if bound_params.len() <= super::PG_STACK_PARAM_CAP {
                        stack_refs = [&bound_params[0]; super::PG_STACK_PARAM_CAP];
                        for (dst, src) in stack_refs.iter_mut().zip(bound_params.iter()) {
                            *dst = src;
                        }
                        &stack_refs[..bound_params.len()]
                    } else {
                        heap_refs = bound_params
                            .iter()
                            .map(|b| b as &(dyn ToSql + Sync))
                            .collect();
                        &heap_refs
                    };

                    let mut cur_stmt = stmt;
                    let mut cur_col_meta = col_meta;
                    let max_attempts = if *in_tx { 1 } else { 2 };
                    for attempt in 0..max_attempts {
                        let needs_begin = !autocommit && !*in_tx;
                        let ctrl =
                            build_pg_control_batch(needs_begin, begin_sql, pending_savepoint_ops);
                        pending_savepoint_ops.clear();
                        if cur_col_meta.is_empty() {
                            let exec_res = if let Some(ctrl_sql) = ctrl {
                                let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.execute(&cur_stmt, param_slice),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                e_res
                            } else {
                                runtime.block_on(client.execute(&cur_stmt, param_slice))
                            };
                            match exec_res {
                                Ok(affected) => {
                                    if is_set_tz {
                                        if *in_tx {
                                            *tz_changed_in_tx = true;
                                        }
                                        refresh_pg_timezone(
                                            &self.tz_is_utc,
                                            runtime,
                                            client,
                                            timezone_name,
                                        );
                                    }
                                    return Ok(DbapiOutcome::NonQuery(affected));
                                }
                                Err(e)
                                    if attempt == 0
                                        && !*in_tx
                                        && is_pg_stale_plan_err(&e) =>
                                {
                                    stmts.clear();
                                    let entry = PgSessionCore::prepare_and_cache(
                                        runtime,
                                        client,
                                        stmts,
                                        sql,
                                        PgSqlMode::Dbapi,
                                        oids_slice,
                                        None,
                                        false,
                                        in_tx,
                                        tx_aborted,
                                        io_errored,
                                        false,
                                    )
                                    .map_err(|_| PgExecErr::Pg(e))?;
                                    cur_stmt = entry.stmt.clone();
                                    cur_col_meta = Arc::clone(&entry.col_meta);
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                        } else {
                            let query_res = if let Some(ctrl_sql) = ctrl {
                                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.query(&cur_stmt, param_slice),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                q_res
                            } else {
                                runtime.block_on(client.query(&cur_stmt, param_slice))
                            };
                            match query_res {
                                Ok(pg_rows) => {
                                    if is_set_tz {
                                        if *in_tx {
                                            *tz_changed_in_tx = true;
                                        }
                                        refresh_pg_timezone(
                                            &self.tz_is_utc,
                                            runtime,
                                            client,
                                            timezone_name,
                                        );
                                    }
                                    return Ok(DbapiOutcome::Rows(cur_col_meta, pg_rows));
                                }
                                Err(e)
                                    if attempt == 0
                                        && !*in_tx
                                        && is_pg_stale_plan_err(&e) =>
                                {
                                    stmts.clear();
                                    let entry = PgSessionCore::prepare_and_cache(
                                        runtime,
                                        client,
                                        stmts,
                                        sql,
                                        PgSqlMode::Dbapi,
                                        oids_slice,
                                        None,
                                        false,
                                        in_tx,
                                        tx_aborted,
                                        io_errored,
                                        false,
                                    )
                                    .map_err(|_| PgExecErr::Pg(e))?;
                                    cur_stmt = entry.stmt.clone();
                                    cur_col_meta = Arc::clone(&entry.col_meta);
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                        }
                    }
                    Err(PgExecErr::Closed)
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            if stmt_keyword_may_change_ddl(kw, sql) || contains_ascii_ignore_case(sql, "set_config")
            {
                self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                if let Ok(mut guard) = self.inner.lock()
                    && guard.in_tx
                {
                    guard.ddl_changed_in_tx = true;
                }
            }

            match outcome {
                DbapiOutcome::NonQuery(affected) => Ok((PyList::empty(py), None, affected as i64)),
                DbapiOutcome::Rows(col_meta, pg_rows) => {
                    decode_pg_dbapi_rows(py, self, &pg_rows, col_meta, use_tz, tz, text_loader)
                }
                DbapiOutcome::TextRows(col_meta, col_types, msgs) => {
                    decode_pg_text_rows(py, msgs, col_meta, col_types, use_tz, tz, text_loader)
                }
            }
        }

        fn suspend_autocommit_for_batch(&self, py: Python<'_>, sql: &str) -> PyResult<bool> {
            if super::is_pg_transaction_control_batch(sql) {
                return Ok(false);
            }
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            if !guard.autocommit || guard.in_tx {
                return Ok(false);
            }
            guard.autocommit = false;
            Ok(true)
        }

        #[pyo3(signature = (sql, param_list, client_binding=false))]
        fn dbapi_executemany(
            &self,
            py: Python<'_>,
            sql: &str,
            param_list: &Bound<'_, PyAny>,
            client_binding: bool,
        ) -> PyResult<i64> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            if super::is_pg_transaction_control_batch(sql) {
                for item in param_list.try_iter()? {
                    self.dbapi_execute(py, sql, Some(&item?), false, None, None, client_binding)?;
                }
                return Ok(0);
            }
            let mut rows_py: Vec<Bound<'_, PySequence>> = Vec::new();
            let mut slot_hints: Vec<Option<u32>> = Vec::new();
            let mut needs_per_row_types = false;
            let mut expected_len: Option<usize> = None;

            for item in param_list.try_iter()? {
                let row_p = item?;
                let seq = row_p.cast_into::<PySequence>()?;
                let row_len = seq.len()?;
                match expected_len {
                    None => {
                        expected_len = Some(row_len);
                        slot_hints.resize(row_len, None);
                    }
                    Some(exp) if exp != row_len => {
                        return Err(PyValueError::new_err("parameter count mismatch"));
                    }
                    Some(_) => {}
                }
                for (i, slot) in slot_hints.iter_mut().enumerate() {
                    let v = seq.get_item(i)?;
                    if v.is_none() {
                        continue;
                    }
                    let oid = infer_pg_param_oid_py(&v, client_binding)?;
                    needs_per_row_types |= *slot.get_or_insert(oid) != oid;
                }
                rows_py.push(seq);
            }

            if rows_py.is_empty() {
                return Ok(0);
            }

            let param_oids: Vec<u32> = slot_hints.into_iter().map(|h| h.unwrap_or(0)).collect();
            let use_prepared = !needs_per_row_types && {
                let guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                guard.should_prepare(sql, PgSqlMode::Dbapi, &param_oids)
            };

            if !use_prepared {
                let (pg_sql, expected_params) = rewrite_django_sql(sql, WireDialect::Postgres);
                let mut all_rows_unnamed: Vec<Vec<(PgUnnamedParam, PgType)>> =
                    Vec::with_capacity(rows_py.len());
                for seq in &rows_py {
                    if seq.len()? != expected_params {
                        return Err(PyValueError::new_err("parameter count mismatch"));
                    }
                    let mut row_params = Vec::with_capacity(expected_params);
                    for i in 0..expected_params {
                        let v = seq.get_item(i)?;
                        row_params.push(bind_pg_dbapi_param_unnamed(py, &v, client_binding)?);
                    }
                    all_rows_unnamed.push(row_params);
                }
                return py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        let autocommit = guard.autocommit;
                        let PgSessionCore {
                            runtime,
                            client,
                            begin_sql,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            pending_savepoint_ops,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let mut total: i64 = 0;
                        for row_params in &all_rows_unnamed {
                            let needs_begin = !autocommit && !*in_tx;
                            let ctrl = build_pg_control_batch(
                                needs_begin,
                                begin_sql,
                                pending_savepoint_ops,
                            );
                            pending_savepoint_ops.clear();
                            let typed_refs: Vec<(&(dyn ToSql + Sync), PgType)> = row_params
                                .iter()
                                .map(|(p, t)| (p as &(dyn ToSql + Sync), t.clone()))
                                .collect();
                            let affected = if let Some(ctrl_sql) = ctrl {
                                let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.execute_typed(&pg_sql, &typed_refs),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                match e_res {
                                    Ok(n) => n,
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                            } else {
                                match runtime.block_on(client.execute_typed(&pg_sql, &typed_refs)) {
                                    Ok(n) => n,
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                            };
                            total += affected as i64;
                        }
                        if !needs_per_row_types {
                            guard.record_unnamed_hit(sql, PgSqlMode::Dbapi, &param_oids);
                        }
                        Ok(total)
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e));
            }

            let (stmt, expected_params) = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let autocommit = guard.autocommit;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        pending_savepoint_ops,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let cur_needs_begin = !autocommit && !*in_tx;
                    let ctrl = build_pg_control_batch(
                        cur_needs_begin,
                        begin_sql,
                        pending_savepoint_ops,
                    );
                    pending_savepoint_ops.clear();
                    let entry = PgSessionCore::prepare_and_cache(
                        runtime,
                        client,
                        stmts,
                        sql,
                        PgSqlMode::Dbapi,
                        &param_oids,
                        ctrl.as_deref(),
                        cur_needs_begin,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        false,
                    )
                    .map_err(|err| match err {
                        Ok((exp, got)) => PgExecErr::ParamCount(exp, got),
                        Err(e) => PgExecErr::Pg(e),
                    })?;
                    Ok((entry.stmt.clone(), entry.expected_params))
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            let mut all_rows_bound: Vec<Vec<PgDbapiBoundParam>> =
                Vec::with_capacity(rows_py.len());
            for seq in &rows_py {
                if seq.len()? != expected_params {
                    return Err(PyValueError::new_err("parameter count mismatch"));
                }
                let mut bound_params = Vec::with_capacity(expected_params);
                for (i, ptype) in stmt.params().iter().enumerate() {
                    let v = seq.get_item(i)?;
                    bound_params.push(bind_pg_dbapi_statement_param(py, &v, ptype)?);
                }
                all_rows_bound.push(bound_params);
            }

            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let autocommit = guard.autocommit;
                let PgSessionCore {
                    runtime,
                    client,
                    begin_sql,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    pending_savepoint_ops,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                let mut total: i64 = 0;
                for bound_params in &all_rows_bound {
                    let needs_begin = !autocommit && !*in_tx;
                    let ctrl =
                        build_pg_control_batch(needs_begin, begin_sql, pending_savepoint_ops);
                    pending_savepoint_ops.clear();
                    let mut stack_refs: [&(dyn ToSql + Sync); super::PG_STACK_PARAM_CAP];
                    let heap_refs: Vec<&(dyn ToSql + Sync)>;
                    let param_slice: &[&(dyn ToSql + Sync)] = if bound_params.is_empty() {
                        &[]
                    } else if bound_params.len() <= super::PG_STACK_PARAM_CAP {
                        stack_refs = [&bound_params[0]; super::PG_STACK_PARAM_CAP];
                        for (dst, src) in stack_refs.iter_mut().zip(bound_params.iter()) {
                            *dst = src;
                        }
                        &stack_refs[..bound_params.len()]
                    } else {
                        heap_refs = bound_params
                            .iter()
                            .map(|b| b as &(dyn ToSql + Sync))
                            .collect();
                        &heap_refs
                    };
                    let affected = if let Some(ctrl_sql) = ctrl {
                        let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.execute(&stmt, param_slice),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        match e_res {
                            Ok(n) => n,
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                    } else {
                        match runtime.block_on(client.execute(&stmt, param_slice)) {
                            Ok(n) => n,
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                    };
                    total += affected as i64;
                }
                Ok(total)
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn exec_sql_flush_batch(&self, py: Python<'_>, sql_list: Vec<String>) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let joined = join_sql_flush_batch(&sql_list);
            if joined.is_empty() {
                return Ok(());
            }
            let clear_stmts = multi_stmt_invalidates_prepared(&joined);
            let ddl_changed = multi_stmt_may_change_ddl(&joined);
            let is_set_tz = super::sql_may_change_timezone("", &joined, true);
            let touches_sp = contains_ascii_ignore_case(&joined, "savepoint");

            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if touches_sp {
                    guard.savepoints_tracked = false;
                    guard.known_savepoints.clear();
                }
                if !guard.in_tx {
                    let ctrl = build_pg_control_batch(
                        false,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        timezone_name,
                        io_errored,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let mut batch = String::with_capacity(begin_sql.len() + joined.len() + 12);
                    batch.push_str(begin_sql);
                    batch.push_str("; ");
                    batch.push_str(&joined);
                    batch.push_str("; COMMIT");
                    let exec_res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.batch_execute(&batch),
                        ));
                        b_res.and(q_res)
                    } else {
                        runtime.block_on(client.batch_execute(&batch))
                    };
                    if let Err(e) = exec_res {
                        if is_pg_fatal_or_transport_err(&e) {
                            *io_errored = true;
                        } else if e.as_db_error().is_some() {
                            let _ = runtime.block_on(client.batch_execute("ROLLBACK"));
                        }
                        return Err(PgExecErr::Pg(e));
                    }
                    if clear_stmts {
                        stmts.clear();
                    }
                    if ddl_changed {
                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                    }
                    if is_set_tz {
                        refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                    }
                    Ok(())
                } else {
                    let ctrl = build_pg_control_batch(
                        false,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        timezone_name,
                        tz_changed_in_tx,
                        ddl_changed_in_tx,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let exec_res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.batch_execute(&joined),
                        ));
                        b_res.and(q_res)
                    } else {
                        runtime.block_on(client.batch_execute(&joined))
                    };
                    if let Err(e) = exec_res {
                        return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                    }
                    if clear_stmts {
                        stmts.clear();
                    }
                    if ddl_changed {
                        self.ddl_epoch.fetch_add(1, Ordering::Relaxed);
                        *ddl_changed_in_tx = true;
                    }
                    if is_set_tz {
                        *tz_changed_in_tx = true;
                        refresh_pg_timezone(&self.tz_is_utc, runtime, client, timezone_name);
                    }
                    Ok(())
                }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn get_delete_safe_flush_metadata(&self, py: Python<'_>) -> PyResult<PgFlushMetadata> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let use_prepared = guard.can_use_prepared_cache();
                let needs_begin = !guard.autocommit && !guard.in_tx;
                let ctrl = build_pg_control_batch(
                    needs_begin,
                    &guard.begin_sql,
                    &guard.pending_savepoint_ops,
                );
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    stmts,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;

                let meta_sqls = [
                    PG_FLUSH_SAFE_TABLES_SQL,
                    PG_FLUSH_FK_EDGES_SQL,
                    PG_FLUSH_TABLE_SEQUENCES_SQL,
                ];
                let (rows_safe, rows_fk, rows_seqs) = if use_prepared {
                    let mut cached: [Option<tokio_postgres::Statement>; 3] = [
                        stmts
                            .get_mut(meta_sqls[0], PgSqlMode::Native, &[])
                            .map(|e| e.stmt.clone()),
                        stmts
                            .get_mut(meta_sqls[1], PgSqlMode::Native, &[])
                            .map(|e| e.stmt.clone()),
                        stmts
                            .get_mut(meta_sqls[2], PgSqlMode::Native, &[])
                            .map(|e| e.stmt.clone()),
                    ];
                    let missing: Vec<usize> = cached
                        .iter()
                        .enumerate()
                        .filter_map(|(i, s)| if s.is_none() { Some(i) } else { None })
                        .collect();
                    let mut pending_ctrl = ctrl;
                    if !missing.is_empty() {
                        if stmts.len() + missing.len() > stmts.max_entries() {
                            let evicted = stmts
                                .evict_to(stmts.max_entries().saturating_sub(missing.len()));
                            drop(evicted);
                        }
                        if let Some(ctrl_sql) = pending_ctrl.take() {
                            match runtime.block_on(client.batch_execute(&ctrl_sql)) {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e,
                                        in_tx,
                                        tx_aborted,
                                        io_errored,
                                    ));
                                }
                            }
                        }
                        let prep_futs: Vec<_> =
                            missing.iter().map(|&idx| client.prepare(meta_sqls[idx])).collect();
                        let prep_res = runtime.block_on(pipeline_all(prep_futs));
                        for (&idx, res) in missing.iter().zip(prep_res.into_iter()) {
                            let st = res.map_err(|e| {
                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                            })?;
                            stmts.insert(meta_sqls[idx], PgSqlMode::Native, &[], st.clone(), 0);
                            cached[idx] = Some(st);
                        }
                    }
                    let [Some(stmt1), Some(stmt2), Some(stmt3)] = cached else {
                        unreachable!("prepared flush metadata statements");
                    };
                    let (q1, (q2, q3)) = if let Some(ctrl_sql) = pending_ctrl {
                        let (b_res, triple) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            pipeline_ordered(
                                client.query(&stmt1, &[]),
                                pipeline_ordered(
                                    client.query(&stmt2, &[]),
                                    client.query(&stmt3, &[]),
                                ),
                            ),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(
                                    e,
                                    in_tx,
                                    tx_aborted,
                                    io_errored,
                                ));
                            }
                        }
                        triple
                    } else {
                        runtime.block_on(pipeline_ordered(
                            client.query(&stmt1, &[]),
                            pipeline_ordered(
                                client.query(&stmt2, &[]),
                                client.query(&stmt3, &[]),
                            ),
                        ))
                    };
                    let r1 =
                        q1.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let r2 =
                        q2.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let r3 =
                        q3.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    (r1, r2, r3)
                } else {
                    let (q1, (q2, q3)) = if let Some(ctrl_sql) = ctrl {
                        let (b_res, triple) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            pipeline_ordered(
                                client.query_typed(PG_FLUSH_SAFE_TABLES_SQL, &[]),
                                pipeline_ordered(
                                    client.query_typed(PG_FLUSH_FK_EDGES_SQL, &[]),
                                    client.query_typed(PG_FLUSH_TABLE_SEQUENCES_SQL, &[]),
                                ),
                            ),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(
                                    e,
                                    in_tx,
                                    tx_aborted,
                                    io_errored,
                                ));
                            }
                        }
                        triple
                    } else {
                        runtime.block_on(pipeline_ordered(
                            client.query_typed(PG_FLUSH_SAFE_TABLES_SQL, &[]),
                            pipeline_ordered(
                                client.query_typed(PG_FLUSH_FK_EDGES_SQL, &[]),
                                client.query_typed(PG_FLUSH_TABLE_SEQUENCES_SQL, &[]),
                            ),
                        ))
                    };
                    let r1 =
                        q1.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let r2 =
                        q2.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    let r3 =
                        q3.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                    (r1, r2, r3)
                };

                let mut safe_tables = Vec::with_capacity(rows_safe.len());
                for row in &rows_safe {
                    let is_safe: bool = row.get(1);
                    if is_safe {
                        safe_tables.push(row.get::<_, String>(0));
                    }
                }
                let mut fk_edges = Vec::with_capacity(rows_fk.len());
                for row in &rows_fk {
                    fk_edges.push((row.get::<_, String>(0), row.get::<_, String>(1)));
                }
                let mut table_seqs = Vec::with_capacity(rows_seqs.len());
                for row in &rows_seqs {
                    table_seqs.push((
                        row.get::<_, String>(0),
                        row.get::<_, String>(1),
                        row.get::<_, String>(2),
                        row.get::<_, i64>(3),
                        row.get::<_, u32>(4),
                    ));
                }
                Ok((safe_tables, fk_edges, table_seqs))
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn check_nonempty_tables(
            &self,
            py: Python<'_>,
            tables: Vec<String>,
        ) -> PyResult<Vec<bool>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            if tables.is_empty() {
                return Ok(Vec::new());
            }
            let (flags, _) = py
                .detach(|| self.run_flush_state_check(&tables, &[]))
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            Ok(flags)
        }

        fn check_advanced_sequences(
            &self,
            py: Python<'_>,
            sequences: Vec<PgSeqCheckSpec>,
        ) -> PyResult<Vec<bool>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            if sequences.is_empty() {
                return Ok(Vec::new());
            }
            let (_, flags) = py
                .detach(|| self.run_flush_state_check(&[], &sequences))
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            Ok(flags)
        }

        fn check_flush_state(
            &self,
            py: Python<'_>,
            tables: Vec<String>,
            sequences: Vec<PgSeqCheckSpec>,
        ) -> PyResult<(Vec<bool>, Vec<bool>)> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            if tables.is_empty() && sequences.is_empty() {
                return Ok((Vec::new(), Vec::new()));
            }
            py.detach(|| self.run_flush_state_check(&tables, &sequences))
                .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[pyo3(signature = (table_name, default_am="btree", index_suffix="idx", exclude_not_null=false))]
        fn introspect_constraints<'py>(
            &self,
            py: Python<'py>,
            table_name: &str,
            default_am: &str,
            index_suffix: &str,
            exclude_not_null: bool,
        ) -> PyResult<Bound<'py, PyDict>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            const TEXT_OID_1: &[u32] = &[25];
            const TEXT_OID_2: &[u32] = &[25, 25];

            let (con_rows, idx_rows) = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let use_prepared = guard.can_use_prepared_cache();
                    let needs_begin = !guard.autocommit && !guard.in_tx;
                    let ctrl = build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;

                    if use_prepared {
                        let s1 = stmts
                            .get_mut(PG_INTROSPECT_CONSTRAINTS_SQL, PgSqlMode::Native, TEXT_OID_1)
                            .map(|e| e.stmt.clone());
                        let s2 = stmts
                            .get_mut(PG_INTROSPECT_INDEXES_SQL, PgSqlMode::Native, TEXT_OID_2)
                            .map(|e| e.stmt.clone());
                        let (stmt1, stmt2, pending_ctrl) = match (s1, s2) {
                            (Some(a), Some(b)) => (a, b, ctrl),
                            (opt_a, opt_b) => {
                                let needed = usize::from(opt_a.is_none()) + usize::from(opt_b.is_none());
                                if stmts.len() + needed > stmts.max_entries() {
                                    let evicted = stmts
                                        .evict_to(stmts.max_entries().saturating_sub(needed));
                                    drop(evicted);
                                }
                                if let Some(ctrl_sql) = ctrl {
                                    match runtime.block_on(client.batch_execute(&ctrl_sql)) {
                                        Ok(()) => {
                                            if needs_begin {
                                                *in_tx = true;
                                            }
                                        }
                                        Err(e) => {
                                            return Err(record_pg_query_err(
                                                e, in_tx, tx_aborted, io_errored,
                                            ));
                                        }
                                    }
                                }
                                let (a, b) = match (opt_a, opt_b) {
                                    (None, None) => {
                                        let (p1, p2) = runtime.block_on(pipeline_ordered(
                                            client.prepare_typed(
                                                PG_INTROSPECT_CONSTRAINTS_SQL,
                                                &[PgType::TEXT],
                                            ),
                                            client.prepare_typed(
                                                PG_INTROSPECT_INDEXES_SQL,
                                                &[PgType::TEXT, PgType::TEXT],
                                            ),
                                        ));
                                        let st1 = p1.map_err(|e| {
                                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                        })?;
                                        let st2 = p2.map_err(|e| {
                                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                        })?;
                                        stmts.insert(
                                            PG_INTROSPECT_CONSTRAINTS_SQL,
                                            PgSqlMode::Native,
                                            TEXT_OID_1,
                                            st1.clone(),
                                            1,
                                        );
                                        stmts.insert(
                                            PG_INTROSPECT_INDEXES_SQL,
                                            PgSqlMode::Native,
                                            TEXT_OID_2,
                                            st2.clone(),
                                            2,
                                        );
                                        (st1, st2)
                                    }
                                    (None, Some(b)) => {
                                        let st1 = runtime
                                            .block_on(client.prepare_typed(
                                                PG_INTROSPECT_CONSTRAINTS_SQL,
                                                &[PgType::TEXT],
                                            ))
                                            .map_err(|e| {
                                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                            })?;
                                        stmts.insert(
                                            PG_INTROSPECT_CONSTRAINTS_SQL,
                                            PgSqlMode::Native,
                                            TEXT_OID_1,
                                            st1.clone(),
                                            1,
                                        );
                                        (st1, b)
                                    }
                                    (Some(a), None) => {
                                        let st2 = runtime
                                            .block_on(client.prepare_typed(
                                                PG_INTROSPECT_INDEXES_SQL,
                                                &[PgType::TEXT, PgType::TEXT],
                                            ))
                                            .map_err(|e| {
                                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                            })?;
                                        stmts.insert(
                                            PG_INTROSPECT_INDEXES_SQL,
                                            PgSqlMode::Native,
                                            TEXT_OID_2,
                                            st2.clone(),
                                            2,
                                        );
                                        (a, st2)
                                    }
                                    (Some(a), Some(b)) => (a, b),
                                };
                                (a, b, None)
                            }
                        };
                        let p1: [&(dyn ToSql + Sync); 1] = [&table_name];
                        let p2: [&(dyn ToSql + Sync); 2] = [&default_am, &table_name];
                        let (q1, q2) = if let Some(ctrl_sql) = pending_ctrl {
                            let (b_res, pair) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                pipeline_ordered(
                                    client.query(&stmt1, &p1),
                                    client.query(&stmt2, &p2),
                                ),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            pair
                        } else {
                            runtime.block_on(pipeline_ordered(
                                client.query(&stmt1, &p1),
                                client.query(&stmt2, &p2),
                            ))
                        };
                        let r1 = q1.map_err(|e| {
                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                        })?;
                        let r2 = q2.map_err(|e| {
                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                        })?;
                        Ok((r1, r2))
                    } else {
                        let p1: [(&(dyn ToSql + Sync), PgType); 1] = [(&table_name, PgType::TEXT)];
                        let p2: [(&(dyn ToSql + Sync), PgType); 2] =
                            [(&default_am, PgType::TEXT), (&table_name, PgType::TEXT)];
                        let (q1, q2) = if let Some(ctrl_sql) = ctrl {
                            let (b_res, pair) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                pipeline_ordered(
                                    client.query_typed(PG_INTROSPECT_CONSTRAINTS_SQL, &p1),
                                    client.query_typed(PG_INTROSPECT_INDEXES_SQL, &p2),
                                ),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            pair
                        } else {
                            runtime.block_on(pipeline_ordered(
                                client.query_typed(PG_INTROSPECT_CONSTRAINTS_SQL, &p1),
                                client.query_typed(PG_INTROSPECT_INDEXES_SQL, &p2),
                            ))
                        };
                        let r1 = q1.map_err(|e| {
                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                        })?;
                        let r2 = q2.map_err(|e| {
                            record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                        })?;
                        Ok((r1, r2))
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            let constraints = PyDict::new(py);
            let mut seen_constraints: HashSet<String> = HashSet::with_capacity(con_rows.len());
            for row in &con_rows {
                let conname: String = row.get(0);
                let columns: Vec<Option<String>> = row.get(1);
                let kind: String = row.get(2);
                if exclude_not_null && kind == "n" {
                    continue;
                }
                let used_cols: Option<String> = row.get(3);
                let options: Option<Vec<Option<String>>> = row.get(4);

                let entry = PyDict::new(py);
                entry.set_item("columns", opt_str_slice_to_py_list(py, &columns)?)?;
                entry.set_item("primary_key", kind == "p")?;
                entry.set_item("unique", kind == "p" || kind == "u")?;
                if kind == "f" {
                    if let Some(ref uc) = used_cols {
                        if let Some((ref_tbl, ref_col)) = uc.split_once('.') {
                            entry.set_item("foreign_key", (ref_tbl, ref_col))?;
                        } else {
                            entry.set_item("foreign_key", (uc.as_str(),))?;
                        }
                    } else {
                        entry.set_item("foreign_key", py.None())?;
                    }
                } else {
                    entry.set_item("foreign_key", py.None())?;
                }
                entry.set_item("check", kind == "c")?;
                entry.set_item("index", false)?;
                entry.set_item("definition", py.None())?;
                match options {
                    Some(ref opts) => {
                        entry.set_item("options", opt_str_slice_to_py_list(py, opts)?)?;
                    }
                    None => entry.set_item("options", py.None())?,
                }
                constraints.set_item(&conname, entry)?;
                seen_constraints.insert(conname);
            }

            for row in &idx_rows {
                let index_name: String = row.get(0);
                if seen_constraints.contains(&index_name) {
                    continue;
                }
                let columns: Option<Vec<Option<String>>> = row.get(1);
                let unique: bool = row.get(2);
                let primary: bool = row.get(3);
                let orders: Option<Vec<Option<String>>> = row.get(4);
                let type_: Option<String> = row.get(5);
                let definition: Option<String> = row.get(6);
                let options: Option<Vec<Option<String>>> = row.get(7);

                let basic_index = type_.as_deref() == Some(default_am)
                    && !index_name.ends_with("_btree")
                    && options.is_none();

                let cols_py = match columns.as_deref() {
                    None | Some([None]) => PyList::empty(py),
                    Some(slice) => opt_str_slice_to_py_list(py, slice)?,
                };
                let orders_py = match orders.as_deref() {
                    None | Some([None]) => PyList::empty(py),
                    Some(slice) => opt_str_slice_to_py_list(py, slice)?,
                };

                let entry = PyDict::new(py);
                entry.set_item("columns", cols_py)?;
                entry.set_item("orders", orders_py)?;
                entry.set_item("primary_key", primary)?;
                entry.set_item("unique", unique)?;
                entry.set_item("foreign_key", py.None())?;
                entry.set_item("check", false)?;
                entry.set_item("index", true)?;
                if basic_index {
                    entry.set_item("type", index_suffix)?;
                } else {
                    match type_ {
                        Some(ref t) => entry.set_item("type", t.as_str())?,
                        None => entry.set_item("type", py.None())?,
                    }
                }
                match definition {
                    Some(ref d) => entry.set_item("definition", d.as_str())?,
                    None => entry.set_item("definition", py.None())?,
                }
                match options {
                    Some(ref opts) => {
                        entry.set_item("options", opt_str_slice_to_py_list(py, opts)?)?;
                    }
                    None => entry.set_item("options", py.None())?,
                }
                constraints.set_item(&index_name, entry)?;
            }

            Ok(constraints)
        }

        fn introspect_table_list(
            &self,
            py: Python<'_>,
        ) -> PyResult<Vec<(String, String, Option<String>)>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let use_prepared = guard.can_use_prepared_cache();
                let needs_begin = !guard.autocommit && !guard.in_tx;
                let ctrl = build_pg_control_batch(
                    needs_begin,
                    &guard.begin_sql,
                    &guard.pending_savepoint_ops,
                );
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    stmts,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;

                let rows = if use_prepared {
                    let cached = stmts
                        .get_mut(PG_INTROSPECT_TABLE_LIST_SQL, PgSqlMode::Native, &[])
                        .map(|e| e.stmt.clone());
                    let (stmt, pending_ctrl) = match cached {
                        Some(s) => (s, ctrl),
                        None => {
                            if stmts.len() >= stmts.max_entries() {
                                let evicted =
                                    stmts.evict_to(stmts.max_entries().saturating_sub(1));
                                drop(evicted);
                            }
                            let s = if let Some(ctrl_sql) = ctrl {
                                let (b_res, p_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.prepare(PG_INTROSPECT_TABLE_LIST_SQL),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                p_res.map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                            } else {
                                runtime
                                    .block_on(client.prepare(PG_INTROSPECT_TABLE_LIST_SQL))
                                    .map_err(|e| {
                                        record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                    })?
                            };
                            stmts.insert(
                                PG_INTROSPECT_TABLE_LIST_SQL,
                                PgSqlMode::Native,
                                &[],
                                s.clone(),
                                0,
                            );
                            (s, None)
                        }
                    };
                    let q_res = if let Some(ctrl_sql) = pending_ctrl {
                        let (b_res, q) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.query(&stmt, &[]),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        q
                    } else {
                        runtime.block_on(client.query(&stmt, &[]))
                    };
                    q_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?
                } else {
                    let q_res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, q) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.query_typed(PG_INTROSPECT_TABLE_LIST_SQL, &[]),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        q
                    } else {
                        runtime.block_on(client.query_typed(PG_INTROSPECT_TABLE_LIST_SQL, &[]))
                    };
                    q_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?
                };

                let mut out = Vec::with_capacity(rows.len());
                for row in &rows {
                    out.push((
                        row.get::<_, String>(0),
                        row.get::<_, String>(1),
                        row.get::<_, Option<String>>(2),
                    ));
                }
                Ok(out)
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[pyo3(signature = (include_views=false))]
        fn introspect_table_names(
            &self,
            py: Python<'_>,
            include_views: bool,
        ) -> PyResult<Vec<String>> {
            let entries = self.introspect_table_list(py)?;
            let mut names: Vec<String> = entries
                .into_iter()
                .filter(|(_, kind, _)| include_views || kind == "t")
                .map(|(name, _, _)| name)
                .collect();
            names.sort();
            Ok(names)
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_with_relations<'py>(
            &self,
            py: Python<'py>,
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
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models_with_relations(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                base_attnames,
                base_coercions,
                base_use_inline,
                relations,
            )
        }

        fn exec_values<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_values(py, &pg_rows, field_names, col_coercions)
        }

        fn exec_values_list<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            flat: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
        }

        fn exec_count(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<i64>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let pg_rows = guard.query_wire_rows(sql, &wire_params)?;
                Ok(decode_pg_count(&pg_rows))
            }) {
                Ok(v) => Ok(v),
                Err(e) => pg_wire_err_to_py_opt(py, e),
            }
        }

        fn exec_exists(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<bool>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let pg_rows = guard.query_wire_rows(sql, &wire_params)?;
                Ok(Some(!pg_rows.is_empty()))
            }) {
                Ok(v) => Ok(v),
                Err(e) => pg_wire_err_to_py_opt(py, e),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_aggregate<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            aliases: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            empty_defaults: &Bound<'py, PyTuple>,
        ) -> PyResult<Option<Bound<'py, PyDict>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            let col_count = aliases.len();
            let mut cache = WirePyCache::new(py)?;
            let out_dict = PyDict::new(py);
            unsafe {
                match pg_rows.first() {
                    None => {
                        for idx in 0..col_count {
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                            ) != 0
                            {
                                return Ok(None);
                            }
                        }
                    }
                    Some(row) => {
                        for idx in 0..col_count {
                            let coercion =
                                col_coercions.get(idx).copied().unwrap_or(COERCE_NONE);
                            let Ok(val) = row.decode_cell(py, idx, coercion, &mut cache) else {
                                if PyErr::occurred(py) {
                                    let _ = PyErr::take(py);
                                }
                                return Ok(None);
                            };
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                val.as_ptr(),
                            ) != 0
                            {
                                return Ok(None);
                            }
                        }
                    }
                }
            }
            Ok(Some(out_dict))
        }

        #[pyo3(signature = (sql, params, returning_single=false))]
        fn exec_write<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            returning_single: bool,
        ) -> PyResult<Option<(i64, Py<PyAny>)>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            enum WriteOutcome {
                Fallback,
                Affected(u64),
                Returning(Vec<PgRow>),
            }
            let param_oids = infer_wire_param_oids_inline(&wire_params);
            let oids_slice = param_oids.as_slice();
            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    if !guard.should_prepare(sql, PgSqlMode::Django, oids_slice) {
                        let (pg_sql, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                        if count != wire_params.len() {
                            return Ok(WriteOutcome::Fallback);
                        }
                        let encoded = if wire_params.is_empty() {
                            Vec::new()
                        } else {
                            let Ok(enc) = encode_wire_params_unnamed(&wire_params) else {
                                return Ok(WriteOutcome::Fallback);
                            };
                            enc
                        };
                        let typed_refs: Vec<(&(dyn ToSql + Sync), PgType)> = encoded
                            .iter()
                            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
                            .collect();
                        let autocommit = guard.autocommit;
                        let exec_needs_begin = !autocommit && !guard.in_tx;
                        let exec_ctrl = build_pg_control_batch(
                            exec_needs_begin,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore {
                            runtime,
                            client,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            ..
                        } = &mut *guard;
                        let Some(client) = client.as_ref() else {
                            return Ok(WriteOutcome::Fallback);
                        };
                        if returning_single {
                            let q_res = if let Some(ctrl_sql) = exec_ctrl {
                                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.query_typed(&pg_sql, &typed_refs),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if exec_needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                q_res
                            } else {
                                runtime.block_on(client.query_typed(&pg_sql, &typed_refs))
                            };
                            let rows = match q_res {
                                Ok(r) => r,
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            };
                            guard.record_unnamed_hit(sql, PgSqlMode::Django, oids_slice);
                            return Ok(WriteOutcome::Returning(rows));
                        } else {
                            let e_res = if let Some(ctrl_sql) = exec_ctrl {
                                let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.execute_typed(&pg_sql, &typed_refs),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if exec_needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                e_res
                            } else {
                                runtime.block_on(client.execute_typed(&pg_sql, &typed_refs))
                            };
                            let affected = match e_res {
                                Ok(a) => a,
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            };
                            guard.record_unnamed_hit(sql, PgSqlMode::Django, oids_slice);
                            return Ok(WriteOutcome::Affected(affected));
                        }
                    }
                    let autocommit = guard.autocommit;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        pending_savepoint_ops,
                        ..
                    } = &mut *guard;
                    let Some(client) = client.as_ref() else {
                        return Ok(WriteOutcome::Fallback);
                    };
                    let entry = if stmts.contains(sql, PgSqlMode::Django, oids_slice) {
                        stmts
                            .get_mut(sql, PgSqlMode::Django, oids_slice)
                            .expect("present")
                    } else {
                        let cur_needs_begin = !autocommit && !*in_tx;
                        let ctrl = build_pg_control_batch(
                            cur_needs_begin,
                            begin_sql,
                            pending_savepoint_ops,
                        );
                        pending_savepoint_ops.clear();
                        match PgSessionCore::prepare_and_cache(
                            runtime,
                            client,
                            stmts,
                            sql,
                            PgSqlMode::Django,
                            oids_slice,
                            ctrl.as_deref(),
                            cur_needs_begin,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            false,
                        ) {
                            Ok(e) => e,
                            Err(Ok(_)) => return Ok(WriteOutcome::Fallback),
                            Err(Err(e)) if !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                                stmts.clear();
                                let retry_begin = !autocommit && !*in_tx;
                                let retry_ctrl = build_pg_control_batch(
                                    retry_begin,
                                    begin_sql,
                                    pending_savepoint_ops,
                                );
                                pending_savepoint_ops.clear();
                                match PgSessionCore::prepare_and_cache(
                                    runtime,
                                    client,
                                    stmts,
                                    sql,
                                    PgSqlMode::Django,
                                    oids_slice,
                                    retry_ctrl.as_deref(),
                                    retry_begin,
                                    in_tx,
                                    tx_aborted,
                                    io_errored,
                                    false,
                                ) {
                                    Ok(e) => e,
                                    Err(Ok(_)) => return Ok(WriteOutcome::Fallback),
                                    Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                                }
                            }
                            Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                        }
                    };
                    if entry.expected_params != wire_params.len() {
                        return Ok(WriteOutcome::Fallback);
                    }
                    if returning_single && entry.has_text_fallback_cols {
                        return Ok(WriteOutcome::Fallback);
                    }
                    let stmt_ref = &entry.stmt;
                    if wire_params.is_empty() {
                        let exec_needs_begin = !autocommit && !*in_tx;
                        let exec_ctrl = build_pg_control_batch(
                            exec_needs_begin,
                            begin_sql,
                            pending_savepoint_ops,
                        );
                        pending_savepoint_ops.clear();
                        if returning_single {
                            let rows = if let Some(ctrl_sql) = exec_ctrl {
                                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.query(stmt_ref, &[]),
                                ));
                                match b_res {
                                    Ok(()) => {
                                        if exec_needs_begin {
                                            *in_tx = true;
                                        }
                                    }
                                    Err(e) => {
                                        return Err(record_pg_query_err(
                                            e, in_tx, tx_aborted, io_errored,
                                        ));
                                    }
                                }
                                q_res.map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                            } else {
                                runtime
                                    .block_on(client.query(stmt_ref, &[]))
                                    .map_err(|e| {
                                        record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                    })?
                            };
                            return Ok(WriteOutcome::Returning(rows));
                        }
                        let affected = if let Some(ctrl_sql) = exec_ctrl {
                            let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.execute(stmt_ref, &[]),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if exec_needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            e_res.map_err(|e| {
                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                            })?
                        } else {
                            runtime
                                .block_on(client.execute(stmt_ref, &[]))
                                .map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                        };
                        return Ok(WriteOutcome::Affected(affected));
                    }
                    let Ok(bound) = bind_pg_params(&wire_params, stmt_ref.params()) else {
                        return Ok(WriteOutcome::Fallback);
                    };
                    let exec_needs_begin = !autocommit && !*in_tx;
                    let exec_ctrl = build_pg_control_batch(
                        exec_needs_begin,
                        begin_sql,
                        pending_savepoint_ops,
                    );
                    pending_savepoint_ops.clear();
                    let mut stack_refs: [&(dyn ToSql + Sync); super::PG_STACK_PARAM_CAP];
                    let heap_refs: Vec<&(dyn ToSql + Sync)>;
                    let param_slice: &[&(dyn ToSql + Sync)] =
                        if bound.len() <= super::PG_STACK_PARAM_CAP {
                            stack_refs = [&bound[0]; super::PG_STACK_PARAM_CAP];
                            for (dst, src) in stack_refs.iter_mut().zip(bound.iter()) {
                                *dst = src;
                            }
                            &stack_refs[..bound.len()]
                        } else {
                            heap_refs = bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
                            &heap_refs
                        };
                    if returning_single {
                        let rows = if let Some(ctrl_sql) = exec_ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.query(stmt_ref, param_slice),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if exec_needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            q_res.map_err(|e| {
                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                            })?
                        } else {
                            runtime
                                .block_on(client.query(stmt_ref, param_slice))
                                .map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                        };
                        Ok(WriteOutcome::Returning(rows))
                    } else {
                        let affected = if let Some(ctrl_sql) = exec_ctrl {
                            let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.execute(stmt_ref, param_slice),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if exec_needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            e_res.map_err(|e| {
                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                            })?
                        } else {
                            runtime
                                .block_on(client.execute(stmt_ref, param_slice))
                                .map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                        };
                        Ok(WriteOutcome::Affected(affected))
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            match outcome {
                WriteOutcome::Fallback => Ok(None),
                WriteOutcome::Affected(affected) => Ok(Some((affected as i64, py.None()))),
                WriteOutcome::Returning(rows) => {
                    let ret_val = match rows.first() {
                        Some(row) => decode_pg_dbapi_cell(py, row, 0, false, None, None)?.unbind(),
                        None => py.None(),
                    };
                    Ok(Some((rows.len() as i64, ret_val)))
                }
            }
        }

        fn exec_write_returning<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            enum WriteRetOutcome {
                Fallback,
                Rows(Vec<PgRow>),
            }
            let param_oids = infer_wire_param_oids_inline(&wire_params);
            let oids_slice = param_oids.as_slice();
            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    if !guard.should_prepare(sql, PgSqlMode::Django, oids_slice) {
                        let (pg_sql, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                        if count != wire_params.len() {
                            return Ok(WriteRetOutcome::Fallback);
                        }
                        let encoded = if wire_params.is_empty() {
                            Vec::new()
                        } else {
                            let Ok(enc) = encode_wire_params_unnamed(&wire_params) else {
                                return Ok(WriteRetOutcome::Fallback);
                            };
                            enc
                        };
                        let typed_refs: Vec<(&(dyn ToSql + Sync), PgType)> = encoded
                            .iter()
                            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
                            .collect();
                        let autocommit = guard.autocommit;
                        let exec_needs_begin = !autocommit && !guard.in_tx;
                        let exec_ctrl = build_pg_control_batch(
                            exec_needs_begin,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore {
                            runtime,
                            client,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            ..
                        } = &mut *guard;
                        let Some(client) = client.as_ref() else {
                            return Ok(WriteRetOutcome::Fallback);
                        };
                        let q_res = if let Some(ctrl_sql) = exec_ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.query_typed(&pg_sql, &typed_refs),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if exec_needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            q_res
                        } else {
                            runtime.block_on(client.query_typed(&pg_sql, &typed_refs))
                        };
                        let rows = match q_res {
                            Ok(r) => r,
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        };
                        guard.record_unnamed_hit(sql, PgSqlMode::Django, oids_slice);
                        return Ok(WriteRetOutcome::Rows(rows));
                    }
                    let autocommit = guard.autocommit;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        pending_savepoint_ops,
                        ..
                    } = &mut *guard;
                    let Some(client) = client.as_ref() else {
                        return Ok(WriteRetOutcome::Fallback);
                    };
                    let entry = if stmts.contains(sql, PgSqlMode::Django, oids_slice) {
                        stmts
                            .get_mut(sql, PgSqlMode::Django, oids_slice)
                            .expect("present")
                    } else {
                        let cur_needs_begin = !autocommit && !*in_tx;
                        let ctrl = build_pg_control_batch(
                            cur_needs_begin,
                            begin_sql,
                            pending_savepoint_ops,
                        );
                        pending_savepoint_ops.clear();
                        match PgSessionCore::prepare_and_cache(
                            runtime,
                            client,
                            stmts,
                            sql,
                            PgSqlMode::Django,
                            oids_slice,
                            ctrl.as_deref(),
                            cur_needs_begin,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            false,
                        ) {
                            Ok(e) => e,
                            Err(Ok(_)) => return Ok(WriteRetOutcome::Fallback),
                            Err(Err(e)) if !*in_tx && is_pg_stale_plan_or_prepare_err(&e) => {
                                stmts.clear();
                                let retry_begin = !autocommit && !*in_tx;
                                let retry_ctrl = build_pg_control_batch(
                                    retry_begin,
                                    begin_sql,
                                    pending_savepoint_ops,
                                );
                                pending_savepoint_ops.clear();
                                match PgSessionCore::prepare_and_cache(
                                    runtime,
                                    client,
                                    stmts,
                                    sql,
                                    PgSqlMode::Django,
                                    oids_slice,
                                    retry_ctrl.as_deref(),
                                    retry_begin,
                                    in_tx,
                                    tx_aborted,
                                    io_errored,
                                    false,
                                ) {
                                    Ok(e) => e,
                                    Err(Ok(_)) => return Ok(WriteRetOutcome::Fallback),
                                    Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                                }
                            }
                            Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                        }
                    };
                    if entry.expected_params != wire_params.len() || entry.has_text_fallback_cols {
                        return Ok(WriteRetOutcome::Fallback);
                    }
                    let stmt_ref = &entry.stmt;
                    if wire_params.is_empty() {
                        let exec_needs_begin = !autocommit && !*in_tx;
                        let exec_ctrl = build_pg_control_batch(
                            exec_needs_begin,
                            begin_sql,
                            pending_savepoint_ops,
                        );
                        pending_savepoint_ops.clear();
                        let rows = if let Some(ctrl_sql) = exec_ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.query(stmt_ref, &[]),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if exec_needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            q_res.map_err(|e| {
                                record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                            })?
                        } else {
                            runtime
                                .block_on(client.query(stmt_ref, &[]))
                                .map_err(|e| {
                                    record_pg_query_err(e, in_tx, tx_aborted, io_errored)
                                })?
                        };
                        return Ok(WriteRetOutcome::Rows(rows));
                    }
                    let Ok(bound) = bind_pg_params(&wire_params, stmt_ref.params()) else {
                        return Ok(WriteRetOutcome::Fallback);
                    };
                    let exec_needs_begin = !autocommit && !*in_tx;
                    let exec_ctrl = build_pg_control_batch(
                        exec_needs_begin,
                        begin_sql,
                        pending_savepoint_ops,
                    );
                    pending_savepoint_ops.clear();
                    let mut stack_refs: [&(dyn ToSql + Sync); super::PG_STACK_PARAM_CAP];
                    let heap_refs: Vec<&(dyn ToSql + Sync)>;
                    let param_slice: &[&(dyn ToSql + Sync)] =
                        if bound.len() <= super::PG_STACK_PARAM_CAP {
                            stack_refs = [&bound[0]; super::PG_STACK_PARAM_CAP];
                            for (dst, src) in stack_refs.iter_mut().zip(bound.iter()) {
                                *dst = src;
                            }
                            &stack_refs[..bound.len()]
                        } else {
                            heap_refs = bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
                            &heap_refs
                        };
                    let rows = if let Some(ctrl_sql) = exec_ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.query(stmt_ref, param_slice),
                        ));
                        match b_res {
                            Ok(()) => {
                                if exec_needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        q_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?
                    } else {
                        runtime
                            .block_on(client.query(stmt_ref, param_slice))
                            .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?
                    };
                    Ok(WriteRetOutcome::Rows(rows))
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            match outcome {
                WriteRetOutcome::Fallback => Ok(None),
                WriteRetOutcome::Rows(rows) => {
                    match hydrate_pg_rows_to_values_list(py, &rows, col_coercions, false)? {
                        Some(list) => Ok(Some(list)),
                        None => Err(PyRuntimeError::new_err(
                            "failed to decode PostgreSQL RETURNING row",
                        )),
                    }
                }
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_with_key<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<(Bound<'py, PyList>, Bound<'py, PyList>)>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models_with_key(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        fn exec_write_batch<'py>(
            &self,
            py: Python<'py>,
            statements: &Bound<'py, PyList>,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let mut parsed: Vec<super::AsyncBatchStmt> = Vec::with_capacity(statements.len());
            let mut coercions_per_stmt: Vec<Option<Vec<u8>>> = Vec::with_capacity(statements.len());
            for item in statements.iter() {
                let Ok(tup) = item.cast_into::<PyTuple>() else {
                    return Ok(None);
                };
                if tup.len() != 3 {
                    return Ok(None);
                }
                let sql_str: String = tup.get_item(0)?.extract()?;
                let params_any = tup.get_item(1)?;
                let Ok(params_tup) = params_any.cast_into::<PyTuple>() else {
                    return Ok(None);
                };
                let Ok(wire_params) = extract_wire_params(&params_tup) else {
                    return Ok(None);
                };
                let coerc_any = tup.get_item(2)?;
                let coerc_opt: Option<Vec<u8>> = if coerc_any.is_none() {
                    None
                } else {
                    Some(coerc_any.extract::<Vec<u8>>()?)
                };
                parsed.push(super::AsyncBatchStmt {
                    sql: sql_str,
                    params: wire_params,
                    want_rows: coerc_opt.is_some(),
                });
                coercions_per_stmt.push(coerc_opt);
            }
            let outcome: Option<Vec<super::AsyncBatchResult>> = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let mut out = Vec::with_capacity(parsed.len());
                    for stmt_spec in &parsed {
                        match guard
                            .exec_wire_write_step(&stmt_spec.sql, &stmt_spec.params, stmt_spec.want_rows)
                            .map_err(PgExecErr::Pg)?
                        {
                            super::AsyncWriteOutcome::Fallback => return Ok(None),
                            super::AsyncWriteOutcome::Affected(n) => {
                                out.push(super::AsyncBatchResult::Affected(n));
                            }
                            super::AsyncWriteOutcome::Returning(rows) => {
                                out.push(super::AsyncBatchResult::Rows(rows));
                            }
                        }
                    }
                    Ok(Some(out))
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Some(results) = outcome else {
                return Ok(None);
            };
            let out_list = PyList::empty(py);
            for (res, coerc_opt) in results.into_iter().zip(coercions_per_stmt) {
                match (res, coerc_opt) {
                    (super::AsyncBatchResult::Affected(n), _) => {
                        let pair = PyTuple::new(
                            py,
                            [(n as i64).into_pyobject(py)?.into_any(), py.None().into_bound(py)],
                        )?;
                        out_list.append(pair)?;
                    }
                    (super::AsyncBatchResult::Rows(rows), Some(coercions)) => {
                        let row_count = rows.len() as i64;
                        let Some(py_rows) =
                            hydrate_pg_rows_to_values_list(py, &rows, &coercions, false)?
                        else {
                            return Err(PyRuntimeError::new_err(
                                "failed to decode PostgreSQL RETURNING row",
                            ));
                        };
                        let pair = PyTuple::new(
                            py,
                            [row_count.into_pyobject(py)?.into_any(), py_rows.into_any()],
                        )?;
                        out_list.append(pair)?;
                    }
                    (super::AsyncBatchResult::Rows(rows), None) => {
                        let pair = PyTuple::new(
                            py,
                            [
                                (rows.len() as i64).into_pyobject(py)?.into_any(),
                                py.None().into_bound(py),
                            ],
                        )?;
                        out_list.append(pair)?;
                    }
                }
            }
            Ok(Some(out_list))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (select_sql, select_params, pk_col_idx, update_sql, update_params_prefix, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr))]
        fn exec_select_for_update_and_write<'py>(
            &self,
            py: Python<'py>,
            select_sql: &str,
            select_params: &Bound<'py, PyTuple>,
            pk_col_idx: PgKeyColumns,
            update_sql: Option<&str>,
            update_params_prefix: Option<&Bound<'py, PyTuple>>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<(Bound<'py, PyList>, i64)>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let Ok(sel_wire_params) = extract_wire_params(select_params) else {
                return Ok(None);
            };
            let upd_spec: Option<(String, Vec<super::WireParam>)> =
                match (update_sql, update_params_prefix) {
                    (Some(usql), Some(uparms)) => {
                        let Ok(wp) = extract_wire_params(uparms) else {
                            return Ok(None);
                        };
                        Some((usql.to_owned(), wp))
                    }
                    (Some(usql), None) => Some((usql.to_owned(), Vec::new())),
                    (None, _) => None,
                };
            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let rows = match guard.query_wire_rows(select_sql, &sel_wire_params) {
                        Ok(r) => r,
                        Err(PgWireQueryErr::Pg(e)) => return Err(PgExecErr::Pg(e)),
                        Err(PgWireQueryErr::Fallback(_)) => {
                            return Ok(super::AsyncSelectForUpdateOutcome::Fallback);
                        }
                    };
                    if rows.len() != 1 || upd_spec.is_none() {
                        return Ok(super::AsyncSelectForUpdateOutcome::Done { rows, affected: 0 });
                    }
                    let (upd_sql, upd_prefix) = upd_spec.as_ref().expect("some");
                    let Some(full_upd_params) = pk_col_idx.update_params(&rows[0], upd_prefix)
                    else {
                        return Ok(super::AsyncSelectForUpdateOutcome::Fallback);
                    };
                    match guard
                        .exec_wire_write_step(upd_sql, &full_upd_params, false)
                        .map_err(PgExecErr::Pg)?
                    {
                        super::AsyncWriteOutcome::Fallback => {
                            Ok(super::AsyncSelectForUpdateOutcome::Fallback)
                        }
                        super::AsyncWriteOutcome::Affected(n) => {
                            Ok(super::AsyncSelectForUpdateOutcome::Done { rows, affected: n })
                        }
                        super::AsyncWriteOutcome::Returning(r) => {
                            Ok(super::AsyncSelectForUpdateOutcome::Done {
                                rows,
                                affected: r.len() as u64,
                            })
                        }
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            match outcome {
                super::AsyncSelectForUpdateOutcome::Fallback => Ok(None),
                super::AsyncSelectForUpdateOutcome::Done { rows, affected } => {
                    let Some(models_list) = hydrate_pg_rows_to_models(
                        py,
                        &rows,
                        model_cls,
                        state_cls,
                        db_alias,
                        attnames,
                        col_coercions,
                        use_inline_setattr,
                    )?
                    else {
                        return Ok(None);
                    };
                    Ok(Some((models_list, affected as i64)))
                }
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_plan_models<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = plan.compile_select_compiled(Dialect::Postgres);
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, model_cls, state_cls, db_alias, base_attnames, base_coercions, base_use_inline, relations, limit_one=None))]
        fn exec_plan_models_with_relations<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            base_attnames: &Bound<'py, PyTuple>,
            base_coercions: &[u8],
            base_use_inline: bool,
            relations: &Bound<'py, PyList>,
            limit_one: Option<(Option<String>, bool)>,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Postgres,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Postgres),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models_with_relations(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                base_attnames,
                base_coercions,
                base_use_inline,
                relations,
            )
        }

        #[pyo3(signature = (plan, field_names, col_coercions, limit_one=None))]
        fn exec_plan_values<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            limit_one: Option<(Option<String>, bool)>,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Postgres,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Postgres),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_values(py, &pg_rows, field_names, col_coercions)
        }

        #[pyo3(signature = (plan, col_coercions, flat, limit_one=None))]
        fn exec_plan_values_list<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            col_coercions: &[u8],
            flat: bool,
            limit_one: Option<(Option<String>, bool)>,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = match limit_one {
                Some((override_col, override_desc)) => plan.compile_select_limit_one_compiled(
                    Dialect::Postgres,
                    override_col.as_deref(),
                    override_desc,
                ),
                None => plan.compile_select_compiled(Dialect::Postgres),
            };
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
        }

        fn exec_plan_count(
            &self,
            py: Python<'_>,
            plan: &NativeQueryPlan,
        ) -> PyResult<Option<i64>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = plan.compile_count_compiled(Dialect::Postgres);
            if compiled.empty_result_set {
                return Ok(Some(0));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let pg_rows =
                    guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)?;
                Ok(decode_pg_count(&pg_rows))
            }) {
                Ok(v) => Ok(v),
                Err(e) => pg_wire_err_to_py_opt(py, e),
            }
        }

        fn exec_plan_exists(
            &self,
            py: Python<'_>,
            plan: &NativeQueryPlan,
        ) -> PyResult<Option<bool>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = plan.compile_exists_compiled(Dialect::Postgres);
            if compiled.empty_result_set {
                return Ok(Some(false));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let pg_rows =
                    guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)?;
                Ok(Some(!pg_rows.is_empty()))
            }) {
                Ok(v) => Ok(v),
                Err(e) => pg_wire_err_to_py_opt(py, e),
            }
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, agg_items, aliases, col_coercions, empty_defaults, elide_empty=true))]
        fn exec_plan_aggregate<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            agg_items: &Bound<'py, PySequence>,
            aliases: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            empty_defaults: &Bound<'py, PyTuple>,
            elide_empty: bool,
        ) -> PyResult<Option<Bound<'py, PyDict>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let col_count = aliases.len();
            if col_count != empty_defaults.len() || col_count != col_coercions.len() {
                return Ok(None);
            }
            let (compiled, opaque) = plan.compile_aggregate_items_compiled(
                py,
                Dialect::Postgres,
                agg_items,
                elide_empty,
            )?;
            let out_dict = PyDict::new(py);
            if compiled.empty_result_set {
                unsafe {
                    for idx in 0..col_count {
                        if ffi::PyDict_SetItem(
                            out_dict.as_ptr(),
                            ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                            ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                        ) != 0
                        {
                            if PyErr::occurred(py) {
                                let _ = PyErr::take(py);
                            }
                            return Ok(None);
                        }
                    }
                }
                return Ok(Some(out_dict));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                opaque.as_slice(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            let mut cache = WirePyCache::new(py)?;
            unsafe {
                match pg_rows.first() {
                    None => {
                        for idx in 0..col_count {
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                            ) != 0
                            {
                                if PyErr::occurred(py) {
                                    let _ = PyErr::take(py);
                                }
                                return Ok(None);
                            }
                        }
                    }
                    Some(row) => {
                        for idx in 0..col_count {
                            let coercion = col_coercions[idx];
                            let Ok(val) = row.decode_cell(py, idx, coercion, &mut cache) else {
                                if PyErr::occurred(py) {
                                    let _ = PyErr::take(py);
                                }
                                return Ok(None);
                            };
                            if ffi::PyDict_SetItem(
                                out_dict.as_ptr(),
                                ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                                val.as_ptr(),
                            ) != 0
                            {
                                if PyErr::occurred(py) {
                                    let _ = PyErr::take(py);
                                }
                                return Ok(None);
                            }
                        }
                    }
                }
            }
            Ok(Some(out_dict))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, override_col, override_desc, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr))]
        fn exec_plan_first<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            override_col: Option<&str>,
            override_desc: bool,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let compiled = plan.compile_select_limit_one_compiled(
                Dialect::Postgres,
                override_col,
                override_desc,
            );
            if compiled.empty_result_set {
                return Ok(Some(PyList::empty(py)));
            }
            let Some(wire_params) = sql_params_to_wire_params(
                py,
                compiled.params,
                plan.opaque_values(),
                WireDialect::Postgres,
                self.tz_is_utc.load(Ordering::Relaxed),
            ) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                guard.query_wire_rows_mode(&compiled.sql, PgSqlMode::Django, &wire_params)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_plan_get_pk<'py>(
            &self,
            py: Python<'py>,
            table: &str,
            pk_col: &str,
            select_cols: &Bound<'py, PyAny>,
            pk_val: &Bound<'py, PyAny>,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let pk_is_null = pk_val.is_none();
            let mut pg_sql = String::with_capacity(256);
            if build_get_pk_sql_from_py(
                &mut pg_sql,
                table,
                pk_col,
                select_cols,
                WireDialect::Postgres,
                pk_is_null,
            )
            .is_err()
            {
                return Ok(None);
            }
            let single_param = if pk_is_null {
                None
            } else {
                let Some(wp) =
                    py_pk_to_wire_param_pg(py, pk_val, self.tz_is_utc.load(Ordering::Relaxed))
                else {
                    return Ok(None);
                };
                Some(wp)
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let slice = match single_param.as_ref() {
                    Some(p) => std::slice::from_ref(p),
                    None => &[],
                };
                guard.query_wire_rows_mode(&pg_sql, PgSqlMode::Native, slice)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_models(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_plan_get_pk_rows<'py>(
            &self,
            py: Python<'py>,
            table: &str,
            pk_col: &str,
            select_cols: &Bound<'py, PyAny>,
            pk_val: &Bound<'py, PyAny>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let pk_is_null = pk_val.is_none();
            let mut pg_sql = String::with_capacity(256);
            if build_get_pk_sql_from_py(
                &mut pg_sql,
                table,
                pk_col,
                select_cols,
                WireDialect::Postgres,
                pk_is_null,
            )
            .is_err()
            {
                return Ok(None);
            }
            let single_param = if pk_is_null {
                None
            } else {
                let Some(wp) =
                    py_pk_to_wire_param_pg(py, pk_val, self.tz_is_utc.load(Ordering::Relaxed))
                else {
                    return Ok(None);
                };
                Some(wp)
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                        "pg session lock poisoned".to_string(),
                    )));
                };
                let slice = match single_param.as_ref() {
                    Some(p) => std::slice::from_ref(p),
                    None => &[],
                };
                guard.query_wire_rows_mode(&pg_sql, PgSqlMode::Native, slice)
            }) {
                Ok(r) => r,
                Err(e) => return pg_wire_err_to_py_opt(py, e),
            };
            hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, false)
        }

        fn exec_pipelined_batch<'py>(
            &self,
            py: Python<'py>,
            items: &Bound<'py, PyList>,
        ) -> PyResult<Option<(Bound<'py, PyList>, usize)>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let total = items.len();
            if total == 0 {
                return Ok(Some((PyList::empty(py), 0)));
            }
            let tz_utc = self.tz_is_utc.load(Ordering::Relaxed);
            let mut slot_to_wire_idx: Vec<Option<usize>> = Vec::with_capacity(total);
            let mut wire_queries: Vec<(String, Vec<super::WireParam>)> = Vec::with_capacity(total);
            let mut modes: Vec<u8> = Vec::with_capacity(total);
            let mut specs: Vec<Bound<'py, PyAny>> = Vec::with_capacity(total);

            for item in items.iter() {
                let Ok(tup) = item.cast_into::<PyTuple>() else {
                    return Ok(None);
                };
                if tup.len() != 3 {
                    return Ok(None);
                }
                let target = tup.get_item(0)?;
                let mode: u8 = tup.get_item(1)?.extract()?;
                let spec = tup.get_item(2)?;

                if let Ok(plan_ref) = target.extract::<PyRef<'_, NativeQueryPlan>>() {
                    let compiled = plan_ref.compile_select_compiled(Dialect::Postgres);
                    if compiled.empty_result_set {
                        slot_to_wire_idx.push(None);
                    } else {
                        let Some(wire_params) = sql_params_to_wire_params(
                            py,
                            compiled.params,
                            plan_ref.opaque_values(),
                            WireDialect::Postgres,
                            tz_utc,
                        ) else {
                            return Ok(None);
                        };
                        let widx = wire_queries.len();
                        wire_queries.push((compiled.sql, wire_params));
                        slot_to_wire_idx.push(Some(widx));
                    }
                } else if let Ok(raw_tup) = target.cast_into::<PyTuple>() {
                    if raw_tup.len() != 2 {
                        return Ok(None);
                    }
                    let sql_str: String = raw_tup.get_item(0)?.extract()?;
                    let params_any = raw_tup.get_item(1)?;
                    let Ok(params_tup) = params_any.cast_into::<PyTuple>() else {
                        return Ok(None);
                    };
                    let Ok(wire_params) = extract_wire_params(&params_tup) else {
                        return Ok(None);
                    };
                    let widx = wire_queries.len();
                    wire_queries.push((sql_str, wire_params));
                    slot_to_wire_idx.push(Some(widx));
                } else {
                    return Ok(None);
                }
                modes.push(mode);
                specs.push(spec);
            }

            let executed_count = wire_queries.len();
            let all_rows: Vec<Vec<PgRow>> = if executed_count == 0 {
                Vec::new()
            } else {
                match py.detach(|| {
                    let Ok(mut guard) = self.inner.lock() else {
                        return Err(PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                            "pg session lock poisoned".to_string(),
                        )));
                    };
                    guard.query_pipelined_batch(&wire_queries)
                }) {
                    Ok(r) => r,
                    Err(e) => return pg_wire_err_to_py_opt(py, e),
                }
            };

            let empty_slice: [PgRow; 0] = [];
            let out_list = PyList::empty(py);
            for slot in 0..total {
                let pg_rows: &[PgRow] = match slot_to_wire_idx[slot] {
                    Some(widx) => all_rows[widx].as_slice(),
                    None => &empty_slice,
                };
                let mode = modes[slot];
                let Ok(spec_tup) = specs[slot].cast::<PyTuple>() else {
                    return Ok(None);
                };
                match mode {
                    0 => {
                        if spec_tup.len() != 6 {
                            return Ok(None);
                        }
                        let model_cls = spec_tup.get_item(0)?;
                        let state_cls = spec_tup.get_item(1)?;
                        let db_alias_any = spec_tup.get_item(2)?;
                        let db_alias = db_alias_any.cast::<PyString>()?;
                        let attnames_any = spec_tup.get_item(3)?;
                        let attnames = attnames_any.cast::<PyTuple>()?;
                        let col_coercions_any = spec_tup.get_item(4)?;
                        let col_coercions: &[u8] = col_coercions_any.extract()?;
                        let use_inline: bool = spec_tup.get_item(5)?.extract()?;
                        let Some(models_list) = hydrate_pg_rows_to_models(
                            py,
                            pg_rows,
                            &model_cls,
                            &state_cls,
                            db_alias,
                            attnames,
                            col_coercions,
                            use_inline,
                        )?
                        else {
                            return Ok(None);
                        };
                        out_list.append(models_list)?;
                    }
                    1 => {
                        if spec_tup.len() != 1 {
                            return Ok(None);
                        }
                        let col_coercions_any = spec_tup.get_item(0)?;
                        let col_coercions: &[u8] = col_coercions_any.extract()?;
                        let Some(rows_list) =
                            hydrate_pg_rows_to_values_list(py, pg_rows, col_coercions, false)?
                        else {
                            return Ok(None);
                        };
                        out_list.append(rows_list)?;
                    }
                    2 => {
                        if spec_tup.len() != 6 {
                            return Ok(None);
                        }
                        let model_cls = spec_tup.get_item(0)?;
                        let state_cls = spec_tup.get_item(1)?;
                        let db_alias_any = spec_tup.get_item(2)?;
                        let db_alias = db_alias_any.cast::<PyString>()?;
                        let attnames_any = spec_tup.get_item(3)?;
                        let attnames = attnames_any.cast::<PyTuple>()?;
                        let col_coercions_any = spec_tup.get_item(4)?;
                        let col_coercions: &[u8] = col_coercions_any.extract()?;
                        let use_inline: bool = spec_tup.get_item(5)?.extract()?;
                        let Some((models_list, keys_list)) = hydrate_pg_rows_to_models_with_key(
                            py,
                            pg_rows,
                            &model_cls,
                            &state_cls,
                            db_alias,
                            attnames,
                            col_coercions,
                            use_inline,
                        )?
                        else {
                            return Ok(None);
                        };
                        let pair = PyTuple::new(py, [models_list.into_any(), keys_list.into_any()])?;
                        out_list.append(pair)?;
                    }
                    3 => {
                        if spec_tup.len() != 7 {
                            return Ok(None);
                        }
                        let model_cls = spec_tup.get_item(0)?;
                        let state_cls = spec_tup.get_item(1)?;
                        let db_alias_any = spec_tup.get_item(2)?;
                        let db_alias = db_alias_any.cast::<PyString>()?;
                        let base_attnames_any = spec_tup.get_item(3)?;
                        let base_attnames = base_attnames_any.cast::<PyTuple>()?;
                        let base_coercions_any = spec_tup.get_item(4)?;
                        let base_coercions: &[u8] = base_coercions_any.extract()?;
                        let base_use_inline: bool = spec_tup.get_item(5)?.extract()?;
                        let relations_any = spec_tup.get_item(6)?;
                        let relations = relations_any.cast::<PyList>()?;
                        let Some(models_list) = hydrate_pg_rows_to_models_with_relations(
                            py,
                            pg_rows,
                            &model_cls,
                            &state_cls,
                            db_alias,
                            base_attnames,
                            base_coercions,
                            base_use_inline,
                            relations,
                        )?
                        else {
                            return Ok(None);
                        };
                        out_list.append(models_list)?;
                    }
                    _ => return Ok(None),
                }
            }
            Ok(Some((out_list, executed_count)))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (name, sql, params=None, param_types=None, tz=None, with_hold=false, scrollable=Some(false)))]
        fn declare_server_cursor<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            sql: &str,
            params: Option<&Bound<'py, PyAny>>,
            param_types: Option<Vec<u32>>,
            tz: Option<&Bound<'py, PyAny>>,
            with_hold: bool,
            scrollable: Option<bool>,
        ) -> PyResult<()> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let _ = tz;
            let declare_sql = build_declare_cursor_sql(name, sql, with_hold, scrollable)
                .map_err(PyValueError::new_err)?;
            let params_seq_opt = match params {
                None => None,
                Some(p) if p.is_none() => None,
                Some(p) => {
                    let seq = p.cast::<PySequence>()?;
                    if seq.len()? == 0 {
                        None
                    } else {
                        Some(seq)
                    }
                }
            };

            if params_seq_opt.is_none() {
                let final_sql = if params.is_some_and(|p| !p.is_none()) && declare_sql.contains("%%")
                {
                    let (rewritten, count) = rewrite_django_sql(&declare_sql, WireDialect::Postgres);
                    if count != 0 {
                        return Err(PyValueError::new_err(format!(
                            "expected {count} params, got 0"
                        )));
                    }
                    rewritten
                } else {
                    declare_sql
                };
                let cursor_name = name.to_owned();
                py.detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let autocommit = guard.autocommit;
                    let needs_begin = !autocommit && !guard.in_tx;
                    let ctrl = build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        open_cursors,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.query_typed(&final_sql, &[]),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        q_res
                    } else {
                        runtime.block_on(client.query_typed(&final_sql, &[]))
                    };
                    match res {
                        Ok(_) => {
                            open_cursors.insert(
                                cursor_name,
                                OpenCursorEntry {
                                    with_hold,
                                    needs_existence_check: false,
                                },
                            );
                            Ok(())
                        }
                        Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok(());
            }

            let seq = params_seq_opt.expect("checked non-empty");
            let (pg_sql, expected_params) = rewrite_django_sql(&declare_sql, WireDialect::Postgres);
            let plen = seq.len()?;
            if plen != expected_params {
                return Err(PyValueError::new_err(format!(
                    "expected {expected_params} params, got {plen}"
                )));
            }

            let use_prepared = {
                let guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                guard.prepare_threshold == Some(0) && guard.stmts.max_entries() > 0
            };

            let cursor_name = name.to_owned();
            if use_prepared {
                let prep_oids: Vec<u32> = match param_types {
                    Some(oids) if oids.len() == expected_params => oids,
                    _ => infer_pg_seq_oids_py(seq, false)?.as_slice().to_vec(),
                };
                let prep_types = build_pg_prepare_types(&prep_oids);
                let stmt = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        let autocommit = guard.autocommit;
                        let needs_begin = !autocommit && !guard.in_tx;
                        let ctrl = build_pg_control_batch(
                            needs_begin,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore {
                            runtime,
                            client,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        if let Some(ctrl_sql) = ctrl {
                            let (b_res, p_res) = if prep_types.is_empty() {
                                runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.prepare(&pg_sql),
                                ))
                            } else {
                                runtime.block_on(pipeline_ordered(
                                    client.batch_execute(&ctrl_sql),
                                    client.prepare_typed(&pg_sql, &prep_types),
                                ))
                            };
                            match b_res {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            p_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                        } else {
                            runtime
                                .block_on(client.prepare_typed(&pg_sql, &prep_types))
                                .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                        }
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;

                let mut bound_params: Vec<PgDbapiBoundParam> =
                    Vec::with_capacity(expected_params);
                for (i, ptype) in stmt.params().iter().enumerate() {
                    let item = seq.get_item(i)?;
                    bound_params.push(bind_pg_dbapi_statement_param(py, &item, ptype)?);
                }

                py.detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let autocommit = guard.autocommit;
                    let needs_begin = !autocommit && !guard.in_tx;
                    let ctrl = build_pg_control_batch(
                        needs_begin,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    );
                    guard.pending_savepoint_ops.clear();
                    let PgSessionCore {
                        runtime,
                        client,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        open_cursors,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let param_refs: Vec<&(dyn ToSql + Sync)> = bound_params
                        .iter()
                        .map(|b| b as &(dyn ToSql + Sync))
                        .collect();
                    let res = if let Some(ctrl_sql) = ctrl {
                        let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.execute(&stmt, &param_refs),
                        ));
                        match b_res {
                            Ok(()) => {
                                if needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        e_res
                    } else {
                        runtime.block_on(client.execute(&stmt, &param_refs))
                    };
                    drop(stmt);
                    match res {
                        Ok(_) => {
                            open_cursors.insert(
                                cursor_name,
                                OpenCursorEntry {
                                    with_hold,
                                    needs_existence_check: false,
                                },
                            );
                            Ok(())
                        }
                        Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok(());
            }

            let mut unnamed_params: Vec<(PgUnnamedParam, PgType)> =
                Vec::with_capacity(expected_params);
            for i in 0..expected_params {
                let item = seq.get_item(i)?;
                unnamed_params.push(bind_pg_dbapi_param_unnamed(py, &item, false)?);
            }
            py.detach(|| {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PgExecErr::LockPoisoned)?;
                let autocommit = guard.autocommit;
                let needs_begin = !autocommit && !guard.in_tx;
                let ctrl = build_pg_control_batch(
                    needs_begin,
                    &guard.begin_sql,
                    &guard.pending_savepoint_ops,
                );
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    open_cursors,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                let res = if let Some(ctrl_sql) = ctrl {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(&ctrl_sql),
                        run_dbapi_query_typed(client, &pg_sql, &unnamed_params),
                    ));
                    match b_res {
                        Ok(()) => {
                            if needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    }
                    q_res
                } else {
                    runtime.block_on(run_dbapi_query_typed(client, &pg_sql, &unnamed_params))
                };
                res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?;
                open_cursors.insert(
                    cursor_name,
                    OpenCursorEntry {
                        with_hold,
                        needs_existence_check: false,
                    },
                );
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[pyo3(signature = (name, count, use_tz=false, tz=None, text_loader=None))]
        fn fetch_server_cursor<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            count: i64,
            use_tz: bool,
            tz: Option<&Bound<'py, PyAny>>,
            text_loader: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<(Bound<'py, PyList>, Option<Vec<PgColDesc>>)> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let fetch_sql = build_fetch_cursor_sql(name, count).map_err(PyValueError::new_err)?;
            if count == 0 {
                let col_meta = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        let use_prep = guard.can_use_prepared_cache();
                        let ctrl = build_pg_control_batch(
                            false,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore {
                            runtime,
                            client,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        if let Some(ctrl_sql) = ctrl {
                            if let Err(e) = runtime.block_on(client.batch_execute(&ctrl_sql)) {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        if use_prep {
                            match runtime.block_on(client.prepare(&fetch_sql)) {
                                Ok(stmt) => {
                                    let meta = super::extract_pg_col_desc(stmt.columns());
                                    drop(stmt);
                                    Ok(if meta.is_empty() { None } else { Some(meta) })
                                }
                                Err(e) => {
                                    Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                                }
                            }
                        } else {
                            match runtime.block_on(client.simple_query(&fetch_sql)) {
                                Ok(msgs) => {
                                    let mut meta: Option<Vec<PgColDesc>> = None;
                                    for m in msgs {
                                        if let SimpleQueryMessage::RowDescription(cols) = m {
                                            meta = Some(
                                                cols.iter()
                                                    .map(|c| {
                                                        (
                                                            c.name().to_owned(),
                                                            25u32,
                                                            None,
                                                            None,
                                                            None,
                                                            None,
                                                        )
                                                    })
                                                    .collect(),
                                            );
                                        }
                                    }
                                    Ok(meta)
                                }
                                Err(e) => {
                                    Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                                }
                            }
                        }
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok((PyList::empty(py), col_meta));
            }

            let pg_rows = fetch_server_cursor_rows_inner(&self.inner, py, &fetch_sql)?;
            if pg_rows.is_empty() {
                return Ok((PyList::empty(py), None));
            }
            let col_meta = Arc::new(super::extract_pg_col_desc(pg_rows[0].columns()));
            let (rows_list, out_meta, _rc) =
                decode_pg_dbapi_rows(py, self, &pg_rows, col_meta, use_tz, tz, text_loader)?;
            Ok((rows_list, out_meta))
        }

        #[allow(clippy::too_many_arguments)]
        fn fetch_server_cursor_models<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            count: i64,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            attnames: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let fetch_sql = build_fetch_cursor_sql(name, count).map_err(PyValueError::new_err)?;
            let pg_rows = fetch_server_cursor_rows_inner(&self.inner, py, &fetch_sql)?;
            hydrate_pg_rows_to_models(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                attnames,
                col_coercions,
                use_inline_setattr,
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn fetch_server_cursor_models_with_relations<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            count: i64,
            model_cls: &Bound<'py, PyAny>,
            state_cls: &Bound<'py, PyAny>,
            db_alias: &Bound<'py, PyString>,
            base_attnames: &Bound<'py, PyTuple>,
            base_coercions: &[u8],
            base_use_inline: bool,
            relations: &Bound<'py, PyList>,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let fetch_sql = build_fetch_cursor_sql(name, count).map_err(PyValueError::new_err)?;
            let pg_rows = fetch_server_cursor_rows_inner(&self.inner, py, &fetch_sql)?;
            hydrate_pg_rows_to_models_with_relations(
                py,
                &pg_rows,
                model_cls,
                state_cls,
                db_alias,
                base_attnames,
                base_coercions,
                base_use_inline,
                relations,
            )
        }

        fn fetch_server_cursor_values<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            count: i64,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let fetch_sql = build_fetch_cursor_sql(name, count).map_err(PyValueError::new_err)?;
            let pg_rows = fetch_server_cursor_rows_inner(&self.inner, py, &fetch_sql)?;
            hydrate_pg_rows_to_values(py, &pg_rows, field_names, col_coercions)
        }

        fn fetch_server_cursor_values_list<'py>(
            &self,
            py: Python<'py>,
            name: &str,
            count: i64,
            col_coercions: &[u8],
            flat: bool,
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let fetch_sql = build_fetch_cursor_sql(name, count).map_err(PyValueError::new_err)?;
            let pg_rows = fetch_server_cursor_rows_inner(&self.inner, py, &fetch_sql)?;
            hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
        }

        #[pyo3(signature = (name, with_hold=false))]
        fn close_server_cursor(
            &self,
            py: Python<'_>,
            name: &str,
            with_hold: bool,
        ) -> PyResult<()> {
            if self.discard_if_forked() {
                return Ok(());
            }
            let close_sql = build_close_cursor_sql(name).map_err(PyValueError::new_err)?;
            let cursor_name = name.to_owned();
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let entry = guard.open_cursors.remove(&cursor_name);
                if guard.tx_aborted {
                    return Ok(());
                }
                let effective_hold = entry.map(|e| e.with_hold).unwrap_or(with_hold);
                if !effective_hold && !guard.in_tx {
                    return Ok(());
                }
                let ctrl = if guard.in_tx {
                    build_pg_control_batch(
                        false,
                        &guard.begin_sql,
                        &guard.pending_savepoint_ops,
                    )
                } else {
                    None
                };
                if ctrl.is_some() {
                    guard.pending_savepoint_ops.clear();
                }
                let PgSessionCore {
                    runtime,
                    client,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let Some(client) = client.as_ref() else {
                    return Ok(());
                };
                if client.is_closed() {
                    return Ok(());
                }
                if let Some(ctrl_sql) = ctrl {
                    if let Err(e) = runtime.block_on(client.batch_execute(&ctrl_sql)) {
                        return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                    }
                }
                if *in_tx {
                    let check_exists = entry.is_none_or(|e| e.needs_existence_check);
                    if check_exists {
                        let probe_param = PgUnnamedParam::UntypedText(cursor_name);
                        let probe_refs: [(&(dyn ToSql + Sync), PgType); 1] =
                            [(&probe_param as &(dyn ToSql + Sync), pg_type_from_hint_oid(0))];
                        match runtime.block_on(client.query_typed(
                            "SELECT 1 FROM pg_catalog.pg_cursors WHERE name = $1",
                            &probe_refs,
                        )) {
                            Ok(rows) if rows.is_empty() => return Ok(()),
                            Ok(_) => {}
                            Err(e) => {
                                if is_pg_fatal_or_transport_err(&e) {
                                    *io_errored = true;
                                    *in_tx = false;
                                    *tx_aborted = false;
                                }
                                return Ok(());
                            }
                        }
                    }
                }
                match runtime.block_on(client.batch_execute(&close_sql)) {
                    Ok(()) => Ok(()),
                    Err(e) => {
                        if e.code().is_some_and(|c| c.code() == "34000") && !*in_tx {
                            return Ok(());
                        }
                        Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                    }
                }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (copy_sql, attnames, col_specs, objs, start, end, db_alias, use_tz, check_model_cls=None, require_non_null_col_idx=None))]
        fn exec_fast_bulk_copy<'py>(
            &self,
            py: Python<'py>,
            copy_sql: &str,
            attnames: &Bound<'py, PyTuple>,
            col_specs: Vec<(u8, u8)>,
            objs: &Bound<'py, PyList>,
            start: usize,
            end: usize,
            db_alias: &Bound<'py, PyString>,
            use_tz: bool,
            check_model_cls: Option<&Bound<'py, PyAny>>,
            require_non_null_col_idx: Option<usize>,
        ) -> PyResult<bool> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            {
                let mut guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                if guard.client.is_none() || guard.prepare_threshold.is_none() {
                    return Ok(false);
                }
                if !guard.should_prepare(copy_sql, PgSqlMode::RawNoParam, &[]) {
                    guard.record_unnamed_hit(copy_sql, PgSqlMode::RawNoParam, &[]);
                    return Ok(false);
                }
            }
            let session_tz_is_utc = self.tz_is_utc.load(Ordering::Relaxed);
            let Some(payload) = encode_py_objs_to_copy_binary(
                py,
                objs,
                start,
                end,
                attnames,
                &col_specs,
                check_model_cls,
                require_non_null_col_idx,
                use_tz,
                session_tz_is_utc,
            )?
            else {
                return Ok(false);
            };

            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let autocommit = guard.autocommit;
                let needs_begin = !autocommit && !guard.in_tx;
                let ctrl = build_pg_control_batch(
                    needs_begin,
                    &guard.begin_sql,
                    &guard.pending_savepoint_ops,
                );
                guard.pending_savepoint_ops.clear();
                let PgSessionCore {
                    runtime,
                    client,
                    stmts,
                    in_tx,
                    tx_aborted,
                    io_errored,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                if let Some(ctrl_sql) = ctrl {
                    match runtime.block_on(client.batch_execute(&ctrl_sql)) {
                        Ok(()) => {
                            if needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                        }
                    }
                }
                let stmt = if stmts.max_entries() == 0 {
                    runtime
                        .block_on(client.prepare(copy_sql))
                        .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))?
                } else if let Some(entry) = stmts.get_mut(copy_sql, PgSqlMode::RawNoParam, &[]) {
                    entry.stmt.clone()
                } else {
                    match PgSessionCore::prepare_and_cache(
                        runtime,
                        client,
                        stmts,
                        copy_sql,
                        PgSqlMode::RawNoParam,
                        &[],
                        None,
                        false,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        false,
                    ) {
                        Ok(entry) => entry.stmt.clone(),
                        Err(Ok((exp, got))) => return Err(PgExecErr::ParamCount(exp, got)),
                        Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                    }
                };
                match runtime.block_on(run_copy_in_payload(client, &stmt, payload)) {
                    Ok(_) => Ok(()),
                    Err(e) => {
                        if e.code().is_some_and(|c| c.code() == "0A000") {
                            stmts.clear();
                        }
                        Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                    }
                }
            })
            .map_err(|e| pg_exec_err_to_py(py, e))?;

            finalize_bulk_objs_state(py, objs, start, end, db_alias)?;
            Ok(true)
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (unnest_sql, attnames, col_specs, pk_attname, objs, start, end, db_alias, use_tz, check_model_cls=None, require_pk_none=false))]
        fn exec_fast_bulk_insert_unnest<'py>(
            &self,
            py: Python<'py>,
            unnest_sql: &str,
            attnames: &Bound<'py, PyTuple>,
            col_specs: Vec<(u8, u8)>,
            pk_attname: &Bound<'py, PyString>,
            objs: &Bound<'py, PyList>,
            start: usize,
            end: usize,
            db_alias: &Bound<'py, PyString>,
            use_tz: bool,
            check_model_cls: Option<&Bound<'py, PyAny>>,
            require_pk_none: bool,
        ) -> PyResult<bool> {
            self.ensure_owner_pid()
                .map_err(|e| pg_exec_err_to_py(py, e))?;
            let session_tz_is_utc = self.tz_is_utc.load(Ordering::Relaxed);
            let pk_none_opt = if require_pk_none {
                Some(pk_attname)
            } else {
                None
            };
            let Some(encoded) = encode_py_objs_to_unnest_arrays(
                py,
                objs,
                start,
                end,
                attnames,
                &col_specs,
                check_model_cls,
                pk_none_opt,
                use_tz,
                session_tz_is_utc,
            )?
            else {
                return Ok(false);
            };

            let param_oids: Vec<u32> = encoded.iter().map(|(_, ty)| ty.oid()).collect();
            let oids_slice = param_oids.as_slice();
            let pg_rows = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    if !guard.should_prepare(unnest_sql, PgSqlMode::Native, oids_slice) {
                        let typed_refs: Vec<(&(dyn ToSql + Sync), PgType)> = encoded
                            .iter()
                            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
                            .collect();
                        let autocommit = guard.autocommit;
                        let needs_begin = !autocommit && !guard.in_tx;
                        let ctrl = build_pg_control_batch(
                            needs_begin,
                            &guard.begin_sql,
                            &guard.pending_savepoint_ops,
                        );
                        guard.pending_savepoint_ops.clear();
                        let PgSessionCore {
                            runtime,
                            client,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let q_res = if let Some(ctrl_sql) = ctrl {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(&ctrl_sql),
                                client.query_typed(unnest_sql, &typed_refs),
                            ));
                            match b_res {
                                Ok(()) => {
                                    if needs_begin {
                                        *in_tx = true;
                                    }
                                }
                                Err(e) => {
                                    return Err(record_pg_query_err(
                                        e, in_tx, tx_aborted, io_errored,
                                    ));
                                }
                            }
                            q_res
                        } else {
                            runtime.block_on(client.query_typed(unnest_sql, &typed_refs))
                        };
                        return match q_res {
                            Ok(rows) => {
                                guard.record_unnamed_hit(unnest_sql, PgSqlMode::Native, oids_slice);
                                Ok(rows)
                            }
                            Err(e) => Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored)),
                        };
                    }

                    let autocommit = guard.autocommit;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        tx_aborted,
                        io_errored,
                        pending_savepoint_ops,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let stmt = if let Some(entry) =
                        stmts.get_mut(unnest_sql, PgSqlMode::Native, oids_slice)
                    {
                        entry.stmt.clone()
                    } else {
                        let cur_needs_begin = !autocommit && !*in_tx;
                        let ctrl = build_pg_control_batch(
                            cur_needs_begin,
                            begin_sql,
                            pending_savepoint_ops,
                        );
                        pending_savepoint_ops.clear();
                        match PgSessionCore::prepare_and_cache(
                            runtime,
                            client,
                            stmts,
                            unnest_sql,
                            PgSqlMode::Native,
                            oids_slice,
                            ctrl.as_deref(),
                            cur_needs_begin,
                            in_tx,
                            tx_aborted,
                            io_errored,
                            false,
                        ) {
                            Ok(entry) => entry.stmt.clone(),
                            Err(Ok((exp, got))) => return Err(PgExecErr::ParamCount(exp, got)),
                            Err(Err(e)) => return Err(PgExecErr::Pg(e)),
                        }
                    };
                    let param_refs: Vec<&(dyn ToSql + Sync)> = encoded
                        .iter()
                        .map(|(p, _)| p as &(dyn ToSql + Sync))
                        .collect();
                    let exec_needs_begin = !autocommit && !*in_tx;
                    let exec_ctrl = build_pg_control_batch(
                        exec_needs_begin,
                        begin_sql,
                        pending_savepoint_ops,
                    );
                    pending_savepoint_ops.clear();
                    let q_res = if let Some(ctrl_sql) = exec_ctrl {
                        let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(&ctrl_sql),
                            client.query(&stmt, &param_refs),
                        ));
                        match b_res {
                            Ok(()) => {
                                if exec_needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                            }
                        }
                        q_res
                    } else {
                        runtime.block_on(client.query(&stmt, &param_refs))
                    };
                    match q_res {
                        Ok(rows) => Ok(rows),
                        Err(e) => {
                            if e.code().is_some_and(|c| c.code() == "0A000") {
                                stmts.clear();
                            }
                            Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored))
                        }
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            finalize_bulk_objs_with_returned_pks(
                py,
                objs,
                start,
                end,
                pk_attname,
                db_alias,
                &pg_rows,
            )?;
            Ok(true)
        }
    }

    impl RustPgSession {
        fn run_copy<T>(
            &self,
            copy: impl AsyncFnOnce(&super::AsyncPgClient) -> Result<T, postgres::Error>,
        ) -> Result<T, PgExecErr> {
            let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
            let needs_begin = !guard.autocommit && !guard.in_tx;
            let ctrl = build_pg_control_batch(
                needs_begin,
                &guard.begin_sql,
                &guard.pending_savepoint_ops,
            );
            guard.pending_savepoint_ops.clear();
            let PgSessionCore {
                runtime,
                client,
                in_tx,
                tx_aborted,
                io_errored,
                ..
            } = &mut *guard;
            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
            runtime
                .block_on(async {
                    if let Some(ctrl_sql) = ctrl {
                        client.batch_execute(&ctrl_sql).await?;
                        *in_tx |= needs_begin;
                    }
                    copy(client).await
                })
                .map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))
        }
    }

    async fn run_copy_in_payload(
        client: &super::AsyncPgClient,
        stmt: &super::AsyncPgStatement,
        mut payload: BytesMut,
    ) -> Result<u64, postgres::Error> {
        const COPY_CHUNK_BYTES: usize = 65_536;
        let sink = client.copy_in(stmt).await?;
        let mut sink = std::pin::pin!(sink);
        while !payload.is_empty() {
            let take = payload.len().min(COPY_CHUNK_BYTES);
            let chunk = payload.split_to(take).freeze();
            if let Err(send_err) = std::future::poll_fn(|cx| {
                futures_util::Sink::poll_ready(sink.as_mut(), cx)
            })
            .await
            {
                return match sink.finish().await {
                    Err(db_err) if db_err.as_db_error().is_some() => Err(db_err),
                    _ => Err(send_err),
                };
            }
            if let Err(send_err) = futures_util::Sink::start_send(sink.as_mut(), chunk) {
                return match sink.finish().await {
                    Err(db_err) if db_err.as_db_error().is_some() => Err(db_err),
                    _ => Err(send_err),
                };
            }
        }
        sink.finish().await
    }

    fn fetch_server_cursor_rows_inner(
        inner: &Mutex<PgSessionCore>,
        py: Python<'_>,
        fetch_sql: &str,
    ) -> PyResult<Vec<PgRow>> {
        py.detach(|| {
            let mut guard = inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
            let ctrl = if guard.in_tx {
                build_pg_control_batch(false, &guard.begin_sql, &guard.pending_savepoint_ops)
            } else {
                None
            };
            if ctrl.is_some() {
                guard.pending_savepoint_ops.clear();
            }
            let PgSessionCore {
                runtime,
                client,
                in_tx,
                tx_aborted,
                io_errored,
                ..
            } = &mut *guard;
            let client = client.as_ref().ok_or(PgExecErr::Closed)?;
            let q_res = if let Some(ctrl_sql) = ctrl {
                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(&ctrl_sql),
                    client.query_typed(fetch_sql, &[]),
                ));
                match b_res {
                    Ok(()) => {}
                    Err(e) => {
                        return Err(record_pg_query_err(e, in_tx, tx_aborted, io_errored));
                    }
                }
                q_res
            } else {
                runtime.block_on(client.query_typed(fetch_sql, &[]))
            };
            q_res.map_err(|e| record_pg_query_err(e, in_tx, tx_aborted, io_errored))
        })
        .map_err(|e| pg_exec_err_to_py(py, e))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_models<'py>(
        py: Python<'py>,
        dsn: &str,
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
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_models(
            py,
            &pg_rows,
            model_cls,
            state_cls,
            db_alias,
            attnames,
            col_coercions,
            use_inline_setattr,
        )
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, model_cls, state_cls, db_alias, base_attnames, base_coercions, base_use_inline, relations, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_models_with_relations<'py>(
        py: Python<'py>,
        dsn: &str,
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
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_models_with_relations(
            py,
            &pg_rows,
            model_cls,
            state_cls,
            db_alias,
            base_attnames,
            base_coercions,
            base_use_inline,
            relations,
        )
    }

    #[pyfunction]
    #[pyo3(signature = (dsn, sql, params, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_count(
        py: Python<'_>,
        dsn: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<i64>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        Ok(decode_pg_count(&pg_rows))
    }

    #[pyfunction]
    #[pyo3(signature = (dsn, sql, params, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_exists(
        py: Python<'_>,
        dsn: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<bool>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        Ok(Some(!pg_rows.is_empty()))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, field_names, col_coercions, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_values<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_values(py, &pg_rows, field_names, col_coercions)
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, col_coercions, flat, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_values_list<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        flat: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
    }

    #[allow(clippy::too_many_arguments)]
    fn hydrate_pg_rows_to_models_with_key<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
    ) -> PyResult<Option<(Bound<'py, PyList>, Bound<'py, PyList>)>> {
        let field_count = attnames.len();
        if col_coercions.len() <= field_count {
            return Ok(None);
        }
        if pg_rows.is_empty() {
            return Ok(Some((PyList::empty(py), PyList::empty(py))));
        }
        let key_coercion = col_coercions[field_count];
        let model_coercions = &col_coercions[..field_count];
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let mut cache = WirePyCache::new(py)?;

        let model_new = model_cls.getattr(keys.dunder_new.bind(py))?;
        let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;
        let mut stack_ptrs: [*mut ffi::PyObject; 32] = [std::ptr::null_mut(); 32];
        let mut heap_ptrs: Vec<*mut ffi::PyObject>;
        let attname_ptrs: &[*mut ffi::PyObject] = if field_count <= 32 {
            unsafe {
                for (idx, dst) in stack_ptrs.iter_mut().take(field_count).enumerate() {
                    *dst = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
                }
            }
            &stack_ptrs[..field_count]
        } else {
            heap_ptrs = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    heap_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize));
                }
            }
            &heap_ptrs
        };

        let models_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
        if models_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let models_out = unsafe { OwnedPyPtr::from_new(py, models_ptr)? };
        let keys_ptr = unsafe { ffi::PyList_New(pg_rows.len() as isize) };
        if keys_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let keys_out = unsafe { OwnedPyPtr::from_new(py, keys_ptr)? };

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
                    attname_ptrs,
                    model_coercions,
                    0,
                    use_inline_setattr,
                    &mut cache,
                )?;
                let key_val = row.decode_cell(py, field_count, key_coercion, &mut cache)?;
                ffi::PyList_SET_ITEM(models_out.as_ptr(), row_idx as isize, inst.into_raw());
                ffi::PyList_SET_ITEM(keys_out.as_ptr(), row_idx as isize, key_val.into_raw());
                Ok(())
            })();
            if step.is_err() {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                return Ok(None);
            }
        }
        let m_bound = unsafe { Bound::from_owned_ptr(py, models_out.into_raw()) };
        let k_bound = unsafe { Bound::from_owned_ptr(py, keys_out.into_raw()) };
        Ok(Some((
            m_bound.cast_into::<PyList>()?,
            k_bound.cast_into::<PyList>()?,
        )))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_models_with_key<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<(Bound<'py, PyList>, Bound<'py, PyList>)>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_models_with_key(
            py,
            &pg_rows,
            model_cls,
            state_cls,
            db_alias,
            attnames,
            col_coercions,
            use_inline_setattr,
        )
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, sql, params, aliases, col_coercions, empty_defaults, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_aggregate<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        aliases: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        empty_defaults: &Bound<'py, PyTuple>,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || {
            run_async_pg_query_with_threshold(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
        }) {
            Ok(r) => r,
            Err(WireError::AcquireTimeout(msg)) => return Err(PyTimeoutError::new_err(msg)),
            Err(_) => return Ok(None),
        };
        let col_count = aliases.len();
        let mut cache = WirePyCache::new(py)?;
        let out_dict = PyDict::new(py);
        unsafe {
            match pg_rows.first() {
                None => {
                    for idx in 0..col_count {
                        if ffi::PyDict_SetItem(
                            out_dict.as_ptr(),
                            ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                            ffi::PyTuple_GET_ITEM(empty_defaults.as_ptr(), idx as isize),
                        ) != 0
                        {
                            return Ok(None);
                        }
                    }
                }
                Some(row) => {
                    for idx in 0..col_count {
                        let coercion = col_coercions.get(idx).copied().unwrap_or(COERCE_NONE);
                        let Ok(val) = row.decode_cell(py, idx, coercion, &mut cache) else {
                            if PyErr::occurred(py) {
                                let _ = PyErr::take(py);
                            }
                            return Ok(None);
                        };
                        if ffi::PyDict_SetItem(
                            out_dict.as_ptr(),
                            ffi::PyTuple_GET_ITEM(aliases.as_ptr(), idx as isize),
                            val.as_ptr(),
                        ) != 0
                        {
                            return Ok(None);
                        }
                    }
                }
            }
        }
        Ok(Some(out_dict))
    }

    #[pyfunction]
    #[pyo3(signature = (dsn, sql, params, returning_single=false, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_write<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        returning_single: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<(i64, Py<PyAny>)>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let outcome = py
            .detach(move || {
                super::run_async_pg_write(
                    &dsn_owned,
                    prep_thresh,
                    &sql_owned,
                    &wire_params,
                    returning_single,
                )
            })
            .map_err(|e| match e {
                super::AsyncPgWriteErr::Pg(pg_err) => pg_err_to_py(py, pg_err),
                super::AsyncPgWriteErr::AcquireTimeout(msg) => PyTimeoutError::new_err(msg),
                super::AsyncPgWriteErr::Fallback => PyRuntimeError::new_err("async write fallback"),
            });
        match outcome {
            Ok(super::AsyncWriteOutcome::Fallback) => Ok(None),
            Ok(super::AsyncWriteOutcome::Affected(n)) => Ok(Some((n as i64, py.None()))),
            Ok(super::AsyncWriteOutcome::Returning(rows)) => {
                let ret_val = match rows.first() {
                    Some(row) => decode_pg_dbapi_cell(py, row, 0, false, None, None)?.unbind(),
                    None => py.None(),
                };
                Ok(Some((rows.len() as i64, ret_val)))
            }
            Err(err) => Err(err),
        }
    }

    #[pyfunction]
    #[pyo3(signature = (dsn, sql, params, col_coercions, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_write_returning<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let outcome = py
            .detach(move || {
                super::run_async_pg_write_returning(&dsn_owned, prep_thresh, &sql_owned, &wire_params)
            })
            .map_err(|e| match e {
                super::AsyncPgWriteErr::Pg(pg_err) => pg_err_to_py(py, pg_err),
                super::AsyncPgWriteErr::AcquireTimeout(msg) => PyTimeoutError::new_err(msg),
                super::AsyncPgWriteErr::Fallback => PyRuntimeError::new_err("async write fallback"),
            })?;
        match outcome {
            None => Ok(None),
            Some(rows) => match hydrate_pg_rows_to_values_list(py, &rows, col_coercions, false)? {
                Some(list) => Ok(Some(list)),
                None => Err(PyRuntimeError::new_err(
                    "failed to decode PostgreSQL RETURNING row",
                )),
            },
        }
    }

    #[pyfunction]
    #[pyo3(signature = (dsn, statements, atomic=false, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_write_batch<'py>(
        py: Python<'py>,
        dsn: &str,
        statements: &Bound<'py, PyList>,
        atomic: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let mut parsed: Vec<super::AsyncBatchStmt> = Vec::with_capacity(statements.len());
        let mut coercions_per_stmt: Vec<Option<Vec<u8>>> = Vec::with_capacity(statements.len());
        for item in statements.iter() {
            let Ok(tup) = item.cast_into::<PyTuple>() else {
                return Ok(None);
            };
            if tup.len() != 3 {
                return Ok(None);
            }
            let sql_str: String = tup.get_item(0)?.extract()?;
            let params_any = tup.get_item(1)?;
            let Ok(params_tup) = params_any.cast_into::<PyTuple>() else {
                return Ok(None);
            };
            let Ok(wire_params) = extract_wire_params(&params_tup) else {
                return Ok(None);
            };
            let coerc_any = tup.get_item(2)?;
            let coerc_opt: Option<Vec<u8>> = if coerc_any.is_none() {
                None
            } else {
                Some(coerc_any.extract::<Vec<u8>>()?)
            };
            parsed.push(super::AsyncBatchStmt {
                sql: sql_str,
                params: wire_params,
                want_rows: coerc_opt.is_some(),
            });
            coercions_per_stmt.push(coerc_opt);
        }
        let dsn_owned = dsn.to_owned();
        let outcome = py
            .detach(move || {
                super::run_async_pg_write_batch(&dsn_owned, prep_thresh, &parsed, atomic)
            })
            .map_err(|e| match e {
                super::AsyncPgWriteErr::Pg(pg_err) => pg_err_to_py(py, pg_err),
                super::AsyncPgWriteErr::AcquireTimeout(msg) => PyTimeoutError::new_err(msg),
                super::AsyncPgWriteErr::Fallback => PyRuntimeError::new_err("async batch fallback"),
            })?;
        let Some(results) = outcome else {
            return Ok(None);
        };
        let out_list = PyList::empty(py);
        for (res, coerc_opt) in results.into_iter().zip(coercions_per_stmt) {
            match (res, coerc_opt) {
                (super::AsyncBatchResult::Affected(n), _) => {
                    let pair = PyTuple::new(
                        py,
                        [(n as i64).into_pyobject(py)?.into_any(), py.None().into_bound(py)],
                    )?;
                    out_list.append(pair)?;
                }
                (super::AsyncBatchResult::Rows(rows), Some(coercions)) => {
                    let row_count = rows.len() as i64;
                    let Some(py_rows) =
                        hydrate_pg_rows_to_values_list(py, &rows, &coercions, false)?
                    else {
                        return Err(PyRuntimeError::new_err(
                            "failed to decode PostgreSQL RETURNING row",
                        ));
                    };
                    let pair = PyTuple::new(
                        py,
                        [row_count.into_pyobject(py)?.into_any(), py_rows.into_any()],
                    )?;
                    out_list.append(pair)?;
                }
                (super::AsyncBatchResult::Rows(rows), None) => {
                    let pair = PyTuple::new(
                        py,
                        [
                            (rows.len() as i64).into_pyobject(py)?.into_any(),
                            py.None().into_bound(py),
                        ],
                    )?;
                    out_list.append(pair)?;
                }
            }
        }
        Ok(Some(out_list))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (dsn, select_sql, select_params, pk_col_idx, update_sql, update_params_prefix, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr, prepare_threshold=Some(0)))]
    pub fn async_wire_exec_select_for_update_and_write<'py>(
        py: Python<'py>,
        dsn: &str,
        select_sql: &str,
        select_params: &Bound<'py, PyTuple>,
        pk_col_idx: PgKeyColumns,
        update_sql: Option<&str>,
        update_params_prefix: Option<&Bound<'py, PyTuple>>,
        model_cls: &Bound<'py, PyAny>,
        state_cls: &Bound<'py, PyAny>,
        db_alias: &Bound<'py, PyString>,
        attnames: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        use_inline_setattr: bool,
        prepare_threshold: Option<i64>,
    ) -> PyResult<Option<(Bound<'py, PyList>, i64)>> {
        let prep_thresh = parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
        let Ok(sel_wire_params) = extract_wire_params(select_params) else {
            return Ok(None);
        };
        let upd_spec: Option<(String, Vec<super::WireParam>)> = match (update_sql, update_params_prefix) {
            (Some(usql), Some(uparms)) => {
                let Ok(wp) = extract_wire_params(uparms) else {
                    return Ok(None);
                };
                Some((usql.to_owned(), wp))
            }
            (Some(usql), None) => Some((usql.to_owned(), Vec::new())),
            (None, _) => None,
        };
        let dsn_owned = dsn.to_owned();
        let sel_sql_owned = select_sql.to_owned();
        let outcome = py
            .detach(move || {
                super::run_async_pg_select_for_update_and_write(
                    &dsn_owned,
                    prep_thresh,
                    &sel_sql_owned,
                    &sel_wire_params,
                    pk_col_idx,
                    upd_spec.as_ref().map(|(s, p)| (s.as_str(), p.as_slice())),
                )
            })
            .map_err(|e| match e {
                super::AsyncPgWriteErr::Pg(pg_err) => pg_err_to_py(py, pg_err),
                super::AsyncPgWriteErr::AcquireTimeout(msg) => PyTimeoutError::new_err(msg),
                super::AsyncPgWriteErr::Fallback => PyRuntimeError::new_err("async uoc fallback"),
            })?;
        match outcome {
            super::AsyncSelectForUpdateOutcome::Fallback => Ok(None),
            super::AsyncSelectForUpdateOutcome::Done { rows, affected } => {
                let Some(models_list) = hydrate_pg_rows_to_models(
                    py,
                    &rows,
                    model_cls,
                    state_cls,
                    db_alias,
                    attnames,
                    col_coercions,
                    use_inline_setattr,
                )?
                else {
                    return Ok(None);
                };
                Ok(Some((models_list, affected as i64)))
            }
        }
    }

    #[pyfunction]
    pub fn async_wire_close_pools() -> PyResult<()> {
        close_all_async_pg_pools();
        Ok(())
    }

    enum AsyncPgTxErr {
        Fallback,
        Closed,
        Broken(String),
        Forked { owner_pid: u32, current_pid: u32 },
        AcquireTimeout(String),
        Pg(postgres::Error),
    }

    fn async_pg_tx_err_to_py(py: Python<'_>, err: AsyncPgTxErr) -> PyErr {
        match err {
            AsyncPgTxErr::Pg(e) => pg_err_to_py(py, e),
            AsyncPgTxErr::AcquireTimeout(msg) => PyTimeoutError::new_err(msg),
            AsyncPgTxErr::Closed => {
                pg_operational_err_to_py(py, "async PostgreSQL transaction is closed".to_string())
            }
            AsyncPgTxErr::Broken(msg) => {
                pg_operational_err_to_py(py, msg)
            }
            AsyncPgTxErr::Forked {
                owner_pid,
                current_pid,
            } => pg_operational_err_to_py(
                py,
                format!(
                    "async PostgreSQL transaction created in PID {owner_pid} cannot be used in forked child PID {current_pid}"
                ),
            ),
            AsyncPgTxErr::Fallback => PyRuntimeError::new_err("async tx fallback"),
        }
    }

    struct AsyncPgTxLease {
        pool: Arc<super::AsyncPgDsnPool>,
        entry: super::AsyncPgClientEntry,
        _in_use: super::OwnedAsyncPoolInUseGuard,
        _permit: tokio::sync::OwnedSemaphorePermit,
    }

    struct AsyncPgTxState {
        lease: Option<AsyncPgTxLease>,
        in_tx: bool,
        tx_aborted: bool,
        broken: bool,
        closed: bool,
    }

    impl AsyncPgTxState {
        #[inline]
        fn apply_pg_err(&mut self, e: &postgres::Error) {
            apply_pg_error_state(e, &mut self.in_tx, &mut self.tx_aborted, &mut self.broken);
        }
    }

    impl Drop for AsyncPgTxState {
        fn drop(&mut self) {
            if let Some(lease) = self.lease.take() {
                lease.entry.abort_connection();
            }
        }
    }

    struct AsyncPgTxShared {
        owner_pid: u32,
        state: super::TokioMutex<AsyncPgTxState>,
        in_tx_atomic: AtomicBool,
        tx_aborted_atomic: AtomicBool,
        broken_atomic: AtomicBool,
        closed_atomic: AtomicBool,
        active_wire_op: AtomicU64,
        next_op_id: AtomicU64,
        in_flight_ops: Mutex<HashMap<u64, tokio::task::AbortHandle>>,
    }

    impl AsyncPgTxShared {
        #[inline]
        fn sync_atomics(&self, state: &AsyncPgTxState) {
            self.in_tx_atomic.store(state.in_tx, Ordering::Release);
            self.tx_aborted_atomic
                .store(state.tx_aborted, Ordering::Release);
            if state.broken {
                self.broken_atomic.store(true, Ordering::Release);
            }
            self.closed_atomic.store(state.closed, Ordering::Release);
        }

        #[inline]
        fn clear_op(&self, op_id: u64) {
            let _ = self.active_wire_op.compare_exchange(
                op_id,
                0,
                Ordering::AcqRel,
                Ordering::Relaxed,
            );
            if let Ok(mut ops) = self.in_flight_ops.lock() {
                ops.remove(&op_id);
            }
        }
    }

    fn finish_py_future_ok(
        py: Python<'_>,
        py_loop: &Py<PyAny>,
        py_future: &Py<PyAny>,
        ok_cb: &Py<PyAny>,
        value: Py<PyAny>,
    ) {
        if py_future
            .bind(py)
            .call_method0("done")
            .and_then(|v| v.extract::<bool>())
            .unwrap_or(true)
        {
            return;
        }
        let _ = py_loop.bind(py).call_method1(
            "call_soon_threadsafe",
            (ok_cb.bind(py), py_future.bind(py), value),
        );
    }

    fn finish_py_future_err(
        py: Python<'_>,
        py_loop: &Py<PyAny>,
        py_future: &Py<PyAny>,
        err_cb: &Py<PyAny>,
        err: PyErr,
    ) {
        if py_future
            .bind(py)
            .call_method0("done")
            .and_then(|v| v.extract::<bool>())
            .unwrap_or(true)
        {
            return;
        }
        let exc_val = err.into_value(py);
        let _ = py_loop.bind(py).call_method1(
            "call_soon_threadsafe",
            (err_cb.bind(py), py_future.bind(py), exc_val),
        );
    }

    #[inline]
    fn is_py_future_done(py: Python<'_>, py_future: &Py<PyAny>) -> bool {
        py_future
            .bind(py)
            .call_method0("done")
            .and_then(|v| v.extract::<bool>())
            .unwrap_or(true)
    }

    async fn run_tx_query_on_shared(
        shared: &AsyncPgTxShared,
        op_id: u64,
        sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, AsyncPgTxErr> {
        let mut state = shared.state.lock().await;
        if state.closed {
            shared.clear_op(op_id);
            return Err(AsyncPgTxErr::Closed);
        }
        if shared.broken_atomic.load(Ordering::Acquire) || state.broken {
            state.broken = true;
            shared.sync_atomics(&state);
            shared.clear_op(op_id);
            return Err(AsyncPgTxErr::Broken(
                "async PostgreSQL transaction connection is broken".to_string(),
            ));
        }
        let Some(lease) = state.lease.as_mut() else {
            shared.clear_op(op_id);
            return Err(AsyncPgTxErr::Closed);
        };
        if lease.entry.is_broken() {
            state.broken = true;
            state.in_tx = false;
            shared.sync_atomics(&state);
            shared.clear_op(op_id);
            return Err(AsyncPgTxErr::Broken(
                "async PostgreSQL transaction connection closed unexpectedly".to_string(),
            ));
        }
        shared.active_wire_op.store(op_id, Ordering::Release);
        let res = lease.entry.exec_query_in_tx(sql, params).await;
        shared.clear_op(op_id);
        match res {
            Ok(rows) => Ok(rows),
            Err(super::AsyncPgWriteErr::Fallback) => Err(AsyncPgTxErr::Fallback),
            Err(super::AsyncPgWriteErr::AcquireTimeout(msg)) => {
                Err(AsyncPgTxErr::AcquireTimeout(msg))
            }
            Err(super::AsyncPgWriteErr::Pg(e)) => {
                state.apply_pg_err(&e);
                shared.sync_atomics(&state);
                Err(AsyncPgTxErr::Pg(e))
            }
        }
    }

    #[pyclass]
    pub struct RustAsyncAbortHandle {
        handle: Mutex<Option<tokio::task::AbortHandle>>,
    }

    #[pymethods]
    impl RustAsyncAbortHandle {
        fn abort(&self) {
            if let Ok(mut g) = self.handle.lock()
                && let Some(h) = g.take()
            {
                h.abort();
            }
        }
    }

    #[pyclass]
    pub struct RustAsyncPgTx {
        shared: Arc<AsyncPgTxShared>,
    }

    impl RustAsyncPgTx {
        fn ensure_owner_pid(&self) -> Result<(), AsyncPgTxErr> {
            let pid = std::process::id();
            if pid != self.shared.owner_pid {
                return Err(AsyncPgTxErr::Forked {
                    owner_pid: self.shared.owner_pid,
                    current_pid: pid,
                });
            }
            Ok(())
        }

        fn next_op_id(&self) -> u64 {
            self.shared.next_op_id.fetch_add(1, Ordering::AcqRel) + 1
        }

        fn spawn_tracked<F>(&self, rt: &super::TokioRuntime, op_id: u64, fut: F)
        where
            F: std::future::Future<Output = ()> + Send + 'static,
        {
            let mut ops = self
                .shared
                .in_flight_ops
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            let join_handle = rt.spawn(fut);
            ops.insert(op_id, join_handle.abort_handle());
        }

        #[allow(clippy::too_many_arguments)]
        fn spawn_tx_query_with_hydrator<F>(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            hydrate: F,
        ) -> PyResult<u64>
        where
            F: FnOnce(Python<'_>, &[PgRow]) -> PyResult<Option<Py<PyAny>>> + Send + 'static,
        {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let Ok(wire_params) = extract_wire_params(params) else {
                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                return Ok(0);
            };
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            let sql_owned = sql.to_owned();
            self.spawn_tracked(&rt, op_id, async move {
                let query_res =
                    run_tx_query_on_shared(&shared, op_id, &sql_owned, &wire_params).await;
                Python::attach(|py| {
                    if is_py_future_done(py, &py_future) {
                        drop((hydrate, py_loop, py_future, ok_cb, err_cb));
                        return;
                    }
                    match query_res {
                        Ok(rows) => match hydrate(py, &rows) {
                            Ok(Some(val)) => {
                                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, val);
                            }
                            Ok(None) => {
                                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                            }
                            Err(py_err) => {
                                finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                            }
                        },
                        Err(AsyncPgTxErr::Fallback) => {
                            drop(hydrate);
                            finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                        }
                        Err(tx_err) => {
                            drop(hydrate);
                            let py_err = async_pg_tx_err_to_py(py, tx_err);
                            finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }
    }

    #[pymethods]
    impl RustAsyncPgTx {
        #[staticmethod]
        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (py_loop, py_future, ok_cb, err_cb, dsn, isolation_level=None, prepare_threshold=Some(0)))]
        fn begin_async(
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            dsn: String,
            isolation_level: Option<String>,
            prepare_threshold: Option<i64>,
        ) -> PyResult<RustAsyncAbortHandle> {
            let prep_thresh =
                parse_prepare_threshold(prepare_threshold).map_err(PyValueError::new_err)?;
            let begin_sql = super::build_pg_begin_sql(isolation_level.as_deref());
            let pool = super::get_async_pg_pool_with_threshold(&dsn, prep_thresh)
                .map_err(|e| pg_operational_err_to_py(py, format!("{e:?}")))?;
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let owner_pid = std::process::id();
            let join_handle = rt.spawn(async move {
                let permit = match pool.acquire_owned_permit().await {
                    Ok(p) => p,
                    Err(WireError::AcquireTimeout(msg)) => {
                        Python::attach(|py| {
                            finish_py_future_err(
                                py,
                                &py_loop,
                                &py_future,
                                &err_cb,
                                PyTimeoutError::new_err(msg),
                            );
                            drop((py_loop, py_future, ok_cb, err_cb));
                        });
                        return;
                    }
                    Err(e) => {
                        Python::attach(|py| {
                            finish_py_future_err(
                                py,
                                &py_loop,
                                &py_future,
                                &err_cb,
                                pg_operational_err_to_py(py, format!("{e:?}")),
                            );
                            drop((py_loop, py_future, ok_cb, err_cb));
                        });
                        return;
                    }
                };
                let in_use = super::OwnedAsyncPoolInUseGuard::new(Arc::clone(&pool));
                let entry = match pool.checkout().await {
                    Ok(e) => e,
                    Err(e) => {
                        drop(in_use);
                        drop(permit);
                        Python::attach(|py| {
                            finish_py_future_err(
                                py,
                                &py_loop,
                                &py_future,
                                &err_cb,
                                pg_operational_err_to_py(py, format!("{e:?}")),
                            );
                            drop((py_loop, py_future, ok_cb, err_cb));
                        });
                        return;
                    }
                };
                if let Err(pg_err) = entry.client.batch_execute(&begin_sql).await {
                    if !entry.is_broken() {
                        pool.checkin(entry).await;
                    }
                    drop(in_use);
                    drop(permit);
                    Python::attach(|py| {
                        let py_err = pg_err_to_py(py, pg_err);
                        finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        drop((py_loop, py_future, ok_cb, err_cb));
                    });
                    return;
                }
                let fut_already_done = Python::attach(|py| is_py_future_done(py, &py_future));
                if fut_already_done {
                    if !entry.is_broken() && entry.client.batch_execute("ROLLBACK").await.is_ok() {
                        pool.checkin(entry).await;
                    }
                    drop(in_use);
                    drop(permit);
                    Python::attach(|_py| {
                        drop((py_loop, py_future, ok_cb, err_cb));
                    });
                    return;
                }
                let shared = Arc::new(AsyncPgTxShared {
                    owner_pid,
                    state: super::TokioMutex::new(AsyncPgTxState {
                        lease: Some(AsyncPgTxLease {
                            pool,
                            entry,
                            _in_use: in_use,
                            _permit: permit,
                        }),
                        in_tx: true,
                        tx_aborted: false,
                        broken: false,
                        closed: false,
                    }),
                    in_tx_atomic: AtomicBool::new(true),
                    tx_aborted_atomic: AtomicBool::new(false),
                    broken_atomic: AtomicBool::new(false),
                    closed_atomic: AtomicBool::new(false),
                    active_wire_op: AtomicU64::new(0),
                    next_op_id: AtomicU64::new(0),
                    in_flight_ops: Mutex::new(HashMap::new()),
                });
                Python::attach(|py| {
                    match Py::new(py, RustAsyncPgTx { shared }) {
                        Ok(py_tx) => {
                            let _ = py_loop.bind(py).call_method1(
                                "call_soon_threadsafe",
                                (ok_cb.bind(py), py_future.bind(py), py_tx.into_any()),
                            );
                        }
                        Err(py_err) => {
                            finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(RustAsyncAbortHandle {
                handle: Mutex::new(Some(join_handle.abort_handle())),
            })
        }

        #[getter]
        fn in_tx(&self) -> bool {
            self.shared.in_tx_atomic.load(Ordering::Acquire)
        }

        #[getter]
        fn tx_aborted(&self) -> bool {
            self.shared.tx_aborted_atomic.load(Ordering::Acquire)
        }

        #[getter]
        fn is_broken(&self) -> bool {
            self.shared.broken_atomic.load(Ordering::Acquire)
        }

        #[getter]
        fn is_closed(&self) -> bool {
            self.shared.closed_atomic.load(Ordering::Acquire)
        }

        #[getter]
        fn cached_stmt_count(&self) -> usize {
            if let Ok(state) = self.shared.state.try_lock()
                && let Some(lease) = state.lease.as_ref()
            {
                return lease.entry.stmts.len();
            }
            0
        }

        fn cancel_op(&self, op_id: u64) {
            if op_id == 0 {
                return;
            }
            let handle = self
                .shared
                .in_flight_ops
                .lock()
                .ok()
                .and_then(|mut ops| ops.remove(&op_id));
            if let Some(h) = handle {
                self.shared.broken_atomic.store(true, Ordering::Release);
                h.abort();
            }
        }

        fn discard_sync(&self) {
            self.shared.broken_atomic.store(true, Ordering::Release);
            self.shared.closed_atomic.store(true, Ordering::Release);
            self.shared.in_tx_atomic.store(false, Ordering::Release);
            self.shared.tx_aborted_atomic.store(false, Ordering::Release);
            if let Ok(mut ops) = self.shared.in_flight_ops.lock() {
                for (_, h) in ops.drain() {
                    h.abort();
                }
            }
            if let Ok(mut state) = self.shared.state.try_lock() {
                state.broken = true;
                state.closed = true;
                state.in_tx = false;
                state.tx_aborted = false;
                let lease = state.lease.take();
                drop(state);
                if let Some(lease) = lease {
                    lease.entry.abort_connection();
                }
            } else if let Ok(rt) = super::get_async_pg_runtime() {
                let shared = Arc::clone(&self.shared);
                rt.spawn(async move {
                    let mut state = shared.state.lock().await;
                    state.broken = true;
                    state.closed = true;
                    state.in_tx = false;
                    state.tx_aborted = false;
                    let lease = state.lease.take();
                    drop(state);
                    if let Some(lease) = lease {
                        lease.entry.abort_connection();
                    }
                });
            }
        }

        fn commit_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<(), AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    }
                    state.closed = true;
                    let Some(lease) = state.lease.take() else {
                        state.in_tx = false;
                        state.tx_aborted = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    };
                    let is_broken =
                        shared.broken_atomic.load(Ordering::Acquire) || state.broken || lease.entry.is_broken();
                    if is_broken {
                        state.broken = true;
                        state.in_tx = false;
                        state.tx_aborted = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        drop(state);
                        lease.entry.abort_connection();
                        return Err(AsyncPgTxErr::Broken(
                            "cannot commit broken async PostgreSQL transaction".to_string(),
                        ));
                    }
                    let cmd = if state.tx_aborted { "ROLLBACK" } else { "COMMIT" };
                    shared.active_wire_op.store(op_id, Ordering::Release);
                    let exec_res = lease.entry.client.batch_execute(cmd).await;
                    shared.clear_op(op_id);
                    state.in_tx = false;
                    state.tx_aborted = false;
                    match exec_res {
                        Ok(()) => {
                            shared.sync_atomics(&state);
                            drop(state);
                            let AsyncPgTxLease {
                                pool,
                                entry,
                                _in_use,
                                _permit,
                            } = lease;
                            if !entry.is_broken() {
                                pool.checkin(entry).await;
                            } else {
                                entry.abort_connection();
                            }
                            drop(_in_use);
                            drop(_permit);
                            Ok(())
                        }
                        Err(e) => {
                            let fatal = is_pg_fatal_or_transport_err(&e);
                            if fatal {
                                state.broken = true;
                            }
                            shared.sync_atomics(&state);
                            drop(state);
                            let AsyncPgTxLease {
                                pool,
                                entry,
                                _in_use,
                                _permit,
                            } = lease;
                            if !fatal && !entry.is_broken() {
                                pool.checkin(entry).await;
                            } else {
                                entry.abort_connection();
                            }
                            drop(_in_use);
                            drop(_permit);
                            Err(AsyncPgTxErr::Pg(e))
                        }
                    }
                }
                .await;
                Python::attach(|py| {
                    match res {
                        Ok(()) => finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None()),
                        Err(tx_err) => {
                            let py_err = async_pg_tx_err_to_py(py, tx_err);
                            finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }

        fn rollback_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<(), AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Ok(());
                    }
                    state.closed = true;
                    let Some(lease) = state.lease.take() else {
                        state.in_tx = false;
                        state.tx_aborted = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Ok(());
                    };
                    let is_broken = shared.broken_atomic.load(Ordering::Acquire)
                        || state.broken
                        || lease.entry.is_broken();
                    let needs_rb = state.in_tx || state.tx_aborted;
                    state.in_tx = false;
                    state.tx_aborted = false;
                    if is_broken {
                        state.broken = true;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        drop(state);
                        lease.entry.abort_connection();
                        return Ok(());
                    }
                    shared.sync_atomics(&state);
                    drop(state);
                    let AsyncPgTxLease {
                        pool,
                        entry,
                        _in_use,
                        _permit,
                    } = lease;
                    if needs_rb {
                        shared.active_wire_op.store(op_id, Ordering::Release);
                        let rb_res = entry.client.batch_execute("ROLLBACK").await;
                        shared.clear_op(op_id);
                        if rb_res.is_ok() && !entry.is_broken() {
                            pool.checkin(entry).await;
                        } else {
                            entry.abort_connection();
                        }
                    } else {
                        shared.clear_op(op_id);
                        if !entry.is_broken() {
                            pool.checkin(entry).await;
                        } else {
                            entry.abort_connection();
                        }
                    }
                    drop(_in_use);
                    drop(_permit);
                    Ok(())
                }
                .await;
                Python::attach(|py| {
                    match res {
                        Ok(()) => finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None()),
                        Err(tx_err) => {
                            let py_err = async_pg_tx_err_to_py(py, tx_err);
                            finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (py_loop, py_future, ok_cb, err_cb, name, release_before=None))]
        fn savepoint_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            name: &str,
            release_before: Option<&str>,
        ) -> PyResult<u64> {
            let sql = super::pg_savepoint_sql(name, release_before);
            self.exec_control_sql_async(py, py_loop, py_future, ok_cb, err_cb, sql, false)
        }

        fn release_savepoint_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            name: &str,
        ) -> PyResult<u64> {
            let sql = format!("RELEASE SAVEPOINT {}", quote_pg_savepoint_ident(name));
            self.exec_control_sql_async(py, py_loop, py_future, ok_cb, err_cb, sql, false)
        }

        #[pyo3(signature = (py_loop, py_future, ok_cb, err_cb, name, release=false))]
        fn rollback_to_savepoint_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            name: &str,
            release: bool,
        ) -> PyResult<u64> {
            let qname = quote_pg_savepoint_ident(name);
            let sql = if release {
                format!("ROLLBACK TO SAVEPOINT {qname}; RELEASE SAVEPOINT {qname}")
            } else {
                format!("ROLLBACK TO SAVEPOINT {qname}")
            };
            self.exec_control_sql_async(py, py_loop, py_future, ok_cb, err_cb, sql, true)
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            model_cls: Py<PyAny>,
            state_cls: Py<PyAny>,
            db_alias: Py<PyString>,
            attnames: Py<PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let res = hydrate_pg_rows_to_models(
                        py,
                        rows,
                        model_cls.bind(py),
                        state_cls.bind(py),
                        db_alias.bind(py),
                        attnames.bind(py),
                        &coercions_owned,
                        use_inline_setattr,
                    )?;
                    Ok(res.map(|l| l.into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_with_relations_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            model_cls: Py<PyAny>,
            state_cls: Py<PyAny>,
            db_alias: Py<PyString>,
            base_attnames: Py<PyTuple>,
            base_coercions: &[u8],
            base_use_inline: bool,
            relations: Py<PyList>,
        ) -> PyResult<u64> {
            let coercions_owned = base_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let res = hydrate_pg_rows_to_models_with_relations(
                        py,
                        rows,
                        model_cls.bind(py),
                        state_cls.bind(py),
                        db_alias.bind(py),
                        base_attnames.bind(py),
                        &coercions_owned,
                        base_use_inline,
                        relations.bind(py),
                    )?;
                    Ok(res.map(|l| l.into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_models_with_key_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            model_cls: Py<PyAny>,
            state_cls: Py<PyAny>,
            db_alias: Py<PyString>,
            attnames: Py<PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let res = hydrate_pg_rows_to_models_with_key(
                        py,
                        rows,
                        model_cls.bind(py),
                        state_cls.bind(py),
                        db_alias.bind(py),
                        attnames.bind(py),
                        &coercions_owned,
                        use_inline_setattr,
                    )?;
                    match res {
                        Some((m, k)) => {
                            let tup = PyTuple::new(py, [m.into_any(), k.into_any()])?;
                            Ok(Some(tup.into_any().unbind()))
                        }
                        None => Ok(None),
                    }
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_values_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            field_names: Py<PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let res = hydrate_pg_rows_to_values(
                        py,
                        rows,
                        field_names.bind(py),
                        &coercions_owned,
                    )?;
                    Ok(res.map(|l| l.into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_values_list_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            col_coercions: &[u8],
            flat: bool,
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let res = hydrate_pg_rows_to_values_list(py, rows, &coercions_owned, flat)?;
                    Ok(res.map(|l| l.into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_count_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<u64> {
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| match decode_pg_count(rows) {
                    Some(v) => Ok(Some(v.into_pyobject(py)?.into_any().unbind())),
                    None => Ok(None),
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_exists_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<u64> {
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    let b = !rows.is_empty();
                    Ok(Some(b.into_pyobject(py)?.to_owned().into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_aggregate_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            aliases: Py<PyTuple>,
            col_coercions: &[u8],
            empty_defaults: Py<PyTuple>,
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, pg_rows| {
                    let aliases_b = aliases.bind(py);
                    let empty_b = empty_defaults.bind(py);
                    let col_count = aliases_b.len();
                    let mut cache = WirePyCache::new(py)?;
                    let out_dict = PyDict::new(py);
                    unsafe {
                        match pg_rows.first() {
                            None => {
                                for idx in 0..col_count {
                                    if ffi::PyDict_SetItem(
                                        out_dict.as_ptr(),
                                        ffi::PyTuple_GET_ITEM(aliases_b.as_ptr(), idx as isize),
                                        ffi::PyTuple_GET_ITEM(empty_b.as_ptr(), idx as isize),
                                    ) != 0
                                    {
                                        return Ok(None);
                                    }
                                }
                            }
                            Some(row) => {
                                for idx in 0..col_count {
                                    let coercion =
                                        coercions_owned.get(idx).copied().unwrap_or(COERCE_NONE);
                                    let Ok(val) = row.decode_cell(py, idx, coercion, &mut cache)
                                    else {
                                        if PyErr::occurred(py) {
                                            let _ = PyErr::take(py);
                                        }
                                        return Ok(None);
                                    };
                                    if ffi::PyDict_SetItem(
                                        out_dict.as_ptr(),
                                        ffi::PyTuple_GET_ITEM(aliases_b.as_ptr(), idx as isize),
                                        val.as_ptr(),
                                    ) != 0
                                    {
                                        return Ok(None);
                                    }
                                }
                            }
                        }
                    }
                    Ok(Some(out_dict.into_any().unbind()))
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (py_loop, py_future, ok_cb, err_cb, sql, params, returning_single=false))]
        fn exec_write_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            returning_single: bool,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let Ok(wire_params) = extract_wire_params(params) else {
                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                return Ok(0);
            };
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            let sql_owned = sql.to_owned();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<super::AsyncWriteOutcome, AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    }
                    if shared.broken_atomic.load(Ordering::Acquire) || state.broken {
                        state.broken = true;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection is broken".to_string(),
                        ));
                    }
                    let Some(lease) = state.lease.as_mut() else {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    };
                    if lease.entry.is_broken() {
                        state.broken = true;
                        state.in_tx = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection closed unexpectedly".to_string(),
                        ));
                    }
                    shared.active_wire_op.store(op_id, Ordering::Release);
                    let wres = lease
                        .entry
                        .exec_write_in_tx(&sql_owned, &wire_params, returning_single)
                        .await;
                    shared.clear_op(op_id);
                    match wres {
                        Ok(out) => Ok(out),
                        Err(super::AsyncPgWriteErr::Fallback) => Err(AsyncPgTxErr::Fallback),
                        Err(super::AsyncPgWriteErr::AcquireTimeout(msg)) => {
                            Err(AsyncPgTxErr::AcquireTimeout(msg))
                        }
                        Err(super::AsyncPgWriteErr::Pg(e)) => {
                            state.apply_pg_err(&e);
                            shared.sync_atomics(&state);
                            Err(AsyncPgTxErr::Pg(e))
                        }
                    }
                }
                .await;
                Python::attach(|py| {
                    if !is_py_future_done(py, &py_future) {
                        match res {
                            Ok(super::AsyncWriteOutcome::Fallback)
                            | Err(AsyncPgTxErr::Fallback) => {
                                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                            }
                            Ok(super::AsyncWriteOutcome::Affected(n)) => {
                                match PyTuple::new(
                                    py,
                                    [
                                        (n as i64).into_pyobject(py).unwrap().into_any(),
                                        py.None().into_bound(py),
                                    ],
                                ) {
                                    Ok(tup) => finish_py_future_ok(
                                        py,
                                        &py_loop,
                                        &py_future,
                                        &ok_cb,
                                        tup.into_any().unbind(),
                                    ),
                                    Err(e) => finish_py_future_err(
                                        py, &py_loop, &py_future, &err_cb, e,
                                    ),
                                }
                            }
                            Ok(super::AsyncWriteOutcome::Returning(rows)) => {
                                let decoded: PyResult<Py<PyAny>> = match rows.first() {
                                    Some(row) => {
                                        decode_pg_dbapi_cell(py, row, 0, false, None, None)
                                            .map(|v| v.unbind())
                                    }
                                    None => Ok(py.None()),
                                };
                                match decoded.and_then(|ret_val| {
                                    Ok(PyTuple::new(
                                        py,
                                        [
                                            (rows.len() as i64).into_pyobject(py)?.into_any(),
                                            ret_val.into_bound(py),
                                        ],
                                    )?
                                    .into_any()
                                    .unbind())
                                }) {
                                    Ok(val) => finish_py_future_ok(
                                        py, &py_loop, &py_future, &ok_cb, val,
                                    ),
                                    Err(e) => finish_py_future_err(
                                        py, &py_loop, &py_future, &err_cb, e,
                                    ),
                                }
                            }
                            Err(tx_err) => {
                                let py_err = async_pg_tx_err_to_py(py, tx_err);
                                finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                            }
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_write_returning_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<u64> {
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tx_query_with_hydrator(
                py,
                py_loop,
                py_future,
                ok_cb,
                err_cb,
                sql,
                params,
                move |py, rows| {
                    match hydrate_pg_rows_to_values_list(py, rows, &coercions_owned, false)? {
                        Some(list) => Ok(Some(list.into_any().unbind())),
                        None => Err(PyRuntimeError::new_err(
                            "failed to decode PostgreSQL RETURNING row",
                        )),
                    }
                },
            )
        }

        #[allow(clippy::too_many_arguments)]
        fn exec_write_batch_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            statements: &Bound<'_, PyList>,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let mut parsed: Vec<super::AsyncBatchStmt> = Vec::with_capacity(statements.len());
            let mut coercions_per_stmt: Vec<Option<Vec<u8>>> = Vec::with_capacity(statements.len());
            for item in statements.iter() {
                let Ok(tup) = item.cast_into::<PyTuple>() else {
                    finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                    return Ok(0);
                };
                if tup.len() != 3 {
                    finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                    return Ok(0);
                }
                let sql_str: String = tup.get_item(0)?.extract()?;
                let params_any = tup.get_item(1)?;
                let Ok(params_tup) = params_any.cast_into::<PyTuple>() else {
                    finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                    return Ok(0);
                };
                let Ok(wire_params) = extract_wire_params(&params_tup) else {
                    finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                    return Ok(0);
                };
                let coerc_any = tup.get_item(2)?;
                let coerc_opt: Option<Vec<u8>> = if coerc_any.is_none() {
                    None
                } else {
                    Some(coerc_any.extract::<Vec<u8>>()?)
                };
                parsed.push(super::AsyncBatchStmt {
                    sql: sql_str,
                    params: wire_params,
                    want_rows: coerc_opt.is_some(),
                });
                coercions_per_stmt.push(coerc_opt);
            }
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<Option<Vec<super::AsyncBatchResult>>, AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    }
                    if shared.broken_atomic.load(Ordering::Acquire) || state.broken {
                        state.broken = true;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection is broken".to_string(),
                        ));
                    }
                    let Some(lease) = state.lease.as_mut() else {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    };
                    if lease.entry.is_broken() {
                        state.broken = true;
                        state.in_tx = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection closed unexpectedly".to_string(),
                        ));
                    }
                    shared.active_wire_op.store(op_id, Ordering::Release);
                    let bres = lease.entry.exec_write_batch_in_tx(&parsed).await;
                    shared.clear_op(op_id);
                    match bres {
                        Ok(out) => Ok(out),
                        Err(super::AsyncPgWriteErr::Fallback) => Err(AsyncPgTxErr::Fallback),
                        Err(super::AsyncPgWriteErr::AcquireTimeout(msg)) => {
                            Err(AsyncPgTxErr::AcquireTimeout(msg))
                        }
                        Err(super::AsyncPgWriteErr::Pg(e)) => {
                            state.apply_pg_err(&e);
                            shared.sync_atomics(&state);
                            Err(AsyncPgTxErr::Pg(e))
                        }
                    }
                }
                .await;
                Python::attach(|py| {
                    if !is_py_future_done(py, &py_future) {
                        match res {
                            Ok(None) | Err(AsyncPgTxErr::Fallback) => {
                                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                            }
                            Ok(Some(results)) => {
                                let build: PyResult<Py<PyAny>> = (|| {
                                    let out_list = PyList::empty(py);
                                    for (res_item, coerc_opt) in
                                        results.into_iter().zip(coercions_per_stmt)
                                    {
                                        match (res_item, coerc_opt) {
                                            (super::AsyncBatchResult::Affected(n), _) => {
                                                let pair = PyTuple::new(
                                                    py,
                                                    [
                                                        (n as i64).into_pyobject(py)?.into_any(),
                                                        py.None().into_bound(py),
                                                    ],
                                                )?;
                                                out_list.append(pair)?;
                                            }
                                            (
                                                super::AsyncBatchResult::Rows(rows),
                                                Some(coercions),
                                            ) => {
                                                let row_count = rows.len() as i64;
                                                let Some(py_rows) = hydrate_pg_rows_to_values_list(
                                                    py, &rows, &coercions, false,
                                                )?
                                                else {
                                                    return Err(PyRuntimeError::new_err(
                                                        "failed to decode PostgreSQL RETURNING row",
                                                    ));
                                                };
                                                let pair = PyTuple::new(
                                                    py,
                                                    [
                                                        row_count.into_pyobject(py)?.into_any(),
                                                        py_rows.into_any(),
                                                    ],
                                                )?;
                                                out_list.append(pair)?;
                                            }
                                            (super::AsyncBatchResult::Rows(rows), None) => {
                                                let pair = PyTuple::new(
                                                    py,
                                                    [
                                                        (rows.len() as i64)
                                                            .into_pyobject(py)?
                                                            .into_any(),
                                                        py.None().into_bound(py),
                                                    ],
                                                )?;
                                                out_list.append(pair)?;
                                            }
                                        }
                                    }
                                    Ok(out_list.into_any().unbind())
                                })();
                                match build {
                                    Ok(val) => finish_py_future_ok(
                                        py, &py_loop, &py_future, &ok_cb, val,
                                    ),
                                    Err(e) => finish_py_future_err(
                                        py, &py_loop, &py_future, &err_cb, e,
                                    ),
                                }
                            }
                            Err(tx_err) => {
                                let py_err = async_pg_tx_err_to_py(py, tx_err);
                                finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                            }
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (py_loop, py_future, ok_cb, err_cb, select_sql, select_params, pk_col_idx, update_sql, update_params_prefix, model_cls, state_cls, db_alias, attnames, col_coercions, use_inline_setattr))]
        fn exec_select_for_update_and_write_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            select_sql: &str,
            select_params: &Bound<'_, PyTuple>,
            pk_col_idx: PgKeyColumns,
            update_sql: Option<&str>,
            update_params_prefix: Option<&Bound<'_, PyTuple>>,
            model_cls: Py<PyAny>,
            state_cls: Py<PyAny>,
            db_alias: Py<PyString>,
            attnames: Py<PyTuple>,
            col_coercions: &[u8],
            use_inline_setattr: bool,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let Ok(sel_wire_params) = extract_wire_params(select_params) else {
                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                return Ok(0);
            };
            let upd_spec: Option<(String, Vec<super::WireParam>)> =
                match (update_sql, update_params_prefix) {
                    (Some(usql), Some(uparms)) => {
                        let Ok(wp) = extract_wire_params(uparms) else {
                            finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                            return Ok(0);
                        };
                        Some((usql.to_owned(), wp))
                    }
                    (Some(usql), None) => Some((usql.to_owned(), Vec::new())),
                    (None, _) => None,
                };
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            let sel_sql_owned = select_sql.to_owned();
            let coercions_owned = col_coercions.to_vec();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<super::AsyncSelectForUpdateOutcome, AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    }
                    if shared.broken_atomic.load(Ordering::Acquire) || state.broken {
                        state.broken = true;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection is broken".to_string(),
                        ));
                    }
                    let Some(lease) = state.lease.as_mut() else {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    };
                    if lease.entry.is_broken() {
                        state.broken = true;
                        state.in_tx = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection closed unexpectedly".to_string(),
                        ));
                    }
                    shared.active_wire_op.store(op_id, Ordering::Release);
                    let ures = lease
                        .entry
                        .exec_select_for_update_and_write_in_tx(
                            &sel_sql_owned,
                            &sel_wire_params,
                            pk_col_idx,
                            upd_spec.as_ref().map(|(s, p)| (s.as_str(), p.as_slice())),
                        )
                        .await;
                    shared.clear_op(op_id);
                    match ures {
                        Ok(out) => Ok(out),
                        Err(super::AsyncPgWriteErr::Fallback) => Err(AsyncPgTxErr::Fallback),
                        Err(super::AsyncPgWriteErr::AcquireTimeout(msg)) => {
                            Err(AsyncPgTxErr::AcquireTimeout(msg))
                        }
                        Err(super::AsyncPgWriteErr::Pg(e)) => {
                            state.apply_pg_err(&e);
                            shared.sync_atomics(&state);
                            Err(AsyncPgTxErr::Pg(e))
                        }
                    }
                }
                .await;
                Python::attach(|py| {
                    if !is_py_future_done(py, &py_future) {
                        match res {
                            Ok(super::AsyncSelectForUpdateOutcome::Fallback)
                            | Err(AsyncPgTxErr::Fallback) => {
                                finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None());
                            }
                            Ok(super::AsyncSelectForUpdateOutcome::Done { rows, affected }) => {
                                let build: PyResult<Option<Py<PyAny>>> = (|| {
                                    let Some(models_list) = hydrate_pg_rows_to_models(
                                        py,
                                        &rows,
                                        model_cls.bind(py),
                                        state_cls.bind(py),
                                        db_alias.bind(py),
                                        attnames.bind(py),
                                        &coercions_owned,
                                        use_inline_setattr,
                                    )?
                                    else {
                                        return Ok(None);
                                    };
                                    let tup = PyTuple::new(
                                        py,
                                        [
                                            models_list.into_any(),
                                            (affected as i64).into_pyobject(py)?.into_any(),
                                        ],
                                    )?;
                                    Ok(Some(tup.into_any().unbind()))
                                })();
                                match build {
                                    Ok(Some(val)) => finish_py_future_ok(
                                        py, &py_loop, &py_future, &ok_cb, val,
                                    ),
                                    Ok(None) => finish_py_future_ok(
                                        py, &py_loop, &py_future, &ok_cb, py.None(),
                                    ),
                                    Err(e) => finish_py_future_err(
                                        py, &py_loop, &py_future, &err_cb, e,
                                    ),
                                }
                            }
                            Err(tx_err) => {
                                let py_err = async_pg_tx_err_to_py(py, tx_err);
                                finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                            }
                        }
                    }
                    drop((model_cls, state_cls, db_alias, attnames, py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }
    }

    impl RustAsyncPgTx {
        #[allow(clippy::too_many_arguments)]
        fn exec_control_sql_async(
            &self,
            py: Python<'_>,
            py_loop: Py<PyAny>,
            py_future: Py<PyAny>,
            ok_cb: Py<PyAny>,
            err_cb: Py<PyAny>,
            sql: String,
            clears_aborted: bool,
        ) -> PyResult<u64> {
            if let Err(err) = self.ensure_owner_pid() {
                finish_py_future_err(
                    py,
                    &py_loop,
                    &py_future,
                    &err_cb,
                    async_pg_tx_err_to_py(py, err),
                );
                return Ok(0);
            }
            let rt = super::get_async_pg_runtime()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let shared = Arc::clone(&self.shared);
            let op_id = self.next_op_id();
            self.spawn_tracked(&rt, op_id, async move {
                let res: Result<(), AsyncPgTxErr> = async {
                    let mut state = shared.state.lock().await;
                    if state.closed {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    }
                    if shared.broken_atomic.load(Ordering::Acquire) || state.broken {
                        state.broken = true;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection is broken".to_string(),
                        ));
                    }
                    let Some(lease) = state.lease.as_mut() else {
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Closed);
                    };
                    if lease.entry.is_broken() {
                        state.broken = true;
                        state.in_tx = false;
                        shared.sync_atomics(&state);
                        shared.clear_op(op_id);
                        return Err(AsyncPgTxErr::Broken(
                            "async PostgreSQL transaction connection closed unexpectedly".to_string(),
                        ));
                    }
                    shared.active_wire_op.store(op_id, Ordering::Release);
                    let cres = lease.entry.client.batch_execute(&sql).await;
                    shared.clear_op(op_id);
                    match cres {
                        Ok(()) => {
                            if clears_aborted {
                                state.tx_aborted = false;
                                shared.sync_atomics(&state);
                            }
                            Ok(())
                        }
                        Err(e) => {
                            state.apply_pg_err(&e);
                            shared.sync_atomics(&state);
                            Err(AsyncPgTxErr::Pg(e))
                        }
                    }
                }
                .await;
                Python::attach(|py| {
                    match res {
                        Ok(()) => finish_py_future_ok(py, &py_loop, &py_future, &ok_cb, py.None()),
                        Err(tx_err) => {
                            let py_err = async_pg_tx_err_to_py(py, tx_err);
                            finish_py_future_err(py, &py_loop, &py_future, &err_cb, py_err);
                        }
                    }
                    drop((py_loop, py_future, ok_cb, err_cb));
                });
            });
            Ok(op_id)
        }
    }

    pub fn register_wire_v2_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<RustSqliteSession>()?;
        m.add_class::<RustPgSession>()?;
        m.add_class::<RustAsyncPgTx>()?;
        m.add_class::<RustAsyncAbortHandle>()?;
        m.add_function(wrap_pyfunction!(async_wire_exec_models, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_models_with_relations, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_models_with_key, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_count, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_exists, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_values, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_values_list, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_aggregate, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_write, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_write_returning, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_write_batch, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_select_for_update_and_write, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_close_pools, m)?)?;
        Ok(())
    }
}

#[cfg(feature = "python")]
pub fn register_wire_v2(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    py_wire_v2::register_wire_v2_module(m)
}

#[cfg(any(feature = "python", test))]
pub(crate) async fn pipeline_all<F, O>(futs: Vec<F>) -> Vec<O>
where
    F: Future<Output = O>,
{
    let n = futs.len();
    if n == 0 {
        return Vec::new();
    }
    let mut pinned: Vec<std::pin::Pin<Box<F>>> = futs.into_iter().map(Box::pin).collect();
    let mut results: Vec<Option<O>> = (0..n).map(|_| None).collect();
    let mut remaining = n;
    std::future::poll_fn(|cx| {
        for idx in 0..n {
            if results[idx].is_none()
                && let Poll::Ready(val) = pinned[idx].as_mut().poll(cx)
            {
                results[idx] = Some(val);
                remaining -= 1;
            }
        }
        if remaining == 0 {
            let out: Vec<O> = results
                .iter_mut()
                .map(|slot| slot.take().expect("ready"))
                .collect();
            Poll::Ready(out)
        } else {
            Poll::Pending
        }
    })
    .await
}

#[cfg(feature = "python")]
async fn run_one_pg_prepare(
    client: &AsyncPgClient,
    pg_sql: &str,
    prep_types: &[postgres::types::Type],
) -> Result<AsyncPgStatement, postgres::Error> {
    if prep_types.is_empty() {
        client.prepare(pg_sql).await
    } else {
        client.prepare_typed(pg_sql, prep_types).await
    }
}

#[cfg(feature = "python")]
async fn run_one_pg_query(
    client: &AsyncPgClient,
    stmt: &AsyncPgStatement,
    params: &[&(dyn ToSql + Sync)],
) -> Result<Vec<PgRow>, postgres::Error> {
    client.query(stmt, params).await
}

#[cfg(feature = "python")]
async fn run_one_pg_query_unnamed(
    client: &AsyncPgClient,
    pg_sql: &str,
    params: &[(&(dyn ToSql + Sync), postgres::types::Type)],
) -> Result<Vec<PgRow>, postgres::Error> {
    client.query_typed(pg_sql, params).await
}

#[cfg(feature = "python")]
impl PgSessionCore {
    fn query_pipelined_batch(
        &mut self,
        queries: &[(String, Vec<WireParam>)],
    ) -> Result<Vec<Vec<PgRow>>, PgWireQueryErr> {
        if queries.is_empty() {
            return Ok(Vec::new());
        }
        if self.tx_aborted {
            return Err(PgWireQueryErr::Fallback(WireError::QueryFailed(
                "current transaction is aborted".to_string(),
            )));
        }
        let oids_list: Vec<ParamOids> = queries
            .iter()
            .map(|(_, p)| infer_wire_param_oids_inline(p))
            .collect();
        let use_unnamed = queries.iter().enumerate().any(|(idx, (sql, _))| {
            !self.should_prepare(sql, PgSqlMode::Django, oids_list[idx].as_slice())
        });
        if use_unnamed {
            let mut prepared_unnamed: Vec<(String, Vec<(PgUnnamedParam, postgres::types::Type)>)> =
                Vec::with_capacity(queries.len());
            for (sql, params) in queries {
                let (pg_sql, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                if count != params.len() {
                    return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                }
                let encoded = if params.is_empty() {
                    Vec::new()
                } else {
                    encode_wire_params_unnamed(params)?
                };
                prepared_unnamed.push((pg_sql, encoded));
            }
            let typed_ref_vecs: Vec<Vec<(&(dyn ToSql + Sync), postgres::types::Type)>> =
                prepared_unnamed
                    .iter()
                    .map(|(_, enc)| {
                        enc.iter()
                            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
                            .collect()
                    })
                    .collect();

            let autocommit = self.autocommit;
            let Self {
                runtime,
                client,
                in_tx,
                tx_aborted,
                io_errored,
                pending_savepoint_ops,
                begin_sql,
                ..
            } = self;
            let client = client.as_ref().ok_or_else(|| {
                PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                    "PostgreSQL session is closed".to_string(),
                ))
            })?;
            let exec_needs_begin = !autocommit && !*in_tx;
            let exec_ctrl =
                build_pg_control_batch(exec_needs_begin, begin_sql, pending_savepoint_ops);
            pending_savepoint_ops.clear();

            let query_results: Vec<Result<Vec<PgRow>, postgres::Error>> = {
                let futs: Vec<_> = prepared_unnamed
                    .iter()
                    .zip(typed_ref_vecs.iter())
                    .map(|((pg_sql, _), refs)| {
                        run_one_pg_query_unnamed(client, pg_sql.as_str(), refs.as_slice())
                    })
                    .collect();
                if let Some(ctrl_sql) = exec_ctrl.as_deref() {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(ctrl_sql),
                        pipeline_all(futs),
                    ));
                    match b_res {
                        Ok(()) => {
                            if exec_needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            let was_in_tx = *in_tx;
                            apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                            return Err(classify_pg_wire_err(was_in_tx, e));
                        }
                    }
                    q_res
                } else {
                    runtime.block_on(pipeline_all(futs))
                }
            };

            let mut out_rows: Vec<Vec<PgRow>> = Vec::with_capacity(queries.len());
            let mut first_err: Option<postgres::Error> = None;
            let mut first_err_was_in_tx = *in_tx;
            for (idx, res) in query_results.into_iter().enumerate() {
                match res {
                    Ok(rows) => out_rows.push(rows),
                    Err(e)
                        if !*in_tx && can_retry_pg_text_equality(
                            &e, &prepared_unnamed[idx].0, oids_list[idx].as_slice(),
                        ) =>
                    {
                        let fallback = encode_wire_params_untyped_text(&queries[idx].1)?;
                        let fb_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = fallback
                            .iter()
                            .map(|(p, _)| (p as &(dyn ToSql + Sync), postgres::types::Type::TEXT))
                            .collect();
                        match runtime.block_on(client.query_typed(
                            prepared_unnamed[idx].0.as_str(),
                            fb_refs.as_slice(),
                        )) {
                            Ok(rows) => out_rows.push(rows),
                            Err(e2) => {
                                let was_in_tx = *in_tx;
                                apply_pg_error_state(&e2, in_tx, tx_aborted, io_errored);
                                if first_err.is_none() {
                                    first_err_was_in_tx = was_in_tx;
                                    first_err = Some(e);
                                }
                            }
                        }
                    }
                    Err(e) => {
                        let was_in_tx = *in_tx;
                        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                        if first_err.is_none() {
                            first_err_was_in_tx = was_in_tx;
                            first_err = Some(e);
                        }
                    }
                }
            }
            if let Some(e) = first_err {
                return Err(classify_pg_wire_err(first_err_was_in_tx, e));
            }
            for (idx, (sql, _)) in queries.iter().enumerate() {
                self.record_unnamed_hit(sql, PgSqlMode::Django, oids_list[idx].as_slice());
            }
            return Ok(out_rows);
        }
        let autocommit = self.autocommit;
        let max_attempts = if self.in_tx { 1 } else { 2 };

        for attempt in 0..max_attempts {
            let Self {
                runtime,
                client,
                stmts,
                in_tx,
                tx_aborted,
                io_errored,
                pending_savepoint_ops,
                begin_sql,
                ..
            } = self;
            let client = client.as_ref().ok_or_else(|| {
                PgWireQueryErr::Fallback(WireError::ConnectionFailed(
                    "PostgreSQL session is closed".to_string(),
                ))
            })?;

            let mut to_prepare: Vec<(usize, String, Vec<postgres::types::Type>, usize)> =
                Vec::new();
            let mut seen_prep: Vec<(&str, &[u32])> = Vec::new();
            let mut batch_handles: Vec<Option<AsyncPgStatement>> = vec![None; queries.len()];
            for (idx, (sql, params)) in queries.iter().enumerate() {
                let oids = oids_list[idx].as_slice();
                if let Some(entry) = stmts.get_mut(sql, PgSqlMode::Django, oids) {
                    if entry.expected_params != params.len() {
                        return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                    }
                    if entry.has_text_fallback_cols {
                        return Err(PgWireQueryErr::Fallback(WireError::UnsupportedColumnType));
                    }
                    batch_handles[idx] = Some(entry.stmt.clone());
                    continue;
                }
                if seen_prep.iter().any(|(s, o)| *s == sql.as_str() && *o == oids) {
                    continue;
                }
                let (pg_sql, count) = rewrite_django_sql(sql, WireDialect::Postgres);
                if count != params.len() {
                    return Err(PgWireQueryErr::Fallback(WireError::ParamCountMismatch));
                }
                let prep_types = build_pg_prepare_types(oids);
                seen_prep.push((sql.as_str(), oids));
                to_prepare.push((idx, pg_sql, prep_types, count));
            }

            if !to_prepare.is_empty() {
                let needed = to_prepare.len();
                if stmts.len() + needed > stmts.max_entries() {
                    let evicted = stmts.evict_to(stmts.max_entries().saturating_sub(needed));
                    drop(evicted);
                }
                let prep_needs_begin = !autocommit && !*in_tx;
                let prep_ctrl =
                    build_pg_control_batch(prep_needs_begin, begin_sql, pending_savepoint_ops);
                pending_savepoint_ops.clear();
                let prep_results: Vec<Result<AsyncPgStatement, postgres::Error>> = {
                    let futs: Vec<_> = to_prepare
                        .iter()
                        .map(|(_, pg_sql, prep_types, _)| {
                            run_one_pg_prepare(client, pg_sql.as_str(), prep_types.as_slice())
                        })
                        .collect();
                    if let Some(ctrl_sql) = prep_ctrl.as_deref() {
                        let (b_res, p_res) = runtime.block_on(pipeline_ordered(
                            client.batch_execute(ctrl_sql),
                            pipeline_all(futs),
                        ));
                        match b_res {
                            Ok(()) => {
                                if prep_needs_begin {
                                    *in_tx = true;
                                }
                            }
                            Err(e) => {
                                let was_in_tx = *in_tx;
                                apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                                return Err(classify_pg_wire_err(was_in_tx, e));
                            }
                        }
                        p_res
                    } else {
                        runtime.block_on(pipeline_all(futs))
                    }
                };

                let mut retry_outer = false;
                let mut first_err: Option<postgres::Error> = None;
                let mut prepared_stmts: Vec<(usize, AsyncPgStatement, usize)> =
                    Vec::with_capacity(to_prepare.len());
                for ((idx, pg_sql, _, count), res) in
                    to_prepare.iter().zip(prep_results)
                {
                    match res {
                        Ok(stmt) => prepared_stmts.push((*idx, stmt, *count)),
                        Err(e)
                            if !*in_tx && can_retry_pg_text_equality(
                                &e, pg_sql, oids_list[*idx].as_slice(),
                            ) =>
                        {
                            let types = vec![postgres::types::Type::TEXT; *count];
                            match runtime.block_on(client.prepare_typed(pg_sql.as_str(), &types)) {
                                Ok(stmt) => prepared_stmts.push((*idx, stmt, *count)),
                                Err(e2) => {
                                    apply_pg_error_state(&e2, in_tx, tx_aborted, io_errored);
                                    if first_err.is_none() {
                                        first_err = Some(e);
                                    }
                                }
                            }
                        }
                        Err(e) => {
                            apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                            if first_err.is_none() {
                                first_err = Some(e);
                            }
                        }
                    }
                }
                if let Some(e) = first_err {
                    if attempt == 0 && !*in_tx && is_pg_stale_plan_or_prepare_err(&e) {
                        stmts.clear();
                        retry_outer = true;
                    } else {
                        return Err(classify_pg_wire_err(*in_tx, e));
                    }
                }
                if retry_outer {
                    continue;
                }
                let mut newly_prepared: Vec<(&str, &[u32], AsyncPgStatement)> =
                    Vec::with_capacity(prepared_stmts.len());
                for (idx, stmt, count) in prepared_stmts {
                    if stmt
                        .columns()
                        .iter()
                        .any(|c| !pg_type_has_native_binary_decoder(c.type_()))
                    {
                        return Err(PgWireQueryErr::Fallback(WireError::UnsupportedColumnType));
                    }
                    let sql = queries[idx].0.as_str();
                    let oids = oids_list[idx].as_slice();
                    newly_prepared.push((sql, oids, stmt.clone()));
                    stmts.insert(sql, PgSqlMode::Django, oids, stmt, count);
                }
                for (idx, (sql, _)) in queries.iter().enumerate() {
                    if batch_handles[idx].is_none() {
                        let oids = oids_list[idx].as_slice();
                        if let Some((_, _, st)) = newly_prepared
                            .iter()
                            .find(|(s, o, _)| *s == sql.as_str() && *o == oids)
                        {
                            batch_handles[idx] = Some(st.clone());
                        }
                    }
                }
            }

            let mut stmt_handles: Vec<AsyncPgStatement> = Vec::with_capacity(queries.len());
            for handle in batch_handles {
                let st = handle.ok_or_else(|| {
                    PgWireQueryErr::Fallback(WireError::QueryFailed(
                        "missing prepared statement".into(),
                    ))
                })?;
                stmt_handles.push(st);
            }

            let mut bound_all = Vec::with_capacity(queries.len());
            for (idx, (_, params)) in queries.iter().enumerate() {
                if params.is_empty() {
                    bound_all.push(Vec::new());
                } else {
                    bound_all.push(bind_pg_params(params, stmt_handles[idx].params())?);
                }
            }
            let param_ref_vecs: Vec<Vec<&(dyn ToSql + Sync)>> = bound_all
                .iter()
                .map(|b| b.iter().map(|p| p as &(dyn ToSql + Sync)).collect())
                .collect();

            let exec_needs_begin = !autocommit && !*in_tx;
            let exec_ctrl =
                build_pg_control_batch(exec_needs_begin, begin_sql, pending_savepoint_ops);
            pending_savepoint_ops.clear();

            let query_results: Vec<Result<Vec<PgRow>, postgres::Error>> = {
                let futs: Vec<_> = stmt_handles
                    .iter()
                    .zip(param_ref_vecs.iter())
                    .map(|(stmt, refs)| run_one_pg_query(client, stmt, refs.as_slice()))
                    .collect();
                if let Some(ctrl_sql) = exec_ctrl.as_deref() {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(ctrl_sql),
                        pipeline_all(futs),
                    ));
                    match b_res {
                        Ok(()) => {
                            if exec_needs_begin {
                                *in_tx = true;
                            }
                        }
                        Err(e) => {
                            let was_in_tx = *in_tx;
                            apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                            return Err(classify_pg_wire_err(was_in_tx, e));
                        }
                    }
                    q_res
                } else {
                    runtime.block_on(pipeline_all(futs))
                }
            };

            let mut out_rows: Vec<Vec<PgRow>> = Vec::with_capacity(queries.len());
            let mut first_err: Option<postgres::Error> = None;
            let was_in_tx = *in_tx;
            for res in query_results {
                match res {
                    Ok(rows) => out_rows.push(rows),
                    Err(e) => {
                        apply_pg_error_state(&e, in_tx, tx_aborted, io_errored);
                        if first_err.is_none() {
                            first_err = Some(e);
                        }
                    }
                }
            }
            if let Some(e) = first_err {
                if attempt == 0 && !was_in_tx && is_pg_stale_plan_or_prepare_err(&e) {
                    stmts.clear();
                    continue;
                }
                return Err(classify_pg_wire_err(was_in_tx, e));
            }
            return Ok(out_rows);
        }
        Err(PgWireQueryErr::Fallback(WireError::QueryFailed(
            "postgres pipelined batch failed".to_string(),
        )))
    }
}

#[cfg(feature = "python")]
pub(crate) enum AsyncPgWriteErr {
    Fallback,
    Pg(postgres::Error),
    AcquireTimeout(String),
}

#[cfg(feature = "python")]
pub(crate) enum AsyncWriteOutcome {
    Fallback,
    Affected(u64),
    Returning(Vec<PgRow>),
}

#[cfg(feature = "python")]
pub(crate) struct AsyncBatchStmt {
    pub sql: String,
    pub params: Vec<WireParam>,
    pub want_rows: bool,
}

#[cfg(feature = "python")]
pub(crate) enum AsyncBatchResult {
    Affected(u64),
    Rows(Vec<PgRow>),
}

#[cfg(feature = "python")]
pub(crate) enum AsyncSelectForUpdateOutcome {
    Fallback,
    Done { rows: Vec<PgRow>, affected: u64 },
}

#[cfg(feature = "python")]
#[derive(pyo3::FromPyObject)]
pub(crate) enum PgKeyColumns {
    #[pyo3(transparent)]
    Single(usize),
    #[pyo3(transparent)]
    Composite(Vec<usize>),
}

#[cfg(feature = "python")]
impl PgKeyColumns {
    fn update_params(&self, row: &PgRow, prefix: &[WireParam]) -> Option<Vec<WireParam>> {
        let indices = match self {
            Self::Single(index) => std::slice::from_ref(index),
            Self::Composite(indices) if !indices.is_empty() => indices.as_slice(),
            Self::Composite(_) => return None,
        };
        let mut params = Vec::with_capacity(prefix.len() + indices.len());
        params.extend_from_slice(prefix);
        for &index in indices {
            params.push(extract_pg_row_pk_wire_param(row, index)?);
        }
        Some(params)
    }
}

#[cfg(feature = "python")]
fn extract_pg_row_pk_wire_param(row: &PgRow, idx: usize) -> Option<WireParam> {
    use postgres::types::Type;

    let col = row.columns().get(idx)?;
    match *col.type_() {
        Type::BOOL => row.try_get::<_, bool>(idx).ok().map(WireParam::Bool),
        Type::FLOAT4 => row
            .try_get::<_, f32>(idx)
            .ok()
            .map(|n| WireParam::Float(f64::from(n))),
        Type::FLOAT8 => row.try_get::<_, f64>(idx).ok().map(WireParam::Float),
        Type::BYTEA => row.try_get::<_, Vec<u8>>(idx).ok().map(WireParam::Bytes),
        Type::NUMERIC => row
            .try_get::<_, crate::wire_exec::PgNumeric>(idx)
            .ok()?
            .to_decimal_string()
            .map(WireParam::Decimal),
        Type::DATE => {
            let raw = row.try_get::<_, PgRawBytes>(idx).ok()?;
            let pg_days = i32::from_be_bytes(raw.0.try_into().ok()?);
            let (y, m, d) = pg_days_to_ymd(pg_days)?;
            Some(WireParam::Date {
                pg_days,
                iso: format!("{y:04}-{m:02}-{d:02}"),
            })
        }
        Type::TIME => {
            let raw = row.try_get::<_, PgRawBytes>(idx).ok()?;
            let micros = i64::from_be_bytes(raw.0.try_into().ok()?);
            if !(0..MICROS_PER_DAY).contains(&micros) {
                return None;
            }
            let secs = micros / 1_000_000;
            let (h, m, s, us) = (secs / 3600, secs / 60 % 60, secs % 60, micros % 1_000_000);
            Some(WireParam::Time {
                micros,
                iso: format!("{h:02}:{m:02}:{s:02}.{us:06}"),
            })
        }
        Type::TIMESTAMP | Type::TIMESTAMPTZ => {
            let raw = row.try_get::<_, PgRawBytes>(idx).ok()?;
            let pg_micros = i64::from_be_bytes(raw.0.try_into().ok()?);
            let (y, m, d, h, min, s, us) = pg_micros_to_ymdhmsu(pg_micros)?;
            let aware = *col.type_() == Type::TIMESTAMPTZ;
            let offset = if aware { "+00:00" } else { "" };
            Some(WireParam::DateTime {
                pg_micros,
                iso: format!("{y:04}-{m:02}-{d:02} {h:02}:{min:02}:{s:02}.{us:06}{offset}"),
                aware,
            })
        }
        Type::INTERVAL => {
            let raw = row.try_get::<_, PgRawBytes>(idx).ok()?;
            let bytes: [u8; 16] = raw.0.try_into().ok()?;
            let months = i32::from_be_bytes(bytes[12..].try_into().ok()?);
            if months != 0 {
                return None;
            }
            let days = i32::from_be_bytes(bytes[8..12].try_into().ok()?);
            let micros = i64::from_be_bytes(bytes[..8].try_into().ok()?);
            pg_interval_to_dsu(days, micros, months)?;
            Some(WireParam::Duration { days, micros })
        }
        Type::INT2 => row
            .try_get::<_, Option<i16>>(idx)
            .ok()?
            .map(|v| WireParam::Int(i64::from(v))),
        Type::INT4 => row
            .try_get::<_, Option<i32>>(idx)
            .ok()?
            .map(|v| WireParam::Int(i64::from(v))),
        Type::INT8 => row.try_get::<_, Option<i64>>(idx).ok()?.map(WireParam::Int),
        Type::TEXT | Type::VARCHAR | Type::BPCHAR => row
            .try_get::<_, Option<String>>(idx)
            .ok()?
            .map(WireParam::Str),
        Type::UUID => {
            let raw = row.try_get::<_, Option<PgRawBytes>>(idx).ok()??;
            let arr: [u8; 16] = raw.0.try_into().ok()?;
            Some(WireParam::Uuid(arr))
        }
        _ => None,
    }
}

#[cfg(feature = "python")]
impl AsyncPgClientEntry {
    async fn exec_unnamed_write_step(
        &self,
        django_sql: &str,
        params: &[WireParam],
        want_rows: bool,
    ) -> Result<AsyncWriteOutcome, AsyncPgWriteErr> {
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != params.len() {
            return Err(AsyncPgWriteErr::Fallback);
        }
        if params.is_empty() {
            return if want_rows {
                self.client
                    .query_typed(&pg_sql, &[])
                    .await
                    .map(AsyncWriteOutcome::Returning)
                    .map_err(AsyncPgWriteErr::Pg)
            } else {
                self.client
                    .execute_typed(&pg_sql, &[])
                    .await
                    .map(AsyncWriteOutcome::Affected)
                    .map_err(AsyncPgWriteErr::Pg)
            };
        }
        let encoded = encode_wire_params_unnamed(params).map_err(|_| AsyncPgWriteErr::Fallback)?;
        let typed_refs: Vec<(&(dyn ToSql + Sync), postgres::types::Type)> = encoded
            .iter()
            .map(|(p, ty)| (p as &(dyn ToSql + Sync), ty.clone()))
            .collect();
        let res = if want_rows {
            self.client
                .query_typed(&pg_sql, &typed_refs)
                .await
                .map(AsyncWriteOutcome::Returning)
        } else {
            self.client
                .execute_typed(&pg_sql, &typed_refs)
                .await
                .map(AsyncWriteOutcome::Affected)
        };
        res.map_err(AsyncPgWriteErr::Pg)
    }

    async fn get_or_prepare_pg(
        &mut self,
        django_sql: &str,
        param_oids: &[u32],
    ) -> Result<(AsyncPgStatement, usize), AsyncPgWriteErr> {
        if let Some((stmt, cnt)) = self.stmts.get_mut(django_sql, PgSqlMode::Django, param_oids) {
            return Ok((stmt.clone(), *cnt));
        }
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        if count != param_oids.len() {
            return Err(AsyncPgWriteErr::Fallback);
        }
        let prep_types = build_pg_prepare_types(param_oids);
        let stmt = if prep_types.is_empty() {
            self.client.prepare(&pg_sql).await
        } else {
            self.client.prepare_typed(&pg_sql, &prep_types).await
        }
        .map_err(AsyncPgWriteErr::Pg)?;
        let (_, evicted) = self.stmts.insert_value(
            django_sql,
            PgSqlMode::Django,
            param_oids,
            (stmt.clone(), count),
        );
        drop(evicted);
        Ok((stmt, count))
    }

    async fn exec_query_in_tx(
        &mut self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, AsyncPgWriteErr> {
        match self.exec_write_in_tx(django_sql, params, true).await? {
            AsyncWriteOutcome::Returning(rows) => Ok(rows),
            AsyncWriteOutcome::Affected(_) => Ok(Vec::new()),
            AsyncWriteOutcome::Fallback => Err(AsyncPgWriteErr::Fallback),
        }
    }

    async fn exec_write_in_tx(
        &mut self,
        django_sql: &str,
        params: &[WireParam],
        want_rows: bool,
    ) -> Result<AsyncWriteOutcome, AsyncPgWriteErr> {
        let param_oids = infer_wire_param_oids_inline(params);
        let oids_slice = param_oids.as_slice();
        if !self.should_prepare(django_sql, oids_slice) {
            let out = self
                .exec_unnamed_write_step(django_sql, params, want_rows)
                .await?;
            self.record_hit(django_sql, oids_slice);
            return Ok(out);
        }
        let (stmt, expected_params) = self.get_or_prepare_pg(django_sql, oids_slice).await?;
        if expected_params != params.len() {
            return Ok(AsyncWriteOutcome::Fallback);
        }
        if params.is_empty() {
            return if want_rows {
                self.client
                    .query(&stmt, &[])
                    .await
                    .map(AsyncWriteOutcome::Returning)
                    .map_err(AsyncPgWriteErr::Pg)
            } else {
                self.client
                    .execute(&stmt, &[])
                    .await
                    .map(AsyncWriteOutcome::Affected)
                    .map_err(AsyncPgWriteErr::Pg)
            };
        }
        let Ok(bound) = bind_pg_params(params, stmt.params()) else {
            return Ok(AsyncWriteOutcome::Fallback);
        };
        let mut stack_refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP];
        let heap_refs: Vec<&(dyn ToSql + Sync)>;
        let param_slice: &[&(dyn ToSql + Sync)] = if bound.len() <= PG_STACK_PARAM_CAP {
            stack_refs = [&bound[0]; PG_STACK_PARAM_CAP];
            for (dst, src) in stack_refs.iter_mut().zip(bound.iter()) {
                *dst = src;
            }
            &stack_refs[..bound.len()]
        } else {
            heap_refs = bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
            &heap_refs
        };
        if want_rows {
            self.client
                .query(&stmt, param_slice)
                .await
                .map(AsyncWriteOutcome::Returning)
                .map_err(AsyncPgWriteErr::Pg)
        } else {
            self.client
                .execute(&stmt, param_slice)
                .await
                .map(AsyncWriteOutcome::Affected)
                .map_err(AsyncPgWriteErr::Pg)
        }
    }

    async fn exec_write_batch_in_tx(
        &mut self,
        statements: &[AsyncBatchStmt],
    ) -> Result<Option<Vec<AsyncBatchResult>>, AsyncPgWriteErr> {
        let mut results = Vec::with_capacity(statements.len());
        for stmt_spec in statements {
            match self
                .exec_write_in_tx(&stmt_spec.sql, &stmt_spec.params, stmt_spec.want_rows)
                .await?
            {
                AsyncWriteOutcome::Fallback => return Ok(None),
                AsyncWriteOutcome::Affected(n) => results.push(AsyncBatchResult::Affected(n)),
                AsyncWriteOutcome::Returning(rows) => results.push(AsyncBatchResult::Rows(rows)),
            }
        }
        Ok(Some(results))
    }

    async fn exec_select_for_update_and_write_in_tx(
        &mut self,
        select_sql: &str,
        select_params: &[WireParam],
        pk_col_idx: PgKeyColumns,
        update_spec: Option<(&str, &[WireParam])>,
    ) -> Result<AsyncSelectForUpdateOutcome, AsyncPgWriteErr> {
        let rows = match self.exec_query_in_tx(select_sql, select_params).await {
            Ok(r) => r,
            Err(AsyncPgWriteErr::Fallback) => return Ok(AsyncSelectForUpdateOutcome::Fallback),
            Err(e) => return Err(e),
        };
        if rows.len() != 1 || update_spec.is_none() {
            return Ok(AsyncSelectForUpdateOutcome::Done { rows, affected: 0 });
        }
        let (upd_sql, upd_prefix) = update_spec.expect("some");
        let Some(full_upd_params) = pk_col_idx.update_params(&rows[0], upd_prefix) else {
            return Ok(AsyncSelectForUpdateOutcome::Fallback);
        };
        match self.exec_write_in_tx(upd_sql, &full_upd_params, false).await? {
            AsyncWriteOutcome::Fallback => Ok(AsyncSelectForUpdateOutcome::Fallback),
            AsyncWriteOutcome::Affected(n) => Ok(AsyncSelectForUpdateOutcome::Done {
                rows,
                affected: n,
            }),
            AsyncWriteOutcome::Returning(r) => Ok(AsyncSelectForUpdateOutcome::Done {
                rows,
                affected: r.len() as u64,
            }),
        }
    }
}

#[cfg(feature = "python")]
impl AsyncPgDsnPool {
    async fn acquire_permit_write(
        &self,
    ) -> Result<tokio::sync::SemaphorePermit<'_>, AsyncPgWriteErr> {
        self.acquire_permit().await.map_err(|e| match e {
            WireError::AcquireTimeout(msg) => AsyncPgWriteErr::AcquireTimeout(msg),
            _ => AsyncPgWriteErr::Fallback,
        })
    }

    async fn execute_write(
        &self,
        django_sql: &str,
        params: &[WireParam],
        returning_single: bool,
    ) -> Result<AsyncWriteOutcome, AsyncPgWriteErr> {
        let _permit = self.acquire_permit_write().await?;
        let _in_use = AsyncPoolInUseGuard::new(&self.counters);
        let param_oids = infer_wire_param_oids_inline(params);
        let oids_slice = param_oids.as_slice();

        for attempt in 0..2 {
            let mut entry = self
                .checkout()
                .await
                .map_err(|_| AsyncPgWriteErr::Fallback)?;
            if !entry.should_prepare(django_sql, oids_slice) {
                match entry
                    .exec_unnamed_write_step(django_sql, params, returning_single)
                    .await
                {
                    Ok(res) => {
                        entry.record_hit(django_sql, oids_slice);
                        self.checkin(entry).await;
                        return Ok(res);
                    }
                    Err(AsyncPgWriteErr::Fallback) => {
                        self.checkin(entry).await;
                        return Ok(AsyncWriteOutcome::Fallback);
                    }
                    Err(AsyncPgWriteErr::Pg(e)) => {
                        if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Err(AsyncPgWriteErr::Pg(e));
                    }
                    Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                        if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                    }
                }
            }
            let (stmt, expected_params) = match entry.get_or_prepare_pg(django_sql, oids_slice).await
            {
                Ok(pair) => pair,
                Err(AsyncPgWriteErr::Fallback) => {
                    self.checkin(entry).await;
                    return Ok(AsyncWriteOutcome::Fallback);
                }
                Err(AsyncPgWriteErr::Pg(e)) if attempt == 0 && e.as_db_error().is_none() => {
                    continue;
                }
                Err(AsyncPgWriteErr::Pg(e)) => {
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
                Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                }
            };
            if expected_params != params.len() {
                self.checkin(entry).await;
                return Ok(AsyncWriteOutcome::Fallback);
            }
            if params.is_empty() {
                let outcome = if returning_single {
                    entry
                        .client
                        .query(&stmt, &[])
                        .await
                        .map(AsyncWriteOutcome::Returning)
                } else {
                    entry
                        .client
                        .execute(&stmt, &[])
                        .await
                        .map(AsyncWriteOutcome::Affected)
                };
                match outcome {
                    Ok(res) => {
                        self.checkin(entry).await;
                        return Ok(res);
                    }
                    Err(e) => {
                        if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Err(AsyncPgWriteErr::Pg(e));
                    }
                }
            }
            let bound = match bind_pg_params(params, stmt.params()) {
                Ok(b) => b,
                Err(_) => {
                    self.checkin(entry).await;
                    return Ok(AsyncWriteOutcome::Fallback);
                }
            };
            let mut stack_refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP];
            let heap_refs: Vec<&(dyn ToSql + Sync)>;
            let param_slice: &[&(dyn ToSql + Sync)] = if bound.len() <= PG_STACK_PARAM_CAP {
                stack_refs = [&bound[0]; PG_STACK_PARAM_CAP];
                for (dst, src) in stack_refs.iter_mut().zip(bound.iter()) {
                    *dst = src;
                }
                &stack_refs[..bound.len()]
            } else {
                heap_refs = bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
                &heap_refs
            };
            let outcome = if returning_single {
                entry
                    .client
                    .query(&stmt, param_slice)
                    .await
                    .map(AsyncWriteOutcome::Returning)
            } else {
                entry
                    .client
                    .execute(&stmt, param_slice)
                    .await
                    .map(AsyncWriteOutcome::Affected)
            };
            match outcome {
                Ok(res) => {
                    self.checkin(entry).await;
                    return Ok(res);
                }
                Err(e) => {
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
            }
        }
        Ok(AsyncWriteOutcome::Fallback)
    }

    async fn execute_write_returning(
        &self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Option<Vec<PgRow>>, AsyncPgWriteErr> {
        match self.execute_write(django_sql, params, true).await? {
            AsyncWriteOutcome::Fallback => Ok(None),
            AsyncWriteOutcome::Returning(rows) => Ok(Some(rows)),
            AsyncWriteOutcome::Affected(_) => Ok(Some(Vec::new())),
        }
    }

    async fn execute_write_batch(
        &self,
        statements: &[AsyncBatchStmt],
        atomic: bool,
    ) -> Result<Option<Vec<AsyncBatchResult>>, AsyncPgWriteErr> {
        if statements.is_empty() {
            return Ok(Some(Vec::new()));
        }
        let _permit = self.acquire_permit_write().await?;
        let _in_use = AsyncPoolInUseGuard::new(&self.counters);
        let mut entry = self
            .checkout()
            .await
            .map_err(|_| AsyncPgWriteErr::Fallback)?;

        let use_unnamed = statements.iter().any(|stmt_spec| {
            let oids = infer_wire_param_oids_inline(&stmt_spec.params);
            !entry.should_prepare(&stmt_spec.sql, oids.as_slice())
        });
        if use_unnamed {
            if atomic
                && let Err(e) = entry.client.batch_execute("BEGIN").await
            {
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            let mut results: Vec<AsyncBatchResult> = Vec::with_capacity(statements.len());
            for stmt_spec in statements {
                match entry
                    .exec_unnamed_write_step(
                        &stmt_spec.sql,
                        &stmt_spec.params,
                        stmt_spec.want_rows,
                    )
                    .await
                {
                    Ok(AsyncWriteOutcome::Affected(n)) => {
                        results.push(AsyncBatchResult::Affected(n));
                    }
                    Ok(AsyncWriteOutcome::Returning(rows)) => {
                        results.push(AsyncBatchResult::Rows(rows));
                    }
                    Ok(AsyncWriteOutcome::Fallback) | Err(AsyncPgWriteErr::Fallback) => {
                        if atomic && !entry.client.is_closed() {
                            if entry.client.batch_execute("ROLLBACK").await.is_ok() {
                                self.checkin(entry).await;
                            }
                        } else if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Ok(None);
                    }
                    Err(AsyncPgWriteErr::Pg(e)) => {
                        if atomic && !entry.client.is_closed() {
                            if entry.client.batch_execute("ROLLBACK").await.is_ok() {
                                self.checkin(entry).await;
                            }
                        } else if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Err(AsyncPgWriteErr::Pg(e));
                    }
                    Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                        if atomic && !entry.client.is_closed() {
                            if entry.client.batch_execute("ROLLBACK").await.is_ok() {
                                self.checkin(entry).await;
                            }
                        } else if !entry.client.is_closed() {
                            self.checkin(entry).await;
                        }
                        return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                    }
                }
            }
            if atomic
                && let Err(e) = entry.client.batch_execute("COMMIT").await
            {
                if !entry.client.is_closed() {
                    let _ = entry.client.batch_execute("ROLLBACK").await;
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            for stmt_spec in statements {
                let oids = infer_wire_param_oids_inline(&stmt_spec.params);
                entry.record_hit(&stmt_spec.sql, oids.as_slice());
            }
            self.checkin(entry).await;
            return Ok(Some(results));
        }

        let mut prepared: Vec<AsyncPgStatement> = Vec::with_capacity(statements.len());
        for stmt_spec in statements {
            let oids = infer_wire_param_oids_inline(&stmt_spec.params);
            match entry
                .get_or_prepare_pg(&stmt_spec.sql, oids.as_slice())
                .await
            {
                Ok((stmt, expected)) if expected == stmt_spec.params.len() => {
                    prepared.push(stmt);
                }
                Ok(_) | Err(AsyncPgWriteErr::Fallback) => {
                    self.checkin(entry).await;
                    return Ok(None);
                }
                Err(AsyncPgWriteErr::Pg(e)) => {
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
                Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                }
            }
        }

        let mut bound_all = Vec::with_capacity(statements.len());
        for (stmt_spec, stmt) in statements.iter().zip(prepared.iter()) {
            if stmt_spec.params.is_empty() {
                bound_all.push(Vec::new());
            } else {
                match bind_pg_params(&stmt_spec.params, stmt.params()) {
                    Ok(b) => bound_all.push(b),
                    Err(_) => {
                        self.checkin(entry).await;
                        return Ok(None);
                    }
                }
            }
        }

        if atomic
            && let Err(e) = entry.client.batch_execute("BEGIN").await
        {
            if !entry.client.is_closed() {
                self.checkin(entry).await;
            }
            return Err(AsyncPgWriteErr::Pg(e));
        }

        let mut results: Vec<AsyncBatchResult> = Vec::with_capacity(statements.len());
        for ((stmt_spec, stmt), bound) in statements
            .iter()
            .zip(prepared.iter())
            .zip(bound_all.iter())
        {
            let param_refs: Vec<&(dyn ToSql + Sync)> =
                bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
            let step_res = if stmt_spec.want_rows {
                entry
                    .client
                    .query(stmt, &param_refs)
                    .await
                    .map(AsyncBatchResult::Rows)
            } else {
                entry
                    .client
                    .execute(stmt, &param_refs)
                    .await
                    .map(AsyncBatchResult::Affected)
            };
            match step_res {
                Ok(res) => results.push(res),
                Err(e) => {
                    if atomic && !entry.client.is_closed() {
                        if entry.client.batch_execute("ROLLBACK").await.is_ok() {
                            self.checkin(entry).await;
                        }
                    } else if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
            }
        }

        if atomic
            && let Err(e) = entry.client.batch_execute("COMMIT").await
        {
            if !entry.client.is_closed() {
                let _ = entry.client.batch_execute("ROLLBACK").await;
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
            }
            return Err(AsyncPgWriteErr::Pg(e));
        }

        self.checkin(entry).await;
        Ok(Some(results))
    }

    async fn execute_select_for_update_and_write(
        &self,
        select_sql: &str,
        select_params: &[WireParam],
        pk_col_idx: PgKeyColumns,
        update_spec: Option<(&str, &[WireParam])>,
    ) -> Result<AsyncSelectForUpdateOutcome, AsyncPgWriteErr> {
        let _permit = self.acquire_permit_write().await?;
        let _in_use = AsyncPoolInUseGuard::new(&self.counters);
        let mut entry = self
            .checkout()
            .await
            .map_err(|_| AsyncPgWriteErr::Fallback)?;

        let sel_oids = infer_wire_param_oids_inline(select_params);
        if !entry.should_prepare(select_sql, sel_oids.as_slice()) {
            if let Err(e) = entry.client.batch_execute("BEGIN").await {
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            let rows = match entry
                .exec_unnamed_write_step(select_sql, select_params, true)
                .await
            {
                Ok(AsyncWriteOutcome::Returning(r)) => r,
                Ok(_) | Err(AsyncPgWriteErr::Fallback) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Ok(AsyncSelectForUpdateOutcome::Fallback);
                }
                Err(AsyncPgWriteErr::Pg(e)) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
                Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                }
            };
            if rows.len() != 1 || update_spec.is_none() {
                let end_sql = if rows.len() == 1 { "COMMIT" } else { "ROLLBACK" };
                if !entry.client.is_closed() && entry.client.batch_execute(end_sql).await.is_ok() {
                    entry.record_hit(select_sql, sel_oids.as_slice());
                    self.checkin(entry).await;
                }
                return Ok(AsyncSelectForUpdateOutcome::Done { rows, affected: 0 });
            }
            let (upd_sql, upd_prefix) = update_spec.expect("some");
            let Some(full_upd_params) = pk_col_idx.update_params(&rows[0], upd_prefix) else {
                if !entry.client.is_closed()
                    && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Ok(AsyncSelectForUpdateOutcome::Fallback);
            };
            let affected = match entry
                .exec_unnamed_write_step(upd_sql, &full_upd_params, false)
                .await
            {
                Ok(AsyncWriteOutcome::Affected(n)) => n,
                Ok(_) | Err(AsyncPgWriteErr::Fallback) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Ok(AsyncSelectForUpdateOutcome::Fallback);
                }
                Err(AsyncPgWriteErr::Pg(e)) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::Pg(e));
                }
                Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                    if !entry.client.is_closed()
                        && entry.client.batch_execute("ROLLBACK").await.is_ok()
                    {
                        self.checkin(entry).await;
                    }
                    return Err(AsyncPgWriteErr::AcquireTimeout(msg));
                }
            };
            if let Err(e) = entry.client.batch_execute("COMMIT").await {
                if !entry.client.is_closed() {
                    let _ = entry.client.batch_execute("ROLLBACK").await;
                    if !entry.client.is_closed() {
                        self.checkin(entry).await;
                    }
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            entry.record_hit(select_sql, sel_oids.as_slice());
            let upd_oids = infer_wire_param_oids_inline(&full_upd_params);
            entry.record_hit(upd_sql, upd_oids.as_slice());
            self.checkin(entry).await;
            return Ok(AsyncSelectForUpdateOutcome::Done { rows, affected });
        }
        let (sel_stmt, sel_expected) = match entry
            .get_or_prepare_pg(select_sql, sel_oids.as_slice())
            .await
        {
            Ok(pair) => pair,
            Err(AsyncPgWriteErr::Fallback) => {
                self.checkin(entry).await;
                return Ok(AsyncSelectForUpdateOutcome::Fallback);
            }
            Err(AsyncPgWriteErr::Pg(e)) => {
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::AcquireTimeout(msg));
            }
        };
        if sel_expected != select_params.len() {
            self.checkin(entry).await;
            return Ok(AsyncSelectForUpdateOutcome::Fallback);
        }
        let sel_bound = if select_params.is_empty() {
            Vec::new()
        } else {
            match bind_pg_params(select_params, sel_stmt.params()) {
                Ok(b) => b,
                Err(_) => {
                    self.checkin(entry).await;
                    return Ok(AsyncSelectForUpdateOutcome::Fallback);
                }
            }
        };
        let sel_refs: Vec<&(dyn ToSql + Sync)> =
            sel_bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();

        if let Err(e) = entry.client.batch_execute("BEGIN").await {
            if !entry.client.is_closed() {
                self.checkin(entry).await;
            }
            return Err(AsyncPgWriteErr::Pg(e));
        }

        let rows = match entry.client.query(&sel_stmt, &sel_refs).await {
            Ok(r) => r,
            Err(e) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
        };

        if rows.len() != 1 || update_spec.is_none() {
            let end_sql = if rows.len() == 1 { "COMMIT" } else { "ROLLBACK" };
            if !entry.client.is_closed() && entry.client.batch_execute(end_sql).await.is_ok() {
                self.checkin(entry).await;
            }
            return Ok(AsyncSelectForUpdateOutcome::Done { rows, affected: 0 });
        }

        let (upd_sql, upd_prefix) = update_spec.expect("some");
        let Some(full_upd_params) = pk_col_idx.update_params(&rows[0], upd_prefix) else {
            if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok() {
                self.checkin(entry).await;
            }
            return Ok(AsyncSelectForUpdateOutcome::Fallback);
        };
        let upd_oids = infer_wire_param_oids_inline(&full_upd_params);
        let (upd_stmt, upd_expected) = match entry
            .get_or_prepare_pg(upd_sql, upd_oids.as_slice())
            .await
        {
            Ok(pair) => pair,
            Err(AsyncPgWriteErr::Fallback) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Ok(AsyncSelectForUpdateOutcome::Fallback);
            }
            Err(AsyncPgWriteErr::Pg(e)) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
            Err(AsyncPgWriteErr::AcquireTimeout(msg)) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::AcquireTimeout(msg));
            }
        };
        if upd_expected != full_upd_params.len() {
            if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok() {
                self.checkin(entry).await;
            }
            return Ok(AsyncSelectForUpdateOutcome::Fallback);
        }
        let upd_bound = match bind_pg_params(&full_upd_params, upd_stmt.params()) {
            Ok(b) => b,
            Err(_) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Ok(AsyncSelectForUpdateOutcome::Fallback);
            }
        };
        let upd_refs: Vec<&(dyn ToSql + Sync)> =
            upd_bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
        let affected = match entry.client.execute(&upd_stmt, &upd_refs).await {
            Ok(n) => n,
            Err(e) => {
                if !entry.client.is_closed() && entry.client.batch_execute("ROLLBACK").await.is_ok()
                {
                    self.checkin(entry).await;
                }
                return Err(AsyncPgWriteErr::Pg(e));
            }
        };
        if let Err(e) = entry.client.batch_execute("COMMIT").await {
            if !entry.client.is_closed() {
                let _ = entry.client.batch_execute("ROLLBACK").await;
                if !entry.client.is_closed() {
                    self.checkin(entry).await;
                }
            }
            return Err(AsyncPgWriteErr::Pg(e));
        }
        self.checkin(entry).await;
        Ok(AsyncSelectForUpdateOutcome::Done { rows, affected })
    }
}

#[cfg(feature = "python")]
pub(crate) fn run_async_pg_write(
    dsn: &str,
    prepare_threshold: Option<usize>,
    django_sql: &str,
    params: &[WireParam],
    returning_single: bool,
) -> Result<AsyncWriteOutcome, AsyncPgWriteErr> {
    let pool = get_async_pg_pool_with_threshold(dsn, prepare_threshold)
        .map_err(|_| AsyncPgWriteErr::Fallback)?;
    let rt = get_async_pg_runtime().map_err(|_| AsyncPgWriteErr::Fallback)?;
    rt.block_on(pool.execute_write(django_sql, params, returning_single))
}

#[cfg(feature = "python")]
pub(crate) fn run_async_pg_write_returning(
    dsn: &str,
    prepare_threshold: Option<usize>,
    django_sql: &str,
    params: &[WireParam],
) -> Result<Option<Vec<PgRow>>, AsyncPgWriteErr> {
    let pool = get_async_pg_pool_with_threshold(dsn, prepare_threshold)
        .map_err(|_| AsyncPgWriteErr::Fallback)?;
    let rt = get_async_pg_runtime().map_err(|_| AsyncPgWriteErr::Fallback)?;
    rt.block_on(pool.execute_write_returning(django_sql, params))
}

#[cfg(feature = "python")]
pub(crate) fn run_async_pg_write_batch(
    dsn: &str,
    prepare_threshold: Option<usize>,
    statements: &[AsyncBatchStmt],
    atomic: bool,
) -> Result<Option<Vec<AsyncBatchResult>>, AsyncPgWriteErr> {
    let pool = get_async_pg_pool_with_threshold(dsn, prepare_threshold)
        .map_err(|_| AsyncPgWriteErr::Fallback)?;
    let rt = get_async_pg_runtime().map_err(|_| AsyncPgWriteErr::Fallback)?;
    rt.block_on(pool.execute_write_batch(statements, atomic))
}

#[cfg(feature = "python")]
pub(crate) fn run_async_pg_select_for_update_and_write(
    dsn: &str,
    prepare_threshold: Option<usize>,
    select_sql: &str,
    select_params: &[WireParam],
    pk_col_idx: PgKeyColumns,
    update_spec: Option<(&str, &[WireParam])>,
) -> Result<AsyncSelectForUpdateOutcome, AsyncPgWriteErr> {
    let pool = get_async_pg_pool_with_threshold(dsn, prepare_threshold)
        .map_err(|_| AsyncPgWriteErr::Fallback)?;
    let rt = get_async_pg_runtime().map_err(|_| AsyncPgWriteErr::Fallback)?;
    rt.block_on(pool.execute_select_for_update_and_write(
        select_sql,
        select_params,
        pk_col_idx,
        update_spec,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::wire_exec::PgNumeric;
    use postgres::types::{FromSql, Type};

    #[test]
    fn unified_sqlite_session_memory_atomic_and_savepoint_visibility() {
        let mut session = SqliteSessionCore::open(":memory:", true, 5000).unwrap();
        session.isolation_level = None;
        session
            .conn_mut()
            .unwrap()
            .execute_batch(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, score INTEGER);
                 INSERT INTO items VALUES (1, 'initial', 10);",
            )
            .unwrap();

        let query_names = |sess: &mut SqliteSessionCore| -> Vec<(i64, String)> {
            sess.with_wire_rows(
                "SELECT id, name FROM items WHERE score >= %s ORDER BY id ASC",
                &[WireParam::Int(0)],
                |rows| {
                    let mut out = Vec::new();
                    while let Some(r) = rows.next().unwrap() {
                        out.push((r.get::<_, i64>(0).unwrap(), r.get::<_, String>(1).unwrap()));
                    }
                    Ok(out)
                },
            )
            .unwrap()
        };

        assert_eq!(query_names(&mut session), vec![(1, "initial".to_string())]);

        // Enter explicit transaction, write uncommitted row, verify immediate direct wire visibility
        session.conn_mut().unwrap().execute_batch("BEGIN").unwrap();
        assert!(!session.conn_mut().unwrap().is_autocommit());
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO items VALUES (2, 'outer', 20)", [])
            .unwrap();
        assert_eq!(
            query_names(&mut session),
            vec![(1, "initial".to_string()), (2, "outer".to_string())]
        );

        // Nested savepoint: write inner row, observe it, roll back savepoint, verify outer preserved
        session
            .conn_mut()
            .unwrap()
            .execute_batch("SAVEPOINT sp1")
            .unwrap();
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO items VALUES (3, 'inner', 30)", [])
            .unwrap();
        assert_eq!(
            query_names(&mut session),
            vec![
                (1, "initial".to_string()),
                (2, "outer".to_string()),
                (3, "inner".to_string())
            ]
        );
        session
            .conn_mut()
            .unwrap()
            .execute_batch("ROLLBACK TO SAVEPOINT sp1; RELEASE SAVEPOINT sp1")
            .unwrap();
        assert_eq!(
            query_names(&mut session),
            vec![(1, "initial".to_string()), (2, "outer".to_string())]
        );

        // Outer rollback restores initial committed state
        session
            .conn_mut()
            .unwrap()
            .execute_batch("ROLLBACK")
            .unwrap();
        assert!(session.conn_mut().unwrap().is_autocommit());
        assert_eq!(query_names(&mut session), vec![(1, "initial".to_string())]);

        // Explicit commit persists to committed state
        session.conn_mut().unwrap().execute_batch("BEGIN").unwrap();
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO items VALUES (4, 'committed', 40)", [])
            .unwrap();
        session.conn_mut().unwrap().execute_batch("COMMIT").unwrap();
        assert_eq!(
            query_names(&mut session),
            vec![(1, "initial".to_string()), (4, "committed".to_string())]
        );
    }

    #[test]
    fn pg_numeric_round_trip_encoding_and_decoding() {
        let cases = [
            "0",
            "0.00",
            "123.45",
            "-0.0075",
            "50000",
            "0.000012",
            "9876543210.123456",
            "-42.75",
        ];
        for case in cases {
            let mut buf = BytesMut::new();
            encode_pg_numeric_str(case, &mut buf).unwrap();
            let decoded = PgNumeric::from_sql(&Type::NUMERIC, &buf).unwrap();
            assert_eq!(decoded.to_decimal_string().as_deref(), Some(case));
        }
        let mut nan_buf = BytesMut::new();
        encode_pg_numeric_str("NaN", &mut nan_buf).unwrap();
        let nan_dec = PgNumeric::from_sql(&Type::NUMERIC, &nan_buf).unwrap();
        assert!(nan_dec.is_nan());
    }

    #[test]
    fn sql_statement_classification_helpers() {
        assert!(!has_multiple_sql_statements("SELECT 'a;b' FROM t;"));
        assert!(has_multiple_sql_statements("ALTER TABLE t ADD x INT; SET CONSTRAINTS ALL IMMEDIATE"));
        assert!(is_dml_keyword(first_sql_keyword("  INSERT INTO t VALUES (1)")));
        assert!(is_dml_keyword(first_sql_keyword("update t set a = 1")));
        assert!(!is_dml_keyword(first_sql_keyword("SELECT * FROM t")));
        assert!(is_rollback_to_savepoint("ROLLBACK TO SAVEPOINT \"s1\""));
        assert!(!is_rollback_to_savepoint("ROLLBACK"));
    }

    #[test]
    fn transaction_commands_distinguish_savepoints_and_chained_transactions() {
        use PgTransactionCommand::*;
        assert_eq!(pg_transaction_command("START /* x */ TRANSACTION"), Some(Begin));
        assert_eq!(pg_transaction_command("ROLLBACK TRANSACTION TO s"), Some(RollbackTo));
        assert_eq!(
            pg_transaction_command("/* trace */ COMMIT WORK AND /* x */ CHAIN;"),
            Some(Finish { rollback: false, chain: true })
        );
        assert_eq!(
            pg_transaction_command("abort and no chain"),
            Some(Finish { rollback: true, chain: false })
        );
        assert_eq!(pg_transaction_command("COMMIT PREPARED 'tx'"), None);
        assert_eq!(pg_transaction_command("SELECT 'BEGIN'"), None);
    }

    #[test]
    fn batch_commands_skip_empty_statements_comments_and_quoted_delimiters() {
        use PgTransactionCommand::*;
        let sql = r#"; /* x; /* y */ */ SELECT E'it\'s; COMMIT', "a; END", 1 AS val$tag$;
            ; DO $body$ BEGIN PERFORM 1; END; $body$; -- ROLLBACK
            BEGIN; SELECT 'a''; COMMIT'; ROLLBACK TO s; END; ;"#;
        assert!(is_pg_transaction_control_batch("; /* x */ START TRANSACTION"));
        assert!(is_pg_transaction_control_batch("ROLLBACK TO SAVEPOINT a"));
        assert!(!is_pg_transaction_control_batch("SELECT 'BEGIN'"));
        assert!(is_pg_batch(sql));
        assert!(!is_pg_batch("SELECT ';' /* ; */;"));
        assert!(!is_pg_batch("CREATE RULE r AS ON INSERT TO t DO (SELECT 1; SELECT 2);"));
        assert_eq!(
            pg_batch_statements(sql).map(pg_transaction_command).collect::<Vec<_>>(),
            vec![None, None, Some(Begin), None, Some(RollbackTo),
                 Some(Finish { rollback: false, chain: false })]
        );
    }

    #[test]
    fn async_pg_pool_registry_lifecycle() {
        let p1 = get_async_pg_pool("host=localhost port=5432 dbname=postgres").unwrap();
        let p2 = get_async_pg_pool("host=localhost port=5432 dbname=postgres").unwrap();
        assert!(Arc::ptr_eq(&p1, &p2));
        close_all_async_pg_pools();
        let p3 = get_async_pg_pool("host=localhost port=5432 dbname=postgres").unwrap();
        assert!(!Arc::ptr_eq(&p1, &p3));
        close_all_async_pg_pools();
    }

    #[test]
    fn pipeline_ordered_polls_first_future_strictly_before_second() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let events = std::sync::Arc::new(std::sync::Mutex::new(Vec::<&'static str>::new()));
        let e1 = Arc::clone(&events);
        let e2 = Arc::clone(&events);
        let f1 = async move {
            e1.lock().unwrap().push("begin");
            tokio::task::yield_now().await;
            e1.lock().unwrap().push("begin_done");
            Ok::<(), &'static str>(())
        };
        let f2 = async move {
            e2.lock().unwrap().push("query");
            tokio::task::yield_now().await;
            e2.lock().unwrap().push("query_done");
            Err::<i32, &'static str>("boom")
        };
        let (r1, r2) = rt.block_on(pipeline_ordered(f1, f2));
        assert_eq!(r1, Ok(()));
        assert_eq!(r2, Err("boom"));
        let log = events.lock().unwrap().clone();
        assert_eq!(log, vec!["begin", "query", "begin_done", "query_done"]);
    }

    #[test]
    fn sqlite_cached_tx_control_and_savepoints() {
        let mut session = SqliteSessionCore::open(":memory:", true, 5000).unwrap();
        session.isolation_level = None;
        session
            .conn_mut()
            .unwrap()
            .execute_batch("CREATE TABLE kv (id INTEGER PRIMARY KEY, v TEXT);")
            .unwrap();

        session.begin_tx(Some("IMMEDIATE")).unwrap();
        assert!(!session.conn_mut().unwrap().is_autocommit());
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO kv VALUES (1, 'a')", [])
            .unwrap();
        session.execute_control_sql("SAVEPOINT \"sp1\"").unwrap();
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO kv VALUES (2, 'b')", [])
            .unwrap();
        session
            .execute_control_sql("ROLLBACK TO SAVEPOINT \"sp1\"")
            .unwrap();
        session
            .execute_control_sql("RELEASE SAVEPOINT \"sp1\"")
            .unwrap();
        session.commit_tx().unwrap();
        assert!(session.conn_mut().unwrap().is_autocommit());

        let count: i64 = session
            .conn_mut()
            .unwrap()
            .query_row("SELECT COUNT(*) FROM kv", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count, 1);

        session.begin_tx(None).unwrap();
        session
            .conn_mut()
            .unwrap()
            .execute("INSERT INTO kv VALUES (3, 'c')", [])
            .unwrap();
        session.rollback_tx().unwrap();
        assert!(session.conn_mut().unwrap().is_autocommit());
        let count_after: i64 = session
            .conn_mut()
            .unwrap()
            .query_row("SELECT COUNT(*) FROM kv", [], |r| r.get(0))
            .unwrap();
        assert_eq!(count_after, 1);

        assert!(is_cacheable_sqlite_dbapi_keyword("SELECT"));
        assert!(is_cacheable_sqlite_dbapi_keyword("INSERT"));
        assert!(!is_cacheable_sqlite_dbapi_keyword("SAVEPOINT"));
        assert!(!is_cacheable_sqlite_dbapi_keyword("CREATE"));
        assert!(invalidates_sqlite_stmt_cache("DROP"));
        assert!(invalidates_sqlite_stmt_cache("ALTER"));
        assert!(invalidates_sqlite_stmt_cache("PRAGMA"));
        assert!(!invalidates_sqlite_stmt_cache("SELECT"));
    }

    #[test]
    fn pg_column_typemod_and_internal_size_match_psycopg() {
        assert_eq!(decode_pg_col_typemod(16, -1), (None, Some(1), None, None));
        assert_eq!(decode_pg_col_typemod(21, -1), (None, Some(2), None, None));
        assert_eq!(decode_pg_col_typemod(23, -1), (None, Some(4), None, None));
        assert_eq!(decode_pg_col_typemod(20, -1), (None, Some(8), None, None));
        assert_eq!(decode_pg_col_typemod(700, -1), (None, Some(4), None, None));
        assert_eq!(decode_pg_col_typemod(701, -1), (None, Some(8), None, None));
        assert_eq!(decode_pg_col_typemod(2950, -1), (None, Some(16), None, None));
        assert_eq!(decode_pg_col_typemod(1043, -1), (None, None, None, None));
        assert_eq!(decode_pg_col_typemod(1043, 46), (Some(42), None, None, None));
        assert_eq!(decode_pg_col_typemod(1042, 9), (Some(5), None, None, None));
        assert_eq!(decode_pg_col_typemod(1560, 8), (Some(8), None, None, None));
        assert_eq!(decode_pg_col_typemod(1562, 16), (Some(16), None, None, None));
        assert_eq!(decode_pg_col_typemod(1700, -1), (None, None, None, None));
        assert_eq!(
            decode_pg_col_typemod(1700, (20 << 16) + 6 + 4),
            (None, None, Some(20), Some(6))
        );
        assert_eq!(
            decode_pg_col_typemod(1700, (10 << 16) + 4),
            (None, None, Some(10), Some(0))
        );
        assert_eq!(
            decode_pg_col_typemod(1700, 657_410),
            (None, None, Some(10), Some(-2))
        );
        assert_eq!(decode_pg_col_typemod(1114, 6), (None, Some(8), Some(6), None));
        assert_eq!(decode_pg_col_typemod(1184, 6), (None, Some(8), Some(6), None));
        assert_eq!(decode_pg_col_typemod(1083, 3), (None, Some(8), Some(3), None));
        assert_eq!(decode_pg_col_typemod(1266, 4), (None, Some(12), Some(4), None));
        assert_eq!(
            decode_pg_col_typemod(1186, 0x7FFF_0003),
            (None, Some(16), Some(3), None)
        );
        assert_eq!(
            decode_pg_col_typemod(1186, 0x3C00_FFFF),
            (None, Some(16), None, None)
        );
        assert_eq!(decode_pg_col_typemod(3802, -1), (None, None, None, None));
        assert_eq!(decode_pg_col_typemod(25, -1), (None, None, None, None));
    }

    #[test]
    fn pg_oid_widening_and_binary_array_decoder() {
        assert_eq!(widen_pg_int_oid(21, 23), Some(23));
        assert_eq!(widen_pg_int_oid(23, 20), Some(20));
        assert_eq!(widen_pg_int_oid(21, 1700), Some(1700));
        assert_eq!(widen_pg_int_oid(21, 2950), None);
        assert_eq!(scalar_oid_to_array_oid(2950), 2951);
        assert_eq!(scalar_oid_to_array_oid(21), 1005);
        assert_eq!(scalar_oid_to_array_oid(23), 1007);
        assert_eq!(scalar_oid_to_array_oid(20), 1016);
        assert_eq!(scalar_oid_to_array_oid(1700), 1231);
        assert_eq!(scalar_oid_to_array_oid(25), 0);
        assert!(contains_ascii_ignore_case("SET time zone 'UTC'", "TIME ZONE"));
        assert!(!contains_ascii_ignore_case("SET CONSTRAINTS ALL IMMEDIATE", "TIME ZONE"));

        let mut empty_arr = Vec::new();
        empty_arr.extend_from_slice(&0i32.to_be_bytes());
        empty_arr.extend_from_slice(&0i32.to_be_bytes());
        empty_arr.extend_from_slice(&2950u32.to_be_bytes());
        assert_eq!(decode_pg_binary_array_1d(&empty_arr), Some((2950, vec![])));

        let mut arr_1d = Vec::new();
        arr_1d.extend_from_slice(&1i32.to_be_bytes());
        arr_1d.extend_from_slice(&1i32.to_be_bytes());
        arr_1d.extend_from_slice(&26u32.to_be_bytes());
        arr_1d.extend_from_slice(&2i32.to_be_bytes());
        arr_1d.extend_from_slice(&1i32.to_be_bytes());
        arr_1d.extend_from_slice(&(-1i32).to_be_bytes());
        arr_1d.extend_from_slice(&4i32.to_be_bytes());
        arr_1d.extend_from_slice(&42u32.to_be_bytes());
        let (oid, elems) = decode_pg_binary_array_1d(&arr_1d).unwrap();
        assert_eq!(oid, 26);
        assert_eq!(elems.len(), 2);
        assert_eq!(elems[0], None);
        assert_eq!(elems[1], Some(&42u32.to_be_bytes()[..]));
    }

    #[test]
    fn pg_error_fallback_and_message_formatting() {
        assert_eq!(pg_fallback_exception_name(Some("23505")), "IntegrityError");
        assert_eq!(pg_fallback_exception_name(Some("22012")), "DataError");
        assert_eq!(pg_fallback_exception_name(Some("42P01")), "ProgrammingError");
        assert_eq!(pg_fallback_exception_name(Some("0A000")), "NotSupportedError");
        assert_eq!(pg_fallback_exception_name(Some("XX000")), "InternalError");
        assert_eq!(pg_fallback_exception_name(Some("40P01")), "OperationalError");
        assert_eq!(pg_fallback_exception_name(None), "OperationalError");
        assert_eq!(pg_fallback_exception_name(Some("P0001")), "DatabaseError");

        assert_eq!(
            format_pg_db_error_message("duplicate key", None, None, None),
            "duplicate key"
        );
        assert_eq!(
            format_pg_db_error_message(
                "duplicate key",
                Some("Key (id)=(1) already exists."),
                Some("Use another key."),
                Some("PL/pgSQL function inline_code_block line 1 at RAISE")
            ),
            "duplicate key\nDETAIL:  Key (id)=(1) already exists.\nHINT:  Use another key.\nCONTEXT:  PL/pgSQL function inline_code_block line 1 at RAISE"
        );
    }

    #[test]
    fn infer_wire_param_oids_inline_matches_vec_across_cap_boundary() {
        for len in [0usize, 1, 8, 16, 17, 25] {
            let params: Vec<WireParam> = (0..len)
                .map(|i| match i % 5 {
                    0 => WireParam::Int(i as i64),
                    1 => WireParam::Str(format!("s{i}")),
                    2 => WireParam::Bool(i % 2 == 0),
                    3 => WireParam::Null,
                    _ => WireParam::Int(i64::from(i32::MAX) + 10),
                })
                .collect();
            let inline_oids = infer_wire_param_oids_inline(&params);
            let vec_oids = infer_wire_param_oids(&params);
            assert_eq!(inline_oids.as_slice(), vec_oids.as_slice());
            if len <= PG_STACK_PARAM_CAP {
                assert!(matches!(inline_oids, ParamOids::Inline { .. }));
            } else {
                assert!(matches!(inline_oids, ParamOids::Heap(_)));
            }
        }
    }

    #[test]
    fn pg_savepoint_releases_the_previous_scope_first() {
        assert_eq!(pg_savepoint_sql("first", None), "SAVEPOINT \"first\"");
        assert_eq!(
            pg_savepoint_sql("n\"ext", Some("pr\"ior")),
            "RELEASE SAVEPOINT \"pr\"\"ior\"; SAVEPOINT \"n\"\"ext\""
        );
    }

    #[test]
    fn pg_savepoint_pipeline_queue_rules() {
        assert_eq!(quote_pg_savepoint_ident("s1"), "\"s1\"");
        assert_eq!(quote_pg_savepoint_ident("s\"1"), "\"s\"\"1\"");

        assert_eq!(build_pg_control_batch(false, "BEGIN", &[]), None);
        assert_eq!(
            build_pg_control_batch(true, "BEGIN", &[]),
            Some("BEGIN".to_string())
        );

        let mut pending = vec![PendingControlOp::Savepoint("s1".to_string())];
        assert_eq!(
            build_pg_control_batch(true, "BEGIN", &pending),
            Some("BEGIN; SAVEPOINT \"s1\"".to_string())
        );
        assert!(try_elide_pending_savepoint_commit(&mut pending, "s1"));
        assert!(pending.is_empty());

        pending.push(PendingControlOp::Release("s0".to_string()));
        pending.push(PendingControlOp::Savepoint("s1".to_string()));
        pending.push(PendingControlOp::Savepoint("s2".to_string()));
        assert!(try_local_savepoint_rollback(&mut pending, "s1"));
        assert_eq!(
            pending,
            vec![
                PendingControlOp::Release("s0".to_string()),
                PendingControlOp::Savepoint("s1".to_string()),
            ]
        );
        assert!(try_elide_pending_savepoint_commit(&mut pending, "s1"));
        assert_eq!(pending, vec![PendingControlOp::Release("s0".to_string())]);
        assert!(!try_elide_pending_savepoint_commit(&mut pending, "s1"));

        let mut out_of_order = vec![
            PendingControlOp::Savepoint("s1".to_string()),
            PendingControlOp::Release("s0".to_string()),
        ];
        assert!(!try_local_savepoint_rollback(&mut out_of_order, "s1"));
        assert_eq!(
            build_pg_control_batch(false, "BEGIN", &out_of_order),
            Some("SAVEPOINT \"s1\"; RELEASE SAVEPOINT \"s0\"".to_string())
        );
    }

    #[test]
    fn sql_may_change_timezone_covers_set_reset_discard_and_set_config() {
        assert!(sql_may_change_timezone(
            "SELECT",
            "SELECT set_config('TimeZone', %s, false)",
            false
        ));
        assert!(sql_may_change_timezone(
            "SELECT",
            "SELECT pg_catalog.set_config('timezone', 'UTC', true)",
            false
        ));
        assert!(sql_may_change_timezone("SET", "SET TIME ZONE 'UTC'", false));
        assert!(sql_may_change_timezone(
            "SET",
            "SET LOCAL TIME ZONE 'America/New_York'",
            false
        ));
        assert!(sql_may_change_timezone(
            "SET",
            "SET timezone = 'UTC'",
            false
        ));
        assert!(sql_may_change_timezone("RESET", "RESET TIME ZONE", false));
        assert!(sql_may_change_timezone("RESET", "RESET ALL", false));
        assert!(sql_may_change_timezone("DISCARD", "DISCARD ALL", false));
        assert!(sql_may_change_timezone(
            "SELECT",
            "SELECT 1; SET TIME ZONE 'UTC'",
            true
        ));
        assert!(!sql_may_change_timezone(
            "SELECT",
            "SELECT created_at AT TIME ZONE 'UTC' FROM items",
            false
        ));
        assert!(!sql_may_change_timezone(
            "SET",
            "SET search_path TO public",
            false
        ));
    }

    #[test]
    fn pipeline_all_dispatches_all_futures_in_one_pass_and_preserves_order() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let events = std::sync::Arc::new(std::sync::Mutex::new(Vec::<String>::new()));
        let mut futs = Vec::new();
        for idx in 0..4usize {
            let ev = Arc::clone(&events);
            futs.push(async move {
                ev.lock().unwrap().push(format!("send_{idx}"));
                tokio::task::yield_now().await;
                if idx == 0 {
                    tokio::task::yield_now().await;
                }
                ev.lock().unwrap().push(format!("recv_{idx}"));
                Ok::<usize, &'static str>(idx * 10)
            });
        }
        let results = rt.block_on(pipeline_all(futs));
        assert_eq!(results, vec![Ok(0), Ok(10), Ok(20), Ok(30)]);
        let log = events.lock().unwrap().clone();
        assert_eq!(
            &log[..4],
            &["send_0", "send_1", "send_2", "send_3"],
            "all N queries must be enqueued before any response completes"
        );
    }

    #[test]
    fn pipeline_all_empty_and_error_entries_preserve_positions() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let empty: Vec<std::future::Ready<i32>> = Vec::new();
        assert_eq!(rt.block_on(pipeline_all(empty)), Vec::<i32>::new());

        let futs = vec![
            std::future::ready(Ok::<i32, &'static str>(1)),
            std::future::ready(Err::<i32, &'static str>("boom")),
            std::future::ready(Ok::<i32, &'static str>(3)),
        ];
        assert_eq!(rt.block_on(pipeline_all(futs)), vec![Ok(1), Err("boom"), Ok(3)]);
    }

    #[test]
    fn async_pool_config_validation_and_acquire_timeout() {
        assert!(validate_async_pool_config(0, Some(300.0), Some(3600.0), Some(30.0)).is_err());
        assert!(validate_async_pool_config(1, Some(0.0), Some(3600.0), Some(30.0)).is_err());
        assert!(validate_async_pool_config(1, Some(-1.0), Some(3600.0), Some(30.0)).is_err());
        assert!(validate_async_pool_config(1, Some(f64::NAN), Some(3600.0), Some(30.0)).is_err());
        assert!(validate_async_pool_config(1, Some(f64::INFINITY), None, None).is_err());
        assert!(validate_async_pool_config(1, None, Some(0.0), None).is_err());
        assert!(validate_async_pool_config(1, None, None, Some(-0.5)).is_err());

        let valid = validate_async_pool_config(2, Some(0.2), Some(0.4), Some(0.05)).unwrap();
        assert_eq!(valid.max_size, 2);
        assert_eq!(valid.idle_timeout_secs, Some(0.2));
        assert_eq!(valid.max_lifetime_secs, Some(0.4));
        assert_eq!(valid.acquire_timeout_secs, Some(0.05));

        let pool = AsyncPgDsnPool::with_config(
            "host=127.0.0.1 port=59999 dbname=unused".to_string(),
            Some(0),
            valid,
        );
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();
        rt.block_on(async {
            let _p1 = pool.acquire_permit().await.unwrap();
            let _g1 = AsyncPoolInUseGuard::new(&pool.counters);
            let _p2 = pool.acquire_permit().await.unwrap();
            let _g2 = AsyncPoolInUseGuard::new(&pool.counters);
            assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 2);

            let err = pool.acquire_permit().await.unwrap_err();
            assert!(matches!(err, WireError::AcquireTimeout(_)));
            assert_eq!(
                pool.counters.total_acquire_timeouts.load(Ordering::Relaxed),
                1
            );
        });
        assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn async_pool_registry_pid_mismatch_forgets_and_resets_stats() {
        let mut reg = PidAsyncPgPoolRegistry::new();
        assert_eq!(reg.owner_pid, std::process::id());
        let p = Arc::new(AsyncPgDsnPool::new("host=localhost port=5432 dbname=test".to_string()));
        p.counters.total_connects.fetch_add(3, Ordering::Relaxed);
        reg.pools
            .insert(("host=localhost port=5432 dbname=test".to_string(), Some(0)), p);
        reg.archived.total_checkouts = 5;

        reg.owner_pid = std::process::id().wrapping_add(1);
        reg.ensure_current_pid();
        assert_eq!(reg.owner_pid, std::process::id());
        assert!(reg.pools.is_empty());
        assert_eq!(reg.archived.total_checkouts, 0);
    }

    #[test]
    fn sqlite_session_core_records_owner_pid() {
        let core = SqliteSessionCore::open(":memory:", true, 5000).unwrap();
        assert_eq!(core.owner_pid, std::process::id());
    }

    #[test]
    fn update_assignment_parameters_use_client_binding() {
        assert!(pg_needs_client_side_binding(
            r#"/* trace */ UPDATE "where" SET "label" = /* input */ (%s) WHERE id = %s"#
        ));
        assert!(pg_needs_client_side_binding(
            "UPDATE target SET total=(SELECT n FROM source WHERE k=1), code=%s WHERE id=%s"
        ));
        assert!(!pg_needs_client_side_binding(
            "UPDATE target SET n = CAST(CASE WHEN id=%s THEN %s END AS int) WHERE n = %s"
        ));
        assert!(!pg_needs_client_side_binding(
            "UPDATE target SET n = n + 1 WHERE id=%s"
        ));
        assert!(!pg_needs_client_side_binding("SELECT * FROM target WHERE n=%s"));
    }

    #[test]
    fn first_sql_keyword_skips_leading_comments() {
        assert_eq!(first_sql_keyword("  INSERT INTO t VALUES (1)"), "INSERT");
        assert_eq!(
            first_sql_keyword("/* traceparent='00-abc' */ INSERT INTO t VALUES (1)"),
            "INSERT"
        );
        assert_eq!(
            first_sql_keyword("-- line comment\n  /* c1 */ /* c2 */ UPDATE t SET a = 1"),
            "UPDATE"
        );
        assert_eq!(first_sql_keyword("/* unclosed comment"), "");
        assert!(is_dml_keyword(first_sql_keyword(
            "/* My comment */ DELETE FROM t WHERE id = 1"
        )));
    }

    #[test]
    fn pg_needs_client_side_binding_matches_rules() {
        assert!(pg_needs_client_side_binding(
            "CREATE FUNCTION pg_temp.f() AS $$ BEGIN END; $$"
        ));
        assert!(pg_needs_client_side_binding(
            "/* comment */ EXPLAIN (FORMAT JSON) EXECUTE q (%s)"
        ));
        assert!(pg_needs_client_side_binding(
            "-- line\nDO $$ BEGIN PERFORM %s; END; $$"
        ));
        assert!(pg_needs_client_side_binding("SELECT 1; SELECT %s"));
        assert!(pg_needs_client_side_binding("SELECT $tag$hello$tag$"));
        assert!(!pg_needs_client_side_binding(
            "SELECT \"id\" FROM \"tbl\" WHERE \"x\" = %s"
        ));
        assert!(!pg_needs_client_side_binding(
            "SELECT '$100' AS price WHERE id = %s"
        ));
        assert!(!pg_needs_client_side_binding("SELECT 1;   -- trailing"));
        assert!(!pg_needs_client_side_binding(
            "SELECT 1; /* trailing /* nested */ */ "
        ));
        assert!(!pg_needs_client_side_binding("SELECT $1"));
    }

    #[test]
    fn pg_client_binding_keeps_untyped_operands_in_context() {
        for sql in [
            "SELECT %s IS NULL",
            "SELECT name FROM t WHERE (%(key)s) /* x */ IS NOT NULL",
            "SELECT jsonb_build_object('answer', %s)",
            "SELECT count(%s)",
            "SELECT (1, %s)::text",
            "SELECT pg_catalog.\"pg_typeof\" /* nested */ ((%s))",
            "SELECT CONCAT(coalesce(name, ''), %s) FROM t",
        ] {
            assert!(pg_needs_client_binding_for_params(sql, true), "{sql}");
            assert!(!pg_needs_client_binding_for_params(sql, false), "{sql}");
        }
        for sql in [
            "SELECT count(*) FROM t WHERE name = %s",
            "SELECT 'concat(%s)' FROM t WHERE name = %s",
            "SELECT name FROM t WHERE name = %s AND age IS NULL",
            "INSERT INTO t VALUES (%s, %s)",
            "SELECT 1 /* %s IS NULL */ WHERE title = %s",
        ] {
            assert!(!pg_needs_client_binding_for_params(sql, true), "{sql}");
        }
    }

    #[test]
    fn multi_stmt_invalidation_and_ddl_helpers() {
        assert!(!multi_stmt_invalidates_prepared(
            "BEGIN; LOCK TABLE \"t1\" IN ACCESS EXCLUSIVE MODE; SET CONSTRAINTS ALL DEFERRED; DELETE FROM \"t1\"; DELETE FROM \"t2\"; COMMIT;"
        ));
        assert!(!multi_stmt_invalidates_prepared(
            "TRUNCATE \"drop_log\", \"alter_items\";"
        ));
        assert!(!multi_stmt_invalidates_prepared(
            "DELETE FROM \"t\" WHERE kind = 'DROP TABLE x'; SELECT 1;"
        ));
        assert!(multi_stmt_invalidates_prepared(
            "SELECT 1; ALTER TABLE \"t1\" ADD COLUMN x int;"
        ));
        assert!(multi_stmt_invalidates_prepared(
            "BEGIN; /* comment */ DROP TABLE \"t1\"; COMMIT;"
        ));
        assert!(multi_stmt_invalidates_prepared("SELECT 1; DISCARD ALL;"));
        assert!(multi_stmt_invalidates_prepared(
            "PREPARE p1 AS SELECT 1; DEALLOCATE p1;"
        ));
        assert!(multi_stmt_invalidates_prepared(
            "BEGIN; DO $$ BEGIN PERFORM 1; END; $$; COMMIT;"
        ));

        assert!(!multi_stmt_may_change_ddl(
            "BEGIN; LOCK TABLE \"t1\" IN ACCESS EXCLUSIVE MODE; SET CONSTRAINTS ALL DEFERRED; DELETE FROM \"t1\"; COMMIT;"
        ));
        assert!(multi_stmt_may_change_ddl(
            "BEGIN; CREATE TRIGGER tr AFTER DELETE ON \"t1\" FOR EACH ROW EXECUTE FUNCTION fn(); COMMIT;"
        ));
        assert!(multi_stmt_may_change_ddl("SET search_path TO custom_schema;"));
        assert!(stmt_keyword_may_change_ddl("CREATE", "CREATE TABLE x (id int)"));
        assert!(!stmt_keyword_may_change_ddl("SET", "SET CONSTRAINTS ALL DEFERRED"));
        assert!(stmt_keyword_may_change_ddl("SET", "SET LOCAL search_path = public"));
        assert!(is_pg_no_row_ddl_or_control_keyword("CREATE"));
        assert!(is_pg_no_row_ddl_or_control_keyword("truncate"));
        assert!(is_pg_no_row_ddl_or_control_keyword("LOCK"));
        assert!(!is_pg_no_row_ddl_or_control_keyword("SELECT"));
        assert!(!is_pg_no_row_ddl_or_control_keyword("DELETE"));
        assert_eq!(
            join_sql_flush_batch(&[
                "  DELETE FROM \"a\"; ".to_string(),
                "".to_string(),
                ";".to_string(),
                "DELETE FROM \"b\";;".to_string(),
            ]),
            "DELETE FROM \"a\"; DELETE FROM \"b\""
        );
    }

    #[test]
    fn alter_sequence_restart_preserves_prepared_and_ddl_epoch() {
        assert!(is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART"
        ));
        assert!(is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART;"
        ));
        assert!(is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE IF EXISTS \"public\".\"t1_id_seq\" RESTART WITH 1;"
        ));
        assert!(is_pg_alter_sequence_restart_only(
            "/* flush */ ALTER SEQUENCE \"s\".\"my\"\"seq\" RESTART -10 -- done"
        ));
        assert!(is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"if\" RESTART"
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" START WITH 100"
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART OWNED BY NONE"
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RENAME TO \"t2_id_seq\""
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART WITH"
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART; DROP TABLE \"t1\""
        ));
        assert!(!is_pg_alter_sequence_restart_only(
            "ALTER TABLE \"t1\" ADD COLUMN z int"
        ));

        let flush_batch = "BEGIN; LOCK TABLE \"t1\" IN ACCESS EXCLUSIVE MODE; \
            SET CONSTRAINTS ALL DEFERRED; DELETE FROM \"t1\"; \
            ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART; \
            ALTER SEQUENCE \"public\".\"t2_id_seq\" RESTART; COMMIT;";
        assert!(!multi_stmt_invalidates_prepared(flush_batch));
        assert!(!multi_stmt_may_change_ddl(flush_batch));
        assert!(!stmt_keyword_may_change_ddl(
            "ALTER",
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART"
        ));
        assert!(stmt_keyword_may_change_ddl(
            "ALTER",
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" START WITH 50"
        ));
        assert!(multi_stmt_invalidates_prepared(
            "DELETE FROM \"t1\"; ALTER SEQUENCE \"public\".\"t1_id_seq\" START WITH 50;"
        ));
        assert!(multi_stmt_may_change_ddl(
            "DELETE FROM \"t1\"; ALTER SEQUENCE \"public\".\"t1_id_seq\" START WITH 50;"
        ));
        assert!(multi_stmt_invalidates_prepared(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART; ALTER TABLE \"t1\" ADD COLUMN c int;"
        ));
        assert!(multi_stmt_may_change_ddl(
            "ALTER SEQUENCE \"public\".\"t1_id_seq\" RESTART; ALTER TABLE \"t1\" ADD COLUMN c int;"
        ));

        let direct_chunks = build_pg_advanced_seq_direct_chunk_sqls(&[
            ("public".to_string(), "t1_id_seq".to_string(), 1, 100),
            ("custom".to_string(), "s\"2".to_string(), -10, 101),
        ]);
        assert_eq!(direct_chunks.len(), 1);
        assert_eq!(direct_chunks[0].1, 2);
        assert_eq!(
            direct_chunks[0].0,
            "SELECT (SELECT is_called IS DISTINCT FROM false OR last_value IS DISTINCT FROM 1 FROM \"public\".\"t1_id_seq\"), \
            (SELECT is_called IS DISTINCT FROM false OR last_value IS DISTINCT FROM -10 FROM \"custom\".\"s\"\"2\")"
        );
        let tbl_chunks = build_pg_nonempty_chunk_sqls(&["a".to_string(), "b\"c".to_string()]);
        assert_eq!(tbl_chunks.len(), 1);
        assert_eq!(
            tbl_chunks[0].0,
            "SELECT EXISTS(SELECT 1 FROM \"a\"), EXISTS(SELECT 1 FROM \"b\"\"c\")"
        );
    }

    #[test]
    fn sqlite_serialize_deserialize_backup_preserves_shared_memory() {
        use rusqlite::backup::Backup;
        use rusqlite::serialize::OwnedData;
        use rusqlite::DatabaseName;
        use std::ptr::NonNull;

        let src_seed = SqliteConnection::open_in_memory().unwrap();
        src_seed
            .execute_batch("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO items VALUES (1, 'alpha'), (2, 'beta');")
            .unwrap();
        let serialized = src_seed.serialize(DatabaseName::Main).unwrap();
        let raw_bytes: Vec<u8> = serialized.to_vec();
        assert!(!raw_bytes.is_empty());

        let uri = "file:stochelo_rust_unit_shm_bridge?mode=memory&cache=shared";
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_URI;
        let mut dst1 = SqliteConnection::open_with_flags(uri, flags).unwrap();
        let dst2 = SqliteConnection::open_with_flags(uri, flags).unwrap();

        let p = unsafe { rusqlite::ffi::sqlite3_malloc64(raw_bytes.len() as u64) }.cast::<u8>();
        let nn = NonNull::new(p).unwrap();
        unsafe { std::ptr::copy_nonoverlapping(raw_bytes.as_ptr(), nn.as_ptr(), raw_bytes.len()) };
        let owned = unsafe { OwnedData::from_raw_nonnull(nn, raw_bytes.len()) };
        let mut tmp = SqliteConnection::open_in_memory().unwrap();
        tmp.deserialize(DatabaseName::Main, owned, true).unwrap();
        {
            let b = Backup::new(&tmp, &mut dst1).unwrap();
            b.run_to_completion(1000, Duration::from_millis(0), None)
                .unwrap();
        }
        let rows: Vec<(i64, String)> = dst2
            .prepare("SELECT id, name FROM items ORDER BY id")
            .unwrap()
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap()
            .map(Result::unwrap)
            .collect();
        assert_eq!(rows, vec![(1, "alpha".to_string()), (2, "beta".to_string())]);
    }

    #[test]
    fn sqlite_authorizer_action_mapping_and_stmt_cache_expiry() {
        use rusqlite::ffi as sffi;
        use rusqlite::hooks::{AuthAction, AuthContext, Authorization, TransactionOperation};
        use std::sync::{Arc, Mutex as StdMutex};

        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateIndex {
                index_name: "ix",
                table_name: "t"
            }),
            (sffi::SQLITE_CREATE_INDEX, Some("ix"), Some("t"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTable { table_name: "t" }),
            (sffi::SQLITE_CREATE_TABLE, Some("t"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTempIndex {
                index_name: "ix",
                table_name: "tt"
            }),
            (sffi::SQLITE_CREATE_TEMP_INDEX, Some("ix"), Some("tt"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTempTable { table_name: "tt" }),
            (sffi::SQLITE_CREATE_TEMP_TABLE, Some("tt"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTempTrigger {
                trigger_name: "tr",
                table_name: "tt"
            }),
            (sffi::SQLITE_CREATE_TEMP_TRIGGER, Some("tr"), Some("tt"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTempView { view_name: "tv" }),
            (sffi::SQLITE_CREATE_TEMP_VIEW, Some("tv"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateTrigger {
                trigger_name: "tr",
                table_name: "t"
            }),
            (sffi::SQLITE_CREATE_TRIGGER, Some("tr"), Some("t"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateView { view_name: "v" }),
            (sffi::SQLITE_CREATE_VIEW, Some("v"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Delete { table_name: "t" }),
            (sffi::SQLITE_DELETE, Some("t"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropIndex {
                index_name: "ix",
                table_name: "t"
            }),
            (sffi::SQLITE_DROP_INDEX, Some("ix"), Some("t"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTable { table_name: "t" }),
            (sffi::SQLITE_DROP_TABLE, Some("t"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTempIndex {
                index_name: "ix",
                table_name: "tt"
            }),
            (sffi::SQLITE_DROP_TEMP_INDEX, Some("ix"), Some("tt"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTempTable { table_name: "tt" }),
            (sffi::SQLITE_DROP_TEMP_TABLE, Some("tt"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTempTrigger {
                trigger_name: "tr",
                table_name: "tt"
            }),
            (sffi::SQLITE_DROP_TEMP_TRIGGER, Some("tr"), Some("tt"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTempView { view_name: "tv" }),
            (sffi::SQLITE_DROP_TEMP_VIEW, Some("tv"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropTrigger {
                trigger_name: "tr",
                table_name: "t"
            }),
            (sffi::SQLITE_DROP_TRIGGER, Some("tr"), Some("t"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropView { view_name: "v" }),
            (sffi::SQLITE_DROP_VIEW, Some("v"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Insert { table_name: "t" }),
            (sffi::SQLITE_INSERT, Some("t"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Pragma {
                pragma_name: "user_version",
                pragma_value: Some("1")
            }),
            (sffi::SQLITE_PRAGMA, Some("user_version"), Some("1"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Read {
                table_name: "t",
                column_name: "c"
            }),
            (sffi::SQLITE_READ, Some("t"), Some("c"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Select),
            (sffi::SQLITE_SELECT, None, None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Transaction {
                operation: TransactionOperation::Begin
            }),
            (sffi::SQLITE_TRANSACTION, Some("BEGIN"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Transaction {
                operation: TransactionOperation::Unknown
            }),
            (sffi::SQLITE_TRANSACTION, Some("COMMIT"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Transaction {
                operation: TransactionOperation::Rollback
            }),
            (sffi::SQLITE_TRANSACTION, Some("ROLLBACK"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Update {
                table_name: "t",
                column_name: "c"
            }),
            (sffi::SQLITE_UPDATE, Some("t"), Some("c"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Attach { filename: ":memory:" }),
            (sffi::SQLITE_ATTACH, Some(":memory:"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Detach {
                database_name: "aux"
            }),
            (sffi::SQLITE_DETACH, Some("aux"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::AlterTable {
                database_name: "main",
                table_name: "t"
            }),
            (sffi::SQLITE_ALTER_TABLE, Some("main"), Some("t"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Reindex { index_name: "ix" }),
            (sffi::SQLITE_REINDEX, Some("ix"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Analyze { table_name: "t" }),
            (sffi::SQLITE_ANALYZE, Some("t"), None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::CreateVtable {
                table_name: "vt",
                module_name: "fts5"
            }),
            (sffi::SQLITE_CREATE_VTABLE, Some("vt"), Some("fts5"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::DropVtable {
                table_name: "vt",
                module_name: "fts5"
            }),
            (sffi::SQLITE_DROP_VTABLE, Some("vt"), Some("fts5"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Function {
                function_name: "lower"
            }),
            (sffi::SQLITE_FUNCTION, None, Some("lower"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Savepoint {
                operation: TransactionOperation::Begin,
                savepoint_name: "sp1"
            }),
            (sffi::SQLITE_SAVEPOINT, Some("BEGIN"), Some("sp1"))
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Recursive),
            (sffi::SQLITE_RECURSIVE, None, None)
        );
        assert_eq!(
            sqlite_auth_action_to_parts(AuthAction::Unknown {
                code: 999,
                arg1: Some("a"),
                arg2: Some("b")
            }),
            (999, Some("a"), Some("b"))
        );

        let conn = SqliteConnection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
            .unwrap();
        {
            let mut stmt = conn
                .prepare_cached("INSERT INTO items (name) VALUES (?1)")
                .unwrap();
            stmt.execute(["before"]).unwrap();
        }
        let log: Arc<StdMutex<Vec<(i32, Option<String>, Option<String>)>>> =
            Arc::new(StdMutex::new(Vec::new()));
        let log_clone = Arc::clone(&log);
        conn.flush_prepared_statement_cache();
        conn.authorizer(Some(move |ctx: AuthContext<'_>| {
            let (code, a1, a2) = sqlite_auth_action_to_parts(ctx.action);
            log_clone.lock().unwrap().push((
                code,
                a1.map(str::to_owned),
                a2.map(str::to_owned),
            ));
            Authorization::Allow
        }));
        {
            let mut stmt = conn
                .prepare_cached("INSERT INTO items (name) VALUES (?1)")
                .unwrap();
            stmt.execute(["after"]).unwrap();
        }
        assert_eq!(
            *log.lock().unwrap(),
            vec![(sffi::SQLITE_INSERT, Some("items".to_string()), None)]
        );
        conn.flush_prepared_statement_cache();
        conn.authorizer(Some(|_: AuthContext<'_>| Authorization::Deny));
        let err = match conn.prepare_cached("SELECT name FROM items") {
            Err(err) => err,
            Ok(_) => panic!("expected authorizer deny error"),
        };
        assert!(matches!(
            map_sqlite_wire_err(err),
            WireError::AuthorizationDenied(_)
        ));
    }

    #[test]
    fn pg_stmt_lru_evicts_least_recently_used_and_respects_resize() {
        let mut cache: PgStmtLru<usize> = PgStmtLru::with_capacity(3);
        assert_eq!(cache.max_entries(), 3);
        assert_eq!(cache.len(), 0);

        let (_, ev) = cache.insert_value("q1", PgSqlMode::Django, &[23], 1);
        assert!(ev.is_empty());
        let (_, ev) = cache.insert_value("q2", PgSqlMode::Django, &[23], 2);
        assert!(ev.is_empty());
        let (_, ev) = cache.insert_value("q3", PgSqlMode::Django, &[23], 3);
        assert!(ev.is_empty());
        assert_eq!(cache.len(), 3);

        // Touch q1 so q2 becomes least recently used.
        assert_eq!(cache.get_mut("q1", PgSqlMode::Django, &[23]), Some(&1));

        let (_, ev) = cache.insert_value("q4", PgSqlMode::Django, &[23], 4);
        assert_eq!(ev, vec![2]);
        assert_eq!(cache.len(), 3);
        assert!(!cache.contains("q2", PgSqlMode::Django, &[23]));
        assert!(cache.contains("q1", PgSqlMode::Django, &[23]));
        assert!(cache.contains("q3", PgSqlMode::Django, &[23]));
        assert!(cache.contains("q4", PgSqlMode::Django, &[23]));

        // Overwrite existing key returns previous value without growing len.
        let (_, ev) = cache.insert_value("q3", PgSqlMode::Django, &[23], 30);
        assert_eq!(ev, vec![3]);
        assert_eq!(cache.len(), 3);
        assert_eq!(cache.get_mut("q3", PgSqlMode::Django, &[23]), Some(&30));

        // Resize down evicts LRU entries (order MRU->LRU is q3, q4, q1).
        let evicted = cache.set_max_entries(1);
        assert_eq!(evicted, vec![1, 4]);
        assert_eq!(cache.len(), 1);
        assert!(cache.contains("q3", PgSqlMode::Django, &[23]));

        // Hit-count tracking across all PgSqlMode variants.
        assert_eq!(cache.hit_count("q_hit", PgSqlMode::RawNoParam, &[]), 0);
        cache.record_hit("q_hit", PgSqlMode::RawNoParam, &[]);
        cache.record_hit("q_hit", PgSqlMode::Native, &[25]);
        assert_eq!(cache.hit_count("q_hit", PgSqlMode::RawNoParam, &[]), 1);
        assert_eq!(cache.hit_count("q_hit", PgSqlMode::Native, &[25]), 1);

        // Capacity 0 clears cache and rejects new inserts.
        let evicted = cache.set_max_entries(0);
        assert_eq!(evicted, vec![30]);
        assert_eq!(cache.len(), 0);
        let (ins, ev) = cache.insert_value("q5", PgSqlMode::Django, &[], 5);
        assert!(ins.is_none());
        assert_eq!(ev, vec![5]);
        assert_eq!(cache.len(), 0);
    }

    #[test]
    fn pg_helpers_for_limits_sqlstates_and_text_codecs() {
        assert_eq!(
            parse_max_prepared_statements(None),
            Ok(DEFAULT_MAX_PREPARED_STATEMENTS)
        );
        assert_eq!(parse_max_prepared_statements(Some(0)), Ok(0));
        assert_eq!(parse_max_prepared_statements(Some(64)), Ok(64));
        assert!(parse_max_prepared_statements(Some(-1)).is_err());

        assert!(is_pg_fatal_sqlstate("57P01"));
        assert!(is_pg_fatal_sqlstate("57P02"));
        assert!(is_pg_fatal_sqlstate("57P03"));
        assert!(is_pg_fatal_sqlstate("25P03"));
        assert!(is_pg_fatal_sqlstate("08006"));
        assert!(!is_pg_fatal_sqlstate("57014"));
        assert!(!is_pg_fatal_sqlstate("55P03"));
        assert!(!is_pg_fatal_sqlstate("23505"));

        assert!(pg_type_has_native_binary_decoder(&postgres::types::Type::INT4));
        assert!(pg_type_has_native_binary_decoder(&postgres::types::Type::TEXT));
        assert!(!pg_type_has_native_binary_decoder(&postgres::types::Type::POINT));
        assert!(!pg_type_has_native_binary_decoder(&postgres::types::Type::MACADDR));
        let custom_domain = postgres::types::Type::new(
            "pos_int".to_owned(),
            99_001,
            postgres::types::Kind::Domain(postgres::types::Type::INT4),
            "public".to_owned(),
        );
        assert!(pg_type_has_native_binary_decoder(&custom_domain));
        let custom_enum = postgres::types::Type::new(
            "mood".to_owned(),
            99_002,
            postgres::types::Kind::Enum(vec!["ok".to_owned()]),
            "public".to_owned(),
        );
        assert!(pg_type_has_native_binary_decoder(&custom_enum));
        let custom_ext = postgres::types::Type::new(
            "vector".to_owned(),
            99_003,
            postgres::types::Kind::Simple,
            "public".to_owned(),
        );
        assert!(!pg_type_has_native_binary_decoder(&custom_ext));

        assert_eq!(
            format_pg_sql_str_literal("it's ok"),
            "'it''s ok'".to_owned()
        );
        assert_eq!(
            render_pg_sql_with_literals(
                "SELECT $1, '$1', $$ $2 $$, $2 -- $1\n",
                &["'a'".to_owned(), "42".to_owned()]
            ),
            Some("SELECT 'a', '$1', $$ $2 $$, 42 -- $1\n".to_owned())
        );
        assert_eq!(
            decode_pg_binary_ltree(b"\x01Top.Science.Astronomy"),
            Some("Top.Science.Astronomy".to_owned())
        );
        let mut vec_raw = Vec::new();
        vec_raw.extend_from_slice(&2u16.to_be_bytes());
        vec_raw.extend_from_slice(&0u16.to_be_bytes());
        vec_raw.extend_from_slice(&1.5f32.to_be_bytes());
        vec_raw.extend_from_slice(&(-2.0f32).to_be_bytes());
        assert_eq!(
            decode_pg_binary_vector(&vec_raw),
            Some("[1.5,-2]".to_owned())
        );
        assert_eq!(decode_pg_text_bytea("\\xdeadbeef"), Some(vec![0xde, 0xad, 0xbe, 0xef]));
        assert_eq!(
            parse_pg_text_array("{1,\"a,b\",NULL}"),
            Some(PgTextArrayNode::Array(vec![
                PgTextArrayNode::Scalar("1".to_owned()),
                PgTextArrayNode::Scalar("a,b".to_owned()),
                PgTextArrayNode::Null,
            ]))
        );
    }

    #[test]
    fn async_tx_begin_sql_and_owned_pool_guard_accounting() {
        assert_eq!(build_pg_begin_sql(None), "BEGIN");
        assert_eq!(build_pg_begin_sql(Some("")), "BEGIN");
        assert_eq!(
            build_pg_begin_sql(Some("REPEATABLE READ")),
            "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        );
        assert_eq!(
            build_pg_begin_sql(Some("SERIALIZABLE")),
            "BEGIN TRANSACTION ISOLATION LEVEL SERIALIZABLE"
        );

        let cfg = AsyncPgPoolConfig {
            max_size: 2,
            idle_timeout_secs: Some(60.0),
            max_lifetime_secs: Some(300.0),
            acquire_timeout_secs: Some(0.05),
        };
        let pool = Arc::new(AsyncPgDsnPool::with_config(
            "host=localhost port=5432 dbname=stochelo_test".to_string(),
            Some(0),
            cfg,
        ));
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();
        rt.block_on(async {
            let p1 = pool.acquire_owned_permit().await.unwrap();
            let g1 = OwnedAsyncPoolInUseGuard::new(Arc::clone(&pool));
            assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 1);

            let p2 = pool.acquire_owned_permit().await.unwrap();
            let g2 = OwnedAsyncPoolInUseGuard::new(Arc::clone(&pool));
            assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 2);

            let err = pool.acquire_owned_permit().await.unwrap_err();
            assert!(matches!(err, WireError::AcquireTimeout(_)));
            assert_eq!(
                pool.counters.total_acquire_timeouts.load(Ordering::Relaxed),
                1
            );

            drop(g1);
            drop(p1);
            assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 1);

            let p3 = pool.acquire_owned_permit().await.unwrap();
            drop(p3);
            drop(g2);
            drop(p2);
            assert_eq!(pool.counters.in_use_connections.load(Ordering::Relaxed), 0);
        });
    }
}
