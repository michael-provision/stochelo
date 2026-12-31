"""Tests and 120-model microbenchmark for ``stochelo.migrations_accel``."""

from __future__ import annotations

from contextlib import contextmanager
import gc
import time
from typing import Any
import weakref

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-migrations-accel-test",
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
            }
        },
        INSTALLED_APPS=[
            "django.contrib.contenttypes",
            "django.contrib.auth",
        ],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.apps.registry import Apps, apps as global_apps
from django.core.validators import MinValueValidator
from django.db import connections, migrations, models
from django.db.migrations import state as django_state, utils as django_utils
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ModelState, ProjectState, StateApps
from django.db.migrations.utils import field_is_referenced, get_references
from django.db.models import NOT_PROVIDED
from django.db.models.fields import Field
from django.db.models.fields.related import ForeignObject, ManyToManyField
from django.test.utils import override_settings
import pytest

from stochelo.migrations_accel import (
    clear_migrations_caches,
    install_migrations_accel,
    is_migrations_accel_installed,
    uninstall_migrations_accel,
)


@contextmanager
def _isolated_sqlite_connection(alias: str = "w19_isolated_sqlite"):
    """Register a fresh in-memory SQLite connection alias and tear it down cleanly."""
    connections.databases[alias] = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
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
        "TEST": {},
    }
    conn = connections[alias]
    try:
        yield conn
    finally:
        conn.close()
        try:
            del connections[alias]
        except Exception:
            pass
        connections.databases.pop(alias, None)


@contextmanager
def _accel_active():
    was_installed = is_migrations_accel_installed()
    if not was_installed:
        install_migrations_accel()
    clear_migrations_caches()
    try:
        yield
    finally:
        clear_migrations_caches()
        if not was_installed:
            uninstall_migrations_accel()


@contextmanager
def _accel_inactive():
    was_installed = is_migrations_accel_installed()
    if was_installed:
        uninstall_migrations_accel()
    try:
        yield
    finally:
        if was_installed:
            install_migrations_accel()


def _make_executor_for_graph(
    conn: Any,
    graph: MigrationGraph,
    app_label: str,
    applied_keys: set[tuple[str, str]] | None = None,
    progress_callback: Any = None,
) -> MigrationExecutor:
    ex = MigrationExecutor(conn, progress_callback=progress_callback)
    ex.loader.graph = graph
    ex.loader.disk_migrations = dict(graph.nodes)
    ex.loader.unmigrated_apps = set()
    ex.loader.migrated_apps = {app_label}
    ex.loader.replacements = {}
    if applied_keys is None:
        ex.loader.applied_migrations = ex.recorder.applied_migrations()
    else:
        ex.loader.applied_migrations = {
            k: graph.nodes[k] for k in applied_keys if k in graph.nodes
        }
    return ex


def _sqlite_schema_snapshot(conn: Any, prefix: str) -> list[tuple[str, str, str]]:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name LIKE %s AND sql IS NOT NULL "
            "ORDER BY type, name",
            [f"{prefix}%"],
        )
        return [(row[0], row[1], row[2]) for row in cursor.fetchall()]


def _state_signature(state: ProjectState) -> dict[tuple[str, str], dict[str, Any]]:
    sig: dict[tuple[str, str], dict[str, Any]] = {}
    for key, ms in sorted(state.models.items()):
        sig[key] = {
            "name": ms.name,
            "bases": ms.bases,
            "fields": {
                fname: field.deconstruct()[1:]
                for fname, field in sorted(ms.fields.items())
            },
            "options": {
                k: (
                    [idx.deconstruct() for idx in v]
                    if k == "indexes"
                    else [c.deconstruct() for c in v]
                    if k == "constraints"
                    else v
                )
                for k, v in sorted(ms.options.items())
            },
            "managers": [(name, mgr.deconstruct()) for name, mgr in ms.managers],
        }
    return sig


# ---------------------------------------------------------------------------
# 1. Lifecycle & exact restoration
# ---------------------------------------------------------------------------


def test_install_uninstall_idempotent_and_restores_exact_originals():
    with _accel_inactive():
        assert not is_migrations_accel_installed()
        originals = {
            "Apps.get_swappable_settings_name": Apps.__dict__["get_swappable_settings_name"],
            "Apps.get_models": Apps.__dict__["get_models"],
            "Apps.clear_cache": Apps.__dict__["clear_cache"],
            "StateApps.clone": StateApps.__dict__["clone"],
            "StateApps.register_model": StateApps.__dict__["register_model"],
            "StateApps.unregister_model": StateApps.__dict__["unregister_model"],
            "StateApps.clear_cache": StateApps.__dict__.get("clear_cache"),
            "ModelState.clone": ModelState.__dict__["clone"],
            "ProjectState.clone": ProjectState.__dict__["clone"],
            "ProjectState.apps": ProjectState.__dict__["apps"],
            "ProjectState.alter_field": ProjectState.__dict__["alter_field"],
            "utils.get_references": django_utils.get_references,
            "utils.field_is_referenced": django_utils.field_is_referenced,
            "state.get_references": django_state.get_references,
            "state.field_is_referenced": django_state.field_is_referenced,
            "Field.clone": Field.__dict__["clone"],
            "ForeignObject.contribute_to_related_class": ForeignObject.__dict__[
                "contribute_to_related_class"
            ],
            "ManyToManyField.contribute_to_related_class": ManyToManyField.__dict__[
                "contribute_to_related_class"
            ],
            "MigrationGraph.make_state": MigrationGraph.__dict__["make_state"],
            "Migration.apply": Migration.__dict__["apply"],
            "Migration.unapply": Migration.__dict__["unapply"],
            "MigrationExecutor._create_project_state": MigrationExecutor.__dict__[
                "_create_project_state"
            ],
            "MigrationExecutor._migrate_all_forwards": MigrationExecutor.__dict__[
                "_migrate_all_forwards"
            ],
            "MigrationExecutor._migrate_all_backwards": MigrationExecutor.__dict__[
                "_migrate_all_backwards"
            ],
        }

        install_migrations_accel()
        assert is_migrations_accel_installed()
        # Second install call is a clean no-op.
        install_migrations_accel()
        assert is_migrations_accel_installed()
        assert StateApps.__dict__["clone"] is not originals["StateApps.clone"]

        uninstall_migrations_accel()
        assert not is_migrations_accel_installed()
        # Second uninstall call is a clean no-op.
        uninstall_migrations_accel()
        assert not is_migrations_accel_installed()

        assert Apps.__dict__["get_swappable_settings_name"] is originals["Apps.get_swappable_settings_name"]
        assert Apps.__dict__["get_models"] is originals["Apps.get_models"]
        assert Apps.__dict__["clear_cache"] is originals["Apps.clear_cache"]
        assert StateApps.__dict__["clone"] is originals["StateApps.clone"]
        assert StateApps.__dict__["register_model"] is originals["StateApps.register_model"]
        assert StateApps.__dict__["unregister_model"] is originals["StateApps.unregister_model"]
        assert StateApps.__dict__.get("clear_cache") is originals["StateApps.clear_cache"]
        assert ModelState.__dict__["clone"] is originals["ModelState.clone"]
        assert ProjectState.__dict__["clone"] is originals["ProjectState.clone"]
        assert ProjectState.__dict__["apps"] is originals["ProjectState.apps"]
        assert ProjectState.__dict__["alter_field"] is originals["ProjectState.alter_field"]
        assert django_utils.get_references is originals["utils.get_references"]
        assert django_utils.field_is_referenced is originals["utils.field_is_referenced"]
        assert django_state.get_references is originals["state.get_references"]
        assert django_state.field_is_referenced is originals["state.field_is_referenced"]
        assert Field.__dict__["clone"] is originals["Field.clone"]
        assert (
            ForeignObject.__dict__["contribute_to_related_class"]
            is originals["ForeignObject.contribute_to_related_class"]
        )
        assert (
            ManyToManyField.__dict__["contribute_to_related_class"]
            is originals["ManyToManyField.contribute_to_related_class"]
        )
        assert MigrationGraph.__dict__["make_state"] is originals["MigrationGraph.make_state"]
        assert Migration.__dict__["apply"] is originals["Migration.apply"]
        assert Migration.__dict__["unapply"] is originals["Migration.unapply"]
        assert (
            MigrationExecutor.__dict__["_create_project_state"]
            is originals["MigrationExecutor._create_project_state"]
        )
        assert (
            MigrationExecutor.__dict__["_migrate_all_forwards"]
            is originals["MigrationExecutor._migrate_all_forwards"]
        )
        assert (
            MigrationExecutor.__dict__["_migrate_all_backwards"]
            is originals["MigrationExecutor._migrate_all_backwards"]
        )


# ---------------------------------------------------------------------------
# 2. Isolated O(1) swappable lookup & cache_clear behavior
# ---------------------------------------------------------------------------


def test_uninstall_clears_registry_caches_without_expiring_model_relations():
    with _accel_inactive():
        opts = global_apps.get_model("contenttypes", "ContentType")._meta
        global_apps.get_models()
        global_apps.get_swappable_settings_name(opts.label)
        with _accel_active():
            related = opts.related_objects
            many_to_many = opts.many_to_many

        assert global_apps.get_models.cache_info().currsize == 0
        assert global_apps.get_swappable_settings_name.cache_info().currsize == 0
        assert opts.related_objects is related
        assert opts.many_to_many is many_to_many


def test_state_apps_clear_cache_preserves_global_apps_cache():
    with _accel_active():
        global_apps.clear_cache()
        assert global_apps.get_swappable_settings_name.cache_info().currsize == 0
        assert global_apps.get_models.cache_info().currsize == 0

        _ = global_apps.get_swappable_settings_name("contenttypes.ContentType")
        _ = global_apps.get_models()
        assert global_apps.get_swappable_settings_name.cache_info().currsize == 1
        assert global_apps.get_models.cache_info().currsize == 1

        ps = ProjectState()
        ps.add_model(
            ModelState(
                "w19sw",
                "Widget",
                [("id", models.BigAutoField(primary_key=True))],
            )
        )
        sa = ps.apps
        with sa.bulk_update():
            pass
        sa.clear_cache()

        # Global registry caches remain intact.
        assert global_apps.get_swappable_settings_name.cache_info().currsize == 1
        assert global_apps.get_models.cache_info().currsize == 1
        _ = global_apps.get_swappable_settings_name("contenttypes.ContentType")
        assert global_apps.get_swappable_settings_name.cache_info().hits == 1

        # Calling global_apps.clear_cache() resets global caches cleanly.
        global_apps.clear_cache()
        assert global_apps.get_swappable_settings_name.cache_info().currsize == 0
        assert global_apps.get_models.cache_info().currsize == 0


def test_swappable_lookup_case_insensitive_and_respects_override_settings():
    with _accel_active():
        ps = ProjectState()
        ps.add_model(
            ModelState(
                "w19auth",
                "BaseAccount",
                [("id", models.BigAutoField(primary_key=True))],
                options={"swappable": "W19_ACCOUNT_MODEL"},
            )
        )
        ps.add_model(
            ModelState(
                "w19custom",
                "CustomAccount",
                [("id", models.BigAutoField(primary_key=True))],
            )
        )
        ps.add_model(
            ModelState(
                "w19custom",
                "AltAccount",
                [("id", models.BigAutoField(primary_key=True))],
            )
        )

        with override_settings(W19_ACCOUNT_MODEL="w19custom.CustomAccount"):
            sa = ps.apps
            assert sa.get_swappable_settings_name("w19auth.BaseAccount") == "W19_ACCOUNT_MODEL"
            assert sa.get_swappable_settings_name("w19auth.baseaccount") == "W19_ACCOUNT_MODEL"
            assert sa.get_swappable_settings_name("w19custom.CustomAccount") == "W19_ACCOUNT_MODEL"
            assert sa.get_swappable_settings_name("w19custom.customaccount") == "W19_ACCOUNT_MODEL"
            assert sa.get_swappable_settings_name("w19custom.AltAccount") is None

            # Cloned StateApps inherits fast swappable map.
            sa_clone = sa.clone()
            assert sa_clone.get_swappable_settings_name("w19custom.CustomAccount") == "W19_ACCOUNT_MODEL"

            # Changing the swappable setting invalidates immediately on existing StateApps.
            with override_settings(W19_ACCOUNT_MODEL="w19custom.AltAccount"):
                assert sa.get_swappable_settings_name("w19custom.AltAccount") == "W19_ACCOUNT_MODEL"
                assert sa.get_swappable_settings_name("w19custom.CustomAccount") is None
                assert sa.get_swappable_settings_name("w19auth.BaseAccount") == "W19_ACCOUNT_MODEL"

            # Reverted setting also takes effect immediately.
            assert sa.get_swappable_settings_name("w19custom.CustomAccount") == "W19_ACCOUNT_MODEL"
            assert sa.get_swappable_settings_name("w19custom.AltAccount") is None

            # Unregistering the swappable model clears its mapping.
            sa_clone.unregister_model("w19auth", "baseaccount")
            assert sa_clone.get_swappable_settings_name("w19auth.BaseAccount") is None
            assert sa_clone.get_swappable_settings_name("w19custom.CustomAccount") is None


@pytest.mark.parametrize("deferred", [False, True])
def test_state_apps_releases_completed_model_callbacks_without_collection(deferred):
    with _accel_active():
        apps = StateApps(set(), {})
        state = ModelState("relations", "Author", [])
        if not deferred:
            author = state.render(apps)
        calls = []

        def callback(*models):
            calls.append(models)

        reference = weakref.ref(callback)
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            key = ("relations", "author")
            apps.lazy_model_operation(callback, key, key)
            del callback
            if deferred:
                assert reference() is not None
                author = state.render(apps)
            assert calls == [(author, author)]
            assert not apps._pending_operations
            assert reference() is None
        finally:
            if was_enabled:
                gc.enable()


def test_state_apps_lazy_model_operation_preserves_pending_order_and_errors():
    with _accel_active():
        apps = StateApps(set(), {})
        first = ("relations", "author")
        second = ("relations", "book")
        calls = []
        apps.lazy_model_operation(lambda: calls.append(()))
        apps.lazy_model_operation(lambda *args: calls.append(args), first, second, first)
        apps.lazy_model_operation(lambda *args: calls.append(args), second)
        author = ModelState("relations", "Author", []).render(apps)
        assert calls == [()]
        book = ModelState("relations", "Book", []).render(apps)
        assert calls == [(), (book,), (author, book, author)]

        def reject(model):
            raise LookupError(model.__name__)

        with pytest.raises(LookupError, match="Author"):
            apps.lazy_model_operation(reject, first)
        assert not apps._pending_operations


def test_state_apps_lazy_model_operation_preserves_unresolved_relation_diagnostic():
    def diagnostic():
        state = ModelState(
            "relations",
            "Book",
            [("author", models.ForeignKey("relations.Author", models.CASCADE))],
        )
        with pytest.raises(ValueError) as error:
            StateApps(set(), {("relations", "book"): state})
        return str(error.value)

    with _accel_inactive():
        expected = diagnostic()
    with _accel_active():
        assert diagnostic() == expected


def test_state_apps_lazy_model_operation_respects_registry_overrides(monkeypatch):
    with _accel_inactive():
        original = Apps.lazy_model_operation
        assert StateApps.lazy_model_operation is original
        with _accel_active():
            assert Apps.lazy_model_operation is original
            with monkeypatch.context() as patch:
                calls = []
                patch.setattr(Apps, "lazy_model_operation", lambda self, fn: calls.append(fn))
                StateApps(set(), {}).lazy_model_operation(int)
                assert calls == [int]
        assert StateApps.lazy_model_operation is original

        def custom(self, fn):
            fn()

        with monkeypatch.context() as patch:
            patch.setattr(StateApps, "lazy_model_operation", custom)
            with _accel_active():
                assert StateApps.lazy_model_operation is custom
            assert StateApps.lazy_model_operation is custom


def test_state_apps_pending_callbacks_survive_uninstall():
    with _accel_inactive():
        calls = []
        with _accel_active():
            apps = StateApps(set(), {})
            key = ("relations", "author")
            apps.lazy_model_operation(calls.append, key)
            apps._pending_operations[key][0].func = lambda model: calls.append(model.__name__)
        ModelState("relations", "Author", []).render(apps)
        assert calls == ["Author"]
        assert not apps._pending_operations


# ---------------------------------------------------------------------------
# 3. Fast StateApps.clone / ModelState.clone / ProjectState.clone
# ---------------------------------------------------------------------------


def test_state_apps_and_model_state_clone_parity():
    with _accel_active():
        ps = ProjectState()
        ps.add_model(
            ModelState(
                "w19cl",
                "Item",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("name", models.CharField(max_length=100)),
                ],
                options={"ordering": ["name"]},
            )
        )
        ms = ps.models["w19cl", "item"]
        assert ms.name_lower == "item"
        ms_clone = ms.clone()
        ms_clone.name = "RenamedItem"
        assert ms_clone.name_lower == "renameditem"
        assert ms.name_lower == "item"

        sa = ps.apps
        sa_clone = sa.clone()
        assert sa_clone is not sa
        assert sa_clone.apps_ready is True
        assert sa_clone.models_ready is True
        assert sa_clone.ready is True
        assert sa_clone.loading is True
        assert sa_clone._lock is None
        assert sa_clone.ready_event is None
        assert sa_clone.stored_app_configs == []
        assert sa_clone.real_models is sa.real_models
        assert sa_clone.all_models is not sa.all_models
        assert sa_clone.all_models["w19cl"] is not sa.all_models["w19cl"]
        assert sa_clone.app_configs["w19cl"].apps is sa_clone
        assert sa_clone.app_configs["w19cl"].models is sa_clone.all_models["w19cl"]
        assert sa_clone.get_model("w19cl", "Item") is sa.get_model("w19cl", "Item")


# ---------------------------------------------------------------------------
# 4. Mutation-proof Field.clone()
# ---------------------------------------------------------------------------


def test_field_clone_mutable_choices_validators_and_mutations():
    with _accel_active():
        # Mutable list of tuple choices: clones must never alias the list.
        choices_list = [("a", "Alpha"), ("b", "Beta")]
        f = models.CharField(max_length=32, choices=choices_list, default="a")
        c1 = f.clone()
        c2 = f.clone()
        assert c1.choices == [("a", "Alpha"), ("b", "Beta")]
        assert c2.choices == [("a", "Alpha"), ("b", "Beta")]
        c1.choices.append(("c", "Gamma"))
        assert c2.choices == [("a", "Alpha"), ("b", "Beta")]
        assert f.choices == [("a", "Alpha"), ("b", "Beta")]

        # Mutating the source field directly invalidates the cache immediately.
        f.default = NOT_PROVIDED
        f.max_length = 99
        f._choices.append(("d", "Delta"))
        c3 = f.clone()
        assert c3.default is NOT_PROVIDED
        assert c3.max_length == 99
        assert ("d", "Delta") in c3.choices

        # Mutable error_messages dict and limit_choices_to dict: no aliasing across clones.
        err_msgs = {"invalid": "bad value"}
        fe = models.CharField(max_length=16, error_messages=err_msgs)
        ce1 = fe.clone()
        ce2 = fe.clone()
        ce1._error_messages["extra"] = "mutated"
        assert "extra" not in ce2._error_messages
        assert "extra" not in fe._error_messages

        lct = {"is_active": True}
        fl = models.ForeignKey("w19.Parent", on_delete=models.CASCADE, limit_choices_to=lct)
        cl1 = fl.clone()
        cl2 = fl.clone()
        cl1.remote_field.limit_choices_to["flag"] = False
        assert "flag" not in cl2.remote_field.limit_choices_to
        assert "flag" not in fl.remote_field.limit_choices_to

        # Mutable validators list: no aliasing and exact validator preservation.
        v1 = MinValueValidator(5)
        fv = models.IntegerField(validators=[v1])
        cv1 = fv.clone()
        cv2 = fv.clone()
        cv1._validators.append(MinValueValidator(10))
        assert len(cv2._validators) == 1
        assert cv2._validators[0] is v1

        # Mutating ForeignKey remote_field attributes invalidates cache.
        fk = models.ForeignKey("w19.Parent", on_delete=models.CASCADE, to_field="code")
        fk1 = fk.clone()
        assert fk1.remote_field.model == "w19.parent"
        assert fk1.remote_field.field_name == "code"
        fk.remote_field.model = "w19.RenamedParent"
        fk.remote_field.field_name = "slug"
        fk2 = fk.clone()
        assert fk2.remote_field.model == "w19.renamedparent"
        assert fk2.remote_field.field_name == "slug"


def test_field_clone_auth_user_model_override_and_custom_subclass():
    with _accel_active():
        if "auth" in global_apps.app_configs:
            fk = models.ForeignKey("auth.User", on_delete=models.CASCADE)
            c1 = fk.clone()
            assert getattr(c1.remote_field.model, "setting_name", None) == "AUTH_USER_MODEL"

            with override_settings(AUTH_USER_MODEL="contenttypes.ContentType"):
                fk_ct = models.ForeignKey("contenttypes.ContentType", on_delete=models.CASCADE)
                c_ct1 = fk_ct.clone()
                assert (
                    getattr(c_ct1.remote_field.model, "setting_name", None)
                    == "AUTH_USER_MODEL"
                )
            # Outside override_settings, ContentType is no longer swapped for AUTH_USER_MODEL.
            c_ct2 = fk_ct.clone()
            assert getattr(c_ct2.remote_field.model, "setting_name", None) is None

        # Custom Field subclass overriding deconstruct() must bypass cache.
        counter = {"n": 0}

        class DynamicCharField(models.CharField):
            def deconstruct(self):
                counter["n"] += 1
                name, path, args, kwargs = super().deconstruct()
                kwargs["max_length"] = 10 + counter["n"]
                return name, path, args, kwargs

        df = DynamicCharField(max_length=10)
        d1 = df.clone()
        d2 = df.clone()
        assert d1.max_length == 11
        assert d2.max_length == 12
        assert counter["n"] == 2


# ---------------------------------------------------------------------------
# 5. Reverse-reference index (get_references / field_is_referenced)
# ---------------------------------------------------------------------------


def test_get_references_and_field_is_referenced_preserves_lazy_relations():
    def build_state() -> ProjectState:
        ps = ProjectState()
        ps.add_model(
            ModelState(
                "w19ref",
                "Owner",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("code", models.CharField(max_length=32, unique=True)),
                    ("note", models.TextField(default="")),
                ],
            )
        )
        ps.add_model(
            ModelState(
                "w19ref",
                "Category",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("slug", models.CharField(max_length=32, unique=True)),
                    ("description", models.TextField(default="")),
                ],
            )
        )
        ps.add_model(
            ModelState(
                "w19ref",
                "Membership",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    ("owner", models.ForeignKey("w19ref.Owner", on_delete=models.CASCADE)),
                    ("group", models.ForeignKey("w19ref.Group", on_delete=models.CASCADE)),
                ],
            )
        )
        ps.add_model(
            ModelState(
                "w19ref",
                "Group",
                [
                    ("id", models.BigAutoField(primary_key=True)),
                    (
                        "owner_by_code",
                        models.ForeignKey(
                            "w19ref.Owner",
                            on_delete=models.CASCADE,
                            to_field="code",
                        ),
                    ),
                    (
                        "category",
                        models.ForeignKey(
                            "w19ref.Category",
                            on_delete=models.CASCADE,
                            to_field="slug",
                        ),
                    ),
                    (
                        "members",
                        models.ManyToManyField(
                            "w19ref.Owner",
                            through="w19ref.Membership",
                            through_fields=("group", "owner"),
                        ),
                    ),
                ],
            )
        )
        return ps

    with _accel_inactive():
        ps_stock = build_state()
        stock_checks = {
            (mk, fn): django_utils.field_is_referenced(ps_stock, mk, (fn, f))
            for mk, ms in ps_stock.models.items()
            for fn, f in ms.fields.items()
        }

    with _accel_active():
        ps = build_state()
        accel_checks = {
            (mk, fn): field_is_referenced(ps, mk, (fn, f))
            for mk, ms in ps.models.items()
            for fn, f in ms.fields.items()
        }
        assert accel_checks == stock_checks
        assert ps._relations is None

        cat_state = ps.models["w19ref", "category"]
        assert field_is_referenced(ps, ("w19ref", "category"), ("slug", cat_state.fields["slug"]))
        assert not field_is_referenced(
            ps, ("w19ref", "category"), ("description", cat_state.fields["description"])
        )
        assert ps._relations is None

        refs_owner = [
            (ms.name_lower, fname)
            for ms, fname, _, _ in get_references(ps, ("w19ref", "owner"))
        ]
        assert sorted(refs_owner) == [
            ("group", "members"),
            ("group", "owner_by_code"),
            ("membership", "owner"),
        ]

        refs_membership = [
            (ms.name_lower, fname, bool(ref.through))
            for ms, fname, _, ref in get_references(ps, ("w19ref", "membership"))
        ]
        assert refs_membership == [("group", "members", True)]
        assert ps._relations is None

        # Non-relational alter_field without apps does not populate _relations either.
        ps.alter_field("w19ref", "category", "description", models.CharField(max_length=100), True)
        assert ps._relations is None

        # Removing the FK to slug updates rev_refs immediately.
        ps.remove_field("w19ref", "group", "category")
        assert not field_is_referenced(
            ps, ("w19ref", "category"), ("slug", cat_state.fields["slug"])
        )
        assert ps._relations is None


# ---------------------------------------------------------------------------
# 6. Prefix-checkpoint cache, custom Operation bypass, settings sensitivity
# ---------------------------------------------------------------------------


def test_checkpoint_cache_isolation_and_custom_operation_bypass():
    with _accel_active():
        custom_calls = {"count": 0}

        class StatefulCustomOp(Operation):
            reversible = True

            def state_forwards(self, app_label, state):
                custom_calls["count"] += 1
                state.add_field(
                    app_label,
                    "item",
                    f"dyn_{custom_calls['count']}",
                    models.IntegerField(default=custom_calls["count"]),
                    preserve_default=True,
                )

            def database_forwards(self, app_label, schema_editor, from_state, to_state):
                pass

            def database_backwards(self, app_label, schema_editor, from_state, to_state):
                pass

            def describe(self):
                return "StatefulCustomOp"

        graph = MigrationGraph()
        m1_cls = type(
            "Mig0001",
            (Migration,),
            {
                "operations": [
                    migrations.CreateModel(
                        "Item",
                        [
                            ("id", models.BigAutoField(primary_key=True)),
                            ("title", models.CharField(max_length=64)),
                        ],
                    )
                ]
            },
        )
        m2_cls = type(
            "Mig0002",
            (Migration,),
            {
                "operations": [StatefulCustomOp()],
                "dependencies": [("w19cp", "0001_initial")],
            },
        )
        m3_cls = type(
            "Mig0003",
            (Migration,),
            {
                "operations": [
                    migrations.AddField("Item", "extra", models.BooleanField(default=False))
                ],
                "dependencies": [("w19cp", "0002_custom")],
            },
        )
        m1 = m1_cls("0001_initial", "w19cp")
        m2 = m2_cls("0002_custom", "w19cp")
        m3 = m3_cls("0003_after", "w19cp")
        graph.add_node(("w19cp", "0001_initial"), m1)
        graph.add_node(("w19cp", "0002_custom"), m2)
        graph.add_node(("w19cp", "0003_after"), m3)
        graph.add_dependency(m2, ("w19cp", "0002_custom"), ("w19cp", "0001_initial"))
        graph.add_dependency(m3, ("w19cp", "0003_after"), ("w19cp", "0002_custom"))

        # First call caches m1 pure prefix, runs custom op (count -> 1).
        st1 = graph.make_state(("w19cp", "0003_after"))
        assert custom_calls["count"] == 1
        assert "dyn_1" in st1.models["w19cp", "item"].fields
        assert "extra" in st1.models["w19cp", "item"].fields

        # Mutate returned state directly and verify cached m1 checkpoint is completely isolated.
        st_m1 = graph.make_state(("w19cp", "0001_initial"))
        _ = st_m1.apps
        st_m1.models["w19cp", "item"].fields["injected"] = models.IntegerField(default=0)
        st_m1_fresh = graph.make_state(("w19cp", "0001_initial"))
        assert "injected" not in st_m1_fresh.models["w19cp", "item"].fields
        assert "injected" not in {
            f.name for f in st_m1_fresh.apps.get_model("w19cp", "Item")._meta.fields
        }

        # Second call to m3 MUST re-execute StatefulCustomOp (count -> 2) rather than caching past it!
        st2 = graph.make_state(("w19cp", "0003_after"))
        assert custom_calls["count"] == 2
        assert "dyn_2" in st2.models["w19cp", "item"].fields
        assert "dyn_1" not in st2.models["w19cp", "item"].fields

        # DEFAULT_AUTO_FIELD override invalidates rendered StateApps template.
        g_pk = MigrationGraph()
        mpk_cls = type(
            "MigAutoPK",
            (Migration,),
            {"operations": [migrations.CreateModel("AutoPkThing", [])]},
        )
        g_pk.add_node(("w19pk", "0001_initial"), mpk_cls("0001_initial", "w19pk"))
        with override_settings(DEFAULT_AUTO_FIELD="django.db.models.BigAutoField"):
            pk_big = g_pk.make_state(("w19pk", "0001_initial")).apps.get_model(
                "w19pk", "AutoPkThing"
            )._meta.pk
            assert isinstance(pk_big, models.BigAutoField)
        with override_settings(DEFAULT_AUTO_FIELD="django.db.models.AutoField"):
            pk_small = g_pk.make_state(("w19pk", "0001_initial")).apps.get_model(
                "w19pk", "AutoPkThing"
            )._meta.pk
            assert type(pk_small) is models.AutoField


# ---------------------------------------------------------------------------
# 7. Full functional equivalence across ALL built-in migration operations
# ---------------------------------------------------------------------------


def _build_comprehensive_operations_graph(app_label: str) -> MigrationGraph:
    def seed_data_forwards(apps, schema_editor):
        Workspace = apps.get_model(app_label, "Workspace")
        Article = apps.get_model(app_label, "Article")
        ws = Workspace.objects.using(schema_editor.connection.alias).create(name="Alpha")
        Article.objects.using(schema_editor.connection.alias).create(
            workspace=ws, title="First", score=10
        )
        # Verify reverse relation descriptor is intact when RunPython runs!
        assert ws.articles.using(schema_editor.connection.alias).count() == 1

    def seed_data_backwards(apps, schema_editor):
        Workspace = apps.get_model(app_label, "Workspace")
        Article = apps.get_model(app_label, "Article")
        Article.objects.using(schema_editor.connection.alias).all().delete()
        Workspace.objects.using(schema_editor.connection.alias).all().delete()

    graph = MigrationGraph()
    m1_ops = [
        migrations.CreateModel(
            "Workspace",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=120)),
            ],
        ),
        migrations.CreateModel(
            "Article",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "workspace",
                    models.ForeignKey(
                        f"{app_label}.Workspace",
                        on_delete=models.CASCADE,
                        related_name="articles",
                    ),
                ),
                ("title", models.CharField(max_length=200)),
                ("score", models.IntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            "Tag",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("label", models.CharField(max_length=64)),
            ],
        ),
    ]
    m2_ops = [
        migrations.AddField(
            "Article",
            "summary",
            models.CharField(max_length=100, default="none"),
            preserve_default=False,
        ),
        migrations.AlterField(
            "Article",
            "summary",
            models.CharField(max_length=255, default=""),
        ),
        migrations.AddIndex(
            "Article",
            models.Index(fields=["title"], name=f"{app_label}_art_title_idx"),
        ),
        migrations.RenameIndex(
            "Article",
            old_name=f"{app_label}_art_title_idx",
            new_name=f"{app_label}_art_title_v2_idx",
        ),
        migrations.AddConstraint(
            "Article",
            models.CheckConstraint(
                condition=models.Q(score__gte=0),
                name=f"{app_label}_art_score_gte_0",
            ),
        ),
        migrations.AlterUniqueTogether("Article", {("workspace", "title")}),
        migrations.AlterModelTableComment("Article", "Articles table"),
        migrations.AlterModelOptions("Article", {"ordering": ["-score"]}),
        migrations.RunSQL("SELECT 1", reverse_sql="SELECT 1"),
        migrations.RunPython(seed_data_forwards, seed_data_backwards),
        migrations.AddField(
            "Article",
            "tags",
            models.ManyToManyField(f"{app_label}.Tag", blank=True),
        ),
        migrations.CreateModel(
            "DraftNote",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "workspace",
                    models.ForeignKey(f"{app_label}.Workspace", on_delete=models.CASCADE),
                ),
                ("body", models.TextField(default="")),
            ],
        ),
        migrations.AddField("DraftNote", "pinned", models.BooleanField(default=False)),
        migrations.RenameField("DraftNote", "body", "content"),
        migrations.AddIndex(
            "DraftNote",
            models.Index(fields=["pinned"], name=f"{app_label}_dn_pinned_idx"),
        ),
        migrations.RemoveIndex("DraftNote", name=f"{app_label}_dn_pinned_idx"),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL("SELECT 1", reverse_sql="SELECT 1")],
            state_operations=[
                migrations.AlterModelOptions("DraftNote", {"verbose_name": "Draft Note"})
            ],
        ),
    ]
    m3_ops = [
        migrations.RenameModel("DraftNote", "Memo"),
        migrations.AlterModelTable("Memo", f"{app_label}_custom_memo"),
        migrations.RemoveConstraint("Article", name=f"{app_label}_art_score_gte_0"),
        migrations.RemoveField("Memo", "pinned"),
        migrations.DeleteModel("Memo"),
    ]

    specs = [
        ("0001_initial", m1_ops, []),
        ("0002_features", m2_ops, [(app_label, "0001_initial")]),
        ("0003_cleanup", m3_ops, [(app_label, "0002_features")]),
    ]
    for name, ops, deps in specs:
        cls = type(f"Mig_{app_label}_{name}", (Migration,), {"operations": ops, "dependencies": deps})
        mig = cls(name, app_label)
        graph.add_node((app_label, name), mig)
        for dep in deps:
            graph.add_dependency(mig, (app_label, name), dep, skip_validation=True)
    graph.validate_consistency()
    return graph


def test_full_migration_equivalence_stock_vs_accel():
    app_label = "w19eq"
    graph = _build_comprehensive_operations_graph(app_label)

    def run_scenario(alias: str) -> dict[str, Any]:
        callbacks: list[tuple[Any, ...]] = []

        def cb(*args):
            callbacks.append(tuple(str(a) for a in args))

        with _isolated_sqlite_connection(alias) as conn:
            # Forward to 0003
            ex = _make_executor_for_graph(conn, graph, app_label, progress_callback=cb)
            st_fwd_3 = ex.migrate([(app_label, "0003_cleanup")])
            schema_fwd_3 = _sqlite_schema_snapshot(conn, app_label)
            ps_3 = ex.loader.project_state([(app_label, "0003_cleanup")])
            _ = ps_3.apps

            # Collect SQL for 0002 forward & backward
            sql_fwd_2 = ex.loader.collect_sql([(graph.nodes[app_label, "0002_features"], False)])
            sql_bwd_2 = ex.loader.collect_sql([(graph.nodes[app_label, "0002_features"], True)])

            # Rollback 0003 -> 0002 -> 0001 -> None
            ex2 = _make_executor_for_graph(conn, graph, app_label, progress_callback=cb)
            st_bwd_2 = ex2.migrate([(app_label, "0002_features")])
            schema_bwd_2 = _sqlite_schema_snapshot(conn, app_label)
            ps_2 = ex2.loader.project_state([(app_label, "0002_features")])
            Article2 = ps_2.apps.get_model(app_label, "Article")
            assert Article2.objects.using(alias).count() == 1

            ex3 = _make_executor_for_graph(conn, graph, app_label, progress_callback=cb)
            st_bwd_1 = ex3.migrate([(app_label, "0001_initial")])
            schema_bwd_1 = _sqlite_schema_snapshot(conn, app_label)

            ex4 = _make_executor_for_graph(conn, graph, app_label, progress_callback=cb)
            st_bwd_0 = ex4.migrate([(app_label, None)])
            schema_bwd_0 = _sqlite_schema_snapshot(conn, app_label)

            # Forward again to 0002 to verify full re-apply
            ex5 = _make_executor_for_graph(conn, graph, app_label, progress_callback=cb)
            st_re_2 = ex5.migrate([(app_label, "0002_features")])
            schema_re_2 = _sqlite_schema_snapshot(conn, app_label)

            return {
                "st_fwd_3": _state_signature(st_fwd_3),
                "st_bwd_2": _state_signature(st_bwd_2),
                "st_bwd_1": _state_signature(st_bwd_1),
                "st_bwd_0": _state_signature(st_bwd_0),
                "st_re_2": _state_signature(st_re_2),
                "schema_fwd_3": schema_fwd_3,
                "schema_bwd_2": schema_bwd_2,
                "schema_bwd_1": schema_bwd_1,
                "schema_bwd_0": schema_bwd_0,
                "schema_re_2": schema_re_2,
                "callbacks": callbacks,
                "sql_fwd_2": sql_fwd_2,
                "sql_bwd_2": sql_bwd_2,
            }

    with _accel_inactive():
        stock_res = run_scenario("w19_eq_stock")
    with _accel_active():
        accel_res = run_scenario("w19_eq_accel")

    for key in stock_res:
        assert accel_res[key] == stock_res[key], f"Mismatch in {key}"


def test_structural_alter_model_options_flushes_before_next_op():
    """Verify AlterModelOptions(managed=False) flushes so subsequent AddField skips DDL."""
    app_label = "w19man"
    graph = MigrationGraph()
    m1 = type(
        "M1",
        (Migration,),
        {
            "operations": [
                migrations.CreateModel(
                    "Ghost",
                    [("id", models.BigAutoField(primary_key=True, serialize=False))],
                ),
            ]
        },
    )("0001_initial", app_label)
    m2 = type(
        "M2",
        (Migration,),
        {
            "operations": [
                migrations.AlterModelOptions("Ghost", {"managed": False}),
                migrations.AddField("Ghost", "skipped_col", models.IntegerField(default=0)),
            ],
            "dependencies": [(app_label, "0001_initial")],
        },
    )("0002_unmanaged", app_label)
    graph.add_node((app_label, "0001_initial"), m1)
    graph.add_node((app_label, "0002_unmanaged"), m2)
    graph.add_dependency(m2, (app_label, "0002_unmanaged"), (app_label, "0001_initial"))

    def run_once(alias: str) -> list[str]:
        with _isolated_sqlite_connection(alias) as conn:
            ex = _make_executor_for_graph(conn, graph, app_label)
            ex.migrate([(app_label, "0002_unmanaged")])
            with conn.cursor() as cur:
                cur.execute(f"PRAGMA table_info({app_label}_ghost)")
                return [row[1] for row in cur.fetchall()]

    with _accel_inactive():
        stock_cols = run_once("w19_man_stock")
    with _accel_active():
        accel_cols = run_once("w19_man_accel")

    assert stock_cols == ["id"]
    assert accel_cols == stock_cols


# ---------------------------------------------------------------------------
# 8. Synthetic 120-model / 100-migration benchmark (hub-and-spoke schema)
# ---------------------------------------------------------------------------


def _build_120_model_100_migration_graph(app_label: str = "w19bench") -> MigrationGraph:
    """Build a synthetic 120-model / 100-migration graph around a central ``Workspace`` hub."""
    graph = MigrationGraph()
    prev: str | None = None
    for i in range(1, 100):
        name = f"{i:04d}_step"
        ops: list[Operation] = []
        if i == 1:
            ops.append(
                migrations.CreateModel(
                    "Workspace",
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("name", models.CharField(max_length=200)),
                        ("slug", models.SlugField(max_length=100, unique=True)),
                        ("is_active", models.BooleanField(default=True)),
                        ("created_at", models.DateTimeField(auto_now_add=True)),
                    ],
                )
            )
            for j in range(1, 20):
                ops.append(
                    migrations.CreateModel(
                        f"Aux{j:02d}",
                        [
                            ("id", models.BigAutoField(primary_key=True, serialize=False)),
                            ("label", models.CharField(max_length=120)),
                            ("code", models.IntegerField(default=0)),
                            (
                                "workspace",
                                models.ForeignKey(
                                    f"{app_label}.Workspace",
                                    on_delete=models.CASCADE,
                                ),
                            ),
                        ],
                    )
                )
        elif i <= 98:
            mname = f"Leaf{i:03d}"
            ops.append(
                migrations.CreateModel(
                    mname,
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        (
                            "workspace",
                            models.ForeignKey(
                                f"{app_label}.Workspace",
                                on_delete=models.CASCADE,
                            ),
                        ),
                        ("title", models.CharField(max_length=255)),
                        ("description", models.TextField(blank=True, default="")),
                        (
                            "status",
                            models.CharField(
                                max_length=32,
                                default="draft",
                                choices=[("draft", "Draft"), ("open", "Open")],
                            ),
                        ),
                        (
                            "amount",
                            models.DecimalField(
                                max_digits=12, decimal_places=2, null=True
                            ),
                        ),
                        ("priority", models.IntegerField(default=0)),
                        ("is_archived", models.BooleanField(default=False)),
                        ("created_at", models.DateTimeField(auto_now_add=True)),
                        ("updated_at", models.DateTimeField(auto_now=True)),
                    ],
                )
            )
            ops.append(
                migrations.AlterField(mname, "title", models.CharField(max_length=500))
            )
        else:
            for k in range(99, 102):
                mname = f"Leaf{k:03d}"
                ops.append(
                    migrations.CreateModel(
                        mname,
                        [
                            ("id", models.BigAutoField(primary_key=True, serialize=False)),
                            (
                                "workspace",
                                models.ForeignKey(
                                    f"{app_label}.Workspace",
                                    on_delete=models.CASCADE,
                                ),
                            ),
                            ("title", models.CharField(max_length=255)),
                            ("count", models.IntegerField(default=0)),
                        ],
                    )
                )
        mig_cls = type(
            f"Migration_{app_label}_{name}",
            (Migration,),
            {
                "operations": ops,
                "dependencies": [(app_label, prev)] if prev else [],
            },
        )
        mig = mig_cls(name, app_label)
        graph.add_node((app_label, name), mig)
        if prev:
            graph.add_dependency(
                mig, (app_label, name), (app_label, prev), skip_validation=True
            )
        prev = name

    assert prev is not None
    leaf_ops: list[Operation] = [
        migrations.AddField(
            "Leaf002", "extra_a", models.CharField(max_length=100, null=True)
        ),
        migrations.AddField("Leaf002", "extra_b", models.IntegerField(default=0)),
        migrations.AlterField(
            "Leaf002", "extra_a", models.CharField(max_length=250, null=True)
        ),
        migrations.AddIndex(
            "Leaf002",
            models.Index(fields=["extra_a"], name=f"{app_label}_l002_ea_idx"),
        ),
        migrations.AddIndex(
            "Leaf002",
            models.Index(fields=["extra_b"], name=f"{app_label}_l002_eb_idx"),
        ),
        migrations.AddConstraint(
            "Leaf002",
            models.CheckConstraint(
                condition=models.Q(extra_b__gte=0),
                name=f"{app_label}_l002_eb_gte_0",
            ),
        ),
        migrations.AlterModelOptions("Leaf002", {"ordering": ["id"]}),
        migrations.RunSQL("SELECT 1", reverse_sql="SELECT 1"),
        migrations.AddField(
            "Leaf003", "tag", models.CharField(max_length=64, null=True)
        ),
        migrations.AlterField(
            "Leaf003", "tag", models.CharField(max_length=128, null=True)
        ),
        migrations.AddIndex(
            "Leaf003",
            models.Index(fields=["tag"], name=f"{app_label}_l003_tag_idx"),
        ),
        migrations.AlterModelOptions("Leaf003", {"ordering": ["-id"]}),
        migrations.RunSQL("SELECT 1", reverse_sql="SELECT 1"),
        migrations.CreateModel(
            "LeafExtra",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "workspace",
                    models.ForeignKey(
                        f"{app_label}.Workspace",
                        on_delete=models.CASCADE,
                    ),
                ),
                ("note", models.TextField(default="")),
            ],
        ),
        migrations.AddField("LeafExtra", "flag", models.BooleanField(default=False)),
        migrations.AddIndex(
            "LeafExtra",
            models.Index(fields=["flag"], name=f"{app_label}_lex_flag_idx"),
        ),
        migrations.AlterField(
            "LeafExtra", "note", models.TextField(blank=True, default="")
        ),
        migrations.AlterModelOptions("LeafExtra", {"verbose_name": "Leaf Extra"}),
        migrations.RunSQL("SELECT 1", reverse_sql="SELECT 1"),
        migrations.AddConstraint(
            "LeafExtra",
            models.CheckConstraint(
                condition=models.Q(id__gte=0),
                name=f"{app_label}_lex_id_gte_0",
            ),
        ),
    ]
    leaf_cls = type(
        f"Migration_{app_label}_0100_leaf",
        (Migration,),
        {"operations": leaf_ops, "dependencies": [(app_label, prev)]},
    )
    leaf_mig = leaf_cls("0100_leaf", app_label)
    graph.add_node((app_label, "0100_leaf"), leaf_mig)
    graph.add_dependency(
        leaf_mig, (app_label, "0100_leaf"), (app_label, prev), skip_validation=True
    )
    graph.validate_consistency()
    return graph


def test_benchmark_120_models_100_migrations_speedup():
    app_label = "w19bench"
    graph = _build_120_model_100_migration_graph(app_label)
    all_keys = set(graph.nodes.keys())
    prev_keys = all_keys - {(app_label, "0100_leaf")}

    def run_rollback_and_forward(conn: Any) -> tuple[float, dict[str, Any]]:
        t0 = time.perf_counter()
        ex1 = _make_executor_for_graph(conn, graph, app_label, applied_keys=all_keys)
        ex1.migrate([(app_label, "0099_step")])
        prev_state = ex1.loader.project_state([(app_label, "0099_step")])
        _ = prev_state.apps

        ex2 = _make_executor_for_graph(conn, graph, app_label, applied_keys=prev_keys)
        ex2.migrate([(app_label, "0100_leaf")])
        leaf_state = ex2.loader.project_state([(app_label, "0100_leaf")])
        _ = leaf_state.apps
        dt = time.perf_counter() - t0

        schema_leaf = _sqlite_schema_snapshot(conn, app_label)
        return dt, {
            "prev_sig": _state_signature(prev_state),
            "leaf_sig": _state_signature(leaf_state),
            "schema_leaf": schema_leaf,
            "prev_model_count": len(prev_state.models),
            "leaf_model_count": len(leaf_state.models),
        }

    # Prepare two identical databases already migrated to 0100_leaf.
    with _isolated_sqlite_connection("w19_bench_stock") as conn_stock, _isolated_sqlite_connection(
        "w19_bench_accel"
    ) as conn_accel:
        with _accel_active():
            _make_executor_for_graph(conn_stock, graph, app_label, applied_keys=set()).migrate(
                [(app_label, "0100_leaf")]
            )
            _make_executor_for_graph(conn_accel, graph, app_label, applied_keys=set()).migrate(
                [(app_label, "0100_leaf")]
            )

        gc.collect()
        with _accel_inactive():
            stock_dt, stock_out = run_rollback_and_forward(conn_stock)

        gc.collect()
        with _accel_active():
            clear_migrations_caches()
            accel_cold_dt, accel_cold_out = run_rollback_and_forward(conn_accel)
            accel_warm_dt, accel_warm_out = run_rollback_and_forward(conn_accel)

    assert stock_out["prev_model_count"] == 120
    assert stock_out["leaf_model_count"] == 121
    assert accel_cold_out == stock_out
    assert accel_warm_out == stock_out

    cold_speedup = stock_dt / accel_cold_dt
    warm_speedup = stock_dt / accel_warm_dt
    print(
        f"\n[120-model/100-migration benchmark] "
        f"stock={stock_dt * 1000:.1f}ms  "
        f"accel_cold={accel_cold_dt * 1000:.1f}ms ({cold_speedup:.1f}x)  "
        f"accel_warm={accel_warm_dt * 1000:.1f}ms ({warm_speedup:.1f}x)"
    )
    assert cold_speedup >= 4.0, f"Expected >= 4x cold speedup, got {cold_speedup:.2f}x"
    assert warm_speedup >= 8.0, f"Expected >= 8x warm speedup, got {warm_speedup:.2f}x"
