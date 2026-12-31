"""Tests and cold-forward benchmarks for ``stochelo.migrations_accel`` state flushing."""

from __future__ import annotations

from contextlib import contextmanager
import gc
import json
import time
from typing import Any

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-migrations-accel-state-flush-test",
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

from django.core.files.storage import FileSystemStorage
from django.core.validators import MinValueValidator
from django.db import connections, migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import ModelState, ProjectState, StateApps
from django.db.models.fields.files import FileField, ImageField
from django.db.models.fields.json import JSONField
from django.db.models.fields.related import (
    ForeignKey,
    ForeignObject,
    ManyToManyField,
    OneToOneField,
)
import pytest

from stochelo.migrations_accel import (
    clear_migrations_caches,
    install_migrations_accel,
    is_migrations_accel_installed,
    uninstall_migrations_accel,
)


@contextmanager
def _isolated_sqlite_connection(alias: str):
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
    *,
    unmigrated_apps: set[str] | None = None,
    applied_keys: set[tuple[str, str]] | None = None,
) -> MigrationExecutor:
    ex = MigrationExecutor(conn)
    ex.loader.graph = graph
    ex.loader.disk_migrations = dict(graph.nodes)
    ex.loader.unmigrated_apps = set(unmigrated_apps) if unmigrated_apps else set()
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


def _sample_choices_callable():
    return [("x", "X"), ("y", "Y")]


def _custom_storage_callable():
    return FileSystemStorage(location="/tmp")


# ---------------------------------------------------------------------------
# 1. Lifecycle restoration for ProjectState patches
# ---------------------------------------------------------------------------


def test_install_uninstall_restores_new_project_state_patches():
    with _accel_inactive():
        orig_clear = ProjectState.__dict__["clear_delayed_apps_cache"]
        orig_reload = ProjectState.__dict__["reload_model"]
        orig_reloads = ProjectState.__dict__["reload_models"]

        install_migrations_accel()
        assert ProjectState.__dict__["clear_delayed_apps_cache"] is not orig_clear
        assert ProjectState.__dict__["reload_model"] is not orig_reload
        assert ProjectState.__dict__["reload_models"] is not orig_reloads

        uninstall_migrations_accel()
        assert ProjectState.__dict__["clear_delayed_apps_cache"] is orig_clear
        assert ProjectState.__dict__["reload_model"] is orig_reload
        assert ProjectState.__dict__["reload_models"] is orig_reloads


# ---------------------------------------------------------------------------
# 2. Direct zero-deconstruct Field.clone() parity and speedup
# ---------------------------------------------------------------------------


def _build_all_builtin_field_samples() -> list[tuple[str, models.Field]]:
    custom_storage = FileSystemStorage(location="/tmp")
    return [
        ("auto_pk", models.AutoField(primary_key=True)),
        ("big_auto_pk", models.BigAutoField(primary_key=True, serialize=False)),
        ("small_auto_pk", models.SmallAutoField(primary_key=True)),
        ("int_plain", models.IntegerField(default=7, db_index=True)),
        ("bigint_null", models.BigIntegerField(null=True, blank=True, db_comment="big")),
        ("smallint_val", models.SmallIntegerField(validators=[MinValueValidator(0)])),
        ("pos_int", models.PositiveIntegerField(unique=True)),
        ("pos_small", models.PositiveSmallIntegerField(editable=False)),
        ("pos_big", models.PositiveBigIntegerField(db_column="custom_pb")),
        ("flt", models.FloatField(help_text="float help", verbose_name="Flt")),
        ("dec", models.DecimalField(max_digits=12, decimal_places=4, default="0.0000")),
        (
            "char_choices",
            models.CharField(
                max_length=64,
                choices=[("a", "Alpha"), ("b", "Beta")],
                error_messages={"invalid": "nope"},
            ),
        ),
        (
            "char_callable_choices",
            models.CharField(max_length=16, choices=_sample_choices_callable),
        ),
        ("char_collation", models.CharField(max_length=32, db_collation="NOCASE")),
        ("text_plain", models.TextField(blank=True, default="", db_collation="NOCASE")),
        ("slug_default", models.SlugField()),
        ("slug_custom", models.SlugField(max_length=80, db_index=False, allow_unicode=True)),
        ("email_plain", models.EmailField(max_length=254, db_collation="NOCASE")),
        ("url_default", models.URLField()),
        ("url_custom", models.URLField(max_length=500)),
        ("uuid_plain", models.UUIDField(unique=True)),
        ("bool_plain", models.BooleanField(default=False, serialize=False)),
        ("date_plain", models.DateField(null=True)),
        ("date_auto_now", models.DateField(auto_now=True)),
        ("dt_auto_add", models.DateTimeField(auto_now_add=True)),
        ("time_plain", models.TimeField(null=True)),
        ("time_auto_now", models.TimeField(auto_now=True)),
        ("duration_plain", models.DurationField(null=True)),
        ("binary_default", models.BinaryField()),
        ("binary_editable", models.BinaryField(editable=True)),
        ("ip_default", models.GenericIPAddressField()),
        (
            "ip_ipv4",
            models.GenericIPAddressField(protocol="IPv4", null=True),
        ),
        (
            "ip_unpack",
            models.GenericIPAddressField(protocol="both", unpack_ipv4=True, null=True),
        ),
        ("json_plain", JSONField(default=dict)),
        (
            "json_codec",
            JSONField(encoder=json.JSONEncoder, decoder=json.JSONDecoder, null=True),
        ),
        ("file_default", FileField(upload_to="uploads/")),
        ("file_custom", FileField(upload_to="docs/", max_length=255, storage=custom_storage)),
        ("file_callable_storage", FileField(upload_to="c/", storage=_custom_storage_callable)),
        ("image_custom", ImageField(upload_to="imgs/", width_field="w", height_field="h")),
        (
            "fk_basic",
            ForeignKey(
                "w20f.Target",
                on_delete=models.CASCADE,
                related_name="items",
                related_query_name="item",
                limit_choices_to={"active": True},
            ),
        ),
        (
            "fk_opts",
            ForeignKey(
                "w20f.Target",
                on_delete=models.SET_NULL,
                null=True,
                to_field="code",
                db_index=False,
                db_constraint=False,
                swappable=False,
            ),
        ),
        ("fk_auth_user", ForeignKey("auth.User", on_delete=models.CASCADE)),
        (
            "o2o_basic",
            OneToOneField(
                "w20f.Target",
                on_delete=models.CASCADE,
                parent_link=True,
            ),
        ),
        (
            "fo_basic",
            ForeignObject(
                "w20f.Target",
                on_delete=models.CASCADE,
                from_fields=["code_ref"],
                to_fields=["code"],
            ),
        ),
        ("m2m_basic", ManyToManyField("w20f.Target", blank=True)),
        (
            "m2m_through",
            ManyToManyField(
                "w20f.Target",
                through="w20f.Link",
                through_fields=("src", "dst"),
            ),
        ),
        (
            "m2m_no_constraint",
            ManyToManyField("w20f.Target", db_constraint=False),
        ),
        ("m2m_db_table", ManyToManyField("w20f.Target", db_table="custom_m2m_tbl")),
    ]


def test_direct_field_clone_parity_all_builtin_fields():
    samples = _build_all_builtin_field_samples()

    # 1. Unbound parity across all 31 built-in field classes.
    stock_unbound: dict[str, Any] = {}
    with _accel_inactive():
        for label, field in samples:
            cloned = field.clone()
            stock_unbound[label] = cloned.deconstruct()[1:]

    with _accel_active():
        for label, field in samples:
            cloned = field.clone()
            assert cloned.deconstruct()[1:] == stock_unbound[label], f"Unbound mismatch: {label}"

    # 2. Bound parity on rendered StateApps models (exercises ModelState.from_model path).
    ps = ProjectState(real_apps={"auth", "contenttypes"})
    ps.add_model(
        ModelState(
            "w20f",
            "Target",
            [
                ("id", models.BigAutoField(primary_key=True)),
                ("code", models.CharField(max_length=32, unique=True)),
            ],
        )
    )
    ps.add_model(
        ModelState(
            "w20f",
            "BoundHost",
            [
                ("id", models.BigAutoField(primary_key=True)),
                ("title", models.CharField(max_length=120, db_collation="NOCASE")),
                ("score", models.DecimalField(max_digits=8, decimal_places=2, default="1.00")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("payload", JSONField(default=dict)),
                ("slug", models.SlugField(db_index=False, allow_unicode=True)),
                ("target", ForeignKey("w20f.Target", on_delete=models.CASCADE)),
                ("target_code", ForeignKey("w20f.Target", on_delete=models.CASCADE, to_field="code")),
                ("user", ForeignKey("auth.User", on_delete=models.CASCADE)),
                ("tags", ManyToManyField("w20f.Target", related_name="tagged_hosts")),
            ],
        )
    )
    sa = ps.apps
    host_cls = sa.get_model("w20f", "BoundHost")
    bound_fields = list(host_cls._meta.local_fields) + list(host_cls._meta.local_many_to_many)

    stock_bound: dict[str, Any] = {}
    with _accel_inactive():
        for bf in bound_fields:
            stock_bound[bf.name] = bf.clone().deconstruct()[1:]

    with _accel_active():
        for bf in bound_fields:
            accel_dec = bf.clone().deconstruct()[1:]
            assert accel_dec == stock_bound[bf.name], f"Bound mismatch: {bf.name}"


def test_direct_field_clone_faster_than_stock_on_one_shot_and_repeated():
    fields = [
        models.BigAutoField(primary_key=True),
        models.CharField(max_length=200),
        models.TextField(blank=True, default=""),
        models.IntegerField(default=0),
        models.BooleanField(default=False),
        models.DateTimeField(auto_now_add=True),
        models.DecimalField(max_digits=12, decimal_places=2, null=True),
        JSONField(default=dict),
        ForeignKey("auth.User", on_delete=models.CASCADE),
        models.CharField(max_length=32, choices=[("a", "A"), ("b", "B")]),
    ]

    rounds = 400
    gc.collect()
    with _accel_inactive():
        t0 = time.perf_counter()
        for _ in range(rounds):
            for f in fields:
                f.clone()
        stock_dt = time.perf_counter() - t0

    gc.collect()
    with _accel_active():
        t0 = time.perf_counter()
        for _ in range(rounds):
            for f in fields:
                f.clone()
        accel_dt = time.perf_counter() - t0

    speedup = stock_dt / accel_dt
    print(
        f"\n[Field.clone microbench] "
        f"stock={stock_dt * 1000:.2f}ms  accel={accel_dt * 1000:.2f}ms ({speedup:.2f}x)"
    )
    assert accel_dt < stock_dt, f"Expected direct Field.clone to beat stock ({speedup:.2f}x)"


# ---------------------------------------------------------------------------
# 3. Incremental flush avoids StateApps.__init__ rebuilds on RunPython & post_migrate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("by_keyword", [False, True])
def test_reload_models_consumes_iterators_once(by_keyword):
    def reload_fields(context):
        with context():
            key = ("reloads", "item")
            state = ProjectState()
            fields = [("id", models.AutoField(primary_key=True))]
            state.add_model(ModelState("reloads", "Item", fields))
            old_model = state.apps.get_model(*key)
            state.models[key].fields["value"] = models.IntegerField()

            def keys():
                yield key
                assert state.is_delayed

            if by_keyword:
                state.reload_models(models=keys())
            else:
                state.reload_models(keys())
            item = state.apps.get_model(*key)
            return item is old_model, [f.name for f in item._meta.local_fields], state.is_delayed

    expected = reload_fields(_accel_inactive)
    assert expected == (False, ["id", "value"], True)
    assert reload_fields(_accel_active) == expected


@pytest.mark.parametrize("mixed", [False, True])
def test_delayed_field_reload_keeps_schema_and_flushes_before_data(monkeypatch, mixed):
    from stochelo import migrations_accel

    flushes = []
    flush = migrations_accel._flush_surgical_state

    def record_flush(state, *, render_now=True):
        if state.is_delayed:
            flushes.append(tuple(state.models["delay", "item"].fields))
        return flush(state, render_now=render_now)

    monkeypatch.setattr(migrations_accel, "_flush_surgical_state", record_flush)

    def apply_fields(context):
        with context(), _isolated_sqlite_connection("delay_fields") as conn:
            initial = Migration("initial", "delay")
            initial.operations = [
                migrations.CreateModel("Tag", [("id", models.AutoField(primary_key=True))]),
                migrations.CreateModel(
                    "Item",
                    [
                        ("id", models.AutoField(primary_key=True)),
                        ("tags", models.ManyToManyField("delay.Tag", related_name="items")),
                    ],
                ),
            ]
            rows = []

            def save_item(apps, schema_editor):
                Item = apps.get_model("delay", "Item")
                Tag = apps.get_model("delay", "Tag")
                assert Item.tags.through._meta.get_field("item").remote_field.model is Item
                assert Item.tags.through._meta.get_field("tag").remote_field.model is Tag
                alias = schema_editor.connection.alias
                item = Item.objects.using(alias).create(value=17, title="saved")
                tag = Tag.objects.using(alias).create()
                Item.tags.through.objects.using(alias).create(item=item, tag=tag)
                rows.extend(Tag.objects.using(alias).values_list("items__value", "items__title"))

            fields = Migration("fields", "delay")
            fields.operations = [
                migrations.AddField("Item", "value", models.IntegerField(null=True)),
                migrations.AddField("Item", "title", models.CharField(max_length=20, null=True)),
                migrations.AlterField("Item", "value", models.BigIntegerField(null=True)),
                migrations.RunPython(save_item, migrations.RunPython.noop),
            ]
            if mixed:
                rank = migrations.AddField("Tag", "rank", models.IntegerField(null=True))
                fields.operations.insert(1, rank)
            with conn.schema_editor() as editor:
                before = initial.apply(ProjectState(), editor)
            with conn.schema_editor() as editor:
                after = fields.apply(before.clone(), editor)
            result = _state_signature(after), _sqlite_schema_snapshot(conn, "delay_"), rows
            if context is _accel_active:
                expected_flushes = [("id", "tags", "value")] if mixed else []
                assert flushes == [*expected_flushes, ("id", "tags", "value", "title")]
            with conn.schema_editor() as editor:
                fields.unapply(before, editor)
            return result, _sqlite_schema_snapshot(conn, "delay_")

    expected = apply_fields(_accel_inactive)
    assert expected[0][2] == [(17, "saved")]
    assert apply_fields(_accel_active) == expected


@pytest.mark.parametrize("clone", [False, True])
def test_add_field_after_cache_clear_preserves_sqlite_column_order(clone):
    def add_field(context):
        with context(), _isolated_sqlite_connection("cleared_state") as conn:
            initial = Migration("initial", "cached")
            initial.operations = [
                migrations.CreateModel("Item", [("id", models.AutoField(primary_key=True))]),
                migrations.AddField("Item", "score", models.IntegerField(null=True)),
            ]
            with conn.schema_editor() as editor:
                state = initial.apply(ProjectState(), editor)
            with conn.cursor() as cursor:
                cursor.execute("INSERT INTO cached_item (score) VALUES (17)")
            state.clear_delayed_apps_cache()
            if clone:
                state = state.clone()

            addition = Migration("level", "cached")
            addition.operations = [
                migrations.AddField("Item", "level", models.IntegerField(default=8))
            ]
            with conn.schema_editor() as editor:
                state = addition.apply(state, editor)
            item = state.apps.get_model("cached", "Item").objects.using(conn.alias).get()
            assert (item.score, item.level) == (17, 8)
            with conn.cursor() as cursor:
                cursor.execute("SELECT * FROM cached_item")
                return [col[0] for col in cursor.description], cursor.fetchone()

    expected = add_field(_accel_inactive)
    assert add_field(_accel_active) == expected


def test_incremental_flush_eliminates_state_apps_rebuilds_on_runpython_and_clear_delayed():
    app_label = "w20inc"

    def data_step_1(apps, schema_editor):
        Hub = apps.get_model(app_label, "Hub")
        Leaf = apps.get_model(app_label, "Leaf")
        h = Hub.objects.using(schema_editor.connection.alias).create(name="H1")
        Leaf.objects.using(schema_editor.connection.alias).create(hub=h, title="L1")
        assert h.leaves.using(schema_editor.connection.alias).count() == 1

    def data_step_2(apps, schema_editor):
        Hub = apps.get_model(app_label, "Hub")
        h = Hub.objects.using(schema_editor.connection.alias).get(name="H1")
        assert h.leaves.using(schema_editor.connection.alias).count() == 1

    def data_step_3(apps, schema_editor):
        Hub = apps.get_model(app_label, "Hub")
        Leaf = apps.get_model(app_label, "Leaf")
        h = Hub.objects.using(schema_editor.connection.alias).get(name="H1")
        assert Leaf.objects.using(schema_editor.connection.alias).filter(hub=h).count() == 1

    def clear_relations_runpython(apps, schema_editor):
        alias = schema_editor.connection.alias
        apps.get_model(app_label, "SpecialItem").objects.using(alias).all().delete()
        apps.get_model(app_label, "Item").objects.using(alias).all().delete()
        apps.get_model(app_label, "Badge").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgB").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgA").objects.using(alias).all().delete()

    graph = MigrationGraph()
    specs = [
        (
            "0001_initial",
            [
                migrations.CreateModel(
                    "Hub",
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("name", models.CharField(max_length=100)),
                    ],
                ),
                migrations.CreateModel(
                    "Leaf",
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("title", models.CharField(max_length=100)),
                    ],
                ),
            ],
            [],
        ),
        (
            "0002_add_fk_and_data",
            [
                migrations.AddField(
                    "Leaf",
                    "hub",
                    models.ForeignKey(
                        f"{app_label}.Hub",
                        on_delete=models.CASCADE,
                        related_name="leaves",
                    ),
                ),
                migrations.AddIndex(
                    "Leaf",
                    models.Index(fields=["title"], name=f"{app_label}_leaf_title_idx"),
                ),
                migrations.AlterModelOptions("Leaf", {"ordering": ["title"]}),
                migrations.RunPython(data_step_1, migrations.RunPython.noop),
                migrations.RunPython(data_step_2, migrations.RunPython.noop),
                migrations.SeparateDatabaseAndState(
                    database_operations=[
                        migrations.RunPython(data_step_3, migrations.RunPython.noop),
                    ],
                    state_operations=[],
                ),
            ],
            [(app_label, "0001_initial")],
        ),
        (
            "0003_tail_surgical",
            [
                migrations.AddField("Leaf", "note", models.TextField(default="")),
                migrations.AlterModelOptions("Hub", {"verbose_name": "Main Hub"}),
            ],
            [(app_label, "0002_add_fk_and_data")],
        ),
    ]
    for name, ops, deps in specs:
        cls = type(f"Mig_{app_label}_{name}", (Migration,), {"operations": ops, "dependencies": deps})
        mig = cls(name, app_label)
        graph.add_node((app_label, name), mig)
        for dep in deps:
            graph.add_dependency(mig, (app_label, name), dep, skip_validation=True)
    graph.validate_consistency()

    with _accel_active(), _isolated_sqlite_connection("w20_inc_conn") as conn:
        sa_init_count = {"n": 0}
        orig_init = StateApps.__init__

        def counted_init(self, real_apps, models_dict, ignore_swappable=False):
            sa_init_count["n"] += 1
            return orig_init(self, real_apps, models_dict, ignore_swappable)

        StateApps.__init__ = counted_init
        try:
            ex = _make_executor_for_graph(
                conn,
                graph,
                app_label,
                unmigrated_apps={"contenttypes", "auth"},
                applied_keys=set(),
            )
            pre_state = ex._create_project_state(with_applied_migrations=True)
            _ = pre_state.apps  # Initial render (1st and only StateApps.__init__).
            assert sa_init_count["n"] == 1

            post_state = ex.migrate(
                [(app_label, "0003_tail_surgical")],
                state=pre_state.clone(),
            )
            # Mimic migrate.Command.handle() post-migrate cache clear.
            post_state.clear_delayed_apps_cache()
            post_apps = post_state.apps

            # Zero extra StateApps.__init__ calls across all 3 RunPython ops + clear_delayed!
            assert sa_init_count["n"] == 1
            Hub = post_apps.get_model(app_label, "Hub")
            Leaf = post_apps.get_model(app_label, "Leaf")
            assert Hub._meta.verbose_name == "Main Hub"
            assert Leaf._meta.ordering == ["title"]
            assert hasattr(Hub, "leaves")
            assert "note" in {f.name for f in Leaf._meta.fields}

            # Untracked manual is_delayed=True still falls back safely to full rebuild.
            post_state.is_delayed = True
            post_state.__dict__["_stochelo_dirty_models"] = set()
            post_state.clear_delayed_apps_cache()
            _ = post_state.apps
            assert sa_init_count["n"] == 2
        finally:
            StateApps.__init__ = orig_init


def test_lazy_flush_on_apps_access_after_executor_migrate():
    app_label = "w20lazy"
    def clear_relations_runpython(apps, schema_editor):
        alias = schema_editor.connection.alias
        apps.get_model(app_label, "SpecialItem").objects.using(alias).all().delete()
        apps.get_model(app_label, "Item").objects.using(alias).all().delete()
        apps.get_model(app_label, "Badge").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgB").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgA").objects.using(alias).all().delete()

    graph = MigrationGraph()
    m1 = type(
        "M1",
        (Migration,),
        {
            "operations": [
                migrations.CreateModel(
                    "Parent",
                    [("id", models.BigAutoField(primary_key=True, serialize=False))],
                ),
                migrations.CreateModel(
                    "Child",
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        (
                            "parent",
                            models.ForeignKey(
                                f"{app_label}.Parent",
                                on_delete=models.CASCADE,
                                related_name="children",
                            ),
                        ),
                    ],
                ),
                migrations.AlterModelOptions("Parent", {"verbose_name": "Root Parent"}),
            ]
        },
    )("0001_initial", app_label)
    graph.add_node((app_label, "0001_initial"), m1)

    with _accel_active(), _isolated_sqlite_connection("w20_lazy_conn") as conn:
        ex = _make_executor_for_graph(conn, graph, app_label, applied_keys=set())
        post_state = ex.migrate([(app_label, "0001_initial")])
        # Accessing post_state.apps directly (without calling clear_delayed_apps_cache)
        # must reconcile deferred options and reverse relations automatically.
        Parent = post_state.apps.get_model(app_label, "Parent")
        assert Parent._meta.verbose_name == "Root Parent"
        assert hasattr(Parent, "children")


# ---------------------------------------------------------------------------
# 4. Surgical relational AddField / AlterField / RemoveField + MTI / proxy / M2M
# ---------------------------------------------------------------------------


def test_surgical_relational_fields_and_inheritance_m2m_parity():
    app_label = "w20rel"

    def check_relations_runpython(apps, schema_editor):
        OrgA = apps.get_model(app_label, "OrgA")
        OrgB = apps.get_model(app_label, "OrgB")
        Item = apps.get_model(app_label, "Item")
        SpecialItem = apps.get_model(app_label, "SpecialItem")
        ProxyOrgB = apps.get_model(app_label, "ProxyOrgB")
        Badge = apps.get_model(app_label, "Badge")

        oa = OrgA.objects.using(schema_editor.connection.alias).create(name="A")
        ob = OrgB.objects.using(schema_editor.connection.alias).create(name="B")
        assert ProxyOrgB.objects.using(schema_editor.connection.alias).count() == 1
        badge = Badge.objects.using(schema_editor.connection.alias).create(code="gold")
        item = Item.objects.using(schema_editor.connection.alias).create(
            org_b=ob, title="hello"
        )
        item.badges.add(badge)
        assert ob.items_b.using(schema_editor.connection.alias).count() == 1
        assert not hasattr(oa, "items_a")
        sp = SpecialItem.objects.using(schema_editor.connection.alias).create(
            org_b=ob, title="special", rank=5
        )
        assert sp.rank == 5
        assert badge.item_set.using(schema_editor.connection.alias).count() == 1

    def clear_relations_runpython(apps, schema_editor):
        alias = schema_editor.connection.alias
        apps.get_model(app_label, "SpecialItem").objects.using(alias).all().delete()
        apps.get_model(app_label, "Item").objects.using(alias).all().delete()
        apps.get_model(app_label, "Badge").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgB").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgA").objects.using(alias).all().delete()

    graph = MigrationGraph()
    m1_ops: list[Operation] = [
        migrations.CreateModel(
            "OrgA",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=64)),
            ],
        ),
        migrations.CreateModel(
            "OrgB",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=64)),
            ],
        ),
        migrations.CreateModel(
            "ProxyOrgB",
            fields=[],
            options={"proxy": True},
            bases=(f"{app_label}.orgb",),
        ),
        migrations.CreateModel(
            "Badge",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("code", models.CharField(max_length=32)),
            ],
        ),
        migrations.CreateModel(
            "Item",
            [
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("title", models.CharField(max_length=120)),
                ("badges", models.ManyToManyField(f"{app_label}.Badge", blank=True)),
            ],
        ),
        migrations.CreateModel(
            "SpecialItem",
            [
                (
                    "item_ptr",
                    models.OneToOneField(
                        auto_created=True,
                        on_delete=models.CASCADE,
                        parent_link=True,
                        primary_key=True,
                        serialize=False,
                        to=f"{app_label}.Item",
                    ),
                ),
                ("rank", models.IntegerField(default=0)),
            ],
            bases=(f"{app_label}.item",),
        ),
    ]
    m2_ops: list[Operation] = [
        # Deferred options on OrgB before adding FK targeting OrgB.
        migrations.AlterModelOptions("OrgB", {"ordering": ["name"]}),
        # Surgical AddField(FK) + self-ref FK.
        migrations.AddField(
            "Item",
            "org_a",
            models.ForeignKey(
                f"{app_label}.OrgA",
                null=True,
                on_delete=models.CASCADE,
                related_name="items_a",
            ),
        ),
        migrations.AddField(
            "Item",
            "parent",
            models.ForeignKey(
                "self",
                null=True,
                on_delete=models.SET_NULL,
            ),
        ),
        migrations.AddField(
            "Item",
            "org_b",
            models.ForeignKey(
                f"{app_label}.OrgB",
                null=True,
                on_delete=models.CASCADE,
                related_name="items_b",
            ),
        ),
        # Surgical AlterField(FK) modifying on_delete/nullability.
        migrations.AlterField(
            "Item",
            "org_b",
            models.ForeignKey(
                f"{app_label}.OrgB",
                on_delete=models.PROTECT,
                related_name="items_b",
            ),
        ),
        # Surgical RemoveField(FK) must clean reverse descriptor on OrgA on next flush!
        migrations.RemoveField("Item", "org_a"),
        migrations.RunPython(check_relations_runpython, clear_relations_runpython),
    ]
    specs = [
        ("0001_initial", m1_ops, []),
        ("0002_rels", m2_ops, [(app_label, "0001_initial")]),
    ]
    for name, ops, deps in specs:
        cls = type(f"Mig_{app_label}_{name}", (Migration,), {"operations": ops, "dependencies": deps})
        mig = cls(name, app_label)
        graph.add_node((app_label, name), mig)
        for dep in deps:
            graph.add_dependency(mig, (app_label, name), dep, skip_validation=True)
    graph.validate_consistency()

    def run_cycle(alias: str) -> dict[str, Any]:
        with _isolated_sqlite_connection(alias) as conn:
            ex = _make_executor_for_graph(conn, graph, app_label, applied_keys=set())
            st_fwd = ex.migrate([(app_label, "0002_rels")])
            schema_fwd = _sqlite_schema_snapshot(conn, app_label)

            # Roll back 0002 -> 0001 and re-apply 0002.
            ex2 = _make_executor_for_graph(conn, graph, app_label)
            st_bwd = ex2.migrate([(app_label, "0001_initial")])
            schema_bwd = _sqlite_schema_snapshot(conn, app_label)

            ex3 = _make_executor_for_graph(conn, graph, app_label)
            st_re = ex3.migrate([(app_label, "0002_rels")])
            schema_re = _sqlite_schema_snapshot(conn, app_label)
            return {
                "st_fwd": _state_signature(st_fwd),
                "st_bwd": _state_signature(st_bwd),
                "st_re": _state_signature(st_re),
                "schema_fwd": schema_fwd,
                "schema_bwd": schema_bwd,
                "schema_re": schema_re,
            }

    with _accel_inactive():
        stock_res = run_cycle("w20_rel_stock")
    with _accel_active():
        accel_res = run_cycle("w20_rel_accel")

    for k in stock_res:
        assert accel_res[k] == stock_res[k], f"Mismatch in {k}"


# ---------------------------------------------------------------------------
# 5. Cold forward migrate benchmark (0 -> latest, 120 models, 100 migrations,
#    unmigrated apps + 10 RunPython ops + relational AddField/AlterField)
# ---------------------------------------------------------------------------


def _build_cold_forward_graph(app_label: str = "w20cold") -> MigrationGraph:
    def make_data_fn(target_model: str):
        def _run(apps, schema_editor):
            Hub = apps.get_model(app_label, "Hub")
            Leaf = apps.get_model(app_label, target_model)
            hub, _ = Hub.objects.using(schema_editor.connection.alias).get_or_create(
                slug="default", defaults={"name": "Default"}
            )
            Leaf.objects.using(schema_editor.connection.alias).create(
                hub=hub, title=f"seed-{target_model}"
            )

        return _run

    def clear_relations_runpython(apps, schema_editor):
        alias = schema_editor.connection.alias
        apps.get_model(app_label, "SpecialItem").objects.using(alias).all().delete()
        apps.get_model(app_label, "Item").objects.using(alias).all().delete()
        apps.get_model(app_label, "Badge").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgB").objects.using(alias).all().delete()
        apps.get_model(app_label, "OrgA").objects.using(alias).all().delete()

    graph = MigrationGraph()
    prev: str | None = None
    for i in range(1, 101):
        name = f"{i:04d}_step"
        ops: list[Operation] = []
        if i == 1:
            ops.append(
                migrations.CreateModel(
                    "Hub",
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("name", models.CharField(max_length=120)),
                        ("slug", models.SlugField(max_length=80, unique=True)),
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
                            (
                                "hub",
                                models.ForeignKey(
                                    f"{app_label}.Hub",
                                    on_delete=models.CASCADE,
                                ),
                            ),
                        ],
                    )
                )
        else:
            mname = f"Node{i:03d}"
            ops.append(
                migrations.CreateModel(
                    mname,
                    [
                        ("id", models.BigAutoField(primary_key=True, serialize=False)),
                        ("title", models.CharField(max_length=200)),
                        ("summary", models.TextField(blank=True, default="")),
                        ("priority", models.IntegerField(default=0)),
                        ("is_active", models.BooleanField(default=True)),
                        ("created_at", models.DateTimeField(auto_now_add=True)),
                    ],
                )
            )
            ops.append(
                migrations.AddField(
                    mname,
                    "hub",
                    models.ForeignKey(
                        f"{app_label}.Hub",
                        on_delete=models.CASCADE,
                    ),
                )
            )
            ops.append(
                migrations.AlterField(
                    mname, "title", models.CharField(max_length=400)
                )
            )
            ops.append(
                migrations.AddIndex(
                    mname,
                    models.Index(fields=["priority"], name=f"{app_label}_{i:03d}_p_idx"),
                )
            )
            ops.append(
                migrations.AlterModelOptions(mname, {"ordering": ["-priority"]})
            )
            if i % 10 == 0:
                ops.append(
                    migrations.RunPython(make_data_fn(mname), migrations.RunPython.noop)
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

    graph.validate_consistency()
    return graph


def test_cold_forward_migrate_120_models_with_runpython_speedup():
    app_label = "w20cold"
    graph = _build_cold_forward_graph(app_label)
    unmigrated = {"contenttypes", "auth"}

    def run_cold_forward(alias: str) -> tuple[float, dict[str, Any]]:
        with _isolated_sqlite_connection(alias) as conn:
            t0 = time.perf_counter()
            ex = _make_executor_for_graph(
                conn, graph, app_label, unmigrated_apps=unmigrated, applied_keys=set()
            )
            pre_state = ex._create_project_state(with_applied_migrations=True)
            _ = pre_state.apps
            post_state = ex.migrate([(app_label, "0100_step")], state=pre_state.clone())
            post_state.clear_delayed_apps_cache()
            _ = post_state.apps
            dt = time.perf_counter() - t0
            return dt, {
                "sig": _state_signature(post_state),
                "schema": _sqlite_schema_snapshot(conn, app_label),
                "model_count": len(post_state.models),
            }

    gc.collect()
    with _accel_inactive():
        stock_dt, stock_out = run_cold_forward("w20_cold_stock")

    gc.collect()
    with _accel_active():
        clear_migrations_caches()
        accel_dt, accel_out = run_cold_forward("w20_cold_accel")

    assert stock_out["model_count"] == 119
    assert accel_out == stock_out

    speedup = stock_dt / accel_dt
    print(
        f"\n[cold-forward 119-model/100-migration+10-RunPython benchmark] "
        f"stock={stock_dt * 1000:.1f}ms  accel={accel_dt * 1000:.1f}ms ({speedup:.2f}x)"
    )
    assert speedup >= 2.0, f"Expected >= 2.0x cold-forward speedup, got {speedup:.2f}x"
