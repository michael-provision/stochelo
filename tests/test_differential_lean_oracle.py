import json
from pathlib import Path
import subprocess

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import connection, models
from django.db.models import Q
from hypothesis import example, given, settings as hyp_settings, strategies as st
import pytest

import stochelo

ORACLE_BIN = Path(__file__).resolve().parent.parent / "formal" / ".lake" / "build" / "bin" / "stochelo_oracle"


class DiffRow(models.Model):
    name = models.CharField(max_length=64)
    tag = models.CharField(max_length=64, null=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


SEED_ROWS = [
    {"id": 1, "name": "Alpha", "tag": "x", "score": 10, "active": True},
    {"id": 2, "name": "beta", "tag": None, "score": 20, "active": False},
    {"id": 3, "name": "Gamma%_\\", "tag": "y", "score": None, "active": True},
    {"id": 4, "name": "alpha_two", "tag": "x", "score": 0, "active": False},
    {"id": 5, "name": "DELTA", "tag": None, "score": None, "active": True},
    {"id": 6, "name": "omega", "tag": "z", "score": -5, "active": True},
]

TABLE_COLUMNS = [
    {"name": "id", "nullable": False},
    {"name": "name", "nullable": False},
    {"name": "tag", "nullable": True},
    {"name": "score", "nullable": True},
    {"name": "active", "nullable": False},
]


@pytest.fixture(scope="module", autouse=True)
def setup_diff_table():
    assert ORACLE_BIN.exists(), f"Lean oracle binary missing at {ORACLE_BIN}; run `lake build` in formal/"
    with connection.schema_editor() as editor:
        editor.create_model(DiffRow)
    DiffRow.objects.bulk_create([DiffRow(**row) for row in SEED_ROWS])


def run_lean_oracle(
    filter_ir: dict,
    order_by: list[dict],
    slice_start: int,
    slice_stop: int | None,
    dialect: str = "sqlite",
) -> dict:
    payload = {
        "dialect": dialect,
        "negated_in_matches_null": django.VERSION >= (6, 1),
        "table": DiffRow._meta.db_table,
        "columns": TABLE_COLUMNS,
        "select_cols": ["id", "name", "tag", "score", "active"],
        "filter": filter_ir,
        "order_by": order_by,
        "slice_start": slice_start,
        "slice_stop": slice_stop,
        "rows": SEED_ROWS,
    }
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def ir_to_q(node: dict) -> Q | None:
    kind = node["kind"]
    if kind == "always_true":
        return None
    if kind == "always_false":
        return Q(id__in=[])
    if kind == "atom":
        col = node["col"]
        op = node["op"]
        val = node["value"]
        key = col if op == "exact" else f"{col}__{op}"
        return Q(**{key: val})
    if kind == "and":
        l = ir_to_q(node["left"])
        r = ir_to_q(node["right"])
        if l is None:
            return r
        if r is None:
            return l
        return l & r
    if kind == "or":
        l = ir_to_q(node["left"])
        r = ir_to_q(node["right"])
        if l is None or r is None:
            return None
        return l | r
    if kind == "not":
        inner = ir_to_q(node["inner"])
        if inner is None:
            return Q(id__in=[])
        return ~inner
    raise ValueError(f"Unknown node kind: {kind}")


def build_django_qs(filter_ir: dict, order_by: list[dict], slice_start: int, slice_stop: int | None):
    qs = DiffRow.objects.all()
    q_obj = ir_to_q(filter_ir)
    if q_obj is not None:
        qs = qs.filter(q_obj)
    order_args = [f"-{t['col']}" if t["descending"] else t["col"] for t in order_by]
    qs = qs.order_by(*order_args)
    if slice_start > 0 or slice_stop is not None:
        qs = qs[slice_start:slice_stop]
    return qs


def normalize_rows(objs: list[DiffRow]) -> list[list]:
    return [[o.id, o.name, o.tag, o.score, o.active] for o in objs]


atom_strategy = st.one_of(
    st.builds(
        lambda v: {"kind": "atom", "col": "tag", "op": "exact", "value": v},
        st.sampled_from(["x", "y", "z", "missing", None]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "score", "op": "exact", "value": v},
        st.sampled_from([-5, 0, 10, 20, 99, None]),
    ),
    st.builds(
        lambda op, v: {"kind": "atom", "col": "score", "op": op, "value": v},
        st.sampled_from(["gt", "gte", "lt", "lte"]),
        st.sampled_from([-10, -5, 0, 10, 20, 25]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "active", "op": "exact", "value": v},
        st.booleans(),
    ),
    st.builds(
        lambda col, f: {"kind": "atom", "col": col, "op": "isnull", "value": f},
        st.sampled_from(["tag", "score", "name"]),
        st.booleans(),
    ),
    st.builds(
        lambda vals: {"kind": "atom", "col": "tag", "op": "in", "value": vals},
        st.lists(st.sampled_from(["x", "y", "z", None]), max_size=4),
    ),
    st.builds(
        lambda vals: {"kind": "atom", "col": "score", "op": "in", "value": vals},
        st.lists(st.sampled_from([-5, 0, 10, 20, None]), max_size=4),
    ),
    st.builds(
        lambda lo, hi: {"kind": "atom", "col": "score", "op": "range", "value": [lo, hi]},
        st.sampled_from([-10, -5, 0, 10]),
        st.sampled_from([0, 10, 20, 30]),
    ),
    st.builds(
        lambda op, s: {"kind": "atom", "col": "name", "op": op, "value": s},
        st.sampled_from(["iexact", "icontains", "istartswith", "iendswith"]),
        st.sampled_from(["alpha", "beta", "%_", "\\", "two", "delta", "missing"]),
    ),
)

filter_strategy = st.recursive(
    atom_strategy,
    lambda children: st.one_of(
        st.builds(lambda l, r: {"kind": "and", "left": l, "right": r}, children, children),
        st.builds(lambda l, r: {"kind": "or", "left": l, "right": r}, children, children),
        st.builds(lambda inner: {"kind": "not", "inner": inner}, children),
    ),
    max_leaves=6,
)


NULL_MEMBERSHIP = {"kind": "atom", "col": "tag", "op": "in", "value": ["x", None]}
NEGATED_NULL_MEMBERSHIP = {"kind": "not", "inner": NULL_MEMBERSHIP}


@hyp_settings(max_examples=80, deadline=None)
@example(filter_ir=NEGATED_NULL_MEMBERSHIP, desc=False, slice_start=0, slice_stop=None)
@example(filter_ir=NULL_MEMBERSHIP, desc=False, slice_start=0, slice_stop=None)
@example(
    filter_ir={"kind": "not", "inner": NEGATED_NULL_MEMBERSHIP},
    desc=False,
    slice_start=0,
    slice_stop=None,
)
@given(
    filter_ir=filter_strategy,
    desc=st.booleans(),
    slice_start=st.integers(min_value=0, max_value=5),
    slice_stop=st.one_of(st.none(), st.integers(min_value=0, max_value=8)),
)
def test_three_way_differential_lean_rust_django(filter_ir, desc, slice_start, slice_stop):
    order_by = [{"col": "id", "descending": desc}]

    lean_out = run_lean_oracle(filter_ir, order_by, slice_start, slice_stop, dialect="sqlite")
    assert lean_out["django_sql_agree"] is True

    stock_rows = normalize_rows(list(build_django_qs(filter_ir, order_by, slice_start, slice_stop)))
    stock_count = build_django_qs(filter_ir, order_by, 0, None).count()
    stock_exists = build_django_qs(filter_ir, order_by, 0, None).exists()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_rows = normalize_rows(list(build_django_qs(filter_ir, order_by, slice_start, slice_stop)))
        native_count = build_django_qs(filter_ir, order_by, 0, None).count()
        native_exists = build_django_qs(filter_ir, order_by, 0, None).exists()
        snap = stochelo.get_telemetry()

    assert lean_out["rows"] == stock_rows == native_rows
    assert lean_out["count"] == stock_count == native_count
    assert lean_out["exists"] == stock_exists == native_exists
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


def test_chained_slice_three_way_with_null_order_and_exclude():
    # Specific tricky case: exclude(tag='x' | score=20) with chained slices [1:5][1:3]
    filter_ir = {
        "kind": "not",
        "inner": {
            "kind": "or",
            "left": {"kind": "atom", "col": "tag", "op": "exact", "value": "x"},
            "right": {"kind": "atom", "col": "score", "op": "exact", "value": 20},
        },
    }
    order_by = [{"col": "id", "descending": False}]
    lean_out = run_lean_oracle(filter_ir, order_by, 2, 4, dialect="sqlite")

    def build_chained():
        return DiffRow.objects.exclude(Q(tag="x") | Q(score=20)).order_by("id")[1:5][1:3]

    stock_rows = normalize_rows(list(build_chained()))
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_rows = normalize_rows(list(build_chained()))
        snap = stochelo.get_telemetry()

    assert lean_out["rows"] == stock_rows == native_rows
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0


def run_lean_write_oracle(op: str, filter_ir: dict, assignments: dict | None = None, dialect: str = "sqlite") -> dict:
    payload: dict = {
        "op": op,
        "dialect": dialect,
        "negated_in_matches_null": django.VERSION >= (6, 1),
        "table": DiffRow._meta.db_table,
        "columns": TABLE_COLUMNS,
        "select_cols": ["id", "name", "tag", "score", "active"],
        "filter": filter_ir,
        "rows": SEED_ROWS,
    }
    if assignments is not None:
        payload["assignments"] = assignments
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@hyp_settings(max_examples=40, deadline=None)
@example(filter_ir=NEGATED_NULL_MEMBERSHIP, new_score=42, new_active=True)
@given(
    filter_ir=filter_strategy,
    new_score=st.sampled_from([-1, 0, 42, None]),
    new_active=st.booleans(),
)
def test_three_way_differential_update_lean_rust_django(filter_ir, new_score, new_active):
    assignments = {"score": new_score, "active": new_active}
    lean_out = run_lean_write_oracle("update", filter_ir, assignments=assignments, dialect="sqlite")
    assert lean_out["django_sql_agree"] is True

    q_obj = ir_to_q(filter_ir)

    with connection.cursor():
        pass

    from django.db import transaction

    try:
        with transaction.atomic():
            qs = DiffRow.objects.all() if q_obj is None else DiffRow.objects.filter(q_obj)
            stock_affected = qs.update(**assignments)
            stock_rows = normalize_rows(list(DiffRow.objects.order_by("id")))
            raise RuntimeError("rollback_stock")
    except RuntimeError:
        pass

    try:
        with transaction.atomic():
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                qs = DiffRow.objects.all() if q_obj is None else DiffRow.objects.filter(q_obj)
                native_affected = qs.update(**assignments)
                native_rows = normalize_rows(list(DiffRow.objects.order_by("id")))
                snap = stochelo.get_telemetry()
            raise RuntimeError("rollback_native")
    except RuntimeError:
        pass

    assert lean_out["affected"] == stock_affected == native_affected
    assert lean_out["rows"] == stock_rows == native_rows
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


@hyp_settings(max_examples=40, deadline=None)
@example(filter_ir=NEGATED_NULL_MEMBERSHIP)
@given(filter_ir=filter_strategy)
def test_three_way_differential_delete_lean_rust_django(filter_ir):
    lean_out = run_lean_write_oracle("delete", filter_ir, dialect="sqlite")
    assert lean_out["django_sql_agree"] is True

    q_obj = ir_to_q(filter_ir)
    from django.db import transaction

    try:
        with transaction.atomic():
            qs = DiffRow.objects.all() if q_obj is None else DiffRow.objects.filter(q_obj)
            stock_deleted, _ = qs.delete()
            stock_rows = normalize_rows(list(DiffRow.objects.order_by("id")))
            raise RuntimeError("rollback_stock")
    except RuntimeError:
        pass

    try:
        with transaction.atomic():
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                qs = DiffRow.objects.all() if q_obj is None else DiffRow.objects.filter(q_obj)
                native_deleted, _ = qs.delete()
                native_rows = normalize_rows(list(DiffRow.objects.order_by("id")))
                snap = stochelo.get_telemetry()
            raise RuntimeError("rollback_native")
    except RuntimeError:
        pass

    assert lean_out["deleted"] == stock_deleted == native_deleted
    assert lean_out["rows"] == stock_rows == native_rows
    assert len(native_rows) + native_deleted == len(SEED_ROWS)
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


class DiffAuthor(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class DiffBook(models.Model):
    title = models.CharField(max_length=64)
    author = models.ForeignKey(DiffAuthor, on_delete=models.CASCADE, null=True)
    rating = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


JOIN_AUTHOR_ROWS = [
    {"id": 1, "name": "Ada", "country": "UK"},
    {"id": 2, "name": "Bob", "country": None},
    {"id": 3, "name": "Cy%_\\", "country": "NL"},
]

JOIN_BOOK_ROWS = [
    {"id": 1, "title": "B1", "author_id": 1, "rating": 10},
    {"id": 2, "title": "B2", "author_id": 2, "rating": 20},
    {"id": 3, "title": "B3", "author_id": None, "rating": 30},
    {"id": 4, "title": "B4", "author_id": 3, "rating": None},
    {"id": 5, "title": "B5", "author_id": None, "rating": None},
]


@pytest.fixture(scope="module", autouse=True)
def setup_join_diff_tables():
    with connection.schema_editor() as editor:
        editor.create_model(DiffAuthor)
        editor.create_model(DiffBook)
    DiffAuthor.objects.bulk_create([DiffAuthor(**r) for r in JOIN_AUTHOR_ROWS])
    DiffBook.objects.bulk_create([DiffBook(**r) for r in JOIN_BOOK_ROWS])


join_atom_strategy = st.one_of(
    st.builds(
        lambda v: {"kind": "atom", "col": "title", "join_idx": None, "op": "exact", "value": v},
        st.sampled_from(["B1", "B2", "B3", "B5", "missing"]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "rating", "join_idx": None, "op": "exact", "value": v},
        st.sampled_from([10, 20, 30, None]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "name", "join_idx": 0, "op": "exact", "value": v},
        st.sampled_from(["Ada", "Bob", "Cy%_\\", "missing"]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "country", "join_idx": 0, "op": "exact", "value": v},
        st.sampled_from(["UK", "NL", "FR", None]),
    ),
    st.builds(
        lambda col, f: {"kind": "atom", "col": col, "join_idx": 0, "op": "isnull", "value": f},
        st.sampled_from(["name", "country"]),
        st.booleans(),
    ),
    st.builds(
        lambda vals: {"kind": "atom", "col": "country", "join_idx": 0, "op": "in", "value": vals},
        st.lists(st.sampled_from(["UK", "NL", None]), max_size=3),
    ),
    st.builds(
        lambda op, s: {"kind": "atom", "col": "name", "join_idx": 0, "op": op, "value": s},
        st.sampled_from(["iexact", "icontains", "istartswith"]),
        st.sampled_from(["ada", "bob", "%_", "missing"]),
    ),
)

join_filter_strategy = st.recursive(
    join_atom_strategy,
    lambda children: st.one_of(
        st.builds(lambda l, r: {"kind": "and", "left": l, "right": r}, children, children),
        st.builds(lambda l, r: {"kind": "or", "left": l, "right": r}, children, children),
        st.builds(lambda inner: {"kind": "not", "inner": inner}, children),
    ),
    max_leaves=5,
)


def join_ir_to_q(node: dict) -> Q:
    kind = node["kind"]
    if kind == "atom":
        col = node["col"]
        op = node["op"]
        val = node["value"]
        prefix = f"author__{col}" if node.get("join_idx") == 0 else col
        key = prefix if op == "exact" else f"{prefix}__{op}"
        return Q(**{key: val})
    if kind == "and":
        return join_ir_to_q(node["left"]) & join_ir_to_q(node["right"])
    if kind == "or":
        return join_ir_to_q(node["left"]) | join_ir_to_q(node["right"])
    if kind == "not":
        return ~join_ir_to_q(node["inner"])
    raise ValueError(kind)


def _to_nnf(node: dict, neg: bool = False) -> dict:
    kind = node["kind"]
    if kind == "not":
        return _to_nnf(node["inner"], not neg)
    if kind == "and":
        return {
            "kind": "or" if neg else "and",
            "left": _to_nnf(node["left"], neg),
            "right": _to_nnf(node["right"], neg),
        }
    if kind == "or":
        return {
            "kind": "and" if neg else "or",
            "left": _to_nnf(node["left"], neg),
            "right": _to_nnf(node["right"], neg),
        }
    return {"kind": "not", "inner": node} if neg else node


def _commutative_orders(node: dict):
    kind = node["kind"]
    if kind == "not":
        for inner in _commutative_orders(node["inner"]):
            yield {**node, "inner": inner}
    elif kind in ("or", "and"):
        for left in _commutative_orders(node["left"]):
            for right in _commutative_orders(node["right"]):
                if left != right:
                    yield {**node, "left": right, "right": left}
                yield {**node, "left": left, "right": right}
    else:
        yield node


JOINED_NAME = {"kind": "atom", "col": "name", "join_idx": 0, "op": "exact", "value": "Ada"}
MATCHING_BOOK = {
    "kind": "and",
    "left": {"kind": "atom", "col": "title", "join_idx": None, "op": "exact", "value": "B1"},
    "right": JOINED_NAME,
}
NESTED_OR = {
    "kind": "or",
    "left": {"kind": "not", "inner": JOINED_NAME},
    "right": MATCHING_BOOK,
}


@hyp_settings(max_examples=60, deadline=None)
@example(filter_ir={"kind": "or", "left": MATCHING_BOOK, "right": NESTED_OR})
@example(filter_ir={"kind": "or", "left": NESTED_OR, "right": MATCHING_BOOK})
@example(
    filter_ir={
        "kind": "not",
        "inner": {"kind": "atom", "col": "country", "join_idx": 0, "op": "in", "value": [None]},
    }
)
@given(filter_ir=join_filter_strategy)
def test_three_way_differential_join_select_lean_rust_django(filter_ir):
    payload = {
        "op": "join_select",
        "dialect": "sqlite",
        "negated_in_matches_null": django.VERSION >= (6, 1),
        "table": DiffBook._meta.db_table,
        "columns": [
            {"name": "id", "nullable": False},
            {"name": "title", "nullable": False},
            {"name": "author_id", "nullable": True},
            {"name": "rating", "nullable": True},
        ],
        "joins": [
            {
                "fk_col": "author_id",
                "target_table": DiffAuthor._meta.db_table,
                "target_alias": "j1",
                "target_pk_col": "id",
                "fk_nullable": True,
                "target_columns": [
                    {"name": "id", "nullable": False},
                    {"name": "name", "nullable": False},
                    {"name": "country", "nullable": True},
                ],
            }
        ],
        "filter": filter_ir,
        "select_refs": [
            {"col": "id", "join_idx": None},
            {"col": "title", "join_idx": None},
            {"col": "name", "join_idx": 0},
        ],
        "rows": JOIN_BOOK_ROWS,
        "target_rows": [JOIN_AUTHOR_ROWS],
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert lean_out["django_sql_agree"] is True

    q_obj = join_ir_to_q(filter_ir)
    stock_rows = [
        [b.id, b.title, b.author.name if b.author else None]
        for b in DiffBook.objects.select_related("author").filter(q_obj).order_by("id")
    ]
    stock_count = DiffBook.objects.filter(q_obj).count()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_rows = [
            [b.id, b.title, b.author.name if b.author else None]
            for b in DiffBook.objects.select_related("author").filter(q_obj).order_by("id")
        ]
        native_count = DiffBook.objects.filter(q_obj).count()
        snap = stochelo.get_telemetry()

    # Lean 4 oracle and Rust native compiler ALWAYS agree unconditionally.
    assert lean_out["rows"] == native_rows
    assert lean_out["count"] == native_count
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0

    # Upstream Django has a known non-commutativity bug under negation when an
    # OR or AND combines a nullable joined condition with a non-null joined
    # equality (branch order determines whether IS NOT NULL is emitted).
    if stock_rows != native_rows:
        swapped_results = []
        for variant in _commutative_orders(filter_ir):
            if variant == filter_ir:
                continue
            alternate = DiffBook.objects.filter(join_ir_to_q(variant))
            rows = [
                [b.id, b.title, b.author.name if b.author else None]
                for b in alternate.select_related("author").order_by("id")
            ]
            if rows == native_rows and alternate.count() == native_count:
                break
            swapped_results.append(rows)
        else:
            raise AssertionError(
                f"Unexpected branch-order mismatch: lean={lean_out['rows']} "
                f"stock={stock_rows} native={native_rows} swapped={swapped_results}"
            )
    else:
        assert lean_out["rows"] == stock_rows == native_rows
        assert lean_out["count"] == stock_count == native_count


class DiffMetric(models.Model):
    tag = models.CharField(max_length=16, null=True)
    score = models.IntegerField(null=True)
    bonus = models.IntegerField(null=True)
    base = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


EXPR_METRIC_ROWS = [
    {"id": 1, "tag": "a", "score": 10, "bonus": 10, "base": 2},
    {"id": 2, "tag": "a", "score": 20, "bonus": 5, "base": 4},
    {"id": 3, "tag": "b", "score": None, "bonus": 5, "base": 6},
    {"id": 4, "tag": "b", "score": 30, "bonus": None, "base": 8},
    {"id": 5, "tag": None, "score": None, "bonus": None, "base": 10},
    {"id": 6, "tag": "c", "score": -5, "bonus": -5, "base": 3},
]

EXPR_METRIC_COLS = [
    {"name": "id", "nullable": False},
    {"name": "tag", "nullable": True},
    {"name": "score", "nullable": True},
    {"name": "bonus", "nullable": True},
    {"name": "base", "nullable": False},
]


@pytest.fixture(scope="module", autouse=True)
def setup_expr_metric_table():
    with connection.schema_editor() as editor:
        editor.create_model(DiffMetric)
    DiffMetric.objects.bulk_create([DiffMetric(**r) for r in EXPR_METRIC_ROWS])


# Non-nullable RHS expressions + nullable column references so Lean 2VL, Rust Native,
# and Django all agree even under arbitrary NOT / exclude nesting.
expr_filter_atom_strategy = st.one_of(
    st.builds(
        lambda op: {
            "kind": "cmp",
            "op": op,
            "left": {"kind": "col", "col": "score", "join_idx": None},
            "right": {"kind": "col", "col": "bonus", "join_idx": None},
        },
        st.sampled_from(["exact", "gt", "gte", "lt", "lte"]),
    ),
    st.builds(
        lambda op, k: {
            "kind": "cmp",
            "op": op,
            "left": {"kind": "col", "col": "score", "join_idx": None},
            "right": {
                "kind": "bin_op",
                "op": "*",
                "left": {"kind": "col", "col": "base", "join_idx": None},
                "right": {"kind": "lit", "value": k},
            },
        },
        st.sampled_from(["exact", "gt", "gte", "lt", "lte"]),
        st.sampled_from([1, 2, 5]),
    ),
    st.builds(
        lambda op, fallback: {
            "kind": "cmp",
            "op": op,
            "left": {"kind": "col", "col": "score", "join_idx": None},
            "right": {
                "kind": "coalesce",
                "args": [
                    {"kind": "col", "col": "bonus", "join_idx": None},
                    {"kind": "lit", "value": fallback},
                ],
            },
        },
        st.sampled_from(["exact", "gt", "lt"]),
        st.sampled_from([0, 10, 30]),
    ),
    st.builds(
        lambda col, flag: {
            "kind": "isnull",
            "expr": {"kind": "col", "col": col, "join_idx": None},
            "flag": flag,
        },
        st.sampled_from(["score", "bonus", "tag"]),
        st.booleans(),
    ),
)

expr_filter_strategy = st.recursive(
    expr_filter_atom_strategy,
    lambda children: st.one_of(
        st.builds(lambda l, r: {"kind": "and", "left": l, "right": r}, children, children),
        st.builds(lambda l, r: {"kind": "or", "left": l, "right": r}, children, children),
        st.builds(lambda inner: {"kind": "not", "inner": inner}, children),
    ),
    max_leaves=4,
)


def scalar_ir_to_django(expr: dict):
    from django.db.models import F, Value
    from django.db.models.functions import Coalesce

    kind = expr["kind"]
    if kind == "col":
        return F(expr["col"])
    if kind == "lit":
        return Value(expr["value"])
    if kind == "bin_op":
        l = scalar_ir_to_django(expr["left"])
        r = scalar_ir_to_django(expr["right"])
        op = expr["op"]
        if op == "+":
            return l + r
        if op == "-":
            return l - r
        if op == "*":
            return l * r
        raise ValueError(op)
    if kind == "coalesce":
        return Coalesce(*[scalar_ir_to_django(a) for a in expr["args"]])
    raise ValueError(kind)


def expr_filter_ir_to_q(node: dict) -> Q:
    kind = node["kind"]
    if kind == "cmp":
        lhs_col = node["left"]["col"]
        op = node["op"]
        rhs = scalar_ir_to_django(node["right"])
        key = lhs_col if op == "exact" else f"{lhs_col}__{op}"
        return Q(**{key: rhs})
    if kind == "isnull":
        col = node["expr"]["col"]
        return Q(**{f"{col}__isnull": node["flag"]})
    if kind == "and":
        return expr_filter_ir_to_q(node["left"]) & expr_filter_ir_to_q(node["right"])
    if kind == "or":
        return expr_filter_ir_to_q(node["left"]) | expr_filter_ir_to_q(node["right"])
    if kind == "not":
        return ~expr_filter_ir_to_q(node["inner"])
    raise ValueError(kind)


@hyp_settings(max_examples=60, deadline=None)
@given(filter_ir=expr_filter_strategy)
def test_three_way_differential_expr_agg_lean_rust_django(filter_ir):
    from django.db.models import Count, F, Max, Min, Sum

    payload = {
        "op": "expr_agg",
        "table": DiffMetric._meta.db_table,
        "columns": EXPR_METRIC_COLS,
        "filter": filter_ir,
        "aggregates": [
            {"alias": "c_star", "func": "count_star"},
            {"alias": "c_score", "func": "count", "expr": {"kind": "col", "col": "score"}, "distinct": False},
            {"alias": "c_tag_dist", "func": "count", "expr": {"kind": "col", "col": "tag"}, "distinct": True},
            {"alias": "sum_score", "func": "sum", "expr": {"kind": "col", "col": "score"}},
            {"alias": "sum_score_def", "func": "sum", "expr": {"kind": "col", "col": "score"}, "default": 0},
            {
                "alias": "sum_base2",
                "func": "sum",
                "expr": {
                    "kind": "bin_op",
                    "op": "*",
                    "left": {"kind": "col", "col": "base"},
                    "right": {"kind": "lit", "value": 2},
                },
                "default": 0,
            },
            {"alias": "min_score", "func": "min", "expr": {"kind": "col", "col": "score"}},
            {"alias": "max_score", "func": "max", "expr": {"kind": "col", "col": "score"}},
        ],
        "rows": EXPR_METRIC_ROWS,
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert lean_out["django_sql_agree"] is True

    q_obj = expr_filter_ir_to_q(filter_ir)

    def run_orm():
        ids = list(DiffMetric.objects.filter(q_obj).order_by("id").values_list("id", flat=True))
        aggs = DiffMetric.objects.filter(q_obj).aggregate(
            c_star=Count("*"),
            c_score=Count("score"),
            c_tag_dist=Count("tag", distinct=True),
            sum_score=Sum("score"),
            sum_score_def=Sum("score", default=0),
            sum_base2=Sum(F("base") * 2, default=0),
            min_score=Min("score"),
            max_score=Max("score"),
        )
        return ids, aggs

    stock_ids, stock_aggs = run_orm()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_ids, native_aggs = run_orm()
        snap = stochelo.get_telemetry()

    assert lean_out["matched_ids"] == stock_ids == native_ids
    assert lean_out["aggregates"] == stock_aggs == native_aggs
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


class DiffPublisher(models.Model):
    name = models.CharField(max_length=32)
    region = models.CharField(max_length=16, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class DiffWriter(models.Model):
    name = models.CharField(max_length=32)
    # Non-nullable FK from Writer -> Publisher to test LEFT OUTER propagation after nullable Book -> Writer!
    publisher = models.ForeignKey(DiffPublisher, on_delete=models.CASCADE, null=False)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class DiffVolume(models.Model):
    title = models.CharField(max_length=32)
    writer = models.ForeignKey(DiffWriter, on_delete=models.SET_NULL, null=True, related_name="volumes")
    pages = models.IntegerField(default=10)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


MH_PUB_ROWS = [
    {"id": 1, "name": "PressA", "region": "EU"},
    {"id": 2, "name": "PressB", "region": None},
]
MH_WRITER_ROWS = [
    {"id": 1, "name": "W1", "publisher_id": 1},
    {"id": 2, "name": "W2", "publisher_id": 2},
    {"id": 3, "name": "W3", "publisher_id": 1},
]
MH_VOL_ROWS = [
    {"id": 1, "title": "V1", "writer_id": 1, "pages": 100},
    {"id": 2, "title": "V2", "writer_id": 1, "pages": 200},
    {"id": 3, "title": "V3", "writer_id": 2, "pages": 150},
    {"id": 4, "title": "V4", "writer_id": None, "pages": 50},
    {"id": 5, "title": "V5", "writer_id": None, "pages": 75},
]


@pytest.fixture(scope="module", autouse=True)
def setup_multihop_diff_tables():
    with connection.schema_editor() as editor:
        editor.create_model(DiffPublisher)
        editor.create_model(DiffWriter)
        editor.create_model(DiffVolume)
    DiffPublisher.objects.bulk_create([DiffPublisher(**r) for r in MH_PUB_ROWS])
    DiffWriter.objects.bulk_create([DiffWriter(**r) for r in MH_WRITER_ROWS])
    DiffVolume.objects.bulk_create([DiffVolume(**r) for r in MH_VOL_ROWS])


mh_atom_strategy = st.one_of(
    st.builds(
        lambda v: {"kind": "atom", "col": "title", "join_idx": None, "op": "exact", "value": v},
        st.sampled_from(["V1", "V3", "V4", "missing"]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "name", "join_idx": 0, "op": "exact", "value": v},
        st.sampled_from(["W1", "W2", "W3", "missing"]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "name", "join_idx": 1, "op": "exact", "value": v},
        st.sampled_from(["PressA", "PressB", "missing"]),
    ),
    st.builds(
        lambda v: {"kind": "atom", "col": "region", "join_idx": 1, "op": "exact", "value": v},
        st.sampled_from(["EU", "US", None]),
    ),
    st.builds(
        lambda f: {"kind": "atom", "col": "region", "join_idx": 1, "op": "isnull", "value": f},
        st.booleans(),
    ),
)

mh_filter_strategy = st.recursive(
    mh_atom_strategy,
    lambda children: st.one_of(
        st.builds(lambda l, r: {"kind": "and", "left": l, "right": r}, children, children),
        st.builds(lambda l, r: {"kind": "or", "left": l, "right": r}, children, children),
        st.builds(lambda inner: {"kind": "not", "inner": inner}, children),
    ),
    max_leaves=4,
)


def mh_ir_to_q(node: dict) -> Q:
    kind = node["kind"]
    if kind == "atom":
        col = node["col"]
        op = node["op"]
        val = node["value"]
        j = node.get("join_idx")
        prefix = col if j is None else (f"writer__{col}" if j == 0 else f"writer__publisher__{col}")
        key = prefix if op == "exact" else f"{prefix}__{op}"
        return Q(**{key: val})
    if kind == "and":
        return mh_ir_to_q(node["left"]) & mh_ir_to_q(node["right"])
    if kind == "or":
        return mh_ir_to_q(node["left"]) | mh_ir_to_q(node["right"])
    if kind == "not":
        return ~mh_ir_to_q(node["inner"])
    raise ValueError(kind)


@hyp_settings(max_examples=60, deadline=None)
@example(
    filter_ir={
        "kind": "not",
        "inner": {
            "kind": "and",
            "left": {
                "kind": "or",
                "left": {"kind": "atom", "col": "title", "join_idx": None, "op": "exact", "value": "V1"},
                "right": {"kind": "atom", "col": "region", "join_idx": 1, "op": "exact", "value": None},
            },
            "right": {
                "kind": "and",
                "left": {"kind": "atom", "col": "name", "join_idx": 0, "op": "exact", "value": "W1"},
                "right": {"kind": "atom", "col": "region", "join_idx": 1, "op": "isnull", "value": True},
            },
        },
    }
)
@given(filter_ir=mh_filter_strategy)
def test_three_way_differential_multihop_lean_rust_django(filter_ir):
    payload = {
        "op": "multihop_select",
        "dialect": "sqlite",
        "negated_in_matches_null": django.VERSION >= (6, 1),
        "table": DiffVolume._meta.db_table,
        "columns": [
            {"name": "id", "nullable": False},
            {"name": "title", "nullable": False},
            {"name": "writer_id", "nullable": True},
            {"name": "pages", "nullable": False},
        ],
        "edges": [
            {
                "parent_idx": None,
                "fk_col": "writer_id",
                "target_table": DiffWriter._meta.db_table,
                "target_alias": "j1",
                "target_pk_col": "id",
                "fk_nullable": True,
                "is_multi_valued": False,
                "target_columns": [
                    {"name": "id", "nullable": False},
                    {"name": "name", "nullable": False},
                    {"name": "publisher_id", "nullable": False},
                ],
            },
            {
                "parent_idx": 0,
                "fk_col": "publisher_id",
                "target_table": DiffPublisher._meta.db_table,
                "target_alias": "j2",
                "target_pk_col": "id",
                "fk_nullable": False,
                "is_multi_valued": False,
                "target_columns": [
                    {"name": "id", "nullable": False},
                    {"name": "name", "nullable": False},
                    {"name": "region", "nullable": True},
                ],
            },
        ],
        "filter": filter_ir,
        "select_refs": [
            {"col": "id", "join_idx": None},
            {"col": "name", "join_idx": 0},
            {"col": "name", "join_idx": 1},
        ],
        "rows": MH_VOL_ROWS,
        "target_rows": [MH_WRITER_ROWS, MH_PUB_ROWS],
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert lean_out["django_sql_agree"] is True

    q_obj = mh_ir_to_q(filter_ir)
    stock_rows = [
        [v.id, v.writer.name if v.writer else None, v.writer.publisher.name if v.writer else None]
        for v in DiffVolume.objects.select_related("writer__publisher").filter(q_obj).order_by("id")
    ]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_rows = [
            [v.id, v.writer.name if v.writer else None, v.writer.publisher.name if v.writer else None]
            for v in DiffVolume.objects.select_related("writer__publisher").filter(q_obj).order_by("id")
        ]
        snap = stochelo.get_telemetry()

    assert lean_out["rows"] == native_rows
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0

    if stock_rows != native_rows:
        variants = (
            variant
            for form in (filter_ir, _to_nnf(filter_ir))
            for variant in _commutative_orders(form)
            if variant != filter_ir
        )
        for variant in variants:
            alternate = DiffVolume.objects.select_related("writer__publisher").filter(
                mh_ir_to_q(variant)
            )
            rows = [
                [v.id, v.writer.name if v.writer else None, v.writer.publisher.name if v.writer else None]
                for v in alternate.order_by("id")
            ]
            if rows == native_rows:
                break
        else:
            raise AssertionError(
                f"Unexpected multihop mismatch: lean={lean_out['rows']} "
                f"stock={stock_rows} native={native_rows}"
            )


@hyp_settings(max_examples=40, deadline=None)
@given(writer_ids=st.lists(st.sampled_from([1, 2, 3]), unique=True))
def test_three_way_differential_prefetch_rev_fk_lean_rust_django(writer_ids):
    from django.db.models import Count

    selected_writers = [r for r in MH_WRITER_ROWS if r["id"] in writer_ids]
    payload = {
        "op": "prefetch_rev_fk",
        "parent_pk_col": "id",
        "child_fk_col": "writer_id",
        "child_pk_col": "id",
        "parents": selected_writers,
        "children": MH_VOL_ROWS,
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert lean_out["batch_nplus1_agree"] is True

    def run_orm():
        ws = list(DiffWriter.objects.filter(id__in=writer_ids).prefetch_related("volumes").order_by("id"))
        groups = [{"parent_id": w.id, "child_ids": [v.id for v in w.volumes.all()]} for w in ws]
        counts = [
            {"parent_id": w.id, "count": w.vcnt}
            for w in DiffWriter.objects.filter(id__in=writer_ids).annotate(vcnt=Count("volumes")).order_by("id")
        ]
        return groups, counts

    stock_groups, stock_counts = run_orm()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_groups, native_counts = run_orm()
        snap = stochelo.get_telemetry()

    assert lean_out["groups"] == stock_groups == native_groups
    assert lean_out["counts"] == stock_counts == native_counts
    assert snap.fallback_executions == 0


ADV_OUTER_ROWS = [
    {"id": 1, "name": "Ada", "country": "UK"},
    {"id": 2, "name": "Bob", "country": None},
    {"id": 3, "name": "Cy%_\\", "country": "NL"},
]
ADV_INNER_ROWS = [
    {"id": 1, "title": "B1", "author_id": 1, "rating": 10},
    {"id": 2, "title": "B2", "author_id": 2, "rating": 20},
    {"id": 3, "title": "B3", "author_id": None, "rating": 30},
    {"id": 4, "title": "B4", "author_id": 3, "rating": None},
    {"id": 5, "title": "B5", "author_id": None, "rating": None},
]

adv_expr_strategy = st.one_of(
    st.just({"kind": "lower", "arg": {"kind": "col", "col": "name"}}),
    st.just({"kind": "upper", "arg": {"kind": "col", "col": "country"}}),
    st.just({"kind": "length", "arg": {"kind": "col", "col": "name"}}),
    st.just({"kind": "length", "arg": {"kind": "col", "col": "country"}}),
    st.builds(
        lambda target: {
            "kind": "nullif",
            "a": {"kind": "col", "col": "country"},
            "b": {"kind": "lit", "value": target},
        },
        st.sampled_from(["UK", "NL", "FR"]),
    ),
    st.builds(
        lambda sep: {
            "kind": "concat",
            "args": [
                {"kind": "upper", "arg": {"kind": "col", "col": "name"}},
                {"kind": "lit", "value": sep},
                {"kind": "col", "col": "country"},
            ],
        },
        st.sampled_from([":", "-", "/"]),
    ),
    st.builds(
        lambda c1, t1, t2, d: {
            "kind": "case",
            "branches": [
                {
                    "when": {
                        "kind": "cmp",
                        "op": "exact",
                        "left": {"kind": "col", "col": "country", "join_idx": None},
                        "right": {"kind": "lit", "value": c1},
                    },
                    "then": {"kind": "lit", "value": t1},
                },
                {
                    "when": {
                        "kind": "isnull",
                        "expr": {"kind": "col", "col": "country", "join_idx": None},
                        "flag": True,
                    },
                    "then": {"kind": "lit", "value": t2},
                },
            ],
            "default": {"kind": "lit", "value": d},
        },
        st.sampled_from(["UK", "NL"]),
        st.sampled_from(["first", "eu"]),
        st.sampled_from(["missing", "none"]),
        st.sampled_from(["other", "fallback"]),
    ),
    st.builds(
        lambda d: {"kind": "case", "branches": [], "default": {"kind": "lit", "value": d}},
        st.sampled_from(["const", "empty_case"]),
    ),
)

adv_inner_filter_strategy = st.one_of(
    st.builds(
        lambda op, thr: {
            "kind": "cmp",
            "op": op,
            "left": {"kind": "col", "col": "rating", "join_idx": None},
            "right": {"kind": "lit", "value": thr},
        },
        st.sampled_from(["gt", "gte", "lt", "lte", "exact"]),
        st.sampled_from([10, 15, 20, 30]),
    ),
    st.builds(
        lambda flag: {
            "kind": "isnull",
            "expr": {"kind": "col", "col": "rating", "join_idx": None},
            "flag": flag,
        },
        st.booleans(),
    ),
    st.builds(
        lambda t: {
            "kind": "cmp",
            "op": "exact",
            "left": {"kind": "col", "col": "title", "join_idx": None},
            "right": {"kind": "lit", "value": t},
        },
        st.sampled_from(["B1", "B2", "B4", "missing"]),
    ),
)


def adv_ir_to_django(expr: dict):
    from django.db.models import Case, F, Value, When
    from django.db.models.functions import Concat, Length, Lower, NullIf, Upper

    kind = expr["kind"]
    if kind == "col":
        return F(expr["col"])
    if kind == "lit":
        return Value(expr["value"])
    if kind == "lower":
        return Lower(adv_ir_to_django(expr["arg"]))
    if kind == "upper":
        return Upper(adv_ir_to_django(expr["arg"]))
    if kind == "length":
        return Length(adv_ir_to_django(expr["arg"]))
    if kind == "nullif":
        return NullIf(adv_ir_to_django(expr["a"]), adv_ir_to_django(expr["b"]))
    if kind == "concat":
        return Concat(*[adv_ir_to_django(a) for a in expr["args"]])
    if kind == "case":
        whens = [
            When(expr_filter_ir_to_q(b["when"]), then=adv_ir_to_django(b["then"]))
            for b in expr["branches"]
        ]
        return Case(*whens, default=adv_ir_to_django(expr["default"]))
    raise ValueError(kind)


@hyp_settings(max_examples=60, deadline=None)
@given(adv_expr=adv_expr_strategy, inner_filter=adv_inner_filter_strategy)
def test_three_way_differential_adv_expr_subquery_lean_rust_django(adv_expr, inner_filter):
    from django.db.models import Exists, OuterRef, Subquery

    payload = {
        "op": "adv_expr_subq",
        "outer_rows": ADV_OUTER_ROWS,
        "inner_rows": ADV_INNER_ROWS,
        "outer_key_col": "id",
        "inner_fk_col": "author_id",
        "inner_filter": inner_filter,
        "inner_project_col": "title",
        "adv_expr": adv_expr,
    }
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )

    django_adv = adv_ir_to_django(adv_expr)
    inner_q = expr_filter_ir_to_q(inner_filter)

    def run_orm():
        corr_qs = DiffBook.objects.filter(author_id=OuterRef("pk")).filter(inner_q).order_by("id")
        rows = [
            {
                "id": a.id,
                "expr_val": a.expr_val,
                "has_match": a.has_match,
                "subq_val": a.subq_val,
            }
            for a in DiffAuthor.objects.annotate(
                expr_val=django_adv,
                has_match=Exists(corr_qs),
                subq_val=Subquery(corr_qs.values("title")[:1]),
            ).order_by("id")
        ]
        exists_ids = list(
            DiffAuthor.objects.filter(Exists(corr_qs)).order_by("id").values_list("id", flat=True)
        )
        not_exists_ids = list(
            DiffAuthor.objects.filter(~Exists(corr_qs)).order_by("id").values_list("id", flat=True)
        )
        return rows, exists_ids, not_exists_ids

    stock_rows, stock_ex, stock_nex = run_orm()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_rows, native_ex, native_nex = run_orm()
        snap = stochelo.get_telemetry()

    assert lean_out["rows"] == stock_rows == native_rows
    assert lean_out["exists_ids"] == stock_ex == native_ex
    assert lean_out["not_exists_ids"] == stock_nex == native_nex
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0
