import copy
import datetime
import os
import threading
from typing import Any

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-recovery-prefetch-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connection, connections, models
from django.db.models import Count, Exists, F, FilteredRelation, OuterRef, Prefetch, Q, Subquery, Value, sql
from django.db.models.query import QuerySet
import pytest

import stochelo
from stochelo.query_recovery import (
    can_recover_clean_queryset,
    can_recover_queryset,
    extract_recoverable_django_query,
)
from stochelo.telemetry import get_telemetry, reset_telemetry
from stochelo.wire import direct_driver, get_wire_telemetry, reset_wire_telemetry


class SoftDeleteQuerySet(QuerySet):
    def alive(self):
        return self.filter(deleted_at__isnull=True)

    def by_min_score(self, minimum: int):
        return self.filter(score__gte=minimum)


class SoftDeleteManager(models.Manager):
    def get_queryset(self):
        return SoftDeleteQuerySet(self.model, using=self._db).filter(deleted_at__isnull=True)


class TrackedSoftQuerySet(QuerySet):
    def __init__(self, model=None, query=None, using=None, hints=None):
        super().__init__(model=model, query=query, using=using, hints=hints)
        self.custom_tags = ["base"]

    def _clone(self):
        c = super()._clone()
        c.custom_tags = list(self.custom_tags)
        return c


class W10Organization(models.Model):
    name = models.CharField(max_length=80)
    code = models.CharField(max_length=32, default="")
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_org"
        ordering = ["id"]


class W10Profile(models.Model):
    org = models.OneToOneField(
        W10Organization,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    tier = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_profile"
        ordering = ["id"]


class W10Tag(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_tag"
        ordering = ["id"]


class W10Template(models.Model):
    org = models.ForeignKey(
        W10Organization,
        on_delete=models.CASCADE,
        related_name="templates",
    )
    name = models.CharField(max_length=80)
    score = models.IntegerField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    tags = models.ManyToManyField(W10Tag, blank=True, related_name="templates")

    objects = SoftDeleteManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_template"
        ordering = ["id"]


class W10Version(models.Model):
    template = models.ForeignKey(
        W10Template,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    number = models.IntegerField()
    label = models.CharField(max_length=80, default="")
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = SoftDeleteManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_version"
        ordering = ["id"]


class W10Attachment(models.Model):
    version = models.ForeignKey(
        W10Version,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    filename = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    size = models.IntegerField(default=0)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = SoftDeleteManager()
    all_objects = models.Manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_attachment"
        ordering = ["id"]


class W10Pipeline(models.Model):
    template = models.ForeignKey(
        W10Template,
        on_delete=models.CASCADE,
        related_name="pipelines",
    )
    label = models.CharField(max_length=80)
    priority = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_pipeline"
        ordering = ["id"]


class W10Stage(models.Model):
    pipeline = models.ForeignKey(
        W10Pipeline,
        on_delete=models.CASCADE,
        related_name="stages",
    )
    step = models.IntegerField()
    title = models.CharField(max_length=80)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_stage"
        ordering = ["step", "id"]


class W10TrackedItem(models.Model):
    org = models.ForeignKey(W10Organization, on_delete=models.CASCADE, related_name="tracked_items")
    title = models.CharField(max_length=80)
    deleted_at = models.DateTimeField(null=True, blank=True)

    objects = TrackedSoftQuerySet.as_manager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_tracked_item"
        ordering = ["id"]


# Import-time pre-install QuerySets created while stochelo is NOT installed.
PRE_SOFT_TEMPLATES = W10Template.objects.all()
PRE_SOFT_SR_TEMPLATES = W10Template.objects.select_related("org").all()
PRE_SOFT_SR_ORDER_TEMPLATES = W10Template.objects.select_related("org").order_by("-score", "name")
PRE_COMPLEX_WHERE_TEMPLATES = W10Template.objects.filter(
    Q(score__gte=10, score__lt=100) | Q(name__in=["Alpha", "Gamma"])
).exclude(score=50)
PRE_MULTI_SR_VERSIONS = W10Version.objects.select_related("template__org").order_by("number")
PRE_TRACKED_ITEMS = (
    W10TrackedItem.objects.filter(deleted_at__isnull=True).select_related("org").order_by("title")
)
PRE_SOFT_SR_COMPILED = W10Template.objects.select_related("org").order_by("name")
_ = str(PRE_SOFT_SR_COMPILED.query)


ALL_MODELS = [
    W10Organization,
    W10Profile,
    W10Tag,
    W10Template,
    W10Version,
    W10Attachment,
    W10Pipeline,
    W10Stage,
    W10TrackedItem,
]


def _capture_queries(conn):
    executed: list[str] = []

    def wrapper(execute, sql_text, params, many, context):
        executed.append(sql_text)
        return execute(sql_text, params, many, context)

    return executed, conn.execute_wrapper(wrapper)


def _seed_dataset(using: str) -> dict[str, Any]:
    deleted_ts = datetime.datetime(2026, 1, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)

    o1 = W10Organization.objects.using(using).create(name="Org-Alpha", code="ALP", active=True)
    o2 = W10Organization.objects.using(using).create(name="Org-Beta", code="BET", active=True)
    o3 = W10Organization.objects.using(using).create(name="Org-Empty", code="EMP", active=False)

    W10Profile.objects.using(using).create(org=o1, tier="enterprise")
    W10Profile.objects.using(using).create(org=o2, tier="starter")

    tag1 = W10Tag.objects.using(using).create(name="core")
    tag2 = W10Tag.objects.using(using).create(name="ops")
    tag3 = W10Tag.objects.using(using).create(name="draft")

    t1 = W10Template.all_objects.using(using).create(org=o1, name="Alpha", score=20)
    t2 = W10Template.all_objects.using(using).create(org=o1, name="Beta", score=50)
    t3 = W10Template.all_objects.using(using).create(org=o2, name="Gamma", score=None)
    t_del = W10Template.all_objects.using(using).create(
        org=o1, name="Deleted-Tpl", score=99, deleted_at=deleted_ts
    )

    t1.tags.add(tag1, tag2)
    t2.tags.add(tag2)
    t3.tags.add(tag3)

    v1 = W10Version.all_objects.using(using).create(template=t1, number=1, label="v1")
    v2 = W10Version.all_objects.using(using).create(template=t1, number=2, label="v2")
    W10Version.all_objects.using(using).create(
        template=t1, number=3, label="v3-deleted", deleted_at=deleted_ts
    )
    v_b1 = W10Version.all_objects.using(using).create(template=t2, number=1, label="b-v1")

    W10Attachment.all_objects.using(using).create(version=v1, filename="a1.txt", active=True, size=10)
    W10Attachment.all_objects.using(using).create(version=v1, filename="a2.txt", active=False, size=20)
    W10Attachment.all_objects.using(using).create(
        version=v1, filename="a3-del.txt", active=True, size=30, deleted_at=deleted_ts
    )
    W10Attachment.all_objects.using(using).create(version=v2, filename="b1.txt", active=True, size=40)
    W10Attachment.all_objects.using(using).create(version=v_b1, filename="c1.txt", active=True, size=50)

    p1 = W10Pipeline.objects.using(using).create(template=t1, label="pipe-1", priority=2, active=True)
    p2 = W10Pipeline.objects.using(using).create(template=t1, label="pipe-2", priority=1, active=True)
    p3 = W10Pipeline.objects.using(using).create(template=t3, label="pipe-3", priority=5, active=False)

    W10Stage.objects.using(using).create(pipeline=p1, step=1, title="ingest")
    W10Stage.objects.using(using).create(pipeline=p1, step=2, title="verify")
    W10Stage.objects.using(using).create(pipeline=p2, step=1, title="publish")
    W10Stage.objects.using(using).create(pipeline=p3, step=1, title="archive")

    W10TrackedItem.objects.using(using).create(org=o1, title="item-b")
    W10TrackedItem.objects.using(using).create(org=o2, title="item-a")
    W10TrackedItem.objects.using(using).create(org=o1, title="item-del", deleted_at=deleted_ts)

    return {
        "orgs": (o1, o2, o3),
        "tags": (tag1, tag2, tag3),
        "templates": (t1, t2, t3, t_del),
        "versions": (v1, v2, v_b1),
        "pipelines": (p1, p2, p3),
        "deleted_ts": deleted_ts,
    }


@pytest.fixture(scope="module")
def sqlite_data():
    assert not stochelo.is_installed()
    with connection.schema_editor() as ed:
        for m in ALL_MODELS:
            ed.create_model(m)
    return _seed_dataset("default")


def _extract_nested_prefetch_result(templates: list[W10Template]) -> list[Any]:
    return [
        (
            t.name,
            t.latest_ver_num,
            [
                (v.number, v.label, [a.filename for a in v.admin_attachments])
                for v in t.admin_versions
            ],
        )
        for t in templates
    ]


def _extract_chained_prefetch_result(orgs: list[W10Organization]) -> list[Any]:
    return [
        (
            o.name,
            [
                (
                    t.name,
                    [
                        (p.label, p.template.name)
                        for p in t.pipelines.all()
                    ],
                )
                for t in o.templates.all()
            ],
        )
        for o in orgs
    ]


def test_native_queryset_deepcopy_preserves_plan_independence_and_subclasses(sqlite_data):
    o1, o2, _ = sqlite_data["orgs"]
    t1, t2, t3, _ = sqlite_data["templates"]

    assert not stochelo.is_installed()
    stock_ann = [
        (t.name, t.ver_count, t.latest_num)
        for t in W10Template.objects.annotate(
            ver_count=Count("versions"),
            latest_num=Subquery(
                W10Version.objects.filter(template_id=OuterRef("pk"))
                .order_by("-number")
                .values("number")[:1]
            ),
        ).order_by("name")
    ]
    stock_union = [
        t.name
        for t in W10Template.objects.filter(org=o1)
        .order_by()
        .union(W10Template.objects.filter(org=o2).order_by())
        .order_by("name")
    ]

    with stochelo.patch_django():
        reset_telemetry()

        # 1. Plain + filtered + select_related native QuerySet deepcopy
        qs = W10Template.objects.select_related("org").filter(score__gte=10).order_by("name")
        assert qs._query is None and qs._native_plan is not None
        copied = copy.deepcopy(qs)
        assert qs._query is None and qs._native_plan is not None
        assert copied._query is None and copied._native_plan is not None
        assert copied._result_cache is None and copied._prefetch_done is False
        assert "org" in copied._native_related_joins
        assert copied._native_related_joins is not qs._native_related_joins
        joined = qs.filter(org__name__startswith="Org-")
        assert "org" in joined._native_joins
        assert copy.deepcopy(joined)._native_joins is not joined._native_joins

        # Independence: mutating copied never alters qs
        narrowed = copied.filter(name="Alpha")
        assert [(t.name, t.org.name) for t in narrowed] == [("Alpha", "Org-Alpha")]
        assert [(t.name, t.org.name) for t in qs] == [
            ("Alpha", "Org-Alpha"),
            ("Beta", "Org-Alpha"),
        ]

        # 2. Evaluated queryset deepcopy resets _result_cache and _prefetch_done
        eval_qs = W10Organization.objects.prefetch_related("templates").order_by("id")
        first_eval = list(eval_qs)
        assert len(first_eval) == 3
        assert eval_qs._result_cache is not None and eval_qs._prefetch_done is True
        eval_copy = copy.deepcopy(eval_qs)
        assert eval_qs._query is None and eval_qs._native_plan is not None
        assert eval_copy._query is None and eval_copy._native_plan is not None
        assert eval_copy._result_cache is None and eval_copy._prefetch_done is False
        assert [o.name for o in eval_copy] == [o.name for o in first_eval]
        assert len(list(eval_copy._result_cache[0].templates.all())) == 2

        # 3. Annotated (Count + Subquery + Exists) deepcopy stays native without materializing Subquery
        subq = Subquery(
            W10Version.objects.filter(template_id=OuterRef("pk"))
            .order_by("-number")
            .values("number")[:1]
        )
        exq = Exists(W10Pipeline.objects.filter(template_id=OuterRef("pk")))
        ann_qs = W10Template.objects.annotate(
            ver_count=Count("versions"),
            latest_num=subq,
            has_pipe=exq,
        ).order_by("name")
        ann_copy = copy.deepcopy(ann_qs)
        assert ann_qs._query is None and ann_qs._native_plan is not None
        assert ann_copy._query is None and ann_copy._native_plan is not None
        assert ann_copy._native_annotations is not ann_qs._native_annotations
        assert "query" not in subq.__dict__
        assert "query" not in exq.__dict__
        assert [(t.name, t.ver_count, t.latest_num) for t in ann_copy] == stock_ann
        assert [(t.name, t.has_pipe) for t in ann_copy] == [
            ("Alpha", True),
            ("Beta", False),
            ("Gamma", True),
        ]

        # 4. Combinator queryset deepcopy stays native and independent
        comb_qs = (
            W10Template.objects.filter(org=o1)
            .order_by()
            .union(W10Template.objects.filter(org=o2).order_by())
            .order_by("name")
        )
        comb_copy = copy.deepcopy(comb_qs)
        assert comb_qs._query is None and comb_qs._native_combinator_plan is not None
        assert comb_copy._query is None and comb_copy._native_combinator_plan is not None
        assert [t.name for t in comb_copy] == stock_union
        assert [t.name for t in comb_copy.reverse()] == list(reversed(stock_union))
        assert [t.name for t in comb_qs] == stock_union

        # 5. copy.deepcopy(Prefetch("versions", queryset=v_qs)) leaves both native
        v_qs = W10Version.objects.filter(number__gte=1).order_by("number")
        pref = Prefetch("versions", queryset=v_qs, to_attr="my_vers")
        pref_copy = copy.deepcopy(pref)
        assert v_qs._query is None and v_qs._native_plan is not None
        assert pref_copy.queryset._query is None and pref_copy.queryset._native_plan is not None
        assert pref_copy.queryset._result_cache is None and pref_copy.queryset._prefetch_done is False
        pref_copy.queryset = pref_copy.queryset.filter(number=2)
        tpls_orig = list(W10Template.objects.filter(pk=t1.pk).prefetch_related(pref))
        tpls_copy = list(W10Template.objects.filter(pk=t1.pk).prefetch_related(pref_copy))
        assert [v.number for v in tpls_orig[0].my_vers] == [1, 2]
        assert [v.number for v in tpls_copy[0].my_vers] == [2]

        # 6. QuerySet subclass with mutable custom attribute + _deferred_filter preservation
        sub_qs = W10TrackedItem.objects.filter(deleted_at__isnull=True)
        sub_qs.custom_tags.append("extra")
        sub_qs._defer_next_filter = True
        def_qs = sub_qs.filter(title="item-a")
        assert def_qs._deferred_filter is not None
        def_copy = copy.deepcopy(def_qs)
        assert isinstance(def_copy, TrackedSoftQuerySet)
        assert def_qs._query is None and def_qs._native_plan is not None
        assert def_copy._query is None and def_copy._native_plan is not None
        assert def_copy._deferred_filter is not None
        assert def_copy.custom_tags == ["base", "extra"]
        def_copy.custom_tags.append("mutated")
        assert def_qs.custom_tags == ["base", "extra"]
        assert [x.title for x in def_copy] == ["item-a"]
        assert [x.title for x in def_qs] == ["item-a"]

        # 7. Self-referential memo cycle on custom attr does not infinite-loop
        cyc_qs = W10Organization.objects.filter(active=True)
        cyc_qs.self_ref = cyc_qs
        cyc_copy = copy.deepcopy(cyc_qs)
        assert cyc_copy.self_ref is cyc_copy
        assert cyc_copy._query is None and cyc_copy._native_plan is not None
        assert [o.name for o in cyc_copy] == ["Org-Alpha", "Org-Beta"]

        # 8. Non-deepcopyable custom attribute raises cleanly without corrupting self
        bad_qs = W10Organization.objects.filter(active=True)
        bad_qs.unpicklable = threading.Lock()
        with pytest.raises(TypeError):
            copy.deepcopy(bad_qs)
        assert bad_qs._query is None and bad_qs._native_plan is not None
        assert [o.name for o in bad_qs] == ["Org-Alpha", "Org-Beta"]

        # 9. Deepcopy of recoverable import-time QuerySet promotes copy without mutating original
        orig_pre_q = PRE_SOFT_SR_ORDER_TEMPLATES._query
        pre_copy = copy.deepcopy(PRE_SOFT_SR_ORDER_TEMPLATES)
        assert PRE_SOFT_SR_ORDER_TEMPLATES._native_plan is None
        assert PRE_SOFT_SR_ORDER_TEMPLATES._query is orig_pre_q
        assert pre_copy._native_plan is not None and pre_copy._query is None
        assert [(t.name, t.org.name) for t in pre_copy] == [
            ("Beta", "Org-Alpha"),
            ("Alpha", "Org-Alpha"),
            ("Gamma", "Org-Beta"),
        ]

        snap = get_telemetry()
        assert snap.native_executions >= 15
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"


def test_extended_import_time_query_recovery_positive_and_negative(sqlite_data):
    o1, o2, _ = sqlite_data["orgs"]
    t1, t2, t3, _ = sqlite_data["templates"]

    assert not stochelo.is_installed()
    # Build additional pre-install querysets needing seeded PKs
    pre_fk_exact = W10Template.objects.filter(org=o1).order_by("name")
    pre_fk_in = W10Template.objects.filter(org_id__in=[o1.id, o2.id], score__gt=10).order_by("-score")
    pre_fk_trimmed = W10Template.objects.filter(org__id=o1.id).order_by("name")
    pre_exclude_nullable = W10Template.objects.exclude(score=20).order_by("name")

    # Stock baselines
    stock_soft = [t.name for t in PRE_SOFT_TEMPLATES._clone()]
    stock_sr = [(t.name, t.org.name) for t in PRE_SOFT_SR_TEMPLATES._clone()]
    stock_sr_ord = [(t.name, t.org.name) for t in PRE_SOFT_SR_ORDER_TEMPLATES._clone()]
    stock_complex = [t.name for t in PRE_COMPLEX_WHERE_TEMPLATES._clone()]
    stock_multi_sr = [
        (v.number, v.template.name, v.template.org.name) for v in PRE_MULTI_SR_VERSIONS._clone()
    ]
    stock_tracked = [(x.title, x.org.name) for x in PRE_TRACKED_ITEMS._clone()]
    stock_compiled = [(t.name, t.org.name) for t in PRE_SOFT_SR_COMPILED._clone()]
    stock_fk_exact = [t.name for t in pre_fk_exact._clone()]
    stock_fk_in = [t.name for t in pre_fk_in._clone()]
    stock_fk_trimmed = [t.name for t in pre_fk_trimmed._clone()]
    stock_excl_null = [t.name for t in pre_exclude_nullable._clone()]

    class SubSqlQuery(sql.Query):
        pass

    # Disallowed pre-install querysets that MUST NEVER recover
    disallowed_cases: list[tuple[str, QuerySet, Any]] = [
        ("joined_where", W10Template.objects.filter(org__name="Org-Alpha"), lambda r: [x.name for x in r]),
        ("f_rhs", W10Template.objects.filter(score=F("id")), lambda r: [x.name for x in r]),
        ("value_rhs", W10Template.objects.filter(score=Value(20)), lambda r: [x.name for x in r]),
        (
            "subquery_in",
            W10Template.objects.filter(org_id__in=W10Organization.objects.filter(active=True).values("id")),
            lambda r: [x.name for x in r],
        ),
        ("icontains", W10Template.objects.filter(name__icontains="alp"), lambda r: [x.name for x in r]),
        ("startswith", W10Template.objects.filter(name__startswith="G"), lambda r: [x.name for x in r]),
        ("annotate", W10Template.objects.annotate(c=Count("versions")), lambda r: [(x.name, x.c) for x in r]),
        ("filtered_rel", W10Organization.objects.alias(fr=FilteredRelation("templates")), lambda r: [x.name for x in r]),
        ("extra_where", W10Template.objects.extra(where=["score > 10"]), lambda r: [x.name for x in r]),
        ("defer", W10Template.objects.defer("score"), lambda r: [x.get_deferred_fields() for x in r]),
        ("only", W10Template.objects.only("name"), lambda r: [x.get_deferred_fields() for x in r]),
        ("slice", W10Template.objects.all()[:1], lambda r: [x.name for x in r]),
        ("distinct", W10Template.objects.distinct(), lambda r: [x.name for x in r]),
        ("order_clear", W10Template.objects.order_by(), lambda r: sorted(x.name for x in r)),
        ("order_joined", W10Template.objects.order_by("org__name"), lambda r: [x.name for x in r]),
        ("order_fk_rel", W10Template.objects.order_by("org"), lambda r: [x.name for x in r]),
        ("reverse", W10Template.objects.reverse(), lambda r: [x.name for x in r]),
        ("sr_unrestricted", W10Template.objects.select_related(), lambda r: [x.org.name for x in r]),
        ("none", W10Template.objects.none(), lambda r: list(r)),
        ("values", W10Template.objects.values("name"), lambda r: list(r)),
        ("prefetch", W10Template.objects.prefetch_related("versions"), lambda r: [len(x.versions.all()) for x in r]),
        ("query_subclass", QuerySet(W10Organization, query=SubSqlQuery(W10Organization)), lambda r: [x.name for x in r]),
    ]
    custom_attr_qs = W10Template.objects.all()
    custom_attr_qs._query._custom_tag = 123
    disallowed_cases.append(("custom_attr", custom_attr_qs, lambda r: [x.name for x in r]))

    stock_disallowed = {
        name: extract(list(qs._clone())) for name, qs, extract in disallowed_cases
    }

    orig_queries = [
        (PRE_SOFT_TEMPLATES, PRE_SOFT_TEMPLATES._query),
        (PRE_SOFT_SR_TEMPLATES, PRE_SOFT_SR_TEMPLATES._query),
        (PRE_SOFT_SR_ORDER_TEMPLATES, PRE_SOFT_SR_ORDER_TEMPLATES._query),
        (PRE_COMPLEX_WHERE_TEMPLATES, PRE_COMPLEX_WHERE_TEMPLATES._query),
        (PRE_MULTI_SR_VERSIONS, PRE_MULTI_SR_VERSIONS._query),
        (PRE_TRACKED_ITEMS, PRE_TRACKED_ITEMS._query),
        (PRE_SOFT_SR_COMPILED, PRE_SOFT_SR_COMPILED._query),
        (pre_fk_exact, pre_fk_exact._query),
        (pre_fk_in, pre_fk_in._query),
        (pre_fk_trimmed, pre_fk_trimmed._query),
        (pre_exclude_nullable, pre_exclude_nullable._query),
    ]

    with stochelo.patch_django():
        reset_telemetry()

        # Verify can_recover_clean_queryset stays False while can_recover_queryset succeeds
        for qs, _ in orig_queries:
            assert can_recover_clean_queryset(qs) is None
            assert can_recover_queryset(qs) is not None

        # Evaluate via all entry points: list(), count(), exists(), get(), first(), last(), _clone()
        assert [t.name for t in PRE_SOFT_TEMPLATES.all()] == stock_soft
        assert PRE_SOFT_TEMPLATES.count() == 3
        assert PRE_SOFT_TEMPLATES.exists() is True
        assert PRE_SOFT_TEMPLATES.get(pk=t1.pk).name == "Alpha"
        assert PRE_SOFT_TEMPLATES.first().name == "Alpha"
        assert PRE_SOFT_TEMPLATES.last().name == "Gamma"

        # select_related verified with single SQL query (zero N+1)
        qlog, wrap = _capture_queries(connection)
        with wrap:
            sr_rows = list(PRE_SOFT_SR_TEMPLATES._clone())
            got_sr = [(t.name, t.org.name) for t in sr_rows]
        assert len(qlog) == 1
        assert got_sr == stock_sr

        assert [(t.name, t.org.name) for t in PRE_SOFT_SR_ORDER_TEMPLATES._clone()] == stock_sr_ord
        assert PRE_SOFT_SR_ORDER_TEMPLATES.first().name == stock_sr_ord[0][0]
        assert PRE_SOFT_SR_ORDER_TEMPLATES.last().name == stock_sr_ord[-1][0]
        assert [t.name for t in PRE_COMPLEX_WHERE_TEMPLATES._clone()] == stock_complex

        qlog2, wrap2 = _capture_queries(connection)
        with wrap2:
            mv_rows = list(PRE_MULTI_SR_VERSIONS._clone())
            got_multi_sr = [(v.number, v.template.name, v.template.org.name) for v in mv_rows]
        assert len(qlog2) == 1
        assert got_multi_sr == stock_multi_sr

        tr_clone = PRE_TRACKED_ITEMS._clone()
        assert isinstance(tr_clone, TrackedSoftQuerySet)
        assert tr_clone.custom_tags == ["base"]
        assert [(x.title, x.org.name) for x in tr_clone] == stock_tracked

        assert [(t.name, t.org.name) for t in PRE_SOFT_SR_COMPILED._clone()] == stock_compiled
        assert [t.name for t in pre_fk_exact._clone()] == stock_fk_exact
        assert [t.name for t in pre_fk_in._clone()] == stock_fk_in
        assert [t.name for t in pre_fk_trimmed._clone()] == stock_fk_trimmed
        assert [t.name for t in pre_exclude_nullable._clone()] == stock_excl_null

        # Direct list() on fresh pre-install queryset populates cache natively without mutating _query
        direct_res = list(pre_fk_exact)
        assert [t.name for t in direct_res] == stock_fk_exact
        assert pre_fk_exact._native_plan is None

        # Pre-install filtered queryset used inside Prefetch() and __in subquery
        orgs_with_pref = list(
            W10Organization.objects.prefetch_related(
                Prefetch("templates", queryset=PRE_SOFT_SR_ORDER_TEMPLATES)
            )
        )
        assert [t.name for t in orgs_with_pref[0].templates.all()] == ["Beta", "Alpha"]
        assert len(list(W10Version.objects.filter(template__in=PRE_SOFT_TEMPLATES))) == 3

        snap = get_telemetry()
        assert snap.native_executions >= 20
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"

        # Materializing .query on a recovered clone reconstructs exact SQL parity
        rec_clone = PRE_COMPLEX_WHERE_TEMPLATES._clone()
        assert rec_clone._native_plan is not None
        _ = rec_clone.query
        assert [t.name for t in rec_clone] == stock_complex

        # Original pre-install querysets were NEVER mutated
        for qs, orig_q in orig_queries:
            assert qs._native_plan is None
            assert qs._query is orig_q

        # Negative cases: NEVER recovered, exact stock Django parity
        for name, qs, extract in disallowed_cases:
            if name != "prefetch":
                assert extract_recoverable_django_query(qs._query, qs.model) is None, (
                    f"Should reject sql.Query for {name}"
                )
            assert can_recover_queryset(qs) is None, f"Should reject {name}"
            c = qs._clone()
            assert c._native_plan is None, f"Clone must stay Django for {name}"
            assert extract(list(c)) == stock_disallowed[name], f"Parity mismatch on {name}"


def test_evaluated_prefetch_queryset_and_nested_to_attr_prefetch(sqlite_data):
    o1, o2, _ = sqlite_data["orgs"]
    t1, t2, t3, _ = sqlite_data["templates"]
    v1, v2, _ = sqlite_data["versions"]

    def build_nested_qs():
        latest_ver = Subquery(
            W10Version.objects.filter(template_id=OuterRef("pk"))
            .order_by("-number")
            .values("number")[:1]
        )
        return (
            W10Template.objects.annotate(latest_ver_num=latest_ver)
            .prefetch_related(
                Prefetch(
                    "versions",
                    queryset=W10Version.objects.order_by("number").prefetch_related(
                        Prefetch(
                            "attachments",
                            queryset=W10Attachment.objects.filter(active=True).order_by("id"),
                            to_attr="admin_attachments",
                        )
                    ),
                    to_attr="admin_versions",
                )
            )
            .order_by("id")
        )

    assert not stochelo.is_installed()
    stock_nested = _extract_nested_prefetch_result(list(build_nested_qs()))

    with stochelo.patch_django():
        # 1. Exact 2-level nested Prefetch with SoftDeleteQuerySet + to_attr at both levels + Subquery
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            nested_qs = build_nested_qs()
            got_nested = _extract_nested_prefetch_result(list(nested_qs))
        assert len(qlog) == 3
        assert got_nested == stock_nested

        # Re-running after deepcopy also succeeds natively with 0 fallbacks
        nested_copy = copy.deepcopy(nested_qs)
        assert nested_copy._query is None and nested_copy._native_plan is not None
        assert _extract_nested_prefetch_result(list(nested_copy)) == stock_nested

        # Reusing the same Prefetch objects across repeated queries succeeds natively
        inner_p = Prefetch(
            "attachments",
            queryset=W10Attachment.objects.filter(active=True).order_by("id"),
            to_attr="admin_attachments",
        )
        outer_p = Prefetch(
            "versions",
            queryset=W10Version.objects.order_by("number").prefetch_related(inner_p),
            to_attr="admin_versions",
        )
        r1 = list(W10Template.objects.annotate(latest_ver_num=Value(0)).prefetch_related(outer_p))
        r2 = list(W10Template.objects.annotate(latest_ver_num=Value(0)).prefetch_related(outer_p))
        assert _extract_nested_prefetch_result(r1) == _extract_nested_prefetch_result(r2)
        assert inner_p.queryset._result_cache is None
        assert outer_p.queryset._result_cache is None

        # 2. Already-evaluated custom_qs across all 4 relation kinds (rev FK, fwd FK, rev O2O, M2M)
        eval_vers = W10Version.objects.order_by("number")
        cached_vers_before = list(eval_vers)
        assert eval_vers._result_cache is not None

        eval_orgs = W10Organization.objects.filter(active=True)
        cached_orgs_before = list(eval_orgs)

        eval_profiles = W10Profile.objects.all()
        cached_profiles_before = list(eval_profiles)

        eval_tags = W10Tag.objects.order_by("name")
        cached_tags_before = list(eval_tags)

        # Insert a fresh attachment/version after evaluating eval_vers to prove fresh SQL execution
        temp_v = W10Version.all_objects.create(template=t2, number=99, label="fresh-after-eval")
        try:
            tpls_eval_rev = list(
                W10Template.objects.filter(pk=t2.pk).prefetch_related(
                    Prefetch("versions", queryset=eval_vers, to_attr="fetched_versions")
                )
            )
            assert [v.label for v in tpls_eval_rev[0].fetched_versions] == ["b-v1", "fresh-after-eval"]
            # Source queryset cache must remain untouched!
            assert eval_vers._result_cache == cached_vers_before
            assert len(eval_vers._result_cache) == len(cached_vers_before)
        finally:
            temp_v.delete()

        tpls_eval_fwd = list(
            W10Template.objects.filter(pk__in=[t1.pk, t3.pk]).prefetch_related(
                Prefetch("org", queryset=eval_orgs, to_attr="fetched_org")
            )
        )
        assert [(t.name, t.fetched_org.name) for t in tpls_eval_fwd] == [
            ("Alpha", "Org-Alpha"),
            ("Gamma", "Org-Beta"),
        ]
        assert eval_orgs._result_cache == cached_orgs_before

        orgs_eval_o2o = list(
            W10Organization.objects.filter(pk__in=[o1.pk, o2.pk]).prefetch_related(
                Prefetch("profile", queryset=eval_profiles, to_attr="fetched_profile")
            )
        )
        assert [(o.name, o.fetched_profile.tier) for o in orgs_eval_o2o] == [
            ("Org-Alpha", "enterprise"),
            ("Org-Beta", "starter"),
        ]
        assert eval_profiles._result_cache == cached_profiles_before

        tpls_eval_m2m = list(
            W10Template.objects.filter(pk=t1.pk).prefetch_related(
                Prefetch("tags", queryset=eval_tags, to_attr="fetched_tags")
            )
        )
        assert [tg.name for tg in tpls_eval_m2m[0].fetched_tags] == ["core", "ops"]
        assert eval_tags._result_cache == cached_tags_before

        # 3. Evaluated pre-install queryset passed to Prefetch recovers cleanly
        pre_eval_tpl = W10Template.objects.all()
        pre_eval_tpl._query = copy.deepcopy(PRE_SOFT_TEMPLATES._query)
        pre_eval_tpl._native_plan = None
        pre_eval_tpl._result_cache = []
        orgs_pre_eval = list(
            W10Organization.objects.filter(pk=o1.pk).prefetch_related(
                Prefetch("templates", queryset=pre_eval_tpl, to_attr="pre_tpls")
            )
        )
        assert [t.name for t in orgs_pre_eval[0].pre_tpls] == ["Alpha", "Beta"]

        snap = get_telemetry()
        assert snap.native_executions >= 18
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"


def test_chained_multi_level_prefetch_distinct_and_conflicts(sqlite_data):
    o1, o2, o3 = sqlite_data["orgs"]

    def build_chained_distinct_qs():
        return W10Organization.objects.prefetch_related(
            Prefetch(
                "templates",
                queryset=W10Template.objects.filter(pipelines__isnull=False).distinct(),
            ),
            Prefetch(
                "templates__pipelines",
                queryset=W10Pipeline.objects.select_related("template").order_by("priority"),
            ),
        ).order_by("id")

    assert not stochelo.is_installed()
    stock_chained = _extract_chained_prefetch_result(list(build_chained_distinct_qs()))
    stock_3lvl = [
        (
            o.name,
            [
                (
                    t.name,
                    [
                        (p.label, [s.title for s in p.stages.all()])
                        for p in t.pipelines.all()
                    ],
                )
                for t in o.templates.all()
            ],
        )
        for o in W10Organization.objects.prefetch_related(
            Prefetch(
                "templates",
                queryset=W10Template.objects.filter(pipelines__isnull=False).distinct(),
            ),
            Prefetch(
                "templates__pipelines",
                queryset=W10Pipeline.objects.select_related("template").order_by("priority"),
            ),
            Prefetch(
                "templates__pipelines__stages",
                queryset=W10Stage.objects.order_by("step"),
            ),
        ).order_by("id")
    ]

    with stochelo.patch_django():
        # 1. Exact chained Prefetch with distinct() + pipelines__isnull=False + select_related("template")
        reset_telemetry()
        qlog, wrap = _capture_queries(connection)
        with wrap:
            orgs_res = list(build_chained_distinct_qs())
            got_chained = _extract_chained_prefetch_result(orgs_res)
        assert len(qlog) == 3, f"Expected 3 queries, got {len(qlog)}: {qlog}"
        assert got_chained == stock_chained
        assert got_chained == [
            ("Org-Alpha", [("Alpha", [("pipe-2", "Alpha"), ("pipe-1", "Alpha")])]),
            ("Org-Beta", [("Gamma", [("pipe-3", "Gamma")])]),
            ("Org-Empty", []),
        ]

        # 2. 3-level chained Prefetch: templates -> pipelines -> stages
        qlog3, wrap3 = _capture_queries(connection)
        with wrap3:
            res_3lvl = [
                (
                    o.name,
                    [
                        (
                            t.name,
                            [
                                (p.label, [s.title for s in p.stages.all()])
                                for p in t.pipelines.all()
                            ],
                        )
                        for t in o.templates.all()
                    ],
                )
                for o in W10Organization.objects.prefetch_related(
                    Prefetch(
                        "templates",
                        queryset=W10Template.objects.filter(pipelines__isnull=False).distinct(),
                    ),
                    Prefetch(
                        "templates__pipelines",
                        queryset=W10Pipeline.objects.select_related("template").order_by("priority"),
                    ),
                    Prefetch(
                        "templates__pipelines__stages",
                        queryset=W10Stage.objects.order_by("step"),
                    ),
                ).order_by("id")
            ]
        assert len(qlog3) == 4
        assert res_3lvl == stock_3lvl

        # 3. String prefix followed by child Prefetch
        res_str_child = list(
            W10Organization.objects.prefetch_related(
                "templates",
                Prefetch(
                    "templates__pipelines",
                    queryset=W10Pipeline.objects.filter(active=True).order_by("priority"),
                ),
            ).order_by("id")
        )
        assert [
            (o.name, [(t.name, [p.label for p in t.pipelines.all()]) for t in o.templates.all()])
            for o in res_str_child
        ] == [
            ("Org-Alpha", [("Alpha", ["pipe-2", "pipe-1"]), ("Beta", [])]),
            ("Org-Beta", [("Gamma", [])]),
            ("Org-Empty", []),
        ]

        # 4. to_attr prefix followed by child Prefetch on that to_attr (and leaf to_attr)
        res_to_attr_chain = list(
            W10Organization.objects.prefetch_related(
                Prefetch(
                    "templates",
                    queryset=W10Template.objects.filter(pipelines__isnull=False).distinct(),
                    to_attr="with_pipes",
                ),
                Prefetch(
                    "with_pipes__pipelines",
                    queryset=W10Pipeline.objects.order_by("priority"),
                    to_attr="ordered_pipes",
                ),
            ).order_by("id")
        )
        assert [
            (o.name, [(t.name, [p.label for p in t.ordered_pipes]) for t in o.with_pipes])
            for o in res_to_attr_chain
        ] == [
            ("Org-Alpha", [("Alpha", ["pipe-2", "pipe-1"])]),
            ("Org-Beta", [("Gamma", ["pipe-3"])]),
            ("Org-Empty", []),
        ]

        # 5. Empty level-0 result executes 0 queries for level 1
        qlog_empty, wrap_empty = _capture_queries(connection)
        with wrap_empty:
            empty_res = list(
                W10Organization.objects.filter(pk=o3.pk).prefetch_related(
                    Prefetch("templates", queryset=W10Template.objects.all()),
                    Prefetch("templates__pipelines", queryset=W10Pipeline.objects.all()),
                )
            )
            assert list(empty_res[0].templates.all()) == []
        assert len(qlog_empty) == 2

        # 6. Non-conflicting duplicate without custom queryset (Prefetch then str)
        res_dup_ok = list(
            W10Organization.objects.filter(pk=o1.pk).prefetch_related(
                Prefetch("templates", queryset=W10Template.objects.filter(name="Alpha")),
                "templates",
            )
        )
        assert [t.name for t in res_dup_ok[0].templates.all()] == ["Alpha"]

        snap = get_telemetry()
        assert snap.native_executions >= 15
        assert snap.fallback_executions == 0, f"Unexpected fallbacks: {snap.fallback_reasons}"

        # 7. True conflicts MUST raise exact Django ValueError
        with pytest.raises(ValueError, match="already seen with a different queryset"):
            list(
                W10Organization.objects.prefetch_related(
                    Prefetch("templates__pipelines", queryset=W10Pipeline.objects.all()),
                    Prefetch("templates", queryset=W10Template.objects.all()),
                )
            )

        with pytest.raises(ValueError, match="already seen with a different queryset"):
            list(
                W10Organization.objects.prefetch_related(
                    Prefetch("templates", queryset=W10Template.objects.filter(name="Alpha")),
                    Prefetch("templates", queryset=W10Template.objects.filter(name="Beta")),
                )
            )

        with pytest.raises(ValueError, match="already seen with a different queryset"):
            list(
                W10Organization.objects.prefetch_related(
                    "templates",
                    Prefetch("templates", queryset=W10Template.objects.filter(name="Alpha")),
                )
            )

        with pytest.raises(ValueError, match="already seen with a different queryset"):
            list(
                W10Organization.objects.prefetch_related(
                    Prefetch(
                        "templates",
                        queryset=W10Template.objects.prefetch_related("pipelines"),
                    ),
                    Prefetch(
                        "templates__pipelines",
                        queryset=W10Pipeline.objects.filter(active=True),
                    ),
                )
            )


# ---------------------------------------------------------------------------
# Live PostgreSQL 18 Equivalence Tests (Standard psycopg & Unified Rust PG)
# ---------------------------------------------------------------------------

W10_PG_STOCK_ALIAS = "w10_pg_stock"
W10_PG_UNIFIED_ALIAS = "w10_pg_unified"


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


def _drop_pg_w10_tables(alias: str) -> None:
    with connections[alias].cursor() as cur:
        cur.execute('DROP TABLE IF EXISTS "stochelo_w10_template_tags" CASCADE')
        for m in reversed(ALL_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{m._meta.db_table}" CASCADE')


@pytest.fixture(scope="module")
def pg_w10_pair():
    _register_pg_alias(W10_PG_STOCK_ALIAS, "django.db.backends.postgresql")
    _register_pg_alias(W10_PG_UNIFIED_ALIAS, "stochelo.backends.postgresql")
    try:
        with connections[W10_PG_STOCK_ALIAS].cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception as exc:
        _unregister_pg_alias(W10_PG_STOCK_ALIAS)
        _unregister_pg_alias(W10_PG_UNIFIED_ALIAS)
        pytest.skip(f"PostgreSQL not reachable: {exc}")

    _drop_pg_w10_tables(W10_PG_STOCK_ALIAS)
    with connections[W10_PG_STOCK_ALIAS].schema_editor() as ed:
        for m in ALL_MODELS:
            ed.create_model(m)

    data = _seed_dataset(W10_PG_STOCK_ALIAS)
    try:
        yield W10_PG_STOCK_ALIAS, W10_PG_UNIFIED_ALIAS, data
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_pg_w10_tables(W10_PG_STOCK_ALIAS)
        finally:
            _unregister_pg_alias(W10_PG_STOCK_ALIAS)
            _unregister_pg_alias(W10_PG_UNIFIED_ALIAS)


@pytest.mark.parametrize("alias_idx", [0, 1], ids=["psycopg_direct_wire", "unified_rust_pg"])
def test_pg18_deepcopy_recovery_nested_and_chained_prefetch(pg_w10_pair, alias_idx):
    stock_alias, unified_alias, data = pg_w10_pair
    alias = stock_alias if alias_idx == 0 else unified_alias
    o1, o2, _ = data["orgs"]
    t1, t2, _, _ = data["templates"]

    assert not stochelo.is_installed()
    # Pre-install PG-bound querysets created before stochelo.install()
    pg_pre_soft_sr = (
        W10Template.objects.using(alias).select_related("org").order_by("-score", "name")
    )
    pg_pre_complex = (
        W10Template.objects.using(alias)
        .filter(Q(score__gte=10) | Q(name="Gamma"))
        .exclude(score=50)
        .order_by("name")
    )
    orig_pg_q = pg_pre_soft_sr._query

    # Stock Django baselines on PG 18
    stock_pre_sr = [(t.name, t.org.name) for t in pg_pre_soft_sr._clone()]
    stock_pre_complex = [t.name for t in pg_pre_complex._clone()]
    stock_nested = _extract_nested_prefetch_result(
        list(
            W10Template.objects.using(stock_alias)
            .annotate(
                latest_ver_num=Subquery(
                    W10Version.objects.using(stock_alias)
                    .filter(template_id=OuterRef("pk"))
                    .order_by("-number")
                    .values("number")[:1]
                )
            )
            .prefetch_related(
                Prefetch(
                    "versions",
                    queryset=W10Version.objects.using(stock_alias)
                    .order_by("number")
                    .prefetch_related(
                        Prefetch(
                            "attachments",
                            queryset=W10Attachment.objects.using(stock_alias)
                            .filter(active=True)
                            .order_by("id"),
                            to_attr="admin_attachments",
                        )
                    ),
                    to_attr="admin_versions",
                )
            )
            .order_by("id")
        )
    )
    stock_chained = _extract_chained_prefetch_result(
        list(
            W10Organization.objects.using(stock_alias)
            .prefetch_related(
                Prefetch(
                    "templates",
                    queryset=W10Template.objects.using(stock_alias)
                    .filter(pipelines__isnull=False)
                    .distinct(),
                ),
                Prefetch(
                    "templates__pipelines",
                    queryset=W10Pipeline.objects.using(stock_alias)
                    .select_related("template")
                    .order_by("priority"),
                ),
            )
            .order_by("id")
        )
    )

    with stochelo.patch_django(), direct_driver():
        reset_telemetry()
        reset_wire_telemetry()

        # 1. Extended import-time recovery + deepcopy on PG 18
        assert [(t.name, t.org.name) for t in pg_pre_soft_sr.all()] == stock_pre_sr
        assert pg_pre_soft_sr.count() == 3
        assert pg_pre_soft_sr.exists() is True
        assert pg_pre_soft_sr.first().name == stock_pre_sr[0][0]
        assert pg_pre_soft_sr.last().name == stock_pre_sr[-1][0]
        assert [t.name for t in pg_pre_complex._clone()] == stock_pre_complex

        pre_copy = copy.deepcopy(pg_pre_soft_sr)
        assert pre_copy._native_plan is not None and pre_copy._query is None
        assert pg_pre_soft_sr._native_plan is None and pg_pre_soft_sr._query is orig_pg_q
        assert [(t.name, t.org.name) for t in pre_copy] == stock_pre_sr

        # 2. Native queryset deepcopy on PG 18 (filtered + annotated + Prefetch)
        nested_pg_qs = (
            W10Template.objects.using(alias)
            .annotate(
                latest_ver_num=Subquery(
                    W10Version.objects.using(alias)
                    .filter(template_id=OuterRef("pk"))
                    .order_by("-number")
                    .values("number")[:1]
                )
            )
            .prefetch_related(
                Prefetch(
                    "versions",
                    queryset=W10Version.objects.using(alias)
                    .order_by("number")
                    .prefetch_related(
                        Prefetch(
                            "attachments",
                            queryset=W10Attachment.objects.using(alias)
                            .filter(active=True)
                            .order_by("id"),
                            to_attr="admin_attachments",
                        )
                    ),
                    to_attr="admin_versions",
                )
            )
            .order_by("id")
        )
        nested_pg_copy = copy.deepcopy(nested_pg_qs)
        assert nested_pg_qs._query is None and nested_pg_qs._native_plan is not None
        assert nested_pg_copy._query is None and nested_pg_copy._native_plan is not None
        assert _extract_nested_prefetch_result(list(nested_pg_qs)) == stock_nested
        assert _extract_nested_prefetch_result(list(nested_pg_copy)) == stock_nested

        # 3. Evaluated Prefetch queryset on PG 18
        eval_v = W10Version.objects.using(alias).order_by("number")
        _ = list(eval_v)
        assert eval_v._result_cache is not None
        got_eval = list(
            W10Template.objects.using(alias)
            .filter(pk=t1.pk)
            .prefetch_related(Prefetch("versions", queryset=eval_v, to_attr="ev_vers"))
        )
        assert [v.number for v in got_eval[0].ev_vers] == [1, 2]

        # 4. Chained multi-level Prefetch with distinct() + pipelines__isnull=False on PG 18
        chained_pg_qs = (
            W10Organization.objects.using(alias)
            .prefetch_related(
                Prefetch(
                    "templates",
                    queryset=W10Template.objects.using(alias)
                    .filter(pipelines__isnull=False)
                    .distinct(),
                ),
                Prefetch(
                    "templates__pipelines",
                    queryset=W10Pipeline.objects.using(alias)
                    .select_related("template")
                    .order_by("priority"),
                ),
            )
            .order_by("id")
        )
        assert _extract_chained_prefetch_result(list(chained_pg_qs)) == stock_chained

        # 5. Chained to_attr Prefetch on PG 18
        to_attr_pg = list(
            W10Organization.objects.using(alias)
            .filter(pk__in=[o1.pk, o2.pk])
            .prefetch_related(
                Prefetch(
                    "templates",
                    queryset=W10Template.objects.using(alias)
                    .filter(pipelines__isnull=False)
                    .distinct(),
                    to_attr="active_tpls",
                ),
                Prefetch(
                    "active_tpls__pipelines",
                    queryset=W10Pipeline.objects.using(alias).order_by("priority"),
                    to_attr="active_pipes",
                ),
            )
            .order_by("id")
        )
        assert [
            (o.name, [(t.name, [p.label for p in t.active_pipes]) for t in o.active_tpls])
            for o in to_attr_pg
        ] == [
            ("Org-Alpha", [("Alpha", ["pipe-2", "pipe-1"])]),
            ("Org-Beta", [("Gamma", ["pipe-3"])]),
        ]

        orm_tel = get_telemetry()
        assert orm_tel.native_executions >= 20
        assert orm_tel.fallback_executions == 0, f"PG 18 ORM fallbacks: {orm_tel.fallback_reasons}"
        wire_tel = get_wire_telemetry()
        assert wire_tel.direct_wire_executions > 0
        assert wire_tel.direct_wire_fallbacks == 0, f"PG 18 wire fallbacks: {wire_tel.fallback_reasons}"
