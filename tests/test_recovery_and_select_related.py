import asyncio
import datetime
import os
from typing import Any
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-recovery-and-sr-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import NotSupportedError, connection, connections, models, transaction
from django.db.models import Count, FilteredRelation, Prefetch, Q, sql
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.query_recovery import (
    can_recover_clean_queryset,
    is_clean_unmodified_django_query,
)
from stochelo.telemetry import get_telemetry, reset_telemetry
from stochelo.wire import (
    direct_driver,
    get_wire_telemetry,
    reset_wire_telemetry,
)


class CustomNoteQuerySet(QuerySet):
    def __init__(self, model=None, query=None, using=None, hints=None):
        super().__init__(model=model, query=query, using=using, hints=hints)
        self.custom_marker = "recovery_marker"

    def _clone(self):
        c = super()._clone()
        c.custom_marker = self.custom_marker
        return c


class ActiveAuthorManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


class W9Org(models.Model):
    name = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_org"
        ordering = ["id"]


class W9Division(models.Model):
    name = models.CharField(max_length=80)
    org = models.ForeignKey(W9Org, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_division"
        ordering = ["id"]


class W9Department(models.Model):
    name = models.CharField(max_length=80)
    division = models.ForeignKey(W9Division, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_department"
        ordering = ["id"]


class W9Team(models.Model):
    name = models.CharField(max_length=80)
    department = models.ForeignKey(W9Department, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_team"
        ordering = ["id"]


class W9Author(models.Model):
    name = models.CharField(max_length=80)
    team = models.ForeignKey(W9Team, on_delete=models.CASCADE)
    is_active = models.BooleanField(default=True)
    objects = ActiveAuthorManager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_author"
        ordering = ["id"]


class W9Tag(models.Model):
    label = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_tag"
        ordering = ["id"]


class W9Article(models.Model):
    title = models.CharField(max_length=120)
    author = models.ForeignKey(W9Author, on_delete=models.CASCADE)
    coauthor = models.ForeignKey(
        W9Author,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coauthored_articles",
    )
    tags = models.ManyToManyField(W9Tag, blank=True)
    reviewers = models.ManyToManyField(W9Author, blank=True, related_name="reviewed_articles")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_article"
        ordering = ["id"]


class W9ExtraHop(models.Model):
    name = models.CharField(max_length=80)
    article = models.ForeignKey(W9Article, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_extra_hop"
        ordering = ["id"]


class W9CustomNote(models.Model):
    body = models.CharField(max_length=120)
    objects = CustomNoteQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_custom_note"
        ordering = ["id"]


class W9SelfNode(models.Model):
    name = models.CharField(max_length=80)
    parent = models.ForeignKey("self", on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_self_node"
        ordering = ["id"]


class W9CycleA(models.Model):
    name = models.CharField(max_length=80)
    partner = models.ForeignKey("W9CycleB", on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_cycle_a"
        ordering = ["id"]


class W9CycleB(models.Model):
    name = models.CharField(max_length=80)
    partner = models.ForeignKey(W9CycleA, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_cycle_b"
        ordering = ["id"]


class W9DiamondItem(models.Model):
    code = models.CharField(max_length=40)
    primary_team = models.ForeignKey(W9Team, on_delete=models.CASCADE, related_name="primary_items")
    backup_team = models.ForeignKey(W9Team, on_delete=models.CASCADE, related_name="backup_items")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_diamond_item"
        ordering = ["id"]


class W9O2OGrand(models.Model):
    label = models.CharField(max_length=40)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_o2o_grand"


class W9O2OParent(models.Model):
    label = models.CharField(max_length=40)
    grand = models.OneToOneField(W9O2OGrand, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_o2o_parent"


class W9O2OChild(models.Model):
    label = models.CharField(max_length=40)
    parent = models.OneToOneField(W9O2OParent, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_o2o_child"


class W9MtiBase(models.Model):
    label = models.CharField(max_length=40)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_mti_base"


class W9MtiSub(W9MtiBase):
    extra = models.CharField(max_length=40)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_mti_sub"


class W9PointsToMti(models.Model):
    title = models.CharField(max_length=40)
    target = models.ForeignKey(W9MtiSub, on_delete=models.CASCADE)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_points_to_mti"


class W9AuditStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    COMPLETE = "complete", "Complete"


class W9ProjectInt4(models.Model):
    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_proj_int4"
        ordering = ["id"]


class W9ProjectInt8(models.Model):
    id = models.BigAutoField(primary_key=True)
    name = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_proj_int8"
        ordering = ["id"]


class W9DocumentUuid(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.TextField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_doc_uuid"


class W9AuditRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project4 = models.ForeignKey(W9ProjectInt4, on_delete=models.CASCADE)
    project8 = models.ForeignKey(W9ProjectInt8, on_delete=models.CASCADE)
    document = models.ForeignKey(W9DocumentUuid, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(
        max_length=32, choices=W9AuditStatus.choices, default=W9AuditStatus.PENDING
    )
    summary = models.TextField(default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    optional_meta = models.JSONField(default=None, db_default=None, null=True, blank=True)
    items_list = models.JSONField(default=list, db_default=[])
    payload_dict = models.JSONField(default=dict, db_default={})

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w9_audit_record"
        ordering = ["created_at", "id"]


# Import-time QuerySets created while stochelo is NOT installed (matching DRF fields / views / forms).
PRE_INSTALL_ORG_QS = W9Org.objects.all()
PRE_INSTALL_ARTICLE_QS = W9Article.objects.all()
PRE_INSTALL_TAG_QS = W9Tag.objects.all()
PRE_INSTALL_CUSTOM_QS = W9CustomNote.objects.all()
PRE_INSTALL_THROUGH_QS = W9Article.tags.through.objects.all()

PRE_INSTALL_ORG_WITH_ALIAS_QS = W9Org.objects.all()
PRE_INSTALL_ORG_WITH_ALIAS_QS._query.get_initial_alias()

SQLITE_MODELS = [
    W9Org,
    W9Division,
    W9Department,
    W9Team,
    W9Author,
    W9Tag,
    W9Article,
    W9ExtraHop,
    W9CustomNote,
    W9SelfNode,
    W9CycleA,
    W9CycleB,
    W9DiamondItem,
    W9O2OGrand,
    W9O2OParent,
    W9O2OChild,
    W9MtiBase,
    W9MtiSub,
    W9PointsToMti,
]


def _capture_queries(conn):
    executed: list[str] = []

    def wrapper(execute, sql_text, params, many, context):
        executed.append(sql_text)
        return execute(sql_text, params, many, context)

    return executed, conn.execute_wrapper(wrapper)


@pytest.fixture(scope="module")
def sqlite_data():
    assert not stochelo.is_installed()
    with connection.schema_editor() as ed:
        for m in SQLITE_MODELS:
            ed.create_model(m)

    o1 = W9Org.objects.create(name="Org-Alpha")
    o2 = W9Org.objects.create(name="Org-Beta")
    div1 = W9Division.objects.create(name="Div-1", org=o1)
    div2 = W9Division.objects.create(name="Div-2", org=o2)
    dep1 = W9Department.objects.create(name="Dep-1", division=div1)
    dep2 = W9Department.objects.create(name="Dep-2", division=div2)
    t1 = W9Team.objects.create(name="Team-1", department=dep1)
    t2 = W9Team.objects.create(name="Team-2", department=dep2)
    au1 = W9Author.objects.create(name="Ada", team=t1, is_active=True)
    au2 = W9Author.objects.create(name="Grace", team=t2, is_active=True)
    au_inactive = W9Author.objects.create(name="Hidden", team=t1, is_active=False)

    tag1 = W9Tag.objects.create(label="rust")
    tag2 = W9Tag.objects.create(label="orm")
    tag3 = W9Tag.objects.create(label="lean")

    art1 = W9Article.objects.create(title="First", author=au1, coauthor=au2)
    art2 = W9Article.objects.create(title="Second", author=au2, coauthor=None)
    art1.tags.add(tag1, tag2)
    art2.tags.add(tag2, tag3)
    art1.reviewers.add(au1, au2)
    art2.reviewers.add(au2)

    hop1 = W9ExtraHop.objects.create(name="Hop-1", article=art1)
    W9CustomNote.objects.create(body="note-a")
    W9CustomNote.objects.create(body="note-b")

    W9DiamondItem.objects.create(code="D1", primary_team=t1, backup_team=t2)

    g1 = W9O2OGrand.objects.create(label="Grand-1")
    p1 = W9O2OParent.objects.create(label="Parent-1", grand=g1)
    W9O2OChild.objects.create(label="Child-1", parent=p1)

    mti_sub = W9MtiSub.objects.create(label="MtiBase", extra="MtiExtra")
    W9PointsToMti.objects.create(title="Point1", target=mti_sub)

    # Create self-referential non-nullable chain (length 7) using raw SQL for root self-loop
    with connection.cursor() as cur:
        cur.execute(
            'INSERT INTO "stochelo_w9_self_node" ("id", "name", "parent_id") VALUES (1, %s, 1)',
            ["n0"],
        )
        for i in range(1, 7):
            cur.execute(
                'INSERT INTO "stochelo_w9_self_node" ("id", "name", "parent_id") VALUES (%s, %s, %s)',
                [i + 1, f"n{i}", i],
            )
        # Create mutual 2-model cycle with deferred FK checks off for SQLite
        cur.execute("PRAGMA foreign_keys = OFF")
        cur.execute(
            'INSERT INTO "stochelo_w9_cycle_a" ("id", "name", "partner_id") VALUES (1, %s, 1)',
            ["ca1"],
        )
        cur.execute(
            'INSERT INTO "stochelo_w9_cycle_b" ("id", "name", "partner_id") VALUES (1, %s, 1)',
            ["cb1"],
        )
        cur.execute("PRAGMA foreign_keys = ON")

    return {
        "orgs": (o1, o2),
        "teams": (t1, t2),
        "authors": (au1, au2, au_inactive),
        "tags": (tag1, tag2, tag3),
        "articles": (art1, art2),
        "hop": hop1,
    }


@pytest.mark.parametrize("filtered", [False, True])
def test_reverse_m2m_prefetch_without_related_name(sqlite_data, filtered):
    def read():
        lookup = "w9article_set"
        if filtered:
            lookup = Prefetch(lookup, queryset=W9Article.objects.filter(title="First"))
        tags = list(W9Tag.objects.prefetch_related(lookup))
        with CaptureQueriesContext(connection) as reads:
            titles = [[article.title for article in tag.w9article_set.all()] for tag in tags]
        return titles, len(reads)

    expected = read()
    assert expected[1] == 0
    with stochelo.patch_django():
        assert read() == expected


@pytest.mark.parametrize("operation", ["union", "intersection", "difference"])
def test_prebuilt_combinator_construction_is_lazy(sqlite_data, operation):
    left = W9Org.objects.filter(name="Org-Alpha")
    right = W9Org.objects.filter(name="Org-Beta")
    empty = W9Org.objects.filter(name="missing")

    with stochelo.patch_django(), CaptureQueriesContext(connection) as captured:
        combined = getattr(left, operation)(right, empty)
        assert combined._result_cache is None
        assert left._result_cache is right._result_cache is empty._result_cache is None
    assert len(captured) == 0


@pytest.mark.parametrize("alias_idx", [0, 1])
def test_async_prebuilt_combinators_see_pending_writes(pg_w9_pair, alias_idx):
    alias = pg_w9_pair[alias_idx]
    first = pg_w9_pair[-2]
    rows = W9AuditRecord.objects.using(alias)
    pending = rows.filter(summary="pending")
    active = rows.filter(pk=first.pk)
    cached = pending.all()
    assert list(cached) == []
    empty = rows.none()

    class Rollback(Exception):
        pass

    async def read():
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                current = W9AuditRecord.objects.using(alias)
                assert empty.union(cached) is cached
                assert pending.union() is pending
                combined = pending.union(active)
                overlap = current.intersection(cached)
                remainder = active.difference(pending)
                await current.filter(pk=first.pk).aupdate(summary="pending")
                assert await combined.acount() == 1
                assert await overlap.acount() == 1
                assert not await remainder.aexists()
                assert await cached.acount() == 0
                assert pending._result_cache is active._result_cache is None
                raise Rollback

    with stochelo.patch_django(), direct_driver():
        asyncio.run(read())
    assert rows.get(pk=first.pk).summary == first.summary


def test_prebuilt_combinator_keeps_custom_operand_filter(pg_w9_pair):
    alias = pg_w9_pair[0]
    first = pg_w9_pair[-2]

    class CustomClone(QuerySet):
        def _clone(self):
            return self.model.objects.using(self.db)

    left = W9AuditRecord.objects.using(alias).filter(pk=first.pk)
    right = CustomClone(W9AuditRecord, using=alias)
    right.query.add_q(Q(pk=first.pk))
    assert left.union(right).count() == 1
    with stochelo.patch_django():
        assert left.union(right).count() == 1


@pytest.mark.parametrize("alias_idx", [0, 1])
def test_prebuilt_none_in_async_transaction(pg_w9_pair, alias_idx):
    alias = pg_w9_pair[alias_idx]
    rows = W9AuditRecord.objects.using(alias)
    empty = rows.none()
    original = empty._query
    repeated = rows.none().filter(summary="active audit").none()
    extra = rows.extra(where=["1 = 1"]).none()
    negated = rows.none()
    negated.query.where.negate()

    class Rollback(Exception):
        pass

    async def read():
        with pytest.raises(Rollback):
            async with stochelo.aatomic(using=alias):
                current = W9AuditRecord.objects.using(alias)
                assert await empty.acount() == 0
                assert not await empty.aexists()
                assert await empty.afirst() is None
                assert [obj async for obj in empty.aiterator()] == []
                assert await empty.aaggregate(n=Count("pk")) == {"n": 0}
                assert await empty.aupdate(summary="untouched") == 0
                assert await empty.adelete() == (0, {})
                assert await repeated.aupdate(summary="untouched") == 0
                assert not await repeated.aexists()
                assert await current.union(empty).acount() == 2
                assert await current.difference(empty).acount() == 2
                assert [x async for x in current.intersection(empty).values_list("pk")] == []
                assert not await current.filter(summary="untouched").aexists()
                assert empty._query is original and empty._native_plan is None
                for unsafe in [extra, negated]:
                    with pytest.raises(NotSupportedError, match="aatomic"):
                        await unsafe.acount()
                raise Rollback

    with stochelo.patch_django(), direct_driver():
        asyncio.run(read())


def test_import_time_clean_queryset_recovery_full_matrix(sqlite_data):
    o1, o2 = sqlite_data["orgs"]
    art1, art2 = sqlite_data["articles"]
    tag1, tag2, _ = sqlite_data["tags"]

    orig_org_q = PRE_INSTALL_ORG_QS._query
    orig_art_q = PRE_INSTALL_ARTICLE_QS._query
    orig_alias_q = PRE_INSTALL_ORG_WITH_ALIAS_QS._query
    orig_custom_q = PRE_INSTALL_CUSTOM_QS._query

    assert getattr(PRE_INSTALL_ORG_QS, "_native_plan", None) is None
    assert is_clean_unmodified_django_query(orig_org_q, W9Org) is True
    assert is_clean_unmodified_django_query(orig_alias_q, W9Org) is True

    with stochelo.patch_django():
        assert PRE_INSTALL_ORG_QS._native_plan is None
        reset_telemetry()

        # Cloning, filtering, getting, counting, exists, ordering, values, slicing, iterator, aggregate
        assert [o.name for o in PRE_INSTALL_ORG_QS.all()] == ["Org-Alpha", "Org-Beta"]
        assert [o.name for o in PRE_INSTALL_ORG_QS.filter(name="Org-Alpha")] == ["Org-Alpha"]
        assert [o.name for o in PRE_INSTALL_ORG_QS.exclude(name="Org-Alpha")] == ["Org-Beta"]
        assert PRE_INSTALL_ORG_QS.get(pk=o1.pk).name == "Org-Alpha"
        assert PRE_INSTALL_ORG_QS.first().pk == o1.pk
        assert PRE_INSTALL_ORG_QS.last().pk == o2.pk
        assert PRE_INSTALL_ORG_QS.count() == 2
        assert PRE_INSTALL_ORG_QS.exists() is True
        assert PRE_INSTALL_ORG_QS.contains(o1) is True
        assert set(PRE_INSTALL_ORG_QS.in_bulk([o1.pk, o2.pk]).keys()) == {o1.pk, o2.pk}
        assert [o.name for o in PRE_INSTALL_ORG_QS.order_by("-name")] == ["Org-Beta", "Org-Alpha"]
        assert [o.name for o in PRE_INSTALL_ORG_QS.reverse()] == ["Org-Beta", "Org-Alpha"]
        assert len(list(PRE_INSTALL_ORG_QS.none())) == 0
        assert [o.name for o in PRE_INSTALL_ORG_QS[:1]] == ["Org-Alpha"]
        assert list(PRE_INSTALL_ORG_QS.values("name")) == [
            {"name": "Org-Alpha"},
            {"name": "Org-Beta"},
        ]
        assert list(PRE_INSTALL_ORG_QS.values_list("name", flat=True)) == [
            "Org-Alpha",
            "Org-Beta",
        ]
        assert [o.name for o in PRE_INSTALL_ORG_QS.distinct()] == ["Org-Alpha", "Org-Beta"]
        assert [o.name for o in PRE_INSTALL_ORG_QS.only("name")] == ["Org-Alpha", "Org-Beta"]
        assert [o.name for o in PRE_INSTALL_ORG_QS.defer("name")] == ["Org-Alpha", "Org-Beta"]
        assert PRE_INSTALL_ORG_QS.aggregate(total=Count("id")) == {"total": 2}
        assert [
            (o.name, o.c) for o in PRE_INSTALL_ORG_QS.annotate(c=Count("w9division"))
        ] == [("Org-Alpha", 1), ("Org-Beta", 1)]
        assert [o.name for o in PRE_INSTALL_ORG_QS.iterator()] == ["Org-Alpha", "Org-Beta"]
        assert PRE_INSTALL_ORG_QS.earliest("id").pk == o1.pk
        assert PRE_INSTALL_ORG_QS.latest("id").pk == o2.pk

        # Clean sql.Query that already called get_initial_alias()
        assert [o.name for o in PRE_INSTALL_ORG_WITH_ALIAS_QS.filter(pk=o2.pk)] == ["Org-Beta"]

        # Direct evaluation of pre-install QS via list() on a fresh pre-install copy
        # (and via union, subquery __in, Prefetch)
        assert [
            o.name
            for o in PRE_INSTALL_ORG_QS.filter(pk=o1.pk)
            .order_by()
            .union(PRE_INSTALL_ORG_QS.filter(pk=o2.pk).order_by())
            .order_by("name")
        ] == ["Org-Alpha", "Org-Beta"]
        assert len(list(W9Division.objects.filter(org__in=PRE_INSTALL_ORG_QS))) == 2
        arts_prefetched = list(
            PRE_INSTALL_ARTICLE_QS.prefetch_related(Prefetch("tags", queryset=PRE_INSTALL_TAG_QS))
        )
        assert len(arts_prefetched) == 2
        assert {t.label for t in arts_prefetched[0].tags.all()} == {"rust", "orm"}

        # Multi-valued join + empty values() on import-time queryset
        mv_vals = list(
            PRE_INSTALL_ARTICLE_QS.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").values()
        )
        assert [r["id"] for r in mv_vals] == [art1.id, art1.id, art2.id]

        # Custom QuerySet subclass created pre-install preserves subclass type and attributes
        custom_clone = PRE_INSTALL_CUSTOM_QS.filter(body="note-a")
        assert isinstance(custom_clone, CustomNoteQuerySet)
        assert custom_clone.custom_marker == "recovery_marker"
        assert [n.body for n in custom_clone] == ["note-a"]

        # Explicit QuerySet(model, query=sql.Query(model))
        manual_qs = QuerySet(W9Org, query=sql.Query(W9Org))
        assert [o.name for o in manual_qs.filter(pk=o1.pk)] == ["Org-Alpha"]
        assert [o.name for o in list(manual_qs)] == ["Org-Alpha", "Org-Beta"]

        snap = get_telemetry()
        assert snap.native_executions >= 25
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"

        # Original import-time QuerySets were NEVER mutated
        assert PRE_INSTALL_ORG_QS._native_plan is None
        assert PRE_INSTALL_ORG_QS._query is orig_org_q
        assert PRE_INSTALL_ORG_QS._result_cache is None
        assert PRE_INSTALL_ARTICLE_QS._native_plan is None
        assert PRE_INSTALL_ARTICLE_QS._query is orig_art_q
        assert PRE_INSTALL_ORG_WITH_ALIAS_QS._native_plan is None
        assert PRE_INSTALL_ORG_WITH_ALIAS_QS._query is orig_alias_q
        assert PRE_INSTALL_CUSTOM_QS._native_plan is None
        assert PRE_INSTALL_CUSTOM_QS._query is orig_custom_q


def test_import_time_clean_queryset_direct_writes_and_select_related(sqlite_data):
    assert not stochelo.is_installed()
    tmp_qs = W9CustomNote.objects.all()
    orig_q = tmp_qs._query

    with stochelo.patch_django():
        reset_telemetry()
        # Direct select_related() on import-time QS
        arts_sr = list(PRE_INSTALL_ARTICLE_QS.select_related())
        assert len(arts_sr) == 2
        assert arts_sr[0].author.team.department.division.org.name == "Org-Alpha"

        # Direct update() and delete() on clean import-time QS (using an isolated throwaway row)
        extra_note = W9CustomNote.objects.create(body="temp-write")
        updated = tmp_qs.filter(pk=extra_note.pk).update(body="temp-updated")
        assert updated == 1
        assert tmp_qs.get(pk=extra_note.pk).body == "temp-updated"
        deleted_n, _ = tmp_qs.filter(pk=extra_note.pk).delete()
        assert deleted_n == 1
        assert not tmp_qs.filter(pk=extra_note.pk).exists()

        # Direct list(tmp_qs) populates _result_cache natively while preserving tmp_qs._query
        direct_rows = list(tmp_qs)
        assert [r.body for r in direct_rows] == ["note-a", "note-b"]
        assert tmp_qs._query is orig_q
        assert tmp_qs._native_plan is None

        snap = get_telemetry()
        assert snap.native_executions >= 7
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"


@pytest.mark.parametrize("body", ["note-a", "missing"])
def test_recovery_keeps_original_scope_with_custom_clone(sqlite_data, body):
    class CustomClone(QuerySet):
        def _clone(self):
            return self.model.objects.using(self.db).all()

    selected = W9CustomNote.objects.filter(body=body)
    scoped = CustomClone(W9CustomNote, query=selected.query)
    write = CustomClone(W9CustomNote, query=selected.query.clone())
    expected = list(selected)

    with transaction.atomic(), stochelo.patch_django():
        assert scoped.count() == len(expected)
        assert scoped.exists() == bool(expected)
        assert scoped.aggregate(n=Count("pk")) == {"n": len(expected)}
        assert list(scoped.iterator()) == expected
        assert list(scoped) == expected
        assert write.update(body="edited") == len(expected)
        assert list(W9CustomNote.objects.filter(body="edited")) == expected
        transaction.set_rollback(True)


def test_raw_delete_empty_predicate_preserves_no_statement_result(sqlite_data):
    empty = W9CustomNote.objects.filter(pk__in=[]).order_by()
    assert empty._raw_delete("default") is None
    with stochelo.patch_django():
        assert empty._raw_delete("default") is None
        assert W9CustomNote.objects.filter(pk__in=[])._raw_delete("default") is None
        assert W9CustomNote.objects.filter(body="missing")._raw_delete("default") == 0


@pytest.mark.parametrize("hook", ["_clone", "_chain"])
@pytest.mark.parametrize("prebuilt", [True, False])
def test_builders_preserve_custom_query_scope(sqlite_data, hook, prebuilt):
    included, excluded = sqlite_data["orgs"]

    class ScopedOrgs(QuerySet):
        pass

    def scoped(self):
        clone = getattr(QuerySet, hook)(self)
        clone.query.add_q(Q(pk=included.pk))
        return clone

    setattr(ScopedOrgs, hook, scoped)
    original = ScopedOrgs(W9Org) if prebuilt else None
    with transaction.atomic(), stochelo.patch_django():
        qs = original if prebuilt else ScopedOrgs(W9Org)
        assert list(qs.values_list("pk", flat=True)) == [included.pk]
        assert list(qs.values("pk")) == [{"pk": included.pk}]
        assert list(qs.order_by()) == [included]
        assert list(qs.reverse()) == [included]
        assert list(qs.defer("name")) == [included]
        assert list(qs.only("name")) == [included]
        assert list(qs.distinct()) == [included]
        assert list(qs.alias(total=Count("pk"))) == [included]
        assert list(qs.annotate(total=Count("pk"))) == [included]
        assert list(qs.select_for_update()) == [included]
        assert list(qs & qs) == [included]
        assert list(qs ^ qs) == [excluded]
        assert qs.order_by("pk").update(name="edited") == 1
        assert W9Org.objects.get(pk=included.pk).name == "edited"
        assert W9Org.objects.get(pk=excluded.pk).name == excluded.name
        transaction.set_rollback(True)


def test_chained_builders_copy_custom_state_once_per_step(sqlite_data):
    class TrackedOrgs(QuerySet):
        depth = 0

        def _clone(self):
            clone = super()._clone()
            clone.depth = self.depth + 1
            return clone

    def chain():
        return TrackedOrgs(W9Org).order_by("pk").distinct().values_list("name", flat=True)

    expected = chain()
    with stochelo.patch_django():
        actual = chain()
        assert actual.depth == expected.depth == 3
        assert list(actual) == list(expected)


def test_mutated_pre_install_querysets_are_never_misrecovered(sqlite_data):
    assert not stochelo.is_installed()
    o1, o2 = sqlite_data["orgs"]

    class SubQuery(sql.Query):
        pass

    mutated_cases: list[tuple[str, QuerySet, Any]] = [
        ("filter", W9Org.objects.filter(name="Org-Alpha"), lambda r: [x.name for x in r]),
        ("exclude", W9Org.objects.exclude(name="Org-Alpha"), lambda r: [x.name for x in r]),
        ("annotate", W9Org.objects.annotate(c=Count("id")), lambda r: [(x.name, x.c) for x in r]),
        ("alias", W9Org.objects.alias(c=Count("id")), lambda r: [x.name for x in r]),
        ("order_by", W9Org.objects.order_by("-name"), lambda r: [x.name for x in r]),
        ("order_by_clear", W9Org.objects.order_by(), lambda r: sorted(x.name for x in r)),
        ("reverse", W9Org.objects.reverse(), lambda r: [x.name for x in r]),
        ("distinct", W9Org.objects.distinct(), lambda r: [x.name for x in r]),
        ("extra_where", W9Org.objects.extra(where=["id = %s"], params=[o1.id]), lambda r: [x.name for x in r]),
        ("extra_select", W9Org.objects.extra(select={"tag": "'v'"}), lambda r: [(x.name, x.tag) for x in r]),
        ("defer", W9Org.objects.defer("name"), lambda r: [x.get_deferred_fields() for x in r]),
        ("only", W9Org.objects.only("id"), lambda r: [x.get_deferred_fields() for x in r]),
        ("slice_stop", W9Org.objects.all()[:1], lambda r: [x.name for x in r]),
        ("slice_start", W9Org.objects.all()[1:], lambda r: [x.name for x in r]),
        ("select_related", W9Division.objects.select_related(), lambda r: [x.org.name for x in r]),
        ("select_related_arg", W9Division.objects.select_related("org"), lambda r: [x.org.name for x in r]),
        ("none", W9Org.objects.none(), lambda r: list(r)),
        ("values", W9Org.objects.values(), lambda r: list(r)),
        ("values_fields", W9Org.objects.values("name"), lambda r: list(r)),
        ("values_list", W9Org.objects.values_list("name", flat=True), lambda r: list(r)),
        ("prefetch", W9Article.objects.prefetch_related("tags"), lambda r: [len(x.tags.all()) for x in r]),
        ("filtered_rel", W9Org.objects.alias(fd=FilteredRelation("w9division")), lambda r: [x.name for x in r]),
        ("union", W9Org.objects.filter(pk=o1.pk).order_by().union(W9Org.objects.filter(pk=o2.pk).order_by()), lambda r: sorted(x.name for x in r)),
        ("query_subclass", QuerySet(W9Org, query=SubQuery(W9Org)), lambda r: [x.name for x in r]),
    ]

    # Also test custom attribute attached directly to sql.Query.__dict__
    custom_attr_qs = W9Org.objects.all()
    custom_attr_qs._query._custom_flag = True
    mutated_cases.append(("custom_query_attr", custom_attr_qs, lambda r: [x.name for x in r]))

    # Compute stock Django baseline before installing stochelo
    stock_expected = {name: extract(list(qs._clone())) for name, qs, extract in mutated_cases}

    chain_recoverable = frozenset({"filter", "exclude", "order_by", "select_related_arg"})

    with stochelo.patch_django():
        for name, qs, extract in mutated_cases:
            assert can_recover_clean_queryset(qs) is None, f"Mutated QS {name} must NOT be clean!"
            clone = qs._clone()
            if name in chain_recoverable:
                assert clone._native_plan is not None, f"Recoverable clone {name} should have native plan!"
            else:
                assert clone._native_plan is None, f"Mutated clone {name} must NOT have native plan!"
            assert extract(list(clone)) == stock_expected[name], f"Parity mismatch on {name}"

        # Aliased sql.Query mutated after QuerySet(model, query=q) must honor mutation
        shared_q = sql.Query(W9Org)
        aliased_qs = QuerySet(W9Org, query=shared_q)
        shared_q.add_q(Q(name="Org-Beta"))
        assert can_recover_clean_queryset(aliased_qs) is None
        assert [o.name for o in aliased_qs] == ["Org-Beta"]


def test_recursive_unrestricted_select_related_2_3_4_5_6_hops(sqlite_data):
    # Stock baseline for 5-hop (W9Article -> author -> team -> department -> division -> org)
    # and 6-hop (W9ExtraHop -> article -> author -> team -> department -> division -> org)
    assert not stochelo.is_installed()
    stock_art_list = list(W9Article.objects.select_related())
    stock_hop_list = list(W9ExtraHop.objects.select_related())

    with stochelo.patch_django():
        # 2 hops: W9Department -> division -> org
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            deps = list(W9Department.objects.select_related())
            names2 = [(d.name, d.division.name, d.division.org.name) for d in deps]
        assert len(qlog) == 1
        assert names2 == [("Dep-1", "Div-1", "Org-Alpha"), ("Dep-2", "Div-2", "Org-Beta")]
        assert get_telemetry().fallback_executions == 0

        # 3 hops: W9Team -> department -> division -> org
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            teams = list(W9Team.objects.select_related())
            names3 = [(t.name, t.department.division.org.name) for t in teams]
        assert len(qlog) == 1
        assert names3 == [("Team-1", "Org-Alpha"), ("Team-2", "Org-Beta")]
        assert get_telemetry().fallback_executions == 0

        # 4 hops: W9Author -> team -> department -> division -> org
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            authors = list(W9Author.objects.select_related())
            names4 = [(a.name, a.team.department.division.org.name) for a in authors]
        assert len(qlog) == 1
        assert names4 == [("Ada", "Org-Alpha"), ("Grace", "Org-Beta")]
        assert get_telemetry().fallback_executions == 0

        # 5 hops (exact Django max_depth=5): W9Article -> author -> team -> department -> division -> org
        # Plus stops at nullable FK `coauthor` (not cached!)
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            arts = list(W9Article.objects.select_related())
            names5 = [(a.title, a.author.team.department.division.org.name) for a in arts]
            assert "coauthor" not in arts[0]._state.fields_cache
            assert "coauthor" not in stock_art_list[0]._state.fields_cache
        assert len(qlog) == 1
        assert names5 == [("First", "Org-Alpha"), ("Second", "Org-Beta")]
        assert get_telemetry().fallback_executions == 0

        # 6 hops: W9ExtraHop -> article (1) -> author (2) -> team (3) -> department (4) -> division (5)
        # org is at depth 6 > max_depth(5), so NOT cached on division (matches stock Django!)
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            hops = list(W9ExtraHop.objects.select_related())
            div_obj = hops[0].article.author.team.department.division
            assert div_obj.name == "Div-1"
            assert "org" not in div_obj._state.fields_cache
            assert "org" not in stock_hop_list[0].article.author.team.department.division._state.fields_cache
        assert len(qlog) == 1
        assert get_telemetry().fallback_executions == 0
        # Accessing 6th hop triggers 1 lazy query
        qlog2, wrap2 = _capture_queries(connection)
        with wrap2:
            assert div_obj.org.name == "Org-Alpha"
        assert len(qlog2) == 1


def test_recursive_select_related_cycles_diamonds_o2o_and_chaining(sqlite_data):
    assert not stochelo.is_installed()
    stock_self = list(W9SelfNode.objects.filter(id=7).select_related())[0]
    stock_cyc = list(W9CycleA.objects.select_related())[0]
    stock_sr_replace = list(W9Article.objects.select_related("coauthor").select_related())
    stock_sr_restrict = list(W9Article.objects.select_related().select_related("coauthor"))
    stock_sr_defer = list(W9Article.objects.select_related().defer("author__team__name"))
    stock_sr_only = list(W9Article.objects.select_related().only("author__team__name"))

    with stochelo.patch_django():
        # Non-nullable self-FK: bounded at max_depth=5, 1 query, 0 fallbacks
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            n = list(W9SelfNode.objects.filter(id=7).select_related())[0]
            chain_names = [
                n.name,
                n.parent.name,
                n.parent.parent.name,
                n.parent.parent.parent.name,
                n.parent.parent.parent.parent.name,
                n.parent.parent.parent.parent.parent.name,
            ]
            assert "parent" not in n.parent.parent.parent.parent.parent._state.fields_cache
            assert "parent" not in stock_self.parent.parent.parent.parent.parent._state.fields_cache
        assert len(qlog) == 1
        assert chain_names == ["n6", "n5", "n4", "n3", "n2", "n1"]
        assert get_telemetry().fallback_executions == 0

        # Non-nullable mutual 2-model cycle: bounded at max_depth=5, 1 query, 0 fallbacks
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            ca = list(W9CycleA.objects.select_related())[0]
            cyc_names = [
                ca.name,
                ca.partner.name,
                ca.partner.partner.name,
                ca.partner.partner.partner.name,
                ca.partner.partner.partner.partner.name,
                ca.partner.partner.partner.partner.partner.name,
            ]
            assert "partner" not in ca.partner.partner.partner.partner.partner._state.fields_cache
            assert "partner" not in stock_cyc.partner.partner.partner.partner.partner._state.fields_cache
        assert len(qlog) == 1
        assert cyc_names == ["ca1", "cb1", "ca1", "cb1", "ca1", "cb1"]
        assert get_telemetry().fallback_executions == 0

        # Diamond branching: two non-nullable FKs to same model chain
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            d = list(W9DiamondItem.objects.select_related())[0]
            assert d.primary_team.department.division.org.name == "Org-Alpha"
            assert d.backup_team.department.division.org.name == "Org-Beta"
        assert len(qlog) == 1
        assert get_telemetry().fallback_executions == 0

        # OneToOneField 2-hop chain with reverse cache population
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            c = list(W9O2OChild.objects.select_related())[0]
            assert c.parent.label == "Parent-1"
            assert c.parent.grand.label == "Grand-1"
            assert c.parent.w9o2ochild is c
            assert c.parent.grand.w9o2oparent is c.parent
        assert len(qlog) == 1
        assert get_telemetry().fallback_executions == 0

        # Chaining: select_related("coauthor").select_related() replaces restricted with unrestricted
        reset_telemetry()
        arts_rep = list(W9Article.objects.select_related("coauthor").select_related())
        assert "coauthor" not in arts_rep[0]._state.fields_cache
        assert "coauthor" not in stock_sr_replace[0]._state.fields_cache
        assert "author" in arts_rep[0]._state.fields_cache
        assert get_telemetry().fallback_executions == 0

        # Chaining: select_related().select_related("coauthor") replaces unrestricted with restricted
        reset_telemetry()
        arts_res = list(W9Article.objects.select_related().select_related("coauthor"))
        assert "coauthor" in arts_res[0]._state.fields_cache
        assert "author" not in arts_res[0]._state.fields_cache
        assert "coauthor" in stock_sr_restrict[0]._state.fields_cache
        assert "author" not in stock_sr_restrict[0]._state.fields_cache
        assert get_telemetry().fallback_executions == 0

        # Chaining: select_related().select_related(None) clears all
        reset_telemetry()
        arts_clr = list(W9Article.objects.select_related().select_related(None))
        assert not arts_clr[0]._state.fields_cache
        assert get_telemetry().fallback_executions == 0

        # Interaction with defer() and only() across multi-hop no-arg select_related()
        reset_telemetry()
        arts_def = list(W9Article.objects.select_related().defer("author__team__name"))
        assert arts_def[0].author.team.get_deferred_fields() == stock_sr_defer[0].author.team.get_deferred_fields()
        assert arts_def[0].author.team.get_deferred_fields() == {"name"}
        arts_only = list(W9Article.objects.select_related().only("author__team__name"))
        assert arts_only[0].get_deferred_fields() == stock_sr_only[0].get_deferred_fields()
        assert arts_only[0].author.team.get_deferred_fields() == stock_sr_only[0].author.team.get_deferred_fields()
        assert get_telemetry().fallback_executions == 0

        # Target MTI model cleanly bails out to Django with identical results
        pts = list(W9PointsToMti.objects.select_related())
        assert len(pts) == 1
        assert pts[0].target.extra == "MtiExtra"


def test_m2m_through_delete_has_filters_and_empty_values_with_joins(sqlite_data):
    art1, art2 = sqlite_data["articles"]
    au1, au2, _ = sqlite_data["authors"]
    tag1, tag2, tag3 = sqlite_data["tags"]

    assert not stochelo.is_installed()
    stock_vals = list(
        W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").values()
    )
    stock_vlist = list(
        W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").values_list()
    )
    stock_dist_vals = list(
        W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").distinct().values()
    )

    with stochelo.patch_django():
        # Empty values() / values_list() with multi-valued joins
        reset_telemetry()
        got_vals = list(
            W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").values()
        )
        got_vlist = list(
            W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").values_list()
        )
        got_dist_vals = list(
            W9Article.objects.filter(tags__id__in=[tag1.id, tag2.id]).order_by("id").distinct().values()
        )
        assert got_vals == stock_vals
        assert got_vlist == stock_vlist
        assert got_dist_vals == stock_dist_vals
        assert get_telemetry().fallback_executions == 0

        # _has_filters() must NOT materialize _query or cause direct_query_access
        reset_telemetry()
        qs_unfiltered = W9Org.objects.all()
        qs_sliced = W9Org.objects.all()[:1]
        qs_filtered = W9Org.objects.filter(name="Org-Alpha")
        qs_empty = W9Org.objects.none()
        assert not qs_unfiltered._has_filters()
        assert not qs_sliced._has_filters()
        assert qs_filtered._has_filters()
        assert qs_empty._has_filters()
        assert qs_unfiltered._query is None
        assert qs_filtered._query is None
        assert len(list(qs_filtered)) == 1
        assert get_telemetry().fallback_executions == 0

        # M2M remove(), clear(), set() on a relation whose target has a filtered default manager
        reset_telemetry()
        art1.reviewers.remove(au1)
        assert list(art1.reviewers.values_list("id", flat=True)) == [au2.id]
        art1.reviewers.add(au1)
        art1.reviewers.clear()
        assert list(art1.reviewers.values_list("id", flat=True)) == []
        art1.reviewers.set([au1, au2])
        assert set(art1.reviewers.values_list("id", flat=True)) == {au1.id, au2.id}
        snap = get_telemetry()
        assert snap.native_executions > 0
        assert snap.fallback_executions == 0, f"Unexpected M2M fallbacks: {snap.fallback_reasons}"

        # Direct auto_created M2M through-model filter().delete() (both post-install and pre-install)
        reset_telemetry()
        deleted_count, deleted_map = W9Article.tags.through.objects.filter(
            w9article_id=art1.id, w9tag_id=tag1.id
        ).delete()
        assert deleted_count == 1
        assert deleted_map == {W9Article.tags.through._meta.label: 1}
        art1.tags.add(tag1)

        deleted_count2, _ = PRE_INSTALL_THROUGH_QS.filter(
            w9article_id=art1.id, w9tag_id=tag1.id
        ).delete()
        assert deleted_count2 == 1
        art1.tags.add(tag1)
        snap = get_telemetry()
        assert snap.fallback_executions == 0, f"Unexpected through delete fallbacks: {snap.fallback_reasons}"


# ---------------------------------------------------------------------------
# Live PostgreSQL 18 Direct-Wire Tests (Standard psycopg & Unified Rust Backend)
# ---------------------------------------------------------------------------

W9_PG_STOCK_ALIAS = "w9_pg_stock"
W9_PG_UNIFIED_ALIAS = "w9_pg_unified"
W9_PG_MODELS = [W9ProjectInt4, W9ProjectInt8, W9DocumentUuid, W9AuditRecord]


def _register_pg_alias(alias: str, engine: str) -> None:
    cfg = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
    }
    settings.DATABASES[alias] = cfg
    connections.databases[alias] = cfg
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _unregister_pg_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _drop_pg_w9_tables(alias: str) -> None:
    with connections[alias].cursor() as cur:
        for m in reversed(W9_PG_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')
        cur.execute('DROP TABLE IF EXISTS "stochelo_w9_pg_edge" CASCADE')
        cur.execute('DROP TYPE IF EXISTS "stochelo_w9_pg_enum" CASCADE')
        cur.execute('DROP DOMAIN IF EXISTS "stochelo_w9_pg_posint" CASCADE')


@pytest.fixture(scope="module")
def pg_w9_pair():
    _register_pg_alias(W9_PG_STOCK_ALIAS, "django.db.backends.postgresql")
    _register_pg_alias(W9_PG_UNIFIED_ALIAS, "stochelo.backends.postgresql")
    try:
        with connections[W9_PG_STOCK_ALIAS].cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception as exc:
        _unregister_pg_alias(W9_PG_STOCK_ALIAS)
        _unregister_pg_alias(W9_PG_UNIFIED_ALIAS)
        pytest.skip(f"PostgreSQL not reachable: {exc}")

    _drop_pg_w9_tables(W9_PG_STOCK_ALIAS)
    with connections[W9_PG_STOCK_ALIAS].schema_editor() as ed:
        for m in W9_PG_MODELS:
            ed.create_model(m)

    p4 = W9ProjectInt4.objects.using(W9_PG_STOCK_ALIAS).create(name="Proj-Int4")
    p8 = W9ProjectInt8.objects.using(W9_PG_STOCK_ALIAS).create(name="Proj-Int8")
    doc = W9DocumentUuid.objects.using(W9_PG_STOCK_ALIAS).create(title="Spec Doc")
    now = datetime.datetime(2026, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    r1 = W9AuditRecord.objects.using(W9_PG_STOCK_ALIAS).create(
        project4=p4,
        project8=p8,
        document=doc,
        status=W9AuditStatus.RUNNING,
        summary="active audit",
        completed_at=None,
    )
    r2 = W9AuditRecord.objects.using(W9_PG_STOCK_ALIAS).create(
        project4=p4,
        project8=p8,
        document=None,
        status=W9AuditStatus.COMPLETE,
        summary="done audit",
        completed_at=now,
        optional_meta={"version": 2, "flags": [True, False]},
        items_list=["a", "b"],
        payload_dict={"score": 99},
    )

    try:
        yield W9_PG_STOCK_ALIAS, W9_PG_UNIFIED_ALIAS, p4, p8, doc, r1, r2
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_pg_w9_tables(W9_PG_STOCK_ALIAS)
        finally:
            _unregister_pg_alias(W9_PG_STOCK_ALIAS)
            _unregister_pg_alias(W9_PG_UNIFIED_ALIAS)


@pytest.mark.parametrize("alias_idx", [0, 1], ids=["psycopg_direct_wire", "unified_rust_pg"])
def test_pg18_complex_model_direct_wire_zero_fallbacks(pg_w9_pair, alias_idx):
    stock_alias, unified_alias, p4, p8, doc, r1, r2 = pg_w9_pair
    alias = stock_alias if alias_idx == 0 else unified_alias

    # Collect stock baseline before installing stochelo
    assert not stochelo.is_installed()
    stock_rows = list(
        W9AuditRecord.objects.using(stock_alias)
        .filter(project4_id=p4.id, status="running")
        .values(
            "id",
            "project4_id",
            "project8_id",
            "document_id",
            "status",
            "summary",
            "optional_meta",
            "items_list",
            "payload_dict",
        )
    )
    stock_all_vals = list(
        W9AuditRecord.objects.using(stock_alias)
        .filter(project8_id=p8.id)
        .values("id", "status", "optional_meta", "items_list", "payload_dict")
    )

    with stochelo.patch_django(), direct_driver():
        reset_telemetry()
        reset_wire_telemetry()

        # Model fetch with (int4, str) params and (int8, TextChoices) params
        m1 = list(
            W9AuditRecord.objects.using(alias).filter(project4_id=p4.id, status="running")
        )
        assert len(m1) == 1
        assert m1[0].id == r1.id
        assert m1[0].optional_meta is None
        assert m1[0].items_list == []
        assert m1[0].payload_dict == {}

        m2 = list(
            W9AuditRecord.objects.using(alias).filter(
                project8_id=p8.id, status=W9AuditStatus.COMPLETE
            )
        )
        assert len(m2) == 1
        assert m2[0].id == r2.id
        assert m2[0].optional_meta == {"version": 2, "flags": [True, False]}
        assert m2[0].items_list == ["a", "b"]
        assert m2[0].payload_dict == {"score": 99}

        # int4 FK with medium i32 param, UUID FK param, values(), values_list(), count(), exists(), first()
        assert list(
            W9AuditRecord.objects.using(alias).filter(project4_id=100_000, status="running")
        ) == []
        assert len(
            list(W9AuditRecord.objects.using(alias).filter(document_id=doc.id, status="running"))
        ) == 1
        got_rows = list(
            W9AuditRecord.objects.using(alias)
            .filter(project4_id=p4.id, status="running")
            .values(
                "id",
                "project4_id",
                "project8_id",
                "document_id",
                "status",
                "summary",
                "optional_meta",
                "items_list",
                "payload_dict",
            )
        )
        assert got_rows == stock_rows
        assert (
            list(
                W9AuditRecord.objects.using(alias)
                .filter(project8_id=p8.id)
                .values("id", "status", "optional_meta", "items_list", "payload_dict")
            )
            == stock_all_vals
        )
        assert W9AuditRecord.objects.using(alias).filter(project4_id=p4.id, status="running").count() == 1
        assert W9AuditRecord.objects.using(alias).filter(project4_id=p4.id, status="running").exists() is True
        first_rec = (
            W9AuditRecord.objects.using(alias)
            .filter(project4_id=p4.id, status="running")
            .first()
        )
        assert first_rec is not None and first_rec.id == r1.id

        # No-arg recursive select_related() over non-nullable int4 & int8 FKs on PG 18
        sr_rows = list(
            W9AuditRecord.objects.using(alias)
            .select_related()
            .filter(project4_id=p4.id, status="running")
        )
        assert len(sr_rows) == 1
        assert sr_rows[0].project4.name == "Proj-Int4"
        assert sr_rows[0].project8.name == "Proj-Int8"
        assert "document" not in sr_rows[0]._state.fields_cache

        orm_tel = get_telemetry()
        wire_tel = get_wire_telemetry()
        assert orm_tel.fallback_executions == 0, f"ORM fallbacks: {orm_tel.fallback_reasons}"
        assert wire_tel.direct_wire_executions >= 10
        assert wire_tel.direct_wire_fallbacks == 0, f"Wire fallbacks: {wire_tel.fallback_reasons}"


def test_pg18_direct_wire_enum_domain_jsonb_int8_array_and_tx_safety(pg_w9_pair):
    _, unified_alias, _, _, _, _, _ = pg_w9_pair
    conn = connections[unified_alias]
    conn.ensure_connection()
    sess = conn._stochelo_rust_session
    assert sess is not None

    with conn.cursor() as cur:
        cur.execute('DROP TABLE IF EXISTS "stochelo_w9_pg_edge" CASCADE')
        cur.execute('DROP TYPE IF EXISTS "stochelo_w9_pg_enum" CASCADE')
        cur.execute('DROP DOMAIN IF EXISTS "stochelo_w9_pg_posint" CASCADE')
        cur.execute("CREATE TYPE \"stochelo_w9_pg_enum\" AS ENUM ('pending', 'running', 'done')")
        cur.execute('CREATE DOMAIN "stochelo_w9_pg_posint" AS integer CHECK (VALUE > 0)')
        cur.execute(
            '''
            CREATE TABLE "stochelo_w9_pg_edge" (
                id uuid PRIMARY KEY,
                i4 integer NOT NULL,
                pos "stochelo_w9_pg_posint" NOT NULL,
                txt text NOT NULL,
                st "stochelo_w9_pg_enum" NOT NULL,
                jb jsonb,
                j_arr jsonb[]
            )
            '''
        )
        cur.execute(
            '''
            INSERT INTO "stochelo_w9_pg_edge" VALUES (
                '11111111-1111-1111-1111-111111111111',
                42, 7, '123', 'running',
                '{"ok": true}'::jsonb,
                ARRAY['{"n": 1}'::jsonb, NULL, '[2, 3]'::jsonb]
            )
            '''
        )

    expected_uid = uuid.UUID("11111111-1111-1111-1111-111111111111")

    # 1. PG ENUM param binding + ENUM column decoding
    r_enum = sess.exec_values_list(
        'SELECT id, st FROM "stochelo_w9_pg_edge" WHERE i4 = %s AND st = %s',
        (42, "running"),
        b"\x06\x00",
        False,
    )
    assert r_enum == [(expected_uid, "running")]

    # 2. PG DOMAIN param + column decoding
    r_dom = sess.exec_values_list(
        'SELECT pos FROM "stochelo_w9_pg_edge" WHERE pos = %s',
        (7,),
        b"\x00",
        False,
    )
    assert r_dom == [(7,)]

    # 3. int4 = ANY([42, 5_000_000_000]) widens array OID to INT8_ARRAY without overflow fallback
    r_arr = sess.exec_values_list(
        'SELECT id FROM "stochelo_w9_pg_edge" WHERE i4 = ANY(%s)',
        ([42, 5_000_000_000],),
        b"\x06",
        False,
    )
    assert r_arr == [(expected_uid,)]

    # 4. JSONB decoded with COERCE_NONE and COERCE_STR, plus JSONB_ARRAY with COERCE_ARRAY
    r_jb_none = sess.exec_values_list('SELECT jb FROM "stochelo_w9_pg_edge"', (), b"\x00", False)
    assert r_jb_none == [({"ok": True},)]
    r_jb_str = sess.exec_values_list('SELECT jb FROM "stochelo_w9_pg_edge"', (), b"\x04", False)
    assert r_jb_str == [('{"ok": true}',)]
    r_jb_arr = sess.exec_values_list('SELECT j_arr FROM "stochelo_w9_pg_edge"', (), b"\x10", False)
    assert r_jb_arr == [([{"n": 1}, None, [2, 3]],)]

    # 5. Non-tx untyped prepare retry on type mismatch (int param against TEXT column)
    r_txt_int = sess.exec_values_list(
        'SELECT id FROM "stochelo_w9_pg_edge" WHERE txt = %s',
        (123,),
        b"\x06",
        False,
    )
    assert r_txt_int == [(expected_uid,)]

    # 6. Transaction safety: valid query inside atomic() succeeds over unified wire
    with stochelo.patch_django(), direct_driver():
        reset_wire_telemetry()
        with transaction.atomic(using=unified_alias):
            res_tx = list(
                W9AuditRecord.objects.using(unified_alias).filter(status="running")
            )
            assert len(res_tx) == 1
        assert get_wire_telemetry().direct_wire_fallbacks == 0
