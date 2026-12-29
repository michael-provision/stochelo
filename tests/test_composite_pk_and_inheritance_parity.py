"""Parity tests for composite primary keys, proxy models, and multi-table
inheritance across SQLite and live PostgreSQL 18.

Verifies exact result parity against stock Django and asserts native execution
telemetry (zero fallbacks on supported paths, safe fallback on custom methods,
unsupported lookups, and MTI/cascade deletes).
"""

import asyncio
from itertools import count
import os
import sqlite3

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-composite-pk-inheritance-parity",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldDoesNotExist, FieldError, ObjectDoesNotExist
from django.db import DatabaseError, IntegrityError, connections, models, transaction
from django.db.models.expressions import OutputFieldIsNoneError
from django.db.models import Count, F, OuterRef, Q, Subquery, Sum, Value
import pytest

import stochelo


# =============================================================================
# Section 1: Composite Primary Key + ForeignObject models
# =============================================================================


class CpiTenant(models.Model):
    id = models.SmallAutoField(primary_key=True)
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_tenant"
        ordering = ["id"]


class CpiUser(models.Model):
    pk = models.CompositePrimaryKey("tenant_id", "id")
    tenant = models.ForeignKey(CpiTenant, on_delete=models.CASCADE, related_name="users")
    id = models.SmallIntegerField()
    email = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_user"
        ordering = ["tenant_id", "id"]


class CpiTextKey(models.Model):
    code = models.CharField(max_length=12, primary_key=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_text_key"


_key_values = count(1)


class CpiAllocatedKey(models.Model):
    number = models.IntegerField(primary_key=True, default=_key_values.__next__)
    sequence = models.IntegerField(default=_key_values.__next__)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_allocated_key"


class CpiImplicitKey(models.Model):
    pk = models.CompositePrimaryKey("number", "code")
    number = models.IntegerField(default=0)
    code = models.CharField(max_length=12)
    label = models.CharField(max_length=12, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_implicit_key"


class CpiDatabaseKey(models.Model):
    number = models.IntegerField(primary_key=True, db_default=24)
    label = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_database_key"


class CpiDefaultKey(models.Model):
    pk = models.CompositePrimaryKey("tenant_id", "number")
    tenant_id = models.IntegerField()
    number = models.IntegerField(db_default=1)
    label = models.CharField(max_length=16)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_default_key"


class CpiComment(models.Model):
    pk = models.CompositePrimaryKey("tenant_id", "id")
    tenant = models.ForeignKey(CpiTenant, on_delete=models.CASCADE, related_name="comments")
    id = models.SmallIntegerField()
    user_id = models.SmallIntegerField(null=True)
    user = models.ForeignObject(
        CpiUser,
        on_delete=models.CASCADE,
        from_fields=("tenant_id", "user_id"),
        to_fields=("tenant_id", "id"),
        related_name="comments",
        null=True,
    )
    user_id_first = models.ForeignObject(
        CpiUser,
        on_delete=models.CASCADE,
        from_fields=("user_id", "tenant_id"),
        to_fields=("id", "tenant_id"),
        related_name="+",
        null=True,
    )
    text = models.CharField(max_length=128, default="")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_comment"
        ordering = ["tenant_id", "id"]


# =============================================================================
# Section 2: Proxy models (standard + custom overrides)
# =============================================================================


class CpiArticle(models.Model):
    title = models.CharField(max_length=64)
    priority = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_article"
        ordering = ["id"]


class CpiArticleProxy(CpiArticle):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-priority", "title"]


class CpiReview(models.Model):
    summary = models.CharField(max_length=64)
    proxy_article = models.ForeignKey(
        CpiArticleProxy,
        on_delete=models.SET_NULL,
        null=True,
        related_name="reviews",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_review"
        ordering = ["id"]


class CpiCustomSaveProxy(CpiArticle):
    class Meta:
        app_label = "contenttypes"
        proxy = True

    def save(self, *args, **kwargs):
        if not self.title.startswith("[saved] "):
            self.title = f"[saved] {self.title}"
        return super().save(*args, **kwargs)


class CpiCustomDeleteProxy(CpiArticle):
    deleted_titles: list[str] = []

    class Meta:
        app_label = "contenttypes"
        proxy = True

    def delete(self, *args, **kwargs):
        CpiCustomDeleteProxy.deleted_titles.append(self.title)
        return super().delete(*args, **kwargs)


class CpiCustomInitProxy(CpiArticle):
    class Meta:
        app_label = "contenttypes"
        proxy = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.init_marker = "custom-init"


class CpiCustomFromDbProxy(CpiArticle):
    class Meta:
        app_label = "contenttypes"
        proxy = True

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        obj = super().from_db(db, field_names, values, **kwargs)
        obj.from_db_marker = f"loaded:{obj.title}"
        return obj


class CpiNote(models.Model):
    body = models.CharField(max_length=64)
    rank = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_note"
        ordering = ["id"]


class CpiNoteProxy(CpiNote):
    class Meta:
        app_label = "contenttypes"
        proxy = True
        ordering = ["-rank", "body"]


# =============================================================================
# Section 3: Multi-Table Inheritance (linear, multi-parent, diamond, proxy)
# =============================================================================


class CpiPlace(models.Model):
    name = models.CharField(max_length=64)
    address = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_place"
        ordering = ["id"]


class CpiPlaceProxy(CpiPlace):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class CpiRestaurant(CpiPlace):
    serves_pizza = models.BooleanField(default=False)
    cuisine = models.CharField(max_length=32, default="general")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_restaurant"
        ordering = ["cpiplace_ptr_id"]


class CpiItalianRestaurant(CpiRestaurant):
    serves_gnocchi = models.BooleanField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_italian_restaurant"
        ordering = ["cpirestaurant_ptr_id"]


class CpiChef(models.Model):
    place = models.OneToOneField(CpiPlace, on_delete=models.CASCADE, related_name="chef")
    full_name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_chef"
        ordering = ["id"]


class CpiCustomMtiChild(CpiPlace):
    badge = models.CharField(max_length=32, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_custom_mti_child"
        ordering = ["cpiplace_ptr_id"]

    def save(self, *args, **kwargs):
        if not self.badge.startswith("custom:"):
            self.badge = f"custom:{self.badge}"
        return super().save(*args, **kwargs)


class CpiBaseA(models.Model):
    a_id = models.AutoField(primary_key=True)
    label_a = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_base_a"
        ordering = ["a_id"]


class CpiBaseB(models.Model):
    b_id = models.AutoField(primary_key=True)
    label_b = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_base_b"
        ordering = ["b_id"]


class CpiMultiChild(CpiBaseA, CpiBaseB):
    child_note = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_multi_child"
        ordering = ["cpibasea_ptr_id"]


class CpiGrandBase(models.Model):
    root_name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_grand_base"
        ordering = ["id"]


class CpiLeftBranch(CpiGrandBase):
    left_ptr = models.OneToOneField(
        CpiGrandBase,
        on_delete=models.CASCADE,
        parent_link=True,
        primary_key=True,
    )
    left_val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_left_branch"
        ordering = ["left_ptr_id"]


class CpiRightBranch(CpiGrandBase):
    right_ptr = models.OneToOneField(
        CpiGrandBase,
        on_delete=models.CASCADE,
        parent_link=True,
        primary_key=True,
    )
    right_val = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_right_branch"
        ordering = ["right_ptr_id"]


class CpiDiamondLeaf(CpiLeftBranch, CpiRightBranch):
    leaf_tag = models.CharField(max_length=32, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_diamond_leaf"
        ordering = ["cpileftbranch_ptr_id"]


class CpiTag(models.Model):
    code = models.CharField(max_length=32)
    multi_child = models.ForeignKey(
        CpiMultiChild,
        on_delete=models.SET_NULL,
        null=True,
        related_name="tags",
    )
    diamond_leaf = models.ForeignKey(
        CpiDiamondLeaf,
        on_delete=models.SET_NULL,
        null=True,
        related_name="tags",
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cpi_tag"
        ordering = ["code", "id"]


CONCRETE_MODELS = (
    CpiTenant,
    CpiUser,
    CpiTextKey,
    CpiAllocatedKey,
    CpiImplicitKey,
    CpiDatabaseKey,
    CpiDefaultKey,
    CpiComment,
    CpiArticle,
    CpiReview,
    CpiNote,
    CpiPlace,
    CpiRestaurant,
    CpiItalianRestaurant,
    CpiChef,
    CpiCustomMtiChild,
    CpiBaseA,
    CpiBaseB,
    CpiMultiChild,
    CpiGrandBase,
    CpiLeftBranch,
    CpiRightBranch,
    CpiDiamondLeaf,
    CpiTag,
)
ALL_TABLES = tuple(m._meta.db_table for m in CONCRETE_MODELS)


# =============================================================================
# Test Harness Helpers
# =============================================================================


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
        connections[alias].close()
    except Exception:
        pass
    try:
        del connections._connections.__dict__[alias]
    except Exception:
        pass


def _drop_tables(alias: str, is_pg: bool) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in reversed(ALL_TABLES):
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}"{suffix}')


def _recreate_tables(alias: str, is_pg: bool) -> None:
    _drop_tables(alias, is_pg=is_pg)
    with connections[alias].schema_editor() as se:
        for model_cls in CONCRETE_MODELS:
            se.create_model(model_cls)


def _seed_read_data(alias: str) -> dict:
    t1 = CpiTenant.objects.using(alias).create(name="tenant-alpha")
    t2 = CpiTenant.objects.using(alias).create(name="tenant-beta")

    u1 = CpiUser.objects.using(alias).create(tenant=t1, id=1, email="alice@t1.example")
    u2 = CpiUser.objects.using(alias).create(tenant=t1, id=2, email="bob@t1.example")
    u3 = CpiUser.objects.using(alias).create(tenant=t2, id=1, email="carol@t2.example")
    u4 = CpiUser.objects.using(alias).create(tenant=t2, id=2, email="dave@t2.example")

    c1 = CpiComment.objects.using(alias).create(
        tenant=t1, id=1, user=u1, text="first", score=10
    )
    c2 = CpiComment.objects.using(alias).create(
        tenant=t1, id=2, user=u1, text="second", score=20
    )
    c3 = CpiComment.objects.using(alias).create(
        tenant=t1, id=3, user=u2, text="third", score=30
    )
    c4 = CpiComment.objects.using(alias).create(
        tenant=t2, id=4, user=u3, text="fourth", score=40
    )
    c5 = CpiComment.objects.using(alias).create(
        tenant=t1, id=5, user_id=None, text="orphan", score=50
    )

    a1 = CpiArticle.objects.using(alias).create(title="Beta Story", priority=10)
    a2 = CpiArticle.objects.using(alias).create(title="Alpha Story", priority=20)
    a3 = CpiArticle.objects.using(alias).create(title="Gamma Story", priority=20)
    r1 = CpiReview.objects.using(alias).create(
        summary="top review",
        proxy_article=CpiArticleProxy.objects.using(alias).get(pk=a2.pk),
    )
    r2 = CpiReview.objects.using(alias).create(summary="unlinked", proxy_article=None)

    p_plain = CpiPlace.objects.using(alias).create(name="Town Square", address="1 Main St")
    p_rest = CpiRestaurant.objects.using(alias).create(
        name="Corner Bistro",
        address="2 Oak Ave",
        serves_pizza=True,
        cuisine="bistro",
    )
    p_ital = CpiItalianRestaurant.objects.using(alias).create(
        name="Trattoria Roma",
        address="3 Vine Blvd",
        serves_pizza=True,
        cuisine="italian",
        serves_gnocchi=True,
    )
    chef = CpiChef.objects.using(alias).create(place=p_ital, full_name="Chef Marco")

    mc1 = CpiMultiChild.objects.using(alias).create(
        label_a="A1", label_b="B1", child_note="multi-one"
    )
    mc2 = CpiMultiChild.objects.using(alias).create(
        label_a="A2", label_b="B2", child_note="multi-two"
    )

    dl1 = CpiDiamondLeaf.objects.using(alias).create(
        root_name="Diamond One", left_val=11, right_val=22, leaf_tag="d1"
    )
    dl2 = CpiDiamondLeaf.objects.using(alias).create(
        root_name="Diamond Two", left_val=33, right_val=44, leaf_tag="d2"
    )

    tag1 = CpiTag.objects.using(alias).create(
        code="tag-1", multi_child=mc1, diamond_leaf=dl1
    )
    tag2 = CpiTag.objects.using(alias).create(
        code="tag-2", multi_child=mc2, diamond_leaf=None
    )

    return {
        "tenants": (t1, t2),
        "users": (u1, u2, u3, u4),
        "comments": (c1, c2, c3, c4, c5),
        "articles": (a1, a2, a3),
        "reviews": (r1, r2),
        "places": (p_plain, p_rest, p_ital),
        "chef": chef,
        "multi_children": (mc1, mc2),
        "diamond_leaves": (dl1, dl2),
        "tags": (tag1, tag2),
    }


@pytest.fixture(scope="module")
def sqlite_read_env(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("cpi_read_sqlite") / "cpi_read.sqlite3")
    stock_alias = "cpi_read_sqlite_stock"
    uni_alias = "cpi_read_sqlite_uni"
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    _recreate_tables(stock_alias, is_pg=False)
    seed = _seed_read_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


@pytest.fixture(scope="module")
def pg_read_env():
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    stock_alias = "cpi_read_pg_stock"
    uni_alias = "cpi_read_pg_uni"
    base_cfg = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": host,
        "PORT": port,
        "USER": user,
        "PASSWORD": password,
    }
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.postgresql", **base_cfg})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.postgresql", **base_cfg})
    try:
        connections[stock_alias].ensure_connection()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    _recreate_tables(stock_alias, is_pg=True)
    seed = _seed_read_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        _drop_tables(stock_alias, is_pg=True)
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


@pytest.fixture()
def sqlite_write_pair(tmp_path_factory):
    root = tmp_path_factory.mktemp("cpi_write_sqlite")
    stock_alias = "cpi_write_sqlite_stock"
    native_alias = "cpi_write_sqlite_native"
    _register_alias(
        stock_alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": str(root / "stock.sqlite3")},
    )
    _register_alias(
        native_alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(root / "native.sqlite3")},
    )
    _recreate_tables(stock_alias, is_pg=False)
    _recreate_tables(native_alias, is_pg=False)
    try:
        yield stock_alias, native_alias, False
    finally:
        for a in (stock_alias, native_alias):
            try:
                connections[a].close()
            except Exception:
                pass


@pytest.fixture()
def pg_write_env():
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    stock_alias = "cpi_write_pg_stock"
    native_alias = "cpi_write_pg_native"
    base_cfg = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": host,
        "PORT": port,
        "USER": user,
        "PASSWORD": password,
    }
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.postgresql", **base_cfg})
    _register_alias(native_alias, {"ENGINE": "stochelo.backends.postgresql", **base_cfg})
    try:
        connections[stock_alias].ensure_connection()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield stock_alias, native_alias, True
    finally:
        _drop_tables(stock_alias, is_pg=True)
        for a in (stock_alias, native_alias):
            try:
                connections[a].close()
            except Exception:
                pass


def _assert_read_parity(
    fn,
    stock_alias: str,
    native_alias: str,
    *,
    expect_native: bool = True,
):
    assert not stochelo.is_installed()
    stock_res = fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_res = fn(native_alias)
        snap = stochelo.get_telemetry()
    assert native_res == stock_res
    if expect_native:
        assert snap.fallback_executions == 0, (
            f"Expected 0 fallbacks, got {snap.fallback_executions}: {snap.fallback_reasons}"
        )
        assert snap.native_executions >= 1
    else:
        assert snap.fallback_executions >= 1
    return native_res


def _assert_write_parity(
    fn,
    stock_alias: str,
    native_alias: str,
    *,
    is_pg: bool,
    expect_native: bool = True,
    min_native: int = 1,
):
    assert not stochelo.is_installed()
    if is_pg:
        _recreate_tables(stock_alias, is_pg=True)
        stock_res = fn(stock_alias)
        _recreate_tables(stock_alias, is_pg=True)
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native_res = fn(native_alias)
            snap = stochelo.get_telemetry()
    else:
        _recreate_tables(stock_alias, is_pg=False)
        stock_res = fn(stock_alias)
        _recreate_tables(native_alias, is_pg=False)
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            native_res = fn(native_alias)
            snap = stochelo.get_telemetry()
    assert native_res == stock_res
    if expect_native:
        assert snap.fallback_executions == 0, (
            f"Expected 0 fallbacks, got {snap.fallback_executions}: {snap.fallback_reasons}"
        )
        assert snap.native_executions >= min_native
    else:
        assert snap.fallback_executions >= 1
    return native_res


# =============================================================================
# Section 4: Composite PK read & relation parity suite
# =============================================================================


def _run_composite_pk_read_suite(stock_alias: str, native_alias: str, seed: dict) -> None:
    u1, u2, u3, u4 = seed["users"]
    c1, c2, c3, c4, c5 = seed["comments"]

    # Direct pk exact / in / range / isnull lookups
    _assert_read_parity(
        lambda a: list(CpiComment.objects.using(a).filter(pk=c2.pk).values_list("text", flat=True)),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a)
            .filter(pk__in=[c1.pk, c4.pk])
            .order_by("pk")
            .values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    for lookup in ("gt", "gte", "lt", "lte"):
        _assert_read_parity(
            lambda a, lkp=lookup: list(
                CpiComment.objects.using(a)
                .filter(**{f"pk__{lkp}": c3.pk})
                .order_by("pk")
                .values_list("pk", flat=True)
            ),
            stock_alias,
            native_alias,
        )
    _assert_read_parity(
        lambda a: (
            list(CpiComment.objects.using(a).filter(pk__isnull=True).values_list("text", flat=True)),
            list(CpiComment.objects.using(a).filter(pk__isnull=False).values_list("text", flat=True)),
        ),
        stock_alias,
        native_alias,
    )

    # Tuple containing expression in pk exact and pk__in
    expr_pk = (c2.tenant_id, (Value(c2.id) + 1) - 1)
    _assert_read_parity(
        lambda a: CpiComment.objects.using(a).filter(pk=expr_pk).get().text,
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a).filter(pk__in=[expr_pk]).values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )

    # Forward ForeignObject joins, pk lookups, isnull, and select_related
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a).filter(user=u1).order_by("pk").values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a)
            .filter(user__email__startswith="bob")
            .values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a)
            .filter(user__pk__in=[u2.pk, u3.pk])
            .order_by("pk")
            .values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a)
            .filter(user__isnull=True)
            .values_list("text", flat=True)
        ),
        stock_alias,
        native_alias,
    )

    def _select_related_user(alias: str):
        rows = list(CpiComment.objects.using(alias).select_related("user").order_by("pk"))
        # Access cached user relation without issuing extra queries
        return [(c.pk, c.text, c.user.email if c.user is not None else None) for c in rows]

    _assert_read_parity(_select_related_user, stock_alias, native_alias)

    # Reverse ForeignObject exact, in, range, isnull, and Count aggregation
    _assert_read_parity(
        lambda a: list(
            CpiUser.objects.using(a).filter(comments=c3).order_by("pk").values_list("email", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiUser.objects.using(a)
            .filter(comments__in=[c1, c4])
            .order_by("pk")
            .values_list("email", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    for lookup in ("lt", "lte", "gt", "gte"):
        _assert_read_parity(
            lambda a, lkp=lookup: list(
                CpiUser.objects.using(a)
                .filter(**{f"comments__{lkp}": c3})
                .order_by("pk")
                .values_list("email", flat=True)
            ),
            stock_alias,
            native_alias,
        )
    _assert_read_parity(
        lambda a: (
            list(
                CpiUser.objects.using(a)
                .filter(comments__isnull=True)
                .order_by("pk")
                .values_list("email", flat=True)
            ),
            list(
                CpiUser.objects.using(a)
                .filter(comments__isnull=False)
                .order_by("pk")
                .values_list("email", flat=True)
            ),
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiUser.objects.using(a)
            .annotate(num_comments=Count("comments"))
            .order_by("pk")
            .values_list("email", "num_comments")
        ),
        stock_alias,
        native_alias,
    )

    # Multi-column subquery IN and OuterRef("pk") correlated subquery
    _assert_read_parity(
        lambda a: (
            CpiUser.objects.using(a)
            .filter(pk__in=Subquery(CpiUser.objects.using(a).values("pk")))
            .count(),
            CpiComment.objects.using(a)
            .filter(user__in=Subquery(CpiUser.objects.using(a).values("pk")))
            .count(),
            list(
                CpiUser.objects.using(a)
                .filter(comments__in=CpiComment.objects.using(a).filter(id=3).only("pk"))
                .values_list("email", flat=True)
            ),
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: [
            CpiComment.objects.using(a)
            .filter(
                **{
                    f"id{lkp}": Subquery(
                        CpiComment.objects.using(a).filter(pk=OuterRef("pk")).values("id")[:1]
                    )
                }
            )
            .count()
            for lkp in ("", "__gt", "__gte", "__lt", "__lte")
        ],
        stock_alias,
        native_alias,
    )

    # values / values_list tuple packing (pk, ForeignObject, joined pk, unordered annotate first/last)
    _assert_read_parity(
        lambda a: list(CpiComment.objects.using(a).order_by("pk").values("pk", "user", "text")),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(CpiComment.objects.using(a).order_by("pk").values_list("pk", flat=True)),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: [
            (r.pk, r.user)
            for r in CpiComment.objects.using(a).order_by("pk").values_list("pk", "user", named=True)
        ],
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiComment.objects.using(a).order_by("pk").values("user__pk", "text")
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: (
            CpiUser.objects.using(a)
            .order_by()
            .values("pk")
            .annotate(c=Count("comments"))
            .first(),
            CpiUser.objects.using(a)
            .order_by()
            .values("pk")
            .annotate(c=Count("comments"))
            .last(),
        ),
        stock_alias,
        native_alias,
    )

    # in_bulk on composite PK
    _assert_read_parity(
        lambda a: {
            k: v.email for k, v in CpiUser.objects.using(a).in_bulk([u1.pk, u3.pk]).items()
        },
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: {k: v.email for k, v in CpiUser.objects.using(a).in_bulk().items()},
        stock_alias,
        native_alias,
    )

    # Unsafe / error parity: Count(distinct=True) on composite PK must raise ValueError
    with pytest.raises(ValueError, match="composite primary keys"):
        with stochelo.patch_django():
            list(CpiUser.objects.using(native_alias).annotate(c=Count("comments", distinct=True)))


# =============================================================================
# Section 5: Proxy & MTI read / select_related / defer / annotation parity suite
# =============================================================================


def _run_proxy_and_mti_read_suite(stock_alias: str, native_alias: str, seed: dict) -> None:
    # Proxy ordering & class hydration + select_related through FK to proxy
    _assert_read_parity(
        lambda a: [
            (type(x).__name__, x.title, x.priority)
            for x in CpiArticleProxy.objects.using(a).all()
        ],
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: [
            (
                r.summary,
                type(r.proxy_article).__name__ if r.proxy_article is not None else None,
                r.proxy_article.title if r.proxy_article is not None else None,
            )
            for r in CpiReview.objects.using(a).select_related("proxy_article")
        ],
        stock_alias,
        native_alias,
    )

    # Proxy with custom __init__ and custom from_db preserve exact hydration semantics
    _assert_read_parity(
        lambda a: [(x.title, x.init_marker) for x in CpiCustomInitProxy.objects.using(a).all()],
        stock_alias,
        native_alias,
        expect_native=True,
    )
    _assert_read_parity(
        lambda a: [(x.title, x.from_db_marker) for x in CpiCustomFromDbProxy.objects.using(a).all()],
        stock_alias,
        native_alias,
        expect_native=True,
    )

    # select_related across reverse OneToOne and reverse MTI parent links
    def _select_related_onetoone(alias: str):
        out = []
        for p in CpiPlace.objects.using(alias).select_related(
            "cpirestaurant",
            "cpirestaurant__cpiitalianrestaurant",
            "chef",
        ):
            try:
                rest = p.cpirestaurant
                rest_info = (type(rest).__name__, rest.serves_pizza, rest.cuisine)
            except ObjectDoesNotExist:
                rest_info = None
            try:
                ital = p.cpirestaurant.cpiitalianrestaurant
                ital_info = (type(ital).__name__, ital.serves_gnocchi)
            except ObjectDoesNotExist:
                ital_info = None
            try:
                chef_name = p.chef.full_name
            except ObjectDoesNotExist:
                chef_name = None
            out.append((p.name, rest_info, ital_info, chef_name))
        return out

    _assert_read_parity(_select_related_onetoone, stock_alias, native_alias)

    # Single-hop forward parent_link select_related no-op parity
    _assert_read_parity(
        lambda a: [
            (r.name, r.cuisine, r.serves_pizza)
            for r in CpiRestaurant.objects.using(a).select_related("cpiplace_ptr")
        ],
        stock_alias,
        native_alias,
    )

    # Reverse parent_link select_related combined with defer() and only()
    def _reverse_mti_defer_and_only(alias: str):
        deferred_rows = []
        for p in (
            CpiPlace.objects.using(alias)
            .select_related("cpirestaurant")
            .defer("address", "cpirestaurant__cuisine")
        ):
            deferred_self = sorted(p.get_deferred_fields())
            try:
                rest = p.cpirestaurant
                rest_tuple = (rest.serves_pizza, sorted(rest.get_deferred_fields()))
            except ObjectDoesNotExist:
                rest_tuple = None
            deferred_rows.append((p.name, deferred_self, rest_tuple))

        only_rows = []
        for p in (
            CpiPlace.objects.using(alias)
            .select_related("cpirestaurant")
            .only("name", "cpirestaurant__serves_pizza")
        ):
            only_self = sorted(p.get_deferred_fields())
            try:
                rest = p.cpirestaurant
                rest_tuple = (rest.serves_pizza, sorted(rest.get_deferred_fields()))
            except ObjectDoesNotExist:
                rest_tuple = None
            only_rows.append((p.name, only_self, rest_tuple))

        parent_only_defer = []
        for p in CpiPlace.objects.using(alias).select_related("cpirestaurant").defer("address"):
            try:
                rest = p.cpirestaurant
                rest_def = sorted(rest.get_deferred_fields())
            except ObjectDoesNotExist:
                rest_def = None
            parent_only_defer.append((p.name, sorted(p.get_deferred_fields()), rest_def))

        child_only = []
        for p in (
            CpiPlace.objects.using(alias)
            .select_related("cpirestaurant")
            .only("cpirestaurant__serves_pizza")
        ):
            try:
                rest = p.cpirestaurant
                rest_def = sorted(rest.get_deferred_fields())
            except ObjectDoesNotExist:
                rest_def = None
            child_only.append((p.pk, sorted(p.get_deferred_fields()), rest_def))

        return deferred_rows, only_rows, parent_only_defer, child_only

    _assert_read_parity(_reverse_mti_defer_and_only, stock_alias, native_alias)

    # Linear, multi-parent, and diamond MTI filters, ordering, annotations, and FK joins
    _assert_read_parity(
        lambda a: list(
            CpiItalianRestaurant.objects.using(a)
            .filter(name__startswith="Trattoria", serves_pizza=True, serves_gnocchi=True)
            .annotate(label=F("name"))
            .values_list("label", "cuisine", "serves_gnocchi")
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiMultiChild.objects.using(a)
            .filter(label_a="A1", label_b="B1")
            .order_by("-label_b")
            .values_list("label_a", "label_b", "child_note")
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiDiamondLeaf.objects.using(a)
            .filter(root_name__startswith="Diamond", left_val__gte=11, right_val__lte=44)
            .annotate(total_val=F("left_val") + F("right_val"))
            .order_by("left_val")
            .values_list("root_name", "leaf_tag", "total_val")
        ),
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: [
            (
                t.code,
                (t.multi_child.label_a, t.multi_child.label_b, t.multi_child.child_note)
                if t.multi_child is not None
                else None,
                (t.diamond_leaf.root_name, t.diamond_leaf.left_val, t.diamond_leaf.right_val)
                if t.diamond_leaf is not None
                else None,
            )
            for t in CpiTag.objects.using(a).select_related("multi_child", "diamond_leaf")
        ],
        stock_alias,
        native_alias,
    )
    _assert_read_parity(
        lambda a: list(
            CpiTag.objects.using(a)
            .filter(multi_child__label_b="B1", diamond_leaf__root_name="Diamond One")
            .values_list("code", flat=True)
        ),
        stock_alias,
        native_alias,
    )


# =============================================================================
# Section 6: Write / lifecycle parity suites (Composite PK, Proxy, MTI)
# =============================================================================


def _run_composite_pk_write_suite(
    stock_alias: str, native_alias: str, *, is_pg: bool
) -> None:
    def _lifecycle(alias: str):
        t1 = CpiTenant.objects.using(alias).create(name="wt1")
        u1 = CpiUser.objects.using(alias).create(tenant=t1, id=1, email="w1@example.com")
        u2 = CpiUser.objects.using(alias).create(tenant=t1, id=2, email="w2@example.com")

        # Create using ForeignObject kwarg and consistent explicit fields
        c1 = CpiComment.objects.using(alias).create(
            tenant=t1, id=1, user=u1, text="hello", score=1
        )
        c2 = CpiComment.objects.using(alias).create(
            tenant_id=t1.id, id=2, user_id=u2.id, user=u2, text="world", score=2
        )

        # Save update & refresh_from_db
        c1.text = "hello-updated"
        c1.save(using=alias)
        c1_reloaded = CpiComment.objects.using(alias).get(pk=c1.pk)
        c1_reloaded.text = "stale"
        c1_reloaded.refresh_from_db(using=alias)

        # Joined queryset update on composite-PK model
        updated_cnt = (
            CpiComment.objects.using(alias)
            .filter(user__email="w2@example.com")
            .update(text="joined-updated", score=99)
        )
        c2.refresh_from_db(using=alias)

        # Leaf delete on composite-PK model
        del_res = c2.delete(using=alias)
        remaining = list(
            CpiComment.objects.using(alias).order_by("pk").values_list("pk", "text", "score")
        )
        return (
            c1.pk,
            c1_reloaded.text,
            updated_cnt,
            (c2.text, c2.score),
            del_res,
            remaining,
        )

    _assert_write_parity(_lifecycle, stock_alias, native_alias, is_pg=is_pg)

    # ForeignObject update must still raise FieldError (matches Django)
    def _update_fo_error(alias: str):
        t1 = CpiTenant.objects.using(alias).create(name="wt-err")
        u1 = CpiUser.objects.using(alias).create(tenant=t1, id=1, email="err@example.com")
        CpiComment.objects.using(alias).create(tenant=t1, id=1, user=u1, text="x")
        try:
            CpiComment.objects.using(alias).update(user=u1)
            return "no-error"
        except FieldError:
            return "FieldError"

    _assert_write_parity(
        _update_fo_error, stock_alias, native_alias, is_pg=is_pg, expect_native=False
    )

    # Deleting CpiUser cascades CpiComment through reverse ForeignObject via fallback
    def _cascade_delete_user(alias: str):
        t1 = CpiTenant.objects.using(alias).create(name="wt-cas")
        u1 = CpiUser.objects.using(alias).create(tenant=t1, id=1, email="cas@example.com")
        CpiComment.objects.using(alias).create(tenant=t1, id=1, user=u1, text="gone")
        res = CpiUser.objects.using(alias).filter(pk=u1.pk).delete()
        return res, CpiComment.objects.using(alias).count()

    _assert_write_parity(
        _cascade_delete_user, stock_alias, native_alias, is_pg=is_pg, expect_native=False
    )


def _run_proxy_write_suite(stock_alias: str, native_alias: str, *, is_pg: bool) -> None:
    def _safe_proxy_writes(alias: str):
        p1 = CpiNoteProxy.objects.using(alias).create(body="First", rank=5)
        p2 = CpiNoteProxy(body="Second", rank=15)
        p2.save(using=alias)
        p1.rank = 25
        p1.save(using=alias, force_update=True)
        p1.body = "stale"
        p1.refresh_from_db(using=alias)
        upd_cnt = CpiNoteProxy.objects.using(alias).filter(pk=p2.pk).update(body="Second-Upd")
        ordered = list(CpiNoteProxy.objects.using(alias).values_list("body", "rank"))
        del1 = p1.delete(using=alias)
        del2 = CpiNoteProxy.objects.using(alias).filter(pk=p2.pk).delete()
        rem = CpiNote.objects.using(alias).count()
        return (
            type(p1).__name__,
            p1.body,
            upd_cnt,
            ordered,
            del1,
            del2,
            rem,
        )

    _assert_write_parity(_safe_proxy_writes, stock_alias, native_alias, is_pg=is_pg)

    # Proxy delete when concrete/proxy model has incoming SET_NULL FK safely falls back and cascades
    def _proxy_cascade_delete(alias: str):
        art = CpiArticleProxy.objects.using(alias).create(title="Referenced", priority=1)
        rev = CpiReview.objects.using(alias).create(summary="ref", proxy_article=art)
        del_res = art.delete(using=alias)
        rev.refresh_from_db(using=alias)
        return del_res, rev.proxy_article_id

    _assert_write_parity(
        _proxy_cascade_delete, stock_alias, native_alias, is_pg=is_pg, expect_native=False
    )

    # Custom save & delete proxies must fall back and run their overrides
    def _custom_proxy_writes(alias: str):
        CpiCustomDeleteProxy.deleted_titles = []
        cs = CpiCustomSaveProxy(title="Draft")
        cs.save(using=alias)
        saved_title = CpiArticle.objects.using(alias).get(pk=cs.pk).title
        cd = CpiCustomDeleteProxy.objects.using(alias).get(pk=cs.pk)
        cd.delete(using=alias)
        return saved_title, list(CpiCustomDeleteProxy.deleted_titles), CpiArticle.objects.using(alias).count()

    _assert_write_parity(
        _custom_proxy_writes, stock_alias, native_alias, is_pg=is_pg, expect_native=False
    )


def _run_mti_write_suite(stock_alias: str, native_alias: str, *, is_pg: bool) -> None:
    def _mti_create_save_refresh_update(alias: str):
        # 1. Linear MTI create, save update, update_fields, force_update, refresh_from_db
        ital = CpiItalianRestaurant.objects.using(alias).create(
            name="Bella Napoli",
            address="10 Pasta Ln",
            serves_pizza=True,
            cuisine="italian",
            serves_gnocchi=False,
        )
        ital.name = "Bella Napoli II"
        ital.serves_gnocchi = True
        ital.save(using=alias, force_update=True)

        ital.address = "11 Pasta Ln"
        ital.save(using=alias, update_fields=["address"])

        ital.name = "stale"
        ital.serves_gnocchi = False
        ital.refresh_from_db(using=alias)

        # 2. force_insert tuple & empty tuple on existing parent
        base_place = CpiPlace.objects.using(alias).create(name="Existing Hall", address="99 Rd")
        promoted = CpiRestaurant(
            cpiplace_ptr_id=base_place.pk,
            name="Existing Hall Upgraded",
            address="99 Rd",
            serves_pizza=True,
            cuisine="fusion",
        )
        promoted.save(using=alias, force_insert=())
        promoted_reloaded = CpiRestaurant.objects.using(alias).get(pk=base_place.pk)

        # 3. Multi-parent MTI create, update, refresh
        mc = CpiMultiChild.objects.using(alias).create(
            label_a="InitA", label_b="InitB", child_note="InitNote"
        )
        mc.label_a = "NextA"
        mc.label_b = "NextB"
        mc.child_note = "NextNote"
        mc.save(using=alias)
        mc.label_a = "stale"
        mc.refresh_from_db(using=alias)

        # 4. Diamond MTI create, save(force_insert=True), save update, refresh
        dl = CpiDiamondLeaf(root_name="D-Root", left_val=1, right_val=2, leaf_tag="tag0")
        dl.save(using=alias, force_insert=True)
        dl.root_name = "D-Root-Updated"
        dl.left_val = 10
        dl.right_val = 20
        dl.leaf_tag = "tag1"
        dl.save(using=alias)
        dl.root_name = "stale"
        dl.refresh_from_db(using=alias)

        # 5. QuerySet.update() spanning parent-only, child-only, and multi-table fields
        u_parent = (
            CpiItalianRestaurant.objects.using(alias)
            .filter(pk=ital.pk)
            .update(name="Bella Napoli III")
        )
        u_both = (
            CpiItalianRestaurant.objects.using(alias)
            .filter(pk=ital.pk)
            .update(address="12 Pasta Ln", cuisine="neapolitan", serves_gnocchi=False)
        )
        ital.refresh_from_db(using=alias)

        return (
            (ital.name, ital.address, ital.cuisine, ital.serves_gnocchi),
            (promoted_reloaded.name, promoted_reloaded.serves_pizza, promoted_reloaded.cuisine),
            (mc.label_a, mc.label_b, mc.child_note),
            (dl.root_name, dl.left_val, dl.right_val, dl.leaf_tag),
            (u_parent, u_both),
            CpiGrandBase.objects.using(alias).count(),
        )

    _assert_write_parity(_mti_create_save_refresh_update, stock_alias, native_alias, is_pg=is_pg)

    # Unsafe MTI boundaries stay on fallback: keep_parents=True delete, proxy delete with concrete subclass, custom save
    def _unsafe_mti_fallbacks(alias: str):
        r1 = CpiRestaurant.objects.using(alias).create(
            name="Keep Parent Cafe", address="1 Ave", serves_pizza=False, cuisine="cafe"
        )
        r1.delete(using=alias, keep_parents=True)
        place_still_exists = CpiPlace.objects.using(alias).filter(pk=r1.pk).exists()
        rest_still_exists = CpiRestaurant.objects.using(alias).filter(pk=r1.pk).exists()

        r2 = CpiRestaurant.objects.using(alias).create(
            name="Proxy Cascade Cafe", address="2 Ave", serves_pizza=True, cuisine="cafe"
        )
        proxy_row = CpiPlaceProxy.objects.using(alias).get(pk=r2.pk)
        proxy_row.delete(using=alias)
        r2_gone = not CpiRestaurant.objects.using(alias).filter(pk=r2.pk).exists()

        cm = CpiCustomMtiChild(name="Custom Child", address="3 Ave", badge="gold")
        cm.save(using=alias)
        cm_badge = CpiCustomMtiChild.objects.using(alias).get(pk=cm.pk).badge
        return place_still_exists, rest_still_exists, r2_gone, cm_badge

    _assert_write_parity(
        _unsafe_mti_fallbacks, stock_alias, native_alias, is_pg=is_pg, expect_native=False
    )


# =============================================================================
# Pytest Entrypoints: SQLite & Live PostgreSQL 18
# =============================================================================


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_ranked_composite_ordering_without_projecting_pk(request, fixture):
    _, native, seed = request.getfixturevalue(fixture)
    expected = sorted((u.pk, u.email) for u in seed["users"])[:-1]
    with stochelo.patch_django():
        users = CpiUser.objects.using(native).extra(where=["1=1"])
        rank = models.Window(models.functions.RowNumber(), order_by=F("email").desc())
        ranked = users.annotate(n=rank).filter(n__gte=2)
        assert [u.pk for u in ranked.order_by("pk")] == [pk for pk, _ in expected]
        assert ranked.order_by("-pk").first().pk == expected[-1][0]
        emails = users.alias(n=rank).filter(n__gte=2).values_list("email", flat=True)
        assert list(emails.order_by(F("pk").asc())) == [email for _, email in expected]
        assert list(emails.order_by("-pk")) == [email for _, email in reversed(expected)]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_reorder_explicit_composite_projection(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    expected = sorted(CpiUser.objects.using(stock).values_list("pk", "email"))
    with stochelo.patch_django():
        base = CpiUser.objects.using(native).order_by().values("email", "pk")
        rows = base.union(base).order_by()
        assert sorted(rows.values_list("pk", "email")) == expected
        assert sorted(rows.values_list("pk", flat=True)) == [pk for pk, _ in expected]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_order_combined_models_by_composite_key(request, fixture):
    _, native, seed = request.getfixturevalue(fixture)
    keys = sorted(user.pk for user in seed["users"])
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native).order_by()
        left = users.filter(tenant_id=keys[0][0])
        right = users.filter(id=keys[-1][1])
        rows = left.union(right)
        expected = sorted(key for key in keys if key[0] == keys[0][0] or key[1] == keys[-1][1])
        assert [user.pk for user in rows.order_by("pk")] == expected
        assert [user.pk for user in rows.order_by(F("pk").desc())] == expected[::-1]
        assert rows.order_by("-pk").first().pk == expected[-1]
        nested = rows.order_by().difference(left)
        assert [user.pk for user in nested.order_by("pk")] == [keys[-1]]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_combined_order_includes_every_selected_key_component(request, fixture):
    _, native, seed = request.getfixturevalue(fixture)
    keys = sorted(user.pk for user in seed["users"])
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native).order_by()
        repeated = users.values_list("id", "pk", "email")
        rows = repeated.union(repeated).order_by("-pk")
        assert [(item_id, key) for item_id, key, _ in rows] == [(k[1], k) for k in keys[::-1]]
        named = users.annotate(identity=F("pk"))
        pairs = named.values_list("email", "identity")
        matches = pairs.intersection(pairs).order_by("identity")
        assert [key for _, key in matches] == keys
        selected = named.union(named).values_list("identity", flat=True)
        assert list(selected.order_by(F("identity").desc())) == keys[::-1]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_order_projected_composite_keys_from_ranked_branches(request, fixture):
    _, native, seed = request.getfixturevalue(fixture)
    by_email = sorted(seed["users"], key=lambda user: user.email)
    expected = sorted(user.pk for user in by_email[:3])
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native).order_by()
        rank = models.Window(models.functions.RowNumber(), order_by="email")
        keys = users.alias(pos=rank).filter(pos__lte=3).values_list("pk", flat=True)
        assert list(keys.union(keys).order_by("pk")) == expected
        assert list(keys.intersection(keys).order_by("-pk")) == expected[::-1]
        one = users.filter(pk=expected[1]).values_list("pk", flat=True)
        assert list(keys.difference(one).order_by("pk")) == [expected[0], expected[2]]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_ordered_combination_preserves_composite_key_parts(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    users = CpiUser.objects.using(stock)
    by_email = [(user.pk, user.email) for user in users.order_by("-email")]
    by_key = sorted((key for key, _ in by_email), reverse=True)
    with stochelo.patch_django(), stochelo.direct_driver():
        base = CpiUser.objects.using(native).order_by()
        for branch in (base, base.union(base).order_by(), base.values("pk", "email")):
            rows = branch.union(branch).order_by("-email")
            assert list(rows.values_list("pk", "email")) == by_email
            keys = rows.values_list("pk", flat=True)
            assert list(keys.iterator()) == [key for key, _ in by_email]
            assert list(keys.order_by("-pk")) == by_key


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_combined_composite_projections(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        base = CpiUser.objects.using(alias).order_by()
        combined = base.union(base).order_by()
        projected = combined.values_list("pk", flat=True)
        keys = base.values_list("pk", flat=True)
        details = base.values("pk", "email")
        repeated = base.values_list("pk", "pk")
        comments = CpiComment.objects.using(alias).order_by()
        authors = comments.union(comments).order_by().values("user", "text")
        return (
            projected.count(),
            sorted(projected),
            sorted(keys.union(keys).order_by()),
            sorted(tuple(row) for row in combined.values_list("pk", "email", named=True)),
            sorted((row["pk"], row["email"]) for row in details.intersection(details).order_by()),
            sorted(combined.values_list("pk")),
            sorted(combined.values_list("pk", "tenant_id")),
            sorted(keys.union(keys).order_by("-pk")),
            sorted(repeated.union(repeated).order_by()),
            sorted((row["text"], row["user"]) for row in authors),
            list(base.union(base).order_by("tenant_id", "id").values_list("pk", flat=True)),
        )

    expected = scenario(stock)
    assert expected[0] == len(set(expected[1])) == 4
    assert all(len(key) == 2 for key in expected[1])
    assert expected[1] == expected[2] == expected[-1]
    assert expected[3] == expected[4]
    assert expected[6] == [(pk, pk[0]) for pk in expected[1]]
    assert expected[7] == expected[1]
    assert expected[8] == [(pk, pk) for pk in expected[1]]
    assert all(len(key) == 2 for _, key in expected[9])
    with stochelo.patch_django():
        assert scenario(stock) == expected
        with stochelo.direct_driver():
            assert scenario(native) == expected
            stochelo.reset_telemetry()
            rows = CpiUser.objects.using(native).order_by()
            explicit = rows.union(rows).order_by().values_list("tenant_id", "id")
            assert sorted(explicit) == expected[1]
            combined = rows.union(rows).order_by()
            assert sorted(combined.values_list("pk", flat=True)) == expected[1]
            assert sorted(combined.values_list("pk", "email")) == expected[3]
            assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
def test_async_projected_bulk_key_with_composite_alias(pg_read_env):
    stock, native, _ = pg_read_env
    expected = {u.pk: {"email": u.email, "pk": 9} for u in CpiUser.objects.using(stock)}

    async def verify():
        async with stochelo.aatomic(using=native):
            rows = CpiUser.objects.using(native).values("email").annotate(pk=models.Value(9))
            assert await rows.ain_bulk(iter(expected)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1+ only")
def test_async_projected_in_bulk_composite_key(pg_read_env):
    stock, native, _ = pg_read_env
    expected = CpiUser.objects.using(stock).values("email").in_bulk()
    assert expected

    async def verify():
        async with stochelo.aatomic(using=native):
            rows = CpiUser.objects.using(native).values("email")
            assert await rows.ain_bulk(iter(expected)) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
@pytest.mark.parametrize("method", ["iter", "alist"])
def test_distinct_composite_projection_reuses_async_results(request, fixture, method):
    stock, native, _ = request.getfixturevalue(fixture)

    def project(alias):
        return CpiUser.objects.using(alias).filter(pk=(1, 1)).order_by().values("pk", "email").distinct()

    async def read(query):
        if method == "alist":
            return await stochelo.alist(query)
        return [row async for row in query]

    expected = list(project(stock))
    assert expected == [{"pk": (1, 1), "email": "alice@t1.example"}]
    with stochelo.patch_django():
        query = project(native)
        first = asyncio.run(read(query))
        assert first == expected
        assert asyncio.run(read(query))[0] is first[0]
        assert query[0] is first[0]


@pytest.mark.parametrize("projection", ["flat", "tuple", "named", "values", "related", "annotated"])
def test_async_composite_projection(pg_read_env, projection):
    stock, native, _ = pg_read_env

    def project(alias):
        rows = CpiComment.objects.using(alias).filter(score__gte=1).order_by("tenant_id", "id")
        if projection == "flat":
            return rows.values_list("pk", flat=True)
        if projection == "related":
            return rows.values("pk", "user", "user__pk")
        if projection == "annotated":
            return rows.values_list("pk", flat=True).annotate(next_score=F("score") + 1)
        if projection == "tuple":
            return rows.values_list("pk", "score")
        if projection == "named":
            return rows.values_list("pk", "score", named=True)
        return rows.values("pk", "score")

    expected = list(project(stock))
    latest = project(stock).latest("score")
    assert expected

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = project(alias)
            assert [item async for item in rows] == expected
            assert await stochelo.alist(project(alias)) == expected
            assert await project(alias).aget(score=10) == expected[0]
            assert await project(alias).afirst() == expected[0]
            assert await project(alias).alast() == expected[-1]
            assert await project(alias).aearliest("score") == expected[0]
            assert await project(alias).alatest("score") == latest
            assert [item async for item in project(alias).aiterator(chunk_size=2)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        for alias in (stock, native):
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("shape", ["tuple", "named", "values"])
def test_composite_projection_on_sync_session(pg_read_env, shape):
    from asgiref.sync import async_to_sync

    stock, native, _ = pg_read_env

    def rows(alias):
        comments = CpiComment.objects.using(alias).order_by("tenant_id", "id")
        if shape == "values":
            return comments.values("pk", "score")
        return comments.values_list("pk", "score", named=shape == "named")

    before = list(rows(stock))
    with transaction.atomic(using=stock):
        CpiComment.objects.using(stock).filter(pk=(1, 1)).update(score=101)
        pending = list(rows(stock))
        transaction.set_rollback(True, using=stock)
    assert pending != before

    async def verify():
        assert [row async for row in rows(native)] == pending
        assert await rows(native).afirst() == pending[0]
        assert await rows(native).alast() == pending[-1]
        assert await rows(native).aget(pk=(1, 1)) == pending[0]
        assert [row async for row in rows(native).aiterator(chunk_size=1)] == pending

    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=native):
        CpiComment.objects.using(native).filter(pk=(1, 1)).update(score=101)
        asyncio.run(verify())
        async_to_sync(verify)()
        transaction.set_rollback(True, using=native)
    assert list(rows(stock)) == before


@pytest.mark.parametrize("method", ["first", "last"])
@pytest.mark.parametrize(
    "shape", ["scalar", "composite", "components", "partial", "having", "cleared", "none", "sliced"]
)
def test_grouped_first_last(pg_read_env, method, shape):
    stock, native, _ = pg_read_env

    def project(alias):
        if shape == "scalar":
            return CpiTenant.objects.using(alias).values("id").annotate(n=Count("id"))
        rows = CpiUser.objects.using(alias)
        if shape == "components":
            return rows.values("tenant_id", "id").annotate(n=Count("id"))
        if shape == "partial":
            return rows.values("tenant_id").annotate(n=Count("id"))
        if shape == "having":
            return rows.values("tenant_id").annotate(n=Count("id")).filter(Q(id=1) | Q(n__gt=1))
        if shape == "cleared":
            return rows.filter(id=1).values("id").annotate(n=Count("id")).order_by()
        grouped = rows.values("pk").annotate(n=Count("id"))
        if shape == "none":
            return grouped.none()
        if shape == "sliced":
            return grouped[:1]
        return grouped

    def read_sync(alias):
        try:
            return getattr(project(alias), method)(), None
        except TypeError as exc:
            return None, exc.args

    expected, error = read_sync(stock)

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            endpoint = getattr(project(alias), "a" + method)
            if error is None:
                assert await endpoint() == expected
            else:
                with pytest.raises(TypeError) as exc:
                    await endpoint()
                assert exc.value.args == error

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        for alias in (stock, native):
            assert read_sync(alias) == (expected, error)
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("shape", ["key", "flat", "expression", "window"])
def test_sliced_composite_annotations(pg_read_env, shape):
    stock, native, _ = pg_read_env

    def project(alias):
        rows = CpiUser.objects.using(alias)
        if shape == "window":
            return rows.order_by("pk")[1:].values("pk").annotate(
                n=models.Window(models.functions.RowNumber(), order_by=["tenant_id", "id"])
            )
        order = F("id").desc() if shape == "expression" else "-id"
        page = rows.order_by("tenant_id", order)[1:]
        if shape == "flat":
            return page.values_list("pk", flat=True).annotate(n=Count("id"))
        return page.values("pk").annotate(n=Count("id"))

    expected = list(project(stock))
    assert len(expected) == project(stock).count() == 3

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert await project(alias).acount() == len(expected)
            assert await project(alias).afirst() == expected[0]
            assert [value async for value in project(alias)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_async_wire_telemetry()
        for alias in (stock, native):
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_sliced_composite_annotation_count_by_pk(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    keys = list(CpiUser.objects.using(stock).order_by("tenant_id", "id").values_list("tenant_id", "id"))
    with stochelo.patch_django(), stochelo.direct_driver():
        page = CpiUser.objects.using(native).order_by("pk")[1:]
        grouped = page.values("pk").annotate(n=Count("id"))
        assert grouped.count() == len(keys) - 1 == 3
        assert list(grouped.iterator()) == [{"pk": key, "n": 1} for key in keys[1:]]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_order_uses_physical_column_positions(request, fixture):
    from django.db.models.sql.compiler import SQLCompiler

    stock, native, _ = request.getfixturevalue(fixture)
    users = CpiUser.objects.using(stock)
    expected = [(u.pk, u.email) for u in users.order_by("-email")][1:3]

    def ordered():
        return users.values_list("pk", "email").order_by("-email")

    original = SQLCompiler.as_sql
    baseline = list(ordered()[1:3].iterator())
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.set_enabled(False)
        try:
            assert list(ordered()[1:3].iterator()) == baseline
        finally:
            stochelo.set_enabled(True)
        assert list(ordered()[1:3].iterator()) == expected
        assert list(ordered().distinct()[1:3].iterator()) == expected
        repeated = CpiUser.objects.using(native).values_list("pk", "pk", "email").order_by("-email")
        assert list(repeated[1:3]) == [(key, key, email) for key, email in expected]
    assert SQLCompiler.as_sql is original


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_window_orders_by_both_key_parts(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    keys = list(CpiUser.objects.using(stock).order_by("-tenant_id", "-id").values_list("tenant_id", "id"))
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native)
        rank = models.Window(models.functions.RowNumber(), order_by="email")
        ranked = users.annotate(pos=rank).filter(pos__lte=4)
        by_key = ranked.alias(key=F("pk")).order_by("-key")[1:3]
        assert [user.pk for user in by_key.iterator()] == keys[1:3]
        page = ranked.order_by("-pk").values("pk").annotate(n=Count("id")).values("pk")[1:3]
        with transaction.atomic(using=native):
            assert users.filter(pk__in=page).update(email="changed") == 2
            changed = users.filter(email="changed").values_list("tenant_id", "id")
            assert sorted(changed) == sorted(keys[1:3])
            transaction.set_rollback(True, using=native)


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_ranked_composite_bulk_lookup_preserves_positions(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    keys = [user.pk for user in CpiUser.objects.using(stock).order_by("email")]
    with stochelo.patch_django(), stochelo.direct_driver():
        rank = models.Window(models.functions.RowNumber(), order_by="email")
        rows = CpiUser.objects.using(native).annotate(position=rank)
        selected = rows.filter(position__gte=2)
        assert selected.in_bulk(keys[1:2])[keys[1]].position == 2
        if django.VERSION >= (6, 1):
            projected = selected.values_list("position", flat=True)
            assert projected.in_bulk(keys[2:3]) == {keys[2]: 3}
        if fixture == "pg_read_env":
            async def lookup():
                async with stochelo.aatomic(using=native):
                    result = await selected.ain_bulk(keys[2:3])
                    assert result[keys[2]].position == 3

            asyncio.run(lookup())


def test_implicit_generated_membership_selects_complete_keys(pg_read_env):
    class Series(models.Func):
        function = "generate_series"
        output_field = models.IntegerField()
        set_returning = True

    stock, native, _ = pg_read_env
    expected = [u.pk for u in CpiUser.objects.using(stock) if u.id > 1]
    assert expected
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native)
        generated = users.annotate(n=Series(1, F("id") - 1))
        assert [u.pk for u in users.filter(pk__in=generated)] == expected


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_contains_checks_ranked_composite_keys(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    keys = [user.pk for user in CpiUser.objects.using(stock).order_by("email")]
    with stochelo.patch_django(), stochelo.direct_driver():
        rank = models.Window(models.functions.RowNumber(), order_by="email")
        rows = CpiUser.objects.using(native).annotate(pos=rank).filter(pos=2)
        assert [u.pk for u in rows.all()] == keys[1:2]
        assert [pk for pk in keys if rows.contains(CpiUser(pk=pk))] == keys[1:2]
        if fixture == "pg_read_env":
            async def lookup():
                async with stochelo.aatomic(using=native):
                    return [pk for pk in keys if await rows.acontains(CpiUser(pk=pk))]

            assert asyncio.run(lookup()) == keys[1:2]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_annotation_keeps_following_columns(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    expected = [(u.pk, u.email) for u in CpiUser.objects.using(stock).order_by("-email")]
    with stochelo.patch_django(), stochelo.direct_driver():
        users = CpiUser.objects.using(native).annotate(key=F("pk"), label=F("email"))
        assert [(u.key, u.label) for u in users.order_by("-label")] == expected
        ranked = users.annotate(pos=models.Window(models.functions.RowNumber(), order_by="email"))
        page = ranked.filter(pos__lte=4).order_by("-label").distinct()[1:3]
        assert [(u.key, u.label) for u in page.iterator()] == expected[1:3]


def test_async_composite_window_preserves_repeated_keys(pg_read_env):
    stock, native, _ = pg_read_env
    expected = [(u.pk, u.pk, u.email) for u in CpiUser.objects.using(stock).order_by("-tenant_id", "-id")]

    async def read():
        async with stochelo.aatomic(using=native):
            rank = models.Window(models.functions.RowNumber(), order_by="email")
            users = CpiUser.objects.using(native).annotate(pos=rank).filter(pos__lte=4)
            rows = users.values_list("pk", "pk", "email").order_by(F("pk").desc())[1:3]
            assert await stochelo.alist(rows) == expected[1:3]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def _grouped_users(alias, fields):
    users = CpiUser.objects.using(alias)
    if fields == "key":
        groups = users.values("pk")
    elif fields == "parts":
        groups = users.values("id", "tenant_id")
    else:
        groups = users.values(key=F("pk"))
    matches = Count("id", filter=Q(email="carol@t2.example"))
    return groups.annotate(matches=matches).filter(matches=1).order_by("-pk")


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
@pytest.mark.parametrize("fields", ["key", "parts", "alias"])
@pytest.mark.parametrize("bulk", [False, True])
def test_grouped_composite_update_selects_the_complete_key(request, fixture, fields, bulk):
    stock, native, _ = request.getfixturevalue(fixture)
    before = {u.pk: u.email for u in CpiUser.objects.using(stock)}
    key = next(pk for pk, email in before.items() if email == "carol@t2.example")
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=native):
        target = _grouped_users(native, fields)
        if bulk:
            items = [CpiUser(pk=pk, email="changed") for pk in before]
            assert target.bulk_update(items, ["email"], batch_size=1) == 1
        else:
            assert target.update(email="changed") == 1
        after = {u.pk: u.email for u in CpiUser.objects.using(native)}
        assert after == {**before, key: "changed"}
        transaction.set_rollback(True, using=native)
    assert {u.pk: u.email for u in CpiUser.objects.using(stock)} == before


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_model_key_survives_extra_composite_column(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    before = {u.pk: u.email for u in CpiUser.objects.using(stock)}
    key = next(pk for pk, email in before.items() if email == "carol@t2.example")
    other = next(pk for pk in before if pk[0] != key[0] and pk[1] == key[1])
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=native):
        users = CpiUser.objects.using(native)
        rows = users.extra(select={"tenant_id": "%s", "marker": "33"}, select_params=[other[0]])
        user, created = rows.update_or_create(pk=key, defaults={"email": "changed"})
        assert not created
        assert {u.pk: u.email for u in users} == {**before, key: "changed"}
        assert (user.pk, user.marker) == (key, 33)
        transaction.set_rollback(True, using=native)
    assert {u.pk: u.email for u in CpiUser.objects.using(stock)} == before


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_in_bulk_masks_extra_composite_identity_columns(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    expected = {u.pk: u.email for u in CpiUser.objects.using(stock)}
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = CpiUser.objects.using(native).extra(select={"tenant_id": "999", "marker": "33"})
        result = rows.in_bulk(list(expected))
        assert {key: obj.email for key, obj in result.items()} == expected
        assert all(obj.pk == key and obj.marker == 33 for key, obj in result.items())


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_grouped_update_cannot_split_a_partial_composite_key(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)
    users = CpiUser.objects.using(native)
    with stochelo.patch_django(), stochelo.direct_driver():
        grouped = users.order_by().values("id").annotate(n=Count("tenant_id")).filter(n=1)
        assert list(grouped) == []
        with pytest.raises(DatabaseError), transaction.atomic(using=native):
            grouped.update(email="changed")
    assert not CpiUser.objects.using(stock).filter(email="changed").exists()


@pytest.mark.parametrize("bulk", [False, True])
def test_async_grouped_composite_update_rolls_back(pg_read_env, bulk):
    stock, native, _ = pg_read_env
    users = CpiUser.objects.using(stock)
    before = {u.pk: u.email for u in users}
    key = next(pk for pk, email in before.items() if email == "carol@t2.example")

    async def update():
        async with stochelo.aatomic(using=native):
            target = _grouped_users(native, "key")
            if bulk:
                items = [CpiUser(pk=pk, email="changed") for pk in before]
                assert await target.abulk_update(items, ["email"], batch_size=1) == 1
            else:
                assert await target.aupdate(email="changed") == 1
            after = {u.pk: u.email async for u in CpiUser.objects.using(native)}
            assert after == {**before, key: "changed"}
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(update())
    assert {u.pk: u.email for u in users.all()} == before


@pytest.mark.parametrize("named", [False, True])
def test_repeated_composite_projection(pg_read_env, named):
    stock, native, _ = pg_read_env

    def rows(alias):
        return (
            CpiComment.objects.using(alias).order_by("tenant_id", "id")
            .values_list("pk", "score", "pk", named=named)
        )

    expected = list(rows(stock))
    assert expected[0][0] == expected[0][2] == (1, 1)

    async def verify():
        actual = [row async for row in rows(native).aiterator(chunk_size=2)]
        assert actual == expected
        if named:
            assert actual[0]._fields == expected[0]._fields
        assert await rows(native).aget(pk=(1, 1)) == expected[0]
        assert await rows(native).acount() == len(expected)

    async def in_transaction():
        async with stochelo.aatomic(using=native):
            await verify()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(in_transaction())
        with transaction.atomic(using=native):
            asyncio.run(verify())


def test_sliced_distinct_exists_preserves_alias_with_composite_projection(pg_read_env):
    stock, native, _ = pg_read_env

    def users(alias):
        return (
            CpiComment.objects.using(alias).order_by()
            .annotate(a=F("score")).values("user", "a").distinct()
        )

    offsets = (3, 4, 5)
    expected = [bool(users(stock)[i:]) for i in offsets]
    assert expected == [True, True, False]

    async def verify():
        async with stochelo.aatomic(using=native):
            assert [await users(native)[i:].aexists() for i in offsets] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [users(native)[i:].exists() for i in offsets] == expected
        asyncio.run(verify())


def test_combined_composite_projections_async(pg_read_env):
    stock, native, _ = pg_read_env
    expected = sorted(CpiUser.objects.using(stock).values_list("pk", "email"))

    async def scenario():
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = CpiUser.objects.using(native).order_by()
            combined = rows.union(rows).order_by()
            stochelo.reset_async_wire_telemetry()
            flat = combined.values_list("pk", flat=True)
            assert sorted([key async for key in flat]) == [pk for pk, _ in expected]
            named = combined.values_list("pk", "email", named=True)
            assert sorted([(row.pk, row.email) async for row in named]) == expected
            values = combined.values("pk", "email")
            assert sorted([(row["pk"], row["email"]) async for row in values]) == expected
            assert stochelo.get_async_wire_telemetry().async_wire_executions == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_in_subquery_validation(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        users = CpiUser.objects.using(alias)
        invalid = (
            (Subquery(users.values("tenant_id", "id")), OutputFieldIsNoneError),
            (users.values("pk", "tenant_id"), ValueError),
        )
        for subquery, error in invalid:
            with pytest.raises(error), transaction.atomic(using=alias):
                users.filter(pk__in=subquery).update(email="changed")
                transaction.set_rollback(True, using=alias)
            assert not users.filter(email="changed").exists()

    scenario(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)

    def valid_keys(alias):
        users = CpiUser.objects.using(alias)
        keys = users.filter(id=1)
        return (
            users.filter(pk__in=keys.values("tenant_id", "id")).count(),
            users.filter(pk__in=Subquery(keys.values("pk"))).count(),
        )

    assert _assert_read_parity(valid_keys, stock, native) == (2, 2)


@pytest.mark.parametrize("batch_size", [None, 2])
def test_composite_bulk_update_parameter_limit(sqlite_read_env, batch_size):
    stock, native, _ = sqlite_read_env

    def update(alias):
        rows = CpiComment.objects.using(alias)
        changes = [
            CpiComment(pk=(1, 1), text="first", score=101),
            CpiComment(pk=(1, 2), text="second", score=102),
            CpiComment(pk=("1", 1), text="repeat", score=103),
            CpiComment(pk=(2, 4), text="filtered", score=104),
        ]
        with transaction.atomic(using=alias):
            count = rows.filter(tenant_id=1).bulk_update(
                changes, ["score", "text"], batch_size=batch_size
            )
            values = list(rows.order_by("id").values_list("score", "text"))
            transaction.set_rollback(True, using=alias)
        return count, values

    expected = update(stock)
    assert expected[0] == (2 if batch_size is None else 3)
    assert expected[1][0] == ((101, "first") if batch_size is None else (103, "repeat"))
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            conn = connections[alias]
            conn.ensure_connection()
            limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
            previous = conn.connection.setlimit(limit, 24)
            try:
                stochelo.reset_telemetry()
                assert update(alias) == expected
                assert stochelo.get_telemetry().fallback_executions == 0
            finally:
                conn.connection.setlimit(limit, previous)


@pytest.mark.parametrize("batch_size", [None, 2])
def test_composite_bulk_update_expressions(pg_read_env, batch_size):
    stock, native, _ = pg_read_env

    def changes():
        return [
            CpiComment(pk=(1, 1), score=F("score") + 2, text="one"),
            CpiComment(pk=(1, 2), score=50, text="two"),
            CpiComment(pk=(1, 1), score=F("score") + 5, text="again"),
            CpiComment(pk=(2, 4), score=F("score") - 1, text="ignored"),
        ]

    fields = ["score", "text"]
    rows = CpiComment.objects.using(stock)
    with transaction.atomic(using=stock):
        rows.filter(id=1).update(score=100)
        count = rows.filter(tenant_id=1).bulk_update(changes(), fields, batch_size=batch_size)
        expected = list(rows.order_by("id").values_list(*fields))
        transaction.set_rollback(True, using=stock)
    assert expected[0] == ((102, "one") if batch_size is None else (107, "again"))

    class Rollback(Exception):
        pass

    async def write(alias):
        rows = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                await rows.filter(id=1).aupdate(score=100)
                selected = rows.filter(tenant_id=1)
                assert await selected.abulk_update(changes(), fields, batch_size=batch_size) == count
                assert [row async for row in rows.order_by("id").values_list(*fields)] == expected
                raise Rollback
        assert (await rows.aget(id=1)).score == 10

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(write(alias))


def test_composite_bulk_update_partial_failure(pg_read_env):
    stock, native, _ = pg_read_env
    original = list(CpiUser.objects.using(stock).order_by("pk").values_list("email", flat=True))

    async def write(alias):
        users = CpiUser.objects.using(alias)
        changes = [
            CpiUser(pk=(1, 1), email="must roll back"),
            CpiUser(pk=(2, 1), email=None),
        ]
        with pytest.raises(IntegrityError):
            await users.abulk_update(changes, ["email"], batch_size=1)
        assert [user.email async for user in users.order_by("pk")] == original

    asyncio.run(write(stock))
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(write(alias))


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
@pytest.mark.parametrize("use_async", [False, True])
def test_bulk_conflict_field_iterators(request, fixture, use_async):
    stock, native, _ = request.getfixturevalue(fixture)

    def verify(alias):
        entries = CpiImplicitKey.objects.using(alias)
        entries.create(number=451, code="before", label="old")
        batch = [
            CpiImplicitKey(number=451, code="before", label=Value("updated")),
            CpiImplicitKey(number=451, code="after", label=Value("inserted")),
        ]
        options = {
            "update_conflicts": True,
            "unique_fields": iter(["number", "code"]),
            "update_fields": iter(["label"]),
        }
        selected = entries.filter(number=451)
        try:
            if use_async:
                asyncio.run(entries.abulk_create(batch, **options))
            else:
                entries.bulk_create(batch, **options)
            assert list(selected.order_by("code").values_list("code", "label")) == [
                ("after", "inserted"),
                ("before", "updated"),
            ]
        finally:
            selected.delete()

    verify(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        verify(native)


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_create_missing_key_components(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def create(alias):
        with transaction.atomic(using=alias):
            assert CpiTextKey.objects.using(alias).create(pk=None).pk == ""
            entries = CpiImplicitKey.objects.using(alias)
            assert entries.create(pk=(2, None)).pk == (2, "")
            assert entries.create(code="omitted").pk == (0, "omitted")
            with pytest.raises(IntegrityError), transaction.atomic(using=alias):
                entries.create(number=None, code="explicit")
            assert not entries.filter(code="explicit").exists()
            batch = [CpiImplicitKey(pk=(3, None)), CpiImplicitKey(pk=(4, "ok"))]
            entries.bulk_create(batch)
            assert [obj.pk for obj in batch] == [(3, ""), (4, "ok")]
            assert entries.get(number=3).code == ""
            transaction.set_rollback(True, using=alias)

    create(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            create(alias)


@pytest.mark.parametrize("deferred", [False, True])
def test_composite_locked_upsert(pg_read_env, deferred):
    stock, native, seed = pg_read_env
    first, second = seed["tenants"]

    class Rollback(Exception):
        pass

    async def upsert(alias):
        comments = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                other = (second.pk, 1)
                obj, created = await comments.aupdate_or_create(
                    pk=other, defaults={"text": "other", "score": 77}
                )
                assert created and obj.pk == other
                query = comments.only("score") if deferred else comments
                calls = []

                def score():
                    calls.append(True)
                    return 42

                obj, created = await query.aupdate_or_create(
                    text="first", defaults={"score": score if deferred else 42}
                )
                assert not created and obj.pk == (first.pk, 1) and obj.score == 42
                assert calls == ([True] if deferred else [])
                assert (await comments.aget(pk=obj.pk)).score == 42
                assert (await comments.aget(pk=other)).score == 77
                assert (await comments.aget(pk=(first.pk, 2))).score == 20
                raise Rollback
        assert (await comments.aget(pk=(first.pk, 1))).score == 10
        assert not await comments.filter(pk=other).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            stochelo.reset_async_wire_telemetry()
            asyncio.run(upsert(alias))
            assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("operation", ["save", "upsert", "callable"])
def test_async_save_expressions(pg_read_env, operation):
    stock, native, seed = pg_read_env
    first, second = seed["tenants"]

    class Rollback(Exception):
        pass

    async def update(alias):
        entries = CpiComment.objects.using(alias)
        key = (first.pk, 1)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                await entries.filter(pk=key).aupdate(score=77)
                await entries.acreate(pk=(second.pk, 1), text="other", score=33)
                query = entries.only("score")
                values = {"score": F("score") + 2, "text": models.functions.Upper("text")}
                if operation == "save":
                    obj = await query.aget(pk=key)
                    for field, value in values.items():
                        setattr(obj, field, value)
                    await obj.asave(using=alias, update_fields=values)
                else:
                    if operation == "callable":
                        values["score"] = lambda: F("score") + 2
                    obj, created = await query.aupdate_or_create(pk=key, defaults=values)
                    assert not created
                assert (obj.score, obj.text) == (79, "FIRST")
                await obj.asave(using=alias, update_fields=["score"])
                assert (await entries.aget(pk=key)).score == 79
                assert (await entries.aget(pk=(second.pk, 1))).score == 33
                raise Rollback
        assert (await entries.aget(pk=key)).score == 10

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            stochelo.reset_async_wire_telemetry()
            asyncio.run(update(alias))
            assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize("upsert", [False, True])
def test_compiled_save_keeps_composite_key_and_transaction(pg_read_env, upsert):
    stock, native, seed = pg_read_env
    first, second = seed["tenants"]
    key = (first.pk, 1)
    other = (second.pk, 1)

    async def update(alias):
        entries = CpiComment.objects.using(alias)
        with pytest.raises(RuntimeError, match="undo"):
            async with stochelo.aatomic(using=alias):
                await entries.filter(pk=key).aupdate(score=13)
                await entries.acreate(pk=other, text="other", score=33)
                score = models.functions.Floor(F("score") * 1.25)
                if upsert:
                    row, created = await entries.aupdate_or_create(
                        pk=key, defaults={"score": score, "text": "changed"}
                    )
                    assert not created
                else:
                    row = await entries.aget(pk=key)
                    row.score = score
                    row.text = "changed"
                    await row.asave(using=alias, update_fields=["score", "text"])
                assert row.score == 16
                saved = await entries.aget(pk=key)
                assert (saved.score, saved.text) == (16, "changed")
                assert (await entries.aget(pk=other)).score == 33
                assert (await entries.aget(pk=(first.pk, 2))).score == 20
                raise RuntimeError("undo")
        assert (await entries.aget(pk=key)).score == 10
        assert not await entries.filter(pk=other).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(update(alias))


@pytest.mark.parametrize("expression", [F("missing"), Count("score"), models.Window(Sum("score"))])
def test_async_save_expression_errors(pg_read_env, expression):
    stock, native, seed = pg_read_env
    key = seed["comments"][0].pk

    async def update(alias):
        entries = CpiComment.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            with pytest.raises(FieldError):
                await entries.aupdate_or_create(pk=key, defaults={"score": expression})
            assert (await entries.aget(pk=key)).score == 10

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(update(alias))


@pytest.mark.parametrize("operation", ["asave", "acreate", "aget_or_create", "aupdate_or_create"])
def test_async_insert_expressions(pg_read_env, operation):
    stock, native, seed = pg_read_env
    tenant = seed["tenants"][0]

    class Rollback(Exception):
        pass

    async def insert(alias):
        entries = CpiComment.objects.using(alias)
        key = (tenant.pk, 24)

        async def create(values):
            if operation == "asave":
                obj = CpiComment(pk=key, **values)
                await obj.asave(using=alias, force_insert=True)
                return obj
            if operation == "acreate":
                return await entries.acreate(pk=key, **values)
            obj, created = await getattr(entries, operation)(pk=key, defaults=values)
            assert created
            return obj

        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                with pytest.raises(ValueError, match="Failed to insert expression"):
                    async with stochelo.aatomic(using=alias):
                        await create({"score": F("score") + 1})
                obj = await create({"score": Value(12), "text": models.functions.Upper(Value("new"))})
                assert (obj.pk, obj.score, obj.text) == (key, 12, "NEW")
                assert not obj._state.adding and obj._state.db == alias
                assert (await entries.aget(pk=key)).text == "NEW"
                raise Rollback
        assert not await entries.filter(pk=key).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            stochelo.reset_async_wire_telemetry()
            asyncio.run(insert(alias))
            assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


@pytest.mark.parametrize(
    "operation, kwargs, error",
    [
        ("acreate", {"pk": (1,)}, ValueError),
        ("aget_or_create", {"pk": None}, ValueError),
        ("aupdate_or_create", {"pk": (1,)}, ValueError),
        ("aget_or_create", {"pk__in": [(1,)]}, ValueError),
        ("aupdate_or_create", {"pk": (1, "bad")}, ValueError),
        ("aget_or_create", {"unknown": 1}, FieldError),
        ("aupdate_or_create", {"id": "bad"}, ValueError),
    ],
)
def test_invalid_async_write_lookup(pg_read_env, operation, kwargs, error):
    stock, native, _ = pg_read_env
    with pytest.raises(error) as expected:
        getattr(CpiComment.objects.using(stock), operation[1:])(**kwargs)

    async def write(alias):
        entries = CpiComment.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            with pytest.raises(error) as actual:
                await getattr(entries, operation)(**kwargs)
            assert str(actual.value) == str(expected.value)
            assert await entries.acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(write(alias))


@pytest.mark.parametrize(
    "lookup, value",
    [
        ("id", True),
        ("id__in", [False, b"2"]),
        ("id__range", [1.3, 3.9]),
        ("id__gte", 1.2),
        ("id__lt", 1.2),
        ("score__gte", -0.1),
        ("score__lt", -0.1),
        ("pk__gt", (1, 1.2)),
        ("pk__lt", (1, 1.2)),
    ],
)
def test_async_integer_lookup_values(pg_read_env, lookup, value):
    stock, native, seed = pg_read_env
    key = seed["comments"][0].pk
    entries = CpiComment.objects.using(stock)
    entries.filter(pk=key).update(score=-1)
    kwargs = {lookup: value}
    expected = list(entries.filter(**kwargs).values_list("tenant_id", "id"))

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = CpiComment.objects.using(alias).filter(**kwargs).values_list("tenant_id", "id")
            assert [pk async for pk in rows] == expected

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            for alias in (stock, native):
                asyncio.run(read(alias))
    finally:
        entries.filter(pk=key).update(score=10)


@pytest.mark.parametrize("lookup", ["pk", "pk__gt", "pk__in"])
def test_invalid_async_integer_key_component(pg_read_env, lookup):
    stock, native, _ = pg_read_env
    pair = (1, "bad")
    kwargs = {lookup: [pair] if lookup == "pk__in" else pair}
    query = CpiComment.objects.using(stock).filter(**kwargs)
    with pytest.raises(ValueError) as expected:
        query.count()

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = CpiComment.objects.using(alias).filter(**kwargs)
            with pytest.raises(ValueError) as actual:
                await rows.acount()
            assert str(actual.value) == str(expected.value)
            assert await CpiComment.objects.using(alias).acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize(
    "lookup, value",
    [
        ("user_id", 32768),
        ("user_id__lt", 32768),
        ("user_id__gte", -32769),
        ("user_id__gt", 2**63),
        ("user_id__lte", -(2**80)),
        ("score__lte", 2**40),
        ("score__gte", -(2**40)),
    ],
)
def test_integer_lookup_bounds(pg_read_env, sqlite_read_env, lookup, value):
    pg_stock, pg_native, _ = pg_read_env
    sq_stock, sq_native, _ = sqlite_read_env
    kwargs = {lookup: value}
    entries = CpiComment.objects.all()

    def queries(rows):
        return [
            query.order_by("id").values_list("id", flat=True)
            for query in (rows.filter(**kwargs), rows.exclude(**kwargs))
        ]

    expected = {
        alias: [list(query) for query in queries(entries.using(alias))]
        for alias in (pg_stock, sq_stock)
    }

    async def read(alias, querysets):
        async with stochelo.aatomic(using=alias):
            return [[item async for item in query.using(alias)] for query in querysets]

    with stochelo.patch_django(), stochelo.direct_driver():
        querysets = queries(CpiComment.objects.all())
        assert [list(query.using(sq_native)) for query in querysets] == expected[sq_stock]
        for alias in (pg_stock, pg_native):
            assert asyncio.run(read(alias, querysets)) == expected[pg_stock]


@pytest.mark.parametrize("lookup", ["score__in", "score__range"])
@pytest.mark.parametrize("value", [2**63, -(2**63) - 1])
def test_sqlite_wide_integer_lookups(sqlite_read_env, lookup, value):
    stock, native, _ = sqlite_read_env
    kwargs = {lookup: [1, value]}
    with pytest.raises(OverflowError) as expected:
        CpiComment.objects.using(stock).filter(**kwargs).count()
    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            with pytest.raises(OverflowError) as actual:
                CpiComment.objects.using(alias).filter(**kwargs).count()
            assert str(actual.value) == str(expected.value)


@pytest.mark.parametrize(
    "condition",
    [
        Q(user_id=1) ^ Q(score__gt=20),
        Q(user_id=1) ^ Q(score__gt=20) ^ Q(id__gte=3),
        Q(pk__in=[]) ^ Q(user_id__isnull=True) ^ Q(score=10),
        Q(id__gt=32767) ^ Q(id__lte=3) ^ Q(text__startswith="f"),
        Q(user_id=1) ^ (Q(score__lt=20) | Q(text="third")) ^ ~Q(id=2) ^ Q(score=50),
        Q(user__email__contains="@") ^ Q(score=50),
        Q(user_id=1) ^ ~Q(user_id=2),
        Q(user_id__isnull=True) ^ Q(user_id__lt=32768),
        Q.create([~Q(user_id=1)], connector=Q.XOR),
        (~Q(user_id=1) & ~Q(user_id__gt=-(2**70))) | Q(id=1),
    ],
)
def test_async_xor_and_nested_negation(pg_read_env, sqlite_read_env, condition):
    pg_stock, pg_native, _ = pg_read_env
    sq_stock, sq_native, _ = sqlite_read_env

    def queries(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        return [q.values_list("id", flat=True) for q in (rows.filter(condition), rows.exclude(condition))]

    expected = [list(q) for q in queries(pg_stock)]
    sqlite_expected = [list(q) for q in queries(sq_stock)]

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert [[item async for item in q] for q in queries(alias)] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert [list(q) for q in queries(sq_native)] == sqlite_expected
        stochelo.reset_async_wire_telemetry()
        for alias in (pg_stock, pg_native):
            asyncio.run(read(alias))
        assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


def test_impossible_integer_lookups_skip_postgres(pg_read_env):
    stock, native, _ = pg_read_env
    statements = []

    def observe(execute, sql, params, many, context):
        if sql.startswith("SELECT"):
            statements.append(sql)
        return execute(sql, params, many, context)

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            with connections[alias].execute_wrapper(observe):
                for n in (32768, -(2**80)):
                    entries = CpiComment.objects.using(alias).filter(id=n, score=10)
                    assert await entries.acount() == 0
                    assert not await entries.aexists()
                    assert not [obj async for obj in entries]

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))
            assert not statements


@pytest.mark.parametrize("mode", ["sqlite", "postgres", "async"])
@pytest.mark.parametrize("operation", ["create", "get_or_create", "update_or_create"])
@pytest.mark.parametrize("field", ["pk", "number"])
def test_create_preserves_key_default_order(request, mode, operation, field):
    env = "sqlite_read_env" if mode == "sqlite" else "pg_read_env"
    stock, native, _ = request.getfixturevalue(env)

    def insert(alias, use_async):
        rows = CpiAllocatedKey.objects.using(alias)
        before = next(_key_values)
        kwargs = {field: None}

        async def create():
            async with stochelo.aatomic(using=alias):
                return await getattr(rows, "a" + operation)(**kwargs)

        result = asyncio.run(create()) if use_async else getattr(rows, operation)(**kwargs)
        row = result if operation == "create" else result[0]
        saved = rows.values_list("number", "sequence").get(pk=row.pk)
        assert saved == (row.pk, row.sequence)
        return row.pk - before, row.sequence - before

    expected = insert(stock, False)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert insert(native, mode == "async") == expected


def test_upsert_defaults_with_key(pg_read_env):
    stock, native, seed = pg_read_env
    first, second = seed["tenants"]

    class Rollback(Exception):
        pass

    async def upsert(alias):
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                entries = CpiDatabaseKey.objects.using(alias)
                calls = []

                def key():
                    calls.append(True)
                    return 11

                obj, created = await entries.aupdate_or_create(
                    label="one", defaults={"pk": key}, create_defaults={"number": 10}
                )
                assert created and obj.pk == 10 and not calls
                obj, created = await entries.aupdate_or_create(label="one", defaults={"pk": key})
                assert not created and obj.pk == 11 and calls == [True]
                assert (await entries.aget(pk=10)).label == "one"
                assert (await entries.aget(pk=11)).label == "one"

                keys = CpiImplicitKey.objects.using(alias)
                await keys.acreate(pk=(6, "orig"), label="original")
                await keys.acreate(pk=(6, ""), label="existing")
                obj, created = await keys.only("number").aupdate_or_create(
                    code="orig", defaults={"code": None}
                )
                assert not created and obj.pk == (6, "") and obj.label == "existing"

                comments = CpiComment.objects.using(alias)
                obj, created = await comments.aupdate_or_create(
                    text="added", defaults={"tenant_id": second.pk, "id": 2, "score": 7}
                )
                assert created and obj.pk == (second.pk, 2)
                obj, created = await comments.aupdate_or_create(
                    text="second", defaults={"tenant_id": second.pk, "score": 88}
                )
                assert not created and obj.pk == (second.pk, 2)
                assert (await comments.aget(pk=(second.pk, 2))).text == "second"
                assert (await comments.aget(pk=(first.pk, 2))).score == 20
                with pytest.raises(CpiComment.NotUpdated):
                    await comments.only("score").aupdate_or_create(text="first", defaults={"id": 27})
                assert (await comments.aget(pk=(first.pk, 1))).score == 10
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            stochelo.reset_async_wire_telemetry()
            asyncio.run(upsert(alias))
            assert stochelo.get_async_wire_telemetry().async_wire_fallbacks == 0


def test_async_create_missing_key_components(pg_read_env):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def create(alias):
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                assert (await CpiTextKey.objects.using(alias).acreate(pk=None)).pk == ""
                entries = CpiImplicitKey.objects.using(alias)
                obj, created = await entries.aget_or_create(pk=(2, None))
                assert created and obj.pk == (2, "")
                with pytest.raises(IntegrityError):
                    async with stochelo.aatomic(using=alias):
                        await entries.acreate(pk=None)
                row = await CpiDefaultKey.objects.using(alias).acreate(pk=(3, None), label="new")
                assert row.pk == (3, 1)
                batch = [CpiImplicitKey(pk=(3, None)), CpiImplicitKey(pk=(4, "ok"))]
                await entries.abulk_create(batch)
                assert [obj.pk for obj in batch] == [(3, ""), (4, "ok")]
                assert (await entries.aget(number=3)).code == ""
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(create(alias))


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Database defaults count as unset from Django 6.1")
@pytest.mark.parametrize("options", [{"force_update": True}, {"update_fields": ["label"]}])
def test_database_key_forced_update(pg_read_env, options):
    stock, native, _ = pg_read_env

    async def write(alias):
        async with stochelo.aatomic(using=alias):
            with pytest.raises(ValueError, match="no primary key"):
                async with stochelo.aatomic(using=alias):
                    await CpiDatabaseKey(label="new").asave(using=alias, **options)
            assert not await CpiDatabaseKey.objects.using(alias).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            with transaction.atomic(using=alias):
                with pytest.raises(ValueError, match="no primary key"):
                    CpiDatabaseKey(number=None, label="new").save(using=alias, **options)
                assert transaction.get_rollback(using=alias)
            asyncio.run(write(alias))


@pytest.mark.parametrize("operation", ["create", "save", "bulk", "upsert"])
def test_async_database_default_primary_key(pg_read_env, operation):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def write(alias):
        objects = CpiDatabaseKey.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                if operation == "create":
                    obj = await objects.acreate(label="new")
                elif operation == "save":
                    obj = CpiDatabaseKey(number=None, label="new")
                    await obj.asave(using=alias)
                elif operation == "bulk":
                    obj, other = await objects.abulk_create([
                        CpiDatabaseKey(label="new"), CpiDatabaseKey(pk=91, label="explicit")
                    ])
                    assert other.pk == 91
                else:
                    obj, created = await objects.aupdate_or_create(label="new")
                    assert created
                assert obj.pk == 24 and not obj._state.adding
                assert (await objects.aget(pk=24)).label == "new"
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(write(alias))


def test_async_save_primary_key_only(pg_read_env):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def save(alias):
        objects = CpiTextKey.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                row = CpiTextKey(pk="key-only")
                await row.asave(using=alias)
                assert row._state.db == alias and not row._state.adding
                existing = CpiTextKey(pk=row.pk)
                await existing.asave(using=alias, force_update=True)
                assert existing._state.db == alias and not existing._state.adding
                assert await objects.filter(pk=row.pk).acount() == 1
                with pytest.raises(CpiTextKey.NotUpdated):
                    async with stochelo.aatomic(using=alias):
                        await CpiTextKey(pk="missing").asave(using=alias, force_update=True)
                assert not await objects.filter(pk="missing").aexists()
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(save(alias))
            assert not CpiTextKey.objects.using(stock).filter(pk="key-only").exists()


@pytest.mark.parametrize("mode", ["full", "partial", "deferred"])
def test_composite_instance_save_transaction(pg_read_env, mode):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def save(alias):
        comments = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                extra = CpiComment(pk=(2, 2), text="other tenant", score=50)
                await extra.asave(using=alias, force_insert=True)
                assert not extra._state.adding
                assert extra._state.db == alias
                source = comments.only("score") if mode == "deferred" else comments
                obj = await source.aget(pk=(1, 2))
                await comments.filter(pk=obj.pk).aupdate(text="pending")
                obj.score = 75
                fields = ["score"] if mode == "partial" else None
                await obj.asave(using=alias, update_fields=fields)
                result = await comments.aget(pk=(1, 2))
                assert result.text == ("second" if mode == "full" else "pending")
                assert result.score == 75
                assert (await comments.aget(pk=(2, 2))).score == 50
                assert (await comments.aget(pk=(1, 1))).score == 10
                assert ("text" in obj.get_deferred_fields()) == (mode == "deferred")
                raise Rollback
        assert (await comments.aget(pk=(1, 2))).score == 20
        assert not await comments.filter(pk=(2, 2)).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(save(alias))


def test_composite_instance_save_default_key(pg_read_env):
    stock, native, _ = pg_read_env

    def snapshot(obj, error, label):
        return error, type(obj.number), obj._state.adding, label

    rows = CpiDefaultKey.objects.using(stock)
    with transaction.atomic(using=stock):
        rows.create(tenant_id=2, number=1, label="original")
        obj = CpiDefaultKey(tenant_id=2, label="new")
        error = None
        try:
            with transaction.atomic(using=stock):
                obj.save(using=stock, force_update=True)
        except ValueError as exc:
            error = str(exc)
        expected = snapshot(obj, error, rows.get(pk=(2, 1)).label)
        transaction.set_rollback(True, using=stock)

    class Rollback(Exception):
        pass

    async def save(alias):
        async with stochelo.aatomic(using=alias):
            first = CpiDefaultKey(tenant_id=2, label="original")
            await first.asave(using=alias)
            assert first.pk == (2, 1)
            obj = CpiDefaultKey(tenant_id=2, label="new")
            error = None
            try:
                async with stochelo.aatomic(using=alias):
                    await obj.asave(using=alias, force_update=True)
            except ValueError as exc:
                error = str(exc)
            await first.arefresh_from_db(using=alias)
            assert snapshot(obj, error, first.label) == expected
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            with pytest.raises(Rollback):
                asyncio.run(save(alias))


def test_composite_instance_save_missing_key(pg_read_env):
    stock, native, _ = pg_read_env

    async def save(alias):
        async with stochelo.aatomic(using=alias):
            with pytest.raises(ValueError, match="no primary key"):
                async with stochelo.aatomic(using=alias):
                    await CpiComment(tenant_id=1).asave(using=alias, force_update=True)
            with pytest.raises(CpiComment.NotUpdated):
                async with stochelo.aatomic(using=alias):
                    await CpiComment(pk=(1, 99), score=8).asave(using=alias, update_fields=["score"])
            assert not await CpiComment.objects.using(alias).filter(pk=(1, 99)).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(save(alias))


@pytest.mark.parametrize("fields", [None, ["text"], ["pk"], []])
def test_composite_instance_refresh_transaction(pg_read_env, fields):
    stock, native, _ = pg_read_env

    def snapshot(obj):
        return obj.pk, obj.__dict__.get("text"), obj.score, obj.get_deferred_fields()

    rows = CpiComment.objects.using(stock)
    original = snapshot(rows.get(pk=(1, 2)))
    with transaction.atomic(using=stock):
        obj = rows.defer("text").get(pk=(1, 2))
        rows.filter(pk=obj.pk).update(text="pending", score=75)
        obj.refresh_from_db(using=stock, fields=fields)
        expected = snapshot(obj)
        transaction.set_rollback(True, using=stock)

    class Rollback(Exception):
        pass

    async def refresh(alias):
        comments = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                obj = await comments.defer("text").aget(pk=(1, 2))
                await comments.filter(pk=obj.pk).aupdate(text="pending", score=75)
                await obj.arefresh_from_db(using=alias, fields=fields)
                assert snapshot(obj) == expected
                await obj.arefresh_from_db(using=alias, fields=["score", "text"])
                assert (obj.pk, obj.score, obj.text) == ((1, 2), 75, "pending")
                raise Rollback
        assert snapshot(await comments.aget(pk=(1, 2))) == original

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(refresh(alias))


@pytest.mark.parametrize("fields", [None, ["user_id"], ["user"]])
def test_composite_instance_refresh_related_cache(pg_read_env, fields):
    stock, native, _ = pg_read_env

    def snapshot(obj):
        return (obj.user_id, obj.get_deferred_fields(), set(obj._state.fields_cache))

    def refresh(alias):
        comments = CpiComment.objects.using(alias)
        with transaction.atomic(using=alias):
            obj = comments.defer("score").get(pk=(1, 2))
            obj.user = CpiUser.objects.using(alias).get(pk=(1, 1))
            comments.filter(pk=obj.pk).update(user_id=2)
            obj.refresh_from_db(using=alias, fields=fields)
            transaction.set_rollback(True, using=alias)
            return snapshot(obj)

    expected = refresh(stock)
    assert "user" not in expected[2]

    class Rollback(Exception):
        pass

    async def refresh_async(alias):
        comments = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                obj = await comments.defer("score").aget(pk=(1, 2))
                obj.user = await CpiUser.objects.using(alias).aget(pk=(1, 1))
                await comments.filter(pk=obj.pk).aupdate(user_id=2)
                await obj.arefresh_from_db(using=alias, fields=fields)
                assert snapshot(obj) == expected
                raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            assert refresh(alias) == expected
            asyncio.run(refresh_async(alias))


def test_composite_instance_delete_transaction(pg_read_env):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def delete(alias):
        comments = CpiComment.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                await comments.acreate(tenant_id=2, id=2, text="other tenant")
                obj = await comments.aget(pk=(1, 2))
                assert await obj.adelete(using=alias) == (1, {CpiComment._meta.label: 1})
                assert obj.pk == (None, None)
                assert not await comments.filter(pk=(1, 2)).aexists()
                assert await comments.filter(pk=(2, 2)).aexists()
                assert await comments.filter(pk=(1, 1)).aexists()
                missing = CpiComment(pk=(1, 2))
                with pytest.raises(CpiComment.DoesNotExist):
                    await missing.arefresh_from_db(using=alias)
                assert await missing.adelete(using=alias) == (0, {CpiComment._meta.label: 0})
                assert missing.pk == (None, None)
                raise Rollback
        assert await comments.filter(pk=(1, 2)).aexists()
        assert not await comments.filter(pk=(2, 2)).aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(delete(alias))


@pytest.mark.parametrize("batch_size", [None, 2])
def test_composite_bulk_update_transaction(pg_read_env, batch_size):
    stock, native, _ = pg_read_env

    def changes():
        return [
            CpiUser(pk=(1, 1), email="new-a"),
            CpiUser(pk=(2, 1), email="new-b"),
            CpiUser(pk=(1, 1), email="again"),
            CpiUser(pk=(1, 2), email="filtered"),
        ]

    rows = CpiUser.objects.using(stock)
    original = list(rows.order_by("pk").values_list("email", flat=True))
    with transaction.atomic(using=stock):
        updated = rows.filter(id=1).bulk_update(changes(), ["email"], batch_size=batch_size)
        expected = list(rows.order_by("pk").values_list("email", flat=True))
        transaction.set_rollback(True, using=stock)
    assert updated == (2 if batch_size is None else 3)
    assert expected == ["new-a" if batch_size is None else "again", original[1], "new-b", original[3]]

    class Rollback(Exception):
        pass

    async def write(alias):
        users = CpiUser.objects.using(alias)
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                count = await users.filter(id=1).abulk_update(
                    changes(), ["email"], batch_size=batch_size
                )
                assert count == updated
                assert [user.email async for user in users.order_by("pk")] == expected
                raise Rollback
        assert [user.email async for user in users.order_by("pk")] == original

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(write(alias))


@pytest.mark.parametrize("expression", [False, True])
def test_joined_composite_bulk_update(pg_read_env, expression):
    from django.db.models.functions import Upper

    stock, native, _ = pg_read_env
    original = list(CpiUser.objects.using(stock).order_by("pk").values_list("email", flat=True))
    new_email = Upper("email") if expression else "changed"
    changes = [CpiUser(pk=(1, 1), email=new_email), CpiUser(pk=(2, 1), email="ignored")]
    expected = original[0].upper() if expression else "changed"

    async def write():
        users = CpiUser.objects.using(native)
        with pytest.raises(RuntimeError, match="undo"):
            async with stochelo.aatomic(using=native):
                selected = users.filter(tenant__name="tenant-alpha")
                assert await selected.abulk_update(changes, ["email"]) == 1
                assert [user.email async for user in users.order_by("pk")] == [expected, *original[1:]]
                raise RuntimeError("undo")
        assert [user.email async for user in users.order_by("pk")] == original

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(write())


@pytest.mark.parametrize("shape", ["model", "pk", "tenant", "member"])
def test_composite_aggregate_transaction(pg_read_env, shape):
    stock, native, _ = pg_read_env

    def selection(alias):
        rows = CpiComment.objects.using(alias)
        if shape == "tenant":
            return rows.values("tenant_id").distinct()
        if shape == "pk":
            return rows.order_by("-id").values("pk")[1:3]
        if shape == "member":
            keys = rows.filter(pk=OuterRef("pk")).values("pk")
            return rows.filter(pk__in=keys).order_by("id").values_list("id", flat=True)[1:4]
        return rows.order_by("id")[1:4]

    def totals():
        if shape in ("tenant", "pk"):
            return {"total": Count("*")}
        return {"total": Count("id"), "score": Sum("score")}

    expected = selection(stock).aggregate(**totals())
    if shape in ("tenant", "pk"):
        assert expected == {"total": 2}
    else:
        assert expected == {"total": 3, "score": 90}

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            assert await selection(alias).aaggregate(**totals()) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))


def test_async_update_rejects_pk_alias(pg_read_env):
    stock, native, _ = pg_read_env

    class Rollback(Exception):
        pass

    async def update(alias):
        tenants = CpiTenant.objects.using(alias)
        users = CpiUser.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            tenant = await tenants.acreate(name="new")
            row = tenants.filter(pk=tenant.pk)
            with pytest.raises(FieldDoesNotExist, match="has no field named 'pk'"):
                await row.aupdate(name="changed", pk=91)
            with pytest.raises(FieldDoesNotExist):
                await row.none().aupdate(unknown=2)
            with pytest.raises(FieldError, match="updated individually"):
                await users.aupdate(pk=(1, 42))
            assert (await row.aget()).name == "new"
            assert await row.aupdate(id=91) == 1
            assert (await tenants.aget(pk=91)).name == "new"
            raise Rollback

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            with pytest.raises(Rollback):
                asyncio.run(update(alias))
            assert not CpiTenant.objects.using(alias).filter(pk=91).exists()


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_in_membership_update(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def update(alias, distinct):
        rows = CpiComment.objects.using(alias)
        keys = rows.order_by("id")
        if distinct:
            keys = keys.distinct()
        with transaction.atomic(using=alias):
            changed = rows.filter(pk__in=keys[1:3]).update(score=0)
            scores = list(rows.order_by("id").values_list("score", flat=True))
            transaction.set_rollback(True, using=alias)
            return changed, scores

    expected = update(stock, False)
    assert expected == (2, [10, 0, 0, 40, 50])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert update(native, False) == expected
        assert update(native, True) == expected


@pytest.mark.parametrize(
    ("shape", "expected"),
    [("slice", [3, 4]), ("excluded_slice", [1, 2, 5]), ("nullable", [4])],
)
def test_composite_in_membership_transaction(pg_read_env, shape, expected):
    stock, native, _ = pg_read_env

    def matches(alias):
        rows = CpiComment.objects.using(alias)
        if shape == "nullable":
            return rows.exclude(pk__in=rows.values("tenant_id", "user_id"))
        keys = rows.order_by("-id")[1:3]
        if shape == "excluded_slice":
            return rows.exclude(pk__in=keys)
        return rows.filter(pk__in=keys.values("pk"))

    assert list(matches(stock).order_by("id").values_list("id", flat=True)) == expected

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = matches(alias)
            assert await rows.acount() == len(expected)
            assert await rows.aexists()
            assert [row.id async for row in rows.order_by("id")] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize("projection", ["pk", "columns", "subquery"])
def test_correlated_composite_in_transaction(pg_read_env, projection):
    stock, native, _ = pg_read_env

    def matches(alias):
        rows = CpiComment.objects.using(alias)
        keys = rows.filter(pk=OuterRef("pk"), score__gt=15)
        if projection == "columns":
            return rows.filter(pk__in=keys.values("tenant_id", "id"))
        if projection == "subquery":
            return rows.exclude(pk__in=Subquery(keys.values("pk")))
        return rows.filter(pk__in=keys.values("pk"))

    expected = list(matches(stock).order_by("id").values_list("id", flat=True))
    assert expected == ([1] if projection == "subquery" else [2, 3, 4, 5])

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = matches(alias)
            assert await rows.acount() == len(expected)
            assert await rows.aexists()
            assert await rows.aaggregate(n=Count("id")) == {"n": len(expected)}
            assert [row.id async for row in rows.order_by("id")] == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_in_subquery_repeated_aliases(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        users = CpiUser.objects.using(alias)
        keys = users.values_list("id", "id")
        assert list(keys.filter(id1=1)) == [(1, 1), (1, 1)]
        if django.VERSION >= (6, 1):
            with pytest.raises(ValueError):
                users.filter(pk__in=keys).count()
        else:
            assert list(users.filter(pk__in=keys).values_list("pk", flat=True)) == [(1, 1), (2, 2)]

    scenario(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        scenario(native)


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_in_subquery_nullable_relation(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        comments = CpiComment.objects.using(alias)
        keys = comments.filter(user_id=None).values("user__tenant_id", "id")
        with transaction.atomic(using=alias):
            changed = comments.filter(pk__in=keys).update(text="changed")
            result = list(comments.filter(text="changed").values_list("id", flat=True))
            transaction.set_rollback(True, using=alias)
        return changed, result

    assert scenario(stock) == (1, [5])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert scenario(native) == (1, [5])


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_subquery_tuple_expressions(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scores(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        key = (F("tenant_id"), F("id"))
        direct = rows.filter(pk=key).values("score")[:1]
        listed = rows.filter(pk__in=[key]).values("score")[:1]
        return list(
            rows.annotate(a=Subquery(direct), b=Subquery(listed)).values_list("score", "a", "b")
        )

    result = _assert_read_parity(scores, stock, native)
    assert result == [(score, score, score) for score in (10, 20, 30, 40, 50)]


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_subquery_unresolved_tuple_reference(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def selected(alias):
        rows = CpiComment.objects.using(alias)
        nested = rows.filter(pk=(OuterRef("tenant_id"), OuterRef("id") + 1))
        return rows.annotate(next_score=Subquery(nested.values("score")[:1]))

    assert selected(stock).count() == 5
    with pytest.raises(ValueError) as expected:
        list(selected(stock))
    with stochelo.patch_django(), stochelo.direct_driver():
        assert selected(native).count() == 5
        with pytest.raises(ValueError) as actual:
            list(selected(native))
        assert str(actual.value) == str(expected.value)


def test_composite_subquery_tuple_transaction(pg_read_env):
    stock, native, _ = pg_read_env

    async def read(alias):
        async with stochelo.aatomic(using=alias):
            rows = CpiComment.objects.using(alias).order_by("id")
            inner = rows.filter(pk=(F("tenant_id"), F("id")))
            scores = rows.annotate(item=Subquery(inner.values("score")[:1]))
            assert [row.item async for row in scores] == [10, 20, 30, 40, 50]
            unresolved = rows.filter(pk=(OuterRef("tenant_id"), OuterRef("id")))
            projected = rows.annotate(item=Subquery(unresolved.values("score")[:1]))
            assert await projected.acount() == 5
            with pytest.raises(ValueError):
                [row async for row in projected]
            assert await rows.acount() == 5

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, native):
            asyncio.run(read(alias))


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_composite_expression_exclusion(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def exclusions(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        key = (F("tenant_id"), F("user_id"))
        return (
            list(rows.exclude(pk=key).values_list("id", flat=True)),
            list(rows.exclude(pk__gt=key).values_list("id", flat=True)),
            list(rows.exclude(pk__in=[key]).values_list("id", flat=True)),
            rows.exclude(pk__lte=(F("user_id"), F("id"))).count(),
            list(rows.exclude(user__pk=key).values_list("id", flat=True)),
            list(rows.exclude(user__pk__in=[key]).values_list("id", flat=True)),
        )

    expected = _assert_read_parity(exclusions, stock, native)
    assert expected[:3] == ([2, 3, 4], [1], [2, 3, 4])
    assert expected[4:] == ([5], [5])

    def update(alias):
        rows = CpiComment.objects.using(alias)
        with transaction.atomic(using=alias):
            changed = rows.exclude(pk=(F("tenant_id"), F("user_id"))).update(score=0)
            orphan_score = rows.get(user_id=None).score
            transaction.set_rollback(True, using=alias)
        return changed, orphan_score

    assert update(stock) == (3, 50)
    with stochelo.patch_django(), stochelo.direct_driver():
        assert update(native) == (3, 50)


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_foreign_object_exclusion_null_guard(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def exclusions(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        return (
            list(rows.exclude(user=(1, 1)).values_list("id", flat=True)),
            list(rows.exclude(user=(2, 1)).values_list("id", flat=True)),
            list(rows.exclude(user__in=[(1, 1), (2, 1)]).values_list("id", flat=True)),
            list(rows.exclude(user__gt=(1, 1)).values_list("id", flat=True)),
            list(rows.exclude(user_id_first=(1, 1)).values_list("id", flat=True)),
        )

    expected = ([3, 4], [1, 2, 3, 5], [3], [1, 2], [3, 4, 5])
    assert _assert_read_parity(exclusions, stock, native) == expected

    def update(alias):
        rows = CpiComment.objects.using(alias)
        with transaction.atomic(using=alias):
            count = rows.exclude(user__in=[(1, 1), (2, 1)]).update(score=-1)
            changed = list(rows.filter(score=-1).values_list("id", flat=True))
            transaction.set_rollback(True, using=alias)
        return count, changed

    assert update(stock) == (1, [3])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert update(native) == (1, [3])


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_foreign_object_key_columns(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        names = CpiTenant.objects.using(alias).filter(pk=OuterRef("user__tenant_id")).values("name")
        return (
            list(rows.values_list("user__tenant_id", flat=True)),
            list(rows.annotate(source=F("user__tenant_id")).values_list("source", flat=True)),
            list(rows.order_by("user__tenant_id", "id").values_list("id", flat=True)),
            list(rows.values_list("user__tenant_id", "user__email")),
            list(rows.annotate(source=Subquery(names[:1])).values_list("source", flat=True)),
        )

    result = _assert_read_parity(scenario, stock, native)
    assert result[0] == result[1] == [1, 1, 1, 2, 1]
    assert result[2] == [1, 2, 3, 5, 4]
    assert result[3][-1] == (1, None)
    assert result[4][-1] == "tenant-alpha"


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_foreign_object_key_filters(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        rows = CpiComment.objects.using(alias).order_by("id")
        local_key = rows.filter(user__tenant_id=1)
        return (
            list(local_key.values_list("id", flat=True)),
            list(rows.exclude(user__tenant_id__in=[2]).values_list("id", flat=True)),
            list(local_key.exclude(user__email="other").values_list("id", flat=True)),
            list(rows.exclude(user__email="other").filter(user__tenant_id=1).values_list("id", flat=True)),
            list(local_key.values_list("id", "user__email")),
        )

    result = _assert_read_parity(scenario, stock, native)
    assert result[0] == result[1] == [1, 2, 3, 5]
    assert result[2] == result[3] == [1, 2, 3]
    assert [pk for pk, _ in result[4]] == [1, 2, 3]

    def update(alias):
        rows = CpiComment.objects.using(alias)
        with transaction.atomic(using=alias):
            count = rows.filter(user__tenant_id=1).update(score=-1)
            changed = list(rows.filter(score=-1).values_list("id", flat=True))
            transaction.set_rollback(True, using=alias)
        return count, changed

    assert update(stock) == (4, [1, 2, 3, 5])
    with stochelo.patch_django(), stochelo.direct_driver():
        assert update(native) == (4, [1, 2, 3, 5])


@pytest.mark.parametrize("fixture", ["sqlite_read_env", "pg_read_env"])
def test_foreign_object_key_filters_select_related(request, fixture):
    stock, native, _ = request.getfixturevalue(fixture)

    def scenario(alias):
        comments = CpiComment.objects.using(alias).order_by("id")
        for rows in (
            comments.filter(user__tenant_id=1).select_related("user"),
            comments.select_related("user").filter(user__tenant_id=1),
        ):
            assert rows.count() == 4
            assert [row.id for row in rows] == [1, 2, 3]
            with transaction.atomic(using=alias):
                assert rows.update(score=-1) == 4
                assert comments.get(id=5, tenant_id=1).score == -1
                transaction.set_rollback(True, using=alias)

    scenario(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        scenario(native)
        assert stochelo.get_telemetry().fallback_executions == 0


def test_composite_pk_read_parity_sqlite(sqlite_read_env):
    stock_alias, uni_alias, seed = sqlite_read_env
    _run_composite_pk_read_suite(stock_alias, stock_alias, seed)
    _run_composite_pk_read_suite(stock_alias, uni_alias, seed)


def test_proxy_and_mti_read_parity_sqlite(sqlite_read_env):
    stock_alias, uni_alias, seed = sqlite_read_env
    _run_proxy_and_mti_read_suite(stock_alias, stock_alias, seed)
    _run_proxy_and_mti_read_suite(stock_alias, uni_alias, seed)


def test_composite_pk_write_parity_sqlite(sqlite_write_pair):
    stock_alias, native_alias, is_pg = sqlite_write_pair
    _run_composite_pk_write_suite(stock_alias, native_alias, is_pg=is_pg)


def test_proxy_write_parity_sqlite(sqlite_write_pair):
    stock_alias, native_alias, is_pg = sqlite_write_pair
    _run_proxy_write_suite(stock_alias, native_alias, is_pg=is_pg)


def test_mti_write_parity_sqlite(sqlite_write_pair):
    stock_alias, native_alias, is_pg = sqlite_write_pair
    _run_mti_write_suite(stock_alias, native_alias, is_pg=is_pg)


def test_composite_pk_read_parity_postgres(pg_read_env):
    stock_alias, uni_alias, seed = pg_read_env
    _run_composite_pk_read_suite(stock_alias, stock_alias, seed)
    _run_composite_pk_read_suite(stock_alias, uni_alias, seed)


def test_proxy_and_mti_read_parity_postgres(pg_read_env):
    stock_alias, uni_alias, seed = pg_read_env
    _run_proxy_and_mti_read_suite(stock_alias, stock_alias, seed)
    _run_proxy_and_mti_read_suite(stock_alias, uni_alias, seed)


def test_composite_pk_write_parity_postgres(pg_write_env):
    stock_alias, native_alias, is_pg = pg_write_env
    _run_composite_pk_write_suite(stock_alias, native_alias, is_pg=is_pg)


def test_proxy_write_parity_postgres(pg_write_env):
    stock_alias, native_alias, is_pg = pg_write_env
    _run_proxy_write_suite(stock_alias, native_alias, is_pg=is_pg)


def test_mti_write_parity_postgres(pg_write_env):
    stock_alias, native_alias, is_pg = pg_write_env
    _run_mti_write_suite(stock_alias, native_alias, is_pg=is_pg)
