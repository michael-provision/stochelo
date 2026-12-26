use crate::compiler::{
    render_agg_expr_ctx, render_scalar_expr_ctx, scalar_expr_can_be_null, OuterCtx,
};
use crate::ir::{
    AggFunc, AggSpec, Dialect, FilterNode, JoinKind, JoinSpec, OrderTarget, ScalarExpr, SelectItem,
    SqlParam, SubqueryPlan, TableSchema,
};

#[derive(Debug, Clone, PartialEq)]
pub enum WindowFunc {
    RowNumber,
    Rank,
    DenseRank,
    Lag {
        expr: Box<ScalarExpr>,
        offset: i64,
        default: Option<Box<ScalarExpr>>,
    },
    Lead {
        expr: Box<ScalarExpr>,
        offset: i64,
        default: Option<Box<ScalarExpr>>,
    },
    FirstValue(Box<ScalarExpr>),
    LastValue(Box<ScalarExpr>),
    Agg(AggSpec),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WindowFrameKind {
    Rows,
    Range,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WindowFrameExclusion {
    CurrentRow,
    Group,
    Ties,
    NoOthers,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowFrameSpec {
    pub kind: WindowFrameKind,
    pub start: Option<i64>,
    pub end: Option<i64>,
    pub exclusion: Option<WindowFrameExclusion>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct WindowOrderTerm {
    pub expr: ScalarExpr,
    pub descending: bool,
    pub nulls_first: Option<bool>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct WindowSpec {
    pub func: WindowFunc,
    pub partition_by: Vec<ScalarExpr>,
    pub order_by: Vec<WindowOrderTerm>,
    pub frame: Option<WindowFrameSpec>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum ExtFuncExpr {
    Cast {
        expr: Box<ScalarExpr>,
        sqlite_type: String,
        pg_type: String,
    },
    Greatest(Vec<ScalarExpr>),
    Least(Vec<ScalarExpr>),
    Abs(Box<ScalarExpr>),
    Trim(Box<ScalarExpr>),
    LTrim(Box<ScalarExpr>),
    RTrim(Box<ScalarExpr>),
    Left {
        expr: Box<ScalarExpr>,
        length: Box<ScalarExpr>,
    },
    Right {
        expr: Box<ScalarExpr>,
        length: Box<ScalarExpr>,
    },
    Substr {
        expr: Box<ScalarExpr>,
        pos: Box<ScalarExpr>,
        length: Option<Box<ScalarExpr>>,
    },
    Replace {
        expr: Box<ScalarExpr>,
        text: Box<ScalarExpr>,
        replacement: Box<ScalarExpr>,
    },
}

impl WindowSpec {
    pub fn subquery_depth(&self) -> usize {
        let fn_depth = match &self.func {
            WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => 0,
            WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
                expr.subquery_depth()
                    .max(default.as_ref().map_or(0, |d| d.subquery_depth()))
            }
            WindowFunc::FirstValue(e) | WindowFunc::LastValue(e) => e.subquery_depth(),
            WindowFunc::Agg(agg) => agg.subquery_depth(),
        };
        fn_depth
            .max(
                self.partition_by
                    .iter()
                    .map(ScalarExpr::subquery_depth)
                    .max()
                    .unwrap_or(0),
            )
            .max(
                self.order_by
                    .iter()
                    .map(|t| t.expr.subquery_depth())
                    .max()
                    .unwrap_or(0),
            )
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn feature_flags(&self) -> (bool, bool, bool) {
        let has_excl = self.frame.as_ref().is_some_and(|f| f.exclusion.is_some());
        let has_bounded_range = self.frame.as_ref().is_some_and(|f| {
            matches!(f.kind, WindowFrameKind::Range)
                && (f.start.is_some_and(|s| s < 0) || f.end.is_some_and(|e| e > 0))
        });
        (true, has_excl, has_bounded_range)
    }

    pub fn contains_json_object(&self) -> bool {
        let in_fn = match &self.func {
            WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => false,
            WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
                expr.contains_json_object()
                    || default.as_ref().is_some_and(|d| d.contains_json_object())
            }
            WindowFunc::FirstValue(e) | WindowFunc::LastValue(e) => e.contains_json_object(),
            WindowFunc::Agg(agg) => agg.contains_json_object(),
        };
        in_fn
            || self.partition_by.iter().any(ScalarExpr::contains_json_object)
            || self.order_by.iter().any(|t| t.expr.contains_json_object())
    }
}

impl ExtFuncExpr {
    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::Cast { expr, .. }
            | Self::Abs(expr)
            | Self::Trim(expr)
            | Self::LTrim(expr)
            | Self::RTrim(expr) => expr.subquery_depth(),
            Self::Greatest(args) | Self::Least(args) => {
                args.iter().map(ScalarExpr::subquery_depth).max().unwrap_or(0)
            }
            Self::Left { expr, length } | Self::Right { expr, length } => {
                expr.subquery_depth().max(length.subquery_depth())
            }
            Self::Substr { expr, pos, length } => expr
                .subquery_depth()
                .max(pos.subquery_depth())
                .max(length.as_ref().map_or(0, |l| l.subquery_depth())),
            Self::Replace {
                expr,
                text,
                replacement,
            } => expr
                .subquery_depth()
                .max(text.subquery_depth())
                .max(replacement.subquery_depth()),
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::Cast { expr, .. }
            | Self::Abs(expr)
            | Self::Trim(expr)
            | Self::LTrim(expr)
            | Self::RTrim(expr) => expr.contains_agg(),
            Self::Greatest(args) | Self::Least(args) => args.iter().any(ScalarExpr::contains_agg),
            Self::Left { expr, length } | Self::Right { expr, length } => {
                expr.contains_agg() || length.contains_agg()
            }
            Self::Substr { expr, pos, length } => {
                expr.contains_agg()
                    || pos.contains_agg()
                    || length.as_ref().is_some_and(|l| l.contains_agg())
            }
            Self::Replace {
                expr,
                text,
                replacement,
            } => expr.contains_agg() || text.contains_agg() || replacement.contains_agg(),
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut impl crate::ir::GroupingColumns) {
        match self {
            Self::Cast { expr, .. }
            | Self::Abs(expr)
            | Self::Trim(expr)
            | Self::LTrim(expr)
            | Self::RTrim(expr) => expr.collect_ungrouped_col_refs(out),
            Self::Greatest(args) | Self::Least(args) => {
                for a in args {
                    a.collect_ungrouped_col_refs(out);
                }
            }
            Self::Left { expr, length } | Self::Right { expr, length } => {
                expr.collect_ungrouped_col_refs(out);
                length.collect_ungrouped_col_refs(out);
            }
            Self::Substr { expr, pos, length } => {
                expr.collect_ungrouped_col_refs(out);
                pos.collect_ungrouped_col_refs(out);
                if let Some(l) = length {
                    l.collect_ungrouped_col_refs(out);
                }
            }
            Self::Replace {
                expr,
                text,
                replacement,
            } => {
                expr.collect_ungrouped_col_refs(out);
                text.collect_ungrouped_col_refs(out);
                replacement.collect_ungrouped_col_refs(out);
            }
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::Cast { expr, .. }
            | Self::Abs(expr)
            | Self::Trim(expr)
            | Self::LTrim(expr)
            | Self::RTrim(expr) => expr.contains_json_object(),
            Self::Greatest(args) | Self::Least(args) => {
                args.iter().any(ScalarExpr::contains_json_object)
            }
            Self::Left { expr, length } | Self::Right { expr, length } => {
                expr.contains_json_object() || length.contains_json_object()
            }
            Self::Substr { expr, pos, length } => {
                expr.contains_json_object()
                    || pos.contains_json_object()
                    || length.as_ref().is_some_and(|l| l.contains_json_object())
            }
            Self::Replace {
                expr,
                text,
                replacement,
            } => {
                expr.contains_json_object()
                    || text.contains_json_object()
                    || replacement.contains_json_object()
            }
        }
    }
}

fn merge_flags(a: (bool, bool, bool), b: (bool, bool, bool)) -> (bool, bool, bool) {
    (a.0 || b.0, a.1 || b.1, a.2 || b.2)
}

pub fn scalar_window_flags(expr: &ScalarExpr) -> (bool, bool, bool) {
    match expr {
        ScalarExpr::Window(w) => w.feature_flags(),
        ScalarExpr::ExtFunc(f) => match f.as_ref() {
            ExtFuncExpr::Cast { expr, .. }
            | ExtFuncExpr::Abs(expr)
            | ExtFuncExpr::Trim(expr)
            | ExtFuncExpr::LTrim(expr)
            | ExtFuncExpr::RTrim(expr) => scalar_window_flags(expr),
            ExtFuncExpr::Greatest(args) | ExtFuncExpr::Least(args) => args
                .iter()
                .fold((false, false, false), |acc, e| merge_flags(acc, scalar_window_flags(e))),
            ExtFuncExpr::Left { expr, length } | ExtFuncExpr::Right { expr, length } => {
                merge_flags(scalar_window_flags(expr), scalar_window_flags(length))
            }
            ExtFuncExpr::Substr { expr, pos, length } => {
                let acc = merge_flags(scalar_window_flags(expr), scalar_window_flags(pos));
                match length {
                    Some(l) => merge_flags(acc, scalar_window_flags(l)),
                    None => acc,
                }
            }
            ExtFuncExpr::Replace {
                expr,
                text,
                replacement,
            } => merge_flags(
                merge_flags(scalar_window_flags(expr), scalar_window_flags(text)),
                scalar_window_flags(replacement),
            ),
        },
        ScalarExpr::BinOp { left, right, .. } => {
            merge_flags(scalar_window_flags(left), scalar_window_flags(right))
        }
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => args
            .iter()
            .fold((false, false, false), |acc, e| merge_flags(acc, scalar_window_flags(e))),
        ScalarExpr::UnaryFunc { arg, .. } | ScalarExpr::CastNumeric(arg) => scalar_window_flags(arg),
        ScalarExpr::NullIf { a, b } => merge_flags(scalar_window_flags(a), scalar_window_flags(b)),
        ScalarExpr::Case { branches, default } => {
            let mut acc = scalar_window_flags(default);
            for (cond, res) in branches {
                acc = merge_flags(acc, filter_window_flags(cond));
                acc = merge_flags(acc, scalar_window_flags(res));
            }
            acc
        }
        ScalarExpr::Subquery(subq) | ScalarExpr::Exists(subq) => subquery_window_flags(subq),
        ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
            crate::coverage_ext::CoverageExtExpr::DateExtract { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::TruncDate { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::TruncTime { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::DateTrunc { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::Reverse(expr)
            | crate::coverage_ext::CoverageExtExpr::Chr(expr)
            | crate::coverage_ext::CoverageExtExpr::PgTypeCast { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::ArrayLen(expr)
            | crate::coverage_ext::CoverageExtExpr::Collate { expr, .. } => {
                scalar_window_flags(expr)
            }
            crate::coverage_ext::CoverageExtExpr::Now
            | crate::coverage_ext::CoverageExtExpr::Uuid4 { .. } => (false, false, false),
            crate::coverage_ext::CoverageExtExpr::Uuid7(shift) => shift
                .as_deref()
                .map_or((false, false, false), scalar_window_flags),
            crate::coverage_ext::CoverageExtExpr::Repeat { expr, number } => {
                merge_flags(scalar_window_flags(expr), scalar_window_flags(number))
            }
            crate::coverage_ext::CoverageExtExpr::StrIndex { expr, substr } => {
                merge_flags(scalar_window_flags(expr), scalar_window_flags(substr))
            }
            crate::coverage_ext::CoverageExtExpr::Mod { left, right, .. }
            | crate::coverage_ext::CoverageExtExpr::Power { left, right }
            | crate::coverage_ext::CoverageExtExpr::DurationArith { left, right, .. }
            | crate::coverage_ext::CoverageExtExpr::TemporalSub { left, right, .. } => {
                merge_flags(scalar_window_flags(left), scalar_window_flags(right))
            }
            crate::coverage_ext::CoverageExtExpr::BoolFilter(node) => filter_window_flags(node),
            crate::coverage_ext::CoverageExtExpr::MathFunc { args, .. }
            | crate::coverage_ext::CoverageExtExpr::TextFunc { args, .. }
            | crate::coverage_ext::CoverageExtExpr::GenericFunc { args, .. } => args
                .iter()
                .fold((false, false, false), |acc, a| {
                    merge_flags(acc, scalar_window_flags(a))
                }),
            crate::coverage_ext::CoverageExtExpr::PgSearchVector {
                items,
                config,
                weight,
            } => {
                let mut acc = (false, false, false);
                for (e, _) in items {
                    acc = merge_flags(acc, scalar_window_flags(e));
                }
                if let Some(c) = config {
                    acc = merge_flags(acc, scalar_window_flags(c));
                }
                if let Some(w) = weight {
                    acc = merge_flags(acc, scalar_window_flags(w));
                }
                acc
            }
            crate::coverage_ext::CoverageExtExpr::PgSearchVectorConcat { left, right }
            | crate::coverage_ext::CoverageExtExpr::PgSearchQueryCombine { left, right, .. }
            | crate::coverage_ext::CoverageExtExpr::PgTrigram { left, right, .. } => {
                merge_flags(scalar_window_flags(left), scalar_window_flags(right))
            }
            crate::coverage_ext::CoverageExtExpr::PgSearchQuery { value, config, .. } => {
                let mut acc = scalar_window_flags(value);
                if let Some(c) = config {
                    acc = merge_flags(acc, scalar_window_flags(c));
                }
                acc
            }
            crate::coverage_ext::CoverageExtExpr::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => {
                let mut acc = merge_flags(scalar_window_flags(vector), scalar_window_flags(query));
                if let Some(n) = normalization {
                    acc = merge_flags(acc, scalar_window_flags(n));
                }
                acc
            }
            crate::coverage_ext::CoverageExtExpr::PgHStoreKey { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::PgRangeFunc { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::PgHStoreFunc { expr, .. }
            | crate::coverage_ext::CoverageExtExpr::PgCastExpr { expr, .. } => {
                scalar_window_flags(expr)
            }
        },
        ScalarExpr::Agg(agg) => agg_window_flags(agg),
        ScalarExpr::Neg(inner) | ScalarExpr::Unaliased(inner) => scalar_window_flags(inner),
        ScalarExpr::OuterExpr { expr, .. } => scalar_window_flags(expr),
        ScalarExpr::JsonObject(pairs) => pairs.iter().fold((false, false, false), |acc, (_, v)| {
            merge_flags(acc, scalar_window_flags(v))
        }),
        ScalarExpr::Col(_)
        | ScalarExpr::OuterCol { .. }
        | ScalarExpr::Lit(_)
        | ScalarExpr::JsonExtract { .. } => (false, false, false),
    }
}

pub fn agg_window_flags(agg: &AggSpec) -> (bool, bool, bool) {
    let mut acc = match &agg.func {
        AggFunc::CountStar => (false, false, false),
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => scalar_window_flags(expr),
        AggFunc::BoolAnd(expr)
        | AggFunc::BoolOr(expr)
        | AggFunc::BitAnd(expr)
        | AggFunc::BitOr(expr)
        | AggFunc::BitXor(expr) => scalar_window_flags(expr),
        AggFunc::StringAgg {
            expr,
            delimiter,
            order_by,
            ..
        } => {
            let mut f = merge_flags(scalar_window_flags(expr), scalar_window_flags(delimiter));
            for term in order_by {
                if let OrderTarget::Expr(e) = &term.target {
                    f = merge_flags(f, scalar_window_flags(e));
                }
            }
            f
        }
        AggFunc::ArrayAgg { expr, order_by, .. } | AggFunc::JSONBAgg { expr, order_by, .. } => {
            let mut f = scalar_window_flags(expr);
            for term in order_by {
                if let OrderTarget::Expr(e) = &term.target {
                    f = merge_flags(f, scalar_window_flags(e));
                }
            }
            f
        }
    };
    if let Some(f) = &agg.filter {
        acc = merge_flags(acc, filter_window_flags(f));
    }
    acc
}

pub fn filter_window_flags(node: &FilterNode) -> (bool, bool, bool) {
    match node {
        FilterNode::ExprCmp { lhs, rhs, .. } => {
            let mut acc = scalar_window_flags(lhs);
            if let Some(r) = rhs {
                acc = merge_flags(acc, scalar_window_flags(r));
            }
            acc
        }
        FilterNode::AggCmp { agg, .. } => agg_window_flags(agg),
        FilterNode::Exists(subq) | FilterNode::InSubquery { subq, .. } => {
            subquery_window_flags(subq)
        }
        FilterNode::CombinatorSubquery { subplan, .. } => {
            let mut acc = (false, false, false);
            subplan.visit_subqueries(&mut |subq| {
                acc = merge_flags(acc, subquery_window_flags(subq));
            });
            acc
        }
        FilterNode::ExprInSubquery { lhs, subq, .. } => {
            merge_flags(scalar_window_flags(lhs), subquery_window_flags(subq))
        }
        FilterNode::Xor(nodes) => nodes
            .iter()
            .map(filter_window_flags)
            .fold((false, false, false), merge_flags),
        FilterNode::And(l, r) | FilterNode::Or(l, r) => {
            merge_flags(filter_window_flags(l), filter_window_flags(r))
        }
        FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
            filter_window_flags(inner)
        }
        FilterNode::CoverageExt(ext) => match ext.as_ref() {
            crate::coverage_ext::CoverageExtFilter::ExprInList { lhs, .. }
            | crate::coverage_ext::CoverageExtFilter::ExprRange { lhs, .. }
            | crate::coverage_ext::CoverageExtFilter::ExprTextLookup { lhs, .. } => {
                scalar_window_flags(lhs)
            }
            crate::coverage_ext::CoverageExtFilter::ExprRangeExpr { lhs, lo, hi, .. } => {
                merge_flags(
                    merge_flags(scalar_window_flags(lhs), scalar_window_flags(lo)),
                    scalar_window_flags(hi),
                )
            }
            crate::coverage_ext::CoverageExtFilter::ExprTextLookupExpr { lhs, rhs, .. } => {
                merge_flags(scalar_window_flags(lhs), scalar_window_flags(rhs))
            }
            crate::coverage_ext::CoverageExtFilter::JsonLookup { op, .. } => match op {
                crate::coverage_ext::JsonLookupOp::ContainsExpr { rhs }
                | crate::coverage_ext::JsonLookupOp::ContainedByExpr { rhs } => {
                    scalar_window_flags(rhs)
                }
                _ => (false, false, false),
            },
            crate::coverage_ext::CoverageExtFilter::DecimalAggCmp { agg, .. } => {
                agg_window_flags(agg)
            }
            crate::coverage_ext::CoverageExtFilter::PgArrayLookup { .. }
            | crate::coverage_ext::CoverageExtFilter::TupleCmp { .. }
            | crate::coverage_ext::CoverageExtFilter::TupleIn { .. } => (false, false, false),
            crate::coverage_ext::CoverageExtFilter::PgSearchMatch { vector, query, .. } => {
                merge_flags(scalar_window_flags(vector), scalar_window_flags(query))
            }
            crate::coverage_ext::CoverageExtFilter::PgBinaryOp { lhs, rhs, .. } => {
                merge_flags(scalar_window_flags(lhs), scalar_window_flags(rhs))
            }
            crate::coverage_ext::CoverageExtFilter::PgArrayExprLookup { lhs, .. } => {
                scalar_window_flags(lhs)
            }
        },
        FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => {
            (false, false, false)
        }
    }
}

pub fn subquery_window_flags(subq: &SubqueryPlan) -> (bool, bool, bool) {
    let mut acc = merge_flags(
        filter_window_flags(&subq.filter),
        filter_window_flags(&subq.having),
    );
    for item in &subq.select_items {
        acc = merge_flags(
            acc,
            match item {
                SelectItem::Col(_) => (false, false, false),
                SelectItem::Expr { expr, .. } => scalar_window_flags(expr),
                SelectItem::Agg(agg) => agg_window_flags(agg),
            },
        );
    }
    for term in &subq.order_by {
        if let OrderTarget::Expr(e) = &term.target {
            acc = merge_flags(acc, scalar_window_flags(e));
        }
    }
    acc
}

pub fn plan_window_flags(
    select_items: &[SelectItem],
    filter: &FilterNode,
    having: &FilterNode,
    order_by: &[crate::ir::OrderTerm],
) -> (bool, bool, bool) {
    let mut acc = merge_flags(filter_window_flags(filter), filter_window_flags(having));
    for item in select_items {
        acc = merge_flags(
            acc,
            match item {
                SelectItem::Col(_) => (false, false, false),
                SelectItem::Expr { expr, .. } => scalar_window_flags(expr),
                SelectItem::Agg(agg) => agg_window_flags(agg),
            },
        );
    }
    for term in order_by {
        if let OrderTarget::Expr(e) = &term.target {
            acc = merge_flags(acc, scalar_window_flags(e));
        }
    }
    acc
}

pub fn qualify_window_flags(
    qualify: &FilterNode,
    qualify_exprs: &[(String, ScalarExpr)],
) -> (bool, bool, bool) {
    let mut acc = filter_window_flags(qualify);
    for (_, expr) in qualify_exprs {
        acc = merge_flags(acc, scalar_window_flags(expr));
    }
    acc
}

pub fn visit_window_mut(
    spec: &mut WindowSpec,
    on_scalar: &mut impl FnMut(&mut ScalarExpr),
    on_agg: &mut impl FnMut(&mut AggSpec),
) {
    match &mut spec.func {
        WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => {}
        WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
            on_scalar(expr);
            if let Some(d) = default {
                on_scalar(d);
            }
        }
        WindowFunc::FirstValue(e) | WindowFunc::LastValue(e) => on_scalar(e),
        WindowFunc::Agg(agg) => on_agg(agg),
    }
    for p in &mut spec.partition_by {
        on_scalar(p);
    }
    for t in &mut spec.order_by {
        on_scalar(&mut t.expr);
    }
}

pub fn visit_ext_func_mut(
    func: &mut ExtFuncExpr,
    on_scalar: &mut impl FnMut(&mut ScalarExpr),
) {
    match func {
        ExtFuncExpr::Cast { expr, .. }
        | ExtFuncExpr::Abs(expr)
        | ExtFuncExpr::Trim(expr)
        | ExtFuncExpr::LTrim(expr)
        | ExtFuncExpr::RTrim(expr) => on_scalar(expr),
        ExtFuncExpr::Greatest(args) | ExtFuncExpr::Least(args) => {
            for a in args {
                on_scalar(a);
            }
        }
        ExtFuncExpr::Left { expr, length } | ExtFuncExpr::Right { expr, length } => {
            on_scalar(expr);
            on_scalar(length);
        }
        ExtFuncExpr::Substr { expr, pos, length } => {
            on_scalar(expr);
            on_scalar(pos);
            if let Some(l) = length {
                on_scalar(l);
            }
        }
        ExtFuncExpr::Replace {
            expr,
            text,
            replacement,
        } => {
            on_scalar(expr);
            on_scalar(text);
            on_scalar(replacement);
        }
    }
}

pub fn window_can_be_null(spec: &WindowSpec) -> bool {
    match &spec.func {
        WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => false,
        WindowFunc::Agg(agg) => {
            !matches!(agg.func, AggFunc::CountStar | AggFunc::Count { .. })
        }
        WindowFunc::Lag { .. }
        | WindowFunc::Lead { .. }
        | WindowFunc::FirstValue(_)
        | WindowFunc::LastValue(_) => true,
    }
}

pub fn ext_func_can_be_null(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    func: &ExtFuncExpr,
) -> bool {
    match func {
        ExtFuncExpr::Cast {
            expr, sqlite_type, ..
        } => {
            matches!(sqlite_type.as_str(), "date" | "datetime" | "time")
                || scalar_expr_can_be_null(schema, joins, expr)
        }
        ExtFuncExpr::Abs(expr)
        | ExtFuncExpr::Trim(expr)
        | ExtFuncExpr::LTrim(expr)
        | ExtFuncExpr::RTrim(expr) => scalar_expr_can_be_null(schema, joins, expr),
        ExtFuncExpr::Greatest(args) | ExtFuncExpr::Least(args) => {
            args.is_empty() || args.iter().any(|a| scalar_expr_can_be_null(schema, joins, a))
        }
        ExtFuncExpr::Left { expr, length } | ExtFuncExpr::Right { expr, length } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, length)
        }
        ExtFuncExpr::Substr { expr, pos, length } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, pos)
                || length
                    .as_ref()
                    .is_some_and(|l| scalar_expr_can_be_null(schema, joins, l))
        }
        ExtFuncExpr::Replace {
            expr,
            text,
            replacement,
        } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, text)
                || scalar_expr_can_be_null(schema, joins, replacement)
        }
    }
}

fn push_frame_bound(out: &mut String, bound: Option<i64>, is_start: bool) {
    match bound {
        None => out.push_str(if is_start {
            "UNBOUNDED PRECEDING"
        } else {
            "UNBOUNDED FOLLOWING"
        }),
        Some(0) => out.push_str("CURRENT ROW"),
        Some(n) if n < 0 => {
            out.push_str(&n.unsigned_abs().to_string());
            out.push_str(" PRECEDING");
        }
        Some(n) => {
            out.push_str(&n.to_string());
            out.push_str(" FOLLOWING");
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_window_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    spec: &WindowSpec,
) {
    match &spec.func {
        WindowFunc::RowNumber => out.push_str("ROW_NUMBER()"),
        WindowFunc::Rank => out.push_str("RANK()"),
        WindowFunc::DenseRank => out.push_str("DENSE_RANK()"),
        WindowFunc::Lag {
            expr,
            offset,
            default,
        } => {
            out.push_str("LAG(");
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
            out.push_str(", %s");
            params.push(SqlParam::Int(*offset));
            if let Some(def_expr) = default {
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
                    def_expr,
                );
            }
            out.push(')');
        }
        WindowFunc::Lead {
            expr,
            offset,
            default,
        } => {
            out.push_str("LEAD(");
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
            out.push_str(", %s");
            params.push(SqlParam::Int(*offset));
            if let Some(def_expr) = default {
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
                    def_expr,
                );
            }
            out.push(')');
        }
        WindowFunc::FirstValue(expr) => {
            out.push_str("FIRST_VALUE(");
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
        WindowFunc::LastValue(expr) => {
            out.push_str("LAST_VALUE(");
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
        WindowFunc::Agg(agg) => {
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

    out.push_str(" OVER (");
    let mut need_space = false;

    if !spec.partition_by.is_empty() {
        out.push_str("PARTITION BY ");
        for (idx, p_expr) in spec.partition_by.iter().enumerate() {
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
                p_expr,
            );
        }
        need_space = true;
    }

    if !spec.order_by.is_empty() {
        if need_space {
            out.push(' ');
        }
        out.push_str("ORDER BY ");
        for (idx, term) in spec.order_by.iter().enumerate() {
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
                &term.expr,
            );
            out.push_str(if term.descending { " DESC" } else { " ASC" });
            match term.nulls_first {
                Some(true) => out.push_str(" NULLS FIRST"),
                Some(false) => out.push_str(" NULLS LAST"),
                None => {}
            }
        }
        need_space = true;
    }

    if let Some(frame) = &spec.frame {
        if need_space {
            out.push(' ');
        }
        out.push_str(match frame.kind {
            WindowFrameKind::Rows => "ROWS BETWEEN ",
            WindowFrameKind::Range => "RANGE BETWEEN ",
        });
        push_frame_bound(out, frame.start, true);
        out.push_str(" AND ");
        push_frame_bound(out, frame.end, false);
        if let Some(excl) = frame.exclusion {
            out.push_str(match excl {
                WindowFrameExclusion::CurrentRow => " EXCLUDE CURRENT ROW",
                WindowFrameExclusion::Group => " EXCLUDE GROUP",
                WindowFrameExclusion::Ties => " EXCLUDE TIES",
                WindowFrameExclusion::NoOthers => " EXCLUDE NO OTHERS",
            });
        }
    }

    out.push(')');
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn render_ext_func_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    func: &ExtFuncExpr,
) {
    match func {
        ExtFuncExpr::Cast {
            expr,
            sqlite_type,
            pg_type,
        } => match dialect {
            Dialect::Sqlite => {
                if sqlite_type == "date" {
                    out.push_str("date(");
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
                } else if sqlite_type == "datetime" {
                    out.push_str("strftime(%s, ");
                    params.push(SqlParam::Str("%Y-%m-%d %H:%M:%f".to_string()));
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
                } else if sqlite_type == "time" {
                    out.push_str("strftime(%s, ");
                    params.push(SqlParam::Str("%H:%M:%f".to_string()));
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
                } else {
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
                        expr,
                    );
                    out.push_str(" AS ");
                    out.push_str(sqlite_type);
                    out.push(')');
                }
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
                    expr,
                );
                out.push_str(")::");
                out.push_str(pg_type);
            }
        },
        ExtFuncExpr::Greatest(args) => {
            out.push_str(match dialect {
                Dialect::Sqlite => "MAX(",
                Dialect::Postgres => "GREATEST(",
            });
            for (idx, a) in args.iter().enumerate() {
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
                    a,
                );
            }
            out.push(')');
        }
        ExtFuncExpr::Least(args) => {
            out.push_str(match dialect {
                Dialect::Sqlite => "MIN(",
                Dialect::Postgres => "LEAST(",
            });
            for (idx, a) in args.iter().enumerate() {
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
                    a,
                );
            }
            out.push(')');
        }
        ExtFuncExpr::Abs(expr) => {
            out.push_str("ABS(");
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
        ExtFuncExpr::Trim(expr) => {
            out.push_str("TRIM(");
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
        ExtFuncExpr::LTrim(expr) => {
            out.push_str("LTRIM(");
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
        ExtFuncExpr::RTrim(expr) => {
            out.push_str("RTRIM(");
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
        ExtFuncExpr::Left { expr, length } => match dialect {
            Dialect::Postgres => {
                out.push_str("LEFT(");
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
                    length,
                );
                out.push(')');
            }
            Dialect::Sqlite => {
                out.push_str("SUBSTR(");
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
                out.push_str(", %s, ");
                params.push(SqlParam::Int(1));
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    length,
                );
                out.push(')');
            }
        },
        ExtFuncExpr::Right { expr, length } => match dialect {
            Dialect::Postgres => {
                out.push_str("RIGHT(");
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
                    length,
                );
                out.push(')');
            }
            Dialect::Sqlite => {
                out.push_str("SUBSTR(");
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
                out.push_str(", (");
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    length,
                );
                out.push_str(" * %s), ");
                params.push(SqlParam::Int(-1));
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    length,
                );
                out.push(')');
            }
        },
        ExtFuncExpr::Substr { expr, pos, length } => {
            out.push_str(match dialect {
                Dialect::Sqlite => "SUBSTR(",
                Dialect::Postgres => "SUBSTRING(",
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
                pos,
            );
            if let Some(len_expr) = length {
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
                    len_expr,
                );
            }
            out.push(')');
        }
        ExtFuncExpr::Replace {
            expr,
            text,
            replacement,
        } => {
            out.push_str("REPLACE(");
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
                text,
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
                replacement,
            );
            out.push(')');
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;
    use crate::compiler::compile_select;
    use crate::ir::{ColRef, SliceSpec};

    fn sample_schema() -> TableSchema {
        let mut nullable = HashMap::new();
        nullable.insert("id".to_string(), false);
        nullable.insert("dept".to_string(), false);
        nullable.insert("salary".to_string(), false);
        nullable.insert("bonus".to_string(), true);
        nullable.insert("name".to_string(), false);
        TableSchema {
            table: "emp".to_string(),
            nullable_by_col: nullable,
            default_columns: vec![
                "id".to_string(),
                "dept".to_string(),
                "salary".to_string(),
                "bonus".to_string(),
                "name".to_string(),
            ],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        }
    }

    #[test]
    fn compiles_row_number_rank_dense_rank_and_lag_lead() {
        let schema = sample_schema();
        let rn = ScalarExpr::Window(Box::new(WindowSpec {
            func: WindowFunc::RowNumber,
            partition_by: vec![ScalarExpr::Col(ColRef::base("dept"))],
            order_by: vec![WindowOrderTerm {
                expr: ScalarExpr::Col(ColRef::base("salary")),
                descending: true,
                nulls_first: Some(false),
            }],
            frame: None,
        }));
        let lag = ScalarExpr::Window(Box::new(WindowSpec {
            func: WindowFunc::Lag {
                expr: Box::new(ScalarExpr::Col(ColRef::base("salary"))),
                offset: 1,
                default: Some(Box::new(ScalarExpr::Lit(SqlParam::Int(0)))),
            },
            partition_by: vec![ScalarExpr::Col(ColRef::base("dept"))],
            order_by: vec![WindowOrderTerm {
                expr: ScalarExpr::Col(ColRef::base("id")),
                descending: false,
                nulls_first: None,
            }],
            frame: None,
        }));
        let q = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Expr {
                    alias: "rn".to_string(),
                    expr: rn,
                },
                SelectItem::Expr {
                    alias: "prev_sal".to_string(),
                    expr: lag,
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
        assert_eq!(
            q.sql,
            "SELECT \"emp\".\"id\", ROW_NUMBER() OVER (PARTITION BY \"emp\".\"dept\" ORDER BY \"emp\".\"salary\" DESC NULLS LAST) AS \"rn\", LAG(\"emp\".\"salary\", %s, %s) OVER (PARTITION BY \"emp\".\"dept\" ORDER BY \"emp\".\"id\" ASC) AS \"prev_sal\" FROM \"emp\""
        );
        assert_eq!(q.params, vec![SqlParam::Int(1), SqlParam::Int(0)]);
    }

    #[test]
    fn compiles_windowed_agg_with_row_and_value_frames_and_exclusion() {
        let schema = sample_schema();
        let running = ScalarExpr::Window(Box::new(WindowSpec {
            func: WindowFunc::Agg(AggSpec {
                alias: "run_sum".to_string(),
                func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("salary"))),
                default_val: None,
                filter: None,
            }),
            partition_by: vec![ScalarExpr::Col(ColRef::base("dept"))],
            order_by: vec![WindowOrderTerm {
                expr: ScalarExpr::Col(ColRef::base("salary")),
                descending: false,
                nulls_first: None,
            }],
            frame: Some(WindowFrameSpec {
                kind: WindowFrameKind::Rows,
                start: Some(-1),
                end: Some(1),
                exclusion: Some(WindowFrameExclusion::CurrentRow),
            }),
        }));
        let ranged = ScalarExpr::Window(Box::new(WindowSpec {
            func: WindowFunc::FirstValue(Box::new(ScalarExpr::Col(ColRef::base("salary")))),
            partition_by: vec![],
            order_by: vec![WindowOrderTerm {
                expr: ScalarExpr::Col(ColRef::base("salary")),
                descending: false,
                nulls_first: None,
            }],
            frame: Some(WindowFrameSpec {
                kind: WindowFrameKind::Range,
                start: None,
                end: Some(0),
                exclusion: None,
            }),
        }));
        assert_eq!(scalar_window_flags(&running), (true, true, false));
        assert_eq!(scalar_window_flags(&ranged), (true, false, false));

        let q = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[
                SelectItem::Expr {
                    alias: "run_sum".to_string(),
                    expr: running,
                },
                SelectItem::Expr {
                    alias: "fv".to_string(),
                    expr: ranged,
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
        assert_eq!(
            q.sql,
            "SELECT SUM(\"emp\".\"salary\") OVER (PARTITION BY \"emp\".\"dept\" ORDER BY \"emp\".\"salary\" ASC ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING EXCLUDE CURRENT ROW) AS \"run_sum\", FIRST_VALUE(\"emp\".\"salary\") OVER (ORDER BY \"emp\".\"salary\" ASC RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS \"fv\" FROM \"emp\""
        );
    }

    #[test]
    fn compiles_cast_greatest_least_across_sqlite_and_postgres() {
        let schema = sample_schema();
        let cast_expr = ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Cast {
            expr: Box::new(ScalarExpr::Col(ColRef::base("salary"))),
            sqlite_type: "text".to_string(),
            pg_type: "varchar(16)".to_string(),
        }));
        let greatest = ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Greatest(vec![
            ScalarExpr::Col(ColRef::base("salary")),
            ScalarExpr::Col(ColRef::base("bonus")),
        ])));
        let least = ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Least(vec![
            ScalarExpr::Col(ColRef::base("salary")),
            ScalarExpr::Lit(SqlParam::Int(50000)),
        ])));

        let items = vec![
            SelectItem::Expr {
                alias: "c".to_string(),
                expr: cast_expr,
            },
            SelectItem::Expr {
                alias: "g".to_string(),
                expr: greatest,
            },
            SelectItem::Expr {
                alias: "l".to_string(),
                expr: least,
            },
        ];

        let q_sq = compile_select(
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
            q_sq.sql,
            "SELECT CAST(\"emp\".\"salary\" AS text) AS \"c\", MAX(\"emp\".\"salary\", \"emp\".\"bonus\") AS \"g\", MIN(\"emp\".\"salary\", %s) AS \"l\" FROM \"emp\""
        );

        let q_pg = compile_select(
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
            q_pg.sql,
            "SELECT (\"emp\".\"salary\")::varchar(16) AS \"c\", GREATEST(\"emp\".\"salary\", \"emp\".\"bonus\") AS \"g\", LEAST(\"emp\".\"salary\", %s) AS \"l\" FROM \"emp\""
        );
    }

    #[test]
    fn compiles_text_and_math_functions_sqlite_vs_postgres() {
        let schema = sample_schema();
        let items = vec![
            SelectItem::Expr {
                alias: "a".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Abs(Box::new(
                    ScalarExpr::Col(ColRef::base("salary")),
                )))),
            },
            SelectItem::Expr {
                alias: "t".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Trim(Box::new(
                    ScalarExpr::Col(ColRef::base("name")),
                )))),
            },
            SelectItem::Expr {
                alias: "lf".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Left {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    length: Box::new(ScalarExpr::Lit(SqlParam::Int(3))),
                })),
            },
            SelectItem::Expr {
                alias: "rt".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Right {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    length: Box::new(ScalarExpr::Lit(SqlParam::Int(2))),
                })),
            },
            SelectItem::Expr {
                alias: "sb".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Substr {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    pos: Box::new(ScalarExpr::Lit(SqlParam::Int(2))),
                    length: Some(Box::new(ScalarExpr::Lit(SqlParam::Int(4)))),
                })),
            },
            SelectItem::Expr {
                alias: "rp".to_string(),
                expr: ScalarExpr::ExtFunc(Box::new(ExtFuncExpr::Replace {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    text: Box::new(ScalarExpr::Lit(SqlParam::Str("a".to_string()))),
                    replacement: Box::new(ScalarExpr::Lit(SqlParam::Str("b".to_string()))),
                })),
            },
        ];

        let q_sq = compile_select(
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
            q_sq.sql,
            "SELECT ABS(\"emp\".\"salary\") AS \"a\", TRIM(\"emp\".\"name\") AS \"t\", SUBSTR(\"emp\".\"name\", %s, %s) AS \"lf\", SUBSTR(\"emp\".\"name\", (%s * %s), %s) AS \"rt\", SUBSTR(\"emp\".\"name\", %s, %s) AS \"sb\", REPLACE(\"emp\".\"name\", %s, %s) AS \"rp\" FROM \"emp\""
        );
        assert_eq!(
            q_sq.params,
            vec![
                SqlParam::Int(1),
                SqlParam::Int(3),
                SqlParam::Int(2),
                SqlParam::Int(-1),
                SqlParam::Int(2),
                SqlParam::Int(2),
                SqlParam::Int(4),
                SqlParam::Str("a".to_string()),
                SqlParam::Str("b".to_string()),
            ]
        );

        let q_pg = compile_select(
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
            q_pg.sql,
            "SELECT ABS(\"emp\".\"salary\") AS \"a\", TRIM(\"emp\".\"name\") AS \"t\", LEFT(\"emp\".\"name\", %s) AS \"lf\", RIGHT(\"emp\".\"name\", %s) AS \"rt\", SUBSTRING(\"emp\".\"name\", %s, %s) AS \"sb\", REPLACE(\"emp\".\"name\", %s, %s) AS \"rp\" FROM \"emp\""
        );
        assert_eq!(
            q_pg.params,
            vec![
                SqlParam::Int(3),
                SqlParam::Int(2),
                SqlParam::Int(2),
                SqlParam::Int(4),
                SqlParam::Str("a".to_string()),
                SqlParam::Str("b".to_string()),
            ]
        );
    }

    #[test]
    fn checks_window_and_ext_func_nullability_and_bounded_range_flag() {
        let schema = sample_schema();
        let non_null_greatest = ExtFuncExpr::Greatest(vec![
            ScalarExpr::Col(ColRef::base("salary")),
            ScalarExpr::Lit(SqlParam::Int(10)),
        ]);
        let nullable_greatest = ExtFuncExpr::Greatest(vec![
            ScalarExpr::Col(ColRef::base("salary")),
            ScalarExpr::Col(ColRef::base("bonus")),
        ]);
        assert!(!ext_func_can_be_null(&schema, &[], &non_null_greatest));
        assert!(ext_func_can_be_null(&schema, &[], &nullable_greatest));

        let bounded_range = WindowSpec {
            func: WindowFunc::Rank,
            partition_by: vec![],
            order_by: vec![],
            frame: Some(WindowFrameSpec {
                kind: WindowFrameKind::Range,
                start: Some(-2),
                end: Some(0),
                exclusion: None,
            }),
        };
        assert!(!window_can_be_null(&bounded_range));
        assert_eq!(bounded_range.feature_flags(), (true, false, true));
    }
}
