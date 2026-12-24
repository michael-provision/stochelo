use crate::fast_filter::{
    VAL_KIND_BOOL, VAL_KIND_DATE, VAL_KIND_DATETIME, VAL_KIND_DECIMAL, VAL_KIND_FLOAT,
    VAL_KIND_INT, VAL_KIND_OTHER, VAL_KIND_STR, VAL_KIND_TIME, VAL_KIND_UUID,
};

pub const VAL_KIND_NULL: u8 = 10;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AggKind {
    Count,
    Sum,
    Min,
    Max,
    Avg,
}

#[inline]
pub fn is_safe_ascii_identifier(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_alphabetic() || first == b'_') {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|&b| b.is_ascii_alphanumeric() || b == b'_')
}

#[inline]
pub const fn val_kind_name(kind: u8) -> Option<&'static str> {
    match kind {
        VAL_KIND_INT => Some("int"),
        VAL_KIND_FLOAT => Some("float"),
        VAL_KIND_DECIMAL => Some("decimal"),
        VAL_KIND_STR => Some("str"),
        VAL_KIND_BOOL => Some("bool"),
        VAL_KIND_DATE => Some("date"),
        VAL_KIND_DATETIME => Some("datetime"),
        VAL_KIND_TIME => Some("time"),
        VAL_KIND_UUID => Some("uuid"),
        _ => None,
    }
}

pub fn resolve_coalesce_kind(arg_kinds: &[u8], explicit_kind: Option<u8>) -> Option<u8> {
    let mut has_non_null = false;
    let mut seen_mask: u16 = 0;
    let mut single_kind: u8 = VAL_KIND_OTHER;
    let mut unique_count: usize = 0;

    for &k in arg_kinds {
        if k == VAL_KIND_NULL {
            continue;
        }
        if k == VAL_KIND_OTHER || k > VAL_KIND_UUID {
            return None;
        }
        has_non_null = true;
        let bit = 1u16 << (k as u16);
        if (seen_mask & bit) == 0 {
            seen_mask |= bit;
            single_kind = k;
            unique_count += 1;
        }
    }

    if let Some(ek) = explicit_kind {
        if ek == VAL_KIND_OTHER || ek == VAL_KIND_NULL || ek > VAL_KIND_UUID {
            return None;
        }
        if has_non_null {
            let int_bit = 1u16 << (VAL_KIND_INT as u16);
            let float_bit = 1u16 << (VAL_KIND_FLOAT as u16);
            let dec_bit = 1u16 << (VAL_KIND_DECIMAL as u16);
            if ek == VAL_KIND_INT || ek == VAL_KIND_FLOAT {
                if (seen_mask & !(int_bit | float_bit)) != 0 {
                    return None;
                }
            } else if ek == VAL_KIND_DECIMAL {
                if (seen_mask & !(dec_bit | int_bit)) != 0 || (seen_mask & dec_bit) == 0 {
                    return None;
                }
            } else if seen_mask != (1u16 << (ek as u16)) {
                return None;
            }
        }
        return Some(ek);
    }

    if unique_count == 1 {
        Some(single_kind)
    } else {
        None
    }
}

#[inline]
pub const fn coalesce_coerce_kind(res_kind: u8, explicit_kind: Option<u8>) -> &'static str {
    if let Some(ek) = explicit_kind {
        match val_kind_name(ek) {
            Some(name) => return name,
            None => return "none",
        }
    }
    match res_kind {
        VAL_KIND_INT => "int",
        VAL_KIND_FLOAT => "float",
        VAL_KIND_DECIMAL => "decimal",
        VAL_KIND_BOOL => "bool_sqlite",
        VAL_KIND_DATE => "date",
        VAL_KIND_DATETIME => "datetime",
        VAL_KIND_TIME => "time",
        VAL_KIND_UUID => "uuid",
        _ => "none",
    }
}

#[inline]
pub fn agg_distinct_allowed(kind: AggKind, distinct: bool) -> bool {
    !distinct || matches!(kind, AggKind::Count | AggKind::Sum | AggKind::Avg)
}

#[cfg(feature = "python")]
pub mod py_fast_agg {
    use std::collections::{HashMap, HashSet};

    use pyo3::intern;
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PyString, PyTuple};

    use super::{
        agg_distinct_allowed, coalesce_coerce_kind, is_safe_ascii_identifier,
        resolve_coalesce_kind, val_kind_name, AggKind, VAL_KIND_NULL,
    };
    use crate::coverage_ext::{CoverageExtExpr, PgLiteralType};
    use crate::fast_filter::py_fast_filter::{
        FastFilterTypes, FilterBuildCtx, QCompileResult, RustSchemaMeta,
    };
    use crate::fast_filter::{
        VAL_KIND_BOOL, VAL_KIND_DATE, VAL_KIND_DATETIME, VAL_KIND_DECIMAL, VAL_KIND_FLOAT,
        VAL_KIND_INT, VAL_KIND_OTHER, VAL_KIND_STR, VAL_KIND_TIME,
    };
    use crate::ir::{AggFunc, AggSpec, ColRef, FilterNode, JoinSpec, ScalarExpr, SqlParam};

    #[pyclass(frozen)]
    pub struct FastAggTypes {
        pub count_type_addr: usize,
        pub sum_type_addr: usize,
        pub min_type_addr: usize,
        pub max_type_addr: usize,
        pub avg_type_addr: usize,
        pub coalesce_type_addr: usize,
        pub agg_filter_type_addr: usize,
        pub value_type_addr: usize,
        pub star_type_addr: usize,
        pub f_type_addr: usize,
        pub agg_filter_cls: Py<PyAny>,
        pub decimal_cls: Py<PyAny>,
        pub synth_decimal_field: Py<PyAny>,
        pub coalesce_default_template: String,
        pub int_type_addr: usize,
        pub float_type_addr: usize,
        pub str_type_addr: usize,
        pub bool_type_addr: usize,
        pub decimal_type_addr: usize,
        pub decimal_field_type_addr: usize,
        sqlite_decimal_literal_as_real: bool,
        pub output_field_kind_by_type_addr: HashMap<usize, u8>,
    }

    #[pymethods]
    impl FastAggTypes {
        #[new]
        #[allow(clippy::too_many_arguments)]
        fn new(
            py: Python<'_>,
            count_cls: Bound<'_, PyAny>,
            sum_cls: Bound<'_, PyAny>,
            min_cls: Bound<'_, PyAny>,
            max_cls: Bound<'_, PyAny>,
            avg_cls: Bound<'_, PyAny>,
            coalesce_cls: Bound<'_, PyAny>,
            agg_filter_cls: Bound<'_, PyAny>,
            value_cls: Bound<'_, PyAny>,
            star_cls: Bound<'_, PyAny>,
            f_cls: Bound<'_, PyAny>,
            decimal_cls: Bound<'_, PyAny>,
            synth_decimal_field: Bound<'_, PyAny>,
            output_field_specs: Vec<(Bound<'_, PyAny>, u8)>,
            decimal_field_cls: Bound<'_, PyAny>,
        ) -> PyResult<Self> {
            let coalesce_default_template: String = coalesce_cls
                .getattr(intern!(py, "template"))?
                .extract()?;
            let mut output_field_kind_by_type_addr = HashMap::with_capacity(output_field_specs.len());
            for (field_cls, kind) in output_field_specs {
                output_field_kind_by_type_addr.insert(field_cls.as_ptr() as usize, kind);
            }
            Ok(Self {
                count_type_addr: count_cls.as_ptr() as usize,
                sum_type_addr: sum_cls.as_ptr() as usize,
                min_type_addr: min_cls.as_ptr() as usize,
                max_type_addr: max_cls.as_ptr() as usize,
                avg_type_addr: avg_cls.as_ptr() as usize,
                coalesce_type_addr: coalesce_cls.as_ptr() as usize,
                agg_filter_type_addr: agg_filter_cls.as_ptr() as usize,
                value_type_addr: value_cls.as_ptr() as usize,
                star_type_addr: star_cls.as_ptr() as usize,
                f_type_addr: f_cls.as_ptr() as usize,
                int_type_addr: py.get_type::<PyInt>().as_ptr() as usize,
                float_type_addr: py.get_type::<PyFloat>().as_ptr() as usize,
                str_type_addr: py.get_type::<PyString>().as_ptr() as usize,
                bool_type_addr: py.get_type::<PyBool>().as_ptr() as usize,
                decimal_type_addr: decimal_cls.as_ptr() as usize,
                decimal_field_type_addr: decimal_field_cls.as_ptr() as usize,
                sqlite_decimal_literal_as_real: py.import("django")?.getattr("VERSION")?.ge((6, 1))?,
                agg_filter_cls: agg_filter_cls.unbind(),
                decimal_cls: decimal_cls.unbind(),
                synth_decimal_field: synth_decimal_field.unbind(),
                coalesce_default_template,
                output_field_kind_by_type_addr,
            })
        }
    }

    #[inline]
    fn pg_int_lit(iv: i64) -> ScalarExpr {
        let pg_type = if (i32::MIN as i64..=i32::MAX as i64).contains(&iv) {
            PgLiteralType::Int4
        } else {
            PgLiteralType::Int8
        };
        ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
            expr: Box::new(ScalarExpr::Lit(SqlParam::Int(iv))),
            pg_type,
        }))
    }

    #[inline]
    fn pg_float_lit(fv: f64) -> ScalarExpr {
        ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
            expr: Box::new(ScalarExpr::Lit(SqlParam::Float(fv))),
            pg_type: PgLiteralType::Float8,
        }))
    }

    #[inline]
    fn pg_bool_lit(bv: bool) -> ScalarExpr {
        ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
            expr: Box::new(ScalarExpr::Lit(SqlParam::Bool(bv))),
            pg_type: PgLiteralType::Boolean,
        }))
    }

    fn classify_agg_kind(vt_addr: usize, agg_types: &FastAggTypes) -> Option<AggKind> {
        if vt_addr == agg_types.count_type_addr {
            Some(AggKind::Count)
        } else if vt_addr == agg_types.sum_type_addr {
            Some(AggKind::Sum)
        } else if vt_addr == agg_types.min_type_addr {
            Some(AggKind::Min)
        } else if vt_addr == agg_types.max_type_addr {
            Some(AggKind::Max)
        } else if vt_addr == agg_types.avg_type_addr {
            Some(AggKind::Avg)
        } else {
            None
        }
    }

    fn get_explicit_output_field<'py>(
        py: Python<'py>,
        expr: &Bound<'py, PyAny>,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let edict_any = expr.getattr(intern!(py, "__dict__"))?;
        if let Ok(edict) = edict_any.cast::<PyDict>() {
            if let Some(of) = edict.get_item(intern!(py, "output_field"))? {
                if !of.is_none() {
                    return Ok(Some(of));
                }
                return Ok(None);
            }
            if let Some(ctor_any) = edict.get_item(intern!(py, "_constructor_args"))?
                && let Ok(ctor) = ctor_any.cast::<PyTuple>()
                && ctor.len() == 2
                && let Ok(kw) = ctor.get_item(1)?.cast::<PyDict>()
                && let Some(of) = kw.get_item(intern!(py, "output_field"))?
                && !of.is_none()
            {
                return Ok(Some(of));
            }
        }
        Ok(None)
    }

    fn has_ctor_output_field(py: Python<'_>, expr: &Bound<'_, PyAny>) -> PyResult<bool> {
        let edict_any = expr.getattr(intern!(py, "__dict__"))?;
        if let Ok(edict) = edict_any.cast::<PyDict>()
            && let Some(ctor_any) = edict.get_item(intern!(py, "_constructor_args"))?
            && let Ok(ctor) = ctor_any.cast::<PyTuple>()
            && ctor.len() == 2
            && let Ok(kw) = ctor.get_item(1)?.cast::<PyDict>()
            && let Some(of) = kw.get_item(intern!(py, "output_field"))?
        {
            return Ok(!of.is_none());
        }
        Ok(false)
    }

    fn classify_explicit_output_field(
        py: Python<'_>,
        of: &Bound<'_, PyAny>,
        agg_types: &FastAggTypes,
    ) -> PyResult<Option<u8>> {
        let ft_addr = of.get_type_ptr() as usize;
        if ft_addr == agg_types.decimal_field_type_addr {
            let dp = of.getattr(intern!(py, "decimal_places"))?;
            if !dp.is_none() {
                return Ok(None);
            }
            return Ok(Some(VAL_KIND_DECIMAL));
        }
        Ok(agg_types.output_field_kind_by_type_addr.get(&ft_addr).copied())
    }

    fn make_decimal_deferred_prep<'py>(
        ctx: &mut FilterBuildCtx<'_, 'py>,
        agg_types: &FastAggTypes,
        val: &Bound<'py, PyAny>,
        lookup_name: &str,
    ) -> PyResult<SqlParam> {
        let prep = ctx.types.deferred_db_prep_cls.bind(ctx.py).call1((
            agg_types.synth_decimal_field.bind(ctx.py),
            val,
            lookup_name,
        ))?;
        Ok(ctx.push_opaque(prep.unbind()))
    }

    fn resolve_f_col<'py>(
        ctx: &mut FilterBuildCtx<'_, 'py>,
        f_name: &str,
        allow_other_col: bool,
        allow_mv: bool,
    ) -> PyResult<Option<(ColRef, u8)>> {
        if f_name.is_empty() {
            return Ok(None);
        }
        if !f_name.contains("__") {
            if let Some(field) = ctx.base_schema.get_field(f_name) {
                let kind = field.value_kind();
                if kind == VAL_KIND_OTHER && !allow_other_col {
                    return Ok(None);
                }
                return Ok(Some((
                    ColRef {
                        join_key: field.parent_join_key.clone(),
                        col: field.column.clone(),
                    },
                    kind,
                )));
            }
            if allow_other_col
                && let Some((mut hops, target_meta, join_key, _)) =
                    ctx.resolve_hop_chain(&[f_name], allow_mv, false)?
            {
                let Some(pk_field) = target_meta.get().pk_field() else {
                    return Ok(None);
                };
                let pk_col = pk_field.column.clone();
                let kind = pk_field.value_kind();
                let (eff_jk, eff_col) = maybe_trim_m2m_pk_hop(ctx.py, &mut hops, &join_key, &pk_col)?;
                ctx.commit_hops(hops);
                return Ok(Some((
                    ColRef {
                        join_key: Some(eff_jk),
                        col: eff_col,
                    },
                    kind,
                )));
            }
            return Ok(None);
        }

        let parts: Vec<&str> = f_name.split("__").collect();
        if parts.iter().any(|p| p.is_empty()) {
            return Ok(None);
        }
        let n = parts.len();
        if let Some((hops, target_meta, join_key, _)) =
            ctx.resolve_hop_chain(&parts[..n - 1], allow_mv, false)?
        {
            let target_ref = target_meta.get();
            if let Some(field) = target_ref.get_field(parts[n - 1]) {
                let kind = field.value_kind();
                if kind == VAL_KIND_OTHER && !allow_other_col {
                    return Ok(None);
                }
                let col = field.column.clone();
                let eff_jk = crate::fast_filter::resolve_mti_join_key(
                    Some(&join_key),
                    field.parent_join_key.as_deref(),
                );
                ctx.commit_hops(hops);
                return Ok(Some((
                    ColRef {
                        join_key: eff_jk,
                        col,
                    },
                    kind,
                )));
            }
        }
        if allow_other_col
            && let Some((mut hops, target_meta, join_key, _)) =
                ctx.resolve_hop_chain(&parts, allow_mv, false)?
        {
            let Some(pk_field) = target_meta.get().pk_field() else {
                return Ok(None);
            };
            let pk_col = pk_field.column.clone();
            let kind = pk_field.value_kind();
            let (eff_jk, eff_col) = maybe_trim_m2m_pk_hop(ctx.py, &mut hops, &join_key, &pk_col)?;
            ctx.commit_hops(hops);
            return Ok(Some((
                ColRef {
                    join_key: Some(eff_jk),
                    col: eff_col,
                },
                kind,
            )));
        }
        Ok(None)
    }

    fn maybe_trim_m2m_pk_hop(
        py: Python<'_>,
        hops: &mut Vec<crate::fast_filter::py_fast_filter::ResolvedHop<'_>>,
        join_key: &str,
        target_pk_col: &str,
    ) -> PyResult<(String, String)> {
        if hops.len() >= 2 {
            let last_idx = hops.len() - 1;
            let prev_idx = hops.len() - 2;
            let can_trim = {
                let through_hop = &hops[prev_idx];
                let target_hop = &hops[last_idx];
                let expected_through = format!("{}__through", target_hop.join_key);
                !target_hop.is_mti_parent
                    && through_hop.is_multi_valued
                    && through_hop.join_key == expected_through
                    && target_hop.parent_join_key.as_deref() == Some(through_hop.join_key.as_str())
                    && target_hop.right_col == target_pk_col
                    && through_hop
                        .target_rust_meta
                        .get()
                        .get_field_by_col(&target_hop.left_col)
                        .is_some()
                    && through_hop
                        .target_rust_meta
                        .get()
                        .model_meta_dict
                        .bind(py)
                        .get_item(intern!(py, "auto_created"))?
                        .is_some_and(|v| v.is_truthy().unwrap_or(false))
            };
            if can_trim {
                let popped = hops.pop().unwrap();
                let through_jk = hops[prev_idx].join_key.clone();
                return Ok((through_jk, popped.left_col));
            }
        }
        Ok((join_key.to_owned(), target_pk_col.to_owned()))
    }

    struct CompiledAggItem<'py> {
        spec: AggSpec,
        coerce_kind: &'static str,
        value_kind: u8,
        empty_default: Bound<'py, PyAny>,
        raw_empty_for_coalesce: Bound<'py, PyAny>,
    }

    fn compile_single_agg<'py>(
        ctx: &mut FilterBuildCtx<'_, 'py>,
        agg_types: &FastAggTypes,
        alias: &str,
        agg_obj: &Bound<'py, PyAny>,
        agg_kind: AggKind,
        allow_mv: bool,
        for_coalesce: bool,
    ) -> PyResult<Option<CompiledAggItem<'py>>> {
        let py = ctx.py;
        if !agg_obj.getattr(intern!(py, "order_by"))?.is_none() {
            return Ok(None);
        }
        if agg_obj.getattr(intern!(py, "extra"))?.is_truthy()? {
            return Ok(None);
        }

        let explicit_kind: Option<u8> = match get_explicit_output_field(py, agg_obj)? {
            Some(of) => match classify_explicit_output_field(py, &of, agg_types)? {
                Some(k) => Some(k),
                None => return Ok(None),
            },
            None => None,
        };

        let src_any = agg_obj.getattr(intern!(py, "source_expressions"))?;
        let Ok(src_list) = src_any.cast::<PyList>() else {
            return Ok(None);
        };
        if src_list.len() != 1 {
            return Ok(None);
        }
        let src0 = src_list.get_item(0)?;

        let is_distinct = agg_obj.getattr(intern!(py, "distinct"))?.is_truthy()?;
        if !agg_distinct_allowed(agg_kind, is_distinct) {
            return Ok(None);
        }

        let raw_default = agg_obj.getattr(intern!(py, "default"))?;
        let has_default = !raw_default.is_none();
        let def_val: Bound<'py, PyAny> = if has_default {
            if agg_kind == AggKind::Count {
                return Ok(None);
            }
            if raw_default.get_type_ptr() as usize == agg_types.value_type_addr {
                if has_ctor_output_field(py, &raw_default)? {
                    return Ok(None);
                }
                raw_default.getattr(intern!(py, "value"))?
            } else {
                raw_default
            }
        } else {
            py.None().into_bound(py)
        };

        ctx.allow_mv = allow_mv;
        ctx.for_join_on = allow_mv;

        let filter_node: Option<Box<FilterNode>> = {
            let raw_filter = agg_obj.getattr(intern!(py, "filter"))?;
            if raw_filter.is_none() {
                None
            } else {
                let rf_addr = raw_filter.get_type_ptr() as usize;
                if rf_addr != agg_types.agg_filter_type_addr
                    && !raw_filter.is_instance(agg_types.agg_filter_cls.bind(py))?
                {
                    return Ok(None);
                }
                let f_src_any = raw_filter.getattr(intern!(py, "source_expressions"))?;
                let Ok(f_src) = f_src_any.cast::<PyList>() else {
                    return Ok(None);
                };
                if f_src.len() != 1 {
                    return Ok(None);
                }
                let q_cond = f_src.get_item(0)?;
                if q_cond.get_type_ptr() as usize != ctx.types.q_type_addr {
                    return Ok(None);
                }
                match ctx.compile_q(&q_cond, 0, false, false)? {
                    QCompileResult::Fallback => return Ok(None),
                    QCompileResult::Empty => None,
                    QCompileResult::Node(node, _) => Some(Box::new(node)),
                }
            }
        };

        if agg_kind == AggKind::Count {
            let src0_addr = src0.get_type_ptr() as usize;
            let agg_func = if src0_addr == agg_types.star_type_addr {
                if is_distinct {
                    return Ok(None);
                }
                AggFunc::CountStar
            } else if src0_addr == agg_types.f_type_addr {
                let name_any = src0.getattr(intern!(py, "name"))?;
                if name_any.get_type_ptr() as usize != agg_types.str_type_addr {
                    return Ok(None);
                }
                let f_name = name_any.cast::<PyString>()?.to_str()?;
                let Some((col_ref, _)) = resolve_f_col(ctx, f_name, true, allow_mv)? else {
                    return Ok(None);
                };
                AggFunc::Count {
                    expr: ScalarExpr::Col(col_ref),
                    distinct: is_distinct,
                }
            } else {
                return Ok(None);
            };

            let (coerce_kind, value_kind, empty_default): (&'static str, u8, Bound<'py, PyAny>) =
                match explicit_kind {
                    None | Some(VAL_KIND_INT) => (
                        "count",
                        VAL_KIND_INT,
                        0i64.into_pyobject(py)?.into_any(),
                    ),
                    Some(VAL_KIND_FLOAT) => {
                        if for_coalesce {
                            return Ok(None);
                        }
                        ("avg_float", VAL_KIND_FLOAT, 0.0f64.into_pyobject(py)?.into_any())
                    }
                    Some(VAL_KIND_DECIMAL) => {
                        if for_coalesce {
                            return Ok(None);
                        }
                        let d0 = agg_types.decimal_cls.bind(py).call1((0i64,))?;
                        ("decimal", VAL_KIND_DECIMAL, d0)
                    }
                    _ => return Ok(None),
                };
            let raw_empty = 0i64.into_pyobject(py)?.into_any();
            return Ok(Some(CompiledAggItem {
                spec: AggSpec {
                    alias: alias.to_owned(),
                    func: agg_func,
                    default_val: None,
                    filter: filter_node,
                },
                coerce_kind,
                value_kind,
                empty_default,
                raw_empty_for_coalesce: raw_empty,
            }));
        }

        if src0.get_type_ptr() as usize != agg_types.f_type_addr {
            return Ok(None);
        }
        let name_any = src0.getattr(intern!(py, "name"))?;
        if name_any.get_type_ptr() as usize != agg_types.str_type_addr {
            return Ok(None);
        }
        let f_name = name_any.cast::<PyString>()?.to_str()?;
        let Some((col_ref, src_kind)) = resolve_f_col(ctx, f_name, false, allow_mv)? else {
            return Ok(None);
        };
        let col_expr = ScalarExpr::Col(col_ref);

        match agg_kind {
            AggKind::Sum => {
                if !matches!(src_kind, VAL_KIND_INT | VAL_KIND_FLOAT | VAL_KIND_DECIMAL) {
                    return Ok(None);
                }
                let target_kind = explicit_kind.unwrap_or(src_kind);
                if target_kind == VAL_KIND_DECIMAL {
                    let (def_param, empty_def) = if has_default {
                        let dv_addr = def_val.get_type_ptr() as usize;
                        if dv_addr == agg_types.decimal_type_addr {
                            if !def_val.call_method0(intern!(py, "is_finite"))?.is_truthy()? {
                                return Ok(None);
                            }
                            let p = make_decimal_deferred_prep(ctx, agg_types, &def_val, "exact")?;
                            (Some(p), def_val.clone())
                        } else if dv_addr == agg_types.int_type_addr {
                            let Ok(n) = def_val.extract::<i64>() else {
                                return Ok(None);
                            };
                            let d_v = agg_types.decimal_cls.bind(py).call1((n,))?;
                            let p = make_decimal_deferred_prep(ctx, agg_types, &d_v, "exact")?;
                            (Some(p), d_v)
                        } else {
                            return Ok(None);
                        }
                    } else {
                        (None, py.None().into_bound(py))
                    };
                    let func = if is_distinct {
                        AggFunc::SumDistinct(col_expr)
                    } else {
                        AggFunc::Sum(col_expr)
                    };
                    let raw_empty = if has_default {
                        def_val
                    } else {
                        py.None().into_bound(py)
                    };
                    return Ok(Some(CompiledAggItem {
                        spec: AggSpec {
                            alias: alias.to_owned(),
                            func,
                            default_val: def_param,
                            filter: filter_node,
                        },
                        coerce_kind: "decimal",
                        value_kind: VAL_KIND_DECIMAL,
                        empty_default: empty_def,
                        raw_empty_for_coalesce: raw_empty,
                    }));
                }

                if !matches!(target_kind, VAL_KIND_INT | VAL_KIND_FLOAT) {
                    return Ok(None);
                }
                let mut default_is_float = false;
                let (def_param, empty_def) = if has_default {
                    let dv_addr = def_val.get_type_ptr() as usize;
                    if dv_addr == agg_types.int_type_addr {
                        let Ok(n) = def_val.extract::<i64>() else {
                            return Ok(None);
                        };
                        let ed = if target_kind == VAL_KIND_FLOAT {
                            (n as f64).into_pyobject(py)?.into_any()
                        } else {
                            def_val.clone()
                        };
                        (Some(SqlParam::Int(n)), ed)
                    } else if dv_addr == agg_types.float_type_addr {
                        let f: f64 = def_val.extract()?;
                        if !f.is_finite() {
                            return Ok(None);
                        }
                        default_is_float = true;
                        let ed = if target_kind == VAL_KIND_INT && explicit_kind == Some(VAL_KIND_INT)
                        {
                            if f.abs() >= ((1i64 << 53) as f64) {
                                return Ok(None);
                            }
                            (f as i64).into_pyobject(py)?.into_any()
                        } else {
                            def_val.clone()
                        };
                        (Some(SqlParam::Float(f)), ed)
                    } else {
                        return Ok(None);
                    }
                } else {
                    (None, py.None().into_bound(py))
                };

                let coerce_kind = if explicit_kind.is_some() {
                    if target_kind == VAL_KIND_FLOAT {
                        "sum_float"
                    } else {
                        "sum_int"
                    }
                } else if src_kind == VAL_KIND_FLOAT || default_is_float {
                    "sum_float"
                } else {
                    "sum_int"
                };
                let value_kind = if coerce_kind == "sum_float" {
                    VAL_KIND_FLOAT
                } else {
                    VAL_KIND_INT
                };
                let func = if is_distinct {
                    AggFunc::SumDistinct(col_expr)
                } else {
                    AggFunc::Sum(col_expr)
                };
                let raw_empty = if has_default {
                    def_val
                } else {
                    py.None().into_bound(py)
                };
                Ok(Some(CompiledAggItem {
                    spec: AggSpec {
                        alias: alias.to_owned(),
                        func,
                        default_val: def_param,
                        filter: filter_node,
                    },
                    coerce_kind,
                    value_kind,
                    empty_default: empty_def,
                    raw_empty_for_coalesce: raw_empty,
                }))
            }
            AggKind::Avg => {
                if !matches!(src_kind, VAL_KIND_INT | VAL_KIND_FLOAT | VAL_KIND_DECIMAL) {
                    return Ok(None);
                }
                let target_kind = explicit_kind.unwrap_or(if src_kind == VAL_KIND_DECIMAL {
                    VAL_KIND_DECIMAL
                } else {
                    VAL_KIND_FLOAT
                });
                if target_kind == VAL_KIND_DECIMAL {
                    let (def_param, empty_def) = if has_default {
                        let dv_addr = def_val.get_type_ptr() as usize;
                        if dv_addr == agg_types.decimal_type_addr {
                            if !def_val.call_method0(intern!(py, "is_finite"))?.is_truthy()? {
                                return Ok(None);
                            }
                            let p = make_decimal_deferred_prep(ctx, agg_types, &def_val, "exact")?;
                            (Some(p), def_val.clone())
                        } else if dv_addr == agg_types.int_type_addr {
                            let Ok(n) = def_val.extract::<i64>() else {
                                return Ok(None);
                            };
                            let d_v = agg_types.decimal_cls.bind(py).call1((n,))?;
                            let p = make_decimal_deferred_prep(ctx, agg_types, &d_v, "exact")?;
                            (Some(p), d_v)
                        } else {
                            return Ok(None);
                        }
                    } else {
                        (None, py.None().into_bound(py))
                    };
                    let func = if is_distinct {
                        AggFunc::AvgDistinct(col_expr)
                    } else {
                        AggFunc::Avg(col_expr)
                    };
                    let raw_empty = if has_default {
                        def_val
                    } else {
                        py.None().into_bound(py)
                    };
                    return Ok(Some(CompiledAggItem {
                        spec: AggSpec {
                            alias: alias.to_owned(),
                            func,
                            default_val: def_param,
                            filter: filter_node,
                        },
                        coerce_kind: "decimal",
                        value_kind: VAL_KIND_DECIMAL,
                        empty_default: empty_def,
                        raw_empty_for_coalesce: raw_empty,
                    }));
                }

                if !matches!(target_kind, VAL_KIND_INT | VAL_KIND_FLOAT) {
                    return Ok(None);
                }
                let (def_param, empty_def) = if has_default {
                    let dv_addr = def_val.get_type_ptr() as usize;
                    if dv_addr == agg_types.int_type_addr {
                        let Ok(n) = def_val.extract::<i64>() else {
                            return Ok(None);
                        };
                        let ed = if target_kind == VAL_KIND_FLOAT {
                            (n as f64).into_pyobject(py)?.into_any()
                        } else {
                            def_val.clone()
                        };
                        (Some(SqlParam::Int(n)), ed)
                    } else if dv_addr == agg_types.float_type_addr {
                        let f: f64 = def_val.extract()?;
                        if !f.is_finite() {
                            return Ok(None);
                        }
                        let ed = if target_kind == VAL_KIND_INT {
                            if f.abs() >= ((1i64 << 53) as f64) {
                                return Ok(None);
                            }
                            (f as i64).into_pyobject(py)?.into_any()
                        } else {
                            def_val.clone()
                        };
                        (Some(SqlParam::Float(f)), ed)
                    } else {
                        return Ok(None);
                    }
                } else {
                    (None, py.None().into_bound(py))
                };

                let coerce_kind = if target_kind == VAL_KIND_INT {
                    "sum_int"
                } else {
                    "avg_float"
                };
                let func = if is_distinct {
                    AggFunc::AvgDistinct(col_expr)
                } else {
                    AggFunc::Avg(col_expr)
                };
                let raw_empty = if has_default {
                    def_val
                } else {
                    py.None().into_bound(py)
                };
                Ok(Some(CompiledAggItem {
                    spec: AggSpec {
                        alias: alias.to_owned(),
                        func,
                        default_val: def_param,
                        filter: filter_node,
                    },
                    coerce_kind,
                    value_kind: target_kind,
                    empty_default: empty_def,
                    raw_empty_for_coalesce: raw_empty,
                }))
            }
            AggKind::Min | AggKind::Max => {
                if !matches!(
                    src_kind,
                    VAL_KIND_INT
                        | VAL_KIND_FLOAT
                        | VAL_KIND_STR
                        | VAL_KIND_BOOL
                        | VAL_KIND_DECIMAL
                        | VAL_KIND_DATE
                        | VAL_KIND_DATETIME
                        | VAL_KIND_TIME
                ) {
                    return Ok(None);
                }
                let out_kind = match explicit_kind {
                    None => src_kind,
                    Some(ek) => {
                        if ek == src_kind
                            || (matches!(ek, VAL_KIND_INT | VAL_KIND_FLOAT | VAL_KIND_DECIMAL)
                                && matches!(
                                    src_kind,
                                    VAL_KIND_INT | VAL_KIND_FLOAT | VAL_KIND_DECIMAL
                                ))
                        {
                            ek
                        } else {
                            return Ok(None);
                        }
                    }
                };
                let (def_param, empty_def) = if has_default {
                    let dv_addr = def_val.get_type_ptr() as usize;
                    match out_kind {
                        VAL_KIND_INT => {
                            if dv_addr != agg_types.int_type_addr {
                                return Ok(None);
                            }
                            let Ok(n) = def_val.extract::<i64>() else {
                                return Ok(None);
                            };
                            (Some(SqlParam::Int(n)), def_val.clone())
                        }
                        VAL_KIND_FLOAT => {
                            if dv_addr == agg_types.float_type_addr {
                                let f: f64 = def_val.extract()?;
                                if !f.is_finite() {
                                    return Ok(None);
                                }
                                (Some(SqlParam::Float(f)), def_val.clone())
                            } else if dv_addr == agg_types.int_type_addr {
                                let Ok(n) = def_val.extract::<i64>() else {
                                    return Ok(None);
                                };
                                (Some(SqlParam::Float(n as f64)), def_val.clone())
                            } else {
                                return Ok(None);
                            }
                        }
                        VAL_KIND_STR => {
                            if dv_addr != agg_types.str_type_addr {
                                return Ok(None);
                            }
                            (Some(SqlParam::Str(def_val.extract::<String>()?)), def_val.clone())
                        }
                        VAL_KIND_BOOL => {
                            if dv_addr != agg_types.bool_type_addr {
                                return Ok(None);
                            }
                            (Some(SqlParam::Bool(def_val.extract::<bool>()?)), def_val.clone())
                        }
                        VAL_KIND_DECIMAL => {
                            if dv_addr == agg_types.decimal_type_addr {
                                if !def_val.call_method0(intern!(py, "is_finite"))?.is_truthy()? {
                                    return Ok(None);
                                }
                                let p =
                                    make_decimal_deferred_prep(ctx, agg_types, &def_val, "exact")?;
                                (Some(p), def_val.clone())
                            } else if dv_addr == agg_types.int_type_addr {
                                let Ok(n) = def_val.extract::<i64>() else {
                                    return Ok(None);
                                };
                                let d_v = agg_types.decimal_cls.bind(py).call1((n,))?;
                                let p = make_decimal_deferred_prep(ctx, agg_types, &d_v, "exact")?;
                                (Some(p), d_v)
                            } else {
                                return Ok(None);
                            }
                        }
                        _ => return Ok(None),
                    }
                } else {
                    (None, py.None().into_bound(py))
                };
                let coerce_kind = match out_kind {
                    VAL_KIND_BOOL => "bool_sqlite",
                    VAL_KIND_DECIMAL => "decimal",
                    VAL_KIND_DATE => "date",
                    VAL_KIND_DATETIME => "datetime",
                    VAL_KIND_TIME => "time",
                    _ => {
                        if explicit_kind.is_some() && out_kind != src_kind {
                            val_kind_name(out_kind).unwrap_or("none")
                        } else {
                            "none"
                        }
                    }
                };
                let func = if agg_kind == AggKind::Min {
                    AggFunc::Min(col_expr)
                } else {
                    AggFunc::Max(col_expr)
                };
                let raw_empty = if has_default {
                    def_val
                } else {
                    py.None().into_bound(py)
                };
                Ok(Some(CompiledAggItem {
                    spec: AggSpec {
                        alias: alias.to_owned(),
                        func,
                        default_val: def_param,
                        filter: filter_node,
                    },
                    coerce_kind,
                    value_kind: out_kind,
                    empty_default: empty_def,
                    raw_empty_for_coalesce: raw_empty,
                }))
            }
            AggKind::Count => unreachable!(),
        }
    }

    fn compile_value_for_coalesce<'py>(
        ctx: &mut FilterBuildCtx<'_, 'py>,
        agg_types: &FastAggTypes,
        val_expr: &Bound<'py, PyAny>,
    ) -> PyResult<Option<(ScalarExpr, u8, Bound<'py, PyAny>)>> {
        let py = ctx.py;
        let explicit_kind: Option<u8> = match get_explicit_output_field(py, val_expr)? {
            Some(of) => match classify_explicit_output_field(py, &of, agg_types)? {
                Some(k) => Some(k),
                None => return Ok(None),
            },
            None => None,
        };
        let val = val_expr.getattr(intern!(py, "value"))?;
        if val.is_none() {
            let kind = explicit_kind.unwrap_or(VAL_KIND_NULL);
            return Ok(Some((ScalarExpr::Lit(SqlParam::Null), kind, val)));
        }
        let vt_addr = val.get_type_ptr() as usize;
        if vt_addr == agg_types.bool_type_addr {
            let b: bool = val.extract()?;
            return match explicit_kind {
                None | Some(VAL_KIND_BOOL) => Ok(Some((pg_bool_lit(b), VAL_KIND_BOOL, val))),
                Some(VAL_KIND_INT) => {
                    Ok(Some((pg_int_lit(if b { 1 } else { 0 }), VAL_KIND_INT, val)))
                }
                _ => Ok(None),
            };
        }
        if vt_addr == agg_types.int_type_addr {
            let Ok(iv) = val.extract::<i64>() else {
                return Ok(None);
            };
            return match explicit_kind {
                None | Some(VAL_KIND_INT) => Ok(Some((pg_int_lit(iv), VAL_KIND_INT, val))),
                Some(VAL_KIND_FLOAT) => Ok(Some((pg_float_lit(iv as f64), VAL_KIND_FLOAT, val))),
                Some(VAL_KIND_DECIMAL) => {
                    let d_v = agg_types.decimal_cls.bind(py).call1((iv,))?;
                    let p = make_decimal_deferred_prep(ctx, agg_types, &d_v, "lit")?;
                    Ok(Some((
                        ScalarExpr::CastNumeric(Box::new(ScalarExpr::Lit(p))),
                        VAL_KIND_DECIMAL,
                        val,
                    )))
                }
                _ => Ok(None),
            };
        }
        if vt_addr == agg_types.float_type_addr {
            let fv: f64 = val.extract()?;
            if !fv.is_finite() {
                return Ok(None);
            }
            return match explicit_kind {
                None | Some(VAL_KIND_FLOAT) => Ok(Some((pg_float_lit(fv), VAL_KIND_FLOAT, val))),
                Some(VAL_KIND_DECIMAL) => {
                    let p = make_decimal_deferred_prep(ctx, agg_types, &val, "lit")?;
                    Ok(Some((
                        ScalarExpr::CastNumeric(Box::new(ScalarExpr::Lit(p))),
                        VAL_KIND_DECIMAL,
                        val,
                    )))
                }
                _ => Ok(None),
            };
        }
        if vt_addr == agg_types.decimal_type_addr {
            if !val.call_method0(intern!(py, "is_finite"))?.is_truthy()? {
                return Ok(None);
            }
            return match explicit_kind {
                None | Some(VAL_KIND_DECIMAL) => {
                    let p = make_decimal_deferred_prep(ctx, agg_types, &val, "lit")?;
                    let literal = Box::new(ScalarExpr::Lit(p));
                    let expr = if agg_types.sqlite_decimal_literal_as_real {
                        ScalarExpr::UnaryFunc {
                            func: crate::ir::ScalarFunc::SqliteCastReal,
                            arg: literal,
                        }
                    } else {
                        ScalarExpr::CastNumeric(literal)
                    };
                    Ok(Some((expr, VAL_KIND_DECIMAL, val)))
                }
                Some(VAL_KIND_FLOAT) => {
                    let fv: f64 = val.extract()?;
                    if !fv.is_finite() {
                        return Ok(None);
                    }
                    Ok(Some((pg_float_lit(fv), VAL_KIND_FLOAT, val)))
                }
                _ => Ok(None),
            };
        }
        if vt_addr == agg_types.str_type_addr {
            if matches!(explicit_kind, None | Some(VAL_KIND_STR)) {
                let s: String = val.extract()?;
                return Ok(Some((ScalarExpr::Lit(SqlParam::Str(s)), VAL_KIND_STR, val)));
            }
            return Ok(None);
        }
        Ok(None)
    }

    #[allow(clippy::type_complexity)]
    fn compile_coalesce<'py>(
        ctx: &mut FilterBuildCtx<'_, 'py>,
        agg_types: &FastAggTypes,
        alias: &str,
        expr: &Bound<'py, PyAny>,
    ) -> PyResult<Option<(ScalarExpr, &'static str, u8, Bound<'py, PyAny>)>> {
        let py = ctx.py;
        if expr.getattr(intern!(py, "extra"))?.is_truthy()? {
            return Ok(None);
        }
        let tmpl_any = expr.getattr(intern!(py, "template"))?;
        let Ok(tmpl) = tmpl_any.extract::<&str>() else {
            return Ok(None);
        };
        if tmpl != agg_types.coalesce_default_template {
            return Ok(None);
        }
        let explicit_kind: Option<u8> = match get_explicit_output_field(py, expr)? {
            Some(of) => match classify_explicit_output_field(py, &of, agg_types)? {
                Some(k) => Some(k),
                None => return Ok(None),
            },
            None => None,
        };
        let src_any = expr.getattr(intern!(py, "source_expressions"))?;
        let Ok(src_list) = src_any.cast::<PyList>() else {
            return Ok(None);
        };
        let n_src = src_list.len();
        if n_src < 2 {
            return Ok(None);
        }

        let mut sub_exprs: Vec<ScalarExpr> = Vec::with_capacity(n_src);
        let mut arg_kinds: Vec<u8> = Vec::with_capacity(n_src);
        let mut has_agg = false;
        let mut empty_default: Option<Bound<'py, PyAny>> = None;

        for idx in 0..n_src {
            let sub = src_list.get_item(idx)?;
            let sub_addr = sub.get_type_ptr() as usize;
            if let Some(sub_agg_kind) = classify_agg_kind(sub_addr, agg_types) {
                let Some(compiled) = compile_single_agg(
                    ctx,
                    agg_types,
                    alias,
                    &sub,
                    sub_agg_kind,
                    false,
                    true,
                )?
                else {
                    return Ok(None);
                };
                has_agg = true;
                let mut sc = ScalarExpr::Agg(Box::new(compiled.spec));
                if compiled.value_kind == VAL_KIND_DECIMAL {
                    sc = ScalarExpr::CastNumeric(Box::new(sc));
                }
                sub_exprs.push(sc);
                arg_kinds.push(compiled.value_kind);
                if empty_default.is_none() && !compiled.raw_empty_for_coalesce.is_none() {
                    empty_default = Some(compiled.raw_empty_for_coalesce);
                }
            } else if sub_addr == agg_types.value_type_addr {
                let Some((val_sc, val_kind, val_empty)) =
                    compile_value_for_coalesce(ctx, agg_types, &sub)?
                else {
                    return Ok(None);
                };
                sub_exprs.push(val_sc);
                arg_kinds.push(val_kind);
                if empty_default.is_none() && !val_empty.is_none() {
                    empty_default = Some(val_empty);
                }
            } else {
                return Ok(None);
            }
        }

        if !has_agg {
            return Ok(None);
        }
        let Some(res_kind) = resolve_coalesce_kind(&arg_kinds, explicit_kind) else {
            return Ok(None);
        };
        let mut coal = ScalarExpr::Coalesce(sub_exprs);
        if res_kind == VAL_KIND_DECIMAL {
            coal = ScalarExpr::CastNumeric(Box::new(coal));
        }
        let coerce_kind = coalesce_coerce_kind(res_kind, explicit_kind);
        let final_empty = empty_default.unwrap_or_else(|| py.None().into_bound(py));
        Ok(Some((coal, coerce_kind, res_kind, final_empty)))
    }

    #[allow(clippy::type_complexity, clippy::too_many_arguments)]
    pub(crate) fn compile_agg_items_fast_inner<'py>(
        py: Python<'py>,
        rust_schema: &RustSchemaMeta,
        plan: &crate::NativeQueryPlan,
        args: &Bound<'py, PyTuple>,
        kwargs: &Bound<'py, PyDict>,
        agg_types: &FastAggTypes,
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
        if !rust_schema.check_relations_fresh(py) {
            return Ok(None);
        }
        let total = kwargs.len() + args.len();
        if total == 0 {
            return Ok(None);
        }

        let mut items_in: Vec<(String, Bound<'py, PyAny>)> = Vec::with_capacity(total);
        let mut seen_aliases: Option<HashSet<String>> = if args.is_empty() {
            None
        } else {
            Some(HashSet::with_capacity(total))
        };

        for (k_obj, v_obj) in kwargs.iter() {
            if k_obj.get_type_ptr() as usize != agg_types.str_type_addr {
                return Ok(None);
            }
            let alias = k_obj.cast::<PyString>()?.to_str()?;
            if !is_safe_ascii_identifier(alias) {
                return Ok(None);
            }
            let alias_owned = alias.to_owned();
            if let Some(seen) = &mut seen_aliases {
                seen.insert(alias_owned.clone());
            }
            items_in.push((alias_owned, v_obj));
        }

        for idx in 0..args.len() {
            let arg = args.get_item(idx)?;
            let a_addr = arg.get_type_ptr() as usize;
            if classify_agg_kind(a_addr, agg_types).is_none() {
                return Ok(None);
            }
            let Ok(alias_any) = arg.getattr(intern!(py, "default_alias")) else {
                return Ok(None);
            };
            if alias_any.get_type_ptr() as usize != agg_types.str_type_addr {
                return Ok(None);
            }
            let alias = alias_any.cast::<PyString>()?.to_str()?;
            if !is_safe_ascii_identifier(alias) {
                return Ok(None);
            }
            let alias_owned = alias.to_owned();
            if let Some(seen) = &mut seen_aliases
                && !seen.insert(alias_owned.clone())
            {
                return Ok(None);
            }
            items_in.push((alias_owned, arg));
        }

        let mut ctx = FilterBuildCtx::new_for_agg(py, rust_schema, plan.plan_joins(), filter_types);

        let mut rust_items_vec: Vec<Bound<'py, PyAny>> = Vec::with_capacity(total);
        let mut aliases_vec: Vec<Bound<'py, PyAny>> = Vec::with_capacity(total);
        let mut coerce_pairs_vec: Vec<Bound<'py, PyAny>> = Vec::with_capacity(total);
        let mut empty_defaults_vec: Vec<Bound<'py, PyAny>> = Vec::with_capacity(total);

        for (alias, expr) in items_in {
            ctx.opaque_offset = 0;
            ctx.new_opaque_values.clear();
            let vt_addr = expr.get_type_ptr() as usize;

            if let Some(agg_kind) = classify_agg_kind(vt_addr, agg_types) {
                let Some(compiled) = compile_single_agg(
                    &mut ctx,
                    agg_types,
                    &alias,
                    &expr,
                    agg_kind,
                    true,
                    false,
                )?
                else {
                    return Ok(None);
                };
                let Some(vk_name) = val_kind_name(compiled.value_kind) else {
                    return Ok(None);
                };
                let item_opaque = std::mem::take(&mut ctx.new_opaque_values);
                let native_agg = crate::NativeAgg::from_parts(compiled.spec, item_opaque);
                let py_agg = Py::new(py, native_agg)?.into_bound(py).into_any();
                let tag_agg = intern!(py, "agg").clone().into_any();
                let rust_entry = PyTuple::new(py, [tag_agg, py_agg])?.into_any();
                let py_alias = PyString::new(py, &alias).into_any();
                let coerce_pair = (compiled.coerce_kind, vk_name).into_pyobject(py)?.into_any();

                rust_items_vec.push(rust_entry);
                aliases_vec.push(py_alias);
                coerce_pairs_vec.push(coerce_pair);
                empty_defaults_vec.push(compiled.empty_default);
            } else if vt_addr == agg_types.coalesce_type_addr {
                let Some((coal_expr, coerce_kind, res_kind, empty_default)) =
                    compile_coalesce(&mut ctx, agg_types, &alias, &expr)?
                else {
                    return Ok(None);
                };
                let Some(vk_name) = val_kind_name(res_kind) else {
                    return Ok(None);
                };
                let item_opaque = std::mem::take(&mut ctx.new_opaque_values);
                let native_expr = crate::NativeExpr::from_parts(coal_expr, item_opaque);
                let py_expr = Py::new(py, native_expr)?.into_bound(py).into_any();
                let py_alias = PyString::new(py, &alias).into_any();
                let payload = PyTuple::new(py, [py_alias.clone(), py_expr])?.into_any();
                let tag_expr = intern!(py, "expr").clone().into_any();
                let rust_entry = PyTuple::new(py, [tag_expr, payload])?.into_any();
                let coerce_pair = (coerce_kind, vk_name).into_pyobject(py)?.into_any();

                rust_items_vec.push(rust_entry);
                aliases_vec.push(py_alias);
                coerce_pairs_vec.push(coerce_pair);
                empty_defaults_vec.push(empty_default);
            } else {
                return Ok(None);
            }
        }

        if ctx.has_window {
            return Ok(None);
        }

        let sub_dbs = ctx.build_subquery_dbs_frozenset()?;
        let added_joins: Vec<JoinSpec> = ctx
            .pending_joins
            .into_iter()
            .map(|pj| pj.join_spec)
            .collect();
        let updated_plan = if added_joins.is_empty() {
            None
        } else {
            Some(plan.clone_with_extra_joins(py, added_joins))
        };

        let rust_items = PyList::new(py, rust_items_vec)?;
        let aliases_tup = PyTuple::new(py, aliases_vec)?;
        let coerce_pairs_tup = PyTuple::new(py, coerce_pairs_vec)?;
        let empty_defaults_tup = PyTuple::new(py, empty_defaults_vec)?;

        Ok(Some((
            updated_plan,
            rust_items,
            aliases_tup,
            coerce_pairs_tup,
            empty_defaults_tup,
            true,
            sub_dbs,
        )))
    }

    pub(crate) fn register_fast_agg(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<FastAggTypes>()?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_is_safe_ascii_identifier() {
        assert!(is_safe_ascii_identifier("total"));
        assert!(is_safe_ascii_identifier("_cnt_1"));
        assert!(is_safe_ascii_identifier("A"));
        assert!(!is_safe_ascii_identifier(""));
        assert!(!is_safe_ascii_identifier("1abc"));
        assert!(!is_safe_ascii_identifier("*__count"));
        assert!(!is_safe_ascii_identifier("a-b"));
        assert!(!is_safe_ascii_identifier("café"));
    }

    #[test]
    fn test_resolve_coalesce_kind_rules() {
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_INT, VAL_KIND_INT], None),
            Some(VAL_KIND_INT)
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_DECIMAL, VAL_KIND_DECIMAL], None),
            Some(VAL_KIND_DECIMAL)
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_DECIMAL, VAL_KIND_NULL], None),
            Some(VAL_KIND_DECIMAL)
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_DECIMAL, VAL_KIND_INT], None),
            None
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_DECIMAL, VAL_KIND_INT], Some(VAL_KIND_DECIMAL)),
            Some(VAL_KIND_DECIMAL)
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_INT, VAL_KIND_INT], Some(VAL_KIND_DECIMAL)),
            None
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_INT, VAL_KIND_FLOAT], Some(VAL_KIND_FLOAT)),
            Some(VAL_KIND_FLOAT)
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_INT, VAL_KIND_STR], Some(VAL_KIND_INT)),
            None
        );
        assert_eq!(
            resolve_coalesce_kind(&[VAL_KIND_OTHER, VAL_KIND_INT], None),
            None
        );
    }

    #[test]
    fn test_coalesce_coerce_and_agg_distinct_rules() {
        assert_eq!(coalesce_coerce_kind(VAL_KIND_INT, None), "int");
        assert_eq!(coalesce_coerce_kind(VAL_KIND_FLOAT, None), "float");
        assert_eq!(coalesce_coerce_kind(VAL_KIND_DECIMAL, None), "decimal");
        assert_eq!(coalesce_coerce_kind(VAL_KIND_BOOL, None), "bool_sqlite");
        assert_eq!(
            coalesce_coerce_kind(VAL_KIND_BOOL, Some(VAL_KIND_BOOL)),
            "bool"
        );
        assert_eq!(coalesce_coerce_kind(VAL_KIND_STR, None), "none");
        assert_eq!(
            coalesce_coerce_kind(VAL_KIND_STR, Some(VAL_KIND_STR)),
            "str"
        );

        assert!(agg_distinct_allowed(AggKind::Count, true));
        assert!(agg_distinct_allowed(AggKind::Sum, true));
        assert!(agg_distinct_allowed(AggKind::Avg, true));
        assert!(!agg_distinct_allowed(AggKind::Min, true));
        assert!(!agg_distinct_allowed(AggKind::Max, true));
        assert!(agg_distinct_allowed(AggKind::Min, false));
        assert!(agg_distinct_allowed(AggKind::Max, false));
    }
}
