import asyncio
from contextlib import nullcontext
import datetime
import enum
import gc
import os
import uuid
import weakref

from asgiref.sync import async_to_sync
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.apps.registry import Apps
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-cfu-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import IntegrityError, connections, models, transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError, RestrictedError
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
import pytest

import stochelo
import stochelo.cascade as stochelo_cascade
import stochelo.schema as stochelo_schema
import stochelo.upserts as stochelo_upserts


class CfuIntEnum(enum.IntEnum):
    FORTY_TWO = 42
    SEVEN = 7


class CfuLeafTextUuid(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_leaf_text_uuid"


class CfuLeafCharUuid(models.Model):
    id = models.CharField(max_length=64, primary_key=True, default=uuid.uuid4)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_leaf_char_uuid"


class CfuCascadeRoot(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_cascade_root"


class CfuCascadeBranchA(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey(CfuCascadeRoot, on_delete=models.CASCADE, related_name="branches_a")
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_cascade_branch_a"


class CfuCascadeBranchB(models.Model):
    id = models.CharField(max_length=64, primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey(CfuCascadeRoot, on_delete=models.CASCADE, related_name="branches_b")
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_cascade_branch_b"


class CfuCascadeTail(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    branch_a = models.ForeignKey(
        CfuCascadeBranchA, null=True, on_delete=models.SET_NULL, related_name="tails"
    )
    branch_b = models.ForeignKey(
        CfuCascadeBranchB, null=True, on_delete=models.SET_NULL, related_name="tails"
    )
    root_ref = models.ForeignKey(
        CfuCascadeRoot, null=True, on_delete=models.SET_NULL, related_name="direct_tails"
    )
    note = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_cascade_tail"


class CfuSelfNode(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    parent = models.ForeignKey(
        "self", null=True, on_delete=models.CASCADE, related_name="children"
    )
    name = models.CharField(max_length=64)
    is_root = models.BooleanField(default=False)
    reference = models.ForeignKey(
        "self", null=True, on_delete=models.SET_NULL, related_name="referrers"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_self_node"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_root=True) | models.Q(parent__isnull=False),
                name="cfu_child_requires_parent",
            )
        ]


class CfuProtectRoot(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_protect_root"


class CfuProtectChild(models.Model):
    root = models.ForeignKey(CfuProtectRoot, on_delete=models.PROTECT)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_protect_child"


class CfuRestrictRoot(models.Model):
    id = models.TextField(primary_key=True, default=uuid.uuid4)
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_restrict_root"


class CfuRestrictChild(models.Model):
    root = models.ForeignKey(CfuRestrictRoot, on_delete=models.RESTRICT)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_restrict_child"


class CfuIntPkLeaf(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_int_pk_leaf"


class CfuIntProxy(CfuIntPkLeaf):
    class Meta:
        app_label = "contenttypes"
        proxy = True


class CfuIntPkRoot(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_int_pk_root"


class CfuIntPkChild(models.Model):
    root = models.ForeignKey(CfuIntPkRoot, on_delete=models.CASCADE)
    label = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_int_pk_child"


class CfuToFieldParent(models.Model):
    code = models.TextField(unique=True, default=uuid.uuid4)
    label = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_tofield_parent"


class CfuToFieldChild(models.Model):
    parent = models.ForeignKey(
        CfuToFieldParent, to_field="code", on_delete=models.CASCADE, related_name="children"
    )
    label = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_tofield_child"


class CfuOrg(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_org"
        ordering = ["id"]


class CfuActiveManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class CfuSoftRecord(models.Model):
    org = models.ForeignKey(CfuOrg, on_delete=models.CASCADE, related_name="records")
    code = models.CharField(max_length=64)
    tag = models.CharField(max_length=64, default="")
    score = models.IntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = CfuActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_soft_record"
        ordering = ["id"]


class CfuUniqueSoftRecord(models.Model):
    org = models.ForeignKey(CfuOrg, on_delete=models.CASCADE, related_name="unique_records")
    code = models.CharField(max_length=64, unique=True)
    score = models.IntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = CfuActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_unique_soft_record"
        ordering = ["id"]


class CfuAutoNowRecord(models.Model):
    code = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = CfuActiveManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_autonow_record"
        ordering = ["id"]


class CfuCustomWriteQS(models.QuerySet):
    def create(self, **kwargs):
        kwargs.setdefault("tag", "custom_qs_create")
        return super().create(**kwargs)

    def update(self, **kwargs):
        self._custom_update_called = True
        return super().update(**kwargs)


class CfuCustomWriteManager(models.Manager.from_queryset(CfuCustomWriteQS)):
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class CfuCustomQsItem(models.Model):
    code = models.CharField(max_length=64)
    tag = models.CharField(max_length=64, default="")
    score = models.IntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, default=None)

    objects = CfuCustomWriteManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_cfu_custom_qs_item"
        ordering = ["id"]


CFU_MODELS = (
    CfuLeafTextUuid,
    CfuLeafCharUuid,
    CfuCascadeRoot,
    CfuCascadeBranchA,
    CfuCascadeBranchB,
    CfuCascadeTail,
    CfuSelfNode,
    CfuProtectRoot,
    CfuProtectChild,
    CfuRestrictRoot,
    CfuRestrictChild,
    CfuIntPkLeaf,
    CfuIntPkRoot,
    CfuIntPkChild,
    CfuToFieldParent,
    CfuToFieldChild,
    CfuOrg,
    CfuSoftRecord,
    CfuUniqueSoftRecord,
    CfuAutoNowRecord,
    CfuCustomQsItem,
)

CFU_DROP_TABLES = (
    "stochelo_cfu_cascade_tail",
    "stochelo_cfu_cascade_branch_a",
    "stochelo_cfu_cascade_branch_b",
    "stochelo_cfu_cascade_root",
    "stochelo_cfu_leaf_text_uuid",
    "stochelo_cfu_leaf_char_uuid",
    "stochelo_cfu_self_node",
    "stochelo_cfu_protect_child",
    "stochelo_cfu_protect_root",
    "stochelo_cfu_restrict_child",
    "stochelo_cfu_restrict_root",
    "stochelo_cfu_int_pk_leaf",
    "stochelo_cfu_int_pk_child",
    "stochelo_cfu_int_pk_root",
    "stochelo_cfu_tofield_child",
    "stochelo_cfu_tofield_parent",
    "stochelo_cfu_soft_record",
    "stochelo_cfu_unique_soft_record",
    "stochelo_cfu_autonow_record",
    "stochelo_cfu_custom_qs_item",
    "stochelo_cfu_org",
)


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
        for mdl in CFU_MODELS:
            ed.create_model(mdl)


def _clear_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in CFU_DROP_TABLES:
            cur.execute(f'DELETE FROM "{tbl}"')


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
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    yield alias


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "cfu_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    try:
        yield alias
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "cfu_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in CFU_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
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
                for tbl in CFU_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    alias = "cfu_pg_unified"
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


@pytest.mark.parametrize("key", [[1], {}, models.Value("chosen")])
@pytest.mark.parametrize("mode", ["sqlite", "postgres", "async"])
def test_instance_delete_never_stringifies_an_expression_or_unhashable_key(request, key, mode):
    alias = request.getfixturevalue("sqlite_db" if mode == "sqlite" else "pg_unified_db")
    _clear_tables(alias)
    rows = CfuLeafTextUuid.objects.using(alias)
    rows.create(pk=str(key), label="literal")
    rows.create(pk="chosen", label="selected")
    obj = CfuLeafTextUuid(pk=key)
    with stochelo.patch_django(), stochelo.direct_driver():
        delete = async_to_sync(obj.adelete) if mode == "async" else obj.delete
        if isinstance(key, models.Value):
            assert delete(using=alias) == (1, {obj._meta.label: 1})
            assert obj.pk is None
            assert not rows.filter(pk="chosen").exists()
        else:
            with pytest.raises(TypeError):
                delete(using=alias)
            assert obj.pk == key
            assert rows.filter(pk="chosen").exists()
    assert rows.get(pk=str(key)).label == "literal"


@pytest.mark.parametrize("mode", ["sqlite", "postgres", "async"])
def test_instance_delete_invalid_key_rolls_back_prior_writes(request, mode):
    alias = request.getfixturevalue("sqlite_db" if mode == "sqlite" else "pg_unified_db")
    _clear_tables(alias)
    rows = CfuIntPkLeaf.objects.using(alias)
    obj = CfuIntPkLeaf(pk="invalid")
    with stochelo.patch_django(), stochelo.direct_driver(), transaction.atomic(using=alias):
        delete = async_to_sync(obj.adelete) if mode == "async" else obj.delete
        rows.create(pk=1)
        with pytest.raises(ValueError):
            delete(using=alias)
        assert transaction.get_rollback(using=alias)
    assert not rows.exists()
    assert obj.pk == "invalid"


def test_aatomic_delete_invalid_key_rolls_back_prior_writes(pg_unified_db):
    alias = pg_unified_db
    _clear_tables(alias)

    async def write():
        rows = CfuIntPkLeaf.objects.using(alias)
        async with stochelo.aatomic(using=alias):
            await rows.acreate(pk=1)
            with pytest.raises(ValueError):
                await CfuIntPkLeaf(pk="invalid").adelete(using=alias)
            with pytest.raises(TransactionManagementError):
                await rows.acount()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(write())
    assert not CfuIntPkLeaf.objects.using(alias).exists()


def test_instance_delete_missing_proxy_returns_zero_for_its_model(sqlite_db):
    _clear_tables(sqlite_db)
    with stochelo.patch_django():
        obj = CfuIntProxy(pk=99)
        assert obj.delete(using=sqlite_db) == (0, {obj._meta.label: 0})
        assert obj.pk is None


def _run_cascade_pk_coercion_suite(alias: str) -> None:
    def _exercise(use_native: bool) -> dict:
        _clear_tables(alias)
        signal_events: list[tuple[str, str, str, bool]] = []

        def _on_pre(sender, instance, **kwargs):
            signal_events.append(("pre", sender.__name__, str(instance.pk), instance.pk is not None))

        def _on_post(sender, instance, **kwargs):
            signal_events.append(
                ("post", sender.__name__, str(instance.pk), instance.pk is not None)
            )

        ctx = stochelo.patch_django() if use_native else nullcontext()
        with ctx:
            if use_native:
                stochelo.reset_telemetry()

            # 1) TextField & CharField leaf fast-delete (`ok_del`) with uuid.UUID in memory
            leaf_txt = CfuLeafTextUuid.objects.using(alias).create(label="txt")
            assert isinstance(leaf_txt.pk, uuid.UUID)
            res_leaf_txt = leaf_txt.delete(using=alias)
            assert leaf_txt.pk is None
            assert CfuLeafTextUuid.objects.using(alias).count() == 0

            leaf_chr = CfuLeafCharUuid.objects.using(alias).create(label="chr")
            assert isinstance(leaf_chr.pk, uuid.UUID)
            res_leaf_chr = leaf_chr.delete(using=alias)
            assert leaf_chr.pk is None
            assert CfuLeafCharUuid.objects.using(alias).count() == 0

            # 2) Multi-hop CASCADE -> CASCADE -> SET_NULL diamond + auditlog-style signals
            pre_delete.connect(_on_pre, sender=CfuCascadeRoot)
            post_delete.connect(_on_post, sender=CfuCascadeRoot)
            pre_delete.connect(_on_pre, sender=CfuCascadeBranchA)
            post_delete.connect(_on_post, sender=CfuCascadeBranchA)
            try:
                root = CfuCascadeRoot.objects.using(alias).create(name="r1")
                assert isinstance(root.pk, uuid.UUID)
                root_id_str = str(root.pk)
                ba = CfuCascadeBranchA.objects.using(alias).create(root=root, name="ba1")
                bb = CfuCascadeBranchB.objects.using(alias).create(root=root, name="bb1")
                ba_id_str = str(ba.pk)
                tail_shared = CfuCascadeTail.objects.using(alias).create(
                    branch_a=ba, branch_b=bb, root_ref=root, note="diamond"
                )
                tail_keep = CfuCascadeTail.objects.using(alias).create(
                    branch_a=None, branch_b=None, root_ref=None, note="unrelated"
                )
                res_diamond = root.delete(using=alias)
                assert root.pk is None
            finally:
                pre_delete.disconnect(_on_pre, sender=CfuCascadeRoot)
                post_delete.disconnect(_on_post, sender=CfuCascadeRoot)
                pre_delete.disconnect(_on_pre, sender=CfuCascadeBranchA)
                post_delete.disconnect(_on_post, sender=CfuCascadeBranchA)

            tail_shared_db = CfuCascadeTail.objects.using(alias).get(pk=str(tail_shared.pk))
            tail_keep_db = CfuCascadeTail.objects.using(alias).get(pk=str(tail_keep.pk))
            assert tail_shared_db.branch_a_id is None
            assert tail_shared_db.branch_b_id is None
            assert tail_shared_db.root_ref_id is None
            assert tail_keep_db.note == "unrelated"

            # 3) Self-referential TextField(default=uuid.uuid4) tree:
            # Stochelo normalizes the in-memory UUID root PK alongside DB-fetched str child PKs
            # cleanly inside `collected_pks` and `sorted(..., reverse=True)`.
            # (Stock Django's Collector.delete sorts raw `instance.pk` values and raises
            # TypeError comparing str vs UUID unless refreshed first.)
            n_root = CfuSelfNode.objects.using(alias).create(name="n0", is_root=True)
            assert isinstance(n_root.pk, uuid.UUID)
            n_c1 = CfuSelfNode.objects.using(alias).create(parent=n_root, name="n1")
            CfuSelfNode.objects.using(alias).create(parent=n_c1, name="n2")
            if not use_native:
                n_root.refresh_from_db(using=alias)
            res_tree = n_root.delete(using=alias)
            assert n_root.pk is None
            assert CfuSelfNode.objects.using(alias).count() == 0

            # 4) PROTECT and RESTRICT with in-memory UUID on TextField PK
            p_root = CfuProtectRoot.objects.using(alias).create(name="p1")
            CfuProtectChild.objects.using(alias).create(root=p_root)
            with pytest.raises(ProtectedError):
                p_root.delete(using=alias)
            assert CfuProtectRoot.objects.using(alias).count() == 1

            r_root = CfuRestrictRoot.objects.using(alias).create(name="res1")
            CfuRestrictChild.objects.using(alias).create(root=r_root)
            with pytest.raises(RestrictedError):
                r_root.delete(using=alias)
            assert CfuRestrictRoot.objects.using(alias).count() == 1

            # 5) IntegerField PK with str and IntEnum in-memory values (leaf & cascade)
            CfuIntPkLeaf.objects.using(alias).create(id=42, name="leaf42")
            res_int_leaf_str = CfuIntPkLeaf(id="42").delete(using=alias)
            assert CfuIntPkLeaf.objects.using(alias).count() == 0

            CfuIntPkLeaf.objects.using(alias).create(id=7, name="leaf7")
            res_int_leaf_enum = CfuIntPkLeaf(id=CfuIntEnum.SEVEN).delete(using=alias)
            assert CfuIntPkLeaf.objects.using(alias).count() == 0

            CfuIntPkRoot.objects.using(alias).create(id=42, name="root42")
            CfuIntPkChild.objects.using(alias).create(root_id=42, label="child42")
            res_int_casc_str = CfuIntPkRoot(id="42").delete(using=alias)
            assert CfuIntPkRoot.objects.using(alias).count() == 0
            assert CfuIntPkChild.objects.using(alias).count() == 0

            CfuIntPkRoot.objects.using(alias).create(id=7, name="root7")
            CfuIntPkChild.objects.using(alias).create(root_id=7, label="child7")
            res_int_casc_enum = CfuIntPkRoot(id=CfuIntEnum.SEVEN).delete(using=alias)
            assert CfuIntPkRoot.objects.using(alias).count() == 0
            assert CfuIntPkChild.objects.using(alias).count() == 0

            with pytest.raises(ValueError):
                CfuIntPkLeaf(id="not-an-int").delete(using=alias)
            with pytest.raises(ValueError):
                CfuIntPkRoot(id="not-an-int").delete(using=alias)

            # 6) Non-PK `to_field` TextField holding uuid.UUID in memory
            tf_parent = CfuToFieldParent.objects.using(alias).create(label="tf1")
            assert isinstance(tf_parent.code, uuid.UUID)
            CfuToFieldChild.objects.using(alias).create(parent=tf_parent, label="tfc1")
            res_to_field = tf_parent.delete(using=alias)
            assert CfuToFieldParent.objects.using(alias).count() == 0
            assert CfuToFieldChild.objects.using(alias).count() == 0

            # 7) QuerySet.delete() (try_native_cascade_delete) on TextField(default=uuid.uuid4)
            qroot = CfuCascadeRoot.objects.using(alias).create(name="qr1")
            qba = CfuCascadeBranchA.objects.using(alias).create(root=qroot, name="qba1")
            qtail = CfuCascadeTail.objects.using(alias).create(
                branch_a=qba, branch_b=None, root_ref=qroot, note="qtail"
            )
            res_qs_del = CfuCascadeRoot.objects.using(alias).filter(pk=qroot.pk).delete()
            assert CfuCascadeRoot.objects.using(alias).count() == 0
            assert CfuCascadeBranchA.objects.using(alias).count() == 0
            qtail_db = CfuCascadeTail.objects.using(alias).get(pk=str(qtail.pk))
            assert qtail_db.branch_a_id is None and qtail_db.root_ref_id is None

            if use_native:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"

        normalized_signals = [
            (
                ev,
                mdl,
                "<root>" if pk_s == root_id_str else ("<ba>" if pk_s == ba_id_str else pk_s),
                had_pk,
            )
            for ev, mdl, pk_s, had_pk in signal_events
        ]
        return {
            "leaf_txt": res_leaf_txt,
            "leaf_chr": res_leaf_chr,
            "diamond": res_diamond,
            "signals": normalized_signals,
            "tree": res_tree,
            "int_leaf_str": res_int_leaf_str,
            "int_leaf_enum": res_int_leaf_enum,
            "int_casc_str": res_int_casc_str,
            "int_casc_enum": res_int_casc_enum,
            "to_field": res_to_field,
            "qs_del": res_qs_del,
        }

    stock_res = _exercise(False)
    native_res = _exercise(True)
    assert native_res == stock_res


def _run_filtered_upserts_and_bulk_update_suite(alias: str) -> None:
    is_pg = connections[alias].vendor == "postgresql"
    deleted_ts = timezone.make_aware(datetime.datetime(2025, 1, 1, 12, 0, 0), datetime.timezone.utc)

    def _exercise(use_native: bool) -> dict:
        _clear_tables(alias)
        ctx = stochelo.patch_django() if use_native else nullcontext()
        with ctx:
            if use_native:
                stochelo.reset_telemetry()

            org1 = CfuOrg.objects.using(alias).create(name="org1")
            org2 = CfuOrg.objects.using(alias).create(name="org2")

            # --- 1) Custom soft-delete manager: get_or_create ---
            r_new, c_new = CfuSoftRecord.objects.using(alias).get_or_create(
                org=org1, code="k1", defaults={"score": 10, "tag": "t1"}
            )
            r_hit, c_hit = CfuSoftRecord.objects.using(alias).get_or_create(
                org=org1, code="k1", defaults={"score": 99}
            )
            assert (c_new, c_hit) == (True, False)
            assert r_hit.pk == r_new.pk and r_hit.score == 10

            # Soft-deleted row hidden by manager -> get_or_create creates a new active row
            soft_del = CfuSoftRecord.all_objects.using(alias).create(
                org=org1, code="k_soft", score=5, deleted_at=deleted_ts
            )
            r_revived, c_revived = CfuSoftRecord.objects.using(alias).get_or_create(
                org=org1, code="k_soft", defaults={"score": 50}
            )
            assert c_revived is True
            assert r_revived.pk != soft_del.pk and r_revived.score == 50
            # Second call sees ONLY the active row (not MultipleObjectsReturned)
            r_revived2, c_revived2 = CfuSoftRecord.objects.using(alias).get_or_create(
                org=org1, code="k_soft", defaults={"score": 77}
            )
            assert c_revived2 is False and r_revived2.pk == r_revived.pk

            # Two active rows -> MultipleObjectsReturned
            CfuSoftRecord.all_objects.using(alias).create(org=org1, code="k_dup", score=1)
            CfuSoftRecord.all_objects.using(alias).create(org=org1, code="k_dup", score=2)
            with pytest.raises(CfuSoftRecord.MultipleObjectsReturned):
                CfuSoftRecord.objects.using(alias).get_or_create(org=org1, code="k_dup")

            # Unique constraint collision with a soft-deleted row -> IntegrityError re-raised
            CfuUniqueSoftRecord.all_objects.using(alias).create(
                org=org1, code="u_hidden", score=3, deleted_at=deleted_ts
            )
            with pytest.raises(IntegrityError):
                CfuUniqueSoftRecord.objects.using(alias).get_or_create(
                    org=org1, code="u_hidden", defaults={"score": 9}
                )
            with pytest.raises(IntegrityError):
                CfuUniqueSoftRecord.objects.using(alias).update_or_create(
                    org=org1, code="u_hidden", defaults={"score": 9}
                )

            # --- 2) Custom soft-delete manager: update_or_create ---
            sd_uoc = CfuSoftRecord.all_objects.using(alias).create(
                org=org1, code="uoc_soft", score=1, tag="deleted", deleted_at=deleted_ts
            )
            u1, uc1 = CfuSoftRecord.objects.using(alias).update_or_create(
                org=org1,
                code="uoc_soft",
                defaults={"score": 20, "tag": "updated"},
                create_defaults={"score": 11, "tag": "created"},
            )
            assert uc1 is True and u1.score == 11 and u1.tag == "created"
            u2, uc2 = CfuSoftRecord.objects.using(alias).update_or_create(
                org=org1,
                code="uoc_soft",
                defaults={"score": 20, "tag": "updated"},
                create_defaults={"score": 11, "tag": "created"},
            )
            assert uc2 is False and u2.pk == u1.pk and u2.score == 20 and u2.tag == "updated"
            sd_uoc_check = CfuSoftRecord.all_objects.using(alias).get(pk=sd_uoc.pk)
            assert sd_uoc_check.score == 1 and sd_uoc_check.tag == "deleted"

            # --- 3) Chained .filter() / .exclude() / .none() / RelatedManager ---
            f_obj, f_created = CfuSoftRecord.objects.using(alias).filter(org=org1).get_or_create(
                code="k1", defaults={"org": org1, "score": 999}
            )
            assert f_created is False and f_obj.pk == r_new.pk

            # Chained filter does NOT auto-populate create() params (exact Django parity):
            # omitting NOT NULL `org` in defaults/kwargs raises IntegrityError.
            with pytest.raises(IntegrityError):
                CfuSoftRecord.objects.using(alias).filter(org=org1).get_or_create(
                    code="missing_org"
                )

            # Chained .exclude() + update_or_create
            ex_obj, ex_created = (
                CfuSoftRecord.objects.using(alias)
                .filter(org=org2)
                .exclude(tag="ignore")
                .update_or_create(
                    code="ex1",
                    defaults={"org": org2, "score": 33, "tag": "live"},
                    create_defaults={"org": org2, "score": 12, "tag": "init"},
                )
            )
            assert ex_created is True and ex_obj.score == 12
            ex_obj2, ex_created2 = (
                CfuSoftRecord.objects.using(alias)
                .filter(org=org2)
                .exclude(tag="ignore")
                .update_or_create(
                    code="ex1",
                    defaults={"score": 33, "tag": "live"},
                    create_defaults={"org": org2, "score": 12, "tag": "init"},
                )
            )
            assert ex_created2 is False and ex_obj2.pk == ex_obj.pk and ex_obj2.score == 33

            # RelatedManager get_or_create & update_or_create (caches known related org)
            rel_obj, rel_created = org1.records.db_manager(alias).get_or_create(
                code="rel_k1", defaults={"score": 41}
            )
            assert rel_created is True and rel_obj.org_id == org1.pk
            rel_obj2, rel_created2 = org1.records.db_manager(alias).get_or_create(
                code="rel_k1", defaults={"score": 99}
            )
            assert rel_created2 is False and rel_obj2.pk == rel_obj.pk
            with CaptureQueriesContext(connections[alias]) as rel_ctx:
                assert rel_obj2.org.pk == org1.pk
            assert len(rel_ctx) == 0

            rel_u, rel_uc = org1.records.db_manager(alias).update_or_create(
                code="rel_k1", defaults={"score": 42}
            )
            assert rel_uc is False and rel_u.pk == rel_obj.pk and rel_u.score == 42

            # .none() short-circuit skips SELECT and creates directly
            none_goc, none_goc_c = CfuSoftRecord.objects.using(alias).none().get_or_create(
                org=org2, code="none_goc", defaults={"score": 7}
            )
            assert none_goc_c is True and none_goc.score == 7
            none_uoc, none_uoc_c = CfuSoftRecord.objects.using(alias).none().update_or_create(
                org=org2, code="none_uoc", defaults={"score": 8}
            )
            assert none_uoc_c is True and none_uoc.score == 8

            # auto_now field on custom soft-delete manager
            an1, an_c1 = CfuAutoNowRecord.objects.using(alias).update_or_create(
                code="an1", defaults={"score": 1}
            )
            an2, an_c2 = CfuAutoNowRecord.objects.using(alias).update_or_create(
                code="an1", defaults={"score": 2}
            )
            assert (an_c1, an_c2) == (True, False)
            assert an2.pk == an1.pk and an2.score == 2 and an2.updated_at >= an1.updated_at

            # pre_save / post_save signals on filtered get_or_create & update_or_create
            sig_log: list[tuple[str, bool | None]] = []

            def _pre_s(sender, instance, **kw):
                sig_log.append(("pre", None))

            def _post_s(sender, instance, created, **kw):
                sig_log.append(("post", created))

            pre_save.connect(_pre_s, sender=CfuSoftRecord)
            post_save.connect(_post_s, sender=CfuSoftRecord)
            try:
                CfuSoftRecord.objects.using(alias).filter(org=org1).get_or_create(
                    org=org1, code="sig1", defaults={"score": 1}
                )
                CfuSoftRecord.objects.using(alias).filter(org=org1).update_or_create(
                    org=org1, code="sig1", defaults={"score": 2}
                )
            finally:
                pre_save.disconnect(_pre_s, sender=CfuSoftRecord)
                post_save.disconnect(_post_s, sender=CfuSoftRecord)

            # IntegrityError race retry on filtered get_or_create & update_or_create:
            # Inject the concurrent row in `_extract_model_params`, which executes AFTER the
            # initial SELECT misses and BEFORE the inner `transaction.atomic()` savepoint so
            # the savepoint rollback on IntegrityError preserves the concurrent row.
            race_fired = {"goc": False, "uoc": False}
            orig_extract = models.QuerySet._extract_model_params

            def _extract_with_race(qs_self, defs, **kw):
                code_val = kw.get("code")
                if code_val == "race_goc" and not race_fired["goc"]:
                    race_fired["goc"] = True
                    with connections[alias].cursor() as cur:
                        cur.execute(
                            'INSERT INTO "stochelo_cfu_unique_soft_record" '
                            '("org_id", "code", "score", "deleted_at") VALUES (%s, %s, %s, NULL)',
                            [org1.pk, "race_goc", 100],
                        )
                elif code_val == "race_uoc" and not race_fired["uoc"]:
                    race_fired["uoc"] = True
                    with connections[alias].cursor() as cur:
                        cur.execute(
                            'INSERT INTO "stochelo_cfu_unique_soft_record" '
                            '("org_id", "code", "score", "deleted_at") VALUES (%s, %s, %s, NULL)',
                            [org1.pk, "race_uoc", 200],
                        )
                return orig_extract(qs_self, defs, **kw)

            models.QuerySet._extract_model_params = _extract_with_race
            try:
                rg, rg_c = CfuUniqueSoftRecord.objects.using(alias).filter(org=org1).get_or_create(
                    org=org1, code="race_goc", defaults={"score": 1}
                )
                ru, ru_c = (
                    CfuUniqueSoftRecord.objects.using(alias)
                    .filter(org=org1)
                    .update_or_create(
                        org=org1,
                        code="race_uoc",
                        defaults={"score": 250},
                        create_defaults={"score": 1},
                    )
                )
            finally:
                models.QuerySet._extract_model_params = orig_extract
            assert rg_c is False and rg.score == 100
            assert ru_c is False and ru.score == 250

            # select_for_update + get_or_create inside atomic
            with transaction.atomic(using=alias):
                with CaptureQueriesContext(connections[alias]) as sfu_ctx:
                    sfu_obj, sfu_created = (
                        CfuSoftRecord.objects.using(alias)
                        .select_for_update()
                        .filter(org=org1)
                        .get_or_create(org=org1, code="k1")
                    )
                assert sfu_created is False and sfu_obj.pk == r_new.pk
                if is_pg:
                    assert any("FOR UPDATE" in q["sql"] for q in sfu_ctx.captured_queries)

            # --- 4) Filtered & custom-manager bulk_update ---
            b_act1 = CfuSoftRecord.all_objects.using(alias).create(
                org=org1, code="bu1", tag="keep", score=1
            )
            b_act2 = CfuSoftRecord.all_objects.using(alias).create(
                org=org2, code="bu2", tag="keep", score=2
            )
            b_del = CfuSoftRecord.all_objects.using(alias).create(
                org=org1, code="bu3", tag="keep", score=3, deleted_at=deleted_ts
            )
            b_skip = CfuSoftRecord.all_objects.using(alias).create(
                org=org1, code="bu4", tag="skip", score=4
            )

            # Soft-delete default manager skips soft-deleted rows
            b_act1.score = 101
            b_del.score = 303
            n_soft = CfuSoftRecord.objects.using(alias).bulk_update([b_act1, b_del], ["score"])
            assert n_soft == 1

            # Chained .filter(org=org1) + batch_size=1 updates only org1 active rows
            b_act1.score = 111
            b_act2.score = 222
            n_org1 = (
                CfuSoftRecord.objects.using(alias)
                .filter(org=org1)
                .bulk_update([b_act1, b_act2], ["score"], batch_size=1)
            )
            assert n_org1 == 1

            # Chained OR filter tests parenthesized AND (A OR B) precedence
            b_act1.score = 115
            b_act2.score = 225
            b_skip.score = 445
            n_or = (
                CfuSoftRecord.objects.using(alias)
                .filter(Q(code="bu1") | Q(code="bu2"))
                .bulk_update([b_act1, b_act2, b_skip], ["score"])
            )
            assert n_or == 2

            # Chained .exclude()
            b_act1.score = 119
            b_skip.score = 449
            n_excl = (
                CfuSoftRecord.objects.using(alias)
                .exclude(tag="skip")
                .bulk_update([b_act1, b_skip], ["score"])
            )
            assert n_excl == 1

            # Chained .filter(org=org1) + single-table non-exact lookup kwarg (code__iexact)
            iex_obj, iex_created = (
                CfuSoftRecord.objects.using(alias)
                .filter(org=org1)
                .get_or_create(code__iexact="K1", defaults={"org": org1, "code": "k1_new"})
            )
            assert iex_created is False and iex_obj.pk == r_new.pk

            # Filtered bulk_update with in-memory uuid.UUID on TextField PK
            bu_leaf1 = CfuLeafTextUuid.objects.using(alias).create(label="keep")
            bu_leaf2 = CfuLeafTextUuid.objects.using(alias).create(label="drop")
            assert isinstance(bu_leaf1.pk, uuid.UUID)
            bu_leaf1.label = "kept_updated"
            bu_leaf2.label = "should_stay_drop"
            n_uuid_bu = (
                CfuLeafTextUuid.objects.using(alias)
                .filter(label="keep")
                .bulk_update([bu_leaf1, bu_leaf2], ["label"])
            )
            assert n_uuid_bu == 1
            assert CfuLeafTextUuid.objects.using(alias).get(pk=str(bu_leaf1.pk)).label == "kept_updated"
            assert CfuLeafTextUuid.objects.using(alias).get(pk=str(bu_leaf2.pk)).label == "drop"

            # .none().bulk_update short-circuits to 0 and still validates unsaved FKs
            b_act1.score = 999
            n_none = CfuSoftRecord.objects.using(alias).none().bulk_update([b_act1], ["score"])
            assert n_none == 0

            unsaved_org = CfuOrg(name="unsaved")
            b_act1.org = unsaved_org
            with pytest.raises(ValueError):
                CfuSoftRecord.objects.using(alias).none().bulk_update([b_act1], ["org"])
            b_act1.org = org1

            if use_native:
                snap = stochelo.get_telemetry()
                assert snap.fallback_executions == 0, f"Unexpected fallbacks on {alias}: {snap}"

            bu_snapshot = list(
                CfuSoftRecord.all_objects.using(alias)
                .filter(code__in=["bu1", "bu2", "bu3", "bu4"])
                .order_by("code")
                .values_list("code", "score")
            )

        return {
            "sig_log": sig_log,
            "bu_snapshot": bu_snapshot,
            "counts": (n_soft, n_org1, n_or, n_excl, n_none),
        }

    stock_res = _exercise(False)
    native_res = _exercise(True)
    assert native_res == stock_res

    # Additional PG-only check outside transaction: select_for_update().get_or_create() raises
    # TransactionManagementError identically to Django.
    if is_pg:
        org_pg = CfuOrg.objects.using(alias).create(name="org_sfu")
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(TransactionManagementError):
                CfuSoftRecord.objects.using(alias).select_for_update().filter(
                    org=org_pg
                ).get_or_create(org=org_pg, code="sfu_outside_tx")
            assert stochelo.get_telemetry().fallback_executions == 0


def _run_fallback_safety_guards_suite(alias: str) -> None:
    _clear_tables(alias)
    with stochelo.patch_django():
        org1 = CfuOrg.objects.using(alias).create(name="g_org")
        rec = CfuSoftRecord.all_objects.using(alias).create(
            org=org1, code="g1", tag="t", score=5
        )

        # values().get_or_create() returns dict via safe fallback
        val_res, val_c = (
            CfuSoftRecord.objects.using(alias)
            .values("code")
            .get_or_create(org=org1, code="g1")
        )
        assert val_c is False and val_res == {"code": "g1"}

        # defer().get_or_create() preserves deferred loading via safe fallback
        def_res, def_c = (
            CfuSoftRecord.objects.using(alias)
            .defer("tag")
            .get_or_create(org=org1, code="g1")
        )
        assert def_c is False and "tag" in def_res.get_deferred_fields()

        # select_related().get_or_create() preloads org via safe fallback
        sr_res, sr_c = (
            CfuSoftRecord.objects.using(alias)
            .select_related("org")
            .get_or_create(org=org1, code="g1")
        )
        assert sr_c is False and CfuSoftRecord._meta.get_field("org").is_cached(sr_res)

        # Joined filter on get_or_create & bulk_update works cleanly via safe fallback
        j_res, j_c = (
            CfuSoftRecord.objects.using(alias)
            .filter(org__name="g_org")
            .get_or_create(org=org1, code="g1")
        )
        assert j_c is False and j_res.pk == rec.pk
        rec.score = 88
        assert (
            CfuSoftRecord.objects.using(alias)
            .filter(org__name="g_org")
            .bulk_update([rec], ["score"])
            == 1
        )

        # Sliced bulk_update raises exact Django TypeError via safe fallback
        with pytest.raises(TypeError, match="Cannot filter a query once a slice has been taken"):
            CfuSoftRecord.objects.using(alias).all()[:1].bulk_update([rec], ["score"])

        # Custom QuerySet overriding create() / update() preserves custom behavior via fallback
        c_item, c_created = CfuCustomQsItem.objects.using(alias).get_or_create(code="cq1")
        assert c_created is True and c_item.tag == "custom_qs_create"
        c_item.score = 19
        assert CfuCustomQsItem.objects.using(alias).bulk_update([c_item], ["score"]) == 1
        assert CfuCustomQsItem.objects.using(alias).get(pk=c_item.pk).score == 19


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("operation", ["lookup", "pk", "bulk"])
def test_invalid_postgres_text_preserves_prior_writes(pg_unified_db, mode, operation):
    from django.db import DataError

    alias = pg_unified_db
    _clear_tables(alias)
    rows = CfuLeafTextUuid.objects.using(alias)
    invalid = "a\x00b"
    batch = [CfuLeafTextUuid(label="first"), CfuLeafTextUuid(label=invalid)]

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.acreate(pk="saved", label="pending")
            with pytest.raises(DataError) as error:
                if operation == "lookup":
                    await rows.filter(label=invalid).aexists()
                elif operation == "pk":
                    await rows.aget(pk=invalid)
                else:
                    await rows.abulk_create(batch)
            assert error.value.__cause__.sqlstate is None
            assert (await rows.aget()).label == "pending"

    with stochelo.patch_django(), stochelo.direct_driver():
        if mode == "async":
            async_to_sync(write)()
        else:
            with transaction.atomic(using=alias):
                rows.create(pk="saved", label="pending")
                with pytest.raises(DataError) as error:
                    if operation == "lookup":
                        rows.filter(label=invalid).exists()
                    elif operation == "pk":
                        rows.get(pk=invalid)
                    else:
                        rows.bulk_create(batch)
                assert error.value.__cause__.sqlstate is None
                assert rows.get().label == "pending"

    assert list(rows.values_list("pk", flat=True)) == ["saved"]


@pytest.mark.parametrize("database", ["sqlite_db", "pg_db"])
def test_cascade_delete_only_nulls_explicit_set_null_links(request, database):
    alias = request.getfixturevalue(database)
    nodes = CfuSelfNode.objects.using(alias)
    with transaction.atomic(using=alias):
        root = nodes.create(name="root", is_root=True)
        child = nodes.create(name="child", parent=root)
        first = nodes.create(name="first", is_root=True, reference=root)
        second = nodes.create(name="second", is_root=True, reference=child)
        with stochelo.patch_django(), CaptureQueriesContext(connections[alias]) as queries:
            result = nodes.filter(pk=root.pk).delete()
        assert result == (2, {CfuSelfNode._meta.label: 2})
        assert sum(q["sql"].startswith("UPDATE") for q in queries) == 1
        first.refresh_from_db(using=alias)
        second.refresh_from_db(using=alias)
        assert first.reference_id is None and second.reference_id is None
        transaction.set_rollback(True, using=alias)


def test_cfu_cascade_pk_coercion_sqlite(sqlite_db):
    _run_cascade_pk_coercion_suite(sqlite_db)


def test_cfu_cascade_pk_coercion_sqlite_unified(sqlite_unified_db):
    _run_cascade_pk_coercion_suite(sqlite_unified_db)


def test_cfu_cascade_pk_coercion_postgres(pg_db):
    _run_cascade_pk_coercion_suite(pg_db)


def test_cfu_cascade_pk_coercion_postgres_unified(pg_unified_db):
    _run_cascade_pk_coercion_suite(pg_unified_db)


@pytest.mark.parametrize("operation", ["get", "update", "bulk", "async_bulk"])
@pytest.mark.parametrize("value", [1, -1])
def test_filtered_writes_keep_postgresql_literal_types(pg_unified_db, operation, value):
    from django.db.models.expressions import RawSQL

    alias = pg_unified_db
    _clear_tables(alias)
    rows = CfuOrg.objects.using(alias)
    expected = rows.create(name="integer")
    other = rows.create(name="smallint")

    async def update_batch(filtered):
        async with stochelo.aatomic(using=alias):
            return await filtered.abulk_update([expected, other], ["name"], batch_size=1)

    with stochelo.patch_django(), stochelo.direct_driver():
        field = models.CharField()
        filtered = rows.filter(name=RawSQL("pg_typeof(%s)::text", [value], output_field=field))
        if operation == "get":
            obj, created = filtered.get_or_create(defaults={"name": "new"})
            assert not created and obj.pk == expected.pk
        elif operation == "update":
            obj, created = filtered.update_or_create(defaults={"name": "changed"})
            assert not created and obj.pk == expected.pk
        else:
            expected.name = other.name = "changed"
            if operation == "bulk":
                assert filtered.bulk_update([expected, other], ["name"], batch_size=1) == 1
            else:
                assert asyncio.run(update_batch(filtered)) == 1

    assert list(rows.values_list("name", flat=True)) == [
        "integer" if operation == "get" else "changed",
        "smallint",
    ]


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("use_alias", [False, True])
def test_async_raw_sql_comparison_types(pg_unified_db, monkeypatch, server_binding, use_alias):
    from django.db import DatabaseError
    from django.db.models.expressions import RawSQL

    alias = pg_unified_db
    _clear_tables(alias)
    monkeypatch.setitem(connections[alias].settings_dict["OPTIONS"], "server_side_binding", server_binding)
    rows = CfuOrg.objects.using(alias)
    original = rows.create(name="original")
    pending = "O'Brien 15%"

    def filtered(sql, value):
        expr = RawSQL(sql, [value], output_field=models.IntegerField())
        if use_alias:
            return rows.alias(label=models.F("name")).filter(label=expr)
        return rows.filter(name=expr)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.filter(pk=original.pk).aupdate(name=pending)
            matches = filtered("%s::text", pending)
            assert await matches.aexists()
            assert await matches.acount() == 1
            for sql in ("%s::int", "CAST(%s AS integer)"):
                with pytest.raises(DatabaseError) as exc:
                    async with stochelo.aatomic(using=alias):
                        await filtered(sql, "invalid").aupdate(name="bad")
                assert exc.value.__cause__.sqlstate == ("42883" if server_binding else "22P02")
            assert await matches.aupdate(name="changed") == 1
            assert (await rows.aget()).name == "changed"
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), pytest.raises(RuntimeError, match="roll back"):
        asyncio.run(write())
    assert rows.get().name == "original"


def test_cfu_filtered_upserts_and_bulk_update_sqlite(sqlite_db):
    _run_filtered_upserts_and_bulk_update_suite(sqlite_db)


def test_cfu_filtered_upserts_and_bulk_update_sqlite_unified(sqlite_unified_db):
    _run_filtered_upserts_and_bulk_update_suite(sqlite_unified_db)


def test_cfu_filtered_upserts_and_bulk_update_postgres(pg_db):
    _run_filtered_upserts_and_bulk_update_suite(pg_db)


def test_cfu_filtered_upserts_and_bulk_update_postgres_unified(pg_unified_db):
    _run_filtered_upserts_and_bulk_update_suite(pg_unified_db)


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
def test_async_raw_sql_array_parameters(pg_unified_db, monkeypatch, server_binding, wrapped):
    from django.db.models.expressions import RawSQL

    alias = pg_unified_db
    _clear_tables(alias)
    conn = connections[alias]
    monkeypatch.setitem(conn.settings_dict["OPTIONS"], "server_side_binding", server_binding)
    rows = CfuOrg.objects.using(alias)
    first = rows.create(name="first")
    second = rows.create(name="second")
    names = ["pending", "O'Brien", None, "100%"]
    observed = []

    def observe(execute, sql, params, many, context):
        if "ANY(" in sql:
            observed.append(params[0])
        return execute(sql, params, many, context)

    async def write():
        async with stochelo.aatomic(using=alias):
            await rows.filter(pk=first.pk).aupdate(name="pending")
            matches = rows.filter(RawSQL("name = ANY(%s)", [names], output_field=models.BooleanField()))
            assert await matches.acount() == 1
            assert await matches.aexists()
            assert (await matches.aget()).pk == first.pk
            label = RawSQL("pg_typeof(%s)::text", [[[True, None], [False, True]]])
            assert (await matches.annotate(label=label).aget()).label == "boolean[]"
            first.name = RawSQL("array_to_string(%s::text[], ',')", [names], output_field=models.CharField())
            second.name = "changed"
            assert await rows.abulk_update([first, second], ["name"], batch_size=1) == 2
            assert (await rows.aget(pk=first.pk)).name == "pending,O'Brien,100%"
            raise RuntimeError("roll back")

    wrapper = conn.execute_wrapper(observe) if wrapped else nullcontext()
    with stochelo.patch_django(), stochelo.direct_driver(), wrapper:
        with pytest.raises(RuntimeError, match="roll back"):
            async_to_sync(write)()
    if wrapped:
        assert observed[:3] == [names] * 3
    assert list(rows.values_list("name", flat=True)) == ["first", "second"]


def test_cfu_fallback_safety_guards_sqlite(sqlite_db):
    _run_fallback_safety_guards_suite(sqlite_db)


def test_cfu_fallback_safety_guards_postgres(pg_db):
    _run_fallback_safety_guards_suite(pg_db)


def test_cfu_per_model_caches_gc_collectible_and_mro_isolated(sqlite_db):
    assert not hasattr(stochelo_cascade, "_CASCADE_GRAPH_CACHE")
    assert not hasattr(stochelo_upserts, "_WRITE_META_CACHE")
    assert not hasattr(stochelo_upserts, "_UPDATE_FIELDS_PLAN_CACHE")

    def _create_and_exercise_dynamic_models():
        local_apps = Apps()

        class TempMeta:
            app_label = "cfu_ephemeral"
            db_table = "stochelo_cfu_ephemeral_gc"
            apps = local_apps

        TempBase = type(
            "CfuTempBase",
            (models.Model,),
            {
                "__module__": __name__,
                "name": models.CharField(max_length=64),
                "score": models.IntegerField(default=0),
                "Meta": TempMeta,
            },
        )

        class TempProxyMeta:
            app_label = "cfu_ephemeral"
            apps = local_apps
            proxy = True

        TempSub = type(
            "CfuTempSub",
            (TempBase,),
            {
                "__module__": __name__,
                "Meta": TempProxyMeta,
            },
        )

        schema_base = stochelo_schema.get_native_schema(TempBase)
        assert schema_base is not None
        graph_base, reason_base = stochelo_cascade.build_cascade_graph(schema_base)
        assert graph_base is not None and reason_base is None
        assert stochelo_cascade._CASCADE_GRAPH_CACHE_ATTR in TempBase.__dict__
        assert stochelo_cascade._CASCADE_GRAPH_CACHE_ATTR not in TempSub.__dict__

        # Exercise live native_model_save with update_fields to populate update_fields_plan_cache.
        conn = connections[sqlite_db]
        with conn.schema_editor() as ed:
            ed.create_model(TempBase)
        try:
            with stochelo.patch_django():
                inst = TempBase.objects.using(sqlite_db).create(name="v1", score=1)
                inst.name = "v2"
                inst.save(using=sqlite_db, update_fields=["name"])
                inst.delete(using=sqlite_db)
        finally:
            with conn.schema_editor() as ed:
                ed.delete_model(TempBase)

        write_meta_base = stochelo_upserts._get_write_meta(schema_base)
        assert stochelo_upserts._WRITE_META_CACHE_ATTR in TempBase.__dict__
        assert stochelo_upserts._WRITE_META_CACHE_ATTR not in TempSub.__dict__
        assert (
            getattr(schema_base, "_fast_save_meta", None) is not None
            or frozenset({"name"}) in write_meta_base.update_fields_plan_cache
        )

        # MRO isolation: fetching write_meta for TempSub builds its own entry, not TempBase's.
        schema_sub = stochelo_schema.get_native_schema(TempSub)
        assert schema_sub is not None
        write_meta_sub = stochelo_upserts._get_write_meta(schema_sub)
        assert write_meta_sub is not write_meta_base
        assert write_meta_sub.schema.model is TempSub

        # Neither cascade.py nor upserts.py module globals retain references to TempBase / TempSub.
        for mod in (stochelo_cascade, stochelo_upserts):
            for val in vars(mod).values():
                assert val is not TempBase and val is not TempSub
                if isinstance(val, dict):
                    assert TempBase not in val and TempSub not in val

        # Remove any legacy schema.py module-level cache entries if still present in this branch.
        for mdl in (TempBase, TempSub):
            schema_by_id = getattr(stochelo_schema, "_SCHEMA_BY_ID", None)
            if isinstance(schema_by_id, dict):
                schema_by_id.pop(id(mdl), None)
            for attr_name in ("_SCHEMA_CACHE", "_REL_CACHE"):
                cache_obj = getattr(stochelo_schema, attr_name, None)
                if cache_obj is not None:
                    try:
                        cache_obj.pop(mdl, None)
                    except Exception:
                        pass
        local_apps.clear_cache()

        base_ref = weakref.ref(TempBase)
        sub_ref = weakref.ref(TempSub)
        return base_ref, sub_ref

    base_ref, sub_ref = _create_and_exercise_dynamic_models()
    gc.collect()
    gc.collect()
    assert base_ref() is None, f"TempBase leaked; referrers: {gc.get_referrers(base_ref())}"
    assert sub_ref() is None, f"TempSub leaked; referrers: {gc.get_referrers(sub_ref())}"
