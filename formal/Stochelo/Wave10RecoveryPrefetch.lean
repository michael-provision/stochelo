namespace Stochelo.Wave10RecoveryPrefetch

/-!
# Wave 10 Formal Semantics (Branch 2: Deepcopy, Extended Recovery, Nested & Chained Prefetch)

Executable specifications for:
1. Native `QuerySet.__deepcopy__` preservation, cache reset, fallback safety, and
   copy-mutation independence without mutating the source `QuerySet`.
2. Extended import-time `sql.Query` recovery for empty, base-table filtered,
   forward FK/O2O `select_related`, and simple base-table `order_by` queries.
3. Evaluated `Prefetch(queryset=...)` clone invariant showing fresh execution with
   `_result_cache = None` matches Django's `get_prefetch_querysets` regardless of
   stale or `Prefetch.__getstate__`-populated `_result_cache`.
4. Chained prefix `Prefetch` conflict-detection equivalence with Django 6.0.11 and
   level-0 `done_queries` cache reuse for prefix-extending lookups.
-/

/-! ### 1. Native `QuerySet.__deepcopy__` Preservation & Independence -/

structure NativePlanModel where
  table : String
  filters : List String
  selectRelated : List (List String)
  orderBy : List String
  deriving DecidableEq, Repr

structure NativeQuerySetState where
  modelTable : String
  nativePlan : Option NativePlanModel
  djangoQuery : Option NativePlanModel
  recoverableDjangoQuery : Bool
  resultCache : Option (List Nat)
  prefetchDone : Bool
  deriving DecidableEq, Repr

inductive CompiledSql where
  | nativeSql (plan : NativePlanModel)
  | djangoSql (q : NativePlanModel)
  | invalid
  deriving DecidableEq, Repr

def compileQuerySet (qs : NativeQuerySetState) : CompiledSql :=
  match qs.nativePlan, qs.djangoQuery with
  | some p, none => .nativeSql p
  | none, some q => .djangoSql q
  | _, _ => .invalid

def addFilterToQs (qs : NativeQuerySetState) (pred : String) : NativeQuerySetState :=
  match qs.nativePlan with
  | some p =>
    { qs with
      nativePlan := some { p with filters := p.filters ++ [pred] }
      resultCache := none
      prefetchDone := false }
  | none =>
    match qs.djangoQuery with
    | some q =>
      { qs with
        djangoQuery := some { q with filters := q.filters ++ [pred] }
        resultCache := none
        prefetchDone := false }
    | none => qs

/-- Exact model of `_patched_deepcopy`: returns `(originalAfter, copied)`.
The original `qs` is never mutated in any branch. -/
def deepcopyQuerySet (qs : NativeQuerySetState) (canDeepcopyNative : Bool) :
    NativeQuerySetState × NativeQuerySetState :=
  match qs.djangoQuery, qs.nativePlan with
  | none, some p =>
    if canDeepcopyNative then
      (qs, { qs with
        nativePlan := some p
        djangoQuery := none
        resultCache := none
        prefetchDone := false })
    else
      (qs, { qs with
        nativePlan := none
        djangoQuery := some p
        resultCache := none
        prefetchDone := false })
  | some q, none =>
    if qs.recoverableDjangoQuery && canDeepcopyNative then
      (qs, { qs with
        nativePlan := some q
        djangoQuery := none
        resultCache := none
        prefetchDone := false })
    else
      (qs, { qs with
        nativePlan := none
        djangoQuery := some q
        resultCache := none
        prefetchDone := false })
  | _, _ =>
    (qs, { qs with resultCache := none, prefetchDone := false })

/-! ### 2. Extended Import-Time `sql.Query` Recovery Soundness -/

inductive LookupOp where
  | isNull
  | exact
  | inList
  | gt
  | gte
  | lt
  | lte
  deriving DecidableEq, Repr

inductive WhereExpr where
  | empty
  | leaf (alias : String) (col : String) (op : LookupOp) (constRhs : Bool)
  | andNode (left right : WhereExpr)
  | orNode (left right : WhereExpr)
  | notNode (inner : WhereExpr)
  | unsupported
  deriving DecidableEq, Repr

structure JoinAliasEntry where
  alias : String
  table : String
  refcount : Nat
  isBase : Bool
  isStandardJoin : Bool
  isFilteredRel : Bool
  deriving DecidableEq, Repr

inductive SelectRelSpec where
  | none
  | unrestricted
  | paths (ps : List (List String))
  deriving DecidableEq, Repr

inductive OrderBySpec where
  | defaultOrder
  | cleared
  | explicit (cols : List String)
  deriving DecidableEq, Repr

structure ExtendedDjangoQuery where
  modelTable : String
  whereExpr : WhereExpr
  selectRel : SelectRelSpec
  orderBy : OrderBySpec
  aliases : List JoinAliasEntry
  hasAnnotations : Bool
  hasFilteredRelations : Bool
  hasExtra : Bool
  hasDeferred : Bool
  lowMark : Nat
  highMark : Option Nat
  distinct : Bool
  hasDistinctFields : Bool
  hasCombinator : Bool
  standardOrdering : Bool
  defaultCols : Bool
  hasGroupBy : Bool
  selectForUpdate : Bool
  hasValuesSelect : Bool
  hasExplicitSelect : Bool
  isEmptySet : Bool
  hasExplain : Bool
  filterSticky : Bool
  hasCustomAttr : Bool
  deriving DecidableEq, Repr

def initExtendedQuery (table : String) : ExtendedDjangoQuery :=
  { modelTable := table
    whereExpr := .empty
    selectRel := .none
    orderBy := .defaultOrder
    aliases := []
    hasAnnotations := false
    hasFilteredRelations := false
    hasExtra := false
    hasDeferred := false
    lowMark := 0
    highMark := none
    distinct := false
    hasDistinctFields := false
    hasCombinator := false
    standardOrdering := true
    defaultCols := true
    hasGroupBy := false
    selectForUpdate := false
    hasValuesSelect := false
    hasExplicitSelect := false
    isEmptySet := false
    hasExplain := false
    filterSticky := false
    hasCustomAttr := false }

def isRecoverableWhere (baseTable : String) (validCols : List String) : WhereExpr → Bool
  | .empty => true
  | .leaf alias col _ constRhs =>
    alias == baseTable && validCols.contains col && constRhs
  | .andNode l r =>
    isRecoverableWhere baseTable validCols l && isRecoverableWhere baseTable validCols r
  | .orNode l r =>
    isRecoverableWhere baseTable validCols l && isRecoverableWhere baseTable validCols r
  | .notNode inner =>
    match inner with
    | .empty => false
    | _ => isRecoverableWhere baseTable validCols inner
  | .unsupported => false

def isRecoverableAliasEntry (baseTable : String) (e : JoinAliasEntry) : Bool :=
  if e.isBase then
    e.alias == baseTable && e.table == baseTable
  else
    e.alias != baseTable && e.isStandardJoin && !e.isFilteredRel && e.refcount == 0

def isRecoverableAliases (baseTable : String) (aliases : List JoinAliasEntry) : Bool :=
  aliases.all (isRecoverableAliasEntry baseTable)

def isRecoverableSelectRel (validSrPaths : List (List String)) : SelectRelSpec → Bool
  | .none => true
  | .unrestricted => false
  | .paths ps => ps.all (fun p => validSrPaths.contains p)

def isRecoverableOrderBy (validCols : List String) : OrderBySpec → Bool
  | .defaultOrder => true
  | .cleared => false
  | .explicit cols => !cols.isEmpty && cols.all (fun c => validCols.contains c)

def hasCleanSafetyFlags (q : ExtendedDjangoQuery) : Bool :=
  !q.hasAnnotations &&
  !q.hasFilteredRelations &&
  !q.hasExtra &&
  !q.hasDeferred &&
  q.lowMark == 0 &&
  q.highMark.isNone &&
  !q.distinct &&
  !q.hasDistinctFields &&
  !q.hasCombinator &&
  q.standardOrdering &&
  q.defaultCols &&
  !q.hasGroupBy &&
  !q.selectForUpdate &&
  !q.hasValuesSelect &&
  !q.hasExplicitSelect &&
  !q.isEmptySet &&
  !q.hasExplain &&
  !q.filterSticky &&
  !q.hasCustomAttr

structure RecoveredNativeSpec where
  table : String
  whereExpr : WhereExpr
  selectRelPaths : List (List String)
  orderByCols : List String
  deriving DecidableEq, Repr

def extractSelectRelPaths : SelectRelSpec → List (List String)
  | .paths ps => ps
  | _ => []

def extractOrderByCols : OrderBySpec → List String
  | .explicit cols => cols
  | _ => []

def extractRecoverableQuery
    (q : ExtendedDjangoQuery)
    (expectedTable : String)
    (validCols : List String)
    (validSrPaths : List (List String)) : Option RecoveredNativeSpec :=
  if q.modelTable == expectedTable &&
     hasCleanSafetyFlags q &&
     isRecoverableWhere expectedTable validCols q.whereExpr &&
     isRecoverableAliases expectedTable q.aliases &&
     isRecoverableSelectRel validSrPaths q.selectRel &&
     isRecoverableOrderBy validCols q.orderBy then
    some
      { table := expectedTable
        whereExpr := q.whereExpr
        selectRelPaths := extractSelectRelPaths q.selectRel
        orderByCols := extractOrderByCols q.orderBy }
  else
    none

inductive CompiledExtendedPlan where
  | structured (table : String) (w : WhereExpr) (sr : List (List String)) (ob : List String)
  | opaqueDjango (q : ExtendedDjangoQuery)
  deriving DecidableEq, Repr

def compileRecoveredSpec (spec : RecoveredNativeSpec) : CompiledExtendedPlan :=
  .structured spec.table spec.whereExpr spec.selectRelPaths spec.orderByCols

def compileExtendedDjango
    (q : ExtendedDjangoQuery)
    (validCols : List String)
    (validSrPaths : List (List String)) : CompiledExtendedPlan :=
  match extractRecoverableQuery q q.modelTable validCols validSrPaths with
  | some spec => compileRecoveredSpec spec
  | none => .opaqueDjango q

/-! ### 3. Evaluated `Prefetch` QuerySet Clone Invariant -/

structure DbRow where
  pk : Nat
  fk : Nat
  active : Bool
  deriving DecidableEq, Repr

structure PrefetchQuerySet where
  pred : DbRow → Bool
  resultCache : Option (List DbRow)

def resetCacheForPrefetch (pqs : PrefetchQuerySet) : PrefetchQuerySet :=
  { pqs with resultCache := none }

def evalPrefetchQuery (db : List DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat) :
    List DbRow :=
  let cloned := resetCacheForPrefetch pqs
  db.filter (fun r => cloned.pred r && parentKeys.contains r.fk)

/-- Django 6.0.11 `get_prefetch_querysets`: clones `custom_qs` via `.using().filter(fk__in=...)`,
resetting `_result_cache = None`, and evaluates fresh against `db`. -/
def djangoGetPrefetchRows (db : List DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat) :
    List DbRow :=
  evalPrefetchQuery db pqs parentKeys

/-- Stochelo native prefetch step: returns `(sourceAfter, fetchedRows)`.
Never mutates `pqs` and always ignores stale `pqs.resultCache`. -/
def nativePrefetchStep (db : List DbRow) (pqs : PrefetchQuerySet) (parentKeys : List Nat) :
    PrefetchQuerySet × List DbRow :=
  (pqs, db.filter (fun r => pqs.pred r && parentKeys.contains r.fk))

/-! ### 4. Chained Prefix `Prefetch` Conflict Detection & Composition -/

structure PrefetchLookup where
  throughPath : List String
  toPath : List String
  hasCustomQs : Bool
  deriving DecidableEq, Repr

/-- Non-empty prefixes of `path` (`["a", "b"] ↦ [["a"], ["a", "b"]]`). -/
def nonEmptyPrefixesAux (acc : List String) : List String → List (List String)
  | [] => []
  | seg :: rest =>
    let next := acc ++ [seg]
    next :: nonEmptyPrefixesAux next rest

def nonEmptyPrefixes (path : List String) : List (List String) :=
  nonEmptyPrefixesAux [] path

/-- Exact model of `_has_conflicting_or_duplicate_lookups`. -/
def hasConflictAux (seen : List (List String)) : List PrefetchLookup → Bool
  | [] => false
  | lkp :: rest =>
    if lkp.throughPath.isEmpty || lkp.toPath.isEmpty then
      true
    else if lkp.hasCustomQs && seen.contains lkp.toPath then
      true
    else
      hasConflictAux (seen ++ nonEmptyPrefixes lkp.toPath) rest

def hasConflictingLookups (lookups : List PrefetchLookup) : Bool :=
  hasConflictAux [] lookups

/-- Direct model of Django 6.0.11 `prefetch_related_objects` `done_queries` conflict check. -/
def djangoConflictAux (done : List (List String)) : List PrefetchLookup → Bool
  | [] => false
  | lkp :: rest =>
    if lkp.throughPath.isEmpty || lkp.toPath.isEmpty then
      true
    else if done.contains lkp.toPath then
      if lkp.hasCustomQs then
        true
      else
        djangoConflictAux done rest
    else
      djangoConflictAux (done ++ nonEmptyPrefixes lkp.toPath) rest

def djangoHasConflict (lookups : List PrefetchLookup) : Bool :=
  djangoConflictAux [] lookups

/-- Models executing one multi-level lookup against `doneQueries`, returning
`(newlyFetchedPaths, updatedDoneQueries)`. Cached prefixes are skipped. -/
def execLookupLevels (done : List (List String)) (toPath : List String) :
    List (List String) × List (List String) :=
  (nonEmptyPrefixes toPath).foldl
    (fun (fetched, curDone) pref =>
      if curDone.contains pref then
        (fetched, curDone)
      else
        (fetched ++ [pref], curDone ++ [pref]))
    ([], done)

end Stochelo.Wave10RecoveryPrefetch
