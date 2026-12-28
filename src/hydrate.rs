#[cfg(feature = "python")]
use pyo3::ffi;
#[cfg(feature = "python")]
use pyo3::prelude::*;
#[cfg(feature = "python")]
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

#[cfg(feature = "python")]
#[inline]
pub(crate) unsafe fn maybe_convert_bool_ptr(
    py: Python<'_>,
    val_ptr: *mut ffi::PyObject,
    is_bool_col: bool,
) -> PyResult<*mut ffi::PyObject> {
    if !is_bool_col {
        return Ok(val_ptr);
    }
    let value = unsafe { pyo3::Borrowed::from_ptr(py, val_ptr) };
    if value.is_none() || value.is_instance_of::<pyo3::types::PyBool>() {
        return Ok(val_ptr);
    }
    if 1i32.into_pyobject(py)?.as_any().eq(value)?
        || 0i32.into_pyobject(py)?.as_any().eq(value)?
    {
        Ok(value.is_truthy()?.into_pyobject(py)?.as_ptr())
    } else {
        Ok(val_ptr)
    }
}

#[cfg(feature = "python")]
#[inline]
fn ensure_row_width(row: &Bound<'_, PyTuple>, required: usize) -> PyResult<()> {
    let actual = row.len();
    if actual < required {
        return Err(pyo3::exceptions::PyIndexError::new_err(format!(
            "Expected at least {required} columns in the result row, got {actual}."
        )));
    }
    Ok(())
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn rows_match_coercions<'py>(
    py: Python<'py>,
    rows: &Bound<'py, PyList>,
    coercions: &Bound<'py, PyList>,
) -> PyResult<bool> {
    use pyo3::types::{PyBool, PyFloat, PyInt};

    let mut checks = Vec::with_capacity(coercions.len());
    for entry in coercions {
        let Ok((index, kind)) = entry.extract::<(usize, Bound<'_, PyAny>)>() else {
            return Ok(false);
        };
        let Ok(kind) = kind.cast_exact::<PyString>() else {
            return Ok(false);
        };
        let kind = kind.to_str()?;
        let target = match kind {
            "int" | "sum_int" | "count" => py.get_type::<PyInt>(),
            "float" | "sum_float" | "avg_float" => py.get_type::<PyFloat>(),
            "bool" => py.get_type::<PyBool>(),
            "str" => py.get_type::<PyString>(),
            _ => return Ok(false),
        };
        checks.push((index, target, kind != "count"));
    }
    for row in rows {
        let Ok(row) = row.cast_exact::<PyTuple>() else {
            return Ok(false);
        };
        for (index, target, nullable) in &checks {
            let Ok(value) = row.get_borrowed_item(*index) else {
                return Ok(false);
            };
            if !value.is_exact_instance(target) && !(*nullable && value.is_none()) {
                return Ok(false);
            }
        }
    }
    Ok(true)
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
        ensure_row_width(row_tuple, field_count)?;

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

            let inst_dict = Bound::from_owned_ptr_or_err(
                py,
                ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut()),
            )?;
            ffi::PyDict_SetItem(inst_dict.as_ptr(), key_state.as_ptr(), state.as_ptr());
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                ffi::PyDict_SetItem(inst_dict.as_ptr(), attname_ptrs[col_idx], val_ptr);
            }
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

    let mut key_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
    for idx in 0..field_count {
        key_ptrs.push(field_names.get_item(idx)?.as_ptr());
    }

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        ensure_row_width(row_tuple, field_count)?;
        let row_dict = PyDict::new(py);
        unsafe {
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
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
    let result: Bound<'py, PyList> = unsafe {
        Bound::from_owned_ptr_or_err(py, ffi::PyList_New(row_count as isize))?.cast_into_unchecked()
    };

    if flat {
        let is_bool = bool_mask.first().copied().unwrap_or(false);
        for row_idx in 0..row_count {
            let row = rows.get_item(row_idx)?;
            let row_tuple = row.cast::<PyTuple>()?;
            ensure_row_width(row_tuple, 1)?;
            unsafe {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), 0);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                ffi::Py_INCREF(val_ptr);
                ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, val_ptr);
            }
        }
        return Ok(result);
    }

    let has_bool = bool_mask.iter().any(|b| *b);
    let field_count = bool_mask.len();
    if !has_bool {
        for row_idx in 0..row_count {
            let row = rows.get_item(row_idx)?;
            let row_tuple = row.cast::<PyTuple>()?;
            ensure_row_width(row_tuple, field_count)?;
            if row_tuple.len() == field_count {
                unsafe {
                    ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, row.into_ptr());
                }
            } else {
                unsafe {
                    let out_tuple =
                        ffi::PyTuple_GetSlice(row_tuple.as_ptr(), 0, field_count as isize);
                    if out_tuple.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, out_tuple);
                }
            }
        }
        return Ok(result);
    }
    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        ensure_row_width(row_tuple, field_count)?;
        unsafe {
            let out_tuple = Bound::from_owned_ptr_or_err(py, ffi::PyTuple_New(field_count as isize))?;
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask[col_idx];
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                ffi::Py_INCREF(val_ptr);
                ffi::PyTuple_SET_ITEM(out_tuple.as_ptr(), col_idx as isize, val_ptr);
            }
            ffi::PyList_SET_ITEM(result.as_ptr(), row_idx as isize, out_tuple.into_ptr());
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
    ensure_row_width(values, field_count)?;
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
            let returned_pk = match returned_rows {
                Some(rows) if row_idx < rows.len() => {
                    Some(rows.get_item(row_idx)?.cast::<PyTuple>()?.get_item(0)?)
                }
                _ => None,
            };
            let obj_ptr = ffi::PyList_GET_ITEM(objs.as_ptr(), row_idx as isize);
            let obj_dict = ffi::PyObject_GenericGetDict(obj_ptr, std::ptr::null_mut());
            if obj_dict.is_null() {
                return Err(PyErr::fetch(py));
            }

            if let Some(pk) = returned_pk {
                ffi::PyDict_SetItem(obj_dict, pk_attname.as_ptr(), pk.as_ptr());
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

#[cfg(feature = "python")]
struct RelationHydrateSpec<'py> {
    fk_name_ptr: *mut ffi::PyObject,
    model_cls: Bound<'py, PyAny>,
    model_new: Bound<'py, PyAny>,
    attname_ptrs: Vec<*mut ffi::PyObject>,
    bool_mask: Vec<bool>,
    col_start: usize,
    pk_col_offset: usize,
    reverse_cache_name_ptr: Option<*mut ffi::PyObject>,
    parent_rel_idx: Option<usize>,
}

#[cfg(feature = "python")]
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn hydrate_models_with_relations<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    base_attnames: &Bound<'py, PyTuple>,
    base_bool_mask: Vec<bool>,
    relations: &Bound<'py, PyList>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let base_count = base_attnames.len();
    let mut required = base_count;
    let result = PyList::empty(py);

    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let key_fields_cache = PyString::intern(py, "fields_cache");
    let py_false = false.into_pyobject(py)?.to_owned();
    let py_none = py.None();

    let base_new = model_cls.getattr("__new__")?;
    let state_new = state_cls.getattr("__new__")?;

    let mut base_attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(base_count);
    for idx in 0..base_count {
        base_attname_ptrs.push(base_attnames.get_item(idx)?.as_ptr());
    }

    let mut rel_specs: Vec<RelationHydrateSpec<'py>> = Vec::with_capacity(relations.len());
    for rel_item in relations.iter() {
        let tup = rel_item.cast::<PyTuple>()?;
        let fk_name_obj = tup.get_item(0)?;
        let rel_cls = tup.get_item(1)?;
        let rel_attnames_obj = tup.get_item(2)?;
        let rel_attnames = rel_attnames_obj.cast::<PyTuple>()?;
        let rel_bool_mask: Vec<bool> = tup.get_item(3)?.extract()?;
        let col_start: usize = tup.get_item(4)?.extract()?;
        let pk_col_offset: usize = tup.get_item(5)?.extract()?;
        required = required
            .max(col_start.saturating_add(rel_attnames.len()))
            .max(pk_col_offset.saturating_add(1));
        let rev_name_obj = tup.get_item(6)?;
        let reverse_cache_name_ptr = if rev_name_obj.is_none() {
            None
        } else {
            Some(rev_name_obj.as_ptr())
        };
        let parent_rel_idx: Option<usize> = if tup.len() >= 8 {
            tup.get_item(7)?.extract()?
        } else {
            None
        };

        let rel_new = rel_cls.getattr("__new__")?;
        let mut attname_ptrs = Vec::with_capacity(rel_attnames.len());
        for idx in 0..rel_attnames.len() {
            attname_ptrs.push(rel_attnames.get_item(idx)?.as_ptr());
        }
        rel_specs.push(RelationHydrateSpec {
            fk_name_ptr: fk_name_obj.as_ptr(),
            model_cls: rel_cls,
            model_new: rel_new,
            attname_ptrs,
            bool_mask: rel_bool_mask,
            col_start,
            pk_col_offset,
            reverse_cache_name_ptr,
            parent_rel_idx,
        });
    }

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        ensure_row_width(row_tuple, required)?;

        let base_inst = base_new.call1((model_cls,))?;
        let base_state = state_new.call1((state_cls,))?;
        let base_fields_cache = PyDict::new(py);

        unsafe {
            let state_dict = ffi::PyObject_GenericGetDict(base_state.as_ptr(), std::ptr::null_mut());
            if state_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
            ffi::PyDict_SetItem(state_dict, key_adding.as_ptr(), py_false.as_ptr());
            ffi::PyDict_SetItem(state_dict, key_fields_cache.as_ptr(), base_fields_cache.as_ptr());
            ffi::Py_DECREF(state_dict);

            let inst_dict = Bound::from_owned_ptr_or_err(
                py,
                ffi::PyObject_GenericGetDict(base_inst.as_ptr(), std::ptr::null_mut()),
            )?;
            ffi::PyDict_SetItem(inst_dict.as_ptr(), key_state.as_ptr(), base_state.as_ptr());
            for col_idx in 0..base_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = base_bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                ffi::PyDict_SetItem(inst_dict.as_ptr(), base_attname_ptrs[col_idx], val_ptr);
            }
        }

        let mut hydrated_rels: Vec<Option<(Bound<'py, PyAny>, Bound<'py, PyDict>)>> =
            Vec::with_capacity(rel_specs.len());

        for rel in &rel_specs {
            let (parent_inst_ptr, parent_cache_ptr) = match rel.parent_rel_idx {
                None => (base_inst.as_ptr(), base_fields_cache.as_ptr()),
                Some(p_idx) => match &hydrated_rels[p_idx] {
                    Some((p_inst, p_cache)) => (p_inst.as_ptr(), p_cache.as_ptr()),
                    None => {
                        hydrated_rels.push(None);
                        continue;
                    }
                },
            };

            let pk_ptr = unsafe {
                ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), rel.pk_col_offset as isize)
            };
            if pk_ptr == py_none.as_ptr() {
                unsafe {
                    ffi::PyDict_SetItem(parent_cache_ptr, rel.fk_name_ptr, py_none.as_ptr());
                }
                hydrated_rels.push(None);
                continue;
            }

            let rel_inst = rel.model_new.call1((&rel.model_cls,))?;
            let rel_state = state_new.call1((state_cls,))?;
            let rel_fields_cache = PyDict::new(py);
            unsafe {
                let r_state_dict =
                    ffi::PyObject_GenericGetDict(rel_state.as_ptr(), std::ptr::null_mut());
                if r_state_dict.is_null() {
                    return Err(PyErr::fetch(py));
                }
                ffi::PyDict_SetItem(r_state_dict, key_db.as_ptr(), db_alias.as_ptr());
                ffi::PyDict_SetItem(r_state_dict, key_adding.as_ptr(), py_false.as_ptr());
                if let Some(rev_ptr) = rel.reverse_cache_name_ptr {
                    ffi::PyDict_SetItem(rel_fields_cache.as_ptr(), rev_ptr, parent_inst_ptr);
                }
                ffi::PyDict_SetItem(
                    r_state_dict,
                    key_fields_cache.as_ptr(),
                    rel_fields_cache.as_ptr(),
                );
                ffi::Py_DECREF(r_state_dict);

                let r_inst_dict = Bound::from_owned_ptr_or_err(
                    py,
                    ffi::PyObject_GenericGetDict(rel_inst.as_ptr(), std::ptr::null_mut()),
                )?;
                ffi::PyDict_SetItem(r_inst_dict.as_ptr(), key_state.as_ptr(), rel_state.as_ptr());
                for (local_idx, &att_ptr) in rel.attname_ptrs.iter().enumerate() {
                    let raw_ptr = ffi::PyTuple_GET_ITEM(
                        row_tuple.as_ptr(),
                        (rel.col_start + local_idx) as isize,
                    );
                    let is_bool = rel.bool_mask.get(local_idx).copied().unwrap_or(false);
                    let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                    ffi::PyDict_SetItem(r_inst_dict.as_ptr(), att_ptr, val_ptr);
                }

                ffi::PyDict_SetItem(parent_cache_ptr, rel.fk_name_ptr, rel_inst.as_ptr());
            }
            hydrated_rels.push(Some((rel_inst, rel_fields_cache)));
        }

        result.append(base_inst)?;
    }

    Ok(result)
}

#[cfg(feature = "python")]
#[pyfunction]
#[pyo3(signature = (model_cls, state_cls, db_alias, attnames, bool_mask, key_col_idx, back_link_name, parent_by_key, rows))]
#[allow(clippy::too_many_arguments)]
pub fn hydrate_and_group_by_key<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    attnames: &Bound<'py, PyTuple>,
    bool_mask: Vec<bool>,
    key_col_idx: usize,
    back_link_name: Option<&Bound<'py, PyString>>,
    parent_by_key: Option<&Bound<'py, PyDict>>,
    rows: &Bound<'py, PyList>,
) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyDict>)> {
    let row_count = rows.len();
    let field_count = attnames.len();
    let required = field_count.max(key_col_idx.saturating_add(1));
    let all_objects = PyList::empty(py);
    let grouped = PyDict::new(py);

    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
    let key_fields_cache = PyString::intern(py, "fields_cache");
    let py_false = false.into_pyobject(py)?.to_owned();

    let model_new = model_cls.getattr("__new__")?;
    let state_new = state_cls.getattr("__new__")?;

    let mut attname_ptrs: Vec<*mut ffi::PyObject> = Vec::with_capacity(field_count);
    for idx in 0..field_count {
        attname_ptrs.push(attnames.get_item(idx)?.as_ptr());
    }

    let back_link_ptr = back_link_name.map(|s| s.as_ptr());
    let parent_map_ptr = parent_by_key.map(|d| d.as_ptr());

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        ensure_row_width(row_tuple, required)?;

        let instance = model_new.call1((model_cls,))?;
        let state = state_new.call1((state_cls,))?;

        unsafe {
            let group_key_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), key_col_idx as isize);

            let state_dict = ffi::PyObject_GenericGetDict(state.as_ptr(), std::ptr::null_mut());
            if state_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            ffi::PyDict_SetItem(state_dict, key_db.as_ptr(), db_alias.as_ptr());
            ffi::PyDict_SetItem(state_dict, key_adding.as_ptr(), py_false.as_ptr());

            if let (Some(bl_ptr), Some(pm_ptr)) = (back_link_ptr, parent_map_ptr) {
                let parent_ptr = ffi::PyDict_GetItem(pm_ptr, group_key_ptr);
                if !parent_ptr.is_null() {
                    let fc = PyDict::new(py);
                    ffi::PyDict_SetItem(fc.as_ptr(), bl_ptr, parent_ptr);
                    ffi::PyDict_SetItem(state_dict, key_fields_cache.as_ptr(), fc.as_ptr());
                }
            }
            ffi::Py_DECREF(state_dict);

            let inst_dict = Bound::from_owned_ptr_or_err(
                py,
                ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut()),
            )?;
            ffi::PyDict_SetItem(inst_dict.as_ptr(), key_state.as_ptr(), state.as_ptr());
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                ffi::PyDict_SetItem(inst_dict.as_ptr(), attname_ptrs[col_idx], val_ptr);
            }

            let bucket_ptr = ffi::PyDict_GetItem(grouped.as_ptr(), group_key_ptr);
            if bucket_ptr.is_null() {
                let bucket = PyList::empty(py);
                ffi::PyList_Append(bucket.as_ptr(), instance.as_ptr());
                ffi::PyDict_SetItem(grouped.as_ptr(), group_key_ptr, bucket.as_ptr());
            } else {
                ffi::PyList_Append(bucket_ptr, instance.as_ptr());
            }
        }

        all_objects.append(instance)?;
    }

    Ok((all_objects, grouped))
}

#[cfg(feature = "python")]
#[pyfunction]
pub fn hydrate_named_values_list<'py>(
    py: Python<'py>,
    tuple_cls: &Bound<'py, PyAny>,
    bool_mask: Vec<bool>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let row_count = rows.len();
    let result = PyList::empty(py);
    let tuple_new = py.import("builtins")?.getattr("tuple")?.getattr("__new__")?;
    let has_bool = bool_mask.iter().any(|b| *b);
    let field_count = bool_mask.len();

    for row_idx in 0..row_count {
        let row = rows.get_item(row_idx)?;
        let row_tuple = row.cast::<PyTuple>()?;
        ensure_row_width(row_tuple, field_count)?;
        if !has_bool {
            if row_tuple.len() == field_count {
                let named_row = tuple_new.call1((tuple_cls, &row))?;
                result.append(named_row)?;
            } else {
                let out_tuple = unsafe {
                    let tup_ptr = ffi::PyTuple_New(field_count as isize);
                    if tup_ptr.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    for col_idx in 0..field_count {
                        let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                        ffi::Py_INCREF(raw_ptr);
                        ffi::PyTuple_SET_ITEM(tup_ptr, col_idx as isize, raw_ptr);
                    }
                    Bound::from_owned_ptr(py, tup_ptr)
                };
                let named_row = tuple_new.call1((tuple_cls, out_tuple))?;
                result.append(named_row)?;
            }
            continue;
        }
        let out_tuple = unsafe {
            let tup_ptr = Bound::from_owned_ptr_or_err(py, ffi::PyTuple_New(field_count as isize))?;
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, bool_mask[col_idx])?;
                ffi::Py_INCREF(val_ptr);
                ffi::PyTuple_SET_ITEM(tup_ptr.as_ptr(), col_idx as isize, val_ptr);
            }
            tup_ptr
        };
        let named_row = tuple_new.call1((tuple_cls, out_tuple))?;
        result.append(named_row)?;
    }

    Ok(result)
}

#[cfg(feature = "python")]
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn hydrate_in_bulk<'py>(
    py: Python<'py>,
    model_cls: &Bound<'py, PyAny>,
    state_cls: &Bound<'py, PyAny>,
    db_alias: &Bound<'py, PyString>,
    attnames: &Bound<'py, PyTuple>,
    bool_mask: Vec<bool>,
    key_col_idx: usize,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyDict>> {
    let row_count = rows.len();
    let field_count = attnames.len();
    let result = PyDict::new(py);

    let key_state = PyString::intern(py, "_state");
    let key_db = PyString::intern(py, "db");
    let key_adding = PyString::intern(py, "adding");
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
        ensure_row_width(row_tuple, field_count)?;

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

            let inst_dict = Bound::from_owned_ptr_or_err(
                py,
                ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut()),
            )?;
            ffi::PyDict_SetItem(inst_dict.as_ptr(), key_state.as_ptr(), state.as_ptr());
            let mut key_ptr: *mut ffi::PyObject = py_none.as_ptr();
            for col_idx in 0..field_count {
                let raw_ptr = ffi::PyTuple_GET_ITEM(row_tuple.as_ptr(), col_idx as isize);
                let is_bool = bool_mask.get(col_idx).copied().unwrap_or(false);
                let val_ptr = maybe_convert_bool_ptr(py, raw_ptr, is_bool)?;
                if col_idx == key_col_idx {
                    key_ptr = val_ptr;
                }
                ffi::PyDict_SetItem(inst_dict.as_ptr(), attname_ptrs[col_idx], val_ptr);
            }

            ffi::PyDict_SetItem(result.as_ptr(), key_ptr, instance.as_ptr());
        }
    }

    Ok(result)
}
