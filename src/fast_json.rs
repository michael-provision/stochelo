use std::collections::HashSet;

const INLINE_CYCLE_CAP: usize = 16;

pub fn is_valid_json_float(value: f64) -> bool {
    value.is_finite()
}

pub struct CycleGuard {
    inline: [usize; INLINE_CYCLE_CAP],
    inline_len: usize,
    overflow: Option<HashSet<usize>>,
}

impl Default for CycleGuard {
    fn default() -> Self {
        Self::new()
    }
}

impl CycleGuard {
    pub fn new() -> Self {
        Self {
            inline: [0; INLINE_CYCLE_CAP],
            inline_len: 0,
            overflow: None,
        }
    }

    #[inline]
    pub fn enter(&mut self, id: usize) -> bool {
        if let Some(set) = &mut self.overflow {
            return set.insert(id);
        }
        let slice = &self.inline[..self.inline_len];
        if slice.contains(&id) {
            return false;
        }
        if self.inline_len < INLINE_CYCLE_CAP {
            self.inline[self.inline_len] = id;
            self.inline_len += 1;
            return true;
        }
        let mut set = HashSet::with_capacity(INLINE_CYCLE_CAP * 2);
        for &existing in slice {
            set.insert(existing);
        }
        set.insert(id);
        self.overflow = Some(set);
        true
    }

    #[inline]
    pub fn exit(&mut self, id: usize) {
        if let Some(set) = &mut self.overflow {
            set.remove(&id);
            return;
        }
        if self.inline_len > 0 && self.inline[self.inline_len - 1] == id {
            self.inline_len -= 1;
            return;
        }
        if let Some(pos) = self.inline[..self.inline_len].iter().position(|&x| x == id) {
            self.inline_len -= 1;
            self.inline[pos] = self.inline[self.inline_len];
        }
    }

    #[inline]
    pub fn active_len(&self) -> usize {
        if let Some(set) = &self.overflow {
            set.len()
        } else {
            self.inline_len
        }
    }
}

#[cfg(feature = "python")]
pub mod py_fast_json {
    use pyo3::ffi;
    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::sync::PyOnceLock;
    use pyo3::types::{PyIterator, PyTuple};

    use super::{is_valid_json_float, CycleGuard};

    const FAST_RECURSION_LIMIT: usize = 64;

    static FORBIDDEN_JSON_TYPES: PyOnceLock<Py<PyTuple>> = PyOnceLock::new();

    fn get_forbidden_json_types<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyTuple>> {
        let cached = FORBIDDEN_JSON_TYPES.get_or_try_init(py, || -> PyResult<Py<PyTuple>> {
            let expr_mod = py.import("django.db.models.expressions")?;
            let query_mod = py.import("django.db.models.query")?;
            let base_expr = expr_mod.getattr("BaseExpression")?;
            let combinable = expr_mod.getattr("Combinable")?;
            let db_default = expr_mod.getattr("DatabaseDefault")?;
            let queryset = query_mod.getattr("QuerySet")?;
            Ok(PyTuple::new(py, [base_expr, combinable, queryset, db_default])?.unbind())
        })?;
        Ok(cached.bind(py))
    }

    fn is_forbidden_django_obj(py: Python<'_>, ptr: *mut ffi::PyObject) -> PyResult<bool> {
        let forbidden = get_forbidden_json_types(py)?;
        let rc = unsafe { ffi::PyObject_IsInstance(ptr, forbidden.as_ptr()) };
        if rc < 0 {
            Err(PyErr::fetch(py))
        } else {
            Ok(rc > 0)
        }
    }

    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    enum ExactOutcome {
        Valid,
        Invalid,
        HasNonExact,
    }

    #[inline]
    unsafe fn check_exact_key(ptr: *mut ffi::PyObject, strict_const: bool) -> ExactOutcome {
        unsafe {
            if ffi::PyUnicode_CheckExact(ptr) != 0 {
                return ExactOutcome::Valid;
            }
            if strict_const {
                return ExactOutcome::Invalid;
            }
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return ExactOutcome::Valid;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return if is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)) {
                    ExactOutcome::Valid
                } else {
                    ExactOutcome::Invalid
                };
            }
            if ffi::PyTuple_CheckExact(ptr) != 0 {
                return ExactOutcome::Invalid;
            }
            ExactOutcome::HasNonExact
        }
    }

    enum ExactFrame {
        List {
            ptr: *mut ffi::PyObject,
            idx: isize,
            len: isize,
            vid: usize,
        },
        Tuple {
            ptr: *mut ffi::PyObject,
            idx: isize,
            len: isize,
            vid: usize,
        },
        Dict {
            ptr: *mut ffi::PyObject,
            pos: isize,
            vid: usize,
        },
    }

    #[inline]
    unsafe fn push_exact_value(
        ptr: *mut ffi::PyObject,
        strict_const: bool,
        guard: &mut CycleGuard,
        stack: &mut Vec<ExactFrame>,
    ) -> ExactOutcome {
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return ExactOutcome::Valid;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return if is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)) {
                    ExactOutcome::Valid
                } else {
                    ExactOutcome::Invalid
                };
            }
            if ffi::PyList_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                let len = ffi::PyList_GET_SIZE(ptr);
                if len == 0 {
                    guard.exit(vid);
                    return ExactOutcome::Valid;
                }
                stack.push(ExactFrame::List {
                    ptr,
                    idx: 0,
                    len,
                    vid,
                });
                return ExactOutcome::Valid;
            }
            if ffi::PyTuple_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                let len = ffi::PyTuple_GET_SIZE(ptr);
                if len == 0 {
                    guard.exit(vid);
                    return ExactOutcome::Valid;
                }
                stack.push(ExactFrame::Tuple {
                    ptr,
                    idx: 0,
                    len,
                    vid,
                });
                return ExactOutcome::Valid;
            }
            if ffi::PyDict_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                if ffi::PyDict_Size(ptr) == 0 {
                    guard.exit(vid);
                    return ExactOutcome::Valid;
                }
                stack.push(ExactFrame::Dict { ptr, pos: 0, vid });
                return ExactOutcome::Valid;
            }
            if strict_const {
                ExactOutcome::Invalid
            } else {
                ExactOutcome::HasNonExact
            }
        }
    }

    unsafe fn check_exact_iterative(
        root_ptr: *mut ffi::PyObject,
        strict_const: bool,
        guard: &mut CycleGuard,
    ) -> ExactOutcome {
        let mut stack: Vec<ExactFrame> = Vec::with_capacity(32);
        let init = unsafe { push_exact_value(root_ptr, strict_const, guard, &mut stack) };
        if init != ExactOutcome::Valid {
            return init;
        }
        while let Some(frame) = stack.last_mut() {
            match frame {
                ExactFrame::List { ptr, idx, len, vid } => {
                    if *idx >= *len {
                        let done_vid = *vid;
                        stack.pop();
                        guard.exit(done_vid);
                        continue;
                    }
                    let item = unsafe { ffi::PyList_GET_ITEM(*ptr, *idx) };
                    *idx += 1;
                    let res = unsafe { push_exact_value(item, strict_const, guard, &mut stack) };
                    if res != ExactOutcome::Valid {
                        for f in stack.drain(..).rev() {
                            match f {
                                ExactFrame::List { vid, .. }
                                | ExactFrame::Tuple { vid, .. }
                                | ExactFrame::Dict { vid, .. } => guard.exit(vid),
                            }
                        }
                        return res;
                    }
                }
                ExactFrame::Tuple { ptr, idx, len, vid } => {
                    if *idx >= *len {
                        let done_vid = *vid;
                        stack.pop();
                        guard.exit(done_vid);
                        continue;
                    }
                    let item = unsafe { ffi::PyTuple_GET_ITEM(*ptr, *idx) };
                    *idx += 1;
                    let res = unsafe { push_exact_value(item, strict_const, guard, &mut stack) };
                    if res != ExactOutcome::Valid {
                        for f in stack.drain(..).rev() {
                            match f {
                                ExactFrame::List { vid, .. }
                                | ExactFrame::Tuple { vid, .. }
                                | ExactFrame::Dict { vid, .. } => guard.exit(vid),
                            }
                        }
                        return res;
                    }
                }
                ExactFrame::Dict { ptr, pos, vid } => {
                    let mut key_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                    let mut val_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                    let has_next =
                        unsafe { ffi::PyDict_Next(*ptr, pos, &mut key_ptr, &mut val_ptr) };
                    if has_next == 0 {
                        let done_vid = *vid;
                        stack.pop();
                        guard.exit(done_vid);
                        continue;
                    }
                    let kres = unsafe { check_exact_key(key_ptr, strict_const) };
                    if kres != ExactOutcome::Valid {
                        for f in stack.drain(..).rev() {
                            match f {
                                ExactFrame::List { vid, .. }
                                | ExactFrame::Tuple { vid, .. }
                                | ExactFrame::Dict { vid, .. } => guard.exit(vid),
                            }
                        }
                        return kres;
                    }
                    let vres =
                        unsafe { push_exact_value(val_ptr, strict_const, guard, &mut stack) };
                    if vres != ExactOutcome::Valid {
                        for f in stack.drain(..).rev() {
                            match f {
                                ExactFrame::List { vid, .. }
                                | ExactFrame::Tuple { vid, .. }
                                | ExactFrame::Dict { vid, .. } => guard.exit(vid),
                            }
                        }
                        return vres;
                    }
                }
            }
        }
        ExactOutcome::Valid
    }

    unsafe fn check_exact_fast(
        ptr: *mut ffi::PyObject,
        strict_const: bool,
        guard: &mut CycleGuard,
        depth: usize,
    ) -> ExactOutcome {
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return ExactOutcome::Valid;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return if is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)) {
                    ExactOutcome::Valid
                } else {
                    ExactOutcome::Invalid
                };
            }
            if depth >= FAST_RECURSION_LIMIT {
                return check_exact_iterative(ptr, strict_const, guard);
            }
            if ffi::PyList_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                let len = ffi::PyList_GET_SIZE(ptr);
                let mut i = 0;
                while i < len {
                    let item = ffi::PyList_GET_ITEM(ptr, i);
                    let res = check_exact_fast(item, strict_const, guard, depth + 1);
                    if res != ExactOutcome::Valid {
                        guard.exit(vid);
                        return res;
                    }
                    i += 1;
                }
                guard.exit(vid);
                return ExactOutcome::Valid;
            }
            if ffi::PyTuple_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                let len = ffi::PyTuple_GET_SIZE(ptr);
                let mut i = 0;
                while i < len {
                    let item = ffi::PyTuple_GET_ITEM(ptr, i);
                    let res = check_exact_fast(item, strict_const, guard, depth + 1);
                    if res != ExactOutcome::Valid {
                        guard.exit(vid);
                        return res;
                    }
                    i += 1;
                }
                guard.exit(vid);
                return ExactOutcome::Valid;
            }
            if ffi::PyDict_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return ExactOutcome::Invalid;
                }
                let mut pos: isize = 0;
                let mut key_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                let mut val_ptr: *mut ffi::PyObject = std::ptr::null_mut();
                while ffi::PyDict_Next(ptr, &mut pos, &mut key_ptr, &mut val_ptr) != 0 {
                    let kres = check_exact_key(key_ptr, strict_const);
                    if kres != ExactOutcome::Valid {
                        guard.exit(vid);
                        return kres;
                    }
                    let vres = check_exact_fast(val_ptr, strict_const, guard, depth + 1);
                    if vres != ExactOutcome::Valid {
                        guard.exit(vid);
                        return vres;
                    }
                }
                guard.exit(vid);
                return ExactOutcome::Valid;
            }
            if strict_const {
                ExactOutcome::Invalid
            } else {
                ExactOutcome::HasNonExact
            }
        }
    }

    fn is_valid_json_key_general(py: Python<'_>, key: &Bound<'_, PyAny>) -> PyResult<bool> {
        let ptr = key.as_ptr();
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return Ok(true);
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return Ok(is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)));
            }
        }
        if is_forbidden_django_obj(py, ptr)? {
            return Ok(false);
        }
        unsafe {
            if ffi::PyUnicode_Check(ptr) != 0
                || ffi::PyLong_Check(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return Ok(true);
            }
            if ffi::PyFloat_Check(ptr) != 0 {
                let f = ffi::PyFloat_AsDouble(ptr);
                if f == -1.0 && PyErr::occurred(py) {
                    return Err(PyErr::fetch(py));
                }
                return Ok(is_valid_json_float(f));
            }
        }
        Ok(false)
    }

    enum GeneralFrame<'py> {
        Seq {
            iter: Bound<'py, PyIterator>,
            vid: usize,
        },
        DictItems {
            iter: Bound<'py, PyIterator>,
            vid: usize,
        },
    }

    fn push_general_value<'py>(
        py: Python<'py>,
        obj: Bound<'py, PyAny>,
        guard: &mut CycleGuard,
        stack: &mut Vec<GeneralFrame<'py>>,
    ) -> PyResult<bool> {
        let ptr = obj.as_ptr();
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return Ok(true);
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return Ok(is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)));
            }
            if ffi::PyList_CheckExact(ptr) != 0 || ffi::PyTuple_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return Ok(false);
                }
                let iter = obj.try_iter()?;
                stack.push(GeneralFrame::Seq { iter, vid });
                return Ok(true);
            }
            if ffi::PyDict_CheckExact(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return Ok(false);
                }
                let iter = obj.call_method0(intern!(py, "items"))?.try_iter()?;
                stack.push(GeneralFrame::DictItems { iter, vid });
                return Ok(true);
            }
        }
        if is_forbidden_django_obj(py, ptr)? {
            return Ok(false);
        }
        unsafe {
            if ffi::PyList_Check(ptr) != 0 || ffi::PyTuple_Check(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return Ok(false);
                }
                let iter = obj.try_iter()?;
                stack.push(GeneralFrame::Seq { iter, vid });
                return Ok(true);
            }
            if ffi::PyDict_Check(ptr) != 0 {
                let vid = ptr as usize;
                if !guard.enter(vid) {
                    return Ok(false);
                }
                let iter = obj.call_method0(intern!(py, "items"))?.try_iter()?;
                stack.push(GeneralFrame::DictItems { iter, vid });
                return Ok(true);
            }
            if ffi::PyUnicode_Check(ptr) != 0
                || ffi::PyLong_Check(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return Ok(true);
            }
            if ffi::PyFloat_Check(ptr) != 0 {
                let f = ffi::PyFloat_AsDouble(ptr);
                if f == -1.0 && PyErr::occurred(py) {
                    return Err(PyErr::fetch(py));
                }
                return Ok(is_valid_json_float(f));
            }
        }
        Ok(false)
    }

    fn check_general_iterative<'py>(
        py: Python<'py>,
        root: &Bound<'py, PyAny>,
    ) -> PyResult<bool> {
        let mut guard = CycleGuard::new();
        let mut stack: Vec<GeneralFrame<'py>> = Vec::with_capacity(16);
        if !push_general_value(py, root.clone(), &mut guard, &mut stack)? {
            return Ok(false);
        }
        while let Some(frame) = stack.last_mut() {
            match frame {
                GeneralFrame::Seq { iter, vid } => match iter.next() {
                    None => {
                        let done_vid = *vid;
                        stack.pop();
                        guard.exit(done_vid);
                    }
                    Some(Err(e)) => return Err(e),
                    Some(Ok(item)) => {
                        if !push_general_value(py, item, &mut guard, &mut stack)? {
                            return Ok(false);
                        }
                    }
                },
                GeneralFrame::DictItems { iter, vid } => match iter.next() {
                    None => {
                        let done_vid = *vid;
                        stack.pop();
                        guard.exit(done_vid);
                    }
                    Some(Err(e)) => return Err(e),
                    Some(Ok(pair)) => {
                        let (k, v): (Bound<'py, PyAny>, Bound<'py, PyAny>) =
                            if let Ok(tup) = pair.cast::<PyTuple>() {
                                if tup.len() == 2 {
                                    (tup.get_item(0)?, tup.get_item(1)?)
                                } else {
                                    pair.extract()?
                                }
                            } else {
                                pair.extract()?
                            };
                        if !is_valid_json_key_general(py, &k)? {
                            return Ok(false);
                        }
                        if !push_general_value(py, v, &mut guard, &mut stack)? {
                            return Ok(false);
                        }
                    }
                },
            }
        }
        Ok(true)
    }

    #[pyfunction]
    pub fn is_valid_json_value(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<bool> {
        let ptr = obj.as_ptr();
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return Ok(true);
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return Ok(is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr)));
            }
        }
        let mut guard = CycleGuard::new();
        match unsafe { check_exact_fast(ptr, false, &mut guard, 0) } {
            ExactOutcome::Valid => Ok(true),
            ExactOutcome::Invalid => Ok(false),
            ExactOutcome::HasNonExact => check_general_iterative(py, obj),
        }
    }

    #[pyfunction]
    pub fn is_valid_const_json(obj: &Bound<'_, PyAny>) -> bool {
        let ptr = obj.as_ptr();
        unsafe {
            if ffi::Py_IsNone(ptr) != 0
                || ffi::PyUnicode_CheckExact(ptr) != 0
                || ffi::PyLong_CheckExact(ptr) != 0
                || ffi::PyBool_Check(ptr) != 0
            {
                return true;
            }
            if ffi::PyFloat_CheckExact(ptr) != 0 {
                return is_valid_json_float(ffi::PyFloat_AS_DOUBLE(ptr));
            }
        }
        let mut guard = CycleGuard::new();
        unsafe { check_exact_fast(ptr, true, &mut guard, 0) == ExactOutcome::Valid }
    }

    pub fn register_fast_json(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(is_valid_json_value, m)?)?;
        m.add_function(wrap_pyfunction!(is_valid_const_json, m)?)?;
        Ok(())
    }
}

#[cfg(feature = "python")]
pub use py_fast_json::register_fast_json;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finite_float_validation() {
        assert!(is_valid_json_float(0.0));
        assert!(is_valid_json_float(-0.0));
        assert!(is_valid_json_float(3.14159));
        assert!(is_valid_json_float(f64::MAX));
        assert!(is_valid_json_float(f64::MIN));
        assert!(!is_valid_json_float(f64::NAN));
        assert!(!is_valid_json_float(f64::INFINITY));
        assert!(!is_valid_json_float(f64::NEG_INFINITY));
    }

    #[test]
    fn cycle_guard_inline_and_dag() {
        let mut g = CycleGuard::new();
        assert!(g.enter(10));
        assert!(g.enter(20));
        assert!(!g.enter(10));
        assert!(!g.enter(20));
        g.exit(20);
        // Shared DAG node can be re-entered after exiting.
        assert!(g.enter(20));
        g.exit(20);
        g.exit(10);
        assert_eq!(g.active_len(), 0);
    }

    #[test]
    fn cycle_guard_overflow_beyond_inline_cap() {
        let mut g = CycleGuard::new();
        for i in 1..=64 {
            assert!(g.enter(i));
        }
        assert_eq!(g.active_len(), 64);
        assert!(!g.enter(1));
        assert!(!g.enter(32));
        assert!(!g.enter(64));
        for i in (1..=64).rev() {
            g.exit(i);
        }
        assert_eq!(g.active_len(), 0);
        assert!(g.enter(1));
        g.exit(1);
    }
}
