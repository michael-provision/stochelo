namespace Stochelo.Wave8ArrayPrefetch

/-!
# Wave 8 Formal Specification: PostgreSQL 1D Array Codec, JSON Container `db_default`, and Custom `Prefetch`

Pure executable models for:
1. PostgreSQL 1D binary array framing (`COERCE_ARRAY`, NULL arrays, empty arrays, nullable elements,
   multi-dim rejection, and OID injectivity across all 10 standard scalar array types).
2. `JSONField` container `db_default` omission, post-commit hydration, `IntegrityError` /
   `ignore_conflicts` sentinel preservation, custom decoder exclusion, and fresh container
   allocation (zero shared mutable alias across hydrated instances).
3. Custom `Prefetch(queryset=..., to_attr=...)` relation grouping, custom ordering preservation,
   deferred FK column augmentation (`.only(...)` and `.defer(...)`), cached-instance skipping,
   distinct `to_attr` key separation, and empty-input invariance.
-/

/-! ### 1. PostgreSQL 1D Array Direct-Wire Codec & Routing -/

/-- All 10 PostgreSQL 1D array element kinds supported on the direct Rust wire path. -/
inductive PgArrayElemKind where
  | int2
  | int4
  | int8
  | text
  | varchar
  | bpchar
  | bool
  | float4
  | float8
  | uuid
  deriving DecidableEq, Repr

/-- PostgreSQL scalar element OID (`pg_type.oid`) for each supported `ArrayField` base kind. -/
def pgArrayElemOid : PgArrayElemKind → Nat
  | .int2 => 21
  | .int4 => 23
  | .int8 => 20
  | .text => 25
  | .varchar => 1043
  | .bpchar => 1042
  | .bool => 16
  | .float4 => 700
  | .float8 => 701
  | .uuid => 2950

/-- PostgreSQL 1D array OID (`pg_type.typarray`) for each supported `ArrayField` base kind. -/
def pgArrayOid : PgArrayElemKind → Nat
  | .int2 => 1005
  | .int4 => 1007
  | .int8 => 1016
  | .text => 1009
  | .varchar => 1015
  | .bpchar => 1014
  | .bool => 1000
  | .float4 => 1021
  | .float8 => 1022
  | .uuid => 2951

/-- Abstract PostgreSQL binary array wire payload mirroring `encode_pg_binary_array_1d` and
`decode_pg_binary_array_1d` in `src/wire_exec.rs`. -/
inductive PgArrayWireFrame where
  | empty (elemOid : Nat)
  | oneDim
      (hasNull : Bool)
      (elemOid : Nat)
      (dimLen : Nat)
      (lbound : Int)
      (items : List (Option (List UInt8)))
  | multiDim (ndim : Nat)
  deriving DecidableEq, Repr

/-- Encode a nullable 1D array value (`none` = SQL `NULL`, `some []` = 0-dim PG empty array,
`some (x :: xs)` = 1D PG array with `has_null` bit and 1-based lower bound). -/
def encodePgArray1D
    (elemOid : Nat) (val : Option (List (Option (List UInt8)))) : Option PgArrayWireFrame :=
  match val with
  | none => none
  | some [] => some (.empty elemOid)
  | some (x :: xs) =>
    let elems := x :: xs
    some (.oneDim (elems.any Option.isNone) elemOid elems.length 1 elems)

/-- Decode a nullable PostgreSQL binary array wire frame back into a nullable 1D element list.
Returns `none` on malformed lengths or multi-dimensional (`ndim >= 2`) arrays so direct-wire
execution falls back cleanly. -/
def decodePgArray1D :
    Option PgArrayWireFrame → Option (Option (List (Option (List UInt8))))
  | none => some none
  | some (.empty _) => some (some [])
  | some (.oneDim _ _ dimLen _ items) =>
    if dimLen == items.length then
      some (some items)
    else
      none
  | some (.multiDim _) => none

/-- Wire coercion tag distinguishing standard 1D `ArrayField` (`coerceArray`) from plain /
custom fields (`coerceNone`). -/
inductive ArrayWireCoercion where
  | coerceNone
  | coerceArray
  deriving DecidableEq, Repr

/-- Metadata determining whether a model field routes to direct-wire 1D array decoding. -/
structure ArrayFieldWireMeta where
  isDjangoArrayField : Bool
  isSupportedScalarBase : Bool
  hasCustomConverter : Bool
  isPostgres : Bool
  deriving DecidableEq, Repr

/-- Mirror of `_field_wire_coercion` for PostgreSQL `ArrayField` columns. -/
def selectArrayWireCoercion (m : ArrayFieldWireMeta) : ArrayWireCoercion :=
  if m.isPostgres && m.isDjangoArrayField && m.isSupportedScalarBase && !m.hasCustomConverter then
    .coerceArray
  else
    .coerceNone

/-- Mirror of `PgRow::decode_cell`: PG array OIDs decode directly iff `coercion = coerceArray`. -/
def directWireAcceptsPgArrayCol (coercion : ArrayWireCoercion) : Bool :=
  coercion == .coerceArray

/-! ### 2. `JSONField` Container `db_default` Omission, Hydration & Freshness -/

/-- Supported JSON container `db_default` shapes (`[]`, `{}`, or a constant JSON payload). -/
inductive JsonContainerDefault where
  | emptyList
  | emptyDict
  | constPayload (tokens : List Nat)
  deriving DecidableEq, Repr

/-- Metadata for a `JSONField` with an optional container `db_default`. -/
structure JsonFieldDefaultSpec where
  hasPythonDefault : Bool
  dbDefault : Option JsonContainerDefault
  hasCustomDecoder : Bool
  deriving DecidableEq, Repr

/-- Value present on a model instance before `INSERT`. -/
inductive InsertFieldInput where
  | explicitValue (tokens : List Nat)
  | dbDefaultSentinel
  deriving DecidableEq, Repr

/-- Result of executing the SQL `INSERT`. -/
inductive InsertOutcome where
  | committed
  | integrityError
  | ignoredConflict
  deriving DecidableEq, Repr

/-- A freshly allocated Python container modeled as `(heapAddress, containerValue)`. -/
structure HydratedContainer where
  addr : Nat
  value : JsonContainerDefault
  deriving DecidableEq, Repr

/-- Whether the field can be hydrated inline from its constant container `db_default` after
a committed `INSERT` (never when a custom `decoder` is configured). -/
def canInlineHydrateJsonDefault (spec : JsonFieldDefaultSpec) : Bool :=
  spec.dbDefault.isSome && !spec.hasCustomDecoder

/-- Post-SQL hydration step mirroring `pending_defaults` in `upserts.py` / `patch.py`.
Only allocates and writes a fresh container when:
- the instance held `DatabaseDefault`,
- the `JSONField` has a constant container `db_default` and no custom `decoder`, AND
- the SQL `INSERT` actually committed (not `IntegrityError` and not `ignore_conflicts=True`). -/
def hydratePendingJsonDefault
    (nextAddr : Nat)
    (outcome : InsertOutcome)
    (spec : JsonFieldDefaultSpec)
    (inp : InsertFieldInput) : Nat × Option HydratedContainer :=
  match outcome, inp, spec.dbDefault, spec.hasCustomDecoder with
  | .committed, .dbDefaultSentinel, some c, false =>
    (nextAddr + 1, some { addr := nextAddr, value := c })
  | _, _, _, _ =>
    (nextAddr, none)

/-- Hydrate `n` committed instances from the same container `db_default` with sequential fresh
heap allocations (`copy.deepcopy` per instance). -/
def hydrateJsonDefaultBatch
    (nextAddr : Nat) (n : Nat) (c : JsonContainerDefault) : List HydratedContainer :=
  match n with
  | 0 => []
  | k + 1 => { addr := nextAddr, value := c } :: hydrateJsonDefaultBatch (nextAddr + 1) k c

/-! ### 3. Custom `Prefetch(queryset=..., to_attr=...)` & `prefetch_related_objects` -/

/-- A database row fetched by a custom `Prefetch(queryset=...)` preserving query ordering. -/
structure PrefetchRow (Key Payload : Type) where
  joinKey : Key
  payload : Payload
  deriving DecidableEq, Repr

/-- A parent instance passed to `prefetch_related_objects` or `prefetch_related`. -/
structure PrefetchParent (Key : Type) where
  parentKey : Key
  alreadyCached : Bool
  deriving DecidableEq, Repr

/-- Result attached to one parent: `none` means untouched (already cached / `to_attr` present),
`some ys` means the grouped list attached to the relation cache or `to_attr`. -/
def attachPrefetchForParent
    {Key Payload : Type} [DecidableEq Key]
    (filteredRows : List (PrefetchRow Key Payload))
    (parent : PrefetchParent Key) : Option (List Payload) :=
  if parent.alreadyCached then
    none
  else
    some ((filteredRows.filter (fun r => decide (r.joinKey = parent.parentKey))).map (·.payload))

/-- Native custom `Prefetch(queryset=..., to_attr=...)` execution across a batch of parents.
Applies the custom queryset predicate once while preserving `order_by` order, then partitions
onto uncached parents while leaving cached parents untouched. -/
def runCustomPrefetchBatch
    {Key Payload : Type} [DecidableEq Key]
    (customPred : PrefetchRow Key Payload → Bool)
    (orderedRows : List (PrefetchRow Key Payload))
    (parents : List (PrefetchParent Key)) : List (Option (List Payload)) :=
  match parents with
  | [] => []
  | _ =>
    let filtered := orderedRows.filter customPred
    parents.map (attachPrefetchForParent filtered)

/-- Mirror of `_augment_deferred_for_required_attname` in `python/stochelo/prefetch.py`.
`loadOnly = true` corresponds to `.only(cols)` (positive inclusion set);
`loadOnly = false` corresponds to `.defer(cols)` (negative exclusion set). -/
def augmentDeferredForFk
    (loadOnly : Bool) (cols : List String) (fkCol : String) : Bool × List String :=
  match loadOnly with
  | true =>
    if fkCol ∈ cols then (true, cols) else (true, fkCol :: cols)
  | false =>
    (false, cols.filter (fun c => decide (c ≠ fkCol)))

/-- Whether a column `col` is loaded immediately by a `(loadOnly, cols)` deferred specification. -/
def isColLoaded (loadOnly : Bool) (cols : List String) (col : String) : Bool :=
  match loadOnly with
  | true => decide (col ∈ cols)
  | false => !decide (col ∈ cols)

/-- Lookup cache key (`prefetch_to`) for `done_queries` conflict detection. -/
def prefetchCacheKey (relationPath : String) (toAttr : Option String) : String :=
  match toAttr with
  | some attr => attr
  | none => relationPath

end Stochelo.Wave8ArrayPrefetch
