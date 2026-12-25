use std::collections::{HashMap, HashSet};
use std::hash::Hash;

/// Deduplicates non-`None` keys while preserving first-seen order.
pub fn dedup_nonnull_order_preserving<K: Eq + Hash + Clone>(items: &[Option<K>]) -> Vec<K> {
    let mut seen: HashSet<K> = HashSet::with_capacity(items.len());
    let mut out: Vec<K> = Vec::with_capacity(items.len());
    for k in items.iter().flatten() {
        if seen.insert(k.clone()) {
            out.push(k.clone());
        }
    }
    out
}

/// Groups `(child_fk, child)` pairs into per-parent buckets preserving child order.
pub fn group_reverse_fk_buckets<K, V>(children: &[(Option<K>, V)]) -> HashMap<K, Vec<V>>
where
    K: Eq + Hash + Clone,
    V: Clone,
{
    let mut buckets: HashMap<K, Vec<V>> = HashMap::new();
    for (fk_opt, child) in children {
        if let Some(fk) = fk_opt {
            buckets.entry(fk.clone()).or_default().push(child.clone());
        }
    }
    buckets
}

/// Indexes target objects by their primary key using first-seen semantics.
pub fn index_targets_first_seen<K, V>(targets: &[(Option<K>, V)]) -> HashMap<K, V>
where
    K: Eq + Hash + Clone,
    V: Clone,
{
    let mut index: HashMap<K, V> = HashMap::with_capacity(targets.len());
    for (pk_opt, target) in targets {
        if let Some(pk) = pk_opt {
            index.entry(pk.clone()).or_insert_with(|| target.clone());
        }
    }
    index
}

/// Groups `(parent_id, child_id)` M2M pair rows against indexed children, preserving order
/// and multiplicity (including duplicate rows in explicit through tables).
pub fn group_m2m_pair_buckets<PK, CK, V>(
    children: &[(Option<CK>, V)],
    pair_rows: &[(Option<PK>, Option<CK>)],
) -> HashMap<PK, Vec<V>>
where
    PK: Eq + Hash + Clone,
    CK: Eq + Hash + Clone,
    V: Clone,
{
    let child_index = index_targets_first_seen(children);
    let mut buckets: HashMap<PK, Vec<V>> = HashMap::new();
    for (p_opt, c_opt) in pair_rows {
        if let (Some(pid), Some(cid)) = (p_opt, c_opt)
            && let Some(child) = child_index.get(cid)
        {
            buckets
                .entry(pid.clone())
                .or_default()
                .push(child.clone());
        }
    }
    buckets
}

/// Parses a strictly canonical base-10 `i64` string (`iv.to_string() == s`),
/// rejecting leading zeros (except `"0"`), leading `+`, or whitespace.
pub fn parse_canonical_i64(s: &str) -> Option<i64> {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return None;
    }
    if bytes == b"0" {
        return Some(0);
    }
    let digits = if bytes[0] == b'-' {
        if bytes.len() < 2 || !(b'1'..=b'9').contains(&bytes[1]) {
            return None;
        }
        &bytes[1..]
    } else {
        if !(b'1'..=b'9').contains(&bytes[0]) {
            return None;
        }
        bytes
    };
    if !digits.iter().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse::<i64>().ok()
}

/// Partitions `(ct_id, fk_val)` pairs by `ct_id`, preserving first-seen `ct_id`
/// order and deduplicating non-`None` `fk_val`s within each group.
pub fn group_gfk_keys<CT, FK>(pairs: &[(Option<CT>, Option<FK>)]) -> Vec<(CT, Vec<FK>)>
where
    CT: Eq + Hash + Clone,
    FK: Eq + Hash + Clone,
{
    let mut ct_index: HashMap<CT, usize> = HashMap::new();
    let mut groups: Vec<(CT, HashSet<FK>, Vec<FK>)> = Vec::new();
    for (ct_opt, fk_opt) in pairs {
        if let (Some(ct), Some(fk)) = (ct_opt, fk_opt) {
            let slot = if let Some(&idx) = ct_index.get(ct) {
                idx
            } else {
                let idx = groups.len();
                ct_index.insert(ct.clone(), idx);
                groups.push((ct.clone(), HashSet::new(), Vec::new()));
                idx
            };
            if groups[slot].1.insert(fk.clone()) {
                groups[slot].2.push(fk.clone());
            }
        }
    }
    groups.into_iter().map(|(ct, _, fks)| (ct, fks)).collect()
}

/// Indexes `(ct_id, pk, target)` rows with first-seen semantics and resolves each
/// parent's `(ct_id, fk)` pair to its matched target or `None`.
pub fn resolve_gfk_attachments<CT, K, V>(
    parents: &[(Option<CT>, Option<K>)],
    targets: &[(CT, Option<K>, V)],
) -> Vec<Option<V>>
where
    CT: Eq + Hash + Clone,
    K: Eq + Hash + Clone,
    V: Clone,
{
    let mut index: HashMap<CT, HashMap<K, V>> = HashMap::new();
    for (ct, pk_opt, val) in targets {
        if let Some(pk) = pk_opt {
            index
                .entry(ct.clone())
                .or_default()
                .entry(pk.clone())
                .or_insert_with(|| val.clone());
        }
    }
    parents
        .iter()
        .map(|(ct_opt, fk_opt)| match (ct_opt, fk_opt) {
            (Some(ct), Some(fk)) => index.get(ct).and_then(|m| m.get(fk)).cloned(),
            _ => None,
        })
        .collect()
}

#[cfg(feature = "python")]
pub mod py_fast_prefetch {
    use std::collections::{HashMap, HashSet};
    use std::ffi::c_int;
    use std::ptr;

    use pyo3::exceptions::PyValueError;
    use pyo3::ffi;
    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::types::{PyDateTime, PyDict, PyList, PySet, PyString, PyTuple};

    use super::{parse_canonical_i64};
    use crate::NativeQueryPlan;

    #[inline]
    unsafe fn extract_exact_i64(ptr: *mut ffi::PyObject) -> Option<i64> {
        if unsafe { ffi::PyLong_CheckExact(ptr) } == 0 {
            return None;
        }
        let mut overflow: c_int = 0;
        let val = unsafe { ffi::PyLong_AsLongLongAndOverflow(ptr, &mut overflow) };
        if overflow != 0 {
            return None;
        }
        if val == -1 && !unsafe { ffi::PyErr_Occurred() }.is_null() {
            unsafe { ffi::PyErr_Clear() };
            return None;
        }
        Some(val)
    }

    #[inline]
    unsafe fn extract_exact_str<'a>(ptr: *mut ffi::PyObject) -> Option<&'a str> {
        if unsafe { ffi::PyUnicode_CheckExact(ptr) } == 0 {
            return None;
        }
        let mut size: ffi::Py_ssize_t = 0;
        let data = unsafe { ffi::PyUnicode_AsUTF8AndSize(ptr, &mut size) };
        if data.is_null() {
            unsafe { ffi::PyErr_Clear() };
            return None;
        }
        let slice = unsafe { std::slice::from_raw_parts(data as *const u8, size as usize) };
        std::str::from_utf8(slice).ok()
    }

    #[inline]
    unsafe fn get_instance_attr_owned<'py>(
        py: Python<'py>,
        obj_ptr: *mut ffi::PyObject,
        attr_key_ptr: *mut ffi::PyObject,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inst_dict = unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
        if !inst_dict.is_null() {
            let val_ptr = unsafe { ffi::PyDict_GetItemWithError(inst_dict, attr_key_ptr) };
            if !val_ptr.is_null() {
                unsafe {
                    ffi::Py_INCREF(val_ptr);
                    ffi::Py_DECREF(inst_dict);
                    return Ok(Bound::from_owned_ptr(py, val_ptr));
                }
            }
            unsafe { ffi::Py_DECREF(inst_dict) };
            if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                return Err(PyErr::fetch(py));
            }
        } else {
            unsafe { ffi::PyErr_Clear() };
        }
        let val_ptr = unsafe { ffi::PyObject_GetAttr(obj_ptr, attr_key_ptr) };
        if val_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        Ok(unsafe { Bound::from_owned_ptr(py, val_ptr) })
    }

    fn can_direct_set_to_attr(
        py: Python<'_>,
        sample_obj: &Bound<'_, PyAny>,
        to_attr: &Bound<'_, PyString>,
    ) -> PyResult<bool> {
        let obj_cls = sample_obj.get_type();
        let builtins = py.import(intern!(py, "builtins"))?;
        let object_setattr = builtins
            .getattr(intern!(py, "object"))?
            .getattr(intern!(py, "__setattr__"))?;
        let cls_setattr = obj_cls.getattr(intern!(py, "__setattr__"))?;
        if !cls_setattr.is(&object_setattr) {
            return Ok(false);
        }
        if let Ok(class_attr) = obj_cls.getattr(to_attr)
            && class_attr.hasattr(intern!(py, "__set__"))?
        {
            return Ok(false);
        }
        Ok(true)
    }

    #[inline]
    unsafe fn set_to_attr_val(
        py: Python<'_>,
        obj_ptr: *mut ffi::PyObject,
        to_attr_ptr: *mut ffi::PyObject,
        val_ptr: *mut ffi::PyObject,
        can_direct_dict: bool,
    ) -> PyResult<()> {
        if can_direct_dict {
            let inst_dict = unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
            if !inst_dict.is_null() {
                let rc = unsafe { ffi::PyDict_SetItem(inst_dict, to_attr_ptr, val_ptr) };
                unsafe { ffi::Py_DECREF(inst_dict) };
                if rc < 0 {
                    return Err(PyErr::fetch(py));
                }
                return Ok(());
            }
            unsafe { ffi::PyErr_Clear() };
        }
        let rc = unsafe { ffi::PyObject_SetAttr(obj_ptr, to_attr_ptr, val_ptr) };
        if rc < 0 {
            return Err(PyErr::fetch(py));
        }
        Ok(())
    }

    #[inline]
    unsafe fn set_fields_cache_entry(
        py: Python<'_>,
        obj_ptr: *mut ffi::PyObject,
        key_state_ptr: *mut ffi::PyObject,
        key_fields_cache_ptr: *mut ffi::PyObject,
        field_key_ptr: *mut ffi::PyObject,
        val_ptr: *mut ffi::PyObject,
        overwrite: bool,
    ) -> PyResult<()> {
        let inst_dict = unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
        let state_owned: *mut ffi::PyObject = if !inst_dict.is_null() {
            let sp = unsafe { ffi::PyDict_GetItemWithError(inst_dict, key_state_ptr) };
            if !sp.is_null() {
                unsafe {
                    ffi::Py_INCREF(sp);
                    ffi::Py_DECREF(inst_dict);
                }
                sp
            } else {
                unsafe { ffi::Py_DECREF(inst_dict) };
                if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let sp2 = unsafe { ffi::PyObject_GetAttr(obj_ptr, key_state_ptr) };
                if sp2.is_null() {
                    return Err(PyErr::fetch(py));
                }
                sp2
            }
        } else {
            unsafe { ffi::PyErr_Clear() };
            let sp2 = unsafe { ffi::PyObject_GetAttr(obj_ptr, key_state_ptr) };
            if sp2.is_null() {
                return Err(PyErr::fetch(py));
            }
            sp2
        };

        let state_dict = unsafe { ffi::PyObject_GenericGetDict(state_owned, ptr::null_mut()) };
        unsafe { ffi::Py_DECREF(state_owned) };
        if state_dict.is_null() {
            return Err(PyErr::fetch(py));
        }
        let fc_ptr = unsafe { ffi::PyDict_GetItemWithError(state_dict, key_fields_cache_ptr) };
        if !fc_ptr.is_null() && unsafe { ffi::PyDict_CheckExact(fc_ptr) } != 0 {
            let should_set = if overwrite {
                true
            } else {
                let existing = unsafe { ffi::PyDict_GetItemWithError(fc_ptr, field_key_ptr) };
                if existing.is_null() && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                    unsafe { ffi::Py_DECREF(state_dict) };
                    return Err(PyErr::fetch(py));
                }
                existing.is_null()
            };
            let rc = if should_set {
                unsafe { ffi::PyDict_SetItem(fc_ptr, field_key_ptr, val_ptr) }
            } else {
                0
            };
            unsafe { ffi::Py_DECREF(state_dict) };
            if rc < 0 {
                return Err(PyErr::fetch(py));
            }
            return Ok(());
        }
        if !unsafe { ffi::PyErr_Occurred() }.is_null() {
            unsafe { ffi::Py_DECREF(state_dict) };
            return Err(PyErr::fetch(py));
        }
        let new_fc = unsafe { ffi::PyDict_New() };
        if new_fc.is_null() {
            unsafe { ffi::Py_DECREF(state_dict) };
            return Err(PyErr::fetch(py));
        }
        let rc1 = unsafe { ffi::PyDict_SetItem(new_fc, field_key_ptr, val_ptr) };
        let rc2 = if rc1 == 0 {
            unsafe { ffi::PyDict_SetItem(state_dict, key_fields_cache_ptr, new_fc) }
        } else {
            -1
        };
        unsafe {
            ffi::Py_DECREF(new_fc);
            ffi::Py_DECREF(state_dict);
        }
        if rc1 < 0 || rc2 < 0 {
            return Err(PyErr::fetch(py));
        }
        Ok(())
    }

    #[inline]
    unsafe fn set_prefetched_cache_entry(
        py: Python<'_>,
        obj_ptr: *mut ffi::PyObject,
        key_pc_ptr: *mut ffi::PyObject,
        cache_name_ptr: *mut ffi::PyObject,
        val_ptr: *mut ffi::PyObject,
        py_none_ptr: *mut ffi::PyObject,
    ) -> PyResult<()> {
        let inst_dict = unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
        if !inst_dict.is_null() {
            let pc_ptr = unsafe { ffi::PyDict_GetItemWithError(inst_dict, key_pc_ptr) };
            if !pc_ptr.is_null()
                && pc_ptr != py_none_ptr
                && unsafe { ffi::PyDict_CheckExact(pc_ptr) } != 0
            {
                let rc = unsafe { ffi::PyDict_SetItem(pc_ptr, cache_name_ptr, val_ptr) };
                unsafe { ffi::Py_DECREF(inst_dict) };
                if rc < 0 {
                    return Err(PyErr::fetch(py));
                }
                return Ok(());
            }
            if pc_ptr.is_null() && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                unsafe { ffi::Py_DECREF(inst_dict) };
                return Err(PyErr::fetch(py));
            }
            if !pc_ptr.is_null() && pc_ptr != py_none_ptr {
                let rc = unsafe { ffi::PyObject_SetItem(pc_ptr, cache_name_ptr, val_ptr) };
                unsafe { ffi::Py_DECREF(inst_dict) };
                if rc < 0 {
                    return Err(PyErr::fetch(py));
                }
                return Ok(());
            }
            let new_pc = unsafe { ffi::PyDict_New() };
            if new_pc.is_null() {
                unsafe { ffi::Py_DECREF(inst_dict) };
                return Err(PyErr::fetch(py));
            }
            let rc1 = unsafe { ffi::PyDict_SetItem(new_pc, cache_name_ptr, val_ptr) };
            let rc2 = if rc1 == 0 {
                unsafe { ffi::PyDict_SetItem(inst_dict, key_pc_ptr, new_pc) }
            } else {
                -1
            };
            unsafe {
                ffi::Py_DECREF(new_pc);
                ffi::Py_DECREF(inst_dict);
            }
            if rc1 < 0 || rc2 < 0 {
                return Err(PyErr::fetch(py));
            }
            return Ok(());
        }
        unsafe { ffi::PyErr_Clear() };
        let pc_obj = unsafe { ffi::PyObject_GetAttr(obj_ptr, key_pc_ptr) };
        if !pc_obj.is_null() && pc_obj != py_none_ptr {
            let rc = unsafe { ffi::PyObject_SetItem(pc_obj, cache_name_ptr, val_ptr) };
            unsafe { ffi::Py_DECREF(pc_obj) };
            if rc < 0 {
                return Err(PyErr::fetch(py));
            }
            return Ok(());
        }
        if !pc_obj.is_null() {
            unsafe { ffi::Py_DECREF(pc_obj) };
        } else {
            unsafe { ffi::PyErr_Clear() };
        }
        let new_pc = unsafe { ffi::PyDict_New() };
        if new_pc.is_null() {
            return Err(PyErr::fetch(py));
        }
        let rc1 = unsafe { ffi::PyDict_SetItem(new_pc, cache_name_ptr, val_ptr) };
        let rc2 = if rc1 == 0 {
            unsafe { ffi::PyObject_SetAttr(obj_ptr, key_pc_ptr, new_pc) }
        } else {
            -1
        };
        unsafe { ffi::Py_DECREF(new_pc) };
        if rc1 < 0 || rc2 < 0 {
            return Err(PyErr::fetch(py));
        }
        Ok(())
    }

    enum FastKeySet<'py> {
        Empty,
        Int(HashSet<i64>),
        Str(HashSet<String>),
        Generic(Bound<'py, PySet>),
    }

    impl<'py> FastKeySet<'py> {
        fn promote_from_list(
            &mut self,
            py: Python<'py>,
            seen_list: &Bound<'py, PyList>,
        ) -> PyResult<()> {
            let py_set = PySet::empty(py)?;
            let n = seen_list.len();
            for i in 0..n {
                unsafe {
                    let item = ffi::PyList_GET_ITEM(seen_list.as_ptr(), i as isize);
                    if ffi::PySet_Add(py_set.as_ptr(), item) < 0 {
                        return Err(PyErr::fetch(py));
                    }
                }
            }
            *self = FastKeySet::Generic(py_set);
            Ok(())
        }

        fn insert_and_check(
            &mut self,
            py: Python<'py>,
            key: &Bound<'py, PyAny>,
            seen_list: &Bound<'py, PyList>,
            cap_hint: usize,
        ) -> PyResult<bool> {
            let key_ptr = key.as_ptr();
            match self {
                FastKeySet::Empty => {
                    if let Some(iv) = unsafe { extract_exact_i64(key_ptr) } {
                        let mut hs = HashSet::with_capacity(cap_hint);
                        hs.insert(iv);
                        *self = FastKeySet::Int(hs);
                        return Ok(true);
                    }
                    if let Some(sv) = unsafe { extract_exact_str(key_ptr) } {
                        let mut hs = HashSet::with_capacity(cap_hint);
                        hs.insert(sv.to_owned());
                        *self = FastKeySet::Str(hs);
                        return Ok(true);
                    }
                    let py_set = PySet::empty(py)?;
                    if unsafe { ffi::PySet_Add(py_set.as_ptr(), key_ptr) } < 0 {
                        return Err(PyErr::fetch(py));
                    }
                    *self = FastKeySet::Generic(py_set);
                    Ok(true)
                }
                FastKeySet::Int(hs) => {
                    if let Some(iv) = unsafe { extract_exact_i64(key_ptr) } {
                        return Ok(hs.insert(iv));
                    }
                    self.promote_from_list(py, seen_list)?;
                    self.insert_and_check(py, key, seen_list, cap_hint)
                }
                FastKeySet::Str(hs) => {
                    if let Some(sv) = unsafe { extract_exact_str(key_ptr) } {
                        if hs.contains(sv) {
                            return Ok(false);
                        }
                        hs.insert(sv.to_owned());
                        return Ok(true);
                    }
                    self.promote_from_list(py, seen_list)?;
                    self.insert_and_check(py, key, seen_list, cap_hint)
                }
                FastKeySet::Generic(py_set) => {
                    let contains = unsafe { ffi::PySet_Contains(py_set.as_ptr(), key_ptr) };
                    if contains < 0 {
                        return Err(PyErr::fetch(py));
                    }
                    if contains == 1 {
                        return Ok(false);
                    }
                    if unsafe { ffi::PySet_Add(py_set.as_ptr(), key_ptr) } < 0 {
                        return Err(PyErr::fetch(py));
                    }
                    Ok(true)
                }
            }
        }
    }

    /// Fast key-to-index map that stays purely in Rust for `int` (`i64`) and `str` keys,
    /// promoting seamlessly to a Python `dict` when rich/mixed key types appear.
    enum FastKeyIndex<'py> {
        Empty,
        Int(HashMap<i64, usize>),
        Str(HashMap<String, usize>),
        Generic(Bound<'py, PyDict>),
    }

    impl<'py> FastKeyIndex<'py> {
        fn promote_to_generic(&mut self, py: Python<'py>) -> PyResult<()> {
            let dict = PyDict::new(py);
            let old = std::mem::replace(self, FastKeyIndex::Empty);
            match old {
                FastKeyIndex::Empty => {}
                FastKeyIndex::Int(map) => {
                    for (k, idx) in map {
                        dict.set_item(k, idx)?;
                    }
                }
                FastKeyIndex::Str(map) => {
                    for (k, idx) in map {
                        dict.set_item(k, idx)?;
                    }
                }
                FastKeyIndex::Generic(d) => {
                    *self = FastKeyIndex::Generic(d);
                    return Ok(());
                }
            }
            *self = FastKeyIndex::Generic(dict);
            Ok(())
        }

        fn get_or_insert_slot(
            &mut self,
            py: Python<'py>,
            key: &Bound<'py, PyAny>,
            next_idx: usize,
            cap_hint: usize,
        ) -> PyResult<(usize, bool)> {
            let key_ptr = key.as_ptr();
            match self {
                FastKeyIndex::Empty => {
                    if let Some(iv) = unsafe { extract_exact_i64(key_ptr) } {
                        let mut map = HashMap::with_capacity(cap_hint);
                        map.insert(iv, next_idx);
                        *self = FastKeyIndex::Int(map);
                        return Ok((next_idx, true));
                    }
                    if let Some(sv) = unsafe { extract_exact_str(key_ptr) } {
                        let mut map = HashMap::with_capacity(cap_hint);
                        map.insert(sv.to_owned(), next_idx);
                        *self = FastKeyIndex::Str(map);
                        return Ok((next_idx, true));
                    }
                    let dict = PyDict::new(py);
                    dict.set_item(key, next_idx)?;
                    *self = FastKeyIndex::Generic(dict);
                    Ok((next_idx, true))
                }
                FastKeyIndex::Int(map) => {
                    if let Some(iv) = unsafe { extract_exact_i64(key_ptr) } {
                        if let Some(&idx) = map.get(&iv) {
                            return Ok((idx, false));
                        }
                        map.insert(iv, next_idx);
                        return Ok((next_idx, true));
                    }
                    self.promote_to_generic(py)?;
                    self.get_or_insert_slot(py, key, next_idx, cap_hint)
                }
                FastKeyIndex::Str(map) => {
                    if let Some(sv) = unsafe { extract_exact_str(key_ptr) } {
                        if let Some(&idx) = map.get(sv) {
                            return Ok((idx, false));
                        }
                        map.insert(sv.to_owned(), next_idx);
                        return Ok((next_idx, true));
                    }
                    self.promote_to_generic(py)?;
                    self.get_or_insert_slot(py, key, next_idx, cap_hint)
                }
                FastKeyIndex::Generic(dict) => {
                    let existing = unsafe { ffi::PyDict_GetItemWithError(dict.as_ptr(), key_ptr) };
                    if !existing.is_null() {
                        let idx = unsafe { ffi::PyLong_AsSize_t(existing) };
                        if idx == usize::MAX && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                            return Err(PyErr::fetch(py));
                        }
                        return Ok((idx, false));
                    }
                    if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    dict.set_item(key, next_idx)?;
                    Ok((next_idx, true))
                }
            }
        }

        fn lookup(&mut self, py: Python<'py>, key: &Bound<'py, PyAny>) -> PyResult<Option<usize>> {
            let key_ptr = key.as_ptr();
            match self {
                FastKeyIndex::Empty => Ok(None),
                FastKeyIndex::Int(map) => {
                    if let Some(iv) = unsafe { extract_exact_i64(key_ptr) } {
                        return Ok(map.get(&iv).copied());
                    }
                    self.promote_to_generic(py)?;
                    self.lookup(py, key)
                }
                FastKeyIndex::Str(map) => {
                    if let Some(sv) = unsafe { extract_exact_str(key_ptr) } {
                        return Ok(map.get(sv).copied());
                    }
                    self.promote_to_generic(py)?;
                    self.lookup(py, key)
                }
                FastKeyIndex::Generic(dict) => {
                    let existing = unsafe { ffi::PyDict_GetItemWithError(dict.as_ptr(), key_ptr) };
                    if !existing.is_null() {
                        let idx = unsafe { ffi::PyLong_AsSize_t(existing) };
                        if idx == usize::MAX && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                            return Err(PyErr::fetch(py));
                        }
                        return Ok(Some(idx));
                    }
                    if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    Ok(None)
                }
            }
        }
    }

    fn collect_items_list<'py>(
        py: Python<'py>,
        seq: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyList>> {
        if let Ok(lst) = seq.cast::<PyList>() {
            return Ok(lst.clone());
        }
        let out = PyList::empty(py);
        for item in seq.try_iter()? {
            out.append(item?)?;
        }
        Ok(out)
    }

    fn build_parent_uniqueness<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyList>,
        parent_attr_ptr: *mut ffi::PyObject,
    ) -> PyResult<(Vec<Option<Py<PyAny>>>, bool)> {
        let n = parents.len();
        let py_none_ptr = py.None().as_ptr();
        let mut parent_keys: Vec<Option<Py<PyAny>>> = Vec::with_capacity(n);
        let mut seen = FastKeyIndex::Empty;
        let mut unique_parents = true;

        for idx in 0..n {
            let parent_ptr = unsafe { ffi::PyList_GET_ITEM(parents.as_ptr(), idx as isize) };
            let key_val = unsafe { get_instance_attr_owned(py, parent_ptr, parent_attr_ptr)? };
            if key_val.as_ptr() == py_none_ptr {
                parent_keys.push(None);
            } else {
                if unique_parents {
                    let (_, inserted) = seen.get_or_insert_slot(py, &key_val, idx, n)?;
                    if !inserted {
                        unique_parents = false;
                    }
                }
                parent_keys.push(Some(key_val.unbind()));
            }
        }

        Ok((parent_keys, unique_parents))
    }

    fn build_pylist_from_vec<'py>(
        py: Python<'py>,
        items: &[Py<PyAny>],
    ) -> PyResult<Bound<'py, PyList>> {
        unsafe {
            let list_ptr = ffi::PyList_New(items.len() as isize);
            if list_ptr.is_null() {
                return Err(PyErr::fetch(py));
            }
            for (i, item) in items.iter().enumerate() {
                let p = item.as_ptr();
                ffi::Py_INCREF(p);
                ffi::PyList_SET_ITEM(list_ptr, i as isize, p);
            }
            Ok(Bound::from_owned_ptr(py, list_ptr).cast_into_unchecked::<PyList>())
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn attach_bucketed_relation<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyList>,
        parent_keys: &[Option<Py<PyAny>>],
        unique_parents: bool,
        mut bucket_index: FastKeyIndex<'py>,
        mut buckets: Vec<Vec<Py<PyAny>>>,
        cache_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
        queryset_factory_or_none: Option<&Bound<'py, PyAny>>,
        back_link_name: Option<&Bound<'py, PyString>>,
        known_related_field: Option<&Bound<'py, PyAny>>,
        qs_cls: Option<&Bound<'py, PyAny>>,
        template_dict: Option<&Bound<'py, PyDict>>,
        base_plan: Option<PyRef<'py, NativeQueryPlan>>,
        base_ops: Option<&Bound<'py, PyAny>>,
        filter_col: Option<&str>,
        filter_join_key: Option<&str>,
        op_filter_key: Option<&Bound<'py, PyString>>,
        prepped_exact_by_key: Option<&Bound<'py, PyDict>>,
        copy_mutable_dicts: bool,
    ) -> PyResult<()> {
        let n_parents = parents.len();
        if n_parents == 0 {
            return Ok(());
        }

        let py_none = py.None();
        let py_none_ptr = py_none.as_ptr();
        let py_true = true.into_pyobject(py)?.to_owned();
        let py_false = false.into_pyobject(py)?.to_owned();
        let empty_tuple = PyTuple::empty(py);

        let key_state = PyString::intern(py, "_state");
        let key_fields_cache = PyString::intern(py, "fields_cache");
        let key_pc = PyString::intern(py, "_prefetched_objects_cache");
        let key_result_cache = PyString::intern(py, "_result_cache");
        let key_prefetch_done = PyString::intern(py, "_prefetch_done");
        let key_hints = PyString::intern(py, "_hints");
        let key_instance = PyString::intern(py, "instance");
        let key_known_rel = PyString::intern(py, "_known_related_objects");
        let key_fetch_mode = PyString::intern(py, "_fetch_mode");
        let key_native_plan = PyString::intern(py, "_native_plan");
        let key_native_ops = PyString::intern(py, "_native_ops");
        let key_deferred_filter = PyString::intern(py, "_deferred_filter");
        let key_filter_op = PyString::intern(py, "filter");
        let key_empty_op = PyString::intern(py, "empty");

        let mutable_dict_keys: [Bound<'py, PyString>; 4] = [
            PyString::intern(py, "_native_joins"),
            PyString::intern(py, "_native_order_joins"),
            PyString::intern(py, "_native_filtered_relations"),
            PyString::intern(py, "_native_annotations"),
        ];

        let cache_name_intern = PyString::intern(py, cache_name.to_str()?);
        let back_link_intern = match back_link_name {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };
        let mut duplicate_links = Vec::new();
        if !unique_parents && back_link_intern.is_some() {
            duplicate_links.resize_with(buckets.len(), || None);
            for (idx, key) in parent_keys.iter().enumerate() {
                if let Some(key) = key
                    && let Some(slot) = bucket_index.lookup(py, key.bind(py))?
                {
                    duplicate_links[slot] = Some(parents.get_item(idx)?);
                }
            }
        }
        let to_attr_intern = match to_attr {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };
        let op_filter_key_intern = match op_filter_key {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };

        let can_direct_to_attr = if let Some(ref ta) = to_attr_intern {
            let first = parents.get_item(0)?;
            can_direct_set_to_attr(py, &first, ta)?
        } else {
            false
        };

        // Resolve template cloning mode when attaching into `_prefetched_objects_cache`.
        let mut resolved_qs_cls: Option<Bound<'py, PyAny>> = qs_cls.cloned();
        let mut resolved_tmpl: Option<Bound<'py, PyDict>> = template_dict.cloned();
        let mut factory_callable: Option<Bound<'py, PyAny>> = None;

        if to_attr_intern.is_none()
            && (resolved_qs_cls.is_none() || resolved_tmpl.is_none())
            && let Some(fac) = queryset_factory_or_none
            && !fac.is_none()
        {
            if let Ok(tup) = fac.cast::<PyTuple>()
                && tup.len() == 2
            {
                let c0 = tup.get_item(0)?;
                let c1 = tup.get_item(1)?;
                if let Ok(d1) = c1.cast_into::<PyDict>() {
                    resolved_qs_cls = Some(c0);
                    resolved_tmpl = Some(d1);
                }
            }
            if resolved_qs_cls.is_none() || resolved_tmpl.is_none() {
                if unsafe { ffi::PyCallable_Check(fac.as_ptr()) } != 0 {
                    factory_callable = Some(fac.clone());
                } else {
                    return Err(PyValueError::new_err(
                        "queryset_factory_or_none must be callable, (qs_cls, template_dict), or None",
                    ));
                }
            }
        }

        let qs_new_pair: Option<(Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyDict>)> =
            match (resolved_qs_cls, resolved_tmpl) {
                (Some(cls), Some(tmpl)) => {
                    let qs_new = if base_plan.is_some() {
                        py.import("stochelo.query_proxy")?
                            .getattr(intern!(py, "new_native_queryset"))?
                    } else {
                        cls.getattr(intern!(py, "__new__"))?
                    };
                    Some((qs_new, cls, tmpl))
                }
                _ => None,
            };

        let inherit_fetch_mode = match &qs_new_pair {
            Some((_, _, template)) => template.contains(&key_fetch_mode)?,
            None => false,
        };
        let mut cached_empty_plan: Option<Py<NativeQueryPlan>> = None;
        let mut cached_empty_ops: Option<Py<PyAny>> = None;
        let base_ops_ptr = base_ops.map_or(py_none_ptr, |o| o.as_ptr());
        let fk_name = known_related_field
            .filter(|_| base_plan.is_some())
            .map(|field| field.getattr(intern!(py, "name")))
            .transpose()?;

        for idx in 0..n_parents {
            let parent_ptr = unsafe { ffi::PyList_GET_ITEM(parents.as_ptr(), idx as isize) };
            let pk_opt = &parent_keys[idx];

            let bucket_list: Bound<'py, PyList> = match pk_opt {
                None => PyList::empty(py),
                Some(pk_obj) => {
                    let pk_bound = pk_obj.bind(py);
                    match bucket_index.lookup(py, pk_bound)? {
                        None => PyList::empty(py),
                        Some(slot) => {
                            let last_parent = duplicate_links.get_mut(slot).and_then(Option::take);
                            if let Some(ref bl) = back_link_intern
                                && (unique_parents || last_parent.is_some())
                            {
                                let owner_ptr =
                                    last_parent.as_ref().map_or(parent_ptr, Bound::as_ptr);
                                for child in &buckets[slot] {
                                    unsafe {
                                        set_fields_cache_entry(
                                            py,
                                            child.as_ptr(),
                                            key_state.as_ptr(),
                                            key_fields_cache.as_ptr(),
                                            bl.as_ptr(),
                                            owner_ptr,
                                            false,
                                        )?;
                                    }
                                }
                            }
                            if unique_parents {
                                let taken = std::mem::take(&mut buckets[slot]);
                                build_pylist_from_vec(py, &taken)?
                            } else {
                                build_pylist_from_vec(py, &buckets[slot])?
                            }
                        }
                    }
                }
            };

            if let Some(ref ta) = to_attr_intern {
                unsafe {
                    set_to_attr_val(
                        py,
                        parent_ptr,
                        ta.as_ptr(),
                        bucket_list.as_ptr(),
                        can_direct_to_attr,
                    )?;
                }
                continue;
            }

            if let Some((ref qs_new, ref cls, ref tmpl)) = qs_new_pair {
                let parent = parents.get_item(idx)?;
                let fetch_mode = if inherit_fetch_mode {
                    Some(
                        parent
                            .getattr(&key_state)?
                            .getattr(intern!(py, "fetch_mode"))?,
                    )
                } else {
                    None
                };
                let known = PyDict::new(py);
                if let (Some(field), Some(key)) = (known_related_field, pk_opt) {
                    let by_key = PyDict::new(py);
                    by_key.set_item(key.bind(py), &parent)?;
                    known.set_item(field, by_key)?;
                }
                let deferred = if let (Some(name), Some(_)) = (&fk_name, pk_opt) {
                    let kwargs = PyDict::new(py);
                    kwargs.set_item(name, &parent)?;
                    Some((false, &empty_tuple, kwargs).into_pyobject(py)?)
                } else {
                    None
                };
                unsafe {
                    let qs_ptr = ffi::PyObject_CallOneArg(qs_new.as_ptr(), cls.as_ptr());
                    if qs_ptr.is_null() {
                        return Err(PyErr::fetch(py));
                    }
                    let d_ptr = ffi::PyObject_GenericGetDict(qs_ptr, ptr::null_mut());
                    if d_ptr.is_null() {
                        ffi::Py_DECREF(qs_ptr);
                        return Err(PyErr::fetch(py));
                    }

                    let mut rc = ffi::PyDict_Update(d_ptr, tmpl.as_ptr());
                    if rc == 0
                        && let Some(mode) = fetch_mode
                    {
                        rc = ffi::PyDict_SetItem(d_ptr, key_fetch_mode.as_ptr(), mode.as_ptr());
                    }
                    if rc == 0 {
                        rc = ffi::PyDict_SetItem(
                            d_ptr,
                            key_result_cache.as_ptr(),
                            bucket_list.as_ptr(),
                        );
                    }
                    if rc == 0 {
                        rc = ffi::PyDict_SetItem(
                            d_ptr,
                            key_prefetch_done.as_ptr(),
                            py_true.as_ptr(),
                        );
                    }
                    if rc == 0 {
                        let hints = ffi::PyDict_New();
                        if hints.is_null() {
                            rc = -1;
                        } else {
                            let hrc = ffi::PyDict_SetItem(hints, key_instance.as_ptr(), parent_ptr);
                            if hrc == 0 {
                                rc = ffi::PyDict_SetItem(d_ptr, key_hints.as_ptr(), hints);
                            } else {
                                rc = -1;
                            }
                            ffi::Py_DECREF(hints);
                        }
                    }
                    if rc == 0 {
                        rc = ffi::PyDict_SetItem(d_ptr, key_known_rel.as_ptr(), known.as_ptr());
                    }

                    if rc == 0 && copy_mutable_dicts {
                        for mk in &mutable_dict_keys {
                            let orig_d = ffi::PyDict_GetItemWithError(d_ptr, mk.as_ptr());
                            if !orig_d.is_null() && ffi::PyDict_CheckExact(orig_d) != 0 {
                                let copied = ffi::PyDict_Copy(orig_d);
                                if copied.is_null() {
                                    rc = -1;
                                    break;
                                }
                                rc = ffi::PyDict_SetItem(d_ptr, mk.as_ptr(), copied);
                                ffi::Py_DECREF(copied);
                                if rc < 0 {
                                    break;
                                }
                            } else if orig_d.is_null() && !ffi::PyErr_Occurred().is_null() {
                                rc = -1;
                                break;
                            }
                        }
                    }

                    if rc == 0 {
                        if let (Some(plan), Some(filter)) = (&base_plan, deferred) {
                            rc =
                                ffi::PyDict_SetItem(d_ptr, key_native_plan.as_ptr(), plan.as_ptr());
                            if rc == 0 {
                                rc = ffi::PyDict_SetItem(
                                    d_ptr,
                                    key_native_ops.as_ptr(),
                                    base_ops_ptr,
                                );
                            }
                            if rc == 0 {
                                rc = ffi::PyDict_SetItem(
                                    d_ptr,
                                    key_deferred_filter.as_ptr(),
                                    filter.as_ptr(),
                                );
                            }
                        } else if let (Some(bp), Some(fcol), Some(op_key)) = (
                            base_plan.as_deref(),
                            filter_col,
                            op_filter_key_intern.as_ref(),
                        ) {
                            match pk_opt {
                                None => {
                                    let empty_plan_py = match &cached_empty_plan {
                                        Some(p) => p,
                                        None => {
                                            let ep = Py::new(py, bp.clone_with_empty_for_prefetch(py))?;
                                            cached_empty_plan = Some(ep);
                                            cached_empty_plan.as_ref().unwrap()
                                        }
                                    };
                                    let empty_ops_py = match &cached_empty_ops {
                                        Some(o) => o,
                                        None => {
                                            let tup = ffi::PyTuple_New(3);
                                            if tup.is_null() {
                                                ffi::Py_DECREF(d_ptr);
                                                ffi::Py_DECREF(qs_ptr);
                                                return Err(PyErr::fetch(py));
                                            }
                                            ffi::Py_INCREF(base_ops_ptr);
                                            ffi::Py_INCREF(key_empty_op.as_ptr());
                                            ffi::Py_INCREF(py_none_ptr);
                                            ffi::PyTuple_SET_ITEM(tup, 0, base_ops_ptr);
                                            ffi::PyTuple_SET_ITEM(tup, 1, key_empty_op.as_ptr());
                                            ffi::PyTuple_SET_ITEM(tup, 2, py_none_ptr);
                                            let bound_ops = Bound::from_owned_ptr(py, tup);
                                            cached_empty_ops = Some(bound_ops.unbind());
                                            cached_empty_ops.as_ref().unwrap()
                                        }
                                    };
                                    rc = ffi::PyDict_SetItem(
                                        d_ptr,
                                        key_native_plan.as_ptr(),
                                        empty_plan_py.as_ptr(),
                                    );
                                    if rc == 0 {
                                        rc = ffi::PyDict_SetItem(
                                            d_ptr,
                                            key_native_ops.as_ptr(),
                                            empty_ops_py.as_ptr(),
                                        );
                                    }
                                }
                                Some(pk_obj) => {
                                    let pk_bound = pk_obj.bind(py);
                                    let prepped_bound: Bound<'py, PyAny> =
                                        if let Some(prep_dict) = prepped_exact_by_key {
                                            let p_ptr = ffi::PyDict_GetItemWithError(
                                                prep_dict.as_ptr(),
                                                pk_bound.as_ptr(),
                                            );
                                            if !p_ptr.is_null() {
                                                ffi::Py_INCREF(p_ptr);
                                                Bound::from_owned_ptr(py, p_ptr)
                                            } else if !ffi::PyErr_Occurred().is_null() {
                                                ffi::Py_DECREF(d_ptr);
                                                ffi::Py_DECREF(qs_ptr);
                                                return Err(PyErr::fetch(py));
                                            } else {
                                                pk_bound.clone()
                                            }
                                        } else {
                                            pk_bound.clone()
                                        };
                                    let next_plan = match bp.clone_with_eq_filter_for_prefetch(
                                        py,
                                        filter_join_key,
                                        fcol,
                                        &prepped_bound,
                                    ) {
                                        Ok(p) => p,
                                        Err(e) => {
                                            ffi::Py_DECREF(d_ptr);
                                            ffi::Py_DECREF(qs_ptr);
                                            return Err(e);
                                        }
                                    };
                                    let plan_py = match Py::new(py, next_plan) {
                                        Ok(p) => p,
                                        Err(e) => {
                                            ffi::Py_DECREF(d_ptr);
                                            ffi::Py_DECREF(qs_ptr);
                                            return Err(e);
                                        }
                                    };
                                    rc = ffi::PyDict_SetItem(
                                        d_ptr,
                                        key_native_plan.as_ptr(),
                                        plan_py.as_ptr(),
                                    );
                                    if rc == 0 {
                                        let kw_dict = ffi::PyDict_New();
                                        let payload = ffi::PyTuple_New(3);
                                        let ops_tup = ffi::PyTuple_New(3);
                                        if kw_dict.is_null()
                                            || payload.is_null()
                                            || ops_tup.is_null()
                                        {
                                            if !kw_dict.is_null() {
                                                ffi::Py_DECREF(kw_dict);
                                            }
                                            if !payload.is_null() {
                                                ffi::Py_DECREF(payload);
                                            }
                                            if !ops_tup.is_null() {
                                                ffi::Py_DECREF(ops_tup);
                                            }
                                            rc = -1;
                                        } else if ffi::PyDict_SetItem(
                                            kw_dict,
                                            op_key.as_ptr(),
                                            pk_bound.as_ptr(),
                                        ) < 0
                                        {
                                            ffi::Py_DECREF(kw_dict);
                                            ffi::Py_DECREF(payload);
                                            ffi::Py_DECREF(ops_tup);
                                            rc = -1;
                                        } else {
                                            ffi::Py_INCREF(py_false.as_ptr());
                                            ffi::Py_INCREF(empty_tuple.as_ptr());
                                            ffi::PyTuple_SET_ITEM(payload, 0, py_false.as_ptr());
                                            ffi::PyTuple_SET_ITEM(payload, 1, empty_tuple.as_ptr());
                                            ffi::PyTuple_SET_ITEM(payload, 2, kw_dict);

                                            ffi::Py_INCREF(base_ops_ptr);
                                            ffi::Py_INCREF(key_filter_op.as_ptr());
                                            ffi::PyTuple_SET_ITEM(ops_tup, 0, base_ops_ptr);
                                            ffi::PyTuple_SET_ITEM(
                                                ops_tup,
                                                1,
                                                key_filter_op.as_ptr(),
                                            );
                                            ffi::PyTuple_SET_ITEM(ops_tup, 2, payload);

                                            rc = ffi::PyDict_SetItem(
                                                d_ptr,
                                                key_native_ops.as_ptr(),
                                                ops_tup,
                                            );
                                            ffi::Py_DECREF(ops_tup);
                                        }
                                    }
                                }
                            }
                        }
                    }

                    ffi::Py_DECREF(d_ptr);
                    if rc < 0 {
                        ffi::Py_DECREF(qs_ptr);
                        return Err(PyErr::fetch(py));
                    }
                    let attach_res = set_prefetched_cache_entry(
                        py,
                        parent_ptr,
                        key_pc.as_ptr(),
                        cache_name_intern.as_ptr(),
                        qs_ptr,
                        py_none_ptr,
                    );
                    ffi::Py_DECREF(qs_ptr);
                    attach_res?;
                }
            } else if let Some(ref fac) = factory_callable {
                let parent_bound = unsafe { Bound::from_borrowed_ptr(py, parent_ptr) };
                let qs_obj = fac.call1((parent_bound, &bucket_list))?;
                unsafe {
                    set_prefetched_cache_entry(
                        py,
                        parent_ptr,
                        key_pc.as_ptr(),
                        cache_name_intern.as_ptr(),
                        qs_obj.as_ptr(),
                        py_none_ptr,
                    )?;
                }
            } else {
                unsafe {
                    set_prefetched_cache_entry(
                        py,
                        parent_ptr,
                        key_pc.as_ptr(),
                        cache_name_intern.as_ptr(),
                        bucket_list.as_ptr(),
                        py_none_ptr,
                    )?;
                }
            }
        }

        Ok(())
    }

    /// Extracts unique non-`None` attribute values (preserving first-seen order) from a sequence
    /// of model instances in Rust, using fast `HashSet<i64>` / `HashSet<String>` paths with a
    /// Python `set` fallback for arbitrary hashable keys (UUID, Decimal, tuple, etc.).
    #[pyfunction]
    pub fn extract_unique_nonnull_attr<'py>(
        py: Python<'py>,
        objs: &Bound<'py, PyAny>,
        attr_name: &Bound<'py, PyString>,
    ) -> PyResult<Bound<'py, PyList>> {
        let attr_key = PyString::intern(py, attr_name.to_str()?);
        let attr_key_ptr = attr_key.as_ptr();
        let py_none_ptr = py.None().as_ptr();

        let objs_list = collect_items_list(py, objs)?;
        let n = objs_list.len();
        let out = PyList::empty(py);
        if n == 0 {
            return Ok(out);
        }

        let mut seen = FastKeySet::Empty;
        for idx in 0..n {
            let obj_ptr = unsafe { ffi::PyList_GET_ITEM(objs_list.as_ptr(), idx as isize) };
            let val = unsafe { get_instance_attr_owned(py, obj_ptr, attr_key_ptr)? };
            if val.as_ptr() == py_none_ptr {
                continue;
            }
            if seen.insert_and_check(py, &val, &out, n)?
                && unsafe { ffi::PyList_Append(out.as_ptr(), val.as_ptr()) } < 0
            {
                return Err(PyErr::fetch(py));
            }
        }

        Ok(out)
    }

    /// Validates that all extracted keys are exact `int` within `[int_min, int_max]` (when
    /// `is_int` is true) or exact `str` (when `is_int` is false), avoiding per-key Python loops.
    #[pyfunction]
    #[pyo3(signature = (keys, is_int, int_min=None, int_max=None))]
    pub fn validate_fast_prefetch_keys(
        keys: &Bound<'_, PyList>,
        is_int: bool,
        int_min: Option<i128>,
        int_max: Option<i128>,
    ) -> bool {
        let n = keys.len();
        if is_int {
            for idx in 0..n {
                let ptr = unsafe { ffi::PyList_GET_ITEM(keys.as_ptr(), idx as isize) };
                if unsafe { ffi::PyLong_CheckExact(ptr) } == 0 {
                    return false;
                }
                if int_min.is_some() || int_max.is_some() {
                    let Some(v) = (unsafe { extract_exact_i64(ptr) }) else {
                        return false;
                    };
                    let v128 = i128::from(v);
                    if let Some(lo) = int_min
                        && v128 < lo
                    {
                        return false;
                    }
                    if let Some(hi) = int_max
                        && v128 > hi
                    {
                        return false;
                    }
                }
            }
            true
        } else {
            for idx in 0..n {
                let ptr = unsafe { ffi::PyList_GET_ITEM(keys.as_ptr(), idx as isize) };
                if unsafe { ffi::PyUnicode_CheckExact(ptr) } == 0 {
                    return false;
                }
            }
            true
        }
    }

    /// Ensures `_prefetched_objects_cache` dict exists on every model instance in `objs`.
    #[pyfunction]
    pub fn ensure_prefetched_caches(py: Python<'_>, objs: &Bound<'_, PyList>) -> PyResult<()> {
        let n = objs.len();
        if n == 0 {
            return Ok(());
        }
        let key_pc = PyString::intern(py, "_prefetched_objects_cache");
        let key_pc_ptr = key_pc.as_ptr();
        let py_none_ptr = py.None().as_ptr();

        for idx in 0..n {
            let obj_ptr = unsafe { ffi::PyList_GET_ITEM(objs.as_ptr(), idx as isize) };
            let inst_dict = unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
            if !inst_dict.is_null() {
                let existing = unsafe { ffi::PyDict_GetItemWithError(inst_dict, key_pc_ptr) };
                if !existing.is_null() && existing != py_none_ptr {
                    unsafe { ffi::Py_DECREF(inst_dict) };
                    continue;
                }
                if existing.is_null() && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                    unsafe { ffi::Py_DECREF(inst_dict) };
                    return Err(PyErr::fetch(py));
                }
                let new_pc = unsafe { ffi::PyDict_New() };
                if new_pc.is_null() {
                    unsafe { ffi::Py_DECREF(inst_dict) };
                    return Err(PyErr::fetch(py));
                }
                let rc = unsafe { ffi::PyDict_SetItem(inst_dict, key_pc_ptr, new_pc) };
                unsafe {
                    ffi::Py_DECREF(new_pc);
                    ffi::Py_DECREF(inst_dict);
                }
                if rc < 0 {
                    return Err(PyErr::fetch(py));
                }
            } else {
                unsafe { ffi::PyErr_Clear() };
                let existing = unsafe { ffi::PyObject_GetAttr(obj_ptr, key_pc_ptr) };
                if !existing.is_null() && existing != py_none_ptr {
                    unsafe { ffi::Py_DECREF(existing) };
                    continue;
                }
                if !existing.is_null() {
                    unsafe { ffi::Py_DECREF(existing) };
                } else {
                    unsafe { ffi::PyErr_Clear() };
                }
                let new_pc = unsafe { ffi::PyDict_New() };
                if new_pc.is_null() {
                    return Err(PyErr::fetch(py));
                }
                let rc = unsafe { ffi::PyObject_SetAttr(obj_ptr, key_pc_ptr, new_pc) };
                unsafe { ffi::Py_DECREF(new_pc) };
                if rc < 0 {
                    return Err(PyErr::fetch(py));
                }
            }
        }
        Ok(())
    }

    /// Partitions `instances` into `(uncached, already_objs)` in Rust without touching
    /// `ModelState.fields_cache` descriptor (avoids allocating empty `fields_cache` dicts).
    /// `mode`: 0 = `fields_cache[cache_key]`, 1 = `_prefetched_objects_cache[cache_key]`,
    /// 2 = `to_attr` (list or single value; `is_cached_property` controls dict-only check).
    #[pyfunction]
    #[pyo3(signature = (instances, mode, cache_key, is_cached_property=false, is_multi=false))]
    pub fn partition_uncached_prefetch<'py>(
        py: Python<'py>,
        instances: &Bound<'py, PyList>,
        mode: u8,
        cache_key: &Bound<'py, PyString>,
        is_cached_property: bool,
        is_multi: bool,
    ) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
        let n = instances.len();
        let uncached = PyList::empty(py);
        let already = PyList::empty(py);
        if n == 0 {
            return Ok((uncached, already));
        }

        let key_intern = PyString::intern(py, cache_key.to_str()?);
        let key_ptr = key_intern.as_ptr();
        let py_none_ptr = py.None().as_ptr();

        match mode {
            0 => {
                let key_state = PyString::intern(py, "_state");
                let key_fc = PyString::intern(py, "fields_cache");
                for idx in 0..n {
                    let obj_ptr = unsafe { ffi::PyList_GET_ITEM(instances.as_ptr(), idx as isize) };
                    let state = unsafe { get_instance_attr_owned(py, obj_ptr, key_state.as_ptr())? };
                    let state_dict =
                        unsafe { ffi::PyObject_GenericGetDict(state.as_ptr(), ptr::null_mut()) };
                    let mut found_cached = false;
                    if !state_dict.is_null() {
                        let fc_ptr =
                            unsafe { ffi::PyDict_GetItemWithError(state_dict, key_fc.as_ptr()) };
                        if !fc_ptr.is_null() && unsafe { ffi::PyDict_CheckExact(fc_ptr) } != 0 {
                            let val_ptr =
                                unsafe { ffi::PyDict_GetItemWithError(fc_ptr, key_ptr) };
                            if !val_ptr.is_null() {
                                found_cached = true;
                                if val_ptr != py_none_ptr
                                    && unsafe { ffi::PyList_Append(already.as_ptr(), val_ptr) } < 0
                                {
                                    unsafe { ffi::Py_DECREF(state_dict) };
                                    return Err(PyErr::fetch(py));
                                }
                            } else if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                                unsafe { ffi::Py_DECREF(state_dict) };
                                return Err(PyErr::fetch(py));
                            }
                        } else if fc_ptr.is_null() && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                            unsafe { ffi::Py_DECREF(state_dict) };
                            return Err(PyErr::fetch(py));
                        }
                        unsafe { ffi::Py_DECREF(state_dict) };
                    } else {
                        unsafe { ffi::PyErr_Clear() };
                    }
                    if !found_cached && unsafe { ffi::PyList_Append(uncached.as_ptr(), obj_ptr) } < 0
                    {
                        return Err(PyErr::fetch(py));
                    }
                }
            }
            1 => {
                let key_pc = PyString::intern(py, "_prefetched_objects_cache");
                let key_rc = PyString::intern(py, "_result_cache");
                for idx in 0..n {
                    let obj_ptr = unsafe { ffi::PyList_GET_ITEM(instances.as_ptr(), idx as isize) };
                    let inst_dict =
                        unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
                    let mut cached_qs_opt: Option<Bound<'py, PyAny>> = None;
                    if !inst_dict.is_null() {
                        let pc_ptr =
                            unsafe { ffi::PyDict_GetItemWithError(inst_dict, key_pc.as_ptr()) };
                        if !pc_ptr.is_null()
                            && pc_ptr != py_none_ptr
                            && unsafe { ffi::PyDict_CheckExact(pc_ptr) } != 0
                        {
                            let qs_ptr =
                                unsafe { ffi::PyDict_GetItemWithError(pc_ptr, key_ptr) };
                            if !qs_ptr.is_null() {
                                unsafe { ffi::Py_INCREF(qs_ptr) };
                                cached_qs_opt = Some(unsafe { Bound::from_owned_ptr(py, qs_ptr) });
                            } else if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                                unsafe { ffi::Py_DECREF(inst_dict) };
                                return Err(PyErr::fetch(py));
                            }
                        } else if pc_ptr.is_null() && !unsafe { ffi::PyErr_Occurred() }.is_null() {
                            unsafe { ffi::Py_DECREF(inst_dict) };
                            return Err(PyErr::fetch(py));
                        }
                        unsafe { ffi::Py_DECREF(inst_dict) };
                    } else {
                        unsafe { ffi::PyErr_Clear() };
                    }
                    if let Some(cached_qs) = cached_qs_opt {
                        let rc_val = unsafe {
                            get_instance_attr_owned(py, cached_qs.as_ptr(), key_rc.as_ptr())?
                        };
                        if rc_val.as_ptr() != py_none_ptr {
                            if let Ok(rc_list) = rc_val.cast::<PyList>() {
                                for j in 0..rc_list.len() {
                                    let item =
                                        unsafe { ffi::PyList_GET_ITEM(rc_list.as_ptr(), j as isize) };
                                    if unsafe { ffi::PyList_Append(already.as_ptr(), item) } < 0 {
                                        return Err(PyErr::fetch(py));
                                    }
                                }
                            } else {
                                for item in rc_val.try_iter()? {
                                    already.append(item?)?;
                                }
                            }
                        } else {
                            for item in cached_qs.try_iter()? {
                                already.append(item?)?;
                            }
                        }
                    } else if unsafe { ffi::PyList_Append(uncached.as_ptr(), obj_ptr) } < 0 {
                        return Err(PyErr::fetch(py));
                    }
                }
            }
            _ => {
                for idx in 0..n {
                    let obj_ptr = unsafe { ffi::PyList_GET_ITEM(instances.as_ptr(), idx as isize) };
                    let inst_dict =
                        unsafe { ffi::PyObject_GenericGetDict(obj_ptr, ptr::null_mut()) };
                    let mut cached_val_opt: Option<Bound<'py, PyAny>> = None;
                    if !inst_dict.is_null() {
                        let val_ptr =
                            unsafe { ffi::PyDict_GetItemWithError(inst_dict, key_ptr) };
                        if !val_ptr.is_null() {
                            unsafe { ffi::Py_INCREF(val_ptr) };
                            cached_val_opt = Some(unsafe { Bound::from_owned_ptr(py, val_ptr) });
                        } else if !unsafe { ffi::PyErr_Occurred() }.is_null() {
                            unsafe { ffi::Py_DECREF(inst_dict) };
                            return Err(PyErr::fetch(py));
                        }
                        unsafe { ffi::Py_DECREF(inst_dict) };
                    } else {
                        unsafe { ffi::PyErr_Clear() };
                    }
                    if cached_val_opt.is_none() && !is_cached_property {
                        let has = unsafe { ffi::PyObject_HasAttr(obj_ptr, key_ptr) };
                        if has == 1 {
                            let val_ptr = unsafe { ffi::PyObject_GetAttr(obj_ptr, key_ptr) };
                            if val_ptr.is_null() {
                                return Err(PyErr::fetch(py));
                            }
                            cached_val_opt = Some(unsafe { Bound::from_owned_ptr(py, val_ptr) });
                        }
                    }
                    if let Some(cached_val) = cached_val_opt {
                        if cached_val.as_ptr() != py_none_ptr {
                            if is_multi {
                                if let Ok(lst) = cached_val.cast::<PyList>() {
                                    for j in 0..lst.len() {
                                        let item =
                                            unsafe { ffi::PyList_GET_ITEM(lst.as_ptr(), j as isize) };
                                        if unsafe { ffi::PyList_Append(already.as_ptr(), item) } < 0
                                        {
                                            return Err(PyErr::fetch(py));
                                        }
                                    }
                                } else {
                                    already.append(cached_val)?;
                                }
                            } else {
                                already.append(cached_val)?;
                            }
                        }
                    } else if unsafe { ffi::PyList_Append(uncached.as_ptr(), obj_ptr) } < 0 {
                        return Err(PyErr::fetch(py));
                    }
                }
            }
        }

        Ok((uncached, already))
    }

    /// Groups `children` into per-parent buckets by `child_fk_attr` and attaches them to
    /// every `parent` in `parents` (either to `to_attr` or as evaluated `QuerySet` clones
    /// in `_prefetched_objects_cache[cache_name]`), optionally populating child back-links.
    #[pyfunction]
    #[pyo3(signature = (
        parents,
        children,
        parent_attr,
        child_fk_attr,
        cache_name,
        to_attr=None,
        queryset_factory_or_none=None,
        *,
        back_link_name=None,
        known_related_field=None,
        qs_cls=None,
        template_dict=None,
        base_plan=None,
        base_ops=None,
        filter_col=None,
        filter_join_key=None,
        op_filter_key=None,
        prepped_exact_by_key=None,
        copy_mutable_dicts=false
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn attach_prefetch_reverse_fk<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        children: &Bound<'py, PyAny>,
        parent_attr: &Bound<'py, PyString>,
        child_fk_attr: &Bound<'py, PyString>,
        cache_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
        queryset_factory_or_none: Option<&Bound<'py, PyAny>>,
        back_link_name: Option<&Bound<'py, PyString>>,
        known_related_field: Option<&Bound<'py, PyAny>>,
        qs_cls: Option<&Bound<'py, PyAny>>,
        template_dict: Option<&Bound<'py, PyDict>>,
        base_plan: Option<PyRef<'py, NativeQueryPlan>>,
        base_ops: Option<&Bound<'py, PyAny>>,
        filter_col: Option<&str>,
        filter_join_key: Option<&str>,
        op_filter_key: Option<&Bound<'py, PyString>>,
        prepped_exact_by_key: Option<&Bound<'py, PyDict>>,
        copy_mutable_dicts: bool,
    ) -> PyResult<()> {
        let parents_list = collect_items_list(py, parents)?;
        if parents_list.is_empty() {
            return Ok(());
        }
        let children_list = collect_items_list(py, children)?;
        let parent_attr_key = PyString::intern(py, parent_attr.to_str()?);
        let child_fk_key = PyString::intern(py, child_fk_attr.to_str()?);
        let py_none_ptr = py.None().as_ptr();

        let (parent_keys, unique_parents) =
            build_parent_uniqueness(py, &parents_list, parent_attr_key.as_ptr())?;

        let n_children = children_list.len();
        let mut bucket_index = FastKeyIndex::Empty;
        let mut buckets: Vec<Vec<Py<PyAny>>> = Vec::with_capacity(parents_list.len().min(n_children));

        for idx in 0..n_children {
            let child_ptr = unsafe { ffi::PyList_GET_ITEM(children_list.as_ptr(), idx as isize) };
            let fk_val = unsafe { get_instance_attr_owned(py, child_ptr, child_fk_key.as_ptr())? };
            if fk_val.as_ptr() == py_none_ptr {
                continue;
            }
            let (slot, is_new) =
                bucket_index.get_or_insert_slot(py, &fk_val, buckets.len(), parents_list.len())?;
            if is_new {
                buckets.push(Vec::with_capacity(4));
            }
            unsafe { ffi::Py_INCREF(child_ptr) };
            let child_owned = unsafe { Bound::from_owned_ptr(py, child_ptr) }.unbind();
            buckets[slot].push(child_owned);
        }

        attach_bucketed_relation(
            py,
            &parents_list,
            &parent_keys,
            unique_parents,
            bucket_index,
            buckets,
            cache_name,
            to_attr,
            queryset_factory_or_none,
            back_link_name,
            known_related_field,
            qs_cls,
            template_dict,
            base_plan,
            base_ops,
            filter_col,
            filter_join_key,
            op_filter_key,
            prepped_exact_by_key,
            copy_mutable_dicts,
        )
    }

    /// Indexes `targets` by `target_pk_attr` and attaches matched targets (or `None`) to each
    /// parent's `_state.fields_cache[field_name]` (or `to_attr`), optionally setting reverse O2O
    /// back-links on matched targets.
    #[pyfunction]
    #[pyo3(signature = (
        parents,
        targets,
        parent_fk_attr,
        target_pk_attr,
        field_name,
        to_attr=None,
        *,
        reverse_cache_name=None
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn attach_prefetch_forward_fk<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        targets: &Bound<'py, PyAny>,
        parent_fk_attr: &Bound<'py, PyString>,
        target_pk_attr: &Bound<'py, PyString>,
        field_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
        reverse_cache_name: Option<&Bound<'py, PyString>>,
    ) -> PyResult<()> {
        let parents_list = collect_items_list(py, parents)?;
        let n_parents = parents_list.len();
        if n_parents == 0 {
            return Ok(());
        }
        let targets_list = collect_items_list(py, targets)?;
        let n_targets = targets_list.len();

        let parent_fk_key = PyString::intern(py, parent_fk_attr.to_str()?);
        let target_pk_key = PyString::intern(py, target_pk_attr.to_str()?);
        let field_name_key = PyString::intern(py, field_name.to_str()?);
        let to_attr_key = match to_attr {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };
        let rev_cache_key = match reverse_cache_name {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };

        let key_state = PyString::intern(py, "_state");
        let key_fc = PyString::intern(py, "fields_cache");
        let py_none = py.None();
        let py_none_ptr = py_none.as_ptr();

        let mut target_index = FastKeyIndex::Empty;
        let mut target_slots: Vec<Py<PyAny>> = Vec::with_capacity(n_targets);
        for idx in 0..n_targets {
            let t_ptr = unsafe { ffi::PyList_GET_ITEM(targets_list.as_ptr(), idx as isize) };
            let pk_val = unsafe { get_instance_attr_owned(py, t_ptr, target_pk_key.as_ptr())? };
            if pk_val.as_ptr() == py_none_ptr {
                continue;
            }
            let (_, is_new) =
                target_index.get_or_insert_slot(py, &pk_val, target_slots.len(), n_targets)?;
            if is_new {
                unsafe { ffi::Py_INCREF(t_ptr) };
                target_slots.push(unsafe { Bound::from_owned_ptr(py, t_ptr) }.unbind());
            }
        }

        let can_direct_to_attr = if let Some(ref ta) = to_attr_key {
            let first = parents_list.get_item(0)?;
            can_direct_set_to_attr(py, &first, ta)?
        } else {
            false
        };

        for idx in 0..n_parents {
            let parent_ptr = unsafe { ffi::PyList_GET_ITEM(parents_list.as_ptr(), idx as isize) };
            let fk_val =
                unsafe { get_instance_attr_owned(py, parent_ptr, parent_fk_key.as_ptr())? };
            let target_ptr: *mut ffi::PyObject = if fk_val.as_ptr() == py_none_ptr {
                py_none_ptr
            } else {
                match target_index.lookup(py, &fk_val)? {
                    Some(slot) => target_slots[slot].as_ptr(),
                    None => py_none_ptr,
                }
            };

            if let Some(ref ta) = to_attr_key {
                unsafe {
                    set_to_attr_val(py, parent_ptr, ta.as_ptr(), target_ptr, can_direct_to_attr)?;
                }
            } else {
                unsafe {
                    set_fields_cache_entry(
                        py,
                        parent_ptr,
                        key_state.as_ptr(),
                        key_fc.as_ptr(),
                        field_name_key.as_ptr(),
                        target_ptr,
                        true,
                    )?;
                    if target_ptr != py_none_ptr
                        && let Some(ref rc_key) = rev_cache_key
                    {
                        set_fields_cache_entry(
                            py,
                            target_ptr,
                            key_state.as_ptr(),
                            key_fc.as_ptr(),
                            rc_key.as_ptr(),
                            parent_ptr,
                            true,
                        )?;
                    }
                }
            }
        }

        Ok(())
    }

    /// Indexes `children` by `child_fk_attr` and attaches matched child (or `None` sentinel)
    /// to each parent's `_state.fields_cache[cache_name]` (or `to_attr`), optionally populating
    /// the child's forward FK cache entry back to the parent.
    #[pyfunction]
    #[pyo3(signature = (
        parents,
        children,
        parent_attr,
        child_fk_attr,
        cache_name,
        to_attr=None,
        *,
        child_back_link_name=None
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn attach_prefetch_reverse_o2o<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        children: &Bound<'py, PyAny>,
        parent_attr: &Bound<'py, PyString>,
        child_fk_attr: &Bound<'py, PyString>,
        cache_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
        child_back_link_name: Option<&Bound<'py, PyString>>,
    ) -> PyResult<()> {
        attach_prefetch_forward_fk(
            py,
            parents,
            children,
            parent_attr,
            child_fk_attr,
            cache_name,
            to_attr,
            child_back_link_name,
        )
    }

    /// Groups M2M children per parent in Rust and attaches evaluated `QuerySet` clones (or
    /// `to_attr` lists) to every parent.
    ///
    /// Supports three input modes:
    /// - `child_pk_attr` is `Some`: indexes `children` by `child_pk_attr`, iterates `(parent_id, child_id)`
    ///   `pair_rows` preserving exact order and multiplicity (including duplicate through rows).
    /// - `child_pk_attr` is `None` and `key_col_idx` is `None`: `children` and `pair_rows` are
    ///   parallel sequences where `pair_rows[i]` is the parent key for `children[i]`.
    /// - `child_pk_attr` is `None` and `key_col_idx` is `Some(col)`: `children` and `pair_rows`
    ///   are parallel sequences where `pair_rows[i][col]` is the parent key for `children[i]`.
    #[pyfunction]
    #[pyo3(signature = (
        parents,
        children,
        pair_rows,
        parent_attr,
        child_pk_attr,
        cache_name,
        to_attr=None,
        qs_cls=None,
        template_dict=None,
        *,
        key_col_idx=None,
        base_plan=None,
        base_ops=None,
        filter_col=None,
        filter_join_key=None,
        op_filter_key=None,
        prepped_exact_by_key=None,
        copy_mutable_dicts=false
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn attach_prefetch_m2m<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        children: &Bound<'py, PyAny>,
        pair_rows: &Bound<'py, PyAny>,
        parent_attr: &Bound<'py, PyString>,
        child_pk_attr: Option<&Bound<'py, PyString>>,
        cache_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
        qs_cls: Option<&Bound<'py, PyAny>>,
        template_dict: Option<&Bound<'py, PyDict>>,
        key_col_idx: Option<usize>,
        base_plan: Option<PyRef<'py, NativeQueryPlan>>,
        base_ops: Option<&Bound<'py, PyAny>>,
        filter_col: Option<&str>,
        filter_join_key: Option<&str>,
        op_filter_key: Option<&Bound<'py, PyString>>,
        prepped_exact_by_key: Option<&Bound<'py, PyDict>>,
        copy_mutable_dicts: bool,
    ) -> PyResult<()> {
        let parents_list = collect_items_list(py, parents)?;
        if parents_list.is_empty() {
            return Ok(());
        }
        let children_list = collect_items_list(py, children)?;
        let pairs_list = collect_items_list(py, pair_rows)?;
        let parent_attr_key = PyString::intern(py, parent_attr.to_str()?);
        let py_none_ptr = py.None().as_ptr();

        let (parent_keys, unique_parents) =
            build_parent_uniqueness(py, &parents_list, parent_attr_key.as_ptr())?;

        let mut bucket_index = FastKeyIndex::Empty;
        let mut buckets: Vec<Vec<Py<PyAny>>> =
            Vec::with_capacity(parents_list.len().min(pairs_list.len()));

        if let Some(cpk_attr) = child_pk_attr {
            let child_pk_key = PyString::intern(py, cpk_attr.to_str()?);
            let n_children = children_list.len();
            let mut child_index = FastKeyIndex::Empty;
            let mut child_slots: Vec<Py<PyAny>> = Vec::with_capacity(n_children);
            for idx in 0..n_children {
                let c_ptr = unsafe { ffi::PyList_GET_ITEM(children_list.as_ptr(), idx as isize) };
                let cpk = unsafe { get_instance_attr_owned(py, c_ptr, child_pk_key.as_ptr())? };
                if cpk.as_ptr() == py_none_ptr {
                    continue;
                }
                let (_, is_new) =
                    child_index.get_or_insert_slot(py, &cpk, child_slots.len(), n_children)?;
                if is_new {
                    unsafe { ffi::Py_INCREF(c_ptr) };
                    child_slots.push(unsafe { Bound::from_owned_ptr(py, c_ptr) }.unbind());
                }
            }

            let n_pairs = pairs_list.len();
            for idx in 0..n_pairs {
                let pair_bound = pairs_list.get_item(idx)?;
                let (pid_bound, cid_bound) = if let Ok(tup) = pair_bound.cast::<PyTuple>() {
                    if tup.len() < 2 {
                        return Err(PyValueError::new_err(
                            "pair_rows items must have at least 2 elements (parent_id, child_id)",
                        ));
                    }
                    (tup.get_item(0)?, tup.get_item(1)?)
                } else {
                    (pair_bound.get_item(0)?, pair_bound.get_item(1)?)
                };
                if pid_bound.as_ptr() == py_none_ptr || cid_bound.as_ptr() == py_none_ptr {
                    continue;
                }
                if let Some(c_slot) = child_index.lookup(py, &cid_bound)? {
                    let (b_slot, is_new) = bucket_index.get_or_insert_slot(
                        py,
                        &pid_bound,
                        buckets.len(),
                        parents_list.len(),
                    )?;
                    if is_new {
                        buckets.push(Vec::with_capacity(4));
                    }
                    buckets[b_slot].push(child_slots[c_slot].clone_ref(py));
                }
            }
        } else {
            let n_items = children_list.len().min(pairs_list.len());
            if let Some(col_idx) = key_col_idx {
                for idx in 0..n_items {
                    let child_ptr =
                        unsafe { ffi::PyList_GET_ITEM(children_list.as_ptr(), idx as isize) };
                    let row_ptr =
                        unsafe { ffi::PyList_GET_ITEM(pairs_list.as_ptr(), idx as isize) };
                    let key_bound: Bound<'py, PyAny> =
                        if unsafe { ffi::PyTuple_CheckExact(row_ptr) } != 0 {
                            let len = unsafe { ffi::PyTuple_GET_SIZE(row_ptr) } as usize;
                            if col_idx >= len {
                                return Err(PyValueError::new_err("key_col_idx out of bounds"));
                            }
                            let k_ptr =
                                unsafe { ffi::PyTuple_GET_ITEM(row_ptr, col_idx as isize) };
                            unsafe {
                                ffi::Py_INCREF(k_ptr);
                                Bound::from_owned_ptr(py, k_ptr)
                            }
                        } else {
                            let row_bound = unsafe { Bound::from_borrowed_ptr(py, row_ptr) };
                            row_bound.get_item(col_idx)?
                        };
                    if key_bound.as_ptr() == py_none_ptr {
                        continue;
                    }
                    let (slot, is_new) = bucket_index.get_or_insert_slot(
                        py,
                        &key_bound,
                        buckets.len(),
                        parents_list.len(),
                    )?;
                    if is_new {
                        buckets.push(Vec::with_capacity(4));
                    }
                    unsafe { ffi::Py_INCREF(child_ptr) };
                    buckets[slot].push(unsafe { Bound::from_owned_ptr(py, child_ptr) }.unbind());
                }
            } else {
                for idx in 0..n_items {
                    let child_ptr =
                        unsafe { ffi::PyList_GET_ITEM(children_list.as_ptr(), idx as isize) };
                    let key_ptr =
                        unsafe { ffi::PyList_GET_ITEM(pairs_list.as_ptr(), idx as isize) };
                    if key_ptr == py_none_ptr {
                        continue;
                    }
                    let key_bound = unsafe { Bound::from_borrowed_ptr(py, key_ptr) };
                    let (slot, is_new) = bucket_index.get_or_insert_slot(
                        py,
                        &key_bound,
                        buckets.len(),
                        parents_list.len(),
                    )?;
                    if is_new {
                        buckets.push(Vec::with_capacity(4));
                    }
                    unsafe { ffi::Py_INCREF(child_ptr) };
                    buckets[slot].push(unsafe { Bound::from_owned_ptr(py, child_ptr) }.unbind());
                }
            }
        }

        attach_bucketed_relation(
            py,
            &parents_list,
            &parent_keys,
            unique_parents,
            bucket_index,
            buckets,
            cache_name,
            to_attr,
            None,
            None,
            None,
            qs_cls,
            template_dict,
            base_plan,
            base_ops,
            filter_col,
            filter_join_key,
            op_filter_key,
            prepped_exact_by_key,
            copy_mutable_dicts,
        )
    }

    #[inline]
    unsafe fn py_obj_to_utf8_string(
        py: Python<'_>,
        ptr: *mut ffi::PyObject,
    ) -> PyResult<String> {
        if let Some(sv) = unsafe { extract_exact_str(ptr) } {
            return Ok(sv.to_owned());
        }
        let s_ptr = unsafe { ffi::PyObject_Str(ptr) };
        if s_ptr.is_null() {
            return Err(PyErr::fetch(py));
        }
        let s_bound = unsafe { Bound::from_owned_ptr(py, s_ptr) };
        let mut size: ffi::Py_ssize_t = 0;
        let data = unsafe { ffi::PyUnicode_AsUTF8AndSize(s_bound.as_ptr(), &mut size) };
        if data.is_null() {
            return Err(PyErr::fetch(py));
        }
        let slice = unsafe { std::slice::from_raw_parts(data as *const u8, size as usize) };
        let out = std::str::from_utf8(slice)
            .map_err(|e| PyValueError::new_err(format!("invalid UTF-8 key: {e}")))?
            .to_owned();
        Ok(out)
    }

    /// Groups `parents` by `ct_attname` preserving first-seen `ct_id` order and
    /// deduplicating non-`None` `fk_field` values within each group.
    ///
    /// Returns a list of `(ct_id, unique_fk_vals, sample_parent)` tuples.
    /// When `ct_attname` is `None` on a parent, `fk_field` is not accessed
    /// (preventing spurious deferred-field database queries).
    #[pyfunction]
    pub fn extract_gfk_groups<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        ct_attname: &Bound<'py, PyString>,
        fk_field: &Bound<'py, PyString>,
    ) -> PyResult<Bound<'py, PyList>> {
        let parents_list = collect_items_list(py, parents)?;
        let n_parents = parents_list.len();
        let out = PyList::empty(py);
        if n_parents == 0 {
            return Ok(out);
        }

        let ct_key = PyString::intern(py, ct_attname.to_str()?);
        let fk_key = PyString::intern(py, fk_field.to_str()?);
        let py_none_ptr = py.None().as_ptr();

        let mut ct_index = FastKeyIndex::Empty;
        let mut ct_objs: Vec<Py<PyAny>> = Vec::new();
        let mut sample_parents: Vec<Py<PyAny>> = Vec::new();
        let mut fk_sets: Vec<FastKeySet<'py>> = Vec::new();
        let mut fk_lists: Vec<Bound<'py, PyList>> = Vec::new();

        for idx in 0..n_parents {
            let parent_ptr = unsafe { ffi::PyList_GET_ITEM(parents_list.as_ptr(), idx as isize) };
            let ct_val = unsafe { get_instance_attr_owned(py, parent_ptr, ct_key.as_ptr())? };
            if ct_val.as_ptr() == py_none_ptr {
                continue;
            }
            let fk_val = unsafe { get_instance_attr_owned(py, parent_ptr, fk_key.as_ptr())? };
            if fk_val.as_ptr() == py_none_ptr {
                continue;
            }
            let (slot, is_new) =
                ct_index.get_or_insert_slot(py, &ct_val, ct_objs.len(), 8)?;
            if is_new {
                ct_objs.push(ct_val.unbind());
                unsafe { ffi::Py_INCREF(parent_ptr) };
                sample_parents.push(unsafe { Bound::from_owned_ptr(py, parent_ptr) }.unbind());
                fk_sets.push(FastKeySet::Empty);
                fk_lists.push(PyList::empty(py));
            }
            let inserted =
                fk_sets[slot].insert_and_check(py, &fk_val, &fk_lists[slot], n_parents)?;
            if inserted {
                fk_lists[slot].append(&fk_val)?;
            }
        }

        for slot in 0..ct_objs.len() {
            let tup = PyTuple::new(
                py,
                [
                    ct_objs[slot].bind(py).as_any(),
                    fk_lists[slot].as_any(),
                    sample_parents[slot].bind(py).as_any(),
                ],
            )?;
            out.append(tup)?;
        }

        Ok(out)
    }

    enum GfkTargetBucket {
        Empty,
        Int(HashMap<i64, Py<PyAny>>),
        Str(HashMap<String, Py<PyAny>>),
    }

    impl GfkTargetBucket {
        fn insert_target(
            &mut self,
            py: Python<'_>,
            pk_val: &Bound<'_, PyAny>,
            target_ptr: *mut ffi::PyObject,
            cap_hint: usize,
        ) -> PyResult<()> {
            let pk_ptr = pk_val.as_ptr();
            match self {
                GfkTargetBucket::Empty => {
                    if let Some(iv) = unsafe { extract_exact_i64(pk_ptr) } {
                        let mut map = HashMap::with_capacity(cap_hint);
                        unsafe { ffi::Py_INCREF(target_ptr) };
                        let owned = unsafe { Bound::from_owned_ptr(py, target_ptr) }.unbind();
                        map.insert(iv, owned);
                        *self = GfkTargetBucket::Int(map);
                    } else {
                        let key_str = unsafe { py_obj_to_utf8_string(py, pk_ptr)? };
                        let mut map = HashMap::with_capacity(cap_hint);
                        unsafe { ffi::Py_INCREF(target_ptr) };
                        let owned = unsafe { Bound::from_owned_ptr(py, target_ptr) }.unbind();
                        map.insert(key_str, owned);
                        *self = GfkTargetBucket::Str(map);
                    }
                    Ok(())
                }
                GfkTargetBucket::Int(map) => {
                    if let Some(iv) = unsafe { extract_exact_i64(pk_ptr) } {
                        map.entry(iv).or_insert_with(|| {
                            unsafe { ffi::Py_INCREF(target_ptr) };
                            unsafe { Bound::from_owned_ptr(py, target_ptr) }.unbind()
                        });
                        return Ok(());
                    }
                    let old_map = std::mem::take(map);
                    let mut str_map: HashMap<String, Py<PyAny>> =
                        HashMap::with_capacity(old_map.len() + 1);
                    for (k, v) in old_map {
                        str_map.insert(k.to_string(), v);
                    }
                    let key_str = unsafe { py_obj_to_utf8_string(py, pk_ptr)? };
                    str_map.entry(key_str).or_insert_with(|| {
                        unsafe { ffi::Py_INCREF(target_ptr) };
                        unsafe { Bound::from_owned_ptr(py, target_ptr) }.unbind()
                    });
                    *self = GfkTargetBucket::Str(str_map);
                    Ok(())
                }
                GfkTargetBucket::Str(map) => {
                    let key_str = unsafe { py_obj_to_utf8_string(py, pk_ptr)? };
                    map.entry(key_str).or_insert_with(|| {
                        unsafe { ffi::Py_INCREF(target_ptr) };
                        unsafe { Bound::from_owned_ptr(py, target_ptr) }.unbind()
                    });
                    Ok(())
                }
            }
        }

        fn lookup_target(
            &self,
            py: Python<'_>,
            fk_val: &Bound<'_, PyAny>,
        ) -> PyResult<Option<*mut ffi::PyObject>> {
            let fk_ptr = fk_val.as_ptr();
            match self {
                GfkTargetBucket::Empty => Ok(None),
                GfkTargetBucket::Int(map) => {
                    if let Some(iv) = unsafe { extract_exact_i64(fk_ptr) } {
                        return Ok(map.get(&iv).map(Py::as_ptr));
                    }
                    if let Some(sv) = unsafe { extract_exact_str(fk_ptr) } {
                        return Ok(parse_canonical_i64(sv).and_then(|iv| map.get(&iv)).map(Py::as_ptr));
                    }
                    let s = unsafe { py_obj_to_utf8_string(py, fk_ptr)? };
                    Ok(parse_canonical_i64(&s).and_then(|iv| map.get(&iv)).map(Py::as_ptr))
                }
                GfkTargetBucket::Str(map) => {
                    if let Some(sv) = unsafe { extract_exact_str(fk_ptr) } {
                        return Ok(map.get(sv).map(Py::as_ptr));
                    }
                    let s = unsafe { py_obj_to_utf8_string(py, fk_ptr)? };
                    Ok(map.get(&s).map(Py::as_ptr))
                }
            }
        }
    }

    /// Indexes multi-`ContentType` target objects by `(ct_id, pk)` and attaches matched
    /// targets (or `None`) to every parent's `_state.fields_cache[field_name]` (or `to_attr`).
    ///
    /// `targets_by_ct` is an iterable of `(ct_id, pk_attname, target_objs)` triples.
    #[pyfunction]
    #[pyo3(signature = (
        parents,
        targets_by_ct,
        ct_attname,
        fk_field,
        field_name,
        to_attr=None
    ))]
    #[allow(clippy::too_many_arguments)]
    pub fn attach_prefetch_gfk<'py>(
        py: Python<'py>,
        parents: &Bound<'py, PyAny>,
        targets_by_ct: &Bound<'py, PyAny>,
        ct_attname: &Bound<'py, PyString>,
        fk_field: &Bound<'py, PyString>,
        field_name: &Bound<'py, PyString>,
        to_attr: Option<&Bound<'py, PyString>>,
    ) -> PyResult<()> {
        let parents_list = collect_items_list(py, parents)?;
        let n_parents = parents_list.len();
        if n_parents == 0 {
            return Ok(());
        }

        let ct_key = PyString::intern(py, ct_attname.to_str()?);
        let fk_key = PyString::intern(py, fk_field.to_str()?);
        let field_name_key = PyString::intern(py, field_name.to_str()?);
        let to_attr_key = match to_attr {
            Some(s) => Some(PyString::intern(py, s.to_str()?)),
            None => None,
        };
        let key_state = PyString::intern(py, "_state");
        let key_fc = PyString::intern(py, "fields_cache");
        let py_none = py.None();
        let py_none_ptr = py_none.as_ptr();

        let mut ct_index = FastKeyIndex::Empty;
        let mut ct_buckets: Vec<GfkTargetBucket> = Vec::new();

        for entry_res in targets_by_ct.try_iter()? {
            let entry = entry_res?;
            let (ct_obj, pk_attr_any, objs_any) = if let Ok(tup) = entry.cast::<PyTuple>() {
                if tup.len() != 3 {
                    return Err(PyValueError::new_err(
                        "targets_by_ct items must be 3-tuples (ct_id, pk_attname, objs)",
                    ));
                }
                (tup.get_item(0)?, tup.get_item(1)?, tup.get_item(2)?)
            } else {
                (entry.get_item(0)?, entry.get_item(1)?, entry.get_item(2)?)
            };
            if ct_obj.as_ptr() == py_none_ptr {
                continue;
            }
            let pk_attr_str = pk_attr_any.cast::<PyString>()?;
            let pk_key = PyString::intern(py, pk_attr_str.to_str()?);
            let objs_list = collect_items_list(py, &objs_any)?;
            let n_objs = objs_list.len();
            if n_objs == 0 {
                continue;
            }
            let (slot, is_new) =
                ct_index.get_or_insert_slot(py, &ct_obj, ct_buckets.len(), 8)?;
            if is_new {
                ct_buckets.push(GfkTargetBucket::Empty);
            }
            let bucket = &mut ct_buckets[slot];
            for j in 0..n_objs {
                let t_ptr = unsafe { ffi::PyList_GET_ITEM(objs_list.as_ptr(), j as isize) };
                let pk_val = unsafe { get_instance_attr_owned(py, t_ptr, pk_key.as_ptr())? };
                if pk_val.as_ptr() == py_none_ptr {
                    continue;
                }
                let pk_val = if pk_val.is_instance_of::<PyDateTime>() {
                    let target = objs_list.get_item(j)?;
                    target
                        .getattr(intern!(py, "_meta"))?
                        .getattr(intern!(py, "pk"))?
                        .call_method1(intern!(py, "value_to_string"), (&target,))?
                } else {
                    pk_val
                };
                bucket.insert_target(py, &pk_val, t_ptr, n_objs)?;
            }
        }

        let can_direct_to_attr = if let Some(ref ta) = to_attr_key {
            let first = parents_list.get_item(0)?;
            can_direct_set_to_attr(py, &first, ta)?
        } else {
            false
        };

        for idx in 0..n_parents {
            let parent_ptr = unsafe { ffi::PyList_GET_ITEM(parents_list.as_ptr(), idx as isize) };
            let ct_val = unsafe { get_instance_attr_owned(py, parent_ptr, ct_key.as_ptr())? };
            let target_ptr: *mut ffi::PyObject = if ct_val.as_ptr() == py_none_ptr {
                py_none_ptr
            } else {
                let fk_val = unsafe { get_instance_attr_owned(py, parent_ptr, fk_key.as_ptr())? };
                if fk_val.as_ptr() == py_none_ptr {
                    py_none_ptr
                } else if let Some(slot) = ct_index.lookup(py, &ct_val)? {
                    ct_buckets[slot]
                        .lookup_target(py, &fk_val)?
                        .unwrap_or(py_none_ptr)
                } else {
                    py_none_ptr
                }
            };

            if let Some(ref ta) = to_attr_key {
                unsafe {
                    set_to_attr_val(py, parent_ptr, ta.as_ptr(), target_ptr, can_direct_to_attr)?;
                }
            } else {
                unsafe {
                    set_fields_cache_entry(
                        py,
                        parent_ptr,
                        key_state.as_ptr(),
                        key_fc.as_ptr(),
                        field_name_key.as_ptr(),
                        target_ptr,
                        true,
                    )?;
                }
            }
        }

        Ok(())
    }

    pub fn register_fast_prefetch(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(extract_unique_nonnull_attr, m)?)?;
        m.add_function(wrap_pyfunction!(validate_fast_prefetch_keys, m)?)?;
        m.add_function(wrap_pyfunction!(ensure_prefetched_caches, m)?)?;
        m.add_function(wrap_pyfunction!(partition_uncached_prefetch, m)?)?;
        m.add_function(wrap_pyfunction!(attach_prefetch_reverse_fk, m)?)?;
        m.add_function(wrap_pyfunction!(attach_prefetch_forward_fk, m)?)?;
        m.add_function(wrap_pyfunction!(attach_prefetch_reverse_o2o, m)?)?;
        m.add_function(wrap_pyfunction!(attach_prefetch_m2m, m)?)?;
        m.add_function(wrap_pyfunction!(extract_gfk_groups, m)?)?;
        m.add_function(wrap_pyfunction!(attach_prefetch_gfk, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dedup_preserves_first_seen_order_and_drops_none() {
        let input = vec![Some(3), None, Some(1), Some(3), Some(2), None, Some(1)];
        assert_eq!(dedup_nonnull_order_preserving(&input), vec![3, 1, 2]);
    }

    #[test]
    fn group_reverse_fk_preserves_order_and_conservation() {
        let children = vec![
            (Some(10), "a1"),
            (Some(20), "b1"),
            (None, "orphan"),
            (Some(10), "a2"),
            (Some(10), "a3"),
        ];
        let buckets = group_reverse_fk_buckets(&children);
        assert_eq!(buckets.get(&10), Some(&vec!["a1", "a2", "a3"]));
        assert_eq!(buckets.get(&20), Some(&vec!["b1"]));
        assert_eq!(buckets.get(&30), None);
        let total: usize = buckets.values().map(Vec::len).sum();
        assert_eq!(total, 4);
    }

    #[test]
    fn index_targets_keeps_first_seen() {
        let targets = vec![(Some(1), "first"), (None, "skip"), (Some(1), "second"), (Some(2), "two")];
        let idx = index_targets_first_seen(&targets);
        assert_eq!(idx.get(&1), Some(&"first"));
        assert_eq!(idx.get(&2), Some(&"two"));
        assert_eq!(idx.len(), 2);
    }

    #[test]
    fn m2m_pair_buckets_preserve_order_and_duplicate_pairs() {
        let children = vec![(Some("c1"), 101), (Some("c2"), 202)];
        let pairs = vec![
            (Some(1), Some("c2")),
            (Some(1), Some("c1")),
            (Some(1), Some("c2")),
            (Some(2), Some("missing")),
            (None, Some("c1")),
        ];
        let buckets = group_m2m_pair_buckets(&children, &pairs);
        assert_eq!(buckets.get(&1), Some(&vec![202, 101, 202]));
        assert_eq!(buckets.get(&2), None);
    }

    #[test]
    fn parse_canonical_i64_checks_strict_formatting() {
        assert_eq!(parse_canonical_i64("0"), Some(0));
        assert_eq!(parse_canonical_i64("42"), Some(42));
        assert_eq!(parse_canonical_i64("-7"), Some(-7));
        assert_eq!(parse_canonical_i64("-9223372036854775808"), Some(i64::MIN));
        assert_eq!(parse_canonical_i64("9223372036854775807"), Some(i64::MAX));
        assert_eq!(parse_canonical_i64(""), None);
        assert_eq!(parse_canonical_i64("00"), None);
        assert_eq!(parse_canonical_i64("042"), None);
        assert_eq!(parse_canonical_i64("-0"), None);
        assert_eq!(parse_canonical_i64("-042"), None);
        assert_eq!(parse_canonical_i64("+42"), None);
        assert_eq!(parse_canonical_i64(" 42"), None);
        assert_eq!(parse_canonical_i64("not-an-int"), None);
        assert_eq!(parse_canonical_i64("99999999999999999999999"), None);
    }

    #[test]
    fn gfk_grouping_and_resolution_preserve_order_and_handle_missing() {
        let parents = vec![
            (Some(10), Some("1")),
            (None, Some("1")),
            (Some(20), Some("a")),
            (Some(10), Some("1")),
            (Some(10), None),
            (Some(10), Some("2")),
            (Some(30), Some("9")),
            (Some(20), Some("missing")),
        ];
        let groups = group_gfk_keys(&parents);
        assert_eq!(
            groups,
            vec![
                (10, vec!["1", "2"]),
                (20, vec!["a", "missing"]),
                (30, vec!["9"]),
            ]
        );
        let targets = vec![
            (10, Some("1"), "book1"),
            (10, Some("1"), "book1_dup"),
            (20, Some("a"), "videoA"),
        ];
        let attached = resolve_gfk_attachments(&parents, &targets);
        assert_eq!(
            attached,
            vec![
                Some("book1"),
                None,
                Some("videoA"),
                Some("book1"),
                None,
                None,
                None,
                None,
            ]
        );
    }
}
