#[cfg(feature = "python")]
use pyo3::ffi;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

#[cfg(feature = "python")]
#[inline]
unsafe fn maybe_convert_bool_ptr(
    val_ptr: *mut ffi::PyObject,
    is_bool_col: bool,
    py_true: *mut ffi::PyObject,
    py_false: *mut ffi::PyObject,
    py_none: *mut ffi::PyObject,
) -> *mut ffi::PyObject {
    if !is_bool_col || val_ptr == py_none {
        return val_ptr;
    }
    let truth = unsafe { ffi::PyObject_IsTrue(val_ptr) };
    if truth > 0 {
        py_true
    } else if truth == 0 {
        py_false
    } else {
        val_ptr
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn hydrate_models<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    attnames: &Bound<'py, PyTuple>,
    bool_mask: Vec<bool>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let field_count = attnames.len();
    let result = PyList::empty(py);

    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let py_true = true.into_pyobject(py)?.to_owned();
    let py_false = false.into_pyobject(py)?.to_owned();
    let py_none = py.None();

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
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(
                    raw_ptr,
                    is_bool,
                    py_true.as_ptr(),
                    py_false.as_ptr(),
                    py_none.as_ptr(),
                );
                ffi::PyDict_SetItem(inst_dict, attname_ptrs[col_idx], val_ptr);
            }
            ffi::Py_DECREF(inst_dict);
        }

        result.append(instance)?;
    }

    Ok(result)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn hydrate_values<'py>(
    py: Python<'py>,
    field_names: &Bound<'py, PyTuple>,
    bool_mask: Vec<bool>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let field_count = field_names.len();
    let result = PyList::empty(py);
    let py_true = true.into_pyobject(py)?.to_owned();
    let py_false = false.into_pyobject(py)?.to_owned();
    let py_none = py.None();

    let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
    for idx in 0..field_count {
        key_ptrs.push(field_names.get_item(idx)?.as_ptr());
    }

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        let row_dict = PyDict::new(py);
        unsafe {
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(
                    raw_ptr,
                    is_bool,
                    py_true.as_ptr(),
                    py_false.as_ptr(),
                    py_none.as_ptr(),
                );
                ffi::PyDict_SetItem(row_dict.as_ptr(), key_ptrs[col_idx], val_ptr);
            }
        }
        result.append(row_dict)?;
    }

    Ok(result)
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn hydrate_values_list<'py>(
    py: Python<'py>,
    bool_mask: Vec<bool>,
    flat: bool,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let result = PyList::empty(py);
    let py_true = true.into_pyobject(py)?.to_owned();
    let py_false = false.into_pyobject(py)?.to_owned();
    let py_none = py.None();

    if flat {
        let is_bool = bool_mask.first().copied().unwrap_or(false);
        for row_idx in 0..row_count {
            let row = rows.get_item(row_idx)?;
            let row_tuple = row.cast::<PyTuple>()?;
            unsafe {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), 0);
                let val_ptr = maybe_convert_bool_ptr(
                    raw_ptr,
                    is_bool,
                    py_true.as_ptr(),
                    py_false.as_ptr(),
                    py_none.as_ptr(),
                );
                ffi::PyList_Append(result.as_ptr(), val_ptr);
            }
        }
        return Ok(result);
    }

    let has_bool = bool_mask.iter().any(|b| *b);
    if !has_bool {
        for row_idx in 0..row_count {
            result.append(rows.get_item(row_idx)?)?;
        }
        return Ok(result);
    }

    let field_count = bool_mask.len();
    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        unsafe {
            let out_tuple = ffi::PyTuple_New(field_count as isize);
            if out_tuple.is_null() {
                return Err(PyErr::fetch(py));
            }
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask[col_idx];
                let val_ptr = maybe_convert_bool_ptr(
                    raw_ptr,
                    is_bool,
                    py_true.as_ptr(),
                    py_false.as_ptr(),
                    py_none.as_ptr(),
                );
                ffi::Py_INCREF(val_ptr);
                ffi::PyTuple_SET_ITEM(out_tuple, col_idx as isize, val_ptr);
            }
            ffi::PyList_Append(result.as_ptr(), out_tuple);
            ffi::Py_DECREF(out_tuple);
        }
    }

    Ok(result)
}
