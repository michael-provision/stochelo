import datetime
from decimal import Decimal
import gc
import os
import tempfile
import threading
import uuid
import weakref

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.apps import apps
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.db import IntegrityError, connection, connections, models, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Count, F, Lookup, Q, Value
from django.db.models.query import QuerySet
from django.db.models.signals import post_init, post_save, pre_init, pre_save
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
import pytest

import stochelo
from stochelo._native import RustPgSession
from stochelo import telemetry as _telemetry
from stochelo.bridge import _build_create_fast_meta
from stochelo.schema import get_native_schema
from stochelo.wire import record_external_wire_execution


class HdaOrg(models.Model):
    name = models.CharField(max_length=64)
    region = models.CharField(max_length=32, default="na")
    verified = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_org"
        ordering = ["id"]


class HdaAuthor(models.Model):
    org = models.ForeignKey(HdaOrg, on_delete=models.CASCADE, related_name="authors")
    name = models.CharField(max_length=64)
    rank = models.IntegerField(default=1)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_author"
        ordering = ["id"]


class HdaTag(models.Model):
    label = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_tag"
        ordering = ["id"]


class HdaBook(models.Model):
    author = models.ForeignKey(HdaAuthor, on_delete=models.CASCADE, related_name="books")
    title = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    pages = models.IntegerField(default=100)
    rating = models.FloatField(null=True)
    published = models.BooleanField(default=True)
    tags = models.ManyToManyField(HdaTag, related_name="books")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_book"
        ordering = ["id"]


class HdaTzSchedule(models.Model):
    label = models.CharField(max_length=64)
    scheduled_at = models.DateTimeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_tz_schedule"
        ordering = ["id"]


class HdaTzTask(models.Model):
    schedule = models.ForeignKey(HdaTzSchedule, on_delete=models.CASCADE, null=True)
    title = models.CharField(max_length=64)
    priority = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_tz_task"
        ordering = ["id"]


_CALLABLE_SEQ = 0


def _next_seq_code() -> str:
    global _CALLABLE_SEQ
    _CALLABLE_SEQ += 1
    return f"SEQ-{_CALLABLE_SEQ}"


class HdaRichDefaults(models.Model):
    seq_code = models.CharField(max_length=32, default=_next_seq_code)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("10.50"))
    ext_uid = models.UUIDField(default=uuid.uuid4)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_rich_defaults"
        ordering = ["id"]


class HdaCustomQuerySet(QuerySet):
    clone_calls: list[str] = []
    inplace_calls: list[tuple[bool, tuple, dict]] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.custom_tag = "default-tag"
        self.audit_meta = {"source": "init"}

    def with_tag(self, tag: str) -> "HdaCustomQuerySet":
        clone = self._chain()
        clone.custom_tag = tag
        return clone

    def _clone(self):
        self.__class__.clone_calls.append("clone")
        c = super()._clone()
        c.custom_tag = self.custom_tag
        c.audit_meta = dict(self.audit_meta)
        return c

    def _filter_or_exclude_inplace(self, negate, args, kwargs):
        self.__class__.inplace_calls.append((negate, args, dict(kwargs)))
        return super()._filter_or_exclude_inplace(negate, args, kwargs)


class HdaExtraAttrQuerySet(QuerySet):
    def tagged(self, label: str) -> "HdaExtraAttrQuerySet":
        clone = self._chain()
        clone.user_extra_label = label
        return clone


class HdaCustomQsRecord(models.Model):
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    objects = HdaCustomQuerySet.as_manager()
    extra_objects = HdaExtraAttrQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_custom_qs_record"
        ordering = ["id"]


class HdaSignalRecord(models.Model):
    name = models.CharField(max_length=64)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_signal_record"
        ordering = ["id"]


class HdaBaseItem(models.Model):
    author = models.ForeignKey(HdaAuthor, on_delete=models.CASCADE, related_name="base_items")
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_base_item"
        ordering = ["id"]


class HdaSpecialItem(HdaBaseItem):
    badge = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_hda_special_item"
        ordering = ["id"]


HDA_MODELS = [
    HdaOrg,
    HdaAuthor,
    HdaTag,
    HdaBook,
    HdaTzSchedule,
    HdaTzTask,
    HdaRichDefaults,
    HdaCustomQsRecord,
    HdaSignalRecord,
    HdaBaseItem,
    HdaSpecialItem,
]

HDA_DROP_TABLES = [
    "stochelo_hda_special_item",
    "stochelo_hda_base_item",
    "stochelo_hda_book_tags",
    "stochelo_hda_book",
    "stochelo_hda_tag",
    "stochelo_hda_author",
    "stochelo_hda_org",
    "stochelo_hda_tz_task",
    "stochelo_hda_tz_schedule",
    "stochelo_hda_rich_defaults",
    "stochelo_hda_custom_qs_record",
    "stochelo_hda_signal_record",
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


def _pg_settings(engine: str) -> dict:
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


def _pg_dsn() -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    parts = [f"host='{host}'", f"port='{port}'", f"dbname='{POSTGRES_TEST_DATABASE}'"]
    if os.environ.get("PGUSER"):
        parts.append(f"user='{os.environ['PGUSER']}'")
    if os.environ.get("PGPASSWORD"):
        parts.append(f"password='{os.environ['PGPASSWORD']}'")
    return " ".join(parts)


def _pg_is_available() -> bool:
    try:
        sess = RustPgSession(_pg_dsn())
        ok = sess.ping()
        sess.close()
        return bool(ok)
    except Exception:
        return False


def _seed_library(alias: str) -> dict:
    o1 = HdaOrg.objects.using(alias).create(name="North Press", region="na", verified=True)
    o2 = HdaOrg.objects.using(alias).create(name="South House", region="eu", verified=False)
    a1 = HdaAuthor.objects.using(alias).create(org=o1, name="Ada", rank=1, active=True)
    a2 = HdaAuthor.objects.using(alias).create(org=o1, name="Grace", rank=2, active=True)
    a3 = HdaAuthor.objects.using(alias).create(org=o2, name="Linus", rank=3, active=False)
    t1 = HdaTag.objects.using(alias).create(label="systems")
    t2 = HdaTag.objects.using(alias).create(label="compilers")
    b1 = HdaBook.objects.using(alias).create(
        author=a1, title="Engines", code="B001", pages=240, rating=4.8, published=True
    )
    b2 = HdaBook.objects.using(alias).create(
        author=a1, title="Notes", code="B002", pages=120, rating=None, published=True
    )
    b3 = HdaBook.objects.using(alias).create(
        author=a2, title="Compilers", code="B003", pages=310, rating=4.9, published=False
    )
    b4 = HdaBook.objects.using(alias).create(
        author=a3, title="Kernels", code="B004", pages=420, rating=4.7, published=True
    )
    b1.tags.add(t1, t2)
    b3.tags.add(t2)
    b4.tags.add(t1)
    return {
        "orgs": [o1, o2],
        "authors": [a1, a2, a3],
        "tags": [t1, t2],
        "books": [b1, b2, b3, b4],
    }


@pytest.fixture(scope="module", autouse=True)
def _create_default_tables():
    with connection.schema_editor() as editor:
        for mdl in HDA_MODELS:
            editor.create_model(mdl)
    yield
    with connection.schema_editor() as editor:
        for mdl in reversed(HDA_MODELS):
            editor.delete_model(mdl)


@pytest.fixture(autouse=True)
def _clean_default_tables():
    HdaBook.objects.all().delete()
    HdaTag.objects.all().delete()
    HdaAuthor.objects.all().delete()
    HdaOrg.objects.all().delete()
    HdaTzTask.objects.all().delete()
    HdaTzSchedule.objects.all().delete()
    HdaRichDefaults.objects.all().delete()
    HdaCustomQsRecord.objects.all().delete()
    HdaSignalRecord.objects.all().delete()
    stochelo.set_telemetry_hook(None)
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()


def test_counts_prepare_only_modified_projections(monkeypatch):
    from stochelo import patch

    _seed_library("default")
    prepared = []
    count_plan = patch.prepare_count_plan
    exists_plan = patch.prepare_exists_plan

    def prepare_count(qs, plan):
        prepared.append("count")
        return count_plan(qs, plan)

    def prepare_exists(qs, plan):
        prepared.append("exists")
        return exists_plan(qs, plan)

    with stochelo.patch_django():
        monkeypatch.setattr(patch, "prepare_count_plan", prepare_count)
        monkeypatch.setattr(patch, "prepare_exists_plan", prepare_exists)
        authors = HdaAuthor.objects.filter(rank__gt=0)
        assert authors.count() == 3
        assert authors.exists()
        assert not prepared
        assert authors[1:2].count() == 1
        assert prepared == ["count"]
        prepared.clear()
        groups = authors.order_by().values("org_id").annotate(n=models.Count("id"))
        owners = authors.order_by().values("org_id").distinct()
        for qs in (groups, owners):
            assert qs.count() == 2
            assert qs.exists()
            assert not qs[2:3].exists()
            assert prepared == ["count", "exists", "exists"]
            prepared.clear()


def test_lock_free_telemetry_reset_hooks_suppression_and_concurrency():
    stochelo.set_telemetry_hook(None)
    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    assert _telemetry._TELEMETRY_SLOW_PATH is False

    _telemetry.record_native_execution()
    _telemetry.record_native_execution(empty_short_circuit=True)
    _telemetry.record_fallback_execution("sample_reason")
    snap = stochelo.get_telemetry()
    assert snap.native_executions == 2
    assert snap.native_empty_short_circuits == 1
    assert snap.fallback_executions == 1
    assert snap.fallback_reasons == {"sample_reason": 1}
    assert snap.total_executions == 3

    events: list[dict] = []
    stochelo.set_telemetry_hook(events.append)
    assert _telemetry._TELEMETRY_SLOW_PATH is True
    _telemetry.record_native_execution()
    _telemetry.record_native_execution(empty_short_circuit=True)
    _telemetry.record_fallback_execution("hook_reason")
    assert events == [
        {"event": "native_execution", "empty_short_circuit": False},
        {"event": "native_execution", "empty_short_circuit": True},
        {"event": "fallback_execution", "reason": "hook_reason"},
    ]

    with _telemetry.suppress_telemetry():
        assert _telemetry.is_telemetry_suppressed() is True
        with _telemetry.suppress_telemetry():
            assert _telemetry.is_telemetry_suppressed() is True
            _telemetry.record_native_execution()
            _telemetry.record_fallback_execution("suppressed_reason")
        assert _telemetry.is_telemetry_suppressed() is True
        _telemetry.record_native_execution(empty_short_circuit=True)
    assert _telemetry.is_telemetry_suppressed() is False
    assert len(events) == 3

    stochelo.set_telemetry_hook(None)
    assert _telemetry._TELEMETRY_SLOW_PATH is False
    assert _telemetry._SUPPRESS_ACTIVE_THREADS == 0

    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()

    n_threads = 8
    n_per_thread = 5000
    barrier = threading.Barrier(n_threads)

    def _worker(tid: int) -> None:
        barrier.wait()
        for i in range(n_per_thread):
            _telemetry.record_native_execution(empty_short_circuit=(i % 10 == 0))
            record_external_wire_execution()
            if tid == 0 and i == 100:
                with _telemetry.suppress_telemetry():
                    _telemetry.record_native_execution()

    threads = [threading.Thread(target=_worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final_snap = stochelo.get_telemetry()
    final_wire = stochelo.get_wire_telemetry()
    assert final_snap.native_executions == n_threads * n_per_thread
    assert final_snap.native_empty_short_circuits == n_threads * (n_per_thread // 10)
    assert final_wire.direct_wire_executions == n_threads * n_per_thread
    assert _telemetry._TELEMETRY_SLOW_PATH is False
    assert _telemetry._SUPPRESS_ACTIVE_THREADS == 0

    stochelo.reset_telemetry()
    stochelo.reset_wire_telemetry()
    assert stochelo.get_telemetry().native_executions == 0
    assert stochelo.get_wire_telemetry().direct_wire_executions == 0


@pytest.mark.parametrize("name, expected", [("filter", 0), ("exclude", 1)])
def test_default_manager_reuses_only_its_new_queryset(monkeypatch, name, expected):
    import stochelo.patch as patch

    orgs = _seed_library("default")["orgs"]
    original = getattr(models.Manager, name)
    manager = HdaOrg.objects.db_manager("default", hints={"instance": orgs[0]})
    clones = []
    clone = patch._clone_native_queryset

    def observe(qs, *args, **kwargs):
        clones.append(qs)
        return clone(qs, *args, **kwargs)

    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        monkeypatch.setattr(patch, "_clone_native_queryset", observe)
        apply = getattr(manager, name)
        rows = apply(pk__in=iter([orgs[0].pk]))
        assert not clones
        assert rows._db == "default" and rows._hints == manager._hints
        shared = manager.all()
        monkeypatch.setattr(manager, "get_queryset", lambda: shared)
        separate = apply(verified=True)
        assert separate is not shared
    assert not queries
    assert getattr(models.Manager, name) is original
    assert list(rows) == list(separate) == [orgs[expected]]
    assert list(shared) == orgs
    assert list(apply(verified=True)) == [orgs[expected]]


def test_manager_using_keeps_database_choice_local_to_the_new_queryset(monkeypatch):
    from stochelo import patch

    orgs = _seed_library("default")["orgs"]
    manager = HdaOrg.objects.db_manager("unavailable", hints={"instance": orgs[0]})
    original = models.Manager.using
    clones = []
    clone = patch._clone_native_queryset

    def observe(qs, *args, **kwargs):
        clones.append(qs)
        return clone(qs, *args, **kwargs)

    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        assert models.Manager.using.__wrapped__ is QuerySet.using
        monkeypatch.setattr(patch, "_clone_native_queryset", observe)
        first = manager.using("default")
        second = manager.using(alias=None)
        assert not clones
        assert first is not second and first._db == "default" and second._db is None
        assert first._hints == second._hints == manager._hints
        assert manager._db == "unavailable"
        with pytest.raises(TypeError):
            manager.using()
        with pytest.raises(TypeError):
            manager.using("default", alias="default")
        with pytest.raises(TypeError):
            manager.using(database="default")
        with monkeypatch.context() as scoped:
            chain = QuerySet._chain

            def custom(qs):
                result = chain(qs)
                result.source_db = qs._db
                return result

            scoped.setattr(QuerySet, "_chain", custom)
            routed = manager.using("default")
            assert routed.source_db == "unavailable" and routed._db == "default"
        shared = manager.all()
        monkeypatch.setattr(manager, "get_queryset", lambda: shared)
        other = manager.using("default")
        assert other is not shared and shared._db == "unavailable"
    assert not queries
    assert models.Manager.using is original
    assert list(first) == list(second) == list(other) == orgs


def test_manager_none_keeps_independent_querysets_and_call_signature(monkeypatch):
    import stochelo.patch as patch

    orgs = _seed_library("default")["orgs"]
    original = models.Manager.none
    manager = HdaOrg.objects.db_manager("default", hints={"instance": orgs[0]})
    clones = []
    clone = patch._clone_native_queryset

    def observe(qs, *args, **kwargs):
        clones.append(qs)
        return clone(qs, *args, **kwargs)

    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        monkeypatch.setattr(patch, "_clone_native_queryset", observe)
        empty = manager.none()
        assert not clones
        assert empty._db == "default" and empty._hints == manager._hints
        with pytest.raises(TypeError):
            manager.none(True)
        with pytest.raises(TypeError):
            manager.none(region="eu")
        shared = manager.all()
        monkeypatch.setattr(manager, "get_queryset", lambda: shared)
        separate = manager.none()
        assert separate is not shared
        assert not separate.exists()
    assert not queries
    assert models.Manager.none is original
    assert list(empty) == list(separate) == []
    assert list(shared) == orgs


@pytest.mark.parametrize("method", ["filter", "exclude"])
def test_manager_filter_dispatch_on_fresh_and_custom_querysets(monkeypatch, method):
    from stochelo import patch

    orgs = _seed_library("default")["orgs"]
    with stochelo.patch_django(), monkeypatch.context() as scoped:
        seen = []
        dispatch = patch._patched_filter_or_exclude_inplace

        def observe(qs, *args):
            seen.append(qs)
            return dispatch(qs, *args)

        scoped.setattr(patch, "_patched_filter_or_exclude_inplace", observe)
        build = getattr(HdaOrg.objects, method)
        first = build(verified=True)
        assert not seen
        init = QuerySet.__init__

        def custom(self, *args, **kwargs):
            init(self, *args, **kwargs)
            self._hints["custom"] = True

        scoped.setattr(QuerySet, "__init__", custom)
        second = build(verified=True)
        assert second._hints == {"custom": True}
        assert not first._hints
    assert list(first) == list(second) == (orgs[:1] if method == "filter" else orgs[1:])


@pytest.mark.parametrize("before_install", [False, True])
def test_manager_respects_replaced_queryset_factory(monkeypatch, before_install):
    orgs = _seed_library("default")["orgs"]
    shared = HdaOrg.objects.all()
    if before_install:
        monkeypatch.setattr(models.Manager, "get_queryset", lambda self: shared)
    with stochelo.patch_django():
        if not before_install:
            monkeypatch.setattr(models.Manager, "get_queryset", lambda self: shared)
        assert list(HdaOrg.objects.filter(region="eu")) == orgs[1:]
        assert list(HdaOrg.objects.exclude(region="eu")) == orgs[:1]
        assert list(shared) == orgs


def test_manager_filter_uses_custom_queryset_methods(monkeypatch):
    orgs = _seed_library("default")["orgs"]

    class PartialQuerySet(QuerySet):
        def filter(self, *args, **kwargs):
            return super().filter(*args, region="eu", **kwargs)

    manager = HdaOrg.objects.db_manager()
    with stochelo.patch_django():
        monkeypatch.setattr(manager, "_queryset_class", PartialQuerySet)
        assert list(manager.filter()) == orgs[1:]
        stochelo.set_enabled(False)
        try:
            assert list(HdaOrg.objects.filter(verified=True)) == orgs[:1]
        finally:
            stochelo.set_enabled(True)


def test_local_reads_inherit_empty_state_and_clear_related_state():
    north, south = _seed_library("default")["orgs"]
    with stochelo.patch_django():
        filtered = HdaOrg.objects.filter(pk__in=[north.pk, south.pk])
        names = filtered.order_by("-pk").values_list("name", flat=True)
        for qs in (filtered, names, names.filter(verified=False), names.order_by()):
            assert "_native_state_mask" not in vars(qs)
            assert "_native_select_related" not in vars(qs)
            assert "_native_order_joins" not in vars(qs)
        assert list(names) == [south.name, north.name]
        assert list(filtered) == [north, south]

        joined = HdaAuthor.objects.select_related("org").order_by("org__name")
        assert joined._native_order_joins
        assert joined._native_select_related
        local = joined.order_by("-name").values_list("name", flat=True)
        assert not local._native_order_joins
        assert not local._native_select_related
        assert joined._native_order_joins
        assert joined._native_select_related
        assert list(local) == ["Linus", "Grace", "Ada"]
    assert list(names.all()) == [south.name, north.name]


def test_install_uninstall_restores_queryset_and_base_wrapper():
    assert not stochelo.is_installed()
    assert "_native_state_mask" not in QuerySet.__dict__
    assert "_stochelo_is_unified_backend" not in BaseDatabaseWrapper.__dict__

    with stochelo.patch_django():
        assert "_native_state_mask" in QuerySet.__dict__
        assert BaseDatabaseWrapper.__dict__.get("_stochelo_is_unified_backend") is False

    assert "_native_state_mask" not in QuerySet.__dict__
    assert "_stochelo_is_unified_backend" not in BaseDatabaseWrapper.__dict__


@pytest.mark.parametrize("action", ["all", "filter", "update", "delete"])
def test_prefetched_reverse_filter_resolves_the_parent_on_first_use(action):
    data = _seed_library("default")
    north, south = data["orgs"]
    original = list(north.authors.order_by("pk").values_list("pk", flat=True))
    other = list(south.authors.order_by("pk").values_list("pk", flat=True))
    with stochelo.patch_django():
        parent = HdaOrg.objects.prefetch_related("authors").get(pk=north.pk)
        authors = parent.authors.all()
        parent.pk = south.pk
        with CaptureQueriesContext(connection) as queries:
            assert sorted(author.pk for author in authors) == original
        assert len(queries) == 0
        if action == "update":
            assert authors.update(name="changed") == len(other)
        elif action == "delete":
            authors.delete()
        else:
            fresh = authors.all() if action == "all" else authors.filter(pk__gt=0)
            assert list(fresh.order_by("pk").values_list("pk", flat=True)) == other
            parent.pk = north.pk
            assert list(authors.all().order_by("pk").values_list("pk", flat=True)) == other
    assert list(north.authors.order_by("pk").values_list("pk", flat=True)) == original
    if action == "update":
        assert list(HdaAuthor.objects.filter(name="changed").values_list("pk", flat=True)) == other
    if action == "delete":
        assert not south.authors.exists()


@pytest.mark.parametrize("context", [True, False])
def test_lazy_querysets_survive_uninstall_without_running_sql(context):
    import copy

    class Unhashable(QuerySet):
        __hash__ = None

    data = _seed_library("default")
    north, south = data["orgs"]
    before = HdaOrg.objects.filter(region="na")
    original = QuerySet.query

    def build():
        filtered = HdaOrg.objects.filter(verified=True)
        recovered = before.order_by("name")
        custom = Unhashable(model=HdaOrg).filter(region="eu")
        grouped = HdaOrg.objects.annotate(total=Count("authors")).order_by("total")
        values = grouped.values_list("name", "total")[:1]
        combined = filtered.order_by().union(custom.order_by()).order_by("name")
        return filtered, recovered, custom, values, combined, copy.deepcopy(filtered)

    with CaptureQueriesContext(connection) as queries:
        if context:
            with stochelo.patch_django():
                with stochelo.patch_django():
                    retained = build()
                assert retained[0]._query is None
        else:
            stochelo.install()
            try:
                retained = build()
                assert retained[0]._query is None
            finally:
                stochelo.uninstall()
    assert len(queries) == 0
    assert QuerySet.query is original
    filtered, recovered, custom, values, combined, cloned = retained
    assert filtered.exists()
    assert list(recovered) == list(cloned) == [north]
    assert list(custom) == [south]
    assert list(values) == [(south.name, 1)]
    assert list(combined) == [north, south]
    assert filtered.update(name="changed") == 1
    south.refresh_from_db()
    assert south.name == "South House"
    assert HdaOrg.objects.get(pk=north.pk).name == "changed"


@pytest.mark.parametrize("relation", ["authors", "tags"])
def test_prefetched_querysets_keep_results_and_filters_on_patch_exit(relation):
    data = _seed_library("default")
    parent = data["orgs"][0] if relation == "authors" else data["books"][0]
    with stochelo.patch_django():
        obj = type(parent).objects.prefetch_related(relation).get(pk=parent.pk)
        items = getattr(obj, relation).all()
        assert items._result_cache is not None
    with CaptureQueriesContext(connection) as queries:
        assert len(list(items)) == 2
    assert len(queries) == 0
    assert set(items.all().values_list("pk", flat=True)) == set(
        getattr(parent, relation).values_list("pk", flat=True)
    )


def test_materialized_queryset_can_be_pickled_after_patch_exit():
    import pickle

    north, _ = _seed_library("default")["orgs"]
    with stochelo.patch_django():
        qs = HdaOrg.objects.filter(verified=True)
        qs.query.add_ordering("-name")
    restored = pickle.loads(pickle.dumps(qs))
    assert list(restored) == [north]


def test_patch_exit_releases_dead_querysets_and_preserves_live_subqueries():
    from django.db.models import Exists, OuterRef

    north, _ = _seed_library("default")["orgs"]
    with stochelo.patch_django():
        temporary = HdaOrg.objects.filter(verified=False)
        discarded = weakref.ref(temporary)
        del temporary
        gc.collect()
        assert discarded() is None
        matching = HdaAuthor.objects.filter(org=OuterRef("pk"), active=True)
        retained = HdaOrg.objects.filter(Exists(matching))
    assert list(retained) == [north]


@pytest.mark.parametrize("prefetched", [True, False])
def test_queryset_exit_keeps_deferred_reverse_filter(prefetched):
    north, south = _seed_library("default")["orgs"]
    with stochelo.patch_django():
        if prefetched:
            north = HdaOrg.objects.prefetch_related("authors").get(pk=north.pk)
        related = north.authors.all()
    north.pk = south.pk
    assert related.all().update(rank=42) == 1
    assert list(HdaAuthor.objects.order_by("pk").values_list("rank", flat=True)) == [1, 2, 42]


@pytest.mark.parametrize("instance", [True, False])
@pytest.mark.parametrize("action", ["update", "delete", "chain"])
def test_live_lookup_change_preserves_the_existing_filter(instance, action):
    from django.db.models.query_utils import RegisterLookupMixin
    from django.test.utils import register_lookup

    class MatchAll(Lookup):
        lookup_name = "gt"

        def as_sql(self, compiler, connection):
            return "1 = 1", []

    _seed_library("default")
    field = HdaAuthor._meta.get_field("name") if instance else models.CharField
    original = RegisterLookupMixin.__dict__["register_lookup"]
    with stochelo.patch_django():
        target = HdaAuthor.objects.filter(name__gt="Grace")
        assert target._query is None
        with register_lookup(field, MatchAll):
            assert target._query is None
            assert HdaAuthor.objects.filter(name__gt="Z").count() == 3
            if action == "delete":
                assert target.delete()[1][HdaAuthor._meta.label] == 1
            elif action == "update":
                assert target.extra(where=["1=1"]).update(rank=42) == 1
            else:
                assert list(target.filter(name__gt="Z").values_list("name", flat=True)) == ["Linus"]
    assert RegisterLookupMixin.__dict__["register_lookup"] is original
    assert list(HdaAuthor.objects.filter(rank__lt=3).values_list("name", flat=True)) == ["Ada", "Grace"]
    if action == "update":
        assert HdaAuthor.objects.get(name="Linus").rank == 42


@pytest.mark.parametrize("registry_change", ["available", "installed"])
def test_preserve_lookup_before_related_app_is_hidden(registry_change):
    from django.apps.registry import Apps

    class MatchNone(Lookup):
        lookup_name = "gt"

        def as_sql(self, compiler, connection):
            return "1 = 0", []

    data = _seed_library("default")
    original = getattr(Apps, f"set_{registry_change}_apps")
    with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
        retained = HdaOrg.objects.filter(authors__name__gt="Grace")
        assert retained._query is None
        getattr(apps, f"set_{registry_change}_apps")([])
        try:
            HdaOrg._meta._expire_cache()
            models.CharField.register_lookup(MatchNone)
        finally:
            getattr(apps, f"unset_{registry_change}_apps")()
        try:
            assert len(queries) == 0
            assert not HdaOrg.objects.filter(authors__name__gt="Grace").exists()
            assert list(retained.extra(where=["1=1"])) == [data["orgs"][1]]
        finally:
            models.CharField._unregister_lookup(MatchNone)
    assert getattr(Apps, f"set_{registry_change}_apps") is original


def test_multiple_column_ordering_preserves_joined_and_expression_terms(monkeypatch):
    from stochelo import patch

    _seed_library("default")
    mixed = [
        ("active", term, "pk")
        for term in ("-org__name", "-org", F("name").desc(), (F("rank") + Value(1)).desc())
    ]
    expected = [list(HdaAuthor.objects.order_by(*terms)) for terms in mixed]
    resolved = []
    original = patch.build_native_order_by

    def observe(schema, terms, *args, **kwargs):
        resolved.append(terms)
        return original(schema, terms, *args, **kwargs)

    with stochelo.patch_django():
        joined = HdaAuthor.objects.order_by("org__name")
        monkeypatch.setattr(patch, "build_native_order_by", observe)
        local = joined.order_by("org_id", "-rank", "pk")
        assert not resolved
        assert joined._native_order_joins and not local._native_order_joins
        assert list(local.values_list("name", flat=True)) == ["Grace", "Ada", "Linus"]
        assert [author.name for author in local.reverse()] == ["Linus", "Ada", "Grace"]
        for terms, authors in zip(mixed, expected, strict=True):
            ordered = local.order_by(*terms)
            assert terms in resolved
            assert list(ordered) == authors
    assert [author.name for author in local.all()] == ["Grace", "Ada", "Linus"]


def test_annotated_ordering_preserves_shadowed_columns(monkeypatch):
    from stochelo import patch

    _seed_library("default")
    authors = HdaAuthor.objects
    expected = list(authors.values("name").annotate(rank=F("rank") * -1).order_by("-rank", "name"))
    resolved = []
    original = patch.build_native_order_by

    def observe(schema, terms, *args, **kwargs):
        resolved.append(terms)
        return original(schema, terms, *args, **kwargs)

    with stochelo.patch_django():
        base = authors.annotate(score=F("rank") + 1).order_by("org__name")
        shadowed = authors.values("name").annotate(rank=F("rank") * -1)
        monkeypatch.setattr(patch, "build_native_order_by", observe)
        ordered = base.order_by("org_id", "-rank", "pk")
        assert not resolved
        assert base._native_order_joins and not ordered._native_order_joins
        assert [obj.name for obj in ordered] == ["Grace", "Ada", "Linus"]
        assert list(shadowed.order_by("-rank", "name")) == expected
        assert ("-rank", "name") in resolved
    assert [obj.name for obj in ordered.all()] == ["Grace", "Ada", "Linus"]


def test_local_projection_keeps_order_without_reading_query_history(monkeypatch):
    from stochelo import patch

    north, south = _seed_library("default")["orgs"]
    scanned = []
    ordering_terms = patch._ordering_terms

    def observe(ops):
        result = ordering_terms(ops)
        scanned.append(result)
        return result

    with stochelo.patch_django():
        monkeypatch.setattr(patch, "_ordering_terms", observe)
        ordered = HdaOrg.objects.order_by("-pk").filter(pk__in=(north.pk, south.pk))
        names = ordered.values_list("name", flat=True)
        regions = ordered.values("region")
        assert not scanned
        assert list(names) == [south.name, north.name]
        assert list(regions) == [{"region": south.region}, {"region": north.region}]
        assert list(ordered) == [south, north]
        scanned.clear()
        authors = HdaAuthor.objects.order_by("org", "-rank").values_list("name", flat=True)
        assert ("org", "-rank") in scanned
        assert list(authors) == ["Grace", "Ada", "Linus"]


def test_live_lookup_change_keeps_the_projection_after_unregister():
    from django.db.models.functions import Length
    from django.test.utils import register_lookup

    _seed_library("default")
    with CaptureQueriesContext(connection) as queries, stochelo.patch_django():
        with register_lookup(models.CharField, Length):
            names = HdaAuthor.objects.filter(name__length=5).values_list("name__length", flat=True)
    assert len(queries) == 0
    assert list(names) == [5, 5]


@pytest.mark.parametrize("body_fails", [True, False])
def test_queryset_exit_restores_hooks_after_replay_error(monkeypatch, body_fails):
    from stochelo import patch

    north, _ = _seed_library("default")["orgs"]
    original = QuerySet.query
    build = patch._build_django_query_from_native

    def fail_one(qs, **kwargs):
        if qs is broken:
            raise ValueError("replay failed")
        return build(qs, **kwargs)

    with pytest.raises(RuntimeError if body_fails else ValueError) as error:
        with stochelo.patch_django():
            retained = HdaOrg.objects.filter(verified=True)
            broken = HdaOrg.objects.filter(verified=False)
            monkeypatch.setattr(patch, "_build_django_query_from_native", fail_one)
            if body_fails:
                raise RuntimeError("operation failed")
    if body_fails:
        assert "replay failed" in error.value.__notes__[0]
    else:
        assert str(error.value) == "replay failed"
    assert QuerySet.query is original
    assert not stochelo.is_installed()
    assert list(retained) == [north]


def test_queryset_indexing_across_repeated_patch_cycles():
    original = QuerySet.__getitem__

    def limited():
        return HdaOrg.objects.order_by("id")[slice(0, 1)]

    for _ in range(48):
        with stochelo.patch_django(accelerate_migrations=False, accelerate_post_migrate=False):
            HdaOrg.objects.all()

    for _ in range(8):
        result = limited()
        assert QuerySet.__getitem__ is original
        assert not hasattr(result, "_native_plan")
        assert result.query.high_mark == 1
        with stochelo.patch_django():
            patched = limited()
            assert patched._native_plan is not None
            assert patched.query.high_mark == 1

    assert QuerySet.__getitem__ is original
    assert limited().query.high_mark == 1


def test_custom_queryset_cloning_isolation_and_fast_in_filter():
    r1 = HdaCustomQsRecord.objects.create(name="alpha", score=10, active=True)
    r2 = HdaCustomQsRecord.objects.create(name="beta", score=20, active=True)
    r3 = HdaCustomQsRecord.objects.create(name="gamma", score=30, active=False)

    with stochelo.patch_django():
        HdaCustomQuerySet.clone_calls.clear()
        HdaCustomQuerySet.inplace_calls.clear()

        base = HdaCustomQsRecord.objects.all()
        tagged = base.with_tag("v1")
        filtered = tagged.filter(active=True)
        sibling = tagged.filter(score=30)

        assert base.custom_tag == "default-tag"
        assert tagged.custom_tag == "v1"
        assert filtered.custom_tag == "v1"
        assert sibling.custom_tag == "v1"
        assert len(HdaCustomQuerySet.clone_calls) >= 3
        assert len(HdaCustomQuerySet.inplace_calls) >= 2

        assert [r.name for r in filtered.order_by("id")] == ["alpha", "beta"]
        assert [r.name for r in sibling.order_by("id")] == ["gamma"]
        assert [r.name for r in tagged.order_by("id")] == ["alpha", "beta", "gamma"]

        # Subclass without custom _clone: extra instance attrs on __dict__ preserved across clones
        extra_base = HdaCustomQsRecord.extra_objects.all().tagged("custom-meta")
        extra_child = extra_base.filter(score__in=[10, 30]).order_by("id")
        assert extra_child.user_extra_label == "custom-meta"
        assert [r.name for r in extra_child] == ["alpha", "gamma"]
        # Parent stays untouched and uncached
        assert extra_base._result_cache is None
        assert [r.name for r in extra_base.order_by("id")] == ["alpha", "beta", "gamma"]

        # Fast id__in / pk__in path + mutation isolation + edge cases
        stochelo.reset_telemetry()
        ids = [r1.pk, r3.pk]
        qs_in = HdaCustomQsRecord.extra_objects.filter(id__in=ids).order_by("id")
        ids.append(r2.pk)
        assert [r.pk for r in qs_in] == [r1.pk, r3.pk]
        assert [r.pk for r in HdaCustomQsRecord.extra_objects.exclude(pk__in=(r2.pk,)).order_by("id")] == [
            r1.pk,
            r3.pk,
        ]
        assert list(HdaCustomQsRecord.extra_objects.filter(id__in=[])) == []
        assert [
            r.pk
            for r in HdaCustomQsRecord.extra_objects.filter(id__in=[r2.pk, None]).order_by("id")
        ] == [r2.pk]
        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 4
        assert snap.fallback_executions == 0

        # Passing a QuerySet to field__in must NOT eagerly evaluate the subquery
        stochelo.reset_telemetry()
        sub_qs = HdaCustomQsRecord.extra_objects.filter(active=True).values("id")
        outer_qs = HdaCustomQsRecord.extra_objects.filter(id__in=sub_qs).order_by("id")
        assert sub_qs._result_cache is None
        assert [r.pk for r in outer_qs] == [r1.pk, r2.pk]
        assert sub_qs._result_cache is None
        sub_snap = stochelo.get_telemetry()
        assert sub_snap.native_executions == 1
        assert sub_snap.fallback_executions == 0

        # Live custom lookup registration must bypass fast in path cleanly
        class CustomNoMatchIn(Lookup):
            lookup_name = "in"

            def get_prep_lookup(self):
                return self.rhs

            def as_sql(self, compiler, connection):
                return "1 = 0", []

        score_field = HdaCustomQsRecord._meta.get_field("score")
        score_field.register_lookup(CustomNoMatchIn)
        try:
            assert list(HdaCustomQsRecord.extra_objects.filter(score__in=[10, 20])) == []
        finally:
            score_field._unregister_lookup(CustomNoMatchIn)


def test_fast_get_first_last_update_delete_and_atomic_rollback():
    seeded = _seed_library("default")
    b1, b2, b3, b4 = seeded["books"]

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert HdaBook.objects.get(pk=b1.pk).title == "Engines"
        assert HdaBook.objects.get(code="B003").pk == b3.pk
        with pytest.raises(HdaBook.DoesNotExist):
            HdaBook.objects.get(pk=999999)
        with pytest.raises(HdaBook.MultipleObjectsReturned):
            HdaBook.objects.get(published=True)

        assert HdaBook.objects.first().pk == b1.pk
        assert HdaBook.objects.last().pk == b4.pk
        assert HdaBook.objects.filter(published=False).first().pk == b3.pk
        assert HdaBook.objects.filter(published=False).last().pk == b3.pk
        assert HdaBook.objects.filter(pages=99999).first() is None
        assert HdaBook.objects.filter(pages=99999).last() is None

        # in_bulk reuses single connection resolution
        bulk_map = HdaBook.objects.in_bulk([b1.pk, b4.pk])
        assert set(bulk_map) == {b1.pk, b4.pk}

        # Atomic rollback marking on IntegrityError inside create() and update()
        with transaction.atomic():
            with pytest.raises(IntegrityError):
                HdaBook.objects.create(
                    author_id=b1.author_id,
                    title="Dup",
                    code="B001",
                    pages=50,
                    published=True,
                )
            assert connection.needs_rollback is True
            connection.needs_rollback = False

        with transaction.atomic():
            with pytest.raises(IntegrityError):
                HdaBook.objects.filter(pk=b2.pk).update(code="B001")
            assert connection.needs_rollback is True
            connection.needs_rollback = False

        # Atomic delete inside atomic block
        with transaction.atomic():
            cnt, details = HdaBook.objects.filter(pk=b2.pk).delete()
            assert cnt == 1
            assert details == {HdaBook._meta.label: 1}
        assert not HdaBook.objects.filter(pk=b2.pk).exists()

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 10
        assert snap.fallback_executions == 0


def test_mti_select_related_and_prefetched_first_cache():
    seeded = _seed_library("default")
    a1 = seeded["authors"][0]
    special = HdaSpecialItem.objects.create(author=a1, label="Edition", badge="gold")

    with stochelo.patch_django():
        # 1) MTI child model select_related over parent-inherited FK (__mti_0 parent join key)
        with CaptureQueriesContext(connection) as ctx:
            fetched = HdaSpecialItem.objects.select_related("author", "author__org").get(
                pk=special.pk
            )
            assert fetched.label == "Edition"
            assert fetched.badge == "gold"
            assert fetched.author.name == "Ada"
            assert fetched.author.org.name == "North Press"
        assert len(ctx) == 1

        # 2) Nested prefetch_related: .first() on prefetched reverse-FK queryset hits cache (0 queries)
        authors = list(
            HdaAuthor.objects.prefetch_related("books", "books__author").order_by("id")
        )
        with CaptureQueriesContext(connection) as ctx:
            first_book = authors[0].books.first()
            assert first_book is not None
            assert first_book.title == "Engines"
            assert first_book.author.name == "Ada"
        assert len(ctx) == 0

        # 3) M2M prefetch_related: .first() on prefetched M2M queryset hits cache (0 queries)
        books = list(HdaBook.objects.prefetch_related("tags").order_by("id"))
        with CaptureQueriesContext(connection) as ctx:
            first_tag = books[0].tags.first()
            assert first_tag is not None
            assert first_tag.label == "systems"
        assert len(ctx) == 0

        # 4) Evaluated ordered QuerySet: .first() reads _result_cache directly (0 queries)
        evaluated = HdaBook.objects.order_by("id")
        rows = list(evaluated)
        with CaptureQueriesContext(connection) as ctx:
            assert evaluated.first().pk == rows[0].pk
        assert len(ctx) == 0


def test_fast_prepare_create_payload_equivalence_and_signals():
    org = HdaOrg.objects.create(name="FastOrg")
    author = HdaAuthor.objects.create(org=org, name="FastAuthor")

    book_schema = get_native_schema(HdaBook)
    assert book_schema is not None
    fast_meta = _build_create_fast_meta(book_schema)
    assert fast_meta.eligible is True

    rich_schema = get_native_schema(HdaRichDefaults)
    assert rich_schema is not None
    assert _build_create_fast_meta(rich_schema).eligible is False

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        # Fast path: all primitive + FK attname + omitted defaults
        b_fast = HdaBook.objects.create(
            author_id=author.pk,
            title="FastBook",
            code="FAST-1",
        )
        assert b_fast.pk is not None
        assert b_fast.pages == 100
        assert b_fast.published is True
        assert b_fast.rating is None

        # Explicit PK on fast path
        b_exp = HdaBook.objects.create(
            pk=b_fast.pk + 50,
            author_id=author.pk,
            title="ExplicitPk",
            code="FAST-2",
            pages=250,
            rating=3.5,
            published=False,
        )
        assert b_exp.pk == b_fast.pk + 50
        assert b_exp.rating == 3.5
        assert b_exp.published is False

        # FK model instance kwarg caches relation
        b_fk = HdaBook.objects.create(
            author=author,
            title="FkObjBook",
            code="FAST-3",
        )
        assert b_fk.author_id == author.pk
        assert b_fk._state.fields_cache["author"] is author

        # Rich model with callable default, Decimal, UUID, auto_now / auto_now_add
        r1 = HdaRichDefaults.objects.create()
        r2 = HdaRichDefaults.objects.create(amount=Decimal("42.25"))
        assert r1.seq_code != r2.seq_code
        assert r1.amount == Decimal("10.50")
        assert r2.amount == Decimal("42.25")
        assert r1.ext_uid != r2.ext_uid
        assert r1.created_at is not None and r1.updated_at is not None

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 5
        assert snap.fallback_executions == 0

        # post_save, pre_save, and post_init signals still fire accurately
        sig_log: list[str] = []

        def on_pre_save(sender, instance, **kwargs):
            sig_log.append(f"pre_save:{instance.name}")

        def on_post_save(sender, instance, created, **kwargs):
            sig_log.append(f"post_save:{instance.name}:{created}")

        def on_post_init(sender, instance, **kwargs):
            sig_log.append(f"post_init:{instance.name}")

        post_save.connect(on_post_save, sender=HdaSignalRecord)
        try:
            s1 = HdaSignalRecord.objects.create(name="sig1", score=1)
            assert sig_log == ["post_save:sig1:True"]
            assert s1.pk is not None

            sig_log.clear()
            pre_save.connect(on_pre_save, sender=HdaSignalRecord)
            post_init.connect(on_post_init, sender=HdaSignalRecord)
            s2 = HdaSignalRecord.objects.create(name="sig2", score=2)
            assert s2.pk is not None
            assert "pre_save:sig2" in sig_log
            assert "post_save:sig2:True" in sig_log
            assert "post_init:sig2" in sig_log
        finally:
            post_save.disconnect(on_post_save, sender=HdaSignalRecord)
            pre_save.disconnect(on_pre_save, sender=HdaSignalRecord)
            post_init.disconnect(on_post_init, sender=HdaSignalRecord)


def test_select_related_wire_cache_tz_invalidation_and_gc_safety():
    td = tempfile.TemporaryDirectory(prefix="stochelo_hda_uni_")
    db_file = os.path.join(td.name, "hda_uni.sqlite3")
    stock_alias = "hda_sq_stock"
    uni_alias = "hda_sq_uni"
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    try:
        with connections[stock_alias].schema_editor() as ed:
            for mdl in (HdaOrg, HdaAuthor, HdaTag, HdaBook, HdaTzSchedule, HdaTzTask):
                ed.create_model(mdl)
        _seed_library(stock_alias)
        sched = HdaTzSchedule.objects.using(stock_alias).create(
            label="UTC-Window",
            scheduled_at=datetime.datetime(2026, 6, 15, 14, 30, 0),
        )
        HdaTzTask.objects.using(stock_alias).create(
            schedule=sched, title="Sync", priority=5
        )

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()

            book_schema = get_native_schema(HdaBook)
            assert book_schema is not None
            book_schema.__dict__.pop("_wire_sr_cache", None)
            book_schema.__dict__.pop("_sr_path_cache", None)

            with transaction.atomic(using=uni_alias):
                first_res = [
                    (b.pk, b.author.name, b.author.org.name)
                    for b in HdaBook.objects.using(uni_alias)
                    .select_related("author", "author__org")
                    .order_by("id")
                ]
                second_res = [
                    (b.pk, b.author.name, b.author.org.name)
                    for b in HdaBook.objects.using(uni_alias)
                    .select_related("author", "author__org")
                    .order_by("id")
                ]

            assert first_res == second_res
            assert len(first_res) == 4
            sr_cache = book_schema.__dict__.get("_wire_sr_cache")
            assert sr_cache is not None and len(sr_cache) == 1
            assert book_schema.__dict__.get("_sr_path_cache") is not None
            wsnap = stochelo.get_wire_telemetry()
            assert wsnap.direct_wire_executions == 2
            assert wsnap.direct_wire_fallbacks == 0

            # Non-TZ-sensitive model graph keeps TZ-invariant cache key even when USE_TZ changes
            with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
                with transaction.atomic(using=uni_alias):
                    third_res = [
                        (b.pk, b.author.name, b.author.org.name)
                        for b in HdaBook.objects.using(uni_alias)
                        .select_related("author", "author__org")
                        .order_by("id")
                    ]
                assert third_res == first_res
                assert len(book_schema.__dict__["_wire_sr_cache"]) == 1

            # TZ-sensitive target model (base HdaTzTask has NO DateTimeField, target HdaTzSchedule DOES!)
            task_schema = get_native_schema(HdaTzTask)
            assert task_schema is not None
            assert task_schema.has_tz_sensitive_field is False
            task_schema.__dict__.pop("_wire_sr_cache", None)

            # 1) USE_TZ=False -> naive datetime on wire
            stochelo.reset_wire_telemetry()
            with override_settings(USE_TZ=False, TIME_ZONE="UTC"):
                t_naive = list(
                    HdaTzTask.objects.using(uni_alias).select_related("schedule").order_by("id")
                )
                assert t_naive[0].schedule.scheduled_at == datetime.datetime(2026, 6, 15, 14, 30, 0)
                assert t_naive[0].schedule.scheduled_at.tzinfo is None
                assert stochelo.get_wire_telemetry().direct_wire_executions == 1

            # 2) USE_TZ=True, TIME_ZONE=UTC -> UTC-aware datetime on wire (distinct cache key!)
            stochelo.reset_wire_telemetry()
            with override_settings(USE_TZ=True, TIME_ZONE="UTC"):
                t_utc = list(
                    HdaTzTask.objects.using(uni_alias).select_related("schedule").order_by("id")
                )
                assert t_utc[0].schedule.scheduled_at == datetime.datetime(
                    2026, 6, 15, 14, 30, 0, tzinfo=datetime.timezone.utc
                )
                assert stochelo.get_wire_telemetry().direct_wire_executions == 1

                # 3) Active non-UTC timezone -> falls back cleanly from wire and matches stock Django
                with timezone.override("America/New_York"):
                    stochelo.reset_wire_telemetry()
                    got_ny_sched = HdaTzSchedule.objects.using(uni_alias).get(label="UTC-Window")
                    assert got_ny_sched.scheduled_at == datetime.datetime(
                        2026, 6, 15, 14, 30, 0, tzinfo=datetime.timezone.utc
                    )
                    assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 1
                    t_ny_uni = list(
                        HdaTzTask.objects.using(uni_alias).select_related("schedule").order_by("id")
                    )
                    t_ny_stock = list(
                        HdaTzTask.objects.using(stock_alias).select_related("schedule").order_by("id")
                    )
                    assert t_ny_uni[0].schedule.scheduled_at == t_ny_stock[0].schedule.scheduled_at

            uni_entries = [
                k for k in task_schema.__dict__["_wire_sr_cache"] if k[1][0] == uni_alias
            ]
            assert len(uni_entries) == 3

            # GC safety: dynamically created models must be collectable after queries & caching
            def _run_ephemeral_models() -> tuple[weakref.ref, weakref.ref]:
                suffix = uuid.uuid4().hex[:8]
                app_label = "contenttypes"

                class _DynMetaParent:
                    app_label = "contenttypes"
                    db_table = f"stochelo_hda_dyn_p_{suffix}"

                class _DynMetaChild:
                    app_label = "contenttypes"
                    db_table = f"stochelo_hda_dyn_c_{suffix}"

                DynParent = type(
                    f"HdaDynParent_{suffix}",
                    (models.Model,),
                    {
                        "__module__": __name__,
                        "name": models.CharField(max_length=32),
                        "Meta": _DynMetaParent,
                    },
                )
                DynChild = type(
                    f"HdaDynChild_{suffix}",
                    (models.Model,),
                    {
                        "__module__": __name__,
                        "parent": models.ForeignKey(DynParent, on_delete=models.CASCADE),
                        "title": models.CharField(max_length=32),
                        "Meta": _DynMetaChild,
                    },
                )

                with connections[stock_alias].schema_editor() as ed:
                    ed.create_model(DynParent)
                    ed.create_model(DynChild)
                try:
                    p = DynParent.objects.using(uni_alias).create(name="ephemeral")
                    DynChild.objects.using(uni_alias).create(parent_id=p.pk, title="leaf")
                    rows = list(DynChild.objects.using(uni_alias).select_related("parent"))
                    assert len(rows) == 1 and rows[0].parent.name == "ephemeral"
                    vals = list(DynChild.objects.using(uni_alias).values_list("title", flat=True))
                    assert vals == ["leaf"]
                finally:
                    with connections[stock_alias].schema_editor() as ed:
                        ed.delete_model(DynChild)
                        ed.delete_model(DynParent)
                    apps.all_models[app_label].pop(DynChild._meta.model_name, None)
                    apps.all_models[app_label].pop(DynParent._meta.model_name, None)
                    apps.clear_cache()

                return weakref.ref(DynParent), weakref.ref(DynChild)

            ref_p, ref_c = _run_ephemeral_models()
            gc.collect()
            gc.collect()
            assert ref_p() is None, "Ephemeral parent model was retained after gc.collect()"
            assert ref_c() is None, "Ephemeral child model was retained after gc.collect()"
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        _unregister_alias(stock_alias)
        td.cleanup()


def _assert_debug_aliases_parity(alias: str) -> None:
    conn = connections[alias]
    cases = [
        (
            "values_list_1hop",
            lambda: list(HdaBook.objects.using(alias).values_list("id", "author__name").order_by("id")),
            ['"stochelo_hda_author"."name" AS "author__name"'],
        ),
        (
            "values_list_2hop",
            lambda: list(
                HdaBook.objects.using(alias)
                .values_list("id", "author__name", "author__org__name")
                .order_by("id")
            ),
            [
                '"stochelo_hda_author"."name" AS "author__name"',
                '"stochelo_hda_org"."name" AS "author__org__name"',
            ],
        ),
        (
            "values_dict_2hop",
            lambda: list(
                HdaBook.objects.using(alias)
                .values("id", "title", "author__name", "author__org__name")
                .order_by("id")
            ),
            [
                '"stochelo_hda_author"."name" AS "author__name"',
                '"stochelo_hda_org"."name" AS "author__org__name"',
            ],
        ),
        (
            "values_list_flat_joined",
            lambda: list(
                HdaBook.objects.using(alias)
                .values_list("author__name", flat=True)
                .order_by("id")
            ),
            ['"stochelo_hda_author"."name" AS "author__name"'],
        ),
        (
            "values_list_named_joined",
            lambda: list(
                HdaBook.objects.using(alias)
                .values_list("id", "author__name", named=True)
                .order_by("id")
            ),
            ['"stochelo_hda_author"."name" AS "author__name"'],
        ),
        (
            "values_list_reverse_fk",
            lambda: sorted(
                HdaAuthor.objects.using(alias)
                .values_list("id", "books__title")
                .order_by("id"),
                key=lambda row: (row[0], "" if row[1] is None else row[1]),
            ),
            ['"stochelo_hda_book"."title" AS "books__title"'],
        ),
        (
            "values_list_reverse_fk_pk",
            lambda: sorted(
                HdaAuthor.objects.using(alias)
                .values_list("id", "books")
                .order_by("id"),
                key=lambda row: (row[0], -1 if row[1] is None else row[1]),
            ),
            ['AS "books"'],
        ),
        (
            "values_list_m2m",
            lambda: sorted(
                HdaBook.objects.using(alias)
                .values_list("id", "tags__label")
                .order_by("id"),
                key=lambda row: (row[0], "" if row[1] is None else row[1]),
            ),
            ['"stochelo_hda_tag"."label" AS "tags__label"'],
        ),
        (
            "values_joined_group_by_agg",
            lambda: list(
                HdaBook.objects.using(alias)
                .values("author__name")
                .annotate(book_count=Count("id"))
                .order_by("author__name")
            ),
            ['"stochelo_hda_author"."name" AS "author__name"', 'AS "book_count"'],
        ),
        (
            "values_list_joined_distinct",
            lambda: list(
                HdaBook.objects.using(alias)
                .values_list("author__name")
                .distinct()
                .order_by("author__name")
            ),
            ['"stochelo_hda_author"."name" AS "author__name"'],
        ),
    ]

    stock_results: dict[str, tuple[list, str]] = {}
    for label, fn, expected_markers in cases:
        with CaptureQueriesContext(conn) as ctx:
            res = fn()
        assert len(ctx) == 1, (label, len(ctx))
        for marker in expected_markers:
            assert marker in ctx[0]["sql"], (label, marker, ctx[0]["sql"])
        stock_results[label] = (res, ctx[0]["sql"])

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        for label, fn, expected_markers in cases:
            with CaptureQueriesContext(conn) as ctx:
                native_res = fn()
            assert native_res == stock_results[label][0], (label, native_res, stock_results[label][0])
            assert len(ctx) == 1, (label, len(ctx))
            for marker in expected_markers:
                assert marker in ctx[0]["sql"], (label, marker, ctx[0]["sql"])
        snap = stochelo.get_telemetry()
        assert snap.native_executions == len(cases)
        assert snap.fallback_executions == 0

        # Also verify settings.DEBUG=True (conn.queries_logged without force_debug_cursor)
        conn.queries_log.clear()
        with override_settings(DEBUG=True):
            assert conn.force_debug_cursor is False
            assert conn.queries_logged is True
            dbg_rows = list(
                HdaBook.objects.using(alias).values_list("id", "author__name").order_by("id")
            )
            assert dbg_rows == stock_results["values_list_1hop"][0]
            assert '"stochelo_hda_author"."name" AS "author__name"' in conn.queries[-1]["sql"]

        # Production path (not debug cursor, DEBUG=False): direct wire executes cleanly with identical rows
        stochelo.reset_wire_telemetry()
        prod_rows = list(
            HdaBook.objects.using(alias)
            .values_list("id", "author__name", "author__org__name")
            .order_by("id")
        )
        assert prod_rows == stock_results["values_list_2hop"][0]
        if getattr(conn, "_stochelo_is_unified_backend", False):
            wsnap = stochelo.get_wire_telemetry()
            assert wsnap.direct_wire_executions == 1
            assert wsnap.direct_wire_fallbacks == 0


def test_debug_cursor_joined_aliases_sqlite_stock_and_unified():
    _seed_library("default")
    _assert_debug_aliases_parity("default")

    td = tempfile.TemporaryDirectory(prefix="stochelo_hda_dbg_sq_")
    db_file = os.path.join(td.name, "hda_dbg.sqlite3")
    uni_alias = "hda_dbg_sq_uni"
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    try:
        with connections[uni_alias].schema_editor() as ed:
            for mdl in (HdaOrg, HdaAuthor, HdaTag, HdaBook):
                ed.create_model(mdl)
        _seed_library(uni_alias)
        _assert_debug_aliases_parity(uni_alias)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        td.cleanup()


@pytest.mark.skipif(not _pg_is_available(), reason="PostgreSQL 18 is not reachable on localhost:5432")
def test_debug_cursor_joined_aliases_and_hotpath_postgres():
    stock_alias = "hda_pg_stock"
    uni_alias = "hda_pg_uni"
    _register_alias(stock_alias, _pg_settings("django.db.backends.postgresql"))
    _register_alias(uni_alias, _pg_settings("stochelo.backends.postgresql"))

    def _drop_pg() -> None:
        with connections[stock_alias].cursor() as cur:
            for tbl in HDA_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')

    try:
        _drop_pg()
        with connections[stock_alias].schema_editor() as ed:
            for mdl in (HdaOrg, HdaAuthor, HdaTag, HdaBook, HdaTzSchedule, HdaTzTask):
                ed.create_model(mdl)
        seeded = _seed_library(stock_alias)
        sched = HdaTzSchedule.objects.using(stock_alias).create(
            label="PG-Window",
            scheduled_at=datetime.datetime(2026, 7, 1, 9, 0, 0),
        )
        HdaTzTask.objects.using(stock_alias).create(
            schedule=sched, title="PgSync", priority=2
        )

        # Debug-cursor AS "rel__col" parity on both stock psycopg and unified Rust PG backends
        _assert_debug_aliases_parity(stock_alias)
        _assert_debug_aliases_parity(uni_alias)

        # Unified PG atomic read/write + select_related cache + TZ invalidation parity
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()

            a1 = seeded["authors"][0]
            with transaction.atomic(using=uni_alias):
                sr1 = [
                    (b.pk, b.author.name, b.author.org.name)
                    for b in HdaBook.objects.using(uni_alias)
                    .select_related("author", "author__org")
                    .filter(published=True)
                    .order_by("id")
                ]
                sr2 = [
                    (b.pk, b.author.name, b.author.org.name)
                    for b in HdaBook.objects.using(uni_alias)
                    .select_related("author", "author__org")
                    .filter(published=True)
                    .order_by("id")
                ]
                assert sr1 == sr2 and len(sr1) == 3

                created = HdaBook.objects.using(uni_alias).create(
                    author_id=a1.pk,
                    title="PgFastCreate",
                    code="PG-FAST-1",
                    pages=180,
                    rating=4.5,
                    published=True,
                )
                fetched = HdaBook.objects.using(uni_alias).get(pk=created.pk)
                assert fetched.title == "PgFastCreate"
                assert HdaBook.objects.using(uni_alias).filter(pk=created.pk).update(pages=220) == 1
                assert HdaBook.objects.using(uni_alias).get(pk=created.pk).pages == 220
                assert HdaBook.objects.using(uni_alias).filter(id__in=[created.pk]).count() == 1
                deleted, _ = HdaBook.objects.using(uni_alias).filter(pk=created.pk).delete()
                assert deleted == 1

                tmp_task = HdaTzTask.objects.using(uni_alias).create(
                    schedule_id=sched.pk,
                    title="PgWireDelete",
                    priority=9,
                )
                task_deleted, _ = HdaTzTask.objects.using(uni_alias).filter(pk=tmp_task.pk).delete()
                assert task_deleted == 1

            snap = stochelo.get_telemetry()
            wsnap = stochelo.get_wire_telemetry()
            assert snap.native_executions >= 10
            assert snap.fallback_executions == 0
            assert wsnap.direct_wire_executions >= 9
            assert wsnap.direct_wire_fallbacks == 0
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_pg()
        except Exception:
            pass
        _unregister_alias(uni_alias)
        _unregister_alias(stock_alias)


def test_annotated_only_and_select_related_omits_deferred_columns_from_group_by():
    _seed_library("default")

    def _run():
        qs = (
            HdaBook.objects.annotate(tag_cnt=models.Count("tags"))
            .only("id", "title", "author_id", "author__id", "author__name")
            .select_related("author")
            .order_by("id")
        )
        return [(b.pk, b.title, b.tag_cnt, b.author.name, b.get_deferred_fields()) for b in qs]

    stock = _run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            native = _run()
        snap = stochelo.get_telemetry()
        assert native == stock
        assert snap.fallback_executions == 0
        sql = "\n".join(q["sql"] for q in ctx)
        assert '"pages"' not in sql
        assert '"rating"' not in sql
        assert '"code"' not in sql
        assert '"rank"' not in sql
        assert '"active"' not in sql
