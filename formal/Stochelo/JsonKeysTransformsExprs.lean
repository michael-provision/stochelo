import Stochelo.CoverageExt

namespace Stochelo

/-!
# PR 13 Formal Semantics: JSON `has_keys` / `has_any_keys`, Chained Transform Lookups,
# `Now()`, `Trunc*`, and Text/Math Functions

Executable specifications for:
- JSON `has_keys` (conjunction) and `has_any_keys` (disjunction) across PostgreSQL 3VL
  and SQLite `JSON_TYPE(...) IS NOT NULL` compilation, including `NULL`, non-object,
  empty-list, and guarded 3VL negation semantics.
- Strict transform composition (`col__t1__t2__op`) and guarded 3VL negation soundness.
- Strict SQL `NULL` propagation for `LTrim`, `RTrim`, `Reverse`, `Repeat`, `StrIndex`,
  `Mod`, and `Power`.
- `Now()` statement-level determinism and non-nullability.
- `Trunc*` date/time truncation (`year`, `quarter`, `month`, `day`, `hour`, `minute`, `second`)
  validity preservation and idempotence.
-/

/-! ### 1. JSONField `has_keys` and `has_any_keys` -/

def evalJsonHasKeys (ks : List String) : Option JsonVal → TriBool
  | none => .u
  | some v => TriBool.ofBool (ks.all (fun k => evalJsonHasKey k v))

def evalJsonHasAnyKeys (ks : List String) : Option JsonVal → TriBool
  | none => .u
  | some v => TriBool.ofBool (ks.any (fun k => evalJsonHasKey k v))

def evalJsonHasKeysSqlite (ks : List String) : Option JsonVal → Bool
  | none => false
  | some v => ks.all (fun k => evalJsonHasKey k v)

def evalJsonHasAnyKeysSqlite (ks : List String) : Option JsonVal → Bool
  | none => false
  | some v => ks.any (fun k => evalJsonHasKey k v)

def evalJsonHasKeysNegated (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not (TriBool.and (evalJsonHasKeys ks doc) (TriBool.ofBool doc.isSome))

def evalJsonHasAnyKeysNegated (ks : List String) (doc : Option JsonVal) : TriBool :=
  TriBool.not (TriBool.and (evalJsonHasAnyKeys ks doc) (TriBool.ofBool doc.isSome))

def isJsonObject : JsonVal → Bool
  | .jObj _ => true
  | _ => false

/-! ### 2. Strict Transform Composition and 3VL Negation -/

def applyStrictTransform {α β : Type} (f : α → β) : Option α → Option β
  | none => none
  | some x => some (f x)

def evalStrictPred {β : Type} (p : β → Bool) : Option β → TriBool
  | none => .u
  | some y => TriBool.ofBool (p y)

def evalGuardedNegTransform {α β : Type} (f : α → β) (p : β → Bool) (x : Option α) : TriBool :=
  let transformed := applyStrictTransform f x
  TriBool.not (TriBool.and (evalStrictPred p transformed) (TriBool.ofBool transformed.isSome))

def evalDjangoNegTransform {α β : Type} (f : α → β) (p : β → Bool) (x : Option α) : Bool :=
  match x with
  | none => true
  | some a => !(p (f a))

/-! ### 3. Text and Math Functions NULL Propagation -/

def trimLeftChars : List Char → List Char
  | [] => []
  | c :: cs => if c == ' ' then trimLeftChars cs else c :: cs

def ltrimStr (s : String) : String :=
  String.ofList (trimLeftChars s.toList)

def rtrimStr (s : String) : String :=
  String.ofList (trimLeftChars s.toList.reverse).reverse

def reverseStr (s : String) : String :=
  String.ofList s.toList.reverse

def repeatStr (s : String) : Nat → String
  | 0 => ""
  | n + 1 => s ++ repeatStr s n

def evalLTrimOpt : Option String → Option String
  | none => none
  | some s => some (ltrimStr s)

def evalRTrimOpt : Option String → Option String
  | none => none
  | some s => some (rtrimStr s)

def evalReverse : Option String → Option String
  | none => none
  | some s => some (reverseStr s)

def evalRepeat : Option String → Option Nat → Option String
  | some s, some n => some (repeatStr s n)
  | _, _ => none

def evalStrIndex (strIndexFn : String → String → Nat) : Option String → Option String → Option Nat
  | some s, some sub => some (strIndexFn s sub)
  | _, _ => none

def evalMod : Option Int → Option Int → Option Int
  | some a, some b => if b == 0 then none else some (a % b)
  | _, _ => none

def evalPower : Option Int → Option Nat → Option Int
  | some a, some n => some (a ^ n)
  | _, _ => none

/-! ### 4. `Now()` Statement Determinism and `Trunc*` Idempotence -/

structure StatementEnv where
  stmtNow : DateTimeVal
  deriving DecidableEq, Repr

def evalNow (env : StatementEnv) (_row : Row) : Option DateTimeVal :=
  some env.stmtNow

inductive TruncKind where
  | year
  | quarter
  | month
  | day
  | hour
  | minute
  | second
  deriving DecidableEq, Repr

def truncQuarterMonth (m : Nat) : Nat :=
  m - (m - 1) % 3

def truncDateTimeVal (k : TruncKind) (dt : DateTimeVal) : DateTimeVal :=
  match k with
  | .year => { year := dt.year, month := 1, day := 1, hour := 0, minute := 0, second := 0 }
  | .quarter =>
    { year := dt.year, month := truncQuarterMonth dt.month, day := 1, hour := 0, minute := 0, second := 0 }
  | .month => { year := dt.year, month := dt.month, day := 1, hour := 0, minute := 0, second := 0 }
  | .day => { year := dt.year, month := dt.month, day := dt.day, hour := 0, minute := 0, second := 0 }
  | .hour => { year := dt.year, month := dt.month, day := dt.day, hour := dt.hour, minute := 0, second := 0 }
  | .minute =>
    { year := dt.year, month := dt.month, day := dt.day, hour := dt.hour, minute := dt.minute, second := 0 }
  | .second => dt

def evalTrunc (k : TruncKind) : Option DateTimeVal → Option DateTimeVal
  | none => none
  | some dt => some (truncDateTimeVal k dt)

end Stochelo
