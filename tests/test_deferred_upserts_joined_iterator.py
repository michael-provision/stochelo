import asyncio
from contextlib import nullcontext
import datetime
from decimal import Decimal
import os
import uuid

import django
from django.conf import settings

from postgres_test_database import POSTGRES_TEST_DATABASE

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-duj-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, NotSupportedError, connections, models, transaction
from django.db.models import Count, F, FilteredRelation, Q, Value
from django.db.models.expressions import DatabaseDefault
from django.db.models.functions import Now
from django.db.models.signals import post_save, pre_save
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import pytest

import stochelo


class DujStatus(models.TextChoices):
    OPEN = "open", "Open"
    CLOSED = "closed", "Closed"


class DujPriority(models.IntegerChoices):
    LOW = 1, "Low"
    HIGH = 2, "High"


class DujActiveManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class DujCategory(models.Model):
    name = models.CharField(max_length=64)
    extra = models.CharField(max_length=64, default="cat_extra")
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_category"
        ordering = ["id"]


class DujAuthor(models.Model):
    name = models.CharField(max_length=64)
    bio = models.TextField(default="bio_default")
    category = models.ForeignKey(
        DujCategory, on_delete=models.CASCADE, null=True, related_name="authors"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_author"
        ordering = ["id"]


class DujReceipt(models.Model):
    request_id = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=128, default="")
    notes = models.TextField(default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    updated_at = models.DateTimeField(auto_now=True)
    author = models.ForeignKey(
        DujAuthor, on_delete=models.CASCADE, null=True, related_name="receipts"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_receipt"
        ordering = ["id"]


class DujPlainItem(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128, default="")
    notes = models.TextField(default="")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_plain_item"
        ordering = ["id"]


class DujDecision(models.Model):
    owner = models.ForeignKey(
        DujAuthor, on_delete=models.CASCADE, related_name="decisions"
    )
    code = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=DujStatus.choices, default=DujStatus.OPEN)
    rationale = models.TextField(default="")
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = DujActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_decision"
        ordering = ["id"]


class DujUniqueDecision(models.Model):
    owner = models.ForeignKey(
        DujAuthor, on_delete=models.CASCADE, related_name="unique_decisions"
    )
    code = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=DujStatus.choices, default=DujStatus.OPEN)
    rationale = models.TextField(default="")
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = DujActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_unique_decision"
        ordering = ["id"]


class DujDocument(models.Model):
    code = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=DujStatus.choices, default=DujStatus.OPEN)
    priority = models.IntegerField(choices=DujPriority.choices, default=DujPriority.LOW)
    note = models.TextField(default="")
    ratio = models.FloatField(default=0.0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    flag = models.BooleanField(default=False)
    day = models.DateField(null=True, default=None)
    ts = models.DateTimeField(null=True, default=None)
    tod = models.TimeField(null=True, default=None)
    uid = models.UUIDField(default=uuid.uuid4)
    ip = models.GenericIPAddressField(null=True, default=None)
    dur = models.DurationField(null=True, default=None)
    meta = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    raw = models.BinaryField(null=True, default=None)
    attachment = models.FileField(upload_to="docs/", blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(db_default=Now())
    count_def = models.IntegerField(db_default=7)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_document"
        ordering = ["id"]


class DujTag(models.Model):
    label = models.CharField(max_length=64)
    receipts = models.ManyToManyField(DujReceipt, related_name="tags")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_duj_tag"
        ordering = ["id"]


DUJ_MODELS = (
    DujCategory,
    DujAuthor,
    DujReceipt,
    DujPlainItem,
    DujDecision,
    DujUniqueDecision,
    DujDocument,
    DujTag,
)

DUJ_DROP_TABLES = (
    "stochelo_duj_tag_receipts",
    "stochelo_duj_tag",
    "stochelo_duj_document",
    "stochelo_duj_unique_decision",
    "stochelo_duj_decision",
    "stochelo_duj_plain_item",
    "stochelo_duj_receipt",
    "stochelo_duj_author",
    "stochelo_duj_category",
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
        for mdl in DUJ_MODELS:
            ed.create_model(mdl)


def _clear_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in DUJ_DROP_TABLES:
            cur.execute(f'DELETE FROM "{tbl}"')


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


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "duj_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "duj_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in DUJ_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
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
                for tbl in DUJ_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "duj_pg_unified"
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


def _run_deferred_upserts_suite(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"

    def _exercise(use_native: bool) -> dict:
        _clear_tables(alias)
        ctx = stochelo.patch_django() if use_native else nullcontext()
        with ctx:
            if use_native:
                stochelo.reset_telemetry()

            cat = DujCategory.objects.using(alias).create(name="ops", active=True)
            a1 = DujAuthor.objects.using(alias).create(name="ada", category=cat)
            a2 = DujAuthor.objects.using(alias).create(name="lin", category=cat)

            # 1) only("id").get_or_create: miss -> create (all concrete fields loaded)
            r_new, c_new = (
                DujReceipt.objects.using(alias)
                .only("id")
                .get_or_create(
                    request_id="req-1",
                    defaults={"title": "first", "notes": "n1", "amount": Decimal("12.50"), "author": a1},
                )
            )
            new_def = sorted(r_new.get_deferred_fields())

            # 2) only("id").get_or_create: hit -> only pk loaded, lazy access fetches deferred
            r_hit, c_hit = (
                DujReceipt.objects.using(alias)
                .only("id")
                .get_or_create(request_id="req-1", defaults={"title": "ignored"})
            )
            hit_def_before = sorted(r_hit.get_deferred_fields())
            hit_lazy_title = r_hit.title
            hit_lazy_notes = r_hit.notes
            hit_def_after = sorted(r_hit.get_deferred_fields())

            # 3) defer("notes").get_or_create: hit preserves defer set; only()/defer(None)/only("pk")
            r_def, c_def = (
                DujReceipt.objects.using(alias)
                .defer("notes")
                .get_or_create(request_id="req-1")
            )
            def_fields = sorted(r_def.get_deferred_fields())

            r_empty_only, c_empty_only = (
                DujReceipt.objects.using(alias).only().get_or_create(request_id="req-1")
            )
            empty_only_def = sorted(r_empty_only.get_deferred_fields())

            r_clear_def, c_clear_def = (
                DujReceipt.objects.using(alias)
                .defer("notes")
                .defer(None)
                .get_or_create(request_id="req-1")
            )
            clear_def = sorted(r_clear_def.get_deferred_fields())

            r_only_pk, c_only_pk = (
                DujReceipt.objects.using(alias).only("pk").get_or_create(request_id="req-1")
            )
            only_pk_def = sorted(r_only_pk.get_deferred_fields())

            r_def_id, c_def_id = (
                DujReceipt.objects.using(alias).defer("id").get_or_create(request_id="req-1")
            )
            def_id_def = sorted(r_def_id.get_deferred_fields())

            # 4) only("id", "name").update_or_create touching loaded field vs deferred field vs empty
            pi_new, pi_c = (
                DujPlainItem.objects.using(alias)
                .only("id", "name")
                .update_or_create(
                    code="p1",
                    create_defaults={"name": "init_n", "notes": "init_notes", "score": 5},
                    defaults={"name": "upd_n"},
                )
            )
            pi_new_def = sorted(pi_new.get_deferred_fields())

            pi_upd1, pi_c1 = (
                DujPlainItem.objects.using(alias)
                .only("id", "name")
                .update_or_create(code="p1", defaults={"name": "v2"})
            )
            pi_upd1_def = sorted(pi_upd1.get_deferred_fields())

            pi_upd2, pi_c2 = (
                DujPlainItem.objects.using(alias)
                .only("id", "name")
                .update_or_create(code="p1", defaults={"notes": "n2"})
            )
            pi_upd2_def = sorted(pi_upd2.get_deferred_fields())
            pi_upd2_notes = pi_upd2.notes

            pi_noop, pi_noop_c = (
                DujPlainItem.objects.using(alias)
                .only("id")
                .update_or_create(code="p1", defaults={})
            )
            pi_noop_def = sorted(pi_noop.get_deferred_fields())

            # 5) Deferred update_or_create on model with auto_now + DateField + FileField
            DujDocument.objects.using(alias).create(
                code="doc1",
                note="orig_note",
                day=datetime.date(2026, 3, 15),
                attachment="docs/spec.txt",
            )
            doc_uoc, doc_uoc_c = (
                DujDocument.objects.using(alias)
                .only("id")
                .update_or_create(code="doc1", defaults={"note": "new_note"})
            )
            doc_uoc_def = sorted(doc_uoc.get_deferred_fields())
            doc_uoc_state = (doc_uoc.note, doc_uoc.attachment.name, doc_uoc.day)

            # 6) Custom soft-delete manager + filter() + select_for_update() + related manager
            DujDecision.all_objects.using(alias).create(
                owner=a1,
                code="d1",
                status=DujStatus.CLOSED,
                rationale="deleted_row",
                deleted_at=timezone.now(),
            )
            d_new, d_c = (
                DujDecision.objects.using(alias)
                .only("id", "owner_id", "status")
                .filter(owner=a1)
                .get_or_create(owner=a1, code="d1", defaults={"rationale": "live_row"})
            )
            d_new_def = sorted(d_new.get_deferred_fields())

            with transaction.atomic(using=alias):
                d_hit, d_hc = (
                    DujDecision.objects.using(alias)
                    .select_for_update()
                    .only("id", "owner_id", "status")
                    .filter(owner=a1)
                    .get_or_create(owner=a1, code="d1", defaults={"rationale": "skip"})
                )
            d_hit_def = sorted(d_hit.get_deferred_fields())

            d_uoc, d_uc = (
                DujDecision.objects.using(alias)
                .defer("rationale")
                .filter(owner=a1)
                .update_or_create(owner=a1, code="d1", defaults={"status": DujStatus.CLOSED})
            )
            d_uoc_def = sorted(d_uoc.get_deferred_fields())

            rel_d, rel_dc = (
                a1.decisions.db_manager(alias)
                .only("id")
                .get_or_create(code="d1")
            )
            rel_d_cached = DujDecision._meta.get_field("owner").is_cached(rel_d)
            rel_d_def = sorted(rel_d.get_deferred_fields())

            # 7) Signals on deferred update_or_create
            sig_events: list[tuple[str, bool | None, tuple[str, ...] | None]] = []

            def _on_pre(sender, instance, update_fields=None, **kw):
                sig_events.append(
                    ("pre", None, tuple(sorted(update_fields)) if update_fields is not None else None)
                )

            def _on_post(sender, instance, created=False, update_fields=None, **kw):
                sig_events.append(
                    ("post", created, tuple(sorted(update_fields)) if update_fields is not None else None)
                )

            pre_save.connect(_on_pre, sender=DujPlainItem)
            post_save.connect(_on_post, sender=DujPlainItem)
            try:
                sig_obj, sig_c = (
                    DujPlainItem.objects.using(alias)
                    .only("id")
                    .update_or_create(code="p1", defaults={"score": 99})
                )
                sig_def = sorted(sig_obj.get_deferred_fields())
            finally:
                pre_save.disconnect(_on_pre, sender=DujPlainItem)
                post_save.disconnect(_on_post, sender=DujPlainItem)

            # 8) IntegrityError race retry on deferred get_or_create & update_or_create
            # Soft-deleted unique row causes IntegrityError on insert; race retry on live lookup
            DujUniqueDecision.all_objects.using(alias).create(
                owner=a1,
                code="race_hidden",
                status=DujStatus.OPEN,
                rationale="hidden",
                deleted_at=timezone.now(),
            )
            with pytest.raises(IntegrityError):
                DujUniqueDecision.objects.using(alias).only("id").get_or_create(
                    owner=a1, code="race_hidden"
                )

            # Simulate concurrent insert in `_extract_model_params` (after initial SELECT misses
            # and before inner `transaction.atomic()` savepoint so savepoint rollback keeps it).
            race_fired = {"goc": False, "uoc": False}
            orig_extract = models.QuerySet._extract_model_params

            def _extract_with_race(qs_self, defs, **kw):
                code_val = kw.get("code")
                if code_val == "race_goc" and not race_fired["goc"]:
                    race_fired["goc"] = True
                    with connections[alias].cursor() as cur:
                        cur.execute(
                            'INSERT INTO "stochelo_duj_unique_decision" '
                            '("owner_id", "code", "status", "rationale", "deleted_at") '
                            "VALUES (%s, %s, %s, %s, NULL)",
                            (a2.pk, "race_goc", DujStatus.OPEN, "from_peer"),
                        )
                elif code_val == "race_uoc" and not race_fired["uoc"]:
                    race_fired["uoc"] = True
                    with connections[alias].cursor() as cur:
                        cur.execute(
                            'INSERT INTO "stochelo_duj_unique_decision" '
                            '("owner_id", "code", "status", "rationale", "deleted_at") '
                            "VALUES (%s, %s, %s, %s, NULL)",
                            (a2.pk, "race_uoc", DujStatus.OPEN, "from_peer"),
                        )
                return orig_extract(qs_self, defs, **kw)

            models.QuerySet._extract_model_params = _extract_with_race
            try:
                race_goc_obj, race_goc_c = (
                    DujUniqueDecision.objects.using(alias)
                    .only("id", "status")
                    .get_or_create(owner=a2, code="race_goc", defaults={"rationale": "mine"})
                )
                race_goc_def = sorted(race_goc_obj.get_deferred_fields())
                race_goc_rat = race_goc_obj.rationale

                race_uoc_obj, race_uoc_c = (
                    DujUniqueDecision.objects.using(alias)
                    .only("id", "status")
                    .update_or_create(
                        owner=a2,
                        code="race_uoc",
                        create_defaults={"rationale": "mine"},
                        defaults={"status": DujStatus.CLOSED},
                    )
                )
                race_uoc_def = sorted(race_uoc_obj.get_deferred_fields())
                race_uoc_state = (race_uoc_obj.status, race_uoc_obj.rationale)
            finally:
                models.QuerySet._extract_model_params = orig_extract

            if use_native:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"

            # 9) Error & relation-defer safety guards (match Django exceptions identically)
            with pytest.raises(FieldDoesNotExist):
                DujReceipt.objects.using(alias).defer("pk").get_or_create(request_id="req-1")
            with pytest.raises(FieldDoesNotExist):
                DujReceipt.objects.using(alias).defer("pk").update_or_create(
                    request_id="req-1", defaults={"title": "x"}
                )
            with pytest.raises(FieldDoesNotExist):
                DujReceipt.objects.using(alias).only("nonexistent_col").get_or_create(
                    request_id="req-1"
                )
            rel_only_obj, rel_only_c = (
                DujReceipt.objects.using(alias)
                .only("author__name")
                .get_or_create(request_id="req-1")
            )
            rel_only_def = sorted(rel_only_obj.get_deferred_fields())

        return {
            "new": (c_new, new_def),
            "hit": (c_hit, hit_def_before, hit_lazy_title, hit_lazy_notes, hit_def_after),
            "def": (c_def, def_fields),
            "empty_only": (c_empty_only, empty_only_def),
            "clear_def": (c_clear_def, clear_def),
            "only_pk": (c_only_pk, only_pk_def),
            "def_id": (c_def_id, def_id_def),
            "pi_new": (pi_c, pi_new_def),
            "pi_upd1": (pi_c1, pi_upd1_def, pi_upd1.name),
            "pi_upd2": (pi_c2, pi_upd2_def, pi_upd2_notes),
            "pi_noop": (pi_noop_c, pi_noop_def),
            "doc_uoc": (doc_uoc_c, doc_uoc_def, doc_uoc_state),
            "soft_new": (d_c, d_new_def),
            "soft_hit": (d_hc, d_hit_def),
            "soft_uoc": (d_uc, d_uoc_def, d_uoc.status),
            "rel_d": (rel_dc, rel_d_cached, rel_d_def),
            "sig": (sig_c, sig_def, sig_events),
            "race_goc": (race_goc_c, race_goc_def, race_goc_rat),
            "race_uoc": (race_uoc_c, race_uoc_def, race_uoc_state),
            "rel_only": (rel_only_c, rel_only_def),
        }

    stock = _exercise(False)
    native = _exercise(True)
    assert native == stock

    # PG-only: select_for_update() + only() outside transaction raises TransactionManagementError
    if is_pg:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(TransactionManagementError):
                DujReceipt.objects.using(alias).select_for_update().only("id").get_or_create(
                    request_id="req-1"
                )
            assert stochelo.get_telemetry().fallback_executions == 0


def _run_deferred_save_and_values_suite(alias: str) -> None:
    def _exercise(use_native: bool) -> dict:
        _clear_tables(alias)
        ctx = stochelo.patch_django() if use_native else nullcontext()
        with ctx:
            if use_native:
                stochelo.reset_telemetry()

            cat = DujCategory.objects.using(alias).create(name="cat_save", active=True)
            auth = DujAuthor.objects.using(alias).create(name="auth_save", category=cat)
            r = DujReceipt.objects.using(alias).create(
                request_id="sv-1",
                title="orig_title",
                notes="secret_notes",
                amount=Decimal("50.00"),
                author=auth,
            )
            orig_updated_at = r.updated_at

            # 1) Deferred instance save() with subset loaded: only loaded fields updated;
            #    deferred notes, amount, and deferred auto_now updated_at untouched in DB!
            sig_log: list[tuple[str, tuple[str, ...] | None]] = []

            def _on_pre(sender, instance, update_fields=None, **kw):
                sig_log.append(
                    ("pre", tuple(sorted(update_fields)) if update_fields is not None else None)
                )

            def _on_post(sender, instance, created=False, update_fields=None, **kw):
                sig_log.append(
                    ("post", tuple(sorted(update_fields)) if update_fields is not None else None)
                )

            pre_save.connect(_on_pre, sender=DujReceipt)
            post_save.connect(_on_post, sender=DujReceipt)
            try:
                d_partial = DujReceipt.objects.using(alias).only("id", "title").get(pk=r.pk)
                d_partial.title = "updated_title"
                d_partial.save(using=alias)
                partial_def_after = sorted(d_partial.get_deferred_fields())
                r_after_partial = DujReceipt.objects.using(alias).get(pk=r.pk)
                partial_db_ok = (
                    r_after_partial.title == "updated_title"
                    and r_after_partial.notes == "secret_notes"
                    and r_after_partial.amount == Decimal("50.00")
                    and r_after_partial.updated_at == orig_updated_at
                )

                # 2) Deferred instance save() when ONLY pk is loaded: loads deferred natively,
                #    does not clobber DB columns, updates auto_now!
                d_pk_only = DujReceipt.objects.using(alias).only("id").get(pk=r.pk)
                d_pk_only.save(using=alias)
                pk_only_def_after = sorted(d_pk_only.get_deferred_fields())
                r_after_pk_only = DujReceipt.objects.using(alias).get(pk=r.pk)
                pk_only_db_ok = (
                    r_after_pk_only.title == "updated_title"
                    and r_after_pk_only.notes == "secret_notes"
                    and r_after_pk_only.amount == Decimal("50.00")
                )

                # 3) Deferred instance save() with explicit update_fields targeting a deferred field
                d_explicit = DujReceipt.objects.using(alias).only("id").get(pk=r.pk)
                d_explicit.save(using=alias, update_fields=["notes"])
                explicit_def_after = sorted(d_explicit.get_deferred_fields())

                # 4) Empty update_fields=[] is a strict no-op (no SQL, no signals)
                with CaptureQueriesContext(connections[alias]) as empty_ctx:
                    r_after_pk_only.save(using=alias, update_fields=[])
                empty_uf_queries = len(empty_ctx)
            finally:
                pre_save.disconnect(_on_pre, sender=DujReceipt)
                post_save.disconnect(_on_post, sender=DujReceipt)

            # 5) Rich scalar value coercions across save(), bulk_update(), and bulk_create()
            u1 = uuid.UUID("11111111-2222-3333-4444-555555555555")
            doc = DujDocument(
                code="rich-1",
                status=DujStatus.OPEN,
                priority=DujPriority.HIGH,
                note=u1,
                ratio=Decimal("2.25"),
                amount="123.45",
                flag=1,
                day=datetime.date(2026, 6, 1),
                ts=datetime.datetime(2026, 6, 1, 9, 30, tzinfo=datetime.timezone.utc),
                tod=datetime.time(9, 30),
                uid=str(u1),
                ip="10.0.0.42",
                dur=datetime.timedelta(minutes=5),
                meta={"date": datetime.date(2026, 6, 1), "dec": Decimal("3.5")},
                raw=b"\x01\x02\x03",
                attachment="docs/one.txt",
            )
            doc.save(using=alias)
            doc_loaded = DujDocument.objects.using(alias).get(pk=doc.pk)
            _ = doc_loaded.attachment  # access FieldFile descriptor before save()
            doc_loaded.amount = DujPriority.HIGH
            doc_loaded.ratio = "4.5"
            doc_loaded.note = DujPriority.LOW
            doc_loaded.flag = 0
            doc_loaded.count_def = DujDocument._meta.get_field("count_def").get_default()
            assert isinstance(doc_loaded.count_def, DatabaseDefault)
            doc_loaded.save(using=alias)
            doc_re = DujDocument.objects.using(alias).get(pk=doc.pk)

            # bulk_create with rich coercions + DatabaseDefault(Now())
            bc_objs = DujDocument.objects.using(alias).bulk_create(
                [
                    DujDocument(
                        code="bc-1",
                        status=DujStatus.CLOSED,
                        priority=DujPriority.LOW,
                        note=DujPriority.HIGH,
                        ratio=Decimal("1.5"),
                        amount=DujPriority.HIGH,
                        flag=1,
                        attachment="docs/bc1.txt",
                    ),
                    DujDocument(
                        code="bc-2",
                        status=DujStatus.OPEN,
                        priority=DujPriority.HIGH,
                        note="bc2",
                        ratio="3.25",
                        amount="9.99",
                        flag=0,
                        attachment="docs/bc2.txt",
                    ),
                ]
            )
            # bulk_update on deferred objects + rich coercions
            bc_def = list(
                DujDocument.objects.using(alias)
                .filter(code__in=["bc-1", "bc-2"])
                .only("id")
                .order_by("code")
            )
            bc_def[0].ratio = Decimal("7.5")
            bc_def[1].ratio = "8.5"
            bu_count = DujDocument.objects.using(alias).bulk_update(bc_def, ["note", "ratio"])
            bc_snapshot = list(
                DujDocument.objects.using(alias)
                .filter(code__in=["bc-1", "bc-2"])
                .order_by("code")
                .values_list("code", "note", "ratio", "amount", "flag")
            )

            if use_native:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"

            # 6) Expression values on Model.save() (F() and Value()) keep exact Django parity
            r_expr = DujReceipt.objects.using(alias).get(pk=r.pk)
            r_expr.amount = F("amount") + Decimal("15.00")
            r_expr.save(using=alias, update_fields=["amount"])
            expr_amount_after = (r_expr.amount, DujReceipt.objects.using(alias).get(pk=r.pk).amount)

            r_val = DujReceipt.objects.using(alias).get(pk=r.pk)
            r_val.title = Value("from_value_expr")
            r_val.save(using=alias, update_fields=["title"])
            val_title_after = (r_val.title, DujReceipt.objects.using(alias).get(pk=r.pk).title)

        return {
            "sig_log": sig_log,
            "partial": (partial_def_after, partial_db_ok),
            "pk_only": (pk_only_def_after, pk_only_db_ok),
            "explicit": explicit_def_after,
            "empty_uf_queries": empty_uf_queries,
            "doc_re": (
                doc_re.status,
                doc_re.priority,
                doc_re.note,
                doc_re.ratio,
                doc_re.amount,
                doc_re.flag,
                doc_re.day,
                doc_re.ts,
                doc_re.tod,
                doc_re.uid,
                doc_re.ip,
                doc_re.dur,
                doc_re.meta,
                bytes(doc_re.raw) if doc_re.raw is not None else None,
                doc_re.attachment.name,
                doc_re.count_def,
                isinstance(doc_re.created_at, datetime.datetime),
            ),
            "bc_len": len(bc_objs),
            "bu_count": bu_count,
            "bc_snapshot": bc_snapshot,
            "expr_amount": expr_amount_after,
            "val_title": val_title_after,
        }

    stock = _exercise(False)
    native = _exercise(True)
    assert native == stock


def _run_joined_iterator_suite(alias: str) -> None:
    conn = connections[alias]
    is_pg = conn.vendor == "postgresql"

    def _exercise(use_native: bool) -> dict:
        _clear_tables(alias)
        ctx = stochelo.patch_django() if use_native else nullcontext()
        with ctx:
            c1 = DujCategory.objects.using(alias).create(name="alpha", extra="ea", active=True)
            c2 = DujCategory.objects.using(alias).create(name="beta", extra="eb", active=False)
            a1 = DujAuthor.objects.using(alias).create(name="alice", bio="b1", category=c1)
            a2 = DujAuthor.objects.using(alias).create(name="bob", bio="b2", category=c1)
            a3 = DujAuthor.objects.using(alias).create(name="cara", bio="b3", category=c2)
            r1 = DujReceipt.objects.using(alias).create(
                request_id="i1", title="T1", notes="N1", amount=Decimal("10.00"), author=a1
            )
            r2 = DujReceipt.objects.using(alias).create(
                request_id="i2", title="T2", notes="N2", amount=Decimal("25.00"), author=a1
            )
            r3 = DujReceipt.objects.using(alias).create(
                request_id="i3", title="T3", notes="N3", amount=Decimal("30.00"), author=a2
            )
            r4 = DujReceipt.objects.using(alias).create(
                request_id="i4", title="T4", notes="N4", amount=Decimal("5.00"), author=a3
            )
            t_urg = DujTag.objects.using(alias).create(label="urgent")
            t_vip = DujTag.objects.using(alias).create(label="vip")
            t_urg.receipts.add(r1, r2, r3)
            t_vip.receipts.add(r2, r3)

            if use_native:
                stochelo.reset_telemetry()

            # 1) Forward FK and multi-hop FK filter iterators across chunk sizes
            fwd_fk = [
                (r.request_id, r.title)
                for r in DujReceipt.objects.using(alias)
                .filter(author__name="alice")
                .order_by("id")
                .iterator(chunk_size=1)
            ]
            mh_fk = [
                r.request_id
                for r in DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .iterator(chunk_size=2)
            ]
            mh_fk_none = [
                r.request_id
                for r in DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .iterator(chunk_size=None)
            ]

            # 2) Reverse FK and M2M filter iterators with distinct()
            rev_fk_dist = [
                c.name
                for c in DujCategory.objects.using(alias)
                .filter(authors__receipts__amount__gte=Decimal("20.00"))
                .distinct()
                .order_by("id")
                .iterator(chunk_size=1)
            ]
            m2m_dist = [
                r.request_id
                for r in DujReceipt.objects.using(alias)
                .filter(tags__label__in=["urgent", "vip"])
                .distinct()
                .order_by("id")
                .iterator(chunk_size=2)
            ]

            # 3) FilteredRelation + filter iterator
            fr_rows = [
                a.name
                for a in DujAuthor.objects.using(alias)
                .annotate(
                    hi=FilteredRelation("receipts", condition=Q(receipts__amount__gte=Decimal("25.00")))
                )
                .filter(hi__isnull=False)
                .order_by("id")
                .iterator(chunk_size=1)
            ]

            # 4) select_related() (single-hop and multi-hop) with 0 extra queries on access
            sr_items = list(
                DujReceipt.objects.using(alias)
                .select_related("author__category")
                .filter(author__category__active=True)
                .order_by("id")
                .iterator(chunk_size=2)
            )
            with CaptureQueriesContext(conn) as sr_access_ctx:
                sr_out = [(r.request_id, r.author.name, r.author.category.name) for r in sr_items]
            assert len(sr_access_ctx) == 0

            # 5) annotate() and alias() iterators
            ann_out = [
                (a.name, a.rc)
                for a in DujAuthor.objects.using(alias)
                .annotate(rc=Count("receipts"))
                .order_by("id")
                .iterator(chunk_size=2)
            ]
            alias_out = [
                r.request_id
                for r in DujReceipt.objects.using(alias)
                .alias(doubled=F("amount") * 2)
                .filter(doubled__gte=Decimal("50.00"))
                .order_by("id")
                .iterator(chunk_size=1)
            ]

            # 6) only() / defer() + single-hop & multi-hop select_related() iterators
            def_single = list(
                DujReceipt.objects.using(alias)
                .select_related("author")
                .only("id", "title", "author__name")
                .order_by("id")
                .iterator(chunk_size=2)
            )
            def_single_out = [
                (
                    r.title,
                    sorted(r.get_deferred_fields()),
                    r.author.name,
                    sorted(r.author.get_deferred_fields()),
                )
                for r in def_single
            ]

            def_mh = list(
                DujReceipt.objects.using(alias)
                .select_related("author__category")
                .only("id", "title", "author__category__name")
                .order_by("id")
                .iterator(chunk_size=2)
            )
            def_mh_out = [
                (
                    r.title,
                    sorted(r.get_deferred_fields()),
                    sorted(r.author.get_deferred_fields()),
                    r.author.category.name,
                    sorted(r.author.category.get_deferred_fields()),
                )
                for r in def_mh
            ]

            def_mh_full = list(
                DujReceipt.objects.using(alias)
                .select_related("author__category")
                .only("id", "author")
                .order_by("id")
                .iterator(chunk_size=2)
            )
            def_mh_full_out = [
                (
                    sorted(r.get_deferred_fields()),
                    sorted(r.author.get_deferred_fields()),
                    sorted(r.author.category.get_deferred_fields()),
                )
                for r in def_mh_full
            ]

            def_mh_defer = list(
                DujReceipt.objects.using(alias)
                .select_related("author__category")
                .defer("notes", "author__category__extra")
                .order_by("id")
                .iterator(chunk_size=2)
            )
            def_mh_defer_out = [
                (
                    sorted(r.get_deferred_fields()),
                    sorted(r.author.get_deferred_fields()),
                    sorted(r.author.category.get_deferred_fields()),
                )
                for r in def_mh_defer
            ]

            # 7) values(), values_list(), flat=True, named=True with joins
            vals_out = list(
                DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .values("request_id", "author__name", "author__category__name")
                .iterator(chunk_size=2)
            )
            vlist_out = list(
                DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .values_list("request_id", "author__name")
                .iterator(chunk_size=2)
            )
            vflat_out = list(
                DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .values_list("author__name", flat=True)
                .iterator(chunk_size=2)
            )
            vnamed_out = [
                (row.request_id, row.title)
                for row in DujReceipt.objects.using(alias)
                .filter(author__category__active=True)
                .order_by("id")
                .values_list("request_id", "title", named=True)
                .iterator(chunk_size=2)
            ]

            # 8) Chunked prefetch_related() + joined filter (autocommit and inside atomic())
            pf_items = list(
                DujAuthor.objects.using(alias)
                .filter(category__active=True)
                .prefetch_related("receipts")
                .order_by("id")
                .iterator(chunk_size=1)
            )
            with CaptureQueriesContext(conn) as pf_access_ctx:
                pf_out = [(a.name, [x.request_id for x in a.receipts.all()]) for a in pf_items]
            assert len(pf_access_ctx) == 0

            with transaction.atomic(using=alias):
                pf_tx_items = list(
                    DujAuthor.objects.using(alias)
                    .prefetch_related("receipts")
                    .order_by("id")
                    .iterator(chunk_size=2)
                )
                with CaptureQueriesContext(conn) as pf_tx_ctx:
                    pf_tx_out = [(a.name, [x.request_id for x in a.receipts.all()]) for a in pf_tx_items]
                assert len(pf_tx_ctx) == 0

            # 9) Empty short-circuits (including empty DISTINCT ON and empty select_for_update)
            empty_none = list(DujReceipt.objects.using(alias).none().iterator(chunk_size=2))
            empty_in = list(DujReceipt.objects.using(alias).filter(pk__in=[]).iterator(chunk_size=2))
            empty_do = list(
                DujReceipt.objects.using(alias)
                .none()
                .order_by("title")
                .distinct("title")
                .iterator(chunk_size=2)
            )
            empty_sfu = list(
                DujReceipt.objects.using(alias)
                .none()
                .select_for_update()
                .iterator(chunk_size=2)
            )

            # 10) Early termination / explicit close inside atomic() leaves connection usable
            with transaction.atomic(using=alias):
                it_early = DujReceipt.objects.using(alias).order_by("id").iterator(chunk_size=1)
                first_early = next(it_early).request_id
                it_early.close()
                after_early_count = DujReceipt.objects.using(alias).count()

            # 11) Backend-specific DISTINCT ON & lazy select_for_update
            distinct_on_out = None
            sfu_lazy_out = None
            if is_pg:
                distinct_on_out = [
                    (r.author.name, r.request_id)
                    for r in DujReceipt.objects.using(alias)
                    .select_related("author")
                    .order_by("author_id", "id")
                    .distinct("author_id")
                    .iterator(chunk_size=1)
                ]
                # Iterator created outside tx, consumed inside atomic() succeeds lazily
                it_sfu = (
                    DujReceipt.objects.using(alias)
                    .select_for_update()
                    .order_by("id")
                    .iterator(chunk_size=2)
                )
                with transaction.atomic(using=alias):
                    sfu_lazy_out = [r.request_id for r in it_sfu]

                # Consumed outside tx raises TransactionManagementError
                it_sfu_err = (
                    DujReceipt.objects.using(alias)
                    .select_for_update()
                    .order_by("id")
                    .iterator(chunk_size=2)
                )
                with pytest.raises(TransactionManagementError):
                    list(it_sfu_err)
            else:
                # SQLite: DISTINCT ON raises NotSupportedError lazily on iteration, not creation
                it_do_err = (
                    DujReceipt.objects.using(alias)
                    .order_by("title")
                    .distinct("title")
                    .iterator(chunk_size=1)
                )
                with pytest.raises(NotSupportedError):
                    list(it_do_err)

            # 12) Validation errors match Django eagerly
            with pytest.raises(ValueError):
                DujReceipt.objects.using(alias).iterator(chunk_size=0)
            with pytest.raises(ValueError):
                DujReceipt.objects.using(alias).iterator(chunk_size=-3)
            with pytest.raises(ValueError):
                DujAuthor.objects.using(alias).prefetch_related("receipts").iterator(chunk_size=None)

            if use_native:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"

            # 13) Safe fallback error parity (defer("pk"), select_related + only conflict)
            with pytest.raises(FieldDoesNotExist):
                list(DujReceipt.objects.using(alias).defer("pk").iterator(chunk_size=1))
            with pytest.raises(FieldError):
                list(
                    DujReceipt.objects.using(alias)
                    .select_related("author__category")
                    .only("id", "author__name")
                    .iterator(chunk_size=1)
                )

        return {
            "fwd_fk": fwd_fk,
            "mh_fk": mh_fk,
            "mh_fk_none": mh_fk_none,
            "rev_fk_dist": rev_fk_dist,
            "m2m_dist": m2m_dist,
            "fr_rows": fr_rows,
            "sr_out": sr_out,
            "ann_out": ann_out,
            "alias_out": alias_out,
            "def_single_out": def_single_out,
            "def_mh_out": def_mh_out,
            "def_mh_full_out": def_mh_full_out,
            "def_mh_defer_out": def_mh_defer_out,
            "vals_out": vals_out,
            "vlist_out": vlist_out,
            "vflat_out": vflat_out,
            "vnamed_out": vnamed_out,
            "pf_out": pf_out,
            "pf_tx_out": pf_tx_out,
            "empties": (empty_none, empty_in, empty_do, empty_sfu),
            "early": (first_early, after_early_count),
            "distinct_on_out": distinct_on_out,
            "sfu_lazy_out": sfu_lazy_out,
        }

    stock = _exercise(False)
    native = _exercise(True)
    assert native == stock


def test_duj_deferred_upserts_sqlite(sqlite_db):
    _run_deferred_upserts_suite(sqlite_db)


def test_duj_deferred_upserts_sqlite_unified(sqlite_unified_db):
    _run_deferred_upserts_suite(sqlite_unified_db)


@pytest.mark.parametrize("field", ["raw", "ip", "meta"])
@pytest.mark.parametrize("explicit", [False, True])
def test_async_field_subqueries_read_pending_values(pg_db, pg_unified_db, field, explicit):
    _clear_tables(pg_db)
    docs = DujDocument.objects.using(pg_db)
    docs.create(code="first", raw=b"a\x00", ip="2001:db8::1", meta={"slot": 1})
    docs.create(code="other", raw=b"b\x00", ip="192.0.2.1", meta={"slot": 2})

    async def update():
        async with stochelo.aatomic(using=pg_unified_db):
            rows = DujDocument.objects.using(pg_unified_db)
            await rows.filter(code="first").aupdate(note="pending")
            keys = rows.filter(note="pending").values(field)
            if explicit:
                keys = models.Subquery(keys)
            selected = rows.filter(**{f"{field}__in": keys})
            assert [row.code async for row in selected] == ["first"]
            assert await selected.aupdate(flag=True) == 1

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(update())
    assert list(docs.filter(flag=True).values_list("code", flat=True)) == ["first"]


def test_duj_deferred_upserts_postgres(pg_db):
    _run_deferred_upserts_suite(pg_db)


def test_duj_deferred_upserts_postgres_unified(pg_unified_db):
    _run_deferred_upserts_suite(pg_unified_db)


def test_duj_deferred_save_and_values_sqlite(sqlite_db):
    _run_deferred_save_and_values_suite(sqlite_db)


def test_duj_deferred_save_and_values_sqlite_unified(sqlite_unified_db):
    _run_deferred_save_and_values_suite(sqlite_unified_db)


def test_duj_deferred_save_and_values_postgres(pg_db):
    _run_deferred_save_and_values_suite(pg_db)


def test_duj_deferred_save_and_values_postgres_unified(pg_unified_db):
    _run_deferred_save_and_values_suite(pg_unified_db)


@pytest.mark.parametrize("fixture", ["pg_db", "pg_unified_db"])
@pytest.mark.parametrize("shared", [False, True])
def test_iterator_uses_the_consuming_transaction(request, fixture, shared):
    from concurrent.futures import ThreadPoolExecutor

    alias = request.getfixturevalue(fixture)
    items = DujPlainItem.objects.using(alias)
    item = items.create(code=uuid.uuid4().hex, score=1)

    def consume(stream):
        try:
            with transaction.atomic(using=alias):
                items.filter(pk=item.pk).update(score=2)
                scores = [row.score for row in stream]
                transaction.set_rollback(True, using=alias)
                return scores
        finally:
            connections[alias].close()

    with stochelo.patch_django(), stochelo.direct_driver(), ThreadPoolExecutor(max_workers=1) as worker:
        rows = items.filter(pk=item.pk)
        conn = connections[alias]
        if shared:
            conn.inc_thread_sharing()
        try:
            for query in (rows, rows.select_for_update()):
                stream = query.iterator(chunk_size=1)
                assert worker.submit(consume, stream).result() == [2]
                assert rows.get().score == 1
        finally:
            if shared:
                conn.dec_thread_sharing()


@pytest.mark.parametrize("disable", [False, True])
def test_pending_iterator_respects_patch_lifetime(pg_unified_db, disable):
    items = DujPlainItem.objects.using(pg_unified_db)
    item = items.create(code=uuid.uuid4().hex, score=1)
    with stochelo.patch_django():
        stream = items.filter(pk=item.pk).values_list("score", flat=True).iterator()
        if disable:
            try:
                stochelo.set_enabled(False)
                stochelo.reset_telemetry()
                assert list(stream) == [1]
                assert stochelo.get_telemetry().native_executions == 0
            finally:
                stochelo.set_enabled(True)
            return
    assert list(stream) == [1]


def test_duj_joined_iterator_sqlite(sqlite_db):
    _run_joined_iterator_suite(sqlite_db)


def test_duj_joined_iterator_sqlite_unified(sqlite_unified_db):
    _run_joined_iterator_suite(sqlite_unified_db)


def test_duj_joined_iterator_postgres(pg_db):
    _run_joined_iterator_suite(pg_db)


def test_duj_joined_iterator_postgres_unified(pg_unified_db):
    _run_joined_iterator_suite(pg_unified_db)
