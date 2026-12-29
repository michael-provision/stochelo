import asyncio
from copy import deepcopy
from decimal import Decimal
import os
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-jog-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.db import DatabaseError, NotSupportedError, connections, models, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    DecimalField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, Lower, Upper
import pytest

import stochelo
from stochelo.schema import get_native_schema


# --- Feature 1 models: multi-hop, nullable, bare-FK, self-FK, and cyclic Meta.ordering ---


class JogDivision(models.Model):
    code = models.CharField(max_length=16)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_division"
        ordering = ["code"]


class JogDepartment(models.Model):
    division = models.ForeignKey(JogDivision, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_department"
        ordering = ["division__code", "name"]


class JogTicket(models.Model):
    department = models.ForeignKey(
        JogDepartment,
        null=True,
        on_delete=models.SET_NULL,
        related_name="tickets",
    )
    title = models.CharField(max_length=64)
    priority = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_ticket"
        ordering = ["department__division__code", "-department__name", "title"]


class JogAuditNote(models.Model):
    permission = models.ForeignKey(
        Permission,
        null=True,
        on_delete=models.SET_NULL,
        related_name="jog_audit_notes",
    )
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_audit_note"
        ordering = ["permission", "label"]


class JogCategory(models.Model):
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="children")
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_category"
        ordering = ["parent__name", "name"]


class JogCycleA(models.Model):
    label = models.CharField(max_length=32)
    b = models.ForeignKey("JogCycleB", null=True, on_delete=models.SET_NULL, related_name="as_set")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_cycle_a"
        ordering = ["b"]


class JogCycleB(models.Model):
    label = models.CharField(max_length=32)
    a = models.ForeignKey(JogCycleA, null=True, on_delete=models.SET_NULL, related_name="bs_set")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_cycle_b"
        ordering = ["a"]


class JogDynamicTarget(models.Model):
    rank = models.IntegerField()
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_dyn_target"
        ordering = ["rank"]


class JogDynamicOwner(models.Model):
    target = models.ForeignKey(JogDynamicTarget, on_delete=models.CASCADE, related_name="owners")
    code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_dyn_owner"
        ordering = ["target", "code"]


# --- Feature 2 model: GROUP BY on annotated scalar expressions ---


class JogInvoice(models.Model):
    parent_id = models.IntegerField(null=True)
    org_id = models.IntegerField()
    parent_uuid = models.UUIDField(null=True)
    org_uuid = models.UUIDField()
    status = models.CharField(max_length=32)
    amount = models.IntegerField(null=True)
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    archived = models.BooleanField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_invoice"
        ordering = ["id"]


# --- Feature 3 models: multi-hop M2M & reverse relation PK selection ---


class JogTag(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_tag"
        ordering = ["id"]


class JogUuidTag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_uuid_tag"
        ordering = ["name"]


class JogOrg(models.Model):
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)
    tags = models.ManyToManyField(JogTag, related_name="orgs")
    uuid_tags = models.ManyToManyField(JogUuidTag, related_name="orgs")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_org"
        ordering = ["id"]


class JogOrgProfile(models.Model):
    org = models.OneToOneField(
        JogOrg, primary_key=True, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_org_profile"
        ordering = ["org_id"]


class JogProject(models.Model):
    org = models.ForeignKey(JogOrg, on_delete=models.CASCADE, related_name="projects")
    title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_project"
        ordering = ["id"]


class JogMember(models.Model):
    org = models.ForeignKey(JogOrg, null=True, on_delete=models.SET_NULL, related_name="members")
    handle = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_jog_member"
        ordering = ["id"]


JOG_MODELS = (
    ContentType,
    Permission,
    Group,
    JogDivision,
    JogDepartment,
    JogTicket,
    JogAuditNote,
    JogCategory,
    JogCycleA,
    JogCycleB,
    JogDynamicTarget,
    JogDynamicOwner,
    JogInvoice,
    JogTag,
    JogUuidTag,
    JogOrg,
    JogOrgProfile,
    JogProject,
    JogMember,
)

JOG_DROP_TABLES = (
    "stochelo_jog_member",
    "stochelo_jog_project",
    "stochelo_jog_org_profile",
    "stochelo_jog_org_uuid_tags",
    "stochelo_jog_org_tags",
    "stochelo_jog_org",
    "stochelo_jog_uuid_tag",
    "stochelo_jog_tag",
    "stochelo_jog_invoice",
    "stochelo_jog_dyn_owner",
    "stochelo_jog_dyn_target",
    "stochelo_jog_cycle_b",
    "stochelo_jog_cycle_a",
    "stochelo_jog_category",
    "stochelo_jog_audit_note",
    "stochelo_jog_ticket",
    "stochelo_jog_department",
    "stochelo_jog_division",
    "auth_group_permissions",
    "auth_group",
    "auth_permission",
    "django_content_type",
)

U1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
U2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
U3 = uuid.UUID("33333333-3333-4333-8333-333333333333")
UT1 = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
UT2 = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
UT3 = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")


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
            conn._close()
            conn.connection = None
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in JOG_MODELS:
            ed.create_model(mdl)


def _seed_jog_data(alias: str) -> None:
    # Feature 1: ContentType, Permission, Group
    ct_b_item = ContentType.objects.using(alias).create(app_label="beta", model="item")
    ct_a_zebra = ContentType.objects.using(alias).create(app_label="alpha", model="zebra")
    ct_a_apple = ContentType.objects.using(alias).create(app_label="alpha", model="apple")

    p1 = Permission.objects.using(alias).create(
        name="Can view item", content_type=ct_b_item, codename="view_shared"
    )
    p2 = Permission.objects.using(alias).create(
        name="Can add item", content_type=ct_b_item, codename="add_item"
    )
    p3 = Permission.objects.using(alias).create(
        name="Can edit zebra", content_type=ct_a_zebra, codename="edit_zebra"
    )
    p4 = Permission.objects.using(alias).create(
        name="Can view apple", content_type=ct_a_apple, codename="view_shared"
    )
    p5 = Permission.objects.using(alias).create(
        name="Can add apple", content_type=ct_a_apple, codename="add_apple"
    )

    g1 = Group.objects.using(alias).create(name="editors")
    g1.permissions.set([p1, p3, p5])
    g2 = Group.objects.using(alias).create(name="viewers")
    g2.permissions.set([p1, p4])
    Group.objects.using(alias).create(name="empty_group")

    # Feature 1: multi-hop & nullable FK ordering
    div_b = JogDivision.objects.using(alias).create(code="B02", name="South")
    div_a = JogDivision.objects.using(alias).create(code="A01", name="North")
    dept_a1 = JogDepartment.objects.using(alias).create(division=div_a, name="Core")
    dept_a2 = JogDepartment.objects.using(alias).create(division=div_a, name="Platform")
    dept_b1 = JogDepartment.objects.using(alias).create(division=div_b, name="Billing")

    JogTicket.objects.using(alias).create(department=dept_b1, title="T-beta", priority=1)
    JogTicket.objects.using(alias).create(department=dept_a1, title="T-core-2", priority=2)
    JogTicket.objects.using(alias).create(department=dept_a1, title="T-core-1", priority=3)
    JogTicket.objects.using(alias).create(department=dept_a2, title="T-plat", priority=4)
    JogTicket.objects.using(alias).create(department=None, title="T-orphan-b", priority=5)
    JogTicket.objects.using(alias).create(department=None, title="T-orphan-a", priority=6)

    JogAuditNote.objects.using(alias).create(permission=p1, label="n-beta")
    JogAuditNote.objects.using(alias).create(permission=p5, label="n-alpha")
    JogAuditNote.objects.using(alias).create(permission=p3, label="n-zebra")
    JogAuditNote.objects.using(alias).create(permission=None, label="n-none")

    root_b = JogCategory.objects.using(alias).create(parent=None, name="RootB")
    root_a = JogCategory.objects.using(alias).create(parent=None, name="RootA")
    JogCategory.objects.using(alias).create(parent=root_b, name="ChildB1")
    JogCategory.objects.using(alias).create(parent=root_a, name="ChildA2")
    JogCategory.objects.using(alias).create(parent=root_a, name="ChildA1")

    ca = JogCycleA.objects.using(alias).create(label="ca1")
    cb = JogCycleB.objects.using(alias).create(label="cb1", a=ca)
    JogCycleA.objects.using(alias).filter(pk=ca.pk).update(b=cb)

    dt1 = JogDynamicTarget.objects.using(alias).create(rank=20, label="alpha")
    dt2 = JogDynamicTarget.objects.using(alias).create(rank=10, label="zeta")
    JogDynamicOwner.objects.using(alias).create(target=dt1, code="o1")
    JogDynamicOwner.objects.using(alias).create(target=dt2, code="o2")

    # Feature 2: GROUP BY on scalar expressions
    JogInvoice.objects.using(alias).create(
        parent_id=10, org_id=1, parent_uuid=U1, org_uuid=U3, status="open",
        amount=100, cost=Decimal("10.50"), archived=False,
    )
    JogInvoice.objects.using(alias).create(
        parent_id=10, org_id=1, parent_uuid=U1, org_uuid=U3, status="open",
        amount=50, cost=Decimal("5.25"), archived=True,
    )
    JogInvoice.objects.using(alias).create(
        parent_id=10, org_id=2, parent_uuid=U1, org_uuid=U2, status="closed",
        amount=None, cost=Decimal("2.00"), archived=None,
    )
    JogInvoice.objects.using(alias).create(
        parent_id=None, org_id=1, parent_uuid=None, org_uuid=U2, status="open",
        amount=25, cost=Decimal("3.00"), archived=False,
    )
    JogInvoice.objects.using(alias).create(
        parent_id=None, org_id=1, parent_uuid=None, org_uuid=U2, status="closed",
        amount=75, cost=Decimal("7.50"), archived=False,
    )
    JogInvoice.objects.using(alias).create(
        parent_id=None, org_id=2, parent_uuid=None, org_uuid=U3, status="closed",
        amount=None, cost=Decimal("1.00"), archived=True,
    )

    # Feature 3: multi-hop M2M & reverse PK selection
    t1 = JogTag.objects.using(alias).create(name="urgent")
    t2 = JogTag.objects.using(alias).create(name="backend")
    t3 = JogTag.objects.using(alias).create(name="unused")
    ut1 = JogUuidTag.objects.using(alias).create(id=UT1, name="u-alpha")
    ut2 = JogUuidTag.objects.using(alias).create(id=UT2, name="u-beta")
    JogUuidTag.objects.using(alias).create(id=UT3, name="u-unused")

    org1 = JogOrg.objects.using(alias).create(name="OrgOne", active=True)
    org1.tags.set([t1, t2])
    org1.uuid_tags.set([ut1, ut2])
    JogOrgProfile.objects.using(alias).create(org=org1, bio="Has profile")
    JogProject.objects.using(alias).create(org=org1, title="Proj1")
    JogProject.objects.using(alias).create(org=org1, title="Proj2")

    org2 = JogOrg.objects.using(alias).create(name="OrgEmpty", active=True)
    # org2 has NO tags, NO uuid_tags, NO profile, NO projects

    org3 = JogOrg.objects.using(alias).create(name="OrgInactive", active=False)
    org3.tags.set([t3])
    JogOrgProfile.objects.using(alias).create(org=org3, bio="Inactive profile")

    JogMember.objects.using(alias).create(org=org1, handle="alice")
    JogMember.objects.using(alias).create(org=org2, handle="bob")
    JogMember.objects.using(alias).create(org=org3, handle="carol")
    JogMember.objects.using(alias).create(org=None, handle="dave")


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    _seed_jog_data(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "jog_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    _seed_jog_data(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _pg_base_cfg(engine: str) -> dict:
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


@pytest.fixture(scope="module")
def pg_db():
    alias = "jog_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in JOG_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        _seed_jog_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in JOG_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "jog_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        conn.ensure_connection()
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"Unified PostgreSQL unavailable: {exc}")
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_parity(fn, *, use_direct_wire: bool = False, check_wire_zero_fallbacks: bool = True):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
        snap = stochelo.get_telemetry()
        wire_snap = stochelo.get_wire_telemetry()
    assert native == stock
    assert snap.fallback_executions == 0, f"Unexpected ORM fallback: {snap}"
    assert snap.native_executions > 0
    if use_direct_wire and check_wire_zero_fallbacks:
        assert wire_snap.direct_wire_fallbacks == 0, f"Unexpected wire fallback: {wire_snap}"
        assert wire_snap.direct_wire_executions > 0
    return native, snap, wire_snap


def _assert_parity_allow_fallback(fn, *, use_direct_wire: bool = False):
    stock = fn()
    with stochelo.patch_django():
        if use_direct_wire:
            with stochelo.direct_driver():
                native = fn()
        else:
            native = fn()
    assert native == stock
    return native


# =============================================================================
# Feature 1: Joined Meta.ordering Across Single-Valued Forward FKs/O2Os
# =============================================================================


def _run_joined_ordering_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    is_pg = connections[alias].vendor == "postgresql"
    ct_ids = list(ContentType.objects.using(alias).values_list("id", flat=True))
    first_perm = Permission.objects.using(alias).first()
    assert first_perm is not None

    def run_native_reads():
        # Built-in auth.Permission with Meta.ordering = ["content_type__app_label", "content_type__model", "codename"]
        all_perms = [
            (p.id, p.content_type_id, p.codename) for p in Permission.objects.using(alias).all()
        ]
        filtered_vl = list(
            Permission.objects.using(alias)
            .filter(content_type_id__in=ct_ids)
            .values_list("content_type_id", "codename")
        )
        filtered_vals = list(
            Permission.objects.using(alias)
            .filter(content_type__app_label="alpha")
            .values("content_type__app_label", "content_type__model", "codename")
        )
        sr_perms = [
            (p.codename, p.content_type.app_label, p.content_type.model)
            for p in Permission.objects.using(alias).select_related("content_type")
        ]
        rev_perms = list(
            Permission.objects.using(alias).reverse().values_list("codename", flat=True)
        )
        cleared_order = sorted(
            Permission.objects.using(alias).order_by().values_list("codename", flat=True)
        )
        explicit_order = list(
            Permission.objects.using(alias).order_by("-codename", "id").values_list("id", flat=True)
        )
        p_first = Permission.objects.using(alias).first()
        p_last = Permission.objects.using(alias).last()
        p_get = Permission.objects.using(alias).get(pk=first_perm.pk)
        p_cnt = Permission.objects.using(alias).count()
        p_sliced_cnt = Permission.objects.using(alias).all()[:3].count()
        p_exists = Permission.objects.using(alias).filter(codename="add_apple").exists()
        p_sliced_exists = Permission.objects.using(alias).all()[2:4].exists()
        p_sliced_exists_empty = Permission.objects.using(alias).all()[100:105].exists()

        # Subquery, IN subquery (unsliced & sliced), Exists (unsliced & sliced)
        ct_first_perm = list(
            ContentType.objects.using(alias)
            .annotate(
                top_code=Subquery(
                    Permission.objects.using(alias)
                    .filter(content_type_id=OuterRef("pk"))
                    .values("codename")[:1]
                )
            )
            .order_by("id")
            .values_list("app_label", "model", "top_code")
        )
        in_unsliced = list(
            Permission.objects.using(alias)
            .filter(pk__in=Permission.objects.using(alias).filter(content_type__app_label="alpha"))
            .values_list("codename", flat=True)
        )
        in_sliced = list(
            Permission.objects.using(alias)
            .filter(pk__in=Permission.objects.using(alias).all()[:2])
            .values_list("codename", flat=True)
        )
        ex_unsliced = list(
            ContentType.objects.using(alias)
            .filter(Exists(Permission.objects.using(alias).filter(content_type_id=OuterRef("pk"))))
            .order_by("id")
            .values_list("app_label", "model")
        )
        ex_sliced = list(
            ContentType.objects.using(alias)
            .filter(
                Exists(
                    Permission.objects.using(alias).filter(content_type_id=OuterRef("pk"))[:1]
                )
            )
            .order_by("id")
            .values_list("app_label", "model")
        )

        # DISTINCT cases where ordering columns are selected or ordering is cleared
        dist_cleared = sorted(
            Permission.objects.using(alias)
            .values_list("codename", flat=True)
            .order_by()
            .distinct()
        )
        dist_selected = list(
            Permission.objects.using(alias)
            .values_list("content_type__app_label", "content_type__model", "codename")
            .distinct()
        )
        dist_sr = [
            p.codename
            for p in Permission.objects.using(alias).select_related("content_type").distinct()
        ]
        dist_model_cleared = sorted(
            p.codename for p in Permission.objects.using(alias).order_by().distinct()
        )

        # Multi-hop nullable FK ordering (must preserve NULL-FK rows via LEFT OUTER JOIN!)
        tickets_all = list(
            JogTicket.objects.using(alias).values_list("title", "department_id")
        )
        tickets_rev = list(
            JogTicket.objects.using(alias).reverse().values_list("title", "department_id")
        )
        tickets_sr = [
            (
                t.title,
                t.department.name if t.department else None,
                t.department.division.code if t.department else None,
            )
            for t in JogTicket.objects.using(alias).select_related("department__division")
        ]
        tickets_null_only = list(
            JogTicket.objects.using(alias)
            .filter(department__isnull=True)
            .values_list("title", flat=True)
        )
        tickets_count = JogTicket.objects.using(alias).count()

        # Bare FK in Meta.ordering (chains Permission's default_ordering_edges!) and explicit order_by("permission")
        notes_default = list(
            JogAuditNote.objects.using(alias).values_list("label", flat=True)
        )
        notes_explicit_fk = list(
            JogAuditNote.objects.using(alias)
            .order_by("-permission", "label")
            .values_list("label", flat=True)
        )

        # Self-FK Meta.ordering (parent__name, name)
        cats_all = list(
            JogCategory.objects.using(alias).values_list("name", "parent_id")
        )
        cats_rev = list(
            JogCategory.objects.using(alias).reverse().values_list("name", flat=True)
        )

        # Cyclic Meta.ordering model still runs natively when explicit order_by() overrides ordering
        cycle_explicit = list(
            JogCycleA.objects.using(alias).order_by("id").values_list("label", flat=True)
        )

        # Aggregate on model with joined Meta.ordering (no ordering join emitted)
        agg_perm = Permission.objects.using(alias).aggregate(c=Count("id"))

        # Union with cleared ordering
        union_cleared = sorted(
            Permission.objects.using(alias)
            .filter(content_type__app_label="alpha")
            .order_by()
            .values_list("codename", flat=True)
            .union(
                Permission.objects.using(alias)
                .filter(content_type__app_label="beta")
                .order_by()
                .values_list("codename", flat=True)
            )
            .order_by()
        )

        return (
            all_perms,
            filtered_vl,
            filtered_vals,
            sr_perms,
            rev_perms,
            cleared_order,
            explicit_order,
            p_first.codename if p_first else None,
            p_last.codename if p_last else None,
            p_get.codename,
            p_cnt,
            p_sliced_cnt,
            p_exists,
            p_sliced_exists,
            p_sliced_exists_empty,
            ct_first_perm,
            in_unsliced,
            in_sliced,
            ex_unsliced,
            ex_sliced,
            dist_cleared,
            dist_selected,
            dist_sr,
            dist_model_cleared,
            tickets_all,
            tickets_rev,
            tickets_sr,
            tickets_null_only,
            tickets_count,
            notes_default,
            notes_explicit_fk,
            cats_all,
            cats_rev,
            cycle_explicit,
            agg_perm,
            union_cleared,
        )

    res, _, _ = _assert_parity(run_native_reads, use_direct_wire=use_direct_wire)
    # Verify NULL-FK tickets were preserved (6 total tickets, including 2 orphans!)
    assert res[28] == 6
    assert len(res[24]) == 6
    assert res[27] == ["T-orphan-a", "T-orphan-b"]

    # Non-wire-only operations (prefetch_related, in_bulk, iterator) - still 0 ORM fallbacks!
    def run_prefetch_and_bulk():
        groups = list(
            Group.objects.using(alias).order_by("name").prefetch_related("permissions")
        )
        group_perms = [(g.name, [p.codename for p in g.permissions.all()]) for g in groups]

        cts = list(
            ContentType.objects.using(alias)
            .order_by("app_label", "model")
            .prefetch_related("permission_set")
        )
        ct_perms = [
            (f"{c.app_label}.{c.model}", [p.codename for p in c.permission_set.all()])
            for c in cts
        ]

        depts = list(
            JogDepartment.objects.using(alias)
            .order_by("id")
            .prefetch_related(
                Prefetch("tickets", queryset=JogTicket.objects.using(alias).filter(priority__gte=1))
            )
        )
        dept_tickets = [(d.name, [t.title for t in d.tickets.all()]) for d in depts]

        bulk_map = Permission.objects.using(alias).in_bulk([first_perm.pk])
        bulk_codes = {k: v.codename for k, v in bulk_map.items()}

        iter_codes = [p.codename for p in Permission.objects.using(alias).iterator()]
        return group_perms, ct_perms, dept_tickets, bulk_codes, iter_codes

    _assert_parity(run_prefetch_and_bulk, use_direct_wire=False)

    # DISTINCT cases with unselected joined default ordering columns must match stock Django cleanly
    def run_distinct_fallback_cases():
        d_model = [p.codename for p in Permission.objects.using(alias).distinct()]
        d_vals = list(
            Permission.objects.using(alias).values_list("codename", flat=True).distinct()
        )
        d_sliced_cnt = Permission.objects.using(alias).distinct()[:2].count()
        d_unsliced_cnt = Permission.objects.using(alias).values_list("codename").distinct().count()
        return d_model, d_vals, d_sliced_cnt, d_unsliced_cnt

    _assert_parity_allow_fallback(run_distinct_fallback_cases, use_direct_wire=use_direct_wire)

    # Combinator with default ordering active: SQLite raises DatabaseError, PG runs cleanly
    if is_pg:
        def run_pg_union_with_default_order():
            u = (
                Permission.objects.using(alias)
                .filter(content_type__app_label="alpha")
                .union(
                    Permission.objects.using(alias).filter(content_type__app_label="beta")
                )
            )
            return sorted(p.codename for p in u)

        if django.VERSION >= (6, 1):
            _assert_parity_allow_fallback(run_pg_union_with_default_order, use_direct_wire=False)
        else:
            _assert_parity(run_pg_union_with_default_order, use_direct_wire=False)
    else:
        with stochelo.patch_django():
            with pytest.raises(DatabaseError):
                list(
                    Permission.objects.using(alias)
                    .filter(content_type__app_label="alpha")
                    .union(
                        Permission.objects.using(alias).filter(content_type__app_label="beta")
                    )
                )

    # Update & delete on models with joined Meta.ordering (must NOT attach ordering joins!)
    def run_write_cycle(prefix: str):
        t = JogTicket.objects.using(alias).create(department=None, title=f"{prefix}-tmp", priority=99)
        updated = JogTicket.objects.using(alias).filter(pk=t.pk).update(priority=100)
        reloaded = JogTicket.objects.using(alias).get(pk=t.pk).priority
        deleted_cnt, _ = JogTicket.objects.using(alias).filter(pk=t.pk).delete()
        return updated, reloaded, deleted_cnt

    stock_w = run_write_cycle("stock")
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_w = run_write_cycle("native")
        snap_w = stochelo.get_telemetry()
    assert native_w == stock_w == (1, 100, 1)
    assert snap_w.fallback_executions == 0, f"Unexpected write fallback: {snap_w}"


def test_jog_feature1_schema_cycle_and_runtime_mutation(sqlite_db):
    # Permission schema resolves joined default_ordering cleanly
    perm_schema = get_native_schema(Permission)
    assert perm_schema is not None
    assert not perm_schema.has_unsupported_default_ordering
    assert perm_schema.default_ordering == (
        ("content_type", "app_label", False),
        ("content_type", "model", False),
        (None, "codename", False),
    )
    assert [e.join_key for e in perm_schema.default_ordering_edges] == ["content_type"]
    assert perm_schema.default_ordering_edges[0].nullable is False

    # Self-FK model resolves cleanly without recursion
    cat_schema = get_native_schema(JogCategory)
    assert cat_schema is not None
    assert not cat_schema.has_unsupported_default_ordering
    assert cat_schema.default_ordering == (("parent", "name", False), (None, "name", False))
    assert cat_schema.default_ordering_edges[0].nullable is True

    # Cyclic bare-FK models mark has_unsupported_default_ordering=True without infinite recursion
    cyc_a = get_native_schema(JogCycleA)
    cyc_b = get_native_schema(JogCycleB)
    assert cyc_a is not None and cyc_a.has_unsupported_default_ordering
    assert cyc_b is not None and cyc_b.has_unsupported_default_ordering
    with stochelo.patch_django():
        with pytest.raises(FieldError):
            list(JogCycleA.objects.using(sqlite_db).all())

    # Runtime Meta.ordering mutation invalidation (both direct and transitive via bare FK)
    orig_target_ord = list(JogDynamicTarget._meta.ordering)
    orig_owner_ord = list(JogDynamicOwner._meta.ordering)
    try:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            by_rank = list(
                JogDynamicOwner.objects.using(sqlite_db).values_list("code", flat=True)
            )
            assert by_rank == ["o2", "o1"]
            assert stochelo.get_telemetry().fallback_executions == 0

            # Mutate target's Meta.ordering at runtime -> owner schema must invalidate automatically!
            JogDynamicTarget._meta.ordering = ["label"]
            stochelo.reset_telemetry()
            by_label = list(
                JogDynamicOwner.objects.using(sqlite_db).values_list("code", flat=True)
            )
            assert by_label == ["o1", "o2"]
            assert stochelo.get_telemetry().fallback_executions == 0

            # Mutate owner's own Meta.ordering directly
            JogDynamicOwner._meta.ordering = ["-target__rank"]
            stochelo.reset_telemetry()
            by_neg_rank = list(
                JogDynamicOwner.objects.using(sqlite_db).values_list("code", flat=True)
            )
            assert by_neg_rank == ["o1", "o2"]
            assert stochelo.get_telemetry().fallback_executions == 0
    finally:
        JogDynamicTarget._meta.ordering = orig_target_ord
        JogDynamicOwner._meta.ordering = orig_owner_ord


@pytest.mark.parametrize("fixture", ["sqlite_unified_db", "pg_unified_db"])
@pytest.mark.parametrize("shape", ["plain", "multi", "combined", "default", "annotation"])
def test_plus_in_ordering_name(request, fixture, shape, monkeypatch):
    alias = request.getfixturevalue(fixture)
    if shape == "default":
        monkeypatch.setattr(JogDynamicTarget._meta, "ordering", ["+rank"])

    def scenario():
        rows = JogDynamicTarget.objects.using(alias)
        if shape == "annotation":
            annotated = rows.annotate(**{"+rank": F("id")})
            return list(annotated.order_by("+rank").values_list("rank", flat=True))
        with pytest.raises(FieldError) as exc:
            if shape == "default":
                list(rows)
            elif shape == "multi":
                rows.order_by("-+rank", "pk")
            elif shape == "combined":
                rows.order_by().union(rows.order_by()).order_by("+rank")
            else:
                rows.order_by("+rank")
        return str(exc.value)

    expected = scenario()
    if shape == "annotation":
        assert expected == [20, 10]
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario() == expected


def test_jog_feature1_sqlite(sqlite_db):
    _run_joined_ordering_suite(sqlite_db, use_direct_wire=False)


def test_jog_feature1_sqlite_unified(sqlite_unified_db):
    _run_joined_ordering_suite(sqlite_unified_db, use_direct_wire=True)


def test_jog_feature1_pg(pg_db):
    _run_joined_ordering_suite(pg_db, use_direct_wire=False)


def test_jog_feature1_pg_unified(pg_unified_db):
    _run_joined_ordering_suite(pg_unified_db, use_direct_wire=True)


def test_jog_feature1_async_pg_wire(pg_db):
    async def _run_async():
        with stochelo.patch_django():
            with stochelo.direct_driver():
                stochelo.reset_async_wire_telemetry()
                perms = await stochelo.alist(
                    Permission.objects.using(pg_db).values_list("content_type_id", "codename")
                )
                first_p = await Permission.objects.using(pg_db).afirst()
                last_p = await Permission.objects.using(pg_db).alast()
                sliced_cnt = await Permission.objects.using(pg_db).all()[:3].acount()
                unsliced_cnt = await Permission.objects.using(pg_db).acount()
                sliced_ex = await Permission.objects.using(pg_db).all()[1:3].aexists()
                snap = stochelo.get_async_wire_telemetry()
                return perms, first_p.codename, last_p.codename, sliced_cnt, unsliced_cnt, sliced_ex, snap

    stock_perms = list(
        Permission.objects.using(pg_db).values_list("content_type_id", "codename")
    )
    stock_first = Permission.objects.using(pg_db).first().codename
    stock_last = Permission.objects.using(pg_db).last().codename
    stock_sc = Permission.objects.using(pg_db).all()[:3].count()
    stock_uc = Permission.objects.using(pg_db).count()
    stock_se = Permission.objects.using(pg_db).all()[1:3].exists()

    perms, fp, lp, sc, uc, se, snap = asyncio.run(_run_async())
    stochelo.close_direct_connections()
    assert (perms, fp, lp, sc, uc, se) == (
        stock_perms,
        stock_first,
        stock_last,
        stock_sc,
        stock_uc,
        stock_se,
    )
    assert snap.async_wire_fallbacks == 0, f"Unexpected async wire fallback: {snap}"
    assert snap.async_wire_executions >= 6


# =============================================================================
# Feature 2: GROUP BY on Annotated Scalar Expressions
# =============================================================================


def _run_expr_groupby_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    def _bucket_expr():
        return Case(
            When(parent_id__isnull=False, then=Concat(Value("p:"), F("parent_id"))),
            default=Concat(Value("o:"), F("org_id")),
            output_field=CharField(),
        )

    def _uuid_bucket_expr():
        return Case(
            When(parent_uuid__isnull=False, then=Concat(Value("pu:"), F("parent_uuid"))),
            default=Concat(Value("ou:"), F("org_uuid")),
            output_field=CharField(),
        )

    def _tier_decimal_expr():
        # Uses Decimal opaque literals inside Case -> verifies opaque deduplication for GROUP BY 1 / ORDER BY 1
        return Case(
            When(cost__gte=Decimal("6.00"), then=Value("high")),
            When(cost__gte=Decimal("3.00"), then=Value("mid")),
            default=Value("low"),
            output_field=CharField(),
        )

    def run_native_groupby():
        # 1. Core Case + Concat GROUP BY with Count, Sum, Coalesce(Sum, 0), and negated annotation filter
        q_core = list(
            JogInvoice.objects.using(alias)
            .annotate(
                bucket=_bucket_expr(),
                is_arch=Case(
                    When(archived=True, then=Value(1)),
                    When(archived=False, then=Value(0)),
                    default=Value(None),
                    output_field=IntegerField(),
                ),
            )
            .values("bucket")
            .annotate(
                cnt=Count("id"),
                active_cnt=Count("id", filter=~Q(is_arch=1)),
                total=Sum("amount"),
                safe_total=Coalesce(Sum("amount"), Value(0)),
                total_cost=Coalesce(Sum("cost"), Value(Decimal("0.00")), output_field=DecimalField()),
            )
            .order_by("bucket")
        )

        # 2. Reverse order on grouped expression + HAVING filter
        q_having = list(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"), total=Coalesce(Sum("amount"), Value(0)))
            .filter(cnt__gt=1)
            .order_by("-bucket")
        )

        # 3. WHERE filter on grouped expression (exact & in) + ORDER BY aggregate then grouped expression
        q_where_on_expr = list(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .filter(bucket__in=["o:1", "o:2"])
            .order_by("-cnt", "bucket")
        )
        q_where_exact = list(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .filter(bucket="p:10")
        )

        # 4. UUID Concat inside Case GROUP BY
        q_uuid = list(
            JogInvoice.objects.using(alias)
            .annotate(ubucket=_uuid_bucket_expr())
            .values("ubucket")
            .annotate(cnt=Count("id"))
            .order_by("ubucket")
        )

        # 5. Opaque Decimal literals in grouped Case + ORDER BY on same expression
        q_decimal_tier = list(
            JogInvoice.objects.using(alias)
            .annotate(tier=_tier_decimal_expr())
            .values("tier")
            .annotate(cnt=Count("id"), cost_sum=Sum("cost"))
            .order_by("tier")
        )

        # 6. Mixed column + scalar expression GROUP BY
        q_mixed = list(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("status", "bucket")
            .annotate(cnt=Count("id"))
            .order_by("status", "bucket")
        )

        # 7. Post-aggregate .values("cnt") dropping the grouping expression from SELECT!
        q_post_drop = sorted(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .values_list("cnt", flat=True)
        )

        # 8. Post-aggregate .values("bucket", "total") keeping the grouping expression
        q_post_keep = list(
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"), total=Coalesce(Sum("amount"), Value(0)))
            .values("bucket", "total")
            .order_by("bucket")
        )

        # 9. .count() and .exists() on expression-grouped querysets (with & without HAVING / slice)
        q_cnt = (
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .count()
        )
        q_cnt_having = (
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .filter(cnt__gt=1)
            .count()
        )
        q_cnt_sliced = (
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .order_by("bucket")[:2]
            .count()
        )
        q_exists_true = (
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .filter(cnt__gte=3)
            .exists()
        )
        q_exists_false = (
            JogInvoice.objects.using(alias)
            .annotate(bucket=_bucket_expr())
            .values("bucket")
            .annotate(cnt=Count("id"))
            .filter(cnt__gte=10)
            .exists()
        )

        # 10. Simple Func expression GROUP BY (Lower) + values_list
        q_lower = list(
            JogInvoice.objects.using(alias)
            .annotate(low_status=Lower("status"))
            .values_list("low_status")
            .annotate(cnt=Count("id"))
            .order_by("low_status")
        )

        # 11. Expression-grouped queryset on model with joined Meta.ordering (Permission)
        q_perm_grp = list(
            Permission.objects.using(alias)
            .annotate(
                code_grp=Case(
                    When(codename__startswith="add_", then=Value("add")),
                    default=Value("other"),
                    output_field=CharField(),
                )
            )
            .values("code_grp")
            .annotate(cnt=Count("id"))
            .order_by("code_grp")
        )

        return (
            q_core,
            q_having,
            q_where_on_expr,
            q_where_exact,
            q_uuid,
            q_decimal_tier,
            q_mixed,
            q_post_drop,
            q_post_keep,
            q_cnt,
            q_cnt_having,
            q_cnt_sliced,
            q_exists_true,
            q_exists_false,
            q_lower,
            q_perm_grp,
        )

    res, _, _ = _assert_parity(run_native_groupby, use_direct_wire=use_direct_wire)
    assert res[9] == 3  # buckets: o:1, o:2, p:10
    assert res[10] == 2  # o:1 (2 rows), p:10 (3 rows)
    assert res[11] == 2
    assert res[12] is True
    assert res[13] is False

    # Ungrouped non-agg expression ORDER BY on grouped queryset falls back cleanly to Django
    def run_ungrouped_order_fallback():
        return list(
            JogInvoice.objects.using(alias)
            .annotate(low_s=Lower("status"), up_s=Upper("status"))
            .values("low_s")
            .annotate(cnt=Count("id"))
            .order_by("up_s")
        )

    _assert_parity_allow_fallback(run_ungrouped_order_fallback, use_direct_wire=use_direct_wire)


def _invoice_groups(alias):
    return JogInvoice.objects.using(alias).values("status").annotate(total=Count("id"))


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_grouped_counts_preserve_explicit_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def queries():
        groups = _invoice_groups(alias)
        tickets = JogTicket.objects.using(alias).values("priority").annotate(n=Count("id"))
        by_expr = (
            JogInvoice.objects.using(alias)
            .order_by(F("id") + Value(1))
            .values("status")
            .annotate(total=Count("id"))
        )
        return (
            groups.order_by("id"),
            groups.order_by("-id"),
            groups.order_by("status"),
            groups.order_by("-total"),
            groups.order_by("id")[1:4],
            groups,
            tickets.order_by("department__division__code"),
            groups.order_by("id").distinct(),
            by_expr,
        )

    def counts():
        return tuple(rows.count() for rows in queries())

    expected = tuple(len(rows) for rows in queries())
    assert expected[0] == expected[1] == expected[-1] == 6
    with stochelo.patch_django():
        assert counts() == expected
        with stochelo.direct_driver():
            assert counts() == expected


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_distinct_counts_with_hidden_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def queries():
        totals = _invoice_groups(alias).values_list("total", flat=True).distinct()
        orgs = (
            JogInvoice.objects.using(alias)
            .values("status", "org_id")
            .annotate(n=Count("id"))
            .values_list("org_id", flat=True)
            .distinct()
        )
        return (
            totals.order_by("status", "-archived"),
            totals.order_by("status"),
            totals.order_by(F("status").asc()),
            orgs.order_by("-n"),
            totals.order_by("status", "-archived")[1:6],
        )

    def counts():
        return tuple(rows.count() for rows in queries())

    expected = tuple(len(rows) for rows in queries())
    assert expected == (5, 2, 2, 3, 4)
    with stochelo.patch_django():
        assert counts() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert counts() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


def test_distinct_count_hidden_ordering_async_pg_wire(pg_db):
    def totals():
        return (
            _invoice_groups(pg_db)
            .values_list("total", flat=True)
            .order_by("status", "-archived")
            .distinct()
        )

    expected = len(totals())

    async def count():
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_async_wire_telemetry()
            result = await totals().acount()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 1
            return result

    assert asyncio.run(count()) == expected


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_projected_foreign_key_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        owners = JogDynamicOwner.objects.using(alias)
        ordered = owners.order_by("target", "code")
        selected = owners.values("target", "code")
        return (
            list(selected),
            list(selected.order_by("target", "code")),
            list(ordered.values_list("target", "code")),
            list(ordered.reverse().values_list("target", "code")),
            list(selected.order_by("target").values_list("code", flat=True)),
            list(ordered.values_list("target_id", "code")),
            list(owners.values("target").annotate(n=Count("pk")).order_by("target")),
        )

    expected = scenario()
    assert [r["code"] for r in expected[0]] == ["o1", "o2"]
    assert expected[4] == ["o2", "o1"]
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_combined_foreign_key_ordering_after_projection(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        owners = JogDynamicOwner.objects.using(alias)
        left = owners.filter(code="o1").order_by("-code")
        right = owners.filter(code="o2").order_by("target")
        both = owners.order_by("target")
        combined = left | right
        return (
            list(combined.values_list("target", "code")[:1]),
            list((left ^ right).reverse().values_list("target", "code")),
            list((owners.order_by("-code") & both).values("target", "code")),
            list((left | (right & both)).values_list("target", "code")),
            list((both | left).values_list("target", "code")),
            list((both & owners.order_by()).values_list("target", "code")),
            list(combined.values("target").values_list("code", flat=True)),
            list(combined.order_by("-code").values_list("target", "code")),
        )

    expected = scenario()
    assert expected[0][0][1] == "o1"
    assert expected[6] == ["o2", "o1"]
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_deepcopy_combined_related_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        owners = JogDynamicOwner.objects.using(alias)
        left = owners.filter(code="o1")
        right = owners.filter(code="o2").order_by("target")
        combined = left | right
        copied = deepcopy(combined)
        return (
            list(copied.values_list("code", flat=True)),
            list(copied.values_list("target", "code")),
            list(combined.values_list("code", flat=True)),
        )

    expected = scenario()
    assert expected[0] == expected[2] == ["o2", "o1"]
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


def test_projected_foreign_key_distinct_ordering(pg_db, pg_unified_db, monkeypatch):
    from django.db import ProgrammingError

    monkeypatch.setattr(JogDynamicTarget._meta, "ordering", ["-id"])

    def owners(alias):
        return JogDynamicOwner.objects.using(alias).order_by("target", "pk").distinct("target")

    with pytest.raises(ProgrammingError) as expected:
        list(owners(pg_db))
    selected = list(owners(pg_db).values("target", "code"))

    async def verify():
        async with stochelo.aatomic(using=pg_unified_db):
            with pytest.raises(ProgrammingError) as actual:
                async with stochelo.aatomic(using=pg_unified_db):
                    await owners(pg_unified_db).acount()
            assert actual.value.__cause__.sqlstate == expected.value.__cause__.sqlstate == "42P10"
            rows = owners(pg_unified_db).values("target", "code")
            assert await stochelo.alist(rows) == selected

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ProgrammingError) as actual:
            list(owners(pg_unified_db))
        assert actual.value.__cause__.sqlstate == "42P10"
        asyncio.run(verify())


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_grouped_distinct_default_ordering_projection(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        invoices = _invoice_groups(alias).distinct()
        totals = invoices.values_list("total", flat=True)
        tickets = (
            JogTicket.objects.using(alias)
            .values("department_id")
            .annotate(n=Count("id"))
            .distinct()
        )
        return (
            invoices.count(),
            invoices[2:5].count(),
            invoices[4:].exists(),
            invoices.ordered,
            sorted((row["status"], row["total"]) for row in invoices),
            sorted(totals.iterator(chunk_size=2)),
            sorted(totals.order_by()),
            sorted(totals.order_by("id")),
            sorted(row["n"] for row in tickets.iterator()),
            tickets[3:6].count(),
        )

    expected = scenario()
    page = list(_invoice_groups(alias).distinct()[4:])
    assert len(page) == 2
    expected = (*expected[:2], bool(page), *expected[3:])
    assert expected[:4] == (2, 3, True, False)
    assert expected[5:] == ([1] * 6, [3], [1] * 6, [1] * 6, 3)
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_projecting_many_to_many_preserves_local_order(request, fixture, monkeypatch):
    from stochelo import patch

    alias = request.getfixturevalue(fixture)
    rebuilt = []
    build_order = patch.build_native_order_by

    def tracked(schema, fields, *args, **kwargs):
        rebuilt.append(fields)
        return build_order(schema, fields, *args, **kwargs)

    def local():
        orgs = JogOrg.objects.using(alias).order_by("-name", "pk")
        return (
            list(orgs.values_list("name", "tags__name")),
            list(orgs.reverse().values("id", "tags__id")),
        )

    def joined():
        orgs = JogOrg.objects.using(alias).order_by("tags__name", "id")
        rebuilt.clear()
        return list(orgs.values_list("name", "tags__name"))

    expected = local(), joined()
    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(patch, "build_native_order_by", tracked)
        stochelo.reset_telemetry()
        assert local() == expected[0]
        assert not rebuilt
        assert joined() == expected[1]
        assert rebuilt == [("tags__name", "id")]
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
@pytest.mark.parametrize("path", ["tags__name", "tags__id"])
def test_many_to_many_default_ordering(request, fixture, path, monkeypatch):
    alias = request.getfixturevalue(fixture)
    monkeypatch.setattr(JogOrg._meta, "ordering", [path, "id"])

    def queries():
        orgs = JogOrg.objects.using(alias)
        return (
            orgs.values_list("active").annotate(n=Count("id")),
            orgs.values_list("name", flat=True),
            orgs.reverse().values("name").distinct()[1:],
        )

    def results():
        counts, names, projected = queries()
        return sorted(counts), names.count(), list(names), list(projected)

    counts, names, projected = queries()
    expected_names = list(names)
    assert sorted(counts) == [(False, 1), (True, 3)]
    assert len(expected_names) == 4
    assert expected_names.count("OrgOne") == 2
    assert "OrgEmpty" in expected_names
    expected = sorted(counts), len(expected_names), expected_names, list(projected)

    async def verify():
        async with stochelo.aatomic(using=alias):
            counts, names, projected = queries()
            assert sorted(await stochelo.alist(counts)) == expected[0]
            assert await names.acount() == expected[1]
            assert await stochelo.alist(names) == expected[2]
            assert await stochelo.alist(projected) == expected[3]

    with stochelo.patch_django(), stochelo.direct_driver():
        assert results() == expected
        assert JogOrg.objects.using(alias).order_by().count() == 3
        assert JogOrg.objects.using(alias)[3:].exists()
        if connections[alias].vendor == "postgresql":
            asyncio.run(verify())


def test_grouped_distinct_default_ordering_async_pg_wire(pg_db):
    def grouped():
        return _invoice_groups(pg_db).values_list("total", flat=True).distinct()

    expected = grouped()[2:5].count(), sorted(grouped())

    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_async_wire_telemetry()
            count = await grouped()[2:5].acount()
            totals = sorted([value async for value in grouped()])
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 2
            return count, totals

    assert asyncio.run(scenario()) == expected


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_aggregate_ordering_validation_and_grouping(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        groups = _invoice_groups(alias)
        for expr in (Count("id"), Sum("amount").desc(), Coalesce(Sum("amount"), 0)):
            with pytest.raises(FieldError, match="Using an aggregate in order_by"):
                groups.order_by(expr)
        mixed = groups.order_by(F("amount") + Sum("amount"))
        return mixed.count(), sorted((row["status"], row["total"]) for row in mixed)

    _, selected = scenario()
    expected = len(selected), selected
    assert len(selected) == 5
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            assert scenario() == expected
            stochelo.reset_telemetry()
            named = _invoice_groups(alias).order_by(F("total").desc(), "status")
            assert [row["total"] for row in named] == [3, 3]
            grouped = (
                JogInvoice.objects.using(alias)
                .values("amount")
                .annotate(total=Count("id"))
                .order_by(Coalesce("total", "amount").desc())
            )
            assert [row["total"] for row in grouped] == [2, 1, 1, 1, 1]
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_combined_query_replays_default_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        totals = _invoice_groups(alias).values_list("total", flat=True).distinct()
        explicit = totals.order_by("id")
        cleared = totals.order_by().order_by("id")
        assert explicit.all().query.default_ordering is True
        assert cleared.all().query.default_ordering is False
        ids = JogInvoice.objects.using(alias).order_by().values_list("id", flat=True)
        combined = ids.union(ids).order_by("id")
        assert combined.all().query.default_ordering is (django.VERSION >= (6, 1))
        assert combined.order_by().query.default_ordering is False
        if django.VERSION >= (6, 1):
            if connections[alias].vendor == "sqlite":
                with pytest.raises(DatabaseError, match="ORDER BY"):
                    list(explicit.union(explicit).order_by())
                default_result = None
            else:
                default_result = list(explicit.union(explicit).order_by())
            cleared_result = list(cleared.union(cleared).order_by())
            return default_result, cleared_result
        return list(totals.order_by().union(totals.order_by()).order_by())

    expected = scenario()
    if django.VERSION >= (6, 1):
        assert expected[1] == [3]
        if connections[alias].vendor == "postgresql":
            assert expected[0] == [1] * 6
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            assert scenario() == expected


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_union_exists_offsets(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        base = JogInvoice.objects.using(alias).order_by()
        statuses = base.values_list("status", flat=True)
        ordered = statuses.order_by("-id")
        distinct = statuses.distinct()
        union = statuses.union(ordered)
        return (
            union.exists(),
            union[1:].exists(),
            statuses.union(ordered, all=True)[1:].exists(),
            statuses.union(statuses.union(ordered))[1:].exists(),
            statuses.union(statuses, ordered)[2:].exists(),
            distinct.union(distinct)[1:].exists(),
            distinct.union(distinct)[2:].exists(),
            statuses.union(distinct, all=True)[7:].exists(),
            base.distinct().union(base.distinct())[1:].exists(),
            statuses.union(statuses.none())[1:].exists(),
            statuses.union(statuses.none()).order_by()[:5].count(),
            statuses.union(statuses).order_by().count(),
        )

    invoices = JogInvoice.objects.using(alias).order_by()
    statuses = list(invoices.values_list("status", flat=True))
    assert len(statuses) == 6 and len(set(statuses)) == 2
    expected = (True, True, True, True, False, True, False, True, True, True, 2, 2)
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_nested_union_exists_selected_fields(request, fixture):
    alias = request.getfixturevalue(fixture)
    pg = connections[alias].vendor == "postgresql"

    def scenario():
        names = JogInvoice.objects.using(alias).order_by().values_list("status", flat=True).distinct()
        intersection = names.intersection(names).order_by()
        assert names.union(intersection)[1:].exists()
        if pg:
            inner = names.union(names).order_by()[1:2]
            assert names.union(inner).exists()
            assert names.union(inner)[1:].exists()
            assert not names.union(inner)[2:].exists()
            assert names[:1].union(inner).exists()
        assert names.union(names.union(names).order_by())[1:].exists()

    statuses = JogInvoice.objects.using(alias).order_by().values_list("status", flat=True)
    assert len(set(statuses)) == 2
    with stochelo.patch_django():
        scenario()
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            scenario()
            assert stochelo.get_telemetry().fallback_executions == 0

    if pg:
        def mixed_fields():
            rows = JogInvoice.objects.using(alias).order_by().distinct()
            fields = tuple(f.attname for f in JogInvoice._meta.concrete_fields)
            implicit = rows.values_list()
            inner = rows.values_list(*fields).union(implicit).order_by()[:2]
            return implicit.union(inner)

        assert list(mixed_fields().order_by())
        with stochelo.patch_django(), stochelo.direct_driver():
            assert mixed_fields().exists()


def test_nested_union_exists_selected_fields_async_pg_wire(pg_db):
    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            names = JogInvoice.objects.using(pg_db).order_by().values_list("status", flat=True).distinct()
            inner = names.union(names).order_by()[1:2]
            stochelo.reset_async_wire_telemetry()
            assert await names[:1].union(inner).aexists()
            assert await names.union(inner)[1:].aexists()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 2

    asyncio.run(scenario())


def _invoice_sets(alias):
    rows = JogInvoice.objects.using(alias).order_by()
    return rows.filter(amount__in=[50, 100]), rows.filter(amount=25)


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_projected_set_exists(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        left, right = _invoice_sets(alias)
        diff = left.difference(right).order_by().values_list("status", flat=True)
        common = left.intersection(right).order_by().values("status")
        first, second = left.values("status"), right.values("status")
        return (
            diff.exists(),
            diff[1:].exists(),
            diff[2:].exists(),
            common.exists(),
            common.none().exists(),
            first.difference(second).exists(),
            first.intersection(second).exists(),
            list(diff),
            list(common),
        )

    left, right = _invoice_sets(alias)
    assert set(left.values_list("status", flat=True)) == {"open"}
    assert set(right.values_list("status", flat=True)) == {"open"}
    has_slice = bool(left.distinct().difference(right).values("status")[:1])
    expected = (False, False, False, True, False, False, True, [], [{"status": "open"}])
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0
            left, right = _invoice_sets(alias)
            assert left.distinct().difference(right).values("status")[:1].exists() is has_slice


def test_projected_set_exists_async_pg_wire(pg_db):
    left, right = _invoice_sets(pg_db)
    has_second = bool(left.difference(right).values("status")[1:])
    has_common = bool(left.intersection(right).values_list("status", flat=True))

    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            left, right = _invoice_sets(pg_db)
            stochelo.reset_async_wire_telemetry()
            assert await left.difference(right).values("status")[1:].aexists() is has_second
            common = left.intersection(right).values_list("status", flat=True)
            assert await common.aexists() is has_common
            assert not await left.difference(right).order_by().values("status").aexists()
            assert await common.order_by().aexists()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 4

    asyncio.run(scenario())


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_reverse_unordered_queryset(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        invoices = JogInvoice.objects.using(alias)
        reversed_rows = invoices.order_by().reverse()
        statuses = reversed_rows.values_list("status", flat=True).distinct()
        ids = invoices.reverse().order_by().values_list("id", flat=True)
        return (
            reversed_rows.ordered,
            sorted(statuses.all()),
            statuses.count(),
            reversed_rows.values("status").annotate(total=Count("id")).count(),
            list(reversed_rows.order_by("amount", "id").values_list("id", flat=True)),
            reversed_rows.union(invoices.order_by()).count(),
            (ids.first(), ids.last()) if django.VERSION < (6, 1) else (),
        )

    expected = scenario()
    assert expected[:4] == (False, ["closed", "open"], 2, 2)
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "pg_db"])
def test_reverse_combined_projection(request, fixture):
    alias = request.getfixturevalue(fixture)
    rows = JogInvoice.objects.using(alias).order_by("-id")
    ids = list(rows.values_list("id", flat=True))
    statuses = list(rows.values_list("status", flat=True))

    def scenario():
        base = JogInvoice.objects.using(alias).order_by()
        combined = base.union(base)
        projected = combined.reverse().order_by().values_list("status", flat=True)
        restored = base.union(base).reverse().order_by().values_list("status", flat=True).reverse()
        return (
            list(base.reverse().union(base).order_by("id").values_list("id", flat=True)),
            list(combined.reverse().order_by("id").values_list("id", flat=True)),
            list(projected.order_by("id")),
            list(restored.order_by("id")),
        )

    expected = scenario()
    assert expected == (ids, ids, statuses, statuses[::-1])
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        assert scenario() == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_projected_combination_default_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        base = JogInvoice.objects.using(alias).order_by()
        combined = base.union(base)
        names = combined.values_list("status", flat=True)
        counts = names.count(), names[:4].count()
        rows = list(names)
        values = list(combined.reverse().values("status"))
        if django.VERSION < (6, 1):
            return counts, sorted(rows), sorted(row["status"] for row in values)
        left, right = _invoice_sets(alias)
        diff = left.difference(right).values_list("status", flat=True)
        return (
            counts,
            rows,
            [row["status"] for row in values],
            list(combined.values_list("status", flat=True).order_by("status")),
            diff[:1].count(),
            list(diff),
        )

    expected = scenario()
    if django.VERSION < (6, 1):
        assert expected == ((2, 2), ["closed", "open"], ["closed", "open"])
    else:
        statuses = list(JogInvoice.objects.using(alias).order_by("id").values_list("status", flat=True))
        assert expected[1:] == (statuses, statuses[::-1], ["closed", "open"], 1, ["open"] * 2)
        expected = ((len(statuses), len(statuses[:4])), *expected[1:])
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_projected_combination_default_ordering_tuples(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        base = JogInvoice.objects.using(alias).order_by()
        combined = base.union(base)
        return (
            list(combined.order_by("id").values_list("status")),
            list(combined.values_list("status", "pk").order_by("id")),
            list(combined.values_list("status").order_by("archived", "id")),
            list(combined.values_list("status").order_by("org_uuid", "cost", "pk", "id")),
            list(combined.values_list("status", flat=True).order_by("cost", "id")),
            list(combined.values("status").order_by("cost", "id")),
        )

    def invalid():
        base = JogInvoice.objects.using(alias).order_by()
        for fields in (("status", "status"), (F("status"),)):
            with pytest.raises(NotSupportedError):
                base.union(base).values_list(*fields)

    rows = JogInvoice.objects.using(alias)
    expected = (
        list(rows.order_by("id").values_list("status")),
        list(rows.order_by("id").values_list("status", "pk")),
        list(rows.order_by("archived", "id").values_list("status")),
        list(rows.order_by("org_uuid", "cost", "pk", "id").values_list("status")),
        list(rows.order_by("cost", "id").values_list("status", flat=True)),
        list(rows.order_by("cost", "id").values("status")),
    )
    invalid()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        actual = scenario()
        assert actual == expected
        assert all(len(row) == 1 for row in actual[3])
        if fixture != "sqlite_db":
            assert stochelo.get_wire_telemetry().direct_wire_executions == 3
        assert stochelo.get_telemetry().fallback_executions == 0
        invalid()


def test_projected_combination_default_ordering_async_pg_wire(pg_db):
    base = JogInvoice.objects.using(pg_db).order_by()
    expected = list(base.order_by("id").values_list("status"))

    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = JogInvoice.objects.using(pg_db).order_by()
            combined = rows.union(rows).order_by("id")
            stochelo.reset_async_wire_telemetry()
            tuples = [row async for row in combined.values_list("status")]
            flat = [row async for row in combined.values_list("status", flat=True)]
            values = [row async for row in combined.values("status")]
            named = [tuple(row) async for row in combined.values_list("status", named=True)]
            assert tuples == expected
            assert flat == [row[0] for row in expected]
            assert values == [{"status": row[0]} for row in expected]
            assert named == expected
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 4

    asyncio.run(scenario())


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_combined_first_last_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        rows = JogInvoice.objects.using(alias).order_by()
        keys = rows.values_list("pk", flat=True)
        all_keys = sorted(keys)
        union = keys.union(keys)
        assert union.first() == all_keys[0]
        assert union.last() == all_keys[-1]
        if django.VERSION >= (6, 1):
            assert list(union.reverse()) == all_keys[::-1]
            assert union[1:4].count() == 3
        statuses = rows.filter(status="open").values_list("status", flat=True)
        combined = statuses.union(statuses)
        cleared = combined.order_by()
        assert not cleared.ordered
        assert combined.ordered == (django.VERSION >= (6, 1))
        with pytest.raises(DatabaseError):
            combined.first()
        with pytest.raises(TypeError):
            cleared[:1].last()
        projected = rows.intersection(rows).order_by().values_list("id", flat=True)
        if django.VERSION < (6, 1):
            with pytest.raises(DatabaseError):
                cleared.first()
            with pytest.raises(DatabaseError):
                cleared.last()
            with pytest.raises(TypeError):
                projected[1:3].first()
        else:
            assert cleared.first() == "open"
            assert cleared.last() == "open"
            assert cleared[:1].first() == "open"
            assert projected[1:3].first() in set(projected)
            assert combined.ordered

    scenario()
    with stochelo.patch_django():
        scenario()
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            scenario()
            if django.VERSION >= (6, 1):
                assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Cleared ordering affects first and last in Django 6.1")
def test_combined_first_last_ordering_async_pg_wire(pg_db):
    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = JogInvoice.objects.using(pg_db).filter(status="open").order_by()
            statuses = rows.values_list("status", flat=True)
            cleared = statuses.union(statuses).order_by()
            stochelo.reset_async_wire_telemetry()
            assert await cleared[:1].afirst() == "open"
            assert await cleared.alast() == "open"
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_sliced_combined_in_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario(patched=False):
        rows = JogInvoice.objects.using(alias).order_by()
        original = list(rows.order_by("id").values_list("status", flat=True))
        keys = rows.values("id")
        combined = keys.union(keys)
        with pytest.raises(DatabaseError):
            with transaction.atomic(using=alias):
                rows.filter(id__in=combined.order_by("-pk")[:1]).update(status="changed")
                transaction.set_rollback(True, using=alias)
        assert list(rows.order_by("id").values_list("status", flat=True)) == original
        with pytest.raises(DatabaseError):
            list(rows.filter(Q(id__in=combined.order_by(F("pk").desc())[:1]) | Q(pk=0)))
        page = rows.union(rows).values_list("pk").order_by("id")[1:3]
        if patched:
            keys = list(rows.order_by("id").values_list("id", flat=True))
            remaining = rows.exclude(pk__in=page).order_by("id").values_list("id", flat=True)
            assert list(remaining) == keys[:1] + keys[3:]
        else:
            with pytest.raises(DatabaseError):
                list(rows.exclude(pk__in=page))
        if django.VERSION >= (6, 1):
            statuses = rows.values("status")
            with pytest.raises(DatabaseError):
                rows.filter(status__in=statuses.union(statuses)[:1]).count()

    scenario()
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(patched=True)
        rows = JogInvoice.objects.using(alias).order_by()
        keys = rows.values("id")
        combined = keys.union(keys)
        stochelo.reset_telemetry()
        assert rows.filter(id__in=combined.order_by("-id")[:2]).count() == 2
        assert rows.filter(id__in=combined.order_by("pk")).count() == 6
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["pg_db", "pg_unified_db"])
def test_sliced_combined_in_ordering_nested(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario(patched=False):
        rows = JogInvoice.objects.using(alias).order_by()
        leaf = rows.values("id")
        invalid = leaf.union(leaf).order_by("pk")[1:3]
        with pytest.raises(DatabaseError):
            list(rows.filter(id__in=leaf.union(invalid)))
        projected = rows.union(rows).values("id").order_by("pk")[1:3]
        repeated = projected.intersection(projected).order_by("id")
        with transaction.atomic(using=alias):
            if patched:
                selected = rows.filter(id__in=repeated).order_by("id").values_list("id", flat=True)
                assert list(selected) == list(rows.order_by("id").values_list("id", flat=True)[1:3])
            else:
                with pytest.raises(IndexError):
                    list(rows.filter(id__in=repeated))
            assert rows.count() == 6
        statuses = rows.union(rows).values("status").union(rows.values("status"))
        assert rows.filter(status__in=statuses).count() == 6

    scenario()
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(patched=True)


def test_sliced_combined_in_ordering_async_pg_wire(pg_db):
    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = JogInvoice.objects.using(pg_db).order_by()
            keys = rows.values("id")
            invalid = keys.union(keys).order_by("pk")[:1]
            with pytest.raises(DatabaseError):
                await rows.filter(id__in=invalid).aupdate(status=F("status"))
            stochelo.reset_async_wire_telemetry()
            valid = keys.union(keys).order_by("id")[:1]
            assert await rows.filter(id__in=valid).acount() == 1
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 1

    asyncio.run(scenario())


def test_union_exists_async_pg_wire(pg_db):
    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = JogInvoice.objects.using(pg_db).order_by().values_list("id", flat=True)
            stochelo.reset_async_wire_telemetry()
            assert await rows.union(rows).aexists()
            assert await rows.union(rows)[1:].aexists()
            assert await rows.union(rows, all=True)[1:].aexists()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_combined_count_exists_branch_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)
    sqlite = connections[alias].vendor == "sqlite"

    def scenario():
        grouped = _invoice_groups(alias)
        by_id = grouped.order_by("id")
        by_status = grouped.order_by()
        difference = by_id.difference(by_status)
        intersection = by_id.intersection(by_status)
        combined = by_id.union(by_status)
        if sqlite and django.VERSION < (6, 1):
            for op in (combined.count, difference.exists, intersection[1:].exists):
                with pytest.raises(DatabaseError, match="ORDER BY"):
                    op()
            return
        return (
            combined.count(),
            difference.count(),
            difference.exists(),
            intersection[1:].exists(),
            combined.exists(),
        )

    expected = scenario()
    if django.VERSION >= (6, 1):
        assert expected == (2, 0, False, True, True)
    elif not sqlite:
        assert expected == (4, 2, True, False, True)
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            assert stochelo.get_telemetry().fallback_executions == 0


def test_combined_count_exists_async_pg_wire(pg_db):
    def difference():
        grouped = _invoice_groups(pg_db)
        return grouped.order_by("id").difference(grouped.order_by())

    expected = difference().count(), difference().exists()

    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            combined = difference()
            stochelo.reset_async_wire_telemetry()
            result = await combined.acount(), await combined.aexists()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 2
            return result

    assert asyncio.run(scenario()) == expected


@pytest.mark.parametrize("fixture", ["sqlite_db", "sqlite_unified_db", "pg_db", "pg_unified_db"])
def test_combined_query_restores_child_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)
    sqlite = connections[alias].vendor == "sqlite"

    def scenario():
        statuses = JogInvoice.objects.using(alias).values_list("status", flat=True)
        base = statuses.order_by()
        ordered = base.order_by("id")
        mixed = base.union(ordered)
        outer = ordered.union(ordered).order_by("status")
        if sqlite and django.VERSION < (6, 1):
            for qs in (mixed, outer):
                with pytest.raises(DatabaseError, match="ORDER BY"):
                    list(qs)
            return
        return sorted(mixed.order_by()), list(outer.all()), outer[:1].count()

    def grouped():
        totals = _invoice_groups(alias).values_list("total", flat=True)
        return sorted(totals.order_by().union(totals.order_by("id")).order_by())

    expected = scenario()
    if django.VERSION >= (6, 1):
        assert expected == (["closed", "open"], ["closed", "open"], 1)
    if sqlite:
        with pytest.raises(DatabaseError, match="ORDER BY"):
            grouped()
    else:
        expected_grouped = grouped()
        assert expected_grouped == ([3] if django.VERSION >= (6, 1) else [1, 3])
    with stochelo.patch_django():
        assert scenario() == expected
        with stochelo.direct_driver():
            stochelo.reset_telemetry()
            assert scenario() == expected
            if sqlite:
                with pytest.raises(DatabaseError, match="ORDER BY"):
                    grouped()
            else:
                assert grouped() == expected_grouped
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("fixture", ["sqlite_db", "pg_db"])
def test_combined_query_restores_nested_ordering(request, fixture):
    alias = request.getfixturevalue(fixture)

    def scenario():
        base = JogInvoice.objects.using(alias).order_by().values_list("status", flat=True)
        inner = base.union(base)
        ordered = inner.order_by("status")
        outer = base.union(ordered).order_by("status")
        if django.VERSION >= (6, 1):
            assert outer.exists()
            assert outer.count() == 2
            for evaluate in (lambda: list(outer), lambda: outer[:1].count()):
                with pytest.raises(DatabaseError, match="ORDER BY"):
                    evaluate()
            disabled = inner.order_by().order_by("status")
            assert list(base.union(disabled).order_by("status")) == ["closed", "open"]
            assert list(ordered) == ["closed", "open"]
        if connections[alias].vendor == "sqlite":
            limited = base[:1].union(base).order_by()
            for evaluate in (lambda: list(limited.none()), lambda: limited[:0].exists()):
                with pytest.raises(DatabaseError, match="LIMIT/OFFSET"):
                    evaluate()

    scenario()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        scenario()
        assert stochelo.get_telemetry().fallback_executions == 0


def test_grouped_counts_async_pg_wire(pg_db):
    expected = len(_invoice_groups(pg_db).order_by("-id"))

    async def count():
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_async_wire_telemetry()
            result = await _invoice_groups(pg_db).order_by("-id").acount()
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 1
            return result

    assert asyncio.run(count()) == expected


@pytest.mark.parametrize("projection", ["values", "values_list"])
def test_chained_projection_annotation_mask(sqlite_db, projection):
    def scenario():
        base = JogInvoice.objects.using(sqlite_db).order_by("id").annotate(
            kept=F("amount"), hidden=F("status")
        )
        projected = getattr(base, projection)("kept")
        errors = []
        for select in (projected.values, projected.values_list):
            with pytest.raises(FieldError) as exc:
                select("hidden")
            errors.append(str(exc.value))
        with pytest.raises(FieldError) as exc:
            projected.aggregate(n=Count("hidden"))
        errors.append(str(exc.value))
        return (
            errors,
            list(projected.values()),
            list(projected.values_list()),
            list(projected.filter(hidden__isnull=False)),
            list(projected.annotate(hidden=F("hidden")).values("hidden")),
            list(base.values("hidden")),
        )

    expected = scenario()
    with stochelo.patch_django():
        assert scenario() == expected


@pytest.mark.parametrize("projection", ["values", "values_list"])
def test_projection_replaces_existing_annotation(sqlite_db, projection):
    def scenario():
        invoices = JogInvoice.objects.using(sqlite_db).order_by("id")
        projected = getattr(invoices, projection)("id").annotate(label=Value(1))
        hidden = projected.alias(label=Value(2))
        return (
            list(projected.annotate(label=Value(3))),
            list(hidden),
            list(hidden.annotate(label=F("label"))),
            list(projected),
        )

    expected = scenario()
    with stochelo.patch_django():
        assert scenario() == expected


def test_jog_feature2_sqlite(sqlite_db):
    _run_expr_groupby_suite(sqlite_db, use_direct_wire=False)


def test_jog_feature2_sqlite_unified(sqlite_unified_db):
    _run_expr_groupby_suite(sqlite_unified_db, use_direct_wire=True)


def test_jog_feature2_pg(pg_db):
    _run_expr_groupby_suite(pg_db, use_direct_wire=False)


def test_jog_feature2_pg_unified(pg_unified_db):
    _run_expr_groupby_suite(pg_unified_db, use_direct_wire=True)


# =============================================================================
# Feature 3: Multi-Hop M2M & Reverse Relation PK Selection in values()/values_list()
# =============================================================================


def _run_multihop_m2m_values_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    def _sort_rows(rows):
        return sorted(rows, key=lambda r: tuple("" if v is None else str(v) for v in r))

    def run_native_m2m_values():
        # 1. Direct values() / values_list() across FK -> M2M (includes NULL FK & empty M2M!)
        m_tags_vals = _sort_rows(
            (r["handle"], r["org__tags"])
            for r in JogMember.objects.using(alias).values("handle", "org__tags")
        )
        m_tags_flat = sorted(
            JogMember.objects.using(alias).values_list("org__tags", flat=True),
            key=lambda v: (-1 if v is None else v),
        )
        m_tags_distinct = sorted(
            JogMember.objects.using(alias)
            .values_list("org__tags", flat=True)
            .order_by()
            .distinct(),
            key=lambda v: (-1 if v is None else v),
        )

        # 2. Multi-hop FK -> UUID M2M PK selection
        m_uuid_tags = _sort_rows(
            (r["handle"], r["org__uuid_tags"])
            for r in JogMember.objects.using(alias).values("handle", "org__uuid_tags")
        )

        # 3. Multi-hop FK -> reverse FK PK selection
        m_projects = _sort_rows(
            (r["handle"], r["org__projects"])
            for r in JogMember.objects.using(alias).values("handle", "org__projects")
        )

        # 4. Multi-hop FK -> reverse O2O with primary_key=True (must return None when profile absent!)
        m_profiles = _sort_rows(
            (r["handle"], r["org__profile"])
            for r in JogMember.objects.using(alias).values("handle", "org__profile")
        )

        # 5. Subquery usage: Q(Exists(...), pk__in=Member.objects.filter(...).values("org__tags"))
        tags_in_active = list(
            JogTag.objects.using(alias)
            .filter(
                Q(
                    Exists(
                        JogOrg.objects.using(alias).filter(active=True, tags=OuterRef("pk"))
                    ),
                    pk__in=JogMember.objects.using(alias)
                    .filter(org__active=True)
                    .values("org__tags"),
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        )

        # 6. Nullable FK + empty M2M in pk__in subquery
        tags_in_all_members = list(
            JogTag.objects.using(alias)
            .filter(pk__in=JogMember.objects.using(alias).values("org__tags"))
            .order_by("id")
            .values_list("name", flat=True)
        )

        # 7. UUID pk__in multi-hop M2M subquery
        uuid_tags_in = list(
            JogUuidTag.objects.using(alias)
            .filter(
                pk__in=JogMember.objects.using(alias)
                .filter(org__active=True)
                .values("org__uuid_tags")
            )
            .order_by("name")
            .values_list("name", flat=True)
        )

        # 8. Reverse FK pk__in multi-hop subquery
        projects_in = list(
            JogProject.objects.using(alias)
            .filter(
                pk__in=JogMember.objects.using(alias)
                .filter(org__active=True)
                .values("org__projects")
            )
            .order_by("id")
            .values_list("title", flat=True)
        )

        return (
            m_tags_vals,
            m_tags_flat,
            m_tags_distinct,
            m_uuid_tags,
            m_projects,
            m_profiles,
            tags_in_active,
            tags_in_all_members,
            uuid_tags_in,
            projects_in,
        )

    res, _, _ = _assert_parity(run_native_m2m_values, use_direct_wire=use_direct_wire)
    # Verify bob (OrgEmpty -> no profile) and dave (org=None) both have None for org__profile!
    profiles_by_handle = dict(res[5])
    assert profiles_by_handle["bob"] is None
    assert profiles_by_handle["dave"] is None
    assert profiles_by_handle["alice"] is not None
    assert res[6] == ["urgent", "backend"]
    assert res[8] == ["u-alpha", "u-beta"]
    assert res[9] == ["Proj1", "Proj2"]

    # Negated pk__in over nullable multi-hop M2M subquery matches stock Django 3VL exactly
    def run_negated_nullable_in_subq():
        with_nulls = list(
            JogTag.objects.using(alias)
            .exclude(
                pk__in=JogMember.objects.using(alias)
                .filter(org__active=True)
                .values("org__tags")
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        without_nulls = list(
            JogTag.objects.using(alias)
            .exclude(
                pk__in=JogMember.objects.using(alias)
                .filter(org__active=True, org__tags__isnull=False)
                .values("org__tags")
            )
            .order_by("id")
            .values_list("name", flat=True)
        )
        return with_nulls, without_nulls

    excl_with_nulls, excl_without_nulls = _assert_parity_allow_fallback(
        run_negated_nullable_in_subq, use_direct_wire=use_direct_wire
    )
    assert excl_with_nulls == []
    assert excl_without_nulls == ["unused"]


def test_jog_feature3_sqlite(sqlite_db):
    _run_multihop_m2m_values_suite(sqlite_db, use_direct_wire=False)


def test_jog_feature3_sqlite_unified(sqlite_unified_db):
    _run_multihop_m2m_values_suite(sqlite_unified_db, use_direct_wire=True)


def test_jog_feature3_pg(pg_db):
    _run_multihop_m2m_values_suite(pg_db, use_direct_wire=False)


def test_jog_feature3_pg_unified(pg_unified_db):
    _run_multihop_m2m_values_suite(pg_unified_db, use_direct_wire=True)


def _run_having_ungrouped_column_suite(alias: str, *, use_direct_wire: bool = False) -> None:
    projects = JogProject.objects.using(alias).annotate(n=Count("org__members"))
    orgs = JogOrg.objects.using(alias)

    def read_having_results() -> tuple:
        joined = projects.filter(n__lte=F("org__id"))
        return (
            [(p.pk, p.n) for p in joined.order_by("pk")],
            joined.count(),
            joined.exists(),
            list(projects.filter(n__lte=F("org__id") + 0).order_by("pk").values_list("pk", "n")),
            list(
                orgs.values("active")
                .annotate(n=Count("members"))
                .filter(n__lte=F("id"))
                .order_by("active", "n")
            ),
        )

    results = _assert_parity_allow_fallback(read_having_results, use_direct_wire=use_direct_wire)
    assert all(results)

    def read_grouped_having() -> list:
        annotated = orgs.values("id").annotate(n=Count("members"))
        return list(annotated.filter(n__lte=F("id")).order_by("id"))

    _assert_parity(read_grouped_having, use_direct_wire=use_direct_wire)


def test_having_ungrouped_column_sqlite(sqlite_db):
    _run_having_ungrouped_column_suite(sqlite_db, use_direct_wire=False)


def test_having_ungrouped_column_sqlite_unified(sqlite_unified_db):
    _run_having_ungrouped_column_suite(sqlite_unified_db, use_direct_wire=True)


def test_having_ungrouped_column_pg(pg_db):
    _run_having_ungrouped_column_suite(pg_db, use_direct_wire=False)


def test_having_ungrouped_column_pg_unified(pg_unified_db):
    _run_having_ungrouped_column_suite(pg_unified_db, use_direct_wire=True)
