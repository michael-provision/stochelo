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

#[cfg(feature = "python")]
#[pyfunction]
pub fn hydrate_single_model<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    attnames: &Bound<'py, PyTuple>,
    values: &Bound<'py, PyTuple>,
    fields_cache: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyAny>> {
    let field_count = attnames.len();
    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let key_fields_cache = PyString::intern(py, "fields_cache");
    let py_false = false.into_pyobject(py)?.to_owned();

    let instance = model_cls.getattr("__new__")?.call1((model_cls,))?;
    let state = state_cls.getattr("__new__")?.call1((state_cls,))?;

    unsafe {
        let state_dict = ffi::PyObject_GenericGetDict(state.as_ptr(), std::ptr::null_mut());
        if state_dict.is_null() {
            return Err(PyErr::fetch(py));
        }
        ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
        ffi::PyDict_SetItem(state_dict, key_adding.as_ptr(), py_false.as_ptr());
        if let Some(cache) = fields_cache {
            if !cache.is_empty() {
                ffi::PyDict_SetItem(state_dict, key_fields_cache.as_ptr(), cache.as_ptr());
            }
        }
        ffi::Py_DECREF(state_dict);

        let inst_dict = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
        if inst_dict.is_null() {
            return Err(PyErr::fetch(py));
        }
        ffi::PyDict_SetItem(inst_dict, key_state.as_ptr(), state.as_ptr());
        for col_idx in 0..field_count {
            let key_ptr = ffi::PyTuple_GET_ITEM(attnames.as_ptr(), col_idx as isize);
            let val_ptr = ffi::PyTuple_GET_ITEM(values.as_ptr(), col_idx as isize);
            ffi::PyDict_SetItem(inst_dict, key_ptr, val_ptr);
        }
        ffi::Py_DECREF(inst_dict);
    }

    Ok(instance)
}

#[cfg(feature = "python")]
#[inline]
unsafe fn value_matches_type_tag(
    val_ptr: *mut ffi::PyObject,
    tag: u8,
    py_none: *mut ffi::PyObject,
) -> bool {
    if val_ptr == py_none {
        return true;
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
pub fn extract_bulk_insert_params<'py>(
    py: Python<'py>,
    objs: &Bound<'py, PyList>,
    attnames: &Bound<'py, PyTuple>,
    type_tags: Vec<u8>,
    check_empty_fields_cache: bool,
) -> PyResult<Option<Bound<'py, PyTuple>>> {
    let row_count = objs.len();
    let col_count = attnames.len();
    if type_tags.len() != col_count {
        return Ok(None);
    }
    let total = row_count * col_count;
    let key_state = PyString::intern(py, "_state");
    let key_fields_cache = PyString::intern(py, "fields_cache");
    let py_none = py.None();

    unsafe {
        let out_tuple = ffi::PyTuple_New(total as isize);
        if out_tuple.is_null() {
            return Err(PyErr::fetch(py));
        }

        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        for col_idx in 0..col_count {
            attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), col_idx as isize));
        }

        let mut out_idx: isize = 0;
        for row_idx in 0..row_count {
            let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
            let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
            if obj_dict.is_null() {
                ffi::Py_DECREF(out_tuple);
                return Err(PyErr::fetch(py));
            }
            if check_empty_fields_cache {
                let state_ptr = ffi::PyDict_GetItem(obj_dict, key_state.as_ptr());
                if !state_ptr.is_null() {
                    let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
                    if !state_dict.is_null() {
                        let fc_ptr = ffi::PyDict_GetItem(state_dict, key_fields_cache.as_ptr());
                        let has_cached = !fc_ptr.is_null() && ffi::PyDict_Size(fc_ptr) > 0;
                        ffi::Py_DECREF(state_dict);
                        if has_cached {
                            ffi::Py_DECREF(obj_dict);
                            ffi::Py_DECREF(out_tuple);
                            return Ok(None);
                        }
                    }
                }
            }
            for col_idx in 0..col_count {
                let val_ptr = ffi::PyDict_GetItem(obj_dict, attname_ptrs[col_idx]);
                if val_ptr.is_null()
                    || !value_matches_type_tag(val_ptr, type_tags[col_idx], py_none.as_ptr())
                {
                    ffi::Py_DECREF(obj_dict);
                    ffi::Py_DECREF(out_tuple);
                    return Ok(None);
                }
                ffi::Py_INCREF(val_ptr);
                ffi::PyTuple_SET_ITEM(out_tuple, out_idx, val_ptr);
                out_idx += 1;
            }
            ffi::Py_DECREF(obj_dict);
        }

        Ok(Some(
            Bound::from_owned_ptr(py, out_tuple).cast_into::<PyTuple>()?,
        ))
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn extract_bulk_insert_columnar<'py>(
    py: Python<'py>,
    objs: &Bound<'py, PyList>,
    attnames: &Bound<'py, PyTuple>,
    type_tags: Vec<u8>,
    check_empty_fields_cache: bool,
) -> PyResult<Option<Bound<'py, PyTuple>>> {
    let row_count = objs.len();
    let col_count = attnames.len();
    if type_tags.len() != col_count {
        return Ok(None);
    }
    let key_state = PyString::intern(py, "_state");
    let key_fields_cache = PyString::intern(py, "fields_cache");
    let py_none = py.None();

    unsafe {
        let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        for col_idx in 0..col_count {
            attname_ptrs.push(ffi::PyTuple_GET_ITEM(attnames.as_ptr(), col_idx as isize));
        }

        let mut col_lists: Vec<*mut ffi::PyObject> = Vec::with_capacity(col_count);
        for _ in 0..col_count {
            let list_ptr = ffi::PyList_New(row_count as isize);
            if list_ptr.is_null() {
                for ptr in col_lists {
                    ffi::Py_DECREF(ptr);
                }
                return Err(PyErr::fetch(py));
            }
            col_lists.push(list_ptr);
        }

        for row_idx in 0..row_count {
            let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
            let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
            if obj_dict.is_null() {
                for ptr in col_lists {
                    ffi::Py_DECREF(ptr);
                }
                return Err(PyErr::fetch(py));
            }
            if check_empty_fields_cache {
                let state_ptr = ffi::PyDict_GetItem(obj_dict, key_state.as_ptr());
                if !state_ptr.is_null() {
                    let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
                    if !state_dict.is_null() {
                        let fc_ptr = ffi::PyDict_GetItem(state_dict, key_fields_cache.as_ptr());
                        let has_cached = !fc_ptr.is_null() && ffi::PyDict_Size(fc_ptr) > 0;
                        ffi::Py_DECREF(state_dict);
                        if has_cached {
                            ffi::Py_DECREF(obj_dict);
                            for ptr in col_lists {
                                ffi::Py_DECREF(ptr);
                            }
                            return Ok(None);
                        }
                    }
                }
            }
            for col_idx in 0..col_count {
                let val_ptr = ffi::PyDict_GetItem(obj_dict, attname_ptrs[col_idx]);
                if val_ptr.is_null()
                    || !value_matches_type_tag(val_ptr, type_tags[col_idx], py_none.as_ptr())
                {
                    ffi::Py_DECREF(obj_dict);
                    for ptr in col_lists {
                        ffi::Py_DECREF(ptr);
                    }
                    return Ok(None);
                }
                ffi::Py_INCREF(val_ptr);
                ffi::PyList_SET_ITEM(col_lists[col_idx], row_idx as isize, val_ptr);
            }
            ffi::Py_DECREF(obj_dict);
        }

        let out_tuple = ffi::PyTuple_New(col_count as isize);
        if out_tuple.is_null() {
            for ptr in col_lists {
                ffi::Py_DECREF(ptr);
            }
            return Err(PyErr::fetch(py));
        }
        for (col_idx, list_ptr) in col_lists.into_iter().enumerate() {
            ffi::PyTuple_SET_ITEM(out_tuple, col_idx as isize, list_ptr);
        }

        Ok(Some(
            Bound::from_owned_ptr(py, out_tuple).cast_into::<PyTuple>()?,
        ))
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn finalize_bulk_insert_objs<'py>(
    py: Python<'py>,
    objs: &Bound<'py, PyList>,
    pk_attname: &Bound<'py, PyString>,
    db_alias: &Bound<'py, PyString>,
    returned_rows: Option<&Bound<'py, PyList>>,
) -> PyResult<()> {
    let row_count = objs.len();
    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let py_false = false.into_pyobject(py)?.to_owned();

    unsafe {
        for row_idx in 0..row_count {
            let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
            let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
            if obj_dict.is_null() {
                return Err(PyErr::fetch(py));
            }

            if let Some(rows) = returned_rows {
                if row_idx < rows.len() {
                    let ret_row_ptr = ffi::PyList_GET_ITEM(rows.as_ptr(), row_idx as isize);
                    let pk_ptr = ffi::PyTuple_GET_ITEM(ret_row_ptr, 0);
                    ffi::PyDict_SetItem(obj_dict, pk_attname.as_ptr(), pk_ptr);
                }
            }

            let state_ptr = ffi::PyDict_GetItem(obj_dict, key_state.as_ptr());
            if !state_ptr.is_null() {
                let state_dict = ffi::PyObject_GenericGetDict(state_ptr, std::ptr::null_mut());
                if !state_dict.is_null() {
                    ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
                    ffi::PyDict_SetItem(state_dict, key_adding.as_ptr(), py_false.as_ptr());
                    ffi::Py_DECREF(state_dict);
                }
            }
            ffi::Py_DECREF(obj_dict);
        }
    }

    Ok(())
}
