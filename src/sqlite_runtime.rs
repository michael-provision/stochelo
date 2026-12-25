use std::ffi::{c_char, c_int};
use std::sync::OnceLock;

use pyo3::prelude::*;
use rusqlite::ffi;

static SHARED: OnceLock<Result<bool, String>> = OnceLock::new();

unsafe extern "C" {
    fn stochelo_sqlite_api() -> *mut ffi::sqlite3_api_routines;
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let v = ffi::SQLITE_VERSION_NUMBER;
    m.add(
        "_SQLITE_MIN_VERSION",
        (v / 1_000_000, (v / 1_000) % 1_000, v % 1_000),
    )?;
    m.add_function(wrap_pyfunction!(initialize, m)?)
}

#[pyfunction(name = "_init_sqlite")]
pub(crate) fn initialize() -> bool {
    *SHARED
        .get_or_init(|| unsafe {
            ffi::rusqlite_extension_init2(stochelo_sqlite_api())
                .map(|()| false)
                .map_err(|error| error.to_string())
        })
        .as_ref()
        .expect("bundled SQLite must match the rusqlite bindings")
}

#[unsafe(no_mangle)]
unsafe extern "C" fn sqlite3_stochelo_init(
    _db: *mut ffi::sqlite3,
    _error: *mut *mut c_char,
    api: *mut ffi::sqlite3_api_routines,
) -> c_int {
    if api.is_null()
        || unsafe {
            (*api)
                .libversion_number
                .is_none_or(|f| f() < ffi::SQLITE_VERSION_NUMBER)
        }
    {
        return ffi::SQLITE_ERROR;
    }
    let table = unsafe { &*api };
    if table.serialize.is_none()
        || table.deserialize.is_none()
        || table.column_decltype.is_none()
        || table.complete.is_none()
        || table.update_hook.is_none()
        || table.commit_hook.is_none()
        || table.rollback_hook.is_none()
        || table.progress_handler.is_none()
        || table.set_authorizer.is_none()
        || table.backup_init.is_none()
        || unsafe { table.xthreadsafe.is_none_or(|f| f() == 0) }
    {
        return ffi::SQLITE_ERROR;
    }
    match SHARED.get_or_init(|| unsafe {
        ffi::rusqlite_extension_init2(api)
            .map(|()| true)
            .or_else(|_| ffi::rusqlite_extension_init2(stochelo_sqlite_api()).map(|()| false))
            .map_err(|error| error.to_string())
    }) {
        Ok(true) => ffi::SQLITE_OK,
        _ => ffi::SQLITE_ERROR,
    }
}
