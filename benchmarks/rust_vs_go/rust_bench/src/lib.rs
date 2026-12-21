use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyString, PyTuple};

fn quote_identifier(out: &mut String, identifier: &str) {
    out.push('"');
    for ch in identifier.chars() {
        if ch == '"' {
            out.push('"');
        }
        out.push(ch);
    }
    out.push('"');
}

#[pyfunction]
fn compile_select<'py>(
    py: Python<'py>,
    table: &str,
    columns: Vec<String>,
    filters: Vec<(String, String, Py<PyAny>, bool, bool)>,
    order_by: Vec<(String, bool)>,
    limit: Option<i64>,
    offset: Option<i64>,
    placeholder: &str,
) -> PyResult<(String, Bound<'py, PyTuple>)> {
    let mut sql = String::with_capacity(256);
    let mut params: Vec<Py<PyAny>> = Vec::with_capacity(filters.len());

    sql.push_str("SELECT ");
    for (index, column) in columns.iter().enumerate() {
        if index > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, table);
        sql.push('.');
        quote_identifier(&mut sql, column);
    }
    sql.push_str(" FROM ");
    quote_identifier(&mut sql, table);

    if !filters.is_empty() {
        sql.push_str(" WHERE ");
        for (index, (column, op, value, negated, nullable)) in filters.into_iter().enumerate() {
            if index > 0 {
                sql.push_str(" AND ");
            }
            if negated {
                sql.push_str("NOT (");
            }
            quote_identifier(&mut sql, table);
            sql.push('.');
            quote_identifier(&mut sql, &column);
            match op.as_str() {
                "exact" => {
                    sql.push_str(" = ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
                "gte" => {
                    sql.push_str(" >= ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
                "gt" => {
                    sql.push_str(" > ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
                "lte" => {
                    sql.push_str(" <= ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
                "lt" => {
                    sql.push_str(" < ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
                _ => {
                    sql.push_str(" = ");
                    sql.push_str(placeholder);
                    params.push(value);
                }
            }
            if negated {
                if nullable {
                    sql.push_str(" AND ");
                    quote_identifier(&mut sql, table);
                    sql.push('.');
                    quote_identifier(&mut sql, &column);
                    sql.push_str(" IS NOT NULL");
                }
                sql.push(')');
            }
        }
    }

    if !order_by.is_empty() {
        sql.push_str(" ORDER BY ");
        for (index, (column, descending)) in order_by.iter().enumerate() {
            if index > 0 {
                sql.push_str(", ");
            }
            quote_identifier(&mut sql, table);
            sql.push('.');
            quote_identifier(&mut sql, column);
            sql.push_str(if *descending { " DESC" } else { " ASC" });
        }
    }

    if let Some(lim) = limit {
        sql.push_str(" LIMIT ");
        sql.push_str(&lim.to_string());
    }
    if let Some(off) = offset {
        if off > 0 {
            if limit.is_none() {
                sql.push_str(" LIMIT -1");
            }
            sql.push_str(" OFFSET ");
            sql.push_str(&off.to_string());
        }
    }

    let params_tuple = PyTuple::new(py, params)?;
    Ok((sql, params_tuple))
}

#[pyfunction]
fn hydrate_models<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    attnames: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let field_count = attnames.len();
    let result = PyList::empty(py);

    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let py_false = false.into_pyobject(py)?.to_owned();

    let model_new = model_cls.getattr("__new__")?;
    let state_new = state_cls.getattr("__new__")?;

    let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
    for idx in 0..field_count {
        attname_ptrs.push(attnames.get_item(idx)?.as_ptr());
    }

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;

        let instance = model_new.call1((model_cls,))?;
        let state = state_new.call1((state_cls,))?;

        unsafe {
            let state_dict = ffi::PyObject_GenericGetDict(state.as_ptr(), std::ptr::null_mut());
            if state_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
            ffi::PyDict_SetItem(state_dict, key_adding.as_ptr(), py_false.as_ptr());
            ffi::Py_DECREF(state_dict);

            let inst_dict = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
            if inst_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            ffi::PyDict_SetItem(inst_dict, key_state.as_ptr(), state.as_ptr());
            for col_idx in 0..field_count {
                let val_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                ffi::PyDict_SetItem(inst_dict, attname_ptrs[col_idx], val_ptr);
            }
            ffi::Py_DECREF(inst_dict);
        }

        result.append(instance)?;
    }

    Ok(result)
}

#[pyfunction]
fn ping() -> i64 {
    42
}

#[pymodule]
fn rust_bench(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(compile_select, m)?)?;
    m.add_function(wrap_pyfunction!(hydrate_models, m)?)?;
    m.add_function(wrap_pyfunction!(ping, m)?)?;
    Ok(())
}
