"""Tests for JSON containment, PG ArrayField ops, extended db_functions,
generic standard Func allowlist, and MTI/Proxy coverage.

Runs across four backend modes:
- Standard SQLite (`django.db.backends.sqlite3`)
- Unified SQLite (`stochelo.backends.sqlite3`)
- Standard PostgreSQL 18 (`django.db.backends.postgresql`)
- Unified PostgreSQL 18 (`stochelo.backends.postgresql`)
"""

from decimal import Decimal
import json
import math
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-json-func-mti",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.postgres"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.fields.array import ArrayLenTransform
from django.db import NotSupportedError, connections, models
from django.db.models import CharField, DecimalField, F, FloatField, Func, IntegerField, JSONField, Q, Value
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import (
    ACos,
    ASin,
    ATan,
    ATan2,
    Ceil,
    Collate,
    Cos,
    Cot,
    Degrees,
    Exp,
    Floor,
    LPad,
    Ln,
    Log,
    MD5,
    Ord,
    Pi,
    Power,
    RPad,
    Radians,
    Round,
    SHA1,
    SHA224,
    SHA256,
    SHA384,
    SHA512,
    Sign,
    Sin,
    Sqrt,
    Tan,
)
from django.test.utils import register_lookup
import pytest

import stochelo


class W13CustomEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, uuid.UUID):
            return f"uid:{obj}"
        if isinstance(obj, Decimal):
            return str(obj)
        return super().default(obj)


class W13Account(models.Model):
    handle = models.CharField(max_length=64)
    meta = models.JSONField(null=True)
    settings = models.JSONField(default=dict)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_account"
        ordering = ["id"]


class W13Doc(models.Model):
    account = models.ForeignKey(W13Account, on_delete=models.CASCADE, null=True, related_name="docs")
    label = models.CharField(max_length=64, null=True)
    data = models.JSONField(null=True)
    other = models.JSONField(null=True)
    encoded = models.JSONField(null=True, encoder=W13CustomEncoder)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_doc"
        ordering = ["id"]


class W13Metric(models.Model):
    name = models.CharField(max_length=64, null=True)
    i1 = models.IntegerField(null=True)
    i2 = models.IntegerField(null=True)
    f1 = models.FloatField(null=True)
    f2 = models.FloatField(null=True)
    d1 = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    d2 = models.DecimalField(max_digits=12, decimal_places=4, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_metric"
        ordering = ["id"]


class W13BasePlace(models.Model):
    name = models.CharField(max_length=64)
    city = models.CharField(max_length=64, default="Rotterdam")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_base_place"
        ordering = ["id"]


class W13Venue(W13BasePlace):
    capacity = models.IntegerField(default=100)
    indoor = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_venue"
        ordering = ["w13baseplace_ptr_id"]


class W13ConcertHall(W13Venue):
    stage_count = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_concert_hall"
        ordering = ["w13venue_ptr_id"]


class W13VenueProxy(W13Venue):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class W13VenueVIPProxy(W13VenueProxy):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class W13ConcertHallProxy(W13ConcertHall):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class W13Booking(models.Model):
    code = models.CharField(max_length=32)
    venue = models.ForeignKey(W13VenueProxy, on_delete=models.CASCADE, related_name="bookings")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_booking"
        ordering = ["id"]


class W13AltParent(models.Model):
    alt_code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_alt_parent"
        ordering = ["id"]


class W13MultiParentChild(W13BasePlace, W13AltParent):
    notes = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_multi_parent_child"
        ordering = ["w13baseplace_ptr_id"]


class W13PgArrayRow(models.Model):
    code = models.CharField(max_length=32)
    tags = ArrayField(models.CharField(max_length=32), null=True)
    nums = ArrayField(models.IntegerField(), null=True)
    uids = ArrayField(models.UUIDField(), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w13_pg_array_row"
        ordering = ["id"]


COMMON_MODELS = (
    W13Account,
    W13Doc,
    W13Metric,
    W13BasePlace,
    W13Venue,
    W13ConcertHall,
    W13Booking,
    W13AltParent,
    W13MultiParentChild,
)
PG_EXTRA_MODELS = (W13PgArrayRow,)
ALL_TABLES = tuple(m._meta.db_table for m in COMMON_MODELS + PG_EXTRA_MODELS)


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
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _check_pg_available() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


PG_AVAILABLE = _check_pg_available()


def _clear_tables(alias: str, *, include_pg_extra: bool = False) -> None:
    conn = connections[alias]
    models_to_clear = COMMON_MODELS + (PG_EXTRA_MODELS if include_pg_extra else ())
    if conn.vendor == "postgresql":
        tables = ", ".join(conn.ops.quote_name(m._meta.db_table) for m in models_to_clear)
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE")
    else:
        for m in reversed(models_to_clear):
            m.objects.using(alias).all().delete()


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("w13_sqlite") / "w13.sqlite3")
    _register_alias("w13_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias("w13_sq_uni", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    conn = connections["w13_sq_stock"]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in COMMON_MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)
    yield ("w13_sq_stock", "w13_sq_uni")
    for alias in ("w13_sq_stock", "w13_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    _register_alias("w13_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("w13_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["w13_pg_stock"]
    with conn.cursor() as cur:
        for tbl in reversed(ALL_TABLES):
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with conn.schema_editor() as editor:
        for model in COMMON_MODELS + PG_EXTRA_MODELS:
            editor.create_model(model)
    yield ("w13_pg_stock", "w13_pg_uni")
    try:
        with connections["w13_pg_stock"].cursor() as cur:
            for tbl in reversed(ALL_TABLES):
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        for alias in ("w13_pg_stock", "w13_pg_uni"):
            try:
                connections[alias].close()
            except Exception:
                pass


def _assert_close(a, b):
    if isinstance(a, tuple) and isinstance(b, tuple):
        assert len(a) == len(b)
        for x, y in zip(a, b):
            _assert_close(x, y)
        return
    if isinstance(a, list) and isinstance(b, list):
        assert len(a) == len(b)
        for x, y in zip(a, b):
            _assert_close(x, y)
        return
    if isinstance(a, dict) and isinstance(b, dict):
        assert a.keys() == b.keys()
        for k in a:
            _assert_close(a[k], b[k])
        return
    assert type(a) is type(b), f"type mismatch: {type(a)!r} ({a!r}) vs {type(b)!r} ({b!r})"
    if isinstance(a, float):
        assert a == pytest.approx(b, rel=1e-9, abs=1e-9)
    elif isinstance(a, Decimal):
        assert abs(a - b) <= Decimal("0.0001"), f"{a} != {b}"
    else:
        assert a == b


def _compare_pair(stock_alias: str, test_alias: str, query_fn, *, expect_native: bool = True, expect_fallback: bool = False):
    assert not stochelo.is_installed()
    stock = query_fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = query_fn(test_alias)
        snap = stochelo.get_telemetry()
    _assert_close(native, stock)
    if expect_native:
        assert snap.native_executions >= 1, f"expected native execution on {test_alias}, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected fallback on {test_alias}: {snap}"
    if expect_fallback:
        assert snap.fallback_executions >= 1, f"expected fallback on {test_alias}, got {snap}"
    return native


# =============================================================================
# 1. JSONField __contains / __contained_by and nested KeyTransform text lookups
# =============================================================================


@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
def test_json_key_exclusion_distinguishes_none_from_explicit_null(request, fixture):
    stock, unified = request.getfixturevalue(fixture)
    _clear_tables(stock)
    docs = W13Doc.objects.using(stock)
    missing = docs.create(data=None)
    docs.create(data={})
    docs.create(data={"k": None})
    other = docs.create(data={"k": False})
    null = models.JSONNull() if hasattr(models, "JSONNull") else Value(None, JSONField())

    def excluded(alias, value):
        rows = W13Doc.objects.using(alias).exclude(data__k=value)
        return list(rows.values_list("pk", flat=True))

    assert excluded(stock, None) == [other.pk]
    assert excluded(stock, null) == [missing.pk, other.pk]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert excluded(unified, None) == [other.pk]
        assert W13Doc.objects.using(unified).exclude(data__k=null).update(label="changed") == 2
    assert list(docs.filter(label="changed").values_list("pk", flat=True)) == [
        missing.pk,
        other.pk,
    ]


def _seed_json_docs(alias: str) -> tuple[uuid.UUID, uuid.UUID]:
    _clear_tables(alias)
    u1 = uuid.UUID("11111111-1111-1111-1111-111111111111")
    u2 = uuid.UUID("22222222-2222-2222-2222-222222222222")
    a1 = W13Account.objects.using(alias).create(handle="alice", meta={"role": "admin", "flags": ["alpha", "beta"]})
    a2 = W13Account.objects.using(alias).create(handle="bob", meta={"role": "guest", "flags": ["gamma"]})
    W13Doc.objects.using(alias).bulk_create(
        [
            W13Doc(
                account=a1,
                label="d1",
                data={
                    "a": 1,
                    "b": 2,
                    "nested": {"k": "Hello World", "tags": ["x", "y"], "n": 10},
                    "items": [{"id": 1, "ok": True}, {"id": 2, "ok": False}],
                },
                other={"a": 1},
                encoded={"uid": u1, "amt": Decimal("12.50")},
            ),
            W13Doc(
                account=a1,
                label="d2",
                data={
                    "a": 1,
                    "nested": {"k": "hello there", "tags": ["y", "z"], "n": 20},
                    "items": [{"id": 3, "ok": True}],
                },
                other={"a": 1, "b": 2},
                encoded={"uid": u2, "amt": Decimal("99.00")},
            ),
            W13Doc(
                account=a2,
                label="d3",
                data=[1, 2, 3],
                other=[1, 2],
                encoded=[1, 2, 3, 4],
            ),
            W13Doc(
                account=a2,
                label="d4",
                data=None,
                other=None,
                encoded=None,
            ),
            W13Doc(
                account=a2,
                label="d5",
                data={"nested": {"k": None, "tags": []}},
                other={"nested": {"k": None}},
                encoded={},
            ),
        ]
    )
    return u1, u2


@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
@pytest.mark.parametrize("lookup", ["gt", "gte", "lt", "lte"])
def test_json_column_comparisons_update_the_same_rows(request, fixture, lookup):
    stock, unified = request.getfixturevalue(fixture)
    _clear_tables(stock)
    docs = W13Doc.objects.using(stock)
    for value in (None, 0, 1, 2, "zero", {lookup: 1}, {"other": 2}):
        docs.create(data=value)

    def selected(alias):
        return W13Doc.objects.using(alias).filter(**{f"data__{lookup}": 1})

    expected = list(selected(stock).values_list("pk", flat=True))
    key = {f"data__{lookup}__exact": 1}
    by_key = docs.get(**key)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert W13Doc.objects.using(unified).get(**key) == by_key
        assert selected(unified).update(label="matched") == len(expected)
    assert list(docs.filter(label="matched").values_list("pk", flat=True)) == expected


def test_json_contains_and_text_lookups_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _seed_json_docs(stock_alias)

    for test_alias in (stock_alias, uni_alias):
        # On SQLite, contains and contained_by raise NotSupportedError identically to Django.
        for op, expected_msg in (
            ("contains", "contains lookup is not supported on this database backend."),
            ("contained_by", "contained_by lookup is not supported on this database backend."),
        ):
            for make_qs in (
                lambda a, o=op: list(W13Doc.objects.using(a).filter(**{f"data__{o}": {"a": 1}})),
                lambda a, o=op: W13Doc.objects.using(a).filter(**{f"data__{o}": {"a": 1}}).count(),
                lambda a, o=op: W13Doc.objects.using(a).filter(**{f"data__{o}": {"a": 1}}).exists(),
                lambda a, o=op: list(W13Doc.objects.using(a).exclude(**{f"data__{o}": {"a": 1}})),
                lambda a, o=op: list(W13Doc.objects.using(a).filter(**{f"data__nested__{o}": {"k": "Hello World"}})),
                lambda a, o=op: list(W13Doc.objects.using(a).filter(**{f"data__{o}": Value(None, JSONField())})),
                lambda a, o=op: list(W13Doc.objects.using(a).filter(pk__in=[], **{f"data__{o}": {"a": 1}})),
            ):
                with pytest.raises(NotSupportedError, match=expected_msg):
                    make_qs(stock_alias)
                with stochelo.patch_django():
                    with pytest.raises(NotSupportedError, match=expected_msg):
                        make_qs(test_alias)

        # filter(data__contains=None) raises ValueError on both stock and native.
        with pytest.raises(ValueError):
            W13Doc.objects.using(stock_alias).filter(data__contains=None)
        with stochelo.patch_django():
            with pytest.raises(ValueError):
                W13Doc.objects.using(test_alias).filter(data__contains=None)

        # Nested KeyTransform text lookups run natively on SQLite and unified SQLite.
        for q in (
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__iexact="hello world").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__icontains="HELLO").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__startswith="Hello").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__istartswith="hello").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__endswith="World").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__iendswith="world").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__regex=r"^Hello\s+W").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__iregex=r"^hello\s+").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).exclude(data__nested__k__icontains="world").values_list("label", flat=True)),
        ):
            _compare_pair(stock_alias, test_alias, q, expect_native=True)


@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
def test_excluding_json_none_keeps_sql_null_out_of_updates(request, fixture):
    stock, unified = request.getfixturevalue(fixture)
    _clear_tables(stock)
    docs = W13Doc.objects.using(stock)
    sql_null = docs.create(data=None)
    null = models.JSONNull() if hasattr(models, "JSONNull") else Value(None, JSONField())
    json_null = docs.create(data=null)
    other = docs.create(data="null")

    def excluded(alias, value):
        return W13Doc.objects.using(alias).exclude(data=value).values_list("pk", flat=True)

    assert list(excluded(stock, None)) == [other.pk]
    expected = list(excluded(stock, null))
    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(excluded(unified, null)) == expected
        assert W13Doc.objects.using(unified).exclude(data=None).update(label="changed") == 1
    assert list(docs.filter(label__isnull=True).values_list("pk", flat=True)) == [
        sql_null.pk,
        json_null.pk,
    ]


@pytest.mark.parametrize("lookup", ["contains", "contained_by"])
@pytest.mark.parametrize("target", ["settings", "meta"])
def test_excluding_json_comparisons_through_optional_account(pg_aliases, lookup, target):
    stock, unified = pg_aliases
    _clear_tables(stock)
    value = {"enabled": True}
    account = W13Account.objects.using(stock).create(handle="a", settings=value, meta=value)
    docs = W13Doc.objects.using(stock)
    match = docs.create(account=account, data=value)
    docs.create(account=account, data={"enabled": False})
    orphan = docs.create(data=value)
    docs.create(data=None)
    condition = {f"data__{lookup}": F(f"account__{target}")}
    expected = list(docs.exclude(**condition).values_list("pk", flat=True))
    assert match.pk not in expected
    assert (orphan.pk in expected) == (target == "meta")

    with stochelo.patch_django(), stochelo.direct_driver():
        selected = W13Doc.objects.using(unified).exclude(**condition)
        assert list(selected.values_list("pk", flat=True)) == expected
        assert selected.delete()[0] == len(expected)
    assert list(docs.values_list("pk", flat=True)) == [
        pk for pk in (match.pk, orphan.pk) if pk not in expected
    ]


def test_json_contains_contained_by_and_text_lookups_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    u1, _u2 = _seed_json_docs(stock_alias)

    for test_alias in (stock_alias, uni_alias):
        with pytest.raises(ValueError):
            W13Doc.objects.using(stock_alias).filter(data__contains=None)
        with stochelo.patch_django():
            with pytest.raises(ValueError):
                W13Doc.objects.using(test_alias).filter(data__contains=None)

        queries = [
            # Top-level contains and contained_by (objects, arrays, empty)
            lambda a: list(W13Doc.objects.using(a).filter(data__contains={"a": 1}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contains={"a": 1, "b": 2}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contains=[1, 3]).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contains={}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contained_by={"a": 1, "b": 2, "nested": {"k": "Hello World", "tags": ["x", "y"], "n": 10}, "items": [{"id": 1, "ok": True}, {"id": 2, "ok": False}]}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contained_by=[1, 2, 3, 4]).values_list("label", flat=True)),
            # Nested JSON paths and array indices
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__contains={"n": 10}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__tags__contains=["y"]).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__tags__contained_by=["x", "y", "w"]).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__items__0__contains={"ok": True}).values_list("label", flat=True)),
            # Expression RHS: Value(None, JSONField()), F(...), KeyTransform(...)
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__contains=Value(None, JSONField())).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__contains=F("other")).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(other__contained_by=F("data")).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__contains=KeyTransform("nested", "other")).values_list("label", flat=True)),
            # Exclude with NULL rows (3VL null guard)
            lambda a: list(W13Doc.objects.using(a).exclude(data__contains={"a": 1}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).exclude(data__contained_by=[1, 2, 3, 4]).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).exclude(data__nested__tags__contains=["z"]).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(~Q(data__contains={"b": 2})).values_list("label", flat=True)),
            # Joined FK JSONField path
            lambda a: list(W13Doc.objects.using(a).filter(account__meta__contains={"role": "admin"}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(account__meta__flags__contains=["alpha"]).values_list("label", flat=True)),
            # Custom JSONEncoder field
            lambda a: list(W13Doc.objects.using(a).filter(encoded__contains={"uid": u1}).values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(encoded__contains={"amt": Decimal("12.50")}).values_list("label", flat=True)),
            # Nested KeyTransform text lookups on PG
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__iexact="hello world").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__icontains="HELLO").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__startswith="Hello").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__endswith="there").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__regex=r"^Hello\s+W").values_list("label", flat=True)),
            lambda a: list(W13Doc.objects.using(a).filter(data__nested__k__iregex=r"^hello\s+").values_list("label", flat=True)),
        ]
        for q in queries:
            _compare_pair(stock_alias, test_alias, q, expect_native=True)


@pytest.mark.parametrize("fixture", ["sqlite_aliases", "pg_aliases"])
def test_json_alias_exact_distinguishes_json_null_from_sql_null(request, fixture):
    stock, unified = request.getfixturevalue(fixture)
    _clear_tables(stock)
    docs = W13Doc.objects.using(stock)
    null = models.JSONNull() if hasattr(models, "JSONNull") else Value(None, JSONField())
    docs.create(data=None)
    target = docs.create(data=null)
    docs.create(data="null")

    def selected(alias):
        return W13Doc.objects.using(alias).alias(payload=F("data")).filter(payload=None)

    assert selected(stock).get().pk == target.pk
    with stochelo.patch_django(), stochelo.direct_driver():
        assert selected(unified).update(label="changed") == 1
    assert docs.get(label="changed").pk == target.pk


# =============================================================================
# 2. PostgreSQL ArrayField __contains, __contained_by, __overlap, __len
# =============================================================================


def test_pg_array_contains_contained_by_overlap_len(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _clear_tables(stock_alias, include_pg_extra=True)
    u1 = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    u2 = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    W13PgArrayRow.objects.using(stock_alias).bulk_create(
        [
            W13PgArrayRow(code="r1", tags=["alpha", "beta"], nums=[1, 2, 3], uids=[u1]),
            W13PgArrayRow(code="r2", tags=["beta", "gamma"], nums=[3, 4], uids=[u1, u2]),
            W13PgArrayRow(code="r3", tags=[], nums=[], uids=[]),
            W13PgArrayRow(code="r4", tags=None, nums=None, uids=None),
            W13PgArrayRow(code="r5", tags=["delta"], nums=[10], uids=[u2]),
        ]
    )

    for test_alias in (stock_alias, uni_alias):
        queries = [
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__contains=["beta"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__contains=["alpha", "beta"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__contained_by=["alpha", "beta", "delta"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__overlap=["gamma", "delta"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(nums__contains=[1, 3]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(nums__overlap=[4, 10]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(uids__contains=[u1]).values_list("code", flat=True)),
            # __len transform (NULL vs empty [] distinction)
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len=0).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len=2).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len__gt=0).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len__gte=1).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len__in=[0, 1]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len__isnull=True).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).filter(tags__len__isnull=False).values_list("code", flat=True)),
            # Negation with NULL rows (3VL guard)
            lambda a: list(W13PgArrayRow.objects.using(a).exclude(tags__contains=["beta"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).exclude(tags__overlap=["alpha"]).values_list("code", flat=True)),
            lambda a: list(W13PgArrayRow.objects.using(a).exclude(tags__len=0).values_list("code", flat=True)),
            # ArrayLenTransform as annotation
            lambda a: list(
                W13PgArrayRow.objects.using(a)
                .annotate(tag_len=ArrayLenTransform("tags"), num_len=ArrayLenTransform("nums"))
                .values_list("code", "tag_len", "num_len")
            ),
        ]
        for q in queries:
            _compare_pair(stock_alias, test_alias, q, expect_native=True)


# =============================================================================
# 3. Extended db_functions (Math, Text, Collate) & registered transforms
# =============================================================================


def _seed_metrics(alias: str) -> None:
    _clear_tables(alias)
    W13Metric.objects.using(alias).bulk_create(
        [
            W13Metric(name="alpha", i1=4, i2=2, f1=0.5, f2=2.0, d1=Decimal("12.3456"), d2=Decimal("2.5000")),
            W13Metric(name="BETA", i1=-9, i2=3, f1=0.25, f2=4.0, d1=Decimal("-3.7500"), d2=Decimal("1.2500")),
            W13Metric(name="Gamma", i1=16, i2=4, f1=0.75, f2=3.0, d1=Decimal("0.5000"), d2=Decimal("0.2500")),
            W13Metric(name=None, i1=None, i2=None, f1=None, f2=None, d1=None, d2=None),
        ]
    )


def _run_db_functions_suite(stock_alias: str, test_alias: str, *, is_postgres: bool) -> None:
    _seed_metrics(stock_alias)

    math_queries = [
        lambda a: list(
            W13Metric.objects.using(a)
            .annotate(
                c_f=Ceil("f1"),
                fl_f=Floor("f1"),
                c_d=Ceil("d1"),
                fl_d=Floor("d1"),
                r_d0=Round("d1"),
                r_d2=Round("d1", 2),
                r_f1=Round("f1", 1),
                sg_i=Sign("i1"),
                sg_d=Sign("d1"),
                pi_v=Pi(),
            )
            .values_list("name", "c_f", "fl_f", "c_d", "fl_d", "r_d0", "r_d2", "r_f1", "sg_i", "sg_d", "pi_v")
        ),
        lambda a: list(
            W13Metric.objects.using(a)
            .filter(i1__gt=0)
            .annotate(
                sq_i=Sqrt("i1"),
                sq_f=Sqrt("f2"),
                ex_f=Exp("f1"),
                ln_f=Ln("f2"),
                lg_f=Log("f2", "i1"),
                pw_i=Power("i2", 3),
                pw_f=Power("f2", "f1"),
            )
            .values_list("name", "sq_i", "sq_f", "ex_f", "ln_f", "lg_f", "pw_i", "pw_f")
        ),
        lambda a: list(
            W13Metric.objects.using(a)
            .filter(f1__isnull=False)
            .annotate(
                rad=Radians("i2"),
                deg=Degrees("f1"),
                s=Sin("f1"),
                c=Cos("f1"),
                t=Tan("f1"),
                asi=ASin("f1"),
                aco=ACos("f1"),
                ata=ATan("f1"),
                at2=ATan2("f1", "f2"),
                ct=Cot("f1"),
            )
            .values_list("name", "rad", "deg", "s", "c", "t", "asi", "aco", "ata", "at2", "ct")
        ),
        # NULL propagation across math functions
        lambda a: list(
            W13Metric.objects.using(a)
            .filter(name__isnull=True)
            .annotate(c=Ceil("d1"), sq=Sqrt("f1"), r=Round("d1", 2), sn=Sin("f1"), lp=LPad("name", 5, Value("*")), md=MD5("name"), o=Ord("name"))
            .values_list("c", "sq", "r", "sn", "lp", "md", "o")
        ),
    ]
    for q in math_queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Round negative precision: native on PG, ValueError on SQLite matching Django.
    if is_postgres:
        _compare_pair(
            stock_alias,
            test_alias,
            lambda a: list(W13Metric.objects.using(a).annotate(r_neg=Round("d1", -1)).values_list("name", "r_neg")),
            expect_native=True,
        )
    else:
        with pytest.raises(ValueError, match="SQLite does not support negative precision."):
            list(W13Metric.objects.using(stock_alias).annotate(r_neg=Round("d1", -1)))
        with stochelo.patch_django():
            with pytest.raises(ValueError, match="SQLite does not support negative precision."):
                list(W13Metric.objects.using(test_alias).annotate(r_neg=Round("d1", -1)))

    # Text functions: LPad, RPad, MD5, Ord (plus SHA* on SQLite without pgcrypto dependency)
    text_queries = [
        lambda a: list(
            W13Metric.objects.using(a)
            .annotate(
                lp=LPad("name", 8, Value(".")),
                rp=RPad("name", 8, Value("_")),
                lp_def=LPad("name", 7),
                rp_def=RPad("name", 7),
                m5=MD5("name"),
                o=Ord("name"),
            )
            .values_list("name", "lp", "rp", "lp_def", "rp_def", "m5", "o")
        ),
    ]
    if not is_postgres:
        text_queries.append(
            lambda a: list(
                W13Metric.objects.using(a)
                .annotate(
                    s1=SHA1("name"),
                    s224=SHA224("name"),
                    s256=SHA256("name"),
                    s384=SHA384("name"),
                    s512=SHA512("name"),
                )
                .values_list("name", "s1", "s224", "s256", "s384", "s512")
            )
        )
    for q in text_queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Collate: valid collation runs natively; unsafe collation falls back safely.
    collation = "C" if is_postgres else "NOCASE"
    for q in (
        lambda a: list(W13Metric.objects.using(a).filter(name=Collate(Value("ALPHA"), collation)).values_list("name", flat=True)),
        lambda a: list(W13Metric.objects.using(a).filter(name__isnull=False).order_by(Collate("name", collation)).values_list("name", flat=True)),
    ):
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Registered transforms on fields
    with (
        register_lookup(DecimalField, Ceil),
        register_lookup(FloatField, Floor),
        register_lookup(DecimalField, Round),
        register_lookup(CharField, Ord),
        register_lookup(CharField, MD5),
    ):
        for q in (
            lambda a: list(W13Metric.objects.using(a).filter(d1__ceil__gt=Decimal("0")).values_list("name", flat=True)),
            lambda a: list(W13Metric.objects.using(a).filter(f1__floor=0).values_list("name", flat=True)),
            lambda a: list(W13Metric.objects.using(a).filter(d1__round__lt=Decimal("0")).values_list("name", flat=True)),
            lambda a: list(W13Metric.objects.using(a).filter(name__ord=ord("a")).values_list("name", flat=True)),
            lambda a: list(
                W13Metric.objects.using(a)
                .filter(name__md5="2c1743a391305fbf367df8e4f069f9f9")
                .values_list("name", flat=True)
            ),
        ):
            _compare_pair(stock_alias, test_alias, q, expect_native=True)


def test_db_functions_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_db_functions_suite(stock_alias, stock_alias, is_postgres=False)
    _run_db_functions_suite(stock_alias, uni_alias, is_postgres=False)


def test_sqlite_math_in_filters_and_updates(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _seed_metrics(stock_alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        metrics = W13Metric.objects.using(uni_alias)
        half = Ceil("f1") / 2
        selected = metrics.annotate(rounded=half).filter(rounded__gt=0.25)
        assert selected.count() == 3
        assert selected.update(f2=half) == 3

    values = W13Metric.objects.using(stock_alias).exclude(f1=None).values_list("f2", flat=True)
    assert list(values) == [0.5, 0.5, 0.5]


def test_sqlite_math_domain_errors_return_null(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _seed_metrics(stock_alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        metrics = W13Metric.objects.using(uni_alias).annotate(root=Sqrt("i1"))
        assert metrics.get(i1=-9).root is None


def test_db_functions_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_db_functions_suite(stock_alias, stock_alias, is_postgres=True)
    _run_db_functions_suite(stock_alias, uni_alias, is_postgres=True)


# =============================================================================
# 4. Generic standard Func allowlist and sound fallback on overrides
# =============================================================================


class CleanUpperFunc(Func):
    function = "UPPER"
    output_field = CharField()


class OverrideAsSqlFunc(Func):
    function = "UPPER"
    output_field = CharField()

    def as_sql(self, compiler, connection, **extra_context):
        sql, params = super().as_sql(compiler, connection, **extra_context)
        return f"LOWER({sql})", params


class OverrideAsSqliteFunc(Func):
    function = "UPPER"
    output_field = CharField()

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, function="LOWER", **extra_context)


class OverrideAsPostgresFunc(Func):
    function = "UPPER"
    output_field = CharField()

    def as_postgresql(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, function="LOWER", **extra_context)


class CustomTemplateFunc(Func):
    function = "UPPER"
    template = "TRIM(%(function)s(%(expressions)s))"
    output_field = CharField()


class SetReturningUpperFunc(Func):
    function = "UPPER"
    output_field = CharField()
    set_returning = True


class SetReturningJsonbArrayElementsFunc(Func):
    function = "jsonb_array_elements_text"
    output_field = CharField()
    set_returning = True


def _run_generic_func_suite(stock_alias: str, test_alias: str, *, is_postgres: bool) -> None:
    _seed_json_docs(stock_alias)
    arr_len_fn = "jsonb_array_length" if is_postgres else "json_array_length"

    # Standard generic Func and clean subclass without overrides compile natively.
    for q in (
        lambda a: list(
            W13Doc.objects.using(a)
            .filter(label="d3")
            .annotate(arr_len=Func(F("data"), function=arr_len_fn, output_field=IntegerField()))
            .values_list("label", "arr_len")
        ),
        lambda a: list(
            W13Doc.objects.using(a)
            .annotate(up_lbl=Func(F("label"), function="UPPER", output_field=CharField()))
            .values_list("label", "up_lbl")
        ),
        lambda a: list(
            W13Doc.objects.using(a)
            .annotate(up_lbl=CleanUpperFunc("label"))
            .values_list("label", "up_lbl")
        ),
    ):
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Custom overrides / non-standard templates / set_returning MUST fall back cleanly with exact parity.
    for fn_cls in (
        OverrideAsSqlFunc,
        OverrideAsSqliteFunc,
        OverrideAsPostgresFunc,
        CustomTemplateFunc,
        SetReturningUpperFunc,
    ):
        _compare_pair(
            stock_alias,
            test_alias,
            lambda a, cls=fn_cls: list(
                W13Doc.objects.using(a).annotate(res=cls("label")).values_list("label", "res")
            ),
            expect_native=False,
            expect_fallback=True,
        )
    if is_postgres:
        _compare_pair(
            stock_alias,
            test_alias,
            lambda a: list(
                W13Doc.objects.using(a)
                .filter(label="d3")
                .annotate(elem=SetReturningJsonbArrayElementsFunc("data"))
                .values_list("label", "elem")
            ),
            expect_native=False,
            expect_fallback=True,
        )

    # Extra kwargs, set_returning, or unsafe function identifier MUST be rejected by allowlist.
    from stochelo.coverage_ext import _is_generic_standard_func

    assert _is_generic_standard_func(Func(F("label"), function="UPPER", output_field=CharField()))
    assert _is_generic_standard_func(CleanUpperFunc("label"))
    assert not _is_generic_standard_func(OverrideAsSqlFunc("label"))
    assert not _is_generic_standard_func(OverrideAsSqliteFunc("label"))
    assert not _is_generic_standard_func(OverrideAsPostgresFunc("label"))
    assert not _is_generic_standard_func(CustomTemplateFunc("label"))
    assert not _is_generic_standard_func(SetReturningUpperFunc("label"))
    assert not _is_generic_standard_func(SetReturningJsonbArrayElementsFunc("data"))
    assert not _is_generic_standard_func(Func(F("label"), function="UPPER; DROP TABLE x", output_field=CharField()))
    assert not _is_generic_standard_func(Func(F("label"), function="1BAD", output_field=CharField()))
    assert not _is_generic_standard_func(Func(F("label"), function="UPPER", extra_flag="1", output_field=CharField()))


def test_generic_func_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_generic_func_suite(stock_alias, stock_alias, is_postgres=False)
    _run_generic_func_suite(stock_alias, uni_alias, is_postgres=False)


def test_generic_func_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_generic_func_suite(stock_alias, stock_alias, is_postgres=True)
    _run_generic_func_suite(stock_alias, uni_alias, is_postgres=True)


# =============================================================================
# 5. MTI & Proxy Models (proxy-over-MTI, chained FK, defer/only, linear create)
# =============================================================================


def _run_mti_proxy_suite(stock_alias: str, test_alias: str) -> None:
    _clear_tables(stock_alias)

    # Verify linear MTI create() and proxy-over-MTI create() run natively.
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        v1 = W13Venue.objects.using(test_alias).create(name="Harbor Hall", city="Rotterdam", capacity=400, indoor=True)
        v2 = W13VenueProxy.objects.using(test_alias).create(name="Canal Stage", city="Amsterdam", capacity=250, indoor=False)
        v3 = W13VenueVIPProxy.objects.using(test_alias).create(name="Sky Lounge", city="Utrecht", capacity=120, indoor=True)
        h1 = W13ConcertHall.objects.using(test_alias).create(
            name="Symphony House", city="Amsterdam", capacity=1200, indoor=True, stage_count=3
        )
        h2 = W13ConcertHallProxy.objects.using(test_alias).create(
            name="Chamber Room", city="Delft", capacity=300, indoor=True, stage_count=2
        )
        # Creating FK to proxy-over-MTI using both concrete and proxy instances runs natively.
        b1 = W13Booking.objects.using(test_alias).create(code="B1", venue=v1)
        b2 = W13Booking.objects.using(test_alias).create(code="B2", venue=v2)
        b3 = W13Booking.objects.using(test_alias).create(code="B3", venue=v3)
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 8, f"expected 8 native creates on {test_alias}, got {snap}"
        assert snap.fallback_executions == 0, f"unexpected fallback on MTI/proxy create on {test_alias}: {snap}"
        assert type(v2) is W13VenueProxy
        assert type(v3) is W13VenueVIPProxy
        assert type(h2) is W13ConcertHallProxy
        assert v1.id == v1.w13baseplace_ptr_id
        assert h1.id == h1.w13baseplace_ptr_id == h1.w13venue_ptr_id
        assert b1.venue_id == v1.pk and b2.venue_id == v2.pk and b3.venue_id == v3.pk

    # Reads, values, FK filters (int, concrete, proxy, proxy-of-proxy), and only()/defer()
    queries = [
        lambda a: [(type(x).__name__, x.pk, x.name, x.city, x.capacity, x.indoor) for x in W13VenueProxy.objects.using(a).all()],
        lambda a: [(type(x).__name__, x.pk, x.name, x.capacity) for x in W13VenueVIPProxy.objects.using(a).filter(indoor=True)],
        lambda a: [
            (type(x).__name__, x.pk, x.name, x.city, x.capacity, x.stage_count)
            for x in W13ConcertHallProxy.objects.using(a).filter(stage_count__gte=2)
        ],
        lambda a: list(W13VenueProxy.objects.using(a).values("name", "city", "capacity").order_by("capacity")),
        lambda a: list(W13ConcertHallProxy.objects.using(a).values_list("name", "stage_count").order_by("-stage_count")),
        lambda a: W13VenueProxy.objects.using(a).filter(city="Amsterdam").count(),
        lambda a: W13ConcertHallProxy.objects.using(a).filter(city="Delft").exists(),
        # Chained FK target_field unwrapping + concrete/proxy FK compatibility
        lambda a: list(W13Booking.objects.using(a).filter(venue=v1.pk).values_list("code", flat=True)),
        lambda a: list(W13Booking.objects.using(a).filter(venue=v1).values_list("code", flat=True)),
        lambda a: list(W13Booking.objects.using(a).filter(venue=v2).values_list("code", flat=True)),
        lambda a: list(W13Booking.objects.using(a).filter(venue=v3).values_list("code", flat=True)),
        lambda a: list(W13Booking.objects.using(a).filter(venue__in=[v1, v3]).values_list("code", flat=True)),
        # MTI and proxy-over-MTI only() / defer()
        lambda a: [
            (type(x).__name__, x.pk, x.name, sorted(x.get_deferred_fields()))
            for x in W13Venue.objects.using(a).only("name").order_by("pk")
        ],
        lambda a: [
            (type(x).__name__, x.pk, x.name, x.capacity, sorted(x.get_deferred_fields()))
            for x in W13VenueProxy.objects.using(a).defer("city", "indoor").order_by("pk")
        ],
        lambda a: [
            (type(x).__name__, x.pk, x.name, x.stage_count, sorted(x.get_deferred_fields()))
            for x in W13ConcertHallProxy.objects.using(a).only("name", "stage_count").order_by("pk")
        ],
    ]
    for q in queries:
        _compare_pair(stock_alias, test_alias, q, expect_native=True)

    # Traversing an FK join into a linear concrete MTI (or proxy-over-MTI) target runs natively.
    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(W13Booking.objects.using(a).filter(venue__city="Amsterdam").values_list("code", flat=True)),
        expect_native=True,
    )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        base_only = W13BasePlace.objects.using(test_alias).create(name="PreExisting", city="Gouda")
        stochelo.reset_telemetry()
        attached = W13Venue.objects.using(test_alias).create(
            w13baseplace_ptr=base_only, name="PreExisting", city="Gouda", capacity=80
        )
        snap = stochelo.get_telemetry()
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0
        assert attached.pk == base_only.pk

    saved = W13Venue.objects.using(stock_alias).get(pk=base_only.pk)
    assert (saved.name, saved.city, saved.capacity) == ("PreExisting", "Gouda", 80)
    assert W13BasePlace.objects.using(stock_alias).filter(name="PreExisting").count() == 1

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        multi = W13MultiParentChild.objects.using(test_alias).create(
            name="Dual", city="Leiden", alt_code="ALT1", notes="ok"
        )
        assert stochelo.get_telemetry().fallback_executions >= 1
        assert multi.pk is not None

    _compare_pair(
        stock_alias,
        test_alias,
        lambda a: list(
            W13BasePlace.objects.using(a)
            .filter(w13multiparentchild__notes="ok")
            .values_list("name", flat=True)
        ),
        expect_native=False,
        expect_fallback=True,
    )


def test_mti_and_proxy_sqlite(sqlite_aliases):
    stock_alias, uni_alias = sqlite_aliases
    _run_mti_proxy_suite(stock_alias, stock_alias)
    _run_mti_proxy_suite(stock_alias, uni_alias)


def test_mti_and_proxy_postgres(pg_aliases):
    stock_alias, uni_alias = pg_aliases
    _run_mti_proxy_suite(stock_alias, stock_alias)
    _run_mti_proxy_suite(stock_alias, uni_alias)
