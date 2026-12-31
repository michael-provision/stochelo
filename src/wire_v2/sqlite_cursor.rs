use super::{MAX_CACHED_STMTS, WireError, map_sqlite_wire_err};
use hashlink::LruCache;
use rusqlite::{CachedStatement, Connection, Rows, Statement};
use self_cell::{MutBorrow, self_cell};
use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::ops::Deref;
use std::rc::Rc;

enum Prepared<'db> {
    Cached(CachedStatement<'db>),
    Uncached(Statement<'db>),
}

impl<'db> Prepared<'db> {
    fn statement(&mut self) -> &mut Statement<'db> {
        match self {
            Self::Cached(stmt) => stmt,
            Self::Uncached(stmt) => stmt,
        }
    }
}

self_cell!(
    struct ActiveRows<'db> {
        owner: MutBorrow<Prepared<'db>>,
        #[covariant]
        dependent: Rows,
    }
);

self_cell!(
    struct Cursor {
        owner: Rc<Connection>,
        #[not_covariant]
        dependent: ActiveRows,
    }
);

self_cell!(
    struct ReadStatement {
        owner: Rc<Connection>,
        #[not_covariant]
        dependent: CachedStatement,
    }
);

pub(super) struct DirectRead<'db> {
    db: &'db SessionDb,
    sql: String,
    statement: ReadStatement,
    verified: Option<Box<[u8]>>,
}

impl DirectRead<'_> {
    pub(super) fn query<T>(
        mut self,
        coercions: &[u8],
        bind: impl FnOnce(&mut Statement<'_>) -> Result<(), WireError>,
        read: impl FnOnce(&mut Rows<'_>) -> Result<T, WireError>,
    ) -> Result<T, WireError> {
        let matches = self.verified.as_deref() == Some(coercions);
        let result = self.statement.with_dependent_mut(|_, stmt| {
            bind(stmt)?;
            let value =
                crate::wire_exec::read_sqlite_statement(stmt, coercions, matches, |stmt| {
                    read(&mut stmt.raw_query())
                })?;
            stmt.clear_bindings();
            Ok(value)
        });
        let mut reads = self.db.reads.borrow_mut();
        if result.is_ok() {
            let verified = self
                .verified
                .filter(|_| matches)
                .unwrap_or_else(|| coercions.into());
            reads.insert(self.sql, (self.statement, verified));
        }
        self.db
            .set_prepared_statement_cache_capacity(MAX_CACHED_STMTS - reads.len());
        result
    }
}

type ReadCache = LruCache<String, (ReadStatement, Box<[u8]>)>;

#[derive(Default)]
struct PendingCursors {
    first: Option<(u64, Cursor)>,
    others: HashMap<u64, Cursor>,
}

impl PendingCursors {
    fn insert(&mut self, key: u64, cursor: Cursor) {
        if self.first.is_none() {
            self.first = Some((key, cursor));
        } else {
            self.others.insert(key, cursor);
        }
    }

    fn remove(&mut self, key: u64) -> Option<Cursor> {
        if self.first.as_ref().is_some_and(|(id, _)| *id == key) {
            self.first.take().map(|(_, cursor)| cursor)
        } else {
            self.others.remove(&key)
        }
    }
}

pub(super) struct SessionDb {
    reads: RefCell<ReadCache>,
    db: Rc<Connection>,
    next_key: Cell<u64>,
    cursors: RefCell<PendingCursors>,
}

// SAFETY: The connection is Send. Every Rc and statement borrowing it stays
// inside this unit, which moves together and is never shared across threads.
unsafe impl Send for SessionDb {}

impl Deref for SessionDb {
    type Target = Connection;

    fn deref(&self) -> &Self::Target {
        &self.db
    }
}

impl From<Connection> for SessionDb {
    fn from(db: Connection) -> Self {
        Self {
            reads: RefCell::new(LruCache::new(MAX_CACHED_STMTS)),
            db: Rc::new(db),
            next_key: Cell::new(0),
            cursors: RefCell::default(),
        }
    }
}

impl SessionDb {
    pub(super) fn prepare_read(&self, sql: &str) -> Result<DirectRead<'_>, WireError> {
        let sql = sql.trim();
        let hit = self.reads.borrow_mut().remove_entry(sql);
        let (sql, statement, verified) = match hit {
            Some((key, (stmt, previous))) => (key, stmt, Some(previous)),
            None => {
                let stmt = ReadStatement::try_new(self.db.clone(), |db| db.prepare_cached(sql))
                    .map_err(map_sqlite_wire_err)?;
                (sql.to_owned(), stmt, None)
            }
        };
        Ok(DirectRead {
            db: self,
            sql,
            statement,
            verified,
        })
    }

    pub(super) fn prepare_cached(&self, sql: &str) -> rusqlite::Result<CachedStatement<'_>> {
        self.prepare_untyped(&self.db, sql)
    }

    fn prepare_untyped<'a>(
        &self,
        db: &'a Connection,
        sql: &str,
    ) -> rusqlite::Result<CachedStatement<'a>> {
        if self.reads.borrow().is_empty() {
            return db.prepare_cached(sql);
        }
        let cached = self.reads.borrow_mut().remove(sql.trim());
        if let Some(previous) = cached {
            db.set_prepared_statement_cache_capacity(MAX_CACHED_STMTS - self.reads.borrow().len());
            drop(previous);
            return db.prepare_cached(sql);
        }
        let stmt = db.prepare_cached(sql)?;
        if stmt.get_status(rusqlite::StatementStatus::Run) == 0 {
            self.release_reads();
        }
        Ok(stmt)
    }

    fn release_reads(&self) {
        self.db
            .set_prepared_statement_cache_capacity(MAX_CACHED_STMTS);
        self.reads.borrow_mut().clear();
    }

    pub(super) fn flush_prepared_statement_cache(&self) {
        self.release_reads();
        self.db.flush_prepared_statement_cache();
    }

    pub(super) fn exclusive(&mut self) -> Option<&mut Connection> {
        self.release_reads();
        Rc::get_mut(&mut self.db)
    }

    pub(super) fn open_rows<E>(
        &self,
        sql: &str,
        cache: bool,
        map_error: impl FnOnce(rusqlite::Error) -> E,
        bind: impl FnOnce(&mut rusqlite::Statement<'_>) -> Result<(), E>,
    ) -> Result<u64, E> {
        let cursor = Cursor::try_new(self.db.clone(), |db| {
            let mut stmt = if cache {
                self.prepare_untyped(db, sql).map(Prepared::Cached)
            } else {
                db.prepare(sql).map(Prepared::Uncached)
            }
            .map_err(map_error)?;
            bind(stmt.statement())?;
            Ok(ActiveRows::new(MutBorrow::new(stmt), |s| {
                s.borrow_mut().statement().raw_query()
            }))
        })?;
        let key = self.next_key.get();
        self.next_key.set(key.wrapping_add(1));
        self.cursors.borrow_mut().insert(key, cursor);
        Ok(key)
    }

    pub(super) fn advance<T, E>(
        &self,
        key: u64,
        read: impl FnOnce(&mut Rows<'_>) -> Result<(T, bool), E>,
    ) -> Option<Result<T, E>> {
        let mut cursor = self.cursors.borrow_mut().remove(key)?;
        let result =
            cursor.with_dependent_mut(|_, active| active.with_dependent_mut(|_, rows| read(rows)));
        Some(result.map(|(value, more)| {
            if more {
                self.cursors.borrow_mut().insert(key, cursor);
            }
            value
        }))
    }

    pub(super) fn discard(&self, key: u64) {
        let cursor = self.cursors.borrow_mut().remove(key);
        drop(cursor);
    }
}
