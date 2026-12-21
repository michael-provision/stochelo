use std::collections::HashMap;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Dialect {
    Sqlite,
    Postgres,
}

impl Dialect {
    pub fn from_vendor(vendor: &str) -> Option<Self> {
        match vendor {
            "sqlite" => Some(Self::Sqlite),
            "postgresql" | "postgres" => Some(Self::Postgres),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ColRef {
    pub join_key: Option<String>,
    pub col: String,
}

impl ColRef {
    pub fn base(col: impl Into<String>) -> Self {
        Self {
            join_key: None,
            col: col.into(),
        }
    }

    pub fn joined(join_key: impl Into<String>, col: impl Into<String>) -> Self {
        Self {
            join_key: Some(join_key.into()),
            col: col.into(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JoinKind {
    Inner,
    LeftOuter,
}

#[derive(Debug, Clone, PartialEq)]
pub struct JoinSpec {
    pub fk_name: String,
    pub parent_join_key: Option<String>,
    pub fk_col: String,
    pub target_table: String,
    pub target_alias: String,
    pub target_pk_col: String,
    pub fk_nullable: bool,
    pub target_nullable_by_col: HashMap<String, bool>,
}

impl JoinSpec {
    pub fn is_target_col_nullable(&self, col: &str) -> bool {
        self.target_nullable_by_col.get(col).copied().unwrap_or(true)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum SqlParam {
    Null,
    Int(i64),
    Float(f64),
    Bool(bool),
    Str(String),
    Bytes(Vec<u8>),
    OpaqueIndex(usize),
}

impl SqlParam {
    pub fn is_null(&self) -> bool {
        matches!(self, Self::Null)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ArithOp {
    Add,
    Sub,
    Mul,
    Div,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScalarFunc {
    Lower,
    Upper,
    Length,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SubqueryPlan {
    pub schema: TableSchema,
    pub joins: Vec<JoinSpec>,
    pub select_items: Vec<SelectItem>,
    pub filter: FilterNode,
    pub group_by: Vec<ColRef>,
    pub having: FilterNode,
    pub order_by: Vec<OrderTerm>,
    pub reversed: bool,
    pub distinct: bool,
    pub slice: SliceSpec,
    pub force_empty: bool,
}

impl SubqueryPlan {
    pub fn is_statically_empty(&self) -> bool {
        self.force_empty
            || self.slice.is_empty()
            || matches!(self.filter.clone().simplify(), FilterNode::AlwaysFalse)
            || matches!(self.having.clone().simplify(), FilterNode::AlwaysFalse)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum ScalarExpr {
    Col(ColRef),
    OuterCol(ColRef),
    Lit(SqlParam),
    BinOp {
        op: ArithOp,
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    Coalesce(Vec<ScalarExpr>),
    UnaryFunc {
        func: ScalarFunc,
        arg: Box<ScalarExpr>,
    },
    NullIf {
        a: Box<ScalarExpr>,
        b: Box<ScalarExpr>,
    },
    Concat(Vec<ScalarExpr>),
    Case {
        branches: Vec<(FilterNode, ScalarExpr)>,
        default: Box<ScalarExpr>,
    },
    Subquery(Box<SubqueryPlan>),
    Exists(Box<SubqueryPlan>),
    CastNumeric(Box<ScalarExpr>),
    Window(Box<crate::windows::WindowSpec>),
    ExtFunc(Box<crate::windows::ExtFuncExpr>),
    CoverageExt(Box<crate::coverage_ext::CoverageExtExpr>),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExprCmpOp {
    Eq,
    Gt,
    Gte,
    Lt,
    Lte,
    IsNull(bool),
}

#[derive(Debug, Clone, PartialEq)]
pub enum AggFunc {
    CountStar,
    Count { expr: ScalarExpr, distinct: bool },
    Sum(ScalarExpr),
    Min(ScalarExpr),
    Max(ScalarExpr),
    Avg(ScalarExpr),
}

#[derive(Debug, Clone, PartialEq)]
pub struct AggSpec {
    pub alias: String,
    pub func: AggFunc,
    pub default_val: Option<SqlParam>,
    pub filter: Option<Box<FilterNode>>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SelectItem {
    Col(ColRef),
    Expr { alias: String, expr: ScalarExpr },
    Agg(AggSpec),
}

#[derive(Debug, Clone, PartialEq)]
pub enum UpdateValue {
    Literal(SqlParam),
    Expr(ScalarExpr),
}

#[derive(Debug, Clone, PartialEq)]
pub enum Lookup {
    Exact(SqlParam),
    IExact(String),
    Gt(SqlParam),
    Gte(SqlParam),
    Lt(SqlParam),
    Lte(SqlParam),
    InList(Vec<SqlParam>),
    IsNull(bool),
    Range(SqlParam, SqlParam),
    Contains(String),
    IContains(String),
    StartsWith(String),
    IStartsWith(String),
    EndsWith(String),
    IEndsWith(String),
    Regex(String),
    IRegex(String),
}

impl Lookup {
    pub fn can_return_unknown(&self) -> bool {
        match self {
            Self::Exact(SqlParam::Null) | Self::IsNull(_) => false,
            Self::InList(vals) => vals.iter().any(|v| !v.is_null()),
            _ => true,
        }
    }

    pub fn rejects_null(&self) -> bool {
        match self {
            Self::Exact(SqlParam::Null) | Self::IsNull(true) => false,
            Self::IsNull(false) => true,
            Self::InList(vals) => vals.iter().any(|v| !v.is_null()),
            _ => true,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum FilterNode {
    Atom {
        col_ref: ColRef,
        lookup: Lookup,
    },
    ExprCmp {
        lhs: ScalarExpr,
        op: ExprCmpOp,
        rhs: Option<ScalarExpr>,
    },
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
    CoverageExt(Box<crate::coverage_ext::CoverageExtFilter>),
    And(Box<FilterNode>, Box<FilterNode>),
    Or(Box<FilterNode>, Box<FilterNode>),
    Not(Box<FilterNode>),
    AlwaysTrue,
    AlwaysFalse,
}

impl ScalarExpr {
    pub fn contains_subquery(&self) -> bool {
        match self {
            Self::Subquery(_) | Self::Exists(_) => true,
            Self::BinOp { left, right, .. } => left.contains_subquery() || right.contains_subquery(),
            Self::Coalesce(args) | Self::Concat(args) => args.iter().any(Self::contains_subquery),
            Self::UnaryFunc { arg, .. } | Self::CastNumeric(arg) => arg.contains_subquery(),
            Self::NullIf { a, b } => a.contains_subquery() || b.contains_subquery(),
            Self::Case { branches, default } => {
                default.contains_subquery()
                    || branches
                        .iter()
                        .any(|(c, r)| c.contains_subquery() || r.contains_subquery())
            }
            Self::Window(w) => w.contains_subquery(),
            Self::ExtFunc(f) => f.contains_subquery(),
            Self::CoverageExt(c) => c.contains_subquery(),
            Self::Col(_) | Self::OuterCol(_) | Self::Lit(_) => false,
        }
    }
}

impl AggSpec {
    pub fn contains_subquery(&self) -> bool {
        let expr_has = match &self.func {
            AggFunc::CountStar => false,
            AggFunc::Count { expr, .. }
            | AggFunc::Sum(expr)
            | AggFunc::Min(expr)
            | AggFunc::Max(expr)
            | AggFunc::Avg(expr) => expr.contains_subquery(),
        };
        expr_has || self.filter.as_ref().is_some_and(|f| f.contains_subquery())
    }
}

impl FilterNode {
    pub fn contains_subquery(&self) -> bool {
        match self {
            Self::Exists(_) | Self::InSubquery { .. } => true,
            Self::ExprCmp { lhs, rhs, .. } => {
                lhs.contains_subquery() || rhs.as_ref().is_some_and(|r| r.contains_subquery())
            }
            Self::AggCmp { agg, .. } => agg.contains_subquery(),
            Self::CoverageExt(c) => c.contains_subquery(),
            Self::And(l, r) | Self::Or(l, r) => l.contains_subquery() || r.contains_subquery(),
            Self::Not(inner) => inner.contains_subquery(),
            Self::Atom { .. } | Self::AlwaysTrue | Self::AlwaysFalse => false,
        }
    }

    pub fn simplify(self) -> Self {
        match self {
            Self::Atom {
                lookup: Lookup::InList(ref vals),
                ..
            } if !vals.iter().any(|v| !v.is_null()) => Self::AlwaysFalse,
            Self::Atom { col_ref, lookup } => Self::Atom { col_ref, lookup },
            Self::ExprCmp { lhs, op, rhs } => Self::ExprCmp { lhs, op, rhs },
            Self::AggCmp { agg, op, rhs } => Self::AggCmp { agg, op, rhs },
            Self::Exists(subq) => {
                if subq.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::Exists(subq)
                }
            }
            Self::InSubquery { col_ref, subq } => {
                if subq.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::InSubquery { col_ref, subq }
                }
            }
            Self::CoverageExt(ext) => crate::coverage_ext::simplify_coverage_ext_filter(*ext),
            Self::And(left, right) => {
                let l = left.simplify();
                let r = right.simplify();
                match (l, r) {
                    (Self::AlwaysFalse, _) | (_, Self::AlwaysFalse) => Self::AlwaysFalse,
                    (Self::AlwaysTrue, x) | (x, Self::AlwaysTrue) => x,
                    (a, b) => Self::And(Box::new(a), Box::new(b)),
                }
            }
            Self::Or(left, right) => {
                let l = left.simplify();
                let r = right.simplify();
                match (l, r) {
                    (Self::AlwaysTrue, _) | (_, Self::AlwaysTrue) => Self::AlwaysTrue,
                    (Self::AlwaysFalse, x) | (x, Self::AlwaysFalse) => x,
                    (a, b) => Self::Or(Box::new(a), Box::new(b)),
                }
            }
            Self::Not(inner) => match inner.simplify() {
                Self::AlwaysFalse => Self::AlwaysTrue,
                Self::AlwaysTrue => Self::AlwaysFalse,
                other => Self::Not(Box::new(other)),
            },
            Self::AlwaysTrue => Self::AlwaysTrue,
            Self::AlwaysFalse => Self::AlwaysFalse,
        }
    }

    pub fn join_strict(&self, fk_name: &str) -> bool {
        match self {
            Self::Atom { col_ref, lookup } => {
                col_ref.join_key.as_deref() == Some(fk_name) && lookup.rejects_null()
            }
            Self::InSubquery { col_ref, .. } => col_ref.join_key.as_deref() == Some(fk_name),
            Self::CoverageExt(ext) => {
                crate::coverage_ext::coverage_ext_filter_join_strict(ext, fk_name)
            }
            Self::And(left, right) => left.join_strict(fk_name) || right.join_strict(fk_name),
            _ => false,
        }
    }
}

pub fn resolve_join_kinds(
    joins: &[JoinSpec],
    simplified_filter: &FilterNode,
) -> Vec<(JoinSpec, JoinKind)> {
    let n = joins.len();
    let mut strict = vec![false; n];
    for (i, spec) in joins.iter().enumerate() {
        strict[i] = simplified_filter.join_strict(&spec.fk_name);
    }
    // Bottom-up upward strictness: a strict child join forces its entire ancestor chain strict.
    for i in (0..n).rev() {
        if strict[i] {
            if let Some(parent_key) = &joins[i].parent_join_key {
                if let Some(pi) = joins.iter().position(|j| j.fk_name == *parent_key) {
                    strict[pi] = true;
                }
            }
        }
    }
    // Top-down LEFT OUTER propagation: a LEFT OUTER parent forces non-strict children LEFT OUTER.
    let mut resolved: Vec<(JoinSpec, JoinKind)> = Vec::with_capacity(n);
    for (i, spec) in joins.iter().enumerate() {
        let kind = if strict[i] {
            JoinKind::Inner
        } else {
            let parent_is_left = match &spec.parent_join_key {
                None => false,
                Some(parent_key) => resolved
                    .iter()
                    .find(|(s, _)| s.fk_name == *parent_key)
                    .is_some_and(|(_, k)| matches!(k, JoinKind::LeftOuter)),
            };
            if parent_is_left || spec.fk_nullable {
                JoinKind::LeftOuter
            } else {
                JoinKind::Inner
            }
        };
        resolved.push((spec.clone(), kind));
    }
    resolved
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct SliceSpec {
    pub start: usize,
    pub stop: Option<usize>,
}

impl SliceSpec {
    pub fn compose(self, inner: Self) -> Self {
        let new_start = match self.stop {
            Some(outer_stop) => outer_stop.min(self.start.saturating_add(inner.start)),
            None => self.start.saturating_add(inner.start),
        };
        let new_stop = match (self.stop, inner.stop) {
            (Some(outer_stop), Some(inner_stop)) => {
                Some(outer_stop.min(self.start.saturating_add(inner_stop)))
            }
            (Some(outer_stop), None) => Some(outer_stop),
            (None, Some(inner_stop)) => Some(self.start.saturating_add(inner_stop)),
            (None, None) => None,
        };
        Self {
            start: new_start,
            stop: new_stop,
        }
    }

    pub fn is_sliced(self) -> bool {
        self.start > 0 || self.stop.is_some()
    }

    pub fn is_empty(self) -> bool {
        match self.stop {
            Some(stop) => stop <= self.start,
            None => false,
        }
    }

    pub fn limit(self) -> Option<usize> {
        self.stop.map(|stop| stop.saturating_sub(self.start))
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SelectForUpdateSpec {
    pub nowait: bool,
    pub skip_locked: bool,
    pub no_key: bool,
    pub of_join_keys: Vec<Option<String>>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum OrderTarget {
    Col(ColRef),
    Expr(ScalarExpr),
    Alias(String),
    Agg(AggSpec),
}

#[derive(Debug, Clone, PartialEq)]
pub struct OrderTerm {
    pub target: OrderTarget,
    pub descending: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TableSchema {
    pub table: String,
    pub nullable_by_col: HashMap<String, bool>,
    pub default_columns: Vec<String>,
    pub default_ordering: Vec<OrderTerm>,
    pub pk_column: String,
}

impl TableSchema {
    pub fn is_nullable(&self, col: &str) -> bool {
        self.nullable_by_col.get(col).copied().unwrap_or(true)
    }
}
