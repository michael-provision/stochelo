use crate::compiler::{
    OuterCtx, SqlExpr, col_ref_effective_nullable, col_ref_target_nullable, compile_filter,
    escape_like, push_cmp_op, push_col_ref, quote_identifier, render_agg_expr_ctx, render_expr_ctx,
    render_scalar_expr_ctx, scalar_expr_can_be_null,
};
use crate::ir::{
    AggFunc, AggSpec, ArithOp, ColRef, Dialect, ExprCmpOp, FilterNode, GroupByTerm, JoinKind,
    JoinSpec, OrderTarget, OrderTerm, ScalarExpr, SelectItem, SqlParam, SubqueryPlan, TableSchema,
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
    Duration,
}

impl DateSourceKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "date" => Some(Self::Date),
            "datetime" => Some(Self::DateTime),
            "time" => Some(Self::Time),
            "duration" => Some(Self::Duration),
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
    Interval,
    Jsonb,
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
            "interval" => Some(Self::Interval),
            "jsonb" => Some(Self::Jsonb),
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
            Self::Interval => "interval",
            Self::Jsonb => "jsonb",
        }
    }
}

pub const RAW_SQL_FUNC_PREFIX: &str = "\x1f__stochelo_raw_sql__:";
pub const EXT_AGG_FUNC_PREFIX: &str = "\x1f__stochelo_ext_agg__:";
pub const EXT_AGG_FILTERED_FUNC_PREFIX: &str = "\x1f__stochelo_ext_agg_filtered__:";
pub const JSON_ARRAY_FUNC_NAME: &str = "__stochelo_json_array__";
pub const JSON_EXPR_EXTRACT_FUNC_NAME: &str = "__stochelo_json_extract__";
pub const RANDOM_FUNC_NAME: &str = "__stochelo_random__";

fn is_plain_sql_func_ident(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_alphabetic() || first == b'_') {
        return false;
    }
    bytes[1..]
        .iter()
        .all(|b| b.is_ascii_alphanumeric() || *b == b'_')
}

pub fn is_ext_agg_func_name(name: &str) -> bool {
    name.starts_with(EXT_AGG_FUNC_PREFIX) || name.starts_with(EXT_AGG_FILTERED_FUNC_PREFIX)
}

pub fn is_valid_sql_func_name(name: &str) -> bool {
    if let Some(body) = name.strip_prefix(RAW_SQL_FUNC_PREFIX) {
        return !body.trim().is_empty();
    }
    if let Some(body) = name.strip_prefix(EXT_AGG_FUNC_PREFIX) {
        return is_plain_sql_func_ident(body);
    }
    if let Some(body) = name.strip_prefix(EXT_AGG_FILTERED_FUNC_PREFIX) {
        return is_plain_sql_func_ident(body);
    }
    is_plain_sql_func_ident(name)
}

pub fn is_valid_collation_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    !bytes.is_empty()
        && bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || *b == b'_' || *b == b'-')
}

pub fn is_valid_pg_array_type(ty: &str) -> bool {
    let mut base = ty;
    let mut dims = 0usize;
    while let Some(stripped) = base.strip_suffix("[]") {
        base = stripped;
        dims += 1;
    }
    if dims == 0 || dims > 8 {
        return false;
    }
    if matches!(
        base,
        "integer"
            | "bigint"
            | "smallint"
            | "boolean"
            | "double precision"
            | "real"
            | "float4"
            | "numeric"
            | "text"
            | "uuid"
            | "date"
            | "time"
            | "timestamp"
            | "timestamp with time zone"
            | "timestamptz"
            | "json"
            | "jsonb"
    ) {
        return true;
    }
    if let Some(inner) = base
        .strip_prefix("numeric(")
        .and_then(|s| s.strip_suffix(')'))
        && let Some((precision, scale)) = inner.split_once(',')
        && precision
            .bytes()
            .chain(scale.bytes())
            .all(|b| b.is_ascii_digit())
        && let (Ok(p), Ok(s)) = (precision.parse::<u16>(), scale.parse::<u16>())
    {
        return (1..=1000).contains(&p) && s <= p;
    }
    if let Some(rest) = base.strip_prefix("varchar(")
        && let Some(digits) = rest.strip_suffix(')')
    {
        return !digits.is_empty()
            && digits.len() <= 9
            && digits.bytes().all(|b| b.is_ascii_digit())
            && digits.parse::<u32>().is_ok_and(|n| n > 0);
    }
    false
}

pub fn is_valid_pg_cast_type(ty: &str) -> bool {
    if is_valid_pg_array_type(ty) {
        return true;
    }
    matches!(
        ty,
        "int4range"
            | "int8range"
            | "numrange"
            | "daterange"
            | "tstzrange"
            | "tsrange"
            | "hstore"
            | "smallint"
            | "integer"
            | "bigint"
            | "double precision"
            | "numeric"
            | "text"
            | "boolean"
            | "date"
            | "time"
            | "timestamp"
            | "timestamp with time zone"
            | "timestamptz"
            | "uuid"
            | "json"
            | "jsonb"
            | "regconfig"
            | "tsvector"
            | "tsquery"
    )
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgSearchQueryKind {
    Plain,
    Phrase,
    Raw,
    Websearch,
}

impl PgSearchQueryKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "plain" => Some(Self::Plain),
            "phrase" => Some(Self::Phrase),
            "raw" => Some(Self::Raw),
            "websearch" => Some(Self::Websearch),
            _ => None,
        }
    }

    pub fn as_pg_func(self) -> &'static str {
        match self {
            Self::Plain => "plainto_tsquery",
            Self::Phrase => "phraseto_tsquery",
            Self::Raw => "to_tsquery",
            Self::Websearch => "websearch_to_tsquery",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgSearchCombineOp {
    And,
    Or,
}

impl PgSearchCombineOp {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "and" | "&&" => Some(Self::And),
            "or" | "||" => Some(Self::Or),
            _ => None,
        }
    }

    pub fn as_pg_op(self) -> &'static str {
        match self {
            Self::And => "&&",
            Self::Or => "||",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgTrigramKind {
    Similarity,
    WordSimilarity,
    StrictWordSimilarity,
    Distance,
    WordDistance,
    StrictWordDistance,
}

impl PgTrigramKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "similarity" => Some(Self::Similarity),
            "word_similarity" => Some(Self::WordSimilarity),
            "strict_word_similarity" => Some(Self::StrictWordSimilarity),
            "distance" => Some(Self::Distance),
            "word_distance" => Some(Self::WordDistance),
            "strict_word_distance" => Some(Self::StrictWordDistance),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgRangeFuncKind {
    Lower,
    Upper,
    IsEmpty,
    LowerInc,
    UpperInc,
    LowerInf,
    UpperInf,
}

impl PgRangeFuncKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "startswith" | "lower" => Some(Self::Lower),
            "endswith" | "upper" => Some(Self::Upper),
            "isempty" => Some(Self::IsEmpty),
            "lower_inc" => Some(Self::LowerInc),
            "upper_inc" => Some(Self::UpperInc),
            "lower_inf" => Some(Self::LowerInf),
            "upper_inf" => Some(Self::UpperInf),
            _ => None,
        }
    }

    pub fn as_pg_func(self) -> &'static str {
        match self {
            Self::Lower => "LOWER",
            Self::Upper => "UPPER",
            Self::IsEmpty => "ISEMPTY",
            Self::LowerInc => "LOWER_INC",
            Self::UpperInc => "UPPER_INC",
            Self::LowerInf => "LOWER_INF",
            Self::UpperInf => "UPPER_INF",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgHStoreFuncKind {
    AKeys,
    AVals,
}

impl PgHStoreFuncKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "keys" | "akeys" => Some(Self::AKeys),
            "values" | "avals" => Some(Self::AVals),
            _ => None,
        }
    }

    pub fn as_pg_func(self) -> &'static str {
        match self {
            Self::AKeys => "akeys",
            Self::AVals => "avals",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgBinaryOpKind {
    Contains,
    ContainedBy,
    Overlap,
    FullyLt,
    FullyGt,
    NotLt,
    NotGt,
    AdjacentTo,
    HasKey,
    HasKeys,
    HasAnyKeys,
    TrigramSimilar,
    TrigramWordSimilar,
    TrigramStrictWordSimilar,
}

impl PgBinaryOpKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "contains" => Some(Self::Contains),
            "contained_by" => Some(Self::ContainedBy),
            "overlap" => Some(Self::Overlap),
            "fully_lt" => Some(Self::FullyLt),
            "fully_gt" => Some(Self::FullyGt),
            "not_lt" => Some(Self::NotLt),
            "not_gt" => Some(Self::NotGt),
            "adjacent_to" => Some(Self::AdjacentTo),
            "has_key" => Some(Self::HasKey),
            "has_keys" => Some(Self::HasKeys),
            "has_any_keys" => Some(Self::HasAnyKeys),
            "trigram_similar" => Some(Self::TrigramSimilar),
            "trigram_word_similar" => Some(Self::TrigramWordSimilar),
            "trigram_strict_word_similar" => Some(Self::TrigramStrictWordSimilar),
            _ => None,
        }
    }

    pub fn as_pg_op(self) -> &'static str {
        match self {
            Self::Contains => "@>",
            Self::ContainedBy => "<@",
            Self::Overlap => "&&",
            Self::FullyLt => "<<",
            Self::FullyGt => ">>",
            Self::NotLt => "&>",
            Self::NotGt => "&<",
            Self::AdjacentTo => "-|-",
            Self::HasKey => "?",
            Self::HasKeys => "?&",
            Self::HasAnyKeys => "?|",
            Self::TrigramSimilar => "%%",
            Self::TrigramWordSimilar => "%%>",
            Self::TrigramStrictWordSimilar => "%%>>",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TupleCmpOp {
    Eq,
    Gt,
    Gte,
    Lt,
    Lte,
}

impl TupleCmpOp {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "exact" | "eq" => Some(Self::Eq),
            "gt" => Some(Self::Gt),
            "gte" => Some(Self::Gte),
            "lt" => Some(Self::Lt),
            "lte" => Some(Self::Lte),
            _ => None,
        }
    }

    pub fn as_sql_op(self) -> &'static str {
        match self {
            Self::Eq => "=",
            Self::Gt => ">",
            Self::Gte => ">=",
            Self::Lt => "<",
            Self::Lte => "<=",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MathFuncKind {
    Ceil,
    Floor,
    Round,
    Sqrt,
    Sign,
    Exp,
    Ln,
    Log,
    Radians,
    Degrees,
    Sin,
    Cos,
    Tan,
    ASin,
    ACos,
    ATan,
    ATan2,
    Cot,
    Pi,
}

impl MathFuncKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "ceil" => Some(Self::Ceil),
            "floor" => Some(Self::Floor),
            "round" => Some(Self::Round),
            "sqrt" => Some(Self::Sqrt),
            "sign" => Some(Self::Sign),
            "exp" => Some(Self::Exp),
            "ln" => Some(Self::Ln),
            "log" => Some(Self::Log),
            "radians" => Some(Self::Radians),
            "degrees" => Some(Self::Degrees),
            "sin" => Some(Self::Sin),
            "cos" => Some(Self::Cos),
            "tan" => Some(Self::Tan),
            "asin" => Some(Self::ASin),
            "acos" => Some(Self::ACos),
            "atan" => Some(Self::ATan),
            "atan2" => Some(Self::ATan2),
            "cot" => Some(Self::Cot),
            "pi" => Some(Self::Pi),
            _ => None,
        }
    }

    pub fn as_sql_name(self) -> &'static str {
        match self {
            Self::Ceil => "CEILING",
            Self::Floor => "FLOOR",
            Self::Round => "ROUND",
            Self::Sqrt => "SQRT",
            Self::Sign => "SIGN",
            Self::Exp => "EXP",
            Self::Ln => "LN",
            Self::Log => "LOG",
            Self::Radians => "RADIANS",
            Self::Degrees => "DEGREES",
            Self::Sin => "SIN",
            Self::Cos => "COS",
            Self::Tan => "TAN",
            Self::ASin => "ASIN",
            Self::ACos => "ACOS",
            Self::ATan => "ATAN",
            Self::ATan2 => "ATAN2",
            Self::Cot => "COT",
            Self::Pi => "PI",
        }
    }

    pub fn expected_arity(self) -> usize {
        match self {
            Self::Pi => 0,
            Self::Log | Self::ATan2 | Self::Round => 2,
            _ => 1,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TextFuncKind {
    LPad,
    RPad,
    Ord,
    MD5,
    SHA1,
    SHA224,
    SHA256,
    SHA384,
    SHA512,
}

impl TextFuncKind {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "lpad" => Some(Self::LPad),
            "rpad" => Some(Self::RPad),
            "ord" => Some(Self::Ord),
            "md5" => Some(Self::MD5),
            "sha1" => Some(Self::SHA1),
            "sha224" => Some(Self::SHA224),
            "sha256" => Some(Self::SHA256),
            "sha384" => Some(Self::SHA384),
            "sha512" => Some(Self::SHA512),
            _ => None,
        }
    }

    pub fn expected_arity(self) -> usize {
        match self {
            Self::LPad | Self::RPad => 3,
            _ => 1,
        }
    }

    pub fn sqlite_sql_name(self) -> &'static str {
        match self {
            Self::LPad => "LPAD",
            Self::RPad => "RPAD",
            Self::Ord => "UNICODE",
            Self::MD5 => "MD5",
            Self::SHA1 => "SHA1",
            Self::SHA224 => "SHA224",
            Self::SHA256 => "SHA256",
            Self::SHA384 => "SHA384",
            Self::SHA512 => "SHA512",
        }
    }

    pub fn pg_sha_algo(self) -> Option<&'static str> {
        match self {
            Self::SHA1 => Some("sha1"),
            Self::SHA224 => Some("sha224"),
            Self::SHA256 => Some("sha256"),
            Self::SHA384 => Some("sha384"),
            Self::SHA512 => Some("sha512"),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PgArrayOp {
    Contains,
    ContainedBy,
    Overlap,
}

impl PgArrayOp {
    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "contains" => Some(Self::Contains),
            "contained_by" => Some(Self::ContainedBy),
            "overlap" => Some(Self::Overlap),
            _ => None,
        }
    }

    pub fn as_pg_op(self) -> &'static str {
        match self {
            Self::Contains => "@>",
            Self::ContainedBy => "<@",
            Self::Overlap => "&&",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SqliteCompileError {
    JsonContainsUnsupported,
    JsonContainedByUnsupported,
    NegativeRoundPrecision,
    ExtractDurationUnsupported,
    LimitInCompoundSubquery,
    OrderByInCompoundSubquery,
}

impl SqliteCompileError {
    pub fn message(self) -> &'static str {
        match self {
            Self::JsonContainsUnsupported => {
                "contains lookup is not supported on this database backend."
            }
            Self::JsonContainedByUnsupported => {
                "contained_by lookup is not supported on this database backend."
            }
            Self::NegativeRoundPrecision => "SQLite does not support negative precision.",
            Self::ExtractDurationUnsupported => {
                "Extract requires native DurationField database support."
            }
            Self::LimitInCompoundSubquery => {
                "LIMIT/OFFSET not allowed in subqueries of compound statements."
            }
            Self::OrderByInCompoundSubquery => {
                "ORDER BY not allowed in subqueries of compound statements."
            }
        }
    }

    pub fn is_not_supported(self) -> bool {
        matches!(
            self,
            Self::JsonContainsUnsupported | Self::JsonContainedByUnsupported
        )
    }

    pub fn is_database_error(self) -> bool {
        matches!(
            self,
            Self::LimitInCompoundSubquery | Self::OrderByInCompoundSubquery
        )
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum TzSpec {
    None,
    Utc,
    Dynamic {
        sqlite_tz: SqlParam,
        sqlite_conn_tz: SqlParam,
        pg_tz: SqlParam,
    },
}

impl TzSpec {
    pub fn from_use_utc(use_utc: bool) -> Self {
        if use_utc {
            Self::Utc
        } else {
            Self::None
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum CoverageExtExpr {
    DateExtract {
        part: DatePart,
        source_kind: DateSourceKind,
        expr: Box<ScalarExpr>,
        tz: TzSpec,
    },
    TruncDate {
        expr: Box<ScalarExpr>,
        tz: TzSpec,
    },
    TruncTime {
        expr: Box<ScalarExpr>,
        tz: TzSpec,
    },
    DateTrunc {
        kind: DateTruncKind,
        source_kind: DateSourceKind,
        output_kind: DateSourceKind,
        expr: Box<ScalarExpr>,
        tz: TzSpec,
    },
    DurationArith {
        op: ArithOp,
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    TemporalSub {
        kind: DateSourceKind,
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    Now,
    Uuid4 {
        pg_legacy: bool,
    },
    Uuid7(Option<Box<ScalarExpr>>),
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
    ArrayLen(Box<ScalarExpr>),
    MathFunc {
        kind: MathFuncKind,
        args: Vec<ScalarExpr>,
        pg_float_mask: u8,
        sqlite_neg_round: bool,
    },
    TextFunc {
        kind: TextFuncKind,
        args: Vec<ScalarExpr>,
    },
    Collate {
        expr: Box<ScalarExpr>,
        collation: String,
    },
    GenericFunc {
        function: String,
        args: Vec<ScalarExpr>,
    },
    PgSearchVector {
        items: Vec<(ScalarExpr, bool)>,
        config: Option<Box<ScalarExpr>>,
        weight: Option<Box<ScalarExpr>>,
    },
    PgSearchVectorConcat {
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    PgSearchQuery {
        value: Box<ScalarExpr>,
        config: Option<Box<ScalarExpr>>,
        kind: PgSearchQueryKind,
        invert: bool,
    },
    PgSearchQueryCombine {
        left: Box<ScalarExpr>,
        op: PgSearchCombineOp,
        right: Box<ScalarExpr>,
    },
    PgSearchRank {
        vector: Box<ScalarExpr>,
        query: Box<ScalarExpr>,
        weights: Option<Vec<f64>>,
        normalization: Option<Box<ScalarExpr>>,
        cover_density: bool,
    },
    PgTrigram {
        kind: PgTrigramKind,
        left: Box<ScalarExpr>,
        right: Box<ScalarExpr>,
    },
    PgHStoreKey {
        expr: Box<ScalarExpr>,
        key: String,
    },
    PgRangeFunc {
        kind: PgRangeFuncKind,
        expr: Box<ScalarExpr>,
    },
    PgHStoreFunc {
        kind: PgHStoreFuncKind,
        expr: Box<ScalarExpr>,
    },
    PgCastExpr {
        expr: Box<ScalarExpr>,
        pg_type: String,
    },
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
    TextValues {
        values: Vec<String>,
        sqlite_json5: bool,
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
    Contains {
        pg_param: SqlParam,
    },
    ContainedBy {
        pg_param: SqlParam,
    },
    ContainsExpr {
        rhs: Box<ScalarExpr>,
    },
    ContainedByExpr {
        rhs: Box<ScalarExpr>,
    },
    TextLookup {
        op: TextLookupKind,
        pattern: String,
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
    ExprRangeExpr {
        lhs: ScalarExpr,
        lo: ScalarExpr,
        hi: ScalarExpr,
        guard_lhs_null: bool,
    },
    ExprTextLookup {
        lhs: ScalarExpr,
        op: TextLookupKind,
        pattern: String,
        guard_lhs_null: bool,
        strip_hyphens_sqlite: bool,
    },
    ExprTextLookupExpr {
        lhs: ScalarExpr,
        op: TextLookupKind,
        rhs: ScalarExpr,
        guard_lhs_null: bool,
        guard_rhs_null: bool,
        strip_hyphens_sqlite: bool,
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
    PgArrayLookup {
        col_ref: ColRef,
        op: PgArrayOp,
        elems: Vec<SqlParam>,
        pg_array_type: String,
        guard_col_null: bool,
    },
    PgArrayExprLookup {
        lhs: ScalarExpr,
        op: PgArrayOp,
        elems: Vec<SqlParam>,
        pg_array_type: String,
        guard_lhs_null: bool,
    },
    PgSearchMatch {
        vector: ScalarExpr,
        query: ScalarExpr,
        guard_lhs_null: bool,
    },
    PgBinaryOp {
        lhs: ScalarExpr,
        op: PgBinaryOpKind,
        rhs: ScalarExpr,
        rhs_cast: Option<String>,
        guard_lhs_null: bool,
        guard_rhs_null: bool,
    },
    TupleCmp {
        lhs_cols: Vec<ColRef>,
        op: TupleCmpOp,
        rhs_vals: Vec<SqlParam>,
        guard_null: bool,
    },
    TupleIn {
        lhs_cols: Vec<ColRef>,
        rows: Vec<Vec<SqlParam>>,
        guard_null: bool,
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
    ExprRangeExpr {
        lhs: ScalarExpr,
        lo: ScalarExpr,
        hi: ScalarExpr,
    },
    ExprTextLookup {
        lhs: ScalarExpr,
        op: TextLookupKind,
        pattern: String,
        strip_hyphens_sqlite: bool,
    },
    ExprTextLookupExpr {
        lhs: ScalarExpr,
        op: TextLookupKind,
        rhs: ScalarExpr,
        strip_hyphens_sqlite: bool,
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
    PgArrayLookup {
        col_ref: ColRef,
        op: PgArrayOp,
        elems: Vec<SqlParam>,
        pg_array_type: String,
    },
    PgArrayExprLookup {
        lhs: ScalarExpr,
        op: PgArrayOp,
        elems: Vec<SqlParam>,
        pg_array_type: String,
    },
    PgSearchMatch {
        vector: ScalarExpr,
        query: ScalarExpr,
    },
    PgBinaryOp {
        lhs: ScalarExpr,
        op: PgBinaryOpKind,
        rhs: ScalarExpr,
        rhs_cast: Option<String>,
    },
    TupleCmp {
        lhs_cols: Vec<ColRef>,
        op: TupleCmpOp,
        rhs_vals: Vec<SqlParam>,
    },
    TupleIn {
        lhs_cols: Vec<ColRef>,
        rows: Vec<Vec<SqlParam>>,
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
            | Self::PgTypeCast { expr, .. }
            | Self::ArrayLen(expr)
            | Self::Collate { expr, .. } => expr.subquery_depth(),
            Self::Now | Self::Uuid4 { .. } => 0,
            Self::Uuid7(shift) => shift.as_deref().map_or(0, ScalarExpr::subquery_depth),
            Self::Repeat { expr, number } => expr.subquery_depth().max(number.subquery_depth()),
            Self::StrIndex { expr, substr } => expr.subquery_depth().max(substr.subquery_depth()),
            Self::Mod { left, right, .. }
            | Self::Power { left, right }
            | Self::DurationArith { left, right, .. }
            | Self::TemporalSub { left, right, .. } => {
                left.subquery_depth().max(right.subquery_depth())
            }
            Self::BoolFilter(node) => node.subquery_depth(),
            Self::MathFunc { args, .. }
            | Self::TextFunc { args, .. }
            | Self::GenericFunc { args, .. } => {
                args.iter().map(|a| a.subquery_depth()).max().unwrap_or(0)
            }
            Self::PgSearchVector {
                items,
                config,
                weight,
            } => {
                let mut d = items
                    .iter()
                    .map(|(e, _)| e.subquery_depth())
                    .max()
                    .unwrap_or(0);
                if let Some(c) = config {
                    d = d.max(c.subquery_depth());
                }
                if let Some(w) = weight {
                    d = d.max(w.subquery_depth());
                }
                d
            }
            Self::PgSearchVectorConcat { left, right }
            | Self::PgSearchQueryCombine { left, right, .. }
            | Self::PgTrigram { left, right, .. } => {
                left.subquery_depth().max(right.subquery_depth())
            }
            Self::PgSearchQuery { value, config, .. } => value
                .subquery_depth()
                .max(config.as_ref().map_or(0, |c| c.subquery_depth())),
            Self::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => vector
                .subquery_depth()
                .max(query.subquery_depth())
                .max(normalization.as_ref().map_or(0, |n| n.subquery_depth())),
            Self::PgHStoreKey { expr, .. }
            | Self::PgRangeFunc { expr, .. }
            | Self::PgHStoreFunc { expr, .. }
            | Self::PgCastExpr { expr, .. } => expr.subquery_depth(),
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
            | Self::PgTypeCast { expr, .. }
            | Self::ArrayLen(expr)
            | Self::Collate { expr, .. }
            | Self::PgHStoreKey { expr, .. }
            | Self::PgRangeFunc { expr, .. }
            | Self::PgHStoreFunc { expr, .. }
            | Self::PgCastExpr { expr, .. } => expr.contains_agg(),
            Self::Now | Self::Uuid4 { .. } => false,
            Self::Uuid7(shift) => shift.as_deref().is_some_and(ScalarExpr::contains_agg),
            Self::Repeat { expr, number } => expr.contains_agg() || number.contains_agg(),
            Self::StrIndex { expr, substr } => expr.contains_agg() || substr.contains_agg(),
            Self::Mod { left, right, .. }
            | Self::Power { left, right }
            | Self::DurationArith { left, right, .. }
            | Self::TemporalSub { left, right, .. }
            | Self::PgSearchVectorConcat { left, right }
            | Self::PgSearchQueryCombine { left, right, .. }
            | Self::PgTrigram { left, right, .. } => {
                left.contains_agg() || right.contains_agg()
            }
            Self::BoolFilter(node) => node.contains_agg(),
            Self::MathFunc { args, .. } | Self::TextFunc { args, .. } => {
                args.iter().any(|a| a.contains_agg())
            }
            Self::GenericFunc { function, args } => {
                is_ext_agg_func_name(function) || args.iter().any(|a| a.contains_agg())
            }
            Self::PgSearchVector {
                items,
                config,
                weight,
            } => {
                items.iter().any(|(e, _)| e.contains_agg())
                    || config.as_ref().is_some_and(|c| c.contains_agg())
                    || weight.as_ref().is_some_and(|w| w.contains_agg())
            }
            Self::PgSearchQuery { value, config, .. } => {
                value.contains_agg() || config.as_ref().is_some_and(|c| c.contains_agg())
            }
            Self::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => {
                vector.contains_agg()
                    || query.contains_agg()
                    || normalization.as_ref().is_some_and(|n| n.contains_agg())
            }
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut impl crate::ir::GroupingColumns) {
        match self {
            Self::DateExtract { expr, .. }
            | Self::TruncDate { expr, .. }
            | Self::TruncTime { expr, .. }
            | Self::DateTrunc { expr, .. }
            | Self::Reverse(expr)
            | Self::Chr(expr)
            | Self::PgTypeCast { expr, .. }
            | Self::ArrayLen(expr)
            | Self::Collate { expr, .. }
            | Self::PgHStoreKey { expr, .. }
            | Self::PgRangeFunc { expr, .. }
            | Self::PgHStoreFunc { expr, .. }
            | Self::PgCastExpr { expr, .. } => expr.collect_ungrouped_col_refs(out),
            Self::Now | Self::Uuid4 { .. } => {}
            Self::Uuid7(shift) => {
                if let Some(s) = shift {
                    s.collect_ungrouped_col_refs(out);
                }
            }
            Self::Repeat { expr, number } => {
                expr.collect_ungrouped_col_refs(out);
                number.collect_ungrouped_col_refs(out);
            }
            Self::StrIndex { expr, substr } => {
                expr.collect_ungrouped_col_refs(out);
                substr.collect_ungrouped_col_refs(out);
            }
            Self::Mod { left, right, .. }
            | Self::Power { left, right }
            | Self::DurationArith { left, right, .. }
            | Self::TemporalSub { left, right, .. }
            | Self::PgSearchVectorConcat { left, right }
            | Self::PgSearchQueryCombine { left, right, .. }
            | Self::PgTrigram { left, right, .. } => {
                left.collect_ungrouped_col_refs(out);
                right.collect_ungrouped_col_refs(out);
            }
            Self::BoolFilter(node) => node.collect_ungrouped_col_refs(out),
            Self::MathFunc { args, .. } | Self::TextFunc { args, .. } => {
                for a in args {
                    a.collect_ungrouped_col_refs(out);
                }
            }
            Self::GenericFunc { function, args } => {
                if !is_ext_agg_func_name(function) {
                    for a in args {
                        a.collect_ungrouped_col_refs(out);
                    }
                }
            }
            Self::PgSearchVector {
                items,
                config,
                weight,
            } => {
                for (e, _) in items {
                    e.collect_ungrouped_col_refs(out);
                }
                if let Some(c) = config {
                    c.collect_ungrouped_col_refs(out);
                }
                if let Some(w) = weight {
                    w.collect_ungrouped_col_refs(out);
                }
            }
            Self::PgSearchQuery { value, config, .. } => {
                value.collect_ungrouped_col_refs(out);
                if let Some(c) = config {
                    c.collect_ungrouped_col_refs(out);
                }
            }
            Self::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => {
                vector.collect_ungrouped_col_refs(out);
                query.collect_ungrouped_col_refs(out);
                if let Some(n) = normalization {
                    n.collect_ungrouped_col_refs(out);
                }
            }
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
            | Self::PgTypeCast { expr, .. }
            | Self::ArrayLen(expr)
            | Self::Collate { expr, .. }
            | Self::PgHStoreKey { expr, .. }
            | Self::PgRangeFunc { expr, .. }
            | Self::PgHStoreFunc { expr, .. }
            | Self::PgCastExpr { expr, .. } => expr.contains_json_object(),
            Self::Now | Self::Uuid4 { .. } => false,
            Self::Uuid7(shift) => shift.as_deref().is_some_and(ScalarExpr::contains_json_object),
            Self::Repeat { expr, number } => {
                expr.contains_json_object() || number.contains_json_object()
            }
            Self::StrIndex { expr, substr } => {
                expr.contains_json_object() || substr.contains_json_object()
            }
            Self::Mod { left, right, .. }
            | Self::Power { left, right }
            | Self::DurationArith { left, right, .. }
            | Self::TemporalSub { left, right, .. }
            | Self::PgSearchVectorConcat { left, right }
            | Self::PgSearchQueryCombine { left, right, .. }
            | Self::PgTrigram { left, right, .. } => {
                left.contains_json_object() || right.contains_json_object()
            }
            Self::BoolFilter(node) => node.contains_json_object(),
            Self::MathFunc { args, .. } | Self::TextFunc { args, .. } => {
                args.iter().any(|a| a.contains_json_object())
            }
            Self::GenericFunc { function, args } => {
                function == JSON_ARRAY_FUNC_NAME || args.iter().any(|a| a.contains_json_object())
            }
            Self::PgSearchVector {
                items,
                config,
                weight,
            } => {
                items.iter().any(|(e, _)| e.contains_json_object())
                    || config.as_ref().is_some_and(|c| c.contains_json_object())
                    || weight.as_ref().is_some_and(|w| w.contains_json_object())
            }
            Self::PgSearchQuery { value, config, .. } => {
                value.contains_json_object()
                    || config.as_ref().is_some_and(|c| c.contains_json_object())
            }
            Self::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => {
                vector.contains_json_object()
                    || query.contains_json_object()
                    || normalization
                        .as_ref()
                        .is_some_and(|n| n.contains_json_object())
            }
        }
    }
}

impl CoverageExtFilter {
    pub(crate) fn raises_empty_result(&self, dialect: Option<Dialect>) -> bool {
        match self {
            Self::DecimalAggCmp { agg, .. } => agg.raises_empty_result(dialect),
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. }
            | Self::PgArrayExprLookup { lhs, .. } => lhs.raises_empty_result(dialect),
            Self::ExprRangeExpr { lhs, lo, hi, .. } => {
                lhs.raises_empty_result(dialect)
                    || lo.raises_empty_result(dialect)
                    || hi.raises_empty_result(dialect)
            }
            Self::ExprTextLookupExpr { lhs, rhs, .. }
            | Self::PgBinaryOp { lhs, rhs, .. }
            | Self::PgSearchMatch {
                vector: lhs,
                query: rhs,
                ..
            } => lhs.raises_empty_result(dialect) || rhs.raises_empty_result(dialect),
            _ => false,
        }
    }

    pub fn subquery_depth(&self) -> usize {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. }
            | Self::PgArrayExprLookup { lhs, .. } => lhs.subquery_depth(),
            Self::ExprRangeExpr { lhs, lo, hi, .. } => lhs
                .subquery_depth()
                .max(lo.subquery_depth())
                .max(hi.subquery_depth()),
            Self::ExprTextLookupExpr { lhs, rhs, .. }
            | Self::PgBinaryOp { lhs, rhs, .. } => {
                lhs.subquery_depth().max(rhs.subquery_depth())
            }
            Self::PgSearchMatch { vector, query, .. } => {
                vector.subquery_depth().max(query.subquery_depth())
            }
            Self::JsonLookup { op, .. } => match op {
                JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } => {
                    rhs.subquery_depth()
                }
                _ => 0,
            },
            Self::DecimalAggCmp { agg, .. } => agg.subquery_depth(),
            Self::PgArrayLookup { .. } | Self::TupleCmp { .. } | Self::TupleIn { .. } => 0,
        }
    }

    pub fn contains_subquery(&self) -> bool {
        self.subquery_depth() > 0
    }

    pub fn contains_agg(&self) -> bool {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. }
            | Self::PgArrayExprLookup { lhs, .. } => lhs.contains_agg(),
            Self::ExprRangeExpr { lhs, lo, hi, .. } => {
                lhs.contains_agg() || lo.contains_agg() || hi.contains_agg()
            }
            Self::ExprTextLookupExpr { lhs, rhs, .. }
            | Self::PgBinaryOp { lhs, rhs, .. } => lhs.contains_agg() || rhs.contains_agg(),
            Self::PgSearchMatch { vector, query, .. } => {
                vector.contains_agg() || query.contains_agg()
            }
            Self::JsonLookup { op, .. } => match op {
                JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } => {
                    rhs.contains_agg()
                }
                _ => false,
            },
            Self::DecimalAggCmp { .. } => true,
            Self::PgArrayLookup { .. } | Self::TupleCmp { .. } | Self::TupleIn { .. } => false,
        }
    }

    pub fn collect_ungrouped_col_refs(&self, out: &mut impl crate::ir::GroupingColumns) {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. }
            | Self::PgArrayExprLookup { lhs, .. } => lhs.collect_ungrouped_col_refs(out),
            Self::ExprRangeExpr { lhs, lo, hi, .. } => {
                lhs.collect_ungrouped_col_refs(out);
                lo.collect_ungrouped_col_refs(out);
                hi.collect_ungrouped_col_refs(out);
            }
            Self::ExprTextLookupExpr { lhs, rhs, .. }
            | Self::PgBinaryOp { lhs, rhs, .. } => {
                lhs.collect_ungrouped_col_refs(out);
                rhs.collect_ungrouped_col_refs(out);
            }
            Self::PgSearchMatch { vector, query, .. } => {
                vector.collect_ungrouped_col_refs(out);
                query.collect_ungrouped_col_refs(out);
            }
            Self::JsonLookup { col_ref, op, .. } => {
                out.add_local(col_ref);
                if let JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } =
                    op
                {
                    rhs.collect_ungrouped_col_refs(out);
                }
            }
            Self::DecimalAggCmp { .. } => {}
            Self::PgArrayLookup { col_ref, .. } => {
                out.add_local(col_ref);
            }
            Self::TupleCmp { lhs_cols, .. } | Self::TupleIn { lhs_cols, .. } => {
                for col_ref in lhs_cols {
                    out.add_local(col_ref);
                }
            }
        }
    }

    pub fn contains_json_object(&self) -> bool {
        match self {
            Self::ExprInList { lhs, .. }
            | Self::ExprRange { lhs, .. }
            | Self::ExprTextLookup { lhs, .. }
            | Self::PgArrayExprLookup { lhs, .. } => lhs.contains_json_object(),
            Self::ExprRangeExpr { lhs, lo, hi, .. } => {
                lhs.contains_json_object()
                    || lo.contains_json_object()
                    || hi.contains_json_object()
            }
            Self::ExprTextLookupExpr { lhs, rhs, .. }
            | Self::PgBinaryOp { lhs, rhs, .. } => {
                lhs.contains_json_object() || rhs.contains_json_object()
            }
            Self::PgSearchMatch { vector, query, .. } => {
                vector.contains_json_object() || query.contains_json_object()
            }
            Self::DecimalAggCmp { agg, .. } => agg.contains_json_object(),
            Self::JsonLookup { op, .. } => match op {
                JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } => {
                    rhs.contains_json_object()
                }
                _ => false,
            },
            Self::PgArrayLookup { .. } | Self::TupleCmp { .. } | Self::TupleIn { .. } => false,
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
        | CoverageExtExpr::PgTypeCast { expr, .. }
        | CoverageExtExpr::ArrayLen(expr)
        | CoverageExtExpr::Collate { expr, .. } => scalar_expr_can_be_null(schema, joins, expr),
        CoverageExtExpr::Now | CoverageExtExpr::Uuid4 { .. } => false,
        CoverageExtExpr::Uuid7(shift) => shift
            .as_deref()
            .is_some_and(|s| scalar_expr_can_be_null(schema, joins, s)),
        CoverageExtExpr::Repeat { expr, number } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, number)
        }
        CoverageExtExpr::StrIndex { expr, substr } => {
            scalar_expr_can_be_null(schema, joins, expr)
                || scalar_expr_can_be_null(schema, joins, substr)
        }
        CoverageExtExpr::DurationArith { op, left, right } => {
            matches!(op, ArithOp::Div)
                || scalar_expr_can_be_null(schema, joins, left)
                || scalar_expr_can_be_null(schema, joins, right)
        }
        CoverageExtExpr::TemporalSub { left, right, .. } => {
            scalar_expr_can_be_null(schema, joins, left)
                || scalar_expr_can_be_null(schema, joins, right)
        }
        CoverageExtExpr::Mod { .. } | CoverageExtExpr::Power { .. } => true,
        CoverageExtExpr::GenericFunc { function, .. } => {
            function != JSON_ARRAY_FUNC_NAME && function != RANDOM_FUNC_NAME
        }
        CoverageExtExpr::MathFunc { kind, args, .. } => match kind {
            MathFuncKind::Pi => false,
            MathFuncKind::Ceil
            | MathFuncKind::Floor
            | MathFuncKind::Round
            | MathFuncKind::Sign
            | MathFuncKind::Exp
            | MathFuncKind::Radians
            | MathFuncKind::Degrees
            | MathFuncKind::Sin
            | MathFuncKind::Cos
            | MathFuncKind::Tan
            | MathFuncKind::ATan => args
                .iter()
                .any(|a| scalar_expr_can_be_null(schema, joins, a)),
            MathFuncKind::Sqrt
            | MathFuncKind::Ln
            | MathFuncKind::Log
            | MathFuncKind::ASin
            | MathFuncKind::ACos
            | MathFuncKind::ATan2
            | MathFuncKind::Cot => true,
        },
        CoverageExtExpr::TextFunc { args, .. } => args
            .iter()
            .any(|a| scalar_expr_can_be_null(schema, joins, a)),
        CoverageExtExpr::BoolFilter(node) => !matches!(
            node.as_ref(),
            FilterNode::AlwaysTrue
                | FilterNode::AlwaysFalse
                | FilterNode::Exists(_)
                | FilterNode::Not(_)
        ),
        CoverageExtExpr::PgSearchVector { .. }
        | CoverageExtExpr::PgSearchVectorConcat { .. }
        | CoverageExtExpr::PgSearchQuery { .. }
        | CoverageExtExpr::PgSearchQueryCombine { .. }
        | CoverageExtExpr::PgSearchRank { .. }
        | CoverageExtExpr::PgTrigram { .. }
        | CoverageExtExpr::PgHStoreKey { .. }
        | CoverageExtExpr::PgRangeFunc { .. }
        | CoverageExtExpr::PgHStoreFunc { .. } => true,
        CoverageExtExpr::PgCastExpr { expr, .. } => scalar_expr_can_be_null(schema, joins, expr),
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
            | CoverageExtExpr::Reverse(expr)
            | CoverageExtExpr::ArrayLen(expr)
            | CoverageExtExpr::Collate { expr, .. } => scalar_direct_col_join_key(expr),
            CoverageExtExpr::MathFunc { args, .. } | CoverageExtExpr::TextFunc { args, .. }
                if args.len() == 1 =>
            {
                scalar_direct_col_join_key(&args[0])
            }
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
        | CoverageExtFilter::ExprRangeExpr { lhs, .. }
        | CoverageExtFilter::ExprTextLookup { lhs, .. }
        | CoverageExtFilter::ExprTextLookupExpr { lhs, .. } => {
            scalar_direct_col_join_key(lhs) == Some(fk_name)
        }
        CoverageExtFilter::JsonLookup { col_ref, op, .. } => {
            col_ref.join_key.as_deref() == Some(fk_name) && !matches!(op, JsonLookupOp::IsNull(true))
        }
        CoverageExtFilter::DecimalAggCmp { .. } => false,
        CoverageExtFilter::PgArrayLookup { col_ref, .. } => {
            col_ref.join_key.as_deref() == Some(fk_name)
        }
        CoverageExtFilter::PgArrayExprLookup { lhs, .. }
        | CoverageExtFilter::PgBinaryOp { lhs, .. } => {
            scalar_direct_col_join_key(lhs) == Some(fk_name)
        }
        CoverageExtFilter::PgSearchMatch { vector, .. } => {
            scalar_direct_col_join_key(vector) == Some(fk_name)
        }
        CoverageExtFilter::TupleCmp { lhs_cols, .. } => {
            lhs_cols.iter().any(|c| c.join_key.as_deref() == Some(fk_name))
        }
        CoverageExtFilter::TupleIn { lhs_cols, rows, .. } => {
            !rows.is_empty() && lhs_cols.iter().any(|c| c.join_key.as_deref() == Some(fk_name))
        }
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
        CoverageExtFilter::TupleIn {
            lhs_cols,
            rows,
            guard_null,
        } => {
            let valid_rows: Vec<Vec<SqlParam>> = rows
                .into_iter()
                .filter(|r| !r.iter().any(SqlParam::is_null))
                .collect();
            if valid_rows.is_empty() {
                FilterNode::AlwaysFalse
            } else {
                FilterNode::CoverageExt(Box::new(CoverageExtFilter::TupleIn {
                    lhs_cols,
                    rows: valid_rows,
                    guard_null,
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
        CoverageExtFilter::ExprRangeExpr {
            lhs,
            lo,
            hi,
            guard_lhs_null,
        } => {
            let mut expr = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprRangeExpr {
                lhs: lhs.clone(),
                lo: lo.clone(),
                hi: hi.clone(),
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                expr = SqlExpr::And(Box::new(expr), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())));
            }
            expr
        }
        CoverageExtFilter::ExprTextLookup {
            lhs,
            op,
            pattern,
            guard_lhs_null,
            strip_hyphens_sqlite,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprTextLookup {
                lhs: lhs.clone(),
                op: *op,
                pattern: pattern.clone(),
                strip_hyphens_sqlite: *strip_hyphens_sqlite,
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::ExprTextLookupExpr {
            lhs,
            op,
            rhs,
            guard_lhs_null,
            guard_rhs_null,
            strip_hyphens_sqlite,
        } => {
            let mut expr =
                SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::ExprTextLookupExpr {
                    lhs: lhs.clone(),
                    op: *op,
                    rhs: rhs.clone(),
                    strip_hyphens_sqlite: *strip_hyphens_sqlite,
                }));
            if under_negation {
                if *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                    expr = SqlExpr::And(Box::new(expr), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())));
                }
                if *guard_rhs_null && scalar_expr_can_be_null(schema, joins, rhs) {
                    expr = SqlExpr::And(Box::new(expr), Box::new(SqlExpr::ScalarIsNotNull(rhs.clone())));
                }
            }
            expr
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
            if !under_negation || !*guard_col_null || matches!(op, JsonLookupOp::IsNull(_)) {
                return base;
            }
            let mut guarded = base;
            if col_ref_effective_nullable(schema, joins, col_ref) {
                guarded = SqlExpr::And(
                    Box::new(guarded),
                    Box::new(SqlExpr::IsNotNull(col_ref.clone())),
                );
            }
            if let JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } = op
                && let ScalarExpr::Col(other_col) = rhs.as_ref()
                && other_col != col_ref
                && col_ref_target_nullable(schema, joins, other_col)
            {
                guarded = SqlExpr::And(
                    Box::new(guarded),
                    Box::new(SqlExpr::IsNotNull(other_col.clone())),
                );
            }
            guarded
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
        CoverageExtFilter::PgArrayLookup {
            col_ref,
            op,
            elems,
            pg_array_type,
            guard_col_null,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::PgArrayLookup {
                col_ref: col_ref.clone(),
                op: *op,
                elems: elems.clone(),
                pg_array_type: pg_array_type.clone(),
            }));
            if under_negation
                && *guard_col_null
                && col_ref_effective_nullable(schema, joins, col_ref)
            {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::IsNotNull(col_ref.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::PgArrayExprLookup {
            lhs,
            op,
            elems,
            pg_array_type,
            guard_lhs_null,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::PgArrayExprLookup {
                lhs: lhs.clone(),
                op: *op,
                elems: elems.clone(),
                pg_array_type: pg_array_type.clone(),
            }));
            if under_negation && *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                SqlExpr::And(Box::new(base), Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())))
            } else {
                base
            }
        }
        CoverageExtFilter::PgSearchMatch {
            vector,
            query,
            guard_lhs_null,
        } => {
            let base = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::PgSearchMatch {
                vector: vector.clone(),
                query: query.clone(),
            }));
            if under_negation
                && *guard_lhs_null
                && scalar_expr_can_be_null(schema, joins, vector)
            {
                SqlExpr::And(
                    Box::new(base),
                    Box::new(SqlExpr::ScalarIsNotNull(vector.clone())),
                )
            } else {
                base
            }
        }
        CoverageExtFilter::PgBinaryOp {
            lhs,
            op,
            rhs,
            rhs_cast,
            guard_lhs_null,
            guard_rhs_null,
        } => {
            let mut expr = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::PgBinaryOp {
                lhs: lhs.clone(),
                op: *op,
                rhs: rhs.clone(),
                rhs_cast: rhs_cast.clone(),
            }));
            if under_negation {
                if *guard_lhs_null && scalar_expr_can_be_null(schema, joins, lhs) {
                    expr = SqlExpr::And(
                        Box::new(expr),
                        Box::new(SqlExpr::ScalarIsNotNull(lhs.clone())),
                    );
                }
                if *guard_rhs_null && scalar_expr_can_be_null(schema, joins, rhs) {
                    expr = SqlExpr::And(
                        Box::new(expr),
                        Box::new(SqlExpr::ScalarIsNotNull(rhs.clone())),
                    );
                }
            }
            expr
        }
        CoverageExtFilter::TupleCmp {
            lhs_cols,
            op,
            rhs_vals,
            guard_null,
        } => {
            let mut acc = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::TupleCmp {
                lhs_cols: lhs_cols.clone(),
                op: *op,
                rhs_vals: rhs_vals.clone(),
            }));
            if under_negation
                && *guard_null
                && let Some(first) = lhs_cols.first()
                && col_ref_effective_nullable(schema, joins, first)
            {
                acc = SqlExpr::And(Box::new(acc), Box::new(SqlExpr::IsNotNull(first.clone())));
            }
            acc
        }
        CoverageExtFilter::TupleIn {
            lhs_cols,
            rows,
            guard_null,
        } => {
            let valid_rows: Vec<Vec<SqlParam>> = rows
                .iter()
                .filter(|r| !r.iter().any(SqlParam::is_null))
                .cloned()
                .collect();
            if valid_rows.is_empty() {
                return SqlExpr::ConstFalse;
            }
            let mut acc = SqlExpr::CoverageExt(Box::new(CoverageExtSqlExpr::TupleIn {
                lhs_cols: lhs_cols.clone(),
                rows: valid_rows,
            }));
            if under_negation
                && *guard_null
                && let Some(first) = lhs_cols.first()
                && col_ref_effective_nullable(schema, joins, first)
            {
                acc = SqlExpr::And(Box::new(acc), Box::new(SqlExpr::IsNotNull(first.clone())));
            }
            acc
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
    tz: &TzSpec,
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
    match tz {
        TzSpec::None => {}
        TzSpec::Utc => {
            out.push_str(" AT TIME ZONE %s");
            params.push(SqlParam::Str("UTC".to_string()));
        }
        TzSpec::Dynamic { pg_tz, .. } => {
            out.push_str(" AT TIME ZONE %s");
            params.push(pg_tz.clone());
        }
    }
}

fn push_sqlite_tz_args(out: &mut String, params: &mut Vec<SqlParam>, tz: &TzSpec) {
    out.push_str(", %s, %s)");
    match tz {
        TzSpec::None | TzSpec::Utc => {
            params.push(SqlParam::Null);
            params.push(SqlParam::Null);
        }
        TzSpec::Dynamic {
            sqlite_tz,
            sqlite_conn_tz,
            ..
        } => {
            params.push(sqlite_tz.clone());
            params.push(sqlite_conn_tz.clone());
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn render_text_lookup_rhs_expr(
    out: &mut String,
    params: &mut Vec<SqlParam>,
    dialect: Dialect,
    schema: &TableSchema,
    base_qualifier: &str,
    joins: &[(JoinSpec, JoinKind)],
    outer_ctx: Option<OuterCtx<'_>>,
    subq_counter: &mut usize,
    rhs: &ScalarExpr,
    strip_hyphens_sqlite: bool,
    escape_like_chars: bool,
) {
    if escape_like_chars {
        out.push_str("REPLACE(REPLACE(REPLACE(");
    }
    let do_strip = dialect == Dialect::Sqlite && strip_hyphens_sqlite;
    if do_strip {
        out.push_str("REPLACE(");
    }
    if dialect == Dialect::Postgres {
        out.push('(');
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
        rhs,
    );
    if dialect == Dialect::Postgres {
        out.push_str(")::text");
    }
    if do_strip {
        out.push_str(", %s, %s)");
        params.push(SqlParam::Str("-".to_string()));
        params.push(SqlParam::Str(String::new()));
    }
    if escape_like_chars {
        out.push_str(", %s, %s), %s, %s), %s, %s)");
        params.push(SqlParam::Str("\\".to_string()));
        params.push(SqlParam::Str("\\\\".to_string()));
        params.push(SqlParam::Str("%".to_string()));
        params.push(SqlParam::Str("\\%".to_string()));
        params.push(SqlParam::Str("_".to_string()));
        params.push(SqlParam::Str("\\_".to_string()));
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
            tz,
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
                    push_sqlite_tz_args(out, params, tz);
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
                DateSourceKind::Duration => {
                    out.push_str("NULL");
                }
            },
            Dialect::Postgres => {
                let eff_tz = if *source_kind == DateSourceKind::DateTime {
                    tz
                } else {
                    &TzSpec::None
                };
                if matches!(
                    source_kind,
                    DateSourceKind::DateTime | DateSourceKind::Time | DateSourceKind::Duration
                ) && *part == DatePart::Second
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
                        eff_tz,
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
                        eff_tz,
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
                        eff_tz,
                    );
                    out.push(')');
                }
            }
        },
        CoverageExtExpr::TruncDate { expr: inner, tz } => match dialect {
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
                push_sqlite_tz_args(out, params, tz);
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
                    tz,
                );
                out.push_str(")::date");
            }
        },
        CoverageExtExpr::TruncTime { expr: inner, tz } => match dialect {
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
                push_sqlite_tz_args(out, params, tz);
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
                    tz,
                );
                out.push_str(")::time");
            }
        },
        CoverageExtExpr::DateTrunc {
            kind,
            source_kind,
            output_kind,
            expr: inner,
            tz,
        } => match dialect {
            Dialect::Sqlite => {
                out.push_str(match output_kind {
                    DateSourceKind::Date => "django_date_trunc(%s, ",
                    DateSourceKind::DateTime => "django_datetime_trunc(%s, ",
                    DateSourceKind::Time | DateSourceKind::Duration => "django_time_trunc(%s, ",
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
                let eff_tz = if *source_kind == DateSourceKind::DateTime {
                    tz
                } else {
                    &TzSpec::None
                };
                push_sqlite_tz_args(out, params, eff_tz);
            }
            Dialect::Postgres => {
                let eff_tz = if *source_kind == DateSourceKind::DateTime {
                    tz
                } else {
                    &TzSpec::None
                };
                match output_kind {
                    DateSourceKind::DateTime => match eff_tz {
                        TzSpec::Utc => {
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
                            out.push_str(", %s)");
                            params.push(SqlParam::Str("UTC".to_string()));
                        }
                        TzSpec::None | TzSpec::Dynamic { .. } => {
                            out.push_str("DATE_TRUNC(%s, ");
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
                                eff_tz,
                            );
                            out.push(')');
                        }
                    },
                    DateSourceKind::Date => {
                        out.push_str("DATE_TRUNC(%s, ");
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
                            eff_tz,
                        );
                        out.push(')');
                    }
                    DateSourceKind::Time | DateSourceKind::Duration => {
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
                            eff_tz,
                        );
                        out.push_str("))::time");
                    }
                }
            }
        },
        CoverageExtExpr::DurationArith { op, left, right } => match dialect {
            Dialect::Sqlite => {
                let op_ch = match op {
                    ArithOp::Add => "+",
                    ArithOp::Sub => "-",
                    ArithOp::Mul => "*",
                    ArithOp::Div => "/",
                    _ => "+",
                };
                out.push_str("(django_format_dtdelta('");
                out.push_str(op_ch);
                out.push_str("', ");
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
                    left,
                );
                out.push_str(match op {
                    ArithOp::Add => " + ",
                    ArithOp::Sub => " - ",
                    ArithOp::Mul => " * ",
                    ArithOp::Div => " / ",
                    _ => " + ",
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
        CoverageExtExpr::TemporalSub { kind, left, right } => match dialect {
            Dialect::Sqlite => {
                out.push_str(match kind {
                    DateSourceKind::Time | DateSourceKind::Duration => "django_time_diff(",
                    DateSourceKind::Date | DateSourceKind::DateTime => "django_timestamp_diff(",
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
                out.push(')');
            }
            Dialect::Postgres => match kind {
                DateSourceKind::Date => {
                    out.push_str("(interval '1 day' * (");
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
                    out.push_str(" - ");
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
                DateSourceKind::DateTime | DateSourceKind::Time | DateSourceKind::Duration => {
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
                    out.push_str(" - ");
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
        CoverageExtExpr::Uuid4 { pg_legacy } => match dialect {
            Dialect::Postgres if *pg_legacy => {
                out.push_str("GEN_RANDOM_UUID()");
            }
            Dialect::Sqlite | Dialect::Postgres => {
                out.push_str("UUIDV4()");
            }
        },
        CoverageExtExpr::Uuid7(shift) => {
            out.push_str("UUIDV7(");
            if let Some(s) = shift {
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    s,
                );
            }
            out.push(')');
        }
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
        CoverageExtExpr::ArrayLen(inner) => {
            out.push_str("CASE WHEN ");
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
            out.push_str(" IS NULL THEN NULL ELSE coalesce(array_length(");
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
            out.push_str(", 1), 0) END");
        }
        CoverageExtExpr::MathFunc {
            kind,
            args,
            pg_float_mask,
            ..
        } => {
            out.push_str(kind.as_sql_name());
            out.push('(');
            for (idx, arg) in args.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                if dialect == Dialect::Postgres && idx < 8 && (pg_float_mask & (1u8 << idx)) != 0 {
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
                        arg,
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
                        arg,
                    );
                }
            }
            out.push(')');
        }
        CoverageExtExpr::TextFunc { kind, args } => match dialect {
            Dialect::Sqlite => {
                out.push_str(kind.sqlite_sql_name());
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
            Dialect::Postgres => {
                if let Some(algo) = kind.pg_sha_algo() {
                    out.push_str("ENCODE(DIGEST(");
                    if let Some(arg) = args.first() {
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
                    out.push_str(", '");
                    out.push_str(algo);
                    out.push_str("'), 'hex')");
                } else {
                    let fn_name = match kind {
                        TextFuncKind::LPad => "LPAD",
                        TextFuncKind::RPad => "RPAD",
                        TextFuncKind::Ord => "ASCII",
                        TextFuncKind::MD5 => "MD5",
                        _ => unreachable!(),
                    };
                    out.push_str(fn_name);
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
            }
        },
        CoverageExtExpr::Collate {
            expr: inner,
            collation,
        } => {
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
            out.push_str(" COLLATE ");
            quote_identifier(out, collation);
        }
        CoverageExtExpr::GenericFunc { function, args } => {
            if let Some(raw_sql) = function.strip_prefix(RAW_SQL_FUNC_PREFIX) {
                out.push('(');
                out.push_str(raw_sql);
                out.push(')');
                for arg in args {
                    if let ScalarExpr::Lit(param) = arg {
                        params.push(param.clone());
                    }
                }
            } else if function == RANDOM_FUNC_NAME {
                match dialect {
                    Dialect::Sqlite => out.push_str("RAND()"),
                    Dialect::Postgres => out.push_str("RANDOM()"),
                }
            } else if let Some(agg_fn) = function.strip_prefix(EXT_AGG_FUNC_PREFIX) {
                out.push_str(agg_fn);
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
            } else if let Some(agg_fn) = function.strip_prefix(EXT_AGG_FILTERED_FUNC_PREFIX) {
                if let Some((last, agg_args)) = args.split_last() {
                    out.push_str(agg_fn);
                    out.push('(');
                    for (idx, arg) in agg_args.iter().enumerate() {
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
                    if let ScalarExpr::CoverageExt(ext) = last
                        && let CoverageExtExpr::BoolFilter(flt) = ext.as_ref()
                    {
                        let simplified = flt.as_ref().clone().simplify();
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
                }
            } else if function == JSON_ARRAY_FUNC_NAME {
                match dialect {
                    Dialect::Sqlite => {
                        out.push_str("JSON_ARRAY(");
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
                    Dialect::Postgres => {
                        out.push_str("JSONB_BUILD_ARRAY(");
                        for (idx, arg) in args.iter().enumerate() {
                            if idx > 0 {
                                out.push_str(", ");
                            }
                            match arg {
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
                                    arg,
                                ),
                            }
                        }
                        out.push(')');
                    }
                }
            } else if function == JSON_EXPR_EXTRACT_FUNC_NAME && !args.is_empty() {
                let target = &args[0];
                let path: Vec<String> = args[1..]
                    .iter()
                    .filter_map(|a| match a {
                        ScalarExpr::Lit(SqlParam::Str(s)) => Some(s.clone()),
                        _ => None,
                    })
                    .collect();
                if path.is_empty() {
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        target,
                    );
                } else {
                    match dialect {
                        Dialect::Sqlite => {
                            let jpath = format_sqlite_json_path(&path, false);
                            out.push_str("(CASE WHEN JSON_TYPE(");
                            render_scalar_expr_ctx(
                                out,
                                params,
                                dialect,
                                schema,
                                base_qualifier,
                                joins,
                                outer_ctx,
                                subq_counter,
                                target,
                            );
                            out.push_str(", %s) IN ('false','null','true') THEN JSON_TYPE(");
                            params.push(SqlParam::Str(jpath.clone()));
                            render_scalar_expr_ctx(
                                out,
                                params,
                                dialect,
                                schema,
                                base_qualifier,
                                joins,
                                outer_ctx,
                                subq_counter,
                                target,
                            );
                            out.push_str(", %s) ELSE JSON_EXTRACT(");
                            params.push(SqlParam::Str(jpath.clone()));
                            render_scalar_expr_ctx(
                                out,
                                params,
                                dialect,
                                schema,
                                base_qualifier,
                                joins,
                                outer_ctx,
                                subq_counter,
                                target,
                            );
                            out.push_str(", %s) END)");
                            params.push(SqlParam::Str(jpath));
                        }
                        Dialect::Postgres => {
                            if path.len() == 1 {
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
                                    target,
                                );
                                out.push_str(" -> %s)");
                                if let Ok(num) = path[0].parse::<i64>() {
                                    params.push(SqlParam::Int(num));
                                } else {
                                    params.push(SqlParam::Str(path[0].clone()));
                                }
                            } else {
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
                                    target,
                                );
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
                        }
                    }
                }
            } else {
                out.push_str(function);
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
        }
        CoverageExtExpr::PgSearchVector {
            items,
            config,
            weight,
        } => {
            if weight.is_some() {
                out.push_str("setweight(");
            }
            out.push_str("to_tsvector(");
            if let Some(cfg) = config {
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    cfg,
                );
                out.push_str("::regconfig, ");
            }
            for (idx, (item, cast_text)) in items.iter().enumerate() {
                if idx > 0 {
                    out.push_str(" || ' ' || ");
                }
                out.push_str("COALESCE(");
                if *cast_text {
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
                        item,
                    );
                    out.push_str(" AS text)");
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
                        item,
                    );
                }
                out.push_str(", '')");
            }
            out.push(')');
            if let Some(w) = weight {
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
                    w,
                );
                out.push(')');
            }
        }
        CoverageExtExpr::PgSearchVectorConcat { left, right } => {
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
            out.push_str(" || ");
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
        CoverageExtExpr::PgSearchQuery {
            value,
            config,
            kind,
            invert,
        } => {
            if *invert {
                out.push_str("!!(");
            }
            out.push_str(kind.as_pg_func());
            out.push('(');
            if let Some(cfg) = config {
                render_scalar_expr_ctx(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    cfg,
                );
                out.push_str("::regconfig, ");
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
                value,
            );
            out.push(')');
            if *invert {
                out.push(')');
            }
        }
        CoverageExtExpr::PgSearchQueryCombine { left, op, right } => {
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
            out.push(' ');
            out.push_str(op.as_pg_op());
            out.push(' ');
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
        CoverageExtExpr::PgSearchRank {
            vector,
            query,
            weights,
            normalization,
            cover_density,
        } => {
            out.push_str(if *cover_density {
                "ts_rank_cd("
            } else {
                "ts_rank("
            });
            if let Some(ws) = weights {
                out.push_str("ARRAY[");
                for (idx, w) in ws.iter().enumerate() {
                    if idx > 0 {
                        out.push_str(", ");
                    }
                    out.push_str("%s");
                    params.push(SqlParam::Float(*w));
                }
                out.push_str("]::float4[], ");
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
                vector,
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
                query,
            );
            if let Some(norm) = normalization {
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
                    norm,
                );
            }
            out.push(')');
        }
        CoverageExtExpr::PgTrigram { kind, left, right } => match kind {
            PgTrigramKind::Similarity
            | PgTrigramKind::WordSimilarity
            | PgTrigramKind::StrictWordSimilarity => {
                out.push_str(match kind {
                    PgTrigramKind::Similarity => "SIMILARITY(",
                    PgTrigramKind::WordSimilarity => "WORD_SIMILARITY(",
                    PgTrigramKind::StrictWordSimilarity => "STRICT_WORD_SIMILARITY(",
                    _ => unreachable!(),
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
                out.push(')');
            }
            PgTrigramKind::Distance
            | PgTrigramKind::WordDistance
            | PgTrigramKind::StrictWordDistance => {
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
                out.push_str(match kind {
                    PgTrigramKind::Distance => " <-> ",
                    PgTrigramKind::WordDistance => " <<-> ",
                    PgTrigramKind::StrictWordDistance => " <<<-> ",
                    _ => unreachable!(),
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
        CoverageExtExpr::PgHStoreKey { expr: inner, key } => {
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
            out.push_str(" -> %s)");
            params.push(SqlParam::Str(key.clone()));
        }
        CoverageExtExpr::PgRangeFunc { kind, expr: inner } => {
            out.push_str(kind.as_pg_func());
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
            out.push(')');
        }
        CoverageExtExpr::PgHStoreFunc { kind, expr: inner } => {
            out.push_str(kind.as_pg_func());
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
            out.push(')');
        }
        CoverageExtExpr::PgCastExpr {
            expr: inner,
            pg_type,
        } => {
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
            out.push_str(pg_type);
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
        CoverageExtSqlExpr::ExprRangeExpr { lhs, lo, hi } => {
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
            out.push_str(" BETWEEN ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                lo,
            );
            out.push_str(" AND ");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                hi,
            );
        }
        CoverageExtSqlExpr::ExprTextLookup {
            lhs,
            op,
            pattern,
            strip_hyphens_sqlite,
        } => {
            let eff_pat_owned: String;
            let eff_pat: &str = if dialect == Dialect::Sqlite && *strip_hyphens_sqlite {
                eff_pat_owned = pattern.replace('-', "");
                &eff_pat_owned
            } else {
                pattern.as_str()
            };
            match op {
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
                        params.push(SqlParam::Str(escape_like(eff_pat)));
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
                        TextLookupKind::Contains => (format!("%{}%", escape_like(eff_pat)), true),
                        TextLookupKind::IContains => (format!("%{}%", escape_like(eff_pat)), false),
                        TextLookupKind::StartsWith => (format!("{}%", escape_like(eff_pat)), true),
                        TextLookupKind::IStartsWith => {
                            (format!("{}%", escape_like(eff_pat)), false)
                        }
                        TextLookupKind::EndsWith => (format!("%{}", escape_like(eff_pat)), true),
                        TextLookupKind::IEndsWith => (format!("%{}", escape_like(eff_pat)), false),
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
            }
        }
        CoverageExtSqlExpr::ExprTextLookupExpr {
            lhs,
            op,
            rhs,
            strip_hyphens_sqlite,
        } => match op {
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
                    out.push_str(" LIKE ");
                    let rhs_start = params.len();
                    render_text_lookup_rhs_expr(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                        *strip_hyphens_sqlite,
                        false,
                    );
                    if let Some(first) = params.get_mut(rhs_start) {
                        if let SqlParam::Str(pattern) = first {
                            *pattern = escape_like(pattern);
                        } else {
                            let value = std::mem::replace(first, SqlParam::Null);
                            *first = SqlParam::SqliteIExact(Box::new(value));
                        }
                    }
                    out.push_str(" ESCAPE '\\'");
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
                    out.push_str(")::text) = UPPER((");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                    out.push_str("))");
                }
            },
            TextLookupKind::Contains
            | TextLookupKind::IContains
            | TextLookupKind::StartsWith
            | TextLookupKind::IStartsWith
            | TextLookupKind::EndsWith
            | TextLookupKind::IEndsWith => {
                let (has_prefix, has_suffix, case_insensitive) = match op {
                    TextLookupKind::Contains => (true, true, false),
                    TextLookupKind::IContains => (true, true, true),
                    TextLookupKind::StartsWith => (false, true, false),
                    TextLookupKind::IStartsWith => (false, true, true),
                    TextLookupKind::EndsWith => (true, false, false),
                    TextLookupKind::IEndsWith => (true, false, true),
                    _ => unreachable!(),
                };
                match dialect {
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
                        out.push_str(" LIKE ");
                    }
                    Dialect::Postgres => {
                        if case_insensitive {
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
                            out.push_str(")::text) LIKE ");
                        } else {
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
                            out.push_str(")::text LIKE ");
                        }
                    }
                }
                if has_prefix {
                    out.push_str("%s || ");
                    params.push(SqlParam::Str("%".to_string()));
                }
                if case_insensitive {
                    out.push_str("UPPER(");
                }
                render_text_lookup_rhs_expr(
                    out,
                    params,
                    dialect,
                    schema,
                    base_qualifier,
                    joins,
                    outer_ctx,
                    subq_counter,
                    rhs,
                    *strip_hyphens_sqlite,
                    true,
                );
                if case_insensitive {
                    out.push(')');
                }
                if has_suffix {
                    out.push_str(" || %s");
                    params.push(SqlParam::Str("%".to_string()));
                }
                if dialect == Dialect::Sqlite {
                    out.push_str(" ESCAPE '\\'");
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
                    out.push_str(" REGEXP ");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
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
                        lhs,
                    );
                    out.push_str(")::text ~ (");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                    out.push_str(")::text");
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
                    out.push_str(" REGEXP %s || ");
                    params.push(SqlParam::Str("(?i)".to_string()));
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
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
                        lhs,
                    );
                    out.push_str(")::text ~* (");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                    out.push_str(")::text");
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
                JsonLookupOp::TextValues {
                    values,
                    sqlite_json5,
                } => {
                    let jpath = format_sqlite_json_path(path, false);
                    push_sqlite_json_extract_lhs(out, params, base_qualifier, joins, col_ref, &jpath);
                    out.push_str(" IN (SELECT CASE WHEN value IN ('false','null','true') OR ");
                    out.push_str(if *sqlite_json5 {
                        "JSON_ERROR_POSITION(value) != 0"
                    } else {
                        "NOT JSON_VALID(value)"
                    });
                    out.push_str(
                        " THEN value ELSE JSON_EXTRACT(value, '$') END FROM JSON_EACH(%s))",
                    );
                    let mut array = String::from("[");
                    for (i, value) in values.iter().enumerate() {
                        if i > 0 {
                            array.push(',');
                        }
                        push_json_quoted_str(&mut array, value);
                    }
                    array.push(']');
                    params.push(SqlParam::Str(array));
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
                JsonLookupOp::Contains { pg_param } => {
                    out.push_str("JSON_CONTAINS(");
                    if path.is_empty() {
                        push_col_ref(out, base_qualifier, joins, col_ref);
                    } else {
                        let jpath = format_sqlite_json_path(path, false);
                        push_sqlite_json_extract_lhs(
                            out,
                            params,
                            base_qualifier,
                            joins,
                            col_ref,
                            &jpath,
                        );
                    }
                    out.push_str(", %s)");
                    params.push(pg_param.clone());
                }
                JsonLookupOp::ContainedBy { pg_param } => {
                    out.push_str("JSON_CONTAINS(%s, ");
                    params.push(pg_param.clone());
                    if path.is_empty() {
                        push_col_ref(out, base_qualifier, joins, col_ref);
                    } else {
                        let jpath = format_sqlite_json_path(path, false);
                        push_sqlite_json_extract_lhs(
                            out,
                            params,
                            base_qualifier,
                            joins,
                            col_ref,
                            &jpath,
                        );
                    }
                    out.push(')');
                }
                JsonLookupOp::ContainsExpr { rhs } => {
                    out.push_str("JSON_CONTAINS(");
                    if path.is_empty() {
                        push_col_ref(out, base_qualifier, joins, col_ref);
                    } else {
                        let jpath = format_sqlite_json_path(path, false);
                        push_sqlite_json_extract_lhs(
                            out,
                            params,
                            base_qualifier,
                            joins,
                            col_ref,
                            &jpath,
                        );
                    }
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
                        rhs,
                    );
                    out.push(')');
                }
                JsonLookupOp::ContainedByExpr { rhs } => {
                    out.push_str("JSON_CONTAINS(");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                    out.push_str(", ");
                    if path.is_empty() {
                        push_col_ref(out, base_qualifier, joins, col_ref);
                    } else {
                        let jpath = format_sqlite_json_path(path, false);
                        push_sqlite_json_extract_lhs(
                            out,
                            params,
                            base_qualifier,
                            joins,
                            col_ref,
                            &jpath,
                        );
                    }
                    out.push(')');
                }
                JsonLookupOp::TextLookup {
                    op: text_op,
                    pattern,
                } => {
                    let jpath = format_sqlite_json_path(path, false);
                    push_sqlite_json_extract_lhs(
                        out,
                        params,
                        base_qualifier,
                        joins,
                        col_ref,
                        &jpath,
                    );
                    match text_op {
                        TextLookupKind::IExact => {
                            out.push_str(" LIKE %s ESCAPE '\\'");
                            params.push(SqlParam::Str(escape_like(pattern)));
                        }
                        TextLookupKind::Contains | TextLookupKind::IContains => {
                            out.push_str(" LIKE %s ESCAPE '\\'");
                            params.push(SqlParam::Str(format!("%{}%", escape_like(pattern))));
                        }
                        TextLookupKind::StartsWith | TextLookupKind::IStartsWith => {
                            out.push_str(" LIKE %s ESCAPE '\\'");
                            params.push(SqlParam::Str(format!("{}%", escape_like(pattern))));
                        }
                        TextLookupKind::EndsWith | TextLookupKind::IEndsWith => {
                            out.push_str(" LIKE %s ESCAPE '\\'");
                            params.push(SqlParam::Str(format!("%{}", escape_like(pattern))));
                        }
                        TextLookupKind::Regex => {
                            out.push_str(" REGEXP %s");
                            params.push(SqlParam::Str(pattern.clone()));
                        }
                        TextLookupKind::IRegex => {
                            out.push_str(" REGEXP '(?i)' || %s");
                            params.push(SqlParam::Str(pattern.clone()));
                        }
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
                JsonLookupOp::TextValues { values, .. } => {
                    render_json_extract_expr(
                        out,
                        params,
                        dialect,
                        base_qualifier,
                        joins,
                        col_ref,
                        path,
                        true,
                    );
                    if values.len() == 1 {
                        out.push_str(" = %s");
                    } else {
                        out.push_str(" IN (");
                        for idx in 0..values.len() {
                            if idx > 0 {
                                out.push_str(", ");
                            }
                            out.push_str("%s");
                        }
                        out.push(')');
                    }
                    params.extend(values.iter().cloned().map(SqlParam::Str));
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
                JsonLookupOp::Contains { pg_param } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    if matches!(pg_param, SqlParam::Str(_)) {
                        out.push_str(" @> %s::jsonb");
                    } else {
                        out.push_str(" @> %s");
                    }
                    params.push(pg_param.clone());
                }
                JsonLookupOp::ContainedBy { pg_param } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    if matches!(pg_param, SqlParam::Str(_)) {
                        out.push_str(" <@ %s::jsonb");
                    } else {
                        out.push_str(" <@ %s");
                    }
                    params.push(pg_param.clone());
                }
                JsonLookupOp::ContainsExpr { rhs } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" @> ");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                }
                JsonLookupOp::ContainedByExpr { rhs } => {
                    push_pg_json_path_lhs(out, params, base_qualifier, joins, col_ref, path);
                    out.push_str(" <@ ");
                    render_scalar_expr_ctx(
                        out,
                        params,
                        dialect,
                        schema,
                        base_qualifier,
                        joins,
                        outer_ctx,
                        subq_counter,
                        rhs,
                    );
                }
                JsonLookupOp::TextLookup {
                    op: text_op,
                    pattern,
                } => match text_op {
                    TextLookupKind::IExact => {
                        out.push_str("UPPER((");
                        render_json_extract_expr(
                            out,
                            params,
                            dialect,
                            base_qualifier,
                            joins,
                            col_ref,
                            path,
                            true,
                        );
                        out.push_str(")::text) = UPPER(%s)");
                        params.push(SqlParam::Str(pattern.clone()));
                    }
                    TextLookupKind::Contains
                    | TextLookupKind::StartsWith
                    | TextLookupKind::EndsWith => {
                        let like_pat = match text_op {
                            TextLookupKind::Contains => format!("%{}%", escape_like(pattern)),
                            TextLookupKind::StartsWith => format!("{}%", escape_like(pattern)),
                            TextLookupKind::EndsWith => format!("%{}", escape_like(pattern)),
                            _ => unreachable!(),
                        };
                        out.push('(');
                        render_json_extract_expr(
                            out,
                            params,
                            dialect,
                            base_qualifier,
                            joins,
                            col_ref,
                            path,
                            true,
                        );
                        out.push_str(")::text LIKE %s");
                        params.push(SqlParam::Str(like_pat));
                    }
                    TextLookupKind::IContains
                    | TextLookupKind::IStartsWith
                    | TextLookupKind::IEndsWith => {
                        let like_pat = match text_op {
                            TextLookupKind::IContains => format!("%{}%", escape_like(pattern)),
                            TextLookupKind::IStartsWith => format!("{}%", escape_like(pattern)),
                            TextLookupKind::IEndsWith => format!("%{}", escape_like(pattern)),
                            _ => unreachable!(),
                        };
                        out.push_str("UPPER((");
                        render_json_extract_expr(
                            out,
                            params,
                            dialect,
                            base_qualifier,
                            joins,
                            col_ref,
                            path,
                            true,
                        );
                        out.push_str(")::text) LIKE UPPER(%s)");
                        params.push(SqlParam::Str(like_pat));
                    }
                    TextLookupKind::Regex => {
                        out.push('(');
                        render_json_extract_expr(
                            out,
                            params,
                            dialect,
                            base_qualifier,
                            joins,
                            col_ref,
                            path,
                            true,
                        );
                        out.push_str(")::text ~ %s");
                        params.push(SqlParam::Str(pattern.clone()));
                    }
                    TextLookupKind::IRegex => {
                        out.push('(');
                        render_json_extract_expr(
                            out,
                            params,
                            dialect,
                            base_qualifier,
                            joins,
                            col_ref,
                            path,
                            true,
                        );
                        out.push_str(")::text ~* %s");
                        params.push(SqlParam::Str(pattern.clone()));
                    }
                },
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
        CoverageExtSqlExpr::PgArrayLookup {
            col_ref,
            op,
            elems,
            pg_array_type,
        } => {
            push_col_ref(out, base_qualifier, joins, col_ref);
            out.push(' ');
            out.push_str(op.as_pg_op());
            out.push(' ');
            if elems.is_empty() {
                out.push_str("'{}'::");
                out.push_str(pg_array_type);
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
                out.push_str("]::");
                out.push_str(pg_array_type);
            }
        }
        CoverageExtSqlExpr::PgArrayExprLookup {
            lhs,
            op,
            elems,
            pg_array_type,
        } => {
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
            out.push(' ');
            out.push_str(op.as_pg_op());
            out.push(' ');
            if elems.is_empty() {
                out.push_str("'{}'::");
                out.push_str(pg_array_type);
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
                out.push_str("]::");
                out.push_str(pg_array_type);
            }
        }
        CoverageExtSqlExpr::PgSearchMatch { vector, query } => {
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                vector,
            );
            out.push_str(" @@ (");
            render_scalar_expr_ctx(
                out,
                params,
                dialect,
                schema,
                base_qualifier,
                joins,
                outer_ctx,
                subq_counter,
                query,
            );
            out.push(')');
        }
        CoverageExtSqlExpr::PgBinaryOp {
            lhs,
            op,
            rhs,
            rhs_cast,
        } => {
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
            out.push(' ');
            out.push_str(op.as_pg_op());
            out.push(' ');
            if let Some(cast_ty) = rhs_cast {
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
                    rhs,
                );
                out.push_str(")::");
                out.push_str(cast_ty);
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
                    rhs,
                );
            }
        }
        CoverageExtSqlExpr::TupleCmp {
            lhs_cols,
            op,
            rhs_vals,
        } => {
            out.push('(');
            for (idx, c) in lhs_cols.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                push_col_ref(out, base_qualifier, joins, c);
            }
            out.push_str(") ");
            out.push_str(op.as_sql_op());
            out.push_str(" (");
            for (idx, v) in rhs_vals.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                if v.is_null() {
                    out.push_str("NULL");
                } else {
                    out.push_str("%s");
                    params.push(v.clone());
                }
            }
            out.push(')');
        }
        CoverageExtSqlExpr::TupleIn { lhs_cols, rows } => {
            out.push('(');
            for (idx, c) in lhs_cols.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                push_col_ref(out, base_qualifier, joins, c);
            }
            out.push_str(") IN (");
            for (r_idx, row) in rows.iter().enumerate() {
                if r_idx > 0 {
                    out.push_str(", ");
                }
                out.push('(');
                for (c_idx, v) in row.iter().enumerate() {
                    if c_idx > 0 {
                        out.push_str(", ");
                    }
                    out.push_str("%s");
                    params.push(v.clone());
                }
                out.push(')');
            }
            out.push(')');
        }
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
        | CoverageExtExpr::PgTypeCast { expr: inner, .. }
        | CoverageExtExpr::ArrayLen(inner)
        | CoverageExtExpr::Collate { expr: inner, .. } => on_scalar(inner),
        CoverageExtExpr::Now | CoverageExtExpr::Uuid4 { .. } => {}
        CoverageExtExpr::Uuid7(shift) => {
            if let Some(s) = shift {
                on_scalar(s);
            }
        }
        CoverageExtExpr::Repeat { expr, number } => {
            on_scalar(expr);
            on_scalar(number);
        }
        CoverageExtExpr::StrIndex { expr, substr } => {
            on_scalar(expr);
            on_scalar(substr);
        }
        CoverageExtExpr::Mod { left, right, .. }
        | CoverageExtExpr::Power { left, right }
        | CoverageExtExpr::DurationArith { left, right, .. }
        | CoverageExtExpr::TemporalSub { left, right, .. } => {
            on_scalar(left);
            on_scalar(right);
        }
        CoverageExtExpr::BoolFilter(node) => on_filter(node),
        CoverageExtExpr::MathFunc { args, .. }
        | CoverageExtExpr::TextFunc { args, .. }
        | CoverageExtExpr::GenericFunc { args, .. } => {
            for arg in args {
                on_scalar(arg);
            }
        }
        CoverageExtExpr::PgSearchVector {
            items,
            config,
            weight,
        } => {
            for (e, _) in items {
                on_scalar(e);
            }
            if let Some(c) = config {
                on_scalar(c);
            }
            if let Some(w) = weight {
                on_scalar(w);
            }
        }
        CoverageExtExpr::PgSearchVectorConcat { left, right }
        | CoverageExtExpr::PgSearchQueryCombine { left, right, .. }
        | CoverageExtExpr::PgTrigram { left, right, .. } => {
            on_scalar(left);
            on_scalar(right);
        }
        CoverageExtExpr::PgSearchQuery { value, config, .. } => {
            on_scalar(value);
            if let Some(c) = config {
                on_scalar(c);
            }
        }
        CoverageExtExpr::PgSearchRank {
            vector,
            query,
            normalization,
            ..
        } => {
            on_scalar(vector);
            on_scalar(query);
            if let Some(n) = normalization {
                on_scalar(n);
            }
        }
        CoverageExtExpr::PgHStoreKey { expr, .. }
        | CoverageExtExpr::PgRangeFunc { expr, .. }
        | CoverageExtExpr::PgHStoreFunc { expr, .. }
        | CoverageExtExpr::PgCastExpr { expr, .. } => on_scalar(expr),
    }
}

pub fn visit_coverage_ext_expr_params_mut(
    expr: &mut CoverageExtExpr,
    on_param: &mut impl FnMut(&mut SqlParam),
) {
    match expr {
        CoverageExtExpr::DateExtract { tz, .. }
        | CoverageExtExpr::TruncDate { tz, .. }
        | CoverageExtExpr::TruncTime { tz, .. }
        | CoverageExtExpr::DateTrunc { tz, .. } => {
            if let TzSpec::Dynamic {
                sqlite_tz,
                sqlite_conn_tz,
                pg_tz,
            } = tz
            {
                on_param(sqlite_tz);
                on_param(sqlite_conn_tz);
                on_param(pg_tz);
            }
        }
        _ => {}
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
        CoverageExtFilter::ExprRangeExpr { lhs, lo, hi, .. } => {
            on_scalar(lhs);
            on_scalar(lo);
            on_scalar(hi);
        }
        CoverageExtFilter::ExprTextLookup { lhs, .. } => {
            on_scalar(lhs);
        }
        CoverageExtFilter::ExprTextLookupExpr { lhs, rhs, .. } => {
            on_scalar(lhs);
            on_scalar(rhs);
        }
        CoverageExtFilter::JsonLookup { op, .. } => match op {
            JsonLookupOp::Exact { pg_param, .. }
            | JsonLookupOp::Contains { pg_param }
            | JsonLookupOp::ContainedBy { pg_param } => on_param(pg_param),
            JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } => {
                on_scalar(rhs);
            }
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
            | JsonLookupOp::TextValues { .. }
            | JsonLookupOp::HasKey { .. }
            | JsonLookupOp::HasKeys { .. }
            | JsonLookupOp::HasAnyKeys { .. }
            | JsonLookupOp::TextLookup { .. } => {}
        },
        CoverageExtFilter::DecimalAggCmp { agg, rhs, .. } => {
            on_agg(agg);
            if let Some(p) = rhs {
                on_param(p);
            }
        }
        CoverageExtFilter::PgArrayLookup { elems, .. } => {
            for el in elems {
                on_param(el);
            }
        }
        CoverageExtFilter::PgArrayExprLookup { lhs, elems, .. } => {
            on_scalar(lhs);
            for el in elems {
                on_param(el);
            }
        }
        CoverageExtFilter::PgSearchMatch { vector, query, .. } => {
            on_scalar(vector);
            on_scalar(query);
        }
        CoverageExtFilter::PgBinaryOp { lhs, rhs, .. } => {
            on_scalar(lhs);
            on_scalar(rhs);
        }
        CoverageExtFilter::TupleCmp { rhs_vals, .. } => {
            for v in rhs_vals {
                on_param(v);
            }
        }
        CoverageExtFilter::TupleIn { rows, .. } => {
            for row in rows {
                for v in row {
                    on_param(v);
                }
            }
        }
    }
}

pub fn find_sqlite_compile_error_in_scalar(expr: &ScalarExpr) -> Option<SqliteCompileError> {
    match expr {
        ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtExpr::MathFunc {
                kind: MathFuncKind::Round,
                args,
                sqlite_neg_round: true,
                ..
            } => {
                let _ = args;
                Some(SqliteCompileError::NegativeRoundPrecision)
            }
            CoverageExtExpr::DateExtract {
                source_kind: DateSourceKind::Duration,
                ..
            } => Some(SqliteCompileError::ExtractDurationUnsupported),
            CoverageExtExpr::DateExtract { expr, .. }
            | CoverageExtExpr::TruncDate { expr, .. }
            | CoverageExtExpr::TruncTime { expr, .. }
            | CoverageExtExpr::DateTrunc { expr, .. }
            | CoverageExtExpr::Reverse(expr)
            | CoverageExtExpr::Chr(expr)
            | CoverageExtExpr::PgTypeCast { expr, .. }
            | CoverageExtExpr::ArrayLen(expr)
            | CoverageExtExpr::Collate { expr, .. } => find_sqlite_compile_error_in_scalar(expr),
            CoverageExtExpr::Now | CoverageExtExpr::Uuid4 { .. } => None,
            CoverageExtExpr::Uuid7(shift) => shift
                .as_deref()
                .and_then(find_sqlite_compile_error_in_scalar),
            CoverageExtExpr::Repeat { expr, number } => {
                find_sqlite_compile_error_in_scalar(expr)
                    .or_else(|| find_sqlite_compile_error_in_scalar(number))
            }
            CoverageExtExpr::StrIndex { expr, substr } => {
                find_sqlite_compile_error_in_scalar(expr)
                    .or_else(|| find_sqlite_compile_error_in_scalar(substr))
            }
            CoverageExtExpr::Mod { left, right, .. }
            | CoverageExtExpr::Power { left, right }
            | CoverageExtExpr::DurationArith { left, right, .. }
            | CoverageExtExpr::TemporalSub { left, right, .. } => {
                find_sqlite_compile_error_in_scalar(left)
                    .or_else(|| find_sqlite_compile_error_in_scalar(right))
            }
            CoverageExtExpr::BoolFilter(node) => find_sqlite_compile_error_in_filter(node),
            CoverageExtExpr::MathFunc { args, .. }
            | CoverageExtExpr::TextFunc { args, .. }
            | CoverageExtExpr::GenericFunc { args, .. } => args
                .iter()
                .find_map(find_sqlite_compile_error_in_scalar),
            CoverageExtExpr::PgSearchVector {
                items,
                config,
                weight,
            } => items
                .iter()
                .find_map(|(e, _)| find_sqlite_compile_error_in_scalar(e))
                .or_else(|| config.as_deref().and_then(find_sqlite_compile_error_in_scalar))
                .or_else(|| weight.as_deref().and_then(find_sqlite_compile_error_in_scalar)),
            CoverageExtExpr::PgSearchVectorConcat { left, right }
            | CoverageExtExpr::PgSearchQueryCombine { left, right, .. }
            | CoverageExtExpr::PgTrigram { left, right, .. } => {
                find_sqlite_compile_error_in_scalar(left)
                    .or_else(|| find_sqlite_compile_error_in_scalar(right))
            }
            CoverageExtExpr::PgSearchQuery { value, config, .. } => {
                find_sqlite_compile_error_in_scalar(value)
                    .or_else(|| config.as_deref().and_then(find_sqlite_compile_error_in_scalar))
            }
            CoverageExtExpr::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => find_sqlite_compile_error_in_scalar(vector)
                .or_else(|| find_sqlite_compile_error_in_scalar(query))
                .or_else(|| {
                    normalization
                        .as_deref()
                        .and_then(find_sqlite_compile_error_in_scalar)
                }),
            CoverageExtExpr::PgHStoreKey { expr, .. }
            | CoverageExtExpr::PgRangeFunc { expr, .. }
            | CoverageExtExpr::PgHStoreFunc { expr, .. }
            | CoverageExtExpr::PgCastExpr { expr, .. } => {
                find_sqlite_compile_error_in_scalar(expr)
            }
        },
        ScalarExpr::BinOp { left, right, .. } => find_sqlite_compile_error_in_scalar(left)
            .or_else(|| find_sqlite_compile_error_in_scalar(right)),
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => args
            .iter()
            .find_map(find_sqlite_compile_error_in_scalar),
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg)
        | ScalarExpr::Unaliased(arg)
        | ScalarExpr::OuterExpr { expr: arg, .. } => find_sqlite_compile_error_in_scalar(arg),
        ScalarExpr::NullIf { a, b } => find_sqlite_compile_error_in_scalar(a)
            .or_else(|| find_sqlite_compile_error_in_scalar(b)),
        ScalarExpr::Case { branches, default } => branches
            .iter()
            .find_map(|(cond, res)| {
                find_sqlite_compile_error_in_filter(cond)
                    .or_else(|| find_sqlite_compile_error_in_scalar(res))
            })
            .or_else(|| find_sqlite_compile_error_in_scalar(default)),
        ScalarExpr::Subquery(subq) | ScalarExpr::Exists(subq) => {
            find_sqlite_compile_error_in_subquery(subq)
        }
        ScalarExpr::Agg(agg) => find_sqlite_compile_error_in_agg(agg),
        ScalarExpr::ExtFunc(func) => match func.as_ref() {
            crate::windows::ExtFuncExpr::Abs(e)
            | crate::windows::ExtFuncExpr::Trim(e)
            | crate::windows::ExtFuncExpr::LTrim(e)
            | crate::windows::ExtFuncExpr::RTrim(e) => find_sqlite_compile_error_in_scalar(e),
            crate::windows::ExtFuncExpr::Left { expr, length }
            | crate::windows::ExtFuncExpr::Right { expr, length } => {
                find_sqlite_compile_error_in_scalar(expr)
                    .or_else(|| find_sqlite_compile_error_in_scalar(length))
            }
            crate::windows::ExtFuncExpr::Substr { expr, pos, length } => {
                find_sqlite_compile_error_in_scalar(expr)
                    .or_else(|| find_sqlite_compile_error_in_scalar(pos))
                    .or_else(|| {
                        length
                            .as_deref()
                            .and_then(find_sqlite_compile_error_in_scalar)
                    })
            }
            crate::windows::ExtFuncExpr::Replace {
                expr,
                text,
                replacement,
            } => find_sqlite_compile_error_in_scalar(expr)
                .or_else(|| find_sqlite_compile_error_in_scalar(text))
                .or_else(|| find_sqlite_compile_error_in_scalar(replacement)),
            crate::windows::ExtFuncExpr::Greatest(args)
            | crate::windows::ExtFuncExpr::Least(args) => args
                .iter()
                .find_map(find_sqlite_compile_error_in_scalar),
            crate::windows::ExtFuncExpr::Cast { expr, .. } => {
                find_sqlite_compile_error_in_scalar(expr)
            }
        },
        ScalarExpr::JsonObject(pairs) => pairs
            .iter()
            .find_map(|(_, v)| find_sqlite_compile_error_in_scalar(v)),
        ScalarExpr::Window(window) => {
            use crate::windows::WindowFunc;
            let error = match &window.func {
                WindowFunc::Agg(agg) => find_sqlite_compile_error_in_agg(agg),
                WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
                    find_sqlite_compile_error_in_scalar(expr).or_else(|| {
                        default
                            .as_deref()
                            .and_then(find_sqlite_compile_error_in_scalar)
                    })
                }
                WindowFunc::FirstValue(expr) | WindowFunc::LastValue(expr) => {
                    find_sqlite_compile_error_in_scalar(expr)
                }
                WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => None,
            };
            error
                .or_else(|| {
                    window
                        .partition_by
                        .iter()
                        .find_map(find_sqlite_compile_error_in_scalar)
                })
                .or_else(|| {
                    window
                        .order_by
                        .iter()
                        .find_map(|term| find_sqlite_compile_error_in_scalar(&term.expr))
                })
        }
        ScalarExpr::Col(_)
        | ScalarExpr::OuterCol { .. }
        | ScalarExpr::Lit(_)
        | ScalarExpr::JsonExtract { .. } => None,
    }
}

pub fn find_sqlite_compile_error_in_agg(agg: &AggSpec) -> Option<SqliteCompileError> {
    let func_err = match &agg.func {
        AggFunc::CountStar => None,
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => find_sqlite_compile_error_in_scalar(expr),
        AggFunc::BoolAnd(expr)
        | AggFunc::BoolOr(expr)
        | AggFunc::BitAnd(expr)
        | AggFunc::BitOr(expr)
        | AggFunc::BitXor(expr) => find_sqlite_compile_error_in_scalar(expr),
        AggFunc::StringAgg {
            expr,
            delimiter,
            order_by,
            ..
        } => find_sqlite_compile_error_in_scalar(expr)
            .or_else(|| find_sqlite_compile_error_in_scalar(delimiter))
            .or_else(|| {
                order_by.iter().find_map(|t| match &t.target {
                    OrderTarget::Expr(e) => find_sqlite_compile_error_in_scalar(e),
                    OrderTarget::Agg(a) => find_sqlite_compile_error_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => None,
                })
            }),
        AggFunc::ArrayAgg { expr, order_by, .. } | AggFunc::JSONBAgg { expr, order_by, .. } => {
            find_sqlite_compile_error_in_scalar(expr).or_else(|| {
                order_by.iter().find_map(|t| match &t.target {
                    OrderTarget::Expr(e) => find_sqlite_compile_error_in_scalar(e),
                    OrderTarget::Agg(a) => find_sqlite_compile_error_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => None,
                })
            })
        }
    };
    func_err.or_else(|| {
        agg.filter
            .as_deref()
            .and_then(find_sqlite_compile_error_in_filter)
    })
}

pub fn find_sqlite_compile_error_in_filter(node: &FilterNode) -> Option<SqliteCompileError> {
    match node {
        FilterNode::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtFilter::JsonLookup { op, .. } => match op {
                JsonLookupOp::Contains { .. } | JsonLookupOp::ContainsExpr { .. } => {
                    Some(SqliteCompileError::JsonContainsUnsupported)
                }
                JsonLookupOp::ContainedBy { .. } | JsonLookupOp::ContainedByExpr { .. } => {
                    Some(SqliteCompileError::JsonContainedByUnsupported)
                }
                _ => None,
            },
            CoverageExtFilter::ExprInList { lhs, .. }
            | CoverageExtFilter::ExprRange { lhs, .. }
            | CoverageExtFilter::ExprTextLookup { lhs, .. } => {
                find_sqlite_compile_error_in_scalar(lhs)
            }
            CoverageExtFilter::ExprRangeExpr { lhs, lo, hi, .. } => {
                find_sqlite_compile_error_in_scalar(lhs)
                    .or_else(|| find_sqlite_compile_error_in_scalar(lo))
                    .or_else(|| find_sqlite_compile_error_in_scalar(hi))
            }
            CoverageExtFilter::ExprTextLookupExpr { lhs, rhs, .. } => {
                find_sqlite_compile_error_in_scalar(lhs)
                    .or_else(|| find_sqlite_compile_error_in_scalar(rhs))
            }
            CoverageExtFilter::DecimalAggCmp { agg, .. } => find_sqlite_compile_error_in_agg(agg),
            CoverageExtFilter::PgArrayLookup { .. }
            | CoverageExtFilter::TupleCmp { .. }
            | CoverageExtFilter::TupleIn { .. } => None,
            CoverageExtFilter::PgArrayExprLookup { lhs, .. } => {
                find_sqlite_compile_error_in_scalar(lhs)
            }
            CoverageExtFilter::PgSearchMatch { vector, query, .. } => {
                find_sqlite_compile_error_in_scalar(vector)
                    .or_else(|| find_sqlite_compile_error_in_scalar(query))
            }
            CoverageExtFilter::PgBinaryOp { lhs, rhs, .. } => {
                find_sqlite_compile_error_in_scalar(lhs)
                    .or_else(|| find_sqlite_compile_error_in_scalar(rhs))
            }
        },
        FilterNode::ExprCmp { lhs, rhs, .. } => find_sqlite_compile_error_in_scalar(lhs)
            .or_else(|| rhs.as_ref().and_then(find_sqlite_compile_error_in_scalar)),
        FilterNode::AggCmp { agg, .. } => find_sqlite_compile_error_in_agg(agg),
        FilterNode::Exists(subq) | FilterNode::InSubquery { subq, .. } => {
            find_sqlite_compile_error_in_subquery(subq)
        }
        FilterNode::CombinatorSubquery { subplan, .. } => {
            if let Err(err) =
                crate::combinators::validate_combinator_dialect(subplan, Dialect::Sqlite)
            {
                return Some(match err {
                    crate::combinators::CombinatorCompileError::LimitInCompoundSubquery => {
                        SqliteCompileError::LimitInCompoundSubquery
                    }
                    crate::combinators::CombinatorCompileError::OrderByInCompoundSubquery => {
                        SqliteCompileError::OrderByInCompoundSubquery
                    }
                });
            }
            let mut found = None;
            subplan.visit_subqueries(&mut |subq| {
                if found.is_none() {
                    found = find_sqlite_compile_error_in_subquery(subq);
                }
            });
            found
        }
        FilterNode::ExprInSubquery { lhs, subq, .. } => find_sqlite_compile_error_in_scalar(lhs)
            .or_else(|| find_sqlite_compile_error_in_subquery(subq)),
        FilterNode::Xor(nodes) => nodes.iter().find_map(find_sqlite_compile_error_in_filter),
        FilterNode::And(l, r) | FilterNode::Or(l, r) => {
            find_sqlite_compile_error_in_filter(l).or_else(|| {
                let error = find_sqlite_compile_error_in_filter(r)?;
                match (node, l.as_ref().clone().simplify()) {
                    (FilterNode::And(..), FilterNode::AlwaysFalse)
                    | (FilterNode::Or(..), FilterNode::AlwaysTrue) => None,
                    _ => Some(error),
                }
            })
        }
        FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
            find_sqlite_compile_error_in_filter(inner)
        }
        FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => None,
    }
}

pub fn find_sqlite_compile_error_in_select_items(
    items: &[SelectItem],
) -> Option<SqliteCompileError> {
    items.iter().find_map(|item| match item {
        SelectItem::Col(_) => None,
        SelectItem::Expr { expr, .. } => find_sqlite_compile_error_in_scalar(expr),
        SelectItem::Agg(agg) => find_sqlite_compile_error_in_agg(agg),
    })
}

pub fn find_sqlite_compile_error_in_subquery(subq: &SubqueryPlan) -> Option<SqliteCompileError> {
    find_sqlite_compile_error_in_plan(
        &subq.select_items,
        &subq.joins,
        &subq.filter,
        &subq.group_by,
        &subq.having,
        &subq.order_by,
    )
}

pub(crate) fn find_sqlite_compile_error_in_conditions(
    joins: &[JoinSpec],
    filter: &FilterNode,
) -> Option<SqliteCompileError> {
    find_sqlite_compile_error_in_filter(filter).or_else(|| {
        joins
            .iter()
            .find_map(|j| j.extra_on.as_ref().and_then(find_sqlite_compile_error_in_filter))
    })
}

pub fn find_sqlite_compile_error_in_plan(
    select_items: &[SelectItem],
    joins: &[JoinSpec],
    filter: &FilterNode,
    group_by: &[GroupByTerm],
    having: &FilterNode,
    order_by: &[OrderTerm],
) -> Option<SqliteCompileError> {
    find_sqlite_compile_error_in_conditions(joins, filter)
        .or_else(|| find_sqlite_compile_error_in_select_items(select_items))
        .or_else(|| {
            group_by.iter().find_map(|g| match g {
                GroupByTerm::Col(_) | GroupByTerm::PrimaryKey(_) => None,
                GroupByTerm::Expr(e) => find_sqlite_compile_error_in_scalar(e),
            })
        })
        .or_else(|| find_sqlite_compile_error_in_filter(having))
        .or_else(|| {
            order_by.iter().find_map(|o| match &o.target {
                OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => None,
                OrderTarget::Expr(e) => find_sqlite_compile_error_in_scalar(e),
                OrderTarget::Agg(a) => find_sqlite_compile_error_in_agg(a),
            })
        })
}

pub fn merge_uuid_flags(a: (bool, bool, bool), b: (bool, bool, bool)) -> (bool, bool, bool) {
    (a.0 || b.0, a.1 || b.1, a.2 || b.2)
}

pub(crate) const FUNCTION_UUID4: u8 = 1;
pub(crate) const FUNCTION_UUID7: u8 = 2;
pub(crate) const FUNCTION_UUID7_SHIFT: u8 = 4;
pub(crate) const FUNCTION_ANY_VALUE: u8 = 8;
pub(crate) const FUNCTION_RAW_SQL: u8 = 16;
pub(crate) const FUNCTION_VOLATILE: u8 = 32;

pub(crate) fn uuid_flags(flags: u8) -> (bool, bool, bool) {
    (
        flags & FUNCTION_UUID4 != 0,
        flags & FUNCTION_UUID7 != 0,
        flags & FUNCTION_UUID7_SHIFT != 0,
    )
}

pub fn uuid_flags_in_scalar(expr: &ScalarExpr) -> (bool, bool, bool) {
    uuid_flags(function_flags_in_scalar(expr))
}

pub fn uuid_flags_in_agg(agg: &AggSpec) -> (bool, bool, bool) {
    uuid_flags(function_flags_in_agg(agg))
}

pub fn uuid_flags_in_filter(node: &FilterNode) -> (bool, bool, bool) {
    uuid_flags(function_flags_in_filter(node))
}

pub fn uuid_flags_in_subquery(subq: &SubqueryPlan) -> (bool, bool, bool) {
    uuid_flags(function_flags_in_subquery(subq))
}

pub(crate) fn function_flags_in_scalar(expr: &ScalarExpr) -> u8 {
    let mut acc = 0;
    match expr {
        ScalarExpr::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtExpr::Uuid4 { .. } => acc |= FUNCTION_UUID4,
            CoverageExtExpr::Uuid7(shift) => {
                acc |= FUNCTION_UUID7;
                if let Some(s) = shift {
                    acc |= FUNCTION_UUID7_SHIFT;
                    acc |= function_flags_in_scalar(s);
                }
            }
            CoverageExtExpr::Now => acc |= FUNCTION_VOLATILE,
            CoverageExtExpr::DateExtract { expr, .. }
            | CoverageExtExpr::TruncDate { expr, .. }
            | CoverageExtExpr::TruncTime { expr, .. }
            | CoverageExtExpr::DateTrunc { expr, .. }
            | CoverageExtExpr::Reverse(expr)
            | CoverageExtExpr::Chr(expr)
            | CoverageExtExpr::PgTypeCast { expr, .. }
            | CoverageExtExpr::ArrayLen(expr)
            | CoverageExtExpr::Collate { expr, .. }
            | CoverageExtExpr::PgHStoreKey { expr, .. }
            | CoverageExtExpr::PgRangeFunc { expr, .. }
            | CoverageExtExpr::PgHStoreFunc { expr, .. }
            | CoverageExtExpr::PgCastExpr { expr, .. } => {
                acc |= function_flags_in_scalar(expr);
            }
            CoverageExtExpr::Repeat { expr, number } => {
                acc |= function_flags_in_scalar(expr);
                acc |= function_flags_in_scalar(number);
            }
            CoverageExtExpr::StrIndex { expr, substr } => {
                acc |= function_flags_in_scalar(expr);
                acc |= function_flags_in_scalar(substr);
            }
            CoverageExtExpr::Mod { left, right, .. }
            | CoverageExtExpr::Power { left, right }
            | CoverageExtExpr::DurationArith { left, right, .. }
            | CoverageExtExpr::TemporalSub { left, right, .. }
            | CoverageExtExpr::PgSearchVectorConcat { left, right }
            | CoverageExtExpr::PgSearchQueryCombine { left, right, .. }
            | CoverageExtExpr::PgTrigram { left, right, .. } => {
                acc |= function_flags_in_scalar(left);
                acc |= function_flags_in_scalar(right);
            }
            CoverageExtExpr::BoolFilter(node) => {
                acc |= function_flags_in_filter(node);
            }
            CoverageExtExpr::GenericFunc { function, args } => {
                if function.starts_with(RAW_SQL_FUNC_PREFIX) {
                    acc |= FUNCTION_RAW_SQL;
                } else if function == RANDOM_FUNC_NAME {
                    acc |= FUNCTION_VOLATILE;
                }
                if function
                    .strip_prefix(EXT_AGG_FUNC_PREFIX)
                    .or_else(|| function.strip_prefix(EXT_AGG_FILTERED_FUNC_PREFIX))
                    == Some("ANY_VALUE")
                {
                    acc |= FUNCTION_ANY_VALUE;
                }
                for a in args {
                    acc |= function_flags_in_scalar(a);
                }
            }
            CoverageExtExpr::MathFunc { args, .. } | CoverageExtExpr::TextFunc { args, .. } => {
                for a in args {
                    acc |= function_flags_in_scalar(a);
                }
            }
            CoverageExtExpr::PgSearchVector {
                items,
                config,
                weight,
            } => {
                for (e, _) in items {
                    acc |= function_flags_in_scalar(e);
                }
                if let Some(c) = config {
                    acc |= function_flags_in_scalar(c);
                }
                if let Some(w) = weight {
                    acc |= function_flags_in_scalar(w);
                }
            }
            CoverageExtExpr::PgSearchQuery { value, config, .. } => {
                acc |= function_flags_in_scalar(value);
                if let Some(c) = config {
                    acc |= function_flags_in_scalar(c);
                }
            }
            CoverageExtExpr::PgSearchRank {
                vector,
                query,
                normalization,
                ..
            } => {
                acc |= function_flags_in_scalar(vector);
                acc |= function_flags_in_scalar(query);
                if let Some(n) = normalization {
                    acc |= function_flags_in_scalar(n);
                }
            }
        },
        ScalarExpr::BinOp { left, right, .. } => {
            acc |= function_flags_in_scalar(left);
            acc |= function_flags_in_scalar(right);
        }
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => {
            for a in args {
                acc |= function_flags_in_scalar(a);
            }
        }
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg)
        | ScalarExpr::Unaliased(arg)
        | ScalarExpr::OuterExpr { expr: arg, .. } => {
            acc |= function_flags_in_scalar(arg);
        }
        ScalarExpr::NullIf { a, b } => {
            acc |= function_flags_in_scalar(a);
            acc |= function_flags_in_scalar(b);
        }
        ScalarExpr::Case { branches, default } => {
            for (c, r) in branches {
                acc |= function_flags_in_filter(c);
                acc |= function_flags_in_scalar(r);
            }
            acc |= function_flags_in_scalar(default);
        }
        ScalarExpr::Subquery(subq) => acc |= function_flags_in_subquery(subq),
        ScalarExpr::Exists(subq) => acc |= subquery_function_flags(subq, true),
        ScalarExpr::Agg(agg) => {
            acc |= function_flags_in_agg(agg);
        }
        ScalarExpr::ExtFunc(func) => match func.as_ref() {
            crate::windows::ExtFuncExpr::Abs(e)
            | crate::windows::ExtFuncExpr::Trim(e)
            | crate::windows::ExtFuncExpr::LTrim(e)
            | crate::windows::ExtFuncExpr::RTrim(e)
            | crate::windows::ExtFuncExpr::Cast { expr: e, .. } => {
                acc |= function_flags_in_scalar(e);
            }
            crate::windows::ExtFuncExpr::Left { expr, length }
            | crate::windows::ExtFuncExpr::Right { expr, length } => {
                acc |= function_flags_in_scalar(expr);
                acc |= function_flags_in_scalar(length);
            }
            crate::windows::ExtFuncExpr::Substr { expr, pos, length } => {
                acc |= function_flags_in_scalar(expr);
                acc |= function_flags_in_scalar(pos);
                if let Some(l) = length {
                    acc |= function_flags_in_scalar(l);
                }
            }
            crate::windows::ExtFuncExpr::Replace {
                expr,
                text,
                replacement,
            } => {
                acc |= function_flags_in_scalar(expr);
                acc |= function_flags_in_scalar(text);
                acc |= function_flags_in_scalar(replacement);
            }
            crate::windows::ExtFuncExpr::Greatest(args)
            | crate::windows::ExtFuncExpr::Least(args) => {
                for a in args {
                    acc |= function_flags_in_scalar(a);
                }
            }
        },
        ScalarExpr::JsonObject(pairs) => {
            for (_, v) in pairs {
                acc |= function_flags_in_scalar(v);
            }
        }
        ScalarExpr::Window(window) => {
            use crate::windows::WindowFunc;
            match &window.func {
                WindowFunc::Agg(agg) => acc |= function_flags_in_agg(agg),
                WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
                    acc |= function_flags_in_scalar(expr);
                    if let Some(default) = default {
                        acc |= function_flags_in_scalar(default);
                    }
                }
                WindowFunc::FirstValue(expr) | WindowFunc::LastValue(expr) => {
                    acc |= function_flags_in_scalar(expr);
                }
                WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => {}
            }
            for expr in &window.partition_by {
                acc |= function_flags_in_scalar(expr);
            }
            for term in &window.order_by {
                acc |= function_flags_in_scalar(&term.expr);
            }
        }
        ScalarExpr::Col(_)
        | ScalarExpr::OuterCol { .. }
        | ScalarExpr::Lit(_)
        | ScalarExpr::JsonExtract { .. } => {}
    }
    acc
}

pub(crate) fn function_flags_in_agg(agg: &AggSpec) -> u8 {
    let mut acc = match &agg.func {
        AggFunc::CountStar => 0,
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => function_flags_in_scalar(expr),
        AggFunc::BoolAnd(expr)
        | AggFunc::BoolOr(expr)
        | AggFunc::BitAnd(expr)
        | AggFunc::BitOr(expr)
        | AggFunc::BitXor(expr) => function_flags_in_scalar(expr),
        AggFunc::StringAgg {
            expr,
            delimiter,
            order_by,
            ..
        } => {
            let mut f = function_flags_in_scalar(expr) | function_flags_in_scalar(delimiter);
            for o in order_by {
                match &o.target {
                    OrderTarget::Expr(e) => f |= function_flags_in_scalar(e),
                    OrderTarget::Agg(a) => f |= function_flags_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
            f
        }
        AggFunc::ArrayAgg { expr, order_by, .. } | AggFunc::JSONBAgg { expr, order_by, .. } => {
            let mut f = function_flags_in_scalar(expr);
            for o in order_by {
                match &o.target {
                    OrderTarget::Expr(e) => f |= function_flags_in_scalar(e),
                    OrderTarget::Agg(a) => f |= function_flags_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
            f
        }
    };
    if let Some(flt) = &agg.filter {
        acc |= function_flags_in_filter(flt);
    }
    acc
}

pub(crate) fn function_flags_in_filter(node: &FilterNode) -> u8 {
    match node {
        FilterNode::CoverageExt(ext) => match ext.as_ref() {
            CoverageExtFilter::ExprInList { lhs, .. }
            | CoverageExtFilter::ExprRange { lhs, .. }
            | CoverageExtFilter::ExprTextLookup { lhs, .. }
            | CoverageExtFilter::PgArrayExprLookup { lhs, .. } => function_flags_in_scalar(lhs),
            CoverageExtFilter::ExprRangeExpr { lhs, lo, hi, .. } => {
                function_flags_in_scalar(lhs)
                    | function_flags_in_scalar(lo)
                    | function_flags_in_scalar(hi)
            }
            CoverageExtFilter::ExprTextLookupExpr { lhs, rhs, .. }
            | CoverageExtFilter::PgBinaryOp { lhs, rhs, .. } => {
                function_flags_in_scalar(lhs) | function_flags_in_scalar(rhs)
            }
            CoverageExtFilter::PgSearchMatch { vector, query, .. } => {
                function_flags_in_scalar(vector) | function_flags_in_scalar(query)
            }
            CoverageExtFilter::DecimalAggCmp { agg, .. } => function_flags_in_agg(agg),
            CoverageExtFilter::JsonLookup { op, .. } => match op {
                JsonLookupOp::ContainsExpr { rhs } | JsonLookupOp::ContainedByExpr { rhs } => {
                    function_flags_in_scalar(rhs)
                }
                _ => 0,
            },
            CoverageExtFilter::PgArrayLookup { .. }
            | CoverageExtFilter::TupleCmp { .. }
            | CoverageExtFilter::TupleIn { .. } => 0,
        },
        FilterNode::ExprCmp { lhs, rhs, .. } => {
            let mut f = function_flags_in_scalar(lhs);
            if let Some(r) = rhs {
                f |= function_flags_in_scalar(r);
            }
            f
        }
        FilterNode::ExprInSubquery { lhs, subq, .. } => {
            function_flags_in_scalar(lhs) | function_flags_in_subquery(subq)
        }
        FilterNode::AggCmp { agg, .. } => function_flags_in_agg(agg),
        FilterNode::Exists(subq) => subquery_function_flags(subq, true),
        FilterNode::InSubquery { subq, .. } => function_flags_in_subquery(subq),
        FilterNode::Xor(nodes) => nodes
            .iter()
            .fold(0, |flags, n| flags | function_flags_in_filter(n)),
        FilterNode::And(a, b) | FilterNode::Or(a, b) => {
            let left = function_flags_in_filter(a);
            let right = function_flags_in_filter(b);
            if right & !left != 0
                && (matches!(**a, FilterNode::AlwaysTrue | FilterNode::AlwaysFalse)
                    || a.needs_simplify())
                && matches!(
                    (node, (**a).clone().simplify_for_aggregate(None)),
                    (FilterNode::And(..), FilterNode::AlwaysFalse)
                        | (FilterNode::Or(..), FilterNode::AlwaysTrue)
                )
            {
                return left;
            }
            left | right
        }
        FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
            function_flags_in_filter(inner)
        }
        FilterNode::CombinatorSubquery { subplan, .. } => function_flags_in_combinator(subplan),
        FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => 0,
    }
}

pub(crate) fn function_flags_in_combinator(plan: &crate::combinators::CombinatorPlan) -> u8 {
    let mut flags = 0;
    plan.visit_subqueries(&mut |subq| flags |= function_flags_in_subquery(subq));
    flags
}

pub(crate) fn function_flags_in_subquery(subq: &SubqueryPlan) -> u8 {
    subquery_function_flags(subq, false)
}

fn subquery_function_flags(subq: &SubqueryPlan, exists_mode: bool) -> u8 {
    let mut f = function_flags_in_filter(&subq.having);
    if f & FUNCTION_ANY_VALUE != 0 && subq.is_statically_empty() {
        f &= !FUNCTION_ANY_VALUE;
    }
    f |= function_flags_in_filter(&subq.filter);
    for j in &subq.joins {
        if let Some(eo) = &j.extra_on {
            f |= function_flags_in_filter(eo);
        }
    }
    if !exists_mode || subq.exists_needs_projection() {
        for item in &subq.select_items {
            match item {
                SelectItem::Col(_) => {}
                SelectItem::Expr { expr, .. } => f |= function_flags_in_scalar(expr),
                SelectItem::Agg(agg) => f |= function_flags_in_agg(agg),
            }
        }
    }
    for g in &subq.group_by {
        if let GroupByTerm::Expr(e) = g {
            f |= function_flags_in_scalar(e);
        }
    }
    if exists_mode && !subq.exists_needs_order_columns() {
        return f;
    }
    for o in &subq.order_by {
        match &o.target {
            OrderTarget::Expr(e) => f |= function_flags_in_scalar(e),
            OrderTarget::Agg(a) => f |= function_flags_in_agg(a),
            OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
        }
    }
    f
}

pub fn rewrite_uuid4_pg_legacy_in_scalar(expr: &mut ScalarExpr) {
    match expr {
        ScalarExpr::CoverageExt(ext) => {
            if let CoverageExtExpr::Uuid4 { pg_legacy } = ext.as_mut() {
                *pg_legacy = true;
                return;
            }
            visit_coverage_ext_expr_mut(
                ext.as_mut(),
                &mut rewrite_uuid4_pg_legacy_in_scalar,
                &mut rewrite_uuid4_pg_legacy_in_filter,
            );
        }
        ScalarExpr::BinOp { left, right, .. } => {
            rewrite_uuid4_pg_legacy_in_scalar(left);
            rewrite_uuid4_pg_legacy_in_scalar(right);
        }
        ScalarExpr::Coalesce(args) | ScalarExpr::Concat(args) | ScalarExpr::Row(args) => {
            for a in args {
                rewrite_uuid4_pg_legacy_in_scalar(a);
            }
        }
        ScalarExpr::UnaryFunc { arg, .. }
        | ScalarExpr::CastNumeric(arg)
        | ScalarExpr::Neg(arg)
        | ScalarExpr::Unaliased(arg)
        | ScalarExpr::OuterExpr { expr: arg, .. } => rewrite_uuid4_pg_legacy_in_scalar(arg),
        ScalarExpr::NullIf { a, b } => {
            rewrite_uuid4_pg_legacy_in_scalar(a);
            rewrite_uuid4_pg_legacy_in_scalar(b);
        }
        ScalarExpr::Case { branches, default } => {
            for (c, r) in branches {
                rewrite_uuid4_pg_legacy_in_filter(c);
                rewrite_uuid4_pg_legacy_in_scalar(r);
            }
            rewrite_uuid4_pg_legacy_in_scalar(default);
        }
        ScalarExpr::Subquery(subq) | ScalarExpr::Exists(subq) => {
            rewrite_uuid4_pg_legacy_in_subquery(subq);
        }
        ScalarExpr::Agg(agg) => rewrite_uuid4_pg_legacy_in_agg(agg),
        ScalarExpr::ExtFunc(func) => match func.as_mut() {
            crate::windows::ExtFuncExpr::Abs(e)
            | crate::windows::ExtFuncExpr::Trim(e)
            | crate::windows::ExtFuncExpr::LTrim(e)
            | crate::windows::ExtFuncExpr::RTrim(e)
            | crate::windows::ExtFuncExpr::Cast { expr: e, .. } => {
                rewrite_uuid4_pg_legacy_in_scalar(e);
            }
            crate::windows::ExtFuncExpr::Left { expr, length }
            | crate::windows::ExtFuncExpr::Right { expr, length } => {
                rewrite_uuid4_pg_legacy_in_scalar(expr);
                rewrite_uuid4_pg_legacy_in_scalar(length);
            }
            crate::windows::ExtFuncExpr::Substr { expr, pos, length } => {
                rewrite_uuid4_pg_legacy_in_scalar(expr);
                rewrite_uuid4_pg_legacy_in_scalar(pos);
                if let Some(l) = length {
                    rewrite_uuid4_pg_legacy_in_scalar(l);
                }
            }
            crate::windows::ExtFuncExpr::Replace {
                expr,
                text,
                replacement,
            } => {
                rewrite_uuid4_pg_legacy_in_scalar(expr);
                rewrite_uuid4_pg_legacy_in_scalar(text);
                rewrite_uuid4_pg_legacy_in_scalar(replacement);
            }
            crate::windows::ExtFuncExpr::Greatest(args)
            | crate::windows::ExtFuncExpr::Least(args) => {
                for a in args {
                    rewrite_uuid4_pg_legacy_in_scalar(a);
                }
            }
        },
        ScalarExpr::JsonObject(pairs) => {
            for (_, v) in pairs {
                rewrite_uuid4_pg_legacy_in_scalar(v);
            }
        }
        ScalarExpr::Window(window) => {
            use crate::windows::WindowFunc;
            match &mut window.func {
                WindowFunc::Agg(agg) => rewrite_uuid4_pg_legacy_in_agg(agg),
                WindowFunc::Lag { expr, default, .. } | WindowFunc::Lead { expr, default, .. } => {
                    rewrite_uuid4_pg_legacy_in_scalar(expr);
                    if let Some(default) = default {
                        rewrite_uuid4_pg_legacy_in_scalar(default);
                    }
                }
                WindowFunc::FirstValue(expr) | WindowFunc::LastValue(expr) => {
                    rewrite_uuid4_pg_legacy_in_scalar(expr);
                }
                WindowFunc::RowNumber | WindowFunc::Rank | WindowFunc::DenseRank => {}
            }
            for expr in &mut window.partition_by {
                rewrite_uuid4_pg_legacy_in_scalar(expr);
            }
            for term in &mut window.order_by {
                rewrite_uuid4_pg_legacy_in_scalar(&mut term.expr);
            }
        }
        ScalarExpr::Col(_)
        | ScalarExpr::OuterCol { .. }
        | ScalarExpr::Lit(_)
        | ScalarExpr::JsonExtract { .. } => {}
    }
}

pub fn rewrite_uuid4_pg_legacy_in_agg(agg: &mut AggSpec) {
    match &mut agg.func {
        AggFunc::CountStar => {}
        AggFunc::Count { expr, .. }
        | AggFunc::Sum(expr)
        | AggFunc::SumDistinct(expr)
        | AggFunc::Min(expr)
        | AggFunc::Max(expr)
        | AggFunc::Avg(expr)
        | AggFunc::AvgDistinct(expr) => rewrite_uuid4_pg_legacy_in_scalar(expr),
        AggFunc::BoolAnd(expr)
        | AggFunc::BoolOr(expr)
        | AggFunc::BitAnd(expr)
        | AggFunc::BitOr(expr)
        | AggFunc::BitXor(expr) => rewrite_uuid4_pg_legacy_in_scalar(expr),
        AggFunc::StringAgg {
            expr,
            delimiter,
            order_by,
            ..
        } => {
            rewrite_uuid4_pg_legacy_in_scalar(expr);
            rewrite_uuid4_pg_legacy_in_scalar(delimiter);
            for o in order_by {
                match &mut o.target {
                    OrderTarget::Expr(e) => rewrite_uuid4_pg_legacy_in_scalar(e),
                    OrderTarget::Agg(a) => rewrite_uuid4_pg_legacy_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
        }
        AggFunc::ArrayAgg { expr, order_by, .. } | AggFunc::JSONBAgg { expr, order_by, .. } => {
            rewrite_uuid4_pg_legacy_in_scalar(expr);
            for o in order_by {
                match &mut o.target {
                    OrderTarget::Expr(e) => rewrite_uuid4_pg_legacy_in_scalar(e),
                    OrderTarget::Agg(a) => rewrite_uuid4_pg_legacy_in_agg(a),
                    OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
                }
            }
        }
    }
    if let Some(flt) = &mut agg.filter {
        rewrite_uuid4_pg_legacy_in_filter(flt);
    }
}

pub fn rewrite_uuid4_pg_legacy_in_filter(node: &mut FilterNode) {
    match node {
        FilterNode::CoverageExt(ext) => {
            visit_coverage_ext_filter_mut(
                ext.as_mut(),
                &mut rewrite_uuid4_pg_legacy_in_scalar,
                &mut rewrite_uuid4_pg_legacy_in_agg,
                &mut |_| {},
            );
        }
        FilterNode::ExprCmp { lhs, rhs, .. } => {
            rewrite_uuid4_pg_legacy_in_scalar(lhs);
            if let Some(r) = rhs {
                rewrite_uuid4_pg_legacy_in_scalar(r);
            }
        }
        FilterNode::ExprInSubquery { lhs, subq, .. } => {
            rewrite_uuid4_pg_legacy_in_scalar(lhs);
            rewrite_uuid4_pg_legacy_in_subquery(subq);
        }
        FilterNode::AggCmp { agg, .. } => rewrite_uuid4_pg_legacy_in_agg(agg),
        FilterNode::Exists(subq) | FilterNode::InSubquery { subq, .. } => {
            rewrite_uuid4_pg_legacy_in_subquery(subq);
        }
        FilterNode::Xor(nodes) => nodes.iter_mut().for_each(rewrite_uuid4_pg_legacy_in_filter),
        FilterNode::And(a, b) | FilterNode::Or(a, b) => {
            rewrite_uuid4_pg_legacy_in_filter(a);
            rewrite_uuid4_pg_legacy_in_filter(b);
        }
        FilterNode::Not(inner) | FilterNode::TrimmedJoin { inner, .. } => {
            rewrite_uuid4_pg_legacy_in_filter(inner)
        }
        FilterNode::CombinatorSubquery { subplan, .. } => {
            subplan.visit_subqueries_mut(&mut rewrite_uuid4_pg_legacy_in_subquery);
        }
        FilterNode::Atom { .. } | FilterNode::AlwaysTrue | FilterNode::AlwaysFalse => {}
    }
}

pub fn rewrite_uuid4_pg_legacy_in_subquery(subq: &mut SubqueryPlan) {
    rewrite_uuid4_pg_legacy_in_filter(&mut subq.filter);
    rewrite_uuid4_pg_legacy_in_filter(&mut subq.having);
    for j in &mut subq.joins {
        if let Some(eo) = &mut j.extra_on {
            rewrite_uuid4_pg_legacy_in_filter(eo);
        }
    }
    for item in &mut subq.select_items {
        match item {
            SelectItem::Col(_) => {}
            SelectItem::Expr { expr, .. } => rewrite_uuid4_pg_legacy_in_scalar(expr),
            SelectItem::Agg(agg) => rewrite_uuid4_pg_legacy_in_agg(agg),
        }
    }
    for g in &mut subq.group_by {
        if let GroupByTerm::Expr(e) = g {
            rewrite_uuid4_pg_legacy_in_scalar(e);
        }
    }
    for o in &mut subq.order_by {
        match &mut o.target {
            OrderTarget::Expr(e) => rewrite_uuid4_pg_legacy_in_scalar(e),
            OrderTarget::Agg(a) => rewrite_uuid4_pg_legacy_in_agg(a),
            OrderTarget::Col(_) | OrderTarget::FixedCol(_) | OrderTarget::Alias(_) => {}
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
    fn exists_uses_only_the_functions_in_the_rendered_subquery() {
        let mut branch = SubqueryPlan {
            schema: sample_schema(),
            joins: vec![],
            select_items: vec![SelectItem::Expr {
                alias: "uuid".into(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Uuid7(None))),
            }],
            filter: FilterNode::AlwaysTrue,
            group_by: vec![],
            having: FilterNode::AlwaysTrue,
            order_by: vec![OrderTerm {
                target: OrderTarget::Expr(ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Now))),
                descending: false,
                nulls_first: None,
            }],
            reversed: false,
            distinct: false,
            slice: SliceSpec::default(),
            force_empty: false,
        };
        let flags = |plan: &SubqueryPlan| {
            let subquery = Box::new(plan.clone());
            let filter = FilterNode::Exists(subquery.clone());
            let column = ScalarExpr::Exists(subquery);
            let flags = function_flags_in_filter(&filter);
            assert_eq!(flags, function_flags_in_scalar(&column));
            flags
        };
        let both = FUNCTION_UUID7 | FUNCTION_VOLATILE;
        assert_eq!(function_flags_in_subquery(&branch), both);
        assert_eq!(flags(&branch), 0);
        branch.slice.start = 1;
        assert_eq!(flags(&branch), 0);
        branch.distinct = true;
        assert_eq!(flags(&branch), both);
        branch.slice = SliceSpec {
            start: 0,
            stop: Some(1),
        };
        assert_eq!(flags(&branch), FUNCTION_UUID7);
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
                    tz: TzSpec::None,
                })),
            },
            SelectItem::Expr {
                alias: "sec".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::Second,
                    source_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    tz: TzSpec::None,
                })),
            },
            SelectItem::Expr {
                alias: "td".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TruncDate {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    tz: TzSpec::None,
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

        for guard_col_null in [false, true] {
            let neg_null = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
                CoverageExtFilter::JsonLookup {
                    col_ref: ColRef::base("payload"),
                    path: vec!["k".to_string()],
                    op: JsonLookupOp::Exact {
                        json_str: "null".to_string(),
                        is_datatype_val: true,
                        pg_param: SqlParam::Null,
                    },
                    guard_col_null,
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
            assert_eq!(
                sq_nn.sql.contains("\"events\".\"payload\" IS NOT NULL"),
                guard_col_null
            );
        }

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
                tz: TzSpec::None,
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
                    tz: TzSpec::None,
                })),
            },
            SelectItem::Expr {
                alias: "tm".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateTrunc {
                    kind: DateTruncKind::Month,
                    source_kind: DateSourceKind::DateTime,
                    output_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    tz: TzSpec::Utc,
                })),
            },
            SelectItem::Expr {
                alias: "wd".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::WeekDay,
                    source_kind: DateSourceKind::Date,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("d"))),
                    tz: TzSpec::None,
                })),
            },
            SelectItem::Expr {
                alias: "iy".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
                    part: DatePart::IsoYear,
                    source_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("dt"))),
                    tz: TzSpec::Utc,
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
            .contains("DATE_TRUNC(%s, \"events\".\"d\") AS \"ty\""));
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
                strip_hyphens_sqlite: false,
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

    #[test]
    fn json_contains_contained_by_and_pg_array_compile() {
        let schema = sample_schema();
        let contains = FilterNode::CoverageExt(Box::new(CoverageExtFilter::JsonLookup {
            col_ref: ColRef::base("payload"),
            path: vec![],
            op: JsonLookupOp::Contains {
                pg_param: SqlParam::Str("{\"a\": 1}".to_string()),
            },
            guard_col_null: true,
        }));
        assert_eq!(
            find_sqlite_compile_error_in_filter(&contains),
            Some(SqliteCompileError::JsonContainsUnsupported)
        );
        let pg_c = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &contains,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_c.sql.contains("WHERE \"events\".\"payload\" @> %s::jsonb"));

        let neg_contained_by = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::JsonLookup {
                col_ref: ColRef::base("payload"),
                path: vec!["nested".to_string()],
                op: JsonLookupOp::ContainedBy {
                    pg_param: SqlParam::Str("[1, 2]".to_string()),
                },
                guard_col_null: true,
            },
        ))));
        assert_eq!(
            find_sqlite_compile_error_in_filter(&neg_contained_by),
            Some(SqliteCompileError::JsonContainedByUnsupported)
        );
        let pg_cb = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &neg_contained_by,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_cb.sql.contains(
            "WHERE NOT (((\"events\".\"payload\" -> %s) <@ %s::jsonb AND \"events\".\"payload\" IS NOT NULL))"
        ));

        let arr_overlap = FilterNode::Not(Box::new(FilterNode::CoverageExt(Box::new(
            CoverageExtFilter::PgArrayLookup {
                col_ref: ColRef::base("payload"),
                op: PgArrayOp::Overlap,
                elems: vec![SqlParam::Int(1), SqlParam::Int(2)],
                pg_array_type: "integer[]".to_string(),
                guard_col_null: true,
            },
        ))));
        let pg_arr = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &arr_overlap,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_arr.sql.contains(
            "WHERE NOT ((\"events\".\"payload\" && ARRAY[%s, %s]::integer[] AND \"events\".\"payload\" IS NOT NULL))"
        ));

        let arr_empty = FilterNode::CoverageExt(Box::new(CoverageExtFilter::PgArrayLookup {
            col_ref: ColRef::base("payload"),
            op: PgArrayOp::Contains,
            elems: vec![],
            pg_array_type: "varchar(32)[]".to_string(),
            guard_col_null: true,
        }));
        let pg_empty = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &[SelectItem::Col(ColRef::base("id"))],
            &arr_empty,
            &[],
            &FilterNode::AlwaysTrue,
            &[],
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg_empty
            .sql
            .contains("WHERE \"events\".\"payload\" @> '{}'::varchar(32)[]"));
    }

    #[test]
    fn extended_math_text_collate_generic_func_and_validators() {
        assert!(is_valid_sql_func_name("json_array_length"));
        assert!(is_valid_sql_func_name("_custom_fn2"));
        assert!(!is_valid_sql_func_name(""));
        assert!(!is_valid_sql_func_name("1abc"));
        assert!(!is_valid_sql_func_name("a; DROP TABLE x"));
        assert!(!is_valid_sql_func_name("schema.fn"));
        assert!(is_valid_collation_name("en-x-icu"));
        assert!(is_valid_collation_name("NOCASE"));
        assert!(!is_valid_collation_name("bad\"coll"));
        assert!(is_valid_pg_array_type("integer[]"));
        assert!(is_valid_pg_array_type("varchar(64)[]"));
        assert!(is_valid_pg_array_type("numeric(7,2)[]"));
        assert!(is_valid_pg_array_type("numeric(12,0)[][]"));
        assert!(!is_valid_pg_array_type("numeric(0,0)[]"));
        assert!(!is_valid_pg_array_type("numeric(2,3)[]"));
        assert!(!is_valid_pg_array_type("numeric(7,+2)[]"));
        assert!(!is_valid_pg_array_type("numeric(7,2,1)[]"));
        assert!(!is_valid_pg_array_type("varchar(0)[]"));
        assert!(!is_valid_pg_array_type("integer[]; DROP TABLE x"));

        let schema = sample_schema();
        let items = vec![
            SelectItem::Expr {
                alias: "alen".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::ArrayLen(Box::new(
                    ScalarExpr::Col(ColRef::base("payload")),
                )))),
            },
            SelectItem::Expr {
                alias: "rnd".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::MathFunc {
                    kind: MathFuncKind::Round,
                    args: vec![
                        ScalarExpr::Col(ColRef::base("amt")),
                        ScalarExpr::Lit(SqlParam::Int(2)),
                    ],
                    pg_float_mask: 1,
                    sqlite_neg_round: false,
                })),
            },
            SelectItem::Expr {
                alias: "pi_v".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::MathFunc {
                    kind: MathFuncKind::Pi,
                    args: vec![],
                    pg_float_mask: 0,
                    sqlite_neg_round: false,
                })),
            },
            SelectItem::Expr {
                alias: "sha".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TextFunc {
                    kind: TextFuncKind::SHA256,
                    args: vec![ScalarExpr::Col(ColRef::base("name"))],
                })),
            },
            SelectItem::Expr {
                alias: "ord_v".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TextFunc {
                    kind: TextFuncKind::Ord,
                    args: vec![ScalarExpr::Col(ColRef::base("name"))],
                })),
            },
            SelectItem::Expr {
                alias: "col_v".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Collate {
                    expr: Box::new(ScalarExpr::Col(ColRef::base("name"))),
                    collation: "C".to_string(),
                })),
            },
            SelectItem::Expr {
                alias: "gen_v".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
                    function: "json_array_length".to_string(),
                    args: vec![ScalarExpr::Col(ColRef::base("payload"))],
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
        assert!(sq.sql.contains("ROUND(\"events\".\"amt\", %s) AS \"rnd\""));
        assert!(sq.sql.contains("PI() AS \"pi_v\""));
        assert!(sq.sql.contains("SHA256(\"events\".\"name\") AS \"sha\""));
        assert!(sq.sql.contains("UNICODE(\"events\".\"name\") AS \"ord_v\""));
        assert!(sq.sql.contains("\"events\".\"name\" COLLATE \"C\" AS \"col_v\""));
        assert!(sq
            .sql
            .contains("json_array_length(\"events\".\"payload\") AS \"gen_v\""));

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
        assert!(pg.sql.contains(
            "CASE WHEN \"events\".\"payload\" IS NULL THEN NULL ELSE coalesce(array_length(\"events\".\"payload\", 1), 0) END AS \"alen\""
        ));
        assert!(pg
            .sql
            .contains("ROUND((\"events\".\"amt\")::numeric(1000, 15), %s) AS \"rnd\""));
        assert!(pg
            .sql
            .contains("ENCODE(DIGEST(\"events\".\"name\", 'sha256'), 'hex') AS \"sha\""));
        assert!(pg.sql.contains("ASCII(\"events\".\"name\") AS \"ord_v\""));
        assert!(pg.sql.contains("\"events\".\"name\" COLLATE \"C\" AS \"col_v\""));
        assert!(pg
            .sql
            .contains("json_array_length(\"events\".\"payload\") AS \"gen_v\""));
    }

    #[test]
    fn duration_temporal_tz_and_expr_lookups_sqlite_and_pg() {
        let schema = sample_schema();
        let items = vec![
            SelectItem::Expr {
                alias: "dt_plus".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DurationArith {
                    op: ArithOp::Add,
                    left: Box::new(ScalarExpr::Col(ColRef::base("created_at"))),
                    right: Box::new(ScalarExpr::CoverageExt(Box::new(
                        CoverageExtExpr::PgTypeCast {
                            expr: Box::new(ScalarExpr::Lit(SqlParam::Int(3_600_000_000))),
                            pg_type: PgLiteralType::Interval,
                        },
                    ))),
                })),
            },
            SelectItem::Expr {
                alias: "d_diff".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TemporalSub {
                    kind: DateSourceKind::Date,
                    left: Box::new(ScalarExpr::Col(ColRef::base("event_date"))),
                    right: Box::new(ScalarExpr::Col(ColRef::base("event_date"))),
                })),
            },
            SelectItem::Expr {
                alias: "t_diff".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::TemporalSub {
                    kind: DateSourceKind::Time,
                    left: Box::new(ScalarExpr::Col(ColRef::base("event_time"))),
                    right: Box::new(ScalarExpr::Col(ColRef::base("event_time"))),
                })),
            },
            SelectItem::Expr {
                alias: "melb_yr".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateTrunc {
                    kind: DateTruncKind::Year,
                    source_kind: DateSourceKind::DateTime,
                    output_kind: DateSourceKind::DateTime,
                    expr: Box::new(ScalarExpr::Col(ColRef::base("created_at"))),
                    tz: TzSpec::Dynamic {
                        sqlite_tz: SqlParam::Str("Australia/Melbourne".to_string()),
                        sqlite_conn_tz: SqlParam::Str("UTC".to_string()),
                        pg_tz: SqlParam::Str("Australia/Melbourne".to_string()),
                    },
                })),
            },
        ];

        let flt = FilterNode::And(
            Box::new(FilterNode::CoverageExt(Box::new(
                CoverageExtFilter::ExprTextLookup {
                    lhs: ScalarExpr::Col(ColRef::base("name")),
                    op: TextLookupKind::IContains,
                    pattern: "550e-8400".to_string(),
                    guard_lhs_null: true,
                    strip_hyphens_sqlite: true,
                },
            ))),
            Box::new(FilterNode::And(
                Box::new(FilterNode::CoverageExt(Box::new(
                    CoverageExtFilter::ExprTextLookupExpr {
                        lhs: ScalarExpr::Col(ColRef::base("name")),
                        op: TextLookupKind::Contains,
                        rhs: ScalarExpr::Col(ColRef::base("payload")),
                        guard_lhs_null: true,
                        guard_rhs_null: false,
                        strip_hyphens_sqlite: true,
                    },
                ))),
                Box::new(FilterNode::CoverageExt(Box::new(
                    CoverageExtFilter::ExprRangeExpr {
                        lhs: ScalarExpr::Col(ColRef::base("amt")),
                        lo: ScalarExpr::Lit(SqlParam::Int(1)),
                        hi: ScalarExpr::Col(ColRef::base("amt")),
                        guard_lhs_null: true,
                    },
                ))),
            )),
        );

        let sq = compile_select(
            &schema,
            &[],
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
            .contains("(django_format_dtdelta('+', \"events\".\"created_at\", %s)) AS \"dt_plus\""));
        assert!(sq
            .sql
            .contains("django_timestamp_diff(\"events\".\"event_date\", \"events\".\"event_date\") AS \"d_diff\""));
        assert!(sq
            .sql
            .contains("django_time_diff(\"events\".\"event_time\", \"events\".\"event_time\") AS \"t_diff\""));
        assert!(sq
            .sql
            .contains("django_datetime_trunc(%s, \"events\".\"created_at\", %s, %s) AS \"melb_yr\""));
        assert!(sq.params.contains(&SqlParam::Str("%550e8400%".to_string())));
        assert!(sq.sql.contains("REPLACE("));
        assert!(sq.sql.contains(" BETWEEN %s AND \"events\".\"amt\""));

        let pg = compile_select(
            &schema,
            &[],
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
        assert!(pg
            .sql
            .contains("(\"events\".\"created_at\" + (%s)::interval) AS \"dt_plus\""));
        assert!(pg
            .sql
            .contains("(interval '1 day' * (\"events\".\"event_date\" - \"events\".\"event_date\")) AS \"d_diff\""));
        assert!(pg
            .sql
            .contains("(\"events\".\"event_time\" - \"events\".\"event_time\") AS \"t_diff\""));
        assert!(pg
            .sql
            .contains("DATE_TRUNC(%s, \"events\".\"created_at\" AT TIME ZONE %s) AS \"melb_yr\""));
        assert!(pg.sql.contains("UPPER("));
        assert!(pg.params.contains(&SqlParam::Str("%550e-8400%".to_string())));
        assert!(pg.sql.contains(" BETWEEN %s AND \"events\".\"amt\""));
    }

    #[test]
    fn raw_sql_json_array_and_json_expr_extract_compile_sqlite_and_pg() {
        let schema = sample_schema();
        let raw_sel = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: format!("{RAW_SQL_FUNC_PREFIX}amt + %s"),
            args: vec![ScalarExpr::Lit(SqlParam::Int(10))],
        }));
        let raw_where = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: format!("{RAW_SQL_FUNC_PREFIX}amt > %s"),
            args: vec![ScalarExpr::Lit(SqlParam::Int(5))],
        }));
        let raw_order = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: format!("{RAW_SQL_FUNC_PREFIX}CASE WHEN amt > %s THEN 1 ELSE 0 END"),
            args: vec![ScalarExpr::Lit(SqlParam::Int(20))],
        }));
        let json_arr = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: JSON_ARRAY_FUNC_NAME.to_string(),
            args: vec![
                ScalarExpr::Lit(SqlParam::Str("tag".to_string())),
                ScalarExpr::Col(ColRef::base("amt")),
                ScalarExpr::Lit(SqlParam::Null),
            ],
        }));
        let json_arr_key = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: JSON_EXPR_EXTRACT_FUNC_NAME.to_string(),
            args: vec![json_arr.clone(), ScalarExpr::Lit(SqlParam::Str("0".to_string()))],
        }));
        assert!(json_arr.contains_json_object());
        assert!(!scalar_expr_can_be_null(&schema, &[], &json_arr));
        assert_eq!(function_flags_in_scalar(&raw_sel), FUNCTION_RAW_SQL);
        assert_eq!(function_flags_in_scalar(&json_arr), 0);
        assert!(is_valid_sql_func_name(&format!("{RAW_SQL_FUNC_PREFIX}1 + 1")));
        assert!(!is_valid_sql_func_name(RAW_SQL_FUNC_PREFIX));

        let items = vec![
            SelectItem::Expr {
                alias: "raw_val".to_string(),
                expr: raw_sel,
            },
            SelectItem::Expr {
                alias: "arr".to_string(),
                expr: json_arr,
            },
        ];
        let flt = FilterNode::ExprCmp {
            lhs: raw_where,
            op: ExprCmpOp::Eq,
            rhs: Some(ScalarExpr::Lit(SqlParam::Bool(true))),
            guard_lhs_null: false,
            guard_rhs_null: false,
        };
        let ob = vec![
            OrderTerm {
                target: OrderTarget::Expr(raw_order),
                descending: true,
                nulls_first: None,
            },
            OrderTerm {
                target: OrderTarget::Expr(json_arr_key),
                descending: false,
                nulls_first: None,
            },
        ];

        let sq = compile_select(
            &schema,
            &[],
            Dialect::Sqlite,
            &items,
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &ob,
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(sq.sql.contains("(amt + %s) AS \"raw_val\""));
        assert!(sq.sql.contains("JSON_ARRAY(%s, \"events\".\"amt\", NULL) AS \"arr\""));
        assert!(sq.sql.contains("(amt > %s) = %s"));
        assert!(sq
            .sql
            .contains("ORDER BY (CASE WHEN amt > %s THEN 1 ELSE 0 END) DESC"));
        assert!(sq.sql.contains("JSON_EXTRACT(JSON_ARRAY("));
        assert_eq!(sq.params[0], SqlParam::Int(10));
        assert_eq!(sq.params[1], SqlParam::Str("tag".to_string()));
        assert_eq!(sq.params[2], SqlParam::Int(5));
        assert_eq!(sq.params[3], SqlParam::Bool(true));
        assert_eq!(sq.params[4], SqlParam::Int(20));

        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &items,
            &flt,
            &[],
            &FilterNode::AlwaysTrue,
            &ob,
            false,
            false,
            SliceSpec::default(),
            false,
        );
        assert!(pg.sql.contains("(amt + %s) AS \"raw_val\""));
        assert!(pg
            .sql
            .contains("JSONB_BUILD_ARRAY((%s)::text, \"events\".\"amt\", NULL) AS \"arr\""));
        assert!(pg.sql.contains("-> %s) ASC"));
        assert_eq!(pg.params[0], SqlParam::Int(10));
        assert_eq!(pg.params[1], SqlParam::Str("tag".to_string()));
        assert_eq!(pg.params[2], SqlParam::Int(5));
        assert_eq!(pg.params[3], SqlParam::Bool(true));
        assert_eq!(pg.params[4], SqlParam::Int(20));
        assert_eq!(pg.params[5], SqlParam::Str("tag".to_string()));
        assert_eq!(pg.params[6], SqlParam::Int(0));
    }

    #[test]
    fn ext_agg_random_and_extract_duration_sqlite_and_pg() {
        let schema = sample_schema();
        let flt_node = FilterNode::Atom {
            col_ref: ColRef::base("amt"),
            lookup: Lookup::Gt(SqlParam::Int(10)),
        };
        let stddev_filtered = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: format!("{EXT_AGG_FILTERED_FUNC_PREFIX}STDDEV_POP"),
            args: vec![
                ScalarExpr::Col(ColRef::base("amt")),
                ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::BoolFilter(Box::new(
                    flt_node.clone(),
                )))),
            ],
        }));
        let any_val = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: format!("{EXT_AGG_FUNC_PREFIX}ANY_VALUE"),
            args: vec![ScalarExpr::Col(ColRef::base("name"))],
        }));
        assert_eq!(function_flags_in_scalar(&any_val), FUNCTION_ANY_VALUE);
        assert_eq!(function_flags_in_scalar(&stddev_filtered), 0);
        assert_eq!(uuid_flags_in_scalar(&any_val), (false, false, false));
        let stddev_with_default = ScalarExpr::Coalesce(vec![
            stddev_filtered.clone(),
            ScalarExpr::BinOp {
                op: ArithOp::Mul,
                left: Box::new(ScalarExpr::Lit(SqlParam::Int(5))),
                right: Box::new(ScalarExpr::Lit(SqlParam::Int(7))),
            },
        ]);
        let rand_expr = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
            function: RANDOM_FUNC_NAME.to_string(),
            args: vec![],
        }));
        assert_eq!(function_flags_in_scalar(&rand_expr), FUNCTION_VOLATILE);
        let now = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::Now));
        assert_eq!(function_flags_in_scalar(&now), FUNCTION_VOLATILE);
        let dur_sec = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
            part: DatePart::Second,
            source_kind: DateSourceKind::Duration,
            expr: Box::new(ScalarExpr::Col(ColRef::base("dur"))),
            tz: TzSpec::None,
        }));
        let dur_day = ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::DateExtract {
            part: DatePart::Day,
            source_kind: DateSourceKind::Duration,
            expr: Box::new(ScalarExpr::Col(ColRef::base("dur"))),
            tz: TzSpec::None,
        }));

        assert!(is_valid_sql_func_name(&format!(
            "{EXT_AGG_FUNC_PREFIX}STDDEV_POP"
        )));
        assert!(is_valid_sql_func_name(&format!(
            "{EXT_AGG_FILTERED_FUNC_PREFIX}ANY_VALUE"
        )));
        assert!(!is_valid_sql_func_name(EXT_AGG_FUNC_PREFIX));
        assert!(!is_valid_sql_func_name(&format!(
            "{EXT_AGG_FUNC_PREFIX}bad;sql"
        )));
        assert!(stddev_filtered.contains_agg());
        assert!(any_val.contains_agg());
        assert!(stddev_with_default.contains_agg());
        assert!(!rand_expr.contains_agg());
        assert!(!scalar_expr_can_be_null(&schema, &[], &rand_expr));

        let mut ungrouped = Vec::new();
        stddev_filtered.collect_ungrouped_col_refs(&mut ungrouped);
        any_val.collect_ungrouped_col_refs(&mut ungrouped);
        assert!(ungrouped.is_empty());

        assert_eq!(
            find_sqlite_compile_error_in_scalar(&dur_sec),
            Some(SqliteCompileError::ExtractDurationUnsupported)
        );
        assert_eq!(
            SqliteCompileError::ExtractDurationUnsupported.message(),
            "Extract requires native DurationField database support."
        );

        let items = vec![
            SelectItem::Expr {
                alias: "sd".to_string(),
                expr: stddev_with_default,
            },
            SelectItem::Expr {
                alias: "av".to_string(),
                expr: any_val,
            },
            SelectItem::Expr {
                alias: "rnd".to_string(),
                expr: rand_expr,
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
        assert!(sq.sql.contains(
            "COALESCE(STDDEV_POP(\"events\".\"amt\") FILTER (WHERE \"events\".\"amt\" > %s), (%s * %s)) AS \"sd\""
        ));
        assert!(sq.sql.contains("ANY_VALUE(\"events\".\"name\") AS \"av\""));
        assert!(sq.sql.contains("RAND() AS \"rnd\""));
        assert_eq!(
            sq.params,
            vec![SqlParam::Int(10), SqlParam::Int(5), SqlParam::Int(7)]
        );

        let pg_items = vec![
            SelectItem::Expr {
                alias: "sd".to_string(),
                expr: stddev_filtered,
            },
            SelectItem::Expr {
                alias: "rnd".to_string(),
                expr: ScalarExpr::CoverageExt(Box::new(CoverageExtExpr::GenericFunc {
                    function: RANDOM_FUNC_NAME.to_string(),
                    args: vec![],
                })),
            },
            SelectItem::Expr {
                alias: "dsec".to_string(),
                expr: dur_sec,
            },
            SelectItem::Expr {
                alias: "dday".to_string(),
                expr: dur_day,
            },
        ];
        let pg = compile_select(
            &schema,
            &[],
            Dialect::Postgres,
            &pg_items,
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
            .contains("STDDEV_POP(\"events\".\"amt\") FILTER (WHERE \"events\".\"amt\" > %s) AS \"sd\""));
        assert!(pg.sql.contains("RANDOM() AS \"rnd\""));
        assert!(pg
            .sql
            .contains("EXTRACT(SECOND FROM DATE_TRUNC(%s, \"events\".\"dur\")) AS \"dsec\""));
        assert!(pg.sql.contains("EXTRACT(DAY FROM \"events\".\"dur\") AS \"dday\""));
        assert_eq!(
            pg.params,
            vec![SqlParam::Int(10), SqlParam::Str("second".to_string())]
        );
    }
}
