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
    pub extra_on: Option<FilterNode>,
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
    OrderLiteral(usize),
    DecimalDefault { index: usize, sqlite_as_real: bool },
    SqliteIExact(Box<SqlParam>),
}

impl SqlParam {
    #[cfg(feature = "python")]
    pub(crate) fn decimal_default(self, sqlite_as_real: bool) -> Self {
        match self {
            Self::OpaqueIndex(index) => Self::DecimalDefault { index, sqlite_as_real },
            other => other,
        }
    }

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
    Mod,
    Pow,
    BitAnd,
    BitOr,
    BitXor,
    ShiftLeft,
    ShiftRight,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScalarFunc {
    Lower,
    Upper,
    Length,
    SqliteCastReal,
}

#[derive(Debug, Clone, PartialEq)]
pub enum GroupByTerm {
    Col(ColRef),
    PrimaryKey(ColRef),
    Expr(ScalarExpr),
}

pub trait GroupingColumns {
    fn add_local(&mut self, _col: &ColRef) {}
    fn add_outer(&mut self, _expr: &ScalarExpr) {}
}

impl GroupingColumns for Vec<ColRef> {
    fn add_local(&mut self, col: &ColRef) {
        if !self.contains(col) {
            self.push(col.clone());
        }
    }
}

struct OuterGroups<'a>(&'a mut Vec<GroupByTerm>);

impl GroupingColumns for OuterGroups<'_> {
    fn add_outer(&mut self, expr: &ScalarExpr) {
        if !self
            .0
            .iter()
            .any(|term| matches!(term, GroupByTerm::Expr(e) if e == expr))
        {
            self.0.push(GroupByTerm::Expr(expr.clone()));
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct SubqueryPlan {
    pub schema: TableSchema,
    pub joins: Vec<JoinSpec>,
    pub select_items: Vec<SelectItem>,
    pub filter: FilterNode,
    pub group_by: Vec<GroupByTerm>,
    pub having: FilterNode,
    pub order_by: Vec<OrderTerm>,
    pub reversed: bool,
    pub distinct: bool,
    pub slice: SliceSpec,
    pub force_empty: bool,
}

impl SubqueryPlan {
    pub(crate) fn exists_needs_projection(&self) -> bool {
        self.distinct && self.slice.is_sliced()
    }

    pub(crate) fn exists_needs_order_columns(&self) -> bool {
        self.distinct && self.slice.start > 0
    }

    pub(crate) fn combinator_projection_ordering(&self) -> &[OrderTerm] {
        if self.distinct && !self.group_by.is_empty() && self.order_by.is_empty() {
            &self.schema.default_ordering
        } else {
            &self.order_by
        }
    }

    fn is_trivially_empty(&self) -> bool {
        self.force_empty
            || self.slice.is_empty()
            || matches!(self.filter, FilterNode::AlwaysFalse)
            || matches!(self.having, FilterNode::AlwaysFalse)
    }

    pub fn is_statically_empty(&self) -> bool {
        self.is_trivially_empty()
            || (self.filter.needs_simplify()
                && matches!(self.filter.clone().simplify(), FilterNode::AlwaysFalse))
            || (self.having.needs_simplify()
                && matches!(self.having.clone().simplify(), FilterNode::AlwaysFalse))
    }

    pub fn subquery_depth(&self) -> usize {
        let mut depth = self.filter.subquery_depth().max(self.having.subquery_depth());
        for join in &self.joins {
            if let Some(cond) = &join.extra_on {
                depth = depth.max(cond.subquery_depth());
            }
        }
        for item in &self.select_items {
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
        for term in &self.order_by {
            let d = match &term.target {
                OrderTarget::Expr(e) => e.subquery_depth(),
                OrderTarget::Agg(a) => a.subquery_depth(),
                OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => 0,
            };
            depth = depth.max(d);
        }
        depth
    }

    pub fn contains_json_object(&self) -> bool {
        self.filter.contains_json_object()
            || self.having.contains_json_object()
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
            || self.order_by.iter().any(|t| match &t.target {
                OrderTarget::Expr(e) => e.contains_json_object(),
                OrderTarget::Agg(a) => a.contains_json_object(),
                OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => false,
            })
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum ScalarExpr {
    Col(ColRef),
    OuterCol {
        col_ref: ColRef,
        depth: usize,
    },
    Unaliased(Box<ScalarExpr>),
    OuterExpr {
        expr: Box<ScalarExpr>,
        depth: usize,
    },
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
    Row(Vec<ScalarExpr>),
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
    Agg(Box<AggSpec>),
    Neg(Box<ScalarExpr>),
    JsonExtract {
        col_ref: ColRef,
        path: Vec<String>,
        as_text: bool,
    },
    JsonObject(Vec<(String, ScalarExpr)>),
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
    Count {
        expr: ScalarExpr,
        distinct: bool,
    },
    Sum(ScalarExpr),
    SumDistinct(ScalarExpr),
    Min(ScalarExpr),
    Max(ScalarExpr),
    Avg(ScalarExpr),
    AvgDistinct(ScalarExpr),
    StringAgg {
        expr: Box<ScalarExpr>,
        delimiter: Box<ScalarExpr>,
        distinct: bool,
        order_by: Vec<OrderTerm>,
    },
    ArrayAgg {
        expr: Box<ScalarExpr>,
        distinct: bool,
        order_by: Vec<OrderTerm>,
        default_pg_cast: Option<String>,
        default_elems: Option<Vec<SqlParam>>,
    },
    JSONBAgg {
        expr: Box<ScalarExpr>,
        distinct: bool,
        order_by: Vec<OrderTerm>,
    },
    BoolAnd(Box<ScalarExpr>),
    BoolOr(Box<ScalarExpr>),
    BitAnd(Box<ScalarExpr>),
    BitOr(Box<ScalarExpr>),
    BitXor(Box<ScalarExpr>),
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IntegerOverflow {
    pub op: ExprCmpOp,
    pub matches_all: bool,
    pub sqlite_value: Option<i64>,
    pub nullable: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub enum Lookup {
    IntegerOverflow(IntegerOverflow),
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
    TrimmedJoin {
        key: String,
        is_null: Option<bool>,
        inner: Box<FilterNode>,
    },
    Atom {
        col_ref: ColRef,
        lookup: Lookup,
    },
    ExprCmp {
        lhs: ScalarExpr,
        op: ExprCmpOp,
        rhs: Option<ScalarExpr>,
        guard_lhs_null: bool,
        guard_rhs_null: bool,
    },
    AggCmp {
        agg: AggSpec,
        op: ExprCmpOp,
        rhs: Option<SqlParam>,
    },
    Exists(Box<SubqueryPlan>),
    InSubquery {
        col_ref: ColRef,
        outer_joins: Vec<String>,
        subq: Box<SubqueryPlan>,
    },
    CombinatorSubquery {
        col_ref: ColRef,
        subplan: Box<crate::combinators::CombinatorPlan>,
    },
    ExprInSubquery {
        lhs: ScalarExpr,
        subq: Box<SubqueryPlan>,
        guard_lhs_null: bool,
    },
    CoverageExt(Box<crate::coverage_ext::CoverageExtFilter>),
    And(Box<FilterNode>, Box<FilterNode>),
    Or(Box<FilterNode>, Box<FilterNode>),
    Xor(Vec<FilterNode>),
    Not(Box<FilterNode>),
    AlwaysTrue,
    AlwaysFalse,
}

#[cfg(any(feature = "python", test))]
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) enum AggregateState {
    Constant,
    Active,
    EmptyResult,
}

#[cfg(any(feature = "python", test))]
impl ScalarExpr {
    fn empty_result_value(&self) -> Option<SqlParam> {
        use crate::coverage_ext::CoverageExtExpr;

        match self {
            Self::Lit(value) => Some(value.clone()),
            Self::Agg(agg) => Some(match &agg.func {
                AggFunc::CountStar | AggFunc::Count { .. } => SqlParam::Int(0),
                _ => agg.default_val.clone().unwrap_or(SqlParam::Null),
            }),
            Self::Coalesce(args) => {
                for arg in args {
                    let value = arg.empty_result_value()?;
                    if !value.is_null() {
                        return Some(value);
                    }
                }
                Some(SqlParam::Null)
            }
            Self::CoverageExt(func) => match func.as_ref() {
                CoverageExtExpr::PgTypeCast { expr, .. } => expr.empty_result_value(),
                _ => None,
            },
            Self::CastNumeric(arg) => arg.empty_result_value(),
            _ => None,
        }
    }

    pub(crate) fn fold_empty_aggregates(&mut self, dialect: Dialect) -> AggregateState {
        use crate::coverage_ext::CoverageExtExpr;
        use AggregateState::*;

        let mut state = Constant;
        let mut argument = |arg: &mut Self| {
            let mut arg_state = arg.fold_empty_aggregates(dialect);
            if arg_state == EmptyResult
                && let Some(value) = arg.empty_result_value()
            {
                *arg = Self::Lit(value);
                arg_state = Constant;
            }
            state = state.max(arg_state);
        };
        match self {
            Self::Agg(agg) if !agg.has_empty_filter(Some(dialect)) => return Active,
            Self::Agg(agg) if agg.has_default() => {
                if let Some(value) = &agg.default_val {
                    *self = Self::Lit(value.clone());
                }
                return Constant;
            }
            Self::Agg(_) => return EmptyResult,
            Self::BinOp { left, right, .. } => {
                return left
                    .fold_empty_aggregates(dialect)
                    .max(right.fold_empty_aggregates(dialect));
            }
            Self::CastNumeric(inner) | Self::Neg(inner) | Self::Unaliased(inner) => {
                return inner.fold_empty_aggregates(dialect);
            }
            Self::Coalesce(args) => args.iter_mut().for_each(argument),
            Self::NullIf { a, b } => {
                argument(a);
                argument(b);
            }
            Self::UnaryFunc { arg, .. } => argument(arg),
            Self::ExtFunc(func) => crate::windows::visit_ext_func_mut(func, &mut argument),
            Self::CoverageExt(func) => match func.as_mut() {
                CoverageExtExpr::MathFunc { args, .. }
                | CoverageExtExpr::GenericFunc { args, .. } => args.iter_mut().for_each(argument),
                CoverageExtExpr::Mod { left, right, .. }
                | CoverageExtExpr::Power { left, right } => {
                    argument(left);
                    argument(right);
                }
                other if other.contains_agg() => return Active,
                _ => {}
            },
            _ if self.contains_agg() => return Active,
            _ => {}
        }
        state
    }
}

impl ScalarExpr {
    pub(crate) fn raises_empty_result(&self, dialect: Option<Dialect>) -> bool {
        match self {
            Self::Agg(agg) => agg.raises_empty_result(dialect),
            Self::BinOp { left, right, .. } => {
                left.raises_empty_result(dialect) || right.raises_empty_result(dialect)
            }
            Self::CastNumeric(inner) | Self::Neg(inner) | Self::Unaliased(inner) => {
                inner.raises_empty_result(dialect)
            }
            _ => false,
        }
    }

    pub fn aggregate_subquery_columns(&self) -> Option<Vec<String>> {
        use crate::coverage_ext::CoverageExtExpr;
        use crate::windows::ExtFuncExpr;

        fn collect(expr: &ScalarExpr, out: &mut Vec<String>) -> Option<()> {
            match expr {
                ScalarExpr::Lit(_) => {}
                ScalarExpr::Agg(agg) => out.extend(agg.subquery_columns()?),
                ScalarExpr::BinOp { left, right, .. }
                | ScalarExpr::NullIf { a: left, b: right } => {
                    collect(left, out)?;
                    collect(right, out)?;
                }
                ScalarExpr::UnaryFunc { arg, .. }
                | ScalarExpr::Neg(arg)
                | ScalarExpr::CastNumeric(arg) => collect(arg, out)?,
                ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) => {
                    for arg in args {
                        collect(arg, out)?;
                    }
                }
                ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
                    CoverageExtExpr::PgTypeCast { expr, .. }
                    | CoverageExtExpr::PgCastExpr { expr, .. } => collect(expr, out)?,
                    CoverageExtExpr::TemporalSub { left, right, .. }
                    | CoverageExtExpr::DurationArith { left, right, .. } => {
                        collect(left, out)?;
                        collect(right, out)?;
                    }
                    _ => return None,
                },
                ScalarExpr::ExtFunc(func) => match func.as_ref() {
                    ExtFuncExpr::Cast { expr, .. } | ExtFuncExpr::Abs(expr) => collect(expr, out)?,
                    ExtFuncExpr::Greatest(args) | ExtFuncExpr::Least(args) => {
                        for arg in args {
                            collect(arg, out)?;
                        }
                    }
                    _ => return None,
                },
                _ => return None,
            }
            Some(())
        }

        let mut out = Vec::new();
        collect(self, &mut out)?;
        Some(out)
    }

    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::Subquery(subq) | Self::Exists(subq) => 1 + subq.subquery_depth(),
            Self::BinOp { left, right, .. } => left.subquery_depth().max(right.subquery_depth()),
            Self::Coalesce(args) | Self::Concat(args) | Self::Row(args) => {
                args.iter().map(Self::subquery_depth).max().unwrap_or(0)
            }
            Self::UnaryFunc { arg, .. } | Self::CastNumeric(arg) => arg.subquery_depth(),
            Self::NullIf { a, b } => a.subquery_depth().max(b.subquery_depth()),
            Self::Case { branches, default } => branches
                .iter()
                .map(|(c, r)| c.subquery_depth().max(r.subquery_depth()))
                .max()
                .unwrap_or(0)
                .max(default.subquery_depth()),
            Self::Window(w) => w.subquery_depth(),
            Self::ExtFunc(f) => f.subquery_depth(),
            Self::CoverageExt(c) => c.subquery_depth(),
            Self::Agg(agg) => agg.subquery_depth(),
            Self::Neg(inner) | Self::Unaliased(inner) => inner.subquery_depth(),
            Self::OuterExpr { expr, .. } => expr.subquery_depth(),
            Self::JsonObject(pairs) => pairs
                .iter()
                .map(|(_, val)| val.subquery_depth())
                .max()
                .unwrap_or(0),
            Self::Col(_) | Self::OuterCol { .. } | Self::Lit(_) | Self::JsonExtract { .. } => 0,
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::Agg(_) => true,
            Self::Neg(inner)
            | Self::Unaliased(inner)
            | Self::UnaryFunc { arg: inner, .. }
            | Self::CastNumeric(inner) => inner.contains_agg(),
            Self::BinOp { left, right, .. } => left.contains_agg() || right.contains_agg(),
            Self::Coalesce(args) | Self::Concat(args) | Self::Row(args) => {
                args.iter().any(Self::contains_agg)
            }
            Self::NullIf { a, b } => a.contains_agg() || b.contains_agg(),
            Self::Case { branches, default } => {
                default.contains_agg()
                    || branches
                        .iter()
                        .any(|(cond, res)| cond.contains_agg() || res.contains_agg())
            }
            Self::ExtFunc(f) => f.contains_agg(),
            Self::CoverageExt(c) => c.contains_agg(),
            Self::JsonObject(pairs) => pairs.iter().any(|(_, val)| val.contains_agg()),
            Self::Subquery(_)
            | Self::Exists(_)
            | Self::Window(_)
            | Self::Col(_)
            | Self::OuterCol { .. }
            | Self::OuterExpr { .. }
            | Self::Lit(_)
            | Self::JsonExtract { .. } => false,
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut impl GroupingColumns) {
        match self {
            Self::Col(cref) | Self::JsonExtract { col_ref: cref, .. } => {
                out.add_local(cref);
            }
            Self::BinOp { left, right, .. } => {
                left.collect_ungrouped_col_refs(out);
                right.collect_ungrouped_col_refs(out);
            }
            Self::Coalesce(args) | Self::Concat(args) | Self::Row(args) => {
                for arg in args {
                    arg.collect_ungrouped_col_refs(out);
                }
            }
            Self::UnaryFunc { arg, .. }
            | Self::CastNumeric(arg)
            | Self::Neg(arg)
            | Self::Unaliased(arg) => {
                arg.collect_ungrouped_col_refs(out);
            }
            Self::NullIf { a, b } => {
                a.collect_ungrouped_col_refs(out);
                b.collect_ungrouped_col_refs(out);
            }
            Self::Case { branches, default } => {
                for (cond, res) in branches {
                    cond.collect_ungrouped_col_refs(out);
                    res.collect_ungrouped_col_refs(out);
                }
                default.collect_ungrouped_col_refs(out);
            }
            Self::ExtFunc(ext) => ext.collect_ungrouped_col_refs(out),
            Self::CoverageExt(ext) => ext.collect_ungrouped_col_refs(out),
            Self::JsonObject(pairs) => {
                for (_, val) in pairs {
                    val.collect_ungrouped_col_refs(out);
                }
            }
            Self::OuterCol { .. } | Self::OuterExpr { .. } => out.add_outer(self),
            Self::Agg(_)
            | Self::Lit(_)
            | Self::Subquery(_)
            | Self::Exists(_)
            | Self::Window(_) => {}
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::JsonObject(_) => true,
            Self::BinOp { left, right, .. } => {
                left.contains_json_object() || right.contains_json_object()
            }
            Self::Coalesce(args) | Self::Concat(args) | Self::Row(args) => {
                args.iter().any(Self::contains_json_object)
            }
            Self::UnaryFunc { arg, .. }
            | Self::CastNumeric(arg)
            | Self::Neg(arg)
            | Self::Unaliased(arg)
            | Self::OuterExpr { expr: arg, .. } => arg.contains_json_object(),
            Self::NullIf { a, b } => a.contains_json_object() || b.contains_json_object(),
            Self::Case { branches, default } => {
                default.contains_json_object()
                    || branches
                        .iter()
                        .any(|(c, r)| c.contains_json_object() || r.contains_json_object())
            }
            Self::Subquery(subq) | Self::Exists(subq) => subq.contains_json_object(),
            Self::Window(w) => w.contains_json_object(),
            Self::ExtFunc(f) => f.contains_json_object(),
            Self::CoverageExt(c) => c.contains_json_object(),
            Self::Agg(agg) => agg.contains_json_object(),
            Self::Col(_) | Self::OuterCol { .. } | Self::Lit(_) | Self::JsonExtract { .. } => {
                false
            }
        }
    }
}

fn order_terms_subquery_depth(terms: &[OrderTerm]) -> usize {
    terms
        .iter()
        .map(|t| match &t.target {
            OrderTarget::Expr(e) => e.subquery_depth(),
            OrderTarget::Agg(a) => a.subquery_depth(),
            OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => 0,
        })
        .max()
        .unwrap_or(0)
}

fn order_terms_contains_json_object(terms: &[OrderTerm]) -> bool {
    terms.iter().any(|t| match &t.target {
        OrderTarget::Expr(e) => e.contains_json_object(),
        OrderTarget::Agg(a) => a.contains_json_object(),
        OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => false,
    })
}

impl AggSpec {
    pub(crate) fn has_default(&self) -> bool {
        self.default_val.is_some()
            || matches!(
                self.func,
                AggFunc::ArrayAgg {
                    default_elems: Some(_),
                    ..
                }
            )
    }

    pub(crate) fn raises_empty_result(&self, dialect: Option<Dialect>) -> bool {
        !self.has_default() && self.has_empty_filter(dialect)
    }

    pub(crate) fn has_empty_filter(&self, dialect: Option<Dialect>) -> bool {
        self.filter.as_deref().is_some_and(|filter| {
            matches!(filter, FilterNode::AlwaysFalse)
                || (filter.needs_simplify()
                    && matches!(
                        filter.clone().simplify_for_aggregate(dialect),
                        FilterNode::AlwaysFalse
                    ))
        })
    }

    pub fn subquery_columns(&self) -> Option<Vec<String>> {
        let mut cols = Vec::new();
        match &self.func {
            AggFunc::CountStar => {}
            AggFunc::Count { expr, .. }
            | AggFunc::Sum(expr)
            | AggFunc::SumDistinct(expr)
            | AggFunc::Avg(expr)
            | AggFunc::AvgDistinct(expr)
            | AggFunc::Min(expr)
            | AggFunc::Max(expr)
                if !expr.contains_subquery() =>
            {
                expr.collect_ungrouped_col_refs(&mut cols)
            }
            _ => return None,
        }
        if let Some(filter) = &self.filter {
            if filter.contains_subquery() && filter.as_ref().clone().simplify().contains_subquery()
            {
                return None;
            }
            filter.collect_ungrouped_col_refs(&mut cols);
        }
        cols.into_iter()
            .map(|col| col.join_key.is_none().then_some(col.col))
            .collect()
    }

    pub fn subquery_depth(&self) -> usize {
        let expr_depth = match &self.func {
            AggFunc::CountStar => 0,
            AggFunc::Count { expr, .. }
            | AggFunc::Sum(expr)
            | AggFunc::SumDistinct(expr)
            | AggFunc::Min(expr)
            | AggFunc::Max(expr)
            | AggFunc::Avg(expr)
            | AggFunc::AvgDistinct(expr) => expr.subquery_depth(),
            AggFunc::BoolAnd(expr)
            | AggFunc::BoolOr(expr)
            | AggFunc::BitAnd(expr)
            | AggFunc::BitOr(expr)
            | AggFunc::BitXor(expr) => expr.subquery_depth(),
            AggFunc::StringAgg {
                expr,
                delimiter,
                order_by,
                ..
            } => expr
                .subquery_depth()
                .max(delimiter.subquery_depth())
                .max(order_terms_subquery_depth(order_by)),
            AggFunc::ArrayAgg { expr, order_by, .. }
            | AggFunc::JSONBAgg { expr, order_by, .. } => {
                expr.subquery_depth().max(order_terms_subquery_depth(order_by))
            }
        };
        expr_depth.max(self.filter.as_ref().map_or(0, |f| f.subquery_depth()))
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_json_object(&self) -> bool {
        let in_expr = match &self.func {
            AggFunc::CountStar => false,
            AggFunc::Count { expr, .. }
            | AggFunc::Sum(expr)
            | AggFunc::SumDistinct(expr)
            | AggFunc::Min(expr)
            | AggFunc::Max(expr)
            | AggFunc::Avg(expr)
            | AggFunc::AvgDistinct(expr) => expr.contains_json_object(),
            AggFunc::BoolAnd(expr)
            | AggFunc::BoolOr(expr)
            | AggFunc::BitAnd(expr)
            | AggFunc::BitOr(expr)
            | AggFunc::BitXor(expr) => expr.contains_json_object(),
            AggFunc::StringAgg {
                expr,
                delimiter,
                order_by,
                ..
            } => {
                expr.contains_json_object()
                    || delimiter.contains_json_object()
                    || order_terms_contains_json_object(order_by)
            }
            AggFunc::ArrayAgg { expr, order_by, .. }
            | AggFunc::JSONBAgg { expr, order_by, .. } => {
                expr.contains_json_object() || order_terms_contains_json_object(order_by)
            }
        };
        in_expr || self.filter.as_ref().is_some_and(|f| f.contains_json_object())
    }
}

impl FilterNode {
    pub fn add_outer_having_groups(&self, groups: &mut Vec<GroupByTerm>) {
        self.collect_ungrouped_col_refs(&mut OuterGroups(groups));
    }

    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::Exists(subq) | Self::InSubquery { subq, .. } => 1 + subq.subquery_depth(),
            Self::CombinatorSubquery { subplan, .. } => 1 + subplan.subquery_depth(),
            Self::ExprInSubquery { lhs, subq, .. } => {
                lhs.subquery_depth().max(1 + subq.subquery_depth())
            }
            Self::ExprCmp { lhs, rhs, .. } => lhs
                .subquery_depth()
                .max(rhs.as_ref().map_or(0, ScalarExpr::subquery_depth)),
            Self::AggCmp { agg, .. } => agg.subquery_depth(),
            Self::CoverageExt(c) => c.subquery_depth(),
            Self::Xor(nodes) => nodes.iter().map(Self::subquery_depth).max().unwrap_or(0),
            Self::And(l, r) | Self::Or(l, r) => l.subquery_depth().max(r.subquery_depth()),
            Self::Not(inner) | Self::TrimmedJoin { inner, .. } => inner.subquery_depth(),
            Self::Atom { .. } | Self::AlwaysTrue | Self::AlwaysFalse => 0,
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::AggCmp { .. } => true,
            Self::ExprCmp { lhs, rhs, .. } => {
                lhs.contains_agg() || rhs.as_ref().is_some_and(ScalarExpr::contains_agg)
            }
            Self::ExprInSubquery { lhs, .. } => lhs.contains_agg(),
            Self::CoverageExt(ext) => ext.contains_agg(),
            Self::Xor(nodes) => nodes.iter().any(Self::contains_agg),
            Self::And(l, r) | Self::Or(l, r) => l.contains_agg() || r.contains_agg(),
            Self::Not(inner) | Self::TrimmedJoin { inner, .. } => inner.contains_agg(),
            Self::Atom { .. }
            | Self::Exists(_)
            | Self::InSubquery { .. }
            | Self::CombinatorSubquery { .. }
            | Self::AlwaysTrue
            | Self::AlwaysFalse => false,
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::ExprCmp { lhs, rhs, .. } => {
                lhs.contains_json_object()
                    || rhs.as_ref().is_some_and(ScalarExpr::contains_json_object)
            }
            Self::AggCmp { agg, .. } => agg.contains_json_object(),
            Self::Exists(subq) | Self::InSubquery { subq, .. } => subq.contains_json_object(),
            Self::CombinatorSubquery { subplan, .. } => subplan.contains_json_object(),
            Self::ExprInSubquery { lhs, subq, .. } => {
                lhs.contains_json_object() || subq.contains_json_object()
            }
            Self::CoverageExt(ext) => ext.contains_json_object(),
            Self::Xor(nodes) => nodes.iter().any(Self::contains_json_object),
            Self::And(l, r) | Self::Or(l, r) => {
                l.contains_json_object() || r.contains_json_object()
            }
            Self::Not(inner) | Self::TrimmedJoin { inner, .. } => inner.contains_json_object(),
            Self::Atom { .. } | Self::AlwaysTrue | Self::AlwaysFalse => false,
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut impl GroupingColumns) {
        match self {
            Self::Atom { col_ref, .. }
            | Self::InSubquery { col_ref, .. }
            | Self::CombinatorSubquery { col_ref, .. } => {
                out.add_local(col_ref);
            }
            Self::ExprCmp { lhs, rhs, .. } => {
                lhs.collect_ungrouped_col_refs(out);
                if let Some(r) = rhs {
                    r.collect_ungrouped_col_refs(out);
                }
            }
            Self::ExprInSubquery { lhs, .. } => lhs.collect_ungrouped_col_refs(out),
            Self::CoverageExt(ext) => ext.collect_ungrouped_col_refs(out),
            Self::Xor(nodes) => nodes.iter().for_each(|n| n.collect_ungrouped_col_refs(out)),
            Self::And(l, r) | Self::Or(l, r) => {
                l.collect_ungrouped_col_refs(out);
                r.collect_ungrouped_col_refs(out);
            }
            Self::Not(inner) | Self::TrimmedJoin { inner, .. } => {
                inner.collect_ungrouped_col_refs(out)
            }
            Self::AggCmp { .. } | Self::Exists(_) | Self::AlwaysTrue | Self::AlwaysFalse => {}
        }
    }

    pub fn needs_simplify(&self) -> bool {
        match self {
            Self::Atom {
                lookup: Lookup::IntegerOverflow(overflow),
                ..
            } => !overflow.matches_all || !overflow.nullable,
            Self::Atom {
                lookup: Lookup::InList(vals),
                ..
            } => !vals.iter().any(|v| !v.is_null()),
            Self::Atom { .. } | Self::AlwaysTrue | Self::AlwaysFalse => false,
            Self::ExprCmp { lhs, rhs, .. } => {
                lhs.contains_agg() || rhs.as_ref().is_some_and(ScalarExpr::contains_agg)
            }
            Self::AggCmp { agg, .. } => agg.filter.is_some(),
            Self::Xor(nodes) => {
                nodes.is_empty()
                    || nodes.iter().any(|n| {
                        matches!(n, Self::AlwaysTrue | Self::AlwaysFalse) || n.needs_simplify()
                    })
            }
            Self::And(l, r) | Self::Or(l, r) => {
                matches!(**l, Self::AlwaysTrue | Self::AlwaysFalse)
                    || matches!(**r, Self::AlwaysTrue | Self::AlwaysFalse)
                    || l.needs_simplify()
                    || r.needs_simplify()
            }
            Self::Not(inner) | Self::TrimmedJoin { inner, .. } => {
                matches!(**inner, Self::AlwaysTrue | Self::AlwaysFalse) || inner.needs_simplify()
            }
            Self::Exists(subq) | Self::InSubquery { subq, .. } => {
                subq.is_trivially_empty()
                    || subq.filter.needs_simplify()
                    || subq.having.needs_simplify()
            }
            Self::CombinatorSubquery { .. }
            | Self::ExprInSubquery { .. }
            | Self::CoverageExt(_) => true,
        }
    }

    pub fn simplify(self) -> Self {
        self.simplify_for(None)
    }

    pub(crate) fn simplify_for(self, dialect: Option<Dialect>) -> Self {
        self.simplify_conditions(dialect, true)
    }

    pub(crate) fn simplify_for_aggregate(self, dialect: Option<Dialect>) -> Self {
        self.simplify_conditions(dialect, false)
    }

    fn simplify_conditions(self, dialect: Option<Dialect>, fold_exists: bool) -> Self {
        match self {
            Self::Atom {
                lookup: Lookup::IntegerOverflow(overflow),
                ..
            } if (!overflow.matches_all || !overflow.nullable)
                && (overflow.sqlite_value.is_none() || dialect == Some(Dialect::Postgres)) =>
            {
                if overflow.matches_all {
                    Self::AlwaysTrue
                } else {
                    Self::AlwaysFalse
                }
            }
            Self::Atom {
                lookup: Lookup::InList(ref vals),
                ..
            } if !vals.iter().any(|v| !v.is_null()) => Self::AlwaysFalse,
            Self::Atom { col_ref, lookup } => Self::Atom { col_ref, lookup },
            Self::ExprCmp {
                ref lhs, ref rhs, ..
            } if lhs.raises_empty_result(dialect)
                || rhs
                    .as_ref()
                    .is_some_and(|expr| expr.raises_empty_result(dialect)) =>
            {
                Self::AlwaysFalse
            }
            Self::AggCmp { ref agg, .. } if agg.raises_empty_result(dialect) => Self::AlwaysFalse,
            Self::ExprCmp { .. } | Self::AggCmp { .. } => self,
            Self::Exists(subq) => {
                if fold_exists && subq.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::Exists(subq)
                }
            }
            Self::InSubquery { col_ref, outer_joins, subq } => {
                if subq.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::InSubquery { col_ref, outer_joins, subq }
                }
            }
            Self::CombinatorSubquery { col_ref, subplan } => {
                if subplan.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::CombinatorSubquery { col_ref, subplan }
                }
            }
            Self::ExprInSubquery {
                lhs,
                subq,
                guard_lhs_null,
            } => {
                if lhs.raises_empty_result(dialect) || subq.is_statically_empty() {
                    Self::AlwaysFalse
                } else {
                    Self::ExprInSubquery {
                        lhs,
                        subq,
                        guard_lhs_null,
                    }
                }
            }
            Self::CoverageExt(ext) if ext.raises_empty_result(dialect) => Self::AlwaysFalse,
            Self::CoverageExt(ext) => crate::coverage_ext::simplify_coverage_ext_filter(*ext),
            Self::And(left, right) => {
                let l = left.simplify_conditions(dialect, fold_exists);
                let r = right.simplify_conditions(dialect, fold_exists);
                match (l, r) {
                    (Self::AlwaysFalse, _) | (_, Self::AlwaysFalse) => Self::AlwaysFalse,
                    (Self::AlwaysTrue, x) | (x, Self::AlwaysTrue) => x,
                    (a, b) => Self::And(Box::new(a), Box::new(b)),
                }
            }
            Self::Or(left, right) => {
                let l = left.simplify_conditions(dialect, fold_exists);
                let r = right.simplify_conditions(dialect, fold_exists);
                match (l, r) {
                    (Self::AlwaysTrue, _) | (_, Self::AlwaysTrue) => Self::AlwaysTrue,
                    (Self::AlwaysFalse, x) | (x, Self::AlwaysFalse) => x,
                    (a, b) => Self::Or(Box::new(a), Box::new(b)),
                }
            }
            Self::TrimmedJoin {
                key,
                is_null,
                inner,
            } => match inner.simplify_conditions(dialect, fold_exists) {
                constant @ (Self::AlwaysTrue | Self::AlwaysFalse) => constant,
                other => Self::TrimmedJoin {
                    key,
                    is_null,
                    inner: Box::new(other),
                },
            },
            Self::Xor(nodes) => {
                let mut terms = Vec::with_capacity(nodes.len());
                let mut odd = false;
                for node in nodes {
                    match node.simplify_conditions(dialect, fold_exists) {
                        Self::AlwaysFalse => {}
                        Self::AlwaysTrue => odd = !odd,
                        term => terms.push(term),
                    }
                }
                if terms.is_empty() {
                    return if odd {
                        Self::AlwaysTrue
                    } else {
                        Self::AlwaysFalse
                    };
                }
                if odd {
                    terms.push(Self::AlwaysTrue);
                }
                Self::Xor(terms)
            }
            Self::Not(inner) => match inner.simplify_conditions(dialect, fold_exists) {
                Self::AlwaysFalse => Self::AlwaysTrue,
                Self::AlwaysTrue => Self::AlwaysFalse,
                other => Self::Not(Box::new(other)),
            },
            Self::AlwaysTrue => Self::AlwaysTrue,
            Self::AlwaysFalse => Self::AlwaysFalse,
        }
    }

    pub fn retain_trimmed_joins(&mut self, keep: &mut impl FnMut(&str) -> bool) {
        match self {
            Self::TrimmedJoin { key, inner, .. } => {
                inner.retain_trimmed_joins(keep);
                if !keep(key) {
                    *self = std::mem::replace(inner.as_mut(), Self::AlwaysTrue);
                }
            }
            Self::Not(inner) => inner.retain_trimmed_joins(keep),
            Self::Xor(nodes) => nodes.iter_mut().for_each(|n| n.retain_trimmed_joins(keep)),
            Self::And(left, right) | Self::Or(left, right) => {
                left.retain_trimmed_joins(keep);
                right.retain_trimmed_joins(keep);
            }
            _ => {}
        }
    }

    #[cfg(any(feature = "python", test))]
    pub(crate) fn visit_trimmed_joins(&self, visit: &mut impl FnMut(&str)) {
        match self {
            Self::TrimmedJoin { key, inner, .. } => {
                visit(key);
                inner.visit_trimmed_joins(visit);
            }
            Self::Not(inner) => inner.visit_trimmed_joins(visit),
            Self::Xor(nodes) => nodes.iter().for_each(|n| n.visit_trimmed_joins(visit)),
            Self::And(left, right) | Self::Or(left, right) => {
                left.visit_trimmed_joins(visit);
                right.visit_trimmed_joins(visit);
            }
            _ => {}
        }
    }

    #[cfg(any(feature = "python", test))]
    pub(crate) fn has_trimmed_join(&self, name: &str) -> bool {
        let mut found = false;
        self.visit_trimmed_joins(&mut |key| found |= key == name);
        found
    }

    pub fn join_strict(&self, fk_name: &str) -> bool {
        self.requires_join(fk_name, &[], false)
    }

    pub(crate) fn requires_join(&self, fk_name: &str, joins: &[JoinSpec], negated: bool) -> bool {
        let uses = |key: &str| join_path_contains(joins, key, fk_name);
        let uses_col = |col: &ColRef| col.join_key.as_deref().is_some_and(uses);
        match self {
            Self::TrimmedJoin {
                key,
                is_null,
                inner,
            } => {
                (*is_null == Some(negated) && uses(key))
                    || inner.requires_join(fk_name, joins, negated)
            }
            Self::Not(inner) => inner.requires_join(fk_name, joins, !negated),
            Self::Xor(nodes) => {
                !negated && nodes.iter().all(|n| n.requires_join(fk_name, joins, false))
            }
            Self::And(left, right) | Self::Or(left, right) => {
                if matches!(self, Self::And(..)) != negated {
                    left.requires_join(fk_name, joins, negated)
                        || right.requires_join(fk_name, joins, negated)
                } else {
                    left.requires_join(fk_name, joins, negated)
                        && right.requires_join(fk_name, joins, negated)
                }
            }
            Self::Atom { col_ref, lookup } => {
                uses_col(col_ref)
                    && if negated {
                        matches!(lookup, Lookup::IsNull(true))
                    } else {
                        lookup.rejects_null()
                    }
            }
            Self::ExprCmp { lhs, op, rhs, .. } => {
                matches!(op, ExprCmpOp::IsNull(true)) == negated
                    && (matches!(lhs, ScalarExpr::Col(col) if uses_col(col))
                        || matches!(rhs, Some(ScalarExpr::Col(col)) if uses_col(col)))
            }
            _ if negated => false,
            Self::InSubquery { col_ref, outer_joins, .. } => {
                uses_col(col_ref) || outer_joins.iter().any(|key| uses(key))
            }
            Self::CombinatorSubquery { col_ref, .. } => uses_col(col_ref),
            Self::ExprInSubquery {
                lhs: ScalarExpr::Col(col_ref),
                ..
            } => uses_col(col_ref),
            Self::CoverageExt(ext) => {
                crate::coverage_ext::coverage_ext_filter_join_strict(ext, fk_name)
                    || joins.iter().any(|j| {
                        j.parent_join_key.is_some()
                            && uses(&j.fk_name)
                            && crate::coverage_ext::coverage_ext_filter_join_strict(ext, &j.fk_name)
                    })
            }
            _ => false,
        }
    }
}

fn join_path_contains<'a>(joins: &'a [JoinSpec], mut key: &'a str, ancestor: &str) -> bool {
    if key == ancestor {
        return true;
    }
    for join in joins.iter().rev() {
        if join.fk_name == key {
            let Some(parent) = join.parent_join_key.as_deref() else {
                return false;
            };
            if parent == ancestor {
                return true;
            }
            key = parent;
        }
    }
    key.strip_prefix(ancestor)
        .is_some_and(|tail| tail.starts_with("__"))
}

pub fn resolve_join_kinds(
    joins: &[JoinSpec],
    simplified_filter: &FilterNode,
) -> Vec<(JoinSpec, JoinKind)> {
    let n = joins.len();
    if n == 0 {
        return Vec::new();
    }
    // Top-down LEFT OUTER propagation: a LEFT OUTER parent forces non-strict children LEFT OUTER.
    let mut resolved: Vec<(JoinSpec, JoinKind)> = Vec::with_capacity(n);
    for spec in joins {
        let kind = if simplified_filter.requires_join(&spec.fk_name, joins, false) {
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

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DistinctOnTarget {
    Col(ColRef),
    Alias(String),
}

#[derive(Debug, Clone, PartialEq)]
pub enum OrderTarget {
    Col(ColRef),
    FixedCol(ColRef),
    Expr(ScalarExpr),
    Alias(String),
    Agg(AggSpec),
}

#[derive(Debug, Clone, PartialEq)]
pub struct OrderTerm {
    pub target: OrderTarget,
    pub descending: bool,
    pub nulls_first: Option<bool>,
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

pub fn rename_col_ref(col_ref: &mut ColRef, remap: &HashMap<String, String>) {
    if let Some(jk) = &mut col_ref.join_key
        && let Some(new_jk) = remap.get(jk.as_str())
    {
        *jk = new_jk.clone();
    }
}

pub fn rename_join_keys_in_join_spec(spec: &mut JoinSpec, remap: &HashMap<String, String>) {
    if let Some(new_fk) = remap.get(&spec.fk_name) {
        spec.fk_name = new_fk.clone();
    }
    if let Some(parent_jk) = &mut spec.parent_join_key
        && let Some(new_parent) = remap.get(parent_jk.as_str())
    {
        *parent_jk = new_parent.clone();
    }
    if let Some(extra_on) = &mut spec.extra_on {
        rename_join_keys_in_filter(extra_on, remap, 0);
    }
}

pub fn rename_join_keys_in_subquery(
    subq: &mut SubqueryPlan,
    remap: &HashMap<String, String>,
    subq_depth: usize,
) {
    for join in &mut subq.joins {
        if let Some(extra_on) = &mut join.extra_on {
            rename_join_keys_in_filter(extra_on, remap, subq_depth);
        }
    }
    for item in &mut subq.select_items {
        match item {
            SelectItem::Col(_) => {}
            SelectItem::Expr { expr, .. } => {
                rename_join_keys_in_scalar(expr, remap, subq_depth);
            }
            SelectItem::Agg(agg) => {
                rename_join_keys_in_agg(agg, remap, subq_depth);
            }
        }
    }
    rename_join_keys_in_filter(&mut subq.filter, remap, subq_depth);
    for term in &mut subq.group_by {
        if let GroupByTerm::Expr(expr) = term {
            rename_join_keys_in_scalar(expr, remap, subq_depth);
        }
    }
    rename_join_keys_in_filter(&mut subq.having, remap, subq_depth);
    for term in &mut subq.order_by {
        match &mut term.target {
            OrderTarget::Expr(expr) => rename_join_keys_in_scalar(expr, remap, subq_depth),
            OrderTarget::Agg(agg) => rename_join_keys_in_agg(agg, remap, subq_depth),
            OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
        }
    }
}

pub fn rename_join_keys_in_scalar(
    expr: &mut ScalarExpr,
    remap: &HashMap<String, String>,
    subq_depth: usize,
) {
    match expr {
        ScalarExpr::Col(col_ref) | ScalarExpr::JsonExtract { col_ref, .. } => {
            if subq_depth == 0 {
                rename_col_ref(col_ref, remap);
            }
        }
        ScalarExpr::OuterCol { col_ref, depth } => {
            if subq_depth > 0 && *depth == subq_depth {
                rename_col_ref(col_ref, remap);
            }
        }
        ScalarExpr::OuterExpr { expr: inner, depth } => {
            if subq_depth > 0 && *depth == subq_depth {
                rename_join_keys_in_scalar(inner, remap, 0);
            }
        }
        ScalarExpr::Lit(_) => {}
        ScalarExpr::BinOp { left, right, .. } => {
            rename_join_keys_in_scalar(left, remap, subq_depth);
            rename_join_keys_in_scalar(right, remap, subq_depth);
        }
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => {
            for arg in args {
                rename_join_keys_in_scalar(arg, remap, subq_depth);
            }
        }
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg)
        | ScalarExpr::Unaliased(arg) => {
            rename_join_keys_in_scalar(arg, remap, subq_depth);
        }
        ScalarExpr::NullIf { a, b } => {
            rename_join_keys_in_scalar(a, remap, subq_depth);
            rename_join_keys_in_scalar(b, remap, subq_depth);
        }
        ScalarExpr::Case { branches, default } => {
            for (cond, res) in branches {
                rename_join_keys_in_filter(cond, remap, subq_depth);
                rename_join_keys_in_scalar(res, remap, subq_depth);
            }
            rename_join_keys_in_scalar(default, remap, subq_depth);
        }
        ScalarExpr::Subquery(subq) | ScalarExpr::Exists(subq) => {
            rename_join_keys_in_subquery(subq, remap, subq_depth + 1);
        }
        ScalarExpr::Window(spec) => {
            crate::windows::visit_window_mut(
                spec,
                &mut |e| rename_join_keys_in_scalar(e, remap, subq_depth),
                &mut |a| rename_join_keys_in_agg(a, remap, subq_depth),
            );
        }
        ScalarExpr::ExtFunc(func) => {
            crate::windows::visit_ext_func_mut(func, &mut |e| {
                rename_join_keys_in_scalar(e, remap, subq_depth)
            });
        }
        ScalarExpr::CoverageExt(ext) => {
            crate::coverage_ext::visit_coverage_ext_expr_mut(
                ext,
                &mut |e| rename_join_keys_in_scalar(e, remap, subq_depth),
                &mut |f| rename_join_keys_in_filter(f, remap, subq_depth),
            );
        }
        ScalarExpr::Agg(agg) => {
            rename_join_keys_in_agg(agg, remap, subq_depth);
        }
        ScalarExpr::JsonObject(pairs) => {
            for (_, val) in pairs {
                rename_join_keys_in_scalar(val, remap, subq_depth);
            }
        }
    }
}

pub fn rename_join_keys_in_agg(
    agg: &mut AggSpec,
    remap: &HashMap<String, String>,
    subq_depth: usize,
) {
    match &mut agg.func {
        AggFunc::CountStar => {}
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => {
            rename_join_keys_in_scalar(expr, remap, subq_depth);
        }
        AggFunc::BoolAnd(expr)
        | AggFunc::BoolOr(expr)
        | AggFunc::BitAnd(expr)
        | AggFunc::BitOr(expr)
        | AggFunc::BitXor(expr) => {
            rename_join_keys_in_scalar(expr, remap, subq_depth);
        }
        AggFunc::StringAgg {
            expr,
            delimiter,
            order_by,
            ..
        } => {
            rename_join_keys_in_scalar(expr, remap, subq_depth);
            rename_join_keys_in_scalar(delimiter, remap, subq_depth);
            if subq_depth == 0 {
                rename_join_keys_in_order_terms(order_by, remap);
            }
        }
        AggFunc::ArrayAgg { expr, order_by, .. } | AggFunc::JSONBAgg { expr, order_by, .. } => {
            rename_join_keys_in_scalar(expr, remap, subq_depth);
            if subq_depth == 0 {
                rename_join_keys_in_order_terms(order_by, remap);
            }
        }
    }
    if let Some(flt) = &mut agg.filter {
        rename_join_keys_in_filter(flt, remap, subq_depth);
    }
}

pub fn rename_join_keys_in_filter(
    node: &mut FilterNode,
    remap: &HashMap<String, String>,
    subq_depth: usize,
) {
    match node {
        FilterNode::Atom { col_ref, .. } => {
            if subq_depth == 0 {
                rename_col_ref(col_ref, remap);
            }
        }
        FilterNode::ExprCmp { lhs, rhs, .. } => {
            rename_join_keys_in_scalar(lhs, remap, subq_depth);
            if let Some(r) = rhs {
                rename_join_keys_in_scalar(r, remap, subq_depth);
            }
        }
        FilterNode::AggCmp { agg, .. } => {
            rename_join_keys_in_agg(agg, remap, subq_depth);
        }
        FilterNode::Exists(subq) => {
            rename_join_keys_in_subquery(subq, remap, subq_depth + 1);
        }
        FilterNode::InSubquery { col_ref, outer_joins, subq } => {
            if subq_depth == 0 {
                rename_col_ref(col_ref, remap);
                for key in outer_joins {
                    if let Some(new_key) = remap.get(key) {
                        *key = new_key.clone();
                    }
                }
            }
            rename_join_keys_in_subquery(subq, remap, subq_depth + 1);
        }
        FilterNode::CombinatorSubquery { col_ref, .. } => {
            if subq_depth == 0 {
                rename_col_ref(col_ref, remap);
            }
        }
        FilterNode::ExprInSubquery { lhs, subq, .. } => {
            rename_join_keys_in_scalar(lhs, remap, subq_depth);
            rename_join_keys_in_subquery(subq, remap, subq_depth + 1);
        }
        FilterNode::CoverageExt(ext) => {
            if subq_depth == 0 {
                match ext.as_mut() {
                    crate::coverage_ext::CoverageExtFilter::JsonLookup { col_ref, .. }
                    | crate::coverage_ext::CoverageExtFilter::PgArrayLookup { col_ref, .. } => {
                        rename_col_ref(col_ref, remap);
                    }
                    crate::coverage_ext::CoverageExtFilter::TupleCmp { lhs_cols, .. }
                    | crate::coverage_ext::CoverageExtFilter::TupleIn { lhs_cols, .. } => {
                        for col_ref in lhs_cols {
                            rename_col_ref(col_ref, remap);
                        }
                    }
                    _ => {}
                }
            }
            crate::coverage_ext::visit_coverage_ext_filter_mut(
                ext,
                &mut |e| rename_join_keys_in_scalar(e, remap, subq_depth),
                &mut |a| rename_join_keys_in_agg(a, remap, subq_depth),
                &mut |_| {},
            );
        }
        FilterNode::Xor(nodes) => {
            for node in nodes {
                rename_join_keys_in_filter(node, remap, subq_depth);
            }
        }
        FilterNode::And(left, right) | FilterNode::Or(left, right) => {
            rename_join_keys_in_filter(left, remap, subq_depth);
            rename_join_keys_in_filter(right, remap, subq_depth);
        }
        FilterNode::TrimmedJoin { key, inner, .. } => {
            if subq_depth == 0
                && let Some(new_key) = remap.get(key)
            {
                key.clone_from(new_key);
            }
            rename_join_keys_in_filter(inner, remap, subq_depth);
        }
        FilterNode::Not(inner) => {
            rename_join_keys_in_filter(inner, remap, subq_depth);
        }
        FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => {}
    }
}

pub fn rename_join_keys_in_order_terms(
    terms: &mut [OrderTerm],
    remap: &HashMap<String, String>,
) {
    for term in terms {
        match &mut term.target {
            OrderTarget::Col(cref) | OrderTarget::FixedCol(cref) => rename_col_ref(cref, remap),
            OrderTarget::Expr(expr) => rename_join_keys_in_scalar(expr, remap, 0),
            OrderTarget::Agg(agg) => rename_join_keys_in_agg(agg, remap, 0),
            OrderTarget::Alias(_) => {}
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BitwiseOp {
    And,
    Or,
    Xor,
}

impl BitwiseOp {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "and" | "AND" | "&" => Some(Self::And),
            "or" | "OR" | "|" => Some(Self::Or),
            "xor" | "XOR" | "^" => Some(Self::Xor),
            _ => None,
        }
    }
}

pub fn combine_filters(lhs: FilterNode, rhs: FilterNode, op: BitwiseOp) -> FilterNode {
    match op {
        BitwiseOp::And => match (lhs, rhs) {
            (FilterNode::AlwaysFalse, _) | (_, FilterNode::AlwaysFalse) => FilterNode::AlwaysFalse,
            (FilterNode::AlwaysTrue, r) => r,
            (l, FilterNode::AlwaysTrue) => l,
            (l, r) => FilterNode::And(Box::new(l), Box::new(r)),
        },
        BitwiseOp::Or => match (lhs, rhs) {
            (FilterNode::AlwaysTrue, _) | (_, FilterNode::AlwaysTrue) => FilterNode::AlwaysTrue,
            (FilterNode::AlwaysFalse, r) => r,
            (l, FilterNode::AlwaysFalse) => l,
            (l, r) => FilterNode::Or(Box::new(l), Box::new(r)),
        },
        BitwiseOp::Xor => {
            let l = lhs.simplify();
            let r = rhs.simplify();
            match (l, r) {
                (FilterNode::AlwaysFalse, x) | (x, FilterNode::AlwaysFalse) => x,
                (FilterNode::AlwaysTrue, FilterNode::AlwaysTrue) => FilterNode::AlwaysFalse,
                (FilterNode::Xor(mut terms), FilterNode::Xor(other)) => {
                    terms.extend(other);
                    FilterNode::Xor(terms)
                }
                (FilterNode::Xor(mut terms), other) => {
                    terms.push(other);
                    FilterNode::Xor(terms)
                }
                (other, FilterNode::Xor(mut terms)) => {
                    terms.insert(0, other);
                    FilterNode::Xor(terms)
                }
                (a, b) => FilterNode::Xor(vec![a, b]),
            }
        }
    }
}

pub struct CombinedJoins {
    pub joins: Vec<JoinSpec>,
    pub rhs_remap: HashMap<String, String>,
    pub promoted_keys: Vec<String>,
}

fn joins_match_edge(a: &JoinSpec, b: &JoinSpec, b_parent: Option<&str>) -> bool {
    a.parent_join_key.as_deref() == b_parent
        && a.fk_col == b.fk_col
        && a.target_table == b.target_table
        && a.target_pk_col == b.target_pk_col
        && a.extra_on == b.extra_on
        && (a.extra_on.is_none()
            || (a.fk_name == b.fk_name && b.parent_join_key.as_deref() == b_parent))
}

pub fn combine_joins(
    lhs_joins: &[JoinSpec],
    lhs_filter: &FilterNode,
    rhs_joins: &[JoinSpec],
    rhs_filter: &FilterNode,
    op: BitwiseOp,
    lhs_mv_keys: &std::collections::HashSet<String>,
    rhs_mv_keys: &std::collections::HashSet<String>,
) -> CombinedJoins {
    use std::collections::HashSet;

    let mut combined: Vec<JoinSpec> = lhs_joins.to_vec();
    let mut existing_keys: HashSet<String> = combined.iter().map(|j| j.fk_name.clone()).collect();
    let mut rhs_remap: HashMap<String, String> = HashMap::new();
    let mut promoted_keys: Vec<String> = Vec::new();
    let mut split_counter: usize = 1;

    let alloc_fresh_key = |base: &str, used: &mut HashSet<String>, counter: &mut usize| -> String {
        loop {
            let cand = format!("{base}#c{}", *counter);
            *counter += 1;
            if !used.contains(&cand) {
                used.insert(cand.clone());
                return cand;
            }
        }
    };

    match op {
        BitwiseOp::And => {
            let mut remapped_or_split_parents: HashSet<String> = HashSet::new();
            for rj in rhs_joins {
                let rj_is_mv = rhs_mv_keys.contains(&rj.fk_name);
                let parent_split = rj
                    .parent_join_key
                    .as_ref()
                    .is_some_and(|p| remapped_or_split_parents.contains(p));
                let eff_parent = rj
                    .parent_join_key
                    .as_ref()
                    .map(|p| rhs_remap.get(p).cloned().unwrap_or_else(|| p.clone()));

                let can_reuse = !rj_is_mv
                    && !parent_split
                    && combined.iter().any(|lj| {
                        lj.fk_name == rj.fk_name
                            && !lhs_mv_keys.contains(&lj.fk_name)
                            && joins_match_edge(lj, rj, eff_parent.as_deref())
                    });

                if can_reuse {
                    continue;
                }

                let target_key = if existing_keys.contains(&rj.fk_name) {
                    let fresh = alloc_fresh_key(&rj.fk_name, &mut existing_keys, &mut split_counter);
                    rhs_remap.insert(rj.fk_name.clone(), fresh.clone());
                    remapped_or_split_parents.insert(rj.fk_name.clone());
                    fresh
                } else {
                    existing_keys.insert(rj.fk_name.clone());
                    if rj_is_mv {
                        remapped_or_split_parents.insert(rj.fk_name.clone());
                    }
                    rj.fk_name.clone()
                };

                let mut cloned = rj.clone();
                cloned.fk_name = target_key;
                cloned.parent_join_key = eff_parent;
                if let Some(extra_on) = &mut cloned.extra_on {
                    rename_join_keys_in_filter(extra_on, &rhs_remap, 0);
                }
                cloned.target_alias = format!("j{}", combined.len() + 1);
                combined.push(cloned);
            }
        }
        BitwiseOp::Or | BitwiseOp::Xor => {
            let lhs_simp = lhs_filter.clone().simplify();
            let rhs_simp = rhs_filter.clone().simplify();
            let lhs_resolved = resolve_join_kinds(lhs_joins, &lhs_simp);
            let rhs_resolved = resolve_join_kinds(rhs_joins, &rhs_simp);

            let lhs_inner: HashSet<String> = lhs_resolved
                .iter()
                .filter(|(_, k)| matches!(k, JoinKind::Inner))
                .map(|(s, _)| s.fk_name.clone())
                .collect();
            let rhs_inner: HashSet<String> = rhs_resolved
                .iter()
                .filter(|(_, k)| matches!(k, JoinKind::Inner))
                .map(|(s, _)| s.fk_name.clone())
                .collect();

            let mut reusable_lhs: HashSet<String> =
                lhs_joins.iter().map(|j| j.fk_name.clone()).collect();
            let mut rhs_inner_reused_in_lhs: HashSet<String> = HashSet::new();

            for rj in rhs_joins {
                let eff_parent = rj
                    .parent_join_key
                    .as_ref()
                    .map(|p| rhs_remap.get(p).cloned().unwrap_or_else(|| p.clone()));
                let reuse_match = combined.iter().rev().find(|lj| {
                    reusable_lhs.contains(&lj.fk_name)
                        && joins_match_edge(lj, rj, eff_parent.as_deref())
                });

                if let Some(matched) = reuse_match {
                    let matched_key = matched.fk_name.clone();
                    reusable_lhs.remove(&matched_key);
                    if matched_key != rj.fk_name {
                        rhs_remap.insert(rj.fk_name.clone(), matched_key.clone());
                    }
                    if rhs_inner.contains(&rj.fk_name) {
                        rhs_inner_reused_in_lhs.insert(matched_key);
                    }
                    continue;
                }

                let target_key = if existing_keys.contains(&rj.fk_name) {
                    let fresh = alloc_fresh_key(&rj.fk_name, &mut existing_keys, &mut split_counter);
                    rhs_remap.insert(rj.fk_name.clone(), fresh.clone());
                    fresh
                } else {
                    existing_keys.insert(rj.fk_name.clone());
                    rj.fk_name.clone()
                };

                let mut cloned = rj.clone();
                cloned.fk_name = target_key;
                cloned.parent_join_key = eff_parent;
                if let Some(extra_on) = &mut cloned.extra_on {
                    rename_join_keys_in_filter(extra_on, &rhs_remap, 0);
                }
                cloned.target_alias = format!("j{}", combined.len() + 1);
                combined.push(cloned);
            }

            for spec in &mut combined {
                let inner_both = lhs_inner.contains(&spec.fk_name)
                    && rhs_inner_reused_in_lhs.contains(&spec.fk_name);
                let parent_is_outer = spec
                    .parent_join_key
                    .as_ref()
                    .is_some_and(|parent| promoted_keys.contains(parent));
                if !inner_both && (spec.fk_nullable || parent_is_outer) {
                    spec.fk_nullable = true;
                    promoted_keys.push(spec.fk_name.clone());
                }
            }
        }
    }

    CombinedJoins {
        joins: combined,
        rhs_remap,
        promoted_keys,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn having_groups_each_outer_reference_once_outside_aggregates() {
        let quota = ScalarExpr::OuterCol {
            col_ref: ColRef::base("quota"),
            depth: 1,
        };
        let total = ScalarExpr::Agg(Box::new(AggSpec {
            alias: "total".into(),
            func: AggFunc::Sum(ScalarExpr::OuterCol {
                col_ref: ColRef::base("amount"),
                depth: 1,
            }),
            default_val: None,
            filter: None,
        }));
        let condition = FilterNode::ExprCmp {
            lhs: total.clone(),
            op: ExprCmpOp::Lt,
            rhs: Some(ScalarExpr::BinOp {
                op: ArithOp::Add,
                left: Box::new(quota.clone()),
                right: Box::new(total),
            }),
            guard_rhs_null: false,
            guard_lhs_null: false,
        };
        let having = FilterNode::And(Box::new(condition.clone()), Box::new(condition));
        let id = GroupByTerm::Col(ColRef::base("id"));
        let mut groups = vec![id.clone()];
        having.add_outer_having_groups(&mut groups);
        assert_eq!(groups, vec![id, GroupByTerm::Expr(quota)]);
    }

    #[test]
    fn rename_join_keys_updates_specs_filters_subqueries_and_preserves_inner_cols() {
        let mut remap = HashMap::new();
        remap.insert("items".to_string(), "items#1".to_string());
        remap.insert("items__category".to_string(), "items__category#1".to_string());

        let mut j_items = JoinSpec {
            fk_name: "items".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "items".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "author_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        let mut j_cat = JoinSpec {
            fk_name: "items__category".to_string(),
            parent_join_key: Some("items".to_string()),
            fk_col: "category_id".to_string(),
            target_table: "categories".to_string(),
            target_alias: "j2".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        rename_join_keys_in_join_spec(&mut j_items, &remap);
        rename_join_keys_in_join_spec(&mut j_cat, &remap);
        assert_eq!(j_items.fk_name, "items#1");
        assert_eq!(j_items.target_alias, "j1");
        assert_eq!(j_cat.fk_name, "items__category#1");
        assert_eq!(j_cat.parent_join_key.as_deref(), Some("items#1"));

        let inner_schema = TableSchema {
            table: "notes".to_string(),
            nullable_by_col: HashMap::new(),
            default_columns: vec!["id".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };
        let subq = SubqueryPlan {
            schema: inner_schema,
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::ExprCmp {
                lhs: ScalarExpr::Col(ColRef::joined("items", "id")),
                op: ExprCmpOp::Eq,
                rhs: Some(ScalarExpr::OuterCol {
                    col_ref: ColRef::joined("items", "id"),
                    depth: 1,
                }),
                guard_lhs_null: false,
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

        let mut flt = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items__category", "code"),
                lookup: Lookup::Exact(SqlParam::Str("c1".to_string())),
            }),
            Box::new(FilterNode::Exists(Box::new(subq))),
        );
        rename_join_keys_in_filter(&mut flt, &remap, 0);

        match flt {
            FilterNode::And(left, right) => {
                match *left {
                    FilterNode::Atom { col_ref, .. } => {
                        assert_eq!(col_ref.join_key.as_deref(), Some("items__category#1"));
                    }
                    other => panic!("expected atom, got {other:?}"),
                }
                match *right {
                    FilterNode::Exists(sq) => match sq.filter {
                        FilterNode::ExprCmp { lhs, rhs, .. } => {
                            assert_eq!(lhs, ScalarExpr::Col(ColRef::joined("items", "id")));
                            assert_eq!(
                                rhs,
                                Some(ScalarExpr::OuterCol {
                                    col_ref: ColRef::joined("items#1", "id"),
                                    depth: 1,
                                })
                            );
                        }
                        other => panic!("expected expr_cmp, got {other:?}"),
                    },
                    other => panic!("expected exists, got {other:?}"),
                }
            }
            other => panic!("expected and, got {other:?}"),
        }
    }

    #[test]
    fn trimmed_join_preserves_alias_requirements_without_rewriting_local_columns() {
        let predicate = |is_null| FilterNode::TrimmedJoin {
            key: "user".into(),
            is_null: Some(is_null),
            inner: Box::new(FilterNode::Atom {
                col_ref: ColRef::base("tenant_id"),
                lookup: Lookup::IsNull(is_null),
            }),
        };
        let mut filter = predicate(false);
        assert!(filter.join_strict("user"));
        assert!(!predicate(true).join_strict("user"));
        assert!(FilterNode::Not(Box::new(predicate(true))).join_strict("user"));
        assert!(!FilterNode::Not(Box::new(predicate(false))).join_strict("user"));
        let aliases = HashMap::from([("user".into(), "user#1".into())]);
        rename_join_keys_in_filter(&mut filter, &aliases, 0);
        assert!(!filter.join_strict("user"));
        assert!(filter.join_strict("user#1"));
        let mut columns = Vec::new();
        filter.collect_ungrouped_col_refs(&mut columns);
        assert_eq!(columns, vec![ColRef::base("tenant_id")]);
        let other = predicate(false);
        let either = FilterNode::Or(Box::new(filter.clone()), Box::new(other.clone()));
        assert!(!either.join_strict("user#1"));
        let both = FilterNode::And(Box::new(filter), Box::new(other));
        assert!(both.join_strict("user#1"));
    }

    #[test]
    fn disjunction_requires_the_parent_shared_by_both_paths() {
        let key = FilterNode::TrimmedJoin {
            key: "user".into(),
            is_null: Some(false),
            inner: Box::new(FilterNode::Atom {
                col_ref: ColRef::base("user_id"),
                lookup: Lookup::Exact(SqlParam::Int(4)),
            }),
        };
        let child = FilterNode::ExprCmp {
            lhs: ScalarExpr::Col(ColRef::base("n")),
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Col(ColRef::joined("user__person", "score"))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        };
        let either = FilterNode::Or(Box::new(key), Box::new(child));
        assert!(either.join_strict("user"));
        assert!(!either.join_strict("user__person"));
        assert!(!either.join_strict("user#1"));
        let trimmed = FilterNode::TrimmedJoin {
            key: "user__person".into(),
            is_null: None,
            inner: Box::new(either),
        };
        assert!(trimmed.has_trimmed_join("user__person"));
        assert!(!trimmed.join_strict("user__person"));
        assert!(!FilterNode::Not(Box::new(trimmed)).join_strict("user__person"));
    }

    #[test]
    fn resolve_join_kinds_promotes_split_mv_aliases_independently() {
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
        let flt = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items#1", "name"),
                lookup: Lookup::Exact(SqlParam::Str("a".to_string())),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::joined("items", "score"),
                lookup: Lookup::IsNull(true),
            }),
        );
        let resolved = resolve_join_kinds(&[j1, j2], &flt);
        assert_eq!(resolved[0].1, JoinKind::Inner);
        assert_eq!(resolved[1].1, JoinKind::LeftOuter);
    }

    #[test]
    fn functions_catch_empty_counts_but_arithmetic_propagates_them() {
        let count = |filter| {
            ScalarExpr::Agg(Box::new(AggSpec {
                alias: "n".into(),
                func: AggFunc::CountStar,
                default_val: None,
                filter,
            }))
        };
        let empty = count(Some(Box::new(FilterNode::AlwaysFalse)));
        let add = |arg| ScalarExpr::BinOp {
            left: Box::new(arg),
            op: ArithOp::Add,
            right: Box::new(ScalarExpr::Lit(SqlParam::Int(1))),
        };
        for dialect in [Dialect::Postgres, Dialect::Sqlite] {
            let mut direct = ScalarExpr::Coalesce(vec![empty.clone(), count(None)]);
            assert_eq!(
                direct.fold_empty_aggregates(dialect),
                AggregateState::Active
            );
            assert_eq!(
                direct,
                ScalarExpr::Coalesce(vec![ScalarExpr::Lit(SqlParam::Int(0)), count(None)])
            );
            let mut nested = ScalarExpr::Coalesce(vec![add(empty.clone()), count(None)]);
            assert_eq!(
                nested.fold_empty_aggregates(dialect),
                AggregateState::EmptyResult
            );
        }
    }

    #[test]
    fn empty_aggregate_predicates_fold_before_negation() {
        let mut agg = AggSpec {
            alias: "total".into(),
            func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("price"))),
            default_val: None,
            filter: Some(Box::new(FilterNode::Atom {
                col_ref: ColRef::base("id"),
                lookup: Lookup::InList(vec![SqlParam::Null]),
            })),
        };
        let predicate = |agg: &AggSpec| FilterNode::AggCmp {
            agg: agg.clone(),
            op: ExprCmpOp::IsNull(true),
            rhs: None,
        };
        let empty = predicate(&agg);
        assert!(empty.needs_simplify());
        assert_eq!(empty.clone().simplify(), FilterNode::AlwaysFalse);
        assert_eq!(
            FilterNode::Not(Box::new(empty)).simplify(),
            FilterNode::AlwaysTrue
        );
        agg.default_val = Some(SqlParam::Int(1));
        assert_eq!(predicate(&agg).simplify(), predicate(&agg));
    }

    #[test]
    fn needs_simplify_false_implies_simplify_is_identity() {
        let atom_eq = FilterNode::Atom {
            col_ref: ColRef::base("id"),
            lookup: Lookup::Exact(SqlParam::Int(7)),
        };
        let atom_in_nonempty = FilterNode::Atom {
            col_ref: ColRef::base("id"),
            lookup: Lookup::InList(vec![SqlParam::Int(1), SqlParam::Null]),
        };
        let atom_in_empty = FilterNode::Atom {
            col_ref: ColRef::base("id"),
            lookup: Lookup::InList(vec![]),
        };
        let atom_in_only_null = FilterNode::Atom {
            col_ref: ColRef::base("id"),
            lookup: Lookup::InList(vec![SqlParam::Null]),
        };
        let cases = vec![
            FilterNode::AlwaysTrue,
            FilterNode::AlwaysFalse,
            atom_eq.clone(),
            atom_in_nonempty.clone(),
            atom_in_empty.clone(),
            atom_in_only_null.clone(),
            FilterNode::And(Box::new(atom_eq.clone()), Box::new(atom_in_nonempty.clone())),
            FilterNode::Or(Box::new(atom_eq.clone()), Box::new(FilterNode::Not(Box::new(atom_in_nonempty.clone())))),
            FilterNode::And(Box::new(FilterNode::AlwaysTrue), Box::new(atom_eq.clone())),
            FilterNode::Not(Box::new(FilterNode::AlwaysFalse)),
            FilterNode::And(Box::new(atom_eq.clone()), Box::new(atom_in_empty.clone())),
            FilterNode::Not(Box::new(atom_in_only_null)),
        ];
        for node in cases {
            if !node.needs_simplify() {
                assert_eq!(node.clone().simplify(), node);
            }
        }
        assert!(!atom_eq.needs_simplify());
        assert!(!atom_in_nonempty.needs_simplify());
        assert!(atom_in_empty.needs_simplify());
    }

    #[test]
    fn resolve_join_kinds_handles_inline_and_heap_counts() {
        for count in [0usize, 1, 16, 20] {
            let mut joins = Vec::with_capacity(count);
            for i in 0..count {
                joins.push(JoinSpec {
                    fk_name: format!("rel_{i}"),
                    parent_join_key: None,
                    fk_col: format!("rel_{i}_id"),
                    target_table: format!("tbl_{i}"),
                    target_alias: format!("j{}", i + 1),
                    target_pk_col: "id".to_string(),
                    fk_nullable: i % 2 == 0,
                    target_nullable_by_col: HashMap::new(),
                    extra_on: None,
                });
            }
            let flt = FilterNode::Atom {
                col_ref: ColRef::joined("rel_0", "active"),
                lookup: Lookup::Exact(SqlParam::Bool(true)),
            };
            let resolved = resolve_join_kinds(&joins, &flt);
            assert_eq!(resolved.len(), count);
            if count > 0 {
                assert_eq!(resolved[0].1, JoinKind::Inner);
            }
            if count > 2 {
                assert_eq!(resolved[1].1, JoinKind::Inner);
                assert_eq!(resolved[2].1, JoinKind::LeftOuter);
            }
        }
    }

    #[test]
    fn combine_filters_and_or_xor_identities() {
        let f1 = FilterNode::Atom {
            col_ref: ColRef::base("x"),
            lookup: Lookup::Exact(SqlParam::Int(1)),
        };
        let f2 = FilterNode::Atom {
            col_ref: ColRef::base("x"),
            lookup: Lookup::Exact(SqlParam::Int(2)),
        };
        assert_eq!(
            combine_filters(FilterNode::AlwaysTrue, f1.clone(), BitwiseOp::Or),
            FilterNode::AlwaysTrue
        );
        assert_eq!(
            combine_filters(f1.clone(), FilterNode::AlwaysTrue, BitwiseOp::Or),
            FilterNode::AlwaysTrue
        );
        assert_eq!(
            combine_filters(FilterNode::AlwaysFalse, f1.clone(), BitwiseOp::Or),
            f1
        );
        assert_eq!(
            combine_filters(FilterNode::AlwaysTrue, f1.clone(), BitwiseOp::And),
            f1
        );
        assert_eq!(
            combine_filters(FilterNode::AlwaysFalse, f1.clone(), BitwiseOp::And),
            FilterNode::AlwaysFalse
        );
        assert_eq!(
            combine_filters(FilterNode::AlwaysFalse, f1.clone(), BitwiseOp::Xor),
            f1
        );
        assert_eq!(
            combine_filters(FilterNode::AlwaysTrue, FilterNode::AlwaysTrue, BitwiseOp::Xor),
            FilterNode::AlwaysFalse
        );
        let xor_both = combine_filters(f1.clone(), f2.clone(), BitwiseOp::Xor);
        let xor_three = combine_filters(xor_both, f1.clone(), BitwiseOp::Xor);
        assert_eq!(xor_three, FilterNode::Xor(vec![f1.clone(), f2, f1]));
    }

    #[test]
    fn combine_joins_splits_multi_valued_paths_and_preserves_required_joins() {
        use std::collections::HashSet;

        let mv_join = JoinSpec {
            fk_name: "items".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "items".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "author_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        let f_lhs = FilterNode::Atom {
            col_ref: ColRef::joined("items", "code"),
            lookup: Lookup::Exact(SqlParam::Int(1)),
        };
        let f_rhs = FilterNode::Atom {
            col_ref: ColRef::joined("items", "code"),
            lookup: Lookup::Exact(SqlParam::Int(2)),
        };
        let mut mv = HashSet::new();
        mv.insert("items".to_string());

        let and_res = combine_joins(
            std::slice::from_ref(&mv_join),
            &f_lhs,
            std::slice::from_ref(&mv_join),
            &f_rhs,
            BitwiseOp::And,
            &mv,
            &mv,
        );
        assert_eq!(and_res.joins.len(), 2);
        assert_eq!(and_res.rhs_remap.get("items").map(String::as_str), Some("items#c1"));

        let nn_fk_join = JoinSpec {
            fk_name: "creator".to_string(),
            parent_join_key: None,
            fk_col: "creator_id".to_string(),
            target_table: "authors".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable: false,
            target_nullable_by_col: HashMap::new(),
            extra_on: None,
        };
        let f_fk = FilterNode::Atom {
            col_ref: ColRef::joined("creator", "name"),
            lookup: Lookup::Exact(SqlParam::Str("a1".to_string())),
        };
        let f_base = FilterNode::Atom {
            col_ref: ColRef::base("title"),
            lookup: Lookup::Exact(SqlParam::Str("t".to_string())),
        };
        let empty_mv = HashSet::new();
        let or_res = combine_joins(
            std::slice::from_ref(&nn_fk_join),
            &f_fk,
            &[],
            &f_base,
            BitwiseOp::Or,
            &empty_mv,
            &empty_mv,
        );
        assert_eq!(or_res.joins.len(), 1);
        assert!(!or_res.joins[0].fk_nullable);
        assert!(or_res.promoted_keys.is_empty());
        let mut child = nn_fk_join;
        child.parent_join_key = Some("items".to_string());
        let nested = combine_joins(
            &[mv_join, child],
            &f_fk,
            &[],
            &f_base,
            BitwiseOp::Or,
            &mv,
            &empty_mv,
        );
        assert_eq!(nested.promoted_keys, ["items", "creator"]);
        let combined_flt = combine_filters(f_fk, f_base, BitwiseOp::Or);
        let resolved = resolve_join_kinds(&or_res.joins, &combined_flt);
        assert_eq!(resolved[0].1, JoinKind::Inner);
        let nested_resolved = resolve_join_kinds(&nested.joins, &combined_flt);
        assert_eq!(nested_resolved[1].1, JoinKind::LeftOuter);
    }
}
