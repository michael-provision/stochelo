import Stochelo.Semantics
import Stochelo.Compiler

namespace Stochelo

/-!
# Formal Semantics: Date/Time Extracts, JSON Path Traversal, Concrete MTI Joins,
# Chunked Iterator Streaming, `ExpressionWrapper(Q(...))`, and SQLite Decimal `HAVING`

Executable specifications for:
- Nullable date/time component extraction (`extractYear`, `extractMonth`, `extractDay`,
  `extractHour`, `extractMinute`, `extractSecond`, `truncDate`)
- JSON value algebra and path traversal (`evalJsonStep`, `evalJsonPath`, `evalJsonHasKey`,
  `evalJsonIsNull`, `evalJsonExact`)
- Concrete Multi-Table Inheritance (MTI) auto-parent `INNER JOIN`
- `iterator(chunk_size)` streaming chunk partition (`chunkList`)
- `ExpressionWrapper(Q(...))` boolean coercion over SQL 3VL
- Scaled decimal `HAVING` comparison order preservation
- Extended coverage routing predicate
-/

/-! ### 1. Date / Time Component Extraction -/

structure DateVal where
  year : Int
  month : Nat
  day : Nat
  deriving DecidableEq, Repr

structure DateTimeVal where
  year : Int
  month : Nat
  day : Nat
  hour : Nat
  minute : Nat
  second : Nat
  deriving DecidableEq, Repr

def ValidDate (d : DateVal) : Prop :=
  1 ≤ d.month ∧ d.month ≤ 12 ∧ 1 ≤ d.day ∧ d.day ≤ 31

def ValidDateTime (dt : DateTimeVal) : Prop :=
  1 ≤ dt.month ∧ dt.month ≤ 12 ∧
  1 ≤ dt.day ∧ dt.day ≤ 31 ∧
  dt.hour ≤ 23 ∧ dt.minute ≤ 59 ∧ dt.second ≤ 59

def extractYear : Option DateTimeVal → Option Int
  | none => none
  | some dt => some dt.year

def extractMonth : Option DateTimeVal → Option Nat
  | none => none
  | some dt => some dt.month

def extractDay : Option DateTimeVal → Option Nat
  | none => none
  | some dt => some dt.day

def extractHour : Option DateTimeVal → Option Nat
  | none => none
  | some dt => some dt.hour

def extractMinute : Option DateTimeVal → Option Nat
  | none => none
  | some dt => some dt.minute

def extractSecond : Option DateTimeVal → Option Nat
  | none => none
  | some dt => some dt.second

def truncDate : Option DateTimeVal → Option DateVal
  | none => none
  | some dt => some { year := dt.year, month := dt.month, day := dt.day }

/-! ### 2. JSONField Path Traversal & Null Semantics -/

inductive JsonVal where
  | jNull
  | jBool (b : Bool)
  | jInt (n : Int)
  | jStr (s : String)
  | jArr (items : List JsonVal)
  | jObj (entries : List (String × JsonVal))
  deriving Repr

inductive JsonStep where
  | key (name : String)
  | idx (i : Nat)
  deriving DecidableEq, Repr

def lookupObjKey : String → List (String × JsonVal) → Option JsonVal
  | _, [] => none
  | k, (k', v) :: rest => if k == k' then some v else lookupObjKey k rest

def evalJsonStep (step : JsonStep) (v : JsonVal) : Option JsonVal :=
  match step, v with
  | .key k, .jObj entries => lookupObjKey k entries
  | .idx i, .jArr items => items[i]?
  | _, _ => none

def evalJsonPath : List JsonStep → JsonVal → Option JsonVal
  | [], v => some v
  | step :: rest, v => (evalJsonStep step v).bind (evalJsonPath rest)

def evalJsonHasKey (k : String) (v : JsonVal) : Bool :=
  match evalJsonStep (.key k) v with
  | some _ => true
  | none => false

/-- Django JSONField `payload__path__isnull=True` semantics:
returns `true` iff the column is SQL `NULL` (`none`) OR the path does not exist (`none`).
A present key whose JSON value is JSON `null` (`some .jNull`) evaluates `isnull=False`! -/
def evalJsonPathIsNull (path : List JsonStep) (col : Option JsonVal) : Bool :=
  match col.bind (evalJsonPath path) with
  | none => true
  | some _ => false

/-- Django JSONField `payload__path=None` (JSON `null` exact match):
matches iff the column is non-NULL AND the path exists with JSON value `.jNull`. -/
def evalJsonPathExactNull (path : List JsonStep) (col : Option JsonVal) : Bool :=
  match col.bind (evalJsonPath path) with
  | some .jNull => true
  | _ => false

def jsonValEq : JsonVal → JsonVal → Bool
  | .jNull, .jNull => true
  | .jBool a, .jBool b => a == b
  | .jInt a, .jInt b => a == b
  | .jStr a, .jStr b => a == b
  | .jArr xs, .jArr ys => jsonListEq xs ys
  | .jObj xs, .jObj ys => jsonEntriesEq xs ys
  | _, _ => false
where
  jsonListEq : List JsonVal → List JsonVal → Bool
    | [], [] => true
    | x :: xs, y :: ys => jsonValEq x y && jsonListEq xs ys
    | _, _ => false
  jsonEntriesEq : List (String × JsonVal) → List (String × JsonVal) → Bool
    | [], [] => true
    | (kx, vx) :: xs, (ky, vy) :: ys => (kx == ky) && jsonValEq vx vy && jsonEntriesEq xs ys
    | _, _ => false

def evalJsonPathExact (path : List JsonStep) (target : JsonVal) (col : Option JsonVal) : Bool :=
  match col.bind (evalJsonPath path) with
  | some v => jsonValEq v target
  | none => false

/-! ### 3. Concrete Multi-Table Inheritance (MTI) Auto-Parent INNER JOIN -/

structure MtiParentRow where
  pk : Nat
  parentVals : List (String × Val)
  deriving DecidableEq, Repr

structure MtiChildRow where
  parentPtr : Nat
  childVals : List (String × Val)
  deriving DecidableEq, Repr

def mtiInnerJoin (parents : List MtiParentRow) (children : List MtiChildRow) :
    List (MtiChildRow × MtiParentRow) :=
  children.flatMap (fun c =>
    (parents.filter (fun p => p.pk == c.parentPtr)).map (fun p => (c, p)))

/-- Every child row references exactly one parent row in `parents` (PK uniqueness + FK integrity). -/
def MtiValidChain (parents : List MtiParentRow) (children : List MtiChildRow) : Prop :=
  ∀ c ∈ children, ∃ p, parents.filter (fun r => r.pk == c.parentPtr) = [p]

def mtiMergedRow (pair : MtiChildRow × MtiParentRow) : List (String × Val) :=
  pair.2.parentVals ++ pair.1.childVals

/-! ### 4. Streaming `iterator(chunk_size)` Partition -/

def iterChunkList {α : Type} (k : Nat) (xs : List α) : List (List α) :=
  if hk : k = 0 then
    []
  else
    match xs with
    | [] => []
    | x :: xs' =>
      let head := (x :: xs').take k
      let tail := (x :: xs').drop k
      have hDrop : tail.length < (x :: xs').length := by
        simp only [tail, List.length_drop, List.length_cons]
        omega
      head :: iterChunkList k tail
termination_by xs.length
decreasing_by exact hDrop

/-! ### 5. `ExpressionWrapper(Q(...), output_field=BooleanField())` Coercion -/

def triBoolToOptBool : TriBool → Option Bool
  | .t => some true
  | .f => some false
  | .u => none

def evalBoolWrapper (schema : TableSchema) (node : FilterNode) (row : Row) : Option Bool :=
  triBoolToOptBool (evalSqlExpr (compileFilter schema false node) row)

def evalBoolWrapperStrict (schema : TableSchema) (node : FilterNode) (row : Row) : Option Bool :=
  triBoolToOptBool (evalSqlExpr (compileFilter schema true node) row)

/-! ### 6. Scaled Decimal Numeric Comparison (SQLite `HAVING CAST(... AS NUMERIC)`) -/

def scalePow10 (scale : Nat) : Int :=
  Int.ofNat (10 ^ scale)

/-! ### 7. Extended Coverage Router -/

structure CoverageExtRouteRequest where
  supportedVendor : Bool
  validSchemaOrLinearMti : Bool
  readOnlyIfMti : Bool
  dateTimeTzSafe : Bool
  supportedLookupOrExpr : Bool
  positiveChunkSizeIfIterator : Bool
  prefetchHasChunkSizeIfIterator : Bool
  standardModelHydration : Bool
  deriving DecidableEq, Repr

inductive CoverageExtRouteDecision where
  | native
  | fallbackDjango
  deriving DecidableEq, Repr

def routeCoverageExt (req : CoverageExtRouteRequest) : CoverageExtRouteDecision :=
  if req.supportedVendor &&
     req.validSchemaOrLinearMti &&
     req.readOnlyIfMti &&
     req.dateTimeTzSafe &&
     req.supportedLookupOrExpr &&
     req.positiveChunkSizeIfIterator &&
     req.prefetchHasChunkSizeIfIterator &&
     req.standardModelHydration then
    .native
  else
    .fallbackDjango

end Stochelo
