import logging
import os
import subprocess
import sys
import tempfile
import threading
from unittest import mock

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

from django.db import connection, connections, models
from django.db.models import Avg, Count, F, Max, Min, Prefetch, Sum, Value
import pytest

import stochelo
from stochelo import patch as stochelo_patch
from stochelo.apps import StocheloConfig, apply_stochelo_settings, parse_stochelo_settings
from stochelo.shadow import ShadowMismatchError, normalize_result


class ProdAuthor(models.Model):
    name = models.CharField(max_length=100)
    country = models.CharField(max_length=50, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_prod_author"
        ordering = ["id"]


class ProdProfile(models.Model):
    author = models.OneToOneField(ProdAuthor, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=200)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_prod_profile"
        ordering = ["id"]


class ProdBook(models.Model):
    title = models.CharField(max_length=120)
    author = models.ForeignKey(ProdAuthor, on_delete=models.CASCADE, null=True, related_name="books")
    pages = models.IntegerField(null=True)
    rating = models.FloatField(null=True)
    published = models.BooleanField(default=True)
    summary = models.TextField(default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_prod_book"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_tables():
    with connection.schema_editor() as editor:
        for model in (ProdAuthor, ProdProfile, ProdBook):
            editor.create_model(model)

    a1 = ProdAuthor.objects.create(name="Django", country="BE")
    a2 = ProdAuthor.objects.create(name="Stochelo", country="NL")
    a3 = ProdAuthor.objects.create(name="Bireli", country=None)

    ProdProfile.objects.create(author=a1, bio="Pioneer")
    ProdProfile.objects.create(author=a2, bio="Virtuoso")

    ProdBook.objects.bulk_create(
        [
            ProdBook(title="Minor Swing", author=a1, pages=120, rating=4.8, published=True, summary="Classic"),
            ProdBook(title="Nuages", author=a1, pages=200, rating=4.9, published=True, summary="Ballad"),
            ProdBook(title="For Sephora", author=a2, pages=180, rating=5.0, published=True, summary="Tribute"),
            ProdBook(title="Draft Notes", author=a3, pages=None, rating=None, published=False, summary="WIP"),
            ProdBook(title="Orphan Chart", author=None, pages=90, rating=4.2, published=True, summary="Solo"),
        ]
    )
    yield
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)


@pytest.fixture(autouse=True)
def clean_state():
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)
    stochelo.reset_shadow_telemetry()
    stochelo.reset_telemetry()
    yield
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)
    stochelo.reset_shadow_telemetry()
    stochelo.reset_telemetry()


def test_appconfig_attributes_and_settings_validation():
    assert StocheloConfig.name == "stochelo"
    assert StocheloConfig.default is True

    defaults = parse_stochelo_settings({})
    assert defaults == {
        "ENABLED": True,
        "DIRECT_DRIVER": False,
        "SHADOW_SAMPLE_RATE": 0.0,
        "SHADOW_ON_MISMATCH": "log",
        "SHADOW_RETURN_NATIVE": False,
        "TELEMETRY_HOOK": None,
        "ASYNC_POOL_MAX_SIZE": 16,
        "ASYNC_POOL_IDLE_TIMEOUT": 300.0,
        "ASYNC_POOL_MAX_LIFETIME": 3600.0,
        "ASYNC_POOL_ACQUIRE_TIMEOUT": 30.0,
        "FAIL_OPEN": False,
        "FAIL_OPEN_THRESHOLD": 10,
        "FAIL_OPEN_COOLDOWN": 60.0,
        "ACCELERATE_MIGRATIONS": True,
        "ACCELERATE_POST_MIGRATE": True,
        "PG_MAX_PREPARED_STATEMENTS": 256,
    }

    assert parse_stochelo_settings(None) == defaults

    for bad_rate in (-0.01, -1, 1.01, 2.0, float("nan"), float("inf"), float("-inf"), True, False, "0.5"):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"SHADOW_SAMPLE_RATE": bad_rate})
        with pytest.raises(ValueError):
            stochelo.enable_shadow_check(sample_rate=bad_rate)

    for bad_handler in ("ignore", "warn", 42, None):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"SHADOW_ON_MISMATCH": bad_handler})
        with pytest.raises(ValueError):
            stochelo.enable_shadow_check(on_mismatch=bad_handler)

    with pytest.raises(ValueError):
        parse_stochelo_settings({"ENABLED": "yes"})
    with pytest.raises(ValueError):
        parse_stochelo_settings({"DIRECT_DRIVER": 1})
    with pytest.raises(ValueError):
        parse_stochelo_settings({"SHADOW_RETURN_NATIVE": "no"})
    with pytest.raises(ValueError):
        parse_stochelo_settings({"TELEMETRY_HOOK": "not_callable"})
    with pytest.raises(ValueError):
        parse_stochelo_settings({"UNKNOWN_OPTION": True})
    with pytest.raises(ValueError):
        parse_stochelo_settings(["not", "a", "mapping"])


def test_apply_stochelo_settings_and_telemetry_hook():
    events: list[dict] = []

    with stochelo.patch_django():
        apply_stochelo_settings(
            {
                "ENABLED": True,
                "DIRECT_DRIVER": True,
                "SHADOW_SAMPLE_RATE": 1.0,
                "SHADOW_ON_MISMATCH": "raise",
                "SHADOW_RETURN_NATIVE": False,
                "TELEMETRY_HOOK": events.append,
            }
        )
        assert stochelo.is_installed()
        assert stochelo.is_direct_driver_enabled()
        assert stochelo.is_shadow_enabled()

        assert ProdBook.objects.filter(published=True).count() == 4
        shadow_events = [e for e in events if e.get("event") == "shadow_check"]
        assert len(shadow_events) == 1
        assert shadow_events[0]["operation"] == "count"
        assert shadow_events[0]["matched"] is True
        assert shadow_events[0]["return_native"] is False

        apply_stochelo_settings({"ENABLED": True, "SHADOW_SAMPLE_RATE": 0.0})
        assert not stochelo.is_shadow_enabled()
        assert not stochelo.is_direct_driver_enabled()

        apply_stochelo_settings({"ENABLED": False})
        assert not stochelo.is_shadow_enabled()
        assert not stochelo.is_direct_driver_enabled()


def test_postgresql_backend_reports_missing_driver():
    code = """
import sys
sys.modules["psycopg"] = None
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.utils import load_backend

settings.configure()
load_backend("stochelo.backends.sqlite3")
try:
    load_backend("stochelo.backends.postgresql")
except ImproperlyConfigured as exc:
    print(exc)
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "stochelo[postgresql]" in proc.stdout
    assert "libpq" in proc.stdout
    assert "psycopg>=3.1.12,<4" in proc.stdout


def test_django_installed_apps_autowires_stochelo_config():
    code = """
import json
import django
from django.conf import settings

events = []
settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes", "stochelo"],
    STOCHELO={
        "ENABLED": True,
        "DIRECT_DRIVER": True,
        "SHADOW_SAMPLE_RATE": 0.5,
        "SHADOW_ON_MISMATCH": "raise",
        "SHADOW_RETURN_NATIVE": False,
        "TELEMETRY_HOOK": events.append,
    },
    USE_TZ=False,
)
django.setup()
import stochelo
print(json.dumps({
    "installed": stochelo.is_installed(),
    "direct_driver": stochelo.is_direct_driver_enabled(),
    "shadow": stochelo.is_shadow_enabled(),
    "hook_set": stochelo.get_telemetry_hook() is not None,
}))
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    data = eval(proc.stdout.strip().replace("true", "True").replace("false", "False"))
    assert data == {
        "installed": True,
        "direct_driver": True,
        "shadow": True,
        "hook_set": True,
    }


def test_django_installed_apps_respects_enabled_false():
    code = """
import json
import django
from django.conf import settings

settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes", "stochelo"],
    STOCHELO={"ENABLED": False, "DIRECT_DRIVER": True, "SHADOW_SAMPLE_RATE": 1.0},
    USE_TZ=False,
)
django.setup()
import stochelo
print(json.dumps({
    "installed": stochelo.is_installed(),
    "direct_driver": stochelo.is_direct_driver_enabled(),
    "shadow": stochelo.is_shadow_enabled(),
}))
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    data = eval(proc.stdout.strip().replace("true", "True").replace("false", "False"))
    assert data == {
        "installed": False,
        "direct_driver": False,
        "shadow": False,
    }


@pytest.mark.parametrize("return_native", [False, True])
@pytest.mark.parametrize("path", ["direct", "joined", "prefetched", "prebuilt", "combined", "custom"])
def test_shadow_executes_model_hooks_once(monkeypatch, path, return_native):
    from django.db import transaction
    from django.db.models.signals import post_init

    audit = ProdBook.objects.filter(title="Orphan Chart")
    initial = audit.values_list("pages", flat=True).get()
    books = ProdBook.objects.filter(title="Minor Swing").select_related("author__profile")
    sender = ProdProfile if path == "prebuilt" else ProdAuthor

    def record(**kwargs):
        audit.update(pages=F("pages") + 1)

    if path == "custom":
        original = sender.from_db

        def from_db(cls, db, field_names, values, **kwargs):
            record()
            return original(db, field_names, values, **kwargs)

        monkeypatch.setattr(sender, "from_db", classmethod(from_db))
    else:
        post_init.connect(record, sender=sender)

    try:
        with transaction.atomic():
            with stochelo.patch_django(), stochelo.shadow_check(
                sample_rate=1.0, on_mismatch="raise", return_native=return_native
            ):
                authors = ProdAuthor.objects.filter(name="Django")
                book = ProdBook.objects.filter(title="Minor Swing")
                if path == "joined":
                    book.select_related("author").get()
                elif path == "prefetched":
                    book.prefetch_related("author").get()
                elif path == "prebuilt":
                    authors.prefetch_related(Prefetch("books", queryset=books)).get()
                elif path == "combined":
                    list(authors.order_by().union(ProdAuthor.objects.filter(pk=-1).order_by()))
                else:
                    authors.get()
                assert list(authors.values_list("name", flat=True)) == ["Django"]
            assert audit.values_list("pages", flat=True).get() == initial + 1
            assert stochelo.get_shadow_telemetry().checked == 1
            transaction.set_rollback(True)
    finally:
        post_init.disconnect(record, sender=sender)


@pytest.mark.parametrize("operation", ["fetch", "count", "exists", "sum", "union", "subquery", "prefetch"])
def test_shadow_does_not_replay_raw_sql(operation):
    from django.db.models.expressions import RawSQL

    calls = []

    def next_value():
        calls.append(1)
        return 120

    connection.ensure_connection()
    connection.connection.create_function("stochelo_probe", 0, next_value)
    try:
        raw = RawSQL("stochelo_probe()", (), output_field=models.IntegerField())
        books = ProdBook.objects.filter(title="Minor Swing")
        prepared = books.annotate(probe=raw)
        with stochelo.patch_django(), stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
            rows = ProdBook.objects.filter(title="Minor Swing")
            if operation == "fetch":
                assert rows.annotate(probe=raw).get().probe == 120
            elif operation == "count":
                assert rows.filter(pages=raw).count() == 1
            elif operation == "exists":
                assert rows.filter(pages=raw).exists()
            elif operation == "sum":
                assert rows.aggregate(total=Sum(raw)) == {"total": 120}
            elif operation == "union":
                combined = rows.filter(pages=raw).order_by().union(rows.order_by())
                assert len(list(combined)) == 1
            elif operation == "subquery":
                sub = rows.annotate(probe=raw).values("probe")[:1]
                assert rows.annotate(probe=models.Subquery(sub)).get().probe == 120
            else:
                author = ProdAuthor.objects.prefetch_related(
                    Prefetch("books", queryset=prepared, to_attr="loaded")
                ).get(name="Django")
                assert author.loaded[0].probe == 120
            assert calls == [1]
            assert stochelo.get_shadow_telemetry().checked == 0
            assert rows.count() == 1
            assert stochelo.get_shadow_telemetry().checked == 1
    finally:
        connection.connection.create_function("stochelo_probe", 0, None)


@pytest.mark.parametrize("return_native", [False, True])
def test_shadow_skips_volatile_reads(return_native):
    from django.db.models.functions import Now, Random

    with stochelo.patch_django(), stochelo.shadow_check(
        on_mismatch="raise", return_native=return_native
    ):
        books = ProdBook.objects.all()
        samples = list(books.values_list(Random(), flat=True))
        assert len(samples) == 5 and all(0 <= value < 1 for value in samples)
        assert 0 <= books.aggregate(sample=Avg(Random()))["sample"] < 1
        assert books.aggregate(latest=Max(Now()))["latest"] is not None
        assert books.order_by("?").first() is not None
        assert books.alias(sample=Random()).filter(sample__lt=1).count() == 5
        if django.VERSION >= (6, 1):
            assert books.values_list(models.functions.UUID4(), flat=True).first().version == 4
        assert stochelo.get_shadow_telemetry().checked == 0
        assert books.count() == 5
        assert stochelo.get_shadow_telemetry().checked == 1


def test_shadow_mode_full_read_parity_and_no_double_counting():
    with stochelo.patch_django(), stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
        stochelo.reset_telemetry()
        stochelo.reset_shadow_telemetry()

        # Model fetch + re-iteration hits cache without incrementing checked again
        qs_models = ProdBook.objects.filter(published=True).order_by("id")
        books = list(qs_models)
        assert len(books) == 4
        assert list(qs_models) == books
        assert stochelo.get_shadow_telemetry().checked == 1
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # select_related forward FK (including NULL FK row) + reverse OneToOne cycle safety
        books_sr = list(ProdBook.objects.select_related("author").order_by("id"))
        assert len(books_sr) == 5
        assert books_sr[-1].author is None

        profiles_sr = list(ProdProfile.objects.select_related("author").order_by("id"))
        assert len(profiles_sr) == 2

        authors_sr = list(ProdAuthor.objects.select_related("profile").order_by("id"))
        assert len(authors_sr) == 3

        # defer / only + annotations + prefetch_related
        deferred_books = list(ProdBook.objects.only("title").order_by("id"))
        assert len(deferred_books) == 5
        assert "summary" in deferred_books[0].get_deferred_fields()

        annotated = list(
            ProdBook.objects.filter(pages__isnull=False)
            .annotate(double_pages=F("pages") * 2)
            .order_by("id")
        )
        assert [b.double_pages for b in annotated] == [240, 400, 360, 180]

        prefetched = list(ProdAuthor.objects.prefetch_related("books").order_by("id"))
        assert [len(list(a.books.all())) for a in prefetched] == [2, 1, 1]

        # values / values_list / flat / named
        vals = list(ProdBook.objects.filter(published=True).values("title", "pages").order_by("id"))
        assert len(vals) == 4
        vlist = list(ProdBook.objects.values_list("title", "published").order_by("id"))
        assert len(vlist) == 5
        flat = list(ProdBook.objects.values_list("title", flat=True).order_by("id"))
        assert flat[0] == "Minor Swing"
        named = list(ProdBook.objects.values_list("id", "title", named=True).order_by("id"))
        assert named[0].title == "Minor Swing"

        # count / exists / aggregate (including empty short-circuits)
        assert ProdBook.objects.filter(published=True).count() == 4
        assert ProdBook.objects.none().count() == 0
        assert ProdBook.objects.filter(title="Nuages").exists() is True
        assert ProdBook.objects.filter(title="Missing").exists() is False
        assert ProdBook.objects.none().exists() is False

        agg = ProdBook.objects.filter(published=True).aggregate(
            total=Sum("pages"),
            avg_pages=Avg("pages"),
            min_pages=Min("pages"),
            max_pages=Max("pages"),
            n=Count("id"),
        )
        assert agg == {"total": 590, "avg_pages": 147.5, "min_pages": 90, "max_pages": 200, "n": 4}
        empty_agg = ProdBook.objects.none().aggregate(total=Sum("pages"), n=Count("id"))
        assert empty_agg == {"total": None, "n": 0}

        # get / first / last / in_bulk / combinator union
        assert ProdBook.objects.get(title="Nuages").pages == 200
        assert ProdBook.objects.first().title == "Minor Swing"
        assert ProdBook.objects.last().title == "Orphan Chart"
        bulk_map = ProdBook.objects.in_bulk([books[0].pk, books[1].pk])
        assert set(bulk_map.keys()) == {books[0].pk, books[1].pk}

        q_union = (
            ProdBook.objects.filter(pages__lte=120)
            .order_by()
            .values_list("title", flat=True)
            .union(
                ProdBook.objects.filter(pages__gte=200)
                .order_by()
                .values_list("title", flat=True)
            )
            .order_by("title")
        )
        assert list(q_union) == ["Minor Swing", "Nuages", "Orphan Chart"]

        snap = stochelo.get_shadow_telemetry()
        assert snap.checked >= 20
        assert snap.matched == snap.checked
        assert snap.mismatched == 0
        assert snap.native_errors == 0
        assert snap.mismatch_rate == 0.0
        assert snap.total_stock_us > 0.0
        assert snap.total_native_us > 0.0
        assert snap.avg_stock_us > 0.0
        assert snap.avg_native_us > 0.0
        assert snap.recent_mismatches == ()


@pytest.mark.parametrize("return_native", [False, True])
def test_shadow_read_keeps_the_policy_that_sampled_it(return_native):
    mismatches = []
    telemetry = []

    def native_count(*args):
        stochelo.enable_shadow_check(on_mismatch="raise", return_native=not return_native)
        return 999

    with (
        stochelo.patch_django(),
        mock.patch.object(stochelo_patch, "_execute_native_count", native_count),
        stochelo.shadow_check(
            on_mismatch=mismatches.append, return_native=return_native, telemetry_hook=telemetry.append
        ),
    ):
        assert ProdBook.objects.count() == (999 if return_native else 5)
        assert [event["operation"] for event in mismatches] == ["count"]
        assert [event["return_native"] for event in telemetry] == [return_native]
        with pytest.raises(ShadowMismatchError):
            ProdBook.objects.count()


@pytest.mark.parametrize("sample_rate", [0.0, 1.0])
@pytest.mark.parametrize("return_native", [False, True])
def test_shadow_stream_respects_return_policy(sample_rate, return_native):
    with (
        stochelo.patch_django(),
        mock.patch.object(stochelo_patch, "native_queryset_iterator", return_value=iter([999])),
    ):
        stream = ProdBook.objects.filter(pages=120).values_list("pages", flat=True).iterator()
        with stochelo.shadow_check(sample_rate=sample_rate, return_native=return_native):
            assert list(stream) == ([999] if return_native else [120])
            assert stochelo.get_shadow_telemetry().checked == 0


@pytest.mark.parametrize("path", ["direct", "stream"])
def test_shadow_prefetch_respects_return_policy_between_batches(path):
    def wrong_author(rows, *args):
        for row in rows:
            row.author = ProdAuthor(name="wrong author")

    with (
        stochelo.patch_django(),
        mock.patch.object(stochelo_patch, "native_prefetch_related_objects", wrong_author),
        mock.patch.object(stochelo_patch, "run_native_prefetch_related", wrong_author),
    ):
        books = ProdBook.objects.filter(pages__in=[120, 200]).order_by("pages")
        if path == "direct":
            rows = list(books)
            with stochelo.shadow_check(return_native=False):
                models.prefetch_related_objects(rows, "author")
            assert [book.author.name for book in rows] == ["Django", "Django"]
        else:
            stream = books.prefetch_related("author").iterator(chunk_size=1)
            with stochelo.shadow_check(return_native=False):
                first = next(stream)
                assert first.author.name == "Django"
                assert not stochelo_patch._shadow.is_in_shadow_stock_eval()
            assert [book.author.name for book in stream] == ["Django"]


@pytest.mark.parametrize("failure", [False, True])
def test_shadow_prefetch_stays_on_django_after_disable(failure):
    mismatches = []
    prefetch = stochelo_patch.run_native_prefetch_related

    def native_prefetch(rows, *args, **kwargs):
        stochelo.disable_shadow_check()
        if failure:
            raise RuntimeError("native prefetch failed")
        prefetch(rows, *args, **kwargs)
        rows[0].author.name = "wrong author"

    with (
        stochelo.patch_django(),
        mock.patch.object(stochelo_patch, "run_native_prefetch_related", native_prefetch),
        stochelo.shadow_check(on_mismatch=mismatches.append, return_native=False),
    ):
        books = list(ProdBook.objects.filter(pages=120).prefetch_related("author"))
        assert books[0].author.name == "Django"
        assert [event["operation"] for event in mismatches] == ["_fetch_all"]
        assert not stochelo.is_shadow_enabled()


def test_shadow_forced_mismatch_modes_and_canary_safety(caplog):
    with stochelo.patch_django():
        # 1. Forced count mismatch with default safe canary (on_mismatch="log", return_native=False)
        with (
            mock.patch.object(stochelo_patch, "_execute_native_count", return_value=999),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="log", return_native=False),
            caplog.at_level(logging.WARNING, logger="stochelo.shadow"),
        ):
            res = ProdBook.objects.filter(published=True).count()
            assert res == 4
            snap = stochelo.get_shadow_telemetry()
            assert snap.checked == 1
            assert snap.matched == 0
            assert snap.mismatched == 1
            assert snap.native_errors == 0
            assert len(snap.recent_mismatches) == 1
            assert snap.recent_mismatches[0]["operation"] == "count"
            assert any("shadow mismatch" in rec.message.lower() for rec in caplog.records)

        # 2. Forced mismatch with callable callback
        stochelo.reset_shadow_telemetry()
        captured: list[dict] = []
        with (
            mock.patch.object(stochelo_patch, "_execute_native_exists", return_value=False),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch=captured.append, return_native=False),
        ):
            res = ProdBook.objects.filter(published=True).exists()
            assert res is True
            assert len(captured) == 1
            assert captured[0]["operation"] == "exists"

        # 3. Forced mismatch with on_mismatch="raise" raises ShadowMismatchError
        stochelo.reset_shadow_telemetry()
        with (
            mock.patch.object(
                stochelo_patch, "_execute_native_aggregate", return_value={"total": -1}
            ),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise", return_native=False),
        ):
            with pytest.raises(ShadowMismatchError) as exc_info:
                ProdBook.objects.filter(published=True).aggregate(total=Sum("pages"))
            assert exc_info.value.operation == "aggregate"
            assert exc_info.value.stock_result == {"total": 590}
            assert exc_info.value.native_result == {"total": -1}

        # 4. return_native=True returns native value on value mismatch (when on_mismatch="log")
        stochelo.reset_shadow_telemetry()
        with (
            mock.patch.object(stochelo_patch, "_execute_native_count", return_value=777),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="log", return_native=True),
        ):
            res = ProdBook.objects.filter(published=True).count()
            assert res == 777
            assert stochelo.get_shadow_telemetry().mismatched == 1

        # 5. Forced native exception: safe canary returns stock result and increments native_errors
        stochelo.reset_shadow_telemetry()

        def _boom(*_args, **_kwargs):
            raise RuntimeError("simulated native failure")

        with (
            mock.patch.object(stochelo_patch, "_execute_native_fetch", side_effect=_boom),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="log", return_native=False),
        ):
            books = list(ProdBook.objects.filter(published=True).order_by("id"))
            assert len(books) == 4
            snap = stochelo.get_shadow_telemetry()
            assert snap.checked == 1
            assert snap.mismatched == 1
            assert snap.native_errors == 1
            assert "RuntimeError" in snap.recent_mismatches[0]["native_error"]

        # 6. Native exception even with return_native=True still falls back safely to stock result
        stochelo.reset_shadow_telemetry()
        with (
            mock.patch.object(stochelo_patch, "_execute_native_fetch", side_effect=_boom),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="log", return_native=True),
        ):
            books = list(ProdBook.objects.filter(published=True).order_by("id"))
            assert len(books) == 4
            assert stochelo.get_shadow_telemetry().native_errors == 1

        # 7. Native exception with on_mismatch="raise" raises ShadowMismatchError
        stochelo.reset_shadow_telemetry()
        with (
            mock.patch.object(stochelo_patch, "_execute_native_fetch", side_effect=_boom),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise", return_native=False),
        ):
            with pytest.raises(ShadowMismatchError) as exc_info:
                list(ProdBook.objects.filter(published=True))
            assert isinstance(exc_info.value.native_error, RuntimeError)


def test_shadow_type_equality_and_ring_buffer_bound():
    # Exact type equality distinguishes True from 1 and 1 from 1.0
    assert normalize_result(True) != normalize_result(1)
    assert normalize_result(1) != normalize_result(1.0)
    assert normalize_result(float("nan")) == normalize_result(float("nan"))

    with stochelo.patch_django():
        with (
            mock.patch.object(stochelo_patch, "_execute_native_exists", return_value=1),
            stochelo.shadow_check(
                sample_rate=1.0, on_mismatch="log", return_native=False, max_mismatch_samples=3
            ),
        ):
            for _ in range(7):
                res = ProdBook.objects.filter(published=True).exists()
                assert res is True
            snap = stochelo.get_shadow_telemetry()
            assert snap.checked == 7
            assert snap.mismatched == 7
            assert len(snap.recent_mismatches) == 3


@pytest.mark.parametrize("initially_enabled", [False, True])
def test_overlapping_shadow_scopes_restore_the_original_handler(initially_enabled):
    from contextlib import ExitStack

    calls = []

    def options(name):
        return {"sample_rate": 1.0, "telemetry_hook": lambda event: calls.append(name)}

    with stochelo.patch_django(), ExitStack() as cleanup:
        if initially_enabled:
            stochelo.enable_shadow_check(**options("original"))
        cleanup.callback(stochelo.disable_shadow_check)
        with ExitStack() as first, ExitStack() as second:
            first.enter_context(stochelo.shadow_check(**options("first")))
            second.enter_context(stochelo.shadow_check(**options("second")))
            first.close()
            assert ProdBook.objects.count() == 5
            assert calls == ["second"]
        assert stochelo.is_shadow_enabled() is initially_enabled
        assert ProdBook.objects.count() == 5
        assert calls == (["second", "original"] if initially_enabled else ["second"])


def test_shadow_sampling_rate_boundaries_and_context_restore():
    with stochelo.patch_django():
        assert not stochelo.is_shadow_enabled()

        with stochelo.shadow_check(sample_rate=0.0, on_mismatch="raise"):
            assert stochelo.is_shadow_enabled()
            assert ProdBook.objects.filter(published=True).count() == 4
            assert list(ProdBook.objects.values_list("title", flat=True))
            assert ProdBook.objects.exists() is True
            assert ProdBook.objects.aggregate(n=Count("id")) == {"n": 5}
            snap0 = stochelo.get_shadow_telemetry()
            assert snap0.checked == 0
            assert snap0.matched == 0
            assert snap0.mismatched == 0

            with stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
                assert ProdBook.objects.filter(published=True).count() == 4
                assert ProdBook.objects.exists() is True
                assert stochelo.get_shadow_telemetry().checked == 2

            # Restored outer sample_rate=0.0
            assert ProdBook.objects.count() == 5
            assert stochelo.get_shadow_telemetry().checked == 2

        assert not stochelo.is_shadow_enabled()


def test_shadow_mode_thread_safety():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name

    alias = "shadow_threads"
    cfg = dict(connections.databases["default"])
    cfg["NAME"] = db_path
    cfg["OPTIONS"] = {"timeout": 30}
    connections.databases[alias] = cfg
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            for model in (ProdAuthor, ProdProfile, ProdBook):
                editor.create_model(model)
        a = ProdAuthor.objects.using(alias).create(name="ThreadAuthor", country="NL")
        ProdBook.objects.using(alias).bulk_create(
            [
                ProdBook(title=f"Track {i}", author=a, pages=100 + i, rating=4.5, published=(i % 2 == 0))
                for i in range(10)
            ]
        )

        errors: list[BaseException] = []
        n_threads = 6
        iters_per_thread = 15

        def _worker(tid: int) -> None:
            try:
                for i in range(iters_per_thread):
                    rows = list(
                        ProdBook.objects.using(alias)
                        .select_related("author")
                        .filter(published=True)
                        .order_by("id")
                    )
                    assert len(rows) == 5
                    assert ProdBook.objects.using(alias).filter(pages__gte=105).count() == 5
                    assert ProdBook.objects.using(alias).filter(title=f"Track {i % 10}").exists() is True
                    agg = ProdBook.objects.using(alias).aggregate(total=Sum("pages"))
                    assert agg == {"total": 1045}
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections[alias].close()

        with stochelo.patch_django(), stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
            stochelo.reset_shadow_telemetry()
            threads = [threading.Thread(target=_worker, args=(t,)) for t in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert errors == []
            snap = stochelo.get_shadow_telemetry()
            expected_checks = n_threads * iters_per_thread * 4
            assert snap.checked == expected_checks
            assert snap.matched == expected_checks
            assert snap.mismatched == 0
            assert snap.native_errors == 0
    finally:
        connections[alias].close()
        connections.databases.pop(alias, None)
        if os.path.exists(db_path):
            os.remove(db_path)


def test_constant_order_by_parity_regression():
    with stochelo.patch_django(), stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
        qs = ProdBook.objects.annotate(c=Value("1", output_field=models.CharField())).order_by(
            "c", "-title"
        )
        titles = [b.title for b in qs]
        assert titles == sorted(titles, reverse=True)

        qs2 = ProdBook.objects.order_by(Value("1", output_field=models.CharField()), "-title")
        assert [b.title for b in qs2] == titles


def test_shadow_mode_with_direct_driver_and_prefetch_to_attr():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name

    alias = "shadow_wire"
    cfg = dict(connections.databases["default"])
    cfg["NAME"] = db_path
    connections.databases[alias] = cfg
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            for model in (ProdAuthor, ProdProfile, ProdBook):
                editor.create_model(model)
        a1 = ProdAuthor.objects.using(alias).create(name="Django", country="BE")
        a2 = ProdAuthor.objects.using(alias).create(name="Stochelo", country="NL")
        ProdBook.objects.using(alias).bulk_create(
            [
                ProdBook(title="Swing 42", author=a1, pages=110, rating=4.7, published=True),
                ProdBook(title="Djangology", author=a1, pages=150, rating=4.9, published=False),
                ProdBook(title="Bossa Dorado", author=a2, pages=130, rating=4.8, published=True),
            ]
        )

        stochelo.reset_wire_telemetry()
        stochelo.reset_shadow_telemetry()
        with (
            stochelo.patch_django(),
            stochelo.direct_driver(),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise", return_native=False),
        ):
            authors = list(
                ProdAuthor.objects.using(alias)
                .prefetch_related(
                    Prefetch(
                        "books",
                        queryset=ProdBook.objects.using(alias).filter(published=True),
                        to_attr="pub_books",
                    )
                )
                .order_by("id")
            )
            assert [len(a.pub_books) for a in authors] == [1, 1]
            assert ProdBook.objects.using(alias).filter(published=True).count() == 2
            assert ProdBook.objects.using(alias).filter(title="Swing 42").exists() is True
            agg = ProdBook.objects.using(alias).aggregate(total=Sum("pages"))
            assert agg == {"total": 390}

            snap = stochelo.get_shadow_telemetry()
            assert snap.checked == 4
            assert snap.matched == 4
            assert snap.mismatched == 0
            assert stochelo.get_wire_telemetry().direct_wire_executions >= 4
    finally:
        stochelo.close_direct_connections()
        connections[alias].close()
        connections.databases.pop(alias, None)
        if os.path.exists(db_path):
            os.remove(db_path)

