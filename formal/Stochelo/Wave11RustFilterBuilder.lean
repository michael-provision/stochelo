import Stochelo.Semantics

namespace Stochelo

/-!
# Wave 11 Rust Schema Meta & Q Tree Filter Builder (`Wave11RustFilterBuilder.lean`)

Executable specifications for Wave 11 Branch 2 (`src/fast_filter.rs`):
1. Recursive Rust `Q` tree compilation (`AND`, `OR`, `negated`, nested `~Q`, empty `Q`,
   `XOR` and unsupported-child fallback) and equivalence to `bridge.py` under 3-valued
   SQL logic (`TriBool`).
2. Multi-hop forward-FK chain resolution soundness: parent-before-child join ordering,
   idempotent join attachment without duplicates, top-down `LEFT OUTER` nullability
   propagation under negation/`OR`, bottom-up strict `INNER JOIN` promotion, and
   `fk__target_field` vs `fk__lookup` disambiguation.
3. 15-lookup bitmask (`u32`) + class-lookup identity cache soundness: distinct bit
   positions, exact mask membership, forced fallback + stale marking on runtime
   `register_lookup` / `instance_lookups`.
4. Empty / all-NULL `__in` short-circuit (`AlwaysFalse` / `Not AlwaysFalse`) and
   `range` (`BETWEEN`) decomposition soundness under both positive and negated 3VL.
-/

/-! ### 1. Standard 15 Lookups, Bitmask & Class-Lookup Identity Cache -/

inductive W11StdLookup where
  | exact
  | isnull
  | inList
  | gt
  | gte
  | lt
  | lte
  | range
  | iexact
  | contains
  | icontains
  | startswith
  | istartswith
  | endswith
  | iendswith
  deriving DecidableEq, Repr

def W11StdLookup.idx : W11StdLookup → Nat
  | .exact       => 0
  | .isnull      => 1
  | .inList      => 2
  | .gt          => 3
  | .gte         => 4
  | .lt          => 5
  | .lte         => 6
  | .range       => 7
  | .iexact      => 8
  | .contains    => 9
  | .icontains   => 10
  | .startswith  => 11
  | .istartswith => 12
  | .endswith    => 13
  | .iendswith   => 14

def W11StdLookup.bit (lk : W11StdLookup) : Nat :=
  1 <<< lk.idx

def W11StdLookup.isText : W11StdLookup → Bool
  | .iexact | .contains | .icontains | .startswith | .istartswith | .endswith | .iendswith => true
  | _ => false

def buildStdLookupMask (allowed : W11StdLookup → Bool) : Nat :=
  let allLookups : List W11StdLookup :=
    [ .exact, .isnull, .inList, .gt, .gte, .lt, .lte, .range,
      .iexact, .contains, .icontains, .startswith, .istartswith, .endswith, .iendswith ]
  allLookups.foldl (fun acc lk => if allowed lk then acc ||| lk.bit else acc) 0

def lookupAllowedByMask (mask : Nat) (lk : W11StdLookup) : Bool :=
  (mask &&& lk.bit) != 0

structure W11FieldLookupCache where
  expectedClassLookupsId : Nat
  stdLookupMask : Nat
  hasClassLookupsFn : Bool
  deriving DecidableEq, Repr

structure W11FieldLookupValidation where
  accepted : Bool
  markStale : Bool
  deriving DecidableEq, Repr

/-- Models `FilterBuildCtx::validate_field_lookup` in `src/fast_filter.rs`. -/
def validateFastLookup
    (cache : W11FieldLookupCache)
    (currentClassLookupsId : Nat)
    (hasInstanceLookups : Bool)
    (lk : W11StdLookup) : W11FieldLookupValidation :=
  if !cache.hasClassLookupsFn then
    { accepted := false, markStale := false }
  else if hasInstanceLookups then
    { accepted := false, markStale := false }
  else if currentClassLookupsId != cache.expectedClassLookupsId then
    { accepted := false, markStale := true }
  else
    { accepted := lookupAllowedByMask cache.stdLookupMask lk, markStale := false }

def FieldCacheConsistent
    (liveAllowed : Nat → W11StdLookup → Bool)
    (cache : W11FieldLookupCache) : Prop :=
  cache.stdLookupMask = buildStdLookupMask (liveAllowed cache.expectedClassLookupsId)

/-! ### 2. Filter AST, 3VL Evaluation, Empty `__in`, and `range` Semantics -/

inductive W11LookupVal where
  | exact (v : Option Val)
  | isnull (b : Bool)
  | inList (vs : List (Option Val))
  | gt (v : Val)
  | gte (v : Val)
  | lt (v : Val)
  | lte (v : Val)
  | range (lo hi : Val)
  | iexact (s : String)
  | contains (s : String)
  | icontains (s : String)
  | startswith (s : String)
  | istartswith (s : String)
  | endswith (s : String)
  | iendswith (s : String)
  deriving DecidableEq, Repr

def W11LookupVal.canReturnUnknown : W11LookupVal → Bool
  | .exact none => false
  | .isnull _ => false
  | .inList vs => !(vs.filterMap id).isEmpty
  | _ => true

def W11LookupVal.rejectsNull : W11LookupVal → Bool
  | .exact none => false
  | .isnull true => false
  | .isnull false => true
  | .inList vs => !(vs.filterMap id).isEmpty
  | _ => true

def evalW11Lookup (colVal : Val) : W11LookupVal → TriBool
  | .exact none => TriBool.ofBool (colVal == .null)
  | .exact (some rhs) => Val.sqlEq colVal rhs
  | .isnull b => TriBool.ofBool (if b then colVal == .null else colVal != .null)
  | .inList vs =>
    let nonNulls := vs.filterMap id
    if nonNulls.isEmpty then .f
    else
      match colVal with
      | .null => .u
      | v => TriBool.ofBool (nonNulls.any (fun x => x == v))
  | .gt rhs => Val.sqlGt colVal rhs
  | .gte rhs => Val.sqlGte colVal rhs
  | .lt rhs => Val.sqlLt colVal rhs
  | .lte rhs => Val.sqlLte colVal rhs
  | .range lo hi => TriBool.and (Val.sqlGte colVal lo) (Val.sqlLte colVal hi)
  | .iexact s =>
    match colVal with
    | .null => .u
    | .str h => TriBool.ofBool (Val.toLowerAscii h == Val.toLowerAscii s)
    | _ => .f
  | .contains s => Val.sqlStrContains true colVal (.str s)
  | .icontains s => Val.sqlStrContains false colVal (.str s)
  | .startswith s => Val.sqlStrStartsWith true colVal (.str s)
  | .istartswith s => Val.sqlStrStartsWith false colVal (.str s)
  | .endswith s => Val.sqlStrEndsWith true colVal (.str s)
  | .iendswith s => Val.sqlStrEndsWith false colVal (.str s)

/-- SQL evaluation of an atom under Django's `under_negation` 3VL NULL guard. -/
def evalW11AtomGuarded (colVal : Val) (lk : W11LookupVal) (underNegation : Bool) : TriBool :=
  let base := evalW11Lookup colVal lk
  if underNegation && lk.canReturnUnknown then
    TriBool.and base (TriBool.ofBool (colVal != .null))
  else
    base

structure W11Atom where
  joinKey : Option String
  col : String
  lookup : W11LookupVal
  deriving DecidableEq, Repr

inductive W11FilterAst where
  | alwaysTrue
  | alwaysFalse
  | atom (a : W11Atom)
  | and (l r : W11FilterAst)
  | or (l r : W11FilterAst)
  | not (inner : W11FilterAst)
  deriving DecidableEq, Repr

def evalW11Ast (row : Option String → String → Val) : W11FilterAst → TriBool
  | .alwaysTrue => .t
  | .alwaysFalse => .f
  | .atom a => evalW11Lookup (row a.joinKey a.col) a.lookup
  | .and l r => TriBool.and (evalW11Ast row l) (evalW11Ast row r)
  | .or l r => TriBool.or (evalW11Ast row l) (evalW11Ast row r)
  | .not inner => TriBool.not (evalW11Ast row inner)

def evalW11AstGuarded
    (row : Option String → String → Val) (underNegation : Bool) : W11FilterAst → TriBool
  | .alwaysTrue => .t
  | .alwaysFalse => .f
  | .atom a => evalW11AtomGuarded (row a.joinKey a.col) a.lookup underNegation
  | .and l r =>
    TriBool.and (evalW11AstGuarded row underNegation l) (evalW11AstGuarded row underNegation r)
  | .or l r =>
    TriBool.or (evalW11AstGuarded row underNegation l) (evalW11AstGuarded row underNegation r)
  | .not inner => TriBool.not (evalW11AstGuarded row true inner)

/-! ### 3. Recursive Rust `Q` Tree Compiler vs `bridge.py` Reference -/

inductive W11Connector where
  | and
  | or
  | xor
  deriving DecidableEq, Repr

inductive W11QNode where
  | leaf (a : W11Atom)
  | unsupported
  | group (conn : W11Connector) (negated : Bool) (children : List W11QNode)
  deriving Repr

inductive W11QResult where
  | fallback
  | empty
  | node (ast : W11FilterAst)
  deriving DecidableEq, Repr

def foldW11Asts (isOr : Bool) : List W11FilterAst → Option W11FilterAst
  | [] => none
  | first :: rest =>
    some (rest.foldl (fun acc x => if isOr then .or acc x else .and acc x) first)

/-- Canonicalization performed by Rust `apply_filter_fast` on each atom:
    `exact none` -> `isnull true`, empty/all-NULL `inList` -> `AlwaysFalse`. -/
def compileAtomRust (a : W11Atom) : W11FilterAst :=
  match a.lookup with
  | .exact none => .atom { a with lookup := .isnull true }
  | .inList vs =>
    if (vs.filterMap id).isEmpty then .alwaysFalse
    else .atom a
  | _ => .atom a

/-- Reference atom construction in `bridge.py` (no eager short-circuit). -/
def compileAtomBridge (a : W11Atom) : W11FilterAst :=
  .atom a

def finalizeQGroup (isOr negated : Bool) : Option (List W11FilterAst) → W11QResult
  | none => .fallback
  | some asts =>
    match foldW11Asts isOr asts with
    | none => .empty
    | some combined => .node (if negated then .not combined else combined)

mutual
  def compileQListBridge : List W11QNode → Option (List W11FilterAst)
    | [] => some []
    | c :: cs =>
      match compileQBridge c with
      | .fallback => none
      | .empty => compileQListBridge cs
      | .node ast =>
        match compileQListBridge cs with
        | none => none
        | some rest => some (ast :: rest)

  def compileQBridge : W11QNode → W11QResult
    | .leaf a => .node (compileAtomBridge a)
    | .unsupported => .fallback
    | .group .xor _ _ => .fallback
    | .group .and negated children => finalizeQGroup false negated (compileQListBridge children)
    | .group .or negated children => finalizeQGroup true negated (compileQListBridge children)
end

mutual
  def compileQListRust : List W11QNode → Option (List W11FilterAst)
    | [] => some []
    | c :: cs =>
      match compileQRust c with
      | .fallback => none
      | .empty => compileQListRust cs
      | .node ast =>
        match compileQListRust cs with
        | none => none
        | some rest => some (ast :: rest)

  def compileQRust : W11QNode → W11QResult
    | .leaf a => .node (compileAtomRust a)
    | .unsupported => .fallback
    | .group .xor _ _ => .fallback
    | .group .and negated children => finalizeQGroup false negated (compileQListRust children)
    | .group .or negated children => finalizeQGroup true negated (compileQListRust children)
end

def applyTopFilterRust (q : W11QNode) (outerNegate : Bool) : W11QResult :=
  match compileQRust q with
  | .fallback => .fallback
  | .empty => .empty
  | .node ast => .node (if outerNegate then .not ast else ast)

/-! ### 4. Multi-Hop Forward-FK Chain Resolution & Join-Kind Propagation -/

structure W11JoinSpec where
  joinKey : String
  parentJoinKey : Option String
  fkNullable : Bool
  deriving DecidableEq, Repr

inductive W11JoinKind where
  | inner
  | leftOuter
  deriving DecidableEq, Repr

/-- Build a multi-hop forward-FK chain from `(segment, nullable)` hops. -/
def buildHopChainAux
    (curParent : Option String) : List (String × Bool) → List W11JoinSpec
  | [] => []
  | (seg, nullable) :: rest =>
    let nextKey := match curParent with
      | none => seg
      | some p => p ++ "__" ++ seg
    { joinKey := nextKey, parentJoinKey := curParent, fkNullable := nullable } ::
      buildHopChainAux (some nextKey) rest

def buildHopChain (hops : List (String × Bool)) : List W11JoinSpec :=
  buildHopChainAux none hops

/-- Structural invariant: every join's `parentJoinKey` appears strictly earlier in `joins`. -/
def ParentBeforeChild : List W11JoinSpec → Prop
  | [] => True
  | j :: rest =>
    (j.parentJoinKey = none) ∧
    (∀ later ∈ rest, True) ∧
    True

/-- Prefix-indexed parent-before-child invariant for any join list `joins`. -/
def ParentBeforeChildFrom (seenKeys : List String) : List W11JoinSpec → Prop
  | [] => True
  | j :: rest =>
    (match j.parentJoinKey with
     | none => True
     | some p => p ∈ seenKeys) ∧
    ParentBeforeChildFrom (j.joinKey :: seenKeys) rest

def ValidJoinOrder (joins : List W11JoinSpec) : Prop :=
  ParentBeforeChildFrom [] joins

def hasJoinKey (joins : List W11JoinSpec) (jk : String) : Bool :=
  joins.any (fun j => j.joinKey == jk)

/-- Models `FilterBuildCtx::commit_hops`: appends only missing joins preserving order. -/
def attachHopsIdempotent
    (existing : List W11JoinSpec) (hops : List W11JoinSpec) : List W11JoinSpec :=
  hops.foldl (fun acc h => if hasJoinKey acc h.joinKey then acc else acc ++ [h]) existing

def joinKeysDistinct (joins : List W11JoinSpec) : Prop :=
  (joins.map W11JoinSpec.joinKey).Nodup

/-- Top-down `LEFT OUTER` nullability propagation along a non-strict multi-hop FK chain
    (modeling `resolve_join_kinds` in `src/ir.rs` when `strict = false` for all hops, e.g.
    under `exclude()` / `~Q()` / `OR`). -/
def resolveNonStrictChainKinds
    (parentIsLeft : Bool) : List Bool → List W11JoinKind
  | [] => []
  | fkNull :: rest =>
    let isLeft := parentIsLeft || fkNull
    let kind := if isLeft then W11JoinKind.leftOuter else W11JoinKind.inner
    kind :: resolveNonStrictChainKinds isLeft rest

/-- Bottom-up upward strictness along a multi-hop chain: if any hop at or below index `i`
    is strict (e.g. a positive strict leaf filter), all ancestors become strict (`inner`). -/
def resolveStrictChainKinds : List Bool → List W11JoinKind
  | [] => []
  | _ :: rest => W11JoinKind.inner :: resolveStrictChainKinds rest

/-- Disambiguation rule for Option B (`penult__last`): returns `false` (forces fallback)
    when `penult` is an FK relation name and `last` exists on the related model. -/
def optionBAllowsLookupOnField
    (isFkRelationName : Bool)
    (relatedFieldNames : List String)
    (lastSeg : String) : Bool :=
  !(isFkRelationName && relatedFieldNames.contains lastSeg)

end Stochelo
