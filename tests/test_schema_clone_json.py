import copy
import datetime
from decimal import Decimal
import math
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-schema-clone-json-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, models, transaction
from django.db.models import Avg, Case, Count, F, Max, Min, Q, Sum, Value, When
from django.db.models.expressions import BaseExpression, Combinable, DatabaseDefault, Star
from django.db.models.query import QuerySet
from django.db.models.query_utils import FilteredRelation
from django.db.models.signals import (
    post_delete,
    post_init,
    post_save,
    pre_delete,
    pre_init,
    pre_save,
)
from django.test.utils import override_settings
import psycopg
import pytest

import stochelo
from stochelo._native import is_valid_const_json, is_valid_json_value
from stochelo.bridge import _is_valid_json_value, materialize_expr_in_iterables
from stochelo import patch as stochelo_patch
from stochelo.schema import (
    _is_valid_const_json,
    can_fast_direct_create,
    can_hydrate_model_natively,
    can_native_create,
    can_native_delete,
    get_native_schema,
    get_reverse_rels_by_accessor,
    get_reverse_rels_by_query_name,
)


class W12KindChoice(models.TextChoices):
    ALPHA = "alpha", "Alpha"
    BETA = "beta", "Beta"


class W12RankChoice(models.IntegerChoices):
    LOW = 1, "Low"
    HIGH = 2, "High"


class W12CustomQuerySet(QuerySet):
    def __init__(self, model=None, query=None, using=None, hints=None, tag="default"):
        self.pre_init_marker = f"pre:{tag}"
        super().__init__(model=model, query=query, using=using, hints=hints)
        self.post_init_marker = f"post:{tag}"

    def with_min_score(self, minimum: int):
        return self.filter(score__gte=minimum)


class W12Category(models.Model):
    name = models.CharField(max_length=64)
    priority = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_category"
        ordering = ["priority", "id"]


class W12LegacyNode(models.Model):
    owner = models.ForeignKey(
        "self", default=1, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+"
    )
    slug = models.CharField(max_length=32, unique=True)
    parent = models.ForeignKey(
        "self", null=True, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+"
    )
    reference = models.ForeignKey(
        "self", to_field="slug", null=True, db_constraint=False, on_delete=models.DO_NOTHING,
        related_name="+",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_legacy_node"


class W12Item(models.Model):
    category = models.ForeignKey(
        W12Category, null=True, on_delete=models.SET_NULL, related_name="items"
    )
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    payload = models.JSONField(null=True, default=dict)
    encoded_payload = models.JSONField(null=True, encoder=DjangoJSONEncoder)

    objects = W12CustomQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_item"
        ordering = ["id"]


class W12OrderedByParent(models.Model):
    category = models.ForeignKey(
        W12Category, on_delete=models.CASCADE, related_name="ordered_children"
    )
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_ordered_by_parent"
        ordering = ["category", "id"]


class W12SignalTarget(models.Model):
    name = models.CharField(max_length=64)
    count = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_signal_target"
        ordering = ["id"]


class W12OtherSignalModel(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_other_signal_model"
        ordering = ["id"]


_W12_MODELS = [
    W12LegacyNode,
    W12Category,
    W12Item,
    W12OrderedByParent,
    W12SignalTarget,
    W12OtherSignalModel,
]


def _ref_py_is_valid_json_key(key) -> bool:
    if key is None:
        return True
    t = type(key)
    if t is str or t is int or t is bool:
        return True
    if t is float:
        return math.isfinite(key)
    if isinstance(key, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False
    if isinstance(key, (str, int, bool)):
        return True
    if isinstance(key, float):
        return math.isfinite(key)
    return False


def _ref_py_is_valid_json_value(value, _seen: set[int] | None = None) -> bool:
    if value is None:
        return True
    t = type(value)
    if t is bool or t is int or t is str:
        return True
    if t is float:
        return math.isfinite(value)
    if isinstance(value, (BaseExpression, Combinable, QuerySet, DatabaseDefault)):
        return False
    if t is list or t is tuple or isinstance(value, (list, tuple)):
        if _seen is None:
            _seen = set()
        vid = id(value)
        if vid in _seen:
            return False
        _seen.add(vid)
        try:
            return all(_ref_py_is_valid_json_value(v, _seen) for v in value)
        finally:
            _seen.remove(vid)
    if t is dict or isinstance(value, dict):
        if _seen is None:
            _seen = set()
        vid = id(value)
        if vid in _seen:
            return False
        _seen.add(vid)
        try:
            return all(
                _ref_py_is_valid_json_key(k) and _ref_py_is_valid_json_value(v, _seen)
                for k, v in value.items()
            )
        finally:
            _seen.remove(vid)
    if isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _ref_py_is_valid_const_json(value, _seen: set[int] | None = None) -> bool:
    if value is None or type(value) in (bool, int, str):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) in (list, tuple):
        if _seen is None:
            _seen = set()
        vid = id(value)
        if vid in _seen:
            return False
        _seen.add(vid)
        try:
            return all(_ref_py_is_valid_const_json(item, _seen) for item in value)
        finally:
            _seen.remove(vid)
    if type(value) is dict:
        if _seen is None:
            _seen = set()
        vid = id(value)
        if vid in _seen:
            return False
        _seen.add(vid)
        try:
            return all(type(k) is str and _ref_py_is_valid_const_json(v, _seen) for k, v in value.items())
        finally:
            _seen.remove(vid)
    return False


def _register_alias(alias: str, cfg: dict) -> None:
    full_cfg = {
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
        "USER": "",
        "PASSWORD": "",
        "HOST": "",
        "PORT": "",
        "TEST": {},
        **cfg,
    }
    connections.settings[alias] = full_cfg
    settings.DATABASES[alias] = full_cfg


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", ""),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="module", autouse=True)
def _create_w12_sqlite_tables():
    with connections["default"].schema_editor() as editor:
        for mdl in _W12_MODELS:
            editor.create_model(mdl)
    yield
    with connections["default"].schema_editor() as editor:
        for mdl in reversed(_W12_MODELS):
            editor.delete_model(mdl)


@pytest.fixture(autouse=True)
def _clean_w12_sqlite_tables():
    for mdl in reversed(_W12_MODELS):
        mdl.objects.all().delete()


@pytest.fixture(scope="module")
def pg_alias():
    if not _pg_available():
        pytest.skip("PostgreSQL 18 not reachable")
    alias = "w12_pg"
    _register_alias(
        alias,
        {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "USER": os.environ.get("PGUSER", ""),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
        },
    )
    conn = connections[alias]
    with conn.cursor() as cur:
        for mdl in reversed(_W12_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{mdl._meta.db_table}" CASCADE')
    with conn.schema_editor() as editor:
        for mdl in _W12_MODELS:
            editor.create_model(mdl)
    yield alias
    with conn.cursor() as cur:
        for mdl in reversed(_W12_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{mdl._meta.db_table}" CASCADE')
    conn.close()


def _seed_items(using: str = "default"):
    c1 = W12Category.objects.using(using).create(name="books", priority=2)
    c2 = W12Category.objects.using(using).create(name="music", priority=1)
    i1 = W12Item.objects.using(using).create(
        category=c1,
        name="alpha",
        score=10,
        active=True,
        payload={"tag": "a", "nums": [1, 2, 3], "nested": {"ok": True}},
        encoded_payload={"when": datetime.date(2025, 1, 2)},
    )
    i2 = W12Item.objects.using(using).create(
        category=c2,
        name="beta",
        score=25,
        active=False,
        payload={"tag": "b", "nums": [4, 5], "nested": {"ok": False}},
        encoded_payload={"amt": Decimal("12.50")},
    )
    i3 = W12Item.objects.using(using).create(
        category=None,
        name="gamma",
        score=40,
        active=True,
        payload={"tag": "c", "nums": [], "nested": None},
        encoded_payload=None,
    )
    return (c1, c2), (i1, i2, i3)


def test_rust_json_validation_exact_parity():
    assert _is_valid_json_value is is_valid_json_value
    assert _is_valid_const_json is is_valid_const_json

    class SubInt(int):
        pass

    class SubStr(str):
        pass

    class SubFloat(float):
        pass

    class SubList(list):
        pass

    class SubTuple(tuple):
        pass

    class SubDict(dict):
        pass

    class ExprStr(str, Combinable):
        pass

    class ExprInt(int, Combinable):
        pass

    class ExprList(list, Combinable):
        pass

    shared_leaf = [1, {"k": "v"}]
    shared_dag = [shared_leaf, shared_leaf, {"copy": shared_leaf}]

    cyc_list: list = []
    cyc_list.append(cyc_list)

    cyc_dict: dict = {}
    cyc_dict["self"] = cyc_dict

    mutual_list: list = [{}]
    mutual_list[0]["back"] = mutual_list

    tup_cyc = ([],)
    tup_cyc[0].append(tup_cyc)

    sub_cyc_list = SubList()
    sub_cyc_list.append(sub_cyc_list)

    sub_cyc_dict = SubDict()
    sub_cyc_dict["self"] = sub_cyc_dict

    cases = [
        None,
        True,
        False,
        0,
        -42,
        10**100,
        "",
        "hello",
        "unicode-\u2603",
        0.0,
        -0.0,
        3.14159,
        float("nan"),
        float("inf"),
        float("-inf"),
        [],
        (),
        {},
        [1, "a", True, False, None, 2.5],
        (1, ("nested", [None, 3.0])),
        {"a": 1, "b": [1, 2, {"c": True}]},
        {1: "int-key", None: "none-key", True: "bool-key", 1.5: "float-key"},
        {float("nan"): "bad-key"},
        {float("inf"): "bad-key"},
        {(1, 2): "tuple-key"},
        {object(): "obj-key"},
        {"ok": [1, float("nan")]},
        {"ok": {"inner": float("-inf")}},
        SubInt(7),
        SubStr("sub"),
        W12KindChoice.ALPHA,
        W12RankChoice.HIGH,
        SubFloat(1.25),
        SubFloat("nan"),
        SubFloat("inf"),
        SubList([1, SubStr("x"), W12RankChoice.LOW]),
        SubList([1, float("nan")]),
        SubTuple((1, "a")),
        SubDict({"k": SubInt(3), SubStr("sk"): W12KindChoice.BETA}),
        SubDict({(1, 2): "bad"}),
        {"choice": W12KindChoice.ALPHA, "rank": W12RankChoice.HIGH},
        F("score"),
        Value(1),
        W12Item.objects.all(),
        DatabaseDefault(Value(1)),
        ExprStr("expr"),
        ExprInt(1),
        ExprList([1, 2]),
        {ExprStr("k"): 1},
        {"k": F("score")},
        [Value(1)],
        Decimal("1.23"),
        uuid.uuid4(),
        b"bytes",
        {1, 2},
        frozenset({1}),
        datetime.date(2025, 1, 1),
        object(),
        shared_dag,
        cyc_list,
        cyc_dict,
        mutual_list,
        tup_cyc,
        sub_cyc_list,
        sub_cyc_dict,
    ]

    for val in cases:
        assert is_valid_json_value(val) is _ref_py_is_valid_json_value(val), f"json_value mismatch for {val!r}"
        assert is_valid_const_json(val) is _ref_py_is_valid_const_json(val), f"const_json mismatch for {val!r}"

    # Verify deep non-cyclic nesting well beyond recursion fast-path threshold (64).
    deep_exact: list = [1]
    for _ in range(250):
        deep_exact = [deep_exact]
    assert is_valid_json_value(deep_exact) is True
    assert is_valid_const_json(deep_exact) is True

    deep_bad: list = [float("nan")]
    for _ in range(250):
        deep_bad = [deep_bad]
    assert is_valid_json_value(deep_bad) is False
    assert is_valid_const_json(deep_bad) is False

    deep_sub: list = [SubStr("leaf")]
    for _ in range(250):
        deep_sub = [deep_sub]
    assert is_valid_json_value(deep_sub) is True
    assert is_valid_const_json(deep_sub) is False

    deep_dict: dict = {"leaf": 42}
    for _ in range(200):
        deep_dict = {"n": deep_dict}
    assert is_valid_json_value(deep_dict) is True
    assert is_valid_const_json(deep_dict) is True


def test_json_writes_and_filters_sqlite_and_pg(pg_alias):
    for using in ("default", pg_alias):
        for mdl in reversed(_W12_MODELS):
            mdl.objects.using(using).all().delete()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            obj = W12Item.objects.using(using).create(
                name="j1",
                score=5,
                payload={"kind": W12KindChoice.ALPHA, "rank": W12RankChoice.HIGH, "vals": [1, 2]},
                encoded_payload={"d": datetime.date(2025, 5, 6)},
            )
            W12Item.objects.using(using).bulk_create(
                [
                    W12Item(name="j2", score=6, payload={"kind": "beta", "vals": [3]}),
                    W12Item(name="j3", score=7, payload={"kind": "alpha", "vals": [1, 2]}),
                ]
            )
            matched = list(
                W12Item.objects.using(using)
                .filter(payload__kind=W12KindChoice.ALPHA)
                .order_by("name")
                .values_list("name", flat=True)
            )
            assert matched == ["j1", "j3"]
            assert W12Item.objects.using(using).filter(
                payload={"kind": "alpha", "rank": 2, "vals": [1, 2]}
            ).count() == 1
            W12Item.objects.using(using).filter(pk=obj.pk).update(payload={"updated": [True, None]})
            obj.refresh_from_db(using=using)
            assert obj.payload == {"updated": [True, None]}
            snap = stochelo.get_telemetry()
            assert snap.native_executions > 0


def test_get_native_schema_ordering_and_dep_mutation_invalidation():
    assert get_native_schema(None) is None
    assert get_native_schema(123) is None
    assert get_native_schema(W12Item(name="inst")) is None

    orig_cat_ord = list(W12Category._meta.ordering)
    orig_item_ord = list(W12Item._meta.ordering)
    orig_child_ord = list(W12OrderedByParent._meta.ordering)
    try:
        s_item_1 = get_native_schema(W12Item)
        assert s_item_1 is not None
        assert get_native_schema(W12Item) is s_item_1
        assert s_item_1.default_ordering == ((None, "id", False),)

        # In-place list mutation on Meta.ordering must immediately invalidate.
        W12Item._meta.ordering.append("-score")
        s_item_2 = get_native_schema(W12Item)
        assert s_item_2 is not None and s_item_2 is not s_item_1
        assert s_item_2.default_ordering == ((None, "id", False), (None, "score", True))

        # Switching to tuple ordering and empty ordering must invalidate cleanly.
        W12Item._meta.ordering = ("-name",)
        s_item_3 = get_native_schema(W12Item)
        assert s_item_3 is not None and s_item_3 is not s_item_2
        assert s_item_3.default_ordering == ((None, "name", True),)
        assert get_native_schema(W12Item) is s_item_3

        W12Item._meta.ordering = []
        s_item_4 = get_native_schema(W12Item)
        assert s_item_4 is not None and s_item_4 is not s_item_3
        assert s_item_4.default_ordering == ()
        assert get_native_schema(W12Item) is s_item_4

        # Mutating empty ordering in-place must also invalidate.
        W12Item._meta.ordering.append("score")
        s_item_5 = get_native_schema(W12Item)
        assert s_item_5 is not None and s_item_5 is not s_item_4
        assert s_item_5.default_ordering == ((None, "score", False),)

        # Dependent FK model ordering invalidation (in-place and replacement).
        s_child_1 = get_native_schema(W12OrderedByParent)
        assert s_child_1 is not None
        assert get_native_schema(W12OrderedByParent) is s_child_1
        assert s_child_1.default_ordering == (
            ("category", "priority", False),
            ("category", "id", False),
            (None, "id", False),
        )

        W12Category._meta.ordering[0] = "-priority"
        s_child_2 = get_native_schema(W12OrderedByParent)
        assert s_child_2 is not None and s_child_2 is not s_child_1
        assert s_child_2.default_ordering == (
            ("category", "priority", True),
            ("category", "id", False),
            (None, "id", False),
        )

        # Verify relation maps cache hit and content.
        rev_q = get_reverse_rels_by_query_name(get_native_schema(W12Category))
        rev_a = get_reverse_rels_by_accessor(get_native_schema(W12Category))
        assert "items" in rev_q and "items" in rev_a
        assert get_reverse_rels_by_query_name(get_native_schema(W12Category)) is rev_q
    finally:
        W12Category._meta.ordering = orig_cat_ord
        W12Item._meta.ordering = orig_item_ord
        W12OrderedByParent._meta.ordering = orig_child_ord
        get_native_schema(W12Category)
        get_native_schema(W12Item)
        get_native_schema(W12OrderedByParent)


def test_dynamic_signal_connect_disconnect_and_same_len_swap_invalidation():
    schema = get_native_schema(W12SignalTarget)
    assert schema is not None
    assert can_hydrate_model_natively(schema) is True
    assert can_fast_direct_create(schema) is True
    assert can_native_create(schema) == (True, None)
    assert can_native_delete(schema) == (True, None)

    events: list[str] = []

    def other_recv(sender, **kwargs):
        events.append("other")

    def target_pre_init(sender, **kwargs):
        events.append("pre_init")

    def target_post_init(sender, **kwargs):
        events.append("post_init")

    def target_pre_save(sender, **kwargs):
        events.append("pre_save")

    def target_post_save(sender, **kwargs):
        events.append("post_save")

    def target_pre_delete(sender, **kwargs):
        events.append("pre_delete")

    # 1. Connect on unrelated model: target remains fast & caches NO_RECEIVERS.
    post_init.connect(other_recv, sender=W12OtherSignalModel)
    try:
        assert can_hydrate_model_natively(schema) is True
        assert can_fast_direct_create(schema) is True
        # Call again to hit cached NO_RECEIVERS fast path.
        assert can_hydrate_model_natively(schema) is True
        assert can_fast_direct_create(schema) is True
    finally:
        post_init.disconnect(other_recv, sender=W12OtherSignalModel)

    # 2. Same-length receiver swap: disconnect from Other, connect to Target!
    post_init.connect(other_recv, sender=W12OtherSignalModel)
    assert can_hydrate_model_natively(schema) is True
    post_init.disconnect(other_recv, sender=W12OtherSignalModel)
    post_init.connect(target_post_init, sender=W12SignalTarget)
    try:
        assert can_hydrate_model_natively(schema) is False
        assert can_fast_direct_create(schema) is False
        with stochelo.patch_django():
            W12SignalTarget.objects.create(name="sig1", count=1)
            list(W12SignalTarget.objects.all())
        assert events.count("post_init") >= 2
    finally:
        post_init.disconnect(target_post_init, sender=W12SignalTarget)

    assert can_hydrate_model_natively(schema) is True
    assert can_fast_direct_create(schema) is True

    # 3. pre_init connect + disconnect
    events.clear()
    pre_init.connect(target_pre_init, sender=W12SignalTarget)
    try:
        assert can_hydrate_model_natively(schema) is False
        assert can_fast_direct_create(schema) is False
    finally:
        pre_init.disconnect(target_pre_init, sender=W12SignalTarget)
    assert can_hydrate_model_natively(schema) is True
    assert can_fast_direct_create(schema) is True

    # 4. pre_save and post_save dynamic connect + disconnect
    events.clear()
    pre_save.connect(target_pre_save, sender=W12SignalTarget)
    post_save.connect(target_post_save, sender=W12SignalTarget)
    try:
        assert can_hydrate_model_natively(schema) is True
        assert can_fast_direct_create(schema) is False
        assert can_native_create(schema) == (True, None)
        with stochelo.patch_django():
            obj = W12SignalTarget.objects.create(name="sig2", count=2)
        assert "pre_save" in events and "post_save" in events
        assert obj.pk is not None
    finally:
        pre_save.disconnect(target_pre_save, sender=W12SignalTarget)
        post_save.disconnect(target_post_save, sender=W12SignalTarget)
    assert can_fast_direct_create(schema) is True

    # 5. pre_delete dynamic connect + disconnect
    pre_delete.connect(target_pre_delete, sender=W12SignalTarget)
    try:
        assert can_native_delete(schema) == (False, "has_signals")
    finally:
        pre_delete.disconnect(target_pre_delete, sender=W12SignalTarget)
    assert can_native_delete(schema) == (True, None)

    # 6. Global receiver (sender=None) invalidates immediately
    post_init.connect(target_post_init, sender=None)
    try:
        assert can_hydrate_model_natively(schema) is False
    finally:
        post_init.disconnect(target_post_init, sender=None)
    assert can_hydrate_model_natively(schema) is True


def test_values_and_values_list_fast_path_bypass_and_parity(monkeypatch):
    _seed_items("default")

    def _run_queries():
        return {
            "values_empty": list(W12Item.objects.values()),
            "values_id": list(W12Item.objects.values("id")),
            "values_pk": list(W12Item.objects.values("pk")),
            "values_two": list(W12Item.objects.values("id", "name")),
            "values_three": list(W12Item.objects.values("id", "name", "score")),
            "values_fk_name": list(W12Item.objects.values("category")),
            "values_fk_attname": list(W12Item.objects.values("category_id")),
            "values_dup": list(W12Item.objects.values("name", "name")),
            "values_filtered": list(W12Item.objects.filter(score__gt=10).values("id", "name")),
            "values_after_only": list(W12Item.objects.only("name").values("id")),
            "values_after_defer": list(W12Item.objects.defer("name").values("id", "score")),
            "values_chained": list(W12Item.objects.values("id").values("name")),
            "vl_empty": list(W12Item.objects.values_list()),
            "vl_flat_empty": list(W12Item.objects.values_list(flat=True)),
            "vl_flat_id": list(W12Item.objects.values_list("id", flat=True)),
            "vl_flat_pk": list(W12Item.objects.values_list("pk", flat=True)),
            "vl_flat_fk": list(W12Item.objects.values_list("category", flat=True)),
            "vl_two": list(W12Item.objects.values_list("id", "name")),
            "vl_named_one": list(W12Item.objects.values_list("name", named=True)),
            "vl_named_two": list(W12Item.objects.values_list("id", "name", named=True)),
            "vl_named_three": list(W12Item.objects.values_list("id", "name", "score", named=True)),
            "vl_filtered_flat": list(
                W12Item.objects.filter(active=True).order_by("-score").values_list("id", flat=True)
            ),
        }

    stock_results = _run_queries()

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        # Prove build_native_select_fields is NOT called for local concrete field projections.
        def _forbidden_select_builder(*args, **kwargs):
            raise AssertionError("build_native_select_fields must be bypassed on local concrete fields")

        with monkeypatch.context() as mp:
            mp.setattr(stochelo_patch, "build_native_select_fields", _forbidden_select_builder)
            native_results = _run_queries()
        assert native_results == stock_results
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == len(stock_results)

    # Complex projections (annotations, group_by, filtered relations, duplicate named, joins)
    # must bypass the local fast path and still match stock Django identically.
    def _run_complex():
        return {
            "group_by_agg": list(
                W12Item.objects.values("active")
                .annotate(total=Sum("score"), cnt=Count("id"))
                .order_by("active")
            ),
            "annotated_values": list(
                W12Item.objects.annotate(doubled=F("score") * 2).values("name", "doubled")
            ),
            "joined_values": list(W12Item.objects.values("name", "category__name")),
            "vl_named_dup": list(W12Item.objects.values_list("name", "name", named=True)),
            "fr_values": list(
                W12Category.objects.annotate(
                    active_items=FilteredRelation("items", condition=Q(items__active=True))
                )
                .values("name", "active_items__name")
                .order_by("name", "active_items__name")
            ),
        }

    stock_complex = _run_complex()
    with stochelo.patch_django():
        assert _run_complex() == stock_complex


@pytest.fixture(params=["default", "pg_alias"])
def legacy_nodes(request):
    alias = "default" if request.param == "default" else request.getfixturevalue("pg_alias")
    rows = W12LegacyNode.objects.using(alias)
    rows.all().delete()
    rows.bulk_create([
        W12LegacyNode(id=1, slug="root"),
        W12LegacyNode(id=2, slug="linked", parent_id=1, reference_id="root"),
        W12LegacyNode(id=3, slug="missing", parent_id=99, owner_id=99, reference_id="unknown"),
    ])
    return rows.order_by("id")


def test_select_related_only_joins_when_fetching_models(legacy_nodes):
    def scenario():
        rows = legacy_nodes.select_related("owner")
        with transaction.atomic(using=rows.db):
            result = (
                [(row.pk, row.owner.slug) for row in rows.all()],
                [row.pk for row in rows.iterator(chunk_size=1)],
                rows.count(),
                rows.filter(id=3).exists(),
                list(rows.values_list("owner__pk", flat=True)),
                list(rows.filter(owner__slug="root").values_list("id", flat=True)),
                list(rows.select_related(None).values_list("id", flat=True)),
                rows.aggregate(total=Count("id")),
                rows.filter(id=3).update(slug="changed"),
                legacy_nodes.get(id=3).slug,
            )
            transaction.set_rollback(True, using=rows.db)
            return result

    expected = scenario()
    assert expected == (
        [(1, "root"), (2, "root")], [1, 2], 3, True, [1, 1, 99], [1, 2], [1, 2, 3],
        {"total": 3}, 1, "changed",
    )
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_foreign_key_filter_targets(legacy_nodes):
    def scenario():
        rows = legacy_nodes
        return (
            list(rows.filter(parent__pk=99).values_list("id", flat=True)),
            list(rows.filter(reference__slug__in=["unknown"]).values_list("id", flat=True)),
            list(rows.exclude(parent__id=99).values_list("id", flat=True)),
            list(rows.filter(parent__pk__isnull=True).values_list("id", flat=True)),
            list(rows.filter(parent=F("parent__pk")).values_list("id", flat=True)),
            list(rows.filter(parent_id=99).exclude(parent__slug="missing").values_list("id", flat=True)),
            list(rows.exclude(parent__slug="missing").filter(parent__pk=99).values_list("id", flat=True)),
            list(
                rows.alias(active=FilteredRelation("reference", condition=Q(reference__slug="root")))
                .filter(parent__exact=99)
                .exclude(parent__slug="missing")
                .values_list("id", flat=True)
            ),
        )

    expected = scenario()
    assert expected == ([3], [3], [1, 2], [1], [2, 3], [], [], [])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_foreign_key_filter_writes(legacy_nodes):
    def scenario():
        rows = legacy_nodes
        with transaction.atomic(using=rows.db):
            targets = rows.filter(parent__pk=99)
            joined = targets.select_related("parent")
            prejoined = rows.select_related("parent").filter(parent__pk=99)
            result = (
                [row.pk for row in joined],
                [row.pk for row in prejoined],
                joined.all().count(),
                prejoined.all().count(),
                rows.filter(parent=99).exclude(parent__slug="missing").update(slug="unexpected"),
                targets.update(slug="changed"),
                list(rows.values_list("id", "slug")),
            )
            transaction.set_rollback(True, using=rows.db)
            return result

    expected = scenario()
    assert expected == ([], [], 1, 1, 0, 1, [(1, "root"), (2, "linked"), (3, "changed")])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("path", ["parent__pk", "reference__slug"])
def test_update_rejects_joined_case_condition(legacy_nodes, path):
    def scenario():
        rows = legacy_nodes
        condition = Q(**{path + "__isnull": True}) | Q(id=2)
        value = Value(7, output_field=W12LegacyNode._meta.pk)
        assignment = Case(When(condition, then=value), default=F("parent_id"))
        with pytest.raises(FieldError) as exc:
            rows.update(parent_id=assignment)
        assert str(exc.value) == "Joined field references are not permitted in this query"
        node = rows.get(pk=2)
        node.slug = Case(When(condition, then=Value("changed")), default=F("slug"))
        with pytest.raises(FieldError) as saved:
            node.save(using=rows.db, update_fields=["slug"])
        assert str(saved.value) == str(exc.value)
        assert rows.get(pk=2).slug == "linked"
        assert list(rows.values_list("parent_id", flat=True)) == [None, 1, 99]

    scenario()
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario()


def test_update_allows_local_case_condition_and_target_value(legacy_nodes):
    def scenario():
        rows = legacy_nodes
        with transaction.atomic(using=rows.db):
            value = Value(7, output_field=W12LegacyNode._meta.pk)
            assignment = Case(When(parent__isnull=True, then=value), default=F("parent__pk"))
            assert rows.update(parent_id=assignment) == 3
            assert list(rows.values_list("parent_id", flat=True)) == [7, 1, 99]
            transaction.set_rollback(True, using=rows.db)

    scenario()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        scenario()
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("python_filter", [False, True])
def test_nested_filter_parent_joins(legacy_nodes, monkeypatch, python_filter):
    rows = legacy_nodes
    rows.create(id=4, slug="leaf", parent_id=3)

    def scenario():
        has_parent = Q(parent__isnull=False)
        owner = Q(parent__owner__slug="root")
        either = rows.filter(Q(parent_id=99) | owner)
        excluded = rows.filter(has_parent & ~owner)
        with transaction.atomic(using=rows.db):
            results = (
                list(either.values_list("id", flat=True)),
                list(excluded.values_list("id", flat=True)),
                list(rows.filter(has_parent).exclude(owner).values_list("id", flat=True)),
                list(rows.filter(parent__owner__isnull=True).values_list("id", flat=True)),
                either.update(reference_id="first"),
                excluded.update(reference_id="second"),
                list(rows.values_list("reference_id", flat=True)),
            )
            transaction.set_rollback(True, using=rows.db)
            return results

    expected = scenario()
    assert expected == ([2], [4], [], [1, 3], 1, 1, [None, "first", "unknown", "second"])
    if python_filter:
        monkeypatch.setattr(stochelo_patch.NativeQueryPlan, "apply_filter_fast", lambda *args: None)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("python_filter", [False, True])
def test_nested_filter_joins_when_fetching_related_models(legacy_nodes, monkeypatch, python_filter):
    rows = legacy_nodes
    rows.create(id=4, slug="leaf", parent_id=3, owner_id=99)

    def scenario():
        has_parent = Q(parent__isnull=False)
        key = Q(parent__owner_id=99)
        root = Q(parent__owner__slug="root")
        parent = rows.filter(has_parent)
        queries = (
            rows.filter(has_parent | key),
            parent | rows.filter(key),
            parent & rows.filter(parent__slug="missing"),
            parent | rows.filter(root),
            rows.filter(owner_id=F("parent__owner__pk")),
        )
        return [[node.pk for node in q.select_related("parent__owner")] for q in queries]

    expected = scenario()
    assert expected == [[2, 4], [2], [4], [2], [2, 4]]
    if python_filter:
        monkeypatch.setattr(stochelo_patch.NativeQueryPlan, "apply_filter_fast", lambda *args: None)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("python_filter", [False, True])
def test_filter_after_queryset_intersection_preserves_aliases(legacy_nodes, monkeypatch, python_filter):
    rows = legacy_nodes

    def scenario():
        present = rows.filter(parent__isnull=False)
        missing = (rows.exclude(parent__slug="linked") & present).filter(parent_id=99)
        with transaction.atomic(using=rows.db):
            results = (
                list(missing.values_list("pk", flat=True)),
                list(missing.select_related("parent")),
                missing.update(reference_id="changed"),
                rows.get(pk=3).reference_id,
            )
            transaction.set_rollback(True, using=rows.db)
            return results

    expected = scenario()
    assert expected == ([3], [], 1, "changed")
    if python_filter:
        monkeypatch.setattr(stochelo_patch.NativeQueryPlan, "apply_filter_fast", lambda *args: None)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario() == expected
        stochelo.reset_telemetry()
        strict = rows.filter(parent__slug="root") & rows.filter(parent__isnull=False)
        assert list(strict.filter(parent_id=1).values_list("pk", flat=True)) == [2]
        assert stochelo.get_telemetry().fallback_executions == 0


def test_queryset_key_combinations_keep_alias_scope(legacy_nodes):
    def scenario():
        rows = legacy_nodes
        missing = rows.filter(parent__pk=99)
        unmatched = rows.exclude(parent__slug="root")
        both = missing & unmatched
        either = rows.filter(parent__isnull=False) ^ rows.filter(id=1)
        with transaction.atomic(using=rows.db):
            result = (
                list(both.values_list("id", flat=True)),
                list((unmatched & missing).values_list("id", flat=True)),
                [row.pk for row in (rows.filter(id=3) & missing).select_related("parent")],
                [row.pk for row in either.select_related("parent")],
                list(
                    rows.exclude(Q(parent__pk__isnull=True) & Q(parent__slug__isnull=True))
                    .values_list("id", flat=True)
                ),
                both.update(slug="changed"),
                list(rows.values_list("id", "slug")),
            )
            transaction.set_rollback(True, using=rows.db)
            return result

    expected = scenario()
    assert expected == ([3], [3], [3], [2], [2], 1, [(1, "root"), (2, "linked"), (3, "changed")])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_queryset_or_preserves_required_joins(legacy_nodes):
    def scenario():
        rows = legacy_nodes
        missing = rows.filter(id=3)
        owners = rows.filter(owner__slug="root")
        parents = rows.filter(parent__slug="root")
        with transaction.atomic(using=rows.db):
            selected = owners | missing
            result = (
                list(selected.values_list("id", flat=True)),
                list((missing | owners).values_list("id", flat=True)),
                list((parents | missing).values_list("id", flat=True)),
                selected.count(),
                selected.update(parent_id=7),
                list(rows.values_list("id", "parent_id")),
            )
            transaction.set_rollback(True, using=rows.db)
            return result

    expected = scenario()
    assert expected == ([1, 2], [1, 2], [2, 3], 2, 2, [(1, 7), (2, 7), (3, 99)])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_foreign_key_target_columns(legacy_nodes):
    def scenario():
        return (
            list(legacy_nodes.values_list("parent__pk", "reference__slug")),
            list(legacy_nodes.values_list("parent__id", "parent__slug", "reference__id")),
            list(legacy_nodes.annotate(target=F("reference__slug")).values_list("target", flat=True)),
            legacy_nodes.aggregate(parents=Count("parent__id"), refs=Count("reference__slug")),
            list(legacy_nodes.order_by(F("parent__pk").desc(nulls_last=True)).values_list("pk", flat=True)),
            list(legacy_nodes.values_list("parent__pk", "parent__slug", "parent_id")),
            list(legacy_nodes.values("parent", "parent_id", "parent__pk")),
        )

    expected = scenario()
    assert expected[0] == [(None, None), (1, "root"), (99, "unknown")]
    assert expected[1][-1] == (99, None, None)
    assert expected[2][-1] == "unknown"
    assert expected[3] == {"parents": 2, "refs": 2}
    assert expected[4] == [3, 2, 1]
    assert expected[5][-1] == (99, None, 99)
    assert expected[6][-1] == {"parent": 99, "parent_id": 99, "parent__pk": 99}
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_values_and_values_list_postgres_parity(pg_alias):
    for mdl in reversed(_W12_MODELS):
        mdl.objects.using(pg_alias).all().delete()
    _seed_items(pg_alias)

    def _run():
        return {
            "vl_id": list(W12Item.objects.using(pg_alias).values_list("id", flat=True)),
            "vl_pk": list(W12Item.objects.using(pg_alias).values_list("pk", flat=True)),
            "v_two": list(W12Item.objects.using(pg_alias).values("id", "name")),
            "vl_named": list(W12Item.objects.using(pg_alias).values_list("id", "name", named=True)),
            "v_empty": list(W12Item.objects.using(pg_alias).values()),
        }

    stock = _run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert _run() == stock
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == 5


def test_custom_queryset_subclass_init_clone_deepcopy_and_router():
    _seed_items("default")
    with stochelo.patch_django():
        qs = W12CustomQuerySet(model=W12Item, tag="alpha")
        assert qs.pre_init_marker == "pre:alpha"
        assert qs.post_init_marker == "post:alpha"

        chained = qs.with_min_score(20)
        assert isinstance(chained, W12CustomQuerySet)
        assert chained.pre_init_marker == "pre:alpha"
        assert chained.post_init_marker == "post:alpha"
        assert list(chained.values_list("name", flat=True)) == ["beta", "gamma"]

        # Ensure source queryset cache/joins/attrs remain isolated from clones.
        _ = list(qs)
        assert qs._result_cache is not None
        cloned = qs._clone()
        assert cloned._result_cache is None
        assert cloned.pre_init_marker == "pre:alpha"
        assert cloned.post_init_marker == "post:alpha"

        v_qs = chained.values("id", "name")
        assert isinstance(v_qs, W12CustomQuerySet)
        assert v_qs.pre_init_marker == "pre:alpha"
        assert v_qs.post_init_marker == "post:alpha"

        deep = copy.deepcopy(chained)
        assert isinstance(deep, W12CustomQuerySet)
        assert deep.pre_init_marker == "pre:alpha"
        assert deep.post_init_marker == "post:alpha"
        assert deep._result_cache is None
        assert list(deep.values_list("name", flat=True)) == ["beta", "gamma"]

        # Verify _resolve_qs_db respects dynamic DATABASE_ROUTERS override.
        routed_calls: list[str] = []

        class _TestRouter:
            def db_for_read(self, model, **hints):
                routed_calls.append(model._meta.model_name)
                return "default"

            def db_for_write(self, model, **hints):
                routed_calls.append(f"w:{model._meta.model_name}")
                return "default"

        assert stochelo_patch._resolve_qs_db(qs) == "default"
        with override_settings(DATABASE_ROUTERS=[_TestRouter()]):
            assert stochelo_patch._resolve_qs_db(qs) == "default"
            assert stochelo_patch._resolve_qs_db(qs, for_write=True) == "default"
            assert "w12item" in routed_calls and "w:w12item" in routed_calls
        # Fast path resumes cleanly after override exits.
        assert stochelo_patch._resolve_qs_db(qs) == "default"


def test_materialize_expr_in_iterables_fast_path_and_generator_preservation(pg_alias):
    for expr in (
        F("score"),
        Value(7),
        Star(),
        Count("id"),
        Count("*"),
        Sum("score"),
        Avg("score"),
        Min("score"),
        Max("score"),
    ):
        res, changed = materialize_expr_in_iterables(expr)
        assert res is expr
        assert changed is False

    # Generator inside Count(..., filter=Q(id__in=...)) MUST still be materialized.
    gen_expr = Count("id", filter=Q(id__in=(x for x in [1, 2, 3])))
    mat_expr, changed = materialize_expr_in_iterables(gen_expr)
    assert changed is True
    assert mat_expr is not gen_expr
    mat_q = mat_expr.filter.source_expressions[0]
    assert mat_q.children[0][1] == [1, 2, 3]

    # Generator inside nested Case/When inside Sum MUST still be materialized.
    nested_expr = Sum(Case(When(score__in=(x for x in [10, 25]), then=F("score")), default=Value(0)))
    mat_nested, nested_changed = materialize_expr_in_iterables(nested_expr)
    assert nested_changed is True
    assert mat_nested is not nested_expr

    # End-to-end execution parity on SQLite and live PostgreSQL 18.
    for using in ("default", pg_alias):
        for mdl in reversed(_W12_MODELS):
            mdl.objects.using(using).all().delete()
        _, (i1, i2, i3) = _seed_items(using)
        target_ids = [i1.pk, i3.pk]

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            agg_res = W12Item.objects.using(using).aggregate(
                matched_cnt=Count("id", filter=Q(id__in=(x for x in target_ids))),
                matched_sum=Sum(
                    Case(
                        When(id__in=(x for x in target_ids), then=F("score")),
                        default=Value(0),
                    )
                ),
            )
            assert agg_res == {"matched_cnt": 2, "matched_sum": 50}

            ann_qs = W12Category.objects.using(using).annotate(
                hit=Count("items", filter=Q(items__id__in=(x for x in target_ids)))
            ).order_by("id")
            first_pass = list(ann_qs.values_list("name", "hit"))
            second_pass = list(ann_qs._clone().values_list("name", "hit"))
            assert first_pass == [("books", 1), ("music", 0)]
            assert second_pass == first_pass
