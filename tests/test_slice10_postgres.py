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

from django.db import NotSupportedError, connection, models, transaction
from django.db.models import (
    Avg,
    BooleanField,
    CharField,
    Count,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    ProtectedError,
    RestrictedError,
    RowRange,
    Sum,
    TextField,
    Value,
    ValueRange,
    Window,
    WindowFrameExclusion,
)
from django.db.models.functions import (
    Abs,
    Cast,
    DenseRank,
    FirstValue,
    Greatest,
    LTrim,
    Lag,
    LastValue,
    Lead,
    Least,
    Left,
    RTrim,
    Rank,
    Replace,
    Right,
    RowNumber,
    Substr,
    Trim,
)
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


class S10PgMetric(models.Model):
    dept = models.CharField(max_length=32)
    rank_key = models.IntegerField()
    val = models.IntegerField(null=True)
    a = models.IntegerField(null=True)
    b = models.IntegerField(null=True)
    txt = models.CharField(max_length=64, null=True)
    num_str = models.CharField(max_length=16, null=True)
    fval = models.FloatField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_metrics"
        ordering = ["id"]


class S10PgTag(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_tags"


class S10PgOrg(models.Model):
    name = models.CharField(max_length=64)
    tags = models.ManyToManyField(S10PgTag, related_name="pg_orgs", db_table="stochelo_s10_org_tags")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_orgs"


class S10PgTeam(models.Model):
    org = models.ForeignKey(S10PgOrg, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_teams"


class S10PgTask(models.Model):
    team = models.ForeignKey(S10PgTeam, on_delete=models.CASCADE, related_name="tasks")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_tasks"


class S10PgNote(models.Model):
    org = models.ForeignKey(S10PgOrg, on_delete=models.SET_NULL, null=True, related_name="notes")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_notes"


class S10PgDefaultRef(models.Model):
    org = models.ForeignKey(
        S10PgOrg, on_delete=models.SET_DEFAULT, default=1, related_name="def_refs"
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_def_refs"


class S10PgProtRoot(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_prot_roots"


class S10PgProtChild(models.Model):
    root = models.ForeignKey(S10PgProtRoot, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_prot_children"


class S10PgDiaTop(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_dia_top"


class S10PgDiaLeft(models.Model):
    top = models.ForeignKey(S10PgDiaTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_dia_left"


class S10PgDiaRight(models.Model):
    top = models.ForeignKey(S10PgDiaTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_dia_right"


class S10PgDiaBottom(models.Model):
    left = models.ForeignKey(S10PgDiaLeft, on_delete=models.RESTRICT)
    right = models.ForeignKey(S10PgDiaRight, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_dia_bottom"


class S10PgTree(models.Model):
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_s10_tree"


PG_TABLES = [
    "stochelo_s10_tree",
    "stochelo_s10_dia_bottom",
    "stochelo_s10_dia_right",
    "stochelo_s10_dia_left",
    "stochelo_s10_dia_top",
    "stochelo_s10_prot_children",
    "stochelo_s10_prot_roots",
    "stochelo_s10_def_refs",
    "stochelo_s10_notes",
    "stochelo_s10_tasks",
    "stochelo_s10_teams",
    "stochelo_s10_org_tags",
    "stochelo_s10_orgs",
    "stochelo_s10_tags",
    "stochelo_s10_metrics",
]

PG_MODELS = (
    S10PgMetric,
    S10PgTag,
    S10PgOrg,
    S10PgTeam,
    S10PgTask,
    S10PgNote,
    S10PgDefaultRef,
    S10PgProtRoot,
    S10PgProtChild,
    S10PgDiaTop,
    S10PgDiaLeft,
    S10PgDiaRight,
    S10PgDiaBottom,
    S10PgTree,
)


def _drop_tables():
    with connection.cursor() as cur:
        for tbl in PG_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(scope="module", autouse=True)
def setup_pg_s10_tables():
    assert connection.vendor == "postgresql"
    _drop_tables()
    with connection.schema_editor() as editor:
        for m in PG_MODELS:
            editor.create_model(m)
    try:
        yield
    finally:
        _drop_tables()


def test_postgres_window_functions_frames_and_bounds():
    S10PgMetric.objects.all().delete()
    S10PgMetric.objects.bulk_create(
        [
            S10PgMetric(dept="eng", rank_key=10, val=100, a=-15, b=20, txt="  alpha  ", num_str="42", fval=-2.5),
            S10PgMetric(dept="eng", rank_key=10, val=150, a=30, b=10, txt="  banana ", num_str="7", fval=3.5),
            S10PgMetric(dept="eng", rank_key=20, val=None, a=None, b=5, txt="caravan", num_str=None, fval=None),
            S10PgMetric(dept="eng", rank_key=30, val=250, a=0, b=-4, txt="   delta", num_str="0", fval=0.0),
            S10PgMetric(dept="ops", rank_key=5, val=50, a=-7, b=-3, txt="echo   ", num_str="99", fval=-1.25),
            S10PgMetric(dept="ops", rank_key=15, val=80, a=12, b=12, txt=None, num_str="-5", fval=8.0),
            S10PgMetric(dept="ops", rank_key=15, val=120, a=9, b=None, txt="ab", num_str="12", fval=4.5),
        ]
    )

    def run():
        q1 = list(
            S10PgMetric.objects.annotate(
                rn=Window(RowNumber(), partition_by="dept", order_by=["rank_key", "id"]),
                rk=Window(Rank(), partition_by="dept", order_by="rank_key"),
                drk=Window(DenseRank(), partition_by="dept", order_by="rank_key"),
                prev_v=Window(Lag("val", offset=1, default=-1), partition_by="dept", order_by=["rank_key", "id"]),
                next_v=Window(Lead("val", offset=1), partition_by="dept", order_by=["rank_key", "id"]),
                fv=Window(FirstValue("val"), partition_by="dept", order_by=["rank_key", "id"]),
                lv=Window(
                    LastValue("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=None, end=None),
                ),
            )
            .order_by("dept", "rank_key", "id")
            .values_list("dept", "rank_key", "rn", "rk", "drk", "prev_v", "next_v", "fv", "lv")
        )
        q2 = list(
            S10PgMetric.objects.annotate(
                run_sum=Window(
                    Sum("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=-1, end=0),
                ),
                win_avg=Window(Avg("val"), partition_by="dept"),
                win_cnt=Window(Count("val"), partition_by="dept"),
                win_min=Window(Min("val"), partition_by="dept"),
                win_max=Window(Max("val"), partition_by="dept"),
                unb_range=Window(
                    Sum("val"),
                    partition_by="dept",
                    order_by=F("rank_key").asc(),
                    frame=ValueRange(start=None, end=0),
                ),
                excl_sum=Window(
                    Sum("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=-1, end=1, exclusion=WindowFrameExclusion.CURRENT_ROW),
                ),
                nulls_rn=Window(
                    RowNumber(),
                    partition_by="dept",
                    order_by=[F("val").desc(nulls_last=True), F("id").asc()],
                ),
            )
            .order_by("dept", "rank_key", "id")
            .values_list("run_sum", "win_avg", "win_cnt", "win_min", "win_max", "unb_range", "excl_sum", "nulls_rn")
        )
        return q1, q2

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert all(type(row[1]) is float for row in native[1])
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0

    # Bounded ValueRange on PostgreSQL must cleanly fall back so Django raises NotSupportedError
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        with pytest.raises(NotSupportedError):
            list(
                S10PgMetric.objects.annotate(
                    s=Window(Sum("val"), order_by="rank_key", frame=ValueRange(start=-1, end=0))
                )
            )
        assert stochelo.get_telemetry().fallback_executions == 1


def test_postgres_extended_funcs_cast_precision_and_greatest_least_null_skipping():
    S10PgMetric.objects.all().delete()
    rows = S10PgMetric.objects.bulk_create(
        [
            S10PgMetric(dept="eng", rank_key=10, val=100, a=-15, b=20, txt="  alpha  ", num_str="42", fval=-2.5),
            S10PgMetric(dept="eng", rank_key=20, val=None, a=None, b=5, txt="caravan", num_str=None, fval=None),
            S10PgMetric(dept="ops", rank_key=15, val=120, a=9, b=None, txt="ab", num_str="-5", fval=4.5),
            S10PgMetric(dept="ops", rank_key=25, val=0, a=None, b=None, txt=None, num_str="0", fval=0.0),
        ]
    )

    def run():
        return list(
            S10PgMetric.objects.annotate(
                c_int=Cast("num_str", IntegerField()),
                c_short=Cast("dept", CharField(max_length=2)),
                c_txt=Cast("rank_key", TextField()),
                c_flt=Cast("rank_key", FloatField()),
                c_bool=Cast("rank_key", BooleanField()),
                g_ab=Greatest("a", "b"),
                l_ab=Least("a", "b"),
                abs_a=Abs("a"),
                abs_f=Abs("fval"),
                tr=Trim("txt"),
                ltr=LTrim("txt"),
                rtr=RTrim("txt"),
                lf=Left("txt", 3),
                rt=Right("txt", 2),
                sb2=Substr("txt", 2),
                sb3=Substr("txt", 2, 3),
                rep=Replace("txt", Value("a"), Value("X")),
            )
            .order_by("id")
            .values_list(
                "c_int",
                "c_short",
                "c_txt",
                "c_flt",
                "c_bool",
                "g_ab",
                "l_ab",
                "abs_a",
                "abs_f",
                "tr",
                "ltr",
                "rtr",
                "lf",
                "rt",
                "sb2",
                "sb3",
                "rep",
            )
        )

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0
    # Verify PostgreSQL Cast CharField(max_length=2) truncation and GREATEST/LEAST NULL skipping!
    assert native[0][1] == "en"
    assert native[1][5] == 5 and native[1][6] == 5  # GREATEST/LEAST(NULL, 5) == 5 on PG
    assert native[2][5] == 9 and native[2][6] == 9  # GREATEST/LEAST(9, NULL) == 9 on PG
    assert native[3][5] is None and native[3][6] is None

    # Cross-check PostgreSQL GREATEST/LEAST NULL skipping against Lean 4 oracle!
    oracle_req = {
        "op": "win_cascade",
        "dialect": "postgres",
        "part_col": "dept",
        "order_col": "rank_key",
        "val_col": "val",
        "lag_offset": 1,
        "lag_default": None,
        "frame_start": None,
        "frame_end": 0,
        "rows": [
            {
                "id": m.pk,
                "dept": m.dept,
                "rank_key": m.rank_key,
                "val": m.val,
                "a": m.a,
                "b": m.b,
                "txt": m.txt,
            }
            for m in rows
        ],
        "cascade_parents": [],
        "cascade_delete_roots": [],
        "cascade_children": [],
        "set_null_children": [],
        "protect_children": [],
    }
    oracle_res = json.loads(
        subprocess.run(
            [str(ORACLE_BIN)],
            input=json.dumps(oracle_req),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    oracle_by_id = {r["id"]: (r["greatest"], r["least"]) for r in oracle_res["window_rows"]}
    for m, nat_row in zip(rows, native):
        assert oracle_by_id[m.pk] == (nat_row[5], nat_row[6])


def test_postgres_native_cascade_delete_fk_constraints_and_atomicity():
    with stochelo.patch_django():
        # Clean state
        S10PgTask.objects.all().delete()
        S10PgTeam.objects.all().delete()
        S10PgNote.objects.all().delete()
        S10PgDefaultRef.objects.all().delete()
        S10PgOrg.objects.all().delete()
        S10PgTag.objects.all().delete()
        S10PgProtChild.objects.all().delete()
        S10PgProtRoot.objects.all().delete()
        S10PgDiaBottom.objects.all().delete()
        S10PgDiaLeft.objects.all().delete()
        S10PgDiaRight.objects.all().delete()
        S10PgDiaTop.objects.all().delete()
        S10PgTree.objects.all().delete()

        # 1. Multi-level CASCADE + SET_NULL + SET_DEFAULT + M2M auto-through with live PG FK constraints!
        default_org = S10PgOrg.objects.create(id=1, name="Default")
        org = S10PgOrg.objects.create(id=2, name="Target")
        keep_org = S10PgOrg.objects.create(id=3, name="Keep")
        tag = S10PgTag.objects.create(name="v1")
        org.tags.add(tag)
        keep_org.tags.add(tag)

        teams = S10PgTeam.objects.bulk_create([S10PgTeam(org=org, name=f"t{i}") for i in range(5)])
        S10PgTask.objects.bulk_create(
            [S10PgTask(team=tm, title=f"task_{i}") for tm in teams for i in range(6)]
        )
        note = S10PgNote.objects.create(org=org, body="keep me")
        dref = S10PgDefaultRef.objects.create(org=org, label="reassign")

        stochelo.reset_telemetry()
        total, per_model = S10PgOrg.objects.filter(pk=org.pk).delete()
        assert total == 1 + 5 + 30 + 1
        assert per_model == {
            S10PgOrg._meta.label: 1,
            S10PgTeam._meta.label: 5,
            S10PgTask._meta.label: 30,
            S10PgOrg.tags.through._meta.label: 1,
        }
        note.refresh_from_db()
        dref.refresh_from_db()
        assert note.org_id is None
        assert dref.org_id == default_org.pk
        assert S10PgOrg.tags.through.objects.count() == 1

        # 2. PROTECT raises ProtectedError and rolls back cleanly
        pr = S10PgProtRoot.objects.create(name="pr")
        pc = S10PgProtChild.objects.create(root=pr, name="pc")
        with pytest.raises(ProtectedError) as exc_p:
            S10PgProtRoot.objects.filter(pk=pr.pk).delete()
        assert exc_p.value.protected_objects == {pc}
        assert S10PgProtRoot.objects.count() == 1

        # 3. RESTRICT standalone blocks; diamond CASCADE + RESTRICT succeeds
        dt = S10PgDiaTop.objects.create(name="t")
        dl = S10PgDiaLeft.objects.create(top=dt)
        dr = S10PgDiaRight.objects.create(top=dt)
        db = S10PgDiaBottom.objects.create(left=dl, right=dr)
        with pytest.raises(RestrictedError) as exc_r:
            S10PgDiaLeft.objects.filter(pk=dl.pk).delete()
        assert exc_r.value.restricted_objects == {db}
        tot_dia, map_dia = S10PgDiaTop.objects.filter(pk=dt.pk).delete()
        assert tot_dia == 4
        assert map_dia == {
            S10PgDiaTop._meta.label: 1,
            S10PgDiaLeft._meta.label: 1,
            S10PgDiaRight._meta.label: 1,
            S10PgDiaBottom._meta.label: 1,
        }

        # 4. Self-referential 3-level CASCADE tree under PG FK constraints
        r_node = S10PgTree.objects.create(name="n0")
        c_node = S10PgTree.objects.create(parent=r_node, name="n1")
        S10PgTree.objects.create(parent=c_node, name="n2")
        t_tot, t_map = S10PgTree.objects.filter(pk=r_node.pk).delete()
        assert t_tot == 3
        assert t_map == {S10PgTree._meta.label: 3}
        assert stochelo.get_telemetry().fallback_executions == 0

        # 5. Multi-batch (> 150 parents) cascade delete
        batch_orgs = S10PgOrg.objects.bulk_create([S10PgOrg(id=100 + i, name=f"b{i}") for i in range(150)])
        S10PgTeam.objects.bulk_create([S10PgTeam(org=o, name="tm") for o in batch_orgs])
        stochelo.reset_telemetry()
        b_tot, b_map = S10PgOrg.objects.filter(id__gte=100).delete()
        assert b_tot == 300
        assert b_map == {S10PgOrg._meta.label: 150, S10PgTeam._meta.label: 150}

        snap = stochelo.get_telemetry()
        assert snap.native_executions == 1
        assert snap.fallback_executions == 0
