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
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist
from django.db import IntegrityError, connection, models, transaction
from django.db.models import F, Q
from django.db.models.signals import post_delete, post_save, pre_save
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo


_counter = 0


def _next_label() -> str:
    global _counter
    _counter += 1
    return f"auto_{_counter}"


class ParentOwner(models.Model):
    name = models.CharField(max_length=100, unique=True)

    class Meta:
        app_label = "contenttypes"


class LeafWidget(models.Model):
    name = models.CharField(max_length=100, unique=True)
    tag = models.CharField(max_length=50, null=True)
    score = models.IntegerField(null=True, default=5)
    active = models.BooleanField(default=True)
    label = models.CharField(max_length=50, default=_next_label)
    owner = models.ForeignKey(ParentOwner, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class CustomSaveWidget(models.Model):
    name = models.CharField(max_length=100)

    def save(self, *args, **kwargs):
        self.name = self.name.upper()
        super().save(*args, **kwargs)

    class Meta:
        app_label = "contenttypes"


class OptInWidget(models.Model):
    name = models.CharField(max_length=100)
    score = models.IntegerField(null=True)
    objects = stochelo.StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


@pytest.fixture(scope="module", autouse=True)
def setup_write_tables():
    with connection.schema_editor() as editor:
        for model in (ParentOwner, LeafWidget, CustomSaveWidget, OptInWidget):
            editor.create_model(model)


@pytest.fixture(autouse=True)
def clean_tables():
    LeafWidget.objects.all().delete()
    ParentOwner.objects.all().delete()
    CustomSaveWidget.objects.all().delete()
    OptInWidget.objects.all().delete()


def test_manager_create_uses_write_routing_without_an_intermediate_queryset(monkeypatch):
    from django.db import router
    from stochelo import patch

    manager = ParentOwner.objects.db_manager(hints={"region": "eu"})
    explicit = ParentOwner.objects.db_manager("default")
    original = models.Manager.create
    calls = []
    tracked = []
    track = patch.track_queryset

    def route(model, **hints):
        calls.append((model, hints))
        return "default"

    def observe(qs):
        tracked.append(qs)
        return track(qs)

    with stochelo.patch_django(), monkeypatch.context() as scope:
        scope.setattr(router, "db_for_write", route)
        scope.setattr(patch, "track_queryset", observe)
        ada = manager.create(name="Ada")
        grace = explicit.create(name="Grace")
        assert calls == [(ParentOwner, {"region": "eu"})]
        assert not tracked
        assert "_for_write" not in vars(manager)
        assert ada._state.db == grace._state.db == "default"
        assert not ada._state.adding and not grace._state.adding
        with pytest.raises(TypeError):
            manager.create("invalid")
        with pytest.raises(TypeError, match="unexpected keyword"):
            manager.create(unknown="invalid")
        shared = explicit.all()
        scope.setattr(explicit, "get_queryset", lambda: shared)
        explicit.create(name="Mary")
        assert shared._for_write
    assert models.Manager.create is original
    assert list(ParentOwner.objects.order_by("pk").values_list("name", flat=True)) == [
        "Ada", "Grace", "Mary"
    ]


def test_native_create_defaults_fk_cache_and_explicit_pk():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        owner = ParentOwner.objects.create(name="Ada")
        assert owner.pk is not None
        assert owner._state.adding is False
        assert owner._state.db == "default"

        w1 = LeafWidget.objects.create(name="w1", owner=owner)
        assert w1.pk is not None
        assert w1.score == 5
        assert w1.active is True
        assert w1.label.startswith("auto_")
        assert w1.owner_id == owner.pk

        with CaptureQueriesContext(connection) as ctx:
            assert w1.owner is owner
        assert len(ctx) == 0

        w2 = LeafWidget.objects.create(id=999, name="w2", tag="x", score=None, active=False)
        assert w2.id == 999
        assert w2.score is None
        assert w2.active is False

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 3
        assert snap.fallback_executions == 0

        with pytest.raises(IntegrityError):
            LeafWidget.objects.create(name="w1")


def test_native_bulk_create_batches_mixed_pk_and_atomicity():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert LeafWidget.objects.bulk_create([]) == []

        with pytest.raises(ValueError, match="positive integer"):
            LeafWidget.objects.bulk_create([LeafWidget(name="x")], batch_size=0)

        objs = [LeafWidget(name=f"b{i}", tag="bulk", score=i) for i in range(10)]
        created = LeafWidget.objects.bulk_create(objs, batch_size=4)
        assert len(created) == 10
        assert all(o.pk is not None and o._state.adding is False for o in created)
        assert LeafWidget.objects.filter(tag="bulk").count() == 10

        mixed = [
            LeafWidget(id=5000, name="mix_pk", tag="mix", score=1),
            LeafWidget(name="mix_auto", tag="mix", score=2),
        ]
        res_mixed = LeafWidget.objects.bulk_create(mixed)
        assert res_mixed[0].id == 5000
        assert res_mixed[1].id is not None and res_mixed[1].id != 5000

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 3
        assert snap.fallback_executions == 0

        # Multi-batch failure must roll back earlier batch
        bad_batch = [
            LeafWidget(name="ok_batch_1", tag="rollback_test", score=1),
            LeafWidget(name="b0", tag="rollback_test", score=2),  # duplicate unique name
        ]
        with pytest.raises(IntegrityError):
            LeafWidget.objects.bulk_create(bad_batch, batch_size=1)
        assert LeafWidget.objects.filter(tag="rollback_test").count() == 0


@pytest.mark.parametrize("rhs", [9, F("score")])
def test_update_rejects_pk_alias(rhs):
    with stochelo.patch_django():
        row = LeafWidget.objects.create(name="original", score=7)
        matches = LeafWidget.objects.filter(pk=row.pk)
        with CaptureQueriesContext(connection) as queries:
            for rows in (matches, matches.none()):
                with pytest.raises(FieldDoesNotExist, match="has no field named 'pk'"):
                    rows.update(name="changed", pk=rhs)
            with pytest.raises(TypeError, match="slice"):
                matches[:1].update(pk=rhs)
        assert not queries
        assert matches.get().name == "original"
        assert matches.update(id=row.pk + 20) == 1
        assert LeafWidget.objects.get(name="original").pk == row.pk + 20


def test_native_update_with_null_exclude_guards_and_empty_short_circuit():
    with stochelo.patch_django():
        LeafWidget.objects.bulk_create(
            [
                LeafWidget(name="u1", tag="x", score=10, active=True),
                LeafWidget(name="u2", tag=None, score=20, active=True),
                LeafWidget(name="u3", tag="y", score=None, active=False),
            ]
        )
        stochelo.reset_telemetry()

        updated = LeafWidget.objects.exclude(tag="x").update(score=77, active=False)
        assert updated == 2
        rows = list(LeafWidget.objects.order_by("name").values_list("name", "score", "active"))
        assert rows == [("u1", 10, True), ("u2", 77, False), ("u3", 77, False)]

        with CaptureQueriesContext(connection) as ctx:
            assert LeafWidget.objects.filter(tag__in=[]).update(score=1) == 0
            assert LeafWidget.objects.all().update() == 0
        assert len(ctx) == 0

        snap = stochelo.get_telemetry()
        assert snap.native_empty_short_circuits == 2
        assert snap.fallback_executions == 0

        with pytest.raises(TypeError, match="Cannot update a query once a slice has been taken"):
            LeafWidget.objects.all()[:1].update(score=1)

        with pytest.raises(FieldDoesNotExist):
            LeafWidget.objects.all().update(nonexistent=1)

        # F() arithmetic expression runs natively
        stochelo.reset_telemetry()
        cnt = LeafWidget.objects.filter(name="u1").update(score=F("score") + 5)
        assert cnt == 1
        assert LeafWidget.objects.get(name="u1").score == 15
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0

        # Conditional Case/When expression runs natively
        from django.db.models import Case, Value, When
        from django.db.models.expressions import RawSQL

        stochelo.reset_telemetry()
        cnt2 = LeafWidget.objects.filter(name="u1").update(
            score=Case(When(score__gt=10, then=Value(99)), default=Value(0))
        )
        assert cnt2 == 1
        assert LeafWidget.objects.get(name="u1").score == 99
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0

        # Unsupported RawSQL expression cleanly falls back
        stochelo.reset_telemetry()
        cnt3 = LeafWidget.objects.filter(name="u1").update(score=RawSQL("score + %s", [1]))
        assert cnt3 == 1
        assert LeafWidget.objects.get(name="u1").score == 100
        assert stochelo.get_telemetry().fallback_executions == 1


def test_native_delete_fast_path_and_cascade_signal_fallbacks():
    with stochelo.patch_django():
        owner = ParentOwner.objects.create(name="Grace")
        LeafWidget.objects.bulk_create(
            [
                LeafWidget(name="d1", tag="keep", score=1, owner=owner),
                LeafWidget(name="d2", tag=None, score=2, owner=owner),
                LeafWidget(name="d3", tag="drop", score=3, owner=None),
            ]
        )
        stochelo.reset_telemetry()

        # LeafWidget has no reverse relations -> fast native DELETE
        count, per_model = LeafWidget.objects.exclude(tag="keep").delete()
        assert count == 2
        assert per_model == {"contenttypes.LeafWidget": 2}
        assert list(LeafWidget.objects.values_list("name", flat=True)) == ["d1"]

        with CaptureQueriesContext(connection) as ctx:
            assert LeafWidget.objects.filter(tag__in=[]).delete() == (0, {})
        assert len(ctx) == 0

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 3
        assert snap.fallback_executions == 0

        with pytest.raises(TypeError, match="Cannot use 'limit' or 'offset' with delete"):
            LeafWidget.objects.all()[:1].delete()
        with pytest.raises(TypeError, match="Cannot call delete\\(\\) after \\.values"):
            LeafWidget.objects.values("name").delete()

        # ParentOwner HAS reverse CASCADE FK from LeafWidget -> runs native cascade delete!
        stochelo.reset_telemetry()
        del_total, del_map = ParentOwner.objects.filter(pk=owner.pk).delete()
        assert del_total == 2
        assert del_map == {"contenttypes.LeafWidget": 1, "contenttypes.ParentOwner": 1}
        assert LeafWidget.objects.count() == 0
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0


def test_write_fallbacks_for_custom_save_and_signals():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        c = CustomSaveWidget.objects.create(name="hello")
        assert c.name == "HELLO"
        snap_custom = stochelo.get_telemetry()
        assert snap_custom.native_executions == 1
        assert snap_custom.fallback_executions == 0

        events: list[str] = []

        def on_pre_save(sender, instance, **kwargs):
            events.append(f"pre_save:{instance.name}")

        def on_post_save(sender, instance, created, **kwargs):
            events.append(f"post_save:{instance.name}:{created}")

        def on_post_delete(sender, instance, **kwargs):
            events.append(f"post_delete:{instance.name}")

        pre_save.connect(on_pre_save, sender=LeafWidget)
        post_save.connect(on_post_save, sender=LeafWidget)
        post_delete.connect(on_post_delete, sender=LeafWidget)
        try:
            stochelo.reset_telemetry()
            w = LeafWidget.objects.create(name="sig_obj")
            LeafWidget.objects.filter(pk=w.pk).delete()
            assert events == [
                "pre_save:sig_obj",
                "post_save:sig_obj:True",
                "post_delete:sig_obj",
            ]
            snap = stochelo.get_telemetry()
            assert snap.native_executions == 2
            assert snap.fallback_executions == 0
        finally:
            pre_save.disconnect(on_pre_save, sender=LeafWidget)
            post_save.disconnect(on_post_save, sender=LeafWidget)
            post_delete.disconnect(on_post_delete, sender=LeafWidget)


def test_per_model_stochelo_manager_writes():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()
    w = OptInWidget.objects.create(name="opt1", score=10)
    OptInWidget.objects.bulk_create([OptInWidget(name="opt2", score=None), OptInWidget(name="opt3", score=30)])
    assert OptInWidget.objects.exclude(score=10).update(score=99) == 2
    assert OptInWidget.objects.filter(pk=w.pk).delete() == (1, {"contenttypes.OptInWidget": 1})
    snap = stochelo.get_telemetry()
    assert snap.native_executions == 4
    assert snap.fallback_executions == 0
