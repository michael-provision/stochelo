import datetime
import json
from pathlib import Path
import sqlite3
import subprocess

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

from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import DatabaseError, IntegrityError, connection, models, transaction
from django.db.models import F
from django.db.models.signals import post_init, post_save, pre_save
from django.test.utils import CaptureQueriesContext
from hypothesis import given, settings as hyp_settings, strategies as st
import pytest

import stochelo

ORACLE_BIN = (
    Path(__file__).resolve().parent.parent
    / "formal"
    / ".lake"
    / "build"
    / "bin"
    / "stochelo_oracle"
)


class S8Owner(models.Model):
    name = models.CharField(max_length=80, unique=True)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S8Item(models.Model):
    code = models.CharField(max_length=64, unique=True)
    tag = models.CharField(max_length=64, null=True, default=None)
    score = models.IntegerField(null=True, default=0)
    ratio = models.FloatField(null=True, default=None)
    active = models.BooleanField(default=True)
    owner = models.ForeignKey(S8Owner, on_delete=models.CASCADE, null=True, default=None)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S8Pair(models.Model):
    k1 = models.CharField(max_length=32)
    k2 = models.IntegerField()
    label = models.CharField(max_length=64, db_column="custom_label", default="")
    val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        constraints = [
            models.UniqueConstraint(fields=["k1", "k2"], name="s8_pair_k1_k2_uniq"),
        ]
        ordering = ["id"]


class S8CheckedRow(models.Model):
    code = models.CharField(max_length=20, unique=True)
    count = models.PositiveIntegerField()

    class Meta:
        app_label = "contenttypes"


class S8ManualPk(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=64, default="init")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S8DefaultOnly(models.Model):
    label = models.CharField(max_length=64, default="default_val")

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S8AutoNow(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "contenttypes"


class S8WithProperty(models.Model):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64, default="")

    @property
    def upper_name(self):
        return self.name

    @upper_name.setter
    def upper_name(self, value):
        self.name = value.upper()

    class Meta:
        app_label = "contenttypes"


class S8CustomSave(models.Model):
    name = models.CharField(max_length=64)

    def save(self, *args, **kwargs):
        self.name = self.name.upper()
        super().save(*args, **kwargs)

    class Meta:
        app_label = "contenttypes"


class S8Dated(models.Model):
    code = models.CharField(max_length=64, unique=True)
    day = models.DateField(null=True)
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"


class S8OptIn(models.Model):
    code = models.CharField(max_length=64, unique=True)
    score = models.IntegerField(default=0)
    objects = stochelo.StocheloManager()

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


class S8FuzzRow(models.Model):
    code = models.CharField(max_length=32, unique=True)
    tag = models.CharField(max_length=32, null=True, default=None)
    score = models.IntegerField(null=True, default=0)

    class Meta:
        app_label = "contenttypes"
        ordering = ["id"]


ALL_MODELS = (
    S8Owner,
    S8Item,
    S8Pair,
    S8CheckedRow,
    S8ManualPk,
    S8DefaultOnly,
    S8AutoNow,
    S8WithProperty,
    S8CustomSave,
    S8Dated,
    S8OptIn,
    S8FuzzRow,
)


@pytest.fixture(scope="module", autouse=True)
def setup_s8_tables():
    with connection.schema_editor() as editor:
        for model in ALL_MODELS:
            editor.create_model(model)


@pytest.fixture(autouse=True)
def clean_s8_tables():
    for model in reversed(ALL_MODELS):
        model.objects.all().delete()


def _run_oracle(payload: dict) -> dict:
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_native_bulk_update_basic_batches_nulls_fk_and_errors():
    with stochelo.patch_django():
        o1 = S8Owner.objects.create(name="Owner1")
        o2 = S8Owner.objects.create(name="Owner2")
        items = S8Item.objects.bulk_create(
            [
                S8Item(code=f"i{i}", tag="init", score=i, ratio=float(i), active=True, owner=o1)
                for i in range(6)
            ]
        )

        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            assert S8Item.objects.bulk_update([], ["score"]) == 0
        assert len(ctx) == 0
        assert stochelo.get_telemetry().native_empty_short_circuits == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        for idx, it in enumerate(items):
            it.score = None if idx % 2 == 0 else idx * 10
            it.tag = f"t{idx}" if idx % 3 != 0 else None
            it.active = idx % 2 == 1
            it.owner = o2 if idx < 3 else None

        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            updated = S8Item.objects.bulk_update(
                items, ["score", "tag", "active", "owner"], batch_size=2
            )
        assert updated == 6
        update_sqls = [q["sql"] for q in ctx if q["sql"].startswith("UPDATE")]
        assert len(update_sqls) == 3
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        got = list(S8Item.objects.order_by("id").values_list("code", "score", "tag", "active", "owner_id"))
        assert got == [
            ("i0", None, None, False, o2.pk),
            ("i1", 10, "t1", True, o2.pk),
            ("i2", None, "t2", False, o2.pk),
            ("i3", 30, None, True, None),
            ("i4", None, "t4", False, None),
            ("i5", 50, "t5", True, None),
        ]

        # Custom db_column & falsey PK (pk=0)
        p = S8Pair.objects.create(k1="a", k2=1, label="old", val=1)
        p.label = "new_label"
        p.val = 99
        m0 = S8ManualPk.objects.create(id=0, name="zero", score=1)
        m0.name = "updated_zero"
        stochelo.reset_telemetry()
        assert S8Pair.objects.bulk_update([p], ["label", "val"]) == 1
        assert S8ManualPk.objects.bulk_update([m0], ["name"]) == 1
        assert stochelo.get_telemetry().native_executions == 2
        assert stochelo.get_telemetry().fallback_executions == 0
        assert S8Pair.objects.get(pk=p.pk).label == "new_label"
        assert S8ManualPk.objects.get(pk=0).name == "updated_zero"

        # Validation parity with Django
        with pytest.raises(ValueError, match="positive integer"):
            S8Item.objects.bulk_update(items, ["score"], batch_size=0)
        with pytest.raises(ValueError, match="Field names must be given"):
            S8Item.objects.bulk_update(items, [])
        with pytest.raises(ValueError, match="primary key set"):
            S8Item.objects.bulk_update([S8Item(code="unsaved")], ["score"])
        with pytest.raises(ValueError, match="primary key fields"):
            S8Item.objects.bulk_update(items, ["id"])
        with pytest.raises(FieldDoesNotExist):
            S8Item.objects.bulk_update(items, ["does_not_exist"])

        # Unsaved FK object raises exact ValueError
        items[0].owner = S8Owner(name="unsaved_owner")
        with pytest.raises(ValueError, match="unsaved related object 'owner'"):
            S8Item.objects.bulk_update([items[0]], ["owner"])

        # Multi-batch IntegrityError rollback atomicity
        items[0].owner = None
        items[0].code = "unique_ok"
        items[1].code = "unique_ok"
        with pytest.raises(IntegrityError):
            S8Item.objects.bulk_update([items[0], items[1]], ["code"], batch_size=1)
        assert S8Item.objects.filter(code="unique_ok").count() == 0

        # Expression falls back cleanly while DateField bulk_update executes natively (v0.1.1)
        stochelo.reset_telemetry()
        items[2].score = F("score")
        S8Item.objects.bulk_update([items[2]], ["score"])
        assert stochelo.get_telemetry().fallback_executions == 1
        d = S8Dated.objects.create(code="d1", day=datetime.date(2025, 1, 1), score=1)
        d.day = datetime.date(2026, 6, 15)
        S8Dated.objects.bulk_update([d], ["day"])
        assert S8Dated.objects.get(pk=d.pk).day == datetime.date(2026, 6, 15)
        assert stochelo.get_telemetry().fallback_executions == 1
        assert stochelo.get_telemetry().native_executions >= 3


@pytest.mark.parametrize("empty_filter", [False, True], ids=["none", "empty-in"])
def test_empty_bulk_update_validates_before_committing_other_writes(empty_filter):
    item = S8Item.objects.create(code="original", score=1)
    item.score = "invalid"
    with stochelo.patch_django():
        rows = S8Item.objects.filter(pk__in=[]) if empty_filter else S8Item.objects.none()
        with pytest.raises(ValueError, match="expected a number"), transaction.atomic():
            S8Item.objects.filter(pk=item.pk).update(code="changed")
            rows.bulk_update([item], ["score"])
        with pytest.raises(FieldError):
            item.score = F("missing")
            rows.bulk_update([item], ["score"])

    item.refresh_from_db()
    assert (item.code, item.score) == ("original", 1)


def test_bulk_update_resolves_only_filter_params(monkeypatch):
    from stochelo import upserts

    day = datetime.date(2026, 3, 5)
    tomorrow = day + datetime.timedelta(days=1)
    rows = S8Dated.objects.bulk_create([
        S8Dated(code=f"row{i}", day=day if i % 2 else None) for i in range(200)
    ])
    param_counts = []
    resolve = upserts.resolve_db_params

    def tracked(params, conn):
        param_counts.append(len(params))
        return resolve(params, conn)

    monkeypatch.setattr(upserts, "resolve_db_params", tracked)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        for row in rows:
            row.score = 1
        assert S8Dated.objects.bulk_update(rows, ["score"]) == 200
        assert not param_counts
        for row in rows:
            row.score = 2
            row.day = tomorrow
        updated = S8Dated.objects.filter(day=day).bulk_update(rows, ["day", "score"], batch_size=50)
        assert updated == 100
        assert param_counts == [1] * 4
        assert stochelo.get_telemetry().fallback_executions == 0

    assert list(S8Dated.objects.order_by("id").values_list("day", "score")) == [
        (tomorrow, 2) if i % 2 else (None, 1) for i in range(200)
    ]


def test_bulk_update_obeys_sqlite_variable_limit_without_filters():
    items = S8Item.objects.bulk_create([S8Item(code=f"item{i}") for i in range(3)])
    for i, item in enumerate(items):
        item.score = i + 1
        item.tag = f"tag{i}"

    limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
    previous = connection.connection.setlimit(limit, 12)
    try:
        with stochelo.patch_django(), CaptureQueriesContext(connection) as queries:
            assert S8Item.objects.bulk_update(items, ["score", "tag"]) == 3
        assert sum(q["sql"].startswith("UPDATE") for q in queries) == 2
        assert list(S8Item.objects.values_list("score", "tag")) == [
            (1, "tag0"), (2, "tag1"), (3, "tag2")
        ]

        items[0].code = "new"
        items[2].code = items[1].code
        with stochelo.patch_django(), pytest.raises(IntegrityError):
            S8Item.objects.bulk_update(items, ["code", "tag"], batch_size=3)
        assert list(S8Item.objects.values_list("code", flat=True)) == ["item0", "item1", "item2"]
    finally:
        connection.connection.setlimit(limit, previous)


@pytest.mark.parametrize("batch_size, expected_count, expected_score", [(None, 2, 10), (2, 3, 30)])
def test_bulk_update_limit_preserves_duplicate_keys_per_batch(batch_size, expected_count, expected_score):
    items = S8Item.objects.bulk_create([S8Item(code="a"), S8Item(code="b")])
    changes = [
        S8Item(pk=items[0].pk, score=10),
        S8Item(pk=items[1].pk, score=20),
        S8Item(pk=str(items[0].pk), score=30),
    ]
    limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
    previous = connection.connection.setlimit(limit, 12)
    try:
        with stochelo.patch_django():
            updated = S8Item.objects.bulk_update(changes, ["score", "tag"], batch_size=batch_size)
        assert updated == expected_count
        assert list(S8Item.objects.values_list("score", flat=True)) == [expected_score, 20]
    finally:
        connection.connection.setlimit(limit, previous)


def test_upsert_applies_returned_key_for_conflicts_on_another_field():
    existing = S8Item.objects.create(code="existing", score=1)
    offered = existing.pk + 100
    changed = S8Item(pk=offered, code="existing", score=2)
    with stochelo.patch_django():
        result = S8Item.objects.bulk_create(
            [changed], update_conflicts=True, unique_fields=["code"], update_fields=["score"]
        )
    assert result[0] is changed
    assert changed.pk == (existing.pk if django.VERSION >= (6, 1) else offered)
    assert not changed._state.adding
    assert list(S8Item.objects.values_list("pk", "score")) == [(existing.pk, 2)]


@pytest.mark.parametrize("batch_size", [None, 1])
def test_sqlite_ignore_conflicts_keeps_valid_rows(batch_size):
    rows = [
        S8CheckedRow(pk=1, code="invalid", count=-1),
        S8CheckedRow(pk=2, code="first", count=7),
        S8CheckedRow(code="first", count=8),
        S8CheckedRow(code="missing", count=None),
        S8CheckedRow(code="last", count=9),
    ]
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        result = S8CheckedRow.objects.bulk_create(
            rows, ignore_conflicts=True, batch_size=batch_size
        )
        assert stochelo.get_telemetry().native_executions == 1
    assert all(a is b for a, b in zip(rows, result, strict=True))
    assert [obj.pk for obj in rows] == [1, 2, None, None, None]
    assert [obj._state.adding for obj in rows] == [False, False, True, True, True]
    assert list(S8CheckedRow.objects.order_by("pk").values_list("code", "count")) == [
        ("first", 7), ("last", 9)
    ]


def test_sqlite_ignore_conflicts_still_raises_for_foreign_keys():
    with stochelo.patch_django(), pytest.raises(IntegrityError):
        S8Item.objects.bulk_create(
            [S8Item(code="ok"), S8Item(code="invalid", owner_id=-1)],
            ignore_conflicts=True,
        )
    assert not S8Item.objects.exists()


def test_native_bulk_create_ignore_and_update_conflicts():
    with stochelo.patch_django():
        S8Item.objects.bulk_create(
            [
                S8Item(code="a", tag="t1", score=10),
                S8Item(code="b", tag="t2", score=20),
            ]
        )

        # ignore_conflicts=True preserves existing, inserts fresh, keeps pk=None on objs_without_pk
        stochelo.reset_telemetry()
        c_exist = S8Item(code="a", tag="changed", score=999)
        c_new = S8Item(code="c", tag="t3", score=30)
        res = S8Item.objects.bulk_create([c_exist, c_new], ignore_conflicts=True)
        assert len(res) == 2
        assert c_exist.pk is None and c_new.pk is None
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(S8Item.objects.order_by("code").values_list("code", "tag", "score")) == [
            ("a", "t1", 10),
            ("b", "t2", 20),
            ("c", "t3", 30),
        ]

        # update_conflicts=True updates specified fields, preserves others, populates PKs
        stochelo.reset_telemetry()
        u_exist = S8Item(code="a", tag="SHOULD_NOT_CHANGE", score=111)
        u_new = S8Item(code="d", tag="t4", score=40)
        upserted = S8Item.objects.bulk_create(
            [u_exist, u_new],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["score"],
        )
        assert len(upserted) == 2
        assert upserted[0].pk == S8Item.objects.get(code="a").pk
        assert upserted[1].pk == S8Item.objects.get(code="d").pk
        assert upserted[0]._state.adding is False and upserted[1]._state.adding is False
        assert stochelo.get_telemetry().native_executions >= 1
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(S8Item.objects.order_by("code").values_list("code", "tag", "score")) == [
            ("a", "t1", 111),
            ("b", "t2", 20),
            ("c", "t3", 30),
            ("d", "t4", 40),
        ]

        # Composite unique_fields + custom db_column
        S8Pair.objects.bulk_create([S8Pair(k1="x", k2=1, label="old", val=1)])
        stochelo.reset_telemetry()
        pair_res = S8Pair.objects.bulk_create(
            [
                S8Pair(k1="x", k2=1, label="updated", val=999),
                S8Pair(k1="x", k2=2, label="fresh", val=2),
            ],
            update_conflicts=True,
            unique_fields=["k1", "k2"],
            update_fields=["label"],
        )
        assert all(p.pk is not None for p in pair_res)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(S8Pair.objects.order_by("k2").values_list("k1", "k2", "label", "val")) == [
            ("x", 1, "updated", 1),
            ("x", 2, "fresh", 2),
        ]

        # Validation parity
        with pytest.raises(ValueError, match="mutually exclusive"):
            S8Item.objects.bulk_create([S8Item(code="z")], ignore_conflicts=True, update_conflicts=True)
        with pytest.raises(ValueError, match="Fields that will be updated"):
            S8Item.objects.bulk_create([S8Item(code="z")], update_conflicts=True)
        with pytest.raises(ValueError, match="Unique fields"):
            S8Item.objects.bulk_create([S8Item(code="z")], update_conflicts=True, update_fields=["score"])
        with pytest.raises(ValueError, match="primary keys"):
            S8Item.objects.bulk_create(
                [S8Item(code="z")], update_conflicts=True, unique_fields=["code"], update_fields=["id"]
            )


def test_exact_upsert_plan_only_built_for_direct_driver(monkeypatch):
    from stochelo import upserts

    plans = []
    build = upserts._build_exact_lookup_plan

    def observe(*args, **kwargs):
        plan = build(*args, **kwargs)
        plans.append(plan)
        return plan

    monkeypatch.setattr(upserts, "_build_exact_lookup_plan", observe)
    with stochelo.patch_django():
        lookup = {"code": "exact", "tag": None}
        obj, created = S8Item.objects.get_or_create(**lookup)
        assert created
        updated, created = S8Item.objects.update_or_create(**lookup, defaults={"score": 3})
        assert not created and updated.pk == obj.pk and updated.score == 3
        assert not plans
        with stochelo.direct_driver():
            hit, created = S8Item.objects.only("score").get_or_create(**lookup)
            assert not created and hit.pk == obj.pk and hit.score == 3
            assert "code" in hit.get_deferred_fields()
            changed, created = S8Item.objects.update_or_create(**lookup, defaults={"score": 7})
            assert not created and changed.pk == obj.pk and changed.score == 7
            assert len(plans) == 2
        found, created = S8Item.objects.get_or_create(**lookup)
        assert not created and found.score == 7 and len(plans) == 2


def test_native_get_or_create_and_update_or_create():
    with stochelo.patch_django():
        calls = 0

        def next_score():
            nonlocal calls
            calls += 1
            return 100 + calls

        stochelo.reset_telemetry()
        obj1, created1 = S8Item.objects.get_or_create(
            code="goc1", tag=None, defaults={"score": next_score, "active": False}
        )
        assert created1 is True
        assert obj1.score == 101 and obj1.active is False and obj1.tag is None
        assert calls == 1

        # Idempotent second call does NOT invoke callable or insert
        obj2, created2 = S8Item.objects.get_or_create(
            code="goc1", tag=None, defaults={"score": next_score, "active": True}
        )
        assert created2 is False
        assert obj2.pk == obj1.pk and obj2.score == 101
        assert calls == 1

        # Empty kwargs get_or_create
        d1, d_created1 = S8DefaultOnly.objects.get_or_create()
        d2, d_created2 = S8DefaultOnly.objects.get_or_create()
        assert d_created1 is True and d_created2 is False and d1.pk == d2.pk

        # Invalid field raises FieldError
        with pytest.raises(FieldError):
            S8Item.objects.get_or_create(code="bad", defaults={"nope": 1})

        # Savepoint rollback keeps connection usable after IntegrityError
        S8ManualPk.objects.create(id=7, name="orig", score=1)
        with pytest.raises(IntegrityError):
            S8ManualPk.objects.get_or_create(id=7, name="different")
        assert S8ManualPk.objects.create(id=8, name="still_works", score=2).id == 8

        # update_or_create with distinct create_defaults vs defaults
        u1, u_created1 = S8Item.objects.update_or_create(
            code="uoc1",
            create_defaults={"score": 10, "tag": "created"},
            defaults={"score": 20, "tag": "updated"},
        )
        assert u_created1 is True and u1.score == 10 and u1.tag == "created"

        u2, u_created2 = S8Item.objects.update_or_create(
            code="uoc1",
            create_defaults={"score": 10, "tag": "created"},
            defaults={"score": lambda: 55, "tag": "updated"},
        )
        assert u_created2 is False and u2.pk == u1.pk and u2.score == 55 and u2.tag == "updated"

        # update_or_create with empty defaults issues no UPDATE
        with CaptureQueriesContext(connection) as ctx:
            u3, u_created3 = S8Item.objects.update_or_create(code="uoc1", defaults={})
        assert u_created3 is False and u3.pk == u1.pk
        assert not any(q["sql"].startswith("UPDATE") for q in ctx)

        snap = stochelo.get_telemetry()
        assert snap.native_executions >= 8
        assert snap.fallback_executions == 0

        # Property setter & auto_now fall back cleanly
        stochelo.reset_telemetry()
        p_obj, _ = S8WithProperty.objects.update_or_create(
            code="prop1", defaults={"upper_name": "hello"}
        )
        assert p_obj.name == "HELLO"
        a_obj, _ = S8AutoNow.objects.update_or_create(code="an1", defaults={"name": "v1"})
        assert a_obj.updated is not None
        assert stochelo.get_telemetry().fallback_executions >= 2


def test_save_prepares_subclasses_once_with_an_expression():
    calls = []

    class Tag(int):
        def __str__(self):
            calls.append("tag")
            return str(42 + calls.count("tag"))

    class Ratio(str):
        def __float__(self):
            calls.append("ratio")
            return 21.25 + calls.count("ratio")

    item = S8Item.objects.create(code="before")
    item.tag = Tag(5)
    item.ratio = Ratio("3.5")
    item.active = F("active")
    with stochelo.patch_django():
        item.save(update_fields=["tag", "ratio", "active"])

    assert calls == ["tag", "ratio"]
    item.refresh_from_db()
    assert (item.tag, item.ratio, item.active) == ("43", 22.25, True)


@pytest.mark.parametrize("savepoint", [True, False])
@pytest.mark.parametrize("force_update", [True, False])
@pytest.mark.parametrize("expression", [True, False])
def test_caught_not_updated_rolls_back_current_scope(savepoint, force_update, expression):
    callbacks = []
    missing = S8ManualPk(id=42, score=F("score") + 1 if expression else 1)
    options = {"force_update": True} if force_update else {"update_fields": ["score"]}
    with stochelo.patch_django():
        with transaction.atomic():
            S8ManualPk.objects.create(id=7)
            transaction.on_commit(lambda: callbacks.append("outer"))
            with transaction.atomic(savepoint=savepoint):
                S8ManualPk.objects.create(id=1)
                transaction.on_commit(lambda: callbacks.append("inner"))
                with pytest.raises(S8ManualPk.NotUpdated) as caught:
                    missing.save(**options)
                with pytest.raises(transaction.TransactionManagementError) as blocked:
                    S8ManualPk.objects.count()
                assert blocked.value.__cause__ is caught.value

    assert list(S8ManualPk.objects.values_list("id", flat=True)) == ([7] if savepoint else [])
    assert callbacks == (["outer"] if savepoint else [])


def test_native_model_save_and_refresh_from_db():
    with stochelo.patch_django():
        owner = S8Owner.objects.create(name="Ada")

        # Insert via save()
        stochelo.reset_telemetry()
        item = S8Item(code="sv1", tag="t1", score=10, active=True, owner=owner)
        with CaptureQueriesContext(connection) as ctx:
            item.save()
        assert len(ctx) == 1
        assert item.pk is not None and item._state.adding is False and item._state.db == "default"

        # Update via save()
        item.score = 25
        with CaptureQueriesContext(connection) as ctx:
            item.save()
        assert len(ctx) == 1
        assert S8Item.objects.get(pk=item.pk).score == 25

        # Partial update_fields
        item.score = 99
        item.tag = "ignored_local"
        with CaptureQueriesContext(connection) as ctx:
            item.save(update_fields=["score"])
        assert len(ctx) == 1
        assert "tag" not in ctx[0]["sql"]

        # Empty update_fields -> 0 queries
        with CaptureQueriesContext(connection) as ctx:
            item.save(update_fields=[])
        assert len(ctx) == 0

        # Explicit PK not in DB -> tries UPDATE then falls through to INSERT
        m = S8ManualPk(id=42, name="manual", score=7)
        m.save()
        assert S8ManualPk.objects.get(id=42).name == "manual"
        # Explicit PK already in DB -> UPDATE
        m2 = S8ManualPk(id=42, name="manual_upd", score=8)
        m2.save()
        assert S8ManualPk.objects.get(id=42).name == "manual_upd"

        # force_insert on existing PK -> IntegrityError
        with pytest.raises(IntegrityError):
            S8ManualPk(id=42, name="dup").save(force_insert=True)

        # force_update / update_fields on missing row -> Model.NotUpdated (DatabaseError)
        missing = S8ManualPk(id=9999, name="nope")
        with pytest.raises(S8ManualPk.NotUpdated):
            missing.save(force_update=True)
        with pytest.raises(DatabaseError):
            missing.save(update_fields=["name"])

        # Invalid option combos
        with pytest.raises(ValueError, match="Cannot force both insert and updating"):
            item.save(force_insert=True, force_update=True)
        with pytest.raises(ValueError, match="Cannot force an update in save"):
            S8Item(code="nopk").save(force_update=True)
        with pytest.raises(ValueError, match="do not exist in this model"):
            item.save(update_fields=["id"])

        # refresh_from_db: partial & full + FK cache invalidation
        S8Item.objects.filter(pk=item.pk).update(score=500, tag="from_db", active=False)
        item.score = -1
        item.tag = "stale"
        # Partial refresh updates ONLY score
        with CaptureQueriesContext(connection) as ctx:
            item.refresh_from_db(fields=["score"])
        assert len(ctx) == 1
        assert item.score == 500
        assert item.tag == "stale"

        # Full refresh reloads all fields and clears cached FK
        assert "owner" in item._state.fields_cache
        item.refresh_from_db()
        assert item.tag == "from_db" and item.active is False
        assert "owner" not in item._state.fields_cache

        # Deleted row raises DoesNotExist
        S8Item.objects.filter(pk=item.pk).delete()
        with pytest.raises(S8Item.DoesNotExist):
            item.refresh_from_db()

        # Invalid lookup separator in refresh_from_db
        with pytest.raises(ValueError, match='Found "__"'):
            m.refresh_from_db(fields=["name__exact"])

        assert stochelo.get_telemetry().fallback_executions == 0

        # Native handling for custom save override, pre_save/post_save signals, and post_init signal
        stochelo.reset_telemetry()
        c = S8CustomSave(name="lower")
        c.save()
        assert c.name == "LOWER"
        snap_custom = stochelo.get_telemetry()
        assert snap_custom.native_executions == 1
        assert snap_custom.fallback_executions == 0

        events: list[str] = []

        def on_pre_save(sender, instance, **kwargs):
            events.append("pre_save")

        def on_post_save(sender, instance, created, **kwargs):
            events.append(f"post_save:{created}")

        def on_post_init(sender, instance, **kwargs):
            events.append("post_init")

        pre_save.connect(on_pre_save, sender=S8ManualPk)
        post_save.connect(on_post_save, sender=S8ManualPk)
        try:
            stochelo.reset_telemetry()
            s_obj = S8ManualPk(id=100, name="sig")
            s_obj.save()
            assert events == ["pre_save", "post_save:True"]
            snap_sig = stochelo.get_telemetry()
            assert snap_sig.native_executions == 1
            assert snap_sig.fallback_executions == 0
        finally:
            pre_save.disconnect(on_pre_save, sender=S8ManualPk)
            post_save.disconnect(on_post_save, sender=S8ManualPk)

        post_init.connect(on_post_init, sender=S8ManualPk)
        try:
            stochelo.reset_telemetry()
            m.refresh_from_db()
            assert events == ["pre_save", "post_save:True", "post_init"]
            snap_init = stochelo.get_telemetry()
            assert snap_init.native_executions == 1
            assert snap_init.fallback_executions == 0
        finally:
            post_init.disconnect(on_post_init, sender=S8ManualPk)


def test_stochelo_manager_opt_in_upsert_writes():
    assert not stochelo.is_installed()
    stochelo.reset_telemetry()
    objs = S8OptIn.objects.bulk_create([S8OptIn(code="o1", score=1), S8OptIn(code="o2", score=2)])
    objs[0].score = 10
    objs[1].score = 20
    assert S8OptIn.objects.bulk_update(objs, ["score"]) == 2
    S8OptIn.objects.bulk_create([S8OptIn(code="o1", score=99), S8OptIn(code="o3", score=3)], ignore_conflicts=True)
    S8OptIn.objects.bulk_create(
        [S8OptIn(code="o1", score=77)],
        update_conflicts=True,
        unique_fields=["code"],
        update_fields=["score"],
    )
    o3, created = S8OptIn.objects.get_or_create(code="o3", defaults={"score": 300})
    assert created is False and o3.score == 3
    o4, created4 = S8OptIn.objects.update_or_create(code="o4", defaults={"score": 44})
    assert created4 is True and o4.score == 44
    o4_u, created4_u = S8OptIn.objects.update_or_create(code="o4", defaults={"score": 45})
    assert created4_u is False and o4_u.score == 45
    assert S8OptIn.objects.get(code="o1").score == 77
    snap = stochelo.get_telemetry()
    assert snap.native_executions >= 7
    assert snap.fallback_executions == 0


# === Lean 4 Oracle 3-Way Differential Hypothesis Fuzzing (>= 40 examples each) ===

_VAL_TAG = st.sampled_from([None, "alpha", "beta", "gamma"])
_VAL_SCORE = st.sampled_from([None, -5, 0, 10, 42])


@hyp_settings(max_examples=50, deadline=None)
@given(
    updates=st.lists(
        st.tuples(st.sampled_from([1, 2, 3, 4, 5]), _VAL_TAG, _VAL_SCORE),
        unique_by=lambda t: t[0],
        min_size=0,
        max_size=5,
    ),
    batch_size=st.sampled_from([None, 1, 2, 4]),
)
def test_lean_oracle_differential_bulk_update(updates, batch_size):
    base_rows = [
        {"id": i, "code": f"c{i}", "tag": "init" if i % 2 == 0 else None, "score": i * 10}
        for i in range(1, 6)
    ]
    payload = {
        "op": "upserts",
        "mode": "bulk_update",
        "pk_col": "id",
        "select_cols": ["id", "code", "tag", "score"],
        "rows": base_rows,
        "items": [
            {"pk": pk, "assignments": {"tag": tag, "score": score}}
            for pk, tag, score in updates
        ],
    }
    lean_out = _run_oracle(payload)
    assert lean_out["batched_seq_agree"] is True

    def run_django(native: bool):
        S8FuzzRow.objects.all().delete()
        S8FuzzRow.objects.bulk_create([S8FuzzRow(**r) for r in base_rows])
        objs = [S8FuzzRow(id=pk, code=f"c{pk}", tag=tag, score=score) for pk, tag, score in updates]
        if native:
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                affected = S8FuzzRow.objects.bulk_update(objs, ["tag", "score"], batch_size=batch_size)
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0
                assert snap.native_executions == 1
        else:
            affected = S8FuzzRow.objects.bulk_update(objs, ["tag", "score"], batch_size=batch_size)
        rows = [
            list(r)
            for r in S8FuzzRow.objects.order_by("id").values_list("id", "code", "tag", "score")
        ]
        return affected, rows

    stock_aff, stock_rows = run_django(False)
    native_aff, native_rows = run_django(True)
    assert lean_out["affected"] == stock_aff == native_aff
    assert lean_out["rows"] == stock_rows == native_rows


@hyp_settings(max_examples=50, deadline=None)
@given(
    mode=st.sampled_from(["ignore", "update"]),
    incoming=st.lists(
        st.tuples(st.sampled_from(["k1", "k2", "k3", "k4", "k5"]), _VAL_TAG, _VAL_SCORE),
        unique_by=lambda t: t[0],
        min_size=1,
        max_size=5,
    ),
    batch_size=st.sampled_from([None, 2]),
)
def test_lean_oracle_differential_bulk_create_conflicts(mode, incoming, batch_size):
    base_rows = [
        {"code": "k1", "tag": "t1", "score": 1},
        {"code": "k2", "tag": None, "score": 2},
        {"code": "k3", "tag": "t3", "score": None},
    ]
    inc_dicts = [{"code": c, "tag": t, "score": s} for c, t, s in incoming]
    payload = {
        "op": "upserts",
        "mode": "insert_ignore" if mode == "ignore" else "upsert",
        "conflict_cols": ["code"],
        "update_cols": ["score"],
        "select_cols": ["code", "tag", "score"],
        "rows": base_rows,
        "incoming": inc_dicts,
    }
    lean_out = _run_oracle(payload)
    lean_sorted = sorted(lean_out["rows"], key=lambda r: r[0])

    def run_django(native: bool):
        S8FuzzRow.objects.all().delete()
        S8FuzzRow.objects.bulk_create([S8FuzzRow(**r) for r in base_rows])
        objs = [S8FuzzRow(**r) for r in inc_dicts]
        kwargs = (
            {"ignore_conflicts": True, "batch_size": batch_size}
            if mode == "ignore"
            else {
                "update_conflicts": True,
                "unique_fields": ["code"],
                "update_fields": ["score"],
                "batch_size": batch_size,
            }
        )
        if native:
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                S8FuzzRow.objects.bulk_create(objs, **kwargs)
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0
                assert snap.native_executions == 1
        else:
            S8FuzzRow.objects.bulk_create(objs, **kwargs)
        return sorted(
            [list(r) for r in S8FuzzRow.objects.values_list("code", "tag", "score")],
            key=lambda r: r[0],
        )

    stock_rows = run_django(False)
    native_rows = run_django(True)
    assert lean_sorted == stock_rows == native_rows


@hyp_settings(max_examples=50, deadline=None)
@given(
    op_kind=st.sampled_from(["get_or_create", "update_or_create"]),
    code=st.sampled_from(["k1", "k2", "k_new"]),
    def_tag=_VAL_TAG,
    def_score=_VAL_SCORE,
    create_score=_VAL_SCORE,
)
def test_lean_oracle_differential_get_and_update_or_create(
    op_kind, code, def_tag, def_score, create_score
):
    base_rows = [
        {"code": "k1", "tag": "orig1", "score": 10},
        {"code": "k2", "tag": None, "score": 20},
    ]
    if op_kind == "get_or_create":
        payload = {
            "op": "upserts",
            "mode": "get_or_create",
            "select_cols": ["code", "tag", "score"],
            "rows": base_rows,
            "match": {"code": code},
            "new_row": {"code": code, "tag": def_tag, "score": def_score},
        }
    else:
        payload = {
            "op": "upserts",
            "mode": "update_or_create",
            "select_cols": ["code", "tag", "score"],
            "rows": base_rows,
            "match": {"code": code},
            "update_defaults": {"tag": def_tag, "score": def_score},
            "create_row": {"code": code, "tag": def_tag, "score": create_score},
        }
    lean_out = _run_oracle(payload)
    if op_kind == "get_or_create":
        assert lean_out["second_created"] is False
    lean_sorted = sorted(lean_out["rows"], key=lambda r: r[0])

    def run_django(native: bool):
        S8FuzzRow.objects.all().delete()
        S8FuzzRow.objects.bulk_create([S8FuzzRow(**r) for r in base_rows])

        def exec_call():
            if op_kind == "get_or_create":
                return S8FuzzRow.objects.get_or_create(
                    code=code, defaults={"tag": def_tag, "score": def_score}
                )
            return S8FuzzRow.objects.update_or_create(
                code=code,
                defaults={"tag": def_tag, "score": def_score},
                create_defaults={"tag": def_tag, "score": create_score},
            )

        if native:
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                obj, created = exec_call()
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0
                assert snap.native_executions == 1
        else:
            obj, created = exec_call()
        rows = sorted(
            [list(r) for r in S8FuzzRow.objects.values_list("code", "tag", "score")],
            key=lambda r: r[0],
        )
        return [obj.code, obj.tag, obj.score], created, rows

    stock_row, stock_created, stock_rows = run_django(False)
    native_row, native_created, native_rows = run_django(True)
    assert lean_out["row"] == stock_row == native_row
    assert lean_out["created"] == stock_created == native_created
    assert lean_sorted == stock_rows == native_rows


@hyp_settings(max_examples=50, deadline=None)
@given(
    force_insert=st.booleans(),
    force_update=st.booleans(),
    use_update_fields=st.booleans(),
    pk_set=st.booleans(),
    row_exists=st.booleans(),
)
def test_lean_oracle_differential_model_save_routing(
    force_insert, force_update, use_update_fields, pk_set, row_exists
):
    payload = {
        "op": "upserts",
        "mode": "model_save",
        "force_insert": force_insert,
        "force_update": force_update,
        "update_fields_non_empty": use_update_fields,
        "pk_set": pk_set,
        "state_adding": not row_exists,
        "pk_has_default": False,
        "row_exists_in_db": row_exists,
    }
    lean_outcome = _run_oracle(payload)["outcome"]

    def run_save(native: bool) -> str:
        S8ManualPk.objects.all().delete()
        if row_exists:
            S8ManualPk.objects.create(id=10, name="before", score=1)
        obj = S8ManualPk(id=10 if pk_set else None, name="after", score=2)
        obj._state.adding = not row_exists
        save_kwargs = {
            "force_insert": force_insert,
            "force_update": force_update,
            "update_fields": ["name"] if use_update_fields else None,
        }

        def _do():
            try:
                obj.save(**save_kwargs)
            except ValueError as exc:
                msg = str(exc)
                if "both insert and updating" in msg:
                    return "error_invalid_force"
                if "no primary key" in msg:
                    return "error_no_pk_for_update"
                raise
            except S8ManualPk.NotUpdated:
                return "error_not_updated"
            except IntegrityError:
                return "inserted"
            if row_exists and pk_set and not force_insert:
                return "updated"
            return "inserted"

        if native:
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                return _do()
        return _do()

    stock_outcome = run_save(False)
    native_outcome = run_save(True)
    assert lean_outcome == stock_outcome == native_outcome
