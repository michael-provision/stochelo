import json
from pathlib import Path
import subprocess

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": POSTGRES_TEST_DATABASE,
                "HOST": "localhost",
                "PORT": "5432",
            }
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.db import IntegrityError, connection, models, transaction
from django.test.utils import CaptureQueriesContext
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


class PgS8Owner(models.Model):
    name = models.CharField(max_length=80, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s8_owners"
        ordering = ["id"]


class PgS8Item(models.Model):
    code = models.CharField(max_length=64, unique=True)
    tag = models.CharField(max_length=64, null=True, default=None)
    score = models.IntegerField(null=True, default=0)
    ratio = models.FloatField(null=True, default=None)
    active = models.BooleanField(default=True)
    owner = models.ForeignKey(PgS8Owner, on_delete=models.CASCADE, null=True, default=None)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s8_items"
        ordering = ["id"]


class PgS8Pair(models.Model):
    k1 = models.CharField(max_length=32)
    k2 = models.IntegerField()
    label = models.CharField(max_length=64, db_column="custom_label", default="")
    val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s8_pairs"
        constraints = [
            models.UniqueConstraint(fields=["k1", "k2"], name="stochelo_s8_pair_uniq"),
        ]
        ordering = ["id"]


class PgS8ManualPk(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=64, default="init")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s8_manual_pk"
        ordering = ["id"]


PG_S8_MODELS = (PgS8Owner, PgS8Item, PgS8Pair, PgS8ManualPk)
PG_S8_TABLES = (
    "stochelo_s8_items",
    "stochelo_s8_owners",
    "stochelo_s8_pairs",
    "stochelo_s8_manual_pk",
)


@pytest.fixture(scope="module", autouse=True)
def setup_pg_s8_tables():
    with connection.cursor() as cur:
        for tbl in PG_S8_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    with connection.schema_editor() as editor:
        for model in PG_S8_MODELS:
            editor.create_model(model)
    try:
        yield
    finally:
        with connection.cursor() as cur:
            for tbl in PG_S8_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(autouse=True)
def clean_pg_s8_tables():
    for model in reversed(PG_S8_MODELS):
        model.objects.all().delete()


def test_pg_bulk_update_casts_all_nulls_and_batches():
    with stochelo.patch_django():
        o1 = PgS8Owner.objects.create(name="PG_O1")
        o2 = PgS8Owner.objects.create(name="PG_O2")
        items = PgS8Item.objects.bulk_create(
            [
                PgS8Item(code=f"p{i}", tag="t", score=i, ratio=float(i) + 0.5, active=True, owner=o1)
                for i in range(6)
            ]
        )

        # All-NULL integer/float/varchar batch tests PostgreSQL CAST(CASE ... END AS pg_type)
        for it in items:
            it.score = None
            it.ratio = None
            it.tag = None
            it.active = False
            it.owner = o2

        stochelo.reset_telemetry()
        with CaptureQueriesContext(connection) as ctx:
            cnt = PgS8Item.objects.bulk_update(
                items, ["score", "ratio", "tag", "active", "owner"], batch_size=3
            )
        assert cnt == 6
        assert any("CAST(CASE" in q["sql"] for q in ctx)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        got = list(
            PgS8Item.objects.order_by("id").values_list("score", "ratio", "tag", "active", "owner_id")
        )
        assert got == [(None, None, None, False, o2.pk)] * 6

        # Mixed non-null + null batch
        for idx, it in enumerate(items):
            it.score = idx * 10 if idx % 2 == 0 else None
            it.ratio = idx * 1.25 if idx % 2 == 1 else None
            it.tag = f"tag_{idx}" if idx < 3 else None
        stochelo.reset_telemetry()
        assert PgS8Item.objects.bulk_update(items, ["score", "ratio", "tag"]) == 6
        assert stochelo.get_telemetry().fallback_executions == 0
        assert PgS8Item.objects.get(code="p2").score == 20
        assert PgS8Item.objects.get(code="p3").ratio == 3.75


def test_pg_bulk_create_unnest_ignore_and_update_conflicts():
    with stochelo.patch_django():
        PgS8Item.objects.bulk_create(
            [
                PgS8Item(code="u1", tag="orig1", score=10, active=True),
                PgS8Item(code="u2", tag="orig2", score=20, active=False),
            ]
        )

        # UNNEST + ON CONFLICT DO NOTHING
        stochelo.reset_telemetry()
        ign_objs = [
            PgS8Item(code="u1", tag="bad", score=999, active=False),
            PgS8Item(code="u3", tag="fresh3", score=30, active=True),
            PgS8Item(code="u4", tag="fresh4", score=40, active=False),
        ]
        with CaptureQueriesContext(connection) as ctx:
            PgS8Item.objects.bulk_create(ign_objs, ignore_conflicts=True)
        assert len(ctx) == 1
        assert "UNNEST(" in ctx[0]["sql"] and "ON CONFLICT DO NOTHING" in ctx[0]["sql"]
        assert all(o.pk is None for o in ign_objs)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(PgS8Item.objects.order_by("code").values_list("code", "tag", "score")) == [
            ("u1", "orig1", 10),
            ("u2", "orig2", 20),
            ("u3", "fresh3", 30),
            ("u4", "fresh4", 40),
        ]

        # UNNEST + ON CONFLICT (...) DO UPDATE SET ... RETURNING
        stochelo.reset_telemetry()
        upd_objs = [
            PgS8Item(code="u1", tag="UNTOUCHED", score=111, active=False),
            PgS8Item(code="u2", tag="UNTOUCHED", score=222, active=True),
            PgS8Item(code="u5", tag="fresh5", score=50, active=True),
        ]
        with CaptureQueriesContext(connection) as ctx:
            res = PgS8Item.objects.bulk_create(
                upd_objs,
                update_conflicts=True,
                unique_fields=["code"],
                update_fields=["score", "active"],
            )
        assert len(ctx) == 1
        assert "UNNEST(" in ctx[0]["sql"] and "ON CONFLICT(" in ctx[0]["sql"] and "RETURNING" in ctx[0]["sql"]
        assert all(o.pk is not None and o._state.adding is False for o in res)
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(PgS8Item.objects.order_by("code").values_list("code", "tag", "score", "active")) == [
            ("u1", "orig1", 111, False),
            ("u2", "orig2", 222, True),
            ("u3", "fresh3", 30, True),
            ("u4", "fresh4", 40, False),
            ("u5", "fresh5", 50, True),
        ]

        # Composite unique_fields + custom db_column
        PgS8Pair.objects.bulk_create([PgS8Pair(k1="a", k2=1, label="old", val=1)])
        stochelo.reset_telemetry()
        PgS8Pair.objects.bulk_create(
            [
                PgS8Pair(k1="a", k2=1, label="new", val=999),
                PgS8Pair(k1="a", k2=2, label="two", val=2),
            ],
            update_conflicts=True,
            unique_fields=["k1", "k2"],
            update_fields=["label"],
        )
        assert stochelo.get_telemetry().fallback_executions == 0
        assert list(PgS8Pair.objects.order_by("k2").values_list("k1", "k2", "label", "val")) == [
            ("a", 1, "new", 1),
            ("a", 2, "two", 2),
        ]


def test_pg_get_or_create_update_or_create_and_savepoint_safety():
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        obj1, c1 = PgS8Item.objects.get_or_create(
            code="pg_goc", tag=None, defaults={"score": 15, "active": False}
        )
        obj2, c2 = PgS8Item.objects.get_or_create(
            code="pg_goc", tag=None, defaults={"score": 99, "active": True}
        )
        assert c1 is True and c2 is False and obj1.pk == obj2.pk and obj2.score == 15

        # Inside an outer transaction on Postgres, savepoint rollback MUST keep the connection usable!
        PgS8ManualPk.objects.create(id=1, name="orig", score=1)
        with transaction.atomic():
            with pytest.raises(IntegrityError):
                PgS8ManualPk.objects.get_or_create(id=1, name="conflict")
            # Transaction must NOT be aborted on PostgreSQL
            still_ok = PgS8ManualPk.objects.create(id=2, name="after_savepoint", score=2)
            assert still_ok.id == 2

        # update_or_create emits FOR UPDATE on PostgreSQL
        with CaptureQueriesContext(connection) as ctx:
            u1, uc1 = PgS8Item.objects.update_or_create(
                code="pg_uoc",
                create_defaults={"score": 1, "tag": "created"},
                defaults={"score": 2, "tag": "updated"},
            )
            u2, uc2 = PgS8Item.objects.update_or_create(
                code="pg_uoc",
                create_defaults={"score": 1, "tag": "created"},
                defaults={"score": 2, "tag": "updated"},
            )
        assert uc1 is True and u1.score == 1 and u1.tag == "created"
        assert uc2 is False and u2.pk == u1.pk and u2.score == 2 and u2.tag == "updated"
        assert any("FOR UPDATE" in q["sql"] for q in ctx)
        assert stochelo.get_telemetry().fallback_executions == 0


def test_pg_model_save_refresh_from_db_and_lean_oracle_parity():
    with stochelo.patch_django():
        owner = PgS8Owner.objects.create(name="Grace")
        stochelo.reset_telemetry()

        it = PgS8Item(code="pg_sv", tag="init", score=5, ratio=1.5, active=True, owner=owner)
        it.save()
        assert it.pk is not None and it._state.adding is False

        it.score = 55
        it.save()
        assert PgS8Item.objects.get(pk=it.pk).score == 55

        it.score = 77
        it.tag = "not_saved"
        it.save(update_fields=["score"])
        it.refresh_from_db()
        assert it.score == 77 and it.tag == "init"
        assert "owner" not in it._state.fields_cache

        missing = PgS8ManualPk(id=8888, name="x")
        with pytest.raises(PgS8ManualPk.NotUpdated):
            missing.save(force_update=True)

        m = PgS8ManualPk(id=50, name="m50", score=50)
        m.save()
        assert PgS8ManualPk.objects.get(id=50).name == "m50"

        assert stochelo.get_telemetry().fallback_executions == 0

    # 3-way Lean 4 oracle check against live PostgreSQL 18.7
    base_rows = [
        {"code": "l1", "tag": "a", "score": 1},
        {"code": "l2", "tag": None, "score": 2},
    ]
    incoming = [
        {"code": "l1", "tag": "ignored", "score": 100},
        {"code": "l3", "tag": "c", "score": 300},
    ]
    lean_out = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(
                {
                    "op": "upserts",
                    "mode": "upsert",
                    "conflict_cols": ["code"],
                    "update_cols": ["score"],
                    "select_cols": ["code", "tag", "score"],
                    "rows": base_rows,
                    "incoming": incoming,
                }
            ),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    PgS8Item.objects.all().delete()
    with stochelo.patch_django():
        PgS8Item.objects.bulk_create([PgS8Item(**r) for r in base_rows])
        stochelo.reset_telemetry()
        PgS8Item.objects.bulk_create(
            [PgS8Item(**r) for r in incoming],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["score"],
        )
        assert stochelo.get_telemetry().fallback_executions == 0
        pg_rows = [
            list(r)
            for r in PgS8Item.objects.order_by("code").values_list("code", "tag", "score")
        ]
    assert sorted(lean_out["rows"], key=lambda r: r[0]) == pg_rows
