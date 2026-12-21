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
}

impl Lookup {
    pub fn can_return_unknown(&self) -> bool {
        match self {
            Self::Exact(SqlParam::Null) | Self::IsNull(_) => false,
            Self::InList(vals) => vals.iter().any(|v| !v.is_null()),
            _ => true,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum FilterNode {
    Atom { col: String, lookup: Lookup },
    And(Box<FilterNode>, Box<FilterNode>),
    Or(Box<FilterNode>, Box<FilterNode>),
    Not(Box<FilterNode>),
    AlwaysTrue,
    AlwaysFalse,
}

impl FilterNode {
    pub fn simplify(self) -> Self {
        match self {
            Self::Atom {
                lookup: Lookup::InList(ref vals),
                ..
            } if !vals.iter().any(|v| !v.is_null()) => Self::AlwaysFalse,
            Self::Atom { col, lookup } => Self::Atom { col, lookup },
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
pub struct OrderTerm {
    pub col: String,
    pub descending: bool,
}

#[derive(Debug, Clone)]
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
