use std::borrow::Cow;
use std::fmt::Write as _;

use crate::combinators::Projection;
use crate::ir::{
    resolve_join_kinds, AggFunc, AggSpec, ArithOp, ColRef, Dialect, DistinctOnTarget, ExprCmpOp,
    FilterNode, GroupByTerm, JoinKind, JoinSpec, Lookup, OrderTarget, OrderTerm, ScalarExpr,
    ScalarFunc, SelectForUpdateSpec, SelectItem, SliceSpec, SqlParam, SubqueryPlan, TableSchema,
    UpdateValue,
};

#[derive(Debug, Clone, PartialEq)]
pub struct CompiledQuery {
    pub empty_result_set: bool,
    pub sql: String,
    pub params: Vec<SqlParam>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SqlExpr {
    IntegerOverflow(ColRef, crate::ir::IntegerOverflow),
    Eq(ColRef, SqlParam),
    IExact(ColRef, String),
    Gt(ColRef, SqlParam),
    Gte(ColRef, SqlParam),
    Lt(ColRef, SqlParam),
    Lte(ColRef, SqlParam),
    InParams(ColRef, Vec<SqlParam>),
    Between(ColRef, SqlParam, SqlParam),
    StrContains(ColRef, String, bool),
    StrStartsWith(ColRef, String, bool),
    StrEndsWith(ColRef, String, bool),
    Regex(ColRef, String, bool),
    IsNull(ColRef),
    IsNotNull(ColRef),
    ScalarCmp {
        lhs: ScalarExpr,
        op: ExprCmpOp,
        rhs: Option<ScalarExpr>,
    },
    ScalarIsNull(ScalarExpr),
    ScalarIsNotNull(ScalarExpr),
    AggCmp {
        agg: AggSpec,
        op: ExprCmpOp,
        rhs: Option<SqlParam>,
    },
    Exists(Box<SubqueryPlan>),
    InSubquery {
        col_ref: ColRef,
        subq: Box<SubqueryPlan>,
    },
    CombinatorSubquery {
        col_ref: ColRef,
        subplan: Box<crate::combinators::CombinatorPlan>,
    },
    ExprInSubquery {
        lhs: ScalarExpr,
        subq: Box<SubqueryPlan>,
    },
    CoverageExt(Box<crate::coverage_ext::CoverageExtSqlExpr>),
    And(Box<SqlExpr>, Box<SqlExpr>),
    Or(Box<SqlExpr>, Box<SqlExpr>),
    Xor(Vec<SqlExpr>),
    Not(Box<SqlExpr>),
    ConstTrue,
    ConstFalse,
}

fn is_prequoted_identifier(identifier: &str) -> bool {
    let bytes = identifier.as_bytes();
    if bytes.len() < 3 || bytes[0] != b'"' || bytes[bytes.len() - 1] != b'"' {
        return false;
    }
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'"' {
            return false;
        }
        i += 1;
        let content_start = i;
        let mut closed = false;
        while i < bytes.len() {
            if bytes[i] == b'"' {
                if i + 1 < bytes.len() && bytes[i + 1] == b'"' {
                    i += 2;
                    continue;
                }
                if i == content_start {
                    return false;
                }
                i += 1;
                closed = true;
                break;
            }
            i += 1;
        }
        if !closed {
            return false;
        }
        if i < bytes.len() {
            if bytes[i] != b'.' {
                return false;
            }
            i += 1;
            if i == bytes.len() {
                return false;
            }
        }
    }
    true
}

pub fn quote_identifier(out: &mut String, identifier: &str) {
    if is_prequoted_identifier(identifier) {
        out.push_str(identifier);
        return;
    }
    out.push('"');
    if !identifier.as_bytes().contains(&b'"') {
        out.push_str(identifier);
    } else {
        for ch in identifier.chars() {
            if ch == '"' {
                out.push('"');
            }
            out.push(ch);
        }
    }
    out.push('"');
}

fn push_qualified_col(out: &mut String, table: &str, col: &str) {
    quote_identifier(out, table);
    out.push('.');
    quote_identifier(out, col);
}

fn resolve_col_qualifier<'a>(
    base_table: &'a str,
    joins: &'a [(JoinSpec, JoinKind)],
    col_ref: &'a ColRef,
) -> (&'a str, &'a str) {
    match &col_ref.join_key {
        None => (base_table, &col_ref.col),
        Some(fk_name) => {
            for (spec, _) in joins {
                if spec.fk_name == *fk_name {
                    return (&spec.target_alias, &col_ref.col);
                }
            }
            (base_table, &col_ref.col)
        }
    }
}

pub(crate) fn push_col_ref(
    out: &mut String,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
) {
    let (tbl, col) = resolve_col_qualifier(base_table, joins, col_ref);
    push_qualified_col(out, tbl, col);
}

pub(crate) fn col_ref_effective_nullable(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
) -> bool {
    col_ref_nullable(schema, joins, col_ref, true)
}

pub(crate) fn col_ref_target_nullable(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
) -> bool {
    col_ref_nullable(schema, joins, col_ref, false)
}

fn col_ref_nullable(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
    include_outer_join: bool,
) -> bool {
    match &col_ref.join_key {
        None => schema.is_nullable(&col_ref.col),
        Some(fk_name) => {
            for (spec, kind) in joins {
                if spec.fk_name == *fk_name {
                    return (include_outer_join && matches!(kind, JoinKind::LeftOuter))
                        || spec.is_target_col_nullable(&col_ref.col);
                }
            }
            true
        }
    }
}

pub fn scalar_expr_can_be_null(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    expr: &ScalarExpr,
) -> bool {
    match expr {
        ScalarExpr::Col(cref) => col_ref_effective_nullable(schema, joins, cref),
        ScalarExpr::OuterCol { .. } | ScalarExpr::OuterExpr { .. } => true,
        ScalarExpr::Lit(param) => param.is_null(),
        ScalarExpr::BinOp { op, left, right } => {
            matches!(op, ArithOp::Div | ArithOp::Mod | ArithOp::Pow)
                || scalar_expr_can_be_null(schema, joins, left)
                || scalar_expr_can_be_null(schema, joins, right)
        }
        ScalarExpr::Coalesce(args) => {
            args.is_empty() || args.iter().all(|a| scalar_expr_can_be_null(schema, joins, a))
        }
        ScalarExpr::UnaryFunc { arg, .. } | ScalarExpr::CastNumeric(arg) => {
            scalar_expr_can_be_null(schema, joins, arg)
        }
        ScalarExpr::NullIf { .. } => true,
        ScalarExpr::Concat(_) => false,
        ScalarExpr::Row(args) => args.iter().any(|a| scalar_expr_can_be_null(schema, joins, a)),
        ScalarExpr::Case { branches, default } => {
            scalar_expr_can_be_null(schema, joins, default)
                || branches
                    .iter()
                    .any(|(_, res)| scalar_expr_can_be_null(schema, joins, res))
        }
        ScalarExpr::Subquery(_) => true,
        ScalarExpr::Exists(_) => false,
        ScalarExpr::Window(w) => crate::windows::window_can_be_null(w),
        ScalarExpr::ExtFunc(f) => crate::windows::ext_func_can_be_null(schema, joins, f),
        ScalarExpr::CoverageExt(c) => {
            crate::coverage_ext::coverage_ext_expr_can_be_null(schema, joins, c)
        }
        ScalarExpr::Agg(agg) => {
            let is_non_null = matches!(agg.func, AggFunc::CountStar | AggFunc::Count { .. })
                || agg.default_val.as_ref().is_some_and(|v| !v.is_null())
                || matches!(
                    agg.func,
                    AggFunc::ArrayAgg {
                        default_elems: Some(_),
                        ..
                    }
                );
            !is_non_null
        }
        ScalarExpr::Neg(inner) | ScalarExpr::Unaliased(inner) => {
            scalar_expr_can_be_null(schema, joins, inner)
        }
        ScalarExpr::JsonExtract { .. } => true,
        ScalarExpr::JsonObject(_) => false,
    }
}

pub fn escape_like(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '\\' | '%' | '_' => {
                out.push('\\');
                out.push(ch);
            }
            _ => out.push(ch),
        }
    }
    out
}

fn compile_lookup_raw(col_ref: &ColRef, lookup: &Lookup) -> SqlExpr {
    match lookup {
        Lookup::IntegerOverflow(overflow) => SqlExpr::IntegerOverflow(col_ref.clone(), *overflow),
        Lookup::Exact(SqlParam::Null) => SqlExpr::IsNull(col_ref.clone()),
        Lookup::Exact(v) => SqlExpr::Eq(col_ref.clone(), v.clone()),
        Lookup::IExact(s) => SqlExpr::IExact(col_ref.clone(), s.clone()),
        Lookup::Gt(v) => SqlExpr::Gt(col_ref.clone(), v.clone()),
        Lookup::Gte(v) => SqlExpr::Gte(col_ref.clone(), v.clone()),
        Lookup::Lt(v) => SqlExpr::Lt(col_ref.clone(), v.clone()),
        Lookup::Lte(v) => SqlExpr::Lte(col_ref.clone(), v.clone()),
        Lookup::InList(vals) => {
            let non_nulls: Vec<SqlParam> = vals.iter().filter(|v| !v.is_null()).cloned().collect();
            if non_nulls.is_empty() {
                SqlExpr::ConstFalse
            } else {
                SqlExpr::InParams(col_ref.clone(), non_nulls)
            }
        }
        Lookup::IsNull(true) => SqlExpr::IsNull(col_ref.clone()),
        Lookup::IsNull(false) => SqlExpr::IsNotNull(col_ref.clone()),
        Lookup::Range(lo, hi) => SqlExpr::Between(col_ref.clone(), lo.clone(), hi.clone()),
        Lookup::Contains(s) => SqlExpr::StrContains(col_ref.clone(), s.clone(), true),
        Lookup::IContains(s) => SqlExpr::StrContains(col_ref.clone(), s.clone(), false),
        Lookup::StartsWith(s) => SqlExpr::StrStartsWith(col_ref.clone(), s.clone(), true),
        Lookup::IStartsWith(s) => SqlExpr::StrStartsWith(col_ref.clone(), s.clone(), false),
        Lookup::EndsWith(s) => SqlExpr::StrEndsWith(col_ref.clone(), s.clone(), true),
        Lookup::IEndsWith(s) => SqlExpr::StrEndsWith(col_ref.clone(), s.clone(), false),
        Lookup::Regex(s) => SqlExpr::Regex(col_ref.clone(), s.clone(), true),
        Lookup::IRegex(s) => SqlExpr::Regex(col_ref.clone(), s.clone(), false),
    }
}

pub fn compile_filter(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    under_negation: bool,
    node: &FilterNode,
) -> SqlExpr {
    match node {
        FilterNode::Atom { col_ref, lookup } => {
            let base = compile_lookup_raw(col_ref, lookup);
            if under_negation
                && col_ref_effective_nullable(schema, joins, col_ref)
                && lookup.can_return_unknown()
            {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::IsNotNull(col_ref.clone())))
            } else {
                base
            }
        }
        FilterNode::ExprCmp {
            lhs,
            op,
            rhs,
            guard_lhs_null,
            guard_rhs_null,
        } => match op {
            ExprCmpOp::IsNull(true) => SqlExpr::ScalarIsNull(lhs.clone()),
            ExprCmpOp::IsNull(false) => SqlExpr::ScalarIsNotNull(lhs.clone()),
            _ => {
                let mut expr = SqlExpr::ScalarCmp {
                    lhs: lhs.clone(),
                    op: *op,
                    rhs: rhs.clone(),
                };
                if under_negation {
                    if *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                        expr = SqlExpr::And(
                            Box::new(expr),
                            Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())),
                        );
                    }
                    if *guard_rhs_null
                        && let Some(r) = rhs
                        && scalar_expr_can_be_null(schema, joins, r)
                    {
                        expr = SqlExpr::And(
                            Box::new(expr),
                            Box::new(SqlExpr::ScalarIsNotNull(r.clone())),
                        );
                    }
                }
                expr
            }
        },
        FilterNode::AggCmp { agg, op, rhs } => SqlExpr::AggCmp {
            agg: agg.clone(),
            op: *op,
            rhs: rhs.clone(),
        },
        FilterNode::Exists(subq) => SqlExpr::Exists(subq.clone()),
        FilterNode::InSubquery { col_ref, subq, .. } => {
            let base = SqlExpr::InSubquery {
                col_ref: col_ref.clone(),
                subq: subq.clone(),
            };
            if under_negation && col_ref_effective_nullable(schema, joins, col_ref) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::IsNotNull(col_ref.clone())))
            } else {
                base
            }
        }
        FilterNode::CombinatorSubquery { col_ref, subplan } => {
            let base = SqlExpr::CombinatorSubquery {
                col_ref: col_ref.clone(),
                subplan: subplan.clone(),
            };
            if under_negation && col_ref_effective_nullable(schema, joins, col_ref) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::IsNotNull(col_ref.clone())))
            } else {
                base
            }
        }
        FilterNode::ExprInSubquery {
            lhs,
            subq,
            guard_lhs_null,
        } => {
            let base = SqlExpr::ExprInSubquery {
                lhs: lhs.clone(),
                subq: subq.clone(),
            };
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(
                    Box::new(base),
                    Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())),
                )
            } else {
                base
            }
        }
        FilterNode::CoverageExt(ext) => {
            crate::coverage_ext::compile_coverage_ext_filter(schema, joins, under_negation, ext)
        }
        FilterNode::Xor(nodes) => SqlExpr::Xor(
            nodes
                .iter()
                .map(|n| compile_filter(schema, joins, under_negation, n))
                .collect(),
        ),
        FilterNode::And(left, right) => SqlExpr::And(
            Box::new(compile_filter(schema, joins, under_negation, left)),
            Box::new(compile_filter(schema, joins, under_negation, right)),
        ),
        FilterNode::Or(left, right) => SqlExpr::Or(
            Box::new(compile_filter(schema, joins, under_negation, left)),
            Box::new(compile_filter(schema, joins, under_negation, right)),
        ),
        FilterNode::TrimmedJoin { inner, .. } => {
            compile_filter(schema, joins, under_negation, inner)
        }
        FilterNode::Not(inner) => SqlExpr::Not(Box::new(compile_filter(
            schema,
            joins,
            !under_negation,
            inner,
        ))),
        FilterNode::AlwaysTrue => SqlExpr::ConstTrue,
        FilterNode::AlwaysFalse => SqlExpr::ConstFalse,
    }
}

#[derive(Clone, Copy)]
pub(crate) struct OuterScope<'a> {
    pub schema: &'a TableSchema,
    pub base_qualifier: &'a str,
    pub joins: &'a [(JoinSpec, JoinKind)],
    pub parent: Option<&'a OuterScope<'a>>,
}

pub(crate) type OuterCtx<'a> = &'a OuterScope<'a>;

fn relation_name(table: &str) -> &str {
    if is_prequoted_identifier(table) {
        let name = &table[1..table.len() - 1];
        name.rsplit_once("\".\"").map_or(name, |(_, last)| last)
    } else {
        table
    }
}

#[cfg(feature = "python")]
pub(crate) fn use_table_qualifiers(base: &str, joins: &mut [JoinSpec]) {
    if joins.is_empty() {
        return;
    }
    let mut used = std::collections::HashSet::from([relation_name(base).to_ascii_lowercase()]);
    for join in joins {
        if is_prequoted_identifier(&join.target_table) {
            continue;
        }
        let name = join.target_table.to_ascii_lowercase();
        if name
            .strip_prefix('j')
            .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
        {
            continue;
        }
        if used.insert(name) {
            join.target_alias.clone_from(&join.target_table);
        }
    }
}

impl OuterScope<'_> {
    fn has_qualifier(&self, alias: &str) -> bool {
        relation_name(self.base_qualifier).eq_ignore_ascii_case(alias)
            || self
                .joins
                .iter()
                .any(|(join, _)| join.target_alias.eq_ignore_ascii_case(alias))
            || self.parent.is_some_and(|parent| parent.has_qualifier(alias))
    }
}

fn alias_subquery_joins(joins: &[(JoinSpec, JoinKind)], prefix: &str) -> Vec<(JoinSpec, JoinKind)> {
    joins
        .iter()
        .map(|(spec, kind)| {
            let mut cloned = spec.clone();
            cloned.target_alias = format!("{prefix}_{}", spec.target_alias);
            (cloned, *kind)
        })
        .collect()
}

#[allow(clippy::too_many_arguments)]
fn push_from_and_joins_aliased(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_alias: Option<&str>,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
) {
    out.push_str(" FROM ");
    quote_identifier(out, &schema.table);
    let effective_base = match base_alias {
        Some(alias) => {
            out.push_str(" AS ");
            quote_identifier(out, alias);
            alias
        }
        None => schema.table.as_str(),
    };
    for (idx, (spec, kind)) in joins.iter().enumerate() {
        match kind {
            JoinKind::Inner => out.push_str(" INNER JOIN "),
            JoinKind::LeftOuter => out.push_str(" LEFT OUTER JOIN "),
        }
        quote_identifier(out, &spec.target_table);
        if spec.target_alias != spec.target_table {
            out.push_str(" AS ");
            quote_identifier(out, &spec.target_alias);
        }
        out.push_str(" ON (");
        let left_qualifier = match &spec.parent_join_key {
            None => effective_base,
            Some(parent_key) => joins[..idx]
                .iter()
                .find(|(s, _)| s.fk_name == *parent_key)
                .map(|(s, _)| s.target_alias.as_str())
                .unwrap_or(effective_base),
        };
        push_qualified_col(out, left_qualifier, &spec.fk_col);
        out.push_str(" = ");
        push_qualified_col(out, &spec.target_alias, &spec.target_pk_col);
        if let Some(extra_cond) = &spec.extra_on {
            let simplified = extra_cond.clone().simplify();
            match simplified {
                FilterNode::AlwaysTrue => {}
                FilterNode::AlwaysFalse => {
                    out.push_str(" AND (1 = 0)");
                }
                other => {
                    let visible_joins = &joins[..=idx];
                    let compiled = compile_filter(schema, visible_joins, false, &other);
                    out.push_str(" AND (");
                    render_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        effective_base,
                        visible_joins,
                        outer_ctx,
                        subq_counter,
                        &compiled,
                    );
                    out.push(')');
                }
            }
        }
        out.push(')');
    }
}

fn ordered_projection<'a>(
    items: &'a [SelectItem],
    groups: &[GroupByTerm],
    ordering: &[OrderTerm],
    distinct: bool,
) -> std::borrow::Cow<'a, [SelectItem]> {
    let mut selected = std::borrow::Cow::Borrowed(items);
    if (distinct && !ordering.is_empty())
        || (!groups.is_empty()
            && ordering
                .iter()
                .any(|term| matches!(term.target, OrderTarget::Expr(_))))
    {
        for item in collect_distinct_extra_select(items, ordering) {
            if distinct
                || matches!(&item, SelectItem::Expr { expr, .. } if groupable_projection(expr))
            {
                selected.to_mut().push(item);
            }
        }
    }
    selected
}

fn subquery_projection(
    subq: &SubqueryPlan,
    omit_ordering: bool,
) -> std::borrow::Cow<'_, [SelectItem]> {
    if omit_ordering {
        return std::borrow::Cow::Borrowed(&subq.select_items);
    }
    ordered_projection(
        &subq.select_items,
        &subq.group_by,
        &subq.order_by,
        subq.distinct,
    )
}

fn push_visible_columns(sql: &mut String, width: usize, exists_mode: bool) {
    sql.push_str("SELECT ");
    if width > 0 {
        for index in 1..=width {
            if index > 1 {
                sql.push_str(", ");
            }
            let _ = write!(sql, "\"col{index}\"");
        }
        if exists_mode {
            sql.push_str(", ");
        }
    }
    if exists_mode {
        sql.push_str("1 AS \"a\"");
    }
    sql.push_str(" FROM (");
}

fn numbered_ordering(subq: &SubqueryPlan, exists_mode: bool) -> Vec<OrderTerm> {
    let mut ordering = subq.order_by.clone();
    for term in &mut ordering {
        if let OrderTarget::Alias(alias) = &mut term.target
            && !exists_mode
            && let Some(idx) = subq.select_items.iter().position(|item| match item {
                SelectItem::Expr { alias: name, .. } => name == alias,
                SelectItem::Agg(agg) => &agg.alias == alias,
                SelectItem::Col(_) => false,
            })
        {
            *alias = format!("col{}", idx + 1);
        }
    }
    ordering
}

fn simplified_filter(filter: &FilterNode, dialect: Dialect) -> Cow<'_, FilterNode> {
    match filter {
        FilterNode::Exists(subq) | FilterNode::InSubquery { subq, .. } => {
            if subq.is_statically_empty() {
                Cow::Borrowed(&FilterNode::AlwaysFalse)
            } else {
                Cow::Borrowed(filter)
            }
        }
        _ if filter.needs_simplify() => Cow::Owned(filter.clone().simplify_for(Some(dialect))),
        _ => Cow::Borrowed(filter),
    }
}

#[allow(clippy::too_many_arguments)]
fn render_subquery_body(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    subq: &SubqueryPlan,
    outer_ctx: OuterCtx<'_>,
    subq_counter: &mut usize,
    exists_mode: bool,
) {
    let simplified_where = &*simplified_filter(&subq.filter, dialect);
    let simplified_having = &*simplified_filter(&subq.having, dialect);
    let resolved_raw = resolve_join_kinds(&subq.joins, simplified_where);
    let (sub_alias, resolved_joins) = loop {
        let alias = format!("u{subq_counter}");
        *subq_counter += 1;
        if outer_ctx.has_qualifier(&alias) {
            continue;
        }
        let joins = alias_subquery_joins(&resolved_raw, &alias);
        if !joins
            .iter()
            .any(|(join, _)| outer_ctx.has_qualifier(&join.target_alias))
        {
            break (alias, joins);
        }
    };

    let distinct_offset = exists_mode && subq.exists_needs_order_columns();
    let preserve_distinct = distinct_offset && dialect == Dialect::Sqlite;
    if preserve_distinct {
        out.push_str("SELECT 1 FROM (");
    }
    let items = subquery_projection(subq, exists_mode && !distinct_offset);
    let wrapped = !exists_mode && items.len() > subq.select_items.len();
    if wrapped {
        push_visible_columns(out, subq.select_items.len(), false);
    }
    let constant_only = exists_mode && !subq.exists_needs_projection();
    if constant_only {
        out.push_str("SELECT 1 AS \"a\"");
    } else {
        out.push_str(if subq.distinct { "SELECT DISTINCT " } else { "SELECT " });
        for (index, item) in items.iter().enumerate() {
            if index > 0 {
                out.push_str(", ");
            }
            match item {
                SelectItem::Col(col_ref) => {
                    push_col_ref(out, &sub_alias, &resolved_joins, col_ref);
                }
                SelectItem::Expr { alias, expr } => {
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        &subq.schema,
                        &sub_alias,
                        &resolved_joins,
                        Some(outer_ctx),
                        subq_counter,
                        expr,
                    );
                    if !wrapped && !alias.is_empty() {
                        out.push_str(" AS ");
                        quote_identifier(out, alias);
                    }
                }
                SelectItem::Agg(agg) => {
                    render_agg_expr_ctx(
                        out,
                        params,
                        dialect,
                        &subq.schema,
                        &sub_alias,
                        &resolved_joins,
                        Some(outer_ctx),
                        subq_counter,
                        agg,
                    );
                    if !wrapped {
                        out.push_str(" AS ");
                        quote_identifier(out, &agg.alias);
                    }
                }
            }
            if wrapped {
                let _ = write!(out, " AS \"col{}\"", index + 1);
            }
        }
        if exists_mode {
            if !items.is_empty() {
                out.push_str(", ");
            }
            out.push_str("1 AS \"a\"");
        }
    }

    push_from_and_joins_aliased(
        out,
        params,
        dialect,
        &subq.schema,
        Some(&sub_alias),
        &resolved_joins,
        Some(outer_ctx),
        subq_counter,
    );

    if !matches!(simplified_where, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(&subq.schema, &resolved_joins, false, simplified_where);
        out.push_str(" WHERE ");
        render_expr_ctx(
            out,
            params,
            dialect,
            &subq.schema,
            &sub_alias,
            &resolved_joins,
            Some(outer_ctx),
            subq_counter,
            &compiled,
        );
    }

    push_group_by_with_order_cols(
        out,
        params,
        dialect,
        &subq.schema,
        &sub_alias,
        &resolved_joins,
        Some(outer_ctx),
        subq_counter,
        if constant_only { None } else { Some(&items) },
        &subq.group_by,
        if exists_mode && !distinct_offset {
            &[]
        } else {
            &subq.order_by
        },
    );

    if !matches!(simplified_having, FilterNode::AlwaysTrue) {
        let compiled_having =
            compile_filter(&subq.schema, &resolved_joins, false, simplified_having);
        out.push_str(" HAVING ");
        render_expr_ctx(
            out,
            params,
            dialect,
            &subq.schema,
            &sub_alias,
            &resolved_joins,
            Some(outer_ctx),
            subq_counter,
            &compiled_having,
        );
    }

    if exists_mode {
        let exists_slice = subq.slice.compose(SliceSpec {
            start: 0,
            stop: Some(1),
        });
        push_limit_offset(out, dialect, exists_slice);
        if preserve_distinct {
            out.push_str(") distinct_rows");
        }
    } else {
        let remapped;
        let ordering = if wrapped {
            remapped = numbered_ordering(subq, false);
            &remapped
        } else {
            &subq.order_by
        };
        push_order_by_ctx(
            out,
            params,
            dialect,
            &subq.schema,
            &sub_alias,
            &resolved_joins,
            Some(outer_ctx),
            subq_counter,
            ordering,
            Some(&items),
            subq.reversed,
            subq.distinct,
        );
        push_limit_offset(out, dialect, subq.slice);
        if wrapped {
            out.push_str(") ordered_rows");
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_scalar_expr_ctx(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    expr: &ScalarExpr,
) {
    match expr {
        ScalarExpr::Col(cref) => push_col_ref(out, base_qualifier, joins, cref),
        ScalarExpr::OuterCol { col_ref, depth } => {
            let mut cur = outer_ctx;
            let hops = depth.saturating_sub(1);
            for _ in 0..hops {
                if let Some(scope) = cur {
                    cur = scope.parent;
                } else {
                    break;
                }
            }
            match cur {
                Some(scope) => push_col_ref(out, scope.base_qualifier, scope.joins, col_ref),
                None => push_col_ref(out, base_qualifier, joins, col_ref),
            }
        }
        ScalarExpr::Unaliased(inner) => render_scalar_expr_ctx(
            out,
            params,
            dialect,
            schema,
            &schema.table,
            joins,
            outer_ctx,
            subq_counter,
            inner,
        ),
        ScalarExpr::OuterExpr { expr: inner, depth } => {
            let mut cur = outer_ctx;
            let hops = depth.saturating_sub(1);
            for _ in 0..hops {
                if let Some(scope) = cur {
                    cur = scope.parent;
                } else {
                    break;
                }
            }
            match cur {
                Some(scope) => render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    scope.schema,
                    scope.base_qualifier,
                    scope.joins,
                    scope.parent,
                    subq_counter,
                    inner,
                ),
                None => render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    inner,
                ),
            }
        }
        ScalarExpr::Lit(SqlParam::Null) => out.push_str("NULL"),
        ScalarExpr::Lit(param) => {
            out.push_str("%s");
            params.push(param.clone());
        }
        ScalarExpr::BinOp { op, left, right } => match (op, dialect) {
            (ArithOp::Pow | ArithOp::BitXor, Dialect::Sqlite) => {
                out.push_str(if matches!(op, ArithOp::Pow) {
                    "(POWER("
                } else {
                    "(BITXOR("
                });
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    left,
                );
                out.push_str(", ");
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    right,
                );
                out.push_str("))");
            }
            _ => {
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
                    left,
                );
                out.push_str(match op {
                    ArithOp::Add => " + ",
                    ArithOp::Sub => " - ",
                    ArithOp::Mul => " * ",
                    ArithOp::Div => " / ",
                    ArithOp::Mod => " %% ",
                    ArithOp::Pow => " ^ ",
                    ArithOp::BitAnd => " & ",
                    ArithOp::BitOr => " | ",
                    ArithOp::BitXor => " # ",
                    ArithOp::ShiftLeft => " << ",
                    ArithOp::ShiftRight => " >> ",
                });
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    right,
                );
                out.push(')');
            }
        },
        ScalarExpr::Coalesce(args) | ScalarExpr::Row(args) => {
            if matches!(expr, ScalarExpr::Coalesce(_)) {
                out.push_str("COALESCE");
            }
            out.push('(');
            for (idx, arg) in args.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    arg,
                );
            }
            out.push(')');
        }
        ScalarExpr::UnaryFunc { func, arg } => {
            let (prefix, suffix) = match func {
                ScalarFunc::Lower => ("LOWER(", ")"),
                ScalarFunc::Upper => ("UPPER(", ")"),
                ScalarFunc::Length => ("LENGTH(", ")"),
                ScalarFunc::SqliteCastReal if dialect == Dialect::Sqlite => ("CAST(", " AS REAL)"),
                ScalarFunc::SqliteCastReal => ("", ""),
            };
            out.push_str(prefix);
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                arg,
            );
            out.push_str(suffix);
        }
        ScalarExpr::NullIf { a, b } => {
            out.push_str("NULLIF(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                a,
            );
            out.push_str(", ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                b,
            );
            out.push(')');
        }
        ScalarExpr::Concat(args) => {
            if args.is_empty() {
                out.push_str("%s");
                params.push(SqlParam::Str(String::new()));
                return;
            }
            out.push('(');
            for (idx, arg) in args.iter().enumerate() {
                if idx > 0 {
                    out.push_str(" || ");
                }
                out.push_str("COALESCE(");
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    arg,
                );
                out.push_str(", %s)");
                params.push(SqlParam::Str(String::new()));
            }
            out.push(')');
        }
        ScalarExpr::Case { branches, default } => {
            let mut fallback = default.as_ref();
            let mut has_condition = false;
            for (cond, then_expr) in branches {
                let simplified = cond.clone().simplify_for_aggregate(Some(dialect));
                match simplified {
                    FilterNode::AlwaysFalse => continue,
                    FilterNode::AlwaysTrue => {
                        fallback = then_expr;
                        break;
                    }
                    _ => {}
                }
                if !has_condition {
                    out.push_str("CASE");
                    has_condition = true;
                }
                let compiled = compile_filter(schema, joins, false, &simplified);
                out.push_str(" WHEN ");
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
                out.push_str(" THEN ");
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    then_expr,
                );
            }
            if has_condition {
                out.push_str(" ELSE ");
            }
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                fallback,
            );
            if has_condition {
                out.push_str(" END");
            }
        }
        ScalarExpr::Subquery(subq) => {
            if subq.is_statically_empty() {
                out.push_str("NULL");
            } else {
                let next_outer = OuterScope {
                    schema,
                    base_qualifier,
                    joins,
                    parent: outer_ctx,
                };
                out.push('(');
                render_subquery_body(
                    out,
                    params,
                    dialect,
                    subq,
                    &next_outer,
                    subq_counter,
                    false,
                );
                out.push(')');
            }
        }
        ScalarExpr::Exists(subq) => {
            if subq.is_statically_empty() {
                out.push_str("(1 = 0)");
            } else {
                let next_outer = OuterScope {
                    schema,
                    base_qualifier,
                    joins,
                    parent: outer_ctx,
                };
                out.push_str("EXISTS(");
                render_subquery_body(
                    out,
                    params,
                    dialect,
                    subq,
                    &next_outer,
                    subq_counter,
                    true,
                );
                out.push(')');
            }
        }
        ScalarExpr::CastNumeric(inner) => match dialect {
            Dialect::Sqlite => {
                out.push_str("CAST(");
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
                out.push_str(" AS NUMERIC)");
            }
            Dialect::Postgres => {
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
            }
        },
        ScalarExpr::Window(spec) => {
            crate::windows::render_window_expr(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                spec,
            );
        }
        ScalarExpr::ExtFunc(func) => {
            crate::windows::render_ext_func_expr(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                func,
            );
        }
        ScalarExpr::CoverageExt(ext) => {
            crate::coverage_ext::render_coverage_ext_expr(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                ext,
            );
        }
        ScalarExpr::Agg(agg) => {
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
        }
        ScalarExpr::Neg(inner) => {
            out.push_str("(-(");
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
        }
        ScalarExpr::JsonExtract {
            col_ref,
            path,
            as_text,
        } => {
            crate::coverage_ext::render_json_extract_expr(
                out,
                params,
                dialect,
                base_qualifier,
                joins,
                col_ref,
                path,
                *as_text,
            );
        }
        ScalarExpr::JsonObject(pairs) => match dialect {
            Dialect::Sqlite => {
                out.push_str("JSON_OBJECT(");
                for (idx, (key, val)) in pairs.iter().enumerate() {
                    if idx > 0 {
                        out.push_str(", ");
                    }
                    out.push_str("%s, ");
                    params.push(SqlParam::Str(key.clone()));
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        val,
                    );
                }
                out.push(')');
            }
            Dialect::Postgres => {
                out.push_str("JSONB_BUILD_OBJECT(");
                for (idx, (key, val)) in pairs.iter().enumerate() {
                    if idx > 0 {
                        out.push_str(", ");
                    }
                    out.push_str("(%s)::text, ");
                    params.push(SqlParam::Str(key.clone()));
                    match val {
                        ScalarExpr::Lit(SqlParam::Str(s)) => {
                            out.push_str("(%s)::text");
                            params.push(SqlParam::Str(s.clone()));
                        }
                        ScalarExpr::Lit(SqlParam::Int(n)) => {
                            out.push_str("(%s)::bigint");
                            params.push(SqlParam::Int(*n));
                        }
                        ScalarExpr::Lit(SqlParam::Float(f)) => {
                            out.push_str("(%s)::double precision");
                            params.push(SqlParam::Float(*f));
                        }
                        ScalarExpr::Lit(SqlParam::Bool(b)) => {
                            out.push_str("(%s)::boolean");
                            params.push(SqlParam::Bool(*b));
                        }
                        _ => render_scalar_expr_ctx(
                            out,
                            params,
                            dialect,
                            schema,
                            base_qualifier,
                            joins,
                            outer_ctx,
                            subq_counter,
                            val,
                        ),
                    }
                }
                out.push(')');
            }
        },
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_agg_expr_ctx(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    agg: &AggSpec,
) {
    let has_default = agg.has_default();
    let decimal_cast = match &agg.default_val {
        Some(SqlParam::DecimalDefault { sqlite_as_real, .. }) if dialect == Dialect::Sqlite => {
            Some(if *sqlite_as_real { "REAL" } else { "NUMERIC" })
        }
        _ => None,
    };
    if decimal_cast.is_some() {
        out.push_str("CAST(COALESCE(CAST(");
    } else if has_default {
        out.push_str("COALESCE(");
    }
    match &agg.func {
        AggFunc::CountStar => out.push_str("COUNT(*)"),
        AggFunc::Count { expr, distinct } => {
            out.push_str(if *distinct { "COUNT(DISTINCT " } else { "COUNT(" });
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::Sum(expr) => {
            out.push_str("SUM(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::SumDistinct(expr) => {
            out.push_str("SUM(DISTINCT ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::Min(expr) => {
            out.push_str("MIN(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::Max(expr) => {
            out.push_str("MAX(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::Avg(expr) => {
            out.push_str("AVG(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::AvgDistinct(expr) => {
            out.push_str("AVG(DISTINCT ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::StringAgg {
            expr,
            delimiter,
            distinct,
            order_by,
        } => {
            out.push_str(if *distinct {
                "STRING_AGG(DISTINCT "
            } else {
                "STRING_AGG("
            });
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push_str(", ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                delimiter,
            );
            if !order_by.is_empty() {
                push_order_by_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    order_by,
                    None,
                    false,
                    false,
                );
            }
            out.push(')');
        }
        AggFunc::ArrayAgg {
            expr,
            distinct,
            order_by,
            ..
        } => {
            out.push_str(if *distinct {
                "ARRAY_AGG(DISTINCT "
            } else {
                "ARRAY_AGG("
            });
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            if !order_by.is_empty() {
                push_order_by_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    order_by,
                    None,
                    false,
                    false,
                );
            }
            out.push(')');
        }
        AggFunc::JSONBAgg {
            expr,
            distinct,
            order_by,
        } => {
            out.push_str(if *distinct {
                "JSONB_AGG(DISTINCT "
            } else {
                "JSONB_AGG("
            });
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            if !order_by.is_empty() {
                push_order_by_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    order_by,
                    None,
                    false,
                    false,
                );
            }
            out.push(')');
        }
        AggFunc::BoolAnd(expr) => {
            out.push_str("BOOL_AND(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::BoolOr(expr) => {
            out.push_str("BOOL_OR(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::BitAnd(expr) => {
            out.push_str("BIT_AND(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::BitOr(expr) => {
            out.push_str("BIT_OR(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
        AggFunc::BitXor(expr) => {
            out.push_str("BIT_XOR(");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                expr,
            );
            out.push(')');
        }
    }
    if let Some(filter_box) = &agg.filter {
        let simplified = filter_box.as_ref().clone().simplify();
        if !matches!(simplified, FilterNode::AlwaysTrue) {
            let compiled = compile_filter(schema, joins, false, &simplified);
            out.push_str(" FILTER (WHERE ");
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
    if let AggFunc::ArrayAgg {
        default_pg_cast,
        default_elems: Some(elems),
        ..
    } = &agg.func
    {
        out.push_str(", ");
        if elems.is_empty() {
            out.push_str("'{}'");
        } else {
            out.push_str("ARRAY[");
            for (idx, el) in elems.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                if el.is_null() {
                    out.push_str("NULL");
                } else {
                    out.push_str("%s");
                    params.push(el.clone());
                }
            }
            out.push(']');
        }
        if let Some(cast_ty) = default_pg_cast {
            out.push_str("::");
            out.push_str(cast_ty);
        }
        out.push(')');
    } else if let (Some(cast), Some(param)) = (decimal_cast, &agg.default_val) {
        out.push_str(" AS NUMERIC), CAST(%s AS ");
        out.push_str(cast);
        out.push_str(")) AS NUMERIC)");
        params.push(param.clone());
    } else if let Some(def_val) = &agg.default_val {
        out.push_str(", ");
        if def_val.is_null() {
            out.push_str("NULL");
        } else if matches!(agg.func, AggFunc::JSONBAgg { .. }) && dialect == Dialect::Postgres {
            out.push_str("(%s)::jsonb");
            params.push(def_val.clone());
        } else if let AggFunc::ArrayAgg {
            default_pg_cast: Some(cast),
            ..
        } = &agg.func
        {
            out.push_str("%s::");
            out.push_str(cast);
            params.push(def_val.clone());
        } else {
            out.push_str("%s");
            params.push(def_val.clone());
        }
        out.push(')');
    }
}

fn render_agg_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    subq_counter: &mut usize,
    agg: &AggSpec,
) {
    render_agg_expr_ctx(
        out,
        params,
        dialect,
        schema,
        &schema.table,
        joins,
        None,
        subq_counter,
        agg,
    );
}

#[allow(clippy::too_many_arguments)]
fn push_like_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
    pattern: String,
    case_sensitive: bool,
) {
    match (dialect, case_sensitive) {
        (Dialect::Sqlite, _) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" LIKE %s ESCAPE '\\'");
            params.push(SqlParam::Str(pattern));
        }
        (Dialect::Postgres, true) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str("::text LIKE %s");
            params.push(SqlParam::Str(pattern));
        }
        (Dialect::Postgres, false) => {
            out.push_str("UPPER(");
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str("::text) LIKE UPPER(%s)");
            params.push(SqlParam::Str(pattern));
        }
    }
}

pub(crate) fn push_cmp_op(out: &mut String, op: ExprCmpOp) {
    match op {
        ExprCmpOp::Eq => out.push_str(" = "),
        ExprCmpOp::Gt => out.push_str(" > "),
        ExprCmpOp::Gte => out.push_str(" >= "),
        ExprCmpOp::Lt => out.push_str(" < "),
        ExprCmpOp::Lte => out.push_str(" <= "),
        ExprCmpOp::IsNull(true) => out.push_str(" IS NULL"),
        ExprCmpOp::IsNull(false) => out.push_str(" IS NOT NULL"),
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_expr_ctx(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    expr: &SqlExpr,
) {
    match expr {
        SqlExpr::IntegerOverflow(col_ref, overflow) => {
            if let (Dialect::Sqlite, Some(value)) = (dialect, overflow.sqlite_value) {
                push_col_ref(out, base_qualifier, joins, col_ref);
                push_cmp_op(out, overflow.op);
                out.push_str("%s");
                params.push(SqlParam::Int(value));
            } else {
                out.push_str(if overflow.matches_all { "1 = 1" } else { "1 = 0" });
            }
        }
        SqlExpr::Eq(col_ref, SqlParam::Bool(value)) if dialect == Dialect::Sqlite => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(if *value { " = 1" } else { " = 0" });
        }
        SqlExpr::Eq(col_ref, v) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" = %s");
            params.push(v.clone());
        }
        SqlExpr::IExact(col_ref, s) => match dialect {
            Dialect::Sqlite => {
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(" LIKE %s ESCAPE '\\'");
                params.push(SqlParam::Str(escape_like(s)));
            }
            Dialect::Postgres => {
                out.push_str("UPPER(");
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str("::text) = UPPER(%s)");
                params.push(SqlParam::Str(s.clone()));
            }
        },
        SqlExpr::Gt(col_ref, v) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" > %s");
            params.push(v.clone());
        }
        SqlExpr::Gte(col_ref, v) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" >= %s");
            params.push(v.clone());
        }
        SqlExpr::Lt(col_ref, v) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" < %s");
            params.push(v.clone());
        }
        SqlExpr::Lte(col_ref, v) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" <= %s");
            params.push(v.clone());
        }
        SqlExpr::InParams(col_ref, vals) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" IN (");
            for (index, val) in vals.iter().enumerate() {
                if index > 0 {
                    out.push_str(", ");
                }
                out.push_str("%s");
                params.push(val.clone());
            }
            out.push(')');
        }
        SqlExpr::Between(col_ref, lo, hi) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" BETWEEN %s AND %s");
            params.push(lo.clone());
            params.push(hi.clone());
        }
        SqlExpr::StrContains(col_ref, s, cs) => {
            let pattern = format!("%{}%", escape_like(s));
            push_like_expr(out, params, dialect, base_qualifier, joins, col_ref, pattern, *cs);
        }
        SqlExpr::StrStartsWith(col_ref, s, cs) => {
            let pattern = format!("{}%", escape_like(s));
            push_like_expr(out, params, dialect, base_qualifier, joins, col_ref, pattern, *cs);
        }
        SqlExpr::StrEndsWith(col_ref, s, cs) => {
            let pattern = format!("%{}", escape_like(s));
            push_like_expr(out, params, dialect, base_qualifier, joins, col_ref, pattern, *cs);
        }
        SqlExpr::Regex(col_ref, s, cs) => match (dialect, cs) {
            (Dialect::Sqlite, true) => {
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(" REGEXP %s");
                params.push(SqlParam::Str(s.clone()));
            }
            (Dialect::Sqlite, false) => {
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(" REGEXP '(?i)' || %s");
                params.push(SqlParam::Str(s.clone()));
            }
            (Dialect::Postgres, true) => {
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str("::text ~ %s");
                params.push(SqlParam::Str(s.clone()));
            }
            (Dialect::Postgres, false) => {
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str("::text ~* %s");
                params.push(SqlParam::Str(s.clone()));
            }
        },
        SqlExpr::IsNull(col_ref) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" IS NULL");
        }
        SqlExpr::IsNotNull(col_ref) => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push_str(" IS NOT NULL");
        }
        SqlExpr::ScalarCmp { lhs, op, rhs } => {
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
            push_cmp_op(out, *op);
            if let Some(r) = rhs {
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    r,
                );
            }
        }
        SqlExpr::ScalarIsNull(e) => {
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                e,
            );
            out.push_str(" IS NULL");
        }
        SqlExpr::ScalarIsNotNull(e) => {
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                e,
            );
            out.push_str(" IS NOT NULL");
        }
        SqlExpr::AggCmp { agg, op, rhs } => {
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
        SqlExpr::Exists(subq) => {
            if subq.is_statically_empty() {
                out.push_str("1 = 0");
            } else {
                let next_outer = OuterScope {
                    schema,
                    base_qualifier,
                    joins,
                    parent: outer_ctx,
                };
                out.push_str("EXISTS(");
                render_subquery_body(
                    out,
                    params,
                    dialect,
                    subq,
                    &next_outer,
                    subq_counter,
                    true,
                );
                out.push(')');
            }
        }
        SqlExpr::InSubquery { col_ref, subq } => {
            if subq.is_statically_empty() {
                out.push_str("1 = 0");
            } else {
                let next_outer = OuterScope {
                    schema,
                    base_qualifier,
                    joins,
                    parent: outer_ctx,
                };
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(" IN (");
                render_subquery_body(
                    out,
                    params,
                    dialect,
                    subq,
                    &next_outer,
                    subq_counter,
                    false,
                );
                out.push(')');
            }
        }
        SqlExpr::CombinatorSubquery { col_ref, subplan } => {
            match crate::combinators::compile_combinator_select(subplan, dialect) {
                Ok(compiled) if compiled.empty_result_set => {
                    out.push_str("1 = 0");
                }
                Ok(compiled) => {
                    push_col_ref(out, base_qualifier, joins, col_ref);
                    out.push_str(" IN (");
                    if dialect == Dialect::Sqlite && subplan.has_order_or_slice() {
                        out.push_str("SELECT \"col1\" FROM (");
                        out.push_str(&compiled.sql);
                        out.push_str(") subquery");
                    } else {
                        out.push_str(&compiled.sql);
                    }
                    out.push(')');
                    params.extend(compiled.params);
                }
                Err(_) => {
                    out.push_str("1 = 0");
                }
            }
        }
        SqlExpr::ExprInSubquery { lhs, subq } => {
            if subq.is_statically_empty() {
                out.push_str("1 = 0");
            } else {
                let next_outer = OuterScope {
                    schema,
                    base_qualifier,
                    joins,
                    parent: outer_ctx,
                };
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
                render_subquery_body(
                    out,
                    params,
                    dialect,
                    subq,
                    &next_outer,
                    subq_counter,
                    false,
                );
                out.push(')');
            }
        }
        SqlExpr::CoverageExt(ext) => {
            crate::coverage_ext::render_coverage_ext_sql_expr(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                ext,
            );
        }
        SqlExpr::Xor(terms) => {
            if terms.is_empty() {
                out.push_str("1 = 0");
                return;
            }
            let mut render = |out: &mut String, term: &SqlExpr| {
                render_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    term,
                );
            };
            out.push('(');
            if terms.len() > 1
                && !terms.iter().any(|term| {
                    matches!(
                        term,
                        SqlExpr::And(..)
                            | SqlExpr::Or(..)
                            | SqlExpr::Not(_)
                            | SqlExpr::Xor(_)
                            | SqlExpr::ConstTrue
                    )
                })
            {
                out.push('(');
                for (i, term) in terms.iter().enumerate() {
                    if i > 0 {
                        out.push_str(" OR ");
                    }
                    render(out, term);
                }
                out.push_str(") AND ");
            }
            out.push('(');
            for (i, term) in terms.iter().enumerate() {
                if i > 0 {
                    out.push_str(" + ");
                }
                out.push_str("CASE WHEN ");
                render(out, term);
                out.push_str(" THEN 1 ELSE 0 END");
            }
            out.push(')');
            if terms.len() > 2 {
                out.push_str(" %% 2");
            }
            out.push_str(" = 1)");
        }
        SqlExpr::And(left, right) => {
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
                left,
            );
            out.push_str(" AND ");
            render_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                right,
            );
            out.push(')');
        }
        SqlExpr::Or(left, right) => {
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
                left,
            );
            out.push_str(" OR ");
            render_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                right,
            );
            out.push(')');
        }
        SqlExpr::Not(inner) => {
            if matches!(inner.as_ref(), SqlExpr::Exists(subq) if !subq.is_statically_empty()) {
                out.push_str("NOT ");
                render_expr_ctx(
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
            } else {
                out.push_str("NOT (");
                render_expr_ctx(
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
        SqlExpr::ConstTrue => out.push_str("1 = 1"),
        SqlExpr::ConstFalse => out.push_str("1 = 0"),
    }
}

pub fn render_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    expr: &SqlExpr,
) {
    let mut subq_counter = 0usize;
    render_expr_ctx(
        out,
        params,
        dialect,
        schema,
        &schema.table,
        joins,
        None,
        &mut subq_counter,
        expr,
    );
}

#[allow(clippy::too_many_arguments)]
fn push_from_and_joins(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    subq_counter: &mut usize,
) {
    push_from_and_joins_aliased(
        out,
        params,
        dialect,
        schema,
        None,
        joins,
        None,
        subq_counter,
    );
}

fn resolve_joins(
    schema: &TableSchema,
    joins: &[JoinSpec],
    simplified_filter: &FilterNode,
) -> Vec<(JoinSpec, JoinKind)> {
    let mut resolved = resolve_join_kinds(joins, simplified_filter);
    if resolved.is_empty() {
        return resolved;
    }
    let base = relation_name(&schema.table);
    if let Some(index) = resolved
        .iter()
        .position(|(join, _)| join.target_alias.eq_ignore_ascii_case(base))
    {
        let mut alias = format!("j{}", resolved.len() + 1);
        while resolved
            .iter()
            .any(|(join, _)| join.target_alias.eq_ignore_ascii_case(&alias))
        {
            alias.push('_');
        }
        resolved[index].0.target_alias = alias;
    }
    resolved
}

pub(crate) fn push_limit_offset(out: &mut String, dialect: Dialect, slice: SliceSpec) {
    match slice.limit() {
        Some(limit) => {
            let _ = write!(out, " LIMIT {limit}");
        }
        None if slice.start > 0 && dialect == Dialect::Sqlite => {
            out.push_str(" LIMIT -1");
        }
        None => {}
    }
    if slice.start > 0 {
        let _ = write!(out, " OFFSET {}", slice.start);
    }
}

#[allow(clippy::too_many_arguments)]
fn push_group_by_with_order_cols(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    select_items: Option<&[SelectItem]>,
    group_by: &[GroupByTerm],
    order_by: &[OrderTerm],
) {
    if group_by.is_empty() {
        return;
    }
    out.push_str(" GROUP BY ");
    let redundant = |col: &ColRef| {
        dialect == Dialect::Postgres
            && group_by.iter().any(|term| {
                matches!(term, GroupByTerm::PrimaryKey(pk)
                    if pk.join_key == col.join_key && pk.col != col.col)
            })
    };
    let mut group_subqueries = *subq_counter;
    let mut emitted_cols: Vec<&ColRef> = Vec::with_capacity(group_by.len() + order_by.len());
    let mut emitted_exprs: Vec<&ScalarExpr> = Vec::new();
    let mut emitted_ordinals: Vec<usize> = Vec::new();
    let mut emitted_count = 0usize;
    for term in group_by {
        match term {
            GroupByTerm::Col(cref) | GroupByTerm::PrimaryKey(cref) => {
                if !redundant(cref) && !emitted_cols.contains(&cref) {
                    if emitted_count > 0 {
                        out.push_str(", ");
                    }
                    push_col_ref(out, base_qualifier, joins, cref);
                    emitted_cols.push(cref);
                    emitted_count += 1;
                }
            }
            GroupByTerm::Expr(expr) => {
                if matches!(expr, ScalarExpr::Col(col) if redundant(col)) {
                    continue;
                }
                if let Some(pos) = select_items.and_then(|items| {
                    items.iter().position(|si| match si {
                        SelectItem::Expr { expr: sel_expr, .. } => sel_expr == expr,
                        _ => false,
                    })
                }) {
                    if !emitted_ordinals.contains(&pos) {
                        if emitted_count > 0 {
                            out.push_str(", ");
                        }
                        let _ = write!(out, "{}", pos + 1);
                        emitted_ordinals.push(pos);
                        emitted_exprs.push(expr);
                        emitted_count += 1;
                    }
                } else if !emitted_exprs.contains(&expr) {
                    if emitted_count > 0 {
                        out.push_str(", ");
                    }
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        &mut group_subqueries,
                        expr,
                    );
                    emitted_exprs.push(expr);
                    emitted_count += 1;
                }
            }
        }
    }
    for (index, item) in select_items.unwrap_or_default().iter().enumerate() {
        if let SelectItem::Expr { expr, .. } = item
            && !emitted_exprs.contains(&expr)
            && !matches!(expr, ScalarExpr::Col(col) if redundant(col))
            && groupable_projection(expr)
        {
            let _ = write!(out, ", {}", index + 1);
            emitted_exprs.push(expr);
        }
    }
    let projected_cols = select_items
        .unwrap_or_default()
        .iter()
        .filter_map(|item| match item {
            SelectItem::Col(col) => Some(col),
            _ => None,
        });
    let ordered_cols = order_by.iter().filter_map(|term| match &term.target {
        OrderTarget::Col(col) | OrderTarget::FixedCol(col) => Some(col),
        _ => None,
    });
    let mut aggregate_cols = Vec::new();
    for term in order_by {
        if let OrderTarget::Expr(expr) = &term.target
            && expr.contains_agg()
        {
            expr.collect_ungrouped_col_refs(&mut aggregate_cols);
        }
    }
    for cref in projected_cols.chain(ordered_cols).chain(&aggregate_cols) {
        if !redundant(cref) && !emitted_cols.contains(&cref) {
            if emitted_count > 0 {
                out.push_str(", ");
            }
            push_col_ref(out, base_qualifier, joins, cref);
            emitted_cols.push(cref);
            emitted_count += 1;
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn push_order_by_ctx(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    order_by: &[OrderTerm],
    select_items: Option<&[SelectItem]>,
    reversed: bool,
    use_agg_ordinal: bool,
) {
    if order_by.is_empty() {
        return;
    }
    out.push_str(" ORDER BY ");
    for (index, term) in order_by.iter().enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        match &term.target {
            OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => {
                push_col_ref(out, base_qualifier, joins, cref)
            }
            OrderTarget::Expr(expr) => {
                if let Some(pos) = select_items.and_then(|items| {
                    items.iter().position(|si| match si {
                        SelectItem::Expr {
                            alias,
                            expr: sel_expr,
                        } => {
                            sel_expr == expr
                                && !(alias.is_empty()
                                    && matches!(
                                        expr,
                                        ScalarExpr::Lit(SqlParam::OrderLiteral(_) | SqlParam::Null)
                                    ))
                        }
                        SelectItem::Col(cref) => matches!(expr, ScalarExpr::Col(c) if c == cref),
                        _ => false,
                    })
                }) {
                    let _ = write!(out, "{}", pos + 1);
                } else if dialect == Dialect::Postgres
                    && matches!(expr, ScalarExpr::Lit(SqlParam::Str(_)))
                {
                    if let ScalarExpr::Lit(SqlParam::Str(s)) = expr {
                        out.push_str("(%s)::text");
                        params.push(SqlParam::Str(s.clone()));
                    }
                } else {
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        expr,
                    );
                }
            }
            OrderTarget::Alias(alias) => quote_identifier(out, alias),
            OrderTarget::Agg(agg) => {
                if use_agg_ordinal
                    && let Some(pos) = select_items.and_then(|items| {
                        items.iter().position(|si| match si {
                            SelectItem::Agg(sa) => sa == agg,
                            _ => false,
                        })
                    })
                {
                    let _ = write!(out, "{}", pos + 1);
                } else {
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
                }
            }
        }
        let reversed = reversed && !matches!(term.target, OrderTarget::FixedCol(_));
        let desc = term.descending ^ reversed;
        out.push_str(if desc { " DESC" } else { " ASC" });
        if let Some(nf) = term.nulls_first {
            let eff_nf = nf ^ reversed;
            out.push_str(if eff_nf { " NULLS FIRST" } else { " NULLS LAST" });
        }
    }
}

fn push_for_update(
    out: &mut String,
    dialect: Dialect,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    for_update: Option<&SelectForUpdateSpec>,
) {
    let Some(spec) = for_update else {
        return;
    };
    if dialect != Dialect::Postgres {
        return;
    }
    out.push_str(if spec.no_key {
        " FOR NO KEY UPDATE"
    } else {
        " FOR UPDATE"
    });
    if !spec.of_join_keys.is_empty() {
        out.push_str(" OF ");
        for (idx, jk) in spec.of_join_keys.iter().enumerate() {
            if idx > 0 {
                out.push_str(", ");
            }
            match jk {
                None => quote_identifier(out, base_table),
                Some(join_key) => {
                    let alias = joins
                        .iter()
                        .find(|(s, _)| s.fk_name == *join_key)
                        .map(|(s, _)| s.target_alias.as_str())
                        .unwrap_or(base_table);
                    quote_identifier(out, alias);
                }
            }
        }
    }
    if spec.nowait {
        out.push_str(" NOWAIT");
    } else if spec.skip_locked {
        out.push_str(" SKIP LOCKED");
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_select(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    compile_select_with_options(
        schema,
        joins,
        dialect,
        select_items,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        distinct,
        &[],
        slice,
        force_empty,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn compile_select_with_options(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    distinct_on: &[ColRef],
    slice: SliceSpec,
    force_empty: bool,
    for_update: Option<&SelectForUpdateSpec>,
) -> CompiledQuery {
    let targets: Vec<DistinctOnTarget> = distinct_on
        .iter()
        .cloned()
        .map(DistinctOnTarget::Col)
        .collect();
    compile_select_with_distinct_targets(
        schema,
        joins,
        dialect,
        select_items,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        distinct,
        &targets,
        slice,
        force_empty,
        for_update,
    )
}

pub(crate) fn collect_distinct_extra_select(
    select_items: &[SelectItem],
    order_by: &[OrderTerm],
) -> Vec<SelectItem> {
    let mut extra: Vec<SelectItem> = Vec::new();
    for term in order_by {
        match &term.target {
            OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => {
                let in_select = select_items.iter().any(|si| match si {
                    SelectItem::Col(c) => c == cref,
                    SelectItem::Expr {
                        expr: ScalarExpr::Col(c),
                        ..
                    } => c == cref,
                    _ => false,
                });
                let in_extra = extra.iter().any(|si| match si {
                    SelectItem::Col(c) => c == cref,
                    _ => false,
                });
                if !in_select && !in_extra {
                    extra.push(SelectItem::Col(cref.clone()));
                }
            }
            OrderTarget::Expr(expr) => {
                let in_select = select_items.iter().any(|si| match si {
                    SelectItem::Expr { expr: sel_expr, .. } => sel_expr == expr,
                    SelectItem::Col(c) => matches!(expr, ScalarExpr::Col(ec) if ec == c),
                    _ => false,
                });
                let in_extra = extra.iter().any(|si| match si {
                    SelectItem::Expr { expr: e, .. } => e == expr,
                    SelectItem::Col(c) => matches!(expr, ScalarExpr::Col(ec) if ec == c),
                    _ => false,
                });
                if !in_select && !in_extra {
                    extra.push(SelectItem::Expr {
                        alias: String::new(),
                        expr: expr.clone(),
                    });
                }
            }
            OrderTarget::Agg(agg) => {
                let in_select = select_items
                    .iter()
                    .any(|si| matches!(si, SelectItem::Agg(sa) if sa == agg));
                let in_extra = extra
                    .iter()
                    .any(|si| matches!(si, SelectItem::Agg(sa) if sa == agg));
                if !in_select && !in_extra {
                    extra.push(SelectItem::Agg(agg.clone()));
                }
            }
            OrderTarget::Alias(_) => {}
        }
    }
    extra
}

fn next_unique_subquery_alias(
    prefix: &str,
    index: usize,
    used: &mut std::collections::HashSet<String>,
) -> String {
    let mut cand = format!("{prefix}{index}");
    let mut suffix = 0usize;
    while !used.insert(cand.clone()) {
        cand = format!("{prefix}{index}_{suffix}");
        suffix += 1;
    }
    cand
}

#[allow(clippy::too_many_arguments)]
pub fn compile_select_with_distinct_targets(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    distinct_on: &[DistinctOnTarget],
    slice: SliceSpec,
    force_empty: bool,
    for_update: Option<&SelectForUpdateSpec>,
) -> CompiledQuery {
    compile_select_internal(
        schema,
        joins,
        dialect,
        select_items,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        distinct,
        distinct_on,
        slice,
        force_empty,
        for_update,
        false,
    )
}

#[allow(clippy::too_many_arguments)]
fn compile_select_internal(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    distinct_on: &[DistinctOnTarget],
    slice: SliceSpec,
    force_empty: bool,
    for_update: Option<&SelectForUpdateSpec>,
    alias_subquery_cols: bool,
) -> CompiledQuery {
    let simplified_where = &*simplified_filter(filter, dialect);
    let simplified_having = &*simplified_filter(having, dialect);
    if force_empty
        || slice.is_empty()
        || matches!(simplified_where, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let resolved_joins = resolve_joins(schema, joins, simplified_where);
    let mut sql = String::with_capacity(128 + select_items.len() * 32 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    let mut subq_counter = 0usize;

    let projection = ordered_projection(
        select_items,
        group_by,
        order_by,
        distinct && distinct_on.is_empty(),
    );
    let effective_select_items = projection.as_ref();

    if !distinct_on.is_empty() && dialect == Dialect::Postgres {
        sql.push_str("SELECT DISTINCT ON (");
        for (idx, target) in distinct_on.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            match target {
                DistinctOnTarget::Col(cref) => {
                    push_col_ref(&mut sql, &schema.table, &resolved_joins, cref)
                }
                DistinctOnTarget::Alias(alias) => quote_identifier(&mut sql, alias),
            }
        }
        sql.push_str(") ");
    } else if distinct {
        sql.push_str("SELECT DISTINCT ");
    } else {
        sql.push_str("SELECT ");
    }

    let mut reserved_aliases: std::collections::HashSet<String> = std::collections::HashSet::new();
    let mut emitted_aliases: std::collections::HashSet<String> = std::collections::HashSet::new();
    let name_ordering = !alias_subquery_cols
        && dialect == Dialect::Postgres
        && distinct
        && (!joins.is_empty()
            || effective_select_items
                .iter()
                .any(|item| matches!(item, SelectItem::Expr { alias, .. } if alias.is_empty())));
    if alias_subquery_cols || name_ordering {
        for item in effective_select_items {
            match item {
                SelectItem::Col(col) if name_ordering && col.join_key.is_none() => {
                    reserved_aliases.insert(col.col.clone());
                }
                SelectItem::Expr { alias, .. } if !alias.is_empty() => {
                    reserved_aliases.insert(alias.clone());
                }
                SelectItem::Agg(agg) if !agg.alias.is_empty() => {
                    reserved_aliases.insert(agg.alias.clone());
                }
                _ => {}
            }
        }
    }
    let need_col_aliases = alias_subquery_cols && (effective_select_items.len() > 1 || distinct);

    for (index, item) in effective_select_items.iter().enumerate() {
        if index > 0 {
            sql.push_str(", ");
        }
        let duplicate = |col: &ColRef| {
            name_ordering && col.join_key.is_some() && reserved_aliases.contains(&col.col)
        };
        match item {
            SelectItem::Col(col_ref) => {
                push_col_ref(&mut sql, &schema.table, &resolved_joins, col_ref);
                if need_col_aliases || duplicate(col_ref) {
                    let chosen = next_unique_subquery_alias("__c", index, &mut reserved_aliases);
                    emitted_aliases.insert(chosen.clone());
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &chosen);
                }
            }
            SelectItem::Expr { alias, expr } => {
                render_scalar_expr_ctx(
                    &mut sql,
                    &mut params,
                    dialect,
                    schema,
                    &schema.table,
                    &resolved_joins,
                    None,
                    &mut subq_counter,
                    expr,
                );
                if alias.is_empty() {
                    if alias_subquery_cols || name_ordering {
                        let chosen =
                            next_unique_subquery_alias("__co", index, &mut reserved_aliases);
                        emitted_aliases.insert(chosen.clone());
                        sql.push_str(" AS ");
                        quote_identifier(&mut sql, &chosen);
                    }
                } else if alias_subquery_cols && !emitted_aliases.insert(alias.clone()) {
                    let chosen = next_unique_subquery_alias("__c", index, &mut reserved_aliases);
                    emitted_aliases.insert(chosen.clone());
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &chosen);
                } else {
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, alias);
                }
            }
            SelectItem::Agg(agg) => {
                render_agg_expr(
                    &mut sql,
                    &mut params,
                    dialect,
                    schema,
                    &resolved_joins,
                    &mut subq_counter,
                    agg,
                );
                if alias_subquery_cols && !emitted_aliases.insert(agg.alias.clone()) {
                    let chosen = next_unique_subquery_alias("__c", index, &mut reserved_aliases);
                    emitted_aliases.insert(chosen.clone());
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &chosen);
                } else {
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &agg.alias);
                }
            }
        }
    }
    push_from_and_joins(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &resolved_joins,
        &mut subq_counter,
    );

    if !matches!(simplified_where, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, simplified_where);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    push_group_by_with_order_cols(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &schema.table,
        &resolved_joins,
        None,
        &mut subq_counter,
        Some(effective_select_items),
        group_by,
        order_by,
    );

    if !matches!(simplified_having, FilterNode::AlwaysTrue) {
        let compiled_having = compile_filter(schema, &resolved_joins, false, simplified_having);
        sql.push_str(" HAVING ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled_having,
        );
    }

    if !alias_subquery_cols || slice.is_sliced() || !distinct_on.is_empty() {
        push_order_by_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            order_by,
            Some(effective_select_items),
            reversed,
            distinct && distinct_on.is_empty(),
        );
    }
    push_limit_offset(&mut sql, dialect, slice);
    push_for_update(&mut sql, dialect, &schema.table, &resolved_joins, for_update);

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

enum QualifyInnerProj<'a> {
    Col(&'a ColRef),
    Expr(&'a ScalarExpr),
    Agg(&'a AggSpec),
}

fn rewrite_qualify_scalar(
    expr: &ScalarExpr,
    alias_map: &std::collections::HashMap<String, String>,
) -> ScalarExpr {
    match expr {
        ScalarExpr::Col(ColRef {
            join_key: None,
            col,
        }) => match alias_map.get(col) {
            Some(mapped) => ScalarExpr::Col(ColRef::base(mapped.clone())),
            None => expr.clone(),
        },
        ScalarExpr::BinOp { op, left, right } => ScalarExpr::BinOp {
            op: *op,
            left: Box::new(rewrite_qualify_scalar(left, alias_map)),
            right: Box::new(rewrite_qualify_scalar(right, alias_map)),
        },
        ScalarExpr::Coalesce(args) => ScalarExpr::Coalesce(
            args.iter()
                .map(|arg| rewrite_qualify_scalar(arg, alias_map))
                .collect(),
        ),
        ScalarExpr::CoverageExt(ext) => {
            let mut rewritten = ext.clone();
            crate::coverage_ext::visit_coverage_ext_expr_mut(
                &mut rewritten,
                &mut |arg| *arg = rewrite_qualify_scalar(arg, alias_map),
                &mut |node| *node = rewrite_qualify_filter(node, alias_map),
            );
            ScalarExpr::CoverageExt(rewritten)
        }
        ScalarExpr::CastNumeric(inner) => {
            ScalarExpr::CastNumeric(Box::new(rewrite_qualify_scalar(inner, alias_map)))
        }
        ScalarExpr::Neg(inner) => {
            ScalarExpr::Neg(Box::new(rewrite_qualify_scalar(inner, alias_map)))
        }
        ScalarExpr::JsonObject(pairs) => ScalarExpr::JsonObject(
            pairs
                .iter()
                .map(|(k, v)| (k.clone(), rewrite_qualify_scalar(v, alias_map)))
                .collect(),
        ),
        other => other.clone(),
    }
}

fn rewrite_qualify_filter(
    node: &FilterNode,
    alias_map: &std::collections::HashMap<String, String>,
) -> FilterNode {
    match node {
        FilterNode::Atom { col_ref, lookup } => {
            let next_ref = if col_ref.join_key.is_none() {
                match alias_map.get(&col_ref.col) {
                    Some(mapped) => ColRef::base(mapped.clone()),
                    None => col_ref.clone(),
                }
            } else {
                col_ref.clone()
            };
            FilterNode::Atom {
                col_ref: next_ref,
                lookup: lookup.clone(),
            }
        }
        FilterNode::ExprCmp {
            lhs,
            op,
            rhs,
            guard_lhs_null,
            guard_rhs_null,
        } => FilterNode::ExprCmp {
            lhs: rewrite_qualify_scalar(lhs, alias_map),
            op: *op,
            rhs: rhs.as_ref().map(|r| rewrite_qualify_scalar(r, alias_map)),
            guard_lhs_null: *guard_lhs_null,
            guard_rhs_null: *guard_rhs_null,
        },
        FilterNode::ExprInSubquery {
            lhs,
            subq,
            guard_lhs_null,
        } => FilterNode::ExprInSubquery {
            lhs: rewrite_qualify_scalar(lhs, alias_map),
            subq: subq.clone(),
            guard_lhs_null: *guard_lhs_null,
        },
        FilterNode::CoverageExt(ext) => {
            let next_ext = match ext.as_ref() {
                crate::coverage_ext::CoverageExtFilter::ExprInList {
                    lhs,
                    values,
                    guard_lhs_null,
                } => crate::coverage_ext::CoverageExtFilter::ExprInList {
                    lhs: rewrite_qualify_scalar(lhs, alias_map),
                    values: values.clone(),
                    guard_lhs_null: *guard_lhs_null,
                },
                crate::coverage_ext::CoverageExtFilter::ExprRange {
                    lhs,
                    lo,
                    hi,
                    guard_lhs_null,
                } => crate::coverage_ext::CoverageExtFilter::ExprRange {
                    lhs: rewrite_qualify_scalar(lhs, alias_map),
                    lo: lo.clone(),
                    hi: hi.clone(),
                    guard_lhs_null: *guard_lhs_null,
                },
                crate::coverage_ext::CoverageExtFilter::ExprTextLookup {
                    lhs,
                    op,
                    pattern,
                    guard_lhs_null,
                    strip_hyphens_sqlite,
                } => crate::coverage_ext::CoverageExtFilter::ExprTextLookup {
                    lhs: rewrite_qualify_scalar(lhs, alias_map),
                    op: *op,
                    pattern: pattern.clone(),
                    guard_lhs_null: *guard_lhs_null,
                    strip_hyphens_sqlite: *strip_hyphens_sqlite,
                },
                crate::coverage_ext::CoverageExtFilter::ExprRangeExpr {
                    lhs,
                    lo,
                    hi,
                    guard_lhs_null,
                } => crate::coverage_ext::CoverageExtFilter::ExprRangeExpr {
                    lhs: rewrite_qualify_scalar(lhs, alias_map),
                    lo: rewrite_qualify_scalar(lo, alias_map),
                    hi: rewrite_qualify_scalar(hi, alias_map),
                    guard_lhs_null: *guard_lhs_null,
                },
                crate::coverage_ext::CoverageExtFilter::ExprTextLookupExpr {
                    lhs,
                    op,
                    rhs,
                    guard_lhs_null,
                    guard_rhs_null,
                    strip_hyphens_sqlite,
                } => crate::coverage_ext::CoverageExtFilter::ExprTextLookupExpr {
                    lhs: rewrite_qualify_scalar(lhs, alias_map),
                    op: *op,
                    rhs: rewrite_qualify_scalar(rhs, alias_map),
                    guard_lhs_null: *guard_lhs_null,
                    guard_rhs_null: *guard_rhs_null,
                    strip_hyphens_sqlite: *strip_hyphens_sqlite,
                },
                other => other.clone(),
            };
            FilterNode::CoverageExt(Box::new(next_ext))
        }
        FilterNode::And(l, r) => FilterNode::And(
            Box::new(rewrite_qualify_filter(l, alias_map)),
            Box::new(rewrite_qualify_filter(r, alias_map)),
        ),
        FilterNode::Xor(nodes) => FilterNode::Xor(
            nodes
                .iter()
                .map(|n| rewrite_qualify_filter(n, alias_map))
                .collect(),
        ),
        FilterNode::Or(l, r) => FilterNode::Or(
            Box::new(rewrite_qualify_filter(l, alias_map)),
            Box::new(rewrite_qualify_filter(r, alias_map)),
        ),
        FilterNode::TrimmedJoin {
            key,
            is_null,
            inner,
        } => FilterNode::TrimmedJoin {
            key: key.clone(),
            is_null: *is_null,
            inner: Box::new(rewrite_qualify_filter(inner, alias_map)),
        },
        FilterNode::Not(inner) => {
            FilterNode::Not(Box::new(rewrite_qualify_filter(inner, alias_map)))
        }
        other => other.clone(),
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_qualify_select(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    qualify: &FilterNode,
    qualify_exprs: &[(String, ScalarExpr)],
    order_by: &[OrderTerm],
    reversed: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    compile_qualify_select_with_options(
        schema, joins, dialect, select_items, filter, group_by, having, qualify, qualify_exprs,
        order_by, reversed, false, slice, force_empty,
    )
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn compile_qualify_select_with_options(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    qualify: &FilterNode,
    qualify_exprs: &[(String, ScalarExpr)],
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified_where = filter.clone().simplify_for(Some(dialect));
    let simplified_having = having.clone().simplify_for(Some(dialect));
    let simplified_qualify = qualify.clone().simplify();
    if force_empty
        || slice.is_empty()
        || matches!(simplified_where, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
        || matches!(simplified_qualify, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }
    if matches!(simplified_qualify, FilterNode::AlwaysTrue) {
        return compile_select_with_options(
            schema,
            joins,
            dialect,
            select_items,
            &simplified_where,
            group_by,
            &simplified_having,
            order_by,
            reversed,
            distinct,
            &[],
            slice,
            false,
            None,
        );
    }

    let resolved_joins = resolve_joins(schema, joins, &simplified_where);
    let mut inner_projs: Vec<(String, QualifyInnerProj<'_>)> =
        Vec::with_capacity(select_items.len() + qualify_exprs.len() + order_by.len());
    let mut outer_aliases: Vec<String> = Vec::with_capacity(select_items.len());
    let mut alias_map: std::collections::HashMap<String, String> =
        std::collections::HashMap::new();

    for (idx, item) in select_items.iter().enumerate() {
        let inner_alias = format!("__q{idx}");
        match item {
            SelectItem::Col(cref) => {
                inner_projs.push((inner_alias.clone(), QualifyInnerProj::Col(cref)));
            }
            SelectItem::Expr { expr, .. } => {
                inner_projs.push((inner_alias.clone(), QualifyInnerProj::Expr(expr)));
            }
            SelectItem::Agg(agg) => {
                inner_projs.push((inner_alias.clone(), QualifyInnerProj::Agg(agg)));
            }
        }
        outer_aliases.push(inner_alias);
    }

    let mut extra_win_idx = 0usize;
    for (q_alias, q_expr) in qualify_exprs {
        if alias_map.contains_key(q_alias) {
            continue;
        }
        let existing = select_items.iter().enumerate().find_map(|(idx, item)| match item {
            SelectItem::Expr { alias, expr } if alias == q_alias && expr == q_expr => {
                Some(format!("__q{idx}"))
            }
            _ => None,
        });
        if let Some(found) = existing {
            alias_map.insert(q_alias.clone(), found);
        } else {
            let hidden = format!("__qw{extra_win_idx}");
            extra_win_idx += 1;
            inner_projs.push((hidden.clone(), QualifyInnerProj::Expr(q_expr)));
            alias_map.insert(q_alias.clone(), hidden);
        }
    }

    let mut outer_order: Vec<(String, bool, Option<bool>)> = Vec::with_capacity(order_by.len());
    let mut extra_ord_idx = 0usize;
    for term in order_by {
        let reversed = reversed && !matches!(term.target, OrderTarget::FixedCol(_));
        let eff_desc = term.descending ^ reversed;
        let eff_nulls = term.nulls_first.map(|nf| nf ^ reversed);
        let resolved_alias = match &term.target {
            OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => {
                if let Some(idx) = select_items.iter().position(|item| match item {
                    SelectItem::Col(c) => c == cref,
                    _ => false,
                }) {
                    format!("__q{idx}")
                } else {
                    let hidden = format!("__qo{extra_ord_idx}");
                    extra_ord_idx += 1;
                    inner_projs.push((hidden.clone(), QualifyInnerProj::Col(cref)));
                    hidden
                }
            }
            OrderTarget::Alias(a) => {
                if let Some(idx) = select_items.iter().position(|item| match item {
                    SelectItem::Expr { alias, .. } => alias == a,
                    SelectItem::Agg(agg) => agg.alias == *a,
                    SelectItem::Col(_) => false,
                }) {
                    format!("__q{idx}")
                } else if let Some(mapped) = alias_map.get(a) {
                    mapped.clone()
                } else {
                    a.clone()
                }
            }
            OrderTarget::Expr(e) => {
                if let Some(idx) = select_items.iter().position(|item| match item {
                    SelectItem::Expr { expr, .. } => expr == e,
                    _ => false,
                }) {
                    format!("__q{idx}")
                } else if let Some(mapped) = qualify_exprs
                    .iter()
                    .find(|(_, qe)| qe == e)
                    .and_then(|(qa, _)| alias_map.get(qa))
                {
                    mapped.clone()
                } else {
                    let hidden = format!("__qo{extra_ord_idx}");
                    extra_ord_idx += 1;
                    inner_projs.push((hidden.clone(), QualifyInnerProj::Expr(e)));
                    hidden
                }
            }
            OrderTarget::Agg(a) => {
                if let Some(idx) = select_items.iter().position(|item| match item {
                    SelectItem::Agg(sa) => sa == a,
                    _ => false,
                }) {
                    format!("__q{idx}")
                } else {
                    let hidden = format!("__qo{extra_ord_idx}");
                    extra_ord_idx += 1;
                    inner_projs.push((hidden.clone(), QualifyInnerProj::Agg(a)));
                    hidden
                }
            }
        };
        outer_order.push((resolved_alias, eff_desc, eff_nulls));
    }

    let mut params = Vec::new();
    let mut subq_counter = 0usize;
    let mut inner_sql = String::with_capacity(256 + resolved_joins.len() * 96);
    inner_sql.push_str(if distinct { "SELECT DISTINCT " } else { "SELECT " });
    for (idx, (alias, proj)) in inner_projs.iter().enumerate() {
        if idx > 0 {
            inner_sql.push_str(", ");
        }
        match proj {
            QualifyInnerProj::Col(cref) => {
                push_col_ref(&mut inner_sql, &schema.table, &resolved_joins, cref);
            }
            QualifyInnerProj::Expr(expr) => {
                render_scalar_expr_ctx(
                    &mut inner_sql,
                    &mut params,
                    dialect,
                    schema,
                    &schema.table,
                    &resolved_joins,
                    None,
                    &mut subq_counter,
                    expr,
                );
            }
            QualifyInnerProj::Agg(agg) => {
                render_agg_expr(
                    &mut inner_sql,
                    &mut params,
                    dialect,
                    schema,
                    &resolved_joins,
                    &mut subq_counter,
                    agg,
                );
            }
        }
        inner_sql.push_str(" AS ");
        quote_identifier(&mut inner_sql, alias);
    }

    push_from_and_joins(
        &mut inner_sql,
        &mut params,
        dialect,
        schema,
        &resolved_joins,
        &mut subq_counter,
    );

    if !matches!(simplified_where, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, &simplified_where);
        inner_sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut inner_sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    push_group_by_with_order_cols(
        &mut inner_sql,
        &mut params,
        dialect,
        schema,
        &schema.table,
        &resolved_joins,
        None,
        &mut subq_counter,
        None,
        group_by,
        &[],
    );

    if !matches!(simplified_having, FilterNode::AlwaysTrue) {
        let compiled_having = compile_filter(schema, &resolved_joins, false, &simplified_having);
        inner_sql.push_str(" HAVING ");
        render_expr_ctx(
            &mut inner_sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled_having,
        );
    }

    let qualify_schema = TableSchema {
        table: "qualify".to_string(),
        pk_column: "__q0".to_string(),
        default_columns: Vec::new(),
        default_ordering: Vec::new(),
        nullable_by_col: std::collections::HashMap::new(),
    };
    let rewritten_qualify = rewrite_qualify_filter(&simplified_qualify, &alias_map);
    let compiled_qualify = compile_filter(&qualify_schema, &[], false, &rewritten_qualify);

    let mut sql = String::with_capacity(inner_sql.len() + 128);
    sql.push_str("SELECT ");
    for (idx, alias) in outer_aliases.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        push_qualified_col(&mut sql, "qualify", alias);
    }
    sql.push_str(" FROM (");
    sql.push_str(&inner_sql);
    sql.push_str(") \"qualify\" WHERE ");
    render_expr_ctx(
        &mut sql,
        &mut params,
        dialect,
        &qualify_schema,
        "qualify",
        &[],
        None,
        &mut subq_counter,
        &compiled_qualify,
    );

    if !outer_order.is_empty() {
        sql.push_str(" ORDER BY ");
        for (idx, (alias, desc, nulls_first)) in outer_order.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            push_qualified_col(&mut sql, "qualify", alias);
            sql.push_str(if *desc { " DESC" } else { " ASC" });
            if let Some(nf) = nulls_first {
                sql.push_str(if *nf { " NULLS FIRST" } else { " NULLS LAST" });
            }
        }
    }

    push_limit_offset(&mut sql, dialect, slice);

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_qualify_count(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    qualify: &FilterNode,
    qualify_exprs: &[(String, ScalarExpr)],
    order_by: &[OrderTerm],
    reversed: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified_where = filter.clone().simplify_for(Some(dialect));
    let simplified_having = having.clone().simplify_for(Some(dialect));
    let simplified_qualify = qualify.clone().simplify();
    if force_empty
        || slice.is_empty()
        || matches!(simplified_where, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
        || matches!(simplified_qualify, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }
    if matches!(simplified_qualify, FilterNode::AlwaysTrue) {
        return compile_count_with_options(
            schema,
            joins,
            dialect,
            select_items,
            &simplified_where,
            group_by,
            &simplified_having,
            order_by,
            reversed,
            false,
            &[],
            slice,
            false,
        );
    }
    let pk_only = [SelectItem::Col(ColRef::base(&schema.pk_column))];
    let eff_order: &[OrderTerm] = if slice.is_sliced() { order_by } else { &[] };
    let inner = compile_qualify_select(
        schema,
        joins,
        dialect,
        &pk_only,
        &simplified_where,
        group_by,
        &simplified_having,
        &simplified_qualify,
        qualify_exprs,
        eff_order,
        if slice.is_sliced() { reversed } else { false },
        slice,
        false,
    );
    CompiledQuery {
        empty_result_set: false,
        sql: format!("SELECT COUNT(*) FROM ({}) subquery", inner.sql),
        params: inner.params,
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_qualify_exists(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    qualify: &FilterNode,
    qualify_exprs: &[(String, ScalarExpr)],
    order_by: &[OrderTerm],
    reversed: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified_where = filter.clone().simplify_for(Some(dialect));
    let simplified_having = having.clone().simplify_for(Some(dialect));
    let simplified_qualify = qualify.clone().simplify();
    if force_empty
        || slice.is_empty()
        || matches!(simplified_where, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
        || matches!(simplified_qualify, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }
    if matches!(simplified_qualify, FilterNode::AlwaysTrue) {
        return compile_exists_with_options(
            schema,
            joins,
            dialect,
            &simplified_where,
            group_by,
            &simplified_having,
            order_by,
            reversed,
            &[],
            slice,
            false,
            None,
        );
    }
    let exists_slice = if slice.is_sliced() {
        slice.compose(SliceSpec {
            start: 0,
            stop: Some(1),
        })
    } else {
        SliceSpec {
            start: 0,
            stop: Some(1),
        }
    };
    let pk_only = [SelectItem::Col(ColRef::base(&schema.pk_column))];
    compile_qualify_select(
        schema,
        joins,
        dialect,
        &pk_only,
        &simplified_where,
        group_by,
        &simplified_having,
        &simplified_qualify,
        qualify_exprs,
        &[],
        false,
        exists_slice,
        false,
    )
}

pub fn compile_subquery_for_combinator(
    subq: &SubqueryPlan,
    dialect: Dialect,
    exists_mode: bool,
) -> CompiledQuery {
    let projection = if exists_mode {
        Projection::Exists { has_fields: false }
    } else {
        Projection::Rows
    };
    compile_combinator_leaf(subq, dialect, projection)
}

pub(crate) fn compile_combinator_leaf(
    subq: &SubqueryPlan,
    dialect: Dialect,
    projection: Projection,
) -> CompiledQuery {
    let exists_mode = projection != Projection::Rows;
    let simplified_where = subq.filter.clone().simplify_for(Some(dialect));
    let simplified_having = subq.having.clone().simplify_for(Some(dialect));
    if subq.force_empty
        || subq.slice.is_empty()
        || matches!(simplified_where, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let resolved_joins = resolve_joins(&subq.schema, &subq.joins, &simplified_where);
    let mut sql = String::with_capacity(256 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    let mut subq_counter = 0usize;

    let constant_only = matches!(projection, Projection::Exists { .. })
        && !(subq.distinct && subq.slice.is_sliced());
    let ordering = if exists_mode && !subq.slice.is_sliced() {
        &[][..]
    } else {
        subq.combinator_projection_ordering()
    };
    let items = ordered_projection(&subq.select_items, &subq.group_by, ordering, subq.distinct);
    let wrapped = !subq.distinct && items.len() > subq.select_items.len();
    if wrapped {
        let width = if constant_only {
            0
        } else {
            subq.select_items.len()
        };
        push_visible_columns(&mut sql, width, exists_mode);
    }
    let constant_only = constant_only && !wrapped;
    let exists_mode = exists_mode && !wrapped;
    sql.push_str(if subq.distinct { "SELECT DISTINCT " } else { "SELECT " });
    if constant_only {
        sql.push_str("1 AS \"a\"");
    } else {
        for (index, item) in items.iter().enumerate() {
            if index > 0 {
                sql.push_str(", ");
            }
            let col_alias = format!("col{}", index + 1);
            match item {
                SelectItem::Col(col_ref) => {
                    push_col_ref(&mut sql, &subq.schema.table, &resolved_joins, col_ref);
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &col_alias);
                }
                SelectItem::Expr { expr, .. } => {
                    render_scalar_expr_ctx(
                        &mut sql,
                        &mut params,
                        dialect,
                        &subq.schema,
                        &subq.schema.table,
                        &resolved_joins,
                        None,
                        &mut subq_counter,
                        expr,
                    );
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &col_alias);
                }
                SelectItem::Agg(agg) => {
                    render_agg_expr(
                        &mut sql,
                        &mut params,
                        dialect,
                        &subq.schema,
                        &resolved_joins,
                        &mut subq_counter,
                        agg,
                    );
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &col_alias);
                }
            }
        }
    }

    if exists_mode && !constant_only {
        sql.push_str(", 1 AS \"a\"");
    }

    push_from_and_joins(
        &mut sql,
        &mut params,
        dialect,
        &subq.schema,
        &resolved_joins,
        &mut subq_counter,
    );

    if !matches!(simplified_where, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(&subq.schema, &resolved_joins, false, &simplified_where);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            &subq.schema,
            &subq.schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    push_group_by_with_order_cols(
        &mut sql,
        &mut params,
        dialect,
        &subq.schema,
        &subq.schema.table,
        &resolved_joins,
        None,
        &mut subq_counter,
        if constant_only { None } else { Some(&items) },
        &subq.group_by,
        ordering,
    );

    if !matches!(simplified_having, FilterNode::AlwaysTrue) {
        let compiled_having =
            compile_filter(&subq.schema, &resolved_joins, false, &simplified_having);
        sql.push_str(" HAVING ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            &subq.schema,
            &subq.schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled_having,
        );
    }

    if !subq.order_by.is_empty() && (!exists_mode || subq.slice.is_sliced()) {
        let remapped = numbered_ordering(subq, exists_mode);
        push_order_by_ctx(
            &mut sql,
            &mut params,
            dialect,
            &subq.schema,
            &subq.schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &remapped,
            if constant_only { None } else { Some(&items) },
            subq.reversed,
            subq.distinct,
        );
    }

    push_limit_offset(&mut sql, dialect, subq.slice);
    if wrapped {
        sql.push_str(") ordered_rows");
    }

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

pub(crate) fn aggregate_projection(
    schema: &TableSchema,
    qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    dialect: Dialect,
    items: &[SelectItem],
) -> (String, Vec<SqlParam>, usize) {
    let mut sql = String::with_capacity(192 + items.len() * 48);
    let mut params = Vec::new();
    let mut subq_counter = 0usize;
    sql.push_str("SELECT ");
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        match item {
            SelectItem::Col(col_ref) => {
                push_col_ref(&mut sql, qualifier, joins, col_ref);
            }
            SelectItem::Expr { alias, expr } => {
                render_scalar_expr_ctx(
                    &mut sql,
                    &mut params,
                    dialect,
                    schema,
                    qualifier,
                    joins,
                    None,
                    &mut subq_counter,
                    expr,
                );
                sql.push_str(" AS ");
                quote_identifier(&mut sql, alias);
            }
            SelectItem::Agg(agg) => {
                render_agg_expr_ctx(
                    &mut sql,
                    &mut params,
                    dialect,
                    schema,
                    qualifier,
                    joins,
                    None,
                    &mut subq_counter,
                    agg,
                );
                sql.push_str(" AS ");
                quote_identifier(&mut sql, &agg.alias);
            }
        }
    }
    (sql, params, subq_counter)
}

pub(crate) fn aggregate_items_with_defaults(
    items: &[SelectItem],
    dialect: Dialect,
) -> std::borrow::Cow<'_, [SelectItem]> {
    let mut projection = std::borrow::Cow::Borrowed(items);
    for (idx, item) in items.iter().enumerate() {
        let SelectItem::Agg(agg) = item else {
            continue;
        };
        if !agg.has_empty_filter(Some(dialect))
            || matches!(
                agg.func,
                AggFunc::ArrayAgg { .. } | AggFunc::JSONBAgg { .. }
            )
        {
            continue;
        }
        let expr = match (&agg.func, &agg.default_val) {
            (AggFunc::CountStar | AggFunc::Count { .. }, _) => ScalarExpr::Lit(SqlParam::Int(0)),
            (_, Some(value)) => ScalarExpr::Coalesce(vec![
                ScalarExpr::Lit(SqlParam::Null),
                ScalarExpr::Lit(value.clone()),
            ]),
            _ => ScalarExpr::Lit(SqlParam::Null),
        };
        projection.to_mut()[idx] = SelectItem::Expr {
            alias: agg.alias.clone(),
            expr,
        };
    }
    projection
}

pub fn compile_aggregate_items(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    items: &[SelectItem],
    filter: &FilterNode,
    force_empty: bool,
    elide_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify_for_aggregate(Some(dialect));
    if items.is_empty() {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }
    let is_empty_filter = force_empty || matches!(simplified, FilterNode::AlwaysFalse);
    if is_empty_filter && elide_empty {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let join_filter = if is_empty_filter {
        &FilterNode::AlwaysFalse
    } else {
        &simplified
    };
    let resolved_joins = resolve_joins(schema, joins, join_filter);
    let projection = aggregate_items_with_defaults(items, dialect);
    let (mut sql, mut params, mut subq_counter) =
        aggregate_projection(schema, &schema.table, &resolved_joins, dialect, &projection);
    push_from_and_joins(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &resolved_joins,
        &mut subq_counter,
    );
    if is_empty_filter {
        sql.push_str(" WHERE 1 = 0");
    } else if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, &simplified);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    if matches!(projection, std::borrow::Cow::Owned(_)) {
        sql.push_str(" LIMIT 1");
    }

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

pub fn compile_aggregate(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    aggs: &[AggSpec],
    filter: &FilterNode,
    force_empty: bool,
) -> CompiledQuery {
    let items: Vec<SelectItem> = aggs.iter().cloned().map(SelectItem::Agg).collect();
    compile_aggregate_items(schema, joins, dialect, &items, filter, force_empty, true)
}

#[allow(clippy::too_many_arguments)]
pub fn compile_count(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    compile_count_with_options(
        schema,
        joins,
        dialect,
        select_items,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        distinct,
        &[],
        slice,
        force_empty,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn compile_count_with_options(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    distinct_on: &[ColRef],
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let targets: Vec<DistinctOnTarget> = distinct_on
        .iter()
        .cloned()
        .map(DistinctOnTarget::Col)
        .collect();
    compile_count_with_distinct_targets(
        schema,
        joins,
        dialect,
        select_items,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        distinct,
        &targets,
        slice,
        force_empty,
    )
}

pub(crate) fn is_random_projection(expr: &ScalarExpr) -> bool {
    use crate::coverage_ext::{CoverageExtExpr, RANDOM_FUNC_NAME};

    matches!(expr, ScalarExpr::CoverageExt(inner) if matches!(
        inner.as_ref(),
        CoverageExtExpr::GenericFunc { function, .. } if function == RANDOM_FUNC_NAME
    ))
}

pub(crate) fn groupable_projection(expr: &ScalarExpr) -> bool {
    !is_random_projection(expr)
        && !matches!(
            expr,
            ScalarExpr::Lit(_)
                | ScalarExpr::Window(_)
                | ScalarExpr::Subquery(_)
                | ScalarExpr::Exists(_)
                | ScalarExpr::OuterCol { .. }
                | ScalarExpr::OuterExpr { .. }
        )
        && !expr.contains_agg()
}

pub(crate) fn extra_group_items(
    items: &[SelectItem],
    group_by: &[GroupByTerm],
) -> Vec<SelectItem> {
    let mut extra = Vec::new();
    for item in items {
        let needed = match item {
            SelectItem::Col(col) => !group_by.iter().any(
                |term| matches!(term, GroupByTerm::Col(c) | GroupByTerm::PrimaryKey(c) if c == col),
            ),
            SelectItem::Expr { expr, .. } => {
                groupable_projection(expr)
                    && !group_by.iter().any(|term| matches!(term, GroupByTerm::Expr(e) if e == expr))
            }
            SelectItem::Agg(_) => false,
        };
        if needed {
            extra.push(item.clone());
        }
    }
    extra
}

#[allow(clippy::too_many_arguments)]
pub fn compile_count_with_distinct_targets(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    distinct_on: &[DistinctOnTarget],
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = &*simplified_filter(filter, dialect);
    let simplified_having = &*simplified_filter(having, dialect);
    if force_empty
        || slice.is_empty()
        || matches!(simplified, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    if slice.is_sliced() || distinct || !distinct_on.is_empty() || !group_by.is_empty() {
        let dummy_select = [SelectItem::Expr {
            alias: "__c".to_string(),
            expr: ScalarExpr::Lit(SqlParam::Int(1)),
        }];
        let has_distinct_alias = distinct_on
            .iter()
            .any(|t| matches!(t, DistinctOnTarget::Alias(_)));
        let has_order_alias = order_by
            .iter()
            .any(|t| matches!(t.target, OrderTarget::Alias(_)));
        let pruned_items: Vec<SelectItem>;
        let eff_items: &[SelectItem] = if !distinct_on.is_empty()
            && !has_distinct_alias
            && !has_order_alias
        {
            &dummy_select[..]
        } else if !distinct_on.is_empty() && has_distinct_alias && !has_order_alias {
            pruned_items = select_items
                .iter()
                .filter(|si| match si {
                    SelectItem::Expr { alias, .. } => distinct_on.iter().any(|t| {
                        matches!(t, DistinctOnTarget::Alias(a) if a == alias)
                    }),
                    _ => false,
                })
                .cloned()
                .collect();
            if pruned_items.is_empty() {
                select_items
            } else {
                &pruned_items
            }
        } else if !distinct && distinct_on.is_empty() && !group_by.is_empty() && !slice.is_sliced() {
            let mut projected = extra_group_items(select_items, group_by);
            if projected.is_empty() {
                projected.push(match &group_by[0] {
                    GroupByTerm::Col(c) | GroupByTerm::PrimaryKey(c) => SelectItem::Col(c.clone()),
                    GroupByTerm::Expr(e) => SelectItem::Expr {
                        alias: "__g0".to_string(),
                        expr: e.clone(),
                    },
                });
            }
            pruned_items = projected;
            &pruned_items
        } else {
            select_items
        };
        let eff_order: &[OrderTerm] = if distinct || slice.is_sliced() || !distinct_on.is_empty() {
            order_by
        } else {
            &[]
        };
        let inner = compile_select_internal(
            schema,
            joins,
            dialect,
            eff_items,
            simplified,
            group_by,
            simplified_having,
            eff_order,
            if !slice.is_sliced() && distinct_on.is_empty() {
                false
            } else {
                reversed
            },
            distinct,
            distinct_on,
            slice,
            false,
            None,
            true,
        );
        return CompiledQuery {
            empty_result_set: false,
            sql: format!("SELECT COUNT(*) FROM ({}) subquery", inner.sql),
            params: inner.params,
        };
    }

    let resolved_joins = resolve_joins(schema, joins, simplified);
    let mut sql = String::with_capacity(192 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    let mut subq_counter = 0usize;
    sql.push_str("SELECT COUNT(*) AS \"__count\"");
    push_from_and_joins(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &resolved_joins,
        &mut subq_counter,
    );

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, simplified);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_exists(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    compile_exists_with_options(
        schema,
        joins,
        dialect,
        filter,
        group_by,
        having,
        order_by,
        reversed,
        &[],
        slice,
        force_empty,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn compile_exists_with_options(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct_on: &[ColRef],
    slice: SliceSpec,
    force_empty: bool,
    for_update: Option<&SelectForUpdateSpec>,
) -> CompiledQuery {
    let targets: Vec<DistinctOnTarget> = distinct_on
        .iter()
        .cloned()
        .map(DistinctOnTarget::Col)
        .collect();
    compile_exists_with_distinct_targets(
        schema,
        joins,
        dialect,
        &[],
        filter,
        group_by,
        having,
        order_by,
        reversed,
        false,
        &targets,
        slice,
        force_empty,
        for_update,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn compile_exists_with_distinct_targets(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_items: &[SelectItem],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
    _reversed: bool,
    distinct: bool,
    distinct_on: &[DistinctOnTarget],
    slice: SliceSpec,
    force_empty: bool,
    for_update: Option<&SelectForUpdateSpec>,
) -> CompiledQuery {
    let simplified = &*simplified_filter(filter, dialect);
    let simplified_having = &*simplified_filter(having, dialect);
    if force_empty
        || slice.is_empty()
        || matches!(simplified, FilterNode::AlwaysFalse)
        || matches!(simplified_having, FilterNode::AlwaysFalse)
    {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let exists_slice = if slice.is_sliced() {
        slice.compose(SliceSpec {
            start: 0,
            stop: Some(1),
        })
    } else {
        SliceSpec {
            start: 0,
            stop: Some(1),
        }
    };

    let resolved_joins = resolve_joins(schema, joins, simplified);
    let mut sql = String::with_capacity(192 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    let mut subq_counter = 0usize;
    let use_distinct_on = !distinct_on.is_empty() && dialect == Dialect::Postgres;
    let sliced_distinct = slice.is_sliced() && (distinct || use_distinct_on);
    let projection_order = if distinct && slice.start > 0 && !use_distinct_on {
        order_by
    } else {
        &[]
    };
    let projection = ordered_projection(select_items, group_by, projection_order, distinct);
    let select_items = projection.as_ref();
    if use_distinct_on {
        sql.push_str("SELECT DISTINCT ON (");
        for (idx, target) in distinct_on.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            match target {
                DistinctOnTarget::Col(cref) => {
                    push_col_ref(&mut sql, &schema.table, &resolved_joins, cref)
                }
                DistinctOnTarget::Alias(alias) => quote_identifier(&mut sql, alias),
            }
        }
        sql.push_str(") ");
    } else if sliced_distinct {
        sql.push_str("SELECT DISTINCT ");
    } else {
        sql.push_str("SELECT ");
    }
    if sliced_distinct || use_distinct_on {
        for item in select_items {
            if !sliced_distinct
                && !matches!(
                    item,
                    SelectItem::Expr { alias, .. } if distinct_on.iter().any(
                        |target| matches!(target, DistinctOnTarget::Alias(name) if name == alias)
                    )
                )
            {
                continue;
            }
            match item {
                SelectItem::Col(col_ref) => {
                    push_col_ref(&mut sql, &schema.table, &resolved_joins, col_ref)
                }
                SelectItem::Expr { alias, expr } => {
                    render_scalar_expr_ctx(
                        &mut sql,
                        &mut params,
                        dialect,
                        schema,
                        &schema.table,
                        &resolved_joins,
                        None,
                        &mut subq_counter,
                        expr,
                    );
                    if !alias.is_empty() {
                        sql.push_str(" AS ");
                        quote_identifier(&mut sql, alias);
                    }
                }
                SelectItem::Agg(agg) => {
                    render_agg_expr(
                        &mut sql,
                        &mut params,
                        dialect,
                        schema,
                        &resolved_joins,
                        &mut subq_counter,
                        agg,
                    );
                    sql.push_str(" AS ");
                    quote_identifier(&mut sql, &agg.alias);
                }
            }
            sql.push_str(", ");
        }
    }
    if distinct_on
        .iter()
        .any(|t| matches!(t, DistinctOnTarget::Alias(name) if name == "a"))
    {
        sql.push('1');
    } else {
        sql.push_str("1 AS \"a\"");
    }
    push_from_and_joins(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &resolved_joins,
        &mut subq_counter,
    );

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, simplified);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled,
        );
    }

    push_group_by_with_order_cols(
        &mut sql,
        &mut params,
        dialect,
        schema,
        &schema.table,
        &resolved_joins,
        None,
        &mut subq_counter,
        if sliced_distinct {
            Some(select_items)
        } else {
            None
        },
        group_by,
        projection_order,
    );

    if !matches!(simplified_having, FilterNode::AlwaysTrue) {
        let compiled_having = compile_filter(schema, &resolved_joins, false, simplified_having);
        sql.push_str(" HAVING ");
        render_expr_ctx(
            &mut sql,
            &mut params,
            dialect,
            schema,
            &schema.table,
            &resolved_joins,
            None,
            &mut subq_counter,
            &compiled_having,
        );
    }

    push_limit_offset(&mut sql, dialect, exists_slice);
    push_for_update(&mut sql, dialect, &schema.table, &resolved_joins, for_update);

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

pub(crate) type PgWriteCasts = std::collections::HashMap<String, String>;

pub(crate) fn push_write_placeholder(out: &mut String, casts: Option<&PgWriteCasts>, col: &str) {
    out.push_str("%s");
    if let Some(ty) = casts.and_then(|types| types.get(col)) {
        out.push_str("::");
        out.push_str(ty);
    }
}

pub fn compile_insert_sql(
    table: &str,
    columns: &[String],
    row_count: usize,
    returning_col: Option<&str>,
    ignore_conflicts: bool,
) -> String {
    compile_insert_with_casts(
        table,
        columns,
        row_count,
        returning_col,
        ignore_conflicts,
        None,
    )
}

pub(crate) fn compile_insert_with_casts(
    table: &str,
    columns: &[String],
    row_count: usize,
    returning_col: Option<&str>,
    ignore_conflicts: bool,
    casts: Option<&PgWriteCasts>,
) -> String {
    if row_count == 0 {
        return String::new();
    }
    let mut sql = String::with_capacity(64 + columns.len() * 16 + row_count * columns.len() * 4);
    sql.push_str("INSERT INTO ");
    quote_identifier(&mut sql, table);
    if columns.is_empty() {
        sql.push_str(" DEFAULT VALUES");
    } else {
        sql.push_str(" (");
        for (idx, col) in columns.iter().enumerate() {
            if idx > 0 {
                sql.push_str(", ");
            }
            quote_identifier(&mut sql, col);
        }
        sql.push_str(") VALUES ");
        let mut row_pattern = String::with_capacity(2 + columns.len() * 4);
        row_pattern.push('(');
        for (idx, col) in columns.iter().enumerate() {
            if idx > 0 {
                row_pattern.push_str(", ");
            }
            push_write_placeholder(&mut row_pattern, casts, col);
        }
        row_pattern.push(')');
        for row_idx in 0..row_count {
            if row_idx > 0 {
                sql.push_str(", ");
            }
            sql.push_str(&row_pattern);
        }
    }
    if ignore_conflicts {
        sql.push_str(" ON CONFLICT DO NOTHING");
    }
    if let Some(ret_col) = returning_col {
        sql.push_str(" RETURNING ");
        push_qualified_col(&mut sql, table, ret_col);
    }
    sql
}

pub fn compile_pg_unnest_insert_sql(
    table: &str,
    columns: &[String],
    pg_types: &[String],
    returning_col: Option<&str>,
    ignore_conflicts: bool,
) -> String {
    let mut sql = String::with_capacity(96 + columns.len() * 32);
    sql.push_str("INSERT INTO ");
    quote_identifier(&mut sql, table);
    sql.push_str(" (");
    for (idx, col) in columns.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
    }
    sql.push_str(") SELECT * FROM UNNEST(");
    for (idx, pg_type) in pg_types.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        sql.push_str("%s::");
        sql.push_str(pg_type);
        sql.push_str("[]");
    }
    sql.push(')');
    if ignore_conflicts {
        sql.push_str(" ON CONFLICT DO NOTHING");
    }
    if let Some(ret_col) = returning_col {
        sql.push_str(" RETURNING ");
        push_qualified_col(&mut sql, table, ret_col);
    }
    sql
}

pub fn compile_update(
    schema: &TableSchema,
    dialect: Dialect,
    assignments: &[(String, UpdateValue)],
    filter: &FilterNode,
    force_empty: bool,
) -> CompiledQuery {
    compile_update_with_joins(schema, &[], dialect, assignments, filter, force_empty)
}

pub fn compile_update_with_joins(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    assignments: &[(String, UpdateValue)],
    filter: &FilterNode,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify_for(Some(dialect));
    if assignments.is_empty() || force_empty || matches!(simplified, FilterNode::AlwaysFalse) {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let mut sql = String::with_capacity(192 + joins.len() * 96);
    let mut params = Vec::with_capacity(assignments.len() + 4);
    let mut subq_counter = 0usize;
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, &schema.table);
    sql.push_str(" SET ");
    for (idx, (col, val)) in assignments.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = ");
        match val {
            UpdateValue::Literal(p) => {
                sql.push_str("%s");
                params.push(p.clone());
            }
            UpdateValue::Expr(expr) => {
                render_scalar_expr_ctx(
                    &mut sql,
                    &mut params,
                    dialect,
                    schema,
                    &schema.table,
                    &[],
                    None,
                    &mut subq_counter,
                    expr,
                );
            }
        }
    }

    if joins.is_empty() {
        if !matches!(simplified, FilterNode::AlwaysTrue) {
            let compiled = compile_filter(schema, &[], false, &simplified);
            sql.push_str(" WHERE ");
            render_expr_ctx(
                &mut sql,
                &mut params,
                dialect,
                schema,
                &schema.table,
                &[],
                None,
                &mut subq_counter,
                &compiled,
            );
        }
    } else {
        let subq_id = subq_counter;
        subq_counter += 1;
        let sub_alias = format!("u{subq_id}");
        let resolved_raw = resolve_join_kinds(joins, &simplified);
        let resolved_joins = alias_subquery_joins(&resolved_raw, &sub_alias);

        sql.push_str(" WHERE ");
        push_qualified_col(&mut sql, &schema.table, &schema.pk_column);
        sql.push_str(" IN (SELECT ");
        push_qualified_col(&mut sql, &sub_alias, &schema.pk_column);
        push_from_and_joins_aliased(
            &mut sql,
            &mut params,
            dialect,
            schema,
            Some(&sub_alias),
            &resolved_joins,
            None,
            &mut subq_counter,
        );
        if !matches!(simplified, FilterNode::AlwaysTrue) {
            let compiled = compile_filter(schema, &resolved_joins, false, &simplified);
            sql.push_str(" WHERE ");
            render_expr_ctx(
                &mut sql,
                &mut params,
                dialect,
                schema,
                &sub_alias,
                &resolved_joins,
                None,
                &mut subq_counter,
                &compiled,
            );
        }
        sql.push(')');
    }

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

pub fn compile_delete(
    schema: &TableSchema,
    dialect: Dialect,
    filter: &FilterNode,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify_for(Some(dialect));
    if force_empty || matches!(simplified, FilterNode::AlwaysFalse) {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let mut sql = String::with_capacity(160);
    let mut params = Vec::new();
    sql.push_str("DELETE FROM ");
    quote_identifier(&mut sql, &schema.table);

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &[], false, &simplified);
        sql.push_str(" WHERE ");
        render_expr(&mut sql, &mut params, dialect, schema, &[], &compiled);
    }

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn sample_schema() -> TableSchema {
        let mut nullable_by_col = HashMap::new();
        nullable_by_col.insert("id".to_string(), false);
        nullable_by_col.insert("name".to_string(), false);
        nullable_by_col.insert("tag".to_string(), true);
        nullable_by_col.insert("score".to_string(), true);
        nullable_by_col.insert("bonus".to_string(), true);
        nullable_by_col.insert("base".to_string(), false);
        nullable_by_col.insert("author_id".to_string(), true);
        TableSchema {
            table: "items".to_string(),
            nullable_by_col,
            default_columns: vec![
                "id".to_string(),
                "name".to_string(),
                "tag".to_string(),
                "score".to_string(),
            ],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        }
    }

    fn default_select_items(schema: &TableSchema) -> Vec<SelectItem> {
        schema
            .default_columns
            .iter()
            .map(|c| SelectItem::Col(ColRef::base(c)))
            .collect()
    }

    fn author_join(fk_nullable: bool) -> JoinSpec {
        let mut target_nullable = HashMap::new();
        target_nullable.insert("id".to_string(), false);
        target_nullable.insert("name".to_string(), false);
        target_nullable.insert("country".to_string(), true);
        JoinSpec {
            fk_name: "author".to_string(),
            parent_join_key: None,
            fk_col: "author_id".to_string(),
            target_table: "authors".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable,
            target_nullable_by_col: target_nullable,
            extra_on: None,
        }
    }

    #[test]
    fn hidden_join_key_avoids_visible_column_and_annotation_names() {
        let query = compile_select(
            &sample_schema(),
            &[author_join(false)],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "__c2".into(),
                    expr: ScalarExpr::Col(ColRef::base("tag")),
                },
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Col(ColRef::joined("author", "id")),
                descending: false,
                nulls_first: None,
            }],
            false,
            true,
            SliceSpec::default(),
            false,
        );
        assert!(
            query.sql.contains(r#""j1"."id" AS "__c2_0""#),
            "{}",
            query.sql
        );
    }

    #[test]
    fn join_alias_reserves_the_unqualified_table_name() {
        let mut schema = sample_schema();
        let joins = [author_join(false)];
        for name in ["j1", "J1", r#""j1""#, r#""library"."j1""#] {
            schema.table = name.to_string();
            let resolved = resolve_joins(&schema, &joins, &FilterNode::AlwaysTrue);
            assert_eq!(resolved[0].0.target_alias, "j2");
        }
        assert_eq!(joins[0].target_alias, "j1");
    }

    #[test]
    fn composite_membership_preserves_nullable_rows_and_slice() {
        let schema = sample_schema();
        let cols = ["base", "id"].map(ColRef::base);
        let node = FilterNode::Not(Box::new(FilterNode::ExprInSubquery {
            lhs: ScalarExpr::Row(cols.into_iter().map(ScalarExpr::Col).collect()),
            subq: Box::new(SubqueryPlan {
                schema: schema.clone(),
                joins: vec![],
                select_items: vec![
                    SelectItem::Col(ColRef::base("base")),
                    SelectItem::Col(ColRef::base("score")),
                ],
                filter: FilterNode::AlwaysTrue,
                group_by: vec![],
                having: FilterNode::AlwaysTrue,
                order_by: vec![],
                reversed: false,
                distinct: false,
                slice: SliceSpec {
                    start: 1,
                    stop: Some(3),
                },
                force_empty: false,
            }),
            guard_lhs_null: false,
        }));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let result = compile_select(
                &schema,
                &[],
                dialect,
                &default_select_items(&schema),
                &node,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert!(
                result.sql.ends_with(concat!(
                    r#"WHERE NOT (("items"."base", "items"."id") IN ("#,
                    r#"SELECT "u0"."base", "u0"."score" FROM "items" AS "u0" LIMIT 2 OFFSET 1))"#,
                )),
                "{}",
                result.sql
            );
        }
    }

    #[test]
    fn xor_keeps_index_predicates_and_counts_each_term_once() {
        let schema = sample_schema();
        let terms = (1..=3)
            .map(|v| FilterNode::Atom {
                col_ref: ColRef::base("id"),
                lookup: Lookup::Exact(SqlParam::Int(v)),
            })
            .collect();
        let compiled = compile_filter(&schema, &[], false, &FilterNode::Xor(terms));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let mut sql = String::new();
            let mut params = Vec::new();
            render_expr(&mut sql, &mut params, dialect, &schema, &[], &compiled);
            assert_eq!(sql.matches(" OR ").count(), 2);
            assert_eq!(sql.matches("CASE WHEN ").count(), 3);
            assert!(sql.ends_with(" %% 2 = 1)"), "{sql}");
            assert_eq!(params, [1, 2, 3, 1, 2, 3].map(SqlParam::Int));
        }
    }

    #[test]
    fn integer_overflow_keeps_the_sqlite_parameter_and_negated_null_guard() {
        let schema = sample_schema();
        let node = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::IntegerOverflow(crate::ir::IntegerOverflow {
                op: ExprCmpOp::Lt,
                matches_all: true,
                sqlite_value: Some(32768),
                nullable: true,
            }),
        }));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let res = compile_select(
                &schema,
                &[],
                dialect,
                &default_select_items(&schema),
                &node,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert!(res.sql.contains("\"score\" IS NOT NULL"));
            if dialect == Dialect::Sqlite {
                assert!(res.sql.contains("\"score\" < %s"));
                assert_eq!(res.params, vec![SqlParam::Int(32768)]);
            } else {
                assert!(res.sql.contains("1 = 1"));
                assert!(res.params.is_empty());
            }
        }
    }

    #[test]
    fn negated_nullable_adds_is_not_null_guard() {
        let schema = sample_schema();
        let node = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::base("tag"),
            lookup: Lookup::Exact(SqlParam::Str("x".to_string())),
        }));
        let res = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &default_select_items(&schema),
            &node,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!res.empty_result_set);
        assert!(res
            .sql
            .ends_with("WHERE NOT ((\"items\".\"tag\" = %s AND \"items\".\"tag\" IS NOT NULL))"));
        assert_eq!(res.params, vec![SqlParam::Str("x".to_string())]);
    }

    #[test]
    fn negated_non_nullable_omits_redundant_guard() {
        let schema = sample_schema();
        let node = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::base("name"),
            lookup: Lookup::Exact(SqlParam::Str("a".to_string())),
        }));
        let res = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &default_select_items(&schema),
            &node,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res.sql.ends_with("WHERE NOT (\"items\".\"name\" = %s)"));
        assert_eq!(res.params.len(), 1);
    }

    #[test]
    fn empty_in_and_negated_empty_in() {
        let schema = sample_schema();
        let empty = FilterNode::Atom {
            col_ref: ColRef::base("tag"),
            lookup: Lookup::InList(vec![]),
        };
        let r1 = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &default_select_items(&schema),
            &empty,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(r1.empty_result_set);

        let negated_empty = FilterNode::Not(Box::new(empty));
        let r2 = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &default_select_items(&schema),
            &negated_empty,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!r2.empty_result_set);
        assert!(!r2.sql.contains("WHERE"));
    }

    #[test]
    fn slice_composition_matches_python() {
        let outer = SliceSpec {
            start: 2,
            stop: Some(7),
        };
        let inner = SliceSpec {
            start: 1,
            stop: Some(10),
        };
        let composed = outer.compose(inner);
        assert_eq!(composed.start, 3);
        assert_eq!(composed.stop, Some(7));
        assert_eq!(composed.limit(), Some(4));

        let empty_inner = SliceSpec {
            start: 10,
            stop: Some(12),
        };
        let composed_empty = outer.compose(empty_inner);
        assert!(composed_empty.is_empty());
    }

    #[test]
    fn postgres_like_and_iexact_rendering() {
        let schema = sample_schema();
        let iexact = FilterNode::Atom {
            col_ref: ColRef::base("name"),
            lookup: Lookup::IExact("Ab%c".to_string()),
        };
        let r_pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &iexact,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            r_pg.sql,
            "SELECT \"items\".\"id\" FROM \"items\" WHERE UPPER(\"items\".\"name\"::text) = UPPER(%s)"
        );
        assert_eq!(r_pg.params, vec![SqlParam::Str("Ab%c".to_string())]);

        let r_sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &iexact,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            r_sq.sql,
            "SELECT \"items\".\"id\" FROM \"items\" WHERE \"items\".\"name\" LIKE %s ESCAPE '\\'"
        );
        assert_eq!(r_sq.params, vec![SqlParam::Str("Ab\\%c".to_string())]);
    }

    #[test]
    fn compile_insert_single_bulk_and_default_values() {
        let single = compile_insert_sql(
            "items",
            &["name".to_string(), "score".to_string()],
            1,
            Some("id"),
            false,
        );
        assert_eq!(
            single,
            "INSERT INTO \"items\" (\"name\", \"score\") VALUES (%s, %s) RETURNING \"items\".\"id\""
        );

        let ignore_ins = compile_insert_sql(
            "book_topics",
            &["book_id".to_string(), "topic_id".to_string()],
            2,
            None,
            true,
        );
        assert_eq!(
            ignore_ins,
            "INSERT INTO \"book_topics\" (\"book_id\", \"topic_id\") VALUES (%s, %s), (%s, %s) ON CONFLICT DO NOTHING"
        );

        let unnest = compile_pg_unnest_insert_sql(
            "items",
            &["name".to_string(), "score".to_string()],
            &["varchar(100)".to_string(), "integer".to_string()],
            Some("id"),
            false,
        );
        assert_eq!(
            unnest,
            "INSERT INTO \"items\" (\"name\", \"score\") SELECT * FROM UNNEST(%s::varchar(100)[], %s::integer[]) RETURNING \"items\".\"id\""
        );
    }

    #[test]
    fn compile_update_with_f_expression_and_delete() {
        let schema = sample_schema();
        let filter = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::base("tag"),
            lookup: Lookup::Exact(SqlParam::Str("x".to_string())),
        }));

        let upd_expr = ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::Col(ColRef::base("base"))),
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(5))),
        };
        let upd = compile_update(
            &schema,
            Dialect::Postgres,
            &[("base".to_string(), UpdateValue::Expr(upd_expr))],
            &filter,
            false,
        );
        assert_eq!(
            upd.sql,
            "UPDATE \"items\" SET \"base\" = (\"items\".\"base\" + %s) WHERE NOT ((\"items\".\"tag\" = %s AND \"items\".\"tag\" IS NOT NULL))"
        );
        assert_eq!(
            upd.params,
            vec![SqlParam::Int(5), SqlParam::Str("x".to_string())]
        );

        let del = compile_delete(&schema, Dialect::Sqlite, &filter, false);
        assert_eq!(
            del.sql,
            "DELETE FROM \"items\" WHERE NOT ((\"items\".\"tag\" = %s AND \"items\".\"tag\" IS NOT NULL))"
        );
    }

    #[test]
    fn single_hop_join_promotion_and_left_join_null_guard() {
        let schema = sample_schema();
        let joins = vec![author_join(true)];

        let strict_filter = FilterNode::Atom {
            col_ref: ColRef::joined("author", "name"),
            lookup: Lookup::Exact(SqlParam::Str("Ada".to_string())),
        };
        let res_inner = compile_select(
            &schema,
            &joins,
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &strict_filter,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_inner
            .sql
            .contains("INNER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\")"));

        let excl_filter = FilterNode::Not(Box::new(strict_filter));
        let res_left_excl = compile_select(
            &schema,
            &joins,
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &excl_filter,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_left_excl.sql.contains("LEFT OUTER JOIN \"authors\" AS \"j1\""));
        assert!(res_left_excl
            .sql
            .ends_with("WHERE NOT ((\"j1\".\"name\" = %s AND \"j1\".\"name\" IS NOT NULL))"));
    }

    #[test]
    fn expr_filter_exclude_guards_both_nullable_sides_and_coalesce_skips_guard() {
        let schema = sample_schema();
        let excl_two_nulls = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("score")),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Col(ColRef::base("bonus"))),
            guard_lhs_null: true,
            guard_rhs_null: true,
        }));
        let r1 = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &excl_two_nulls,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            r1.sql,
            "SELECT \"items\".\"id\" FROM \"items\" WHERE NOT (((\"items\".\"score\" = \"items\".\"bonus\" AND \"items\".\"score\" IS NOT NULL) AND \"items\".\"bonus\" IS NOT NULL))"
        );

        let coalesce_nonnull = ScalarExpr::Coalesce(vec![
            ScalarExpr::Col(ColRef::base("score")),
            ScalarExpr::Lit(SqlParam::Int(0)),
        ]);
        let excl_coalesce = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: coalesce_nonnull,
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(10))),
            guard_lhs_null: true,
            guard_rhs_null: true,
        }));
        let r2 = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &excl_coalesce,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            r2.sql,
            "SELECT \"items\".\"id\" FROM \"items\" WHERE NOT (COALESCE(\"items\".\"score\", %s) = %s)"
        );
        assert_eq!(r2.params, vec![SqlParam::Int(0), SqlParam::Int(10)]);
    }

    #[test]
    fn random_values_do_not_split_groups() {
        use crate::coverage_ext::{CoverageExtExpr, RANDOM_FUNC_NAME};

        let random = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: RANDOM_FUNC_NAME.to_string(),
            args: vec![],
        }));
        assert!(!groupable_projection(&random));
        let item = SelectItem::Expr {
            alias: "rnd".into(),
            expr: random,
        };
        let groups = [GroupByTerm::Col(ColRef::base("author_id"))];
        assert!(extra_group_items(std::slice::from_ref(&item), &groups).is_empty());
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let query = compile_select(
                &sample_schema(),
                &[],
                dialect,
                std::slice::from_ref(&item),
                &FilterNode::AlwaysTrue,
                &groups,
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert!(query.sql.ends_with(r#"GROUP BY "items"."author_id""#));
        }
    }

    #[test]
    fn array_agg_default_is_one_typed_parameter() {
        let value = SqlParam::Str("{1,NULL,-2}".to_string());
        let agg = AggSpec {
            alias: "ids".to_string(),
            func: AggFunc::ArrayAgg {
                expr: Box::new(ScalarExpr::Col(ColRef::base("id"))),
                distinct: false,
                order_by: vec![],
                default_pg_cast: Some("integer[]".to_string()),
                default_elems: None,
            },
            default_val: Some(value.clone()),
            filter: None,
        };
        let result = compile_aggregate(
            &sample_schema(),
            &[],
            Dialect::Postgres,
            &[agg],
            &FilterNode::AlwaysTrue,
            false,
        );
        assert_eq!(
            result.sql,
            r#"SELECT COALESCE(ARRAY_AGG("items"."id"), %s::integer[]) AS "ids" FROM "items""#
        );
        assert_eq!(result.params, vec![value]);
    }

    #[test]
    fn aggregate_and_group_by_having_compilation() {
        let schema = sample_schema();
        let agg_cnt = AggSpec {
            alias: "n".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::base("id")),
                distinct: false,
            },
            default_val: None,
            filter: None,
        };
        let agg_sum = AggSpec {
            alias: "total".to_string(),
            func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
            default_val: Some(SqlParam::Int(0)),
            filter: None,
        };
        let res_agg = compile_aggregate(
            &schema,
            &[],
            Dialect::Postgres,
            &[agg_cnt.clone(), agg_sum.clone()],
            &FilterNode::AlwaysTrue,
            false,
        );
        assert_eq!(
            res_agg.sql,
            "SELECT COUNT(\"items\".\"id\") AS \"n\", COALESCE(SUM(\"items\".\"score\"), %s) AS \"total\" FROM \"items\""
        );
        assert_eq!(res_agg.params, vec![SqlParam::Int(0)]);

        let having = FilterNode::AggCmp {
            agg: agg_cnt.clone(),
            op: ExprCmpOp::Gt,
            rhs: Some(SqlParam::Int(1)),
        };
        let res_grp = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[
                SelectItem::Col(ColRef::base("tag")),
                SelectItem::Agg(agg_cnt),
                SelectItem::Agg(agg_sum),
            ],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("tag"))],
            &having,
            &[OrderTerm {
                target: OrderTarget::Alias("n".to_string()),
                descending: true,
                nulls_first: None,
            }],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            res_grp.sql,
            "SELECT \"items\".\"tag\", COUNT(\"items\".\"id\") AS \"n\", COALESCE(SUM(\"items\".\"score\"), %s) AS \"total\" FROM \"items\" GROUP BY \"items\".\"tag\" HAVING COUNT(\"items\".\"id\") > %s ORDER BY \"n\" DESC"
        );
        assert_eq!(res_grp.params, vec![SqlParam::Int(0), SqlParam::Int(1)]);
    }

    #[test]
    fn multi_hop_left_propagation_and_strict_child_promotion() {
        let schema = sample_schema();
        let j1 = author_join(true);
        let mut pub_nullable = HashMap::new();
        pub_nullable.insert("id".to_string(), false);
        pub_nullable.insert("name".to_string(), false);
        let j2 = JoinSpec {
            fk_name: "author__publisher".to_string(),
            parent_join_key: Some("author".to_string()),
            fk_col: "publisher_id".to_string(),
            target_table: "publishers".to_string(),
            target_alias: "j2".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: false,
            target_nullable_by_col: pub_nullable,
            extra_on: None,
        };
        let joins = vec![j1, j2];

        // Unfiltered: nullable j1 -> non-null j2 MUST propagate LEFT OUTER to j2
        let res_unfiltered = compile_select(
            &schema,
            &joins,
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::joined("author__publisher", "name")),
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_unfiltered
            .sql
            .contains("LEFT OUTER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\") LEFT OUTER JOIN \"publishers\" AS \"j2\" ON (\"j1\".\"publisher_id\" = \"j2\".\"id\")"));

        // Strict filter on j2 promotes BOTH j1 and j2 to INNER JOIN
        let strict_j2 = FilterNode::Atom {
            col_ref: ColRef::joined("author__publisher", "name"),
            lookup: Lookup::Exact(SqlParam::Str("Acme".to_string())),
        };
        let res_promoted = compile_select(
            &schema,
            &joins,
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &strict_j2,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_promoted
            .sql
            .contains("INNER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\") INNER JOIN \"publishers\" AS \"j2\" ON (\"j1\".\"publisher_id\" = \"j2\".\"id\")"));

        // Negated filter on j2 keeps BOTH LEFT OUTER and guards j2.name IS NOT NULL
        let excl_j2 = FilterNode::Not(Box::new(strict_j2));
        let res_excl = compile_select(
            &schema,
            &joins,
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &excl_j2,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_excl.sql.contains("LEFT OUTER JOIN \"authors\" AS \"j1\""));
        assert!(res_excl.sql.contains("LEFT OUTER JOIN \"publishers\" AS \"j2\""));
        assert!(res_excl
            .sql
            .ends_with("WHERE NOT ((\"j2\".\"name\" = %s AND \"j2\".\"name\" IS NOT NULL))"));
    }

    #[test]
    fn tuple_expressions_keep_the_original_table_when_the_inner_query_is_aliased() {
        let schema = sample_schema();
        let expr = ScalarExpr::Unaliased(Box::new(ScalarExpr::Col(ColRef::base("score"))));
        let mut sql = String::new();
        let mut params = Vec::new();
        render_scalar_expr_ctx(
            &mut sql,
            &mut params,
            Dialect::Postgres,
            &schema,
            "u0",
            &[],
            None,
            &mut 0,
            &expr,
        );
        assert_eq!(sql, "\"items\".\"score\"");
        assert!(params.is_empty());
    }

    #[test]
    fn case_omits_parameters_from_unreachable_branches() {
        let schema = sample_schema();
        let empty = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::InList(vec![]),
        };
        let value = |n| ScalarExpr::Lit(SqlParam::Int(n));
        let mut branches = vec![
            (empty.clone(), value(1)),
            (FilterNode::Not(Box::new(empty)), value(2)),
            (FilterNode::AlwaysTrue, value(3)),
        ];
        for with_condition in [false, true] {
            if with_condition {
                branches.insert(
                    0,
                    (
                        FilterNode::Atom {
                            col_ref: ColRef::base("id"),
                            lookup: Lookup::Gt(SqlParam::Int(5)),
                        },
                        value(6),
                    ),
                );
            }
            let expr = ScalarExpr::Case {
                branches: branches.clone(),
                default: Box::new(value(4)),
            };
            let mut sql = String::new();
            let mut params = Vec::new();
            render_scalar_expr_ctx(
                &mut sql,
                &mut params,
                Dialect::Postgres,
                &schema,
                &schema.table,
                &[],
                None,
                &mut 0,
                &expr,
            );
            if with_condition {
                assert_eq!(sql, "CASE WHEN \"items\".\"id\" > %s THEN %s ELSE %s END");
                assert_eq!(params, vec![SqlParam::Int(5), SqlParam::Int(6), SqlParam::Int(2)]);
            } else {
                assert_eq!(sql, "%s");
                assert_eq!(params, vec![SqlParam::Int(2)]);
            }
        }
    }

    #[test]
    fn case_when_functions_exists_and_correlated_subquery_compilation() {
        let schema = sample_schema();

        let case_expr = ScalarExpr::Case {
            branches: vec![(
                FilterNode::Atom {
                    col_ref: ColRef::base("score"),
                    lookup: Lookup::Gt(SqlParam::Int(10)),
                },
                ScalarExpr::Lit(SqlParam::Str("hi".to_string())),
            )],
            default: Box::new(ScalarExpr::Lit(SqlParam::Str("lo".to_string()))),
        };
        let concat_expr = ScalarExpr::Concat(vec![
            ScalarExpr::UnaryFunc {
                func: ScalarFunc::Upper,
                arg: Box::new(ScalarExpr::Col(ColRef::base("name"))),
            },
            ScalarExpr::Lit(SqlParam::Str("!".to_string())),
        ]);
        let subq = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("name"))],
            filter: FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::base("author_id")),
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::OuterCol {
                    col_ref: ColRef::base("id"),
                    depth: 1,
                }),
                guard_lhs_null: true,
                guard_rhs_null: false,
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec {
                start: 0,
                stop: Some(1),
            },
            force_empty: false,
        };

        let res = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "tier".to_string(),
                    expr: case_expr,
                },
                SelectItem::Expr {
                    alias: "loud".to_string(),
                    expr: concat_expr,
                },
                SelectItem::Expr {
                    alias: "top_child".to_string(),
                    expr: ScalarExpr::Subquery(Box::new(subq.clone())),
                },
            ],
            &FilterNode::Exists(Box::new(subq)),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res.sql.contains("CASE WHEN \"items\".\"score\" > %s THEN %s ELSE %s END AS \"tier\""));
        assert!(res.sql.contains("(COALESCE(UPPER(\"items\".\"name\"), %s) || COALESCE(%s, %s)) AS \"loud\""));
        assert!(res.sql.contains("(SELECT \"u0\".\"name\" FROM \"items\" AS \"u0\" WHERE \"u0\".\"author_id\" = \"items\".\"id\" LIMIT 1) AS \"top_child\""));
        assert!(res.sql.contains("WHERE EXISTS(SELECT 1 AS \"a\" FROM \"items\" AS \"u1\" WHERE \"u1\".\"author_id\" = \"items\".\"id\" LIMIT 1)"));

        // Empty Exists short-circuits entire outer query!
        let empty_subq = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::AlwaysTrue,
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: true,
        };
        let empty_res = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::Exists(Box::new(empty_subq)),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(empty_res.empty_result_set);
    }

    #[test]
    fn simplify_only_when_a_subquery_can_fold_to_empty() {
        let base = SubqueryPlan {
            schema: sample_schema(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::Atom {
                col_ref: ColRef::base("id"),
                lookup: Lookup::Exact(SqlParam::Int(7)),
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let exists = |q| FilterNode::Exists(Box::new(q));
        let member = |q| FilterNode::InSubquery {
            outer_joins: Vec::new(),
            col_ref: ColRef::base("id"),
            subq: Box::new(q),
        };
        let nested = SubqueryPlan {
            filter: exists(base.clone()),
            ..base.clone()
        };
        for node in [exists(nested.clone()), member(nested.clone())] {
            assert!(!node.needs_simplify());
            for dialect in [Dialect::Sqlite, Dialect::Postgres] {
                let simplified = simplified_filter(&node, dialect);
                assert!(matches!(simplified, Cow::Borrowed(_)));
                assert_eq!(*simplified, node.clone().simplify_for(Some(dialect)));
            }
        }

        let mut forced = base.clone();
        forced.force_empty = true;
        let mut sliced = base.clone();
        sliced.slice.stop = Some(0);
        let mut grouped = base.clone();
        grouped.having = FilterNode::AlwaysFalse;
        let mut no_keys = base.clone();
        no_keys.filter = FilterNode::Atom {
            col_ref: ColRef::base("id"),
            lookup: Lookup::InList(vec![SqlParam::Null]),
        };
        let mut empty_nested = nested;
        empty_nested.filter = member(no_keys.clone());
        let mut empty_xor = base;
        empty_xor.filter = FilterNode::Xor(vec![]);
        for q in [forced, sliced, grouped, no_keys, empty_nested, empty_xor] {
            assert!(q.is_statically_empty());
            for node in [exists(q.clone()), member(q)] {
                assert!(node.needs_simplify());
                for dialect in [Dialect::Sqlite, Dialect::Postgres] {
                    let simplified = simplified_filter(&node, dialect);
                    assert!(matches!(simplified, Cow::Borrowed(FilterNode::AlwaysFalse)));
                    assert_eq!(*simplified, node.clone().simplify_for(Some(dialect)));
                }
            }
        }
    }

    #[test]
    fn postgres_select_for_update_variants_and_sqlite_noop() {
        let schema = sample_schema();
        let joins = vec![author_join(true)];
        let lock_full = SelectForUpdateSpec {
            nowait: true,
            skip_locked: false,
            no_key: true,
            of_join_keys: vec![None, Some("author".to_string())],
        };
        let pg_res = compile_select_with_options(
            &schema,
            &joins,
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            &[],
            SliceSpec {
                start: 0,
                stop: Some(5),
            },
            false,
            Some(&lock_full),
        );
        assert!(pg_res
            .sql
            .ends_with("LIMIT 5 FOR NO KEY UPDATE OF \"items\", \"j1\" NOWAIT"));

        let lock_skip = SelectForUpdateSpec {
            nowait: false,
            skip_locked: true,
            no_key: false,
            of_join_keys: vec![],
        };
        let pg_skip = compile_select_with_options(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            &[],
            SliceSpec::default(),
            false,
            Some(&lock_skip),
        );
        assert!(pg_skip.sql.ends_with("FOR UPDATE SKIP LOCKED"));

        let sq_res = compile_select_with_options(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            &[],
            SliceSpec::default(),
            false,
            Some(&lock_skip),
        );
        assert!(!sq_res.sql.contains("FOR UPDATE"));

        let pg_exists = compile_exists_with_options(
            &schema,
            &[],
            Dialect::Postgres,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            &[],
            SliceSpec::default(),
            false,
            Some(&lock_skip),
        );
        assert_eq!(
            pg_exists.sql,
            "SELECT 1 AS \"a\" FROM \"items\" LIMIT 1 FOR UPDATE SKIP LOCKED"
        );
    }

    #[test]
    fn postgres_distinct_on_and_unselected_agg_order_by() {
        let schema = sample_schema();
        let joins = vec![author_join(true)];
        let distinct_cols = vec![ColRef::base("tag"), ColRef::joined("author", "name")];
        let order_terms = vec![
            OrderTerm {
                target: OrderTarget::Col(ColRef::base("tag")),
                descending: false,
                nulls_first: None,
            },
            OrderTerm {
                target: OrderTarget::Col(ColRef::joined("author", "name")),
                descending: false,
                nulls_first: None,
            },
            OrderTerm {
                target: OrderTarget::Col(ColRef::base("id")),
                descending: true,
                nulls_first: None,
            },
        ];

        let pg_dist = compile_select_with_options(
            &schema,
            &joins,
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::base("tag")),
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &order_terms,
            false,
            true,
            &distinct_cols,
            SliceSpec::default(),
            false,
            None,
        );
        assert!(pg_dist
            .sql
            .starts_with("SELECT DISTINCT ON (\"items\".\"tag\", \"j1\".\"name\") \"items\".\"id\", \"items\".\"tag\""));

        let pg_cnt = compile_count_with_options(
            &schema,
            &joins,
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::joined("author", "id")),
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &order_terms,
            false,
            true,
            &distinct_cols,
            SliceSpec::default(),
            false,
        );
        assert!(pg_cnt
            .sql
            .starts_with("SELECT COUNT(*) FROM (SELECT DISTINCT ON (\"items\".\"tag\", \"j1\".\"name\") %s AS \"__c\""));

        let agg_order = AggSpec {
            alias: "cnt".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::base("id")),
                distinct: false,
            },
            default_val: None,
            filter: None,
        };
        let alias_ord = compile_select_with_options(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Agg(agg_order),
                descending: true,
                nulls_first: None,
            }],
            false,
            false,
            &[],
            SliceSpec::default(),
            false,
            None,
        );
        assert_eq!(
            alias_ord.sql,
            "SELECT \"items\".\"tag\" FROM \"items\" GROUP BY \"items\".\"tag\" ORDER BY COUNT(\"items\".\"id\") DESC"
        );
    }

    #[test]
    fn nested_subqueries_allocate_globally_unique_aliases_and_resolve_multilevel_outer_refs() {
        let schema = sample_schema();
        let outer_joins = vec![author_join(true)];
        let mid_joins = vec![author_join(true)];

        let level3 = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::And(
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("author_id")),
                    op: ExprCmpOp::Eq,
                    rhs: Some(ScalarExpr::OuterCol {
                        col_ref: ColRef::base("id"),
                        depth: 1,
                    }),
                    guard_lhs_null: true,
                    guard_rhs_null: false,
                }),
                Box::new(FilterNode::And(
                    Box::new(FilterNode::ExprCmp {
                        lhs: ScalarExpr::Col(ColRef::base("name")),
                        op: ExprCmpOp::Eq,
                        rhs: Some(ScalarExpr::OuterCol {
                            col_ref: ColRef::joined("author", "name"),
                            depth: 1,
                        }),
                        guard_lhs_null: true,
                        guard_rhs_null: false,
                    }),
                    Box::new(FilterNode::ExprCmp {
                        lhs: ScalarExpr::Col(ColRef::base("tag")),
                        op: ExprCmpOp::Eq,
                        rhs: Some(ScalarExpr::OuterCol {
                            col_ref: ColRef::joined("author", "country"),
                            depth: 2,
                        }),
                        guard_lhs_null: true,
                        guard_rhs_null: false,
                    }),
                )),
            ),
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };

        let level2 = SubqueryPlan {
            schema: schema.clone(),
            joins: mid_joins,
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::And(
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("author_id")),
                    op: ExprCmpOp::Eq,
                    rhs: Some(ScalarExpr::OuterCol {
                        col_ref: ColRef::base("id"),
                        depth: 1,
                    }),
                    guard_lhs_null: true,
                    guard_rhs_null: false,
                }),
                Box::new(FilterNode::Exists(Box::new(level3))),
            ),
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };

        let sibling_in = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::InSubquery {
                outer_joins: Vec::new(),
                col_ref: ColRef::base("author_id"),
                subq: Box::new(SubqueryPlan {
                    schema: schema.clone(),
                    joins: vec![],
                    select_items: vec![SelectItem::Col(ColRef::base("id"))],
                    filter: FilterNode::AlwaysTrue,
                    group_by: vec![],
                    having: FilterNode::AlwaysTrue,
                    order_by: vec![],
                    reversed: false,
                    distinct: false,
                    slice: SliceSpec::default(),
                    force_empty: false,
                }),
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };

        let combined = FilterNode::Or(
            Box::new(FilterNode::Exists(Box::new(level2))),
            Box::new(FilterNode::InSubquery {
                outer_joins: Vec::new(),
                col_ref: ColRef::base("id"),
                subq: Box::new(sibling_in),
            }),
        );

        let compiled = compile_select(
            &schema,
            &outer_joins,
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &combined,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(compiled.sql.contains("FROM \"items\" AS \"u0\""));
        assert!(compiled.sql.contains("AS \"u0_j1\""));
        assert!(compiled.sql.contains("FROM \"items\" AS \"u1\""));
        assert!(compiled.sql.contains("\"u1\".\"author_id\" = \"u0\".\"id\""));
        assert!(compiled.sql.contains("\"u1\".\"name\" = \"u0_j1\".\"name\""));
        assert!(compiled.sql.contains("\"u1\".\"tag\" = \"j1\".\"country\""));
        assert!(compiled.sql.contains("FROM \"items\" AS \"u2\""));
        assert!(compiled.sql.contains("FROM \"items\" AS \"u3\""));
    }

    #[test]
    fn cast_date_datetime_time_uuid_decimal_and_replace_with_outer_ref_and_expr_in_subquery() {
        use crate::windows::ExtFuncExpr;

        let schema = sample_schema();
        let rep_cast_outer = ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Replace {
            expr: Box::new(ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                expr: Box::new(ScalarExpr::OuterCol {
                    col_ref: ColRef::base("id"),
                    depth: 1,
                }),
                sqlite_type: "text".to_string(),
                pg_type: "text".to_string(),
            }))),
            text: Box::new(ScalarExpr::Lit(SqlParam::Str("-".to_string()))),
            replacement: Box::new(ScalarExpr::Lit(SqlParam::Str(String::new()))),
        }));

        let subq = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::base("name")),
                op: ExprCmpOp::Eq,
                rhs: Some(rep_cast_outer),
                guard_lhs_null: true,
                guard_rhs_null: false,
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };

        let items = vec![
            SelectItem::Expr {
                alias: "d".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    sqlite_type: "date".to_string(),
                    pg_type: "date".to_string(),
                })),
            },
            SelectItem::Expr {
                alias: "dt".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    sqlite_type: "datetime".to_string(),
                    pg_type: "timestamp with time zone".to_string(),
                })),
            },
            SelectItem::Expr {
                alias: "tm".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    sqlite_type: "time".to_string(),
                    pg_type: "time".to_string(),
                })),
            },
            SelectItem::Expr {
                alias: "uid".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    sqlite_type: "char(32)".to_string(),
                    pg_type: "uuid".to_string(),
                })),
            },
            SelectItem::Expr {
                alias: "dec".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("base"))),
                    sqlite_type: "decimal".to_string(),
                    pg_type: "numeric(10, 2)".to_string(),
                })),
            },
        ];

        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &items,
            &FilterNode::Exists(Box::new(subq.clone())),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("date(\"items\".\"name\") AS \"d\""));
        assert!(sq.sql.contains("strftime(%s, \"items\".\"name\") AS \"dt\""));
        assert!(sq.sql.contains("strftime(%s, \"items\".\"name\") AS \"tm\""));
        assert!(sq.sql.contains("CAST(\"items\".\"name\" AS char(32)) AS \"uid\""));
        assert!(sq.sql.contains("CAST(\"items\".\"base\" AS decimal) AS \"dec\""));
        assert!(sq.sql.contains("REPLACE(CAST(\"items\".\"id\" AS text), %s, %s)"));
        assert_eq!(
            sq.params,
            vec![
                SqlParam::Str("%Y-%m-%d %H:%M:%f".to_string()),
                SqlParam::Str("%H:%M:%f".to_string()),
                SqlParam::Str("-".to_string()),
                SqlParam::Str(String::new()),
            ]
        );

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &items,
            &FilterNode::Exists(Box::new(subq)),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("(\"items\".\"name\")::date AS \"d\""));
        assert!(pg.sql.contains("(\"items\".\"name\")::timestamp with time zone AS \"dt\""));
        assert!(pg.sql.contains("(\"items\".\"name\")::time AS \"tm\""));
        assert!(pg.sql.contains("(\"items\".\"name\")::uuid AS \"uid\""));
        assert!(pg.sql.contains("(\"items\".\"base\")::numeric(10, 2) AS \"dec\""));
        assert!(pg.sql.contains("REPLACE((\"items\".\"id\")::text, %s, %s)"));

        // Negated ExprInSubquery on nullable expression adds IS NOT NULL guard
        let expr_in = FilterNode::Not(Box::new(FilterNode::ExprInSubquery {
            lhs: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Replace {
                expr: Box::new(ScalarExpr::Col(ColRef::base("tag"))),
                text: Box::new(ScalarExpr::Lit(SqlParam::Str("-".to_string()))),
                replacement: Box::new(ScalarExpr::Lit(SqlParam::Str(String::new()))),
            })),
            subq: Box::new(SubqueryPlan {
                schema: schema.clone(),
                joins: vec![],
                select_items: vec![SelectItem::Col(ColRef::base("name"))],
                filter: FilterNode::AlwaysTrue,
                group_by: vec![],
                having: FilterNode::AlwaysTrue,
                order_by: vec![],
                reversed: false,
                distinct: false,
                slice: SliceSpec::default(),
                force_empty: false,
            }),
            guard_lhs_null: true,
        }));
        let neg_in = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &expr_in,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(neg_in.sql.contains(
            "WHERE NOT ((REPLACE(\"items\".\"tag\", %s, %s) IN (SELECT \"u0\".\"name\" FROM \"items\" AS \"u0\") AND REPLACE(\"items\".\"tag\", %s, %s) IS NOT NULL))"
        ));
    }

    #[test]
    fn wrapped_aggregate_projection_keeps_filter_columns_and_parameters() {
        let expr = ScalarExpr::Coalesce(vec![
            ScalarExpr::Agg(Box::new(AggSpec {
                alias: "sum".into(),
                func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
                default_val: None,
                filter: Some(Box::new(FilterNode::Atom {
                    col_ref: ColRef::base("id"),
                    lookup: Lookup::Gt(SqlParam::Int(7)),
                })),
            })),
            ScalarExpr::Lit(SqlParam::Int(11)),
        ]);
        assert_eq!(
            expr.aggregate_subquery_columns().unwrap(),
            vec!["score", "id"]
        );
        let (sql, params, _) = aggregate_projection(
            &sample_schema(),
            "subquery",
            &[],
            Dialect::Postgres,
            &[SelectItem::Expr {
                alias: "total".into(),
                expr,
            }],
        );
        assert_eq!(
            sql,
            r#"SELECT COALESCE(SUM("subquery"."score") FILTER (WHERE "subquery"."id" > %s), %s) AS "total""#
        );
        assert_eq!(params, vec![SqlParam::Int(7), SqlParam::Int(11)]);
    }

    #[test]
    fn expr_wrapped_aggregates_select_having_and_aggregate_items() {
        use crate::windows::ExtFuncExpr;

        let schema = sample_schema();
        let filtered_sum = AggSpec {
            alias: "_agg".to_string(),
            func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
            default_val: None,
            filter: Some(Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Exact(SqlParam::Str("done".to_string())),
            })),
        };
        let neg_sum_mul = ScalarExpr::BinOp {
            op: ArithOp::Mul,
            left: Box::new(ScalarExpr::Agg(Box::new(filtered_sum.clone()))),
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(-1))),
        };
        let coal_neg_sum = ScalarExpr::Coalesce(vec![
            neg_sum_mul.clone(),
            ScalarExpr::Lit(SqlParam::Int(0)),
        ]);
        assert!(coal_neg_sum.contains_agg());
        assert!(!scalar_expr_can_be_null(&schema, &[], &coal_neg_sum));
        assert!(scalar_expr_can_be_null(&schema, &[], &neg_sum_mul));

        let neg_unary = ScalarExpr::Neg(Box::new(ScalarExpr::Agg(Box::new(filtered_sum.clone()))));
        assert!(neg_unary.contains_agg());
        assert!(scalar_expr_can_be_null(&schema, &[], &neg_unary));

        let sum_a_plus_b = ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::Agg(Box::new(AggSpec {
                alias: "_a".to_string(),
                func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
                default_val: None,
                filter: None,
            }))),
            right: Box::new(ScalarExpr::Agg(Box::new(AggSpec {
                alias: "_b".to_string(),
                func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("bonus"))),
                default_val: None,
                filter: None,
            }))),
        };
        let cast_sum = ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
            expr: Box::new(ScalarExpr::Agg(Box::new(AggSpec {
                alias: "_c".to_string(),
                func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
                default_val: None,
                filter: None,
            }))),
            sqlite_type: "decimal".to_string(),
            pg_type: "numeric(10, 2)".to_string(),
        }));
        assert!(cast_sum.contains_agg());

        let count_distinct = AggSpec {
            alias: "cnt".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::base("id")),
                distinct: true,
            },
            default_val: None,
            filter: None,
        };

        // Grouped SELECT + HAVING NOT on non-null coalesced aggregate omits IS NOT NULL guard
        let having_not_zero = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: coal_neg_sum.clone(),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(0))),
            guard_lhs_null: true,
            guard_rhs_null: true,
        }));
        let grp_pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("tag")),
                SelectItem::Expr {
                    alias: "completed".to_string(),
                    expr: coal_neg_sum.clone(),
                },
                SelectItem::Agg(count_distinct),
            ],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("tag"))],
            &having_not_zero,
            &[OrderTerm {
                target: OrderTarget::Alias("completed".to_string()),
                descending: false,
                nulls_first: None,
            }],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            grp_pg.sql,
            "SELECT \"items\".\"tag\", COALESCE((SUM(\"items\".\"score\") FILTER (WHERE \"items\".\"name\" = %s) * %s), %s) AS \"completed\", COUNT(DISTINCT \"items\".\"id\") AS \"cnt\" FROM \"items\" GROUP BY \"items\".\"tag\" HAVING NOT (COALESCE((SUM(\"items\".\"score\") FILTER (WHERE \"items\".\"name\" = %s) * %s), %s) = %s) ORDER BY \"completed\" ASC"
        );
        assert_eq!(
            grp_pg.params,
            vec![
                SqlParam::Str("done".to_string()),
                SqlParam::Int(-1),
                SqlParam::Int(0),
                SqlParam::Str("done".to_string()),
                SqlParam::Int(-1),
                SqlParam::Int(0),
                SqlParam::Int(0),
            ]
        );

        // Negated HAVING on nullable unary-negated aggregate emits IS NOT NULL guard
        let having_not_unary = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: neg_unary.clone(),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(-5))),
            guard_lhs_null: true,
            guard_rhs_null: true,
        }));
        let grp_sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[
                SelectItem::Col(ColRef::base("tag")),
                SelectItem::Expr {
                    alias: "neg_s".to_string(),
                    expr: neg_unary,
                },
            ],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("tag"))],
            &having_not_unary,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(grp_sq.sql.contains(
            "(-(SUM(\"items\".\"score\") FILTER (WHERE \"items\".\"name\" = %s))) AS \"neg_s\""
        ));
        assert!(grp_sq.sql.contains("IS NOT NULL"));

        // compile_aggregate_items with wrapped expressions on Postgres and SQLite
        let agg_pg = compile_aggregate_items(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Expr {
                    alias: "completed".to_string(),
                    expr: coal_neg_sum.clone(),
                },
                SelectItem::Expr {
                    alias: "combined".to_string(),
                    expr: sum_a_plus_b,
                },
                SelectItem::Expr {
                    alias: "casted".to_string(),
                    expr: cast_sum,
                },
            ],
            &FilterNode::AlwaysTrue,
            false,
            false,
        );
        assert_eq!(
            agg_pg.sql,
            "SELECT COALESCE((SUM(\"items\".\"score\") FILTER (WHERE \"items\".\"name\" = %s) * %s), %s) AS \"completed\", (SUM(\"items\".\"score\") + SUM(\"items\".\"bonus\")) AS \"combined\", (SUM(\"items\".\"score\"))::numeric(10, 2) AS \"casted\" FROM \"items\""
        );

        // Empty filter with elide_empty=false emits WHERE 1 = 0 rather than short-circuiting
        let empty_non_elided = compile_aggregate_items(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Expr {
                alias: "completed".to_string(),
                expr: coal_neg_sum.clone(),
            }],
            &FilterNode::AlwaysTrue,
            true,
            false,
        );
        assert!(!empty_non_elided.empty_result_set);
        assert!(empty_non_elided.sql.ends_with(" FROM \"items\" WHERE 1 = 0"));

        // Empty filter with elide_empty=true short-circuits with 0 SQL queries
        let empty_elided = compile_aggregate_items(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Expr {
                alias: "completed".to_string(),
                expr: coal_neg_sum,
            }],
            &FilterNode::AlwaysTrue,
            true,
            true,
        );
        assert!(empty_elided.empty_result_set);
    }

    #[test]
    fn sliced_exists_keeps_columns_that_determine_distinct_rows() {
        let schema = sample_schema();
        let subq = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("author_id"))],
            filter: FilterNode::AlwaysTrue,
            group_by: vec![GroupByTerm::Col(ColRef::base("author_id"))],
            having: FilterNode::AlwaysTrue,
            order_by: vec![OrderTerm {
                target: OrderTarget::Expr(ScalarExpr::BinOp {
                    op: ArithOp::Add,
                    left: Box::new(ScalarExpr::Col(ColRef::base("score"))),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(7))),
                }),
                descending: false,
                nulls_first: None,
            }],
            reversed: false,
            distinct: false,
            slice: SliceSpec {
                start: 1,
                stop: Some(4),
            },
            force_empty: false,
        };
        let distinct = SubqueryPlan {
            distinct: true,
            ..subq.clone()
        };
        let result = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Expr {
                alias: "second".into(),
                expr: ScalarExpr::Exists(Box::new(distinct)),
            }],
            &FilterNode::Exists(Box::new(subq)),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(result.sql.contains(r#"EXISTS(SELECT DISTINCT "u0"."author_id", ("u0"."score" + %s), 1 AS "a" FROM "items" AS "u0" GROUP BY "u0"."author_id", 2 LIMIT 1 OFFSET 1)"#));
        assert!(
            result
                .sql
                .ends_with(r#"GROUP BY "u1"."author_id" LIMIT 1 OFFSET 1)"#)
        );
        assert_eq!(result.params, vec![SqlParam::Int(7)]);
    }

    #[test]
    fn correlated_subquery_order_by_selected_expr_uses_ordinal() {
        let schema = sample_schema();
        let raise_expr = ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::OuterCol {
                col_ref: ColRef::base("score"),
                depth: 1,
            }),
            right: Box::new(ScalarExpr::Col(ColRef::base("score"))),
        };
        let subq = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Expr {
                alias: "combined_score".to_string(),
                expr: raise_expr.clone(),
            }],
            filter: FilterNode::AlwaysTrue,
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![OrderTerm {
                target: OrderTarget::Expr(raise_expr),
                descending: true,
                nulls_first: None,
            }],
            reversed: false,
            distinct: false,
            slice: SliceSpec {
                start: 0,
                stop: Some(1),
            },
            force_empty: false,
        };
        let outer_select = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Expr {
                alias: "max_combined".to_string(),
                expr: ScalarExpr::Subquery(Box::new(subq)),
            },
        ];
        let compiled = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &outer_select,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            compiled.sql,
            "SELECT \"items\".\"id\", (SELECT (\"items\".\"score\" + \"u0\".\"score\") AS \"combined_score\" FROM \"items\" AS \"u0\" ORDER BY 1 DESC LIMIT 1) AS \"max_combined\" FROM \"items\""
        );
    }

    #[test]
    fn negated_expr_cmp_and_annotation_null_guard_policies() {
        use crate::coverage_ext::CoverageExtFilter;

        let schema = sample_schema();
        let subq_plan = SubqueryPlan {
            schema: schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("score"))],
            filter: FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::base("author_id")),
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::OuterCol {
                    col_ref: ColRef::base("id"),
                    depth: 1,
                }),
                guard_lhs_null: true,
                guard_rhs_null: false,
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec {
                start: 0,
                stop: Some(1),
            },
            force_empty: false,
        };
        let subq_expr = ScalarExpr::Subquery(Box::new(subq_plan.clone()));

        // Annotation filter (~Q(subq_ann=1)) omits IS NOT NULL on LHS and RHS
        let ann_subq_excl = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: subq_expr.clone(),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(1))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        }));
        let r_ann = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &ann_subq_excl,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!r_ann.sql.contains("IS NOT NULL"));
        assert!(r_ann.sql.ends_with("WHERE NOT ((SELECT \"u0\".\"score\" FROM \"items\" AS \"u0\" WHERE \"u0\".\"author_id\" = \"items\".\"id\" LIMIT 1) = %s)"));

        // Annotation over nullable column (annotate(x=F("score")).exclude(x=1)) also omits IS NOT NULL
        let ann_col_excl = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("score")),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(1))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        }));
        let r_ann_col = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &ann_col_excl,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            r_ann_col.sql,
            "SELECT \"items\".\"id\" FROM \"items\" WHERE NOT (\"items\".\"score\" = %s)"
        );

        // Column vs non-column expression (exclude(score=Subquery(...))) guards ONLY LHS
        let col_vs_subq_excl = FilterNode::Not(Box::new(FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("score")),
            op: ExprCmpOp::Eq,
            rhs: Some(subq_expr.clone()),
            guard_lhs_null: true,
            guard_rhs_null: false,
        }));
        let r_col_subq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &col_vs_subq_excl,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(r_col_subq.sql.contains("\"items\".\"score\" IS NOT NULL"));
        assert!(!r_col_subq.sql.contains("LIMIT 1) IS NOT NULL"));

        // Negated annotation IN list, RANGE, and IN subquery omit IS NOT NULL when guard_lhs_null=false
        let ann_in_list = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::ExprInList {
                lhs: subq_expr.clone(),
                values: vec![SqlParam::Int(1), SqlParam::Int(2)],
                guard_lhs_null: false,
            },
        ))));
        let r_in_list = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &ann_in_list,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!r_in_list.sql.contains("IS NOT NULL"));
        assert!(r_in_list.sql.contains("IN (%s, %s)"));

        let ann_range = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::ExprRange {
                lhs: subq_expr.clone(),
                lo: SqlParam::Int(1),
                hi: SqlParam::Int(5),
                guard_lhs_null: false,
            },
        ))));
        let r_range = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &ann_range,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!r_range.sql.contains("IS NOT NULL"));
        assert!(r_range.sql.contains("BETWEEN %s AND %s"));

        let ann_in_subq = FilterNode::Not(Box::new(FilterNode::ExprInSubquery {
            lhs: subq_expr.clone(),
            subq: Box::new(SubqueryPlan {
                schema: schema.clone(),
                joins: vec![],
                select_items: vec![SelectItem::Col(ColRef::base("id"))],
                filter: FilterNode::AlwaysTrue,
                group_by: vec![],
                having: FilterNode::AlwaysTrue,
                order_by: vec![],
                reversed: false,
                distinct: false,
                slice: SliceSpec::default(),
                force_empty: false,
            }),
            guard_lhs_null: false,
        }));
        let r_in_subq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &ann_in_subq,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!r_in_subq.sql.contains("IS NOT NULL"));
        assert!(r_in_subq.sql.contains("IN (SELECT \"u1\".\"id\" FROM \"items\" AS \"u1\")"));

        // Compound Count(distinct=True, filter=~Q(score__isnull=False, subq_ann=1))
        let compound_filter = FilterNode::Not(Box::new(FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("score"),
                lookup: Lookup::IsNull(false),
            }),
            Box::new(FilterNode::ExprCmp {
                lhs: subq_expr,
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::Lit(SqlParam::Int(1))),
                guard_lhs_null: false,
                guard_rhs_null: false,
            }),
        )));
        let filtered_cnt = AggSpec {
            alias: "c".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::base("id")),
                distinct: true,
            },
            default_val: None,
            filter: Some(Box::new(compound_filter)),
        };
        let r_agg = compile_aggregate(
            &schema,
            &[],
            Dialect::Postgres,
            &[filtered_cnt],
            &FilterNode::AlwaysTrue,
            false,
        );
        assert!(r_agg.sql.contains(
            "COUNT(DISTINCT \"items\".\"id\") FILTER (WHERE NOT ((\"items\".\"score\" IS NOT NULL AND (SELECT \"u0\".\"score\" FROM \"items\" AS \"u0\" WHERE \"u0\".\"author_id\" = \"items\".\"id\" LIMIT 1) = %s)))"
        ));
    }

    #[test]
    fn group_by_expr_ordinal_and_unselected_and_mixed_compilation() {
        let schema = sample_schema();
        let bucket_expr = ScalarExpr::Case {
            branches: vec![(
                FilterNode::Atom {
                    col_ref: ColRef::base("author_id"),
                    lookup: Lookup::IsNull(false),
                },
                ScalarExpr::Concat(vec![
                    ScalarExpr::Lit(SqlParam::Str("a:".to_string())),
                    ScalarExpr::Col(ColRef::base("name")),
                ]),
            )],
            default: Box::new(ScalarExpr::Concat(vec![
                ScalarExpr::Lit(SqlParam::Str("u:".to_string())),
                ScalarExpr::Col(ColRef::base("tag")),
            ])),
        };
        let agg_cnt = AggSpec {
            alias: "cnt".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::base("id")),
                distinct: false,
            },
            default_val: None,
            filter: None,
        };
        let having_gt = FilterNode::AggCmp {
            agg: agg_cnt.clone(),
            op: ExprCmpOp::Gt,
            rhs: Some(SqlParam::Int(1)),
        };

        // 1. Selected expression in GROUP BY and ORDER BY emits positional ordinal 1 with zero duplicate params.
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let res = compile_select(
                &schema,
                &[],
                dialect,
                &[
                    SelectItem::Expr {
                        alias: "bucket".to_string(),
                        expr: bucket_expr.clone(),
                    },
                    SelectItem::Agg(agg_cnt.clone()),
                ],
                &FilterNode::Atom {
                    col_ref: ColRef::base("score"),
                    lookup: Lookup::Gt(SqlParam::Int(10)),
                },
                &[GroupByTerm::Expr(bucket_expr.clone())],
                &having_gt,
                &[OrderTerm {
                    target: OrderTarget::Expr(bucket_expr.clone()),
                    descending: false,
                    nulls_first: None,
                }],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert!(res.sql.contains("GROUP BY 1 HAVING COUNT(\"items\".\"id\") > %s ORDER BY 1 ASC"));
            // 4 Concat empty-string params + 2 prefix params in SELECT, 1 WHERE param, 1 HAVING param = 8 total.
            assert_eq!(res.params.len(), 8);
            assert_eq!(res.params[0], SqlParam::Str("a:".to_string()));
            assert_eq!(res.params[6], SqlParam::Int(10));
            assert_eq!(res.params[7], SqlParam::Int(1));
        }

        // 2. Unselected GroupByTerm::Expr renders directly in GROUP BY with strict clause parameter order.
        let unselected = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Agg(agg_cnt.clone())],
            &FilterNode::Atom {
                col_ref: ColRef::base("score"),
                lookup: Lookup::Gt(SqlParam::Int(5)),
            },
            &[GroupByTerm::Expr(bucket_expr.clone())],
            &having_gt,
            &[OrderTerm {
                target: OrderTarget::Alias("cnt".to_string()),
                descending: true,
                nulls_first: None,
            }],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(unselected.sql.contains("WHERE \"items\".\"score\" > %s GROUP BY CASE WHEN"));
        assert!(unselected.sql.ends_with("HAVING COUNT(\"items\".\"id\") > %s ORDER BY \"cnt\" DESC"));
        assert_eq!(unselected.params.len(), 8);
        assert_eq!(unselected.params[0], SqlParam::Int(5));
        assert_eq!(unselected.params[1], SqlParam::Str("a:".to_string()));
        assert_eq!(unselected.params[7], SqlParam::Int(1));

        // 3. Mixed GroupByTerm::Col + GroupByTerm::Expr + HAVING + ORDER BY.
        let mixed = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("tag")),
                SelectItem::Expr {
                    alias: "bucket".to_string(),
                    expr: bucket_expr.clone(),
                },
                SelectItem::Agg(agg_cnt.clone()),
            ],
            &FilterNode::AlwaysTrue,
            &[
                GroupByTerm::Col(ColRef::base("tag")),
                GroupByTerm::Expr(bucket_expr.clone()),
            ],
            &having_gt,
            &[
                OrderTerm {
                    target: OrderTarget::Col(ColRef::base("tag")),
                    descending: false,
                    nulls_first: None,
                },
                OrderTerm {
                    target: OrderTarget::Expr(bucket_expr.clone()),
                    descending: true,
                    nulls_first: None,
                },
            ],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(mixed
            .sql
            .ends_with("GROUP BY \"items\".\"tag\", 2 HAVING COUNT(\"items\".\"id\") > %s ORDER BY \"items\".\"tag\" ASC, 2 DESC"));
        assert_eq!(mixed.params.len(), 7);

        // 4. compile_count and compile_exists on GroupByTerm::Expr.
        let cnt = compile_count(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Expr {
                    alias: "bucket".to_string(),
                    expr: bucket_expr.clone(),
                },
                SelectItem::Agg(agg_cnt),
            ],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Expr(bucket_expr.clone())],
            &having_gt,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(cnt.sql.starts_with("SELECT COUNT(*) FROM (SELECT CASE WHEN "));
        assert!(cnt.sql.contains(" AS \"__g0\" FROM \"items\" GROUP BY 1 HAVING "));
        assert_eq!(cnt.params.len(), 7);

        let ex = compile_exists(
            &schema,
            &[],
            Dialect::Postgres,
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Expr(bucket_expr)],
            &having_gt,
            &[],
            false,
            SliceSpec::default(),
            false,
        );
        assert!(ex.sql.starts_with("SELECT 1 AS \"a\" FROM \"items\" GROUP BY CASE WHEN "));
        assert!(ex.sql.ends_with("LIMIT 1"));
        assert_eq!(ex.params.len(), 7);
    }

    #[test]
    fn joined_default_ordering_inner_left_reverse_and_overrides() {
        let mut schema = sample_schema();
        schema.default_ordering = vec![
            OrderTerm {
                target: OrderTarget::Col(ColRef::joined("author", "name")),
                descending: false,
                nulls_first: None,
            },
            OrderTerm {
                target: OrderTarget::Col(ColRef::base("id")),
                descending: true,
                nulls_first: None,
            },
        ];

        // Non-nullable FK ordering uses INNER JOIN.
        let inner_join = author_join(false);
        let sel_inner = compile_select(
            &schema,
            &[inner_join.clone()],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &schema.default_ordering,
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sel_inner.sql,
            "SELECT \"items\".\"id\" FROM \"items\" INNER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\") ORDER BY \"j1\".\"name\" ASC, \"items\".\"id\" DESC"
        );

        // Nullable FK ordering uses LEFT OUTER JOIN and preserves NULL-FK rows.
        let left_join = author_join(true);
        let sel_left_rev = compile_select(
            &schema,
            &[left_join],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &schema.default_ordering,
            true,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sel_left_rev.sql,
            "SELECT \"items\".\"id\" FROM \"items\" LEFT OUTER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\") ORDER BY \"j1\".\"name\" DESC, \"items\".\"id\" ASC"
        );

        // Explicit empty order_by or GROUP BY suppresses default ordering and requires no ordering join.
        let sel_cleared = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(sel_cleared.sql, "SELECT \"items\".\"id\" FROM \"items\"");

        let sel_grouped = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sel_grouped.sql,
            "SELECT \"items\".\"tag\" FROM \"items\" GROUP BY \"items\".\"tag\""
        );
    }

    #[test]
    fn compiles_mod_and_pow_arith_ops_sqlite_and_pg() {
        let mut nullable = HashMap::new();
        nullable.insert("id".to_string(), false);
        nullable.insert("a".to_string(), false);
        nullable.insert("b".to_string(), false);
        let schema = TableSchema {
            table: "nums".to_string(),
            nullable_by_col: nullable,
            default_columns: vec!["id".to_string(), "a".to_string(), "b".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };
        let mod_expr = ScalarExpr::BinOp {
            op: ArithOp::Mod,
            left: Box::new(ScalarExpr::Col(ColRef::base("a"))),
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(7))),
        };
        let pow_expr = ScalarExpr::BinOp {
            op: ArithOp::Pow,
            left: Box::new(ScalarExpr::Col(ColRef::base("a"))),
            right: Box::new(ScalarExpr::Col(ColRef::base("b"))),
        };
        assert!(scalar_expr_can_be_null(&schema, &[], &mod_expr));
        assert!(scalar_expr_can_be_null(&schema, &[], &pow_expr));

        let items = vec![
            SelectItem::Expr {
                alias: "m".to_string(),
                expr: mod_expr,
            },
            SelectItem::Expr {
                alias: "p".to_string(),
                expr: pow_expr,
            },
        ];
        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sq.sql,
            "SELECT (\"nums\".\"a\" %% %s) AS \"m\", (POWER(\"nums\".\"a\", \"nums\".\"b\")) AS \"p\" FROM \"nums\""
        );
        assert_eq!(sq.params, vec![SqlParam::Int(7)]);

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            pg.sql,
            "SELECT (\"nums\".\"a\" %% %s) AS \"m\", (\"nums\".\"a\" ^ \"nums\".\"b\") AS \"p\" FROM \"nums\""
        );
        assert_eq!(pg.params, vec![SqlParam::Int(7)]);
    }

    #[test]
    fn filtered_relation_extra_on_clause_and_param_ordering() {
        let schema = sample_schema();
        let mut book_nulls = HashMap::new();
        book_nulls.insert("id".to_string(), false);
        book_nulls.insert("author_id".to_string(), false);
        book_nulls.insert("year".to_string(), false);
        book_nulls.insert("title".to_string(), true);

        let filtered_join = JoinSpec {
            fk_name: "recent_books".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "books".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "author_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: book_nulls.clone(),
            extra_on: Some(FilterNode::Atom {
                col_ref: ColRef::joined("recent_books", "year"),
                lookup: Lookup::Gte(SqlParam::Int(2024)),
            }),
        };

        let select_items = vec![
            SelectItem::Expr {
                alias: "sel_val".to_string(),
                expr: ScalarExpr::BinOp {
                    op: ArithOp::Add,
                    left: Box::new(ScalarExpr::Col(ColRef::base("base"))),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(10))),
                },
            },
            SelectItem::Agg(AggSpec {
                alias: "book_cnt".to_string(),
                func: AggFunc::Count {
                    expr: ScalarExpr::Col(ColRef::joined("recent_books", "id")),
                    distinct: false,
                },
                default_val: None,
                filter: None,
            }),
        ];
        let where_flt = FilterNode::Atom {
            col_ref: ColRef::base("tag"),
            lookup: Lookup::Exact(SqlParam::Str("featured".to_string())),
        };
        let group_by = vec![GroupByTerm::Expr(ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::Col(ColRef::base("base"))),
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(99))),
        })];
        let having = FilterNode::AggCmp {
            agg: AggSpec {
                alias: "book_cnt".to_string(),
                func: AggFunc::Count {
                    expr: ScalarExpr::Col(ColRef::joined("recent_books", "id")),
                    distinct: false,
                },
                default_val: None,
                filter: None,
            },
            op: ExprCmpOp::Gte,
            rhs: Some(SqlParam::Int(2)),
        };
        let order_by = vec![OrderTerm {
            target: OrderTarget::Expr(ScalarExpr::BinOp {
                op: ArithOp::Add,
                left: Box::new(ScalarExpr::Col(ColRef::base("base"))),
                right: Box::new(ScalarExpr::Lit(SqlParam::Int(77))),
            }),
            descending: true,
            nulls_first: None,
        }];

        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let sel = compile_select(
                &schema,
                std::slice::from_ref(&filtered_join),
                dialect,
                &select_items,
                &where_flt,
                &group_by,
                &having,
                &order_by,
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert!(sel.sql.contains(
                "LEFT OUTER JOIN \"books\" AS \"j1\" ON (\"items\".\"id\" = \"j1\".\"author_id\" AND (\"j1\".\"year\" >= %s))"
            ));
            assert!(sel.sql.contains(", 1, 3 HAVING "));
            assert!(sel.sql.ends_with("ORDER BY 3 DESC"));
            assert_eq!(sel.sql.matches("%s").count(), sel.params.len());
            assert_eq!(
                sel.params,
                vec![
                    SqlParam::Int(10),
                    SqlParam::Int(77),
                    SqlParam::Int(2024),
                    SqlParam::Str("featured".to_string()),
                    SqlParam::Int(99),
                    SqlParam::Int(2),
                ]
            );
        }

        // Strict WHERE on filtered alias promotes LEFT OUTER JOIN to INNER JOIN while preserving extra_on
        let strict_where = FilterNode::Atom {
            col_ref: ColRef::joined("recent_books", "id"),
            lookup: Lookup::IsNull(false),
        };
        let promoted = compile_select(
            &schema,
            std::slice::from_ref(&filtered_join),
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &strict_where,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(promoted.sql.contains(
            "INNER JOIN \"books\" AS \"j1\" ON (\"items\".\"id\" = \"j1\".\"author_id\" AND (\"j1\".\"year\" >= %s)) WHERE \"j1\".\"id\" IS NOT NULL"
        ));
        assert_eq!(promoted.params, vec![SqlParam::Int(2024)]);

        // COUNT, EXISTS, and AGGREGATE preserve JOIN ON params before WHERE params
        let cnt = compile_count(
            &schema,
            std::slice::from_ref(&filtered_join),
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &where_flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(cnt.sql.contains("ON (\"items\".\"id\" = \"j1\".\"author_id\" AND (\"j1\".\"year\" >= %s)) WHERE \"items\".\"tag\" = %s"));
        assert_eq!(
            cnt.params,
            vec![SqlParam::Int(2024), SqlParam::Str("featured".to_string())]
        );

        let ex = compile_exists(
            &schema,
            std::slice::from_ref(&filtered_join),
            Dialect::Sqlite,
            &where_flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            SliceSpec::default(),
            false,
        );
        assert!(ex.sql.contains("ON (\"items\".\"id\" = \"j1\".\"author_id\" AND (\"j1\".\"year\" >= %s)) WHERE \"items\".\"tag\" = %s"));
        assert_eq!(
            ex.params,
            vec![SqlParam::Int(2024), SqlParam::Str("featured".to_string())]
        );

        // AlwaysFalse extra_on stays LEFT OUTER with (1 = 0) and does NOT empty-short-circuit base rows
        let false_join = JoinSpec {
            fk_name: "empty_books".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "books".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "author_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: book_nulls,
            extra_on: Some(FilterNode::AlwaysFalse),
        };
        let left_false = compile_select(
            &schema,
            &[false_join],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(!left_false.empty_result_set);
        assert!(left_false
            .sql
            .contains("LEFT OUTER JOIN \"books\" AS \"j1\" ON (\"items\".\"id\" = \"j1\".\"author_id\" AND (1 = 0))"));
    }

    #[test]
    fn compile_joined_update_sql_params_and_empty_short_circuit() {
        let schema = sample_schema();
        let mut author = author_join(true);
        author.extra_on = Some(FilterNode::Atom {
            col_ref: ColRef::joined("author", "country"),
            lookup: Lookup::Exact(SqlParam::Str("CA".to_string())),
        });
        let filter = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("author", "name"),
                lookup: Lookup::Exact(SqlParam::Str("Ada".to_string())),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("tag"),
                lookup: Lookup::Exact(SqlParam::Str("draft".to_string())),
            }),
        );
        let assignments = vec![
            ("tag".to_string(), UpdateValue::Literal(SqlParam::Str("queued".to_string()))),
            (
                "base".to_string(),
                UpdateValue::Expr(ScalarExpr::BinOp {
                    op: ArithOp::Add,
                    left: Box::new(ScalarExpr::Col(ColRef::base("base"))),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(3))),
                }),
            ),
        ];

        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let upd = compile_update_with_joins(
                &schema,
                std::slice::from_ref(&author),
                dialect,
                &assignments,
                &filter,
                false,
            );
            assert!(!upd.empty_result_set);
            assert_eq!(
                upd.sql,
                "UPDATE \"items\" SET \"tag\" = %s, \"base\" = (\"items\".\"base\" + %s) WHERE \"items\".\"id\" IN (SELECT \"u0\".\"id\" FROM \"items\" AS \"u0\" INNER JOIN \"authors\" AS \"u0_j1\" ON (\"u0\".\"author_id\" = \"u0_j1\".\"id\" AND (\"u0_j1\".\"country\" = %s)) WHERE (\"u0_j1\".\"name\" = %s AND \"u0\".\"tag\" = %s))"
            );
            assert_eq!(
                upd.params,
                vec![
                    SqlParam::Str("queued".to_string()),
                    SqlParam::Int(3),
                    SqlParam::Str("CA".to_string()),
                    SqlParam::Str("Ada".to_string()),
                    SqlParam::Str("draft".to_string()),
                ]
            );
        }

        let empty_upd = compile_update_with_joins(
            &schema,
            std::slice::from_ref(&author),
            Dialect::Postgres,
            &assignments,
            &FilterNode::Atom {
                col_ref: ColRef::base("id"),
                lookup: Lookup::InList(vec![]),
            },
            false,
        );
        assert!(empty_upd.empty_result_set);
        assert!(empty_upd.sql.is_empty());
        assert!(empty_upd.params.is_empty());
    }

    #[test]
    fn negated_in_subquery_m2m_agg_filter_negated_having_and_qualify_window() {
        let mut item_nulls = HashMap::new();
        item_nulls.insert("id".to_string(), false);
        item_nulls.insert("code".to_string(), true);
        item_nulls.insert("deleted_at".to_string(), true);
        item_nulls.insert("score".to_string(), true);
        let item_schema = TableSchema {
            table: "items".to_string(),
            pk_column: "id".to_string(),
            default_columns: vec![
                "id".to_string(),
                "code".to_string(),
                "deleted_at".to_string(),
                "score".to_string(),
            ],
            default_ordering: Vec::new(),
            nullable_by_col: item_nulls,
        };

        let mut child_nulls = HashMap::new();
        child_nulls.insert("id".to_string(), false);
        child_nulls.insert("item_id".to_string(), true);
        child_nulls.insert("val".to_string(), true);
        let child_schema = TableSchema {
            table: "children".to_string(),
            pk_column: "id".to_string(),
            default_columns: vec!["id".to_string(), "item_id".to_string(), "val".to_string()],
            default_ordering: Vec::new(),
            nullable_by_col: child_nulls,
        };

        // 1. Negated IN (SELECT nullable_col) on non-nullable PK vs nullable column.
        let nullable_subq = SubqueryPlan {
            schema: child_schema.clone(),
            joins: Vec::new(),
            select_items: vec![SelectItem::Col(ColRef::base("item_id"))],
            filter: FilterNode::AlwaysTrue,
            group_by: Vec::new(),
            having: FilterNode::AlwaysTrue,
            order_by: Vec::new(),
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let neg_pk_in = FilterNode::Not(Box::new(FilterNode::InSubquery {
            outer_joins: Vec::new(),
            col_ref: ColRef::base("id"),
            subq: Box::new(nullable_subq.clone()),
        }));
        let neg_code_in = FilterNode::Not(Box::new(FilterNode::InSubquery {
            outer_joins: Vec::new(),
            col_ref: ColRef::base("code"),
            subq: Box::new(nullable_subq),
        }));
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let r_pk = compile_select(
                &item_schema,
                &[],
                dialect,
                &[SelectItem::Col(ColRef::base("id"))],
                &neg_pk_in,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert_eq!(
                r_pk.sql,
                "SELECT \"items\".\"id\" FROM \"items\" WHERE NOT (\"items\".\"id\" IN (SELECT \"u0\".\"item_id\" FROM \"children\" AS \"u0\"))"
            );
            let r_code = compile_select(
                &item_schema,
                &[],
                dialect,
                &[SelectItem::Col(ColRef::base("id"))],
                &neg_code_in,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                SliceSpec::default(),
                false,
            );
            assert_eq!(
                r_code.sql,
                "SELECT \"items\".\"id\" FROM \"items\" WHERE NOT ((\"items\".\"code\" IN (SELECT \"u0\".\"item_id\" FROM \"children\" AS \"u0\") AND \"items\".\"code\" IS NOT NULL))"
            );
        }

        // 2. M2M aggregate FILTER with ~Q(tags__status='removed'), negated compound HAVING, and GROUP BY/HAVING IN subquery.
        let mut through_nulls = HashMap::new();
        through_nulls.insert("item_id".to_string(), false);
        through_nulls.insert("tag_id".to_string(), false);
        let mut tag_nulls = HashMap::new();
        tag_nulls.insert("id".to_string(), false);
        tag_nulls.insert("deleted_at".to_string(), true);
        tag_nulls.insert("status".to_string(), true);
        let m2m_joins = vec![
            JoinSpec {
                fk_name: "tags__through".to_string(),
                parent_join_key: None,
                fk_col: "id".to_string(),
                target_table: "item_tags".to_string(),
                target_alias: "j1".to_string(),
                target_pk_col: "item_id".to_string(),
                fk_nullable: true,
                target_nullable_by_col: through_nulls,
                extra_on: None,
            },
            JoinSpec {
                fk_name: "tags".to_string(),
                parent_join_key: Some("tags__through".to_string()),
                fk_col: "tag_id".to_string(),
                target_table: "tags".to_string(),
                target_alias: "j2".to_string(),
                target_pk_col: "id".to_string(),
                fk_nullable: true,
                target_nullable_by_col: tag_nulls,
                extra_on: None,
            },
        ];
        let raw_total = AggSpec {
            alias: "raw_total".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::joined("tags__through", "tag_id")),
                distinct: true,
            },
            default_val: None,
            filter: Some(Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("tags", "deleted_at"),
                lookup: Lookup::IsNull(true),
            })),
        };
        let raw_kept = AggSpec {
            alias: "raw_kept".to_string(),
            func: AggFunc::Count {
                expr: ScalarExpr::Col(ColRef::joined("tags__through", "tag_id")),
                distinct: true,
            },
            default_val: None,
            filter: Some(Box::new(FilterNode::And(
                Box::new(FilterNode::Atom {
                    col_ref: ColRef::joined("tags", "deleted_at"),
                    lookup: Lookup::IsNull(true),
                }),
                Box::new(FilterNode::Not(Box::new(FilterNode::Atom {
                    col_ref: ColRef::joined("tags", "status"),
                    lookup: Lookup::Exact(SqlParam::Str("removed".to_string())),
                }))),
            ))),
        };
        let compound_having = FilterNode::Not(Box::new(FilterNode::And(
            Box::new(FilterNode::AggCmp {
                agg: raw_total.clone(),
                op: ExprCmpOp::Gt,
                rhs: Some(SqlParam::Int(0)),
            }),
            Box::new(FilterNode::AggCmp {
                agg: raw_kept.clone(),
                op: ExprCmpOp::Eq,
                rhs: Some(SqlParam::Int(0)),
            }),
        )));
        let grouped_subq = SubqueryPlan {
            schema: item_schema.clone(),
            joins: m2m_joins,
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::Atom {
                col_ref: ColRef::base("deleted_at"),
                lookup: Lookup::IsNull(true),
            },
            group_by: vec![GroupByTerm::Col(ColRef::base("id"))],
            having: compound_having,
            order_by: Vec::new(),
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let outer_res = compile_select(
            &item_schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::InSubquery {
                outer_joins: Vec::new(),
                col_ref: ColRef::base("id"),
                subq: Box::new(grouped_subq),
            },
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(outer_res.sql.contains(
            "FILTER (WHERE (\"u0_j2\".\"deleted_at\" IS NULL AND NOT ((\"u0_j2\".\"status\" = %s AND \"u0_j2\".\"status\" IS NOT NULL))))"
        ));
        assert!(outer_res.sql.contains("GROUP BY \"u0\".\"id\" HAVING NOT ("));
        assert_eq!(
            outer_res.params,
            vec![
                SqlParam::Int(0),
                SqlParam::Str("removed".to_string()),
                SqlParam::Int(0),
            ]
        );

        // 3. Negated HAVING on nullable Sum omits IS NOT NULL guard (matches Django 3VL).
        let sum_agg = AggSpec {
            alias: "s".to_string(),
            func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
            default_val: None,
            filter: None,
        };
        let neg_sum_having = FilterNode::Not(Box::new(FilterNode::AggCmp {
            agg: sum_agg.clone(),
            op: ExprCmpOp::Gt,
            rhs: Some(SqlParam::Int(10)),
        }));
        let res_neg_sum = compile_select(
            &item_schema,
            &[],
            Dialect::Sqlite,
            &[
                SelectItem::Col(ColRef::base("code")),
                SelectItem::Agg(sum_agg),
            ],
            &FilterNode::AlwaysTrue,
            &[GroupByTerm::Col(ColRef::base("code"))],
            &neg_sum_having,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            res_neg_sum.sql,
            "SELECT \"items\".\"code\", SUM(\"items\".\"score\") AS \"s\" FROM \"items\" GROUP BY \"items\".\"code\" HAVING NOT (SUM(\"items\".\"score\") > %s)"
        );
        assert!(!res_neg_sum.sql.contains("IS NOT NULL"));

        // 4. QUALIFY derived-table wrapping for filtered Window annotation across select, count, exists.
        let prior_expr = ScalarExpr::Coalesce(vec![
            ScalarExpr::Col(ColRef::base("score")),
            ScalarExpr::Lit(SqlParam::Int(0)),
        ]);
        let win_expr = ScalarExpr::Window(Box::new(crate::windows::WindowSpec {
            func: crate::windows::WindowFunc::RowNumber,
            partition_by: vec![ScalarExpr::Col(ColRef::base("code"))],
            order_by: vec![
                crate::windows::WindowOrderTerm {
                    expr: prior_expr.clone(),
                    descending: true,
                    nulls_first: None,
                },
                crate::windows::WindowOrderTerm {
                    expr: ScalarExpr::Col(ColRef::base("id")),
                    descending: false,
                    nulls_first: None,
                },
            ],
            frame: None,
        }));
        let qualify_flt = FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("rank")),
            op: ExprCmpOp::Lte,
            rhs: Some(ScalarExpr::Lit(SqlParam::Int(2))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        };
        let sel_items = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Expr {
                alias: "prior".to_string(),
                expr: prior_expr,
            },
            SelectItem::Expr {
                alias: "rank".to_string(),
                expr: win_expr.clone(),
            },
        ];
        let q_exprs = vec![("rank".to_string(), win_expr.clone())];
        let q_sel = compile_qualify_select(
            &item_schema,
            &[],
            Dialect::Postgres,
            &sel_items,
            &FilterNode::Atom {
                col_ref: ColRef::base("deleted_at"),
                lookup: Lookup::IsNull(true),
            },
            &[],
            &FilterNode::AlwaysTrue,
            &qualify_flt,
            &q_exprs,
            &[
                OrderTerm {
                    target: OrderTarget::Expr(win_expr),
                    descending: false,
                    nulls_first: None,
                },
                OrderTerm {
                    target: OrderTarget::Col(ColRef::base("id")),
                    descending: false,
                    nulls_first: None,
                },
            ],
            false,
            SliceSpec {
                start: 0,
                stop: Some(5),
            },
            false,
        );
        assert_eq!(
            q_sel.sql,
            "SELECT \"qualify\".\"__q0\", \"qualify\".\"__q1\", \"qualify\".\"__q2\" FROM (SELECT \"items\".\"id\" AS \"__q0\", COALESCE(\"items\".\"score\", %s) AS \"__q1\", ROW_NUMBER() OVER (PARTITION BY \"items\".\"code\" ORDER BY COALESCE(\"items\".\"score\", %s) DESC, \"items\".\"id\" ASC) AS \"__q2\" FROM \"items\" WHERE \"items\".\"deleted_at\" IS NULL) \"qualify\" WHERE \"qualify\".\"__q2\" <= %s ORDER BY \"qualify\".\"__q2\" ASC, \"qualify\".\"__q0\" ASC LIMIT 5"
        );
        assert_eq!(
            q_sel.params,
            vec![SqlParam::Int(0), SqlParam::Int(0), SqlParam::Int(2)]
        );

        let q_cnt = compile_qualify_count(
            &item_schema,
            &[],
            Dialect::Sqlite,
            &sel_items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &qualify_flt,
            &q_exprs,
            &[],
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(q_cnt.sql.to_lowercase().matches("select").count(), 3);
        assert!(!q_cnt.sql.to_lowercase().contains("group by"));
        assert_eq!(q_cnt.params, vec![SqlParam::Int(0), SqlParam::Int(2)]);

        let q_ex = compile_qualify_exists(
            &item_schema,
            &[],
            Dialect::Postgres,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &qualify_flt,
            &q_exprs,
            &[],
            false,
            SliceSpec::default(),
            false,
        );
        assert!(q_ex.sql.ends_with("LIMIT 1"));
    }

    #[test]
    fn expr_aggregates_clause_param_ordering() {
        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("text".to_string(), true);

        let mut item_nulls = HashMap::new();
        item_nulls.insert("id".to_string(), false);
        item_nulls.insert("parent_id".to_string(), true);
        item_nulls.insert("grp".to_string(), false);
        item_nulls.insert("text".to_string(), true);
        item_nulls.insert("subtitle".to_string(), true);
        item_nulls.insert("meta".to_string(), true);
        item_nulls.insert("qty".to_string(), false);
        item_nulls.insert("rate".to_string(), false);
        item_nulls.insert("active".to_string(), false);
        let item_schema = TableSchema {
            table: "items".to_string(),
            nullable_by_col: item_nulls,
            default_columns: vec!["id".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };
        let parent_join = JoinSpec {
            fk_name: "parent".to_string(),
            parent_join_key: None,
            fk_col: "parent_id".to_string(),
            target_table: "parents".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: parent_nulls,
            extra_on: None,
        };

        let len_sum_expr = ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::BinOp {
                op: ArithOp::Add,
                left: Box::new(ScalarExpr::UnaryFunc {
                    func: ScalarFunc::Length,
                    arg: Box::new(ScalarExpr::Col(ColRef::base("text"))),
                }),
                right: Box::new(ScalarExpr::UnaryFunc {
                    func: ScalarFunc::Length,
                    arg: Box::new(ScalarExpr::Col(ColRef::base("subtitle"))),
                }),
            }),
            right: Box::new(ScalarExpr::Coalesce(vec![
                ScalarExpr::UnaryFunc {
                    func: ScalarFunc::Length,
                    arg: Box::new(ScalarExpr::ExtFunc(Box::new(
                        crate::windows::ExtFuncExpr::Cast {
                            expr: Box::new(ScalarExpr::Col(ColRef::base("meta"))),
                            sqlite_type: "text".to_string(),
                            pg_type: "text".to_string(),
                        },
                    ))),
                },
                ScalarExpr::Lit(SqlParam::Int(0)),
            ])),
        };
        let sum_agg = AggSpec {
            alias: "total".to_string(),
            func: AggFunc::Sum(len_sum_expr),
            default_val: Some(SqlParam::Int(0)),
            filter: Some(Box::new(FilterNode::Atom {
                col_ref: ColRef::base("active"),
                lookup: Lookup::Exact(SqlParam::Bool(true)),
            })),
        };
        let agg_sq = compile_aggregate(
            &item_schema,
            &[],
            Dialect::Sqlite,
            std::slice::from_ref(&sum_agg),
            &FilterNode::Atom {
                col_ref: ColRef::base("qty"),
                lookup: Lookup::Gt(SqlParam::Int(1)),
            },
            false,
        );
        assert_eq!(
            agg_sq.sql,
            "SELECT COALESCE(SUM(((LENGTH(\"items\".\"text\") + LENGTH(\"items\".\"subtitle\")) + COALESCE(LENGTH(CAST(\"items\".\"meta\" AS text)), %s))) FILTER (WHERE \"items\".\"active\" = 1), %s) AS \"total\" FROM \"items\" WHERE \"items\".\"qty\" > %s"
        );
        assert_eq!(
            agg_sq.params,
            vec![SqlParam::Int(0), SqlParam::Int(0), SqlParam::Int(1)]
        );

        let agg_pg = compile_aggregate(
            &item_schema,
            &[],
            Dialect::Postgres,
            &[sum_agg],
            &FilterNode::Atom {
                col_ref: ColRef::base("qty"),
                lookup: Lookup::Gt(SqlParam::Int(1)),
            },
            false,
        );
        assert!(agg_pg.sql.contains("LENGTH((\"items\".\"meta\")::text)"));
        assert_eq!(
            agg_pg.params,
            vec![
                SqlParam::Int(0),
                SqlParam::Bool(true),
                SqlParam::Int(0),
                SqlParam::Int(1),
            ]
        );

        // Grouped query with correlated Exists inside Max(Cast(...)), Substr(rel__text, 1, 120),
        // Avg(qty * rate), SumDistinct, and HAVING parameter ordering
        let inner_subq = SubqueryPlan {
            schema: item_schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::And(
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("parent_id")),
                    op: ExprCmpOp::Eq,
                    rhs: Some(ScalarExpr::OuterCol {
                        col_ref: ColRef::base("parent_id"),
                        depth: 1,
                    }),
                    guard_lhs_null: true,
                    guard_rhs_null: true,
                }),
                Box::new(FilterNode::Atom {
                    col_ref: ColRef::base("active"),
                    lookup: Lookup::Exact(SqlParam::Bool(true)),
                }),
            ),
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let flag_agg = AggSpec {
            alias: "flag".to_string(),
            func: AggFunc::Max(ScalarExpr::ExtFunc(Box::new(
                crate::windows::ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Exists(Box::new(inner_subq))),
                    sqlite_type: "integer".to_string(),
                    pg_type: "integer".to_string(),
                },
            ))),
            default_val: None,
            filter: None,
        };
        let excerpt_agg = AggSpec {
            alias: "excerpt".to_string(),
            func: AggFunc::Max(ScalarExpr::ExtFunc(Box::new(
                crate::windows::ExtFuncExpr::Substr {
                    expr: Box::new(ScalarExpr::Col(ColRef::joined("parent", "text"))),
                    pos: Box::new(ScalarExpr::Lit(SqlParam::Int(1))),
                    length: Some(Box::new(ScalarExpr::Lit(SqlParam::Int(120)))),
                },
            ))),
            default_val: None,
            filter: None,
        };
        let distinct_sum = AggSpec {
            alias: "uniq_qty".to_string(),
            func: AggFunc::SumDistinct(ScalarExpr::BinOp {
                op: ArithOp::Mul,
                left: Box::new(ScalarExpr::Col(ColRef::base("qty"))),
                right: Box::new(ScalarExpr::Lit(SqlParam::Int(2))),
            }),
            default_val: None,
            filter: None,
        };
        let grouped_pg = compile_select(
            &item_schema,
            std::slice::from_ref(&parent_join),
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("grp")),
                SelectItem::Agg(flag_agg),
                SelectItem::Agg(excerpt_agg),
                SelectItem::Agg(distinct_sum.clone()),
            ],
            &FilterNode::Atom {
                col_ref: ColRef::base("qty"),
                lookup: Lookup::Gte(SqlParam::Int(0)),
            },
            &[GroupByTerm::Col(ColRef::base("grp"))],
            &FilterNode::AggCmp {
                agg: distinct_sum,
                op: ExprCmpOp::Gt,
                rhs: Some(SqlParam::Int(5)),
            },
            &[OrderTerm {
                target: OrderTarget::Col(ColRef::base("grp")),
                descending: false,
                nulls_first: None,
            }],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(grouped_pg
            .sql
            .contains("MAX((EXISTS(SELECT 1 AS \"a\" FROM \"items\" AS \"u0\""));
        assert!(grouped_pg.sql.contains("MAX(SUBSTRING(\"j1\".\"text\", %s, %s))"));
        assert!(grouped_pg.sql.contains("SUM(DISTINCT (\"items\".\"qty\" * %s))"));
        assert!(grouped_pg.sql.contains("GROUP BY \"items\".\"grp\" HAVING SUM(DISTINCT (\"items\".\"qty\" * %s)) > %s"));
        assert_eq!(
            grouped_pg.params,
            vec![
                SqlParam::Bool(true),
                SqlParam::Int(1),
                SqlParam::Int(120),
                SqlParam::Int(2),
                SqlParam::Int(0),
                SqlParam::Int(2),
                SqlParam::Int(5),
            ]
        );
    }

    #[test]
    fn json_extract_and_bool_filter_sqlite_and_pg() {
        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("metadata".to_string(), true);

        let mut item_nulls = HashMap::new();
        item_nulls.insert("id".to_string(), false);
        item_nulls.insert("parent_id".to_string(), true);
        item_nulls.insert("checksum".to_string(), false);
        item_nulls.insert("amount".to_string(), true);
        item_nulls.insert("notes".to_string(), true);
        item_nulls.insert("meta".to_string(), true);
        let schema = TableSchema {
            table: "items".to_string(),
            nullable_by_col: item_nulls,
            default_columns: vec!["id".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };
        let parent_join = JoinSpec {
            fk_name: "parent".to_string(),
            parent_join_key: None,
            fk_col: "parent_id".to_string(),
            target_table: "parents".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: parent_nulls,
            extra_on: None,
        };

        let ktt_joined = ScalarExpr::JsonExtract {
            col_ref: ColRef::joined("parent", "metadata"),
            path: vec!["original_hash".to_string()],
            as_text: true,
        };
        let kt_nested = ScalarExpr::JsonExtract {
            col_ref: ColRef::base("meta"),
            path: vec!["nested".to_string(), "0".to_string(), "id".to_string()],
            as_text: false,
        };
        let ktt_nested = ScalarExpr::JsonExtract {
            col_ref: ColRef::base("meta"),
            path: vec!["nested".to_string(), "key".to_string()],
            as_text: true,
        };
        let q_or = ScalarExpr::CoverageExt(Box::new(
            crate::coverage_ext::CoverageExtExpr::BoolFilter(Box::new(FilterNode::Or(
                Box::new(FilterNode::Atom {
                    col_ref: ColRef::base("amount"),
                    lookup: Lookup::IsNull(false),
                }),
                Box::new(FilterNode::Atom {
                    col_ref: ColRef::base("notes"),
                    lookup: Lookup::Gt(SqlParam::Str(String::new())),
                }),
            ))),
        ));
        let q_neg = ScalarExpr::CoverageExt(Box::new(
            crate::coverage_ext::CoverageExtExpr::BoolFilter(Box::new(FilterNode::Not(Box::new(
                FilterNode::Atom {
                    col_ref: ColRef::base("amount"),
                    lookup: Lookup::Exact(SqlParam::Int(10)),
                },
            )))),
        ));

        let items = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Expr {
                alias: "orig".to_string(),
                expr: ktt_joined.clone(),
            },
            SelectItem::Expr {
                alias: "nested_val".to_string(),
                expr: kt_nested,
            },
            SelectItem::Expr {
                alias: "nested_txt".to_string(),
                expr: ktt_nested,
            },
            SelectItem::Expr {
                alias: "has_data".to_string(),
                expr: q_or,
            },
            SelectItem::Expr {
                alias: "not_ten".to_string(),
                expr: q_neg,
            },
        ];
        let flt = FilterNode::ExprCmp {
            lhs: ktt_joined,
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Col(ColRef::base("checksum"))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        };

        let pg = compile_select(
            &schema,
            std::slice::from_ref(&parent_join),
            Dialect::Postgres,
            &items,
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("(\"j1\".\"metadata\" ->> %s) AS \"orig\""));
        assert!(pg
            .sql
            .contains("(\"items\".\"meta\" #> ARRAY[%s, %s, %s]::text[]) AS \"nested_val\""));
        assert!(pg
            .sql
            .contains("(\"items\".\"meta\" #>> ARRAY[%s, %s]::text[]) AS \"nested_txt\""));
        assert!(pg
            .sql
            .contains("((\"items\".\"amount\" IS NOT NULL OR \"items\".\"notes\" > %s)) AS \"has_data\""));
        assert!(pg
            .sql
            .contains("(NOT ((\"items\".\"amount\" = %s AND \"items\".\"amount\" IS NOT NULL))) AS \"not_ten\""));
        assert!(pg
            .sql
            .contains("WHERE (\"j1\".\"metadata\" ->> %s) = \"items\".\"checksum\""));
        assert_eq!(
            pg.params,
            vec![
                SqlParam::Str("original_hash".to_string()),
                SqlParam::Str("nested".to_string()),
                SqlParam::Str("0".to_string()),
                SqlParam::Str("id".to_string()),
                SqlParam::Str("nested".to_string()),
                SqlParam::Str("key".to_string()),
                SqlParam::Str(String::new()),
                SqlParam::Int(10),
                SqlParam::Str("original_hash".to_string()),
            ]
        );

        let sq = compile_select(
            &schema,
            std::slice::from_ref(&parent_join),
            Dialect::Sqlite,
            &items,
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq
            .sql
            .contains("JSON_TYPE(\"j1\".\"metadata\", %s) IN ('false','null','true')"));
        assert_eq!(sq.params[0], SqlParam::Str("$.\"original_hash\"".to_string()));
        assert_eq!(sq.params[3], SqlParam::Str("$.\"nested\"[0].\"id\"".to_string()));
        assert_eq!(sq.params[6], SqlParam::Str("$.\"nested\".\"key\"".to_string()));
    }

    #[test]
    fn distinct_on_alias_count_and_case_with_agg_cond() {
        let schema = sample_schema();
        let s2_expr = ScalarExpr::BinOp {
            op: ArithOp::Add,
            left: Box::new(ScalarExpr::Col(ColRef::base("score"))),
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(1))),
        };
        let pg_alias_cnt = compile_count_with_distinct_targets(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "s2".to_string(),
                    expr: s2_expr.clone(),
                },
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Expr(s2_expr.clone()),
                descending: false,
                nulls_first: None,
            }],
            false,
            true,
            &[DistinctOnTarget::Alias("s2".to_string())],
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            pg_alias_cnt.sql,
            "SELECT COUNT(*) FROM (SELECT DISTINCT ON (\"s2\") (\"items\".\"score\" + %s) AS \"s2\" FROM \"items\" ORDER BY 1 ASC) subquery"
        );
        assert_eq!(pg_alias_cnt.params, vec![SqlParam::Int(1)]);

        let max_agg = AggSpec {
            alias: "mx".to_string(),
            func: AggFunc::Max(ScalarExpr::Col(ColRef::base("score"))),
            default_val: None,
            filter: None,
        };
        let cond = FilterNode::And(
            Box::new(FilterNode::AggCmp {
                agg: max_agg.clone(),
                op: ExprCmpOp::Gt,
                rhs: Some(SqlParam::Int(50)),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("tag"),
                lookup: Lookup::Exact(SqlParam::Str("x".to_string())),
            }),
        );
        assert!(cond.contains_agg());
        let mut ungrouped = Vec::new();
        cond.collect_ungrouped_col_refs(&mut ungrouped);
        assert_eq!(ungrouped, vec![ColRef::base("tag")]);

        let case_expr = ScalarExpr::Case {
            branches: vec![(cond, ScalarExpr::Agg(Box::new(max_agg)))],
            default: Box::new(ScalarExpr::Col(ColRef::base("score"))),
        };
        assert!(case_expr.contains_agg());
        let compiled = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "v".to_string(),
                    expr: case_expr,
                },
            ],
            &FilterNode::AlwaysTrue,
            &[
                GroupByTerm::Col(ColRef::base("id")),
                GroupByTerm::Col(ColRef::base("tag")),
                GroupByTerm::Col(ColRef::base("score")),
            ],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(compiled.sql.contains(
            "CASE WHEN (MAX(\"items\".\"score\") > %s AND \"items\".\"tag\" = %s) THEN MAX(\"items\".\"score\") ELSE \"items\".\"score\" END AS \"v\""
        ));
    }

    #[test]
    fn outer_expr_scoping_distinct_extra_order_and_nulls_order() {
        let schema = sample_schema();
        let child_schema = TableSchema {
            table: "children".to_string(),
            nullable_by_col: HashMap::from([
                ("id".to_string(), false),
                ("item_id".to_string(), false),
                ("updated_at".to_string(), false),
            ]),
            default_columns: vec![
                "id".to_string(),
                "item_id".to_string(),
                "updated_at".to_string(),
            ],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        // 1. OuterExpr referencing a correlated Subquery annotation keeps outer scope & unique aliases.
        let ann_ts_subq = SubqueryPlan {
            schema: child_schema.clone(),
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("updated_at"))],
            filter: FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::base("item_id")),
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::OuterCol {
                    col_ref: ColRef::base("id"),
                    depth: 1,
                }),
                guard_lhs_null: false,
                guard_rhs_null: false,
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![OrderTerm {
                target: OrderTarget::Col(ColRef::base("updated_at")),
                descending: true,
                nulls_first: None,
            }],
            reversed: false,
            distinct: false,
            slice: SliceSpec {
                start: 0,
                stop: Some(1),
            },
            force_empty: false,
        };
        let ann_ts_expr = ScalarExpr::Subquery(Box::new(ann_ts_subq));
        let changed_exists = SubqueryPlan {
            schema: child_schema,
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::And(
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("item_id")),
                    op: ExprCmpOp::Eq,
                    rhs: Some(ScalarExpr::OuterCol {
                        col_ref: ColRef::base("id"),
                        depth: 1,
                    }),
                    guard_lhs_null: false,
                    guard_rhs_null: false,
                }),
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("updated_at")),
                    op: ExprCmpOp::Gt,
                    rhs: Some(ScalarExpr::OuterExpr {
                        expr: Box::new(ann_ts_expr),
                        depth: 1,
                    }),
                    guard_lhs_null: false,
                    guard_rhs_null: false,
                }),
            ),
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let outer_sel = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "has_changed".to_string(),
                    expr: ScalarExpr::Exists(Box::new(changed_exists)),
                },
            ],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(outer_sel.sql.contains("\"u0\".\"item_id\" = \"items\".\"id\""));
        assert!(outer_sel.sql.contains("\"u1\".\"item_id\" = \"items\".\"id\""));
        assert!(!outer_sel.sql.contains("\"u1\".\"item_id\" = \"u0\".\"id\""));

        // 2. SELECT DISTINCT appends unselected ORDER BY columns/expressions and uses ordinals for exprs.
        let case_ord = ScalarExpr::Case {
            branches: vec![(
                FilterNode::Atom {
                    col_ref: ColRef::base("tag"),
                    lookup: Lookup::Exact(SqlParam::Str("hi".to_string())),
                },
                ScalarExpr::Lit(SqlParam::Int(0)),
            )],
            default: Box::new(ScalarExpr::Lit(SqlParam::Int(1))),
        };
        let dist_sel = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[
                OrderTerm {
                    target: OrderTarget::Expr(case_ord.clone()),
                    descending: false,
                    nulls_first: Some(false),
                },
                OrderTerm {
                    target: OrderTarget::Col(ColRef::base("score")),
                    descending: true,
                    nulls_first: Some(true),
                },
            ],
            false,
            true,
            SliceSpec {
                start: 0,
                stop: Some(5),
            },
            false,
        );
        assert_eq!(
            dist_sel.sql,
            "SELECT DISTINCT \"items\".\"tag\", CASE WHEN \"items\".\"tag\" = %s THEN %s ELSE %s END AS \"__co1\", \"items\".\"score\" FROM \"items\" ORDER BY 2 ASC NULLS LAST, \"items\".\"score\" DESC NULLS FIRST LIMIT 5"
        );
        assert_eq!(dist_sel.params.len(), 3);

        // Reversed flips DESC/ASC and NULLS FIRST/NULLS LAST.
        let dist_rev = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Col(ColRef::base("score")),
                descending: true,
                nulls_first: Some(true),
            }],
            true,
            true,
            SliceSpec::default(),
            false,
        );
        assert!(dist_rev.sql.ends_with("ORDER BY \"items\".\"score\" ASC NULLS LAST"));

        // 3. Sliced DISTINCT count gives unique subquery aliases and sliced DISTINCT exists keeps SELECT DISTINCT.
        let count_page = |slice| {
            compile_count(
                &schema,
                &[],
                Dialect::Postgres,
                &[SelectItem::Col(ColRef::base("tag"))],
                &FilterNode::AlwaysTrue,
                &[],
                &FilterNode::AlwaysTrue,
                &[OrderTerm {
                    target: OrderTarget::Expr(case_ord.clone()),
                    descending: false,
                    nulls_first: None,
                }],
                false,
                true,
                slice,
                false,
            )
        };
        let dist_cnt = count_page(SliceSpec {
            start: 0,
            stop: Some(3),
        });
        let total = count_page(SliceSpec::default());
        assert_eq!(
            total.sql,
            dist_cnt.sql.replace(" ORDER BY 2 ASC LIMIT 3", "")
        );
        assert_eq!(total.params, dist_cnt.params);
        assert_eq!(
            dist_cnt.sql,
            "SELECT COUNT(*) FROM (SELECT DISTINCT \"items\".\"tag\" AS \"__c0\", CASE WHEN \"items\".\"tag\" = %s THEN %s ELSE %s END AS \"__co1\" FROM \"items\" ORDER BY 2 ASC LIMIT 3) subquery"
        );

        let dist_ex = compile_exists_with_distinct_targets(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("tag"))],
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Col(ColRef::base("score")),
                descending: false,
                nulls_first: None,
            }],
            false,
            true,
            &[],
            SliceSpec {
                start: 2,
                stop: Some(4),
            },
            false,
            None,
        );
        assert_eq!(
            dist_ex.sql,
            "SELECT DISTINCT \"items\".\"tag\", \"items\".\"score\", 1 AS \"a\" FROM \"items\" LIMIT 1 OFFSET 2"
        );
    }

    #[test]
    fn json_object_sqlite_and_postgres() {
        let mut nullable = HashMap::new();
        nullable.insert("id".to_string(), false);
        nullable.insert("name".to_string(), false);
        nullable.insert("amount".to_string(), true);
        let schema = TableSchema {
            table: "items".to_string(),
            nullable_by_col: nullable,
            default_columns: vec!["id".to_string(), "name".to_string(), "amount".to_string()],
            default_ordering: Vec::new(),
            pk_column: "id".to_string(),
        };

        let empty_obj = ScalarExpr::JsonObject(Vec::new());
        assert!(!scalar_expr_can_be_null(&schema, &[], &empty_obj));
        assert!(!empty_obj.contains_agg());
        assert_eq!(empty_obj.subquery_depth(), 0);

        let nested_obj = ScalarExpr::JsonObject(vec![
            ("a".to_string(), ScalarExpr::Col(ColRef::base("name"))),
            (
                "b".to_string(),
                ScalarExpr::ExtFunc(Box::new(crate::windows::ExtFuncExpr::Cast {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("amount"))),
                    sqlite_type: "text".to_string(),
                    pg_type: "text".to_string(),
                })),
            ),
            ("c".to_string(), ScalarExpr::Lit(SqlParam::Str("hi".to_string()))),
            ("d".to_string(), ScalarExpr::Lit(SqlParam::Null)),
            (
                "nested".to_string(),
                ScalarExpr::JsonObject(vec![("k".to_string(), ScalarExpr::Lit(SqlParam::Int(7)))]),
            ),
        ]);
        let mut ungrouped = Vec::new();
        nested_obj.collect_ungrouped_col_refs(&mut ungrouped);
        assert_eq!(ungrouped, vec![ColRef::base("name"), ColRef::base("amount")]);

        let items = vec![
            SelectItem::Expr {
                alias: "empty".to_string(),
                expr: empty_obj,
            },
            SelectItem::Expr {
                alias: "obj".to_string(),
                expr: nested_obj,
            },
        ];

        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sq.sql,
            "SELECT JSON_OBJECT() AS \"empty\", JSON_OBJECT(%s, \"items\".\"name\", %s, CAST(\"items\".\"amount\" AS text), %s, %s, %s, NULL, %s, JSON_OBJECT(%s, %s)) AS \"obj\" FROM \"items\""
        );
        assert_eq!(
            sq.params,
            vec![
                SqlParam::Str("a".to_string()),
                SqlParam::Str("b".to_string()),
                SqlParam::Str("c".to_string()),
                SqlParam::Str("hi".to_string()),
                SqlParam::Str("d".to_string()),
                SqlParam::Str("nested".to_string()),
                SqlParam::Str("k".to_string()),
                SqlParam::Int(7),
            ]
        );

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            pg.sql,
            "SELECT JSONB_BUILD_OBJECT() AS \"empty\", JSONB_BUILD_OBJECT((%s)::text, \"items\".\"name\", (%s)::text, (\"items\".\"amount\")::text, (%s)::text, (%s)::text, (%s)::text, NULL, (%s)::text, JSONB_BUILD_OBJECT((%s)::text, (%s)::bigint)) AS \"obj\" FROM \"items\""
        );
        assert_eq!(pg.params, sq.params);
    }

    #[test]
    fn split_mv_joins_compile_distinct_aliases_and_independent_join_kinds() {
        let mut null_map = HashMap::new();
        null_map.insert("id".to_string(), false);
        null_map.insert("name".to_string(), false);
        let schema = TableSchema {
            table: "owners".to_string(),
            nullable_by_col: null_map,
            default_columns: vec!["id".to_string(), "name".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        let j1 = JoinSpec {
            fk_name: "items#1".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "items".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "owner_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        let j2 = JoinSpec {
            fk_name: "items".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "items".to_string(),
            target_alias: "j2".to_string(),
            target_pk_col: "owner_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        let joins = vec![j1, j2];
        let flt_both_strict = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items#1", "title"),
                lookup: Lookup::Exact(SqlParam::Str("a".to_string())),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items", "score"),
                lookup: Lookup::Exact(SqlParam::Int(10)),
            }),
        );
        let items = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Col(ColRef::base("name")),
        ];
        let sel = compile_select(
            &schema,
            &joins,
            Dialect::Postgres,
            &items,
            &flt_both_strict,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sel.sql,
            "SELECT \"owners\".\"id\", \"owners\".\"name\" FROM \"owners\" INNER JOIN \"items\" AS \"j1\" ON (\"owners\".\"id\" = \"j1\".\"owner_id\") INNER JOIN \"items\" AS \"j2\" ON (\"owners\".\"id\" = \"j2\".\"owner_id\") WHERE (\"j1\".\"title\" = %s AND \"j2\".\"score\" = %s)"
        );

        let flt_mixed_null = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items#1", "title"),
                lookup: Lookup::Exact(SqlParam::Str("a".to_string())),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items", "score"),
                lookup: Lookup::IsNull(true),
            }),
        );
        let sel_mixed = compile_select(
            &schema,
            &joins,
            Dialect::Postgres,
            &items,
            &flt_mixed_null,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sel_mixed.sql.contains("INNER JOIN \"items\" AS \"j1\""));
        assert!(sel_mixed.sql.contains("LEFT OUTER JOIN \"items\" AS \"j2\""));
        assert!(sel_mixed.sql.ends_with("WHERE (\"j1\".\"title\" = %s AND \"j2\".\"score\" IS NULL)"));

        let cnt = compile_count(
            &schema,
            &joins,
            Dialect::Postgres,
            &items,
            &flt_both_strict,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            true,
            SliceSpec::default(),
            false,
        );
        assert!(cnt.sql.contains("INNER JOIN \"items\" AS \"j1\""));
        assert!(cnt.sql.contains("INNER JOIN \"items\" AS \"j2\""));
    }

    #[test]
    fn postgres_select_for_update_of_self_on_projected_values_with_left_join() {
        let mut null_map = HashMap::new();
        null_map.insert("id".to_string(), false);
        null_map.insert("author_id".to_string(), true);
        let schema = TableSchema {
            table: "books".to_string(),
            nullable_by_col: null_map,
            default_columns: vec!["id".to_string(), "author_id".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };
        let joins = vec![author_join(true)];
        let items = vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Col(ColRef::joined("author", "name")),
        ];
        let fu = SelectForUpdateSpec {
            nowait: false,
            skip_locked: true,
            no_key: true,
            of_join_keys: vec![None],
        };
        let pg = compile_select_with_options(
            &schema,
            &joins,
            Dialect::Postgres,
            &items,
            &FilterNode::AlwaysTrue,
            &[],
            &FilterNode::AlwaysTrue,
            &[OrderTerm {
                target: OrderTarget::Col(ColRef::base("id")),
                descending: false,
                nulls_first: None,
            }],
            false,
            false,
            &[],
            SliceSpec::default(),
            false,
            Some(&fu),
        );
        assert_eq!(
            pg.sql,
            "SELECT \"books\".\"id\", \"j1\".\"name\" FROM \"books\" LEFT OUTER JOIN \"authors\" AS \"j1\" ON (\"books\".\"author_id\" = \"j1\".\"id\") ORDER BY \"books\".\"id\" ASC FOR NO KEY UPDATE OF \"books\" SKIP LOCKED"
        );
    }

    #[test]
    fn quote_identifier_preserves_prequoted_and_escapes_embedded_quotes() {
        let quote = |s: &str| {
            let mut out = String::new();
            quote_identifier(&mut out, s);
            out
        };
        assert_eq!(quote("items"), "\"items\"");
        assert_eq!(quote("\"foo\""), "\"foo\"");
        assert_eq!(quote("\"quoted_id\""), "\"quoted_id\"");
        assert_eq!(quote("\"myschema\".\"mytable\""), "\"myschema\".\"mytable\"");
        assert_eq!(quote("\"my\"\"tbl\""), "\"my\"\"tbl\"");
        assert_eq!(quote("my\"tbl"), "\"my\"\"tbl\"");
        assert_eq!(quote("\"foo\"bar"), "\"\"\"foo\"\"bar\"");
        assert_eq!(quote("foo\"bar\""), "\"foo\"\"bar\"\"\"");
        assert_eq!(quote("\"\""), "\"\"\"\"\"\"");
        assert_eq!(quote("\""), "\"\"\"\"");
        assert_eq!(
            quote("\"a\"; DROP TABLE x; --\""),
            "\"\"\"a\"\"; DROP TABLE x; --\"\"\""
        );

        let ins_col = compile_insert_sql("schema_foo", &[], 1, Some("\"quoted_id\""), false);
        assert_eq!(
            ins_col,
            "INSERT INTO \"schema_foo\" DEFAULT VALUES RETURNING \"schema_foo\".\"quoted_id\""
        );
        let ins_tbl = compile_insert_sql("\"foo\"", &[], 1, Some("id"), false);
        assert_eq!(
            ins_tbl,
            "INSERT INTO \"foo\" DEFAULT VALUES RETURNING \"foo\".\"id\""
        );
    }
}
