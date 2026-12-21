# ADR-013: Production Readiness (Django AppConfig, Shadow/Canary Verification Mode, CI, and Live PostgreSQL Official Django ORM Suite)

## Context & Problem

Slices 1 through 11 established a formally verified Rust/PyO3 strangler replacement for Django's ORM covering reads, writes, multi-hop joins, expressions, aggregations, subqueries, rich field types, upserts, M2M relations, combinators, window functions, native cascade delete, and a direct Rust wire driver. However, adopting an ORM replacement in production Django applications requires four operational capabilities that pure query compilation cannot provide on its own:

1. **Standard Django Lifecycle Integration**: Teams expect `INSTALLED_APPS = [..., "stochelo"]` and a declarative `settings.STOCHELO` configuration dictionary rather than manual startup hooks.
2. **Risk-Free Shadow / Canary Rollout**: Before routing production traffic onto native query results, operators need a sampled shadow verification mode that executes native and stock Django side by side, checks result equivalence, tracks latency and mismatch telemetry, and serves stock Django's result by default so any native discrepancy or native exception cannot disrupt live responses.
3. **Automated Multi-Layer CI**: Every pull request must build and verify Lean 4 proofs (enforcing zero `sorry`s), pass Rust unit tests and strict Clippy checks, build release wheels for Linux (`x86_64`, `aarch64`) and macOS (`arm64`), and run SQLite and PostgreSQL 18 verification suites.
4. **Live PostgreSQL Official Django ORM Validation**: Running Django 6.0.11's own PostgreSQL-specific ORM test suites (such as `distinct_on_fields`, `select_for_update`, `ordering`, `expressions_window`, and `transactions`) directly against a live PostgreSQL 18.7 server exposes dialect-specific edge cases that SQLite suites skip.

## Architecture & Design

- **Django `AppConfig` & Settings Validation (`python/stochelo/apps.py`)**:
  - `StocheloConfig(AppConfig)` sets `name = "stochelo"` and `default = True`, enabling zero-boilerplate auto-discovery when `"stochelo"` is added to `INSTALLED_APPS`.
  - `ready()` validates and applies `getattr(settings, "STOCHELO", {})` with strict type and range checks (`ValueError` on unknown keys, non-boolean flags, non-callable hooks, invalid mismatch handlers, or sample rates outside `[0.0, 1.0]` including `NaN`, `Inf`, and booleans):
    - `ENABLED` (`bool`, default `True`): calls `stochelo.install()` when `True`; acts as a startup kill-switch when `False`.
    - `DIRECT_DRIVER` (`bool`, default `False`): enables the Slice 11 direct Rust wire driver when `True`.
    - `SHADOW_SAMPLE_RATE` (`float` in `[0.0, 1.0]`, default `0.0`): enables shadow verification when `> 0.0`.
    - `SHADOW_ON_MISMATCH` (`"log"` | `"raise"` | callable, default `"log"`).
    - `SHADOW_RETURN_NATIVE` (`bool`, default `False`): returns stock Django's result by default for safe canary dark launches, or returns the native result while continuing to verify equivalence when `True`.
    - `TELEMETRY_HOOK` (optional callable): receives structured event dictionaries for execution and shadow-check events.
- **Shadow / Canary Verification Engine (`python/stochelo/shadow.py`, hooks in `python/stochelo/patch.py` and `python/stochelo/telemetry.py`)**:
  - Public API exported from `stochelo`: `enable_shadow_check`, `disable_shadow_check`, `is_shadow_enabled`, `shadow_check`, `get_shadow_telemetry`, `reset_shadow_telemetry`, `ShadowMismatchError`, `ShadowTelemetrySnapshot`, `set_telemetry_hook`, `get_telemetry_hook`, and `StocheloConfig`.
  - **Zero-Overhead Disabled Fast Path**: Read execution entry points (`_fetch_all`, `count`, `exists`, `aggregate`) guard shadow logic behind a single module-level boolean check (`if _shadow._SHADOW_ENABLED:`). When disabled, no sampling, cloning, or timing overhead is incurred.
  - **Thread-Local Reentrancy & Telemetry Isolation**: Two thread-local nesting counters (`in_shadow_depth` and `force_stock_depth`, paired with thread-local `suppress_telemetry()`) prevent recursive shadow evaluation during nested queries (such as `prefetch_related`), keep native latency timings isolated from stock runs, prevent double-counting in `get_telemetry()`, and allow concurrent worker threads to run shadow checks independently.
  - **Non-Mutating Stock Replay**: Sampled reads clone the `QuerySet` before execution, run the native path first (capturing both result and any raised exception), materialize a separate cloned `QuerySet` into stock Django's `sql.Query`, and execute the original unpatched Django method.
  - **Cycle-Safe Exact Normalization**:
    - For `Model` instances: normalizes `(cls, pk, non-deferred concrete field values, deferred field set, selected annotations, select_related cache keys and cached related models, prefetched object caches)` while tracking visited object IDs along the active recursion path to handle bidirectional `OneToOneField` caches without recursing infinitely and without triggering lazy DB loads on deferred fields.
    - For `values()`, `values_list()`, `values_list(flat=True)`, `values_list(named=True)`, `count()`, `exists()`, and `aggregate()`: enforces exact type and value equality (distinguishing `True` from `1`, `1` from `1.0`, and plain tuples from namedtuples, while treating `NaN == NaN` consistently).
  - **Telemetry & Bounded Mismatch Ring Buffer**: Tracks `checked`, `matched`, `mismatched`, `native_errors`, `total_stock_us`, `total_native_us`, and a bounded `collections.deque` (`recent_mismatches`, default `maxlen=50`) protected by a lock. Mismatches emit structured warnings on logger `stochelo.shadow`, invoke user callbacks when configured, or raise `ShadowMismatchError` when `on_mismatch == "raise"`. Native exceptions always fall back to returning stock Django's result unless `on_mismatch == "raise"`.
- **PostgreSQL 18.7 Official Django Suite Runner & Dialect Fixes (`tests/run_django_official_tests_postgres.py`, `python/stochelo/bridge.py`, `python/stochelo/patch.py`)**:
  - Creates a temporary settings module pointing at isolated PostgreSQL test databases (`test_stochelo_djtest_pg` and `test_stochelo_djtest_pg_other`) and drops both cleanly in a `finally` block using `DROP DATABASE IF EXISTS ... WITH (FORCE)` without touching any tables in `postgres`.
  - Running 21 official Django 6.0.11 ORM suites against live PostgreSQL 18.7 surfaced four PostgreSQL-specific bugs, all resolved:
    1. **Constant `ORDER BY` literals (`ordering.test_order_by_constant_value`)**: PostgreSQL rejects non-integer constants in `ORDER BY` (`ORDER BY '1' ASC`) and treats integer constants as column positions. `ScalarExprMeta` now tracks `is_literal` across `Value(...)` and `ExpressionWrapper`, and `build_native_order_by` falls back cleanly for literal ordering expressions.
    2. **FK primary-key join shortcut for `ORDER BY` and `DISTINCT ON` (`distinct_on_fields.test_basic_distinct_on`)**: `Tag.objects.order_by("parent__pk", "pk").distinct("parent")` previously joined `parent` for `order_by` while using local `parent_id` for `DISTINCT ON`, violating PostgreSQL's requirement that `DISTINCT ON` expressions match initial `ORDER BY` expressions. Both `build_native_order_by` and `build_native_distinct_fields` now resolve single-hop `fk__<target_join_col>` directly to local `(None, fk.fk_col)` with no redundant join.
    3. **`DISTINCT ON` and non-selected `ORDER BY` inside `IN (subquery)` (`distinct_on_fields.test_distinct_on_in_ordered_subquery`)**: `build_native_subquery_plan` now guards `inner_plan.has_distinct_on()` and checks `effective_order_refs()` against the projected primary-key column for `SELECT DISTINCT` subqueries.
    4. **Preserving `ORDER BY` in `QuerySet.get()` with `DISTINCT ON` (`distinct_on_fields.test_distinct_on_get_ordering_preserved`)**: `_patched_get` now preserves existing ordering whenever `clone._native_plan.has_distinct_on()` is `True`, matching Django's `QuerySet.get()` behavior.
- **GitHub Actions CI Pipeline (`.github/workflows/ci.yml`)**:
  - `lean-proofs`: installs Lean 4 via `elan`, builds `formal` via `lake build`, enforces zero `sorry`s, and uploads `stochelo_oracle`.
  - `rust-and-sqlite`: runs `cargo test --no-default-features`, `cargo clippy --no-default-features -- -D warnings`, builds the PyO3 extension via `maturin develop --release`, runs all SQLite, Lean oracle, and production readiness pytest suites, and executes all 45 official Django 6.0.11 ORM suites on SQLite.
  - `postgres-18`: runs a `postgres:18` service container, executes all live PostgreSQL pytest suites plus Slice 11 direct-wire tests, and runs the 21 live PostgreSQL official Django 6.0.11 ORM suites.
  - `wheels`: builds release wheels for Linux `manylinux` (`x86_64`, `aarch64`) and macOS (`arm64`) via `PyO3/maturin-action`.

## Formal Proofs in Lean 4 (`formal/Stochelo/ShadowMode.lean`, `ShadowModeProofs.lean`)

10 new machine-checked theorems (**154 public theorems total**, zero `sorry`s, standard axioms `propext`, `Classical.choice`, `Quot.sound` only):

- `shadowMode_always_returns_stock`: Proves that in canary mode (`returnNative = false`), the returned query outcome is unconditionally identical to stock Django regardless of native output or native errors.
- `shadowMode_detects_every_mismatch`: Proves that whenever a query is sampled and native output differs from stock output, `mismatched` increments by 1 and `detectedMismatch = true`.
- `shadowMode_detects_native_error_mismatch`: Proves that when stock succeeds and a sampled native run raises an error, both `mismatched` and `nativeErrors` increment by 1.
- `shadowMode_zero_mismatch_on_equiv`: Proves that when native output equals stock output, `mismatched` never increments and `detectedMismatch = false`.
- `shadowMode_rate_zero_never_samples`: Proves sampling rate `0` never samples for any random draw.
- `shadowMode_rate_one_always_samples`: Proves sampling rate `1.0` (`SHADOW_RATE_SCALE`) always samples every uniform draw `draw < SHADOW_RATE_SCALE` when enabled.
- `shadowMode_preserves_total_count`: Proves every sampled execution increments `checked` by 1 and classifies into either `matched` or `mismatched`.
- `shadowMode_returnNative_recovers_on_native_error`: Proves that even with `returnNative = true`, a sampled native error falls back to returning `stockRes`.
- `shadowMode_reentrancy_blocks_nested_sampling`: Proves the reentrancy guard suppresses nested shadow sampling (`inShadow = true`), preventing recursion.
- `shadowMode_trace_preserves_invariant`: Proves by induction over arbitrary execution traces that `checked = matched + mismatched` and `nativeErrors <= checked` hold across all steps.

## Validation Summary

- **Lean 4**: 10 new theorems (154 public theorems total), 0 `sorry`s, 0 compiler warnings, standard axioms only (`cd formal && lake build`).
- **Rust**: 34/34 unit tests passed (`cargo test --no-default-features`) and `cargo clippy --no-default-features -- -D warnings` passed with 0 warnings.
- **Production Readiness Suite (`tests/test_production_readiness.py`)**: 11/11 passed covering `StocheloConfig` auto-discovery via `INSTALLED_APPS`, settings validation, `TELEMETRY_HOOK`, full read parity (`Model`, `select_related`, `OneToOneField` cycles, `defer`/`only`, `annotate`, `prefetch_related` with `to_attr`, `values`, `values_list` flat/named, `count`, `exists`, `aggregate`, `get`/`first`/`last`/`in_bulk`, `union`, and Slice 11 direct wire driver), forced mismatch detection (`log`, callable, `ShadowMismatchError`, `return_native=False` vs `True`, native exception recovery), exact type equality, bounded mismatch ring buffer, `0.0` vs `1.0` sampling gates, and multi-threaded shadow execution.
- **Full Pytest Matrix**: 210/210 passed across all 18 test modules (148 SQLite + Lean oracle, 11 production readiness, 40 live PostgreSQL 18.7, 11 Slice 11 direct wire driver).
- **Official Django 6.0.11 ORM Suites (SQLite, 45 suites)**: 3,257/3,257 passed, 0 failures (`5.810s` strangler vs `6.185s` stock; `9,166` native executions, `64.33%` native ratio).
- **Official Django 6.0.11 ORM Suites (Live PostgreSQL 18.7, 21 suites)**: 1,320/1,320 passed, 0 failures (`7.203s` strangler vs `7.692s` stock; `5,517` native executions, `68.36%` native ratio), with isolated test databases created and dropped cleanly.
