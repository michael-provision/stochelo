import json
from pathlib import Path
import subprocess
from unittest import mock

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.db import NotSupportedError, connection, models, transaction
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    CharField,
    Count,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    ProtectedError,
    Q,
    RestrictedError,
    RowRange,
    Subquery,
    Sum,
    TextField,
    Value,
    ValueRange,
    When,
    Window,
    WindowFrameExclusion,
)
from django.db.models.functions import (
    Abs,
    Cast,
    Concat,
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
from django.db.models.signals import post_delete, pre_delete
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


def run_oracle(payload: dict) -> dict:
    assert ORACLE_BIN.exists(), f"Lean oracle missing at {ORACLE_BIN}; run `lake build` in formal/"
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


# --- Models for Window & Extended DB Functions ---


class S10Metric(models.Model):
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
        ordering = ["id"]


# --- Models for Native Cascade Delete ---


class S10Tag(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10Org(models.Model):
    name = models.CharField(max_length=64)
    tags = models.ManyToManyField(S10Tag, related_name="orgs")

    class Meta:
        app_label = "contenttypes"


class S10Team(models.Model):
    org = models.ForeignKey(S10Org, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class S10Task(models.Model):
    team = models.ForeignKey(S10Team, on_delete=models.CASCADE, related_name="tasks")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class S10AuditNote(models.Model):
    primary_org = models.ForeignKey(
        S10Org, on_delete=models.SET_NULL, null=True, related_name="primary_notes"
    )
    secondary_org = models.ForeignKey(
        S10Org, on_delete=models.SET_NULL, null=True, related_name="secondary_notes"
    )
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"


class S10DefaultChild(models.Model):
    org = models.ForeignKey(
        S10Org,
        on_delete=models.SET_DEFAULT,
        default=1,
        db_constraint=False,
        related_name="default_children",
    )
    nullable_org = models.ForeignKey(
        S10Org,
        on_delete=models.SET_DEFAULT,
        default=None,
        null=True,
        related_name="nullable_default_children",
    )
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10ProtectedRoot(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10ProtectedMid(models.Model):
    root = models.ForeignKey(S10ProtectedRoot, on_delete=models.CASCADE)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10ProtectedLeafA(models.Model):
    mid = models.ForeignKey(S10ProtectedMid, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10ProtectedLeafB(models.Model):
    mid = models.ForeignKey(S10ProtectedMid, on_delete=models.PROTECT)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10DiamondTop(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10DiamondLeft(models.Model):
    top = models.ForeignKey(S10DiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class S10DiamondRight(models.Model):
    top = models.ForeignKey(S10DiamondTop, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class S10DiamondBottom(models.Model):
    left = models.ForeignKey(S10DiamondLeft, on_delete=models.RESTRICT)
    right = models.ForeignKey(S10DiamondRight, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"


class S10TreeNode(models.Model):
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="children")
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10ProfileOwner(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10Profile(models.Model):
    owner = models.OneToOneField(S10ProfileOwner, on_delete=models.CASCADE)
    bio = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10GenericNote(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    text = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10GenericParent(models.Model):
    name = models.CharField(max_length=32)
    notes = GenericRelation(S10GenericNote)

    class Meta:
        app_label = "contenttypes"


class S10OracleParent(models.Model):
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"


class S10OracleCascChild(models.Model):
    parent = models.ForeignKey(S10OracleParent, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"


class S10OracleSetNullChild(models.Model):
    parent = models.ForeignKey(S10OracleParent, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"


class S10OracleProtChild(models.Model):
    parent = models.ForeignKey(S10OracleParent, on_delete=models.PROTECT, null=True)

    class Meta:
        app_label = "contenttypes"


ALL_MODELS = (
    S10Metric,
    S10Tag,
    S10Org,
    S10Team,
    S10Task,
    S10AuditNote,
    S10DefaultChild,
    S10ProtectedRoot,
    S10ProtectedMid,
    S10ProtectedLeafA,
    S10ProtectedLeafB,
    S10DiamondTop,
    S10DiamondLeft,
    S10DiamondRight,
    S10DiamondBottom,
    S10TreeNode,
    S10ProfileOwner,
    S10Profile,
    S10GenericNote,
    S10GenericParent,
    S10OracleParent,
    S10OracleCascChild,
    S10OracleSetNullChild,
    S10OracleProtChild,
)


@pytest.fixture(scope="module", autouse=True)
def setup_windows_cascade_tables():
    with connection.schema_editor() as editor:
        try:
            editor.create_model(ContentType)
        except Exception:
            pass
        for m in ALL_MODELS:
            editor.create_model(m)


def _seed_metrics():
    S10Metric.objects.all().delete()
    S10Metric.objects.bulk_create(
        [
            S10Metric(dept="eng", rank_key=10, val=100, a=-15, b=20, txt="  alpha  ", num_str="42", fval=-2.5),
            S10Metric(dept="eng", rank_key=10, val=150, a=30, b=10, txt="  banana ", num_str="7", fval=3.5),
            S10Metric(dept="eng", rank_key=20, val=None, a=None, b=5, txt="caravan", num_str=None, fval=None),
            S10Metric(dept="eng", rank_key=30, val=250, a=0, b=-4, txt="   delta", num_str="0", fval=0.0),
            S10Metric(dept="ops", rank_key=5, val=50, a=-7, b=-3, txt="echo   ", num_str="99", fval=-1.25),
            S10Metric(dept="ops", rank_key=15, val=80, a=12, b=12, txt=None, num_str="-5", fval=8.0),
            S10Metric(dept="ops", rank_key=15, val=120, a=9, b=None, txt="ab", num_str="12", fval=4.5),
        ]
    )


def test_sliced_distinct_exists_replaces_field_a():
    _seed_metrics()

    def results():
        metrics = S10Metric.objects.order_by()
        return (
            metrics.values("a").distinct()[1:].exists(),
            metrics.values_list("a", "dept").distinct()[2:].exists(),
            metrics.values("a").annotate(n=Count("id")).distinct()[1:].exists(),
            metrics.values("b").distinct()[1:].exists(),
        )

    expected = results()
    assert expected == (False, False, False, True)
    with stochelo.patch_django():
        assert results() == expected


def test_window_functions_full_parity_and_frames():
    _seed_metrics()

    def run():
        q1 = list(
            S10Metric.objects.annotate(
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
            S10Metric.objects.annotate(
                run_sum=Window(
                    Sum("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=-1, end=0),
                ),
                win_cnt=Window(
                    Count("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=None, end=0),
                ),
                win_cnt_star=Window(Count("*"), partition_by="dept"),
                win_avg=Window(Avg("val"), partition_by="dept"),
                win_min=Window(Min("val"), partition_by="dept"),
                win_max=Window(Max("val"), partition_by="dept"),
                excl_sum=Window(
                    Sum("val"),
                    partition_by="dept",
                    order_by=["rank_key", "id"],
                    frame=RowRange(start=-1, end=1, exclusion=WindowFrameExclusion.CURRENT_ROW),
                ),
            )
            .order_by("dept", "rank_key", "id")
            .values_list("run_sum", "win_cnt", "win_cnt_star", "win_avg", "win_min", "win_max", "excl_sum")
        )
        # ValueRange bounded on SQLite + NULLS LAST ordering + empty OVER ()
        q3 = list(
            S10Metric.objects.annotate(
                rng_sum=Window(
                    Sum("rank_key"),
                    partition_by="dept",
                    order_by=F("rank_key").asc(),
                    frame=ValueRange(start=-10, end=10),
                ),
                nulls_rn=Window(
                    RowNumber(),
                    partition_by="dept",
                    order_by=[F("val").desc(nulls_last=True), F("id").asc()],
                ),
                total_rows=Window(Count("*")),
            )
            .order_by("dept", "id")
            .values_list("rng_sum", "nulls_rn", "total_rows")
        )
        # Window inside Subquery (pk__in=...) + compound arithmetic with Window + order_by window
        top_per_dept = S10Metric.objects.annotate(
            top_id=Window(FirstValue("id"), partition_by="dept", order_by=[F("rank_key").desc(), F("id").desc()])
        ).values("top_id")
        q4 = list(S10Metric.objects.filter(pk__in=top_per_dept).order_by("id").values_list("dept", "rank_key"))
        q5 = list(
            S10Metric.objects.annotate(
                diff=Window(Avg("rank_key"), partition_by="dept") - F("rank_key"),
            )
            .order_by("diff", "id")
            .values_list("id", "diff")
        )
        return q1, q2, q3, q4, q5

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    assert snap.native_executions == 5
    assert snap.fallback_executions == 0


def test_window_sound_fallbacks_and_errors():
    _seed_metrics()
    with stochelo.patch_django():
        # Filter on window annotation compiles natively via derived-table QUALIFY wrapping
        stochelo.reset_telemetry()
        filtered = list(
            S10Metric.objects.annotate(
                rk=Window(Rank(), partition_by="dept", order_by="-rank_key")
            )
            .filter(rk=1)
            .order_by("dept", "id")
            .values_list("dept", "rank_key")
        )
        assert filtered == [("eng", 30), ("ops", 15), ("ops", 15)]
        assert stochelo.get_telemetry().native_executions == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # Window in update() raises FieldError via fallback
        with pytest.raises(FieldError):
            S10Metric.objects.update(val=Window(Sum("val")))

        # Invalid RowRange raises ValueError via fallback
        with pytest.raises(ValueError, match="start cannot be greater than end"):
            list(
                S10Metric.objects.annotate(
                    s=Window(Sum("val"), order_by="id", frame=RowRange(start=2, end=-1))
                )
            )

        # Mocked supports_over_clause=False raises NotSupportedError via fallback
        with mock.patch.object(connection.features, "supports_over_clause", False):
            with pytest.raises(NotSupportedError):
                list(S10Metric.objects.annotate(rn=Window(RowNumber())))

        # OuterRef to window raises NotSupportedError via fallback
        with pytest.raises(NotSupportedError):
            qs = S10Metric.objects.annotate(rk=Window(Rank(), order_by="rank_key"))
            list(
                qs.annotate(
                    x=Subquery(S10Metric.objects.filter(rank_key=OuterRef("rk")).values("id")[:1])
                )
            )


def test_extended_db_functions_parity_and_update():
    _seed_metrics()

    def run():
        q1 = list(
            S10Metric.objects.annotate(
                c_int=Cast("num_str", IntegerField()),
                c_str=Cast("rank_key", CharField(max_length=16)),
                c_txt=Cast("rank_key", TextField()),
                c_flt=Cast("rank_key", FloatField()),
                c_bool=Cast("rank_key", BooleanField()),
                g2=Greatest("a", "b"),
                g3=Greatest("a", "b", Value(0)),
                l2=Least("a", "b"),
                abs_a=Abs("a"),
                abs_f=Abs("fval"),
            )
            .order_by("id")
            .values_list("c_int", "c_str", "c_txt", "c_flt", "c_bool", "g2", "g3", "l2", "abs_a", "abs_f")
        )
        q2 = list(
            S10Metric.objects.annotate(
                tr=Trim("txt"),
                ltr=LTrim("txt"),
                rtr=RTrim("txt"),
                lf=Left("txt", 4),
                lf_expr=Left("txt", Value(3, output_field=IntegerField())),
                rt=Right("txt", 3),
                sb2=Substr("txt", 2),
                sb3=Substr("txt", 2, 3),
                rep=Replace("txt", Value("a"), Value("Z")),
                rep_def=Replace("txt", Value(" ")),
            )
            .order_by("id")
            .values_list("tr", "ltr", "rtr", "lf", "lf_expr", "rt", "sb2", "sb3", "rep", "rep_def")
        )
        # Filter & order_by on extended DB functions
        q3 = list(
            S10Metric.objects.annotate(abs_a=Abs("a"), tr=Trim("txt"))
            .filter(abs_a__gte=10)
            .order_by("abs_a", "id")
            .values_list("id", "abs_a", "tr")
        )
        return q1, q2, q3

    stock = run()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = run()
        snap = stochelo.get_telemetry()

    assert native == stock
    # Verify SQLite NULL propagation for Greatest/Least matches stock Django
    assert native[0][2][5] is None  # a=None, b=5 -> Greatest is None on SQLite
    assert native[0][2][7] is None  # Least is None on SQLite
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0

    # Update with extended DB functions runs natively
    with stochelo.patch_django():
        try:
            with transaction.atomic():
                stochelo.reset_telemetry()
                cnt = S10Metric.objects.filter(txt__isnull=False).update(
                    txt=Replace(Trim("txt"), Value("a"), Value("A")),
                    a=Abs("a"),
                )
                assert cnt == 6
                vals = list(S10Metric.objects.order_by("id").values_list("txt", "a"))
                assert vals[0] == ("AlphA", 15)
                assert vals[1] == ("bAnAnA", 30)
                snap_u = stochelo.get_telemetry()
                assert snap_u.native_executions == 2
                assert snap_u.fallback_executions == 0
                raise RuntimeError("rollback_s10")
        except RuntimeError:
            pass


def test_native_cascade_multilevel_set_null_set_default_m2m_o2o_and_tree():
    for m in (S10Task, S10Team, S10AuditNote, S10DefaultChild, S10Org, S10Tag, S10TreeNode, S10Profile, S10ProfileOwner):
        m.objects.all().delete()

    with stochelo.patch_django():
        default_org = S10Org.objects.create(id=1, name="DefaultOrg")
        org1 = S10Org.objects.create(id=2, name="Org1")
        org2 = S10Org.objects.create(id=3, name="Org2")
        tag1 = S10Tag.objects.create(name="t1")
        tag2 = S10Tag.objects.create(name="t2")
        org1.tags.add(tag1, tag2)
        org2.tags.add(tag1)

        t1 = S10Team.objects.create(org=org1, name="T1")
        t2 = S10Team.objects.create(org=org1, name="T2")
        t3 = S10Team.objects.create(org=org2, name="T3")
        S10Task.objects.bulk_create(
            [
                S10Task(team=t1, title="a"),
                S10Task(team=t1, title="b"),
                S10Task(team=t2, title="c"),
                S10Task(team=t3, title="d"),
            ]
        )
        n1 = S10AuditNote.objects.create(primary_org=org1, secondary_org=org2, body="n1")
        n2 = S10AuditNote.objects.create(primary_org=org2, secondary_org=org1, body="n2")
        dc = S10DefaultChild.objects.create(org=org1, nullable_org=org1, label="dc")

        stochelo.reset_telemetry()
        # Empty short-circuit -> 0 SQL queries
        with CaptureQueriesContext(connection) as ctx:
            assert S10Org.objects.filter(pk__in=[]).delete() == (0, {})
        assert len(ctx) == 0

        # Delete org1 -> cascades teams, tasks, m2m through rows; SET_NULL on AuditNote; SET_DEFAULT on DefaultChild
        total, per_model = S10Org.objects.filter(pk=org1.pk).delete()
        through_label = S10Org.tags.through._meta.label
        assert total == 1 + 2 + 3 + 2
        assert per_model == {
            S10Org._meta.label: 1,
            S10Team._meta.label: 2,
            S10Task._meta.label: 3,
            through_label: 2,
        }
        assert S10Org.objects.count() == 2
        assert S10Team.objects.count() == 1
        assert S10Task.objects.count() == 1
        assert S10Org.tags.through.objects.count() == 1

        n1.refresh_from_db()
        n2.refresh_from_db()
        assert n1.primary_org_id is None and n1.secondary_org_id == org2.pk
        assert n2.primary_org_id == org2.pk and n2.secondary_org_id is None

        dc.refresh_from_db()
        assert dc.org_id == default_org.pk
        assert dc.nullable_org_id is None

        # Self-referential 3-level CASCADE tree
        r = S10TreeNode.objects.create(name="root")
        c1 = S10TreeNode.objects.create(parent=r, name="c1")
        c2 = S10TreeNode.objects.create(parent=c1, name="c2")
        other = S10TreeNode.objects.create(name="other")
        t_tot, t_map = S10TreeNode.objects.filter(pk=r.pk).delete()
        assert t_tot == 3
        assert t_map == {S10TreeNode._meta.label: 3}
        assert list(S10TreeNode.objects.values_list("pk", flat=True)) == [other.pk]

        # Reverse OneToOne CASCADE
        po = S10ProfileOwner.objects.create(name="owner")
        S10Profile.objects.create(owner=po, bio="hi")
        p_tot, p_map = S10ProfileOwner.objects.filter(pk=po.pk).delete()
        assert p_tot == 2
        assert p_map == {S10ProfileOwner._meta.label: 1, S10Profile._meta.label: 1}

        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0


def test_native_cascade_protect_restrict_and_sound_fallbacks():
    for m in (
        S10ProtectedLeafA,
        S10ProtectedLeafB,
        S10ProtectedMid,
        S10ProtectedRoot,
        S10DiamondBottom,
        S10DiamondLeft,
        S10DiamondRight,
        S10DiamondTop,
        S10GenericNote,
        S10GenericParent,
    ):
        m.objects.all().delete()

    with stochelo.patch_django():
        # PROTECT: multiple protected children + multi-hop indirect PROTECT
        root = S10ProtectedRoot.objects.create(name="r")
        mid = S10ProtectedMid.objects.create(root=root, name="m")
        la = S10ProtectedLeafA.objects.create(mid=mid, name="la")
        lb = S10ProtectedLeafB.objects.create(mid=mid, name="lb")

        stochelo.reset_telemetry()
        with pytest.raises(ProtectedError) as exc_direct:
            S10ProtectedMid.objects.filter(pk=mid.pk).delete()
        assert exc_direct.value.protected_objects == {la, lb}
        assert "'S10ProtectedLeafA.mid'" in str(exc_direct.value)
        assert "'S10ProtectedLeafB.mid'" in str(exc_direct.value)
        assert S10ProtectedMid.objects.count() == 1

        with pytest.raises(ProtectedError) as exc_indirect:
            S10ProtectedRoot.objects.filter(pk=root.pk).delete()
        assert exc_indirect.value.protected_objects == {la, lb}
        assert "'S10ProtectedMid.root'" in str(exc_indirect.value)
        assert S10ProtectedRoot.objects.count() == 1
        assert stochelo.get_telemetry().fallback_executions == 0

        # RESTRICT: standalone blocks, diamond CASCADE allows
        top = S10DiamondTop.objects.create(name="top")
        dl = S10DiamondLeft.objects.create(top=top)
        dr = S10DiamondRight.objects.create(top=top)
        dbot = S10DiamondBottom.objects.create(left=dl, right=dr)

        stochelo.reset_telemetry()
        with pytest.raises(RestrictedError) as exc_rest:
            S10DiamondLeft.objects.filter(pk=dl.pk).delete()
        assert exc_rest.value.restricted_objects == {dbot}
        assert "'S10DiamondBottom.left'" in str(exc_rest.value)
        assert S10DiamondLeft.objects.count() == 1

        tot_d, map_d = S10DiamondTop.objects.filter(pk=top.pk).delete()
        assert tot_d == 4
        assert map_d == {
            S10DiamondTop._meta.label: 1,
            S10DiamondLeft._meta.label: 1,
            S10DiamondRight._meta.label: 1,
            S10DiamondBottom._meta.label: 1,
        }
        assert stochelo.get_telemetry().fallback_executions == 0

        # Native GenericRelation cascade delete
        gp = S10GenericParent.objects.create(name="gp")
        S10GenericNote.objects.create(content_object=gp, text="hello")
        stochelo.reset_telemetry()
        g_tot, _ = S10GenericParent.objects.filter(pk=gp.pk).delete()
        assert g_tot == 2
        assert S10GenericNote.objects.count() == 0
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_telemetry().native_executions >= 1

        # Native signal-bearing cascade delete: signal receiver on descendant child model
        org = S10Org.objects.create(name="sig_org")
        team = S10Team.objects.create(org=org, name="sig_team")
        S10Task.objects.create(team=team, title="sig_task")
        seen_tasks: list[str] = []

        def on_task_delete(sender, instance, **kwargs):
            seen_tasks.append(instance.title)

        post_delete.connect(on_task_delete, sender=S10Task)
        try:
            stochelo.reset_telemetry()
            S10Org.objects.filter(pk=org.pk).delete()
            assert seen_tasks == ["sig_task"]
            assert stochelo.get_telemetry().fallback_executions == 0
            assert stochelo.get_telemetry().native_executions == 1
        finally:
            post_delete.disconnect(on_task_delete, sender=S10Task)


# --- 3-Way Differential Hypothesis Fuzzing vs Lean 4 Oracle (50 examples) ---


@hyp_settings(max_examples=50, deadline=None)
@given(
    rows=st.lists(
        st.tuples(
            st.sampled_from(["d0", "d1", "d2"]),
            st.integers(min_value=-3, max_value=3),
            st.one_of(st.none(), st.integers(min_value=-20, max_value=20)),
            st.one_of(st.none(), st.integers(min_value=-20, max_value=20)),
            st.one_of(st.none(), st.integers(min_value=-20, max_value=20)),
            st.one_of(
                st.none(),
                st.sampled_from(["  abc  ", "banana", "  a ", "xyz", "   ", "ab"]),
            ),
        ),
        min_size=1,
        max_size=10,
    ),
    lag_offset=st.integers(min_value=1, max_value=3),
    lag_default=st.one_of(st.none(), st.integers(min_value=-5, max_value=5)),
    frame_spec=st.sampled_from([(None, 0), (-1, 0), (-1, 1), (0, 1), (None, None)]),
    n_parents=st.integers(min_value=1, max_value=4),
    del_mask=st.lists(st.booleans(), min_size=4, max_size=4),
    child_specs=st.lists(
        st.tuples(
            st.sampled_from(["cascade", "set_null", "protect"]),
            st.one_of(st.none(), st.integers(min_value=0, max_value=3)),
        ),
        min_size=0,
        max_size=8,
    ),
)
def test_differential_lean4_oracle_windows_funcs_and_cascade(
    rows, lag_offset, lag_default, frame_spec, n_parents, del_mask, child_specs
):
    frame_start, frame_end = frame_spec
    S10Metric.objects.all().delete()
    created_metrics = S10Metric.objects.bulk_create(
        [
            S10Metric(dept=d, rank_key=rk, val=v, a=a, b=b, txt=t)
            for (d, rk, v, a, b, t) in rows
        ]
    )

    # Seed cascade graph
    S10OracleProtChild.objects.all().delete()
    S10OracleSetNullChild.objects.all().delete()
    S10OracleCascChild.objects.all().delete()
    S10OracleParent.objects.all().delete()

    parents = [S10OracleParent.objects.create(label=f"p{i}") for i in range(n_parents)]
    del_roots = [parents[i].pk for i in range(n_parents) if del_mask[i]]
    casc_children_json = []
    sn_children_json = []
    prot_children_json = []

    for kind, p_idx in child_specs:
        parent_obj = parents[p_idx] if (p_idx is not None and p_idx < n_parents) else None
        if kind == "cascade":
            c = S10OracleCascChild.objects.create(parent=parent_obj)
            casc_children_json.append({"id": c.pk, "parent_id": parent_obj.pk if parent_obj else None})
        elif kind == "set_null":
            c = S10OracleSetNullChild.objects.create(parent=parent_obj)
            sn_children_json.append({"id": c.pk, "parent_id": parent_obj.pk if parent_obj else None})
        else:
            c = S10OracleProtChild.objects.create(parent=parent_obj)
            prot_children_json.append({"id": c.pk, "parent_id": parent_obj.pk if parent_obj else None})

    oracle_req = {
        "op": "win_cascade",
        "dialect": "sqlite",
        "part_col": "dept",
        "order_col": "rank_key",
        "val_col": "val",
        "lag_offset": lag_offset,
        "lag_default": lag_default,
        "frame_start": frame_start,
        "frame_end": frame_end,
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
            for m in created_metrics
        ],
        "cascade_parents": [p.pk for p in parents],
        "cascade_delete_roots": del_roots,
        "cascade_children": casc_children_json,
        "set_null_children": sn_children_json,
        "protect_children": prot_children_json,
    }
    oracle_res = run_oracle(oracle_req)

    def run_window_and_funcs():
        lag_expr = (
            Lag("val", offset=lag_offset, default=Value(lag_default))
            if lag_default is not None
            else Lag("val", offset=lag_offset)
        )
        lead_expr = (
            Lead("val", offset=lag_offset, default=Value(lag_default))
            if lag_default is not None
            else Lead("val", offset=lag_offset)
        )
        frame = RowRange(start=frame_start, end=frame_end)
        qs = (
            S10Metric.objects.annotate(
                rn=Window(RowNumber(), partition_by="dept", order_by=["rank_key", "id"]),
                rk=Window(Rank(), partition_by="dept", order_by="rank_key"),
                drk=Window(DenseRank(), partition_by="dept", order_by="rank_key"),
                lv_lag=Window(lag_expr, partition_by="dept", order_by=["rank_key", "id"]),
                lv_lead=Window(lead_expr, partition_by="dept", order_by=["rank_key", "id"]),
                fv=Window(FirstValue("val"), partition_by="dept", order_by=["rank_key", "id"], frame=frame),
                lv=Window(LastValue("val"), partition_by="dept", order_by=["rank_key", "id"], frame=frame),
                fsum=Window(Sum("val"), partition_by="dept", order_by=["rank_key", "id"], frame=frame),
                fcnt=Window(Count("val"), partition_by="dept", order_by=["rank_key", "id"], frame=frame),
                g_ab=Greatest("a", "b"),
                l_ab=Least("a", "b"),
                abs_a=Abs("a"),
                tr_t=Trim("txt"),
                lf_t=Left("txt", 3),
                rt_t=Right("txt", 2),
                sb_t=Substr("txt", 2, 3),
                rp_t=Replace("txt", Value("a"), Value("X")),
            )
            .order_by("dept", "rank_key", "id")
            .values(
                "id",
                "rn",
                "rk",
                "drk",
                "lv_lag",
                "lv_lead",
                "fv",
                "lv",
                "fsum",
                "fcnt",
                "g_ab",
                "l_ab",
                "abs_a",
                "tr_t",
                "lf_t",
                "rt_t",
                "sb_t",
                "rp_t",
            )
        )
        return list(qs)

    stock_win = run_window_and_funcs()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_win = run_window_and_funcs()
        snap = stochelo.get_telemetry()
    assert snap.native_executions == 1
    assert snap.fallback_executions == 0
    assert native_win == stock_win

    oracle_formatted = [
        {
            "id": r["id"],
            "rn": r["row_number"],
            "rk": r["rank"],
            "drk": r["dense_rank"],
            "lv_lag": r["lag"],
            "lv_lead": r["lead"],
            "fv": r["first_value"],
            "lv": r["last_value"],
            "fsum": r["frame_sum"],
            "fcnt": r["frame_count"],
            "g_ab": r["greatest"],
            "l_ab": r["least"],
            "abs_a": r["abs_a"],
            "tr_t": r["trim_txt"],
            "lf_t": r["left_txt"],
            "rt_t": r["right_txt"],
            "sb_t": r["substr_txt"],
            "rp_t": r["replace_txt"],
        }
        for r in oracle_res["window_rows"]
    ]
    assert native_win == oracle_formatted

    # 3-way check on cascade delete (Native vs Lean 4 Oracle vs Stock Django via rollback)
    def run_cascade_once():
        try:
            with transaction.atomic():
                blocked = False
                try:
                    S10OracleParent.objects.filter(pk__in=del_roots).delete()
                except ProtectedError:
                    blocked = True
                surv_p = list(S10OracleParent.objects.order_by("id").values_list("id", flat=True))
                surv_c = list(S10OracleCascChild.objects.order_by("id").values_list("id", flat=True))
                sn_state = list(
                    S10OracleSetNullChild.objects.order_by("id").values("id", "parent_id")
                )
                result = (blocked, surv_p, surv_c, sn_state)
                raise RuntimeError("rollback_check")
        except RuntimeError:
            return result

    stock_del = run_cascade_once()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_del = run_cascade_once()
        snap_d = stochelo.get_telemetry()
    assert snap_d.fallback_executions == 0
    assert native_del == stock_del
    assert native_del[0] == oracle_res["protect_blocked"]
    if not oracle_res["protect_blocked"]:
        assert native_del[1] == sorted(oracle_res["surviving_parents"])
        assert native_del[2] == sorted(oracle_res["surviving_cascade_children"])
        assert native_del[3] == sorted(oracle_res["set_null_children"], key=lambda x: x["id"])
