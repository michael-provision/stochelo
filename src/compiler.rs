use crate::ir::{
    choose_join_kind, ColRef, Dialect, FilterNode, JoinKind, JoinSpec, Lookup, OrderTerm,
    SliceSpec, SqlParam, TableSchema,
};

#[derive(Debug, Clone, PartialEq)]
pub struct CompiledQuery {
    pub empty_result_set: bool,
    pub sql: String,
    pub params: Vec<SqlParam>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum SqlExpr {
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
    IsNull(ColRef),
    IsNotNull(ColRef),
    And(Box<SqlExpr>, Box<SqlExpr>),
    Or(Box<SqlExpr>, Box<SqlExpr>),
    Not(Box<SqlExpr>),
    ConstTrue,
    ConstFalse,
}

pub fn quote_identifier(out: &mut String, identifier: &str) {
    out.push('"');
    for ch in identifier.chars() {
        if ch == '"' {
            out.push('"');
        }
        out.push(ch);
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

fn push_col_ref(
    out: &mut String,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
) {
    let (tbl, col) = resolve_col_qualifier(base_table, joins, col_ref);
    push_qualified_col(out, tbl, col);
}

fn col_ref_effective_nullable(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
) -> bool {
    match &col_ref.join_key {
        None => schema.is_nullable(&col_ref.col),
        Some(fk_name) => {
            for (spec, kind) in joins {
                if spec.fk_name == *fk_name {
                    return matches!(kind, JoinKind::LeftOuter)
                        || spec.is_target_col_nullable(&col_ref.col);
                }
            }
            true
        }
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
        FilterNode::And(left, right) => SqlExpr::And(
            Box::new(compile_filter(schema, joins, under_negation, left)),
            Box::new(compile_filter(schema, joins, under_negation, right)),
        ),
        FilterNode::Or(left, right) => SqlExpr::Or(
            Box::new(compile_filter(schema, joins, under_negation, left)),
            Box::new(compile_filter(schema, joins, under_negation, right)),
        ),
        FilterNode::Not(inner) => {
            SqlExpr::Not(Box::new(compile_filter(schema, joins, true, inner)))
        }
        FilterNode::AlwaysTrue => SqlExpr::ConstTrue,
        FilterNode::AlwaysFalse => SqlExpr::ConstFalse,
    }
}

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

pub fn render_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    expr: &SqlExpr,
) {
    match expr {
        SqlExpr::Eq(col_ref, v) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" = %s");
            params.push(v.clone());
        }
        SqlExpr::IExact(col_ref, s) => match dialect {
            Dialect::Sqlite => {
                push_col_ref(out, base_table, joins, col_ref);
                out.push_str(" LIKE %s ESCAPE '\\'");
                params.push(SqlParam::Str(escape_like(s)));
            }
            Dialect::Postgres => {
                out.push_str("UPPER(");
                push_col_ref(out, base_table, joins, col_ref);
                out.push_str("::text) = UPPER(%s)");
                params.push(SqlParam::Str(s.clone()));
            }
        },
        SqlExpr::Gt(col_ref, v) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" > %s");
            params.push(v.clone());
        }
        SqlExpr::Gte(col_ref, v) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" >= %s");
            params.push(v.clone());
        }
        SqlExpr::Lt(col_ref, v) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" < %s");
            params.push(v.clone());
        }
        SqlExpr::Lte(col_ref, v) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" <= %s");
            params.push(v.clone());
        }
        SqlExpr::InParams(col_ref, vals) => {
            push_col_ref(out, base_table, joins, col_ref);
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
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" BETWEEN %s AND %s");
            params.push(lo.clone());
            params.push(hi.clone());
        }
        SqlExpr::StrContains(col_ref, s, cs) => {
            let pattern = format!("%{}%", escape_like(s));
            push_like_expr(out, params, dialect, base_table, joins, col_ref, pattern, *cs);
        }
        SqlExpr::StrStartsWith(col_ref, s, cs) => {
            let pattern = format!("{}%", escape_like(s));
            push_like_expr(out, params, dialect, base_table, joins, col_ref, pattern, *cs);
        }
        SqlExpr::StrEndsWith(col_ref, s, cs) => {
            let pattern = format!("%{}", escape_like(s));
            push_like_expr(out, params, dialect, base_table, joins, col_ref, pattern, *cs);
        }
        SqlExpr::IsNull(col_ref) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" IS NULL");
        }
        SqlExpr::IsNotNull(col_ref) => {
            push_col_ref(out, base_table, joins, col_ref);
            out.push_str(" IS NOT NULL");
        }
        SqlExpr::And(left, right) => {
            out.push('(');
            render_expr(out, params, dialect, base_table, joins, left);
            out.push_str(" AND ");
            render_expr(out, params, dialect, base_table, joins, right);
            out.push(')');
        }
        SqlExpr::Or(left, right) => {
            out.push('(');
            render_expr(out, params, dialect, base_table, joins, left);
            out.push_str(" OR ");
            render_expr(out, params, dialect, base_table, joins, right);
            out.push(')');
        }
        SqlExpr::Not(inner) => {
            out.push_str("NOT (");
            render_expr(out, params, dialect, base_table, joins, inner);
            out.push(')');
        }
        SqlExpr::ConstTrue => out.push_str("1 = 1"),
        SqlExpr::ConstFalse => out.push_str("1 = 0"),
    }
}

fn push_from_and_joins(out: &mut String, base_table: &str, joins: &[(JoinSpec, JoinKind)]) {
    out.push_str(" FROM ");
    quote_identifier(out, base_table);
    for (spec, kind) in joins {
        match kind {
            JoinKind::Inner => out.push_str(" INNER JOIN "),
            JoinKind::LeftOuter => out.push_str(" LEFT OUTER JOIN "),
        }
        quote_identifier(out, &spec.target_table);
        out.push_str(" AS ");
        quote_identifier(out, &spec.target_alias);
        out.push_str(" ON (");
        push_qualified_col(out, base_table, &spec.fk_col);
        out.push_str(" = ");
        push_qualified_col(out, &spec.target_alias, &spec.target_pk_col);
        out.push(')');
    }
}

fn resolve_joins(joins: &[JoinSpec], simplified_filter: &FilterNode) -> Vec<(JoinSpec, JoinKind)> {
    joins
        .iter()
        .map(|spec| {
            let kind = choose_join_kind(spec, simplified_filter);
            (spec.clone(), kind)
        })
        .collect()
}

fn push_limit_offset(out: &mut String, dialect: Dialect, slice: SliceSpec) {
    match slice.limit() {
        Some(limit) => {
            out.push_str(" LIMIT ");
            out.push_str(&limit.to_string());
        }
        None if slice.start > 0 && dialect == Dialect::Sqlite => {
            out.push_str(" LIMIT -1");
        }
        None => {}
    }
    if slice.start > 0 {
        out.push_str(" OFFSET ");
        out.push_str(&slice.start.to_string());
    }
}

fn push_order_by(
    out: &mut String,
    base_table: &str,
    joins: &[(JoinSpec, JoinKind)],
    order_by: &[OrderTerm],
    reversed: bool,
) {
    if order_by.is_empty() {
        return;
    }
    out.push_str(" ORDER BY ");
    for (index, term) in order_by.iter().enumerate() {
        if index > 0 {
            out.push_str(", ");
        }
        push_col_ref(out, base_table, joins, &term.col_ref);
        let desc = term.descending ^ reversed;
        out.push_str(if desc { " DESC" } else { " ASC" });
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_select(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_cols: &[ColRef],
    filter: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify();
    if force_empty || slice.is_empty() || matches!(simplified, FilterNode::AlwaysFalse) {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let resolved_joins = resolve_joins(joins, &simplified);
    let mut sql = String::with_capacity(256 + resolved_joins.len() * 96);
    let mut params = Vec::new();

    sql.push_str(if distinct { "SELECT DISTINCT " } else { "SELECT " });
    for (index, col_ref) in select_cols.iter().enumerate() {
        if index > 0 {
            sql.push_str(", ");
        }
        push_col_ref(&mut sql, &schema.table, &resolved_joins, col_ref);
    }
    push_from_and_joins(&mut sql, &schema.table, &resolved_joins);

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, &simplified);
        sql.push_str(" WHERE ");
        render_expr(
            &mut sql,
            &mut params,
            dialect,
            &schema.table,
            &resolved_joins,
            &compiled,
        );
    }

    push_order_by(&mut sql, &schema.table, &resolved_joins, order_by, reversed);
    push_limit_offset(&mut sql, dialect, slice);

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

#[allow(clippy::too_many_arguments)]
pub fn compile_count(
    schema: &TableSchema,
    joins: &[JoinSpec],
    dialect: Dialect,
    select_cols: &[ColRef],
    filter: &FilterNode,
    order_by: &[OrderTerm],
    reversed: bool,
    distinct: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify();
    if force_empty || slice.is_empty() || matches!(simplified, FilterNode::AlwaysFalse) {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    if slice.is_sliced() || distinct {
        let inner = compile_select(
            schema,
            joins,
            dialect,
            select_cols,
            &simplified,
            order_by,
            reversed,
            distinct,
            slice,
            false,
        );
        return CompiledQuery {
            empty_result_set: false,
            sql: format!("SELECT COUNT(*) FROM ({}) subquery", inner.sql),
            params: inner.params,
        };
    }

    let resolved_joins = resolve_joins(joins, &simplified);
    let mut sql = String::with_capacity(192 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    sql.push_str("SELECT COUNT(*) AS \"__count\"");
    push_from_and_joins(&mut sql, &schema.table, &resolved_joins);

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, &simplified);
        sql.push_str(" WHERE ");
        render_expr(
            &mut sql,
            &mut params,
            dialect,
            &schema.table,
            &resolved_joins,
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
    order_by: &[OrderTerm],
    reversed: bool,
    slice: SliceSpec,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify();
    if force_empty || slice.is_empty() || matches!(simplified, FilterNode::AlwaysFalse) {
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

    let resolved_joins = resolve_joins(joins, &simplified);
    let mut sql = String::with_capacity(192 + resolved_joins.len() * 96);
    let mut params = Vec::new();
    sql.push_str("SELECT 1 AS \"a\"");
    push_from_and_joins(&mut sql, &schema.table, &resolved_joins);

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &resolved_joins, false, &simplified);
        sql.push_str(" WHERE ");
        render_expr(
            &mut sql,
            &mut params,
            dialect,
            &schema.table,
            &resolved_joins,
            &compiled,
        );
    }

    if slice.is_sliced() {
        push_order_by(&mut sql, &schema.table, &resolved_joins, order_by, reversed);
    }
    push_limit_offset(&mut sql, dialect, exists_slice);

    CompiledQuery {
        empty_result_set: false,
        sql,
        params,
    }
}

pub fn compile_insert_sql(
    table: &str,
    columns: &[String],
    row_count: usize,
    returning_col: Option<&str>,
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
        for idx in 0..columns.len() {
            if idx > 0 {
                row_pattern.push_str(", ");
            }
            row_pattern.push_str("%s");
        }
        row_pattern.push(')');
        for row_idx in 0..row_count {
            if row_idx > 0 {
                sql.push_str(", ");
            }
            sql.push_str(&row_pattern);
        }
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
    if let Some(ret_col) = returning_col {
        sql.push_str(" RETURNING ");
        push_qualified_col(&mut sql, table, ret_col);
    }
    sql
}

pub fn compile_update(
    schema: &TableSchema,
    dialect: Dialect,
    assignments: &[(String, SqlParam)],
    filter: &FilterNode,
    force_empty: bool,
) -> CompiledQuery {
    let simplified = filter.clone().simplify();
    if assignments.is_empty() || force_empty || matches!(simplified, FilterNode::AlwaysFalse) {
        return CompiledQuery {
            empty_result_set: true,
            sql: String::new(),
            params: Vec::new(),
        };
    }

    let mut sql = String::with_capacity(192);
    let mut params = Vec::with_capacity(assignments.len() + 4);
    sql.push_str("UPDATE ");
    quote_identifier(&mut sql, &schema.table);
    sql.push_str(" SET ");
    for (idx, (col, val)) in assignments.iter().enumerate() {
        if idx > 0 {
            sql.push_str(", ");
        }
        quote_identifier(&mut sql, col);
        sql.push_str(" = %s");
        params.push(val.clone());
    }

    if !matches!(simplified, FilterNode::AlwaysTrue) {
        let compiled = compile_filter(schema, &[], false, &simplified);
        sql.push_str(" WHERE ");
        render_expr(&mut sql, &mut params, dialect, &schema.table, &[], &compiled);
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
    let simplified = filter.clone().simplify();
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
        render_expr(&mut sql, &mut params, dialect, &schema.table, &[], &compiled);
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
        nullable_by_col.insert("author_id".to_string(), true);
        nullable_by_col.insert("publisher_id".to_string(), false);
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

    fn default_col_refs(schema: &TableSchema) -> Vec<ColRef> {
        schema.default_columns.iter().map(ColRef::base).collect()
    }

    fn author_join(fk_nullable: bool) -> JoinSpec {
        let mut target_nullable = HashMap::new();
        target_nullable.insert("id".to_string(), false);
        target_nullable.insert("name".to_string(), false);
        target_nullable.insert("country".to_string(), true);
        JoinSpec {
            fk_name: "author".to_string(),
            fk_col: "author_id".to_string(),
            target_table: "authors".to_string(),
            target_alias: "j1".to_string(),
            target_pk_col: "id".to_string(),
            fk_nullable,
            target_nullable_by_col: target_nullable,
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
            &default_col_refs(&schema),
            &node,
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
            &default_col_refs(&schema),
            &node,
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
            &default_col_refs(&schema),
            &empty,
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
            &default_col_refs(&schema),
            &negated_empty,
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
            &[ColRef::base("id")],
            &iexact,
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
            &[ColRef::base("id")],
            &iexact,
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
        );
        assert_eq!(
            single,
            "INSERT INTO \"items\" (\"name\", \"score\") VALUES (%s, %s) RETURNING \"items\".\"id\""
        );

        let bulk = compile_insert_sql(
            "items",
            &["name".to_string(), "score".to_string()],
            3,
            Some("id"),
        );
        assert_eq!(
            bulk,
            "INSERT INTO \"items\" (\"name\", \"score\") VALUES (%s, %s), (%s, %s), (%s, %s) RETURNING \"items\".\"id\""
        );

        let def_vals = compile_insert_sql("items", &[], 1, Some("id"));
        assert_eq!(
            def_vals,
            "INSERT INTO \"items\" DEFAULT VALUES RETURNING \"items\".\"id\""
        );

        let unnest = compile_pg_unnest_insert_sql(
            "items",
            &["name".to_string(), "score".to_string()],
            &["varchar(100)".to_string(), "integer".to_string()],
            Some("id"),
        );
        assert_eq!(
            unnest,
            "INSERT INTO \"items\" (\"name\", \"score\") SELECT * FROM UNNEST(%s::varchar(100)[], %s::integer[]) RETURNING \"items\".\"id\""
        );
    }

    #[test]
    fn compile_update_and_delete_preserve_null_guard_and_param_order() {
        let schema = sample_schema();
        let filter = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::base("tag"),
            lookup: Lookup::Exact(SqlParam::Str("x".to_string())),
        }));

        let upd = compile_update(
            &schema,
            Dialect::Postgres,
            &[("score".to_string(), SqlParam::Int(99))],
            &filter,
            false,
        );
        assert!(!upd.empty_result_set);
        assert_eq!(
            upd.sql,
            "UPDATE \"items\" SET \"score\" = %s WHERE NOT ((\"items\".\"tag\" = %s AND \"items\".\"tag\" IS NOT NULL))"
        );
        assert_eq!(
            upd.params,
            vec![SqlParam::Int(99), SqlParam::Str("x".to_string())]
        );

        let del = compile_delete(&schema, Dialect::Sqlite, &filter, false);
        assert!(!del.empty_result_set);
        assert_eq!(
            del.sql,
            "DELETE FROM \"items\" WHERE NOT ((\"items\".\"tag\" = %s AND \"items\".\"tag\" IS NOT NULL))"
        );
        assert_eq!(del.params, vec![SqlParam::Str("x".to_string())]);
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
            &[ColRef::base("id")],
            &strict_filter,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_inner
            .sql
            .contains("INNER JOIN \"authors\" AS \"j1\" ON (\"items\".\"author_id\" = \"j1\".\"id\")"));

        let excl_filter = FilterNode::Not(Box::new(strict_filter.clone()));
        let res_left_excl = compile_select(
            &schema,
            &joins,
            Dialect::Sqlite,
            &[ColRef::base("id")],
            &excl_filter,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_left_excl
            .sql
            .contains("LEFT OUTER JOIN \"authors\" AS \"j1\""));
        assert!(res_left_excl
            .sql
            .ends_with("WHERE NOT ((\"j1\".\"name\" = %s AND \"j1\".\"name\" IS NOT NULL))"));

        let or_filter = FilterNode::Or(
            Box::new(strict_filter),
            Box::new(FilterNode::Atom {
                col_ref: ColRef::base("name"),
                lookup: Lookup::Exact(SqlParam::Str("B3".to_string())),
            }),
        );
        let res_or = compile_select(
            &schema,
            &joins,
            Dialect::Sqlite,
            &[ColRef::base("id")],
            &or_filter,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res_or
            .sql
            .contains("LEFT OUTER JOIN \"authors\" AS \"j1\""));
    }

    #[test]
    fn non_nullable_fk_uses_inner_join_and_omits_redundant_null_guard() {
        let schema = sample_schema();
        let joins = vec![author_join(false)];
        let excl_filter = FilterNode::Not(Box::new(FilterNode::Atom {
            col_ref: ColRef::joined("author", "name"),
            lookup: Lookup::Exact(SqlParam::Str("Ada".to_string())),
        }));
        let res = compile_select(
            &schema,
            &joins,
            Dialect::Postgres,
            &[ColRef::base("id")],
            &excl_filter,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(res.sql.contains("INNER JOIN \"authors\" AS \"j1\""));
        assert!(res.sql.ends_with("WHERE NOT (\"j1\".\"name\" = %s)"));
    }
}
