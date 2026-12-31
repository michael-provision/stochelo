use std::collections::{HashMap, HashSet};

use crate::coverage_ext::{CoverageExtFilter, JsonLookupOp};
use crate::ir::{ArithOp, ColRef, ExprCmpOp, FilterNode, OrderTarget, OrderTerm, ScalarExpr, SqlParam};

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

    pub const fn to_expr_cmp_op(self) -> Option<ExprCmpOp> {
        match self {
            Self::Exact => Some(ExprCmpOp::Eq),
            Self::Gt => Some(ExprCmpOp::Gt),
            Self::Gte => Some(ExprCmpOp::Gte),
            Self::Lt => Some(ExprCmpOp::Lt),
            Self::Lte => Some(ExprCmpOp::Lte),
            _ => None,
        }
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
pub const FIELD_FLAG_TIME: u16 = 1 << 10;

pub const VAL_KIND_OTHER: u8 = 0;
pub const VAL_KIND_INT: u8 = 1;
pub const VAL_KIND_FLOAT: u8 = 2;
pub const VAL_KIND_DECIMAL: u8 = 3;
pub const VAL_KIND_STR: u8 = 4;
pub const VAL_KIND_BOOL: u8 = 5;
pub const VAL_KIND_DATE: u8 = 6;
pub const VAL_KIND_DATETIME: u8 = 7;
pub const VAL_KIND_TIME: u8 = 8;
pub const VAL_KIND_UUID: u8 = 9;

pub const MASK_HAS_WINDOW: u64 = 64;
pub const MASK_OUTER_REF_DEFERRED: u64 = 128;

pub const fn kinds_comparable(left: u8, right: u8) -> bool {
    if left == VAL_KIND_OTHER || right == VAL_KIND_OTHER {
        return false;
    }
    if (left == VAL_KIND_INT || left == VAL_KIND_FLOAT)
        && (right == VAL_KIND_INT || right == VAL_KIND_FLOAT)
    {
        return true;
    }
    left == right
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MvJoinSig {
    pub join_key: String,
    pub parent_join_key: Option<String>,
    pub left_col: String,
    pub target_table: String,
    pub right_col: String,
}

pub fn is_join_key_prefix(prefix: &str, full: &str) -> bool {
    full.len() >= prefix.len() + 2
        && full.starts_with(prefix)
        && &full.as_bytes()[prefix.len()..prefix.len() + 2] == b"__"
}

pub fn mv_sig_pair_overlaps(a: &MvJoinSig, b: &MvJoinSig) -> bool {
    a.join_key == b.join_key
        || is_join_key_prefix(&a.join_key, &b.join_key)
        || is_join_key_prefix(&b.join_key, &a.join_key)
        || (a.parent_join_key == b.parent_join_key
            && a.left_col == b.left_col
            && a.target_table == b.target_table
            && a.right_col == b.right_col)
}

pub fn mv_sig_overlaps(candidate: &MvJoinSig, existing: &[MvJoinSig]) -> bool {
    existing.iter().any(|e| mv_sig_pair_overlaps(candidate, e))
}

pub fn mv_hop_allowed_with_sticky(
    sig: &MvJoinSig,
    existing_mv: &[MvJoinSig],
    sticky_mv: &[MvJoinSig],
    allow_mv: bool,
    for_join_on: bool,
    under_negation: bool,
) -> bool {
    if !allow_mv {
        return false;
    }
    if !for_join_on && under_negation {
        return false;
    }
    if !for_join_on {
        if !mv_sig_overlaps(sig, existing_mv) {
            return true;
        }
        if sticky_mv.iter().any(|s| s == sig)
            && !existing_mv
                .iter()
                .any(|e| e != sig && mv_sig_pair_overlaps(sig, e))
        {
            return true;
        }
        return false;
    }
    true
}

pub fn m2m_through_join_key(join_key: &str) -> String {
    let mut s = String::with_capacity(join_key.len() + 9);
    s.push_str(join_key);
    s.push_str("__through");
    s
}

pub fn resolve_mti_join_key(
    base_join_key: Option<&str>,
    field_parent_join_key: Option<&str>,
) -> Option<String> {
    match (base_join_key, field_parent_join_key) {
        (_, None) => base_join_key.map(str::to_owned),
        (None, Some(fp)) => Some(fp.to_owned()),
        (Some(base), Some(fp)) => {
            let suffix = fp.strip_prefix("__mti_").unwrap_or(fp);
            Some(format!("{base}__ptr_{suffix}"))
        }
    }
}

pub fn scalar_contains_outer_ref(expr: &ScalarExpr) -> bool {
    match expr {
        ScalarExpr::OuterCol { .. } | ScalarExpr::OuterExpr { .. } => true,
        ScalarExpr::Col(_) | ScalarExpr::Lit(_) | ScalarExpr::JsonExtract { .. } => false,
        ScalarExpr::BinOp { left, right, .. } => {
            scalar_contains_outer_ref(left) || scalar_contains_outer_ref(right)
        }
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => {
            args.iter().any(scalar_contains_outer_ref)
        }
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg)
        | ScalarExpr::Unaliased(arg) => scalar_contains_outer_ref(arg),
        ScalarExpr::NullIf { a, b } => scalar_contains_outer_ref(a) || scalar_contains_outer_ref(b),
        ScalarExpr::JsonObject(pairs) => pairs.iter().any(|(_, v)| scalar_contains_outer_ref(v)),
        ScalarExpr::Case { .. }
        | ScalarExpr::Subquery(_)
        | ScalarExpr::Exists(_)
        | ScalarExpr::Window(_)
        | ScalarExpr::ExtFunc(_)
        | ScalarExpr::CoverageExt(_)
        | ScalarExpr::Agg(_) => true,
    }
}

fn lhs_needs_outer_binding(expr: &ScalarExpr, scope: usize) -> bool {
    if scope != 1 || !matches!(expr, ScalarExpr::Case { .. } | ScalarExpr::Subquery(_)) {
        return scalar_contains_outer_ref(expr);
    }

    struct OuterRefCheck(bool);

    impl crate::ir::GroupingColumns for OuterRefCheck {
        fn add_outer(&mut self, _: &ScalarExpr) {
            self.0 = true;
        }
    }

    let mut refs = OuterRefCheck(false);
    expr.collect_ungrouped_col_refs(&mut refs);
    refs.0
}

pub fn bind_outer_cols_in_filter(
    node: &mut FilterNode,
    mapping: &HashMap<String, ColRef>,
) -> bool {
    bind_outer_cols_at(node, mapping, 1)
}

fn bind_outer_cols_at(
    node: &mut FilterNode,
    mapping: &HashMap<String, ColRef>,
    scope: usize,
) -> bool {
    match node {
        FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => true,
        FilterNode::ExprCmp { lhs, rhs, .. } => {
            if lhs_needs_outer_binding(lhs, scope) {
                return false;
            }
            let target = match rhs.as_mut() {
                Some(ScalarExpr::BinOp {
                    op: ArithOp::Add | ArithOp::Sub,
                    left,
                    right,
                }) if scope == 1 && matches!(right.as_ref(), ScalarExpr::Lit(SqlParam::Int(_))) => {
                    Some(left.as_mut())
                }
                expr => expr,
            };
            match target {
                None => true,
                Some(ScalarExpr::OuterCol { col_ref, depth }) => {
                    if *depth != scope || col_ref.join_key.is_some() {
                        return false;
                    }
                    let Some(bound) = mapping.get(&col_ref.col) else {
                        return false;
                    };
                    *col_ref = bound.clone();
                    true
                }
                Some(other) => !scalar_contains_outer_ref(other),
            }
        }
        FilterNode::Xor(nodes) => nodes
            .iter_mut()
            .all(|n| bind_outer_cols_at(n, mapping, scope)),
        FilterNode::And(l, r) | FilterNode::Or(l, r) => {
            bind_outer_cols_at(l, mapping, scope) && bind_outer_cols_at(r, mapping, scope)
        }
        FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
            bind_outer_cols_at(inner, mapping, scope)
        }
        FilterNode::InSubquery { subq, .. } if scope == 1 => {
            bind_outer_cols_at(&mut subq.filter, mapping, 2)
        }
        FilterNode::Exists(_) if scope == 1 => true,
        FilterNode::AggCmp { .. }
        | FilterNode::Exists(_)
        | FilterNode::InSubquery { .. }
        | FilterNode::CombinatorSubquery { .. }
        | FilterNode::ExprInSubquery { .. } => false,
        FilterNode::CoverageExt(ext) => matches!(
            ext.as_ref(),
            CoverageExtFilter::JsonLookup {
                op: JsonLookupOp::HasKey { .. },
                ..
            }
        ),
    }
}

pub fn distinct_order_compatible_with_col(order_by: &[OrderTerm], selected_col: &ColRef) -> bool {
    order_by.iter().all(|term| match &term.target {
        OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => cref == selected_col,
        OrderTarget::Alias(_) | OrderTarget::Expr(_) | OrderTarget::Agg(_) => false,
    })
}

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
pub fn fold_filter_nodes(nodes: Vec<FilterNode>, is_or: bool) -> Option<FilterNode> {
    let mut iter = nodes.into_iter();
    let first = iter.next()?;
    let combined = iter.fold(first, |acc, nxt| {
        if is_or {
            FilterNode::Or(Box::new(acc), Box::new(nxt))
        } else {
            FilterNode::And(Box::new(acc), Box::new(nxt))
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
    use std::sync::{Arc, Mutex};

    use pyo3::PyTraverseError;
    use pyo3::gc::PyVisit;
    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple,
    };

    use super::{
        bind_outer_cols_in_filter, build_local_nullable_map, build_related_name_set,
        distinct_order_compatible_with_col, fold_filter_nodes, is_prohibited_filter_kwarg,
        kinds_comparable, lookup_allowed_by_mask, m2m_through_join_key, mv_hop_allowed_with_sticky,
        resolve_mti_join_key, MvJoinSig, StdLookup, FIELD_FLAG_BINARY, FIELD_FLAG_DATE, FIELD_FLAG_DATETIME,
        FIELD_FLAG_DECIMAL, FIELD_FLAG_FILE, FIELD_FLAG_FK, FIELD_FLAG_JSON, FIELD_FLAG_NULLABLE,
        FIELD_FLAG_PG_ARRAY, FIELD_FLAG_TIME, FIELD_FLAG_UUID, MASK_HAS_WINDOW,
        MASK_OUTER_REF_DEFERRED, VAL_KIND_BOOL, VAL_KIND_DATE, VAL_KIND_DATETIME, VAL_KIND_DECIMAL,
        VAL_KIND_FLOAT, VAL_KIND_INT, VAL_KIND_OTHER, VAL_KIND_STR, VAL_KIND_TIME, VAL_KIND_UUID,
    };
    use crate::coverage_ext::{CoverageExtFilter, JsonLookupOp};
    use crate::ir::{ArithOp, ColRef, FilterNode, JoinSpec, Lookup, ScalarExpr, SelectItem, SqlParam};

    const MAX_Q_DEPTH: usize = 64;
    const MAX_SUBQUERY_DEPTH: usize = 40;
    const JOIN_EDGE_CACHE_MAX: usize = 256;

    #[pyclass(frozen)]
    pub struct FastFilterTypes {
        pub deferred_db_prep_cls: Py<PyAny>,
        pub q_cls: Py<PyAny>,
        pub model_cls: Py<PyAny>,
        pub queryset_cls: Py<PyAny>,
        pub exists_cls: Py<PyAny>,
        pub negated_expr_cls: Py<PyAny>,
        pub f_cls: Py<PyAny>,
        pub outer_ref_cls: Py<PyAny>,
        combined_cls: Py<PyAny>,
        value_cls: Py<PyAny>,
        pub uuid_cls: Py<PyAny>,
        pub datetime_cls: Py<PyAny>,
        pub date_cls: Py<PyAny>,
        pub decimal_cls: Py<PyAny>,
        pub flush_deferred_filter_fn: Option<Py<PyAny>>,
        pub can_use_combined_in_ordering: Option<Py<PyAny>>,
        pub snapshot_nested_in: Option<Py<PyAny>>,
        pub supports_json_has_key: Option<Py<PyAny>>,
        pub exists_default_template: String,
        pub in_none_excludes_null: bool,
        pub int_type_addr: usize,
        pub str_type_addr: usize,
        pub float_type_addr: usize,
        pub tuple_type_addr: usize,
        pub list_type_addr: usize,
        pub set_type_addr: usize,
        pub frozenset_type_addr: usize,
        pub dict_type_addr: usize,
        pub dict_keys_type_addr: usize,
        pub dict_values_type_addr: usize,
        pub q_type_addr: usize,
        pub queryset_type_addr: usize,
        pub exists_type_addr: usize,
        pub negated_expr_type_addr: usize,
        pub f_type_addr: usize,
        pub outer_ref_type_addr: usize,
        pub uuid_type_addr: usize,
        pub datetime_type_addr: usize,
        pub date_type_addr: usize,
        pub decimal_type_addr: usize,
    }

    #[pymethods]
    impl FastFilterTypes {
        #[new]
        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (deferred_db_prep_cls, q_cls, model_cls, queryset_cls, exists_cls, negated_expr_cls, f_cls, outer_ref_cls, uuid_cls, datetime_cls, date_cls, decimal_cls, flush_deferred_filter_fn=None, in_none_excludes_null=false, can_use_combined_in_ordering=None, snapshot_nested_in=None, supports_json_has_key=None))]
        fn new(
            py: Python<'_>,
            deferred_db_prep_cls: Bound<'_, PyAny>,
            q_cls: Bound<'_, PyAny>,
            model_cls: Bound<'_, PyAny>,
            queryset_cls: Bound<'_, PyAny>,
            exists_cls: Bound<'_, PyAny>,
            negated_expr_cls: Bound<'_, PyAny>,
            f_cls: Bound<'_, PyAny>,
            outer_ref_cls: Bound<'_, PyAny>,
            uuid_cls: Bound<'_, PyAny>,
            datetime_cls: Bound<'_, PyAny>,
            date_cls: Bound<'_, PyAny>,
            decimal_cls: Bound<'_, PyAny>,
            flush_deferred_filter_fn: Option<Bound<'_, PyAny>>,
            in_none_excludes_null: bool,
            can_use_combined_in_ordering: Option<Bound<'_, PyAny>>,
            snapshot_nested_in: Option<Bound<'_, PyAny>>,
            supports_json_has_key: Option<Bound<'_, PyAny>>,
        ) -> PyResult<Self> {
            let expressions = py.import("django.db.models.expressions")?;
            let exists_default_template: String = exists_cls
                .getattr(intern!(py, "template"))?
                .extract()?;
            let empty_dict = PyDict::new(py);
            let dict_keys_type_addr = empty_dict
                .call_method0(intern!(py, "keys"))?
                .get_type_ptr() as usize;
            let dict_values_type_addr = empty_dict
                .call_method0(intern!(py, "values"))?
                .get_type_ptr() as usize;
            Ok(Self {
                q_type_addr: q_cls.as_ptr() as usize,
                queryset_type_addr: queryset_cls.as_ptr() as usize,
                exists_type_addr: exists_cls.as_ptr() as usize,
                negated_expr_type_addr: negated_expr_cls.as_ptr() as usize,
                f_type_addr: f_cls.as_ptr() as usize,
                outer_ref_type_addr: outer_ref_cls.as_ptr() as usize,
                uuid_type_addr: uuid_cls.as_ptr() as usize,
                datetime_type_addr: datetime_cls.as_ptr() as usize,
                date_type_addr: date_cls.as_ptr() as usize,
                decimal_type_addr: decimal_cls.as_ptr() as usize,
                int_type_addr: py.get_type::<PyInt>().as_ptr() as usize,
                str_type_addr: py.get_type::<PyString>().as_ptr() as usize,
                float_type_addr: py.get_type::<PyFloat>().as_ptr() as usize,
                tuple_type_addr: py.get_type::<PyTuple>().as_ptr() as usize,
                list_type_addr: py.get_type::<PyList>().as_ptr() as usize,
                set_type_addr: py.get_type::<PySet>().as_ptr() as usize,
                frozenset_type_addr: py.get_type::<PyFrozenSet>().as_ptr() as usize,
                dict_type_addr: py.get_type::<PyDict>().as_ptr() as usize,
                dict_keys_type_addr,
                dict_values_type_addr,
                deferred_db_prep_cls: deferred_db_prep_cls.unbind(),
                q_cls: q_cls.unbind(),
                model_cls: model_cls.unbind(),
                queryset_cls: queryset_cls.unbind(),
                exists_cls: exists_cls.unbind(),
                negated_expr_cls: negated_expr_cls.unbind(),
                f_cls: f_cls.unbind(),
                outer_ref_cls: outer_ref_cls.unbind(),
                combined_cls: expressions.getattr("CombinedExpression")?.unbind(),
                value_cls: expressions.getattr("Value")?.unbind(),
                uuid_cls: uuid_cls.unbind(),
                datetime_cls: datetime_cls.unbind(),
                date_cls: date_cls.unbind(),
                decimal_cls: decimal_cls.unbind(),
                flush_deferred_filter_fn: flush_deferred_filter_fn.map(Bound::unbind),
                can_use_combined_in_ordering: can_use_combined_in_ordering.map(Bound::unbind),
                snapshot_nested_in: snapshot_nested_in.map(Bound::unbind),
                supports_json_has_key: supports_json_has_key.map(Bound::unbind),
                exists_default_template,
                in_none_excludes_null,
            })
        }
    }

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
        pub is_time: bool,
        pub is_decimal: bool,
        pub is_json: bool,
        pub is_pg_array: bool,
        pub is_binary: bool,
        pub fk_rel_model: Option<Py<PyAny>>,
        pub fk_target_att: Option<Py<PyString>>,
        pub fk_target_col: Option<String>,
        pub fk_related_field_names: HashSet<String>,
        pub target_field: Py<PyAny>,
        pub field_dict: Py<PyDict>,
        pub class_lookups_fn: Option<Py<PyAny>>,
        pub expected_class_lookups: Option<Py<PyAny>>,
        pub std_lookup_mask: u32,
    }

    impl FastFieldMeta {
        #[inline]
        pub fn value_kind(&self) -> u8 {
            match self.fast_type_tag {
                1 => VAL_KIND_INT,
                4 => VAL_KIND_FLOAT,
                2 => VAL_KIND_STR,
                3 => VAL_KIND_BOOL,
                _ => {
                    if self.is_file {
                        VAL_KIND_STR
                    } else if self.is_decimal {
                        VAL_KIND_DECIMAL
                    } else if self.is_date {
                        VAL_KIND_DATE
                    } else if self.is_datetime {
                        VAL_KIND_DATETIME
                    } else if self.is_time {
                        VAL_KIND_TIME
                    } else if self.is_uuid {
                        VAL_KIND_UUID
                    } else {
                        VAL_KIND_OTHER
                    }
                }
            }
        }
    }

    pub struct CachedTargetMeta {
        pub schema_entry: Py<PyAny>,
        pub target_schema: Py<PyAny>,
        pub target_rust_meta: Py<RustSchemaMeta>,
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
        pub cached_target: Mutex<Option<CachedTargetMeta>>,
    }

    pub struct FastReverseFkMeta {
        pub query_name: String,
        pub cache_name: String,
        pub local_col: String,
        pub source_join_key: Option<String>,
        pub target_table: String,
        pub target_fk_col: String,
        pub is_one_to_one: bool,
        pub reverse_cache_name: Option<String>,
        pub target_model: Py<PyAny>,
        pub target_model_dict: Py<PyAny>,
        pub target_model_meta: Py<PyAny>,
        pub related_field_names: HashSet<String>,
        pub cached_target: Mutex<Option<CachedTargetMeta>>,
    }

    pub struct FastM2mMeta {
        pub query_name: String,
        pub cache_name: String,
        pub local_col: String,
        pub source_join_key: Option<String>,
        pub through_table: String,
        pub through_query_name: Option<String>,
        pub through_local_col: String,
        pub through_target_col: String,
        pub through_model: Py<PyAny>,
        pub through_model_dict: Py<PyAny>,
        pub through_model_meta: Py<PyAny>,
        pub target_table: String,
        pub target_pk_col: String,
        pub target_model: Py<PyAny>,
        pub target_model_dict: Py<PyAny>,
        pub target_model_meta: Py<PyAny>,
        pub related_field_names: HashSet<String>,
        pub cached_through: Mutex<Option<CachedTargetMeta>>,
        pub cached_target: Mutex<Option<CachedTargetMeta>>,
    }

    pub struct FastMtiParentEdge {
        pub depth: usize,
        pub left_col: String,
        pub right_col: String,
        pub target_table: String,
        pub cache_name: String,
        pub target_model: Py<PyAny>,
        pub target_model_dict: Py<PyAny>,
        pub target_model_meta: Py<PyAny>,
        pub cached_target: Mutex<Option<CachedTargetMeta>>,
    }

    #[pyclass(frozen)]
    pub struct RustSchemaMeta {
        pub table: String,
        pub is_mti: bool,
        pub parent_joins: Vec<FastMtiParentEdge>,
        pub local_nullable_by_col: HashMap<String, bool>,
        pub field_metas: Vec<FastFieldMeta>,
        pub field_indices: HashMap<String, usize>,
        pub field_indices_by_col: HashMap<String, usize>,
        pub pk_field_idx: Option<usize>,
        pub forward_fks: HashMap<String, FastFkMeta>,
        pub reverse_fks: HashMap<String, FastReverseFkMeta>,
        pub m2m_rels: HashMap<String, FastM2mMeta>,
        pub model: Py<PyAny>,
        pub model_meta_dict: Py<PyDict>,
        pub expected_rel_objs: Py<PyAny>,
        pub expected_m2m_fields: Py<PyAny>,
        pub pk_attname: Py<PyString>,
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
        #[pyo3(signature = (
            table,
            is_mti,
            local_cols,
            field_specs,
            field_indices,
            forward_fk_specs,
            reverse_fk_specs,
            m2m_rel_specs,
            model,
            model_meta_dict,
            expected_rel_objs,
            expected_m2m_fields,
            pk_attname,
            join_edge_cls,
            get_target_schema_fn,
            django_settings,
            mti_parent_specs=None,
        ))]
        fn new(
            py: Python<'_>,
            table: String,
            is_mti: bool,
            local_cols: Vec<(String, bool)>,
            field_specs: Vec<Bound<'_, PyTuple>>,
            field_indices: HashMap<String, usize>,
            forward_fk_specs: Vec<Bound<'_, PyTuple>>,
            reverse_fk_specs: Vec<Bound<'_, PyTuple>>,
            m2m_rel_specs: Vec<Bound<'_, PyTuple>>,
            model: Py<PyAny>,
            model_meta_dict: Bound<'_, PyDict>,
            expected_rel_objs: Py<PyAny>,
            expected_m2m_fields: Py<PyAny>,
            pk_attname: Bound<'_, PyString>,
            join_edge_cls: Py<PyAny>,
            get_target_schema_fn: Py<PyAny>,
            django_settings: Py<PyAny>,
            mti_parent_specs: Option<Vec<Bound<'_, PyTuple>>>,
        ) -> PyResult<Self> {
            let local_nullable_by_col = build_local_nullable_map(local_cols);
            let mut field_metas = Vec::with_capacity(field_specs.len());
            let mut field_indices_by_col = HashMap::with_capacity(field_specs.len());
            for (idx, tup) in field_specs.into_iter().enumerate() {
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
                let fk_target_col: Option<String> = if tup.len() > 15 {
                    tup.get_item(15)?.extract()?
                } else {
                    None
                };

                if parent_join_key.is_none() || !field_indices_by_col.contains_key(&column) {
                    field_indices_by_col.insert(column.clone(), idx);
                }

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
                    is_time: (flags & FIELD_FLAG_TIME) != 0,
                    is_decimal: (flags & FIELD_FLAG_DECIMAL) != 0,
                    is_json: (flags & FIELD_FLAG_JSON) != 0,
                    is_pg_array: (flags & FIELD_FLAG_PG_ARRAY) != 0,
                    is_binary: (flags & FIELD_FLAG_BINARY) != 0,
                    fk_rel_model,
                    fk_target_att,
                    fk_target_col,
                    fk_related_field_names: build_related_name_set(fk_rel_names_vec),
                    target_field,
                    field_dict,
                    class_lookups_fn,
                    expected_class_lookups,
                    std_lookup_mask,
                });
            }

            let pk_field_idx = field_indices.get("pk").copied();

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
                        cached_target: Mutex::new(None),
                    },
                );
            }

            let mut reverse_fks = HashMap::with_capacity(reverse_fk_specs.len());
            for tup in reverse_fk_specs {
                let query_name: String = tup.get_item(0)?.extract()?;
                let cache_name: String = tup.get_item(1)?.extract()?;
                let local_col: String = tup.get_item(2)?.extract()?;
                let source_join_key: Option<String> = tup.get_item(3)?.extract()?;
                let target_table: String = tup.get_item(4)?.extract()?;
                let target_fk_col: String = tup.get_item(5)?.extract()?;
                let is_one_to_one: bool = tup.get_item(6)?.extract()?;
                let reverse_cache_name: Option<String> = tup.get_item(7)?.extract()?;
                let target_model = tup.get_item(8)?.unbind();
                let target_model_dict = tup.get_item(9)?.unbind();
                let target_model_meta = tup.get_item(10)?.unbind();
                let rel_names_vec: Vec<String> = tup.get_item(11)?.extract()?;
                reverse_fks.insert(
                    query_name.clone(),
                    FastReverseFkMeta {
                        query_name,
                        cache_name,
                        local_col,
                        source_join_key,
                        target_table,
                        target_fk_col,
                        is_one_to_one,
                        reverse_cache_name,
                        target_model,
                        target_model_dict,
                        target_model_meta,
                        related_field_names: build_related_name_set(rel_names_vec),
                        cached_target: Mutex::new(None),
                    },
                );
            }

            let mut m2m_rels = HashMap::with_capacity(m2m_rel_specs.len());
            for tup in m2m_rel_specs {
                let query_name: String = tup.get_item(0)?.extract()?;
                let cache_name: String = tup.get_item(1)?.extract()?;
                let local_col: String = tup.get_item(2)?.extract()?;
                let source_join_key: Option<String> = tup.get_item(3)?.extract()?;
                let through_table: String = tup.get_item(4)?.extract()?;
                let through_query_name: Option<String> = tup.get_item(16)?.extract()?;
                let through_local_col: String = tup.get_item(5)?.extract()?;
                let through_target_col: String = tup.get_item(6)?.extract()?;
                let through_model = tup.get_item(7)?.unbind();
                let through_model_dict = tup.get_item(8)?.unbind();
                let through_model_meta = tup.get_item(9)?.unbind();
                let target_table: String = tup.get_item(10)?.extract()?;
                let target_pk_col: String = tup.get_item(11)?.extract()?;
                let target_model = tup.get_item(12)?.unbind();
                let target_model_dict = tup.get_item(13)?.unbind();
                let target_model_meta = tup.get_item(14)?.unbind();
                let rel_names_vec: Vec<String> = tup.get_item(15)?.extract()?;
                m2m_rels.insert(
                    query_name.clone(),
                    FastM2mMeta {
                        query_name,
                        cache_name,
                        local_col,
                        source_join_key,
                        through_table,
                        through_query_name,
                        through_local_col,
                        through_target_col,
                        through_model,
                        through_model_dict,
                        through_model_meta,
                        target_table,
                        target_pk_col,
                        target_model,
                        target_model_dict,
                        target_model_meta,
                        related_field_names: build_related_name_set(rel_names_vec),
                        cached_through: Mutex::new(None),
                        cached_target: Mutex::new(None),
                    },
                );
            }

            let mut parent_joins = Vec::new();
            if let Some(specs) = mti_parent_specs {
                parent_joins.reserve(specs.len());
                for tup in specs {
                    let depth: usize = tup.get_item(0)?.extract()?;
                    let left_col: String = tup.get_item(1)?.extract()?;
                    let right_col: String = tup.get_item(2)?.extract()?;
                    let target_table: String = tup.get_item(3)?.extract()?;
                    let cache_name: String = tup.get_item(4)?.extract()?;
                    let target_model = tup.get_item(5)?.unbind();
                    let target_model_dict = tup.get_item(6)?.unbind();
                    let target_model_meta = tup.get_item(7)?.unbind();
                    parent_joins.push(FastMtiParentEdge {
                        depth,
                        left_col,
                        right_col,
                        target_table,
                        cache_name,
                        target_model,
                        target_model_dict,
                        target_model_meta,
                        cached_target: Mutex::new(None),
                    });
                }
            }

            Ok(Self {
                table,
                is_mti,
                parent_joins,
                local_nullable_by_col,
                field_metas,
                field_indices,
                field_indices_by_col,
                pk_field_idx,
                forward_fks,
                reverse_fks,
                m2m_rels,
                model,
                model_meta_dict: model_meta_dict.unbind(),
                expected_rel_objs,
                expected_m2m_fields,
                pk_attname: pk_attname.unbind(),
                join_edge_cls,
                get_target_schema_fn,
                django_settings,
                stale: AtomicBool::new(false),
                join_edge_cache: PyDict::new(py).unbind(),
            })
        }

        fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
            visit.call(&self.model)?;
            visit.call(&self.model_meta_dict)?;
            visit.call(&self.expected_rel_objs)?;
            visit.call(&self.expected_m2m_fields)?;
            visit.call(&self.pk_attname)?;
            visit.call(&self.join_edge_cls)?;
            visit.call(&self.get_target_schema_fn)?;
            visit.call(&self.django_settings)?;
            visit.call(&self.join_edge_cache)?;
            for field in &self.field_metas {
                visit.call(&field.fk_rel_model)?;
                visit.call(&field.fk_target_att)?;
                visit.call(&field.target_field)?;
                visit.call(&field.field_dict)?;
                visit.call(&field.class_lookups_fn)?;
                visit.call(&field.expected_class_lookups)?;
            }
            for edge in &self.parent_joins {
                visit.call(&edge.target_model)?;
                visit.call(&edge.target_model_dict)?;
                visit.call(&edge.target_model_meta)?;
            }
            for fk in self.forward_fks.values() {
                visit.call(&fk.target_model)?;
                visit.call(&fk.target_model_dict)?;
                visit.call(&fk.target_model_meta)?;
            }
            for fk in self.reverse_fks.values() {
                visit.call(&fk.target_model)?;
                visit.call(&fk.target_model_dict)?;
                visit.call(&fk.target_model_meta)?;
            }
            for rel in self.m2m_rels.values() {
                visit.call(&rel.through_model)?;
                visit.call(&rel.through_model_dict)?;
                visit.call(&rel.through_model_meta)?;
                visit.call(&rel.target_model)?;
                visit.call(&rel.target_model_dict)?;
                visit.call(&rel.target_model_meta)?;
            }
            for slot in self.target_caches() {
                if let Ok(guard) = slot.try_lock()
                    && let Some(target) = guard.as_ref()
                {
                    visit.call(&target.schema_entry)?;
                    visit.call(&target.target_schema)?;
                    visit.call(&target.target_rust_meta)?;
                }
            }
            Ok(())
        }

        fn __clear__(&self) {
            for slot in self.target_caches() {
                let target = slot.try_lock().ok().and_then(|mut guard| guard.take());
                drop(target);
            }
        }

        pub fn is_stale(&self, py: Python<'_>) -> bool {
            !self.check_relations_fresh(py)
        }

        fn field_count(&self) -> usize {
            self.field_indices.len()
        }

        fn forward_fk_count(&self) -> usize {
            self.forward_fks.len()
        }

        fn reverse_fk_count(&self) -> usize {
            self.reverse_fks.len()
        }

        fn m2m_rel_count(&self) -> usize {
            self.m2m_rels.len()
        }

        #[allow(clippy::type_complexity)]
        #[pyo3(signature = (q_obj, types, annotations=None, allow_multi_valued=true, allow_subquery_dbs=true))]
        fn compile_q_filter_fast<'py>(
            &self,
            py: Python<'py>,
            q_obj: &Bound<'py, PyAny>,
            types: &FastFilterTypes,
            annotations: Option<&Bound<'py, PyDict>>,
            allow_multi_valued: bool,
            allow_subquery_dbs: bool,
        ) -> PyResult<
            Option<(
                Option<crate::NativeFilter>,
                Option<Bound<'py, PyDict>>,
                Option<Bound<'py, PyFrozenSet>>,
                bool,
            )>,
        > {
            if !self.check_relations_fresh(py) {
                return Ok(None);
            }
            let eff_ann = annotations.filter(|d| !d.is_empty());
            let mut ctx = FilterBuildCtx {
                py,
                base_schema: self,
                existing_joins: &[],
                existing_mv_sigs: Vec::new(),
                sticky_mv_sigs: Vec::new(),
                opaque_offset: 0,
                pending_joins: Vec::new(),
                added_mv_sigs: Vec::new(),
                new_opaque_values: Vec::new(),
                subquery_dbs: Vec::new(),
                unbound_outer_refs: Vec::new(),
                has_window: false,
                types,
                annotations: eff_ann,
                aggregate_aliases: HashSet::new(),
                allow_mv: allow_multi_valued,
                for_join_on: allow_multi_valued,
                allow_outer_ref: false,
                allow_subquery_dbs,
            };
            match ctx.compile_q(q_obj, 0, false, false, None)? {
                QCompileResult::Fallback => Ok(None),
                QCompileResult::Empty => Ok(Some((None, None, None, false))),
                QCompileResult::Node(node) => {
                    let added_join_edges = ctx.build_added_join_edges()?;
                    let subquery_dbs = ctx.build_subquery_dbs_frozenset()?;
                    let nf = crate::NativeFilter::from_parts(node, ctx.new_opaque_values);
                    Ok(Some((
                        Some(nf),
                        added_join_edges,
                        subquery_dbs,
                        ctx.has_window,
                    )))
                }
            }
        }

        #[allow(clippy::type_complexity, clippy::too_many_arguments)]
        #[pyo3(signature = (plan, args, kwargs, agg_types, filter_types))]
        fn compile_agg_items_fast<'py>(
            &self,
            py: Python<'py>,
            plan: &crate::NativeQueryPlan,
            args: &Bound<'py, PyTuple>,
            kwargs: &Bound<'py, PyDict>,
            agg_types: &crate::fast_agg::py_fast_agg::FastAggTypes,
            filter_types: &FastFilterTypes,
        ) -> PyResult<
            Option<(
                Option<crate::NativeQueryPlan>,
                Bound<'py, PyList>,
                Bound<'py, PyTuple>,
                Bound<'py, PyTuple>,
                Bound<'py, PyTuple>,
                bool,
                Option<Bound<'py, PyFrozenSet>>,
            )>,
        > {
            crate::fast_agg::py_fast_agg::compile_agg_items_fast_inner(
                py,
                self,
                plan,
                args,
                kwargs,
                agg_types,
                filter_types,
            )
        }
    }

    impl RustSchemaMeta {
        fn target_caches(&self) -> impl Iterator<Item = &Mutex<Option<CachedTargetMeta>>> {
            self.parent_joins
                .iter()
                .map(|edge| &edge.cached_target)
                .chain(self.forward_fks.values().map(|fk| &fk.cached_target))
                .chain(self.reverse_fks.values().map(|fk| &fk.cached_target))
                .chain(
                    self.m2m_rels
                        .values()
                        .flat_map(|rel| [&rel.cached_target, &rel.cached_through]),
                )
        }

        #[inline]
        pub fn get_field(&self, lookup_name: &str) -> Option<&FastFieldMeta> {
            self.field_indices
                .get(lookup_name)
                .map(|&idx| &self.field_metas[idx])
        }

        #[inline]
        pub fn get_field_by_col(&self, col: &str) -> Option<&FastFieldMeta> {
            self.field_indices_by_col
                .get(col)
                .map(|&idx| &self.field_metas[idx])
        }

        #[inline]
        pub fn pk_field(&self) -> Option<&FastFieldMeta> {
            self.pk_field_idx.map(|idx| &self.field_metas[idx])
        }

        #[inline]
        pub fn mark_stale(&self) {
            self.stale.store(true, Ordering::Relaxed);
        }

        #[inline]
        pub fn check_relations_fresh(&self, py: Python<'_>) -> bool {
            if self.stale.load(Ordering::Relaxed) {
                return false;
            }
            let mdict = self.model_meta_dict.bind(py);
            let rel_ok = mdict
                .get_item(intern!(py, "related_objects"))
                .ok()
                .flatten()
                .is_some_and(|cur| cur.is(self.expected_rel_objs.bind(py)));
            if !rel_ok {
                self.mark_stale();
                return false;
            }
            let m2m_ok = mdict
                .get_item(intern!(py, "many_to_many"))
                .ok()
                .flatten()
                .is_some_and(|cur| cur.is(self.expected_m2m_fields.bind(py)));
            if !m2m_ok {
                self.mark_stale();
                return false;
            }
            true
        }
    }

    #[derive(Clone)]
    pub(crate) struct UnboundOuterRef {
        name: String,
        lhs_kind: u8,
        nested: Option<Arc<Py<PyAny>>>,
    }

    pub struct FastFilterOutput<'py> {
        pub filter_node: Option<FilterNode>,
        pub added_joins: Vec<JoinSpec>,
        pub added_join_edges: Option<Bound<'py, PyDict>>,
        pub added_mv_entries: Option<Bound<'py, PyFrozenSet>>,
        pub subquery_dbs: Option<Bound<'py, PyFrozenSet>>,
        pub(crate) unbound_outer_refs: Vec<UnboundOuterRef>,
        pub has_window: bool,
        pub new_opaque_values: Vec<Py<PyAny>>,
        pub snap_args: Option<Bound<'py, PyTuple>>,
        pub snap_kwargs: Option<Bound<'py, PyDict>>,
    }

    pub(crate) struct ResolvedHop<'py> {
        pub(crate) join_key: String,
        pub(crate) parent_join_key: Option<String>,
        pub(crate) left_col: String,
        pub(crate) target_table: String,
        pub(crate) right_col: String,
        pub(crate) nullable: bool,
        pub(crate) is_multi_valued: bool,
        pub(crate) is_mti_parent: bool,
        pub(crate) cache_name: String,
        pub(crate) reverse_cache_name: Option<String>,
        pub(crate) target_schema: Bound<'py, PyAny>,
        pub(crate) target_rust_meta: Py<RustSchemaMeta>,
    }

    pub(crate) struct PendingJoin<'py> {
        pub(crate) join_spec: JoinSpec,
        pub(crate) is_multi_valued: bool,
        pub(crate) is_mti_parent: bool,
        pub(crate) cache_name: String,
        pub(crate) reverse_cache_name: Option<String>,
        pub(crate) target_schema: Bound<'py, PyAny>,
    }

    pub(crate) struct FilterBuildCtx<'a, 'py> {
        pub(crate) py: Python<'py>,
        pub(crate) base_schema: &'a RustSchemaMeta,
        pub(crate) existing_joins: &'a [JoinSpec],
        pub(crate) existing_mv_sigs: Vec<MvJoinSig>,
        pub(crate) sticky_mv_sigs: Vec<MvJoinSig>,
        pub(crate) opaque_offset: usize,
        pub(crate) pending_joins: Vec<PendingJoin<'py>>,
        pub(crate) added_mv_sigs: Vec<MvJoinSig>,
        pub(crate) new_opaque_values: Vec<Py<PyAny>>,
        pub(crate) subquery_dbs: Vec<String>,
        pub(crate) unbound_outer_refs: Vec<UnboundOuterRef>,
        pub(crate) has_window: bool,
        pub(crate) types: &'a FastFilterTypes,
        pub(crate) annotations: Option<&'a Bound<'py, PyDict>>,
        pub(crate) aggregate_aliases: HashSet<&'a str>,
        pub(crate) allow_mv: bool,
        pub(crate) for_join_on: bool,
        pub(crate) allow_outer_ref: bool,
        pub(crate) allow_subquery_dbs: bool,
    }

    pub(crate) enum QCompileResult {
        Node(FilterNode),
        Empty,
        Fallback,
    }

    enum AtomCompileResult<'py> {
        Node(FilterNode, Option<Bound<'py, PyAny>>),
        Fallback,
    }

    fn ordering_matches(
        cur_ord: &Bound<'_, PyAny>,
        ord_snap: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        if ord_snap.is_none() {
            if let Ok(lst) = cur_ord.cast::<PyList>() {
                return Ok(lst.is_empty());
            }
            if let Ok(tup) = cur_ord.cast::<PyTuple>() {
                return Ok(tup.is_empty());
            }
            return Ok(!cur_ord.is_truthy()?);
        }
        if let (Ok(cur_lst), Ok(snap_lst)) = (cur_ord.cast::<PyList>(), ord_snap.cast::<PyList>()) {
            let n = snap_lst.len();
            if cur_lst.len() != n {
                return Ok(false);
            }
            for i in 0..n {
                let a = cur_lst.get_item(i)?;
                let b = snap_lst.get_item(i)?;
                if !a.is(&b) && !a.eq(&b)? {
                    return Ok(false);
                }
            }
            return Ok(true);
        }
        if let (Ok(cur_tup), Ok(snap_tup)) =
            (cur_ord.cast::<PyTuple>(), ord_snap.cast::<PyTuple>())
        {
            let n = snap_tup.len();
            if cur_tup.len() != n {
                return Ok(false);
            }
            for i in 0..n {
                let a = cur_tup.get_item(i)?;
                let b = snap_tup.get_item(i)?;
                if !a.is(&b) && !a.eq(&b)? {
                    return Ok(false);
                }
            }
            return Ok(true);
        }
        cur_ord.eq(ord_snap)
    }

    fn ordering_entry_valid(
        py: Python<'_>,
        entry: &Bound<'_, PyTuple>,
        target_model_meta: &Py<PyAny>,
    ) -> PyResult<bool> {
        if entry.len() != 4 {
            return Ok(false);
        }
        let ord_snap = entry.get_item(2)?;
        let cur_ord = target_model_meta
            .bind(py)
            .getattr(intern!(py, "ordering"))?;
        if !ordering_matches(&cur_ord, &ord_snap)? {
            return Ok(false);
        }
        let deps_any = entry.get_item(3)?;
        let Ok(deps) = deps_any.cast::<PyTuple>() else {
            return Ok(false);
        };
        for i in 0..deps.len() {
            let dep_item = deps.get_item(i)?;
            let Ok(dep_pair) = dep_item.cast::<PyTuple>() else {
                return Ok(false);
            };
            if dep_pair.len() != 2 {
                return Ok(false);
            }
            let rel_meta = dep_pair.get_item(0)?;
            let rel_snap = dep_pair.get_item(1)?;
            let rel_cur = rel_meta.getattr(intern!(py, "ordering"))?;
            if !ordering_matches(&rel_cur, &rel_snap)? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn resolve_model_target<'py>(
        py: Python<'py>,
        base_schema: &RustSchemaMeta,
        target_model: &Py<PyAny>,
        target_model_dict: &Py<PyAny>,
        target_model_meta: &Py<PyAny>,
        cache_slot: &Mutex<Option<CachedTargetMeta>>,
    ) -> PyResult<Option<(Bound<'py, PyAny>, Py<RustSchemaMeta>)>> {
        let mp = target_model_dict.bind(py);
        let cur_entry_opt = mp.get_item(intern!(py, "_stochelo_schema_entry")).ok();

        let cached_snapshot = cache_slot.lock().ok().and_then(|guard| {
            guard.as_ref().map(|c| {
                (
                    c.schema_entry.clone_ref(py),
                    c.target_schema.clone_ref(py),
                    c.target_rust_meta.clone_ref(py),
                )
            })
        });

        if let Some((cached_entry, cached_schema, cached_rm)) = cached_snapshot {
            if let Some(cur_entry_any) = &cur_entry_opt
                && cur_entry_any.is(cached_entry.bind(py))
                && let Ok(entry_tup) = cur_entry_any.cast::<PyTuple>()
                && ordering_entry_valid(py, entry_tup, target_model_meta)?
            {
                let rm_ref = cached_rm.get();
                if (!rm_ref.is_mti || !rm_ref.parent_joins.is_empty())
                    && rm_ref.check_relations_fresh(py)
                {
                    return Ok(Some((cached_schema.into_bound(py), cached_rm)));
                }
            }
            if let Ok(mut guard) = cache_slot.lock() {
                *guard = None;
            }
        }

        if let Some(cur_entry_any) = &cur_entry_opt
            && let Ok(entry_tup) = cur_entry_any.cast::<PyTuple>()
            && ordering_entry_valid(py, entry_tup, target_model_meta)?
        {
            let schema_obj = entry_tup.get_item(0)?;
            if !schema_obj.is_none()
                && let Ok(sdict_any) = schema_obj.getattr(intern!(py, "__dict__"))
                && let Ok(sdict) = sdict_any.cast::<PyDict>()
                && let Some(rm_any) = sdict.get_item(intern!(py, "_rust_schema_meta"))?
                && let Ok(rm_bound) = rm_any.cast::<RustSchemaMeta>()
            {
                let rm_ref = rm_bound.get();
                if (!rm_ref.is_mti || !rm_ref.parent_joins.is_empty())
                    && rm_ref.check_relations_fresh(py)
                {
                    let rm_py = rm_bound.clone().unbind();
                    if let Ok(mut guard) = cache_slot.lock() {
                        *guard = Some(CachedTargetMeta {
                            schema_entry: cur_entry_any.clone().unbind(),
                            target_schema: schema_obj.clone().unbind(),
                            target_rust_meta: rm_py.clone_ref(py),
                        });
                    }
                    return Ok(Some((schema_obj, rm_py)));
                }
            }
        }

        let res = base_schema
            .get_target_schema_fn
            .bind(py)
            .call1((target_model.bind(py),))?;
        if res.is_none() {
            return Ok(None);
        }
        let pair = res.cast::<PyTuple>()?;
        let schema_obj = pair.get_item(0)?;
        let rm_item = pair.get_item(1)?;
        let rm_bound = rm_item.cast::<RustSchemaMeta>()?;
        if rm_bound.get().is_mti && rm_bound.get().parent_joins.is_empty() {
            return Ok(None);
        }
        let rm_py = rm_bound.clone().unbind();
        if let Ok(fresh_entry) = mp.get_item(intern!(py, "_stochelo_schema_entry"))
            && let Ok(mut guard) = cache_slot.lock()
        {
            *guard = Some(CachedTargetMeta {
                schema_entry: fresh_entry.unbind(),
                target_schema: schema_obj.clone().unbind(),
                target_rust_meta: rm_py.clone_ref(py),
            });
        }
        Ok(Some((schema_obj, rm_py)))
    }

    fn resolve_schema_obj_rust_meta<'py>(
        py: Python<'py>,
        base_schema: &RustSchemaMeta,
        schema_obj: &Bound<'py, PyAny>,
    ) -> PyResult<Option<Py<RustSchemaMeta>>> {
        if let Ok(sdict_any) = schema_obj.getattr(intern!(py, "__dict__"))
            && let Ok(sdict) = sdict_any.cast::<PyDict>()
            && let Some(rm_any) = sdict.get_item(intern!(py, "_rust_schema_meta"))?
            && let Ok(rm_bound) = rm_any.cast::<RustSchemaMeta>()
            && rm_bound.get().check_relations_fresh(py)
        {
            return Ok(Some(rm_bound.clone().unbind()));
        }
        let model = schema_obj.getattr(intern!(py, "model"))?;
        let res = base_schema.get_target_schema_fn.bind(py).call1((model,))?;
        if res.is_none() {
            return Ok(None);
        }
        let pair = res.cast::<PyTuple>()?;
        let rm_item = pair.get_item(1)?;
        let rm_bound = rm_item.cast::<RustSchemaMeta>()?;
        Ok(Some(rm_bound.clone().unbind()))
    }

    fn parse_existing_mv(existing_mv: Option<&Bound<'_, PyAny>>) -> PyResult<Option<Vec<MvJoinSig>>> {
        let Some(mv_obj) = existing_mv else {
            return Ok(Some(Vec::new()));
        };
        if mv_obj.is_none() {
            return Ok(Some(Vec::new()));
        }
        let Ok(fset) = mv_obj.cast::<PyFrozenSet>() else {
            return Ok(None);
        };
        if fset.is_empty() {
            return Ok(Some(Vec::new()));
        }
        let mut out = Vec::with_capacity(fset.len());
        for item in fset.iter() {
            let Ok(tup) = item.cast::<PyTuple>() else {
                return Ok(None);
            };
            if tup.len() != 5 {
                return Ok(None);
            }
            let join_key: String = tup.get_item(0)?.extract()?;
            let parent_join_key: Option<String> = tup.get_item(1)?.extract()?;
            let left_col: String = tup.get_item(2)?.extract()?;
            let target_table: String = tup.get_item(3)?.extract()?;
            let right_col: String = tup.get_item(4)?.extract()?;
            out.push(MvJoinSig {
                join_key,
                parent_join_key,
                left_col,
                target_table,
                right_col,
            });
        }
        Ok(Some(out))
    }

    impl<'a, 'py> FilterBuildCtx<'a, 'py> {
        pub(crate) fn new_for_agg(
            py: Python<'py>,
            base_schema: &'a RustSchemaMeta,
            existing_joins: &'a [JoinSpec],
            types: &'a FastFilterTypes,
        ) -> Self {
            Self {
                py,
                base_schema,
                existing_joins,
                existing_mv_sigs: Vec::new(),
                sticky_mv_sigs: Vec::new(),
                opaque_offset: 0,
                pending_joins: Vec::new(),
                added_mv_sigs: Vec::new(),
                new_opaque_values: Vec::new(),
                subquery_dbs: Vec::new(),
                unbound_outer_refs: Vec::new(),
                has_window: false,
                types,
                annotations: None,
                aggregate_aliases: HashSet::new(),
                allow_mv: true,
                for_join_on: true,
                allow_outer_ref: false,
                allow_subquery_dbs: true,
            }
        }

        #[inline]
        pub(crate) fn push_opaque(&mut self, obj: Py<PyAny>) -> SqlParam {
            let idx = self.opaque_offset + self.new_opaque_values.len();
            self.new_opaque_values.push(obj);
            SqlParam::OpaqueIndex(idx)
        }

        #[inline]
        fn is_queryset(&self, val: &Bound<'py, PyAny>) -> PyResult<bool> {
            if val.get_type_ptr() as usize == self.types.queryset_type_addr {
                return Ok(true);
            }
            val.is_instance(self.types.queryset_cls.bind(self.py))
        }

        fn snapshot_negated_exists(
            &self,
            inner: &Bound<'py, PyAny>,
        ) -> PyResult<Bound<'py, PyAny>> {
            let snapshot = inner.call_method0(intern!(self.py, "copy"))?;
            self.types.negated_expr_cls.bind(self.py).call1((snapshot,))
        }

        fn snapshot_queryset(&self, qs: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
            self.types
                .queryset_cls
                .bind(self.py)
                .call_method1(intern!(self.py, "_clone"), (qs,))
        }

        pub(crate) fn references_aggregate(&self, name: &str) -> bool {
            !self.aggregate_aliases.is_empty()
                && (self.aggregate_aliases.contains(name)
                    || name
                        .match_indices("__")
                        .any(|(idx, _)| self.aggregate_aliases.contains(&name[..idx])))
        }

        #[inline]
        fn references_annotation(&self, name: &str) -> PyResult<bool> {
            let Some(annotations) = self.annotations else {
                return Ok(false);
            };
            for (end, _) in name.match_indices("__") {
                if annotations.contains(&name[..end])? {
                    return Ok(true);
                }
            }
            annotations.contains(name)
        }

        fn push_subquery_db(&mut self, db: String) {
            if !self.subquery_dbs.iter().any(|existing| existing == &db) {
                self.subquery_dbs.push(db);
            }
        }

        fn collect_qs_subquery_dbs(&mut self, inner_qs: &Bound<'py, PyAny>) -> PyResult<bool> {
            let mut local_dbs: Vec<String> = Vec::new();
            let inner_db = inner_qs.getattr(intern!(self.py, "_db"))?;
            if !inner_db.is_none() {
                let Ok(s) = inner_db.extract::<String>() else {
                    return Ok(false);
                };
                local_dbs.push(s);
            }
            let nested = inner_qs.getattr(intern!(self.py, "_native_subquery_dbs"))?;
            if nested.is_truthy()? {
                if let Ok(fs) = nested.cast::<PyFrozenSet>() {
                    for item in fs.iter() {
                        let Ok(s) = item.extract::<String>() else {
                            return Ok(false);
                        };
                        local_dbs.push(s);
                    }
                } else {
                    return Ok(false);
                }
            }
            if !local_dbs.is_empty() && !self.allow_subquery_dbs {
                return Ok(false);
            }
            for db in local_dbs {
                self.push_subquery_db(db);
            }
            Ok(true)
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
            let prep = self.types.deferred_db_prep_cls.bind(self.py).call1((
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
            snapshot: &mut Option<Bound<'py, PyAny>>,
        ) -> PyResult<Option<SqlParam>> {
            let raw_vt = raw_val.get_type_ptr() as usize;
            let val: &Bound<'py, PyAny> = if field.is_fk
                && raw_vt != self.types.int_type_addr
                && raw_vt != self.types.str_type_addr
                && raw_vt != self.types.uuid_type_addr
                && raw_val.is_instance(self.types.model_cls.bind(self.py))?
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
                snapshot.insert(target_val)
            } else {
                raw_val
            };

            let vt_addr = val.get_type_ptr() as usize;
            match field.fast_type_tag {
                1 => {
                    if vt_addr != self.types.int_type_addr
                        && (!val.is_instance_of::<PyInt>()
                            || val.is_instance_of::<PyBool>()
                            || !crate::py_bindings::uses_builtin_int_conversion(val)?)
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
                    if vt_addr == self.types.str_type_addr || val.is_instance_of::<PyString>() {
                        return Ok(val.extract::<String>().ok().map(SqlParam::Str));
                    }
                    if vt_addr == self.types.uuid_type_addr {
                        return Ok(val.str()?.extract::<String>().ok().map(SqlParam::Str));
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
                    if vt_addr == self.types.float_type_addr || vt_addr == self.types.int_type_addr
                    {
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
                if vt_addr == self.types.uuid_type_addr {
                    return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                }
                if vt_addr == self.types.str_type_addr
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
                if vt_addr == self.types.date_type_addr || vt_addr == self.types.datetime_type_addr
                {
                    return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                }
                return Ok(None);
            }

            if field.is_datetime {
                if vt_addr != self.types.datetime_type_addr {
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
                if vt_addr == self.types.decimal_type_addr {
                    if val
                        .call_method0(intern!(self.py, "is_finite"))?
                        .is_truthy()?
                    {
                        return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                    }
                    return Ok(None);
                }
                if vt_addr == self.types.int_type_addr {
                    let dec_val = self.types.decimal_cls.bind(self.py).call1((val,))?;
                    return Ok(Some(self.make_deferred_prep(field, &dec_val, lookup)?));
                }
                if vt_addr == self.types.float_type_addr {
                    let f: f64 = val.extract()?;
                    if f.is_finite() {
                        return Ok(Some(self.make_deferred_prep(field, val, lookup)?));
                    }
                }
                return Ok(None);
            }

            if field.is_file {
                if vt_addr == self.types.str_type_addr {
                    return Ok(val.extract::<String>().ok().map(SqlParam::Str));
                }
                return Ok(None);
            }

            Ok(None)
        }

        fn prep_target_pk(
            &mut self,
            target_meta: &RustSchemaMeta,
            raw_val: &Bound<'py, PyAny>,
            snapshot: &mut Option<Bound<'py, PyAny>>,
        ) -> PyResult<Option<SqlParam>> {
            let Some(pk_field) = target_meta.pk_field() else {
                return Ok(None);
            };
            let raw_vt = raw_val.get_type_ptr() as usize;
            let val: &Bound<'py, PyAny> = if raw_vt != self.types.int_type_addr
                && raw_vt != self.types.str_type_addr
                && raw_vt != self.types.uuid_type_addr
                && raw_val.is_instance(self.types.model_cls.bind(self.py))?
            {
                if !raw_val.is_instance(target_meta.model.bind(self.py))? {
                    return Ok(None);
                }
                let pk_val = raw_val.getattr(target_meta.pk_attname.bind(self.py))?;
                if pk_val.is_none() {
                    return Ok(None);
                }
                snapshot.insert(pk_val)
            } else {
                raw_val
            };
            self.prep_scalar(pk_field, val, StdLookup::Exact, &mut None)
        }

        fn prep_text_value(
            &self,
            field: &FastFieldMeta,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<Option<String>> {
            if field.fast_type_tag != 2 && !field.is_file {
                return Ok(None);
            }
            let vt_addr = val.get_type_ptr() as usize;
            if vt_addr == self.types.str_type_addr {
                return Ok(val.extract::<String>().ok());
            }
            if val.is_instance_of::<PyString>()
                || vt_addr == self.types.int_type_addr
                || (val.is_instance_of::<PyInt>() && !val.is_instance_of::<PyBool>())
                || vt_addr == self.types.uuid_type_addr
            {
                return Ok(val.str()?.extract::<String>().ok());
            }
            Ok(None)
        }

        fn record_mv_sig(&mut self, sig: MvJoinSig) {
            if !self.added_mv_sigs.iter().any(|existing| existing == &sig) {
                self.added_mv_sigs.push(sig);
            }
        }

        fn take_m2m_reference(
            &self,
            hops: &mut Vec<ResolvedHop<'py>>,
            key: &str,
        ) -> Option<(Py<RustSchemaMeta>, ColRef)> {
            let [.., through, target] = hops.as_slice() else {
                return None;
            };
            if !through.is_multi_valued
                || target.join_key != key
                || target.parent_join_key.as_ref() != Some(&through.join_key)
                || !through
                    .target_rust_meta
                    .get()
                    .forward_fks
                    .contains_key(&target.cache_name)
            {
                return None;
            }
            let owner = through.target_rust_meta.clone_ref(self.py);
            let target = hops.pop()?;
            Some((
                owner,
                ColRef {
                    join_key: target.parent_join_key,
                    col: target.left_col,
                },
            ))
        }

        pub(crate) fn resolve_relation_value(
            &self,
            hops: &mut Vec<ResolvedHop<'py>>,
            target: &RustSchemaMeta,
            key: String,
        ) -> Option<(ColRef, u8)> {
            if let Some((through, column)) = self.take_m2m_reference(hops, &key) {
                let field = through.get().get_field_by_col(&column.col)?;
                return Some((column, field.value_kind()));
            }
            let pk = target.pk_field()?;
            Some((ColRef::joined(key, pk.column.clone()), pk.value_kind()))
        }

        pub(crate) fn resolve_joined_column(
            &self,
            hops: &mut Vec<ResolvedHop<'py>>,
            join_key: &str,
            field: &FastFieldMeta,
        ) -> (ColRef, bool) {
            let mut column = ColRef {
                join_key: resolve_mti_join_key(Some(join_key), field.parent_join_key.as_deref()),
                col: field.column.clone(),
            };
            let mut nullable = field.nullable;
            self.trim_joined_column(hops, &mut column, &mut nullable);
            (column, nullable)
        }

        fn trim_joined_column(
            &self,
            hops: &mut Vec<ResolvedHop<'py>>,
            column: &mut ColRef,
            nullable: &mut bool,
        ) -> Option<String> {
            let mut trimmed = None;
            while let Some((edge, prior)) = hops.split_last() {
                if edge.is_mti_parent
                    || edge.is_multi_valued
                    || column.join_key.as_deref() != Some(&edge.join_key)
                    || column.col != edge.right_col
                {
                    break;
                }
                let parent = prior
                    .last()
                    .map_or(self.base_schema, |p| p.target_rust_meta.get());
                let Some(fk) = parent.forward_fks.get(&edge.cache_name) else {
                    break;
                };
                if fk.fk_col != edge.left_col {
                    break;
                }
                if trimmed.is_none() {
                    trimmed = column.join_key.take();
                }
                column.join_key.clone_from(&edge.parent_join_key);
                column.col.clone_from(&edge.left_col);
                *nullable = fk.nullable;
                hops.pop();
            }
            trimmed
        }

        pub(crate) fn commit_hops(&mut self, hops: Vec<ResolvedHop<'py>>) {
            for hop in hops {
                if hop.is_multi_valued {
                    self.record_mv_sig(MvJoinSig {
                        join_key: hop.join_key.clone(),
                        parent_join_key: hop.parent_join_key.clone(),
                        left_col: hop.left_col.clone(),
                        target_table: hop.target_table.clone(),
                        right_col: hop.right_col.clone(),
                    });
                }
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
                    fk_col: hop.left_col,
                    target_table: hop.target_table,
                    target_alias: alias,
                    target_pk_col: hop.right_col,
                    fk_nullable: hop.nullable,
                    target_nullable_by_col,
                    extra_on: None,
                };
                self.pending_joins.push(PendingJoin {
                    join_spec,
                    is_multi_valued: hop.is_multi_valued,
                    is_mti_parent: hop.is_mti_parent,
                    cache_name: hop.cache_name,
                    reverse_cache_name: hop.reverse_cache_name,
                    target_schema: hop.target_schema,
                });
            }
        }

        fn append_mti_parent_hops(
            &self,
            target_meta: &RustSchemaMeta,
            target_join_key: &str,
            path_is_left: bool,
            hops: &mut Vec<ResolvedHop<'py>>,
        ) -> PyResult<bool> {
            if !target_meta.is_mti {
                return Ok(true);
            }
            if target_meta.parent_joins.is_empty() {
                return Ok(false);
            }
            let mut prev_key = target_join_key.to_owned();
            for p_edge in &target_meta.parent_joins {
                let Some((p_schema, p_rust_meta)) = resolve_model_target(
                    self.py,
                    self.base_schema,
                    &p_edge.target_model,
                    &p_edge.target_model_dict,
                    &p_edge.target_model_meta,
                    &p_edge.cached_target,
                )?
                else {
                    return Ok(false);
                };
                let ptr_key = format!("{target_join_key}__ptr_{}", p_edge.depth);
                hops.push(ResolvedHop {
                    join_key: ptr_key.clone(),
                    parent_join_key: Some(prev_key),
                    left_col: p_edge.left_col.clone(),
                    target_table: p_edge.target_table.clone(),
                    right_col: p_edge.right_col.clone(),
                    nullable: path_is_left,
                    is_multi_valued: false,
                    is_mti_parent: true,
                    cache_name: p_edge.cache_name.clone(),
                    reverse_cache_name: None,
                    target_schema: p_schema,
                    target_rust_meta: p_rust_meta,
                });
                prev_key = ptr_key;
            }
            Ok(true)
        }

        fn check_mv_hop_allowed(
            &self,
            sig: &MvJoinSig,
            allow_mv: bool,
            under_negation: bool,
        ) -> bool {
            mv_hop_allowed_with_sticky(
                sig,
                &self.existing_mv_sigs,
                &self.sticky_mv_sigs,
                allow_mv,
                self.for_join_on,
                under_negation,
            )
        }

        #[allow(clippy::type_complexity)]
        pub(crate) fn resolve_hop_chain(
            &self,
            segments: &[&str],
            allow_mv: bool,
            under_negation: bool,
        ) -> PyResult<Option<(Vec<ResolvedHop<'py>>, Py<RustSchemaMeta>, String, bool)>> {
            if segments.is_empty() {
                return Ok(None);
            }
            let mut hops: Vec<ResolvedHop<'py>> = Vec::with_capacity(segments.len() + 1);
            let mut owned_cur_meta: Option<Py<RustSchemaMeta>> = None;
            let mut cur_join_key: Option<String> = None;
            let mut last_is_rev_or_m2m = false;

            for &seg in segments {
                let cur_meta_ref: &RustSchemaMeta = match &owned_cur_meta {
                    Some(rm) => rm.get(),
                    None => self.base_schema,
                };

                if let Some(fk) = cur_meta_ref.forward_fks.get(seg) {
                    let Some((target_schema, target_rust_meta)) = resolve_model_target(
                        self.py,
                        self.base_schema,
                        &fk.target_model,
                        &fk.target_model_dict,
                        &fk.target_model_meta,
                        &fk.cached_target,
                    )?
                    else {
                        return Ok(None);
                    };
                    let target_ref = target_rust_meta.get();
                    if target_ref.is_mti
                        && !target_ref.local_nullable_by_col.contains_key(&fk.target_join_col)
                    {
                        return Ok(None);
                    }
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
                    let edge_parent_key =
                        resolve_mti_join_key(cur_join_key.as_deref(), fk.parent_join_key.as_deref());
                    hops.push(ResolvedHop {
                        join_key: next_key.clone(),
                        parent_join_key: edge_parent_key,
                        left_col: fk.fk_col.clone(),
                        target_table: target_ref.table.clone(),
                        right_col: fk.target_join_col.clone(),
                        nullable: fk.nullable,
                        is_multi_valued: false,
                        is_mti_parent: false,
                        cache_name: fk.fk_name.clone(),
                        reverse_cache_name: fk.reverse_cache_name.clone(),
                        target_schema,
                        target_rust_meta: target_rust_meta.clone_ref(self.py),
                    });
                    if target_ref.is_mti {
                        let path_is_left = hops.iter().any(|h| h.nullable);
                        if !self.append_mti_parent_hops(
                            target_ref,
                            &next_key,
                            path_is_left,
                            &mut hops,
                        )? {
                            return Ok(None);
                        }
                    }
                    owned_cur_meta = Some(target_rust_meta);
                    cur_join_key = Some(next_key);
                    last_is_rev_or_m2m = false;
                    continue;
                }

                if !cur_meta_ref.check_relations_fresh(self.py) {
                    return Ok(None);
                }

                if let Some(rev) = cur_meta_ref.reverse_fks.get(seg) {
                    let is_mv = !rev.is_one_to_one;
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
                    let edge_parent_key =
                        resolve_mti_join_key(cur_join_key.as_deref(), rev.source_join_key.as_deref());
                    let Some((target_schema, target_rust_meta)) = resolve_model_target(
                        self.py,
                        self.base_schema,
                        &rev.target_model,
                        &rev.target_model_dict,
                        &rev.target_model_meta,
                        &rev.cached_target,
                    )?
                    else {
                        return Ok(None);
                    };
                    let target_ref = target_rust_meta.get();
                    if target_ref.is_mti
                        && !target_ref.local_nullable_by_col.contains_key(&rev.target_fk_col)
                    {
                        return Ok(None);
                    }
                    let target_table = target_ref.table.clone();
                    if is_mv {
                        let sig = MvJoinSig {
                            join_key: next_key.clone(),
                            parent_join_key: edge_parent_key.clone(),
                            left_col: rev.local_col.clone(),
                            target_table: target_table.clone(),
                            right_col: rev.target_fk_col.clone(),
                        };
                        if !self.check_mv_hop_allowed(&sig, allow_mv, under_negation) {
                            return Ok(None);
                        }
                    }
                    hops.push(ResolvedHop {
                        join_key: next_key.clone(),
                        parent_join_key: edge_parent_key,
                        left_col: rev.local_col.clone(),
                        target_table,
                        right_col: rev.target_fk_col.clone(),
                        nullable: true,
                        is_multi_valued: is_mv,
                        is_mti_parent: false,
                        cache_name: rev.cache_name.clone(),
                        reverse_cache_name: rev.reverse_cache_name.clone(),
                        target_schema,
                        target_rust_meta: target_rust_meta.clone_ref(self.py),
                    });
                    if target_ref.is_mti
                        && !self.append_mti_parent_hops(target_ref, &next_key, true, &mut hops)?
                    {
                        return Ok(None);
                    }
                    owned_cur_meta = Some(target_rust_meta);
                    cur_join_key = Some(next_key);
                    last_is_rev_or_m2m = true;
                    continue;
                }

                if let Some(m2m) = cur_meta_ref.m2m_rels.get(seg) {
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
                    let through_key = match (&cur_join_key, &m2m.through_query_name) {
                        (_, None) => m2m_through_join_key(&next_key),
                        (None, Some(name)) => name.clone(),
                        (Some(parent), Some(name)) => format!("{parent}__{name}"),
                    };
                    let edge_parent_key =
                        resolve_mti_join_key(cur_join_key.as_deref(), m2m.source_join_key.as_deref());
                    let Some((through_schema, through_rust_meta)) = resolve_model_target(
                        self.py,
                        self.base_schema,
                        &m2m.through_model,
                        &m2m.through_model_dict,
                        &m2m.through_model_meta,
                        &m2m.cached_through,
                    )?
                    else {
                        return Ok(None);
                    };
                    if through_rust_meta.get().is_mti {
                        return Ok(None);
                    }
                    let Some(through_fk) = through_rust_meta
                        .get()
                        .get_field_by_col(&m2m.through_target_col)
                    else {
                        return Ok(None);
                    };
                    let through_fk_name = through_fk.field_name.clone();
                    let through_fk_nullable = through_fk.nullable;
                    let next_key = format!("{through_key}__{through_fk_name}");
                    let through_table = through_rust_meta.get().table.clone();
                    let sig = MvJoinSig {
                        join_key: through_key.clone(),
                        parent_join_key: edge_parent_key.clone(),
                        left_col: m2m.local_col.clone(),
                        target_table: through_table.clone(),
                        right_col: m2m.through_local_col.clone(),
                    };
                    if !self.check_mv_hop_allowed(&sig, allow_mv, under_negation) {
                        return Ok(None);
                    }
                    let Some((target_schema, target_rust_meta)) = resolve_model_target(
                        self.py,
                        self.base_schema,
                        &m2m.target_model,
                        &m2m.target_model_dict,
                        &m2m.target_model_meta,
                        &m2m.cached_target,
                    )?
                    else {
                        return Ok(None);
                    };
                    let target_ref = target_rust_meta.get();
                    if target_ref.is_mti
                        && !target_ref.local_nullable_by_col.contains_key(&m2m.target_pk_col)
                    {
                        return Ok(None);
                    }
                    let target_table = target_ref.table.clone();
                    hops.push(ResolvedHop {
                        join_key: through_key.clone(),
                        parent_join_key: edge_parent_key,
                        left_col: m2m.local_col.clone(),
                        target_table: through_table,
                        right_col: m2m.through_local_col.clone(),
                        nullable: true,
                        is_multi_valued: true,
                        is_mti_parent: false,
                        cache_name: through_key.clone(),
                        reverse_cache_name: None,
                        target_schema: through_schema,
                        target_rust_meta: through_rust_meta,
                    });
                    hops.push(ResolvedHop {
                        join_key: next_key.clone(),
                        parent_join_key: Some(through_key),
                        left_col: m2m.through_target_col.clone(),
                        target_table,
                        right_col: m2m.target_pk_col.clone(),
                        nullable: through_fk_nullable,
                        is_multi_valued: false,
                        is_mti_parent: false,
                        cache_name: through_fk_name,
                        reverse_cache_name: None,
                        target_schema,
                        target_rust_meta: target_rust_meta.clone_ref(self.py),
                    });
                    if target_ref.is_mti
                        && !self.append_mti_parent_hops(target_ref, &next_key, true, &mut hops)?
                    {
                        return Ok(None);
                    }
                    owned_cur_meta = Some(target_rust_meta);
                    cur_join_key = Some(next_key);
                    last_is_rev_or_m2m = true;
                    continue;
                }

                return Ok(None);
            }

            let (Some(final_meta), Some(final_key)) = (owned_cur_meta, cur_join_key) else {
                return Ok(None);
            };
            Ok(Some((hops, final_meta, final_key, last_is_rev_or_m2m)))
        }

        fn resolve_forward_fk_chain_only(
            &self,
            segments: &[&str],
        ) -> PyResult<Option<(Vec<ResolvedHop<'py>>, Py<RustSchemaMeta>, String)>> {
            if segments.is_empty() {
                return Ok(None);
            }
            let mut hops: Vec<ResolvedHop<'py>> = Vec::with_capacity(segments.len());
            let mut owned_cur_meta: Option<Py<RustSchemaMeta>> = None;
            let mut cur_join_key: Option<String> = None;

            for &seg in segments {
                let cur_meta_ref: &RustSchemaMeta = match &owned_cur_meta {
                    Some(rm) => rm.get(),
                    None => self.base_schema,
                };
                let Some(fk) = cur_meta_ref.forward_fks.get(seg) else {
                    return Ok(None);
                };
                let Some((target_schema, target_rust_meta)) = resolve_model_target(
                    self.py,
                    self.base_schema,
                    &fk.target_model,
                    &fk.target_model_dict,
                    &fk.target_model_meta,
                    &fk.cached_target,
                )?
                else {
                    return Ok(None);
                };
                let target_ref = target_rust_meta.get();
                if target_ref.is_mti
                    && !target_ref.local_nullable_by_col.contains_key(&fk.target_join_col)
                {
                    return Ok(None);
                }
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
                let edge_parent_key =
                    resolve_mti_join_key(cur_join_key.as_deref(), fk.parent_join_key.as_deref());
                hops.push(ResolvedHop {
                    join_key: next_key.clone(),
                    parent_join_key: edge_parent_key,
                    left_col: fk.fk_col.clone(),
                    target_table: target_ref.table.clone(),
                    right_col: fk.target_join_col.clone(),
                    nullable: fk.nullable,
                    is_multi_valued: false,
                    is_mti_parent: false,
                    cache_name: fk.fk_name.clone(),
                    reverse_cache_name: fk.reverse_cache_name.clone(),
                    target_schema,
                    target_rust_meta: target_rust_meta.clone_ref(self.py),
                });
                if target_ref.is_mti {
                    let path_is_left = hops.iter().any(|h| h.nullable);
                    if !self.append_mti_parent_hops(
                        target_ref,
                        &next_key,
                        path_is_left,
                        &mut hops,
                    )? {
                        return Ok(None);
                    }
                }
                owned_cur_meta = Some(target_rust_meta);
                cur_join_key = Some(next_key);
            }
            let (Some(final_meta), Some(final_key)) = (owned_cur_meta, cur_join_key) else {
                return Ok(None);
            };
            Ok(Some((hops, final_meta, final_key)))
        }

        fn compile_f_or_outer_ref_rhs(
            &mut self,
            lhs_field: &FastFieldMeta,
            lookup: StdLookup,
            col_ref: ColRef,
            hops: Vec<ResolvedHop<'py>>,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            let Some(cmp_op) = lookup.to_expr_cmp_op() else {
                return Ok(AtomCompileResult::Fallback);
            };
            let lhs_kind = lhs_field.value_kind();
            if lhs_kind == VAL_KIND_OTHER {
                return Ok(AtomCompileResult::Fallback);
            }
            let vt_addr = val.get_type_ptr() as usize;

            if vt_addr == self.types.f_type_addr {
                let name_any = val.getattr(intern!(self.py, "name"))?;
                if name_any.get_type_ptr() as usize != self.types.str_type_addr {
                    return Ok(AtomCompileResult::Fallback);
                }
                let f_name = name_any.cast::<PyString>()?.to_str()?;
                if f_name.is_empty()
                    || self.references_aggregate(f_name)
                    || self.references_annotation(f_name)?
                {
                    return Ok(AtomCompileResult::Fallback);
                }
                if !f_name.contains("__") {
                    let Some(rhs_field) = self.base_schema.get_field(f_name) else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    if !kinds_comparable(lhs_kind, rhs_field.value_kind()) {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    let rhs_col_ref = ColRef {
                        join_key: rhs_field.parent_join_key.clone(),
                        col: rhs_field.column.clone(),
                    };
                    let guard_rhs_null = rhs_field.nullable;
                    self.commit_hops(hops);
                    return Ok(AtomCompileResult::Node(
                        FilterNode::ExprCmp {
                            lhs: ScalarExpr::Col(col_ref),
                            op: cmp_op,
                            rhs: Some(ScalarExpr::Col(rhs_col_ref)),
                            guard_lhs_null: true,
                            guard_rhs_null,
                        },
                        Some(val.call_method0(intern!(self.py, "copy"))?),
                    ));
                }

                let f_parts: Vec<&str> = f_name.split("__").collect();
                if f_parts.iter().any(|p| p.is_empty()) {
                    return Ok(AtomCompileResult::Fallback);
                }
                let Some((mut rhs_hops, rhs_target_meta, rhs_join_key)) =
                    self.resolve_forward_fk_chain_only(&f_parts[..f_parts.len() - 1])?
                else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let rhs_meta_ref = rhs_target_meta.get();
                let Some(rhs_field) = rhs_meta_ref.get_field(f_parts[f_parts.len() - 1]) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                if !kinds_comparable(lhs_kind, rhs_field.value_kind()) {
                    return Ok(AtomCompileResult::Fallback);
                }
                let (rhs_col_ref, guard_rhs_null) =
                    self.resolve_joined_column(&mut rhs_hops, &rhs_join_key, rhs_field);
                let trimmed = if rhs_field.is_fk {
                    Some(format!("{rhs_join_key}__{}", rhs_field.field_name))
                } else if rhs_col_ref.join_key.as_deref() != Some(&rhs_join_key) {
                    Some(rhs_join_key)
                } else {
                    None
                };
                self.commit_hops(hops);
                self.commit_hops(rhs_hops);
                let mut node = FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(col_ref),
                    op: cmp_op,
                    rhs: Some(ScalarExpr::Col(rhs_col_ref)),
                    guard_lhs_null: true,
                    guard_rhs_null,
                };
                if let Some(key) = trimmed {
                    node = FilterNode::TrimmedJoin {
                        key,
                        is_null: None,
                        inner: Box::new(node),
                    };
                }
                return Ok(AtomCompileResult::Node(
                    node,
                    Some(val.call_method0(intern!(self.py, "copy"))?),
                ));
            }

            if !self.allow_outer_ref {
                return Ok(AtomCompileResult::Fallback);
            }
            let (rhs, snapshot) = if vt_addr == self.types.outer_ref_type_addr {
                let Some(rhs) = self.outer_column(val, lhs_kind, true)? else {
                    return Ok(AtomCompileResult::Fallback);
                };
                (rhs, val.call_method0(intern!(self.py, "copy"))?)
            } else if vt_addr == self.types.combined_cls.as_ptr() as usize
                && lhs_kind == VAL_KIND_INT
                && !lhs_field.is_fk
            {
                let Some(offset) = self.outer_offset(val)? else {
                    return Ok(AtomCompileResult::Fallback);
                };
                offset
            } else {
                return Ok(AtomCompileResult::Fallback);
            };
            self.commit_hops(hops);
            Ok(AtomCompileResult::Node(
                FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(col_ref),
                    op: cmp_op,
                    rhs: Some(rhs),
                    guard_lhs_null: true,
                    guard_rhs_null: false,
                },
                Some(snapshot),
            ))
        }

        fn outer_column(
            &mut self,
            val: &Bound<'py, PyAny>,
            lhs_kind: u8,
            allow_nested: bool,
        ) -> PyResult<Option<ScalarExpr>> {
            let key = val.getattr(intern!(self.py, "name"))?;
            let (name, nested) =
                if allow_nested && key.get_type_ptr() as usize == self.types.outer_ref_type_addr {
                    (
                        key.getattr(intern!(self.py, "name"))?,
                        Some(Arc::new(key.unbind())),
                    )
                } else {
                    (key, None)
                };
            if name.get_type_ptr() as usize != self.types.str_type_addr {
                return Ok(None);
            }
            let ref_name = name.cast::<PyString>()?.to_str()?;
            if ref_name.is_empty() {
                return Ok(None);
            }
            let depth = if nested.is_some() { 2 } else { 1 };
            self.unbound_outer_refs.push(UnboundOuterRef {
                name: ref_name.to_owned(),
                lhs_kind,
                nested,
            });
            Ok(Some(ScalarExpr::OuterCol {
                col_ref: ColRef {
                    join_key: None,
                    col: ref_name.to_owned(),
                },
                depth,
            }))
        }

        fn outer_offset(
            &mut self,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<Option<(ScalarExpr, Bound<'py, PyAny>)>> {
            let outer = val.getattr(intern!(self.py, "lhs"))?;
            let literal = val.getattr(intern!(self.py, "rhs"))?;
            let connector = val.getattr(intern!(self.py, "connector"))?;
            if outer.get_type_ptr() as usize != self.types.outer_ref_type_addr
                || literal.get_type_ptr() != self.types.value_cls.as_ptr().cast()
                || connector.get_type_ptr() as usize != self.types.str_type_addr
                || val
                    .getattr(intern!(self.py, "__dict__"))?
                    .contains(intern!(self.py, "output_field"))?
                || literal
                    .getattr(intern!(self.py, "__dict__"))?
                    .contains(intern!(self.py, "output_field"))?
            {
                return Ok(None);
            }
            let op = match connector.cast::<PyString>()?.to_str()? {
                "+" => ArithOp::Add,
                "-" => ArithOp::Sub,
                _ => return Ok(None),
            };
            let value = literal.getattr(intern!(self.py, "value"))?;
            if value.get_type_ptr() as usize != self.types.int_type_addr {
                return Ok(None);
            }
            let Ok(amount) = value.extract::<i64>() else {
                return Ok(None);
            };
            let Some(left) = self.outer_column(&outer, VAL_KIND_INT, false)? else {
                return Ok(None);
            };
            let snapshot = val.call_method0(intern!(self.py, "copy"))?;
            snapshot.setattr(
                intern!(self.py, "lhs"),
                outer.call_method0(intern!(self.py, "copy"))?,
            )?;
            snapshot.setattr(
                intern!(self.py, "rhs"),
                literal.call_method0(intern!(self.py, "copy"))?,
            )?;
            Ok(Some((
                ScalarExpr::BinOp {
                    op,
                    left: Box::new(left),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(amount))),
                },
                snapshot,
            )))
        }

        fn check_inner_ordering(
            &self,
            inner_qs: &Bound<'py, PyAny>,
            inner_schema: &Bound<'py, PyAny>,
            inner_plan: &crate::NativeQueryPlan,
            has_values: bool,
        ) -> PyResult<Option<(bool, bool)>> {
            let order_explicit = inner_qs
                .getattr(intern!(self.py, "_native_order_explicit"))?
                .is_truthy()?;
            let has_expr_order = inner_qs
                .getattr(intern!(self.py, "_native_has_expr_order"))?
                .is_truthy()?;

            if !order_explicit
                && inner_schema
                    .getattr(intern!(self.py, "has_unsupported_default_ordering"))?
                    .is_truthy()?
            {
                return Ok(None);
            }
            if inner_plan.plan_has_group_by()
                && (order_explicit
                    || inner_schema
                        .getattr(intern!(self.py, "default_ordering"))?
                        .is_truthy()?)
            {
                return Ok(None);
            }
            if !inner_plan.plan_is_sliced() {
                return Ok(Some((order_explicit, has_expr_order)));
            }

            if !has_values && has_expr_order {
                return Ok(None);
            }
            if order_explicit {
                let order_joins = inner_qs.getattr(intern!(self.py, "_native_order_joins"))?;
                if order_joins.is_truthy()? {
                    return Ok(None);
                }
            } else if !inner_plan.plan_has_group_by() {
                let def_edges = inner_schema.getattr(intern!(self.py, "default_ordering_edges"))?;
                if def_edges.is_truthy()? {
                    return Ok(None);
                }
            }
            Ok(Some((order_explicit, has_expr_order)))
        }

        fn flush_inner_deferred_filter(&self, inner_qs: &Bound<'py, PyAny>) -> PyResult<bool> {
            if inner_qs
                .getattr(intern!(self.py, "_deferred_filter"))?
                .is_none()
            {
                return Ok(true);
            }
            let Some(flush_fn) = &self.types.flush_deferred_filter_fn else {
                return Ok(false);
            };
            flush_fn.bind(self.py).call1((inner_qs,))?;
            Ok(inner_qs.getattr(intern!(self.py, "_query"))?.is_none()
                && inner_qs
                    .getattr(intern!(self.py, "_deferred_filter"))?
                    .is_none())
        }

        fn extract_in_iterable_items(
            &self,
            val: &Bound<'py, PyAny>,
            vt_addr: usize,
        ) -> PyResult<Option<(Vec<Bound<'py, PyAny>>, bool)>> {
            if vt_addr == self.types.list_type_addr {
                let lst = val.cast::<PyList>()?;
                let mut items = Vec::with_capacity(lst.len());
                for item in lst.iter() {
                    items.push(item);
                }
                return Ok(Some((items, true)));
            }
            if vt_addr == self.types.tuple_type_addr {
                let tup = val.cast::<PyTuple>()?;
                let mut items = Vec::with_capacity(tup.len());
                for item in tup.iter() {
                    items.push(item);
                }
                return Ok(Some((items, false)));
            }
            if vt_addr == self.types.set_type_addr {
                let s = val.cast::<PySet>()?;
                let mut items = Vec::with_capacity(s.len());
                for item in s.iter() {
                    items.push(item);
                }
                return Ok(Some((items, true)));
            }
            if vt_addr == self.types.frozenset_type_addr {
                let fs = val.cast::<PyFrozenSet>()?;
                let mut items = Vec::with_capacity(fs.len());
                for item in fs.iter() {
                    items.push(item);
                }
                return Ok(Some((items, false)));
            }
            if vt_addr == self.types.dict_type_addr {
                let d = val.cast::<PyDict>()?;
                let mut items = Vec::with_capacity(d.len());
                for (k, _) in d.iter() {
                    items.push(k);
                }
                return Ok(Some((items, true)));
            }
            if vt_addr == self.types.dict_keys_type_addr
                || vt_addr == self.types.dict_values_type_addr
            {
                let mut items = Vec::with_capacity(val.len().unwrap_or(0));
                for item_res in val.try_iter()? {
                    items.push(item_res?);
                }
                return Ok(Some((items, true)));
            }
            Ok(None)
        }

        fn compile_in_subquery(
            &mut self,
            lhs_field: &FastFieldMeta,
            is_reverse_rel: bool,
            reverse_target_model: Option<&Py<PyAny>>,
            col_ref: ColRef,
            hops: Vec<ResolvedHop<'py>>,
            inner_qs: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            let lhs_kind = lhs_field.value_kind();
            if lhs_kind == VAL_KIND_OTHER {
                return Ok(AtomCompileResult::Fallback);
            }

            if !inner_qs.getattr(intern!(self.py, "_query"))?.is_none() {
                return Ok(AtomCompileResult::Fallback);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_native_combinator_plan"))?
                .is_none()
            {
                return self.compile_in_combinator_subquery(lhs_field, col_ref, hops, inner_qs);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_result_cache"))?
                .is_none()
            {
                return Ok(AtomCompileResult::Fallback);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_native_for_update"))?
                .is_none()
            {
                return Ok(AtomCompileResult::Fallback);
            }
            if inner_qs
                .getattr(intern!(self.py, "_native_plan"))?
                .is_none()
            {
                return Ok(AtomCompileResult::Fallback);
            }
            if !self.flush_inner_deferred_filter(inner_qs)? {
                return Ok(AtomCompileResult::Fallback);
            }
            let plan_any = inner_qs.getattr(intern!(self.py, "_native_plan"))?;
            let Ok(inner_plan_bound) = plan_any.cast::<crate::NativeQueryPlan>() else {
                return Ok(AtomCompileResult::Fallback);
            };
            let inner_has_outer = inner_qs
                .getattr(intern!(self.py, "_native_has_outer_ref"))?
                .is_truthy()?;
            let inner_schema = inner_qs.getattr(intern!(self.py, "_native_schema"))?;
            if inner_schema.is_none() {
                return Ok(AtomCompileResult::Fallback);
            }

            let inner_plan = inner_plan_bound.borrow();
            if inner_plan.plan_has_distinct_on()
                || inner_plan.plan_has_qualify()
                || inner_plan.plan_subquery_depth() > MAX_SUBQUERY_DEPTH
            {
                return Ok(AtomCompileResult::Fallback);
            }

            let inner_fields = inner_qs.getattr(intern!(self.py, "_fields"))?;
            let has_values = !inner_fields.is_none();
            let Some((_order_explicit, has_expr_order)) = self.check_inner_ordering(
                inner_qs,
                &inner_schema,
                &inner_plan,
                has_values,
            )?
            else {
                return Ok(AtomCompileResult::Fallback);
            };

            let inner_model = inner_qs.getattr(intern!(self.py, "model"))?;
            let mut in_target_column: Option<&str> = None;

            if !has_values {
                if is_reverse_rel {
                    let Some(rev_model) = reverse_target_model else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Ok(inner_type) = inner_model.cast::<pyo3::types::PyType>() else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    if !inner_type.is_subclass(rev_model.bind(self.py))? {
                        return Ok(AtomCompileResult::Fallback);
                    }
                } else if lhs_field.is_fk {
                    let Some(rel_model) = &lhs_field.fk_rel_model else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Ok(inner_type) = inner_model.cast::<pyo3::types::PyType>() else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    if !inner_type.is_subclass(rel_model.bind(self.py))? {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    in_target_column = lhs_field.fk_target_col.as_deref();
                }
            }

            let Some(inner_rust_meta) =
                resolve_schema_obj_rust_meta(self.py, self.base_schema, &inner_schema)?
            else {
                return Ok(AtomCompileResult::Fallback);
            };
            let inner_rm_ref = inner_rust_meta.get();

            let inner_mask: u64 = inner_qs
                .getattr(intern!(self.py, "_native_state_mask"))?
                .extract()?;
            if inner_has_outer {
                let refs = inner_plan.plan_unbound_outer_refs();
                if !self.allow_outer_ref
                    || inner_mask & MASK_OUTER_REF_DEFERRED != 0
                    || inner_plan.plan_subquery_depth() != 0
                    || inner_plan.plan_has_group_by()
                    || refs.is_empty()
                {
                    return Ok(AtomCompileResult::Fallback);
                }
                for reference in refs {
                    let Some(key) = &reference.nested else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let current = key.bind(self.py).getattr(intern!(self.py, "name"))?;
                    if current.get_type_ptr() as usize != self.types.str_type_addr
                        || current.cast::<PyString>()?.to_str()? != reference.name
                    {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    self.unbound_outer_refs.push(UnboundOuterRef {
                        name: reference.name.clone(),
                        lhs_kind: reference.lhs_kind,
                        nested: None,
                    });
                }
            }
            let (mut subq, sub_opaque) = inner_plan.to_subquery_plan(self.py);
            let inner_is_sliced = inner_plan.plan_is_sliced();
            drop(inner_plan);

            if !inner_is_sliced {
                subq.order_by.clear();
            }

            if !has_values {
                let target_field = match in_target_column {
                    Some(col) => {
                        let Some(tf) = inner_rm_ref.get_field_by_col(col) else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        tf
                    }
                    None => {
                        let Some(tf) = inner_rm_ref.pk_field() else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        tf
                    }
                };
                if !kinds_comparable(lhs_kind, target_field.value_kind()) {
                    return Ok(AtomCompileResult::Fallback);
                }
                let sel_cref = ColRef {
                    join_key: target_field.parent_join_key.clone(),
                    col: target_field.column.clone(),
                };
                if subq.distinct
                    && (has_expr_order
                        || !distinct_order_compatible_with_col(&subq.order_by, &sel_cref))
                {
                    return Ok(AtomCompileResult::Fallback);
                }
                subq.select_items = vec![SelectItem::Col(sel_cref)];
            } else {
                if subq.select_items.len() != 1 {
                    return Ok(AtomCompileResult::Fallback);
                }
                let SelectItem::Col(sel_cref) = &subq.select_items[0] else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let sub_kind = if let Some(jk) = &sel_cref.join_key {
                    let joins_any = inner_qs.getattr(intern!(self.py, "_native_joins"))?;
                    let Ok(joins_dict) = joins_any.cast::<PyDict>() else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Some(edge_any) = joins_dict.get_item(jk.as_str())? else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let edge_target_schema = edge_any.getattr(intern!(self.py, "target_schema"))?;
                    let Some(j_rm) = resolve_schema_obj_rust_meta(
                        self.py,
                        self.base_schema,
                        &edge_target_schema,
                    )?
                    else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Some(jf) = j_rm.get().get_field_by_col(&sel_cref.col) else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    jf.value_kind()
                } else {
                    let Some(tf) = inner_rm_ref.get_field_by_col(&sel_cref.col) else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    tf.value_kind()
                };
                if !kinds_comparable(lhs_kind, sub_kind) {
                    return Ok(AtomCompileResult::Fallback);
                }
                if subq.distinct
                    && (has_expr_order
                        || !distinct_order_compatible_with_col(&subq.order_by, sel_cref))
                {
                    return Ok(AtomCompileResult::Fallback);
                }
            }

            if !self.collect_qs_subquery_dbs(inner_qs)? {
                return Ok(AtomCompileResult::Fallback);
            }
            if (inner_mask & MASK_HAS_WINDOW) != 0 {
                self.has_window = true;
            }

            let snapshot = if inner_has_outer {
                let Some(save) = &self.types.snapshot_nested_in else {
                    return Ok(AtomCompileResult::Fallback);
                };
                save.bind(self.py).call1((inner_qs,))?
            } else {
                self.snapshot_queryset(inner_qs)?
            };
            self.commit_hops(hops);
            if subq.is_statically_empty()
                && crate::coverage_ext::function_flags_in_subquery(&subq)
                    & !crate::coverage_ext::FUNCTION_VOLATILE
                    == 0
            {
                return Ok(AtomCompileResult::Node(
                    FilterNode::AlwaysFalse,
                    Some(snapshot),
                ));
            }

            let offset = self.opaque_offset + self.new_opaque_values.len();
            crate::rebase_opaque_subquery(&mut subq, offset);
            self.new_opaque_values.extend(sub_opaque);
            Ok(AtomCompileResult::Node(
                FilterNode::InSubquery {
                    outer_joins: Vec::new(),
                    col_ref,
                    subq: Box::new(subq),
                },
                Some(snapshot),
            ))
        }

        #[allow(clippy::too_many_arguments)]
        fn compile_in_combinator_subquery(
            &mut self,
            lhs_field: &FastFieldMeta,
            col_ref: ColRef,
            hops: Vec<ResolvedHop<'py>>,
            inner_qs: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            let lhs_kind = lhs_field.value_kind();
            if lhs_kind == VAL_KIND_OTHER {
                return Ok(AtomCompileResult::Fallback);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_result_cache"))?
                .is_none()
            {
                return Ok(AtomCompileResult::Fallback);
            }
            let inner_fields = inner_qs.getattr(intern!(self.py, "_fields"))?;
            if inner_fields.is_none() {
                return Ok(AtomCompileResult::Fallback);
            }
            if let Ok(vis) = inner_qs.getattr(intern!(self.py, "_native_combinator_visible_cols"))
                && !vis.is_none()
            {
                return Ok(AtomCompileResult::Fallback);
            }
            let comb_any = inner_qs.getattr(intern!(self.py, "_native_combinator_plan"))?;
            let Ok(comb_bound) = comb_any.cast::<crate::NativeCombinatorPlan>() else {
                return Ok(AtomCompileResult::Fallback);
            };
            let inner_schema = inner_qs.getattr(intern!(self.py, "_native_schema"))?;
            if inner_schema.is_none() {
                return Ok(AtomCompileResult::Fallback);
            }
            let select_items_any = inner_qs.getattr(intern!(self.py, "_native_select_items"))?;
            let Ok(select_items) = select_items_any.cast::<PyTuple>() else {
                return Ok(AtomCompileResult::Fallback);
            };
            if select_items.len() != 1 {
                return Ok(AtomCompileResult::Fallback);
            }
            let item0 = select_items.get_item(0)?;
            let Ok(item_tup) = item0.cast::<PyTuple>() else {
                return Ok(AtomCompileResult::Fallback);
            };
            if item_tup.len() != 2 {
                return Ok(AtomCompileResult::Fallback);
            }
            let kind_obj = item_tup.get_item(0)?;
            let kind_str: &str = kind_obj.extract()?;
            if kind_str != "col" {
                return Ok(AtomCompileResult::Fallback);
            }
            let payload = item_tup.get_item(1)?;
            let (sel_jk, sel_col): (Option<String>, String) = payload.extract()?;

            let Some(inner_rust_meta) =
                resolve_schema_obj_rust_meta(self.py, self.base_schema, &inner_schema)?
            else {
                return Ok(AtomCompileResult::Fallback);
            };
            let sub_kind = if let Some(jk) = sel_jk.as_deref() {
                let joins_any = inner_qs.getattr(intern!(self.py, "_native_joins"))?;
                let Ok(joins_dict) = joins_any.cast::<PyDict>() else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let Some(edge_any) = joins_dict.get_item(jk)? else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let edge_target_schema = edge_any.getattr(intern!(self.py, "target_schema"))?;
                let Some(j_rm) =
                    resolve_schema_obj_rust_meta(self.py, self.base_schema, &edge_target_schema)?
                else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let Some(jf) = j_rm.get().get_field_by_col(&sel_col) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                jf.value_kind()
            } else {
                let Some(tf) = inner_rust_meta.get().get_field_by_col(&sel_col) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                tf.value_kind()
            };
            if !kinds_comparable(lhs_kind, sub_kind) {
                return Ok(AtomCompileResult::Fallback);
            }

            let (mut subplan, sub_opaque) = comb_bound.borrow().to_combinator_subquery(self.py);
            if subplan.subquery_depth() > MAX_SUBQUERY_DEPTH {
                return Ok(AtomCompileResult::Fallback);
            }
            if subplan.slice.is_sliced()
                || subplan.branches.iter().any(|branch| {
                    matches!(branch, crate::combinators::CombinatorBranch::Compound(_))
                })
            {
                let Some(can_use_ordering) = &self.types.can_use_combined_in_ordering else {
                    return Ok(AtomCompileResult::Fallback);
                };
                if !can_use_ordering.bind(self.py).call1((inner_qs,))?.is_truthy()? {
                    return Ok(AtomCompileResult::Fallback);
                }
            }
            if self.types.in_none_excludes_null {
                crate::clear_combinator_ordering_recursive(&mut subplan);
            } else if !subplan.slice.is_sliced() {
                subplan.order_by.clear();
                subplan.reversed = false;
            }
            if !self.collect_qs_subquery_dbs(inner_qs)? {
                return Ok(AtomCompileResult::Fallback);
            }
            self.commit_hops(hops);
            if subplan.is_statically_empty()
                && crate::coverage_ext::function_flags_in_combinator(&subplan)
                    & !crate::coverage_ext::FUNCTION_VOLATILE
                    == 0
            {
                return Ok(AtomCompileResult::Node(
                    FilterNode::AlwaysFalse,
                    Some(self.snapshot_queryset(inner_qs)?),
                ));
            }

            let offset = self.opaque_offset + self.new_opaque_values.len();
            crate::rebase_opaque_combinator(&mut subplan, offset);
            self.new_opaque_values.extend(sub_opaque);
            let node = FilterNode::CombinatorSubquery {
                col_ref,
                subplan: Box::new(subplan),
            };
            if crate::windows::filter_window_flags(&node).0 {
                self.has_window = true;
            }
            Ok(AtomCompileResult::Node(
                node,
                Some(self.snapshot_queryset(inner_qs)?),
            ))
        }

        fn resolve_outer_column(
            &mut self,
            reference: &UnboundOuterRef,
        ) -> PyResult<Option<ColRef>> {
            let name = &reference.name;
            if reference.nested.is_some()
                || self.references_annotation(name)?
                || self.references_aggregate(name)
            {
                return Ok(None);
            }
            if !name.contains("__") {
                let Some(field) = self.base_schema.get_field(name) else {
                    return Ok(None);
                };
                return Ok(
                    kinds_comparable(reference.lhs_kind, field.value_kind()).then(|| ColRef {
                        join_key: field.parent_join_key.clone(),
                        col: field.column.clone(),
                    }),
                );
            }
            let parts: Vec<_> = name.split("__").collect();
            if parts.contains(&"") {
                return Ok(None);
            }
            let Some((mut hops, target, key)) =
                self.resolve_forward_fk_chain_only(&parts[..parts.len() - 1])?
            else {
                return Ok(None);
            };
            let Some(field) = target.get().get_field(parts[parts.len() - 1]) else {
                return Ok(None);
            };
            if !kinds_comparable(reference.lhs_kind, field.value_kind()) {
                return Ok(None);
            }
            let (col, _) = self.resolve_joined_column(&mut hops, &key, field);
            self.commit_hops(hops);
            Ok(Some(col))
        }

        pub(crate) fn exists_outer_columns(
            &mut self,
            inner_plan: &crate::NativeQueryPlan,
        ) -> PyResult<Option<HashMap<String, ColRef>>> {
            let unbound = inner_plan.plan_unbound_outer_refs();
            if unbound.is_empty()
                || inner_plan.plan_subquery_depth() > 1
                || inner_plan.plan_has_group_by()
                || !matches!(inner_plan.plan_having(), FilterNode::AlwaysTrue)
                || inner_plan.plan_joins().iter().any(|j| j.extra_on.is_some())
            {
                return Ok(None);
            }
            let mut mapping: HashMap<String, ColRef> = HashMap::with_capacity(unbound.len());
            for reference in unbound {
                let Some(col) = self.resolve_outer_column(reference)? else {
                    return Ok(None);
                };
                mapping.insert(reference.name.clone(), col);
            }
            Ok(Some(mapping))
        }

        fn compile_exists(
            &mut self,
            exists_obj: &Bound<'py, PyAny>,
            outer_negated: bool,
        ) -> PyResult<Option<FilterNode>> {
            if exists_obj.get_type_ptr() as usize != self.types.exists_type_addr {
                return Ok(None);
            }
            let edict_any = exists_obj.getattr(intern!(self.py, "__dict__"))?;
            let Ok(edict) = edict_any.cast::<PyDict>() else {
                return Ok(None);
            };
            if edict.contains(intern!(self.py, "query"))? {
                return Ok(None);
            }
            if let Some(extra_any) = edict.get_item(intern!(self.py, "extra"))?
                && extra_any.is_truthy()?
            {
                return Ok(None);
            }
            if let Some(tmpl_any) = edict.get_item(intern!(self.py, "template"))? {
                let Ok(tmpl) = tmpl_any.extract::<&str>() else {
                    return Ok(None);
                };
                if tmpl != self.types.exists_default_template {
                    return Ok(None);
                }
            }
            let inner_negated = match edict.get_item(intern!(self.py, "negated"))? {
                Some(n) => n.is_truthy()?,
                None => false,
            };
            let eff_negated = outer_negated ^ inner_negated;

            let Some(inner_qs) = edict.get_item(intern!(self.py, "_native_subquery_qs"))? else {
                return Ok(None);
            };
            if inner_qs.is_none() {
                return Ok(None);
            }

            if !inner_qs.getattr(intern!(self.py, "_query"))?.is_none() {
                return Ok(None);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_native_combinator_plan"))?
                .is_none()
            {
                return Ok(None);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_result_cache"))?
                .is_none()
            {
                return Ok(None);
            }
            if !inner_qs
                .getattr(intern!(self.py, "_native_for_update"))?
                .is_none()
            {
                return Ok(None);
            }
            if inner_qs
                .getattr(intern!(self.py, "_native_plan"))?
                .is_none()
            {
                return Ok(None);
            }
            if !self.flush_inner_deferred_filter(&inner_qs)? {
                return Ok(None);
            }
            let plan_any = inner_qs.getattr(intern!(self.py, "_native_plan"))?;
            let Ok(inner_plan_bound) = plan_any.cast::<crate::NativeQueryPlan>() else {
                return Ok(None);
            };
            let inner_schema = inner_qs.getattr(intern!(self.py, "_native_schema"))?;
            if inner_schema.is_none() {
                return Ok(None);
            }

            let inner_plan = inner_plan_bound.borrow();
            if inner_plan.plan_has_distinct_on()
                || inner_plan.plan_has_qualify()
                || inner_plan.plan_subquery_depth() > MAX_SUBQUERY_DEPTH
            {
                return Ok(None);
            }

            if (inner_plan.plan_is_sliced() || inner_plan.plan_has_group_by())
                && (inner_plan.plan_is_distinct()
                    || inner_qs
                        .getattr(intern!(self.py, "_native_order_explicit"))?
                        .is_truthy()?
                    || inner_schema
                        .getattr(intern!(self.py, "has_multi_valued_default_ordering"))?
                        .is_truthy()?
                    || inner_schema
                        .getattr(intern!(self.py, "has_unsupported_default_ordering"))?
                        .is_truthy()?)
            {
                return Ok(None);
            }

            let inner_mask: u64 = inner_qs
                .getattr(intern!(self.py, "_native_state_mask"))?
                .extract()
                .unwrap_or(0);
            let inner_has_outer = inner_qs
                .getattr(intern!(self.py, "_native_has_outer_ref"))?
                .is_truthy()?;

            let (mut subq, sub_opaque) = if inner_has_outer {
                if (inner_mask & MASK_OUTER_REF_DEFERRED) != 0 {
                    return Ok(None);
                }
                let Some(mapping) = self.exists_outer_columns(&inner_plan)? else {
                    return Ok(None);
                };
                let (mut s, opq) = inner_plan.to_exists_subquery_plan(self.py);
                if !bind_outer_cols_in_filter(&mut s.filter, &mapping) {
                    return Ok(None);
                }
                (s, opq)
            } else {
                inner_plan.to_exists_subquery_plan(self.py)
            };
            drop(inner_plan);

            if !self.collect_qs_subquery_dbs(&inner_qs)? {
                return Ok(None);
            }
            if (inner_mask & MASK_HAS_WINDOW) != 0 {
                self.has_window = true;
            }

            let offset = self.opaque_offset + self.new_opaque_values.len();
            crate::rebase_opaque_subquery(&mut subq, offset);
            self.new_opaque_values.extend(sub_opaque);
            let exists_node = FilterNode::Exists(Box::new(subq));
            Ok(Some(if eff_negated {
                FilterNode::Not(Box::new(exists_node))
            } else {
                exists_node
            }))
        }

        fn build_reverse_rel_atom(
            &mut self,
            target_meta: &RustSchemaMeta,
            lookup_name: &str,
            join_key: String,
            mut hops: Vec<ResolvedHop<'py>>,
            val: &Bound<'py, PyAny>,
            current_negated: bool,
        ) -> PyResult<AtomCompileResult<'py>> {
            if let Some((through, column)) = self.take_m2m_reference(&mut hops, &join_key) {
                let Some(lookup) = StdLookup::from_name(lookup_name) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                let Some(field) = through.get().get_field_by_col(&column.col) else {
                    return Ok(AtomCompileResult::Fallback);
                };
                if !self.validate_field_lookup(through.get(), field, lookup)? {
                    return Ok(AtomCompileResult::Fallback);
                }
                let result = self.build_column_atom(
                    field,
                    lookup,
                    column,
                    field.nullable,
                    hops,
                    val,
                    current_negated,
                )?;
                return Self::mark_trimmed_join(result, Some(join_key), lookup, val);
            }
            let Some(pk_field) = target_meta.pk_field() else {
                return Ok(AtomCompileResult::Fallback);
            };
            let vt_addr = val.get_type_ptr() as usize;

            match lookup_name {
                "isnull" => {
                    if !val.is_instance_of::<PyBool>() {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    let is_null: bool = val.extract()?;
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: Some(join_key),
                                col: pk_field.column.clone(),
                            },
                            lookup: Lookup::IsNull(is_null),
                        },
                        None,
                    ))
                }
                "exact" => {
                    if vt_addr == self.types.f_type_addr
                        || vt_addr == self.types.outer_ref_type_addr
                    {
                        if !self.validate_field_lookup(target_meta, pk_field, StdLookup::Exact)? {
                            return Ok(AtomCompileResult::Fallback);
                        }
                        return self.compile_f_or_outer_ref_rhs(
                            pk_field,
                            StdLookup::Exact,
                            ColRef {
                                join_key: Some(join_key),
                                col: pk_field.column.clone(),
                            },
                            hops,
                            val,
                        );
                    }
                    let mut snapshot = None;
                    let compiled_lookup = if val.is_none() {
                        Lookup::IsNull(true)
                    } else {
                        let Some(param) = self.prep_target_pk(target_meta, val, &mut snapshot)?
                        else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        Lookup::Exact(param)
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref: ColRef {
                                join_key: Some(join_key),
                                col: pk_field.column.clone(),
                            },
                            lookup: compiled_lookup,
                        },
                        snapshot,
                    ))
                }
                "in" => {
                    if self.is_queryset(val)? {
                        return self.compile_in_subquery(
                            pk_field,
                            true,
                            Some(&target_meta.model),
                            ColRef {
                                join_key: Some(join_key),
                                col: pk_field.column.clone(),
                            },
                            hops,
                            val,
                        );
                    }
                    let Some((mut raw_items, mut needs_snapshot)) =
                        self.extract_in_iterable_items(val, vt_addr)?
                    else {
                        return Ok(AtomCompileResult::Fallback);
                    };

                    let mut params = Vec::with_capacity(raw_items.len());
                    let mut has_non_null = false;
                    let mut has_null = false;
                    for item in &mut raw_items {
                        if item.is_none() {
                            has_null = true;
                            params.push(SqlParam::Null);
                            continue;
                        }
                        let mut snapshot = None;
                        let Some(p) = self.prep_target_pk(target_meta, item, &mut snapshot)? else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        if let Some(value) = snapshot {
                            *item = value;
                            needs_snapshot = true;
                        }
                        has_non_null = true;
                        params.push(p);
                    }

                    let snap_val = if needs_snapshot {
                        Some(PyTuple::new(self.py, &raw_items)?.into_any())
                    } else {
                        None
                    };

                    let or_is_null = self.types.in_none_excludes_null
                        && current_negated
                        && has_null
                        && (pk_field.nullable || hops.iter().any(|h| h.nullable));

                    self.commit_hops(hops);
                    if !has_non_null {
                        if or_is_null {
                            return Ok(AtomCompileResult::Node(
                                FilterNode::Atom {
                                    col_ref: ColRef {
                                        join_key: Some(join_key),
                                        col: pk_field.column.clone(),
                                    },
                                    lookup: Lookup::IsNull(true),
                                },
                                snap_val,
                            ));
                        }
                        return Ok(AtomCompileResult::Node(FilterNode::AlwaysFalse, snap_val));
                    }

                    let col_ref = ColRef {
                        join_key: Some(join_key),
                        col: pk_field.column.clone(),
                    };
                    if or_is_null {
                        let non_nulls: Vec<SqlParam> =
                            params.into_iter().filter(|p| !p.is_null()).collect();
                        return Ok(AtomCompileResult::Node(
                            FilterNode::Or(
                                Box::new(FilterNode::Atom {
                                    col_ref: col_ref.clone(),
                                    lookup: Lookup::InList(non_nulls),
                                }),
                                Box::new(FilterNode::Atom {
                                    col_ref,
                                    lookup: Lookup::IsNull(true),
                                }),
                            ),
                            snap_val,
                        ));
                    }
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref,
                            lookup: Lookup::InList(params),
                        },
                        snap_val,
                    ))
                }
                _ => Ok(AtomCompileResult::Fallback),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn build_atom_from_resolved(
            &mut self,
            owner_schema: &RustSchemaMeta,
            field: &FastFieldMeta,
            lookup: StdLookup,
            owner_join_key: Option<&str>,
            mut hops: Vec<ResolvedHop<'py>>,
            val: &Bound<'py, PyAny>,
            current_negated: bool,
        ) -> PyResult<AtomCompileResult<'py>> {
            if !self.validate_field_lookup(owner_schema, field, lookup)? {
                return Ok(AtomCompileResult::Fallback);
            }

            let mut col_ref = ColRef {
                join_key: resolve_mti_join_key(owner_join_key, field.parent_join_key.as_deref()),
                col: field.column.clone(),
            };
            let mut nullable = field.nullable;
            let relation = (field.is_fk
                && owner_schema.forward_fks.contains_key(&field.field_name))
            .then(|| match owner_join_key {
                Some(parent) => format!("{parent}__{}", field.field_name),
                None => field.field_name.clone(),
            });
            let trimmed = self.trim_joined_column(&mut hops, &mut col_ref, &mut nullable);
            let trimmed = relation.or(trimmed);
            let result = self.build_column_atom(
                field,
                lookup,
                col_ref,
                nullable,
                hops,
                val,
                current_negated,
            )?;
            Self::mark_trimmed_join(result, trimmed, lookup, val)
        }

        fn mark_trimmed_join(
            result: AtomCompileResult<'py>,
            trimmed: Option<String>,
            lookup: StdLookup,
            val: &Bound<'py, PyAny>,
        ) -> PyResult<AtomCompileResult<'py>> {
            match (trimmed, result) {
                (Some(key), AtomCompileResult::Node(inner, snapshot)) => {
                    let is_null = (lookup == StdLookup::IsNull && val.is_truthy()?)
                        || (lookup == StdLookup::Exact && val.is_none());
                    Ok(AtomCompileResult::Node(
                        FilterNode::TrimmedJoin {
                            key,
                            is_null: Some(is_null),
                            inner: Box::new(inner),
                        },
                        snapshot,
                    ))
                }
                (_, result) => Ok(result),
            }
        }

        #[allow(clippy::too_many_arguments)]
        fn build_column_atom(
            &mut self,
            field: &FastFieldMeta,
            lookup: StdLookup,
            col_ref: ColRef,
            nullable: bool,
            hops: Vec<ResolvedHop<'py>>,
            val: &Bound<'py, PyAny>,
            current_negated: bool,
        ) -> PyResult<AtomCompileResult<'py>> {
            if lookup == StdLookup::IsNull {
                if !val.is_instance_of::<PyBool>() {
                    return Ok(AtomCompileResult::Fallback);
                }
                let is_null: bool = val.extract()?;
                self.commit_hops(hops);
                return Ok(AtomCompileResult::Node(
                    FilterNode::Atom {
                        col_ref,
                        lookup: Lookup::IsNull(is_null),
                    },
                    None,
                ));
            }

            if field.is_json || field.is_pg_array || field.is_binary {
                return Ok(AtomCompileResult::Fallback);
            }

            let vt_addr = val.get_type_ptr() as usize;
            if (vt_addr == self.types.f_type_addr
                || vt_addr == self.types.outer_ref_type_addr
                || (self.allow_outer_ref && vt_addr == self.types.combined_cls.as_ptr() as usize))
                && lookup.to_expr_cmp_op().is_some()
            {
                return self.compile_f_or_outer_ref_rhs(field, lookup, col_ref, hops, val);
            }

            match lookup {
                StdLookup::Exact => {
                    let mut snapshot = None;
                    let compiled_lookup = if val.is_none() {
                        Lookup::IsNull(true)
                    } else {
                        let Some(param) =
                            self.prep_scalar(field, val, StdLookup::Exact, &mut snapshot)?
                        else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        Lookup::Exact(param)
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref,
                            lookup: compiled_lookup,
                        },
                        snapshot,
                    ))
                }
                StdLookup::Gt | StdLookup::Gte | StdLookup::Lt | StdLookup::Lte => {
                    if val.is_none() {
                        return Ok(AtomCompileResult::Fallback);
                    }
                    let mut snapshot = None;
                    let Some(param) = self.prep_scalar(field, val, lookup, &mut snapshot)? else {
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
                            col_ref,
                            lookup: compiled_lookup,
                        },
                        snapshot,
                    ))
                }
                StdLookup::In => {
                    let (mut raw_items, mut needs_snapshot) =
                        if let Some(pair) = self.extract_in_iterable_items(val, vt_addr)? {
                            pair
                        } else if self.is_queryset(val)? {
                            return self.compile_in_subquery(
                                field,
                                false,
                                None,
                                col_ref,
                                hops,
                                val,
                            );
                        } else {
                            return Ok(AtomCompileResult::Fallback);
                        };

                    let mut params = Vec::with_capacity(raw_items.len());
                    let mut has_non_null = false;
                    let mut has_null = false;
                    for item in &mut raw_items {
                        if item.is_none() {
                            has_null = true;
                            params.push(SqlParam::Null);
                            continue;
                        }
                        let mut snapshot = None;
                        let Some(p) =
                            self.prep_scalar(field, item, StdLookup::In, &mut snapshot)?
                        else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        if let Some(value) = snapshot {
                            *item = value;
                            needs_snapshot = true;
                        }
                        has_non_null = true;
                        params.push(p);
                    }

                    let snap_val = if needs_snapshot {
                        Some(PyTuple::new(self.py, &raw_items)?.into_any())
                    } else {
                        None
                    };

                    let or_is_null = self.types.in_none_excludes_null
                        && current_negated
                        && has_null
                        && (nullable || hops.iter().any(|h| h.nullable));

                    self.commit_hops(hops);
                    if !has_non_null {
                        if or_is_null {
                            return Ok(AtomCompileResult::Node(
                                FilterNode::Atom {
                                    col_ref,
                                    lookup: Lookup::IsNull(true),
                                },
                                snap_val,
                            ));
                        }
                        return Ok(AtomCompileResult::Node(FilterNode::AlwaysFalse, snap_val));
                    }

                    if or_is_null {
                        let non_nulls: Vec<SqlParam> =
                            params.into_iter().filter(|p| !p.is_null()).collect();
                        return Ok(AtomCompileResult::Node(
                            FilterNode::Or(
                                Box::new(FilterNode::Atom {
                                    col_ref: col_ref.clone(),
                                    lookup: Lookup::InList(non_nulls),
                                }),
                                Box::new(FilterNode::Atom {
                                    col_ref,
                                    lookup: Lookup::IsNull(true),
                                }),
                            ),
                            snap_val,
                        ));
                    }
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref,
                            lookup: Lookup::InList(params),
                        },
                        snap_val,
                    ))
                }
                StdLookup::Range => {
                    let (lo_raw, hi_raw, needs_snapshot) = if vt_addr == self.types.tuple_type_addr
                    {
                        let tup = val.cast::<PyTuple>()?;
                        if tup.len() != 2 {
                            return Ok(AtomCompileResult::Fallback);
                        }
                        (tup.get_item(0)?, tup.get_item(1)?, false)
                    } else if vt_addr == self.types.list_type_addr {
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
                    let mut lo = None;
                    let mut hi = None;
                    let Some(lo_p) = self.prep_scalar(field, &lo_raw, StdLookup::Range, &mut lo)?
                    else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let Some(hi_p) = self.prep_scalar(field, &hi_raw, StdLookup::Range, &mut hi)?
                    else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    let snap_val = if needs_snapshot || lo.is_some() || hi.is_some() {
                        Some(
                            PyTuple::new(self.py, [lo.unwrap_or(lo_raw), hi.unwrap_or(hi_raw)])?
                                .into_any(),
                        )
                    } else {
                        None
                    };
                    self.commit_hops(hops);
                    Ok(AtomCompileResult::Node(
                        FilterNode::Atom {
                            col_ref,
                            lookup: Lookup::Range(lo_p, hi_p),
                        },
                        snap_val,
                    ))
                }
                text_lk if text_lk.is_text_lookup() => {
                    if text_lk == StdLookup::IExact
                        && val.get_type_ptr() as usize != self.types.str_type_addr
                    {
                        return Ok(AtomCompileResult::Fallback);
                    }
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
                            col_ref,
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
            under_negation: bool,
            current_negated: bool,
        ) -> PyResult<AtomCompileResult<'py>> {
            if key.is_empty()
                || is_prohibited_filter_kwarg(key)
                || self.references_aggregate(key)
                || self.references_annotation(key)?
            {
                return Ok(AtomCompileResult::Fallback);
            }

            if !key.contains("__") {
                if let Some(field) = self.base_schema.get_field(key) {
                    return self.build_atom_from_resolved(
                        self.base_schema,
                        field,
                        StdLookup::Exact,
                        None,
                        Vec::new(),
                        val,
                        current_negated,
                    );
                }
                if !self.is_queryset(val)?
                    && let Some((hops, target_meta, join_key, last_is_rev_or_m2m)) =
                        self.resolve_hop_chain(&[key], self.allow_mv, under_negation)?
                    && last_is_rev_or_m2m
                {
                    return self.build_reverse_rel_atom(
                        target_meta.get(),
                        "exact",
                        join_key,
                        hops,
                        val,
                        current_negated,
                    );
                }
                return Ok(AtomCompileResult::Fallback);
            }

            let parts: Vec<&str> = key.split("__").collect();
            if parts.iter().any(|p| p.is_empty()) {
                return Ok(AtomCompileResult::Fallback);
            }

            let n = parts.len();
            if parts[n - 1] == "has_key"
                && let Some(field) = self.base_schema.get_field(parts[0])
                && field.is_json
                && !field.is_fk
                && field.parent_join_key.is_none()
                && val.get_type_ptr() as usize == self.types.str_type_addr
                && let Some(supports) = &self.types.supports_json_has_key
            {
                let path = &parts[1..n - 1];
                if !supports
                    .bind(self.py)
                    .call1((field.target_field.bind(self.py), path.to_vec()))?
                    .is_truthy()?
                {
                    return Ok(AtomCompileResult::Fallback);
                }
                let node = CoverageExtFilter::JsonLookup {
                    col_ref: ColRef {
                        join_key: None,
                        col: field.column.clone(),
                    },
                    path: path.iter().map(|part| (*part).to_owned()).collect(),
                    op: JsonLookupOp::HasKey {
                        key: val.extract()?,
                    },
                    guard_col_null: true,
                };
                return Ok(AtomCompileResult::Node(
                    FilterNode::CoverageExt(Box::new(node)),
                    None,
                ));
            }
            if n == 2 {
                let part0 = parts[0];
                let part1 = parts[1];
                if let Some(fk) = self.base_schema.forward_fks.get(part0) {
                    if let Some((target_schema, target_rust_meta)) = resolve_model_target(
                        self.py,
                        self.base_schema,
                        &fk.target_model,
                        &fk.target_model_dict,
                        &fk.target_model_meta,
                        &fk.cached_target,
                    )? {
                        let target_ref = target_rust_meta.get();
                        if (!target_ref.is_mti
                            || target_ref.local_nullable_by_col.contains_key(&fk.target_join_col))
                            && let Some(target_field) = target_ref.get_field(part1)
                        {
                            let mut hops = vec![ResolvedHop {
                                join_key: part0.to_owned(),
                                parent_join_key: fk.parent_join_key.clone(),
                                left_col: fk.fk_col.clone(),
                                target_table: target_ref.table.clone(),
                                right_col: fk.target_join_col.clone(),
                                nullable: fk.nullable,
                                is_multi_valued: false,
                                is_mti_parent: false,
                                cache_name: fk.fk_name.clone(),
                                reverse_cache_name: fk.reverse_cache_name.clone(),
                                target_schema,
                                target_rust_meta: target_rust_meta.clone_ref(self.py),
                            }];
                            if !target_ref.is_mti
                                || self.append_mti_parent_hops(
                                    target_ref,
                                    part0,
                                    fk.nullable,
                                    &mut hops,
                                )?
                            {
                                return self.build_atom_from_resolved(
                                    target_ref,
                                    target_field,
                                    StdLookup::Exact,
                                    Some(part0),
                                    hops,
                                    val,
                                    current_negated,
                                );
                            }
                        }
                    }
                    if let Some(local_field) = self.base_schema.get_field(part0)
                        && !local_field.fk_related_field_names.contains(part1)
                    {
                        let Some(lookup) = StdLookup::from_name(part1) else {
                            return Ok(AtomCompileResult::Fallback);
                        };
                        return self.build_atom_from_resolved(
                            self.base_schema,
                            local_field,
                            lookup,
                            None,
                            Vec::new(),
                            val,
                            current_negated,
                        );
                    }
                } else if let Some(local_field) = self.base_schema.get_field(part0)
                    && !(local_field.is_fk && local_field.fk_related_field_names.contains(part1))
                {
                    let Some(lookup) = StdLookup::from_name(part1) else {
                        return Ok(AtomCompileResult::Fallback);
                    };
                    return self.build_atom_from_resolved(
                        self.base_schema,
                        local_field,
                        lookup,
                        None,
                        Vec::new(),
                        val,
                        current_negated,
                    );
                }
            }

            // Priority 1 & Priority 2: `parts[..n-1]` is a join path.
            if let Some((hops, target_meta, join_key, last_is_rev_or_m2m)) =
                self.resolve_hop_chain(&parts[..n - 1], self.allow_mv, under_negation)?
            {
                let target_ref = target_meta.get();
                let last = parts[n - 1];
                if let Some(target_field) = target_ref.get_field(last) {
                    return self.build_atom_from_resolved(
                        target_ref,
                        target_field,
                        StdLookup::Exact,
                        Some(&join_key),
                        hops,
                        val,
                        current_negated,
                    );
                }
                if last_is_rev_or_m2m
                    && matches!(last, "isnull" | "exact" | "in")
                    && target_ref.check_relations_fresh(self.py)
                    && !target_ref.field_indices.contains_key(last)
                    && !target_ref.reverse_fks.contains_key(last)
                    && !target_ref.m2m_rels.contains_key(last)
                {
                    return self.build_reverse_rel_atom(
                        target_ref,
                        last,
                        join_key,
                        hops,
                        val,
                        current_negated,
                    );
                }
            }

            // Priority 3: `parts[..n-2]` is a join path, `parts[n-2]` is a concrete field, `parts[n-1]` is a lookup.
            if n >= 3
                && let Some((hops, target_meta, join_key, _)) =
                    self.resolve_hop_chain(&parts[..n - 2], self.allow_mv, under_negation)?
            {
                let target_ref = target_meta.get();
                let penult = parts[n - 2];
                let last = parts[n - 1];
                if let Some(field) = target_ref.get_field(penult)
                    && !(field.is_fk && field.fk_related_field_names.contains(last))
                    && let Some(lookup) = StdLookup::from_name(last)
                {
                    return self.build_atom_from_resolved(
                        target_ref,
                        field,
                        lookup,
                        Some(&join_key),
                        hops,
                        val,
                        current_negated,
                    );
                }
            }

            // Priority 4: entire `parts` is a multi-hop path ending in a reverse/M2M relation exact filter.
            if !self.is_queryset(val)?
                && let Some((hops, target_meta, join_key, last_is_rev_or_m2m)) =
                    self.resolve_hop_chain(&parts, self.allow_mv, under_negation)?
                && last_is_rev_or_m2m
            {
                return self.build_reverse_rel_atom(
                    target_meta.get(),
                    "exact",
                    join_key,
                    hops,
                    val,
                    current_negated,
                );
            }

            Ok(AtomCompileResult::Fallback)
        }

        pub(crate) fn compile_q(
            &mut self,
            q_obj: &Bound<'py, PyAny>,
            depth: usize,
            under_negation: bool,
            current_negated: bool,
            snapshots: Option<&mut Vec<Bound<'py, PyAny>>>,
        ) -> PyResult<QCompileResult> {
            if depth > MAX_Q_DEPTH || q_obj.get_type_ptr() as usize != self.types.q_type_addr {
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
            let child_negated = under_negation || negated;
            let child_cur_negated = current_negated ^ negated;
            let children_any = q_obj.getattr(intern!(self.py, "children"))?;

            let Ok(children_list) = children_any.cast::<PyList>() else {
                return Ok(QCompileResult::Fallback);
            };
            let len = children_list.len();
            let mut compiled_nodes = Vec::with_capacity(len);
            let mut snap_children = snapshots.as_ref().map(|_| Vec::with_capacity(len));
            for idx in 0..len {
                let child = children_list.get_item(idx)?;
                let c_addr = child.get_type_ptr() as usize;
                if c_addr == self.types.q_type_addr {
                    match self.compile_q(
                        &child,
                        depth + 1,
                        child_negated,
                        child_cur_negated,
                        snap_children.as_mut(),
                    )? {
                        QCompileResult::Fallback => return Ok(QCompileResult::Fallback),
                        QCompileResult::Empty => {}
                        QCompileResult::Node(sub_node) => compiled_nodes.push(sub_node),
                    }
                } else if c_addr == self.types.exists_type_addr {
                    let Some(ex_node) = self.compile_exists(&child, false)? else {
                        return Ok(QCompileResult::Fallback);
                    };
                    compiled_nodes.push(ex_node);
                    if let Some(items) = &mut snap_children {
                        items.push(child.call_method0(intern!(self.py, "copy"))?);
                    }
                } else if c_addr == self.types.negated_expr_type_addr {
                    let inner_expr = child.getattr(intern!(self.py, "expression"))?;
                    let Some(ex_node) = self.compile_exists(&inner_expr, true)? else {
                        return Ok(QCompileResult::Fallback);
                    };
                    compiled_nodes.push(ex_node);
                    if let Some(items) = &mut snap_children {
                        items.push(self.snapshot_negated_exists(&inner_expr)?);
                    }
                } else if let Ok(pair) = child.cast::<PyTuple>() {
                    if pair.len() != 2 {
                        return Ok(QCompileResult::Fallback);
                    }
                    let k_obj = pair.get_item(0)?;
                    if k_obj.get_type_ptr() as usize != self.types.str_type_addr {
                        return Ok(QCompileResult::Fallback);
                    }
                    let k_str = k_obj.cast::<PyString>()?.to_str()?;
                    let v_obj = pair.get_item(1)?;
                    match self.compile_atom(k_str, &v_obj, child_negated, child_cur_negated)? {
                        AtomCompileResult::Fallback => return Ok(QCompileResult::Fallback),
                        AtomCompileResult::Node(atom_node, snap_val) => {
                            compiled_nodes.push(atom_node);
                            if let Some(items) = &mut snap_children {
                                items.push(match snap_val {
                                    Some(sv) => PyTuple::new(self.py, [&k_obj, &sv])?.into_any(),
                                    None => child,
                                });
                            }
                        }
                    }
                } else {
                    return Ok(QCompileResult::Fallback);
                }
            }

            let Some(mut combined) = fold_filter_nodes(compiled_nodes, is_or) else {
                return Ok(QCompileResult::Empty);
            };
            if negated {
                combined = FilterNode::Not(Box::new(combined));
            }

            if let (Some(output), Some(children)) = (snapshots, snap_children) {
                let cls = self.types.q_cls.bind(self.py);
                let snap_q = cls.call_method1(intern!(self.py, "__new__"), (cls,))?;
                snap_q.setattr(intern!(self.py, "children"), children)?;
                snap_q.setattr(intern!(self.py, "connector"), connector_obj)?;
                snap_q.setattr(intern!(self.py, "negated"), negated)?;
                output.push(snap_q);
            }
            Ok(QCompileResult::Node(combined))
        }

        pub(crate) fn build_added_join_edges(&self) -> PyResult<Option<Bound<'py, PyDict>>> {
            if self.pending_joins.is_empty() {
                return Ok(None);
            }
            let out = PyDict::new(self.py);
            let cache = self.base_schema.join_edge_cache.bind(self.py);
            let edge_cls = self.base_schema.join_edge_cls.bind(self.py);
            for pj in &self.pending_joins {
                let jk = &pj.join_spec.fk_name;
                if !pj.is_mti_parent
                    && let Some(cached_any) = cache.get_item(jk)?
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
                    pj.is_multi_valued,
                    pj.cache_name.as_str(),
                    pj.reverse_cache_name.as_deref(),
                    pj.is_mti_parent,
                ))?;
                if !pj.is_mti_parent {
                    if cache.len() >= JOIN_EDGE_CACHE_MAX {
                        cache.clear();
                    }
                    let pair = PyTuple::new(self.py, [pj.target_schema.as_any(), edge.as_any()])?;
                    cache.set_item(jk, pair)?;
                }
                out.set_item(jk, edge)?;
            }
            Ok(Some(out))
        }

        fn build_added_mv_frozenset(&self) -> PyResult<Option<Bound<'py, PyFrozenSet>>> {
            if self.added_mv_sigs.is_empty() {
                return Ok(None);
            }
            let mut py_entries: Vec<Bound<'py, PyAny>> =
                Vec::with_capacity(self.added_mv_sigs.len());
            for sig in &self.added_mv_sigs {
                let tup = (
                    sig.join_key.as_str(),
                    sig.parent_join_key.as_deref(),
                    sig.left_col.as_str(),
                    sig.target_table.as_str(),
                    sig.right_col.as_str(),
                )
                    .into_pyobject(self.py)?
                    .into_any();
                py_entries.push(tup);
            }
            Ok(Some(PyFrozenSet::new(self.py, &py_entries)?))
        }

        pub(crate) fn build_subquery_dbs_frozenset(&self) -> PyResult<Option<Bound<'py, PyFrozenSet>>> {
            if self.subquery_dbs.is_empty() {
                return Ok(None);
            }
            let mut py_dbs: Vec<Bound<'py, PyAny>> = Vec::with_capacity(self.subquery_dbs.len());
            for db in &self.subquery_dbs {
                py_dbs.push(PyString::new(self.py, db).into_any());
            }
            Ok(Some(PyFrozenSet::new(self.py, &py_dbs)?))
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
        types: &FastFilterTypes,
        annotations: Option<&Bound<'py, PyDict>>,
        existing_mv: Option<&Bound<'py, PyAny>>,
        sticky_mv: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<FastFilterOutput<'py>>> {
        if !rust_schema.check_relations_fresh(py) {
            return Ok(None);
        }
        let Ok(args_tup) = args.cast::<PyTuple>() else {
            return Ok(None);
        };
        let Ok(kwargs_dict) = kwargs.cast::<PyDict>() else {
            return Ok(None);
        };
        let Some(existing_mv_sigs) = parse_existing_mv(existing_mv)? else {
            return Ok(None);
        };
        let Some(sticky_mv_sigs) = parse_existing_mv(sticky_mv)? else {
            return Ok(None);
        };
        let eff_ann = annotations.filter(|d| !d.is_empty());

        let mut ctx = FilterBuildCtx {
            py,
            base_schema: rust_schema,
            existing_joins,
            existing_mv_sigs,
            sticky_mv_sigs,
            opaque_offset,
            pending_joins: Vec::new(),
            added_mv_sigs: Vec::new(),
            new_opaque_values: Vec::new(),
            subquery_dbs: Vec::new(),
            unbound_outer_refs: Vec::new(),
            has_window: false,
            types,
            annotations: eff_ann,
            aggregate_aliases: HashSet::new(),
            allow_mv: true,
            for_join_on: false,
            allow_outer_ref: true,
            allow_subquery_dbs: true,
        };

        let n_args = args_tup.len();
        let n_kwargs = kwargs_dict.len();
        let mut top_nodes: Vec<FilterNode> = Vec::with_capacity(n_args + n_kwargs);
        let mut snap_args = Vec::with_capacity(n_args);

        for idx in 0..n_args {
            let arg = args_tup.get_item(idx)?;
            let a_addr = arg.get_type_ptr() as usize;
            if a_addr == types.q_type_addr {
                match ctx.compile_q(&arg, 0, negate, negate, Some(&mut snap_args))? {
                    QCompileResult::Fallback => return Ok(None),
                    QCompileResult::Empty => {}
                    QCompileResult::Node(q_node) => top_nodes.push(q_node),
                }
            } else if a_addr == types.exists_type_addr {
                let Some(ex_node) = ctx.compile_exists(&arg, false)? else {
                    return Ok(None);
                };
                top_nodes.push(ex_node);
                snap_args.push(arg.call_method0(intern!(py, "copy"))?);
            } else if a_addr == types.negated_expr_type_addr {
                let inner_expr = arg.getattr(intern!(py, "expression"))?;
                let Some(ex_node) = ctx.compile_exists(&inner_expr, true)? else {
                    return Ok(None);
                };
                top_nodes.push(ex_node);
                snap_args.push(ctx.snapshot_negated_exists(&inner_expr)?);
            } else {
                return Ok(None);
            }
        }

        let mut snap_kwargs: Option<Bound<'py, PyDict>> = None;
        for (k_obj, v_obj) in kwargs_dict.iter() {
            if k_obj.get_type_ptr() as usize != types.str_type_addr {
                return Ok(None);
            }
            let k_str = k_obj.cast::<PyString>()?.to_str()?;
            match ctx.compile_atom(k_str, &v_obj, negate, negate)? {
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
                added_mv_entries: None,
                subquery_dbs: None,
                unbound_outer_refs: Vec::new(),
                has_window: false,
                new_opaque_values: Vec::new(),
                snap_args: None,
                snap_kwargs: None,
            }));
        };

        if negate {
            combined = FilterNode::Not(Box::new(combined));
        }

        let added_join_edges = ctx.build_added_join_edges()?;
        let added_mv_entries = ctx.build_added_mv_frozenset()?;
        let subquery_dbs = ctx.build_subquery_dbs_frozenset()?;
        let added_joins = ctx
            .pending_joins
            .into_iter()
            .map(|pj| pj.join_spec)
            .collect();
        let snap_args = if n_args == 0 {
            None
        } else {
            Some(PyTuple::new(py, snap_args)?)
        };

        Ok(Some(FastFilterOutput {
            filter_node: Some(combined),
            added_joins,
            added_join_edges,
            added_mv_entries,
            subquery_dbs,
            unbound_outer_refs: ctx.unbound_outer_refs,
            has_window: ctx.has_window,
            new_opaque_values: ctx.new_opaque_values,
            snap_args,
            snap_kwargs,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ir::{ColRef, ExprCmpOp, FilterNode, Lookup, OrderTarget, OrderTerm, ScalarExpr, SqlParam};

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

    #[test]
    fn test_kinds_comparable_and_expr_cmp_op() {
        assert!(kinds_comparable(VAL_KIND_INT, VAL_KIND_INT));
        assert!(kinds_comparable(VAL_KIND_INT, VAL_KIND_FLOAT));
        assert!(kinds_comparable(VAL_KIND_FLOAT, VAL_KIND_INT));
        assert!(!kinds_comparable(VAL_KIND_INT, VAL_KIND_DECIMAL));
        assert!(kinds_comparable(VAL_KIND_DECIMAL, VAL_KIND_DECIMAL));
        assert!(kinds_comparable(VAL_KIND_UUID, VAL_KIND_UUID));
        assert!(!kinds_comparable(VAL_KIND_STR, VAL_KIND_INT));
        assert!(!kinds_comparable(VAL_KIND_OTHER, VAL_KIND_OTHER));

        assert_eq!(StdLookup::Exact.to_expr_cmp_op(), Some(ExprCmpOp::Eq));
        assert_eq!(StdLookup::Gt.to_expr_cmp_op(), Some(ExprCmpOp::Gt));
        assert_eq!(StdLookup::Gte.to_expr_cmp_op(), Some(ExprCmpOp::Gte));
        assert_eq!(StdLookup::Lt.to_expr_cmp_op(), Some(ExprCmpOp::Lt));
        assert_eq!(StdLookup::Lte.to_expr_cmp_op(), Some(ExprCmpOp::Lte));
        assert_eq!(StdLookup::In.to_expr_cmp_op(), None);
        assert_eq!(StdLookup::IsNull.to_expr_cmp_op(), None);
    }

    #[test]
    fn test_mv_sig_overlap_and_disjoint_detection() {
        let rev_items = MvJoinSig {
            join_key: "items".to_owned(),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_item".to_owned(),
            right_col: "org_id".to_owned(),
        };
        let rev_events = MvJoinSig {
            join_key: "events".to_owned(),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_event".to_owned(),
            right_col: "org_id".to_owned(),
        };
        let m2m_roles_through = MvJoinSig {
            join_key: m2m_through_join_key("roles"),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_membership".to_owned(),
            right_col: "member_id".to_owned(),
        };
        let rev_memberships = MvJoinSig {
            join_key: "memberships".to_owned(),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_membership".to_owned(),
            right_col: "member_id".to_owned(),
        };
        let nested_items_tags = MvJoinSig {
            join_key: "items__tags__through".to_owned(),
            parent_join_key: Some("items".to_owned()),
            left_col: "id".to_owned(),
            target_table: "app_item_tags".to_owned(),
            right_col: "item_id".to_owned(),
        };

        assert!(!mv_sig_overlaps(&rev_events, &[rev_items.clone()]));
        assert!(mv_sig_overlaps(&rev_items, &[rev_items.clone()]));
        assert!(mv_sig_overlaps(&nested_items_tags, &[rev_items.clone()]));
        assert!(mv_sig_overlaps(&rev_items, &[nested_items_tags]));
        assert!(mv_sig_overlaps(&rev_memberships, &[m2m_roles_through]));
        assert!(!is_join_key_prefix("item", "items__tags"));
        assert!(is_join_key_prefix("items", "items__tags"));
    }

    #[test]
    fn case_checks_each_part_for_references_to_the_enclosing_query() {
        let local = ScalarExpr::Col(ColRef::base("name"));
        let outer = ScalarExpr::OuterCol {
            col_ref: ColRef::base("name"),
            depth: 1,
        };
        let test = |lhs, result, default| ScalarExpr::Case {
            branches: vec![(
                FilterNode::ExprCmp {
                    lhs,
                    op: ExprCmpOp::IsNull(false),
                    rhs: None,
                    guard_lhs_null: false,
                    guard_rhs_null: false,
                },
                result,
            )],
            default: Box::new(default),
        };
        let prepared = test(local.clone(), local.clone(), local.clone());
        assert!(!lhs_needs_outer_binding(&prepared, 1));
        assert!(lhs_needs_outer_binding(&prepared, 2));
        for expr in [
            test(outer.clone(), local.clone(), local.clone()),
            test(local.clone(), outer.clone(), local.clone()),
            test(local.clone(), local, outer),
        ] {
            assert!(lhs_needs_outer_binding(&expr, 1));
        }
    }

    #[test]
    fn bind_json_key_preserves_literal_but_rejects_an_expression() {
        let filter = |op| {
            FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                col_ref: ColRef::base("data"),
                path: vec!["nested".into()],
                op,
                guard_col_null: true,
            }))
        };
        let mut literal = filter(JsonLookupOp::HasKey { key: "pk".into() });
        let mut expression = filter(JsonLookupOp::ContainsExpr {
            rhs: Box::new(ScalarExpr::OuterCol {
                col_ref: ColRef::base("pk"),
                depth: 1,
            }),
        });
        let mapping = HashMap::from([("pk".into(), ColRef::base("id"))]);
        let original = literal.clone();
        assert!(bind_outer_cols_in_filter(&mut literal, &mapping));
        assert_eq!(literal, original);
        assert!(!bind_outer_cols_in_filter(&mut expression, &mapping));
    }

    #[test]
    fn test_bind_outer_cols_in_filter_rewrites_and_rejects_invalid() {
        let mut mapping = HashMap::new();
        mapping.insert("pk".to_owned(), ColRef::base("id"));

        let mut ok_node = FilterNode::And(
            Box::new(FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::base("org_id")),
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::OuterCol {
                    col_ref: ColRef::base("pk"),
                    depth: 1,
                }),
                guard_lhs_null: true,
                guard_rhs_null: false,
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("active"),
                lookup: Lookup::Exact(SqlParam::Bool(true)),
            }),
        );
        assert!(bind_outer_cols_in_filter(&mut ok_node, &mapping));
        if let FilterNode::And(left, _) = &ok_node {
            if let FilterNode::ExprCmp {
                rhs: Some(ScalarExpr::OuterCol { col_ref, depth }),
                ..
            } = left.as_ref()
            {
                assert_eq!(col_ref, &ColRef::base("id"));
                assert_eq!(*depth, 1);
            } else {
                panic!("expected bound OuterCol");
            }
        }

        let mut bad_depth = FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("org_id")),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::OuterCol {
                col_ref: ColRef::base("pk"),
                depth: 2,
            }),
            guard_lhs_null: true,
            guard_rhs_null: false,
        };
        assert!(!bind_outer_cols_in_filter(&mut bad_depth, &mapping));

        let mut unknown_ref = FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("org_id")),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::OuterCol {
                col_ref: ColRef::base("missing"),
                depth: 1,
            }),
            guard_lhs_null: true,
            guard_rhs_null: false,
        };
        assert!(!bind_outer_cols_in_filter(&mut unknown_ref, &mapping));
    }

    #[test]
    fn test_distinct_order_compatible_with_col() {
        let col = ColRef::base("id");
        let other = ColRef::base("name");
        assert!(distinct_order_compatible_with_col(&[], &col));
        assert!(distinct_order_compatible_with_col(
            &[OrderTerm {
                target: OrderTarget::Col(col.clone()),
                descending: true,
                nulls_first: None,
            }],
            &col
        ));
        assert!(!distinct_order_compatible_with_col(
            &[OrderTerm {
                target: OrderTarget::Col(other),
                descending: false,
                nulls_first: None,
            }],
            &col
        ));
        assert!(!distinct_order_compatible_with_col(
            &[OrderTerm {
                target: OrderTarget::Alias("a".to_owned()),
                descending: false,
                nulls_first: None,
            }],
            &col
        ));
    }

    #[test]
    fn test_mv_hop_allowed_with_sticky_reuse_and_rejection() {
        let tags_through = MvJoinSig {
            join_key: m2m_through_join_key("tags"),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_item_tags".to_owned(),
            right_col: "item_id".to_owned(),
        };
        let rev_memberships = MvJoinSig {
            join_key: "memberships".to_owned(),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_item_tags".to_owned(),
            right_col: "item_id".to_owned(),
        };
        let events = MvJoinSig {
            join_key: "events".to_owned(),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_event".to_owned(),
            right_col: "item_id".to_owned(),
        };
        let existing = vec![tags_through.clone()];
        let sticky = vec![tags_through.clone()];

        assert!(mv_hop_allowed_with_sticky(
            &tags_through,
            &existing,
            &sticky,
            true,
            false,
            false
        ));
        assert!(!mv_hop_allowed_with_sticky(
            &tags_through,
            &existing,
            &[],
            true,
            false,
            false
        ));
        assert!(!mv_hop_allowed_with_sticky(
            &tags_through,
            &existing,
            &sticky,
            true,
            false,
            true
        ));
        assert!(!mv_hop_allowed_with_sticky(
            &rev_memberships,
            &existing,
            &sticky,
            true,
            false,
            false
        ));
        assert!(mv_hop_allowed_with_sticky(
            &events,
            &existing,
            &sticky,
            true,
            false,
            false
        ));
        assert!(!mv_hop_allowed_with_sticky(
            &tags_through,
            &[tags_through.clone(), rev_memberships],
            &sticky,
            true,
            false,
            false
        ));
    }

    #[test]
    fn test_resolve_mti_join_key_mapping() {
        assert_eq!(resolve_mti_join_key(None, None), None);
        assert_eq!(
            resolve_mti_join_key(None, Some("__mti_0")),
            Some("__mti_0".to_owned())
        );
        assert_eq!(
            resolve_mti_join_key(Some("venue"), None),
            Some("venue".to_owned())
        );
        assert_eq!(
            resolve_mti_join_key(Some("venue"), Some("__mti_0")),
            Some("venue__ptr_0".to_owned())
        );
        assert_eq!(
            resolve_mti_join_key(Some("booking__hall"), Some("__mti_1")),
            Some("booking__hall__ptr_1".to_owned())
        );
    }

    #[test]
    fn test_self_m2m_forward_reverse_distinct_sigs() {
        let rev_friends = MvJoinSig {
            join_key: m2m_through_join_key("friends_rel_+"),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_person_friends".to_owned(),
            right_col: "to_person_id".to_owned(),
        };
        let fwd_friends = MvJoinSig {
            join_key: m2m_through_join_key("friends"),
            parent_join_key: None,
            left_col: "id".to_owned(),
            target_table: "app_person_friends".to_owned(),
            right_col: "from_person_id".to_owned(),
        };
        assert!(!mv_sig_pair_overlaps(&rev_friends, &fwd_friends));
        assert!(mv_hop_allowed_with_sticky(
            &fwd_friends,
            &[rev_friends.clone()],
            &[rev_friends],
            true,
            false,
            false,
        ));
    }
}
