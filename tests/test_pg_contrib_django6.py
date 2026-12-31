import asyncio
from contextlib import nullcontext
import datetime
from decimal import Decimal
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pg-contrib-django6-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.postgres"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.postgres.aggregates import (
    ArrayAgg,
    BoolAnd,
    BoolOr,
    JSONBAgg,
    StringAgg as PgStringAgg,
)
from django.contrib.postgres.fields import (
    ArrayField,
    BigIntegerRangeField,
    DateRangeField,
    DateTimeRangeField,
    DecimalRangeField,
    HStoreField,
    IntegerRangeField,
)
from django.contrib.postgres.search import (
    SearchQuery,
    SearchRank,
    SearchVector,
    SearchVectorField,
    TrigramSimilarity,
    TrigramWordSimilarity,
)
from django.db import NotSupportedError, connections, models
from django.db.backends.postgresql.psycopg_any import (
    DateRange,
    DateTimeTZRange,
    NumericRange,
    Range,
)
from django.db.models import Count, F, Q, StringAgg as DbStringAgg, Sum, Value
from django.db.models.signals import pre_delete
from django.test import override_settings
import pytest

import stochelo


class W16GenStored(models.Model):
    a = models.IntegerField()
    b = models.IntegerField()
    note = models.CharField(max_length=64, default="x")
    total = models.GeneratedField(
        expression=F("a") + F("b"),
        output_field=models.IntegerField(),
        db_persist=True,
    )
    doubled = models.GeneratedField(
        expression=F("a") * 2,
        output_field=models.IntegerField(),
        db_persist=True,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_gen_stored"
        ordering = ["id"]


class W16GenVirtual(models.Model):
    a = models.IntegerField()
    b = models.IntegerField()
    note = models.CharField(max_length=64, default="x")
    total = models.GeneratedField(
        expression=F("a") + F("b"),
        output_field=models.IntegerField(),
        db_persist=False,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_gen_virtual"
        ordering = ["id"]


class W16GenParamsOnly(models.Model):
    const_label = models.GeneratedField(
        expression=Value("fixed"),
        output_field=models.CharField(max_length=32),
        db_persist=True,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_gen_params"
        ordering = ["id"]


class W16CompositeItem(models.Model):
    pk = models.CompositePrimaryKey("tenant_id", "item_id")
    tenant_id = models.IntegerField()
    item_id = models.IntegerField()
    label = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_composite_item"
        ordering = ["pk"]


class W16Team(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_team"


class W16Membership(models.Model):
    pk = models.CompositePrimaryKey("member_id", "team_id")
    member_id = models.IntegerField()
    team = models.ForeignKey(
        W16Team, on_delete=models.CASCADE, related_name="memberships", db_column="team_key"
    )
    score = models.IntegerField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_membership"


class W16Group(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_group"
        ordering = ["id"]


class W16Entry(models.Model):
    group = models.ForeignKey(
        W16Group, on_delete=models.CASCADE, related_name="entries"
    )
    tag = models.CharField(max_length=64)
    num = models.IntegerField()
    flag = models.BooleanField()
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_entry"
        ordering = ["id"]


class W16Article(models.Model):
    title = models.CharField(max_length=128)
    body = models.TextField()
    search_vec = SearchVectorField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_article"
        ordering = ["id"]


class W16RangeRow(models.Model):
    label = models.CharField(max_length=64)
    int_range = IntegerRangeField(null=True)
    other_range = IntegerRangeField(null=True)
    big_range = BigIntegerRangeField(null=True)
    dec_range = DecimalRangeField(null=True)
    date_range = DateRangeField(null=True)
    dt_range = DateTimeRangeField(null=True)
    scalar_int = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_range_row"
        ordering = ["id"]


class W16HStoreRow(models.Model):
    label = models.CharField(max_length=64)
    data = HStoreField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_hstore_row"
        ordering = ["id"]


class W16Array2DRow(models.Model):
    label = models.CharField(max_length=64)
    int_grid = ArrayField(ArrayField(models.IntegerField()), null=True)
    str_grid = ArrayField(ArrayField(models.CharField(max_length=32)), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w16_array2d_row"
        ordering = ["id"]


COMMON_MODELS = [
    W16GenStored,
    W16GenParamsOnly,
    W16CompositeItem,
    W16Team,
    W16Membership,
    W16Group,
    W16Entry,
]
PG_BASE_MODELS = [
    W16Article,
    W16RangeRow,
    W16Array2DRow,
]
PG_DROP_TABLES = [
    "stochelo_w16_membership",
    "stochelo_w16_team",
    "stochelo_w16_entry",
    "stochelo_w16_group",
    "stochelo_w16_composite_item",
    "stochelo_w16_gen_params",
    "stochelo_w16_gen_virtual",
    "stochelo_w16_gen_stored",
    "stochelo_w16_article",
    "stochelo_w16_range_row",
    "stochelo_w16_hstore_row",
    "stochelo_w16_array2d_row",
]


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
    connections.settings[alias] = full_cfg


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


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("w16_sqlite") / "w16.sqlite3")
    _register_alias("w16_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias("w16_sq_uni", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    conn = connections["w16_sq_stock"]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in COMMON_MODELS + [W16GenVirtual]:
            if model._meta.db_table not in existing:
                editor.create_model(model)
    yield ("w16_sq_stock", "w16_sq_uni")
    for alias in ("w16_sq_stock", "w16_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_env():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    _register_alias("w16_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("w16_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["w16_pg_stock"]

    has_hstore = False
    has_trgm = False
    with conn.cursor() as cur:
        try:
            cur.execute("CREATE EXTENSION IF NOT EXISTS hstore")
            has_hstore = True
        except Exception:
            has_hstore = False
        try:
            cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            has_trgm = True
        except Exception:
            has_trgm = False

    if has_hstore:
        from django.contrib.postgres.signals import get_hstore_oids, register_type_handlers

        get_hstore_oids.cache_clear()
        connections["w16_pg_stock"].close()
        connections["w16_pg_uni"].close()
        connections["w16_pg_stock"].ensure_connection()
        register_type_handlers(connections["w16_pg_stock"])
        connections["w16_pg_uni"].ensure_connection()
        register_type_handlers(connections["w16_pg_uni"])

    conn = connections["w16_pg_stock"]
    with conn.cursor() as cur:
        for tbl in PG_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')

    models_to_create = list(COMMON_MODELS) + list(PG_BASE_MODELS)
    if conn.features.supports_virtual_generated_columns:
        models_to_create.append(W16GenVirtual)
    if has_hstore:
        models_to_create.append(W16HStoreRow)

    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in models_to_create:
            if model._meta.db_table not in existing:
                editor.create_model(model)

    yield {
        "stock": "w16_pg_stock",
        "uni": "w16_pg_uni",
        "has_hstore": has_hstore,
        "has_trgm": has_trgm,
        "supports_virtual_gen": bool(conn.features.supports_virtual_generated_columns),
    }

    try:
        with connections["w16_pg_stock"].cursor() as cur:
            for tbl in PG_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        for alias in ("w16_pg_stock", "w16_pg_uni"):
            try:
                connections[alias].close()
            except Exception:
                pass


def _run_generated_field_scenario(alias: str, *, include_virtual: bool) -> dict:
    W16GenStored.objects.using(alias).all().delete()
    W16GenParamsOnly.objects.using(alias).all().delete()
    if include_virtual:
        W16GenVirtual.objects.using(alias).all().delete()

    m1 = W16GenStored.objects.using(alias).create(a=2, b=5, note="first")
    m2 = W16GenStored(a=10, b=3, note="second")
    m2.save(using=alias)
    m3, m4 = W16GenStored.objects.using(alias).bulk_create(
        [
            W16GenStored(a=4, b=6, note="b1"),
            W16GenStored(a=1, b=2, note="b2"),
        ]
    )
    p1 = W16GenParamsOnly.objects.using(alias).create()

    create_totals = (m1.total, m1.doubled, m2.total, m2.doubled, m3.total, m4.total, p1.const_label)

    m1.a = 7
    m1.save(using=alias)
    after_full_save = (m1.total, m1.doubled)

    W16GenStored.objects.using(alias).filter(pk=m1.pk).update(a=20)
    m1.note = "updated-note"
    m1.save(using=alias, update_fields=["note"])
    after_nondep_save = (m1.total, m1.doubled)

    m1.save(using=alias, update_fields=["b"])
    after_dep_save = (m1.total, m1.doubled)

    m1.refresh_from_db(using=alias)
    after_refresh = (m1.a, m1.b, m1.total, m1.doubled)

    noop_update_count = W16GenStored.objects.using(alias).filter(pk=m1.pk).update(total=999)
    W16GenStored.objects.using(alias).filter(pk=m4.pk).update(b=11)

    filtered = list(
        W16GenStored.objects.using(alias)
        .filter(total__gte=10)
        .order_by("-total", "id")
        .values_list("a", "b", "total", "doubled")
    )
    annotated = list(
        W16GenStored.objects.using(alias)
        .annotate(total_plus=F("total") + Value(1))
        .order_by("id")
        .values_list("total", "total_plus")
    )
    agg = W16GenStored.objects.using(alias).aggregate(sum_total=Sum("total"))

    out = {
        "create_totals": create_totals,
        "after_full_save": after_full_save,
        "after_nondep_save": after_nondep_save,
        "after_dep_save": after_dep_save,
        "after_refresh": after_refresh,
        "noop_update_count": noop_update_count,
        "filtered": filtered,
        "annotated": annotated,
        "agg": agg,
    }

    if include_virtual:
        v1 = W16GenVirtual.objects.using(alias).create(a=3, b=4, note="v1")
        v2 = W16GenVirtual(a=8, b=9, note="v2")
        v2.save(using=alias)
        (v3,) = W16GenVirtual.objects.using(alias).bulk_create(
            [W16GenVirtual(a=5, b=6, note="v3")]
        )
        v1.a = 10
        v1.save(using=alias, update_fields=["a"])
        v_list = list(
            W16GenVirtual.objects.using(alias)
            .filter(total__gt=10)
            .order_by("total")
            .values_list("a", "b", "total")
        )
        out["virtual"] = (v1.total, v2.total, v3.total, v_list)

    return out


def _run_composite_pk_scenario(alias: str) -> dict:
    W16CompositeItem.objects.using(alias).all().delete()

    c1 = W16CompositeItem.objects.using(alias).create(
        tenant_id=1, item_id=10, label="t1-i10", score=5
    )
    c2 = W16CompositeItem.objects.using(alias).create(
        pk=(1, 20), label="t1-i20", score=15
    )
    c3 = W16CompositeItem(tenant_id=2, item_id=10, label="t2-i10", score=25)
    c3.save(using=alias)
    W16CompositeItem.objects.using(alias).bulk_create(
        [
            W16CompositeItem(tenant_id=2, item_id=20, label="t2-i20", score=35),
            W16CompositeItem(tenant_id=3, item_id=5, label="t3-i5", score=45),
        ]
    )

    pks_created = (c1.pk, c2.pk, c3.pk)
    got = W16CompositeItem.objects.using(alias).get(pk=(1, 20))
    got_exact = W16CompositeItem.objects.using(alias).get(pk__exact=(2, 10))
    in_list = [
        (o.pk, o.label)
        for o in W16CompositeItem.objects.using(alias)
        .filter(pk__in=[(1, 10), (2, 20), (99, 99)])
        .order_by("pk")
    ]
    in_empty = list(W16CompositeItem.objects.using(alias).filter(pk__in=[]))
    gt_list = [
        o.pk
        for o in W16CompositeItem.objects.using(alias)
        .filter(pk__gt=(1, 20))
        .order_by("pk")
    ]
    gte_list = [
        o.pk
        for o in W16CompositeItem.objects.using(alias)
        .filter(pk__gte=(2, 10))
        .order_by("pk")
    ]
    lt_list = [
        o.pk
        for o in W16CompositeItem.objects.using(alias)
        .filter(pk__lt=(2, 10))
        .order_by("pk")
    ]
    lte_list = [
        o.pk
        for o in W16CompositeItem.objects.using(alias)
        .filter(pk__lte=(1, 20))
        .order_by("pk")
    ]
    excl_list = [
        o.pk
        for o in W16CompositeItem.objects.using(alias)
        .exclude(pk=(1, 20))
        .order_by("-pk")
    ]
    non_null_cnt = W16CompositeItem.objects.using(alias).filter(pk__isnull=False).count()
    null_exists = W16CompositeItem.objects.using(alias).filter(pk__isnull=True).exists()

    bulk_map = W16CompositeItem.objects.using(alias).in_bulk([(1, 10), (3, 5)])
    bulk_all = W16CompositeItem.objects.using(alias).in_bulk()

    first_obj = W16CompositeItem.objects.using(alias).first()
    last_obj = W16CompositeItem.objects.using(alias).last()
    pk_count_agg = W16CompositeItem.objects.using(alias).aggregate(c=Count("pk"))

    c1.label = "t1-i10-updated"
    c1.score = 99
    c1.save(using=alias)
    c1.refresh_from_db(using=alias)
    c2.refresh_from_db(using=alias)

    c2.label = "t1-i20-partial"
    c2.save(using=alias, update_fields=["label"])
    c2.refresh_from_db(using=alias, fields=["label"])

    uoc_obj, uoc_created = W16CompositeItem.objects.using(alias).update_or_create(
        pk=(1, 10), defaults={"score": 111}
    )
    goc_obj, goc_created = W16CompositeItem.objects.using(alias).get_or_create(
        pk=(4, 1), defaults={"label": "t4-i1", "score": 77}
    )

    del_res = c3.delete(using=alias)
    c3_pk_after_del = c3.pk
    qs_del_res = W16CompositeItem.objects.using(alias).filter(pk=(4, 1)).delete()
    remaining = [
        (o.pk, o.label, o.score)
        for o in W16CompositeItem.objects.using(alias).order_by("pk")
    ]

    return {
        "pks_created": pks_created,
        "got": (got.pk, got.label),
        "got_exact": (got_exact.pk, got_exact.label),
        "in_list": in_list,
        "in_empty": in_empty,
        "gt_list": gt_list,
        "gte_list": gte_list,
        "lt_list": lt_list,
        "lte_list": lte_list,
        "excl_list": excl_list,
        "non_null_cnt": non_null_cnt,
        "null_exists": null_exists,
        "bulk_map": sorted((k, v.label) for k, v in bulk_map.items()),
        "bulk_all_keys": sorted(bulk_all.keys()),
        "first_last": (first_obj.pk, last_obj.pk),
        "pk_count_agg": pk_count_agg,
        "after_saves": (c1.label, c1.score, c2.label, c2.score),
        "uoc": (uoc_obj.pk, uoc_obj.score, uoc_created),
        "goc": (goc_obj.pk, goc_obj.label, goc_created),
        "del_res": del_res,
        "c3_pk_after_del": c3_pk_after_del,
        "qs_del_res": qs_del_res,
        "remaining": remaining,
    }


def _seed_agg_tables(alias: str) -> None:
    W16Entry.objects.using(alias).all().delete()
    W16Group.objects.using(alias).all().delete()
    g1 = W16Group.objects.using(alias).create(name="alpha")
    g2 = W16Group.objects.using(alias).create(name="beta")
    g3 = W16Group.objects.using(alias).create(name="empty")
    W16Entry.objects.using(alias).bulk_create(
        [
            W16Entry(group=g1, tag="b", num=20, flag=True, active=True),
            W16Entry(group=g1, tag="a", num=10, flag=True, active=True),
            W16Entry(group=g1, tag="a", num=10, flag=True, active=False),
            W16Entry(group=g2, tag="z", num=30, flag=True, active=True),
            W16Entry(group=g2, tag="m", num=40, flag=False, active=True),
        ]
    )
    _ = g3


def _run_sqlite_string_agg_scenario(alias: str) -> dict:
    _seed_agg_tables(alias)
    agg_all = W16Entry.objects.using(alias).aggregate(
        joined=DbStringAgg("tag", delimiter=Value(","), order_by=F("tag")),
        filtered=DbStringAgg(
            "tag",
            delimiter=Value("|"),
            order_by="-num",
            filter=Q(active=True),
        ),
        empty_def=DbStringAgg(
            "tag",
            delimiter=Value(","),
            filter=Q(num__gt=999),
            default=Value("none"),
        ),
    )
    ann_models = [
        (g.name, g.tags)
        for g in W16Group.objects.using(alias)
        .annotate(
            tags=DbStringAgg(
                "entries__tag",
                delimiter=Value("-"),
                order_by=F("entries__tag"),
                default=Value("EMPTY"),
            )
        )
        .order_by("name")
    ]
    val_ann = list(
        W16Entry.objects.using(alias)
        .values("group__name")
        .annotate(
            tags=DbStringAgg("tag", delimiter=Value(","), order_by=["tag", "id"])
        )
        .order_by("group__name")
    )
    return {"agg_all": agg_all, "ann_models": ann_models, "val_ann": val_ann}


def _run_pg_contrib_aggregates_scenario(alias: str) -> dict:
    _seed_agg_tables(alias)

    agg_db_str = W16Entry.objects.using(alias).aggregate(
        joined=DbStringAgg("tag", delimiter=Value(","), order_by=F("tag")),
        distinct_joined=DbStringAgg(
            "tag", delimiter=Value(","), distinct=True, order_by=F("tag")
        ),
        filtered=DbStringAgg(
            "tag",
            delimiter=Value("|"),
            order_by="-num",
            filter=Q(active=True),
        ),
        empty_def=DbStringAgg(
            "tag",
            delimiter=Value(","),
            filter=Q(num__gt=999),
            default=Value("none"),
        ),
    )
    pg_order_kw = {"order_by": "-tag"} if django.VERSION >= (6, 1) else {"ordering": "-tag"}
    agg_pg_str = W16Entry.objects.using(alias).aggregate(
        pg_distinct=PgStringAgg("tag", delimiter=";", distinct=True, order_by="tag"),
        pg_ordering=PgStringAgg("tag", delimiter="/", filter=Q(active=True), **pg_order_kw),
        pg_default=PgStringAgg("tag", delimiter=",", filter=Q(num__gt=999), default=Value("empty")),
    )
    agg_array = W16Entry.objects.using(alias).aggregate(
        tags=ArrayAgg("tag", order_by=["tag", "id"]),
        distinct_tags=ArrayAgg("tag", distinct=True, order_by="tag"),
        nums=ArrayAgg("num", distinct=True, order_by="-num", filter=Q(active=True)),
        empty_arr=ArrayAgg("num", filter=Q(num__gt=999), default=Value([])),
    )
    agg_jsonb = W16Entry.objects.using(alias).aggregate(
        tags_j=JSONBAgg("tag", order_by=["tag", "id"]),
        distinct_nums_j=JSONBAgg("num", distinct=True, order_by="num"),
        filtered_j=JSONBAgg("tag", order_by="tag", filter=Q(flag=False)),
        empty_j=JSONBAgg("tag", filter=Q(num__gt=999), default=Value([])),
    )
    agg_bool = W16Entry.objects.using(alias).aggregate(
        all_flags=BoolAnd("flag"),
        any_flags=BoolOr("flag"),
        all_gt5=BoolAnd(Q(num__gt=5)),
        any_gt35=BoolOr(Q(num__gt=35)),
        filtered_and=BoolAnd("flag", filter=Q(group__name="alpha")),
        empty_and=BoolAnd("flag", filter=Q(num__gt=999), default=Value(False)),
        empty_or=BoolOr("flag", filter=Q(num__gt=999), default=Value(True)),
    )

    ann_groups = [
        (
            g.name,
            g.str_tags,
            g.arr_tags,
            g.json_nums,
            g.all_flag,
            g.any_flag,
        )
        for g in W16Group.objects.using(alias)
        .annotate(
            str_tags=PgStringAgg(
                "entries__tag",
                delimiter=",",
                distinct=True,
                order_by="entries__tag",
                default=Value("NONE"),
            ),
            arr_tags=ArrayAgg(
                "entries__tag",
                distinct=True,
                order_by="entries__tag",
                filter=Q(entries__active=True),
                default=Value([]),
            ),
            json_nums=JSONBAgg(
                "entries__num",
                distinct=True,
                order_by="entries__num",
                default=Value([]),
            ),
            all_flag=BoolAnd("entries__flag"),
            any_flag=BoolOr("entries__flag"),
        )
        .order_by("name")
    ]

    val_ann = list(
        W16Entry.objects.using(alias)
        .values("group__name")
        .annotate(
            tags=ArrayAgg("tag", distinct=True, order_by="tag"),
            nums_json=JSONBAgg("num", distinct=True, order_by="num"),
            all_true=BoolAnd("flag"),
            any_false=BoolOr(Q(flag=False)),
            joined=DbStringAgg("tag", delimiter=Value("+"), distinct=True, order_by="tag"),
        )
        .order_by("group__name")
    )

    return {
        "agg_db_str": agg_db_str,
        "agg_pg_str": agg_pg_str,
        "agg_array": agg_array,
        "agg_jsonb": agg_jsonb,
        "agg_bool": agg_bool,
        "ann_groups": ann_groups,
        "val_ann": val_ann,
    }


def _run_pg_search_scenario(alias: str, *, has_trgm: bool) -> dict:
    W16Article.objects.using(alias).all().delete()
    a1 = W16Article.objects.using(alias).create(
        title="PostgreSQL Full Text Search Guide",
        body="Learn how vectors and ranking work with PostgreSQL queries.",
    )
    a2 = W16Article.objects.using(alias).create(
        title="Python Database Performance",
        body="Fast native query compilers accelerate ORM workloads.",
    )
    a3 = W16Article.objects.using(alias).create(
        title="Search Indexing Deep Dive",
        body="Trigram similarity helps fuzzy text matching in PostgreSQL.",
    )
    W16Article.objects.using(alias).filter(pk=a1.pk).update(
        search_vec=SearchVector("title", "body", config="english")
    )
    W16Article.objects.using(alias).filter(pk=a2.pk).update(
        search_vec=SearchVector("title", "body", config="english")
    )
    W16Article.objects.using(alias).filter(pk=a3.pk).update(
        search_vec=SearchVector("title", "body", config="english")
    )
    a1_refreshed = W16Article.objects.using(alias).get(pk=a1.pk)

    lookup_search_str = list(
        W16Article.objects.using(alias)
        .filter(body__search="postgresql")
        .order_by("id")
        .values_list("title", flat=True)
    )
    lookup_search_q = list(
        W16Article.objects.using(alias)
        .filter(body__search=SearchQuery("native query", search_type="phrase"))
        .order_by("id")
        .values_list("title", flat=True)
    )
    ann_vec_str = list(
        W16Article.objects.using(alias)
        .annotate(search=SearchVector("title", "body"))
        .filter(search="postgresql")
        .order_by("id")
        .values_list("title", flat=True)
    )
    q_combined = (
        SearchQuery("postgresql", config="english")
        & ~SearchQuery("trigram", config="english")
    ) | SearchQuery("compilers", config="english")
    ann_vec_combined_q = list(
        W16Article.objects.using(alias)
        .annotate(
            search=SearchVector("title", config="english", weight="A")
            + SearchVector("body", config="english", weight="B")
        )
        .filter(search=q_combined)
        .order_by("id")
        .values_list("title", flat=True)
    )
    websearch_res = list(
        W16Article.objects.using(alias)
        .annotate(search=SearchVector("title", "body", config="english"))
        .filter(
            search=SearchQuery(
                '"full text" OR compilers', config="english", search_type="websearch"
            )
        )
        .order_by("id")
        .values_list("title", flat=True)
    )
    raw_res = list(
        W16Article.objects.using(alias)
        .annotate(search=SearchVector("title", "body", config="english"))
        .filter(search=SearchQuery("fuzzy & matching", config="english", search_type="raw"))
        .order_by("id")
        .values_list("title", flat=True)
    )
    stored_vec_res = list(
        W16Article.objects.using(alias)
        .filter(search_vec=SearchQuery("ranking", config="english"))
        .order_by("id")
        .values_list("title", flat=True)
    )

    vec = SearchVector("title", config="english", weight="A") + SearchVector(
        "body", config="english", weight="B"
    )
    qry = SearchQuery("postgresql", config="english")
    ranked = [
        (title, round(float(rank), 6), round(float(rank_cd), 6))
        for title, rank, rank_cd in W16Article.objects.using(alias)
        .annotate(
            rank=SearchRank(vec, qry, weights=[0.1, 0.2, 0.4, 1.0], normalization=2),
            rank_cd=SearchRank(vec, qry, cover_density=True),
        )
        .filter(rank__gt=0)
        .order_by("-rank", "id")
        .values_list("title", "rank", "rank_cd")
    ]

    out = {
        "a1_has_vec": bool(a1_refreshed.search_vec),
        "lookup_search_str": lookup_search_str,
        "lookup_search_q": lookup_search_q,
        "ann_vec_str": ann_vec_str,
        "ann_vec_combined_q": ann_vec_combined_q,
        "websearch_res": websearch_res,
        "raw_res": raw_res,
        "stored_vec_res": stored_vec_res,
        "ranked": ranked,
    }

    if has_trgm:
        trgm_scores = [
            (title, round(float(sim), 5), round(float(wsim), 5))
            for title, sim, wsim in W16Article.objects.using(alias)
            .annotate(
                sim=TrigramSimilarity("title", "PostgreSQL Search Guide"),
                wsim=TrigramWordSimilarity("trigram", "body"),
            )
            .order_by("id")
            .values_list("title", "sim", "wsim")
        ]
        trgm_sim_filter = list(
            W16Article.objects.using(alias)
            .filter(title__trigram_similar="PostgreSQL Full Text Search")
            .order_by("id")
            .values_list("title", flat=True)
        )
        trgm_wsim_filter = list(
            W16Article.objects.using(alias)
            .filter(body__trigram_word_similar="trigrams")
            .order_by("id")
            .values_list("title", flat=True)
        )
        out["trgm_scores"] = trgm_scores
        out["trgm_sim_filter"] = trgm_sim_filter
        out["trgm_wsim_filter"] = trgm_wsim_filter

    return out


def _run_pg_ranges_scenario(alias: str) -> dict:
    W16RangeRow.objects.using(alias).all().delete()
    utc = datetime.timezone.utc

    r1 = W16RangeRow.objects.using(alias).create(
        label="r1",
        int_range=NumericRange(1, 10),
        big_range=NumericRange(10000000000, 20000000000),
        dec_range=NumericRange(Decimal("1.50"), Decimal("5.50"), "[]"),
        date_range=DateRange(datetime.date(2025, 1, 1), datetime.date(2025, 6, 1)),
        dt_range=DateTimeTZRange(
            datetime.datetime(2025, 1, 1, 0, 0, tzinfo=utc),
            datetime.datetime(2025, 1, 10, 0, 0, tzinfo=utc),
        ),
        scalar_int=5,
    )
    r2 = W16RangeRow(
        label="r2",
        int_range=NumericRange(10, 20),
        big_range=NumericRange(20000000000, 30000000000),
        dec_range=NumericRange(Decimal("5.50"), Decimal("10.00"), "(]"),
        date_range=DateRange(datetime.date(2025, 6, 1), datetime.date(2025, 12, 31)),
        dt_range=DateTimeTZRange(
            datetime.datetime(2025, 1, 10, 0, 0, tzinfo=utc),
            datetime.datetime(2025, 1, 20, 0, 0, tzinfo=utc),
        ),
        scalar_int=15,
    )
    r2.save(using=alias)
    W16RangeRow.objects.using(alias).bulk_create(
        [
            W16RangeRow(
                label="r3_empty",
                int_range=Range(empty=True),
                big_range=NumericRange(None, 5000),
                dec_range=NumericRange(Decimal("0.00"), None),
                date_range=None,
                dt_range=None,
                scalar_int=50,
            ),
            W16RangeRow(
                label="r4_null",
                int_range=None,
                big_range=None,
                dec_range=None,
                date_range=None,
                dt_range=None,
                scalar_int=2,
            ),
        ]
    )

    W16RangeRow.objects.using(alias).filter(pk=r1.pk).update(
        int_range=NumericRange(1, 10, "[)")
    )
    r1.refresh_from_db(using=alias)

    all_rows = [
        (
            o.label,
            o.int_range,
            o.big_range,
            o.dec_range,
            o.date_range,
            o.dt_range,
        )
        for o in W16RangeRow.objects.using(alias).order_by("id")
    ]

    qs = W16RangeRow.objects.using(alias)
    lookups = {
        "contains_scalar": list(qs.filter(int_range__contains=5).values_list("label", flat=True)),
        "contains_range": list(
            qs.filter(int_range__contains=NumericRange(2, 8)).values_list("label", flat=True)
        ),
        "contained_by_range": list(
            qs.filter(int_range__contained_by=NumericRange(0, 15)).values_list("label", flat=True)
        ),
        "scalar_contained_by": list(
            qs.filter(scalar_int__contained_by=NumericRange(1, 10)).values_list("label", flat=True)
        ),
        "overlap": list(
            qs.filter(int_range__overlap=NumericRange(8, 12)).values_list("label", flat=True)
        ),
        "fully_lt": list(
            qs.filter(int_range__fully_lt=NumericRange(10, 15)).values_list("label", flat=True)
        ),
        "fully_gt": list(
            qs.filter(int_range__fully_gt=NumericRange(0, 10)).values_list("label", flat=True)
        ),
        "not_lt": list(
            qs.filter(int_range__not_lt=NumericRange(10, 15)).values_list("label", flat=True)
        ),
        "not_gt": list(
            qs.filter(int_range__not_gt=NumericRange(0, 10)).values_list("label", flat=True)
        ),
        "adjacent_to": list(
            qs.filter(int_range__adjacent_to=NumericRange(10, 15)).values_list("label", flat=True)
        ),
        "startswith": list(qs.filter(int_range__startswith=1).values_list("label", flat=True)),
        "endswith": list(qs.filter(int_range__endswith=20).values_list("label", flat=True)),
        "isempty": list(qs.filter(int_range__isempty=True).values_list("label", flat=True)),
        "lower_inc": list(qs.filter(dec_range__lower_inc=True).values_list("label", flat=True)),
        "upper_inc": list(qs.filter(dec_range__upper_inc=True).values_list("label", flat=True)),
        "exact": list(
            qs.filter(int_range=NumericRange(10, 20)).values_list("label", flat=True)
        ),
        "isnull": list(qs.filter(int_range__isnull=True).values_list("label", flat=True)),
        "date_contains": list(
            qs.filter(date_range__contains=datetime.date(2025, 3, 15)).values_list("label", flat=True)
        ),
        "dt_contains": list(
            qs.filter(
                dt_range__contains=datetime.datetime(2025, 1, 15, 12, 0, tzinfo=utc)
            ).values_list("label", flat=True)
        ),
    }

    return {"all_rows": all_rows, "lookups": lookups}


def _run_pg_hstore_scenario(alias: str) -> dict:
    W16HStoreRow.objects.using(alias).all().delete()

    h1 = W16HStoreRow.objects.using(alias).create(
        label="h1",
        data={"env": "prod", "region": "us-east", "note": 'a "quoted", \\val', "empty_v": None},
    )
    h2 = W16HStoreRow(label="h2", data={"env": "staging", "tier": "web"})
    h2.save(using=alias)
    W16HStoreRow.objects.using(alias).bulk_create(
        [
            W16HStoreRow(label="h3_empty", data={}),
            W16HStoreRow(label="h4_null", data=None),
        ]
    )

    h2.data = {"env": "staging", "tier": "worker"}
    h2.save(using=alias)
    W16HStoreRow.objects.using(alias).filter(pk=h1.pk).update(
        data={"env": "prod", "region": "us-east", "note": 'a "quoted", \\val', "empty_v": None}
    )

    all_rows = [
        (o.label, o.data) for o in W16HStoreRow.objects.using(alias).order_by("id")
    ]
    qs = W16HStoreRow.objects.using(alias)
    lookups = {
        "contains": list(qs.filter(data__contains={"env": "prod"}).values_list("label", flat=True)),
        "contained_by": list(
            qs.filter(
                data__contained_by={"env": "staging", "tier": "worker", "extra": "1"}
            ).values_list("label", flat=True)
        ),
        "has_key": list(qs.filter(data__has_key="region").values_list("label", flat=True)),
        "has_keys": list(
            qs.filter(data__has_keys=["env", "tier"]).values_list("label", flat=True)
        ),
        "has_any_keys": list(
            qs.filter(data__has_any_keys=["region", "tier"]).values_list("label", flat=True)
        ),
        "keys_contains": list(
            qs.filter(data__keys__contains=["env"]).values_list("label", flat=True)
        ),
        "values_contains": list(
            qs.filter(data__values__contains=["worker"]).values_list("label", flat=True)
        ),
        "key_exact": list(qs.filter(data__env="prod").values_list("label", flat=True)),
        "key_icontains": list(
            qs.filter(data__tier__icontains="WORK").values_list("label", flat=True)
        ),
        "key_isnull_true": list(
            qs.filter(data__region__isnull=True).values_list("label", flat=True)
        ),
        "key_val_none_isnull": list(
            qs.filter(data__empty_v__isnull=True).values_list("label", flat=True)
        ),
        "exact": list(
            qs.filter(data={"env": "staging", "tier": "worker"}).values_list("label", flat=True)
        ),
        "isnull": list(qs.filter(data__isnull=True).values_list("label", flat=True)),
    }
    return {"all_rows": all_rows, "lookups": lookups}


def _run_pg_2d_array_scenario(alias: str) -> dict:
    W16Array2DRow.objects.using(alias).all().delete()

    g1 = W16Array2DRow.objects.using(alias).create(
        label="g1",
        int_grid=[[1, 2], [3, 4]],
        str_grid=[["a", "b"], ["c", "d"]],
    )
    g2 = W16Array2DRow(
        label="g2",
        int_grid=[[10, 20], [30, 40]],
        str_grid=[["hello, world", "x\\y"], ["q", "r"]],
    )
    g2.save(using=alias)
    W16Array2DRow.objects.using(alias).bulk_create(
        [
            W16Array2DRow(label="g3_empty", int_grid=[], str_grid=[]),
            W16Array2DRow(label="g4_null", int_grid=None, str_grid=None),
        ]
    )
    W16Array2DRow.objects.using(alias).filter(pk=g1.pk).update(
        int_grid=[[1, 2], [3, 5]]
    )

    all_rows = [
        (o.label, o.int_grid, o.str_grid)
        for o in W16Array2DRow.objects.using(alias).order_by("id")
    ]
    qs = W16Array2DRow.objects.using(alias)
    lookups = {
        "exact_int": list(
            qs.filter(int_grid=[[1, 2], [3, 5]]).values_list("label", flat=True)
        ),
        "contains_int": list(
            qs.filter(int_grid__contains=[[1, 2]]).values_list("label", flat=True)
        ),
        "contained_by_int": list(
            qs.filter(int_grid__contained_by=[[1, 2], [3, 5], [9, 9]]).values_list(
                "label", flat=True
            )
        ),
        "overlap_int": list(
            qs.filter(int_grid__overlap=[[30, 99]]).values_list("label", flat=True)
        ),
        "isnull": list(qs.filter(int_grid__isnull=True).values_list("label", flat=True)),
        "str_isnull": list(qs.filter(str_grid__isnull=True).values_list("label", flat=True)),
    }
    return {"all_rows": all_rows, "lookups": lookups}


@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_sqlite_generated_field_stored_and_virtual(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_generated_field_scenario(stock_alias, include_virtual=True)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_generated_field_scenario(target_alias, include_virtual=True)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if mode == "unified_wire":
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_sqlite_composite_primary_key(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_composite_pk_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_composite_pk_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if mode == "unified_wire":
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_sqlite_string_agg_and_distinct_guard(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    expected = _run_sqlite_string_agg_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_sqlite_string_agg_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if mode == "unified_wire":
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons

    with stochelo.patch_django():
        with pytest.raises(NotSupportedError):
            W16Entry.objects.using(stock_alias).aggregate(
                d=DbStringAgg("tag", delimiter=Value("|"), distinct=True)
            )


def test_jsonbagg_respects_the_default_output_field(pg_env):
    from django.db import ProgrammingError

    alias = pg_env["uni"]
    rows = W16Entry.objects.using(alias)
    defaults = {
        "text": JSONBAgg("tag", default=Value("[]")),
        "typed": JSONBAgg("tag", default=Value("[]", output_field=models.JSONField())),
        "raw": JSONBAgg("tag", default="[]"),
    }
    expected = {"text": [], "typed": "[]", "raw": "[]"}

    async def aggregate():
        async with stochelo.aatomic(using=alias):
            group = await W16Group.objects.using(alias).acreate(name="defaults")
            row = await rows.acreate(group_id=group.pk, tag="new", num=1, flag=True)
            selected = rows.filter(pk=row.pk)
            assert await selected.filter(num=0).aaggregate(**defaults) == expected
            grouped = selected.values("pk").annotate(
                tags=JSONBAgg("tag", filter=Q(num=0), default=Value("[]"))
            )
            assert await grouped.aget() == {"pk": row.pk, "tags": []}
            with pytest.raises(ProgrammingError):
                async with stochelo.aatomic(using=alias):
                    await selected.aaggregate(tags=JSONBAgg("tag", default=Value(1)))
            assert await selected.aaggregate(**defaults) == {key: ["new"] for key in defaults}
            await selected.adelete()
            await group.adelete(using=alias)

    assert W16Entry.objects.using(pg_env["stock"]).filter(pk__lt=0).aggregate(**defaults) == expected
    with stochelo.patch_django(), stochelo.direct_driver():
        assert rows.filter(pk__lt=0).aggregate(**defaults) == expected
        asyncio.run(aggregate())


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_contrib_aggregates(pg_env, mode):
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    expected = _run_pg_contrib_aggregates_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_pg_contrib_aggregates_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_full_text_search_and_trigrams(pg_env, mode):
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    has_trgm = pg_env["has_trgm"]
    expected = _run_pg_search_scenario(stock_alias, has_trgm=has_trgm)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_pg_search_scenario(target_alias, has_trgm=has_trgm)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.parametrize("model, field", [(W16RangeRow, "int_range"), (W16HStoreRow, "data")])
def test_pg_exact_subquery_requires_a_single_row_slice(model, field):
    with stochelo.patch_django():
        inner = model.objects.values(field)
        with pytest.raises(ValueError, match="must be limited to one result using slicing"):
            model.objects.filter(**{field: models.Subquery(inner)})


@pytest.mark.parametrize("lookup", ["overlap", "contained_by", "fully_lt"])
def test_excluded_range_comparison_keeps_nullable_operands(pg_env, lookup):
    rows = W16RangeRow.objects.using(pg_env["stock"])
    rows.all().delete()
    for name, left, right in (
        ("left", None, (2, 5)),
        ("right", (1, 4), None),
        ("apart", (1, 4), (5, 7)),
        ("inside", (2, 4), (1, 5)),
    ):
        rows.create(label=name, int_range=left, other_range=right)

    condition = {f"int_range__{lookup}": F("other_range")}
    expected = list(rows.exclude(**condition).values_list("pk", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = W16RangeRow.objects.using(pg_env["uni"]).exclude(**condition)
        assert selected.update(label="changed") == len(expected)
    assert list(rows.filter(label="changed").values_list("pk", flat=True)) == expected


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_range_fields(pg_env, mode):
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    expected = _run_pg_ranges_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_pg_ranges_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.parametrize("use_tz", [False, True])
def test_async_datetime_range_bounds_follow_database_timezone(pg_env, monkeypatch, use_tz):
    alias = pg_env["uni"]
    stock = W16RangeRow.objects.using(pg_env["stock"])
    zone = "America/Toronto"
    if use_tz:
        monkeypatch.setitem(connections.databases[alias], "TIME_ZONE", zone)
    start = datetime.datetime(2026, 1, 15, 17, tzinfo=datetime.timezone.utc)
    end = datetime.datetime(2026, 7, 15, 16, tzinfo=datetime.timezone.utc)
    rows = stock.bulk_create([
        W16RangeRow(label=str(index), dt_range=span)
        for index, span in enumerate((Range(start, end, "(]"), (None, end), (start, None), Range(empty=True), None))
    ])
    winter = "2026-01-15T12:00:00" + ("-05:00" if use_tz else "")
    summer = "2026-07-15T12:00:00" + ("-04:00" if use_tz else "")

    async def read():
        async with stochelo.aatomic(using=alias):
            selected = W16RangeRow.objects.using(alias).filter(pk__in=[row.pk for row in rows]).order_by("pk")
            first = await selected.aget(pk=rows[0].pk)
            assert first.dt_range.lower.isoformat() == winter
            assert first.dt_range.upper.isoformat() == summer
            assert first.dt_range.bounds == "(]"
            spans = [span async for span in selected.values_list("dt_range", flat=True)]
            assert spans[0] == first.dt_range
            assert spans[1].lower is None and spans[1].upper.isoformat() == summer
            assert spans[2].lower.isoformat() == winter and spans[2].upper is None
            assert spans[3].isempty and spans[4] is None
            result = await selected.aaggregate(spans=ArrayAgg("dt_range", order_by="pk"))
            assert result["spans"] == spans
            assert result["spans"][0].lower.isoformat() == winter
            assert result["spans"][0].upper.isoformat() == summer

    with override_settings(USE_TZ=use_tz, TIME_ZONE="UTC" if use_tz else zone):
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(read())


@pytest.mark.parametrize("lookup", ["startswith", "endswith", "startswith__in"])
def test_excluded_range_bounds_check_the_range_column(pg_env, lookup):
    rows = W16RangeRow.objects.using(pg_env["stock"])
    rows.all().delete()
    for i, span in enumerate((None, Range(empty=True), (None, 5), (1, None), (1, 5), (2, 6))):
        rows.create(label=str(i), int_range=span)
    value = {"startswith": 1, "endswith": 5, "startswith__in": [1, None]}[lookup]
    condition = {f"int_range__{lookup}": value}
    expected = list(rows.exclude(**condition).values_list("pk", flat=True))
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = W16RangeRow.objects.using(pg_env["uni"]).exclude(**condition)
        assert selected.update(label="changed") == len(expected)
    assert list(rows.filter(label="changed").values_list("pk", flat=True)) == expected


@pytest.mark.parametrize("lookup", ["data__env", "data__env__lower"])
def test_excluded_hstore_key_keeps_missing_keys_out_of_updates(pg_env, lookup):
    from django.db.models.functions import Lower
    from django.test.utils import register_lookup

    if not pg_env["has_hstore"]:
        pytest.skip("hstore is unavailable")
    rows = W16HStoreRow.objects.using(pg_env["stock"])
    rows.all().delete()
    values = (None, {}, {"env": None}, {"env": "dev"}, {"env": "prod"}, {"env": "PROD"})
    for i, data in enumerate(values):
        rows.create(label=str(i), data=data)
    condition = {lookup: "prod"}

    async def update():
        async with stochelo.aatomic(using=pg_env["uni"]):
            selected = W16HStoreRow.objects.using(pg_env["uni"]).exclude(**condition)
            return await selected.aupdate(label="changed")

    with register_lookup(models.TextField, Lower):
        expected = list(rows.exclude(**condition).values_list("pk", flat=True))
        with stochelo.patch_django(), stochelo.direct_driver():
            assert asyncio.run(update()) == len(expected)
    assert list(rows.filter(label="changed").values_list("pk", flat=True)) == expected


@pytest.mark.parametrize("threshold", [None, 0])
@override_settings(USE_TZ=False, TIME_ZONE="UTC")
def test_async_range_batch_uses_transaction_zone(pg_env, monkeypatch, threshold):
    from django.db.models.expressions import RawSQL

    alias = pg_env["uni"]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "prepare_threshold", threshold)
    start = datetime.datetime(2026, 1, 15, 12)
    end = datetime.datetime(2026, 7, 15, 12)

    async def insert():
        async with stochelo.aatomic(using=alias):
            rows = W16RangeRow.objects.using(alias)
            anchor = await rows.acreate(label="anchor")
            zone = RawSQL("set_config('TimeZone', %s, true)", ["America/Toronto"], output_field=models.TextField())
            selected = rows.filter(pk=anchor.pk).annotate(zone=zone)
            assert await selected.values_list("zone", flat=True).aget() == "America/Toronto"
            return await rows.abulk_create([
                W16RangeRow(label="both", dt_range=(start, end)),
                W16RangeRow(label="open", dt_range=(None, end)),
                W16RangeRow(label="null"),
            ])

    with stochelo.patch_django(), stochelo.direct_driver():
        saved = asyncio.run(insert())
    with connections[pg_env["stock"]].cursor() as cursor:
        cursor.execute(
            "SELECT lower(dt_range) AT TIME ZONE 'UTC', upper(dt_range) AT TIME ZONE 'UTC' "
            "FROM stochelo_w16_range_row WHERE id IN (%s, %s, %s) ORDER BY id",
            [row.pk for row in saved],
        )
        assert cursor.fetchall() == [
            (start.replace(hour=17), end.replace(hour=16)),
            (None, end.replace(hour=16)),
            (None, None),
        ]


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
@override_settings(USE_TZ=False)
def test_datetime_range_contains_naive_bounds(pg_env, mode):
    start = datetime.datetime(2025, 1, 1)
    end = datetime.datetime(2025, 1, 2)
    rows = W16RangeRow.objects.using(pg_env["stock"])
    row = rows.create(label="naive", dt_range=(start, end))

    def contains_bounds(alias):
        selected = W16RangeRow.objects.using(alias).filter(pk=row.pk)
        return [selected.filter(dt_range__contains=value).exists() for value in (start, end)]

    expected = contains_bounds(pg_env["stock"])
    assert expected == [True, False]
    alias = pg_env["uni"] if mode == "unified_wire" else pg_env["stock"]
    driver = nullcontext() if mode == "patch" else stochelo.direct_driver()
    with stochelo.patch_django(), driver:
        stochelo.reset_telemetry()
        assert contains_bounds(alias) == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("server_binding", [False, True])
@override_settings(USE_TZ=False, TIME_ZONE="America/Toronto")
def test_async_bulk_local_range_bounds(pg_env, monkeypatch, server_binding):
    alias = pg_env["uni"]
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", server_binding)
    start = datetime.datetime(2026, 1, 15, 12)
    end = datetime.datetime(2026, 7, 15, 12)

    async def insert():
        async with stochelo.aatomic(using=alias):
            return await W16RangeRow.objects.using(alias).abulk_create([
                W16RangeRow(label="both", dt_range=(start, end)),
                W16RangeRow(label="open", dt_range=(start, None)),
                W16RangeRow(label="last", dt_range=(None, end)),
            ], batch_size=2)

    with stochelo.patch_django(), stochelo.direct_driver():
        first, second, last = asyncio.run(insert())
    with connections[pg_env["stock"]].cursor() as cursor:
        cursor.execute(
            "SELECT lower(dt_range) AT TIME ZONE 'UTC', upper(dt_range) AT TIME ZONE 'UTC' "
            "FROM stochelo_w16_range_row WHERE id IN (%s, %s, %s) ORDER BY id",
            [first.pk, second.pk, last.pk],
        )
        assert cursor.fetchall() == [
            (start.replace(hour=17), end.replace(hour=16)),
            (start.replace(hour=17), None),
            (None, end.replace(hour=16)),
        ]


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("warm", [False, True])
def test_async_compiled_hstore_queries_use_database_type_handlers(pg_env, warm):
    if not pg_env["has_hstore"]:
        pytest.skip("hstore is unavailable")
    alias = pg_env["uni"]
    rows = W16HStoreRow.objects.using(pg_env["stock"])
    rows.all().delete()
    data = {"env": "prod", "note": None}
    row = rows.create(label="one", data=data)
    rows.create(label="two", data={})
    if warm:
        connections[alias].ensure_connection()
    else:
        connections[alias].close()

    async def update():
        async with stochelo.aatomic(using=alias):
            selected = (
                W16HStoreRow.objects.using(alias)
                .alias(env=F("data__env"))
                .filter(env__isnull=False)
            )
            assert [v async for v in selected.values_list("data", flat=True)] == [data]
            assert await selected.filter(data__contains={"env": "prod"}).aupdate(
                data={"env": "test"}
            ) == 1
            assert (await selected.aget()).data == {"env": "test"}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(update())
    assert rows.get(pk=row.pk).data == {"env": "test"}


@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_hstore_field(pg_env, mode):
    if not pg_env["has_hstore"]:
        pytest.skip("PostgreSQL hstore extension could not be created")
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    expected = _run_pg_hstore_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_pg_hstore_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize(
    "model, fields, condition",
    [
        (W16Array2DRow, {"int_grid": [[1, 2], [3, 4]]}, {"int_grid__0__0": 1}),
        (W16Array2DRow, {"int_grid": [[1, 2], [3, 4]]}, {"int_grid__0_1": [[1, 2]]}),
        (W16RangeRow, {"int_range": (1, 5)}, {"int_range__gte": (1, 3)}),
        (W16RangeRow, {"int_range": (1, 5)}, {"int_range__isempty__in": [False]}),
        (W16HStoreRow, {"data": {"env": "prod"}}, {"data__in": [{"env": "prod"}]}),
    ],
)
def test_async_postgres_field_lookups_in_transaction(pg_env, model, fields, condition):
    if model is W16HStoreRow and not pg_env["has_hstore"]:
        pytest.skip("hstore is unavailable")
    rows = model.objects.using(pg_env["stock"])
    rows.all().delete()
    match = rows.create(label="match", **fields)
    rows.create(label="other")
    assert rows.get(**condition).pk == match.pk
    alias = pg_env["uni"]

    async def update():
        async with stochelo.aatomic(using=alias):
            query = model.objects.using(alias)
            selected = query.filter(**condition)
            assert [row.pk async for row in selected] == [match.pk]
            assert await selected.aupdate(label="updated") == 1
            row, created = await query.aupdate_or_create(
                **condition, defaults={"label": "found"}
            )
            assert not created and row.pk == match.pk

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(update())
    assert list(rows.values_list("label", flat=True)) == ["found", "other"]


@pytest.mark.parametrize("lookup", ["exact", "contains", "contained_by", "overlap"])
@pytest.mark.parametrize("value", [[["1", "2"]], [[1, "2"]], [(1, 2)]])
def test_pg_nested_array_lookup_keeps_inner_types(pg_env, lookup, value):
    from django.db import DataError

    alias = pg_env["uni"]
    rows = W16Array2DRow.objects.using(alias)
    rows.all().delete()
    row = rows.create(label="keep", int_grid=[[1, 2]])
    filters = {f"int_grid__{lookup}": value}
    with pytest.raises(DataError):
        W16Array2DRow.objects.using(pg_env["stock"]).filter(**filters).count()

    async def delete():
        async with stochelo.aatomic(using=alias):
            with pytest.raises(DataError):
                async with stochelo.aatomic(using=alias):
                    await rows.filter(**filters).adelete()
            assert (await rows.aget()).pk == row.pk

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(DataError):
            rows.filter(**filters).update(label="changed")
        asyncio.run(delete())
    assert rows.get().label == "keep"


@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire", "atomic"])
@pytest.mark.parametrize("write", ["create", "save", "bulk", "update", "upsert"])
def test_pg_array_writes_preserve_element_width(pg_env, mode, write):
    stock = pg_env["stock"]
    alias = pg_env["uni"] if mode in ("unified_wire", "atomic") else stock
    rows = W16Array2DRow.objects.using(stock)
    value = [["x" * 33, "ok"]]

    def store(db):
        queryset = W16Array2DRow.objects.using(db)
        obj = queryset.create(label="test", str_grid=value if write == "create" else None)
        obj.str_grid = value
        if write == "save":
            obj.save(using=db, update_fields=["str_grid"])
        elif write == "bulk":
            queryset.bulk_create([W16Array2DRow(label="bulk", str_grid=value)])
        elif write == "update":
            assert queryset.filter(pk=obj.pk).update(str_grid=value) == 1
        elif write == "upsert":
            queryset.bulk_create(
                [obj], update_conflicts=True, update_fields=["str_grid"], unique_fields=["pk"]
            )

    async def store_in_transaction():
        queryset = W16Array2DRow.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            obj = await queryset.acreate(label="test", str_grid=value if write == "create" else None)
            obj.str_grid = value
            if write == "save":
                await obj.asave(using=alias, update_fields=["str_grid"])
            elif write == "bulk":
                await queryset.abulk_create([W16Array2DRow(label="bulk", str_grid=value)])
            elif write == "update":
                assert await queryset.filter(pk=obj.pk).aupdate(str_grid=value) == 1
            elif write == "upsert":
                await queryset.abulk_create(
                    [obj], update_conflicts=True, update_fields=["str_grid"], unique_fields=["pk"]
                )

    rows.all().delete()
    store(stock)
    expected = list(rows.values_list("label", "str_grid"))
    assert expected[-1][1] == [["x" * 32, "ok"]]
    rows.all().delete()
    with stochelo.patch_django(), stochelo.direct_driver() if mode != "patch" else nullcontext():
        if mode == "atomic":
            asyncio.run(store_in_transaction())
        else:
            store(alias)
    assert list(rows.values_list("label", "str_grid")) == expected


def test_postgres_write_casts_stay_off_sqlite(pg_env, sqlite_aliases):
    if not pg_env["has_hstore"]:
        pytest.skip("hstore is unavailable")
    stock, sqlite = sqlite_aliases
    with connections[stock].schema_editor() as editor:
        editor.create_model(W16HStoreRow)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            pg_rows = W16HStoreRow.objects.using(pg_env["uni"])
            row = pg_rows.create(label="before", data={"a": "b"})
            rows = W16HStoreRow.objects.using(sqlite)
            obj = rows.create(label="sqlite", data=None)
            assert rows.filter(pk=obj.pk).update(data=None) == 1
            rows.bulk_create([W16HStoreRow(label="second", data=None)])
            assert pg_rows.filter(pk=row.pk).update(data={"a": "c"}) == 1
        assert list(W16HStoreRow.objects.using(stock).values_list("data", flat=True)) == [None, None]
        assert W16HStoreRow.objects.using(pg_env["stock"]).get(pk=row.pk).data == {"a": "c"}
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(W16HStoreRow)


@pytest.mark.parametrize("automatic", [False, True])
def test_copy_keeps_valid_string_arrays_and_casts_long_elements(pg_env, automatic):
    from django.test.utils import isolate_apps

    alias = pg_env["uni"]
    stock = connections[pg_env["stock"]]
    with isolate_apps():
        class Tags(models.Model):
            if not automatic:
                id = models.IntegerField(primary_key=True)
            tags = ArrayField(models.CharField(max_length=3))

            class Meta:
                app_label = "contenttypes"
                db_table = "stochelo_copy_string_array"

        with stock.schema_editor() as editor:
            editor.create_model(Tags)
        try:
            for start, last, copies in [(1, "éxy", 1), (11, "éxyz", 0)]:
                batch = [Tags(pk=i, tags=["éxy", None]) for i in range(start, start + 10)]
                batch[-1].tags[0] = last
                stochelo.reset_wire_telemetry()
                with stochelo.patch_django(), stochelo.direct_driver():
                    Tags.objects.using(alias).bulk_create(batch)
                    assert stochelo.get_wire_telemetry().copy_bulk_inserts == copies
                assert all(not obj._state.adding and obj._state.db == alias for obj in batch)
            values = Tags.objects.using(stock.alias).order_by("id").values_list("tags", flat=True)
            assert list(values) == [["éxy", None]] * 20
        finally:
            with stock.schema_editor() as editor:
                editor.delete_model(Tags)


@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_2d_array_field(pg_env, mode):
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    expected = _run_pg_2d_array_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual = _run_pg_2d_array_scenario(target_alias)
        exact_str_labels = list(
            W16Array2DRow.objects.using(target_alias)
            .filter(str_grid=[["a", "b"], ["c", "d"]])
            .values_list("label", flat=True)
        )
        contains_str_labels = list(
            W16Array2DRow.objects.using(target_alias)
            .filter(str_grid__contains=[["a", "b"]])
            .values_list("label", flat=True)
        )
        overlap_str_labels = list(
            W16Array2DRow.objects.using(target_alias)
            .filter(str_grid__overlap=[["c", "d"]])
            .values_list("label", flat=True)
        )
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert exact_str_labels == ["g1"]
    assert contains_str_labels == ["g1"]
    assert overlap_str_labels == ["g1"]
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg_generated_field_and_composite_pk(pg_env, mode):
    stock_alias = pg_env["stock"]
    uni_alias = pg_env["uni"]
    include_virtual = pg_env["supports_virtual_gen"]
    expected_gen = _run_generated_field_scenario(stock_alias, include_virtual=include_virtual)
    expected_cpk = _run_composite_pk_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    with stochelo.patch_django(), wire_cm:
        actual_gen = _run_generated_field_scenario(target_alias, include_virtual=include_virtual)
        actual_cpk = _run_composite_pk_scenario(target_alias)
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()

    assert actual_gen == expected_gen
    assert actual_cpk == expected_cpk
    assert snap.native_executions > 0
    assert snap.fallback_executions == 0, snap.fallback_reasons
    if use_wire:
        assert wire_snap.direct_wire_executions > 0
        assert wire_snap.direct_wire_fallbacks == 0, wire_snap.fallback_reasons


def test_async_save_only_generated_fields(pg_env):
    alias = pg_env["uni"]

    async def save():
        async with stochelo.aatomic(using=alias):
            rows = W16GenStored.objects.using(alias)
            item = await rows.acreate(a=5, b=3)
            item.a = 99
            await item.asave(update_fields=["total"])
            saved = await rows.aget(pk=item.pk)
            assert (saved.a, saved.total) == (5, 8)
            await item.adelete()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(save())


@pytest.mark.parametrize("operation", ["asave", "aupdate_or_create"])
@pytest.mark.parametrize("mode", ["pool", "atomic", "wrapped"])
def test_pg_async_refreshes_generated_fields_after_update(pg_env, operation, mode):
    alias = pg_env["uni"]
    original = W16GenStored.objects.using(alias).create(a=2, b=3)
    statements = []

    def observe(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    class Rollback(Exception):
        pass

    async def update():
        rows = W16GenStored.objects.using(alias)
        with connections[alias].execute_wrapper(observe) if mode == "wrapped" else nullcontext():
            async with stochelo.aatomic(using=alias) if mode == "atomic" else nullcontext():
                if operation == "asave":
                    obj = original
                    obj.a = 9
                    await obj.asave(using=alias, update_fields=["a"])
                else:
                    obj, created = await rows.aupdate_or_create(pk=original.pk, defaults={"a": 9})
                    assert not created
                assert (obj.a, obj.total, obj.doubled) == (9, 12, 18)
                if mode == "atomic":
                    raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(Rollback) if mode == "atomic" else nullcontext():
            asyncio.run(update())
    stored = W16GenStored.objects.using(alias).get(pk=original.pk)
    expected = (2, 5, 4) if mode == "atomic" else (9, 12, 18)
    assert (stored.a, stored.total, stored.doubled) == expected
    if mode == "wrapped":
        updates = [sql for sql in statements if sql.startswith("UPDATE")]
        assert len(updates) == 1 and "RETURNING" in updates[0]


@pytest.mark.parametrize("operation", ["asave", "aupdate_or_create"])
@pytest.mark.parametrize("value", [10, F("b") + 3])
def test_pg_async_generated_update_keeps_unrelated_fields_deferred(pg_env, operation, value):
    alias = pg_env["stock"]
    original = W16GenStored.objects.using(alias).create(a=3, b=7)

    async def update():
        rows = W16GenStored.objects.using(alias).only("b")
        async with stochelo.aatomic(using=alias):
            if operation == "asave":
                obj = await rows.aget(pk=original.pk)
                obj.b = value
                await obj.asave(update_fields=["b"])
            else:
                obj, created = await rows.aupdate_or_create(pk=original.pk, defaults={"b": value})
                assert not created
            assert obj.b == 10
            assert obj.__dict__.get("total") == 13
            assert {"a", "doubled"} <= obj.get_deferred_fields()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(update())


@pytest.mark.parametrize("value, expected", [(0, False), (1, True), ("False", False), ("t", True)])
def test_pg_boolean_writes_in_aatomic(pg_env, value, expected):
    alias = pg_env["uni"]
    group = W16Group.objects.using(alias).create(name="flags")

    async def write():
        async with stochelo.aatomic(using=alias):
            rows = W16Entry.objects.using(alias)
            obj = await rows.acreate(group=group, tag="new", num=1, flag=value)
            assert obj.flag == value and type(obj.flag) is type(value)
            assert (await rows.aget(pk=obj.pk)).flag is expected
            assert await rows.filter(pk=obj.pk).aupdate(active=value) == 1
            return obj.pk

    with stochelo.patch_django(), stochelo.direct_driver():
        pk = asyncio.run(write())
    saved = W16Entry.objects.using(alias).get(pk=pk)
    assert saved.flag is expected and saved.active is expected


def _seed_memberships(alias):
    teams = W16Team.objects.using(alias)
    teams.all().delete()
    first = teams.create(name="first")
    second = teams.create(name="second")
    return W16Membership.objects.using(alias).bulk_create(
        [
            W16Membership(member_id=7, team=first, score=10),
            W16Membership(member_id=7, team=second, score=20),
            W16Membership(member_id=8, team=first, score=30),
        ]
    )


def _membership_scores(alias):
    return {row.pk: row.score for row in W16Membership.objects.using(alias)}


def _selected_membership(alias):
    return W16Membership.objects.using(alias).filter(member_id=7, team__name="first")


@pytest.mark.parametrize("internal", [False, True], ids=["update", "_update"])
def test_composite_pk_joined_update(sqlite_aliases, internal):
    stock, unified = sqlite_aliases
    target, sibling, other = _seed_memberships(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = _selected_membership(unified)
        if internal:
            affected = selected._update([(W16Membership._meta.get_field("score"), None, 11)])
        else:
            affected = selected.update(score=F("score") + 1)

    assert _membership_scores(stock) == {target.pk: 11, sibling.pk: 20, other.pk: 30}
    assert affected == 1


@pytest.mark.parametrize("raw", [False, True], ids=["delete", "_raw_delete"])
def test_composite_pk_joined_delete(sqlite_aliases, raw):
    stock, unified = sqlite_aliases
    _, sibling, other = _seed_memberships(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = _selected_membership(unified)
        affected = selected._raw_delete(unified) if raw else selected.delete()[0]

    assert _membership_scores(stock) == {sibling.pk: 20, other.pk: 30}
    assert affected == 1


def test_cascade_with_composite_pk_children_and_signals(sqlite_aliases):
    stock, unified = sqlite_aliases
    target, sibling, other = _seed_memberships(stock)
    seen = []

    def on_delete(sender, instance, **kwargs):
        seen.append(instance.pk)

    pre_delete.connect(on_delete, sender=W16Membership)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            total, counts = target.team.delete(using=unified)
    finally:
        pre_delete.disconnect(on_delete, sender=W16Membership)

    assert _membership_scores(stock) == {sibling.pk: 20}
    assert sorted(seen) == [target.pk, other.pk]
    assert total == 3
    assert counts == {W16Team._meta.label: 1, W16Membership._meta.label: 2}


def test_composite_pk_exclude_correlates_all_columns(sqlite_aliases):
    stock, unified = sqlite_aliases
    target, sibling, other = _seed_memberships(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        affected = W16Membership.objects.using(unified).exclude(
            team__memberships__score=10
        ).update(score=99)
    assert _membership_scores(stock) == {target.pk: 10, sibling.pk: 99, other.pk: 30}
    assert affected == 1


@pytest.mark.parametrize("operation", ["aupdate", "asave", "abulk_update", "aupdate_or_create"])
def test_pg_async_composite_pk_updates(pg_env, operation):
    alias = pg_env["stock"]
    target, sibling, other = _seed_memberships(alias)
    target.score = 99
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = W16Membership.objects.using(alias)
        if operation == "aupdate":
            assert asyncio.run(_selected_membership(alias).aupdate(score=99)) == 1
        elif operation == "asave":
            asyncio.run(target.asave(update_fields=["score"]))
        elif operation == "abulk_update":
            assert asyncio.run(rows.abulk_update([target], ["score"])) == 1
        else:
            obj, created = asyncio.run(
                rows.aupdate_or_create(pk=target.pk, defaults={"score": 99})
            )
            assert not created and obj.pk == target.pk

    assert _membership_scores(alias) == {target.pk: 99, sibling.pk: 20, other.pk: 30}


@pytest.mark.parametrize("instance", [False, True], ids=["queryset", "instance"])
def test_pg_async_composite_pk_delete(pg_env, instance):
    alias = pg_env["stock"]
    target, sibling, other = _seed_memberships(alias)
    stochelo.reset_async_wire_telemetry()
    with stochelo.patch_django(), stochelo.direct_driver():
        selected = target if instance else _selected_membership(alias)
        affected, counts = asyncio.run(selected.adelete())

    assert _membership_scores(alias) == {sibling.pk: 20, other.pk: 30}
    assert (affected, counts) == (1, {W16Membership._meta.label: 1})
    if instance:
        assert target.pk == (None, None)
    else:
        assert stochelo.get_async_wire_telemetry().async_wire_executions == 1


def test_pg_async_composite_pk_partial_refresh(pg_env):
    alias = pg_env["stock"]
    target, _, _ = _seed_memberships(alias)
    target.score = 99
    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(target.arefresh_from_db(fields=["score"]))
    assert target.score == 10
