namespace Stochelo.Wave16FastPrefetch

/-!
# Wave 16 Rust Fast Prefetch & Native `QuerySet.explain()` Specification

Executable models for Wave 16 Branch 4:
1. Order-preserving unique non-null attribute extraction (`extractUniqueNonNull`).
2. Rust reverse-FK bucket grouping and per-parent attachment (`groupReverseFk`,
   `attachReverseFk`) preserving exact child order and total child conservation.
3. Forward-FK and reverse-O2O single-target lookup attachment (`indexFirstSeen`,
   `attachForwardFkOne`, `attachReverseO2oOne`), including `None` sentinel caching
   and `to_attr` isolation.
4. M2M pair-table bucketing (`groupM2mPairs`, `attachM2m`) preserving through-row
   order and duplicate-pair multiplicity.
5. Native `QuerySet.explain()` compilation (`compileExplain`, `validateExplainOptions`)
   preserving the underlying compiled SQL and parameter tuple unchanged while
   honoring empty-result-set short-circuits and option-name validation.
-/

/-! ### Part 1: Unique Non-Null Attribute Extraction -/

def extractUniqueStep [BEq α] (acc : List α) : Option α → List α
  | none => acc
  | some k => if acc.contains k then acc else acc ++ [k]

def extractUniqueNonNull [BEq α] (vals : List (Option α)) : List α :=
  vals.foldl extractUniqueStep []

/-! ### Part 2: Reverse-FK Bucket Grouping and Attachment -/

structure ChildRow (K V : Type) where
  fk : Option K
  val : V
  deriving DecidableEq, Repr

structure ParentRow (K : Type) where
  pk : Option K
  deriving DecidableEq, Repr

abbrev BucketMap (K V : Type) := List (K × List V)

def bucketInsert [BEq K] (m : BucketMap K V) (k : K) (v : V) : BucketMap K V :=
  match m with
  | [] => [(k, [v])]
  | (k', vs) :: rest =>
    if k' == k then (k', vs ++ [v]) :: rest
    else (k', vs) :: bucketInsert rest k v

def bucketLookup [BEq K] (m : BucketMap K V) (k : K) : List V :=
  match m with
  | [] => []
  | (k', vs) :: rest =>
    if k' == k then vs
    else bucketLookup rest k

def groupReverseFkStep [BEq K] (m : BucketMap K V) (c : ChildRow K V) : BucketMap K V :=
  match c.fk with
  | none => m
  | some k => bucketInsert m k c.val

def groupReverseFk [BEq K] (children : List (ChildRow K V)) : BucketMap K V :=
  children.foldl groupReverseFkStep []

def attachReverseFk [BEq K] (parents : List (ParentRow K)) (children : List (ChildRow K V)) :
    List (List V) :=
  let buckets := groupReverseFk children
  parents.map fun p =>
    match p.pk with
    | none => []
    | some k => bucketLookup buckets k

/-! ### Part 3: Forward-FK and Reverse-O2O Attachment -/

def indexFirstSeenStep [BEq K] (m : List (K × V)) (entry : Option K × V) : List (K × V) :=
  match entry.1 with
  | none => m
  | some k =>
    if m.any (fun kv => kv.1 == k) then m
    else m ++ [(k, entry.2)]

def indexFirstSeen [BEq K] (items : List (Option K × V)) : List (K × V) :=
  items.foldl indexFirstSeenStep []

def lookupIndexed [BEq K] (m : List (K × V)) (k : K) : Option V :=
  match m with
  | [] => none
  | (k', v) :: rest =>
    if k' == k then some v
    else lookupIndexed rest k

structure AttachTargetState (V : Type) where
  fieldsCache : Option (Option V)
  toAttrVal : Option (Option V)
  deriving DecidableEq, Repr

def attachForwardFkOne [BEq K] (index : List (K × V)) (parentFk : Option K) (useToAttr : Bool) :
    AttachTargetState V :=
  let resolved :=
    match parentFk with
    | none => none
    | some k => lookupIndexed index k
  if useToAttr then
    { fieldsCache := none, toAttrVal := some resolved }
  else
    { fieldsCache := some resolved, toAttrVal := none }

def attachReverseO2oOne [BEq K] (index : List (K × V)) (parentPk : Option K) (useToAttr : Bool) :
    AttachTargetState V :=
  attachForwardFkOne index parentPk useToAttr

/-! ### Part 4: M2M Pair-Table Bucketing -/

def groupM2mPairsStep [BEq PK] [BEq CK]
    (childIdx : List (CK × V))
    (m : BucketMap PK V)
    (pair : Option PK × Option CK) : BucketMap PK V :=
  match pair.1, pair.2 with
  | some pid, some cid =>
    match lookupIndexed childIdx cid with
    | none => m
    | some child => bucketInsert m pid child
  | _, _ => m

def groupM2mPairs [BEq PK] [BEq CK]
    (children : List (Option CK × V))
    (pairRows : List (Option PK × Option CK)) : BucketMap PK V :=
  let childIdx := indexFirstSeen children
  pairRows.foldl (groupM2mPairsStep childIdx) []

def attachM2m [BEq PK] [BEq CK]
    (parents : List (ParentRow PK))
    (children : List (Option CK × V))
    (pairRows : List (Option PK × Option CK)) : List (List V) :=
  let buckets := groupM2mPairs children pairRows
  parents.map fun p =>
    match p.pk with
    | none => []
    | some pid => bucketLookup buckets pid

/-! ### Part 5: Native `QuerySet.explain()` Compilation -/

structure CompiledSql (P : Type) where
  emptyResultSet : Bool
  sql : String
  params : List P
  deriving DecidableEq, Repr

structure ExplainPlan (P : Type) where
  sql : String
  params : List P
  deriving DecidableEq, Repr

def hasDoubleHyphenChars : List Char → Bool
  | '-' :: '-' :: _ => true
  | _ :: rest => hasDoubleHyphenChars rest
  | [] => false

def isValidExplainOptionChar (c : Char) : Bool :=
  c.isAlphanum || c == '_' || c == '-'

def isValidExplainOptionName (name : String) : Bool :=
  let chars := name.toList
  !chars.isEmpty && chars.all isValidExplainOptionChar && !hasDoubleHyphenChars chars

def validateExplainOptions (optionNames : List String) : Bool :=
  optionNames.all isValidExplainOptionName

def compileExplain (explainPrefix : String) (base : CompiledSql P) : Option (ExplainPlan P) :=
  if base.emptyResultSet then
    none
  else
    some { sql := explainPrefix ++ " " ++ base.sql, params := base.params }

def compileExplainValidated (explainPrefix : String) (optionNames : List String)
    (base : CompiledSql P) : Option (Option (ExplainPlan P)) :=
  if validateExplainOptions optionNames then
    some (compileExplain explainPrefix base)
  else
    none

end Stochelo.Wave16FastPrefetch
