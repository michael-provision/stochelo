use crate::compiler::{
    compile_combinator_leaf, push_limit_offset, quote_identifier, CompiledQuery,
};
use crate::ir::{Dialect, SliceSpec, SqlParam, SubqueryPlan};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CombinatorOp {
    Union,
    UnionAll,
    Intersection,
    Difference,
}

impl CombinatorOp {
    pub fn from_name(op: &str, all: bool) -> Option<Self> {
        match (op, all) {
            ("union", false) => Some(Self::Union),
            ("union", true) => Some(Self::UnionAll),
            ("intersection", false) => Some(Self::Intersection),
            ("difference", false) => Some(Self::Difference),
            _ => None,
        }
    }

    pub fn sql_keyword(self) -> &'static str {
        match self {
            Self::Union => "UNION",
            Self::UnionAll => "UNION ALL",
            Self::Intersection => "INTERSECT",
            Self::Difference => "EXCEPT",
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum CombinatorBranch {
    Leaf(Box<SubqueryPlan>),
    Compound(Box<CombinatorPlan>),
}

#[derive(Debug, Clone, PartialEq)]
pub struct CombinatorOrderTerm {
    pub col_index: usize,
    pub descending: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct CombinatorPlan {
    pub op: CombinatorOp,
    pub branches: Vec<CombinatorBranch>,
    pub order_by: Vec<CombinatorOrderTerm>,
    pub reversed: bool,
    pub slice: SliceSpec,
    pub force_empty: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CombinatorCompileError {
    LimitInCompoundSubquery,
    OrderByInCompoundSubquery,
}

impl CombinatorCompileError {
    pub fn code(self) -> &'static str {
        match self {
            Self::LimitInCompoundSubquery => "limit_in_compound_subquery",
            Self::OrderByInCompoundSubquery => "order_by_in_compound_subquery",
        }
    }
}

impl CombinatorPlan {
    pub fn visit_subqueries(&self, f: &mut impl FnMut(&SubqueryPlan)) {
        for branch in &self.branches {
            match branch {
                CombinatorBranch::Leaf(subq) => f(subq),
                CombinatorBranch::Compound(sub_plan) => sub_plan.visit_subqueries(f),
            }
        }
    }

    pub fn visit_subqueries_mut(&mut self, f: &mut impl FnMut(&mut SubqueryPlan)) {
        for branch in &mut self.branches {
            match branch {
                CombinatorBranch::Leaf(subq) => f(subq),
                CombinatorBranch::Compound(sub_plan) => sub_plan.visit_subqueries_mut(f),
            }
        }
    }

    pub fn has_order_or_slice(&self) -> bool {
        !self.order_by.is_empty() || self.slice.is_sliced()
    }

    pub(crate) fn keeps_distinct_fields(&self) -> bool {
        if !self.slice.is_sliced() {
            return false;
        }
        let mut first = self.branches.first();
        while let Some(CombinatorBranch::Compound(child)) = first {
            first = child.branches.first();
        }
        matches!(first, Some(CombinatorBranch::Leaf(leaf)) if leaf.distinct)
    }

    pub(crate) fn clear_branch_ordering(&mut self) {
        for branch in &mut self.branches {
            match branch {
                CombinatorBranch::Leaf(subq) if !subq.slice.is_sliced() => {
                    subq.order_by.clear();
                    subq.reversed = false;
                    subq.schema.default_ordering.clear();
                }
                CombinatorBranch::Compound(child) if !child.slice.is_sliced() => {
                    child.order_by.clear();
                    child.reversed = false;
                    child.clear_branch_ordering();
                }
                _ => {}
            }
        }
    }

    pub fn is_statically_empty(&self) -> bool {
        if self.force_empty || self.slice.is_empty() || self.branches.is_empty() {
            return true;
        }
        let branch_empty = |b: &CombinatorBranch| match b {
            CombinatorBranch::Leaf(subq) => subq.is_statically_empty(),
            CombinatorBranch::Compound(sub_plan) => sub_plan.is_statically_empty(),
        };
        match self.op {
            CombinatorOp::Union | CombinatorOp::UnionAll => self.branches.iter().all(branch_empty),
            CombinatorOp::Intersection => self.branches.iter().any(branch_empty),
            CombinatorOp::Difference => branch_empty(&self.branches[0]),
        }
    }

    pub fn subquery_depth(&self) -> usize {
        self.branches
            .iter()
            .map(|b| match b {
                CombinatorBranch::Leaf(subq) => subq.subquery_depth(),
                CombinatorBranch::Compound(sub_plan) => sub_plan.subquery_depth(),
            })
            .max()
            .unwrap_or(0)
    }

    pub fn contains_json_object(&self) -> bool {
        let mut found = false;
        self.visit_subqueries(&mut |subq| {
            if !found && subq.contains_json_object() {
                found = true;
            }
        });
        found
    }
}

pub fn validate_combinator_dialect(
    plan: &CombinatorPlan,
    dialect: Dialect,
) -> Result<(), CombinatorCompileError> {
    if dialect == Dialect::Postgres {
        return Ok(());
    }
    for (index, branch) in plan.branches.iter().enumerate() {
        match branch {
            CombinatorBranch::Leaf(subq) => {
                if subq.slice.is_sliced() {
                    return Err(CombinatorCompileError::LimitInCompoundSubquery);
                }
                if !subq.order_by.is_empty()
                    || (!subq.group_by.is_empty() && !subq.schema.default_ordering.is_empty())
                {
                    return Err(CombinatorCompileError::OrderByInCompoundSubquery);
                }
            }
            CombinatorBranch::Compound(sub_plan) => {
                if sub_plan.slice.is_sliced() {
                    return Err(CombinatorCompileError::LimitInCompoundSubquery);
                }
                if !sub_plan.order_by.is_empty() {
                    return Err(CombinatorCompileError::OrderByInCompoundSubquery);
                }
                if index == 0
                    || matches!(plan.op, CombinatorOp::Union | CombinatorOp::UnionAll)
                    || !(plan.force_empty || plan.slice.is_empty())
                {
                    validate_combinator_dialect(sub_plan, dialect)?;
                }
            }
        }
    }
    Ok(())
}

fn push_combinator_order_by(out: &mut String, terms: &[CombinatorOrderTerm], reversed: bool) {
    if terms.is_empty() {
        return;
    }
    out.push_str(" ORDER BY ");
    for (idx, term) in terms.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        let col_alias = format!("col{}", term.col_index + 1);
        quote_identifier(out, &col_alias);
        let desc = term.descending ^ reversed;
        out.push_str(if desc { " DESC" } else { " ASC" });
    }
}

struct CompiledPart {
    sql: String,
    params: Vec<SqlParam>,
    is_compound: bool,
    has_order_or_slice: bool,
}

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Projection {
    Rows,
    Exists { has_fields: bool },
    FieldsAndConstant,
}

impl Projection {
    fn for_plan(self, plan: &CombinatorPlan) -> Self {
        if !matches!(plan.op, CombinatorOp::Union | CombinatorOp::UnionAll)
            || plan.slice.start != 0
            || plan.branches.iter().any(|branch| match branch {
                CombinatorBranch::Compound(_) => true,
                CombinatorBranch::Leaf(query) => query.distinct && query.slice.is_sliced(),
            })
        {
            return Self::Rows;
        }
        if matches!(self, Self::Exists { has_fields: true }) && plan.keeps_distinct_fields() {
            Self::FieldsAndConstant
        } else {
            self
        }
    }
}

fn compile_combinator_internal(
    plan: &CombinatorPlan,
    dialect: Dialect,
    projection: Projection,
) -> Result<CompiledQuery, CombinatorCompileError> {
    validate_combinator_dialect(plan, dialect)?;
    if plan.force_empty || plan.slice.is_empty() || plan.branches.is_empty() {
        return Ok(CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        });
    }

    let mut parts: Vec<CompiledPart> = Vec::with_capacity(plan.branches.len());

    for (idx, branch) in plan.branches.iter().enumerate() {
        let (compiled, is_compound, has_order_or_slice) = match branch {
            CombinatorBranch::Leaf(subq) => {
                let c = compile_combinator_leaf(subq, dialect, projection);
                let has_os = !subq.order_by.is_empty() || subq.slice.is_sliced();
                (c, false, has_os)
            }
            CombinatorBranch::Compound(sub_plan) => {
                let c =
                    compile_combinator_internal(sub_plan, dialect, projection.for_plan(sub_plan))?;
                let has_os = sub_plan.has_order_or_slice();
                (c, true, has_os)
            }
        };

        if compiled.empty_result_set {
            match plan.op {
                CombinatorOp::Union | CombinatorOp::UnionAll => continue,
                CombinatorOp::Intersection => {
                    return Ok(CompiledQuery {
                        empty_result_set: true,
                        sql: String::new(),
                        params: Vec::new(),
                    });
                }
                CombinatorOp::Difference => {
                    if idx == 0 {
                        return Ok(CompiledQuery {
                            empty_result_set: true,
                            sql: String::new(),
                            params: Vec::new(),
                        });
                    }
                    continue;
                }
            }
        }

        parts.push(CompiledPart {
            sql: compiled.sql,
            params: compiled.params,
            is_compound,
            has_order_or_slice,
        });
    }

    if parts.is_empty() {
        return Ok(CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        });
    }

    let mut sql = String::with_capacity(256 * parts.len());
    let mut params: Vec<SqlParam> = Vec::new();

    if parts.len() == 1 {
        let part = parts.into_iter().next().unwrap();
        let needs_subquery_wrap =
            (part.has_order_or_slice || part.is_compound) && plan.has_order_or_slice();
        let deduplicate = matches!(plan.op, CombinatorOp::Union | CombinatorOp::Difference)
            && plan.branches.len() > 1;
        if needs_subquery_wrap || deduplicate {
            if deduplicate {
                sql.push_str("SELECT DISTINCT * FROM (");
            } else {
                sql.push_str("SELECT * FROM (");
            }
            sql.push_str(&part.sql);
            sql.push_str(") subquery");
        } else {
            sql.push_str(&part.sql);
        }
        params.extend(part.params);
    } else {
        let keyword = plan.op.sql_keyword();
        for (idx, part) in parts.into_iter().enumerate() {
            if idx > 0 {
                sql.push(' ');
                sql.push_str(keyword);
                sql.push(' ');
            }
            match dialect {
                Dialect::Sqlite => {
                    if part.is_compound {
                        sql.push_str("SELECT * FROM (");
                        sql.push_str(&part.sql);
                        sql.push(')');
                    } else {
                        sql.push_str(&part.sql);
                    }
                }
                Dialect::Postgres => {
                    sql.push('(');
                    sql.push_str(&part.sql);
                    sql.push(')');
                }
            }
            params.extend(part.params);
        }
    }

    if projection == Projection::Rows {
        push_combinator_order_by(&mut sql, &plan.order_by, plan.reversed);
    }
    push_limit_offset(&mut sql, dialect, plan.slice);

    Ok(CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    })
}

pub fn compile_combinator_select(
    plan: &CombinatorPlan,
    dialect: Dialect,
) -> Result<CompiledQuery, CombinatorCompileError> {
    compile_combinator_internal(plan, dialect, Projection::Rows)
}

pub fn compile_combinator_count(
    plan: &CombinatorPlan,
    dialect: Dialect,
) -> Result<CompiledQuery, CombinatorCompileError> {
    compile_combinator_count_with_ordering(plan, dialect, false, None)
}

pub(crate) fn compile_combinator_count_with_ordering(
    plan: &CombinatorPlan,
    dialect: Dialect,
    clear_branches: bool,
    visible_columns: Option<usize>,
) -> Result<CompiledQuery, CombinatorCompileError> {
    let mut inner_plan = plan.clone();
    if !inner_plan.slice.is_sliced() {
        inner_plan.order_by.clear();
        inner_plan.reversed = false;
        if let Some(visible) = visible_columns {
            for branch in &mut inner_plan.branches {
                if let CombinatorBranch::Leaf(leaf) = branch {
                    leaf.select_items.truncate(visible);
                }
            }
        }
        if clear_branches {
            inner_plan.clear_branch_ordering();
        }
    }
    let inner = compile_combinator_internal(&inner_plan, dialect, Projection::Rows)?;
    if inner.empty_result_set {
        return Ok(inner);
    }
    Ok(CompiledQuery {
        empty_result_set: false,
        sql: format!("SELECT COUNT(*) FROM ({}) subquery", inner.sql),
        params: inner.params,
    })
}

fn clear_union_ordering(plan: &mut CombinatorPlan) {
    plan.order_by.clear();
    plan.reversed = false;
    if matches!(plan.op, CombinatorOp::Union | CombinatorOp::UnionAll) {
        for branch in &mut plan.branches {
            match branch {
                CombinatorBranch::Leaf(subq) if !subq.slice.is_sliced() => {
                    subq.order_by.clear();
                    subq.reversed = false;
                    subq.schema.default_ordering.clear();
                }
                CombinatorBranch::Compound(child) if !child.slice.is_sliced() => {
                    clear_union_ordering(child);
                }
                _ => {}
            }
        }
    }
}

pub fn compile_combinator_exists(
    plan: &CombinatorPlan,
    dialect: Dialect,
) -> Result<CompiledQuery, CombinatorCompileError> {
    compile_combinator_exists_with_projection(plan, dialect, false, false)
}

pub(crate) fn compile_combinator_exists_with_projection(
    plan: &CombinatorPlan,
    dialect: Dialect,
    has_fields: bool,
    clear_branches: bool,
) -> Result<CompiledQuery, CombinatorCompileError> {
    let mut exists_plan = plan.clone();
    clear_union_ordering(&mut exists_plan);
    if clear_branches {
        exists_plan.clear_branch_ordering();
    }
    exists_plan.slice = plan.slice.compose(SliceSpec {
        start: 0,
        stop: Some(1),
    });
    let projection = Projection::Exists { has_fields }.for_plan(plan);
    compile_combinator_internal(&exists_plan, dialect, projection)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::compiler::compile_select;
    use crate::ir::{
        ColRef, ExprCmpOp, FilterNode, JoinSpec, Lookup, OrderTarget, OrderTerm, ScalarExpr,
        SelectItem, TableSchema,
    };
    use std::collections::HashMap;

    fn number_schema() -> TableSchema {
        let mut nullable_by_col = HashMap::new();
        nullable_by_col.insert("id".to_string(), false);
        nullable_by_col.insert("num".to_string(), false);
        TableSchema {
            table: "numbers".to_string(),
            nullable_by_col,
            default_columns: vec!["id".to_string(), "num".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        }
    }

    fn make_leaf(filter: FilterNode, order_by: Vec<OrderTerm>, slice: SliceSpec) -> CombinatorBranch {
        let schema = number_schema();
        CombinatorBranch::Leaf(Box::new(SubqueryPlan {
            select_items: vec![
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::base("num")),
            ],
            schema,
            joins: vec![],
            filter,
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by,
            reversed: false,
            distinct: false,
            slice,
            force_empty: false,
        }))
    }

    #[test]
    fn sqlite_vs_postgres_parenthesization_and_set_ops() {
        let b1 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Lte(SqlParam::Int(2)),
            },
            vec![],
            SliceSpec::default(),
        );
        let b2 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Gte(SqlParam::Int(8)),
            },
            vec![],
            SliceSpec::default(),
        );

        let plan = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![b1.clone(), b2.clone()],
            order_by: vec![CombinatorOrderTerm {
                col_index: 1,
                descending: true,
            }],
            reversed: false,
            slice: SliceSpec {
                start: 1,
                stop: Some(4),
            },
            force_empty: false,
        };

        let sq = compile_combinator_select(&plan, Dialect::Sqlite).unwrap();
        assert!(!sq.empty_result_set);
        assert_eq!(
            sq.sql,
            "SELECT \"numbers\".\"id\" AS \"col1\", \"numbers\".\"num\" AS \"col2\" FROM \"numbers\" WHERE \"numbers\".\"num\" <= %s UNION SELECT \"numbers\".\"id\" AS \"col1\", \"numbers\".\"num\" AS \"col2\" FROM \"numbers\" WHERE \"numbers\".\"num\" >= %s ORDER BY \"col2\" DESC LIMIT 3 OFFSET 1"
        );
        assert_eq!(sq.params, vec![SqlParam::Int(2), SqlParam::Int(8)]);

        let pg = compile_combinator_select(&plan, Dialect::Postgres).unwrap();
        assert_eq!(
            pg.sql,
            "(SELECT \"numbers\".\"id\" AS \"col1\", \"numbers\".\"num\" AS \"col2\" FROM \"numbers\" WHERE \"numbers\".\"num\" <= %s) UNION (SELECT \"numbers\".\"id\" AS \"col1\", \"numbers\".\"num\" AS \"col2\" FROM \"numbers\" WHERE \"numbers\".\"num\" >= %s) ORDER BY \"col2\" DESC LIMIT 3 OFFSET 1"
        );

        let mut union_all = plan.clone();
        union_all.op = CombinatorOp::UnionAll;
        assert!(compile_combinator_select(&union_all, Dialect::Sqlite)
            .unwrap()
            .sql
            .contains(" UNION ALL "));

        let mut inter = plan.clone();
        inter.op = CombinatorOp::Intersection;
        assert!(compile_combinator_select(&inter, Dialect::Postgres)
            .unwrap()
            .sql
            .contains(") INTERSECT ("));

        let mut diff = plan;
        diff.op = CombinatorOp::Difference;
        assert!(compile_combinator_select(&diff, Dialect::Sqlite)
            .unwrap()
            .sql
            .contains(" EXCEPT "));
    }

    #[test]
    fn sqlite_rejects_subquery_order_and_slice_while_postgres_allows() {
        let ord_branch = make_leaf(
            FilterNode::AlwaysTrue,
            vec![OrderTerm {
                target: OrderTarget::Col(ColRef::base("num")),
                descending: false,
                nulls_first: None,
            }],
            SliceSpec::default(),
        );
        let sliced_branch = make_leaf(
            FilterNode::AlwaysTrue,
            vec![],
            SliceSpec {
                start: 0,
                stop: Some(2),
            },
        );
        let plain_branch = make_leaf(FilterNode::AlwaysTrue, vec![], SliceSpec::default());

        let plan_ord = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![ord_branch, plain_branch.clone()],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        assert_eq!(
            compile_combinator_select(&plan_ord, Dialect::Sqlite),
            Err(CombinatorCompileError::OrderByInCompoundSubquery)
        );
        let pg_ord = compile_combinator_select(&plan_ord, Dialect::Postgres).unwrap();
        assert!(pg_ord.sql.starts_with("(SELECT "));
        assert!(pg_ord.sql.contains("ORDER BY \"numbers\".\"num\" ASC) UNION ("));

        let plan_slice = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![sliced_branch, plain_branch],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec {
                start: 0,
                stop: Some(3),
            },
            force_empty: false,
        };
        assert_eq!(
            compile_combinator_select(&plan_slice, Dialect::Sqlite),
            Err(CombinatorCompileError::LimitInCompoundSubquery)
        );
        let pg_slice = compile_combinator_select(&plan_slice, Dialect::Postgres).unwrap();
        assert!(pg_slice.sql.contains("LIMIT 2) UNION ("));
        assert!(pg_slice.sql.ends_with(") LIMIT 3"));
    }

    #[test]
    fn grouped_distinct_branch_projects_default_sort_without_ordering_the_rows() {
        let mut grouped = make_leaf(FilterNode::AlwaysTrue, vec![], SliceSpec::default());
        let CombinatorBranch::Leaf(leaf) = &mut grouped else {
            unreachable!()
        };
        leaf.distinct = true;
        leaf.select_items.remove(0);
        leaf.group_by
            .push(crate::ir::GroupByTerm::Col(ColRef::base("num")));
        leaf.schema.default_ordering.push(OrderTerm {
            target: OrderTarget::Col(ColRef::base("id")),
            descending: false,
            nulls_first: None,
        });
        let query = compile_combinator_leaf(leaf, Dialect::Postgres, Projection::Rows);
        assert!(query.sql.contains("\"numbers\".\"id\" AS \"col2\""));
        assert!(
            query
                .sql
                .contains("GROUP BY \"numbers\".\"num\", \"numbers\".\"id\"")
        );
        assert!(!query.sql.contains("ORDER BY"));
    }

    #[test]
    fn validate_grouped_ordering_before_empty_compound_shortcut() {
        let mut grouped = make_leaf(FilterNode::AlwaysTrue, vec![], SliceSpec::default());
        let CombinatorBranch::Leaf(leaf) = &mut grouped else {
            unreachable!()
        };
        leaf.group_by
            .push(crate::ir::GroupByTerm::Col(ColRef::base("num")));
        leaf.schema.default_ordering.push(OrderTerm {
            target: OrderTarget::Col(ColRef::base("id")),
            descending: false,
            nulls_first: None,
        });
        let plan = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![grouped.clone(), grouped],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: true,
        };
        assert_eq!(
            compile_combinator_select(&plan, Dialect::Sqlite),
            Err(CombinatorCompileError::OrderByInCompoundSubquery)
        );
        assert!(compile_combinator_count_with_ordering(&plan, Dialect::Sqlite, true, None)
            .unwrap()
            .empty_result_set);
        assert!(compile_combinator_select(&plan, Dialect::Postgres)
            .unwrap()
            .empty_result_set);
    }

    #[test]
    fn nested_compound_wrapping_and_empty_short_circuits() {
        let b1 = make_leaf(FilterNode::AlwaysTrue, vec![], SliceSpec::default());
        let b2 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Gt(SqlParam::Int(1)),
            },
            vec![],
            SliceSpec::default(),
        );
        let empty = make_leaf(FilterNode::AlwaysFalse, vec![], SliceSpec::default());

        let inner_inter = CombinatorPlan {
            op: CombinatorOp::Intersection,
            branches: vec![b1.clone(), b2.clone()],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let outer_diff = CombinatorPlan {
            op: CombinatorOp::Difference,
            branches: vec![b1.clone(), CombinatorBranch::Compound(Box::new(inner_inter))],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };

        let sq = compile_combinator_select(&outer_diff, Dialect::Sqlite).unwrap();
        assert!(sq.sql.contains(" EXCEPT SELECT * FROM (SELECT "));

        let pg = compile_combinator_select(&outer_diff, Dialect::Postgres).unwrap();
        assert!(pg.sql.contains(") EXCEPT ((SELECT "));

        // Empty intersection -> static empty short-circuit
        let inter_empty = CombinatorPlan {
            op: CombinatorOp::Intersection,
            branches: vec![b1.clone(), empty.clone()],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        assert!(compile_combinator_select(&inter_empty, Dialect::Sqlite)
            .unwrap()
            .empty_result_set);

        // Empty first branch in EXCEPT -> static empty short-circuit
        let diff_empty_first = CombinatorPlan {
            op: CombinatorOp::Difference,
            branches: vec![empty.clone(), b1.clone()],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        assert!(compile_combinator_select(&diff_empty_first, Dialect::Postgres)
            .unwrap()
            .empty_result_set);

        // Empty second branch in EXCEPT -> elided, keeps first branch
        let diff_empty_second = CombinatorPlan {
            op: CombinatorOp::Difference,
            branches: vec![b1, empty],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let diff_res = compile_combinator_select(&diff_empty_second, Dialect::Sqlite).unwrap();
        assert!(!diff_res.empty_result_set);
        assert!(!diff_res.sql.contains("EXCEPT"));
    }

    #[test]
    fn combinator_count_and_exists_sql() {
        let b1 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Gte(SqlParam::Int(5)),
            },
            vec![],
            SliceSpec::default(),
        );
        let b2 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Lte(SqlParam::Int(5)),
            },
            vec![],
            SliceSpec::default(),
        );

        let union_plan = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![b1.clone(), b2.clone()],
            order_by: vec![CombinatorOrderTerm {
                col_index: 1,
                descending: true,
            }],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let cnt = compile_combinator_count(&union_plan, Dialect::Sqlite).unwrap();
        assert!(cnt.sql.starts_with("SELECT COUNT(*) FROM (SELECT "));
        assert!(!cnt.sql.contains("ORDER BY"));

        let visible_count = compile_combinator_count_with_ordering(
            &union_plan,
            Dialect::Sqlite,
            false,
            Some(1),
        )
        .unwrap();
        assert!(!visible_count.sql.contains("\"num\" AS \"col2\""));
        assert_eq!(cnt.sql.matches("\"num\" AS \"col2\"").count(), 2);
        assert_eq!(visible_count.params, cnt.params);

        let ex_union = compile_combinator_exists(&union_plan, Dialect::Sqlite).unwrap();
        assert!(!ex_union.sql.contains("\"id\""));
        assert_eq!(ex_union.sql.matches("LIMIT 1").count(), 1);
        assert!(ex_union.sql.starts_with("SELECT 1 AS \"a\" FROM "));

        let mut sliced = union_plan.clone();
        sliced.slice.start = 2;
        if let CombinatorBranch::Leaf(subq) = &mut sliced.branches[0] {
            subq.distinct = true;
            subq.order_by.push(OrderTerm {
                target: OrderTarget::Col(ColRef::base("id")),
                descending: false,
                nulls_first: None,
            });
        }
        let exists = compile_combinator_exists(&sliced, Dialect::Sqlite).unwrap();
        assert!(exists.sql.starts_with("SELECT DISTINCT "));
        assert_eq!(exists.sql.matches("\"id\" AS \"col1\"").count(), 2);
        assert!(!exists.sql.contains("ORDER BY"));
        assert!(exists.sql.ends_with(" LIMIT 1 OFFSET 2"));
        assert_eq!(sliced.order_by.len(), 1);
        let projected =
            compile_combinator_exists_with_projection(&sliced, Dialect::Postgres, true, false)
                .unwrap();
        assert!(projected.sql.contains("\"id\" AS \"col1\""));
        assert!(!projected.sql.contains("1 AS \"a\""));

        let mut nested = union_plan.clone();
        nested.branches[1] = CombinatorBranch::Compound(Box::new(sliced));
        let exists =
            compile_combinator_exists_with_projection(&nested, Dialect::Postgres, true, false)
                .unwrap();
        assert_eq!(exists.sql.matches("\"id\" AS \"col1\"").count(), 3);
        assert!(!exists.sql.contains("1 AS \"a\""));

        let inter_plan = CombinatorPlan {
            op: CombinatorOp::Intersection,
            branches: vec![b1, b2],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let ex_inter = compile_combinator_exists(&inter_plan, Dialect::Postgres).unwrap();
        assert!(ex_inter.sql.contains("\"id\" AS \"col1\""));
        assert!(ex_inter.sql.contains(") INTERSECT ("));
        assert!(ex_inter.sql.ends_with(" LIMIT 1"));
    }

    #[test]
    fn antijoin_not_exists_and_m2m_two_hop_compilation() {
        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("name".to_string(), false);
        let parent_schema = TableSchema {
            table: "parent".to_string(),
            nullable_by_col: parent_nulls,
            default_columns: vec!["id".to_string(), "name".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        let mut child_nulls = HashMap::new();
        child_nulls.insert("id".to_string(), false);
        child_nulls.insert("parent_id".to_string(), true);
        child_nulls.insert("score".to_string(), true);
        let child_schema = TableSchema {
            table: "child".to_string(),
            nullable_by_col: child_nulls,
            default_columns: vec!["id".to_string(), "parent_id".to_string(), "score".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        // Anti-join NOT EXISTS for Parent.objects.exclude(children__score=5)
        let corr_subq = SubqueryPlan {
            schema: child_schema,
            joins: vec![],
            select_items: vec![SelectItem::Col(ColRef::base("id"))],
            filter: FilterNode::And(
                Box::new(FilterNode::ExprCmp {
                    lhs: ScalarExpr::Col(ColRef::base("parent_id")),
                    op: ExprCmpOp::Eq,
                    rhs: Some(ScalarExpr::OuterCol {
                        col_ref: ColRef::base("id"),
                        depth: 1,
                    }),
                    guard_lhs_null: true,
                    guard_rhs_null: false,
                }),
                Box::new(FilterNode::Atom {
                    col_ref: ColRef::base("score"),
                    lookup: Lookup::Exact(SqlParam::Int(5)),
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
        let anti = compile_select(
            &parent_schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::Not(Box::new(FilterNode::Exists(Box::new(corr_subq)))),
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            anti.sql,
            "SELECT \"parent\".\"id\" FROM \"parent\" WHERE NOT EXISTS(SELECT 1 AS \"a\" FROM \"child\" AS \"u0\" WHERE (\"u0\".\"parent_id\" = \"parent\".\"id\" AND \"u0\".\"score\" = %s) LIMIT 1)"
        );
        assert_eq!(anti.params, vec![SqlParam::Int(5)]);

        // M2M 2-hop join: parent -> through -> topic with strict filter promotes both to INNER JOIN
        let mut th_nulls = HashMap::new();
        th_nulls.insert("parent_id".to_string(), false);
        th_nulls.insert("topic_id".to_string(), false);
        let mut tp_nulls = HashMap::new();
        tp_nulls.insert("id".to_string(), false);
        tp_nulls.insert("slug".to_string(), false);
        let m2m_joins = vec![
            JoinSpec {
                fk_name: "topics__through".to_string(),
                parent_join_key: None,
                fk_col: "id".to_string(),
                target_table: "parent_topics".to_string(),
                target_alias: "j1".to_string(),
                target_pk_col: "parent_id".to_string(),
                fk_nullable: true,
                target_nullable_by_col: th_nulls,
                extra_on: None,
            },
            JoinSpec {
                fk_name: "topics".to_string(),
                parent_join_key: Some("topics__through".to_string()),
                fk_col: "topic_id".to_string(),
                target_table: "topic".to_string(),
                target_alias: "j2".to_string(),
                target_pk_col: "id".to_string(),
                fk_nullable: true,
                target_nullable_by_col: tp_nulls,
                extra_on: None,
            },
        ];
        let m2m_res = compile_select(
            &parent_schema,
            &m2m_joins,
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &FilterNode::Atom {
                col_ref: ColRef::joined("topics", "slug"),
                lookup: Lookup::Exact(SqlParam::Str("rust".to_string())),
            },
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(m2m_res.sql.contains(
            "INNER JOIN \"parent_topics\" AS \"j1\" ON (\"parent\".\"id\" = \"j1\".\"parent_id\") INNER JOIN \"topic\" AS \"j2\" ON (\"j1\".\"topic_id\" = \"j2\".\"id\")"
        ));
    }

    #[test]
    fn combinator_with_joined_and_filtered_relation_branches() {
        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("name".to_string(), false);
        let parent_schema = TableSchema {
            table: "parent".to_string(),
            nullable_by_col: parent_nulls,
            default_columns: vec!["id".to_string(), "name".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        let mut child_nulls = HashMap::new();
        child_nulls.insert("id".to_string(), false);
        child_nulls.insert("parent_id".to_string(), false);
        child_nulls.insert("code".to_string(), false);

        let j_a = JoinSpec {
            fk_name: "fr_a".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "child".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "parent_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: child_nulls.clone(),
            extra_on: Some(FilterNode::Atom {
                col_ref: ColRef::joined("fr_a", "code"),
                lookup: Lookup::Exact(SqlParam::Str("A".to_string())),
            }),
        };
        let j_b = JoinSpec {
            fk_name: "fr_b".to_string(),
            parent_join_key: None,
            fk_col: "id".to_string(),
            target_table: "child".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "parent_id".to_string(),
            fk_nullable: true,
            target_nullable_by_col: child_nulls,
            extra_on: Some(FilterNode::Atom {
                col_ref: ColRef::joined("fr_b", "code"),
                lookup: Lookup::Exact(SqlParam::Str("B".to_string())),
            }),
        };

        let b1 = CombinatorBranch::Leaf(Box::new(SubqueryPlan {
            schema: parent_schema.clone(),
            joins: vec![j_a],
            select_items: vec![
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::joined("fr_a", "code")),
            ],
            filter: FilterNode::Atom {
                col_ref: ColRef::joined("fr_a", "id"),
                lookup: Lookup::IsNull(false),
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        }));
        let b2 = CombinatorBranch::Leaf(Box::new(SubqueryPlan {
            schema: parent_schema,
            joins: vec![j_b],
            select_items: vec![
                SelectItem::Col(ColRef::base("id")),
                SelectItem::Col(ColRef::joined("fr_b", "code")),
            ],
            filter: FilterNode::Atom {
                col_ref: ColRef::joined("fr_b", "id"),
                lookup: Lookup::IsNull(false),
            },
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        }));

        for (op, kw) in [
            (CombinatorOp::Union, "UNION"),
            (CombinatorOp::UnionAll, "UNION ALL"),
            (CombinatorOp::Intersection, "INTERSECT"),
            (CombinatorOp::Difference, "EXCEPT"),
        ] {
            let plan = CombinatorPlan {
                op,
                branches: vec![b1.clone(), b2.clone()],
                order_by: vec![],
                reversed: false,
                slice: SliceSpec::default(),
                force_empty: false,
            };
            let sq = compile_combinator_select(&plan, Dialect::Sqlite).unwrap();
            assert!(sq.sql.contains(&format!(" {kw} ")));
            assert_eq!(
                sq.params,
                vec![SqlParam::Str("A".to_string()), SqlParam::Str("B".to_string())]
            );
            let pg = compile_combinator_select(&plan, Dialect::Postgres).unwrap();
            assert!(pg.sql.contains(&format!(") {kw} (")));
            assert_eq!(
                pg.params,
                vec![SqlParam::Str("A".to_string()), SqlParam::Str("B".to_string())]
            );
            let cnt = compile_combinator_count(&plan, Dialect::Postgres).unwrap();
            assert!(cnt.sql.starts_with("SELECT COUNT(*) FROM ("));
            assert_eq!(
                cnt.params,
                vec![SqlParam::Str("A".to_string()), SqlParam::Str("B".to_string())]
            );
            let ex = compile_combinator_exists(&plan, Dialect::Sqlite).unwrap();
            assert_eq!(
                ex.params,
                vec![SqlParam::Str("A".to_string()), SqlParam::Str("B".to_string())]
            );
        }
    }

    #[test]
    fn combinator_subquery_in_sqlite_postgres_and_null_guard() {
        let mut nullable_by_col = HashMap::new();
        nullable_by_col.insert("id".to_string(), false);
        nullable_by_col.insert("score".to_string(), true);
        let outer_schema = TableSchema {
            table: "items".to_string(),
            nullable_by_col,
            default_columns: vec!["id".to_string(), "score".to_string()],
            default_ordering: vec![],
            pk_column: "id".to_string(),
        };

        let mut b1 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Lte(SqlParam::Int(2)),
            },
            vec![],
            SliceSpec::default(),
        );
        if let CombinatorBranch::Leaf(ref mut sq) = b1 {
            sq.select_items = vec![SelectItem::Col(ColRef::base("num"))];
        }
        let mut b2 = make_leaf(
            FilterNode::Atom {
                col_ref: ColRef::base("num"),
                lookup: Lookup::Gte(SqlParam::Int(8)),
            },
            vec![],
            SliceSpec::default(),
        );
        if let CombinatorBranch::Leaf(ref mut sq) = b2 {
            sq.select_items = vec![SelectItem::Col(ColRef::base("num"))];
        }

        let plain_comb = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![b1.clone(), b2.clone()],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let flt_pos = FilterNode::CombinatorSubquery {
            col_ref: ColRef::base("id"),
            subplan: Box::new(plain_comb.clone()),
        };
        let sq_pos = compile_select(
            &outer_schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt_pos,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_pos.sql.contains("\"items\".\"id\" IN (SELECT "));
        assert!(sq_pos.sql.contains(" UNION SELECT "));
        assert_eq!(sq_pos.params, vec![SqlParam::Int(2), SqlParam::Int(8)]);

        let pg_pos = compile_select(
            &outer_schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt_pos,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_pos.sql.contains("\"items\".\"id\" IN ((SELECT "));
        assert!(pg_pos.sql.contains(") UNION (SELECT "));

        // Ordered/sliced combinator wraps in SELECT "col1" FROM (...) subquery on SQLite
        let mut ord_comb = plain_comb.clone();
        ord_comb.order_by = vec![CombinatorOrderTerm {
            col_index: 0,
            descending: true,
        }];
        ord_comb.slice = SliceSpec {
            start: 0,
            stop: Some(2),
        };
        let flt_ord = FilterNode::CombinatorSubquery {
            col_ref: ColRef::base("id"),
            subplan: Box::new(ord_comb),
        };
        let sq_ord = compile_select(
            &outer_schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt_ord,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_ord.sql.contains("IN (SELECT \"col1\" FROM ("));
        assert!(sq_ord.sql.contains("ORDER BY \"col1\" DESC LIMIT 2) subquery)"));

        // Negated CombinatorSubquery on nullable column adds IS NOT NULL guard
        let flt_neg = FilterNode::Not(Box::new(FilterNode::CombinatorSubquery {
            col_ref: ColRef::base("score"),
            subplan: Box::new(plain_comb),
        }));
        let sq_neg = compile_select(
            &outer_schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &flt_neg,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_neg.sql.contains("WHERE NOT ((\"items\".\"score\" IN ("));
        assert!(sq_neg.sql.contains(" AND \"items\".\"score\" IS NOT NULL))"));

        // Statically empty combinator simplifies to AlwaysFalse (and NOT -> AlwaysTrue)
        let empty_comb = CombinatorPlan {
            op: CombinatorOp::Union,
            branches: vec![b1, b2],
            order_by: vec![],
            reversed: false,
            slice: SliceSpec::default(),
            force_empty: true,
        };
        assert!(empty_comb.is_statically_empty());
        let empty_flt = FilterNode::CombinatorSubquery {
            col_ref: ColRef::base("id"),
            subplan: Box::new(empty_comb),
        };
        assert_eq!(empty_flt.clone().simplify(), FilterNode::AlwaysFalse);
        assert_eq!(
            FilterNode::Not(Box::new(empty_flt)).simplify(),
            FilterNode::AlwaysTrue
        );
    }
}
