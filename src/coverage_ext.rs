use crate::compiler::{
    col_ref_effective_nullable, compile_filter, push_cmp_op, push_col_ref, render_agg_expr_ctx,
    render_expr_ctx, render_scalar_expr_ctx, scalar_expr_can_be_null, OuterCtx, SqlExpr,
};
use crate::ir::{
    AggSpec, ColRef, Dialect, ExprCmpOp, FilterNode, JoinKind, JoinSpec, ScalarExpr, SqlParam,
    TableSchema,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DatePart {
    Year,
    Month,
    Day,
    Hour,
    Minute,
    Second,
}

impl DatePart {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "year" => Some(Self::Year),
            "month" => Some(Self::Month),
            "day" => Some(Self::Day),
            "hour" => Some(Self::Hour),
            "minute" => Some(Self::Minute),
            "second" => Some(Self::Second),
            _ => None,
        }
    }

    pub fn as_sqlite_name(self) -> &'static str {
        match self {
            Self::Year => "year",
            Self::Month => "month",
            Self::Day => "day",
            Self::Hour => "hour",
            Self::Minute => "minute",
            Self::Second => "second",
        }
    }

    pub fn as_pg_name(self) -> &'static str {
        match self {
            Self::Year => "YEAR",
            Self::Month => "MONTH",
            Self::Day => "DAY",
            Self::Hour => "HOUR",
            Self::Minute => "MINUTE",
            Self::Second => "SECOND",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DateSourceKind {
    Date,
    DateTime,
}

impl DateSourceKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "date" => Some(Self::Date),
            "datetime" => Some(Self::DateTime),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum CoverageExtExpr {
    DateExtract {
        part: DatePart,
        source_kind: DateSourceKind,
        expr: Box<ScalarExpr>,
    },
    TruncDate {
        expr: Box<ScalarExpr>,
    },
    BoolFilter(Box<FilterNode>),
}

#[derive(Debug, Clone, PartialEq)]
pub enum JsonLookupOp {
    Exact {
        json_str: String,
        is_datatype_val: bool,
        pg_param: SqlParam,
    },
    Cmp {
        op: ExprCmpOp,
        sqlite_param: SqlParam,
        pg_param: SqlParam,
    },
    InList {
        sqlite_items: Vec<(String, bool)>,
        pg_params: Vec<SqlParam>,
    },
    IsNull(bool),
    HasKey {
        key: String,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub enum CoverageExtFilter {
    ExprInList {
        lhs: ScalarExpr,
        values: Vec<SqlParam>,
        guard_lhs_null: bool,
    },
    ExprRange {
        lhs: ScalarExpr,
        lo: SqlParam,
        hi: SqlParam,
        guard_lhs_null: bool,
    },
    JsonLookup {
        col_ref: ColRef,
        path: Vec<String>,
        op: JsonLookupOp,
    },
    DecimalAggCmp {
        agg: AggSpec,
        op: ExprCmpOp,
        rhs: Option<SqlParam>,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub enum CoverageExtSqlExpr {
    ExprInList {
        lhs: ScalarExpr,
        values: Vec<SqlParam>,
    },
    ExprRange {
        lhs: ScalarExpr,
        lo: SqlParam,
        hi: SqlParam,
    },
    JsonLookup {
        col_ref: ColRef,
        path: Vec<String>,
        op: JsonLookupOp,
    },
    DecimalAggCmp {
        agg: AggSpec,
        op: ExprCmpOp,
        rhs: Option<SqlParam>,
    },
}

impl CoverageExtExpr {
    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::DateExtract { expr, .. } | Self::TruncDate { expr } => expr.subquery_depth(),
            Self::BoolFilter(node) => node.subquery_depth(),
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::DateExtract { expr, .. } | Self::TruncDate { expr } => expr.contains_agg(),
            Self::BoolFilter(_) => false,
        }
    }
}

impl CoverageExtFilter {
    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::ExprInList { lhs, .. } | Self::ExprRange { lhs, .. } => lhs.subquery_depth(),
            Self::JsonLookup { .. } => 0,
            Self::DecimalAggCmp { agg, .. } => agg.subquery_depth(),
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }
}

pub fn coverage_ext_expr_can_be_null(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    expr: &CoverageExtExpr,
) -> bool {
    match expr {
        CoverageExtExpr::DateExtract { expr, .. } | CoverageExtExpr::TruncDate { expr } => {
            scalar_expr_can_be_null(schema, joins, expr)
        }
        CoverageExtExpr::BoolFilter(node) => !matches!(
            node.as_ref(),
            FilterNode::AlwaysTrue
                | FilterNode::AlwaysFalse
                | FilterNode::Exists(_)
                | FilterNode::Not(_)
        ),
    }
}

fn scalar_direct_col_join_key(expr: &ScalarExpr) -> Option<&str> {
    match expr {
        ScalarExpr::Col(c) => c.join_key.as_deref(),
        ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtExpr::DateExtract { expr, .. } | CoverageExtExpr::TruncDate { expr } => {
                scalar_direct_col_join_key(expr)
            }
            CoverageExtExpr::BoolFilter(_) => None,
        },
        _ => None,
    }
}

pub fn coverage_ext_filter_join_strict(flt: &CoverageExtFilter, fk_name: &str) -> bool {
    match flt {
        CoverageExtFilter::ExprInList { lhs, values, .. } => {
            values.iter().any(|v| !v.is_null())
                && scalar_direct_col_join_key(lhs) == Some(fk_name)
        }
        CoverageExtFilter::ExprRange { lhs, .. } => {
            scalar_direct_col_join_key(lhs) == Some(fk_name)
        }
        CoverageExtFilter::JsonLookup { col_ref, op, .. } => {
            col_ref.join_key.as_deref() == Some(fk_name) && !matches!(op, JsonLookupOp::IsNull(true))
        }
        CoverageExtFilter::DecimalAggCmp { .. } => false,
    }
}

pub fn simplify_coverage_ext_filter(flt: CoverageExtFilter) -> FilterNode {
    match flt {
        CoverageExtFilter::ExprInList {
            lhs,
            values,
            guard_lhs_null,
        } => {
            let non_nulls: Vec<SqlParam> = values.into_iter().filter(|v| !v.is_null()).collect();
            if non_nulls.is_empty() {
                FilterNode::AlwaysFalse
            } else {
                FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprInList {
                    lhs,
                    values: non_nulls,
                    guard_lhs_null,
                }))
            }
        }
        CoverageExtFilter::JsonLookup {
            col_ref,
            path,
            op:
                JsonLookupOp::InList {
                    sqlite_items,
                    pg_params,
                },
        } => {
            if sqlite_items.is_empty() {
                FilterNode::AlwaysFalse
            } else {
                FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
                    col_ref,
                    path,
                    op: JsonLookupOp::InList {
                        sqlite_items,
                        pg_params,
                    },
                }))
            }
        }
        other => FilterNode::CoverageExt(Box::new(other)),
    }
}

pub fn compile_coverage_ext_filter(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    under_negation: bool,
    flt: &CoverageExtFilter,
) -> SqlExpr {
    match flt {
        CoverageExtFilter::ExprInList {
            lhs,
            values,
            guard_lhs_null,
        } => {
            let non_nulls: Vec<SqlParam> = values.iter().filter(|v| !v.is_null()).cloned().collect();
            if non_nulls.is_empty() {
                return SqlExpr::ConstFalse;
            }
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprInList {
                lhs: lhs.clone(),
                values: non_nulls,
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::ExprRange {
            lhs,
            lo,
            hi,
            guard_lhs_null,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprRange {
                lhs: lhs.clone(),
                lo: lo.clone(),
                hi: hi.clone(),
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::JsonLookup { col_ref, path, op } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::JsonLookup {
                col_ref: col_ref.clone(),
                path: path.clone(),
                op: op.clone(),
            }));
            let needs_col_not_null = match op {
                JsonLookupOp::IsNull(_) => false,
                JsonLookupOp::Exact {
                    json_str,
                    is_datatype_val: true,
                    ..
                } if json_str == "null" => false,
                _ => true,
            };
            if under_negation
                && needs_col_not_null
                && col_ref_effective_nullable(schema, joins, col_ref)
            {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::IsNotNull(col_ref.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::DecimalAggCmp { agg, op, rhs } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::DecimalAggCmp {
                agg: agg.clone(),
                op: *op,
                rhs: rhs.clone(),
            }));
            if under_negation && !matches!(op, ExprCmpOp::IsNull(_)) {
                let is_non_null = agg.default_val.as_ref().is_some_and(|v| !v.is_null());
                if !is_non_null {
                    return SqlExpr::And(
                        Box::new(base),
                        Box::new(SqlExpr::AggCmp {
                            agg: agg.clone(),
                            op: ExprCmpOp::IsNull(false),
                            rhs: None,
                        }),
                    );
                }
            }
            base
        }
    }
}

fn push_json_quoted_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

pub fn format_sqlite_json_path(path: &[String], final_key_always_str: bool) -> String {
    let mut out = String::with_capacity(2 + path.len() * 8);
    out.push('$');
    let last_idx = path.len().saturating_sub(1);
    for (i, seg) in path.iter().enumerate() {
        let force_key = final_key_always_str && i == last_idx;
        if !force_key && let Ok(num) = seg.parse::<i64>() {
            if num < 0 {
                out.push_str(&format!("[#{num}]"));
            } else {
                out.push_str(&format!("[{num}]"));
            }
            continue;
        }
        out.push('.');
        push_json_quoted_str(&mut out, seg);
    }
    out
}

fn push_sqlite_json_extract_lhs(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
    json_path: &str,
) {
    out.push_str("(CASE WHEN JSON_TYPE(");
    push_col_ref(out, base_qualifier, joins, col_ref);
    out.push_str(", %s) IN ('false','null','true') THEN JSON_TYPE(");
    params.push(SqlParam::Str(json_path.to_string()));
    push_col_ref(out, base_qualifier, joins, col_ref);
    out.push_str(", %s) ELSE JSON_EXTRACT(");
    params.push(SqlParam::Str(json_path.to_string()));
    push_col_ref(out, base_qualifier, joins, col_ref);
    out.push_str(", %s) END)");
    params.push(SqlParam::Str(json_path.to_string()));
}

fn push_pg_json_path_lhs(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
    path: &[String],
) {
    if path.is_empty() {
        push_col_ref(out, base_qualifier, joins, col_ref);
        return;
    }
    if path.len() == 1 {
        out.push('(');
        push_col_ref(out, base_qualifier, joins, col_ref);
        out.push_str(" -> %s)");
        if let Ok(num) = path[0].parse::<i64>() {
            params.push(SqlParam::Int(num));
        } else {
            params.push(SqlParam::Str(path[0].clone()));
        }
        return;
    }
    out.push('(');
    push_col_ref(out, base_qualifier, joins, col_ref);
    out.push_str(" #> ARRAY[");
    for (idx, seg) in path.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        out.push_str("%s");
        params.push(SqlParam::Str(seg.clone()));
    }
    out.push_str("]::text[])");
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_coverage_ext_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    expr: &CoverageExtExpr,
) {
    match expr {
        CoverageExtExpr::DateExtract {
            part,
            source_kind,
            expr: inner,
        } => match dialect {
            Dialect::Sqlite => match source_kind {
                DateSourceKind::Date => {
                    out.push_str("django_date_extract(%s, ");
                    params.push(SqlParam::Str(part.as_sqlite_name().to_string()));
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                    );
                    out.push(')');
                }
                DateSourceKind::DateTime => {
                    out.push_str("django_datetime_extract(%s, ");
                    params.push(SqlParam::Str(part.as_sqlite_name().to_string()));
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                    );
                    out.push_str(", %s, %s)");
                    params.push(SqlParam::Null);
                    params.push(SqlParam::Null);
                }
            },
            Dialect::Postgres => {
                if *source_kind == DateSourceKind::DateTime && *part == DatePart::Second {
                    out.push_str("EXTRACT(SECOND FROM DATE_TRUNC(%s, ");
                    params.push(SqlParam::Str("second".to_string()));
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                    );
                    out.push_str("))");
                } else {
                    out.push_str("EXTRACT(");
                    out.push_str(part.as_pg_name());
                    out.push_str(" FROM ");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                    );
                    out.push(')');
                }
            }
        },
        CoverageExtExpr::TruncDate { expr: inner } => match dialect {
            Dialect::Sqlite => {
                out.push_str("django_datetime_cast_date(");
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    inner,
                );
                out.push_str(", %s, %s)");
                params.push(SqlParam::Null);
                params.push(SqlParam::Null);
            }
            Dialect::Postgres => {
                out.push('(');
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    inner,
                );
                out.push_str(")::date");
            }
        },
        CoverageExtExpr::BoolFilter(node) => {
            let simplified = node.as_ref().clone().simplify();
            let compiled = compile_filter(schema, joins, false, &simplified);
            out.push('(');
            render_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                &compiled,
            );
            out.push(')');
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_coverage_ext_sql_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    expr: &CoverageExtSqlExpr,
) {
    match expr {
        CoverageExtSqlExpr::ExprInList { lhs, values } => {
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                lhs,
            );
            out.push_str(" IN (");
            for (idx, v) in values.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                out.push_str("%s");
                params.push(v.clone());
            }
            out.push(')');
        }
        CoverageExtSqlExpr::ExprRange { lhs, lo, hi } => {
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                lhs,
            );
            out.push_str(" BETWEEN %s AND %s");
            params.push(lo.clone());
            params.push(hi.clone());
        }
        CoverageExtSqlExpr::JsonLookup { col_ref, path, op } => match dialect {
            Dialect::Sqlite => match op {
                JsonLookupOp::Exact {
                    json_str,
                    is_datatype_val,
                    ..
                } => {
                    let jpath = format_sqlite_json_path(path, false);
                    push_sqlite_json_extract_lhs(out, params, base_qualifier, joins, col_ref, &jpath);
                    if *is_datatype_val {
                        out.push_str(" = %s");
                    } else {
                        out.push_str(" = JSON_EXTRACT(%s, '$')");
                    }
                    params.push(SqlParam::Str(json_str.clone()));
                }
                JsonLookupOp::Cmp {
                    op: cmp_op,
                    sqlite_param,
                    ..
                } => {
                    let jpath = format_sqlite_json_path(path, false);
                    push_sqlite_json_extract_lhs(out, params, base_qualifier, joins, col_ref, &jpath);
                    push_cmp_op(out, *cmp_op);
                    out.push_str("%s");
                    params.push(sqlite_param.clone());
                }
                JsonLookupOp::InList { sqlite_items, .. } => {
                    let jpath = format_sqlite_json_path(path, false);
                    push_sqlite_json_extract_lhs(out, params, base_qualifier, joins, col_ref, &jpath);
                    out.push_str(" IN (");
                    for (idx, (jstr, is_dt)) in sqlite_items.iter().enumerate() {
                        if idx > 0 {
                            out.push_str(", ");
                        }
                        if *is_dt {
                            out.push_str("%s");
                        } else {
                            out.push_str("JSON_EXTRACT(%s, '$')");
                        }
                        params.push(SqlParam::Str(jstr.clone()));
                    }
                    out.push(')');
                }
                JsonLookupOp::IsNull(is_null) => {
                    let jpath = format_sqlite_json_path(path, false);
                    out.push_str("JSON_TYPE(");
                    push_col_ref(out, base_qualifier, joins, col_ref);
                    out.push_str(if *is_null {
                        ", %s) IS NULL"
                    } else {
                        ", %s) IS NOT NULL"
                    });
                    params.push(SqlParam::Str(jpath));
                }
                JsonLookupOp::HasKey { key } => {
                    let mut full_path = path.clone();
                    full_path.push(key.clone());
                    let jpath = format_sqlite_json_path(&full_path, true);
                    out.push_str("JSON_TYPE(");
                    push_col_ref(out, base_qualifier, joins, col_ref);
                    out.push_str(", %s) IS NOT NULL");
                    params.push(SqlParam::Str(jpath));
                }
            },
            Dialect::Postgres => match op {
                JsonLookupOp::Exact { pg_param, .. } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" = %s");
                    params.push(pg_param.clone());
                }
                JsonLookupOp::Cmp {
                    op: cmp_op,
                    pg_param,
                    ..
                } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    push_cmp_op(out, *cmp_op);
                    out.push_str("%s");
                    params.push(pg_param.clone());
                }
                JsonLookupOp::InList { pg_params, .. } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" IN (");
                    for (idx, p) in pg_params.iter().enumerate() {
                        if idx > 0 {
                            out.push_str(", ");
                        }
                        out.push_str("%s");
                        params.push(p.clone());
                    }
                    out.push(')');
                }
                JsonLookupOp::IsNull(is_null) => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(if *is_null { " IS NULL" } else { " IS NOT NULL" });
                }
                JsonLookupOp::HasKey { key } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" ? %s");
                    params.push(SqlParam::Str(key.clone()));
                }
            },
        },
        CoverageExtSqlExpr::DecimalAggCmp { agg, op, rhs } => match dialect {
            Dialect::Sqlite => {
                if matches!(op, ExprCmpOp::IsNull(_)) {
                    render_agg_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        agg,
                    );
                    push_cmp_op(out, *op);
                } else {
                    out.push_str("CAST(");
                    render_agg_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        agg,
                    );
                    out.push_str(" AS NUMERIC)");
                    push_cmp_op(out, *op);
                    if let Some(p) = rhs {
                        if p.is_null() {
                            out.push_str("NULL");
                        } else {
                            out.push_str("CAST(%s AS NUMERIC)");
                            params.push(p.clone());
                        }
                    }
                }
            }
            Dialect::Postgres => {
                render_agg_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    agg,
                );
                push_cmp_op(out, *op);
                if let Some(p) = rhs {
                    if p.is_null() {
                        out.push_str("NULL");
                    } else {
                        out.push_str("%s");
                        params.push(p.clone());
                    }
                }
            }
        },
    }
}

pub fn visit_coverage_ext_expr_mut(
    expr: &mut CoverageExtExpr,
    on_scalar: &mut impl FnMut(&mut ScalarExpr),
    on_filter: &mut impl FnMut(&mut FilterNode),
) {
    match expr {
        CoverageExtExpr::DateExtract { expr: inner, .. }
        | CoverageExtExpr::TruncDate { expr: inner } => on_scalar(inner),
        CoverageExtExpr::BoolFilter(node) => on_filter(node),
    }
}

pub fn visit_coverage_ext_filter_mut(
    flt: &mut CoverageExtFilter,
    on_scalar: &mut impl FnMut(&mut ScalarExpr),
    on_agg: &mut impl FnMut(&mut AggSpec),
    on_param: &mut impl FnMut(&mut SqlParam),
) {
    match flt {
        CoverageExtFilter::ExprInList { lhs, values, .. } => {
            on_scalar(lhs);
            for v in values {
                on_param(v);
            }
        }
        CoverageExtFilter::ExprRange { lhs, lo, hi, .. } => {
            on_scalar(lhs);
            on_param(lo);
            on_param(hi);
        }
        CoverageExtFilter::JsonLookup { op, .. } => match op {
            JsonLookupOp::Exact { pg_param, .. } => on_param(pg_param),
            JsonLookupOp::Cmp {
                sqlite_param,
                pg_param,
                ..
            } => {
                on_param(sqlite_param);
                on_param(pg_param);
            }
            JsonLookupOp::InList { pg_params, .. } => {
                for p in pg_params {
                    on_param(p);
                }
            }
            JsonLookupOp::IsNull(_) | JsonLookupOp::HasKey { .. } => {}
        },
        CoverageExtFilter::DecimalAggCmp { agg, rhs, .. } => {
            on_agg(agg);
            if let Some(p) = rhs {
                on_param(p);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::compiler::{compile_count, compile_select};
    use crate::ir::{AggFunc, Lookup, SelectItem, SliceSpec};
    use std::collections::HashMap;

    fn sample_schema() -> TableSchema {
        let mut nullable = HashMap::new();
        nullable.insert("id".to_string(), false);
        nullable.insert("d".to_string(), true);
        nullable.insert("dt".to_string(), true);
        nullable.insert("name".to_string(), true);
        nullable.insert("amt".to_string(), true);
        nullable.insert("payload".to_string(), true);
        TableSchema {
            table: "events".to_string(),
            nullable_by_col: nullable,
            default_columns: vec!["id".to_string(), "name".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        }
    }

    #[test]
    fn date_extract_and_trunc_compile_sqlite_and_pg() {
        let schema = sample_schema();
        let select_items = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Expr {
                alias: "y".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::Year,
                    source_kind: DateSourceKind::Date,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("d"))),
                })),
            },
            SelectItem::Expr {
                alias: "sec".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::Second,
                    source_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                })),
            },
            SelectItem::Expr {
                alias: "td".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TruncDate {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                })),
            },
        ];

        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &select_items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("django_date_extract(%s, \"events\".\"d\") AS \"y\""));
        assert!(sq
            .sql
            .contains("django_datetime_extract(%s, \"events\".\"dt\", %s, %s) AS \"sec\""));
        assert!(sq
            .sql
            .contains("django_datetime_cast_date(\"events\".\"dt\", %s, %s) AS \"td\""));
        assert_eq!(
            sq.params,
            vec![
                SqlParam::Str("year".to_string()),
                SqlParam::Str("second".to_string()),
                SqlParam::Null,
                SqlParam::Null,
                SqlParam::Null,
                SqlParam::Null,
            ]
        );

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &select_items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("EXTRACT(YEAR FROM \"events\".\"d\") AS \"y\""));
        assert!(pg
            .sql
            .contains("EXTRACT(SECOND FROM DATE_TRUNC(%s, \"events\".\"dt\")) AS \"sec\""));
        assert!(pg.sql.contains("(\"events\".\"dt\")::date AS \"td\""));
        assert_eq!(pg.params, vec![SqlParam::Str("second".to_string())]);
    }

    #[test]
    fn regex_and_iregex_compile_sqlite_and_pg() {
        let schema = sample_schema();
        let flt = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Regex("^abc".to_string()),
            }),
            Box::new(FilterNode::Not(Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::IRegex("xyz$".to_string()),
            }))),
        );
        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("\"events\".\"name\" REGEXP %s"));
        assert!(sq
            .sql
            .contains("NOT ((\"events\".\"name\" REGEXP '(?i)' || %s AND \"events\".\"name\" IS NOT NULL))"));

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("\"events\".\"name\"::text ~ %s"));
        assert!(pg.sql.contains("\"events\".\"name\"::text ~* %s"));
    }

    #[test]
    fn json_path_formatting_and_lookups_sqlite_and_pg() {
        assert_eq!(
            format_sqlite_json_path(&["nested".to_string(), "arr".to_string(), "0".to_string()], false),
            "$.\"nested\".\"arr\"[0]"
        );
        assert_eq!(
            format_sqlite_json_path(&["arr".to_string(), "-1".to_string()], false),
            "$.\"arr\"[#-1]"
        );
        assert_eq!(
            format_sqlite_json_path(&["0".to_string()], true),
            "$.\"0\""
        );

        let schema = sample_schema();
        let nested_exact = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::base("payload"),
            path: vec!["arr".to_string(), "0".to_string()],
            op: JsonLookupOp::Exact {
                json_str: "\"hi\"".to_string(),
                is_datatype_val: false,
                pg_param: SqlParam::Str("hi".to_string()),
            },
        }));
        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &nested_exact,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("JSON_EXTRACT(%s, '$')"));
        assert_eq!(sq.params[0], SqlParam::Str("$.\"arr\"[0]".to_string()));

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &nested_exact,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg
            .sql
            .contains("(\"events\".\"payload\" #> ARRAY[%s, %s]::text[]) = %s"));

        // Negated JSON null exact must NOT add IS NOT NULL; negated non-null MUST add IS NOT NULL
        let neg_null = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::JsonLookup {
                col_ref: ColRef::base("payload"),
                path: vec!["k".to_string()],
                op: JsonLookupOp::Exact {
                    json_str: "null".to_string(),
                    is_datatype_val: true,
                    pg_param: SqlParam::Null,
                },
            },
        ))));
        let sq_nn = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &neg_null,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!sq_nn.sql.contains("\"events\".\"payload\" IS NOT NULL"));

        let neg_non_null = FilterNode::Not(Box::new(nested_exact));
        let sq_n = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &neg_non_null,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_n.sql.contains("\"events\".\"payload\" IS NOT NULL"));
    }

    #[test]
    fn json_has_key_and_isnull_sqlite_and_pg() {
        let schema = sample_schema();
        let has_key = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::base("payload"),
            path: vec!["a".to_string()],
            op: JsonLookupOp::HasKey {
                key: "b".to_string(),
            },
        }));
        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &has_key,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("JSON_TYPE(\"events\".\"payload\", %s) IS NOT NULL"));
        assert_eq!(sq.params, vec![SqlParam::Str("$.\"a\".\"b\"".to_string())]);

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &has_key,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("(\"events\".\"payload\" -> %s) ? %s"));
        assert_eq!(
            pg.params,
            vec![SqlParam::Str("a".to_string()), SqlParam::Str("b".to_string())]
        );
    }

    #[test]
    fn bool_filter_and_decimal_having_sqlite_and_pg() {
        let schema = sample_schema();
        let flag_expr = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::BoolFilter(Box::new(
            FilterNode::Not(Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Exact(SqlParam::Str("x".to_string())),
            })),
        ))));
        let sq_flag = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Expr {
                alias: "flag".to_string(),
                expr: flag_expr,
            }],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_flag
            .sql
            .contains("(NOT ((\"events\".\"name\" = %s AND \"events\".\"name\" IS NOT NULL))) AS \"flag\""));

        let agg = AggSpec {
            alias: "total".to_string(),
            func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("amt"))),
            default_val: None,
            filter: None,
        };
        let having = FilterNode::CoverageExt(Box::new(CoverageExtFilter::DecimalAggCmp {
            agg: agg.clone(),
            op: ExprCmpOp::Gt,
            rhs: Some(SqlParam::Str("10.50".to_string())),
        }));
        let sq_hav = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("name")), SelectItem::Agg(agg.clone())],
            &FilterNode::AlwaysTrue,
            &[crate::ir::GroupByTerm::Col(ColRef::base("name"))],
            &having,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_hav
            .sql
            .contains("HAVING CAST(SUM(\"events\".\"amt\") AS NUMERIC) > CAST(%s AS NUMERIC)"));

        let pg_hav = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("name")), SelectItem::Agg(agg)],
            &FilterNode::AlwaysTrue,
            &[crate::ir::GroupByTerm::Col(ColRef::base("name"))],
            &having,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_hav.sql.contains("HAVING SUM(\"events\".\"amt\") > %s"));
        assert!(!pg_hav.sql.contains("AS NUMERIC"));
    }

    #[test]
    fn expr_in_list_empty_short_circuits_and_mti_parent_inner_join() {
        let schema = sample_schema();
        let empty_in = FilterNode::CoverageExt(Box::new(CoverageExtFilter::ExprInList {
            lhs: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                part: DatePart::Year,
                source_kind: DateSourceKind::Date,
                expr: Box::new(ScalarExpr::Col(ColRef::base("d"))),
            })),
            values: vec![],
            guard_lhs_null: true,
        }));
        let compiled = compile_count(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &empty_in,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(compiled.empty_result_set);

        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("place_name".to_string(), false);
        let mti_join = JoinSpec {
            fk_name: "__mti_0".to_string(),
            parent_join_key: None,
            fk_col: "place_ptr_id".to_string(),
            target_table: "place".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: false,
            target_nullable_by_col: parent_nulls,
        };
        let mut child_nulls = HashMap::new();
        child_nulls.insert("place_ptr_id".to_string(), false);
        child_nulls.insert("serves_hot_dogs".to_string(), false);
        let child_schema = TableSchema {
            table: "restaurant".to_string(),
            nullable_by_col: child_nulls,
            default_columns: vec!["place_ptr_id".to_string(), "serves_hot_dogs".to_string()],
            default_ordering: vec![],
            pk_column: "place_ptr_id".to_string(),
        };
        let mti_sel = compile_select(
            &child_schema,
            &[mti_join],
            Dialect::Sqlite,
            &[
                SelectItem::Col(ColRef::joined("__mti_0", "id")),
                SelectItem::Col(ColRef::joined("__mti_0", "place_name")),
                SelectItem::Col(ColRef::base("place_ptr_id")),
                SelectItem::Col(ColRef::base("serves_hot_dogs")),
            ],
            &FilterNode::Atom {
                col_ref: ColRef::joined("__mti_0", "place_name"),
                lookup: Lookup::Exact(SqlParam::Str("Joe".to_string())),
            },
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(mti_sel
            .sql
            .contains("FROM \"restaurant\" INNER JOIN \"place\" AS \"j1\" ON (\"restaurant\".\"place_ptr_id\" = \"j1\".\"id\")"));
        assert!(mti_sel.sql.contains("WHERE \"j1\".\"place_name\" = %s"));
    }
}
