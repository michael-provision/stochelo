from __future__ import annotations

from collections import OrderedDict
import io
import os
import sys
import tempfile
import time
import types

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-post-migrate-and-sql-parity-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=[
            "django.contrib.contenttypes",
            "django.contrib.auth",
        ],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.apps import AppConfig, apps as global_apps
from django.contrib.auth.management import create_permissions
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.management import create_contenttypes
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management import sql as mgmt_sql
from django.core.management.commands import flush as flush_cmd, migrate as migrate_cmd
from django.db import connection, connections, models
from django.db.models import Count, Prefetch
from django.db.models.signals import post_migrate, post_save, pre_save
from django.test import testcases as django_testcases
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils.translation import gettext_lazy as _
import pytest

import stochelo
from stochelo._native import RustPgSession
from stochelo.post_migrate_accel import (
    get_post_migrate_accel_stats,
    is_post_migrate_accel_installed,
    reset_post_migrate_accel_stats,
)


class W19Workspace(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_workspace"
        ordering = ["id"]


class W19Tag(models.Model):
    slug = models.CharField(max_length=64)
    workspace = models.ForeignKey(
        W19Workspace, on_delete=models.CASCADE, related_name="tags", null=True
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_tag"
        ordering = ["id"]
        default_permissions = ("view",)


class W19Article(models.Model):
    workspace = models.ForeignKey(
        W19Workspace, on_delete=models.CASCADE, related_name="articles"
    )
    title = models.CharField(max_length=64, db_column="custom_title_col")
    tags = models.ManyToManyField(W19Tag, related_name="articles", blank=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_article"
        ordering = ["id"]
        permissions = [
            ("publish_w19article", "Can publish w19 article"),
            ("export_w19article", _("Can export w19 article")),
        ]


class W19ArticleProxy(W19Article):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        permissions = [
            ("archive_w19articleproxy", "Can archive w19 article proxy"),
        ]


class W19Person(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_person"
        ordering = ["id"]


class W19Team(models.Model):
    title = models.CharField(max_length=64)
    members = models.ManyToManyField(
        W19Person, through="W19Membership", related_name="teams", blank=True
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_team"
        ordering = ["id"]


class W19Membership(models.Model):
    team_ref = models.ForeignKey(
        W19Team, on_delete=models.CASCADE, db_column="custom_team_fk_col"
    )
    person_ref = models.ForeignKey(
        W19Person, on_delete=models.CASCADE, db_column="custom_person_fk_col"
    )
    role = models.CharField(max_length=32, default="member")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_membership"
        ordering = ["id"]


class W19Node(models.Model):
    code = models.CharField(max_length=32)
    links = models.ManyToManyField("self", symmetrical=False, related_name="backlinks", blank=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w19_node"
        ordering = ["id"]


W19_CUSTOM_MODELS = [
    W19Workspace,
    W19Tag,
    W19Article,
    W19Person,
    W19Team,
    W19Membership,
    W19Node,
]

W19_SYSTEM_MODELS = [
    ContentType,
    Permission,
]

W19_PG_DROP_TABLES = [
    "stochelo_w19_node_links",
    "stochelo_w19_node",
    "stochelo_w19_membership",
    "stochelo_w19_team",
    "stochelo_w19_person",
    "stochelo_w19_article_tags",
    "stochelo_w19_article",
    "stochelo_w19_tag",
    "stochelo_w19_workspace",
    "auth_user_groups",
    "auth_user_user_permissions",
    "auth_group_permissions",
    "auth_user",
    "auth_group",
    "auth_permission",
    "django_content_type",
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
            conn.close()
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
    if os.environ.get("STOCHELO_SKIP_POSTGRES") == "1":
        return False
    try:
        sess = RustPgSession(_pg_dsn())
        ok = sess.ping()
        sess.close()
        return bool(ok)
    except Exception:
        return False


def _create_all_tables(alias: str, *, include_auth_full: bool = False) -> None:
    conn = connections[alias]
    existing = set(conn.introspection.table_names())
    target_models = list(W19_SYSTEM_MODELS) + list(W19_CUSTOM_MODELS)
    if include_auth_full:
        from django.contrib.auth.models import Group, User

        target_models = [ContentType, Permission, Group, User] + list(W19_CUSTOM_MODELS)
    with conn.schema_editor() as ed:
        for mdl in target_models:
            if mdl._meta.db_table not in existing:
                ed.create_model(mdl)
                existing.add(mdl._meta.db_table)


def _snapshot_ct_and_perms(alias: str) -> tuple[list[tuple[str, str]], list[tuple[str, str, str, str]]]:
    cts = list(
        ContentType.objects.using(alias)
        .order_by("app_label", "model")
        .values_list("app_label", "model")
    )
    perms = list(
        Permission.objects.using(alias)
        .select_related("content_type")
        .order_by("content_type__app_label", "content_type__model", "codename")
        .values_list("content_type__app_label", "content_type__model", "codename", "name")
    )
    return cts, perms


def _clear_ct_and_perms(alias: str) -> None:
    Permission.objects.using(alias).all().delete()
    ContentType.objects.using(alias).all().delete()
    ContentType.objects.clear_cache()


def _seed_sql_parity_data(alias: str) -> None:
    W19Node.objects.using(alias).all().delete()
    W19Membership.objects.using(alias).all().delete()
    W19Team.objects.using(alias).all().delete()
    W19Person.objects.using(alias).all().delete()
    W19Article.objects.using(alias).all().delete()
    W19Tag.objects.using(alias).all().delete()
    W19Workspace.objects.using(alias).all().delete()

    ws1 = W19Workspace.objects.using(alias).create(label="Alpha")
    ws2 = W19Workspace.objects.using(alias).create(label="Beta")
    t1 = W19Tag.objects.using(alias).create(slug="core", workspace=ws1)
    t2 = W19Tag.objects.using(alias).create(slug="perf", workspace=ws2)
    a1 = W19Article.objects.using(alias).create(workspace=ws1, title="First")
    a2 = W19Article.objects.using(alias).create(workspace=ws2, title="Second")
    a1.tags.add(t1, t2)
    a2.tags.add(t2)

    p1 = W19Person.objects.using(alias).create(name="Ada")
    p2 = W19Person.objects.using(alias).create(name="Linus")
    tm1 = W19Team.objects.using(alias).create(title="Core")
    tm2 = W19Team.objects.using(alias).create(title="Infra")
    W19Membership.objects.using(alias).create(team_ref=tm1, person_ref=p1, role="lead")
    W19Membership.objects.using(alias).create(team_ref=tm1, person_ref=p2, role="member")
    W19Membership.objects.using(alias).create(team_ref=tm2, person_ref=p2, role="lead")

    n1 = W19Node.objects.using(alias).create(code="N1")
    n2 = W19Node.objects.using(alias).create(code="N2")
    n3 = W19Node.objects.using(alias).create(code="N3")
    n1.links.add(n2, n3)
    n2.links.add(n3)


@pytest.fixture(scope="module", autouse=True)
def _setup_default_tables():
    _create_all_tables("default", include_auth_full=True)
    yield


def test_install_uninstall_hooks_all_emit_post_migrate_bindings_and_optional_migrations_accel():
    orig_sql = mgmt_sql.emit_post_migrate_signal
    orig_flush = flush_cmd.emit_post_migrate_signal
    orig_migrate = migrate_cmd.emit_post_migrate_signal
    orig_tc = django_testcases.emit_post_migrate_signal

    assert not stochelo.is_installed()
    assert not is_post_migrate_accel_installed()
    assert orig_sql is orig_flush is orig_migrate is orig_tc

    with stochelo.patch_django():
        assert is_post_migrate_accel_installed()
        assert mgmt_sql.emit_post_migrate_signal is not orig_sql
        assert flush_cmd.emit_post_migrate_signal is mgmt_sql.emit_post_migrate_signal
        assert migrate_cmd.emit_post_migrate_signal is mgmt_sql.emit_post_migrate_signal
        assert django_testcases.emit_post_migrate_signal is mgmt_sql.emit_post_migrate_signal

    assert not is_post_migrate_accel_installed()
    assert mgmt_sql.emit_post_migrate_signal is orig_sql
    assert flush_cmd.emit_post_migrate_signal is orig_sql
    assert migrate_cmd.emit_post_migrate_signal is orig_sql
    assert django_testcases.emit_post_migrate_signal is orig_sql

    # Verify optional migrations_accel wiring when module is present
    events: list[str] = []
    fake_mod = types.ModuleType("stochelo.migrations_accel")
    fake_mod.install_migrations_accel = lambda: events.append("install")
    fake_mod.uninstall_migrations_accel = lambda: events.append("uninstall")
    prev_mod = sys.modules.get("stochelo.migrations_accel")
    sys.modules["stochelo.migrations_accel"] = fake_mod
    try:
        with stochelo.patch_django():
            assert events == ["install"]
        assert events == ["install", "uninstall"]
    finally:
        if prev_mod is None:
            sys.modules.pop("stochelo.migrations_accel", None)
        else:
            sys.modules["stochelo.migrations_accel"] = prev_mod


def _assert_post_migrate_parity_on_alias(alias: str, *, run_flush: bool = True) -> None:
    conn = connections[alias]

    # 1. Baseline stock Django result
    _clear_ct_and_perms(alias)
    if run_flush:
        call_command("flush", verbosity=0, interactive=False, database=alias)
    else:
        mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
    stock_cts, stock_perms = _snapshot_ct_and_perms(alias)
    assert len(stock_cts) >= 6
    assert len(stock_perms) >= 20
    assert ("contenttypes", "w19articleproxy") in stock_cts
    assert (
        "contenttypes",
        "w19article",
        "publish_w19article",
        "Can publish w19 article",
    ) in stock_perms
    assert (
        "contenttypes",
        "w19article",
        "export_w19article",
        "Can export w19 article",
    ) in stock_perms
    assert (
        "contenttypes",
        "w19articleproxy",
        "archive_w19articleproxy",
        "Can archive w19 article proxy",
    ) in stock_perms
    # Default permissions override ("view",) only
    tag_perms = [p[2] for p in stock_perms if p[0] == "contenttypes" and p[1] == "w19tag"]
    assert tag_perms == ["view_w19tag"]

    # 2. Batched Stochelo result (fresh after flush / clear)
    with stochelo.patch_django(), stochelo.direct_driver():
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        stochelo.reset_wire_telemetry()

        if run_flush:
            call_command("flush", verbosity=0, interactive=False, database=alias)
        else:
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)

        fast_calls, fb_calls = get_post_migrate_accel_stats()
        assert fast_calls == 1
        assert fb_calls == 0

        if getattr(conn, "_stochelo_is_unified_backend", False):
            wsnap = stochelo.get_wire_telemetry()
            assert wsnap.direct_wire_executions >= 4
            assert wsnap.direct_wire_fallbacks == 0

        # Verify ContentType.objects._cache[alias] is warm for both (app_label, model) and pk
        db_cache = ContentType.objects._cache.get(alias, {})
        assert db_cache, "ContentType cache should be populated"
        for app_label, model_name in stock_cts:
            ct_cached = db_cache[(app_label, model_name)]
            assert ct_cached._state.db == alias
            assert ct_cached._state.adding is False
            assert db_cache[ct_cached.id] is ct_cached

        # Cache hit verification: 0 SQL queries for get_for_model / get_for_id / get_by_natural_key
        with CaptureQueriesContext(conn) as cache_ctx:
            ct_art = ContentType.objects.db_manager(alias).get_for_model(W19Article)
            ct_proxy = ContentType.objects.db_manager(alias).get_for_model(
                W19ArticleProxy, for_concrete_model=False
            )
            assert ContentType.objects.db_manager(alias).get_for_id(ct_art.id) is ct_art
            assert (
                ContentType.objects.db_manager(alias).get_by_natural_key(
                    "contenttypes", "w19articleproxy"
                )
                is ct_proxy
            )
        assert len(cache_ctx) == 0

        batched_cts, batched_perms = _snapshot_ct_and_perms(alias)
        assert batched_cts == stock_cts
        assert batched_perms == stock_perms

        # 3. Idempotent re-run when all rows already exist
        reset_post_migrate_accel_stats()
        mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        fast_calls2, fb_calls2 = get_post_migrate_accel_stats()
        assert fast_calls2 == 1
        assert fb_calls2 == 0
        rerun_cts, rerun_perms = _snapshot_ct_and_perms(alias)
        assert rerun_cts == stock_cts
        assert rerun_perms == stock_perms

        # 4. Partial missing rows recovery (delete subset of CTs & perms)
        Permission.objects.using(alias).filter(codename="publish_w19article").delete()
        ContentType.objects.using(alias).filter(
            app_label="contenttypes", model="w19articleproxy"
        ).delete()
        reset_post_migrate_accel_stats()
        mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        assert get_post_migrate_accel_stats() == (1, 0)
        partial_cts, partial_perms = _snapshot_ct_and_perms(alias)
        assert partial_cts == stock_cts
        assert partial_perms == stock_perms


def test_post_migrate_batched_parity_sqlite_stock_and_unified():
    _assert_post_migrate_parity_on_alias("default", run_flush=True)

    td = tempfile.TemporaryDirectory(prefix="stochelo_w19_pm_sq_")
    db_file = os.path.join(td.name, "w19_pm.sqlite3")
    uni_alias = "w19_pm_sq_uni"
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    try:
        _create_all_tables(uni_alias, include_auth_full=True)
        uni_conn = connections[uni_alias]
        uni_conn.ensure_connection()
        can_flush_uni = hasattr(
            getattr(uni_conn, "_stochelo_rust_session", None), "exec_sql_flush_batch"
        )
        _assert_post_migrate_parity_on_alias(uni_alias, run_flush=can_flush_uni)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        td.cleanup()


def test_post_migrate_custom_receivers_async_and_replacement_perm_handler():
    alias = "default"
    _clear_ct_and_perms(alias)

    sync_calls: list[tuple[str, bool, bool, str]] = []
    sender_specific_calls: list[str] = []
    async_calls: list[str] = []
    unhashable_calls: list[str] = []

    auth_cfg = global_apps.get_app_config("auth")

    def custom_sync_receiver(sender, app_config, verbosity, interactive, using, **kwargs):
        has_ct = ContentType.objects.using(using).filter(
            app_label=app_config.label
        ).exists()
        has_perm = Permission.objects.using(using).filter(
            content_type__app_label=app_config.label
        ).exists()
        sync_calls.append((app_config.label, has_ct, has_perm, kwargs.get("extra_tag", "")))

    def custom_auth_only_receiver(sender, app_config, using, **kwargs):
        sender_specific_calls.append(f"{sender.label}:{using}")

    async def custom_async_receiver(sender, app_config, using, **kwargs):
        async_calls.append(app_config.label)

    class _UnhashableReceiver:
        __hash__ = None

        def __eq__(self, other):
            return self is other

        def __call__(self, sender, app_config, using, **kwargs):
            unhashable_calls.append(app_config.label)

    unhashable_cb = _UnhashableReceiver()

    post_migrate.connect(custom_sync_receiver, weak=False)
    post_migrate.connect(custom_auth_only_receiver, sender=auth_cfg, weak=False)
    post_migrate.connect(custom_async_receiver, weak=False)
    post_migrate.connect(unhashable_cb, weak=False)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            reset_post_migrate_accel_stats()
            mgmt_sql.emit_post_migrate_signal(
                verbosity=0, interactive=False, db=alias, extra_tag="post_migrate_tag"
            )
            assert get_post_migrate_accel_stats() == (1, 0)
            expected_labels = [
                ac.label
                for ac in global_apps.get_app_configs()
                if ac.models_module is not None
            ]
            assert [c[0] for c in sync_calls] == expected_labels
            assert all(c[1] and c[2] and c[3] == "post_migrate_tag" for c in sync_calls)
            assert sender_specific_calls == [f"auth:{alias}"]
            assert async_calls == expected_labels
            assert unhashable_calls == expected_labels
    finally:
        post_migrate.disconnect(custom_sync_receiver)
        post_migrate.disconnect(custom_auth_only_receiver, sender=auth_cfg)
        post_migrate.disconnect(custom_async_receiver)
        post_migrate.disconnect(unhashable_cb)

    # Custom replacement for create_permissions while create_contenttypes stays standard
    replacement_apps: list[str] = []

    def replacement_perm_receiver(sender, app_config, using, **kwargs):
        replacement_apps.append(app_config.label)
        assert ContentType.objects.using(using).filter(app_label=app_config.label).exists()

    post_migrate.disconnect(
        create_permissions, dispatch_uid="django.contrib.auth.management.create_permissions"
    )
    post_migrate.connect(replacement_perm_receiver, weak=False)
    try:
        _clear_ct_and_perms(alias)
        with stochelo.patch_django(), stochelo.direct_driver():
            reset_post_migrate_accel_stats()
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
            assert get_post_migrate_accel_stats() == (1, 0)
            # ContentTypes created by batched fast path, Permissions NOT created by stock handler
            assert ContentType.objects.using(alias).count() >= 6
            assert Permission.objects.using(alias).count() == 0
            assert len(replacement_apps) >= 2
    finally:
        post_migrate.disconnect(replacement_perm_receiver)
        post_migrate.connect(
            create_permissions,
            dispatch_uid="django.contrib.auth.management.create_permissions",
        )


def test_post_migrate_fallback_guards():
    alias = "default"
    conn = connections[alias]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. verbosity >= 2 fallback (prints stock progress lines)
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        buf = io.StringIO()
        mgmt_sql.emit_post_migrate_signal(verbosity=2, interactive=False, db=alias, stdout=buf)
        assert get_post_migrate_accel_stats() == (0, 1)
        assert "Running post-migrate handlers for application" in buf.getvalue()

        # 2. debug_cursor / CaptureQueriesContext fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        with CaptureQueriesContext(conn) as ctx:
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        assert get_post_migrate_accel_stats() == (0, 1)
        assert len(ctx) >= 4

        # 3. settings.DEBUG=True fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        with override_settings(DEBUG=True):
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        assert get_post_migrate_accel_stats() == (0, 1)

        # 4. execute_wrapper active fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        wrapped_calls = 0

        def _observer(execute, sql, params, many, context):
            nonlocal wrapped_calls
            wrapped_calls += 1
            return execute(sql, params, many, context)

        with conn.execute_wrapper(_observer):
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        assert get_post_migrate_accel_stats() == (0, 1)
        assert wrapped_calls >= 4

        # 5. pre_save listener on Permission fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()

        def _noop_pre_save(sender, **kwargs):
            pass

        pre_save.connect(_noop_pre_save, sender=Permission, weak=False)
        try:
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
            assert get_post_migrate_accel_stats() == (0, 1)
        finally:
            pre_save.disconnect(_noop_pre_save, sender=Permission)

        # 6. post_save listener on ContentType fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()

        def _noop_post_save(sender, **kwargs):
            pass

        post_save.connect(_noop_post_save, sender=ContentType, weak=False)
        try:
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
            assert get_post_migrate_accel_stats() == (0, 1)
        finally:
            post_save.disconnect(_noop_post_save, sender=ContentType)

        # 7. Non-empty plan fallback
        _clear_ct_and_perms(alias)
        reset_post_migrate_accel_stats()
        dummy_migration = types.SimpleNamespace(app_label="nonexistent_app", operations=[])
        mgmt_sql.emit_post_migrate_signal(
            verbosity=0, interactive=False, db=alias, plan=[(dummy_migration, False)]
        )
        assert get_post_migrate_accel_stats() == (0, 1)


def _register_synthetic_apps(num_apps: int = 25, models_per_app: int = 8):
    added_labels: list[str] = []
    for a_idx in range(num_apps):
        label = f"w19_synth_app_{a_idx:02d}"
        mod_name = f"_w19_synth_pkg_{a_idx:02d}"
        app_mod = types.ModuleType(mod_name)
        app_mod.__path__ = [os.path.dirname(__file__)]
        models_mod = types.ModuleType(f"{mod_name}.models")
        cfg = AppConfig(mod_name, app_mod)
        cfg.label = label
        cfg.apps = global_apps
        cfg.models_module = models_mod
        cfg.models = OrderedDict()

        for m_idx in range(models_per_app):
            m_name = f"SynthModel{a_idx:02d}_{m_idx:02d}"
            meta_cls = type("Meta", (), {"app_label": label, "managed": False})
            mdl_cls = type(
                m_name,
                (models.Model,),
                {"__module__": models_mod.__name__, "Meta": meta_cls},
            )
            cfg.models[mdl_cls._meta.model_name] = mdl_cls
            global_apps.all_models[label][mdl_cls._meta.model_name] = mdl_cls

        global_apps.app_configs[label] = cfg
        added_labels.append(label)
    global_apps.clear_cache()
    return added_labels


def _unregister_synthetic_apps(labels: list[str]) -> None:
    for label in labels:
        global_apps.app_configs.pop(label, None)
        global_apps.all_models.pop(label, None)
    global_apps.clear_cache()


def _benchmark_emit_post_migrate(alias: str, iterations: int = 3) -> tuple[float, float]:
    labels = _register_synthetic_apps(num_apps=25, models_per_app=8)
    try:
        # Warm up both paths once
        _clear_ct_and_perms(alias)
        mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
        expected_cts, expected_perms = _snapshot_ct_and_perms(alias)
        assert len(expected_cts) >= 200
        assert len(expected_perms) >= 800

        stock_times: list[float] = []
        for _ in range(iterations):
            _clear_ct_and_perms(alias)
            t0 = time.perf_counter()
            mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
            stock_times.append((time.perf_counter() - t0) * 1000.0)

        batched_times: list[float] = []
        with stochelo.patch_django(), stochelo.direct_driver():
            for _ in range(iterations):
                _clear_ct_and_perms(alias)
                reset_post_migrate_accel_stats()
                t0 = time.perf_counter()
                mgmt_sql.emit_post_migrate_signal(verbosity=0, interactive=False, db=alias)
                batched_times.append((time.perf_counter() - t0) * 1000.0)
                assert get_post_migrate_accel_stats() == (1, 0)
            batched_cts, batched_perms = _snapshot_ct_and_perms(alias)
            assert batched_cts == expected_cts
            assert batched_perms == expected_perms

        stock_med = sorted(stock_times)[len(stock_times) // 2]
        batched_med = sorted(batched_times)[len(batched_times) // 2]
        return stock_med, batched_med
    finally:
        _unregister_synthetic_apps(labels)
        _clear_ct_and_perms(alias)


def test_post_migrate_benchmark_sqlite_unified():
    td = tempfile.TemporaryDirectory(prefix="stochelo_w19_bench_sq_")
    db_file = os.path.join(td.name, "w19_bench.sqlite3")
    uni_alias = "w19_bench_sq_uni"
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    try:
        _create_all_tables(uni_alias, include_auth_full=True)
        stock_ms, batched_ms = _benchmark_emit_post_migrate(uni_alias, iterations=3)
        speedup = stock_ms / batched_ms if batched_ms > 0 else float("inf")
        print(
            f"\n[SQLite 25-app/200-model post_migrate] "
            f"stock={stock_ms:.2f}ms batched={batched_ms:.2f}ms speedup={speedup:.2f}x"
        )
        assert batched_ms < stock_ms
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        td.cleanup()


def _assert_debug_sql_parity_values_and_m2m(alias: str) -> None:
    conn = connections[alias]

    value_cases = [
        (
            "values_id",
            lambda: list(W19Article.objects.using(alias).values("id").order_by("id")),
            'SELECT "stochelo_w19_article"."id" AS "id" FROM',
            ['"stochelo_w19_article"."id" AS "id"'],
            [],
        ),
        (
            "values_list_id_flat",
            lambda: list(
                W19Article.objects.using(alias).values_list("id", flat=True).order_by("id")
            ),
            'SELECT "stochelo_w19_article"."id" AS "id" FROM',
            ['"stochelo_w19_article"."id" AS "id"'],
            [],
        ),
        (
            "values_list_flat_no_args",
            lambda: list(W19Article.objects.using(alias).values_list(flat=True).order_by("id")),
            'SELECT "stochelo_w19_article"."id" AS "id" FROM',
            ['"stochelo_w19_article"."id" AS "id"'],
            [],
        ),
        (
            "values_id_and_custom_db_col",
            lambda: list(W19Article.objects.using(alias).values("id", "title").order_by("id")),
            'SELECT "stochelo_w19_article"."id" AS "id", "stochelo_w19_article"."custom_title_col" AS "title" FROM',
            ['AS "id"', 'AS "title"'],
            [],
        ),
        (
            "values_pk",
            lambda: list(W19Article.objects.using(alias).values("pk").order_by("id")),
            'SELECT "stochelo_w19_article"."id" AS "pk" FROM',
            ['AS "pk"'],
            [],
        ),
        (
            "values_fk_name_vs_attname",
            lambda: list(
                W19Article.objects.using(alias).values("workspace", "workspace_id").order_by("id")
            ),
            'SELECT "stochelo_w19_article"."workspace_id" AS "workspace", "stochelo_w19_article"."workspace_id" AS "workspace_id" FROM',
            ['AS "workspace"', 'AS "workspace_id"'],
            [],
        ),
        (
            "values_list_named",
            lambda: list(
                W19Article.objects.using(alias).values_list("id", "title", named=True).order_by("id")
            ),
            'SELECT "stochelo_w19_article"."id" AS "id", "stochelo_w19_article"."custom_title_col" AS "title" FROM',
            ['AS "id"', 'AS "title"'],
            [],
        ),
        (
            "values_local_and_joined",
            lambda: list(
                W19Article.objects.using(alias)
                .values("id", "workspace__label")
                .order_by("id")
            ),
            'SELECT "stochelo_w19_article"."id" AS "id",',
            ['AS "id"', 'AS "workspace__label"'],
            [],
        ),
        (
            "values_id_annotate_count",
            lambda: list(
                W19Article.objects.using(alias)
                .values("id")
                .annotate(tag_cnt=Count("tags"))
                .order_by("id")
            ),
            'SELECT "stochelo_w19_article"."id" AS "id",',
            ['AS "id"', 'AS "tag_cnt"'],
            [],
        ),
        (
            "values_id_first",
            lambda: W19Article.objects.using(alias).values("id").order_by("id").first(),
            'SELECT "stochelo_w19_article"."id" AS "id" FROM',
            ['AS "id"'],
            [],
        ),
        (
            "values_id_distinct",
            lambda: list(W19Article.objects.using(alias).values("id").distinct().order_by("id")),
            'SELECT DISTINCT "stochelo_w19_article"."id" AS "id" FROM',
            ['AS "id"'],
            [],
        ),
        (
            "values_no_args_no_alias",
            lambda: list(W19Article.objects.using(alias).values().order_by("id")),
            'SELECT "stochelo_w19_article"."id", "stochelo_w19_article"."workspace_id", "stochelo_w19_article"."custom_title_col" FROM',
            [],
            ['AS "id"'],
        ),
        (
            "values_list_no_args_no_alias",
            lambda: list(W19Article.objects.using(alias).values_list().order_by("id")),
            'SELECT "stochelo_w19_article"."id", "stochelo_w19_article"."workspace_id", "stochelo_w19_article"."custom_title_col" FROM',
            [],
            ['AS "id"'],
        ),
        (
            "model_all_no_alias",
            lambda: [(a.id, a.title) for a in W19Article.objects.using(alias).order_by("id")],
            'SELECT "stochelo_w19_article"."id", "stochelo_w19_article"."workspace_id", "stochelo_w19_article"."custom_title_col" FROM',
            [],
            ['AS "id"'],
        ),
    ]

    stock_val_results: dict[str, object] = {}
    for label, fn, expected_prefix, must_contain, must_not_contain in value_cases:
        with CaptureQueriesContext(conn) as ctx:
            res = fn()
        assert len(ctx) == 1, (label, len(ctx))
        sql = ctx[0]["sql"]
        assert sql.startswith(expected_prefix), (label, expected_prefix, sql)
        for token in must_contain:
            assert token in sql, (label, token, sql)
        for token in must_not_contain:
            assert token not in sql, (label, token, sql)
        stock_val_results[label] = res

    m2m_cases = [
        (
            "m2m_forward",
            lambda: [
                (a.id, [t.slug for t in a.tags.all()])
                for a in W19Article.objects.using(alias).prefetch_related("tags").order_by("id")
            ],
            'AS "_prefetch_related_val_w19article_id"',
        ),
        (
            "m2m_reverse",
            lambda: [
                (t.id, [a.title for a in t.articles.all()])
                for t in W19Tag.objects.using(alias).prefetch_related("articles").order_by("id")
            ],
            'AS "_prefetch_related_val_w19tag_id"',
        ),
        (
            "m2m_custom_through_forward",
            lambda: [
                (tm.id, [p.name for p in tm.members.all()])
                for tm in W19Team.objects.using(alias).prefetch_related("members").order_by("id")
            ],
            'AS "_prefetch_related_val_team_ref_id"',
        ),
        (
            "m2m_custom_through_reverse",
            lambda: [
                (p.id, [tm.title for tm in p.teams.all()])
                for p in W19Person.objects.using(alias).prefetch_related("teams").order_by("id")
            ],
            'AS "_prefetch_related_val_person_ref_id"',
        ),
        (
            "m2m_self_ref_forward",
            lambda: [
                (n.id, [nb.code for nb in n.links.all()])
                for n in W19Node.objects.using(alias).prefetch_related("links").order_by("id")
            ],
            'AS "_prefetch_related_val_from_w19node_id"',
        ),
        (
            "m2m_self_ref_reverse",
            lambda: [
                (n.id, [nb.code for nb in n.backlinks.all()])
                for n in W19Node.objects.using(alias).prefetch_related("backlinks").order_by("id")
            ],
            'AS "_prefetch_related_val_to_w19node_id"',
        ),
        (
            "m2m_rich_select_related",
            lambda: [
                (a.id, [(t.slug, t.workspace.label) for t in a.tags.all()])
                for a in W19Article.objects.using(alias)
                .prefetch_related(
                    Prefetch(
                        "tags",
                        queryset=W19Tag.objects.using(alias)
                        .select_related("workspace")
                        .order_by("id"),
                    )
                )
                .order_by("id")
            ],
            'AS "_prefetch_related_val_w19article_id"',
        ),
        (
            "m2m_deferred_only",
            lambda: [
                (a.id, [t.slug for t in a.tags.all()])
                for a in W19Article.objects.using(alias)
                .prefetch_related(
                    Prefetch(
                        "tags",
                        queryset=W19Tag.objects.using(alias).only("id", "slug").order_by("id"),
                    )
                )
                .order_by("id")
            ],
            'AS "_prefetch_related_val_w19article_id"',
        ),
    ]

    stock_m2m_results: dict[str, object] = {}
    for label, fn, expected_alias in m2m_cases:
        with CaptureQueriesContext(conn) as ctx:
            res = fn()
        assert len(ctx) == 2, (label, len(ctx))
        assert expected_alias in ctx[1]["sql"], (label, expected_alias, ctx[1]["sql"])
        stock_m2m_results[label] = res

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        for label, fn, expected_prefix, must_contain, must_not_contain in value_cases:
            with CaptureQueriesContext(conn) as ctx:
                native_res = fn()
            assert native_res == stock_val_results[label], (label, native_res, stock_val_results[label])
            assert len(ctx) == 1, (label, len(ctx))
            sql = ctx[0]["sql"]
            assert sql.startswith(expected_prefix), (label, expected_prefix, sql)
            for token in must_contain:
                assert token in sql, (label, token, sql)
            for token in must_not_contain:
                assert token not in sql, (label, token, sql)

        for label, fn, expected_alias in m2m_cases:
            with CaptureQueriesContext(conn) as ctx:
                native_res = fn()
            assert native_res == stock_m2m_results[label], (label, native_res, stock_m2m_results[label])
            assert len(ctx) == 2, (label, len(ctx))
            assert expected_alias in ctx[1]["sql"], (label, expected_alias, ctx[1]["sql"])

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions >= len(value_cases) + len(m2m_cases) * 2

        # Verify settings.DEBUG=True path (queries_logged without force_debug_cursor)
        conn.queries_log.clear()
        with override_settings(DEBUG=True):
            assert conn.force_debug_cursor is False
            assert conn.queries_logged is True
            ids = list(W19Article.objects.using(alias).values_list("id", flat=True).order_by("id"))
            assert ids == stock_val_results["values_list_id_flat"]
            assert conn.queries[-1]["sql"].startswith(
                'SELECT "stochelo_w19_article"."id" AS "id" FROM'
            )

            m2m_dbg = [
                (a.id, [t.slug for t in a.tags.all()])
                for a in W19Article.objects.using(alias).prefetch_related("tags").order_by("id")
            ]
            assert m2m_dbg == stock_m2m_results["m2m_forward"]
            assert 'AS "_prefetch_related_val_w19article_id"' in conn.queries[-1]["sql"]

        # Verify non-debug production path still uses direct wire on unified backends
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        prod_ids = list(W19Article.objects.using(alias).values_list("id", flat=True).order_by("id"))
        assert prod_ids == stock_val_results["values_list_id_flat"]
        prod_m2m = [
            (a.id, [t.slug for t in a.tags.all()])
            for a in W19Article.objects.using(alias).prefetch_related("tags").order_by("id")
        ]
        assert prod_m2m == stock_m2m_results["m2m_forward"]
        assert stochelo.get_telemetry().fallback_executions == 0
        if getattr(conn, "_stochelo_is_unified_backend", False):
            wsnap = stochelo.get_wire_telemetry()
            assert wsnap.direct_wire_executions == 3
            assert wsnap.direct_wire_fallbacks == 0


def test_debug_cursor_values_and_m2m_sql_parity_sqlite():
    _seed_sql_parity_data("default")
    _assert_debug_sql_parity_values_and_m2m("default")

    td = tempfile.TemporaryDirectory(prefix="stochelo_w19_sql_sq_")
    db_file = os.path.join(td.name, "w19_sql.sqlite3")
    uni_alias = "w19_sql_sq_uni"
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    try:
        _create_all_tables(uni_alias, include_auth_full=False)
        _seed_sql_parity_data(uni_alias)
        _assert_debug_sql_parity_values_and_m2m(uni_alias)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(uni_alias)
        td.cleanup()


@pytest.mark.skipif(
    not _pg_is_available(), reason="PostgreSQL 18 is not reachable on localhost:5432"
)
def test_post_migrate_benchmark_and_sql_parity_postgres():
    stock_alias = "w19_pg_stock"
    uni_alias = "w19_pg_uni"
    _register_alias(stock_alias, _pg_settings("django.db.backends.postgresql"))
    _register_alias(uni_alias, _pg_settings("stochelo.backends.postgresql"))

    def _drop_pg() -> None:
        with connections[stock_alias].cursor() as cur:
            for tbl in W19_PG_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')

    try:
        _drop_pg()
        _create_all_tables(stock_alias, include_auth_full=True)

        # 1. Batched emit_post_migrate_signal parity on both stock psycopg and unified Rust PG
        _assert_post_migrate_parity_on_alias(stock_alias, run_flush=True)
        uni_conn = connections[uni_alias]
        uni_conn.ensure_connection()
        can_flush_uni_pg = hasattr(
            getattr(uni_conn, "_stochelo_rust_session", None), "exec_sql_flush_batch"
        )
        _assert_post_migrate_parity_on_alias(uni_alias, run_flush=can_flush_uni_pg)

        # 2. Benchmark 25-app / 200-model post_migrate on live PG 18 unified backend
        stock_ms, batched_ms = _benchmark_emit_post_migrate(uni_alias, iterations=3)
        speedup = stock_ms / batched_ms if batched_ms > 0 else float("inf")
        print(
            f"\n[PostgreSQL 18 25-app/200-model post_migrate] "
            f"stock={stock_ms:.2f}ms batched={batched_ms:.2f}ms speedup={speedup:.2f}x"
        )
        assert batched_ms < stock_ms

        # 3. Debug-cursor SQL parity for values()/values_list() and M2M prefetch on stock + unified PG
        _seed_sql_parity_data(stock_alias)
        _assert_debug_sql_parity_values_and_m2m(stock_alias)
        _assert_debug_sql_parity_values_and_m2m(uni_alias)
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_pg()
        except Exception:
            pass
        _unregister_alias(uni_alias)
        _unregister_alias(stock_alias)


@pytest.mark.skipif(not _pg_is_available(), reason="PostgreSQL is unavailable")
@pytest.mark.parametrize("observer", [None, "router", "editor", "hook"])
def test_postgres_scalar_changes_refresh_auto_through(monkeypatch, observer):
    from django.db import migrations, router, transaction
    from django.db.migrations.state import ModelState, ProjectState

    from stochelo import migrations_accel

    alias = "pg_scalar_fields"
    label = "scalar_fields"
    initial = migrations.Migration("initial", label)
    initial.operations = [
        migrations.CreateModel("Tag", [("id", models.AutoField(primary_key=True))]),
        migrations.CreateModel(
            "Item",
            [
                ("id", models.AutoField(primary_key=True)),
                ("tags", models.ManyToManyField("scalar_fields.Tag", related_name="items")),
                ("old", models.IntegerField(null=True)),
            ],
        ),
    ]
    rendered = []
    render = ModelState.render

    def record(self, apps):
        rendered.append(self.name)
        return render(self, apps)

    observed = []

    def observe(item):
        tag = item._meta.get_field("tags").remote_field.model
        assert tag.items.through is item.tags.through
        observed.append(item)

    class MigrationRouter:
        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if app_label == label and model_name == "item":
                observe(hints["model"])

    def save_row(apps, schema_editor):
        Item = apps.get_model(label, "Item")
        Tag = apps.get_model(label, "Tag")
        link = Item.tags.through
        assert link is apps.get_model(label, "Item_tags")
        assert link._meta.get_field("item").remote_field.model is Item
        assert link._meta.get_field("tag").remote_field.model is Tag
        item = Item.objects.using(alias).create(value=42)
        tag = Tag.objects.using(alias).create()
        link.objects.using(alias).create(item=item, tag=tag)
        assert Tag.objects.using(alias).values_list("items__value", flat=True).get() == 42

    update = migrations.Migration("fields", label)
    update.operations = [
        migrations.AddField("Item", "value", models.IntegerField(null=True)),
        migrations.AlterField("Item", "value", models.BigIntegerField(null=True)),
        migrations.RemoveField("Item", "old"),
        migrations.RunPython(save_row, migrations.RunPython.noop),
    ]
    _register_alias(alias, _pg_settings("django.db.backends.postgresql"))
    try:
        conn = connections[alias]
        with transaction.atomic(using=alias):
            with conn.schema_editor() as editor:
                before = initial.apply(ProjectState(), editor)
            migrations_accel.install_migrations_accel()
            try:
                monkeypatch.setattr(ModelState, "render", record)

                class SchemaEditor(conn.SchemaEditorClass):
                    def add_field(self, model, field):
                        observe(field.model)
                        return super().add_field(model, field)

                with monkeypatch.context() as patch:
                    if observer == "router":
                        patch.setattr(router, "routers", [MigrationRouter()])
                    if observer == "editor":
                        patch.setattr(conn, "SchemaEditorClass", SchemaEditor)
                    with conn.schema_editor() as editor:
                        if observer == "hook":
                            add_field = editor.add_field

                            def observed_add(model, field):
                                observe(field.model)
                                return add_field(model, field)

                            patch.setattr(editor, "add_field", observed_add)
                        update.apply(before.clone(), editor)
                if observer:
                    assert observed
                else:
                    assert rendered.count("Tag") == 1
                with conn.schema_editor() as editor:
                    update.unapply(before, editor)
                with conn.cursor() as cursor:
                    cursor.execute("SELECT old FROM scalar_fields_item")
                    assert cursor.fetchall() == [(None,)]
            finally:
                migrations_accel.uninstall_migrations_accel()
            transaction.set_rollback(True, using=alias)
    finally:
        _unregister_alias(alias)
