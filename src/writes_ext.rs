#[cfg(feature = "python")]
use pyo3::ffi;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyList, PyString, PyTuple};

use crate::compiler::{PgWriteCasts, push_write_placeholder, quote_identifier};
#[cfg(feature = "python")]
use crate::hydrate::maybe_convert_bool_ptr;

fn push_qual_col(out: &mut String, table: &str, col: &str) {
    quote_identifier(out, table);
    out.push('.');
    quote_identifier(out, col);
}

pub fn compile_bulk_update_sql(
    table: &str,
    pk_col: &str,
    field_cols: &[String],
    pg_cast_types: Option<&[String]>,
    row_count: usize,
) -> String {
    bulk_update_sql(table, pk_col, &[], field_cols, pg_cast_types, row_count)
}

fn bulk_update_sql(
    table: &str,
    pk_col: &str,
    extra_pk_cols: &[String],
    field_cols: &[String],
    pg_cast_types: Option<&[String]>,
    row_count: usize,
) -> String {
    if row_count == 0 || field_cols.is_empty() {
        return String::new();
    }

    let mut key = String::new();
    let mut placeholder = String::new();
    let mut case = String::from("CASE");
    let mut when = String::from(" WHEN ");
    if extra_pk_cols.is_empty() {
        quote_identifier(&mut key, pk_col);
        placeholder.push_str("%s");
        case.push(' ');
        case.push_str(&key);
    } else {
        key.push('(');
        quote_identifier(&mut key, pk_col);
        placeholder.push_str("(%s");
        for col in extra_pk_cols {
            key.push_str(", ");
            quote_identifier(&mut key, col);
            placeholder.push_str(", %s");
        }
        key.push(')');
        placeholder.push(')');
        when.push_str(&key);
        when.push_str(" = ");
    }
    when.push_str(&placeholder);
    when.push_str(" THEN %s");
    let when_clauses = when.repeat(row_count);

    let mut in_placeholders = String::with_capacity(row_count * (placeholder.len() + 2));
    for idx in 0..row_count {
        if idx > 0 {
            in_placeholders.push_str(", ");
        }
        in_placeholders.push_str(&placeholder);
    }

    let est_cap = 64 + field_cols.len() * (when_clauses.len() + 48) + in_placeholders.len();
    let mut sql = String::with_capacity(est_cap);
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, table);
    sql.push_str(" SET ");

    for (idx, col) in field_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = ");
        let cast_ty = pg_cast_types.and_then(|tys| tys.get(idx)).map(|s| s.as_str());
        if cast_ty.is_some() {
            sql.push_str("CAST(");
        }
        sql.push_str(&case);
        sql.push_str(&when_clauses);
        sql.push_str(" END");
        if let Some(pg_ty) = cast_ty {
            sql.push_str(" AS ");
            sql.push_str(pg_ty);
            sql.push(')');
        }
    }

    sql.push_str(" WHERE ");
    sql.push_str(&key);
    sql.push_str(" IN (");
    sql.push_str(&in_placeholders);
    sql.push(')');
    sql
}

fn push_on_conflict_suffix(
    sql: &mut String,
    conflict_mode: &str,
    unique_cols: &[String],
    update_cols: &[String],
) {
    match conflict_mode {
        "ignore" => {
            sql.push_str(" ON CONFLICT DO NOTHING");
        }
        "update" => {
            sql.push_str(" ON CONFLICT(");
            for (idx, ucol) in unique_cols.iter().enumerate() {
                if idx > 0 {
                    sql.push_str(", ");
                }
                quote_identifier(sql, ucol);
            }
            sql.push_str(") DO UPDATE SET ");
            for (idx, fcol) in update_cols.iter().enumerate() {
                if idx > 0 {
                    sql.push_str(", ");
                }
                quote_identifier(sql, fcol);
                sql.push_str(" = EXCLUDED.");
                quote_identifier(sql, fcol);
            }
        }
        _ => {}
    }
}

pub fn compile_upsert_sql(
    table: &str,
    columns: &[String],
    row_count: usize,
    conflict_mode: &str,
    unique_cols: &[String],
    update_cols: &[String],
    returning_col: Option<&str>,
) -> String {
    if row_count == 0 {
        return String::new();
    }
    let mut sql = String::with_capacity(128 + columns.len() * 16 + row_count * columns.len() * 4);
    sql.push_str(if conflict_mode == "sqlite_ignore" {
        "INSERT OR IGNORE INTO "
    } else {
        "INSERT INTO "
    });
    quote_identifier(&mut sql, table);
    if columns.is_empty() {
        sql.push_str(" DEFAULT VALUES");
    } else {
        sql.push_str(" (");
        for (idx, col) in columns.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            quote_identifier(&mut sql, col);
        }
        sql.push_str(") VALUES ");
        let mut row_pattern = String::with_capacity(2 + columns.len() * 4);
        row_pattern.push('(');
        for idx in 0..columns.len() {
            if idx > 0 {
                row_pattern.push_str(", ");
            }
            row_pattern.push_str("%s");
        }
        row_pattern.push(')');
        for row_idx in 0..row_count {
            if row_idx > 0 {
                sql.push_str(", ");
            }
            sql.push_str(&row_pattern);
        }
    }
    push_on_conflict_suffix(&mut sql, conflict_mode, unique_cols, update_cols);
    if let Some(ret_col) = returning_col {
        sql.push_str(" RETURNING ");
        push_qual_col(&mut sql, table, ret_col);
    }
    sql
}

pub fn compile_pg_unnest_upsert_sql(
    table: &str,
    columns: &[String],
    pg_types: &[String],
    conflict_mode: &str,
    unique_cols: &[String],
    update_cols: &[String],
    returning_col: Option<&str>,
) -> String {
    let mut sql = String::with_capacity(160 + columns.len() * 36);
    sql.push_str("INSERT INTO ");
    quote_identifier(&mut sql, table);
    sql.push_str(" (");
    for (idx, col) in columns.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
    }
    sql.push_str(") SELECT * FROM UNNEST(");
    for (idx, pg_type) in pg_types.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        sql.push_str("%s::");
        sql.push_str(pg_type);
        sql.push_str("[]");
    }
    sql.push(')');
    push_on_conflict_suffix(&mut sql, conflict_mode, unique_cols, update_cols);
    if let Some(ret_col) = returning_col {
        sql.push_str(" RETURNING ");
        push_qual_col(&mut sql, table, ret_col);
    }
    sql
}

pub fn compile_pk_update_sql(table: &str, pk_col: &str, update_cols: &[String]) -> String {
    if update_cols.is_empty() {
        return String::new();
    }
    let mut sql = String::with_capacity(64 + update_cols.len() * 20);
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, table);
    sql.push_str(" SET ");
    for (idx, col) in update_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = %s");
    }
    sql.push_str(" WHERE ");
    push_qual_col(&mut sql, table, pk_col);
    sql.push_str(" = %s");
    sql
}

pub fn compile_multi_pk_update_sql(
    table: &str,
    pk_cols: &[String],
    update_cols: &[String],
    returning_cols: &[String],
) -> String {
    compile_pk_update_with_preserved(table, pk_cols, update_cols, returning_cols, &[], None)
}

fn compile_pk_update_with_preserved(
    table: &str,
    pk_cols: &[String],
    update_cols: &[String],
    returning_cols: &[String],
    preserved_cols: &[String],
    casts: Option<&PgWriteCasts>,
) -> String {
    if (update_cols.is_empty() && preserved_cols.is_empty()) || pk_cols.is_empty() {
        return String::new();
    }
    let mut sql = String::with_capacity(
        64 + update_cols.len() * 20 + pk_cols.len() * 24 + returning_cols.len() * 20,
    );
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, table);
    sql.push_str(" SET ");
    for (idx, col) in update_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = ");
        push_write_placeholder(&mut sql, casts, col);
    }
    for (idx, col) in preserved_cols.iter().enumerate() {
        if idx > 0 || !update_cols.is_empty() {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = ");
        quote_identifier(&mut sql, col);
    }
    sql.push_str(" WHERE ");
    for (idx, pk_col) in pk_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(" AND ");
        }
        push_qual_col(&mut sql, table, pk_col);
        sql.push_str(" = %s");
    }
    if !returning_cols.is_empty() {
        sql.push_str(" RETURNING ");
        for (idx, ret_col) in returning_cols.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            push_qual_col(&mut sql, table, ret_col);
        }
    }
    sql
}

pub fn compile_exact_lookup_sql(
    table: &str,
    select_cols: &[String],
    filter_terms: &[(String, bool)],
    limit: Option<usize>,
    for_update: bool,
) -> String {
    let mut sql = String::with_capacity(96 + select_cols.len() * 20 + filter_terms.len() * 24);
    sql.push_str("SELECT ");
    for (idx, col) in select_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        push_qual_col(&mut sql, table, col);
    }
    sql.push_str(" FROM ");
    quote_identifier(&mut sql, table);
    if !filter_terms.is_empty() {
        sql.push_str(" WHERE ");
        for (idx, (col, is_null)) in filter_terms.iter().enumerate() {
            if idx > 0 {
                sql.push_str(" AND ");
            }
            push_qual_col(&mut sql, table, col);
            if *is_null {
                sql.push_str(" IS NULL");
            } else {
                sql.push_str(" = %s");
            }
        }
    }
    if let Some(lim) = limit {
        sql.push_str(" LIMIT ");
        sql.push_str(&lim.to_string());
    }
    if for_update {
        sql.push_str(" FOR UPDATE");
    }
    sql
}

#[cfg(feature = "python")]
#[inline]
unsafe fn value_matches_type_tag(
    val_ptr: *mut ffi::PyObject,
    tag: u8,
    py_none: *mut ffi::PyObject,
    allow_none: bool,
) -> bool {
    if val_ptr == py_none {
        return allow_none;
    }
    unsafe {
        match tag {
            1 => {
                if ffi::PyLong_CheckExact(val_ptr) == 0 {
                    return false;
                }
                let mut overflow: std::ffi::c_int = 0;
                ffi::PyLong_AsLongLongAndOverflow(val_ptr, &mut overflow);
                overflow == 0
            }
            2 => ffi::PyUnicode_CheckExact(val_ptr) != 0,
            3 => ffi::PyBool_Check(val_ptr) != 0,
            4 => {
                if ffi::PyFloat_CheckExact(val_ptr) != 0 {
                    ffi::PyFloat_AS_DOUBLE(val_ptr).is_finite()
                } else {
                    false
                }
            }
            _ => false,
        }
    }
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (table, pk_col, field_cols, row_count, pg_cast_types=None, extra_pk_cols=None))]
pub fn compile_bulk_update(
    table: &str,
    pk_col: &str,
    field_cols: Vec<String>,
    row_count: usize,
    pg_cast_types: Option<Vec<String>>,
    extra_pk_cols: Option<Vec<String>>,
) -> String {
    bulk_update_sql(
        table,
        pk_col,
        extra_pk_cols.as_deref().unwrap_or_default(),
        &field_cols,
        pg_cast_types.as_deref(),
        row_count,
    )
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (table, columns, row_count, conflict_mode, unique_cols, update_cols, returning_col=None))]
pub fn compile_upsert(
    table: &str,
    columns: Vec<String>,
    row_count: usize,
    conflict_mode: &str,
    unique_cols: Vec<String>,
    update_cols: Vec<String>,
    returning_col: Option<&str>,
) -> String {
    compile_upsert_sql(
        table,
        &columns,
        row_count,
        conflict_mode,
        &unique_cols,
        &update_cols,
        returning_col,
    )
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (table, columns, pg_types, conflict_mode, unique_cols, update_cols, returning_col=None))]
pub fn compile_pg_unnest_upsert(
    table: &str,
    columns: Vec<String>,
    pg_types: Vec<String>,
    conflict_mode: &str,
    unique_cols: Vec<String>,
    update_cols: Vec<String>,
    returning_col: Option<&str>,
) -> String {
    compile_pg_unnest_upsert_sql(
        table,
        &columns,
        &pg_types,
        conflict_mode,
        &unique_cols,
        &update_cols,
        returning_col,
    )
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn compile_pk_update(table: &str, pk_col: &str, update_cols: Vec<String>) -> String {
    compile_pk_update_sql(table, pk_col, &update_cols)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (table, select_cols, filter_terms, limit=None, for_update=false))]
pub fn compile_exact_lookup(
    table: &str,
    select_cols: Vec<String>,
    filter_terms: Vec<(String, bool)>,
    limit: Option<usize>,
    for_update: bool,
) -> String {
    compile_exact_lookup_sql(table, &select_cols, &filter_terms, limit, for_update)
}

#[cfg(feature = "python")]
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn extract_bulk_update_batches<'py>(
    py: Python<'py>,
    objs: &Bound<'py, PyList>,
    pk_attname: &Bound<'py, PyString>,
    pk_type_tag: u8,
    field_attnames: &Bound<'py, PyTuple>,
    field_type_tags: Vec<u8>,
    batch_size: usize,
) -> PyResult<Option<Bound<'py, PyList>>> {
    let row_count = objs.len();
    let field_count = field_attnames.len();
    if field_type_tags.len() != field_count || batch_size == 0 {
        return Ok(None);
    }

    let py_none = py.None();
    let pk_key_ptr = pk_attname.as_ptr();

    unsafe {
        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
        for col_idx in 0..field_count {
            attname_ptrs.push(ffi::PyTuple_GET_ITEM(field_attnames.as_ptr(), col_idx as isize));
        }

        let mut pk_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(row_count);
        let mut field_ptrs: Vec<Vec<*mut ffi::PyObject>> = (0..field_count)
            .map(|_| Vec::with_capacity(row_count))
            .collect();

        for row_idx in 0..row_count {
            let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
            let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
            if obj_dict.is_null() {
                return Err(PyErr::fetch(py));
            }

            let pk_ptr = ffi::PyDict_GetItem(obj_dict, pk_key_ptr);
            if pk_ptr.is_null()
                || !value_matches_type_tag(pk_ptr, pk_type_tag, py_none.as_ptr(), false)
            {
                ffi::Py_DECREF(obj_dict);
                return Ok(None);
            }
            pk_ptrs.push(pk_ptr);

            for col_idx in 0..field_count {
                let val_ptr = ffi::PyDict_GetItem(obj_dict, attname_ptrs[col_idx]);
                if val_ptr.is_null()
                    || !value_matches_type_tag(
                        val_ptr,
                        field_type_tags[col_idx],
                        py_none.as_ptr(),
                        true,
                    )
                {
                    ffi::Py_DECREF(obj_dict);
                    return Ok(None);
                }
                field_ptrs[col_idx].push(val_ptr);
            }
            ffi::Py_DECREF(obj_dict);
        }

        let batches_list = PyList::empty(py);
        let mut start = 0usize;
        while start < row_count {
            let end = (start + batch_size).min(row_count);
            let chunk_len = end - start;
            let total_params = chunk_len * (2 * field_count + 1);
            let out_tuple = ffi::PyTuple_New(total_params as isize);
            if out_tuple.is_null() {
                return Err(PyErr::fetch(py));
            }
            let mut out_idx: isize = 0;
            for col_vals in &field_ptrs {
                for row_idx in start..end {
                    let pk_p = pk_ptrs[row_idx];
                    ffi::Py_INCREF(pk_p);
                    ffi::PyTuple_SET_ITEM(out_tuple, out_idx, pk_p);
                    out_idx += 1;

                    let val_p = col_vals[row_idx];
                    ffi::Py_INCREF(val_p);
                    ffi::PyTuple_SET_ITEM(out_tuple, out_idx, val_p);
                    out_idx += 1;
                }
            }
            for &pk_p in &pk_ptrs[start..end] {
                ffi::Py_INCREF(pk_p);
                ffi::PyTuple_SET_ITEM(out_tuple, out_idx, pk_p);
                out_idx += 1;
            }
            let bound_tuple = Bound::from_owned_ptr(py, out_tuple).cast_into::<PyTuple>()?;
            batches_list.append(bound_tuple)?;
            start = end;
        }

        Ok(Some(batches_list))
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_instance_field_params<'py>(
    py: Python<'py>,
    instance: &Bound<'py, PyAny>,
    attnames: &Bound<'py, PyTuple>,
    type_tags: Vec<u8>,
) -> PyResult<Option<Bound<'py, PyTuple>>> {
    let field_count = attnames.len();
    if type_tags.len() != field_count {
        return Ok(None);
    }
    let py_none = py.None();

    unsafe {
        let obj_dict = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
        if obj_dict.is_null() {
            return Err(PyErr::fetch(py));
        }

        let out_tuple = ffi::PyTuple_New(field_count as isize);
        if out_tuple.is_null() {
            ffi::Py_DECREF(obj_dict);
            return Err(PyErr::fetch(py));
        }

        for idx in 0..field_count {
            let key_ptr = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
            let val_ptr = ffi::PyDict_GetItem(obj_dict, key_ptr);
            if val_ptr.is_null()
                || !value_matches_type_tag(val_ptr, type_tags[idx], py_none.as_ptr(), true)
            {
                ffi::Py_DECREF(obj_dict);
                ffi::Py_DECREF(out_tuple);
                return Ok(None);
            }
            ffi::Py_INCREF(val_ptr);
            ffi::PyTuple_SET_ITEM(out_tuple, idx as isize, val_ptr);
        }

        ffi::Py_DECREF(obj_dict);
        Ok(Some(
            Bound::from_owned_ptr(py, out_tuple).cast_into::<PyTuple>()?,
        ))
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn apply_refresh_row<'py>(
    py: Python<'py>,
    instance: &Bound<'py, PyAny>,
    attnames: &Bound<'py, PyTuple>,
    bool_mask: Vec<bool>,
    row: &Bound<'py, PyTuple>,
    db_alias: &Bound<'py, PyString>,
) -> PyResult<()> {
    let field_count = attnames.len();
    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");

    unsafe {
        let inst_dict = Bound::from_owned_ptr_or_err(
            py,
            ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut()),
        )?;
        for idx in 0..field_count {
            let key_ptr = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), idx as isize);
            let raw_ptr = ffi::PyTuple_GET_ITEM(row.as_ptr(), idx as isize);
            let is_bool = bool_mask.get(idx).copied().unwrap_or(false);
            let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
            ffi::PyDict_SetItem(inst_dict.as_ptr(), key_ptr, val_ptr);
        }
        let state_ptr = ffi::PyDict_GetItem(inst_dict.as_ptr(), key_state.as_ptr());
        if !state_ptr.is_null() {
            let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
            if !state_dict.is_null() {
                ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
                ffi::Py_DECREF(state_dict);
            }
        }
    }

    Ok(())
}

#[cfg(feature = "python")]
pub(crate) fn validate_pg_write_casts(casts: Option<&PgWriteCasts>) -> PyResult<()> {
    if let Some(types) = casts {
        for ty in types.values() {
            if !crate::coverage_ext::is_valid_pg_cast_type(ty) {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "unsupported pg cast type: {ty}"
                )));
            }
        }
    }
    Ok(())
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (table, pk_cols, update_cols, returning_cols=vec![], preserved_cols=vec![], pg_casts=None))]
fn compile_multi_pk_update(
    table: &str,
    pk_cols: Vec<String>,
    update_cols: Vec<String>,
    returning_cols: Vec<String>,
    preserved_cols: Vec<String>,
    pg_casts: Option<PgWriteCasts>,
) -> PyResult<String> {
    validate_pg_write_casts(pg_casts.as_ref())?;
    Ok(compile_pk_update_with_preserved(
        table,
        &pk_cols,
        &update_cols,
        &returning_cols,
        &preserved_cols,
        pg_casts.as_ref(),
    ))
}

#[cfg(feature = "python")]
pub fn register_writes_ext(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(compile_bulk_update, m)?)?;
    m.add_function(wrap_pyfunction!(compile_upsert, m)?)?;
    m.add_function(wrap_pyfunction!(compile_pg_unnest_upsert, m)?)?;
    m.add_function(wrap_pyfunction!(compile_pk_update, m)?)?;
    m.add_function(wrap_pyfunction!(compile_multi_pk_update, m)?)?;
    m.add_function(wrap_pyfunction!(compile_exact_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(extract_bulk_update_batches, m)?)?;
    m.add_function(wrap_pyfunction!(extract_instance_field_params, m)?)?;
    m.add_function(wrap_pyfunction!(apply_refresh_row, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bulk_update_empty_returns_empty_sql() {
        assert_eq!(compile_bulk_update_sql("items", "id", &[], None, 3), "");
        assert_eq!(
            compile_bulk_update_sql("items", "id", &["score".to_string()], None, 0),
            ""
        );
    }

    #[test]
    fn bulk_update_sqlite_and_pg_cast_sql_exact() {
        let cols = vec!["score".to_string(), "name".to_string()];
        let sqlite_sql = compile_bulk_update_sql("items", "id", &cols, None, 2);
        assert_eq!(
            sqlite_sql,
            "UPDATE \"items\" SET \"score\" = CASE \"id\" WHEN %s THEN %s WHEN %s THEN %s END, \
             \"name\" = CASE \"id\" WHEN %s THEN %s WHEN %s THEN %s END WHERE \"id\" IN (%s, %s)"
        );
        assert_eq!(sqlite_sql.matches("%s").count(), 2 * (2 * 2 + 1));

        let pg_types = vec!["integer".to_string(), "varchar(100)".to_string()];
        let pg_sql = compile_bulk_update_sql("items", "id", &cols, Some(&pg_types), 2);
        assert_eq!(
            pg_sql,
            "UPDATE \"items\" SET \"score\" = CAST(CASE \"id\" WHEN %s THEN %s WHEN %s THEN %s END AS integer), \
             \"name\" = CAST(CASE \"id\" WHEN %s THEN %s WHEN %s THEN %s END AS varchar(100)) WHERE \"id\" IN (%s, %s)"
        );
        assert_eq!(pg_sql.matches("%s").count(), 10);
    }

    #[test]
    fn composite_bulk_update_matches_every_key_component() {
        let sql = bulk_update_sql(
            "notes",
            "tenant",
            &["row id".to_string()],
            &["score".to_string()],
            Some(&["integer".to_string()]),
            2,
        );
        assert_eq!(
            sql,
            concat!(
                r#"UPDATE "notes" SET "score" = CAST(CASE "#,
                r#"WHEN ("tenant", "row id") = (%s, %s) THEN %s "#,
                r#"WHEN ("tenant", "row id") = (%s, %s) THEN %s END AS integer) "#,
                r#"WHERE ("tenant", "row id") IN ((%s, %s), (%s, %s))"#,
            )
        );
    }

    #[test]
    fn upsert_ignore_and_update_sql_values_and_unnest() {
        let cols = vec!["code".to_string(), "score".to_string()];
        let unique = vec!["code".to_string()];
        let updates = vec!["score".to_string()];

        let sqlite_ign = compile_upsert_sql("items", &cols, 2, "sqlite_ignore", &[], &[], None);
        assert_eq!(
            sqlite_ign,
            "INSERT OR IGNORE INTO \"items\" (\"code\", \"score\") VALUES (%s, %s), (%s, %s)"
        );

        let ign = compile_upsert_sql("items", &cols, 2, "ignore", &[], &[], None);
        assert_eq!(
            ign,
            "INSERT INTO \"items\" (\"code\", \"score\") VALUES (%s, %s), (%s, %s) ON CONFLICT DO NOTHING"
        );

        let upd = compile_upsert_sql("items", &cols, 2, "update", &unique, &updates, Some("id"));
        assert_eq!(
            upd,
            "INSERT INTO \"items\" (\"code\", \"score\") VALUES (%s, %s), (%s, %s) \
             ON CONFLICT(\"code\") DO UPDATE SET \"score\" = EXCLUDED.\"score\" RETURNING \"items\".\"id\""
        );

        let pg_types = vec!["text".to_string(), "integer".to_string()];
        let unnest_ign =
            compile_pg_unnest_upsert_sql("items", &cols, &pg_types, "ignore", &[], &[], None);
        assert_eq!(
            unnest_ign,
            "INSERT INTO \"items\" (\"code\", \"score\") SELECT * FROM UNNEST(%s::text[], %s::integer[]) ON CONFLICT DO NOTHING"
        );

        let unnest_upd = compile_pg_unnest_upsert_sql(
            "items",
            &cols,
            &pg_types,
            "update",
            &unique,
            &updates,
            Some("id"),
        );
        assert_eq!(
            unnest_upd,
            "INSERT INTO \"items\" (\"code\", \"score\") SELECT * FROM UNNEST(%s::text[], %s::integer[]) \
             ON CONFLICT(\"code\") DO UPDATE SET \"score\" = EXCLUDED.\"score\" RETURNING \"items\".\"id\""
        );
    }

    #[test]
    fn write_casts_follow_columns_across_rows_and_leave_keys_untyped() {
        let cols = ["name".to_owned(), "tags".to_owned(), "period".to_owned()];
        let casts = PgWriteCasts::from([
            ("tags".to_owned(), "varchar(6)[][]".to_owned()),
            ("period".to_owned(), "int4range".to_owned()),
        ]);
        assert_eq!(
            crate::compiler::compile_insert_with_casts(
                "items",
                &cols,
                2,
                Some("id"),
                false,
                Some(&casts)
            ),
            r#"INSERT INTO "items" ("name", "tags", "period") VALUES (%s, %s::varchar(6)[][], %s::int4range), (%s, %s::varchar(6)[][], %s::int4range) RETURNING "items"."id""#
        );
        let keys = ["id".to_owned()];
        assert_eq!(
            compile_pk_update_with_preserved(
                "items",
                &keys,
                &cols[1..],
                &keys,
                &cols[..1],
                Some(&casts)
            ),
            r#"UPDATE "items" SET "tags" = %s::varchar(6)[][], "period" = %s::int4range, "name" = "name" WHERE "items"."id" = %s RETURNING "items"."id""#
        );
    }

    #[test]
    fn pk_update_preserves_columns_without_parameters() {
        let keys = ["id".to_string()];
        let kept = ["start\"day".to_string(), "time".to_string()];
        assert_eq!(
            compile_pk_update_with_preserved("items", &keys, &[], &[], &kept, None),
            "UPDATE \"items\" SET \"start\"\"day\" = \"start\"\"day\", \"time\" = \"time\" WHERE \"items\".\"id\" = %s"
        );
        assert_eq!(
            compile_pk_update_with_preserved(
                "items",
                &keys,
                &["score".to_string()],
                &keys,
                &kept[1..],
                None
            ),
            "UPDATE \"items\" SET \"score\" = %s, \"time\" = \"time\" WHERE \"items\".\"id\" = %s RETURNING \"items\".\"id\""
        );
    }

    #[test]
    fn pk_update_and_exact_lookup_sql() {
        assert_eq!(compile_pk_update_sql("items", "id", &[]), "");
        assert_eq!(
            compile_pk_update_sql(
                "items",
                "id",
                &["name".to_string(), "score".to_string()]
            ),
            "UPDATE \"items\" SET \"name\" = %s, \"score\" = %s WHERE \"items\".\"id\" = %s"
        );

        let sel = compile_exact_lookup_sql(
            "items",
            &["id".to_string(), "name".to_string()],
            &[("code".to_string(), false), ("tag".to_string(), true)],
            Some(21),
            true,
        );
        assert_eq!(
            sel,
            "SELECT \"items\".\"id\", \"items\".\"name\" FROM \"items\" \
             WHERE \"items\".\"code\" = %s AND \"items\".\"tag\" IS NULL LIMIT 21 FOR UPDATE"
        );

        let no_where = compile_exact_lookup_sql("items", &["id".to_string()], &[], Some(2), false);
        assert_eq!(no_where, "SELECT \"items\".\"id\" FROM \"items\" LIMIT 2");
    }

    #[test]
    fn quote_ident_escapes_embedded_quotes() {
        let sql = compile_pk_update_sql("my\"tbl", "pk\"col", &["c\"1".to_string()]);
        assert_eq!(
            sql,
            "UPDATE \"my\"\"tbl\" SET \"c\"\"1\" = %s WHERE \"my\"\"tbl\".\"pk\"\"col\" = %s"
        );
    }

    #[test]
    fn quote_ident_preserves_prequoted_identifiers() {
        let sql = compile_pk_update_sql("\"foo\"", "\"quoted_id\"", &["\"val\"".to_string()]);
        assert_eq!(
            sql,
            "UPDATE \"foo\" SET \"val\" = %s WHERE \"foo\".\"quoted_id\" = %s"
        );
    }
}
