namespace Manouche

inductive TriBool where
  | t
  | f
  | u
  deriving DecidableEq, Repr

namespace TriBool

def ofBool : Bool → TriBool
  | true => .t
  | false => .f

def isTrue : TriBool → Bool
  | .t => true
  | .f => false
  | .u => false

def not : TriBool → TriBool
  | .t => .f
  | .f => .t
  | .u => .u

def and : TriBool → TriBool → TriBool
  | .f, _ => .f
  | _, .f => .f
  | .t, .t => .t
  | _, _ => .u

def or : TriBool → TriBool → TriBool
  | .t, _ => .t
  | _, .t => .t
  | .f, .f => .f
  | _, _ => .u

end TriBool

inductive Val where
  | null
  | int (n : Int)
  | str (s : String)
  | bool (b : Bool)
  deriving DecidableEq, Repr

namespace Val

def isNull : Val → Bool
  | .null => true
  | _ => false

def cmpNonNull : Val → Val → Option Ordering
  | .int a, .int b => some (compare a b)
  | .str a, .str b => some (compare a b)
  | .bool a, .bool b => some (compare a b)
  | _, _ => none

def sqlEq : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | a, b => TriBool.ofBool (decide (a = b))

def sqlLt : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | a, b =>
    match cmpNonNull a b with
    | some .lt => .t
    | some _ => .f
    | none => .f

def sqlLte : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | a, b =>
    match cmpNonNull a b with
    | some .lt => .t
    | some .eq => .t
    | some .gt => .f
    | none => .f

def sqlGt : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | a, b =>
    match cmpNonNull a b with
    | some .gt => .t
    | some _ => .f
    | none => .f

def sqlGte : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | a, b =>
    match cmpNonNull a b with
    | some .gt => .t
    | some .eq => .t
    | some .lt => .f
    | none => .f

def toLowerAsciiChar (c : Char) : Char :=
  if 'A' ≤ c ∧ c ≤ 'Z' then Char.ofNat (c.toNat + 32) else c

def toLowerAscii (s : String) : String :=
  String.ofList (s.toList.map toLowerAsciiChar)

def startsWithChars : List Char → List Char → Bool
  | [], _ => true
  | _ :: _, [] => false
  | p :: ps, s :: ss => p == s && startsWithChars ps ss

def containsChars : List Char → List Char → Bool
  | needle, hay =>
    if startsWithChars needle hay then true
    else match hay with
      | [] => false
      | _ :: rest => containsChars needle rest

def endsWithChars (needle hay : List Char) : Bool :=
  startsWithChars needle.reverse hay.reverse

def sqlStrContains (caseSensitive : Bool) (hay needle : Val) : TriBool :=
  match hay, needle with
  | .null, _ => .u
  | _, .null => .u
  | .str h, .str n =>
    let h' := if caseSensitive then h else toLowerAscii h
    let n' := if caseSensitive then n else toLowerAscii n
    TriBool.ofBool (containsChars n'.toList h'.toList)
  | _, _ => .f

def sqlStrStartsWith (caseSensitive : Bool) (hay needle : Val) : TriBool :=
  match hay, needle with
  | .null, _ => .u
  | _, .null => .u
  | .str h, .str n =>
    let h' := if caseSensitive then h else toLowerAscii h
    let n' := if caseSensitive then n else toLowerAscii n
    TriBool.ofBool (startsWithChars n'.toList h'.toList)
  | _, _ => .f

def sqlStrEndsWith (caseSensitive : Bool) (hay needle : Val) : TriBool :=
  match hay, needle with
  | .null, _ => .u
  | _, .null => .u
  | .str h, .str n =>
    let h' := if caseSensitive then h else toLowerAscii h
    let n' := if caseSensitive then n else toLowerAscii n
    TriBool.ofBool (endsWithChars n'.toList h'.toList)
  | _, _ => .f

def sqlIExact : Val → Val → TriBool
  | .null, _ => .u
  | _, .null => .u
  | .str h, .str n => TriBool.ofBool (toLowerAscii h == toLowerAscii n)
  | _, _ => .f

def sqlInList (lhs : Val) (vals : List Val) : TriBool :=
  let nonNulls := vals.filter (fun v => !v.isNull)
  match nonNulls with
  | [] => .f
  | _ =>
    match lhs with
    | .null => .u
    | _ => TriBool.ofBool (nonNulls.any (fun v => decide (lhs = v)))

def sqlBetween (lhs lo hi : Val) : TriBool :=
  TriBool.and (sqlGte lhs lo) (sqlLte lhs hi)

end Val

structure ColumnSchema where
  name : String
  nullable : Bool
  deriving DecidableEq, Repr

structure TableSchema where
  table : String
  columns : List ColumnSchema
  deriving DecidableEq, Repr

namespace TableSchema

def isNullable (schema : TableSchema) (col : String) : Bool :=
  match schema.columns.find? (fun c => c.name == col) with
  | some c => c.nullable
  | none => true

end TableSchema

abbrev Row := String → Val

def RowWellTyped (schema : TableSchema) (row : Row) : Prop :=
  ∀ col, schema.isNullable col = false → row col ≠ .null

inductive Lookup where
  | exact (v : Val)
  | iexact (s : String)
  | gt (v : Val)
  | gte (v : Val)
  | lt (v : Val)
  | lte (v : Val)
  | inList (vals : List Val)
  | isNull (flag : Bool)
  | range (lo hi : Val)
  | contains (s : String)
  | icontains (s : String)
  | startswith (s : String)
  | istartswith (s : String)
  | endswith (s : String)
  | iendswith (s : String)
  deriving DecidableEq, Repr

def LookupWellFormed : Lookup → Prop
  | .exact _ => True
  | .iexact _ => True
  | .gt v => v ≠ .null
  | .gte v => v ≠ .null
  | .lt v => v ≠ .null
  | .lte v => v ≠ .null
  | .inList _ => True
  | .isNull _ => True
  | .range lo hi => lo ≠ .null ∧ hi ≠ .null
  | .contains _ => True
  | .icontains _ => True
  | .startswith _ => True
  | .istartswith _ => True
  | .endswith _ => True
  | .iendswith _ => True

inductive FilterNode where
  | atom (col : String) (lookup : Lookup)
  | and (left right : FilterNode)
  | or (left right : FilterNode)
  | not (inner : FilterNode)
  | alwaysTrue
  | alwaysFalse
  deriving DecidableEq, Repr

def FilterWellFormed : FilterNode → Prop
  | .atom _ lk => LookupWellFormed lk
  | .and l r => FilterWellFormed l ∧ FilterWellFormed r
  | .or l r => FilterWellFormed l ∧ FilterWellFormed r
  | .not inner => FilterWellFormed inner
  | .alwaysTrue => True
  | .alwaysFalse => True

def evalLookupTri (rowVal : Val) : Lookup → TriBool
  | .exact .null => TriBool.ofBool rowVal.isNull
  | .exact v => Val.sqlEq rowVal v
  | .iexact s => Val.sqlIExact rowVal (.str s)
  | .gt v => Val.sqlGt rowVal v
  | .gte v => Val.sqlGte rowVal v
  | .lt v => Val.sqlLt rowVal v
  | .lte v => Val.sqlLte rowVal v
  | .inList vals => Val.sqlInList rowVal vals
  | .isNull true => TriBool.ofBool rowVal.isNull
  | .isNull false => TriBool.ofBool (!rowVal.isNull)
  | .range lo hi => Val.sqlBetween rowVal lo hi
  | .contains s => Val.sqlStrContains true rowVal (.str s)
  | .icontains s => Val.sqlStrContains false rowVal (.str s)
  | .startswith s => Val.sqlStrStartsWith true rowVal (.str s)
  | .istartswith s => Val.sqlStrStartsWith false rowVal (.str s)
  | .endswith s => Val.sqlStrEndsWith true rowVal (.str s)
  | .iendswith s => Val.sqlStrEndsWith false rowVal (.str s)

def evalFilterDjango : FilterNode → Row → Bool
  | .atom col lk, row => (evalLookupTri (row col) lk).isTrue
  | .and l r, row => evalFilterDjango l row && evalFilterDjango r row
  | .or l r, row => evalFilterDjango l row || evalFilterDjango r row
  | .not inner, row => !(evalFilterDjango inner row)
  | .alwaysTrue, _ => true
  | .alwaysFalse, _ => false

structure SliceSpec where
  start : Nat := 0
  stop : Option Nat := none
  deriving DecidableEq, Repr

namespace SliceSpec

def compose (outer inner : SliceSpec) : SliceSpec :=
  let newStart :=
    match outer.stop with
    | some oStop => min oStop (outer.start + inner.start)
    | none => outer.start + inner.start
  let newStop :=
    match outer.stop, inner.stop with
    | some oStop, some iStop => some (min oStop (outer.start + iStop))
    | some oStop, none => some oStop
    | none, some iStop => some (outer.start + iStop)
    | none, none => none
  { start := newStart, stop := newStop }

def limit (s : SliceSpec) : Option Nat :=
  match s.stop with
  | none => none
  | some stop => some (stop - s.start)

def isEmpty (s : SliceSpec) : Bool :=
  match s.stop with
  | some stop => stop ≤ s.start
  | none => false

end SliceSpec

def applySlice {α : Type} (s : SliceSpec) (xs : List α) : List α :=
  let dropped := xs.drop s.start
  match s.stop with
  | none => dropped
  | some stop => dropped.take (stop - s.start)

structure OrderTerm where
  col : String
  descending : Bool := false
  deriving DecidableEq, Repr

structure QueryIr where
  schema : TableSchema
  selectCols : List String
  filter : FilterNode := .alwaysTrue
  orderBy : List OrderTerm := []
  slice : SliceSpec := {}
  deriving DecidableEq, Repr

end Manouche
