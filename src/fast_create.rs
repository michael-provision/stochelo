#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FastFieldKind {
    Int,
    Str,
    Bool,
    Float,
    Uuid,
    Date,
    DateTime,
    Time,
    Decimal,
    Json,
    Binary,
    Duration,
    Ip,
    Other,
}

impl FastFieldKind {
    pub fn from_tag(tag: u8) -> Self {
        match tag {
            1 => Self::Int,
            2 => Self::Str,
            3 => Self::Bool,
            4 => Self::Float,
            5 => Self::Uuid,
            6 => Self::Date,
            7 => Self::DateTime,
            8 => Self::Time,
            9 => Self::Decimal,
            10 => Self::Json,
            11 => Self::Binary,
            12 => Self::Duration,
            13 => Self::Ip,
            _ => Self::Other,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FastDefaultKind {
    NoneVal,
    Static,
    Callable,
    AutoNowDateTime,
    AutoNowDate,
    AutoNowTime,
    NowDbDefault,
    Fallback,
}

impl FastDefaultKind {
    pub fn from_tag(tag: u8) -> Self {
        match tag {
            0 => Self::NoneVal,
            1 => Self::Static,
            2 => Self::Callable,
            3 => Self::AutoNowDateTime,
            4 => Self::AutoNowDate,
            5 => Self::AutoNowTime,
            6 => Self::NowDbDefault,
            _ => Self::Fallback,
        }
    }

    pub fn is_auto_now(self) -> bool {
        matches!(
            self,
            Self::AutoNowDateTime | Self::AutoNowDate | Self::AutoNowTime
        )
    }

    pub fn requires_fallback_when_omitted(self) -> bool {
        matches!(self, Self::NowDbDefault | Self::Fallback)
    }
}

pub fn format_sqlite_date(year: i32, month: u8, day: u8) -> String {
    format!("{year:04}-{month:02}-{day:02}")
}

pub fn format_sqlite_time(hour: u8, minute: u8, second: u8, microsecond: u32) -> String {
    if microsecond == 0 {
        format!("{hour:02}:{minute:02}:{second:02}")
    } else {
        format!("{hour:02}:{minute:02}:{second:02}.{microsecond:06}")
    }
}

pub fn format_sqlite_datetime(
    year: i32,
    month: u8,
    day: u8,
    hour: u8,
    minute: u8,
    second: u8,
    microsecond: u32,
) -> String {
    if microsecond == 0 {
        format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}")
    } else {
        format!(
            "{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:{second:02}.{microsecond:06}"
        )
    }
}

pub fn format_sqlite_uuid_u128(val: u128) -> String {
    format!("{val:032x}")
}

pub fn compute_sqlite_duration_us(days: i32, seconds: i32, microseconds: i32) -> Option<i64> {
    const MICROS_PER_DAY: i64 = 86_400_000_000;
    let d_us = i64::from(days).checked_mul(MICROS_PER_DAY)?;
    let s_us = i64::from(seconds).checked_mul(1_000_000)?;
    d_us.checked_add(s_us)?.checked_add(i64::from(microseconds))
}

#[cfg(feature = "python")]
pub mod py_fast_create {
    use std::collections::HashMap;

    use pyo3::ffi;
    use pyo3::gc::PyVisit;
    use pyo3::prelude::*;
    use pyo3::PyTraverseError;
    use pyo3::types::{
        PyBool, PyDate, PyDateAccess, PyDateTime, PyDelta, PyDeltaAccess, PyDict, PyFloat, PyList,
        PyString, PyTime, PyTimeAccess, PyTuple,
    };

    use super::{
        compute_sqlite_duration_us, format_sqlite_date, format_sqlite_datetime,
        format_sqlite_time, format_sqlite_uuid_u128, FastDefaultKind, FastFieldKind,
    };
    use crate::wire_exec::py_wire::{
        get_cached_decimal_cls, get_cached_json_dumps, get_cached_utc_tz, get_cached_uuid_cls,
        get_wire_common_keys,
    };

    struct FastFieldEntry {
        attname: Py<PyString>,
        field_name: Py<PyString>,
        kind: FastFieldKind,
        nullable: bool,
        is_pk: bool,
        fk_related_model: Option<Py<PyAny>>,
        fk_target_pk_attname: Option<Py<PyString>>,
        fk_target_attname: Option<Py<PyString>>,
        fk_reverse_cache_name: Option<Py<PyString>>,
        default_kind: FastDefaultKind,
        default_obj: Option<Py<PyAny>>,
        default_sqlite_db_obj: Option<Py<PyAny>>,
        db_prep_field: Option<Py<PyAny>>,
        json_has_custom_encoder: bool,
    }

    #[pyclass]
    pub struct NativeFastCreateMeta {
        model_cls: Option<Py<PyAny>>,
        model_new: Option<Py<PyAny>>,
        state_cls: Option<Py<PyAny>>,
        state_new: Option<Py<PyAny>>,
        pk_index: usize,
        pk_is_auto: bool,
        pk_has_default: bool,
        has_any_db_default: bool,
        has_auto_now_dt: bool,
        has_auto_now_date: bool,
        has_auto_now_time: bool,
        fields: Vec<FastFieldEntry>,
        kwarg_map: HashMap<String, (usize, bool)>,
    }

    #[pymethods]
    impl NativeFastCreateMeta {
        #[new]
        #[allow(clippy::too_many_arguments)]
        fn new(
            py: Python<'_>,
            model_cls: Py<PyAny>,
            state_cls: Py<PyAny>,
            pk_index: usize,
            pk_is_auto: bool,
            pk_has_default: bool,
            has_any_db_default: bool,
            field_specs: &Bound<'_, PyList>,
            kwarg_entries: Vec<(String, usize, bool)>,
        ) -> PyResult<Self> {
            let model_new = model_cls.bind(py).getattr("__new__")?.unbind();
            let state_new = state_cls.bind(py).getattr("__new__")?.unbind();

            let mut fields = Vec::with_capacity(field_specs.len());
            let mut has_auto_now_dt = false;
            let mut has_auto_now_date = false;
            let mut has_auto_now_time = false;

            for item in field_specs.iter() {
                let tup = item.cast::<PyTuple>()?;
                let attname_str: String = tup.get_item(0)?.extract()?;
                let field_name_str: String = tup.get_item(1)?.extract()?;
                let kind_tag: u8 = tup.get_item(2)?.extract()?;
                let nullable: bool = tup.get_item(3)?.extract()?;
                let is_pk: bool = tup.get_item(4)?.extract()?;
                let fk_rel_obj = tup.get_item(5)?;
                let fk_related_model = if fk_rel_obj.is_none() {
                    None
                } else {
                    Some(fk_rel_obj.unbind())
                };
                let fk_tpk_obj = tup.get_item(6)?;
                let fk_target_pk_attname = if fk_tpk_obj.is_none() {
                    None
                } else {
                    let s: String = fk_tpk_obj.extract()?;
                    Some(PyString::intern(py, &s).unbind())
                };
                let fk_tatt_obj = tup.get_item(7)?;
                let fk_target_attname = if fk_tatt_obj.is_none() {
                    None
                } else {
                    let s: String = fk_tatt_obj.extract()?;
                    Some(PyString::intern(py, &s).unbind())
                };
                let fk_rev_obj = tup.get_item(8)?;
                let fk_reverse_cache_name = if fk_rev_obj.is_none() {
                    None
                } else {
                    let s: String = fk_rev_obj.extract()?;
                    Some(PyString::intern(py, &s).unbind())
                };
                let def_tag: u8 = tup.get_item(9)?.extract()?;
                let default_kind = FastDefaultKind::from_tag(def_tag);
                match default_kind {
                    FastDefaultKind::AutoNowDateTime => has_auto_now_dt = true,
                    FastDefaultKind::AutoNowDate => has_auto_now_date = true,
                    FastDefaultKind::AutoNowTime => has_auto_now_time = true,
                    _ => {}
                }
                let def_obj_item = tup.get_item(10)?;
                let default_obj = if def_obj_item.is_none() {
                    None
                } else {
                    Some(def_obj_item.unbind())
                };
                let prep_item = tup.get_item(11)?;
                let db_prep_field = if prep_item.is_none() {
                    None
                } else {
                    Some(prep_item.unbind())
                };
                let json_has_custom_encoder: bool = tup.get_item(12)?.extract()?;
                let default_sqlite_db_obj = if tup.len() > 13 {
                    let sq_item = tup.get_item(13)?;
                    if sq_item.is_none() {
                        None
                    } else {
                        Some(sq_item.unbind())
                    }
                } else {
                    None
                };

                fields.push(FastFieldEntry {
                    attname: PyString::intern(py, &attname_str).unbind(),
                    field_name: PyString::intern(py, &field_name_str).unbind(),
                    kind: FastFieldKind::from_tag(kind_tag),
                    nullable,
                    is_pk,
                    fk_related_model,
                    fk_target_pk_attname,
                    fk_target_attname,
                    fk_reverse_cache_name,
                    default_kind,
                    default_obj,
                    default_sqlite_db_obj,
                    db_prep_field,
                    json_has_custom_encoder,
                });
            }

            let mut kwarg_map = HashMap::with_capacity(kwarg_entries.len());
            for (k, idx, is_fk_obj) in kwarg_entries {
                kwarg_map.insert(k, (idx, is_fk_obj));
            }

            Ok(Self {
                model_cls: Some(model_cls),
                model_new: Some(model_new),
                state_cls: Some(state_cls),
                state_new: Some(state_new),
                pk_index,
                pk_is_auto,
                pk_has_default,
                has_any_db_default,
                has_auto_now_dt,
                has_auto_now_date,
                has_auto_now_time,
                fields,
                kwarg_map,
            })
        }

        fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
            if let Some(ref obj) = self.model_cls {
                visit.call(obj)?;
            }
            if let Some(ref obj) = self.model_new {
                visit.call(obj)?;
            }
            if let Some(ref obj) = self.state_cls {
                visit.call(obj)?;
            }
            if let Some(ref obj) = self.state_new {
                visit.call(obj)?;
            }
            for f in &self.fields {
                visit.call(&f.attname)?;
                visit.call(&f.field_name)?;
                if let Some(ref obj) = f.fk_related_model {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.fk_target_pk_attname {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.fk_target_attname {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.fk_reverse_cache_name {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.default_obj {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.default_sqlite_db_obj {
                    visit.call(obj)?;
                }
                if let Some(ref obj) = f.db_prep_field {
                    visit.call(obj)?;
                }
            }
            Ok(())
        }

        fn __clear__(&mut self) {
            self.model_cls = None;
            self.model_new = None;
            self.state_cls = None;
            self.state_new = None;
            self.fields.clear();
            self.kwarg_map.clear();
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

    #[allow(clippy::too_many_arguments)]
    fn prep_field_value<'py>(
        py: Python<'py>,
        field: &FastFieldEntry,
        val: &Bound<'py, PyAny>,
        is_sqlite: bool,
        use_tz: bool,
        extract_params: bool,
        conn: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<(Py<PyAny>, Py<PyAny>)>> {
        if val.is_none() {
            return Ok(Some((py.None(), py.None())));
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
                    let py_val = val.clone().unbind();
                    let db_val = val.clone().unbind();
                    return Ok(Some((py_val, db_val)));
                }
                if ffi::PyLong_Check(ptr) != 0 && ffi::PyBool_Check(ptr) == 0 {
                    let mut overflow: std::ffi::c_int = 0;
                    let n = ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow);
                    if overflow != 0 {
                        return Ok(None);
                    }
                    let py_val = val.clone().unbind();
                    let db_val = if extract_params {
                        let raw = ffi::PyLong_FromLongLong(n);
                        if raw.is_null() {
                            return Err(PyErr::fetch(py));
                        }
                        Bound::from_owned_ptr(py, raw).unbind()
                    } else {
                        py.None()
                    };
                    return Ok(Some((py_val, db_val)));
                }
                Ok(None)
            },
            FastFieldKind::Str => unsafe {
                if ffi::PyUnicode_CheckExact(ptr) != 0 {
                    let py_val = val.clone().unbind();
                    let db_val = val.clone().unbind();
                    return Ok(Some((py_val, db_val)));
                }
                if ffi::PyUnicode_Check(ptr) != 0 {
                    let py_val = val.clone().unbind();
                    let db_val = if extract_params {
                        let s = val.cast::<PyString>()?.to_str()?;
                        PyString::new(py, s).into_any().unbind()
                    } else {
                        py.None()
                    };
                    return Ok(Some((py_val, db_val)));
                }
                Ok(None)
            },
            FastFieldKind::Bool => unsafe {
                if ffi::PyBool_Check(ptr) != 0 {
                    return Ok(Some((val.clone().unbind(), val.clone().unbind())));
                }
                Ok(None)
            },
            FastFieldKind::Float => unsafe {
                if ffi::PyFloat_CheckExact(ptr) != 0 {
                    if !ffi::PyFloat_AS_DOUBLE(ptr).is_finite() {
                        return Ok(None);
                    }
                    return Ok(Some((val.clone().unbind(), val.clone().unbind())));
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
                    let py_val = val.clone().unbind();
                    let db_val = if extract_params {
                        PyFloat::new(py, f).into_any().unbind()
                    } else {
                        py.None()
                    };
                    return Ok(Some((py_val, db_val)));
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
                let py_val = val.clone().unbind();
                if !extract_params || !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
                }
                let int_val: u128 = val.getattr(pyo3::intern!(py, "int"))?.extract()?;
                let hex = format_sqlite_uuid_u128(int_val);
                let db_val = PyString::new(py, &hex).into_any().unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Date => {
                if !val.is_instance_of::<PyDate>() || val.is_instance_of::<PyDateTime>() {
                    return Ok(None);
                }
                let py_val = val.clone().unbind();
                if !extract_params || !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
                }
                let d = val.cast::<PyDate>()?;
                let iso = format_sqlite_date(d.get_year(), d.get_month(), d.get_day());
                Ok(Some((py_val, PyString::new(py, &iso).into_any().unbind())))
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
                let py_val = val.clone().unbind();
                if !extract_params || !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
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
                    return Ok(Some((py_val, PyString::new(py, &iso).into_any().unbind())));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Time => {
                if !val.is_instance_of::<PyTime>() {
                    return Ok(None);
                }
                let tzinfo = val.getattr(pyo3::intern!(py, "tzinfo"))?;
                if !tzinfo.is_none() {
                    return Ok(None);
                }
                let py_val = val.clone().unbind();
                if !extract_params || !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
                }
                let t = val.cast::<PyTime>()?;
                let iso = format_sqlite_time(
                    t.get_hour(),
                    t.get_minute(),
                    t.get_second(),
                    t.get_microsecond(),
                );
                Ok(Some((py_val, PyString::new(py, &iso).into_any().unbind())))
            }
            FastFieldKind::Duration => {
                if !val.is_instance_of::<PyDelta>() {
                    return Ok(None);
                }
                let py_val = val.clone().unbind();
                if !extract_params || !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
                }
                let td = val.cast::<PyDelta>()?;
                let Some(total_us) = compute_sqlite_duration_us(
                    td.get_days(),
                    td.get_seconds(),
                    td.get_microseconds(),
                ) else {
                    return Ok(None);
                };
                let db_val = total_us.into_pyobject(py)?.into_any().unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Decimal => {
                let Ok(dec_cls) = get_cached_decimal_cls(py) else {
                    return Ok(None);
                };
                if !val.is_instance(dec_cls)? {
                    return Ok(None);
                }
                let is_finite: bool = val.call_method0(pyo3::intern!(py, "is_finite"))?.extract()?;
                if !is_finite {
                    return Ok(None);
                }
                let py_val = val.clone().unbind();
                if !extract_params {
                    return Ok(Some((py_val, py.None())));
                }
                if !is_sqlite {
                    return Ok(Some((py_val, val.clone().unbind())));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Json => {
                if field.json_has_custom_encoder {
                    if val.hasattr(pyo3::intern!(py, "resolve_expression")).unwrap_or(false) {
                        return Ok(None);
                    }
                } else {
                    unsafe {
                        if ffi::PyList_CheckExact(ptr) != 0 && ffi::PyList_GET_SIZE(ptr) == 0 {
                            let py_val = val.clone().unbind();
                            if !extract_params {
                                return Ok(Some((py_val, py.None())));
                            }
                            if is_sqlite {
                                return Ok(Some((
                                    py_val,
                                    pyo3::intern!(py, "[]").clone().into_any().unbind(),
                                )));
                            }
                        } else if ffi::PyDict_CheckExact(ptr) != 0 && ffi::PyDict_Size(ptr) == 0 {
                            let py_val = val.clone().unbind();
                            if !extract_params {
                                return Ok(Some((py_val, py.None())));
                            }
                            if is_sqlite {
                                return Ok(Some((
                                    py_val,
                                    pyo3::intern!(py, "{}").clone().into_any().unbind(),
                                )));
                            }
                        } else if !is_valid_json_py(val, 0) {
                            return Ok(None);
                        }
                    }
                }
                let py_val = val.clone().unbind();
                if !extract_params {
                    return Ok(Some((py_val, py.None())));
                }
                if is_sqlite && !field.json_has_custom_encoder {
                    let Ok(dumps) = get_cached_json_dumps(py) else {
                        return Ok(None);
                    };
                    let db_val = dumps.call1((val,))?.unbind();
                    return Ok(Some((py_val, db_val)));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some((py_val, db_val)))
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
                let py_val = val.clone().unbind();
                if !extract_params {
                    return Ok(Some((py_val, py.None())));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Ip => {
                if unsafe { ffi::PyUnicode_CheckExact(ptr) == 0 } {
                    return Ok(None);
                }
                let py_val = val.clone().unbind();
                if !extract_params {
                    return Ok(Some((py_val, py.None())));
                }
                let (Some(prep_f), Some(conn_obj)) = (field.db_prep_field.as_ref(), conn) else {
                    return Ok(None);
                };
                let db_val = prep_f
                    .bind(py)
                    .call_method1(pyo3::intern!(py, "get_db_prep_save"), (val, conn_obj))?
                    .unbind();
                Ok(Some((py_val, db_val)))
            }
            FastFieldKind::Other => Ok(None),
        }
    }

    type FastCreateOutput<'py> = (
        Bound<'py, PyAny>,
        Option<Bound<'py, PyTuple>>,
        bool,
        Option<Bound<'py, PyList>>,
    );

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (meta, kwargs, db_alias, is_sqlite, use_tz, extract_params, adding, conn=None, now_dt=None, now_date=None, now_time=None))]
    pub fn fast_create_instance_and_params<'py>(
        py: Python<'py>,
        meta: &NativeFastCreateMeta,
        kwargs: &Bound<'py, PyDict>,
        db_alias: &Bound<'py, PyString>,
        is_sqlite: bool,
        use_tz: bool,
        extract_params: bool,
        adding: bool,
        conn: Option<&Bound<'py, PyAny>>,
        now_dt: Option<&Bound<'py, PyAny>>,
        now_date: Option<&Bound<'py, PyAny>>,
        now_time: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<FastCreateOutput<'py>>> {
        if !extract_params && meta.has_any_db_default {
            return Ok(None);
        }

        let n = meta.fields.len();
        let mut provided_vals: Vec<Option<*mut ffi::PyObject>> = vec![None; n];
        let mut provided_is_fk_obj: Vec<bool> = vec![false; n];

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
                let Some(&(field_idx, is_fk_obj)) = meta.kwarg_map.get(key_str) else {
                    return Ok(None);
                };
                if provided_vals[field_idx].is_some() {
                    return Ok(None);
                }
                provided_vals[field_idx] = Some(v_ptr);
                provided_is_fk_obj[field_idx] = is_fk_obj;
            }
        }

        // Reject early before invoking any callable defaults if any omitted field requires fallback.
        for (idx, field) in meta.fields.iter().enumerate() {
            if provided_vals[idx].is_none()
                && !(extract_params && field.default_kind.is_auto_now())
                && field.default_kind.requires_fallback_when_omitted()
            {
                return Ok(None);
            }
        }

        let py_none_ptr = py.None().as_ptr();
        let mut resolved_py: Vec<Option<Py<PyAny>>> = (0..n).map(|_| None).collect();
        let mut resolved_db: Vec<Option<Py<PyAny>>> = (0..n).map(|_| None).collect();
        let mut fields_cache_entries: Vec<(*mut ffi::PyObject, Py<PyAny>)> = Vec::new();
        let mut reverse_o2o_entries: Vec<(Py<PyAny>, *mut ffi::PyObject)> = Vec::new();

        // Phase 1: validate and prepare all explicitly provided kwargs BEFORE calling any callable defaults.
        for (idx, field) in meta.fields.iter().enumerate() {
            let Some(v_ptr) = provided_vals[idx] else {
                continue;
            };
            if extract_params && field.default_kind.is_auto_now() {
                if v_ptr != py_none_ptr {
                    let val = unsafe { Bound::from_borrowed_ptr(py, v_ptr) };
                    let valid_ignored = val.is_instance_of::<PyDate>()
                        || val.is_instance_of::<PyTime>()
                        || val.is_instance_of::<PyString>();
                    if !valid_ignored {
                        return Ok(None);
                    }
                }
                continue;
            }
            if provided_is_fk_obj[idx] {
                if v_ptr == py_none_ptr {
                    if !field.nullable {
                        return Ok(None);
                    }
                    resolved_py[idx] = Some(py.None());
                    resolved_db[idx] = Some(py.None());
                    fields_cache_entries.push((field.field_name.as_ptr(), py.None()));
                    continue;
                }
                let Some(rel_cls) = field.fk_related_model.as_ref() else {
                    return Ok(None);
                };
                let is_inst = unsafe { ffi::PyObject_IsInstance(v_ptr, rel_cls.as_ptr()) };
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
                let target_bound = unsafe {
                    let rel_dict = ffi::PyObject_GenericGetDict(v_ptr, std::ptr::null_mut());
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
                    Bound::from_owned_ptr(py, t_ptr)
                };
                let Some((py_v, db_v)) = prep_field_value(
                    py,
                    field,
                    &target_bound,
                    is_sqlite,
                    use_tz,
                    extract_params,
                    conn,
                )?
                else {
                    return Ok(None);
                };
                resolved_py[idx] = Some(py_v);
                resolved_db[idx] = Some(db_v);
                let rel_obj = unsafe { Bound::from_borrowed_ptr(py, v_ptr) }.unbind();
                if let Some(rev_name) = field.fk_reverse_cache_name.as_ref() {
                    reverse_o2o_entries.push((rel_obj.clone_ref(py), rev_name.as_ptr()));
                }
                fields_cache_entries.push((field.field_name.as_ptr(), rel_obj));
            } else {
                if field.is_pk && !meta.pk_is_auto && meta.pk_has_default && v_ptr == py_none_ptr {
                    return Ok(None);
                }
                let val = unsafe { Bound::from_borrowed_ptr(py, v_ptr) };
                let Some((py_v, db_v)) =
                    prep_field_value(py, field, &val, is_sqlite, use_tz, extract_params, conn)?
                else {
                    return Ok(None);
                };
                resolved_py[idx] = Some(py_v);
                resolved_db[idx] = Some(db_v);
            }
        }

        // Phase 2a: resolve non-callable defaults and auto_now / auto_now_add before invoking callables.
        for (idx, field) in meta.fields.iter().enumerate() {
            if resolved_py[idx].is_some() {
                continue;
            }
            match field.default_kind {
                FastDefaultKind::Callable => {}
                FastDefaultKind::NoneVal => {
                    resolved_py[idx] = Some(py.None());
                    resolved_db[idx] = Some(py.None());
                }
                FastDefaultKind::Static => {
                    let Some(def_obj) = field.default_obj.as_ref() else {
                        return Ok(None);
                    };
                    if let Some(sq_db) = field.default_sqlite_db_obj.as_ref() {
                        if !extract_params {
                            resolved_py[idx] = Some(def_obj.clone_ref(py));
                            resolved_db[idx] = Some(py.None());
                            continue;
                        }
                        if is_sqlite {
                            resolved_py[idx] = Some(def_obj.clone_ref(py));
                            resolved_db[idx] = Some(sq_db.clone_ref(py));
                            continue;
                        }
                        if matches!(
                            field.kind,
                            FastFieldKind::Int
                                | FastFieldKind::Str
                                | FastFieldKind::Bool
                                | FastFieldKind::Float
                                | FastFieldKind::Uuid
                                | FastFieldKind::Date
                                | FastFieldKind::Time
                                | FastFieldKind::Duration
                                | FastFieldKind::Decimal
                        ) {
                            resolved_py[idx] = Some(def_obj.clone_ref(py));
                            resolved_db[idx] = Some(def_obj.clone_ref(py));
                            continue;
                        }
                    }
                    let bound = def_obj.bind(py);
                    let Some((py_v, db_v)) = prep_field_value(
                        py,
                        field,
                        bound,
                        is_sqlite,
                        use_tz,
                        extract_params,
                        conn,
                    )?
                    else {
                        return Ok(None);
                    };
                    resolved_py[idx] = Some(py_v);
                    resolved_db[idx] = Some(db_v);
                }
                FastDefaultKind::AutoNowDateTime => {
                    if !extract_params {
                        resolved_py[idx] = Some(py.None());
                        resolved_db[idx] = Some(py.None());
                    } else {
                        let Some(val) = now_dt else {
                            return Ok(None);
                        };
                        let Some((py_v, db_v)) = prep_field_value(
                            py,
                            field,
                            val,
                            is_sqlite,
                            use_tz,
                            extract_params,
                            conn,
                        )?
                        else {
                            return Ok(None);
                        };
                        resolved_py[idx] = Some(py_v);
                        resolved_db[idx] = Some(db_v);
                    }
                }
                FastDefaultKind::AutoNowDate => {
                    if !extract_params {
                        resolved_py[idx] = Some(py.None());
                        resolved_db[idx] = Some(py.None());
                    } else {
                        let Some(val) = now_date else {
                            return Ok(None);
                        };
                        let Some((py_v, db_v)) = prep_field_value(
                            py,
                            field,
                            val,
                            is_sqlite,
                            use_tz,
                            extract_params,
                            conn,
                        )?
                        else {
                            return Ok(None);
                        };
                        resolved_py[idx] = Some(py_v);
                        resolved_db[idx] = Some(db_v);
                    }
                }
                FastDefaultKind::AutoNowTime => {
                    if !extract_params {
                        resolved_py[idx] = Some(py.None());
                        resolved_db[idx] = Some(py.None());
                    } else {
                        let Some(val) = now_time else {
                            return Ok(None);
                        };
                        let Some((py_v, db_v)) = prep_field_value(
                            py,
                            field,
                            val,
                            is_sqlite,
                            use_tz,
                            extract_params,
                            conn,
                        )?
                        else {
                            return Ok(None);
                        };
                        resolved_py[idx] = Some(py_v);
                        resolved_db[idx] = Some(db_v);
                    }
                }
                FastDefaultKind::NowDbDefault | FastDefaultKind::Fallback => {
                    return Ok(None);
                }
            }
        }

        // Phase 2b: invoke callable defaults only after all static checks have passed.
        for (idx, field) in meta.fields.iter().enumerate() {
            if resolved_py[idx].is_some() {
                continue;
            }
            if matches!(field.default_kind, FastDefaultKind::Callable) {
                let Some(callable_obj) = field.default_obj.as_ref() else {
                    return Ok(None);
                };
                let val = callable_obj.bind(py).call0()?;
                let Some((py_v, db_v)) = prep_field_value(
                    py,
                    field,
                    &val,
                    is_sqlite,
                    use_tz,
                    extract_params,
                    conn,
                )?
                else {
                    for (i, prior) in meta.fields[..idx].iter().enumerate() {
                        if provided_vals[i].is_none()
                            && matches!(prior.default_kind, FastDefaultKind::Callable)
                            && let Some(value) = &resolved_py[i]
                        {
                            kwargs.set_item(prior.attname.bind(py), value.bind(py))?;
                        }
                    }
                    kwargs.set_item(field.attname.bind(py), val)?;
                    return Ok(None);
                };
                resolved_py[idx] = Some(py_v);
                resolved_db[idx] = Some(db_v);
            } else {
                return Ok(None);
            }
        }

        let pk_val_is_none = resolved_py[meta.pk_index]
            .as_ref()
            .is_none_or(|v| v.is_none(py));
        let include_pk = !meta.pk_is_auto || !pk_val_is_none;

        let (Some(model_cls), Some(model_new), Some(state_cls), Some(state_new)) = (
            meta.model_cls.as_ref(),
            meta.model_new.as_ref(),
            meta.state_cls.as_ref(),
            meta.state_new.as_ref(),
        ) else {
            return Ok(None);
        };
        let keys = get_wire_common_keys(py);
        let instance = unsafe {
            let ptr = ffi::PyObject_CallOneArg(model_new.as_ptr(), model_cls.as_ptr());
            if ptr.is_null() {
                return Err(PyErr::fetch(py));
            }
            Bound::from_owned_ptr(py, ptr)
        };
        let state = unsafe {
            let ptr = ffi::PyObject_CallOneArg(state_new.as_ptr(), state_cls.as_ptr());
            if ptr.is_null() {
                return Err(PyErr::fetch(py));
            }
            Bound::from_owned_ptr(py, ptr)
        };
        let py_adding = PyBool::new(py, adding);

        let db_params_opt = unsafe {
            let state_dict = ffi::PyObject_GenericGetDict(state.as_ptr(), std::ptr::null_mut());
            if state_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            let state_db_ptr = if adding {
                py_none_ptr
            } else {
                db_alias.as_ptr()
            };
            ffi::PyDict_SetItem(state_dict, keys.db.as_ptr(), state_db_ptr);
            ffi::PyDict_SetItem(state_dict, keys.adding.as_ptr(), py_adding.as_ptr());
            if !fields_cache_entries.is_empty() {
                let fc = PyDict::new(py);
                for (k_ptr, v_obj) in &fields_cache_entries {
                    ffi::PyDict_SetItem(fc.as_ptr(), *k_ptr, v_obj.as_ptr());
                }
                ffi::PyDict_SetItem(state_dict, keys.fields_cache.as_ptr(), fc.as_ptr());
            }
            ffi::Py_DECREF(state_dict);

            let inst_dict = ffi::PyObject_GenericGetDict(instance.as_ptr(), std::ptr::null_mut());
            if inst_dict.is_null() {
                return Err(PyErr::fetch(py));
            }
            ffi::PyDict_SetItem(inst_dict, keys.state.as_ptr(), state.as_ptr());

            let db_tuple_opt = if extract_params {
                let param_count = if include_pk { n } else { n.saturating_sub(1) };
                let tup_ptr = ffi::PyTuple_New(param_count as isize);
                if tup_ptr.is_null() {
                    ffi::Py_DECREF(inst_dict);
                    return Err(PyErr::fetch(py));
                }
                let mut db_idx: isize = 0;
                for idx in 0..n {
                    let py_val = resolved_py[idx].as_ref().expect("resolved");
                    ffi::PyDict_SetItem(
                        inst_dict,
                        meta.fields[idx].attname.as_ptr(),
                        py_val.as_ptr(),
                    );
                    if include_pk || idx != meta.pk_index {
                        let db_val = resolved_db[idx].take().expect("resolved db");
                        ffi::PyTuple_SET_ITEM(tup_ptr, db_idx, db_val.into_ptr());
                        db_idx += 1;
                    }
                }
                Some(Bound::from_owned_ptr(py, tup_ptr).cast_into::<PyTuple>()?)
            } else {
                for idx in 0..n {
                    let py_val = resolved_py[idx].as_ref().expect("resolved");
                    ffi::PyDict_SetItem(
                        inst_dict,
                        meta.fields[idx].attname.as_ptr(),
                        py_val.as_ptr(),
                    );
                }
                None
            };
            ffi::Py_DECREF(inst_dict);
            db_tuple_opt
        };

        let reverse_o2o_opt = if reverse_o2o_entries.is_empty() {
            None
        } else {
            let out_list = PyList::empty(py);
            for (rel_obj, rev_ptr) in reverse_o2o_entries {
                let rev_str = unsafe { Bound::from_borrowed_ptr(py, rev_ptr) };
                out_list.append((rel_obj, rev_str))?;
            }
            Some(out_list)
        };

        Ok(Some((instance, db_params_opt, include_pk, reverse_o2o_opt)))
    }

    pub fn register_fast_create(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<NativeFastCreateMeta>()?;
        m.add_function(wrap_pyfunction!(fast_create_instance_and_params, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn field_and_default_kind_tags_roundtrip() {
        assert_eq!(FastFieldKind::from_tag(1), FastFieldKind::Int);
        assert_eq!(FastFieldKind::from_tag(5), FastFieldKind::Uuid);
        assert_eq!(FastFieldKind::from_tag(10), FastFieldKind::Json);
        assert_eq!(FastFieldKind::from_tag(99), FastFieldKind::Other);

        assert_eq!(FastDefaultKind::from_tag(0), FastDefaultKind::NoneVal);
        assert_eq!(FastDefaultKind::from_tag(2), FastDefaultKind::Callable);
        assert!(FastDefaultKind::from_tag(3).is_auto_now());
        assert!(FastDefaultKind::from_tag(4).is_auto_now());
        assert!(FastDefaultKind::from_tag(5).is_auto_now());
        assert!(!FastDefaultKind::from_tag(1).is_auto_now());
        assert!(FastDefaultKind::from_tag(6).requires_fallback_when_omitted());
        assert!(FastDefaultKind::from_tag(7).requires_fallback_when_omitted());
    }

    #[test]
    fn sqlite_temporal_and_uuid_formatters_match_django() {
        assert_eq!(format_sqlite_date(2025, 1, 9), "2025-01-09");
        assert_eq!(format_sqlite_time(3, 4, 5, 0), "03:04:05");
        assert_eq!(format_sqlite_time(3, 4, 5, 123), "03:04:05.000123");
        assert_eq!(
            format_sqlite_datetime(2025, 1, 9, 3, 4, 5, 0),
            "2025-01-09 03:04:05"
        );
        assert_eq!(
            format_sqlite_datetime(2025, 1, 9, 3, 4, 5, 123456),
            "2025-01-09 03:04:05.123456"
        );
        assert_eq!(
            format_sqlite_uuid_u128(0x11111111_1111_4111_8111_111111111111),
            "11111111111141118111111111111111"
        );
        assert_eq!(compute_sqlite_duration_us(1, 2, 3), Some(86_402_000_003));
        assert_eq!(compute_sqlite_duration_us(i32::MAX, 0, 0), None);
    }
}
