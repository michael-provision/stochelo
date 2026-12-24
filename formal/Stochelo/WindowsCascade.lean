import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

/-!
# Formal Semantics: Window Functions, Greatest/Least, and Cascade Deletion

Executable specifications for:
- `ROW_NUMBER()`, `RANK()`, `DENSE_RANK()`, `LAG()`, `LEAD()`, `FIRST_VALUE()`, `LAST_VALUE()`
- Windowed aggregates (`SUM`, `COUNT`, `MIN`, `MAX`) with `ROWS` frame bounds
- Dialect-aware `GREATEST` / `LEAST` (SQLite `MAX`/`MIN` null propagation vs PostgreSQL null skipping)
- Extended scalar functions (`ABS`, `TRIM`, `LTRIM`, `RTRIM`, `LEFT`, `RIGHT`, `SUBSTR`, `REPLACE`)
- Multi-table FK cascade deletion (`CASCADE`, `SET_NULL`, `PROTECT`, `RESTRICT`)
- Window functions and cascade deletion routing predicate
-/

/-- `ROW_NUMBER()` over a partition produces `1, 2, ..., k`. -/
def evalRowNumber {α : Type} (partition : List α) : List Nat :=
  (List.range partition.length).map (· + 1)

/-- `RANK()` over an already-ordered list of integer order keys.
For a sorted non-decreasing key list, equals `1 + count of strictly smaller keys`. -/
def rankOfKey (keys : List Int) (k : Int) : Nat :=
  1 + (keys.filter (fun x => decide (x < k))).length

def evalRank (keys : List Int) : List Nat :=
  keys.map (rankOfKey keys)

/-- `DENSE_RANK()` over an already-ordered list of integer order keys (adjacent ties share rank,
distinct transitions increment by 1). -/
def evalDenseRankAux : List Int → Option Int → Nat → List Nat
  | [], _, _ => []
  | k :: rest, none, _ => 1 :: evalDenseRankAux rest (some k) 1
  | k :: rest, some prev, cur =>
    let next := if k == prev then cur else cur + 1
    next :: evalDenseRankAux rest (some k) next

def evalDenseRank (sortedKeys : List Int) : List Nat :=
  evalDenseRankAux sortedKeys none 0

/-- `LAG(vals, offset, default)` over a partition. -/
def evalLag (vals : List Val) (offset : Nat) (defaultVal : Val) : List Val :=
  (List.range vals.length).map (fun i =>
    if i < offset then defaultVal
    else vals[i - offset]?.getD defaultVal)

/-- `LEAD(vals, offset, default)` over a partition. -/
def evalLead (vals : List Val) (offset : Nat) (defaultVal : Val) : List Val :=
  (List.range vals.length).map (fun i =>
    vals[i + offset]?.getD defaultVal)

/-- `FIRST_VALUE` and `LAST_VALUE` over a slice of partition values. -/
def evalFirstValue (frameVals : List Val) : Val :=
  frameVals.head?.getD .null

def evalLastValue (frameVals : List Val) : Val :=
  frameVals.getLast?.getD .null

/-- Extract the inclusive `ROWS BETWEEN start AND end` frame slice for row index `i`. -/
def sliceRowFrame (vals : List Val) (i : Nat) (startOff endOff : Option Int) : List Val :=
  let loInt : Int :=
    match startOff with
    | none => 0
    | some d => Int.ofNat i + d
  let hiInt : Int :=
    match endOff with
    | none => Int.ofNat vals.length - 1
    | some d => Int.ofNat i + d
  if hiInt < 0 || loInt > hiInt then
    []
  else
    let lo : Nat := if loInt ≤ 0 then 0 else loInt.toNat
    let hi : Nat := min (vals.length - 1) hiInt.toNat
    if lo ≥ vals.length || lo > hi then []
    else (vals.drop lo).take (hi - lo + 1)

/-- Dialect-aware pairwise `GREATEST` (SQLite `MAX` propagates NULL; PostgreSQL skips NULL). -/
def evalGreatestPair (d : Dialect) (a b : Val) : Val :=
  match a, b with
  | .null, .null => .null
  | .null, v => match d with | .sqlite => .null | .postgres => v
  | v, .null => match d with | .sqlite => .null | .postgres => v
  | .int x, .int y => .int (max x y)
  | .str x, .str y => .str (if x ≥ y then x else y)
  | _, _ => .null

/-- Dialect-aware pairwise `LEAST` (SQLite `MIN` propagates NULL; PostgreSQL skips NULL). -/
def evalLeastPair (d : Dialect) (a b : Val) : Val :=
  match a, b with
  | .null, .null => .null
  | .null, v => match d with | .sqlite => .null | .postgres => v
  | v, .null => match d with | .sqlite => .null | .postgres => v
  | .int x, .int y => .int (min x y)
  | .str x, .str y => .str (if x ≤ y then x else y)
  | _, _ => .null

def evalGreatestList (d : Dialect) : List Val → Val
  | [] => .null
  | [v] => v
  | v :: rest => rest.foldl (evalGreatestPair d) v

def evalLeastList (d : Dialect) : List Val → Val
  | [] => .null
  | [v] => v
  | v :: rest => rest.foldl (evalLeastPair d) v

/-- Extended scalar functions (`ABS`, `TRIM`, `LTRIM`, `RTRIM`, `LEFT`, `RIGHT`, `SUBSTR`, `REPLACE`). -/
def evalAbs : Val → Val
  | .int n => .int (Int.ofNat n.natAbs)
  | _ => .null

private def isTrimSpace (c : Char) : Bool :=
  c == ' '

private def ltrimChars : List Char → List Char
  | [] => []
  | c :: cs => if isTrimSpace c then ltrimChars cs else c :: cs

private def rtrimChars (cs : List Char) : List Char :=
  (ltrimChars cs.reverse).reverse

def evalLTrim : Val → Val
  | .str s => .str (String.ofList (ltrimChars s.toList))
  | _ => .null

def evalRTrim : Val → Val
  | .str s => .str (String.ofList (rtrimChars s.toList))
  | _ => .null

def evalTrim : Val → Val
  | .str s => .str (String.ofList (rtrimChars (ltrimChars s.toList)))
  | _ => .null

def evalLeft (v : Val) (len : Int) : Val :=
  match v with
  | .str s =>
    if len ≤ 0 then .str ""
    else .str (String.ofList (s.toList.take len.toNat))
  | _ => .null

def evalRight (v : Val) (len : Int) : Val :=
  match v with
  | .str s =>
    if len ≤ 0 then .str ""
    else
      let cs := s.toList
      let k := len.toNat
      let dropN := if cs.length > k then cs.length - k else 0
      .str (String.ofList (cs.drop dropN))
  | _ => .null

/-- 1-based SQL `SUBSTR(s, pos[, len])`. -/
def evalSubstr (v : Val) (pos : Int) (lenOpt : Option Int) : Val :=
  match v with
  | .str s =>
    let cs := s.toList
    let startIdx : Nat := if pos ≤ 1 then 0 else (pos - 1).toNat
    let tail := cs.drop startIdx
    match lenOpt with
    | none => .str (String.ofList tail)
    | some l =>
      if l ≤ 0 then .str ""
      else .str (String.ofList (tail.take l.toNat))
  | _ => .null

private def replaceCharsAux (fuel : Nat) (needle repl hay : List Char) : List Char :=
  match fuel with
  | 0 => hay
  | fuel' + 1 =>
    match hay with
    | [] => []
    | c :: cs =>
      if !needle.isEmpty && Val.startsWithChars needle (c :: cs) then
        repl ++ replaceCharsAux fuel' needle repl ((c :: cs).drop needle.length)
      else
        c :: replaceCharsAux fuel' needle repl cs

def evalReplace (src needle repl : Val) : Val :=
  match src, needle, repl with
  | .str s, .str n, .str r =>
    if n.isEmpty then .str s
    else .str (String.ofList (replaceCharsAux (s.length + 1) n.toList r.toList s.toList))
  | _, _, _ => .null

/-! ### Foreign-Key Cascade Deletion Model -/

abbrev RowId := Nat

/-- Referential integrity over an entity graph: every edge `(child, parent)` whose child
survives in `nodes` must also have its parent in `nodes`. -/
def FkIntegrity (nodes : List RowId) (edges : List (RowId × RowId)) : Prop :=
  ∀ e ∈ edges, e.1 ∈ nodes → e.2 ∈ nodes

/-- Transitive `CASCADE` closure: given remaining `(child, parent)` FK edges and currently
marked `deleted` rows, repeatedly add every child referencing a deleted parent.
Terminates strictly because every recursive step removes at least one edge from `remaining`. -/
def cascadeExpand (remaining : List (RowId × RowId)) (deleted : List RowId) : List RowId :=
  let stepPred := fun (e : RowId × RowId) => deleted.contains e.2 && !(deleted.contains e.1)
  let newly := remaining.filter stepPred
  if hEmpty : newly.isEmpty then
    deleted
  else
    let rest := remaining.filter (fun e => !(stepPred e))
    have hLt : rest.length < remaining.length := by
      have hPart : (remaining.filter stepPred).length +
          (remaining.filter (fun e => !(stepPred e))).length = remaining.length := by
        clear hEmpty
        induction remaining with
        | nil => simp
        | cons x xs ih =>
          simp only [List.filter_cons]
          cases stepPred x <;> simp <;> omega
      have hPos : 0 < newly.length := by
        cases hN : newly with
        | nil => simp [hN] at hEmpty
        | cons _ _ => simp
      change (remaining.filter (fun e => !(stepPred e))).length < remaining.length
      have : newly.length = (remaining.filter stepPred).length := rfl
      omega
    cascadeExpand rest (deleted ++ newly.map Prod.fst)
termination_by remaining.length
decreasing_by exact hLt

def cascadeClosure (edges : List (RowId × RowId)) (roots : List RowId) : List RowId :=
  cascadeExpand edges roots

def applyCascadeDelete (nodes : List RowId) (edges : List (RowId × RowId)) (roots : List RowId) :
    List RowId :=
  let toDelete := cascadeClosure edges roots
  nodes.filter (fun n => !(toDelete.contains n))

/-- `SET_NULL` child update: preserves every child row and sets `fk = none` whenever the
referenced parent is in `delPks`. -/
def applySetNullDelete (delPks : List RowId) (children : List (RowId × Option RowId)) :
    List (RowId × Option RowId) :=
  children.map (fun (cid, fk) =>
    match fk with
    | some pid => if delPks.contains pid then (cid, none) else (cid, some pid)
    | none => (cid, none))

/-- `PROTECT` guard: returns `true` (blocked / raises `ProtectedError`) iff at least one
child row references a parent in `delPks`. -/
def protectCheck (delPks : List RowId) (children : List (RowId × Option RowId)) : Bool :=
  children.any (fun p =>
    match p.2 with
    | some pid => delPks.contains pid
    | none => false)

/-- `RESTRICT` guard: returns `true` (blocked / raises `RestrictedError`) iff at least one
child row references a parent in `delPks` AND that child is NOT itself deleted by `CASCADE`. -/
def restrictCheck
    (delPks : List RowId) (cascadedChildPks : List RowId)
    (children : List (RowId × Option RowId)) : Bool :=
  children.any (fun p =>
    match p.2 with
    | some pid => delPks.contains pid && !(cascadedChildPks.contains p.1)
    | none => false)

/-! ### Window Functions and Cascade Deletion Router -/

structure WindowsCascadeRouteRequest where
  supportedVendor : Bool
  concreteNonProxyGraph : Bool
  supportedWindowOrFuncOnly : Bool
  backendSupportsWindowFeatures : Bool
  noWindowInFilterOrWrite : Bool
  noDeleteSignalsInGraph : Bool
  noGenericRelationsInGraph : Bool
  supportedOnDeleteActionsOnly : Bool
  noNonNullableCycle : Bool
  deriving DecidableEq, Repr

inductive WindowsCascadeRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeWindowsCascade (req : WindowsCascadeRouteRequest) : WindowsCascadeRouteDecision :=
  if req.supportedVendor &&
     req.concreteNonProxyGraph &&
     req.supportedWindowOrFuncOnly &&
     req.backendSupportsWindowFeatures &&
     req.noWindowInFilterOrWrite &&
     req.noDeleteSignalsInGraph &&
     req.noGenericRelationsInGraph &&
     req.supportedOnDeleteActionsOnly &&
     req.noNonNullableCycle then
    .native
  else
    .fallbackDjango

end Stochelo
