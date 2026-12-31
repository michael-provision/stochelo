import datetime
from decimal import Decimal
import os
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-fast-filter-ext-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import connection, connections, models
from django.db.models import Avg, Count, Exists, F, OuterRef, Q, Sum, Value, Window
from django.db.models.functions import Concat, RowNumber
import psycopg
import pytest

import stochelo
import stochelo.bridge as sb
import stochelo.patch as sp
from stochelo.schema import get_native_schema, get_rust_schema_meta


class W12Org(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)
    score = models.IntegerField(null=True)
    active = models.BooleanField(default=True)
    uid = models.UUIDField(default=uuid.uuid4)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_org"
        ordering = ["id"]


class W12Team(models.Model):
    org = models.ForeignKey(W12Org, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=64)
    budget = models.IntegerField(null=True)
    cap = models.IntegerField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_team"
        ordering = ["id"]


class W12Role(models.Model):
    name = models.CharField(max_length=32, unique=True)
    level = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_role"
        ordering = ["id"]


class W12Member(models.Model):
    team = models.ForeignKey(
        W12Team, null=True, on_delete=models.SET_NULL, related_name="members"
    )
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    roles = models.ManyToManyField(
        W12Role, through="W12Membership", related_name="members"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_member"
        ordering = ["id"]


class W12Membership(models.Model):
    member = models.ForeignKey(
        W12Member, on_delete=models.CASCADE, related_name="memberships"
    )
    role = models.ForeignKey(
        W12Role, on_delete=models.CASCADE, related_name="memberships"
    )
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_membership"
        ordering = ["id"]


class W12Profile(models.Model):
    member = models.OneToOneField(
        W12Member, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_profile"
        ordering = ["id"]


class W12Category(models.Model):
    name = models.CharField(max_length=64)
    parent = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="children"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_category"
        ordering = ["id"]


class W12Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_tag"
        ordering = ["id"]


class W12Item(models.Model):
    org = models.ForeignKey(W12Org, on_delete=models.CASCADE, related_name="items")
    org_by_code = models.ForeignKey(
        W12Org,
        to_field="code",
        null=True,
        on_delete=models.SET_NULL,
        related_name="coded_items",
    )
    category = models.ForeignKey(
        W12Category, null=True, on_delete=models.SET_NULL, related_name="items"
    )
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    score = models.IntegerField(null=True)
    limit = models.IntegerField(null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    created_at = models.DateTimeField(null=True)
    uid = models.UUIDField(null=True)
    tags = models.ManyToManyField(W12Tag, related_name="items")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_item"
        ordering = ["id"]


class W12Event(models.Model):
    org = models.ForeignKey(W12Org, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=32)
    weight = models.IntegerField(default=1)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w12_event"
        ordering = ["id"]


_ALL_MODELS = [
    W12Org,
    W12Team,
    W12Role,
    W12Member,
    W12Membership,
    W12Profile,
    W12Category,
    W12Tag,
    W12Item,
    W12Event,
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
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _unregister_alias(alias: str) -> None:
    try:
        conn = getattr(connections._connections, alias, None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    settings.DATABASES.pop(alias, None)
    connections.databases.pop(alias, None)


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="module", autouse=True)
def _setup_sqlite_tables():
    with connection.schema_editor() as ed:
        for m in _ALL_MODELS:
            ed.create_model(m)
    yield


def _clear_tables(alias: str = "default") -> None:
    for m in reversed(_ALL_MODELS):
        m.objects.using(alias).all().delete()


def _seed_dataset(alias: str = "default") -> dict:
    _clear_tables(alias)
    u_o1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
    u_o2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
    u_o3 = uuid.UUID("33333333-3333-4333-8333-333333333333")
    u_i1 = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    u_i2 = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    o1 = W12Org.objects.using(alias).create(
        name="Alpha Org", code="org-1", score=10, active=True, uid=u_o1
    )
    o2 = W12Org.objects.using(alias).create(
        name="Beta Org", code="org-2", score=25, active=True, uid=u_o2
    )
    o3 = W12Org.objects.using(alias).create(
        name="Gamma Org", code="org-3", score=None, active=False, uid=u_o3
    )

    tm1 = W12Team.objects.using(alias).create(org=o1, name="Core", budget=100, cap=100)
    tm2 = W12Team.objects.using(alias).create(org=o1, name="Data", budget=50, cap=80)
    tm3 = W12Team.objects.using(alias).create(org=o2, name="Ops", budget=None, cap=40)

    r_admin = W12Role.objects.using(alias).create(name="admin", level=3)
    r_editor = W12Role.objects.using(alias).create(name="editor", level=2)
    r_viewer = W12Role.objects.using(alias).create(name="viewer", level=1)

    m1 = W12Member.objects.using(alias).create(team=tm1, name="Alice", active=True)
    m2 = W12Member.objects.using(alias).create(team=tm2, name="Bob", active=True)
    m3 = W12Member.objects.using(alias).create(team=tm3, name="Carol", active=False)
    m4 = W12Member.objects.using(alias).create(team=None, name="Dave", active=True)

    W12Membership.objects.using(alias).create(member=m1, role=r_admin, active=True)
    W12Membership.objects.using(alias).create(member=m1, role=r_editor, active=False)
    W12Membership.objects.using(alias).create(member=m2, role=r_editor, active=True)
    W12Membership.objects.using(alias).create(member=m3, role=r_viewer, active=True)

    p1 = W12Profile.objects.using(alias).create(member=m1, bio="lead")
    p2 = W12Profile.objects.using(alias).create(member=m2, bio="analyst")

    c_root = W12Category.objects.using(alias).create(name="Root", parent=None)
    c_mid = W12Category.objects.using(alias).create(name="Mid", parent=c_root)
    c_leaf = W12Category.objects.using(alias).create(name="Leaf", parent=c_mid)

    t1 = W12Tag.objects.using(alias).create(name="alpha")
    t2 = W12Tag.objects.using(alias).create(name="beta")
    t3 = W12Tag.objects.using(alias).create(name="gamma")

    dt1 = datetime.datetime(2026, 1, 10, 9, 0, tzinfo=datetime.timezone.utc)
    dt2 = datetime.datetime(2026, 2, 15, 12, 0, tzinfo=datetime.timezone.utc)
    dt3 = datetime.datetime(2026, 3, 20, 18, 0, tzinfo=datetime.timezone.utc)

    i1 = W12Item.objects.using(alias).create(
        org=o1,
        org_by_code=o1,
        category=c_leaf,
        name="ItemOne",
        active=True,
        score=10,
        limit=10,
        price=Decimal("10.50"),
        created_at=dt1,
        uid=u_i1,
    )
    i2 = W12Item.objects.using(alias).create(
        org=o1,
        org_by_code=o1,
        category=c_mid,
        name="ItemTwo",
        active=True,
        score=20,
        limit=15,
        price=Decimal("20.00"),
        created_at=dt2,
        uid=u_i2,
    )
    i3 = W12Item.objects.using(alias).create(
        org=o2,
        org_by_code=o2,
        category=c_root,
        name="ItemThree",
        active=False,
        score=25,
        limit=30,
        price=Decimal("30.00"),
        created_at=dt3,
        uid=None,
    )
    i4 = W12Item.objects.using(alias).create(
        org=o2,
        org_by_code=None,
        category=None,
        name="ItemFour",
        active=True,
        score=None,
        limit=25,
        price=None,
        created_at=None,
        uid=u_i1,
    )
    i5 = W12Item.objects.using(alias).create(
        org=o3,
        org_by_code=o3,
        category=None,
        name="ItemFive",
        active=False,
        score=15,
        limit=None,
        price=Decimal("5.00"),
        created_at=dt1,
        uid=u_i2,
    )
    i1.tags.add(t1, t2)
    i2.tags.add(t1)
    i3.tags.add(t2, t3)

    e1 = W12Event.objects.using(alias).create(org=o1, kind="deploy", weight=5)
    e2 = W12Event.objects.using(alias).create(org=o2, kind="alert", weight=10)

    return {
        "orgs": [o1, o2, o3],
        "teams": [tm1, tm2, tm3],
        "roles": [r_admin, r_editor, r_viewer],
        "members": [m1, m2, m3, m4],
        "profiles": [p1, p2],
        "cats": [c_root, c_mid, c_leaf],
        "tags": [t1, t2, t3],
        "items": [i1, i2, i3, i4, i5],
        "events": [e1, e2],
        "dts": [dt1, dt2, dt3],
        "uids": [u_o1, u_o2, u_i1, u_i2],
    }


def _assert_parity(
    eval_fn,
    alias: str = "default",
    *,
    stock_alias: str | None = None,
    require_native: bool = True,
    require_wire: bool = False,
):
    s_alias = stock_alias or alias
    stock = eval_fn(s_alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        native = eval_fn(alias)
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
    assert native == stock
    if require_native:
        assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"
        assert snap.native_executions >= 1
    if require_wire:
        assert wsnap.direct_wire_executions >= 1, f"Expected direct wire execution: {wsnap}"
    return native


def _build_fast_path_cases(data: dict):
    o1, o2, _o3 = data["orgs"]
    tm1, tm2, _tm3 = data["teams"]
    r_admin, r_editor, _r_viewer = data["roles"]
    m1, m2, _m3, _m4 = data["members"]
    p1, _p2 = data["profiles"]
    t1, t2, t3 = data["tags"]
    i1, i2, _i3, _i4, _i5 = data["items"]
    dt1, dt2, _dt3 = data["dts"]
    u_o1, u_o2, u_i1, _u_i2 = data["uids"]

    return [
        # 1. Reverse FK & Reverse O2O (single-hop, multi-hop, exact obj, in, isnull, OR)
        lambda a: list(W12Org.objects.using(a).filter(teams__name="Core").values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams=tm1).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__in=[tm1, tm2]).distinct().values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__isnull=True).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__isnull=False).distinct().values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(Q(teams__name="Ops") | Q(name="Gamma Org")).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__members__name="Alice").values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__members=m2).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__members__roles__name="admin").values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).filter(profile=p1).values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).filter(profile__bio="analyst").values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).filter(profile__isnull=True).values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).exclude(profile__isnull=True).values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).exclude(profile__bio="lead").values_list("name", flat=True)),
        # 2. M2M (forward, reverse, explicit through, multi-hop, exact, in, isnull)
        lambda a: list(W12Item.objects.using(a).filter(tags__name="alpha").values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags=t2).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags__in=[t1, t3]).distinct().values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags__in=[]).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags__isnull=True).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags__isnull=False).distinct().values_list("name", flat=True)),
        lambda a: list(W12Tag.objects.using(a).filter(items__name="ItemOne").values_list("name", flat=True)),
        lambda a: list(W12Tag.objects.using(a).filter(items__category__parent__name="Mid").values_list("name", flat=True)),
        lambda a: list(W12Role.objects.using(a).filter(members__name="Alice").values_list("name", flat=True)),
        lambda a: list(W12Role.objects.using(a).filter(members__team__org__name="Alpha Org").distinct().values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).filter(roles=r_admin).values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).filter(roles__in=[r_admin, r_editor]).distinct().values_list("name", flat=True)),
        # 3. Disjoint chained MV filters
        lambda a: list(W12Org.objects.using(a).filter(teams__name="Core").filter(events__kind="deploy").values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(items__tags__name="alpha").filter(events__weight__gte=5).distinct().values_list("name", flat=True)),
        # 4. QuerySet in __in (model qs, values, values_list, distinct, sliced, to_field, reverse/M2M, empty, negated, opaque params)
        lambda a: list(W12Item.objects.using(a).filter(org__in=W12Org.objects.using(a).filter(active=True)).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(org_by_code__in=W12Org.objects.using(a).filter(active=True)).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(id__in=W12Item.objects.using(a).filter(score__gte=20).values("id")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(org_id__in=W12Org.objects.using(a).filter(active=True).values_list("id", flat=True).distinct()).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(id__in=W12Item.objects.using(a).filter(active=True).order_by("id")[:2]).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(tags__in=W12Tag.objects.using(a).filter(name__in=["alpha", "gamma"])).distinct().values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(teams__in=W12Team.objects.using(a).filter(budget__gte=50)).distinct().values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(id__in=W12Item.objects.using(a).none()).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(id__in=W12Item.objects.using(a).none()).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(score__in=W12Item.objects.using(a).filter(score=10).values("score")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(score__in=W12Item.objects.using(a).filter(Q(score=10) | Q(score__isnull=True)).values("score")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(uid=u_i1, org_id__in=W12Org.objects.using(a).filter(uid=u_o1).values("id")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(id__in=W12Item.objects.using(a).filter(created_at__gte=dt2).values("id"), created_at__gte=dt1).values_list("name", flat=True)),
        # 5. Exists(qs) and ~Exists(qs) (uncorrelated, correlated with OuterRef, inside Q trees, empty, exclude, M2M OuterRef, opaque params)
        lambda a: list(W12Org.objects.using(a).filter(Exists(W12Event.objects.using(a).filter(kind="deploy"))).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(~Exists(W12Event.objects.using(a).filter(kind="missing"))).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(Exists(W12Item.objects.using(a).filter(org_id=OuterRef("pk"), active=True))).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(~Exists(W12Item.objects.using(a).filter(org_id=OuterRef("pk"), active=True))).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).exclude(Exists(W12Item.objects.using(a).filter(org_id=OuterRef("pk"), score__gte=20))).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(Q(Exists(W12Team.objects.using(a).filter(org_id=OuterRef("pk"), name="Core"))) | Q(active=False)).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(Exists(W12Item.objects.using(a).filter(org_id=OuterRef("pk")).filter(created_at__gte=dt2)), uid__in=[u_o1, u_o2]).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(Exists(W12Item.objects.using(a).none())).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).filter(~Exists(W12Item.objects.using(a).none())).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).exclude(Exists(W12Item.objects.using(a).none())).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(Exists(W12Tag.objects.using(a).filter(items=OuterRef("pk"), name="beta"))).values_list("name", flat=True)),
        lambda a: list(
            W12Member.objects.using(a)
            .annotate(found=Exists(W12Org.objects.using(a).filter(code=OuterRef("team__org__code"), score__gte=20)))
            .order_by("pk")
            .values_list("name", "found")
        ),
        # 6. Simple F("col") and F("fk__col") (positive + negated 3VL null-guard checks)
        lambda a: list(W12Item.objects.using(a).filter(score=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(score__gt=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(score__gte=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(score__lt=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(score__lte=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(score=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(score__gt=F("limit")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(score=F("org__score")).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(score=F("org__score")).values_list("name", flat=True)),
        lambda a: list(W12Team.objects.using(a).filter(budget__lte=F("cap")).values_list("name", flat=True)),
        lambda a: list(W12Team.objects.using(a).exclude(budget=F("cap")).values_list("name", flat=True)),
        # 7. Deferred filters via RelatedManager & ManyRelatedManager (including sticky chains)
        lambda a: list(W12Org.objects.using(a).get(pk=o1.pk).teams.all().values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).get(pk=o1.pk).teams.filter(budget__gte=60).values_list("name", flat=True)),
        lambda a: W12Org.objects.using(a).get(pk=o1.pk).teams.filter(name="Core").count(),
        lambda a: list(W12Item.objects.using(a).get(pk=i1.pk).tags.all().values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).get(pk=i1.pk).tags.filter(name="alpha").values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).get(pk=i1.pk).tags.filter(name__startswith="b").filter(id__gt=0).values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).get(pk=m1.pk).roles.all().values_list("name", flat=True)),
        lambda a: list(W12Member.objects.using(a).get(pk=m1.pk).roles.filter(level__gte=2).values_list("name", flat=True)),
        # 8. Annotated querysets filtering on regular model fields (NOT the annotation)
        lambda a: list(W12Item.objects.using(a).annotate(doubled=F("score") * 2).filter(active=True).values_list("name", "doubled")),
        lambda a: list(W12Item.objects.using(a).annotate(doubled=F("score") * 2).filter(tags__name="alpha").values_list("name", "doubled")),
        lambda a: list(W12Item.objects.using(a).annotate(doubled=F("score") * 2).filter(score__lt=F("limit")).values_list("name", "doubled")),
        # 9. Filtered aggregates (Count, Sum, Avg with Q filters compiled via compile_q_filter_fast)
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q(items__active=True))).order_by("id").values_list("name", "c")),
        lambda a: list(W12Org.objects.using(a).annotate(s=Sum("items__score", filter=Q(items__active=True) & Q(items__score__gte=10))).order_by("id").values_list("name", "s")),
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=~Q(items__active=False))).order_by("id").values_list("name", "c")),
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q(items__score=F("score")))).order_by("id").values_list("name", "c")),
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q(items__tags__name="alpha"))).order_by("id").values_list("name", "c")),
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q())).order_by("id").values_list("name", "c")),
        lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q(items__id__in=[]))).order_by("id").values_list("name", "c")),
        lambda a: W12Item.objects.using(a).aggregate(
            active_cnt=Count("id", filter=Q(active=True)),
            high_sum=Sum("score", filter=Q(score__gte=15)),
            avg_ok=Avg("score", filter=Q(score__lt=F("limit"))),
        ),
    ]


def test_historical_filter_metadata_is_collectible():
    import gc
    import weakref

    from django.db.migrations.state import ModelState, StateApps

    from stochelo.query_proxy import is_tracked_query

    def filter_models():
        node = ModelState("history", "Node", [
            ("id", models.AutoField(primary_key=True)),
            ("name", models.CharField(max_length=40)),
            ("parent", models.ForeignKey("self", models.CASCADE, null=True, related_name="children")),
            ("links", models.ManyToManyField("self", symmetrical=False)),
        ])
        apps = StateApps(set(), {("history", "node"): node})
        model = apps.get_model("history", "Node")
        through = model.links.through
        filters = {"parent__name": "a", "children__name": "b", "links__name": "c"}
        qs = model.objects.filter(**filters)
        assert qs._native_plan is not None
        meta = get_rust_schema_meta(get_native_schema(model))
        gc.collect()
        assert get_rust_schema_meta(get_native_schema(model)) is meta
        assert model.objects.filter(**filters).query.sql_with_params() == qs.query.sql_with_params()
        assert is_tracked_query(qs.query)
        model.cached_queryset = qs
        return weakref.ref(model), weakref.ref(through), weakref.ref(apps), weakref.ref(qs)

    with stochelo.patch_django():
        references = filter_models()
        gc.collect()
        assert all(ref() is None for ref in references)


def test_fast_filter_direct_contract_and_staleness():
    data = _seed_dataset("default")
    o1 = data["orgs"][0]
    tm1 = data["teams"][0]
    t1 = data["tags"][0]

    with stochelo.patch_django():
        org_schema = get_native_schema(W12Org)
        org_rm = get_rust_schema_meta(org_schema)
        item_schema = get_native_schema(W12Item)
        item_rm = get_rust_schema_meta(item_schema)
        member_schema = get_native_schema(W12Member)
        member_rm = get_rust_schema_meta(member_schema)

        assert org_rm.reverse_fk_count() >= 3
        assert item_rm.m2m_rel_count() == 1
        assert member_rm.m2m_rel_count() == 1
        assert member_rm.reverse_fk_count() >= 2
        assert not org_rm.is_stale()

        # Verify reverse-FK MV entries + overlap rejection directly on apply_filter_fast.
        base_org_plan = W12Org.objects.all()._native_plan
        r1 = base_org_plan.apply_filter_fast(
            org_rm, (), {"teams": tm1}, False, sp._FAST_FILTER_TYPES, None, None
        )
        assert r1 is not None and r1[0] is not None and r1[1] is not None and r1[2] is not None
        mv_teams = r1[2]
        assert len(mv_teams) == 1
        # Same MV relation in a second filter must return None (fallback to split alias).
        r_overlap = r1[0].apply_filter_fast(
            org_rm, (), {"teams__name": "Data"}, False, sp._FAST_FILTER_TYPES, None, mv_teams
        )
        assert r_overlap is None
        # Disjoint MV relation (events) succeeds!
        r_disjoint = r1[0].apply_filter_fast(
            org_rm, (), {"events__kind": "deploy"}, False, sp._FAST_FILTER_TYPES, None, mv_teams
        )
        assert r_disjoint is not None and r_disjoint[0] is not None and r_disjoint[2] is not None
        # Negated MV returns None (fallback to antijoin).
        assert base_org_plan.apply_filter_fast(
            org_rm, (), {"teams__name": "Core"}, True, sp._FAST_FILTER_TYPES, None, None
        ) is None
        assert base_org_plan.apply_filter_fast(
            org_rm, (~Q(teams__name="Core"),), {}, False, sp._FAST_FILTER_TYPES, None, None
        ) is None

        # Structural signature collision: M2M `roles` (through W12Membership) vs reverse-FK `memberships`.
        base_m_plan = W12Member.objects.all()._native_plan
        rm_roles = base_m_plan.apply_filter_fast(
            member_rm, (), {"roles__name": "admin"}, False, sp._FAST_FILTER_TYPES, None, None
        )
        assert rm_roles is not None and rm_roles[2] is not None
        assert rm_roles[0].apply_filter_fast(
            member_rm, (), {"memberships__active": False}, False, sp._FAST_FILTER_TYPES, None, rm_roles[2]
        ) is None

        # OuterRef marks has_outer_ref = True.
        base_item_plan = W12Item.objects.all()._native_plan
        r_outer = base_item_plan.apply_filter_fast(
            item_rm, (), {"org_id": OuterRef("pk")}, False, sp._FAST_FILTER_TYPES, None, None
        )
        assert r_outer is not None and r_outer[0] is not None and r_outer[4] is True
        r_nested = base_item_plan.apply_filter_fast(
            item_rm, (), {"org_id": OuterRef(OuterRef("pk"))}, False, sp._FAST_FILTER_TYPES, None, None
        )
        assert r_nested is not None and r_nested[4] is True
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"org_id": OuterRef(OuterRef(OuterRef("pk")))}, False, sp._FAST_FILTER_TYPES
        ) is None

        # Shadowed annotation triggers fallback, unshadowed field succeeds.
        ann_dict = {"doubled": object()}
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"doubled__gt": 10}, False, sp._FAST_FILTER_TYPES, ann_dict, None
        ) is None
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"score": F("doubled")}, False, sp._FAST_FILTER_TYPES, ann_dict, None
        ) is None
        r_ok_ann = base_item_plan.apply_filter_fast(
            item_rm, (), {"active": True}, False, sp._FAST_FILTER_TYPES, ann_dict, None
        )
        assert r_ok_ann is not None and r_ok_ann[0] is not None

        # Invalid relation types / unsaved model fall back cleanly.
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"tags": o1}, False, sp._FAST_FILTER_TYPES, None, None
        ) is None
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"tags": W12Tag(name="unsaved")}, False, sp._FAST_FILTER_TYPES, None, None
        ) is None
        assert base_item_plan.apply_filter_fast(
            item_rm, (), {"tags": t1}, False, sp._FAST_FILTER_TYPES, None, None
        ) is not None

        # Dynamic relation cache expiry marks RustSchemaMeta stale and rebuilds cleanly.
        W12Org._meta._expire_cache()
        assert org_rm.is_stale()
        org_rm2 = get_rust_schema_meta(org_schema)
        assert org_rm2 is not org_rm
        assert not org_rm2.is_stale()


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("positional", [False, True])
def test_nested_in_freezes_reference_when_parent_filter_is_built(grouped, positional):
    _seed_dataset()

    def query(alias):
        key = OuterRef("pk")
        ref = OuterRef(key)
        members = W12Member.objects.using(alias)
        members = members.filter(Q(pk=ref)) if positional else members.filter(pk=ref)
        ids = members.values("roles")
        if grouped:
            ids = ids.annotate(n=Count("pk")).filter(n__gte=1).values("roles")
        key.name = "member_id"
        roles = W12Role.objects.using(alias).filter(pk__in=ids, name="admin")
        key.name = "role_id"
        matches = W12Membership.objects.using(alias).filter(Exists(roles)).order_by("pk")
        return list(matches.values_list("member__name", flat=True))

    assert query("default") == ["Alice", "Alice"]
    _assert_parity(query)


@pytest.mark.parametrize("name", ["member_id", "member__pk"])
def test_nested_in_resolves_at_grandparent(name, monkeypatch):
    _seed_dataset()

    def query():
        members = W12Member.objects.filter(pk=OuterRef(OuterRef(name)), active=True)
        roles = W12Role.objects.filter(Q(level=4) | Q(pk__in=members.values("roles")))
        match = Exists(roles.filter(name="admin"))
        return W12Membership.objects.annotate(matched=match).order_by("pk").values_list("matched", flat=True)

    expected = list(query())
    assert expected == [True, True, False, False]
    with stochelo.patch_django():
        with monkeypatch.context() as guard:
            guard.setattr(sp, "_validated_outer_ops", lambda *args: pytest.fail("unexpected Django replay"))
            result = query()
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


@pytest.mark.parametrize("field, ref", [("pk", "team__org__pk"), ("code", "team__org__code")])
@pytest.mark.parametrize("as_filter", [False, True])
def test_exists_binds_joined_outer_reference_once(field, ref, as_filter, monkeypatch):
    _seed_dataset()

    def query():
        inner = W12Org.objects.filter(**{field: OuterRef(ref)}, score__gte=20)
        members = W12Member.objects.order_by("pk")
        if as_filter:
            return members.filter(Exists(inner)).values_list("name", flat=True)
        return members.annotate(found=Exists(inner)).values_list("name", "found")

    expected = list(query())
    assert expected == (
        ["Carol"] if as_filter else [("Alice", False), ("Bob", False), ("Carol", True), ("Dave", False)]
    )
    with stochelo.patch_django():
        with monkeypatch.context() as guard:
            guard.setattr(sp, "_validated_outer_ops", lambda *args: pytest.fail("unexpected Django replay"))
            result = query()
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


@pytest.mark.parametrize(
    "direction, expected",
    [
        ("+", [(10, True, 25), (25, False, None), (None, False, None)]),
        ("-", [(10, False, None), (25, True, 10), (None, False, None)]),
    ],
)
def test_outer_ref_integer_offset_keeps_correlated_filters_native(direction, expected, monkeypatch):
    _seed_dataset()

    def query():
        score = OuterRef("score")
        offset = score + 15 if direction == "+" else score - 15
        matches = W12Org.objects.filter(active=True).filter(
            Q(score=OuterRef("score"), pk__gt=OuterRef("pk")) | Q(score=offset)
        )
        offset.lhs.name = "pk"
        offset.rhs.value = 1
        offset.connector = "-" if direction == "+" else "+"
        return (
            W12Org.objects.order_by("pk")
            .annotate(found=Exists(matches), other=models.Subquery(matches.order_by("pk").values("score")[:1]))
            .values_list("score", "found", "other")
        )

    assert list(query()) == expected
    with stochelo.patch_django():
        with monkeypatch.context() as guard:
            guard.setattr(sp, "_validated_outer_ops", lambda *args: pytest.fail("unexpected Django replay"))
            guard.setattr(sb, "build_native_filter", lambda *a, **kw: pytest.fail("unexpected filter replay"))
            result = query()
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


def test_exists_honors_alias_shadowing_joined_outer_reference():
    _seed_dataset()

    def query(alias):
        teams = W12Team.objects.using(alias).filter(name=OuterRef("team__name"), budget=50)
        members = W12Member.objects.using(alias).alias(team__name=Value("Data"))
        return list(members.filter(Exists(teams)).order_by("pk").values_list("name", flat=True))

    assert query("default") == ["Alice", "Bob", "Carol", "Dave"]
    _assert_parity(query, require_native=False)


@pytest.mark.parametrize("negated", [False, True])
def test_correlated_exists_reuses_prepared_annotations(negated, monkeypatch):
    _seed_dataset()

    def members():
        base = W12Member.objects
        lookup = base.exclude if negated else base.filter
        return lookup(pk=OuterRef("member__pk")).annotate(
            label=Concat("name", Value("-"), "team__name")
        )

    def query(inner):
        return (
            W12Membership.objects.annotate(
                core=Exists(inner.filter(label="Alice-Core")),
                data=Exists(inner.filter(label="Bob-Data")),
            )
            .order_by("pk")
            .values_list("core", "data")
        )

    expected = list(query(members()))
    build = sb.build_native_scalar_expr

    def guard(schema, expr, *args, **kwargs):
        if isinstance(expr, Concat):
            pytest.fail("repeated annotation during outer reference binding")
        return build(schema, expr, *args, **kwargs)

    with stochelo.patch_django():
        inner = members()
        with monkeypatch.context() as patch:
            patch.setattr(sb, "build_native_scalar_expr", guard)
            result = query(inner)
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


@pytest.mark.parametrize("as_filter", [False, True])
@pytest.mark.parametrize("conditional", [False, True])
def test_exists_keeps_prepared_scalar_subquery(monkeypatch, as_filter, conditional):
    _seed_dataset()

    def members():
        names = W12Team.objects.filter(pk=OuterRef("team_id")).values("name")[:1]
        label = models.Subquery(names)
        if conditional:
            label = models.Case(models.When(active=True, then=label), default=F("name"))
        return (
            W12Member.objects.filter(team_id=OuterRef("pk"))
            .annotate(label=label)
            .filter(label="Core")
        )

    def query(inner):
        teams = W12Team.objects.order_by("pk")
        if as_filter:
            return teams.filter(Exists(inner)).values_list("name", flat=True)
        return teams.annotate(match=Exists(inner)).values_list("name", "match")

    expected = list(query(members()))
    build = sb.build_native_scalar_expr

    def guard(schema, expr, *args, **kwargs):
        if type(expr) in (models.Case, models.Subquery):
            pytest.fail("repeated a prepared CASE or its scalar subquery")
        return build(schema, expr, *args, **kwargs)

    with stochelo.patch_django():
        inner = members()
        with monkeypatch.context() as patch:
            patch.setattr(sb, "build_native_scalar_expr", guard)
            result = query(inner)
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


def test_correlated_exists_binds_followup_outer_filter():
    _seed_dataset()

    def query(alias):
        members = W12Member.objects.using(alias).filter(pk=OuterRef("member__pk"))
        members = members.annotate(label=Concat("name", Value("-"), "team__name"))
        same = members.filter(label="Alice-Core", active=OuterRef("active"))
        matches = W12Membership.objects.using(alias).filter(Exists(same)).order_by("pk")
        return list(matches.values_list("role__name", flat=True))

    assert query("default") == ["admin"]
    _assert_parity(query)


@pytest.mark.parametrize("name", ["member_id", "member__pk", "member__team__org_id"])
@pytest.mark.parametrize("mode", ["filter", "exclude", "expression", "annotation"])
def test_nested_exists_binds_membership_columns_in_native_filter(name, mode, monkeypatch):
    _seed_dataset()

    def query():
        members = W12Member.objects.filter(pk=OuterRef(OuterRef(name)))
        related = members.filter(active=True).values("team__org_id")
        enabled = Exists(W12Role.objects.filter(level=3))
        rule = Q(pk__in=members.values("roles")) | (Q(enabled, pk__in=related) & ~Q(name="editor"))
        roles = W12Role.objects.filter(rule).filter(name="admin")
        match = Exists(roles)
        rows = W12Membership.objects
        if mode == "annotation":
            return rows.annotate(match=match).order_by("pk").values_list("match", flat=True)
        if mode == "expression":
            rows = rows.filter(Q(member__name=Concat(Value("Ca"), Value("rol"))) | Q(match))
        else:
            rows = rows.exclude(match) if mode == "exclude" else rows.filter(match)
        return rows.order_by("pk").values_list("pk", flat=True)

    expected = list(query())
    build = sb.build_native_filter

    def guard(*args, **kwargs):
        if kwargs.get("outer_ctx") is not None:
            pytest.fail("repeated filter construction during outer reference binding")
        return build(*args, **kwargs)

    with stochelo.patch_django():
        with monkeypatch.context() as patch:
            patch.setattr(sb, "build_native_filter", guard)
            result = query()
        assert result._native_plan is not None
        assert list(result) == expected
        retained = result.all()
    assert list(retained) == expected


def test_nested_in_validates_each_scope_before_execution():
    with stochelo.patch_django():
        members = W12Member.objects.filter(pk=OuterRef(OuterRef("missing")))
        with pytest.raises(FieldError, match="missing"):
            W12Role.objects.filter(pk__in=members.filter(team_id=OuterRef("missing")).values("roles"))
        with pytest.raises(ValueError, match="selected fields"):
            W12Role.objects.filter(pk__in=members.values("roles", "name"))
        roles = W12Role.objects.filter(pk__in=members.values("roles"))
        with pytest.raises(FieldError, match="missing"):
            W12Membership.objects.filter(Exists(roles))


@pytest.mark.parametrize("method", ["alias", "annotate"])
@pytest.mark.parametrize(
    "predicate, expected",
    [
        (Q(org__score=50), ["Data"]),
        (Q(org__score__gte=50), ["Core", "Data"]),
        (Q(org__score__isnull=True), ["Ops"]),
        (Q(budget=F("org__score")), ["Core", "Data"]),
    ],
)
def test_compound_annotation_filter_precedes_related_field(method, predicate, expected):
    _seed_dataset()

    def names():
        teams = getattr(W12Team.objects, method)(**{"org__score": F("budget")})
        return list(teams.filter(predicate).order_by("name").values_list("name", flat=True))

    assert names() == expected
    with stochelo.patch_django():
        assert names() == expected


def test_fast_filter_zero_python_build_native_filter_bypass():
    data = _seed_dataset("default")
    o1 = data["orgs"][0]
    cases = _build_fast_path_cases(data)

    patch_calls = []
    bridge_calls = []
    orig_patch_bnf = sp.build_native_filter
    orig_bridge_bnf = sb.build_native_filter

    def _count_patch(*args, **kwargs):
        patch_calls.append((args[1], args[2]))
        return orig_patch_bnf(*args, **kwargs)

    def _count_bridge(*args, **kwargs):
        bridge_calls.append((args[1], args[2]))
        return orig_bridge_bnf(*args, **kwargs)

    sp.build_native_filter = _count_patch
    sb.build_native_filter = _count_bridge
    try:
        with stochelo.patch_django():
            for idx, fn in enumerate(cases):
                fn("default")
                assert not patch_calls, f"Case {idx} hit patch.build_native_filter: {patch_calls}"
                assert not bridge_calls, f"Case {idx} hit bridge.build_native_filter: {bridge_calls}"

            # Also verify RelatedManager get_or_create and update_or_create bypass Python filter builder!
            org_obj = W12Org.objects.get(pk=o1.pk)
            _, created_get = org_obj.teams.get_or_create(name="Core", defaults={"budget": 100})
            assert created_get is False
            _, created_new = org_obj.teams.get_or_create(name="Platform", defaults={"budget": 75})
            assert created_new is True
            _, created_upd = org_obj.teams.update_or_create(
                name="Platform", defaults={"budget": 90}
            )
            assert created_upd is False
            assert not patch_calls, f"RelatedManager upsert hit patch.build_native_filter: {patch_calls}"
            assert not bridge_calls, f"RelatedManager upsert hit bridge.build_native_filter: {bridge_calls}"
    finally:
        sp.build_native_filter = orig_patch_bnf
        sb.build_native_filter = orig_bridge_bnf


def test_boolean_filters_leave_room_for_sqlite_parameters():
    import sqlite3

    _seed_dataset()
    rows = list(W12Org.objects.values_list("id", "active"))
    keys = [pk for pk, _ in rows] + list(range(-9, 0))
    limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
    previous = connection.connection.setlimit(limit, len(keys))
    try:
        with stochelo.patch_django():
            for active in (True, False, True, False):
                expected = sorted(pk for pk, value in rows if value == active)
                query = W12Org.objects.filter(active=active, pk__in=keys)
                assert query.count() == len(expected)
                assert list(query.order_by("id").values_list("id", flat=True)) == expected
                assert query.update(score=F("score")) == len(expected)
    finally:
        connection.connection.setlimit(limit, previous)


def test_fast_filter_parity_sqlite_and_fallbacks():
    data = _seed_dataset("default")
    for fn in _build_fast_path_cases(data):
        _assert_parity(fn, "default", require_native=True)

    # Edge cases & fallback boundaries that must match stock Django 100%.
    t1, t2, _ = data["tags"]
    fallback_cases = [
        # Overlapping MV chained filters (split alias)
        lambda a: list(W12Item.objects.using(a).filter(tags__name="alpha").filter(tags__name="beta").values_list("name", flat=True)),
        # M2M through vs direct reverse-FK collision (split alias)
        lambda a: list(W12Member.objects.using(a).filter(roles__name="admin").filter(memberships__active=False).values_list("name", flat=True)),
        # Negated MV (antijoin)
        lambda a: list(W12Item.objects.using(a).exclude(tags__name="alpha").values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).filter(~Q(tags__name="alpha")).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).exclude(teams__isnull=True).values_list("name", flat=True)),
        lambda a: list(W12Item.objects.using(a).exclude(tags__in=W12Tag.objects.using(a).filter(name="alpha")).values_list("name", flat=True)),
        # Annotated queryset: filtering on annotation, HAVING, and QUALIFY
        lambda a: list(W12Item.objects.using(a).annotate(doubled=F("score") * 2).filter(doubled__gte=40).values_list("name", flat=True)),
        lambda a: list(W12Org.objects.using(a).annotate(icnt=Count("items")).filter(icnt__gte=2, active=True).values_list("name", "icnt")),
        lambda a: list(
            W12Item.objects.using(a)
            .annotate(rn=Window(expression=RowNumber(), order_by=F("id").asc()))
            .filter(active=True, rn__lte=2)
            .values_list("name", "rn")
        ),
        # Correlated Exists with OuterRef referencing an annotation on outer queryset
        lambda a: list(
            W12Org.objects.using(a)
            .annotate(target_score=F("score") + 0)
            .filter(Exists(W12Item.objects.using(a).filter(score=OuterRef("target_score"))))
            .values_list("name", flat=True)
        ),
        # Correlated Exists with multi-hop OuterRef
        lambda a: list(
            W12Team.objects.using(a)
            .filter(Exists(W12Item.objects.using(a).filter(org_by_code=OuterRef("org__code"))))
            .values_list("name", flat=True)
        ),
        # Correlated __in subquery
        lambda a: list(
            W12Org.objects.using(a)
            .filter(score__in=W12Item.objects.using(a).filter(org_id=OuterRef("pk")).values("score"))
            .values_list("name", flat=True)
        ),
        # ManyRelatedManager chained overlapping filter vs sticky filter
        lambda a: list(W12Item.objects.using(a).filter(tags=t1).filter(tags=t2).values_list("name", flat=True)),
    ]
    for fn in fallback_cases:
        _assert_parity(fn, "default", require_native=False)

    # Evaluating a queryset with OuterRef directly must raise ValueError just like stock Django.
    with stochelo.patch_django():
        with pytest.raises(ValueError):
            list(W12Item.objects.filter(org_id=OuterRef("pk")))
        with pytest.raises(ValueError):
            list(W12Item.objects.filter(tags=data["orgs"][0]))
        with pytest.raises(ValueError):
            list(W12Item.objects.filter(tags=W12Tag(name="unsaved")))


@pytest.mark.parametrize("lookup", ["team", "team_id", "member__team_id"])
@pytest.mark.parametrize("correlated", [False, True])
def test_foreign_key_in_rejects_unrelated_queryset(lookup, correlated):
    left = W12Membership if "__" in lookup else W12Member
    with stochelo.patch_django():
        right = W12Role.objects.all()
        if correlated:
            right = right.filter(pk=OuterRef("pk"))
        with pytest.raises(ValueError, match='Cannot use QuerySet for "W12Role"'):
            left.objects.filter(**{lookup + "__in": right})


def test_foreign_key_in_accepts_explicit_columns():
    _seed_dataset()

    def query(alias):
        roles = W12Role.objects.using(alias).filter(level=3)
        return list(
            W12Member.objects.using(alias)
            .filter(team_id__in=roles.values("id"))
            .values_list("name", flat=True)
        )

    _assert_parity(query)


def test_fast_filter_cross_db_subquery_fallback():
    with tempfile.TemporaryDirectory(prefix="stochelo_w12_crossdb_") as tmp:
        other_file = os.path.join(tmp, "other.sqlite3")
        _register_alias("w12_other", {"ENGINE": "django.db.backends.sqlite3", "NAME": other_file})
        try:
            with connections["w12_other"].schema_editor() as ed:
                for m in _ALL_MODELS:
                    ed.create_model(m)
            _seed_dataset("default")
            _seed_dataset("w12_other")
            with stochelo.patch_django():
                stochelo.reset_telemetry()
                qs_in = W12Item.objects.using("default").filter(
                    org_id__in=W12Org.objects.using("w12_other").filter(active=True).values("id")
                )
                assert "w12_other" in qs_in._native_subquery_dbs
                qs_ex = W12Org.objects.using("default").filter(
                    Exists(W12Item.objects.using("w12_other").filter(org_id=OuterRef("pk")))
                )
                assert "w12_other" in qs_ex._native_subquery_dbs
                # Cross-db execution must fall back cleanly to Django (matching stock Django behavior).
                stochelo.reset_telemetry()
                with pytest.raises(ValueError, match="different databases"):
                    list(qs_in)
                assert stochelo.get_telemetry().fallback_executions >= 1
                stochelo.reset_telemetry()
                res_ex = list(qs_ex)
                assert stochelo.get_telemetry().fallback_executions >= 1
                assert len(res_ex) >= 1
        finally:
            stochelo.close_direct_connections()
            _unregister_alias("w12_other")


@pytest.mark.parametrize("ordering", ["member__name", "role__name"])
@pytest.mark.parametrize("lookup", ["pk__gte", "member_id__gte"])
def test_correlated_subquery_ordering_only_join(ordering, lookup):
    _seed_dataset()

    def query(alias):
        first = (
            W12Membership.objects.using(alias)
            .filter(**{lookup: OuterRef("pk")})
            .order_by(ordering, "pk")
            .values("role_id")[:1]
        )
        return list(
            W12Member.objects.using(alias)
            .annotate(first=models.Subquery(first))
            .order_by("pk")
            .values_list("first", flat=True)
        )

    _assert_parity(query, require_native=ordering == "role__name" or lookup == "member_id__gte")


def test_fast_filter_parity_sqlite_unified():
    with tempfile.TemporaryDirectory(prefix="stochelo_w12_sqlite_") as tmp:
        db_file = os.path.join(tmp, "w12.sqlite3")
        _register_alias("w12_u_sqlite", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
        _register_alias("w12_s_sqlite", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
        try:
            sconn = connections["w12_s_sqlite"]
            with sconn.schema_editor() as ed:
                for m in _ALL_MODELS:
                    ed.create_model(m)
            data = _seed_dataset("w12_s_sqlite")
            for fn in _build_fast_path_cases(data):
                _assert_parity(
                    fn,
                    "w12_u_sqlite",
                    stock_alias="w12_s_sqlite",
                    require_native=True,
                )
        finally:
            stochelo.close_direct_connections()
            _unregister_alias("w12_u_sqlite")
            _unregister_alias("w12_s_sqlite")


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_fast_filter_parity_postgres18_and_unified():
    pg_base = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
    }
    _register_alias("w12_pg_stock", {"ENGINE": "django.db.backends.postgresql", **pg_base})
    _register_alias("w12_pg_unified", {"ENGINE": "stochelo.backends.postgresql", **pg_base})
    try:
        sconn = connections["w12_pg_stock"]
        with sconn.cursor() as cur:
            for m in reversed(_ALL_MODELS):
                cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
            cur.execute('DROP TABLE IF EXISTS "stochelo_w12_item_tags" CASCADE')
        with sconn.schema_editor() as ed:
            for m in _ALL_MODELS:
                ed.create_model(m)

        data = _seed_dataset("w12_pg_stock")
        cases = _build_fast_path_cases(data)

        for fn in cases:
            _assert_parity(fn, "w12_pg_stock", require_native=True)

        for fn in cases:
            _assert_parity(
                fn,
                "w12_pg_unified",
                stock_alias="w12_pg_stock",
                require_native=True,
            )

        # Verify direct Rust wire execution actively serves fast-path filter queries!
        wire_cases = [
            lambda a: list(W12Org.objects.using(a).filter(teams__members__roles__name="admin").values_list("name", flat=True)),
            lambda a: list(W12Item.objects.using(a).filter(tags__name="alpha").values_list("name", flat=True)),
            lambda a: list(W12Item.objects.using(a).filter(org__in=W12Org.objects.using(a).filter(active=True)).values_list("name", flat=True)),
            lambda a: list(W12Org.objects.using(a).filter(Exists(W12Item.objects.using(a).filter(org_id=OuterRef("pk"), active=True))).values_list("name", flat=True)),
            lambda a: list(W12Item.objects.using(a).exclude(score=F("limit")).values_list("name", flat=True)),
            lambda a: list(W12Org.objects.using(a).annotate(c=Count("items", filter=Q(items__active=True))).order_by("id").values_list("name", "c")),
        ]
        for fn in wire_cases:
            _assert_parity(
                fn,
                "w12_pg_unified",
                stock_alias="w12_pg_stock",
                require_native=True,
                require_wire=True,
            )
    finally:
        stochelo.close_direct_connections()
        try:
            with connections["w12_pg_stock"].cursor() as cur:
                for m in reversed(_ALL_MODELS):
                    cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
                cur.execute('DROP TABLE IF EXISTS "stochelo_w12_item_tags" CASCADE')
        except Exception:
            pass
        _unregister_alias("w12_pg_stock")
        _unregister_alias("w12_pg_unified")
