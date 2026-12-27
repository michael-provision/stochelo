from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

from asgiref.sync import async_to_sync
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

from django.core.exceptions import (
    FieldError,
    ImproperlyConfigured,
    SuspiciousOperation,
    ValidationError,
)
from django.db import IntegrityError, OperationalError, connection, connections, models
from django.db.models import Count, Sum
from django.db.models.signals import post_init
import pytest

import stochelo
from stochelo import patch as stochelo_patch
from stochelo.apps import (
    apply_stochelo_settings,
    get_pg_max_prepared_statements,
    parse_stochelo_settings,
    set_pg_max_prepared_statements,
)
from stochelo.migrations_accel import is_migrations_accel_installed
from stochelo.post_migrate_accel import is_post_migrate_accel_installed
from stochelo.shadow import ShadowMismatchError


class W22Author(models.Model):
    name = models.CharField(max_length=100, unique=True)
    country = models.CharField(max_length=50, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_author"
        ordering = ["id"]


class W22Book(models.Model):
    title = models.CharField(max_length=120, unique=True)
    author = models.ForeignKey(
        W22Author, on_delete=models.CASCADE, null=True, related_name="books"
    )
    pages = models.IntegerField(null=True)
    published = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_book"
        ordering = ["id"]
        get_latest_by = "id"


class W22CustomInitError(RuntimeError):
    pass


class W22CustomInitModel(models.Model):
    label = models.CharField(max_length=80)

    fail_init = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if type(self).fail_init:
            raise W22CustomInitError("user __init__ failure")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_custom_init"


class W22CustomFromDbModel(models.Model):
    label = models.CharField(max_length=80)

    fail_from_db = False

    @classmethod
    def from_db(cls, db, field_names, values):
        if cls.fail_from_db:
            raise RuntimeError("user from_db failure")
        return super().from_db(db, field_names, values)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_custom_from_db"


class W22ExplodingField(models.CharField):
    fail_convert = False
    conversions = 0

    def from_db_value(self, value, expression, connection):
        type(self).conversions += 1
        if type(self).fail_convert:
            raise RuntimeError("user from_db_value failure")
        return value


class W22CustomFieldModel(models.Model):
    code = W22ExplodingField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_custom_field"


class W22SignalModel(models.Model):
    label = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_signal_model"


class W22MissingTableModel(models.Model):
    label = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_does_not_exist_table"


@pytest.fixture(scope="module", autouse=True)
def setup_tables():
    with connection.schema_editor() as editor:
        for model in (
            W22Author,
            W22Book,
            W22CustomInitModel,
            W22CustomFromDbModel,
            W22CustomFieldModel,
            W22SignalModel,
        ):
            editor.create_model(model)

    a1 = W22Author.objects.create(name="Django", country="BE")
    a2 = W22Author.objects.create(name="Stochelo", country="NL")
    a3 = W22Author.objects.create(name="Rosenberg", country=None)

    W22Book.objects.bulk_create(
        [
            W22Book(title="Minor Swing", author=a1, pages=120, published=True),
            W22Book(title="Nuages", author=a1, pages=200, published=True),
            W22Book(title="For Sephora", author=a2, pages=180, published=True),
            W22Book(title="Draft Notes", author=a3, pages=None, published=False),
            W22Book(title="Orphan Chart", author=None, pages=90, published=True),
        ]
    )
    W22CustomInitModel.objects.create(label="alpha")
    W22CustomFromDbModel.objects.create(label="beta")
    W22CustomFieldModel.objects.create(code="gamma")
    W22SignalModel.objects.create(label="delta")
    yield
    stochelo.configure_fail_open()
    stochelo.reset_circuit_breaker()
    stochelo.set_enabled(True)
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)
    set_pg_max_prepared_statements(256)


@pytest.fixture(autouse=True)
def clean_state():
    W22CustomInitModel.fail_init = False
    W22CustomFromDbModel.fail_from_db = False
    W22ExplodingField.fail_convert = False
    if stochelo.is_installed():
        stochelo.uninstall()
    stochelo.configure_fail_open()
    stochelo.reset_circuit_breaker()
    stochelo.set_enabled(True)
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)
    stochelo.reset_shadow_telemetry()
    stochelo.reset_telemetry()
    set_pg_max_prepared_statements(256)
    yield
    W22CustomInitModel.fail_init = False
    W22CustomFromDbModel.fail_from_db = False
    W22ExplodingField.fail_convert = False
    if stochelo.is_installed():
        stochelo.uninstall()
    stochelo.configure_fail_open()
    stochelo.reset_circuit_breaker()
    stochelo.set_enabled(True)
    stochelo.disable_shadow_check()
    stochelo.disable_direct_driver()
    stochelo.set_telemetry_hook(None)
    stochelo.reset_shadow_telemetry()
    stochelo.reset_telemetry()
    set_pg_max_prepared_statements(256)


def test_settings_defaults_validation_and_pg_prepared_limit():
    defaults = parse_stochelo_settings({})
    assert defaults["FAIL_OPEN"] is False
    assert defaults["FAIL_OPEN_THRESHOLD"] == 10
    assert defaults["FAIL_OPEN_COOLDOWN"] == 60.0
    assert defaults["ACCELERATE_MIGRATIONS"] is True
    assert defaults["ACCELERATE_POST_MIGRATE"] is True
    assert defaults["PG_MAX_PREPARED_STATEMENTS"] == 256

    parsed = parse_stochelo_settings(
        {
            "FAIL_OPEN": True,
            "FAIL_OPEN_THRESHOLD": 0,
            "FAIL_OPEN_COOLDOWN": 0,
            "ACCELERATE_MIGRATIONS": False,
            "ACCELERATE_POST_MIGRATE": False,
            "PG_MAX_PREPARED_STATEMENTS": 0,
        }
    )
    assert parsed["FAIL_OPEN"] is True
    assert parsed["FAIL_OPEN_THRESHOLD"] == 0
    assert parsed["FAIL_OPEN_COOLDOWN"] == 0.0
    assert parsed["ACCELERATE_MIGRATIONS"] is False
    assert parsed["ACCELERATE_POST_MIGRATE"] is False
    assert parsed["PG_MAX_PREPARED_STATEMENTS"] == 0

    for bad_bool in ("yes", 1, 0, None):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"FAIL_OPEN": bad_bool})
        with pytest.raises(ValueError):
            parse_stochelo_settings({"ACCELERATE_MIGRATIONS": bad_bool})
        with pytest.raises(ValueError):
            parse_stochelo_settings({"ACCELERATE_POST_MIGRATE": bad_bool})
        with pytest.raises(ValueError):
            stochelo.configure_fail_open(enabled=bad_bool)
        with pytest.raises(ValueError):
            stochelo.set_enabled(bad_bool)

    for bad_int in (-1, True, False, 1.5, "10", None):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"FAIL_OPEN_THRESHOLD": bad_int})
        with pytest.raises(ValueError):
            parse_stochelo_settings({"PG_MAX_PREPARED_STATEMENTS": bad_int})
        with pytest.raises(ValueError):
            stochelo.configure_fail_open(threshold=bad_int)
        with pytest.raises(ValueError):
            set_pg_max_prepared_statements(bad_int)

    for bad_cd in (-0.1, float("nan"), float("inf"), float("-inf"), True, False, "60", None):
        with pytest.raises(ValueError):
            parse_stochelo_settings({"FAIL_OPEN_COOLDOWN": bad_cd})
        with pytest.raises(ValueError):
            stochelo.configure_fail_open(cooldown=bad_cd)

    assert get_pg_max_prepared_statements() == 256
    assert stochelo.get_pg_max_prepared_statements() == 256
    apply_stochelo_settings({"ENABLED": True, "PG_MAX_PREPARED_STATEMENTS": 512})
    assert get_pg_max_prepared_statements() == 512
    assert stochelo.get_pg_max_prepared_statements() == 512


def test_before_and_after_fail_open_read_recovery_and_telemetry(caplog):
    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated internal compiler bug")

    stock_books = list(W22Book.objects.filter(published=True).order_by("id"))
    stock_pks = [b.pk for b in stock_books]
    stock_agg = W22Book.objects.filter(published=True).aggregate(
        total=Sum("pages"), n=Count("id")
    )
    stock_explain = W22Book.objects.filter(published=True).explain()
    first_book = stock_books[0]

    with stochelo.patch_django():
        # BEFORE: FAIL_OPEN=False (default) raises RuntimeError loudly on reads
        stochelo.configure_fail_open(enabled=False)
        with mock.patch.object(stochelo_patch, "_can_execute_plan", side_effect=_boom):
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                list(W22Book.objects.filter(published=True))
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).count()
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).exists()
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).first()
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).last()
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).aggregate(total=Sum("pages"))
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).in_bulk(stock_pks[:2])
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).contains(first_book)
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).explain()
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).earliest("id")
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.filter(published=True).latest("id")

        with mock.patch.object(
            stochelo_patch, "_match_fast_single_exact_kwarg", side_effect=_boom
        ):
            with pytest.raises(RuntimeError, match="simulated internal compiler bug"):
                W22Book.objects.get(title="Nuages")

        assert stochelo.get_telemetry().fail_open_recoveries == 0

        # AFTER: FAIL_OPEN=True returns exact stock results, logs warnings, updates telemetry
        events: list[dict] = []
        stochelo.set_telemetry_hook(events.append)
        stochelo.reset_telemetry()
        stochelo.configure_fail_open(enabled=True, threshold=0, cooldown=60.0)

        with (
            mock.patch.object(stochelo_patch, "_can_execute_plan", side_effect=_boom),
            caplog.at_level(logging.WARNING, logger="stochelo.patch"),
        ):
            # Reuse the same unevaluated queryset across multiple read operations
            reusable_qs = W22Book.objects.filter(published=True).order_by("id")
            assert reusable_qs.count() == 4
            assert reusable_qs.exists() is True
            assert reusable_qs.aggregate(total=Sum("pages"), n=Count("id")) == stock_agg
            assert [b.pk for b in list(reusable_qs)] == stock_pks

            assert W22Book.objects.filter(published=True).order_by("id").first().pk == stock_pks[0]
            assert W22Book.objects.filter(published=True).order_by("id").last().pk == stock_pks[-1]
            assert W22Book.objects.filter(published=True).earliest("id").pk == stock_pks[0]
            assert W22Book.objects.filter(published=True).latest("id").pk == stock_pks[-1]
            assert W22Book.objects.filter(published=True).contains(first_book) is True
            assert W22Book.objects.filter(published=True).explain() == stock_explain

            # Also verify generator id_list safety on in_bulk fail-open
            bulk_res = W22Book.objects.in_bulk(iter(stock_pks[:2]))
            assert set(bulk_res.keys()) == set(stock_pks[:2])
            assert bulk_res[stock_pks[0]].title == first_book.title

            # Multi-kwarg get() (via _fetch_all)
            assert W22Book.objects.get(title="Nuages", published=True).pages == 200

        with mock.patch.object(
            stochelo_patch, "_match_fast_single_exact_kwarg", side_effect=_boom
        ):
            # Fast single-exact-kwarg get()
            assert W22Book.objects.get(title="Nuages").pages == 200

        # Prefetch internal failure also fails open transparently
        with mock.patch.object(
            stochelo_patch, "run_native_prefetch_related", side_effect=_boom
        ):
            authors = list(W22Author.objects.prefetch_related("books").order_by("id"))
            assert [len(list(a.books.all())) for a in authors] == [2, 1, 1]

        snap = stochelo.get_telemetry()
        assert snap.fail_open_recoveries == 14
        assert sum(snap.fail_open_reasons.values()) == 14
        assert snap.fail_open_reasons["count:RuntimeError"] == 1
        assert snap.fail_open_reasons["exists:RuntimeError"] == 2
        assert snap.fail_open_reasons["_fetch_all:RuntimeError"] == 4
        assert snap.fail_open_reasons["aggregate:RuntimeError"] == 1
        assert snap.fail_open_reasons["first:RuntimeError"] == 1
        assert snap.fail_open_reasons["last:RuntimeError"] == 1
        assert snap.fail_open_reasons["in_bulk:RuntimeError"] == 1
        assert snap.fail_open_reasons["explain:RuntimeError"] == 1
        assert snap.fail_open_reasons["get:RuntimeError"] == 1
        assert snap.fail_open_reasons["_prefetch_related_objects:RuntimeError"] == 1
        assert snap.circuit_breaker_trips == 0
        assert snap.circuit_breaker_open is False

        fail_open_events = [e for e in events if e.get("event") == "fail_open_recovery"]
        assert len(fail_open_events) == 14
        assert all(e["error_type"] == "RuntimeError" for e in fail_open_events)
        assert any("fail-open recovery" in rec.message.lower() for rec in caplog.records)
        assert any(rec.exc_info is not None for rec in caplog.records)


def test_fail_open_never_swallows_django_db_shadow_or_user_errors():
    with stochelo.patch_django():
        stochelo.configure_fail_open(enabled=True, threshold=1, cooldown=60.0)
        stochelo.reset_telemetry()

        # 1. Genuine Django ORM exceptions
        with pytest.raises(W22Book.DoesNotExist):
            W22Book.objects.get(title="Does Not Exist")

        with pytest.raises(W22Book.MultipleObjectsReturned):
            W22Book.objects.get(published=True)

        with pytest.raises(FieldError):
            W22Book.objects.get(nonexistent_field=1)

        with pytest.raises(FieldError):
            W22Book.objects.filter(nonexistent_field=1).count()

        with pytest.raises(ValueError):
            W22Book.objects.get(pages="not_an_integer")

        with pytest.raises(ValueError):
            W22Book.objects.in_bulk(field_name="pages")

        with pytest.raises(TypeError):
            W22Book.objects.all()[:1].in_bulk()

        with pytest.raises(TypeError):
            W22Book.objects.contains("not_a_model")

        with pytest.raises(ValueError):
            W22Book.objects.explain(**{"bad--opt": True})

        # 2. Genuine database errors (OperationalError & IntegrityError)
        with pytest.raises(OperationalError):
            list(W22MissingTableModel.objects.all())

        with pytest.raises(OperationalError):
            W22MissingTableModel.objects.count()

        with mock.patch.object(
            stochelo_patch,
            "_execute_native_count",
            side_effect=IntegrityError("simulated db integrity error"),
        ):
            with pytest.raises(IntegrityError):
                W22Book.objects.count()

        for non_fail_open_exc in (
            ValidationError("bad input"),
            ImproperlyConfigured("bad config"),
            SuspiciousOperation("suspicious"),
            MemoryError("oom"),
        ):
            with mock.patch.object(
                stochelo_patch, "_execute_native_count", side_effect=non_fail_open_exc
            ):
                with pytest.raises(type(non_fail_open_exc)):
                    W22Book.objects.count()

        # 3. ShadowMismatchError is never swallowed even when FAIL_OPEN=True
        with (
            mock.patch.object(stochelo_patch, "_execute_native_count", return_value=999),
            stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"),
        ):
            with pytest.raises(ShadowMismatchError):
                W22Book.objects.filter(published=True).count()

        # 4. User-code exceptions (custom __init__, from_db, Field.from_db_value, post_init signal)
        W22CustomInitModel.fail_init = True
        with pytest.raises(W22CustomInitError, match="user __init__ failure"):
            list(W22CustomInitModel.objects.all())
        W22CustomInitModel.fail_init = False

        W22CustomFromDbModel.fail_from_db = True
        with pytest.raises(RuntimeError, match="user from_db failure"):
            list(W22CustomFromDbModel.objects.all())
        W22CustomFromDbModel.fail_from_db = False

        W22ExplodingField.fail_convert = True
        with pytest.raises(RuntimeError, match="user from_db_value failure"):
            list(W22CustomFieldModel.objects.all())
        with pytest.raises(RuntimeError, match="user from_db_value failure"):
            list(W22CustomFieldModel.objects.values_list("code", flat=True))
        W22ExplodingField.fail_convert = False

        def _bad_receiver(sender, instance, **kwargs):
            raise RuntimeError("signal receiver failure")

        post_init.connect(_bad_receiver, sender=W22SignalModel)
        try:
            with pytest.raises(RuntimeError, match="signal receiver failure"):
                list(W22SignalModel.objects.all())
        finally:
            post_init.disconnect(_bad_receiver, sender=W22SignalModel)

        snap = stochelo.get_telemetry()
        assert snap.fail_open_recoveries == 0
        assert snap.circuit_breaker_trips == 0
        assert stochelo.is_circuit_breaker_open() is False


@pytest.mark.parametrize("operation", ["get", "first", "related", "count", "exists", "sum", "bulk"])
def test_fail_open_does_not_repeat_read_side_effects(operation):
    from django.db.models.expressions import RawSQL

    calls = []

    def probe(**kwargs):
        calls.append(1)
        return 120

    sender = W22Author if operation == "related" else W22Book
    connection.ensure_connection()
    connection.connection.create_function("stochelo_read_probe", 0, probe)
    post_init.connect(probe, sender=sender)
    try:
        with stochelo.patch_django(), mock.patch.object(
            stochelo_patch, "record_native_execution", side_effect=RuntimeError("after read")
        ):
            stochelo.configure_fail_open(enabled=True, threshold=0)
            raw = RawSQL("stochelo_read_probe()", (), output_field=models.IntegerField())
            books = W22Book.objects.filter(title="Minor Swing")
            if operation == "get":
                assert W22Book.objects.get(title="Minor Swing").pages == 120
            elif operation == "first":
                assert books.first().pages == 120
            elif operation == "related":
                assert books.select_related("author").get().author.name == "Django"
            elif operation == "count":
                assert books.filter(pages=raw).count() == 1
            elif operation == "exists":
                assert books.filter(pages=raw).exists()
            elif operation == "sum":
                assert books.aggregate(total=Sum(raw)) == {"total": 120}
            else:
                assert len(books.in_bulk()) == 1
            assert calls == [1]
            assert stochelo.get_telemetry().fail_open_recoveries == 0
            assert W22Book.objects.filter(title="Minor Swing").count() == 1
            assert stochelo.get_telemetry().fail_open_recoveries == 1
            assert calls == [1]
    finally:
        post_init.disconnect(probe, sender=sender)
        connection.connection.create_function("stochelo_read_probe", 0, None)


@pytest.mark.parametrize("mode", ["shadow", "fail_open"])
@pytest.mark.parametrize("shape", ["model", "flat", "alias", "bulk"])
def test_read_replay_does_not_repeat_field_converters(monkeypatch, mode, shape):
    monkeypatch.setattr(W22ExplodingField, "conversions", 0)
    with stochelo.patch_django():
        if mode == "shadow":
            stochelo.enable_shadow_check(on_mismatch="raise")
        else:
            stochelo.configure_fail_open(enabled=True, threshold=0)
            monkeypatch.setattr(
                stochelo_patch, "record_native_execution", mock.Mock(side_effect=RuntimeError("after read"))
            )
        rows = W22CustomFieldModel.objects.all()
        if shape == "model":
            assert rows.get().code == "gamma"
        elif shape == "bulk":
            assert [row.code for row in rows.in_bulk().values()] == ["gamma"]
        elif shape == "flat":
            assert list(rows.values_list("code", flat=True)) == ["gamma"]
        else:
            assert list(rows.annotate(label=models.F("code")).values("label")) == [{"label": "gamma"}]

        assert W22ExplodingField.conversions == 1
        assert stochelo.get_telemetry().fail_open_recoveries == 0
        assert stochelo.get_shadow_telemetry().checked == 0
        assert len(list(rows.values("pk"))) == 1
        if mode == "shadow":
            assert stochelo.get_shadow_telemetry().checked == 1
        else:
            assert stochelo.get_telemetry().fail_open_recoveries == 1


def test_fail_open_never_retries_or_double_executes_writes():
    with stochelo.patch_django():
        stochelo.configure_fail_open(enabled=True, threshold=2, cooldown=60.0)
        stochelo.reset_telemetry()

        # create: failure after insert must NOT retry via stock Django
        orig_try_fast_create = stochelo_patch.try_fast_create_instance_and_params
        create_calls = 0

        def _fail_create(*args, **kwargs):
            nonlocal create_calls
            create_calls += 1
            raise RuntimeError("simulated write error in create")

        with mock.patch.object(
            stochelo_patch, "try_fast_create_instance_and_params", side_effect=_fail_create
        ):
            with pytest.raises(RuntimeError, match="simulated write error in create"):
                W22Book.objects.create(title="Should Not Create", pages=10)
        assert create_calls == 1
        assert not W22Book.objects.filter(title="Should Not Create").exists()
        assert orig_try_fast_create is not None

        # update: failure during write must NOT retry via stock Django
        with mock.patch.object(
            stochelo_patch,
            "prepare_update_assignments",
            side_effect=RuntimeError("simulated write error in update"),
        ), mock.patch.object(stochelo_patch, "get_fast_save_meta", return_value=None):
            with pytest.raises(RuntimeError, match="simulated write error in update"):
                W22Book.objects.filter(title="Nuages").update(pages=999)
        assert W22Book.objects.get(title="Nuages").pages == 200

        # delete: failure during write must NOT retry via stock Django
        temp_book = W22Book.objects.create(title="Temp Delete Target", pages=55)
        try:
            with mock.patch.object(
                stochelo_patch,
                "can_native_delete",
                side_effect=RuntimeError("simulated write error in delete"),
            ):
                with pytest.raises(RuntimeError, match="simulated write error in delete"):
                    W22Book.objects.filter(pk=temp_book.pk).delete()
            assert W22Book.objects.filter(pk=temp_book.pk).exists()
        finally:
            W22Book.objects.filter(pk=temp_book.pk).delete()

        # bulk_create: failure during write must NOT retry via stock Django
        with mock.patch.object(
            stochelo_patch,
            "can_native_bulk_create",
            side_effect=RuntimeError("simulated write error in bulk_create"),
        ):
            with pytest.raises(RuntimeError, match="simulated write error in bulk_create"):
                W22Book.objects.bulk_create([W22Book(title="Bulk Fail", pages=12)])
        assert not W22Book.objects.filter(title="Bulk Fail").exists()

        # save: failure during write must NOT retry via stock Django
        with mock.patch.object(
            stochelo_patch,
            "native_model_save",
            side_effect=RuntimeError("simulated write error in save"),
        ):
            with pytest.raises(RuntimeError, match="simulated write error in save"):
                W22Book(title="Save Fail", pages=13).save()
        assert not W22Book.objects.filter(title="Save Fail").exists()

        snap = stochelo.get_telemetry()
        assert snap.fail_open_recoveries == 0
        assert snap.circuit_breaker_trips == 0
        assert stochelo.is_circuit_breaker_open() is False


def test_circuit_breaker_trips_bypasses_half_opens_reopens_and_closes():
    events: list[dict] = []
    stochelo.set_telemetry_hook(events.append)

    bug_active = True
    boom_calls = 0
    orig_exec_count = stochelo_patch._execute_native_count

    def _flaky_count(plan, conn):
        nonlocal boom_calls
        if bug_active:
            boom_calls += 1
            raise RuntimeError("simulated transient compiler bug")
        return orig_exec_count(plan, conn)

    with stochelo.patch_django():
        stochelo.configure_fail_open(enabled=True, threshold=3, cooldown=0.08)
        stochelo.reset_telemetry()

        with mock.patch.object(stochelo_patch, "_execute_native_count", side_effect=_flaky_count):
            # 2 errors followed by 1 healthy native read resets consecutive error counter
            assert W22Book.objects.filter(published=True).count() == 4
            assert W22Book.objects.filter(published=True).count() == 4
            assert not stochelo.is_circuit_breaker_open()
            assert W22Book.objects.filter(published=True).exists() is True  # healthy native read

            # 2 more errors do not trip because counter reset
            assert W22Book.objects.filter(published=True).count() == 4
            assert W22Book.objects.filter(published=True).count() == 4
            assert not stochelo.is_circuit_breaker_open()

            # 3rd consecutive error trips circuit breaker
            assert W22Book.objects.filter(published=True).count() == 4
            assert stochelo.is_circuit_breaker_open() is True
            snap = stochelo.get_telemetry()
            assert snap.circuit_breaker_open is True
            assert snap.circuit_breaker_trips == 1
            assert snap.fail_open_recoveries == 5
            assert boom_calls == 5

            cb_events = [e for e in events if e.get("event") == "circuit_breaker_open"]
            assert len(cb_events) == 1
            assert cb_events[0]["operation"] == "count"
            assert cb_events[0]["threshold"] == 3

            # While open: reads bypass stochelo completely (boom_calls does not increase)
            native_before = snap.native_executions
            for _ in range(5):
                assert W22Book.objects.filter(published=True).count() == 4
                assert len(list(W22Book.objects.filter(published=True))) == 4
            assert boom_calls == 5
            assert stochelo.get_telemetry().fail_open_recoveries == 5
            assert stochelo.get_telemetry().native_executions == native_before

            # Writes also bypass stochelo cleanly while circuit breaker is open
            tmp = W22Book.objects.create(title="During Open CB", pages=42)
            assert W22Book.objects.filter(pk=tmp.pk).delete()[0] == 1
            assert stochelo.get_telemetry().native_executions == native_before

            # Wait for cooldown -> half-open probe while bug is STILL active -> re-opens immediately!
            time.sleep(0.11)
            assert W22Book.objects.filter(published=True).count() == 4
            assert boom_calls == 6
            assert stochelo.is_circuit_breaker_open() is True
            assert stochelo.get_telemetry().circuit_breaker_trips == 2
            assert len([e for e in events if e.get("event") == "circuit_breaker_open"]) == 2

            # While re-opened, reads bypass again
            assert W22Book.objects.filter(published=True).count() == 4
            assert boom_calls == 6

            # Now fix the bug and wait for cooldown -> half-open probe succeeds and closes circuit!
            bug_active = False
            time.sleep(0.11)
            native_pre_probe = stochelo.get_telemetry().native_executions
            assert W22Book.objects.filter(published=True).count() == 4
            assert stochelo.is_circuit_breaker_open() is False
            snap_closed = stochelo.get_telemetry()
            assert snap_closed.circuit_breaker_open is False
            assert snap_closed.native_executions == native_pre_probe + 1


@pytest.fixture
def cooled_down_breaker():
    with stochelo.patch_django(), mock.patch.object(stochelo_patch, "time") as clock:
        clock.monotonic.return_value = 100.0
        stochelo.configure_fail_open(enabled=True, threshold=1, cooldown=10.0)
        with mock.patch.object(
            stochelo_patch, "_execute_native_count", side_effect=RuntimeError("transient")
        ):
            assert W22Book.objects.count() == 5
        assert stochelo.is_circuit_breaker_open()
        clock.monotonic.return_value = 111.0
        yield clock


@pytest.mark.parametrize(
    "operation", ["iterator", "invalid_chunk", "aiter", "prefetch", "refresh"]
)
def test_lazy_or_empty_read_cannot_strand_recovery_on_another_thread(
    cooled_down_breaker, operation
):
    def read_without_query():
        books = W22Book.objects.all()
        if operation == "iterator":
            return books.iterator()
        if operation == "invalid_chunk":
            with pytest.raises(ValueError):
                books.iterator(chunk_size=0)
        elif operation == "aiter":
            return aiter(books)
        elif operation == "refresh":
            W22Book(pk=1).refresh_from_db(fields=[])
        else:
            models.prefetch_related_objects([], "author")

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(read_without_query).result()
        assert stochelo.is_circuit_breaker_open()
        assert W22Book.objects.filter(published=True).count() == 4
        assert not stochelo.is_circuit_breaker_open()


def test_async_probe_runs_on_the_thread_executing_the_read(cooled_down_breaker):
    books = W22Book.objects.filter(published=True)
    with mock.patch.object(
        stochelo_patch, "_execute_native_count", side_effect=RuntimeError("still failing")
    ):
        assert async_to_sync(books.acount)() == 4
    assert stochelo.get_telemetry().circuit_breaker_trips == 2
    assert stochelo.is_circuit_breaker_open()

    cooled_down_breaker.monotonic.return_value = 122.0
    assert async_to_sync(books.acount)() == 4
    assert not stochelo.is_circuit_breaker_open()


def test_circuit_breaker_zero_cooldown_and_manual_reset():
    def _boom(*_args, **_kwargs):
        raise RuntimeError("persistent bug")

    with stochelo.patch_django():
        stochelo.configure_fail_open(enabled=True, threshold=2, cooldown=0.0)
        stochelo.reset_telemetry()

        with mock.patch.object(stochelo_patch, "_execute_native_count", side_effect=_boom):
            assert W22Book.objects.count() == 5
            assert not stochelo.is_circuit_breaker_open()
            assert W22Book.objects.count() == 5
            assert stochelo.is_circuit_breaker_open() is True

        # With cooldown=0.0, circuit stays open even after sleeping and bug removal
        time.sleep(0.05)
        native_before = stochelo.get_telemetry().native_executions
        assert W22Book.objects.count() == 5
        assert stochelo.is_circuit_breaker_open() is True
        assert stochelo.get_telemetry().native_executions == native_before

        # Manual reset closes circuit and restores native execution immediately
        stochelo.reset_circuit_breaker()
        assert stochelo.is_circuit_breaker_open() is False
        assert stochelo.get_telemetry().circuit_breaker_open is False
        assert W22Book.objects.count() == 5
        assert stochelo.get_telemetry().native_executions == native_before + 1


def test_runtime_kill_switch_live_toggle_and_concurrent_threads():
    with stochelo.patch_django():
        assert stochelo.is_enabled() is True
        stochelo.reset_telemetry()

        # Pre-built native queryset before disabling
        prebuilt_qs = W22Book.objects.filter(published=True).order_by("id")
        assert prebuilt_qs.count() == 4
        assert stochelo.get_telemetry().native_executions == 1

        # Disable live at runtime
        stochelo.set_enabled(False)
        assert stochelo.is_enabled() is False
        assert stochelo.is_installed() is True

        native_snapshot = stochelo.get_telemetry().native_executions
        assert prebuilt_qs.count() == 4
        assert prebuilt_qs.filter(pages__gte=120).count() == 3
        assert len(list(W22Book.objects.filter(published=True))) == 4
        assert W22Book.objects.get(title="Nuages").pages == 200
        assert W22Book.objects.first().title == "Minor Swing"
        assert W22Book.objects.aggregate(total=Sum("pages")) == {"total": 590}

        created = W22Book.objects.create(title="KillSwitch Book", pages=77)
        assert W22Book.objects.filter(pk=created.pk).update(pages=88) == 1
        created.refresh_from_db()
        assert created.pages == 88
        created.pages = 99
        created.save()
        assert W22Book.objects.get(pk=created.pk).pages == 99
        assert W22Book.objects.filter(pk=created.pk).delete()[0] == 1

        # Zero native executions occurred while disabled
        assert stochelo.get_telemetry().native_executions == native_snapshot

        # Re-enable live at runtime -> native execution resumes immediately
        stochelo.set_enabled(True)
        assert stochelo.is_enabled() is True
        assert prebuilt_qs.count() == 4
        assert W22Book.objects.filter(published=True).exists() is True
        assert stochelo.get_telemetry().native_executions == native_snapshot + 2

    # Concurrent multi-threaded live toggling test on file-backed SQLite
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name

    alias = "w22_toggle_threads"
    cfg = dict(connections.databases["default"])
    cfg["NAME"] = db_path
    cfg["OPTIONS"] = {"timeout": 30}
    connections.databases[alias] = cfg
    conn = connections[alias]
    try:
        with conn.schema_editor() as editor:
            editor.create_model(W22Author)
            editor.create_model(W22Book)
        author = W22Author.objects.using(alias).create(name="ConcurrentAuthor", country="NL")
        W22Book.objects.using(alias).bulk_create(
            [
                W22Book(title=f"Tune {i}", author=author, pages=100 + i, published=(i % 2 == 0))
                for i in range(10)
            ]
        )

        stop_event = threading.Event()
        errors: list[BaseException] = []

        def _toggler() -> None:
            try:
                state = False
                while not stop_event.is_set():
                    stochelo.set_enabled(state)
                    state = not state
                    time.sleep(0.001)
            except BaseException as exc:
                errors.append(exc)

        def _reader(tid: int) -> None:
            try:
                for i in range(25):
                    qs = W22Book.objects.using(alias).filter(published=True).order_by("id")
                    assert qs.count() == 5
                    assert qs.exists() is True
                    rows = list(qs)
                    assert len(rows) == 5
                    assert W22Book.objects.using(alias).get(title=f"Tune {i % 10}").pages == 100 + (i % 10)
                    agg = W22Book.objects.using(alias).aggregate(total=Sum("pages"))
                    assert agg == {"total": 1045}
            except BaseException as exc:
                errors.append(exc)
            finally:
                connections[alias].close()

        with stochelo.patch_django():
            toggle_thread = threading.Thread(target=_toggler)
            readers = [threading.Thread(target=_reader, args=(t,)) for t in range(4)]
            toggle_thread.start()
            for t in readers:
                t.start()
            for t in readers:
                t.join()
            stop_event.set()
            toggle_thread.join()
            stochelo.set_enabled(True)
            assert errors == []
    finally:
        connections[alias].close()
        connections.databases.pop(alias, None)
        if os.path.exists(db_path):
            os.remove(db_path)


def test_env_stochelo_disabled_prevents_activation(monkeypatch):
    # Direct install() blocked when STOCHELO_DISABLED=1
    monkeypatch.setenv("STOCHELO_DISABLED", "1")
    assert stochelo.is_enabled() is False
    stochelo.install()
    assert stochelo.is_installed() is False
    monkeypatch.delenv("STOCHELO_DISABLED", raising=False)
    assert stochelo.is_enabled() is True

    # Fresh subprocess with INSTALLED_APPS=["...", "stochelo"] and STOCHELO_DISABLED=1
    code = """
import json
import django
from django.conf import settings

settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes", "stochelo"],
    STOCHELO={
        "ENABLED": True,
        "DIRECT_DRIVER": True,
        "SHADOW_SAMPLE_RATE": 1.0,
        "FAIL_OPEN": True,
    },
    USE_TZ=False,
)
django.setup()
import stochelo
print(json.dumps({
    "installed": stochelo.is_installed(),
    "enabled": stochelo.is_enabled(),
    "direct_driver": stochelo.is_direct_driver_enabled(),
    "shadow": stochelo.is_shadow_enabled(),
}))
"""
    env = dict(os.environ)
    env["STOCHELO_DISABLED"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    data = json.loads(proc.stdout.strip())
    assert data == {
        "installed": False,
        "enabled": False,
        "direct_driver": False,
        "shadow": False,
    }


def test_granular_migration_and_post_migrate_accel_toggles():
    assert not stochelo.is_installed()
    assert not is_migrations_accel_installed()
    assert not is_post_migrate_accel_installed()

    # Both disabled: ORM acceleration stays active while both accel layers stay uninstalled
    stochelo.install(accelerate_migrations=False, accelerate_post_migrate=False)
    try:
        assert stochelo.is_installed() is True
        assert is_migrations_accel_installed() is False
        assert is_post_migrate_accel_installed() is False
        stochelo.reset_telemetry()
        assert W22Book.objects.filter(published=True).count() == 4
        assert stochelo.get_telemetry().native_executions == 1
    finally:
        stochelo.uninstall()

    assert not stochelo.is_installed()
    assert not is_migrations_accel_installed()
    assert not is_post_migrate_accel_installed()

    # Only migrations disabled
    with stochelo.patch_django(accelerate_migrations=False, accelerate_post_migrate=True):
        assert stochelo.is_installed() is True
        assert is_migrations_accel_installed() is False
        assert is_post_migrate_accel_installed() is True
    assert not is_migrations_accel_installed()
    assert not is_post_migrate_accel_installed()

    # Only post_migrate disabled
    with stochelo.patch_django(accelerate_migrations=True, accelerate_post_migrate=False):
        assert stochelo.is_installed() is True
        assert is_migrations_accel_installed() is True
        assert is_post_migrate_accel_installed() is False
    assert not is_migrations_accel_installed()
    assert not is_post_migrate_accel_installed()

    # Settings wiring via apply_stochelo_settings (fresh + runtime reconcile)
    apply_stochelo_settings(
        {
            "ENABLED": True,
            "ACCELERATE_MIGRATIONS": False,
            "ACCELERATE_POST_MIGRATE": False,
        }
    )
    try:
        assert stochelo.is_installed() is True
        assert is_migrations_accel_installed() is False
        assert is_post_migrate_accel_installed() is False
        stochelo.reset_telemetry()
        assert W22Book.objects.count() == 5
        assert stochelo.get_telemetry().native_executions == 1

        apply_stochelo_settings(
            {
                "ENABLED": True,
                "ACCELERATE_MIGRATIONS": True,
                "ACCELERATE_POST_MIGRATE": True,
            }
        )
        assert is_migrations_accel_installed() is True
        assert is_post_migrate_accel_installed() is True

        apply_stochelo_settings(
            {
                "ENABLED": True,
                "ACCELERATE_MIGRATIONS": False,
                "ACCELERATE_POST_MIGRATE": True,
            }
        )
        assert is_migrations_accel_installed() is False
        assert is_post_migrate_accel_installed() is True
    finally:
        stochelo.uninstall()

    # Subprocess verification via INSTALLED_APPS + settings.STOCHELO
    code = """
import json
import django
from django.conf import settings

settings.configure(
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes", "stochelo"],
    STOCHELO={
        "ENABLED": True,
        "ACCELERATE_MIGRATIONS": False,
        "ACCELERATE_POST_MIGRATE": False,
        "FAIL_OPEN": True,
        "FAIL_OPEN_THRESHOLD": 5,
        "FAIL_OPEN_COOLDOWN": 30.0,
        "PG_MAX_PREPARED_STATEMENTS": 128,
    },
    USE_TZ=False,
)
django.setup()
import stochelo
from stochelo.migrations_accel import is_migrations_accel_installed
from stochelo.post_migrate_accel import is_post_migrate_accel_installed
print(json.dumps({
    "installed": stochelo.is_installed(),
    "enabled": stochelo.is_enabled(),
    "migrations_accel": is_migrations_accel_installed(),
    "post_migrate_accel": is_post_migrate_accel_installed(),
    "pg_max_prepared": stochelo.get_pg_max_prepared_statements(),
}))
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout.strip())
    assert data == {
        "installed": True,
        "enabled": True,
        "migrations_accel": False,
        "post_migrate_accel": False,
        "pg_max_prepared": 128,
    }


def test_fail_open_threshold_zero_never_trips_and_combinator_plus_outer_read_paths():
    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated outer read bug")

    first_book = W22Book.objects.order_by("id").first()
    assert first_book is not None

    with stochelo.patch_django():
        stochelo.configure_fail_open(enabled=True, threshold=0, cooldown=60.0)
        stochelo.reset_telemetry()

        # 15 consecutive internal errors with threshold=0 must never trip the circuit breaker
        with mock.patch.object(stochelo_patch, "_execute_native_count", side_effect=_boom):
            for _ in range(15):
                assert W22Book.objects.filter(published=True).count() == 4
        snap = stochelo.get_telemetry()
        assert snap.fail_open_recoveries == 15
        assert snap.circuit_breaker_trips == 0
        assert snap.circuit_breaker_open is False
        assert stochelo.is_circuit_breaker_open() is False

        # Directly exercise earliest, latest, contains own fail-open handlers
        stochelo.reset_telemetry()
        with mock.patch.object(stochelo_patch, "_ensure_native_plan", side_effect=_boom):
            assert W22Book.objects.earliest("id").pk == first_book.pk
            assert W22Book.objects.latest("id").title == "Orphan Chart"
            assert W22Book.objects.contains(first_book) is True
        snap2 = stochelo.get_telemetry()
        assert snap2.fail_open_recoveries == 3
        assert snap2.fail_open_reasons["earliest:RuntimeError"] == 1
        assert snap2.fail_open_reasons["latest:RuntimeError"] == 1
        assert snap2.fail_open_reasons["contains:RuntimeError"] == 1

        # Combinator union fail-open
        stochelo.reset_telemetry()
        q_union = (
            W22Book.objects.filter(pages__lte=120)
            .order_by()
            .values_list("title", flat=True)
            .union(
                W22Book.objects.filter(pages__gte=200)
                .order_by()
                .values_list("title", flat=True)
            )
            .order_by("title")
        )
        with mock.patch.object(stochelo_patch, "execute_combinator_fetch", side_effect=_boom):
            assert list(q_union) == ["Minor Swing", "Nuages", "Orphan Chart"]
        assert stochelo.get_telemetry().fail_open_recoveries == 1


@pytest.mark.parametrize("bypass", ["disabled", "breaker"])
@pytest.mark.parametrize("cached", [True, False])
def test_runtime_fallback_respects_evaluated_queryset(bypass, cached):
    from django.db import transaction

    with transaction.atomic(), stochelo.patch_django():
        book = W22Book.objects.get(title="Minor Swing")
        rows = W22Book.objects.filter(pk=book.pk, pages=120 if cached else 121).order_by("pk")
        saved = list(rows)
        assert saved == ([book] if cached else [])
        W22Book.objects.filter(pk=book.pk).update(pages=121)
        if bypass == "disabled":
            stochelo.set_enabled(False)
        else:
            stochelo.configure_fail_open(enabled=True, threshold=1, cooldown=0)
            with mock.patch.object(stochelo_patch, "_execute_native_count", side_effect=RuntimeError):
                W22Book.objects.count()
            assert stochelo.is_circuit_breaker_open()

        expected = saved[0] if cached else None
        assert rows.first() is expected
        assert rows.contains(book) is cached
        assert async_to_sync(rows.acount)() == rows.count() == len(saved)
        assert async_to_sync(rows.aexists)() is rows.exists() is cached
        assert async_to_sync(rows.afirst)() is expected
        assert async_to_sync(rows.acontains)(book) is cached
        assert rows.all().exists() is not cached
        assert bool(rows.in_bulk()) is not cached
        transaction.set_rollback(True)


def test_kill_switch_subquery_union_iterator_deepcopy_and_async():
    import asyncio
    import copy
    from django.db.models import Exists, OuterRef, Subquery

    with stochelo.patch_django():
        # Build native objects while enabled
        base_qs = W22Book.objects.filter(published=True).order_by("id")
        sq_qs = W22Book.objects.filter(author_id=OuterRef("pk")).values("title")[:1]
        union_lhs = W22Book.objects.filter(pages__lte=120).order_by()
        union_rhs = W22Book.objects.filter(pages__gte=200).order_by()

        stochelo.set_enabled(False)
        stochelo.reset_telemetry()

        # iterator() on prebuilt native queryset while disabled
        iter_pks = [b.pk for b in base_qs.iterator()]
        assert len(iter_pks) == 4

        # deepcopy() on prebuilt native queryset while disabled
        cloned_qs = copy.deepcopy(base_qs)
        assert cloned_qs.count() == 4

        # union() and & / | on prebuilt native querysets while disabled
        assert union_lhs.union(union_rhs).count() == 3
        assert (union_lhs | union_rhs).count() == 3

        # Subquery / Exists constructed while disabled
        authors_with_books = list(
            W22Author.objects.filter(Exists(sq_qs))
            .annotate(first_book=Subquery(sq_qs))
            .order_by("id")
        )
        assert len(authors_with_books) == 3

        # Async read/write bypass while disabled (use file-backed SQLite for sync_to_async thread)
        with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
            async_db_path = tf.name
        async_alias = "w22_async_killswitch"
        cfg = dict(connections.databases["default"])
        cfg["NAME"] = async_db_path
        connections.databases[async_alias] = cfg
        try:
            with connections[async_alias].schema_editor() as editor:
                editor.create_model(W22Author)
                editor.create_model(W22Book)
            a_async = W22Author.objects.using(async_alias).create(name="AsyncAuth", country="NL")
            W22Book.objects.using(async_alias).create(
                title="Nuages", author=a_async, pages=200, published=True
            )
            W22Book.objects.using(async_alias).create(
                title="Minor Swing", author=a_async, pages=120, published=True
            )

            async def _check_async() -> None:
                assert await W22Book.objects.using(async_alias).filter(published=True).acount() == 2
                assert await W22Book.objects.using(async_alias).filter(title="Nuages").aexists() is True
                book = await W22Book.objects.using(async_alias).aget(title="Nuages")
                assert book.pages == 200
                tmp = await W22Book.objects.using(async_alias).acreate(
                    title="Async KillSwitch", pages=15
                )
                assert await W22Book.objects.using(async_alias).filter(pk=tmp.pk).aupdate(pages=16) == 1
                deleted, _ = await W22Book.objects.using(async_alias).filter(pk=tmp.pk).adelete()
                assert deleted == 1

            asyncio.run(_check_async())
            assert stochelo.get_telemetry().native_executions == 0
        finally:
            connections[async_alias].close()
            connections.databases.pop(async_alias, None)
            if os.path.exists(async_db_path):
                os.remove(async_db_path)
        stochelo.set_enabled(True)

