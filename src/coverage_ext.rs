use crate::compiler::{
    col_ref_effective_nullable, compile_filter, escape_like, push_cmp_op, push_col_ref,
    render_agg_expr_ctx, render_expr_ctx, render_scalar_expr_ctx, scalar_expr_can_be_null,
    OuterCtx, SqlExpr,
};
use crate::ir::{
    AggSpec, ColRef, Dialect, ExprCmpOp, FilterNode, JoinKind, JoinSpec, ScalarExpr, SqlParam,
    TableSchema,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DatePart {
    Year,
    IsoYear,
    Quarter,
    Month,
    Week,
    Day,
    WeekDay,
    IsoWeekDay,
    Hour,
    Minute,
    Second,
}

impl DatePart {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "year" => Some(Self::Year),
            "iso_year" => Some(Self::IsoYear),
            "quarter" => Some(Self::Quarter),
            "month" => Some(Self::Month),
            "week" => Some(Self::Week),
            "day" => Some(Self::Day),
            "week_day" => Some(Self::WeekDay),
            "iso_week_day" => Some(Self::IsoWeekDay),
            "hour" => Some(Self::Hour),
            "minute" => Some(Self::Minute),
            "second" => Some(Self::Second),
            _ => None,
        }
    }

    pub fn as_sqlite_name(self) -> &'static str {
        match self {
            Self::Year => "year",
            Self::IsoYear => "iso_year",
            Self::Quarter => "quarter",
            Self::Month => "month",
            Self::Week => "week",
            Self::Day => "day",
            Self::WeekDay => "week_day",
            Self::IsoWeekDay => "iso_week_day",
            Self::Hour => "hour",
            Self::Minute => "minute",
            Self::Second => "second",
        }
    }

    pub fn as_pg_name(self) -> &'static str {
        match self {
            Self::Year => "YEAR",
            Self::IsoYear => "ISOYEAR",
            Self::Quarter => "QUARTER",
            Self::Month => "MONTH",
            Self::Week => "WEEK",
            Self::Day => "DAY",
            Self::WeekDay => "DOW",
            Self::IsoWeekDay => "ISODOW",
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
    Time,
}

impl DateSourceKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "date" => Some(Self::Date),
            "datetime" => Some(Self::DateTime),
            "time" => Some(Self::Time),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DateTruncKind {
    Year,
    Quarter,
    Month,
    Week,
    Day,
    Hour,
    Minute,
    Second,
}

impl DateTruncKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "year" => Some(Self::Year),
            "quarter" => Some(Self::Quarter),
            "month" => Some(Self::Month),
            "week" => Some(Self::Week),
            "day" => Some(Self::Day),
            "hour" => Some(Self::Hour),
            "minute" => Some(Self::Minute),
            "second" => Some(Self::Second),
            _ => None,
        }
    }

    pub fn as_sql_name(self) -> &'static str {
        match self {
            Self::Year => "year",
            Self::Quarter => "quarter",
            Self::Month => "month",
            Self::Week => "week",
            Self::Day => "day",
            Self::Hour => "hour",
            Self::Minute => "minute",
            Self::Second => "second",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TextLookupKind {
    IExact,
    Contains,
    IContains,
    StartsWith,
    IStartsWith,
    EndsWith,
    IEndsWith,
    Regex,
    IRegex,
}

impl TextLookupKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "iexact" => Some(Self::IExact),
            "contains" => Some(Self::Contains),
            "icontains" => Some(Self::IContains),
            "startswith" => Some(Self::StartsWith),
            "istartswith" => Some(Self::IStartsWith),
            "endswith" => Some(Self::EndsWith),
            "iendswith" => Some(Self::IEndsWith),
            "regex" => Some(Self::Regex),
            "iregex" => Some(Self::IRegex),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgLiteralType {
    Boolean,
    Int4,
    Int8,
    Float8,
    Text,
    Date,
    TimestampTz,
    Timestamp,
    Time,
    Uuid,
}

impl PgLiteralType {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "boolean" => Some(Self::Boolean),
            "integer" => Some(Self::Int4),
            "bigint" => Some(Self::Int8),
            "double precision" => Some(Self::Float8),
            "text" => Some(Self::Text),
            "date" => Some(Self::Date),
            "timestamptz" => Some(Self::TimestampTz),
            "timestamp" => Some(Self::Timestamp),
            "time" => Some(Self::Time),
            "uuid" => Some(Self::Uuid),
            _ => None,
        }
    }

    pub fn as_pg_sql(self) -> &'static str {
        match self {
            Self::Boolean => "boolean",
            Self::Int4 => "integer",
            Self::Int8 => "bigint",
            Self::Float8 => "double precision",
            Self::Text => "text",
            Self::Date => "date",
            Self::TimestampTz => "timestamptz",
            Self::Timestamp => "timestamp",
            Self::Time => "time",
            Self::Uuid => "uuid",
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum CoverageExtExpr {
    DateExtract {
        part: DatePart,
        source_kind: DateSourceKind,
        expr: Box<ScalarExpr>,
        use_utc_tz: bool,
    },
    TruncDate {
        expr: Box<ScalarExpr>,
        use_utc_tz: bool,
    },
    TruncTime {
        expr: Box<ScalarExpr>,
        use_utc_tz: bool,
    },
    DateTrunc {
        kind: DateTruncKind,
        source_kind: DateSourceKind,
        output_kind: DateSourceKind,
        expr: Box<ScalarExpr>,
        use_utc_tz: bool,
    },
    Now,
    Repeat {
        expr: Box<ScalarExpr>,
        number: Box<ScalarExpr>,
    },
    Reverse(Box<ScalarExpr>),
    StrIndex {
        expr: Box<ScalarExpr>,
        substr: Box<ScalarExpr>,
    },
    Chr(Box<ScalarExpr>),
    Mod {
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
        left_is_float: bool,
        right_is_float: bool,
    },
    Power {
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    PgTypeCast {
        expr: Box<ScalarExpr>,
        pg_type: PgLiteralType,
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
    HasKeys {
        keys: Vec<String>,
    },
    HasAnyKeys {
        keys: Vec<String>,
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
    ExprTextLookup {
        lhs: ScalarExpr,
        op: TextLookupKind,
        pattern: String,
        guard_lhs_null: bool,
    },
    JsonLookup {
        col_ref: ColRef,
        path: Vec<String>,
        op: JsonLookupOp,
        guard_col_null: bool,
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
    ExprTextLookup {
        lhs: ScalarExpr,
        op: TextLookupKind,
        pattern: String,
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
            Self::DateExtract { expr, .. }
            | Self::TruncDate { expr, .. }
            | Self::TruncTime { expr, .. }
            | Self::DateTrunc { expr, .. }
            | Self::Reverse(expr)
            | Self::Chr(expr)
            | Self::PgTypeCast { expr, .. } => expr.subquery_depth(),
            Self::Now => 0,
            Self::Repeat { expr, number } => expr.subquery_depth().max(number.subquery_depth()),
            Self::StrIndex { expr, substr } => expr.subquery_depth().max(substr.subquery_depth()),
            Self::Mod { left, right, .. } | Self::Power { left, right } => {
                left.subquery_depth().max(right.subquery_depth())
            }
            Self::BoolFilter(node) => node.subquery_depth(),
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::DateExtract { expr, .. }
            | Self::TruncDate { expr, .. }
            | Self::TruncTime { expr, .. }
            | Self::DateTrunc { expr, .. }
            | Self::Reverse(expr)
            | Self::Chr(expr)
            | Self::PgTypeCast { expr, .. } => expr.contains_agg(),
            Self::Now => false,
            Self::Repeat { expr, number } => expr.contains_agg() || number.contains_agg(),
            Self::StrIndex { expr, substr } => expr.contains_agg() || substr.contains_agg(),
            Self::Mod { left, right, .. } | Self::Power { left, right } => {
                left.contains_agg() || right.contains_agg()
            }
            Self::BoolFilter(node) => node.contains_agg(),
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut Vec<ColRef>) {
        match self {
            Self::DateExtract { expr, .. }
            | Self::TruncDate { expr, .. }
            | Self::TruncTime { expr, .. }
            | Self::DateTrunc { expr, .. }
            | Self::Reverse(expr)
            | Self::Chr(expr)
            | Self::PgTypeCast { expr, .. } => expr.collect_ungrouped_col_refs(out),
            Self::Now => {}
            Self::Repeat { expr, number } => {
                expr.collect_ungrouped_col_refs(out);
                number.collect_ungrouped_col_refs(out);
            }
            Self::StrIndex { expr, substr } => {
                expr.collect_ungrouped_col_refs(out);
                substr.collect_ungrouped_col_refs(out);
            }
            Self::Mod { left, right, .. } | Self::Power { left, right } => {
                left.collect_ungrouped_col_refs(out);
                right.collect_ungrouped_col_refs(out);
            }
            Self::BoolFilter(node) => node.collect_ungrouped_col_refs(out),
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::DateExtract { expr, .. }
            | Self::TruncDate { expr, .. }
            | Self::TruncTime { expr, .. }
            | Self::DateTrunc { expr, .. }
            | Self::Reverse(expr)
            | Self::Chr(expr)
            | Self::PgTypeCast { expr, .. } => expr.contains_json_object(),
            Self::Now => false,
            Self::Repeat { expr, number } => {
                expr.contains_json_object() || number.contains_json_object()
            }
            Self::StrIndex { expr, substr } => {
                expr.contains_json_object() || substr.contains_json_object()
            }
            Self::Mod { left, right, .. } | Self::Power { left, right } => {
                left.contains_json_object() || right.contains_json_object()
            }
            Self::BoolFilter(node) => node.contains_json_object(),
        }
    }
}

impl CoverageExtFilter {
    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. } => lhs.subquery_depth(),
            Self::JsonLookup { .. } => 0,
            Self::DecimalAggCmp { agg, .. } => agg.subquery_depth(),
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. } => lhs.contains_agg(),
            Self::JsonLookup { .. } => false,
            Self::DecimalAggCmp { .. } => true,
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut Vec<ColRef>) {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. } => lhs.collect_ungrouped_col_refs(out),
            Self::JsonLookup { col_ref, .. } => {
                if !out.contains(col_ref) {
                    out.push(col_ref.clone());
                }
            }
            Self::DecimalAggCmp { .. } => {}
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. } => lhs.contains_json_object(),
            Self::DecimalAggCmp { agg, .. } => agg.contains_json_object(),
            Self::JsonLookup { .. } => false,
        }
    }
}

pub fn coverage_ext_expr_can_be_null(
    schema: &TableSchema,
    joins: &[(JoinSpec, JoinKind)],
    expr: &CoverageExtExpr,
) -> bool {
    match expr {
        CoverageExtExpr::DateExtract { expr, .. }
        | CoverageExtExpr::TruncDate { expr, .. }
        | CoverageExtExpr::TruncTime { expr, .. }
        | CoverageExtExpr::DateTrunc { expr, .. }
        | CoverageExtExpr::Reverse(expr)
        | CoverageExtExpr::Chr(expr)
        | CoverageExtExpr::PgTypeCast { expr, .. } => scalar_expr_can_be_null(schema, joins, expr),
        CoverageExtExpr::Now => false,
        CoverageExtExpr::Repeat { expr, number } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, number)
        }
        CoverageExtExpr::StrIndex { expr, substr } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, substr)
        }
        CoverageExtExpr::Mod { .. } | CoverageExtExpr::Power { .. } => true,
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
        ScalarExpr::Col(c) | ScalarExpr::JsonExtract { col_ref: c, .. } => c.join_key.as_deref(),
        ScalarExpr::UnaryFunc { arg, .. } => scalar_direct_col_join_key(arg),
        ScalarExpr::ExtFunc(ext) => match ext.as_ref() {
            crate::windows::ExtFuncExpr::Abs(e)
            | crate::windows::ExtFuncExpr::Trim(e)
            | crate::windows::ExtFuncExpr::LTrim(e)
            | crate::windows::ExtFuncExpr::RTrim(e) => scalar_direct_col_join_key(e),
            _ => None,
        },
        ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtExpr::DateExtract { expr, .. }
            | CoverageExtExpr::TruncDate { expr, .. }
            | CoverageExtExpr::TruncTime { expr, .. }
            | CoverageExtExpr::DateTrunc { expr, .. }
            | CoverageExtExpr::Reverse(expr) => scalar_direct_col_join_key(expr),
            _ => None,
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
        CoverageExtFilter::ExprRange { lhs, .. }
        | CoverageExtFilter::ExprTextLookup { lhs, .. } => {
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
            guard_col_null,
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
                    guard_col_null,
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
        CoverageExtFilter::ExprTextLookup {
            lhs,
            op,
            pattern,
            guard_lhs_null,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprTextLookup {
                lhs: lhs.clone(),
                op: *op,
                pattern: pattern.clone(),
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::JsonLookup {
            col_ref,
            path,
            op,
            guard_col_null,
        } => {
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
                _ => *guard_col_null,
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
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c if (c as u32) < 0x80 => out.push(c),
            c => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{:04x}", unit));
                }
            }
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
pub(crate) fn render_json_extract_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    col_ref: &ColRef,
    path: &[String],
    as_text: bool,
) {
    if path.is_empty() {
        push_col_ref(out, base_qualifier, joins, col_ref);
        return;
    }
    match dialect {
        Dialect::Sqlite => {
            let jpath = format_sqlite_json_path(path, false);
            push_sqlite_json_extract_lhs(out, params, base_qualifier, joins, col_ref, &jpath);
        }
        Dialect::Postgres => {
            if path.len() == 1 {
                out.push('(');
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(if as_text { " ->> %s)" } else { " -> %s)" });
                if let Ok(num) = path[0].parse::<i64>() {
                    params.push(SqlParam::Int(num));
                } else {
                    params.push(SqlParam::Str(path[0].clone()));
                }
            } else {
                out.push('(');
                push_col_ref(out, base_qualifier, joins, col_ref);
                out.push_str(if as_text { " #>> ARRAY[" } else { " #> ARRAY[" });
                for (idx, seg) in path.iter().enumerate() {
                    if idx > 0 {
                        out.push_str(", ");
                    }
                    out.push_str("%s");
                    params.push(SqlParam::Str(seg.clone()));
                }
                out.push_str("]::text[])");
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn render_pg_tz_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    inner: &ScalarExpr,
    apply_utc_tz: bool,
) {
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
    if apply_utc_tz {
        out.push_str(" AT TIME ZONE %s");
        params.push(SqlParam::Str("UTC".to_string()));
    }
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
            use_utc_tz,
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
                DateSourceKind::Time => {
                    out.push_str("django_time_extract(%s, ");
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
            },
            Dialect::Postgres => {
                let apply_utc = *source_kind == DateSourceKind::DateTime && *use_utc_tz;
                if matches!(source_kind, DateSourceKind::DateTime | DateSourceKind::Time)
                    && *part == DatePart::Second
                {
                    out.push_str("EXTRACT(SECOND FROM DATE_TRUNC(%s, ");
                    params.push(SqlParam::Str("second".to_string()));
                    render_pg_tz_expr(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                        apply_utc,
                    );
                    out.push_str("))");
                } else if *part == DatePart::WeekDay {
                    out.push_str("(EXTRACT(DOW FROM ");
                    render_pg_tz_expr(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                        apply_utc,
                    );
                    out.push_str(") + 1)");
                } else {
                    out.push_str("EXTRACT(");
                    out.push_str(part.as_pg_name());
                    out.push_str(" FROM ");
                    render_pg_tz_expr(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        inner,
                        apply_utc,
                    );
                    out.push(')');
                }
            }
        },
        CoverageExtExpr::TruncDate {
            expr: inner,
            use_utc_tz,
        } => match dialect {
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
                render_pg_tz_expr(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    inner,
                    *use_utc_tz,
                );
                out.push_str(")::date");
            }
        },
        CoverageExtExpr::TruncTime {
            expr: inner,
            use_utc_tz,
        } => match dialect {
            Dialect::Sqlite => {
                out.push_str("django_datetime_cast_time(");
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
                render_pg_tz_expr(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    inner,
                    *use_utc_tz,
                );
                out.push_str(")::time");
            }
        },
        CoverageExtExpr::DateTrunc {
            kind,
            source_kind,
            output_kind,
            expr: inner,
            use_utc_tz,
        } => match dialect {
            Dialect::Sqlite => {
                out.push_str(match output_kind {
                    DateSourceKind::Date => "django_date_trunc(%s, ",
                    DateSourceKind::DateTime => "django_datetime_trunc(%s, ",
                    DateSourceKind::Time => "django_time_trunc(%s, ",
                });
                params.push(SqlParam::Str(kind.as_sql_name().to_string()));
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
                let apply_utc = *source_kind == DateSourceKind::DateTime && *use_utc_tz;
                match output_kind {
                    DateSourceKind::DateTime => {
                        out.push_str("DATE_TRUNC(%s, ");
                        params.push(SqlParam::Str(kind.as_sql_name().to_string()));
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
                        if apply_utc {
                            out.push_str(", %s");
                            params.push(SqlParam::Str("UTC".to_string()));
                        }
                        out.push(')');
                    }
                    DateSourceKind::Date => {
                        out.push_str("(DATE_TRUNC(%s, ");
                        params.push(SqlParam::Str(kind.as_sql_name().to_string()));
                        render_pg_tz_expr(
                            out,
                            params,
                            dialect,
                            schema,
                            base_qualifier,
                            joins,
                            outer_ctx,
                            subq_counter,
                            inner,
                            apply_utc,
                        );
                        out.push_str("))::date");
                    }
                    DateSourceKind::Time => {
                        out.push_str("(DATE_TRUNC(%s, ");
                        params.push(SqlParam::Str(kind.as_sql_name().to_string()));
                        render_pg_tz_expr(
                            out,
                            params,
                            dialect,
                            schema,
                            base_qualifier,
                            joins,
                            outer_ctx,
                            subq_counter,
                            inner,
                            apply_utc,
                        );
                        out.push_str("))::time");
                    }
                }
            }
        },
        CoverageExtExpr::Now => match dialect {
            Dialect::Sqlite => {
                out.push_str("STRFTIME(%s, 'NOW')");
                params.push(SqlParam::Str("%Y-%m-%d %H:%M:%f".to_string()));
            }
            Dialect::Postgres => {
                out.push_str("STATEMENT_TIMESTAMP()");
            }
        },
        CoverageExtExpr::Repeat { expr: inner, number } => {
            out.push_str("REPEAT(");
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
                number,
            );
            out.push(')');
        }
        CoverageExtExpr::Reverse(inner) => {
            out.push_str("REVERSE(");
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
        CoverageExtExpr::StrIndex { expr: inner, substr } => {
            out.push_str(match dialect {
                Dialect::Sqlite => "INSTR(",
                Dialect::Postgres => "STRPOS(",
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
                inner,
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
                substr,
            );
            out.push(')');
        }
        CoverageExtExpr::Chr(inner) => {
            out.push_str(match dialect {
                Dialect::Sqlite => "CHAR(",
                Dialect::Postgres => "CHR(",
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
                inner,
            );
            out.push(')');
        }
        CoverageExtExpr::Mod {
            left,
            right,
            left_is_float,
            right_is_float,
        } => {
            out.push_str("MOD(");
            if dialect == Dialect::Postgres && *left_is_float {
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
                out.push_str(")::numeric(1000, 15)");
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
                    left,
                );
            }
            out.push_str(", ");
            if dialect == Dialect::Postgres && *right_is_float {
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
                    right,
                );
                out.push_str(")::numeric(1000, 15)");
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
                    right,
                );
            }
            out.push(')');
        }
        CoverageExtExpr::Power { left, right } => {
            out.push_str("POWER(");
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
            out.push(')');
        }
        CoverageExtExpr::PgTypeCast {
            expr: inner,
            pg_type,
        } => match dialect {
            Dialect::Sqlite => {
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
                out.push_str(")::");
                out.push_str(pg_type.as_pg_sql());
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
        CoverageExtSqlExpr::ExprTextLookup { lhs, op, pattern } => match op {
            TextLookupKind::IExact => match dialect {
                Dialect::Sqlite => {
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
                    out.push_str(" LIKE %s ESCAPE '\\'");
                    params.push(SqlParam::Str(escape_like(pattern)));
                }
                Dialect::Postgres => {
                    out.push_str("UPPER((");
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
                    out.push_str(")::text) = UPPER(%s)");
                    params.push(SqlParam::Str(pattern.clone()));
                }
            },
            TextLookupKind::Contains
            | TextLookupKind::IContains
            | TextLookupKind::StartsWith
            | TextLookupKind::IStartsWith
            | TextLookupKind::EndsWith
            | TextLookupKind::IEndsWith => {
                let (like_pat, case_sensitive) = match op {
                    TextLookupKind::Contains => (format!("%{}%", escape_like(pattern)), true),
                    TextLookupKind::IContains => (format!("%{}%", escape_like(pattern)), false),
                    TextLookupKind::StartsWith => (format!("{}%", escape_like(pattern)), true),
                    TextLookupKind::IStartsWith => (format!("{}%", escape_like(pattern)), false),
                    TextLookupKind::EndsWith => (format!("%{}", escape_like(pattern)), true),
                    TextLookupKind::IEndsWith => (format!("%{}", escape_like(pattern)), false),
                    _ => unreachable!(),
                };
                match (dialect, case_sensitive) {
                    (Dialect::Sqlite, _) => {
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
                        out.push_str(" LIKE %s ESCAPE '\\'");
                        params.push(SqlParam::Str(like_pat));
                    }
                    (Dialect::Postgres, true) => {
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
                            lhs,
                        );
                        out.push_str(")::text LIKE %s");
                        params.push(SqlParam::Str(like_pat));
                    }
                    (Dialect::Postgres, false) => {
                        out.push_str("UPPER((");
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
                        out.push_str(")::text) LIKE UPPER(%s)");
                        params.push(SqlParam::Str(like_pat));
                    }
                }
            }
            TextLookupKind::Regex => match dialect {
                Dialect::Sqlite => {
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
                    out.push_str(" REGEXP %s");
                    params.push(SqlParam::Str(pattern.clone()));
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
                        lhs,
                    );
                    out.push_str(")::text ~ %s");
                    params.push(SqlParam::Str(pattern.clone()));
                }
            },
            TextLookupKind::IRegex => match dialect {
                Dialect::Sqlite => {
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
                    out.push_str(" REGEXP '(?i)' || %s");
                    params.push(SqlParam::Str(pattern.clone()));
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
                        lhs,
                    );
                    out.push_str(")::text ~* %s");
                    params.push(SqlParam::Str(pattern.clone()));
                }
            },
        },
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
                JsonLookupOp::HasKeys { keys } => {
                    if keys.is_empty() {
                        if path.is_empty() {
                            push_col_ref(out, base_qualifier, joins, col_ref);
                            out.push_str(" IS NOT NULL");
                        } else {
                            let jpath = format_sqlite_json_path(path, false);
                            out.push_str("JSON_TYPE(");
                            push_col_ref(out, base_qualifier, joins, col_ref);
                            out.push_str(", %s) IS NOT NULL");
                            params.push(SqlParam::Str(jpath));
                        }
                    } else {
                        out.push('(');
                        for (idx, key) in keys.iter().enumerate() {
                            if idx > 0 {
                                out.push_str(" AND ");
                            }
                            let mut full_path = path.clone();
                            full_path.push(key.clone());
                            let jpath = format_sqlite_json_path(&full_path, true);
                            out.push_str("JSON_TYPE(");
                            push_col_ref(out, base_qualifier, joins, col_ref);
                            out.push_str(", %s) IS NOT NULL");
                            params.push(SqlParam::Str(jpath));
                        }
                        out.push(')');
                    }
                }
                JsonLookupOp::HasAnyKeys { keys } => {
                    if keys.is_empty() {
                        out.push_str("1 = 0");
                    } else {
                        out.push('(');
                        for (idx, key) in keys.iter().enumerate() {
                            if idx > 0 {
                                out.push_str(" OR ");
                            }
                            let mut full_path = path.clone();
                            full_path.push(key.clone());
                            let jpath = format_sqlite_json_path(&full_path, true);
                            out.push_str("JSON_TYPE(");
                            push_col_ref(out, base_qualifier, joins, col_ref);
                            out.push_str(", %s) IS NOT NULL");
                            params.push(SqlParam::Str(jpath));
                        }
                        out.push(')');
                    }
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
                JsonLookupOp::HasKeys { keys } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" ?& ARRAY[");
                    for (idx, key) in keys.iter().enumerate() {
                        if idx > 0 {
                            out.push_str(", ");
                        }
                        out.push_str("%s");
                        params.push(SqlParam::Str(key.clone()));
                    }
                    out.push_str("]::text[]");
                }
                JsonLookupOp::HasAnyKeys { keys } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" ?| ARRAY[");
                    for (idx, key) in keys.iter().enumerate() {
                        if idx > 0 {
                            out.push_str(", ");
                        }
                        out.push_str("%s");
                        params.push(SqlParam::Str(key.clone()));
                    }
                    out.push_str("]::text[]");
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
        | CoverageExtExpr::TruncDate { expr: inner, .. }
        | CoverageExtExpr::TruncTime { expr: inner, .. }
        | CoverageExtExpr::DateTrunc { expr: inner, .. }
        | CoverageExtExpr::Reverse(inner)
        | CoverageExtExpr::Chr(inner)
        | CoverageExtExpr::PgTypeCast { expr: inner, .. } => on_scalar(inner),
        CoverageExtExpr::Now => {}
        CoverageExtExpr::Repeat { expr, number } => {
            on_scalar(expr);
            on_scalar(number);
        }
        CoverageExtExpr::StrIndex { expr, substr } => {
            on_scalar(expr);
            on_scalar(substr);
        }
        CoverageExtExpr::Mod { left, right, .. } | CoverageExtExpr::Power { left, right } => {
            on_scalar(left);
            on_scalar(right);
        }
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
        CoverageExtFilter::ExprTextLookup { lhs, .. } => {
            on_scalar(lhs);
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
            JsonLookupOp::IsNull(_)
            | JsonLookupOp::HasKey { .. }
            | JsonLookupOp::HasKeys { .. }
            | JsonLookupOp::HasAnyKeys { .. } => {}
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
                    use_utc_tz: false,
                })),
            },
            SelectItem::Expr {
                alias: "sec".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::Second,
                    source_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    use_utc_tz: false,
                })),
            },
            SelectItem::Expr {
                alias: "td".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TruncDate {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    use_utc_tz: false,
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
            guard_col_null: true,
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
                guard_col_null: true,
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
            guard_col_null: true,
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
                use_utc_tz: false,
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
            extra_on: None,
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

    #[test]
    fn json_has_keys_and_has_any_keys_sqlite_and_pg() {
        let schema = sample_schema();
        let has_keys = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::base("payload"),
            path: vec!["nested".to_string()],
            op: JsonLookupOp::HasKeys {
                keys: vec!["a".to_string(), "123".to_string()],
            },
            guard_col_null: true,
        }));
        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &has_keys,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains(
            "WHERE (JSON_TYPE(\"events\".\"payload\", %s) IS NOT NULL AND JSON_TYPE(\"events\".\"payload\", %s) IS NOT NULL)"
        ));
        assert_eq!(
            sq.params,
            vec![
                SqlParam::Str("$.\"nested\".\"a\"".to_string()),
                SqlParam::Str("$.\"nested\".\"123\"".to_string()),
            ]
        );

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &has_keys,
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
            .contains("WHERE (\"events\".\"payload\" -> %s) ?& ARRAY[%s, %s]::text[]"));
        assert_eq!(
            pg.params,
            vec![
                SqlParam::Str("nested".to_string()),
                SqlParam::Str("a".to_string()),
                SqlParam::Str("123".to_string()),
            ]
        );

        let neg_any = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::JsonLookup {
                col_ref: ColRef::base("payload"),
                path: vec![],
                op: JsonLookupOp::HasAnyKeys {
                    keys: vec!["k1".to_string(), "k2".to_string()],
                },
                guard_col_null: true,
            },
        ))));
        let sq_neg = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &neg_any,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_neg.sql.contains(
            "WHERE NOT (((JSON_TYPE(\"events\".\"payload\", %s) IS NOT NULL OR JSON_TYPE(\"events\".\"payload\", %s) IS NOT NULL) AND \"events\".\"payload\" IS NOT NULL))"
        ));

        let pg_neg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &neg_any,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_neg.sql.contains(
            "WHERE NOT ((\"events\".\"payload\" ?| ARRAY[%s, %s]::text[] AND \"events\".\"payload\" IS NOT NULL))"
        ));
    }

    #[test]
    fn now_trunc_extract_ext_and_text_math_funcs_sqlite_and_pg() {
        let schema = sample_schema();
        let items = vec![
            SelectItem::Expr {
                alias: "now_ts".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Now)),
            },
            SelectItem::Expr {
                alias: "ty".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateTrunc {
                    kind: DateTruncKind::Year,
                    source_kind: DateSourceKind::Date,
                    output_kind: DateSourceKind::Date,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("d"))),
                    use_utc_tz: false,
                })),
            },
            SelectItem::Expr {
                alias: "tm".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateTrunc {
                    kind: DateTruncKind::Month,
                    source_kind: DateSourceKind::DateTime,
                    output_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    use_utc_tz: true,
                })),
            },
            SelectItem::Expr {
                alias: "wd".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::WeekDay,
                    source_kind: DateSourceKind::Date,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("d"))),
                    use_utc_tz: false,
                })),
            },
            SelectItem::Expr {
                alias: "iy".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::IsoYear,
                    source_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    use_utc_tz: true,
                })),
            },
            SelectItem::Expr {
                alias: "rep".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Repeat {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    number: Box::new(ScalarExpr::Lit(SqlParam::Int(3))),
                })),
            },
            SelectItem::Expr {
                alias: "rev".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Reverse(Box::new(
                    ScalarExpr::Col(ColRef::base("name")),
                )))),
            },
            SelectItem::Expr {
                alias: "idx".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::StrIndex {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    substr: Box::new(ScalarExpr::Lit(SqlParam::Str("ab".to_string()))),
                })),
            },
            SelectItem::Expr {
                alias: "ch".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Chr(Box::new(
                    ScalarExpr::Lit(SqlParam::Int(65)),
                )))),
            },
            SelectItem::Expr {
                alias: "md".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Mod {
                    left: Box::new(ScalarExpr::Col(ColRef::base("amt"))),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(5))),
                    left_is_float: true,
                    right_is_float: false,
                })),
            },
            SelectItem::Expr {
                alias: "pw".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Power {
                    left: Box::new(ScalarExpr::Col(ColRef::base("id"))),
                    right: Box::new(ScalarExpr::Lit(SqlParam::Int(2))),
                })),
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
        assert!(sq.sql.contains("STRFTIME(%s, 'NOW') AS \"now_ts\""));
        assert!(sq
            .sql
            .contains("django_date_trunc(%s, \"events\".\"d\", %s, %s) AS \"ty\""));
        assert!(sq
            .sql
            .contains("django_datetime_trunc(%s, \"events\".\"dt\", %s, %s) AS \"tm\""));
        assert!(sq
            .sql
            .contains("django_date_extract(%s, \"events\".\"d\") AS \"wd\""));
        assert!(sq
            .sql
            .contains("django_datetime_extract(%s, \"events\".\"dt\", %s, %s) AS \"iy\""));
        assert!(sq.sql.contains("REPEAT(\"events\".\"name\", %s) AS \"rep\""));
        assert!(sq.sql.contains("REVERSE(\"events\".\"name\") AS \"rev\""));
        assert!(sq.sql.contains("INSTR(\"events\".\"name\", %s) AS \"idx\""));
        assert!(sq.sql.contains("CHAR(%s) AS \"ch\""));
        assert!(sq.sql.contains("MOD(\"events\".\"amt\", %s) AS \"md\""));
        assert!(sq.sql.contains("POWER(\"events\".\"id\", %s) AS \"pw\""));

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
        assert!(pg.sql.contains("STATEMENT_TIMESTAMP() AS \"now_ts\""));
        assert!(pg
            .sql
            .contains("(DATE_TRUNC(%s, \"events\".\"d\"))::date AS \"ty\""));
        assert!(pg
            .sql
            .contains("DATE_TRUNC(%s, \"events\".\"dt\", %s) AS \"tm\""));
        assert!(pg
            .sql
            .contains("(EXTRACT(DOW FROM \"events\".\"d\") + 1) AS \"wd\""));
        assert!(pg
            .sql
            .contains("EXTRACT(ISOYEAR FROM \"events\".\"dt\" AT TIME ZONE %s) AS \"iy\""));
        assert!(pg.sql.contains("REPEAT(\"events\".\"name\", %s) AS \"rep\""));
        assert!(pg.sql.contains("REVERSE(\"events\".\"name\") AS \"rev\""));
        assert!(pg.sql.contains("STRPOS(\"events\".\"name\", %s) AS \"idx\""));
        assert!(pg.sql.contains("CHR(%s) AS \"ch\""));
        assert!(pg
            .sql
            .contains("MOD((\"events\".\"amt\")::numeric(1000, 15), %s) AS \"md\""));
        assert!(pg.sql.contains("POWER(\"events\".\"id\", %s) AS \"pw\""));
    }

    #[test]
    fn chained_transform_text_lookup_and_negated_3vl_sqlite_and_pg() {
        let schema = sample_schema();
        let lower_name = ScalarExpr::UnaryFunc {
            func: crate::ir::ScalarFunc::Lower,
            arg: Box::new(ScalarExpr::Col(ColRef::base("name"))),
        };
        let flt = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::ExprTextLookup {
                lhs: lower_name,
                op: TextLookupKind::StartsWith,
                pattern: "pre_".to_string(),
                guard_lhs_null: true,
            },
        ))));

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
        assert!(sq.sql.contains(
            "WHERE NOT ((LOWER(\"events\".\"name\") LIKE %s ESCAPE '\\' AND LOWER(\"events\".\"name\") IS NOT NULL))"
        ));
        assert_eq!(sq.params, vec![SqlParam::Str("pre\\_%".to_string())]);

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
        assert!(pg.sql.contains(
            "WHERE NOT (((LOWER(\"events\".\"name\"))::text LIKE %s AND LOWER(\"events\".\"name\") IS NOT NULL))"
        ));
        assert_eq!(pg.params, vec![SqlParam::Str("pre\\_%".to_string())]);
    }

    #[test]
    fn pg_type_cast_literals_sqlite_and_pg() {
        let schema = sample_schema();
        let select_items = vec![
            SelectItem::Expr {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
                    expr: Box::new(ScalarExpr::Lit(SqlParam::Bool(true))),
                    pg_type: PgLiteralType::Boolean,
                })),
                alias: "b".to_string(),
            },
            SelectItem::Expr {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
                    expr: Box::new(ScalarExpr::Lit(SqlParam::Int(42))),
                    pg_type: PgLiteralType::Int4,
                })),
                alias: "i".to_string(),
            },
            SelectItem::Expr {
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::PgTypeCast {
                    expr: Box::new(ScalarExpr::Lit(SqlParam::Str("2025-03-15".to_string()))),
                    pg_type: PgLiteralType::Date,
                })),
                alias: "d".to_string(),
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
        assert!(sq.sql.contains("SELECT %s AS \"b\", %s AS \"i\", %s AS \"d\""));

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
        assert!(pg
            .sql
            .contains("SELECT (%s)::boolean AS \"b\", (%s)::integer AS \"i\", (%s)::date AS \"d\""));
    }

    #[test]
    fn nested_json_has_keys_and_has_any_keys_arrays_special_chars_joins_and_negation() {
        let mut parent_nulls = HashMap::new();
        parent_nulls.insert("id".to_string(), false);
        parent_nulls.insert("data".to_string(), true);

        let mut child_nulls = HashMap::new();
        child_nulls.insert("id".to_string(), false);
        child_nulls.insert("parent_id".to_string(), true);
        child_nulls.insert("data".to_string(), true);
        let child_schema = TableSchema {
            table: "items".to_string(),
            nullable_by_col: child_nulls,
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

        // 1. Array-indexed nested has_any_keys with negative index and special characters
        let arr_any = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::base("data"),
            path: vec![
                "a.b".to_string(),
                "items".to_string(),
                "0".to_string(),
                "-1".to_string(),
            ],
            op: JsonLookupOp::HasAnyKeys {
                keys: vec![
                    "price$".to_string(),
                    "q\"w".to_string(),
                    "caf\u{00e9}".to_string(),
                    "100%s".to_string(),
                    "[0]".to_string(),
                ],
            },
            guard_col_null: true,
        }));
        let sq_arr = compile_select(
            &child_schema,
            &[],
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &arr_any,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert_eq!(
            sq_arr.params,
            vec![
                SqlParam::Str("$.\"a.b\".\"items\"[0][#-1].\"price$\"".to_string()),
                SqlParam::Str("$.\"a.b\".\"items\"[0][#-1].\"q\\\"w\"".to_string()),
                SqlParam::Str("$.\"a.b\".\"items\"[0][#-1].\"caf\\u00e9\"".to_string()),
                SqlParam::Str("$.\"a.b\".\"items\"[0][#-1].\"100%s\"".to_string()),
                SqlParam::Str("$.\"a.b\".\"items\"[0][#-1].\"[0]\"".to_string()),
            ]
        );

        let pg_arr = compile_select(
            &child_schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &arr_any,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_arr.sql.contains(
            "(\"items\".\"data\" #> ARRAY[%s, %s, %s, %s]::text[]) ?| ARRAY[%s, %s, %s, %s, %s]::text[]"
        ));
        assert_eq!(
            pg_arr.params,
            vec![
                SqlParam::Str("a.b".to_string()),
                SqlParam::Str("items".to_string()),
                SqlParam::Str("0".to_string()),
                SqlParam::Str("-1".to_string()),
                SqlParam::Str("price$".to_string()),
                SqlParam::Str("q\"w".to_string()),
                SqlParam::Str("caf\u{00e9}".to_string()),
                SqlParam::Str("100%s".to_string()),
                SqlParam::Str("[0]".to_string()),
            ]
        );

        // 2. Joined nullable FK nested path: positive promotes to INNER JOIN, negated keeps LEFT OUTER JOIN + IS NOT NULL guard
        let fk_nested = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::joined("parent", "data"),
            path: vec!["nested".to_string(), "sub".to_string()],
            op: JsonLookupOp::HasKeys {
                keys: vec!["x".to_string(), "y".to_string()],
            },
            guard_col_null: true,
        }));
        let pg_pos = compile_select(
            &child_schema,
            std::slice::from_ref(&parent_join),
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &fk_nested,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_pos.sql.contains("INNER JOIN \"parents\" AS \"j1\""));
        assert!(pg_pos
            .sql
            .contains("(\"j1\".\"data\" #> ARRAY[%s, %s]::text[]) ?& ARRAY[%s, %s]::text[]"));

        let fk_nested_neg = FilterNode::Not(Box::new(fk_nested));
        let sq_neg = compile_select(
            &child_schema,
            std::slice::from_ref(&parent_join),
            Dialect::Sqlite,
            &[SelectItem::Col(ColRef::base("id"))],
            &fk_nested_neg,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq_neg.sql.contains("LEFT OUTER JOIN \"parents\" AS \"j1\""));
        assert!(sq_neg.sql.contains(
            "WHERE NOT (((JSON_TYPE(\"j1\".\"data\", %s) IS NOT NULL AND JSON_TYPE(\"j1\".\"data\", %s) IS NOT NULL) AND \"j1\".\"data\" IS NOT NULL))"
        ));

        let pg_neg = compile_select(
            &child_schema,
            std::slice::from_ref(&parent_join),
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &fk_nested_neg,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_neg.sql.contains("LEFT OUTER JOIN \"parents\" AS \"j1\""));
        assert!(pg_neg.sql.contains(
            "WHERE NOT (((\"j1\".\"data\" #> ARRAY[%s, %s]::text[]) ?& ARRAY[%s, %s]::text[] AND \"j1\".\"data\" IS NOT NULL))"
        ));
    }
}
