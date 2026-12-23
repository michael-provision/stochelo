namespace Stochelo.Wave17GenericFkPrefetch

/-!
# Wave 17 Native `GenericForeignKey` Prefetch & `GenericPrefetch` Specification

Executable models for Wave 17 Branch 3:
1. Partitioning parent instances by `content_type_id` into complete, disjoint,
   deduplicated per-content-type key batches (`partitionByCt`, `lookupCtGroup`).
2. Target lookup and cache attachment (`resolveGfkTarget`, `attachGfkOne`,
   `attachGfkAll`), covering `None` `ct_id`, `None` `object_id`, stale `ct_id`,
   unparseable `object_id`, orphaned/deleted targets, `to_attr` isolation, and
   shared `(ct_id, object_id)` target identity.
3. `GenericPrefetch` per-model queryset routing (`buildCustomQuerysetMap`,
   `routeGenericPrefetchQuery`), rejecting duplicate content types and falling
   back to the target model's base manager when no custom queryset is supplied.
4. Multi-content-type PostgreSQL TCP pipelining equivalence against sequential
   execution (`execGfkSequential`, `execGfkPipelined`, `attachGfkBatch`).
-/

/-! ### Part 1: ContentType Partitioning -/

structure GfkParentRow (CT FK : Type) where
  ctId : Option CT
  fkVal : Option FK
  deriving DecidableEq, Repr

abbrev CtGroupMap (CT FK : Type) := List (CT × List FK)

def insertGfkGroup [BEq CT] [BEq FK]
    (groups : CtGroupMap CT FK) (ct : CT) (fk : FK) : CtGroupMap CT FK :=
  match groups with
  | [] => [(ct, [fk])]
  | (ct', fks) :: rest =>
    if ct' == ct then
      if fks.contains fk then (ct', fks) :: rest
      else (ct', fks ++ [fk]) :: rest
    else
      (ct', fks) :: insertGfkGroup rest ct fk

def partitionStep [BEq CT] [BEq FK]
    (groups : CtGroupMap CT FK) (p : GfkParentRow CT FK) : CtGroupMap CT FK :=
  match p.ctId, p.fkVal with
  | some ct, some fk => insertGfkGroup groups ct fk
  | _, _ => groups

def partitionByCt [BEq CT] [BEq FK] (parents : List (GfkParentRow CT FK)) : CtGroupMap CT FK :=
  parents.foldl partitionStep []

def lookupCtGroup [BEq CT] (groups : CtGroupMap CT FK) (ct : CT) : Option (List FK) :=
  match groups with
  | [] => none
  | (ct', fks) :: rest =>
    if ct' == ct then some fks
    else lookupCtGroup rest ct

/-! ### Part 2: Target Resolution & Cache Attachment -/

structure GfkAttachState (V : Type) where
  fieldsCache : Option (Option V)
  toAttrVal : Option (Option V)
  deriving DecidableEq, Repr

def isGfkCached (st : GfkAttachState V) : Bool :=
  st.fieldsCache.isSome

def lookupPkInBucket [BEq K] (bucket : List (K × V)) (k : K) : Option V :=
  match bucket with
  | [] => none
  | (k', v) :: rest =>
    if k' == k then some v
    else lookupPkInBucket rest k

def lookupGfkTarget [BEq CT] [BEq K]
    (idx : List (CT × List (K × V))) (ct : CT) (k : K) : Option V :=
  match idx with
  | [] => none
  | (ct', bucket) :: rest =>
    if ct' == ct then lookupPkInBucket bucket k
    else lookupGfkTarget rest ct k

def resolveGfkTarget [BEq CT] [BEq K]
    (modelClass : CT → Option M)
    (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V)))
    (p : GfkParentRow CT FK) : Option V :=
  match p.ctId, p.fkVal with
  | some ct, some fk =>
    match modelClass ct with
    | none => none
    | some m =>
      match coercePk m fk with
      | none => none
      | some k => lookupGfkTarget idx ct k
  | _, _ => none

def attachGfkOne (resolved : Option V) (useToAttr : Bool) : GfkAttachState V :=
  if useToAttr then
    { fieldsCache := none, toAttrVal := some resolved }
  else
    { fieldsCache := some resolved, toAttrVal := none }

def attachGfkAll [BEq CT] [BEq K]
    (modelClass : CT → Option M)
    (coercePk : M → FK → Option K)
    (idx : List (CT × List (K × V)))
    (parents : List (GfkParentRow CT FK))
    (useToAttr : Bool) : List (GfkAttachState V) :=
  parents.map fun p => attachGfkOne (resolveGfkTarget modelClass coercePk idx p) useToAttr

/-! ### Part 3: `GenericPrefetch` Per-Model QuerySet Routing -/

structure CustomQsEntry (CT QS : Type) where
  ctId : CT
  qs : QS
  deriving DecidableEq, Repr

inductive GfkQueryChoice (QS M : Type) where
  | custom (qs : QS)
  | defaultManager (model : M)
  | staleSkip
  deriving DecidableEq, Repr

def lookupCustomQs [BEq CT] (m : List (CT × QS)) (ct : CT) : Option QS :=
  match m with
  | [] => none
  | (ct', qs) :: rest =>
    if ct' == ct then some qs
    else lookupCustomQs rest ct

def insertCustomQs [BEq CT]
    (acc : List (CT × QS)) (entry : CustomQsEntry CT QS) : Except String (List (CT × QS)) :=
  match lookupCustomQs acc entry.ctId with
  | some _ => .error "Only one queryset is allowed for each content type."
  | none => .ok (acc ++ [(entry.ctId, entry.qs)])

def buildCustomQuerysetMapAux [BEq CT]
    (acc : List (CT × QS)) : List (CustomQsEntry CT QS) → Except String (List (CT × QS))
  | [] => .ok acc
  | e :: rest =>
    match insertCustomQs acc e with
    | .error err => .error err
    | .ok acc' => buildCustomQuerysetMapAux acc' rest

def buildCustomQuerysetMap [BEq CT]
    (entries : List (CustomQsEntry CT QS)) : Except String (List (CT × QS)) :=
  buildCustomQuerysetMapAux [] entries

def routeGenericPrefetchQuery [BEq CT]
    (customMap : List (CT × QS))
    (modelClass : CT → Option M)
    (ct : CT) : GfkQueryChoice QS M :=
  match modelClass ct with
  | none => .staleSkip
  | some m =>
    match lookupCustomQs customMap ct with
    | some qs => .custom qs
    | none => .defaultManager m

/-! ### Part 4: Multi-ContentType PostgreSQL TCP Pipelining -/

structure CtBatchOp (S CT K V Err : Type) where
  ctId : CT
  eval : S → Except Err (List (K × V) × S)

def ctOpReadOnly {S CT K V Err : Type} (op : CtBatchOp S CT K V Err) : Prop :=
  ∀ s rows s', op.eval s = .ok (rows, s') → s' = s

def execGfkSequentialAux {S CT K V Err : Type} (s : S) :
    List (CtBatchOp S CT K V Err) → Except Err (List (CT × List (K × V)) × S)
  | [] => .ok ([], s)
  | op :: rest =>
    match op.eval s with
    | .error e => .error e
    | .ok (rows, s') =>
      match execGfkSequentialAux s' rest with
      | .error e => .error e
      | .ok (tail, sFinal) => .ok ((op.ctId, rows) :: tail, sFinal)

def execGfkSequential {S CT K V Err : Type} (s : S)
    (ops : List (CtBatchOp S CT K V Err)) : Except Err (List (CT × List (K × V))) :=
  match execGfkSequentialAux s ops with
  | .error e => .error e
  | .ok (res, _) => .ok res

def evalCtOpOnSnapshot {S CT K V Err : Type} (s : S)
    (op : CtBatchOp S CT K V Err) : Except Err (CT × List (K × V)) :=
  match op.eval s with
  | .error e => .error e
  | .ok (rows, _) => .ok (op.ctId, rows)

def collectCtBatch {CT K V Err : Type} :
    List (Except Err (CT × List (K × V))) → Except Err (List (CT × List (K × V)))
  | [] => .ok []
  | .error e :: _ => .error e
  | .ok entry :: rest =>
    match collectCtBatch rest with
    | .error e => .error e
    | .ok tail => .ok (entry :: tail)

def execGfkPipelined {S CT K V Err : Type} (s : S)
    (ops : List (CtBatchOp S CT K V Err)) : Except Err (List (CT × List (K × V))) :=
  collectCtBatch (ops.map (evalCtOpOnSnapshot s))

def attachGfkBatch [BEq CT] [BEq K]
    (modelClass : CT → Option M)
    (coercePk : M → FK → Option K)
    (parents : List (GfkParentRow CT FK))
    (useToAttr : Bool)
    (batchRes : Except Err (List (CT × List (K × V)))) :
    Except Err (List (GfkAttachState V)) :=
  match batchRes with
  | .error e => .error e
  | .ok idx => .ok (attachGfkAll modelClass coercePk idx parents useToAttr)

end Stochelo.Wave17GenericFkPrefetch
