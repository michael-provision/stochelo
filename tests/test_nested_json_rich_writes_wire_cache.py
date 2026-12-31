import datetime
import decimal
from decimal import Decimal
import os
import uuid
import warnings

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-njw-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, connections, models, transaction
from django.db.models import Exists, Lookup, OuterRef, Q, Transform
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Lower
from django.test import override_settings
from django.test.utils import register_lookup
from django.utils import timezone
import pytest

import stochelo
from stochelo import bridge, patch
from stochelo.schema import get_native_schema


class NjwJsonKeyChoice(models.TextChoices):
    ALPHA = "a", "Alpha"
    BETA = "b", "Beta"


class NjwGrandParent(models.Model):
    label = models.CharField(max_length=64)
    data = models.JSONField(encoder=DjangoJSONEncoder, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_grandparent"
        ordering = ["id"]


class NjwParent(models.Model):
    grandparent = models.ForeignKey(
        NjwGrandParent,
        null=True,
        on_delete=models.SET_NULL,
        related_name="parents",
    )
    name = models.CharField(max_length=64)
    data = models.JSONField(encoder=DjangoJSONEncoder, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_parent"
        ordering = ["id"]


class NjwJsonItem(models.Model):
    parent = models.ForeignKey(
        NjwParent,
        null=True,
        on_delete=models.SET_NULL,
        related_name="items",
    )
    code = models.CharField(max_length=64)
    data = models.JSONField(null=True)
    encoded_data = models.JSONField(encoder=DjangoJSONEncoder, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_json_item"
        ordering = ["id"]


class NjwRichLedger(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    slug = models.CharField(max_length=64, unique=True)
    amount = models.DecimalField(max_digits=14, decimal_places=4, null=True)
    hi_prec = models.DecimalField(max_digits=40, decimal_places=6, null=True)
    event_date = models.DateField(null=True)
    event_time = models.TimeField(null=True)
    event_dt = models.DateTimeField(null=True)
    meta = models.JSONField(encoder=DjangoJSONEncoder, default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_rich_ledger"
        ordering = ["slug"]


class NjwUnnestRich(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    slug = models.CharField(max_length=64, unique=True)
    amount = models.DecimalField(max_digits=16, decimal_places=4)
    event_date = models.DateField(null=True)
    event_time = models.TimeField(null=True)
    event_dt = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_unnest_rich"
        ordering = ["slug"]


class NjwNoTzModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    title = models.CharField(max_length=64)
    score = models.IntegerField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    due_date = models.DateField()
    due_time = models.TimeField()
    payload = models.JSONField()
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_njw_no_tz"
        ordering = ["score"]


NJW_MODELS = (
    NjwGrandParent,
    NjwParent,
    NjwJsonItem,
    NjwRichLedger,
    NjwUnnestRich,
    NjwNoTzModel,
)
NJW_DROP_TABLES = (
    "stochelo_njw_json_item",
    "stochelo_njw_parent",
    "stochelo_njw_grandparent",
    "stochelo_njw_rich_ledger",
    "stochelo_njw_unnest_rich",
    "stochelo_njw_no_tz",
)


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
        **cfg,
    }
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn._close()
            conn.connection = None
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in NJW_MODELS:
            ed.create_model(mdl)


def _pg_base_cfg(engine: str) -> dict:
    cfg = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _seed_json_data(alias: str) -> None:
    gp1 = NjwGrandParent.objects.using(alias).create(
        label="gp1",
        data={
            "nested": {"sub": {"x": 1, "y": 2, "0": "zero"}, "a": 10},
            "items": [{"price": 100, "rate": 5}, {"rate": 7}],
        },
    )
    gp2 = NjwGrandParent.objects.using(alias).create(
        label="gp2",
        data={"nested": {"sub": {"x": 1}}, "other": True},
    )
    gp_null = NjwGrandParent.objects.using(alias).create(label="gp_null", data=None)

    p1 = NjwParent.objects.using(alias).create(
        grandparent=gp1,
        name="p1",
        data={
            "nested": {"a": 1, "b": None, "sub": {"x": 1, "y": 2}},
            "items": [{"price": 10}, {"rate": 2}],
            "a.b": {"k$1": 1, 'q"w': 2, "sp ce": 3, "caf\u00e9": 4, "100%s": 5, "[0]": 6},
        },
    )
    p2 = NjwParent.objects.using(alias).create(
        grandparent=gp2,
        name="p2",
        data={"other": 1, "nested": {"c": 3}},
    )
    p3 = NjwParent.objects.using(alias).create(
        grandparent=gp_null,
        name="p3",
        data={"nested": None},
    )
    p4 = NjwParent.objects.using(alias).create(
        grandparent=None,
        name="p4",
        data={"nested": [1, 2]},
    )
    p5 = NjwParent.objects.using(alias).create(
        grandparent=gp1,
        name="p5",
        data={"nested": "scalar-text"},
    )
    p6 = NjwParent.objects.using(alias).create(
        grandparent=gp2,
        name="p6",
        data=None,
    )

    items_data = [
        (p1, "i1", p1.data),
        (p2, "i2", p2.data),
        (p3, "i3", p3.data),
        (p4, "i4", p4.data),
        (p5, "i5", p5.data),
        (p6, "i6", None),
        (None, "i7", {"nested": {"b": 99, "1": "one"}, "items": [{"other": 1}, {"price": 5}]}),
        (None, "i8", {"other": 9}),
    ]
    for parent, code, payload in items_data:
        NjwJsonItem.objects.using(alias).create(
            parent=parent,
            code=code,
            data=payload,
            encoded_data=payload,
        )

    NjwNoTzModel.objects.using(alias).bulk_create(
        [
            NjwNoTzModel(
                id=uuid.uuid4(),
                title=f"row-{i}",
                score=i,
                amount=Decimal(f"{i}.25"),
                due_date=datetime.date(2025, 6, 1 + (i % 20)),
                due_time=datetime.time(9 + (i % 10), 15, 0),
                payload={"idx": i, "tags": ["a", "b"]},
                active=(i % 2 == 0),
            )
            for i in range(5)
        ]
    )


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    _seed_json_data(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "njw_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    _seed_json_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "njw_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in NJW_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        _seed_json_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in NJW_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "njw_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        conn.ensure_connection()
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"Unified PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_parity(fn, *, use_direct_wire: bool = False, check_wire_zero_fallbacks: bool = True):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected ORM fallback: {snap}"
    assert snap.native_executions > 0
    if use_direct_wire and check_wire_zero_fallbacks:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions > 0
    return native, snap, wire_snap


# =============================================================================
# Feature 1: Nested JSON Path has_keys, has_any_keys, has_key
# =============================================================================


def _run_nested_json_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    is_pg = connections[alias].vendor == "postgresql"

    def run_all():
        qs = NjwJsonItem.objects.using(alias)
        pqs = NjwParent.objects.using(alias)
        return (
            # Nested object path on plain JSONField AND JSONField(encoder=DjangoJSONEncoder)
            list(qs.filter(data__nested__has_any_keys=["a", "b"]).values_list("code", flat=True)),
            list(qs.filter(encoded_data__nested__has_any_keys=["a", "b"]).values_list("code", flat=True)),
            list(qs.filter(data__nested__sub__has_keys=["x", "y"]).values_list("code", flat=True)),
            list(qs.filter(encoded_data__nested__sub__has_keys=["x", "y"]).values_list("code", flat=True)),
            # Array-indexed nested path (positive & negative index)
            list(qs.filter(data__items__0__has_any_keys=["price", "rate"]).values_list("code", flat=True)),
            list(qs.filter(**{"data__items__-1__has_any_keys": ["rate", "price"]}).values_list("code", flat=True)),
            list(qs.filter(encoded_data__items__0__has_any_keys=["price", "rate"]).values_list("code", flat=True)),
            # Special characters in both prefix segments and checked keys
            list(
                qs.filter(
                    **{
                        "data__a.b__has_keys": [
                            "k$1",
                            "sp ce",
                            "caf\u00e9",
                            "100%s",
                            "[0]",
                        ]
                    }
                ).values_list("code", flat=True)
            ),
            list(
                qs.filter(
                    **{
                        "data__a.b__has_keys": [
                            "k$1",
                            'q"w',
                            "sp ce",
                            "caf\u00e9",
                            "100%s",
                            "[0]",
                        ]
                    }
                ).values_list("code", flat=True)
            ),
            list(
                qs.filter(**{"encoded_data__a.b__has_any_keys": ["100%s", "missing"]}).values_list(
                    "code", flat=True
                )
            ),
            # Integer keys & TextChoices str subclass & dict / dict.keys() / set / tuple RHS
            list(qs.filter(data__nested__has_any_keys=[1, "a"]).values_list("code", flat=True)),
            list(qs.filter(data__nested__has_key=NjwJsonKeyChoice.ALPHA).values_list("code", flat=True)),
            list(
                qs.filter(encoded_data__nested__has_key=NjwJsonKeyChoice.BETA).values_list(
                    "code", flat=True
                )
            ),
            list(
                qs.filter(data__nested__has_any_keys={"a": 1, "b": 2}.keys()).values_list(
                    "code", flat=True
                )
            ),
            list(qs.filter(data__nested__has_any_keys={"a": 1, "b": 2}).values_list("code", flat=True)),
            list(qs.filter(data__nested__has_keys=("a", "b")).values_list("code", flat=True)),
            # 1-hop & 2-hop FK nested JSON paths (nullable FKs!)
            list(qs.filter(parent__data__nested__sub__has_keys=["x", "y"]).values_list("code", flat=True)),
            list(
                qs.filter(
                    parent__grandparent__data__nested__sub__has_keys=["x", "y", 0]
                ).values_list("code", flat=True)
            ),
            list(
                qs.filter(
                    parent__grandparent__data__items__0__has_any_keys=["price", "missing"]
                ).values_list("code", flat=True)
            ),
            # Negation (~Q, exclude) with NULL columns, missing intermediate keys, non-object intermediates, nullable FKs
            list(qs.filter(~Q(data__nested__has_any_keys=["a", "b"])).values_list("code", flat=True)),
            list(qs.exclude(data__nested__has_any_keys=["a", "b"]).values_list("code", flat=True)),
            list(qs.filter(~Q(parent__data__nested__has_any_keys=["a", "b"])).values_list("code", flat=True)),
            list(qs.exclude(parent__data__nested__sub__has_keys=["x", "y"]).values_list("code", flat=True)),
            list(
                qs.filter(
                    ~Q(parent__grandparent__data__nested__sub__has_keys=["x", "y"])
                ).values_list("code", flat=True)
            ),
            # OR composition
            list(
                qs.filter(
                    Q(data__nested__sub__has_keys=["x", "y"])
                    | Q(data__items__1__has_any_keys=["price"])
                ).values_list("code", flat=True)
            ),
            # Reverse FK positive and negated antijoin
            list(pqs.filter(items__data__nested__has_any_keys=["a", "c"]).values_list("name", flat=True)),
            list(pqs.exclude(items__data__nested__has_any_keys=["a", "c"]).values_list("name", flat=True)),
            # Nested isnull on JSONField(encoder=DjangoJSONEncoder)
            list(qs.filter(encoded_data__nested__sub__isnull=False).values_list("code", flat=True)),
            list(qs.filter(encoded_data__nested__sub__isnull=True).values_list("code", flat=True)),
        )

    res, _, _ = _assert_parity(run_all, use_direct_wire=use_direct_wire)
    assert res[0] == ["i1", "i7"]
    assert res[1] == ["i1", "i7"]
    assert res[2] == ["i1"]
    assert res[4] == ["i1"]
    assert res[7] == ["i1"]
    if is_pg:
        assert res[8] == ["i1"]
    assert "i6" in res[19]  # NULL column retained under ~Q
    assert "i6" in res[21]  # NULL parent/data retained under ~Q(fk__data__nested__...)
    assert "i7" in res[21]  # NULL FK retained under ~Q(fk__data__nested__...)

    # Empty key list edge case matches stock Django
    if is_pg:
        stock_empty = (
            list(NjwJsonItem.objects.using(alias).filter(data__nested__has_keys=[]).values_list("code", flat=True)),
            list(NjwJsonItem.objects.using(alias).filter(data__nested__has_any_keys=[]).values_list("code", flat=True)),
        )
        with stochelo.patch_django():
            nat_empty = (
                list(NjwJsonItem.objects.using(alias).filter(data__nested__has_keys=[]).values_list("code", flat=True)),
                list(NjwJsonItem.objects.using(alias).filter(data__nested__has_any_keys=[]).values_list("code", flat=True)),
            )
        assert nat_empty == stock_empty
    else:
        with pytest.raises(DatabaseError):
            list(NjwJsonItem.objects.using(alias).filter(data__nested__has_keys=[]))
        with stochelo.patch_django():
            with pytest.raises(DatabaseError):
                list(NjwJsonItem.objects.using(alias).filter(data__nested__has_keys=[]))

    # Custom lookup registered on KeyTransform falls back cleanly and matches Django
    class _AlwaysFalseHasAnyKeys(Lookup):
        lookup_name = "has_any_keys"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    KeyTransform.register_lookup(_AlwaysFalseHasAnyKeys)
    try:
        stock_custom = list(
            NjwJsonItem.objects.using(alias)
            .filter(data__nested__has_any_keys=["a", "b"])
            .values_list("code", flat=True)
        )
        with stochelo.patch_django():
            nat_custom = list(
                NjwJsonItem.objects.using(alias)
                .filter(data__nested__has_any_keys=["a", "b"])
                .values_list("code", flat=True)
            )
        assert stock_custom == []
        assert nat_custom == stock_custom
    finally:
        KeyTransform._unregister_lookup(_AlwaysFalseHasAnyKeys)


def _parents_with_keys(alias):
    items = NjwJsonItem.objects.using(alias).filter(
        Q(data__nested__has_key="b") | Q(data__nested__sub__has_key="y"),
        parent_id=OuterRef("pk"),
    )
    return NjwParent.objects.using(alias).filter(Exists(items))


@pytest.mark.parametrize(
    "fixture,direct",
    [("sqlite_db", False), ("sqlite_unified_db", True), ("pg_db", False), ("pg_unified_db", True)],
)
def test_correlated_json_keys_bind_without_replay(request, fixture, direct, monkeypatch):
    alias = request.getfixturevalue(fixture)

    def names():
        return list(_parents_with_keys(alias).values_list("name", flat=True))

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected query replay")

    monkeypatch.setattr(patch, "_validated_outer_ops", unexpected)
    monkeypatch.setattr(bridge, "_replay_inner_ops_with_outer", unexpected)
    result, _, _ = _assert_parity(names, use_direct_wire=direct)
    assert result == ["p1"]


def test_correlated_json_keys_respect_registered_lookup(sqlite_db):
    class NeverHasKey(Lookup):
        lookup_name = "has_key"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    def names():
        return list(_parents_with_keys(sqlite_db).values_list("name", flat=True))

    with stochelo.patch_django():
        assert names() == ["p1"]
        with register_lookup(KeyTransform, NeverHasKey):
            assert names() == []
        assert names() == ["p1"]


@pytest.mark.parametrize("suffix,value", [("exact", 1), ("gt", 0), ("isnull", False)])
def test_json_key_lookup_override(sqlite_db, suffix, value):
    class NeverMatches(Lookup):
        lookup_name = suffix
        prepare_rhs = False

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    def found():
        return NjwJsonItem.objects.using(sqlite_db).filter(
            **{f"data__nested__a__{suffix}": value}
        ).exists()

    original = KeyTransform.get_class_lookups()[suffix]
    with stochelo.patch_django():
        assert found()
        KeyTransform.register_lookup(NeverMatches)
        try:
            assert not found()
        finally:
            KeyTransform.register_lookup(original)
        assert found()


def test_registered_json_lookup_is_not_a_key(sqlite_db):
    class AlwaysMatches(Lookup):
        lookup_name = "always_matches"

        def as_sql(self, compiler, connection):
            return "1 = 1", []

    field = NjwJsonItem._meta.get_field("data")
    with register_lookup(field, AlwaysMatches), stochelo.patch_django():
        items = NjwJsonItem.objects.using(sqlite_db)
        assert items.filter(data__nested__always_matches=True).count() == items.count()


@pytest.mark.parametrize("fixture", ["sqlite_db", "pg_db"])
def test_json_path_transform_controls_writes(request, fixture):
    alias = request.getfixturevalue(fixture)
    field = NjwJsonItem._meta.get_field("data")

    class OtherKey(KeyTransform):
        lookup_name = "nested"

        def __init__(self, lhs):
            super().__init__("absent", lhs)

    def selected():
        return NjwJsonItem.objects.using(alias).filter(data__nested__has_key="b")

    def writes():
        with transaction.atomic(using=alias):
            changed = selected().update(code="changed")
            removed, _ = selected().delete()
            transaction.set_rollback(True, using=alias)
        return changed, removed

    with stochelo.patch_django():
        assert selected().count() == 2
    with register_lookup(field, OtherKey):
        expected = writes()
        assert expected == (0, 0)
        with stochelo.patch_django():
            assert writes() == expected
            assert list(_parents_with_keys(alias)) == []


@pytest.mark.parametrize("on_transform", [False, True])
def test_nested_json_transform_controls_projection(sqlite_db, on_transform):
    class OtherKey(KeyTransform):
        lookup_name = "sub"

        def __init__(self, lhs):
            super().__init__("absent", lhs)

    def project():
        items = NjwJsonItem.objects.using(sqlite_db).filter(code="i1")
        return list(items.values_list("data__nested__sub", flat=True))

    target = KeyTransform if on_transform else NjwJsonItem._meta.get_field("data")
    with register_lookup(target, OtherKey):
        expected = project()
        assert expected == [None]
        with stochelo.patch_django():
            assert project() == expected


def test_njw_nested_json_sqlite(sqlite_db):
    _run_nested_json_suite(sqlite_db, use_direct_wire=False)


def test_njw_nested_json_sqlite_unified(sqlite_unified_db):
    _run_nested_json_suite(sqlite_unified_db, use_direct_wire=True)


def test_njw_nested_json_pg(pg_db):
    _run_nested_json_suite(pg_db, use_direct_wire=False)


def test_njw_nested_json_pg_unified(pg_unified_db):
    _run_nested_json_suite(pg_unified_db, use_direct_wire=True)


# =============================================================================
# Feature 2: Rich String Write Coercion (Decimal, Date, Time, DateTime)
# =============================================================================


def _run_rich_string_writes_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    is_pg = connections[alias].vendor == "postgresql"
    NjwRichLedger.objects.using(alias).all().delete()
    NjwUnnestRich.objects.using(alias).all().delete()

    # 1. Exact Python attribute parity on create() before refresh_from_db
    stock_obj = NjwRichLedger.objects.using(alias).create(
        slug="stock-attr",
        amount="100.50",
        hi_prec="12345.678901",
        event_date="2025-06-15",
        event_time="14:30:00",
        event_dt="2025-06-15T14:30:00Z",
        meta={"src": "stock"},
    )
    stock_flt = NjwRichLedger.objects.using(alias).create(
        slug="stock-flt",
        amount=1.25,
        hi_prec=0,
    )
    stock_attrs = (
        (type(stock_obj.amount), stock_obj.amount),
        (type(stock_obj.event_date), stock_obj.event_date),
        (type(stock_obj.event_time), stock_obj.event_time),
        (type(stock_obj.event_dt), stock_obj.event_dt),
        (type(stock_flt.amount), stock_flt.amount),
        (type(stock_flt.hi_prec), stock_flt.hi_prec),
    )
    stock_obj.refresh_from_db()
    stock_flt.refresh_from_db()
    stock_refreshed = (
        stock_obj.amount,
        stock_obj.hi_prec,
        stock_obj.event_date,
        stock_obj.event_time,
        stock_obj.event_dt,
        stock_flt.amount,
        stock_flt.hi_prec,
    )
    NjwRichLedger.objects.using(alias).all().delete()

    big_hi_prec = "1234567890123456789012345678901234.123456"

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()

        # create() with string & float & int rich values
        nat_obj = NjwRichLedger.objects.using(alias).create(
            slug="nat-attr",
            amount="100.50",
            hi_prec="12345.678901",
            event_date="2025-06-15",
            event_time="14:30:00",
            event_dt="2025-06-15T14:30:00Z",
            meta={"src": "native"},
        )
        nat_flt = NjwRichLedger.objects.using(alias).create(
            slug="nat-flt",
            amount=1.25,
            hi_prec=0,
        )
        nat_attrs = (
            (type(nat_obj.amount), nat_obj.amount),
            (type(nat_obj.event_date), nat_obj.event_date),
            (type(nat_obj.event_time), nat_obj.event_time),
            (type(nat_obj.event_dt), nat_obj.event_dt),
            (type(nat_flt.amount), nat_flt.amount),
            (type(nat_flt.hi_prec), nat_flt.hi_prec),
        )
        assert nat_attrs == stock_attrs

        nat_obj.refresh_from_db()
        nat_flt.refresh_from_db()
        nat_refreshed = (
            nat_obj.amount,
            nat_obj.hi_prec,
            nat_obj.event_date,
            nat_obj.event_time,
            nat_obj.event_dt,
            nat_flt.amount,
            nat_flt.hi_prec,
        )
        assert nat_refreshed == stock_refreshed

        # High-precision DecimalField(max_digits=40, decimal_places=6) under localcontext(prec=64)
        with decimal.localcontext() as ctx:
            ctx.prec = 64
            hp_obj = NjwRichLedger.objects.using(alias).create(
                slug="hi-prec",
                amount="-0.25",
                hi_prec=big_hi_prec,
                event_date="2025-07-04",
                event_time="08:05:09.123456",
                event_dt="2025-07-04 10:05:09+02:00",
                meta={"prec": 64},
            )
            hp_obj.refresh_from_db()
            assert hp_obj.amount == Decimal("-0.2500")
            if is_pg:
                assert hp_obj.hi_prec == Decimal(big_hi_prec)
            assert hp_obj.event_date == datetime.date(2025, 7, 4)
            assert hp_obj.event_time == datetime.time(8, 5, 9, 123456)
            assert hp_obj.event_dt == datetime.datetime(
                2025, 7, 4, 8, 5, 9, tzinfo=datetime.timezone.utc
            )

        # save() update with string rich values
        nat_obj.amount = "250.75"
        nat_obj.event_date = "2025-08-01"
        nat_obj.event_time = "23:59:59"
        nat_obj.event_dt = "2025-08-01T23:59:59Z"
        nat_obj.save()
        nat_obj.refresh_from_db()
        assert nat_obj.amount == Decimal("250.7500")
        assert nat_obj.event_date == datetime.date(2025, 8, 1)
        assert nat_obj.event_time == datetime.time(23, 59, 59)
        assert nat_obj.event_dt == datetime.datetime(
            2025, 8, 1, 23, 59, 59, tzinfo=datetime.timezone.utc
        )

        # QuerySet.update() with string rich values (scientific notation & whitespace too)
        upd_cnt = NjwRichLedger.objects.using(alias).filter(slug="nat-flt").update(
            amount="1e2",
            hi_prec=" 42.5 ",
            event_date="2025-09-10",
            event_time="06:30",
            event_dt="2025-09-10T06:30:00Z",
        )
        assert upd_cnt == 1
        nat_flt.refresh_from_db()
        assert nat_flt.amount == Decimal("100.0000")
        assert nat_flt.hi_prec == Decimal("42.500000")
        assert nat_flt.event_date == datetime.date(2025, 9, 10)
        assert nat_flt.event_time == datetime.time(6, 30, 0)

        # bulk_create + bulk_create(update_conflicts=True) with DecimalField + JSONField + UUIDField PK + auto_now_add
        bulk_rows = [
            NjwRichLedger(
                slug="bc-1",
                amount="10.25",
                hi_prec="999.000001",
                event_date="2025-01-01",
                event_time="01:02:03",
                event_dt="2025-01-01T01:02:03Z",
                meta={"v": 1},
            ),
            NjwRichLedger(
                slug="bc-2",
                amount="-5.50",
                hi_prec="0",
                event_date="2025-02-02",
                event_time="04:05:06",
                event_dt="2025-02-02T04:05:06Z",
                meta={"v": 2},
            ),
        ]
        NjwRichLedger.objects.using(alias).bulk_create(bulk_rows)
        assert bulk_rows[0].amount == "10.25"
        assert bulk_rows[0].created_at is not None

        # Upsert existing + insert new via bulk_create(update_conflicts=True)
        upsert_rows = [
            NjwRichLedger(
                slug="bc-1",
                amount="99.99",
                hi_prec="123.456000",
                event_date="2025-11-11",
                event_time="11:11:11",
                event_dt="2025-11-11T11:11:11Z",
                meta={"v": 10},
            ),
            NjwRichLedger(
                slug="bc-3",
                amount="0.0001",
                hi_prec="1.000000",
                event_date="2025-12-12",
                event_time="12:12:12",
                event_dt="2025-12-12T12:12:12Z",
                meta={"v": 3},
            ),
        ]
        NjwRichLedger.objects.using(alias).bulk_create(
            upsert_rows,
            update_conflicts=True,
            unique_fields=["slug"],
            update_fields=["amount", "hi_prec", "event_date", "event_time", "event_dt", "meta"],
        )
        bc1 = NjwRichLedger.objects.using(alias).get(slug="bc-1")
        assert bc1.amount == Decimal("99.9900")
        assert bc1.hi_prec == Decimal("123.456000")
        assert bc1.event_date == datetime.date(2025, 11, 11)
        assert bc1.meta == {"v": 10}

        # bulk_update with string rich values
        bc1.amount = "300.125"
        bc1.event_date = "2026-01-15"
        bc1.event_time = "15:45:00"
        bc1.event_dt = "2026-01-15T15:45:00Z"
        updated_bulk = NjwRichLedger.objects.using(alias).bulk_update(
            [bc1], ["amount", "event_date", "event_time", "event_dt"]
        )
        assert updated_bulk == 1
        bc1.refresh_from_db()
        assert bc1.amount == Decimal("300.1250")
        assert bc1.event_date == datetime.date(2026, 1, 15)

        # PG UNNEST-eligible bulk_create + update_conflicts (no JSONField) with string rich values
        unnest_rows = [
            NjwUnnestRich(
                slug="u1",
                amount="12.3456",
                event_date="2025-03-03",
                event_time="03:03:03",
                event_dt="2025-03-03T03:03:03Z",
            ),
            NjwUnnestRich(
                slug="u2",
                amount="-7.50",
                event_date="2025-04-04",
                event_time="04:04:04",
                event_dt="2025-04-04T04:04:04Z",
            ),
        ]
        NjwUnnestRich.objects.using(alias).bulk_create(unnest_rows)
        NjwUnnestRich.objects.using(alias).bulk_create(
            [
                NjwUnnestRich(
                    slug="u1",
                    amount="88.00",
                    event_date="2025-05-05",
                    event_time="05:05:05",
                    event_dt="2025-05-05T05:05:05Z",
                ),
                NjwUnnestRich(
                    slug="u3",
                    amount="0",
                    event_date="2025-06-06",
                    event_time="06:06:06",
                    event_dt="2025-06-06T06:06:06Z",
                ),
            ],
            update_conflicts=True,
            unique_fields=["slug"],
            update_fields=["amount", "event_date", "event_time", "event_dt"],
        )
        assert NjwUnnestRich.objects.using(alias).get(slug="u1").amount == Decimal("88.0000")
        assert NjwUnnestRich.objects.using(alias).get(slug="u3").amount == Decimal("0.0000")

        # Filter queries using rich string values (including direct wire when enabled)
        if use_direct_wire:
            with stochelo.direct_driver():
                assert list(
                    NjwUnnestRich.objects.using(alias)
                    .filter(amount="88.00", event_date="2025-05-05")
                    .values_list("slug", flat=True)
                ) == ["u1"]
                assert list(
                    NjwUnnestRich.objects.using(alias)
                    .filter(
                        amount__gte="0",
                        event_time="06:06:06",
                        event_dt="2025-06-06T06:06:06Z",
                    )
                    .values_list("slug", flat=True)
                ) == ["u3"]
        else:
            assert list(
                NjwUnnestRich.objects.using(alias)
                .filter(amount="88.00", event_date="2025-05-05")
                .values_list("slug", flat=True)
            ) == ["u1"]

        # USE_TZ=False naive ISO datetime string & date-only string writes natively
        with override_settings(USE_TZ=False):
            naive_obj = NjwUnnestRich.objects.using(alias).create(
                slug="u-naive",
                amount="1.50",
                event_date="2025-06-15",
                event_time="14:30:00",
                event_dt="2025-06-15 14:30:00",
            )
            naive_date_only = NjwUnnestRich.objects.using(alias).create(
                slug="u-naive-d",
                amount="2.50",
                event_dt="2025-06-16",
            )
            naive_obj.refresh_from_db()
            naive_date_only.refresh_from_db()
            assert naive_obj.event_dt == datetime.datetime(2025, 6, 15, 14, 30, 0)
            assert naive_date_only.event_dt == datetime.datetime(2025, 6, 16, 0, 0, 0)

        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected ORM fallbacks: {snap}"
        if use_direct_wire:
            assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallbacks: {wire_snap}"

    # 2. Invalid strings & non-finite values raise exact Django ValidationError; naive datetime under USE_TZ=True warns
    with stochelo.patch_django():
        for bad_dec in ("not-a-decimal", "NaN", "Infinity", "-Inf", "", float("nan"), float("inf")):
            with pytest.raises(ValidationError):
                NjwRichLedger.objects.using(alias).create(slug="bad-dec", amount=bad_dec)

        for bad_date in ("2025-02-30", "not-a-date", ""):
            with pytest.raises(ValidationError):
                NjwRichLedger.objects.using(alias).create(slug="bad-date", event_date=bad_date)

        for bad_time in ("25:00:00", "not-a-time", ""):
            with pytest.raises(ValidationError):
                NjwRichLedger.objects.using(alias).create(slug="bad-time", event_time=bad_time)

        for bad_dt in ("2025-02-30T00:00:00Z", "not-a-dt", ""):
            with pytest.raises(ValidationError):
                NjwRichLedger.objects.using(alias).create(slug="bad-dt", event_dt=bad_dt)

        # Naive datetime string under USE_TZ=True must still emit RuntimeWarning
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            warn_obj = NjwRichLedger.objects.using(alias).create(
                slug="warn-naive-dt",
                amount="1.00",
                event_dt="2025-06-15 14:30:00",
            )
        assert any(
            issubclass(w.category, RuntimeWarning) and "received a naive datetime" in str(w.message)
            for w in caught
        ), f"Expected naive datetime RuntimeWarning, got {caught}"
        warn_obj.refresh_from_db()
        assert warn_obj.event_dt == datetime.datetime(
            2025, 6, 15, 14, 30, 0, tzinfo=datetime.timezone.utc
        )

        # Aware datetime string under USE_TZ=False matches stock Django per backend:
        # SQLite raises ValueError; PostgreSQL accepts aware timestamps in timestamptz columns.
        with override_settings(USE_TZ=False):
            if not is_pg:
                with pytest.raises(ValueError):
                    NjwRichLedger.objects.using(alias).create(
                        slug="aware-under-notz",
                        event_dt="2025-06-15T14:30:00Z",
                    )
            else:
                aware_pg = NjwRichLedger.objects.using(alias).create(
                    slug="aware-under-notz",
                    amount="1.00",
                    event_dt="2025-06-15T14:30:00Z",
                )
                aware_pg.refresh_from_db()
                assert aware_pg.event_dt is not None
                assert aware_pg.event_dt.tzinfo is None


def test_njw_rich_string_writes_sqlite(sqlite_db):
    _run_rich_string_writes_suite(sqlite_db, use_direct_wire=False)


def test_njw_rich_string_writes_sqlite_unified(sqlite_unified_db):
    _run_rich_string_writes_suite(sqlite_unified_db, use_direct_wire=True)


def test_njw_rich_string_writes_pg(pg_db):
    _run_rich_string_writes_suite(pg_db, use_direct_wire=False)


def test_njw_rich_string_writes_pg_unified(pg_unified_db):
    _run_rich_string_writes_suite(pg_unified_db, use_direct_wire=True)


# =============================================================================
# Feature 3: Wire Cache Invalidation, PyOnceLock Consistency & Live Lookup Guard
# =============================================================================


def _run_wire_cache_and_lookup_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    # 1. Verify schema.has_tz_sensitive_field classification
    no_tz_schema = get_native_schema(NjwNoTzModel)
    rich_tz_schema = get_native_schema(NjwUnnestRich)
    assert no_tz_schema is not None and no_tz_schema.has_tz_sensitive_field is False
    assert rich_tz_schema is not None and rich_tz_schema.has_tz_sensitive_field is True

    # 2. Repeated rich direct-wire reads (exercises PyOnceLock warm cache across queries)
    def run_rich_reads():
        out = []
        for _ in range(3):
            rows = list(NjwNoTzModel.objects.using(alias).filter(active=True).order_by("score"))
            out.append(
                [
                    (r.id, r.title, r.score, r.amount, r.due_date, r.due_time, r.payload, r.active)
                    for r in rows
                ]
            )
        return out

    _assert_parity(run_rich_reads, use_direct_wire=use_direct_wire)

    # 3. Runtime override_settings(USE_TZ=..., TIME_ZONE=...) and timezone.override(...)
    NjwUnnestRich.objects.using(alias).all().delete()
    NjwUnnestRich.objects.using(alias).create(
        slug="tz-probe",
        amount="55.25",
        event_date="2025-06-15",
        event_time="12:00:00",
        event_dt="2025-06-15T12:00:00Z",
    )

    def fetch_tz_row():
        r = NjwUnnestRich.objects.using(alias).get(slug="tz-probe")
        return (r.id, r.amount, r.event_date, r.event_time, r.event_dt)

    # UTC active -> direct wire runs cleanly
    with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
        with timezone.override("UTC"):
            _assert_parity(fetch_tz_row, use_direct_wire=use_direct_wire)

        # Non-UTC active timezone -> cache key changes, falls back safely from wire, exact parity!
        with timezone.override("America/New_York"):
            stock_ny = fetch_tz_row()
            with stochelo.patch_django():
                if use_direct_wire:
                    with stochelo.direct_driver():
                        nat_ny = fetch_tz_row()
                else:
                    nat_ny = fetch_tz_row()
            assert nat_ny == stock_ny

        # Back to UTC -> direct wire resumes with 0 fallbacks
        with timezone.override("UTC"):
            _assert_parity(fetch_tz_row, use_direct_wire=use_direct_wire)

    # Non-TZ model stays native & direct-wire even while timezone.override is non-UTC!
    with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
        with timezone.override("Asia/Tokyo"):
            _assert_parity(run_rich_reads, use_direct_wire=use_direct_wire)

    # 4. Live FieldSpec.has_standard_exact_lookup reactivity for class & instance lookups
    score_spec = no_tz_schema.fields_by_lookup_name["score"]
    title_spec = no_tz_schema.fields_by_lookup_name["title"]
    assert score_spec.has_standard_exact_lookup is True
    assert title_spec.has_standard_exact_lookup is True

    class _AlwaysFalseExact(Lookup):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    class _ExactTransform(Transform):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            lhs, params = compiler.compile(self.lhs)
            return lhs, params

    # Class-level CharField.register_lookup
    models.CharField.register_lookup(_AlwaysFalseExact)
    try:
        assert title_spec.has_standard_exact_lookup is False
        assert score_spec.has_standard_exact_lookup is True
        with stochelo.patch_django():
            assert list(NjwNoTzModel.objects.using(alias).filter(title="row-0")) == []
    finally:
        models.CharField._unregister_lookup(_AlwaysFalseExact)
    assert title_spec.has_standard_exact_lookup is True

    # Instance-level field.register_lookup (custom exact)
    score_field = NjwNoTzModel._meta.get_field("score")
    score_field.register_lookup(_AlwaysFalseExact)
    try:
        assert score_spec.has_standard_exact_lookup is False
        with stochelo.patch_django():
            assert list(NjwNoTzModel.objects.using(alias).filter(score=0)) == []
    finally:
        score_field._unregister_lookup(_AlwaysFalseExact)
    assert score_spec.has_standard_exact_lookup is True

    # Non-exact lookup registered on instance keeps fast path active
    title_field = NjwNoTzModel._meta.get_field("title")
    title_field.register_lookup(Lower)
    try:
        assert title_spec.has_standard_exact_lookup is True
        _assert_parity(
            lambda: list(NjwNoTzModel.objects.using(alias).filter(title="row-0").values_list("score", flat=True)),
            use_direct_wire=use_direct_wire,
        )
    finally:
        title_field._unregister_lookup(Lower)

    # Transform registered under "exact" disables fast path
    title_field.register_lookup(_ExactTransform)
    try:
        assert title_spec.has_standard_exact_lookup is False
    finally:
        title_field._unregister_lookup(_ExactTransform)
    assert title_spec.has_standard_exact_lookup is True


def test_njw_wire_cache_and_lookups_sqlite(sqlite_db):
    _run_wire_cache_and_lookup_suite(sqlite_db, use_direct_wire=False)


def test_njw_wire_cache_and_lookups_sqlite_unified(sqlite_unified_db):
    _run_wire_cache_and_lookup_suite(sqlite_unified_db, use_direct_wire=True)


def test_njw_wire_cache_and_lookups_pg(pg_db):
    _run_wire_cache_and_lookup_suite(pg_db, use_direct_wire=False)


def test_njw_wire_cache_and_lookups_pg_unified(pg_unified_db):
    _run_wire_cache_and_lookup_suite(pg_unified_db, use_direct_wire=True)
