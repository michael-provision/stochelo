import Stochelo.Semantics

namespace Stochelo.Wave13FastAggFilterDecouple

/-!
# Wave 13 Fast Aggregate & Filter Decoupling (`Wave13FastAggFilterDecouple.lean`)

Executable specifications for Wave 13 Branch 1:
1. Direct target-schema caching on `FastFkMeta` / `FastReverseFkMeta` / `FastM2mMeta`
   with 4-tuple `_stochelo_schema_entry` verification and invalidation soundness.
2. Deferred inner subquery flushing (`_deferred_filter`) for `__in=subqs` and `Exists(subqs)`.
3. Exact `dict`, `dict_keys`, and `dict_values` snapshot semantics in `StdLookup::In`.
4. Sticky non-MV filter invariance and exact sticky MV join reuse vs split/fallback boundaries.
5. Rust `fast_agg` compilation semantics for `Count`, `Sum`, `Min`, `Max`, `Avg`,
   and `Coalesce(Agg, Value)` including `filter=Q(...)`, `default`, and empty-result defaults.
-/

/-! ### 1. Target Schema Cache & Invalidation -/

structure W13Agg_SchemaEntry where
  entryId : Nat
  schemaId : Nat
  ordSnap : List String
  depOrdSnaps : List (Nat × List String)
  deriving DecidableEq, Repr

structure W13Agg_RustMeta where
  metaId : Nat
  schemaId : Nat
  isMti : Bool
  staleFlag : Bool
  expectedRelId : Nat
  expectedM2mId : Nat
  deriving DecidableEq, Repr

structure W13Agg_CachedSlot where
  entryId : Nat
  schemaId : Nat
  rustMeta : W13Agg_RustMeta
  deriving DecidableEq, Repr

structure W13Agg_TargetState where
  currentEntry : Option W13Agg_SchemaEntry
  currentOrdering : List String
  currentDepOrderings : Nat → List String
  currentRelId : Nat
  currentM2mId : Nat
  freshSchemaId : Nat
  freshMetaId : Nat
  freshIsMti : Bool

def w13AggCheckRelationsFresh (rm : W13Agg_RustMeta) (st : W13Agg_TargetState) : Bool :=
  !rm.staleFlag &&
  rm.expectedRelId == st.currentRelId &&
  rm.expectedM2mId == st.currentM2mId

def w13AggDepsValid (deps : List (Nat × List String)) (curDeps : Nat → List String) : Bool :=
  deps.all fun (depId, snap) => curDeps depId == snap

def w13AggEntryValid (entry : W13Agg_SchemaEntry) (st : W13Agg_TargetState) : Bool :=
  entry.ordSnap == st.currentOrdering &&
  w13AggDepsValid entry.depOrdSnaps st.currentDepOrderings

inductive W13Agg_ResolveOutcome where
  | hit (schemaId : Nat) (metaId : Nat)
  | refreshedFromPython (schemaId : Nat) (metaId : Nat)
  | rejectedMti
  deriving DecidableEq, Repr

def w13AggResolveRef (st : W13Agg_TargetState) : Option (Nat × Nat) :=
  if st.freshIsMti then none else some (st.freshSchemaId, st.freshMetaId)

def w13AggResolveCached
    (slot : Option W13Agg_CachedSlot)
    (st : W13Agg_TargetState) : W13Agg_ResolveOutcome :=
  match slot, st.currentEntry with
  | some c, some cur =>
    if cur.entryId == c.entryId &&
       w13AggEntryValid cur st &&
       !c.rustMeta.isMti &&
       w13AggCheckRelationsFresh c.rustMeta st
    then .hit c.schemaId c.rustMeta.metaId
    else if st.freshIsMti then .rejectedMti
    else .refreshedFromPython st.freshSchemaId st.freshMetaId
  | _, _ =>
    if st.freshIsMti then .rejectedMti
    else .refreshedFromPython st.freshSchemaId st.freshMetaId

def w13AggOutcomePair : W13Agg_ResolveOutcome → Option (Nat × Nat)
  | .hit s m => some (s, m)
  | .refreshedFromPython s m => some (s, m)
  | .rejectedMti => none

def w13AggCalledPython : W13Agg_ResolveOutcome → Bool
  | .hit _ _ => false
  | .refreshedFromPython _ _ => true
  | .rejectedMti => true

/-! ### 2. Deferred Inner Subquery Flushing -/

structure W13Agg_InnerQs (Row : Type) where
  basePred : Row → Bool
  deferredPred : Option (Row → Bool)
  materialized : Bool

def w13AggFlushInner {Row : Type} (qs : W13Agg_InnerQs Row) : W13Agg_InnerQs Row :=
  match qs.deferredPred with
  | none => qs
  | some p =>
    { basePred := fun r => qs.basePred r && p r
      deferredPred := none
      materialized := qs.materialized }

def w13AggStockRows {Row : Type} (qs : W13Agg_InnerQs Row) (rows : List Row) : List Row :=
  let flushed := w13AggFlushInner qs
  rows.filter flushed.basePred

def w13AggEvalInSubquery
    {Row : Type}
    (lhs : Option Int)
    (proj : Row → Option Int)
    (qs : W13Agg_InnerQs Row)
    (rows : List Row) : Option Bool :=
  match lhs with
  | none => none
  | some v =>
    let subVals := (w13AggStockRows qs rows).map proj
    if subVals.any (fun sv => sv == some v) then some true
    else if subVals.any Option.isNone then none
    else some false

def w13AggEvalExists
    {Row : Type}
    (negated : Bool)
    (qs : W13Agg_InnerQs Row)
    (rows : List Row) : Bool :=
  let hasAny := !(w13AggStockRows qs rows).isEmpty
  if negated then !hasAny else hasAny

def w13AggFastSubqueryAccepts {Row : Type} (qs : W13Agg_InnerQs Row) : Bool :=
  let flushed := w13AggFlushInner qs
  !flushed.materialized && flushed.deferredPred.isNone

/-! ### 3. Dict / DictKeys / DictValues Snapshot Semantics in `In` -/

abbrev W13Agg_Dict (K V : Type) := List (K × V)

def w13AggDictKeys {K V : Type} (d : W13Agg_Dict K V) : List K :=
  d.map Prod.fst

def w13AggDictValues {K V : Type} (d : W13Agg_Dict K V) : List V :=
  d.map Prod.snd

def w13AggSnapshot {T : Type} (xs : List T) : List T := xs

def w13AggEvalInList (lhs : Option Int) (items : List (Option Int)) : Option Bool :=
  let nonNulls := items.filterMap id
  if nonNulls.isEmpty then
    some false
  else
    match lhs with
    | none => none
    | some v =>
      if nonNulls.any (fun x => x == v) then some true
      else if items.any Option.isNone then none
      else some false

def w13AggCompileInHasNonNull (items : List (Option Int)) : Bool :=
  items.any Option.isSome

/-! ### 4. Sticky Non-MV & Exact Sticky MV Join Reuse -/

structure W13Agg_MvSig where
  joinKey : String
  parentJoinKey : Option String
  leftCol : String
  targetTable : String
  rightCol : String
  deriving DecidableEq, Repr

def w13AggIsKeyPrefix (prefixKey fullKey : String) : Bool :=
  (prefixKey ++ "__").isPrefixOf fullKey

def w13AggMvPairOverlaps (a b : W13Agg_MvSig) : Bool :=
  a.joinKey == b.joinKey ||
  w13AggIsKeyPrefix a.joinKey b.joinKey ||
  w13AggIsKeyPrefix b.joinKey a.joinKey ||
  (a.parentJoinKey == b.parentJoinKey &&
   a.leftCol == b.leftCol &&
   a.targetTable == b.targetTable &&
   a.rightCol == b.rightCol)

def w13AggMvOverlaps (cand : W13Agg_MvSig) (existing : List W13Agg_MvSig) : Bool :=
  existing.any (w13AggMvPairOverlaps cand)

def w13AggMvHopAllowed
    (sig : W13Agg_MvSig)
    (existingMv : List W13Agg_MvSig)
    (stickyMv : List W13Agg_MvSig)
    (allowMv : Bool)
    (forJoinOn : Bool)
    (underNegation : Bool) : Bool :=
  if !allowMv then false
  else if !forJoinOn && underNegation then false
  else if !forJoinOn then
    if !w13AggMvOverlaps sig existingMv then true
    else if stickyMv.any (fun s => s == sig) &&
            !(existingMv.any fun e => e != sig && w13AggMvPairOverlaps sig e)
    then true
    else false
  else true

def w13AggEvalNonMvFilter
    {Row : Type}
    (_isSticky : Bool)
    (basePred newPred : Row → Bool)
    (r : Row) : Bool :=
  basePred r && newPred r

/-! ### 5. Rust Fast Aggregate Compiler & Coalesce Equivalence -/

inductive W13Agg_Kind where
  | other
  | int
  | float
  | decimal
  | str
  | bool
  | date
  | datetime
  | time
  | uuid
  | null
  deriving DecidableEq, Repr

def w13AggResolveCoalesceKind
    (argKinds : List W13Agg_Kind)
    (explicitKind : Option W13Agg_Kind) : Option W13Agg_Kind :=
  let nonNulls := argKinds.filter (fun k => k != .null)
  if nonNulls.any (fun k => k == .other) then
    none
  else
    match explicitKind with
    | some .other | some .null => none
    | some ek =>
      if nonNulls.isEmpty then some ek
      else if ek == .int || ek == .float then
        if nonNulls.all (fun k => k == .int || k == .float) then some ek else none
      else if ek == .decimal then
        if nonNulls.all (fun k => k == .decimal || k == .int) &&
           nonNulls.any (fun k => k == .decimal)
        then some .decimal
        else none
      else if nonNulls.all (fun k => k == ek) then some ek
      else none
    | none =>
      match nonNulls with
      | [] => none
      | k0 :: rest =>
        if rest.all (fun k => k == k0) then some k0 else none

inductive W13Agg_Op where
  | countStar
  | countCol
  | sumCol
  | minCol
  | maxCol
  deriving DecidableEq, Repr

def w13AggFilteredNonNulls
    {Row : Type}
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int) : List Int :=
  (rows.filter flt).filterMap val

def w13AggSumList : List Int → Option Int
  | [] => none
  | x :: xs =>
    match w13AggSumList xs with
    | none => some x
    | some s => some (x + s)

def w13AggMinList : List Int → Option Int
  | [] => none
  | x :: xs =>
    match w13AggMinList xs with
    | none => some x
    | some m => some (if x <= m then x else m)

def w13AggMaxList : List Int → Option Int
  | [] => none
  | x :: xs =>
    match w13AggMaxList xs with
    | none => some x
    | some m => some (if x >= m then x else m)

def w13AggEvalAgg
    {Row : Type}
    (op : W13Agg_Op)
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int)
    (defaultVal : Option Int) : Option Int :=
  match op with
  | .countStar => some (Int.ofNat (rows.filter flt).length)
  | .countCol => some (Int.ofNat (w13AggFilteredNonNulls rows flt val).length)
  | .sumCol =>
    match w13AggSumList (w13AggFilteredNonNulls rows flt val) with
    | some s => some s
    | none => defaultVal
  | .minCol =>
    match w13AggMinList (w13AggFilteredNonNulls rows flt val) with
    | some m => some m
    | none => defaultVal
  | .maxCol =>
    match w13AggMaxList (w13AggFilteredNonNulls rows flt val) with
    | some m => some m
    | none => defaultVal

def w13AggEmptyDefault (op : W13Agg_Op) (defaultVal : Option Int) : Option Int :=
  match op with
  | .countStar | .countCol => some 0
  | .sumCol | .minCol | .maxCol => defaultVal

def w13AggEvalCoalesce2 (a b : Option Int) : Option Int :=
  match a with
  | some v => some v
  | none => b

def w13AggFastCoalesceAggVal
    {Row : Type}
    (op : W13Agg_Op)
    (rows : List Row)
    (flt : Row → Bool)
    (val : Row → Option Int)
    (defaultVal : Option Int)
    (fallbackVal : Int) : Option Int :=
  w13AggEvalCoalesce2 (w13AggEvalAgg op rows flt val defaultVal) (some fallbackVal)

end Stochelo.Wave13FastAggFilterDecouple
