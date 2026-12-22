use std::collections::HashMap;
#[cfg(feature = "python")]
use std::error::Error as StdError;
#[cfg(any(feature = "python", test))]
use std::future::Future;
use std::str::FromStr;
use std::sync::{Arc, LazyLock, Mutex};
#[cfg(any(feature = "python", test))]
use std::task::Poll;
#[cfg(any(feature = "python", test))]
use std::time::Duration;

#[cfg(any(feature = "python", test))]
use postgres::types::private::BytesMut;
use postgres::types::ToSql;
#[cfg(feature = "python")]
use postgres::types::{to_sql_checked, IsNull, Type};
use postgres::Row as PgRow;
#[cfg(feature = "python")]
use pyo3::types::PyTupleMethods;
#[cfg(feature = "python")]
use rusqlite::limits::Limit;
#[cfg(any(feature = "python", test))]
use rusqlite::{params_from_iter, Connection as SqliteConnection, OpenFlags};
use tokio::runtime::Runtime as TokioRuntime;
use tokio::sync::{Mutex as TokioMutex, Semaphore};
#[cfg(feature = "python")]
use tokio_postgres::SimpleQueryMessage;
use tokio_postgres::{
    Client as AsyncPgClient, Config as AsyncPgConfig, NoTls as AsyncPgNoTls,
    Statement as AsyncPgStatement,
};

#[cfg(any(feature = "python", test))]
use crate::wire_exec::encode_pg_numeric_str;
#[cfg(feature = "python")]
use crate::wire_exec::{encode_pg_inet, format_pg_inet, pg_interval_to_dsu, PgRawBytes};
use crate::wire_exec::{bind_pg_params, rewrite_django_sql, WireDialect, WireError, WireParam};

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

const MAX_CACHED_STMTS: usize = 512;
const MAX_ASYNC_PG_CONNS_PER_DSN: usize = 16;

#[cfg(any(feature = "python", test))]
pub(crate) fn has_multiple_sql_statements(sql: &str) -> bool {
    let bytes = sql.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut saw_semi = false;
    while i < len {
        let b = bytes[i];
        if b == b'\'' || b == b'"' {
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
            saw_semi = true;
            i += 1;
        } else if saw_semi && !b.is_ascii_whitespace() {
            return true;
        } else {
            i += 1;
        }
    }
    false
}

#[cfg(any(feature = "python", test))]
pub(crate) fn first_sql_keyword(sql: &str) -> &str {
    let trimmed = sql.trim_start();
    let end = trimmed
        .find(|c: char| c.is_ascii_whitespace() || c == '(' || c == ';')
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
pub(crate) fn is_rollback_to_savepoint(sql: &str) -> bool {
    let mut iter = sql.split_whitespace();
    matches!(
        (iter.next(), iter.next()),
        (Some(a), Some(b)) if a.eq_ignore_ascii_case("ROLLBACK") && b.eq_ignore_ascii_case("TO")
    )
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
        || kw.eq_ignore_ascii_case("ALTER")
        || kw.eq_ignore_ascii_case("DETACH")
        || kw.eq_ignore_ascii_case("VACUUM")
}

#[cfg(any(feature = "python", test))]
struct SqliteSessionCore {
    conn: Option<SqliteConnection>,
    sql_cache: HashMap<String, (String, usize)>,
    isolation_level: Option<String>,
}

#[cfg(any(feature = "python", test))]
impl SqliteSessionCore {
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
        conn.set_prepared_statement_cache_capacity(MAX_CACHED_STMTS);
        Ok(Self {
            conn: Some(conn),
            sql_cache: HashMap::new(),
            isolation_level: Some(String::new()),
        })
    }

    fn conn_mut(&mut self) -> Result<&mut SqliteConnection, WireError> {
        self.conn
            .as_mut()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))
    }

    #[cfg(feature = "python")]
    fn maybe_begin_implicit_tx(&mut self, sql: &str) -> Result<(), rusqlite::Error> {
        let Some(ref iso) = self.isolation_level else {
            return Ok(());
        };
        let kw = first_sql_keyword(sql);
        if !is_dml_keyword(kw) {
            return Ok(());
        }
        let Some(conn) = self.conn.as_mut() else {
            return Ok(());
        };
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

    fn begin_tx(&mut self, mode: Option<&str>) -> Result<(), rusqlite::Error> {
        let Some(conn) = self.conn.as_mut() else {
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

    fn commit_tx(&mut self) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_mut() {
            if !conn.is_autocommit() {
                let mut stmt = conn.prepare_cached("COMMIT")?;
                stmt.raw_execute()?;
            }
        }
        Ok(())
    }

    fn rollback_tx(&mut self) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_mut() {
            if !conn.is_autocommit() {
                let mut stmt = conn.prepare_cached("ROLLBACK")?;
                stmt.raw_execute()?;
            }
        }
        Ok(())
    }

    fn execute_control_sql(&mut self, sql: &str) -> Result<(), rusqlite::Error> {
        if let Some(conn) = self.conn.as_mut() {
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
        &mut self,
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
            .as_mut()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let (sqlite_sql, expected_params) = if let Some(hit) = sql_cache.get(django_sql) {
            hit
        } else {
            Self::rewrite_cached(sql_cache, django_sql)
        };
        if *expected_params != params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let mut stmt = conn
            .prepare_cached(sqlite_sql)
            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        let mut rows = stmt
            .query(params_from_iter(params.iter()))
            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        f(&mut rows)
    }

    #[cfg(feature = "python")]
    fn with_wire_rows_py<T, F>(
        &mut self,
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
            .as_mut()
            .ok_or_else(|| WireError::ConnectionFailed("SQLite session is closed".to_string()))?;
        let (sqlite_sql, expected_params) = if let Some(hit) = sql_cache.get(django_sql) {
            hit
        } else {
            Self::rewrite_cached(sql_cache, django_sql)
        };
        if *expected_params != params.len() {
            return Err(WireError::ParamCountMismatch);
        }
        let mut stmt = conn
            .prepare_cached(sqlite_sql)
            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        if params.is_empty() {
            stmt.clear_bindings();
        } else {
            crate::wire_exec::py_wire::bind_sqlite_wire_params_py(&mut stmt, params)?;
        }
        let mut rows = stmt.raw_query();
        f(&mut rows)
    }
}

#[cfg(feature = "python")]
const PG_STACK_PARAM_CAP: usize = 8;

#[cfg(feature = "python")]
enum PgCoreConnectErr {
    Runtime(String),
    Pg(postgres::Error),
}

#[cfg(feature = "python")]
struct PgSessionCore {
    runtime: TokioRuntime,
    client: Option<AsyncPgClient>,
    stmts: HashMap<String, (AsyncPgStatement, usize)>,
    autocommit: bool,
    in_tx: bool,
    server_version: i32,
    timezone_name: String,
    begin_sql: String,
}

#[cfg(feature = "python")]
impl PgSessionCore {
    fn connect(
        dsn: &str,
        isolation_level_sql: Option<String>,
    ) -> Result<Self, PgCoreConnectErr> {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_io()
            .enable_time()
            .build()
            .map_err(|e| PgCoreConnectErr::Runtime(e.to_string()))?;
        let cfg = AsyncPgConfig::from_str(dsn).map_err(PgCoreConnectErr::Pg)?;
        let (client, connection) = runtime
            .block_on(cfg.connect(AsyncPgNoTls))
            .map_err(PgCoreConnectErr::Pg)?;
        runtime.spawn(async move {
            let _ = connection.await;
        });
        let meta_row = runtime
            .block_on(client.query_one(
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
            runtime,
            client: Some(client),
            stmts: HashMap::new(),
            autocommit: false,
            in_tx: false,
            server_version,
            timezone_name,
            begin_sql,
        })
    }

    fn ensure_tx_started(&mut self) -> Result<(), postgres::Error> {
        if !self.autocommit && !self.in_tx {
            if let Some(client) = self.client.as_ref() {
                self.runtime.block_on(client.batch_execute(&self.begin_sql))?;
                self.in_tx = true;
            }
        }
        Ok(())
    }

    fn get_or_prepare<'a>(
        runtime: &TokioRuntime,
        client: &AsyncPgClient,
        stmts: &'a mut HashMap<String, (AsyncPgStatement, usize)>,
        django_sql: &str,
    ) -> Result<&'a (AsyncPgStatement, usize), postgres::Error> {
        if !stmts.contains_key(django_sql) {
            if stmts.len() >= MAX_CACHED_STMTS {
                stmts.clear();
            }
            let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
            let stmt = runtime.block_on(client.prepare(&pg_sql))?;
            stmts.insert(django_sql.to_owned(), (stmt, count));
        }
        Ok(stmts.get(django_sql).expect("inserted"))
    }

    fn query_stmt_wire(
        runtime: &TokioRuntime,
        client: &AsyncPgClient,
        stmt: &AsyncPgStatement,
        params: &[WireParam],
        pipeline_begin_sql: Option<&str>,
    ) -> Result<(Option<Result<(), postgres::Error>>, Result<Vec<PgRow>, postgres::Error>), WireError>
    {
        if params.is_empty() {
            return Ok(match pipeline_begin_sql {
                Some(begin_sql) => {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(begin_sql),
                        client.query(stmt, &[]),
                    ));
                    (Some(b_res), q_res)
                }
                None => (None, runtime.block_on(client.query(stmt, &[]))),
            });
        }
        let bound = bind_pg_params(params, stmt.params())?;
        if bound.len() <= PG_STACK_PARAM_CAP {
            let mut refs: [&(dyn ToSql + Sync); PG_STACK_PARAM_CAP] =
                [&bound[0]; PG_STACK_PARAM_CAP];
            for (dst, src) in refs.iter_mut().zip(bound.iter()) {
                *dst = src;
            }
            let slice = &refs[..bound.len()];
            return Ok(match pipeline_begin_sql {
                Some(begin_sql) => {
                    let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(begin_sql),
                        client.query(stmt, slice),
                    ));
                    (Some(b_res), q_res)
                }
                None => (None, runtime.block_on(client.query(stmt, slice))),
            });
        }
        let param_refs: Vec<&(dyn ToSql + Sync)> =
            bound.iter().map(|p| p as &(dyn ToSql + Sync)).collect();
        Ok(match pipeline_begin_sql {
            Some(begin_sql) => {
                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                    client.batch_execute(begin_sql),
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
    ) -> Result<Vec<PgRow>, WireError> {
        let needs_begin = !self.autocommit && !self.in_tx;
        if let Some((stmt, expected_params)) = self.stmts.get(django_sql) {
            if *expected_params != params.len() {
                return Err(WireError::ParamCountMismatch);
            }
            let client = self.client.as_ref().ok_or_else(|| {
                WireError::ConnectionFailed("PostgreSQL session is closed".to_string())
            })?;
            let begin_opt = if needs_begin {
                Some(self.begin_sql.as_str())
            } else {
                None
            };
            let (begin_res, query_res) =
                Self::query_stmt_wire(&self.runtime, client, stmt, params, begin_opt)?;
            if let Some(b_res) = begin_res {
                match b_res {
                    Ok(()) => {
                        self.in_tx = true;
                    }
                    Err(e) => return Err(WireError::QueryFailed(e.to_string())),
                }
            }
            match query_res {
                Ok(rows) => return Ok(rows),
                Err(_) if !self.in_tx => {
                    self.stmts.clear();
                }
                Err(e) => return Err(WireError::QueryFailed(e.to_string())),
            }
        }
        self.ensure_tx_started()
            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        let in_tx = self.in_tx;
        let Self {
            runtime,
            client,
            stmts,
            ..
        } = self;
        let client = client
            .as_ref()
            .ok_or_else(|| WireError::ConnectionFailed("PostgreSQL session is closed".to_string()))?;
        let max_attempts = if in_tx { 1 } else { 2 };
        for attempt in 0..max_attempts {
            let (stmt, expected_params) =
                match Self::get_or_prepare(runtime, client, stmts, django_sql) {
                    Ok(pair) => pair,
                    Err(_) if attempt == 0 && !in_tx => {
                        stmts.clear();
                        continue;
                    }
                    Err(e) => return Err(WireError::QueryFailed(e.to_string())),
                };
            if *expected_params != params.len() {
                return Err(WireError::ParamCountMismatch);
            }
            let (_, query_res) = Self::query_stmt_wire(runtime, client, stmt, params, None)?;
            match query_res {
                Ok(rows) => return Ok(rows),
                Err(_) if attempt == 0 && !in_tx => {
                    stmts.clear();
                }
                Err(e) => return Err(WireError::QueryFailed(e.to_string())),
            }
        }
        Err(WireError::QueryFailed("postgres query failed".to_string()))
    }
}

struct AsyncPgClientEntry {
    client: AsyncPgClient,
    stmts: HashMap<String, (AsyncPgStatement, usize)>,
}

impl AsyncPgClientEntry {
    async fn connect(dsn: &str) -> Result<Self, WireError> {
        let cfg =
            AsyncPgConfig::from_str(dsn).map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        let (client, connection) = cfg
            .connect(AsyncPgNoTls)
            .await
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;
        tokio::spawn(async move {
            let _ = connection.await;
        });
        Ok(Self {
            client,
            stmts: HashMap::new(),
        })
    }

    async fn get_or_prepare(
        &mut self,
        django_sql: &str,
    ) -> Result<(AsyncPgStatement, usize), WireError> {
        if let Some((stmt, cnt)) = self.stmts.get(django_sql) {
            return Ok((stmt.clone(), *cnt));
        }
        if self.stmts.len() >= MAX_CACHED_STMTS {
            self.stmts.clear();
        }
        let (pg_sql, count) = rewrite_django_sql(django_sql, WireDialect::Postgres);
        let stmt = self
            .client
            .prepare(&pg_sql)
            .await
            .map_err(|e| WireError::QueryFailed(e.to_string()))?;
        self.stmts
            .insert(django_sql.to_owned(), (stmt.clone(), count));
        Ok((stmt, count))
    }
}

pub struct AsyncPgDsnPool {
    dsn: String,
    semaphore: Arc<Semaphore>,
    idle: TokioMutex<Vec<AsyncPgClientEntry>>,
}

impl AsyncPgDsnPool {
    pub fn new(dsn: String) -> Self {
        Self {
            dsn,
            semaphore: Arc::new(Semaphore::new(MAX_ASYNC_PG_CONNS_PER_DSN)),
            idle: TokioMutex::new(Vec::new()),
        }
    }

    async fn checkout(&self) -> Result<AsyncPgClientEntry, WireError> {
        {
            let mut guard = self.idle.lock().await;
            while let Some(entry) = guard.pop() {
                if !entry.client.is_closed() {
                    return Ok(entry);
                }
            }
        }
        AsyncPgClientEntry::connect(&self.dsn).await
    }

    async fn checkin(&self, entry: AsyncPgClientEntry) {
        if !entry.client.is_closed() {
            let mut guard = self.idle.lock().await;
            if guard.len() < MAX_ASYNC_PG_CONNS_PER_DSN {
                guard.push(entry);
            }
        }
    }

    pub async fn query_rows(
        &self,
        django_sql: &str,
        params: &[WireParam],
    ) -> Result<Vec<PgRow>, WireError> {
        let _permit = self
            .semaphore
            .acquire()
            .await
            .map_err(|e| WireError::ConnectionFailed(e.to_string()))?;

        for attempt in 0..2 {
            let mut entry = self.checkout().await?;
            let (stmt, expected_params) = match entry.get_or_prepare(django_sql).await {
                Ok(pair) => pair,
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
                if bound.len() <= 8 {
                    let mut refs: [&(dyn ToSql + Sync); 8] = [&bound[0]; 8];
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

static ASYNC_PG_RUNTIME: LazyLock<TokioRuntime> = LazyLock::new(|| {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .thread_name("stochelo-tokio")
        .enable_all()
        .build()
        .expect("failed to initialize stochelo tokio runtime")
});

static ASYNC_PG_POOLS: LazyLock<Mutex<HashMap<String, Arc<AsyncPgDsnPool>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn get_async_pg_pool(dsn: &str) -> Result<Arc<AsyncPgDsnPool>, WireError> {
    let mut pools = ASYNC_PG_POOLS
        .lock()
        .map_err(|_| WireError::ConnectionFailed("async pool lock poisoned".to_string()))?;
    if let Some(pool) = pools.get(dsn) {
        return Ok(Arc::clone(pool));
    }
    let pool = Arc::new(AsyncPgDsnPool::new(dsn.to_owned()));
    pools.insert(dsn.to_owned(), Arc::clone(&pool));
    Ok(pool)
}

pub fn close_all_async_pg_pools() {
    if let Ok(mut pools) = ASYNC_PG_POOLS.lock() {
        pools.clear();
    }
}

pub fn run_async_pg_query(
    dsn: &str,
    django_sql: &str,
    params: &[WireParam],
) -> Result<Vec<PgRow>, WireError> {
    let pool = get_async_pg_pool(dsn)?;
    ASYNC_PG_RUNTIME.block_on(pool.query_rows(django_sql, params))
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
    Bytes(Vec<u8>),
    Numeric(String),
    Uuid([u8; 16]),
    Date(i32),
    Time(i64),
    Timestamp(i64),
    Interval(i64, i32, i32),
    Inet(Vec<u8>),
    Json(String),
    Jsonb(String),
    GenericArr {
        elem_oid: u32,
        elems: Vec<Option<Vec<u8>>>,
    },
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
            Self::GenericArr { elem_oid, elems } => {
                let has_null: i32 = if elems.iter().any(Option::is_none) { 1 } else { 0 };
                if elems.is_empty() {
                    out.extend_from_slice(&0i32.to_be_bytes());
                    out.extend_from_slice(&0i32.to_be_bytes());
                    out.extend_from_slice(&elem_oid.to_be_bytes());
                } else {
                    out.extend_from_slice(&1i32.to_be_bytes());
                    out.extend_from_slice(&has_null.to_be_bytes());
                    out.extend_from_slice(&elem_oid.to_be_bytes());
                    out.extend_from_slice(&(elems.len() as i32).to_be_bytes());
                    out.extend_from_slice(&1i32.to_be_bytes());
                    for el in elems {
                        match el {
                            None => out.extend_from_slice(&(-1i32).to_be_bytes()),
                            Some(raw) => {
                                out.extend_from_slice(&(raw.len() as i32).to_be_bytes());
                                out.extend_from_slice(raw);
                            }
                        }
                    }
                }
                Ok(IsNull::No)
            }
        }
    }

    fn accepts(_ty: &Type) -> bool {
        true
    }

    to_sql_checked!();
}

#[cfg(feature = "python")]
mod py_wire_v2 {
    use std::panic::AssertUnwindSafe;
    use std::sync::Mutex;

    use postgres::types::{private::BytesMut, IsNull, Kind as PgKind, ToSql, Type as PgType};
    use postgres::Row as PgRow;
    use pyo3::exceptions::{PyRuntimeError, PyValueError};
    use pyo3::ffi;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyBool, PyByteArray, PyBytes, PyDelta, PyDict, PyFloat, PyInt, PyList, PyMapping,
        PySequence, PyString, PyTuple,
    };
    use rusqlite::functions::{Aggregate, Context as SqliteFuncContext, FunctionFlags};
    use rusqlite::types::{Value as SqliteValue, ValueRef as SqliteValueRef};
    use rusqlite::{ErrorCode as SqliteErrorCode, Row as SqliteRow};

    use super::{
        close_all_async_pg_pools, encode_pg_inet, first_sql_keyword, format_pg_inet,
        has_multiple_sql_statements, invalidates_sqlite_stmt_cache,
        is_cacheable_sqlite_dbapi_keyword, is_dml_keyword, is_rollback_to_savepoint,
        pg_interval_to_dsu, pipeline_ordered, run_async_pg_query, Limit, PgCoreConnectErr,
        PgDbapiBoundParam, PgRawBytes, PgSessionCore, SimpleQueryMessage, SqliteSessionCore,
    };
    use crate::wire_exec::py_wire::{
        alloc_model_and_state, bind_sqlite_wire_params_py, extract_wire_params,
        get_wire_common_keys, hydrate_row_with_relations, populate_model_attrs, OwnedPyPtr,
        WirePyCache, WireRelationSpec, WireRow,
    };
    use crate::wire_exec::{bind_pg_params, PgNumeric, WireError, COERCE_NONE};

    const PG_EPOCH_ORDINAL: i64 = 730_120;

    fn sqlite_err_to_py(py: Python<'_>, err: rusqlite::Error) -> PyErr {
        let msg = err.to_string();
        let Ok(sqlite3_mod) = py.import("sqlite3") else {
            return PyRuntimeError::new_err(msg);
        };
        let cls_name = match &err {
            rusqlite::Error::SqliteFailure(ffi_err, _) => match ffi_err.code {
                SqliteErrorCode::ConstraintViolation => "IntegrityError",
                SqliteErrorCode::TypeMismatch => "InterfaceError",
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

    fn pg_err_to_py(py: Python<'_>, err: postgres::Error) -> PyErr {
        let msg = if let Some(db_err) = err.as_db_error() {
            match db_err.detail() {
                Some(d) => format!("{}: {d}", db_err.message()),
                None => db_err.message().to_string(),
            }
        } else {
            err.to_string()
        };
        let Ok(psycopg_mod) = py.import("psycopg") else {
            return PyRuntimeError::new_err(msg);
        };
        let cls_name = match err.code().map(|s| s.code()) {
            Some(code) if code.starts_with("23") => "IntegrityError",
            Some(code) if code.starts_with("22") => "DataError",
            Some(code) if code.starts_with("42") || code.starts_with("26") || code.starts_with("3F") => {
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
        };
        if let Ok(exc_cls) = psycopg_mod.getattr(cls_name) {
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
            let n: i64 = obj.extract()?;
            return Ok(SqliteValue::Integer(n));
        }
        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            return Ok(SqliteValue::Real(f));
        }
        if let Ok(s) = obj.extract::<String>() {
            return Ok(SqliteValue::Text(s));
        }
        if obj.is_instance_of::<PyBytes>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(SqliteValue::Blob(b));
        }
        if obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(SqliteValue::Blob(b));
        }
        let type_name = obj.get_type().name()?.to_string();
        if type_name == "memoryview" {
            let b: Vec<u8> = obj.call_method0("tobytes")?.extract()?;
            return Ok(SqliteValue::Blob(b));
        }
        if type_name == "datetime" {
            let s: String = obj.call_method1("isoformat", (" ",))?.extract()?;
            return Ok(SqliteValue::Text(s));
        }
        if type_name == "date" || type_name == "time" {
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(SqliteValue::Text(s));
        }
        if type_name == "Decimal" {
            let s: String = obj.str()?.extract()?;
            return Ok(SqliteValue::Text(s));
        }
        if type_name == "UUID" {
            let s: String = obj.getattr("hex")?.extract()?;
            return Ok(SqliteValue::Text(s));
        }
        let _ = py;
        let s: String = obj.str()?.extract()?;
        Ok(SqliteValue::Text(s))
    }

    fn sqlite_value_ref_to_py<'py>(
        py: Python<'py>,
        vref: SqliteValueRef<'_>,
    ) -> PyResult<Bound<'py, PyAny>> {
        match vref {
            SqliteValueRef::Null => Ok(py.None().into_bound(py)),
            SqliteValueRef::Integer(n) => Ok(n.into_pyobject(py)?.into_any()),
            SqliteValueRef::Real(f) => Ok(f.into_pyobject(py)?.into_any()),
            SqliteValueRef::Text(b) => match std::str::from_utf8(b) {
                Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                Err(_) => Ok(PyBytes::new(py, b).into_any()),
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

    struct PySqliteAggregate {
        cls: AssertUnwindSafe<Py<PyAny>>,
    }

    impl Aggregate<AssertUnwindSafe<Py<PyAny>>, SqliteValue> for PySqliteAggregate {
        fn init(
            &self,
            _ctx: &mut SqliteFuncContext<'_>,
        ) -> rusqlite::Result<AssertUnwindSafe<Py<PyAny>>> {
            Python::attach(|py| {
                let inst = self
                    .cls
                    .0
                    .call0(py)
                    .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                Ok(AssertUnwindSafe(inst))
            })
        }

        fn step(
            &self,
            ctx: &mut SqliteFuncContext<'_>,
            acc: &mut AssertUnwindSafe<Py<PyAny>>,
        ) -> rusqlite::Result<()> {
            Python::attach(|py| {
                let nargs = ctx.len();
                let mut py_args = Vec::with_capacity(nargs);
                for idx in 0..nargs {
                    let vref = ctx.get_raw(idx);
                    let py_val = sqlite_value_ref_to_py(py, vref)
                        .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                    py_args.push(py_val.unbind());
                }
                let tuple = PyTuple::new(py, py_args)
                    .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                acc.0
                    .call_method1(py, "step", tuple)
                    .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                Ok(())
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
                let res = inst
                    .0
                    .call_method0(py, "finalize")
                    .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                py_to_sqlite_value(py, res.bind(py))
                    .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))
            })
        }
    }

    fn parse_wire_relation_specs<'py>(
        relations: &Bound<'py, PyList>,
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
        let base_count = base_attnames.len();
        let keys = get_wire_common_keys(py);
        let key_state = keys.state.as_ptr();
        let key_db = keys.db.as_ptr();
        let key_adding = keys.adding.as_ptr();
        let key_fields_cache = keys.fields_cache.as_ptr();
        let mut cache = WirePyCache::new(py)?;

        let base_new = model_cls.getattr(keys.dunder_new.bind(py))?;
        let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;
        let mut base_attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(base_count);
        unsafe {
            for idx in 0..base_count {
                base_attname_ptrs.push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
            }
        }
        let rel_specs = parse_wire_relation_specs(relations)?;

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

    fn hydrate_pg_rows_to_values<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let field_count = field_names.len();
        let mut cache = WirePyCache::new(py)?;
        let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        unsafe {
            for idx in 0..field_count {
                key_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
            }
        }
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
                    _ => None,
                }
            }
        }
    }

    fn bind_sqlite_params(
        py: Python<'_>,
        stmt: &mut rusqlite::Statement<'_>,
        params: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<()> {
        let Some(p) = params else {
            return Ok(());
        };
        if p.is_none() {
            return Ok(());
        }
        if let Ok(mapping) = p.cast::<PyMapping>() {
            let items = mapping.items()?;
            for item in items.iter() {
                let pair = item.cast::<PyTuple>()?;
                let k: String = pair.get_item(0)?.extract()?;
                let v = py_to_sqlite_value(py, &pair.get_item(1)?)?;
                let named = format!(":{k}");
                if let Some(idx) = stmt
                    .parameter_index(&named)
                    .map_err(|e| sqlite_err_to_py(py, e))?
                {
                    stmt.raw_bind_parameter(idx, v)
                        .map_err(|e| sqlite_err_to_py(py, e))?;
                }
            }
            return Ok(());
        }
        let seq = p.cast::<PySequence>()?;
        let len = seq.len()?;
        for idx in 0..len {
            let item = seq.get_item(idx)?;
            let val = py_to_sqlite_value(py, &item)?;
            stmt.raw_bind_parameter(idx + 1, val)
                .map_err(|e| sqlite_err_to_py(py, e))?;
        }
        Ok(())
    }

    #[pyclass]
    pub struct RustSqliteSession {
        inner: Mutex<SqliteSessionCore>,
    }

    #[pymethods]
    impl RustSqliteSession {
        #[new]
        #[pyo3(signature = (path, uri=true, timeout_ms=5000))]
        fn new(py: Python<'_>, path: &str, uri: bool, timeout_ms: u64) -> PyResult<Self> {
            let core = SqliteSessionCore::open(path, uri, timeout_ms)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            Ok(Self {
                inner: Mutex::new(core),
            })
        }

        #[staticmethod]
        fn sqlite_version_info() -> (i32, i32, i32) {
            let v = rusqlite::version_number();
            (v / 1_000_000, (v / 1_000) % 1_000, v % 1_000)
        }

        #[getter]
        fn in_transaction(&self) -> PyResult<bool> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            Ok(guard
                .conn
                .as_ref()
                .map(|c| !c.is_autocommit())
                .unwrap_or(false))
        }

        #[getter]
        fn isolation_level(&self) -> PyResult<Option<String>> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            Ok(guard.isolation_level.clone())
        }

        #[setter]
        fn set_isolation_level(&self, level: Option<String>) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard.isolation_level = level;
            Ok(())
        }

        fn is_closed(&self) -> PyResult<bool> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            Ok(guard.conn.is_none())
        }

        fn close(&self) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard.sql_cache.clear();
            guard.conn = None;
            Ok(())
        }

        #[pyo3(signature = (mode=None))]
        fn begin(&self, py: Python<'_>, mode: Option<&str>) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard.begin_tx(mode).map_err(|e| sqlite_err_to_py(py, e))
        }

        fn execute_control(&self, py: Python<'_>, sql: &str) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard
                .execute_control_sql(sql)
                .map_err(|e| sqlite_err_to_py(py, e))
        }

        fn commit(&self, py: Python<'_>) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard.commit_tx().map_err(|e| sqlite_err_to_py(py, e))
        }

        fn rollback(&self, py: Python<'_>) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard.rollback_tx().map_err(|e| sqlite_err_to_py(py, e))
        }

        fn getlimit(&self, _py: Python<'_>, category: i32) -> PyResult<i32> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            let conn = guard
                .conn
                .as_ref()
                .ok_or_else(|| PyRuntimeError::new_err("SQLite session is closed"))?;
            let lim = sqlite_limit_from_i32(category)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported limit: {category}")))?;
            Ok(conn.limit(lim))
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
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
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
                    let arg_count = ctx.len();
                    let mut py_args = Vec::with_capacity(arg_count);
                    for idx in 0..arg_count {
                        let py_val = sqlite_value_ref_to_py(py, ctx.get_raw(idx))
                            .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                        py_args.push(py_val.unbind());
                    }
                    let tuple = PyTuple::new(py, py_args)
                        .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                    let res = func_wrap
                        .0
                        .call1(py, tuple)
                        .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))?;
                    py_to_sqlite_value(py, res.bind(py))
                        .map_err(|e| rusqlite::Error::UserFunctionError(e.to_string().into()))
                })
            })
            .map_err(|e| sqlite_err_to_py(py, e))?;
            Ok(())
        }

        fn create_aggregate(
            &self,
            py: Python<'_>,
            name: &str,
            nargs: i32,
            agg_cls: Py<PyAny>,
        ) -> PyResult<()> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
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
            .map_err(|e| sqlite_err_to_py(py, e))?;
            Ok(())
        }

        #[pyo3(signature = (sql, params=None))]
        fn dbapi_execute<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<(
            Bound<'py, PyList>,
            Option<Vec<(String, Option<String>)>>,
            i64,
            Option<i64>,
        )> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard
                .maybe_begin_implicit_tx(sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            let conn = guard
                .conn_mut()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;

            let no_params = params.is_none() || params.is_some_and(|p| p.is_none());
            if no_params && has_multiple_sql_statements(sql) {
                conn.execute_batch(sql)
                    .map_err(|e| sqlite_err_to_py(py, e))?;
                conn.flush_prepared_statement_cache();
                return Ok((PyList::empty(py), None, -1, None));
            }

            let kw = first_sql_keyword(sql);
            let run_stmt = |stmt: &mut rusqlite::Statement<'_>| -> PyResult<(
                Bound<'py, PyList>,
                Option<Vec<(String, Option<String>)>>,
                i64,
                Option<i64>,
            )> {
                stmt.clear_bindings();
                bind_sqlite_params(py, stmt, params)?;

                let col_count = stmt.column_count();
                if col_count == 0 {
                    let changes = stmt.raw_execute().map_err(|e| sqlite_err_to_py(py, e))?;
                    let rowcount = if is_dml_keyword(kw) {
                        changes as i64
                    } else {
                        -1
                    };
                    let lastrowid = if kw.eq_ignore_ascii_case("INSERT")
                        || kw.eq_ignore_ascii_case("REPLACE")
                    {
                        Some(conn.last_insert_rowid())
                    } else {
                        None
                    };
                    return Ok((PyList::empty(py), None, rowcount, lastrowid));
                }

                let col_meta: Vec<(String, Option<String>)> = stmt
                    .columns()
                    .into_iter()
                    .map(|c| (c.name().to_owned(), c.decl_type().map(str::to_owned)))
                    .collect();

                let out_rows = PyList::empty(py);
                let mut rows = stmt.raw_query();
                while let Some(row) = rows.next().map_err(|e| sqlite_err_to_py(py, e))? {
                    let tup_ptr = unsafe { ffi::PyTuple_New(col_count as isize) };
                    if tup_ptr.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    let tup = unsafe { OwnedPyPtr::from_new(py, tup_ptr)? };
                    for idx in 0..col_count {
                        let vref = row.get_ref(idx).map_err(|e| sqlite_err_to_py(py, e))?;
                        let py_val = sqlite_value_ref_to_py(py, vref)?;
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
                drop(rows);
                let rowcount = if is_dml_keyword(kw) {
                    out_rows.len() as i64
                } else {
                    -1
                };
                let lastrowid =
                    if kw.eq_ignore_ascii_case("INSERT") || kw.eq_ignore_ascii_case("REPLACE") {
                        Some(conn.last_insert_rowid())
                    } else {
                        None
                    };
                Ok((out_rows, Some(col_meta), rowcount, lastrowid))
            };

            let res = if is_cacheable_sqlite_dbapi_keyword(kw) {
                let mut stmt = conn
                    .prepare_cached(sql)
                    .map_err(|e| sqlite_err_to_py(py, e))?;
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

        fn dbapi_executemany(
            &self,
            py: Python<'_>,
            sql: &str,
            param_list: &Bound<'_, PyAny>,
        ) -> PyResult<i64> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            guard
                .maybe_begin_implicit_tx(sql)
                .map_err(|e| sqlite_err_to_py(py, e))?;
            let conn = guard
                .conn_mut()
                .map_err(|e| PyRuntimeError::new_err(format!("{e:?}")))?;
            let mut stmt = conn.prepare(sql).map_err(|e| sqlite_err_to_py(py, e))?;
            let mut total: i64 = 0;
            for item in param_list.try_iter()? {
                let row_params = item?;
                stmt.clear_bindings();
                bind_sqlite_params(py, &mut stmt, Some(&row_params))?;
                let changed = stmt.raw_execute().map_err(|e| sqlite_err_to_py(py, e))?;
                total += changed as i64;
            }
            Ok(total)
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

            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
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
            if run_res.is_err() {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                return Ok(None);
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
            let base_count = base_attnames.len();
            let keys = get_wire_common_keys(py);
            let key_state = keys.state.as_ptr();
            let key_db = keys.db.as_ptr();
            let key_adding = keys.adding.as_ptr();
            let key_fields_cache = keys.fields_cache.as_ptr();
            let mut cache = WirePyCache::new(py)?;
            let base_new = model_cls.getattr(keys.dunder_new.bind(py))?;
            let state_new = state_cls.getattr(keys.dunder_new.bind(py))?;
            let mut base_attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(base_count);
            unsafe {
                for idx in 0..base_count {
                    base_attname_ptrs
                        .push(ffi::PyTuple_GET_ITEM(base_attnames.as_ptr(), idx as isize));
                }
            }
            let rel_specs = parse_wire_relation_specs(relations)?;

            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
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
                            key_state,
                            key_db,
                            key_adding,
                            key_fields_cache,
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

        fn exec_values<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            let field_count = field_names.len();
            let mut cache = WirePyCache::new(py)?;
            let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
            unsafe {
                for idx in 0..field_count {
                    key_ptrs.push(ffi::PyTuple_GET_ITEM(field_names.as_ptr(), idx as isize));
                }
            }
            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                {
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
            if run_res.is_err() {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                return Ok(None);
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
            let mut cache = WirePyCache::new(py)?;
            let field_count = col_coercions.len();
            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let result = PyList::empty(py);
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                while let Some(row) = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                {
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
            if run_res.is_err() {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                return Ok(None);
            }
            Ok(Some(result))
        }

        fn exec_count(&self, sql: &str, params: &Bound<'_, PyTuple>) -> PyResult<Option<i64>> {
            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let res = guard.with_wire_rows_py(sql, params, |rows| {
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
            });
            Ok(res.ok())
        }

        fn exec_exists(&self, sql: &str, params: &Bound<'_, PyTuple>) -> PyResult<Option<bool>> {
            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let res = guard.with_wire_rows_py(sql, params, |rows| {
                let hit = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?
                    .is_some();
                Ok(hit)
            });
            Ok(res.ok())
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
            let col_count = aliases.len();
            let mut cache = WirePyCache::new(py)?;
            let out_dict = PyDict::new(py);
            let Ok(mut guard) = self.inner.lock() else {
                return Ok(None);
            };
            let run_res = guard.with_wire_rows_py(sql, params, |rows| {
                let first = rows
                    .next()
                    .map_err(|e| WireError::QueryFailed(e.to_string()))?;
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
            if run_res.is_err() {
                if PyErr::occurred(py) {
                    let _ = PyErr::take(py);
                }
                return Ok(None);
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
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("sqlite session lock poisoned"))?;
            if guard.isolation_level.is_some() {
                guard
                    .maybe_begin_implicit_tx(sql)
                    .map_err(|e| sqlite_err_to_py(py, e))?;
            }
            let SqliteSessionCore {
                conn, sql_cache, ..
            } = &mut *guard;
            let Some(conn) = conn.as_mut() else {
                return Ok(None);
            };
            let (sqlite_sql, expected_params) = if let Some(hit) = sql_cache.get(sql) {
                hit
            } else {
                SqliteSessionCore::rewrite_cached(sql_cache, sql)
            };
            if *expected_params != params.len() {
                return Ok(None);
            }
            let mut stmt = conn
                .prepare_cached(sqlite_sql)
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
                            other => sqlite_value_ref_to_py(py, other)?.unbind(),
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
    }

    fn bind_pg_dbapi_param(
        py: Python<'_>,
        obj: &Bound<'_, PyAny>,
        ty: &PgType,
    ) -> PyResult<PgDbapiBoundParam> {
        if obj.is_none() {
            return Ok(PgDbapiBoundParam::Null);
        }
        let type_name = obj.get_type().name()?.to_string();

        if type_name == "Jsonb" || type_name == "Json" {
            let inner_obj = obj.getattr("obj")?;
            let dumps = obj.getattr("dumps")?;
            let json_str: String = if !dumps.is_none() {
                dumps.call1((inner_obj,))?.extract()?
            } else {
                let json_mod = py.import("json")?;
                json_mod.call_method1("dumps", (inner_obj,))?.extract()?
            };
            return match *ty {
                PgType::JSONB => Ok(PgDbapiBoundParam::Jsonb(json_str)),
                PgType::JSON => Ok(PgDbapiBoundParam::Json(json_str)),
                _ => Ok(PgDbapiBoundParam::Text(json_str)),
            };
        }

        if obj.is_instance_of::<PyBool>() {
            let b: bool = obj.extract()?;
            return match *ty {
                PgType::BOOL => Ok(PgDbapiBoundParam::Bool(b)),
                PgType::INT2 => Ok(PgDbapiBoundParam::Int2(if b { 1 } else { 0 })),
                PgType::INT4 => Ok(PgDbapiBoundParam::Int4(if b { 1 } else { 0 })),
                PgType::INT8 => Ok(PgDbapiBoundParam::Int8(if b { 1 } else { 0 })),
                _ => Ok(PgDbapiBoundParam::Text(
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
                    _ => Ok(PgDbapiBoundParam::Text(n.to_string())),
                };
            }
            let s: String = obj.str()?.extract()?;
            return match *ty {
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s)),
                _ => Ok(PgDbapiBoundParam::Text(s)),
            };
        }

        if obj.is_instance_of::<PyFloat>() {
            let f: f64 = obj.extract()?;
            return match *ty {
                PgType::FLOAT4 => Ok(PgDbapiBoundParam::Float4(f as f32)),
                PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(f)),
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(f.to_string())),
                _ => Ok(PgDbapiBoundParam::Text(f.to_string())),
            };
        }

        if let Ok(s) = obj.extract::<String>() {
            return match *ty {
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s)),
                PgType::INET => {
                    let raw = encode_pg_inet(&s, false)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid inet: {s}")))?;
                    Ok(PgDbapiBoundParam::Inet(raw))
                }
                PgType::CIDR => {
                    let raw = encode_pg_inet(&s, true)
                        .ok_or_else(|| PyValueError::new_err(format!("invalid cidr: {s}")))?;
                    Ok(PgDbapiBoundParam::Inet(raw))
                }
                PgType::JSONB => Ok(PgDbapiBoundParam::Jsonb(s)),
                PgType::JSON => Ok(PgDbapiBoundParam::Json(s)),
                PgType::UUID => {
                    let uuid_mod = py.import("uuid")?;
                    let u = uuid_mod.call_method1("UUID", (s,))?;
                    let raw: Vec<u8> = u.getattr("bytes")?.extract()?;
                    let arr: [u8; 16] = raw
                        .try_into()
                        .map_err(|_| PyValueError::new_err("invalid uuid"))?;
                    Ok(PgDbapiBoundParam::Uuid(arr))
                }
                PgType::DATE => {
                    let dt_mod = py.import("datetime")?;
                    let d = dt_mod
                        .getattr("date")?
                        .call_method1("fromisoformat", (s,))?;
                    let ord: i64 = d.call_method0("toordinal")?.extract()?;
                    Ok(PgDbapiBoundParam::Date((ord - PG_EPOCH_ORDINAL) as i32))
                }
                PgType::INT2 => Ok(PgDbapiBoundParam::Int2(
                    s.parse::<i16>()
                        .map_err(|_| PyValueError::new_err("invalid int2"))?,
                )),
                PgType::INT4 => Ok(PgDbapiBoundParam::Int4(
                    s.parse::<i32>()
                        .map_err(|_| PyValueError::new_err("invalid int4"))?,
                )),
                PgType::INT8 => Ok(PgDbapiBoundParam::Int8(
                    s.parse::<i64>()
                        .map_err(|_| PyValueError::new_err("invalid int8"))?,
                )),
                _ => Ok(PgDbapiBoundParam::Text(s)),
            };
        }

        if obj.is_instance_of::<PyBytes>() || obj.is_instance_of::<PyByteArray>() {
            let b: Vec<u8> = obj.extract()?;
            return Ok(PgDbapiBoundParam::Bytes(b));
        }

        if type_name == "memoryview" {
            let b: Vec<u8> = obj.call_method0("tobytes")?.extract()?;
            return Ok(PgDbapiBoundParam::Bytes(b));
        }

        if type_name == "Binary" {
            let inner = obj.getattr("obj")?;
            if inner.is_instance_of::<PyBytes>() || inner.is_instance_of::<PyByteArray>() {
                let b: Vec<u8> = inner.extract()?;
                return Ok(PgDbapiBoundParam::Bytes(b));
            }
            let inner_name = inner.get_type().name()?.to_string();
            if inner_name == "memoryview" {
                let b: Vec<u8> = inner.call_method0("tobytes")?.extract()?;
                return Ok(PgDbapiBoundParam::Bytes(b));
            }
        }

        if type_name == "Decimal" {
            let s: String = obj.str()?.extract()?;
            return match *ty {
                PgType::NUMERIC => Ok(PgDbapiBoundParam::Numeric(s)),
                PgType::FLOAT8 => Ok(PgDbapiBoundParam::Float8(
                    s.parse::<f64>().unwrap_or(f64::NAN),
                )),
                _ => Ok(PgDbapiBoundParam::Text(s)),
            };
        }

        if type_name == "UUID" {
            if *ty == PgType::UUID {
                let raw: Vec<u8> = obj.getattr("bytes")?.extract()?;
                let arr: [u8; 16] = raw
                    .try_into()
                    .map_err(|_| PyValueError::new_err("invalid uuid"))?;
                return Ok(PgDbapiBoundParam::Uuid(arr));
            }
            let s: String = obj.str()?.extract()?;
            return Ok(PgDbapiBoundParam::Text(s));
        }

        if type_name == "datetime" {
            if matches!(*ty, PgType::TIMESTAMP | PgType::TIMESTAMPTZ) {
                let dt_mod = py.import("datetime")?;
                let tzinfo = obj.getattr("tzinfo")?;
                let pg_epoch = if tzinfo.is_none() {
                    dt_mod.getattr("datetime")?.call1((2000, 1, 1, 0, 0, 0))?
                } else {
                    let utc = dt_mod.getattr("timezone")?.getattr("utc")?;
                    dt_mod
                        .getattr("datetime")?
                        .call1((2000, 1, 1, 0, 0, 0, 0, utc))?
                };
                let delta = obj.sub(&pg_epoch)?;
                let days: i64 = delta.getattr("days")?.extract()?;
                let secs: i64 = delta.getattr("seconds")?.extract()?;
                let usecs: i64 = delta.getattr("microseconds")?.extract()?;
                let total_us = ((days * 86_400) + secs) * 1_000_000 + usecs;
                return Ok(PgDbapiBoundParam::Timestamp(total_us));
            }
            if *ty == PgType::DATE {
                let ord: i64 = obj.call_method0("toordinal")?.extract()?;
                return Ok(PgDbapiBoundParam::Date((ord - PG_EPOCH_ORDINAL) as i32));
            }
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(PgDbapiBoundParam::Text(s));
        }

        if type_name == "date" {
            if *ty == PgType::DATE {
                let ord: i64 = obj.call_method0("toordinal")?.extract()?;
                return Ok(PgDbapiBoundParam::Date((ord - PG_EPOCH_ORDINAL) as i32));
            }
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(PgDbapiBoundParam::Text(s));
        }

        if type_name == "time" {
            if *ty == PgType::TIME {
                let h: i64 = obj.getattr("hour")?.extract()?;
                let m: i64 = obj.getattr("minute")?.extract()?;
                let s: i64 = obj.getattr("second")?.extract()?;
                let us: i64 = obj.getattr("microsecond")?.extract()?;
                let total_us = ((h * 3600) + (m * 60) + s) * 1_000_000 + us;
                return Ok(PgDbapiBoundParam::Time(total_us));
            }
            let s: String = obj.call_method0("isoformat")?.extract()?;
            return Ok(PgDbapiBoundParam::Text(s));
        }

        if type_name == "timedelta" {
            if *ty == PgType::INTERVAL {
                let days: i32 = obj.getattr("days")?.extract()?;
                let secs: i64 = obj.getattr("seconds")?.extract()?;
                let us: i64 = obj.getattr("microseconds")?.extract()?;
                return Ok(PgDbapiBoundParam::Interval(secs * 1_000_000 + us, days, 0));
            }
            let s: String = obj.str()?.extract()?;
            return Ok(PgDbapiBoundParam::Text(s));
        }

        if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            if let PgKind::Array(elem_ty) = ty.kind() {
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
                return Ok(PgDbapiBoundParam::GenericArr {
                    elem_oid: elem_ty.oid(),
                    elems,
                });
            }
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
        Ok(PgDbapiBoundParam::Text(s))
    }

    fn decode_pg_dbapi_cell<'py>(
        py: Python<'py>,
        row: &PgRow,
        idx: usize,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let col = &row.columns()[idx];
        let ty = col.type_();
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
                Some(f) => Ok((f as f64).into_pyobject(py)?.into_any()),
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
                        let dec_cls = py.import("decimal")?.getattr("Decimal")?;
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
                        let uuid_cls = py.import("uuid")?.getattr("UUID")?;
                        let kwargs = PyDict::new(py);
                        kwargs.set_item("bytes", PyBytes::new(py, &raw.0))?;
                        uuid_cls.call((), Some(&kwargs))
                    }
                }
            }
            PgType::DATE => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 4 => {
                        let days = i32::from_be_bytes([raw.0[0], raw.0[1], raw.0[2], raw.0[3]]) as i64;
                        let date_cls = py.import("datetime")?.getattr("date")?;
                        date_cls.call_method1("fromordinal", (PG_EPOCH_ORDINAL + days,))
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::TIME => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 8 => {
                        let us = i64::from_be_bytes(raw.0.try_into().unwrap());
                        let total_secs = us / 1_000_000;
                        let micro = (us % 1_000_000) as i32;
                        let h = (total_secs / 3600) as i32;
                        let m = ((total_secs % 3600) / 60) as i32;
                        let s = (total_secs % 60) as i32;
                        let time_cls = py.import("datetime")?.getattr("time")?;
                        time_cls.call1((h, m, s, micro))
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::TIMESTAMP | PgType::TIMESTAMPTZ => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) if raw.0.len() == 8 => {
                        let us = i64::from_be_bytes(raw.0.try_into().unwrap());
                        let dt_mod = py.import("datetime")?;
                        let td = dt_mod.getattr("timedelta")?.call1((0, 0, us))?;
                        if *ty == PgType::TIMESTAMPTZ && use_tz {
                            let utc = dt_mod.getattr("timezone")?.getattr("utc")?;
                            let base = dt_mod
                                .getattr("datetime")?
                                .call1((2000, 1, 1, 0, 0, 0, 0, utc))?;
                            let dt = base.add(&td)?;
                            if let Some(target_tz) = tz {
                                if !target_tz.is_none() {
                                    return dt.call_method1("astimezone", (target_tz,));
                                }
                            }
                            Ok(dt)
                        } else {
                            let base = dt_mod.getattr("datetime")?.call1((2000, 1, 1, 0, 0, 0))?;
                            base.add(&td)
                        }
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
                            .ok_or_else(|| PyValueError::new_err("interval out of timedelta range"))?;
                        Ok(PyDelta::new(py, d, s, u, false)?.into_any())
                    }
                    Some(raw) => Ok(PyBytes::new(py, &raw.0).into_any()),
                }
            }
            PgType::JSON => {
                match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(raw) => {
                        let s = String::from_utf8_lossy(&raw.0).into_owned();
                        Ok(s.into_pyobject(py)?.into_any())
                    }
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
            PgType::INT2_ARRAY => match row.try_get::<_, Option<Vec<Option<i16>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(v) => Ok(v.into_pyobject(py)?.into_any()),
            },
            PgType::INT4_ARRAY => match row.try_get::<_, Option<Vec<Option<i32>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(v) => Ok(v.into_pyobject(py)?.into_any()),
            },
            PgType::INT8_ARRAY => match row.try_get::<_, Option<Vec<Option<i64>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(v) => Ok(v.into_pyobject(py)?.into_any()),
            },
            PgType::TEXT_ARRAY | PgType::VARCHAR_ARRAY | PgType::BPCHAR_ARRAY | PgType::NAME_ARRAY => {
                match row.try_get::<_, Option<Vec<Option<String>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                    None => Ok(py.None().into_bound(py)),
                    Some(v) => Ok(v.into_pyobject(py)?.into_any()),
                }
            }
            PgType::BOOL_ARRAY => match row.try_get::<_, Option<Vec<Option<bool>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(v) => Ok(v.into_pyobject(py)?.into_any()),
            },
            PgType::FLOAT8_ARRAY => match row.try_get::<_, Option<Vec<Option<f64>>>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(v) => Ok(v.into_pyobject(py)?.into_any()),
            },
            _ => match row.try_get::<_, Option<PgRawBytes>>(idx).map_err(|e| pg_err_to_py(py, e))? {
                None => Ok(py.None().into_bound(py)),
                Some(raw) => match std::str::from_utf8(&raw.0) {
                    Ok(s) => Ok(s.into_pyobject(py)?.into_any()),
                    Err(_) => Ok(PyBytes::new(py, &raw.0).into_any()),
                },
            },
        }
    }

    enum PgExecErr {
        LockPoisoned,
        Closed,
        Pg(postgres::Error),
    }

    fn pg_exec_err_to_py(py: Python<'_>, err: PgExecErr) -> PyErr {
        match err {
            PgExecErr::LockPoisoned => PyRuntimeError::new_err("pg session lock poisoned"),
            PgExecErr::Closed => PyRuntimeError::new_err("PostgreSQL session is closed"),
            PgExecErr::Pg(e) => pg_err_to_py(py, e),
        }
    }

    fn decode_pg_dbapi_rows<'py>(
        py: Python<'py>,
        pg_rows: &[PgRow],
        col_meta: Vec<(String, u32)>,
        use_tz: bool,
        tz: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<(Bound<'py, PyList>, Option<Vec<(String, u32)>>, i64)> {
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
            for idx in 0..col_count {
                let py_val = decode_pg_dbapi_cell(py, row, idx, use_tz, tz)?;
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
        Ok((bound.cast_into::<PyList>()?, Some(col_meta), rowcount))
    }

    #[pyclass]
    pub struct RustPgSession {
        inner: Mutex<PgSessionCore>,
    }

    #[pymethods]
    impl RustPgSession {
        #[new]
        #[pyo3(signature = (dsn, isolation_level=None))]
        fn new(
            py: Python<'_>,
            dsn: &str,
            isolation_level: Option<String>,
        ) -> PyResult<Self> {
            let core = py
                .detach(|| PgSessionCore::connect(dsn, isolation_level))
                .map_err(|e| match e {
                    PgCoreConnectErr::Runtime(msg) => PyRuntimeError::new_err(msg),
                    PgCoreConnectErr::Pg(err) => pg_err_to_py(py, err),
                })?;
            Ok(Self {
                inner: Mutex::new(core),
            })
        }

        #[getter]
        fn autocommit(&self) -> PyResult<bool> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.autocommit)
        }

        #[setter]
        fn set_autocommit(&self, val: bool) -> PyResult<()> {
            let mut guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            guard.autocommit = val;
            Ok(())
        }

        #[getter]
        fn in_transaction(&self) -> PyResult<bool> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.in_tx)
        }

        #[getter]
        fn server_version(&self) -> PyResult<i32> {
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(guard.server_version)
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
            let guard = self
                .inner
                .lock()
                .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
            Ok(match guard.client.as_ref() {
                None => true,
                Some(c) => c.is_closed(),
            })
        }

        fn close(&self, py: Python<'_>) -> PyResult<()> {
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                guard.stmts.clear();
                guard.client = None;
                guard.in_tx = false;
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn commit(&self, py: Python<'_>) -> PyResult<()> {
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if guard.in_tx {
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    if let Some(client) = client.as_ref() {
                        runtime
                            .block_on(client.batch_execute("COMMIT"))
                            .map_err(PgExecErr::Pg)?;
                    }
                    guard.in_tx = false;
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn rollback(&self, py: Python<'_>) -> PyResult<()> {
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                if guard.in_tx {
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    if let Some(client) = client.as_ref() {
                        runtime
                            .block_on(client.batch_execute("ROLLBACK"))
                            .map_err(PgExecErr::Pg)?;
                    }
                    guard.in_tx = false;
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn execute_control(&self, py: Python<'_>, sql: &str) -> PyResult<()> {
            py.detach(|| {
                let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let needs_begin = !guard.autocommit && !guard.in_tx;
                let PgSessionCore {
                    runtime,
                    client,
                    begin_sql,
                    in_tx,
                    ..
                } = &mut *guard;
                let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                if needs_begin {
                    let (b_res, c_res) = runtime.block_on(pipeline_ordered(
                        client.batch_execute(begin_sql),
                        client.batch_execute(sql),
                    ));
                    b_res.map_err(PgExecErr::Pg)?;
                    *in_tx = true;
                    c_res.map_err(PgExecErr::Pg)?;
                } else {
                    runtime
                        .block_on(client.batch_execute(sql))
                        .map_err(PgExecErr::Pg)?;
                }
                Ok(())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        fn ping(&self, py: Python<'_>) -> PyResult<bool> {
            py.detach(|| {
                let guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let Some(client) = guard.client.as_ref() else {
                    return Ok(false);
                };
                if client.is_closed() {
                    return Ok(false);
                }
                Ok(guard.runtime.block_on(client.simple_query("SELECT 1")).is_ok())
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
        }

        #[pyo3(signature = (sql, params=None, use_tz=false, tz=None))]
        fn dbapi_execute<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: Option<&Bound<'py, PyAny>>,
            use_tz: bool,
            tz: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<(Bound<'py, PyList>, Option<Vec<(String, u32)>>, i64)> {
            let kw = first_sql_keyword(sql);
            let no_params = params.is_none() || params.is_some_and(|p| p.is_none());

            let is_commit = kw.eq_ignore_ascii_case("COMMIT") && no_params;
            let is_rollback =
                kw.eq_ignore_ascii_case("ROLLBACK") && !is_rollback_to_savepoint(sql) && no_params;
            let is_begin = kw.eq_ignore_ascii_case("BEGIN") && no_params;
            if is_commit || is_rollback || is_begin {
                py.detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let PgSessionCore {
                        runtime, client, ..
                    } = &*guard;
                    if let Some(client) = client.as_ref() {
                        runtime
                            .block_on(client.batch_execute(sql))
                            .map_err(PgExecErr::Pg)?;
                    }
                    guard.in_tx = is_begin;
                    Ok(())
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;
                return Ok((PyList::empty(py), None, -1));
            }

            if no_params
                && !has_multiple_sql_statements(sql)
                && (kw.eq_ignore_ascii_case("SAVEPOINT")
                    || kw.eq_ignore_ascii_case("RELEASE")
                    || is_rollback_to_savepoint(sql))
            {
                self.execute_control(py, sql)?;
                return Ok((PyList::empty(py), None, -1));
            }

            let is_set_tz = kw.eq_ignore_ascii_case("SET")
                && sql.to_ascii_uppercase().contains("TIME ZONE");

            if no_params
                && (has_multiple_sql_statements(sql)
                    || kw.eq_ignore_ascii_case("SAVEPOINT")
                    || kw.eq_ignore_ascii_case("RELEASE")
                    || is_rollback_to_savepoint(sql)
                    || kw.eq_ignore_ascii_case("CREATE")
                    || kw.eq_ignore_ascii_case("DROP")
                    || kw.eq_ignore_ascii_case("ALTER")
                    || kw.eq_ignore_ascii_case("SET")
                    || kw.eq_ignore_ascii_case("VACUUM")
                    || kw.eq_ignore_ascii_case("ANALYZE")
                    || kw.eq_ignore_ascii_case("TRUNCATE"))
            {
                let clear_stmts =
                    kw.eq_ignore_ascii_case("DROP") || kw.eq_ignore_ascii_case("ALTER");
                let msgs = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        guard.ensure_tx_started().map_err(PgExecErr::Pg)?;
                        let PgSessionCore {
                            runtime,
                            client,
                            stmts,
                            timezone_name,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let msgs = runtime
                            .block_on(client.simple_query(sql))
                            .map_err(PgExecErr::Pg)?;
                        if clear_stmts {
                            stmts.clear();
                        }
                        if is_set_tz {
                            if let Ok(tz_row) =
                                runtime.block_on(client.query_one("SHOW TimeZone", &[]))
                            {
                                let tz_s: String = tz_row.get(0);
                                *timezone_name = tz_s;
                            }
                        }
                        Ok(msgs)
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;
                let mut rowcount: i64 = -1;
                let out_rows = PyList::empty(py);
                let mut col_meta: Option<Vec<(String, u32)>> = None;
                for m in msgs {
                    match m {
                        SimpleQueryMessage::CommandComplete(n) => {
                            rowcount = n as i64;
                        }
                        SimpleQueryMessage::Row(srow) => {
                            let cols = srow.columns();
                            if col_meta.is_none() {
                                col_meta = Some(
                                    cols.iter().map(|c| (c.name().to_owned(), 25u32)).collect(),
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
                Rows(Vec<(String, u32)>, Vec<PgRow>),
            }

            if no_params {
                let outcome = py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        guard.ensure_tx_started().map_err(PgExecErr::Pg)?;
                        let PgSessionCore {
                            runtime,
                            client,
                            timezone_name,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let stmt = runtime
                            .block_on(client.prepare(sql))
                            .map_err(PgExecErr::Pg)?;
                        if stmt.columns().is_empty() {
                            let affected = runtime
                                .block_on(client.execute(&stmt, &[]))
                                .map_err(PgExecErr::Pg)?;
                            if is_set_tz {
                                if let Ok(tz_row) =
                                    runtime.block_on(client.query_one("SHOW TimeZone", &[]))
                                {
                                    let tz_s: String = tz_row.get(0);
                                    *timezone_name = tz_s;
                                }
                            }
                            Ok(DbapiOutcome::NonQuery(affected))
                        } else {
                            let col_meta: Vec<(String, u32)> = stmt
                                .columns()
                                .iter()
                                .map(|c| (c.name().to_owned(), c.type_().oid()))
                                .collect();
                            let pg_rows = runtime
                                .block_on(client.query(&stmt, &[]))
                                .map_err(PgExecErr::Pg)?;
                            Ok(DbapiOutcome::Rows(col_meta, pg_rows))
                        }
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?;
                return match outcome {
                    DbapiOutcome::NonQuery(affected) => Ok((PyList::empty(py), None, affected as i64)),
                    DbapiOutcome::Rows(col_meta, pg_rows) => {
                        decode_pg_dbapi_rows(py, &pg_rows, col_meta, use_tz, tz)
                    }
                };
            }

            let cached_stmt = {
                let guard = self
                    .inner
                    .lock()
                    .map_err(|_| PyRuntimeError::new_err("pg session lock poisoned"))?;
                guard.stmts.get(sql).map(|(st, cnt)| (st.clone(), *cnt))
            };
            let (stmt, expected_params) = match cached_stmt {
                Some(hit) => hit,
                None => py
                    .detach(|| {
                        let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                        guard.ensure_tx_started().map_err(PgExecErr::Pg)?;
                        let in_tx = guard.in_tx;
                        let PgSessionCore {
                            runtime,
                            client,
                            stmts,
                            ..
                        } = &mut *guard;
                        let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                        let (st_ref, cnt) =
                            match PgSessionCore::get_or_prepare(runtime, client, stmts, sql) {
                                Ok(pair) => pair,
                                Err(_) if !in_tx => {
                                    stmts.clear();
                                    PgSessionCore::get_or_prepare(runtime, client, stmts, sql)
                                        .map_err(PgExecErr::Pg)?
                                }
                                Err(e) => return Err(PgExecErr::Pg(e)),
                            };
                        Ok((st_ref.clone(), *cnt))
                    })
                    .map_err(|e| pg_exec_err_to_py(py, e))?,
            };

            let mut bound_params: Vec<PgDbapiBoundParam> = Vec::with_capacity(expected_params);
            if let Some(p) = params {
                if !p.is_none() {
                    let seq = p.cast::<PySequence>()?;
                    let plen = seq.len()?;
                    if plen != expected_params {
                        return Err(PyValueError::new_err(format!(
                            "expected {expected_params} params, got {plen}"
                        )));
                    }
                    for (i, ptype) in stmt.params().iter().enumerate() {
                        let item = seq.get_item(i)?;
                        bound_params.push(bind_pg_dbapi_param(py, &item, ptype)?);
                    }
                }
            }

            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let needs_begin = !guard.autocommit && !guard.in_tx;
                    let PgSessionCore {
                        runtime,
                        client,
                        begin_sql,
                        in_tx,
                        timezone_name,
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

                    if stmt.columns().is_empty() {
                        let affected = if needs_begin {
                            let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(begin_sql),
                                client.execute(&stmt, param_slice),
                            ));
                            b_res.map_err(PgExecErr::Pg)?;
                            *in_tx = true;
                            e_res.map_err(PgExecErr::Pg)?
                        } else {
                            runtime
                                .block_on(client.execute(&stmt, param_slice))
                                .map_err(PgExecErr::Pg)?
                        };
                        if is_set_tz {
                            if let Ok(tz_row) =
                                runtime.block_on(client.query_one("SHOW TimeZone", &[]))
                            {
                                let tz_s: String = tz_row.get(0);
                                *timezone_name = tz_s;
                            }
                        }
                        Ok(DbapiOutcome::NonQuery(affected))
                    } else {
                        let col_meta: Vec<(String, u32)> = stmt
                            .columns()
                            .iter()
                            .map(|c| (c.name().to_owned(), c.type_().oid()))
                            .collect();
                        let pg_rows = if needs_begin {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(begin_sql),
                                client.query(&stmt, param_slice),
                            ));
                            b_res.map_err(PgExecErr::Pg)?;
                            *in_tx = true;
                            q_res.map_err(PgExecErr::Pg)?
                        } else {
                            runtime
                                .block_on(client.query(&stmt, param_slice))
                                .map_err(PgExecErr::Pg)?
                        };
                        Ok(DbapiOutcome::Rows(col_meta, pg_rows))
                    }
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            match outcome {
                DbapiOutcome::NonQuery(affected) => Ok((PyList::empty(py), None, affected as i64)),
                DbapiOutcome::Rows(col_meta, pg_rows) => {
                    decode_pg_dbapi_rows(py, &pg_rows, col_meta, use_tz, tz)
                }
            }
        }

        fn dbapi_executemany(
            &self,
            py: Python<'_>,
            sql: &str,
            param_list: &Bound<'_, PyAny>,
        ) -> PyResult<i64> {
            let (stmt, expected_params) = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    guard.ensure_tx_started().map_err(PgExecErr::Pg)?;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        ..
                    } = &mut *guard;
                    let client = client.as_ref().ok_or(PgExecErr::Closed)?;
                    let (st_ref, expected_params_ref) =
                        PgSessionCore::get_or_prepare(runtime, client, stmts, sql)
                            .map_err(PgExecErr::Pg)?;
                    Ok((st_ref.clone(), *expected_params_ref))
                })
                .map_err(|e| pg_exec_err_to_py(py, e))?;

            let mut all_rows_bound: Vec<Vec<PgDbapiBoundParam>> = Vec::new();
            for item in param_list.try_iter()? {
                let row_p = item?;
                let seq = row_p.cast::<PySequence>()?;
                if seq.len()? != expected_params {
                    return Err(PyValueError::new_err("parameter count mismatch"));
                }
                let mut bound_params = Vec::with_capacity(expected_params);
                for (i, ptype) in stmt.params().iter().enumerate() {
                    let v = seq.get_item(i)?;
                    bound_params.push(bind_pg_dbapi_param(py, &v, ptype)?);
                }
                all_rows_bound.push(bound_params);
            }

            py.detach(|| {
                let guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                let client = guard.client.as_ref().ok_or(PgExecErr::Closed)?;
                let mut total: i64 = 0;
                for bound_params in &all_rows_bound {
                    let affected = if bound_params.is_empty() {
                        guard
                            .runtime
                            .block_on(client.execute(&stmt, &[]))
                            .map_err(PgExecErr::Pg)?
                    } else if bound_params.len() <= super::PG_STACK_PARAM_CAP {
                        let mut refs: [&(dyn ToSql + Sync); super::PG_STACK_PARAM_CAP] =
                            [&bound_params[0]; super::PG_STACK_PARAM_CAP];
                        for (dst, src) in refs.iter_mut().zip(bound_params.iter()) {
                            *dst = src;
                        }
                        guard
                            .runtime
                            .block_on(client.execute(&stmt, &refs[..bound_params.len()]))
                            .map_err(PgExecErr::Pg)?
                    } else {
                        let param_refs: Vec<&(dyn ToSql + Sync)> = bound_params
                            .iter()
                            .map(|b| b as &(dyn ToSql + Sync))
                            .collect();
                        guard
                            .runtime
                            .block_on(client.execute(&stmt, &param_refs))
                            .map_err(PgExecErr::Pg)?
                    };
                    total += affected as i64;
                }
                Ok(total)
            })
            .map_err(|e| pg_exec_err_to_py(py, e))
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
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(WireError::ConnectionFailed("pg session lock poisoned".to_string()));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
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
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(WireError::ConnectionFailed("pg session lock poisoned".to_string()));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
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

        fn exec_values<'py>(
            &self,
            py: Python<'py>,
            sql: &str,
            params: &Bound<'py, PyTuple>,
            field_names: &Bound<'py, PyTuple>,
            col_coercions: &[u8],
        ) -> PyResult<Option<Bound<'py, PyList>>> {
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(WireError::ConnectionFailed("pg session lock poisoned".to_string()));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(_) => return Ok(None),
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
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(WireError::ConnectionFailed("pg session lock poisoned".to_string()));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
                Err(_) => return Ok(None),
            };
            hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
        }

        fn exec_count(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<i64>> {
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let res = py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return None;
                };
                let Ok(pg_rows) = guard.query_wire_rows(sql, &wire_params) else {
                    return None;
                };
                decode_pg_count(&pg_rows)
            });
            Ok(res)
        }

        fn exec_exists(
            &self,
            py: Python<'_>,
            sql: &str,
            params: &Bound<'_, PyTuple>,
        ) -> PyResult<Option<bool>> {
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let res = py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return None;
                };
                let Ok(pg_rows) = guard.query_wire_rows(sql, &wire_params) else {
                    return None;
                };
                Some(!pg_rows.is_empty())
            });
            Ok(res)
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
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            let pg_rows = match py.detach(|| {
                let Ok(mut guard) = self.inner.lock() else {
                    return Err(WireError::ConnectionFailed("pg session lock poisoned".to_string()));
                };
                guard.query_wire_rows(sql, &wire_params)
            }) {
                Ok(r) => r,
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
            let Ok(wire_params) = extract_wire_params(params) else {
                return Ok(None);
            };
            enum WriteOutcome {
                Fallback,
                Affected(u64),
                Returning(Vec<PgRow>),
            }
            let outcome = py
                .detach(|| {
                    let mut guard = self.inner.lock().map_err(|_| PgExecErr::LockPoisoned)?;
                    let needs_begin = !guard.autocommit && !guard.in_tx;
                    let cached_hit = guard.stmts.contains_key(sql);
                    if !cached_hit {
                        guard.ensure_tx_started().map_err(PgExecErr::Pg)?;
                    }
                    let pipeline_begin = cached_hit && needs_begin;
                    let in_tx_now = guard.in_tx;
                    let PgSessionCore {
                        runtime,
                        client,
                        stmts,
                        begin_sql,
                        in_tx,
                        ..
                    } = &mut *guard;
                    let Some(client) = client.as_ref() else {
                        return Ok(WriteOutcome::Fallback);
                    };
                    let (stmt_ref, expected_params) =
                        match PgSessionCore::get_or_prepare(runtime, client, stmts, sql) {
                            Ok(pair) => pair,
                            Err(_) if !in_tx_now => {
                                stmts.clear();
                                PgSessionCore::get_or_prepare(runtime, client, stmts, sql)
                                    .map_err(PgExecErr::Pg)?
                            }
                            Err(e) => return Err(PgExecErr::Pg(e)),
                        };
                    if *expected_params != wire_params.len() {
                        return Ok(WriteOutcome::Fallback);
                    }
                    if wire_params.is_empty() {
                        if returning_single {
                            let rows = if pipeline_begin {
                                let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                    client.batch_execute(begin_sql),
                                    client.query(stmt_ref, &[]),
                                ));
                                b_res.map_err(PgExecErr::Pg)?;
                                *in_tx = true;
                                q_res.map_err(PgExecErr::Pg)?
                            } else {
                                runtime
                                    .block_on(client.query(stmt_ref, &[]))
                                    .map_err(PgExecErr::Pg)?
                            };
                            return Ok(WriteOutcome::Returning(rows));
                        }
                        let affected = if pipeline_begin {
                            let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(begin_sql),
                                client.execute(stmt_ref, &[]),
                            ));
                            b_res.map_err(PgExecErr::Pg)?;
                            *in_tx = true;
                            e_res.map_err(PgExecErr::Pg)?
                        } else {
                            runtime
                                .block_on(client.execute(stmt_ref, &[]))
                                .map_err(PgExecErr::Pg)?
                        };
                        return Ok(WriteOutcome::Affected(affected));
                    }
                    let Ok(bound) = bind_pg_params(&wire_params, stmt_ref.params()) else {
                        return Ok(WriteOutcome::Fallback);
                    };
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
                        let rows = if pipeline_begin {
                            let (b_res, q_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(begin_sql),
                                client.query(stmt_ref, param_slice),
                            ));
                            b_res.map_err(PgExecErr::Pg)?;
                            *in_tx = true;
                            q_res.map_err(PgExecErr::Pg)?
                        } else {
                            runtime
                                .block_on(client.query(stmt_ref, param_slice))
                                .map_err(PgExecErr::Pg)?
                        };
                        Ok(WriteOutcome::Returning(rows))
                    } else {
                        let affected = if pipeline_begin {
                            let (b_res, e_res) = runtime.block_on(pipeline_ordered(
                                client.batch_execute(begin_sql),
                                client.execute(stmt_ref, param_slice),
                            ));
                            b_res.map_err(PgExecErr::Pg)?;
                            *in_tx = true;
                            e_res.map_err(PgExecErr::Pg)?
                        } else {
                            runtime
                                .block_on(client.execute(stmt_ref, param_slice))
                                .map_err(PgExecErr::Pg)?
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
                        Some(row) => decode_pg_dbapi_cell(py, row, 0, false, None)?.unbind(),
                        None => py.None(),
                    };
                    Ok(Some((rows.len() as i64, ret_val)))
                }
            }
        }
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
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
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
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
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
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
    pub fn async_wire_exec_count(
        py: Python<'_>,
        dsn: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<i64>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
            Err(_) => return Ok(None),
        };
        Ok(decode_pg_count(&pg_rows))
    }

    #[pyfunction]
    pub fn async_wire_exec_exists(
        py: Python<'_>,
        dsn: &str,
        sql: &str,
        params: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<bool>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
            Err(_) => return Ok(None),
        };
        Ok(Some(!pg_rows.is_empty()))
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn async_wire_exec_values<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        field_names: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_values(py, &pg_rows, field_names, col_coercions)
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn async_wire_exec_values_list<'py>(
        py: Python<'py>,
        dsn: &str,
        sql: &str,
        params: &Bound<'py, PyTuple>,
        col_coercions: &[u8],
        flat: bool,
    ) -> PyResult<Option<Bound<'py, PyList>>> {
        let Ok(wire_params) = extract_wire_params(params) else {
            return Ok(None);
        };
        let dsn_owned = dsn.to_owned();
        let sql_owned = sql.to_owned();
        let pg_rows = match py.detach(move || run_async_pg_query(&dsn_owned, &sql_owned, &wire_params)) {
            Ok(r) => r,
            Err(_) => return Ok(None),
        };
        hydrate_pg_rows_to_values_list(py, &pg_rows, col_coercions, flat)
    }

    #[pyfunction]
    pub fn async_wire_close_pools() -> PyResult<()> {
        close_all_async_pg_pools();
        Ok(())
    }

    pub fn register_wire_v2_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<RustSqliteSession>()?;
        m.add_class::<RustPgSession>()?;
        m.add_function(wrap_pyfunction!(async_wire_exec_models, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_models_with_relations, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_count, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_exists, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_values, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_exec_values_list, m)?)?;
        m.add_function(wrap_pyfunction!(async_wire_close_pools, m)?)?;
        Ok(())
    }
}

#[cfg(feature = "python")]
pub fn register_wire_v2(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    py_wire_v2::register_wire_v2_module(m)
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
        assert!(!invalidates_sqlite_stmt_cache("SELECT"));
    }
}
