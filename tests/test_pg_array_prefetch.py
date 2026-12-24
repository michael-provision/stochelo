from contextlib import nullcontext
import json
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pap-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.postgres"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.db import IntegrityError, connections, models
from django.db.models import Count, F, Prefetch, Value
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import JSONObject, Lower
from django.db.models.query import ModelIterable
import django.db.models.query as django_query_mod
import pytest

import stochelo


class PapTagChoice(models.TextChoices):
    ALPHA = "alpha", "Alpha"
    BETA = "beta", "Beta"
    GAMMA = "gamma", "Gamma"


class PapCustomJsonDecoder(json.JSONDecoder):
    def decode(self, s, *args, **kwargs):
        val = super().decode(s, *args, **kwargs)
        if isinstance(val, dict):
            return {**val, "_decoded": True}
        return val


class PapCustomIterable(ModelIterable):
    def __iter__(self):
        for obj in super().__iter__():
            obj._from_custom_iter = True
            yield obj


class PapCustomIterQuerySet(models.QuerySet):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._iterable_class = PapCustomIterable


class PapCustomIterManager(models.Manager):
    def get_queryset(self):
        return PapCustomIterQuerySet(self.model, using=self._db)


class PapOrg(models.Model):
    name = models.CharField(max_length=64)
    extra = models.CharField(max_length=64, default="org_extra")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_org"
        ordering = ["id"]


class PapCategory(models.Model):
    name = models.CharField(max_length=64)
    extra = models.CharField(max_length=64, default="cat_extra")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_category"
        ordering = ["id"]


class PapParent(models.Model):
    org = models.ForeignKey(
        PapOrg, on_delete=models.CASCADE, null=True, related_name="parents"
    )
    name = models.CharField(max_length=64)
    notes = models.TextField(default="parent_notes")

    objects = models.Manager()
    custom_iter = PapCustomIterManager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_parent"
        ordering = ["id"]


class PapProfile(models.Model):
    parent = models.OneToOneField(
        PapParent, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=128)
    secret = models.CharField(max_length=64, default="secret_val")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_profile"
        ordering = ["id"]


class PapTag(models.Model):
    category = models.ForeignKey(
        PapCategory, on_delete=models.CASCADE, null=True, related_name="tags"
    )
    label = models.CharField(max_length=64)
    extra = models.CharField(max_length=64, default="tag_extra")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_tag"
        ordering = ["id"]


class PapTagNote(models.Model):
    tag = models.ForeignKey(
        PapTag, on_delete=models.CASCADE, related_name="notes"
    )
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_tag_note"
        ordering = ["id"]


class PapChild(models.Model):
    parent = models.ForeignKey(
        PapParent, on_delete=models.CASCADE, related_name="children"
    )
    category = models.ForeignKey(
        PapCategory, on_delete=models.CASCADE, null=True, related_name="children"
    )
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    notes = models.TextField(default="child_notes")
    tags = models.ManyToManyField(PapTag, related_name="children")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_child"
        ordering = ["id"]


class PapGenericLink(models.Model):
    label = models.CharField(max_length=64)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveBigIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_generic_link"
        ordering = ["id"]


class PapJsonDoc(models.Model):
    code = models.CharField(max_length=64, unique=True)
    items_db_def = models.JSONField(db_default=[])
    meta_db_def = models.JSONField(db_default={})
    items_both = models.JSONField(default=list, db_default=[])
    meta_both = models.JSONField(default=dict, db_default={})
    items_val_def = models.JSONField(
        db_default=Value([], output_field=models.JSONField())
    )
    meta_val_def = models.JSONField(
        db_default=Value({}, output_field=models.JSONField())
    )
    meta_json_obj = models.JSONField(db_default=JSONObject())
    nested_def = models.JSONField(db_default={"nested": [1, 2], "ok": True})

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_json_doc"
        ordering = ["id"]


class PapCustomJsonDoc(models.Model):
    code = models.CharField(max_length=64, unique=True)
    payload = models.JSONField(db_default={}, decoder=PapCustomJsonDecoder)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_custom_json_doc"
        ordering = ["id"]


class PapRunGroup(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_run_group"
        ordering = ["id"]


class PapRun(models.Model):
    group = models.ForeignKey(
        PapRunGroup, on_delete=models.CASCADE, null=True, related_name="runs"
    )
    code = models.CharField(max_length=64, unique=True)
    tags = ArrayField(models.CharField(max_length=64), null=True)
    choice_tags = ArrayField(
        models.CharField(max_length=16, choices=PapTagChoice.choices), null=True
    )
    texts = ArrayField(models.TextField(), null=True)
    i2 = ArrayField(models.SmallIntegerField(), null=True)
    i4 = ArrayField(models.IntegerField(), null=True)
    i8 = ArrayField(models.BigIntegerField(), null=True)
    pos_i4 = ArrayField(models.PositiveIntegerField(), null=True)
    pos_i8 = ArrayField(models.PositiveBigIntegerField(), null=True)
    bools = ArrayField(models.BooleanField(), null=True)
    floats = ArrayField(models.FloatField(), null=True)
    uids = ArrayField(models.UUIDField(), null=True)
    def_list = ArrayField(models.CharField(max_length=32), default=list)
    db_def_empty = ArrayField(models.CharField(max_length=32), db_default=[])
    db_def_vals = ArrayField(models.CharField(max_length=32), db_default=["x", "y"])
    db_def_ints = ArrayField(models.IntegerField(), db_default=[3, 5])

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_run"
        ordering = ["id"]


class PapRawArray(models.Model):
    code = models.CharField(max_length=32, unique=True)
    bp = ArrayField(models.CharField(max_length=4), null=True)
    f4 = ArrayField(models.FloatField(), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pap_raw_array"
        managed = False
        ordering = ["id"]


COMMON_MODELS = (
    ContentType,
    PapOrg,
    PapCategory,
    PapParent,
    PapProfile,
    PapTag,
    PapTagNote,
    PapChild,
    PapGenericLink,
    PapJsonDoc,
    PapCustomJsonDoc,
)

PG_EXTRA_MODELS = (PapRunGroup, PapRun)

PAP_PG_DROP_TABLES = (
    "stochelo_pap_raw_array",
    "stochelo_pap_run",
    "stochelo_pap_run_group",
    "stochelo_pap_generic_link",
    "stochelo_pap_child_tags",
    "stochelo_pap_child",
    "stochelo_pap_tag_note",
    "stochelo_pap_tag",
    "stochelo_pap_profile",
    "stochelo_pap_parent",
    "stochelo_pap_category",
    "stochelo_pap_org",
    "stochelo_pap_json_doc",
    "stochelo_pap_custom_json_doc",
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
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _ensure_sqlite_schema(alias: str) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in COMMON_MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)


def _clear_common_tables(alias: str) -> None:
    conn = connections[alias]
    if conn.vendor == "postgresql":
        tables = ", ".join(
            conn.ops.quote_name(m._meta.db_table)
            for m in COMMON_MODELS
            if m is not ContentType
        )
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {tables} RESTART IDENTITY CASCADE")
    else:
        for m in reversed(COMMON_MODELS):
            if m is ContentType:
                continue
            m.objects.using(alias).all().delete()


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
    db_file = str(tmp_path_factory.mktemp("pap_sqlite") / "pap.sqlite3")
    _register_alias("pap_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias(
        "pap_sq_uni",
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file},
    )
    _ensure_sqlite_schema("pap_sq_stock")
    yield ("pap_sq_stock", "pap_sq_uni")
    for alias in ("pap_sq_stock", "pap_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL 18 is not reachable")
    _register_alias("pap_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("pap_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["pap_pg_stock"]
    with conn.cursor() as cur:
        for tbl in PAP_PG_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    existing = set(conn.introspection.table_names())
    with conn.schema_editor() as editor:
        for model in COMMON_MODELS + PG_EXTRA_MODELS:
            if model._meta.db_table not in existing:
                editor.create_model(model)
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE "stochelo_pap_raw_array" (
                "id" bigserial PRIMARY KEY,
                "code" varchar(32) NOT NULL UNIQUE,
                "bp" char(4)[],
                "f4" float4[]
            )
            """
        )
    yield ("pap_pg_stock", "pap_pg_uni")
    try:
        with connections["pap_pg_stock"].cursor() as cur:
            for tbl in PAP_PG_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    finally:
        for alias in ("pap_pg_stock", "pap_pg_uni"):
            try:
                connections[alias].close()
            except Exception:
                pass


def _run_json_db_default_scenario(alias: str):
    _clear_common_tables(alias)

    d1 = PapJsonDoc.objects.using(alias).create(code="c1")
    d2 = PapJsonDoc.objects.using(alias).create(
        code="c2",
        items_db_def=[10],
        meta_db_def={"k": "v"},
        items_both=["a"],
        meta_both={"x": 1},
    )
    items_dd = PapJsonDoc._meta.get_field("items_db_def").get_default()
    meta_dd = PapJsonDoc._meta.get_field("meta_db_def").get_default()
    d3 = PapJsonDoc.objects.using(alias).create(
        code="c3",
        items_db_def=items_dd,
        meta_db_def=meta_dd,
    )

    # Fresh container isolation on create()
    assert d1.items_db_def == []
    assert d1.meta_db_def == {}
    assert d1.items_db_def is not d3.items_db_def
    assert d1.meta_db_def is not d3.meta_db_def
    assert d1.nested_def is not d3.nested_def
    d1.items_db_def.append("mutated_in_mem")
    d1.meta_db_def["mut"] = 1
    d1.nested_def["nested"].append(999)
    assert d3.items_db_def == []
    assert d3.meta_db_def == {}
    assert d3.nested_def == {"nested": [1, 2], "ok": True}

    # Model.save() insert, update, and update_fields
    s1 = PapJsonDoc(code="s1")
    assert isinstance(s1.items_db_def, DatabaseDefault)
    assert isinstance(s1.meta_db_def, DatabaseDefault)
    assert s1.items_both == []
    assert s1.meta_both == {}
    s1.save(using=alias)
    assert s1.items_db_def == []
    assert s1.meta_db_def == {}
    assert s1.items_val_def == []
    assert s1.meta_val_def == {}
    assert s1.meta_json_obj == {}
    assert s1.nested_def == {"nested": [1, 2], "ok": True}

    s1.items_db_def = ["saved"]
    s1.save(using=alias, update_fields=["items_db_def"])

    # bulk_create() all-omitted and mixed rows + freshness
    b1 = PapJsonDoc(code="b1")
    b2 = PapJsonDoc(code="b2", items_db_def=["explicit"], meta_db_def={"m": 2})
    b3 = PapJsonDoc(code="b3")
    PapJsonDoc.objects.using(alias).bulk_create([b1, b2, b3])
    assert b1.items_db_def == [] and b3.items_db_def == []
    assert b1.items_db_def is not b3.items_db_def
    assert b1.meta_db_def is not b3.meta_db_def
    assert b1.nested_def is not b3.nested_def

    # bulk_create(ignore_conflicts=True) preserves DatabaseDefault on instances
    ic = PapJsonDoc(code="b1")
    PapJsonDoc.objects.using(alias).bulk_create([ic], ignore_conflicts=True)
    ic_is_dd = isinstance(ic.items_db_def, DatabaseDefault)

    # bulk_create(update_conflicts=True)
    uc = PapJsonDoc(code="b2", items_db_def=["upserted"])
    PapJsonDoc.objects.using(alias).bulk_create(
        [uc],
        update_conflicts=True,
        unique_fields=["code"],
        update_fields=["items_db_def"],
    )

    # QuerySet.update() with DatabaseDefault
    PapJsonDoc.objects.using(alias).filter(code="c2").update(
        items_db_def=items_dd,
        meta_db_def=meta_dd,
    )

    # get_or_create and update_or_create
    g_obj, g_created = PapJsonDoc.objects.using(alias).get_or_create(code="g1")
    u_obj, u_created = PapJsonDoc.objects.using(alias).update_or_create(
        code="g1", defaults={"items_db_def": ["uoc"]}
    )

    # IntegrityError rollback must leave DatabaseDefault intact
    dup = PapJsonDoc(code="c1")
    err_seen = False
    try:
        dup.save(using=alias)
    except IntegrityError:
        err_seen = True
    dup_still_dd = isinstance(dup.items_db_def, DatabaseDefault)

    rows = [
        (
            r.code,
            r.items_db_def,
            r.meta_db_def,
            r.items_both,
            r.meta_both,
            r.items_val_def,
            r.meta_val_def,
            r.meta_json_obj,
            r.nested_def,
        )
        for r in PapJsonDoc.objects.using(alias).order_by("code")
    ]
    return {
        "rows": rows,
        "ic_is_dd": ic_is_dd,
        "g_created": g_created,
        "g_items": g_obj.items_db_def,
        "u_created": u_created,
        "u_items": u_obj.items_db_def,
        "err_seen": err_seen,
        "dup_still_dd": dup_still_dd,
    }


def _seed_prefetch_graph(alias: str) -> None:
    _clear_common_tables(alias)
    o1 = PapOrg.objects.using(alias).create(name="org_a")
    o2 = PapOrg.objects.using(alias).create(name="org_b")
    cat1 = PapCategory.objects.using(alias).create(name="cat_one")
    cat2 = PapCategory.objects.using(alias).create(name="cat_two")

    p1 = PapParent.objects.using(alias).create(org=o1, name="p1", notes="pn1")
    p2 = PapParent.objects.using(alias).create(org=o2, name="p2", notes="pn2")
    p3 = PapParent.objects.using(alias).create(org=None, name="p3", notes="pn3")

    PapProfile.objects.using(alias).create(parent=p1, bio="bio_p1", secret="s1")
    PapProfile.objects.using(alias).create(parent=p2, bio="bio_p2", secret="s2")

    t1 = PapTag.objects.using(alias).create(category=cat1, label="alpha", extra="e1")
    t2 = PapTag.objects.using(alias).create(category=cat2, label="beta", extra="e2")
    t3 = PapTag.objects.using(alias).create(category=cat1, label="gamma", extra="e3")

    PapTagNote.objects.using(alias).create(tag=t1, body="n1")
    PapTagNote.objects.using(alias).create(tag=t2, body="n2a")
    PapTagNote.objects.using(alias).create(tag=t2, body="n2b")

    ch1 = PapChild.objects.using(alias).create(
        parent=p1, category=cat1, name="Bravo", score=10, active=True, notes="cn1"
    )
    ch2 = PapChild.objects.using(alias).create(
        parent=p1, category=cat2, name="alpha", score=10, active=True, notes="cn2"
    )
    ch3 = PapChild.objects.using(alias).create(
        parent=p1, category=cat1, name="skip", score=20, active=True, notes="cn3"
    )
    ch4 = PapChild.objects.using(alias).create(
        parent=p2, category=cat2, name="Delta", score=3, active=False, notes="cn4"
    )
    ch5 = PapChild.objects.using(alias).create(
        parent=p2, category=None, name="Echo", score=15, active=True, notes="cn5"
    )

    ch1.tags.add(t1, t2)
    ch2.tags.add(t1)
    ch4.tags.add(t2, t3)
    ch5.tags.add(t3)


def _run_native_prefetch_matrix(alias: str):
    out = {}

    # 1. Reverse FK with .only(...) omitting parent_id FK
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias).only("id", "name"),
                to_attr="kids",
            )
        )
    )
    out["rev_fk_only"] = [
        (p.name, [(c.name, c.parent_id, sorted(c.get_deferred_fields())) for c in p.kids])
        for p in ps
    ]

    # 2. Reverse FK with .defer("parent_id", "notes") without to_attr
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias).defer("parent_id", "notes"),
            )
        )
    )
    out["rev_fk_defer"] = [
        (
            p.name,
            [(c.name, c.parent_id, sorted(c.get_deferred_fields())) for c in p.children.all()],
        )
        for p in ps
    ]

    # 3. Reverse FK with .select_related(...) + .only(...) omitting FK
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias)
                .select_related("category")
                .only("id", "name", "category__name"),
                to_attr="kids",
            )
        )
    )
    out["rev_fk_sr_only"] = [
        (
            p.name,
            [
                (
                    c.name,
                    c.category.name if c.category is not None else None,
                    sorted(c.get_deferred_fields()),
                )
                for c in p.kids
            ],
        )
        for p in ps
    ]

    # 4. Reverse FK with select_related + filter + exclude + expression order_by
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias)
                .select_related("category")
                .filter(active=True)
                .exclude(name="skip")
                .order_by("-score", Lower("name")),
                to_attr="kids",
            )
        )
    )
    out["rev_fk_expr_order"] = [
        (
            p.name,
            [(c.name, c.category.name if c.category is not None else None) for c in p.kids],
        )
        for p in ps
    ]

    # 5. Reverse FK with annotate (aggregate + scalar) + filter + order_by + only
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias)
                .only("id", "name", "score")
                .annotate(tag_cnt=Count("tags"), doubled=F("score") * 2)
                .filter(doubled__gte=10)
                .order_by("-tag_cnt", "id"),
                to_attr="kids",
            )
        )
    )
    out["rev_fk_annotate_only"] = [
        (
            p.name,
            [
                (c.name, c.tag_cnt, c.doubled, sorted(c.get_deferred_fields()))
                for c in p.kids
            ],
        )
        for p in ps
    ]

    # 6. Reverse FK with M2M filter + distinct()
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "children",
                queryset=PapChild.objects.using(alias)
                .filter(tags__label__in=["alpha", "beta"])
                .distinct()
                .order_by("id"),
                to_attr="kids",
            )
        )
    )
    out["rev_fk_distinct"] = [(p.name, [c.name for c in p.kids]) for p in ps]

    # 7. Reverse O2O with .only(...) omitting FK (with and without to_attr)
    ps = list(
        PapParent.objects.using(alias).prefetch_related(
            Prefetch(
                "profile",
                queryset=PapProfile.objects.using(alias).only("id", "bio"),
                to_attr="prof_only",
            )
        )
    )
    out["rev_o2o_only"] = [
        (
            p.name,
            (p.prof_only.bio, sorted(p.prof_only.get_deferred_fields()))
            if p.prof_only is not None
            else None,
        )
        for p in ps
    ]

    # 8. Forward FK with select_related + only + to_attr
    chs = list(
        PapChild.objects.using(alias).prefetch_related(
            Prefetch(
                "parent",
                queryset=PapParent.objects.using(alias)
                .select_related("org")
                .only("id", "name", "org__name"),
                to_attr="par_attr",
            )
        )
    )
    out["fwd_fk_sr_only"] = [
        (
            c.name,
            c.par_attr.name,
            c.par_attr.org.name if c.par_attr.org is not None else None,
            sorted(c.par_attr.get_deferred_fields()),
        )
        for c in chs
    ]

    # 9. M2M with select_related + only + disjoint annotate(Count("notes")) + order_by
    chs = list(
        PapChild.objects.using(alias).prefetch_related(
            Prefetch(
                "tags",
                queryset=PapTag.objects.using(alias)
                .select_related("category")
                .only("id", "label", "category__name")
                .annotate(note_cnt=Count("notes"))
                .order_by("-label"),
                to_attr="rich_tags",
            )
        )
    )
    out["m2m_rich"] = [
        (
            c.name,
            [
                (
                    t.label,
                    t.category.name if t.category is not None else None,
                    t.note_cnt,
                    sorted(t.get_deferred_fields()),
                )
                for t in c.rich_tags
            ],
        )
        for c in chs
    ]

    # 10. Standalone prefetch_related_objects: multi to_attr + chain through to_attr + duplicate lookup
    ps2 = list(PapParent.objects.using(alias).all())
    models.prefetch_related_objects(
        ps2,
        Prefetch(
            "children",
            queryset=PapChild.objects.using(alias)
            .filter(active=True)
            .only("id", "name")
            .order_by("name"),
            to_attr="active_kids",
        ),
        Prefetch(
            "children",
            queryset=PapChild.objects.using(alias).order_by("-score", "id"),
            to_attr="all_kids",
        ),
        "active_kids__tags",
        "profile",
        "profile",
    )
    out["pro_multi_chain"] = [
        (
            p.name,
            [(c.name, [t.label for t in c.tags.all()]) for c in p.active_kids],
            [c.name for c in p.all_kids],
            p.profile.bio if hasattr(p, "profile") else None,
        )
        for p in ps2
    ]

    # 11. Standalone django.db.models.query.prefetch_related_objects + empty & partial cache
    django_query_mod.prefetch_related_objects([], "children")
    django_query_mod.prefetch_related_objects((), "children")
    ps3 = list(PapParent.objects.using(alias).all())
    ps3[0].cached_kids = ["SENTINEL"]
    django_query_mod.prefetch_related_objects(
        ps3,
        Prefetch(
            "children",
            queryset=PapChild.objects.using(alias).order_by("id"),
            to_attr="cached_kids",
        ),
    )
    out["pro_partial_cache"] = [
        ps3[0].cached_kids,
        [c.name for c in ps3[1].cached_kids],
        [c.name for c in ps3[2].cached_kids],
    ]

    return out


# =====================================================================
# 1. SQLite: JSONField container db_default (patch & unified+direct_driver)
# =====================================================================


@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_sqlite_json_container_db_default_equivalence_and_zero_fallbacks(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    stock_res = _run_json_db_default_scenario(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    with stochelo.patch_django(), wire_cm:
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native_res = _run_json_db_default_scenario(target_alias)
        tel = stochelo.get_telemetry()
        wtel = stochelo.get_wire_telemetry()

    assert native_res == stock_res
    assert native_res["ic_is_dd"] is True
    assert native_res["err_seen"] is True
    assert native_res["dup_still_dd"] is True
    assert tel.native_executions >= 8
    assert tel.fallback_executions == 0
    if mode == "unified_wire":
        assert wtel.direct_wire_fallbacks == 0


def test_sqlite_json_custom_decoder_falls_back_cleanly(sqlite_aliases):
    stock_alias, _ = sqlite_aliases
    PapCustomJsonDoc.objects.using(stock_alias).all().delete()
    d_stock = PapCustomJsonDoc.objects.using(stock_alias).create(code="dec1")
    d_stock_reloaded = PapCustomJsonDoc.objects.using(stock_alias).get(pk=d_stock.pk)

    PapCustomJsonDoc.objects.using(stock_alias).all().delete()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        d_nat = PapCustomJsonDoc.objects.using(stock_alias).create(code="dec1")
        d_nat_reloaded = PapCustomJsonDoc.objects.using(stock_alias).get(pk=d_nat.pk)
        tel = stochelo.get_telemetry()

    assert d_nat.payload == d_stock.payload == {"_decoded": True}
    assert d_nat_reloaded.payload == d_stock_reloaded.payload == {"_decoded": True}
    assert tel.fallback_executions >= 1


# =====================================================================
# 2. SQLite: Custom Prefetch & patched prefetch_related_objects
# =====================================================================


@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_sqlite_custom_prefetch_and_prefetch_related_objects_zero_fallbacks(sqlite_aliases, mode):
    stock_alias, uni_alias = sqlite_aliases
    _seed_prefetch_graph(stock_alias)

    stock_res = _run_native_prefetch_matrix(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    with stochelo.patch_django(), wire_cm:
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native_res = _run_native_prefetch_matrix(target_alias)
        tel = stochelo.get_telemetry()
        wtel = stochelo.get_wire_telemetry()

    assert native_res == stock_res
    assert tel.native_executions >= 20
    assert tel.fallback_executions == 0
    if mode == "unified_wire":
        assert wtel.direct_wire_fallbacks == 0


def test_sqlite_prefetch_related_objects_patch_lifecycle_and_transparent_fallbacks():
    _ensure_sqlite_schema("default")
    alias = "default"
    _seed_prefetch_graph(alias)

    orig_models_fn = models.prefetch_related_objects
    orig_query_fn = django_query_mod.prefetch_related_objects

    # Seed GenericForeignKey link on default DB (ContentType GFK resolves on default)
    p1 = PapParent.objects.using(alias).order_by("id").first()
    p_ct = ContentType.objects.db_manager(alias).get_for_model(PapParent)
    PapGenericLink.objects.using(alias).create(
        label="g1", content_type=p_ct, object_id=p1.pk
    )

    # Stock baselines for fallback cases
    stock_gfk = list(PapGenericLink.objects.using(alias).all())
    models.prefetch_related_objects(stock_gfk, "content_object")

    stock_m2m_same_through = [
        (c.name, [t.label for t in c.ts])
        for c in PapChild.objects.using(alias).prefetch_related(
            Prefetch(
                "tags",
                queryset=PapTag.objects.using(alias)
                .filter(children__name="Bravo")
                .order_by("id"),
                to_attr="ts",
            )
        )
    ]
    stock_m2m_same_through_cnt = [
        (c.name, [(t.label, t.ch_cnt) for t in c.ts])
        for c in PapChild.objects.using(alias).prefetch_related(
            Prefetch(
                "tags",
                queryset=PapTag.objects.using(alias)
                .annotate(ch_cnt=Count("children"))
                .order_by("id"),
                to_attr="ts",
            )
        )
    ]

    with stochelo.patch_django():
        assert models.prefetch_related_objects is not orig_models_fn
        assert django_query_mod.prefetch_related_objects is not orig_query_fn

        # Conflicting lookups raise exact ValueError
        ps = list(PapParent.objects.using(alias).all())
        with pytest.raises(ValueError):
            models.prefetch_related_objects(
                ps,
                Prefetch("children", queryset=PapChild.objects.using(alias).all()),
                Prefetch("children", queryset=PapChild.objects.using(alias).filter(active=True)),
            )

        # Mixed unrelated model classes fall back cleanly and raise Django's exact ValueError
        stochelo.reset_telemetry()
        mixed = [
            PapParent.objects.using(alias).first(),
            PapCategory.objects.using(alias).first(),
        ]
        with pytest.raises(ValueError, match="Cannot query"):
            models.prefetch_related_objects(mixed, "children")
        assert stochelo.get_telemetry().fallback_executions >= 1

        # GenericForeignKey runs natively with exact Django parity
        stochelo.reset_telemetry()
        nat_gfk = list(PapGenericLink.objects.using(alias).all())
        models.prefetch_related_objects(nat_gfk, "content_object")
        assert [g.content_object.name for g in nat_gfk] == [
            g.content_object.name for g in stock_gfk
        ]
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_telemetry().native_executions >= 2

        # Custom ModelIterable queryset falls back cleanly
        stochelo.reset_telemetry()
        chs = list(
            PapChild.objects.using(alias).prefetch_related(
                Prefetch(
                    "parent",
                    queryset=PapParent.custom_iter.using(alias).all(),
                )
            )
        )
        assert all(getattr(c.parent, "_from_custom_iter", False) for c in chs)
        assert stochelo.get_telemetry().fallback_executions >= 1

        # M2M custom queryset joining the same through table falls back cleanly with exact parity
        stochelo.reset_telemetry()
        nat_m2m_same_through = [
            (c.name, [t.label for t in c.ts])
            for c in PapChild.objects.using(alias).prefetch_related(
                Prefetch(
                    "tags",
                    queryset=PapTag.objects.using(alias)
                    .filter(children__name="Bravo")
                    .order_by("id"),
                    to_attr="ts",
                )
            )
        ]
        assert nat_m2m_same_through == stock_m2m_same_through
        assert stochelo.get_telemetry().fallback_executions >= 1

        stochelo.reset_telemetry()
        nat_m2m_same_through_cnt = [
            (c.name, [(t.label, t.ch_cnt) for t in c.ts])
            for c in PapChild.objects.using(alias).prefetch_related(
                Prefetch(
                    "tags",
                    queryset=PapTag.objects.using(alias)
                    .annotate(ch_cnt=Count("children"))
                    .order_by("id"),
                    to_attr="ts",
                )
            )
        ]
        assert nat_m2m_same_through_cnt == stock_m2m_same_through_cnt
        assert stochelo.get_telemetry().fallback_executions >= 1

    # Restored cleanly after uninstall
    assert models.prefetch_related_objects is orig_models_fn
    assert django_query_mod.prefetch_related_objects is orig_query_fn


# =====================================================================
# 3. Live PostgreSQL 18: ArrayField direct-wire + native writes
# =====================================================================


def _run_pg_array_full_matrix(alias: str, u1: uuid.UUID, u2: uuid.UUID):
    conn = connections[alias]
    with conn.cursor() as cur:
        cur.execute(
            'TRUNCATE TABLE "stochelo_pap_run", "stochelo_pap_run_group" RESTART IDENTITY CASCADE'
        )

    group = PapRunGroup.objects.using(alias).create(name="arr_group")

    # create() covering all scalar 1D array types, None, [], nullable elements, special chars, choices, defaults
    r1 = PapRun.objects.using(alias).create(
        group=group,
        code="r1",
        tags=["plain", None, 'quote"here', "back\\slash", "NULL", "null", "", "a,b", "{brace}", " spaced "],
        choice_tags=[PapTagChoice.ALPHA, None, PapTagChoice.GAMMA],
        texts=["line1\nline2", "", None],
        i2=[-32768, 0, 32767, None],
        i4=[-2147483648, 42, 2147483647, None],
        i8=[-(10**13), 0, 10**13, None],
        pos_i4=[0, 1, 999, None],
        pos_i8=[0, 10**12, None],
        bools=[True, False, None, True],
        floats=[-2.25, 0.0, 1.5, None],
        uids=[u1, None, u2],
    )
    r2 = PapRun.objects.using(alias).create(
        group=group,
        code="r2",
        tags=[],
        choice_tags=None,
        texts=[],
        i2=[],
        i4=None,
        i8=[],
        pos_i4=[],
        pos_i8=None,
        bools=[],
        floats=[],
        uids=[],
    )

    # Fresh default=list and db_default container isolation
    assert r1.def_list == [] and r2.def_list == []
    assert r1.def_list is not r2.def_list
    assert r1.db_def_empty == [] and r2.db_def_empty == []
    assert r1.db_def_empty is not r2.db_def_empty
    assert r1.db_def_vals == ["x", "y"] and r2.db_def_vals == ["x", "y"]
    assert r1.db_def_vals is not r2.db_def_vals
    assert r1.db_def_ints == [3, 5] and r2.db_def_ints == [3, 5]
    assert r1.db_def_ints is not r2.db_def_ints

    # Model.save() insert (with string UUIDs) + full update + update_fields
    r3 = PapRun(
        group=group,
        code="r3",
        tags=["saved1"],
        i4=[10, 20],
        uids=[str(u1), None],
    )
    r3.save(using=alias)
    r3.tags = ["saved1", "saved2", None]
    r3.save(using=alias, update_fields=["tags"])
    r3.i4 = [30, 40]
    r3.save(using=alias)

    # bulk_create() multi-row with empty, None, and populated arrays (no UNNEST flattening)
    b1 = PapRun(group=group, code="b1", tags=["bulk", None], i4=[1, 2], uids=[u1])
    b2 = PapRun(group=group, code="b2", tags=[], i4=None, uids=[])
    b3 = PapRun(group=group, code="b3", tags=None, i4=[100000, -5], bools=[False, True])
    PapRun.objects.using(alias).bulk_create([b1, b2, b3])

    # QuerySet.update() with array literals, empty list, None
    PapRun.objects.using(alias).filter(code="r2").update(
        tags=["updated", None],
        i4=[7, 8, 9],
        bools=[True],
        uids=[u2],
        db_def_vals=["z"],
    )

    # bulk_update() covering special-char strings, empty lists, None, mixed int2/int4 ranges, and UUIDs
    r1.tags = ["bu1", None, 'q"r', "NULL", "", "a,b"]
    r2.tags = []
    b3.tags = None
    b1.i4 = [1, 2]
    b2.i4 = [100000, None]
    b3.i4 = []
    b1.uids = [u2, None]
    b2.uids = []
    PapRun.objects.using(alias).bulk_update([r1, r2, b3], ["tags"])
    PapRun.objects.using(alias).bulk_update([b1, b2, b3], ["i4"])
    PapRun.objects.using(alias).bulk_update([b1, b2], ["uids"])

    # get_or_create() and update_or_create()
    g_obj, g_created = PapRun.objects.using(alias).get_or_create(
        code="g1",
        defaults={"group": group, "tags": ["goc", None], "i4": [55]},
    )
    u_obj, u_created = PapRun.objects.using(alias).update_or_create(
        code="g1",
        defaults={"tags": ["uoc", "v2"], "i4": [66, 77], "uids": [u1]},
    )

    # Reads: full model, select_related, values(), values_list(), flat values_list()
    rows = list(PapRun.objects.using(alias).select_related("group").order_by("code"))
    vals = list(PapRun.objects.using(alias).order_by("code").values("code", "tags", "i4", "uids"))
    vlist = list(
        PapRun.objects.using(alias)
        .order_by("code")
        .values_list("code", "i2", "bools", "floats")
    )
    flat_tags = list(
        PapRun.objects.using(alias).order_by("code").values_list("tags", flat=True)
    )

    # Exact Python element type checks on r1
    r1_loaded = next(r for r in rows if r.code == "r1")
    assert all(el is None or type(el) is str for el in r1_loaded.tags)
    assert all(el is None or type(el) is int for el in r1_loaded.i2)
    assert all(el is None or type(el) is int for el in r1_loaded.i4)
    assert all(el is None or type(el) is int for el in r1_loaded.i8)
    assert all(el is None or type(el) is bool for el in r1_loaded.bools)
    assert all(el is None or type(el) is float for el in r1_loaded.floats)
    assert all(el is None or type(el) is uuid.UUID for el in r1_loaded.uids)

    return {
        "rows": [
            (
                r.code,
                r.group.name if r.group else None,
                r.tags,
                r.choice_tags,
                r.texts,
                r.i2,
                r.i4,
                r.i8,
                r.pos_i4,
                r.pos_i8,
                r.bools,
                r.floats,
                r.uids,
                r.def_list,
                r.db_def_empty,
                r.db_def_vals,
                r.db_def_ints,
            )
            for r in rows
        ],
        "vals": vals,
        "vlist": vlist,
        "flat_tags": flat_tags,
        "g_created": g_created,
        "u_created": u_created,
        "u_tags": u_obj.tags,
    }


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "direct_driver", "unified_wire"])
def test_pg18_arrayfield_full_read_write_matrix_zero_fallbacks(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    u1 = uuid.UUID("11111111-2222-3333-4444-555555555555")
    u2 = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

    stock_res = _run_pg_array_full_matrix(stock_alias, u1, u2)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    use_wire = mode in ("direct_driver", "unified_wire")
    wire_cm = stochelo.direct_driver() if use_wire else nullcontext()
    with stochelo.patch_django(), wire_cm:
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native_res = _run_pg_array_full_matrix(target_alias, u1, u2)
        tel = stochelo.get_telemetry()
        wtel = stochelo.get_wire_telemetry()

    assert native_res == stock_res
    assert tel.native_executions >= 15
    assert tel.fallback_executions == 0
    if use_wire:
        assert wtel.direct_wire_executions >= 4
        assert wtel.direct_wire_fallbacks == 0


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["direct_driver", "unified_wire"])
def test_pg18_bpchar_and_float4_array_direct_wire_and_dbapi_parity(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases
    conn = connections[stock_alias]
    with conn.cursor() as cur:
        cur.execute('TRUNCATE TABLE "stochelo_pap_raw_array" RESTART IDENTITY')
        cur.execute(
            """
            INSERT INTO "stochelo_pap_raw_array" ("code", "bp", "f4") VALUES
                ('a', ARRAY['ab', NULL, 'wxyz']::char(4)[], ARRAY[1.5, NULL, -2.25]::float4[]),
                ('b', '{}'::char(4)[], '{}'::float4[]),
                ('c', NULL, NULL)
            """
        )

    stock_rows = [
        (r.code, r.bp, r.f4) for r in PapRawArray.objects.using(stock_alias).order_by("code")
    ]
    with conn.cursor() as cur:
        cur.execute('SELECT "code", "bp", "f4" FROM "stochelo_pap_raw_array" ORDER BY "code"')
        stock_dbapi = cur.fetchall()

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        nat_rows = [
            (r.code, r.bp, r.f4)
            for r in PapRawArray.objects.using(target_alias).order_by("code")
        ]
        # Direct-wire write + read round-trip on bpchar[] and float4[]
        created = PapRawArray.objects.using(target_alias).create(
            code="d", bp=["zz", None], f4=[0.5, None, 3.25]
        )
        PapRawArray.objects.using(target_alias).filter(pk=created.pk).update(
            bp=["q"], f4=[-0.25]
        )
        reloaded = PapRawArray.objects.using(target_alias).get(pk=created.pk)
        tel = stochelo.get_telemetry()
        wtel = stochelo.get_wire_telemetry()

        with connections[target_alias].cursor() as cur:
            cur.execute(
                'SELECT "code", "bp", "f4" FROM "stochelo_pap_raw_array" WHERE "code" <> %s ORDER BY "code"',
                ["d"],
            )
            nat_dbapi = cur.fetchall()

    assert nat_rows == stock_rows
    assert nat_dbapi == stock_dbapi
    assert reloaded.bp == ["q   "]
    assert reloaded.f4 == [-0.25]
    assert tel.fallback_executions == 0
    assert wtel.direct_wire_executions >= 2
    assert wtel.direct_wire_fallbacks == 0


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL 18 is not reachable")
@pytest.mark.parametrize("mode", ["patch", "unified_wire"])
def test_pg18_json_container_db_default_and_custom_prefetch_zero_fallbacks(pg_aliases, mode):
    stock_alias, uni_alias = pg_aliases

    stock_json = _run_json_db_default_scenario(stock_alias)
    _seed_prefetch_graph(stock_alias)
    stock_pref = _run_native_prefetch_matrix(stock_alias)

    target_alias = uni_alias if mode == "unified_wire" else stock_alias
    wire_cm = stochelo.direct_driver() if mode == "unified_wire" else nullcontext()
    with stochelo.patch_django(), wire_cm:
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        nat_json = _run_json_db_default_scenario(target_alias)
        _seed_prefetch_graph(target_alias)
        nat_pref = _run_native_prefetch_matrix(target_alias)
        tel = stochelo.get_telemetry()
        wtel = stochelo.get_wire_telemetry()

    assert nat_json == stock_json
    assert nat_pref == stock_pref
    assert tel.native_executions >= 28
    assert tel.fallback_executions == 0
    if mode == "unified_wire":
        assert wtel.direct_wire_executions >= 10
        assert wtel.direct_wire_fallbacks == 0


def test_has_custom_placeholder_handles_mock_array_field(monkeypatch):
    from stochelo import schema as stochelo_schema

    class _MockArrayField(models.JSONField):
        pass

    class _CustomPlaceholderField(models.TextField):
        def get_placeholder(self, value, compiler, connection):
            return "LOWER(%s)"

    monkeypatch.setattr(stochelo_schema, "_PgArrayField", _MockArrayField)
    assert stochelo_schema._has_custom_placeholder(models.BinaryField()) is False
    assert stochelo_schema._has_custom_placeholder(_CustomPlaceholderField()) is True
    assert stochelo_schema._has_custom_placeholder(_MockArrayField()) is False
