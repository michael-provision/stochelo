use std::cell::RefCell;
use std::sync::atomic::{AtomicU64, Ordering};

use crate::compiler::{
    compile_aggregate_items, compile_count_with_distinct_targets,
    compile_exists_with_distinct_targets, compile_filter, compile_select_with_distinct_targets,
    escape_like, extra_group_items, quote_identifier, render_expr_ctx, CompiledQuery,
};
use crate::ir::{
    AggFunc, AggSpec, ArithOp, ColRef, Dialect, DistinctOnTarget, ExprCmpOp, FilterNode,
    GroupByTerm, JoinSpec, Lookup, OrderTarget, OrderTerm, ScalarExpr, ScalarFunc,
    SelectForUpdateSpec, SelectItem, SliceSpec, SqlParam, TableSchema,
};

const NUM_SETS: usize = 128;
const WAYS: usize = 4;

static PLAN_CACHE_HITS: AtomicU64 = AtomicU64::new(0);
static PLAN_CACHE_MISSES: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PlanCacheMode {
    Select,
    Count,
    Exists,
    Aggregate { elide_empty: bool },
    Update { set_cols: Vec<String> },
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct JoinShape {
    fk_name: String,
    parent_join_key: Option<String>,
    fk_col: String,
    target_table: String,
    target_alias: String,
    target_pk_col: String,
    fk_nullable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum LookupShape {
    IntegerOverflow(ExprCmpOp, bool, bool),
    ExactNull,
    ExactBool(bool),
    ExactVal,
    IExact,
    Gt,
    Gte,
    Lt,
    Lte,
    InList(usize),
    IsNull(bool),
    Range,
    Contains,
    IContains,
    StartsWith,
    IStartsWith,
    EndsWith,
    IEndsWith,
    Regex,
    IRegex,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum AggDefaultShape {
    None,
    Null,
    Param,
    DecimalNumeric,
    DecimalReal,
}

fn agg_default_shape(value: &Option<SqlParam>) -> AggDefaultShape {
    match value {
        None => AggDefaultShape::None,
        Some(SqlParam::Null) => AggDefaultShape::Null,
        Some(SqlParam::DecimalDefault { sqlite_as_real: true, .. }) => AggDefaultShape::DecimalReal,
        Some(SqlParam::DecimalDefault { .. }) => AggDefaultShape::DecimalNumeric,
        Some(_) => AggDefaultShape::Param,
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum AggFuncShape {
    CountStar,
    Count { expr: Box<ScalarShape>, distinct: bool },
    Sum(Box<ScalarShape>),
    SumDistinct(Box<ScalarShape>),
    Min(Box<ScalarShape>),
    Max(Box<ScalarShape>),
    Avg(Box<ScalarShape>),
    AvgDistinct(Box<ScalarShape>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AggShape {
    alias: String,
    func: AggFuncShape,
    default_val: AggDefaultShape,
    filter: Option<Box<FilterShape>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum ScalarShape {
    Col {
        col_ref: ColRef,
        nullable: bool,
    },
    Lit {
        is_null: bool,
    },
    BinOp {
        op: ArithOp,
        left: Box<ScalarShape>,
        right: Box<ScalarShape>,
    },
    Coalesce(Vec<ScalarShape>),
    UnaryFunc {
        func: ScalarFunc,
        arg: Box<ScalarShape>,
    },
    NullIf {
        a: Box<ScalarShape>,
        b: Box<ScalarShape>,
    },
    Concat(Vec<ScalarShape>),
    CastNumeric(Box<ScalarShape>),
    Neg(Box<ScalarShape>),
    Agg(Box<AggShape>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum FilterShape {
    Atom {
        col_ref: ColRef,
        nullable: bool,
        lookup: LookupShape,
    },
    ExprCmp {
        lhs: ScalarShape,
        op: ExprCmpOp,
        rhs: Option<ScalarShape>,
        guard_lhs_null: bool,
        guard_rhs_null: bool,
    },
    AggCmp {
        agg: AggShape,
        op: ExprCmpOp,
        rhs_state: Option<bool>,
    },
    And(Box<FilterShape>, Box<FilterShape>),
    Or(Box<FilterShape>, Box<FilterShape>),
    Not(Box<FilterShape>),
    AlwaysTrue,
    AlwaysFalse,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum SelectItemShape {
    Col(ColRef),
    Expr { alias: String, expr: ScalarShape },
    Agg(AggShape),
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum OrderTargetShape {
    Col(ColRef),
    FixedCol(ColRef),
    Alias(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct OrderTermShape {
    target: OrderTargetShape,
    descending: bool,
    nulls_first: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct PlanShapeKey {
    mode: PlanCacheMode,
    dialect: Dialect,
    table: String,
    joins: Vec<JoinShape>,
    select_items: Vec<SelectItemShape>,
    filter: FilterShape,
    group_by: Vec<(ColRef, bool)>,
    having: FilterShape,
    order_by: Vec<OrderTermShape>,
    reversed: bool,
    distinct: bool,
    distinct_on: Vec<DistinctOnTarget>,
    slice: SliceSpec,
    for_update: Option<SelectForUpdateSpec>,
}

struct CacheEntry {
    hash: u64,
    last_used: u64,
    key: PlanShapeKey,
    sql: String,
}

struct CacheSet {
    entries: [Option<CacheEntry>; WAYS],
}

impl CacheSet {
    fn new() -> Self {
        Self {
            entries: [None, None, None, None],
        }
    }
}

struct ThreadPlanCache {
    sets: Vec<CacheSet>,
    clock: u64,
}

impl ThreadPlanCache {
    fn new() -> Self {
        let mut sets = Vec::with_capacity(NUM_SETS);
        for _ in 0..NUM_SETS {
            sets.push(CacheSet::new());
        }
        Self { sets, clock: 0 }
    }

    fn clear(&mut self) {
        for set in &mut self.sets {
            for slot in &mut set.entries {
                *slot = None;
            }
        }
        self.clock = 0;
    }

    fn lookup_with<F>(&mut self, hash: u64, matches: F) -> Option<String>
    where
        F: Fn(&PlanShapeKey) -> bool,
    {
        let idx = (hash as usize) & (NUM_SETS - 1);
        self.clock = self.clock.wrapping_add(1);
        let tick = self.clock;
        let set = &mut self.sets[idx];
        for slot in &mut set.entries {
            if let Some(entry) = slot
                && entry.hash == hash
                && matches(&entry.key)
            {
                entry.last_used = tick;
                return Some(entry.sql.clone());
            }
        }
        None
    }

    fn insert(&mut self, hash: u64, key: PlanShapeKey, sql: String) {
        let idx = (hash as usize) & (NUM_SETS - 1);
        self.clock = self.clock.wrapping_add(1);
        let tick = self.clock;
        let set = &mut self.sets[idx];

        let mut victim = 0usize;
        let mut oldest = u64::MAX;
        for (i, slot) in set.entries.iter_mut().enumerate() {
            match slot {
                None => {
                    *slot = Some(CacheEntry {
                        hash,
                        last_used: tick,
                        key,
                        sql,
                    });
                    return;
                }
                Some(entry) => {
                    if entry.hash == hash && entry.key == key {
                        entry.last_used = tick;
                        entry.sql = sql;
                        return;
                    }
                    if entry.last_used < oldest {
                        oldest = entry.last_used;
                        victim = i;
                    }
                }
            }
        }
        set.entries[victim] = Some(CacheEntry {
            hash,
            last_used: tick,
            key,
            sql,
        });
    }
}

thread_local! {
    static PLAN_CACHE: RefCell<ThreadPlanCache> = RefCell::new(ThreadPlanCache::new());
}

#[derive(Clone, Copy)]
struct FastHasher {
    state: u64,
}

impl FastHasher {
    #[inline]
    fn new() -> Self {
        Self {
            state: 0xcbf29ce484222325,
        }
    }

    #[inline]
    fn mix_u64(&mut self, v: u64) {
        let mut x = v.wrapping_mul(0x9e3779b97f4a7c15);
        x ^= x >> 30;
        self.state ^= x;
        self.state = self.state.wrapping_mul(0x100000001b3);
    }

    #[inline]
    fn write_u8(&mut self, v: u8) {
        self.mix_u64(u64::from(v));
    }

    #[inline]
    fn write_bool(&mut self, v: bool) {
        self.write_u8(u8::from(v));
    }

    #[inline]
    fn write_usize(&mut self, v: usize) {
        self.mix_u64(v as u64);
    }

    #[inline]
    fn write_str(&mut self, s: &str) {
        self.write_usize(s.len());
        let bytes = s.as_bytes();
        let (chunks, rem) = bytes.as_chunks::<8>();
        for c in chunks {
            self.mix_u64(u64::from_le_bytes(*c));
        }
        if !rem.is_empty() {
            let mut buf = [0u8; 8];
            buf[..rem.len()].copy_from_slice(rem);
            self.mix_u64(u64::from_le_bytes(buf));
        }
    }

    #[inline]
    fn write_opt_str(&mut self, s: Option<&str>) {
        match s {
            None => self.write_u8(0),
            Some(v) => {
                self.write_u8(1);
                self.write_str(v);
            }
        }
    }

    #[inline]
    fn finish(self) -> u64 {
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z ^ (z >> 31)
    }
}

#[inline]
fn col_raw_nullable(schema: &TableSchema, joins: &[JoinSpec], col_ref: &ColRef) -> bool {
    match &col_ref.join_key {
        None => schema.is_nullable(&col_ref.col),
        Some(fk_name) => joins
            .iter()
            .find(|j| j.fk_name == *fk_name)
            .is_none_or(|j| j.is_target_col_nullable(&col_ref.col)),
    }
}

#[inline]
fn hash_col_ref(h: &mut FastHasher, col_ref: &ColRef) {
    h.write_opt_str(col_ref.join_key.as_deref());
    h.write_str(&col_ref.col);
}

#[inline]
fn hash_dialect(h: &mut FastHasher, dialect: Dialect) {
    h.write_u8(match dialect {
        Dialect::Sqlite => 1,
        Dialect::Postgres => 2,
    });
}

#[inline]
fn hash_cmp_op(h: &mut FastHasher, op: ExprCmpOp) {
    h.write_u8(match op {
        ExprCmpOp::Eq => 1,
        ExprCmpOp::Gt => 2,
        ExprCmpOp::Gte => 3,
        ExprCmpOp::Lt => 4,
        ExprCmpOp::Lte => 5,
        ExprCmpOp::IsNull(true) => 6,
        ExprCmpOp::IsNull(false) => 7,
    });
}

#[inline]
fn hash_arith_op(h: &mut FastHasher, op: ArithOp) {
    h.write_u8(match op {
        ArithOp::Add => 1,
        ArithOp::Sub => 2,
        ArithOp::Mul => 3,
        ArithOp::Div => 4,
        ArithOp::Mod => 5,
        ArithOp::Pow => 6,
        ArithOp::BitAnd => 7,
        ArithOp::BitOr => 8,
        ArithOp::BitXor => 9,
        ArithOp::ShiftLeft => 10,
        ArithOp::ShiftRight => 11,
    });
}

#[inline]
fn hash_scalar_func(h: &mut FastHasher, func: ScalarFunc) {
    h.write_u8(match func {
        ScalarFunc::Lower => 1,
        ScalarFunc::Upper => 2,
        ScalarFunc::Length => 3,
        ScalarFunc::SqliteCastReal => 4,
    });
}

fn hash_joins(h: &mut FastHasher, joins: &[JoinSpec]) -> bool {
    h.write_usize(joins.len());
    for j in joins {
        if j.extra_on.is_some() {
            return false;
        }
        h.write_str(&j.fk_name);
        h.write_opt_str(j.parent_join_key.as_deref());
        h.write_str(&j.fk_col);
        h.write_str(&j.target_table);
        h.write_str(&j.target_alias);
        h.write_str(&j.target_pk_col);
        h.write_bool(j.fk_nullable);
    }
    true
}

fn hash_lookup(h: &mut FastHasher, lookup: &Lookup) -> bool {
    match lookup {
        Lookup::Exact(SqlParam::Bool(value)) => {
            h.write_u8(20);
            h.write_bool(*value);
        }
        Lookup::Exact(p) => {
            if p.is_null() {
                h.write_u8(1);
            } else {
                h.write_u8(2);
            }
        }
        Lookup::IExact(_) => h.write_u8(3),
        Lookup::Gt(_) => h.write_u8(4),
        Lookup::Gte(_) => h.write_u8(5),
        Lookup::Lt(_) => h.write_u8(6),
        Lookup::Lte(_) => h.write_u8(7),
        Lookup::InList(vals) => {
            let non_null_len = vals.iter().filter(|v| !v.is_null()).count();
            if non_null_len == 0 {
                return false;
            }
            h.write_u8(8);
            h.write_usize(non_null_len);
        }
        Lookup::IsNull(b) => {
            h.write_u8(9);
            h.write_bool(*b);
        }
        Lookup::Range(_, _) => h.write_u8(10),
        Lookup::Contains(_) => h.write_u8(11),
        Lookup::IContains(_) => h.write_u8(12),
        Lookup::StartsWith(_) => h.write_u8(13),
        Lookup::IStartsWith(_) => h.write_u8(14),
        Lookup::EndsWith(_) => h.write_u8(15),
        Lookup::IEndsWith(_) => h.write_u8(16),
        Lookup::Regex(_) => h.write_u8(17),
        Lookup::IRegex(_) => h.write_u8(18),
        Lookup::IntegerOverflow(overflow) => {
            h.write_u8(19);
            hash_cmp_op(h, overflow.op);
            h.write_bool(overflow.matches_all);
            h.write_bool(overflow.sqlite_value.is_some());
        }
    }
    true
}

fn hash_scalar(
    h: &mut FastHasher,
    schema: &TableSchema,
    joins: &[JoinSpec],
    expr: &ScalarExpr,
) -> bool {
    match expr {
        ScalarExpr::Col(cref) => {
            h.write_u8(1);
            hash_col_ref(h, cref);
            h.write_bool(col_raw_nullable(schema, joins, cref));
            true
        }
        ScalarExpr::Lit(p) => {
            h.write_u8(2);
            h.write_bool(p.is_null());
            true
        }
        ScalarExpr::BinOp { op, left, right } => {
            h.write_u8(3);
            hash_arith_op(h, *op);
            hash_scalar(h, schema, joins, left) && hash_scalar(h, schema, joins, right)
        }
        ScalarExpr::Coalesce(args) => {
            h.write_u8(4);
            h.write_usize(args.len());
            args.iter().all(|a| hash_scalar(h, schema, joins, a))
        }
        ScalarExpr::UnaryFunc { func, arg } => {
            h.write_u8(5);
            hash_scalar_func(h, *func);
            hash_scalar(h, schema, joins, arg)
        }
        ScalarExpr::NullIf { a, b } => {
            h.write_u8(6);
            hash_scalar(h, schema, joins, a) && hash_scalar(h, schema, joins, b)
        }
        ScalarExpr::Concat(args) => {
            h.write_u8(7);
            h.write_usize(args.len());
            args.iter().all(|a| hash_scalar(h, schema, joins, a))
        }
        ScalarExpr::CastNumeric(inner) => {
            h.write_u8(8);
            hash_scalar(h, schema, joins, inner)
        }
        ScalarExpr::Neg(inner) => {
            h.write_u8(9);
            hash_scalar(h, schema, joins, inner)
        }
        ScalarExpr::Agg(agg) => {
            h.write_u8(10);
            hash_agg(h, schema, joins, agg)
        }
        ScalarExpr::OuterCol { .. }
        | ScalarExpr::OuterExpr { .. }
        | ScalarExpr::Unaliased(_)
        | ScalarExpr::Row(_)
        | ScalarExpr::Case { .. }
        | ScalarExpr::Subquery(_)
        | ScalarExpr::Exists(_)
        | ScalarExpr::Window(_)
        | ScalarExpr::ExtFunc(_)
        | ScalarExpr::CoverageExt(_)
        | ScalarExpr::JsonExtract { .. }
        | ScalarExpr::JsonObject(_) => false,
    }
}

fn hash_agg(h: &mut FastHasher, schema: &TableSchema, joins: &[JoinSpec], agg: &AggSpec) -> bool {
    h.write_str(&agg.alias);
    let func_ok = match &agg.func {
        AggFunc::CountStar => {
            h.write_u8(1);
            true
        }
        AggFunc::Count { expr, distinct } => {
            h.write_u8(2);
            h.write_bool(*distinct);
            hash_scalar(h, schema, joins, expr)
        }
        AggFunc::Sum(e) => {
            h.write_u8(3);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::SumDistinct(e) => {
            h.write_u8(4);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::Min(e) => {
            h.write_u8(5);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::Max(e) => {
            h.write_u8(6);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::Avg(e) => {
            h.write_u8(7);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::AvgDistinct(e) => {
            h.write_u8(8);
            hash_scalar(h, schema, joins, e)
        }
        AggFunc::StringAgg { .. }
        | AggFunc::ArrayAgg { .. }
        | AggFunc::JSONBAgg { .. }
        | AggFunc::BoolAnd(_)
        | AggFunc::BoolOr(_)
        | AggFunc::BitAnd(_)
        | AggFunc::BitOr(_)
        | AggFunc::BitXor(_) => false,
    };
    if !func_ok {
        return false;
    }
    h.write_u8(agg_default_shape(&agg.default_val) as u8);
    match &agg.filter {
        None => {
            h.write_u8(0);
            true
        }
        Some(f) => {
            if f.needs_simplify() || matches!(f.as_ref(), FilterNode::AlwaysFalse) {
                return false;
            }
            if matches!(f.as_ref(), FilterNode::AlwaysTrue) {
                h.write_u8(0);
                true
            } else {
                h.write_u8(1);
                hash_filter(h, schema, joins, f, false)
            }
        }
    }
}

fn hash_filter(
    h: &mut FastHasher,
    schema: &TableSchema,
    joins: &[JoinSpec],
    node: &FilterNode,
    under_negation: bool,
) -> bool {
    match node {
        FilterNode::AlwaysTrue => {
            h.write_u8(1);
            true
        }
        FilterNode::AlwaysFalse => {
            h.write_u8(2);
            true
        }
        FilterNode::Atom { col_ref, lookup } => {
            h.write_u8(3);
            hash_col_ref(h, col_ref);
            h.write_bool(col_raw_nullable(schema, joins, col_ref));
            hash_lookup(h, lookup)
        }
        FilterNode::ExprCmp {
            lhs,
            op,
            rhs,
            guard_lhs_null,
            guard_rhs_null,
        } => {
            if under_negation {
                return false;
            }
            h.write_u8(4);
            hash_cmp_op(h, *op);
            h.write_bool(*guard_lhs_null);
            h.write_bool(*guard_rhs_null);
            if !hash_scalar(h, schema, joins, lhs) {
                return false;
            }
            match rhs {
                None => {
                    h.write_u8(0);
                    true
                }
                Some(r) => {
                    h.write_u8(1);
                    hash_scalar(h, schema, joins, r)
                }
            }
        }
        FilterNode::AggCmp { agg, op, rhs } => {
            h.write_u8(5);
            hash_cmp_op(h, *op);
            match rhs {
                None => h.write_u8(0),
                Some(p) if p.is_null() => h.write_u8(1),
                Some(_) => h.write_u8(2),
            }
            hash_agg(h, schema, joins, agg)
        }
        FilterNode::And(l, r) => {
            h.write_u8(6);
            hash_filter(h, schema, joins, l, under_negation)
                && hash_filter(h, schema, joins, r, under_negation)
        }
        FilterNode::Or(l, r) => {
            h.write_u8(7);
            hash_filter(h, schema, joins, l, under_negation)
                && hash_filter(h, schema, joins, r, under_negation)
        }
        FilterNode::Not(inner) => {
            h.write_u8(8);
            hash_filter(h, schema, joins, inner, !under_negation)
        }
        FilterNode::Xor(_)
        | FilterNode::Exists(_)
        | FilterNode::TrimmedJoin { .. }
        | FilterNode::InSubquery { .. }
        | FilterNode::CombinatorSubquery { .. }
        | FilterNode::ExprInSubquery { .. }
        | FilterNode::CoverageExt(_) => false,
    }
}

fn hash_select_items(
    h: &mut FastHasher,
    schema: &TableSchema,
    joins: &[JoinSpec],
    items: &[SelectItem],
) -> bool {
    h.write_usize(items.len());
    for item in items {
        match item {
            SelectItem::Col(cref) => {
                h.write_u8(1);
                hash_col_ref(h, cref);
            }
            SelectItem::Expr { alias, expr } => {
                h.write_u8(2);
                h.write_str(alias);
                if !hash_scalar(h, schema, joins, expr) {
                    return false;
                }
            }
            SelectItem::Agg(agg) => {
                h.write_u8(3);
                if !hash_agg(h, schema, joins, agg) {
                    return false;
                }
            }
        }
    }
    true
}

fn hash_group_by(h: &mut FastHasher, group_by: &[GroupByTerm]) -> bool {
    h.write_usize(group_by.len());
    for term in group_by {
        match term {
            GroupByTerm::Col(cref) | GroupByTerm::PrimaryKey(cref) => {
                h.write_bool(matches!(term, GroupByTerm::PrimaryKey(_)));
                hash_col_ref(h, cref);
            }
            GroupByTerm::Expr(_) => return false,
        }
    }
    true
}

fn hash_order_by(h: &mut FastHasher, order_by: &[OrderTerm]) -> bool {
    h.write_usize(order_by.len());
    for term in order_by {
        match &term.target {
            OrderTarget::Col(cref) => {
                h.write_u8(1);
                hash_col_ref(h, cref);
            }
            OrderTarget::Alias(a) => {
                h.write_u8(2);
                h.write_str(a);
            }
            OrderTarget::FixedCol(cref) => {
                h.write_u8(3);
                hash_col_ref(h, cref);
            }
            OrderTarget::Expr(_) | OrderTarget::Agg(_) => return false,
        }
        h.write_bool(term.descending);
        match term.nulls_first {
            None => h.write_u8(0),
            Some(false) => h.write_u8(1),
            Some(true) => h.write_u8(2),
        }
    }
    true
}

fn hash_distinct_on(h: &mut FastHasher, distinct_on: &[DistinctOnTarget]) {
    h.write_usize(distinct_on.len());
    for target in distinct_on {
        match target {
            DistinctOnTarget::Col(cref) => {
                h.write_u8(1);
                hash_col_ref(h, cref);
            }
            DistinctOnTarget::Alias(a) => {
                h.write_u8(2);
                h.write_str(a);
            }
        }
    }
}

fn hash_slice(h: &mut FastHasher, slice: SliceSpec) {
    h.write_usize(slice.start);
    match slice.stop {
        None => h.write_u8(0),
        Some(stop) => {
            h.write_u8(1);
            h.write_usize(stop);
        }
    }
}

fn hash_for_update(h: &mut FastHasher, for_update: Option<&SelectForUpdateSpec>) {
    match for_update {
        None => h.write_u8(0),
        Some(fu) => {
            h.write_u8(1);
            h.write_bool(fu.nowait);
            h.write_bool(fu.skip_locked);
            h.write_bool(fu.no_key);
            h.write_usize(fu.of_join_keys.len());
            for jk in &fu.of_join_keys {
                h.write_opt_str(jk.as_deref());
            }
        }
    }
}

fn matches_joins(shapes: &[JoinShape], joins: &[JoinSpec]) -> bool {
    if shapes.len() != joins.len() {
        return false;
    }
    shapes.iter().zip(joins.iter()).all(|(s, j)| {
        j.extra_on.is_none()
            && s.fk_name == j.fk_name
            && s.parent_join_key == j.parent_join_key
            && s.fk_col == j.fk_col
            && s.target_table == j.target_table
            && s.target_alias == j.target_alias
            && s.target_pk_col == j.target_pk_col
            && s.fk_nullable == j.fk_nullable
    })
}

fn matches_lookup(shape: &LookupShape, lookup: &Lookup) -> bool {
    match (shape, lookup) {
        (LookupShape::IntegerOverflow(..), Lookup::IntegerOverflow(_)) => {
            *shape == build_lookup_shape(lookup)
        }
        (LookupShape::ExactNull, Lookup::Exact(p)) => p.is_null(),
        (LookupShape::ExactBool(a), Lookup::Exact(SqlParam::Bool(b))) => a == b,
        (LookupShape::ExactVal, Lookup::Exact(p)) => {
            !p.is_null() && !matches!(p, SqlParam::Bool(_))
        }
        (LookupShape::IExact, Lookup::IExact(_))
        | (LookupShape::Gt, Lookup::Gt(_))
        | (LookupShape::Gte, Lookup::Gte(_))
        | (LookupShape::Lt, Lookup::Lt(_))
        | (LookupShape::Lte, Lookup::Lte(_))
        | (LookupShape::Range, Lookup::Range(_, _))
        | (LookupShape::Contains, Lookup::Contains(_))
        | (LookupShape::IContains, Lookup::IContains(_))
        | (LookupShape::StartsWith, Lookup::StartsWith(_))
        | (LookupShape::IStartsWith, Lookup::IStartsWith(_))
        | (LookupShape::EndsWith, Lookup::EndsWith(_))
        | (LookupShape::IEndsWith, Lookup::IEndsWith(_))
        | (LookupShape::Regex, Lookup::Regex(_))
        | (LookupShape::IRegex, Lookup::IRegex(_)) => true,
        (LookupShape::IsNull(sb), Lookup::IsNull(lb)) => sb == lb,
        (LookupShape::InList(n), Lookup::InList(vals)) => {
            *n == vals.iter().filter(|v| !v.is_null()).count()
        }
        _ => false,
    }
}

fn matches_scalar(
    shape: &ScalarShape,
    schema: &TableSchema,
    joins: &[JoinSpec],
    expr: &ScalarExpr,
) -> bool {
    match (shape, expr) {
        (
            ScalarShape::Col { col_ref, nullable },
            ScalarExpr::Col(cref),
        ) => col_ref == cref && *nullable == col_raw_nullable(schema, joins, cref),
        (ScalarShape::Lit { is_null }, ScalarExpr::Lit(p)) => *is_null == p.is_null(),
        (
            ScalarShape::BinOp { op, left, right },
            ScalarExpr::BinOp {
                op: eop,
                left: el,
                right: er,
            },
        ) => {
            op == eop
                && matches_scalar(left, schema, joins, el)
                && matches_scalar(right, schema, joins, er)
        }
        (ScalarShape::Coalesce(s_args), ScalarExpr::Coalesce(e_args))
        | (ScalarShape::Concat(s_args), ScalarExpr::Concat(e_args)) => {
            s_args.len() == e_args.len()
                && s_args
                    .iter()
                    .zip(e_args.iter())
                    .all(|(s, e)| matches_scalar(s, schema, joins, e))
        }
        (
            ScalarShape::UnaryFunc { func, arg },
            ScalarExpr::UnaryFunc {
                func: ef,
                arg: ea,
            },
        ) => func == ef && matches_scalar(arg, schema, joins, ea),
        (ScalarShape::NullIf { a, b }, ScalarExpr::NullIf { a: ea, b: eb }) => {
            matches_scalar(a, schema, joins, ea) && matches_scalar(b, schema, joins, eb)
        }
        (ScalarShape::CastNumeric(s), ScalarExpr::CastNumeric(e))
        | (ScalarShape::Neg(s), ScalarExpr::Neg(e)) => matches_scalar(s, schema, joins, e),
        (ScalarShape::Agg(sa), ScalarExpr::Agg(ea)) => matches_agg(sa, schema, joins, ea),
        _ => false,
    }
}

fn matches_agg(
    shape: &AggShape,
    schema: &TableSchema,
    joins: &[JoinSpec],
    agg: &AggSpec,
) -> bool {
    if shape.alias != agg.alias {
        return false;
    }
    let func_ok = match (&shape.func, &agg.func) {
        (AggFuncShape::CountStar, AggFunc::CountStar) => true,
        (
            AggFuncShape::Count { expr: se, distinct: sd },
            AggFunc::Count { expr: ae, distinct: ad },
        ) => sd == ad && matches_scalar(se, schema, joins, ae),
        (AggFuncShape::Sum(se), AggFunc::Sum(ae))
        | (AggFuncShape::SumDistinct(se), AggFunc::SumDistinct(ae))
        | (AggFuncShape::Min(se), AggFunc::Min(ae))
        | (AggFuncShape::Max(se), AggFunc::Max(ae))
        | (AggFuncShape::Avg(se), AggFunc::Avg(ae))
        | (AggFuncShape::AvgDistinct(se), AggFunc::AvgDistinct(ae)) => {
            matches_scalar(se, schema, joins, ae)
        }
        _ => false,
    };
    if !func_ok {
        return false;
    }
    if shape.default_val != agg_default_shape(&agg.default_val) {
        return false;
    }
    match (&shape.filter, &agg.filter) {
        (None, None) => true,
        (None, Some(f)) => matches!(f.as_ref(), FilterNode::AlwaysTrue),
        (Some(sf), Some(af)) => matches_filter(sf, schema, joins, af),
        (Some(_), None) => false,
    }
}

fn matches_filter(
    shape: &FilterShape,
    schema: &TableSchema,
    joins: &[JoinSpec],
    node: &FilterNode,
) -> bool {
    match (shape, node) {
        (FilterShape::AlwaysTrue, FilterNode::AlwaysTrue)
        | (FilterShape::AlwaysFalse, FilterNode::AlwaysFalse) => true,
        (
            FilterShape::Atom {
                col_ref,
                nullable,
                lookup,
            },
            FilterNode::Atom {
                col_ref: nref,
                lookup: nlookup,
            },
        ) => {
            col_ref == nref
                && *nullable == col_raw_nullable(schema, joins, nref)
                && matches_lookup(lookup, nlookup)
        }
        (
            FilterShape::ExprCmp {
                lhs,
                op,
                rhs,
                guard_lhs_null,
                guard_rhs_null,
            },
            FilterNode::ExprCmp {
                lhs: nlhs,
                op: nop,
                rhs: nrhs,
                guard_lhs_null: ngl,
                guard_rhs_null: ngr,
            },
        ) => {
            op == nop
                && guard_lhs_null == ngl
                && guard_rhs_null == ngr
                && matches_scalar(lhs, schema, joins, nlhs)
                && match (rhs, nrhs) {
                    (None, None) => true,
                    (Some(sr), Some(nr)) => matches_scalar(sr, schema, joins, nr),
                    _ => false,
                }
        }
        (
            FilterShape::AggCmp { agg, op, rhs_state },
            FilterNode::AggCmp {
                agg: nagg,
                op: nop,
                rhs: nrhs,
            },
        ) => {
            op == nop
                && match (rhs_state, nrhs) {
                    (None, None) => true,
                    (Some(is_null), Some(p)) => *is_null == p.is_null(),
                    _ => false,
                }
                && matches_agg(agg, schema, joins, nagg)
        }
        (FilterShape::And(sl, sr), FilterNode::And(nl, nr))
        | (FilterShape::Or(sl, sr), FilterNode::Or(nl, nr)) => {
            matches_filter(sl, schema, joins, nl) && matches_filter(sr, schema, joins, nr)
        }
        (FilterShape::Not(si), FilterNode::Not(ni)) => matches_filter(si, schema, joins, ni),
        _ => false,
    }
}

fn matches_select_items(
    shapes: &[SelectItemShape],
    schema: &TableSchema,
    joins: &[JoinSpec],
    items: &[SelectItem],
) -> bool {
    if shapes.len() != items.len() {
        return false;
    }
    shapes.iter().zip(items.iter()).all(|(s, i)| match (s, i) {
        (SelectItemShape::Col(sc), SelectItem::Col(ic)) => sc == ic,
        (
            SelectItemShape::Expr { alias: sa, expr: se },
            SelectItem::Expr { alias: ia, expr: ie },
        ) => sa == ia && matches_scalar(se, schema, joins, ie),
        (SelectItemShape::Agg(sa), SelectItem::Agg(ia)) => matches_agg(sa, schema, joins, ia),
        _ => false,
    })
}

fn matches_group_by(shapes: &[(ColRef, bool)], group_by: &[GroupByTerm]) -> bool {
    if shapes.len() != group_by.len() {
        return false;
    }
    shapes
        .iter()
        .zip(group_by.iter())
        .all(|((sc, pk), gt)| match gt {
            GroupByTerm::Col(gc) => !pk && sc == gc,
            GroupByTerm::PrimaryKey(gc) => *pk && sc == gc,
            GroupByTerm::Expr(_) => false,
        })
}

fn matches_order_by(shapes: &[OrderTermShape], order_by: &[OrderTerm]) -> bool {
    if shapes.len() != order_by.len() {
        return false;
    }
    shapes.iter().zip(order_by.iter()).all(|(st, ot)| {
        st.descending == ot.descending
            && st.nulls_first == ot.nulls_first
            && match (&st.target, &ot.target) {
                (OrderTargetShape::Col(sc), OrderTarget::Col(oc))
                | (OrderTargetShape::FixedCol(sc), OrderTarget::FixedCol(oc)) => sc == oc,
                (OrderTargetShape::Alias(sa), OrderTarget::Alias(oa)) => sa == oa,
                _ => false,
            }
    })
}

fn build_join_shapes(joins: &[JoinSpec]) -> Vec<JoinShape> {
    joins
        .iter()
        .map(|j| JoinShape {
            fk_name: j.fk_name.clone(),
            parent_join_key: j.parent_join_key.clone(),
            fk_col: j.fk_col.clone(),
            target_table: j.target_table.clone(),
            target_alias: j.target_alias.clone(),
            target_pk_col: j.target_pk_col.clone(),
            fk_nullable: j.fk_nullable,
        })
        .collect()
}

fn build_lookup_shape(lookup: &Lookup) -> LookupShape {
    match lookup {
        Lookup::IntegerOverflow(overflow) => LookupShape::IntegerOverflow(
            overflow.op,
            overflow.matches_all,
            overflow.sqlite_value.is_some(),
        ),
        Lookup::Exact(p) if p.is_null() => LookupShape::ExactNull,
        Lookup::Exact(SqlParam::Bool(value)) => LookupShape::ExactBool(*value),
        Lookup::Exact(_) => LookupShape::ExactVal,
        Lookup::IExact(_) => LookupShape::IExact,
        Lookup::Gt(_) => LookupShape::Gt,
        Lookup::Gte(_) => LookupShape::Gte,
        Lookup::Lt(_) => LookupShape::Lt,
        Lookup::Lte(_) => LookupShape::Lte,
        Lookup::InList(vals) => {
            LookupShape::InList(vals.iter().filter(|v| !v.is_null()).count())
        }
        Lookup::IsNull(b) => LookupShape::IsNull(*b),
        Lookup::Range(_, _) => LookupShape::Range,
        Lookup::Contains(_) => LookupShape::Contains,
        Lookup::IContains(_) => LookupShape::IContains,
        Lookup::StartsWith(_) => LookupShape::StartsWith,
        Lookup::IStartsWith(_) => LookupShape::IStartsWith,
        Lookup::EndsWith(_) => LookupShape::EndsWith,
        Lookup::IEndsWith(_) => LookupShape::IEndsWith,
        Lookup::Regex(_) => LookupShape::Regex,
        Lookup::IRegex(_) => LookupShape::IRegex,
    }
}

fn build_scalar_shape(
    schema: &TableSchema,
    joins: &[JoinSpec],
    expr: &ScalarExpr,
) -> ScalarShape {
    match expr {
        ScalarExpr::Col(cref) => ScalarShape::Col {
            col_ref: cref.clone(),
            nullable: col_raw_nullable(schema, joins, cref),
        },
        ScalarExpr::Lit(p) => ScalarShape::Lit {
            is_null: p.is_null(),
        },
        ScalarExpr::BinOp { op, left, right } => ScalarShape::BinOp {
            op: *op,
            left: Box::new(build_scalar_shape(schema, joins, left)),
            right: Box::new(build_scalar_shape(schema, joins, right)),
        },
        ScalarExpr::Coalesce(args) => ScalarShape::Coalesce(
            args.iter()
                .map(|a| build_scalar_shape(schema, joins, a))
                .collect(),
        ),
        ScalarExpr::UnaryFunc { func, arg } => ScalarShape::UnaryFunc {
            func: *func,
            arg: Box::new(build_scalar_shape(schema, joins, arg)),
        },
        ScalarExpr::NullIf { a, b } => ScalarShape::NullIf {
            a: Box::new(build_scalar_shape(schema, joins, a)),
            b: Box::new(build_scalar_shape(schema, joins, b)),
        },
        ScalarExpr::Concat(args) => ScalarShape::Concat(
            args.iter()
                .map(|a| build_scalar_shape(schema, joins, a))
                .collect(),
        ),
        ScalarExpr::CastNumeric(inner) => {
            ScalarShape::CastNumeric(Box::new(build_scalar_shape(schema, joins, inner)))
        }
        ScalarExpr::Neg(inner) => {
            ScalarShape::Neg(Box::new(build_scalar_shape(schema, joins, inner)))
        }
        ScalarExpr::Agg(agg) => ScalarShape::Agg(Box::new(build_agg_shape(schema, joins, agg))),
        _ => unreachable!("ineligible scalar expr filtered out during hashing"),
    }
}

fn build_agg_shape(schema: &TableSchema, joins: &[JoinSpec], agg: &AggSpec) -> AggShape {
    let func = match &agg.func {
        AggFunc::CountStar => AggFuncShape::CountStar,
        AggFunc::Count { expr, distinct } => AggFuncShape::Count {
            expr: Box::new(build_scalar_shape(schema, joins, expr)),
            distinct: *distinct,
        },
        AggFunc::Sum(e) => AggFuncShape::Sum(Box::new(build_scalar_shape(schema, joins, e))),
        AggFunc::SumDistinct(e) => {
            AggFuncShape::SumDistinct(Box::new(build_scalar_shape(schema, joins, e)))
        }
        AggFunc::Min(e) => AggFuncShape::Min(Box::new(build_scalar_shape(schema, joins, e))),
        AggFunc::Max(e) => AggFuncShape::Max(Box::new(build_scalar_shape(schema, joins, e))),
        AggFunc::Avg(e) => AggFuncShape::Avg(Box::new(build_scalar_shape(schema, joins, e))),
        AggFunc::AvgDistinct(e) => {
            AggFuncShape::AvgDistinct(Box::new(build_scalar_shape(schema, joins, e)))
        }
        AggFunc::StringAgg { .. }
        | AggFunc::ArrayAgg { .. }
        | AggFunc::JSONBAgg { .. }
        | AggFunc::BoolAnd(_)
        | AggFunc::BoolOr(_)
        | AggFunc::BitAnd(_)
        | AggFunc::BitOr(_)
        | AggFunc::BitXor(_) => unreachable!("uncacheable aggregate"),
    };
    let default_val = agg_default_shape(&agg.default_val);
    let filter = match &agg.filter {
        None => None,
        Some(f) if matches!(f.as_ref(), FilterNode::AlwaysTrue) => None,
        Some(f) => Some(Box::new(build_filter_shape(schema, joins, f))),
    };
    AggShape {
        alias: agg.alias.clone(),
        func,
        default_val,
        filter,
    }
}

fn build_filter_shape(schema: &TableSchema, joins: &[JoinSpec], node: &FilterNode) -> FilterShape {
    match node {
        FilterNode::AlwaysTrue => FilterShape::AlwaysTrue,
        FilterNode::AlwaysFalse => FilterShape::AlwaysFalse,
        FilterNode::Atom { col_ref, lookup } => FilterShape::Atom {
            col_ref: col_ref.clone(),
            nullable: col_raw_nullable(schema, joins, col_ref),
            lookup: build_lookup_shape(lookup),
        },
        FilterNode::ExprCmp {
            lhs,
            op,
            rhs,
            guard_lhs_null,
            guard_rhs_null,
        } => FilterShape::ExprCmp {
            lhs: build_scalar_shape(schema, joins, lhs),
            op: *op,
            rhs: rhs.as_ref().map(|r| build_scalar_shape(schema, joins, r)),
            guard_lhs_null: *guard_lhs_null,
            guard_rhs_null: *guard_rhs_null,
        },
        FilterNode::AggCmp { agg, op, rhs } => FilterShape::AggCmp {
            agg: build_agg_shape(schema, joins, agg),
            op: *op,
            rhs_state: rhs.as_ref().map(SqlParam::is_null),
        },
        FilterNode::And(l, r) => FilterShape::And(
            Box::new(build_filter_shape(schema, joins, l)),
            Box::new(build_filter_shape(schema, joins, r)),
        ),
        FilterNode::Or(l, r) => FilterShape::Or(
            Box::new(build_filter_shape(schema, joins, l)),
            Box::new(build_filter_shape(schema, joins, r)),
        ),
        FilterNode::Not(inner) => {
            FilterShape::Not(Box::new(build_filter_shape(schema, joins, inner)))
        }
        _ => unreachable!("ineligible filter node filtered out during hashing"),
    }
}

fn build_select_item_shapes(
    schema: &TableSchema,
    joins: &[JoinSpec],
    items: &[SelectItem],
) -> Vec<SelectItemShape> {
    items
        .iter()
        .map(|item| match item {
            SelectItem::Col(cref) => SelectItemShape::Col(cref.clone()),
            SelectItem::Expr { alias, expr } => SelectItemShape::Expr {
                alias: alias.clone(),
                expr: build_scalar_shape(schema, joins, expr),
            },
            SelectItem::Agg(agg) => SelectItemShape::Agg(build_agg_shape(schema, joins, agg)),
        })
        .collect()
}

fn build_group_by_shapes(group_by: &[GroupByTerm]) -> Vec<(ColRef, bool)> {
    group_by
        .iter()
        .map(|t| match t {
            GroupByTerm::Col(cref) => (cref.clone(), false),
            GroupByTerm::PrimaryKey(cref) => (cref.clone(), true),
            GroupByTerm::Expr(_) => unreachable!("ineligible group_by filtered out"),
        })
        .collect()
}

fn build_order_by_shapes(order_by: &[OrderTerm]) -> Vec<OrderTermShape> {
    order_by
        .iter()
        .map(|t| OrderTermShape {
            target: match &t.target {
                OrderTarget::Col(cref) => OrderTargetShape::Col(cref.clone()),
                OrderTarget::FixedCol(cref) => OrderTargetShape::FixedCol(cref.clone()),
                OrderTarget::Alias(a) => OrderTargetShape::Alias(a.clone()),
                _ => unreachable!("ineligible order_by filtered out"),
            },
            descending: t.descending,
            nulls_first: t.nulls_first,
        })
        .collect()
}

fn extract_scalar_params(expr: &ScalarExpr, dialect: Dialect, out: &mut Vec<SqlParam>) {
    match expr {
        ScalarExpr::Col(_) => {}
        ScalarExpr::Lit(p) => {
            if !p.is_null() {
                out.push(p.clone());
            }
        }
        ScalarExpr::BinOp { left, right, .. } => {
            extract_scalar_params(left, dialect, out);
            extract_scalar_params(right, dialect, out);
        }
        ScalarExpr::Coalesce(args) => {
            for a in args {
                extract_scalar_params(a, dialect, out);
            }
        }
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg) => extract_scalar_params(arg, dialect, out),
        ScalarExpr::NullIf { a, b } => {
            extract_scalar_params(a, dialect, out);
            extract_scalar_params(b, dialect, out);
        }
        ScalarExpr::Concat(args) => {
            if args.is_empty() {
                out.push(SqlParam::Str(String::new()));
            } else {
                for a in args {
                    extract_scalar_params(a, dialect, out);
                    out.push(SqlParam::Str(String::new()));
                }
            }
        }
        ScalarExpr::Agg(agg) => extract_agg_params(agg, dialect, out),
        _ => unreachable!("ineligible scalar expr filtered out"),
    }
}

fn extract_agg_params(agg: &AggSpec, dialect: Dialect, out: &mut Vec<SqlParam>) {
    match &agg.func {
        AggFunc::CountStar => {}
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => extract_scalar_params(expr, dialect, out),
        AggFunc::StringAgg { .. }
        | AggFunc::ArrayAgg { .. }
        | AggFunc::JSONBAgg { .. }
        | AggFunc::BoolAnd(_)
        | AggFunc::BoolOr(_)
        | AggFunc::BitAnd(_)
        | AggFunc::BitOr(_)
        | AggFunc::BitXor(_) => unreachable!("uncacheable aggregate"),
    }
    if let Some(flt) = &agg.filter
        && !matches!(flt.as_ref(), FilterNode::AlwaysTrue)
    {
        extract_filter_params(flt, dialect, out);
    }
    if let Some(def_val) = &agg.default_val
        && !def_val.is_null()
    {
        out.push(def_val.clone());
    }
}

fn extract_filter_params(node: &FilterNode, dialect: Dialect, out: &mut Vec<SqlParam>) {
    match node {
        FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => {}
        FilterNode::Atom { lookup, .. } => match lookup {
            Lookup::Exact(SqlParam::Bool(_)) if dialect == Dialect::Sqlite => {}
            Lookup::Exact(p) => {
                if !p.is_null() {
                    out.push(p.clone());
                }
            }
            Lookup::IExact(s) => match dialect {
                Dialect::Sqlite => out.push(SqlParam::Str(escape_like(s))),
                Dialect::Postgres => out.push(SqlParam::Str(s.clone())),
            },
            Lookup::Gt(p) | Lookup::Gte(p) | Lookup::Lt(p) | Lookup::Lte(p) => {
                out.push(p.clone());
            }
            Lookup::InList(vals) => {
                for v in vals {
                    if !v.is_null() {
                        out.push(v.clone());
                    }
                }
            }
            Lookup::IsNull(_) => {}
            Lookup::IntegerOverflow(overflow) => {
                if let (Dialect::Sqlite, Some(value)) = (dialect, overflow.sqlite_value) {
                    out.push(SqlParam::Int(value));
                }
            }
            Lookup::Range(lo, hi) => {
                out.push(lo.clone());
                out.push(hi.clone());
            }
            Lookup::Contains(s) | Lookup::IContains(s) => {
                out.push(SqlParam::Str(format!("%{}%", escape_like(s))));
            }
            Lookup::StartsWith(s) | Lookup::IStartsWith(s) => {
                out.push(SqlParam::Str(format!("{}%", escape_like(s))));
            }
            Lookup::EndsWith(s) | Lookup::IEndsWith(s) => {
                out.push(SqlParam::Str(format!("%{}", escape_like(s))));
            }
            Lookup::Regex(s) | Lookup::IRegex(s) => {
                out.push(SqlParam::Str(s.clone()));
            }
        },
        FilterNode::ExprCmp { lhs, op, rhs, .. } => {
            extract_scalar_params(lhs, dialect, out);
            if !matches!(op, ExprCmpOp::IsNull(_))
                && let Some(r) = rhs
            {
                extract_scalar_params(r, dialect, out);
            }
        }
        FilterNode::AggCmp { agg, rhs, .. } => {
            extract_agg_params(agg, dialect, out);
            if let Some(p) = rhs
                && !p.is_null()
            {
                out.push(p.clone());
            }
        }
        FilterNode::And(l, r) | FilterNode::Or(l, r) => {
            extract_filter_params(l, dialect, out);
            extract_filter_params(r, dialect, out);
        }
        FilterNode::Not(inner) => extract_filter_params(inner, dialect, out),
        _ => unreachable!("ineligible filter node filtered out"),
    }
}

fn extract_select_item_params(items: &[SelectItem], dialect: Dialect, out: &mut Vec<SqlParam>) {
    for item in items {
        match item {
            SelectItem::Col(_) => {}
            SelectItem::Expr { expr, .. } => extract_scalar_params(expr, dialect, out),
            SelectItem::Agg(agg) => extract_agg_params(agg, dialect, out),
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_select_cached(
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
) -> Option<CompiledQuery> {
    if force_empty
        || slice.is_empty()
        || filter.needs_simplify()
        || having.needs_simplify()
        || matches!(filter, FilterNode::AlwaysFalse)
        || matches!(having, FilterNode::AlwaysFalse)
    {
        return None;
    }

    let mut h = FastHasher::new();
    h.write_u8(1);
    hash_dialect(&mut h, dialect);
    h.write_str(&schema.table);
    if !hash_joins(&mut h, joins)
        || !hash_select_items(&mut h, schema, joins, select_items)
        || !hash_filter(&mut h, schema, joins, filter, false)
        || !hash_group_by(&mut h, group_by)
        || !hash_filter(&mut h, schema, joins, having, false)
        || !hash_order_by(&mut h, order_by)
    {
        return None;
    }
    h.write_bool(reversed);
    h.write_bool(distinct);
    hash_distinct_on(&mut h, distinct_on);
    hash_slice(&mut h, slice);
    hash_for_update(&mut h, for_update);
    let hash = h.finish();

    let hit_sql = PLAN_CACHE.with(|cell| {
        cell.borrow_mut().lookup_with(hash, |k| {
            k.mode == PlanCacheMode::Select
                && k.dialect == dialect
                && k.table == schema.table
                && k.reversed == reversed
                && k.distinct == distinct
                && k.slice == slice
                && k.distinct_on == distinct_on
                && k.for_update.as_ref() == for_update
                && matches_joins(&k.joins, joins)
                && matches_select_items(&k.select_items, schema, joins, select_items)
                && matches_filter(&k.filter, schema, joins, filter)
                && matches_group_by(&k.group_by, group_by)
                && matches_filter(&k.having, schema, joins, having)
                && matches_order_by(&k.order_by, order_by)
        })
    });

    if let Some(sql) = hit_sql {
        PLAN_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
        let mut params = Vec::new();
        extract_select_item_params(select_items, dialect, &mut params);
        if !matches!(filter, FilterNode::AlwaysTrue) {
            extract_filter_params(filter, dialect, &mut params);
        }
        if !matches!(having, FilterNode::AlwaysTrue) {
            extract_filter_params(having, dialect, &mut params);
        }
        return Some(CompiledQuery {
            empty_result_set: false,
            sql,
            params,
        });
    }

    PLAN_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);
    let compiled = compile_select_with_distinct_targets(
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
    );
    if !compiled.empty_result_set {
        let key = PlanShapeKey {
            mode: PlanCacheMode::Select,
            dialect,
            table: schema.table.clone(),
            joins: build_join_shapes(joins),
            select_items: build_select_item_shapes(schema, joins, select_items),
            filter: build_filter_shape(schema, joins, filter),
            group_by: build_group_by_shapes(group_by),
            having: build_filter_shape(schema, joins, having),
            order_by: build_order_by_shapes(order_by),
            reversed,
            distinct,
            distinct_on: distinct_on.to_vec(),
            slice,
            for_update: for_update.cloned(),
        };
        let sql_to_store = compiled.sql.clone();
        PLAN_CACHE.with(|cell| {
            cell.borrow_mut().insert(hash, key, sql_to_store);
        });
    }
    Some(compiled)
}

#[allow(clippy::too_many_arguments)]
pub fn compile_count_cached(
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
) -> Option<CompiledQuery> {
    if force_empty
        || slice.is_empty()
        || filter.needs_simplify()
        || having.needs_simplify()
        || matches!(filter, FilterNode::AlwaysFalse)
        || matches!(having, FilterNode::AlwaysFalse)
    {
        return None;
    }

    let is_subquery_count =
        slice.is_sliced() || distinct || !distinct_on.is_empty() || !group_by.is_empty();
    if !is_subquery_count && !matches!(having, FilterNode::AlwaysTrue) {
        return None;
    }

    let has_distinct_alias = distinct_on
        .iter()
        .any(|t| matches!(t, DistinctOnTarget::Alias(_)));
    let has_order_alias = order_by
        .iter()
        .any(|t| matches!(t.target, OrderTarget::Alias(_)));
    if !distinct_on.is_empty() && (has_distinct_alias || has_order_alias) {
        return None;
    }

    let projected;
    let eff_select: &[SelectItem] = if !is_subquery_count || !distinct_on.is_empty() {
        &[]
    } else if !distinct && !group_by.is_empty() && !slice.is_sliced() {
        projected = extra_group_items(select_items, group_by);
        &projected
    } else {
        select_items
    };
    let eff_order: &[OrderTerm] = if distinct || slice.is_sliced() || !distinct_on.is_empty() {
        order_by
    } else {
        &[]
    };
    let eff_reversed = if is_subquery_count && (slice.is_sliced() || !distinct_on.is_empty()) {
        reversed
    } else {
        false
    };

    let mut h = FastHasher::new();
    h.write_u8(2);
    hash_dialect(&mut h, dialect);
    h.write_str(&schema.table);
    if !hash_joins(&mut h, joins)
        || !hash_select_items(&mut h, schema, joins, eff_select)
        || !hash_filter(&mut h, schema, joins, filter, false)
        || !hash_group_by(&mut h, group_by)
        || !hash_filter(&mut h, schema, joins, having, false)
        || !hash_order_by(&mut h, eff_order)
    {
        return None;
    }
    h.write_bool(eff_reversed);
    h.write_bool(distinct);
    hash_distinct_on(&mut h, distinct_on);
    hash_slice(&mut h, slice);
    let hash = h.finish();

    let hit_sql = PLAN_CACHE.with(|cell| {
        cell.borrow_mut().lookup_with(hash, |k| {
            k.mode == PlanCacheMode::Count
                && k.dialect == dialect
                && k.table == schema.table
                && k.reversed == eff_reversed
                && k.distinct == distinct
                && k.slice == slice
                && k.distinct_on == distinct_on
                && k.for_update.is_none()
                && matches_joins(&k.joins, joins)
                && matches_select_items(&k.select_items, schema, joins, eff_select)
                && matches_filter(&k.filter, schema, joins, filter)
                && matches_group_by(&k.group_by, group_by)
                && matches_filter(&k.having, schema, joins, having)
                && matches_order_by(&k.order_by, eff_order)
        })
    });

    if let Some(sql) = hit_sql {
        PLAN_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
        let mut params = Vec::new();
        if is_subquery_count {
            if !distinct_on.is_empty() {
                params.push(SqlParam::Int(1));
            } else {
                extract_select_item_params(eff_select, dialect, &mut params);
            }
        }
        if !matches!(filter, FilterNode::AlwaysTrue) {
            extract_filter_params(filter, dialect, &mut params);
        }
        if is_subquery_count && !matches!(having, FilterNode::AlwaysTrue) {
            extract_filter_params(having, dialect, &mut params);
        }
        return Some(CompiledQuery {
            empty_result_set: false,
            sql,
            params,
        });
    }

    PLAN_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);
    let compiled = compile_count_with_distinct_targets(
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
    );
    if !compiled.empty_result_set {
        let key = PlanShapeKey {
            mode: PlanCacheMode::Count,
            dialect,
            table: schema.table.clone(),
            joins: build_join_shapes(joins),
            select_items: build_select_item_shapes(schema, joins, eff_select),
            filter: build_filter_shape(schema, joins, filter),
            group_by: build_group_by_shapes(group_by),
            having: build_filter_shape(schema, joins, having),
            order_by: build_order_by_shapes(eff_order),
            reversed: eff_reversed,
            distinct,
            distinct_on: distinct_on.to_vec(),
            slice,
            for_update: None,
        };
        let sql_to_store = compiled.sql.clone();
        PLAN_CACHE.with(|cell| {
            cell.borrow_mut().insert(hash, key, sql_to_store);
        });
    }
    Some(compiled)
}

#[allow(clippy::too_many_arguments)]
pub fn compile_exists_cached(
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
) -> Option<CompiledQuery> {
    if force_empty
        || (distinct && slice.start > 0 && distinct_on.is_empty() && !order_by.is_empty())
        || slice.is_empty()
        || filter.needs_simplify()
        || having.needs_simplify()
        || matches!(filter, FilterNode::AlwaysFalse)
        || matches!(having, FilterNode::AlwaysFalse)
    {
        return None;
    }

    let has_distinct_alias = distinct_on
        .iter()
        .any(|t| matches!(t, DistinctOnTarget::Alias(_)));
    if !distinct_on.is_empty() && has_distinct_alias {
        return None;
    }

    let sliced_distinct = slice.is_sliced() && (distinct || !distinct_on.is_empty());
    let eff_select: &[SelectItem] = if sliced_distinct { select_items } else { &[] };
    let eff_distinct_on: &[DistinctOnTarget] = if dialect == Dialect::Postgres {
        distinct_on
    } else {
        &[]
    };
    if !distinct_on.is_empty() && dialect == Dialect::Sqlite {
        return None;
    }

    let mut h = FastHasher::new();
    h.write_u8(3);
    hash_dialect(&mut h, dialect);
    h.write_str(&schema.table);
    if !hash_joins(&mut h, joins)
        || !hash_select_items(&mut h, schema, joins, eff_select)
        || !hash_filter(&mut h, schema, joins, filter, false)
        || !hash_group_by(&mut h, group_by)
        || !hash_filter(&mut h, schema, joins, having, false)
    {
        return None;
    }
    h.write_bool(sliced_distinct);
    hash_distinct_on(&mut h, eff_distinct_on);
    hash_slice(&mut h, slice);
    hash_for_update(&mut h, for_update);
    let hash = h.finish();

    let hit_sql = PLAN_CACHE.with(|cell| {
        cell.borrow_mut().lookup_with(hash, |k| {
            k.mode == PlanCacheMode::Exists
                && k.dialect == dialect
                && k.table == schema.table
                && k.distinct == sliced_distinct
                && k.slice == slice
                && k.distinct_on == eff_distinct_on
                && k.for_update.as_ref() == for_update
                && matches_joins(&k.joins, joins)
                && matches_select_items(&k.select_items, schema, joins, eff_select)
                && matches_filter(&k.filter, schema, joins, filter)
                && matches_group_by(&k.group_by, group_by)
                && matches_filter(&k.having, schema, joins, having)
        })
    });

    if let Some(sql) = hit_sql {
        PLAN_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
        let mut params = Vec::new();
        if sliced_distinct {
            extract_select_item_params(eff_select, dialect, &mut params);
        }
        if !matches!(filter, FilterNode::AlwaysTrue) {
            extract_filter_params(filter, dialect, &mut params);
        }
        if !matches!(having, FilterNode::AlwaysTrue) {
            extract_filter_params(having, dialect, &mut params);
        }
        return Some(CompiledQuery {
            empty_result_set: false,
            sql,
            params,
        });
    }

    PLAN_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);
    let compiled = compile_exists_with_distinct_targets(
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
    );
    if !compiled.empty_result_set {
        let key = PlanShapeKey {
            mode: PlanCacheMode::Exists,
            dialect,
            table: schema.table.clone(),
            joins: build_join_shapes(joins),
            select_items: build_select_item_shapes(schema, joins, eff_select),
            filter: build_filter_shape(schema, joins, filter),
            group_by: build_group_by_shapes(group_by),
            having: build_filter_shape(schema, joins, having),
            order_by: Vec::new(),
            reversed: false,
            distinct: sliced_distinct,
            distinct_on: eff_distinct_on.to_vec(),
            slice,
            for_update: for_update.cloned(),
        };
        let sql_to_store = compiled.sql.clone();
        PLAN_CACHE.with(|cell| {
            cell.borrow_mut().insert(hash, key, sql_to_store);
        });
    }
    Some(compiled)
}

pub fn compile_aggregate_items_cached(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    items: &[SelectItem],
    filter: &FilterNode,
    force_empty: bool,
    elide_empty: bool,
) -> Option<CompiledQuery> {
    if items.is_empty()
        || force_empty
        || filter.needs_simplify()
        || matches!(filter, FilterNode::AlwaysFalse)
    {
        return None;
    }

    let mut h = FastHasher::new();
    h.write_u8(4);
    h.write_bool(elide_empty);
    hash_dialect(&mut h, dialect);
    h.write_str(&schema.table);
    if !hash_joins(&mut h, joins)
        || !hash_select_items(&mut h, schema, joins, items)
        || !hash_filter(&mut h, schema, joins, filter, false)
    {
        return None;
    }
    let hash = h.finish();

    let hit_sql = PLAN_CACHE.with(|cell| {
        cell.borrow_mut().lookup_with(hash, |k| {
            k.mode == PlanCacheMode::Aggregate { elide_empty }
                && k.dialect == dialect
                && k.table == schema.table
                && matches_joins(&k.joins, joins)
                && matches_select_items(&k.select_items, schema, joins, items)
                && matches_filter(&k.filter, schema, joins, filter)
        })
    });

    if let Some(sql) = hit_sql {
        PLAN_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
        let mut params = Vec::new();
        extract_select_item_params(items, dialect, &mut params);
        if !matches!(filter, FilterNode::AlwaysTrue) {
            extract_filter_params(filter, dialect, &mut params);
        }
        return Some(CompiledQuery {
            empty_result_set: false,
            sql,
            params,
        });
    }

    PLAN_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);
    let compiled = compile_aggregate_items(
        schema,
        joins,
        dialect,
        items,
        filter,
        force_empty,
        elide_empty,
    );
    if !compiled.empty_result_set {
        let key = PlanShapeKey {
            mode: PlanCacheMode::Aggregate { elide_empty },
            dialect,
            table: schema.table.clone(),
            joins: build_join_shapes(joins),
            select_items: build_select_item_shapes(schema, joins, items),
            filter: build_filter_shape(schema, joins, filter),
            group_by: Vec::new(),
            having: FilterShape::AlwaysTrue,
            order_by: Vec::new(),
            reversed: false,
            distinct: false,
            distinct_on: Vec::new(),
            slice: SliceSpec::default(),
            for_update: None,
        };
        let sql_to_store = compiled.sql.clone();
        PLAN_CACHE.with(|cell| {
            cell.borrow_mut().insert(hash, key, sql_to_store);
        });
    }
    Some(compiled)
}

/// Compiles or fetches from the thread-local plan cache a simple unjoined
/// scalar `UPDATE "t" SET "c1" = %s, ... [WHERE ...]` statement and extracts
/// the `WHERE` parameters in exact compile-time traversal order.
pub fn compile_simple_update_cached(
    schema: &TableSchema,
    dialect: Dialect,
    set_cols: &[&str],
    filter: &FilterNode,
    force_empty: bool,
) -> Option<(bool, String, Vec<SqlParam>)> {
    if set_cols.is_empty() || force_empty {
        return Some((true, String::new(), Vec::new()));
    }
    let simplified_owned;
    let simplified: &FilterNode = if filter.needs_simplify() {
        simplified_owned = filter.clone().simplify();
        &simplified_owned
    } else {
        filter
    };
    if matches!(simplified, FilterNode::AlwaysFalse) {
        return Some((true, String::new(), Vec::new()));
    }

    let mut h = FastHasher::new();
    h.write_u8(5);
    hash_dialect(&mut h, dialect);
    h.write_str(&schema.table);
    h.write_usize(set_cols.len());
    for col in set_cols {
        h.write_str(col);
    }
    let cacheable = hash_filter(&mut h, schema, &[], simplified, false);

    if cacheable {
        let hash = h.finish();
        let hit_sql = PLAN_CACHE.with(|cell| {
            cell.borrow_mut().lookup_with(hash, |k| {
                let cols_match = match &k.mode {
                    PlanCacheMode::Update { set_cols: kcols } => {
                        kcols.len() == set_cols.len()
                            && kcols.iter().zip(set_cols.iter()).all(|(a, b)| a == b)
                    }
                    _ => false,
                };
                cols_match
                    && k.dialect == dialect
                    && k.table == schema.table
                    && matches_filter(&k.filter, schema, &[], simplified)
            })
        });

        if let Some(sql) = hit_sql {
            PLAN_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
            let mut where_params = Vec::new();
            if !matches!(simplified, FilterNode::AlwaysTrue) {
                extract_filter_params(simplified, dialect, &mut where_params);
            }
            return Some((false, sql, where_params));
        }

        PLAN_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);
        let (sql, where_params) = render_simple_update_sql(schema, dialect, set_cols, simplified);
        let key = PlanShapeKey {
            mode: PlanCacheMode::Update {
                set_cols: set_cols.iter().map(|s| (*s).to_owned()).collect(),
            },
            dialect,
            table: schema.table.clone(),
            joins: Vec::new(),
            select_items: Vec::new(),
            filter: build_filter_shape(schema, &[], simplified),
            group_by: Vec::new(),
            having: FilterShape::AlwaysTrue,
            order_by: Vec::new(),
            reversed: false,
            distinct: false,
            distinct_on: Vec::new(),
            slice: SliceSpec::default(),
            for_update: None,
        };
        let sql_to_store = sql.clone();
        PLAN_CACHE.with(|cell| {
            cell.borrow_mut().insert(hash, key, sql_to_store);
        });
        return Some((false, sql, where_params));
    }

    let (sql, where_params) = render_simple_update_sql(schema, dialect, set_cols, simplified);
    Some((false, sql, where_params))
}

fn render_simple_update_sql(
    schema: &TableSchema,
    dialect: Dialect,
    set_cols: &[&str],
    simplified_filter: &FilterNode,
) -> (String, Vec<SqlParam>) {
    let mut sql = String::with_capacity(96 + set_cols.len() * 24);
    let mut where_params = Vec::new();
    let mut subq_counter = 0usize;
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, &schema.table);
    sql.push_str(" SET ");
    for (idx, col) in set_cols.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = %s");
    }
    if !matches!(simplified_filter, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &[], false, simplified_filter);
        sql.push_str(" WHERE ");
        render_expr_ctx(
            &mut sql,
            &mut where_params,
            dialect,
            schema,
            &schema.table,
            &[],
            None,
            &mut subq_counter,
            &compiled,
        );
    }
    (sql, where_params)
}

pub fn get_plan_cache_stats_raw() -> (u64, u64) {
    (
        PLAN_CACHE_HITS.load(Ordering::Relaxed),
        PLAN_CACHE_MISSES.load(Ordering::Relaxed),
    )
}

pub fn reset_plan_cache_stats_raw(clear_cache: bool) {
    PLAN_CACHE_HITS.store(0, Ordering::Relaxed);
    PLAN_CACHE_MISSES.store(0, Ordering::Relaxed);
    if clear_cache {
        clear_plan_cache_raw();
    }
}

pub fn clear_plan_cache_raw() {
    PLAN_CACHE.with(|cell| cell.borrow_mut().clear());
}

#[cfg(feature = "python")]
pub mod py_plan_cache {
    use pyo3::prelude::*;

    use super::{clear_plan_cache_raw, get_plan_cache_stats_raw, reset_plan_cache_stats_raw};

    #[pyfunction]
    pub fn get_plan_cache_stats() -> (u64, u64) {
        get_plan_cache_stats_raw()
    }

    #[pyfunction]
    #[pyo3(signature = (clear_cache=false))]
    pub fn reset_plan_cache_stats(clear_cache: bool) {
        reset_plan_cache_stats_raw(clear_cache);
    }

    #[pyfunction]
    pub fn clear_plan_cache() {
        clear_plan_cache_raw();
    }

    pub fn register_plan_cache(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(get_plan_cache_stats, m)?)?;
        m.add_function(wrap_pyfunction!(reset_plan_cache_stats, m)?)?;
        m.add_function(wrap_pyfunction!(clear_plan_cache, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;
    use crate::compiler::{
        compile_aggregate_items, compile_count_with_distinct_targets,
        compile_exists_with_distinct_targets, compile_select_with_distinct_targets,
    };

    fn test_schema(nullable_score: bool) -> TableSchema {
        let mut nullable_by_col = HashMap::new();
        nullable_by_col.insert("id".to_string(), false);
        nullable_by_col.insert("name".to_string(), false);
        nullable_by_col.insert("score".to_string(), nullable_score);
        nullable_by_col.insert("author_id".to_string(), true);
        TableSchema {
            table: "books".to_string(),
            nullable_by_col,
            default_columns: vec![
                "id".to_string(),
                "name".to_string(),
                "score".to_string(),
                "author_id".to_string(),
            ],
            default_ordering: Vec::new(),
            pk_column: "id".to_string(),
        }
    }

    fn base_select() -> Vec<SelectItem> {
        vec![
            SelectItem::Col(ColRef::base("id")),
            SelectItem::Col(ColRef::base("name")),
            SelectItem::Col(ColRef::base("score")),
        ]
    }

    #[test]
    fn cached_bitwise_operations_keep_the_operator_and_bind_new_values() {
        let schema = test_schema(true);
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            for operand in [2, 7] {
                for (op, symbol) in [
                    (ArithOp::BitAnd, "&"),
                    (ArithOp::BitOr, "|"),
                    (ArithOp::BitXor, "#"),
                    (ArithOp::ShiftLeft, "<<"),
                    (ArithOp::ShiftRight, ">>"),
                ] {
                    let item = SelectItem::Expr {
                        alias: "bits".into(),
                        expr: ScalarExpr::BinOp {
                            op,
                            left: Box::new(ScalarExpr::Col(ColRef::base("score"))),
                            right: Box::new(ScalarExpr::Lit(SqlParam::Int(operand))),
                        },
                    };
                    let query = compile_select_cached(
                        &schema,
                        &[],
                        dialect,
                        &[item],
                        &FilterNode::AlwaysTrue,
                        &[],
                        &FilterNode::AlwaysTrue,
                        &[],
                        false,
                        false,
                        &[],
                        SliceSpec::default(),
                        false,
                        None,
                    )
                    .expect("bitwise expression should be cacheable");
                    let expected = if dialect == Dialect::Sqlite && op == ArithOp::BitXor {
                        "BITXOR(\"books\".\"score\", %s)".to_string()
                    } else {
                        format!("\"books\".\"score\" {symbol} %s")
                    };
                    assert!(query.sql.contains(&expected), "{}", query.sql);
                    assert_eq!(query.params, vec![SqlParam::Int(operand)]);
                }
            }
        }
    }

    #[test]
    fn select_cache_hits_and_matches_direct_compiler() {
        reset_plan_cache_stats_raw(true);
        let schema = test_schema(true);
        let sel = base_select();
        let f1 = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Contains("alpha_10%".to_string()),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("score"),
                lookup: Lookup::InList(vec![SqlParam::Int(1), SqlParam::Null, SqlParam::Int(2)]),
            }),
        );
        let f2 = FilterNode::And(
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Contains("beta".to_string()),
            }),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("score"),
                lookup: Lookup::InList(vec![SqlParam::Int(9), SqlParam::Int(10)]),
            }),
        );
        let order = vec![OrderTerm {
            target: OrderTarget::Col(ColRef::base("id")),
            descending: true,
            nulls_first: Some(false),
        }];
        let slice = SliceSpec {
            start: 5,
            stop: Some(25),
        };

        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            let direct1 = compile_select_with_distinct_targets(
                &schema,
                &[],
                dialect,
                &sel,
                &f1,
                &[],
                &FilterNode::AlwaysTrue,
                &order,
                false,
                false,
                &[],
                slice,
                false,
                None,
            );
            let cached1 = compile_select_cached(
                &schema,
                &[],
                dialect,
                &sel,
                &f1,
                &[],
                &FilterNode::AlwaysTrue,
                &order,
                false,
                false,
                &[],
                slice,
                false,
                None,
            )
            .expect("eligible");
            assert_eq!(cached1, direct1);

            let direct2 = compile_select_with_distinct_targets(
                &schema,
                &[],
                dialect,
                &sel,
                &f2,
                &[],
                &FilterNode::AlwaysTrue,
                &order,
                false,
                false,
                &[],
                slice,
                false,
                None,
            );
            let cached2 = compile_select_cached(
                &schema,
                &[],
                dialect,
                &sel,
                &f2,
                &[],
                &FilterNode::AlwaysTrue,
                &order,
                false,
                false,
                &[],
                slice,
                false,
                None,
            )
            .expect("eligible");
            assert_eq!(cached2, direct2);
        }
        let (hits, misses) = get_plan_cache_stats_raw();
        assert!(hits >= 2, "expected cache hits across dialects, got {hits}");
        assert!(misses >= 2, "expected initial misses, got {misses}");
    }

    #[test]
    fn adversarial_shape_collisions_never_share_sql() {
        clear_plan_cache_raw();
        let schema_null = test_schema(true);
        let schema_nonnull = test_schema(false);
        let sel = base_select();

        let exact_val = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::Exact(SqlParam::Int(7)),
        };
        let exact_null = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::Exact(SqlParam::Null),
        };
        let in_1 = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::InList(vec![SqlParam::Int(1)]),
        };
        let in_2 = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::InList(vec![SqlParam::Int(1), SqlParam::Int(2)]),
        };
        let in_3 = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::InList(vec![SqlParam::Int(1), SqlParam::Int(2), SqlParam::Int(3)]),
        };
        let neg_eq = FilterNode::Not(Box::new(exact_val.clone()));

        let fu_plain = SelectForUpdateSpec {
            nowait: false,
            skip_locked: false,
            no_key: false,
            of_join_keys: Vec::new(),
        };
        let fu_skip = SelectForUpdateSpec {
            nowait: false,
            skip_locked: true,
            no_key: true,
            of_join_keys: vec![None],
        };

        let cases: Vec<(
            &TableSchema,
            Dialect,
            &FilterNode,
            Vec<OrderTerm>,
            bool,
            bool,
            SliceSpec,
            Option<&SelectForUpdateSpec>,
        )> = vec![
            (&schema_null, Dialect::Sqlite, &exact_val, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Sqlite, &exact_null, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Postgres, &exact_val, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Sqlite, &in_1, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Sqlite, &in_2, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Sqlite, &in_3, vec![], false, false, SliceSpec::default(), None),
            (&schema_null, Dialect::Sqlite, &neg_eq, vec![], false, false, SliceSpec::default(), None),
            (&schema_nonnull, Dialect::Sqlite, &neg_eq, vec![], false, false, SliceSpec::default(), None),
            (
                &schema_null,
                Dialect::Postgres,
                &exact_val,
                vec![OrderTerm {
                    target: OrderTarget::Col(ColRef::base("score")),
                    descending: false,
                    nulls_first: Some(true),
                }],
                false,
                false,
                SliceSpec::default(),
                None,
            ),
            (
                &schema_null,
                Dialect::Postgres,
                &exact_val,
                vec![OrderTerm {
                    target: OrderTarget::Col(ColRef::base("score")),
                    descending: true,
                    nulls_first: Some(false),
                }],
                true,
                true,
                SliceSpec { start: 2, stop: Some(10) },
                Some(&fu_plain),
            ),
            (
                &schema_null,
                Dialect::Postgres,
                &exact_val,
                vec![OrderTerm {
                    target: OrderTarget::Col(ColRef::base("score")),
                    descending: true,
                    nulls_first: Some(false),
                }],
                true,
                true,
                SliceSpec { start: 2, stop: Some(10) },
                Some(&fu_skip),
            ),
        ];

        for (sch, dialect, flt, ord, rev, dist, slice, fu) in cases {
            let expected = compile_select_with_distinct_targets(
                sch,
                &[],
                dialect,
                &sel,
                flt,
                &[],
                &FilterNode::AlwaysTrue,
                &ord,
                rev,
                dist,
                &[],
                slice,
                false,
                fu,
            );
            let actual = compile_select_cached(
                sch,
                &[],
                dialect,
                &sel,
                flt,
                &[],
                &FilterNode::AlwaysTrue,
                &ord,
                rev,
                dist,
                &[],
                slice,
                false,
                fu,
            )
            .expect("eligible");
            assert_eq!(actual, expected);
        }
    }

    #[test]
    fn cached_decimal_defaults_preserve_casts_and_parameter_indices() {
        let schema = test_schema(true);
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            for (index, sqlite_as_real) in [false, true, false, true].into_iter().enumerate() {
                let param = SqlParam::DecimalDefault { index, sqlite_as_real };
                let items = [SelectItem::Agg(AggSpec {
                    alias: "amount".to_string(),
                    func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
                    default_val: Some(param.clone()),
                    filter: None,
                })];
                let compiled = compile_aggregate_items_cached(
                    &schema, &[], dialect, &items, &FilterNode::AlwaysTrue, false, true,
                )
                .expect("cacheable aggregate");
                let expected = match (dialect, sqlite_as_real) {
                    (Dialect::Sqlite, true) => "CAST(%s AS REAL)",
                    (Dialect::Sqlite, false) => "CAST(%s AS NUMERIC)",
                    (Dialect::Postgres, _) => ", %s)",
                };
                assert!(compiled.sql.contains(expected), "{}", compiled.sql);
                assert_eq!(compiled.params, vec![param]);
            }
        }
    }

    #[test]
    fn reversed_order_cache_distinguishes_fixed_columns() {
        let schema = test_schema(true);
        let reversed = |target| {
            compile_select_cached(
                &schema,
                &[],
                Dialect::Postgres,
                &[SelectItem::Col(ColRef::base("score"))],
                &FilterNode::AlwaysTrue,
                &[],
                &FilterNode::AlwaysTrue,
                &[OrderTerm {
                    target,
                    descending: false,
                    nulls_first: Some(false),
                }],
                true,
                false,
                &[],
                SliceSpec::default(),
                false,
                None,
            )
            .unwrap()
            .sql
        };
        let score = ColRef::base("score");
        let ordinary = reversed(OrderTarget::Col(score.clone()));
        assert!(ordinary.ends_with(" DESC NULLS FIRST"));
        let fixed = reversed(OrderTarget::FixedCol(score.clone()));
        assert!(fixed.ends_with(" ASC NULLS LAST"));
        assert_eq!(reversed(OrderTarget::Col(score)), ordinary);
    }

    #[test]
    fn grouped_cache_distinguishes_managed_primary_keys() {
        let schema = test_schema(true);
        let select = |dialect, key| {
            compile_select_cached(
                &schema,
                &[],
                dialect,
                &[
                    SelectItem::Col(ColRef::base("id")),
                    SelectItem::Col(ColRef::base("score")),
                ],
                &FilterNode::AlwaysTrue,
                &[key, GroupByTerm::Col(ColRef::base("score"))],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                &[],
                SliceSpec::default(),
                false,
                None,
            )
            .unwrap()
            .sql
        };
        let id = ColRef::base("id");
        let pk = GroupByTerm::PrimaryKey(id.clone());
        let plain = GroupByTerm::Col(id);
        let managed = select(Dialect::Postgres, pk.clone());
        assert!(managed.ends_with(r#"GROUP BY "books"."id""#));
        let full = r#"GROUP BY "books"."id", "books"."score""#;
        assert!(select(Dialect::Postgres, plain).ends_with(full));
        assert!(select(Dialect::Sqlite, pk.clone()).ends_with(full));
        assert_eq!(select(Dialect::Postgres, pk), managed);
    }

    #[test]
    fn grouped_count_cache_keeps_additional_projection_columns() {
        let schema = test_schema(true);
        let count = |column: &str| {
            compile_count_cached(
                &schema,
                &[],
                Dialect::Postgres,
                &[SelectItem::Col(ColRef::base(column))],
                &FilterNode::AlwaysTrue,
                &[GroupByTerm::Col(ColRef::base("score"))],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                &[],
                SliceSpec::default(),
                false,
            )
            .unwrap()
            .sql
        };
        let expanded = count("id");
        let original = count("score");
        assert!(expanded.contains(r#"GROUP BY "books"."score", "books"."id""#));
        assert!(!original.contains(r#""books"."id""#));
        assert_eq!(expanded, count("id"));
        assert_eq!(original, count("score"));
    }

    #[test]
    fn empty_aggregate_filter_keeps_only_the_projected_parameters() {
        let items = [SelectItem::Agg(AggSpec {
            alias: "n".into(),
            func: AggFunc::Count {
                expr: ScalarExpr::Lit(SqlParam::Int(42)),
                distinct: false,
            },
            default_val: None,
            filter: Some(Box::new(FilterNode::AlwaysFalse)),
        })];
        let schema = test_schema(false);
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            for id in [1, 2] {
                let filter = FilterNode::Atom {
                    col_ref: ColRef::base("id"),
                    lookup: Lookup::Exact(SqlParam::Int(id)),
                };
                let query = compile_aggregate_items_cached(
                    &schema,
                    &[],
                    dialect,
                    &items,
                    &filter,
                    false,
                    true,
                )
                .unwrap_or_else(|| {
                    compile_aggregate_items(&schema, &[], dialect, &items, &filter, false, true)
                });
                assert_eq!(
                    query.sql,
                    r#"SELECT %s AS "n" FROM "books" WHERE "books"."id" = %s LIMIT 1"#
                );
                assert_eq!(query.params, vec![SqlParam::Int(0), SqlParam::Int(id)]);
            }
        }
    }

    #[test]
    fn sliced_distinct_on_exists_keeps_projection_parameters_without_ordering() {
        clear_plan_cache_raw();
        let schema = test_schema(true);
        for value in [3, 8] {
            let item = SelectItem::Expr {
                alias: "marker".into(),
                expr: ScalarExpr::Lit(SqlParam::Int(value)),
            };
            let query = compile_exists_cached(
                &schema,
                &[],
                Dialect::Postgres,
                &[item],
                &FilterNode::AlwaysTrue,
                &[],
                &FilterNode::AlwaysTrue,
                &[OrderTerm {
                    target: OrderTarget::Col(ColRef::base("score")),
                    descending: true,
                    nulls_first: None,
                }],
                false,
                true,
                &[DistinctOnTarget::Col(ColRef::base("id"))],
                SliceSpec {
                    start: 1,
                    stop: Some(3),
                },
                false,
                None,
            )
            .expect("cacheable sliced exists");
            assert_eq!(
                query.sql,
                r#"SELECT DISTINCT ON ("books"."id") %s AS "marker", 1 AS "a" FROM "books" LIMIT 1 OFFSET 1"#
            );
            assert_eq!(query.params, vec![SqlParam::Int(value)]);
        }
    }

    #[test]
    fn cached_boolean_filters_keep_values_and_parameter_positions() {
        let schema = test_schema(true);
        let select = base_select();
        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            for (value, id) in [(true, 1), (false, 2), (true, 3), (false, 4)] {
                let filter = FilterNode::And(
                    Box::new(FilterNode::Atom {
                        col_ref: ColRef::base("score"),
                        lookup: Lookup::Exact(SqlParam::Bool(value)),
                    }),
                    Box::new(FilterNode::Atom {
                        col_ref: ColRef::base("id"),
                        lookup: Lookup::Gt(SqlParam::Int(id)),
                    }),
                );
                let compiled = compile_count_cached(
                    &schema,
                    &[],
                    dialect,
                    &select,
                    &filter,
                    &[],
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    &[],
                    SliceSpec::default(),
                    false,
                )
                .expect("cacheable count");
                if dialect == Dialect::Sqlite {
                    let predicate = if value {
                        "\"score\" = 1"
                    } else {
                        "\"score\" = 0"
                    };
                    assert!(compiled.sql.contains(predicate));
                    assert_eq!(compiled.params, vec![SqlParam::Int(id)]);
                } else {
                    assert_eq!(
                        compiled.params,
                        vec![SqlParam::Bool(value), SqlParam::Int(id)]
                    );
                }
            }
        }
    }

    #[test]
    fn count_exists_and_aggregate_cache_match_direct_compiler() {
        clear_plan_cache_raw();
        let schema = test_schema(true);
        let sel = base_select();
        let f1 = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::Gte(SqlParam::Int(10)),
        };
        let f2 = FilterNode::Atom {
            col_ref: ColRef::base("score"),
            lookup: Lookup::Gte(SqlParam::Int(50)),
        };

        for dialect in [Dialect::Sqlite, Dialect::Postgres] {
            for flt in [&f1, &f2] {
                let dc = compile_count_with_distinct_targets(
                    &schema,
                    &[],
                    dialect,
                    &sel,
                    flt,
                    &[],
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    &[],
                    SliceSpec::default(),
                    false,
                );
                let cc = compile_count_cached(
                    &schema,
                    &[],
                    dialect,
                    &sel,
                    flt,
                    &[],
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    &[],
                    SliceSpec::default(),
                    false,
                )
                .expect("eligible count");
                assert_eq!(cc, dc);

                let de = compile_exists_with_distinct_targets(
                    &schema,
                    &[],
                    dialect,
                    &sel,
                    flt,
                    &[],
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    &[],
                    SliceSpec::default(),
                    false,
                    None,
                );
                let ce = compile_exists_cached(
                    &schema,
                    &[],
                    dialect,
                    &sel,
                    flt,
                    &[],
                    &FilterNode::AlwaysTrue,
                    &[],
                    false,
                    false,
                    &[],
                    SliceSpec::default(),
                    false,
                    None,
                )
                .expect("eligible exists");
                assert_eq!(ce, de);

                let agg_items = vec![
                    SelectItem::Agg(AggSpec {
                        alias: "n".to_string(),
                        func: AggFunc::CountStar,
                        default_val: None,
                        filter: Some(Box::new(FilterNode::Atom {
                            col_ref: ColRef::base("name"),
                            lookup: Lookup::StartsWith("A".to_string()),
                        })),
                    }),
                    SelectItem::Agg(AggSpec {
                        alias: "total".to_string(),
                        func: AggFunc::Sum(ScalarExpr::Col(ColRef::base("score"))),
                        default_val: Some(SqlParam::Int(0)),
                        filter: None,
                    }),
                ];
                let da = compile_aggregate_items(
                    &schema,
                    &[],
                    dialect,
                    &agg_items,
                    flt,
                    false,
                    true,
                );
                let ca = compile_aggregate_items_cached(
                    &schema,
                    &[],
                    dialect,
                    &agg_items,
                    flt,
                    false,
                    true,
                )
                .expect("eligible agg");
                assert_eq!(ca, da);
            }
        }
    }

    #[test]
    fn cache_eviction_handles_more_than_512_distinct_shapes() {
        clear_plan_cache_raw();
        let schema = test_schema(true);
        let sel = base_select();
        for i in 0..700usize {
            let flt = FilterNode::Atom {
                col_ref: ColRef::base("score"),
                lookup: Lookup::Exact(SqlParam::Int(i as i64)),
            };
            let slice = SliceSpec {
                start: i,
                stop: Some(i + 10),
            };
            let expected = compile_select_with_distinct_targets(
                &schema,
                &[],
                Dialect::Postgres,
                &sel,
                &flt,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                &[],
                slice,
                false,
                None,
            );
            let actual = compile_select_cached(
                &schema,
                &[],
                Dialect::Postgres,
                &sel,
                &flt,
                &[],
                &FilterNode::AlwaysTrue,
                &[],
                false,
                false,
                &[],
                slice,
                false,
                None,
            )
            .expect("eligible");
            assert_eq!(actual, expected);
        }
    }
}
