use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum StdLookup {
    Exact = 0,
    IsNull = 1,
    In = 2,
    Gt = 3,
    Gte = 4,
    Lt = 5,
    Lte = 6,
    Range = 7,
    IExact = 8,
    Contains = 9,
    IContains = 10,
    StartsWith = 11,
    IStartsWith = 12,
    EndsWith = 13,
    IEndsWith = 14,
}

impl StdLookup {
    pub const fn bit(self) -> u32 {
        1u32 << (self as u32)
    }

    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "exact" => Some(Self::Exact),
            "isnull" => Some(Self::IsNull),
            "in" => Some(Self::In),
            "gt" => Some(Self::Gt),
            "gte" => Some(Self::Gte),
            "lt" => Some(Self::Lt),
            "lte" => Some(Self::Lte),
            "range" => Some(Self::Range),
            "iexact" => Some(Self::IExact),
            "contains" => Some(Self::Contains),
            "icontains" => Some(Self::IContains),
            "startswith" => Some(Self::StartsWith),
            "istartswith" => Some(Self::IStartsWith),
            "endswith" => Some(Self::EndsWith),
            "iendswith" => Some(Self::IEndsWith),
            _ => None,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Exact => "exact",
            Self::IsNull => "isnull",
            Self::In => "in",
            Self::Gt => "gt",
            Self::Gte => "gte",
            Self::Lt => "lt",
            Self::Lte => "lte",
            Self::Range => "range",
            Self::IExact => "iexact",
            Self::Contains => "contains",
            Self::IContains => "icontains",
            Self::StartsWith => "startswith",
            Self::IStartsWith => "istartswith",
            Self::EndsWith => "endswith",
            Self::IEndsWith => "iendswith",
        }
    }

    pub const fn is_text_lookup(self) -> bool {
        matches!(
            self,
            Self::IExact
                | Self::Contains
                | Self::IContains
                | Self::StartsWith
                | Self::IStartsWith
                | Self::EndsWith
                | Self::IEndsWith
        )
    }
}

pub const FIELD_FLAG_NULLABLE: u16 = 1 << 0;
pub const FIELD_FLAG_UUID: u16 = 1 << 1;
pub const FIELD_FLAG_FK: u16 = 1 << 2;
pub const FIELD_FLAG_FILE: u16 = 1 << 3;
pub const FIELD_FLAG_DATE: u16 = 1 << 4;
pub const FIELD_FLAG_DATETIME: u16 = 1 << 5;
pub const FIELD_FLAG_DECIMAL: u16 = 1 << 6;
pub const FIELD_FLAG_JSON: u16 = 1 << 7;
pub const FIELD_FLAG_PG_ARRAY: u16 = 1 << 8;
pub const FIELD_FLAG_BINARY: u16 = 1 << 9;

pub fn is_prohibited_filter_kwarg(key: &str) -> bool {
    key == "_connector" || key == "_negated"
}

pub fn lookup_allowed_by_mask(std_lookup_mask: u32, lookup: StdLookup) -> bool {
    (std_lookup_mask & lookup.bit()) != 0
}

#[allow(dead_code)]
pub fn split_lookup_parts(key: &str) -> Option<Vec<&str>> {
    if key.is_empty() {
        return None;
    }
    let parts: Vec<&str> = key.split("__").collect();
    if parts.iter().any(|p| p.is_empty()) {
        return None;
    }
    Some(parts)
}

#[allow(dead_code)]
pub fn fold_filter_nodes(nodes: Vec<crate::ir::FilterNode>, is_or: bool) -> Option<crate::ir::FilterNode> {
    let mut iter = nodes.into_iter();
    let first = iter.next()?;
    let combined = iter.fold(first, |acc, nxt| {
        if is_or {
            crate::ir::FilterNode::Or(Box::new(acc), Box::new(nxt))
        } else {
            crate::ir::FilterNode::And(Box::new(acc), Box::new(nxt))
        }
    });
    Some(combined)
}

#[allow(dead_code)]
pub fn build_local_nullable_map(cols: Vec<(String, bool)>) -> HashMap<String, bool> {
    let mut out = HashMap::with_capacity(cols.len());
    for (col, nullable) in cols {
        out.insert(col, nullable);
    }
    out
}

#[allow(dead_code)]
pub fn build_related_name_set(names: Vec<String>) -> HashSet<String> {
    names.into_iter().collect()
}

#[cfg(feature = "python")]
pub mod py_fast_filter {
    use std::collections::{HashMap, HashSet};
    use std::sync::atomic::{AtomicBool, Ordering};

    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple,
    };

    use super::{
        build_local_nullable_map, build_related_name_set, fold_filter_nodes,
        is_prohibited_filter_kwarg, lookup_allowed_by_mask, StdLookup, FIELD_FLAG_BINARY,
        FIELD_FLAG_DATE, FIELD_FLAG_DATETIME, FIELD_FLAG_DECIMAL, FIELD_FLAG_FILE, FIELD_FLAG_FK,
        FIELD_FLAG_JSON, FIELD_FLAG_NULLABLE, FIELD_FLAG_PG_ARRAY, FIELD_FLAG_UUID,
    };
    use crate::ir::{ColRef, FilterNode, JoinSpec, Lookup, SqlParam};

    const MAX_Q_DEPTH: usize = 64;
    const JOIN_EDGE_CACHE_MAX: usize = 256;

    pub struct FastFieldMeta {
        pub field_name: String,
        pub column: String,
        pub parent_join_key: Option<String>,
        pub fast_type_tag: u8,
        pub int_min: Option<i64>,
        pub int_max: Option<i64>,
        pub nullable: bool,
        pub is_uuid: bool,
        pub is_fk: bool,
        pub is_file: bool,
        pub is_date: bool,
        pub is_datetime: bool,
        pub is_decimal: bool,
        pub is_json: bool,
        pub is_pg_array: bool,
        pub is_binary: bool,
        pub fk_rel_model: Option<Py<PyAny>>,
        pub fk_target_att: Option<Py<PyString>>,
        pub fk_related_field_names: HashSet<String>,
        pub target_field: Py<PyAny>,
        pub field_dict: Py<PyDict>,
        pub class_lookups_fn: Option<Py<PyAny>>,
        pub expected_class_lookups: Option<Py<PyAny>>,
        pub std_lookup_mask: u32,
    }

    pub struct FastFkMeta {
        pub fk_name: String,
        pub fk_col: String,
        pub target_table: String,
        pub target_join_col: String,
        pub nullable: bool,
        pub parent_join_key: Option<String>,
        pub reverse_cache_name: Option<String>,
        pub target_model: Py<PyAny>,
        pub target_model_dict: Py<PyAny>,
        pub target_model_meta: Py<PyAny>,
        pub related_field_names: HashSet<String>,
    }

    #[pyclass(frozen)]
    pub struct RustSchemaMeta {
        pub table: String,
        pub is_mti: bool,
        pub local_nullable_by_col: HashMap<String, bool>,
        pub field_metas: Vec<FastFieldMeta>,
        pub field_indices: HashMap<String, usize>,
        pub forward_fks: HashMap<String, FastFkMeta>,
        pub join_edge_cls: Py<PyAny>,
        pub get_target_schema_fn: Py<PyAny>,
        pub django_settings: Py<PyAny>,
        pub stale: AtomicBool,
        pub join_edge_cache: Py<PyDict>,
    }

    #[pymethods]
    impl RustSchemaMeta {
        #[new]
        #[allow(clippy::too_many_arguments)]
        fn new(
            py: Python<'_>,
            table: String,
            is_mti: bool,
            local_cols: Vec<(String, bool)>,
            field_specs: Vec<Bound<'_, PyTuple>>,
            field_indices: HashMap<String, usize>,
            forward_fk_specs: Vec<Bound<'_, PyTuple>>,
            join_edge_cls: Py<PyAny>,
            get_target_schema_fn: Py<PyAny>,
            django_settings: Py<PyAny>,
        ) -> PyResult<Self> {
            let local_nullable_by_col = build_local_nullable_map(local_cols);
            let mut field_metas = Vec::with_capacity(field_specs.len());
            for tup in field_specs {
                let field_name: String = tup.get_item(0)?.extract()?;
                let column: String = tup.get_item(1)?.extract()?;
                let parent_join_key: Option<String> = tup.get_item(2)?.extract()?;
                let fast_type_tag: u8 = tup.get_item(3)?.extract()?;
                let int_min: Option<i64> = tup.get_item(4)?.extract()?;
                let int_max: Option<i64> = tup.get_item(5)?.extract()?;
                let flags: u16 = tup.get_item(6)?.extract()?;
                let fk_rel_any = tup.get_item(7)?;
                let fk_rel_model = if fk_rel_any.is_none() {
                    None
                } else {
                    Some(fk_rel_any.unbind())
                };
                let fk_att_any = tup.get_item(8)?;
                let fk_target_att = if fk_att_any.is_none() {
                    None
                } else {
                    Some(fk_att_any.cast::<PyString>()?.clone().unbind())
                };
                let fk_rel_names_vec: Vec<String> = tup.get_item(9)?.extract()?;
                let target_field = tup.get_item(10)?.unbind();
                let field_dict = tup.get_item(11)?.cast::<PyDict>()?.clone().unbind();
                let cl_fn_any = tup.get_item(12)?;
                let class_lookups_fn = if cl_fn_any.is_none() {
                    None
                } else {
                    Some(cl_fn_any.unbind())
                };
                let exp_cl_any = tup.get_item(13)?;
                let expected_class_lookups = if exp_cl_any.is_none() {
                    None
                } else {
                    Some(exp_cl_any.unbind())
                };
                let std_lookup_mask: u32 = tup.get_item(14)?.extract()?;

                field_metas.push(FastFieldMeta {
                    field_name,
                    column,
                    parent_join_key,
                    fast_type_tag,
                    int_min,
                    int_max,
                    nullable: (flags & FIELD_FLAG_NULLABLE) != 0,
                    is_uuid: (flags & FIELD_FLAG_UUID) != 0,
                    is_fk: (flags & FIELD_FLAG_FK) != 0,
                    is_file: (flags & FIELD_FLAG_FILE) != 0,
                    is_date: (flags & FIELD_FLAG_DATE) != 0,
                    is_datetime: (flags & FIELD_FLAG_DATETIME) != 0,
                    is_decimal: (flags & FIELD_FLAG_DECIMAL) != 0,
                    is_json: (flags & FIELD_FLAG_JSON) != 0,
                    is_pg_array: (flags & FIELD_FLAG_PG_ARRAY) != 0,
                    is_binary: (flags & FIELD_FLAG_BINARY) != 0,
                    fk_rel_model,
                    fk_target_att,
                    fk_related_field_names: build_related_name_set(fk_rel_names_vec),
                    target_field,
                    field_dict,
                    class_lookups_fn,
                    expected_class_lookups,
                    std_lookup_mask,
                });
            }

            let mut forward_fks = HashMap::with_capacity(forward_fk_specs.len());
            for tup in forward_fk_specs {
                let fk_name: String = tup.get_item(0)?.extract()?;
                let fk_col: String = tup.get_item(1)?.extract()?;
                let target_table: String = tup.get_item(2)?.extract()?;
                let target_join_col: String = tup.get_item(3)?.extract()?;
                let nullable: bool = tup.get_item(4)?.extract()?;
                let parent_join_key: Option<String> = tup.get_item(5)?.extract()?;
                let reverse_cache_name: Option<String> = tup.get_item(6)?.extract()?;
                let target_model = tup.get_item(7)?.unbind();
                let target_model_dict = tup.get_item(8)?.unbind();
                let target_model_meta = tup.get_item(9)?.unbind();
                let rel_names_vec: Vec<String> = tup.get_item(10)?.extract()?;
                forward_fks.insert(
                    fk_name.clone(),
                    FastFkMeta {
                        fk_name,
                        fk_col,
                        target_table,
                        target_join_col,
                        nullable,
                        parent_join_key,
                        reverse_cache_name,
                        target_model,
                        target_model_dict,
                        target_model_meta,
                        related_field_names: build_related_name_set(rel_names_vec),
                    },
                );
            }

            Ok(Self {
                table,
                is_mti,
                local_nullable_by_col,
                field_metas,
                field_indices,
                forward_fks,
                join_edge_cls,
                get_target_schema_fn,
                django_settings,
                stale: AtomicBool::new(false),
                join_edge_cache: PyDict::new(py).unbind(),
            })
        }

        pub fn is_stale(&self) -> bool {
            self.stale.load(Ordering::Relaxed)
        }

        fn field_count(&self) -> usize {
            self.field_indices.len()
        }

        fn forward_fk_count(&self) -> usize {
            self.forward_fks.len()
        }
    }

    impl RustSchemaMeta {
        #[inline]
        fn get_field(&self, lookup_name: &str) -> Option<&FastFieldMeta> {
            self.field_indices
                .get(lookup_name)
                .map(|&idx| &self.field_metas[idx])
        }

        #[inline]
        fn mark_stale(&self) {
            self.stale.store(true, Ordering::Relaxed);
        }
    }

    pub struct FastFilterOutput<'py> {
        pub filter_node: Option<FilterNode>,
        pub added_joins: Vec<JoinSpec>,
        pub added_join_edges: Option<Bound<'py, PyDict>>,
        pub new_opaque_values: Vec<Py<PyAny>>,
        pub snap_args: Option<Bound<'py, PyTuple>>,
        pub snap_kwargs: Option<Bound<'py, PyDict>>,
    }

    struct ResolvedHop<'py> {
        join_key: String,
        parent_join_key: Option<String>,
        fk_name: String,
        fk_col: String,
        target_table: String,
        target_join_col: String,
        nullable: bool,
        reverse_cache_name: Option<String>,
        target_schema: Bound<'py, PyAny>,
        target_rust_meta: Py<RustSchemaMeta>,
    }

    struct PendingJoin<'py> {
        join_spec: JoinSpec,
        fk_name: String,
        reverse_cache_name: Option<String>,
        target_schema: Bound<'py, PyAny>,
    }

    struct FilterBuildCtx<'a, 'py> {
        py: Python<'py>,
        base_schema: &'a RustSchemaMeta,
        existing_joins: &'a [JoinSpec],
        opaque_offset: usize,
        pending_joins: Vec<PendingJoin<'py>>,
        new_opaque_values: Vec<Py<PyAny>>,
        deferred_db_prep_cls: &'a Bound<'py, PyAny>,
        q_cls: &'a Bound<'py, PyAny>,
        model_cls: &'a Bound<'py, PyAny>,
        decimal_cls: &'a Bound<'py, PyAny>,
        int_type_ptr: *mut pyo3::ffi::PyTypeObject,
        str_type_ptr: *mut pyo3::ffi::PyTypeObject,
        float_type_ptr: *mut pyo3::ffi::PyTypeObject,
        tuple_type_ptr: *mut pyo3::ffi::PyTypeObject,
        list_type_ptr: *mut pyo3::ffi::PyTypeObject,
        set_type_ptr: *mut pyo3::ffi::PyTypeObject,
        frozenset_type_ptr: *mut pyo3::ffi::PyTypeObject,
        q_type_ptr: *mut pyo3::ffi::PyTypeObject,
        uuid_type_ptr: *mut pyo3::ffi::PyTypeObject,
        datetime_type_ptr: *mut pyo3::ffi::PyTypeObject,
        date_type_ptr: *mut pyo3::ffi::PyTypeObject,
        decimal_type_ptr: *mut pyo3::ffi::PyTypeObject,
    }

    enum QCompileResult<'py> {
        Node(FilterNode, Option<Bound<'py, PyAny>>),
        Empty,
        Fallback,
    }

    enum AtomCompileResult<'py> {
        Node(FilterNode, Option<Bound<'py, PyAny>>),
        Fallback,
    }

    fn ordering_matches(
        cur_ord: &Bound<'_, PyAny>,
        ord_snap: &Bound<'_, PyTuple>,
    ) -> PyResult<bool> {
        let snap_len = ord_snap.len();
        if snap_len == 0 {
            return Ok(!cur_ord.is_truthy()?);
        }
        if let Ok(lst) = cur_ord.cast::<PyList>() {
            if lst.len() != snap_len {
                return Ok(false);
            }
            for i in 0..snap_len {
                if !lst.get_item(i)?.eq(ord_snap.get_item(i)?)? {
                    return Ok(false);
                }
            }
            return Ok(true);
        }
        if let Ok(tup) = cur_ord.cast::<PyTuple>() {
            if tup.len() != snap_len {
                return Ok(false);
            }
            for i in 0..snap_len {
                if !tup.get_item(i)?.eq(ord_snap.get_item(i)?)? {
                    return Ok(false);
                }
            }
            return Ok(true);
        }
        Ok(false)
    }

    fn resolve_fk_target<'py>(
        py: Python<'py>,
        base_schema: &RustSchemaMeta,
        fk: &FastFkMeta,
    ) -> PyResult<Option<(Bound<'py, PyAny>, Py<RustSchemaMeta>)>> {
        let mp = fk.target_model_dict.bind(py);
        if let Ok(entry_any) = mp.get_item(intern!(py, "_stochelo_schema_entry"))
            && let Ok(entry) = entry_any.cast::<PyTuple>()
            && entry.len() == 3
        {
            let schema_obj = entry.get_item(0)?;
            if !schema_obj.is_none()
                && let Ok(deps) = entry.get_item(2)?.cast::<PyTuple>()
                && deps.is_empty()
                && let Ok(ord_snap) = entry.get_item(1)?.cast::<PyTuple>()
            {
                let cur_ord = fk
                    .target_model_meta
                    .bind(py)
                    .getattr(intern!(py, "ordering"))?;
                if ordering_matches(&cur_ord, ord_snap)?
                    && let Ok(sdict_any) = schema_obj.getattr(intern!(py, "__dict__"))
                    && let Ok(sdict) = sdict_any.cast::<PyDict>()
                    && let Some(rm_any) = sdict.get_item(intern!(py, "_rust_schema_meta"))?
                    && let Ok(rm_bound) = rm_any.cast::<RustSchemaMeta>()
                {
                    let rm_ref = rm_bound.get();
                    if !rm_ref.is_mti && !rm_ref.stale.load(Ordering::Relaxed) {
                        return Ok(Some((schema_obj, rm_bound.clone().unbind())));
                    }
                }
            }
        }

        let res = base_schema
            .get_target_schema_fn
            .bind(py)
            .call1((fk.target_model.bind(py),))?;
        if res.is_none() {
            return Ok(None);
        }
        let pair = res.cast::<PyTuple>()?;
        let schema_obj = pair.get_item(0)?;
        let rm_item = pair.get_item(1)?;
        let rm_bound = rm_item.cast::<RustSchemaMeta>()?;
        if rm_bound.get().is_mti {
            return Ok(None);
        }
        Ok(Some((schema_obj, rm_bound.clone().unbind())))
    }

    impl<'a, 'py> FilterBuildCtx<'a, 'py> {
        #[inline]
        fn push_opaque(&mut self, obj: Py<PyAny>) -> SqlParam {
            let idx = self.opaque_offset + self.new_opaque_values.len();
            self.new_opaque_values.push(obj);
            SqlParam::OpaqueIndex(idx)
        }

        fn validate_field_lookup(
            &self,
            owner_schema: &RustSchemaMeta,
            field: &FastFieldMeta,
            lookup: StdLookup,
        ) -> PyResult<bool> {
            let (Some(cl_fn), Some(expected)) =
                (&field.class_lookups_fn, &field.expected_class_lookups)
            else {
                return Ok(false);
            };
            if let Some(inst) = field
                .field_dict
                .bind(self.py)
                .get_item(intern!(self.py, "instance_lookups"))?
                && inst.is_truthy()?
            {
                return Ok(false);
            }
            let current = cl_fn.bind(self.py).call0()?;
            if !current.is(expected.bind(self.py)) {
                owner_schema.mark_stale();
                return Ok(false);
            }
            Ok(lookup_allowed_by_mask(field.std_lookup_mask, lookup))
        }

        fn make_deferred_prep(
            &mut self,
            field: &FastFieldMeta,
            val: &Bound<'py, PyAny>,
            lookup: StdLookup,
        ) -> PyResult<SqlParam> {
            let prep = self.deferred_db_prep_cls.call1((
                field.target_field.bind(self.py),
                val,
                lookup.as_str(),
            ))?;
            Ok(self.push_opaque(prep.unbind()))
        }

        fn prep_scalar(
            &mut self,
            field: &FastFieldMeta,
            raw_val: &Bound<'py, PyAny>,
            lookup: StdLookup,
        ) -> PyResult<Option<SqlParam>> {
            let owned_unwrapped: Bound<'py, PyAny>;
            let raw_vt = raw_val.get_type_ptr();
            let val: &Bound<'py, PyAny> = if field.is_fk
                && raw_vt != self.int_type_ptr
                && raw_vt != self.str_type_ptr
                && raw_vt != self.uuid_type_ptr
                && raw_val.is_instance(self.model_cls)?
            {
                let Some(rel_model) = &field.fk_rel_model else {
                    return Ok(None);
                };
                if !raw_val.is_instance(rel_model.bind(self.py))? {
                    return Ok(None);
                }
                let pk_val = raw_val.getattr(intern!(self.py, "pk"))?;
                if pk_val.is_none() {
                    return Ok(None);
                }
                let target_val = match &field.fk_target_att {
                    Some(att) => {
                        let tv = raw_val.getattr(att.bind(self.py))?;
                        if tv.is_none() {
                            return Ok(None);
                        }
                        tv
                    }
                    None => pk_val,
                };
                owned_unwrapped = target_val;
                &owned_unwrapped
            } else {
                raw_val
            };

            let vt_ptr = val.get_type_ptr();
            match field.fast_type_tag {
                1 => {
                    if vt_ptr != self.int_type_ptr
                        && (!val.is_instance_of::<PyInt>() || val.is_instance_of::<PyBool>())
                    {
                        return Ok(None);
                    }
                    let Ok(n) = val.extract::<i64>() else {
                        return Ok(None);
                    };
                    if let Some(lo) = field.int_min
                        && n < lo
                    {
                        return Ok(None);
                    }
                    if let Some(hi) = field.int_max
                        && n > hi
                    {
                        return Ok(None);
                    }
                    return Ok(Some(SqlParam::Int(n)));
                }
                2 => {
                    if vt_ptr == self.str_type_ptr {
                        return Ok(Some(SqlParam::Str(val.extract::<String>()?)));
                    }
                    if val.is_instance_of::<PyString>() || vt_ptr == self.uuid_type_ptr {
                        return Ok(Some(SqlParam::Str(val.str()?.extract::<String>()?)));
                    }
                    return Ok(None);
                }
                3 => {
                    if !val.is_instance_of::<PyBool>() {
                        return Ok(None);
                    }
                    return Ok(Some(SqlParam::Bool(val.extract::<bool>()?)));
                }
                4 => {
                    if vt_ptr == self.float_type_ptr || vt_ptr == self.int_type_ptr {
                        let Ok(f) = val.extract::<f64>() else {
                            return Ok(None);
                        };
                        if f.is_finite() {
                            return Ok(Some(SqlParam::Float(f)));
                        }
                    }
                    return Ok(None);
                }
                _ => {}
            }

            if field.is_uuid {
                if vt_ptr == self.uuid_type_ptr {
                    return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                }
                if vt_ptr == self.str_type_ptr
                    && val
                        .cast::<PyString>()?
                        .to_str()
                        .ok()
                        .is_some_and(|s| crate::wire_exec::parse_uuid_bytes(s).is_some())
                {
                    return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                }
                return Ok(None);
            }

            if field.is_date {
                if vt_ptr == self.date_type_ptr || vt_ptr == self.datetime_type_ptr {
                    return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                }
                return Ok(None);
            }

            if field.is_datetime {
                if vt_ptr != self.datetime_type_ptr {
                    return Ok(None);
                }
                let tzinfo = val.getattr(intern!(self.py, "tzinfo"))?;
                let is_aware = if tzinfo.is_none() {
                    false
                } else {
                    !tzinfo
                        .call_method1(intern!(self.py, "utcoffset"), (val,))?
                        .is_none()
                };
                let use_tz = self
                    .base_schema
                    .django_settings
                    .bind(self.py)
                    .getattr(intern!(self.py, "USE_TZ"))?
                    .is_truthy()?;
                if use_tz != is_aware {
                    return Ok(None);
                }
                return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
            }

            if field.is_decimal {
                if vt_ptr == self.decimal_type_ptr {
                    if val
                        .call_method0(intern!(self.py, "is_finite"))?
                        .is_truthy()?
                    {
                        return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                    }
                    return Ok(None);
                }
                if vt_ptr == self.int_type_ptr {
                    let dec_val = self.decimal_cls.call1((val,))?;
                    return Ok(Some(self.make_deferred_prep(field, &dec_val, lookup)?));
                }
                if vt_ptr == self.float_type_ptr {
                    let f: f64 = val.extract()?;
                    if f.is_finite() {
                        return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                    }
                }
                return Ok(None);
            }

            if field.is_file {
                if vt_ptr == self.str_type_ptr {
                    return Ok(Some(SqlParam::Str(val.extract::<String>()?)));
                }
                return Ok(None);
            }

            Ok(None)
        }

        fn prep_text_value(
            &self,
            field: &FastFieldMeta,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<Option<String>> {
            if field.fast_type_tag != 2 && !field.is_file {
                return Ok(None);
            }
            let vt_ptr = val.get_type_ptr();
            if vt_ptr == self.str_type_ptr {
                return Ok(Some(val.extract::<String>()?));
            }
            if val.is_instance_of::<PyString>()
                || vt_ptr == self.int_type_ptr
                || (val.is_instance_of::<PyInt>() && !val.is_instance_of::<PyBool>())
                || vt_ptr == self.uuid_type_ptr
            {
                return Ok(Some(val.str()?.extract::<String>()?));
            }
            Ok(None)
        }

        fn commit_hops(&mut self, hops: Vec<ResolvedHop<'py>>) {
            for hop in hops {
                let exists = self
                    .existing_joins
                    .iter()
                    .any(|j| j.fk_name == hop.join_key)
                    || self
                        .pending_joins
                        .iter()
                        .any(|j| j.join_spec.fk_name == hop.join_key);
                if exists {
                    continue;
                }
                let alias = format!(
                    "j{}",
                    self.existing_joins.len() + self.pending_joins.len() + 1
                );
                let target_nullable_by_col =
                    hop.target_rust_meta.get().local_nullable_by_col.clone();
                let join_spec = JoinSpec {
                    fk_name: hop.join_key,
                    parent_join_key: hop.parent_join_key,
                    fk_col: hop.fk_col,
                    target_table: hop.target_table,
                    target_alias: alias,
                    target_pk_col: hop.target_join_col,
                    fk_nullable: hop.nullable,
                    target_nullable_by_col,
                    extra_on: None,
                };
                self.pending_joins.push(PendingJoin {
                    join_spec,
                    fk_name: hop.fk_name,
                    reverse_cache_name: hop.reverse_cache_name,
                    target_schema: hop.target_schema,
                });
            }
        }

        fn build_atom_from_resolved(
            &mut self,
            owner_schema: &RustSchemaMeta,
            field: &FastFieldMeta,
            lookup: StdLookup,
            col_join_key: Option<String>,
            hops: Vec<ResolvedHop<'py>>,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            if !self.validate_field_lookup(owner_schema, field, lookup)? {
                return Ok(AtomCompileResult::Fallback);
            }

            if lookup == StdLookup::IsNull {
                if !val.is_instance_of::<PyBool>() {
                    return Ok(AtomCompileResult::Fallback);
                }
                let is_null: bool = val.extract()?;
                self.commit_hops(hops);
                return Ok(AtomCompileResult::Node(
                    FilterNode::Atom {
                        col_ref: ColRef {
                            join_key: col_join_key,
                            col: field.column.clone(),
                        },
                        lookup: Lookup::IsNull(is_null),
                    },
                    None,
                ));
            }

            if field.is_json || field.is_pg_array || field.is_binary {
                return Ok(AtomCompileResult::Fallback);
            }

            match lookup {
                StdLookup::Exact => {
                    let compiled_lookup = if val.is_none() {
                        Lookup::IsNull(true)
                    } else {
                        let Some(param) = self.prep_scalar(field, val, StdLookup::Exact)? else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        Lookup::Exact(param)
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: col_join_key,
                                col: field.column.clone(),
                            },
                            lookup: compiled_lookup,
                        },
                        None,
                    ))
                }
                StdLookup::Gt | StdLookup::Gte | StdLookup::Lt | StdLookup::Lte => {
                    if val.is_none() {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    let Some(param) = self.prep_scalar(field, val, lookup)? else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let compiled_lookup = match lookup {
                        StdLookup::Gt => Lookup::Gt(param),
                        StdLookup::Gte => Lookup::Gte(param),
                        StdLookup::Lt => Lookup::Lt(param),
                        StdLookup::Lte => Lookup::Lte(param),
                        _ => unreachable!(),
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: col_join_key,
                                col: field.column.clone(),
                            },
                            lookup: compiled_lookup,
                        },
                        None,
                    ))
                }
                StdLookup::In => {
                    let vt_ptr = val.get_type_ptr();
                    let (raw_items, needs_snapshot) = if vt_ptr == self.list_type_ptr {
                        let lst = val.cast::<PyList>()?;
                        let mut items = Vec::with_capacity(lst.len());
                        for item in lst.iter() {
                            items.push(item);
                        }
                        (items, true)
                    } else if vt_ptr == self.tuple_type_ptr {
                        let tup = val.cast::<PyTuple>()?;
                        let mut items = Vec::with_capacity(tup.len());
                        for item in tup.iter() {
                            items.push(item);
                        }
                        (items, false)
                    } else if vt_ptr == self.set_type_ptr {
                        let s = val.cast::<PySet>()?;
                        let mut items = Vec::with_capacity(s.len());
                        for item in s.iter() {
                            items.push(item);
                        }
                        (items, true)
                    } else if vt_ptr == self.frozenset_type_ptr {
                        let fs = val.cast::<PyFrozenSet>()?;
                        let mut items = Vec::with_capacity(fs.len());
                        for item in fs.iter() {
                            items.push(item);
                        }
                        (items, false)
                    } else {
                        return Ok(AtomCompileResult::Fallback);
                    };

                    let mut params = Vec::with_capacity(raw_items.len());
                    let mut has_non_null = false;
                    for item in &raw_items {
                        if item.is_none() {
                            params.push(SqlParam::Null);
                            continue;
                        }
                        let Some(p) = self.prep_scalar(field, item, StdLookup::In)? else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        has_non_null = true;
                        params.push(p);
                    }

                    let snap_val = if needs_snapshot {
                        Some(PyTuple::new(self.py, &raw_items)?.into_any())
                    } else {
                        None
                    };

                    if !has_non_null {
                        return Ok(AtomCompileResult::Node(FilterNode::AlwaysFalse, snap_val));
                    }

                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: col_join_key,
                                col: field.column.clone(),
                            },
                            lookup: Lookup::InList(params),
                        },
                        snap_val,
                    ))
                }
                StdLookup::Range => {
                    let vt_ptr = val.get_type_ptr();
                    let (lo_raw, hi_raw, needs_snapshot) = if vt_ptr == self.tuple_type_ptr {
                        let tup = val.cast::<PyTuple>()?;
                        if tup.len() != 2 {
                            return Ok(AtomCompileResult::Fallback);
                        }
                        (tup.get_item(0)?, tup.get_item(1)?, false)
                    } else if vt_ptr == self.list_type_ptr {
                        let lst = val.cast::<PyList>()?;
                        if lst.len() != 2 {
                            return Ok(AtomCompileResult::Fallback);
                        }
                        (lst.get_item(0)?, lst.get_item(1)?, true)
                    } else {
                        return Ok(AtomCompileResult::Fallback);
                    };

                    if lo_raw.is_none() || hi_raw.is_none() {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    let Some(lo_p) = self.prep_scalar(field, &lo_raw, StdLookup::Range)? else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Some(hi_p) = self.prep_scalar(field, &hi_raw, StdLookup::Range)? else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let snap_val = if needs_snapshot {
                        Some(PyTuple::new(self.py, [&lo_raw, &hi_raw])?.into_any())
                    } else {
                        None
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: col_join_key,
                                col: field.column.clone(),
                            },
                            lookup: Lookup::Range(lo_p, hi_p),
                        },
                        snap_val,
                    ))
                }
                text_lk if text_lk.is_text_lookup() => {
                    let Some(s) = self.prep_text_value(field, val)? else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let compiled_lookup = match text_lk {
                        StdLookup::IExact => Lookup::IExact(s),
                        StdLookup::Contains => Lookup::Contains(s),
                        StdLookup::IContains => Lookup::IContains(s),
                        StdLookup::StartsWith => Lookup::StartsWith(s),
                        StdLookup::IStartsWith => Lookup::IStartsWith(s),
                        StdLookup::EndsWith => Lookup::EndsWith(s),
                        StdLookup::IEndsWith => Lookup::IEndsWith(s),
                        _ => unreachable!(),
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: col_join_key,
                                col: field.column.clone(),
                            },
                            lookup: compiled_lookup,
                        },
                        None,
                    ))
                }
                StdLookup::IsNull => unreachable!(),
                _ => Ok(AtomCompileResult::Fallback),
            }
        }

        fn compile_atom(
            &mut self,
            key: &str,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            if key.is_empty() || is_prohibited_filter_kwarg(key) {
                return Ok(AtomCompileResult::Fallback);
            }

            if !key.contains("__") {
                let Some(field) = self.base_schema.get_field(key) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                return self.build_atom_from_resolved(
                    self.base_schema,
                    field,
                    StdLookup::Exact,
                    field.parent_join_key.clone(),
                    Vec::new(),
                    val,
                );
            }

            let parts: Vec<&str> = key.split("__").collect();
            if parts.iter().any(|p| p.is_empty()) {
                return Ok(AtomCompileResult::Fallback);
            }

            let n = parts.len();
            let mut hops: Vec<ResolvedHop<'py>> = Vec::with_capacity(n - 1);
            let mut owned_cur_meta: Option<Py<RustSchemaMeta>> = None;
            let mut cur_join_key: Option<String> = None;

            for &seg in &parts[..n - 2] {
                let cur_meta_ref: &RustSchemaMeta = match &owned_cur_meta {
                    Some(rm) => rm.get(),
                    None => self.base_schema,
                };
                let Some(fk) = cur_meta_ref.forward_fks.get(seg) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let Some((target_schema, target_rust_meta)) =
                    resolve_fk_target(self.py, self.base_schema, fk)?
                else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let next_key = match &cur_join_key {
                    None => seg.to_owned(),
                    Some(prev) => {
                        let mut s = String::with_capacity(prev.len() + 2 + seg.len());
                        s.push_str(prev);
                        s.push_str("__");
                        s.push_str(seg);
                        s
                    }
                };
                let edge_parent_key = match &cur_join_key {
                    None => fk.parent_join_key.clone(),
                    Some(prev) => Some(prev.clone()),
                };
                hops.push(ResolvedHop {
                    join_key: next_key.clone(),
                    parent_join_key: edge_parent_key,
                    fk_name: fk.fk_name.clone(),
                    fk_col: fk.fk_col.clone(),
                    target_table: target_rust_meta.get().table.clone(),
                    target_join_col: fk.target_join_col.clone(),
                    nullable: fk.nullable,
                    reverse_cache_name: fk.reverse_cache_name.clone(),
                    target_schema,
                    target_rust_meta: target_rust_meta.clone_ref(self.py),
                });
                owned_cur_meta = Some(target_rust_meta);
                cur_join_key = Some(next_key);
            }

            let penult = parts[n - 2];
            let last = parts[n - 1];
            let cur_meta_ref: &RustSchemaMeta = match &owned_cur_meta {
                Some(rm) => rm.get(),
                None => self.base_schema,
            };

            // Option A: `penult` is a forward FK and `last` is a concrete field on the target model (`exact`).
            if let Some(fk) = cur_meta_ref.forward_fks.get(penult)
                && let Some((target_schema, target_rust_meta)) =
                    resolve_fk_target(self.py, self.base_schema, fk)?
            {
                let target_ref = target_rust_meta.get();
                if let Some(target_field) = target_ref.get_field(last) {
                    let next_key = match &cur_join_key {
                        None => penult.to_owned(),
                        Some(prev) => {
                            let mut s = String::with_capacity(prev.len() + 2 + penult.len());
                            s.push_str(prev);
                            s.push_str("__");
                            s.push_str(penult);
                            s
                        }
                    };
                    let edge_parent_key = match &cur_join_key {
                        None => fk.parent_join_key.clone(),
                        Some(prev) => Some(prev.clone()),
                    };
                    hops.push(ResolvedHop {
                        join_key: next_key.clone(),
                        parent_join_key: edge_parent_key,
                        fk_name: fk.fk_name.clone(),
                        fk_col: fk.fk_col.clone(),
                        target_table: target_ref.table.clone(),
                        target_join_col: fk.target_join_col.clone(),
                        nullable: fk.nullable,
                        reverse_cache_name: fk.reverse_cache_name.clone(),
                        target_schema,
                        target_rust_meta: target_rust_meta.clone_ref(self.py),
                    });
                    return self.build_atom_from_resolved(
                        target_ref,
                        target_field,
                        StdLookup::Exact,
                        Some(next_key),
                        hops,
                        val,
                    );
                }
            }

            // Option B: `penult` is a concrete field on `cur_meta_ref` and `last` is a standard lookup.
            let Some(field) = cur_meta_ref.get_field(penult) else {
                return Ok(AtomCompileResult::Fallback);
            };
            if field.is_fk && field.fk_related_field_names.contains(last) {
                return Ok(AtomCompileResult::Fallback);
            }
            let Some(lookup) = StdLookup::from_name(last) else {
                return Ok(AtomCompileResult::Fallback);
            };
            let col_join_key = cur_join_key.or_else(|| field.parent_join_key.clone());
            self.build_atom_from_resolved(cur_meta_ref, field, lookup, col_join_key, hops, val)
        }

        fn compile_q(
            &mut self,
            q_obj: &Bound<'py, PyAny>,
            depth: usize,
        ) -> PyResult<QCompileResult<'py>> {
            if depth > MAX_Q_DEPTH || q_obj.get_type_ptr() != self.q_type_ptr {
                return Ok(QCompileResult::Fallback);
            }
            let connector_obj = q_obj.getattr(intern!(self.py, "connector"))?;
            let Ok(connector) = connector_obj.extract::<&str>() else {
                return Ok(QCompileResult::Fallback);
            };
            let is_or = match connector {
                "AND" => false,
                "OR" => true,
                _ => return Ok(QCompileResult::Fallback),
            };
            let negated = q_obj.getattr(intern!(self.py, "negated"))?.is_truthy()?;
            let children_any = q_obj.getattr(intern!(self.py, "children"))?;

            let mut compiled_nodes: Vec<FilterNode> = Vec::new();
            let mut snap_children: Option<Vec<Bound<'py, PyAny>>> = None;

            if let Ok(children_list) = children_any.cast::<PyList>() {
                let len = children_list.len();
                compiled_nodes.reserve(len);
                for idx in 0..len {
                    let child = children_list.get_item(idx)?;
                    if child.get_type_ptr() == self.q_type_ptr {
                        match self.compile_q(&child, depth + 1)? {
                            QCompileResult::Fallback => return Ok(QCompileResult::Fallback),
                            QCompileResult::Empty => {
                                if let Some(sc) = &mut snap_children {
                                    sc.push(child);
                                }
                            }
                            QCompileResult::Node(sub_node, snap_sub) => {
                                compiled_nodes.push(sub_node);
                                if let Some(ss) = snap_sub {
                                    let sc = snap_children.get_or_insert_with(|| {
                                        let mut v = Vec::with_capacity(len);
                                        for prev in 0..idx {
                                            if let Ok(p_item) = children_list.get_item(prev) {
                                                v.push(p_item);
                                            }
                                        }
                                        v
                                    });
                                    sc.push(ss);
                                } else if let Some(sc) = &mut snap_children {
                                    sc.push(child);
                                }
                            }
                        }
                    } else if let Ok(pair) = child.cast::<PyTuple>() {
                        if pair.len() != 2 {
                            return Ok(QCompileResult::Fallback);
                        }
                        let k_obj = pair.get_item(0)?;
                        if k_obj.get_type_ptr() != self.str_type_ptr {
                            return Ok(QCompileResult::Fallback);
                        }
                        let k_str = k_obj.cast::<PyString>()?.to_str()?;
                        let v_obj = pair.get_item(1)?;
                        match self.compile_atom(k_str, &v_obj)? {
                            AtomCompileResult::Fallback => return Ok(QCompileResult::Fallback),
                            AtomCompileResult::Node(atom_node, snap_val) => {
                                compiled_nodes.push(atom_node);
                                if let Some(sv) = snap_val {
                                    let new_pair =
                                        PyTuple::new(self.py, [&k_obj, &sv])?.into_any();
                                    let sc = snap_children.get_or_insert_with(|| {
                                        let mut v = Vec::with_capacity(len);
                                        for prev in 0..idx {
                                            if let Ok(p_item) = children_list.get_item(prev) {
                                                v.push(p_item);
                                            }
                                        }
                                        v
                                    });
                                    sc.push(new_pair);
                                } else if let Some(sc) = &mut snap_children {
                                    sc.push(child);
                                }
                            }
                        }
                    } else {
                        return Ok(QCompileResult::Fallback);
                    }
                }
            } else {
                return Ok(QCompileResult::Fallback);
            }

            let Some(mut combined) = fold_filter_nodes(compiled_nodes, is_or) else {
                return Ok(QCompileResult::Empty);
            };
            if negated {
                combined = FilterNode::Not(Box::new(combined));
            }

            let snap_q = match snap_children {
                Some(sc) => {
                    let py_children = PyList::new(self.py, sc)?;
                    let kw = PyDict::new(self.py);
                    kw.set_item(intern!(self.py, "connector"), connector_obj)?;
                    kw.set_item(intern!(self.py, "negated"), negated)?;
                    Some(
                        self.q_cls
                            .call_method(intern!(self.py, "create"), (py_children,), Some(&kw))?,
                    )
                }
                None => None,
            };

            Ok(QCompileResult::Node(combined, snap_q))
        }

        fn build_added_join_edges(&self) -> PyResult<Option<Bound<'py, PyDict>>> {
            if self.pending_joins.is_empty() {
                return Ok(None);
            }
            let out = PyDict::new(self.py);
            let cache = self.base_schema.join_edge_cache.bind(self.py);
            let edge_cls = self.base_schema.join_edge_cls.bind(self.py);
            for pj in &self.pending_joins {
                let jk = &pj.join_spec.fk_name;
                if let Some(cached_any) = cache.get_item(jk)?
                    && let Ok(cached_pair) = cached_any.cast::<PyTuple>()
                    && cached_pair.len() == 2
                    && cached_pair.get_item(0)?.is(&pj.target_schema)
                {
                    out.set_item(jk, cached_pair.get_item(1)?)?;
                    continue;
                }
                let edge = edge_cls.call1((
                    jk.as_str(),
                    pj.join_spec.parent_join_key.as_deref(),
                    pj.join_spec.fk_col.as_str(),
                    &pj.target_schema,
                    pj.join_spec.target_pk_col.as_str(),
                    pj.join_spec.fk_nullable,
                    false,
                    pj.fk_name.as_str(),
                    pj.reverse_cache_name.as_deref(),
                ))?;
                if cache.len() >= JOIN_EDGE_CACHE_MAX {
                    cache.clear();
                }
                let pair = PyTuple::new(self.py, [pj.target_schema.as_any(), edge.as_any()])?;
                cache.set_item(jk, pair)?;
                out.set_item(jk, edge)?;
            }
            Ok(Some(out))
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn apply_filter_fast_plan<'py>(
        py: Python<'py>,
        existing_joins: &[JoinSpec],
        opaque_offset: usize,
        rust_schema: &RustSchemaMeta,
        args: &Bound<'py, PyAny>,
        kwargs: &Bound<'py, PyAny>,
        negate: bool,
        deferred_db_prep_cls: &Bound<'py, PyAny>,
        q_cls: &Bound<'py, PyAny>,
        model_cls: &Bound<'py, PyAny>,
        uuid_cls: &Bound<'py, PyAny>,
        datetime_cls: &Bound<'py, PyAny>,
        date_cls: &Bound<'py, PyAny>,
        decimal_cls: &Bound<'py, PyAny>,
    ) -> PyResult<Option<FastFilterOutput<'py>>> {
        let Ok(args_tup) = args.cast::<PyTuple>() else {
            return Ok(None);
        };
        let Ok(kwargs_dict) = kwargs.cast::<PyDict>() else {
            return Ok(None);
        };

        let mut ctx = FilterBuildCtx {
            py,
            base_schema: rust_schema,
            existing_joins,
            opaque_offset,
            pending_joins: Vec::new(),
            new_opaque_values: Vec::new(),
            deferred_db_prep_cls,
            q_cls,
            model_cls,
            decimal_cls,
            int_type_ptr: py.get_type::<PyInt>().as_ptr().cast(),
            str_type_ptr: py.get_type::<PyString>().as_ptr().cast(),
            float_type_ptr: py.get_type::<PyFloat>().as_ptr().cast(),
            tuple_type_ptr: py.get_type::<PyTuple>().as_ptr().cast(),
            list_type_ptr: py.get_type::<PyList>().as_ptr().cast(),
            set_type_ptr: py.get_type::<PySet>().as_ptr().cast(),
            frozenset_type_ptr: py.get_type::<PyFrozenSet>().as_ptr().cast(),
            q_type_ptr: q_cls.as_ptr().cast(),
            uuid_type_ptr: uuid_cls.as_ptr().cast(),
            datetime_type_ptr: datetime_cls.as_ptr().cast(),
            date_type_ptr: date_cls.as_ptr().cast(),
            decimal_type_ptr: decimal_cls.as_ptr().cast(),
        };

        let n_args = args_tup.len();
        let n_kwargs = kwargs_dict.len();
        let mut top_nodes: Vec<FilterNode> = Vec::with_capacity(n_args + n_kwargs);
        let mut snap_args_vec: Option<Vec<Bound<'py, PyAny>>> = None;

        for idx in 0..n_args {
            let arg = args_tup.get_item(idx)?;
            if arg.get_type_ptr() != ctx.q_type_ptr {
                return Ok(None);
            }
            match ctx.compile_q(&arg, 0)? {
                QCompileResult::Fallback => return Ok(None),
                QCompileResult::Empty => {
                    if let Some(sa) = &mut snap_args_vec {
                        sa.push(arg);
                    }
                }
                QCompileResult::Node(q_node, snap_q) => {
                    top_nodes.push(q_node);
                    if let Some(sq) = snap_q {
                        let sa = snap_args_vec.get_or_insert_with(|| {
                            let mut v = Vec::with_capacity(n_args);
                            for prev in 0..idx {
                                if let Ok(p_item) = args_tup.get_item(prev) {
                                    v.push(p_item);
                                }
                            }
                            v
                        });
                        sa.push(sq);
                    } else if let Some(sa) = &mut snap_args_vec {
                        sa.push(arg);
                    }
                }
            }
        }

        let mut snap_kwargs: Option<Bound<'py, PyDict>> = None;
        for (k_obj, v_obj) in kwargs_dict.iter() {
            if k_obj.get_type_ptr() != ctx.str_type_ptr {
                return Ok(None);
            }
            let k_str = k_obj.cast::<PyString>()?.to_str()?;
            match ctx.compile_atom(k_str, &v_obj)? {
                AtomCompileResult::Fallback => return Ok(None),
                AtomCompileResult::Node(atom_node, snap_val) => {
                    top_nodes.push(atom_node);
                    if let Some(sv) = snap_val {
                        let sk = match &snap_kwargs {
                            Some(d) => d.clone(),
                            None => {
                                let copied = kwargs_dict.copy()?;
                                snap_kwargs = Some(copied.clone());
                                copied
                            }
                        };
                        sk.set_item(&k_obj, sv)?;
                    }
                }
            }
        }

        let Some(mut combined) = fold_filter_nodes(top_nodes, false) else {
            return Ok(Some(FastFilterOutput {
                filter_node: None,
                added_joins: Vec::new(),
                added_join_edges: None,
                new_opaque_values: Vec::new(),
                snap_args: None,
                snap_kwargs: None,
            }));
        };

        if negate {
            combined = FilterNode::Not(Box::new(combined));
        }

        let added_join_edges = ctx.build_added_join_edges()?;
        let added_joins = ctx
            .pending_joins
            .into_iter()
            .map(|pj| pj.join_spec)
            .collect();
        let snap_args = match snap_args_vec {
            Some(v) => Some(PyTuple::new(py, v)?),
            None => None,
        };

        Ok(Some(FastFilterOutput {
            filter_node: Some(combined),
            added_joins,
            added_join_edges,
            new_opaque_values: ctx.new_opaque_values,
            snap_args,
            snap_kwargs,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ir::{ColRef, FilterNode, Lookup, SqlParam};

    #[test]
    fn test_std_lookup_roundtrip_and_distinct_bits() {
        let names = [
            "exact",
            "isnull",
            "in",
            "gt",
            "gte",
            "lt",
            "lte",
            "range",
            "iexact",
            "contains",
            "icontains",
            "startswith",
            "istartswith",
            "endswith",
            "iendswith",
        ];
        let mut combined_mask = 0u32;
        for name in names {
            let lk = StdLookup::from_name(name).expect("known lookup");
            assert_eq!(lk.as_str(), name);
            assert_eq!(combined_mask & lk.bit(), 0, "duplicate bit for {name}");
            combined_mask |= lk.bit();
            assert!(lookup_allowed_by_mask(lk.bit(), lk));
            assert!(!lookup_allowed_by_mask(0, lk));
        }
        assert_eq!(combined_mask, (1u32 << 15) - 1);
        assert!(StdLookup::from_name("regex").is_none());
        assert!(StdLookup::from_name("custom").is_none());
    }

    #[test]
    fn test_text_lookup_classification() {
        for name in [
            "iexact",
            "contains",
            "icontains",
            "startswith",
            "istartswith",
            "endswith",
            "iendswith",
        ] {
            assert!(StdLookup::from_name(name).unwrap().is_text_lookup());
        }
        for name in ["exact", "isnull", "in", "gt", "gte", "lt", "lte", "range"] {
            assert!(!StdLookup::from_name(name).unwrap().is_text_lookup());
        }
    }

    #[test]
    fn test_prohibited_kwargs_and_split_parts() {
        assert!(is_prohibited_filter_kwarg("_connector"));
        assert!(is_prohibited_filter_kwarg("_negated"));
        assert!(!is_prohibited_filter_kwarg("id"));
        assert_eq!(split_lookup_parts("a__b__c"), Some(vec!["a", "b", "c"]));
        assert_eq!(split_lookup_parts(""), None);
        assert_eq!(split_lookup_parts("a__"), None);
        assert_eq!(split_lookup_parts("__a"), None);
        assert_eq!(split_lookup_parts("a____b"), None);
    }

    #[test]
    fn test_fold_filter_nodes_associativity() {
        assert_eq!(fold_filter_nodes(vec![], false), None);
        let a = FilterNode::Atom {
            col_ref: ColRef::base("a"),
            lookup: Lookup::Exact(SqlParam::Int(1)),
        };
        let b = FilterNode::Atom {
            col_ref: ColRef::base("b"),
            lookup: Lookup::Exact(SqlParam::Int(2)),
        };
        let c = FilterNode::Atom {
            col_ref: ColRef::base("c"),
            lookup: Lookup::Exact(SqlParam::Int(3)),
        };
        let folded_and = fold_filter_nodes(vec![a.clone(), b.clone(), c.clone()], false).unwrap();
        assert_eq!(
            folded_and,
            FilterNode::And(
                Box::new(FilterNode::And(Box::new(a.clone()), Box::new(b.clone()))),
                Box::new(c.clone()),
            )
        );
        let folded_or = fold_filter_nodes(vec![a.clone(), b.clone()], true).unwrap();
        assert_eq!(folded_or, FilterNode::Or(Box::new(a), Box::new(b)));
    }
}
