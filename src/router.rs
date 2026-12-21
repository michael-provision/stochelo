#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FallbackReason {
    UnsupportedVendor,
    ModelInheritanceOrProxy,
    HasJoinsOrRelations,
    HasAnnotationsOrExpressions,
    HasCustomInitOrSignals,
    HasExtraOrRaw,
    HasUnsupportedLookup,
    DirectQueryAccess,
    DistinctOnFields,
}

impl FallbackReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::UnsupportedVendor => "unsupported_vendor",
            Self::ModelInheritanceOrProxy => "model_inheritance_or_proxy",
            Self::HasJoinsOrRelations => "has_joins_or_relations",
            Self::HasAnnotationsOrExpressions => "has_annotations_or_expressions",
            Self::HasCustomInitOrSignals => "has_custom_init_or_signals",
            Self::HasExtraOrRaw => "has_extra_or_raw",
            Self::HasUnsupportedLookup => "has_unsupported_lookup",
            Self::DirectQueryAccess => "direct_query_access",
            Self::DistinctOnFields => "distinct_on_fields",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StranglerRequest {
    pub supported_vendor: bool,
    pub concrete_non_proxy_model: bool,
    pub single_table_only: bool,
    pub standard_lookups_only: bool,
    pub no_annotations_or_expressions: bool,
    pub standard_model_hydration: bool,
    pub no_extra_or_raw: bool,
    pub no_distinct_on_fields: bool,
    pub no_direct_query_access: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RouteDecision {
    Native,
    FallbackDjango(FallbackReason),
}

pub fn route_query(req: StranglerRequest) -> RouteDecision {
    if !req.supported_vendor {
        RouteDecision::FallbackDjango(FallbackReason::UnsupportedVendor)
    } else if !req.concrete_non_proxy_model {
        RouteDecision::FallbackDjango(FallbackReason::ModelInheritanceOrProxy)
    } else if !req.single_table_only {
        RouteDecision::FallbackDjango(FallbackReason::HasJoinsOrRelations)
    } else if !req.standard_lookups_only {
        RouteDecision::FallbackDjango(FallbackReason::HasUnsupportedLookup)
    } else if !req.no_annotations_or_expressions {
        RouteDecision::FallbackDjango(FallbackReason::HasAnnotationsOrExpressions)
    } else if !req.standard_model_hydration {
        RouteDecision::FallbackDjango(FallbackReason::HasCustomInitOrSignals)
    } else if !req.no_extra_or_raw {
        RouteDecision::FallbackDjango(FallbackReason::HasExtraOrRaw)
    } else if !req.no_distinct_on_fields {
        RouteDecision::FallbackDjango(FallbackReason::DistinctOnFields)
    } else if !req.no_direct_query_access {
        RouteDecision::FallbackDjango(FallbackReason::DirectQueryAccess)
    } else {
        RouteDecision::Native
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn route_native_iff_all_preconditions_hold() {
        let all_true = StranglerRequest {
            supported_vendor: true,
            concrete_non_proxy_model: true,
            single_table_only: true,
            standard_lookups_only: true,
            no_annotations_or_expressions: true,
            standard_model_hydration: true,
            no_extra_or_raw: true,
            no_distinct_on_fields: true,
            no_direct_query_access: true,
        };
        assert_eq!(route_query(all_true), RouteDecision::Native);

        let mut with_join = all_true;
        with_join.single_table_only = false;
        assert_eq!(
            route_query(with_join),
            RouteDecision::FallbackDjango(FallbackReason::HasJoinsOrRelations)
        );
    }
}
