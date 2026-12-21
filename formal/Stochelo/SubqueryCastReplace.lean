import Stochelo.Semantics
import Stochelo.AdvancedExprs

namespace Stochelo.SubqueryCastReplace

/-- Target types supported by native SQL `CAST(...)` across SQLite and PostgreSQL. -/
inductive CastTarget where
  | int
  | text
  | uuid
  | bool
  | decimal
  | date
  | datetime
  | time
  deriving DecidableEq, Repr

/-- Whether `CAST(expr AS target)` can introduce `NULL` on a non-null input. -/
def castTargetCanFailToNull : CastTarget → Bool
  | .date | .datetime | .time => true
  | _ => false

def castCanBeNull (target : CastTarget) (innerNullable : Bool) : Bool :=
  castTargetCanFailToNull target || innerNullable

/-- Dialect-independent evaluation model for `Cast(v, target)` with strict NULL propagation. -/
def evalCast (target : CastTarget) (v : Val) : Val :=
  match v with
  | .null => .null
  | .int n =>
    match target with
    | .int | .decimal => .int n
    | .text | .uuid => .str (toString n)
    | .bool => .bool (n != 0)
    | .date | .datetime | .time => .null
  | .str s =>
    match target with
    | .text | .uuid => .str s
    | .int | .decimal =>
      match s.toInt? with
      | some n => .int n
      | none => .int 0
    | .bool => .bool (s != "" && s != "0")
    | .date | .datetime | .time =>
      if s.isEmpty then .null else .str s
  | .bool b =>
    match target with
    | .bool => .bool b
    | .int | .decimal => .int (if b then 1 else 0)
    | .text | .uuid => .str (if b then "1" else "0")
    | .date | .datetime | .time => .null

/-- Exact SQL `REPLACE(src, pat, rep)` semantics with strict 3-argument NULL propagation. -/
def evalReplace (src pat rep : Val) : Val :=
  match src, pat, rep with
  | .str s, .str p, .str r => .str (s.replace p r)
  | _, _, _ => .null

def replaceCanBeNull (srcNull patNull repNull : Bool) : Bool :=
  srcNull || patNull || repNull

/-- Arbitrary nested subquery tree (subqueries inside SELECT, WHERE, EXISTS, IN, or CASE). -/
inductive SubqTree where
  | node (children : List SubqTree)
  deriving Repr

-- Counter-threaded subquery ID allocator mirroring Rust's `&mut usize` counter.
mutual
  /-- Allocate a fresh ID for the root subquery and thread the counter across its children. -/
  def allocSubqTree (nextId : Nat) : SubqTree → Nat × List Nat
    | .node children =>
      let (after, childIds) := allocSubqForest (nextId + 1) children
      (after, nextId :: childIds)

  /-- Thread the monotonic counter across a list of sibling subqueries. -/
  def allocSubqForest (nextId : Nat) : List SubqTree → Nat × List Nat
    | [] => (nextId, [])
    | t :: ts =>
      let (mid, ids1) := allocSubqTree nextId t
      let (fin, ids2) := allocSubqForest mid ts
      (fin, ids1 ++ ids2)
end

/-- Structured SQL table alias emitted by the compiler: outer base, outer join (`j{m}`),
subquery base (`u{k}`), or subquery join (`u{k}_j{m}`). -/
inductive SqlTableAlias where
  | outerBase (table : String)
  | outerJoin (joinIdx : Nat)
  | subqBase (subqId : Nat)
  | subqJoin (subqId : Nat) (joinIdx : Nat)
  deriving DecidableEq, Repr

/-- Render a structured alias into its SQL identifier string. -/
def SqlTableAlias.render : SqlTableAlias → String
  | .outerBase t => t
  | .outerJoin j => "j" ++ toString j
  | .subqBase k => "u" ++ toString k
  | .subqJoin k j => "u" ++ toString k ++ "_j" ++ toString j

/-- Multi-level `OuterScope` stack (head is immediate outer scope, depth 1). -/
def resolveOuterScope (stack : List SqlTableAlias) (depth : Nat) : Option SqlTableAlias :=
  match depth with
  | 0 => none
  | d + 1 => stack[d]?

/-- Reverse/M2M `rel__in=<QuerySet>` evaluation: matches a parent row when any joined target row
has its PK in the inner subquery result list under SQL 3VL `IN`. -/
def evalRelInSubquery (targets : List Row) (pkCol : String) (subqVals : List Val) : Bool :=
  targets.any (fun t => (evalInSubquerySql (t pkCol) subqVals).isTrue)

/-- Input scalar for `IntegerField` lookup coercion: raw integer, valid numeric string,
invalid non-numeric string, or boolean. -/
inductive IntLookupInput where
  | rawInt (n : Int)
  | validNumericStr (n : Int)
  | invalidStr (raw : String)
  | rawBool (b : Bool)
  deriving DecidableEq, Repr

/-- Native integer lookup coercion matching Django's `IntegerField.get_prep_value` for valid
numeric strings while returning `none` (fallback to Django) on invalid strings or booleans. -/
def coerceIntLookup (minBound maxBound : Int) : IntLookupInput → Option Int
  | .rawInt n => if minBound ≤ n ∧ n ≤ maxBound then some n else none
  | .validNumericStr n => if minBound ≤ n ∧ n ≤ maxBound then some n else none
  | .invalidStr _ => none
  | .rawBool _ => none

end Stochelo.SubqueryCastReplace
