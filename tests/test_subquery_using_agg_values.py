import os
import uuid
from decimal import Decimal

from postgres_test_database import get_postgres_test_settings, require_own_database
import django
from django.conf import settings


def _detect_pg_config():
    try:
        import psycopg
    except Exception:
        return None
    cfg = get_postgres_test_settings()
    dsn = os.environ.get("STOCHELO_PG_DSN")
    if dsn:
        params = psycopg.conninfo.conninfo_to_dict(dsn)
        cfg["NAME"] = require_own_database(params.get("dbname") or cfg["NAME"])
        for key in ("host", "port", "user", "password"):
            if key in params:
                cfg[key.upper()] = params[key]
    try:
        with psycopg.connect(
            dsn or "",
            host=cfg["HOST"],
            port=cfg["PORT"],
            dbname=cfg["NAME"],
            connect_timeout=2,
        ):
            return cfg
    except psycopg.OperationalError:
        return None


_PG_CFG = _detect_pg_config()

if not settings.configured:
    _DATABASES = {
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        "other": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
    }
    if _PG_CFG is not None:
        _DATABASES["pg"] = _PG_CFG
    settings.configure(
        DATABASES=_DATABASES,
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import connections, models
from django.db.models import (
    Avg,
    Case,
    CharField,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Replace
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo


class SavOrg(models.Model):
    uid = models.UUIDField(default=uuid.uuid4, null=True)
    code = models.CharField(max_length=32)
    status = models.CharField(max_length=16, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_org"
        ordering = ["id"]


class SavRun(models.Model):
    org = models.ForeignKey(SavOrg, on_delete=models.CASCADE, null=True, related_name="runs")
    code = models.CharField(max_length=32)
    stage = models.CharField(max_length=16, default="s1")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_run"
        ordering = ["id"]


class SavSnapshot(models.Model):
    run = models.ForeignKey(SavRun, on_delete=models.CASCADE, related_name="snapshots")
    org = models.ForeignKey(SavOrg, on_delete=models.CASCADE, null=True, related_name="snapshots")
    stage = models.CharField(max_length=16)
    kind = models.CharField(max_length=16, default="a")
    code = models.CharField(max_length=32, null=True)
    fallback_val = models.CharField(max_length=32, default="fb")
    val = models.CharField(max_length=32, null=True)
    num = models.IntegerField(null=True)
    flt = models.FloatField(null=True)
    dec = models.DecimalField(max_digits=8, decimal_places=2, null=True)
    uid = models.UUIDField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_snapshot"
        ordering = ["id"]


class SavObservation(models.Model):
    snapshot = models.ForeignKey(SavSnapshot, on_delete=models.CASCADE, related_name="observations")
    note = models.CharField(max_length=64, null=True)
    rank = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_observation"
        ordering = ["id"]


class SavGroup(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_group"
        ordering = ["id"]


class SavMember(models.Model):
    username = models.CharField(max_length=32)
    groups = models.ManyToManyField(SavGroup, related_name="user_set", related_query_name="user")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_member"
        ordering = ["id"]


class SavPermission(models.Model):
    codename = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_permission"
        ordering = ["id"]


class SavObjectRule(models.Model):
    group = models.ForeignKey(SavGroup, on_delete=models.CASCADE)
    permission = models.ForeignKey(SavPermission, on_delete=models.CASCADE)
    content_type_id = models.IntegerField()
    object_pk = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_object_rule"
        ordering = ["id"]


class SavAuditLink(models.Model):
    rule = models.ForeignKey(SavObjectRule, on_delete=models.CASCADE)
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_audit_link"
        ordering = ["id"]


class SavLeafItem(models.Model):
    org = models.ForeignKey(SavOrg, on_delete=models.CASCADE, null=True)
    name = models.CharField(max_length=32)
    counter = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_sav_leaf_item"
        ordering = ["id"]


ALL_MODELS = (
    SavOrg,
    SavRun,
    SavSnapshot,
    SavObservation,
    SavGroup,
    SavMember,
    SavPermission,
    SavObjectRule,
    SavAuditLink,
    SavLeafItem,
)

UUID_1 = uuid.UUID("11111111-1111-1111-1111-111111111111")
UUID_2 = uuid.UUID("22222222-2222-2222-2222-222222222222")
UUID_3 = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _seed_db(alias: str) -> dict:
    o1 = SavOrg.objects.using(alias).create(uid=UUID_1, code="ORG1", status="ok")
    o2 = SavOrg.objects.using(alias).create(uid=UUID_2, code="ORG2", status="a")
    o3 = SavOrg.objects.using(alias).create(uid=None, code="beta9", status=None)

    r1 = SavRun.objects.using(alias).create(org=o1, code="run1", stage="s1")
    r2 = SavRun.objects.using(alias).create(org=o2, code="run2", stage="s2")
    r3 = SavRun.objects.using(alias).create(org=o3, code="run3", stage="s3")

    s1 = SavSnapshot.objects.using(alias).create(
        run=r1,
        org=o1,
        stage="s1",
        kind="a",
        code="12345",
        fallback_val="fb1",
        val="v1",
        num=10,
        flt=1.5,
        dec=Decimal("2.50"),
        uid=UUID_1,
        active=True,
    )
    s2 = SavSnapshot.objects.using(alias).create(
        run=r1,
        org=o2,
        stage="s1",
        kind="b",
        code="abc",
        fallback_val="fb2",
        val=None,
        num=None,
        flt=None,
        dec=None,
        uid=None,
        active=False,
    )
    s3 = SavSnapshot.objects.using(alias).create(
        run=r1,
        org=o1,
        stage="s2",
        kind="a",
        code="678",
        fallback_val="fb3",
        val="v3",
        num=20,
        flt=2.0,
        dec=Decimal("4.00"),
        uid=UUID_2,
        active=True,
    )
    s4 = SavSnapshot.objects.using(alias).create(
        run=r2,
        org=o3,
        stage="s2",
        kind="a",
        code=None,
        fallback_val="fb4",
        val="v4",
        num=30,
        flt=3.5,
        dec=Decimal("9.25"),
        uid=UUID_3,
        active=False,
    )

    SavObservation.objects.using(alias).create(snapshot=s1, note="hello_world", rank=1)
    SavObservation.objects.using(alias).create(snapshot=s3, note=None, rank=2)

    g1 = SavGroup.objects.using(alias).create(name="editors")
    g2 = SavGroup.objects.using(alias).create(name="viewers")
    u1 = SavMember.objects.using(alias).create(username="alice")
    u2 = SavMember.objects.using(alias).create(username="bob")
    u1.groups.add(g1)
    u2.groups.add(g2)

    p_view = SavPermission.objects.using(alias).create(codename="x")
    p_edit = SavPermission.objects.using(alias).create(codename="y")

    rule1 = SavObjectRule.objects.using(alias).create(
        group=g1, permission=p_view, content_type_id=1, object_pk=str(r1.pk)
    )
    rule2 = SavObjectRule.objects.using(alias).create(
        group=g1, permission=p_view, content_type_id=1, object_pk=str(g1.pk)
    )
    rule3 = SavObjectRule.objects.using(alias).create(
        group=g2, permission=p_edit, content_type_id=1, object_pk=str(r2.pk)
    )
    SavAuditLink.objects.using(alias).create(rule=rule2, label="audit1")
    SavAuditLink.objects.using(alias).create(rule=rule3, label="audit2")

    return {
        "orgs": (o1, o2, o3),
        "runs": (r1, r2, r3),
        "snaps": (s1, s2, s3, s4),
        "groups": (g1, g2),
        "users": (u1, u2),
        "perms": (p_view, p_edit),
        "rules": (rule1, rule2, rule3),
    }


def _drop_all(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cursor:
        for m in reversed(ALL_MODELS):
            tbl = m._meta.db_table
            if conn.vendor == "postgresql":
                cursor.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
            else:
                cursor.execute(f'DROP TABLE IF EXISTS "{tbl}"')
        m2m_tbl = SavMember._meta.get_field("groups").remote_field.through._meta.db_table
        if conn.vendor == "postgresql":
            cursor.execute(f'DROP TABLE IF EXISTS "{m2m_tbl}" CASCADE')
        else:
            cursor.execute(f'DROP TABLE IF EXISTS "{m2m_tbl}"')


@pytest.fixture(scope="module")
def seeded():
    data = {}
    for alias in ("default", "other"):
        with connections[alias].schema_editor() as ed:
            for m in ALL_MODELS:
                ed.create_model(m)
        data[alias] = _seed_db(alias)
    if "pg" in settings.DATABASES:
        _drop_all("pg")
        with connections["pg"].schema_editor() as ed:
            for m in ALL_MODELS:
                ed.create_model(m)
        data["pg"] = _seed_db("pg")
    yield data
    if "pg" in settings.DATABASES:
        _drop_all("pg")


def assert_equiv(fn, *, expect_fallbacks: int = 0, expect_native_min: int = 1):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock, f"Result mismatch: native={native!r} != stock={stock!r}"
    assert snap.fallback_executions == expect_fallbacks, (
        f"Expected {expect_fallbacks} fallbacks, got {snap}"
    )
    if expect_fallbacks == 0:
        assert snap.native_executions >= expect_native_min, f"Expected native execs, got {snap}"
    return native, snap


@pytest.mark.parametrize("alias", ["default", "pg"])
def test_reverse_m2m_prefetch_with_related_query_name(seeded, alias):
    if alias not in seeded:
        pytest.skip("PostgreSQL not reachable")

    def read():
        groups = list(SavGroup.objects.using(alias).prefetch_related("user_set"))
        with CaptureQueriesContext(connections[alias]) as reads:
            users = [[user.username for user in group.user_set.all()] for group in groups]
        return users, len(reads)

    result, _ = assert_equiv(read)
    assert result == ([["alice"], ["bob"]], 0)


class TestSubqueryUsingDb:
    def test_exists_in_and_scalar_subquery_same_db(self, seeded):
        for db in ("default", "other"):
            assert_equiv(
                lambda db=db: list(
                    SavRun.objects.using(db)
                    .filter(
                        Exists(
                            SavSnapshot.objects.using(db).filter(run_id=OuterRef("pk"))
                        )
                    )
                    .values_list("code", flat=True)
                )
            )
            assert_equiv(
                lambda db=db: list(
                    SavRun.objects.using(db)
                    .filter(
                        id__in=SavSnapshot.objects.using(db).values("run_id")
                    )
                    .values_list("code", flat=True)
                )
            )
            assert_equiv(
                lambda db=db: list(
                    SavRun.objects.using(db)
                    .annotate(
                        first_val=Subquery(
                            SavSnapshot.objects.using(db)
                            .filter(run_id=OuterRef("pk"), val__isnull=False)
                            .values("val")[:1]
                        )
                    )
                    .values("code", "first_val")
                )
            )

    def test_trailing_using_and_nested_subqueries_same_db(self, seeded):
        assert_equiv(
            lambda: list(
                SavRun.objects.filter(
                    Exists(
                        SavSnapshot.objects.using("other").filter(run_id=OuterRef("pk"))
                    )
                )
                .using("other")
                .values_list("code", flat=True)
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("other")
                .filter(
                    Exists(
                        SavSnapshot.objects.using("other").filter(
                            run_id=OuterRef("pk"),
                            id__in=SavObservation.objects.using("other").values("snapshot_id"),
                        )
                    )
                )
                .values_list("code", flat=True)
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .filter(
                    Exists(
                        SavSnapshot.objects.filter(
                            run_id=OuterRef("pk"),
                        ).filter(
                            Exists(
                                SavObservation.objects.using("default").filter(
                                    snapshot_id=OuterRef("pk")
                                )
                            )
                        )
                    )
                )
                .values_list("code", flat=True)
            )
        )

    @pytest.mark.parametrize("alias", ["default", "other"])
    def test_projected_union_preserves_subquery_aliases_from_later_branches(self, seeded, alias):
        def combined():
            runs = SavRun.objects.using("default").order_by()
            matches = SavSnapshot.objects.using(alias).filter(run_id=OuterRef("pk"))
            return (
                runs.filter(pk=0)
                .union(runs.filter(pk=-1), runs.filter(Exists(matches)))
                .values_list("code", flat=True)
                .order_by("code")[:2]
            )

        expected = list(combined())
        with stochelo.patch_django():
            qs = combined()
            assert qs._native_combinator_plan is not None
            assert qs._native_subquery_dbs == frozenset({alias})
            stochelo.reset_telemetry()
            assert list(qs) == expected
            assert stochelo.get_telemetry().fallback_executions == int(alias != "default")

    def test_terminals_combinators_and_order_by_with_using_subquery(self, seeded):
        assert_equiv(
            lambda: SavRun.objects.using("default")
            .filter(Exists(SavSnapshot.objects.using("default").filter(run_id=OuterRef("pk"))))
            .count()
        )
        assert_equiv(
            lambda: SavRun.objects.using("default")
            .filter(Exists(SavSnapshot.objects.using("default").filter(run_id=OuterRef("pk"))))
            .exists()
        )
        assert_equiv(
            lambda: SavRun.objects.using("default").aggregate(
                matched=Count(
                    "id",
                    filter=Q(
                        id__in=SavSnapshot.objects.using("default").values("run_id")
                    ),
                )
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .filter(Exists(SavSnapshot.objects.using("default").filter(run_id=OuterRef("pk"))))
                .values_list("code", flat=True)
                .iterator()
            )
        )
        assert_equiv(
            lambda: {
                k: v.code
                for k, v in SavRun.objects.using("default")
                .filter(Exists(SavSnapshot.objects.using("default").filter(run_id=OuterRef("pk"))))
                .in_bulk()
                .items()
            }
        )
        assert_equiv(
            lambda: sorted(
                SavRun.objects.using("default")
                .filter(Exists(SavSnapshot.objects.using("default").filter(run_id=OuterRef("pk"))))
                .order_by()
                .values_list("code", flat=True)
                .union(
                    SavRun.objects.using("default")
                    .order_by()
                    .values_list("code", flat=True)
                )
                .order_by()
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .order_by(
                    Subquery(
                        SavSnapshot.objects.using("default")
                        .filter(run_id=OuterRef("pk"))
                        .values("num")[:1]
                    ),
                    "id",
                )
                .values_list("code", flat=True)
            )
        )

    def test_update_and_delete_with_using_subquery(self, seeded):
        o1 = seeded["default"]["orgs"][0]
        item1 = SavLeafItem.objects.using("default").create(org=o1, name="u_a", counter=1)
        item2 = SavLeafItem.objects.using("default").create(org=None, name="u_b", counter=2)
        try:
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                updated = (
                    SavLeafItem.objects.using("default")
                    .filter(
                        Exists(
                            SavOrg.objects.using("default").filter(pk=OuterRef("org_id"))
                        )
                    )
                    .update(counter=10)
                )
                snap_upd = stochelo.get_telemetry()
            assert updated == 1
            assert snap_upd.fallback_executions == 0
            assert SavLeafItem.objects.using("default").get(pk=item1.pk).counter == 10
            assert SavLeafItem.objects.using("default").get(pk=item2.pk).counter == 2

            with stochelo.patch_django():
                stochelo.reset_telemetry()
                upd_subq = (
                    SavLeafItem.objects.using("default")
                    .filter(pk=item1.pk)
                    .update(
                        name=Subquery(
                            SavOrg.objects.using("default")
                            .filter(pk=OuterRef("org_id"))
                            .values("code")[:1]
                        )
                    )
                )
                snap_upd2 = stochelo.get_telemetry()
            assert upd_subq == 1
            assert snap_upd2.fallback_executions == 0
            assert SavLeafItem.objects.using("default").get(pk=item1.pk).name == "ORG1"

            with stochelo.patch_django():
                stochelo.reset_telemetry()
                deleted_count, _ = (
                    SavLeafItem.objects.using("default")
                    .filter(
                        Exists(
                            SavOrg.objects.using("default").filter(pk=OuterRef("org_id"))
                        )
                    )
                    .delete()
                )
                snap_del = stochelo.get_telemetry()
            assert deleted_count == 1
            assert snap_del.fallback_executions == 0
            assert not SavLeafItem.objects.using("default").filter(pk=item1.pk).exists()
        finally:
            SavLeafItem.objects.using("default").filter(pk__in=[item1.pk, item2.pk]).delete()

    def test_cross_db_subquery_falls_back_cleanly(self, seeded):
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(ValueError, match="different databases"):
                list(
                    SavRun.objects.using("default").filter(
                        id__in=SavSnapshot.objects.using("other").values("run_id")
                    )
                )
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 1
            assert snap.fallback_reasons.get("cross_db_subquery") == 1

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(ValueError, match="different databases"):
                list(
                    SavRun.objects.filter(
                        id__in=SavSnapshot.objects.using("other").values("run_id")
                    )
                )
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 1
            assert snap.fallback_reasons.get("cross_db_subquery") == 1

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(ValueError, match="different databases"):
                SavRun.objects.using("default").aggregate(
                    c=Count(
                        "id",
                        filter=Q(id__in=SavSnapshot.objects.using("other").values("run_id")),
                    )
                )
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 1
            assert snap.fallback_reasons.get("cross_db_subquery") == 1

        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .filter(Exists(SavSnapshot.objects.using("other").filter(run_id=OuterRef("pk"))))
                .values_list("code", flat=True)
            ),
            expect_fallbacks=1,
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("other")
                .filter(Exists(SavSnapshot.objects.using("other").filter(run_id=OuterRef("pk"))))
                .using("default")
                .values_list("code", flat=True)
            ),
            expect_fallbacks=1,
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .filter(
                    Exists(
                        SavSnapshot.objects.filter(run_id=OuterRef("pk")).filter(
                            Exists(
                                SavObservation.objects.using("other").filter(
                                    snapshot_id=OuterRef("pk")
                                )
                            )
                        )
                    )
                )
                .values_list("code", flat=True)
            ),
            expect_fallbacks=1,
        )
        assert_equiv(
            lambda: sorted(
                SavRun.objects.using("default")
                .filter(Exists(SavSnapshot.objects.using("other").filter(run_id=OuterRef("pk"))))
                .order_by()
                .values_list("code", flat=True)
                .union(
                    SavRun.objects.using("default")
                    .order_by()
                    .values_list("code", flat=True)
                )
                .order_by()
            ),
            expect_fallbacks=1,
        )


class TestPostAggValuesProjection:
    def test_standalone_values_and_values_list_after_agg(self, seeded):
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id").annotate(total=Count("id")).values("total"),
                key=lambda r: r["total"],
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values_list("total", flat=True)
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values_list("run_id", "total", named=True),
                key=lambda r: r.run_id,
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id", "stage")
                .annotate(total=Count("id"), num_sum=Sum("num"))
                .values("stage", "num_sum"),
                key=lambda r: (r["stage"], r["num_sum"] or -1),
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("run_id"),
                key=lambda r: r["run_id"],
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("org__code")
                .annotate(total=Count("id"))
                .values("total"),
                key=lambda r: r["total"],
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .filter(total__gt=1)
                .values("total")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("total")
                .filter(total__gt=1)
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .order_by("-total")
                .values("total")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("total")
                .order_by("-total")
            )
        )
        assert_equiv(
            lambda: SavSnapshot.objects.values("run_id")
            .annotate(total=Count("id"))
            .values("run_id", "total")
            .count()
        )
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            cnt = (
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("total")
                .count()
            )
            snap_cnt = stochelo.get_telemetry()
        assert cnt == 2
        assert snap_cnt.fallback_executions == 0
        assert_equiv(
            lambda: SavSnapshot.objects.values("run_id")
            .annotate(total=Count("id"))
            .values("total")
            .exists()
        )
        assert_equiv(
            lambda: sorted(
                SavRun.objects.annotate(total=Count("snapshots")).values("total"),
                key=lambda r: r["total"],
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.annotate(total=Count("snapshots"))
                .order_by("id")
                .values("code", "total")
            )
        )

    def test_correlated_aggregate_subquery(self, seeded):
        assert_equiv(
            lambda: list(
                SavRun.objects.annotate(
                    rev_count=Subquery(
                        SavSnapshot.objects.filter(
                            run_id=OuterRef("pk"), stage=OuterRef("stage")
                        )
                        .values("run_id")
                        .annotate(total=Count("id"))
                        .values("total"),
                        output_field=IntegerField(),
                    )
                ).values("code", "rev_count")
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .annotate(
                    rev_count=Coalesce(
                        Subquery(
                            SavSnapshot.objects.using("default")
                            .filter(run_id=OuterRef("pk"), stage=OuterRef("stage"))
                            .values("run_id")
                            .annotate(total=Count("id"))
                            .values("total"),
                            output_field=IntegerField(),
                        ),
                        Value(0),
                    ),
                    avg_num=Subquery(
                        SavSnapshot.objects.using("default")
                        .filter(run_id=OuterRef("pk"))
                        .values("run_id")
                        .annotate(avg_n=Avg("num"))
                        .values("avg_n")
                    ),
                    max_num=Subquery(
                        SavSnapshot.objects.using("default")
                        .filter(run_id=OuterRef("pk"))
                        .values("run_id")
                        .annotate(max_n=Max("num"))
                        .values("max_n")
                    ),
                )
                .values("code", "rev_count", "avg_num", "max_num")
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.annotate(
                    stage_hits=Subquery(
                        SavSnapshot.objects.filter(run_id=OuterRef("pk"))
                        .values("run_id")
                        .annotate(
                            total=Count("id", filter=Q(stage=OuterRef("stage")))
                        )
                        .values("total"),
                        output_field=IntegerField(),
                    )
                ).values("code", "stage_hits")
            )
        )

    def test_grouping_follows_selected_expressions(self, seeded):
        def grouped():
            return (
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .annotate(extra=F("id") + 1)
            )

        assert_equiv(lambda: grouped().count())
        assert_equiv(lambda: grouped().values("run_id", "total").count())
        assert_equiv(lambda: sorted(grouped().values_list("total", flat=True)))
        assert_equiv(lambda: list(grouped().order_by("extra").values("extra", "total")))

    def test_grouped_count_after_dropping_extra_column(self, seeded):
        def rows():
            grouped = SavSnapshot.objects.values("run_id").annotate(total=Count("id"))
            return grouped.values("total", "code").values("total")

        expected = len(list(rows()))
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            assert rows().count() == expected
            assert stochelo.get_telemetry().fallback_executions == 0

    def test_post_agg_new_columns_and_unsupported_projections(self, seeded):
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("code"),
                key=lambda r: r["code"] or "",
            ),
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values(),
                key=lambda r: r["id"],
            ),
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .order_by("-total", "run_id")
                .values("run_id")
            ),
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("total")
                .values("stage"),
                key=lambda r: r["stage"],
            ),
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.values("run_id")
                .annotate(total=Count("id"))
                .values("total")
                .annotate(s=Sum("num"))
            ),
            expect_fallbacks=1,
        )
        assert_equiv(
            lambda: SavRun.objects.annotate(
                rev_count=Subquery(
                    SavSnapshot.objects.filter(run_id=OuterRef("pk"))
                    .values("run_id")
                    .annotate(total=Count("id"))
                    .values("total"),
                    output_field=IntegerField(),
                )
            )
            .values("pk", "rev_count")
            .aggregate(total_revs=Sum("rev_count")),
            expect_fallbacks=1,
        )


class TestConcatCaseCountFilterAndMultiValuedExpr:
    def test_mixed_type_concat(self, seeded):
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    k=Concat(
                        Cast("org__uid", CharField()),
                        Value(":"),
                        F("stage"),
                        output_field=CharField(),
                    )
                ).values("id", "k")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    k=Concat(Cast("org__uid", CharField()), Value(":"), F("stage"))
                ).values("id", "k")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    k=Concat(
                        Value("prefix:"),
                        F("num"),
                        Value("|"),
                        F("uid"),
                        Value("|"),
                        F("flt"),
                        Value("|"),
                        F("dec"),
                        Value("|"),
                        F("active"),
                        output_field=CharField(),
                    )
                ).values("id", "k")
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.annotate(
                    k=Concat(
                        Value("run:"),
                        F("code"),
                        Value("="),
                        Subquery(
                            SavSnapshot.objects.filter(run_id=OuterRef("pk"))
                            .values("run_id")
                            .annotate(total=Count("id"))
                            .values("total")
                        ),
                        output_field=CharField(),
                    )
                ).values("id", "k")
            )
        )
        with stochelo.patch_django():
            with pytest.raises(FieldError):
                list(
                    SavSnapshot.objects.annotate(
                        k=Concat(Value("prefix:"), F("num"))
                    ).values("id", "k")
                )

    def test_case_when_regex_subquery_coalesce_and_annotated_aliases(self, seeded):
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    v=Case(
                        When(
                            kind="a",
                            code__regex=r"^[0-9]+$",
                            then=Coalesce(
                                Subquery(
                                    SavObservation.objects.filter(
                                        snapshot_id=OuterRef("pk")
                                    ).values("note")[:1]
                                ),
                                Value(""),
                            ),
                        ),
                        default=F("fallback_val"),
                        output_field=CharField(),
                    )
                ).values("id", "v")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    v=Case(
                        When(
                            org__code__iregex=r"^org[0-9]+$",
                            then=Concat(
                                Cast("id", CharField()),
                                Value(":"),
                                Replace(
                                    Coalesce(
                                        Subquery(
                                            SavObservation.objects.filter(
                                                snapshot_id=OuterRef("pk")
                                            ).values("note")[:1]
                                        ),
                                        Value("none"),
                                    ),
                                    Value("_"),
                                    Value("-"),
                                ),
                                output_field=CharField(),
                            ),
                        ),
                        default=Coalesce(Cast("num", CharField()), Value("missing")),
                        output_field=CharField(),
                    )
                ).values("id", "v")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    tag=Case(
                        When(kind="a", then=Value("x")),
                        default=Value("y"),
                        output_field=CharField(),
                    )
                )
                .annotate(
                    tag2=Case(
                        When(tag="x", then=Value("hit")),
                        default=Value("miss"),
                        output_field=CharField(),
                    )
                )
                .filter(tag="x")
                .values("id", "tag", "tag2")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(
                    first_note=Subquery(
                        SavObservation.objects.filter(snapshot_id=OuterRef("pk")).values(
                            "note"
                        )[:1]
                    ),
                    has_obs=Exists(
                        SavObservation.objects.filter(snapshot_id=OuterRef("pk"))
                    ),
                )
                .annotate(
                    summary=Case(
                        When(first_note="hello_world", then=Value("greeting")),
                        When(has_obs=True, then=Value("present")),
                        default=Value("empty"),
                        output_field=CharField(),
                    )
                )
                .filter(has_obs=True)
                .values("id", "summary")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(lbl=F("code"))
                .annotate(
                    kind_lbl=Case(
                        When(lbl__regex=r"^[0-9]+$", then=Value("digits")),
                        default=Value("other"),
                        output_field=CharField(),
                    )
                )
                .filter(lbl__regex=r"^[0-9]+$")
                .values("id", "kind_lbl")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(st=F("stage"))
                .exclude(st__regex=r"^s1$")
                .values("id", "st")
            )
        )
        assert_equiv(
            lambda: list(
                SavSnapshot.objects.annotate(lbl=F("code"))
                .exclude(lbl__regex=r"^[0-9]+$")
                .values("id", "lbl")
            ),
        )

    def test_count_filter_with_annotated_exists_and_negated_in(self, seeded):
        assert_equiv(
            lambda: SavSnapshot.objects.annotate(
                has_obs=Exists(SavObservation.objects.filter(snapshot_id=OuterRef("pk")))
            ).aggregate(
                c=Count(
                    "num",
                    distinct=True,
                    filter=Q(has_obs=True)
                    | Q(num__isnull=True)
                    | ~Q(org__status__in=["a", "b"]),
                )
            )
        )
        assert_equiv(
            lambda: SavSnapshot.objects.alias(
                has_obs=Exists(SavObservation.objects.filter(snapshot_id=OuterRef("pk")))
            ).aggregate(
                c=Count(
                    "num",
                    distinct=True,
                    filter=Q(has_obs=True)
                    | Q(num__isnull=True)
                    | ~Q(org__status__in=["a", "b"]),
                )
            )
        )
        assert_equiv(
            lambda: sorted(
                SavSnapshot.objects.annotate(
                    has_obs=Exists(
                        SavObservation.objects.filter(snapshot_id=OuterRef("pk"))
                    )
                )
                .values("kind")
                .annotate(
                    c=Count(
                        "num",
                        distinct=True,
                        filter=Q(has_obs=True)
                        | Q(num__isnull=True)
                        | ~Q(org__status__in=["a", "b"]),
                    )
                ),
                key=lambda r: r["kind"],
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.annotate(
                    has_snap=Exists(
                        SavSnapshot.objects.filter(run_id=OuterRef("pk"))
                    )
                )
                .annotate(
                    c=Count(
                        "snapshots",
                        distinct=True,
                        filter=Q(has_snap=True) | ~Q(org__status__in=["a", "b"]),
                    )
                )
                .values("code", "has_snap", "c")
            )
        )
        with stochelo.patch_django():
            with pytest.raises(FieldError):
                SavSnapshot.objects.alias(x=F("num") + 1).aggregate(s=Sum("x"))

    def test_multi_valued_join_with_expression_comparison(self, seeded):
        u1 = seeded["default"]["users"][0]
        assert_equiv(
            lambda: list(
                SavObjectRule.objects.filter(
                    group__user=u1,
                    content_type_id=1,
                    permission__codename="x",
                    object_pk=Cast("group_id", CharField()),
                ).values_list("id", flat=True)
            )
        )
        assert_equiv(
            lambda: list(
                SavRun.objects.using("default")
                .filter(
                    Exists(
                        SavObjectRule.objects.using("default").filter(
                            group__user=u1,
                            content_type_id=1,
                            permission__codename="x",
                            object_pk=Cast(OuterRef("pk"), CharField()),
                        )
                    )
                )
                .values_list("code", flat=True)
            )
        )
        assert_equiv(
            lambda: list(
                SavAuditLink.objects.filter(
                    rule__group__user=u1,
                    rule__permission__codename="x",
                    rule__object_pk=Cast("rule__group_id", CharField()),
                ).values_list("label", flat=True)
            )
        )
        assert_equiv(
            lambda: list(
                SavObjectRule.objects.filter(
                    group__user=u1,
                    object_pk=Cast("group__user__id", CharField()),
                ).values_list("id", flat=True)
            ),
            expect_fallbacks=1,
        )


@pytest.mark.skipif("pg" not in settings.DATABASES, reason="PostgreSQL not reachable")
class TestPostgresEquivalenceSav:
    def test_pg_all_sav_patterns_zero_fallbacks(self, seeded):
        u1 = seeded["pg"]["users"][0]

        assert_equiv(
            lambda: list(
                SavRun.objects.using("pg")
                .filter(
                    Exists(
                        SavSnapshot.objects.using("pg").filter(run_id=OuterRef("pk"))
                    )
                )
                .annotate(
                    rev_count=Coalesce(
                        Subquery(
                            SavSnapshot.objects.using("pg")
                            .filter(run_id=OuterRef("pk"), stage=OuterRef("stage"))
                            .values("run_id")
                            .annotate(total=Count("id"))
                            .values("total"),
                            output_field=IntegerField(),
                        ),
                        Value(0),
                    ),
                    avg_num=Subquery(
                        SavSnapshot.objects.using("pg")
                        .filter(run_id=OuterRef("pk"))
                        .values("run_id")
                        .annotate(avg_n=Avg("num"))
                        .values("avg_n")
                    ),
                )
                .values("code", "rev_count", "avg_num")
            )
        )

        assert_equiv(
            lambda: list(
                SavSnapshot.objects.using("pg")
                .annotate(
                    k=Concat(
                        Cast("org__uid", CharField()),
                        Value(":"),
                        F("num"),
                        Value("|"),
                        F("flt"),
                        Value("|"),
                        F("dec"),
                        Value("|"),
                        F("uid"),
                        Value("|"),
                        F("active"),
                        output_field=CharField(),
                    ),
                    v=Case(
                        When(
                            kind="a",
                            code__regex=r"^[0-9]+$",
                            then=Coalesce(
                                Subquery(
                                    SavObservation.objects.using("pg")
                                    .filter(snapshot_id=OuterRef("pk"))
                                    .values("note")[:1]
                                ),
                                Value(""),
                            ),
                        ),
                        default=F("fallback_val"),
                        output_field=CharField(),
                    ),
                )
                .values("id", "k", "v")
            )
        )

        assert_equiv(
            lambda: SavSnapshot.objects.using("pg")
            .annotate(
                has_obs=Exists(
                    SavObservation.objects.using("pg").filter(snapshot_id=OuterRef("pk"))
                )
            )
            .aggregate(
                c=Count(
                    "num",
                    distinct=True,
                    filter=Q(has_obs=True)
                    | Q(num__isnull=True)
                    | ~Q(org__status__in=["a", "b"]),
                )
            )
        )

        assert_equiv(
            lambda: list(
                SavRun.objects.using("pg")
                .filter(
                    Exists(
                        SavObjectRule.objects.using("pg").filter(
                            group__user=u1,
                            content_type_id=1,
                            permission__codename="x",
                            object_pk=Cast(OuterRef("pk"), CharField()),
                        )
                    )
                )
                .values_list("code", flat=True)
            )
        )

        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(ValueError, match="different databases"):
                list(
                    SavRun.objects.using("pg").filter(
                        id__in=SavSnapshot.objects.using("default").values("run_id")
                    )
                )
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 1
            assert snap.fallback_reasons.get("cross_db_subquery") == 1
