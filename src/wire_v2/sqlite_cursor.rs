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

pub(super) struct SessionDb {
    db: Rc<Connection>,
    next_key: Cell<u64>,
    cursors: RefCell<HashMap<u64, Cursor>>,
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
            db: Rc::new(db),
            next_key: Cell::new(0),
            cursors: RefCell::new(HashMap::new()),
        }
    }
}

impl SessionDb {
    pub(super) fn exclusive(&mut self) -> Option<&mut Connection> {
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
                db.prepare_cached(sql).map(Prepared::Cached)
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
        let mut cursor = self.cursors.borrow_mut().remove(&key)?;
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
        let cursor = self.cursors.borrow_mut().remove(&key);
        drop(cursor);
    }
}
