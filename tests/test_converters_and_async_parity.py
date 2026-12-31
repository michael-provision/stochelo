import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
import datetime
from decimal import Decimal
import gc
import json
import os
import tempfile
import time
from typing import Any
import weakref

from asgiref.sync import async_to_sync
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-converters-async-parity",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import OperationalError, connections, models, transaction
from django.db.models import Count, F, Prefetch
from django.db.models.functions import Lower
from django.db.transaction import TransactionManagementError
from django.test.utils import isolate_apps
import pytest

import stochelo


@dataclass(frozen=True)
class W23TaggedValue:
    raw: str | None
    vendor: str
    expr_field_name: str


@dataclass(frozen=True)
class W23JsonEnvelope:
    payload: Any
    is_empty: bool


class W23SecretField(models.TextField):
    """Stores text reversed with a prefix; decodes via from_db_value (including None)."""

    def get_prep_value(self, value):
        if value is None:
            return None
        s = str(value)
        if s.startswith("ENC:"):
            return s
        return "ENC:" + s[::-1]

    def from_db_value(self, value, expression, connection):
        if value is None:
            return "<missing>"
        if isinstance(value, str) and value.startswith("ENC:"):
            return value[4:][::-1]
        return value


class W23TaggedCharField(models.CharField):
    """Returns a custom non-primitive wrapper object carrying connection.vendor and expression info."""

    def get_prep_value(self, value):
        if value is None:
            return None
        if isinstance(value, W23TaggedValue):
            return value.raw
        return str(value)

    def from_db_value(self, value, expression, connection):
        field_name = getattr(getattr(expression, "output_field", None), "name", "")
        return W23TaggedValue(raw=value, vendor=connection.vendor, expr_field_name=field_name)


class W23EnvelopeJsonField(models.JSONField):
    """Custom JSONField subclass wrapping decoded JSON into W23JsonEnvelope."""

    def get_prep_value(self, value):
        if isinstance(value, W23JsonEnvelope):
            if value.is_empty:
                return None
            return super().get_prep_value(value.payload)
        return super().get_prep_value(value)

    def from_db_value(self, value, expression, connection):
        decoded = super().from_db_value(value, expression, connection)
        if decoded is None:
            return W23JsonEnvelope(payload={}, is_empty=True)
        return W23JsonEnvelope(payload=decoded, is_empty=False)


class W23YesNoBoolField(models.BooleanField):
    """BooleanField subclass stored as varchar(1) 'Y'/'N'."""

    def db_type(self, connection):
        return "varchar(1)"

    def get_prep_value(self, value):
        if value is None:
            return None
        return "Y" if value else "N"

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return value == "Y"


class W23ScaledMoneyField(models.DecimalField):
    """DecimalField subclass formatting via from_db_value."""

    def from_db_value(self, value, expression, connection):
        if value is None:
            return Decimal("0.00")
        return value + Decimal("0.00")


class W23ChecksumBytesField(models.BinaryField):
    """BinaryField subclass decoding raw bytes into a (len, bytes) tuple."""

    def get_prep_value(self, value):
        if isinstance(value, tuple) and len(value) == 2:
            value = value[1]
        return super().get_prep_value(value)

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        raw = bytes(value)
        return (len(raw), raw)


class W23ChainedConverterField(models.IntegerField):
    """Custom field overriding get_db_converters directly with a 2-step converter chain."""

    def get_db_converters(self, connection):
        def _step1(val, expr, conn):
            return 0 if val is None else val * 10

        def _step2(val, expr, conn):
            return val + 3

        return [_step1, _step2]


class W23PrefixedPkField(models.CharField):
    """Reversible custom PK field to test ForeignKey col_expr.get_db_converters propagation."""

    def get_prep_value(self, value):
        if value is None:
            return None
        s = str(value)
        return s[3:] if s.startswith("PK:") else s

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        return f"PK:{value}"


class W23Org(models.Model):
    code = W23PrefixedPkField(max_length=48, primary_key=True)
    name = models.CharField(max_length=64)
    meta = W23EnvelopeJsonField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_org"
        ordering = ["code"]


class W23Folder(models.Model):
    org = models.ForeignKey(W23Org, on_delete=models.CASCADE, null=True, related_name="folders")
    name = models.CharField(max_length=64)
    secret = W23SecretField(null=True)
    meta = W23EnvelopeJsonField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_folder"
        ordering = ["id"]


class W23Badge(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    secret = W23SecretField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_badge"
        ordering = ["id"]


class W23Document(models.Model):
    folder = models.ForeignKey(
        W23Folder, on_delete=models.SET_NULL, null=True, related_name="documents"
    )
    org = models.ForeignKey(W23Org, on_delete=models.SET_NULL, null=True, related_name="documents")
    slug = models.CharField(max_length=64, unique=True)
    group = models.CharField(max_length=32)
    region = models.CharField(max_length=32, default="US")
    rank = models.IntegerField(default=0)
    secret = W23SecretField(null=True)
    tagged = W23TaggedCharField(max_length=64, null=True)
    envelope = W23EnvelopeJsonField(null=True)
    flag = W23YesNoBoolField(null=True)
    amount = W23ScaledMoneyField(max_digits=10, decimal_places=2, null=True)
    blob = W23ChecksumBytesField(null=True)
    chained = W23ChainedConverterField(null=True)
    badges = models.ManyToManyField(W23Badge, related_name="documents")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_document"
        ordering = ["id"]


class W23CustomInitDoc(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    secret = W23SecretField(null=True)
    envelope = W23EnvelopeJsonField(null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.init_seen_secret = self.secret

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_custom_init_doc"
        ordering = ["id"]


class W23LockItem(models.Model):
    code = models.CharField(max_length=48, unique=True)
    group = models.CharField(max_length=32)
    region = models.CharField(max_length=32, default="NA")
    rank = models.IntegerField(default=0)
    note = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_lock_item"
        ordering = ["id"]


class W23Profile(models.Model):
    folder = models.OneToOneField(W23Folder, on_delete=models.CASCADE, related_name="profile")
    handle = models.CharField(max_length=64, unique=True)
    secret = W23SecretField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_profile"
        ordering = ["id"]


class W23Choice(models.Model):
    code = W23YesNoBoolField(primary_key=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_choice"


class W23ChoiceLink(models.Model):
    choice = models.ForeignKey(W23Choice, null=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_choice_link"


_ALL_MODELS = (
    W23Org,
    W23Folder,
    W23Badge,
    W23Document,
    W23CustomInitDoc,
    W23LockItem,
    W23Profile,
    W23Choice,
    W23ChoiceLink,
)

_ALL_TABLES = (
    "stochelo_w23_choice_link",
    "stochelo_w23_choice",
    "stochelo_w23_document_badges",
    "stochelo_w23_profile",
    "stochelo_w23_document",
    "stochelo_w23_custom_init_doc",
    "stochelo_w23_lock_item",
    "stochelo_w23_badge",
    "stochelo_w23_folder",
    "stochelo_w23_org",
)


def _register_alias(alias: str, cfg: dict) -> None:
    connections.databases[alias] = cfg
    if hasattr(connections, "_settings"):
        connections._settings[alias] = cfg


def _unregister_alias(alias: str) -> None:
    try:
        connections[alias].close()
    except Exception:
        pass
    try:
        del connections._connections._storage.__dict__[alias]
    except Exception:
        pass
    connections.databases.pop(alias, None)
    if hasattr(connections, "_settings"):
        connections._settings.pop(alias, None)


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
    }


def _sqlite_cfg(engine: str, path: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": path,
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
    }


def _recreate_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in _ALL_TABLES:
            if conn.vendor == "postgresql":
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
            else:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}"')
    with conn.schema_editor() as ed:
        for model in _ALL_MODELS:
            ed.create_model(model)


def _drop_tables(alias: str) -> None:
    try:
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in _ALL_TABLES:
                if conn.vendor == "postgresql":
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
                else:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}"')
    except Exception:
        pass


def _seed_dataset(alias: str) -> dict:
    for value in (True, False):
        W23Choice.objects.using(alias).create(code=value)
        W23ChoiceLink.objects.using(alias).create(choice_id=value)
    W23ChoiceLink.objects.using(alias).create(choice_id=None)

    org1 = W23Org.objects.using(alias).create(code="ORG1", name="Org One", meta={"tier": 1})
    org2 = W23Org.objects.using(alias).create(code="ORG2", name="Org Two", meta=None)

    f1 = W23Folder.objects.using(alias).create(
        org=org1, name="AlphaFolder", secret="folder-alpha", meta={"kind": "primary"}
    )
    f2 = W23Folder.objects.using(alias).create(
        org=org2, name="BetaFolder", secret=None, meta=None
    )
    f3 = W23Folder.objects.using(alias).create(
        org=None, name="OrphanFolder", secret="orphan-sec", meta={"orphan": True}
    )

    W23Profile.objects.using(alias).create(folder=f1, handle="h-alpha", secret="prof-a")
    W23Profile.objects.using(alias).create(folder=f2, handle="h-beta", secret=None)

    b1 = W23Badge.objects.using(alias).create(slug="gold", secret="badge-gold")
    b2 = W23Badge.objects.using(alias).create(slug="silver", secret=None)

    d1 = W23Document.objects.using(alias).create(
        folder=f1,
        org=org1,
        slug="doc-1",
        group="alpha",
        region="US",
        rank=10,
        secret="top-secret",
        tagged="tag-one",
        envelope={"k": [1, 2], "ok": True},
        flag=True,
        amount=Decimal("19.95"),
        blob=b"\x01\x02\x03\x04",
        chained=7,
    )
    d2 = W23Document.objects.using(alias).create(
        folder=f2,
        org=org2,
        slug="doc-2",
        group="alpha",
        region="EU",
        rank=25,
        secret=None,
        tagged=None,
        envelope=None,
        flag=False,
        amount=None,
        blob=None,
        chained=None,
    )
    d3 = W23Document.objects.using(alias).create(
        folder=None,
        org=None,
        slug="doc-3",
        group="beta",
        region="US",
        rank=5,
        secret="beta-sec",
        tagged="tag-three",
        envelope={"nested": {"a": "b"}},
        flag=None,
        amount=Decimal("42.50"),
        blob=b"hello",
        chained=0,
    )
    d4 = W23Document.objects.using(alias).create(
        folder=f3,
        org=org1,
        slug="doc-4",
        group="Beta",
        region="US",
        rank=30,
        secret="beta-upper",
        tagged="tag-four",
        envelope=[1, "two", None],
        flag=True,
        amount=Decimal("100.00"),
        blob=b"\xff\x00",
        chained=4,
    )
    d1.badges.add(b1, b2)
    d2.badges.add(b2)
    d4.badges.add(b1)

    W23CustomInitDoc.objects.using(alias).create(
        slug="ci-1", secret="init-secret", envelope={"ci": 1}
    )
    W23CustomInitDoc.objects.using(alias).create(slug="ci-2", secret=None, envelope=None)

    W23LockItem.objects.using(alias).bulk_create(
        [
            W23LockItem(code="L1", group="g1", region="US", rank=10, note="n1"),
            W23LockItem(code="L2", group="g1", region="US", rank=30, note="n2"),
            W23LockItem(code="L3", group="g1", region="EU", rank=20, note="n3"),
            W23LockItem(code="L4", group="g2", region="EU", rank=15, note="n4"),
            W23LockItem(code="L5", group="G2", region="AP", rank=50, note="n5"),
        ]
    )
    return {"orgs": [org1, org2], "folders": [f1, f2, f3], "docs": [d1, d2, d3, d4]}


def _doc_snapshot(d: W23Document) -> tuple:
    return (
        d.id,
        d.slug,
        d.group,
        d.rank,
        d.org_id,
        d.secret,
        d.tagged,
        d.envelope,
        d.flag,
        d.amount,
        d.blob,
        d.chained,
    )


def _doc_sr_snapshot(d: W23Document) -> tuple:
    f = d.folder
    f_snap = None
    if f is not None:
        o = f.org
        o_snap = None if o is None else (o.code, o.name, o.meta)
        f_snap = (f.id, f.name, f.secret, f.meta, f.org_id, o_snap)
    return (_doc_snapshot(d), f_snap)


@pytest.fixture(scope="module")
def sqlite_setup():
    tf = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tf.close()
    std_alias = "w23_sq_std"
    uni_alias = "w23_sq_uni"
    _register_alias(std_alias, _sqlite_cfg("django.db.backends.sqlite3", tf.name))
    _register_alias(uni_alias, _sqlite_cfg("stochelo.backends.sqlite3", tf.name))
    _recreate_tables(std_alias)
    seeded = _seed_dataset(std_alias)
    yield uni_alias, std_alias, seeded
    stochelo.close_direct_connections()
    _unregister_alias(uni_alias)
    _unregister_alias(std_alias)
    try:
        os.unlink(tf.name)
    except OSError:
        pass


@pytest.fixture(scope="module")
def pg_setup():
    std_alias = "w23_pg_std"
    uni_alias = "w23_pg_uni"
    aux_alias = "w23_pg_aux"
    _register_alias(std_alias, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(uni_alias, _pg_cfg("stochelo.backends.postgresql"))
    _register_alias(aux_alias, _pg_cfg("django.db.backends.postgresql"))
    try:
        with connections[std_alias].cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as exc:
        _unregister_alias(uni_alias)
        _unregister_alias(std_alias)
        _unregister_alias(aux_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    _recreate_tables(std_alias)
    seeded = _seed_dataset(std_alias)
    yield uni_alias, std_alias, aux_alias, seeded
    stochelo.close_direct_connections()
    _drop_tables(std_alias)
    _unregister_alias(uni_alias)
    _unregister_alias(std_alias)
    _unregister_alias(aux_alias)


# =====================================================================
# 1. Sync Direct-Wire Custom Field Converters (SQLite + PostgreSQL 18)
# =====================================================================


def _run_sync_converter_matrix(alias: str) -> dict:
    docs = list(W23Document.objects.using(alias).order_by("id"))
    sr_docs = list(
        W23Document.objects.using(alias).select_related("folder", "folder__org").order_by("id")
    )
    vals = list(
        W23Document.objects.using(alias)
        .order_by("id")
        .values("slug", "org_id", "secret", "tagged", "envelope", "flag", "amount", "blob", "chained")
    )
    vlist = list(
        W23Document.objects.using(alias)
        .order_by("id")
        .values_list("slug", "secret", "envelope", "flag", "blob", "chained")
    )
    vflat_secret = list(
        W23Document.objects.using(alias).order_by("id").values_list("secret", flat=True)
    )
    vflat_env = list(
        W23Document.objects.using(alias).order_by("id").values_list("envelope", flat=True)
    )
    vflat_flag = list(
        W23Document.objects.using(alias).order_by("id").values_list("flag", flat=True)
    )
    vflat_chained = list(
        W23Document.objects.using(alias).order_by("id").values_list("chained", flat=True)
    )
    by_pk = W23Document.objects.using(alias).get(pk=docs[0].pk)
    by_slug = W23Document.objects.using(alias).get(slug="doc-2")
    first_doc = W23Document.objects.using(alias).order_by("id").first()
    last_doc = W23Document.objects.using(alias).order_by("id").last()
    first_sr = (
        W23Document.objects.using(alias)
        .select_related("folder", "folder__org")
        .order_by("id")
        .first()
    )
    bulk_pk = W23Document.objects.using(alias).in_bulk([docs[0].pk, docs[1].pk])
    bulk_slug = W23Document.objects.using(alias).in_bulk(["doc-1", "doc-3"], field_name="slug")
    only_docs = list(
        W23Document.objects.using(alias).only("slug", "secret", "envelope", "flag").order_by("id")
    )
    ann_docs = list(
        W23Document.objects.using(alias)
        .annotate(dup_secret=F("secret"), dup_env=F("envelope"))
        .order_by("id")
    )
    pf_docs = list(
        W23Document.objects.using(alias).prefetch_related("badges", "folder").order_by("id")
    )
    ci_docs = list(W23CustomInitDoc.objects.using(alias).order_by("id"))

    ref_doc = W23Document.objects.using(alias).get(pk=docs[0].pk)
    ref_doc.secret = "stale"
    ref_doc.refresh_from_db(using=alias)

    return {
        "docs": [_doc_snapshot(d) for d in docs],
        "sr_docs": [_doc_sr_snapshot(d) for d in sr_docs],
        "vals": vals,
        "vlist": vlist,
        "vflat_secret": vflat_secret,
        "vflat_env": vflat_env,
        "vflat_flag": vflat_flag,
        "vflat_chained": vflat_chained,
        "by_pk": _doc_snapshot(by_pk),
        "by_slug": _doc_snapshot(by_slug),
        "first": _doc_snapshot(first_doc),
        "last": _doc_snapshot(last_doc),
        "first_sr": _doc_sr_snapshot(first_sr),
        "bulk_pk": {k: _doc_snapshot(v) for k, v in bulk_pk.items()},
        "bulk_slug": {k: _doc_snapshot(v) for k, v in bulk_slug.items()},
        "only": [
            (d.slug, d.secret, d.envelope, d.flag, sorted(d.get_deferred_fields()))
            for d in only_docs
        ],
        "ann": [(d.slug, d.dup_secret, d.dup_env) for d in ann_docs],
        "pf": [
            (
                d.slug,
                d.folder.secret if d.folder else None,
                [(b.slug, b.secret) for b in d.badges.all()],
            )
            for d in pf_docs
        ],
        "ci": [(c.slug, c.secret, c.init_seen_secret, c.envelope) for c in ci_docs],
        "refreshed": _doc_snapshot(ref_doc),
    }


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("method", ["get_db_converters", "from_db_value"])
@isolate_apps("django.contrib.contenttypes")
def test_field_converters_follow_the_current_connection(request, fixture, direct, method, monkeypatch):
    unified, stock, *_ = request.getfixturevalue(fixture)
    alias = unified if direct else stock

    class ScaledInteger(models.IntegerField):
        def get_db_converters(self, connection):
            factor = connection.scale_factor
            if factor == 1:
                return []
            return [lambda value, expression, conn: value * factor]

    class DecodedInteger(models.IntegerField):
        def from_db_value(self, value, expression, connection):
            return value

    field_class = ScaledInteger if method == "get_db_converters" else DecodedInteger

    class Reading(models.Model):
        amount = field_class(db_default=7)

        class Meta:
            app_label = "contenttypes"

    class Report(models.Model):
        reading = models.ForeignKey(Reading, on_delete=models.CASCADE)

        class Meta:
            app_label = "contenttypes"

    def values(db):
        results = []
        for factor in (1, 10, 2):
            monkeypatch.setattr(connections[db], "scale_factor", factor, raising=False)
            if method == "from_db_value":
                def scaled(self, value, expression, connection, scale=factor):
                    return value * scale

                monkeypatch.setattr(DecodedInteger, "from_db_value", scaled)
            readings = Reading.objects.using(db)
            reports = Report.objects.using(db)
            saved = readings.create()
            report = reports.create(reading=saved)
            results.append(
                (
                    saved.amount,
                    readings.get(pk=saved.pk).amount,
                    readings.values_list("amount", flat=True).get(pk=saved.pk),
                    reports.select_related("reading").get(pk=report.pk).reading.amount,
                    reports.values("reading__amount").get(pk=report.pk)["reading__amount"],
                )
            )
        return results

    with connections[stock].schema_editor() as editor:
        editor.create_model(Reading)
        editor.create_model(Report)
    try:
        expected = values(stock)
        assert expected == [(7,) * 5, (70,) * 5, (14,) * 5]
        with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
            assert values(alias) == expected
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Report)
            editor.delete_model(Reading)


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("scope", ["instance", "class"])
def test_reads_follow_replaced_backend_converter_on_warm_connection(sqlite_setup, direct, scope, monkeypatch):
    from django.db.backends.sqlite3.operations import DatabaseOperations

    unified, stock, *_ = sqlite_setup
    alias = unified if direct else stock
    ops = connections[alias].ops
    original = ops.get_db_converters
    rank = W23LockItem._meta.get_field("rank")

    def converters(expression):
        result = original(expression)
        if getattr(expression, "target", None) is rank:
            return [*result, lambda value, expr, conn: value * 10]
        return result

    def read():
        rows = W23LockItem.objects.using(alias).filter(code="L1")
        return (
            rows.get().rank,
            rows.values_list("rank", flat=True).get(),
            rows.values("rank").get()["rank"],
        )

    with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
        assert read() == (10, 10, 10)
        with monkeypatch.context() as patch:
            if scope == "instance":
                patch.setattr(ops, "get_db_converters", converters)
            else:
                patch.setattr(DatabaseOperations, "get_db_converters", lambda self, expr: converters(expr))
            assert read() == (100, 100, 100)
        assert read() == (10, 10, 10)


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("scope", ["class", "instance", "subclass", "generated"])
@isolate_apps("django.contrib.contenttypes")
def test_json_decoder_changes_after_a_cached_read(request, fixture, direct, scope, monkeypatch):
    unified, stock, *_ = request.getfixturevalue(fixture)
    alias = unified if direct else stock

    class CustomJSONField(models.JSONField):
        def from_db_value(self, value, expression, connection):
            return super().from_db_value(value, expression, connection)

    field_class = CustomJSONField if scope == "subclass" else models.JSONField

    class Payload(models.Model):
        if scope == "generated":
            source = models.JSONField(db_default={"name": "test"})
            data = models.GeneratedField(
                expression=models.F("source"), output_field=models.JSONField(), db_persist=True
            )
        else:
            data = field_class(db_default={"name": "test"})

        class Meta:
            app_label = "contenttypes"

    class Link(models.Model):
        payload = models.ForeignKey(Payload, on_delete=models.CASCADE)

        class Meta:
            app_label = "contenttypes"

    original = field_class.from_db_value

    def decode(self, value, expression, connection):
        return {"custom": original(self, value, expression, connection)}

    def read(db):
        records = Payload.objects.using(db)
        saved = records.create()
        bulk = records.bulk_create([Payload()])[0]
        rows = records.filter(pk=payload.pk)
        links = Link.objects.using(db)
        return (
            rows.get().data,
            rows.values_list("data", flat=True).get(),
            rows.values("data").get()["data"],
            rows.values_list("data__name", flat=True).get(),
            links.select_related("payload").get().payload.data,
            links.values_list("payload__data", flat=True).get(),
            saved.data,
            bulk.data,
        )

    def exercise(db):
        before = read(db)
        with monkeypatch.context() as changes:
            if scope in ("instance", "generated"):
                field = Payload._meta.get_field("data")
                if scope == "generated":
                    field = field.output_field
                changes.setitem(vars(field), "from_db_value", decode.__get__(field))
            else:
                changes.setattr(field_class, "from_db_value", decode)
            changed = read(db)
        return before, changed, read(db)

    with connections[stock].schema_editor() as editor:
        editor.create_model(Payload)
        editor.create_model(Link)
    try:
        payload = Payload.objects.using(stock).create()
        Link.objects.using(stock).create(payload=payload)
        expected = exercise(stock)
        assert expected[1][0] == {"custom": {"name": "test"}}
        assert expected[0] == expected[2]
        with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
            assert exercise(alias) == expected
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Link)
            editor.delete_model(Payload)


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("configured", [False, True])
@isolate_apps("django.contrib.contenttypes")
def test_async_json_decoder_reads_on_the_current_connection(pg_setup, atomic, configured, monkeypatch):
    unified, stock, *_ = pg_setup

    class Decoder(json.JSONDecoder):
        def decode(self, value):
            return {"decoded": super().decode(value)}

    raw = {"name": "test"}

    class Payload(models.Model):
        if configured:
            data = models.JSONField(decoder=Decoder)
        else:
            data = models.JSONField(db_default=raw)

        class Meta:
            app_label = "contenttypes"

    original = models.JSONField.from_db_value

    def decode(self, value, expression, connection):
        return {"custom": original(self, value, expression, connection)}

    async def read():
        records = Payload.objects.using(unified)
        values = {"data": raw} if configured else {}
        saved = await records.acreate(**values)
        bulk = (await records.abulk_create([Payload(**values)]))[0]
        rows = records.filter(pk=saved.pk)
        item = await rows.aget()
        selected = await rows.values_list("data", flat=True).aget()
        key = await rows.values_list("data__name", flat=True).aget()
        loaded = item.data
        item.data = None
        await item.arefresh_from_db(using=unified)
        return saved.data, bulk.data, loaded, selected, item.data, key

    async def exercise():
        async with stochelo.aatomic(using=unified) if atomic else nullcontext():
            before = await read()
            with monkeypatch.context() as changes:
                changes.setattr(models.JSONField, "from_db_value", decode)
                changed = await read()
            return before, changed, await read()

    with connections[stock].schema_editor() as editor:
        editor.create_model(Payload)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            before, changed, after = asyncio.run(exercise())
        assert before == after
        if configured:
            assert before[:2] == changed[:2] == (raw, raw)
            assert before[2:] == ({"decoded": raw},) * 3 + ({"decoded": "test"},)
            assert changed[2:] == tuple({"custom": value} for value in before[2:])
        else:
            assert before == (raw,) * 5 + ("test",)
            assert changed == tuple({"custom": value} for value in before)
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Payload)


@isolate_apps("django.contrib.contenttypes")
def test_sqlite_datetime_converters_release_closed_connections(tmp_path):
    class Event(models.Model):
        at = models.DateTimeField()
        span = models.DurationField(default=datetime.timedelta(seconds=3))

        class Meta:
            app_label = "contenttypes"

    alias = "w23_transient"
    instant = datetime.datetime(2026, 1, 13, 12, tzinfo=datetime.UTC)

    def read():
        conn = connections[alias]
        with conn.schema_editor() as editor:
            editor.create_model(Event)
        events = Event.objects.using(alias)
        events.create(at=instant)
        assert events.get().at == instant
        assert events.get().span == datetime.timedelta(seconds=3)
        assert events.values_list("at", flat=True).get() == instant
        return weakref.ref(conn)

    _register_alias(alias, _sqlite_cfg("django.db.backends.sqlite3", str(tmp_path / "event.sqlite3")))
    try:
        with stochelo.patch_django():
            ref = read()
            connections[alias].close()
            del connections[alias]
            gc.collect()
            assert ref() is None
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("direct", [False, True])
@isolate_apps("django.contrib.contenttypes")
def test_sqlite_datetimes_use_the_database_timezone(tmp_path, direct):
    class Event(models.Model):
        at = models.DateTimeField()

        class Meta:
            app_label = "contenttypes"

    engine = "stochelo.backends.sqlite3" if direct else "django.db.backends.sqlite3"
    zones = {"w23_utc": None, "w23_local": "America/Toronto"}
    winter = datetime.datetime(2026, 1, 13, 12, tzinfo=datetime.UTC)
    summer = datetime.datetime(2026, 7, 13, 12, tzinfo=datetime.UTC)

    def stored(alias, pk):
        with connections[alias].cursor() as cursor:
            cursor.execute("SELECT CAST(at AS TEXT) FROM contenttypes_event WHERE id = %s", [pk])
            return cursor.fetchone()[0]

    try:
        for alias, zone in zones.items():
            cfg = _sqlite_cfg(engine, str(tmp_path / f"{alias}.sqlite3"))
            cfg["TIME_ZONE"] = zone
            _register_alias(alias, cfg)
            with connections[alias].schema_editor() as editor:
                editor.create_model(Event)
            Event.objects.using(alias).create(at=winter)
        with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
            for alias in ("w23_utc", "w23_local", "w23_utc"):
                events = Event.objects.using(alias)
                assert events.get(pk=1).at == winter
                assert events.values_list("at", flat=True).get(pk=1) == winter
            events = Event.objects.using("w23_local")
            event = events.create(at=winter)
            assert stored("w23_local", event.pk) == "2026-01-13 07:00:00"
            assert events.filter(at=winter).count() == 2
            event.at = summer
            event.save(using="w23_local")
            assert stored("w23_local", event.pk) == "2026-07-13 08:00:00"
            assert events.filter(pk=event.pk).update(at=winter) == 1
            assert stored("w23_local", event.pk) == "2026-01-13 07:00:00"
    finally:
        for alias in zones:
            _unregister_alias(alias)


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
def test_foreign_key_converters_on_cursor_reads(request, fixture):
    unified, stock, *_ = request.getfixturevalue(fixture)

    def read(alias):
        rows = W23Document.objects.using(alias).order_by("id")
        return (
            [row.org_id for row in rows],
            list(rows.values_list("org_id", flat=True)),
            [row.folder.org_id if row.folder else None for row in rows.select_related("folder")],
            [row.org_id for row in rows.only("id")],
        )

    expected = read(stock)
    assert expected[0][0] == "PK:ORG1"
    with stochelo.patch_django():
        for alias in (stock, unified):
            assert read(alias) == expected


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
def test_prefetch_uses_custom_key_converters(request, fixture):
    unified, stock, *_ = request.getfixturevalue(fixture)

    def queries(alias):
        return (
            W23Document.objects.using(alias).order_by("pk").prefetch_related("org"),
            W23Org.objects.using(alias).order_by("pk").prefetch_related("documents"),
            W23ChoiceLink.objects.using(alias).order_by("pk").prefetch_related("choice"),
        )

    def snapshot(documents, orgs, links):
        return (
            [doc.org.pk if doc.org else None for doc in documents],
            [(org.pk, [doc.slug for doc in org.documents.all()]) for org in orgs],
            [link.choice.pk if link.choice else None for link in links],
        )

    expected = snapshot(*queries(stock))
    assert expected[0][0] == "PK:ORG1"
    assert expected[2] == [True, False, None]

    async def read():
        async with stochelo.aatomic(using=unified):
            return snapshot(*[await stochelo.alist(qs) for qs in queries(unified)])

    with stochelo.patch_django(), stochelo.direct_driver():
        assert snapshot(*queries(unified)) == expected
        if fixture == "pg_setup":
            assert asyncio.run(read()) == expected


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
def test_custom_boolean_filters_preserve_matching_rows(request, fixture):
    unified, stock, *_ = request.getfixturevalue(fixture)

    def write(alias):
        docs = W23Document.objects.using(alias).order_by("pk")
        with transaction.atomic(using=alias):
            docs.filter(flag__in=[False]).update(group="updated")
            changed = list(docs.filter(group="updated").values_list("slug", flat=True))
            docs.exclude(flag=True).delete()
            remaining = list(docs.values_list("slug", flat=True))
            transaction.set_rollback(True, using=alias)
        return changed, remaining

    expected = write(stock)
    assert expected == (["doc-2"], ["doc-1", "doc-4"])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert write(unified) == expected


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
def test_custom_boolean_aliases_keep_field_conversion(request, fixture):
    unified, stock, *_ = request.getfixturevalue(fixture)

    def write(alias):
        docs = W23Document.objects.using(alias).order_by("pk").alias(enabled=F("flag"))
        links = W23ChoiceLink.objects.using(alias).annotate(enabled=F("choice__code"))
        with transaction.atomic(using=alias):
            docs.exclude(enabled=True).update(group="updated")
            changed = list(docs.filter(group="updated").values_list("slug", flat=True))
            selected = list(links.filter(enabled__in=[False]).values_list("choice_id", flat=True))
            transaction.set_rollback(True, using=alias)
        return changed, selected

    expected = write(stock)
    assert expected == (["doc-2"], [False])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert write(unified) == expected


@pytest.mark.parametrize("fixture", ["sqlite_setup", "pg_setup"])
def test_related_boolean_alias_after_second_join(request, fixture):
    unified, stock, *_ = request.getfixturevalue(fixture)

    def matches(alias):
        folders = W23Folder.objects.using(alias).alias(enabled=F("documents__flag"))
        selected = folders.filter(documents__rank__gt=5).filter(enabled=True)
        return list(selected.order_by("name").values_list("name", flat=True))

    expected = matches(stock)
    assert expected == ["AlphaFolder", "OrphanFolder"]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert matches(unified) == expected


def test_foreign_key_to_custom_boolean_uses_target_converter(sqlite_setup):
    unified, stock, _ = sqlite_setup

    def read(alias):
        links = W23ChoiceLink.objects.using(alias).order_by("id")
        return [link.choice_id for link in links], list(links.values_list("choice", flat=True))

    expected = read(stock)
    assert expected == ([True, False, None], [True, False, None])
    with stochelo.patch_django():
        for alias in (stock, unified):
            assert read(alias) == expected


def test_sync_custom_converters_sqlite_and_pg18_parity(sqlite_setup, pg_setup):
    sq_uni, sq_std, _ = sqlite_setup
    pg_uni, pg_std, _, _ = pg_setup

    for label, uni_alias, std_alias, expected_vendor in (
        ("sqlite", sq_uni, sq_std, "sqlite"),
        ("postgresql", pg_uni, pg_std, "postgresql"),
    ):
        stock_res = _run_sync_converter_matrix(std_alias)

        with stochelo.patch_django(), stochelo.direct_driver():
            for exec_alias in (uni_alias, std_alias):
                stochelo.reset_wire_telemetry()
                got = _run_sync_converter_matrix(exec_alias)
                wsnap = stochelo.get_wire_telemetry()

                assert got == stock_res, f"Mismatch on {label} ({exec_alias})"
                assert wsnap.fallback_reasons.get("non_primitive_or_converter", 0) == 0, (
                    label,
                    exec_alias,
                    wsnap,
                )
                assert wsnap.direct_wire_fallbacks == 0, (label, exec_alias, wsnap)
                assert wsnap.direct_wire_executions >= 20, (label, exec_alias, wsnap)

                # Verify None handling, wrapper objects, YesNoBoolField, and FK-to-custom-PK
                assert got["vflat_secret"] == [
                    "top-secret",
                    "<missing>",
                    "beta-sec",
                    "beta-upper",
                ]
                assert got["vflat_flag"] == [True, False, None, True]
                assert got["vflat_chained"] == [73, 3, 3, 43]
                assert got["docs"][0][4] == "PK:ORG1"
                assert got["docs"][2][4] is None
                assert got["docs"][0][6] == W23TaggedValue(
                    raw="tag-one", vendor=expected_vendor, expr_field_name="tagged"
                )
                assert got["docs"][1][6] == W23TaggedValue(
                    raw=None, vendor=expected_vendor, expr_field_name="tagged"
                )
                assert got["docs"][0][7] == W23JsonEnvelope(
                    payload={"k": [1, 2], "ok": True}, is_empty=False
                )
                assert got["docs"][1][7] == W23JsonEnvelope(payload={}, is_empty=True)
                assert got["docs"][0][10] == (4, b"\x01\x02\x03\x04")
                assert got["docs"][1][10] is None
                assert got["ci"] == [
                    (
                        "ci-1",
                        "init-secret",
                        "init-secret",
                        W23JsonEnvelope(payload={"ci": 1}, is_empty=False),
                    ),
                    ("ci-2", "<missing>", "<missing>", W23JsonEnvelope(payload={}, is_empty=True)),
                ]


# =====================================================================
# 2. Async Direct-Wire Custom Field Converters (PostgreSQL 18)
# =====================================================================


@pytest.mark.parametrize(
    ("fixture", "mode"),
    [
        ("sqlite_setup", "app"),
        ("sqlite_setup", "direct"),
        ("pg_setup", "app"),
        ("pg_setup", "direct"),
        ("pg_setup", "async"),
        ("pg_setup", "atomic"),
    ],
)
@pytest.mark.parametrize("on_instance", [False, True])
@pytest.mark.parametrize("reject_second", [False, True])
@isolate_apps("django.contrib.contenttypes")
def test_bulk_update_prepares_field_expressions(request, fixture, mode, reject_second, on_instance):
    unified, stock, *_ = request.getfixturevalue(fixture)
    calls = []

    class LabelField(models.TextField):
        def get_db_prep_save(self, value, connection):
            if hasattr(value, "as_sql"):
                calls.append(type(value).__name__)
                if reject_second and len(calls) == 2:
                    raise ValueError("batch rejected")
                return models.functions.Upper(value)
            return models.TextField.get_db_prep_save(self, value, connection)

    class Entry(models.Model):
        label = models.TextField() if on_instance else LabelField()

        class Meta:
            app_label = "contenttypes"

    if on_instance:
        field = Entry._meta.get_field("label")
        field.get_db_prep_save = LabelField.get_db_prep_save.__get__(field)

    async def write(qs, items):
        async with stochelo.aatomic(using=unified) if mode == "atomic" else nullcontext():
            return await qs.abulk_update(items, ["label"], batch_size=1)

    def scenario(alias, asynchronous=False):
        rows = Entry.objects.using(stock).order_by("pk")
        entries = [rows.create(label="before") for _ in range(2)]
        entries[0].label = "first"
        entries[1].label = "second"
        calls.clear()
        qs = Entry.objects.using(alias)
        try:
            if asynchronous:
                count = asyncio.run(write(qs, entries))
            else:
                count = qs.bulk_update(entries, ["label"], batch_size=1)
        except ValueError as exc:
            count = str(exc)
        return count, calls.copy(), list(rows.values_list("label", flat=True))

    with connections[stock].schema_editor() as editor:
        editor.create_model(Entry)
    try:
        expected = scenario(stock)
        assert expected[0] == ("batch rejected" if reject_second else 2)
        assert expected[2] == (["before", "before"] if reject_second else ["FIRST", "SECOND"])
        Entry.objects.using(stock).all().delete()
        driver = stochelo.direct_driver() if mode != "app" else nullcontext()
        with stochelo.patch_django(), driver:
            actual = scenario(stock if mode == "app" else unified, mode in ("async", "atomic"))
        assert actual == expected
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Entry)


@isolate_apps("django.contrib.contenttypes")
def test_cached_field_preparation_inside_async_transaction(pg_setup, monkeypatch):
    alias, stock, *_ = pg_setup

    class Message(models.Model):
        text = models.TextField()

        class Meta:
            app_label = "contenttypes"

    field = Message._meta.get_field("text")
    original = field.get_db_prep_save

    def prepare(value, connection):
        if hasattr(value, "as_sql"):
            return models.functions.Upper(value)
        return original(value + "!", connection)

    async def scenario():
        rows = Message.objects.using(alias)
        msg = await rows.acreate(text="first")
        with monkeypatch.context() as patch:
            patch.setattr(field, "get_db_prep_save", prepare)
            async with stochelo.aatomic(using=alias):
                msg.text = models.F("text")
                await msg.asave(using=alias, update_fields=["text"])
                assert await rows.values_list("text", flat=True).aget(pk=msg.pk) == "FIRST"
                _, created = await rows.aupdate_or_create(pk=msg.pk, defaults={"text": "second"})
                assert not created
        await rows.acreate(text="restored")

    with connections[stock].schema_editor() as editor:
        editor.create_model(Message)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(scenario())
        texts = Message.objects.using(stock).order_by("pk").values_list("text", flat=True)
        assert list(texts) == ["second!", "restored"]
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Message)


@isolate_apps("django.contrib.contenttypes")
def test_async_prefetch_matches_prepared_many_to_many_keys(pg_setup):
    native, stock, _, _ = pg_setup

    class Team(models.Model):
        code = W23PrefixedPkField(primary_key=True, max_length=48)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23_team"

    class Member(models.Model):
        teams = models.ManyToManyField(Team, related_name="members")

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23_member"

    def teams(alias):
        members = Member.objects.using(alias).order_by("id")[:1]
        selected = Prefetch("members", queryset=members, to_attr="selected")
        return Team.objects.using(alias).order_by("pk").prefetch_related(selected)

    def snapshot(rows):
        return {team.pk: [member.pk for member in team.selected] for team in rows}

    async def read():
        async with stochelo.aatomic(using=native):
            return snapshot(await stochelo.alist(teams(native)))

    with connections[stock].schema_editor() as editor:
        editor.create_model(Team)
        editor.create_model(Member)
    try:
        first = Team.objects.using(stock).create(pk="PK:first")
        second = Team.objects.using(stock).create(pk="PK:second")
        solo = Member.objects.using(stock).create()
        shared = Member.objects.using(stock).create()
        solo.teams.add(first)
        shared.teams.add(first, second)
        expected = snapshot(teams(stock))
        assert expected == {"PK:first": [solo.pk], "PK:second": [shared.pk]}
        with stochelo.patch_django(), stochelo.direct_driver():
            assert asyncio.run(read()) == expected
    finally:
        with connections[stock].schema_editor() as editor:
            editor.delete_model(Member)
            editor.delete_model(Team)


@isolate_apps("django.contrib.contenttypes")
def test_async_cascade_converts_custom_keys_at_each_level(pg_setup):
    alias, stock, _, _ = pg_setup

    class Group(models.Model):
        code = W23PrefixedPkField(primary_key=True, max_length=32)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23_delete_group"

    class Choice(models.Model):
        code = W23YesNoBoolField(primary_key=True)
        group = models.ForeignKey(Group, on_delete=models.CASCADE)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23_delete_choice"

    class Link(models.Model):
        choice = models.ForeignKey(Choice, on_delete=models.CASCADE)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_w23_delete_link"

    async def remove():
        async with stochelo.aatomic(using=alias):
            result = await Group.objects.using(alias).filter(pk="PK:remove").adelete()
            assert result == (3, {model._meta.label: 1 for model in (Group, Choice, Link)})

    with connections[stock].schema_editor() as editor:
        for model in (Group, Choice, Link):
            editor.create_model(model)
    try:
        for code, value in (("PK:remove", False), ("PK:keep", True)):
            group = Group.objects.using(stock).create(pk=code)
            choice = Choice.objects.using(stock).create(pk=value, group=group)
            Link.objects.using(stock).create(choice=choice)
        with stochelo.patch_django(), stochelo.direct_driver():
            asyncio.run(remove())
        assert Group.objects.using(stock).get().pk == "PK:keep"
        assert Choice.objects.using(stock).get().pk is True
        assert Link.objects.using(stock).get().choice_id is True
    finally:
        with connections[stock].schema_editor() as editor:
            for model in (Link, Choice, Group):
                editor.delete_model(model)


def test_async_custom_converters_full_matrix_pg18(pg_setup):
    pg_uni, pg_std, _, seeded = pg_setup
    d0_pk = seeded["docs"][0].pk
    d1_pk = seeded["docs"][1].pk

    async def _run_async_matrix(alias: str) -> dict:
        docs = await stochelo.alist(W23Document.objects.using(alias).order_by("id"))
        aiter_docs = [d async for d in W23Document.objects.using(alias).order_by("id")]
        sr_docs = await stochelo.alist(
            W23Document.objects.using(alias)
            .select_related("folder", "folder__org")
            .order_by("id")
        )
        # Also test select_related where related model's PK itself has a custom converter (org)
        sr_custom_pk = await stochelo.alist(
            W23Document.objects.using(alias).select_related("org").order_by("id")
        )
        vals = await stochelo.alist(
            W23Document.objects.using(alias)
            .order_by("id")
            .values(
                "slug", "org_id", "secret", "tagged", "envelope", "flag", "amount", "blob", "chained"
            )
        )
        vlist = await stochelo.alist(
            W23Document.objects.using(alias)
            .order_by("id")
            .values_list("slug", "secret", "envelope", "flag", "blob", "chained")
        )
        vflat = await stochelo.alist(
            W23Document.objects.using(alias).order_by("id").values_list("envelope", flat=True)
        )
        vnamed = await stochelo.alist(
            W23Document.objects.using(alias)
            .order_by("id")
            .values_list("slug", "secret", "flag", named=True)
        )
        by_pk = await W23Document.objects.using(alias).aget(pk=d0_pk)
        by_slug = await W23Document.objects.using(alias).aget(slug="doc-2")
        first_doc = await W23Document.objects.using(alias).order_by("id").afirst()
        last_doc = await W23Document.objects.using(alias).order_by("id").alast()
        bulk_pk = await W23Document.objects.using(alias).ain_bulk([d0_pk, d1_pk])
        bulk_slug = await W23Document.objects.using(alias).ain_bulk(
            ["doc-1", "doc-4"], field_name="slug"
        )
        only_docs = await stochelo.alist(
            W23Document.objects.using(alias)
            .only("slug", "secret", "envelope", "flag")
            .order_by("id")
        )
        ann_docs = await stochelo.alist(
            W23Document.objects.using(alias)
            .annotate(dup_secret=F("secret"), dup_env=F("envelope"))
            .order_by("id")
        )
        pf_docs = await stochelo.alist(
            W23Document.objects.using(alias)
            .prefetch_related("folder", "folder__profile", "badges")
            .order_by("id")
        )
        union_vals = await stochelo.alist(
            W23Document.objects.using(alias)
            .filter(slug="doc-1")
            .values_list("slug", "secret", "envelope")
            .union(
                W23Document.objects.using(alias)
                .filter(slug="doc-2")
                .values_list("slug", "secret", "envelope")
            )
            .order_by("slug")
        )
        union_models = await stochelo.alist(
            W23Document.objects.using(alias)
            .filter(slug="doc-1")
            .union(W23Document.objects.using(alias).filter(slug="doc-2"))
            .order_by("id")
        )
        ref_doc = await W23Document.objects.using(alias).aget(pk=d0_pk)
        ref_doc.secret = "stale"
        ref_doc.envelope = W23JsonEnvelope(payload={"stale": True}, is_empty=False)
        await ref_doc.arefresh_from_db(using=alias)

        ref_partial = await W23Document.objects.using(alias).aget(pk=d1_pk)
        ref_partial.secret = "dirty"
        await ref_partial.arefresh_from_db(using=alias, fields=["secret", "envelope"])

        goc_existing, goc_created = await W23Document.objects.using(alias).aget_or_create(
            slug="doc-1", defaults={"group": "x", "rank": 1}
        )
        uoc_existing, uoc_created = await W23Document.objects.using(alias).aupdate_or_create(
            slug="doc-3", defaults={"rank": 5}
        )

        return {
            "docs": [_doc_snapshot(d) for d in docs],
            "aiter_docs": [_doc_snapshot(d) for d in aiter_docs],
            "sr_docs": [_doc_sr_snapshot(d) for d in sr_docs],
            "sr_custom_pk": [
                (d.slug, d.org_id, (d.org.code, d.org.meta) if d.org is not None else None)
                for d in sr_custom_pk
            ],
            "vals": vals,
            "vlist": vlist,
            "vflat": vflat,
            "vnamed": [(r.slug, r.secret, r.flag) for r in vnamed],
            "by_pk": _doc_snapshot(by_pk),
            "by_slug": _doc_snapshot(by_slug),
            "first": _doc_snapshot(first_doc),
            "last": _doc_snapshot(last_doc),
            "bulk_pk": {k: _doc_snapshot(v) for k, v in bulk_pk.items()},
            "bulk_slug": {k: _doc_snapshot(v) for k, v in bulk_slug.items()},
            "only": [
                (d.slug, d.secret, d.envelope, d.flag, sorted(d.get_deferred_fields()))
                for d in only_docs
            ],
            "ann": [(d.slug, d.dup_secret, d.dup_env) for d in ann_docs],
            "pf": [
                (
                    d.slug,
                    d.folder.secret if d.folder else None,
                    d.folder.profile.secret if (d.folder and hasattr(d.folder, "profile")) else None,
                    [(b.slug, b.secret) for b in d.badges.all()],
                )
                for d in pf_docs
            ],
            "union_vals": union_vals,
            "union_models": [_doc_snapshot(d) for d in union_models],
            "ref_doc": _doc_snapshot(ref_doc),
            "ref_partial": (ref_partial.secret, ref_partial.envelope),
            "goc": (_doc_snapshot(goc_existing), goc_created),
            "uoc": (_doc_snapshot(uoc_existing), uoc_created),
        }

    stock_res = asyncio.run(_run_async_matrix(pg_std))

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        got = asyncio.run(_run_async_matrix(pg_uni))
        asnap = stochelo.get_async_wire_telemetry()

    assert got == stock_res
    assert asnap.fallback_reasons.get("non_primitive_or_converter", 0) == 0, asnap
    assert asnap.async_wire_fallbacks == 0, asnap
    assert asnap.async_wire_executions >= 25, asnap


# =====================================================================
# 3. PostgreSQL Async DISTINCT ON Parity
# =====================================================================


def test_async_pg_distinct_on_full_parity(pg_setup):
    pg_uni, pg_std, _, _ = pg_setup

    async def _run_distinct_on_matrix(alias: str) -> dict:
        d_list_asc = await stochelo.alist(
            W23Document.objects.using(alias).distinct("group").order_by("group", "rank")
        )
        d_list_desc = await stochelo.alist(
            W23Document.objects.using(alias).distinct("group").order_by("group", "-rank")
        )
        d_multi = [
            (x.code, x.group, x.region, x.rank)
            async for x in W23LockItem.objects.using(alias)
            .distinct("group", "region")
            .order_by("group", "region", "-rank")
        ]
        d_first = await W23Document.objects.using(alias).distinct("group").order_by(
            "group", "-rank"
        ).afirst()
        d_last = await W23Document.objects.using(alias).distinct("group").order_by(
            "group", "-rank"
        ).alast()
        # Ordering MUST be preserved on aget() with DISTINCT ON (Django #25081)
        d_get_doc = await W23Document.objects.using(alias).distinct("group").order_by(
            "group", "-rank"
        ).aget(group="alpha")
        d_get_plain = await W23LockItem.objects.using(alias).distinct("group").order_by(
            "group", "-rank"
        ).aget(group="g1")
        d_count = await W23Document.objects.using(alias).distinct("group").order_by("group").acount()
        d_count_sliced = await W23LockItem.objects.using(alias).distinct("group", "region").order_by(
            "group", "region"
        )[:2].acount()
        d_count_expr = await W23LockItem.objects.using(alias).annotate(
            g_low=Lower("group")
        ).distinct("g_low").order_by("g_low").acount()
        d_exists_true = await W23Document.objects.using(alias).distinct("group").order_by(
            "group"
        ).aexists()
        d_exists_false = await W23Document.objects.using(alias).filter(
            group="nonexistent"
        ).distinct("group").order_by("group").aexists()
        d_exists_sliced = await W23LockItem.objects.using(alias).distinct(
            "group", "region"
        ).order_by("group", "region")[:1].aexists()
        d_list_expr = await stochelo.alist(
            W23LockItem.objects.using(alias)
            .annotate(g_low=Lower("group"))
            .distinct("g_low")
            .order_by("g_low", "-rank")
        )
        d_vals = await stochelo.alist(
            W23Document.objects.using(alias)
            .distinct("group")
            .order_by("group", "-rank")
            .values("group", "rank", "secret", "envelope")
        )
        d_vlist = await stochelo.alist(
            W23Document.objects.using(alias)
            .distinct("group")
            .order_by("group", "-rank")
            .values_list("group", "rank", "secret")
        )
        d_vflat = await stochelo.alist(
            W23Document.objects.using(alias)
            .distinct("group")
            .order_by("group", "-rank")
            .values_list("secret", flat=True)
        )
        d_sr = await stochelo.alist(
            W23Document.objects.using(alias)
            .filter(folder__isnull=False)
            .select_related("folder")
            .distinct("folder__name")
            .order_by("folder__name", "-rank")
        )
        d_empty_list = await stochelo.alist(
            W23Document.objects.using(alias).none().distinct("group")
        )
        d_empty_count = await W23Document.objects.using(alias).none().distinct("group").acount()
        d_empty_exists = await W23Document.objects.using(alias).none().distinct("group").aexists()

        return {
            "list_asc": [(d.slug, d.group, d.rank, d.secret) for d in d_list_asc],
            "list_desc": [(d.slug, d.group, d.rank, d.secret) for d in d_list_desc],
            "multi": d_multi,
            "first": (d_first.slug, d_first.rank, d_first.secret),
            "last": (d_last.slug, d_last.rank, d_last.secret),
            "get_doc": (d_get_doc.slug, d_get_doc.rank, d_get_doc.secret),
            "get_plain": (d_get_plain.code, d_get_plain.rank),
            "count": d_count,
            "count_sliced": d_count_sliced,
            "count_expr": d_count_expr,
            "exists_true": d_exists_true,
            "exists_false": d_exists_false,
            "exists_sliced": d_exists_sliced,
            "list_expr": [(x.code, x.g_low, x.rank) for x in d_list_expr],
            "vals": d_vals,
            "vlist": d_vlist,
            "vflat": d_vflat,
            "sr": [(d.slug, d.folder.name, d.folder.secret) for d in d_sr],
            "empty": (d_empty_list, d_empty_count, d_empty_exists),
        }

    stock_res = asyncio.run(_run_distinct_on_matrix(pg_std))

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        got = asyncio.run(_run_distinct_on_matrix(pg_uni))
        asnap = stochelo.get_async_wire_telemetry()

        # Verify annotate(agg) + distinct(fields) raises NotImplementedError with 0 distinct_on_fields fallbacks
        async def _check_not_implemented():
            with pytest.raises(NotImplementedError):
                await stochelo.alist(
                    W23Document.objects.using(pg_uni)
                    .annotate(bc=Count("badges"))
                    .distinct("group")
                )
            with pytest.raises(NotImplementedError):
                await W23Document.objects.using(pg_uni).annotate(
                    bc=Count("badges")
                ).distinct("group").acount()
            with pytest.raises(NotImplementedError):
                await W23Document.objects.using(pg_uni).annotate(
                    bc=Count("badges")
                ).distinct("group").aexists()

        asyncio.run(_check_not_implemented())
        asnap_after = stochelo.get_async_wire_telemetry()

    assert got == stock_res
    assert got["get_doc"] == ("doc-2", 25, "<missing>")
    assert got["get_plain"] == ("L2", 30)
    assert got["count_expr"] == 2
    assert asnap.fallback_reasons.get("distinct_on_fields", 0) == 0, asnap
    assert asnap.async_wire_fallbacks == 0, asnap
    assert asnap.async_wire_executions >= 18, asnap
    assert asnap_after.fallback_reasons.get("distinct_on_fields", 0) == 0, asnap_after


# =====================================================================
# 4. Async ain_bulk() FK Object Key & Deferred Key Parity
# =====================================================================


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
@pytest.mark.parametrize("field", ["handle", "folder_id"])
def test_projected_bulk_key_with_unique_alias(pg_setup, field):
    unified, stock, _, _ = pg_setup
    expected = {
        getattr(obj, field): {"id": obj.id, field: "label"}
        for obj in W23Profile.objects.using(stock)
    }
    assert len(expected) > 1
    with stochelo.patch_django(), stochelo.direct_driver():
        profiles = W23Profile.objects.using(unified)
        rows = profiles.values("id").annotate(**{field: models.Value("label")})
        assert rows.in_bulk(iter(expected), field_name=field) == expected


def test_in_bulk_masks_extra_relation_identity_columns(pg_setup):
    unified, _, _, seeded = pg_setup
    first, second = seeded["folders"][:2]
    with stochelo.patch_django(), stochelo.direct_driver():
        profiles = W23Profile.objects.using(unified)
        rows = profiles.extra(select={"folder_id": "%s", "marker": "77"}, select_params=[second.pk])
        selected = rows.in_bulk([first.pk], field_name="folder")
        assert list(selected) == [first]
        assert selected[first].folder_id == first.pk
        assert selected[first].marker == 77
        rows = profiles.extra(select={"handle": "'overwritten'"})
        assert list(rows.in_bulk(["h-alpha"], field_name="handle")) == ["h-alpha"]


@pytest.mark.parametrize("shape", ["plain", "deferred", "joined"])
def test_async_in_bulk_relation_key_preserves_locks(pg_setup, shape):
    unified, stock, other, seeded = pg_setup
    first, second = seeded["folders"][:2]

    def profiles(alias):
        rows = W23Profile.objects.using(alias).select_for_update(skip_locked=True)
        if shape == "joined":
            return rows.select_related("folder")
        if shape == "deferred":
            return rows.defer("folder")
        return rows

    async def read():
        async with stochelo.aatomic(using=unified):
            return await profiles(unified).ain_bulk(field_name="folder")

    with transaction.atomic(using=other):
        W23Folder.objects.using(other).select_for_update().get(pk=first.pk)
        with transaction.atomic(using=stock):
            expected = profiles(stock).in_bulk(field_name="folder")
        assert set(expected) == ({second} if shape == "joined" else {first, second})
        with stochelo.patch_django(), stochelo.direct_driver():
            actual = asyncio.run(read())
        assert actual == expected
        assert all(row.folder is key for key, row in actual.items())


@pytest.mark.parametrize("shape", ["prefetched", "union"])
def test_async_in_bulk_relation_key_respects_queryset(pg_setup, shape):
    unified, stock, _, seeded = pg_setup

    def profiles(alias):
        rows = W23Profile.objects.using(alias)
        if shape == "union":
            return rows.filter(handle="h-alpha").union(rows.filter(handle="h-beta"))
        folders = W23Folder.objects.using(alias).only("id")
        return rows.prefetch_related(Prefetch("folder", queryset=folders))

    expected = profiles(stock).in_bulk(field_name="folder")
    assert set(expected) == set(seeded["folders"][:2])
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=unified):
        actual = asyncio.run(profiles(unified).ain_bulk(field_name="folder"))
    assert actual == expected
    assert {key: key.get_deferred_fields() for key in actual} == {
        key: key.get_deferred_fields() for key in expected
    }


@pytest.mark.parametrize("shape", ["implicit", "deferred", "joined"])
def test_async_in_bulk_relation_key_uses_read_router(pg_setup, monkeypatch, shape):
    from django.db import router

    unified, _, reader, seeded = pg_setup
    first, second = seeded["folders"][:2]

    class FolderRouter:
        def db_for_read(self, model, instance=None, **hints):
            if model is W23Folder and isinstance(instance, W23Profile):
                return reader if instance.folder_id == first.pk else unified

    class Rollback(Exception):
        pass

    async def read():
        async with stochelo.aatomic(using=unified):
            await W23Folder.objects.using(unified).filter(pk__in=[first.pk, second.pk]).aupdate(
                name="pending"
            )
            profiles = W23Profile.objects.using(unified)
            if shape == "joined":
                profiles = profiles.select_related("folder")
            if shape == "deferred":
                profiles = profiles.defer("folder")
            result = await profiles.ain_bulk(field_name="folder")
            assert all(key is row.folder and key.profile is row for key, row in result.items())
            assert {key.pk: (key.name, key._state.db) for key in result} == {
                first.pk: ("pending", unified) if shape == "joined" else (first.name, reader),
                second.pk: ("pending", unified),
            }
            raise Rollback

    monkeypatch.setattr(router, "routers", [FolderRouter()])
    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        asyncio.run(read())


@pytest.mark.parametrize("custom_key", [False, True])
def test_async_in_bulk_key_before_deferred_constraint_check(pg_setup, custom_key):
    alias, _, _, _ = pg_setup

    class Rollback(Exception):
        pass

    async def read():
        async with stochelo.aatomic(using=alias):
            if custom_key:
                documents = W23Document.objects.using(alias)
                await documents.acreate(slug="import", group="import", org_id="PK:future")
                rows = documents.filter(slug="import").order_by("org_id").distinct("org")
                field, model = "org", W23Org
                attrs = {"code": "PK:future"}
            else:
                profiles = W23Profile.objects.using(alias)
                await profiles.acreate(handle="import", folder_id=901)
                rows = profiles.filter(handle="import")
                field, model = "folder", W23Folder
                attrs = {"id": 901}
            with pytest.raises(model.DoesNotExist):
                await rows.ain_bulk(field_name=field)
            await model.objects.using(alias).acreate(name="future", **attrs)
            result = await rows.ain_bulk(field_name=field)
            (key, obj), = result.items()
            assert key.name == "future"
            assert getattr(obj, field) is key
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        asyncio.run(read())


@pytest.mark.parametrize("entry", ["native", "session", "direct"])
def test_async_custom_key_lookups_see_pending_rows(pg_setup, entry):
    alias, _, _, _ = pg_setup
    orgs = W23Org.objects.using(alias)
    documents = W23Document.objects.using(alias)

    class Rollback(Exception):
        pass

    async def read():
        org = await orgs.aget(pk="PK:pending")
        assert org.name == "pending"
        by_pk = await orgs.ain_bulk(["PK:pending", "PK:absent"])
        assert list(by_pk) == ["PK:pending"]
        rows = documents.order_by("org_id").distinct("org")
        by_org = await rows.ain_bulk([org], field_name="org")
        (key, document), = by_org.items()
        assert key.pk == org.pk and document.org is key
        assert document.slug == "new"
        deferred = documents.filter(org=org).only("group")
        by_slug = await deferred.ain_bulk(field_name="slug")
        assert by_slug["new"].group == "pending"
        assert "secret" in by_slug["new"].get_deferred_fields()

    async def write():
        await orgs.acreate(code="PK:pending", name="pending")
        await documents.acreate(slug="new", group="pending", org_id="PK:pending")
        await read()
        assert await orgs.filter(pk="PK:pending").aupdate(name="updated") == 1
        assert (await orgs.aget(pk="PK:pending")).name == "updated"
        await documents.acreate(slug="other", group="untouched")
        pending = documents.filter(org_id__in=["PK:pending"])
        assert await pending.aupdate(group="updated") == 1
        assert (await pending.aget()).group == "updated"
        assert await pending.adelete() == (1, {"contenttypes.W23Document": 1})
        assert not await documents.filter(slug="new").aexists()
        assert (await documents.aget(slug="other")).group == "untouched"
        raise Rollback

    async def native():
        async with stochelo.aatomic(using=alias):
            await write()

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        if entry == "native":
            asyncio.run(native())
        else:
            with transaction.atomic(using=alias):
                if entry == "session":
                    async_to_sync(write)()
                else:
                    asyncio.run(write())
    assert not orgs.filter(pk="PK:pending").exists()
    assert not documents.filter(slug__in=["new", "other"]).exists()


@pytest.mark.parametrize("entry", ["native", "direct"])
def test_async_upserts_by_custom_keys_use_pending_rows(pg_setup, entry):
    alias, _, _, _ = pg_setup
    orgs = W23Org.objects.using(alias)
    documents = W23Document.objects.using(alias)

    class Rollback(Exception):
        pass

    async def write():
        org = await orgs.acreate(code="PK:pending", name="before")
        doc = await documents.acreate(slug="pending", group="before", org=org)
        existing, created = await orgs.aget_or_create(pk=org.pk)
        assert not created and existing == org
        updated, created = await documents.aupdate_or_create(
            org_id=org.pk, defaults={"group": "after"}
        )
        assert not created and updated == doc
        assert (await documents.aget(pk=doc.pk)).group == "after"
        other, created = await orgs.aupdate_or_create(pk="PK:other", defaults={"name": "new"})
        assert created and other.pk == "PK:other"
        raise Rollback

    async def native():
        async with stochelo.aatomic(using=alias):
            await write()

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        if entry == "native":
            asyncio.run(native())
        else:
            with transaction.atomic(using=alias):
                asyncio.run(write())
    assert not orgs.filter(pk__in=["PK:pending", "PK:other"]).exists()
    assert not documents.filter(slug="pending").exists()


@pytest.mark.parametrize("entry", ["native", "direct"])
def test_async_custom_field_filters_see_pending_changes(pg_setup, entry):
    alias = pg_setup[0]
    docs = W23Document.objects.using(alias)

    class Rollback(Exception):
        pass

    async def change():
        existing = docs.filter(
            secret="top-secret", flag=True, amount=Decimal("19.95"), blob=b"\x01\x02\x03\x04"
        )
        assert (await existing.aget()).slug == "doc-1"
        assert await existing.aupdate(group="in-tx") == 1
        assert (await docs.aget(slug="doc-1")).group == "in-tx"
        saved = await docs.acreate(slug="pending", group="before", secret="draft")
        assert await docs.aget(secret="draft") == saved
        assert await docs.alias(value=F("secret")).filter(value__in=["draft"]).acount() == 1
        updated, created = await docs.aupdate_or_create(
            secret="draft", defaults={"group": "updated"}
        )
        assert not created and updated == saved
        assert (await docs.aget(pk=saved.pk)).group == "updated"
        assert await docs.filter(secret="draft").aupdate(secret="changed") == 1
        assert not await docs.filter(secret="draft").aexists()
        assert (await docs.aget(secret="changed")).secret == "changed"
        assert (await docs.filter(secret__in=["changed"]).adelete())[0] == 1
        assert not await docs.filter(pk=saved.pk).aexists()
        raise Rollback

    async def native():
        async with stochelo.aatomic(using=alias):
            await change()

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(Rollback):
        if entry == "native":
            asyncio.run(native())
        else:
            with transaction.atomic(using=alias):
                asyncio.run(change())
    assert docs.get(slug="doc-1").group == "alpha"
    assert not docs.filter(slug="pending").exists()


def test_async_ain_bulk_fk_object_and_deferred_keys_pg18(pg_setup):
    pg_uni, pg_std, _, seeded = pg_setup
    orgs = seeded["orgs"]
    folders = seeded["folders"]

    async def _run_in_bulk_matrix(alias: str) -> dict:
        # 1. FK object key via distinct("org") (org has custom PrefixedPkField PK!)
        by_org = await W23Document.objects.using(alias).filter(
            org__isnull=False
        ).distinct("org").order_by("org_id", "rank").ain_bulk(field_name="org")
        # 2. FK object key via OneToOne unique field (W23Profile.folder)
        by_folder = await W23Profile.objects.using(alias).ain_bulk(field_name="folder")
        # 3. FK object key with explicit id_list of model instances (standard AutoField PK target)
        by_folder_filtered = await W23Document.objects.using(alias).filter(
            folder__isnull=False
        ).distinct("folder").order_by("folder_id", "rank").ain_bulk(
            [folders[0]], field_name="folder"
        )
        by_profile_filtered = await W23Profile.objects.using(alias).ain_bulk(
            [folders[0]], field_name="folder"
        )
        # 4. Deferred unique key via only()
        only_bulk = await W23Document.objects.using(alias).only("group", "secret").ain_bulk(
            ["doc-1", "doc-3"], field_name="slug"
        )
        # 5. Deferred unique key via defer("slug") (deferring only the key field)
        defer_bulk = await W23Document.objects.using(alias).defer("slug").ain_bulk(
            ["doc-2", "doc-4"], field_name="slug"
        )
        return {
            "by_org": sorted((k.code, k.meta, v.slug, v.secret) for k, v in by_org.items()),
            "by_folder": sorted(
                (k.name, k.secret, v.handle, v.secret) for k, v in by_folder.items()
            ),
            "by_folder_filtered": sorted((k.name, v.slug) for k, v in by_folder_filtered.items()),
            "by_profile_filtered": sorted(
                (k.name, v.handle, v.secret) for k, v in by_profile_filtered.items()
            ),
            "only_bulk": {
                k: (v.group, v.secret, sorted(v.get_deferred_fields()))
                for k, v in only_bulk.items()
            },
            "defer_bulk": {
                k: (v.group, v.secret, sorted(v.get_deferred_fields()))
                for k, v in defer_bulk.items()
            },
        }

    stock_res = asyncio.run(_run_in_bulk_matrix(pg_std))

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        got = asyncio.run(_run_in_bulk_matrix(pg_uni))
        asnap = stochelo.get_async_wire_telemetry()

    assert got == stock_res
    assert asnap.fallback_reasons.get("fk_object_in_bulk_key", 0) == 0, asnap
    assert asnap.fallback_reasons.get("deferred_in_bulk_key", 0) == 0, asnap
    assert asnap.async_wire_fallbacks == 0, asnap
    assert asnap.async_wire_executions == 6, asnap

    # Custom get_prep_value FK filter in id_list still preserves exact parity via clean fallback
    async def _org_filtered(alias: str) -> list[tuple[str, str]]:
        res = await W23Document.objects.using(alias).filter(
            org__isnull=False
        ).distinct("org").order_by("org_id", "rank").ain_bulk([orgs[0]], field_name="org")
        return sorted((k.code, v.slug) for k, v in res.items())

    stock_org_f = asyncio.run(_org_filtered(pg_std))
    with stochelo.patch_django(), stochelo.direct_driver():
        assert asyncio.run(_org_filtered(pg_uni)) == stock_org_f


# =====================================================================
# 5. Async select_for_update() Transaction & Lock Safety
# =====================================================================


def test_async_select_for_update_transaction_safety_and_lock_contention_pg18(pg_setup):
    pg_uni, _pg_std, pg_aux, _ = pg_setup

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. Outside transaction.atomic(): MUST raise TransactionManagementError and NEVER hit async pool
        stochelo.reset_async_wire_telemetry()

        async def _outside_tx():
            with pytest.raises(TransactionManagementError):
                await stochelo.alist(W23LockItem.objects.using(pg_uni).select_for_update())
            with pytest.raises(TransactionManagementError):
                await W23LockItem.objects.using(pg_uni).select_for_update().aget(code="L1")
            with pytest.raises(TransactionManagementError):
                await W23LockItem.objects.using(pg_uni).select_for_update().afirst()
            with pytest.raises(TransactionManagementError):
                await W23LockItem.objects.using(pg_uni).select_for_update().aexists()
            with pytest.raises(TransactionManagementError):
                await W23LockItem.objects.using(pg_uni).select_for_update().ain_bulk()

        asyncio.run(_outside_tx())
        asnap_out = stochelo.get_async_wire_telemetry()
        assert asnap_out.async_wire_executions == 0, asnap_out
        assert asnap_out.fallback_reasons.get("select_for_update", 0) >= 5, asnap_out

        # 2. Inside transaction.atomic(): delegates to Django's transaction-bound connection and holds the row lock
        stochelo.reset_async_wire_telemetry()
        with transaction.atomic(using=pg_uni):

            async def _lock_in_atomic():
                locked = await W23LockItem.objects.using(pg_uni).select_for_update().aget(
                    code="L1"
                )
                assert locked.code == "L1"
                rows = await stochelo.alist(
                    W23LockItem.objects.using(pg_uni)
                    .filter(code="L1")
                    .select_for_update(nowait=True)
                )
                assert [r.code for r in rows] == ["L1"]
                assert (
                    await W23LockItem.objects.using(pg_uni)
                    .filter(code="L1")
                    .select_for_update()
                    .aexists()
                ) is True

            async_to_sync(_lock_in_atomic)()
            asnap_in = stochelo.get_async_wire_telemetry()
            assert asnap_in.async_wire_executions == 3, asnap_in
            assert asnap_in.async_wire_fallbacks == 0, asnap_in

            # Verify lock is actively held on pg_uni's transaction by probing from independent pg_aux connection
            with transaction.atomic(using=pg_aux):
                with pytest.raises(OperationalError):
                    W23LockItem.objects.using(pg_aux).select_for_update(nowait=True).get(code="L1")

            async def _contended_async_nowait():
                with pytest.raises(OperationalError):
                    await W23LockItem.objects.using(pg_aux).select_for_update(
                        nowait=True
                    ).aget(code="L1")

            with transaction.atomic(using=pg_aux):
                async_to_sync(_contended_async_nowait)()

        # 3. Explicit select_for_update().aupdate_or_create() falls back safely without hitting async pool
        stochelo.reset_async_wire_telemetry()

        async def _sfu_uoc():
            obj, created = await W23LockItem.objects.using(pg_uni).select_for_update().aupdate_or_create(
                code="L1", defaults={"note": "n1"}
            )
            assert created is False and obj.code == "L1"

        asyncio.run(_sfu_uoc())
        asnap_uoc = stochelo.get_async_wire_telemetry()
        assert asnap_uoc.async_wire_executions == 0, asnap_uoc
        assert asnap_uoc.fallback_reasons.get("unsupported_upsert_plan", 0) >= 1, asnap_uoc


# =====================================================================
# 6. Live Performance Benchmark: Custom Converters (SQLite + PG 18)
# =====================================================================


def test_custom_converters_benchmark_sqlite_and_pg18(sqlite_setup, pg_setup):
    sq_uni, sq_std, _ = sqlite_setup
    pg_uni, pg_std, _, _ = pg_setup

    batch_size = 150
    for alias in (sq_std, pg_std):
        W23Document.objects.using(alias).filter(slug__startswith="bench-").delete()
        W23Document.objects.using(alias).bulk_create(
            [
                W23Document(
                    slug=f"bench-{i:04d}",
                    group=f"g{i % 5}",
                    region="US",
                    rank=i,
                    secret=f"secret-payload-{i}",
                    tagged=f"tag-{i}",
                    envelope={"idx": i, "tags": ["a", "b"]},
                    flag=(i % 2 == 0),
                    amount=Decimal("12.34") + Decimal(i),
                    blob=b"payload-bytes",
                    chained=i,
                )
                for i in range(batch_size)
            ]
        )

    try:
        warmups = 5
        iters = 20

        # SQLite sync benchmark
        def _run_sq(alias: str) -> list:
            return list(
                W23Document.objects.using(alias).filter(slug__startswith="bench-").order_by("id")
            )

        stock_sq_ref = [_doc_snapshot(d) for d in _run_sq(sq_std)]
        for _ in range(warmups):
            _run_sq(sq_std)
        t0 = time.perf_counter()
        for _ in range(iters):
            _run_sq(sq_std)
        sq_stock_ms = (time.perf_counter() - t0) * 1000.0 / iters

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            wire_sq_ref = [_doc_snapshot(d) for d in _run_sq(sq_uni)]
            for _ in range(warmups):
                _run_sq(sq_uni)
            t1 = time.perf_counter()
            for _ in range(iters):
                _run_sq(sq_uni)
            sq_wire_ms = (time.perf_counter() - t1) * 1000.0 / iters
            sq_tel = stochelo.get_wire_telemetry()

        assert wire_sq_ref == stock_sq_ref
        assert sq_tel.direct_wire_fallbacks == 0, sq_tel
        assert sq_tel.direct_wire_executions == iters + warmups + 1

        # PG 18 sync benchmark
        def _run_pg(alias: str) -> list:
            return list(
                W23Document.objects.using(alias).filter(slug__startswith="bench-").order_by("id")
            )

        stock_pg_ref = [_doc_snapshot(d) for d in _run_pg(pg_std)]
        for _ in range(warmups):
            _run_pg(pg_std)
        t2 = time.perf_counter()
        for _ in range(iters):
            _run_pg(pg_std)
        pg_stock_ms = (time.perf_counter() - t2) * 1000.0 / iters

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            wire_pg_ref = [_doc_snapshot(d) for d in _run_pg(pg_uni)]
            for _ in range(warmups):
                _run_pg(pg_uni)
            t3 = time.perf_counter()
            for _ in range(iters):
                _run_pg(pg_uni)
            pg_wire_ms = (time.perf_counter() - t3) * 1000.0 / iters
            pg_tel = stochelo.get_wire_telemetry()

        assert wire_pg_ref == stock_pg_ref
        assert pg_tel.direct_wire_fallbacks == 0, pg_tel
        assert pg_tel.direct_wire_executions == iters + warmups + 1

        # PG 18 async benchmark
        async def _bench_async(alias: str, use_alist: bool) -> tuple[float, list]:
            for _ in range(warmups + 1):
                if use_alist:
                    warm = await stochelo.alist(
                        W23Document.objects.using(alias)
                        .filter(slug__startswith="bench-")
                        .order_by("id")
                    )
                else:
                    warm = [
                        d
                        async for d in W23Document.objects.using(alias)
                        .filter(slug__startswith="bench-")
                        .order_by("id")
                    ]
            ref = [_doc_snapshot(d) for d in warm]
            ta = time.perf_counter()
            for _ in range(iters):
                if use_alist:
                    await stochelo.alist(
                        W23Document.objects.using(alias)
                        .filter(slug__startswith="bench-")
                        .order_by("id")
                    )
                else:
                    _ = [
                        d
                        async for d in W23Document.objects.using(alias)
                        .filter(slug__startswith="bench-")
                        .order_by("id")
                    ]
            return (time.perf_counter() - ta) * 1000.0 / iters, ref

        pg_async_stock_ms, pg_async_stock_ref = asyncio.run(_bench_async(pg_std, False))
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_async_wire_telemetry()
            pg_async_wire_ms, pg_async_wire_ref = asyncio.run(_bench_async(pg_uni, True))
            pg_async_tel = stochelo.get_async_wire_telemetry()

        assert pg_async_wire_ref == pg_async_stock_ref
        assert pg_async_tel.async_wire_fallbacks == 0, pg_async_tel
        assert pg_async_tel.async_wire_executions == iters + warmups + 1

        print(
            f"\n[Custom Converters Benchmark ({batch_size} rows x 7 custom fields)] "
            f"SQLite sync: stock={sq_stock_ms:.2f}ms wire={sq_wire_ms:.2f}ms ({sq_stock_ms / sq_wire_ms:.2f}x) | "
            f"PG18 sync: stock={pg_stock_ms:.2f}ms wire={pg_wire_ms:.2f}ms ({pg_stock_ms / pg_wire_ms:.2f}x) | "
            f"PG18 async: stock={pg_async_stock_ms:.2f}ms wire={pg_async_wire_ms:.2f}ms ({pg_async_stock_ms / pg_async_wire_ms:.2f}x)"
        )
    finally:
        for alias in (sq_std, pg_std):
            W23Document.objects.using(alias).filter(slug__startswith="bench-").delete()
