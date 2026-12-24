use std::collections::HashMap;

use crate::compiler::compile_insert_sql;
use crate::fast_create::FastFieldKind;
use crate::writes_ext::compile_pk_update_sql;

#[cfg(feature = "python")]
const UPDATE_FIELDS_CACHE_CAP: usize = 256;

/// Resolves an arbitrary collection of field/attname strings into canonical
/// non-PK field indices in model definition order, returning `None` if empty,
/// if any name is unknown, or if the primary key column is referenced.
pub fn resolve_canonical_update_indices(
    names: &[&str],
    field_by_name: &HashMap<String, usize>,
    pk_index: usize,
    total_fields: usize,
) -> Option<Vec<usize>> {
    if names.is_empty() || total_fields == 0 {
        return None;
    }
    if total_fields <= 128 {
        let mut mask: u128 = 0;
        for name in names {
            let &idx = field_by_name.get(*name)?;
            if idx == pk_index {
                return None;
            }
            mask |= 1u128 << idx;
        }
        if mask == 0 {
            return None;
        }
        let mut out = Vec::with_capacity(mask.count_ones() as usize);
        for idx in 0..total_fields {
            if (mask & (1u128 << idx)) != 0 {
                out.push(idx);
            }
        }
        Some(out)
    } else {
        let mut flags = vec![false; total_fields];
        let mut count = 0usize;
        for name in names {
            let &idx = field_by_name.get(*name)?;
            if idx == pk_index {
                return None;
            }
            if !flags[idx] {
                flags[idx] = true;
                count += 1;
            }
        }
        if count == 0 {
            return None;
        }
        let mut out = Vec::with_capacity(count);
        for (idx, flag) in flags.into_iter().enumerate() {
            if flag {
                out.push(idx);
            }
        }
        Some(out)
    }
}

pub fn build_update_sql_for_indices(
    table: &str,
    pk_col: &str,
    columns: &[String],
    indices: &[usize],
) -> String {
    let cols: Vec<String> = indices.iter().map(|&i| columns[i].clone()).collect();
    compile_pk_update_sql(table, pk_col, &cols)
}

pub fn build_insert_sql_for_indices(
    table: &str,
    pk_col: &str,
    columns: &[String],
    indices: &[usize],
    returning_pk: bool,
) -> String {
    let cols: Vec<String> = indices.iter().map(|&i| columns[i].clone()).collect();
    let ret = if returning_pk { Some(pk_col) } else { None };
    compile_insert_sql(table, &cols, 1, ret, false)
}

#[inline]
pub fn auto_now_kind_slot(kind: FastFieldKind) -> Option<u8> {
    match kind {
        FastFieldKind::DateTime => Some(1),
        FastFieldKind::Date => Some(2),
        FastFieldKind::Time => Some(3),
        _ => None,
    }
}

#[cfg(feature = "python")]
pub mod py_fast_save {
    use std::collections::HashMap;
    use std::sync::Mutex;

    use pyo3::ffi;
    use pyo3::gc::PyVisit;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyBytes, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess, PyDict, PyFloat,
        PyFrozenSet, PyList, PySet, PyString, PyTime, PyTimeAccess, PyTuple,
    };
    use pyo3::PyTraverseError;

    use super::{
        build_insert_sql_for_indices, build_update_sql_for_indices, UPDATE_FIELDS_CACHE_CAP,
    };
    use crate::coverage_ext::find_sqlite_compile_error_in_filter;
    use crate::fast_create::{
        compute_sqlite_duration_us, format_sqlite_date, format_sqlite_datetime,
        format_sqlite_time, format_sqlite_uuid_u128, FastFieldKind,
    };
    use crate::ir::{Dialect, SqlParam};
    use crate::plan_cache::compile_simple_update_cached;
    use crate::wire_exec::py_wire::{
        get_cached_decimal_cls, get_cached_json_dumps, get_cached_utc_tz, get_cached_uuid_cls,
    };
    use crate::NativeQueryPlan;

    struct FastSaveFieldEntry {
        attname: Py<PyString>,
        column: String,
        kind: FastFieldKind,
        is_pk: bool,
        auto_now: bool,
        auto_now_add: bool,
        fk_related_model: Option<Py<PyAny>>,
        fk_target_pk_attname: Option<Py<PyString>>,
        fk_target_attname: Option<Py<PyString>>,
        db_prep_field: Option<Py<PyAny>>,
        json_has_custom_encoder: bool,
        pg_update_limit: Option<i64>,
    }

    impl FastSaveFieldEntry {
        fn pg_update_needs_validation(&self, value: &Bound<'_, PyAny>) -> PyResult<bool> {
            let Some(limit) = self.pg_update_limit else {
                return Ok(false);
            };
            if value.is_none() {
                return Ok(false);
            }
            match self.kind {
                FastFieldKind::Int => {
                    let n = value.extract::<i64>()?;
                    Ok(n < -limit - 1 || n > limit)
                }
                FastFieldKind::Str => Ok(value.len()? as i64 > limit),
                FastFieldKind::Decimal => {
                    let exponent = value.call_method0(pyo3::intern!(value.py(), "adjusted"))?;
                    Ok(exponent.extract::<i64>()? >= limit - 1)
                }
                _ => Ok(false),
            }
        }
    }

    struct CachedUpdateSubset {
        sql_py: Py<PyString>,
        indices: Vec<usize>,
    }

    #[pyclass]
    pub struct NativeFastSaveMeta {
        table: String,
        pk_column: String,
        pk_index: usize,
        pk_is_auto: bool,
        fields: Vec<FastSaveFieldEntry>,
        columns: Vec<String>,
        non_pk_indices: Vec<usize>,
        insert_without_pk_indices: Vec<usize>,
        field_by_name_or_attname: HashMap<String, usize>,
        update_kwarg_map: HashMap<String, (usize, bool)>,
        full_update_sql_py: Py<PyString>,
        insert_sql_with_pk_py: Py<PyString>,
        insert_sql_without_pk_py: Py<PyString>,
        has_auto_now_dt: bool,
        has_auto_now_date: bool,
        has_auto_now_time: bool,
        has_auto_now_or_add_dt: bool,
        has_auto_now_or_add_date: bool,
        has_auto_now_or_add_time: bool,
        subset_cache_u128: Mutex<HashMap<u128, CachedUpdateSubset>>,
        subset_cache_vec: Mutex<HashMap<Vec<usize>, CachedUpdateSubset>>,
    }

    #[pymethods]
    impl NativeFastSaveMeta {
        #[new]
        #[allow(clippy::too_many_arguments)]
        fn new(
            py: Python<'_>,
            table: String,
            pk_column: String,
            pk_index: usize,
            pk_is_auto: bool,
            field_specs: &Bound<'_, PyList>,
            kwarg_entries: Vec<(String, usize, bool)>,
        ) -> PyResult<Self> {
            let mut fields = Vec::with_capacity(field_specs.len());
            let mut columns = Vec::with_capacity(field_specs.len());
            let mut non_pk_indices = Vec::with_capacity(field_specs.len().saturating_sub(1));
            let mut insert_without_pk_indices =
                Vec::with_capacity(field_specs.len().saturating_sub(1));
            let mut field_by_name_or_attname = HashMap::with_capacity(field_specs.len() * 2);

            let mut has_auto_now_dt = false;
            let mut has_auto_now_date = false;
            let mut has_auto_now_time = false;
            let mut has_auto_now_or_add_dt = false;
            let mut has_auto_now_or_add_date = false;
            let mut has_auto_now_or_add_time = false;

            for (idx, item) in field_specs.iter().enumerate() {
                let tup = item.cast::<PyTuple>()?;
                let attname_str: String = tup.get_item(0)?.extract()?;
                let field_name_str: String = tup.get_item(1)?.extract()?;
                let column_str: String = tup.get_item(2)?.extract()?;
                let kind_tag: u8 = tup.get_item(3)?.extract()?;
                let is_pk: bool = tup.get_item(4)?.extract()?;
                let auto_now: bool = tup.get_item(5)?.extract()?;
                let auto_now_add: bool = tup.get_item(6)?.extract()?;
                let fk_rel_obj = tup.get_item(7)?;
                let fk_related_model = if fk_rel_obj.is_none() {
                    None
                } else {
                    Some(fk_rel_obj.unbind())
                };
                let fk_tpk_obj = tup.get_item(8)?;
                let fk_target_pk_attname = if fk_tpk_obj.is_none() {
                    None
                } else {
                    let s: String = fk_tpk_obj.extract()?;
                    Some(PyString::intern(py, &s).unbind())
                };
                let fk_tatt_obj = tup.get_item(9)?;
                let fk_target_attname = if fk_tatt_obj.is_none() {
                    None
                } else {
                    let s: String = fk_tatt_obj.extract()?;
                    Some(PyString::intern(py, &s).unbind())
                };
                let prep_item = tup.get_item(10)?;
                let db_prep_field = if prep_item.is_none() {
                    None
                } else {
                    Some(prep_item.unbind())
                };
                let json_has_custom_encoder: bool = tup.get_item(11)?.extract()?;

                let kind = FastFieldKind::from_tag(kind_tag);
                if auto_now {
                    match kind {
                        FastFieldKind::DateTime => has_auto_now_dt = true,
                        FastFieldKind::Date => has_auto_now_date = true,
                        FastFieldKind::Time => has_auto_now_time = true,
                        _ => {}
                    }
                }
                if auto_now || auto_now_add {
                    match kind {
                        FastFieldKind::DateTime => has_auto_now_or_add_dt = true,
                        FastFieldKind::Date => has_auto_now_or_add_date = true,
                        FastFieldKind::Time => has_auto_now_or_add_time = true,
                        _ => {}
                    }
                }

                field_by_name_or_attname.insert(attname_str.clone(), idx);
                field_by_name_or_attname.insert(field_name_str, idx);
                if idx != pk_index {
                    non_pk_indices.push(idx);
                    insert_without_pk_indices.push(idx);
                }
                columns.push(column_str.clone());
                fields.push(FastSaveFieldEntry {
                    attname: PyString::intern(py, &attname_str).unbind(),
                    column: column_str,
                    kind,
                    is_pk,
                    auto_now,
                    auto_now_add,
                    fk_related_model,
                    fk_target_pk_attname,
                    fk_target_attname,
                    db_prep_field,
                    json_has_custom_encoder,
                    pg_update_limit: tup.get_item(12)?.extract()?,
                });
            }

            let mut update_kwarg_map = HashMap::with_capacity(kwarg_entries.len());
            for (k, idx, is_fk_obj) in kwarg_entries {
                update_kwarg_map.insert(k, (idx, is_fk_obj));
            }

            let all_indices: Vec<usize> = (0..fields.len()).collect();
            let full_update_sql =
                build_update_sql_for_indices(&table, &pk_column, &columns, &non_pk_indices);
            let insert_sql_with_pk =
                build_insert_sql_for_indices(&table, &pk_column, &columns, &all_indices, false);
            let insert_sql_without_pk = build_insert_sql_for_indices(
                &table,
                &pk_column,
                &columns,
                &insert_without_pk_indices,
                pk_is_auto,
            );

            let full_update_sql_py = PyString::new(py, &full_update_sql).unbind();
            let insert_sql_with_pk_py = PyString::new(py, &insert_sql_with_pk).unbind();
            let insert_sql_without_pk_py = PyString::new(py, &insert_sql_without_pk).unbind();

            Ok(Self {
                table,
                pk_column,
                pk_index,
                pk_is_auto,
                fields,
                columns,
                non_pk_indices,
                insert_without_pk_indices,
                field_by_name_or_attname,
                update_kwarg_map,
                full_update_sql_py,
                insert_sql_with_pk_py,
                insert_sql_without_pk_py,
                has_auto_now_dt,
                has_auto_now_date,
                has_auto_now_time,
                has_auto_now_or_add_dt,
                has_auto_now_or_add_date,
                has_auto_now_or_add_time,
                subset_cache_u128: Mutex::new(HashMap::new()),
                subset_cache_vec: Mutex::new(HashMap::new()),
            })
        }

        fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
            visit.call(&self.full_update_sql_py)?;
            visit.call(&self.insert_sql_with_pk_py)?;
            visit.call(&self.insert_sql_without_pk_py)?;
            for f in &self.fields {
                visit.call(&f.attname)?;
                if let Some(ref obj) = f.fk_related_model {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.fk_target_pk_attname {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.fk_target_attname {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.db_prep_field {
                    visit.call(obj)?;
                }
            }
            if let Ok(guard) = self.subset_cache_u128.lock() {
                for entry in guard.values() {
                    visit.call(&entry.sql_py)?;
                }
            }
            if let Ok(guard) = self.subset_cache_vec.lock() {
                for entry in guard.values() {
                    visit.call(&entry.sql_py)?;
                }
            }
            Ok(())
        }

        fn __clear__(&mut self) {
            self.fields.clear();
            self.field_by_name_or_attname.clear();
            self.update_kwarg_map.clear();
            if let Ok(mut guard) = self.subset_cache_u128.lock() {
                guard.clear();
            }
            if let Ok(mut guard) = self.subset_cache_vec.lock() {
                guard.clear();
            }
        }

        #[getter]
        fn has_auto_now_dt(&self) -> bool {
            self.has_auto_now_dt
        }

        #[getter]
        fn has_auto_now_date(&self) -> bool {
            self.has_auto_now_date
        }

        #[getter]
        fn has_auto_now_time(&self) -> bool {
            self.has_auto_now_time
        }

        #[getter]
        fn has_auto_now_or_add_dt(&self) -> bool {
            self.has_auto_now_or_add_dt
        }

        #[getter]
        fn has_auto_now_or_add_date(&self) -> bool {
            self.has_auto_now_or_add_date
        }

        #[getter]
        fn has_auto_now_or_add_time(&self) -> bool {
            self.has_auto_now_or_add_time
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (instance, update_fields=None, dialect="sqlite", now_dt=None, now_date=None, now_time=None, use_tz=true, conn=None))]
        fn extract_save_update_params_fast<'py>(
            &self,
            py: Python<'py>,
            instance: &Bound<'py, PyAny>,
            update_fields: Option<&Bound<'py, PyAny>>,
            dialect: &str,
            now_dt: Option<&Bound<'py, PyAny>>,
            now_date: Option<&Bound<'py, PyAny>>,
            now_time: Option<&Bound<'py, PyAny>>,
            use_tz: bool,
            conn: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<Option<(Py<PyString>, Bound<'py, PyTuple>, bool)>> {
            let Some(parsed_dialect) = Dialect::from_vendor(dialect) else {
                return Ok(None);
            };
            let is_sqlite = parsed_dialect == Dialect::Sqlite;
            let py_none_ptr = py.None().as_ptr();

            let inst_dict = unsafe {
                let d = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
                if d.is_null() {
                    let _ = PyErr::take(py);
                    return Ok(None);
                }
                Bound::from_owned_ptr(py, d)
            };
            let dict_ptr = inst_dict.as_ptr();

            let pk_field = &self.fields[self.pk_index];
            let pk_ptr = unsafe { ffi::PyDict_GetItem(dict_ptr, pk_field.attname.as_ptr()) };
            if pk_ptr.is_null() || pk_ptr == py_none_ptr {
                return Ok(None);
            }
            let pk_bound = unsafe { Bound::from_borrowed_ptr(py, pk_ptr) };
            let Some(pk_db_val) =
                prep_save_value(py, pk_field, &pk_bound, is_sqlite, use_tz, conn)?
            else {
                return Ok(None);
            };

            let (sql_py, target_indices_owned): (Py<PyString>, Option<Vec<usize>>) =
                match update_fields {
                    None => {
                        if self.non_pk_indices.is_empty() {
                            return Ok(None);
                        }
                        (self.full_update_sql_py.clone_ref(py), None)
                    }
                    Some(uf_obj) => {
                        let Some((sql_s, idxs)) = self.resolve_update_fields_subset(py, uf_obj)?
                        else {
                            return Ok(None);
                        };
                        (sql_s, Some(idxs))
                    }
                };
            let target_indices: &[usize] = match target_indices_owned.as_deref() {
                Some(v) => v,
                None => &self.non_pk_indices,
            };

            let mut out_db_vals: Vec<Py<PyAny>> = Vec::with_capacity(target_indices.len() + 1);
            let mut auto_stamps: Vec<(usize, Py<PyAny>)> = Vec::new();

            let is_full_update = update_fields.is_none();
            for &idx in target_indices {
                let field = &self.fields[idx];
                if field.auto_now {
                    if is_full_update {
                        let existing_ptr =
                            unsafe { ffi::PyDict_GetItem(dict_ptr, field.attname.as_ptr()) };
                        if existing_ptr.is_null() {
                            return Ok(None);
                        }
                    }
                    let Some(now_obj) = pick_auto_now_obj(field.kind, now_dt, now_date, now_time)
                    else {
                        return Ok(None);
                    };
                    let Some(db_v) =
                        prep_save_value(py, field, now_obj, is_sqlite, use_tz, conn)?
                    else {
                        return Ok(None);
                    };
                    auto_stamps.push((idx, now_obj.clone().unbind()));
                    out_db_vals.push(db_v);
                } else {
                    let v_ptr = unsafe { ffi::PyDict_GetItem(dict_ptr, field.attname.as_ptr()) };
                    if v_ptr.is_null() {
                        return Ok(None);
                    }
                    let val_bound = unsafe { Bound::from_borrowed_ptr(py, v_ptr) };
                    let Some(db_v) =
                        prep_save_value(py, field, &val_bound, is_sqlite, use_tz, conn)?
                    else {
                        return Ok(None);
                    };
                    if !is_sqlite && field.pg_update_needs_validation(db_v.bind(py))? {
                        return Ok(None);
                    }
                    out_db_vals.push(db_v);
                }
            }
            out_db_vals.push(pk_db_val);

            let has_stamped = !auto_stamps.is_empty();
            if has_stamped {
                unsafe {
                    for (idx, stamped_py) in &auto_stamps {
                        if ffi::PyDict_SetItem(
                            dict_ptr,
                            self.fields[*idx].attname.as_ptr(),
                            stamped_py.as_ptr(),
                        ) != 0
                        {
                            return Err(PyErr::fetch(py));
                        }
                    }
                }
            }

            let params_tuple = build_py_tuple(py, out_db_vals)?;
            Ok(Some((sql_py, params_tuple, has_stamped)))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (instance, include_pk, dialect="sqlite", now_dt=None, now_date=None, now_time=None, use_tz=true, conn=None))]
        fn extract_save_insert_params_fast<'py>(
            &self,
            py: Python<'py>,
            instance: &Bound<'py, PyAny>,
            include_pk: bool,
            dialect: &str,
            now_dt: Option<&Bound<'py, PyAny>>,
            now_date: Option<&Bound<'py, PyAny>>,
            now_time: Option<&Bound<'py, PyAny>>,
            use_tz: bool,
            conn: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<Option<(Py<PyString>, Bound<'py, PyTuple>, bool)>> {
            let Some(parsed_dialect) = Dialect::from_vendor(dialect) else {
                return Ok(None);
            };
            let is_sqlite = parsed_dialect == Dialect::Sqlite;

            let inst_dict = unsafe {
                let d = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
                if d.is_null() {
                    let _ = PyErr::take(py);
                    return Ok(None);
                }
                Bound::from_owned_ptr(py, d)
            };
            let dict_ptr = inst_dict.as_ptr();

            let n = self.fields.len();
            let param_count = if include_pk {
                n
            } else {
                self.insert_without_pk_indices.len()
            };
            let mut out_db_vals: Vec<Py<PyAny>> = Vec::with_capacity(param_count);
            let mut auto_stamps: Vec<(usize, Py<PyAny>)> = Vec::new();

            for idx in 0..n {
                if !include_pk && idx == self.pk_index {
                    continue;
                }
                let field = &self.fields[idx];
                if field.auto_now || field.auto_now_add {
                    let Some(now_obj) = pick_auto_now_obj(field.kind, now_dt, now_date, now_time)
                    else {
                        return Ok(None);
                    };
                    let Some(db_v) =
                        prep_save_value(py, field, now_obj, is_sqlite, use_tz, conn)?
                    else {
                        return Ok(None);
                    };
                    auto_stamps.push((idx, now_obj.clone().unbind()));
                    out_db_vals.push(db_v);
                } else {
                    let v_ptr = unsafe { ffi::PyDict_GetItem(dict_ptr, field.attname.as_ptr()) };
                    if v_ptr.is_null() {
                        return Ok(None);
                    }
                    if field.is_pk && self.pk_is_auto && unsafe { ffi::PyUnicode_Check(v_ptr) != 0 }
                    {
                        return Ok(None);
                    }
                    let val_bound = unsafe { Bound::from_borrowed_ptr(py, v_ptr) };
                    let Some(db_v) =
                        prep_save_value(py, field, &val_bound, is_sqlite, use_tz, conn)?
                    else {
                        return Ok(None);
                    };
                    out_db_vals.push(db_v);
                }
            }

            let has_stamped = !auto_stamps.is_empty();
            if has_stamped {
                unsafe {
                    for (idx, stamped_py) in &auto_stamps {
                        if ffi::PyDict_SetItem(
                            dict_ptr,
                            self.fields[*idx].attname.as_ptr(),
                            stamped_py.as_ptr(),
                        ) != 0
                        {
                            return Err(PyErr::fetch(py));
                        }
                    }
                }
            }

            let sql_py = if include_pk {
                self.insert_sql_with_pk_py.clone_ref(py)
            } else {
                self.insert_sql_without_pk_py.clone_ref(py)
            };
            let params_tuple = build_py_tuple(py, out_db_vals)?;
            Ok(Some((sql_py, params_tuple, has_stamped)))
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (plan, kwargs, dialect="sqlite", now_dt=None, now_date=None, use_tz=true, conn=None))]
        fn prepare_fast_update<'py>(
            &self,
            py: Python<'py>,
            plan: &NativeQueryPlan,
            kwargs: &Bound<'py, PyDict>,
            dialect: &str,
            now_dt: Option<&Bound<'py, PyAny>>,
            now_date: Option<&Bound<'py, PyAny>>,
            use_tz: bool,
            conn: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<Option<(bool, String, Bound<'py, PyTuple>)>> {
            let _ = (now_dt, now_date);
            let Some(parsed_dialect) = Dialect::from_vendor(dialect) else {
                return Ok(None);
            };
            if plan.plan_has_joins() {
                return Ok(None);
            }
            if parsed_dialect == Dialect::Sqlite
                && find_sqlite_compile_error_in_filter(plan.plan_filter()).is_some()
            {
                return Ok(None);
            }
            let kw_len = kwargs.len();
            if kw_len == 0 {
                return Ok(Some((true, String::new(), PyTuple::empty(py))));
            }

            let is_sqlite = parsed_dialect == Dialect::Sqlite;
            let py_none_ptr = py.None().as_ptr();
            let mut set_cols: Vec<&str> = Vec::with_capacity(kw_len);
            let mut set_params: Vec<Py<PyAny>> = Vec::with_capacity(kw_len);
            let mut seen_mask: u128 = 0;
            let mut seen_vec: Vec<usize> = Vec::new();
            let use_mask = self.fields.len() <= 128;

            unsafe {
                let mut pos: ffi::Py_ssize_t = 0;
                let mut k_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                let mut v_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                while ffi::PyDict_Next(kwargs.as_ptr(), &mut pos, &mut k_ptr, &mut v_ptr) != 0 {
                    if ffi::PyUnicode_CheckExact(k_ptr) == 0 {
                        return Ok(None);
                    }
                    let mut k_len: ffi::Py_ssize_t = 0;
                    let utf8_ptr = ffi::PyUnicode_AsUTF8AndSize(k_ptr, &mut k_len);
                    if utf8_ptr.is_null() {
                        let _ = PyErr::take(py);
                        return Ok(None);
                    }
                    let key_str = std::str::from_utf8_unchecked(std::slice::from_raw_parts(
                        utf8_ptr as *const u8,
                        k_len as usize,
                    ));
                    let Some(&(field_idx, is_fk_obj)) = self.update_kwarg_map.get(key_str) else {
                        return Ok(None);
                    };
                    if use_mask {
                        let bit = 1u128 << field_idx;
                        if (seen_mask & bit) != 0 {
                            return Ok(None);
                        }
                        seen_mask |= bit;
                    } else {
                        if seen_vec.contains(&field_idx) {
                            return Ok(None);
                        }
                        seen_vec.push(field_idx);
                    }

                    let field = &self.fields[field_idx];
                    let db_v = if is_fk_obj {
                        if v_ptr == py_none_ptr {
                            py.None()
                        } else {
                            let Some(rel_cls) = field.fk_related_model.as_ref() else {
                                return Ok(None);
                            };
                            let is_inst = ffi::PyObject_IsInstance(v_ptr, rel_cls.as_ptr());
                            if is_inst < 0 {
                                return Err(PyErr::fetch(py));
                            }
                            if is_inst == 0 {
                                return Ok(None);
                            }
                            let (Some(tpk_att), Some(t_att)) = (
                                field.fk_target_pk_attname.as_ref(),
                                field.fk_target_attname.as_ref(),
                            ) else {
                                return Ok(None);
                            };
                            let rel_dict =
                                ffi::PyObject_GenericGetDict(v_ptr, std::ptr::null_mut());
                            if rel_dict.is_null() {
                                let _ = PyErr::take(py);
                                return Ok(None);
                            }
                            let pk_ptr = ffi::PyDict_GetItem(rel_dict, tpk_att.as_ptr());
                            if pk_ptr.is_null() || pk_ptr == py_none_ptr {
                                ffi::Py_DECREF(rel_dict);
                                return Ok(None);
                            }
                            let t_ptr = ffi::PyDict_GetItem(rel_dict, t_att.as_ptr());
                            if t_ptr.is_null() || t_ptr == py_none_ptr {
                                ffi::Py_DECREF(rel_dict);
                                return Ok(None);
                            }
                            ffi::Py_INCREF(t_ptr);
                            ffi::Py_DECREF(rel_dict);
                            let target_bound = Bound::from_owned_ptr(py, t_ptr);
                            let Some(prepped) = prep_save_value(
                                py,
                                field,
                                &target_bound,
                                is_sqlite,
                                use_tz,
                                conn,
                            )?
                            else {
                                return Ok(None);
                            };
                            prepped
                        }
                    } else {
                        let val_bound = Bound::from_borrowed_ptr(py, v_ptr);
                        let Some(prepped) =
                            prep_save_value(py, field, &val_bound, is_sqlite, use_tz, conn)?
                        else {
                            return Ok(None);
                        };
                        prepped
                    };

                    set_cols.push(field.column.as_str());
                    set_params.push(db_v);
                }
            }

            let Some((is_empty, sql, where_params)) = compile_simple_update_cached(
                plan.plan_schema(),
                parsed_dialect,
                &set_cols,
                plan.plan_filter(),
                plan.plan_force_empty(),
            ) else {
                return Ok(None);
            };
            if is_empty {
                return Ok(Some((true, String::new(), PyTuple::empty(py))));
            }

            let total_params = set_params.len() + where_params.len();
            let mut all_params = Vec::with_capacity(total_params);
            all_params.extend(set_params);
            let opaque = plan.opaque_values();
            for wp in &where_params {
                all_params.push(sql_param_to_py_val(py, wp, opaque)?);
            }
            let params_tuple = build_py_tuple(py, all_params)?;
            Ok(Some((false, sql, params_tuple)))
        }
    }

    impl NativeFastSaveMeta {
        fn resolve_update_fields_subset(
            &self,
            py: Python<'_>,
            uf_obj: &Bound<'_, PyAny>,
        ) -> PyResult<Option<(Py<PyString>, Vec<usize>)>> {
            let total = self.fields.len();
            let mut name_ptrs: Vec<*mut ffi::PyObject> = Vec::new();
            let ptr = uf_obj.as_ptr();
            unsafe {
                if ffi::PyList_CheckExact(ptr) != 0 {
                    let len = ffi::PyList_GET_SIZE(ptr);
                    if len == 0 {
                        return Ok(None);
                    }
                    name_ptrs.reserve(len as usize);
                    for i in 0..len {
                        name_ptrs.push(ffi::PyList_GET_ITEM(ptr, i));
                    }
                } else if ffi::PyTuple_CheckExact(ptr) != 0 {
                    let len = ffi::PyTuple_GET_SIZE(ptr);
                    if len == 0 {
                        return Ok(None);
                    }
                    name_ptrs.reserve(len as usize);
                    for i in 0..len {
                        name_ptrs.push(ffi::PyTuple_GET_ITEM(ptr, i));
                    }
                } else if uf_obj.is_instance_of::<PyFrozenSet>() || uf_obj.is_instance_of::<PySet>()
                {
                    let len = ffi::PySet_Size(ptr);
                    if len <= 0 {
                        return Ok(None);
                    }
                    name_ptrs.reserve(len as usize);
                    let iter = ffi::PyObject_GetIter(ptr);
                    if iter.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    loop {
                        let item = ffi::PyIter_Next(iter);
                        if item.is_null() {
                            if PyErr::occurred(py) {
                                ffi::Py_DECREF(iter);
                                return Err(PyErr::fetch(py));
                            }
                            break;
                        }
                        name_ptrs.push(item);
                        ffi::Py_DECREF(item);
                    }
                    ffi::Py_DECREF(iter);
                } else {
                    return Ok(None);
                }
            }

            if total <= 128 {
                let mut mask: u128 = 0;
                unsafe {
                    for &p in &name_ptrs {
                        if ffi::PyUnicode_CheckExact(p) == 0 {
                            return Ok(None);
                        }
                        let mut k_len: ffi::Py_ssize_t = 0;
                        let utf8_ptr = ffi::PyUnicode_AsUTF8AndSize(p, &mut k_len);
                        if utf8_ptr.is_null() {
                            let _ = PyErr::take(py);
                            return Ok(None);
                        }
                        let s = std::str::from_utf8_unchecked(std::slice::from_raw_parts(
                            utf8_ptr as *const u8,
                            k_len as usize,
                        ));
                        let Some(&idx) = self.field_by_name_or_attname.get(s) else {
                            return Ok(None);
                        };
                        if idx == self.pk_index {
                            return Ok(None);
                        }
                        mask |= 1u128 << idx;
                    }
                }
                if mask == 0 {
                    return Ok(None);
                }
                if let Ok(guard) = self.subset_cache_u128.lock()
                    && let Some(cached) = guard.get(&mask)
                {
                    return Ok(Some((cached.sql_py.clone_ref(py), cached.indices.clone())));
                }
                let mut indices = Vec::with_capacity(mask.count_ones() as usize);
                for idx in 0..total {
                    if (mask & (1u128 << idx)) != 0 {
                        indices.push(idx);
                    }
                }
                let sql = build_update_sql_for_indices(
                    &self.table,
                    &self.pk_column,
                    &self.columns,
                    &indices,
                );
                let sql_py = PyString::new(py, &sql).unbind();
                if let Ok(mut guard) = self.subset_cache_u128.lock()
                    && guard.len() < UPDATE_FIELDS_CACHE_CAP
                {
                    guard.insert(
                        mask,
                        CachedUpdateSubset {
                            sql_py: sql_py.clone_ref(py),
                            indices: indices.clone(),
                        },
                    );
                }
                Ok(Some((sql_py, indices)))
            } else {
                let mut flags = vec![false; total];
                let mut count = 0usize;
                unsafe {
                    for &p in &name_ptrs {
                        if ffi::PyUnicode_CheckExact(p) == 0 {
                            return Ok(None);
                        }
                        let mut k_len: ffi::Py_ssize_t = 0;
                        let utf8_ptr = ffi::PyUnicode_AsUTF8AndSize(p, &mut k_len);
                        if utf8_ptr.is_null() {
                            let _ = PyErr::take(py);
                            return Ok(None);
                        }
                        let s = std::str::from_utf8_unchecked(std::slice::from_raw_parts(
                            utf8_ptr as *const u8,
                            k_len as usize,
                        ));
                        let Some(&idx) = self.field_by_name_or_attname.get(s) else {
                            return Ok(None);
                        };
                        if idx == self.pk_index {
                            return Ok(None);
                        }
                        if !flags[idx] {
                            flags[idx] = true;
                            count += 1;
                        }
                    }
                }
                if count == 0 {
                    return Ok(None);
                }
                let mut indices = Vec::with_capacity(count);
                for (idx, flag) in flags.into_iter().enumerate() {
                    if flag {
                        indices.push(idx);
                    }
                }
                if let Ok(guard) = self.subset_cache_vec.lock()
                    && let Some(cached) = guard.get(&indices)
                {
                    return Ok(Some((cached.sql_py.clone_ref(py), cached.indices.clone())));
                }
                let sql = build_update_sql_for_indices(
                    &self.table,
                    &self.pk_column,
                    &self.columns,
                    &indices,
                );
                let sql_py = PyString::new(py, &sql).unbind();
                if let Ok(mut guard) = self.subset_cache_vec.lock()
                    && guard.len() < UPDATE_FIELDS_CACHE_CAP
                {
                    guard.insert(
                        indices.clone(),
                        CachedUpdateSubset {
                            sql_py: sql_py.clone_ref(py),
                            indices: indices.clone(),
                        },
                    );
                }
                Ok(Some((sql_py, indices)))
            }
        }
    }

    #[inline]
    fn pick_auto_now_obj<'a, 'py>(
        kind: FastFieldKind,
        now_dt: Option<&'a Bound<'py, PyAny>>,
        now_date: Option<&'a Bound<'py, PyAny>>,
        now_time: Option<&'a Bound<'py, PyAny>>,
    ) -> Option<&'a Bound<'py, PyAny>> {
        match kind {
            FastFieldKind::DateTime => now_dt,
            FastFieldKind::Date => now_date,
            FastFieldKind::Time => now_time,
            _ => None,
        }
    }

    fn build_py_tuple<'py>(
        py: Python<'py>,
        vals: Vec<Py<PyAny>>,
    ) -> PyResult<Bound<'py, PyTuple>> {
        unsafe {
            let tup_ptr = ffi::PyTuple_New(vals.len() as isize);
            if tup_ptr.is_null() {
                return Err(PyErr::fetch(py));
            }
            for (idx, val) in vals.into_iter().enumerate() {
                ffi::PyTuple_SET_ITEM(tup_ptr, idx as isize, val.into_ptr());
            }
            Ok(Bound::from_owned_ptr(py, tup_ptr).cast_into::<PyTuple>()?)
        }
    }

    fn sql_param_to_py_val<'py>(
        py: Python<'py>,
        param: &SqlParam,
        opaque_values: &[Py<PyAny>],
    ) -> PyResult<Py<PyAny>> {
        match param {
            SqlParam::Null => Ok(py.None()),
            SqlParam::Int(n) => Ok(n.into_pyobject(py)?.into_any().unbind()),
            SqlParam::Float(f) => Ok(f.into_pyobject(py)?.into_any().unbind()),
            SqlParam::Bool(b) => Ok(b.into_pyobject(py)?.to_owned().into_any().unbind()),
            SqlParam::Str(s) => Ok(s.into_pyobject(py)?.into_any().unbind()),
            SqlParam::Bytes(b) => Ok(PyBytes::new(py, b).into_any().unbind()),
            SqlParam::OpaqueIndex(idx) | SqlParam::DecimalDefault { index: idx, .. } => {
                Ok(opaque_values[*idx].clone_ref(py))
            }
        }
    }

    fn is_valid_json_py(obj: &Bound<'_, PyAny>, depth: usize) -> bool {
        if depth > 64 {
            return false;
        }
        let ptr = obj.as_ptr();
        unsafe {
            if obj.is_none()
                || ffi::PyBool_Check(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
            {
                return true;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return ffi::PyFloat_AS_DOUBLE(ptr).is_finite();
            }
            if ffi::PyList_CheckExact(ptr) != 0 {
                let len = ffi::PyList_GET_SIZE(ptr);
                for i in 0..len {
                    let item_ptr = ffi::PyList_GET_ITEM(ptr, i);
                    let item = Bound::from_borrowed_ptr(obj.py(), item_ptr);
                    if !is_valid_json_py(&item, depth + 1) {
                        return false;
                    }
                }
                return true;
            }
            if ffi::PyTuple_CheckExact(ptr) != 0 {
                let len = ffi::PyTuple_GET_SIZE(ptr);
                for i in 0..len {
                    let item_ptr = ffi::PyTuple_GET_ITEM(ptr, i);
                    let item = Bound::from_borrowed_ptr(obj.py(), item_ptr);
                    if !is_valid_json_py(&item, depth + 1) {
                        return false;
                    }
                }
                return true;
            }
            if ffi::PyDict_CheckExact(ptr) != 0 {
                let mut pos: ffi::Py_ssize_t = 0;
                let mut k_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                let mut v_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                while ffi::PyDict_Next(ptr, &mut pos, &mut k_ptr, &mut v_ptr) != 0 {
                    if ffi::PyUnicode_CheckExact(k_ptr) == 0 {
                        return false;
                    }
                    let val = Bound::from_borrowed_ptr(obj.py(), v_ptr);
                    if !is_valid_json_py(&val, depth + 1) {
                        return false;
                    }
                }
                return true;
            }
        }
        false
    }

    fn prep_save_value<'py>(
        py: Python<'py>,
        field: &FastSaveFieldEntry,
        val: &Bound<'py, PyAny>,
        is_sqlite: bool,
        use_tz: bool,
        conn: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<Py<PyAny>>> {
        if val.is_none() {
            return Ok(Some(py.None()));
        }
        let ptr = val.as_ptr();
        match field.kind {
            FastFieldKind::Int => unsafe {
                if ffi::PyLong_CheckExact(ptr) != 0 {
                    let mut overflow: std::ffi::c_int = 0;
                    ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 {
                        return Ok(None);
                    }
                    return Ok(Some(val.clone().unbind()));
                }
                if ffi::PyLong_Check(ptr) != 0 && ffi::PyBool_Check(ptr) == 0 {
                    let mut overflow: std::ffi::c_int = 0;
                    let n = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 {
                        return Ok(None);
                    }
                    let raw = ffi::PyLong_FromLongLong(n);
                    if raw.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    return Ok(Some(Bound::from_owned_ptr(py, raw).unbind()));
                }
                Ok(None)
            },
            FastFieldKind::Str => unsafe {
                if ffi::PyUnicode_CheckExact(ptr) != 0 {
                    return Ok(Some(val.clone().unbind()));
                }
                if ffi::PyUnicode_Check(ptr) != 0 {
                    let s = val.cast::<PyString>()?.to_str()?;
                    return Ok(Some(PyString::new(py, s).into_any().unbind()));
                }
                Ok(None)
            },
            FastFieldKind::Bool => unsafe {
                if ffi::PyBool_Check(ptr) != 0 {
                    return Ok(Some(val.clone().unbind()));
                }
                Ok(None)
            },
            FastFieldKind::Float => unsafe {
                if ffi::PyFloat_CheckExact(ptr) != 0 {
                    if !ffi::PyFloat_AS_DOUBLE(ptr).is_finite() {
                        return Ok(None);
                    }
                    return Ok(Some(val.clone().unbind()));
                }
                if ffi::PyLong_CheckExact(ptr) != 0 {
                    let f = ffi::PyLong_AsDouble(ptr);
                    if f == -1.0 && PyErr::occurred(py) {
                        let _ = PyErr::take(py);
                        return Ok(None);
                    }
                    if !f.is_finite() {
                        return Ok(None);
                    }
                    return Ok(Some(PyFloat::new(py, f).into_any().unbind()));
                }
                Ok(None)
            },
            FastFieldKind::Uuid => {
                let Ok(uuid_cls) = get_cached_uuid_cls(py) else {
                    return Ok(None);
                };
                if !val.is_instance(uuid_cls)? {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                let int_val: u128 = val.getattr(pyo3::intern!(py, "int"))?.extract()?;
                let hex = format_sqlite_uuid_u128(int_val);
                Ok(Some(PyString::new(py, &hex).into_any().unbind()))
            }
            FastFieldKind::Date => {
                if !val.is_instance_of::<PyDate>() || val.is_instance_of::<PyDateTime>() {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                let d = val.cast::<PyDate>()?;
                let iso = format_sqlite_date(d.get_year(), d.get_month(), d.get_day());
                Ok(Some(PyString::new(py, &iso).into_any().unbind()))
            }
            FastFieldKind::DateTime => {
                if !val.is_instance_of::<PyDateTime>() {
                    return Ok(None);
                }
                let tzinfo = val.getattr(pyo3::intern!(py, "tzinfo"))?;
                let utc_tz = get_cached_utc_tz(py).ok();
                let is_utc = utc_tz.is_some_and(|u| tzinfo.is(u));
                let is_naive = if tzinfo.is_none() {
                    true
                } else if is_utc {
                    false
                } else {
                    val.call_method0(pyo3::intern!(py, "utcoffset"))?.is_none()
                };
                if (use_tz && is_naive) || (!use_tz && !is_naive) {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                if is_naive || is_utc {
                    let dt = val.cast::<PyDateTime>()?;
                    let iso = format_sqlite_datetime(
                        dt.get_year(),
                        dt.get_month(),
                        dt.get_day(),
                        dt.get_hour(),
                        dt.get_minute(),
                        dt.get_second(),
                        dt.get_microsecond(),
                    );
                    return Ok(Some(PyString::new(py, &iso).into_any().unbind()));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some(db_val))
            }
            FastFieldKind::Time => {
                if !val.is_instance_of::<PyTime>() {
                    return Ok(None);
                }
                let tzinfo = val.getattr(pyo3::intern!(py, "tzinfo"))?;
                if !tzinfo.is_none() {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                let t = val.cast::<PyTime>()?;
                let iso = format_sqlite_time(
                    t.get_hour(),
                    t.get_minute(),
                    t.get_second(),
                    t.get_microsecond(),
                );
                Ok(Some(PyString::new(py, &iso).into_any().unbind()))
            }
            FastFieldKind::Duration => {
                if !val.is_instance_of::<PyDelta>() {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                let td = val.cast::<PyDelta>()?;
                let Some(total_us) = compute_sqlite_duration_us(
                    td.get_days(),
                    td.get_seconds(),
                    td.get_microseconds(),
                ) else {
                    return Ok(None);
                };
                Ok(Some(total_us.into_pyobject(py)?.into_any().unbind()))
            }
            FastFieldKind::Decimal => {
                let Ok(dec_cls) = get_cached_decimal_cls(py) else {
                    return Ok(None);
                };
                if !val.is_instance(dec_cls)? {
                    return Ok(None);
                }
                let is_finite: bool = val
                    .call_method0(pyo3::intern!(py, "is_finite"))?
                    .extract()?;
                if !is_finite {
                    return Ok(None);
                }
                if !is_sqlite {
                    return Ok(Some(val.clone().unbind()));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some(db_val))
            }
            FastFieldKind::Json => {
                if field.json_has_custom_encoder {
                    if val.hasattr(pyo3::intern!(py, "resolve_expression")).unwrap_or(false) {
                        return Ok(None);
                    }
                } else {
                    unsafe {
                        if ffi::PyList_CheckExact(ptr) != 0 && ffi::PyList_GET_SIZE(ptr) == 0 {
                            if is_sqlite {
                                return Ok(Some(
                                    pyo3::intern!(py, "[]").clone().into_any().unbind(),
                                ));
                            }
                        } else if ffi::PyDict_CheckExact(ptr) != 0 && ffi::PyDict_Size(ptr) == 0 {
                            if is_sqlite {
                                return Ok(Some(
                                    pyo3::intern!(py, "{}").clone().into_any().unbind(),
                                ));
                            }
                        } else if !is_valid_json_py(val, 0) {
                            return Ok(None);
                        }
                    }
                    if is_sqlite {
                        let Ok(dumps) = get_cached_json_dumps(py) else {
                            return Ok(None);
                        };
                        return Ok(Some(dumps.call1((val,))?.unbind()));
                    }
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some(db_val))
            }
            FastFieldKind::Binary => {
                let is_bytes_like = unsafe {
                    ffi::PyBytes_Check(ptr) != 0
                        || ffi::PyByteArray_Check(ptr) != 0
                        || ffi::PyMemoryView_Check(ptr) != 0
                };
                if !is_bytes_like {
                    return Ok(None);
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some(db_val))
            }
            FastFieldKind::Ip => {
                if unsafe { ffi::PyUnicode_CheckExact(ptr) == 0 } {
                    return Ok(None);
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some(db_val))
            }
            FastFieldKind::Other => Ok(None),
        }
    }

    pub fn register_fast_save(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<NativeFastSaveMeta>()?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_update_indices_order_dedup_and_reject_pk_or_unknown() {
        let mut map = HashMap::new();
        map.insert("id".to_string(), 0);
        map.insert("name".to_string(), 1);
        map.insert("score".to_string(), 2);
        map.insert("author".to_string(), 3);
        map.insert("author_id".to_string(), 3);

        assert_eq!(
            resolve_canonical_update_indices(&["author_id", "name", "author"], &map, 0, 4),
            Some(vec![1, 3])
        );
        assert_eq!(
            resolve_canonical_update_indices(&["id", "name"], &map, 0, 4),
            None
        );
        assert_eq!(
            resolve_canonical_update_indices(&["nonexistent"], &map, 0, 4),
            None
        );
        assert_eq!(resolve_canonical_update_indices(&[], &map, 0, 4), None);
    }

    #[test]
    fn update_and_insert_sql_builders_match_django_sql() {
        let cols = vec![
            "id".to_string(),
            "name".to_string(),
            "score".to_string(),
        ];
        assert_eq!(
            build_update_sql_for_indices("items", "id", &cols, &[1, 2]),
            "UPDATE \"items\" SET \"name\" = %s, \"score\" = %s WHERE \"items\".\"id\" = %s"
        );
        assert_eq!(
            build_insert_sql_for_indices("items", "id", &cols, &[0, 1, 2], false),
            "INSERT INTO \"items\" (\"id\", \"name\", \"score\") VALUES (%s, %s, %s)"
        );
        assert_eq!(
            build_insert_sql_for_indices("items", "id", &cols, &[1, 2], true),
            "INSERT INTO \"items\" (\"name\", \"score\") VALUES (%s, %s) RETURNING \"items\".\"id\""
        );
    }

    #[test]
    fn auto_now_kind_slots_match_temporal_kinds() {
        assert_eq!(auto_now_kind_slot(FastFieldKind::DateTime), Some(1));
        assert_eq!(auto_now_kind_slot(FastFieldKind::Date), Some(2));
        assert_eq!(auto_now_kind_slot(FastFieldKind::Time), Some(3));
        assert_eq!(auto_now_kind_slot(FastFieldKind::Int), None);
    }
}
