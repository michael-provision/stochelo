pub mod combinators;
pub mod compiler;
pub mod coverage_ext;
pub mod fast_agg;
pub mod fast_create;
pub mod fast_filter;
pub mod fast_json;
pub mod fast_prefetch;
pub mod fast_save;
pub mod hydrate;
pub mod ir;
pub mod pg_copy;
#[cfg(feature = "python")]
mod pg_result_text;
pub mod pg_tls;
pub mod plan_cache;
pub mod plan_exec;
pub mod router;
#[cfg(feature = "sqlite-extension")]
mod sqlite_runtime;
pub mod windows;
pub mod wire_exec;
pub mod wire_v2;
pub mod writes_ext;

#[cfg(feature = "python")]
pub(crate) use py_bindings::{
    clear_combinator_ordering_recursive, rebase_opaque_combinator, rebase_opaque_subquery,
    NativeAgg, NativeCombinatorPlan, NativeExpr,
    NativeFilter, NativeQueryPlan,
};

#[cfg(feature = "python")]
pub(crate) mod py_bindings {
    use std::borrow::Cow;
    use std::collections::{HashMap, HashSet};
    use std::sync::{Arc, OnceLock};

    use pyo3::exceptions::PyValueError;
    use pyo3::prelude::*;
    use pyo3::types::{
        PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PySequence, PyString, PyTuple,
    };

    use crate::fast_filter::py_fast_filter::UnboundOuterRef;
    use crate::combinators::{
        compile_combinator_count_with_ordering, compile_combinator_exists_with_projection,
        compile_combinator_select,
        CombinatorBranch, CombinatorCompileError, CombinatorOp, CombinatorOrderTerm,
        CombinatorPlan,
    };
    use crate::compiler::{
        collect_distinct_extra_select, compile_aggregate, compile_aggregate_items,
        compile_count_with_distinct_targets,
        compile_delete, compile_exists_with_distinct_targets, compile_insert_with_casts,
        compile_pg_unnest_insert_sql, compile_qualify_count, compile_qualify_exists,
        compile_qualify_select_with_options, compile_select_with_distinct_targets, compile_update_with_joins,
        CompiledQuery,
    };
    use crate::coverage_ext::{
        find_sqlite_compile_error_in_agg, find_sqlite_compile_error_in_conditions,
        find_sqlite_compile_error_in_filter,
        find_sqlite_compile_error_in_plan, find_sqlite_compile_error_in_scalar,
        find_sqlite_compile_error_in_select_items, is_valid_collation_name,
        is_valid_pg_array_type, is_valid_pg_cast_type, is_valid_sql_func_name,
        visit_coverage_ext_expr_mut, visit_coverage_ext_expr_params_mut,
        visit_coverage_ext_filter_mut, CoverageExtExpr, CoverageExtFilter, DatePart,
        DateSourceKind, DateTruncKind, JsonLookupOp, MathFuncKind, PgArrayOp, PgBinaryOpKind,
        PgHStoreFuncKind, PgLiteralType, PgRangeFuncKind, PgSearchCombineOp, PgSearchQueryKind,
        PgTrigramKind, SqliteCompileError, TextFuncKind, TextLookupKind, TupleCmpOp, TzSpec,
    };
    use crate::hydrate::{
        extract_bulk_insert_columnar, extract_bulk_insert_params, finalize_bulk_insert_objs,
        hydrate_and_group_by_key, hydrate_in_bulk, hydrate_models, hydrate_models_with_relations,
        hydrate_named_values_list, hydrate_single_model, hydrate_values, hydrate_values_list,
        rows_match_coercions,
    };
    use crate::ir::{
        combine_filters, combine_joins, rename_col_ref, rename_join_keys_in_agg,
        rename_join_keys_in_filter, rename_join_keys_in_join_spec,
        rename_join_keys_in_order_terms, rename_join_keys_in_scalar, AggFunc, AggSpec, ArithOp,
        BitwiseOp, ColRef, Dialect, DistinctOnTarget, ExprCmpOp, FilterNode, GroupByTerm, JoinSpec,
        Lookup, OrderTarget, OrderTerm, ScalarExpr, ScalarFunc, SelectForUpdateSpec, SelectItem,
        SliceSpec, SqlParam, SubqueryPlan, TableSchema, UpdateValue,
    };
    use crate::router::{route_query, RouteDecision, StranglerRequest};
    use crate::windows::{
        plan_window_flags, qualify_window_flags, visit_ext_func_mut, visit_window_mut, ExtFuncExpr,
        WindowFrameExclusion, WindowFrameKind, WindowFrameSpec, WindowFunc, WindowOrderTerm,
        WindowSpec,
    };
    use crate::wire_exec::py_wire::{
        wire_close_connections, wire_exec_aggregate, wire_exec_count, wire_exec_exists,
        wire_exec_models, wire_exec_models_with_relations, wire_exec_values,
        wire_exec_values_list, wire_rewrite_sql,
    };

    pub(crate) fn uses_builtin_int_conversion(value: &Bound<'_, PyAny>) -> PyResult<bool> {
        let py = value.py();
        let name = pyo3::intern!(py, "__int__");
        let conversion = value.get_type().getattr(name)?;
        Ok(conversion.is(&py.get_type::<PyInt>().getattr(name)?))
    }

    fn py_to_sql_param(
        obj: &Bound<'_, PyAny>,
        opaque_values: &mut Vec<Py<PyAny>>,
    ) -> PyResult<SqlParam> {
        if obj.is_none() {
            Ok(SqlParam::Null)
        } else if obj.is_instance_of::<PyBool>() {
            Ok(SqlParam::Bool(obj.extract::<bool>()?))
        } else if obj.is_instance_of::<PyInt>() {
            match obj.extract::<i64>() {
                Ok(n) => Ok(SqlParam::Int(n)),
                Err(_) => {
                    let idx = opaque_values.len();
                    opaque_values.push(obj.clone().unbind());
                    Ok(SqlParam::OpaqueIndex(idx))
                }
            }
        } else if obj.is_instance_of::<PyFloat>() {
            Ok(SqlParam::Float(obj.extract::<f64>()?))
        } else if let Ok(s) = obj.extract::<String>() {
            Ok(SqlParam::Str(s))
        } else if obj.is_instance_of::<PyBytes>() {
            Ok(SqlParam::Bytes(obj.extract::<Vec<u8>>()?))
        } else {
            let idx = opaque_values.len();
            opaque_values.push(obj.clone().unbind());
            Ok(SqlParam::OpaqueIndex(idx))
        }
    }

    fn build_simple_lookup(
        op: &str,
        value: &Bound<'_, PyAny>,
        opaque_values: &mut Vec<Py<PyAny>>,
    ) -> PyResult<Lookup> {
        match op {
            "exact" => {
                if value.is_none() {
                    Ok(Lookup::IsNull(true))
                } else {
                    Ok(Lookup::Exact(py_to_sql_param(value, opaque_values)?))
                }
            }
            "isnull" => Ok(Lookup::IsNull(value.extract::<bool>()?)),
            "gt" => Ok(Lookup::Gt(py_to_sql_param(value, opaque_values)?)),
            "gte" => Ok(Lookup::Gte(py_to_sql_param(value, opaque_values)?)),
            "lt" => Ok(Lookup::Lt(py_to_sql_param(value, opaque_values)?)),
            "lte" => Ok(Lookup::Lte(py_to_sql_param(value, opaque_values)?)),
            "in" => {
                let items: Vec<Bound<'_, PyAny>> = value.extract()?;
                let mut params = Vec::with_capacity(items.len());
                for item in items {
                    params.push(py_to_sql_param(&item, opaque_values)?);
                }
                Ok(Lookup::InList(params))
            }
            other => Err(PyValueError::new_err(format!(
                "unsupported simple lookup: {other}"
            ))),
        }
    }

    pub(crate) fn sql_param_to_py<'py>(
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
            SqlParam::SqliteIExact(value) => {
                let param = sql_param_to_py(py, value, opaque_values)?;
                Ok(py.import("stochelo.bridge")?.getattr("DeferredIExact")?.call1((param,))?.unbind())
            }
            SqlParam::OpaqueIndex(idx)
            | SqlParam::OrderLiteral(idx)
            | SqlParam::DecimalDefault { index: idx, .. } => Ok(opaque_values[*idx].clone_ref(py)),
        }
    }

    fn compiled_to_py<'py>(
        py: Python<'py>,
        compiled: CompiledQuery,
        opaque_values: &[Py<PyAny>],
    ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
        if compiled.params.is_empty() {
            return Ok((compiled.empty_result_set, compiled.sql, PyTuple::empty(py)));
        }
        let mut py_params: Vec<Py<PyAny>> = Vec::with_capacity(compiled.params.len());
        for p in &compiled.params {
            py_params.push(sql_param_to_py(py, p, opaque_values)?);
        }
        let tuple = PyTuple::new(py, py_params)?;
        Ok((compiled.empty_result_set, compiled.sql, tuple))
    }

    fn merge_opaque_values(
        target: &mut Vec<Py<PyAny>>,
        incoming: Vec<Py<PyAny>>,
    ) -> Vec<usize> {
        let mut map = Vec::with_capacity(incoming.len());
        for val in incoming {
            if let Some(existing_idx) = target.iter().position(|e| e.is(&val)) {
                map.push(existing_idx);
            } else {
                let idx = target.len();
                target.push(val);
                map.push(idx);
            }
        }
        map
    }

    fn map_opaque_param(param: &mut SqlParam, map_idx: &impl Fn(usize) -> usize) {
        if let SqlParam::OpaqueIndex(idx)
        | SqlParam::OrderLiteral(idx)
        | SqlParam::DecimalDefault { index: idx, .. } = param
        {
            *idx = map_idx(*idx);
        }
    }

    fn map_opaque_subquery(subq: &mut SubqueryPlan, map_idx: &impl Fn(usize) -> usize) {
        for join in &mut subq.joins {
            if let Some(extra_on) = &mut join.extra_on {
                map_opaque_node(extra_on, map_idx);
            }
        }
        for item in &mut subq.select_items {
            match item {
                SelectItem::Col(_) => {}
                SelectItem::Expr { expr, .. } => map_opaque_scalar(expr, map_idx),
                SelectItem::Agg(agg) => map_opaque_agg(agg, map_idx),
            }
        }
        map_opaque_node(&mut subq.filter, map_idx);
        for term in &mut subq.group_by {
            if let GroupByTerm::Expr(e) = term {
                map_opaque_scalar(e, map_idx);
            }
        }
        map_opaque_node(&mut subq.having, map_idx);
        for term in &mut subq.order_by {
            match &mut term.target {
                OrderTarget::Expr(e) => map_opaque_scalar(e, map_idx),
                OrderTarget::Agg(a) => map_opaque_agg(a, map_idx),
                OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
            }
        }
    }

    fn map_opaque_scalar(expr: &mut ScalarExpr, map_idx: &impl Fn(usize) -> usize) {
        match expr {
            ScalarExpr::Col(_) | ScalarExpr::OuterCol { .. } | ScalarExpr::JsonExtract { .. } => {}
            ScalarExpr::OuterExpr { expr, .. } => map_opaque_scalar(expr, map_idx),
            ScalarExpr::Lit(p) => map_opaque_param(p, map_idx),
            ScalarExpr::BinOp { left, right, .. } => {
                map_opaque_scalar(left, map_idx);
                map_opaque_scalar(right, map_idx);
            }
            ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => {
                for a in args {
                    map_opaque_scalar(a, map_idx);
                }
            }
            ScalarExpr::UnaryFunc { arg, .. } | ScalarExpr::CastNumeric(arg) => {
                map_opaque_scalar(arg, map_idx)
            }
            ScalarExpr::NullIf { a, b } => {
                map_opaque_scalar(a, map_idx);
                map_opaque_scalar(b, map_idx);
            }
            ScalarExpr::Case { branches, default } => {
                for (cond, res) in branches {
                    map_opaque_node(cond, map_idx);
                    map_opaque_scalar(res, map_idx);
                }
                map_opaque_scalar(default, map_idx);
            }
            ScalarExpr::Subquery(subq) | ScalarExpr::Exists(subq) => {
                map_opaque_subquery(subq, map_idx);
            }
            ScalarExpr::Window(spec) => {
                visit_window_mut(
                    spec,
                    &mut |e| map_opaque_scalar(e, map_idx),
                    &mut |a| map_opaque_agg(a, map_idx),
                );
            }
            ScalarExpr::ExtFunc(func) => {
                visit_ext_func_mut(func, &mut |e| map_opaque_scalar(e, map_idx));
            }
            ScalarExpr::CoverageExt(ext) => {
                visit_coverage_ext_expr_mut(
                    ext,
                    &mut |e| map_opaque_scalar(e, map_idx),
                    &mut |f| map_opaque_node(f, map_idx),
                );
                visit_coverage_ext_expr_params_mut(ext, &mut |p| map_opaque_param(p, map_idx));
            }
            ScalarExpr::Agg(agg) => map_opaque_agg(agg, map_idx),
            ScalarExpr::Neg(inner) | ScalarExpr::Unaliased(inner) => {
                map_opaque_scalar(inner, map_idx)
            }
            ScalarExpr::JsonObject(pairs) => {
                for (_, val) in pairs {
                    map_opaque_scalar(val, map_idx);
                }
            }
        }
    }

    fn map_opaque_order_terms(terms: &mut [OrderTerm], map_idx: &impl Fn(usize) -> usize) {
        for term in terms {
            match &mut term.target {
                OrderTarget::Expr(e) => map_opaque_scalar(e, map_idx),
                OrderTarget::Agg(a) => map_opaque_agg(a, map_idx),
                OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
            }
        }
    }

    fn map_opaque_agg(agg: &mut AggSpec, map_idx: &impl Fn(usize) -> usize) {
        match &mut agg.func {
            AggFunc::CountStar => {}
            AggFunc::Count { expr, .. }
            | AggFunc::Sum(expr)
            | AggFunc::SumDistinct(expr)
            | AggFunc::Min(expr)
            | AggFunc::Max(expr)
            | AggFunc::Avg(expr)
            | AggFunc::AvgDistinct(expr) => map_opaque_scalar(expr, map_idx),
            AggFunc::BoolAnd(expr)
            | AggFunc::BoolOr(expr)
            | AggFunc::BitAnd(expr)
            | AggFunc::BitOr(expr)
            | AggFunc::BitXor(expr) => map_opaque_scalar(expr, map_idx),
            AggFunc::StringAgg {
                expr,
                delimiter,
                order_by,
                ..
            } => {
                map_opaque_scalar(expr, map_idx);
                map_opaque_scalar(delimiter, map_idx);
                map_opaque_order_terms(order_by, map_idx);
            }
            AggFunc::ArrayAgg {
                expr,
                order_by,
                default_elems,
                ..
            } => {
                map_opaque_scalar(expr, map_idx);
                map_opaque_order_terms(order_by, map_idx);
                if let Some(elems) = default_elems {
                    for p in elems {
                        map_opaque_param(p, map_idx);
                    }
                }
            }
            AggFunc::JSONBAgg { expr, order_by, .. } => {
                map_opaque_scalar(expr, map_idx);
                map_opaque_order_terms(order_by, map_idx);
            }
        }
        if let Some(p) = &mut agg.default_val {
            map_opaque_param(p, map_idx);
        }
        if let Some(flt) = &mut agg.filter {
            map_opaque_node(flt, map_idx);
        }
    }

    fn map_opaque_node(node: &mut FilterNode, map_idx: &impl Fn(usize) -> usize) {
        match node {
            FilterNode::Atom { lookup, .. } => match lookup {
                Lookup::Exact(p)
                | Lookup::Gt(p)
                | Lookup::Gte(p)
                | Lookup::Lt(p)
                | Lookup::Lte(p) => map_opaque_param(p, map_idx),
                Lookup::InList(vals) => {
                    for p in vals {
                        map_opaque_param(p, map_idx);
                    }
                }
                Lookup::Range(lo, hi) => {
                    map_opaque_param(lo, map_idx);
                    map_opaque_param(hi, map_idx);
                }
                _ => {}
            },
            FilterNode::ExprCmp { lhs, rhs, .. } => {
                map_opaque_scalar(lhs, map_idx);
                if let Some(r) = rhs {
                    map_opaque_scalar(r, map_idx);
                }
            }
            FilterNode::AggCmp { agg, rhs, .. } => {
                map_opaque_agg(agg, map_idx);
                if let Some(p) = rhs {
                    map_opaque_param(p, map_idx);
                }
            }
            FilterNode::Exists(subq) | FilterNode::InSubquery { subq, .. } => {
                map_opaque_subquery(subq, map_idx);
            }
            FilterNode::CombinatorSubquery { subplan, .. } => {
                subplan.visit_subqueries_mut(&mut |sq| map_opaque_subquery(sq, map_idx));
            }
            FilterNode::ExprInSubquery { lhs, subq, .. } => {
                map_opaque_scalar(lhs, map_idx);
                map_opaque_subquery(subq, map_idx);
            }
            FilterNode::CoverageExt(ext) => {
                visit_coverage_ext_filter_mut(
                    ext,
                    &mut |e| map_opaque_scalar(e, map_idx),
                    &mut |a| map_opaque_agg(a, map_idx),
                    &mut |p| map_opaque_param(p, map_idx),
                );
            }
            FilterNode::Xor(nodes) => {
                for node in nodes {
                    map_opaque_node(node, map_idx);
                }
            }
            FilterNode::And(l, r) | FilterNode::Or(l, r) => {
                map_opaque_node(l, map_idx);
                map_opaque_node(r, map_idx);
            }
            FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
                map_opaque_node(inner, map_idx)
            }
            FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => {}
        }
    }

    pub(crate) fn rebase_opaque_subquery(subq: &mut SubqueryPlan, offset: usize) {
        if offset > 0 {
            map_opaque_subquery(subq, &|i| i + offset);
        }
    }

    pub(crate) fn rebase_opaque_combinator(
        subplan: &mut CombinatorPlan,
        offset: usize,
    ) {
        if offset > 0 {
            subplan.visit_subqueries_mut(&mut |sq| map_opaque_subquery(sq, &|i| i + offset));
        }
    }

    pub(crate) fn clear_combinator_ordering_recursive(plan: &mut CombinatorPlan) {
        if plan.slice.is_sliced() {
            return;
        }
        plan.order_by.clear();
        plan.reversed = false;
        plan.clear_branch_ordering();
    }

    fn rebase_opaque_scalar(expr: &mut ScalarExpr, offset: usize) {
        if offset > 0 {
            map_opaque_scalar(expr, &|i| i + offset);
        }
    }

    fn rebase_opaque_agg(agg: &mut AggSpec, offset: usize) {
        if offset > 0 {
            map_opaque_agg(agg, &|i| i + offset);
        }
    }

    fn rebase_opaque_node(node: &mut FilterNode, offset: usize) {
        if offset > 0 {
            map_opaque_node(node, &|i| i + offset);
        }
    }

    fn remap_opaque_scalar(expr: &mut ScalarExpr, map: &[usize]) {
        if !map.is_empty() {
            map_opaque_scalar(expr, &|i| map[i]);
        }
    }

    fn remap_opaque_agg(agg: &mut AggSpec, map: &[usize]) {
        if !map.is_empty() {
            map_opaque_agg(agg, &|i| map[i]);
        }
    }

    fn parse_cmp_op(op: &str) -> PyResult<ExprCmpOp> {
        match op {
            "exact" => Ok(ExprCmpOp::Eq),
            "gt" => Ok(ExprCmpOp::Gt),
            "gte" => Ok(ExprCmpOp::Gte),
            "lt" => Ok(ExprCmpOp::Lt),
            "lte" => Ok(ExprCmpOp::Lte),
            "isnull_true" => Ok(ExprCmpOp::IsNull(true)),
            "isnull_false" => Ok(ExprCmpOp::IsNull(false)),
            other => Err(PyValueError::new_err(format!("unsupported cmp op: {other}"))),
        }
    }

    #[pyclass(frozen, skip_from_py_object)]
    #[derive(Clone)]
    pub struct NativeSchema {
        inner: Arc<TableSchema>,
        group_by_pk: bool,
        sqlite_pk_sql: OnceLock<String>,
    }

    impl NativeSchema {
        pub(crate) fn sqlite_pk_sql(&self, table: &str, pk_col: &str) -> Option<&str> {
            let schema = &self.inner;
            if schema.table != table || schema.pk_column != pk_col || schema.default_columns.is_empty()
            {
                return None;
            }
            Some(self.sqlite_pk_sql.get_or_init(|| {
                let columns: Vec<_> = schema.default_columns.iter().map(String::as_str).collect();
                crate::plan_exec::build_get_pk_sql(
                    table,
                    pk_col,
                    &columns,
                    crate::wire_exec::WireDialect::Sqlite,
                    false,
                )
            }))
        }
    }

    #[pymethods]
    impl NativeSchema {
        #[new]
        #[pyo3(signature = (table, columns, default_ordering, pk_column, *, group_by_pk=false, default_nulls=None, fixed_ordering=None))]
        fn new(
            table: String,
            columns: Vec<(String, bool)>,
            default_ordering: Vec<(Option<String>, String, bool)>,
            pk_column: String,
            group_by_pk: bool,
            default_nulls: Option<HashMap<usize, Option<bool>>>,
            fixed_ordering: Option<HashSet<usize>>,
        ) -> Self {
            let mut nullable_by_col = HashMap::with_capacity(columns.len());
            let mut default_columns = Vec::with_capacity(columns.len());
            for (col, nullable) in columns {
                nullable_by_col.insert(col.clone(), nullable);
                default_columns.push(col);
            }
            let ordering = default_ordering
                .into_iter()
                .enumerate()
                .map(|(i, (join_key, col, descending))| OrderTerm {
                    target: if fixed_ordering.as_ref().is_some_and(|set| set.contains(&i)) {
                        OrderTarget::FixedCol(ColRef { join_key, col })
                    } else {
                        OrderTarget::Col(ColRef { join_key, col })
                    },
                    descending,
                    nulls_first: default_nulls
                        .as_ref()
                        .and_then(|map| map.get(&i))
                        .copied()
                        .flatten(),
                })
                .collect();
            Self {
                group_by_pk,
                sqlite_pk_sql: OnceLock::new(),
                inner: Arc::new(TableSchema {
                    table,
                    nullable_by_col,
                    default_columns,
                    default_ordering: ordering,
                    pk_column,
                }),
            }
        }
    }

    fn can_group_ordering(expr: &ScalarExpr) -> bool {
        if crate::compiler::is_random_projection(expr) {
            return true;
        }
        if !crate::compiler::groupable_projection(expr)
            || expr.contains_subquery()
            || crate::windows::scalar_window_flags(expr).0
            || crate::coverage_ext::function_flags_in_scalar(expr)
                & crate::coverage_ext::FUNCTION_RAW_SQL
                != 0
        {
            return false;
        }
        let mut columns = Vec::new();
        expr.collect_ungrouped_col_refs(&mut columns);
        !columns.is_empty()
    }

    #[pyclass]
    pub struct NativeExpr {
        expr: ScalarExpr,
        opaque_values: Vec<Py<PyAny>>,
    }

    impl NativeExpr {
        pub(crate) fn from_parts(expr: ScalarExpr, opaque_values: Vec<Py<PyAny>>) -> Self {
            Self {
                expr,
                opaque_values,
            }
        }

        fn clone_with_py(&self, py: Python<'_>) -> Self {
            Self {
                expr: self.expr.clone(),
                opaque_values: self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
            }
        }
    }

    #[pymethods]
    impl NativeExpr {
        #[staticmethod]
        #[pyo3(signature = (col, join_key=None))]
        fn col(col: String, join_key: Option<String>) -> Self {
            Self {
                expr: ScalarExpr::Col(ColRef { join_key, col }),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, join_key=None, depth=1))]
        fn outer_col(col: String, join_key: Option<String>, depth: usize) -> Self {
            Self {
                expr: ScalarExpr::OuterCol {
                    col_ref: ColRef { join_key, col },
                    depth: depth.max(1),
                },
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (expr, depth=1))]
        fn outer_expr(py: Python<'_>, expr: &Self, depth: usize) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::OuterExpr {
                    expr: Box::new(cloned.expr),
                    depth: depth.max(1),
                },
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn unaliased(py: Python<'_>, expr: &Self) -> Self {
            let cloned = expr.clone_with_py(py);
            Self::from_parts(
                ScalarExpr::Unaliased(Box::new(cloned.expr)),
                cloned.opaque_values,
            )
        }

        #[staticmethod]
        fn lit(value: &Bound<'_, PyAny>) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let param = py_to_sql_param(value, &mut opaque_values)?;
            Ok(Self {
                expr: ScalarExpr::Lit(param),
                opaque_values,
            })
        }

        #[staticmethod]
        fn bin_op(py: Python<'_>, op: &str, left: &Self, right: &Self) -> PyResult<Self> {
            let arith = match op {
                "+" => ArithOp::Add,
                "-" => ArithOp::Sub,
                "*" => ArithOp::Mul,
                "/" => ArithOp::Div,
                "%%" => ArithOp::Mod,
                "^" => ArithOp::Pow,
                "&" => ArithOp::BitAnd,
                "|" => ArithOp::BitOr,
                "#" => ArithOp::BitXor,
                "<<" => ArithOp::ShiftLeft,
                ">>" => ArithOp::ShiftRight,
                other => return Err(PyValueError::new_err(format!("unsupported op: {other}"))),
            };
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                expr: ScalarExpr::BinOp {
                    op: arith,
                    left: Box::new(l.expr),
                    right: Box::new(r.expr),
                },
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        fn coalesce(py: Python<'_>, args: Vec<PyRef<'_, Self>>) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed = Vec::with_capacity(args.len());
            for a in args {
                let mut cloned = a.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed.push(cloned.expr);
            }
            Self {
                expr: ScalarExpr::Coalesce(parsed),
                opaque_values,
            }
        }

        #[staticmethod]
        fn func(py: Python<'_>, name: &str, arg: &Self) -> PyResult<Self> {
            let sf = match name {
                "lower" => ScalarFunc::Lower,
                "upper" => ScalarFunc::Upper,
                "length" => ScalarFunc::Length,
                "sqlite_cast_real" => ScalarFunc::SqliteCastReal,
                other => return Err(PyValueError::new_err(format!("unsupported func: {other}"))),
            };
            let cloned = arg.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::UnaryFunc {
                    func: sf,
                    arg: Box::new(cloned.expr),
                },
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn null_if(py: Python<'_>, a: &Self, b: &Self) -> Self {
            let mut a_c = a.clone_with_py(py);
            let mut b_c = b.clone_with_py(py);
            let offset = a_c.opaque_values.len();
            rebase_opaque_scalar(&mut b_c.expr, offset);
            a_c.opaque_values.extend(b_c.opaque_values);
            Self {
                expr: ScalarExpr::NullIf {
                    a: Box::new(a_c.expr),
                    b: Box::new(b_c.expr),
                },
                opaque_values: a_c.opaque_values,
            }
        }

        #[staticmethod]
        fn concat(py: Python<'_>, args: Vec<PyRef<'_, Self>>) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed = Vec::with_capacity(args.len());
            for a in args {
                let mut cloned = a.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed.push(cloned.expr);
            }
            Self {
                expr: ScalarExpr::Concat(parsed),
                opaque_values,
            }
        }

        #[staticmethod]
        fn case_when(
            py: Python<'_>,
            branches: Vec<(PyRef<'_, NativeFilter>, PyRef<'_, Self>)>,
            default_expr: &Self,
        ) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed_branches = Vec::with_capacity(branches.len());
            for (cond, res) in branches {
                let mut c = cond.clone_with_py(py);
                let off1 = opaque_values.len();
                rebase_opaque_node(&mut c.node, off1);
                opaque_values.extend(c.opaque_values);

                let mut r = res.clone_with_py(py);
                let off2 = opaque_values.len();
                rebase_opaque_scalar(&mut r.expr, off2);
                opaque_values.extend(r.opaque_values);

                parsed_branches.push((c.node, r.expr));
            }
            let mut d = default_expr.clone_with_py(py);
            let off_d = opaque_values.len();
            rebase_opaque_scalar(&mut d.expr, off_d);
            opaque_values.extend(d.opaque_values);
            Self {
                expr: ScalarExpr::Case {
                    branches: parsed_branches,
                    default: Box::new(d.expr),
                },
                opaque_values,
            }
        }

        #[staticmethod]
        fn subquery(py: Python<'_>, plan: &NativeQueryPlan) -> Self {
            let (subq, opaque_values) = plan.to_subquery_plan(py);
            Self {
                expr: ScalarExpr::Subquery(Box::new(subq)),
                opaque_values,
            }
        }

        #[staticmethod]
        fn exists(py: Python<'_>, plan: &NativeQueryPlan) -> Self {
            let (subq, opaque_values) = plan.to_exists_subquery_plan(py);
            Self {
                expr: ScalarExpr::Exists(Box::new(subq)),
                opaque_values,
            }
        }

        #[staticmethod]
        fn cast_numeric(py: Python<'_>, inner: &Self) -> Self {
            let cloned = inner.clone_with_py(py);
            Self {
                expr: ScalarExpr::CastNumeric(Box::new(cloned.expr)),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn json_object(py: Python<'_>, pairs: Vec<(String, PyRef<'_, Self>)>) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed = Vec::with_capacity(pairs.len());
            for (key, val) in pairs {
                let mut cloned = val.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed.push((key, cloned.expr));
            }
            Self {
                expr: ScalarExpr::JsonObject(parsed),
                opaque_values,
            }
        }

        fn has_json_object(&self) -> bool {
            self.expr.contains_json_object()
        }

        fn fold_empty_aggregates(
            &self,
            py: Python<'_>,
            postgres: bool,
        ) -> (bool, bool, Option<Self>) {
            use crate::ir::AggregateState;

            let dialect = if postgres {
                Dialect::Postgres
            } else {
                Dialect::Sqlite
            };
            let mut expr = self.expr.clone();
            let state = expr.fold_empty_aggregates(dialect);
            let changed = (expr != self.expr).then(|| {
                Self::from_parts(
                    expr,
                    self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
                )
            });
            (
                state == AggregateState::Active,
                state == AggregateState::EmptyResult,
                changed,
            )
        }

        fn can_group_ordering(&self) -> bool {
            can_group_ordering(&self.expr)
        }

        #[staticmethod]
        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (func_kind, arg=None, offset=1, default_expr=None, agg=None, partition_by=vec![], order_by=vec![], frame_kind=None, frame_start=None, frame_end=None, frame_exclusion=None))]
        fn window(
            py: Python<'_>,
            func_kind: &str,
            arg: Option<&Self>,
            offset: i64,
            default_expr: Option<&Self>,
            agg: Option<&NativeAgg>,
            partition_by: Vec<PyRef<'_, Self>>,
            order_by: Vec<(PyRef<'_, Self>, bool, Option<bool>)>,
            frame_kind: Option<&str>,
            frame_start: Option<i64>,
            frame_end: Option<i64>,
            frame_exclusion: Option<&str>,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let func = match func_kind {
                "row_number" => WindowFunc::RowNumber,
                "rank" => WindowFunc::Rank,
                "dense_rank" => WindowFunc::DenseRank,
                "lag" | "lead" => {
                    let a = arg.ok_or_else(|| PyValueError::new_err("lag/lead requires arg"))?;
                    let mut a_c = a.clone_with_py(py);
                    let off_a = opaque_values.len();
                    rebase_opaque_scalar(&mut a_c.expr, off_a);
                    opaque_values.extend(a_c.opaque_values);
                    let def_box = match default_expr {
                        Some(d) => {
                            let mut d_c = d.clone_with_py(py);
                            let off_d = opaque_values.len();
                            rebase_opaque_scalar(&mut d_c.expr, off_d);
                            opaque_values.extend(d_c.opaque_values);
                            Some(Box::new(d_c.expr))
                        }
                        None => None,
                    };
                    if func_kind == "lag" {
                        WindowFunc::Lag {
                            expr: Box::new(a_c.expr),
                            offset,
                            default: def_box,
                        }
                    } else {
                        WindowFunc::Lead {
                            expr: Box::new(a_c.expr),
                            offset,
                            default: def_box,
                        }
                    }
                }
                "first_value" | "last_value" => {
                    let a = arg
                        .ok_or_else(|| PyValueError::new_err("first_value/last_value requires arg"))?;
                    let mut a_c = a.clone_with_py(py);
                    let off_a = opaque_values.len();
                    rebase_opaque_scalar(&mut a_c.expr, off_a);
                    opaque_values.extend(a_c.opaque_values);
                    if func_kind == "first_value" {
                        WindowFunc::FirstValue(Box::new(a_c.expr))
                    } else {
                        WindowFunc::LastValue(Box::new(a_c.expr))
                    }
                }
                "agg" => {
                    let ag = agg.ok_or_else(|| PyValueError::new_err("window agg requires agg"))?;
                    let mut ag_c = ag.clone_with_py(py);
                    let off_ag = opaque_values.len();
                    rebase_opaque_agg(&mut ag_c.spec, off_ag);
                    opaque_values.extend(ag_c.opaque_values);
                    WindowFunc::Agg(ag_c.spec)
                }
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unsupported window func: {other}"
                    )))
                }
            };

            let mut part_exprs = Vec::with_capacity(partition_by.len());
            for p in partition_by {
                let mut p_c = p.clone_with_py(py);
                let off = opaque_values.len();
                rebase_opaque_scalar(&mut p_c.expr, off);
                opaque_values.extend(p_c.opaque_values);
                part_exprs.push(p_c.expr);
            }

            let mut order_terms = Vec::with_capacity(order_by.len());
            for (o_expr, desc, nulls_first) in order_by {
                let mut o_c = o_expr.clone_with_py(py);
                let off = opaque_values.len();
                rebase_opaque_scalar(&mut o_c.expr, off);
                opaque_values.extend(o_c.opaque_values);
                order_terms.push(WindowOrderTerm {
                    expr: o_c.expr,
                    descending: desc,
                    nulls_first,
                });
            }

            let frame = match frame_kind {
                None => None,
                Some(fk) => {
                    let kind = match fk {
                        "rows" => WindowFrameKind::Rows,
                        "range" => WindowFrameKind::Range,
                        other => {
                            return Err(PyValueError::new_err(format!(
                                "unsupported frame kind: {other}"
                            )))
                        }
                    };
                    let exclusion = match frame_exclusion {
                        None => None,
                        Some("CURRENT ROW") => Some(WindowFrameExclusion::CurrentRow),
                        Some("GROUP") => Some(WindowFrameExclusion::Group),
                        Some("TIES") => Some(WindowFrameExclusion::Ties),
                        Some("NO OTHERS") => Some(WindowFrameExclusion::NoOthers),
                        Some(other) => {
                            return Err(PyValueError::new_err(format!(
                                "unsupported frame exclusion: {other}"
                            )))
                        }
                    };
                    Some(WindowFrameSpec {
                        kind,
                        start: frame_start,
                        end: frame_end,
                        exclusion,
                    })
                }
            };

            Ok(Self {
                expr: ScalarExpr::Window(Box::new(WindowSpec {
                    func,
                    partition_by: part_exprs,
                    order_by: order_terms,
                    frame,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn cast(py: Python<'_>, expr: &Self, sqlite_type: String, pg_type: String) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(cloned.expr),
                    sqlite_type,
                    pg_type,
                })),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn greatest(py: Python<'_>, args: Vec<PyRef<'_, Self>>) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed = Vec::with_capacity(args.len());
            for a in args {
                let mut cloned = a.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed.push(cloned.expr);
            }
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Greatest(parsed))),
                opaque_values,
            }
        }

        #[staticmethod]
        fn least(py: Python<'_>, args: Vec<PyRef<'_, Self>>) -> Self {
            let mut opaque_values = Vec::new();
            let mut parsed = Vec::with_capacity(args.len());
            for a in args {
                let mut cloned = a.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed.push(cloned.expr);
            }
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Least(parsed))),
                opaque_values,
            }
        }

        #[staticmethod]
        fn ext_unary(py: Python<'_>, name: &str, arg: &Self) -> PyResult<Self> {
            let cloned = arg.clone_with_py(py);
            let ext = match name {
                "abs" => ExtFuncExpr::Abs(Box::new(cloned.expr)),
                "trim" => ExtFuncExpr::Trim(Box::new(cloned.expr)),
                "ltrim" => ExtFuncExpr::LTrim(Box::new(cloned.expr)),
                "rtrim" => ExtFuncExpr::RTrim(Box::new(cloned.expr)),
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unsupported ext_unary func: {other}"
                    )))
                }
            };
            Ok(Self {
                expr: ScalarExpr::ExtFunc(Box::new(ext)),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn left_right(py: Python<'_>, is_right: bool, expr: &Self, length: &Self) -> Self {
            let mut e_c = expr.clone_with_py(py);
            let mut l_c = length.clone_with_py(py);
            let offset = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut l_c.expr, offset);
            e_c.opaque_values.extend(l_c.opaque_values);
            let ext = if is_right {
                ExtFuncExpr::Right {
                    expr: Box::new(e_c.expr),
                    length: Box::new(l_c.expr),
                }
            } else {
                ExtFuncExpr::Left {
                    expr: Box::new(e_c.expr),
                    length: Box::new(l_c.expr),
                }
            };
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ext)),
                opaque_values: e_c.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (expr, pos, length=None))]
        fn substr(py: Python<'_>, expr: &Self, pos: &Self, length: Option<&Self>) -> Self {
            let mut e_c = expr.clone_with_py(py);
            let mut p_c = pos.clone_with_py(py);
            let off1 = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut p_c.expr, off1);
            e_c.opaque_values.extend(p_c.opaque_values);
            let len_box = length.map(|l| {
                let mut l_c = l.clone_with_py(py);
                let off2 = e_c.opaque_values.len();
                rebase_opaque_scalar(&mut l_c.expr, off2);
                e_c.opaque_values.extend(l_c.opaque_values);
                Box::new(l_c.expr)
            });
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Substr {
                    expr: Box::new(e_c.expr),
                    pos: Box::new(p_c.expr),
                    length: len_box,
                })),
                opaque_values: e_c.opaque_values,
            }
        }

        #[staticmethod]
        fn replace(py: Python<'_>, expr: &Self, text: &Self, replacement: &Self) -> Self {
            let mut e_c = expr.clone_with_py(py);
            let mut t_c = text.clone_with_py(py);
            let off1 = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut t_c.expr, off1);
            e_c.opaque_values.extend(t_c.opaque_values);
            let mut r_c = replacement.clone_with_py(py);
            let off2 = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut r_c.expr, off2);
            e_c.opaque_values.extend(r_c.opaque_values);
            Self {
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Replace {
                    expr: Box::new(e_c.expr),
                    text: Box::new(t_c.expr),
                    replacement: Box::new(r_c.expr),
                })),
                opaque_values: e_c.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (part, source_kind, expr, use_utc_tz=false, tz_params=None))]
        fn date_extract(
            py: Python<'_>,
            part: &str,
            source_kind: &str,
            expr: &Self,
            use_utc_tz: bool,
            tz_params: Option<(Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let p = DatePart::from_name(part)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported date part: {part}")))?;
            let sk = DateSourceKind::from_name(source_kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported date source kind: {source_kind}"))
            })?;
            let mut cloned = expr.clone_with_py(py);
            let tz = match tz_params {
                Some((sq_tz, sq_conn, pg_tz)) => TzSpec::Dynamic {
                    sqlite_tz: py_to_sql_param(&sq_tz, &mut cloned.opaque_values)?,
                    sqlite_conn_tz: py_to_sql_param(&sq_conn, &mut cloned.opaque_values)?,
                    pg_tz: py_to_sql_param(&pg_tz, &mut cloned.opaque_values)?,
                },
                None => TzSpec::from_use_utc(use_utc_tz),
            };
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: p,
                    source_kind: sk,
                    expr: Box::new(cloned.expr),
                    tz,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (expr, use_utc_tz=false, tz_params=None))]
        fn trunc_date(
            py: Python<'_>,
            expr: &Self,
            use_utc_tz: bool,
            tz_params: Option<(Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut cloned = expr.clone_with_py(py);
            let tz = match tz_params {
                Some((sq_tz, sq_conn, pg_tz)) => TzSpec::Dynamic {
                    sqlite_tz: py_to_sql_param(&sq_tz, &mut cloned.opaque_values)?,
                    sqlite_conn_tz: py_to_sql_param(&sq_conn, &mut cloned.opaque_values)?,
                    pg_tz: py_to_sql_param(&pg_tz, &mut cloned.opaque_values)?,
                },
                None => TzSpec::from_use_utc(use_utc_tz),
            };
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TruncDate {
                    expr: Box::new(cloned.expr),
                    tz,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (expr, use_utc_tz=false, tz_params=None))]
        fn trunc_time(
            py: Python<'_>,
            expr: &Self,
            use_utc_tz: bool,
            tz_params: Option<(Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut cloned = expr.clone_with_py(py);
            let tz = match tz_params {
                Some((sq_tz, sq_conn, pg_tz)) => TzSpec::Dynamic {
                    sqlite_tz: py_to_sql_param(&sq_tz, &mut cloned.opaque_values)?,
                    sqlite_conn_tz: py_to_sql_param(&sq_conn, &mut cloned.opaque_values)?,
                    pg_tz: py_to_sql_param(&pg_tz, &mut cloned.opaque_values)?,
                },
                None => TzSpec::from_use_utc(use_utc_tz),
            };
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TruncTime {
                    expr: Box::new(cloned.expr),
                    tz,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (kind, source_kind, output_kind, expr, use_utc_tz=false, tz_params=None))]
        fn date_trunc(
            py: Python<'_>,
            kind: &str,
            source_kind: &str,
            output_kind: &str,
            expr: &Self,
            use_utc_tz: bool,
            tz_params: Option<(Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let k = DateTruncKind::from_name(kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported date trunc kind: {kind}"))
            })?;
            let sk = DateSourceKind::from_name(source_kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported date source kind: {source_kind}"))
            })?;
            let ok = DateSourceKind::from_name(output_kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported date output kind: {output_kind}"))
            })?;
            let mut cloned = expr.clone_with_py(py);
            let tz = match tz_params {
                Some((sq_tz, sq_conn, pg_tz)) => TzSpec::Dynamic {
                    sqlite_tz: py_to_sql_param(&sq_tz, &mut cloned.opaque_values)?,
                    sqlite_conn_tz: py_to_sql_param(&sq_conn, &mut cloned.opaque_values)?,
                    pg_tz: py_to_sql_param(&pg_tz, &mut cloned.opaque_values)?,
                },
                None => TzSpec::from_use_utc(use_utc_tz),
            };
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateTrunc {
                    kind: k,
                    source_kind: sk,
                    output_kind: ok,
                    expr: Box::new(cloned.expr),
                    tz,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn duration_arith(py: Python<'_>, op: &str, left: &Self, right: &Self) -> PyResult<Self> {
            let arith = match op {
                "+" => ArithOp::Add,
                "-" => ArithOp::Sub,
                "*" => ArithOp::Mul,
                "/" => ArithOp::Div,
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unsupported duration arith op: {other}"
                    )))
                }
            };
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DurationArith {
                    op: arith,
                    left: Box::new(l.expr),
                    right: Box::new(r.expr),
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        fn temporal_sub(py: Python<'_>, kind: &str, left: &Self, right: &Self) -> PyResult<Self> {
            let dk = DateSourceKind::from_name(kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported temporal sub kind: {kind}"))
            })?;
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TemporalSub {
                    kind: dk,
                    left: Box::new(l.expr),
                    right: Box::new(r.expr),
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        fn now() -> Self {
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Now)),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        fn uuid4() -> Self {
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Uuid4 { pg_legacy: false })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (shift=None))]
        fn uuid7(py: Python<'_>, shift: Option<&Self>) -> Self {
            match shift {
                Some(s) => {
                    let s_c = s.clone_with_py(py);
                    Self {
                        expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Uuid7(Some(
                            Box::new(s_c.expr),
                        )))),
                        opaque_values: s_c.opaque_values,
                    }
                }
                None => Self {
                    expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Uuid7(None))),
                    opaque_values: Vec::new(),
                },
            }
        }

        fn uuid_feature_flags(&self) -> (bool, bool, bool) {
            crate::coverage_ext::uuid_flags(self.function_flags())
        }

        fn has_sqlite_compile_error(&self) -> bool {
            find_sqlite_compile_error_in_scalar(&self.expr).is_some()
        }

        fn function_flags(&self) -> u8 {
            crate::coverage_ext::function_flags_in_scalar(&self.expr)
        }

        fn with_pg_legacy_uuid4(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            crate::coverage_ext::rewrite_uuid4_pg_legacy_in_scalar(&mut next.expr);
            next
        }

        #[staticmethod]
        fn repeat(py: Python<'_>, expr: &Self, number: &Self) -> Self {
            let mut e_c = expr.clone_with_py(py);
            let mut n_c = number.clone_with_py(py);
            let offset = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut n_c.expr, offset);
            e_c.opaque_values.extend(n_c.opaque_values);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Repeat {
                    expr: Box::new(e_c.expr),
                    number: Box::new(n_c.expr),
                })),
                opaque_values: e_c.opaque_values,
            }
        }

        #[staticmethod]
        fn reverse(py: Python<'_>, expr: &Self) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Reverse(Box::new(
                    cloned.expr,
                )))),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn str_index(py: Python<'_>, expr: &Self, substr: &Self) -> Self {
            let mut e_c = expr.clone_with_py(py);
            let mut s_c = substr.clone_with_py(py);
            let offset = e_c.opaque_values.len();
            rebase_opaque_scalar(&mut s_c.expr, offset);
            e_c.opaque_values.extend(s_c.opaque_values);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::StrIndex {
                    expr: Box::new(e_c.expr),
                    substr: Box::new(s_c.expr),
                })),
                opaque_values: e_c.opaque_values,
            }
        }

        #[staticmethod]
        fn chr_func(py: Python<'_>, expr: &Self) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Chr(Box::new(
                    cloned.expr,
                )))),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (left, right, left_is_float=false, right_is_float=false))]
        fn math_mod(
            py: Python<'_>,
            left: &Self,
            right: &Self,
            left_is_float: bool,
            right_is_float: bool,
        ) -> Self {
            let mut l_c = left.clone_with_py(py);
            let mut r_c = right.clone_with_py(py);
            let offset = l_c.opaque_values.len();
            rebase_opaque_scalar(&mut r_c.expr, offset);
            l_c.opaque_values.extend(r_c.opaque_values);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Mod {
                    left: Box::new(l_c.expr),
                    right: Box::new(r_c.expr),
                    left_is_float,
                    right_is_float,
                })),
                opaque_values: l_c.opaque_values,
            }
        }

        #[staticmethod]
        fn math_power(py: Python<'_>, left: &Self, right: &Self) -> Self {
            let mut l_c = left.clone_with_py(py);
            let mut r_c = right.clone_with_py(py);
            let offset = l_c.opaque_values.len();
            rebase_opaque_scalar(&mut r_c.expr, offset);
            l_c.opaque_values.extend(r_c.opaque_values);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Power {
                    left: Box::new(l_c.expr),
                    right: Box::new(r_c.expr),
                })),
                opaque_values: l_c.opaque_values,
            }
        }

        #[staticmethod]
        fn pg_type_cast(py: Python<'_>, expr: &Self, pg_type: &str) -> PyResult<Self> {
            let parsed_type = PgLiteralType::from_name(pg_type).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported pg_type_cast type: {pg_type}"))
            })?;
            let cloned = expr.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
                    expr: Box::new(cloned.expr),
                    pg_type: parsed_type,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn bool_filter(py: Python<'_>, flt: &NativeFilter) -> Self {
            let cloned = flt.clone_with_py(py);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::BoolFilter(Box::new(
                    cloned.node,
                )))),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn array_len(py: Python<'_>, expr: &Self) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::ArrayLen(Box::new(
                    cloned.expr,
                )))),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (kind, args, pg_float_mask=0, sqlite_neg_round=false))]
        fn math_func(
            py: Python<'_>,
            kind: &str,
            args: Vec<PyRef<'_, Self>>,
            pg_float_mask: u8,
            sqlite_neg_round: bool,
        ) -> PyResult<Self> {
            let parsed_kind = MathFuncKind::from_name(kind)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported math func: {kind}")))?;
            if args.len() != parsed_kind.expected_arity() {
                return Err(PyValueError::new_err(format!(
                    "math func {kind} expects {} args, got {}",
                    parsed_kind.expected_arity(),
                    args.len()
                )));
            }
            let mut opaque_values = Vec::new();
            let mut parsed_args = Vec::with_capacity(args.len());
            for arg in args {
                let mut cloned = arg.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed_args.push(cloned.expr);
            }
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::MathFunc {
                    kind: parsed_kind,
                    args: parsed_args,
                    pg_float_mask,
                    sqlite_neg_round,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn text_func(py: Python<'_>, kind: &str, args: Vec<PyRef<'_, Self>>) -> PyResult<Self> {
            let parsed_kind = TextFuncKind::from_name(kind)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported text func: {kind}")))?;
            if args.len() != parsed_kind.expected_arity() {
                return Err(PyValueError::new_err(format!(
                    "text func {kind} expects {} args, got {}",
                    parsed_kind.expected_arity(),
                    args.len()
                )));
            }
            let mut opaque_values = Vec::new();
            let mut parsed_args = Vec::with_capacity(args.len());
            for arg in args {
                let mut cloned = arg.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed_args.push(cloned.expr);
            }
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TextFunc {
                    kind: parsed_kind,
                    args: parsed_args,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn collate(py: Python<'_>, expr: &Self, collation: String) -> PyResult<Self> {
            if !is_valid_collation_name(&collation) {
                return Err(PyValueError::new_err(format!(
                    "Invalid collation name: {collation:?}."
                )));
            }
            let cloned = expr.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Collate {
                    expr: Box::new(cloned.expr),
                    collation,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn generic_func(
            py: Python<'_>,
            function: String,
            args: Vec<PyRef<'_, Self>>,
        ) -> PyResult<Self> {
            if !is_valid_sql_func_name(&function) {
                return Err(PyValueError::new_err(format!(
                    "invalid SQL function identifier: {function:?}"
                )));
            }
            let mut opaque_values = Vec::new();
            let mut parsed_args = Vec::with_capacity(args.len());
            for arg in args {
                let mut cloned = arg.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed_args.push(cloned.expr);
            }
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
                    function,
                    args: parsed_args,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (items, config=None, weight=None))]
        fn pg_search_vector(
            py: Python<'_>,
            items: Vec<(PyRef<'_, Self>, bool)>,
            config: Option<&Self>,
            weight: Option<&Self>,
        ) -> PyResult<Self> {
            if items.is_empty() {
                return Err(PyValueError::new_err("pg_search_vector requires at least one item"));
            }
            let mut opaque_values = Vec::new();
            let mut parsed_items = Vec::with_capacity(items.len());
            for (expr, cast_text) in items {
                let mut cloned = expr.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                parsed_items.push((cloned.expr, cast_text));
            }
            let cfg_box = config.map(|c| {
                let mut cloned = c.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                Box::new(cloned.expr)
            });
            let wt_box = weight.map(|w| {
                let mut cloned = w.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                Box::new(cloned.expr)
            });
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgSearchVector {
                    items: parsed_items,
                    config: cfg_box,
                    weight: wt_box,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn pg_search_vector_concat(py: Python<'_>, left: &Self, right: &Self) -> Self {
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgSearchVectorConcat {
                    left: Box::new(l.expr),
                    right: Box::new(r.expr),
                })),
                opaque_values: l.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (value, search_type="plain", config=None, invert=false))]
        fn pg_search_query(
            py: Python<'_>,
            value: &Self,
            search_type: &str,
            config: Option<&Self>,
            invert: bool,
        ) -> PyResult<Self> {
            let kind = PgSearchQueryKind::from_name(search_type).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported search_type: {search_type}"))
            })?;
            let mut opaque_values = Vec::new();
            let cfg_box = config.map(|c| {
                let mut cloned = c.clone_with_py(py);
                let offset = opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, offset);
                opaque_values.extend(cloned.opaque_values);
                Box::new(cloned.expr)
            });
            let mut v = value.clone_with_py(py);
            let offset = opaque_values.len();
            rebase_opaque_scalar(&mut v.expr, offset);
            opaque_values.extend(v.opaque_values);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgSearchQuery {
                    value: Box::new(v.expr),
                    config: cfg_box,
                    kind,
                    invert,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn pg_search_query_combine(
            py: Python<'_>,
            left: &Self,
            op: &str,
            right: &Self,
        ) -> PyResult<Self> {
            let parsed_op = PgSearchCombineOp::from_name(op).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported search query op: {op}"))
            })?;
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgSearchQueryCombine {
                    left: Box::new(l.expr),
                    op: parsed_op,
                    right: Box::new(r.expr),
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (vector, query, weights=None, normalization=None, cover_density=false))]
        fn pg_search_rank(
            py: Python<'_>,
            vector: &Self,
            query: &Self,
            weights: Option<Vec<f64>>,
            normalization: Option<&Self>,
            cover_density: bool,
        ) -> PyResult<Self> {
            if let Some(ws) = &weights
                && (ws.len() != 4 || ws.iter().any(|w| !w.is_finite()))
            {
                return Err(PyValueError::new_err("weights must be 4 finite floats"));
            }
            let mut v = vector.clone_with_py(py);
            let mut q = query.clone_with_py(py);
            let off_q = v.opaque_values.len();
            rebase_opaque_scalar(&mut q.expr, off_q);
            v.opaque_values.extend(q.opaque_values);
            let norm_box = normalization.map(|n| {
                let mut cloned = n.clone_with_py(py);
                let off_n = v.opaque_values.len();
                rebase_opaque_scalar(&mut cloned.expr, off_n);
                v.opaque_values.extend(cloned.opaque_values);
                Box::new(cloned.expr)
            });
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgSearchRank {
                    vector: Box::new(v.expr),
                    query: Box::new(q.expr),
                    weights,
                    normalization: norm_box,
                    cover_density,
                })),
                opaque_values: v.opaque_values,
            })
        }

        #[staticmethod]
        fn pg_trigram(py: Python<'_>, kind: &str, left: &Self, right: &Self) -> PyResult<Self> {
            let parsed = PgTrigramKind::from_name(kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported trigram kind: {kind}"))
            })?;
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTrigram {
                    kind: parsed,
                    left: Box::new(l.expr),
                    right: Box::new(r.expr),
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        fn pg_hstore_key(py: Python<'_>, expr: &Self, key: String) -> Self {
            let cloned = expr.clone_with_py(py);
            Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgHStoreKey {
                    expr: Box::new(cloned.expr),
                    key,
                })),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn pg_range_func(py: Python<'_>, kind: &str, expr: &Self) -> PyResult<Self> {
            let parsed = PgRangeFuncKind::from_name(kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported range func: {kind}"))
            })?;
            let cloned = expr.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgRangeFunc {
                    kind: parsed,
                    expr: Box::new(cloned.expr),
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn pg_hstore_func(py: Python<'_>, kind: &str, expr: &Self) -> PyResult<Self> {
            let parsed = PgHStoreFuncKind::from_name(kind).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported hstore func: {kind}"))
            })?;
            let cloned = expr.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgHStoreFunc {
                    kind: parsed,
                    expr: Box::new(cloned.expr),
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        #[staticmethod]
        fn pg_cast_expr(py: Python<'_>, expr: &Self, pg_type: String) -> PyResult<Self> {
            if !is_valid_pg_cast_type(&pg_type) {
                return Err(PyValueError::new_err(format!(
                    "unsupported pg cast type: {pg_type}"
                )));
            }
            let cloned = expr.clone_with_py(py);
            Ok(Self {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgCastExpr {
                    expr: Box::new(cloned.expr),
                    pg_type,
                })),
                opaque_values: cloned.opaque_values,
            })
        }

        fn constant_case_index(&self) -> Option<usize> {
            let ScalarExpr::Case { branches, .. } = &self.expr else {
                return None;
            };
            if branches.is_empty() {
                return None;
            }
            for (index, (condition, _)) in branches.iter().enumerate() {
                let simplified;
                let condition = if condition.needs_simplify() {
                    simplified = condition.clone().simplify_for_aggregate(None);
                    &simplified
                } else {
                    condition
                };
                match condition {
                    FilterNode::AlwaysFalse => continue,
                    FilterNode::AlwaysTrue => return Some(index),
                    _ => return None,
                }
            }
            Some(branches.len())
        }

        fn needs_exact_lookup_validation(&self) -> bool {
            matches!(&self.expr, ScalarExpr::Subquery(plan) if plan.slice.limit() != Some(1))
        }

        fn subquery_columns(&self) -> Option<Vec<String>> {
            self.expr.aggregate_subquery_columns()
        }

        #[staticmethod]
        fn from_agg(py: Python<'_>, agg: &NativeAgg) -> Self {
            let cloned = agg.clone_with_py(py);
            Self {
                expr: ScalarExpr::Agg(Box::new(cloned.spec)),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        fn neg(py: Python<'_>, inner: &Self) -> Self {
            let cloned = inner.clone_with_py(py);
            Self {
                expr: ScalarExpr::Neg(Box::new(cloned.expr)),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, as_text, join_key=None))]
        fn json_extract(
            col: String,
            path: Vec<String>,
            as_text: bool,
            join_key: Option<String>,
        ) -> Self {
            Self {
                expr: ScalarExpr::JsonExtract {
                    col_ref: ColRef { join_key, col },
                    path,
                    as_text,
                },
                opaque_values: Vec::new(),
            }
        }

        fn rename_join_keys(&self, py: Python<'_>, remap: HashMap<String, String>) -> Self {
            let mut next = self.clone_with_py(py);
            if !remap.is_empty() {
                rename_join_keys_in_scalar(&mut next.expr, &remap, 0);
            }
            next
        }
    }

    #[pyclass]
    pub struct NativeAgg {
        spec: AggSpec,
        opaque_values: Vec<Py<PyAny>>,
    }

    impl NativeAgg {
        pub(crate) fn from_parts(spec: AggSpec, opaque_values: Vec<Py<PyAny>>) -> Self {
            Self {
                spec,
                opaque_values,
            }
        }

        fn clone_with_py(&self, py: Python<'_>) -> Self {
            Self {
                spec: self.spec.clone(),
                opaque_values: self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
            }
        }
    }

    #[pymethods]
    impl NativeAgg {
        fn subquery_columns(&self) -> Option<Vec<String>> {
            self.spec.subquery_columns()
        }

        fn has_live_aggregate(&self, postgres: bool) -> bool {
            let dialect = if postgres {
                Dialect::Postgres
            } else {
                Dialect::Sqlite
            };
            !self.spec.has_empty_filter(Some(dialect))
        }

        fn may_raise_empty_result(&self) -> bool {
            [Dialect::Postgres, Dialect::Sqlite]
                .into_iter()
                .any(|dialect| self.spec.raises_empty_result(Some(dialect)))
        }

        #[staticmethod]
        #[pyo3(signature = (alias, func, expr=None, distinct=false, default_val=None, filter=None, delimiter=None, order_by=None, default_pg_cast=None, default_elems=None, *, sqlite_decimal_default_as_real=None))]
        #[allow(clippy::too_many_arguments)]
        fn make(
            py: Python<'_>,
            alias: String,
            func: &str,
            expr: Option<&NativeExpr>,
            distinct: bool,
            default_val: Option<&Bound<'_, PyAny>>,
            filter: Option<&NativeFilter>,
            delimiter: Option<&NativeExpr>,
            order_by: Option<Vec<(PyRef<'_, NativeExpr>, bool, Option<bool>)>>,
            default_pg_cast: Option<String>,
            default_elems: Option<Vec<Bound<'_, PyAny>>>,
            sqlite_decimal_default_as_real: Option<bool>,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let parse_order = |ob: Option<Vec<(PyRef<'_, NativeExpr>, bool, Option<bool>)>>,
                                   opaq: &mut Vec<Py<PyAny>>|
             -> Vec<OrderTerm> {
                let Some(items) = ob else {
                    return Vec::new();
                };
                let mut out = Vec::with_capacity(items.len());
                for (e, descending, nulls_first) in items {
                    let mut cloned = e.clone_with_py(py);
                    let offset = opaq.len();
                    rebase_opaque_scalar(&mut cloned.expr, offset);
                    opaq.extend(cloned.opaque_values);
                    let target = match cloned.expr {
                        ScalarExpr::Col(c) => OrderTarget::Col(c),
                        other => OrderTarget::Expr(other),
                    };
                    out.push(OrderTerm {
                        target,
                        descending,
                        nulls_first,
                    });
                }
                out
            };

            let agg_func = match func {
                "count_star" => AggFunc::CountStar,
                "count" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("count requires expr"))?;
                    let cloned = e.clone_with_py(py);
                    opaque_values.extend(cloned.opaque_values);
                    AggFunc::Count {
                        expr: cloned.expr,
                        distinct,
                    }
                }
                "sum" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("sum requires expr"))?;
                    let cloned = e.clone_with_py(py);
                    opaque_values.extend(cloned.opaque_values);
                    if distinct {
                        AggFunc::SumDistinct(cloned.expr)
                    } else {
                        AggFunc::Sum(cloned.expr)
                    }
                }
                "min" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("min requires expr"))?;
                    let cloned = e.clone_with_py(py);
                    opaque_values.extend(cloned.opaque_values);
                    AggFunc::Min(cloned.expr)
                }
                "max" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("max requires expr"))?;
                    let cloned = e.clone_with_py(py);
                    opaque_values.extend(cloned.opaque_values);
                    AggFunc::Max(cloned.expr)
                }
                "avg" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("avg requires expr"))?;
                    let cloned = e.clone_with_py(py);
                    opaque_values.extend(cloned.opaque_values);
                    if distinct {
                        AggFunc::AvgDistinct(cloned.expr)
                    } else {
                        AggFunc::Avg(cloned.expr)
                    }
                }
                "string_agg" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("string_agg requires expr"))?;
                    let d = delimiter
                        .ok_or_else(|| PyValueError::new_err("string_agg requires delimiter"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    let mut cloned_d = d.clone_with_py(py);
                    let off_d = opaque_values.len();
                    rebase_opaque_scalar(&mut cloned_d.expr, off_d);
                    opaque_values.extend(cloned_d.opaque_values);
                    let parsed_ob = parse_order(order_by, &mut opaque_values);
                    AggFunc::StringAgg {
                        expr: Box::new(cloned_e.expr),
                        delimiter: Box::new(cloned_d.expr),
                        distinct,
                        order_by: parsed_ob,
                    }
                }
                "array_agg" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("array_agg requires expr"))?;
                    if let Some(ref cast_ty) = default_pg_cast
                        && !is_valid_pg_array_type(cast_ty)
                    {
                        return Err(PyValueError::new_err(format!(
                            "unsupported array_agg default cast type: {cast_ty}"
                        )));
                    }
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    let parsed_ob = parse_order(order_by, &mut opaque_values);
                    let parsed_def_elems = match default_elems {
                        Some(items) => {
                            let mut out = Vec::with_capacity(items.len());
                            for item in items {
                                out.push(py_to_sql_param(&item, &mut opaque_values)?);
                            }
                            Some(out)
                        }
                        None => None,
                    };
                    AggFunc::ArrayAgg {
                        expr: Box::new(cloned_e.expr),
                        distinct,
                        order_by: parsed_ob,
                        default_pg_cast,
                        default_elems: parsed_def_elems,
                    }
                }
                "jsonb_agg" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("jsonb_agg requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    let parsed_ob = parse_order(order_by, &mut opaque_values);
                    AggFunc::JSONBAgg {
                        expr: Box::new(cloned_e.expr),
                        distinct,
                        order_by: parsed_ob,
                    }
                }
                "bool_and" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("bool_and requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    AggFunc::BoolAnd(Box::new(cloned_e.expr))
                }
                "bool_or" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("bool_or requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    AggFunc::BoolOr(Box::new(cloned_e.expr))
                }
                "bit_and" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("bit_and requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    AggFunc::BitAnd(Box::new(cloned_e.expr))
                }
                "bit_or" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("bit_or requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    AggFunc::BitOr(Box::new(cloned_e.expr))
                }
                "bit_xor" => {
                    let e = expr.ok_or_else(|| PyValueError::new_err("bit_xor requires expr"))?;
                    let cloned_e = e.clone_with_py(py);
                    opaque_values.extend(cloned_e.opaque_values);
                    AggFunc::BitXor(Box::new(cloned_e.expr))
                }
                other => return Err(PyValueError::new_err(format!("unsupported agg: {other}"))),
            };

            let def_param = match default_val {
                Some(v) => {
                    let p = py_to_sql_param(v, &mut opaque_values)?;
                    Some(match sqlite_decimal_default_as_real {
                        Some(as_real) => p.decimal_default(as_real),
                        None => p,
                    })
                }
                None => None,
            };

            let filter_node = match filter {
                Some(f) => {
                    let mut cloned = f.clone_with_py(py);
                    let offset = opaque_values.len();
                    rebase_opaque_node(&mut cloned.node, offset);
                    opaque_values.extend(cloned.opaque_values);
                    Some(Box::new(cloned.node))
                }
                None => None,
            };

            Ok(Self {
                spec: AggSpec {
                    alias,
                    func: agg_func,
                    default_val: def_param,
                    filter: filter_node,
                },
                opaque_values,
            })
        }

        fn rename_join_keys(&self, py: Python<'_>, remap: HashMap<String, String>) -> Self {
            let mut next = self.clone_with_py(py);
            if !remap.is_empty() {
                rename_join_keys_in_agg(&mut next.spec, &remap, 0);
            }
            next
        }

        fn uuid_feature_flags(&self) -> (bool, bool, bool) {
            crate::coverage_ext::uuid_flags(self.function_flags())
        }

        fn has_sqlite_compile_error(&self) -> bool {
            find_sqlite_compile_error_in_agg(&self.spec).is_some()
        }

        fn function_flags(&self) -> u8 {
            crate::coverage_ext::function_flags_in_agg(&self.spec)
        }

        fn with_pg_legacy_uuid4(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            crate::coverage_ext::rewrite_uuid4_pg_legacy_in_agg(&mut next.spec);
            next
        }
    }

    #[pyclass]
    pub struct NativeFilter {
        node: FilterNode,
        opaque_values: Vec<Py<PyAny>>,
    }

    impl NativeFilter {
        fn clone_with_py(&self, py: Python<'_>) -> Self {
            Self {
                node: self.node.clone(),
                opaque_values: self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
            }
        }
    }

    impl NativeFilter {
        pub(crate) fn from_parts(node: FilterNode, opaque_values: Vec<Py<PyAny>>) -> Self {
            Self {
                node,
                opaque_values,
            }
        }
    }

    #[pymethods]
    impl NativeFilter {
        #[staticmethod]
        fn always_true() -> Self {
            Self {
                node: FilterNode::AlwaysTrue,
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        fn always_false() -> Self {
            Self {
                node: FilterNode::AlwaysFalse,
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, op, matches_all, sqlite_value=None, join_key=None, *, nullable=true))]
        fn integer_overflow(
            col: String,
            op: &str,
            matches_all: bool,
            sqlite_value: Option<i64>,
            join_key: Option<String>,
            nullable: bool,
        ) -> PyResult<Self> {
            let op = parse_cmp_op(op)?;
            if matches!(op, ExprCmpOp::IsNull(_)) {
                return Err(PyValueError::new_err("expected an integer comparison"));
            }
            let nullable = nullable || join_key.is_some();
            Ok(Self {
                node: FilterNode::Atom {
                    col_ref: ColRef { join_key, col },
                    lookup: Lookup::IntegerOverflow(crate::ir::IntegerOverflow {
                        op,
                        matches_all,
                        sqlite_value,
                        nullable,
                    }),
                },
                opaque_values: Vec::new(),
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, op, value, join_key=None))]
        fn atom(
            col: String,
            op: &str,
            value: &Bound<'_, PyAny>,
            join_key: Option<String>,
        ) -> PyResult<Self> {
            if let Ok(pattern) = value.cast::<PyString>()
                && pattern.to_str().is_err()
                && TextLookupKind::from_name(op).is_some()
            {
                return Self::expr_text_lookup_expr(
                    value.py(),
                    &NativeExpr::col(col, join_key),
                    op,
                    &NativeExpr::lit(value)?,
                    true,
                    false,
                    false,
                );
            }
            let mut opaque_values = Vec::new();
            let lookup = match op {
                "exact" => Lookup::Exact(py_to_sql_param(value, &mut opaque_values)?),
                "iexact" => Lookup::IExact(value.extract::<String>()?),
                "gt" => Lookup::Gt(py_to_sql_param(value, &mut opaque_values)?),
                "gte" => Lookup::Gte(py_to_sql_param(value, &mut opaque_values)?),
                "lt" => Lookup::Lt(py_to_sql_param(value, &mut opaque_values)?),
                "lte" => Lookup::Lte(py_to_sql_param(value, &mut opaque_values)?),
                "in" => {
                    let items: Vec<Bound<'_, PyAny>> = value.extract()?;
                    let mut params = Vec::with_capacity(items.len());
                    for item in items {
                        params.push(py_to_sql_param(&item, &mut opaque_values)?);
                    }
                    Lookup::InList(params)
                }
                "isnull" => Lookup::IsNull(value.extract::<bool>()?),
                "range" => {
                    let pair: (Bound<'_, PyAny>, Bound<'_, PyAny>) = value.extract()?;
                    let lo = py_to_sql_param(&pair.0, &mut opaque_values)?;
                    let hi = py_to_sql_param(&pair.1, &mut opaque_values)?;
                    Lookup::Range(lo, hi)
                }
                "contains" => Lookup::Contains(value.extract::<String>()?),
                "icontains" => Lookup::IContains(value.extract::<String>()?),
                "startswith" => Lookup::StartsWith(value.extract::<String>()?),
                "istartswith" => Lookup::IStartsWith(value.extract::<String>()?),
                "endswith" => Lookup::EndsWith(value.extract::<String>()?),
                "iendswith" => Lookup::IEndsWith(value.extract::<String>()?),
                "regex" => Lookup::Regex(value.extract::<String>()?),
                "iregex" => Lookup::IRegex(value.extract::<String>()?),
                other => {
                    return Err(PyValueError::new_err(format!(
                        "unsupported lookup: {other}"
                    )))
                }
            };
            Ok(Self {
                node: FilterNode::Atom {
                    col_ref: ColRef { join_key, col },
                    lookup,
                },
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, op, rhs=None, guard_lhs_null=true, guard_rhs_null=true))]
        fn expr_cmp(
            py: Python<'_>,
            lhs: &NativeExpr,
            op: &str,
            rhs: Option<&NativeExpr>,
            guard_lhs_null: bool,
            guard_rhs_null: bool,
        ) -> PyResult<Self> {
            let cmp = parse_cmp_op(op)?;
            let mut l = lhs.clone_with_py(py);
            let r_expr = match rhs {
                Some(r) => {
                    let mut r_cloned = r.clone_with_py(py);
                    let offset = l.opaque_values.len();
                    rebase_opaque_scalar(&mut r_cloned.expr, offset);
                    l.opaque_values.extend(r_cloned.opaque_values);
                    Some(r_cloned.expr)
                }
                None => None,
            };
            Ok(Self {
                node: FilterNode::ExprCmp {
                    lhs: l.expr,
                    op: cmp,
                    rhs: r_expr,
                    guard_lhs_null,
                    guard_rhs_null,
                },
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (agg, op, rhs=None))]
        fn agg_cmp(
            py: Python<'_>,
            agg: &NativeAgg,
            op: &str,
            rhs: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<Self> {
            let cmp = parse_cmp_op(op)?;
            let mut a = agg.clone_with_py(py);
            let r_param = match rhs {
                Some(v) => Some(py_to_sql_param(v, &mut a.opaque_values)?),
                None => None,
            };
            Ok(Self {
                node: FilterNode::AggCmp {
                    agg: a.spec,
                    op: cmp,
                    rhs: r_param,
                },
                opaque_values: a.opaque_values,
            })
        }

        #[staticmethod]
        fn exists(py: Python<'_>, plan: &NativeQueryPlan) -> Self {
            let (subq, opaque_values) = plan.to_exists_subquery_plan(py);
            Self {
                node: FilterNode::Exists(Box::new(subq)),
                opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, plan, join_key=None, outer_joins=None))]
        fn in_subquery(
            py: Python<'_>,
            col: String,
            plan: &NativeQueryPlan,
            join_key: Option<String>,
            outer_joins: Option<Vec<String>>,
        ) -> Self {
            let (subq, opaque_values) = plan.to_subquery_plan(py);
            Self {
                node: FilterNode::InSubquery {
                    col_ref: ColRef { join_key, col },
                    outer_joins: outer_joins.unwrap_or_default(),
                    subq: Box::new(subq),
                },
                opaque_values,
            }
        }

        #[staticmethod]
        fn tuple_in_subquery(
            py: Python<'_>,
            cols: Vec<(Option<String>, String)>,
            plan: &NativeQueryPlan,
        ) -> PyResult<Self> {
            if cols.len() < 2 || cols.len() != plan.select_items.len() {
                return Err(PyValueError::new_err("tuple and subquery widths must match"));
            }
            let lhs = cols
                .into_iter()
                .map(|(join_key, col)| ScalarExpr::Col(ColRef { join_key, col }))
                .collect();
            let (subq, opaque_values) = plan.to_subquery_plan(py);
            Ok(Self {
                node: FilterNode::ExprInSubquery {
                    lhs: ScalarExpr::Row(lhs),
                    subq: Box::new(subq),
                    guard_lhs_null: false,
                },
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, comb_plan, join_key=None))]
        fn in_combinator_subquery(
            py: Python<'_>,
            col: String,
            comb_plan: &NativeCombinatorPlan,
            join_key: Option<String>,
        ) -> Self {
            let (mut subplan, opaque_values) = comb_plan.to_combinator_subquery(py);
            if !subplan.slice.is_sliced() {
                subplan.order_by.clear();
                subplan.reversed = false;
            }
            Self {
                node: FilterNode::CombinatorSubquery {
                    col_ref: ColRef { join_key, col },
                    subplan: Box::new(subplan),
                },
                opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, plan, guard_lhs_null=true))]
        fn expr_in_subquery(
            py: Python<'_>,
            lhs: &NativeExpr,
            plan: &NativeQueryPlan,
            guard_lhs_null: bool,
        ) -> Self {
            let mut l = lhs.clone_with_py(py);
            let (mut subq, sub_opaque) = plan.to_subquery_plan(py);
            let offset = l.opaque_values.len();
            rebase_opaque_subquery(&mut subq, offset);
            l.opaque_values.extend(sub_opaque);
            Self {
                node: FilterNode::ExprInSubquery {
                    lhs: l.expr,
                    subq: Box::new(subq),
                    guard_lhs_null,
                },
                opaque_values: l.opaque_values,
            }
        }

        #[pyo3(signature = (key, is_null))]
        fn with_trimmed_join(&self, py: Python<'_>, key: String, is_null: Option<bool>) -> Self {
            let mut next = self.clone_with_py(py);
            next.node = FilterNode::TrimmedJoin {
                key,
                is_null,
                inner: Box::new(next.node),
            };
            next
        }

        #[staticmethod]
        fn combine_and(py: Python<'_>, left: &Self, right: &Self) -> Self {
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_node(&mut r.node, offset);
            l.opaque_values.extend(r.opaque_values);
            Self {
                node: FilterNode::And(Box::new(l.node), Box::new(r.node)),
                opaque_values: l.opaque_values,
            }
        }

        #[staticmethod]
        fn combine_or(py: Python<'_>, left: &Self, right: &Self) -> Self {
            let mut l = left.clone_with_py(py);
            let mut r = right.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_node(&mut r.node, offset);
            l.opaque_values.extend(r.opaque_values);
            Self {
                node: FilterNode::Or(Box::new(l.node), Box::new(r.node)),
                opaque_values: l.opaque_values,
            }
        }

        #[staticmethod]
        fn combine_xor(py: Python<'_>, filters: Vec<PyRef<'_, Self>>) -> Self {
            let mut nodes = Vec::with_capacity(filters.len());
            let mut opaque_values = Vec::new();
            for filter in filters {
                let mut term = filter.clone_with_py(py);
                rebase_opaque_node(&mut term.node, opaque_values.len());
                nodes.push(term.node);
                opaque_values.extend(term.opaque_values);
            }
            Self {
                node: FilterNode::Xor(nodes),
                opaque_values,
            }
        }

        #[staticmethod]
        fn negate(py: Python<'_>, inner: &Self) -> Self {
            let cloned = inner.clone_with_py(py);
            Self {
                node: FilterNode::Not(Box::new(cloned.node)),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, values, guard_lhs_null=true))]
        fn expr_in_list(
            py: Python<'_>,
            lhs: &NativeExpr,
            values: Vec<Bound<'_, PyAny>>,
            guard_lhs_null: bool,
        ) -> PyResult<Self> {
            let mut l = lhs.clone_with_py(py);
            let mut params = Vec::with_capacity(values.len());
            for v in values {
                params.push(py_to_sql_param(&v, &mut l.opaque_values)?);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprInList {
                    lhs: l.expr,
                    values: params,
                    guard_lhs_null,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, lo, hi, guard_lhs_null=true))]
        fn expr_range(
            py: Python<'_>,
            lhs: &NativeExpr,
            lo: &Bound<'_, PyAny>,
            hi: &Bound<'_, PyAny>,
            guard_lhs_null: bool,
        ) -> PyResult<Self> {
            let mut l = lhs.clone_with_py(py);
            let lo_p = py_to_sql_param(lo, &mut l.opaque_values)?;
            let hi_p = py_to_sql_param(hi, &mut l.opaque_values)?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprRange {
                    lhs: l.expr,
                    lo: lo_p,
                    hi: hi_p,
                    guard_lhs_null,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, json_str, is_datatype_val, pg_val, join_key=None, guard_col_null=true))]
        fn json_exact(
            col: String,
            path: Vec<String>,
            json_str: String,
            is_datatype_val: bool,
            pg_val: &Bound<'_, PyAny>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let pg_param = py_to_sql_param(pg_val, &mut opaque_values)?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::Exact {
                        json_str,
                        is_datatype_val,
                        pg_param,
                    },
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, op, sqlite_val, pg_val, join_key=None, guard_col_null=true))]
        fn json_cmp(
            col: String,
            path: Vec<String>,
            op: &str,
            sqlite_val: &Bound<'_, PyAny>,
            pg_val: &Bound<'_, PyAny>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let cmp = parse_cmp_op(op)?;
            let mut opaque_values = Vec::new();
            let sqlite_param = py_to_sql_param(sqlite_val, &mut opaque_values)?;
            let pg_param = py_to_sql_param(pg_val, &mut opaque_values)?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::Cmp {
                        op: cmp,
                        sqlite_param,
                        pg_param,
                    },
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        fn json_text_values(
            col: String,
            path: Vec<String>,
            values: Vec<String>,
            sqlite_json5: bool,
            join_key: Option<String>,
        ) -> Self {
            if values.is_empty() {
                return Self::always_false();
            }
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::TextValues {
                        values,
                        sqlite_json5,
                    },
                    guard_col_null: false,
                })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, sqlite_items, pg_vals, join_key=None, guard_col_null=true))]
        fn json_in_list(
            col: String,
            path: Vec<String>,
            sqlite_items: Vec<(String, bool)>,
            pg_vals: Vec<Bound<'_, PyAny>>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let mut pg_params = Vec::with_capacity(pg_vals.len());
            for v in pg_vals {
                pg_params.push(py_to_sql_param(&v, &mut opaque_values)?);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::InList {
                        sqlite_items,
                        pg_params,
                    },
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, is_null, join_key=None, guard_col_null=true))]
        fn json_isnull(
            col: String,
            path: Vec<String>,
            is_null: bool,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::IsNull(is_null),
                    guard_col_null,
                })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, key, join_key=None, guard_col_null=true))]
        fn json_has_key(
            col: String,
            path: Vec<String>,
            key: String,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::HasKey { key },
                    guard_col_null,
                })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, keys, join_key=None, guard_col_null=true))]
        fn json_has_keys(
            col: String,
            path: Vec<String>,
            keys: Vec<String>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::HasKeys { keys },
                    guard_col_null,
                })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, keys, join_key=None, guard_col_null=true))]
        fn json_has_any_keys(
            col: String,
            path: Vec<String>,
            keys: Vec<String>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::HasAnyKeys { keys },
                    guard_col_null,
                })),
                opaque_values: Vec::new(),
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, pg_val, join_key=None, guard_col_null=true))]
        fn json_contains(
            col: String,
            path: Vec<String>,
            pg_val: &Bound<'_, PyAny>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let pg_param = py_to_sql_param(pg_val, &mut opaque_values)?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::Contains { pg_param },
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, pg_val, join_key=None, guard_col_null=true))]
        fn json_contained_by(
            col: String,
            path: Vec<String>,
            pg_val: &Bound<'_, PyAny>,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let mut opaque_values = Vec::new();
            let pg_param = py_to_sql_param(pg_val, &mut opaque_values)?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::ContainedBy { pg_param },
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, rhs, join_key=None, guard_col_null=true))]
        fn json_contains_expr(
            py: Python<'_>,
            col: String,
            path: Vec<String>,
            rhs: &NativeExpr,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            let cloned = rhs.clone_with_py(py);
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::ContainsExpr {
                        rhs: Box::new(cloned.expr),
                    },
                    guard_col_null,
                })),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, rhs, join_key=None, guard_col_null=true))]
        fn json_contained_by_expr(
            py: Python<'_>,
            col: String,
            path: Vec<String>,
            rhs: &NativeExpr,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> Self {
            let cloned = rhs.clone_with_py(py);
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::ContainedByExpr {
                        rhs: Box::new(cloned.expr),
                    },
                    guard_col_null,
                })),
                opaque_values: cloned.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (col, path, op, pattern, join_key=None, guard_col_null=true))]
        fn json_text_lookup(
            col: String,
            path: Vec<String>,
            op: &str,
            pattern: String,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let kind = TextLookupKind::from_name(op).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported json text lookup op: {op}"))
            })?;
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref: ColRef { join_key, col },
                    path,
                    op: JsonLookupOp::TextLookup { op: kind, pattern },
                    guard_col_null,
                })),
                opaque_values: Vec::new(),
            })
        }

        #[staticmethod]
        #[pyo3(signature = (col, op, elems, pg_array_type, join_key=None, guard_col_null=true))]
        fn pg_array_lookup(
            col: String,
            op: &str,
            elems: Vec<Bound<'_, PyAny>>,
            pg_array_type: String,
            join_key: Option<String>,
            guard_col_null: bool,
        ) -> PyResult<Self> {
            let parsed_op = PgArrayOp::from_name(op)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported pg array op: {op}")))?;
            if !is_valid_pg_array_type(&pg_array_type) {
                return Err(PyValueError::new_err(format!(
                    "unsupported pg array type: {pg_array_type}"
                )));
            }
            let mut opaque_values = Vec::new();
            let mut params = Vec::with_capacity(elems.len());
            for el in elems {
                params.push(py_to_sql_param(&el, &mut opaque_values)?);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::PgArrayLookup {
                    col_ref: ColRef { join_key, col },
                    op: parsed_op,
                    elems: params,
                    pg_array_type,
                    guard_col_null,
                })),
                opaque_values,
            })
        }

        fn contains_agg(&self) -> bool {
            self.node.contains_agg()
        }

        fn qualify_columns(&self) -> Option<Vec<String>> {
            fn simple(expr: &ScalarExpr) -> bool {
                match expr {
                    ScalarExpr::Col(_) | ScalarExpr::Lit(_) => true,
                    ScalarExpr::CastNumeric(arg) | ScalarExpr::Neg(arg) => simple(arg),
                    ScalarExpr::BinOp { left, right, .. } => simple(left) && simple(right),
                    ScalarExpr::Coalesce(args) => args.iter().all(simple),
                    ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
                        CoverageExtExpr::PgTypeCast { expr, .. }
                        | CoverageExtExpr::DateExtract { expr, .. } => simple(expr),
                        CoverageExtExpr::MathFunc { args, .. } => args.iter().all(simple),
                        _ => false,
                    },
                    _ => false,
                }
            }
            fn supported(node: &FilterNode) -> bool {
                match node {
                    FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => true,
                    FilterNode::ExprCmp { lhs, rhs, .. } => {
                        simple(lhs) && rhs.as_ref().is_none_or(simple)
                    }
                    FilterNode::CoverageExt(ext) => match ext.as_ref() {
                        CoverageExtFilter::ExprInList { lhs, .. }
                        | CoverageExtFilter::ExprRange { lhs, .. }
                        | CoverageExtFilter::ExprTextLookup { lhs, .. } => simple(lhs),
                        _ => false,
                    },
                    FilterNode::Not(inner) => supported(inner),
                    FilterNode::Xor(nodes) => nodes.iter().all(supported),
                    FilterNode::And(a, b) | FilterNode::Or(a, b) => supported(a) && supported(b),
                    _ => false,
                }
            }
            if !supported(&self.node) {
                return None;
            }
            let mut cols = Vec::new();
            self.node.collect_ungrouped_col_refs(&mut cols);
            cols.into_iter()
                .map(|col| col.join_key.is_none().then_some(col.col))
                .collect()
        }

        fn ungrouped_col_refs(&self) -> Vec<(Option<String>, String)> {
            let mut cols = Vec::new();
            self.node.collect_ungrouped_col_refs(&mut cols);
            cols.into_iter().map(|c| (c.join_key, c.col)).collect()
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, op, pattern, guard_lhs_null=true, strip_hyphens_sqlite=false))]
        fn expr_text_lookup(
            py: Python<'_>,
            lhs: &NativeExpr,
            op: &str,
            pattern: &Bound<'_, PyString>,
            guard_lhs_null: bool,
            strip_hyphens_sqlite: bool,
        ) -> PyResult<Self> {
            let Ok(pattern) = pattern.extract::<String>() else {
                return Self::expr_text_lookup_expr(
                    py,
                    lhs,
                    op,
                    &NativeExpr::lit(pattern.as_any())?,
                    guard_lhs_null,
                    false,
                    strip_hyphens_sqlite,
                );
            };
            let kind = TextLookupKind::from_name(op).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported text lookup op: {op}"))
            })?;
            let l = lhs.clone_with_py(py);
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprTextLookup {
                    lhs: l.expr,
                    op: kind,
                    pattern,
                    guard_lhs_null,
                    strip_hyphens_sqlite,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, op, rhs, guard_lhs_null=true, guard_rhs_null=false, strip_hyphens_sqlite=false))]
        fn expr_text_lookup_expr(
            py: Python<'_>,
            lhs: &NativeExpr,
            op: &str,
            rhs: &NativeExpr,
            guard_lhs_null: bool,
            guard_rhs_null: bool,
            strip_hyphens_sqlite: bool,
        ) -> PyResult<Self> {
            let kind = TextLookupKind::from_name(op).ok_or_else(|| {
                PyValueError::new_err(format!("unsupported text lookup op: {op}"))
            })?;
            let mut l = lhs.clone_with_py(py);
            let mut r = rhs.clone_with_py(py);
            let offset = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, offset);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprTextLookupExpr {
                    lhs: l.expr,
                    op: kind,
                    rhs: r.expr,
                    guard_lhs_null,
                    guard_rhs_null,
                    strip_hyphens_sqlite,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, lo, hi, guard_lhs_null=true))]
        fn expr_range_expr(
            py: Python<'_>,
            lhs: &NativeExpr,
            lo: &NativeExpr,
            hi: &NativeExpr,
            guard_lhs_null: bool,
        ) -> Self {
            let mut l = lhs.clone_with_py(py);
            let mut lo_c = lo.clone_with_py(py);
            let off1 = l.opaque_values.len();
            rebase_opaque_scalar(&mut lo_c.expr, off1);
            l.opaque_values.extend(lo_c.opaque_values);
            let mut hi_c = hi.clone_with_py(py);
            let off2 = l.opaque_values.len();
            rebase_opaque_scalar(&mut hi_c.expr, off2);
            l.opaque_values.extend(hi_c.opaque_values);
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprRangeExpr {
                    lhs: l.expr,
                    lo: lo_c.expr,
                    hi: hi_c.expr,
                    guard_lhs_null,
                })),
                opaque_values: l.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (agg, op, rhs=None))]
        fn decimal_agg_cmp(
            py: Python<'_>,
            agg: &NativeAgg,
            op: &str,
            rhs: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<Self> {
            let cmp = parse_cmp_op(op)?;
            let mut a = agg.clone_with_py(py);
            let r_param = match rhs {
                Some(v) => Some(py_to_sql_param(v, &mut a.opaque_values)?),
                None => None,
            };
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::DecimalAggCmp {
                    agg: a.spec,
                    op: cmp,
                    rhs: r_param,
                })),
                opaque_values: a.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, op, elems, pg_array_type, guard_lhs_null=true))]
        fn pg_array_expr_lookup(
            py: Python<'_>,
            lhs: &NativeExpr,
            op: &str,
            elems: Vec<Bound<'_, PyAny>>,
            pg_array_type: String,
            guard_lhs_null: bool,
        ) -> PyResult<Self> {
            let parsed_op = PgArrayOp::from_name(op)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported pg array op: {op}")))?;
            if !is_valid_pg_array_type(&pg_array_type) {
                return Err(PyValueError::new_err(format!(
                    "unsupported pg array type: {pg_array_type}"
                )));
            }
            let mut l = lhs.clone_with_py(py);
            let mut params = Vec::with_capacity(elems.len());
            for el in elems {
                params.push(py_to_sql_param(&el, &mut l.opaque_values)?);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::PgArrayExprLookup {
                    lhs: l.expr,
                    op: parsed_op,
                    elems: params,
                    pg_array_type,
                    guard_lhs_null,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (vector, query, guard_lhs_null=true))]
        fn pg_search_match(
            py: Python<'_>,
            vector: &NativeExpr,
            query: &NativeExpr,
            guard_lhs_null: bool,
        ) -> Self {
            let mut v = vector.clone_with_py(py);
            let mut q = query.clone_with_py(py);
            let off_q = v.opaque_values.len();
            rebase_opaque_scalar(&mut q.expr, off_q);
            v.opaque_values.extend(q.opaque_values);
            Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::PgSearchMatch {
                    vector: v.expr,
                    query: q.expr,
                    guard_lhs_null,
                })),
                opaque_values: v.opaque_values,
            }
        }

        #[staticmethod]
        #[pyo3(signature = (lhs, op, rhs, rhs_cast=None, guard_lhs_null=true, guard_rhs_null=false))]
        fn pg_binary_op(
            py: Python<'_>,
            lhs: &NativeExpr,
            op: &str,
            rhs: &NativeExpr,
            rhs_cast: Option<String>,
            guard_lhs_null: bool,
            guard_rhs_null: bool,
        ) -> PyResult<Self> {
            let parsed_op = PgBinaryOpKind::from_name(op)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported pg binary op: {op}")))?;
            if let Some(ref cast_ty) = rhs_cast
                && !is_valid_pg_cast_type(cast_ty)
            {
                return Err(PyValueError::new_err(format!(
                    "unsupported pg cast type: {cast_ty}"
                )));
            }
            let mut l = lhs.clone_with_py(py);
            let mut r = rhs.clone_with_py(py);
            let off_r = l.opaque_values.len();
            rebase_opaque_scalar(&mut r.expr, off_r);
            l.opaque_values.extend(r.opaque_values);
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::PgBinaryOp {
                    lhs: l.expr,
                    op: parsed_op,
                    rhs: r.expr,
                    rhs_cast,
                    guard_lhs_null,
                    guard_rhs_null,
                })),
                opaque_values: l.opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (cols, op, vals, guard_null=true))]
        fn tuple_cmp(
            cols: Vec<(Option<String>, String)>,
            op: &str,
            vals: Vec<Bound<'_, PyAny>>,
            guard_null: bool,
        ) -> PyResult<Self> {
            if cols.is_empty() || cols.len() != vals.len() {
                return Err(PyValueError::new_err("tuple_cmp requires matching non-empty cols and vals"));
            }
            let parsed_op = TupleCmpOp::from_name(op)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported tuple cmp op: {op}")))?;
            let lhs_cols = cols
                .into_iter()
                .map(|(join_key, col)| ColRef { join_key, col })
                .collect();
            let mut opaque_values = Vec::new();
            let mut rhs_vals = Vec::with_capacity(vals.len());
            for v in vals {
                rhs_vals.push(py_to_sql_param(&v, &mut opaque_values)?);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::TupleCmp {
                    lhs_cols,
                    op: parsed_op,
                    rhs_vals,
                    guard_null,
                })),
                opaque_values,
            })
        }

        #[staticmethod]
        #[pyo3(signature = (cols, rows, guard_null=true))]
        fn tuple_in(
            cols: Vec<(Option<String>, String)>,
            rows: Vec<Vec<Bound<'_, PyAny>>>,
            guard_null: bool,
        ) -> PyResult<Self> {
            if cols.is_empty() {
                return Err(PyValueError::new_err("tuple_in requires non-empty cols"));
            }
            let arity = cols.len();
            let lhs_cols = cols
                .into_iter()
                .map(|(join_key, col)| ColRef { join_key, col })
                .collect();
            let mut opaque_values = Vec::new();
            let mut parsed_rows = Vec::with_capacity(rows.len());
            for row in rows {
                if row.len() != arity {
                    return Err(PyValueError::new_err("tuple_in row arity mismatch"));
                }
                let mut parsed_row = Vec::with_capacity(arity);
                for v in row {
                    parsed_row.push(py_to_sql_param(&v, &mut opaque_values)?);
                }
                parsed_rows.push(parsed_row);
            }
            Ok(Self {
                node: FilterNode::CoverageExt(Box::new(CoverageExtFilter::TupleIn {
                    lhs_cols,
                    rows: parsed_rows,
                    guard_null,
                })),
                opaque_values,
            })
        }
    }

    #[derive(Clone, Copy, Default)]
    struct AliasState {
        inherited_outer: bool,
        reused_inner: bool,
        split: bool,
        split_child: bool,
    }

    #[derive(Clone, Default)]
    struct JoinHistory(Vec<(String, AliasState)>);

    impl JoinHistory {
        fn get(&self, key: &str) -> AliasState {
            self.0
                .iter()
                .find(|(name, _)| name == key)
                .map(|(_, state)| *state)
                .unwrap_or_default()
        }

        fn entry(&mut self, key: &str) -> &mut AliasState {
            let index = self
                .0
                .iter()
                .position(|(name, _)| name == key)
                .unwrap_or_else(|| {
                    self.0.push((key.to_owned(), AliasState::default()));
                    self.0.len() - 1
                });
            &mut self.0[index].1
        }

        fn split(&mut self, key: &str) {
            let state = self.entry(join_root(key));
            state.split = true;
            state.split_child |= key.contains("__");
        }
    }

    fn join_root(key: &str) -> &str {
        key.split_once("__").map_or(key, |(root, _)| root)
    }

    #[pyclass]
    pub struct NativeQueryPlan {
        join_history: JoinHistory,
        schema: Arc<TableSchema>,
        group_by_pk: bool,
        joins: Arc<Vec<JoinSpec>>,
        select_items: Arc<Vec<SelectItem>>,
        filter: Arc<FilterNode>,
        group_by: Vec<GroupByTerm>,
        having: Arc<FilterNode>,
        qualify: Arc<FilterNode>,
        qualify_exprs: Vec<(String, ScalarExpr)>,
        opaque_values: Vec<Py<PyAny>>,
        order_by: Arc<[OrderTerm]>,
        order_by_explicit: bool,
        reversed: bool,
        distinct: bool,
        distinct_on: Vec<DistinctOnTarget>,
        slice: SliceSpec,
        force_empty: bool,
        for_update: Option<SelectForUpdateSpec>,
        unbound_outer_refs: Vec<UnboundOuterRef>,
    }

    fn append_predicate(prior: Arc<FilterNode>, node: FilterNode) -> Arc<FilterNode> {
        Arc::new(match Arc::unwrap_or_clone(prior) {
            FilterNode::AlwaysTrue => node,
            existing => FilterNode::And(Box::new(existing), Box::new(node)),
        })
    }

    impl NativeQueryPlan {
        fn apply_slice(&mut self, start: usize, stop: Option<usize>) {
            self.slice = self.slice.compose(SliceSpec { start, stop });
            self.force_empty |= self.slice.is_empty();
        }

        fn clone_with_py(&self, py: Python<'_>) -> Self {
            Self {
                join_history: self.join_history.clone(),
                schema: Arc::clone(&self.schema),
                group_by_pk: self.group_by_pk,
                joins: Arc::clone(&self.joins),
                select_items: Arc::clone(&self.select_items),
                filter: Arc::clone(&self.filter),
                group_by: self.group_by.clone(),
                having: Arc::clone(&self.having),
                qualify: Arc::clone(&self.qualify),
                qualify_exprs: self.qualify_exprs.clone(),
                opaque_values: self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
                order_by: Arc::clone(&self.order_by),
                order_by_explicit: self.order_by_explicit,
                reversed: self.reversed,
                distinct: self.distinct,
                distinct_on: self.distinct_on.clone(),
                slice: self.slice,
                force_empty: self.force_empty,
                for_update: self.for_update.clone(),
                unbound_outer_refs: self.unbound_outer_refs.clone(),
            }
        }

        fn set_projection(&mut self, items: Vec<SelectItem>) {
            for i in 0..self.order_by.len() {
                let OrderTarget::Alias(name) = &self.order_by[i].target else {
                    continue;
                };
                let matches = |item: &SelectItem| match item {
                    SelectItem::Agg(agg) => &agg.alias == name,
                    SelectItem::Expr { alias, .. } => alias == name,
                    SelectItem::Col(_) => false,
                };
                if items.iter().any(matches) {
                    continue;
                }
                let target = match self.select_items.iter().find(|item| matches(item)) {
                    Some(SelectItem::Agg(agg)) => OrderTarget::Agg(agg.clone()),
                    Some(SelectItem::Expr { expr, .. }) => OrderTarget::Expr(expr.clone()),
                    _ => continue,
                };
                Arc::make_mut(&mut self.order_by)[i].target = target;
            }
            self.select_items = Arc::new(items);
        }

        fn column_group(&self, col: ColRef) -> GroupByTerm {
            if self.group_by_pk && col.join_key.is_none() && col.col == self.schema.pk_column {
                GroupByTerm::PrimaryKey(col)
            } else {
                GroupByTerm::Col(col)
            }
        }

        fn selected_ordering(&self) -> &[OrderTerm] {
            if self.order_by_explicit || !self.order_by.is_empty() {
                &self.order_by
            } else {
                &self.schema.default_ordering
            }
        }

        fn effective_ordering(&self) -> &[OrderTerm] {
            if !self.order_by_explicit && !self.group_by.is_empty() {
                &[]
            } else {
                self.selected_ordering()
            }
        }

        fn distinct_group_ordering(&self) -> &[OrderTerm] {
            if self.distinct
                && self.distinct_on.is_empty()
                && !self.order_by_explicit
                && !self.group_by.is_empty()
            {
                self.selected_ordering()
            } else {
                &[]
            }
        }

        fn select_grouping(
            &self,
            dialect: Dialect,
            keep_default: bool,
        ) -> (Cow<'_, [SelectItem]>, Cow<'_, [GroupByTerm]>) {
            let mut items = Cow::Borrowed(self.select_items.as_slice());
            let mut groups = Cow::Borrowed(self.group_by.as_slice());
            let ordering = self.distinct_group_ordering();
            if keep_default && !ordering.is_empty() {
                for item in collect_distinct_extra_select(&self.select_items, ordering) {
                    if let SelectItem::Col(col) = &item {
                        let group = self.column_group(col.clone());
                        if !groups.contains(&group) {
                            groups.to_mut().push(group);
                        }
                    }
                    items.to_mut().push(item);
                }
            }
            if dialect == Dialect::Postgres
                && self.group_by_pk
                && !groups.is_empty()
                && !groups
                    .iter()
                    .any(|g| matches!(g, GroupByTerm::PrimaryKey(c) if c.join_key.is_none()))
            {
                let pk = |col: &ColRef| col.join_key.is_none() && col.col == self.schema.pk_column;
                let selected = items.iter().any(|item| {
                    matches!(item, SelectItem::Col(c)
                    | SelectItem::Expr { expr: ScalarExpr::Col(c), .. } if pk(c))
                });
                let ordered = keep_default && self.effective_ordering().iter().any(|term|
                    matches!(&term.target, OrderTarget::Col(c) | OrderTarget::Expr(ScalarExpr::Col(c)) if pk(c)));
                if selected || ordered {
                    groups.to_mut().push(GroupByTerm::PrimaryKey(ColRef::base(
                        &self.schema.pk_column,
                    )));
                }
            }
            (items, groups)
        }

        pub(crate) fn clone_with_empty_for_prefetch(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.force_empty = true;
            next
        }

        pub(crate) fn clone_with_eq_filter_for_prefetch(
            &self,
            py: Python<'_>,
            join_key: Option<&str>,
            col: &str,
            val: &Bound<'_, PyAny>,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let lookup = if val.is_none() {
                Lookup::IsNull(true)
            } else {
                let param = py_to_sql_param(val, &mut next.opaque_values)?;
                Lookup::Exact(param)
            };
            let atom = FilterNode::Atom {
                col_ref: ColRef {
                    join_key: join_key.map(str::to_owned),
                    col: col.to_owned(),
                },
                lookup,
            };
            next.filter = append_predicate(next.filter, atom);
            Ok(next)
        }

        fn exists_groups(&self) -> Cow<'_, [GroupByTerm]> {
            let mut groups = Cow::Borrowed(self.group_by.as_slice());
            if !groups.is_empty()
                && !(self.distinct && self.slice.is_sliced())
                && (self.slice.start > 0
                    || !matches!(*self.having, FilterNode::AlwaysTrue)
                    || !matches!(*self.qualify, FilterNode::AlwaysTrue))
            {
                for item in crate::compiler::extra_group_items(&self.select_items, &groups) {
                    groups.to_mut().push(match item {
                        SelectItem::Col(col) => self.column_group(col),
                        SelectItem::Expr { expr, .. } => GroupByTerm::Expr(expr),
                        SelectItem::Agg(_) => continue,
                    });
                }
            }
            groups
        }

        pub(crate) fn to_exists_subquery_plan(
            &self,
            py: Python<'_>,
        ) -> (SubqueryPlan, Vec<Py<PyAny>>) {
            self.subquery_with_groups(py, self.exists_groups().into_owned())
        }

        pub(crate) fn to_subquery_plan(&self, py: Python<'_>) -> (SubqueryPlan, Vec<Py<PyAny>>) {
            self.subquery_with_groups(py, self.group_by.clone())
        }

        fn subquery_with_groups(
            &self,
            py: Python<'_>,
            mut group_by: Vec<GroupByTerm>,
        ) -> (SubqueryPlan, Vec<Py<PyAny>>) {
            if !group_by.is_empty() {
                self.having.add_outer_having_groups(&mut group_by);
            }
            let subq = SubqueryPlan {
                schema: (*self.schema).clone(),
                joins: self.joins.as_ref().clone(),
                select_items: self.select_items.as_ref().clone(),
                filter: self.filter.as_ref().clone(),
                group_by,
                having: self.having.as_ref().clone(),
                order_by: self.effective_ordering().to_vec(),
                reversed: self.reversed,
                distinct: self.distinct,
                slice: self.slice,
                force_empty: self.force_empty,
            };
            let opaque = self.opaque_values.iter().map(|v| v.clone_ref(py)).collect();
            (subq, opaque)
        }

        #[inline]
        pub(crate) fn plan_has_distinct_on(&self) -> bool {
            !self.distinct_on.is_empty()
        }

        #[inline]
        pub(crate) fn plan_has_qualify(&self) -> bool {
            !matches!(*self.qualify, FilterNode::AlwaysTrue)
        }

        #[inline]
        pub(crate) fn plan_is_sliced(&self) -> bool {
            self.slice.is_sliced()
        }

        #[inline]
        pub(crate) fn plan_is_distinct(&self) -> bool {
            self.distinct
        }

        #[inline]
        pub(crate) fn plan_has_group_by(&self) -> bool {
            !self.group_by.is_empty()
        }

        #[inline]
        pub(crate) fn plan_subquery_depth(&self) -> usize {
            self.subquery_depth()
        }

        #[inline]
        pub(crate) fn plan_joins(&self) -> &[JoinSpec] {
            &self.joins
        }

        fn needs_separate_alias(&self, node: &FilterNode, negate: bool) -> bool {
            self.join_history.0.iter().any(|(key, state)| {
                state.split
                    && self
                        .joins
                        .iter()
                        .any(|j| j.fk_nullable && j.fk_name == *key)
                    && node.requires_join(key, &self.joins, negate)
                    && (state.split_child
                        || !self.filter.join_strict(key)
                        || self
                            .joins
                            .iter()
                            .any(|j| j.parent_join_key.as_ref() == Some(key)))
            })
        }

        fn add_filter(&mut self, node: FilterNode) {
            if matches!(*self.filter, FilterNode::AlwaysTrue) {
                self.filter = Arc::new(node);
                return;
            }
            for (key, state) in &mut self.join_history.0 {
                if state.split && node.join_strict(key) {
                    state.split = false;
                    state.split_child = false;
                }
            }
            node.visit_trimmed_joins(&mut |key| {
                if let Some((parent, _)) = key.rsplit_once("__")
                    && self.filter.join_strict(parent)
                    && !self.filter.has_trimmed_join(key)
                {
                    self.join_history.entry(key).reused_inner = true;
                }
            });
            self.filter = Arc::new(FilterNode::And(
                Box::new(self.filter.as_ref().clone()),
                Box::new(node),
            ));
        }

        fn add_join(&mut self, mut join: JoinSpec) {
            if !join.fk_nullable
                && let Some(parent) = &join.parent_join_key
            {
                let parent_nullable = self
                    .joins
                    .iter()
                    .any(|j| j.fk_name == *parent && j.fk_nullable);
                let inherited = parent_nullable
                    && (!self.filter.join_strict(parent)
                        || self.join_history.get(join_root(parent)).split);
                let reused = (parent_nullable || self.join_history.get(parent).inherited_outer)
                    && self.filter.has_trimmed_join(&join.fk_name)
                    && !self.join_history.get(&join.fk_name).reused_inner;
                if inherited || reused {
                    self.join_history.entry(&join.fk_name).inherited_outer = true;
                    join.fk_nullable = true;
                }
            }
            Arc::make_mut(&mut self.joins).push(join);
        }

        fn reuse_inner_joins(
            &self,
            other: &Self,
            right: &FilterNode,
            combined: &mut crate::ir::CombinedJoins,
            history: &mut JoinHistory,
        ) {
            let mut required = HashSet::new();
            let both_require = |key: &str| self.filter.join_strict(key) && right.join_strict(key);
            for join in &mut combined.joins {
                let Some(parent) = &join.parent_join_key else {
                    continue;
                };
                let key = &join.fk_name;
                let inherited = self.join_history.get(key).inherited_outer
                    || other.join_history.get(key).inherited_outer;
                if !inherited || !(both_require(parent) || required.contains(parent)) {
                    continue;
                }
                let on_left = self.filter.has_trimmed_join(key)
                    || self.joins.iter().any(|j| j.fk_name == *key);
                if !on_left || self.filter.join_strict(key) {
                    join.fk_nullable = false;
                    combined.promoted_keys.retain(|k| k != key);
                    required.insert(key.clone());
                }
            }
            for filter in [self.filter.as_ref(), right] {
                filter.visit_trimmed_joins(&mut |key| {
                    if let Some((parent, _)) = key.rsplit_once("__")
                        && (both_require(parent) || required.contains(parent))
                        && (self.filter.join_strict(key) || !self.filter.has_trimmed_join(key))
                    {
                        history.entry(key).reused_inner = true;
                    }
                });
            }
        }

        pub(crate) fn clone_with_extra_joins(
            &self,
            py: Python<'_>,
            extra_joins: Vec<JoinSpec>,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            for join in extra_joins {
                next.add_join(join);
            }
            next
        }

        #[inline]
        pub(crate) fn plan_having(&self) -> &FilterNode {
            &self.having
        }

        #[inline]
        pub(crate) fn plan_unbound_outer_refs(&self) -> &[UnboundOuterRef] {
            &self.unbound_outer_refs
        }

        #[inline]
        pub(crate) fn opaque_values(&self) -> &[Py<PyAny>] {
            &self.opaque_values
        }

        #[inline]
        pub(crate) fn plan_schema(&self) -> &TableSchema {
            &self.schema
        }

        #[inline]
        pub(crate) fn plan_filter(&self) -> &FilterNode {
            &self.filter
        }

        #[inline]
        pub(crate) fn plan_force_empty(&self) -> bool {
            self.force_empty
        }

        #[inline]
        pub(crate) fn plan_has_joins(&self) -> bool {
            !self.joins.is_empty()
        }

        fn find_sqlite_projection_error(
            &self,
            include_select: bool,
            include_ordering: bool,
        ) -> Option<SqliteCompileError> {
            find_sqlite_compile_error_in_plan(
                if include_select { &self.select_items } else { &[] },
                &self.joins,
                &self.filter,
                &self.group_by,
                &self.having,
                if include_ordering { self.effective_ordering() } else { &[] },
            )
            .or_else(|| find_sqlite_compile_error_in_filter(&self.qualify))
            .or_else(|| {
                self.qualify_exprs
                    .iter()
                    .find_map(|(_, e)| find_sqlite_compile_error_in_scalar(e))
            })
        }

        fn find_sqlite_compile_error(&self) -> Option<SqliteCompileError> {
            self.find_sqlite_projection_error(true, true)
        }

        fn find_sqlite_count_error(&self) -> Option<SqliteCompileError> {
            let sliced = self.slice.is_sliced();
            self.find_sqlite_projection_error(sliced || self.distinct, sliced)
        }

        fn find_sqlite_exists_error(&self) -> Option<SqliteCompileError> {
            self.find_sqlite_projection_error(self.slice.is_sliced() && self.distinct, false)
        }

        fn sqlite_sentinel_compiled() -> CompiledQuery {
            CompiledQuery {
                sql: "SELECT __stochelo_sqlite_unsupported__()".to_string(),
                params: Vec::new(),
                empty_result_set: false,
            }
        }

        fn raise_sqlite_compile_error(py: Python<'_>, err: SqliteCompileError) -> PyErr {
            if err.is_not_supported() {
                if let Ok(db_mod) = py.import("django.db")
                    && let Ok(exc_cls) = db_mod.getattr("NotSupportedError")
                {
                    return PyErr::from_value(
                        exc_cls
                            .call1((err.message(),))
                            .unwrap_or_else(|_| exc_cls),
                    );
                }
            } else if err.is_database_error()
                && let Ok(db_mod) = py.import("django.db")
                && let Ok(exc_cls) = db_mod.getattr("DatabaseError")
            {
                return PyErr::from_value(
                    exc_cls
                        .call1((err.message(),))
                        .unwrap_or_else(|_| exc_cls),
                );
            }
            PyValueError::new_err(err.message())
        }

        fn compile_filtered_window(
            &self,
            dialect: Dialect,
            items: &[SelectItem],
            groups: &[GroupByTerm],
            ordering: &[OrderTerm],
            reversed: bool,
            slice: SliceSpec,
        ) -> CompiledQuery {
            compile_qualify_select_with_options(
                &self.schema,
                &self.joins,
                dialect,
                items,
                &self.filter,
                groups,
                &self.having,
                &self.qualify,
                &self.qualify_exprs,
                ordering,
                reversed,
                self.distinct,
                slice,
                self.force_empty,
            )
        }

        pub(crate) fn compile_select_compiled(&self, dialect: Dialect) -> CompiledQuery {
            let (items, groups) = self.select_grouping(dialect, true);
            if matches!(*self.qualify, FilterNode::AlwaysTrue)
                && let Some(cached) = crate::plan_cache::compile_select_cached(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            {
                return cached;
            }
            if dialect == Dialect::Sqlite && self.find_sqlite_compile_error().is_some() {
                return Self::sqlite_sentinel_compiled();
            }
            if !matches!(*self.qualify, FilterNode::AlwaysTrue) {
                self.compile_filtered_window(
                    dialect,
                    &items,
                    &groups,
                    self.effective_ordering(),
                    self.reversed,
                    self.slice,
                )
            } else {
                compile_select_with_distinct_targets(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            }
        }

        pub(crate) fn compile_select_limit_one_inner(
            &self,
            dialect: Dialect,
            order_pk: Option<(Option<String>, String, bool)>,
            reverse_existing: bool,
        ) -> CompiledQuery {
            let (items, groups) = self.select_grouping(dialect, order_pk.is_none());
            let pk_term: [OrderTerm; 1];
            let (eff_ordering, eff_reversed): (&[OrderTerm], bool) =
                if let Some((join_key, col, descending)) = order_pk {
                    pk_term = [OrderTerm {
                        target: OrderTarget::Col(ColRef { join_key, col }),
                        descending,
                        nulls_first: None,
                    }];
                    (&pk_term, self.reversed)
                } else {
                    (
                        self.effective_ordering(),
                        if reverse_existing {
                            !self.reversed
                        } else {
                            self.reversed
                        },
                    )
                };
            let limit_one_slice = self.slice.compose(SliceSpec {
                start: 0,
                stop: Some(1),
            });
            if matches!(*self.qualify, FilterNode::AlwaysTrue)
                && let Some(cached) = crate::plan_cache::compile_select_cached(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    eff_ordering,
                    eff_reversed,
                    self.distinct,
                    &self.distinct_on,
                    limit_one_slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            {
                return cached;
            }
            if dialect == Dialect::Sqlite && self.find_sqlite_compile_error().is_some() {
                return Self::sqlite_sentinel_compiled();
            }
            if !matches!(*self.qualify, FilterNode::AlwaysTrue) {
                self.compile_filtered_window(
                    dialect,
                    &items,
                    &groups,
                    eff_ordering,
                    eff_reversed,
                    limit_one_slice,
                )
            } else {
                compile_select_with_distinct_targets(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    eff_ordering,
                    eff_reversed,
                    self.distinct,
                    &self.distinct_on,
                    limit_one_slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            }
        }

        pub(crate) fn compile_select_limit_one_compiled(
            &self,
            dialect: Dialect,
            override_col: Option<&str>,
            override_desc: bool,
        ) -> CompiledQuery {
            let order_pk = override_col.map(|col| (None, col.to_owned(), override_desc));
            let reverse_existing = override_col.is_none() && override_desc;
            self.compile_select_limit_one_inner(dialect, order_pk, reverse_existing)
        }

        pub(crate) fn compile_count_compiled(&self, dialect: Dialect) -> CompiledQuery {
            let (items, groups) = self.select_grouping(dialect, self.distinct || self.slice.is_sliced());
            if matches!(*self.qualify, FilterNode::AlwaysTrue)
                && let Some(cached) = crate::plan_cache::compile_count_cached(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                )
            {
                return cached;
            }
            if dialect == Dialect::Sqlite && self.find_sqlite_count_error().is_some() {
                return Self::sqlite_sentinel_compiled();
            }
            if !matches!(*self.qualify, FilterNode::AlwaysTrue) {
                if self.distinct {
                    let mut inner = self.compile_filtered_window(
                        dialect,
                        &items,
                        &groups,
                        self.effective_ordering(),
                        self.reversed,
                        self.slice,
                    );
                    if !inner.empty_result_set {
                        inner.sql = format!("SELECT COUNT(*) FROM ({}) subquery", inner.sql);
                    }
                    return inner;
                }
                compile_qualify_count(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    &self.qualify,
                    &self.qualify_exprs,
                    self.effective_ordering(),
                    self.reversed,
                    self.slice,
                    self.force_empty,
                )
            } else {
                compile_count_with_distinct_targets(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                )
            }
        }

        pub(crate) fn compile_exists_compiled(&self, dialect: Dialect) -> CompiledQuery {
            let groups = self.exists_groups();
            if matches!(*self.qualify, FilterNode::AlwaysTrue)
                && let Some(cached) = crate::plan_cache::compile_exists_cached(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &self.select_items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            {
                return cached;
            }
            if dialect == Dialect::Sqlite && self.find_sqlite_exists_error().is_some() {
                return Self::sqlite_sentinel_compiled();
            }
            if !matches!(*self.qualify, FilterNode::AlwaysTrue) {
                if self.distinct && self.slice.is_sliced() {
                    let (items, groups) = self.select_grouping(dialect, true);
                    return self.compile_filtered_window(
                        dialect,
                        &items,
                        &groups,
                        self.effective_ordering(),
                        self.reversed,
                        self.slice.compose(SliceSpec { start: 0, stop: Some(1) }),
                    );
                }
                compile_qualify_exists(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &self.filter,
                    &groups,
                    &self.having,
                    &self.qualify,
                    &self.qualify_exprs,
                    self.effective_ordering(),
                    self.reversed,
                    self.slice,
                    self.force_empty,
                )
            } else {
                compile_exists_with_distinct_targets(
                    &self.schema,
                    &self.joins,
                    dialect,
                    &self.select_items,
                    &self.filter,
                    &groups,
                    &self.having,
                    self.effective_ordering(),
                    self.reversed,
                    self.distinct,
                    &self.distinct_on,
                    self.slice,
                    self.force_empty,
                    self.for_update.as_ref(),
                )
            }
        }

        pub(crate) fn compile_aggregate_items_compiled<'a>(
            &'a self,
            py: Python<'_>,
            dialect: Dialect,
            items: &Bound<'_, PySequence>,
            elide_empty: bool,
        ) -> PyResult<(CompiledQuery, OpaqueValuesRef<'a>)> {
            let len = items.len()?;
            let mut owned_opaque: Option<Vec<Py<PyAny>>> = None;
            let mut parsed = Vec::with_capacity(len);
            for idx in 0..len {
                let entry = items.get_item(idx)?;
                let entry_tup = entry.cast::<PyTuple>()?;
                let kind_obj = entry_tup.get_item(0)?;
                let kind_str = kind_obj.cast::<PyString>()?.to_str()?;
                let payload = entry_tup.get_item(1)?;
                match kind_str {
                    "agg" => {
                        let agg_ref: PyRef<'_, NativeAgg> = payload.extract()?;
                        if agg_ref.opaque_values.is_empty() {
                            parsed.push(SelectItem::Agg(agg_ref.spec.clone()));
                        } else {
                            let opaque = owned_opaque.get_or_insert_with(|| {
                                self.opaque_values
                                    .iter()
                                    .map(|v| v.clone_ref(py))
                                    .collect()
                            });
                            let mut cloned = agg_ref.clone_with_py(py);
                            let offset = opaque.len();
                            rebase_opaque_agg(&mut cloned.spec, offset);
                            opaque.extend(cloned.opaque_values);
                            parsed.push(SelectItem::Agg(cloned.spec));
                        }
                    }
                    "expr" => {
                        let tup = payload.cast::<PyTuple>()?;
                        let alias: String = tup.get_item(0)?.extract()?;
                        let expr_ref: PyRef<'_, NativeExpr> = tup.get_item(1)?.extract()?;
                        if expr_ref.opaque_values.is_empty() {
                            parsed.push(SelectItem::Expr {
                                alias,
                                expr: expr_ref.expr.clone(),
                            });
                        } else {
                            let opaque = owned_opaque.get_or_insert_with(|| {
                                self.opaque_values
                                    .iter()
                                    .map(|v| v.clone_ref(py))
                                    .collect()
                            });
                            let mut cloned = expr_ref.clone_with_py(py);
                            let offset = opaque.len();
                            rebase_opaque_scalar(&mut cloned.expr, offset);
                            opaque.extend(cloned.opaque_values);
                            parsed.push(SelectItem::Expr {
                                alias,
                                expr: cloned.expr,
                            });
                        }
                    }
                    other => {
                        return Err(PyValueError::new_err(format!(
                            "unsupported aggregate item kind: {other}"
                        )))
                    }
                }
            }
            if let Some(cached) = crate::plan_cache::compile_aggregate_items_cached(
                &self.schema,
                &self.joins,
                dialect,
                &parsed,
                &self.filter,
                self.force_empty,
                elide_empty,
            ) {
                let opaque_ref = match owned_opaque {
                    Some(v) => OpaqueValuesRef::Owned(v),
                    None => OpaqueValuesRef::Borrowed(&self.opaque_values),
                };
                return Ok((cached, opaque_ref));
            }
            if dialect == Dialect::Sqlite
                && (find_sqlite_compile_error_in_conditions(&self.joins, &self.filter).is_some()
                    || find_sqlite_compile_error_in_select_items(&parsed).is_some())
            {
                let opaque_ref = match owned_opaque {
                    Some(v) => OpaqueValuesRef::Owned(v),
                    None => OpaqueValuesRef::Borrowed(&self.opaque_values),
                };
                return Ok((Self::sqlite_sentinel_compiled(), opaque_ref));
            }
            let compiled = compile_aggregate_items(
                &self.schema,
                &self.joins,
                dialect,
                &parsed,
                &self.filter,
                self.force_empty,
                elide_empty,
            );
            let opaque_ref = match owned_opaque {
                Some(v) => OpaqueValuesRef::Owned(v),
                None => OpaqueValuesRef::Borrowed(&self.opaque_values),
            };
            Ok((compiled, opaque_ref))
        }
    }

    pub(crate) enum OpaqueValuesRef<'a> {
        Borrowed(&'a [Py<PyAny>]),
        Owned(Vec<Py<PyAny>>),
    }

    impl OpaqueValuesRef<'_> {
        #[inline]
        pub(crate) fn as_slice(&self) -> &[Py<PyAny>] {
            match self {
                Self::Borrowed(s) => s,
                Self::Owned(v) => v.as_slice(),
            }
        }
    }

    #[pymethods]
    impl NativeQueryPlan {
        #[new]
        fn new(schema: &NativeSchema) -> Self {
            let select_items = schema
                .inner
                .default_columns
                .iter()
                .map(|c| SelectItem::Col(ColRef::base(c)))
                .collect();
            let unfiltered = Arc::new(FilterNode::AlwaysTrue);
            Self {
                join_history: JoinHistory::default(),
                schema: Arc::clone(&schema.inner),
                group_by_pk: schema.group_by_pk,
                joins: Arc::default(),
                select_items: Arc::new(select_items),
                filter: Arc::clone(&unfiltered),
                group_by: Vec::new(),
                having: Arc::clone(&unfiltered),
                qualify: unfiltered,
                qualify_exprs: Vec::new(),
                opaque_values: Vec::new(),
                order_by: Arc::default(),
                order_by_explicit: false,
                reversed: false,
                distinct: false,
                distinct_on: Vec::new(),
                slice: SliceSpec::default(),
                force_empty: false,
                for_update: None,
                unbound_outer_refs: Vec::new(),
            }
        }

        fn clone_plan(&self, py: Python<'_>) -> Self {
            self.clone_with_py(py)
        }

        fn bind_exists_outer_refs<'py>(
            &self,
            py: Python<'py>,
            schema: &crate::fast_filter::py_fast_filter::RustSchemaMeta,
            types: &crate::fast_filter::py_fast_filter::FastFilterTypes,
            annotations: &Bound<'py, PyDict>,
        ) -> PyResult<Option<(Self, Option<Bound<'py, PyDict>>)>> {
            if !schema.check_relations_fresh(py) {
                return Ok(None);
            }
            let mut ctx = crate::fast_filter::py_fast_filter::FilterBuildCtx::new_for_agg(
                py,
                schema,
                &[],
                types,
            );
            ctx.annotations = Some(annotations);
            let Some(mapping) = ctx.exists_outer_columns(self)? else {
                return Ok(None);
            };
            let mut plan = self.clone_with_py(py);
            if !crate::fast_filter::bind_outer_cols_in_filter(
                Arc::make_mut(&mut plan.filter),
                &mapping,
            ) {
                return Ok(None);
            }
            plan.unbound_outer_refs.clear();
            Ok(Some((plan, ctx.build_added_join_edges()?)))
        }

        fn has_opaque_params(&self) -> bool {
            !self.opaque_values.is_empty()
        }

        fn is_sliced(&self) -> bool {
            self.slice.is_sliced()
        }

        fn is_force_empty(&self) -> bool {
            self.force_empty
        }

        fn has_explicit_nonempty_ordering(&self) -> bool {
            self.order_by_explicit && !self.order_by.is_empty()
        }

        #[pyo3(signature = (other, op, lhs_mv_keys, rhs_mv_keys))]
        fn combine_plan(
            &self,
            py: Python<'_>,
            other: &NativeQueryPlan,
            op: &str,
            lhs_mv_keys: HashSet<String>,
            rhs_mv_keys: HashSet<String>,
        ) -> PyResult<(Self, HashMap<String, String>, Vec<String>)> {
            let bitwise_op = BitwiseOp::from_name(op)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported bitwise op: {op}")))?;

            let mut next = self.clone_with_py(py);
            let offset = next.opaque_values.len();

            let mut rhs_joins = other.joins.as_ref().clone();
            let mut lhs_filter = Arc::unwrap_or_clone(next.filter);
            let mut rhs_filter = other.filter.as_ref().clone();
            let mut rhs_order_by = Arc::clone(&other.order_by);
            if offset > 0 {
                for j in &mut rhs_joins {
                    if let Some(extra_on) = &mut j.extra_on {
                        rebase_opaque_node(extra_on, offset);
                    }
                }
                rebase_opaque_node(&mut rhs_filter, offset);
                for term in Arc::make_mut(&mut rhs_order_by) {
                    match &mut term.target {
                        OrderTarget::Expr(e) => rebase_opaque_scalar(e, offset),
                        OrderTarget::Agg(a) => rebase_opaque_agg(a, offset),
                        OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                    }
                }
            }
            next.opaque_values
                .extend(other.opaque_values.iter().map(|v| v.clone_ref(py)));

            let mut combined_joins = combine_joins(
                &next.joins,
                &lhs_filter,
                &rhs_joins,
                &rhs_filter,
                bitwise_op,
                &lhs_mv_keys,
                &rhs_mv_keys,
            );
            if !combined_joins.rhs_remap.is_empty() {
                rename_join_keys_in_filter(&mut rhs_filter, &combined_joins.rhs_remap, 0);
                rename_join_keys_in_order_terms(
                    Arc::make_mut(&mut rhs_order_by),
                    &combined_joins.rhs_remap,
                );
            }
            let mut xor_inner = Vec::new();
            match bitwise_op {
                BitwiseOp::And => {
                    rhs_filter.retain_trimmed_joins(&mut |key| {
                        next.join_history.split(key);
                        false
                    });
                    for join in &rhs_joins {
                        next.join_history.split(&join.fk_name);
                    }
                    lhs_filter.retain_trimmed_joins(&mut |key| {
                        self.joins.iter().any(|j| j.fk_name == key)
                            || !next.join_history.get(join_root(key)).split
                    });
                }
                BitwiseOp::Xor => {
                    lhs_filter.retain_trimmed_joins(&mut |key| {
                        if self.filter.join_strict(key) && !xor_inner.iter().any(|k| k == key) {
                            xor_inner.push(key.to_owned());
                        }
                        false
                    });
                    rhs_filter.retain_trimmed_joins(&mut |_| false);
                }
                BitwiseOp::Or => {
                    self.reuse_inner_joins(
                        other,
                        &rhs_filter,
                        &mut combined_joins,
                        &mut next.join_history,
                    );
                }
            }
            next.joins = Arc::new(combined_joins.joins);
            let mut combined = combine_filters(lhs_filter, rhs_filter, bitwise_op);
            for key in xor_inner {
                combined = FilterNode::TrimmedJoin {
                    key,
                    is_null: Some(false),
                    inner: Box::new(combined),
                };
            }

            next.filter = Arc::new(combined);
            if other.order_by_explicit && !rhs_order_by.is_empty() {
                next.order_by = rhs_order_by;
                next.order_by_explicit = true;
            }

            Ok((next, combined_joins.rhs_remap, combined_joins.promoted_keys))
        }

        #[pyo3(signature = (aggregate=false))]
        fn is_known_empty(&self, aggregate: bool) -> bool {
            self.force_empty
                || self.slice.is_empty()
                || if self.filter.needs_simplify() {
                    let filter = self.filter.as_ref().clone();
                    let simplified = if aggregate {
                        filter.simplify_for_aggregate(None)
                    } else {
                        filter.simplify()
                    };
                    matches!(simplified, FilterNode::AlwaysFalse)
                } else {
                    matches!(*self.filter, FilterNode::AlwaysFalse)
                }
                || if self.having.needs_simplify() {
                    matches!(self.having.as_ref().clone().simplify(), FilterNode::AlwaysFalse)
                } else {
                    matches!(*self.having, FilterNode::AlwaysFalse)
                }
                || if self.qualify.needs_simplify() {
                    matches!(self.qualify.as_ref().clone().simplify(), FilterNode::AlwaysFalse)
                } else {
                    matches!(*self.qualify, FilterNode::AlwaysFalse)
                }
        }

        fn order_by_aliases(&self) -> Vec<String> {
            self.effective_ordering()
                .iter()
                .filter_map(|t| match &t.target {
                    OrderTarget::Alias(a) => Some(a.clone()),
                    _ => None,
                })
                .collect()
        }

        fn distinct_on_aliases(&self) -> Vec<String> {
            self.distinct_on
                .iter()
                .filter_map(|t| match t {
                    DistinctOnTarget::Alias(a) => Some(a.clone()),
                    DistinctOnTarget::Col(_) => None,
                })
                .collect()
        }

        fn distinct_on_join_keys(&self) -> Vec<String> {
            self.distinct_on
                .iter()
                .filter_map(|t| match t {
                    DistinctOnTarget::Col(col_ref) => col_ref.join_key.clone(),
                    DistinctOnTarget::Alias(_) => None,
                })
                .collect()
        }

        fn rename_join_keys(&self, py: Python<'_>, mut remap: HashMap<String, String>) -> Self {
            let mut next = self.clone_with_py(py);
            if remap.is_empty() {
                return next;
            }
            self.filter.visit_trimmed_joins(&mut |key| {
                if !remap.contains_key(key)
                    && let Some((parent, field)) = key.rsplit_once("__")
                    && let Some(renamed) = remap.get(parent)
                {
                    remap.insert(key.to_owned(), format!("{renamed}__{field}"));
                }
            });
            for (key, _) in &mut next.join_history.0 {
                if let Some(new_key) = remap.get(key) {
                    key.clone_from(new_key);
                }
            }
            for join in Arc::make_mut(&mut next.joins) {
                rename_join_keys_in_join_spec(join, &remap);
            }
            rename_join_keys_in_filter(Arc::make_mut(&mut next.filter), &remap, 0);
            rename_join_keys_in_filter(Arc::make_mut(&mut next.having), &remap, 0);
            rename_join_keys_in_filter(Arc::make_mut(&mut next.qualify), &remap, 0);
            for (_, expr) in &mut next.qualify_exprs {
                rename_join_keys_in_scalar(expr, &remap, 0);
            }
            for item in Arc::make_mut(&mut next.select_items) {
                match item {
                    SelectItem::Col(col_ref) => rename_col_ref(col_ref, &remap),
                    SelectItem::Expr { expr, .. } => rename_join_keys_in_scalar(expr, &remap, 0),
                    SelectItem::Agg(agg) => rename_join_keys_in_agg(agg, &remap, 0),
                }
            }
            for term in &mut next.group_by {
                match term {
                    GroupByTerm::Col(col_ref) | GroupByTerm::PrimaryKey(col_ref) => {
                        rename_col_ref(col_ref, &remap)
                    }
                    GroupByTerm::Expr(expr) => rename_join_keys_in_scalar(expr, &remap, 0),
                }
            }
            if let Some(fu) = &mut next.for_update {
                for of_key in &mut fu.of_join_keys {
                    if let Some(jk) = of_key
                        && let Some(new_jk) = remap.get(jk.as_str())
                    {
                        *jk = new_jk.clone();
                    }
                }
            }
            next
        }

        fn is_ordered(&self) -> bool {
            self.force_empty || !self.effective_ordering().is_empty()
        }

        fn is_reversed(&self) -> bool {
            self.reversed
        }

        fn is_distinct(&self) -> bool {
            self.distinct
        }

        fn has_distinct_on(&self) -> bool {
            !self.distinct_on.is_empty()
        }

        fn has_for_update(&self) -> bool {
            self.for_update.is_some()
        }

        fn has_trimmed_join(&self, key: &str) -> bool {
            self.filter.has_trimmed_join(key)
        }

        fn has_joins(&self) -> bool {
            !self.joins.is_empty()
        }

        fn has_group_by(&self) -> bool {
            !self.group_by.is_empty()
        }

        fn has_simple_group_projection(&self) -> bool {
            fn aggregate_or_literal(expr: &ScalarExpr) -> bool {
                match expr {
                    ScalarExpr::Agg(_) | ScalarExpr::Lit(_) => true,
                    ScalarExpr::Coalesce(args) => args.iter().all(aggregate_or_literal),
                    ScalarExpr::Neg(arg)
                    | ScalarExpr::CastNumeric(arg)
                    | ScalarExpr::Unaliased(arg) => aggregate_or_literal(arg),
                    ScalarExpr::BinOp { left, right, .. } => {
                        aggregate_or_literal(left) && aggregate_or_literal(right)
                    }
                    ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
                        CoverageExtExpr::PgTypeCast { expr, .. } => aggregate_or_literal(expr),
                        _ => false,
                    },
                    _ => false,
                }
            }

            matches!(*self.having, FilterNode::AlwaysTrue)
                && self.select_items.iter().all(|item| match item {
                    SelectItem::Col(_) | SelectItem::Agg(_) => true,
                    SelectItem::Expr { expr, .. } => {
                        aggregate_or_literal(expr)
                            || (expr.subquery_depth() == 0
                                && self.group_by.iter().any(
                                    |term| matches!(term, GroupByTerm::Expr(group) if group == expr),
                                ))
                    }
                })
        }

        fn qualify_matches_all(&self) -> bool {
            self.has_qualify()
                && self.qualify.needs_simplify()
                && matches!(self.qualify.as_ref().clone().simplify(), FilterNode::AlwaysTrue)
                && !self.is_known_empty(false)
        }

        fn has_qualify(&self) -> bool {
            !matches!(*self.qualify, FilterNode::AlwaysTrue)
        }

        fn has_filters(&self) -> bool {
            self.force_empty
                || !matches!(*self.filter, FilterNode::AlwaysTrue)
                || !matches!(*self.having, FilterNode::AlwaysTrue)
                || !matches!(*self.qualify, FilterNode::AlwaysTrue)
        }

        fn subquery_depth(&self) -> usize {
            self.filter.subquery_depth().max(self.subquery_depth_outside_where())
        }

        fn subquery_depth_outside_where(&self) -> usize {
            let mut depth = self.having.subquery_depth().max(self.qualify.subquery_depth());
            for (_, q_expr) in &self.qualify_exprs {
                depth = depth.max(q_expr.subquery_depth());
            }
            for join in self.joins.iter() {
                if let Some(cond) = &join.extra_on {
                    depth = depth.max(cond.subquery_depth());
                }
            }
            for item in self.select_items.iter() {
                let d = match item {
                    SelectItem::Col(_) => 0,
                    SelectItem::Expr { expr, .. } => expr.subquery_depth(),
                    SelectItem::Agg(agg) => agg.subquery_depth(),
                };
                depth = depth.max(d);
            }
            for term in &self.group_by {
                if let GroupByTerm::Expr(e) = term {
                    depth = depth.max(e.subquery_depth());
                }
            }
            for term in self.order_by.iter() {
                let d = match &term.target {
                    OrderTarget::Expr(e) => e.subquery_depth(),
                    OrderTarget::Agg(a) => a.subquery_depth(),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => 0,
                };
                depth = depth.max(d);
            }
            depth
        }

        fn has_subquery(&self) -> bool {
            self.subquery_depth() > 0
        }

        fn has_json_object(&self) -> bool {
            self.filter.contains_json_object()
                || self.having.contains_json_object()
                || self.qualify.contains_json_object()
                || self
                    .qualify_exprs
                    .iter()
                    .any(|(_, e)| e.contains_json_object())
                || self
                    .joins
                    .iter()
                    .any(|j| j.extra_on.as_ref().is_some_and(FilterNode::contains_json_object))
                || self.select_items.iter().any(|item| match item {
                    SelectItem::Col(_) => false,
                    SelectItem::Expr { expr, .. } => expr.contains_json_object(),
                    SelectItem::Agg(agg) => agg.contains_json_object(),
                })
                || self.group_by.iter().any(|t| match t {
                    GroupByTerm::Col(_) | GroupByTerm::PrimaryKey(_) => false,
                    GroupByTerm::Expr(e) => e.contains_json_object(),
                })
                || self.effective_ordering().iter().any(|t| match &t.target {
                    OrderTarget::Expr(e) => e.contains_json_object(),
                    OrderTarget::Agg(a) => a.contains_json_object(),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => false,
                })
        }

        fn window_feature_flags(&self) -> (bool, bool, bool) {
            let (a0, a1, a2) = plan_window_flags(
                &self.select_items,
                &self.filter,
                &self.having,
                self.effective_ordering(),
            );
            let (b0, b1, b2) = qualify_window_flags(&self.qualify, &self.qualify_exprs);
            (a0 || b0, a1 || b1, a2 || b2)
        }

        fn uuid_feature_flags(&self) -> (bool, bool, bool) {
            crate::coverage_ext::uuid_flags(self.function_flags(true, true))
        }

        fn simple_count_flags(&self) -> Option<u8> {
            if self.distinct || !self.distinct_on.is_empty() || self.slice.is_sliced() || !self.group_by.is_empty() {
                return None;
            }
            Some(self.function_flags(true, true))
        }

        fn exists_function_flags(&self) -> u8 {
            self.function_flags(self.distinct && self.slice.is_sliced(), false)
        }

        #[pyo3(signature = (include_select=true, include_ordering=true))]
        fn function_flags(&self, include_select: bool, include_ordering: bool) -> u8 {
            let mut flags = crate::coverage_ext::function_flags_in_filter(&self.having);
            flags |= crate::coverage_ext::function_flags_in_filter(&self.qualify);
            for (_, e) in &self.qualify_exprs {
                flags |= crate::coverage_ext::function_flags_in_scalar(e);
            }
            for j in self.joins.iter() {
                if let Some(eo) = &j.extra_on {
                    flags |= crate::coverage_ext::function_flags_in_filter(eo);
                }
            }
            if flags & crate::coverage_ext::FUNCTION_ANY_VALUE != 0 && self.is_known_empty(false) {
                flags &= !crate::coverage_ext::FUNCTION_ANY_VALUE;
            }
            flags |= crate::coverage_ext::function_flags_in_filter(&self.filter);
            for t in &self.group_by {
                if let GroupByTerm::Expr(e) = t {
                    flags |= crate::coverage_ext::function_flags_in_scalar(e);
                }
            }
            if include_select {
                for item in self.select_items.iter() {
                    match item {
                        SelectItem::Col(_) => {}
                        SelectItem::Expr { expr, .. } => {
                            flags |= crate::coverage_ext::function_flags_in_scalar(expr);
                        }
                        SelectItem::Agg(agg) => {
                            flags |= crate::coverage_ext::function_flags_in_agg(agg);
                        }
                    }
                }
            }
            if !include_ordering {
                return flags;
            }
            for t in self.effective_ordering() {
                match &t.target {
                    OrderTarget::Expr(e) => {
                        flags |= crate::coverage_ext::function_flags_in_scalar(e);
                    }
                    OrderTarget::Agg(a) => {
                        flags |= crate::coverage_ext::function_flags_in_agg(a);
                    }
                    OrderTarget::Alias(name) if !include_select => {
                        for item in self.select_items.iter() {
                            match item {
                                SelectItem::Expr { alias, expr } if alias == name => {
                                    flags |= crate::coverage_ext::function_flags_in_scalar(expr);
                                }
                                SelectItem::Agg(agg) if &agg.alias == name => {
                                    flags |= crate::coverage_ext::function_flags_in_agg(agg);
                                }
                                _ => {}
                            }
                        }
                    }
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
            flags
        }

        fn with_pg_legacy_uuid4(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            crate::coverage_ext::rewrite_uuid4_pg_legacy_in_filter(Arc::make_mut(&mut next.filter));
            crate::coverage_ext::rewrite_uuid4_pg_legacy_in_filter(Arc::make_mut(&mut next.having));
            crate::coverage_ext::rewrite_uuid4_pg_legacy_in_filter(Arc::make_mut(&mut next.qualify));
            for (_, e) in &mut next.qualify_exprs {
                crate::coverage_ext::rewrite_uuid4_pg_legacy_in_scalar(e);
            }
            for j in Arc::make_mut(&mut next.joins) {
                if let Some(eo) = &mut j.extra_on {
                    crate::coverage_ext::rewrite_uuid4_pg_legacy_in_filter(eo);
                }
            }
            for item in Arc::make_mut(&mut next.select_items) {
                match item {
                    SelectItem::Col(_) => {}
                    SelectItem::Expr { expr, .. } => {
                        crate::coverage_ext::rewrite_uuid4_pg_legacy_in_scalar(expr);
                    }
                    SelectItem::Agg(agg) => {
                        crate::coverage_ext::rewrite_uuid4_pg_legacy_in_agg(agg);
                    }
                }
            }
            for t in &mut next.group_by {
                if let GroupByTerm::Expr(e) = t {
                    crate::coverage_ext::rewrite_uuid4_pg_legacy_in_scalar(e);
                }
            }
            for t in Arc::make_mut(&mut next.order_by) {
                match &mut t.target {
                    OrderTarget::Expr(e) => {
                        crate::coverage_ext::rewrite_uuid4_pg_legacy_in_scalar(e);
                    }
                    OrderTarget::Agg(a) => {
                        crate::coverage_ext::rewrite_uuid4_pg_legacy_in_agg(a);
                    }
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
            next
        }

        fn effective_order_refs(&self) -> Vec<(Option<String>, String)> {
            self.effective_ordering()
                .iter()
                .chain(self.distinct_group_ordering())
                .filter_map(|term| match &term.target {
                    OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => {
                        Some((cref.join_key.clone(), cref.col.clone()))
                    }
                    OrderTarget::Alias(a) => Some((None, a.clone())),
                    OrderTarget::Expr(_) | OrderTarget::Agg(_) => None,
                })
                .collect()
        }

        fn with_empty(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            if !next.force_empty {
                next.add_filter(FilterNode::AlwaysFalse);
            }
            next.force_empty = true;
            next
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (fk_name, fk_col, target_table, target_pk_col, fk_nullable, target_columns, parent_join_key=None, extra_on=None))]
        fn with_join(
            &self,
            py: Python<'_>,
            fk_name: String,
            fk_col: String,
            target_table: String,
            target_pk_col: String,
            fk_nullable: bool,
            target_columns: Vec<(String, bool)>,
            parent_join_key: Option<String>,
            extra_on: Option<&NativeFilter>,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            if next.joins.iter().any(|j| j.fk_name == fk_name) {
                return next;
            }
            let alias = format!("j{}", next.joins.len() + 1);
            let mut target_nullable_by_col = HashMap::with_capacity(target_columns.len());
            for (col, nullable) in target_columns {
                target_nullable_by_col.insert(col, nullable);
            }
            let extra_on_node = extra_on.map(|f| {
                let mut cloned = f.clone_with_py(py);
                let offset = next.opaque_values.len();
                rebase_opaque_node(&mut cloned.node, offset);
                next.opaque_values.extend(cloned.opaque_values);
                cloned.node
            });
            next.add_join(JoinSpec {
                fk_name,
                parent_join_key,
                fk_col,
                target_table,
                target_alias: alias,
                target_pk_col,
                fk_nullable,
                target_nullable_by_col,
                extra_on: extra_on_node,
            });
            next
        }

        fn needs_filter_alias(&self, expr: &NativeFilter, negate: bool) -> bool {
            self.needs_separate_alias(&expr.node, negate)
        }

        #[pyo3(signature = (expr, negate, *, prepend=false))]
        fn with_filter(
            &self,
            py: Python<'_>,
            expr: &NativeFilter,
            negate: bool,
            prepend: bool,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            let mut added = expr.clone_with_py(py);
            let offset = next.opaque_values.len();
            rebase_opaque_node(&mut added.node, offset);
            next.opaque_values.extend(added.opaque_values);
            let node = if negate {
                FilterNode::Not(Box::new(added.node))
            } else {
                added.node
            };
            if prepend && !matches!(*next.filter, FilterNode::AlwaysTrue) {
                next.filter = Arc::new(FilterNode::And(
                    Box::new(node),
                    Box::new(next.filter.as_ref().clone()),
                ));
            } else {
                next.add_filter(node);
            }
            next
        }

        #[pyo3(signature = (join_key, col, val, negate))]
        fn with_simple_eq_filter(
            &self,
            py: Python<'_>,
            join_key: Option<String>,
            col: String,
            val: &Bound<'_, PyAny>,
            negate: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let lookup = if val.is_none() {
                Lookup::IsNull(true)
            } else {
                let param = py_to_sql_param(val, &mut next.opaque_values)?;
                Lookup::Exact(param)
            };
            let atom = FilterNode::Atom {
                col_ref: ColRef { join_key, col },
                lookup,
            };
            let node = if negate {
                FilterNode::Not(Box::new(atom))
            } else {
                atom
            };
            next.add_filter(node);
            Ok(next)
        }

        #[pyo3(signature = (join_key, col, val, clear_ordering, limit))]
        fn with_exact_get(
            &self,
            py: Python<'_>,
            join_key: Option<String>,
            col: String,
            val: &Bound<'_, PyAny>,
            clear_ordering: bool,
            limit: usize,
        ) -> PyResult<Self> {
            let mut next = self.with_simple_eq_filter(py, join_key, col, val, false)?;
            if clear_ordering {
                next.order_by = Default::default();
                next.order_by_explicit = true;
            }
            next.apply_slice(0, Some(limit));
            Ok(next)
        }

        #[pyo3(signature = (join_key, col, op, val, negate))]
        fn with_simple_atom_filter(
            &self,
            py: Python<'_>,
            join_key: Option<String>,
            col: String,
            op: &str,
            val: &Bound<'_, PyAny>,
            negate: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let lookup = build_simple_lookup(op, val, &mut next.opaque_values)?;
            let atom = FilterNode::Atom {
                col_ref: ColRef { join_key, col },
                lookup,
            };
            let node = if negate {
                FilterNode::Not(Box::new(atom))
            } else {
                atom
            };
            next.add_filter(node);
            Ok(next)
        }

        #[pyo3(signature = (atoms, negate))]
        fn with_simple_atoms_filter(
            &self,
            py: Python<'_>,
            atoms: &Bound<'_, PyList>,
            negate: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let mut combined: Option<FilterNode> = None;
            for item in atoms.iter() {
                let tup = item.cast::<PyTuple>()?;
                let join_key: Option<String> = tup.get_item(0)?.extract()?;
                let col: String = tup.get_item(1)?.extract()?;
                let op_item = tup.get_item(2)?;
                let op: &str = op_item.extract()?;
                let val = tup.get_item(3)?;
                let lookup = build_simple_lookup(op, &val, &mut next.opaque_values)?;
                let atom = FilterNode::Atom {
                    col_ref: ColRef { join_key, col },
                    lookup,
                };
                combined = Some(match combined {
                    None => atom,
                    Some(acc) => FilterNode::And(Box::new(acc), Box::new(atom)),
                });
            }
            if let Some(conj) = combined {
                let node = if negate {
                    FilterNode::Not(Box::new(conj))
                } else {
                    conj
                };
                next.filter = append_predicate(next.filter, node);
            }
            Ok(next)
        }

        #[allow(clippy::too_many_arguments)]
        #[pyo3(signature = (fk_name, fk_col, target_table, target_pk_col, fk_nullable, target_columns, parent_join_key, atom_col, op, val, negate))]
        fn with_join_and_simple_atom(
            &self,
            py: Python<'_>,
            fk_name: String,
            fk_col: String,
            target_table: String,
            target_pk_col: String,
            fk_nullable: bool,
            target_columns: Vec<(String, bool)>,
            parent_join_key: Option<String>,
            atom_col: String,
            op: &str,
            val: &Bound<'_, PyAny>,
            negate: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            if !next.joins.iter().any(|j| j.fk_name == fk_name) {
                let alias = format!("j{}", next.joins.len() + 1);
                let mut target_nullable_by_col = HashMap::with_capacity(target_columns.len());
                for (col, nullable) in target_columns {
                    target_nullable_by_col.insert(col, nullable);
                }
                next.add_join(JoinSpec {
                    fk_name: fk_name.clone(),
                    parent_join_key,
                    fk_col,
                    target_table,
                    target_alias: alias,
                    target_pk_col,
                    fk_nullable,
                    target_nullable_by_col,
                    extra_on: None,
                });
            }
            let lookup = build_simple_lookup(op, val, &mut next.opaque_values)?;
            let atom = FilterNode::Atom {
                col_ref: ColRef {
                    join_key: Some(fk_name),
                    col: atom_col,
                },
                lookup,
            };
            let node = if negate {
                FilterNode::Not(Box::new(atom))
            } else {
                atom
            };
            next.add_filter(node);
            Ok(next)
        }

        #[pyo3(signature = (joins, atoms, negate))]
        fn with_joins_and_simple_atoms(
            &self,
            py: Python<'_>,
            joins: &Bound<'_, PyList>,
            atoms: &Bound<'_, PyList>,
            negate: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            for j_item in joins.iter() {
                let tup = j_item.cast::<PyTuple>()?;
                let fk_name: String = tup.get_item(0)?.extract()?;
                if next.joins.iter().any(|j| j.fk_name == fk_name) {
                    continue;
                }
                let fk_col: String = tup.get_item(1)?.extract()?;
                let target_table: String = tup.get_item(2)?.extract()?;
                let target_pk_col: String = tup.get_item(3)?.extract()?;
                let fk_nullable: bool = tup.get_item(4)?.extract()?;
                let target_columns: Vec<(String, bool)> = tup.get_item(5)?.extract()?;
                let parent_join_key: Option<String> = tup.get_item(6)?.extract()?;
                let alias = format!("j{}", next.joins.len() + 1);
                let mut target_nullable_by_col = HashMap::with_capacity(target_columns.len());
                for (col, nullable) in target_columns {
                    target_nullable_by_col.insert(col, nullable);
                }
                next.add_join(JoinSpec {
                    fk_name,
                    parent_join_key,
                    fk_col,
                    target_table,
                    target_alias: alias,
                    target_pk_col,
                    fk_nullable,
                    target_nullable_by_col,
                    extra_on: None,
                });
            }
            let mut combined: Option<FilterNode> = None;
            for item in atoms.iter() {
                let tup = item.cast::<PyTuple>()?;
                let join_key: Option<String> = tup.get_item(0)?.extract()?;
                let col: String = tup.get_item(1)?.extract()?;
                let op_item = tup.get_item(2)?;
                let op: &str = op_item.extract()?;
                let val = tup.get_item(3)?;
                let lookup = build_simple_lookup(op, &val, &mut next.opaque_values)?;
                let atom = FilterNode::Atom {
                    col_ref: ColRef { join_key, col },
                    lookup,
                };
                combined = Some(match combined {
                    None => atom,
                    Some(acc) => FilterNode::And(Box::new(acc), Box::new(atom)),
                });
            }
            if let Some(conj) = combined {
                let node = if negate {
                    FilterNode::Not(Box::new(conj))
                } else {
                    conj
                };
                next.filter = append_predicate(next.filter, node);
            }
            Ok(next)
        }

        #[allow(clippy::too_many_arguments, clippy::type_complexity)]
        #[pyo3(signature = (rust_schema, args, kwargs, negate, types, annotations=None, existing_mv=None, sticky_mv=None))]
        fn apply_filter_fast<'py>(
            &self,
            py: Python<'py>,
            rust_schema: &crate::fast_filter::py_fast_filter::RustSchemaMeta,
            args: &Bound<'py, PyAny>,
            kwargs: &Bound<'py, PyAny>,
            negate: bool,
            types: &crate::fast_filter::py_fast_filter::FastFilterTypes,
            annotations: Option<&Bound<'py, PyDict>>,
            existing_mv: Option<&Bound<'py, PyAny>>,
            sticky_mv: Option<&Bound<'py, PyAny>>,
        ) -> PyResult<
            Option<(
                Option<Self>,
                Option<Bound<'py, PyDict>>,
                Option<Bound<'py, pyo3::types::PyFrozenSet>>,
                Option<Bound<'py, pyo3::types::PyFrozenSet>>,
                bool,
                bool,
                Option<Bound<'py, PyTuple>>,
                Option<Bound<'py, PyDict>>,
            )>,
        > {
            let Some(out) = crate::fast_filter::py_fast_filter::apply_filter_fast_plan(
                py,
                &self.joins,
                self.opaque_values.len(),
                rust_schema,
                args,
                kwargs,
                negate,
                types,
                annotations,
                existing_mv,
                sticky_mv,
            )?
            else {
                return Ok(None);
            };
            let Some(node) = out.filter_node else {
                return Ok(Some((None, None, None, None, false, false, None, None)));
            };
            if self.needs_separate_alias(&node, false) {
                return Ok(None);
            }
            let has_outer_ref = !out.unbound_outer_refs.is_empty();
            let mut next = self.clone_with_py(py);
            for join in out.added_joins {
                next.add_join(join);
            }
            if !out.new_opaque_values.is_empty() {
                next.opaque_values.extend(out.new_opaque_values);
            }
            if has_outer_ref {
                next.unbound_outer_refs.extend(out.unbound_outer_refs);
            }
            next.add_filter(node);
            Ok(Some((
                Some(next),
                out.added_join_edges,
                out.added_mv_entries,
                out.subquery_dbs,
                has_outer_ref,
                out.has_window,
                out.snap_args,
                out.snap_kwargs,
            )))
        }

        fn with_having(&self, py: Python<'_>, expr: &NativeFilter, negate: bool) -> Self {
            let mut next = self.clone_with_py(py);
            let mut added = expr.clone_with_py(py);
            let offset = next.opaque_values.len();
            rebase_opaque_node(&mut added.node, offset);
            next.opaque_values.extend(added.opaque_values);
            let node = if negate {
                FilterNode::Not(Box::new(added.node))
            } else {
                added.node
            };
            next.having = append_predicate(next.having, node);
            next
        }

        fn with_qualify(
            &self,
            py: Python<'_>,
            expr: &NativeFilter,
            negate: bool,
            extra_exprs: Vec<(String, PyRef<'_, NativeExpr>)>,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            let mut added = expr.clone_with_py(py);
            let offset = next.opaque_values.len();
            rebase_opaque_node(&mut added.node, offset);
            next.opaque_values.extend(added.opaque_values);
            for (alias, e_ref) in extra_exprs {
                if next.qualify_exprs.iter().any(|(a, _)| a == &alias) {
                    continue;
                }
                let mut cloned = e_ref.clone_with_py(py);
                let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                remap_opaque_scalar(&mut cloned.expr, &map);
                next.qualify_exprs.push((alias, cloned.expr));
            }
            let node = if negate {
                FilterNode::Not(Box::new(added.node))
            } else {
                added.node
            };
            next.qualify = append_predicate(next.qualify, node);
            next
        }

        fn with_group_by(&self, py: Python<'_>, cols: Vec<(Option<String>, String)>) -> Self {
            let mut next = self.clone_with_py(py);
            next.group_by = cols
                .into_iter()
                .map(|(join_key, col)| self.column_group(ColRef { join_key, col }))
                .collect();
            next
        }

        fn has_ungrouped_ordering_expression(&self) -> bool {
            self.effective_ordering().iter().any(|term| {
                let OrderTarget::Expr(expr) = &term.target else {
                    return false;
                };
                !expr.contains_agg()
                    && !matches!(expr, ScalarExpr::Lit(_))
                    && !self
                        .group_by
                        .iter()
                        .any(|group| matches!(group, GroupByTerm::Expr(e) if e == expr))
                    && !can_group_ordering(expr)
            })
        }

        #[pyo3(signature = (has_order_by_wrapper=false))]
        fn with_ordering_columns_in_group_by(
            &self,
            py: Python<'_>,
            has_order_by_wrapper: bool,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            let ordering = self.effective_ordering();
            let mut retain_ordering = has_order_by_wrapper;
            for term in ordering {
                if let OrderTarget::Col(col) | OrderTarget::FixedCol(col) = &term.target {
                    let group = self.column_group(col.clone());
                    if !next.group_by.contains(&group) {
                        next.group_by.push(group);
                        retain_ordering = true;
                    }
                } else {
                    retain_ordering = true;
                    if let OrderTarget::Expr(expr) = &term.target {
                        if crate::compiler::groupable_projection(expr) {
                            let group = GroupByTerm::Expr(expr.clone());
                            if !next.group_by.contains(&group) {
                                next.group_by.push(group);
                            }
                        } else if expr.contains_agg() {
                            let mut columns = Vec::new();
                            expr.collect_ungrouped_col_refs(&mut columns);
                            for col in columns {
                                let group = self.column_group(col);
                                if !next.group_by.contains(&group) {
                                    next.group_by.push(group);
                                }
                            }
                        }
                    }
                }
            }
            if next.distinct && retain_ordering && !next.slice.is_sliced() {
                Arc::make_mut(&mut next.select_items)
                    .extend(collect_distinct_extra_select(&self.select_items, ordering));
            }
            next
        }

        fn with_group_by_items(
            &self,
            py: Python<'_>,
            items: Vec<(String, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let mut parsed = Vec::with_capacity(items.len());
            for (kind, payload) in items {
                match kind.as_str() {
                    "col" | "pk" => {
                        let (join_key, col): (Option<String>, String) = payload.extract()?;
                        let col = ColRef { join_key, col };
                        parsed.push(if kind == "pk" {
                            GroupByTerm::PrimaryKey(col)
                        } else {
                            self.column_group(col)
                        });
                    }
                    "expr" => {
                        let expr_ref: PyRef<'_, NativeExpr> = payload.extract()?;
                        if crate::compiler::is_random_projection(&expr_ref.expr) {
                            continue;
                        }
                        let mut cloned = expr_ref.clone_with_py(py);
                        let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                        remap_opaque_scalar(&mut cloned.expr, &map);
                        if let ScalarExpr::Col(col) = &cloned.expr
                            && self.group_by_pk
                            && col.join_key.is_none()
                            && col.col == self.schema.pk_column
                        {
                            parsed.push(GroupByTerm::PrimaryKey(col.clone()));
                        } else {
                            parsed.push(GroupByTerm::Expr(cloned.expr));
                        }
                    }
                    other => {
                        return Err(PyValueError::new_err(format!(
                            "unsupported group_by item kind: {other}"
                        )))
                    }
                }
            }
            fn add_having_expressions(node: &FilterNode, terms: &mut Vec<GroupByTerm>) {
                match node {
                    FilterNode::And(a, b) | FilterNode::Or(a, b) => {
                        add_having_expressions(a, terms);
                        add_having_expressions(b, terms);
                    }
                    FilterNode::Xor(nodes) => {
                        for node in nodes {
                            add_having_expressions(node, terms);
                        }
                    }
                    FilterNode::Not(inner) => add_having_expressions(inner, terms),
                    FilterNode::ExprCmp { lhs, rhs, .. } => {
                        for expr in std::iter::once(lhs).chain(rhs) {
                            if expr.contains_subquery() && crate::compiler::groupable_projection(expr)
                                && !terms.iter().any(|t| matches!(t, GroupByTerm::Expr(e) if e == expr))
                            {
                                terms.push(GroupByTerm::Expr(expr.clone()));
                            }
                        }
                    }
                    _ => {}
                }
            }
            if !parsed.is_empty() {
                add_having_expressions(&next.having, &mut parsed);
            }
            next.group_by = parsed;
            Ok(next)
        }

        fn with_default_ordering(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.order_by = Arc::default();
            next.order_by_explicit = false;
            next
        }

        #[pyo3(signature = (join_key, col, descending))]
        fn with_column_order(
            &self,
            py: Python<'_>,
            join_key: Option<String>,
            col: String,
            descending: bool,
        ) -> Self {
            self.with_order_by(py, vec![(join_key, col, descending)])
        }

        fn with_order_by(&self, py: Python<'_>, terms: Vec<(Option<String>, String, bool)>) -> Self {
            let mut next = self.clone_with_py(py);
            next.order_by = terms
                .into_iter()
                .map(|(join_key, col, descending)| OrderTerm {
                    target: OrderTarget::Col(ColRef { join_key, col }),
                    descending,
                    nulls_first: None,
                })
                .collect();
            next.order_by_explicit = true;
            next
        }

        fn has_projected_default_ordering(&self) -> bool {
            !self.order_by_explicit && !self.order_by.is_empty()
        }

        #[pyo3(signature = (items, *, explicit=true))]
        fn with_order_by_items(
            &self,
            py: Python<'_>,
            items: Vec<Bound<'_, PyTuple>>,
            explicit: bool,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let mut terms = Vec::with_capacity(items.len());
            for item in items {
                let item_len = item.len();
                if item_len != 3 && item_len != 4 {
                    return Err(PyValueError::new_err(
                        "order_by item must be a 3-tuple or 4-tuple",
                    ));
                }
                let kind: String = item.get_item(0)?.extract()?;
                let payload = item.get_item(1)?;
                let descending: bool = item.get_item(2)?.extract()?;
                let nulls_first: Option<bool> = if item_len == 4 {
                    item.get_item(3)?.extract()?
                } else {
                    None
                };
                let target = match kind.as_str() {
                    "col" | "fixed_col" => {
                        let (join_key, col): (Option<String>, String) = payload.extract()?;
                        let col = ColRef { join_key, col };
                        if kind == "fixed_col" {
                            OrderTarget::FixedCol(col)
                        } else {
                            OrderTarget::Col(col)
                        }
                    }
                    "alias" => OrderTarget::Alias(payload.extract::<String>()?),
                    "literal" => {
                        let param = if payload.is_none() {
                            SqlParam::Null
                        } else {
                            let idx = next.opaque_values.len();
                            next.opaque_values.push(payload.unbind());
                            SqlParam::OrderLiteral(idx)
                        };
                        OrderTarget::Expr(ScalarExpr::Lit(param))
                    }
                    "expr" => {
                        let e_ref: PyRef<'_, NativeExpr> = payload.extract()?;
                        let mut cloned = e_ref.clone_with_py(py);
                        let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                        remap_opaque_scalar(&mut cloned.expr, &map);
                        OrderTarget::Expr(cloned.expr)
                    }
                    "agg" => {
                        let a_ref: PyRef<'_, NativeAgg> = payload.extract()?;
                        let mut cloned = a_ref.clone_with_py(py);
                        let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                        remap_opaque_agg(&mut cloned.spec, &map);
                        OrderTarget::Agg(cloned.spec)
                    }
                    other => {
                        return Err(PyValueError::new_err(format!(
                            "unsupported order target: {other}"
                        )))
                    }
                };
                terms.push(OrderTerm {
                    target,
                    descending,
                    nulls_first,
                });
            }
            next.order_by = terms.into();
            next.order_by_explicit = explicit;
            Ok(next)
        }

        fn with_reversed(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.reversed = !next.reversed;
            next
        }

        fn with_distinct(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.distinct = true;
            next.distinct_on.clear();
            next
        }

        fn with_distinct_on(&self, py: Python<'_>, cols: Vec<(Option<String>, String)>) -> Self {
            let mut next = self.clone_with_py(py);
            next.distinct = true;
            next.distinct_on = cols
                .into_iter()
                .map(|(join_key, col)| DistinctOnTarget::Col(ColRef { join_key, col }))
                .collect();
            next
        }

        fn with_distinct_on_targets(
            &self,
            py: Python<'_>,
            targets: Vec<(String, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            next.distinct = true;
            let mut out = Vec::with_capacity(targets.len());
            for (kind, payload) in targets {
                match kind.as_str() {
                    "col" => {
                        let (join_key, col): (Option<String>, String) = payload.extract()?;
                        out.push(DistinctOnTarget::Col(ColRef { join_key, col }));
                    }
                    "alias" => {
                        let alias: String = payload.extract()?;
                        out.push(DistinctOnTarget::Alias(alias));
                    }
                    other => {
                        return Err(PyValueError::new_err(format!(
                            "unsupported distinct_on target: {other}"
                        )))
                    }
                }
            }
            next.distinct_on = out;
            Ok(next)
        }

        fn with_for_update(
            &self,
            py: Python<'_>,
            nowait: bool,
            skip_locked: bool,
            no_key: bool,
            of_join_keys: Vec<Option<String>>,
        ) -> Self {
            let mut next = self.clone_with_py(py);
            next.for_update = Some(SelectForUpdateSpec {
                nowait,
                skip_locked,
                no_key,
                of_join_keys,
            });
            next
        }

        fn with_local_column(&self, py: Python<'_>, col: String) -> Self {
            let mut next = self.clone_with_py(py);
            next.set_projection(vec![SelectItem::Col(ColRef { join_key: None, col })]);
            next
        }

        fn with_select_columns(&self, py: Python<'_>, columns: Vec<(Option<String>, String)>) -> Self {
            let mut next = self.clone_with_py(py);
            let items = columns
                .into_iter()
                .map(|(join_key, col)| SelectItem::Col(ColRef { join_key, col }))
                .collect();
            next.set_projection(items);
            next
        }

        fn with_debug_select_items(
            &self,
            py: Python<'_>,
            items: Vec<(String, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut next = self.with_select_items(py, items)?;
            crate::compiler::use_table_qualifiers(
                &next.schema.table,
                Arc::make_mut(&mut next.joins).as_mut_slice(),
            );
            Ok(next)
        }

        fn with_select_items(
            &self,
            py: Python<'_>,
            items: Vec<(String, Bound<'_, PyAny>)>,
        ) -> PyResult<Self> {
            let mut next = self.clone_with_py(py);
            let mut parsed = Vec::with_capacity(items.len());
            for (kind, payload) in items {
                match kind.as_str() {
                    "col" => {
                        let (jk, col): (Option<String>, String) = payload.extract()?;
                        parsed.push(SelectItem::Col(ColRef { join_key: jk, col }));
                    }
                    "expr" => {
                        let tup = payload.cast::<PyTuple>()?;
                        let alias: String = tup.get_item(0)?.extract()?;
                        let expr_ref: PyRef<'_, NativeExpr> = tup.get_item(1)?.extract()?;
                        let mut cloned = expr_ref.clone_with_py(py);
                        let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                        remap_opaque_scalar(&mut cloned.expr, &map);
                        parsed.push(SelectItem::Expr {
                            alias,
                            expr: cloned.expr,
                        });
                    }
                    "agg" => {
                        let agg_ref: PyRef<'_, NativeAgg> = payload.extract()?;
                        let mut cloned = agg_ref.clone_with_py(py);
                        let map = merge_opaque_values(&mut next.opaque_values, cloned.opaque_values);
                        remap_opaque_agg(&mut cloned.spec, &map);
                        parsed.push(SelectItem::Agg(cloned.spec));
                    }
                    other => {
                        return Err(PyValueError::new_err(format!(
                            "unsupported select item kind: {other}"
                        )))
                    }
                }
            }
            next.set_projection(parsed);
            Ok(next)
        }

        fn with_slice(&self, py: Python<'_>, start: Option<usize>, stop: Option<usize>) -> Self {
            let mut next = self.clone_with_py(py);
            next.apply_slice(start.unwrap_or(0), stop);
            next
        }

        fn compile_select<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite
                && let Some(err) = self.find_sqlite_compile_error()
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = self.compile_select_compiled(dialect);
            compiled_to_py(py, compiled, &self.opaque_values)
        }

        #[pyo3(signature = (vendor, order_pk=None, reverse_existing=false))]
        fn compile_select_limit_one<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            order_pk: Option<(Option<String>, String, bool)>,
            reverse_existing: bool,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite
                && let Some(err) = self.find_sqlite_compile_error()
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled =
                self.compile_select_limit_one_inner(dialect, order_pk, reverse_existing);
            compiled_to_py(py, compiled, &self.opaque_values)
        }

        fn compile_aggregate<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            aggs: Vec<PyRef<'_, NativeAgg>>,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            let mut opaque = self
                .opaque_values
                .iter()
                .map(|v| v.clone_ref(py))
                .collect::<Vec<_>>();
            let mut specs = Vec::with_capacity(aggs.len());
            for agg in aggs {
                let mut cloned = agg.clone_with_py(py);
                let offset = opaque.len();
                rebase_opaque_agg(&mut cloned.spec, offset);
                opaque.extend(cloned.opaque_values);
                specs.push(cloned.spec);
            }
            if dialect == Dialect::Sqlite
                && let Some(err) = specs.iter().find_map(find_sqlite_compile_error_in_agg)
                    .or_else(|| find_sqlite_compile_error_in_conditions(&self.joins, &self.filter))
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = compile_aggregate(
                &self.schema,
                &self.joins,
                dialect,
                &specs,
                &self.filter,
                self.force_empty,
            );
            compiled_to_py(py, compiled, &opaque)
        }

        fn validate_sqlite_aggregate_items<'py>(
            &self,
            py: Python<'py>,
            items: &Bound<'py, PySequence>,
        ) -> PyResult<()> {
            let len = items.len()?;
            for idx in 0..len {
                let entry = items.get_item(idx)?;
                let entry_tup = entry.cast::<PyTuple>()?;
                let kind_obj = entry_tup.get_item(0)?;
                let kind_str = kind_obj.cast::<PyString>()?.to_str()?;
                let payload = entry_tup.get_item(1)?;
                let item_err = match kind_str {
                    "agg" => {
                        let agg_ref: PyRef<'_, NativeAgg> = payload.extract()?;
                        find_sqlite_compile_error_in_agg(&agg_ref.spec)
                    }
                    "expr" => {
                        let tup = payload.cast::<PyTuple>()?;
                        let expr_ref: PyRef<'_, NativeExpr> = tup.get_item(1)?.extract()?;
                        find_sqlite_compile_error_in_scalar(&expr_ref.expr)
                    }
                    _ => None,
                };
                if let Some(err) = item_err {
                    return Err(Self::raise_sqlite_compile_error(py, err));
                }
            }
            if let Some(err) = find_sqlite_compile_error_in_conditions(&self.joins, &self.filter) {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            Ok(())
        }

        #[pyo3(signature = (items, elide_empty=true))]
        fn compile_pg_aggregate_subquery<'py>(
            &self,
            py: Python<'py>,
            items: Vec<(String, Bound<'_, PyAny>)>,
            elide_empty: bool,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let mut inner = self.compile_select_compiled(Dialect::Postgres);
            if inner.empty_result_set {
                if elide_empty && (!self.filter.contains_subquery() || self.is_known_empty(true)) {
                    return compiled_to_py(py, inner, &self.opaque_values);
                }
                let (items, groups) = self.select_grouping(Dialect::Postgres, false);
                inner = crate::compiler::compile_select(
                    &self.schema,
                    &self.joins,
                    Dialect::Postgres,
                    &items,
                    &FilterNode::AlwaysTrue,
                    &groups,
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    SliceSpec::default(),
                    false,
                );
                inner.sql.push_str(" LIMIT 0");
            }
            let outer = self.with_select_items(py, items)?;
            if outer.select_items.iter().any(|item| match item {
                SelectItem::Agg(_) => false,
                SelectItem::Expr { expr, .. } => !expr.contains_agg(),
                SelectItem::Col(_) => true,
            }) {
                return Err(PyValueError::new_err("expected an aggregate"));
            }
            if outer.select_items.iter().any(|item| {
                matches!(item, SelectItem::Agg(agg)
                    if agg.raises_empty_result(Some(Dialect::Postgres)))
            }) {
                return Ok((true, String::new(), PyTuple::empty(py)));
            }
            let projection = crate::compiler::aggregate_items_with_defaults(
                &outer.select_items,
                Dialect::Postgres,
            );
            let (mut sql, mut params, _) = crate::compiler::aggregate_projection(
                &self.schema,
                "subquery",
                &[],
                Dialect::Postgres,
                &projection,
            );
            sql.push_str(" FROM (");
            sql.push_str(&inner.sql);
            sql.push_str(") subquery");
            if !matches!(*self.qualify, FilterNode::AlwaysTrue) {
                sql.push('(');
                for (i, item) in self.select_items.iter().enumerate() {
                    if i > 0 {
                        sql.push_str(", ");
                    }
                    let name = match item {
                        SelectItem::Col(col) => &col.col,
                        SelectItem::Expr { alias, .. } => alias,
                        SelectItem::Agg(agg) => &agg.alias,
                    };
                    crate::compiler::quote_identifier(&mut sql, name);
                }
                sql.push(')');
            }
            if matches!(projection, std::borrow::Cow::Owned(_)) {
                sql.push_str(" LIMIT 1");
            }
            params.extend(inner.params);
            let compiled = CompiledQuery {
                empty_result_set: false,
                sql,
                params,
            };
            compiled_to_py(py, compiled, &outer.opaque_values)
        }

        #[pyo3(signature = (vendor, items, elide_empty=true))]
        fn compile_aggregate_items<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            items: &Bound<'py, PySequence>,
            elide_empty: bool,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite {
                self.validate_sqlite_aggregate_items(py, items)?;
            }
            let (compiled, opaque) =
                self.compile_aggregate_items_compiled(py, dialect, items, elide_empty)?;
            compiled_to_py(py, compiled, opaque.as_slice())
        }

        fn compile_count<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite
                && let Some(err) = self.find_sqlite_count_error()
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = self.compile_count_compiled(dialect);
            compiled_to_py(py, compiled, &self.opaque_values)
        }

        fn compile_exists<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite
                && let Some(err) = self.find_sqlite_exists_error()
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = self.compile_exists_compiled(dialect);
            compiled_to_py(py, compiled, &self.opaque_values)
        }

        fn compile_update<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            assignments: Vec<(String, Bound<'py, PyAny>)>,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            let mut opaque = self
                .opaque_values
                .iter()
                .map(|v| v.clone_ref(py))
                .collect::<Vec<_>>();
            let mut parsed = Vec::with_capacity(assignments.len());
            for (col, val) in assignments {
                if let Ok(expr_ref) = val.extract::<PyRef<'_, NativeExpr>>() {
                    let mut cloned = expr_ref.clone_with_py(py);
                    let offset = opaque.len();
                    rebase_opaque_scalar(&mut cloned.expr, offset);
                    opaque.extend(cloned.opaque_values);
                    parsed.push((col, UpdateValue::Expr(cloned.expr)));
                } else {
                    let param = py_to_sql_param(&val, &mut opaque)?;
                    parsed.push((col, UpdateValue::Literal(param)));
                }
            }
            if dialect == Dialect::Sqlite
                && let Some(err) = find_sqlite_compile_error_in_filter(&self.filter).or_else(|| {
                    parsed.iter().find_map(|(_, v)| match v {
                        UpdateValue::Expr(e) => find_sqlite_compile_error_in_scalar(e),
                        UpdateValue::Literal(_) => None,
                    })
                })
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = compile_update_with_joins(
                &self.schema,
                &self.joins,
                dialect,
                &parsed,
                &self.filter,
                self.force_empty,
            );
            compiled_to_py(py, compiled, &opaque)
        }

        fn compile_delete<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
        ) -> PyResult<(bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            if dialect == Dialect::Sqlite
                && let Some(err) = find_sqlite_compile_error_in_filter(&self.filter)
            {
                return Err(Self::raise_sqlite_compile_error(py, err));
            }
            let compiled = compile_delete(&self.schema, dialect, &self.filter, self.force_empty);
            compiled_to_py(py, compiled, &self.opaque_values)
        }
    }

    #[pyclass]
    pub struct NativeCombinatorPlan {
        plan: CombinatorPlan,
        opaque_values: Vec<Py<PyAny>>,
    }

    impl NativeCombinatorPlan {
        fn clone_with_py(&self, py: Python<'_>) -> Self {
            Self {
                plan: self.plan.clone(),
                opaque_values: self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
            }
        }

        pub(crate) fn to_combinator_subquery(
            &self,
            py: Python<'_>,
        ) -> (CombinatorPlan, Vec<Py<PyAny>>) {
            (
                self.plan.clone(),
                self.opaque_values.iter().map(|v| v.clone_ref(py)).collect(),
            )
        }

        fn compile_result_to_py<'py>(
            py: Python<'py>,
            res: Result<CompiledQuery, CombinatorCompileError>,
            opaque_values: &[Py<PyAny>],
        ) -> PyResult<(Option<&'static str>, bool, String, Bound<'py, PyTuple>)> {
            match res {
                Ok(compiled) => {
                    let (empty, sql, params) = compiled_to_py(py, compiled, opaque_values)?;
                    Ok((None, empty, sql, params))
                }
                Err(err) => Ok((Some(err.code()), false, String::new(), PyTuple::empty(py))),
            }
        }
    }

    #[pymethods]
    impl NativeCombinatorPlan {
        #[staticmethod]
        #[pyo3(signature = (op, all, branches, *, inherit_from=None))]
        fn make(
            py: Python<'_>,
            op: &str,
            all: bool,
            branches: Vec<Bound<'_, PyAny>>,
            inherit_from: Option<&Self>,
        ) -> PyResult<Self> {
            let comb_op = CombinatorOp::from_name(op, all)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported combinator: {op} (all={all})")))?;
            let mut opaque_values: Vec<Py<PyAny>> = Vec::new();
            let mut parsed_branches: Vec<CombinatorBranch> = Vec::with_capacity(branches.len());

            for br in branches {
                if let Ok(leaf_ref) = br.extract::<PyRef<'_, NativeQueryPlan>>() {
                    let (mut subq, sub_opaque) = leaf_ref.to_subquery_plan(py);
                    if leaf_ref.order_by_explicit {
                        subq.schema.default_ordering.clear();
                    }
                    let offset = opaque_values.len();
                    rebase_opaque_subquery(&mut subq, offset);
                    opaque_values.extend(sub_opaque);
                    parsed_branches.push(CombinatorBranch::Leaf(Box::new(subq)));
                } else if let Ok(comp_ref) = br.extract::<PyRef<'_, NativeCombinatorPlan>>() {
                    let mut cloned = comp_ref.clone_with_py(py);
                    let offset = opaque_values.len();
                    cloned
                        .plan
                        .visit_subqueries_mut(&mut |s| rebase_opaque_subquery(s, offset));
                    opaque_values.extend(cloned.opaque_values);
                    parsed_branches.push(CombinatorBranch::Compound(Box::new(cloned.plan)));
                } else {
                    return Err(PyValueError::new_err(
                        "combinator branch must be NativeQueryPlan or NativeCombinatorPlan",
                    ));
                }
            }

            let reversed = match inherit_from {
                Some(source) => source.plan.reversed,
                None => match parsed_branches.first() {
                    Some(CombinatorBranch::Leaf(leaf)) => leaf.reversed,
                    Some(CombinatorBranch::Compound(child)) => child.reversed,
                    None => false,
                },
            };
            Ok(Self {
                plan: CombinatorPlan {
                    op: comb_op,
                    branches: parsed_branches,
                    order_by: Vec::new(),
                    reversed,
                    slice: inherit_from.map(|source| source.plan.slice).unwrap_or_default(),
                    force_empty: inherit_from.is_some_and(|source| source.plan.force_empty),
                },
                opaque_values,
            })
        }

        fn clone_plan(&self, py: Python<'_>) -> Self {
            self.clone_with_py(py)
        }

        fn function_flags(&self) -> u8 {
            crate::coverage_ext::function_flags_in_combinator(&self.plan)
        }

        fn is_sliced(&self) -> bool {
            self.plan.slice.is_sliced()
        }

        fn keeps_distinct_fields(&self) -> bool {
            self.plan.keeps_distinct_fields()
        }

        fn is_empty(&self) -> bool {
            self.plan.force_empty || self.plan.slice.is_empty()
        }

        fn is_known_empty(&self) -> bool {
            self.plan.is_statically_empty()
        }

        fn is_ordered(&self) -> bool {
            self.plan.force_empty || !self.plan.order_by.is_empty()
        }

        fn is_force_empty(&self) -> bool {
            self.plan.force_empty
        }

        fn with_empty(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.plan.force_empty = true;
            next
        }

        fn clear_ordering_recursive(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            clear_combinator_ordering_recursive(&mut next.plan);
            next
        }

        fn with_order_by(&self, py: Python<'_>, terms: Vec<(usize, bool)>) -> Self {
            let mut next = self.clone_with_py(py);
            next.plan.order_by = terms
                .into_iter()
                .map(|(col_index, descending)| CombinatorOrderTerm {
                    col_index,
                    descending,
                })
                .collect();
            next
        }

        fn has_distinct_order_columns(&self) -> bool {
            let mut expanded = false;
            self.plan.visit_subqueries(&mut |leaf| {
                if !expanded && leaf.distinct {
                    expanded = !collect_distinct_extra_select(
                        &leaf.select_items,
                        leaf.combinator_projection_ordering(),
                    )
                    .is_empty();
                }
            });
            expanded
        }

        fn with_order_columns(
            &self,
            py: Python<'_>,
            terms: Vec<(usize, bool)>,
            visible: usize,
            extra: Vec<String>,
        ) -> Option<Self> {
            let mut next = self.with_order_by(py, terms);
            for branch in &mut next.plan.branches {
                let CombinatorBranch::Leaf(leaf) = branch else {
                    return None;
                };
                if leaf.select_items.len() < visible {
                    return None;
                }
                leaf.select_items.truncate(visible);
                leaf.select_items.extend(
                    extra.iter().map(|col| SelectItem::Col(ColRef::base(col.clone()))),
                );
            }
            Some(next)
        }

        fn with_reversed(&self, py: Python<'_>) -> Self {
            let mut next = self.clone_with_py(py);
            next.plan.reversed = !next.plan.reversed;
            next
        }

        fn with_slice(&self, py: Python<'_>, start: Option<usize>, stop: Option<usize>) -> Self {
            let mut next = self.clone_with_py(py);
            let inner = SliceSpec {
                start: start.unwrap_or(0),
                stop,
            };
            next.plan.slice = next.plan.slice.compose(inner);
            next.plan.force_empty |= next.plan.slice.is_empty();
            next
        }

        fn compile_select<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
        ) -> PyResult<(Option<&'static str>, bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            Self::compile_result_to_py(
                py,
                compile_combinator_select(&self.plan, dialect),
                &self.opaque_values,
            )
        }

        #[pyo3(signature = (vendor, clear_branches=false))]
        fn compile_count<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            clear_branches: bool,
        ) -> PyResult<(Option<&'static str>, bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            Self::compile_result_to_py(
                py,
                compile_combinator_count_with_ordering(&self.plan, dialect, clear_branches),
                &self.opaque_values,
            )
        }

        #[pyo3(signature = (vendor, keep_projection=false, clear_branches=false))]
        fn compile_exists<'py>(
            &self,
            py: Python<'py>,
            vendor: &str,
            keep_projection: bool,
            clear_branches: bool,
        ) -> PyResult<(Option<&'static str>, bool, String, Bound<'py, PyTuple>)> {
            let dialect = Dialect::from_vendor(vendor)
                .ok_or_else(|| PyValueError::new_err(format!("unsupported vendor: {vendor}")))?;
            Self::compile_result_to_py(
                py,
                compile_combinator_exists_with_projection(
                    &self.plan,
                    dialect,
                    keep_projection,
                    clear_branches,
                ),
                &self.opaque_values,
            )
        }
    }

    #[pyfunction]
    #[pyo3(signature = (table, columns, row_count, returning_col=None, ignore_conflicts=false, pg_casts=None))]
    fn compile_insert(
        table: &str,
        columns: Vec<String>,
        row_count: usize,
        returning_col: Option<&str>,
        ignore_conflicts: bool,
        pg_casts: Option<crate::compiler::PgWriteCasts>,
    ) -> PyResult<String> {
        crate::writes_ext::validate_pg_write_casts(pg_casts.as_ref())?;
        Ok(compile_insert_with_casts(
            table,
            &columns,
            row_count,
            returning_col,
            ignore_conflicts,
            pg_casts.as_ref(),
        ))
    }

    #[pyfunction]
    #[pyo3(signature = (table, columns, pg_types, returning_col=None, ignore_conflicts=false))]
    fn compile_pg_unnest_insert(
        table: &str,
        columns: Vec<String>,
        pg_types: Vec<String>,
        returning_col: Option<&str>,
        ignore_conflicts: bool,
    ) -> String {
        compile_pg_unnest_insert_sql(table, &columns, &pg_types, returning_col, ignore_conflicts)
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    fn evaluate_route(
        supported_vendor: bool,
        concrete_non_proxy_model: bool,
        single_table_only: bool,
        standard_lookups_only: bool,
        no_annotations_or_expressions: bool,
        standard_model_hydration: bool,
        no_extra_or_raw: bool,
        no_distinct_on_fields: bool,
        no_direct_query_access: bool,
    ) -> Option<&'static str> {
        let req = StranglerRequest {
            supported_vendor,
            concrete_non_proxy_model,
            single_table_only,
            standard_lookups_only,
            no_annotations_or_expressions,
            standard_model_hydration,
            no_extra_or_raw,
            no_distinct_on_fields,
            no_direct_query_access,
        };
        match route_query(req) {
            RouteDecision::Native => None,
            RouteDecision::FallbackDjango(reason) => Some(reason.as_str()),
        }
    }

    #[pyfunction]
    fn reset_after_fork() {
        crate::wire_v2::reset_async_pg_pools_after_fork();
        crate::wire_v2::reset_async_pg_runtime_after_fork();
        crate::wire_exec::reset_wire_pool_after_fork();
        crate::plan_cache::clear_plan_cache_raw();
    }

    #[pyfunction]
    #[pyo3(signature = (max_size=16, idle_timeout_secs=Some(300.0), max_lifetime_secs=Some(3600.0), acquire_timeout_secs=Some(30.0)))]
    fn configure_async_pool(
        max_size: usize,
        idle_timeout_secs: Option<f64>,
        max_lifetime_secs: Option<f64>,
        acquire_timeout_secs: Option<f64>,
    ) -> PyResult<()> {
        crate::wire_v2::configure_async_pg_pool(
            max_size,
            idle_timeout_secs,
            max_lifetime_secs,
            acquire_timeout_secs,
        )
        .map_err(PyValueError::new_err)
    }

    #[pyfunction]
    fn get_async_pool_stats<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let stats = crate::wire_v2::get_async_pg_pool_stats();
        let d = PyDict::new(py);
        d.set_item("max_size", stats.max_size)?;
        d.set_item("idle_connections", stats.idle_connections)?;
        d.set_item("in_use_connections", stats.in_use_connections)?;
        d.set_item("total_connects", stats.total_connects)?;
        d.set_item("total_checkouts", stats.total_checkouts)?;
        d.set_item("total_idle_evictions", stats.total_idle_evictions)?;
        d.set_item("total_lifetime_evictions", stats.total_lifetime_evictions)?;
        d.set_item("total_acquire_timeouts", stats.total_acquire_timeouts)?;
        Ok(d)
    }

    #[pyfunction]
    fn reset_async_pool_stats() {
        crate::wire_v2::reset_async_pg_pool_stats();
    }

    #[pyfunction]
    fn pg_positional_count(sql: &str) -> Option<usize> {
        if sql.contains('$') {
            return None;
        }
        let (_, count) =
            crate::wire_exec::rewrite_django_sql(sql, crate::wire_exec::WireDialect::Postgres);
        (sql.bytes().filter(|b| *b == b'%').count() == count).then_some(count)
    }

    #[pyfunction]
    #[pyo3(signature = (sql, has_untyped=false))]
    fn pg_needs_client_side_binding(sql: &str, has_untyped: bool) -> bool {
        crate::wire_v2::pg_needs_client_binding_for_params(sql, has_untyped)
    }

    #[pyfunction]
    fn save_preparers_match(
        states: &Bound<'_, PyTuple>,
        methods: &Bound<'_, PyTuple>,
    ) -> PyResult<bool> {
        let name = pyo3::intern!(states.py(), "get_db_prep_save");
        for state in states.iter_borrowed() {
            if state.cast::<PyDict>()?.contains(name)? {
                return Ok(false);
            }
        }
        for entry in methods.iter_borrowed() {
            let pair = entry.cast::<PyTuple>()?;
            let class = pair.get_borrowed_item(0)?;
            let method = pair.get_borrowed_item(1)?;
            if !class.getattr(name)?.is(method) {
                return Ok(false);
            }
        }
        Ok(true)
    }

    #[pymodule]
    fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
        #[cfg(feature = "sqlite-extension")]
        crate::sqlite_runtime::register(m)?;
        m.add("FUNCTION_RAW_SQL", crate::coverage_ext::FUNCTION_RAW_SQL)?;
        m.add("FUNCTION_VOLATILE", crate::coverage_ext::FUNCTION_VOLATILE)?;
        m.add("FUNCTION_UUID4", crate::coverage_ext::FUNCTION_UUID4)?;
        m.add("FUNCTION_UUID7", crate::coverage_ext::FUNCTION_UUID7)?;
        m.add(
            "FUNCTION_UUID7_SHIFT",
            crate::coverage_ext::FUNCTION_UUID7_SHIFT,
        )?;
        m.add(
            "FUNCTION_ANY_VALUE",
            crate::coverage_ext::FUNCTION_ANY_VALUE,
        )?;
        m.add_class::<NativeSchema>()?;
        m.add_class::<crate::fast_filter::py_fast_filter::RustSchemaMeta>()?;
        m.add_class::<crate::fast_filter::py_fast_filter::FastFilterTypes>()?;
        m.add_class::<NativeExpr>()?;
        m.add_class::<NativeAgg>()?;
        m.add_class::<NativeFilter>()?;
        m.add_class::<NativeQueryPlan>()?;
        m.add_class::<NativeCombinatorPlan>()?;
        m.add_function(wrap_pyfunction!(compile_insert, m)?)?;
        m.add_function(wrap_pyfunction!(save_preparers_match, m)?)?;
        m.add_function(wrap_pyfunction!(compile_pg_unnest_insert, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_models, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_models_with_relations, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_and_group_by_key, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_in_bulk, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_single_model, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_values, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_values_list, m)?)?;
        m.add_function(wrap_pyfunction!(rows_match_coercions, m)?)?;
        m.add_function(wrap_pyfunction!(hydrate_named_values_list, m)?)?;
        m.add_function(wrap_pyfunction!(extract_bulk_insert_params, m)?)?;
        m.add_function(wrap_pyfunction!(extract_bulk_insert_columnar, m)?)?;
        m.add_function(wrap_pyfunction!(finalize_bulk_insert_objs, m)?)?;
        m.add_function(wrap_pyfunction!(evaluate_route, m)?)?;
        crate::writes_ext::register_writes_ext(m)?;
        crate::fast_agg::py_fast_agg::register_fast_agg(m)?;
        crate::fast_create::py_fast_create::register_fast_create(m)?;
        crate::fast_save::py_fast_save::register_fast_save(m)?;
        crate::fast_prefetch::py_fast_prefetch::register_fast_prefetch(m)?;
        crate::plan_cache::py_plan_cache::register_plan_cache(m)?;
        crate::fast_json::register_fast_json(m)?;
        m.add_function(wrap_pyfunction!(wire_rewrite_sql, m)?)?;
        m.add_function(wrap_pyfunction!(wire_close_connections, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_models, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_models_with_relations, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_values, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_values_list, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_count, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_exists, m)?)?;
        m.add_function(wrap_pyfunction!(wire_exec_aggregate, m)?)?;
        m.add_function(wrap_pyfunction!(reset_after_fork, m)?)?;
        m.add_function(wrap_pyfunction!(configure_async_pool, m)?)?;
        m.add_function(wrap_pyfunction!(get_async_pool_stats, m)?)?;
        m.add_function(wrap_pyfunction!(reset_async_pool_stats, m)?)?;
        m.add_function(wrap_pyfunction!(pg_needs_client_side_binding, m)?)?;
        m.add_function(wrap_pyfunction!(pg_positional_count, m)?)?;
        crate::wire_v2::register_wire_v2(m)?;
        Ok(())
    }
}
